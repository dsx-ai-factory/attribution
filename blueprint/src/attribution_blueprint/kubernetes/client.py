# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Read-only Kubernetes API client shared by Kubernetes adapters."""

from __future__ import annotations

import json
import threading
from http import HTTPStatus

from loguru import logger

from attribution_blueprint.telemetry import track

_STREAMING_QUERY_KEYS = frozenset({"watch", "follow"})


class KubernetesClientError(RuntimeError):
    """A Kubernetes API read failed.

    `status` carries the HTTP status code when the failure was an API
    response (e.g. 404, 403); it is `None` for connection-level failures
    (timeout, DNS, malformed response, ...) and when the resource kind cannot
    be resolved. `object_missing` is True only for a 404 whose body is the
    API's NotFound status for a named object, not for another 404, such as
    for a path the server does not serve.
    """

    def __init__(self, message: str, *, status: int | None = None, object_missing: bool = False):
        super().__init__(message)
        self.status = status
        self.object_missing = object_missing


class KubernetesClient:
    """Runs read-only Kubernetes API queries and returns the decoded JSON.

    `kubeconfig` and `context` select a kubeconfig file and context; both
    are optional. When set, they're used exactly as given (no silent
    fallback). When neither is set, credential resolution is delegated
    to `kubernetes.config.load_config()`.

    Every read requires the caller to name the resource it wants: `kind`
    plus either `group` and `api_version`, or a combined
    `api_version="<group>/<version>"` (bare version for the core API).

    `get_one` and `list` raise `KubernetesClientError` for every failure
    (not-found, forbidden, connection error, timeout, malformed response),
    with `error.status` carrying the HTTP status when there is one.

    The client library keeps API discovery in a cache file that later clients
    read, so the cache can still list an API version that the server no
    longer serves. Until API discovery has been reloaded once, a read that
    gets a 404 that does not name the object, or whose kind matches more than
    one cached version, reloads it from the server, resolves the kind again
    and retries once; when the reload fails, the read raises its first error.
    Do not share one client across threads: the client library's API
    discovery cache has no lock.
    """

    def __init__(
        self,
        kubeconfig: str | None = None,
        context: str | None = None,
        timeout_seconds: float = 60,
    ):
        self.kubeconfig = kubeconfig
        self.context = context
        self.timeout_seconds = timeout_seconds
        self._client_lock = threading.Lock()
        self._api = None
        self._discovery_reloaded = False

    def get_one(
        self,
        kind: str,
        name: str,
        *,
        namespace: str,
        group: str | None = None,
        api_version: str | None = None,
        prefix: str | None = None,
    ) -> dict:
        """Read one object, raising `KubernetesClientError` (`.status == 404`
        for not-found) on any failure. The caller already knows whether
        "not found" means "skip this id" or "this object must exist" —
        this never collapses that into a silent `None`.
        """
        payload = self._read(
            kind, group=group, api_version=api_version, prefix=prefix, name=name, namespace=namespace or None
        )
        return self._as_dict(payload, kind)

    def list(
        self,
        kind: str,
        *,
        namespace: str | None,
        field_selector: str | None = None,
        label_selector: str | None = None,
        group: str | None = None,
        api_version: str | None = None,
        prefix: str | None = None,
    ) -> list[dict]:
        payload = self._read(
            kind,
            group=group,
            api_version=api_version,
            prefix=prefix,
            namespace=namespace,
            field_selector=field_selector,
            label_selector=label_selector,
        )
        data = self._as_dict(payload, kind)
        items = data.get("items")
        if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
            raise KubernetesClientError(f"Kubernetes API query for {kind!r} returned an unexpected response shape")
        return items

    @staticmethod
    def _query_error(error: Exception) -> KubernetesClientError:
        # bare exception keeps the raw API response body out of logs.
        status = getattr(error, "status", None)
        reason = _reason(error)
        if status is not None:
            return KubernetesClientError(
                f"Kubernetes API query failed with status {status}: {reason}",
                status=status,
                object_missing=status == HTTPStatus.NOT_FOUND and _names_missing_object(getattr(error, "body", None)),
            )
        return KubernetesClientError(f"Kubernetes API query failed: {type(error).__name__}: {reason}")

    def _read(self, kind: str, *, group: str | None, api_version: str | None, prefix: str | None, **query: object):
        """Resolve `kind` and read it with `query`.

        Until API discovery has been reloaded once, a failure that a stale
        discovery cache can explain reloads it and retries the read once.
        """
        try:
            return self._request(self._resource(kind, group=group, api_version=api_version, prefix=prefix), query)
        except KubernetesClientError as error:
            # A reload refreshes every API version this client cached, so retrying a later such failure would repeat it.
            if self._discovery_reloaded or not _discovery_may_be_stale(error):
                raise
            self._reload_discovery(kind, error)
        return self._request(self._resource(kind, group=group, api_version=api_version, prefix=prefix), query)

    def _reload_discovery(self, kind: str, error: KubernetesClientError) -> None:
        """Reload API discovery from the server after `error`, raising `error` when the reload fails."""
        logger.info(f"{error}; reloading API discovery for {kind!r} and retrying once")
        try:
            self._client().resources.invalidate_cache()
        except Exception as reload_error:
            # A failed reload leaves the library's discovery cache half reset, so the next read builds a new client.
            with self._client_lock:
                self._api = None
            logger.warning(
                f"Kubernetes API discovery reload for {kind!r} failed: "
                f"{type(reload_error).__name__}: {_reason(reload_error)}"
            )
            raise error
        self._discovery_reloaded = True

    def _request(self, resource, query: dict[str, object]):
        """GET `resource` with `query`; any failure raises `KubernetesClientError`."""
        try:
            return self._client().get(resource, _request_timeout=self.timeout_seconds, **query)
        except Exception as error:
            raise self._query_error(error) from error

    def _resource(self, kind: str, *, group: str | None, api_version: str | None, prefix: str | None):
        """Resolve `kind` to a queryable resource; any failure here is a hard
        error, never a skippable one.
        """
        try:
            return self._client().resources.get(kind=kind, group=group, api_version=api_version, prefix=prefix)
        except Exception as error:
            raise KubernetesClientError(
                f"Kubernetes resource discovery failed for {kind!r}: {type(error).__name__}: {_reason(error)}"
            ) from error

    @staticmethod
    def _as_dict(payload, kind: str) -> dict:
        if callable(getattr(payload, "to_dict", None)):
            payload = payload.to_dict()
        if not isinstance(payload, dict):
            raise KubernetesClientError(f"Kubernetes API query for {kind!r} returned an unexpected response shape")
        return payload

    # --- client lifecycle -----------------------------------------------

    def _client(self):
        with self._client_lock:
            if self._api is None:
                self._api = self._build_client()
            return self._api

    def _build_client(self):
        from kubernetes import client, config
        from kubernetes.dynamic import DynamicClient

        configuration = client.Configuration()
        if self.kubeconfig is not None or self.context is not None:
            config.load_kube_config(
                config_file=self.kubeconfig,
                context=self.context,
                client_configuration=configuration,
            )
        else:
            config.load_config(client_configuration=configuration)
        api_client = client.ApiClient(configuration)
        _set_default_request_timeout(api_client, self.timeout_seconds)
        return DynamicClient(api_client)


