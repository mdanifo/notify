"""The manifest, the values it types, and the stored documents."""

import datetime as dt
import json
from decimal import Decimal

import pytest

from notify import manifest as m
from notify.manifest import ManifestError, ValueProblem

MANIFEST = """
project: example
title: Example
prefix: /example/prod
settings:
  - key: buy_now_discount_pct
    type: int
    default: 30
    min: 0
    max: 90
    group: Deals
    title: Buy-now discount
    help: A deal at or above this discount is flagged "buy now".
    env: BUY_NOW_DISCOUNT_PCT
  - key: stores
    type: list
    default: [alpha, beta]
    choices: [alpha, beta, gamma]
  - key: mode
    type: enum
    default: fast
    choices: [fast, thorough]
  - key: digest_time
    type: time
    default: 22:00
  - key: cool_down
    type: duration
    default: 1h30m
    min: 1m
  - key: budget
    type: money
    default: 250
    max: 1000
  - key: ratio
    type: float
    default: 0.5
  - key: verbose
    type: bool
    default: false
  - key: model
    type: string
    default: claude-fable-5-2
    pattern: "claude-[a-z0-9-]+"
  - key: ntfy.topic
    type: secret
    env: NTFY_TOPIC
  - key: emails_on
    type: bool
    default: true
    param: /example/prod/enable-email-notifications
notifications:
  - id: deal-alert
    title: Deal alerts
    help: A watched item dropped below its target price.
    schedule: checked every 10 minutes
    default: {channels: [push], to: [alex], priority: high}
  - id: watcher-failed
    title: Watcher failures
    critical: true
  - id: gifts-bought
    title: Gifts bought
    fixed_recipients: true
"""


@pytest.fixture
def manifest(tmp_path):
    path = tmp_path / "settings.yaml"
    path.write_text(MANIFEST)
    return m.load_manifest(path)


def setting(kind, **fields):
    return m.parse_manifest(
        {"project": "p", "prefix": "/p/prod", "settings": [{"key": "k", "type": kind, **fields}]}
    ).setting("k")


def problems(data):
    with pytest.raises(ManifestError) as caught:
        m.parse_manifest(data)
    return caught.value.problems


def test_a_manifest_is_read_with_typed_defaults(manifest):
    assert (manifest.project, manifest.title, manifest.prefix) == ("example", "Example", "/example/prod")
    assert manifest.shared_prefix == "/shared/prod"
    assert manifest.setting("buy_now_discount_pct").default == 30
    assert manifest.setting("stores").default == ["alpha", "beta"]
    # Unquoted in YAML, where 22:00 is the base-60 number 1320.
    assert manifest.setting("digest_time").default == dt.time(22, 0)
    assert manifest.setting("cool_down").default == dt.timedelta(minutes=90)
    assert manifest.setting("budget").default == Decimal("250.00")
    assert manifest.setting("ntfy.topic").default is None
    alert = manifest.notification("deal-alert")
    assert alert.default == m.Rule(channels=("push",), to=("alex",), priority="high")
    assert manifest.notification("watcher-failed").default == m.Rule()


def test_where_each_value_is_stored(manifest):
    assert manifest.doc_parameter == "/example/prod/settings"
    assert manifest.global_parameter == "/shared/prod/notifications/global"
    assert manifest.people_parameter == "/shared/prod/people"
    assert manifest.parameter(manifest.setting("buy_now_discount_pct")) is None
    assert manifest.parameter(manifest.setting("ntfy.topic")) == "/example/prod/ntfy/topic"
    assert manifest.parameter(manifest.setting("emails_on")) == "/example/prod/enable-email-notifications"


def test_a_json_manifest_needs_no_yaml(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"project": "p", "prefix": "/p/prod"}))
    assert m.load_manifest(path).project == "p"


