"""Offline tests for the google-sync mutating half (phase 18 plan 18-03).

End-to-end over a combined offline harness: an Aura-side `offline_aura` (frame
assets, login, batch_update/exclude_asset fakes via tests/offline.py) plus a
Google-side MockTransport (album listing ds:5 + snAcKc page + =d routes).
Proves: structural dry-run (zero mutating calls), apply with manifest
persistence ONLY for progress-confirmed uploads, prune after apply, SAFE-02
threshold gate (both counts echoed, nothing executed on non-y), env override.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pushframe.aws.s3client import get_md5  # noqa: E402
from pushframe import gsync as gsync_module  # noqa: E402
from pushframe.gsync import (  # noqa: E402
    GOOGLE_SYNC_REMOVAL_THRESHOLD,
    run_google_sync,
)
from tests.offline import offline_aura  # noqa: E402,F401  (fixture)

ALBUM_ID = "AF1QipFAKEalbum" + "0" * 30 + "1"
PAGE_KEY = "FAKEPAGEKEY0001"

HOME_HTML = (
    "<html><body><script>window.WIZ_global_data = "
    '{"SNlM0e": "SYNTH-AT", "FdrFJe": "12345", "cfb2h": "boq_test_bl", '
    '"oPEP7c": "someone@example.com"};</script></body></html>'
)
COOKIES = [{"name": "SID", "value": "fake-sid", "domain": ".google.com", "path": "/"}]


def _gid(n: int) -> str:
    return f"AF1QipFAKEitem{n:06d}" + "0" * 30


def _rpc_item(n: int) -> list:
    return [_gid(n), [f"https://lh3.googleusercontent.com/pw/FAKE{n:06d}" + "0" * 30,
                      100 + n, 200 + n], 1_700_000_000_000 + n]


def _snackc_response(next_token: str | None, ns: tuple[int, ...] = (1, 2, 3)) -> str:
    payload = [[_rpc_item(n) for n in ns]]
    if next_token:
        payload.append([next_token])
    inner = json.dumps(payload, separators=(",", ":"))
    line = json.dumps([["wrb.fr", "snAcKc", inner, None, "generic"]],
                      separators=(",", ":"))
    return ")]}'\n\n" + line + "\n"


def _snackc_response_akfe(ns: tuple[int, ...] = (1, 2, 3)) -> str:
    """Live 2026-10-14 inner: [None, items, "" (end), META, None, n]."""
    items = [_rpc_item(n) for n in ns]
    meta = ["FAKE album"] + [None] * 41
    inner = json.dumps([None, items, "", meta, None, len(items)],
                       separators=(",", ":"))
    line = json.dumps([["wrb.fr", "snAcKc", inner, None, None, None, "generic"]],
                      separators=(",", ":"))
    return ")]}'\n\n" + line + "\n"


class _GoogleRouter:
    """Album listing (ds:5, one 'Cadre'-like album) + batch-1 snAcKc + =d.

    `listing_ns` overrides the snAcKc page's item numbers (a trimmed listing
    drives the SAFE-02 mass-hide test). The ds:5 metadata count is 3 unless
    `metadata_count` says otherwise (the video-delta test)."""

    def __init__(self, *, item_bodies: dict[int, bytes] | None = None,
                 fail_downloads: set[int] | None = None,
                 listing_ns: tuple[int, ...] = (1, 2, 3),
                 metadata_count: int = 3, wire: str = "legacy"):
        self.wire = wire  # "legacy" ([[items]]) | "akfe" (inner[2] cursor)
        self.metadata_count = metadata_count
        self.rpc_posts = 0
        self.item_bodies = item_bodies or {}
        self.fail_downloads = fail_downloads or set()
        self.listing_ns = listing_ns
        self.download_requests: list[str] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET" and path == "/":
            return httpx.Response(200, text=HOME_HTML)
        if request.method == "GET" and path == "/albums":
            row_id = "AF1QipFAKErow00" + "0" * 30
            key_b64 = "RkFLRVBBR0VLRVkwMDAx"  # b64("FAKEPAGEKEY0001")
            # live-proven row shape: share token sits at index 8, >=9 elements
            entry = [4, "Cadre", [["2026-01-01"]], self.metadata_count, 1, key_b64, None, None, ALBUM_ID]
            card = [row_id, ["https://lh3.example/cover", 100, 100], None, None,
                    {"72930366": entry}]
            ds5 = [[card]]
            html = ("<html><body><script>AF_initDataCallback({key: 'ds:5', "
                    "hash: '1', data:" + json.dumps(ds5) + "});</script>"
                    "</body></html>")
            return httpx.Response(200, text=html)
        if request.method == "POST" and "batchexecute" in path:
            self.rpc_posts += 1
            if self.wire == "akfe":
                return httpx.Response(200, text=_snackc_response_akfe(self.listing_ns))
            return httpx.Response(200, text=_snackc_response(None, self.listing_ns))
        if request.method == "GET" and path.endswith("=d"):
            import re as _re
            m = _re.search(r"FAKE(\d{6})", path)
            n = int(m.group(1))
            self.download_requests.append(path)
            if n in self.fail_downloads:
                return httpx.Response(500, text="exploded")
            body = self.item_bodies.get(n, _jpeg(n))
            return httpx.Response(200, content=body)
        return httpx.Response(404)


def _google_session(router: _GoogleRouter):
    from pushframe.google.client import GoogleSession
    return GoogleSession(COOKIES, transport=httpx.MockTransport(router.handler))


# --- Aura-side fakes -------------------------------------------------------

class _FakeFrame:
    def __init__(self, frame_id="frame-1", name="Cadre de Fabrice"):
        self.id = frame_id
        self.name = name


class _FakeAura:
    """Minimal Aura stand-in: login/get_frames/get_all_assets + the write
    seams execute_plan touches (asset_api.batch_update ack-all + the 401
    asset probe). execute_plan itself is the REAL v2.0 code — the fake only
    replaces the network endpoints."""

    def __init__(self, assets: list):
        from pushframe.api.assetApi import BatchUpdateResult
        self._assets = assets
        self.login_called = False
        self.batch_calls: list = []
        self.select_calls: list = []
        self.exclude_calls: list = []

        def _get_frames():
            return [_FakeFrame()]

        def _select_asset(frame_id, items):
            items = items if isinstance(items, list) else [items]
            self.select_calls.append(items)
            return 0

        def _exclude_asset(frame_id, items):
            items = items if isinstance(items, list) else [items]
            self.exclude_calls.append(items)
            return 0

        def _batch_update(items):
            from pushframe.models.asset import AssetPartialId
            items = items if isinstance(items, list) else [items]
            self.batch_calls.append(items)
            lids = [item.local_identifier for item in items]
            successes = [{'id': f'new-{lid}', 'local_identifier': lid}
                         for lid in lids]
            return BatchUpdateResult(lids, [AssetPartialId(**s) for s in successes], [])

        self.frame_api = type("FA", (), {
            "get_frames": staticmethod(_get_frames),
            "select_asset": staticmethod(_select_asset),
            "exclude_asset": staticmethod(_exclude_asset),
        })()
        self.asset_api = type("AA", (), {
            "batch_update": staticmethod(_batch_update),
            "get_asset_by_local_identifier": staticmethod(lambda lid: None),
        })()

    def login(self):
        self.login_called = True

    def get_all_assets(self, frame_id, **kwargs):  # progress kwarg (261018-evx)
        return self._assets


class _FakeS3:
    def upload_file(self, data, extension):
        return f"fake-{get_md5(data)[:6]}.jpg", get_md5(data)


class _FakeSQS:
    def get_queue_url(self, frame_id):
        return "https://sqs.fake/queue"

    def receive_message(self, queue_url, **kwargs):
        return {"Messages": []}


class _WaityBudget:
    """Budget whose first acquire waits (0.75/min-like pacing) so the
    on_wait protocol path is exercised end-to-end through gsync."""

    def __init__(self):
        self._calls = 0

    def acquire(self, n, *, wait, max_wait, now, sleep, on_wait=None):
        self._calls += 1
        if self._calls == 1 and on_wait:
            on_wait(3.0)  # one live countdown tick
        sleep(0)

    def reconcile_tripped(self, now):
        pass

    def save(self):
        pass


def _jpeg(n: int) -> bytes:
    """Deterministic, PIL-decodable JPEG — _prep_upload decodes the bytes
    (data_uti comes from the decoded format, not the filename), so staged
    bytes must be real images for the upload path to proceed. Distinct bytes
    for every n: the JPEG comment segment carries n (neighbouring colours
    alone can compress to identical bytes)."""
    import io
    from PIL import Image
    buf = io.BytesIO()
    Image.new('RGB', (4, 4), (n % 255, 0, 0)).save(
        buf, format='JPEG', comment=f'pushframe-test-jpeg-{n}'.encode())
    return buf.getvalue()


def _mpo(n: int) -> bytes:
    """A real 2-frame MPO container (stereo/3D JPEG) whose primary view is
    a distinct color — the bytes Google Photos serves for stereo shots."""
    import io
    from PIL import Image
    primary = Image.new('RGB', (4, 4), (n % 255, 50, 100))
    second = Image.new('RGB', (4, 4), (200, 30, n % 255))
    buf = io.BytesIO()
    primary.save(buf, format='MPO', save_all=True, append_images=[second])
    return buf.getvalue()


def _assets_for(n: int, *, hidden: bool = False):
    from pushframe.models.asset import Asset
    return [Asset.model_construct(id=f"frame-{i}", md5_hash=get_md5(_jpeg(i)),
                                  taken_at="2024-03-11T12:00:00.000Z", selected=not hidden)
            for i in range(1, n + 1)]


# --- tests -----------------------------------------------------------------

def test_jpeg_helper_bytes_are_distinct_per_n():
    """Distinct photos need distinct md5s: identical bytes would alias two
    photos in the content-hash diff."""
    import io
    from PIL import Image
    assert len({get_md5(_jpeg(n)) for n in range(300)}) == 300
    assert len({get_md5(_photo(n)) for n in range(1, 13)}) == 12
    assert Image.open(io.BytesIO(_jpeg(7))).format == 'JPEG'

def test_tokenless_full_page_twice_fails_loud_before_any_frame_contact(
        tmp_path, capsys, monkeypatch):
    """2026-10-13 incident shape (b) end to end: a FULL tokenless page that
    persists across the single retry while the album metadata says 757 ->
    exit 1 `NOT exhausted cleanly`, no download, no frame write."""
    monkeypatch.setattr("pushframe.google.enumerate.PAGE_SIZE", 3)
    router = _GoogleRouter(metadata_count=757)
    aura = _FakeAura(_assets_for(3))
    rc = run_google_sync("Cadre", "Fabrice", apply=True, yes=True,
                         session=_google_session(router), aura=aura,
                         s3_client=_FakeS3(), sqs_client=_FakeSQS(),
                         cache_dir=tmp_path / "cache",
                         manifest_path=tmp_path / "manifest.json")
    out = capsys.readouterr().out
    assert rc == 1
    assert "google-sync failed: album listing is NOT exhausted cleanly" in out
    assert "Videos skipped" not in out
    assert "Plan:" not in out
    assert router.rpc_posts == 2        # expected_count wired: one retry
    assert router.download_requests == []
    assert aura.batch_calls == aura.select_calls == aura.exclude_calls == []


def test_dry_run_prints_plan_and_executes_nothing(tmp_path, capsys):
    router = _GoogleRouter()
    aura = _FakeAura(_assets_for(1))  # frame has photo-1 already
    rc = run_google_sync("Cadre", "Fabrice", session=_google_session(router),
                         aura=aura, cache_dir=tmp_path / "cache",
                         manifest_path=tmp_path / "manifest.json")
    out = capsys.readouterr().out
    assert rc == 0
    assert "Plan: 2 to upload" in out
    assert "Videos skipped: 0" in out  # metadata count = 3 on the fake's ds:5
    assert "1 unchanged" in out  # item 1 is already on the frame
    assert "0 to hide" in out  # dry run printed a plan, executed nothing


def test_google_sync_listing_page_lines_and_sqs_poll_tick(tmp_path, capsys):
    """The display sweep (261018-evx, review A2+A3): the gsync album listing
    prints the same `listing page N:` lines google-album does (the 500+
    albums spend seconds paging before the Downloading bar starts), and the
    per-chunk best-effort SQS poll is named in the Applying bar instead of
    freezing the last postfix for the poll's wait."""
    bodies = {2: _jpeg(2), 3: _jpeg(3)}
    router = _GoogleRouter(item_bodies=bodies)
    aura = _FakeAura(_assets_for(1))
    rc = run_google_sync("Cadre", "Fabrice", apply=True, yes=True,
                         session=_google_session(router), aura=aura,
                         s3_client=_FakeS3(), sqs_client=_FakeSQS(),
                         cache_dir=tmp_path / "cache",
                         manifest_path=tmp_path / "manifest.json")
    assert rc == 0
    out = capsys.readouterr().out
    assert "listing page 1: 3 photos (3 total)" in out
    # Barre tqdm désactivée hors tty : le tick SQS sort en stdout (fallback
    # print, runs planifiés compris)
    assert "SQS poll" in out


