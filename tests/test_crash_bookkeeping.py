"""A crash in a scheduled or `--report` run (quick-261203-98p).

The night of 2026-10-17/18 left a log header and a raw traceback: no footer,
no email. The contract pinned here, always through `cli.main`:

- Exception: rc 1, a `<verb> failed: unexpected <Error>` line, a
  secrets-redacted traceback, the FAILED report, then the rc=1 footer;
- KeyboardInterrupt: rc 130, footer and report, no traceback;
- SystemExit: keeps its code, footer printed, then re-raised;
- interactive runs (neither --scheduled nor --report) are unchanged.

The config file and the job-log dir are tmp paths; the SMTP send is faked.
"""
import pytest
from pydantic import BaseModel, ValidationError

from pushframe.utils import settings

# Built by concatenation so no source line shown in a traceback ever holds a
# secret literally: a leak in these tests can only come from a VALUE.
STORED_TOKEN = 'stored' + '-auth-' + '0123456789abcdef'
ENV_PASSWORD = 'hunter2' + '-env-' + 'password'
SMTP_PASSWORD = 'smtp' + '-relay-' + 'pw-424242'
SHARE_TOKEN = 'AF1' + 'Qip' + 'Zz9_' * 10 + 'WXYZ'
PAGE_KEY = 'PAGE' + 'KEY' + '123456'
SESSION_TOKEN = 'tok-' + 'abcdef123'
LOCAL_PARTS = ('LOCAL', 'ONLY', '-s3cr3t-9f8e7d')
ALL_SECRETS = (STORED_TOKEN, ENV_PASSWORD, SMTP_PASSWORD, SHARE_TOKEN,
               PAGE_KEY, SESSION_TOKEN, ''.join(LOCAL_PARTS))

GSYNC_ARGV = ['google-sync', 'Cadre', '--frame', 'Fabrice', '--apply', '--yes']
SCHEDULED_REPORT = ['--scheduled', '--report', 'ERROR', '--report-tag',
                    'nightly']


@pytest.fixture
def cfg_path(tmp_path, monkeypatch):
    path = tmp_path / "config.json"
    monkeypatch.setattr(settings, "CONFIG_PATH", path)
    return path


@pytest.fixture
def unit_dir(tmp_path, monkeypatch):
    d = tmp_path / "systemd" / "user"
    d.mkdir(parents=True)
    monkeypatch.setattr("pushframe.schedule.UNIT_DIR", d)
    state = tmp_path / "state" / "pushframe"
    monkeypatch.setattr("pushframe.schedule.LOG_DIR", state)
    return d


def _clean_env(monkeypatch):
    for var in ('PUSHFRAME_SMTP_HOST', 'PUSHFRAME_SMTP_PORT',
                'PUSHFRAME_SMTP_USER', 'PUSHFRAME_SMTP_PASSWORD',
                'PUSHFRAME_SMTP_FROM', 'PUSHFRAME_REPORT_TO',
                'PUSHFRAME_PASSWORD', 'AURA_PASSWORD'):
        monkeypatch.delenv(var, raising=False)


@pytest.fixture
def sent(cfg_path, unit_dir, monkeypatch):
    """A configured report transport whose send only records."""
    _clean_env(monkeypatch)
    from pushframe import config_store, report as report_mod
    config_store.update(auth_token=STORED_TOKEN,
                        report={'to': 'me@example.com',
                                'smtp_host': 'smtp.example.com',
                                'smtp_password': SMTP_PASSWORD})
    mails = []
    monkeypatch.setattr(
        report_mod, 'send',
        lambda cfg, subject, body, *, smtp_factory=None:
            mails.append((subject, body)))
    return mails


def _fake_gsync(monkeypatch, exc, *, line='Plan: 1 to upload'):
    def fake_run(album_target, frame_arg, **kw):
        print(line)
        raise exc

    monkeypatch.setattr('pushframe.gsync.run_google_sync', fake_run)


