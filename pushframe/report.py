"""Email run reports for scheduled jobs (TMR-04, 2026-10-02 request).

Three operator levels, chosen per job with `schedule add --report LEVEL`:

- DEBUG  email on EVERY run with the full run output plus the pushframe log
         tail (last 100 lines of logs/file_*.log, secrets masked) — for
         "something is not quite right, I need precise traces".
- INFO   email on EVERY run, the run summary (plan, applied, prune, the
         per-pair sections of a --all run).
- ERROR  email ONLY when the run failed or carries a potential problem:
         non-zero exit, upload/download failures, a scheduled mass-hide
         skip, an aborted run, a Google "response format changed" warning
         or a "probable Google protocol change" escalation (both printed by
         pushframe.google.wire).

Transport: stdlib smtplib. STARTTLS is REQUIRED on non-465 ports (a relay
without it is refused, never used in cleartext) and SMTP_SSL is used on
port 465; both verify the server certificate and hostname.
Configured once with
`pushframe schedule report --to ADDR --smtp-host HOST` — stored in the
0600 config file's `report` key; PUSHFRAME_SMTP_* / PUSHFRAME_REPORT_TO
environment variables override at use time.

A report failure NEVER fails the run: deliver() returns an error string
the caller prints as a warning on stderr.

redact_secrets() and redacted_traceback() are the ONE formatter for crash
text that leaves the process, whether to the job log or to an email: no
local variables, secrets masked, and fail-closed (a placeholder, never the
raw text, when formatting or redaction itself fails).

redact_secrets() is also the one formatter for every part of a report email
(subject, command line, run output, log tail), at every level. deliver()
fails closed per part: a part whose masking raises is replaced by
`(<part> withheld: redaction failed)` and is never sent raw. The log files
on disk are not rewritten.
"""
from __future__ import annotations

import os
import re
import smtplib
import socket
import ssl
import time
import traceback
from email.message import EmailMessage
from pathlib import Path
from urllib.parse import quote, quote_plus

from pushframe.google.redaction import redact_tokens

LEVELS = ('DEBUG', 'INFO', 'ERROR')

# Strings OUR OWN run output uses to flag a problem on a zero exit — one
# entry per real message, named after the gsync.py line that prints it
# (tests/test_report.py pins one test per marker; keep both in sync with
# gsync.py):
_PROBLEM_MARKERS = (
    # 'google-sync failed: …' / 'Login failed: …' /
    # 'google-sync failed: apply aborted: …' (all exit 1 — broad net in
    # case a future path forgets to propagate the failure)
    'failed:',
    # '{n} upload(s) FAILED — no manifest entry written; they will retry next run'
    'upload(s) FAILED',
    # '{n} item(s) SKIPPED — content pushframe cannot upload (…)' — per-item
    # content skips (unsupported/undecodable bytes): exit 0, but those
    # photos are NOT on the frame and a retry will not fix them
    'item(s) SKIPPED',
    # '--- --all report ---' then '  [FAILED] pair-name' (--all exits 1;
    # the marker keeps the email working even if that contract drifts)
    '[FAILED]',
    # '{n} download(s) failed and were NOT synced (they will retry next run)'
    'download(s) failed',
    # TMR-03: 'SKIPPED (--scheduled): this plan would hide too many photos
    # (over the mass-hide safety threshold) — no photos were hidden.' —
    # exit 0 BY DESIGN (the unit must not fail over a safety decision),
    # but the operator must hear about it
    'SKIPPED (--scheduled)',
    # 'google-sync stopped: {e}' — the anti-abuse trip (gsync exits 1;
    # marker is the safety net)
    'google-sync stopped:',
    # '⚠ {n} of {m} photos on "{frame}" … would be hidden — over the
    # {t}% mass-hide safety threshold.' — printed when an over-threshold
    # plan IS applied (interactive y, or --yes): a deliberate but
    # potentially destructive action worth an ERROR email
    '⚠',
    # 'Aborted: {error}' — the RateLimitError abort. 'Aborted.' PLAIN
    # (period, no colon) is a deliberate operator decline at a
    # confirmation: NOT a problem — and it does not contain this marker.
    'Aborted:',
    # 'WARNING: Google response format changed: …' — printed by
    # pushframe.google.wire.WireWatch.on_listing_ok when the privacy-safe
    # wire fingerprint differs from the last good run. The run may well have
    # succeeded (exit 0): the operator must still hear about a silent Google
    # protocol change.
    'WARNING: Google response format changed',
    # 'ATTENTION: probable Google protocol change — pushframe likely needs an
    # update: "<class>" failed N runs in a row …' — printed by
    # pushframe.google.wire.WireWatch.on_failure on the second and later
    # consecutive failure of the same Google listing class. build_subject
    # turns it into the FAILED / ATTENTION subject at every level.
    'probable Google protocol change',
)

