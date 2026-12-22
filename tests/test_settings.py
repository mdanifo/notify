"""Sources, and resolving a setting: environment, central value, default."""

import datetime as dt
import json
import logging
import os
import subprocess
import sys

import pytest

from notify import settings
from notify import sources
from notify.cli import main
from notify.manifest import ManifestError, Rule, parse_manifest
from notify.sources import FileSource, NullSource, SourceError, SsmSource

MANIFEST = parse_manifest(
    {
        "project": "example",
        "prefix": "/example/prod",
        "settings": [
            {"key": "pct", "type": "int", "default": 30, "min": 0, "max": 90, "env": "PCT"},
            {"key": "stores", "type": "list", "default": ["alpha"]},
            {"key": "topic", "type": "secret", "env": "NTFY_TOPIC"},
            {"key": "emails_on", "type": "bool", "default": True, "param": "/example/prod/emails-on"},
        ],
        "notifications": [
            {"id": "deal-alert", "default": {"channels": ["push"]}},
            {"id": "watcher-failed", "critical": True},
        ],
    }
)
DOC = "/example/prod/settings"
GLOBAL = "/shared/prod/notifications/global"
UTC = dt.timezone.utc


class FakeSource:
    """Parameters by name. ``down`` makes every read fail; ``calls`` records them."""

    ttl = 15.0

    def __init__(self, **parameters):
        self.parameters = parameters
        self.down = False
        self.calls = []

    def parameter(self, name):
        self.calls.append(name)
        if self.down:
            raise SourceError("Parameter Store: ThrottlingException")
        return self.parameters.get(name)


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def make(source=None, env=None, **kwargs):
    return settings.Settings(MANIFEST, source, env=env or {}, **kwargs)


def doc(**values):
    return json.dumps({"settings": values})


# --- sources ------------------------------------------------------------------------


class NotFound(Exception):
    response = {"Error": {"Code": "ParameterNotFound", "Message": "nope"}}


class Denied(Exception):
    response = {"Error": {"Code": "AccessDeniedException", "Message": "user arn:aws:iam::123:user/x is not allowed"}}


class FakeSsm:
    def __init__(self, outcome):
        self.outcome = outcome
        self.calls = []

    def get_parameter(self, **kwargs):
        self.calls.append(kwargs)
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return {"Parameter": {"Value": self.outcome}}


def test_parameter_store_tells_not_set_from_not_readable():
    found = FakeSsm("40")
    assert SsmSource(found).parameter("/a/b") == "40"
    assert found.calls == [{"Name": "/a/b", "WithDecryption": True}]
    assert SsmSource(FakeSsm(NotFound())).parameter("/a/b") is None
    with pytest.raises(SourceError) as caught:
        SsmSource(FakeSsm(Denied())).parameter("/a/b")
    # AWS's code, never its message: that one names an identity.
    assert str(caught.value) == "Parameter Store: AccessDeniedException"
    with pytest.raises(SourceError, match="Parameter Store: ConnectionError"):
        SsmSource(FakeSsm(ConnectionError("no route to ssm.us-east-1"))).parameter("/a/b")


def test_parameter_store_shares_smtp_configs_client(monkeypatch):
    from notify import config

    client = FakeSsm("x")
    monkeypatch.setattr(config, "_ssm_client", client)
    assert SsmSource().parameter("/a") == "x"


def write_synced(path, parameters, synced_at=None):
    synced_at = synced_at or dt.datetime.now(UTC).isoformat()
    path.write_text(json.dumps({"v": 1, "synced_at": synced_at, "parameters": parameters}))


def test_a_synced_file_is_read_again_when_it_changes(tmp_path):
    path = tmp_path / "settings.json"
    source = FileSource(path)
    with pytest.raises(SourceError, match="no synced settings"):
        source.parameter(DOC)
    write_synced(path, {DOC: doc(pct=40), "/n": 5})
    assert source.parameter(DOC) == doc(pct=40)
    assert source.parameter("/absent") is None and source.parameter("/n") is None
    # Replaced the way a sync does it: a new file moved over the old one.
    fresh = tmp_path / "settings.json.new"
    write_synced(fresh, {DOC: doc(pct=41)})
    os.replace(fresh, path)
    assert source.parameter(DOC) == doc(pct=41)