def _set_default_request_timeout(api_client, timeout_seconds: float) -> None:
    """Apply a timeout to calls, including dynamic discovery requests."""
    call_api = api_client.call_api

    def call_api_with_timeout(*args, **kwargs):
        if kwargs.get("_request_timeout") is None:
            kwargs["_request_timeout"] = timeout_seconds
        method = args[1] if len(args) > 1 else kwargs["method"]
        with track("kubernetes", method) as call:
            response = call_api(*args, **kwargs)
            query_params = args[3] if len(args) > 3 else kwargs.get("query_params")
            # Watch and follow bodies are streams; reading .data consumes them. Add new streaming calls to the skip set.
            if kwargs.get("_preload_content") is False and _STREAMING_QUERY_KEYS.isdisjoint(dict(query_params or ())):
                data = getattr(response, "data", None)
                if isinstance(data, bytes):
                    call.response_bytes = len(data)
            return response

    api_client.call_api = call_api_with_timeout


def _reason(error: Exception) -> str:
    """Return the `reason` of `error` when it has one, else its text."""
    reason = getattr(error, "reason", None)
    return reason if isinstance(reason, str) and reason else str(error)


def _names_missing_object(body: object) -> bool:
    """Whether a 404 body is the API's NotFound status for one named object.

    Args:
        body: The response body of the failed request, as the client library keeps it.

    Returns:
        True for a ``Status`` with reason ``NotFound`` that names the object; False for any other body, such as
        the plain-text answer for a path the server does not serve.
    """
    if isinstance(body, bytes):
        body = body.decode("utf-8", errors="replace")
    if not isinstance(body, str):
        return False
    try:
        payload = json.loads(body)
    except ValueError:
        return False
    if not isinstance(payload, dict):
        return False
    details = payload.get("details")
    return payload.get("reason") == "NotFound" and isinstance(details, dict) and bool(details.get("name"))


def _discovery_may_be_stale(error: KubernetesClientError) -> bool:
    """Whether API discovery cached before a CRD upgrade can explain a failed read.

    Args:
        error: The failed read.

    Returns:
        True for a 404 that does not name the object, as for a cached API version that the server no longer serves,
        and for a kind that matches more than one cached version, which the client library never checks again by
        itself; False for any other failure.
    """
    from kubernetes.dynamic.exceptions import ResourceNotUniqueError

    if error.status == HTTPStatus.NOT_FOUND:
        return not error.object_missing
    return isinstance(error.__cause__, ResourceNotUniqueError)
