"""notify: settings and notifications shared by the personal projects.

A project that declares its settings and notifications in ``settings.yaml``:

    from notify import settings

    cfg = settings.load()
    pct = cfg.get("buy_now_discount_pct")
    cfg.send("deal-alert", "In stock", "Size 10", url="https://...")

The helpers underneath, for a caller that does its own deciding:

    from notify import EmailConfig, send_email, log_alert, smtp_config
    from notify import PushConfig, send_push

    cfg = smtp_config(prefix="/my-project/prod")   # env vars or SSM
    if cfg:
        send_email("Subject", "body text", EmailConfig(**cfg), html_body="<p>hi</p>")
    else:
        log_alert("Subject", "body text")          # SMTP not configured yet
"""

from __future__ import annotations

from .config import smtp_config
from .email import EmailConfig, log_alert, send_email
from .push import PushConfig, PushError, send_push

__all__ = [
    "EmailConfig",
    "send_email",
    "log_alert",
    "smtp_config",
    "PushConfig",
    "PushError",
    "send_push",
]

__version__ = "0.4.1"