def _main(argv):
    """cli.main, turning an escaped exception into a plain test failure."""
    from pushframe import cli
    try:
        return cli.main(argv)
    except Exception as e:
        pytest.fail(f'main raised {type(e).__name__} instead of returning '
                    f'an exit code')


def _after(text, marker):
    assert marker in text
    return text.split(marker, 1)[1]


def test_scheduled_report_crash_emails_logs_and_closes_the_block(
        sent, monkeypatch, capsys):
    monkeypatch.setenv('PUSHFRAME_PASSWORD', ENV_PASSWORD)
    message = (f'boom {STORED_TOKEN} {ENV_PASSWORD} {SMTP_PASSWORD} '
               f'https://photos.google.com/share/{SHARE_TOKEN}'
               f'?key={PAGE_KEY} '
               + repr({'session_token': SESSION_TOKEN}))

    def fake_run(album_target, frame_arg, **kw):
        blob = ''.join(LOCAL_PARTS)  # a local of the crashing frame
        print('Plan: 1 to upload')
        raise RuntimeError(message if blob else '')

    monkeypatch.setattr('pushframe.gsync.run_google_sync', fake_run)

    rc = _main(GSYNC_ARGV + SCHEDULED_REPORT)
    out, err = capsys.readouterr()

    assert rc == 1
    assert out.splitlines()[0].startswith('=== run ')
    tail = _after(out, 'google-sync failed: unexpected RuntimeError')
    assert '=== run end rc=1 elapsed=' in tail
    assert 'Traceback (most recent call last)' in err

    assert len(sent) == 1
    subject, body = sent[0]
    assert 'FAILED' in subject and 'unexpected RuntimeError' in subject
    assert 'Plan: 1 to upload' in body
    assert 'Traceback (most recent call last)' in body
    assert '--- traceback (secrets redacted) ---' in body
    assert '***REDACTED***' in body
    for secret in ALL_SECRETS:
        for stream in (subject, body, out, err):
            assert secret not in stream
    assert 'AF1Qip…WXYZ' in err


def test_traceback_precedes_the_footer_in_a_merged_job_log(
        sent, monkeypatch, tmp_path):
    """systemd appends BOTH streams to <job>.log: the order must survive."""
    import sys
    _fake_gsync(monkeypatch, RuntimeError('boom'))
    log = tmp_path / 'merged.log'
    with log.open('a') as out_fh, log.open('a') as err_fh:
        with monkeypatch.context() as m:
            m.setattr(sys, 'stdout', out_fh)
            m.setattr(sys, 'stderr', err_fh)
            rc = _main(GSYNC_ARGV + SCHEDULED_REPORT)
    text = log.read_text()
    assert rc == 1
    order = [text.index('=== run '), text.index('Plan: 1 to upload'),
             text.index('google-sync failed: unexpected RuntimeError: boom'),
             text.index('Traceback (most recent call last)'),
             text.index('=== run end rc=1')]
    assert order == sorted(order)


def test_scheduled_validation_error_is_named(sent, monkeypatch, capsys):
    class _Model(BaseModel):
        count: int

    try:
        _Model(count='not-a-number')
    except ValidationError as e:
        error = e
    _fake_gsync(monkeypatch, error)

    rc = _main(GSYNC_ARGV + SCHEDULED_REPORT)
    out = capsys.readouterr().out

    assert rc == 1
    assert '=== run end rc=1' in out
    assert 'ValidationError' in sent[0][0]


def test_keyboard_interrupt_returns_130_with_footer_and_email(
        sent, monkeypatch, capsys):
    _fake_gsync(monkeypatch, KeyboardInterrupt())
    from pushframe import cli
    try:
        rc = cli.main(GSYNC_ARGV + SCHEDULED_REPORT)
    except KeyboardInterrupt:
        pytest.fail('KeyboardInterrupt escaped the bookkeeping')
    out, err = capsys.readouterr()

    assert rc == 130
    assert 'google-sync failed: interrupted (KeyboardInterrupt)' in out
    assert '=== run end rc=130' in out
    assert len(sent) == 1 and 'FAILED' in sent[0][0]
    assert 'Traceback' not in err
    assert 'Traceback' not in sent[0][1]


