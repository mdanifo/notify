"""Send notification emails over SMTP (e.g. Gmail with an App Password).

:class:`EmailConfig` plus :func:`send_email`, and :func:`log_alert` as the
fallback for a scheduled run whose SMTP settings are not in place yet: the
message shows up in the logs instead of disappearing.

``send_email`` takes an optional HTML alternative, so a digest can render as a
table in a mail client and still read as plain text elsewhere. The HTML can
show inline images (charts), and the message can carry attachments, a reply
address and a sender name.
"""

from __future__ import annotations

import logging
import mimetypes
import os
import smtplib
import ssl
from dataclasses import dataclass
from email.message import EmailMessage
from email.utils import formataddr
from typing import Mapping, Optional

logger = logging.getLogger(__name__)


@dataclass
class EmailConfig:
    """Everything :func:`send_email` needs to deliver one message.

    ``from_address`` defaults to ``username``. Build one from
    :func:`notify.config.smtp_config` or by hand.
    """

    smtp_host: str
    smtp_port: int
    username: str
    password: str
    to_address: str
    from_address: Optional[str] = None

    def __post_init__(self) -> None:
        if not self.from_address:
            self.from_address = self.username


_IMAGE_STARTS = ((b"\x89PNG", "png"), (b"\xff\xd8", "jpeg"), (b"GIF8", "gif"))


def _image_subtype(data: bytes) -> str:
    return next((subtype for start, subtype in _IMAGE_STARTS if data.startswith(start)), "png")


def build_message(
    subject: str,
    body: str,
    config: EmailConfig,
    *,
    html_body: Optional[str] = None,
    images: Optional[Mapping[str, bytes]] = None,
    attachments: Optional[Mapping[str, bytes]] = None,
    reply_to: Optional[str] = None,
    from_name: Optional[str] = None,
) -> EmailMessage:
    """The message :func:`send_email` sends. Opens no connection."""
    if images and not html_body:
        raise ValueError("images are shown by the HTML body: pass html_body too")
    sender = config.from_address or config.username
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = formataddr((from_name, sender)) if from_name and "<" not in sender else sender
    msg["To"] = config.to_address
    if reply_to:
        msg["Reply-To"] = reply_to
    msg.set_content(body)
    if html_body:
        msg.add_alternative(html_body, subtype="html")
        html_part = msg.get_payload()[1]
        for cid, data in (images or {}).items():
            subtype = _image_subtype(data)
            html_part.add_related(
                data, maintype="image", subtype=subtype, cid=f"<{cid}>", disposition="inline", filename=f"{cid}.{subtype}"
            )
    for filename, data in (attachments or {}).items():
        kind = mimetypes.guess_type(filename)[0] or "application/octet-stream"
        maintype, _, subtype = kind.partition("/")
        msg.add_attachment(data, maintype=maintype, subtype=subtype, filename=os.path.basename(filename))
    return msg


def send_email(
    subject: str,
    body: str,
    config: EmailConfig,
    *,
    html_body: Optional[str] = None,
    images: Optional[Mapping[str, bytes]] = None,
    attachments: Optional[Mapping[str, bytes]] = None,
    reply_to: Optional[str] = None,
    from_name: Optional[str] = None,
) -> None:
    """Send an email notification.

    ``body`` is the plain-text content; ``html_body`` adds an HTML alternative,
    and the client picks the richest part it can render.

    ``images`` are shown inside the HTML: ``{"chart": png_bytes}`` is what
    ``<img src="cid:chart">`` shows. ``attachments`` are files by name:
    ``{"review.csv": csv_bytes}``. ``reply_to`` is where a reply goes when
    that is not the sender. ``from_name`` is the name shown beside the
    sender's address; the address itself is always the login's, or
    ``config.from_address``.

    Raises whatever smtplib raises (auth error, connection error), so a bad
    SMTP setup fails the job instead of dropping the message.
    """
    msg = build_message(
        subject,
        body,
        config,
        html_body=html_body,
        images=images,
        attachments=attachments,
        reply_to=reply_to,
        from_name=from_name,
    )

    context = ssl.create_default_context()
    with smtplib.SMTP(config.smtp_host, config.smtp_port) as server:
        server.starttls(context=context)
        server.login(config.username, config.password)
        server.send_message(msg)

    logger.info("Notification emailed", extra={"event": "email_sent", "to": config.to_address})


def log_alert(subject: str, body: str) -> None:
    """Fallback notifier for when no SMTP credentials are configured.

    Logs at WARNING, so a message that only ever gets logged stands out.
    """
    logger.warning(
        "Notification not emailed (SMTP not configured); logging instead",
        extra={"event": "email_logged", "subject": subject, "body": body},
    )
