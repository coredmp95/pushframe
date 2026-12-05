"""Email run reports (TMR-04, 2026-10-02 request).

Three operator levels with a precise contract:
- DEBUG  every run, full run output + pushframe log tail (precise traces)
- INFO   every run, the summary (frames, photos, actions)
- ERROR  only when the run failed or carries a potential problem
         (non-zero exit, upload/download failures, scheduled mass-hide skip)

A report failure NEVER fails the run. Transport is plain SMTP (stdlib);
the SMTP socket is faked in-process, nothing touches a network.
"""
import json
import smtplib
import ssl
from pathlib import Path

import pytest

from pushframe.utils import settings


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


class _FakeSMTP:
    """Records one session; the factory returns it directly (no network)."""

    def __init__(self, calls, fail_login=False, fail_send=False,
                 fail_starttls=False):
        self._calls = calls
        self._fail_login = fail_login
        self._fail_send = fail_send
        self._fail_starttls = fail_starttls
        self.entered = False

    def __enter__(self):
        self.entered = True
        return self

    def __exit__(self, *a):
        return False

    def starttls(self, context=None):
        if self._fail_starttls:
            raise smtplib.SMTPNotSupportedError(
                'STARTTLS extension not supported by server.')
        self._calls.append(('starttls', context))

    def login(self, user, password):
        if self._fail_login:
            raise RuntimeError('535 bad credentials')
        self._calls.append(('login', user))

    def send_message(self, msg):
        if self._fail_send:
            raise RuntimeError('connection dropped')
        self._calls.append(('send', msg['From'], msg['To'],
                            msg['Subject'], msg.get_content()))


def _factory(calls, **kw):
    def make(host, port, timeout, context=None):
        calls.append(('connect', host, port))
        if context is not None:
            calls.append(('ssl_context', context))
        return _FakeSMTP(calls, **kw)
    return make


def _clean_env(monkeypatch):
    for var in ('PUSHFRAME_SMTP_HOST', 'PUSHFRAME_SMTP_PORT',
                'PUSHFRAME_SMTP_USER', 'PUSHFRAME_SMTP_PASSWORD',
                'PUSHFRAME_SMTP_FROM', 'PUSHFRAME_REPORT_TO'):
        monkeypatch.delenv(var, raising=False)


OK_OUT = ('Plan: 0 to upload, 0 to re-show, 757 unchanged, 0 to hide, '
          '8 already hidden\nNothing to do — the frame already mirrors '
          'the album (757 unchanged, 8 already hidden).')
FAIL_OUT = 'google-sync failed: reading frame assets failed: 401'
HIDE_OUT = ('Applied: 111 uploaded, 2 hidden, 0 re-shown')
TRIP_OUT = ('SKIPPED (--scheduled): this plan would hide too many photos '
            '(over the mass-hide safety threshold) — no photos were hidden.')


# --- level contract ----------------------------------------------------------

def test_should_send_contract():
    from pushframe.report import should_send
    assert should_send('DEBUG', 0, OK_OUT) is True     # every run, traces
    assert should_send('INFO', 0, OK_OUT) is True      # every run, summary
    assert should_send('ERROR', 0, OK_OUT) is False    # healthy run: silent
    assert should_send('ERROR', 1, FAIL_OUT) is True   # failure
    assert should_send('ERROR', 0, TRIP_OUT) is True   # potential problem


def test_listing_below_metadata_failure_is_emailed_with_its_cause():
    from pushframe.gsync import SafeSyncError
    from pushframe.report import build_subject, should_send
    out = "google-sync failed: " + str(SafeSyncError.listing_below_metadata(300, 757))
    assert should_send('ERROR', 1, out) is True
    subject = build_subject('Cadre', 'ERROR', 1, out)
    assert 'FAILED' in subject
    assert 'album metadata says 757 items' in subject


# --- one test per ERROR-level marker (markers mirror gsync.py's prints) ------

def test_error_marker_sync_failed_prefix():
    """'google-sync failed: …' — every named failure path in gsync prints
    this prefix; broad net in case a future path forgets to propagate the
    non-zero exit."""
    from pushframe.report import should_send
    assert should_send('ERROR', 1, 'google-sync failed: reading frame '
                                      'assets failed: 401') is True
    assert should_send('ERROR', 0, 'Login failed: bad credentials') is True


def test_error_marker_uploads_failed():
    """'{n} upload(s) FAILED — no manifest entry written; they will retry
    next run' — the MPO-era partial failure: the run exits 0 (retry next
    run) but photos are missing from the frame."""
    from pushframe.report import should_send
    out = '2 upload(s) FAILED — no manifest entry written; they will retry next run'
    assert should_send('ERROR', 0, out) is True


def test_error_marker_items_skipped():
    """'{n} item(s) SKIPPED — content pushframe cannot upload (…)' — per-item
    content skips (debug breaker-counts-per-item-errors): the run exits 0,
    the items never fed the lockout breaker, but they are NOT on the frame
    and a retry cannot fix them — the operator must hear about it."""
    from pushframe.report import should_send
    out = ('1 item(s) SKIPPED — content pushframe cannot upload (nothing was '
           'sent; NOT on the frame; re-checked and re-reported every run '
           'until removed from the album):')
    assert should_send('ERROR', 0, out) is True


def test_error_marker_all_report_pair_failed():
    """'  [FAILED] pair-name' — the --all per-pair report line."""
    from pushframe.report import should_send
    out = '--- --all report ---\n  [ok] a-first\n  [FAILED] b-second'
    assert should_send('ERROR', 0, out) is True


def test_error_marker_downloads_failed():
    """'{n} download(s) failed and were NOT synced (they will retry next
    run)' — SAFE-04's fail-closed download path."""
    from pushframe.report import should_send
    out = '1 download(s) failed and were NOT synced (they will retry next run)'
    assert should_send('ERROR', 0, out) is True


def test_error_marker_scheduled_mass_hide_skip():
    """'SKIPPED (--scheduled): this plan would hide too many photos …' —
    TMR-03's exit-0-by-design skip: the unit must not fail over a safety
    decision, but the operator must hear about it."""
    from pushframe.report import should_send
    assert should_send('ERROR', 0, TRIP_OUT) is True