def test_a_missing_or_broken_file_is_a_manifest_error(tmp_path):
    with pytest.raises(ManifestError, match="cannot read"):
        m.load_manifest(tmp_path / "absent.yaml")
    broken = tmp_path / "settings.yaml"
    broken.write_text("project: [unclosed")
    with pytest.raises(ManifestError, match="not valid YAML"):
        m.load_manifest(broken)
    broken_json = tmp_path / "settings.json"
    broken_json.write_text("{")
    with pytest.raises(ManifestError, match="not valid JSON"):
        m.load_manifest(broken_json)


def test_unknown_names_raise(manifest):
    with pytest.raises(m.UnknownSetting):
        manifest.setting("buy_now_discount")
    with pytest.raises(m.UnknownNotification):
        manifest.notification("deal")


@pytest.mark.parametrize(
    "kind, fields, raw, expected",
    [
        ("bool", {}, True, True),
        ("bool", {}, "Off", False),
        ("bool", {}, "1", True),
        ("int", {}, 7, 7),
        ("int", {}, " -12 ", -12),
        ("float", {}, 3, 3.0),
        ("float", {}, "0.25", 0.25),
        ("string", {}, "hi", "hi"),
        ("enum", {"choices": ["a", "b"]}, "b", "b"),
        ("list", {}, ["a", " b "], ["a", "b"]),
        ("list", {}, "a, b,,c", ["a", "b", "c"]),
        ("list", {}, "", []),
        ("time", {}, "07:30", dt.time(7, 30)),
        ("time", {}, 450, dt.time(7, 30)),
        ("duration", {}, "1d2h3m4s", dt.timedelta(days=1, hours=2, minutes=3, seconds=4)),
        ("duration", {}, 90, dt.timedelta(seconds=90)),
        ("money", {}, "$1,250.5", Decimal("1250.50")),
        ("money", {}, 12.5, Decimal("12.50")),
        ("money", {}, 3, Decimal("3.00")),
    ],
)
def test_values_are_typed(kind, fields, raw, expected):
    value = setting(kind, default=None, **fields).parse(raw)
    assert value == expected and type(value) is type(expected)


@pytest.mark.parametrize(
    "kind, fields, raw",
    [
        ("bool", {}, "maybe"),
        ("bool", {}, 1),
        ("int", {}, True),
        ("int", {}, 1.5),
        ("int", {}, "1.5"),
        ("float", {}, "nan"),
        ("float", {}, False),
        ("float", {}, None),
        ("string", {}, 5),
        ("string", {}, "x" * 1001),
        ("string", {"pattern": "[a-z]+"}, "ABC"),
        ("enum", {"choices": ["a", "b"]}, "c"),
        ("list", {}, [1]),
        ("list", {}, [""]),
        ("list", {}, 5),
        ("list", {"choices": ["a"]}, ["a", "z"]),
        ("time", {}, "24:00"),
        ("time", {}, "7:30"),
        ("time", {}, 1440),
        ("duration", {}, ""),
        ("duration", {}, "soon"),
        ("duration", {}, -1),
        ("duration", {}, dt.timedelta(seconds=-5)),
        ("money", {}, "1.234"),
        ("money", {}, "abc"),
        ("money", {}, float("inf")),
        ("money", {}, True),
        ("money", {}, []),
        ("int", {"min": 0, "max": 10}, 11),
        ("int", {"min": 0, "max": 10}, -1),
        ("duration", {"min": "1m"}, "30s"),
        ("money", {"max": 100}, "100.01"),
    ],
)
def test_values_that_do_not_fit_are_refused(kind, fields, raw):
    with pytest.raises(ValueProblem, match="^k "):
        setting(kind, default=None, **fields).parse(raw)


def test_a_refusal_never_repeats_the_value():
    secret = "tk_" + "s3cr3t" * 800
    with pytest.raises(ValueProblem) as caught:
        setting("secret").parse(secret)
    assert "s3cr3t" not in str(caught.value)
    with pytest.raises(ValueProblem) as caught:
        setting("int", default=1).parse("hunter2")
    assert "hunter2" not in str(caught.value)
    with pytest.raises(ValueProblem):
        setting("secret").parse("")


