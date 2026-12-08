# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import json
import sys

from attribution_blueprint import mca_registry as _registry
from attribution_blueprint.types import ExecutionContext


class StdoutOutput:
    """Prints one JSON line per (context, attribution) pair to stdout."""

    def write(self, context: ExecutionContext, attribution: dict) -> None:
        print(json.dumps({"context": context, "attribution": attribution}, default=str))

    def close(self) -> None:
        """Flushes stdout so that a failed write of the buffered lines raises here; stdout stays open."""
        if sys.stdout is not None:
            sys.stdout.flush()


def _build(spec: dict, ctx: dict) -> StdoutOutput:
    return StdoutOutput()


_registry.register_component(framework="output", name="stdout", schema={}, build=_build)


__all__ = ["StdoutOutput"]
