# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import json
import tempfile
from types import SimpleNamespace

import pytest
from kubernetes import client as kubernetes_client
from kubernetes.client.exceptions import ApiException
from kubernetes.dynamic import DynamicClient
from kubernetes.dynamic.exceptions import ResourceNotFoundError, ResourceNotUniqueError
from loguru import logger

from attribution_blueprint.kubernetes.client import (
    KubernetesClient,
    KubernetesClientError,
)


def _client(**kwargs) -> KubernetesClient:
    """A client whose underlying API object is pre-set, so no kubeconfig is
    ever loaded in these unit tests."""
    client = KubernetesClient(**kwargs)
    client._api = _FakeDynamic()
    return client


class _FakeDynamic:
    """Stands in for `kubernetes.dynamic.DynamicClient`.

    `.resources` is the same object (mirroring the real client's shape), so
    `.resources.get(**kwargs)` records a `"discover"` call and either
    returns a canned resource or raises `discovery_error`; `.get(resource,
    **kwargs)` records a `"get"` call and either returns the canned
    payload or raises `error`. `.invalidate_cache()` records a `"reload"`
    call, then sets the attributes in `after_reload`, standing in for what
    the server serves once discovery is reloaded. Real discovery
    caching/preferred-version resolution is the upstream library's job, not
    something this fake needs to reproduce.
    """

    def __init__(
        self,
        result=None,
        error: Exception | None = None,
        discovery_error: Exception | None = None,
        resource=None,
        after_reload: dict | None = None,
    ):
        self.result = {"items": []} if result is None else result
        self.error = error
        self.discovery_error = discovery_error
        self.resource = resource if resource is not None else SimpleNamespace(name="fake-resource")
        self.after_reload = after_reload or {}
        self.calls: list[dict] = []
        self.resources = self

    def get(self, resource=None, **kwargs):
        if resource is None:
            self.calls.append({"op": "discover", **kwargs})
            if self.discovery_error is not None:
                raise self.discovery_error
            return self.resource
        self.calls.append({"op": "get", "resource": resource, **kwargs})
        if self.error is not None:
            raise self.error
        return self.result

    def invalidate_cache(self):
        self.calls.append({"op": "reload"})
        for name, value in self.after_reload.items():
            setattr(self, name, value)


def _stub_call(
    client: KubernetesClient,
    result=None,
    error: Exception | None = None,
    discovery_error: Exception | None = None,
    resource=None,
    after_reload: dict | None = None,
):
    fake = _FakeDynamic(
        result=result, error=error, discovery_error=discovery_error, resource=resource, after_reload=after_reload
    )
    client._api = fake
    return fake.calls


def _ops(calls: list[dict]) -> list[str]:
    return [call["op"] for call in calls]


def test_get_one_uses_discovered_resource_namespace_and_timeout():
    client = _client(timeout_seconds=7)
    calls = _stub_call(client, result={"kind": "Pod"})

    assert client.get_one("Pod", "p", namespace="ns", api_version="v1") == {"kind": "Pod"}

    assert calls[0] == {"op": "discover", "kind": "Pod", "group": None, "api_version": "v1", "prefix": None}
    assert calls[1]["name"] == "p"
    assert calls[1]["namespace"] == "ns"
    assert calls[1]["_request_timeout"] == 7


def test_get_one_without_namespace_passes_none():
    client = _client()
    calls = _stub_call(client, result={"kind": "Job"})

    client.get_one("Job", "j", namespace="", api_version="batch/v1")

    assert calls[1]["namespace"] is None


def test_list_passes_namespace_and_selectors():
    client = _client()
    calls = _stub_call(client, result={"items": [{"a": 1}]})

    items = client.list(
        "Event",
        namespace=None,
        field_selector="reason=Scheduled",
        label_selector="app=train",
        api_version="v1",
    )

    assert items == [{"a": 1}]
    assert calls[1]["namespace"] is None
    assert calls[1]["field_selector"] == "reason=Scheduled"
    assert calls[1]["label_selector"] == "app=train"


