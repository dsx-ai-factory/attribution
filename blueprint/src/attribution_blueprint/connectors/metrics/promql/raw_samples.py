# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Connect bundled raw-sample queries to their processors."""

from collections.abc import Iterable
from dataclasses import dataclass
from typing import NamedTuple, Protocol, TypedDict


class RawSeries(TypedDict):
    """One series from a Prometheus range vector."""

    metric: dict[str, str]
    values: list[tuple[float, str]]


class ProcessedSample(NamedTuple):
    """One point to emit, with its timestamp in Unix seconds."""

    labels: dict[str, str]
    time_s: float
    value: float


class RawSampleProcessor(Protocol):
    """Select points to emit from a raw range vector."""

    def __call__(
        self, series: Iterable[RawSeries], *, start_s: float, end_s: float, node_label: str, cluster_label: str
    ) -> Iterable[ProcessedSample]: ...


@dataclass(frozen=True)
class RawSampleTemplate:
    """Pair an instant range-vector query with its processor."""

    query: str
    processor: RawSampleProcessor
