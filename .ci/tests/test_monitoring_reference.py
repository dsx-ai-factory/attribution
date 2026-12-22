# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Include the reference monitoring smoke-check tests in the normal CI test gate."""

import os
import shutil
import subprocess
import sys
from pathlib import Path


def test_reference_monitoring_smoke_check_contract():
    """Run the offline contracts without Docker or live monitoring backends; in CI, with promtool."""
    assert not os.environ.get("CI") or shutil.which("promtool"), (
        "CI must put promtool on PATH, or the PromQL checks skip"
    )
    root = Path(__file__).resolve().parents[2]
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "blueprint/deploy/monitoring",
            "-q",
        ],
        check=False,
        cwd=root,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
