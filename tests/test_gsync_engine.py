"""Offline tests for the gsync plan-computing half (phase 18 plan 18-02).

Covers the load-bearing correctness point (roadmap criterion 3): second run
against an unchanged album reports ZERO to upload even though the cache was
pruned — demand is rebuilt from listing+manifest, never from a cache walk.
Zero network, zero credentials; compute_plan is consumed unchanged.
"""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pushframe.aws.s3client import get_md5  # noqa: E402
from pushframe.gsync import (  # noqa: E402
    SENTINEL_SUFFIX,
    SafeSyncError,
    build_demand,
    check_listing_trust,
    default_cache_dir,
    format_noop_message,
    format_plan_report,
    run_google_sync_plan,
)
from pushframe.google.cache import CacheOutcome  # noqa: E402
from pushframe.google.manifest import GoogleManifest  # noqa: E402
from pushframe.models.asset import Asset  # noqa: E402
from pushframe.sync import compute_plan  # noqa: E402

ALBUM = "AF1QipFAKEalbum" + "0" * 30 + "1"


def _gid(n: int) -> str:
    return f"AF1QipFAKEitem{n:06d}" + "0" * 30


def _item(n: int) -> dict:
    return {"id": _gid(n), "base_url": f"https://x/pw/FAKE{n}",
            "width": 100, "height": 200, "ts_ms": 1_700_000_000_000}


def _listing(items: list[dict], exhausted: bool = True):
    return SimpleNamespace(items=items, exhausted_cleanly=exhausted)


def _asset(id_: str, md5_hash: str, selected: bool = True):
    return Asset.model_construct(id=id_, md5_hash=md5_hash,
                                 taken_at="2024-03-11T12:00:00.000Z",
                                 selected=selected)


def _staged(n: int, cache_dir: Path) -> CacheOutcome:
    body = f"photo-{n}".encode()
    path = cache_dir / _gid(n)
    path.write_bytes(body)
    return CacheOutcome(staged=[{
        "google_media_id": _gid(n), "path": str(path),
        "md5_hash": get_md5(body), "size_bytes": len(body),
    }])


def _manifest_for(*ns: int) -> GoogleManifest:
    m = GoogleManifest()
    for n in ns:
        m.add(_gid(n), md5_hash=get_md5(f"photo-{n}".encode()),
              size_bytes=len(f"photo-{n}".encode()), album_share_token=ALBUM)
    return m


def test_second_run_zero_upload_with_pruned_cache(tmp_path):
    """Criterion 3's tracer truth: full manifest + fully pruned cache →
    to_upload == [] and unchanged == N. The demand map's sentinel paths never
    reach to_upload because the frame still holds every manifest md5."""
    listing = _listing([_item(1), _item(2), _item(3)])
    manifest = _manifest_for(1, 2, 3)
    frame_assets = [_asset(f"frame-{n}", get_md5(f"photo-{n}".encode()))
                    for n in (1, 2, 3)]
    plan, failures, videos = run_google_sync_plan(
        listing, manifest, CacheOutcome(), tmp_path / "cache", frame_assets)
    assert plan.to_upload == []
    assert plan.unchanged == 3
    assert plan.to_delete == [] and plan.to_reshow == []
    assert failures == []


def test_fresh_run_uploads_every_staged_item(tmp_path):
    listing = _listing([_item(1), _item(2)])
    plan, failures, videos = run_google_sync_plan(
        listing, GoogleManifest(), _staged(1, tmp_path) , tmp_path,
        [_asset("frame-a", get_md5(b"other"))])
    # merge a second staged item into the outcome
    staged = _staged(1, tmp_path)
    staged.staged.extend(_staged(2, tmp_path).staged)
    plan, failures, videos = run_google_sync_plan(
        listing, GoogleManifest(), staged, tmp_path,
        [_asset("frame-a", get_md5(b"other"))])
    assert len(plan.to_upload) == 2
    assert plan.unchanged == 0
    assert failures == []


