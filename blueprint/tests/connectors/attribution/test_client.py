# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import json
import pickle
from copy import deepcopy
from datetime import datetime, timezone
from http import HTTPStatus
from pathlib import Path

import pytest
from nvidia_attribution_client import ApiException, AttributorInfoV2, DuplicateAttributorError, ObservationV2
from urllib3.exceptions import ProtocolError

from attribution_blueprint.connectors.attribution import (
    AttributionConnector,
    AttributorConflictError,
    ObservationConflictError,
    ObservationRejectedError,
)
from attribution_blueprint.connectors.execution_contexts import DiscoveryResult
from attribution_blueprint.exceptions import BlueprintComponentError
from attribution_blueprint.orchestrator import AttributionOrchestrator
from attribution_blueprint.webui.attribution_detail import _validate_graph

FIXTURES = json.loads((Path(__file__).parents[2] / "fixtures" / "service_responses.json").read_text())

_TRANSPORT = "nvidia_attribution_client.rest.RESTClientObject.request"

# Evidence text that a Service error body can carry back; it must never reach logs or results.
_EVIDENCE = "NVRM: Xid 79, GPU has fallen off the bus"


class _FakeResponse:
    """Stand-in for the client's RESTResponse: `read()` first, then `.data`."""

    def __init__(self, status: int, body: dict | None):
        self.status = status
        self.reason = HTTPStatus(status).phrase
        self.data = b"" if body is None else json.dumps(body).encode()
        self.headers = {"content-type": "application/json"}

    def read(self):
        return self.data


# The Service's library-error handler answers with the exception's repr, which can carry evidence.
_LIBRARY_ERROR = _FakeResponse(HTTPStatus.INTERNAL_SERVER_ERROR, {"body": f"AttributionError({_EVIDENCE!r})"})


def _transport(mocker, *responses: _FakeResponse | Exception):
    return mocker.patch(_TRANSPORT, side_effect=list(responses))


def _info(workload_id: str = "ctx-1") -> AttributorInfoV2:
    return AttributorInfoV2.model_validate(
        {
            "workload": {
                "id": workload_id,
                "type": "slurm",
                "status": "FAILED",
                "framework": "",
                "name": "job",
                "username": "alice",
                "job_start_time": "2026-05-01T12:00:00+00:00",
                "job_end_time": "2026-05-01T12:30:00+00:00",
                "timezone": "UTC",
                "nodes": {"node-001": [0, 1, 2, 3]},
            },
            "metadata": {"cluster": "", "agent": "attribution-blueprint", "tenant": "", "ruleset": ""},
        }
    )


def _observation(**context_overrides) -> ObservationV2:
    context = {
        "source": "syslog",
        "time_interval": {"start": "2026-05-01T12:00:00+00:00", "end": "2026-05-01T12:30:00+00:00"},
    }
    context.update(context_overrides)
    return ObservationV2.model_validate({"context": context, "body": "[]"})


@pytest.mark.parametrize("protocol", range(pickle.HIGHEST_PROTOCOL + 1))
def test_conflict_error_pickle_round_trip(protocol):
    error = AttributorConflictError("active-attr-id")
    error.add_note("The existing session belongs to another run.")

    restored = pickle.loads(pickle.dumps(error, protocol=protocol))

    assert type(restored) is AttributorConflictError
    assert restored.attributor_id == error.attributor_id
    assert str(restored) == str(error)
    assert restored.args == error.args
    assert restored.__notes__ == error.__notes__


def test_create_attributor_posts_and_returns_id(mocker):
    request = _transport(mocker, _FakeResponse(HTTPStatus.CREATED, FIXTURES["create_response"]))

    conn = AttributionConnector("http://svc:8000")
    result = conn.create_attributor(_info())

    assert result == FIXTURES["create_response"]["attributor_id"]
    args, kwargs = request.call_args
    assert args == ("POST", "http://svc:8000/v2/attributor")
    assert kwargs["body"]["workload"]["id"] == "ctx-1"
    assert kwargs["headers"]["Content-Type"] == "application/json"


def _orchestrator(mocker, collectors: list, output) -> AttributionOrchestrator:
    """Return an orchestrator over one discovered context with a real connector; tests stub only its HTTP transport."""
    eca = mocker.Mock()
    eca.discover.return_value = DiscoveryResult(
        [
            {
                "id": "ctx-1",
                "nodes": ["node-001"],
                "start_time": datetime(2026, 5, 1, 12, tzinfo=timezone.utc),
                "end_time": datetime(2026, 5, 1, 12, 30, tzinfo=timezone.utc),
            }
        ]
    )
    return AttributionOrchestrator(
        execution_context_adapters=[eca],
        log_connectors=collectors,
        metrics_connectors=[],
        attribution=AttributionConnector("http://svc:8000"),
        outputs=[output],
    )


