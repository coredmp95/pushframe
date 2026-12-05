# Understanding pushframe's error messages

Every failure is meant to tell you **what happened** and **what to do next**
— never a raw traceback. This page explains the messages you can meet, by
theme. Two universal reflexes first:

- **Add `--debug` before the subcommand** (`pushframe --debug status`) for
  full request/response logging on stderr, and note that every run writes a
  complete log to `logs/file_{timestamp}.log`.
- **Exit codes:** `0` = success (a dry run and an aborted confirmation both
  count as success); `1` = failure; `2` = usage or ambiguity (bad arguments,
  an album/frame name matching several things).

## Login, session, credentials

| Message | What it means | What to do |
|---|---|---|
| `not authenticated: …` / `Login failed: …` | The stored session is missing or the login was refused | Run `pushframe config` — Enter keeps your stored email; a fresh login refreshes the token |
| `SessionExpiredError` (scheduled runs) | A timed run's stored token expired | Run `pushframe config` once, interactively; the next tick will succeed. Timed runs never prompt by design |
| `pushframe config` says the wizard needs a terminal | You ran the interactive wizard from a script | Use `config set KEY VALUE` / `config import FILE` for non-interactive setup |

## Refused writes (the 401 family)

The service's anti-abuse layer can refuse an account's writes while reads
keep working. Two different flavors, and telling them apart matters:

- **A write fails but an immediate re-run works** (observed on roughly 4 in
  10 runs at some point). Benign: just re-run. Repeating is always safe —
  plans dedupe by content hash and hides are idempotent.