def test_removed_item_hides_not_deletes(tmp_path):
    """Run 1 synced 3 items; run 2's listing dropped item 3 → its frame asset
    is a hide (removal) candidate; the other two are unchanged."""
    listing = _listing([_item(1), _item(2)])
    manifest = _manifest_for(1, 2, 3)
    frame_assets = [_asset(f"frame-{n}", get_md5(f"photo-{n}".encode()))
                    for n in (1, 2, 3)]
    plan, _, _ = run_google_sync_plan(
        listing, manifest, CacheOutcome(), tmp_path / "cache", frame_assets,
        album_share_token=ALBUM)
    assert [a.id for a in plan.to_delete] == ["frame-3"]
    assert plan.unchanged == 2


def test_readded_hidden_item_reshows_without_reupload(tmp_path):
    """Criterion 4's offline half: item 3 was hidden (removed from album,
    re-added) → it comes back as to_reshow, never as a re-upload."""
    listing = _listing([_item(1), _item(3)])
    manifest = _manifest_for(1, 3)
    frame_assets = [
        _asset("frame-1", get_md5(b"photo-1")),
        _asset("frame-3", get_md5(b"photo-3"), selected=False),  # hidden
    ]
    plan, _, _ = run_google_sync_plan(
        listing, manifest, CacheOutcome(), tmp_path / "cache", frame_assets)
    assert [a.id for a in plan.to_reshow] == ["frame-3"]
    assert plan.to_upload == []


def test_failed_download_excluded_from_demand_and_reported(tmp_path):
    listing = _listing([_item(1), _item(2)])
    staged = _staged(1, tmp_path)
    staged.failed.append((_gid(2), "=d download returned HTTP 500"))
    plan, failures, _ = run_google_sync_plan(
        listing, GoogleManifest(), staged, tmp_path, [_asset("f", get_md5(b"x"))])
    assert [gid for gid, _ in failures] == [_gid(2)]
    assert len(plan.to_upload) == 1  # only the staged item is plannable


def test_manifest_member_with_pruned_cache_asserts_md5_via_sentinel(tmp_path):
    """The sentinel path shape: manifest-backed + pruned → demand keyed by the
    manifest's md5 with a <id>.absent path (CSE-03: no walk, no re-download)."""
    listing = _listing([_item(1)])
    manifest = _manifest_for(1)
    demand, failures, _ = build_demand(listing, manifest, CacheOutcome(),
                                       tmp_path / "cache")
    assert list(demand) == [get_md5(b"photo-1")]
    assert demand[get_md5(b"photo-1")][0].name == _gid(1) + SENTINEL_SUFFIX
    assert failures == []


def test_manifest_drift_fails_loud_when_frame_lacks_the_md5(tmp_path):
    """A manifest entry whose md5 the frame does NOT hold means the pruned
    cache claim can't be honored — fail loud, never upload a sentinel path."""
    listing = _listing([_item(1)])
    manifest = _manifest_for(1)
    frame_assets = [_asset("frame-x", get_md5(b"something-else"))]
    with pytest.raises(SafeSyncError, match="manifest claims an upload"):
        run_google_sync_plan(listing, manifest, CacheOutcome(), tmp_path,
                             frame_assets)


def test_safe01_empty_listing_aborts():
    with pytest.raises(SafeSyncError, match="album listing is EMPTY"):
        run_google_sync_plan(_listing([]), GoogleManifest(), CacheOutcome(),
                             Path("/tmp"), [_asset("f", "m")])

def test_safe01_truncated_listing_aborts():
    with pytest.raises(SafeSyncError, match="NOT exhausted cleanly"):
        run_google_sync_plan(_listing([_item(1)], exhausted=False),
                             GoogleManifest(), CacheOutcome(), Path("/tmp"),
                             [_asset("f", "m")])


def test_safe01_listing_below_metadata_aborts(tmp_path):
    """2026-10-13 incident shape (c): 300 listed of 757 metadata."""
    listing = _listing([_item(n) for n in range(1, 301)])
    with pytest.raises(SafeSyncError) as exc:
        run_google_sync_plan(listing, GoogleManifest(), CacheOutcome(),
                             tmp_path, [_asset("f", "m")],
                             metadata_item_count=757)
    assert "album metadata says 757 items" in str(exc.value)
    assert "listing returned 300" in str(exc.value)


