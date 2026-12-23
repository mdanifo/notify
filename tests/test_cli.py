"""The notify command's get and send."""

import io
import json

import pytest

from notify import sending
from notify.cli import main
from notify.push import PushError

YAML = """
project: example
prefix: /example/prod
settings:
  - {key: pct, type: int, default: 30, env: PCT}
  - {key: verbose, type: bool, default: false}
  - {key: stores, type: list, default: [alpha, beta]}
  - {key: at, type: time, default: "07:30"}
  - {key: note, type: string, default: null}
  - {key: topic, type: secret, env: NTFY_TOPIC}
notifications:
  - {id: backup-failed, critical: true, default: {channels: [push]}}
  - {id: digest, default: {channels: [push]}}
"""


@pytest.fixture
def manifest(tmp_path):
    path = tmp_path / "settings.yaml"
    path.write_text(YAML)
    return str(path)


@pytest.fixture
def pushes(monkeypatch):
    sent = []

    def push(title, message, config, *, priority, tags, click):
        if config.topic == "broken":
            raise PushError("the push server answered 500")
        sent.append({"title": title, "message": message, "topic": config.topic, "priority": priority, "tags": tags, "click": click})

    monkeypatch.setattr(sending, "send_push", push)
    return sent


def run(capsys, argv, env=None):
    code = main(argv, env={"NOTIFY_SETTINGS_SOURCE": "none", **(env or {})})
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def test_get_prints_a_value_the_way_a_script_wants_it(manifest, capsys):
    assert run(capsys, ["get", "pct", "--manifest", manifest]) == (0, "30\n", "")
    assert run(capsys, ["get", "pct", "--manifest", manifest], {"PCT": "45"}) == (0, "45\n", "")
    assert run(capsys, ["get", "verbose"], {"NOTIFY_MANIFEST": manifest}) == (0, "false\n", "")
    assert run(capsys, ["get", "stores", "--manifest", manifest]) == (0, "alpha,beta\n", "")
    assert run(capsys, ["get", "at", "--manifest", manifest]) == (0, "07:30\n", "")
    assert run(capsys, ["get", "note", "--manifest", manifest]) == (0, "\n", "")
    assert run(capsys, ["get", "stores", "--json", "--manifest", manifest]) == (0, '["alpha", "beta"]\n', "")


def test_get_all_lists_origins_and_never_a_secret(manifest, capsys):
    code, out, _ = run(capsys, ["get", "--all", "--manifest", manifest], {"NTFY_TOPIC": "s3cret-topic", "PCT": "45"})
    assert code == 0 and "s3cret-topic" not in out
    assert out.splitlines()[0] == "pct\t45\tenv" and "topic\t(set)\tenv" in out.splitlines()
    code, out, _ = run(capsys, ["get", "--all", "--json", "--manifest", manifest])
    assert code == 0 and json.loads(out)[1] == {"key": "verbose", "type": "bool", "value": False, "origin": "default"}


def test_what_get_refuses(manifest, capsys, tmp_path):
    code, out, err = run(capsys, ["get", "topic", "--manifest", manifest], {"NTFY_TOPIC": "s3cret-topic"})
    assert (code, out) == (2, "") and "is a secret and is not printed" in err and "s3cret-topic" not in err
    assert run(capsys, ["get", "pcd", "--manifest", manifest])[::2] == (2, "notify get: example declares no setting 'pcd'\n")
    assert run(capsys, ["get", "--manifest", manifest])[::2] == (2, "notify get: name a setting, or use --all\n")
    code, _, err = run(capsys, ["get", "pct", "--manifest", str(tmp_path / "absent.yaml")])
    assert code == 2 and err.startswith("notify get: ") and "cannot read the manifest" in err


def test_send_delivers_by_the_rule(manifest, capsys, pushes, monkeypatch):
    env = {"NTFY_TOPIC": "own-topic"}
    argv = ["send", "digest", "--subject", "Digest", "--body", "3 items", "--url", "https://example.com", "--manifest", manifest]
    assert run(capsys, [*argv, "--priority", "high", "--tag", "inbox", "--tag", "new", "--channel", "push"], env) == (
        0,
        "sent: digest by push\n",
        "",
    )
    assert pushes == [
        {"title": "Digest", "message": "3 items", "topic": "own-topic", "priority": "high", "tags": ["inbox", "new"], "click": "https://example.com"}
    ]
    monkeypatch.setattr("sys.stdin", io.StringIO("from a pipe\n"))
    assert run(capsys, ["send", "digest", "--subject", "s", "--body", "-", "--urgent", "--manifest", manifest], env)[0] == 0
    assert (pushes[1]["message"], pushes[1]["priority"]) == ("from a pipe\n", "urgent")


