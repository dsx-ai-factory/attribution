# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The version of the Blueprint build that is installed and running."""

from functools import cache
from importlib.metadata import PackageNotFoundError, version

from attribution_blueprint import __version__

DISTRIBUTION = "nvidia-attribution-blueprint"


@cache
def installed_version() -> str:
    """Return the installed build version, such as ``0.1.0+12``; the committed literal when not installed.

    The build adds the distance from the latest release tag to the committed
    ``__version__`` literal, so only the installed metadata tells builds apart.
    """
    try:
        return version(DISTRIBUTION)
    except PackageNotFoundError:
        return __version__