def test_list_raises_on_an_unexpected_response_shape():
    client = _client()
    _stub_call(client, result={"not": "a list response"})

    with pytest.raises(KubernetesClientError, match="unexpected response shape"):
        client.list("Pod", namespace="ns")


def test_get_one_raises_when_the_response_is_not_an_object():
    client = _client()
    _stub_call(client, result=["not", "an", "object"])

    with pytest.raises(KubernetesClientError, match="unexpected response shape"):
        client.get_one("Pod", "p", namespace="ns")


class _FakeApiException(Exception):
    def __init__(self, status: int, reason: str = "", body: str | bytes | None = ""):
        super().__init__(reason)
        self.status = status
        self.reason = reason
        self.body = body


_NOT_FOUND = '{"kind":"Status","status":"Failure","reason":"NotFound","details":{"name":"p","kind":"pods"},"code":404}'


@pytest.mark.parametrize("body", [_NOT_FOUND, _NOT_FOUND.encode()], ids=["str", "bytes"])
def test_a_404_naming_the_object_marks_it_missing(body):
    """The API's NotFound status for a named object means the object is gone, whether its body is text or bytes."""
    client = _client()
    calls = _stub_call(client, error=_FakeApiException(404, "Not Found", body))

    with pytest.raises(KubernetesClientError) as excinfo:
        client.get_one("Pod", "p", namespace="ns")
    assert excinfo.value.object_missing is True
    assert _ops(calls) == ["discover", "get"]


@pytest.mark.parametrize(
    "body",
    [
        "404 page not found",
        "",
        '{"kind":"Status","reason":"NotFound","code":404}',
        "[]",
        "null",
        "42",
        '"x"',
        None,
        b"\xff",
    ],
)
def test_a_404_that_does_not_name_the_object_is_not_a_missing_object(body):
    """A 404 that still does not name the object after one reload of API discovery is not a deleted object."""
    client = _client()
    calls = _stub_call(client, error=_FakeApiException(404, "Not Found", body))

    with pytest.raises(KubernetesClientError) as excinfo:
        client.get_one("Pod", "p", namespace="ns")
    assert excinfo.value.status == 404
    assert excinfo.value.object_missing is False
    assert _ops(calls) == ["discover", "get", "reload", "discover", "get"]


@pytest.mark.parametrize(
    ("failure", "ops"),
    [
        pytest.param({"error": _FakeApiException(403, "Forbidden")}, ["discover", "get"], id="403"),
        pytest.param({"error": TimeoutError("connection timed out")}, ["discover", "get"], id="timeout"),
        pytest.param({"discovery_error": ResourceNotFoundError("No matches found")}, ["discover"], id="discovery"),
    ],
)
def test_a_failure_a_stale_discovery_cache_cannot_explain_does_not_reload_it(failure, ops):
    client = _client()
    calls = _stub_call(client, **failure)

    with pytest.raises(KubernetesClientError):
        client.get_one("Pod", "p", namespace="ns")
    assert _ops(calls) == ops


@pytest.mark.parametrize(
    ("failure", "ops"),
    [
        pytest.param(
            {"error": _FakeApiException(404, "Not Found", "404 page not found")},
            ["discover", "get", "reload", "discover", "get", "discover", "get"],
            id="unserved-path",
        ),
        pytest.param(
            {"discovery_error": ResourceNotUniqueError("Multiple matches found for {'kind': 'Pod'}")},
            ["discover", "reload", "discover", "discover"],
            id="several-cached-versions",
        ),
    ],
)
def test_after_one_reload_a_later_failure_a_stale_discovery_cache_can_explain_is_not_retried(failure, ops):
    """A reload refreshes every API version this client cached, so retrying a later such failure would repeat it."""
    client = _client()
    calls = _stub_call(client, **failure)

    with pytest.raises(KubernetesClientError):
        client.get_one("Pod", "p", namespace="ns")
    with pytest.raises(KubernetesClientError):
        client.get_one("Pod", "p", namespace="ns")
    assert _ops(calls) == ops


