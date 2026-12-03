# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from urllib.request import proxy_bypass


def test_session_bypasses_proxies_for_the_loopback_address():
    assert proxy_bypass("127.0.0.1")
