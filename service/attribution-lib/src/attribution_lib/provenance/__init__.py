# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Provenance: how evidence became an attribution, recorded for the latest ``attribute()`` call on each stream.

Read it with ``Attributor.provenance()``.
"""

from attribution_lib.provenance.models import Artifact, Edge, Operation, ProvenanceGraph, RunStatus

__all__ = ["Artifact", "Edge", "Operation", "ProvenanceGraph", "RunStatus"]