def test_duplicate_blueprint_run_does_not_claim_or_delete_existing_session(mocker):
    """A 409 identifies another caller's session; it does not transfer ownership."""
    warning = mocker.patch("loguru.logger.warning")
    request = _transport(
        mocker,
        _FakeResponse(HTTPStatus.CONFLICT, FIXTURES["conflict_response"]),
        _FakeResponse(HTTPStatus.NO_CONTENT, None),
        _FakeResponse(HTTPStatus.CREATED, FIXTURES["create_response"]),
        _FakeResponse(HTTPStatus.OK, FIXTURES["ingest_response"]),
        _FakeResponse(HTTPStatus.OK, FIXTURES["attribution_response"]),
        _FakeResponse(HTTPStatus.NO_CONTENT, None),
    )
    collector = mocker.Mock(source="syslog")
    collector.collect.return_value = [json.loads(_observation().to_json())]
    output = mocker.Mock()
    pipeline = _orchestrator(mocker, [collector], output)

    assert pipeline.analyze() == []

    assert pipeline.last_run_stats == dict(attempted=1, started=1, attributed=0, succeeded=0, failed=0, conflicted=1)
    assert pipeline.last_run_summaries == [
        {
            "context_id": "ctx-1",
            "job_id": "ctx-1",
            "attempt_id": "",
            "status": "conflicted",
            "attributor_id": "active-attr-id",
        }
    ]
    output.write.assert_not_called()
    output.close.assert_called_once_with()
    assert request.call_count == 1
    assert request.call_args.args == ("POST", "http://svc:8000/v2/attributor")
    warning.assert_called_once_with(
        "attribution conflict for ctx ctx-1: Attributor active-attr-id already exists; "
        "preserving the existing session. Retry after its owner finishes and deletes it."
    )


def test_ingest_observation_posts_and_returns_response(mocker):
    request = _transport(mocker, _FakeResponse(HTTPStatus.OK, FIXTURES["ingest_response"]))

    conn = AttributionConnector("http://svc:8000")
    result = conn.ingest_observation("attr-7", _observation())

    assert result.observation_id == FIXTURES["ingest_response"]["observation_id"]
    args, kwargs = request.call_args
    assert args == ("POST", "http://svc:8000/v2/attributor/attr-7/observation")
    assert kwargs["body"]["context"]["source"] == "syslog"


@pytest.mark.parametrize(
    ("status", "message"),
    [
        (HTTPStatus.BAD_REQUEST, "Service rejected the observation with HTTP 400"),
        (HTTPStatus.NOT_FOUND, "Service rejected the observation with HTTP 404"),
        (HTTPStatus.CONFLICT, "Service rejected the observation with HTTP 409"),
    ],
    ids=["bad-request", "expired-attributor", "unrecognized-conflict"],
)
def test_ingest_observation_4xx_raises_rejection_naming_only_the_status(mocker, status, message):
    _transport(mocker, _FakeResponse(status, {"detail": _EVIDENCE}))

    # Callers that caught the RuntimeError raised before this error existed still catch it.
    with pytest.raises(RuntimeError) as excinfo:
        AttributionConnector("http://svc:8000").ingest_observation("attr-7", _observation())

    assert type(excinfo.value) is ObservationRejectedError
    assert isinstance(excinfo.value, BlueprintComponentError)
    assert (excinfo.value.status, str(excinfo.value)) == (status, message)
    assert isinstance(excinfo.value.__cause__, ApiException)
    assert str(pickle.loads(pickle.dumps(excinfo.value))) == message


def test_ingest_observation_5xx_keeps_runtime_error(mocker):
    """An HTTP 5xx still raises a plain RuntimeError, so callers handle it as before."""
    _transport(mocker, _LIBRARY_ERROR)

    with pytest.raises(RuntimeError) as excinfo:
        AttributionConnector("http://svc:8000").ingest_observation("attr-7", _observation())

    assert type(excinfo.value) is RuntimeError