def test_a_kind_still_matched_at_several_versions_after_one_reload_fails_resource_discovery():
    """The server serves the kind at several versions, so resolving it again after the reload fails the same way."""
    client = _client()
    calls = _stub_call(
        client, discovery_error=ResourceNotUniqueError("Multiple matches found for {'kind': 'PodGroup'}")
    )

    with pytest.raises(KubernetesClientError) as excinfo:
        client.get_one("PodGroup", "pg", namespace="ns", group="scheduling.run.ai")
    assert str(excinfo.value) == (
        "Kubernetes resource discovery failed for 'PodGroup': "
        "ResourceNotUniqueError: Multiple matches found for {'kind': 'PodGroup'}"
    )
    assert excinfo.value.status is None
    assert _ops(calls) == ["discover", "reload", "discover"]


@pytest.fixture
def logged():
    """Messages logged at INFO and above, from a sink that no LOGURU_* variable changes."""
    messages: list[str] = []
    sink = logger.add(
        lambda message: messages.append(f"{message.record['level'].name}: {message.record['message']}"),
        level="INFO",
        format="{message}",
        filter=None,
        colorize=False,
        serialize=False,
        backtrace=False,
        diagnose=False,
        enqueue=False,
    )
    yield messages
    logger.remove(sink)


@pytest.mark.parametrize(
    ("failure", "status", "message"),
    [
        pytest.param(
            {"error": _FakeApiException(404, "Not Found", "404 page not found")},
            404,
            "Kubernetes API query failed with status 404: Not Found",
            id="unserved-path",
        ),
        pytest.param(
            {"discovery_error": ResourceNotUniqueError("Multiple matches found for {'kind': 'Pod'}")},
            None,
            "Kubernetes resource discovery failed for 'Pod': "
            "ResourceNotUniqueError: Multiple matches found for {'kind': 'Pod'}",
            id="several-cached-versions",
        ),
    ],
)
def test_a_failed_reload_raises_the_first_error_and_logs_the_reload_failure(mocker, logged, failure, status, message):
    """The caller gets the failure it gets without a reload."""
    client = _client()
    _stub_call(client, **failure)
    mocker.patch.object(client._api, "invalidate_cache", side_effect=RuntimeError("Internal Server Error"))

    with pytest.raises(KubernetesClientError) as excinfo:
        client.get_one("Pod", "p", namespace="ns")
    assert str(excinfo.value) == message
    assert excinfo.value.status == status
    assert excinfo.value.object_missing is False
    assert logged == [
        f"INFO: {message}; reloading API discovery for 'Pod' and retrying once",
        "WARNING: Kubernetes API discovery reload for 'Pod' failed: RuntimeError: Internal Server Error",
    ]


def test_after_a_failed_reload_the_next_read_uses_a_new_client_that_reloads_again(mocker):
    """A failed reload leaves the library's discovery cache half reset, and does not count as the client's reload."""
    client = _client()
    _stub_call(client, error=_FakeApiException(404, "Not Found", "404 page not found"))
    mocker.patch.object(client._api, "invalidate_cache", side_effect=RuntimeError("Internal Server Error"))
    rebuilt = _FakeDynamic(
        result={"kind": "Pod"},
        error=_FakeApiException(404, "Not Found", "404 page not found"),
        after_reload={"error": None},
    )
    mocker.patch.object(client, "_build_client", return_value=rebuilt)
    with pytest.raises(KubernetesClientError):
        client.get_one("Pod", "p", namespace="ns")

    assert client.get_one("Pod", "p", namespace="ns") == {"kind": "Pod"}
    assert _ops(rebuilt.calls) == ["discover", "get", "reload", "discover", "get"]


