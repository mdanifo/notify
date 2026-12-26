"""Read a project's settings: environment variable, then the central value,
then the manifest's default.

    from notify import settings

    cfg = settings.load("settings.yaml")
    pct = cfg.get("buy_now_discount_pct")      # typed: an int here
    if cfg.enabled("deal-alert"):              # skip the work when it is off
        ...

Nothing here fails because the central store does. A value that cannot be
read is the last one this process saw, or the default; a stored value that
does not fit its setting is ignored, with a warning, and the default is used.
The one thing that raises is a key the manifest does not declare
(``UnknownSetting``), so a typo fails a test instead of reading a default
forever.

An environment variable applies only to a setting that names one (``env:`` in
the manifest), and an empty one counts as unset.
"""

from __future__ import annotations

import datetime as dt
import logging
import os
import time
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

from .log import DynamoLog, NullLog, pick_log
from .manifest import (
    Doc,
    Global,
    Manifest,
    Rule,
    UnknownNotification,
    UnknownSetting,
    ValueProblem,
    load_manifest,
    read_doc,
    read_global,
)
from .sending import DeliveryError, SendResult, channels_ready, send
from .sources import FileSource, NullSource, SourceError, SsmSource, pick_source

logger = logging.getLogger(__name__)

MANIFEST_ENV = "NOTIFY_MANIFEST"
TTL_ENV = "NOTIFY_SETTINGS_TTL"
DEFAULT_MANIFEST = "settings.yaml"

__all__ = [
    "Settings",
    "load",
    "DeliveryError",
    "SendResult",
    "FileSource",
    "NullSource",
    "SsmSource",
    "NullLog",
    "DynamoLog",
    "SourceError",
    "UnknownSetting",
    "UnknownNotification",
]


def _utcnow() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