def test_listing_below_metadata_tolerance_boundary(tmp_path):
    def run(listed, metadata):
        items = [_item(n) for n in range(1, listed + 1)]
        return run_google_sync_plan(
            _listing(items), _manifest_for(*range(1, listed + 1)),
            CacheOutcome(), tmp_path / "cache",
            [_asset(f"frame-{n}", get_md5(f"photo-{n}".encode()))
             for n in range(1, listed + 1)],
            metadata_item_count=metadata)

    run(741, 757)       # delta 16 == tolerance -> plans
    with pytest.raises(SafeSyncError, match="album metadata says 757"):
        run(740, 757)
    run(5, 10)          # floor of 5
    with pytest.raises(SafeSyncError, match="album metadata says 10"):
        run(4, 10)


def test_listing_below_metadata_ignored_when_unknown_or_listing_larger(tmp_path):
    def assets(n):
        return [_asset(f"frame-{i}", get_md5(f"photo-{i}".encode()))
                for i in range(1, n + 1)]

    run_google_sync_plan(_listing([_item(1)]), _manifest_for(1), CacheOutcome(),
                         tmp_path, assets(1), metadata_item_count=None)
    run_google_sync_plan(_listing([_item(n) for n in range(1, 6)]),
                         _manifest_for(*range(1, 6)), CacheOutcome(),
                         tmp_path, assets(5), metadata_item_count=3)


def test_safe01_gate_order_empty_then_truncated_then_below_metadata(tmp_path):
    with pytest.raises(SafeSyncError, match="album listing is EMPTY"):
        run_google_sync_plan(_listing([]), GoogleManifest(), CacheOutcome(),
                             tmp_path, [_asset("f", "m")],
                             metadata_item_count=757)
    with pytest.raises(SafeSyncError, match="NOT exhausted cleanly"):
        run_google_sync_plan(_listing([_item(1)], exhausted=False),
                             GoogleManifest(), CacheOutcome(), tmp_path,
                             [_asset("f", "m")], metadata_item_count=757)


def test_safe01_empty_frame_listing_aborts():
    with pytest.raises(SafeSyncError, match="frame asset listing is EMPTY"):
        run_google_sync_plan(_listing([_item(1)]), GoogleManifest(),
                             CacheOutcome(), Path("/tmp"), [])


def test_video_delta_reported_through_the_plan(tmp_path):
    listing = _listing([_item(1), _item(2), _item(3)])
    manifest = _manifest_for(1, 2, 3)
    frame_assets = [_asset(f"frame-{n}", get_md5(f"photo-{n}".encode()))
                    for n in (1, 2, 3)]
    _, _, videos = run_google_sync_plan(
        listing, manifest, CacheOutcome(), tmp_path / "cache", frame_assets,
        metadata_item_count=5)
    assert videos == 2


def test_format_plan_report_counts_videos_and_redacts(tmp_path):
    listing = _listing([_item(1)])
    manifest = _manifest_for(1)
    frame_assets = [_asset("frame-x", get_md5(b"photo-1"), selected=False)]
    plan, failures, videos = run_google_sync_plan(
        listing, manifest, CacheOutcome(), tmp_path, frame_assets,
        metadata_item_count=4)
    report = format_plan_report(plan, failures, videos)
    assert "1 to re-show" in report
    assert "0 to hide" in report
    assert "Videos skipped: 3" in report
    # no unredacted full id anywhere, and no item lines when nothing uploads
    assert _gid(1) not in report
    assert "Upload candidates" not in report


def test_compute_plan_imported_not_forked():
    """CSE-03/05 structural pin: gsync reuses sync.compute_plan — no diff
    logic is copied into the module."""
    import ast
    src_path = (Path(__file__).resolve().parent.parent / "pushframe" / "gsync.py")
    tree = ast.parse(src_path.read_text())
    calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call)
             and isinstance(n.func, ast.Name)]
    assert any(c.func.id == "compute_plan" for c in calls)


# --- 2026-10-12 review quick fixes: B1 (cache dir expanduser) + B2 (unmanaged) ---


def test_default_cache_dir_is_absolute_under_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    result = default_cache_dir("TOKEN")
    assert result == tmp_path / ".config" / "pushframe" / "google-cache" / "TOKEN"
    assert result.is_absolute()
    assert "~" not in str(result)


