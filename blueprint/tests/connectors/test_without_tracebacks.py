# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from attribution_blueprint.connectors import without_tracebacks


def _raised(error: Exception) -> Exception:
    try:
        raise error
    except Exception as caught:
        return caught


def test_the_error_loses_its_chain_and_each_error_it_reaches_loses_its_traceback():
    held, context, cause = _raised(OSError("held")), _raised(OSError("context")), _raised(OSError("cause"))
    held.__cause__ = cause  # As requests holds urllib3's error, and that error its cause, in args.
    error = _raised(RuntimeError(held))
    error.__context__ = context
    cause.__cause__ = error  # A cycle ends the walk instead of repeating it.

    assert without_tracebacks(error) is error
    assert (error.__cause__, error.__context__, error.args, held.__cause__) == (None, None, (held,), cause)
    assert [item.__traceback__ for item in (error, held, context, cause)] == [None] * 4