_USAGE = (
    'usage: pushframe schedule report [--show]\n'
    '       pushframe schedule report --to ADDR --smtp-host HOST '
    '[--smtp-port N] [--smtp-user U] [--smtp-password P] [--from ADDR]\n'
    '       pushframe schedule report --test [--level INFO]\n'
    '       pushframe schedule report --disable\n'
    '\n'
    'Configure WHERE scheduled runs email their report (the transport —\n'
    'a one-time setup). WHICH runs email, and how much detail, is chosen\n'
    'per job at install time with `schedule add ... --report LEVEL`:\n'
    '  DEBUG  every run: full output + the run\'s log tail (precise traces\n'
    '         when something is not quite right)\n'
    '  INFO   every run: the summary (frames synced, photos, actions)\n'
    '  ERROR  only when a run failed or carries a potential problem —\n'
    '         silence means healthy\n'
    '\n'
    'The SMTP password can be given with --smtp-password (shell history!)\n'
    'or typed hidden at the prompt, or left to PUSHFRAME_SMTP_PASSWORD.\n'
)


def normalize_level(raw: str | None) -> str | None:
    """DEBUG/INFO/ERROR (case-insensitive) or None when unknown."""
    if raw is None:
        return None
    up = raw.strip().upper()
    return up if up in LEVELS else None


def load_config() -> dict:
    """The effective report config: env overrides the stored `report` key."""
    from pushframe import config_store
    stored = config_store.load().get('report', {}) or {}

    def _int(raw, default):
        try:
            return int(raw)
        except (TypeError, ValueError):
            return default

    user = os.getenv('PUSHFRAME_SMTP_USER') or stored.get('smtp_user') or ''
    return {
        'to': os.getenv('PUSHFRAME_REPORT_TO') or stored.get('to'),
        'smtp_host': os.getenv('PUSHFRAME_SMTP_HOST') or stored.get('smtp_host'),
        'smtp_port': _int(os.getenv('PUSHFRAME_SMTP_PORT')
                          or stored.get('smtp_port'), 587),
        'smtp_user': user,
        'smtp_password': (os.getenv('PUSHFRAME_SMTP_PASSWORD')
                          or stored.get('smtp_password')),
        'from': os.getenv('PUSHFRAME_SMTP_FROM') or stored.get('from') or user,
    }


def should_send(level: str, rc: int, output: str) -> bool:
    """DEBUG/INFO always; ERROR only on a failure or a problem marker."""
    if level == 'ERROR':
        return rc != 0 or any(m in output for m in _PROBLEM_MARKERS)
    return True


def _first_line(output: str, prefixes: tuple[str, ...]) -> str:
    for line in output.splitlines():
        for prefix in prefixes:
            if line.startswith(prefix):
                return line[len(prefix):].strip() if ':' in prefix \
                    else line.strip()
    return ''