def test_values_are_stored_in_a_readable_form():
    assert setting("time", default="07:05").to_json(dt.time(7, 5)) == "07:05"
    assert setting("duration", default=0).to_json(dt.timedelta(0)) == "0s"
    assert setting("duration", default=0).to_json(dt.timedelta(hours=25, seconds=5)) == "1d1h5s"
    assert setting("money", default=0).to_json(Decimal("12.50")) == "12.50"
    assert setting("list", default=[]).to_json(["a"]) == ["a"]
    assert setting("int", default=None).to_json(None) is None
    assert setting("duration", default=0).parse(dt.timedelta(minutes=2)) == dt.timedelta(minutes=2)
    assert setting("time", default="07:05").parse(dt.time(7, 5, 30)) == dt.time(7, 5)
    assert setting("money", default=0).parse(Decimal("2.5")) == Decimal("2.50")


def test_every_problem_is_reported_at_once():
    found = problems(
        {
            "project": "Shop",
            "prefix": "example/prod/",
            "shared_prefix": "/aws/prod",
            "title": 5,
            "colour": "red",
            "settings": [
                "nope",
                {"key": "Bad Key", "type": "int"},
                {"key": "a", "type": "integer"},
                {"key": "b", "type": "int"},
                {"key": "c", "type": "int", "default": 5, "min": 10, "max": 1, "colour": 1},
                {"key": "d", "type": "enum", "default": "x"},
                {"key": "e", "type": "int", "default": 1, "choices": ["a"], "pattern": "x"},
                {"key": "f", "type": "string", "default": "", "pattern": "(", "min": 1},
                {"key": "g", "type": "secret", "default": "hunter2"},
                {"key": "h", "type": "int", "default": "many", "env": "lower", "param": "no-slash"},
                {"key": "i", "type": "list", "default": [], "choices": []},
                {"key": "j", "type": "int", "default": 1, "min": "low", "title": 3},
                {"key": "k", "type": "bool", "default": True, "param": "/aws/reserved"},
            ],
            "notifications": [
                7,
                {"id": "Bad Id"},
                {"id": "x", "critical": "yes", "default": {"channels": ["sms"], "colour": 1}, "extra": 1},
                {"id": "z", "fixed_recipients": "yes"},
                {"id": "y", "critical": True, "default": {"enabled": False}},
            ],
        }
    )
    text = "\n".join(found)
    for expected in (
        "unknown field 'colour'",
        "project must be",
        "prefix must be a parameter path",
        "shared_prefix /aws/prod is reserved",
        "title must be text",
        "setting 1: must be a mapping",
        "setting 2: key must be",
        "setting a: type must be one of",
        "setting b: needs a default",
        "setting c: unknown field 'colour'",
        "setting c: min is above max",
        "setting d: an enum needs choices",
        "setting e: only an enum or a list has choices",
        "setting e: only a string has a pattern",
        "setting f: pattern is not a regular expression",
        "setting f: only int, float, money, duration settings have a min",
        "setting g: a secret has no default",
        "setting h: default: h must be a whole number",
        "setting h: env must be",
        "setting h: param must be",
        "setting i: choices must be a list",
        "setting j: min: j must be a whole number",
        "setting j: title must be text",
        "setting k: param /aws/reserved is reserved",
        "notification 1: must be a mapping",
        "notification 2: id must be",
        "notification x: unknown field 'extra'",
        "notification x: critical must be true or false",
        "notification z: fixed_recipients must be true or false",
        "notification x: default: channels may only hold: email, push; colour is not a field",
        "notification y: a critical notification cannot be off by default",
    ):
        assert expected in text, expected
    assert "hunter2" not in text


def test_shapes_and_duplicates_are_refused():
    assert "must be a mapping" in problems([])[0]
    assert problems({"project": "p", "prefix": "/p/prod", "settings": {}, "notifications": "x"}) == [
        "settings must be a list",
        "notifications must be a list",
    ]
    found = problems(
        {
            "project": "p",
            "prefix": "/p/prod",
            "settings": [
                {"key": "a", "type": "int", "default": 1, "env": "A"},
                {"key": "a", "type": "int", "default": 2, "env": "A"},
            ],
            "notifications": [{"id": "n"}, {"id": "n"}],
        }
    )
    assert found == ["setting key a is declared twice", "env A is declared twice", "notification id n is declared twice"]


