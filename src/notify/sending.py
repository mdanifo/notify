"""Send a declared notification by its central rule.

    result = cfg.send("deal-alert", "Cleats in stock", "Size 10, $89", url="https://...")

The rule says whether it goes out, on which channels, to whom and how loudly;
the caller says what happened. In order:

1. **Off or paused.** A notification that is switched off, or sent while
   everything is paused, is not sent: the result says ``suppressed``. Neither
   applies to a ``critical`` notification or to ``urgent=True``.
2. **Channels.** The rule's, or those of them the caller asks for
   (``channels=``): an application that lets each item choose push or e-mail
   passes that choice, and the rule still decides what is allowed. If none of
   the asked-for channels is allowed, the rule's are used: a notification is
   not dropped because the two disagree.
3. **Quiet hours.** A push during quiet hours is delivered at low priority,
   which makes no sound or vibration. Nothing is held back, so nothing needs
   retrying. E-mail is not affected. A rule may ignore quiet hours;
   ``critical`` and ``urgent`` always do.
4. **Recipients.** Each name in the rule's ``to`` is looked up in the people
   document. ``owner``, and anyone not found there, is the project's own
   alert recipient: ``ALERT_EMAIL_TO`` or ``alert-email/to``, and
   ``NTFY_TOPIC`` or ``ntfy/topic``, under the project's prefix, then the
   shared one. So a project works before anyone is listed centrally. When none
   of these names a topic, or the central settings cannot be read, it is the
   caller's ``fallback_topic``.
5. **Fallback.** When every channel tried has failed, the rule's other
   channels are tried, and for a ``critical`` notification any channel is.

If nothing went out and the notification was not suppressed, its subject and
text are logged at ERROR (event ``notification_undelivered``), so they are not
lost, and ``DeliveryError`` is raised: a job that cannot notify should fail
loudly. A partial delivery returns normally, with what failed in the result.

Every call that gets this far is recorded when ``NOTIFY_LOG_TABLE`` is set, also
one that was suppressed or failed: see ``notify.log``.

A channel's reason tells "is not configured" from "could not be read from the
central settings": the second is an outage or a missing permission, not a
missing value.
"""

from __future__ import annotations

import datetime as dt
import logging
from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from .email import EmailConfig, send_email
from .log import safely
from .manifest import CHANNELS, OWNER, Person, Rule, read_people
from .push import DEFAULT_URL, PRIORITIES, PushConfig, PushError, quieter, send_push

logger = logging.getLogger(__name__)

DEFAULT_SMTP_HOST = "smtp.gmail.com"
DEFAULT_SMTP_PORT = 587


@dataclass(frozen=True)
class SendResult:
    """What happened to one send.

    ``sent`` lists the channels that delivered; ``failed`` the channels that
    did not, each with a reason; ``suppressed`` is ``off`` or ``paused`` when
    nothing was attempted. ``quiet`` says a push went out silently. True when
    something was delivered.
    """

    notification: str
    sent: Tuple[str, ...] = ()
    failed: Tuple[Tuple[str, str], ...] = ()
    suppressed: Optional[str] = None
    quiet: bool = False

    def __bool__(self) -> bool:
        return bool(self.sent)


class NotConfigured(Exception):
    """A channel has no recipient or no login. Its message is safe to log."""


class DeliveryError(Exception):
    """Nothing was delivered, and nothing said it should not be."""

    def __init__(self, result: SendResult) -> None:
        self.result = result
        reasons = "; ".join(f"{channel}: {reason}" for channel, reason in result.failed) or "no channel to send on"
        super().__init__(f"{result.notification} was not delivered ({reasons})")


def _first(cfg: Any, env_var: str, names: Sequence[str]) -> Optional[str]:
    """An environment variable, then each parameter in order. Empty counts as unset."""
    value = cfg._env.get(env_var, "")
    if value:
        return value
    for name in names:
        value = cfg._read(name)
        if value:
            return value
    return None


def _both(cfg: Any, leaf: str, shared_first: bool = False) -> List[str]:
    """The parameter ``leaf`` under the project's prefix and the shared one.

    Credentials are read shared-first, so rotating the shared one reaches
    every project and a stale per-project copy is ignored; the rest
    project-first, so a project can say where its own mail goes.
    """
    names = [f"{cfg.manifest.prefix}/{leaf}", f"{cfg.manifest.shared_prefix}/{leaf}"]
    return names[::-1] if shared_first else names


def _absent(cfg: Any, names: Sequence[str], not_set: str, thing: str) -> NotConfigured:
    """Why a value is missing: nobody set it, or its store did not answer."""
    if cfg._unreadable(names):
        return NotConfigured(f"{thing} could not be read from the central settings")
    return NotConfigured(not_set)