def build_subject(tag: str | None, level: str, rc: int, output: str) -> str:
    prefix = f'[pushframe] {tag}: ' if tag else '[pushframe] '
    if 'probable Google protocol change' in output:
        # Repeated same-class Google failures: escalation outranks everything.
        status = 'FAILED' if rc != 0 else 'ATTENTION'
        return (f'{prefix}{status} — probable Google protocol change — '
                f'pushframe likely needs an update')
    if rc == 0 and 'WARNING: Google response format changed' in output:
        return (f'{prefix}ATTENTION — Google response format changed '
                f'(check for a pushframe update)')
    if rc != 0 or level == 'ERROR':
        status = 'FAILED' if rc != 0 else 'ATTENTION'
        detail = (_first_line(output, ('google-sync failed:', 'failed:',
                                       'SKIPPED (--scheduled):'))
                  or f'exit {rc}')
        return f'{prefix}{status} — {detail}'
    applied = _first_line(output, ('Applied:',))
    if applied:
        return f'{prefix}OK — {applied}'
    if 'Nothing to do' in output:
        return f'{prefix}OK — nothing to do'
    return f'{prefix}OK — run finished (exit 0)'


def _fmt_duration(seconds: float) -> str:
    m, s = divmod(int(seconds), 60)
    return f'{m}:{s:02d}' if m else f'{s}s'


def build_body(level: str, *, command: str, rc: int, started_ts: float,
               duration_s: float, output: str,
               log_tail: str | None = None) -> str:
    from pushframe import __version__
    lines = [
        f'pushframe {level} report',
        f'Command:  {command}',
        f'Started:  {time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(started_ts))} UTC',
        f'Duration: {_fmt_duration(duration_s)}',
        f'Result:   {"FAILED" if rc else "OK"} (exit {rc})',
        '',
        '--- run output ---',
        output.rstrip(),
    ]
    if log_tail:
        lines += ['', '--- log tail (last 100 lines) ---', log_tail.rstrip()]
    lines += [
        '', '--',
        f'Sent by pushframe {__version__} on {socket.gethostname()} '
        f'(report level {level}; docs: '
        'https://github.com/coredmp95/pushframe/blob/master/docs/ERRORS.md)',
    ]
    return '\n'.join(lines) + '\n'


def tail_log(*, lines: int = 100, since: float | None = None) -> str | None:
    """The run's own file sink (logs/file_*.log), last `lines` lines.

    The newest file whose mtime is not older than `since` (minus a small
    skew) wins; None when the directory or a matching file is absent.
    """
    log_dir = Path('logs')
    if not log_dir.is_dir():
        return None
    try:
        candidates = sorted(log_dir.glob('file_*.log'),
                            key=lambda p: p.stat().st_mtime, reverse=True)
    except OSError:
        return None
    for path in candidates:
        try:
            if since is not None and path.stat().st_mtime < since - 5:
                continue
            text = path.read_text(errors='replace')
        except OSError:
            continue
        return '\n'.join(text.splitlines()[-lines:])
    return None


def send(cfg: dict, subject: str, body: str, *, smtp_factory=None) -> None:
    """One email. Raises on failure (deliver() catches — never the run).

    Never cleartext: a STARTTLS failure on a non-465 port raises before any
    login or message (S4) and both transports verify certificate + hostname.
    """
    port = int(cfg['smtp_port'])
    ctx = ssl.create_default_context()
    factory = smtp_factory or (smtplib.SMTP_SSL if port == 465 else smtplib.SMTP)
    kwargs = {'timeout': 30}
    if port == 465:
        kwargs['context'] = ctx
    with factory(cfg['smtp_host'], cfg['smtp_port'], **kwargs) as smtp:
        if port != 465:
            try:
                smtp.starttls(context=ctx)
            except smtplib.SMTPException as e:
                raise smtplib.SMTPException(
                    f"STARTTLS failed with {cfg['smtp_host']}:{port} ({e}) — "
                    f"the report and the SMTP login are NOT sent over "
                    f"cleartext; use a relay that offers STARTTLS, or port "
                    f"465 for implicit SSL"
                ) from e
        if cfg.get('smtp_user') and cfg.get('smtp_password'):
            smtp.login(cfg['smtp_user'], cfg['smtp_password'])
        msg = EmailMessage()
        msg['From'] = cfg.get('from') or cfg['smtp_user']
        msg['To'] = cfg['to']
        msg['Subject'] = subject
        msg.set_content(body)
        smtp.send_message(msg)