def test_apply_uploads_hides_persists_manifest_and_prunes(tmp_path, capsys):
    bodies = {2: _jpeg(2), 3: _jpeg(3)}
    router = _GoogleRouter(item_bodies=bodies)
    aura = _FakeAura(_assets_for(1))
    rc = run_google_sync("Cadre", "Fabrice", apply=True, yes=True,
                         session=_google_session(router), aura=aura,
                         s3_client=_FakeS3(), sqs_client=_FakeSQS(),
                         cache_dir=tmp_path / "cache",
                         manifest_path=tmp_path / "manifest.json")
    assert rc == 0
    out = capsys.readouterr().out
    assert "Applied: 2 uploaded" in out
    manifest = json.loads((tmp_path / "manifest.json").read_text())
    # item 1 was never uploaded this run but the frame's own listing proves
    # it holds that md5 — its entry persists too (steady-state memory)
    assert set(manifest) == {_gid(1), _gid(2), _gid(3)}
    assert manifest[_gid(2)]["md5_hash"] == get_md5(_jpeg(2))
    # prune emptied the staged files (all are manifest-backed now)
    assert list((tmp_path / "cache").iterdir()) == []


def test_mpo_upload_persists_the_uploaded_bytes_md5_not_the_container(tmp_path, capsys):
    """The 5.1.10 live regression (the two Cadre MPO items): an MPO item
    uploads its FIRST frame re-encoded as JPEG, so the frame's md5 for it is
    the re-encoded bytes' md5 — NOT the staged container's. The manifest
    must persist the uploaded md5: with the container md5 persisted, the
    next run demanded that md5, found it absent (sentinel path), and tripped
    the manifest-drift safety gate, hard-blocking every later run."""
    import io
    from PIL import Image
    router = _GoogleRouter(item_bodies={2: _mpo(2)})
    aura = _FakeAura(_assets_for(1))
    rc = run_google_sync("Cadre", "Fabrice", apply=True, yes=True,
                         session=_google_session(router), aura=aura,
                         s3_client=_FakeS3(), sqs_client=_FakeSQS(),
                         cache_dir=tmp_path / "cache",
                         manifest_path=tmp_path / "manifest.json")
    assert rc == 0
    out = capsys.readouterr().out
    assert "Applied: 2 uploaded" in out   # items 2 (MPO) and 3 (plain JPEG)
    manifest = json.loads((tmp_path / "manifest.json").read_text())
    persisted = manifest[_gid(2)]["md5_hash"]
    container_md5 = get_md5(_mpo(2))
    assert persisted != container_md5          # NOT the container's md5
    # It IS the first frame's re-encoded JPEG md5 (what _FakeS3 received).
    from PIL import Image as PILImage
    im = PILImage.open(io.BytesIO(_mpo(2)))
    im.seek(0)
    buf = io.BytesIO()
    im.convert('RGB').save(buf, 'JPEG', quality=95)
    assert persisted == get_md5(buf.getvalue())


