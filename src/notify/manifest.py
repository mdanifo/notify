"""The manifest: what a project declares about its settings and notifications.

A project keeps one file, ``settings.yaml``, that names each setting (key,
type, default, help text) and each notification it sends (id, default rule).
This module reads and checks that file, and reads and writes the three stored
documents that hold what was changed centrally:

* the project's document, the String parameter ``<prefix>/settings``::

      {"v": 1, "settings": {"buy_now_discount_pct": 40},
       "notifications": {"deal-alert": {"enabled": false}}}

  It holds only what differs from the manifest's defaults. A notification's
  entry is partial: each field given replaces that field of the default rule.
* the global rule, ``<shared_prefix>/notifications/global``::

      {"paused_until": "2026-12-24T08:00:00-05:00",
       "quiet_hours": {"start": "22:00", "end": "07:00", "tz": "America/New_York"}}

* the people, ``<shared_prefix>/people`` (a SecureString)::

      {"alex": {"name": "Alex", "email": "...", "topics": {"default": "..."}}}

A setting of type ``secret``, or one that names a ``param``, is not in the
project's document: it is a parameter of its own.

Everything here is pure: no AWS, no files apart from ``load_manifest``. The
settings service imports the same functions, so a manifest or a value the
page accepts is one the library accepts.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import json
import math
import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple

TYPES = ("bool", "int", "float", "string", "enum", "list", "time", "duration", "money", "secret")
CHANNELS = ("email", "push")
PRIORITIES = ("min", "low", "default", "high", "urgent")
QUIET = ("respect", "ignore")

DEFAULT_SHARED_PREFIX = "/shared/prod"
DOC_NAME = "settings"
DOC_VERSION = 1
# A standard Parameter Store value holds 4096 characters.
DOC_LIMIT = 4096
# Who a rule sends to when it names nobody: the project's own alert recipient.
OWNER = "owner"
DEFAULT_TOPIC = "default"
MAX_TEXT = 1000
MAX_SECRET = 4096

_PROJECT = re.compile(r"[a-z][a-z0-9-]{0,39}")
_PREFIX = re.compile(r"(?:/[a-z0-9][a-z0-9-]*)+")
_KEY = re.compile(r"[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)*")
_ENV = re.compile(r"[A-Z_][A-Z0-9_]*")
_PARAM = re.compile(r"(?:/[A-Za-z0-9_.-]+)+")
_ID = re.compile(r"[a-z][a-z0-9-]{0,62}")
_NAME = re.compile(r"[a-z][a-z0-9-]{0,39}")
_TIME = re.compile(r"([01]\d|2[0-3]):([0-5]\d)")
_DURATION = re.compile(r"(?:(\d+)d)?(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?")
_INT = re.compile(r"[+-]?\d+")
# Parameter paths no manifest may claim: AWS's own, and CDK's bootstrap.
_RESERVED_PREFIXES = ("/aws", "/cdk-bootstrap", "/ssm")

_TRUE = frozenset({"true", "1", "yes", "on"})
_FALSE = frozenset({"false", "0", "no", "off"})
_RANGED = ("int", "float", "money", "duration")


class ManifestError(ValueError):
    """The manifest is not valid. ``problems`` lists every one found."""

    def __init__(self, problems: List[str], source: str = "") -> None:
        self.problems = list(problems)
        self.source = source
        where = f"{source}: " if source else ""
        if len(self.problems) == 1:
            message = where + self.problems[0]
        else:
            lines = "\n".join(f"  - {p}" for p in self.problems)
            message = f"{where}{len(self.problems)} problems:\n{lines}"
        super().__init__(message)


class ValueProblem(ValueError):
    """A value does not fit the setting, rule or document it is for.

    The message never repeats the value: it may be a secret, and messages end
    up in logs.
    """


class UnknownSetting(KeyError):
    """The manifest declares no setting with this key."""


class UnknownNotification(KeyError):
    """The manifest declares no notification with this id."""


# --- values -------------------------------------------------------------------------


def _bool(raw: Any) -> bool:
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        text = raw.strip().lower()
        if text in _TRUE:
            return True
        if text in _FALSE:
            return False
    raise ValueProblem("must be true or false")


def _int(raw: Any) -> int:
    if isinstance(raw, int) and not isinstance(raw, bool):
        return raw
    if isinstance(raw, str) and _INT.fullmatch(raw.strip()):
        return int(raw.strip())
    raise ValueProblem("must be a whole number")


def _float(raw: Any) -> float:
    if isinstance(raw, bool):
        raise ValueProblem("must be a number")
    if isinstance(raw, (int, float)):
        value = float(raw)
    elif isinstance(raw, str):
        try:
            value = float(raw.strip())
        except ValueError:
            raise ValueProblem("must be a number") from None
    else:
        raise ValueProblem("must be a number")
    if not math.isfinite(value):
        raise ValueProblem("must be a finite number")
    return value


def _string(raw: Any) -> str:
    if not isinstance(raw, str):
        raise ValueProblem("must be text (quote it in YAML if it looks like a number)")
    if len(raw) > MAX_TEXT:
        raise ValueProblem(f"is longer than {MAX_TEXT} characters")
    return raw


def _list(raw: Any) -> List[str]:
    """A list of text items. A string is split at commas, which is how an
    environment variable or a StringList parameter carries one."""
    if isinstance(raw, str):
        return [part.strip() for part in raw.split(",") if part.strip()]
    if isinstance(raw, (list, tuple)):
        items = []
        for item in raw:
            if not isinstance(item, str) or not item.strip():
                raise ValueProblem("must be a list of non-empty text items")
            items.append(item.strip())
        return items
    raise ValueProblem("must be a list")


def _time(raw: Any) -> dt.time:
    if isinstance(raw, dt.time):
        return raw.replace(second=0, microsecond=0, tzinfo=None)
    # YAML 1.1 reads an unquoted 22:00 as the base-60 number 1320, which is
    # also its minutes since midnight, so the time is recovered exactly.
    if isinstance(raw, int) and not isinstance(raw, bool) and 0 <= raw < 24 * 60:
        return dt.time(*divmod(raw, 60))
    if isinstance(raw, str):
        found = _TIME.fullmatch(raw.strip())
        if found:
            return dt.time(int(found.group(1)), int(found.group(2)))
    raise ValueProblem("must be a time of day like 07:30 (24-hour)")


def _duration(raw: Any) -> dt.timedelta:
    if isinstance(raw, dt.timedelta):
        seconds = raw.total_seconds()
        if seconds < 0 or seconds != int(seconds):
            raise ValueProblem("must be a whole number of seconds, zero or more")
        return dt.timedelta(seconds=int(seconds))
    if isinstance(raw, int) and not isinstance(raw, bool):
        if raw < 0:
            raise ValueProblem("must not be negative")
        return dt.timedelta(seconds=raw)
    if isinstance(raw, str):
        found = _DURATION.fullmatch(raw.strip().lower())
        if found and any(found.groups()):
            days, hours, minutes, seconds = (int(g or 0) for g in found.groups())
            return dt.timedelta(days=days, hours=hours, minutes=minutes, seconds=seconds)
    raise ValueProblem("must be a duration like 90s, 15m, 2h, 1d or 1h30m")


def format_duration(value: dt.timedelta) -> str:
    """``1h30m`` for ninety minutes: the form a duration is stored in."""
    total = int(value.total_seconds())
    if total == 0:
        return "0s"
    parts = []
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60), ("s", 1)):
        count, total = divmod(total, size)
        if count:
            parts.append(f"{count}{unit}")
    return "".join(parts)


def _money(raw: Any) -> Decimal:
    problem = ValueProblem("must be an amount like 12.50")
    if isinstance(raw, bool):
        raise problem
    try:
        if isinstance(raw, Decimal):
            value = raw
        elif isinstance(raw, int):
            value = Decimal(raw)
        elif isinstance(raw, float):
            value = Decimal(repr(raw))
        elif isinstance(raw, str):
            value = Decimal(raw.strip().lstrip("$").replace(",", ""))
        else:
            raise problem
        if not value.is_finite():
            raise problem
        cents = value.quantize(Decimal("0.01"))
    except InvalidOperation:
        raise problem from None
    if cents != value:
        raise ValueProblem("must have at most two decimal places")
    return cents


def _secret(raw: Any) -> str:
    if not isinstance(raw, str) or not raw:
        raise ValueProblem("must be non-empty text")
    if len(raw) > MAX_SECRET:
        raise ValueProblem(f"is longer than {MAX_SECRET} characters")
    return raw


_PARSERS = {
    "bool": _bool,
    "int": _int,
    "float": _float,
    "string": _string,
    "enum": _string,
    "list": _list,
    "time": _time,
    "duration": _duration,
    "money": _money,
    "secret": _secret,
}


@dataclass(frozen=True)
class Setting:
    """One declared setting. ``default``, ``min`` and ``max`` are already typed."""

    key: str
    type: str
    default: Any = None
    title: str = ""
    help: str = ""
    group: str = ""
    env: Optional[str] = None
    param: Optional[str] = None
    min: Any = None
    max: Any = None
    choices: Tuple[str, ...] = ()
    pattern: Optional[str] = None

    @property
    def secret(self) -> bool:
        return self.type == "secret"

    def parse(self, raw: Any) -> Any:
        """``raw`` as this setting's type, from JSON, YAML or a string.

        ``bool``, ``int``, ``float``, ``str``, ``list`` of ``str``,
        ``datetime.time``, ``datetime.timedelta`` or ``decimal.Decimal``.
        Raises ``ValueProblem`` when it does not fit.
        """
        try:
            value = _PARSERS[self.type](raw)
        except ValueProblem as exc:
            raise ValueProblem(f"{self.key} {exc}") from None
        if self.type == "enum" and value not in self.choices:
            raise ValueProblem(f"{self.key} must be one of: {', '.join(self.choices)}")
        if self.type == "list" and self.choices:
            if any(item not in self.choices for item in value):
                raise ValueProblem(f"{self.key} may only hold: {', '.join(self.choices)}")
        if self.pattern is not None and not re.fullmatch(self.pattern, value):
            raise ValueProblem(f"{self.key} does not have the form it must have ({self.pattern})")
        if self.min is not None and value < self.min:
            raise ValueProblem(f"{self.key} must be at least {self.to_json(self.min)}")
        if self.max is not None and value > self.max:
            raise ValueProblem(f"{self.key} must be at most {self.to_json(self.max)}")
        return value

    def to_text(self, value: Any) -> str:
        """A typed value as the text a parameter of its own, or an environment
        variable, holds: ``true``, ``a,b,c``, ``07:30``. ``parse`` reads it
        back. Nothing for a value that is not set."""
        value = self.to_json(value)
        if value is None:
            return ""
        if isinstance(value, bool):
            return "true" if value else "false"
        if isinstance(value, list):
            return ",".join(value)
        return str(value)

    def to_json(self, value: Any) -> Any:
        """A typed value in the form the stored document holds it."""
        if value is None:
            return None
        if self.type == "time":
            return value.strftime("%H:%M")
        if self.type == "duration":
            return format_duration(value)
        if self.type == "money":
            return str(value)
        if self.type == "list":
            return list(value)
        return value


# --- notification rules -------------------------------------------------------------


def _names(raw: Any, what: str, allowed: Tuple[str, ...] = ()) -> Tuple[str, ...]:
    if not isinstance(raw, (list, tuple)) or not raw:
        raise ValueProblem(f"{what} must be a list with at least one item")
    items: List[str] = []
    for item in raw:
        if not isinstance(item, str) or not _NAME.fullmatch(item):
            raise ValueProblem(f"{what} holds an item that is not a short lower-case name")
        if allowed and item not in allowed:
            raise ValueProblem(f"{what} may only hold: {', '.join(allowed)}")
        if item not in items:
            items.append(item)
    return tuple(items)


def _choice(raw: Any, what: str, allowed: Tuple[str, ...]) -> str:
    if not isinstance(raw, str) or raw not in allowed:
        raise ValueProblem(f"{what} must be one of: {', '.join(allowed)}")
    return raw


def _rule_field(name: str, raw: Any) -> Any:
    if name == "enabled":
        if not isinstance(raw, bool):
            raise ValueProblem("enabled must be true or false")
        return raw
    if name == "channels":
        return _names(raw, "channels", CHANNELS)
    if name == "to":
        return _names(raw, "to")
    if name == "topic":
        if not isinstance(raw, str) or not _NAME.fullmatch(raw):
            raise ValueProblem("topic must be a short lower-case name")
        return raw
    if name == "priority":
        return _choice(raw, "priority", PRIORITIES)
    if name == "quiet_hours":
        return _choice(raw, "quiet_hours", QUIET)
    raise ValueProblem(f"{name} is not a field of a notification rule")


def parse_rule_fields(data: Any) -> Dict[str, Any]:
    """Check a rule, or the part of one a document overrides. Returns the
    fields given, typed. Raises ``ValueProblem`` naming every bad field."""
    if not isinstance(data, Mapping):
        raise ValueProblem("a rule must be a mapping of fields")
    fields: Dict[str, Any] = {}
    problems: List[str] = []
    for name, raw in data.items():
        try:
            fields[str(name)] = _rule_field(str(name), raw)
        except ValueProblem as exc:
            problems.append(str(exc))
    if problems:
        raise ValueProblem("; ".join(problems))
    return fields


@dataclass(frozen=True)
class Rule:
    """How one notification is delivered.

    ``to`` names people (keys of the people document); ``owner`` is the
    project's own alert recipient. ``topic`` names which of a person's push
    topics to use. ``quiet_hours`` is ``respect`` (a push during quiet hours
    arrives silently) or ``ignore``.
    """

    enabled: bool = True
    channels: Tuple[str, ...] = ("email",)
    to: Tuple[str, ...] = (OWNER,)
    topic: str = DEFAULT_TOPIC
    priority: str = "default"
    quiet_hours: str = "respect"

    def merged(self, fields: Mapping[str, Any]) -> "Rule":
        """This rule with ``fields`` (from ``parse_rule_fields``) replaced."""
        return dataclasses.replace(self, **dict(fields)) if fields else self

    def to_json(self) -> Dict[str, Any]:
        return {
            "enabled": self.enabled,
            "channels": list(self.channels),
            "to": list(self.to),
            "topic": self.topic,
            "priority": self.priority,
            "quiet_hours": self.quiet_hours,
        }


@dataclass(frozen=True)
class Notification:
    """One declared notification.

    ``critical`` marks a failure alert: it can be routed elsewhere but not
    switched off, and it ignores the global pause and quiet hours.
    ``fixed_recipients`` marks one that must reach nobody else: who gets it is
    the manifest's to say, and a document cannot change it.
    """

    id: str
    title: str = ""
    help: str = ""
    schedule: str = ""
    critical: bool = False
    fixed_recipients: bool = False
    default: Rule = field(default_factory=Rule)

    def effective(self, fields: Optional[Mapping[str, Any]] = None) -> Rule:
        """The default rule with a document's fields over it."""
        rule = self.default.merged(fields or {})
        if self.critical and not rule.enabled:
            rule = dataclasses.replace(rule, enabled=True)
        if self.fixed_recipients:
            rule = dataclasses.replace(rule, to=self.default.to)
        return rule

    def refused(self, fields: Mapping[str, Any]) -> Dict[str, str]:
        """The fields of an override this notification does not take, each with the reason."""
        out: Dict[str, str] = {}
        if self.critical and fields.get("enabled") is False:
            out["enabled"] = f"{self.id} is critical and cannot be switched off"
        if self.fixed_recipients and "to" in fields:
            out["to"] = f"{self.id} has fixed recipients: its project says who gets it"
        return out


