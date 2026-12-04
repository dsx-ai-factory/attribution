# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from urllib.request import proxy_bypass


def test_session_bypasses_proxies_for_any_host():
    assert proxy_bypass("example.invalid")