def test_two_settings_cannot_share_a_parameter():
    base = {"project": "p", "prefix": "/p/prod"}
    assert "already the project's document" in problems(
        {**base, "settings": [{"key": "a", "type": "string", "default": "", "param": "/p/prod/settings"}]}
    )[0]
    assert "already setting a_b's" in problems(
        {**base, "settings": [{"key": "a_b", "type": "secret"}, {"key": "a-b".replace("-", "."), "type": "secret", "param": "/p/prod/a-b"}]}
    )[0]
    assert "the settings service's own" in problems(
        {**base, "settings": [{"key": "a", "type": "secret", "param": "/shared/prod/people"}]}
    )[0]
    one = ManifestError(["only this"], "settings.yaml")
    assert str(one) == "settings.yaml: only this"


def test_a_rule_is_its_default_with_fields_replaced(manifest):
    alert = manifest.notification("deal-alert")
    rule = alert.effective(m.parse_rule_fields({"enabled": False, "channels": ["email", "push", "email"]}))
    assert rule == m.Rule(enabled=False, channels=("email", "push"), to=("alex",), priority="high")
    assert rule.to_json() == {
        "enabled": False,
        "channels": ["email", "push"],
        "to": ["alex"],
        "topic": "default",
        "priority": "high",
        "quiet_hours": "respect",
    }
    assert alert.effective() == alert.default
    # A critical notification stays on whatever the document says.
    assert manifest.notification("watcher-failed").effective({"enabled": False}).enabled is True
    # Fixed recipients stay the manifest's; the rest of the rule can change.
    gifts = manifest.notification("gifts-bought").effective({"to": ("alex",), "priority": "high"})
    assert (gifts.to, gifts.priority) == (("owner",), "high")


@pytest.mark.parametrize(
    "fields",
    [
        "push",
        {"enabled": "yes"},
        {"channels": []},
        {"channels": "push"},
        {"to": ["Alex Example"]},
        {"to": [3]},
        {"topic": "Not A Name"},
        {"priority": "loud"},
        {"quiet_hours": True},
    ],
)
def test_rule_fields_that_do_not_fit_are_refused(fields):
    with pytest.raises(ValueProblem):
        m.parse_rule_fields(fields)


def test_a_document_round_trips(manifest):
    text = m.write_doc(
        manifest,
        {"buy_now_discount_pct": "40", "digest_time": "06:15", "cool_down": 600, "budget": 99.5, "stores": ["gamma"]},
        {"deal-alert": {"enabled": False, "to": ["alex", "sam"]}, "watcher-failed": {}},
    )
    assert json.loads(text) == {
        "v": 1,
        "settings": {
            "buy_now_discount_pct": 40,
            "digest_time": "06:15",
            "cool_down": "10m",
            "budget": "99.50",
            "stores": ["gamma"],
        },
        "notifications": {"deal-alert": {"enabled": False, "to": ["alex", "sam"]}},
    }
    doc = m.read_doc(manifest, text)
    assert doc.problems == []
    assert doc.settings == {
        "buy_now_discount_pct": 40,
        "digest_time": dt.time(6, 15),
        "cool_down": dt.timedelta(minutes=10),
        "budget": Decimal("99.50"),
        "stores": ["gamma"],
    }
    assert doc.notifications == {"deal-alert": {"enabled": False, "to": ("alex", "sam")}}