def _webp(n: int) -> bytes:
    import io
    from PIL import Image
    buf = io.BytesIO()
    # lossless: distinct colours must give distinct bytes (one want per md5)
    Image.new('RGB', (4, 4), (n * 30 % 255, n * 7 % 255, 200)).save(
        buf, format='WEBP', lossless=True)
    return buf.getvalue()


def _gif(n: int) -> bytes:
    """A 2-frame animated GIF (a Google Photos 'animation')."""
    import io
    from PIL import Image
    a = Image.new('RGB', (4, 4), (n % 255, 0, 0))
    b = Image.new('RGB', (4, 4), (0, 0, n % 255))
    buf = io.BytesIO()
    a.save(buf, format='GIF', save_all=True, append_images=[b], duration=100)
    return buf.getvalue()


def test_unsupported_items_are_skipped_named_and_never_abort_the_apply(tmp_path, capsys):
    """venus 2026-10-20 (debug breaker-counts-per-item-errors): items whose
    content pushframe cannot upload must NOT trip the lockout breaker — the
    run completes, the uploadable items land, the skipped ones are named
    (and get no manifest entry), and no lockout advice is printed."""
    ns = tuple(range(1, 9))                     # 1 on frame, 2-7 WebP, 8 JPEG
    bodies = {n: _webp(n) for n in range(2, 8)}
    bodies[8] = _jpeg(8)
    router = _GoogleRouter(item_bodies=bodies, listing_ns=ns, metadata_count=8)
    aura = _FakeAura(_assets_for(1))
    rc = run_google_sync("Cadre", "Fabrice", apply=True, yes=True,
                         session=_google_session(router), aura=aura,
                         s3_client=_FakeS3(), sqs_client=_FakeSQS(),
                         cache_dir=tmp_path / "cache",
                         manifest_path=tmp_path / "manifest.json")
    out = capsys.readouterr().out
    assert rc == 0
    assert "consecutive write failures" not in out
    assert "60+ min" not in out
    assert "Applied: 1 uploaded" in out
    assert "6 item(s) SKIPPED" in out
    assert out.count("Unsupported image format: WEBP") == 6
    assert "upload(s) FAILED" not in out
    manifest = json.loads((tmp_path / "manifest.json").read_text())
    assert _gid(8) in manifest
    assert not any(_gid(n) in manifest for n in range(2, 8))


def test_gif_items_upload_as_first_frame_jpeg_and_persist_the_sent_md5(tmp_path, capsys):
    """The venus album's real content: GIFs now upload (first frame as
    JPEG, the MPO path) and the manifest persists the md5 of the bytes
    actually sent, so the next run sees them as held (no drift)."""
    import io
    from PIL import Image
    ns = tuple(range(1, 8))                     # 1 on frame, 2-6 GIF, 7 JPEG
    bodies = {n: _gif(n) for n in range(2, 7)}
    bodies[7] = _jpeg(7)
    router = _GoogleRouter(item_bodies=bodies, listing_ns=ns, metadata_count=7)
    aura = _FakeAura(_assets_for(1))
    rc = run_google_sync("Cadre", "Fabrice", apply=True, yes=True,
                         session=_google_session(router), aura=aura,
                         s3_client=_FakeS3(), sqs_client=_FakeSQS(),
                         cache_dir=tmp_path / "cache",
                         manifest_path=tmp_path / "manifest.json")
    out = capsys.readouterr().out
    assert rc == 0
    assert "Applied: 6 uploaded" in out
    assert "SKIPPED" not in out
    manifest = json.loads((tmp_path / "manifest.json").read_text())
    im = Image.open(io.BytesIO(_gif(2)))
    im.seek(0)
    buf = io.BytesIO()
    im.convert('RGB').save(buf, 'JPEG', quality=95)
    assert manifest[_gid(2)]["md5_hash"] == get_md5(buf.getvalue())
    assert manifest[_gid(2)]["md5_hash"] != get_md5(_gif(2))


def test_failed_download_never_reaches_manifest(tmp_path, capsys):
    router = _GoogleRouter(item_bodies={2: _jpeg(2)}, fail_downloads={3})
    aura = _FakeAura(_assets_for(1))
    rc = run_google_sync("Cadre", "Fabrice", apply=True, yes=True,
                         session=_google_session(router), aura=aura,
                         s3_client=_FakeS3(), sqs_client=_FakeSQS(),
                         cache_dir=tmp_path / "cache",
                         manifest_path=tmp_path / "manifest.json")
    out = capsys.readouterr().out
    assert rc == 0
    assert "1 download(s) failed" in out
    manifest = json.loads((tmp_path / "manifest.json").read_text())
    assert _gid(3) not in manifest  # SAFE-04: failed download not persisted
    # a failed download leaves NO file (18-01 contract); 'kept for retry'
    # means the FAILURE is recorded, so the next run re-attempts item 3


