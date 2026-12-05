"""Sync engine: pure dry-run core (Phase 7) plus the single mutating
execute path (Phase 8, batched in quick task 260708-fyr).

Contains a recursive local-directory scanner + content hasher
(`scan_directory`) and a pure diff function (`compute_plan`) that classifies
a frame's assets into upload / delete / unchanged against local hashes --
both remain pure, no I/O beyond reading local file bytes, no mutation.

`execute_plan()` is this module's ONLY mutating function -- the sole place
that calls select_asset/S3 upload/batch_update (for `to_upload`) and
remove_asset (for `to_delete`). It never references the hard-delete
primitive (the other, non-frame-scoped Asset removal call on `AssetApi`);
the delete loop calls `remove_asset` exclusively (D-06 structural
isolation, grep-verified absent from this module including comments).
Uploads are attempted before any delete (D-09), and a single item's
failure is caught, recorded with its identity, and the loop continues
rather than aborting (D-08), with results reported back as a separated
`ExecutionResult` (D-10).

Both `select_asset` and `batch_update` are native Pushd BATCH endpoints
(the official app sends a whole collection in one `{"assets":[...]}` call
rather than one call per asset -- see
`.planning/debug/resolved/select-asset-401-unauthorized.md`). `execute_plan`
chunks `to_upload`/`to_delete` at `WRITE_BATCH_SIZE` and, per upload chunk,
performs per-file S3 prep (S3 is AWS, not the Pushd anti-abuse surface, so
those uploads stay per-file) followed by exactly ONE `select_asset` call and
ONE `batch_update` call carrying every prepped file in the chunk -- not the
double `select_asset` + per-file round-trip the original single-item flow
used. Per-file attribution is recovered from `batch_update`'s
`successes[].local_identifier`: any prepped file whose local_identifier is
absent from `successes` is attributed a failure. A delete chunk issues one
`remove_asset` call for every asset id in the chunk; since `remove_asset`
returns only a failure COUNT (never per-item), a chunk-level failure
attributes ALL deletes in that chunk (coarser than upload attribution --
documented tradeoff, T-fyr-01).
"""
from __future__ import annotations

import io
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

import httpx
import pillow_heif
from PIL import Image
from loguru import logger

from pushframe.aws.awsclient import is_expired_credentials_error
from pushframe.aws.s3client import get_md5
from pushframe.client import AuraError, AuthenticationError, RateLimitError
from pushframe.models.asset import AssetPartial, AssetPartialId
from pushframe.ratelimit import BudgetExhausted
from pushframe.utils.dt import format_dt_to_aura, get_utc_now

# D-09/FMT-03: without this call, Image.open() on a .heic path raises
# before any UTI lookup could even run -- Pillow has no built-in HEIF
# decoder. Registered here at pushframe.sync import time (not inside
# Aura.__init__) so _prep_upload stays usable, and testable, without
# constructing an Aura instance.
pillow_heif.register_heif_opener()

# Only these extensions are eligible for content-hash diffing (D-02). Phase 6
# confirmed md5_hash is populated for photo assets but null for video assets,
# so videos/non-images are excluded here rather than diffed unsafely.
ELIGIBLE_EXTENSIONS = frozenset({'.jpg', '.jpeg', '.png', '.heic'})

# D-11: maps the DECODED image's real format (Pillow's `image.format`,
# read from the same `Image.open()` call `_prep_upload` already performs
# for dimensions) to the Apple UTI the API expects in `data_uti` -- not
# the filename or its extension. A `.jpg` that is really a PNG is typed
# `public.png`; the bytes decide, the name is no longer a trust anchor.
# Keyed on the exact strings Pillow returns on this installation (verified
# empirically in Phase 11 Plan 04's Task 2, not assumed): 'JPEG', 'PNG',
# 'HEIF'.
#
# D-12: deliberately narrower than any format Pillow/pillow-heif could
# theoretically decode -- exactly JPEG/PNG/HEIF, matching
# ELIGIBLE_EXTENSIONS. WebP was considered and deferred: Google Photos
# does serve WebP in some paths, but shipping it here would be unverified
# write surface before Phase 12 has established what bytes the album
# mechanism actually delivers. An unmapped decoded format -- WebP or
# anything else -- is never given a fallback UTI; `_prep_upload` fails
# closed with a message naming the real decoded format, exactly as an
# unmapped extension did before this table existed.
_DATA_UTI_BY_IMAGE_FORMAT = {
    'JPEG': 'public.jpeg',
    'PNG': 'public.png',
    'HEIF': 'public.heic',
}

# Decoded formats the frame cannot take as-is but whose FIRST frame is a
# faithful still: `_prep_upload` reduces them to that frame re-encoded as
# plain JPEG (`public.jpeg`) -- honest JPEG bytes, so no new write surface and
# no fallback UTI (D-12 intact). The frame is a 2D still display:
#   MPO  stereo/3D JPEG containers (live-proven 2026-10-01, 5.1.10)
#   GIF  Google Photos "animations" and other GIFs (venus 2026-10-20: five of
#        them in one chunk tripped the lockout breaker -- debug session
#        breaker-counts-per-item-errors)
# D-09 is untouched: JPEG/PNG/HEIF pass through byte-exact. A reduced upload's
# md5 differs from the source file's; `ExecutionResult.uploaded_md5_by_path`
# carries the md5 actually sent (gsync persists THAT in its manifest).
_FIRST_FRAME_AS_JPEG_FORMATS = frozenset({'MPO', 'GIF'})

# Seconds to pause before each write network call (select_asset /
# batch_update / remove_asset) so a bulk apply is paced rather than fired as
# a rapid burst. Root cause of the select-asset-401-unauthorized session:
# the Pushd anti-abuse layer trips on burst write volume (a 120-file apply
# fired ~300ms apart, each upload issuing 2x select_asset + 1x batch_update,
# got 401 on every call then escalated to a login lockout) while the
# human-paced phone app is never flagged. Batching (WRITE_BATCH_SIZE) fixes
# the root cause -- call COUNT -- by collapsing ~3N Pushd write calls to ~2
# per chunk; this throttle remains as a second, independent layer of
# defense that paces whatever write calls remain (2 per upload chunk, 1 per
# delete chunk) so even a batched apply is never fired as a rapid burst. It
# is deliberately conservative (a full apply is a rare, batch operation, not
# a latency-sensitive path). Callers can override via `throttle_seconds` (0
# disables) and inject `sleep` for tests.
WRITE_THROTTLE_SECONDS = 0.5

# Maximum number of items (uploads or deletes) batched into a single
# select_asset/batch_update/remove_asset call. The official Aura Android app
# has no observed hard client-side cap and does not appear to chunk at all in
# normal use, but a single call carrying hundreds of assets is untested
# territory -- it could re-trip the anti-abuse layer on payload size/shape
# rather than call volume, or hit an undocumented server-side limit. 50 is a
# conservative chunk size: small enough to stay well within any plausible
# server limit, large enough that the ~3N-to-~2-per-chunk call-count
# reduction is realized in practice. Injectable via `batch_size` so offline
# tests can exercise the chunk-boundary logic with a small size.
WRITE_BATCH_SIZE = 50

# Seconds to pause BETWEEN write chunks (separate from WRITE_THROTTLE_SECONDS,
# which paces individual network calls). This spaces out the per-chunk write
# bursts over the whole apply so the run looks human-paced rather than firing
# every chunk back-to-back -- a third layer of defense on top of batching
# (call count) and the per-call throttle. Motivated live: after the batched
# fix, a first 50-file chunk succeeded but the immediately-following second
# chunk still tripped the anti-abuse layer, consistent with a cumulative
# write-volume-over-time limit, not a per-call one. Realized via the injected
# `sleep` in 1s steps and surfaced through `on_wait` so the CLI can show a
# live countdown instead of a frozen progress bar. Injectable via
# `chunk_delay_seconds` (0 disables). Skipped before the first write chunk.
WRITE_CHUNK_DELAY_SECONDS = 5.0

# Number of write items that must fail in an unbroken run before execute_plan
# aborts the whole batch. Root cause of this session's REOPENED gap: the Pushd
# anti-abuse trip does NOT reliably announce itself with the 429/475 that
# `RateLimitError` catches. The live regression showed it as a plain HTTP 401
# on every write after the 7th succeeded, so execute_plan caught each of the
# 103 post-trip failures per-item (D-08) and kept hammering the throttling
# server ~103 more times instead of backing off. A RUN of consecutive failures
# is the reliable, STATUS-CODE-AGNOSTIC signature of a systemic cut-off, while a
# genuine isolated failure (one bad/expired asset ref, one permissions edge) is
# a single failure surrounded by successes and never reaches the threshold.
# Deliberately counts ANY caught failure of an item that REACHED the write
# surface (plain 401, 5xx, network error, S3 error) rather than sniffing the
# status -- the whole lesson of this session is that the trip cannot be
# recognised from the HTTP status alone. The one exemption is decided by
# `classify_write_failure` below: a failure of the item's OWN content, raised
# before any network call, carries no information about the account and never
# counts (debug session breaker-counts-per-item-errors). This is a BACKSTOP
# below the RateLimitError fast-path: a 429/475 still aborts on its FIRST
# occurrence via its own branch; this catches trips the status code hides. N=5
# balances catching the lockout early (5 wasted calls vs 103) against
# tolerating a small unlucky cluster of independent failures.
MAX_CONSECUTIVE_WRITE_FAILURES = 5