- **Refused writes persist** — `401 Unauthorized` with a
  `Request Unauthenticated` body on a *fresh* token, or an explicit lockout
  message on login. This is the anti-abuse "trip": it is account-wide, and
  **every call that touches it restarts a cooldown clock**. Do not re-login
  in a loop, do not retry. The full recovery protocol (60+ minutes, then the
  24-hour silence rule) is in the README's
  [Troubleshooting](../README.md#troubleshooting) and
  [docs/CLI.md](CLI.md#when-the-anti-abuse-layer-refuses-your-writes).

**Nothing is lost when a write run stops**: only confirmed writes are
remembered, and the next run uploads the remainder exactly once — never
twice.

## Frame and album resolution

| Message | What it means | What to do |
|---|---|---|
| Several candidates, a numbered list, exit `2` | Your `--frame` / album name is a substring matching several things; the tool refuses to guess | Re-run with a more specific substring, or pass the exact id. An exact full name always wins over longer names containing it, so typing the full name resolves it |
| No match, exit `2` | Nothing matched | Check spelling with `pushframe status` (frames) or `pushframe google-album --list` (albums) |

## Google sync (`google-link` / `google-album` / `google-sync`)

| Message | What it means | What to do |
|---|---|---|
| `no Google session vault — run 'pushframe google-link'` | No saved Google session (first run, or it expired) | Run `pushframe google-link` (a visible browser opens; see README for headless servers) |
| `google-link` complains about playwright or Chrome | The one-time browser prerequisites are missing | The message names the exact remedy (install playwright / Chrome/Chromium) |
| `google-album failed:` / `google-sync failed:` / `schedule:` followed by `a photos.app.goo.gl short link carries no album id …` | The album was given as a short link. pushframe does not follow its redirect, so there is no album id. `google-album` and single-album `google-sync` exit 2 before any network call; `schedule add` exits 1 and writes no unit | Use the album name (`pushframe google-album --list` shows them), or open the short link in a browser and use the full `https://photos.google.com/share/…` address it lands on, with its `?key=…` part |
| `album listing is EMPTY … refusing to plan` | The album listing came back empty — indistinguishable from a truncated one, so the mirror **refuses to act** rather than risk hiding everything | Re-run; if it persists, check the album in Google Photos (sharing enabled, not empty) |
| `album listing is NOT exhausted cleanly …` | Same safety gate, truncated case | Re-run — a Google-side glitch never becomes a mass-hide |
| `manifest claims an upload was confirmed … (state drift) for N item(s): …` | The local manifest says the frame holds a photo that the frame no longer reports — usually it was deleted in the Aura app. This run uploads and hides nothing (exit 1); the ids are redacted | The output prints the remedy. A dry-run changes nothing; an `--apply` run (the nightly included) forgets exactly those manifest entries, and the next run re-downloads and re-uploads them |
| `… (unsafe media id)` on a failed download line | Google returned an item id with characters outside `[A-Za-z0-9_-]` (or longer than 255), which is never used as a file name; that item is skipped and the rest of the album proceeds | Nothing to do; report it if it recurs on real albums. `album share token is not a safe directory name` is the same refusal for the cache directory |
| `⚠ N of M photos … would be hidden — over the … mass-hide safety threshold` | The plan hides more than 20 % of the frame's photos, so it demands explicit confirmation | Read the counts; `y` only if that is really what you want |
| `google-sync: pairs a, b all mirror the SAME frame ("…") — two mirroring sources on one frame hide each other's photos …` (5.1.31) | Two configured pairs resolve to the same frame: their runs would fight forever (each hides the other's photos, then re-shows its own — the frame never settles and scheduled runs trip the mass-hide guard). `--all` refuses the whole run before anything executes | The message names the clashing pairs and the exact remedy: `pushframe config pair remove <name>` one of them, or re-point it at another frame — or feed one frame from several sources with `push` (additive) instead |
| `SKIPPED (--scheduled): this plan would hide too many photos …` | Same gate in scheduled mode: the run **skips and logs** instead of proceeding | Run `google-sync` manually, review the plan, apply deliberately |
| `google-sync failed: reading frame assets failed: …` | The frame listing itself failed | Re-run; if persistent, `pushframe status` / `pushframe inspect` to check the account and frame |
| An argparse usage error on a command whose argument is literally `config` or `schedule` (e.g. `google-sync "config" --frame config`) (pre-5.1.25) | The `config` / `schedule` verb word was matched anywhere in the command line, truncating it at the frame name and leaving argparse a dangling option | Fixed in 5.1.25 — the verb is only matched at position one; re-run the same command |
| `Unsupported image format: MPO …` on a few items (pre-5.1.9) | The file is a stereo/3D JPEG container (MPO) | Fixed in 5.1.9+: the first view uploads as plain JPEG. Update pushframe and re-run — the failed items retry automatically |
| `snAcKc carries a null inner payload on HTTP 200 …` | Google answered a page request with an empty envelope. One automatic retry already ran; if it recurs on every run it means the past-the-end request shape Google now answers with null (a listing-size change) — fixed in 5.1.9+; on older versions, update | Update pushframe; if it persists on the latest version, wait a few minutes and re-run |
| `WARNING: Google response format changed: <field> <old> → <new> …` | The wire-format watch compares a privacy-safe structural fingerprint of this run's Google answers with the last run whose listing passed every safety gate: `inner` (top-level shape of the snAcKc page), `cursor` (path:prefix/length-bucket of the continuation cursor, e.g. `structural:AKFE/len128-255`), `item` (slot kinds of the first photo) or `albums` (the shared-album row length bucket) changed. The run still passed every safety gate — this is an early warning, not a failure, and it never changes the exit code. It prints **once per change** (the new value is then stored) | Check <https://github.com/coredmp95/pushframe/releases> for a newer pushframe — Google changed the format underneath it (the 2026-10-14 `AH_…` → `AKFE…` cursor move is the model). `--report ERROR` emails it; the subject reads `ATTENTION — Google response format changed (check for a pushframe update)` at every level |
| `Diagnostics (Google wire shape only — no ids, links or titles):` followed by indented lines | Printed **after** the usual `google-sync failed:` / `google-album failed:` line whenever the Google listing fails (an enumeration error, or the empty / truncated / below-metadata safety gates). `page N: X item(s), cursor <shape>` is one line per snAcKc answer (with a note such as `null payload (retried)`, `tokenless retry` or `failed: http 500`); `fingerprint` is this run's, `last good run` the stored one, `changed since the last good run` what differs; `album metadata: M item(s), listed: L (shortfall tolerance T)` shows the count check behind the below-metadata gate (videos explain a shortfall up to T items). `google-album` prints the same block without the last-good lines. Frame-side failures print no block | Safe to paste into a GitHub issue verbatim — it carries only value kinds, length buckets and at most 4 cursor characters (every line also goes through the token redactor) |
| `note: first "<class>" failure in a row for this sync target — may be a transient Google answer; …` | The first Google-side listing failure of its class (`enumerate:<kind>`, `listing:empty`, `listing:truncated` or `listing:below-metadata`). Nothing on the frame was changed; Google sometimes answers a page short or empty once | Re-run later — the next run retries. A second failure of the same class escalates (next row) |
| `ATTENTION: probable Google protocol change — pushframe likely needs an update: "<class>" failed N runs in a row …` | The same Google listing failure class happened N >= 2 runs in a row for this sync target (manual and scheduled runs share the count; a run whose listing passes the safety gates resets it). A repeating failure is rarely transient — it matches the shape of a Google protocol change. When the fingerprint also differs from the last good run, a `wire fingerprint changed since the last good run: …` line names the field. The mirror itself stays safe: nothing was hidden | Update pushframe (`pip install -U pushframe` / `apt upgrade`); if there is no newer release yet, open an issue with this run's output. The email subject reads `FAILED — probable Google protocol change — pushframe likely needs an update` at every report level |
| `note: Google wire-format state <path> was unreadable (<reason>) — starting fresh; the sync itself is unaffected` / `note: could not save Google wire-format state <path> (<ErrorClass>) — the sync itself is unaffected` | The small wire-state file could not be read (corrupt, hand-edited, wrong version) or written (read-only or missing state dir). The sync is never affected; the watch just starts over | Nothing required. Fix the directory permissions if the save note repeats |


**Wire-format watch state.** One tiny JSON file per sync target records the
last good fingerprint and the consecutive-failure streak: for `--pair` /
`--all` runs `~/.local/state/pushframe/pairs/<pair>/google-wire.json`,
otherwise `~/.local/state/pushframe/google-wire/album-<hash>.json` (a hash of
the album target, so the raw target never appears in a path). The file is
`0600` in `0700` directories and written atomically. A run whose listing
passes the safety gates stores its fingerprint and resets the streak —
whatever happens later on the frame side; frame-side and manifest errors are
never counted. Manual and scheduled runs share the same key. The failure
classes are `enumerate:<kind>` (`http`, `envelope`, `null-payload`, `parse`,
`page-cap`, `session-scalars`, `albums-http`, `album-id`) and
`listing:empty|truncated|below-metadata`. Deleting the file is always safe:
the next run stores silently. None of this changes an exit code, a safety
gate or a retry.

## Writes, budget, pacing

| Message | What it means | What to do |
|---|---|---|
| A run stops mentioning consecutive failures / a lockout, and tells you what is confirmed | The anti-abuse breaker tripped mid-run | Wait 60+ minutes from the stop, then re-run once — it resumes where it stopped. Lowering `--batch-size` (e.g. 10) helps if volume is the trigger |
| The run pauses with a `pacing Ns` countdown | The client-side write budget is refilling — **normal** after the initial burst | Nothing; long waits are by design (interrupts are safe) |
| Budget exhausted / `--max-wait` reached | The configured wait ceiling was hit | Re-run later, or raise `PUSHFRAME_WRITE_BUDGET_MAX_WAIT` |
| A geo guard mismatch | The account country doesn't match the expected one | Set `PUSHFRAME_COUNTRY` (e.g. `FR`) or check the account |
| `waiting for account lock held by job … (pid …, …) since HH:MM — waited … of max …` | Another pushframe write run on the same account is active. Writes are serialized per account, so two jobs never double the write rate or race the budget file | Nothing — this is **normal**. The line repeats every 5 minutes and the run starts the moment the other one ends. Dry-runs, `status`, `inspect` and `doctor` never wait |
| `<verb> failed: account lock still held by … after waiting …` | The safety cap (`PUSHFRAME_ACCOUNT_LOCK_MAX_WAIT`, default 12 h) was hit; the run changed nothing | Follow the message's remedy: inspect or stop the holder (`systemctl --user stop pushframe-<job>.service`), or raise the cap. The lock frees itself when its process exits — never delete the lock file |
| `cannot open the account lock file …` / stderr note `account lock: no account identity …` | The lock file could not be opened (permissions), or the run has no account identity so the lock was skipped | Fix the permissions of `~/.local/state/pushframe/locks`; run `pushframe config` once so the account is known |

## Config & pairs

| Message | What it means | What to do |
|---|---|---|
| `pair add: the pair name is missing — …` / `--album needs a value` / `unknown option "…"` / `… given twice` / `--frame is missing` | The `config pair add` tail is malformed — a dangling flag, a typo (valid ones are listed), a duplicate, or a missing required half of the album→frame mapping. Fixed after the 2026-10-02 audit — these used to crash with a raw traceback, or worse: silently create a pair literally named `--album` | Read the message: it names the exact token; the usage line below shows the full shape |
| `pair add: pair "…" already exists …` | The name is taken (the message shows its album/frame) | `config pair remove <name>` first, or choose another name |
| `pair not added: pair name '…' must be 1-64 ASCII letters, digits, ".", "_" or "-", starting with a letter or digit …` | The pair name becomes a directory (per-pair manifest and cache) and a systemd job argument, so it follows one strict rule | Choose a name like `cadre-venus` |
| `google-sync: pair name '…' must be … This name was not created by `config pair add` (hand-edited config.json?) — remove it with `pushframe config pair remove <name>` …` | A pair in config.json carries an unsafe name (e.g. `../x`); only that pair fails (`[FAILED]` in the `--all` report), the others still run, and no directory is built from it | `pushframe config pair remove '<name>'`, then re-add the pair under a valid name |
| `config set: the key "…" starts with "--" — that looks like a flag, not a key (set takes exactly KEY VALUE)` / the same on the value (`… looks like a flag, not a value …`) | A flag-shaped word reached `config set` — an option misplaced, or the VALUE forgotten. Fixed in 5.1.25 — the word used to be stored as a literal key or value without a word | Count the words: `config set` takes exactly `KEY VALUE`; `pushframe config set --help` lists every key, explained |
| `config set <key>: unexpected "…" — usage: pushframe config set <key> <value>` / `config get: unexpected "…" — usage: pushframe config get <key>` | A stray extra word — exit 2, nothing stored or shown. Fixed in 5.1.25 — extras used to be ignored silently | The command takes exactly KEY VALUE (get: exactly one KEY); drop the extra word |
| `config import: unexpected "…"` / `unknown option "…"` / `--file given twice` / `--file needs a value` | The `config import` tail is malformed — the same strict parser as `pair add` (exit 2, nothing imported). Fixed in 5.1.25 — a dangling `--file` used to fall back to importing `.env` in silence (you thought you imported your file), unknown tokens were ignored, and the first of two `--file` flags won | Read the message; the usage line shows the shape. Bare `pushframe config import` (no flags) still imports `.env` — only a malformed tail is refused |
| `pair remove: unexpected "…" — usage: pushframe config pair remove <name>` | A stray extra word after the pair name — exit 2, nothing removed. Fixed in 5.1.25 — extras were ignored silently | One name per command; `pushframe config pair list` shows what is configured |

## Email reports (`schedule report` / `--report`)

The transport — WHERE reports go — is configured once with
`pushframe schedule report`; WHICH runs email, and how much detail, is
chosen per job at install time with `schedule add … --report LEVEL`
(see Scheduling below).

| Message | What it means | What to do |
|---|---|---|
| `schedule report: unknown option "…" — known ones: --to, --smtp-host, …` / `… given twice` / `… needs a value` / `unexpected "…"` | The configurator tail is malformed — the same ONE strict parser as `schedule add` / `pair add` (exit 2, nothing stored). Fixed in 5.1.25 — `--to --test` used to store the literal `--test` as the recipient (and swallow the trial-send — discovered only when the first email failed), and `--to a --to b` let the second address win without a word | Read the message: it names the exact token, and the full usage reprints below it. `--help` / `-h` / `help` prints that usage from anywhere on the line (a value slot is consumed first, so `--to help` still means the literal address `help`) |
| `schedule report: --show / --test / --disable are exclusive` | Exactly one action per call | Re-run with a single action flag |
| `(subject withheld: redaction failed)` / `(command withheld: redaction failed)` / `(run output withheld: redaction failed)` / `(log tail withheld: redaction failed)` in a report email | Masking secrets failed for that part, so it was left out rather than sent raw. The email is still sent and the run's exit code is unchanged | Read the job log on the machine and report a bug |

## Scheduling

| Message | What it means | What to do |
|---|---|---|
| `schedule: no systemd USER session available … loginctl enable-linger $USER` | The user systemd session isn't available for timers | Run `loginctl enable-linger $USER` once (headless hosts), or log in once on the machine |
| `schedule: job name '…' must be 1-64 ASCII letters, digits, ".", "_" or "-", starting with a letter or digit …` | The job name becomes the unit file name, the log file name and an argv token, so it follows one strict rule (the same as pair names). Nothing was written; `schedule remove` refuses such a name too | Pick a name like `nightly` or `living-room-nightly` |
| `schedule: … contains a control character — unit files are line-based …` | An album, frame, sync dir, `--report-to` or `--at` value holds a newline, tab or other control character, which would break the unit or inject directives. Nothing was written, systemctl was not called | Remove the character from the value (or fix the pair with `config pair remove` and re-add) |
| `schedule: executable path '…' contains "$" …` | systemd never expands variables in the program name, so no escape exists for a `$` in the pushframe path | Reinstall pushframe in a path without `$` (e.g. `uv tool install` into ~/.local/bin) |
| `schedule add: the job name is missing — …` | The job name must come right after `add`, before any `--flag` (`schedule add --pair X` puts the flag in the name slot) | `schedule add nightly --pair X --every 1d` — the usage line below the message shows the shape |
| `schedule add: --FLAG needs a value` / `unknown option "…"` / `… given twice` / `unexpected "…"` | The `schedule add` tail is malformed — a dangling flag, a typo in a flag name (they are listed), a duplicated flag, or a stray word | Read the message: it names the exact token and, for unknown options, lists the valid ones. Fixed in 5.1.22 — these used to crash with a raw traceback (pre-5.1.22) |
| ``schedule list: unexpected "…" — `pushframe schedule list` takes no arguments`` / `schedule remove: unexpected "…" — usage: pushframe schedule remove <job>` | A stray extra word after the single argument these verbs take — exit 2, nothing listed or removed. Fixed in 5.1.25 — extras were ignored silently | `schedule list` takes no arguments; `schedule remove` takes exactly one job name |
| A timer "fails" repeatedly | Read the job log | `~/.local/state/pushframe/<job>.log`; the unit ends on the first failure on purpose — the next tick is the retry |
| `=== run 2026-10-04T00:02:59+02:00 job=nightly pushframe=5.1.26 ===` opens a job log, `=== run end rc=0 elapsed=42s ===` closes it | Every scheduled run stamps its log with its identity (when, which job, which pushframe — 5.1.26) and its outcome (exit code + duration). Every scheduled run closes its block, including a crash (Unreleased): the block then carries `<verb> failed: unexpected …`, a redacted traceback and an `rc=1` footer (`rc=130` when interrupted, with no traceback) | Read `<job>.log` one block per run; `rc=0` = healthy. A crashed block → see the `failed: unexpected` row below. A block with no footer means the process was killed from outside (SIGKILL, SIGTERM, out of memory, power cut): `journalctl --user -u pushframe-<job>` tells the rest |
| `<verb> failed: unexpected <Error>: … (a pushframe bug — redacted traceback below)` | An unexpected error stopped a scheduled or `--report` run (Unreleased); for `google-sync`, nothing past the failure point was applied. The exit code is 1, so the unit is marked failed, and a `--report` run emails it | Open a bug report with the redacted traceback from `<job>.log` or the email (read it before posting), and re-run after updating |
| `  ~ <asset-id> (taken 2020-01-01) — re-show` / `  - <asset-id> (taken <date>)` lines under the plan | 5.1.26: a scheduled delta names WHICH frame assets it touches (the shape the interactive dry-run prints) — a delta is identifiable, not just countable | Check the ids against your expectations; `google-sync --pair <name>` without `--apply` shows the same plan interactively |
| `<job>.log.1` (and `.log.2` … `.log.28`) appearing next to a job log | 5.1.27: past 5 MiB the log slides one generation older at run end, the oldest falling off — the live file stays bounded, weeks of history stay readable. Generations beyond a lowered keep are swept | Nothing — that is the size bound working. `PUSHFRAME_JOB_LOG_KEEP` tunes the depth (a junk value falls back to the default; a rotation failure never fails a run) |
| `schedule: --strict-mirror is for google-sync jobs — a --sync-dir job already mirrors its directory exactly` | `schedule add` got both flags; nothing was written | Drop `--strict-mirror` for a `--sync-dir` job, or schedule the album with `--pair` / `--album` |
| A `--sync-dir` job that never ran, with `unrecognized arguments: --scheduled` in its log (pre-5.1.27) | The unit's ExecStart passed `--scheduled` before the `sync` parser accepted it — every tick died at argparse (exit 2) before any sync | Fixed in 5.1.27 — upgrade and the existing unit works as-is; re-add it (`schedule add --sync-dir …`) to also pick up `--report-tag` (named header + rotation) |
| `⚠ would FAIL to start: unrecognized arguments: --nope — re-add the job …` under a job line in `pushframe status` | The unit's ExecStart uses a flag the CURRENT binary's argparse refuses — the job dies on every tick before doing anything (hand-edited unit, or a unit installed by a mismatched pushframe version). 5.1.27 | Fix the unit or re-add the job; `pushframe --version` against the unit's flags tells you which way the drift goes |

## Anything else

A traceback you can read means a bug —
[open a bug report](https://github.com/coredmp95/pushframe/issues/new?template=bug_report.yml)
with `pushframe --version`, your OS, the exact command and the full output
(never paste passwords, tokens, cookies, or full album share links). Start
with `pushframe status` to confirm the account is healthy, and `pushframe
doctor` before assuming a write problem is yours. Questions that are not
bugs go to [Discussions](https://github.com/coredmp95/pushframe/discussions);
anything that looks like a security problem goes to
[private vulnerability reporting](https://github.com/coredmp95/pushframe/security/advisories/new),
never a public issue (see [SECURITY.md](https://github.com/coredmp95/pushframe/blob/master/SECURITY.md)).
