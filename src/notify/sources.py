"""Where centrally changed values are read from.

Every source answers one question: what does the parameter with this name
hold? ``None`` means it is not set. ``SourceError`` means the store could not
be asked, which is a different thing: the caller then keeps the last value it
saw instead of falling back to a default.

* ``SsmSource``: AWS Systems Manager Parameter Store. For Lambda functions
  and anything else with AWS credentials.
* ``FileSource``: a JSON file a sync job keeps up to date, for a machine
  whose jobs hold no AWS credentials::

      {"v": 1, "synced_at": "2026-12-22T16:00:00+00:00",
       "parameters": {"/example/prod/settings": "{...}", ...}}

  The file is read again whenever it changes, so a change reaches a running
  service as soon as the sync has written it.
* ``NullSource``: nothing is set anywhere. For tests, and for a project that
  has declared its settings but is not connected yet: every setting is then
  its environment variable or its default.

``pick_source`` chooses one from the environment.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import os
from pathlib import Path
from typing import Any, Mapping, Optional

logger = logging.getLogger(__name__)

SOURCE_ENV = "NOTIFY_SETTINGS_SOURCE"
DIR_ENV = "NOTIFY_SETTINGS_DIR"
FILE_NAME = "settings.json"
# How long a value read from Parameter Store is reused inside one process.
# A job that starts, runs and exits reads fresh every run; this bounds the
# calls a long-lived process makes.
SSM_TTL_SECONDS = 15.0
# A synced file older than this is still used, and says so in the log once.
STALE_AFTER_SECONDS = 3600.0


class SourceError(Exception):
    """The store could not be read. Not the same as: it holds no value."""


class NullSource:
    name = "none"
    ttl = 0.0

    def parameter(self, name: str) -> Optional[str]:
        return None


def _error_code(exc: BaseException) -> str:
    response = getattr(exc, "response", None)
    if isinstance(response, Mapping):
        error = response.get("Error")
        if isinstance(error, Mapping):
            return str(error.get("Code", ""))
    return ""


class SsmSource:
    name = "ssm"
    ttl = SSM_TTL_SECONDS

    def __init__(self, client: Any = None) -> None:
        self._client = client

    def _ssm(self) -> Any:
        if self._client is None:
            from .config import _ssm  # shares smtp_config's client

            self._client = _ssm()
        return self._client

    def parameter(self, name: str) -> Optional[str]:
        try:
            response = self._ssm().get_parameter(Name=name, WithDecryption=True)
        except Exception as exc:
            code = _error_code(exc)
            if code == "ParameterNotFound":
                return None
            # The exception's text can repeat a request; its type and AWS's
            # error code say enough.
            raise SourceError(f"Parameter Store: {code or type(exc).__name__}") from None
        value = response["Parameter"]["Value"]
        return value if isinstance(value, str) else None


class FileSource:
    name = "file"
    ttl = 0.0  # the file's own modification time says when to read it again

    def __init__(self, path: Any, *, stale_after: float = STALE_AFTER_SECONDS) -> None:
        self.path = Path(path)
        self._stale_after = stale_after
        self._stamp: Optional[tuple] = None
        self._parameters: Mapping[str, Any] = {}

    def _load(self) -> Mapping[str, Any]:
        try:
            stat = os.stat(self.path)
        except OSError:
            raise SourceError(f"no synced settings at {self.path}") from None
        stamp = (stat.st_mtime_ns, stat.st_size, stat.st_ino)
        if stamp == self._stamp:
            return self._parameters
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raise SourceError(f"the synced settings at {self.path} cannot be read") from None
        parameters = data.get("parameters") if isinstance(data, Mapping) else None
        if not isinstance(parameters, Mapping):
            raise SourceError(f"the synced settings at {self.path} hold no parameters")
        self._warn_if_stale(data.get("synced_at"))
        self._stamp, self._parameters = stamp, parameters
        return parameters

    def _warn_if_stale(self, synced_at: Any) -> None:
        try:
            when = dt.datetime.fromisoformat(str(synced_at).replace("Z", "+00:00"))
            age = (dt.datetime.now(dt.timezone.utc) - when).total_seconds()
        except (ValueError, TypeError):
            return
        if age > self._stale_after:
            logger.warning(
                "Synced settings are old; using them anyway",
                extra={"event": "settings_stale", "path": str(self.path), "age_seconds": int(age)},
            )

    def parameter(self, name: str) -> Optional[str]:
        value = self._load().get(name)
        return value if isinstance(value, str) else None


def settings_file(project: str, env: Optional[Mapping[str, str]] = None) -> Path:
    """Where a project's synced settings are: ``$NOTIFY_SETTINGS_DIR/settings.json``
    when that is set (a container mounts its project's folder there), else
    ``~/.config/danifo-settings/<project>/settings.json``.

    One folder per project, and never a single mounted file: the sync replaces
    the file, and a container that mounted the file itself would go on seeing
    the old one.
    """
    env = os.environ if env is None else env
    folder = env.get(DIR_ENV, "").strip()
    if folder:
        return Path(folder) / FILE_NAME
    home = env.get("HOME") or str(Path.home())
    return Path(home) / ".config" / "danifo-settings" / project / FILE_NAME


def pick_source(project: str, env: Optional[Mapping[str, str]] = None) -> Any:
    """The source the environment asks for.

    ``NOTIFY_SETTINGS_SOURCE`` is ``ssm``, ``file`` or ``none``. Unset: ``ssm``
    inside a Lambda function, ``file`` when the project's synced file exists,
    else ``none``. Test suites should set ``none``, so a run on a machine that
    has synced files does not read production's settings.
    """
    env = os.environ if env is None else env
    choice = env.get(SOURCE_ENV, "").strip().lower()
    path = settings_file(project, env)
    if choice == "none":
        return NullSource()
    if choice == "ssm":
        return SsmSource()
    if choice == "file":
        return FileSource(path)
    if choice:
        raise ValueError(f"{SOURCE_ENV} must be ssm, file or none, got {choice!r}")
    if env.get("AWS_LAMBDA_FUNCTION_NAME"):
        return SsmSource()
    if path.is_file():
        return FileSource(path)
    logger.info(
        "No central settings source; using environment variables and defaults",
        extra={"event": "settings_source_none", "project": project},
    )
    return NullSource()