# --- the manifest -------------------------------------------------------------------


@dataclass(frozen=True)
class Manifest:
    project: str
    title: str
    prefix: str
    shared_prefix: str = DEFAULT_SHARED_PREFIX
    settings: Tuple[Setting, ...] = ()
    notifications: Tuple[Notification, ...] = ()

    def setting(self, key: str) -> Setting:
        for item in self.settings:
            if item.key == key:
                return item
        raise UnknownSetting(f"{self.project} declares no setting {key!r}")

    def notification(self, notification_id: str) -> Notification:
        for item in self.notifications:
            if item.id == notification_id:
                return item
        raise UnknownNotification(f"{self.project} declares no notification {notification_id!r}")

    @property
    def doc_parameter(self) -> str:
        """The parameter that holds this project's document."""
        return f"{self.prefix}/{DOC_NAME}"

    @property
    def global_parameter(self) -> str:
        return f"{self.shared_prefix}/notifications/global"

    @property
    def people_parameter(self) -> str:
        return f"{self.shared_prefix}/people"

    def parameter(self, setting: Setting) -> Optional[str]:
        """The parameter that holds this setting on its own, or None when its
        value is in the project's document."""
        if setting.param:
            return setting.param
        if setting.secret:
            return f"{self.prefix}/{setting.key.replace('.', '/').replace('_', '-')}"
        return None