def test_no_unexpanded_tilde_path_literals_in_package():
    """B1 guard: a `Path("~...")` literal is only legal when expanded on the
    same line or held in a module-level UPPER_CASE constant whose consumers
    expand it."""
    import re
    pkg = Path(__file__).resolve().parent.parent / "pushframe"
    literal = re.compile(r"""Path\(\s*['"]~""")
    constant = re.compile(r"^[A-Z_]+\s*=\s*Path\(")
    offenders = []
    for py in sorted(pkg.rglob("*.py")):
        for no, line in enumerate(py.read_text().splitlines(), 1):
            text = line.strip()
            if text.startswith("#") or not literal.search(text):
                continue
            if "expanduser" in text or constant.match(text):
                continue
            offenders.append(f"{py.relative_to(pkg.parent)}:{no}: {text}")
    assert offenders == []


def test_compute_plan_lists_visible_hashless_assets_as_unmanaged():
    visible = _asset("frame-video-v", None)
    hidden = _asset("frame-video-h", None, selected=False)
    kept = _asset("frame-kept", get_md5(b"photo-1"))
    plan = compute_plan({get_md5(b"photo-1"): [Path("a.jpg")]},
                        [visible, hidden, kept])
    assert len(plan.unmanaged_visible) == 1
    assert plan.unmanaged_visible[0] is visible
    assert plan.frame_no_hash == 2
    assert plan.unchanged == 1
    assert plan.to_delete == []
    assert plan.to_reshow == []
    assert plan.already_hidden == 0


def _unmanaged_plan(n: int):
    assets = [_asset(f"frame-nohash-{i}", None) for i in range(n)]
    return compute_plan({}, assets)


def test_format_plan_report_names_unmanaged_visible():
    plan = _unmanaged_plan(1)
    report = format_plan_report(plan, [], None)
    assert ("1 visible photo(s) on the frame have no content hash and are "
            "NOT managed by the mirror") in report
    assert "frame-nohash-0" not in report
    detailed = format_plan_report(plan, [], None, detail_ids=True)
    line = [l for l in detailed.splitlines() if "frame-nohash-0" in l]
    assert len(line) == 1 and "(taken " in line[0]
    assert "NOT managed" not in format_plan_report(_unmanaged_plan(0), [], None)


def test_noop_message_does_not_claim_a_perfect_mirror_when_unmanaged():
    clean = SimpleNamespace(unchanged=3, already_hidden=1, unmanaged_visible=[])
    assert format_noop_message(clean) == (
        "Nothing to do \u2014 the frame already mirrors the album "
        "(3 unchanged, 1 already hidden).")
    dirty = SimpleNamespace(unchanged=3, already_hidden=1,
                            unmanaged_visible=[object(), object()])
    msg = format_noop_message(dirty)
    assert msg.startswith("Nothing to do")
    assert "already mirrors" not in msg
    assert "2" in msg and "NOT managed by the mirror" in msg


# --- quick-261014-nim (NIM-S3 / NIM-B4) --------------------------------------

def test_manifest_drift_names_items_and_carries_ids(tmp_path):
    from pushframe.google.redaction import redact_link
    listing = _listing([_item(1), _item(2), _item(3)])
    manifest = _manifest_for(1, 2, 3)
    before = dict(manifest.entries)
    frame_assets = [_asset(f"frame-{n}", get_md5(f"photo-{n}".encode()))
                    for n in (1, 3)]
    with pytest.raises(SafeSyncError) as exc:
        run_google_sync_plan(listing, manifest, CacheOutcome(), tmp_path,
                             frame_assets)
    e = exc.value
    assert e.drifted_ids == (_gid(2),)
    assert str(e).startswith("manifest claims an upload")
    assert "1 item" in str(e) and redact_link(_gid(2)) in str(e)
    assert _gid(2) not in str(e)
    assert manifest.entries == before          # the pure half never mutates
    # two drifted items -> both, in listing order
    with pytest.raises(SafeSyncError) as exc:
        run_google_sync_plan(listing, manifest, CacheOutcome(), tmp_path,
                             [frame_assets[0]])
    assert exc.value.drifted_ids == (_gid(2), _gid(3))


def test_other_safe_sync_errors_have_no_drift_ids():
    with pytest.raises(SafeSyncError) as exc:
        run_google_sync_plan(_listing([]), GoogleManifest(), CacheOutcome(),
                             Path("/tmp"), [_asset("f", "m")])
    assert exc.value.drifted_ids == ()