@pytest.mark.parametrize("content", ["{", "[]", '{"parameters": []}'])
def test_a_synced_file_that_cannot_be_used_is_a_source_error(tmp_path, content):
    path = tmp_path / "settings.json"
    path.write_text(content)
    with pytest.raises(SourceError):
        FileSource(path).parameter(DOC)


def test_an_old_synced_file_is_used_and_says_so(tmp_path, caplog):
    path = tmp_path / "settings.json"
    write_synced(path, {DOC: doc(pct=40)}, synced_at="2020-01-01T00:00:00Z")
    with caplog.at_level(logging.WARNING, logger="notify.sources"):
        assert FileSource(path).parameter(DOC) == doc(pct=40)
    assert [r.event for r in caplog.records] == ["settings_stale"]
    caplog.clear()
    write_synced(path, {DOC: doc(pct=40)}, synced_at="not a time")
    with caplog.at_level(logging.WARNING, logger="notify.sources"):
        FileSource(path).parameter(DOC)
    assert caplog.records == []


def test_where_the_synced_file_is(tmp_path):
    assert sources.settings_file("example", {"HOME": "/home/x"}).as_posix() == (
        "/home/x/.config/danifo-settings/example/settings.json"
    )
    assert sources.settings_file("example", {"NOTIFY_SETTINGS_DIR": "/settings"}).as_posix() == "/settings/settings.json"
    assert sources.settings_file("example", {}).name == "settings.json"
    assert sources.settings_file("example").parts[-2] == "example"


def test_the_environment_picks_the_source(tmp_path):
    home = {"HOME": str(tmp_path)}
    assert isinstance(sources.pick_source("example", {**home, "NOTIFY_SETTINGS_SOURCE": "none"}), NullSource)
    assert isinstance(sources.pick_source("example", {**home, "NOTIFY_SETTINGS_SOURCE": " SSM "}), SsmSource)
    picked = sources.pick_source("example", {**home, "NOTIFY_SETTINGS_SOURCE": "file"})
    assert isinstance(picked, FileSource) and picked.path == sources.settings_file("example", home)
    with pytest.raises(ValueError, match="must be ssm, file or none"):
        sources.pick_source("example", {**home, "NOTIFY_SETTINGS_SOURCE": "http"})
    # Left to itself: Parameter Store in a Lambda function, the synced file where there is one, else nothing.
    assert isinstance(sources.pick_source("example", {**home, "AWS_LAMBDA_FUNCTION_NAME": "f"}), SsmSource)
    assert isinstance(sources.pick_source("example", home), NullSource)
    path = sources.settings_file("example", home)
    path.parent.mkdir(parents=True)
    write_synced(path, {})
    assert isinstance(sources.pick_source("example", home), FileSource)
    assert NullSource().parameter("/a") is None


# --- resolution ---------------------------------------------------------------------


def test_the_order_is_environment_then_central_then_default():
    source = FakeSource(**{DOC: doc(pct=40)})
    assert make().resolve("pct") == (30, "default")
    assert make(source).resolve("pct") == (40, "central")
    assert make(source, {"PCT": "55"}).resolve("pct") == (55, "env")
    # An empty variable counts as unset, as in smtp_config.
    assert make(source, {"PCT": ""}).get("pct") == 40


def test_a_variable_that_does_not_fit_is_passed_over(caplog):
    cfg = make(FakeSource(**{DOC: doc(pct=40)}), {"PCT": "lots"})
    with caplog.at_level(logging.WARNING, logger="notify.settings"):
        assert cfg.get("pct") == 40
        assert cfg.get("pct") == 40
    assert [r.event for r in caplog.records] == ["settings_env_ignored"]


def test_a_stored_value_that_does_not_fit_is_ignored_with_one_warning(caplog):
    cfg = make(FakeSource(**{DOC: doc(pct=500, stores=["beta"])}), ttl=0)
    with caplog.at_level(logging.WARNING, logger="notify.settings"):
        assert cfg.get("pct") == 30
        assert cfg.get("pct") == 30
        assert cfg.get("stores") == ["beta"]
    assert [r.getMessage() for r in caplog.records] == ["Stored setting ignored: pct must be at most 90"]


