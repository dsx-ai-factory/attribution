# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from attribution_blueprint.connectors import without_tracebacks


def _raised(error: Exception) -> Exception:
    try:
        raise error
    except Exception as caught:
        return caught


def test_the_error_and_each_error_it_chains_or_holds_lose_their_tracebacks():
    held, context, cause = _raised(OSError("held")), _raised(OSError("context")), _raised(OSError("cause"))
    error = _raised(RuntimeError(held))
    error.__context__, error.__cause__ = context, cause
    cause.__cause__ = error  # A cycle ends the walk instead of repeating it.

    assert without_tracebacks(error) is error
    assert [item.__traceback__ for item in (error, held, context, cause)] == [None] * 4