def deliver(level, *, command: str, rc: int, output: str, duration_s: float,
            started_ts: float | None = None, tag: str | None = None,
            to: str | None = None, smtp_factory=None) -> str | None:
    """Gate → build → send. None on success or a gated skip, else the
    reason the email did not go out (the caller prints it as a warning)."""
    lvl = normalize_level(level)
    if lvl is None:
        return f'invalid report level {level!r} (use DEBUG, INFO or ERROR)'
    if not should_send(lvl, rc, output):
        return None
    cfg = load_config()
    recipient = to or cfg.get('to')
    missing = []
    if not recipient:
        missing.append('recipient (`schedule report --to` or --report-to)')
    if not cfg.get('smtp_host'):
        missing.append('SMTP host (`schedule report --smtp-host`)')
    if missing:
        return 'not configured: ' + ', '.join(missing)
    cfg['to'] = recipient
    if not cfg.get('from'):
        cfg['from'] = f'pushframe@{socket.gethostname()}'
    # The gate and the subject read the RAW output (the problem markers must
    # keep matching); only what leaves the process is masked.
    subject = _redacted_or_withheld(build_subject(tag, lvl, rc, output),
                                    'subject')
    if subject == '(subject withheld: redaction failed)':
        subject = f'[pushframe] {subject}'
    body = build_body(
        lvl, command=_redacted_or_withheld(command, 'command'), rc=rc,
        started_ts=started_ts if started_ts is not None else time.time(),
        duration_s=duration_s,
        output=_redacted_or_withheld(output, 'run output'),
        log_tail=(_redacted_or_withheld(tail_log(), 'log tail')
                  if lvl == 'DEBUG' else None))
    try:
        send(cfg, subject, body, smtp_factory=smtp_factory)
    except Exception as e:
        return f'email send failed: {e}'
    return None


# --- crash text: redaction before it leaves the process ----------------------

_MASK = '***REDACTED***'
_MIN_SECRET_LEN = 4
_SECRET_ENV_VARS = ('PUSHFRAME_PASSWORD', 'AURA_PASSWORD',
                    'PUSHFRAME_SMTP_PASSWORD')

# pydantic echoes the offending input, cut in the middle when long: a
# fragment of a secret can lose the key name that would have identified it.
_PYDANTIC_INPUT_RE = re.compile(r'(input_value=)(.*)(, input_type=)')

_BEARER_RE = re.compile(r"""(\bBearer[ \t]+)[^\s,;'"]+""", re.IGNORECASE)

# Presigned-URL query values (SigV4 and SigV2). `=` only: prose such as
# "credentials expired" stays readable.
_PRESIGNED_RE = re.compile(
    r"(?P<name>(?<![\w-])(?:x-amz-signature|x-amz-credential|signature)=)"
    r"""[^&\s"'<>]+""",
    re.IGNORECASE)

# `name=value`, `"name": "value"`, `name : value`. The lookbehind at the end
# of the name keeps exception class names (CookieVaultError: …) readable.
# _NAME_SEP closes the (?P<name>…) group both patterns open.
_NAME_SEP = (r"(?-i:(?<!Error)(?<!Exception)(?<!Warning))"
             r"""["']?[ \t]*[=:][ \t]*)""")
_QUOTED = (r"""[bru]{0,2}"(?:\\.|[^"\\\n])*\""""
           r"""|[bru]{0,2}'(?:\\.|[^'\\\n])*'""")

# Cookie / Authorization values carry spaces and several pairs: unquoted, the
# whole rest of the line goes.
_HEADER_SECRET_RE = re.compile(
    r"(?P<name>(?<![\w-])[\w-]*?(?:authorization|cookie)[\w-]*" + _NAME_SEP
    + r"(?:" + _QUOTED + r"|[^\n]+)",
    re.IGNORECASE)

# Every other secret-looking name. A container value takes the rest of the
# line with it, and so does a quoted value with no closing quote (server
# bodies are truncated, which can cut a token in the middle).
_NAMED_SECRET_RE = re.compile(
    r"(?P<name>(?<![\w-])"
    r"(?:[\w-]*?(?:password|passwd|token|secret)[\w-]*|[\w-]*key(?![\w-]))"
    + _NAME_SEP
    + r"(?:" + _QUOTED + r"""|[bru]{0,2}["'][^\n]*"""
    + r"""|[\[{(][^\n]*|[^\s,;&)}\]'"]+)""",
    re.IGNORECASE)