def test_a_setting_with_a_parameter_of_its_own():
    source = FakeSource(**{"/example/prod/emails-on": "false", "/example/prod/topic": "tk"})
    cfg = make(source)
    assert cfg.resolve("emails_on") == (False, "central")
    assert cfg.get("topic") == "tk"
    assert make(source, {"NTFY_TOPIC": "from-env"}).get("topic") == "from-env"
    assert make().get("topic") is None and make().get("emails_on") is True
    source.parameters["/example/prod/emails-on"] = "perhaps"
    assert make(source).get("emails_on") is True


def test_a_key_the_manifest_does_not_declare_raises():
    with pytest.raises(settings.UnknownSetting):
        make().get("pcd")
    with pytest.raises(settings.UnknownNotification):
        make().rule("deal")
    with pytest.raises(settings.UnknownNotification):
        make().enabled("deal")


def test_a_list_is_a_copy():
    cfg = make()
    cfg.get("stores").append("beta")
    assert cfg.get("stores") == ["alpha"]


def test_a_value_is_reused_for_the_ttl_and_no_longer():
    source, clock = FakeSource(**{DOC: doc(pct=40)}), Clock()
    cfg = make(source, clock=clock)
    assert [cfg.get("pct"), cfg.get("pct")] == [40, 40]
    assert source.calls == [DOC]
    source.parameters[DOC] = doc(pct=41)
    clock.t += 14
    assert cfg.get("pct") == 40
    clock.t += 1
    assert cfg.get("pct") == 41
    assert source.calls == [DOC, DOC]
    source.parameters[DOC] = doc(pct=42)
    cfg.refresh()
    assert cfg.get("pct") == 42


def test_the_ttl_can_be_set():
    source = FakeSource(**{DOC: doc(pct=40)})
    assert make(source, {"NOTIFY_SETTINGS_TTL": "0"})._ttl == 0
    assert make(source, {"NOTIFY_SETTINGS_TTL": "-3"})._ttl == 0
    assert make(source, {"NOTIFY_SETTINGS_TTL": "soon"})._ttl == 15
    assert make(source, ttl=2)._ttl == 2
    assert make()._ttl == 0


def test_when_the_store_cannot_be_read_the_last_value_stands(caplog):
    source, clock = FakeSource(**{DOC: doc(pct=40)}), Clock()
    cfg = make(source, clock=clock)
    assert cfg.get("pct") == 40
    source.down = True
    clock.t += 60
    with caplog.at_level(logging.WARNING, logger="notify.settings"):
        assert cfg.get("pct") == 40
        clock.t += 60
        assert cfg.get("pct") == 40
    assert [r.event for r in caplog.records] == ["settings_source_error"]
    # Back up: the new value, and a later outage is reported again.
    source.down = False
    source.parameters[DOC] = doc(pct=41)
    clock.t += 60
    assert cfg.get("pct") == 41
    source.down = True
    clock.t += 60
    with caplog.at_level(logging.WARNING, logger="notify.settings"):
        assert cfg.get("pct") == 41
    assert len(caplog.records) == 2


def test_a_store_that_was_never_readable_gives_defaults_without_a_call_per_lookup():
    source, clock = FakeSource(), Clock()
    source.down = True
    cfg = make(source, clock=clock)
    assert [cfg.get("pct"), cfg.get("pct"), cfg.rule("deal-alert")] == [30, 30, Rule(channels=("push",))]
    assert source.calls == [DOC]


def test_a_synced_file_change_applies_at_once(tmp_path):
    path = tmp_path / "settings.json"
    write_synced(path, {DOC: doc(pct=40)})
    cfg = make(FileSource(path))
    assert cfg.get("pct") == 40
    fresh = tmp_path / "new"
    write_synced(fresh, {DOC: doc(pct=45)})
    os.replace(fresh, path)
    assert cfg.get("pct") == 45
    path.unlink()
    assert cfg.get("pct") == 45  # the sync's file is gone: the last value stands


# --- notifications ------------------------------------------------------------------