_TOP_FIELDS = {"project", "title", "prefix", "shared_prefix", "settings", "notifications"}
_SETTING_FIELDS = {
    "key", "type", "default", "title", "help", "group", "env", "param", "min", "max", "choices", "pattern",
}  # fmt: skip
_NOTIFICATION_FIELDS = {"id", "title", "help", "schedule", "critical", "fixed_recipients", "default"}


def _text(item: Mapping[str, Any], name: str, what: str, problems: List[str]) -> str:
    value = item.get(name, "")
    if value is None:
        return ""
    if not isinstance(value, str):
        problems.append(f"{what}: {name} must be text")
        return ""
    return value.strip()


def _prefix_problem(value: Any, name: str) -> Optional[str]:
    if not isinstance(value, str) or not _PREFIX.fullmatch(value):
        return f"{name} must be a parameter path like /my-project/prod (lower case, no trailing slash)"
    if value.startswith(_RESERVED_PREFIXES):
        return f"{name} {value} is reserved by AWS"
    return None


def _parse_setting(item: Any, n: int, problems: List[str]) -> Optional[Setting]:
    if not isinstance(item, Mapping):
        problems.append(f"setting {n}: must be a mapping with a key and a type")
        return None
    key = item.get("key")
    if not isinstance(key, str) or not _KEY.fullmatch(key):
        problems.append(f"setting {n}: key must be lower-case words joined by _ or . (got {key!r})")
        return None
    what = f"setting {key}"
    found: List[str] = []
    for name in sorted(set(map(str, item)) - _SETTING_FIELDS):
        found.append(f"{what}: unknown field {name!r}")
    kind = item.get("type")
    if kind not in TYPES:
        problems.extend(found)
        problems.append(f"{what}: type must be one of {', '.join(TYPES)}")
        return None

    choices: Tuple[str, ...] = ()
    if "choices" in item:
        raw = item["choices"]
        if kind not in ("enum", "list"):
            found.append(f"{what}: only an enum or a list has choices")
        elif not isinstance(raw, (list, tuple)) or not raw or not all(isinstance(c, str) and c for c in raw):
            found.append(f"{what}: choices must be a list of text items")
        else:
            choices = tuple(dict.fromkeys(raw))
    elif kind == "enum":
        found.append(f"{what}: an enum needs choices")

    pattern = item.get("pattern")
    if pattern is not None:
        if kind != "string":
            found.append(f"{what}: only a string has a pattern")
            pattern = None
        else:
            try:
                re.compile(pattern)
            except (re.error, TypeError):
                found.append(f"{what}: pattern is not a regular expression")
                pattern = None

    env = item.get("env")
    if env is not None and (not isinstance(env, str) or not _ENV.fullmatch(env)):
        found.append(f"{what}: env must be an environment variable name like PRICE_THRESHOLD")
        env = None
    param = item.get("param")
    if param is not None:
        if not isinstance(param, str) or not _PARAM.fullmatch(param):
            found.append(f"{what}: param must be a full parameter name like /my-project/prod/ntfy/topic")
            param = None
        elif param.startswith(_RESERVED_PREFIXES):
            found.append(f"{what}: param {param} is reserved by AWS")
            param = None

    base = Setting(key=key, type=kind, choices=choices, pattern=pattern)
    bounds: Dict[str, Any] = {}
    for name in ("min", "max"):
        if item.get(name) is None:
            continue
        if kind not in _RANGED:
            found.append(f"{what}: only {', '.join(_RANGED)} settings have a {name}")
            continue
        try:
            bounds[name] = base.parse(item[name])
        except ValueProblem as exc:
            found.append(f"{what}: {name}: {exc}")
    if "min" in bounds and "max" in bounds and bounds["min"] > bounds["max"]:
        found.append(f"{what}: min is above max")

    setting = dataclasses.replace(
        base,
        title=_text(item, "title", what, found),
        help=_text(item, "help", what, found),
        group=_text(item, "group", what, found),
        env=env,
        param=param,
        **bounds,
    )
    default = None
    if kind == "secret":
        if item.get("default") is not None:
            found.append(f"{what}: a secret has no default; its value is never in a file")
    elif "default" not in item:
        found.append(f"{what}: needs a default (null means not set)")
    elif item["default"] is not None:
        try:
            default = setting.parse(item["default"])
        except ValueProblem as exc:
            found.append(f"{what}: default: {exc}")
    problems.extend(found)
    return None if found else dataclasses.replace(setting, default=default)