def test_error_marker_anti_abuse_stop():
    """'google-sync stopped: …' — the anti-abuse trip body signature."""
    from pushframe.report import should_send
    out = ('google-sync stopped: Client error \'401 Unauthorized\'\n'
           '3 item(s) confirmed written and ARE on the frame; …')
    assert should_send('ERROR', 0, out) is True


def test_error_marker_over_threshold_plan_applied():
    """'⚠ {n} of {m} photos … over the 20% mass-hide safety threshold.' —
    printed when an over-threshold plan IS applied (interactive y or
    --yes): deliberate, but worth hearing about."""
    from pushframe.report import should_send
    out = ('⚠ 9 of 10 photos on "Living Room" (id: 00000000) would be '
           'hidden — over the 20% mass-hide safety threshold.')
    assert should_send('ERROR', 0, out) is True


def test_error_marker_rate_limit_abort_but_not_a_decline():
    """'Aborted: {error}' (with colon) is the RateLimitError abort — a
    problem. 'Aborted.' PLAIN (no colon) is the operator's deliberate 'n'
    at a confirmation prompt — NOT a problem: no email."""
    from pushframe.report import should_send
    assert should_send('ERROR', 0,
                       'Aborted: Client error \'429 Too Many Requests\'') is True
    assert should_send('ERROR', 0, 'Plan: 3 to upload\nAborted.') is False


def test_normalize_level():
    from pushframe.report import normalize_level
    assert normalize_level('debug') == 'DEBUG'
    assert normalize_level(' Error ') == 'ERROR'
    assert normalize_level('verbose') is None
    assert normalize_level(None) is None


def test_subjects_name_the_outcome():
    from pushframe.report import build_subject
    assert 'FAILED' in build_subject('nightly', 'INFO', 1, FAIL_OUT)
    assert 'ATTENTION' in build_subject('nightly', 'ERROR', 0, TRIP_OUT)
    assert '111 uploaded, 2 hidden' in build_subject('nightly', 'INFO', 0,
                                                     HIDE_OUT)
    assert 'nothing to do' in build_subject('nightly', 'INFO', 0, OK_OUT)
    assert build_subject('nightly', 'INFO', 0, HIDE_OUT).startswith(
        '[pushframe] nightly:')


def test_debug_body_carries_log_tail(cfg_path, tmp_path, monkeypatch):
    from pushframe.report import build_body, tail_log
    monkeypatch.chdir(tmp_path)
    assert tail_log() is None                      # no logs dir
    (tmp_path / 'logs').mkdir()
    (tmp_path / 'logs' / 'file_2026-10-02_01.log').write_text(
        'line1\nline2\nline3\n')
    assert 'line3' in tail_log()
    body = build_body('DEBUG', command='google-sync --pair p', rc=0,
                      started_ts=0.0, duration_s=63.0, output=OK_OUT,
                      log_tail=tail_log())
    assert 'log tail' in body and 'line3' in body
    assert '1:03' in body                          # duration formatting
    assert 'command' in body.lower()


# --- gating + delivery (never fails the run) ---------------------------------

def test_deliver_error_level_skips_healthy_run(cfg_path, monkeypatch):
    _clean_env(monkeypatch)
    from pushframe.report import deliver
    assert deliver('ERROR', command='x', rc=0, output=OK_OUT,
                   duration_s=1.0) is None         # gated, nothing sent


def test_deliver_unconfigured_names_the_remedy(cfg_path, monkeypatch):
    _clean_env(monkeypatch)
    from pushframe.report import deliver
    err = deliver('INFO', command='x', rc=0, output=OK_OUT, duration_s=1.0)
    assert err and 'not configured' in err and '--smtp-host' in err


def test_deliver_send_failure_returns_reason_never_raises(cfg_path, monkeypatch):
    _clean_env(monkeypatch)
    from pushframe.report import deliver
    from pushframe import config_store
    config_store.update(report={'to': 'me@example.com',
                                'smtp_host': 'smtp.example.com'})
    calls = []
    err = deliver('INFO', command='x', rc=0, output=OK_OUT, duration_s=1.0,
                  smtp_factory=_factory(calls, fail_send=True))
    assert err and 'email send failed' in err


def test_deliver_end_to_end_ok_run(cfg_path, monkeypatch):
    _clean_env(monkeypatch)
    from pushframe.report import deliver
    from pushframe import config_store
    config_store.update(report={'to': 'me@example.com',
                                'smtp_host': 'smtp.example.com',
                                'smtp_port': '587',
                                'smtp_user': 'me@example.com',
                                'smtp_password': 'pw'})
    calls = []
    err = deliver('INFO', command='google-sync --pair cadre-venus', rc=0,
                  output=HIDE_OUT, duration_s=109.0, tag='nightly',
                  started_ts=1_700_000_000.0, smtp_factory=_factory(calls))
    assert err is None
    assert ('connect', 'smtp.example.com', 587) == calls[0]
    send = [c for c in calls if c[0] == 'send'][0]
    assert send[1] == 'me@example.com' and send[2] == 'me@example.com'
    assert '[pushframe] nightly:' in send[3]
    assert '111 uploaded, 2 hidden' in send[3]
    body = send[4]
    assert 'google-sync --pair cadre-venus' in body
    assert 'Result:   OK (exit 0)' in body
    assert 'log tail' not in body                   # INFO: no traces


def test_deliver_env_overrides_config(cfg_path, monkeypatch):
    _clean_env(monkeypatch)
    from pushframe.report import deliver
    from pushframe import config_store
    config_store.update(report={'to': 'stored@example.com',
                                'smtp_host': 'stored.example.com'})
    monkeypatch.setenv('PUSHFRAME_REPORT_TO', 'env@example.com')
    monkeypatch.setenv('PUSHFRAME_SMTP_HOST', 'env.example.com')
    calls = []
    deliver('INFO', command='x', rc=0, output=OK_OUT, duration_s=0.0,
            smtp_factory=_factory(calls))
    assert ('connect', 'env.example.com', 587) == calls[0]
    assert calls[-1][2] == 'env@example.com'        # To header


# --- schedule add --report ----------------------------------------------------

