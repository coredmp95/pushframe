---
phase: quick-261205-9oc
plan: 01
subsystem: reports, google-sync, docs
tags: [redaction, email-reports, short-links, test-helpers]
status: complete
requirements-completed: [QUICK-261205-9oc]
requires: []
provides:
  - "every part of every report email is masked, fail closed per part"
  - "photos.app.goo.gl short links refused with a remedy in single-album verbs"
  - "_jpeg(n) test helper distinct per n"
affects: [report, cli, gsync, schedule, docs]
tech-stack:
  added: []
  patterns: ["single redaction choke point in report.deliver()"]
key-files:
  created:
    - tests/test_short_link.py
  modified:
    - pushframe/report.py
    - pushframe/cli.py
    - pushframe/gsync.py
    - pushframe/schedule.py
    - tests/test_report.py
    - tests/test_gsync_execute.py
    - README.md
    - docs/CLI.md
    - docs/ERRORS.md
    - CHANGELOG.md
key-decisions:
  - "All report email parts are redacted at every level; the gate and subject builder still read the raw output"
  - "Short links are refused, not resolved; --pair/--all behaviour is unchanged (gate on cache_dir is None)"
  - "An unterminated quoted value of a secret-named key takes the rest of its line (truncated 401 bodies)"
  - "Log files on disk are not rewritten (out of scope)"
metrics:
  duration: "about 7 min"
  completed: 2026-12-05
actuals:
  tokens: 6135   # chars/4 over the added and removed lines of the realized diff
  tasks: 3
  commits: 7
commits: 7
plan_head_before: 10a36d7d7278b6e716d745221338d7b77422bc3f
plan_head_after: 7a85d79f40607c76e344840dec51d72ddaffbfc6
---

# Quick task 261205-9oc: pre-existing defects before 5.1.42 Summary

Report emails are now masked in every part (the DEBUG log tail carried session cookie values), `photos.app.goo.gl` short links are refused with a remedy in single-album verbs, test JPEGs are distinct per n, and two doc claims about pair state and the mass-hide guard match the code.

## Tasks

| Task | Items | Commits |
|------|-------|---------|
| 1 Report emails masked end to end (tracer) | U-5 | 0066f36 (RED), f37555d (fix), aba643d (RED), 7a85d79 (fix) |
| 2 Short links refused; distinct test JPEGs | U-3, U-1 | 5bcb0c0 (RED), d17b691 (fix) |
| 3 Docs and CHANGELOG | U-2, U-4, U-3/U-5 docs | 8cf88f8 |

Tracer gate: after Task 1, `tests/test_report.py` and `tests/test_crash_bookkeeping.py` were re-run (100 passed) before expanding.

## Verification

- `uv run --extra dev pytest -q -m "not live"`: 1026 passed, 8 deselected, no warnings summary (baseline 1009, plus 17 new tests).
- All plan grep gates met. `docs/INTERNALS.md`, `pyproject.toml`, `pushframe/__init__.py` and `uv.lock` are unchanged.
- The refusal was also run through the real console script with an empty HOME: `google-album` and `google-sync` both exit 2 with the remedy.
- No push, tag, release or version bump. No live API, Google, ssh or SMTP call. `.gsd/`, `.serena/`, `probe_token.py` and `ritual-*` were not staged.

## Deviations from Plan

### Auto-fixed Issues

**1. [Rule 2 - Security, threat T-261205-9oc-01] A token cut by the 401 body truncation was not masked**
- **Found during:** adversarial probe after Task 3.
- **Issue:** `Client._safe_body_text` cuts a 401 body at 300 characters. A cut inside a token value left an unterminated quoted string that `_NAMED_SECRET_RE` did not match, so the fragment would reach the DEBUG log tail and the run output of an email.
- **Fix:** an unterminated quoted value of a secret-named key now takes the rest of its line. Test built with the real `_safe_body_text`.
- **Files modified:** pushframe/report.py, tests/test_report.py
- **Commits:** aba643d, 7a85d79

## Deferred Issues (not changed)

1. **Local log files keep secrets (K-05).** `logs/file_*.log` (relative to the working directory, so `~/logs/` for systemd user units) hold session cookie values (`Response Cookies: ...`), token-named response fields other than `auth_token`, and 401 bodies. Planning notes that the CLI's 0o077 umask makes them owner-only. Excluded by the user; a follow-up could mask at the log sink.
2. **A short link itself is not masked in report emails.** `redact_secrets` has no pattern for `photos.app.goo.gl/<code>`, and such a link grants access to the album. It can appear in the `Command:` line of a refused run with `--report`, and in the `=== pair [...]: album "..."` header of a pair run. A one-pattern follow-up if wanted.
3. **CLI help text still says "share URL"** for the `google-album` target (pushframe/cli.py); only the docs were reworded, as planned.

## Known Stubs

None.

## Notes

- STATE.md and ROADMAP.md were not updated by the executor; nothing under `.planning/` was committed.

## Self-Check: PASSED

The seven commits are ancestors of HEAD; the created and key modified files exist.
