"""A record of each send, for the settings page: what went out, when and how.

``cfg.send`` writes one row per call when ``NOTIFY_LOG_TABLE`` names a
DynamoDB table, and nothing otherwise. A row says which notification it was,
which channels delivered, which failed and why, or that it was switched off
or paused. It never holds the subject, the text, an address or a topic.

    pk       sent#<project>
    sk       <when, UTC, to the microsecond>#<random>
    at, notification, sent, failed, suppressed, quiet
    expires  when DynamoDB may delete it: 90 days later (the table's TTL)

The partition is the project's own, so its role can be limited to its rows::

    dynamodb:PutItem on the table, dynamodb:LeadingKeys = sent#<project>

The log is never in the way of a notification: it is written after the send,
waits a few seconds at most, and a failure is one warning.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import os
import uuid
from typing import Any, Mapping, Optional

logger = logging.getLogger(__name__)

TABLE_ENV = "NOTIFY_LOG_TABLE"
PARTITION = "sent#"
KEEP_DAYS = 90
MAX_REASON = 200


class NullLog:
    """Records nothing."""

    def record(self, project: str, result: Any, now: dt.datetime) -> None:
        return None


class DynamoLog:
    def __init__(self, table: str, client: Any = None) -> None:
        self.table = table
        self._client = client

    def _dynamodb(self) -> Any:
        if self._client is None:
            import boto3  # optional dependency; only needed to record
            from botocore.config import Config

            self._client = boto3.client(
                "dynamodb",
                region_name=os.getenv("AWS_REGION"),
                # A job must not hang on its log.
                config=Config(connect_timeout=2, read_timeout=2, retries={"total_max_attempts": 2}),
            )
        return self._client

    def record(self, project: str, result: Any, now: dt.datetime) -> None:
        """Write the row. Raises what the client raises: ``safely`` is for callers."""
        at = now.astimezone(dt.timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")
        failed = [{"channel": channel, "reason": reason[:MAX_REASON]} for channel, reason in result.failed]
        item = {
            "pk": {"S": f"{PARTITION}{project}"},
            "sk": {"S": f"{at}#{uuid.uuid4().hex[:8]}"},
            "at": {"S": at},
            "notification": {"S": result.notification},
            "sent": {"S": json.dumps(list(result.sent))},
            "failed": {"S": json.dumps(failed)},
            "quiet": {"BOOL": bool(result.quiet)},
            "expires": {"N": str(int((now + dt.timedelta(days=KEEP_DAYS)).timestamp()))},
        }
        if result.suppressed:
            item["suppressed"] = {"S": result.suppressed}
        self._dynamodb().put_item(TableName=self.table, Item=item)


def pick_log(env: Optional[Mapping[str, str]] = None) -> Any:
    """The log the environment asks for: ``NOTIFY_LOG_TABLE``'s, or none."""
    table = (os.environ if env is None else env).get(TABLE_ENV, "").strip()
    return DynamoLog(table) if table else NullLog()


def safely(log: Any, project: str, result: Any, now: dt.datetime) -> None:
    """Record a send. Whatever goes wrong, the send has happened and stands."""
    try:
        log.record(project, result, now)
    except Exception as exc:
        # The type only: a client's error can repeat the request.
        logger.warning(
            "Notification not recorded (%s)",
            type(exc).__name__,
            extra={"event": "notification_not_recorded", "notification": result.notification, "project": project},
        )