def test_format_drift_remedy_wording():
    from pushframe.gsync import format_drift_remedy
    text = format_drift_remedy(2, evicted=True)
    assert "forgot 2" in text and "re-download" in text
    assert "re-upload" in text and "nothing is hidden or deleted" in text
    text = format_drift_remedy(1, evicted=False)
    assert "--apply" in text and "this dry-run changed nothing" in text


def test_default_cache_dir_refuses_unsafe_token():
    for bad in ("../x", "a/b"):
        with pytest.raises(SafeSyncError):
            default_cache_dir(bad)


def test_failure_lines_never_print_unsafe_ids():
    from pushframe.google.redaction import redact_link
    plan = compute_plan({}, [_asset("f", "m")])
    text = format_plan_report(plan, [("a\nb", "boom"), (_gid(1), "bang")],
                              None)
    assert "(unsafe media id)" in text
    assert "a\nb" not in text
    assert redact_link(_gid(1)) in text


# --- wire watch seams (quick-261014-tlx) ---------------------------------------

def test_safe_sync_error_kinds():
    assert SafeSyncError.empty_listing().kind == "listing:empty"
    assert SafeSyncError.truncated_listing().kind == "listing:truncated"
    assert SafeSyncError.listing_below_metadata(3, 757).kind == \
        "listing:below-metadata"
    assert SafeSyncError.empty_frame_listing().kind == "frame:empty-listing"
    assert SafeSyncError.manifest_drift(()).kind == "manifest:drift"
    assert SafeSyncError("x").kind == "other"


def test_pure_half_never_touches_wire_state(tmp_path, monkeypatch):
    """TLX-4: check_listing_trust / run_google_sync_plan stay pure."""
    from pushframe.google import wire

    def boom(*a, **k):
        raise AssertionError("pure half touched the wire state")

    monkeypatch.setattr(wire.WireWatch, "__init__", boom)
    monkeypatch.setattr(wire, "state_root", boom)
    check_listing_trust(_listing([_item(1)]), 1)
    with pytest.raises(SafeSyncError):
        check_listing_trust(_listing([]), None)
    listing = _listing([_item(1), _item(2)])
    plan, failures, videos = run_google_sync_plan(
        listing, _manifest_for(1, 2),
        CacheOutcome(), tmp_path / "cache",
        [_asset(f"frame-{n}", get_md5(f"photo-{n}".encode())) for n in (1, 2)])
    assert plan.unchanged == 2


# --- quick-261205-90i: removal scoped to the album's tracked photos ----------

OTHER_ALBUM = "AF1QipFAKEalbum" + "0" * 30 + "2"


def _md5_n(n: int) -> str:
    return get_md5(f"photo-{n}".encode())


def _mixed_fixture(cache_dir: Path):
    """Listing 1, 3, 4. Frame: 1 unchanged, 2 tracked + removed from the
    album, 3 hidden but wanted (re-show), one visible and one hidden photo
    pushframe never tracked; item 4 is a new upload."""
    listing = _listing([_item(1), _item(3), _item(4)])
    manifest = _manifest_for(1, 2, 3)
    frame_assets = [
        _asset("frame-1", _md5_n(1)),
        _asset("frame-2", _md5_n(2)),
        _asset("frame-3", _md5_n(3), selected=False),
        _asset("phone-visible", get_md5(b"phone-visible")),
        _asset("phone-hidden", get_md5(b"phone-hidden"), selected=False),
    ]
    return listing, manifest, _staged(4, cache_dir), frame_assets


def _plan_for(tmp_path, listing, manifest, staged, frame_assets, **kw):
    plan, _, _ = run_google_sync_plan(
        listing, manifest, staged, tmp_path, frame_assets, **kw)
    return plan


