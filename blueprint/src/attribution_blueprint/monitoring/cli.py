# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Check an expectations file and render it into Prometheus and Loki rule files."""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

import yaml

from attribution_blueprint.monitoring.expectations import Expectations, ExpectationsError
from attribution_blueprint.monitoring.rules import DEFAULT_RECORDS_SELECTOR, RuleRenderer

PROMETHEUS_RULES = "attribution-prometheus-rules.yaml"
LOKI_RULES = "attribution-loki-rules.yaml"


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="nvidia-attribution-monitoring",
        description="Check installation expectations and render them into Prometheus and Loki rules.",
    )
    parser.add_argument("expectations", help="Expectations YAML file.")
    parser.add_argument("--check", action="store_true", help="Only check the file; write nothing.")
    parser.add_argument("--out-dir", default=".", help="Directory for the rule files. Default: current directory.")
    parser.add_argument(
        "--runbook-url", default="https://example.invalid/runbooks", help="Base URL that alerts link runbooks under."
    )
    parser.add_argument(
        "--records-selector",
        default=DEFAULT_RECORDS_SELECTOR,
        help=f"LogQL stream selector of the operational records. Default: {DEFAULT_RECORDS_SELECTOR}",
    )
    return parser


def _write_all(files: dict[Path, str]) -> None:
    """Stage every file beside its destination, then replace the live ones; a failed write changes none of them."""
    staged = {path: path.with_name(f".{path.name}.tmp") for path in files}
    try:
        for path, text in files.items():
            staged[path].write_text(text)
        for path, temporary in staged.items():
            os.replace(temporary, path)
    finally:
        for temporary in staged.values():
            temporary.unlink(missing_ok=True)


def main(argv: list[str] | None = None) -> int:
    """Check the expectations; unless ``--check``, write both rule files. Exit 1 for invalid expectations."""
    args = _parser().parse_args(argv)
    try:
        expectations = Expectations.load(args.expectations)
    except (OSError, ExpectationsError) as error:
        print(f"error: {args.expectations}: {error}", file=sys.stderr)
        return 1
    if args.check:
        print(f"{args.expectations}: {len(expectations.installations)} installations, valid")
        return 0
    renderer = RuleRenderer(expectations, args.runbook_url, args.records_selector)
    out = Path(args.out_dir)
    out.mkdir(parents=True, exist_ok=True)
    files = {
        out / name: yaml.safe_dump(document, sort_keys=False, width=200)
        for name, document in ((PROMETHEUS_RULES, renderer.prometheus()), (LOKI_RULES, renderer.loki()))
    }
    _write_all(files)
    for path in files:
        print(path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
