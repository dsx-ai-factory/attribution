# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Check that the Attribution Service is ready before a pass, and report it as a probe record.

The probe asks ``/readyz``, which says whether the Service's rules, startup and cleanup are in order. A Service too
old to have it answers 404, and the probe then asks ``/v2/healthz``, which only shows that it answers. The probe never
stops a pass: the pass runs as before, and the record tells monitoring what the Service looked like when it started.
"""

from __future__ import annotations

from dataclasses import dataclass
from time import monotonic_ns

import requests

from attribution_blueprint.operations import ReasonCode, safe_reason
from attribution_blueprint.reporting import error_code

PROBE_TIMEOUT_SECONDS = 5.0


@dataclass(frozen=True)
class ProbeResult:
    """What one probe of the Service found."""

    status: str  # ok, failed or unreachable, as probe records name them
    duration_ms: int
    reason: dict | None = None


def probe_service(service_url: str, session: requests.Session | None = None) -> ProbeResult:
    """Return whether the Service at ``service_url`` is ready.

    ``/readyz`` gets a socket timeout of ``PROBE_TIMEOUT_SECONDS``, and the ``/v2/healthz`` fallback gets only what is
    left of it. Requests applies each timeout to every connect and read wait, not to the whole response, so a Service
    that keeps sending slowly can hold the probe longer than ``PROBE_TIMEOUT_SECONDS``.

    Args:
        service_url: Base URL of the Service, as the attribution connector uses it.
        session: HTTP session to use; a new one when None.

    Returns:
        ``ok`` when it is ready, ``failed`` with reason ``unhealthy`` when it answers but is not ready, and
        ``unreachable`` with the transport reason when it cannot be asked, or ``timeout`` when no time is left for
        the fallback request.
    """
    started = monotonic_ns()
    http = session or requests.Session()
    base = service_url.rstrip("/")
    try:
        response = http.get(f"{base}/readyz", timeout=PROBE_TIMEOUT_SECONDS)
        if response.status_code == 404:
            # The fallback gets only what is left of the probe's time, so the probe never delays the pass twice.
            remaining = PROBE_TIMEOUT_SECONDS - _elapsed(started) / 1000
            if remaining <= 0:
                return ProbeResult("unreachable", _elapsed(started), safe_reason(ReasonCode.TIMEOUT))
            response = http.get(f"{base}/v2/healthz", timeout=remaining)
    except requests.RequestException as error:
        return ProbeResult("unreachable", _elapsed(started), safe_reason(error_code(error), error))
    if response.status_code == 200:
        return ProbeResult("ok", _elapsed(started))
    return ProbeResult("failed", _elapsed(started), safe_reason(ReasonCode.UNHEALTHY, http_status=response.status_code))


def _elapsed(started_ns: int) -> int:
    return (monotonic_ns() - started_ns) // 1_000_000