# --- Error-classification seam: per-item vs systemic -----------------------
#
# ONE predicate decides whether a caught item failure feeds the lockout
# breaker above. Root cause of debug session breaker-counts-per-item-errors
# (venus 2026-10-20): `_prep_upload` rejecting GIF bytes locally -- before any
# S3 or Pushd call -- was fed to the status-agnostic run counter, and five
# such items inside one chunk (successes are only credited after the chunk's
# batch_update, so they need not even be adjacent) aborted a 2231-item apply
# with 0 written and the account-lockout advice.
#
#   FAILURE_PER_ITEM  the item's own bytes could not be prepared; nothing was
#                     sent for it. Recorded in `ExecutionResult.upload_skipped`,
#                     reported by name, NEVER increments or resets the run.
#   FAILURE_CREDENTIALS_EXPIRED
#                     the temporary AWS (Cognito) credentials behind S3/SQS
#                     expired (botocore ClientError ExpiredToken & co., see
#                     `pushframe.aws.awsclient.EXPIRED_CREDENTIAL_ERROR_CODES`).
#                     Debug session s3-expiredtoken-long-run (venus
#                     2026-10-21): a budget-paced apply outlived the 1 h
#                     credentials and five expired PutObjects aborted it with
#                     the lockout advice. Remedy is a refresh, never a
#                     back-off: the item is retried ONCE on fresh credentials
#                     and NEVER feeds the breaker; an expiry that survives the
#                     refresh aborts with `AwsCredentialsError` (honest cause).
#   FAILURE_SYSTEMIC  the default for everything else -- anything that touched
#                     the write surface. Feeds the breaker exactly as before.
#
# To add a class: define a FAILURE_<NAME> constant, append a
# `(predicate, FAILURE_<NAME>)` row to `_FAILURE_RULES` (first match wins;
# no match = systemic), and handle the new class at the call site(s) in
# `execute_plan` that consult `classify_write_failure` -- the per-file prep
# loop of the upload chunk (the only place an exception is attributable to
# ONE item) and the chunk's best-effort SQS poll.
FAILURE_PER_ITEM = 'per-item'
FAILURE_CREDENTIALS_EXPIRED = 'credentials-expired'
FAILURE_SYSTEMIC = 'systemic'


class ItemContentError(ValueError):
    """The item's OWN bytes cannot be uploaded: an unsupported decoded
    format, or bytes Pillow cannot decode/re-encode (zero-byte, truncated,
    not an image, decompression bomb). Raised by `_prep_upload` strictly
    BEFORE any network call, so it says nothing about the account or the
    write surface -- `classify_write_failure` makes it `FAILURE_PER_ITEM`.

    A `ValueError` subclass so callers that matched the pre-existing
    `ValueError('Unsupported image format: ...')` keep working."""


_FAILURE_RULES: tuple = (
    (lambda exc: isinstance(exc, ItemContentError), FAILURE_PER_ITEM),
    (is_expired_credentials_error, FAILURE_CREDENTIALS_EXPIRED),
)


def classify_write_failure(exc: BaseException) -> str:
    """Classify a caught item failure for the lockout breaker: returns the
    class of the first matching `_FAILURE_RULES` row, `FAILURE_SYSTEMIC`
    when none matches (the conservative default -- an unknown failure keeps
    feeding the breaker)."""
    for matches, failure_class in _FAILURE_RULES:
        if matches(exc):
            return failure_class
    return FAILURE_SYSTEMIC


# Cost (in write-budget tokens) of the ONE re-login `execute_plan`'s 401
# retry performs per run (REL-01..04, D-06). Reads demonstrably kept
# working throughout the v2.0 write lockouts, so the verify probe this
# retry runs before re-sending anything is free -- but the LOGIN endpoint
# is on the anti-abuse surface too, and the v2.0 incident escalated from
# write 401s into a login lockout (see
# `.planning/debug/resolved/select-asset-401-unauthorized.md`), so the
# re-login is charged like any other write rather than treated as free
# housekeeping.
RETRY_RELOGIN_REQUEST_COST = 1


def _is_http_401(exc: BaseException) -> bool:
    """True only when `exc` is an `httpx.HTTPStatusError` whose response
    carries HTTP 401 -- the plain-401 form of a write's anti-abuse trip
    (REL-01/REL-04, D-01/D-02). Any other status or exception type is not
    eligible for the verify-then-retry path below."""
    return isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 401


def _probe_landed(asset_probe, local_identifiers: list[str]) -> tuple[set, set, dict]:
    """Verify, per item, whether a local_identifier from a 401'd write chunk
    actually landed server-side BEFORE the retry re-sends anything (REL-02,
    D-01).

    Classification is deliberately asymmetric (PITFALLS.md Pitfall 4): the
    probe returning normally means the item is `landed`; the probe raising
    an `httpx.HTTPStatusError` with status 404 means it is genuinely
    `absent`; ANY other raised exception (a different status, a network
    error, a malformed response) is `inconclusive` and is NEVER treated as
    absent -- re-sending on an ambiguous probe is exactly how the 58 stuck
    placeholder rows this phase is separately reconciling were created.

    :param asset_probe: Callable `(local_identifier: str) -> Any` -- the
        already-existing read endpoint (`AssetApi.get_asset_by_local_identifier`
        by default). Its return value is discarded; only whether it raises
        (and how) is examined.
    :return: `(landed, absent, inconclusive)` -- `landed`/`absent` are sets
        of local_identifier strings; `inconclusive` maps a local_identifier
        to the `str()` of the exception that made its probe ambiguous.
    """
    landed: set = set()
    absent: set = set()
    inconclusive: dict = {}
    for local_identifier in local_identifiers:
        try:
            asset_probe(local_identifier)
            landed.add(local_identifier)
        except httpx.HTTPStatusError as e:
            if e.response.status_code == 404:
                absent.add(local_identifier)
            else:
                inconclusive[local_identifier] = str(e)
        except Exception as e:
            inconclusive[local_identifier] = str(e)
    return landed, absent, inconclusive


def _is_write_trip_body(last_error: str) -> bool:
    """The PROVEN trip signature (venus 2026-09-29): a 401 whose captured
    body is {"error": true, "message": "Request Unauthenticated",
    "logout": true} — arrived on a FRESH token, one request after a doctor
    probe wrote fine. Pushd refuses writes under this disguise; a re-login
    is noise and retrying feeds the trip. One occurrence = stop the run."""
    low = (last_error or '').lower()
    return 'request unauthenticated' in low and '"logout": true' in low


class TripDetectedError(AuraError):
    """Raised on the FIRST write 401 whose captured body matches the proven
    anti-abuse trip signature. Deliberately NOT a ConsecutiveWriteFailure:
    waiting for 5 consecutive failures iterates 4 pointless refusals at the
    account's expense when the trip is already certain. Carries the same
    partial result so callers report what (if anything) succeeded."""

    def __init__(self, last_error: str, result: "ExecutionResult"):
        self.last_error = last_error
        self.result = result
        super().__init__(
            f'Write refused with the trip\'s signature on the FIRST '
            f'occurrence — stopping immediately (no retry, no re-login): '
            f'{last_error}')


def _classify_auth_failure(last_error: str) -> str | None:
    """Phase 23.5 discriminator: given the last 401 error string (which — see
    Client._raise_for_status_with_body — now carries the server's response
    body), classify the failure for the operator.

    Returns a short verdict for the abort message, or None when the body is
    absent/uninformative (older servers, HTML errors).

    Heuristic, honestly labeled as such: an EMPTY body / generic envelope
    reads as the silent plain-401 form of the anti-abuse trip (observed on
    venus), a body naming the session/token/auth reads as a token problem.
    """
    low = (last_error or '').lower()
    if 'server body:' not in low:
        return None
    body = low.split('server body:', 1)[1].strip()
    if '"logout": true' in body or 'request unauthenticated' in body:
        # VENUS 2026-09-29, decisive capture: this exact body arrived with a
        # FRESH token (the retry's re-login had just succeeded) and reads
        # 1-request-after a doctor probe that WROTE fine. It is the anti-abuse
        # trip's disguise — 'Request Unauthenticated' + logout:true means "we
        # are refusing your writes", not "your token is bad". A re-login right
        # now feeds the trip; only waiting defuses it.
        return ('"Request Unauthenticated" + logout:true arrived on a FRESH '
                'token — this is the anti-abuse trip refusing writes, NOT a '
                'token problem: do NOT re-login and do NOT retry now; wait '
                '60+ min, then `pushframe doctor --no-write`… no — doctor '
                'writes too; wait 60+ min and probe with `pushframe doctor` '
                'again before any sync')
    if any(w in body for w in ('token', 'session', 'auth', 'credential',
                               'login', 'x-token')):
        return ('the server body names the token/session — this looks like a '
                'TOKEN problem, not anti-abuse: `pushframe status` to re-login, '
                'then retry once; do NOT wait an hour on a token problem')
    return ('the 401 body carries no auth complaint (empty/generic envelope) '
            '— consistent with the silent anti-abuse trip: wait 60+ min from '
            'the abort and retry once')


