# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from importlib.metadata import PackageNotFoundError

from attribution_blueprint import __version__, build_info


def test_a_source_tree_that_was_never_installed_reports_the_committed_version(monkeypatch):
    def not_installed(name):
        raise PackageNotFoundError(name)

    monkeypatch.setattr(build_info, "version", not_installed)
    assert build_info.installed_version() == __version__
