# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Verify that a workload's address-to-node map is in effect while rules run."""

from unittest.mock import Mock

import pytest
from attribution_lib.utils import get_hostname

from app.attributor import AttributorWrapper
from tests.conftest import make_up_attributor_info


@pytest.mark.parametrize(
    ("version", "address_nodes", "resolved"),
    [
        ("v2", {"192.0.2.24": "node1"}, "node1"),
        ("v2", None, "192.0.2.24"),
        ("v1", None, "192.0.2.24"),
    ],
)
def test_address_nodes_resolve_while_ingesting_and_attributing(client, monkeypatch, version, address_nodes, resolved):
    # The client fixture starts the app, which loads the rules engine the wrapper needs.
    overrides = {"address_nodes": address_nodes} if address_nodes is not None else {}
    wrapper = AttributorWrapper.new(make_up_attributor_info(version, **overrides))
    seen = []

    def resolve(*_args, **_kwargs):
        seen.append(get_hostname("192.0.2.24"))

    # Rules resolve addresses both when ingest extracts events and when attribute runs.
    monkeypatch.setattr(wrapper.attributor, "ingest", resolve)
    monkeypatch.setattr(wrapper.attributor, "attribute", resolve)
    try:
        wrapper.ingest(Mock())
        wrapper.attribute()
    finally:
        wrapper.close()

    assert seen == [resolved, resolved]