def _parse_notification(item: Any, n: int, problems: List[str]) -> Optional[Notification]:
    if not isinstance(item, Mapping):
        problems.append(f"notification {n}: must be a mapping with an id")
        return None
    ident = item.get("id")
    if not isinstance(ident, str) or not _ID.fullmatch(ident):
        problems.append(f"notification {n}: id must be lower-case words joined by - (got {ident!r})")
        return None
    what = f"notification {ident}"
    found: List[str] = []
    for name in sorted(set(map(str, item)) - _NOTIFICATION_FIELDS):
        found.append(f"{what}: unknown field {name!r}")
    flags: Dict[str, bool] = {}
    for name in ("critical", "fixed_recipients"):
        flag = item.get(name, False)
        if not isinstance(flag, bool):
            found.append(f"{what}: {name} must be true or false")
        flags[name] = flag is True
    rule = Rule()
    if item.get("default") is not None:
        try:
            rule = rule.merged(parse_rule_fields(item["default"]))
        except ValueProblem as exc:
            found.append(f"{what}: default: {exc}")
    if flags["critical"] and not rule.enabled:
        found.append(f"{what}: a critical notification cannot be off by default")
    notification = Notification(
        id=ident,
        title=_text(item, "title", what, found),
        help=_text(item, "help", what, found),
        schedule=_text(item, "schedule", what, found),
        critical=flags["critical"],
        fixed_recipients=flags["fixed_recipients"],
        default=rule,
    )
    problems.extend(found)
    return None if found else notification