def test_writing_a_document_refuses_what_does_not_fit(manifest):
    with pytest.raises(ValueProblem) as caught:
        m.write_doc(
            manifest,
            {"buy_now_discount_pct": 91, "nope": 1, "ntfy.topic": "x", "emails_on": False},
            {
                "deal-alert": {"priority": "loud"},
                "missing": {},
                "watcher-failed": {"enabled": False},
                "gifts-bought": {"to": ["owner", "alex"]},
            },
        )
    text = str(caught.value)
    for expected in (
        "buy_now_discount_pct must be at most 90",
        "nope is not a declared setting",
        "ntfy.topic is kept in a parameter of its own",
        "emails_on is kept in a parameter of its own",
        "deal-alert: priority must be one of",
        "missing is not a declared notification",
        "watcher-failed is critical and cannot be switched off",
        "gifts-bought has fixed recipients: its project says who gets it",
    ):
        assert expected in text, expected
    with pytest.raises(ValueProblem, match="a parameter holds 4096"):
        m.write_doc(manifest, {"stores": ["gamma"] * 1000}, {})


def test_a_rule_the_manifest_no_longer_allows_does_not_block_other_changes(manifest):
    # Stored while the manifest still allowed it: left out with the reason, so the next save goes through.
    stored = {
        "v": 1,
        "settings": {},
        "notifications": {
            "watcher-failed": {"enabled": False, "priority": "high"},
            "gifts-bought": {"to": ["alex"], "channels": ["push"]},
        },
    }
    doc = m.read_doc(manifest, json.dumps(stored))
    assert doc.notifications == {"watcher-failed": {"priority": "high"}, "gifts-bought": {"channels": ("push",)}}
    assert doc.problems == [
        "watcher-failed is critical and cannot be switched off",
        "gifts-bought has fixed recipients: its project says who gets it",
    ]
    text = m.write_doc(manifest, {"buy_now_discount_pct": 40}, doc.notifications)
    assert m.read_doc(manifest, text).problems == []


def test_reading_a_document_keeps_what_is_valid(manifest):
    doc = m.read_doc(
        manifest,
        json.dumps(
            {
                "settings": {"buy_now_discount_pct": 200, "mode": "thorough", "gone": 1, "ntfy.topic": "x"},
                "notifications": {"deal-alert": {"priority": "loud"}, "gone": {}, "watcher-failed": {"to": ["sam"]}},
            }
        ),
    )
    assert doc.settings == {"mode": "thorough"}
    assert doc.notifications == {"watcher-failed": {"to": ("sam",)}}
    assert doc.problems == [
        "buy_now_discount_pct must be at most 90",
        "gone is not a declared setting",
        "ntfy.topic is kept in a parameter of its own, not in the document",
        "deal-alert: priority must be one of: min, low, default, high, urgent",
        "gone is not a declared notification",
    ]


@pytest.mark.parametrize(
    "raw, problem",
    [
        (None, None),
        ("  ", None),
        ("{", "the stored document is not JSON"),
        ("[]", "the stored document is not a JSON object"),
        ('{"settings": [], "notifications": 3}', "settings is not a JSON object"),
    ],
)
def test_a_broken_document_reads_as_empty(manifest, raw, problem):
    doc = m.read_doc(manifest, raw)
    assert (doc.settings, doc.notifications) == ({}, {})
    assert (doc.problems[:1] or [None])[0] == problem


def test_the_global_rule():
    text = m.write_global(
        dt.datetime(2026, 12, 24, 8, 0, tzinfo=dt.timezone(dt.timedelta(hours=-5))),
        {"start": "22:00", "end": "07:00", "tz": "America/New_York"},
    )
    rule, found = m.read_global(text)
    assert found == []
    utc = dt.timezone.utc
    assert rule.paused(dt.datetime(2026, 12, 24, 12, 59, tzinfo=utc))
    assert not rule.paused(dt.datetime(2026, 12, 24, 13, 0, tzinfo=utc))
    # 03:30 UTC is 22:30 in New York in December; 13:00 UTC is 08:00.
    assert rule.quiet(dt.datetime(2026, 12, 23, 3, 30, tzinfo=utc))
    assert rule.quiet(dt.datetime(2026, 12, 23, 11, 59, tzinfo=utc))
    assert not rule.quiet(dt.datetime(2026, 12, 23, 13, 0, tzinfo=utc))
    daytime = m.QuietHours(dt.time(13, 0), dt.time(14, 0), "UTC")
    assert daytime.contains(dt.datetime(2026, 1, 1, 13, 30, tzinfo=utc))
    assert not daytime.contains(dt.datetime(2026, 1, 1, 14, 0, tzinfo=utc))
    assert json.loads(m.write_global(None, None)) == {"paused_until": None, "quiet_hours": None}
    assert m.read_global(None) == (m.Global(), [])
    assert not m.Global().paused(dt.datetime.now(utc)) and not m.Global().quiet(dt.datetime.now(utc))


