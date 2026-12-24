"""Push through ntfy, and sending a notification by its rule."""

import datetime as dt
import io
import json
import logging
import smtplib
import urllib.error

import pytest

from notify import push as push_mod
from notify import sending, settings
from notify.manifest import ValueProblem, parse_manifest, read_people, write_people
from notify.push import PushConfig, PushError, quieter, send_push
from notify.sending import DeliveryError, SendResult

TOPIC = "example-topic-9f2c1b7a"
ADDRESS = "alex@example.com"
UTC = dt.timezone.utc

# --- push ---------------------------------------------------------------------------


class Response:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return b"{}"


class Opener:
    def __init__(self, error=None):
        self.error = error
        self.requests = []

    def __call__(self, request, timeout):
        self.requests.append((request, timeout))
        if self.error:
            raise self.error
        return Response()


def test_a_push_is_published_as_json_to_the_servers_root():
    opener = Opener()
    send_push(
        "Fare drop · NYC–LIS",
        "Now $312",
        PushConfig(f" {TOPIC} ", "https://push.example.com/", token="tk_abc"),
        priority="high",
        tags=["airplane"],
        click="https://example.com/fares",
        opener=opener,
    )
    request, timeout = opener.requests[0]
    assert (request.full_url, request.get_method(), timeout) == ("https://push.example.com", "POST", 10)
    assert json.loads(request.data) == {
        "topic": TOPIC,
        "title": "Fare drop · NYC–LIS",
        "message": "Now $312",
        "priority": 4,
        "tags": ["airplane"],
        "click": "https://example.com/fares",
    }
    assert request.get_header("Authorization") == "Bearer tk_abc"
    assert request.get_header("Content-type") == "application/json"


def test_a_plain_push_has_no_extras_and_a_long_one_is_cut():
    opener = Opener()
    send_push("t", "x" * 5000, PushConfig(TOPIC), opener=opener)
    request = opener.requests[0][0]
    sent = json.loads(request.data)
    assert request.full_url == "https://ntfy.sh" and request.get_header("Authorization") is None
    assert set(sent) == {"topic", "title", "message", "priority"} and sent["priority"] == 3
    assert len(sent["message"]) == 3500 and sent["message"].endswith("…")


def test_a_failed_push_never_names_the_topic_or_the_server():
    refused = urllib.error.HTTPError(f"https://ntfy.sh/{TOPIC}", 403, "forbidden", {}, io.BytesIO())
    for error, expected in (
        (refused, "the push server answered 403"),
        (OSError(f"cannot reach https://ntfy.sh/{TOPIC}"), "the push could not be sent (OSError)"),
    ):
        with pytest.raises(PushError) as caught:
            send_push("t", "m", PushConfig(TOPIC), opener=Opener(error))
        assert str(caught.value) == expected
    assert TOPIC not in repr(PushConfig(TOPIC, token="tk_abc")) and "tk_abc" not in repr(PushConfig(TOPIC, token="tk_abc"))


def test_what_a_push_refuses_before_sending():
    opener = Opener()
    with pytest.raises(PushError, match="must start with https://"):
        send_push("t", "m", PushConfig(TOPIC, "http://ntfy.example.com"), opener=opener)
    with pytest.raises(PushError, match="must start with https://"):
        send_push("t", "m", PushConfig(TOPIC, "ntfy.sh"), opener=opener)
    with pytest.raises(PushError, match="priority must be one of"):
        send_push("t", "m", PushConfig(TOPIC), priority="loud", opener=opener)
    with pytest.raises(PushError, match="no push topic"):
        send_push("t", "m", PushConfig("  "), opener=opener)
    assert opener.requests == []
    send_push("t", "m", PushConfig(TOPIC, "http://localhost:8080"), opener=opener)  # a test server
    assert opener.requests[0][0].full_url == "http://localhost:8080"


def test_quieter_lowers_only_what_is_above_the_ceiling():
    assert [quieter(p) for p in ("min", "low", "default", "high", "urgent")] == ["min", "low", "low", "low", "low"]
    assert quieter("urgent", "default") == "default"