def parse_manifest(data: Any, source: str = "") -> Manifest:
    """Check a manifest read from YAML or JSON. Raises ``ManifestError``
    listing every problem, so one pass of fixes is enough."""
    if not isinstance(data, Mapping):
        raise ManifestError(["the manifest must be a mapping with project, prefix, settings and notifications"], source)
    problems: List[str] = []
    for name in sorted(set(map(str, data)) - _TOP_FIELDS):
        problems.append(f"unknown field {name!r}")
    project = data.get("project")
    if not isinstance(project, str) or not _PROJECT.fullmatch(project):
        problems.append("project must be a short lower-case id like example")
        project = ""
    title = data.get("title", project)
    if not isinstance(title, str) or not title.strip():
        problems.append("title must be text")
        title = project
    prefix = data.get("prefix")
    if (problem := _prefix_problem(prefix, "prefix")) is not None:
        problems.append(problem)
        prefix = ""
    shared = data.get("shared_prefix", DEFAULT_SHARED_PREFIX)
    if (problem := _prefix_problem(shared, "shared_prefix")) is not None:
        problems.append(problem)
        shared = DEFAULT_SHARED_PREFIX

    settings: List[Setting] = []
    raw_settings = data.get("settings")
    if raw_settings is None:
        raw_settings = []
    if not isinstance(raw_settings, (list, tuple)):
        problems.append("settings must be a list")
        raw_settings = []
    for n, item in enumerate(raw_settings, 1):
        setting = _parse_setting(item, n, problems)
        if setting is not None:
            settings.append(setting)
    notifications: List[Notification] = []
    raw_notifications = data.get("notifications")
    if raw_notifications is None:
        raw_notifications = []
    if not isinstance(raw_notifications, (list, tuple)):
        problems.append("notifications must be a list")
        raw_notifications = []
    for n, item in enumerate(raw_notifications, 1):
        notification = _parse_notification(item, n, problems)
        if notification is not None:
            notifications.append(notification)

    for what, values in (
        ("setting key", [s.key for s in settings]),
        ("env", [s.env for s in settings if s.env]),
        ("notification id", [n.id for n in notifications]),
    ):
        for value in sorted({v for v in values if values.count(v) > 1}):
            problems.append(f"{what} {value} is declared twice")
    if problems:
        raise ManifestError(problems, source)

    manifest = Manifest(
        project=project,
        title=title.strip(),
        prefix=prefix,
        shared_prefix=shared,
        settings=tuple(settings),
        notifications=tuple(notifications),
    )
    # Two settings in one parameter, or one in a parameter this library keeps
    # a document in, would overwrite each other.
    taken = {manifest.doc_parameter: "the project's document"}
    for setting in manifest.settings:
        name = manifest.parameter(setting)
        if name is None:
            continue
        if name in taken:
            problems.append(f"setting {setting.key}: parameter {name} is already {taken[name]}")
        elif name in (manifest.global_parameter, manifest.people_parameter):
            problems.append(f"setting {setting.key}: parameter {name} is the settings service's own")
        taken[name] = f"setting {setting.key}'s"
    if problems:
        raise ManifestError(problems, source)
    return manifest