def test_apply_batch_size_flows_to_execute_plan(tmp_path, capsys):
    """Phase 23.5 (venus): the trip trips on per-batch volume (doctor's 1-item
    write PASSED seconds before a 50-item chunk 401'd). --batch-size lets an
    operator stay under the detection threshold; the value must reach
    execute_plan, not stop at the CLI."""
    bodies = {2: _jpeg(2), 3: _jpeg(3)}
    router = _GoogleRouter(item_bodies=bodies)
    aura = _FakeAura(_assets_for(1))

    seen = {}
    import pushframe.sync as sync_mod

    def spy_execute(plan, aura_, frame_id, **kwargs):
        seen['batch_size'] = kwargs.get('batch_size')
        from pushframe.sync import ExecutionResult
        return ExecutionResult(upload_succeeded=len(plan.to_upload))

    mp = pytest.MonkeyPatch()
    mp.setattr(sync_mod, 'execute_plan', spy_execute)
    try:
        rc = run_google_sync("Cadre", "Fabrice", apply=True, yes=True,
                             session=_google_session(router), aura=aura,
                             s3_client=_FakeS3(), sqs_client=_FakeSQS(),
                             cache_dir=tmp_path / "cache",
                             manifest_path=tmp_path / "manifest.json",
                             batch_size=10)
    finally:
        mp.undo()

    assert rc == 0
    assert seen['batch_size'] == 10


def test_apply_default_batch_size_stays_execute_plan_default(tmp_path, capsys):
    """No --batch-size → nothing forwarded → execute_plan's own default (50)
    rules (the phase-08 'defaults don't override' contract)."""
    bodies = {2: _jpeg(2), 3: _jpeg(3)}
    router = _GoogleRouter(item_bodies=bodies)
    aura = _FakeAura(_assets_for(1))

    seen = {}
    import pushframe.sync as sync_mod

    def spy_execute(plan, aura_, frame_id, **kwargs):
        seen['batch_size'] = kwargs.get('batch_size')
        from pushframe.sync import ExecutionResult
        return ExecutionResult(upload_succeeded=len(plan.to_upload))

    mp = pytest.MonkeyPatch()
    mp.setattr(sync_mod, 'execute_plan', spy_execute)
    try:
        rc = run_google_sync("Cadre", "Fabrice", apply=True, yes=True,
                             session=_google_session(router), aura=aura,
                             s3_client=_FakeS3(), sqs_client=_FakeSQS(),
                             cache_dir=tmp_path / "cache",
                             manifest_path=tmp_path / "manifest.json")
    finally:
        mp.undo()

    assert rc == 0
    assert seen.get('batch_size') is None   # not forwarded — default rules


def test_apply_wires_budget_wait_into_the_progress_bar(tmp_path, capsys):
    """Venus regression, phase 23.5: the 252 s/item the operator saw was the
    WRITE BUDGET waiting (bucket dry, 0.75/min refill) — and gsync never
    wired execute_plan's on_wait, so the bar sat silent at 7% looking dead.
    Contract: budget waits render into the progress bar as a live countdown.
    """
    bodies = {2: _jpeg(2), 3: _jpeg(3)}
    router = _GoogleRouter(item_bodies=bodies)
    aura = _FakeAura(_assets_for(1))

    captured = {'waits': 0}

    class SpyBar:
        def __init__(self, *a, **k):
            self.total = k.get('total')
        def update(self, n=1):
            pass
        def set_postfix_str(self, s):
            if 'cooldown' in s or 'budget' in s:
                captured['waits'] += 1
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False

    mp = pytest.MonkeyPatch()
    mp.setattr(gsync_module, 'tqdm', SpyBar)
    try:
        rc = run_google_sync("Cadre", "Fabrice", apply=True, yes=True,
                             session=_google_session(router), aura=aura,
                             s3_client=_FakeS3(), sqs_client=_FakeSQS(),
                             cache_dir=tmp_path / "cache",
                             manifest_path=tmp_path / "manifest.json",
                             budget=_WaityBudget())
    finally:
        mp.undo()

    assert rc == 0
    assert captured['waits'] >= 1, "budget waits never reached the progress bar"


def test_safe02_threshold_gate_aborts_on_non_yes(tmp_path, capsys):
    """Strict mirror: frame holds 10 photos but the album wants only item 1 →
    9 hides, far over the 20% threshold. The gate must echo BOTH counts and
    execute nothing on the non-y answer."""
    router = _GoogleRouter(listing_ns=(1,))
    aura = _FakeAura(_assets_for(10))
    rc = run_google_sync("Cadre", "Fabrice", apply=True, yes=False,
                         strict_mirror=True,
                         is_interactive=True, input_fn=lambda *_: "n",
                         session=_google_session(router),
                         aura=aura, s3_client=_FakeS3(), sqs_client=_FakeSQS(),
                         cache_dir=tmp_path / "cache",
                         manifest_path=tmp_path / "manifest.json")
    out = capsys.readouterr().out
    assert rc == 0
    assert "mass-hide safety threshold" in out and "9 of 10" in out
    assert "Aborted." in out
    # nothing was planned-persisted: no manifest file written on abort
    assert not (tmp_path / "manifest.json").exists()


