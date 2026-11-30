# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from typing import Any, Literal, Optional

from pydantic import SerializerFunctionWrapHandler, model_serializer

from .base import Base, set_key


@set_key(key="name")
class Replica(Base):
    kind: Literal["replica"] = "replica"
    name: str
    # Address of the process that wrote the entry, such as a pod IP. Not part of the key.
    address: Optional[str] = None

    @model_serializer(mode="wrap")
    def _omit_unset_address(self, handler: SerializerFunctionWrapHandler) -> Any:
        """Leave `address` out when unset, so replicas without one serialize as before."""
        data = handler(self)
        if self.address is None and isinstance(data, dict):
            data.pop("address", None)
        return data
