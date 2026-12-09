# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The version of the Blueprint build that is installed and running."""

from importlib.metadata import PackageNotFoundError, version

from attribution_blueprint import __version__


def installed_version() -> str:
    """Return the installed build version, such as ``0.1.0+12``, or the committed ``__version__`` when not installed.

    The build can append a suffix from ``_build_version.py`` to the committed literal, such as the number of commits
    since the latest release tag, so the literal alone does not tell builds apart.
    """
    try:
        return version("nvidia-attribution-blueprint")
    except PackageNotFoundError:  # a source tree that was never installed
        return __version__
