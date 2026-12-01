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