# --- people -------------------------------------------------------------------------


def test_the_people_document_round_trips_and_hides_addresses():
    text = write_people(
        {"alex": {"name": "Alex", "email": ADDRESS, "topics": {"default": TOPIC, "deals": "deals-topic"}}, "sam": {}}
    )
    people, found = read_people(text)
    assert found == [] and set(people) == {"alex", "sam"}
    assert (people["alex"].email, people["alex"].topic(), people["alex"].topic("deals")) == (ADDRESS, TOPIC, "deals-topic")
    assert people["alex"].topic("unknown") == TOPIC  # falls back to the default topic
    assert (people["sam"].email, people["sam"].topic()) == (None, None)
    assert ADDRESS not in repr(people["alex"]) and TOPIC not in repr(people["alex"])
    assert read_people(None) == ({}, [])
    assert read_people("{")[1] == ["the people document is not JSON"]
    assert read_people("[]")[1] == ["the people document is not a JSON object"]


@pytest.mark.parametrize(
    "ident, entry",
    [
        ("owner", {}),
        ("Alex", {}),
        ("alex", "alex@example.com"),
        ("alex", {"name": 5}),
        ("alex", {"email": "not an address"}),
        ("alex", {"topics": ["t"]}),
        ("alex", {"topics": {"Bad Name": "t"}}),
        ("alex", {"topics": {"default": "has spaces"}}),
    ],
)
def test_a_person_who_does_not_fit_is_refused_and_left_out(ident, entry):
    with pytest.raises(ValueProblem):
        write_people({ident: entry})
    people, found = read_people(json.dumps({ident: entry, "sam": {"email": "sam@example.com"}}))
    assert set(people) == {"sam"} and len(found) == 1
    assert "not an address" not in found[0] and "has spaces" not in found[0]


def test_the_people_must_fit_in_a_parameter():
    crowd = {f"p{n}": {"email": f"person{n}@example.com", "topics": {"default": "t" * 60}} for n in range(60)}
    with pytest.raises(ValueProblem, match="a parameter holds 4096"):
        write_people(crowd)


# --- send ---------------------------------------------------------------------------

MANIFEST = parse_manifest(
    {
        "project": "example",
        "prefix": "/example/prod",
        "notifications": [
            {"id": "digest"},
            {"id": "deal-alert", "default": {"channels": ["push", "email"], "priority": "high"}},
            {"id": "push-only", "default": {"channels": ["push"]}},
            {"id": "job-failed", "critical": True},
            {"id": "gifts-bought", "fixed_recipients": True},
        ],
    }
)
DOC = "/example/prod/settings"
GLOBAL = "/shared/prod/notifications/global"
PEOPLE = "/shared/prod/people"
ENV = {
    "SMTP_USERNAME": "sender@example.com",
    "SMTP_PASSWORD": "app-password",
    "ALERT_EMAIL_TO": "owner@example.com",
    "NTFY_TOPIC": "owner-topic",
}
NIGHT = dt.datetime(2026, 12, 23, 23, 0, tzinfo=UTC)
QUIET = json.dumps({"quiet_hours": {"start": "22:00", "end": "07:00", "tz": "UTC"}})


class Source:
    ttl = 0.0

    def __init__(self, **parameters):
        self.parameters = parameters

    def parameter(self, name):
        return self.parameters.get(name)


class Down:
    """A source that cannot be read."""

    ttl = 0.0

    def parameter(self, name):
        raise settings.SourceError("Parameter Store: AccessDeniedException")