def test_a_rule_is_the_default_with_what_was_changed():
    stored = json.dumps({"notifications": {"deal-alert": {"enabled": False, "channels": ["email"]}}})
    cfg = make(FakeSource(**{DOC: stored}))
    assert cfg.rule("deal-alert") == Rule(enabled=False, channels=("email",))
    assert cfg.rule("watcher-failed") == Rule()
    assert not cfg.enabled("deal-alert") and cfg.enabled("watcher-failed")
    assert make().enabled("deal-alert")


def test_the_pause_and_quiet_hours(caplog):
    rule = json.dumps(
        {"paused_until": "2026-12-24T13:00:00Z", "quiet_hours": {"start": "22:00", "end": "07:00", "tz": "UTC"}}
    )
    night = dt.datetime(2026, 12, 23, 23, 0, tzinfo=UTC)
    cfg = make(FakeSource(**{GLOBAL: rule}), now=lambda: night)
    assert cfg.paused() and cfg.quiet_now()
    assert not cfg.enabled("deal-alert")
    assert cfg.enabled("watcher-failed")  # critical: the pause does not apply
    later = dt.datetime(2026, 12, 24, 14, 0, tzinfo=UTC)
    assert not cfg.paused(later) and not cfg.quiet_now(later) and cfg.enabled("deal-alert", later)
    assert not make().paused() and not make().quiet_now()
    with caplog.at_level(logging.WARNING, logger="notify.settings"):
        broken = make(FakeSource(**{GLOBAL: '{"paused_until": "whenever"}'}))
        assert not broken.paused() and not broken.paused()
    assert len(caplog.records) == 1


def test_describe_never_shows_a_secret():
    cfg = make(FakeSource(**{DOC: doc(pct=40), "/example/prod/topic": "tk_secret"}))
    described = cfg.describe()
    assert described == [
        {"key": "pct", "type": "int", "value": 40, "origin": "central"},
        {"key": "stores", "type": "list", "value": ["alpha"], "origin": "default"},
        {"key": "topic", "type": "secret", "value": "(set)", "origin": "central"},
        {"key": "emails_on", "type": "bool", "value": True, "origin": "default"},
    ]
    assert make().describe()[2]["value"] is None


# --- load and the command -----------------------------------------------------------

YAML = "project: example\nprefix: /example/prod\nsettings:\n  - {key: pct, type: int, default: 30}\n"


def test_load_reads_the_manifest_and_picks_the_source(tmp_path, monkeypatch):
    path = tmp_path / "settings.yaml"
    path.write_text(YAML)
    env = {"HOME": str(tmp_path), "NOTIFY_SETTINGS_SOURCE": "none"}
    cfg = settings.load(path, env=env)
    assert cfg.get("pct") == 30 and isinstance(cfg.source, NullSource)
    assert settings.load(env={**env, "NOTIFY_MANIFEST": str(path)}).manifest.project == "example"
    assert settings.load(path, source=FakeSource(**{DOC: doc(pct=41)}), env=env).get("pct") == 41
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("NOTIFY_SETTINGS_SOURCE", "none")
    assert settings.load().get("pct") == 30
    with pytest.raises(ManifestError):
        settings.load(tmp_path / "absent.yaml", env=env)


def test_notify_check(tmp_path, capsys, monkeypatch):
    good = tmp_path / "settings.yaml"
    good.write_text(YAML)
    bad = tmp_path / "bad.yaml"
    bad.write_text("project: example\n")
    assert main(["check", str(good)]) == 0
    assert capsys.readouterr().out == f"ok: {good}: example, 1 settings, 0 notifications\n"
    assert main(["check", str(good), str(bad)]) == 1
    captured = capsys.readouterr()
    assert captured.out.startswith("ok: ") and "prefix must be a parameter path" in captured.err
    monkeypatch.chdir(tmp_path)
    assert main(["check"]) == 0


def test_python_m_notify(tmp_path):
    (tmp_path / "settings.yaml").write_text(YAML)
    done = subprocess.run(
        [sys.executable, "-m", "notify", "check"], cwd=tmp_path, capture_output=True, text=True, check=False
    )
    assert (done.returncode, done.stdout) == (0, "ok: settings.yaml: example, 1 settings, 0 notifications\n")