def _patch_systemd(monkeypatch):
    from pushframe import schedule as sch
    monkeypatch.setattr(sch, 'systemd_user_session_ok', lambda: True)
    monkeypatch.setattr(sch, 'run_systemctl', lambda *a: ('', ''))


def _pair(name="cadre-venus", album="Cadre", frame="Cadre de Fabrice"):
    from pushframe import pairs as pairs_mod
    pairs_mod.pair_add(name, album=album, frame=frame)


def test_schedule_add_rejects_unknown_level(unit_dir, cfg_path, monkeypatch,
                                            capsys):
    from pushframe import schedule as sch
    _patch_systemd(monkeypatch)
    assert sch.schedule_add('n', pair='ghost', every='1d',
                            report='verbose') == 1
    assert 'DEBUG, INFO or ERROR' in capsys.readouterr().out


def test_schedule_add_report_renders_into_exec_start(unit_dir, cfg_path,
                                                     monkeypatch):
    from pushframe import schedule as sch
    _patch_systemd(monkeypatch)
    _pair()
    assert sch.schedule_add('nightly', pair='cadre-venus', every='1d',
                            report='ERROR') == 0
    svc = (unit_dir / 'pushframe-nightly.service').read_text()
    assert '--report ERROR' in svc
    assert '--report-tag "nightly"' in svc
    assert '--report-to' not in svc                 # no override given


def test_schedule_add_report_without_transport_warns_but_installs(
        unit_dir, cfg_path, monkeypatch, capsys):
    from pushframe import schedule as sch
    _patch_systemd(monkeypatch)
    _pair()
    rc = sch.schedule_add('nightly', pair='cadre-venus', every='1d',
                          report='INFO')
    out = capsys.readouterr().out
    assert rc == 0                                  # the job still installs
    assert 'no email transport is configured' in out
    assert 'schedule report --to' in out


def test_schedule_add_report_with_transport_no_warning(unit_dir, cfg_path,
                                                       monkeypatch, capsys):
    from pushframe import schedule as sch
    _patch_systemd(monkeypatch)
    _pair()
    from pushframe import config_store
    config_store.update(report={'to': 'me@example.com',
                                'smtp_host': 'smtp.example.com'})
    sch.schedule_add('nightly', pair='cadre-venus', every='1d', report='DEBUG')
    assert 'no email transport is configured' not in capsys.readouterr().out


def test_schedule_add_report_sync_dir_is_refused(unit_dir, cfg_path,
                                                 monkeypatch, capsys):
    from pushframe import schedule as sch
    _patch_systemd(monkeypatch)
    assert sch.schedule_add('n', sync_dir='/srv/photos', frame='Salon',
                            every='1d', report='INFO') == 1
    assert 'google-sync' in capsys.readouterr().out


# --- schedule add CLI dispatch: malformed tails are errors, never crashes -----

def test_schedule_add_dangling_flag_is_a_named_error_not_a_crash(
        cfg_path, capsys):
    """venus report on 5.1.21 (latent since the passthrough existed):
    `pushframe schedule add --pair` died with a raw IndexError traceback —
    the flag landed in the job-name slot and the `_opt` indexer ran off
    the end of the tail."""
    from pushframe.cli import main
    rc = main(['schedule', 'add', '--pair'])
    out = capsys.readouterr().out
    assert rc == 2
    assert 'IndexError' not in out
    assert 'job name is missing' in out
    assert '--pair' in out
    assert 'pushframe schedule --help' in out
    capsys.readouterr()                         # reset
    # the dangling-value flavor: a flag LAST, after a job name
    assert main(['schedule', 'add', 'nightly', '--pair']) == 2
    out = capsys.readouterr().out
    assert 'needs a value' in out


def test_schedule_add_missing_job_name_is_a_named_error(cfg_path, capsys):
    from pushframe.cli import main
    assert main(['schedule', 'add', '--pair', 'cadre-venus']) == 2
    out = capsys.readouterr().out
    assert 'job name is missing' in out


def test_schedule_add_unknown_and_duplicated_flags_are_named_errors(
        cfg_path, capsys):
    from pushframe.cli import main
    assert main(['schedule', 'add', 'nightly', '--pairx', 'x']) == 2
    out = capsys.readouterr().out
    assert 'unknown option "--pairx"' in out
    assert '--pair' in out                      # the known ones are listed
    capsys.readouterr()                         # reset
    assert main(['schedule', 'add', 'nightly', '--pair', 'a',
                 '--pair', 'b']) == 2
    out = capsys.readouterr().out
    assert 'given twice' in out


def test_schedule_add_still_parses_a_valid_tail(cfg_path, monkeypatch,
                                                capsys):
    """The strict parser must not break the happy path."""
    _patch_systemd(monkeypatch)
    _pair()
    from pushframe.cli import main
    assert main(['schedule', 'add', 'nightly', '--pair', 'cadre-venus',
                 '--every', '1d', '--report', 'ERROR']) == 0
    svc = (unit_dir_path() / 'pushframe-nightly.service').read_text()
    assert '--report ERROR' in svc and '--report-tag "nightly"' in svc


def test_schedule_remove_extra_word_is_a_named_error(cfg_path, capsys):
    """`schedule remove nightly extra` used to ignore `extra` silently."""
    from pushframe.cli import main
    assert main(['schedule', 'remove', 'nightly', 'extra']) == 2
    out = capsys.readouterr().out
    assert 'unexpected "extra"' in out
    assert 'usage: pushframe schedule remove <job>' in out


def test_schedule_list_extra_word_is_a_named_error(cfg_path, capsys):
    """`schedule list whatever` used to ignore the word silently."""
    from pushframe.cli import main
    assert main(['schedule', 'list', 'whatever']) == 2
    assert 'unexpected "whatever"' in capsys.readouterr().out


def test_verb_word_is_matched_at_position_one_only(cfg_path, capsys,
                                                   monkeypatch):
    """The argv router used to match the verb word ANYWHERE: a frame
    literally named `config` (`google-sync "config" --frame config`)
    truncated the command line at the name, leaving argparse a dangling
    --frame. The verb is matched at position one only now — the sync runs
    its real path (here: failing named on the missing Google vault, not
    on a mangled command line)."""
    monkeypatch.setenv('PUSHFRAME_VAULT_PATH',
                       str(cfg_path.parent / 'no-vault.json'))
    from pushframe.cli import main
    assert main(['google-sync', 'config', '--frame', 'config']) == 1
    out = capsys.readouterr().out
    assert 'no Google session vault' in out   # the sync's own preflight
    assert 'unrecognized arguments' not in out


