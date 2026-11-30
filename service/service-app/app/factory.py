# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import asyncio
from contextlib import asynccontextmanager, suppress
from importlib.metadata import (
    PackageNotFoundError,
    version as _dist_version,
)
from typing import Union

from attribution_lib.core import setup_rules
from attribution_lib.exceptions import (
    AttributionError as LibAttributionError,
    InvalidEventStorageSizeError,
    InvalidRuleParams,
    JobInfoError,
    RuleAcceptsNoParamsError,
)
from fastapi import FastAPI, Request, status
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from loguru import logger
from prometheus_fastapi_instrumentator import Instrumentator

import app.attributor_manager as attributor_manager
import app.v1.api as v1
import app.v2.api as v2
from app import __version__
from app.attributor import validate_event_storage_configuration
from app.exceptions import AttributionHTTPException
from app.logging_config import setup_logging
from app.metrics import VERSION_INFO
from app.readiness import ReadinessProbe, add_probe_routes

_DESCRIPTION = """
NVIDIA Attribution Service helps interpret workload information (primarily failures).

It produces 'attributions', typically node-based, based on 'observations'.

The model is that POSTing to the '/attributor' endpoint with some workload information plus agent metadata creates a handle that is returned to the user.

The handle can then be used as follows:

* POSTing 'observations' to '/attributor/{handle}/observation' feeds logs/metrics/etc to the service and associates them with the handle. Each such POST will produce an 'observation_id' that can be used to track the ingestion of the observation.

* GETing '/attributor/{handle}/attribution' will produce an attribution that tries to explain how the workload failed (if it did) and explains how the service reached that conclusion.

* DELETEing '/attributor/{handle}' will clean up that handle.

It is possible to interleave observation-posting and attribution-getting; the more observations that have been ingested, the better the quality of the attribution, generally speaking.
"""


def _installed_version() -> str:
    # Metric and log carry the build version (literal plus distance/dirty from `_build_version.py`);
    # the OpenAPI spec and generated client carry the bare literal.
    try:
        return _dist_version("nvidia-attribution-service")
    except PackageNotFoundError:  # source tree that was never installed
        return __version__


def create_app() -> FastAPI:
    """Create the service application, initializing logging and attribution rules."""
    otlp_provider = setup_logging()
    setup_rules()
    global_aim = attributor_manager.AttributorManager(expiration_period_hours=24)
    instrumentator = Instrumentator()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        cleanup_task = None
        try:
            validate_event_storage_configuration()
            instrumentator.expose(app)
            # Keep a strong ref to avoid garbage collection of the task.
            cleanup_task = app.state.cleanup_task = asyncio.create_task(_cleanup_expired_attributors(global_aim))
            app.state.started = True
            yield
        finally:
            # Not ready from the moment shutdown begins, so a load balancer stops sending new work.
            app.state.started = False
            try:
                if cleanup_task is not None:
                    cleanup_task.cancel()
                    with suppress(asyncio.CancelledError):
                        await cleanup_task
            finally:
                try:
                    global_aim.close()
                finally:
                    # Finish telemetry even if cleanup fails, but propagate the
                    # cleanup failure: shutdown must not report success with
                    # outstanding owned resources. The manager retains retries.
                    if otlp_provider is not None:
                        try:
                            otlp_provider.force_flush(timeout_millis=5000)
                        finally:
                            otlp_provider.shutdown()

    lapp = FastAPI(
        title="NVIDIA Attribution Service",
        description=_DESCRIPTION,
        summary="Service for producing failure attribution/workload information from metrics & logs",
        contact={"name": "NVIDIA Corporation"},
        version=__version__,  # bare literal since it lands in the committed openapi.json.
        lifespan=lifespan,
        # TBD: License, URL, etc
    )

    lapp.state.aim = global_aim
    lapp.include_router(v1.router, prefix="/v1")
    lapp.include_router(v2.router, prefix="/v2")
    lapp.include_router(v2.router, prefix="/latest")
    instrumentator.instrument(lapp)

    @lapp.exception_handler(RequestValidationError)
    async def validation_exception_handler(request: Request, exc: RequestValidationError):
        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            content=jsonable_encoder(
                {
                    "errors": exc.errors(),
                    "body": exc.body,
                    "message": "Validation failed. Please check the errors.",
                }
            ),
        )

    @lapp.exception_handler(AttributionHTTPException)
    async def attribution_http_exception_handler(_request: Request, exception: AttributionHTTPException):
        return exception.to_json_response()

    @lapp.exception_handler(JobInfoError)
    async def jobinfo_error_handler(_request: Request, exception: JobInfoError):
        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            content={
                "errors": str(exception),
                "body": repr(exception),
                "message": "Workload validation failed.",
            },
        )

    @lapp.exception_handler(RuleAcceptsNoParamsError)
    @lapp.exception_handler(InvalidRuleParams)
    async def rule_params_error_handler(
        _request: Request, exception: Union[RuleAcceptsNoParamsError, InvalidRuleParams]
    ) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            content={
                "errors": [str(exception)],
                "body": repr(exception),
                "message": "Rule parameter validation failed.",
            },
        )

    @lapp.exception_handler(InvalidEventStorageSizeError)
    async def invalid_storage_size(_request: Request, exception: InvalidEventStorageSizeError):
        variable = f"ATTRIBUTOR_DUCKDB_{exception.setting.upper()}"
        logger.error(f"Invalid service configuration: {exception}")
        return JSONResponse(
            status_code=500,
            content={
                "detail": (
                    f"Invalid server setting {variable}. Use a DuckDB size such as 128MB or 1GiB. "
                    "Correct the service environment and restart the service."
                )
            },
        )

    @lapp.exception_handler(LibAttributionError)
    async def unhandled_lib_error(_request: Request, exception: LibAttributionError):
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={
                "errors": str(exception),
                "body": repr(exception),
                "message": "Unhandled exception from attribution library.",
            },
        )

    @lapp.middleware("http")
    async def log_http(request: Request, call_next):
        logger.debug(f"REQUEST: {request.method} {request.url.path}")
        try:
            response = await call_next(request)
            logger.debug(f"RESPONSE: {request.method} {request.url.path} Status: {response.status_code}")
            return response
        except Exception as e:
            logger.exception(f"Error handling {request.method} {request.url.path}: {e}")
            return JSONResponse(status_code=500, content={"detail": "Internal Server Error"})

    build_version = _installed_version()
    VERSION_INFO.labels(version=build_version).set(1)
    probe = ReadinessProbe(lapp, global_aim)
    probe.register_metrics()
    add_probe_routes(lapp, probe, build_version)
    logger.info(f"Current Version: {build_version}")

    return lapp


async def _cleanup_expired_attributors(aim: attributor_manager.AttributorManager):
    """Background task to periodically clean up expired attributors."""
    while True:
        try:
            aim.cleanup_expired_attributors()
        except Exception:
            logger.exception("Cleanup pass failed; will retry on next interval")
        # Run cleanup every 1 hour
        await asyncio.sleep(60 * 60 * 1)