def load_manifest(path: Any) -> Manifest:
    """Read and check a manifest file: YAML, or JSON when it ends in ``.json``.

    YAML needs PyYAML, which ``pip install "notify[settings]"`` brings.
    """
    path = Path(path)
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ManifestError([f"cannot read the manifest: {exc.strerror or exc}"], str(path)) from None
    return read_manifest(text, str(path), as_json=path.suffix.lower() == ".json")


def read_manifest(text: str, source: str = "", *, as_json: bool = False) -> Manifest:
    """Check a manifest held as text: YAML, or JSON with ``as_json``.

    For a caller that got the text from somewhere other than a file, such as
    the settings service, which reads each project's manifest from its
    repository.
    """
    if as_json:
        try:
            data = json.loads(text)
        except ValueError as exc:
            raise ManifestError([f"not valid JSON: {exc}"], source) from None
    else:
        try:
            import yaml  # optional dependency: the "settings" extra
        except ImportError:
            raise ManifestError(
                ['reading a YAML manifest needs PyYAML: pip install "notify[settings]"'], source
            ) from None
        try:
            data = yaml.safe_load(text)
        except yaml.YAMLError as exc:
            raise ManifestError([f"not valid YAML: {exc}"], source) from None
    return parse_manifest(data, source)


# --- the project's document ---------------------------------------------------------


@dataclass
class Doc:
    """What a project's document holds, checked against its manifest.

    ``settings`` maps a key to its typed value; ``notifications`` maps an id to
    the rule fields it overrides. ``problems`` lists what was left out: an
    entry the manifest does not declare, or a value that does not fit.
    """

    settings: Dict[str, Any] = field(default_factory=dict)
    notifications: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    problems: List[str] = field(default_factory=list)


def read_doc(manifest: Manifest, raw: Optional[str]) -> Doc:
    """Read a project's document, keeping what is valid.

    Nothing here raises: a job must not fail because a stored value is wrong.
    Whatever does not fit is left out, named in ``problems``, and the caller
    falls back to the manifest's default for it.
    """
    doc = Doc()
    if raw is None or not raw.strip():
        return doc
    try:
        data = json.loads(raw)
    except ValueError:
        doc.problems.append("the stored document is not JSON")
        return doc
    if not isinstance(data, Mapping):
        doc.problems.append("the stored document is not a JSON object")
        return doc
    settings = data.get("settings")
    if settings is None:
        settings = {}
    if not isinstance(settings, Mapping):
        doc.problems.append("settings is not a JSON object")
        settings = {}
    for key, value in settings.items():
        try:
            setting = manifest.setting(str(key))
        except UnknownSetting:
            doc.problems.append(f"{key} is not a declared setting")
            continue
        if manifest.parameter(setting) is not None:
            doc.problems.append(f"{key} is kept in a parameter of its own, not in the document")
            continue
        try:
            doc.settings[setting.key] = setting.parse(value)
        except ValueProblem as exc:
            doc.problems.append(str(exc))
    notifications = data.get("notifications")
    if notifications is None:
        notifications = {}
    if not isinstance(notifications, Mapping):
        doc.problems.append("notifications is not a JSON object")
        notifications = {}
    for ident, value in notifications.items():
        try:
            notification = manifest.notification(str(ident))
        except UnknownNotification:
            doc.problems.append(f"{ident} is not a declared notification")
            continue
        try:
            fields = parse_rule_fields(value)
        except ValueProblem as exc:
            doc.problems.append(f"{ident}: {exc}")
            continue
        # Stored before the manifest said otherwise. Kept, it would make write_doc refuse
        # every later change to the project.
        refused = notification.refused(fields)
        doc.problems.extend(refused.values())
        doc.notifications[str(ident)] = {name: v for name, v in fields.items() if name not in refused}
    return doc