def unit_dir_path():
    from pushframe import schedule as sch
    return sch.UNIT_DIR


# --- `schedule report` configurator ------------------------------------------

def test_report_configure_show_when_empty(cfg_path, monkeypatch, capsys):
    _clean_env(monkeypatch)
    from pushframe.report import configure
    assert configure([]) == 0
    out = capsys.readouterr().out
    assert 'NOT configured' in out
    assert '--to ADDR --smtp-host HOST' in out


def test_report_configure_set_and_store(cfg_path, monkeypatch, capsys):
    _clean_env(monkeypatch)
    from pushframe.report import configure
    assert configure(['--to', 'me@example.com',
                      '--smtp-host', 'smtp.example.com',
                      '--smtp-user', 'me@example.com'],
                     stdin_isatty=False) == 0
    data = json.loads(cfg_path.read_text())
    assert data['report']['to'] == 'me@example.com'
    assert data['report']['smtp_host'] == 'smtp.example.com'
    assert 'smtp_password' not in data['report']    # non-tty: no prompt, no store
    out = capsys.readouterr().out
    assert 'configured' in out
    assert 'report --test' in out                   # names the next step


def test_report_configure_disable_and_exclusive_flags(cfg_path, capsys):
    from pushframe.report import configure
    from pushframe import config_store
    config_store.update(report={'to': 'x@example.com',
                                'smtp_host': 'smtp.example.com'})
    assert configure(['--disable']) == 0
    assert not json.loads(cfg_path.read_text()).get('report')
    assert configure(['--disable']) == 0            # idempotent
    assert configure(['--show', '--test']) == 2     # exclusive
    assert 'exclusive' in capsys.readouterr().out


def test_report_configure_test_sends_trial(cfg_path, monkeypatch, capsys):
    _clean_env(monkeypatch)
    from pushframe.report import configure
    from pushframe import config_store
    config_store.update(report={'to': 'me@example.com',
                                'smtp_host': 'smtp.example.com'})
    calls = []
    assert configure(['--test'], smtp_factory=_factory(calls)) == 0
    out = capsys.readouterr().out
    assert 'test email sent to me@example.com' in out
    assert '[pushframe] test:' in calls[-1][3]


def test_report_configure_test_without_config_fails_named(cfg_path, monkeypatch,
                                                          capsys):
    _clean_env(monkeypatch)
    from pushframe.report import configure
    assert configure(['--test']) == 1
    assert 'cannot test' in capsys.readouterr().out


def test_report_configure_unknown_argument_prints_usage(cfg_path, capsys):
    from pushframe.report import configure
    assert configure(['--smtp-hoast', 'x']) == 2
    assert 'usage: pushframe schedule report' in capsys.readouterr().out


def test_report_configure_help_prints_the_map(cfg_path, capsys):
    """`schedule report --help` explains the whole configurator without
    touching anything (it used to be just the unknown-argument usage)."""
    from pushframe.report import configure
    assert configure(['--help']) == 0
    out = capsys.readouterr().out
    assert 'usage: pushframe schedule report' in out
    assert 'DEBUG' in out and 'INFO' in out and 'ERROR' in out
    assert '--test' in out and '--disable' in out
    # `help` (the word) takes the same path
    assert configure(['help']) == 0


def test_report_configure_flag_in_value_slot_is_named_error(cfg_path, capsys):
    """`--to --test` used to store the literal `--test` as the report
    recipient AND swallow the `--test` action — discovered only when the
    first email failed. Now a named usage error (exit 2), nothing stored."""
    from pushframe.report import configure
    assert configure(['--to', '--test']) == 2
    out = capsys.readouterr().out
    assert '--to needs a value' in out
    assert 'usage: pushframe schedule report' in out
    # nothing stored: the config file is never even created
    assert not cfg_path.exists() or \
        not json.loads(cfg_path.read_text()).get('report')


def test_report_configure_duplicated_flag_is_named_error(cfg_path, capsys):
    """`--to a --to b` used to let the second value win without a word.
    Now a named error (exit 2), nothing stored — and the same contract
    covers the boolean actions."""
    from pushframe.report import configure
    assert configure(['--to', 'a@example.com', '--to', 'b@example.com']) == 2
    out = capsys.readouterr().out
    assert 'given twice' in out
    # nothing stored: the config file is never even created
    assert not cfg_path.exists() or \
        not json.loads(cfg_path.read_text()).get('report')
    assert configure(['--test', '--test']) == 2
    assert 'given twice' in capsys.readouterr().out


def test_report_configure_bool_flag_then_word_is_named_error(cfg_path, capsys):
    """A boolean action takes no value — `--test now` is a stray word
    after the flag, named (exit 2), never a silently half-parsed line."""
    from pushframe.report import configure
    assert configure(['--test', 'now']) == 2
    assert 'unexpected "now"' in capsys.readouterr().out


def test_parse_flag_value_tail_nameless_and_bool_modes():
    """The engine's new modes, pinned directly: a nameless tail parses from
    index 0 and boolean flags land as True taking no value."""
    from pushframe.cli import _parse_flag_value_tail
    rc, name, opts = _parse_flag_value_tail(
        ['--to', 'x@example.com', '--test'],
        prefix='p', flags=('--to', '--test'), usage='u',
        next_cmd='c', next_note='n',
        name_label=None, bool_flags=('--test',))
    assert (rc, name) == (0, None)
    assert opts == {'--to': 'x@example.com', '--test': True}


# --- CLI plumbing ------------------------------------------------------------