def test_a_global_rule_that_does_not_fit_is_left_out_in_part():
    rule, found = m.read_global(
        json.dumps({"paused_until": "2026-12-24T08:00:00Z", "quiet_hours": {"start": "22:00", "end": "x", "tz": "UTC"}})
    )
    assert rule.paused_until == dt.datetime(2026, 12, 24, 8, 0, tzinfo=dt.timezone.utc)
    assert rule.quiet_hours is None and found == ["quiet_hours start and end must be times like 22:00"]
    assert m.read_global("{")[1] == ["the global rule is not JSON"]
    assert m.read_global("[]")[1] == ["the global rule is not a JSON object"]
    for bad in ({"paused_until": 5}, {"paused_until": "tomorrow"}, {"paused_until": "2026-12-24T08:00:00"}):
        assert m.read_global(json.dumps(bad)) == (m.Global(), [m.read_global(json.dumps(bad))[1][0]])
    for bad in ("22:00-07:00", {"start": "22:00", "end": "07:00", "tz": "Mars/Olympus"}):
        assert m.read_global(json.dumps({"quiet_hours": bad}))[0].quiet_hours is None
    with pytest.raises(ValueProblem):
        m.write_global(dt.datetime(2026, 1, 1), None)
    with pytest.raises(ValueProblem):
        m.write_global(None, {"start": "22:00"})


def test_the_rest_of_the_edges(tmp_path, monkeypatch):
    with pytest.raises(ValueProblem, match="k must be a number"):
        setting("float", default=None).parse("abc")
    assert m.parse_rule_fields({"topic": "deals"}) == {"topic": "deals"}
    titled = m.parse_manifest(
        {"project": "p", "prefix": "/p/prod", "settings": [{"key": "k", "type": "int", "default": 1, "title": None}]}
    )
    assert titled.setting("k").title == ""
    # Without PyYAML a YAML manifest says what to install; a JSON one still loads.
    import sys

    monkeypatch.setitem(sys.modules, "yaml", None)
    path = tmp_path / "settings.yaml"
    path.write_text("project: p\nprefix: /p/prod\n")
    with pytest.raises(ManifestError, match=r'pip install "notify\[settings\]"'):
        m.load_manifest(path)


def test_a_value_as_parameter_text_reads_back_the_same():
    import datetime as dt
    from decimal import Decimal

    cases = [
        ("bool", True, "true"),
        ("bool", False, "false"),
        ("int", 30, "30"),
        ("float", 2.5, "2.5"),
        ("string", "hello", "hello"),
        ("list", ["alpha", "beta"], "alpha,beta"),
        ("time", dt.time(7, 30), "07:30"),
        ("duration", dt.timedelta(minutes=90), "1h30m"),
        ("money", Decimal("12.50"), "12.50"),
    ]
    for kind, value, text in cases:
        one = setting(kind, default=None)
        assert one.to_text(value) == text, kind
        assert one.parse(text) == value, kind
    assert setting("int", default=None).to_text(None) == ""


def test_a_manifest_is_read_from_text():
    text = "project: example\nprefix: /example/prod\nsettings:\n  - {key: pct, type: int, default: 30}\n"
    assert m.read_manifest(text, "example.yaml").setting("pct").default == 30
    assert m.read_manifest('{"project": "example", "prefix": "/example/prod"}', as_json=True).project == "example"
    with pytest.raises(ManifestError, match="example.yaml: not valid YAML"):
        m.read_manifest("project: [", "example.yaml")
    with pytest.raises(ManifestError, match="not valid JSON"):
        m.read_manifest("{", as_json=True)