class Outbox:
    """Records what would be mailed and pushed; ``fail`` names channels that raise."""

    def __init__(self, monkeypatch, fail=()):
        self.mails, self.pushes, self.fail = [], [], dict.fromkeys(fail) if not isinstance(fail, dict) else fail
        monkeypatch.setattr(sending, "send_email", self.email)
        monkeypatch.setattr(sending, "send_push", self.push)

    def email(self, subject, body, config, *, html_body=None):
        if "email" in self.fail:
            raise self.fail["email"] or smtplib.SMTPAuthenticationError(535, b"bad login for sender@example.com")
        self.mails.append({"subject": subject, "body": body, "config": config, "html": html_body})

    def push(self, title, message, config, *, priority, tags, click):
        if "push" in self.fail:
            raise self.fail["push"] or PushError("the push server answered 500")
        self.pushes.append(
            {"title": title, "message": message, "config": config, "priority": priority, "tags": tags, "click": click}
        )


def make(source=None, env=ENV, now=None):
    return settings.Settings(MANIFEST, source, env=env, now=(lambda: now) if now else settings._utcnow)


def rules(**by_id):
    return json.dumps({"notifications": by_id})


def test_by_default_a_notification_is_mailed_to_the_projects_own_recipient(monkeypatch):
    out = Outbox(monkeypatch)
    result = make().send("digest", "Daily digest", "3 new items", html="<p>3 new items</p>", url="https://example.com/q")
    assert result == SendResult("digest", sent=("email",)) and result
    mail = out.mails[0]
    assert (mail["subject"], mail["html"]) == ("Daily digest", "<p>3 new items</p>")
    assert mail["body"] == "3 new items\n\nhttps://example.com/q\n"
    config = mail["config"]
    assert (config.smtp_host, config.smtp_port, config.username, config.password) == (
        "smtp.gmail.com",
        587,
        "sender@example.com",
        "app-password",
    )
    assert (config.to_address, config.from_address) == ("owner@example.com", "sender@example.com")
    assert out.pushes == []
    # A link the body already holds is not added again.
    make().send("digest", "s", "see https://example.com/q", url="https://example.com/q")
    assert out.mails[1]["body"] == "see https://example.com/q"


def test_a_push_carries_the_rules_priority_and_the_callers_extras(monkeypatch):
    out = Outbox(monkeypatch)
    result = make().send("push-only", "In stock", "Size 10", url="https://example.com/p", tags=["shopping_bags"])
    assert result.sent == ("push",) and not result.quiet
    pushed = out.pushes[0]
    assert (pushed["title"], pushed["message"], pushed["priority"]) == ("In stock", "Size 10", "default")
    assert (pushed["tags"], pushed["click"]) == (["shopping_bags"], "https://example.com/p")
    assert (pushed["config"].topic, pushed["config"].url, pushed["config"].token) == ("owner-topic", "https://ntfy.sh", None)
    make().send("push-only", "s", "b", priority="min")
    assert out.pushes[1]["priority"] == "min"


def test_recipients_come_from_the_people_and_the_unknown_fall_back_to_the_owner(monkeypatch, caplog):
    out = Outbox(monkeypatch)
    people = write_people(
        {"alex": {"email": ADDRESS, "topics": {"default": TOPIC, "deals": "alex-deals"}}, "sam": {"email": "sam@example.com"}}
    )
    stored = rules(**{"deal-alert": {"to": ["alex", "sam", "pat"], "topic": "deals"}})
    cfg = make(Source(**{DOC: stored, PEOPLE: people}))
    with caplog.at_level(logging.INFO):
        result = cfg.send("deal-alert", "s", "b")
        cfg.send("deal-alert", "s", "b")
    assert result.sent == ("push", "email")
    # alex has a deals topic; sam has no topic and pat is not listed, so the owner's stands in once.
    assert [p["config"].topic for p in out.pushes[:2]] == ["alex-deals", "owner-topic"]
    assert out.mails[0]["config"].to_address == f"{ADDRESS}, sam@example.com, owner@example.com"
    unknown = [r for r in caplog.records if getattr(r, "event", "") == "notification_recipient_unknown"]
    assert len(unknown) == 1
    # No address and no topic reaches a log line.
    logged = " ".join(f"{r.getMessage()} {r.__dict__}" for r in caplog.records)
    for secret in (ADDRESS, "sam@example.com", "owner@example.com", TOPIC, "alex-deals", "owner-topic", "app-password"):
        assert secret not in logged, secret