def test_gsync_report_flag_sends_and_keeps_exit_code(cfg_path, monkeypatch,
                                                     capsys):
    """--report on a failing google-sync emails it and preserves the sync's
    exit code; --report-to overrides the recipient."""
    _clean_env(monkeypatch)
    from pushframe import config_store, report as report_mod
    config_store.update(report={'to': 'me@example.com',
                                'smtp_host': 'smtp.example.com'})
    sent = []

    def fake_send(cfg, subject, body, *, smtp_factory=None):
        sent.append((cfg['to'], subject, body))

    monkeypatch.setattr(report_mod, 'send', fake_send)

    def fake_run(album_target, frame_arg, **kw):
        print('google-sync failed: reading frame assets failed: 401')
        return 1

    monkeypatch.setattr('pushframe.gsync.run_google_sync', fake_run)
    from pushframe.cli import main
    rc = main(['google-sync', 'Cadre', '--frame', 'Fabrice',
               '--report', 'ERROR', '--report-to', 'boss@example.com'])
    assert rc == 1                                  # the SYNC's code, not mail
    assert len(sent) == 1
    assert sent[0][0] == 'boss@example.com'
    assert 'FAILED' in sent[0][1]
    assert 'command' in sent[0][2].lower()


def test_schedule_subcommand_flags_reach_the_verb(cfg_path, monkeypatch,
                                                  capsys):
    """The schedule passthrough strips its tail like config's does:
    `schedule report --to … --smtp-host …` must reach the configurator
    (its --flags used to die in argparse as unrecognized top-level args)."""
    _clean_env(monkeypatch)
    from pushframe.cli import main
    assert main(['schedule', 'report', '--to', 'me@example.com',
                 '--smtp-host', 'smtp.example.com']) == 0
    out = capsys.readouterr().out
    assert 'configured' in out
    assert main(['schedule', 'report']) == 0
    assert 'smtp.example.com' in capsys.readouterr().out


# --- config set/get/show speak the report keys -------------------------------

def test_config_set_report_key_stores_in_report_block(cfg_path, capsys):
    from pushframe.cli import run_config
    assert run_config(wizard_args=['set', 'report_to', 'me@example.com']) == 0
    data = json.loads(cfg_path.read_text())
    assert data['report']['to'] == 'me@example.com'   # aliased to the block
    out = capsys.readouterr().out
    assert 'report --test' in out                     # names the next step


def test_config_set_help_explains_every_key_group(cfg_path, capsys):
    """`config set --help` is the per-key reference the doc mirrors: every
    accepted key appears, grouped by purpose, with the redaction and
    precedence contracts named."""
    from pushframe.cli import run_config
    assert run_config(wizard_args=['set', '--help']) == 0
    out = capsys.readouterr().out
    assert 'usage: pushframe config set KEY VALUE' in out
    for key in ('default_frame', 'debug', 'report_to', 'smtp_host',
                'smtp_port', 'smtp_user', 'smtp_password', 'report_from',
                'AURA_COUNTRY', 'AURA_GEO_FAIL_OPEN',
                'AURA_WRITE_BUDGET_CAPACITY', 'AURA_WRITE_BUDGET_REFILL_PER_MIN',
                'AURA_WRITE_BUDGET_WAIT', 'AURA_WRITE_BUDGET_MAX_WAIT', 'ACCOUNT_LOCK_MAX_WAIT',
                'DEVICE_IDENTIFIER', 'USER_AGENT', 'LOCALE',
                'AURA_APP_IDENTIFIER', 'AURA_API_BASE_URL',
                'AURA_STATE_DIR', 'AWS_S3_BUCKET'):
        assert key in out, f'{key} missing from config set --help'
    assert '587' in out and '465' in out              # port semantics
    assert 'uuidgen' in out                           # the DEVICE_IDENTIFIER remedy
    assert '***' in out                               # password redaction contract
    assert 'docs/CLI.md' in out


def test_config_set_usage_and_unknown_key_point_to_the_help(cfg_path, capsys):
    from pushframe.cli import run_config
    assert run_config(wizard_args=['set']) == 1
    assert 'config set --help' in capsys.readouterr().out
    rc = run_config(wizard_args=['set', 'NOT_A_KEY', 'x'])
    assert rc == 1
    assert 'config set --help' in capsys.readouterr().out


def test_config_set_smtp_password_is_redacted_in_output(cfg_path, capsys):
    from pushframe.cli import run_config
    assert run_config(wizard_args=['set', 'smtp_password', 's3cret']) == 0  # noqa: S105
    out = capsys.readouterr().out
    assert 's3cret' not in out                        # noqa: S105
    assert "'***'" in out
    assert json.loads(cfg_path.read_text())['report']['smtp_password'] == 's3cret'  # noqa: S105


def test_config_get_report_key_and_unknown_lists_them(cfg_path, monkeypatch,
                                                      capsys):
    _clean_env(monkeypatch)
    from pushframe.cli import run_config
    run_config(wizard_args=['set', 'smtp_host', 'smtp.example.com'])
    assert run_config(wizard_args=['get', 'smtp_host']) == 0
    assert 'smtp.example.com' in capsys.readouterr().out
    # an unknown key's remedy lists the report keys too
    rc = run_config(wizard_args=['get', 'NOT_A_KEY'])
    assert rc == 1
    assert 'report_to' in capsys.readouterr().out


def test_config_get_report_key_env_override(cfg_path, monkeypatch, capsys):
    _clean_env(monkeypatch)
    monkeypatch.setenv('PUSHFRAME_REPORT_TO', 'env@example.com')
    from pushframe.cli import run_config
    run_config(wizard_args=['set', 'report_to', 'file@example.com'])
    assert run_config(wizard_args=['get', 'report_to']) == 0
    out = capsys.readouterr().out
    assert 'env@example.com' in out and '(source: env)' in out


def test_config_show_reports_the_transport_block(cfg_path, monkeypatch, capsys):
    """`config show` must surface the report transport — the operator's only
    discovery path for "how do I configure SMTP?" was reading docs."""
    _clean_env(monkeypatch)
    from pushframe.cli import run_config
    # configured: shows the values, redacts the password, names next steps
    run_config(wizard_args=['set', 'report_to', 'me@example.com'])
    run_config(wizard_args=['set', 'smtp_host', 'smtp.example.com'])
    run_config(wizard_args=['set', 'smtp_password', 's3cret'])  # noqa: S105
    assert run_config(wizard_args=['show']) == 0
    out = capsys.readouterr().out
    assert "report_to = 'me@example.com'  (file)" in out
    assert "smtp_host = 'smtp.example.com'  (file)" in out
    assert "smtp_password = '***'  (file)" in out
    assert 's3cret' not in out                        # noqa: S105
    assert 'schedule report --test' in out