def write_doc(
    manifest: Manifest,
    settings: Mapping[str, Any],
    notifications: Mapping[str, Mapping[str, Any]],
) -> str:
    """The document to store: only what is given, every value checked.

    ``settings`` maps keys to values (typed, or in any form ``Setting.parse``
    takes); ``notifications`` maps ids to the rule fields to override. Raises
    ``ValueProblem`` for anything that does not fit, or when the result is
    longer than a parameter can hold.
    """
    problems: List[str] = []
    out_settings: Dict[str, Any] = {}
    for key, value in settings.items():
        try:
            setting = manifest.setting(key)
        except UnknownSetting:
            problems.append(f"{key} is not a declared setting")
            continue
        if manifest.parameter(setting) is not None:
            problems.append(f"{key} is kept in a parameter of its own, not in the document")
            continue
        try:
            out_settings[key] = setting.to_json(setting.parse(value))
        except ValueProblem as exc:
            problems.append(str(exc))
    out_notifications: Dict[str, Any] = {}
    for ident, fields in notifications.items():
        try:
            notification = manifest.notification(ident)
        except UnknownNotification:
            problems.append(f"{ident} is not a declared notification")
            continue
        try:
            checked = parse_rule_fields(fields)
        except ValueProblem as exc:
            problems.append(f"{ident}: {exc}")
            continue
        if refused := notification.refused(checked):
            problems.extend(refused.values())
            continue
        if checked:
            out_notifications[ident] = {k: list(v) if isinstance(v, tuple) else v for k, v in checked.items()}
    if problems:
        raise ValueProblem("; ".join(problems))
    text = json.dumps(
        {"v": DOC_VERSION, "settings": out_settings, "notifications": out_notifications},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    if len(text) > DOC_LIMIT:
        raise ValueProblem(
            f"{manifest.project}'s changed settings take {len(text)} characters; a parameter holds {DOC_LIMIT}"
        )
    return text


# --- the global rule ----------------------------------------------------------------


@dataclass(frozen=True)
class QuietHours:
    """A daily window, in a named time zone, that may run past midnight."""

    start: dt.time
    end: dt.time
    tz: str

    def contains(self, now: dt.datetime) -> bool:
        from zoneinfo import ZoneInfo

        local = now.astimezone(ZoneInfo(self.tz)).time()
        if self.start <= self.end:
            return self.start <= local < self.end
        return local >= self.start or local < self.end


@dataclass(frozen=True)
class Global:
    """What applies to every project's notifications."""

    paused_until: Optional[dt.datetime] = None
    quiet_hours: Optional[QuietHours] = None

    def paused(self, now: dt.datetime) -> bool:
        return self.paused_until is not None and now < self.paused_until

    def quiet(self, now: dt.datetime) -> bool:
        return self.quiet_hours is not None and self.quiet_hours.contains(now)


def _instant(raw: Any) -> dt.datetime:
    if not isinstance(raw, str):
        raise ValueProblem("paused_until must be a time like 2026-12-24T08:00:00-05:00")
    try:
        value = dt.datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except ValueError:
        raise ValueProblem("paused_until must be a time like 2026-12-24T08:00:00-05:00") from None
    if value.tzinfo is None:
        raise ValueProblem("paused_until must say its time zone offset")
    return value


def _quiet_hours(raw: Any) -> QuietHours:
    if not isinstance(raw, Mapping):
        raise ValueProblem("quiet_hours must have start, end and tz")
    try:
        start, end = _time(raw.get("start")), _time(raw.get("end"))
    except ValueProblem:
        raise ValueProblem("quiet_hours start and end must be times like 22:00") from None
    tz = raw.get("tz")
    try:
        from zoneinfo import ZoneInfo

        ZoneInfo(tz)
    except Exception:
        raise ValueProblem("quiet_hours tz must be a time zone name like America/New_York") from None
    return QuietHours(start, end, tz)


def read_global(raw: Optional[str]) -> Tuple[Global, List[str]]:
    """The global rule and what was wrong with it. A part that does not fit
    is left out, as in ``read_doc``."""
    problems: List[str] = []
    if raw is None or not raw.strip():
        return Global(), problems
    try:
        data = json.loads(raw)
    except ValueError:
        return Global(), ["the global rule is not JSON"]
    if not isinstance(data, Mapping):
        return Global(), ["the global rule is not a JSON object"]
    paused_until = quiet = None
    if data.get("paused_until") is not None:
        try:
            paused_until = _instant(data["paused_until"])
        except ValueProblem as exc:
            problems.append(str(exc))
    if data.get("quiet_hours") is not None:
        try:
            quiet = _quiet_hours(data["quiet_hours"])
        except ValueProblem as exc:
            problems.append(str(exc))
    return Global(paused_until, quiet), problems


def write_global(paused_until: Optional[dt.datetime], quiet_hours: Optional[Mapping[str, Any]]) -> str:
    """The global rule to store. Raises ``ValueProblem`` when a part does not fit."""
    out: Dict[str, Any] = {"paused_until": None, "quiet_hours": None}
    if paused_until is not None:
        if paused_until.tzinfo is None:
            raise ValueProblem("paused_until must say its time zone offset")
        out["paused_until"] = paused_until.isoformat()
    if quiet_hours is not None:
        window = _quiet_hours(quiet_hours)
        out["quiet_hours"] = {
            "start": window.start.strftime("%H:%M"),
            "end": window.end.strftime("%H:%M"),
            "tz": window.tz,
        }
    return json.dumps(out, sort_keys=True, separators=(",", ":"))


# --- people -------------------------------------------------------------------------

_EMAIL = re.compile(r"[^@\s,;<>]+@[^@\s,;<>]+\.[^@\s,;<>]+")
# What ntfy accepts as a topic.
_TOPIC = re.compile(r"[A-Za-z0-9_-]{1,64}")


@dataclass(frozen=True)
class Person:
    """Someone a notification can go to: an e-mail address, and push topics by name."""

    id: str
    name: str = ""
    email: Optional[str] = None
    topics: Mapping[str, str] = field(default_factory=dict)

    def topic(self, name: str = DEFAULT_TOPIC) -> Optional[str]:
        """The topic of that name, or the person's default one."""
        return self.topics.get(name) or self.topics.get(DEFAULT_TOPIC)

    def __repr__(self) -> str:  # addresses and topics stay out of logs
        return f"Person(id={self.id!r})"


def _person(ident: str, raw: Any) -> Person:
    if not _NAME.fullmatch(ident) or ident == OWNER:
        raise ValueProblem("a person's id must be a short lower-case name, and not 'owner'")
    if not isinstance(raw, Mapping):
        raise ValueProblem(f"{ident} must have a name, an email or topics")
    name = raw.get("name") or ""
    if not isinstance(name, str):
        raise ValueProblem(f"{ident}: name must be text")
    email = raw.get("email")
    if email is not None and (not isinstance(email, str) or not _EMAIL.fullmatch(email.strip())):
        raise ValueProblem(f"{ident}: email is not an e-mail address")
    topics = raw.get("topics")
    if topics is None:
        topics = {}
    if not isinstance(topics, Mapping):
        raise ValueProblem(f"{ident}: topics must map a name to a topic")
    for key, topic in topics.items():
        if not isinstance(key, str) or not _NAME.fullmatch(key):
            raise ValueProblem(f"{ident}: a topic's name must be a short lower-case name")
        if not isinstance(topic, str) or not _TOPIC.fullmatch(topic):
            raise ValueProblem(f"{ident}: topic {key} is not an ntfy topic (letters, digits, - and _)")
    return Person(ident, name.strip(), email.strip() if email else None, dict(topics))


def read_people(raw: Optional[str]) -> Tuple[Dict[str, Person], List[str]]:
    """The people and what was wrong. An entry that does not fit is left out."""
    people: Dict[str, Person] = {}
    problems: List[str] = []
    if raw is None or not raw.strip():
        return people, problems
    try:
        data = json.loads(raw)
    except ValueError:
        return people, ["the people document is not JSON"]
    if not isinstance(data, Mapping):
        return people, ["the people document is not a JSON object"]
    for ident, entry in data.items():
        try:
            people[str(ident)] = _person(str(ident), entry)
        except ValueProblem as exc:
            problems.append(str(exc))
    return people, problems


def write_people(people: Mapping[str, Mapping[str, Any]]) -> str:
    """The people document to store. Raises ``ValueProblem`` for an entry
    that does not fit, or when it is longer than a parameter can hold."""
    out: Dict[str, Any] = {}
    problems: List[str] = []
    for ident, entry in people.items():
        try:
            person = _person(str(ident), entry)
        except ValueProblem as exc:
            problems.append(str(exc))
            continue
        out[person.id] = {"name": person.name, "email": person.email, "topics": dict(person.topics)}
    if problems:
        raise ValueProblem("; ".join(problems))
    text = json.dumps(out, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    if len(text) > DOC_LIMIT:
        raise ValueProblem(f"the people take {len(text)} characters; a parameter holds {DOC_LIMIT}")
    return text