def _known_secret_values() -> list[str]:
    """Every secret value this process can currently name, longest first, in
    its plain, repr-escaped and URL-encoded spellings. A source that cannot
    be read (corrupt config included) is skipped."""
    from pushframe import config_store
    raw = [os.getenv(name) for name in _SECRET_ENV_VARS]
    for read in (lambda: config_store.load().get('auth_token'),
                 lambda: config_store.load()['report'].get('smtp_password')):
        try:
            raw.append(read())
        except Exception:
            continue
    values = set()
    for secret in raw:
        if isinstance(secret, str) and len(secret) >= _MIN_SECRET_LEN:
            values.update((secret, repr(secret)[1:-1],
                           quote(secret, safe=''), quote_plus(secret)))
    return sorted(values, key=len, reverse=True)


def _mask_pydantic_input(match: re.Match) -> str:
    value = match.group(2)
    if value.startswith(('{', '[', '(')) or '...' in value:
        value = _MASK
    return match.group(1) + value + match.group(3)


def redact_secrets(text: str) -> str:
    """Mask, in order: known secret values, truncated or container pydantic
    inputs, secret-named key/value pairs (and Bearer words), presigned-URL
    signatures, then Google capability tokens and cursors."""
    for secret in _known_secret_values():
        text = text.replace(secret, _MASK)
    text = _PYDANTIC_INPUT_RE.sub(_mask_pydantic_input, text)
    text = _BEARER_RE.sub(lambda m: m.group(1) + _MASK, text)
    for pattern in (_HEADER_SECRET_RE, _NAMED_SECRET_RE):
        text = pattern.sub(lambda m: m.group('name') + _MASK, text)
    text = _PRESIGNED_RE.sub(lambda m: m.group('name') + _MASK, text)
    return redact_tokens(text)


def _redacted_or_withheld(text: str | None, what: str) -> str | None:
    """redact_secrets(text), or a fixed placeholder when redaction raises:
    never the raw text. None stays None."""
    if text is None:
        return None
    try:
        return redact_secrets(text)
    except Exception:
        return f'({what} withheld: redaction failed)'


def redacted_traceback(exc: BaseException) -> str:
    """The traceback of `exc` (causes and contexts included, no locals) with
    secrets masked. Never raises and never returns unredacted text."""
    try:
        return redact_secrets(''.join(traceback.format_exception(exc)))
    except Exception:
        return '(traceback unavailable: redaction failed)'


# --- `pushframe schedule report` configurator -------------------------------

_SET_FLAGS = ('--to', '--smtp-host', '--smtp-port', '--smtp-user',
              '--smtp-password', '--from')
_BOOL_FLAGS = ('--show', '--test', '--disable')
_KNOWN_FLAGS = _SET_FLAGS + ('--level',) + _BOOL_FLAGS


def _wants_help(args: list[str]) -> bool:
    """`--help` / `-h` / `help` wins wherever a FLAG may sit — value slots
    are consumed first, so `--to help` still stores the literal `help`."""
    i = 0
    while i < len(args):
        tok = args[i]
        if tok in ('--help', '-h', 'help'):
            return True
        i += 2 if (tok in _SET_FLAGS or tok == '--level') else 1
    return False