def test_config_show_is_an_exhaustive_inventory(cfg_path, monkeypatch, capsys):
    """An inventory is only useful if it is exhaustive: every key pushframe
    reads is LISTED — with `(not set)` status when absent — otherwise there
    is no way to discover a setting exists (2026-10-02 report)."""
    _clean_env(monkeypatch)
    from pushframe.cli import run_config
    assert run_config(wizard_args=['show']) == 0
    out = capsys.readouterr().out
    # wizard keys: always listed, absent = (not set)
    assert 'email = (not set)' in out
    assert 'default_frame = (not set)' in out
    assert 'auth_token = (not set)' in out
    assert 'debug = False  (default)' in out
    # all six report keys listed even when nothing is configured
    assert 'email reports (google-sync --report):' in out
    for key in ('report_to', 'smtp_host', 'smtp_user',
                'smtp_password', 'report_from'):
        assert f'{key} = (not set)' in out
    assert 'smtp_port = (not set — 587 by default; 465 = SSL)' in out
    assert 'not configured' in out and 'schedule report --test' in out
    # pairs: the mapping store is named with its remedy
    assert 'pairs: none' in out and 'config pair add' in out


def test_config_show_lists_pairs_and_report_values(cfg_path, monkeypatch,
                                                   capsys):
    _clean_env(monkeypatch)
    from pushframe.cli import run_config
    from pushframe import pairs as pairs_mod
    pairs_mod.pair_add('cadre-venus', album='Cadre', frame='Cadre de Fabrice')
    run_config(wizard_args=['set', 'report_to', 'me@example.com'])
    run_config(wizard_args=['set', 'smtp_port', '465'])
    assert run_config(wizard_args=['show']) == 0
    out = capsys.readouterr().out
    assert 'pairs: 1 (cadre-venus)' in out and 'config pair list' in out
    assert "smtp_port = '465'  (file)" in out          # explicit value shown
    assert '587 by default' not in out                 # only when unset
    assert '(trial:' in out                            # configured next step


def test_config_show_env_overrides_report_block(cfg_path, monkeypatch, capsys):
    _clean_env(monkeypatch)
    monkeypatch.setenv('PUSHFRAME_SMTP_HOST', 'env.example.com')
    from pushframe.cli import run_config
    run_config(wizard_args=['set', 'report_to', 'me@example.com'])
    run_config(wizard_args=['set', 'smtp_host', 'file.example.com'])
    assert run_config(wizard_args=['show']) == 0
    out = capsys.readouterr().out
    assert "smtp_host = 'env.example.com'  (env)" in out
    assert "report_to = 'me@example.com'  (file)" in out


def test_schedule_bare_help_still_prints_the_full_map(capsys):
    """5.1.13 regression: the tail stripping swallowed bare `schedule
    --help` — it printed one usage line instead of the WHAT GETS SCHEDULED
    / EMAIL REPORTS / EXAMPLES epilog. Bare --help stays argparse's."""
    with pytest.raises(SystemExit) as exc:
        from pushframe.cli import main
        main(['schedule', '--help'])
    assert exc.value.code == 0
    out = capsys.readouterr().out
    assert 'WHAT GETS SCHEDULED' in out
    assert 'EMAIL REPORTS' in out
    assert 'EXAMPLES' in out
    assert 'schedule add nightly --pair family --every 1d --report INFO' in out
    # 5.1.21: WHERE the --pair name comes from is spelled out in the epilog
    # (the 2026-10-02 "how do I determine the name?" operator report).
    assert 'config pair add <name> --album A --frame F' in out
    assert 'pushframe config pair list' in out


def test_gsync_report_level_error_silent_on_success(cfg_path, monkeypatch,
                                                    capsys):
    _clean_env(monkeypatch)
    from pushframe import config_store
    config_store.update(report={'to': 'me@example.com',
                                'smtp_host': 'smtp.example.com'})
    calls = []

    def fake_run(album_target, frame_arg, **kw):
        print('Nothing to do — the frame already mirrors the album.')
        return 0

    monkeypatch.setattr('pushframe.gsync.run_google_sync', fake_run)
    from pushframe.cli import main
    rc = main(['google-sync', 'Cadre', '--frame', 'Fabrice',
               '--report', 'ERROR'])
    assert rc == 0
    assert [c for c in calls if c[0] == 'send'] == []   # gated


# --- S4 (2026-10-12 review): verified TLS, never cleartext -------------------

def _tls_cfg(port=587):
    return {'to': 'me@example.com', 'from': 'me@example.com',
            'smtp_host': 'smtp.example.com', 'smtp_port': port,
            'smtp_user': 'me@example.com', 'smtp_password': 'pw'}


def test_send_refuses_cleartext_when_starttls_fails():
    from pushframe.report import send
    calls = []
    with pytest.raises(smtplib.SMTPException) as exc:
        send(_tls_cfg(587), 'subj', 'body',
             smtp_factory=_factory(calls, fail_starttls=True))
    msg = str(exc.value)
    assert 'STARTTLS' in msg and 'cleartext' in msg
    assert not [c for c in calls if c[0] in ('login', 'send')]


def test_deliver_starttls_failure_is_a_reason_never_a_crash(cfg_path, monkeypatch):
    _clean_env(monkeypatch)
    from pushframe.report import deliver
    from pushframe import config_store
    config_store.update(report={'to': 'me@example.com',
                                'smtp_host': 'smtp.example.com',
                                'smtp_port': '587',
                                'smtp_user': 'me@example.com',
                                'smtp_password': 'pw'})
    calls = []
    err = deliver('INFO', command='x', rc=0, output=OK_OUT, duration_s=1.0,
                  smtp_factory=_factory(calls, fail_starttls=True))
    assert isinstance(err, str) and err.startswith('email send failed:')
    assert 'STARTTLS' in err