class AwsCredentialsError(AuraError):
    """Raised by `execute_plan` when the temporary AWS (Cognito) credentials
    behind the S3 upload expired and could NOT be renewed: the refresh itself
    failed, the injected client cannot refresh, or the retry on fresh
    credentials was still refused (clock skew is then the usual suspect).

    Debug session s3-expiredtoken-long-run: deliberately NOT a
    `ConsecutiveWriteFailureError` -- an expired AWS key says nothing about
    the Pushd account, so it never feeds the lockout breaker, never
    force-reconciles the write budget, and its message carries the real
    cause instead of the "wait 60+ min" advice. Carries the partial `result`
    (like `TripDetectedError`) so callers report what was confirmed first.
    """

    def __init__(self, last_error: str, result: "ExecutionResult", *,
                 refreshed: bool, refresh_error: str | None = None):
        self.last_error = last_error
        self.result = result
        self.refreshed = refreshed
        if refresh_error is not None:
            why = f'renewing them failed: {refresh_error}'
        elif refreshed:
            why = ('they WERE renewed and the retry was still refused -- check '
                   'this machine\'s clock (`timedatectl`): fresh credentials '
                   'refused as expired means clock skew')
        else:
            why = 'this AWS client cannot renew them'
        super().__init__(
            f'AWS upload credentials (Cognito temporary keys) expired and could '
            f'not be renewed -- {why}. The Pushd account is fine: no write was '
            f'refused and there is nothing to wait out -- fix the cause and '
            f're-run (items already confirmed are kept). Last error: {last_error}')


class ConsecutiveWriteFailureError(AuraError):
    """Raised by `execute_plan` when `max_consecutive_failures` write items
    fail in an unbroken run -- the signature of an account lockout / systemic
    cut-off that did NOT announce itself with a 429/475 (`RateLimitError`),
    e.g. the plain-HTTP-401 form of the Pushd anti-abuse trip seen in the
    select-asset-401-unauthorized session's live regression.

    Distinct from `RateLimitError` so the CLI surfaces a separate "run of
    failures -- probable lockout, stop and investigate" message rather than the
    throttle-specific Retry-After wording. Carries the run length (`count`), the
    last per-item error string (`last_error`), and the partial `ExecutionResult`
    accumulated before the abort (`result`) so the caller can report what
    succeeded first.
    """

    def __init__(self, count: int, last_error: str, result: "ExecutionResult"):
        self.count = count
        self.last_error = last_error
        self.result = result
        super().__init__(
            f'Aborted after {count} consecutive write failures -- this is the '
            f'signature of an account lockout or a systemic cut-off (the Pushd '
            f'anti-abuse trip can surface as a run of plain HTTP 401s with no '
            f'Retry-After), not isolated per-item errors. Stop and investigate '
            f'before retrying; continued calls may extend a lockout. '
            f'Last error: {last_error}'
        )


@dataclass
class ScanResult:
    local_hashes: dict[str, list[Path]]
    skipped_non_image: int


def scan_directory(root: Path) -> ScanResult:
    """Recursively walk `root` (D-01) and content-hash every eligible image
    file, grouping local paths by base64-MD5 hash (D-05: byte-identical
    files collapse to one hash key/logical want).

    Non-eligible files (videos, dotfiles, arbitrary junk) are counted in
    `skipped_non_image` and never error (D-02, D-03). `Path.rglob` does not
    recurse into symlinked directories, and symlinks are excluded
    explicitly below (in addition to the `is_file()` check) -- bounding
    traversal to real files under the user's own directory (T-07-01,
    WR-01: a symlink to a file directly inside the scanned root would
    otherwise still be matched by `rglob('*')` and `is_file()` follows the
    symlink, silently reading and hashing content from outside `root`).

    Raises `NotADirectoryError` if `root` does not exist or is not a
    directory (CR-01): `Path.rglob` silently yields nothing for a missing
    or non-directory path, which would otherwise be indistinguishable from
    a genuinely empty directory and produce a misleading "delete everything"
    plan downstream.
    """
    if not root.is_dir():
        raise NotADirectoryError(f'{root} is not an existing directory')

    local_hashes: dict[str, list[Path]] = {}
    skipped_non_image = 0

    for p in root.rglob('*'):
        if p.is_symlink() or not p.is_file():
            continue

        if p.suffix.lower() not in ELIGIBLE_EXTENSIONS:
            skipped_non_image += 1
            continue

        data = p.read_bytes()
        h = get_md5(data)
        local_hashes.setdefault(h, []).append(p)

    return ScanResult(local_hashes, skipped_non_image)


@dataclass
class SyncPlan:
    to_upload: list[Path] = field(default_factory=list)
    # Mode-agnostic REMOVAL-CANDIDATE list (D-07): frame assets no longer
    # wanted locally. It deliberately keeps the name `to_delete` -- which
    # primitive actually acts on it (hide vs. hard delete) is the executor's
    # choice, not the diff's.
    to_delete: list = field(default_factory=list)
    # Frame assets that ARE wanted locally but are currently hidden on the
    # frame -- the re-show candidates (D-05).
    to_reshow: list = field(default_factory=list)
    unchanged: int = 0
    # Frame assets no longer wanted locally that are ALREADY hidden: nothing
    # left to do, so they must never re-enter to_delete on later runs (D-06).
    already_hidden: int = 0
    skipped_non_image: int = 0
    frame_no_hash: int = 0
    # Visible frame assets with no content hash: the mirror cannot match them
    # to the album, so it never touches them -- and the report must say so.
    unmanaged_visible: list = field(default_factory=list)
    # google-sync only (set by gsync.run_google_sync_plan, never by
    # compute_plan): visible hash-bearing frame photos the album does not
    # demand and the manifest does not track for this album, left as-is.
    untracked_visible: list = field(default_factory=list)


def compute_plan(local_hashes: dict[str, list[Path]], frame_assets: list, skipped_non_image: int = 0) -> SyncPlan:
    """Diff local content hashes against a frame's assets (SYNC-01).

    Pure function -- no I/O, no network, no mutation of its inputs --
    mirroring `resolve_frame`'s pure dataclass-result shape. There is
    deliberately no execute/mutating counterpart here; the dry-run
    guarantee is structural.

    Local duplicates (per `scan_directory`'s dedup) already collapse to one
    logical want per hash (D-05), so each unique hash demands exactly one
    frame copy. Frame-side assets are matched count-for-count against that
    demand (D-06 multiset asymmetry): surplus frame copies beyond local
    demand become delete candidates, they are NOT deduped as a group.
    Hashless frame assets (e.g. videos) are excluded from both unchanged
    and delete, and counted separately in `frame_no_hash`.

    Every hash-bearing frame asset is classified two ways at once -- whether
    the local directory still wants it, and whether it is currently visible on
    the frame (`asset.selected`, which `FrameApi.get_assets` joins from
    `asset_settings` so it means THIS FRAME's visibility):

    | local     | visible | outcome                                  |
    |-----------|---------|------------------------------------------|
    | present   | hidden  | `to_reshow` -- bring it back (D-05)      |
    | present   | visible | `unchanged`                              |
    | gone      | visible | `to_delete` -- removal candidate         |
    | gone      | hidden  | `already_hidden` -- no-op (D-06)         |

    A hidden asset consumes local demand exactly like a visible one, so a
    photo that is merely hidden is re-shown rather than uploaded a second
    time (D-06).

    This function stays PURE and MODE-AGNOSTIC: it never consults the removal
    mode. It reports what each asset's state *is*; choosing hide-vs-delete for
    `to_delete` belongs to the executor. Hashless frame assets are only
    counted (`frame_no_hash`); the VISIBLE ones are also listed in
    `unmanaged_visible` so the caller can report them -- never hidden.
    """
    demand = {h: 1 for h in local_hashes}
    to_delete: list = []
    to_reshow: list = []
    unchanged = 0
    already_hidden = 0
    frame_no_hash = 0
    unmanaged_visible: list = []
    consumed: set = set()  # id() of assets whose demand was already satisfied

    # Pass 1 -- satisfy each hash's demand preferring VISIBLE copies, so a
    # hash with duplicate frame copies settles stably (2026-10-01 live case:
    # two frame copies of one md5, one visible + one hidden, used to
    # oscillate hide/re-show forever — visible→unchanged + hidden→re-show
    # on one pass, then two visibles → hide on the next, and back). The
    # demand-first-visible pass leaves the hidden duplicate as already_hidden
    # (stable no-op) instead of a re-show that the next run would undo.
    for asset in frame_assets:
        if asset.md5_hash and demand.get(asset.md5_hash, 0) > 0 and asset.selected:
            demand[asset.md5_hash] -= 1
            unchanged += 1
            consumed.add(id(asset))
    # Pass 2 -- remaining demand goes to hidden copies (re-show); a hash with
    # NO visible copy needs its hidden copy back.
    for asset in frame_assets:
        if (asset.md5_hash and demand.get(asset.md5_hash, 0) > 0
                and not asset.selected):
            demand[asset.md5_hash] -= 1
            to_reshow.append(asset)
            consumed.add(id(asset))

    for asset in frame_assets:
        if not asset.md5_hash:
            frame_no_hash += 1
            if asset.selected:
                unmanaged_visible.append(asset)
            continue

        if id(asset) in consumed:
            continue  # already classified in pass 1 or 2

        if demand.get(asset.md5_hash, 0) > 0:
            # Wanted locally. Consume the demand either way (D-06 dedup) --
            # a hidden copy still counts as present, so it is never
            # re-uploaded, only re-shown.
            demand[asset.md5_hash] -= 1
            if asset.selected:
                unchanged += 1
            else:
                to_reshow.append(asset)
        else:
            # No longer wanted locally. Already hidden means there is nothing
            # left to do; re-listing it would re-issue the same hide forever.
            # A still-wanted duplicate (its demand was already consumed in
            # pass 1 or 2) is in the same no-op boat: hiding a copy of
            # content the mirror WANTS would just force a re-show next run
            # (the 2026-10-01 oscillation). Both land in already_hidden.
            if asset.selected:
                to_delete.append(asset)
            else:
                already_hidden += 1

    to_upload = [local_hashes[h][0] for h, remaining in demand.items() if remaining > 0]

    return SyncPlan(
        to_upload=to_upload,
        to_delete=to_delete,
        to_reshow=to_reshow,
        unchanged=unchanged,
        already_hidden=already_hidden,
        skipped_non_image=skipped_non_image,
        frame_no_hash=frame_no_hash,
        unmanaged_visible=unmanaged_visible,
    )