def test_a_notification_with_fixed_recipients_reaches_nobody_else(monkeypatch):
    out = Outbox(monkeypatch)
    people = write_people({"alex": {"email": ADDRESS, "topics": {"default": TOPIC}}})
    stored = rules(**{"gifts-bought": {"to": ["owner", "alex"], "channels": ["email", "push"]}})
    result = make(Source(**{DOC: stored, PEOPLE: people})).send("gifts-bought", "Bought", "A present")
    assert result.sent == ("email", "push")  # the channels did change, the recipients did not
    assert [mail["config"].to_address for mail in out.mails] == ["owner@example.com"]
    assert [push["config"].topic for push in out.pushes] == ["owner-topic"]


def test_a_person_left_out_of_the_people_is_reported_once(monkeypatch, caplog):
    Outbox(monkeypatch)
    cfg = make(Source(**{DOC: rules(digest={"to": ["alex"]}), PEOPLE: json.dumps({"alex": {"email": "nope"}})}))
    with caplog.at_level(logging.WARNING, logger="notify.settings"):
        cfg.send("digest", "s", "b")
        cfg.send("digest", "s", "b")
    assert [r.getMessage() for r in caplog.records].count("A person is left out: alex: email is not an e-mail address") == 1


def test_off_and_paused_send_nothing(monkeypatch):
    out = Outbox(monkeypatch)
    off = make(Source(**{DOC: rules(digest={"enabled": False})}))
    result = off.send("digest", "s", "b")
    assert result == SendResult("digest", suppressed="off") and not result
    paused = make(Source(**{GLOBAL: json.dumps({"paused_until": "2026-12-25T00:00:00Z"})}), now=NIGHT)
    assert paused.send("digest", "s", "b").suppressed == "paused"
    assert out.mails == [] and out.pushes == []
    # Urgent goes out regardless, at the top priority; so does a critical notification.
    assert off.send("digest", "s", "b", urgent=True).sent == ("email",)
    assert paused.send("push-only", "s", "b", urgent=True).sent == ("push",)
    assert out.pushes[0]["priority"] == "urgent"
    assert paused.send("job-failed", "s", "b").sent == ("email",)
    critical_off = make(Source(**{DOC: rules(**{"job-failed": {"enabled": False}})}))
    assert critical_off.send("job-failed", "s", "b").sent == ("email",)


def test_during_quiet_hours_a_push_arrives_silently_and_mail_is_untouched(monkeypatch):
    out = Outbox(monkeypatch)
    cfg = make(Source(**{GLOBAL: QUIET}), now=NIGHT)
    result = cfg.send("deal-alert", "s", "b")
    assert result.sent == ("push", "email") and result.quiet
    assert out.pushes[0]["priority"] == "low" and len(out.mails) == 1
    assert not cfg.send("digest", "s", "b").quiet
    # Already quiet enough: nothing changed, so nothing to report.
    assert not cfg.send("push-only", "s", "b", priority="min").quiet and out.pushes[-1]["priority"] == "min"
    # By day, by a rule that ignores quiet hours, when urgent, or when critical: as loud as asked.
    day = make(Source(**{GLOBAL: QUIET}), now=dt.datetime(2026, 12, 23, 12, 0, tzinfo=UTC))
    assert not day.send("deal-alert", "s", "b").quiet and out.pushes[-1]["priority"] == "high"
    loud = make(Source(**{GLOBAL: QUIET, DOC: rules(**{"deal-alert": {"quiet_hours": "ignore"}})}), now=NIGHT)
    assert not loud.send("deal-alert", "s", "b").quiet and out.pushes[-1]["priority"] == "high"
    assert not cfg.send("deal-alert", "s", "b", urgent=True).quiet and out.pushes[-1]["priority"] == "urgent"
    alarm = make(Source(**{GLOBAL: QUIET, DOC: rules(**{"job-failed": {"channels": ["push"], "priority": "high"}})}), now=NIGHT)
    assert not alarm.send("job-failed", "s", "b").quiet and out.pushes[-1]["priority"] == "high"


