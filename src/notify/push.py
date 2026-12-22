"""Send a push notification to a phone through ntfy.

    from notify.push import PushConfig, send_push

    send_push("Backup failed", "restic exited 1", PushConfig(topic=topic),
              priority="high", tags=["warning"], click="https://...")

On the public server a topic has no access control: whoever knows its name
can read and publish to it. So the topic is a secret, like a password, and
nothing here puts it in a log line or an error message. The token of an
access-controlled server is treated the same way.

Published as JSON to the server's root, which carries any character a title
can; ntfy's header form is latin-1 only.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable, Dict, Optional, Sequence
from urllib.parse import urlsplit

DEFAULT_URL = "https://ntfy.sh"
PRIORITIES = {"min": 1, "low": 2, "default": 3, "high": 4, "urgent": 5}
TIMEOUT_SECONDS = 10
# ntfy turns a longer message into an attachment; a notification should be short anyway.
MAX_MESSAGE = 3500
_LOCAL_HOSTS = ("localhost", "127.0.0.1", "::1")


class PushError(Exception):
    """The push did not go out. The message never holds the topic, the token
    or the server's address."""


@dataclass
class PushConfig:
    """Where a push goes. ``token`` is for an access-controlled server."""

    topic: str
    url: str = DEFAULT_URL
    token: Optional[str] = None

    def __repr__(self) -> str:  # a dataclass would print the topic
        return "PushConfig(topic=(secret))"


def quieter(priority: str, ceiling: str = "low") -> str:
    """``priority``, lowered to ``ceiling`` if it is above it. At ``low`` and
    below ntfy delivers without sound or vibration."""
    return priority if PRIORITIES[priority] <= PRIORITIES[ceiling] else ceiling


def _server(url: str) -> str:
    parts = urlsplit(url.strip())
    if parts.scheme == "https" and parts.hostname:
        return url.strip().rstrip("/")
    if parts.scheme == "http" and parts.hostname in _LOCAL_HOSTS:
        return url.strip().rstrip("/")
    # Plain http would send the topic, and the message, in the clear.
    raise PushError("the push server's address must start with https://")


def send_push(
    title: str,
    message: str,
    config: PushConfig,
    *,
    priority: str = "default",
    tags: Sequence[str] = (),
    click: Optional[str] = None,
    timeout: float = TIMEOUT_SECONDS,
    opener: Optional[Callable[..., Any]] = None,
) -> None:
    """Publish one notification. Raises ``PushError`` when it does not go
    out, so a job that cannot notify fails instead of carrying on unheard."""
    if priority not in PRIORITIES:
        raise PushError(f"priority must be one of: {', '.join(PRIORITIES)}")
    if not config.topic or not config.topic.strip():
        raise PushError("no push topic is configured")
    if len(message) > MAX_MESSAGE:
        message = message[: MAX_MESSAGE - 1].rstrip() + "…"
    payload: Dict[str, Any] = {
        "topic": config.topic.strip(),
        "title": title,
        "message": message,
        "priority": PRIORITIES[priority],
    }
    if tags:
        payload["tags"] = list(tags)
    if click:
        payload["click"] = click
    headers = {"Content-Type": "application/json"}
    if config.token:
        headers["Authorization"] = f"Bearer {config.token}"
    request = urllib.request.Request(
        _server(config.url), data=json.dumps(payload).encode("utf-8"), headers=headers, method="POST"
    )
    try:
        with (opener or urllib.request.urlopen)(request, timeout=timeout) as response:
            response.read()
    except urllib.error.HTTPError as exc:
        raise PushError(f"the push server answered {exc.code}") from None
    except Exception as exc:
        # The exception's own text can repeat the address, which holds nothing
        # secret here (the topic is in the body) but names the server.
        raise PushError(f"the push could not be sent ({type(exc).__name__})") from None