def test_send_starttls_uses_a_verified_default_context():
    from pushframe.report import send
    calls = []
    send(_tls_cfg(587), 'subj', 'body', smtp_factory=_factory(calls))
    ctx = [c for c in calls if c[0] == 'starttls'][0][1]
    assert isinstance(ctx, ssl.SSLContext)
    assert ctx.verify_mode == ssl.CERT_REQUIRED
    assert ctx.check_hostname is True


def test_send_port_465_passes_a_verified_context_to_smtp_ssl():
    from pushframe.report import send
    calls = []
    send(_tls_cfg(465), 'subj', 'body', smtp_factory=_factory(calls))
    ctx = [c for c in calls if c[0] == 'ssl_context'][0][1]
    assert isinstance(ctx, ssl.SSLContext)
    assert ctx.verify_mode == ssl.CERT_REQUIRED and ctx.check_hostname is True
    assert not [c for c in calls if c[0] == 'starttls']
    assert [c for c in calls if c[0] == 'login']
    assert [c for c in calls if c[0] == 'send']


# --- Google wire-format watch (quick-261014-tlx) -----------------------------

WIRE_WARN = ('WARNING: Google response format changed: inner a → b — the '
             'listing still passed every safety gate; check for a pushframe '
             'update: https://example.invalid')


def test_error_marker_google_format_change():
    """'WARNING: Google response format changed: …' — printed by
    pushframe.google.wire.WireWatch.on_listing_ok even when the run succeeds."""
    from pushframe.google import wire
    from pushframe.report import should_send
    assert should_send('ERROR', 0, WIRE_WARN + '\n' + HIDE_OUT) is True
    assert wire.FORMAT_CHANGE_MARKER in WIRE_WARN


def test_subject_format_change_is_attention_at_every_level():
    from pushframe.report import build_subject
    for level in ('DEBUG', 'INFO', 'ERROR'):
        subject = build_subject('nightly', level, 0, WIRE_WARN + '\n' + HIDE_OUT)
        assert 'ATTENTION — Google response format changed' in subject, level
    assert build_subject('nightly', 'INFO', 0, HIDE_OUT) == \
        '[pushframe] nightly: OK — 111 uploaded, 2 hidden, 0 re-shown'
    assert build_subject('nightly', 'INFO', 1, FAIL_OUT + '\n' + WIRE_WARN) == \
        '[pushframe] nightly: FAILED — reading frame assets failed: 401'


ESCALATION_OUT = ('ATTENTION: probable Google protocol change — pushframe '
                  'likely needs an update: "listing:truncated" failed 2 runs '
                  'in a row for this sync target')


def test_error_marker_google_protocol_change():
    """'ATTENTION: probable Google protocol change — …' — printed by
    pushframe.google.wire.WireWatch.on_failure on the second consecutive
    failure of one class."""
    from pushframe.google import wire
    from pushframe.report import should_send
    assert should_send('ERROR', 0, ESCALATION_OUT) is True
    assert 'probable Google protocol change' in wire.ESCALATION_MARKER


def test_subject_escalation_wins_at_every_level():
    from pushframe.report import build_subject
    failed = ('google-sync failed: album listing is NOT exhausted cleanly …\n'
              'Diagnostics (Google wire shape only — no ids, links or titles):\n'
              + ESCALATION_OUT)
    for extra in ('', '\n' + WIRE_WARN):
        for level in ('DEBUG', 'INFO', 'ERROR'):
            assert build_subject('nightly', level, 1, failed + extra) == (
                '[pushframe] nightly: FAILED — probable Google protocol '
                'change — pushframe likely needs an update'), level
            assert build_subject('nightly', level, 0, failed + extra) == (
                '[pushframe] nightly: ATTENTION — probable Google protocol '
                'change — pushframe likely needs an update'), level


def test_gsync_report_escalation_email_end_to_end(cfg_path, monkeypatch, capsys):
    _clean_env(monkeypatch)
    from pushframe import config_store, report as report_mod
    config_store.update(report={'to': 'me@example.com',
                                'smtp_host': 'smtp.example.com'})
    sent = []

    def fake_send(cfg, subject, body, *, smtp_factory=None):
        sent.append((cfg['to'], subject, body))

    monkeypatch.setattr(report_mod, 'send', fake_send)

    def fake_run(album_target, frame_arg, **kw):
        print('google-sync failed: album listing is NOT exhausted cleanly …')
        print(ESCALATION_OUT)
        return 1

    monkeypatch.setattr('pushframe.gsync.run_google_sync', fake_run)
    from pushframe.cli import main
    rc = main(['google-sync', 'Cadre', '--frame', 'Fabrice',
               '--report', 'ERROR'])
    assert rc == 1
    assert len(sent) == 1
    assert 'probable Google protocol change' in sent[0][1]


# --- every part of a report email is masked (quick-261205-9oc) ----------------

_COOKIE_SESSION = 'SESSIONCOOKIESECRET0123'
_COOKIE_REMEMBER = 'REMEMBERCOOKIESECRET456'
_LOG_SECRETS = (
    _COOKIE_SESSION,
    _COOKIE_REMEMBER,
    'AUTHTOKENSECRET789',
    'PUSHTOKENSECRET012',
    'AMZCREDENTIALSECRET345',
    'AMZSIGNATURESECRET678',
    'AMZSECURITYTOKENSECRET901',
    'SESSIONTOKENSECRET234',
)
_SIGNED_URL = ('https://bucket.s3.amazonaws.com/photo.jpg'
               '?X-Amz-Algorithm=AWS4-HMAC-SHA256'
               '&X-Amz-Credential=AMZCREDENTIALSECRET345'
               '&X-Amz-Signature=AMZSIGNATURESECRET678'
               '&X-Amz-Security-Token=AMZSECURITYTOKENSECRET901')


def _configure_transport():
    from pushframe import config_store
    config_store.update(report={'to': 'me@example.com',
                                'smtp_host': 'smtp.example.com'})


def _sent(calls):
    """(subject, body) of the one email the fake SMTP recorded."""
    send = [c for c in calls if c[0] == 'send']
    assert len(send) == 1
    return send[0][3], send[0][4]