@dataclass
class ExecutionResult:
    upload_succeeded: int = 0
    delete_succeeded: int = 0
    reshow_succeeded: int = 0
    upload_failures: list = field(default_factory=list)  # list[tuple[Path, str]]
    delete_failures: list = field(default_factory=list)  # list[tuple[str, str]]
    reshow_failures: list = field(default_factory=list)  # list[tuple[str, str]]
    # FAILURE_PER_ITEM uploads (see `classify_write_failure`): the item's own
    # content could not be prepared, nothing was sent for it, and it never
    # fed the lockout breaker. Disjoint from `upload_failures` (which keeps
    # meaning "a write was attempted and failed"); list[tuple[Path, str]].
    upload_skipped: list = field(default_factory=list)
    # REL-01/REL-03/D-08 visibility counters for the 401 verify-then-retry
    # path -- both default to 0 so every existing caller/test is unaffected.
    chunks_retried: int = 0
    items_already_landed: int = 0
    # Reactive AWS credential renewals this run performed after an S3/SQS
    # call came back FAILURE_CREDENTIALS_EXPIRED (s3-expiredtoken-long-run).
    # The clients also refresh PROACTIVELY before expiry; those are not
    # counted here. Defaults to 0 so every existing caller is unaffected.
    credential_refreshes: int = 0
    # For confirmed uploads: source path -> the md5 of the bytes ACTUALLY
    # sent to S3. Equal to the file's own md5 for passthrough uploads, but
    # NOT for reduced containers (an MPO uploads its first frame re-encoded
    # as JPEG) -- callers persisting "these bytes live on the frame" state
    # must key on this, not on the source file's md5.
    uploaded_md5_by_path: dict = field(default_factory=dict)


# The three tiers of "this photo is no longer wanted locally" (D-01/D-03).
# execute_plan applies exactly ONE of these per run, chosen by `removal_mode`,
# so the destructive primitive is unreachable unless a caller names it:
#
#   hide        exclude_asset  reversible, non-destructive -- the DEFAULT
#   delete      remove_asset   disassociates from this frame only
#   hard_delete delete_asset   irreversible, destroys the asset account-wide
#
# `hide` and `delete` are native batch endpoints (one request per chunk);
# `hard_delete` is asset-scoped with no batch form, hence the per-asset loop
# -- which is also why it is charged the budget per asset (Pitfall 3).
_REMOVAL_PRIMITIVE = {
    'hide': lambda aura, frame_id, assets: aura.frame_api.exclude_asset(
        frame_id, [AssetPartialId(id=asset.id) for asset in assets]),
    'delete': lambda aura, frame_id, assets: aura.frame_api.remove_asset(
        frame_id, [AssetPartialId(id=asset.id) for asset in assets]),
    'hard_delete': lambda aura, frame_id, assets: [
        aura.asset_api.delete_asset(asset) for asset in assets],
}

# Requests a removal chunk actually costs, per mode -- batch endpoints are one
# call regardless of chunk size; hard_delete is one call per asset.
_REMOVAL_REQUEST_COST = {
    'hide': lambda chunk: 1,
    'delete': lambda chunk: 1,
    'hard_delete': lambda chunk: len(chunk),
}


def _chunked(items: list, size: int):
    """Yield successive `size`-length slices of `items` (the final slice may
    be shorter). `size` is expected to be a positive int (`WRITE_BATCH_SIZE`
    or an injected override); a chunk boundary is where the Pushd write-call
    count collapses from ~3N to ~2 per chunk."""
    for i in range(0, len(items), size):
        yield items[i:i + size]


def _prep_upload(path: Path, s3_client) -> AssetPartial:
    """Per-file S3 prep phase for a single new local file: decode the image
    once to read both its dimensions and its real format (D-11), resolve
    the Apple UTI from that decoded format -- not the filename -- upload
    the bytes to S3, and build the `AssetPartial` that will be sent in
    the chunk's batched `batch_update` call. Because the UTI comes from the
    decoded bytes rather than the extension, a `.jpg` that is really a PNG
    can no longer be mislabeled server-side; the bytes decide. Raises
    (fails closed) if the decoded format is unmapped, `Image.open` fails,
    or the S3 upload fails -- the caller catches this per file so one bad
    file never blocks the rest of the chunk.

    MPO files (Multi-Picture Object -- the stereo/3D JPEG containers some
    cameras and phones produce, live-proven 2026-10-01 on two Google Photos
    items) and GIFs (venus 2026-10-20) are reduced to their FIRST frame
    re-encoded as plain JPEG (`_FIRST_FRAME_AS_JPEG_FORMATS`): the frame is a
    2D display, and the first view is the primary one. The upload then
    carries honest JPEG bytes and the `public.jpeg` UTI.

    Every failure of the LOCAL phase (decode, format check, reduction, file
    read) is raised as `ItemContentError` -- nothing has touched the network
    yet, so it must never feed the lockout breaker (`classify_write_failure`).
    The S3 upload's own errors propagate unwrapped: they are write-surface
    failures and stay systemic.
    """
    local_identifier = str(uuid.uuid4())
    try:
        with Image.open(path) as image:
            width, height = image.size
            data_uti = _DATA_UTI_BY_IMAGE_FORMAT.get(image.format)
            if image.format in _FIRST_FRAME_AS_JPEG_FORMATS:
                image.seek(0)
                buf = io.BytesIO()
                image.convert('RGB').save(buf, 'JPEG', quality=95)
                payload = buf.getvalue()
                data_uti = 'public.jpeg'
            elif data_uti is None:
                raise ItemContentError(
                    f'Unsupported image format: {image.format} ({path.name})')
            else:
                payload = path.read_bytes()
    except ItemContentError:
        raise
    except Exception as e:
        raise ItemContentError(
            f'Unreadable image ({path.name}): {type(e).__name__}: {e}') from e

    filename, md5 = s3_client.upload_file(payload, path.suffix)

    return local_identifier, AssetPartial(
        local_identifier=local_identifier,
        file_name=filename,
        md5_hash=md5,
        height=height,
        width=width,
        taken_at=format_dt_to_aura(get_utc_now()),
        data_uti=data_uti,
        selected=True,
        upload_priority=0,
    )