def test_threshold_env_override_is_honored(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("AURA_GOOGLE_SYNC_REMOVAL_THRESHOLD", "1.1")
    from pushframe.gsync import _threshold
    assert _threshold() == 1.1
    assert GOOGLE_SYNC_REMOVAL_THRESHOLD == 0.2


def test_apply_requires_yes_non_interactive(tmp_path, capsys):
    router = _GoogleRouter()
    aura = _FakeAura(_assets_for(1))
    rc = run_google_sync("Cadre", "Fabrice", apply=True, yes=False,
                         is_interactive=False,
                         session=_google_session(router), aura=aura,
                         s3_client=_FakeS3(), sqs_client=_FakeSQS(),
                         cache_dir=tmp_path / "cache",
                         manifest_path=tmp_path / "manifest.json")
    out = capsys.readouterr().out
    assert rc == 1
    assert "--apply requires --yes when running non-interactively" in out


def test_second_run_zero_uploads_and_zero_downloads(tmp_path, capsys):
    """The steady-state proof through the full CLI path: after run 1, run 2
    downloads nothing (all manifest members) and uploads nothing."""
    bodies = {1: _jpeg(1), 2: _jpeg(2), 3: _jpeg(3)}
    aura = _FakeAura(_assets_for(3))
    mpath = tmp_path / "manifest.json"
    # run 1: sync everything
    run_google_sync("Cadre", "Fabrice", apply=True, yes=True,
                    session=_google_session(_GoogleRouter(item_bodies=bodies)),
                    aura=aura, s3_client=_FakeS3(), sqs_client=_FakeSQS(),
                    cache_dir=tmp_path / "cache", manifest_path=mpath)
    # run 2: same album, same frame — a no-op plan reports and stops
    router2 = _GoogleRouter(item_bodies=bodies)
    rc = run_google_sync("Cadre", "Fabrice", apply=True, yes=True,
                         session=_google_session(router2), aura=aura,
                         s3_client=_FakeS3(), sqs_client=_FakeSQS(),
                         cache_dir=tmp_path / "cache", manifest_path=mpath)
    out = capsys.readouterr().out
    assert rc == 0
    assert "Nothing to do" in out
    assert "Applied:" not in out  # no empty apply machinery
    assert router2.download_requests == []  # zero Google downloads (criterion 3)


def test_noop_plan_reports_and_stops_without_confirmation(tmp_path, capsys, monkeypatch):
    """A plan with nothing to do is a success, not a decision: report it and
    stop — no y/N, no empty Applying bar, no execute_plan call (before the
    fix, the steady-state run still ran the full mutating machinery on zero
    items, asking an operator to confirm an empty plan)."""
    import pushframe.sync as sync_mod

    def boom(*a, **k):
        raise AssertionError("execute_plan must not run on a no-op plan")

    def no_prompt(*a, **k):
        raise AssertionError("no-op plan must not prompt")

    monkeypatch.setattr(sync_mod, 'execute_plan', boom)
    aura = _FakeAura(_assets_for(3))  # frame already holds all 3 album items
    rc = run_google_sync("Cadre", "Fabrice", apply=True, yes=True,
                         input_fn=no_prompt,
                         session=_google_session(_GoogleRouter()),
                         aura=aura, s3_client=_FakeS3(), sqs_client=_FakeSQS(),
                         cache_dir=tmp_path / "cache",
                         manifest_path=tmp_path / "manifest.json")
    out = capsys.readouterr().out
    assert rc == 0
    assert "Nothing to do" in out
    assert "3 unchanged" in out
    assert "Applied:" not in out
    # already-held persistence + prune still run (the apply path's tail)
    manifest = json.loads((tmp_path / "manifest.json").read_text())
    assert set(manifest) == {_gid(1), _gid(2), _gid(3)}
    assert list((tmp_path / "cache").iterdir()) == []


def test_noop_non_interactive_apply_needs_no_yes(tmp_path, capsys):
    """The --yes gate protects mutations; a no-op plan mutates nothing, so a
    non-interactive apply of an empty plan must succeed — a scheduled
    steady-state night cannot be born failing."""
    aura = _FakeAura(_assets_for(3))
    rc = run_google_sync("Cadre", "Fabrice", apply=True, yes=False,
                         is_interactive=False,
                         session=_google_session(_GoogleRouter()),
                         aura=aura, s3_client=_FakeS3(), sqs_client=_FakeSQS(),
                         cache_dir=tmp_path / "cache",
                         manifest_path=tmp_path / "manifest.json")
    out = capsys.readouterr().out
    assert rc == 0
    assert "Nothing to do" in out
    assert "--apply requires --yes" not in out


@pytest.mark.parametrize("apply,yes,scheduled",
                         [(False, False, False), (True, True, False),
                          (True, True, True)])
def test_listing_below_metadata_fails_loud_in_every_mode(
        tmp_path, capsys, apply, yes, scheduled):
    """Incident shape (c): metadata 757 vs a cleanly-exhausted 3-item listing
    -> exit 1 in EVERY mode, no plan, no videos line, no frame contact."""
    router = _GoogleRouter(metadata_count=757)
    aura = _FakeAura(_assets_for(3))
    kwargs = dict(apply=apply, yes=yes, scheduled=scheduled)
    if apply:
        kwargs.update(s3_client=_FakeS3(), sqs_client=_FakeSQS())
    rc = run_google_sync("Cadre", "Fabrice", session=_google_session(router),
                         aura=aura, cache_dir=tmp_path / "cache",
                         manifest_path=tmp_path / "manifest.json", **kwargs)
    out = capsys.readouterr().out
    assert rc == 1
    assert ("google-sync failed: album metadata says 757 items, "
            "listing returned 3") in out
    assert "Videos skipped" not in out
    assert "Plan:" not in out
    assert "SKIPPED (--scheduled)" not in out
    assert router.download_requests == []
    assert aura.batch_calls == aura.select_calls == aura.exclude_calls == []


def test_video_delta_within_tolerance_still_plans(tmp_path, capsys):
    router = _GoogleRouter(metadata_count=5)
    aura = _FakeAura(_assets_for(3))
    rc = run_google_sync("Cadre", "Fabrice", session=_google_session(router),
                         aura=aura, cache_dir=tmp_path / "cache",
                         manifest_path=tmp_path / "manifest.json")
    out = capsys.readouterr().out
    assert rc == 0
    assert "Videos skipped: 2" in out
    assert "Plan:" in out


def test_link_target_borrows_listed_album_metadata(tmp_path, capsys):
    router = _GoogleRouter(metadata_count=757)
    aura = _FakeAura(_assets_for(3))
    rc = run_google_sync(f"https://photos.google.com/share/{ALBUM_ID}", "Fabrice",
                         session=_google_session(router), aura=aura,
                         cache_dir=tmp_path / "cache",
                         manifest_path=tmp_path / "manifest.json")
    out = capsys.readouterr().out
    assert rc == 1
    assert "album metadata says 757 items" in out


def _entries(mpath):
    from pushframe.google.manifest import GoogleManifest
    return GoogleManifest.load(mpath).entries


def test_manifest_drift_self_heals_over_two_apply_runs(tmp_path, capsys):
    """NIM-B4: photo deleted on the frame -> drift fails loud (dry-run says
    what --apply would do and changes nothing; --apply forgets exactly the
    drifted entry); the NEXT --apply run re-downloads and re-uploads it."""
    mpath = tmp_path / "manifest.json"
    common = dict(s3_client=_FakeS3(), sqs_client=_FakeSQS(),
                  cache_dir=tmp_path / "cache", manifest_path=mpath)
    bodies = {1: _jpeg(1), 2: _jpeg(2), 3: _jpeg(3)}
    # run 1: frame holds all three -> manifest records them, rc 0
    rc = run_google_sync("Cadre", "Fabrice", apply=True, yes=True,
                         session=_google_session(
                             _GoogleRouter(item_bodies=bodies)),
                         aura=_FakeAura(_assets_for(3)), **common)
    assert rc == 0
    assert set(_entries(mpath)) == {
        _gid(1), _gid(2), _gid(3)}
    capsys.readouterr()

    # the user deletes photo 2 in the Aura app
    def _frame_without_2():
        return _FakeAura([a for a in _assets_for(3) if a.id != "frame-2"])

    # run 2: dry-run -> rc 1, named, manifest byte-identical
    snapshot = mpath.read_bytes()
    aura = _frame_without_2()
    rc = run_google_sync("Cadre", "Fabrice", apply=False,
                         session=_google_session(
                             _GoogleRouter(item_bodies=bodies)),
                         aura=aura, **common)
    out = capsys.readouterr().out
    assert rc == 1
    assert "state drift" in out and "1 item" in out and "--apply" in out
    assert mpath.read_bytes() == snapshot
    assert aura.batch_calls == []

    # run 3: --apply forgets exactly that entry (0600), no frame write
    aura = _frame_without_2()
    rc = run_google_sync("Cadre", "Fabrice", apply=True, yes=True,
                         session=_google_session(
                             _GoogleRouter(item_bodies=bodies)),
                         aura=aura, **common)
    out = capsys.readouterr().out
    assert rc == 1
    assert "forgot 1" in out
    assert set(_entries(mpath)) == {_gid(1), _gid(3)}
    assert (mpath.stat().st_mode & 0o777) == 0o600
    assert aura.batch_calls == aura.select_calls == aura.exclude_calls == []

    # run 4: the next --apply run re-downloads item 2 only and re-uploads it
    router = _GoogleRouter(item_bodies=bodies)
    aura = _frame_without_2()
    rc = run_google_sync("Cadre", "Fabrice", apply=True, yes=True,
                         session=_google_session(router), aura=aura,
                         **common)
    out = capsys.readouterr().out
    assert rc == 0
    assert len(router.download_requests) == 1
    assert "FAKE000002" in router.download_requests[0]
    assert "Applied: 1 uploaded" in out
    assert _gid(2) in _entries(mpath)


# --- wire fingerprint (quick-261014-tlx, TLX-1) -------------------------------

WIRE_WARNING = "WARNING: Google response format changed"


def _dry_run(tmp_path, router, **kw):
    return run_google_sync("Cadre", "Fabrice", session=_google_session(router),
                           aura=_FakeAura(_assets_for(1)),
                           cache_dir=tmp_path / "cache",
                           manifest_path=tmp_path / "manifest.json", **kw)


def test_wire_fingerprint_silent_first_then_warns_once(tmp_path, capsys):
    from pushframe.google import wire
    assert _dry_run(tmp_path, _GoogleRouter()) == 0
    out = capsys.readouterr().out
    assert WIRE_WARNING not in out
    files = list((wire.state_root() / "google-wire").glob("album-*.json"))
    assert len(files) == 1
    assert (files[0].stat().st_mode & 0o777) == 0o600

    assert _dry_run(tmp_path, _GoogleRouter(wire="akfe")) == 0
    out = capsys.readouterr().out
    warn_lines = [ln for ln in out.splitlines() if ln.startswith(WIRE_WARNING)]
    assert len(warn_lines) == 1 and "inner" in warn_lines[0]
    assert "Plan:" in out and out.index(WIRE_WARNING) < out.index("Plan:")

    assert _dry_run(tmp_path, _GoogleRouter(wire="akfe")) == 0
    assert WIRE_WARNING not in capsys.readouterr().out


def test_failing_listing_stores_no_fingerprint(tmp_path, capsys):
    from pushframe.google import wire
    assert _dry_run(tmp_path, _GoogleRouter(metadata_count=757)) == 1
    files = list((wire.state_root() / "google-wire").glob("album-*.json")) \
        if (wire.state_root() / "google-wire").exists() else []
    for f in files:
        assert not json.loads(f.read_text()).get("fingerprint")


def test_unsaveable_wire_state_never_changes_the_sync(tmp_path, capsys, monkeypatch):
    from pushframe.google import wire
    blocker = tmp_path / "blocker"
    blocker.write_text("a file, not a dir")
    monkeypatch.setattr(wire, "STATE_ROOT_OVERRIDE", blocker / "sub")
    assert _dry_run(tmp_path, _GoogleRouter()) == 0
    out = capsys.readouterr().out
    assert "note: could not save Google wire-format state" in out
    assert "Plan:" in out


# --- listing-failure diagnostics (quick-261014-tlx, TLX-2) ---------------------

def _diag_header():
    from pushframe.google import wire
    return wire.DIAGNOSTICS_HEADER


def test_below_metadata_failure_prints_diagnostics(tmp_path, capsys):
    assert _dry_run(tmp_path, _GoogleRouter(metadata_count=757)) == 1
    out = capsys.readouterr().out
    failed = out.index("google-sync failed: album metadata says 757")
    assert failed < out.index(_diag_header())
    assert "  page 1: 3 item(s), cursor legacy:none" in out
    assert "  album metadata: 757 item(s), listed: 3" in out
    assert "googleusercontent" not in out
    assert ALBUM_ID not in out


def test_tokenless_twice_failure_diagnostics_show_both_answers(
        tmp_path, capsys, monkeypatch):
    monkeypatch.setattr("pushframe.google.enumerate.PAGE_SIZE", 3)
    assert _dry_run(tmp_path, _GoogleRouter(metadata_count=757)) == 1
    out = capsys.readouterr().out
    assert "  page 1: 3 item(s)" in out
    p2 = next(ln for ln in out.splitlines() if ln.startswith("  page 2:"))
    assert "tokenless retry" in p2


class _Http500Router(_GoogleRouter):
    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and "batchexecute" in request.url.path:
            return httpx.Response(500, text="server exploded")
        return super().handler(request)


def test_enumerate_failure_prints_diagnostics(tmp_path, capsys):
    assert _dry_run(tmp_path, _Http500Router()) == 1
    out = capsys.readouterr().out
    assert out.index("google-sync failed:") < out.index(_diag_header())
    assert "failed: http 500" in out


def test_frame_side_failure_prints_no_wire_diagnostics(tmp_path, capsys):
    rc = run_google_sync("Cadre", "Fabrice",
                         session=_google_session(_GoogleRouter()),
                         aura=_FakeAura([]), cache_dir=tmp_path / "cache",
                         manifest_path=tmp_path / "manifest.json")
    out = capsys.readouterr().out
    assert rc == 1
    assert "google-sync failed: frame asset listing is EMPTY" in out
    assert _diag_header() not in out


# --- consecutive-failure escalation (quick-261014-tlx, TLX-3) ------------------

ESCALATION = "ATTENTION: probable Google protocol change — pushframe likely needs an update"


@pytest.mark.parametrize("scheduled", [False, True])
def test_two_consecutive_listing_failures_escalate(tmp_path, capsys, scheduled):
    outs = []
    for _ in range(2):
        rc = _dry_run(tmp_path, _GoogleRouter(metadata_count=757),
                      scheduled=scheduled)
        assert rc == 1
        outs.append(capsys.readouterr().out)
    run1, run2 = outs
    assert "may be a transient Google answer" in run1
    assert "probable Google protocol change" not in run1
    assert ESCALATION in run2
    assert '"listing:below-metadata" failed 2 runs in a row' in run2
    for out in outs:
        failed = out.index("google-sync failed:")
        assert failed < out.index(_diag_header())
        tail = out.index("may be a transient") if "may be a transient" in out \
            else out.index("ATTENTION: probable")
        assert out.index(_diag_header()) < tail


def test_success_between_failures_resets_the_streak(tmp_path, capsys):
    assert _dry_run(tmp_path, _GoogleRouter(metadata_count=757)) == 1
    capsys.readouterr()
    assert _dry_run(tmp_path, _GoogleRouter(metadata_count=3)) == 0
    capsys.readouterr()
    assert _dry_run(tmp_path, _GoogleRouter(metadata_count=757)) == 1
    out = capsys.readouterr().out
    assert 'note: first "listing:below-metadata" failure in a row' in out
    assert "probable Google protocol change" not in out


def test_frame_side_failure_is_not_counted(tmp_path, capsys):
    for _ in range(2):
        rc = run_google_sync("Cadre", "Fabrice",
                             session=_google_session(_GoogleRouter()),
                             aura=_FakeAura([]), cache_dir=tmp_path / "cache",
                             manifest_path=tmp_path / "manifest.json")
        assert rc == 1
        out = capsys.readouterr().out
        assert "failure in a row" not in out
        assert "probable Google protocol change" not in out


# --- quick-261203-98p: orphan sweep after a trusted listing -------------------

def _seed_orphan(cache_dir: Path, n: int = 99) -> Path:
    """A staged file whose id is in neither the listing nor the manifest."""
    cache_dir.mkdir(parents=True, exist_ok=True)
    path = cache_dir / _gid(n)
    path.write_bytes(b"stranded")
    return path


def _sync(tmp_path, router, aura, *, apply=True):
    return run_google_sync("Cadre", "Fabrice", apply=apply, yes=True,
                           session=_google_session(router), aura=aura,
                           s3_client=_FakeS3(), sqs_client=_FakeSQS(),
                           cache_dir=tmp_path / "cache",
                           manifest_path=tmp_path / "manifest.json")


def test_apply_sweeps_orphans_and_keeps_listed_unmanifested_files(tmp_path, capsys):
    orphan = _seed_orphan(tmp_path / "cache")
    router = _GoogleRouter(item_bodies={2: _webp(2), 3: _jpeg(3)})
    rc = _sync(tmp_path, router, _FakeAura(_assets_for(1)))
    out = capsys.readouterr().out
    assert rc == 0
    assert "1 item(s) SKIPPED" in out
    assert not orphan.exists()
    # listed but never manifested (unsupported upload): its staged file stays
    assert [p.name for p in (tmp_path / "cache").iterdir()] == [_gid(2)]
    assert "1 orphan file(s) removed" in out


def test_noop_run_sweeps_orphans_and_prunes_nothing(tmp_path, capsys):
    aura = _FakeAura(_assets_for(3))
    assert _sync(tmp_path, _GoogleRouter(), aura) == 0
    capsys.readouterr()
    orphan = _seed_orphan(tmp_path / "cache")
    assert _sync(tmp_path, _GoogleRouter(), aura) == 0
    out = capsys.readouterr().out
    line = ("Cache pruned: 0 file(s) removed, 1 orphan file(s) removed; "
            "0 failed download(s) kept for retry")
    assert line in out.splitlines()
    assert not orphan.exists()
    # a healthy sweep never trips the ERROR email gate
    from pushframe import report
    assert report.should_send("ERROR", 0, line) is False


def test_dry_run_never_sweeps(tmp_path, capsys):
    orphan = _seed_orphan(tmp_path / "cache")
    rc = _sync(tmp_path, _GoogleRouter(), _FakeAura(_assets_for(1)), apply=False)
    assert rc == 0
    assert orphan.exists()
    assert "orphan" not in capsys.readouterr().out


def test_run_stopped_by_the_listing_gate_never_sweeps(tmp_path, capsys):
    orphan = _seed_orphan(tmp_path / "cache")
    rc = _sync(tmp_path, _GoogleRouter(metadata_count=50),
               _FakeAura(_assets_for(1)))
    assert rc == 1
    assert orphan.exists()
    assert "orphan" not in capsys.readouterr().out


# --- quick-261205-90i: removal scoped to the album's tracked photos ----------

def _photo(n: int) -> bytes:
    """The bytes of photo n in the removal-scope tests (kept for its existing
    callers; _jpeg is itself distinct per n)."""
    return _jpeg(20 * n)


def _photo_assets(ns, *, selected: bool = True):
    from pushframe.models.asset import Asset
    return [Asset.model_construct(id=f"frame-{n}", md5_hash=get_md5(_photo(n)),
                                  taken_at="2024-03-11T12:00:00.000Z",
                                  selected=selected)
            for n in ns]


def _photo_router(listing_ns, **kw):
    return _GoogleRouter(listing_ns=tuple(listing_ns),
                         item_bodies={n: _photo(n) for n in range(1, 13)},
                         metadata_count=len(tuple(listing_ns)), **kw)


def _seed_manifest(mpath, ns, token=ALBUM_ID):
    from pushframe.google.manifest import GoogleManifest
    m = GoogleManifest()
    for n in ns:
        m.add(_gid(n), md5_hash=get_md5(_photo(n)), size_bytes=len(_photo(n)),
              album_share_token=token)
    m.save(mpath)


def _phone_asset(id_: str, *, selected: bool = True):
    from pushframe.models.asset import Asset
    return Asset.model_construct(id=id_, md5_hash=get_md5(id_.encode()),
                                 taken_at="2024-03-11T12:00:00.000Z",
                                 selected=selected)


def _hidden_ids(aura):
    return [item.id for call in aura.exclude_calls for item in call]


def _tracked_and_phone_run(tmp_path, aura, **kw):
    """Items 1..5 in the album, item 6 synced earlier and since removed."""
    return run_google_sync(
        "Cadre", "Fabrice", threshold=1.0,
        session=_google_session(_photo_router(range(1, 6))),
        aura=aura, s3_client=_FakeS3(), sqs_client=_FakeSQS(),
        cache_dir=tmp_path / "cache",
        manifest_path=tmp_path / "manifest.json", **kw)


def test_removed_album_photo_is_hidden_and_phone_photo_left_visible(
        tmp_path, capsys):
    assert len({get_md5(_photo(n)) for n in range(1, 13)}) == 12
    _seed_manifest(tmp_path / "manifest.json", range(1, 7))
    aura = _FakeAura(_photo_assets(range(1, 7)) + [_phone_asset("phone-9")])

    assert _tracked_and_phone_run(tmp_path, aura) == 0
    out = capsys.readouterr().out
    assert "1 to hide" in out
    assert "Left visible: 1 photo(s)" in out
    assert aura.exclude_calls == []

    assert _tracked_and_phone_run(tmp_path, aura, apply=True, yes=True) == 0
    out = capsys.readouterr().out
    assert "Applied: 0 uploaded, 1 hidden, 0 re-shown" in out
    assert _hidden_ids(aura) == ["frame-6"]
    written = [i for call in aura.select_calls + aura.batch_calls for i in call]
    assert written == []


def test_strict_mirror_hides_the_phone_photo_too(tmp_path, capsys):
    _seed_manifest(tmp_path / "manifest.json", range(1, 7))
    aura = _FakeAura(_photo_assets(range(1, 7)) + [_phone_asset("phone-9")])
    assert _tracked_and_phone_run(tmp_path, aura, strict_mirror=True) == 0
    out = capsys.readouterr().out
    assert "2 to hide" in out
    assert "Left visible" not in out


@pytest.mark.parametrize("extra,expected", [(["--strict-mirror"], True),
                                            ([], False)])
def test_cli_strict_mirror_flag_reaches_run_google_sync(
        tmp_path, monkeypatch, extra, expected):
    from pushframe.cli import main
    from pushframe.utils import settings
    monkeypatch.setattr(settings, "CONFIG_PATH", tmp_path / "config.json")
    seen = {}

    def fake_run(album_target, frame_arg, **kw):
        seen.update(kw)
        return 0

    monkeypatch.setattr("pushframe.gsync.run_google_sync", fake_run)
    assert main(["google-sync", "Cadre", "--frame", "Fabrice", *extra]) == 0
    assert seen["strict_mirror"] is expected


OLD_ALBUM_ID = "AF1QipOLDalbum0" + "0" * 30 + "1"


def _no_prompt(*a, **k):
    raise AssertionError("this run must not prompt")


def _forbid_execute_plan(monkeypatch):
    import pushframe.sync as sync_mod

    def boom(*a, **k):
        raise AssertionError("execute_plan must not run on a no-op plan")

    monkeypatch.setattr(sync_mod, "execute_plan", boom)


def _scoped_sync(tmp_path, aura, listing_ns, **kw):
    router = _photo_router(listing_ns)
    rc = run_google_sync("Cadre", "Fabrice", session=_google_session(router),
                         aura=aura, s3_client=_FakeS3(), sqs_client=_FakeSQS(),
                         cache_dir=tmp_path / "cache",
                         manifest_path=tmp_path / "manifest.json", **kw)
    return rc, router


def _writes(aura):
    return aura.batch_calls + aura.select_calls + aura.exclude_calls


def test_safe02_default_absent_manifest_hides_nothing(
        tmp_path, capsys, monkeypatch):
    _forbid_execute_plan(monkeypatch)
    aura = _FakeAura(_photo_assets(range(1, 11)))
    rc, _ = _scoped_sync(tmp_path, aura, (1,), apply=True, yes=False,
                  is_interactive=True, input_fn=_no_prompt)
    out = capsys.readouterr().out
    assert rc == 0
    assert "0 to hide" in out
    assert "mass-hide" not in out
    assert "Nothing to do" in out
    assert "Left visible: 9 photo(s)" in out
    assert "9 other visible photo(s)" in out
    assert aura.exclude_calls == []


def test_safe02_default_counts_tracked_removals_and_scheduled_skips(
        tmp_path, capsys):
    _seed_manifest(tmp_path / "manifest.json", range(1, 11))
    aura = _FakeAura(_photo_assets(range(1, 11)))
    rc, _ = _scoped_sync(tmp_path, aura, (1,), apply=True, yes=True, scheduled=True)
    out = capsys.readouterr().out
    assert rc == 0
    assert "9 of 10" in out and "mass-hide safety threshold" in out
    assert "SKIPPED (--scheduled)" in out
    assert aura.exclude_calls == []


def test_safe02_numerator_is_the_scoped_removal_count(tmp_path, capsys):
    """2 tracked removals + 7 untracked photos on a 10-photo frame: the gate
    sees 2 of 10 (at the 20% limit, not over), not 9 of 10."""
    _seed_manifest(tmp_path / "manifest.json", (1, 2, 3))
    phones = [_phone_asset(f"phone-{i}") for i in range(7)]
    aura = _FakeAura(_photo_assets((1, 2, 3)) + phones)
    rc, _ = _scoped_sync(tmp_path, aura, (1,), apply=True, yes=True, scheduled=True,
                  threshold=0.2)
    out = capsys.readouterr().out
    assert rc == 0
    assert "mass-hide" not in out and "SKIPPED" not in out
    assert "applying 2 item(s)" in out
    assert "Applied: 0 uploaded, 2 hidden, 0 re-shown" in out
    assert _hidden_ids(aura) == ["frame-2", "frame-3"]


def test_upgraded_steady_state_writes_and_downloads_nothing(
        tmp_path, capsys, monkeypatch):
    """The deployed shape after strict runs: removed album items and phone
    photos already hidden. The new default plans nothing and re-shows
    nothing."""
    mpath = tmp_path / "manifest.json"
    _seed_manifest(mpath, range(1, 8))
    before = {k: v["md5_hash"] for k, v in _entries(mpath).items()}
    assets = (_photo_assets(range(1, 6))
              + _photo_assets((6, 7), selected=False)
              + [_phone_asset("phone-8", selected=False),
                 _phone_asset("phone-9", selected=False),
                 _phone_asset("phone-10")])
    aura = _FakeAura(assets)
    _forbid_execute_plan(monkeypatch)
    rc, router = _scoped_sync(tmp_path, aura, range(1, 6), apply=True, yes=True,
                       input_fn=_no_prompt)
    out = capsys.readouterr().out
    assert rc == 0
    assert router.download_requests == []
    assert _writes(aura) == []
    assert ("Plan: 0 to upload, 0 to re-show, 5 unchanged, 0 to hide, "
            "4 already hidden") in out
    assert "Left visible: 1 photo(s)" in out
    assert "Nothing to do" in out
    assert "re-linked" not in out
    assert {k: v["md5_hash"] for k, v in _entries(mpath).items()} == before


def test_reshared_album_leaves_stale_photo_visible_and_relinks_listed(
        tmp_path, capsys):
    from pushframe import report as report_mod
    mpath = tmp_path / "manifest.json"
    _seed_manifest(mpath, range(1, 5), token=OLD_ALBUM_ID)
    aura = _FakeAura(_photo_assets(range(1, 5)))

    # a dry run never re-links
    snapshot = mpath.read_bytes()
    rc, _ = _scoped_sync(tmp_path, aura, (1, 2, 3), threshold=1.0)
    out = capsys.readouterr().out
    assert rc == 0
    assert "re-linked" not in out
    assert mpath.read_bytes() == snapshot

    rc, _ = _scoped_sync(tmp_path, aura, (1, 2, 3), apply=True, yes=True,
                  threshold=1.0)
    out = capsys.readouterr().out
    assert rc == 0
    assert "0 to hide" in out
    assert "Left visible: 1 photo(s)" in out
    assert "Manifest: 3 entries re-linked" in out
    assert OLD_ALBUM_ID not in out and ALBUM_ID not in out
    assert report_mod.should_send("ERROR", 0, out) is False
    assert aura.exclude_calls == []
    tokens = {k: v["album_share_token"] for k, v in _entries(mpath).items()}
    assert tokens == {_gid(1): ALBUM_ID, _gid(2): ALBUM_ID,
                      _gid(3): ALBUM_ID, _gid(4): OLD_ALBUM_ID}

    rc, _ = _scoped_sync(tmp_path, aura, (1, 2), apply=True, yes=True, threshold=1.0)
    out = capsys.readouterr().out
    assert rc == 0
    assert _hidden_ids(aura) == ["frame-3"]
    assert "Left visible: 1 photo(s)" in out  # frame-4 stays
    assert "re-linked" not in out


def test_restamp_after_apply_not_after_an_aborted_one(tmp_path, capsys):
    """The post-apply persistence site re-links too; a declined confirmation
    leaves the manifest bytes alone."""
    mpath = tmp_path / "manifest.json"
    from pushframe.google.manifest import GoogleManifest
    _seed_manifest(mpath, (2, 3))
    m = GoogleManifest.load(mpath)
    m.add(_gid(1), md5_hash=get_md5(_photo(1)), size_bytes=len(_photo(1)),
          album_share_token=OLD_ALBUM_ID)
    m.save(mpath)
    aura = _FakeAura(_photo_assets((1, 2, 3)))

    snapshot = mpath.read_bytes()
    rc, _ = _scoped_sync(tmp_path, aura, (1, 2), apply=True, yes=False,
                  is_interactive=True, input_fn=lambda *_: "n", threshold=1.0)
    out = capsys.readouterr().out
    assert rc == 0
    assert "Aborted." in out and "re-linked" not in out
    assert mpath.read_bytes() == snapshot

    rc, _ = _scoped_sync(tmp_path, aura, (1, 2), apply=True, yes=True, threshold=1.0)
    out = capsys.readouterr().out
    assert rc == 0
    assert "Applied: 0 uploaded, 1 hidden, 0 re-shown" in out
    assert "Manifest: 1 entry re-linked" in out
    assert _entries(mpath)[_gid(1)]["album_share_token"] == ALBUM_ID