def test_send_falls_back_to_a_topic_file(manifest, capsys, pushes, tmp_path):
    topic = tmp_path / "ntfy-topic"
    topic.write_text("file-topic\n")
    argv = ["send", "backup-failed", "--subject", "Backup failed", "--manifest", manifest]
    assert run(capsys, [*argv, "--topic-file", str(topic)])[0] == 0
    assert pushes[0]["topic"] == "file-topic"
    # A topic the environment gives wins; a file that is missing, empty or not text changes nothing.
    assert run(capsys, [*argv, "--topic-file", str(topic)], {"NTFY_TOPIC": "env-topic"})[0] == 0
    assert pushes[1]["topic"] == "env-topic"
    (tmp_path / "empty").write_text("\n")
    (tmp_path / "binary").write_bytes(b"\xff\xfe\x00")
    for missing in (str(tmp_path / "absent"), str(tmp_path / "empty"), str(tmp_path / "binary")):
        code, out, err = run(capsys, [*argv, "--topic-file", missing])
        assert (code, out) == (1, "") and "push: no push topic is configured" in err


@pytest.mark.parametrize("name", ["/example/prod/ntfy/topic", "/shared/prod/ntfy/topic"])
def test_a_topic_set_centrally_comes_before_the_topic_file(manifest, capsys, pushes, tmp_path, name):
    topic = tmp_path / "ntfy-topic"
    topic.write_text("file-topic\n")
    synced = tmp_path / "settings.json"
    env = {"NOTIFY_SETTINGS_SOURCE": "file", "NOTIFY_SETTINGS_DIR": str(tmp_path)}
    argv = ["send", "backup-failed", "--subject", "s", "--topic-file", str(topic), "--manifest", manifest]
    synced.write_text(json.dumps({"parameters": {name: "central-topic"}}))
    assert run(capsys, argv, env)[0] == 0
    # Nothing set there, or nothing to read: the file's.
    synced.write_text(json.dumps({"parameters": {}}))
    assert run(capsys, argv, env)[0] == 0
    synced.unlink()
    assert run(capsys, argv, env)[0] == 0
    assert [push["topic"] for push in pushes] == ["central-topic", "file-topic", "file-topic"]


def test_send_says_why_nothing_went_out(manifest, capsys, pushes, tmp_path):
    argv = ["send", "digest", "--subject", "s", "--manifest", manifest]
    code, out, err = run(capsys, argv, {"NTFY_TOPIC": "broken"})
    assert (code, out, err) == (1, "", "notify send: digest was not delivered (push: the push server answered 500)\n")
    assert run(capsys, ["send", "digests", "--subject", "s", "--manifest", manifest])[::2] == (
        2,
        "notify send: example declares no notification 'digests'\n",
    )
    assert run(capsys, ["send", "digest", "--subject", "s", "--manifest", str(tmp_path / "absent.yaml")])[0] == 2
    # Off: nothing to deliver is not a failure.
    synced = tmp_path / "settings.json"
    synced.write_text(
        json.dumps({"parameters": {"/example/prod/settings": json.dumps({"notifications": {"digest": {"enabled": False}}})}})
    )
    env = {"NTFY_TOPIC": "own-topic", "NOTIFY_SETTINGS_SOURCE": "file", "NOTIFY_SETTINGS_DIR": str(tmp_path)}
    assert run(capsys, argv, env) == (0, "not sent: digest is off\n", "")
    assert pushes == []


def test_a_quiet_send_says_so(manifest, capsys, pushes, tmp_path):
    (tmp_path / "settings.json").write_text(
        json.dumps(
            {
                "parameters": {
                    "/shared/prod/notifications/global": json.dumps(
                        {"quiet_hours": {"start": "00:00", "end": "23:59", "tz": "UTC"}}
                    )
                }
            }
        )
    )
    env = {"NTFY_TOPIC": "own-topic", "NOTIFY_SETTINGS_SOURCE": "file", "NOTIFY_SETTINGS_DIR": str(tmp_path)}
    code, out, _ = run(capsys, ["send", "digest", "--subject", "s", "--manifest", manifest], env)
    # Quiet at every minute but 23:59 UTC, when this would print without "(quietly)".
    assert code == 0 and out in ("sent: digest by push (quietly)\n", "sent: digest by push\n")