def test_get_one_raises_with_404_status():
    """404 surfaces as `KubernetesClientError` with `.status == 404` — the
    caller decides what "not found" means for its own call site, instead of
    the client collapsing it to `None` or a parallel exception type."""
    client = _client()
    _stub_call(client, error=_FakeApiException(404, "Not Found"))

    with pytest.raises(KubernetesClientError, match="404") as excinfo:
        client.get_one("Pod", "p", namespace="ns")
    assert excinfo.value.status == 404


def test_discovery_404_never_carries_a_status():
    """A 404 while *discovering* a resource type (CRD not installed,
    misconfigured api_version, ...) is not "this object doesn't exist" —
    it's "I can't resolve what this kind even is." Callers skip on
    `error.status == 404` to mean the former, so discovery failures must
    never set `.status`, even when the underlying error happens to be a
    404 — otherwise an unavailable discovery endpoint gets silently
    swallowed as if the requested object were merely absent."""
    client = _client()
    _stub_call(client, discovery_error=_FakeApiException(404, "API resource not found"))

    with pytest.raises(KubernetesClientError, match="discovery failed") as excinfo:
        client.get_one("Workload", "wl", namespace="ns", group="example.io")
    assert excinfo.value.status is None


def test_discovery_errors_without_a_status_are_wrapped():
    """Ambiguous/missing-kind discovery failures (e.g. the upstream
    `ResourceNotFoundError`/`ResourceNotUniqueError`) carry no HTTP status;
    they still get wrapped rather than propagating a bare library type."""
    client = _client()
    _stub_call(client, discovery_error=RuntimeError("Multiple matches found for kind=Event"))

    with pytest.raises(KubernetesClientError, match="Multiple matches") as excinfo:
        client.list("Event", namespace=None)
    assert excinfo.value.status is None


def test_get_one_raises_on_other_http_statuses():
    client = _client()
    _stub_call(client, error=_FakeApiException(403, "Forbidden"))

    with pytest.raises(KubernetesClientError, match="403") as excinfo:
        client.get_one("Pod", "p", namespace="ns")
    assert excinfo.value.status == 403


def test_list_raises_with_404_status():
    client = _client()
    _stub_call(client, error=_FakeApiException(404, "Not Found"))

    with pytest.raises(KubernetesClientError) as excinfo:
        client.list("Pod", namespace="ns")
    assert excinfo.value.status == 404


def test_errors_without_a_status_are_wrapped():
    client = _client()
    _stub_call(client, error=TimeoutError("connection timed out"))

    with pytest.raises(KubernetesClientError, match="TimeoutError") as excinfo:
        client.get_one("Pod", "p", namespace="ns")
    assert excinfo.value.status is None


def test_error_messages_do_not_leak_response_bodies():
    client = _client()
    _stub_call(client, error=_FakeApiException(403, "Forbidden", body="SECRET-BODY"))

    with pytest.raises(KubernetesClientError) as excinfo:
        client.get_one("Pod", "p", namespace="ns")
    assert "SECRET-BODY" not in str(excinfo.value)


def test_client_is_built_once_and_reused(mocker):
    pytest.importorskip("kubernetes")
    configuration = SimpleNamespace()
    api_client = SimpleNamespace(call_api=mocker.Mock(return_value={}))
    fake = _FakeDynamic()
    dynamic = mocker.patch("kubernetes.dynamic.DynamicClient", return_value=fake)
    configuration_cls = mocker.patch(
        "kubernetes.client.Configuration",
        return_value=configuration,
    )
    load = mocker.patch("kubernetes.config.load_kube_config")
    api_client_cls = mocker.patch("kubernetes.client.ApiClient", return_value=api_client)
    client = KubernetesClient(kubeconfig="/tmp/kc", context="ctx")

    for _ in range(3):
        client.list("Pod", namespace="ns")

    configuration_cls.assert_called_once_with()
    load.assert_called_once_with(
        config_file="/tmp/kc",
        context="ctx",
        client_configuration=configuration,
    )
    api_client_cls.assert_called_once_with(configuration)
    dynamic.assert_called_once_with(api_client)