def test_ingestion_report_counts_each_service_outcome_without_response_bodies(mocker):
    """Through the real connector, each outcome has its own count, and no response body is logged or stored."""
    warning = mocker.patch("loguru.logger.warning")
    _transport(
        mocker,
        _FakeResponse(HTTPStatus.CREATED, FIXTURES["create_response"]),
        _FakeResponse(HTTPStatus.OK, FIXTURES["ingest_response"]),
        _FakeResponse(HTTPStatus.CONFLICT, {"model_type": "DuplicateObservationError", "obs_id": 42}),
        _FakeResponse(HTTPStatus.UNPROCESSABLE_ENTITY, {"body": {"body": _EVIDENCE}}),  # echoes the request
        _LIBRARY_ERROR,
        _FakeResponse(HTTPStatus.OK, FIXTURES["attribution_response"]),
        _FakeResponse(HTTPStatus.NO_CONTENT, None),
    )
    observation = json.loads(_observation().to_json())
    sending = mocker.Mock(source="syslog")
    # The first observation fails validation on a nested field and on its body, which is not a string.
    invalid = {**observation, "context": {**observation["context"], "is_prefiltered": _EVIDENCE}, "body": [_EVIDENCE]}
    sending.collect.return_value = [invalid] + [observation] * 4
    output = mocker.Mock()

    _orchestrator(mocker, [sending], output).analyze()

    _, result = output.write.call_args.args
    reason = "observation failed validation and was not sent: context.is_prefiltered (bool_type), body (string_type)"
    assert result["ingestion_reports"] == [
        {
            "connector": "Mock",
            "source": "syslog",
            "status": "partial",
            "attempted": 5,
            "failed": 3,
            "rejected": 1,
            "duplicates": 1,
            "invalid": 1,
            "empty": 0,
            "accepted": 1,
            "dropped": {},
            "reason": reason,
        }
    ]
    assert [call.args for call in warning.call_args_list] == [
        (f"ingest_observation failed for ctx ctx-1 source=syslog: {reason}",),
        ("ingest_observation failed for ctx ctx-1 source=syslog: Service rejected the observation with HTTP 422",),
        ("ingest_observation failed for ctx ctx-1 source=syslog: HTTP 500 Internal Server Error",),
    ]


def test_invalid_source_is_logged_as_the_collector_source_not_its_value(mocker):
    """An observation whose own source fails validation is logged under its collector's source."""
    warning = mocker.patch("loguru.logger.warning")
    _transport(
        mocker,
        _FakeResponse(HTTPStatus.CREATED, FIXTURES["create_response"]),
        _FakeResponse(HTTPStatus.OK, FIXTURES["attribution_response"]),
        _FakeResponse(HTTPStatus.NO_CONTENT, None),
    )
    observation = json.loads(_observation().to_json())
    collector = mocker.Mock(source="syslog")
    collector.collect.return_value = [{**observation, "context": {**observation["context"], "source": _EVIDENCE}}]

    _orchestrator(mocker, [collector], mocker.Mock()).analyze()

    warning.assert_called_once_with(
        "ingest_observation failed for ctx ctx-1 source=syslog: "
        "observation failed validation and was not sent: context.source (enum)"
    )


@pytest.mark.parametrize(
    ("failure", "reason"),
    [
        (
            _FakeResponse(HTTPStatus.UNPROCESSABLE_ENTITY, {"body": {"body": _EVIDENCE}}),
            "Service rejected the observation with HTTP 422",
        ),
        (_LIBRARY_ERROR, "HTTP 500 Internal Server Error"),
    ],
    ids=["rejection", "server-error"],
)
def test_first_http_failure_is_stored_as_reason_without_the_response_body(mocker, failure, reason):
    _transport(
        mocker,
        _FakeResponse(HTTPStatus.CREATED, FIXTURES["create_response"]),
        failure,
        _FakeResponse(HTTPStatus.OK, FIXTURES["attribution_response"]),
        _FakeResponse(HTTPStatus.NO_CONTENT, None),
    )
    collector = mocker.Mock(source="syslog")
    collector.collect.return_value = [json.loads(_observation().to_json())]
    output = mocker.Mock()

    _orchestrator(mocker, [collector], output).analyze()

    _, result = output.write.call_args.args
    [report] = result["ingestion_reports"]
    assert report["reason"] == reason