def test_the_caller_chooses_among_the_channels_the_rule_allows(monkeypatch):
    out = Outbox(monkeypatch)
    assert make().send("deal-alert", "s", "b", channels=["push"]).sent == ("push",)
    assert make().send("deal-alert", "s", "b", channels=("email",)).sent == ("email",)
    # The rule allows only e-mail: the item's wish for a push does not drop the notification.
    assert make().send("digest", "s", "b", channels=["push"]).sent == ("email",)
    assert (len(out.pushes), len(out.mails)) == (1, 2)


def test_when_a_channel_fails_the_rules_other_channel_is_tried(monkeypatch):
    out = Outbox(monkeypatch, fail=["push"])
    result = make().send("deal-alert", "s", "b", channels=["push"])
    assert result.sent == ("email",) and result.failed == (("push", "the push server answered 500"),)
    assert len(out.mails) == 1
    with pytest.raises(DeliveryError) as caught:
        make().send("deal-alert", "s", "b", channels=["push"], fallback=False)
    assert str(caught.value) == "deal-alert was not delivered (push: the push server answered 500)"
    assert caught.value.result.failed == (("push", "the push server answered 500"),)
    # The rule allows no other channel, so there is nothing to fall back to.
    with pytest.raises(DeliveryError):
        make().send("push-only", "s", "b")
    quiet_failure = make().send("push-only", "s", "b", raise_errors=False)
    assert not quiet_failure and quiet_failure.failed[0][0] == "push"


def test_a_push_that_reaches_some_of_its_topics_has_been_sent(monkeypatch, caplog):
    reached = []

    def push(title, message, config, *, priority, tags, click):
        if config.topic == "dead-topic":
            raise PushError("the push server answered 404")
        reached.append(config.topic)

    monkeypatch.setattr(sending, "send_push", push)
    people = write_people({"alex": {"topics": {"default": "dead-topic"}}, "sam": {"topics": {"default": "sam-topic"}}})
    cfg = make(Source(**{DOC: rules(**{"push-only": {"to": ["alex", "sam"]}}), PEOPLE: people}))
    with caplog.at_level(logging.WARNING, logger="notify.sending"):
        assert cfg.send("push-only", "s", "b") == SendResult("push-only", sent=("push",))
    assert reached == ["sam-topic"]
    partial = [r for r in caplog.records if getattr(r, "event", "") == "notification_push_partial"]
    assert [r.getMessage() for r in partial] == ["A push reached 1 of 2 topics"]
    assert "dead-topic" not in " ".join(f"{r.getMessage()} {r.__dict__}" for r in caplog.records)
    # Reaching nobody is a failure, with the first reason.
    only_dead = make(Source(**{DOC: rules(**{"push-only": {"to": ["alex"]}}), PEOPLE: people}))
    with pytest.raises(DeliveryError, match="push: the push server answered 404"):
        only_dead.send("push-only", "s", "b")


def test_a_partial_delivery_returns_normally(monkeypatch):
    Outbox(monkeypatch, fail=["email"])
    result = make().send("deal-alert", "s", "b")
    assert result.sent == ("push",)
    # A mail server's own words can quote an address: only the error's type is kept.
    assert result.failed == (("email", "SMTPAuthenticationError"),)


def test_a_critical_notification_tries_every_channel(monkeypatch):
    out = Outbox(monkeypatch, fail=["email"])
    assert make().send("job-failed", "Job failed", "exit 1").sent == ("push",)
    assert out.pushes[0]["config"].topic == "owner-topic"
    Outbox(monkeypatch, fail=["email", "push"])
    with pytest.raises(DeliveryError, match="email: SMTPAuthenticationError; push: the push server answered 500"):
        make().send("job-failed", "Job failed", "exit 1")


