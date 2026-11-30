# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Include the reference monitoring smoke-check tests in the normal CI test gate."""

import subprocess
import sys
from pathlib import Path


def test_reference_monitoring_smoke_check_contract():
    """Run the offline tests without requiring Docker, a running Service or monitoring backends."""
    root = Path(__file__).resolve().parents[2]
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "unittest",
            "discover",
            "-s",
            "blueprint/deploy/monitoring",
            "-p",
            "test_*.py",
        ],
        check=False,
        cwd=root,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