@pytest.mark.parametrize(
    ("call", "failure", "message"),
    [
        ("create", _LIBRARY_ERROR, "processing failed for ctx ctx-1: ServiceException HTTP 500 Internal Server Error"),
        ("create", ProtocolError("Connection aborted"), "processing failed for ctx ctx-1: Connection aborted"),
        (
            "read",
            _LIBRARY_ERROR,
            "get_attribution failed for ctx ctx-1: ServiceException HTTP 500 Internal Server Error",
        ),
        (
            "delete",
            _LIBRARY_ERROR,
            "delete_attributor failed for 12345678901234567890: ServiceException HTTP 500 Internal Server Error",
        ),
    ],
    ids=["create-http-error", "create-transport-error", "read-http-error", "delete-http-error"],
)
def test_failed_attributor_call_is_logged_without_the_response_body(mocker, call, failure, message):
    """A warning names an HTTP error by class, status and reason, never its body; a transport error keeps its text."""
    warning = mocker.patch("loguru.logger.warning")
    answers = {
        "create": _FakeResponse(HTTPStatus.CREATED, FIXTURES["create_response"]),
        "read": _FakeResponse(HTTPStatus.OK, FIXTURES["attribution_response"]),
        "delete": _FakeResponse(HTTPStatus.NO_CONTENT, None),
    }
    answers[call] = failure
    _transport(mocker, *answers.values())

    _orchestrator(mocker, [], mocker.Mock()).analyze()

    warning.assert_called_once_with(message)


def test_ingest_observation_duplicate_conflict_raises_observation_conflict(mocker):
    _transport(mocker, _FakeResponse(HTTPStatus.CONFLICT, {"model_type": "DuplicateObservationError", "obs_id": 42}))

    conn = AttributionConnector("http://svc:8000")
    with pytest.raises(ObservationConflictError) as excinfo:
        conn.ingest_observation("attr-7", _observation())

    assert excinfo.value.observation_id == 42


def test_get_attribution_returns_full_dict(mocker):
    request = _transport(mocker, _FakeResponse(HTTPStatus.OK, FIXTURES["attribution_response"]))

    conn = AttributionConnector("http://svc:8000")
    result = conn.get_attribution("attr-7")

    expected = deepcopy(FIXTURES["attribution_response"])
    expected["verdict"]["decision_graph"] = None
    expected["verdict"]["root_symptom"]["catalog_id"] = None
    assert result == expected
    args, _ = request.call_args
    assert args == ("GET", "http://svc:8000/v2/attributor/attr-7/attribution?include_decision_graph=true")


def test_get_attribution_keeps_decision_graph(mocker):
    """A graph in the service response reaches the returned result."""
    response = deepcopy(FIXTURES["attribution_response"])
    node = {
        "node_id": "n1",
        "node_type": "OUTCOME",
        "hostname": None,
        "symptom": "Xid79",
        "rule_name": None,
        "action": "CREATED",
    }
    response["verdict"]["decision_graph"] = {
        "nodes": [{**node, "node_id": "n0", "node_type": "EXTRACTION"}, node],
        "edges": [{"parent_id": "n0", "child_id": "n1", "edge_type": "match"}],
    }
    _transport(mocker, _FakeResponse(HTTPStatus.OK, response))

    graph = AttributionConnector("http://svc:8000").get_attribution("attr-7")["verdict"]["decision_graph"]

    assert [n["node_id"] for n in graph["nodes"]] == ["n0", "n1"]
    assert graph["edges"] == [{"parent_id": "n0", "child_id": "n1", "edge_type": "match"}]
    _validate_graph(graph)  # the web UI accepts this graph


def test_delete_attributor_returns_none(mocker):
    request = _transport(mocker, _FakeResponse(HTTPStatus.NO_CONTENT, None))

    conn = AttributionConnector("http://svc:8000")

    assert conn.delete_attributor("attr-7") is None
    args, _ = request.call_args
    assert args == ("DELETE", "http://svc:8000/v2/attributor/attr-7")


def test_create_attributor_preserves_existing_session_on_conflict(mocker):
    request = _transport(mocker, _FakeResponse(HTTPStatus.CONFLICT, FIXTURES["conflict_response"]))
    warning = mocker.patch("loguru.logger.warning")
    conn = AttributionConnector("http://svc:8000")

    with pytest.raises(AttributorConflictError) as excinfo:
        conn.create_attributor(_info())

    assert excinfo.value.attributor_id == "active-attr-id"
    cause = excinfo.value.__cause__
    assert isinstance(cause, ApiException)
    assert cause.status == HTTPStatus.CONFLICT
    assert isinstance(cause.data, DuplicateAttributorError)
    assert cause.data.att_id == "active-attr-id"
    assert json.loads(cause.body) == FIXTURES["conflict_response"]
    assert cause.headers == {"content-type": "application/json"}
    assert request.call_count == 1
    assert request.call_args.args == ("POST", "http://svc:8000/v2/attributor")
    warning.assert_not_called()