@pytest.mark.parametrize('code,expected_rc', [(3, 3), (None, 0),
                                              ('stop here', 1)])
def test_system_exit_keeps_its_code_and_gets_a_footer(
        sent, monkeypatch, capsys, code, expected_rc):
    _fake_gsync(monkeypatch, SystemExit(code))
    from pushframe import cli
    with pytest.raises(SystemExit) as caught:
        cli.main(GSYNC_ARGV + SCHEDULED_REPORT)
    out = capsys.readouterr().out
    assert caught.value.code == code
    assert f'=== run end rc={expected_rc} ' in out


def test_delivery_failure_never_masks_the_run(sent, monkeypatch, capsys):
    from pushframe import report as report_mod

    def broken_deliver(*a, **k):
        raise RuntimeError(f'relay exploded {STORED_TOKEN}')

    monkeypatch.setattr(report_mod, 'deliver', broken_deliver)
    _fake_gsync(monkeypatch, RuntimeError('boom'))

    rc = _main(GSYNC_ARGV + SCHEDULED_REPORT)
    out, err = capsys.readouterr()

    assert rc == 1
    assert '=== run end rc=1' in out
    assert 'report: not sent' in err
    assert STORED_TOKEN not in err


def test_second_interrupt_during_delivery_still_writes_the_footer(
        sent, monkeypatch, capsys):
    from pushframe import cli, report as report_mod

    def interrupted_deliver(*a, **k):
        raise KeyboardInterrupt

    monkeypatch.setattr(report_mod, 'deliver', interrupted_deliver)
    _fake_gsync(monkeypatch, RuntimeError('boom'))

    try:
        with pytest.raises(KeyboardInterrupt):
            cli.main(GSYNC_ARGV + SCHEDULED_REPORT)
    except RuntimeError:
        pytest.fail('the run exception escaped before any bookkeeping')
    assert '=== run end rc=1' in capsys.readouterr().out


def test_report_without_scheduled_still_emails_a_crash(sent, monkeypatch,
                                                       capsys):
    _fake_gsync(monkeypatch, RuntimeError('boom'))
    rc = _main(GSYNC_ARGV + ['--report', 'ERROR'])
    out = capsys.readouterr().out
    assert rc == 1
    assert len(sent) == 1 and 'unexpected RuntimeError' in sent[0][0]
    assert '=== run' not in out


def test_crash_report_redacts_the_command_line(sent, monkeypatch, capsys):
    """The album argument can be a capability URL; a crash email carries the
    command line, so it goes through the same scrub."""
    _fake_gsync(monkeypatch, RuntimeError('boom'))
    url = f'https://photos.google.com/share/{SHARE_TOKEN}?key={PAGE_KEY}'
    rc = _main(['google-sync', url, '--frame', 'Fabrice',
                '--report', 'ERROR'])
    assert rc == 1
    body = sent[0][1]
    assert SHARE_TOKEN not in body and PAGE_KEY not in body


@pytest.mark.parametrize('verb', ['sync', 'push'])
def test_scheduled_sync_and_push_crash_close_their_block(
        sent, monkeypatch, capsys, tmp_path, verb):
    def fake_run(*a, **k):
        raise RuntimeError(f'kaboom {STORED_TOKEN}')

    monkeypatch.setattr('pushframe.cli.run_sync', fake_run)

    rc = _main([verb, str(tmp_path), '--frame', 'X', '--apply', '--yes',
                '--scheduled', '--report-tag', 'nightly'])
    out, err = capsys.readouterr()

    assert rc == 1
    tail = _after(out, f'{verb} failed: unexpected RuntimeError')
    assert '=== run end rc=1' in tail
    assert 'Traceback (most recent call last)' in err
    assert STORED_TOKEN not in out + err
    assert sent == []


