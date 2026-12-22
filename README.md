# notify

Email notification helpers shared by the personal projects
(`bronco-price-alerter`, `flight-price-alerter`, `virtual-closet`): an
`EmailConfig`, `send_email`, `log_alert` as the no-credentials fallback, and
`smtp_config` to resolve the settings from environment variables or AWS SSM
Parameter Store.

## Install

There is no PyPI package. Install from git, pinned to a tag:

```bash
pip install "notify @ git+https://github.com/mdanifo/notify@v0.2.0"
# with the SSM Parameter Store path:
pip install "notify[ssm] @ git+https://github.com/mdanifo/notify@v0.2.0"
```

`boto3` is only needed for the SSM path. A caller configured from environment
variables can skip the `[ssm]` extra.

## Use

```python
from notify import EmailConfig, send_email, log_alert, smtp_config

# Per-project prefix for the recipient, shared prefix for the credentials.
cfg = smtp_config(prefix="/my-project/prod", shared_prefix="/shared/prod")
if cfg:
    send_email("Subject", "plain body", EmailConfig(**cfg),
               html_body="<p>optional rich body</p>")
else:
    log_alert("Subject", "plain body")  # SMTP not configured yet: log it instead
```

`send_email` raises whatever `smtplib` raises, so a bad SMTP setup fails the
job instead of dropping the message. `log_alert` logs at WARNING with the
subject and body as record fields.

## Configuration

Each setting is read from an environment variable first, then from SSM. An
empty environment variable counts as unset. Two SSM prefixes:

- `prefix` (or the `PARAMETER_PREFIX` env var): the per-project path, for
  example `/bronco-price-alerter/prod`.
- `shared_prefix` (or `SHARED_PARAMETER_PREFIX`): where the shared SMTP
  credentials live, for example `/shared/prod`.

Credentials resolve shared-first: rotating the Gmail App Password under
`/shared/prod` reaches every project, and a stale per-project copy is ignored.
Recipient, sender, host and port resolve project-first, which lets each project
say where its mail goes. A prefix left unset is skipped, and configuration from
environment variables alone needs no AWS.

| Setting   | Env var            | SSM name (under a prefix) | Default          |
|-----------|--------------------|---------------------------|------------------|
| Username  | `SMTP_USERNAME`    | `smtp/username`           | required         |
| Password  | `SMTP_PASSWORD`    | `smtp/password`           | required         |
| Recipient | `ALERT_EMAIL_TO`   | `alert-email/to`          | required         |
| Sender    | `ALERT_EMAIL_FROM` | `alert-email/from`        | the username     |
| Host      | `SMTP_HOST`        | `smtp/host`               | `smtp.gmail.com` |
| Port      | `SMTP_PORT`        | `smtp/port`               | `587`            |

`smtp_config()` returns `None` unless username, password and recipient all
resolve, which is the cue to fall back to `log_alert`. Secrets live as SSM
`SecureString` parameters set out of band; this library only reads them.

Use a Gmail App Password, not the account password:
https://support.google.com/accounts/answer/185833

## Settings

A project declares its settings and notifications in a manifest, `settings.yaml`,
and reads them through `notify.settings`. Needs the `settings` extra for YAML
(`pip install "notify[settings,ssm] @ git+https://github.com/mdanifo/notify@<tag>"`);
a `settings.json` manifest needs nothing.

```yaml
project: example                       # short id, unique
title: Example
prefix: /example/prod               # this project's Parameter Store path
settings:
  - key: buy_now_discount_pct
    type: int                       # bool int float string enum list time duration money secret
    default: 30
    min: 0
    max: 90
    env: BUY_NOW_DISCOUNT_PCT       # optional: an environment variable that overrides it
    title: Buy-now discount
    help: A deal at or above this discount is flagged "buy now".
  - key: ntfy.topic
    type: secret                    # its own SecureString: /example/prod/ntfy/topic
notifications:
  - id: deal-alert
    title: Deal alerts
    schedule: checked every 10 minutes
    default: {channels: [push], to: [owner]}
  - id: watcher-failed
    critical: true                  # cannot be switched off, paused or made quiet
```

```python
from notify import settings

cfg = settings.load("settings.yaml")
pct = cfg.get("buy_now_discount_pct")   # an int; time, duration and money come typed too
if cfg.enabled("deal-alert"):           # on, and nothing is paused
    ...
```

Each setting resolves in this order: its environment variable (only if the
manifest names one; empty counts as unset), then the centrally changed value,
then the manifest's default. Nothing fails because the central store does:
what cannot be read is the last value this process saw, or the default, and a
stored value that does not fit its setting is ignored with a warning. Only a
key the manifest does not declare raises (`UnknownSetting`), so a typo fails a
test.

What was changed centrally is one JSON document per project, the parameter
`<prefix>/settings`, holding only what differs from the defaults. Secrets, and
settings that name a `param`, are parameters of their own. `notify.manifest`
reads and writes these documents; the settings service uses the same code.

| Source | Reads | Used when |
|--------|-------|-----------|
| `ssm`  | Parameter Store, each value reused for 15 seconds | inside a Lambda function, or `NOTIFY_SETTINGS_SOURCE=ssm` |
| `file` | `~/.config/danifo-settings/<project>/settings.json`, or `$NOTIFY_SETTINGS_DIR/settings.json`, read again whenever it changes | that file exists, or `NOTIFY_SETTINGS_SOURCE=file` |
| `none` | nothing: environment variables and defaults | otherwise, or `NOTIFY_SETTINGS_SOURCE=none` |

Set `NOTIFY_SETTINGS_SOURCE=none` in a test suite, so a run on a machine that
has synced files does not read production's settings. `NOTIFY_MANIFEST` names
the manifest when `load()` is given no path, and `NOTIFY_SETTINGS_TTL` changes
the 15 seconds.

`notify check [settings.yaml ...]` checks manifests and exits 1 if one is not
valid. Run it in the project's tests.

## Tests

```bash
pip install -e ".[dev]"
pytest
```

The suite fakes `smtplib.SMTP` and the SSM client; nothing leaves the process.
CI runs it on Python 3.9 and 3.12.

## Infrastructure

None. The two account-wide stacks that used to live in `infra/`, the shared
alarms SNS topic (`shared-alarms`) and the account CloudTrail
(`account-trail`), moved to the AWS foundation in tech-misc
(`aws-foundation/`) on 2026-12-21, next to the function that mails the alarm
topic.