@pytest.mark.parametrize(
    ("status", "body"),
    [
        (HTTPStatus.INTERNAL_SERVER_ERROR, {"detail": "boom"}),
        (HTTPStatus.UNPROCESSABLE_ENTITY, {"detail": []}),
        (HTTPStatus.CONFLICT, {"unexpected": "shape"}),
        (HTTPStatus.CONFLICT, {"model_type": "DuplicateAttributorError"}),
        (HTTPStatus.CONFLICT, None),
    ],
    ids=["server-error", "validation-error", "unrecognized-conflict", "missing-id", "empty-conflict"],
)
def test_create_attributor_propagates_other_errors_without_recovery(mocker, status, body):
    request = _transport(mocker, _FakeResponse(status, body))
    warning = mocker.patch("loguru.logger.warning")
    conn = AttributionConnector("http://svc:8000")

    with pytest.raises(ApiException) as excinfo:
        conn.create_attributor(_info())

    assert excinfo.value.status == status
    assert request.call_count == 1
    assert request.call_args.args == ("POST", "http://svc:8000/v2/attributor")
    warning.assert_not_called()


def test_create_attributor_preserves_original_conflict_as_cause(mocker):
    error = ApiException(
        status=HTTPStatus.CONFLICT,
        reason="Conflict",
        data=DuplicateAttributorError(model_type="DuplicateAttributorError", att_id="active-attr-id"),
    )
    conn = AttributionConnector("http://svc:8000")
    create = mocker.patch.object(conn._api, "new_attribution_v2_attributor_post_with_http_info", side_effect=error)

    with pytest.raises(AttributorConflictError) as excinfo:
        conn.create_attributor(_info())

    assert excinfo.value.__cause__ is error
    create.assert_called_once()


@pytest.mark.parametrize(
    "error",
    [
        ApiException(status=409, data={"unexpected": "shape"}),
        ApiException(
            status=500,
            data=DuplicateAttributorError(model_type="DuplicateAttributorError", att_id="active-attr-id"),
        ),
        RuntimeError("transport failure"),
    ],
    ids=["unrecognized-conflict", "non-conflict-status", "non-api-error"],
)
def test_create_attributor_preserves_other_exception_identity(mocker, error):
    conn = AttributionConnector("http://svc:8000")
    create = mocker.patch.object(conn._api, "new_attribution_v2_attributor_post_with_http_info", side_effect=error)

    with pytest.raises(type(error)) as excinfo:
        conn.create_attributor(_info())

    assert excinfo.value is error
    create.assert_called_once()


def test_create_attributor_can_be_retried_after_owner_cleanup(mocker):
    request = _transport(
        mocker,
        _FakeResponse(HTTPStatus.CONFLICT, FIXTURES["conflict_response"]),
        _FakeResponse(HTTPStatus.CREATED, FIXTURES["create_response"]),
    )
    conn = AttributionConnector("http://svc:8000")
    info = _info()
    original_info = info.to_json()

    with pytest.raises(AttributorConflictError):
        conn.create_attributor(info)

    # The owner has since cleaned up; an explicit later attempt may succeed.
    assert conn.create_attributor(info) == FIXTURES["create_response"]["attributor_id"]
    assert info.to_json() == original_info
    assert [call.args for call in request.call_args_list] == [("POST", "http://svc:8000/v2/attributor")] * 2
    assert request.call_args_list[0].kwargs["body"] == request.call_args_list[1].kwargs["body"]


def test_delete_attributor_tolerates_404(mocker):
    """The server's 24h TTL can expire an attributor before the orchestrator's
    cleanup runs; treating that 404 as success keeps cleanup idempotent."""
    _transport(
        mocker, _FakeResponse(HTTPStatus.NOT_FOUND, {"model_type": "UnknownAttributorIdError", "att_id": "attr-7"})
    )

    conn = AttributionConnector("http://svc:8000")

    # Must not raise.
    assert conn.delete_attributor("attr-7") is None


def test_delete_attributor_propagates_other_errors(mocker):
    """Only 404 is silently tolerated; 500 must still raise."""
    _transport(mocker, _FakeResponse(HTTPStatus.INTERNAL_SERVER_ERROR, {"detail": "boom"}))

    conn = AttributionConnector("http://svc:8000")
    with pytest.raises(ApiException) as excinfo:
        conn.delete_attributor("attr-7")

    assert excinfo.value.status == HTTPStatus.INTERNAL_SERVER_ERROR