def test_interactive_crash_is_unchanged(sent, monkeypatch, capsys):
    _fake_gsync(monkeypatch, RuntimeError('boom'))
    from pushframe import cli
    with pytest.raises(RuntimeError, match='boom'):
        cli.main(['google-sync', 'Cadre', '--frame', 'Fabrice'])
    out = capsys.readouterr().out
    assert '=== run' not in out and 'run end' not in out
    assert sent == []


# --- report.redacted_traceback / redact_secrets ------------------------------

def _chained():
    try:
        try:
            raise ValueError(f'inner {STORED_TOKEN}')
        except ValueError as inner:
            raise RuntimeError(f'outer {SMTP_PASSWORD}') from inner
    except RuntimeError as outer:
        return outer


def test_redacted_traceback_covers_chained_exceptions(sent):
    from pushframe.report import redacted_traceback
    text = redacted_traceback(_chained())
    assert 'ValueError: inner ***REDACTED***' in text
    assert 'RuntimeError: outer ***REDACTED***' in text
    assert STORED_TOKEN not in text and SMTP_PASSWORD not in text


def test_redacted_traceback_survives_a_corrupt_config(cfg_path, monkeypatch):
    _clean_env(monkeypatch)
    cfg_path.write_text('not json')
    from pushframe.report import redacted_traceback
    exc = RuntimeError('password=' + SESSION_TOKEN)
    text = redacted_traceback(exc)
    assert 'RuntimeError' in text and SESSION_TOKEN not in text


def test_redacted_traceback_fails_closed(cfg_path, monkeypatch):
    from pushframe import report as report_mod

    def broken(text):
        raise ValueError('redaction is broken')

    monkeypatch.setattr(report_mod, 'redact_secrets', broken)
    text = report_mod.redacted_traceback(RuntimeError(STORED_TOKEN))
    assert text == '(traceback unavailable: redaction failed)'


@pytest.mark.parametrize('template', [
    'password={}',
    'PASSWD: {}',
    '"auth_token": "{}"',
    "'x-token-auth': '{}'",
    'Authorization: Bearer {}',
    'got Bearer {} back',
    'Cookie: SID=aaaa; HSID={}',
    'https://example.com/a?key={}&x=1',
    'api_key = {}',
    "client_secret=b'{}'",
    "password='two words {}'",
])
def test_redact_secrets_masks_named_values(cfg_path, monkeypatch, template):
    _clean_env(monkeypatch)
    from pushframe.report import redact_secrets
    out = redact_secrets(template.format(SESSION_TOKEN))
    assert SESSION_TOKEN not in out
    assert '***REDACTED***' in out


@pytest.mark.parametrize('value', [
    "{{'id': '1', 'other': '{}'}}",
    "'abc...{}'",
])
def test_redact_secrets_masks_truncated_or_container_pydantic_input(
        cfg_path, monkeypatch, value):
    """pydantic echoes the input, cut in the middle: a fragment of a secret
    can lose the key name that would have identified it."""
    _clean_env(monkeypatch)
    from pushframe.report import redact_secrets
    line = ('  Field required [type=missing, input_value='
            + value.format(SESSION_TOKEN) + ', input_type=dict]')
    out = redact_secrets(line)
    assert SESSION_TOKEN not in out
    assert 'input_type=dict' in out


def test_redact_secrets_leaves_ordinary_text_alone(cfg_path, monkeypatch):
    _clean_env(monkeypatch)
    from pushframe.report import redact_secrets
    text = ('Plan: 3 to upload, 0 to re-show\n'
            "KeyError: 'last_impression_at'\n"
            '  Input should be a valid string [type=string_type, '
            'input_value=None, input_type=NoneType]')
    assert redact_secrets(text) == text