def execute_plan(plan: SyncPlan, aura, frame_id: str, *, s3_client, sqs_client,
                 throttle_seconds: float = WRITE_THROTTLE_SECONDS, sleep=time.sleep,
                 max_consecutive_failures: int = MAX_CONSECUTIVE_WRITE_FAILURES,
                 progress=lambda *args: None,
                 on_error=lambda *args: None,
                 batch_size: int = WRITE_BATCH_SIZE,
                 chunk_delay_seconds: float = WRITE_CHUNK_DELAY_SECONDS,
                 on_wait=lambda *args: None,
                 on_poll=lambda *args: None,
                 budget=None, geo_check=None, wait_on_budget: bool = True,
                 max_wait_seconds: float = 3600.0, clock=get_utc_now,
                 removal_mode: str = 'hide',
                 relogin=None, asset_probe=None,
                 retry_on_auth_401: bool = True) -> ExecutionResult:
    """Execute a `SyncPlan` against a live frame -- the module's only
    mutating entry point (D-06/D-08/D-09/D-10), batched (quick task
    260708-fyr) to collapse ~3N Pushd write calls to ~2 per chunk.

    `plan.to_upload` is processed in sorted-path chunks of up to
    `batch_size`: each chunk performs per-file S3 uploads (S3 is AWS, not
    the Pushd anti-abuse surface, so those stay per-file and precede the
    chunk's batched writes), then exactly ONE `select_asset` call and ONE
    `batch_update` call carrying every successfully-prepped file in the
    chunk. Per-file attribution is recovered from `batch_update`'s
    `successes[].local_identifier`: a prepped file's local_identifier
    absent from `successes` is recorded as a per-file failure. `plan.to_delete`
    is processed in chunks the same way, issuing one `remove_asset` call per
    chunk; since `remove_asset` returns only a failure COUNT (never
    per-item), a chunk-level failure attributes ALL deletes in that chunk
    (coarser than upload attribution -- documented tradeoff, T-fyr-01). All
    uploads are attempted before any delete is attempted (D-09) -- on
    interruption mid-run this leaves the safer partial state (content added,
    nothing removed).

    Work runs least-destructive-first: uploads, then re-shows, then removals.
    The re-show loop calls `select_asset` on `plan.to_reshow` and ALWAYS runs,
    whatever `removal_mode` is -- bringing back a photo the user restored
    locally is not a removal concern (D-05).

    The removal loop applies exactly ONE primitive, chosen by `removal_mode`
    from `_REMOVAL_PRIMITIVE` (D-01/D-03). It defaults to `'hide'`, so the
    destructive tiers are unreachable unless a caller names one.

    `s3_client`/`sqs_client` are injected by the caller (never constructed
    in this module) so this function is offline-testable with fakes --
    no AWS client construction call appears here at all.

    :param removal_mode: Which primitive acts on `plan.to_delete` -- `'hide'`
        (default, reversible `exclude_asset`), `'delete'` (`remove_asset`,
        frame-scoped) or `'hard_delete'` (`delete_asset`, irreversible and
        account-wide). Preservation is the default because a mistaken sync
        must never destroy photos (D-01/D-03).
    :param plan: The `SyncPlan` (from `compute_plan`) to execute.
    :param aura: An authenticated `Aura` instance.
    :param frame_id: The frame to upload to / delete from.
    :param s3_client: An object providing `upload_file(data, extension) -> (filename, md5)`,
        optionally `refresh_credentials()` (the real `S3Client` has it): an
        upload failing with expired AWS credentials (`FAILURE_CREDENTIALS_EXPIRED`)
        triggers ONE refresh and ONE retry of that item -- never the breaker.
    :param sqs_client: An object providing `get_queue_url(frame_id)` and `receive_message(...)`
        (optionally `refresh_credentials()`). The per-chunk poll is best-effort:
        any error there is logged and ignored -- it never gates the chunk --
        and an expiry there refreshes the SQS credentials for the next poll.
    :param throttle_seconds: Seconds to pause before each write network call
        so a bulk apply is paced rather than fired as a burst -- a second,
        independent layer of defense on top of batching itself (root-cause
        mitigation for the select-asset-401-unauthorized session). 0 disables.
    :param sleep: The sleep function to call (injectable for offline tests
        so they pace-check without real delays).
    :param max_consecutive_failures: Abort the whole batch once this many
        write items fail in an unbroken run (reset on any success) -- the
        backstop for an anti-abuse trip that surfaces as plain HTTP 401s
        rather than the 429/475 `RateLimitError` catches (see
        `MAX_CONSECUTIVE_WRITE_FAILURES`). Status-code agnostic: any caught
        failure of an item that reached the write surface counts; a
        `FAILURE_PER_ITEM` content failure (`classify_write_failure`) never
        does -- it lands in `result.upload_skipped` and neither increments
        nor resets the run. 0 disables the backstop entirely
        (restoring the pure unbounded per-item D-08 behaviour).
    :param progress: Optional reporter called exactly once per RESOLVED
        item -- an upload from `plan.to_upload` or a delete from
        `plan.to_delete` -- as `progress(kind, identifier, ok)`, where
        `kind` is `'upload'` or `'delete'`, `identifier` is the `Path` for
        an upload or the asset id string for a delete, and `ok` is True on
        success / False on a caught per-item failure. Deliberately NOT
        called on the `RateLimitError` abort path below -- that item never
        resolves, the whole batch stops there, so the number of reporter
        calls always equals the number of attempted-and-resolved items.
        Defaults to a no-op so offline tests and any caller that doesn't
        care about live feedback are unaffected.
    :param batch_size: Maximum number of items batched into a single
        select_asset/batch_update/remove_asset call (see
        `WRITE_BATCH_SIZE`). Injectable so offline tests can exercise the
        chunk-boundary logic with a small size.
    :param chunk_delay_seconds: Seconds to pause BETWEEN write chunks (see
        `WRITE_CHUNK_DELAY_SECONDS`) -- distinct from `throttle_seconds`
        (which paces individual calls). Skipped before the first write chunk
        of the run; applied before every subsequent chunk (uploads then
        deletes are paced as one sequence). Realized via `sleep` in 1s steps.
        0 disables. Injectable for offline tests.
    :param on_wait: Optional callback invoked once per second during an
        inter-chunk pause as `on_wait(remaining_seconds)`, so a CLI can render
        a live countdown instead of a frozen bar. Defaults to a no-op.
    :param budget: Optional `pushframe.ratelimit.WriteBudget` (Phase 09,
        ANTI-03/04) gating each write chunk with a client-side token-bucket
        request budget -- a proactive defense making the anti-abuse
        write-lockout structurally hard to hit. When `None` (the default),
        every budget-related touch point below is skipped entirely: this is
        a true byte-for-byte no-op, matching this function's pre-Phase-09
        behavior exactly.
    :param geo_check: Optional zero-arg callable (Phase 09, ANTI-03) invoked
        exactly once, before any write (including for a delete-only plan),
        raising `pushframe.ratelimit.GeoMismatchError` on a VPN/exit-IP
        country mismatch. When `None` (the default), skipped entirely.
    :param wait_on_budget: Forwarded to `budget.acquire(..., wait=...)` --
        when True (the default), a chunk waits for enough tokens to refill
        rather than raising `BudgetExhausted` immediately. Ignored when
        `budget` is `None`.
    :param max_wait_seconds: Forwarded to `budget.acquire(..., max_wait=...)`
        -- the longest a chunk will wait for tokens before raising
        `BudgetExhausted` anyway (default 3600s/1hr). Ignored when `budget`
        is `None`.
    :param clock: Zero-arg function returning the current instant (Phase 09),
        injected so tests can control time deterministically -- mirrors the
        `sleep` seam. Its return VALUE is passed as `budget.acquire(...,
        now=clock())` and `budget.reconcile_tripped(clock())`; defaults to
        `pushframe.utils.dt.get_utc_now`. Only ever called when `budget` is
        not `None` (or `geo_check`, which never touches `clock`).
    :param relogin: Zero-arg callable invoked at most ONCE per run (REL-01/
        REL-04, D-02/D-04) when a write chunk's first attempt returns HTTP
        401 -- the re-login is this function's auth-vs-anti-abuse
        discriminator: if it raises, the 401 is a genuine authentication
        failure (`AuthenticationError` propagates, the run aborts); if it
        succeeds, the original 401 was the anti-abuse trip, not auth, and
        the chunk's items are verified then selectively re-sent. Defaults
        to `aura.login` when `None`, so this is live behaviour by default
        and an injectable seam for offline tests.
    :param asset_probe: Callable `(local_identifier: str) -> Any` used by
        the retry's verify step (REL-02, D-01) to check whether an item
        already landed before re-sending it. Defaults to
        `aura.asset_api.get_asset_by_local_identifier` when `None`. Never
        charged against `budget` (D-06) -- it is a read.
    :param retry_on_auth_401: Kill switch (T-11-03) for the whole 401
        verify-then-retry path. `True` (the default) enables it; `False`
        restores the pre-Phase-11 behaviour where a plain 401 falls straight
        through to the generic per-chunk attribution below.
    :return: An `ExecutionResult` with separated upload/delete success counts and named failures.

    Raises `RateLimitError` (from the client layer) WITHOUT catching it:
    a 429/475 throttle or lockout aborts the entire batch immediately
    rather than being recorded as one of N per-item failures -- the whole
    point being to stop hammering a throttling server and surface a single
    "back off" message instead of dozens of confusing per-item errors.
    Ordinary per-item/per-chunk failures are still caught and recorded (D-08).

    Raises `ConsecutiveWriteFailureError` when `max_consecutive_failures`
    write items fail in an unbroken run -- the backstop for an anti-abuse
    trip that surfaces as plain HTTP 401s (indistinguishable at the status
    level from an isolated per-item auth failure) rather than the 429/475
    `RateLimitError` catches. The counter spans BOTH loops and resets on any
    success, so an isolated failure never trips it; per-item content skips
    (unsupported/undecodable bytes, nothing sent) are invisible to it. The
    final failing item is still recorded in `result` and reported via
    `progress` before the abort (so the reporter-call count still equals the
    attempted-and-resolved item count); items after the abort are never
    attempted.

    Raises `AwsCredentialsError` when an upload's AWS credentials expired and
    one refresh + retry could not fix it (the refresh failed, the client has
    no `refresh_credentials`, or the retry was refused as expired again).
    Never fed to the breaker, never a budget reconcile: the run stops with the
    real cause. The aborting item never resolves (no `progress` call).

    Raises `AuthenticationError` (REL-04, D-02) when a write chunk's first
    attempt returns HTTP 401 and the resulting re-login itself fails --
    a hard stop, never retried and never re-labelled transient. Nothing in
    the chunk is attributed as a per-item failure in this case; the run
    simply aborts, same as `RateLimitError`.
    """
    # Geo pre-flight (Phase 09, ANTI-03) -- the VERY FIRST executable
    # statement of the body, before ExecutionResult is even constructed, so
    # a delete-only plan is gated too: no S3 upload, no select_asset, no
    # remove_asset call has happened yet at this point regardless of the
    # plan's shape.
    if geo_check is not None:
        geo_check()

    # REL-01/D-01: resolve the injectable seams to their live defaults here
    # (not in the signature) so the defaults are live behaviour while the
    # seams stay injectable for offline tests -- the same pattern every
    # other cross-cutting concern in this function uses.
    if relogin is None:
        # Phase 24 (SEC-01/02): the 401-retry relogin is TOKEN-AWARE now —
        # the old default (aura.login) assumed a password, which a stored
        # session deliberately never has. Env password → real login; a TTY →
        # the ONE prompt (session._prompt_login charges the budget as today);
        # otherwise the retry surfaces AuthenticationError named (the chunk
        # fails, the breaker still guards) — never a loop, never a hang.
        from pushframe import session as _session_mod
        if _session_mod._env_password_present():
            relogin = aura.login
        else:
            def _token_relogin():
                if _session_mod._tty_available():
                    _session_mod._prompt_login(aura, True)
                else:
                    raise AuthenticationError(
                        'write 401 persisted and the stored session cannot '
                        're-login non-interactively — re-run `pushframe config` '
                        'interactively, or provide PUSHFRAME_EMAIL/'
                        'PUSHFRAME_PASSWORD for this run')
            relogin = _token_relogin
    if asset_probe is None:
        asset_probe = aura.asset_api.get_asset_by_local_identifier

    result = ExecutionResult()
    consecutive_failures = 0
    # D-04: at most ONE re-login for the whole run, shared by all three
    # write loops -- no re-login storm. Set the first (and only) time a
    # chunk's 401 retry successfully re-authenticates.
    relogin_done = False

    def throttle() -> None:
        if throttle_seconds > 0:
            sleep(throttle_seconds)

    def note_failure(last_error: str) -> None:
        # Bump the shared consecutive-failure run and abort the whole batch
        # once it crosses the threshold. Status-code agnostic on purpose: the
        # trip cannot be recognised from the HTTP status alone (this session's
        # core lesson), so ANY caught per-item write failure counts toward the
        # run. RateLimitError never reaches here -- it is re-raised above and
        # aborts on its first occurrence.
        nonlocal consecutive_failures
        consecutive_failures += 1
        if 0 < max_consecutive_failures <= consecutive_failures:
            if budget is not None:
                # Phase 09 ANTI-04: a systemic cut-off just tripped (the
                # backstop for the plain-401 form of the anti-abuse lockout
                # that RateLimitError's 429/475 branch can't catch) -- force
                # the local budget to reflect reality even though it wasn't
                # what ran the bucket dry.
                budget.reconcile_tripped(clock())
                budget.save()
            raise ConsecutiveWriteFailureError(consecutive_failures, last_error, result)

    def refresh_aws_credentials(client, last_error: str) -> None:
        # Reactive renewal for FAILURE_CREDENTIALS_EXPIRED (debug session
        # s3-expiredtoken-long-run). S3/SQS are AWS, not the Pushd anti-abuse
        # surface: neither the breaker nor the budget is touched here.
        refresh = getattr(client, 'refresh_credentials', None)
        if refresh is None:
            raise AwsCredentialsError(last_error, result, refreshed=False)
        try:
            refresh()
        except Exception as refresh_exc:
            raise AwsCredentialsError(
                last_error, result, refreshed=False,
                refresh_error=f'{type(refresh_exc).__name__}: {refresh_exc}') from refresh_exc
        result.credential_refreshes += 1

    def prep_with_credential_retry(path: Path):
        # `_prep_upload`, plus ONE refresh-and-retry when the S3 put came back
        # with expired AWS credentials (venus 2026-10-21: the 1 h Cognito
        # keys died ~60 min into a budget-paced apply). Every other failure
        # propagates unchanged to the caller's classification.
        try:
            return _prep_upload(path, s3_client)
        except Exception as e:
            if classify_write_failure(e) != FAILURE_CREDENTIALS_EXPIRED:
                raise
            logger.warning(f'AWS credentials expired mid-run ({e}) -- refreshing '
                           f'and retrying {path.name} once')
            refresh_aws_credentials(s3_client, str(e))
            try:
                return _prep_upload(path, s3_client)
            except Exception as retry_exc:
                if classify_write_failure(retry_exc) == FAILURE_CREDENTIALS_EXPIRED:
                    raise AwsCredentialsError(str(retry_exc), result,
                                              refreshed=True) from retry_exc
                raise

    def poll_frame_ack() -> None:
        # Best-effort/observational poll only -- never gates success or
        # failure (Pitfall 3); at most once per chunk, not per file. It runs
        # AFTER select_asset, so letting its error fall through to the
        # chunk's generic branch (as it used to) attributed every prepped
        # item as failed -- batch_update never sent -- and fed the breaker
        # once per item: one expired SQS key tripped a 50-item chunk.
        try:
            message = sqs_client.receive_message(queue_url, wait_time_seconds=5)
            logger.debug(f'Best-effort SQS poll after chunk select_asset: {message}')
        except Exception as e:
            if classify_write_failure(e) == FAILURE_CREDENTIALS_EXPIRED:
                try:
                    refresh_aws_credentials(sqs_client, str(e))
                except AwsCredentialsError as refresh_exc:
                    logger.warning(f'SQS credential refresh failed (the poll stays '
                                   f'best-effort): {refresh_exc}')
            logger.warning(f'Best-effort SQS poll failed -- ignored, it never '
                           f'gates the chunk: {e}')

    first_write_chunk = True

    def interchunk_pause() -> None:
        # Human-pacing pause BETWEEN write chunks -- separate from throttle()
        # (which paces individual network calls). Skipped before the very
        # first write chunk of the run, so uploads then deletes are spaced as
        # one continuous sequence. Realized via the injected `sleep` in 1s
        # steps, calling on_wait(remaining) each second so the CLI can show a
        # live countdown rather than a frozen bar. chunk_delay_seconds=0
        # disables the pause entirely.
        nonlocal first_write_chunk
        if first_write_chunk:
            first_write_chunk = False
            return
        remaining = chunk_delay_seconds
        while remaining > 0:
            on_wait(remaining)
            step = 1.0 if remaining >= 1.0 else remaining
            sleep(step)
            remaining -= step

    queue_url = sqs_client.get_queue_url(frame_id) if plan.to_upload else None

    for chunk in _chunked(sorted(plan.to_upload), batch_size):
        interchunk_pause()
        if budget is not None:
            # 2 requests per upload chunk (select_asset + batch_update) --
            # acquired BEFORE the per-file S3-prep loop so a BudgetExhausted
            # stop never wastes an S3 upload on a chunk that won't be written.
            budget.acquire(2, wait=wait_on_budget, max_wait=max_wait_seconds,
                            now=clock(), sleep=sleep, on_wait=on_wait)
        prepped: list = []  # list[tuple[Path, local_identifier, AssetPartial]]
        for path in chunk:
            try:
                local_identifier, partial = prep_with_credential_retry(path)
                prepped.append((path, local_identifier, partial))
                # The md5 of the bytes ACTUALLY uploaded (differs from the
                # source file's for reduced containers, e.g. MPO→first
                # frame); execute_plan's result exposes it so callers can
                # persist "these bytes live on the frame" state honestly.
                result.uploaded_md5_by_path[str(path)] = partial.md5_hash
            except AwsCredentialsError:
                # Expired credentials that one refresh could not fix: stop the
                # run with the real cause -- never a breaker count.
                raise
            except Exception as e:
                if classify_write_failure(e) == FAILURE_PER_ITEM:
                    # The item's own content (venus 2026-10-20, GIF): nothing
                    # was sent, so it neither counts toward nor resets the
                    # lockout run -- skip it, name it, carry on.
                    result.upload_skipped.append((path, str(e)))
                    progress('upload', path, False)
                    on_error('upload', path, False, str(e))
                    continue
                result.upload_failures.append((path, str(e)))
                progress('upload', path, False)
                on_error('upload', path, False, str(e))
                note_failure(str(e))

        if not prepped:
            continue

        chunk_retried = False  # D-04: at most one verify-and-retry per chunk
        try:
            try:
                throttle()
                aura.frame_api.select_asset(
                    frame_id, [AssetPartialId(local_identifier=lid) for (_, lid, _) in prepped]
                )
                # Best-effort/observational poll (see poll_frame_ack).
                if on_poll:
                    on_poll(5)  # the poll's wait_time, named for the bar
                poll_frame_ack()

                throttle()
                batch_result = aura.asset_api.batch_update([partial for (_, _, partial) in prepped])
                succeeded = {s.local_identifier for s in batch_result.successes}

                for path, local_identifier, _ in prepped:
                    if local_identifier in succeeded:
                        result.upload_succeeded += 1
                        consecutive_failures = 0
                        progress('upload', path, True)
                    else:
                        reason = 'file not acknowledged in batch_update successes'
                        result.upload_failures.append((path, reason))
                        progress('upload', path, False)
                        on_error('upload', path, False, reason)
                        note_failure(reason)
            except httpx.HTTPStatusError as e:
                # REL-01/REL-02/REL-04, D-01/D-02/D-04: a plain HTTP 401 on
                # Phase 23.5 (venus): the PROVEN trip body aborts the run on
                # its FIRST occurrence — no re-login (it feeds the trip), no
                # resend, no iterating to the 5-failure backstop at the
                # account's expense. Budget force-reconciled like the
                # backstop (ANTI-04 lineage).
                if _is_http_401(e) and _is_write_trip_body(str(e)):
                    if budget is not None:
                        budget.reconcile_tripped(clock())
                        budget.save()
                    raise TripDetectedError(str(e), result) from e
                # this chunk's write(s). Re-raise (falling through to the
                # generic Pushd-failure branch below, unchanged) whenever
                # this branch is not the tool for the job -- the feature is
                # disabled, the status isn't 401, or this chunk already used
                # its one retry.
                if not retry_on_auth_401 or not _is_http_401(e) or chunk_retried:
                    raise
                chunk_retried = True
                result.chunks_retried += 1

                if not relogin_done:
                    # This run's ONE shared re-login -- the auth-vs-anti-abuse
                    # discriminator (D-02). A failure here is a genuine
                    # authentication failure: hard stop, never retried.
                    if budget is not None:
                        # D-06: the re-login is charged (RETRY_RELOGIN_REQUEST_COST,
                        # see its own rationale comment above) even though the
                        # verify probe below is free -- same acquire() shape
                        # every other write already uses (D-07), so
                        # --no-wait/--max-wait/--ignore-budget govern this
                        # exactly like a first attempt, with no bespoke path.
                        budget.acquire(RETRY_RELOGIN_REQUEST_COST, wait=wait_on_budget,
                                        max_wait=max_wait_seconds, now=clock(),
                                        sleep=sleep, on_wait=on_wait)
                    try:
                        relogin()
                    except Exception as relogin_exc:
                        raise AuthenticationError(relogin_exc) from relogin_exc
                    relogin_done = True
                else:
                    # D-02: this run's ONE re-login already succeeded (on an
                    # earlier chunk) -- a further 401 here is NOT
                    # authentication, it is the anti-abuse trip. No second
                    # re-login, no verify probe, no resend -- attribute every
                    # prepped item as a per-file failure exactly like the
                    # generic branch, so ConsecutiveWriteFailureError's
                    # backstop still applies.
                    for path, _, _ in prepped:
                        reason = ('HTTP 401 after a successful re-login -- classified as an '
                                  'anti-abuse trip, not authentication')
                        result.upload_failures.append((path, reason))
                        progress('upload', path, False)
                        on_error('upload', path, False, reason)
                        note_failure(reason)
                    if budget is not None:
                        budget.save()
                    continue

                # Re-login just succeeded -- verify every prepped item BEFORE
                # re-sending anything (REL-02, D-01): an item the probe
                # confirms already landed must never be re-sent. D-06: this
                # probe is NEVER charged against `budget` -- reads
                # demonstrably kept working throughout the v2.0 write
                # lockouts, and charging them would make a 50-item chunk's
                # verification cost 50 tokens, which would defeat D-01's
                # whole point (a verify step so expensive nobody enables it).
                by_lid = {lid: path for (path, lid, _) in prepped}
                landed, absent, inconclusive = _probe_landed(asset_probe, list(by_lid))

                for lid in landed:
                    result.items_already_landed += 1
                    result.upload_succeeded += 1
                    consecutive_failures = 0
                    progress('upload', by_lid[lid], True)
                for lid, probe_error in inconclusive.items():
                    reason = f'verify probe after re-login was inconclusive: {probe_error}'
                    result.upload_failures.append((by_lid[lid], reason))
                    progress('upload', by_lid[lid], False)
                    on_error('upload', by_lid[lid], False, reason)
                    note_failure(reason)

                if absent:
                    # Re-send ONLY the genuinely-absent subset, iterating
                    # `prepped` in its existing (sorted-path) order so the
                    # re-sent list's attribution lines up with what the plan
                    # printed.
                    resend = [item for item in prepped if item[1] in absent]
                    if budget is not None:
                        # D-05: a retry is charged at FULL first-attempt cost
                        # (2 -- select_asset + batch_update), not a discount.
                        # The requests really were sent and really did hit
                        # the anti-abuse surface, and Phase 9 already
                        # observed that failed attempts appear to consume
                        # server-side budget too -- charging the retry keeps
                        # the local estimate honest at the price of a
                        # shorter effective run. Same acquire() call shape
                        # as the first attempt (D-07): no bespoke charge
                        # path, no retry-specific wait policy.
                        budget.acquire(2, wait=wait_on_budget, max_wait=max_wait_seconds,
                                        now=clock(), sleep=sleep, on_wait=on_wait)
                    try:
                        throttle()
                        aura.frame_api.select_asset(
                            frame_id, [AssetPartialId(local_identifier=lid) for (_, lid, _) in resend]
                        )
                        throttle()
                        resend_batch_result = aura.asset_api.batch_update(
                            [partial for (_, _, partial) in resend])
                        resend_succeeded = {s.local_identifier for s in resend_batch_result.successes}
                        for path, lid, _ in resend:
                            if lid in resend_succeeded:
                                result.upload_succeeded += 1
                                consecutive_failures = 0
                                progress('upload', path, True)
                            else:
                                reason = 'file not acknowledged in batch_update successes (retry)'
                                result.upload_failures.append((path, reason))
                                progress('upload', path, False)
                                on_error('upload', path, False, reason)
                                note_failure(reason)
                    except (RateLimitError, ConsecutiveWriteFailureError,
                            TripDetectedError):
                        raise
                    except Exception as resend_exc:
                        # No third attempt (D-04) -- attribute every
                        # still-unresolved absent item as a per-file failure.
                        for path, _, _ in resend:
                            reason = f'HTTP 401 retry failed: {resend_exc}'
                            result.upload_failures.append((path, reason))
                            progress('upload', path, False)
                            on_error('upload', path, False, reason)
                            note_failure(str(resend_exc))
        except RateLimitError:
            # Anti-abuse throttle/lockout: abort the whole batch (do not
            # mask it as one per-item failure and keep hammering).
            if budget is not None:
                budget.reconcile_tripped(clock())
                budget.save()
            raise
        except AuthenticationError:
            # REL-04, D-02: the retry branch above raises this when the
            # run's re-login itself failed -- it must propagate exactly as
            # RateLimitError does, never be re-caught by the broader
            # ConsecutiveWriteFailureError/Exception branches below and
            # never be attributed as a per-file failure.
            raise
        except BudgetExhausted:
            # REL-03, D-07: the retry's re-login/resend `budget.acquire(...)`
            # calls (above, inside the 401 branch) use the exact same call
            # shape as every other write's acquire -- so a BudgetExhausted
            # raised from THEM must propagate exactly as it does from the
            # chunk-start acquire (which sits entirely outside this
            # try/except and is never caught here at all), not be
            # re-labelled a per-file write failure by the generic branch
            # below.
            raise
        except (ConsecutiveWriteFailureError, TripDetectedError):
            # note_failure() above can raise this from WITHIN the per-file
            # attribution loop (all prepped files already individually
            # appended/reported there) -- it must propagate as-is, NOT be
            # re-caught by the generic Exception branch below, which would
            # otherwise mistake the abort for a whole-chunk Pushd failure and
            # double-attribute every prepped file a second time. (Reconcile
            # already happened inside note_failure() before this raised.)
            raise
        except Exception as e:
            # A whole-chunk Pushd failure (select_asset or batch_update
            # raising) attributes ALL prepped files in this chunk as failed
            # -- there is no per-item signal to fall back on.
            for path, _, _ in prepped:
                result.upload_failures.append((path, str(e)))
                progress('upload', path, False)
                note_failure(str(e))
                on_error('upload', path, False, str(e))

        if budget is not None:
            # Save after every chunk that returns normally (success OR
            # ordinary caught failure, Phase 09 ANTI-04) -- acquire() already
            # decremented tokens in-memory for the attempted requests
            # regardless of per-item outcome, so this keeps the on-disk
            # estimate from drifting optimistic after an interrupt.
            budget.save()

    for chunk in _chunked(plan.to_reshow, batch_size):
        interchunk_pause()
        if budget is not None:
            # 1 request per chunk (select_asset is a batch endpoint).
            budget.acquire(1, wait=wait_on_budget, max_wait=max_wait_seconds,
                            now=clock(), sleep=sleep, on_wait=on_wait)
        chunk_retried = False  # D-04: at most one verify-and-retry per chunk
        try:
            try:
                throttle()
                aura.frame_api.select_asset(frame_id, [AssetPartialId(id=asset.id) for asset in chunk])
                for asset in chunk:
                    result.reshow_succeeded += 1
                    consecutive_failures = 0
                    progress('reshow', asset.id, True)
            except httpx.HTTPStatusError as e:
                # This loop acts on server-assigned asset ids, not a
                # client-minted local_identifier, and re-showing an
                # already-visible asset is a no-op -- identity already
                # exists server-side, so a re-send cannot create a
                # duplicate row and no verify probe is needed here (unlike
                # the upload loop above).
                if not retry_on_auth_401 or not _is_http_401(e) or chunk_retried:
                    raise
                chunk_retried = True
                result.chunks_retried += 1

                if not relogin_done:
                    if budget is not None:
                        budget.acquire(RETRY_RELOGIN_REQUEST_COST, wait=wait_on_budget,
                                        max_wait=max_wait_seconds, now=clock(),
                                        sleep=sleep, on_wait=on_wait)
                    try:
                        relogin()
                    except Exception as relogin_exc:
                        raise AuthenticationError(relogin_exc) from relogin_exc
                    relogin_done = True
                else:
                    for asset in chunk:
                        reason = ('HTTP 401 after a successful re-login -- classified as an '
                                  'anti-abuse trip, not authentication')
                        result.reshow_failures.append((asset.id, reason))
                        progress('reshow', asset.id, False)
                        note_failure(reason)
                        on_error('reshow', asset.id, False, reason)
                    if budget is not None:
                        budget.save()
                    continue

                # Re-send the whole chunk once (D-04) -- same request count
                # this loop already charges (D-05/D-07).
                if budget is not None:
                    budget.acquire(1, wait=wait_on_budget, max_wait=max_wait_seconds,
                                    now=clock(), sleep=sleep, on_wait=on_wait)
                try:
                    throttle()
                    aura.frame_api.select_asset(
                        frame_id, [AssetPartialId(id=asset.id) for asset in chunk])
                    for asset in chunk:
                        result.reshow_succeeded += 1
                        consecutive_failures = 0
                        progress('reshow', asset.id, True)
                except (RateLimitError, ConsecutiveWriteFailureError):
                    raise
                except Exception as resend_exc:
                    # No third attempt (D-04).
                    for asset in chunk:
                        reason = f'HTTP 401 retry failed: {resend_exc}'
                        result.reshow_failures.append((asset.id, reason))
                        progress('reshow', asset.id, False)
                        note_failure(str(resend_exc))
                        on_error('reshow', asset.id, False, str(resend_exc))
        except RateLimitError:
            if budget is not None:
                budget.reconcile_tripped(clock())
                budget.save()
            raise
        except AuthenticationError:
            raise
        except BudgetExhausted:
            raise
        except (ConsecutiveWriteFailureError, TripDetectedError):
            raise
        except Exception as e:
            # select_asset returns only a count, never per-item -- a raised
            # chunk-level failure attributes ALL re-shows in this chunk, the
            # same coarser attribution the removal loop documents.
            for asset in chunk:
                result.reshow_failures.append((asset.id, str(e)))
                progress('reshow', asset.id, False)
                note_failure(str(e))
                on_error('reshow', asset.id, False, str(e))

        if budget is not None:
            budget.save()

    # D-07 for the LIVE bar too (venus 2026-09-30): the per-item progress
    # kind must name the primitive that actually runs — a hide run must
    # never say 'delete ok' mid-bar. Mirrors cli.py's _REMOVAL_VERB_PRESENT
    # (the report-side wording contract) and gsync's dry-run plan header.
    removal_verb = {'hide': 'hide', 'delete': 'delete',
                    'hard_delete': 'hard-delete'}[removal_mode]

    for chunk in _chunked(plan.to_delete, batch_size):
        interchunk_pause()
        if budget is not None:
            # 1 request per chunk for the batch endpoints; one per asset for
            # hard_delete, which has no batch form (Pitfall 3) -- charging it
            # 1 would let a hard delete run the budget dry unnoticed and
            # re-trip the anti-abuse lockout.
            budget.acquire(_REMOVAL_REQUEST_COST[removal_mode](chunk),
                            wait=wait_on_budget, max_wait=max_wait_seconds,
                            now=clock(), sleep=sleep, on_wait=on_wait)
        chunk_retried = False  # D-04: at most one verify-and-retry per chunk
        try:
            try:
                throttle()
                _REMOVAL_PRIMITIVE[removal_mode](aura, frame_id, chunk)
                for asset in chunk:
                    result.delete_succeeded += 1
                    consecutive_failures = 0
                    progress(removal_verb, asset.id, True)
            except httpx.HTTPStatusError as e:
                # Same rationale as the re-show loop above: this loop acts
                # on server-assigned asset ids, hiding/removing an
                # already-hidden/removed asset is a no-op, so identity
                # already exists server-side and a re-send cannot create a
                # duplicate -- no verify probe needed.
                if not retry_on_auth_401 or not _is_http_401(e) or chunk_retried:
                    raise
                chunk_retried = True
                result.chunks_retried += 1

                if not relogin_done:
                    if budget is not None:
                        budget.acquire(RETRY_RELOGIN_REQUEST_COST, wait=wait_on_budget,
                                        max_wait=max_wait_seconds, now=clock(),
                                        sleep=sleep, on_wait=on_wait)
                    try:
                        relogin()
                    except Exception as relogin_exc:
                        raise AuthenticationError(relogin_exc) from relogin_exc
                    relogin_done = True
                else:
                    for asset in chunk:
                        reason = ('HTTP 401 after a successful re-login -- classified as an '
                                  'anti-abuse trip, not authentication')
                        result.delete_failures.append((asset.id, reason))
                        progress(removal_verb, asset.id, False)
                        note_failure(reason)
                        on_error(removal_verb, asset.id, False, reason)
                    if budget is not None:
                        budget.save()
                    continue

                # Re-send the whole chunk once (D-04) -- same request count
                # this loop already charges (D-05/D-07).
                if budget is not None:
                    budget.acquire(_REMOVAL_REQUEST_COST[removal_mode](chunk),
                                    wait=wait_on_budget, max_wait=max_wait_seconds,
                                    now=clock(), sleep=sleep, on_wait=on_wait)
                try:
                    throttle()
                    _REMOVAL_PRIMITIVE[removal_mode](aura, frame_id, chunk)
                    for asset in chunk:
                        result.delete_succeeded += 1
                        consecutive_failures = 0
                        progress(removal_verb, asset.id, True)
                except (RateLimitError, ConsecutiveWriteFailureError):
                    raise
                except Exception as resend_exc:
                    # No third attempt (D-04).
                    for asset in chunk:
                        reason = f'HTTP 401 retry failed: {resend_exc}'
                        result.delete_failures.append((asset.id, reason))
                        progress(removal_verb, asset.id, False)
                        note_failure(str(resend_exc))
                        on_error(removal_verb, asset.id, False, str(resend_exc))
        except RateLimitError:
            if budget is not None:
                budget.reconcile_tripped(clock())
                budget.save()
            raise
        except AuthenticationError:
            raise
        except BudgetExhausted:
            raise
        except (ConsecutiveWriteFailureError, TripDetectedError):
            raise
        except Exception as e:
            # remove_asset returns only a count, never per-item -- a raised
            # chunk-level failure attributes ALL deletes in this chunk
            # (coarser than upload attribution, T-fyr-01).
            for asset in chunk:
                result.delete_failures.append((asset.id, str(e)))
                progress(removal_verb, asset.id, False)
                note_failure(str(e))
                on_error(removal_verb, asset.id, False, str(e))

        if budget is not None:
            budget.save()

    return result