def _people(cfg: Any) -> Dict[str, Person]:
    raw = cfg._read(cfg.manifest.people_parameter)
    held = cfg._parsed.get("people")
    if held is not None and held[0] == raw:
        return held[1]
    people, problems = read_people(raw)
    for problem in problems:
        cfg._warn_once(("people", problem), "A person is left out: %s", problem)
    cfg._parsed["people"] = (raw, people)
    return people


def _recipients(cfg: Any, rule: Any, channel: str, fallback: Optional[str] = None) -> List[str]:
    """The addresses (or topics) the rule's people have for this channel."""
    people = _people(cfg) if any(name != OWNER for name in rule.to) else {}
    found: List[str] = []
    owner_needed = False
    for name in rule.to:
        person = people.get(name)
        value = None
        if person is not None:
            value = person.email if channel == "email" else person.topic(rule.topic)
        elif name != OWNER:
            cfg._warn_once(
                ("recipient", name),
                "Recipient %s is not listed; sending to the project's own recipient instead",
                name,
                event="notification_recipient_unknown",
            )
        if value is None:
            owner_needed = True
        elif value not in found:
            found.append(value)
    if owner_needed:
        if channel == "email":
            own = _first(cfg, "ALERT_EMAIL_TO", _both(cfg, "alert-email/to"))
        else:
            own = _first(cfg, "NTFY_TOPIC", _both(cfg, "ntfy/topic"))
        own = own or fallback
        if own and own not in found:
            found.append(own)
    return found


def _send_email(
    cfg: Any, rule: Any, subject: str, body: str, html: Optional[str], url: Optional[str], extras: Mapping[str, Any]
) -> None:
    to = _recipients(cfg, rule, "email")
    if not to:
        names = _both(cfg, "alert-email/to") + [cfg.manifest.people_parameter]
        raise _absent(cfg, names, "no e-mail recipient is configured", "the e-mail recipient")
    login = _both(cfg, "smtp/username", shared_first=True) + _both(cfg, "smtp/password", shared_first=True)
    username = _first(cfg, "SMTP_USERNAME", login[:2])
    password = _first(cfg, "SMTP_PASSWORD", login[2:])
    if not (username and password):
        raise _absent(cfg, login, "the mail login is not configured", "the mail login")
    port = _first(cfg, "SMTP_PORT", _both(cfg, "smtp/port"))
    config = EmailConfig(
        smtp_host=_first(cfg, "SMTP_HOST", _both(cfg, "smtp/host")) or DEFAULT_SMTP_HOST,
        smtp_port=int(port) if port and port.strip().isdigit() else DEFAULT_SMTP_PORT,
        username=username,
        password=password,
        to_address=", ".join(to),
        from_address=_first(cfg, "ALERT_EMAIL_FROM", _both(cfg, "alert-email/from")),
    )
    if url and url not in body:
        body = f"{body.rstrip()}\n\n{url}\n"
    # Only what the caller gave is passed on, so a stand-in written for the short call still fits.
    send_email(subject, body, config, html_body=html, **extras)


def _send_push(
    cfg: Any,
    rule: Any,
    subject: str,
    body: str,
    url: Optional[str],
    priority: str,
    tags: Sequence[str],
    fallback_topic: Optional[str],
) -> None:
    topics = _recipients(cfg, rule, "push", fallback_topic)
    if not topics:
        names = _both(cfg, "ntfy/topic") + [cfg.manifest.people_parameter]
        raise _absent(cfg, names, "no push topic is configured", "the push topic")
    server = _first(cfg, "NTFY_URL", _both(cfg, "ntfy/url")) or DEFAULT_URL
    token = _first(cfg, "NTFY_TOKEN", _both(cfg, "ntfy/token", shared_first=True))
    # One person's dead topic does not stop the others': the channel has
    # failed only when the push reached nobody.
    reached, error = 0, None
    for topic in topics:
        try:
            send_push(subject, body, PushConfig(topic, server, token), priority=priority, tags=tags, click=url)
        except PushError as exc:
            error = error or exc
        else:
            reached += 1
    if error is not None:
        if not reached:
            raise error
        logger.warning(
            "A push reached %d of %d topics",
            reached,
            len(topics),
            extra={"event": "notification_push_partial", "reason": str(error)},
        )


def _reason(exc: BaseException) -> str:
    """Why a channel failed, for a log line and the result. Our own messages
    are safe to repeat; anything else is named by its type only, because an
    SMTP or socket error can quote an address."""
    if isinstance(exc, (PushError, NotConfigured)):
        return str(exc)
    return type(exc).__name__


