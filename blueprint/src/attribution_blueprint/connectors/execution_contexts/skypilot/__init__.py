# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Read-only SkyPilot managed job discovery for programmatic callers."""

from .client import SkyPilotClient
from .connector import SkyPilotExecutionContextAdapter

__all__ = ["SkyPilotClient", "SkyPilotExecutionContextAdapter"]