def configure(args: list[str], *, stdin_isatty: bool | None = None,
              smtp_factory=None) -> int:
    """`pushframe schedule report` — show / set / test / disable."""
    import sys as _sys
    import getpass
    from pushframe import config_store
    from pushframe.cli import _parse_flag_value_tail
    is_tty = _sys.stdin.isatty() if stdin_isatty is None else stdin_isatty

    # The same ONE strict tail parser as `schedule add` / `config pair add`
    # (nameless mode, boolean actions): a malformed tail is a named usage
    # error (exit 2), never a silent mis-store — `--to --test` used to store
    # the literal `--test` as the recipient (swallowing the `--test`
    # action), and `--to a --to b` used to let the second value win without
    # a word.
    if _wants_help(args):
        print(_USAGE)
        return 0
    rc, _name, opts = _parse_flag_value_tail(
        args, prefix='schedule report', flags=_KNOWN_FLAGS, usage=_USAGE,
        next_cmd='pushframe schedule report --help', next_note='for the map',
        name_label=None, bool_flags=_BOOL_FLAGS)
    if rc != 0:
        return rc

    if (bool(opts.get('--show')) + bool(opts.get('--test'))
            + bool(opts.get('--disable'))) > 1:
        print('schedule report: --show / --test / --disable are exclusive')
        return 2

    if opts.get('--disable'):
        data = config_store.load()
        if not data.get('report'):
            print('report config: already disabled (nothing stored).')
            return 0
        data.pop('report', None)
        config_store.save(data)
        print('report config removed — scheduled jobs stop emailing.')
        return 0

    value_opts = {k: v for k, v in opts.items() if v is not True}
    if not value_opts and not opts.get('--test'):
        return _show_config()

    updates = {k.lstrip('-').replace('-', '_'): v
               for k, v in value_opts.items() if k in _SET_FLAGS}
    if updates:
        data = config_store.load()
        stored = data.get('report', {}) or {}
        stored.update(updates)
        if ('smtp_user' in updates or 'smtp_host' in updates) \
                and not stored.get('smtp_password') \
                and not os.getenv('PUSHFRAME_SMTP_PASSWORD') \
                and not opts.get('--test'):
            if is_tty:
                stored['smtp_password'] = getpass.getpass(
                    'SMTP password (input hidden, empty to skip): ')
            else:
                print('note: no SMTP password stored — set one with '
                      '--smtp-password or PUSHFRAME_SMTP_PASSWORD if your '
                      'relay requires login.')
        data['report'] = stored
        config_store.save(data)
        _show_config()
        print('next: `pushframe schedule report --test` sends a trial email; '
              '`schedule add ... --report DEBUG|INFO|ERROR` turns it on per job.')
        return 0

    if opts.get('--test'):
        lvl = normalize_level(opts.get('--level')) or 'INFO'
        cfg = load_config()
        missing = [k for k in ('to', 'smtp_host') if not cfg.get(k)]
        if missing:
            print(f'cannot test: not configured ({", ".join(missing)}). Set with '
                  f'`pushframe schedule report --to ADDR --smtp-host HOST`.')
            return 1
        output = ('Plan: 0 to upload, 0 to re-show, 757 unchanged, 0 to hide, '
                  '8 already hidden\nNothing to do — the frame already '
                  'mirrors the album (757 unchanged, 8 already hidden).')
        err = deliver(lvl, command='pushframe google-sync (test report)',
                      rc=0, output=output, duration_s=0.0,
                      tag='test', started_ts=time.time(),
                      smtp_factory=smtp_factory)
        if err:
            print(f'test email NOT sent: {err}')
            return 1
        print(f'test email sent to {cfg["to"]} (level {lvl}) — check the inbox.')
        return 0
    return 0


def _show_config() -> int:
    cfg = load_config()
    configured = bool(cfg.get('to') and cfg.get('smtp_host'))
    print(f'report config: {"configured" if configured else "NOT configured"}')
    print(f'  to:         {cfg.get("to") or "(unset)"}')
    print(f'  smtp host:  {cfg.get("smtp_host") or "(unset)"}')
    print(f'  smtp port:  {cfg.get("smtp_port")}')
    print(f'  smtp user:  {cfg.get("smtp_user") or "(none — relay without login)"}')
    print(f'  smtp pass:  {"*** (stored)" if cfg.get("smtp_password") else "(unset)"}')
    print(f'  from:       {cfg.get("from") or "(defaults to smtp_user)"}')
    if not configured:
        print('set with: pushframe schedule report --to ADDR --smtp-host HOST '
              '[--smtp-port 587] [--smtp-user U]')
    return 0