def test_default_scope_differs_from_strict_only_in_removals(tmp_path):
    fixture = _mixed_fixture(tmp_path)
    default = _plan_for(tmp_path, *fixture, album_share_token=ALBUM)
    strict = _plan_for(tmp_path, *fixture, album_share_token=ALBUM,
                       strict_mirror=True)
    assert default.to_upload == strict.to_upload
    assert len(default.to_upload) == 1
    assert [a.id for a in default.to_reshow] == [a.id for a in strict.to_reshow]
    assert [a.id for a in default.to_reshow] == ["frame-3"]
    assert default.unchanged == strict.unchanged == 1
    assert default.already_hidden == strict.already_hidden == 1
    assert [a.id for a in default.to_delete] == ["frame-2"]
    assert [a.id for a in strict.to_delete] == ["frame-2", "phone-visible"]
    assert {a.id for a in default.to_delete} <= {a.id for a in strict.to_delete}
    assert (len(default.to_delete) + len(default.untracked_visible)
            == len(strict.to_delete))
    assert [a.id for a in default.untracked_visible] == ["phone-visible"]
    assert strict.untracked_visible == []


@pytest.mark.parametrize("manifest,token", [
    (None, ALBUM),
    (GoogleManifest(), ALBUM),
    (_manifest_for(1, 2), None),
    (_manifest_for(1, 2), OTHER_ALBUM),
], ids=["no-manifest", "empty-manifest", "no-token", "other-token"])
def test_nothing_tracked_hides_nothing(tmp_path, manifest, token):
    listing = _listing([_item(1)])
    frame_assets = [_asset("frame-1", _md5_n(1)),
                    _asset("frame-2", _md5_n(2)),
                    _asset("phone", get_md5(b"phone-photo"))]
    plan = _plan_for(tmp_path, listing, manifest, _staged(1, tmp_path),
                     frame_assets, album_share_token=token)
    assert plan.to_delete == []
    assert [a.id for a in plan.untracked_visible] == ["frame-2", "phone"]


def _left_visible_plan(n: int):
    plan = compute_plan({}, [])
    plan.untracked_visible = [_asset(f"phone-{i}", get_md5(f"p{i}".encode()))
                              for i in range(n)]
    return plan


def test_format_plan_report_counts_left_visible_without_ids():
    from pushframe import report as report_mod
    text = format_plan_report(_left_visible_plan(2), [], None, detail_ids=True)
    lines = [ln for ln in text.splitlines() if ln.startswith("Left visible:")]
    assert len(lines) == 1
    assert lines[0].startswith("Left visible: 2 photo(s)")
    assert "--strict-mirror" in lines[0]
    assert "phone-0" not in text and "phone-1" not in text
    assert not [m for m in report_mod._PROBLEM_MARKERS if m in text]
    assert report_mod.should_send("ERROR", 0, text) is False


def test_format_plan_report_has_no_left_visible_line_without_such_photos():
    strict = compute_plan({}, [])
    assert "Left visible" not in format_plan_report(strict, [], None)
    bare = SimpleNamespace(to_upload=[], to_reshow=[], to_delete=[],
                           unchanged=0, already_hidden=0)
    assert "Left visible" not in format_plan_report(bare, [], None)


def _noop_plan(*, unmanaged: int = 0, untracked: int = 0):
    return SimpleNamespace(unchanged=3, already_hidden=1,
                           unmanaged_visible=[object()] * unmanaged,
                           untracked_visible=[object()] * untracked)


def test_noop_message_clean_plan_is_unchanged():
    assert format_noop_message(_noop_plan()) == (
        "Nothing to do \u2014 the frame already mirrors the album "
        "(3 unchanged, 1 already hidden).")


def test_noop_message_counts_photos_left_visible():
    from pushframe import report as report_mod
    msg = format_noop_message(_noop_plan(untracked=7))
    assert msg == (
        "Nothing to do for the album (3 unchanged, 1 already hidden) \u2014 "
        "7 other visible photo(s) on the frame were not sent from this album "
        "by pushframe and are left as they are.")
    assert "already mirrors the album" not in msg
    assert report_mod.should_send("ERROR", 0, msg) is False


def test_noop_message_with_unmanaged_and_left_visible_names_both():
    msg = format_noop_message(_noop_plan(unmanaged=2, untracked=5))
    assert msg.startswith(format_noop_message(_noop_plan(unmanaged=2)))
    assert "NOT managed by the mirror" in msg
    assert msg.endswith(
        " 5 other visible photo(s) were not sent from this album by pushframe "
        "and are left as they are.")
    assert "already mirrors the album" not in msg
