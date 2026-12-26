"""The record of each send (notify.log)."""

import datetime as dt
import json
import logging
import sys
import types

import pytest

from notify import sending, settings
from notify.log import DynamoLog, NullLog, pick_log
from notify.manifest import parse_manifest
from notify.push import PushError
from notify.sending import DeliveryError

NOW = dt.datetime(2026, 12, 26, 14, 30, tzinfo=dt.timezone.utc)
TOPIC = "example-topic-9f2c1b7a"
ADDRESS = "alex@example.com"
ENV = {
    "SMTP_USERNAME": "sender@example.com",
    "SMTP_PASSWORD": "not-a-real-password",
    "ALERT_EMAIL_TO": ADDRESS,
    "NTFY_TOPIC": TOPIC,
}
MANIFEST = parse_manifest(
    {
        "project": "example",
        "prefix": "/example/prod",
        "notifications": [
            {"id": "deal", "title": "A deal", "default": {"channels": ["push", "email"], "to": ["owner"]}},
            {"id": "hushed", "title": "Off", "default": {"enabled": False, "channels": ["push"], "to": ["owner"]}},
        ],
    }
)


class Table:
    def __init__(self, error=None):
        self.error = error
        self.rows = []

    def put_item(self, TableName, Item):
        if self.error:
            raise self.error
        self.rows.append((TableName, Item))


@pytest.fixture
def table():
    return Table()


@pytest.fixture
def delivers(monkeypatch):
    """Both channels, without a network; put a channel's name in ``broken`` to fail it."""
    broken = {}

    def channel(name):
        def deliver(*args, **kwargs):
            if name in broken:
                raise broken[name]

        return deliver

    monkeypatch.setattr(sending, "send_push", channel("push"))
    monkeypatch.setattr(sending, "send_email", channel("email"))
    return broken


def config(table):
    return settings.Settings(MANIFEST, env=ENV, log=DynamoLog("log-table", table), now=lambda: NOW)


def test_a_send_leaves_one_row_that_says_what_went_out_and_nothing_of_the_message(table, delivers):
    assert config(table).send("deal", "Cleats in stock", "Size 10, $89", url="https://shop.example.com/1")
    [(name, row)] = table.rows
    assert name == "log-table"
    assert row["pk"] == {"S": "sent#example"}
    assert row["at"] == {"S": "2026-12-26T14:30:00.000000Z"}
    assert row["sk"]["S"].startswith("2026-12-26T14:30:00.000000Z#")
    assert row["notification"] == {"S": "deal"}
    assert json.loads(row["sent"]["S"]) == ["push", "email"]
    assert json.loads(row["failed"]["S"]) == []
    assert row["quiet"] == {"BOOL": False}
    assert "suppressed" not in row
    assert int(row["expires"]["N"]) == int((NOW + dt.timedelta(days=90)).timestamp())
    kept = json.dumps(row)
    for private in ("Cleats", "Size 10", "shop.example.com", TOPIC, ADDRESS, "sender@example.com", "password"):
        assert private not in kept


def test_two_sends_in_the_same_moment_are_two_rows(table, delivers):
    cfg = config(table)
    cfg.send("deal", "a", "b")
    cfg.send("deal", "a", "b")
    assert len({row["sk"]["S"] for _, row in table.rows}) == 2


def test_a_send_that_was_switched_off_is_recorded_as_that(table, delivers):
    assert config(table).send("hushed", "a", "b").suppressed == "off"
    [(_, row)] = table.rows
    assert row["suppressed"] == {"S": "off"}
    assert json.loads(row["sent"]["S"]) == []


def test_a_failed_channel_is_recorded_with_its_reason(table, delivers):
    delivers["push"] = PushError("the push server answered 500")
    delivers["email"] = OSError(f"could not reach {ADDRESS}")
    with pytest.raises(DeliveryError):
        config(table).send("deal", "a", "b")
    [(_, row)] = table.rows
    assert json.loads(row["failed"]["S"]) == [
        {"channel": "push", "reason": "the push server answered 500"},
        {"channel": "email", "reason": "OSError"},
    ]


def test_a_log_that_cannot_be_written_does_not_touch_the_send(delivers, caplog):
    broken = Table(error=RuntimeError(f"denied for {ADDRESS}"))
    with caplog.at_level(logging.WARNING):
        result = config(broken).send("deal", "a", "b")
    assert result.sent == ("push", "email")
    [record] = [r for r in caplog.records if r.event == "notification_not_recorded"]
    assert record.getMessage() == "Notification not recorded (RuntimeError)"
    assert ADDRESS not in caplog.text


def test_nothing_is_recorded_unless_the_environment_names_a_table():
    assert isinstance(pick_log({}), NullLog)
    assert isinstance(pick_log({"NOTIFY_LOG_TABLE": "  "}), NullLog)
    assert pick_log({"NOTIFY_LOG_TABLE": "log-table"}).table == "log-table"
    assert isinstance(settings.Settings(MANIFEST, env={}).log, NullLog)
    assert settings.Settings(MANIFEST, env={"NOTIFY_LOG_TABLE": "log-table"}).log.table == "log-table"


def test_the_client_gives_up_quickly(monkeypatch, table):
    made = {}

    def client(name, region_name, config):
        made.update(name=name, config=config)
        return table

    botocore = types.ModuleType("botocore")
    botocore_config = types.ModuleType("botocore.config")
    botocore_config.Config = dict
    monkeypatch.setitem(sys.modules, "boto3", types.SimpleNamespace(client=client))
    monkeypatch.setitem(sys.modules, "botocore", botocore)
    monkeypatch.setitem(sys.modules, "botocore.config", botocore_config)
    log = DynamoLog("log-table")
    log.record("example", sending.SendResult("deal", ("push",)), NOW)
    assert made["name"] == "dynamodb"
    assert made["config"] == {"connect_timeout": 2, "read_timeout": 2, "retries": {"total_max_attempts": 2}}
    assert len(table.rows) == 1
