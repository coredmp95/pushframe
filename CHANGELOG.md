# Changelog

All notable changes to `pushframe` are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).
Each release ships simultaneously to [PyPI](https://pypi.org/project/pushframe/),
the [signed APT repository](https://coredmp95.github.io/pushframe/), and
[GitHub Releases](https://github.com/coredmp95/pushframe/releases) — one tag,
every channel.

`pushframe` is an unofficial community CLI for Aura Frames digital photo
frames; it is not affiliated with Aura Frames Inc.

## [Unreleased]

## [5.1.42] - 2026-12-05

### Changed

- `google-sync` no longer hides every frame photo that is missing from the
  album. By default it hides only photos pushframe tracks from that album:
  their md5 is in the manifest under the album's share token. Photos sent from
  the Aura phone app and absent from the album stay visible, and the plan
  counts them: `Left visible: N photo(s) …`. When there is nothing else to do,
  the `Nothing to do` line counts them instead of saying the frame already
  mirrors the album. Neither line makes a `--report ERROR` job send an email.
  Uploads and re-shows are unchanged, and the mass-hide gate counts only the
  photos a plan would hide.
- `google-sync --strict-mirror` keeps the previous exact mirror, also with
  `--pair` and `--all`. `schedule add … --strict-mirror` installs a timer with
  it (google-sync jobs only; refused with `--sync-dir`).
- An absent or empty manifest hides nothing.
- A re-shared album (new share token): an `--apply` run re-links the entries of
  photos still listed and prints `Manifest: N entries re-linked to this album
  (…)`, so removing them later hides them again. Photos removed between the
  re-share and that first `--apply` run are left visible.

**Operator note.** Existing timers carry no flag, so they switch to the new
default on upgrade. To keep the exact mirror, re-run the same
`pushframe schedule add <job> …` command with `--strict-mirror` added; it
rewrites the unit. Upgrading by itself triggers no new hide, upload or
download. Phone photos that earlier runs already hid stay hidden; re-show them
in the Aura app.

### Fixed

- Report emails are masked in every part, at every level: subject, command, run
  output and log tail. The DEBUG log tail used to carry session cookie values,
  and the command and run output used to carry full share-link keys. A part
  whose masking fails is withheld, never sent raw. The log files on disk are
  unchanged.
- A `photos.app.goo.gl` short link is refused with a remedy by `google-album`
  and single-album `google-sync` (exit 2) and by `schedule add` (exit 1),
  instead of failing later with an unreadable message. `--pair`/`--all` runs are
  unchanged.
- Documentation: scheduled `--pair` jobs use the default manifest and cache, not
  per-pair state; the `--all` mass-hide guard applies to each pair on its own.

## [5.1.41] - 2026-12-04

### Fixed

- A crash in a scheduled or `--report` run no longer goes unheard. Seen live
  on 2026-10-17/18: a pydantic `ValidationError` left a log header and a
  traceback, but no footer and no email. The run now prints
  `<verb> failed: unexpected <Error>: …`, writes the traceback to the job log
  and into the report email with secrets redacted (auth token, passwords,
  SMTP password, Google share tokens and cursors, `key=` parameters), and
  still closes with `=== run end rc=1 …`. The exit code stays non-zero (130
  on Ctrl-C), so systemd still marks the unit failed. A report-delivery
  failure never masks the run's result. The same footer guarantee now covers
  scheduled `sync` and `push`.
- `Cache pruned: N file(s) removed` counts only the files actually deleted.
  Every steady-state night used to print the manifest size (for example 7255)
  while deleting nothing.
- The Google staging cache no longer keeps orphans forever. When an `--apply`
  run with a trusted album listing reaches its end, files in that album's own
  cache dir whose photo is no longer in the album are deleted, and the prune
  line reports `M orphan file(s) removed`. Photos still in the album,
  including pending or failed uploads, are kept. Dry runs and runs stopped by
  a listing safety gate never clean.

**Operator note.** A cache dir for an album that no job or manual run syncs
anymore in single-album mode (for example an album later moved to a named
pair, which caches under `~/.local/state/pushframe/pairs/<name>/cache/`, or
an album re-shared under a new id) is never visited by a run, so it is never
cleaned automatically. Remove it by hand while no pushframe run is in
progress: `rm -r ~/.config/pushframe/google-cache/<album-id>`. This is safe
because staged files are never reused across runs, and the next sync of that
album downloads again what it needs.

## [5.1.40] - 2026-10-21

### Security

- Pillow raised to **13.0.0** (floor `Pillow>=13.0.0`), fixing 8 CVEs
  reported against 12.3.0 (CVE-2026-112395, -112397, -112400, -112404,
  -112895, -112896, -112897, -112899); pillow-heif follows to 1.8.1.
  The HEIC passthrough (D-09) and the MPO/GIF first-frame JPEG reductions
  are unchanged and re-verified on real encoded files.
- certifi locked to **2026.10.19** (PYSEC-2026-4320). `pip-audit --strict`
  on the locked tree is clean again.

## [5.1.39] - 2026-10-21

### Added

- Per-account run lock: every write run (`sync --apply`, `push --apply`,
  `google-sync --apply` in its single/`--pair`/`--all`/`--report` shapes, and
  `reconcile --remove`) now holds a kernel `flock` keyed by the account for the
  WHOLE run (session, listing, plan, apply). Two scheduled jobs firing in the
  same `OnCalendar` + `RandomizedDelaySec` window used to overlap, doubling the
  write rate against the anti-abuse surface and racing the persisted write
  budget (last writer wins); they are now serialized, and the second one plans
  from the state the first left behind. A waiting run prints who holds the
  lock — job, pid, verb, start time — immediately and every 5 minutes. The
  kernel releases the lock when the holder exits, crashes or is killed, so
  there is no stale lock to clean up. The wait is capped by
  `PUSHFRAME_ACCOUNT_LOCK_MAX_WAIT` (default 43200 s = 12 h; `config set
  ACCOUNT_LOCK_MAX_WAIT`); past it the run exits 1 with
  `<verb> failed: account lock still held by …` and a remedy, changing
  nothing. `status`, `inspect`, `doctor` and every dry-run never take or wait
  for the lock. The write-budget file and the lock share one account key
  (unchanged `sha1(email)[:12]`), so existing budget files keep being found.

### Fixed

- Per-item content failures — an unsupported image format or undecodable file —
  no longer feed the consecutive-write-failure (lockout) breaker: a 2231-photo
  `google-sync --apply` was aborting with 0 written and the account-lockout
  advice because five unsupported GIFs tripped it. Such items are skipped,
  listed by name (`sync` also exits 1, and the email report flags it), and
  re-checked every run until removed from the album. A GIF is now uploaded as
  its first frame re-encoded as JPEG.
- Cognito/S3/SQS credentials are refreshed on long runs: a budget-paced apply
  outliving the 1 h temporary credentials failed every upload with
  `ExpiredToken`, which was misreported as an account lockout ("wait 60+
  minutes"). The credentials are now renewed proactively (5 min before expiry)
  and once on an expiry error; an expiry that survives the refresh aborts with
  the new typed `AwsCredentialsError` naming the real cause, with no lockout
  advice and no budget trip.

## [5.1.38] - 2026-10-18

### Added

- Visible progress on every long step of the large-album paths (the whole
  500+-photo family that could previously sit silent for minutes, the
  venus `google-album` silence being the obvious case):
  - `google-album` prints one `listing page N:` line per snAcKc page while
    the album is enumerated, then draws a `Disk weight` tqdm bar (one tick
    per photo probed for its exact bytes).
  - `google-sync` prints the same `listing page N:` lines while the album
    listing runs, and `frame assets page N (T total)` while the frame's
    asset listing is paginated — the same lines for `inspect`, `sync`,
    `push` and `reconcile`.
  - The per-chunk best-effort SQS poll inside apply runs (`sync --apply`,
    `google-sync --apply`, `push`, `doctor`) is named in the Applying bar
    instead of freezing it for the poll's wait — stdout tick on the
    scheduled/log runs whose bar is disabled.
  - All of it is opt-in internally: a caller that asks for no progress
    behaves byte-identically to before, so nightly logs keep their shape
    while gaining honest human-readable lines.

## [5.1.37] - 2026-10-18

### Fixed

- Every frames read (`pushframe status` first of all) no longer crashes
  with a pydantic `ValidationError — last_impression_at: Input should be
  a valid string, input_value=None` before it lists anything. The live
  API returns `last_impression_at: null` for a frame that has never
  displayed an asset (a never-impressed frame); `Frame` required the
  field as a string. It is now optional — `None` for a never-impressed
  frame — and the read path lists every frame. Encoded from the venus
  production traceback (quick 261018-dny).

## [5.1.36] - 2026-10-14

### Added

- Google wire-format drift detection, so the next silent change on
  Google's side is obvious from the nightly report alone:
  - Every listing records a privacy-safe structural fingerprint of the
    Google answers (value kinds, length buckets, the cursor's first 4
    characters — never ids, links, titles or tokens), stored 0600 per
    sync target. A change prints `WARNING: Google response format
    changed: …`, even on a successful run, and the report email gets an
    `ATTENTION` subject at every report level.
  - A listing failure is followed by a `Diagnostics` block: per-page item
    counts and cursor shape, the fingerprint and what changed since the
    last good run, and the metadata count against the listed count.
  - Consecutive failures of the same class are counted: the first one is
    flagged as a possible transient Google answer; from the second in a
    row, the run and the email subject say `ATTENTION: probable Google
    protocol change — pushframe likely needs an update`.

## [5.1.35] - 2026-10-14

### Fixed

- `google-sync`/`google-album` follow Google's new album-page cursor.
  Google Photos switched the snAcKc continuation cursor from an `AH_…`
  token to an `AKFE…` string at a fixed slot of the answer; pushframe
  looked for `AH_` anywhere in the payload, so it either saw no cursor
  (listing truncated at 300 items — refused by the 5.1.33 safety gate) or
  picked an `AH_`-looking string out of photo data (Google then answered a
  "null inner payload"). The cursor is now read structurally, an
  unexpected cursor shape fails loud with a named error, and AH_/AKFE
  cursors are redacted from messages. Live-checked: 757/757 items.

## [5.1.34] - 2026-10-14

### Fixed

- A manifest-drift refusal (the manifest records a confirmed upload the
  frame no longer holds, e.g. a photo deleted from the frame in the Aura
  app) no longer deadlocks every later run. The run still fails loud and
  now names the drifted items; an `--apply` run forgets exactly those
  manifest entries so the next run re-downloads and re-uploads them. A
  dry-run changes nothing.
- `google-sync`/`--frame` name resolution prefers an exact title match
  (case-sensitive, then case-insensitive) before a substring match:
  "Cadre" no longer collides with "Cadre 2025".

### Security

- `pushframe schedule` quotes every systemd `ExecStart` argument per
  systemd.service(5) (`\`, `"`, `%`, `$`) and refuses control characters,
  so an album, frame or path value can no longer break the argv or inject
  unit directives. Ordinary values render byte-identically.
- Pair and job names must match `[A-Za-z0-9][A-Za-z0-9._-]{0,63}` wherever
  they become a path or unit name (`pair remove` still accepts any stored
  name, so a hand-edited config can be cleaned up).
- Google media ids are validated before they become cache file names; an
  unsafe id is a per-item failure and can never write or delete outside
  the cache.

## [5.1.33] - 2026-10-14

### Fixed

- `google-sync` no longer accepts a truncated Google album listing as
  complete. A full snAcKc page answered WITHOUT a continuation token (a
  transient Google answer seen live on 2026-10-13: 300 of 757 items) is
  re-requested once; a listing still short of the album's metadata count
  beyond a small tolerance (videos) refuses to plan with a named
  `SafeSyncError` — in every mode, `--apply --yes` included — instead of
  reporting the gap as "Videos skipped" and proposing to hide the rest.
- The Google staging cache is created under the real home directory
  (`~` was never expanded: a literal `./~/.config/...` tree appeared in the
  working directory).
- Visible frame photos without a content hash are now reported as
  unmanaged by the mirror instead of being silently ignored (never hidden
  automatically).

### Security

- Private-by-construction state: the CLI tightens the umask (077), and the
  config dir, Chrome profile, Google cache, pair state and write budget
  are created 0700/0600.
- Report emails verify the SMTP server certificate, and a failed STARTTLS
  aborts before the password is sent (previously it logged in over
  cleartext).

## [5.1.32] - 2026-10-04

### Fixed

- `geopy` locked at 2.5.0 (floor raised to `>=2.5`): CVE-2026-77387 is a
  known vulnerability in 2.4.1, fixed upstream in 2.5.0 — the
  `dependency-audit` CI job (pip-audit over the locked tree) had been
  failing since the advisory landed. No behavior change: geopy only backs
  the reverse-geocoding of EXIF GPS writes.

## [5.1.31] - 2026-10-04

### Added

- Anti-ping-pong guard: `google-sync --all` refuses, with a named error
  (exit 2, before any pair runs), two pairs that resolve to the same
  frame (case-insensitive) — their runs would otherwise fight forever
  (each hides the other's photos and re-shows its own), the frame never
  settles, and scheduled runs start tripping the mass-hide guard. The
  error names the clashing pairs and the exact remedies (`config pair
  remove`, re-point at another frame, or feed one frame from several
  sources with `push`). Three new tests: clash refused, case-insensitive
  match, and one clashing duo refusing the whole `--all` run without
  executing anything.

## [5.1.30] - 2026-10-04

### Changed

- Documentation readability pass for non-developer users, with every claim
  verified against the code before writing it. The README now answers the
  beginner questions it used to leave open: when a `--every 1d` timer
  actually fires (midnight + up to 15 min of jitter, boot catch-up via
  `Persistent=true`), what happens to frame photos that are not in the
  album (hide candidates at the next `--apply`, guarded by the 20 %
  mass-hide gate — skip-and-log when scheduled), how to tell last night ran
  (the `rc=0` run footer, the `Scheduled:` line of `status` — whose example
  now shows the real output with the `Google:`/`Scheduled:` sections — or
  `--report ERROR` emails), what an expired Google session looks like
  (named error + `status` losing `session: usable`) and how to recover, and
  what `loginctl enable-linger` really does (without it, user timers fire
  only while logged in — the nightly mirror silently stops at logout).
- Troubleshooting grows two entries: changed-Aura-password behavior (the
  stored token keeps working; ONE re-login refreshes it, scheduled runs
  fail named instead of prompting, env users update `PUSHFRAME_PASSWORD`)
  and "the frame stopped following the album" (the expired-Google-session
  chain: check `status`, re-run `google-link`, next tick recovers).
- `google-album --list` is documented as reading the account's shared
  albums; a purely personal album may not appear — create its share link
  and target the URL (or `AF1Qip…` id) directly, which bypasses name
  resolution.
- `docs/CLI.md` now uses the `PUSHFRAME_*` environment-variable spellings
  in its env tables (the `AURA_*` ones were legacy fallbacks), glosses AWS
  S3/SQS, opens with a plain-language login summary, and notes that a few
  `config set` keys keep their historical `AURA_…` spelling on purpose.

## [5.1.29] - 2026-10-04

### Changed

- The agent-facing codebase context (`CLAUDE.md` and its GSD sources in
  `.planning/codebase/`) is re-audited against the 5.1.28 tree: module paths
  `auraframes/` → `pushframe/`, pydantic v2 idioms (`model_dump`,
  `@model_validator`, `make_partial()` instead of the retired `AllOptional`
  metaclass), the typed exception hierarchy, settings-backed AWS pool/bucket
  IDs (MOD-02), call-time `PUSHFRAME_*`-primary configuration, and the
  CLI/scheduling subsystems now documented alongside the inherited library.
- pytest now fails on `DeprecationWarning`
  (`filterwarnings = ["error::DeprecationWarning"]`) — the zero-warning
  state reached in 5.1.27 is locked instead of drifting back silently.

## [5.1.28] - 2026-10-04

### Added

- Scheduled `push` jobs (cron or hand-written units feeding a "buffet"
  directory) take `--scheduled`/`--report-tag` and write the same run
  bookkeeping as scheduled `google-sync`/`sync`: the `=== run … ===`
  header with the job tag, the `=== run end rc=<rc> elapsed=<s>s ===`
  footer, then the 5 MiB rotation. `push` stays purely additive —
  bookkeeping only, no removal guard involved.

## [5.1.27] - 2026-10-03

### Fixed

- `schedule add --sync-dir` units never ran: their ExecStart passed
  `--scheduled`, which the `sync` parser never accepted — every tick died
  with `unrecognized arguments: --scheduled` before any sync happened. The
  parser now takes `--scheduled` and `--report-tag`.

### Added

- `status` flags any installed scheduled unit whose ExecStart the current
  binary's argparse refuses (`⚠ would FAIL to start: …` with the exact
  reason) — hand-edited or version-drifted units otherwise die on every
  tick with nothing but journalctl to explain why. The same contract is
  enforced offline by a test over every ExecStart `schedule_add` can
  generate, and on the host by a deliberate `pytest -m live` check over
  the real installed units.
- Scheduled `sync` jobs (`--sync-dir`) write the same run bookkeeping as
  scheduled `google-sync`: the `=== run … ===` header (with the job tag),
  the `=== run end rc=<rc> elapsed=<s>s ===` footer, and the 5 MiB log
  rotation — `<job>.log` alone answers which night synced what. Schedule
  units now pass `--report-tag "<job>"`; `--report` (email) remains
  google-sync-only.

### Changed

- Replaced the deprecated `datetime.utcnow()` in `get_utc_now()` with the
  deprecation-free naive-UTC equivalent
  (`datetime.now(timezone.utc).replace(tzinfo=None)`) — same value, same
  naive contract every caller relies on (`parse_aura_dt` diffs,
  `WriteBudget` arithmetic and its persisted `updated_at`).
- Replaced Pydantic's deprecated `.dict()` with `.model_dump()` in the
  API request-payload builders (`AssetApi.batch_update`,
  `AssetApi.crop_asset`, `FrameApi.update_frame`) — Python 3.13-clean,
  ready for Pydantic V3.
- Job log rotation keeps a bounded history instead of a single generation:
  past 5 MiB the log slides through `<job>.log.1` … `<job>.log.28`
  (default; `PUSHFRAME_JOB_LOG_KEEP` tunes it), the oldest generation
  falling off — several weeks of consultable history, worst case
  `keep × 5 MiB` per job.

## [5.1.26] - 2026-10-03

### Added

- Scheduled `google-sync` runs open their job log with a timestamped
  `=== run <ISO> job=<tag> pushframe=<version> ===` header and close it with
  `=== run end rc=<rc> elapsed=<s>s ===` — which night did what is readable
  from the log alone, no journalctl required.
- The scheduled plan names the affected frame assets (`~ <id> — re-show`,
  `- <id> — hide`), the exact shape the interactive dry-run prints — a delta
  is identifiable, not just countable (the 2026-10-03 phantom-delta
  investigation had no ids to work with).
- Job append logs are bounded: past 5 MiB a scheduled run slides its log to
  `<job>.log.1` (one previous generation kept) at run end.

## [5.1.25] - 2026-10-03

### Fixed

- `schedule report` no longer mis-stores a malformed tail silently:
  `--to --test` used to store the literal `--test` as the report recipient
  (and swallow the `--test` action — discovered only when the first email
  failed), and `--to a --to b` used to let the second value win without a
  word. Both are now named usage errors (exit 2), nothing stored. The
  configurator runs on the ONE strict tail parser
  (`_parse_flag_value_tail`), extended with a nameless mode and valueless
  boolean flags (`--show` / `--test` / `--disable`) for the job — the
  unknown-argument shape now lists every valid flag too.
- `config import` parses its tail with the same engine: a dangling
  `--file` (which used to fall back to importing `.env` silently — you
  thought you imported your file), an unknown token (silently ignored
  before), a duplicated `--file` (the first used to win without a word)
  and a stray positional are now named usage errors (exit 2). The bare
  `config import` form and `--file PATH` are unchanged.
- The small verbs no longer swallow extras silently: `config set KEY
  VALUE extra`, `config get KEY extra`, `config pair remove NAME extra`,
  `schedule remove JOB extra` and `schedule list extra` fail with a named
  usage error (exit 2) instead of ignoring the word; a value starting
  with `--` is refused by `config set` (a missing KEY used to be stored
  as a setting). And the argv router matches the `config`/`schedule`
  verb word at position one only — a frame literally named `config`
  (`google-sync "config" --frame config`) used to truncate the command
  line at the name and die in argparse on the dangling `--frame`.

## [5.1.24] - 2026-10-02

### Changed

- The `schedule add` and `config pair add` dispatchers now share ONE
  strict tail parser (`_parse_flag_value_tail`): the same named errors,
  usage shape and next-step pointer for both verbs; the two hand-rolled
  twin parsers are gone (net ~80 lines lighter). Pinned tests caught the
  refactor's only slip live — an int cast on an absent flag — before it
  reached anyone.

## [5.1.23] - 2026-10-02

### Fixed

- CLI audit (2026-10-02, same family as the 5.1.22 `schedule add` fix):
  `config pair add` no longer crashes on a malformed tail. A dangling
  `--frame` used to die with a raw `IndexError`; a missing job-name guard
  meant `pair add --album A --frame F` silently created a pair literally
  named `--album`. Every malformed tail now produces a named usage error
  (exit 2) naming the exact token — unknown options list the valid ones,
  and the album→frame mapping refuses to install half-mapped.
- `status`'s ExecStart description no longer IndexErrors on a
  hand-written unit whose `--frame`/`--pair` flag dangles: the line now
  degrades per-field (`frame "?"`) instead of falling back to
  `(unreadable unit)`.

## [5.1.22] - 2026-10-02

### Fixed

- `pushframe schedule add` no longer crashes on a malformed command line.
  `schedule add --pair` used to die with a raw `IndexError` traceback (the
  flag landed in the job-name slot and the option indexer ran off the end
  of the tail); any dangling flag, unknown option, duplicated flag or
  stray word now produces a named usage error (exit 2) that names the
  exact token — unknown options list the valid ones. Also: `schedule add
  --pair X` used to install a job literally named `--pair`; the job name
  must now come right after `add`, before any `--flag`.

## [5.1.21] - 2026-10-02

### Fixed

- `unknown pair` error message with zero pairs configured no longer drops
  its remedy — a multi-line string literal used to orphan half of it, so
  the message read `Known pairs: (none configured —` and stopped there.
  It now ends with `add one with \`pushframe config pair add\``.

### Changed

- Documentation: `schedule --help`, README and `docs/CLI.md` now state
  WHERE the `--pair NAME` of `schedule add` comes from — the label chosen
  at `config pair add <name> --album A --frame F`, listed by
  `config pair list` — and that an unknown name is refused (the error
  lists the known pairs). Answers the 2026-10-02 operator report "how do
  I determine the pair name?".

## [5.1.20] - 2026-10-02

### Added

- `status` now closes with a `Scheduled:` section — one line per
  installed timer naming WHAT flows where (mirror album→frame for pair X,
  every configured pair, or local dir → frame, parsed from the unit's
  ExecStart) and WHEN it next fires (from `systemctl list-timers`), so
  one command answers "what does this machine do on its own?". Degrades
  to an honest line when systemctl is unavailable; never a network call.

## [5.1.19] - 2026-10-02

### Fixed

- **The doc links on PyPI's project page work** — the README doubles as
  the PyPI long_description, and its relative links (`docs/CLI.md`,
  `CHANGELOG.md`, …) resolved against pypi.org there: dead ends. A build
  hook now rewrites them to absolute GitHub URLs in the built artifacts
  (wheel METADATA and sdist PKG-INFO both verified) and restores the
  repo's README after the build — GitHub keeps its pretty relative
  links.

### Changed

- The email-report vocabulary is now identical across all six surfaces
  (docs, schedule --help epilog, schedule report --help, config set
  --help, the --report flag help, and report.py's level table): the
  WHERE-transport vs WHICH-level distinction leads everywhere, and each
  level states the same contract — DEBUG every run with full output + log
  tail, INFO every run with the summary, ERROR only on a problem (silence
  means healthy).

## [5.1.18] - 2026-10-02

### Added

- A real bug-report path: the `.github/ISSUE_TEMPLATE/bug_report.yml`
  form (version, channel, OS, command, full output — with the secrets/
  share-link redaction warning), routing to Discussions for questions
  and private advisories for security (blank issues off), the reporting
  section in README's troubleshooting and ERRORS.md, and the maintainer
  flow in DEVELOPING.md.
- `pushframe config set --help` — every accepted key, explained, grouped
  by purpose (wizard-managed, email-report transport, anti-abuse/write
  budget, client identity, endpoint overrides) with the same reference
  added to docs/CLI.md as "Every `config set` key, explained". The
  unknown-key error and the bare `config set` usage now point to it.
- `pushframe schedule report --help` — the configurator's map, and the
  docs section now leads with the WHERE-transport vs WHICH-level
  distinction plus the end-to-end story.

### Changed

- SECURITY.md refreshed against the repo's reality: supported versions
  5.1.x (was 5.0.x), the actual action pins (checkout@v7,
  setup-uv@v10.2.0), and the pip-audit CI gate replacing the CodeQL
  claim that had no basis in the repository.

## [5.1.17] - 2026-10-02

### Changed

- `config show` is now an exhaustive inventory: the wizard keys
  (`email`, `default_frame`, `debug`, `auth_token`) are listed even when
  unset (as `(not set)`), all six email-report keys are always shown
  with their setup remedy or next step (`smtp_port` names the 587/465
  defaults when unset), and the pairs line names the count and the
  `config pair list` detail command — a setting can no longer stay
  undiscoverable just because it was never configured.

## [5.1.16] - 2026-10-02

### Added

- The report/SMTP transport is configurable through the standard config
  family: `config set report_to|smtp_host|smtp_port|smtp_user|
  smtp_password|report_from VALUE` (stored in the `report` block, same
  one `schedule report` writes; the password is redacted in every
  output), `config get <key>` reads one back with its source, and
  `config show` surfaces the whole transport (env override noted,
  password as ***), with the not-configured remedy naming the exact
  commands when nothing is set.

## [5.1.15] - 2026-10-02

### Changed

- The ERROR report level's problem detection is now a precise, tested
  marker list — one per real message: failed/aborted/stopped prefixes,
  `upload(s) FAILED`, `[FAILED]` pair lines, `download(s) failed`, the
  scheduled mass-hide `SKIPPED (--scheduled)`, the `⚠` over-threshold
  plan-applied warning, and `Aborted: <error>` (rate-limit abort) — while
  the plain `Aborted.` of an operator declining a confirmation stays
  silent. One test per marker pins the contract.

## [5.1.14] - 2026-10-02

### Fixed

- Bare `schedule --help` / `-h` / `help` print the full map again (WHAT
  GETS SCHEDULED / EMAIL REPORTS / EXAMPLES) — the 5.1.13 argument
  passthrough for schedule's flags had swallowed them into a one-line
  usage. Regression caught on the live install right after 5.1.13.

## [5.1.13] - 2026-10-02

### Added

- **Email run reports** for scheduled jobs, three levels per job
  (`schedule add … --report DEBUG|INFO|ERROR`): DEBUG emails every run
  with the full output plus the run's log tail (precise traces when
  something is off); INFO emails every run's summary (frames synced,
  photos, actions); ERROR emails only when a run failed or carries a
  potential problem (non-zero exit, failed uploads/downloads, a
  scheduled mass-hide skip, an abort). Transport configured once with
  the new `pushframe schedule report` subcommand (--to/--smtp-host/
  --smtp-port/--smtp-user/--smtp-password, --test, --show, --disable;
  stored in the 0600 config `report` key, PUSHFRAME_SMTP_*/
  PUSHFRAME_REPORT_TO override at use time). Subjects name the outcome
  ([pushframe] nightly: OK — Applied: 111 uploaded, 2 hidden / FAILED /
  ATTENTION); a delivery failure never changes the run's exit code.
  Manual runs can email too: `google-sync … --report INFO`.

### Changed

- The pair system explains itself: `pushframe config pair --help` maps
  what a pair is and every command that consumes it; `pair`/`pair list`
  output ends with those run-it examples; `pair add` names the next
  command to run. An unknown pair subcommand exits `2` with the pointer.
- `pushframe google-sync --pair NAME` (and `--all`) no longer requires a
  dummy positional album argument — it used to die in argparse, forcing
  the confusing `google-sync "Album X" --pair name` workaround. Passing a
  positional album or `--frame` alongside `--pair`/`--all` prints a note
  that the config supplies them.
- `pushframe config --help` (`-h`, `config help`) prints a one-screen map
  of the config family — subcommands, examples, docs link — instead of
  falling through into the interactive wizard (argparse never saw the
  flag). An unknown subcommand or flag prints the same map and exits `2`
  instead of silently starting the wizard.
- `google-album` prints a summary by default (item count, page/exhaustion
  state, total disk weight with min/max/avg) instead of dumping the
  per-item table — hundreds of opaque id lines on a real album. The table
  moves behind `--verbose`.
- `status` now names where the credentials come from — `Config: stored
  session (~/.config/pushframe/config.json — created by `pushframe
  config`, no password needed)` or `Config: environment
  (PUSHFRAME_EMAIL/PUSHFRAME_PASSWORD)` — instead of printing
  `PUSHFRAME_EMAIL/PASSWORD: NOT SET`, which read like a fault on the
  common stored-session install where everything is in fact healthy.
- `google-sync --apply` with a plan that has nothing to do now reports
  `Nothing to do — the frame already mirrors the album (…)` and stops: no
  y/N confirmation, no empty apply bar, no write calls — and a
  non-interactive or scheduled run no longer fails for lack of `--yes`
  (a steady-state night was previously asked to confirm an empty plan).
- The `Downloading` bar counts only the items that actually need
  downloading (manifest-backed items are skipped entirely), so a
  steady-state run no longer shows a stalled-looking `0/757` transfer.

## [5.1.12] - 2026-10-01

### Fixed

- **Duplicate frame copies of a wanted hash settle stably** (the visible
  MPO saga's last act): a hash on the frame as two copies (one visible, one
  hidden) with demand 1 used to oscillate hide/re-show across runs. The
  plan now prefers visible copies for the demand, re-shows only when no
  visible copy exists, and never hides a copy of content the mirror wants
  — the hidden duplicate is a stable no-op.

## [5.1.11] - 2026-10-01

### Fixed

- **The manifest persists the uploaded bytes' md5, not the staged file's**
  (surfaced by 5.1.10's MPO reduction on the live Cadre album): for a
  reduced upload (MPO → first frame JPEG) the frame's md5 differs from the
  staged container's, so persisting the container md5 tripped the
  manifest-drift safety gate on the next run ("manifest claims an upload
  was confirmed but the frame reports no matching md5_hash").
  `execute_plan` now exposes `uploaded_md5_by_path` and the manifest keys
  confirmed uploads on it.

## [5.1.10] - 2026-10-01

### Added

- **MPO files (stereo/3D JPEG containers) upload as their first frame**
  (live-proven on two Google Photos items): a 2-frame PIL `MPO` used to
  fail closed as "Unsupported image format: MPO" every run; the first view
  is now re-encoded as plain JPEG and uploaded with the `public.jpeg` UTI
  — honest bytes and md5, dedupe stays consistent.

## [5.1.9] - 2026-10-01

### Fixed

- **`google-sync`/`google-album` no longer fail on albums whose final page is
  short** (2026-10-01 live drift, the 757-item "Cadre" album): Google now
  emits a continuation token even on a short final page (300+300+157), and
  the past-the-end request answers the null-payload shape — which the loop
  read as the September transient, burned its single retry on and failed
  loud, hard-blocking every run on that album. The loop now treats a short
  page (< 300 items) as terminal — the paginated-API convention — and never
  requests past it; the single-retry transient recovery stays for the
  genuine mid-listing case. One new test reproduces the drift with the live
  page counts.
- **MPO files (stereo/3D JPEG containers) upload as their first frame**
  (live-proven 2026-10-01: two Google Photos items in the "Cadre" album
  decoded as PIL `MPO`, 2 frames each, and failed closed as unmapped).
  The frame being a 2D display, the FIRST view is re-encoded as plain JPEG
  and uploaded with the `public.jpeg` UTI — honest bytes, honest md5, and
  the md5-diff dedupe still matches on the next run. Previously these
  files failed every run with an `Unsupported image format: MPO` per-item
  failure.

## [5.1.8] - 2026-10-01

### Changed

- **Documentation restructured around users, not development history.** The
  README is now a user guide (highlight → install → connect → everyday use →
  safety model → troubleshooting) and no longer carries the device-flow
  transcripts, the write-path research narrative or the open
  reverse-engineering questions; those moved to a new
  [`docs/INTERNALS.md`](https://github.com/coredmp95/pushframe/blob/master/docs/INTERNALS.md) ("how it works" for curious
  readers). docs/CLI.md's reconcile evidence story is condensed to what a
  user needs. No behavior change.

### Added

- **Every failed command now points at the documentation from the terminal**:
  any non-zero exit prints one footer with the URLs of docs/ERRORS.md (every
  error message explained) and docs/CLI.md (full command reference). It never
  appears on success — a dry run or an aborted confirmation stays output-only.
- `docs/ERRORS.md`: every error message explained by symptom, meaning and
  remedy (login/session, the refused-write 401 family, resolution ambiguity,
  the Google safety gates, pacing/budget, scheduling) — the user's map from
  "what does this message mean" to "what do I do".
- `docs/DEVELOPING.md`: the contributor guide — project layout, environment,
  conventions (plain-language user text, offline-test contract, changelog
  discipline), the verified-increment working method, and the release
  process (one tag → PyPI + APT + GitHub Releases).
- `docs/INTERNALS.md`: how pushframe works internally — the
  reverse-engineered cloud API, the Google mirror engine (cache, manifest,
  safety gates), the anti-abuse findings, the device flows (documented from
  code, not verified) and the open questions.

### Changed (docs)

- The README's requirements and install sections no longer assume a
  uv/Python setup: prerequisites are just the two accounts, the install
  channels are ordered by simplicity (APT repository first — no Python
  required, then the one-off .deb, then `uv tool install`/pipx, then from
  source), and each channel states exactly what it needs.
- `pushframe schedule --help` now answers "what gets scheduled": the timer
  runs a `google-sync` of the Google album onto the frame (`--pair NAME` →
  `google-sync "<album>" --frame "<frame>" --apply --yes --scheduled`),
  with the `--album/--frame`, `--sync-dir` (local-directory sync) and
  `--at "OnCalendar"` alternatives plus copy-pasteable examples.
  docs/CLI.md and the README spell out the same.
- Internal task codes (SAFE-xx, phase N, plan 11-xx, D-xx, MTF/TMR/PRF/SEC,
  UAT) removed from all user-facing documentation AND from the CLI's own
  output (`--help` strings, the mass-hide confirmation and the scheduled
  skip message now speak plain language); two tests pinning the old
  strings updated.

## [5.1.7] - 2026-10-01

### Fixed

- **The live progress bar names the primitive that actually runs** (2026-10-01): the removal loop of `execute_plan` emitted a
  hardcoded `delete` kind on every per-item progress callback, so a hide
  run's bar read `delete ok <asset>` mid-run even though the final summary
  correctly said `Hidden` — the wording contract held on plan headers and
  summaries but not on the live stream. The bar now shows `hide ok` /
  `delete ok` / `hard-delete ok` matching `removal_mode` (a parametrized
  test pins one kind per mode).

### Docs

- `docs/CLI.md` aligned with the real CLI surface (full audit against
  argparse + code): a new Google commands section (`google-link` incl.
  the browser's auto-close on login detection, `google-album`,
  `google-sync` with `--pair`/`--all`/`--scheduled` and its 0/1/2 exit
  codes), the Contents index covering Pairs/Scheduling/Google, the
  current root usage block (12 verbs), `sync`'s `--batch-size`/
  `--chunk-delay`, the write-budget identity's env-then-stored-session
  resolution (5.1.6), the Google-side environment variables, and the
  removal-verb note on plan lines.

## [5.1.6] - 2026-09-30

### Fixed

- **`google-sync --apply` (and `sync --apply` / `push --apply` /
  `reconcile --remove`) no longer crash building the write budget on a
  token-session host** (observed in production, 2026-09-30, debug session
  gsync-apply-budget-none-crash): the budget's account email was read
  from the ENVIRONMENT only while auth resolves env-then-stored-session
  — the config/env duality was broken at exactly that layer. With a
  stored token session and no env vars (that install's intended posture), the
  run authenticated fine, printed the plan, took the operator's `y`
  confirmation, then died on `email.encode()` inside the budget state
  filename. The identity now resolves through ONE helper
  (`session.account_email()`: env override first, then the stored
  session) at all three call sites, and a fully identity-less run skips
  pacing with a named stderr line instead of crashing (a budget is
  per-account state; with no account named there is nothing to key).

- `google-sync`'s new `vault_path` argument now flows END-TO-END: the
  preflight AND the actual `GoogleSession.from_vault()` read both use the
  pinned path (5.1.5 pinned only the preflight — a gap found by CI, whose
  vault-less runner exposed it; harmless on real machines, which use the
  default path).

### Removed

- The preflight sweep's `gsync_no_creds` case: with the vault gate standing
  BEFORE the Aura gate by design, a form-valid fake vault pushed the run
  past the gate onto the REAL Google network with a bogus cookie (the
  5.1.2 network guard covers pushd, not google.com). The Aura-side
  no-creds contract stays proven by the `sync`/`inspect` cases; gsync's
  Google-side named shapes by `gsync_no_vault`, `pair_unknown`,
  `all_zero_pairs`.

### Fixed

- **`google-sync` no longer claims "no Google session vault" on a healthy
  vault** (observed in production, 2026-09-30): the vault preflight probed the default path
  WITHOUT `expanduser()` — a literal `~` path never exists, so the check
  fired on every machine whose vault was perfectly healthy (a
  `google-link` seconds earlier had saved it) — and its shape check
  demanded a JSON object while the vault is a JSON list of cookie
  records, so even the right path would have failed.  Two stacked
  session-layer bugs, masked until now because CI has no vault either and the
  scheduled `--pair` branch skips this block entirely. One tell was in
  every transcript: `google-link` prints "existing Google session found"
  only when a vault READ succeeds. The preflight now expands the default
  path, accepts the list shape (dict kept for backward compatibility),
  and takes a `vault_path` argument; `PUSHFRAME_VAULT_PATH` pins the
  path for tests. The preflight-sweep suite is now pinned away from the
  real machine's vault (it silently depended on the bug) and its
  `gsync_no_creds` case asserts what it always meant to (Aura-side named
  auth failure).

### Added

- **One-shot TTY token refresh on every frames-reading verb** — `status`,
  `inspect`, `sync`, `push` and `google-sync` (observed in production, 2026-09-30): when
  the stored token is refused (401) and stdin is a terminal, the command
  offers ONE re-login right there — the new token is persisted and the
  same run continues (production proved a fresh login reads green while the
  stored token was dead). All five verbs share one gate
  (`session.frames_read_with_refresh`), so the behavior, the failure
  shapes and the guardrails are byte-identical everywhere. Guardrails:
  exactly one attempt per process — a refused FRESH login is never
  retried and prints the 24-hour-silence verdict (that means the
  anti-abuse trip reached the read surface); non-TTY/scheduled runs
  never prompt, they fail named with the `pushframe config` remedy; the
  env-credential path (fresh credentials every run) never prompts.
  One test per verb proves the contract: 401 once → exactly one
  wizard-seam login → re-read succeeds → token persisted.

### Fixed

- **`pushframe status` no longer tracebacks on a refused frames read**
  (observed in production, debug session status-crash-401-trip): a 401 with the trip's
  `logout:true` body prints a named diagnosis — the remedy is
  `pushframe config` (refresh the stored token; a fresh login read frames
  fine minutes later, so on a READ that body means a dead token first),
  with the 24h-silence protocol reserved for the case where the same
  body recurs on a genuinely fresh login. A 475/429 on the read prints a
  named WAIT (never a re-login suggestion). Every shape exits 1 named —
  the no-traceback contract now holds on the token path's first
  authenticated call.

## [5.1.3] — 2026-09-30

### Fixed

- **`pushframe config` — Enter now keeps the stored email, as the banner
  always promised** (observed on 5.1.2): an empty answer on a configured
  install aborted with "no email given — aborting" instead of keeping
  it. With a stored token, Enter-Enter now finishes the wizard with ZERO
  API calls (the anti-abuse rule: no gratuitous login); typing a new
  email still re-logins, and a fresh install still aborts named on an
  empty answer.
- **Prompt-contract audit — every interactive prompt checked against its
  banner**, one behavior test per prompt. Two more promised-vs-real gaps
  fixed alongside the wizard's: the session-path login prompt (expired
  token refresh) showed NO banner and aborted the login on a bare Enter —
  it now prints the same "current email — Enter keeps it" banner and
  keeps it; and the two hard-delete confirmation gates only said "To
  confirm, type the number…" — now "Verbatim to confirm —", because the
  y/N reflex answer being silently rejected WAS the contract, just never
  the wording. google-link's manual Enter prompt reworded to make the
  AFTER-login gate explicit ("log into Google …, THEN press Enter"); no
  behavior change there.
- **The wizard's default-frame question loops on a bad answer**: an
  out-of-range or non-numeric entry used to be silently treated as a
  skip — it now re-asks with `invalid choice, pick 1-N or Enter to skip`
  until a valid number is picked or an explicit Enter skips.

## [5.1.2] — 2026-09-30

### Changed (tests)

- **Network guard**: `httpx.Client` is patched for the whole test session
  so any client built WITHOUT an explicit transport gets a blocking one —
  except when built inside a live-marked test (the only legitimate
  real-network shape). An offline test that reaches the real network now
  fails loudly instead of silently depending on a local .env (the relogin
  masking that kept the tests workflow red from v5.1.0 to 5.1.1), and a
  local .env can no longer masquerade as a live posture.

### Fixed (tests)

- **The `tests` workflow is green again** (red on master since v5.1.0 —
  not a 5.1.1 regression): the 9 offline tests of the 401-retry and
  write-throttling suites relied on the old unconditional re-login default
  (`aura.login`); the token-first session work made the default token-aware, which fails
  named off-TTY without env credentials — exactly the CI case. A local
  `.env` with real credentials masked it locally. All 9 `execute_plan`
  call sites now pin `relogin=aura.login`; zero product code changed.

## [5.1.1] — 2026-09-30

### Changed

- **Credible client identity** (production 2026-09-30 anti-abuse lesson): the
  user agent is now a setting — `USER_AGENT` (env `PUSHFRAME_USER_AGENT`,
  or `pushframe config set USER_AGENT …`) — whose default tracks a
  current Play build (`Aura/4.7.4271 (Android 36; Client)`) instead of
  the years-stale `4.7.790`; combined with a per-install
  `config set DEVICE_IDENTIFIER "$(uuidgen)"`, an installation stops
  presenting the shared all-zeros fingerprint that kept reads green
  (like the real phone app) while writes were 401-refused for months.
- **Automatic identity provisioning**: the `pushframe config` wizard now
  generates a unique `DEVICE_IDENTIFIER` (uuid4) on a fresh install
  BEFORE its first API call, so the very first login already presents a
  per-install fingerprint — no installation ever ships the all-zeros id
  again. Explicit identities (env or config file) are never overwritten,
  and the generated id is stable across wizard re-runs.
- `config show` warns when the effective `DEVICE_IDENTIFIER` is still the
  shared all-zeros default, naming the anti-abuse rationale and the
  `config set DEVICE_IDENTIFIER "$(uuidgen)"` remedy.

## [5.1.0] — 2026-09-29

### Added

- **Named pairs**: `pushframe config pair add/remove/list` —
  `pairs` in config.json is a named dict (`{"family": {"album": …,
  "frame": …}}`); duplicates and unknown names fail named.
- **`google-sync --pair <name>` / `--all`**: per-pair state
  (manifest `~/.config/pushframe/pairs/<name>/`, cache
  `~/.local/state/pushframe/pairs/<name>/cache/`); `--all` runs every pair
  in sorted order with ONE shared write budget (the mass-hide guard applies account-wide);
  a failing pair is reported and never blocks the others; exit 1 if any
  failed.
- **`pushframe schedule add/list/remove`**: systemd USER
  timers (no root) — `pushframe-<job>.service/.timer`, oneshot,
  `Restart=no` (the next tick is the retry), `RandomizedDelaySec`, per-job
  log at `~/.local/state/pushframe/<job>.log`. ExecStart is fully
  non-interactive (token session); **`--scheduled` flips the mass-hide
  threshold to skip-and-log** (a timed run never mass-hides silently and never fails
  the unit over a safety decision). Preflight names the systemd user
  session requirement with the `loginctl enable-linger` remedy
  (documented; never executed by the tool).

## [5.0.7] — 2026-09-29

### Added (Token-First Sessions & Preflight Sweep)

- **One session path for every command**: `inspect`,
  `reconcile`, `sync`, `push` and `google-sync` now run from the stored
  token session (0600) with no password and no login call; env vars stay
  the override; a terminal session gets ONE password prompt whose token is
  persisted (the password is never written anywhere — file-content
  tested); non-interactive runs without credentials fail named.
- **Token expiry**: a 401 while resuming the stored session prompts
  once in a terminal (new token persisted, command continues) and raises
  `SessionExpiredError` with the remedy in scheduled runs. `execute_plan`'s
  401-retry relogin is token-aware (it previously assumed a password).
- **`pushframe logout`**: deletes the stored token (and only
  the token) — email and settings survive, mode stays 0600, idempotent.
- **Preflights**: `google-sync` checks the vault up front
  (remedy: `google-link` + the headless ssh -X recipe); `sync`/`push` fail
  named on a nonexistent source directory BEFORE any network call (an
  empty directory remains a friendly "nothing to do").
- **The traceback-free sweep**: a parametrized test over the
  failure-mode inventory proves every foreseeable mode ends named, with a
  remedy, and never a traceback.

### Changed

- DI contract, now enforced everywhere: a call site NEVER re-authenticates
  an injected Aura (tests, `doctor`, pipelines). Login-failure shapes are
  owned by the session path.

## [5.0.6] — 2026-09-29
- **`pushframe doctor`** — the field write-probe the production regressions
  demanded: one 4×4 test image through the REAL write path (S3 +
  select_asset + batch_update), verify + cleanup, then a GO/NO-GO verdict
  with the 401 body classified. `--no-write` for reads-only. Closes the
  release gap: green tests + green journeys never proved THIS machine can
  write TODAY.

## [5.0.5] — 2026-09-29

### Added

- **`pushframe config`** (v5.1): interactive wizard that asks for
  the email + password (hidden input), **verifies the login against the real
  Aura API before writing anything**, and stores email + session token —
  never the password — in `~/.config/pushframe/config.json` (0600, atomic
  writes, schema-versioned). Subcommands: `show` (effective value + source
  per key, secrets masked, env-shadow warnings), `import FILE` (adopts an
  existing `.env`, skipping what env already provides), `set/get/path`.
  With a stored session, `status` runs with **zero environment variables**
  (resumes the session — no login call, no password traffic; proven by a
  pristine-container journey, `scripts/test-config-journey-container.sh`).
- Headless `google-link` recipe documented (ssh -X); a `--remote-assist`
  mode is a backlog candidate.

### Fixed

- **`google-sync`/`sync`/`push` apply feedback was opaque** (a production
  regression): the progress bar sat silent for minutes at a time — budget
  waits and inter-chunk cooldowns never reached the bar — and failures
  showed a bare `upload FAIL` with no cause. The bar now shows a live
  `pacing Ns — budget refill/cooldown, normal` countdown for every wait,
  names the file on each item, escalates failures WITH their cause plus
  the lockout remedy (401 → stop, wait, `pushframe status`), and the run
  announces the pacing contract up front (long waits are normal after the
  30-request burst; interrupts are safe, confirmed items are kept).
  `execute_plan` gained an `on_error(kind, id, ok, reason)` seam so every
  failure site (upload/reshow/delete, including the 401-retry paths)
  reports its reason live.
- The abort message on the 5-consecutive-failures breaker now states what
  to expect: confirmed items ARE on the frame, the next run recognizes
  them and will not upload them twice, wait ~30 min before retrying.
- **Scoped-trip honesty** (second production regression): `pushframe status`
  staying green does NOT mean writes will work — the anti-abuse trip can
  be scoped to the assets surface (write endpoints AND the
  `asset_for_local_identifier` verify-probe read) while login/frames keep
  answering. The abort message no longer suggests status as an all-clear;
  it prescribes 60+ min from the abort and a single, solitary retry call.
- **"Request Unauthenticated" + logout:true identified as the trip's
  disguise** (fourth production regression, decisive capture): the body arrived
  on a FRESH token immediately after a successful re-login, one item after
  a doctor probe had WRITTEN fine — so Pushd's "Request Unauthenticated"
  here means "we refuse your writes (trip)", not "your token is bad". The
  classifier now pins this exact body to the wait-60+-min verdict and
  warns against a pointless re-login.
- **First-occurrence trip stop**: a write 401 carrying that proven body
  aborts the run IMMEDIATELY (`TripDetectedError`) — no iterating to the
  5-failure backstop, no re-login, no resend (all feed the trip). Budget
  force-reconciled; the message states what is confirmed on the frame and
  that the next run resumes cleanly. (Also fixed en route: TripDetected
  propagates through every chunk-level handler — the generic per-chunk
  attribution branch would otherwise swallow it as ordinary failures.)
- **`google-sync --batch-size N`**: the trip keys on per-batch volume (a
  1-item doctor write passed seconds before a 50-item chunk was refused),
  so an operator can stay under the detection threshold (e.g. 10).
  Forwarded only when supplied — the historical default (50) otherwise
  rules. The anti-trip drill (doctor → wait → batch-size) is documented in
  docs/CLI.md.
- **401 bodies are captured and classified** (third production regression): an
  HTTP 401 exception now carries the server's response body (redacted
  through the same filter as request logs, truncated to 300 chars, also
  debug-logged) — so per-item failure reasons, verify-probe errors and the
  consecutive-failures abort all show WHY the write was refused. The abort
  classifies the body: a silent/generic envelope reads as the anti-abuse
  trip (wait 60+ min, single retry); a body naming the token/session reads
  as a token problem (re-login, retry once, do not wait an hour).

### Changed

- Settings now resolve **at use time** with the precedence
  **environment → config file → default** (previously environment → default
  only, frozen at import time). Every `settings.X` reader keeps working
  unchanged; long-running processes now see updated values. This also makes
  `PUSHFRAME_API_BASE_URL` effective for real — it sat in the settings table
  but `client.py` still read its own frozen constant.
- google-link detects the headless signature ($DISPLAY empty, packages
  otherwise fine) and answers with the ssh -X remedy + the
  copy-the-vault alternative — never a raw playwright X11 traceback.

## [5.0.4] — 2026-09-29

### Added

- google-link zero-config: the dedicated Chrome profile defaults to
  `~/.config/pushframe/chrome-profile` (created on demand); the env var
  becomes an override. A near-miss env name (e.g. a truncated
  `USHFRAME_…`) is called out explicitly instead of looking like "unset".
- google-link preflight: missing prerequisites (playwright package,
  Chrome/Chromium) fail with the exact remedy instead of a traceback
  (`ModuleNotFoundError: playwright` was the whole output before).

### Changed

- `PUSHFRAME_PROBE_CHROME_PROFILE` is no longer required to run
  `google-link`.

### Fixed

- google-link preflight on the uv-tool install path: remedy for a missing
  playwright now matches every install shape (`uv tool install
  'pushframe[google-browser]' --force` for uv tools — `pip install
  --user` targets the wrong interpreter there); stray duplicate quote in
  the message fixed.

## [5.0.3] — 2026-09-29

### Added

- `CHANGELOG.md` — every release now traced in Keep a Changelog format
  (Added / Changed / Deprecated / Fixed / Security), exposed as a
  `Changelog` project URL on PyPI and referenced from the README.
- `arch=amd64` in the documented APT sources entry: silences apt's
  i386 notice on multi-arch machines (the repo is amd64-only).

## [5.0.2] — 2026-09-29

### Fixed

- **PyPI project page** — 5.0.0/5.0.1 shipped no package description: the
  wheel metadata now carries the README (`readme`), a one-line summary with
  the not-affiliated disclaimer, and Homepage/Repository/Issues URLs.
- **Release pipeline, APT job** (CI-only, no code change vs 5.0.1): the
  signing-key fingerprint is derived with gpg instead of a grep over the
  ASCII armor, and the gh-pages orphan commit runs with an explicit git
  identity — first release where all five jobs (check, pypi-test, deb,
  apt, pypi) are green end-to-end.
- **CI actions** — `actions/checkout@v7`, `astral-sh/setup-uv@v10.2.0`
  (Node 24): clears the Node.js 20 deprecation warnings on the runners.

## [5.0.1] — 2026-09-29

### Fixed

- Wheel/sdist metadata: `readme = README.md`, `description`, and
  `project.urls` declared (the 5.0.0 PyPI page rendered empty; versions
  being immutable on PyPI, the fix ships as a new release).

## [5.0.0] — 2026-09-29

The first distribution release — and the first version published outside
git tags. Aligns with the v5.0 milestone (« Distribution & Rename »).

### Added

- **Debian packaging** (`scripts/build-deb.sh`): hermetic `.deb` embedding
  its own CPython 3.14 under `/usr/lib/pushframe/` — no system Python is
  used or modified; lintian-clean (0 errors, 0 warnings); removal leaves
  no residue (bytecode is package-owned, `PYTHONDONTWRITEBYTECODE` at run
  time); verified in clean `ubuntu:26.04` containers.
- **Signed APT repository** at `https://coredmp95.github.io/pushframe/`
  (dedicated no-passphrase GPG key, InRelease/Release.gpg, keyring +
  one-line sources entry), plus container tests proving the full user
  journey: `apt update` signature-clean → `apt install pushframe` →
  working CLI.
- **PyPI distribution** via GitHub Actions **trusted publishing** (OIDC)
  — no PyPI token exists anywhere; TestPyPI rehearsal gates every real
  upload.
- **Release automation** (`release.yml`): pushing a `v*` tag builds the
  wheel/sdist, the `.deb` (attached to the GitHub Release), republishes
  the APT repository, and uploads to PyPI — with a version-consistency
  gate (tag == pyproject == `pushframe.__version__`).
- **Install journeys as tests**: clean-container proofs for all three
  channels (`.deb` file, APT, `uv tool install`).
- `pushframe --version` prints `pushframe <release>` (single-sourced,
  lockstep-guarded by tests and the release gate).

### Changed

- Project renamed **auraframes → pushframe** (module, binary, config):
  the old name collided with an existing PyPI package and is
  trademark-adjacent; config migrates automatically
  (`~/.config/auraframes/` → `~/.config/pushframe/`, non-destructive).
- Environment variables: `PUSHFRAME_*` is primary; `AURA_*` still read
  for one release as a deprecation window.

### Deprecated

- `AURA_*` environment variables (read until 5.x; set `PUSHFRAME_*`).
- `aura-cli` as an installed command: removed in favor of the single
  `pushframe` binary.

### Security

- Repository moved to a standalone repo (not a fork); MIT LICENSE with
  provenance; GitHub security features enabled (secret scanning + push
  protection, Dependabot, CodeQL).

## Pre-distribution history (git tags only, never published to a package index)

Milestone summary — see `.planning/MILESTONES.md` for the full retros.

- **v4.0 — Local Google Photos Album Sync** (phases 16–19, 2026-09):
  `google-link` (dedicated Chrome profile, cookie vault `0600`),
  `google-album` (full walk, exact byte counts), `google-sync`
  (hide-by-default mirror semantics, pruned cache + persistent manifest,
  mirror safety gates); live two-run proof (upload run → zero-upload
  steady state); debt closeout (AWS config out of code, single logger
  per process, transport seam).
- **v3.0 — direct transport rewrite**: `Client` over `httpx` (HTTP/2),
  boto3 S3/SQS upload path, offline test harness (mocket), full offline
  suite; the server-side relay approach was abandoned this milestone.
- **v2.0 — read path hardening**: `status`/`inspect`/`sync`/`push`
  verbs, asset lifecycle states, anti-abuse paced writes, staged
  uploads with cleanup on failure.
- **v1.1 — client transport fixes** (the original author's last tag;
  revived and extended by the current maintainer in 2026).
- **v1.0 — initial upstream release** by zmanowar (2023).
