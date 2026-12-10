# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Connectors that discover executions, collect evidence and deliver results."""

from requests import RequestException


def request_failure_reason(error: RequestException) -> str:
    """Describe a request failure without copying URLs, headers or response bodies.

    Args:
        error: The failed transport operation.

    Returns:
        Exception type and HTTP status when the server supplied a response.
    """
    status = error.response.status_code if error.response is not None else None
    detail = f" (HTTP {status})" if status is not None else ""
    return f"request failed: {type(error).__name__}{detail}"


def without_tracebacks(error: Exception | None) -> Exception | None:
    """Drop the errors that an error kept after ``collect()`` chains, and the traceback of each error it reaches.

    A traceback holds the frames that the error passed through, and each frame its caller, so a kept error would
    also keep those frames' locals, such as the observations of that collection, until it is replaced. A chained
    error can hold a tool's whole output, such as the stdout and stderr of a failed ``kubectl logs``. An error held
    in ``args`` stays, without its traceback.

    Args:
        error: The error to keep, or None.

    Returns:
        The same error, or None.
    """
    pending: list[object] = [error]
    seen: set[int] = set()
    while pending:
        item = pending.pop()
        if isinstance(item, BaseException) and id(item) not in seen:
            seen.add(id(item))
            item.__traceback__ = None
            pending.extend((item.__cause__, item.__context__, *item.args))
    if error is not None:
        error.__cause__ = error.__context__ = None
    return error