def test_debug_email_masks_secrets_from_real_log_lines(cfg_path, tmp_path,
                                                       monkeypatch):
    """The DEBUG tail is built from lines the real Client writes through the
    same loguru file sink (default format) as Aura._init_logger()."""
    import httpx
    from loguru import logger

    from pushframe.client import Client
    from pushframe.report import deliver

    _clean_env(monkeypatch)
    _configure_transport()
    monkeypatch.chdir(tmp_path)

    def handler(request):
        if request.url.path.endswith('/login'):
            return httpx.Response(
                200,
                headers=[
                    ('set-cookie',
                     f'_pushd_session={_COOKIE_SESSION}; Path=/; HttpOnly'),
                    ('set-cookie',
                     f'remember_user_token={_COOKIE_REMEMBER}; Path=/'),
                ],
                json={'auth_token': 'AUTHTOKENSECRET789',
                      'push_token': 'PUSHTOKENSECRET012',
                      'signed_url': _SIGNED_URL})
        return httpx.Response(
            401, json={'message': 'session rejected',
                       'session_token': 'SESSIONTOKENSECRET234'})

    log_file = tmp_path / 'logs' / 'file_2026-12-05_test.log'
    sink = logger.add(str(log_file))
    try:
        client = Client(transport=httpx.MockTransport(handler),
                        base_url='https://api.example.test/v5')
        client.post('/login', data={'email': 'me@example.com'})
        with pytest.raises(httpx.HTTPStatusError):
            client.get('/frames')
    finally:
        logger.remove(sink)

    # precondition: this is the real line shape, and the raw file holds it
    assert _COOKIE_SESSION in log_file.read_text()

    calls = []
    assert deliver('DEBUG', command='google-sync --pair p', rc=0,
                   output=OK_OUT, duration_s=1.0,
                   smtp_factory=_factory(calls)) is None
    subject, body = _sent(calls)
    for secret in _LOG_SECRETS:
        assert secret not in subject, secret
        assert secret not in body, secret
    assert '***REDACTED***' in body
    assert 'log tail' in body
    assert 'Plan: 0 to upload' in body


def test_report_email_masks_share_key_in_command_and_output(cfg_path,
                                                            monkeypatch):
    from pushframe.report import deliver

    _clean_env(monkeypatch)
    _configure_transport()
    link = ('https://photos.google.com/share/AF1Qip'
            + 'a1B2c3D4e5F6g7H8i9J0k1L2m3N4' + '?key=SHAREKEYSECRET')
    command = f"google-sync '{link}' --frame 'Salon'"
    output = (f'=== pair [family]: album "{link}" → frame "Salon" ===\n'
              + HIDE_OUT)

    calls = []
    assert deliver('INFO', command=command, rc=0, output=output,
                   duration_s=1.0, smtp_factory=_factory(calls)) is None
    subject, body = _sent(calls)
    assert 'SHAREKEYSECRET' not in subject
    assert 'SHAREKEYSECRET' not in body
    assert '111 uploaded, 2 hidden' in subject
    assert HIDE_OUT in body
    assert "--frame 'Salon'" in body


def test_report_redaction_failure_withholds_each_part(cfg_path, tmp_path,
                                                      monkeypatch):
    from pushframe import report as report_mod

    _clean_env(monkeypatch)
    _configure_transport()
    monkeypatch.chdir(tmp_path)
    (tmp_path / 'logs').mkdir()
    (tmp_path / 'logs' / 'file_2026-12-05_test.log').write_text(
        'Response Cookies: LOGSECRETVALUE\n')

    def boom(text):
        raise RuntimeError('redaction exploded')

    monkeypatch.setattr(report_mod, 'redact_secrets', boom)
    calls = []
    assert report_mod.deliver(
        'DEBUG', command='google-sync COMMANDSECRETVALUE', rc=0,
        output='Applied: OUTPUTSECRETVALUE', duration_s=1.0,
        smtp_factory=_factory(calls)) is None          # still sent
    subject, body = _sent(calls)
    assert '(log tail withheld: redaction failed)' in body
    assert '(run output withheld: redaction failed)' in body
    assert '(command withheld: redaction failed)' in body
    assert 'withheld: redaction failed' in subject
    for raw in ('LOGSECRETVALUE', 'COMMANDSECRETVALUE', 'OUTPUTSECRETVALUE',
                'Response Cookies', 'Applied:'):
        assert raw not in subject, raw
        assert raw not in body, raw
    assert 'Result:   OK (exit 0)' in body


def test_redact_secrets_masks_presigned_url_signatures():
    from pushframe.report import redact_secrets

    out = redact_secrets(_SIGNED_URL)
    assert 'AMZCREDENTIALSECRET345' not in out
    assert 'AMZSIGNATURESECRET678' not in out
    assert 'AMZSECURITYTOKENSECRET901' not in out
    assert 'X-Amz-Algorithm=AWS4-HMAC-SHA256' in out

    sigv2 = redact_secrets('https://s3.example.test/k?AWSAccessKeyId=AKID'
                           '&Signature=SIGV2SECRETVALUE&Expires=17')
    assert 'SIGV2SECRETVALUE' not in sigv2
    assert '&Expires=17' in sigv2

    prose = 'AWS credentials expired mid-run'
    assert redact_secrets(prose) == prose


def test_redact_secrets_masks_a_token_cut_by_the_401_body_truncation():
    """The client cuts a 401 server body at 300 characters, which can leave a
    token value as an unterminated quoted string."""
    import httpx

    from pushframe.client import Client
    from pushframe.report import redact_secrets

    cut = Client._safe_body_text(httpx.Response(
        401, json={'message': 'm' * 200,
                   'session_token': 'CUTTOKENSECRET' + 'z' * 100}))
    assert 'CUTTOKENSECRET' in cut and cut.endswith('...')   # precondition
    out = redact_secrets(f'google-sync failed: server body: {cut}\nPlan: next')
    assert 'CUTTOKENSECRET' not in out
    assert 'mmmm' in out and out.endswith('\nPlan: next')

    assert 'CUTTOKENSECRET' not in redact_secrets(
        "{'push_token': 'CUTTOKENSECRET...")
    # a closed value still leaves the rest of its line readable
    assert redact_secrets('{"push_token": "abcdef", "status": "ok"}') == \
        '{"push_token": ***REDACTED***, "status": "ok"}'