def test_unset_kubeconfig_and_context_delegates_to_load_config(mocker):
    """With no explicit `kubeconfig`/`context`, credential resolution is
    delegated entirely to `kubernetes.config.load_config()`, which already
    implements the `KUBECONFIG`/`~/.kube/config`-then-in-cluster precedence —
    not reimplemented here."""
    pytest.importorskip("kubernetes")
    configuration = SimpleNamespace()
    api_client = SimpleNamespace(call_api=mocker.Mock(return_value={}))
    mocker.patch("kubernetes.client.Configuration", return_value=configuration)
    load_config = mocker.patch("kubernetes.config.load_config")
    load_kube_config = mocker.patch("kubernetes.config.load_kube_config")
    mocker.patch("kubernetes.client.ApiClient", return_value=api_client)
    mocker.patch("kubernetes.dynamic.DynamicClient", return_value=_FakeDynamic())

    KubernetesClient().list("Pod", namespace="ns")

    load_config.assert_called_once_with(client_configuration=configuration)
    load_kube_config.assert_not_called()


def test_explicit_kubeconfig_or_context_bypasses_load_config(mocker):
    """An explicit `kubeconfig`/`context` is honored exactly as given, via
    `load_kube_config` directly — not routed through `load_config()`'s own
    fallback, which can't take a `context` override on its in-cluster path
    anyway (`load_incluster_config` has no `context` parameter)."""
    pytest.importorskip("kubernetes")
    configuration = SimpleNamespace()
    api_client = SimpleNamespace(call_api=mocker.Mock(return_value={}))
    mocker.patch("kubernetes.client.Configuration", return_value=configuration)
    load_kube_config = mocker.patch("kubernetes.config.load_kube_config")
    load_config = mocker.patch("kubernetes.config.load_config")
    mocker.patch("kubernetes.client.ApiClient", return_value=api_client)
    mocker.patch("kubernetes.dynamic.DynamicClient", return_value=_FakeDynamic())

    KubernetesClient(context="kind-kueue-demo").list("Pod", namespace="ns")

    load_kube_config.assert_called_once_with(
        config_file=None, context="kind-kueue-demo", client_configuration=configuration
    )
    load_config.assert_not_called()


def test_explicit_kubeconfig_failure_raises_without_falling_back(mocker):
    """An explicit kubeconfig/context that fails to load must raise, not
    silently fall back to in-cluster credentials — the caller asked for a
    specific cluster, so a broken path to it is an error, not a cue to try
    somewhere else."""
    pytest.importorskip("kubernetes")
    from kubernetes import config

    mocker.patch("kubernetes.client.Configuration", return_value=SimpleNamespace())
    mocker.patch("kubernetes.config.load_kube_config", side_effect=config.ConfigException("invalid"))
    incluster = mocker.patch("kubernetes.config.load_incluster_config")

    with pytest.raises(KubernetesClientError, match="ConfigException"):
        KubernetesClient(kubeconfig="/tmp/broken").list("Pod", namespace="ns")

    incluster.assert_not_called()


def test_default_timeout_is_applied_to_discovery_api_calls(mocker):
    """No explicit kubeconfig/context is given, so this goes through
    `load_config()`, not `load_kube_config()` directly — mock the former.
    Mocking only `load_kube_config()` here would pass or fail depending on
    whether the machine running the test happens to have a `~/.kube/config`
    (it does locally; CI runners typically don't, so `load_config()` falls
    through to a real, unmocked `load_incluster_config()` and errors)."""
    pytest.importorskip("kubernetes")
    configuration = SimpleNamespace()
    call_api = mocker.Mock(return_value={})
    api_client = SimpleNamespace(call_api=call_api)
    mocker.patch("kubernetes.client.Configuration", return_value=configuration)
    mocker.patch("kubernetes.config.load_config")
    mocker.patch("kubernetes.client.ApiClient", return_value=api_client)
    mocker.patch("kubernetes.dynamic.DynamicClient", return_value=_FakeDynamic())

    KubernetesClient(timeout_seconds=7)._client()
    api_client.call_api("/apis", "GET", _request_timeout=None)

    call_api.assert_called_once_with("/apis", "GET", _request_timeout=7)


