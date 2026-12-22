"""The ``notify`` command.

    notify check [settings.yaml ...]      check manifests; exit 1 if one is not valid

Run ``notify check`` in a project's tests, so a mistake in its manifest fails
the pull request instead of showing as an error on the settings page.
"""

from __future__ import annotations

import argparse
import sys
from typing import List, Optional

from .manifest import ManifestError, load_manifest
from .settings import DEFAULT_MANIFEST


def _check(paths: List[str]) -> int:
    failed = 0
    for path in paths or [DEFAULT_MANIFEST]:
        try:
            manifest = load_manifest(path)
        except ManifestError as exc:
            failed += 1
            print(f"not valid: {exc}", file=sys.stderr)
            continue
        print(
            f"ok: {path}: {manifest.project}, {len(manifest.settings)} settings, "
            f"{len(manifest.notifications)} notifications"
        )
    return 1 if failed else 0


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="notify", description="Settings and notifications for a project.")
    commands = parser.add_subparsers(dest="command", required=True)
    check = commands.add_parser("check", help="check manifest files")
    check.add_argument("paths", nargs="*", help=f"manifest files (default: {DEFAULT_MANIFEST})")
    args = parser.parse_args(argv)
    if args.command == "check":
        return _check(args.paths)
    return 2  # pragma: no cover - argparse refuses any other command


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