class Settings:
    """A project's settings and notification rules, resolved on each call.

    ``ttl`` is how long a value read from the source is reused, in seconds;
    by default the source's own (15 for Parameter Store, none for a synced
    file, which is read again when it changes), or ``NOTIFY_SETTINGS_TTL``.
    ``log`` is where sends are recorded; by default what ``NOTIFY_LOG_TABLE``
    asks for, which is nowhere when it is not set (``notify.log``).
    """

    def __init__(
        self,
        manifest: Manifest,
        source: Any = None,
        *,
        env: Optional[Mapping[str, str]] = None,
        ttl: Optional[float] = None,
        clock: Callable[[], float] = time.monotonic,
        now: Callable[[], dt.datetime] = _utcnow,
        log: Any = None,
    ) -> None:
        self.manifest = manifest
        self.source = source if source is not None else NullSource()
        self._env = os.environ if env is None else env
        self.log = log if log is not None else pick_log(self._env)
        if ttl is None:
            ttl = float(getattr(self.source, "ttl", 0.0))
            override = self._env.get(TTL_ENV, "").strip()
            if override:
                try:
                    ttl = max(0.0, float(override))
                except ValueError:
                    logger.warning("%s is not a number of seconds; ignored", TTL_ENV)
        self._ttl = ttl
        self._clock = clock
        self._now = now
        # name -> (value, when it was read). Kept past the ttl as the last known good.
        self._cache: Dict[str, Tuple[Optional[str], float]] = {}
        self._parsed: Dict[str, Tuple[Optional[str], Any]] = {}
        self._warned: set = set()

    # --- reading the source ----------------------------------------------------------

    def _warn_once(self, key: Any, message: str, *args: Any, **extra: Any) -> None:
        if key in self._warned:
            return
        self._warned.add(key)
        logger.warning(message, *args, extra=extra)

    def _read(self, name: str) -> Optional[str]:
        """The parameter's value, or None when it is not set or was never readable."""
        cached = self._cache.get(name)
        now = self._clock()
        if cached is not None and self._ttl > 0 and now - cached[1] < self._ttl:
            return cached[0]
        try:
            value = self.source.parameter(name)
        except SourceError as exc:
            self._warn_once(
                ("source", name),
                "Central settings could not be read (%s); using the last known value or the default",
                exc,
                event="settings_source_error",
                parameter=name,
            )
            if cached is None:
                # Remember the miss for a ttl too, so an outage is not a call per lookup.
                self._cache[name] = (None, now)
                return None
            self._cache[name] = (cached[0], now)
            return cached[0]
        self._warned.discard(("source", name))
        self._cache[name] = (value, now)
        return value

    def _unreadable(self, names: Any) -> bool:
        """Whether the last attempt to read any of these parameters failed
        (as opposed to finding it not set)."""
        return any(("source", name) in self._warned for name in names)

    def refresh(self) -> None:
        """Forget what was read, so the next lookup asks the source again.

        The last known values are kept for the case that it cannot answer.
        """
        self._cache = {name: (value, float("-inf")) for name, (value, _) in self._cache.items()}

    def _doc(self) -> Doc:
        raw = self._read(self.manifest.doc_parameter)
        held = self._parsed.get("doc")
        if held is not None and held[0] == raw:
            return held[1]
        doc = read_doc(self.manifest, raw)
        for problem in doc.problems:
            # Said once per distinct problem; it stays wrong until someone fixes it.
            self._warn_once(
                ("doc", problem),
                "Stored setting ignored: %s",
                problem,
                event="settings_value_ignored",
                project=self.manifest.project,
            )
        self._parsed["doc"] = (raw, doc)
        return doc

    def global_rule(self) -> Global:
        """The pause and quiet hours that apply to every project."""
        raw = self._read(self.manifest.global_parameter)
        held = self._parsed.get("global")
        if held is not None and held[0] == raw:
            return held[1]
        rule, problems = read_global(raw)
        for problem in problems:
            self._warn_once(("global", problem), "Global rule ignored in part: %s", problem)
        self._parsed["global"] = (raw, rule)
        return rule

    # --- settings ----------------------------------------------------------------------

    def resolve(self, key: str) -> Tuple[Any, str]:
        """A setting's value and where it came from: ``env``, ``central`` or ``default``."""
        setting = self.manifest.setting(key)
        if setting.env:
            raw = self._env.get(setting.env, "")
            if raw != "":
                try:
                    return setting.parse(raw), "env"
                except ValueProblem as exc:
                    self._warn_once(
                        ("env", key),
                        "Environment variable %s ignored: %s",
                        setting.env,
                        exc,
                        event="settings_env_ignored",
                    )
        name = self.manifest.parameter(setting)
        if name is not None:
            raw = self._read(name)
            if raw is not None and raw != "":
                try:
                    return setting.parse(raw), "central"
                except ValueProblem as exc:
                    self._warn_once(
                        ("param", key),
                        "Stored setting ignored: %s",
                        exc,
                        event="settings_value_ignored",
                        project=self.manifest.project,
                    )
        else:
            doc = self._doc()
            if key in doc.settings:
                return doc.settings[key], "central"
        return setting.default, "default"

    def get(self, key: str) -> Any:
        """The setting's value, typed as the manifest declares it.

        Raises ``UnknownSetting`` for a key the manifest does not declare.
        """
        value = self.resolve(key)[0]
        return list(value) if isinstance(value, list) else value

    def describe(self) -> List[Dict[str, Any]]:
        """Every setting with its value and origin. A secret shows only whether it is set."""
        out = []
        for setting in self.manifest.settings:
            value, origin = self.resolve(setting.key)
            shown = ("(set)" if value else None) if setting.secret else setting.to_json(value)
            out.append({"key": setting.key, "type": setting.type, "value": shown, "origin": origin})
        return out

    # --- notifications -----------------------------------------------------------------

    def rule(self, notification_id: str) -> Rule:
        """How this notification is delivered now: its default, with what was changed centrally."""
        notification = self.manifest.notification(notification_id)
        return notification.effective(self._doc().notifications.get(notification.id))

    def paused(self, now: Optional[dt.datetime] = None) -> bool:
        return self.global_rule().paused(now or self._now())

    def quiet_now(self, now: Optional[dt.datetime] = None) -> bool:
        """Whether it is quiet hours. For a job that holds something back itself."""
        return self.global_rule().quiet(now or self._now())

    def enabled(self, notification_id: str, now: Optional[dt.datetime] = None) -> bool:
        """Whether a send of this notification would go out now: it is on and
        nothing is paused. A critical notification always is."""
        notification = self.manifest.notification(notification_id)
        if notification.critical:
            return True
        return self.rule(notification_id).enabled and not self.paused(now)

    def send(self, notification_id: str, subject: str, body: str, **options: Any) -> SendResult:
        """Send a declared notification by its central rule: see ``notify.sending``.

        Options: ``html``, ``url``, ``images``, ``attachments``, ``reply_to``,
        ``from_name``, ``channels``, ``priority``, ``tags``, ``urgent``,
        ``fallback``, ``fallback_topic``, ``raise_errors``. Raises
        ``DeliveryError`` when nothing went out and nothing said it should not.
        """
        return send(self, notification_id, subject, body, **options)

    def channels_ready(self) -> Dict[str, bool]:
        """Which channels could deliver to the project's own recipient right now."""
        return channels_ready(self)


def load(
    path: Any = None,
    *,
    source: Any = None,
    env: Optional[Mapping[str, str]] = None,
) -> Settings:
    """Read the manifest and connect it to its source.

    ``path`` defaults to ``$NOTIFY_MANIFEST``, else ``settings.yaml`` in the
    working directory. ``source`` defaults to what the environment asks for
    (``notify.sources.pick_source``). Raises ``ManifestError`` when the
    manifest is missing or not valid: that is a mistake in the project, to be
    found when it starts, not a failure of the settings service.
    """
    env = os.environ if env is None else env
    manifest = load_manifest(path or env.get(MANIFEST_ENV) or DEFAULT_MANIFEST)
    if source is None:
        source = pick_source(manifest.project, env)
    return Settings(manifest, source, env=env)
