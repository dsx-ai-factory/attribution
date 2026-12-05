# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import json
from http import HTTPStatus

from nvidia_attribution_client import (
    ApiClient,
    ApiException,
    AttributorInfoV2,
    Configuration,
    DefaultApi,
    DuplicateAttributorError,
    DuplicateObservationError,
    ObservationResponseV2,
    ObservationV2,
)

from attribution_blueprint.exceptions import BlueprintComponentError
from attribution_blueprint.telemetry import track

# Set to "slightly larger than a multiple of 3" as per
# https://requests.readthedocs.io/en/latest/user/advanced/#timeouts
_CONNECT_TIMEOUT_SECONDS = 3.05


class AttributorConflictError(RuntimeError):
    """An existing session prevents creation; its ownership is unchanged."""

    def __init__(self, attributor_id: str):
        self.attributor_id = attributor_id
        super().__init__(
            f"Attributor {attributor_id} already exists; preserving the existing session. "
            "Retry after its owner finishes and deletes it."
        )

    def __reduce__(self):
        """Rebuild from the session ID rather than the formatted message."""
        return type(self), (self.attributor_id,), self.__dict__


class ObservationConflictError(RuntimeError):
    """The attributor already holds an identical observation, so this POST added nothing new."""

    def __init__(self, observation_id: int):
        super().__init__(f"observation {observation_id} already ingested")
        self.observation_id = observation_id


class ObservationRejectedError(BlueprintComponentError, RuntimeError):
    """The service rejected an observation with an HTTP 4xx status other than a duplicate 409."""

    def __init__(self, status: int):
        super().__init__(f"Service rejected the observation with HTTP {status}")
        self.status = status

    def __reduce__(self):
        """Rebuild from the status rather than the formatted message."""
        return type(self), (self.status,), self.__dict__


class AttributionConnector:
    """Blueprint-facing wrapper around the v2 API of the Attribution Service client."""

    def __init__(
        self,
        service_url: str,
        timeout_seconds: float = 60.0,
    ):
        self.service_url = service_url.rstrip("/")
        self._request_timeout = (_CONNECT_TIMEOUT_SECONDS, timeout_seconds)
        # Retries on idempotent methods only (GET/DELETE)
        configuration = Configuration(host=self.service_url, retries=3)
        self._api = DefaultApi(ApiClient(configuration))

    def _call(self, operation, api_method, *args, **kwargs):
        """Measure a service call and return its decoded data.

        Args:
            operation: Fixed client method name for metrics.
            api_method: Generated method that returns HTTP response details.
            *args: Arguments for the generated method.
            **kwargs: Keyword arguments for the generated method.

        Returns:
            The decoded response data.
        """
        with track("attribution_service", operation) as call:
            response = api_method(*args, _request_timeout=self._request_timeout, **kwargs)
            call.response_bytes = len(response.raw_data or b"")
            return response.data

    def create_attributor(self, info: AttributorInfoV2) -> str:
        """POST /v2/attributor. Return a newly created attributor's id.

        A conflict does not establish that the existing session is stale or
        owned by this caller. Preserve it and raise AttributorConflictError,
        chaining the original service error. Other service errors propagate.
        """
        try:
            response = self._call(
                "create_attributor", self._api.new_attribution_v2_attributor_post_with_http_info, info
            )
        except ApiException as e:
            if e.status == HTTPStatus.CONFLICT and isinstance(e.data, DuplicateAttributorError):
                raise AttributorConflictError(e.data.att_id) from e
            raise
        return response.attributor_id

    def ingest_observation(self, attributor_id: str, observation: ObservationV2) -> ObservationResponseV2:
        """POST /v2/attributor/{attributor_id}/observation. Returns the service response.

        Raises:
            ObservationConflictError: The service rejected the POST as a duplicate (HTTP 409).
            ObservationRejectedError: The service answered with any other HTTP 4xx status.
            RuntimeError: Any other service error, such as a 5xx, named by its status and reason phrase.
        """
        try:
            response = self._call(
                "ingest_observation",
                self._api.ingest_v2_attributor_att_id_observation_post_with_http_info,
                attributor_id,
                observation,
            )
        except ApiException as e:
            if e.status == HTTPStatus.CONFLICT and isinstance(e.data, DuplicateObservationError):
                raise ObservationConflictError(e.data.obs_id) from e
            # Neither error copies the response body, which can echo the observation's content.
            if HTTPStatus.BAD_REQUEST <= e.status < HTTPStatus.INTERNAL_SERVER_ERROR:
                raise ObservationRejectedError(e.status) from e
            raise RuntimeError(f"HTTP {e.status} {e.reason}") from e
        return response

    def get_attribution(self, attributor_id: str) -> dict:
        """GET /v2/attributor/{attributor_id}/attribution with the decision graph. Returns response JSON."""
        response = self._call(
            "get_attribution",
            self._api.attribute_v2_attributor_att_id_attribution_get_with_http_info,
            attributor_id,
            include_decision_graph=True,
        )
        # to_dict() would leave datetimes, which aren't JSON-serializable.
        return json.loads(response.to_json())

    def delete_attributor(self, attributor_id: str) -> None:
        """DELETE /v2/attributor/{attributor_id}. 404 is silently tolerated: the
        server's 24h TTL can expire an attributor before cleanup runs."""
        try:
            self._call(
                "delete_attributor",
                self._api.delete_attribution_v2_attributor_att_id_delete_with_http_info,
                attributor_id,
            )
        except ApiException as e:
            if e.status != HTTPStatus.NOT_FOUND:
                raise
