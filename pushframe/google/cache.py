"""Pruned-disk download cache for Google album items (phase 18 plan 18-01).

The cache is a STAGING area only — `cache_dir/<google_media_id>` files hold
the exact `=d` bytes (never re-encoded; LGS-06: the bytes decide) while they
wait for their confirmed frame upload, and are pruned afterwards (CSE-04).

CSE-03, the rule for this directory:
- demand is never rebuilt from the cache dir — it comes from the album listing
  plus the manifest (plan 18-02 builds that side);
- every deletion is targeted by name (`prune_cache`, the failed-download
  cleanup), with ONE delete-only exception: `sweep_orphans`, under the safety
  rules and caller contract its docstring states;
- a staged file is never reused across runs (every listed, un-manifested item
  is downloaded again), so deleting a non-listed file loses nothing.

SAFE-04 discipline: a download that fails (HTTP error, transport error, or a
Content-Length/expected-size mismatch) is recorded in CacheOutcome.failed and
its bytes are NEVER written, NEVER hashed — a failed or partial download can
never become uploadable junk bytes.

Concurrency is confined to this module (D-06 / CSE-01): a bounded worker pool
over the GoogleSession's httpx client. It imports nothing from the sync/apply
side of the project and never touches an Aura client, so concurrent code
structurally cannot reach the frame-write seam.

A Google media id becomes a cache FILE NAME only after `is_safe_media_id`
passes: an unsafe id (path separators, `..`, control characters, anything
outside `[A-Za-z0-9_-]{1,255}`) is a per-item failure — never a path to
write, unlink or prune.
"""
from __future__ import annotations

import os
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

from pushframe.aws.s3client import get_md5
from pushframe.utils.io import ensure_private_dir, write_private_bytes


# Real ids are `AF1Qip` + base64url; 255 is NAME_MAX, the file name's ceiling.
_SAFE_MEDIA_ID = re.compile(r"[A-Za-z0-9_-]{1,255}")


def is_safe_media_id(gid) -> bool:
    """True when `gid` may be used as a cache file name (fullmatch: `$`
    would accept a trailing newline)."""
    return isinstance(gid, str) and _SAFE_MEDIA_ID.fullmatch(gid) is not None


class CacheError(RuntimeError):
    """Cache staging failed in a way that must abort the sync run."""


@dataclass
class CacheOutcome:
    """The result of one download_to_cache run over an album listing.

    staged entries carry {"google_media_id", "path", "md5_hash",
    "size_bytes"} — verified, hash-annotated files ready for upload planning.
    `failed` carries (google_media_id, error) pairs; those ids are excluded
    from any plan (SAFE-04) and reported, never silently dropped.
    """

    staged: list[dict] = field(default_factory=list)
    failed: list[tuple[str, str]] = field(default_factory=list)
    skipped_manifest: int = 0
    videos_skipped: int | None = None

    @property
    def staged_by_id(self) -> dict[str, dict]:
        return {s["google_media_id"]: s for s in self.staged}


def _download_one(session, item: dict, cache_dir: Path,
                  expected_size: int | None) -> dict:
    """Fetch ONE item's `=d` bytes, verify length, write, hash.

    Raises on any failure — the caller records it in CacheOutcome.failed and
    guarantees no file was left behind for the failed id.
    """
    google_media_id = item["id"]
    if not is_safe_media_id(google_media_id):
        raise ValueError(
            "unsafe media id (characters outside [A-Za-z0-9_-] or longer than "
            "255) — refusing to use it as a cache file name; nothing downloaded"
        )
    resp = session.http.get(f"{item['base_url']}=d")
    if resp.status_code != 200:
        raise RuntimeError(f"=d download returned HTTP {resp.status_code}")
    body = resp.content
    declared = resp.headers.get("content-length")
    # A stream transport may not populate Content-Length even for complete
    # bodies; when the header is absent, the expected_size (phase 16's
    # Range-GET measurement) is the length check.
    if declared is not None and int(declared) != len(body):
        raise RuntimeError(
            f"truncated download: Content-Length {declared} != received {len(body)}"
        )
    if declared is None and expected_size is not None and expected_size != len(body):
        raise RuntimeError(
            f"truncated download: expected {expected_size} != received {len(body)}"
        )
    path = cache_dir / google_media_id
    write_private_bytes(path, body)
    return {
        "google_media_id": google_media_id,
        "path": str(path),
        "md5_hash": get_md5(body),
        "size_bytes": len(body),
    }