def test_the_login_is_read_shared_first_and_the_rest_project_first(monkeypatch):
    out = Outbox(monkeypatch)
    source = Source(
        **{
            "/shared/prod/smtp/username": "shared@example.com",
            "/shared/prod/smtp/password": "shared-password",
            "/example/prod/smtp/password": "stale-project-copy",
            "/example/prod/smtp/host": "smtp.example.com",
            "/shared/prod/smtp/host": "smtp.shared.example.com",
            "/example/prod/smtp/port": "2525",
            "/shared/prod/alert-email/to": "shared-owner@example.com",
            "/example/prod/alert-email/from": "Alerts <alerts@example.com>",
            "/shared/prod/ntfy/topic": "shared-topic",
            "/example/prod/ntfy/url": "https://push.example.com",
            "/shared/prod/ntfy/token": "tk_shared",
            "/example/prod/ntfy/token": "tk_stale",
        }
    )
    make(source, env={}).send("deal-alert", "s", "b")
    config = out.mails[0]["config"]
    assert (config.username, config.password) == ("shared@example.com", "shared-password")
    assert (config.smtp_host, config.smtp_port) == ("smtp.example.com", 2525)
    assert (config.to_address, config.from_address) == ("shared-owner@example.com", "Alerts <alerts@example.com>")
    push = out.pushes[0]["config"]
    assert (push.topic, push.url, push.token) == ("shared-topic", "https://push.example.com", "tk_shared")
    # The environment wins over all of it, and a port that is no number is the default.
    source.parameters["/example/prod/smtp/port"] = "submission"
    make(source, env={"SMTP_PASSWORD": "from-env", "ALERT_EMAIL_TO": "env@example.com"}).send("digest", "s", "b")
    config = out.mails[1]["config"]
    assert (config.password, config.to_address, config.smtp_port) == ("from-env", "env@example.com", 587)


def test_a_channel_that_is_not_configured_says_so(monkeypatch):
    Outbox(monkeypatch)
    with pytest.raises(DeliveryError, match="email: no e-mail recipient is configured"):
        make(env={}).send("digest", "s", "b")
    with pytest.raises(DeliveryError, match="email: the mail login is not configured"):
        make(env={"ALERT_EMAIL_TO": "owner@example.com"}).send("digest", "s", "b")
    with pytest.raises(DeliveryError, match="push: no push topic is configured"):
        make(env={}).send("push-only", "s", "b")
    assert make(env={}).channels_ready() == {"email": False, "push": False}
    assert make(env={"NTFY_TOPIC": "t"}).channels_ready() == {"email": False, "push": True}
    assert make().channels_ready() == {"email": True, "push": True}


def test_an_unreadable_store_is_not_called_not_configured(monkeypatch, caplog):
    Outbox(monkeypatch)
    with pytest.raises(DeliveryError, match="email: the e-mail recipient could not be read from the central settings"):
        make(Down(), env={}).send("digest", "s", "b")
    with pytest.raises(DeliveryError, match="email: the mail login could not be read from the central settings"):
        make(Down(), env={"ALERT_EMAIL_TO": "owner@example.com"}).send("digest", "s", "b")
    with pytest.raises(DeliveryError, match="push: the push topic could not be read from the central settings"):
        make(Down(), env={}).send("push-only", "s", "b")
    # With the environment complete the outage costs nothing: the default rule applies.
    assert make(Down()).send("deal-alert", "s", "b").sent == ("push", "email")


def test_the_fallback_topic_is_for_when_nothing_else_names_one(monkeypatch):
    out = Outbox(monkeypatch)
    to_alex = {DOC: rules(**{"push-only": {"to": ["alex"]}}), PEOPLE: write_people({"alex": {"topics": {"default": TOPIC}}})}
    for cfg, topic in (
        (make(env={}), "spare-topic"),
        (make(Down(), env={}), "spare-topic"),
        (make(), "owner-topic"),
        (make(Source(**{f"{MANIFEST.prefix}/ntfy/topic": "central-topic"}), env={}), "central-topic"),
        (make(Source(**to_alex), env={}), TOPIC),
    ):
        assert cfg.send("push-only", "s", "b", fallback_topic="spare-topic").sent == ("push",)
        assert out.pushes.pop()["config"].topic == topic
    # It is no address: an e-mail still needs a recipient.
    with pytest.raises(DeliveryError, match="email: no e-mail recipient is configured"):
        make(env={}).send("digest", "s", "b", fallback_topic="spare-topic")