def _stand_in_api_client(
    served: dict[str, list[str]], objects: dict[str, dict], requests: list[str] | None = None
) -> kubernetes_client.ApiClient:
    """An API client answered by a stand-in server, for tests that run the client library's real API discovery.

    `served` maps each kind to the `<group>/<version>` API versions that serve it, the last one preferred, under a
    resource named after the kind in lower case plus "s"; `objects` maps paths to bodies. Any other path gets a 404
    that does not name the object. Each requested path is appended to `requests`.
    """
    groups: dict[str, list[dict]] = {}
    bodies = {
        "/version": {"major": "1", "minor": "30"},
        "/api/v1": {"kind": "APIResourceList", "resources": [{"name": "pods", "kind": "Pod", "namespaced": True}]},
        **objects,
    }
    for kind, api_versions in served.items():
        for api_version in api_versions:
            group, version = api_version.split("/")
            groups.setdefault(group, []).append({"groupVersion": api_version, "version": version})
            resource_list = bodies.setdefault(f"/apis/{api_version}", {"kind": "APIResourceList", "resources": []})
            resource_list["resources"].append({"name": f"{kind.lower()}s", "kind": kind, "namespaced": True})
    bodies["/apis"] = {
        "kind": "APIGroupList",
        "groups": [
            {"name": group, "versions": versions, "preferredVersion": versions[-1]}
            for group, versions in groups.items()
        ],
    }

    def call_api(path, *args, **kwargs):
        if requests is not None:
            requests.append(path)
        if path not in bodies:
            error = ApiException(status=404, reason="Not Found")
            error.body = "404 page not found"
            raise error
        return SimpleNamespace(data=json.dumps(bodies[path]).encode())

    api_client = kubernetes_client.ApiClient(kubernetes_client.Configuration())
    api_client.call_api = call_api
    return api_client


@pytest.mark.parametrize(
    ("cached", "expected_requests"),
    [
        pytest.param(
            ["example.io/v1alpha1"],
            [
                "/apis/example.io/v1alpha1/namespaces/ns/widgets",
                "/version",
                "/apis",
                "/apis/example.io/v1",
                "/apis/example.io/v1/namespaces/ns/widgets",
            ],
            id="only-cached-version-removed",
        ),
        pytest.param(
            ["example.io/v1alpha1", "example.io/v1"],
            ["/version", "/apis", "/apis/example.io/v1", "/apis/example.io/v1/namespaces/ns/widgets"],
            id="one-of-two-cached-versions-removed",
        ),
    ],
)
def test_a_later_client_whose_discovery_cache_file_lists_a_removed_version_reloads_it(
    monkeypatch, tmp_path, cached, expected_requests
):
    """Runs the client library's own discovery cache, which a later client reads back from its file."""
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    # An earlier run caches Widget at each version in `cached` in the client library's discovery cache file.
    resources = DynamicClient(_stand_in_api_client({"Widget": cached}, {})).resources
    for api_version in cached:
        resources.get(kind="Widget", api_version=api_version)
    widgets = {"kind": "WidgetList", "items": [{"kind": "Widget", "apiVersion": "example.io/v1"}]}
    requests: list[str] = []
    client = KubernetesClient()
    # Set directly: _build_client would count these requests in the process metrics that the telemetry tests read.
    client._api = DynamicClient(
        _stand_in_api_client(
            {"Widget": ["example.io/v1"]}, {"/apis/example.io/v1/namespaces/ns/widgets": widgets}, requests
        )
    )

    assert client.list("Widget", namespace="ns", group="example.io") == [
        {"kind": "Widget", "apiVersion": "example.io/v1"}
    ]
    assert requests == expected_requests
