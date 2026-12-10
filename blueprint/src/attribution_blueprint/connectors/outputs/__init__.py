# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from dataclasses import dataclass
from typing import Protocol

from attribution_blueprint import mca_registry as _registry
from attribution_blueprint.exceptions import BlueprintComponentError
from attribution_blueprint.types import ExecutionContext


@dataclass(frozen=True)
class OutputReference:
    """A reference to one result that an output wrote, or tried to write; a subclass adds where it is stored."""

    id: str


class DeliveryUncertainError(BlueprintComponentError):
    """The output cannot tell whether its destination stored the result."""

    def __init__(self, message: str, *, reference: OutputReference | None = None) -> None:
        """Keep the reference of the result the write tried to deliver, or None for an error not about one result."""
        super().__init__(message)
        self.reference = reference


class OutputConnector(Protocol):
    def write(self, context: ExecutionContext, attribution: dict) -> OutputReference | None:
        """Write one result and return a reference to it, or None."""

    def close(self) -> None: ...


if "output" not in _registry._FRAMEWORKS:
    _registry.register_framework(name="output", instances=True)


__all__ = ["DeliveryUncertainError", "OutputConnector", "OutputReference"]