def send(
    cfg: Any,
    notification_id: str,
    subject: str,
    body: str,
    *,
    html: Optional[str] = None,
    url: Optional[str] = None,
    images: Optional[Mapping[str, bytes]] = None,
    attachments: Optional[Mapping[str, bytes]] = None,
    reply_to: Optional[str] = None,
    from_name: Optional[str] = None,
    channels: Optional[Sequence[str]] = None,
    priority: Optional[str] = None,
    tags: Sequence[str] = (),
    urgent: bool = False,
    fallback: bool = True,
    fallback_topic: Optional[str] = None,
    raise_errors: bool = True,
    now: Optional[dt.datetime] = None,
) -> SendResult:
    """Send a declared notification. See the module's docstring for the rules.

    ``cfg`` is a ``notify.settings.Settings``; ``cfg.send(...)`` is the same call.
    """
    notification = cfg.manifest.notification(notification_id)
    if images and not html:
        raise ValueError("images are shown by the HTML body: pass html too")
    given = {"images": images, "attachments": attachments, "reply_to": reply_to, "from_name": from_name}
    extras = {name: value for name, value in given.items() if value}
    if priority is not None and priority not in PRIORITIES:
        raise ValueError(f"priority must be one of: {', '.join(PRIORITIES)}")
    asked = tuple(channels or ())
    if any(channel not in CHANNELS for channel in asked):
        raise ValueError(f"channels may only hold: {', '.join(CHANNELS)}")
    now = now or cfg._now()
    rule = cfg.rule(notification_id)
    rules = cfg.global_rule()
    exempt = notification.critical or urgent

    def done(result: SendResult) -> SendResult:
        logger.info(
            "Notification %s",
            "suppressed" if result.suppressed else "sent" if result.sent else "not delivered",
            extra={
                "event": "notification_suppressed" if result.suppressed else "notification_sent",
                "notification": notification.id,
                "project": cfg.manifest.project,
                "channels": list(result.sent),
                "failed": [channel for channel, _ in result.failed],
                "suppressed": result.suppressed,
                "quiet": result.quiet,
            },
        )
        safely(cfg.log, cfg.manifest.project, result, now)
        return result

    if not exempt:
        if not rule.enabled:
            return done(SendResult(notification.id, suppressed="off"))
        if rules.paused(now):
            return done(SendResult(notification.id, suppressed="paused"))

    level = "urgent" if urgent else (priority or rule.priority)
    quiet = not exempt and rule.quiet_hours == "respect" and rules.quiet(now)
    push_level = quieter(level) if quiet else level

    first = [c for c in asked if c in rule.channels] or list(rule.channels)
    later = [c for c in rule.channels if c not in first]
    if notification.critical:
        later += [c for c in CHANNELS if c not in first and c not in later]

    sent: List[str] = []
    failed: List[Tuple[str, str]] = []
    went_quietly = False

    def attempt(channel: str) -> None:
        nonlocal went_quietly
        try:
            if channel == "email":
                _send_email(cfg, rule, subject, body, html, url, extras)
            else:
                _send_push(cfg, rule, subject, body, url, push_level, tags, fallback_topic)
                went_quietly = went_quietly or push_level != level
        except Exception as exc:
            reason = _reason(exc)
            failed.append((channel, reason))
            logger.warning(
                "Notification channel failed",
                extra={
                    "event": "notification_channel_failed",
                    "notification": notification.id,
                    "channel": channel,
                    "reason": reason,
                },
            )
        else:
            sent.append(channel)

    for channel in first:
        attempt(channel)
    if not sent and fallback:
        for channel in later:
            attempt(channel)
            if sent:
                break

    result = done(SendResult(notification.id, tuple(sent), tuple(failed), quiet=went_quietly))
    if not result.sent:
        # The last resort: what was to be said is at least in the log.
        logger.error(
            "Notification not delivered; its text is in this record",
            extra={
                "event": "notification_undelivered",
                "notification": notification.id,
                "project": cfg.manifest.project,
                "subject": subject,
                "body": body,
            },
        )
        if raise_errors:
            raise DeliveryError(result)
    return result


def channels_ready(cfg: Any) -> Dict[str, bool]:
    """Which channels could deliver to the project's own recipient right now:
    the mail login and a recipient for ``email``, a topic for ``push``. For a
    health check or a status line; it sends nothing."""
    owner = Rule()
    mail = bool(
        _recipients(cfg, owner, "email")
        and _first(cfg, "SMTP_USERNAME", _both(cfg, "smtp/username", shared_first=True))
        and _first(cfg, "SMTP_PASSWORD", _both(cfg, "smtp/password", shared_first=True))
    )
    return {"email": mail, "push": bool(_recipients(cfg, owner, "push"))}