def test_what_was_not_delivered_is_in_the_log(monkeypatch, caplog):
    Outbox(monkeypatch, fail=["push"])
    with caplog.at_level(logging.INFO, logger="notify.sending"):
        make().send("push-only", "Job failed", "exit 1", raise_errors=False)
        make().send("deal-alert", "Delivered", "by e-mail")
    undelivered = [r for r in caplog.records if getattr(r, "event", "") == "notification_undelivered"]
    assert [(r.levelname, r.notification, r.subject, r.body) for r in undelivered] == [
        ("ERROR", "push-only", "Job failed", "exit 1")
    ]


def test_what_send_refuses_outright(monkeypatch):
    Outbox(monkeypatch)
    with pytest.raises(settings.UnknownNotification):
        make().send("digests", "s", "b")
    with pytest.raises(ValueError, match="priority must be one of"):
        make().send("digest", "s", "b", priority="loud")
    with pytest.raises(ValueError, match="channels may only hold"):
        make().send("digest", "s", "b", channels=["sms"])


def test_send_through_the_real_senders(monkeypatch):
    """Nothing patched in notify itself: smtplib and the network are the fakes."""
    sent = []

    class Smtp:
        def __init__(self, host, port):
            sent.append(("connect", host, port))

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def starttls(self, context=None):
            pass

        def login(self, username, password):
            sent.append(("login", username))

        def send_message(self, message):
            sent.append(("mail", message["To"], message["Subject"]))

    opener = Opener()
    monkeypatch.setattr(smtplib, "SMTP", Smtp)
    monkeypatch.setattr(push_mod.urllib.request, "urlopen", opener)
    result = make().send("deal-alert", "In stock", "Size 10")
    assert result.sent == ("push", "email")
    assert sent == [("connect", "smtp.gmail.com", 587), ("login", "sender@example.com"), ("mail", "owner@example.com", "In stock")]
    assert json.loads(opener.requests[0][0].data)["topic"] == "owner-topic"


def test_what_an_email_carries_is_passed_on_and_a_push_ignores_it(monkeypatch):
    out = Outbox(monkeypatch)
    seen = {}
    monkeypatch.setattr(sending, "send_email", lambda subject, body, config, **extras: seen.update(extras))
    source = {"/example/prod/settings": rules(digest={"channels": ["email", "push"]})}
    result = make(Source(**source)).send(
        "digest", "Weekly", "text", html='<img src="cid:chart">', images={"chart": b"png"},
        attachments={"review.csv": b"a,b"}, reply_to="replies@example.com", from_name="Reports",
    )
    assert "email" in result.sent
    assert seen == {
        "html_body": '<img src="cid:chart">', "images": {"chart": b"png"}, "attachments": {"review.csv": b"a,b"},
        "reply_to": "replies@example.com", "from_name": "Reports",
    }
    assert all(set(push) == {"title", "message", "config", "priority", "tags", "click"} for push in out.pushes)


def test_a_stand_in_for_the_short_call_still_fits_when_nothing_more_is_given(monkeypatch):
    out = Outbox(monkeypatch)  # its email() takes html_body only
    assert make().send("digest", "S", "text", attachments={}, reply_to=None).sent == ("email",)
    assert len(out.mails) == 1


def test_images_without_html_are_refused_before_anything_is_sent(monkeypatch):
    out = Outbox(monkeypatch)
    with pytest.raises(ValueError, match="html"):
        make().send("digest", "S", "text", images={"chart": b"png"})
    assert out.mails == [] and out.pushes == []
