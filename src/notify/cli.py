"""The ``notify`` command, for shell scripts and cron jobs.

    notify check [settings.yaml ...]      check manifests; exit 1 if one is not valid
    notify get KEY                        print a setting's value
    notify get --all                      every setting, its value and where it came from
    notify send ID --subject S --body B   send a declared notification by its rule

``get`` and ``send`` read the manifest named by ``--manifest``, else
``$NOTIFY_MANIFEST``, else ``settings.yaml`` in the working directory.

``send`` exits 0 when the notification went out or its rule says it should
not (off, or everything is paused), and 1 when it could not be delivered, so a
script can fall back to what it did before::

    notify send backup-failed --subject "$host: backup failed" --body - \
        --topic-file ~/.config/backups/ntfy-topic < "$log" || old_alert

``--topic-file`` names a file holding a push topic to use as the project's own
when nothing else gives one: the alert still goes out when the central
settings cannot be read. No command prints a secret.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Any, Dict, List, Optional

from .manifest import PRIORITIES, CHANNELS, ManifestError, UnknownNotification, UnknownSetting, load_manifest
from .sending import DeliveryError
from .settings import DEFAULT_MANIFEST, load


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


def _text(value: Any) -> str:
    """A value as a shell script wants it: true/false, a,b,c, or nothing for unset."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, list):
        return ",".join(value)
    return str(value)


def _get(args: argparse.Namespace, env: Dict[str, str]) -> int:
    cfg = load(args.manifest, env=env)
    if args.all:
        rows = cfg.describe()
        if args.json:
            print(json.dumps(rows, indent=2))
        else:
            for row in rows:
                print(f"{row['key']}\t{_text(row['value'])}\t{row['origin']}")
        return 0
    if not args.key:
        print("notify get: name a setting, or use --all", file=sys.stderr)
        return 2
    try:
        setting = cfg.manifest.setting(args.key)
    except UnknownSetting as exc:
        print(f"notify get: {exc.args[0]}", file=sys.stderr)
        return 2
    if setting.secret:
        print(f"notify get: {args.key} is a secret and is not printed", file=sys.stderr)
        return 2
    value = setting.to_json(cfg.get(args.key))
    print(json.dumps(value) if args.json else _text(value))
    return 0


def _send(args: argparse.Namespace, env: Dict[str, str]) -> int:
    if args.topic_file and not env.get("NTFY_TOPIC"):
        try:
            with open(os.path.expanduser(args.topic_file), encoding="utf-8") as handle:
                topic = handle.read().strip()
        except OSError:
            topic = ""
        if topic:
            env["NTFY_TOPIC"] = topic
    body = sys.stdin.read() if args.body == "-" else args.body
    cfg = load(args.manifest, env=env)
    try:
        result = cfg.send(
            args.id,
            args.subject,
            body,
            url=args.url,
            channels=args.channel or None,
            priority=args.priority,
            tags=args.tag or (),
            urgent=args.urgent,
        )
    except UnknownNotification as exc:
        print(f"notify send: {exc.args[0]}", file=sys.stderr)
        return 2
    except DeliveryError as exc:
        print(f"notify send: {exc}", file=sys.stderr)
        return 1
    if result.suppressed:
        print(f"not sent: {args.id} is {result.suppressed}")
    else:
        print(f"sent: {args.id} by {', '.join(result.sent)}" + (" (quietly)" if result.quiet else ""))
    return 0


def main(argv: Optional[List[str]] = None, env: Optional[Dict[str, str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="notify", description="Settings and notifications for a project.")
    commands = parser.add_subparsers(dest="command", required=True)

    check = commands.add_parser("check", help="check manifest files")
    check.add_argument("paths", nargs="*", help=f"manifest files (default: {DEFAULT_MANIFEST})")

    get = commands.add_parser("get", help="print a setting's value")
    get.add_argument("key", nargs="?")
    get.add_argument("--all", action="store_true", help="every setting, its value and its origin")
    get.add_argument("--json", action="store_true", help="print JSON")
    get.add_argument("--manifest", help="the manifest file")

    send = commands.add_parser("send", help="send a declared notification by its rule")
    send.add_argument("id", help="the notification's id in the manifest")
    send.add_argument("--subject", required=True)
    send.add_argument("--body", default="", help="the text; - reads it from standard input")
    send.add_argument("--url", help="a link: appended to an e-mail, opened by a tap on a push")
    send.add_argument("--priority", choices=list(PRIORITIES))
    send.add_argument("--tag", action="append", help="an ntfy tag (repeatable)")
    send.add_argument("--channel", action="append", choices=list(CHANNELS), help="prefer this channel (repeatable)")
    send.add_argument("--urgent", action="store_true", help="ignore off, pause and quiet hours")
    send.add_argument("--topic-file", help="a file holding the push topic to use when nothing else gives one")
    send.add_argument("--manifest", help="the manifest file")

    args = parser.parse_args(argv)
    env = dict(os.environ if env is None else env)
    try:
        if args.command == "check":
            return _check(args.paths)
        if args.command == "get":
            return _get(args, env)
        return _send(args, env)
    except ManifestError as exc:
        print(f"notify {args.command}: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