def download_to_cache(session, listing, cache_dir: Path, *,
                      expected_sizes: dict[str, int] | None = None,
                      manifest=None, workers: int = 4,
                      progress=None) -> CacheOutcome:
    """Download every listing item that the manifest does not already cover.

    Manifest members are skipped entirely (D-07): steady state = zero
    downloads, zero cache residency — their md5 lives in the manifest and the
    frame already holds the bytes. Concurrency is a bounded pool (default 4,
    injectable down to 1); results are merged after shutdown, so no shared
    mutable state is touched during flight. `progress(google_media_id, ok)`
    is invoked per RESOLVED item (success or failure) after the merge, so a
    CLI can drive a progress bar (CSE-08) without thread races.
    """
    cache_dir = ensure_private_dir(cache_dir)
    expected_sizes = expected_sizes or {}
    outcome = CacheOutcome()

    todo: list[dict] = []
    for item in listing.items:
        if manifest is not None and manifest.entry_for(item["id"]) is not None:
            outcome.skipped_manifest += 1
        else:
            todo.append(item)

    if todo:
        with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
            futures = {
                pool.submit(_download_one, session, item, cache_dir,
                            expected_sizes.get(item["id"])): item["id"]
                for item in todo
            }
            for fut, google_media_id in futures.items():
                try:
                    outcome.staged.append(fut.result())
                except Exception as exc:  # per-item isolation: one bad download
                    outcome.failed.append((google_media_id, str(exc)))
        # A crash or transport error mid-write could strand a partial file;
        # a failed id must leave NOTHING staged-looking behind (SAFE-04).
        staged_ids = {s["google_media_id"] for s in outcome.staged}
        for google_media_id, _err in outcome.failed:
            if not is_safe_media_id(google_media_id):
                continue  # never build a path from an unsafe id
            orphan = cache_dir / google_media_id
            if google_media_id not in staged_ids and orphan.exists():
                orphan.unlink()

    if progress is not None:
        for s in outcome.staged:
            progress(s["google_media_id"], True)
        for google_media_id, _err in outcome.failed:
            progress(google_media_id, False)

    return outcome


def prune_cache(cache_dir: Path, manifest_ids: set[str]) -> int:
    """Delete staged files whose google_media_id is manifest-backed (CSE-04).

    Returns the number of files actually deleted. Deletions are targeted BY
    NAME from the manifest ids; files of un-manifested ids (failed downloads
    awaiting retry) are untouched. Idempotent: an already-missing file (or
    cache dir) is skipped and counts nothing, so a re-run returns 0.
    """
    cache_dir = Path(cache_dir)
    if not manifest_ids:
        return 0
    pruned = 0
    for google_media_id in manifest_ids:
        if not is_safe_media_id(google_media_id):
            continue  # never build a path from an unsafe id
        try:
            (cache_dir / google_media_id).unlink()
        except FileNotFoundError:
            continue
        pruned += 1
    return pruned


def sweep_orphans(cache_dir: Path, keep_ids: set[str]) -> int:
    """Delete staged files whose id is not in `keep_ids`; return how many.

    The ONE sanctioned enumeration of a cache dir. It is unavoidable: an
    orphan's id is by definition in neither the listing nor the manifest, so
    no by-name source can name it. It only deletes — nothing it sees ever
    feeds demand.

    Safety rules: one level only; regular files only (symlinks, directories
    and special files are skipped, never followed); safe media-id names only;
    a symlinked or missing `cache_dir` is refused; an empty `keep_ids` is
    refused (an empty listing is never a keep-set). Never raises — a cleanup
    problem must not fail a run that succeeded.

    Caller contract: call it only after the SAFE-01 listing gates passed, with
    that listing's ids, on a dir dedicated to that one album (true for both
    `default_cache_dir` and the pair cache dir).
    """
    cache_dir = Path(cache_dir)
    removed = 0
    if not keep_ids:
        return removed
    try:
        if cache_dir.is_symlink() or not cache_dir.is_dir():
            return removed
        with os.scandir(cache_dir) as entries:
            for entry in entries:
                if (not is_safe_media_id(entry.name)
                        or entry.name in keep_ids
                        or not entry.is_file(follow_symlinks=False)):
                    continue
                try:
                    os.unlink(entry.path)
                except FileNotFoundError:
                    continue
                removed += 1
    except OSError:
        pass  # the next run sweeps what is left
    return removed


def videos_skipped(listing, metadata_item_count: int | None) -> int | None:
    """Named video count via the live-proven metadata delta (CSE-07 / D-10):
    album metadata item count minus the photo count the walker enumerates.
    Returns None when the metadata count is unknown (no delta to report)."""
    if metadata_item_count is None:
        return None
    return metadata_item_count - len(listing.items)
