"""Native torrent backend: selection, apibay parsing, Transmission RPC, and the
dry-run/real/sync flows — all external calls mocked via respx."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import respx

from homeTheater.acquisition.torrent.base import TorrentRelease
from homeTheater.acquisition.torrent.select import select_release
from homeTheater.acquisition.torrent.transmission import TransmissionClient
from homeTheater.db.models import TitleKind

APIBAY = "http://apibay.test"
TRANSMISSION = "http://transmission.test/transmission/rpc"
HASH = "a" * 40  # a valid-looking 40-hex btih


def _reset() -> None:
    from homeTheater.config import loader
    from homeTheater.db import session as db_session

    loader.get_config.cache_clear()
    db_session._engine = None
    db_session._SessionFactory = None


def _write_config(
    tmp_path: Path,
    *,
    dry_run: bool,
    monkeypatch: pytest.MonkeyPatch,
    library_base_dir: str | None = None,
    delete_local: bool = False,
) -> None:
    cfg = tmp_path / "torrent.yaml"
    torrent = (
        "torrent:\n"
        "  enabled_sources: [piratebay]\n"
        "  min_seeders: 1\n"
        f"  piratebay_api_url: {APIBAY}\n"
        f"  delete_local_after_import: {str(delete_local).lower()}\n"
    )
    if library_base_dir is not None:
        torrent += f"  library_base_dir: {library_base_dir}\n"
    cfg.write_text(
        "nas: {share: T, movies_root: Movies, tv_root: TV Shows}\n"
        f"database: {{url: 'sqlite:///{tmp_path / 'torrent.db'}'}}\n"
        f"features: {{dry_run: {str(dry_run).lower()}, auto_approve: false}}\n"
        "acquisition: {backend: torrent}\n" + torrent
    )
    monkeypatch.setenv("HOME_THEATER_CONFIG", str(cfg))
    monkeypatch.setenv("TRANSMISSION_URL", TRANSMISSION)


def _seed_approved() -> int:
    from homeTheater.db import init_db, session_scope
    from homeTheater.db.models import Candidate, CandidateSource, CandidateStatus, Title

    init_db()
    with session_scope() as s:
        t = Title(tmdb_id=603, title="The Matrix", year=1999, kind=TitleKind.movie)
        s.add(t)
        s.flush()
        c = Candidate(
            title_id=t.id, source=CandidateSource.discovery, status=CandidateStatus.approved
        )
        s.add(c)
        s.flush()
        return c.id


def _apibay_rows() -> list[dict]:
    return [
        {  # sentinel "no results" row — must be filtered out
            "id": "0",
            "name": "No results returned",
            "info_hash": "0" * 40,
            "seeders": "0",
            "leechers": "0",
            "size": "0",
        },
        {
            "id": "1",
            "name": "The Matrix 1999 720p BluRay x264",
            "info_hash": "b" * 40,
            "seeders": "200",
            "leechers": "3",
            "size": "900000000",
        },
        {
            "id": "2",
            "name": "The Matrix 1999 1080p BluRay x264",
            "info_hash": HASH,
            "seeders": "120",
            "leechers": "5",
            "size": "1500000000",
        },
    ]


# --- selection (pure) -------------------------------------------------------


def test_select_prefers_allowed_resolution_over_seeders() -> None:
    releases = [
        TorrentRelease("piratebay", "Movie 720p", 500, 1, None, infohash="a" * 40),
        TorrentRelease("piratebay", "Movie 1080p", 100, 1, None, infohash="b" * 40),
    ]
    picked = select_release(releases, allowed_resolutions=["1080p", "2160p"], min_seeders=1)
    assert picked is not None and picked.title == "Movie 1080p"  # 720p dropped despite seeders


def test_select_drops_under_seeded_and_magnetless() -> None:
    releases = [
        TorrentRelease("piratebay", "Movie 1080p", 0, 0, 1, infohash="c" * 40),  # too few seeders
        TorrentRelease("piratebay", "Movie 1080p", 50, 1, 1),  # no infohash/magnet
    ]
    assert select_release(releases, allowed_resolutions=["1080p"], min_seeders=5) is None


def test_select_ranks_unknown_resolution_last_then_by_seeders() -> None:
    releases = [
        TorrentRelease("piratebay", "Movie DVDRip", 999, 1, None, infohash="d" * 40),
        TorrentRelease("piratebay", "Movie 1080p", 10, 1, None, infohash="e" * 40),
    ]
    picked = select_release(releases, allowed_resolutions=["1080p", "2160p"], min_seeders=1)
    assert picked is not None and picked.title == "Movie 1080p"


def test_magnet_uri_built_from_infohash() -> None:
    rel = TorrentRelease("piratebay", "Some Movie 1080p", 10, 1, None, infohash=HASH)
    magnet = rel.magnet_uri()
    assert magnet is not None
    assert magnet.startswith(f"magnet:?xt=urn:btih:{HASH}")
    assert "tr=" in magnet  # trackers appended


# --- apibay source ----------------------------------------------------------


@respx.mock
async def test_piratebay_source_parses_and_filters() -> None:
    from homeTheater.acquisition.torrent.sources import PirateBaySource

    respx.get(f"{APIBAY}/q.php").mock(return_value=httpx.Response(200, json=_apibay_rows()))
    async with httpx.AsyncClient() as http:
        src = PirateBaySource(APIBAY, http, timeout=5.0)
        results = await src.search("The Matrix 1999", TitleKind.movie)

    assert len(results) == 2  # sentinel row dropped
    assert {r.infohash for r in results} == {"b" * 40, HASH}
    top = next(r for r in results if r.infohash == HASH)
    assert top.seeders == 120 and top.size_bytes == 1_500_000_000


# --- Transmission client ----------------------------------------------------


@respx.mock
async def test_transmission_add_negotiates_session_id() -> None:
    add_ok = {
        "result": "success",
        "arguments": {"torrent-added": {"hashString": HASH.upper(), "name": "The Matrix"}},
    }
    route = respx.post(TRANSMISSION).mock(
        side_effect=[
            httpx.Response(409, headers={"X-Transmission-Session-Id": "sid-123"}),
            httpx.Response(200, json=add_ok),
        ]
    )
    async with httpx.AsyncClient() as http:
        client = TransmissionClient(TRANSMISSION, http)
        added = await client.add_magnet("magnet:?xt=urn:btih:" + HASH, download_dir=None)

    assert added.infohash == HASH  # lower-cased
    assert route.call_count == 2  # 409 handshake then the real add
    assert route.calls[1].request.headers["X-Transmission-Session-Id"] == "sid-123"


@respx.mock
async def test_transmission_status_reports_completion() -> None:
    torrents = {
        "result": "success",
        "arguments": {
            "torrents": [
                {
                    "hashString": HASH,
                    "name": "x",
                    "percentDone": 1.0,
                    "status": 6,
                    "downloadDir": "/downloads",
                    "error": 0,
                    "errorString": "",
                }
            ]
        },
    }
    respx.post(TRANSMISSION).mock(
        side_effect=[
            httpx.Response(409, headers={"X-Transmission-Session-Id": "s"}),
            httpx.Response(200, json=torrents),
        ]
    )
    async with httpx.AsyncClient() as http:
        st = await TransmissionClient(TRANSMISSION, http).status(HASH)

    assert st is not None and st.complete and not st.downloading
    assert st.save_path == "/downloads"


# --- end-to-end queue / sync ------------------------------------------------


@respx.mock
async def test_queue_dry_run_changes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_config(tmp_path, dry_run=True, monkeypatch=monkeypatch)
    _reset()
    cid = _seed_approved()
    respx.get(f"{APIBAY}/q.php").mock(return_value=httpx.Response(200, json=_apibay_rows()))

    from homeTheater.acquisition import queue_candidate
    from homeTheater.config import get_config
    from homeTheater.db import session_scope
    from homeTheater.db.models import Candidate, CandidateStatus, Download

    outcome = await queue_candidate(get_config(), cid)

    assert outcome.dry_run and not outcome.queued
    assert "would grab" in outcome.message
    with session_scope() as s:
        assert s.get(Candidate, cid).status == CandidateStatus.approved  # unchanged
        assert s.query(Download).count() == 0  # nothing grabbed


@respx.mock
async def test_queue_real_grabs_and_records(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_config(tmp_path, dry_run=False, monkeypatch=monkeypatch)
    _reset()
    cid = _seed_approved()

    respx.get(f"{APIBAY}/q.php").mock(return_value=httpx.Response(200, json=_apibay_rows()))
    add_ok = {
        "result": "success",
        "arguments": {"torrent-added": {"hashString": HASH, "name": "The Matrix 1999 1080p"}},
    }
    respx.post(TRANSMISSION).mock(
        side_effect=[
            httpx.Response(409, headers={"X-Transmission-Session-Id": "sid"}),
            httpx.Response(200, json=add_ok),
        ]
    )

    from homeTheater.acquisition import queue_candidate
    from homeTheater.config import get_config
    from homeTheater.db import session_scope
    from homeTheater.db.models import Candidate, CandidateStatus, Download

    outcome = await queue_candidate(get_config(), cid)

    assert outcome.queued
    with session_scope() as s:
        assert s.get(Candidate, cid).status == CandidateStatus.queued
        dl = s.query(Download).one()
        assert dl.external_id == HASH  # the 1080p pick, not the higher-seeded 720p
        assert dl.release == "The Matrix 1999 1080p BluRay x264"


def _complete_status(download_dir: str, name: str) -> dict:
    return {
        "result": "success",
        "arguments": {
            "torrents": [
                {
                    "hashString": HASH,
                    "name": name,
                    "percentDone": 1.0,
                    "status": 6,
                    "downloadDir": download_dir,
                    "error": 0,
                    "errorString": "",
                }
            ]
        },
    }


def _seed_downloading(cid: int) -> None:
    from homeTheater.db import session_scope
    from homeTheater.db.models import Candidate, CandidateStatus, Download

    with session_scope() as s:
        s.add(Download(candidate_id=cid, external_id=HASH, state="downloading", release="m"))
        s.get(Candidate, cid).status = CandidateStatus.downloading


@respx.mock
async def test_sync_imports_completed_movie_into_library(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lib = tmp_path / "lib"
    dl_dir = tmp_path / "dl"
    dl_dir.mkdir()
    (dl_dir / "movie.mkv").write_bytes(b"video-bytes" * 100)
    _write_config(tmp_path, dry_run=False, monkeypatch=monkeypatch, library_base_dir=str(lib))
    _reset()
    cid = _seed_approved()  # Title: The Matrix (1999)
    _seed_downloading(cid)

    respx.post(TRANSMISSION).mock(
        side_effect=[
            httpx.Response(409, headers={"X-Transmission-Session-Id": "s"}),
            httpx.Response(200, json=_complete_status(str(dl_dir), "movie.mkv")),
        ]
    )

    from homeTheater.acquisition import sync_downloads
    from homeTheater.config import get_config
    from homeTheater.db import session_scope
    from homeTheater.db.models import Candidate, CandidateStatus, Download

    stats = await sync_downloads(get_config())

    assert stats.completed == 1
    dest = lib / "Movies" / "The Matrix (1999)" / "The Matrix (1999).mkv"
    assert dest.exists() and dest.read_bytes() == b"video-bytes" * 100
    assert not dest.with_suffix(".mkv.part").exists()  # atomic: no leftover .part
    with session_scope() as s:
        assert s.get(Candidate, cid).status == CandidateStatus.imported
        row = s.query(Download).one()
        assert row.state == "imported" and row.save_path == str(dest)


@respx.mock
@pytest.mark.parametrize("hook_fails", [False, True])
async def test_import_asks_kodi_for_a_scan_and_survives_the_ask_failing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, hook_fails: bool
) -> None:
    lib = tmp_path / "lib"
    dl_dir = tmp_path / "dl"
    dl_dir.mkdir()
    (dl_dir / "movie.mkv").write_bytes(b"video-bytes" * 100)
    _write_config(tmp_path, dry_run=False, monkeypatch=monkeypatch, library_base_dir=str(lib))
    _reset()
    _seed_downloading(_seed_approved())
    respx.post(TRANSMISSION).mock(
        side_effect=[
            httpx.Response(409, headers={"X-Transmission-Session-Id": "s"}),
            httpx.Response(200, json=_complete_status(str(dl_dir), "movie.mkv")),
        ]
    )
    calls: list[object] = []

    async def note_import(config: object) -> None:
        calls.append(config)
        if hook_fails:
            raise RuntimeError("kodi trouble")

    monkeypatch.setattr("homeTheater.kodi.note_import", note_import)
    from homeTheater.acquisition import sync_downloads
    from homeTheater.config import get_config

    stats = await sync_downloads(get_config())

    assert stats.completed == 1 and len(calls) == 1


@respx.mock
async def test_sync_import_failure_leaves_completed_for_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_config(
        tmp_path, dry_run=False, monkeypatch=monkeypatch, library_base_dir=str(tmp_path / "lib")
    )
    _reset()
    cid = _seed_approved()
    _seed_downloading(cid)

    # Points at a file that doesn't exist -> import raises, must not mark imported.
    respx.post(TRANSMISSION).mock(
        side_effect=[
            httpx.Response(409, headers={"X-Transmission-Session-Id": "s"}),
            httpx.Response(200, json=_complete_status(str(tmp_path / "dl"), "missing.mkv")),
        ]
    )

    from homeTheater.acquisition import sync_downloads
    from homeTheater.config import get_config
    from homeTheater.db import session_scope
    from homeTheater.db.models import Candidate, CandidateStatus, Download

    stats = await sync_downloads(get_config())

    assert stats.completed == 0 and stats.errors
    with session_scope() as s:
        assert s.get(Candidate, cid).status == CandidateStatus.downloading  # not imported
        row = s.query(Download).one()
        assert row.state == "completed" and row.error and "import failed" in row.error


@respx.mock
async def test_sync_delete_local_after_import_removes_torrent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dl_dir = tmp_path / "dl"
    dl_dir.mkdir()
    (dl_dir / "movie.mkv").write_bytes(b"x" * 50)
    _write_config(
        tmp_path,
        dry_run=False,
        monkeypatch=monkeypatch,
        library_base_dir=str(tmp_path / "lib"),
        delete_local=True,
    )
    _reset()
    cid = _seed_approved()
    _seed_downloading(cid)

    route = respx.post(TRANSMISSION).mock(
        side_effect=[
            httpx.Response(409, headers={"X-Transmission-Session-Id": "s"}),
            httpx.Response(200, json=_complete_status(str(dl_dir), "movie.mkv")),
            httpx.Response(200, json={"result": "success", "arguments": {}}),  # torrent-remove
        ]
    )

    from homeTheater.acquisition import sync_downloads
    from homeTheater.config import get_config
    from homeTheater.db import session_scope
    from homeTheater.db.models import Candidate, CandidateStatus

    await sync_downloads(get_config())

    remove_calls = [c for c in route.calls if b'"torrent-remove"' in c.request.content]
    assert remove_calls and b'"delete-local-data":true' in remove_calls[0].request.content
    with session_scope() as s:
        assert s.get(Candidate, cid).status == CandidateStatus.imported


# --- importer (unit) --------------------------------------------------------


def test_find_primary_video_picks_largest_skips_sample(tmp_path: Path) -> None:
    from homeTheater.acquisition.torrent.importer import find_primary_video

    folder = tmp_path / "release"
    folder.mkdir()
    (folder / "big.mkv").write_bytes(b"x" * 5000)
    (folder / "sample.mkv").write_bytes(b"y" * 100)  # tiny + "sample" -> skipped
    (folder / "readme.txt").write_bytes(b"z" * 99999)  # not media -> ignored
    assert find_primary_video(str(folder)) == str(folder / "big.mkv")

    single = tmp_path / "one.mp4"
    single.write_bytes(b"a" * 10)
    assert find_primary_video(str(single)) == str(single)
    assert find_primary_video(str(tmp_path / "nope.mkv")) is None


def test_import_completed_movie_local_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_config(
        tmp_path, dry_run=False, monkeypatch=monkeypatch, library_base_dir=str(tmp_path / "lib")
    )
    _reset()
    src = tmp_path / "dl" / "m.mkv"
    src.parent.mkdir()
    src.write_bytes(b"movie" * 100)

    from homeTheater.acquisition.torrent.importer import (
        build_library_target,
        import_completed_movie,
    )
    from homeTheater.config import get_config

    cfg = get_config()
    dest = import_completed_movie(
        cfg, build_library_target(cfg), content_path=str(src), title="The Matrix", year=1999
    )

    assert dest.endswith("Movies/The Matrix (1999)/The Matrix (1999).mkv")
    assert Path(dest).read_bytes() == b"movie" * 100


def test_smb_mount_url_encodes_password() -> None:
    from homeTheater.acquisition.torrent.importer import SmbMount

    m = SmbMount(host="nas.local", share="Media", username="me", password="p@ss w#rd")
    assert m.url == "smb://me:p%40ss%20w%23rd@nas.local/Media"


def test_ensure_mounted_ignores_plain_local_dir(monkeypatch: pytest.MonkeyPatch) -> None:
    # Not under /Volumes -> makedirs handles it; never touch the mount machinery.
    import homeTheater.acquisition.torrent.importer as imp

    monkeypatch.setattr(
        imp.subprocess, "run", lambda *a, **k: pytest.fail("should not remount local dir")
    )
    imp.ensure_mounted("/Users/x/library", None)  # returns without raising


def test_ensure_mounted_dropped_without_creds_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    import homeTheater.acquisition.torrent.importer as imp

    monkeypatch.setattr(imp.os.path, "ismount", lambda p: False)
    with pytest.raises(imp.ImportError_, match="not mounted"):
        imp.ensure_mounted("/Volumes/Elements", None)


def test_ensure_mounted_auto_remounts(monkeypatch: pytest.MonkeyPatch) -> None:
    import homeTheater.acquisition.torrent.importer as imp
    from homeTheater.acquisition.torrent.importer import SmbMount

    calls: list[list[str]] = []
    stdin: list[object] = []
    mounted = {"v": False}  # flips to True after the remount runs

    def fake_run(cmd: list[str], **kw: object) -> object:
        calls.append(cmd)
        stdin.append(kw.get("input"))
        mounted["v"] = True
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(imp.os.path, "ismount", lambda p: mounted["v"])
    monkeypatch.setattr(imp.subprocess, "run", fake_run)

    mount = SmbMount(host="nas.local", share="Elements", username="me", password="pw")
    imp.ensure_mounted("/Volumes/Elements", mount)  # must not raise

    assert len(calls) == 1
    assert calls[0] == ["osascript", "-"]  # nothing secret in the process list
    assert stdin == [b'mount volume "smb://me:pw@nas.local/Elements"']


@respx.mock
async def test_restart_clears_and_regrabs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write_config(tmp_path, dry_run=False, monkeypatch=monkeypatch)
    _reset()
    cid = _seed_approved()

    from homeTheater.db import session_scope
    from homeTheater.db.models import Candidate, CandidateStatus, Download

    old_hash = "b" * 40
    with session_scope() as s:
        s.add(Download(candidate_id=cid, external_id=old_hash, state="downloading", release="old"))
        s.get(Candidate, cid).status = CandidateStatus.downloading

    respx.get(f"{APIBAY}/q.php").mock(return_value=httpx.Response(200, json=_apibay_rows()))
    respx.post(TRANSMISSION).mock(
        side_effect=[
            httpx.Response(409, headers={"X-Transmission-Session-Id": "s1"}),
            httpx.Response(200, json={"result": "success", "arguments": {}}),  # remove old
            httpx.Response(409, headers={"X-Transmission-Session-Id": "s2"}),
            httpx.Response(
                200,
                json={
                    "result": "success",
                    "arguments": {"torrent-added": {"hashString": HASH, "name": "new"}},
                },
            ),
        ]
    )

    from homeTheater.acquisition import restart_candidate
    from homeTheater.config import get_config

    outcome = await restart_candidate(get_config(), cid)

    assert outcome.queued
    with session_scope() as s:
        dl = s.query(Download).one()  # old row deleted, fresh grab recorded
        assert dl.external_id == HASH and dl.release != "old"
        assert s.get(Candidate, cid).status == CandidateStatus.queued
    # old torrent was removed with delete-local-data
    removes = [c for c in respx.calls if b'"torrent-remove"' in c.request.content]
    assert removes and b'"delete-local-data":true' in removes[0].request.content


def test_find_primary_video_reports_permission_denied(tmp_path: Path) -> None:
    """macOS TCC (or any perms) blocking the download folder must surface a clear
    error, not the misleading 'no media file found'."""
    import os

    from homeTheater.acquisition.torrent.importer import ImportError_, find_primary_video

    locked = tmp_path / "locked"
    locked.mkdir()
    (locked / "movie.mkv").write_bytes(b"x" * 1000)
    os.chmod(locked, 0o000)
    try:
        if os.access(str(locked), os.R_OK):  # root / perms not enforced here
            pytest.skip("directory permissions are not enforced in this environment")
        with pytest.raises(ImportError_, match="permission denied"):
            find_primary_video(str(locked))
    finally:
        os.chmod(locked, 0o755)


def test_register_owned_movie_catalogs_with_unc_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A just-imported movie is cataloged as an owned file linked to its known
    Title, with the SMB UNC path the scanner uses (so a later scan reconciles)."""
    monkeypatch.setenv("SMB_HOST", "MyNAS")
    _write_config(
        tmp_path, dry_run=False, monkeypatch=monkeypatch, library_base_dir=str(tmp_path / "lib")
    )
    _reset()

    from homeTheater.acquisition.torrent.service import register_owned_movie
    from homeTheater.config import get_config
    from homeTheater.db import init_db, session_scope
    from homeTheater.db.models import OwnedFile, Title

    init_db()
    with session_scope() as s:
        t = Title(tmdb_id=5, title="The Matrix", year=1999, kind=TitleKind.movie)
        s.add(t)
        s.flush()
        tid = t.id

    dest = str(tmp_path / "lib" / "Movies" / "The Matrix (1999)" / "The Matrix (1999).mkv")
    ofid = register_owned_movie(get_config(), tid, dest, "The.Matrix.1999.1080p.BluRay.x264")

    with session_scope() as s:
        of = s.get(OwnedFile, ofid)
        assert of.title_id == tid  # linked to the known title, not a re-resolved dup
        assert of.path == r"\\MyNAS\T\Movies\The Matrix (1999)\The Matrix (1999).mkv"
        assert of.resolution == "1080p"  # parsed from the release name, not the clean filename


@respx.mock
async def test_cancel_removes_torrent_and_is_not_a_rejection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_config(tmp_path, dry_run=False, monkeypatch=monkeypatch)
    _reset()
    cid = _seed_approved()

    from homeTheater.db import session_scope
    from homeTheater.db.models import Candidate, CandidateStatus, Download

    with session_scope() as s:
        s.add(Download(candidate_id=cid, external_id=HASH, state="downloading", release="x"))
        s.get(Candidate, cid).status = CandidateStatus.downloading

    route = respx.post(TRANSMISSION).mock(
        side_effect=[
            httpx.Response(409, headers={"X-Transmission-Session-Id": "s"}),
            httpx.Response(200, json={"result": "success", "arguments": {}}),  # torrent-remove
        ]
    )

    from homeTheater.acquisition import cancel_candidate
    from homeTheater.config import get_config

    name = await cancel_candidate(get_config(), cid)

    assert name == "The Matrix"
    with session_scope() as s:
        assert s.get(Candidate, cid).status == CandidateStatus.cancelled
        assert s.query(Download).one().state == "cancelled"
    removes = [c for c in route.calls if b'"torrent-remove"' in c.request.content]
    assert removes and b'"delete-local-data":true' in removes[0].request.content


@respx.mock
async def test_stalled_torrent_fails_after_grace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A grab stuck at 0% past the grace window (dead magnet / no seeders) must
    flip to failed — Transmission reports such torrents as 'downloading' forever."""
    from datetime import UTC, datetime, timedelta

    _write_config(tmp_path, dry_run=False, monkeypatch=monkeypatch)
    _reset()
    cid = _seed_approved()

    from homeTheater.db import session_scope
    from homeTheater.db.models import Candidate, CandidateStatus, Download

    with session_scope() as s:
        d = Download(candidate_id=cid, external_id=HASH, state="downloading", release="x")
        s.add(d)
        s.flush()
        d.created_at = datetime.now(UTC) - timedelta(hours=10)  # past the 6h grace
        s.get(Candidate, cid).status = CandidateStatus.downloading

    # Transmission: status 4 (downloading), 0% — the classic stalled state.
    torrents = {
        "result": "success",
        "arguments": {
            "torrents": [
                {
                    "hashString": HASH,
                    "percentDone": 0.0,
                    "status": 4,
                    "downloadDir": "/d",
                    "error": 0,
                    "errorString": "",
                }
            ]
        },
    }
    respx.post(TRANSMISSION).mock(
        side_effect=[
            httpx.Response(409, headers={"X-Transmission-Session-Id": "s"}),
            httpx.Response(200, json=torrents),
        ]
    )

    from homeTheater.acquisition import sync_downloads
    from homeTheater.config import get_config

    stats = await sync_downloads(get_config())

    assert stats.failed == 1
    with session_scope() as s:
        assert s.get(Candidate, cid).status == CandidateStatus.failed
        assert s.query(Download).one().state == "failed"


# --- malware guard -----------------------------------------------------------


def test_select_rejects_executable_styled_names() -> None:
    """A '... .exe' release never wins, whatever its seeders say."""
    releases = [
        TorrentRelease(
            "piratebay",
            "Movie 2026 1080p WEB-DL DDP5 1 H 264-FLUX .exe",
            900,
            1,
            None,
            infohash="a" * 40,
        ),
        TorrentRelease("piratebay", "Movie 2026 1080p WEB", 10, 1, None, infohash="b" * 40),
    ]
    picked = select_release(releases, allowed_resolutions=["1080p"], min_seeders=1)
    assert picked is not None and picked.infohash == "b" * 40


def test_unsafe_content_verdicts() -> None:
    from homeTheater.acquisition.torrent.service import _unsafe_content

    assert _unsafe_content(None) is None  # magnet metadata not resolved yet
    assert _unsafe_content([]) is None
    verdict = _unsafe_content(["Movie 2026 1080p H 264-FLUX .exe"])  # padded extension
    assert verdict is not None and "executable" in verdict
    verdict = _unsafe_content(["movie.rar", "movie.nfo"])
    assert verdict is not None and "no media" in verdict
    assert _unsafe_content(["Release/movie.mkv", "Release/info.nfo"]) is None


@respx.mock
async def test_sync_quarantines_executable_torrent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A torrent whose file list turns out to be an exe is removed (with data)
    mid-download and the candidate fails — it must never reach import."""

    _write_config(tmp_path, dry_run=False, monkeypatch=monkeypatch)
    _reset()
    cid = _seed_approved()
    _seed_downloading(cid)

    torrents = {
        "result": "success",
        "arguments": {
            "torrents": [
                {
                    "hashString": HASH,
                    "name": "The Matrix 1999 1080p FLUX .exe",
                    "percentDone": 0.05,
                    "status": 4,
                    "downloadDir": "/d",
                    "error": 0,
                    "errorString": "",
                    "files": [{"name": "The Matrix 1999 1080p FLUX .exe", "length": 1258778624}],
                }
            ]
        },
    }
    route = respx.post(TRANSMISSION).mock(
        side_effect=[
            httpx.Response(409, headers={"X-Transmission-Session-Id": "s"}),
            httpx.Response(200, json=torrents),
            httpx.Response(200, json={"result": "success", "arguments": {}}),  # torrent-remove
        ]
    )

    from homeTheater.acquisition import sync_downloads
    from homeTheater.config import get_config
    from homeTheater.db import session_scope
    from homeTheater.db.models import Candidate, CandidateStatus, Download

    stats = await sync_downloads(get_config())

    assert stats.failed == 1 and any("executable" in e for e in stats.errors)
    removes = [c for c in route.calls if b'"torrent-remove"' in c.request.content]
    assert removes and b'"delete-local-data":true' in removes[0].request.content
    with session_scope() as s:
        dl = s.query(Download).one()
        assert dl.state == "failed" and "malware" in dl.error
        assert s.get(Candidate, cid).status == CandidateStatus.failed


@respx.mock
async def test_requeue_after_quarantine_skips_banned_hash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After a torrent is quarantined, re-queueing the candidate must pick a
    different release — the fake's listing name looks clean, so only the
    infohash ban prevents an endless grab/quarantine loop."""

    _write_config(tmp_path, dry_run=False, monkeypatch=monkeypatch)
    _reset()
    cid = _seed_approved()

    from homeTheater.db import session_scope
    from homeTheater.db.models import Candidate, CandidateStatus, Download

    bad_hash = "f" * 40
    with session_scope() as s:
        s.add(
            Download(
                candidate_id=cid,
                external_id=bad_hash,
                state="failed",
                release="The Matrix 1999 2160p WEB",
                error="removed: torrent contains an executable — likely malware",
            )
        )
        s.get(Candidate, cid).status = CandidateStatus.failed

    rows = [
        {  # the quarantined fake, still the top listing by seeders
            "id": "9",
            "name": "The Matrix 1999 2160p WEB",
            "info_hash": bad_hash,
            "seeders": "999",
            "leechers": "1",
            "size": "1258778624",
        },
        *_apibay_rows(),
    ]
    respx.get(f"{APIBAY}/q.php").mock(return_value=httpx.Response(200, json=rows))
    respx.post(TRANSMISSION).mock(
        side_effect=[
            httpx.Response(409, headers={"X-Transmission-Session-Id": "s"}),
            httpx.Response(
                200,
                json={
                    "result": "success",
                    "arguments": {"torrent-added": {"hashString": HASH, "name": "ok"}},
                },
            ),
        ]
    )

    from homeTheater.acquisition import queue_candidate
    from homeTheater.config import get_config

    outcome = await queue_candidate(get_config(), cid)

    assert outcome.queued
    with session_scope() as s:
        hashes = {d.external_id for d in s.query(Download).all()}
        assert bad_hash in hashes  # the ban record stays
        assert HASH in hashes  # the clean 1080p release was grabbed instead


# --- import resume / no-cascade ---------------------------------------------


def test_import_skips_file_already_in_place(tmp_path: Path) -> None:
    """Retrying a pack must not re-copy episodes that already landed."""
    from homeTheater.acquisition.torrent.importer import LocalLibraryTarget

    src = tmp_path / "src.mkv"
    src.write_bytes(b"x" * 1000)
    lib = tmp_path / "lib"
    dest = lib / "TV Shows" / "S" / "Season 01" / "ep.mkv"
    dest.parent.mkdir(parents=True)
    dest.write_bytes(b"x" * 1000)  # same size → already imported
    before = dest.stat().st_mtime_ns
    progress: list[tuple[int, int]] = []

    out = LocalLibraryTarget(str(lib)).import_file(
        str(src), "TV Shows/S/Season 01", "ep.mkv", lambda c, t: progress.append((c, t))
    )

    assert out == str(dest) and dest.stat().st_mtime_ns == before  # untouched
    assert progress == [(1000, 1000)]  # reported as complete


def test_import_finishes_stale_complete_part(tmp_path: Path) -> None:
    """A full-size .part from this same source, left by a run that died before the
    rename, is renamed into place with no second copy."""
    from homeTheater.acquisition.torrent import importer
    from homeTheater.acquisition.torrent.importer import LocalLibraryTarget

    src = tmp_path / "src.mkv"
    src.write_bytes(b"y" * 500)
    lib = tmp_path / "lib"
    part = lib / "Movies" / "M" / "M.mkv.part"
    part.parent.mkdir(parents=True)
    part.write_bytes(b"y" * 500)
    importer._write_sidecar(str(part), importer._source_stamp(src.stat(), None))
    part_inode = part.stat().st_ino

    out = LocalLibraryTarget(str(lib)).import_file(str(src), "Movies/M", "M.mkv")

    assert Path(out).read_bytes() == b"y" * 500
    assert Path(out).stat().st_ino == part_inode  # renamed, not re-copied
    assert not part.exists()


def test_import_replaces_partial_stale_part(tmp_path: Path) -> None:
    from homeTheater.acquisition.torrent.importer import LocalLibraryTarget

    src = tmp_path / "src.mkv"
    src.write_bytes(b"z" * 800)
    lib = tmp_path / "lib"
    part = lib / "Movies" / "M" / "M.mkv.part"
    part.parent.mkdir(parents=True)
    part.write_bytes(b"z" * 10)  # truncated leftover

    out = LocalLibraryTarget(str(lib)).import_file(str(src), "Movies/M", "M.mkv")

    assert Path(out).read_bytes() == b"z" * 800
    assert not part.exists()


@respx.mock
async def test_sync_one_failed_import_does_not_block_others(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A per-file import failure (not a lost mount) must let the other completed
    downloads import in the same sweep."""
    _write_config(
        tmp_path, dry_run=False, monkeypatch=monkeypatch, library_base_dir=str(tmp_path / "lib")
    )
    _reset()
    from homeTheater.db import init_db, session_scope
    from homeTheater.db.models import Candidate, CandidateSource, CandidateStatus, Download, Title

    init_db()
    with session_scope() as s:
        ids = []
        for i, name in enumerate(["Broken", "Fine"]):
            t = Title(tmdb_id=100 + i, title=name, year=2000, kind=TitleKind.movie)
            s.add(t)
            s.flush()
            c = Candidate(
                title_id=t.id, source=CandidateSource.manual, status=CandidateStatus.downloading
            )
            s.add(c)
            s.flush()
            s.add(
                Download(
                    candidate_id=c.id, external_id=str(i) * 40, state="downloading", release=name
                )
            )
            ids.append(c.id)

    dl_dir = tmp_path / "dl"
    dl_dir.mkdir()
    (dl_dir / "fine.mkv").write_bytes(b"ok" * 100)  # "broken.mkv" does not exist

    def status_for(name: str, h: str) -> dict:
        return {
            "hashString": h,
            "name": name,
            "percentDone": 1.0,
            "status": 6,
            "downloadDir": str(dl_dir),
            "error": 0,
            "errorString": "",
        }

    respx.post(TRANSMISSION).mock(
        side_effect=[
            httpx.Response(409, headers={"X-Transmission-Session-Id": "s"}),
            httpx.Response(
                200,
                json={
                    "result": "success",
                    "arguments": {"torrents": [status_for("broken.mkv", "0" * 40)]},
                },
            ),
            httpx.Response(
                200,
                json={
                    "result": "success",
                    "arguments": {"torrents": [status_for("fine.mkv", "1" * 40)]},
                },
            ),
        ]
    )

    from homeTheater.acquisition import sync_downloads
    from homeTheater.config import get_config

    stats = await sync_downloads(get_config())

    assert stats.completed == 1 and len(stats.errors) == 1
    with session_scope() as s:
        by_title = {
            s.get(Title, s.get(Candidate, c.id).title_id).title: c.status
            for c in s.query(Candidate)
        }
        assert by_title["Broken"] == CandidateStatus.downloading  # retried next sweep
        assert by_title["Fine"] == CandidateStatus.imported  # not held hostage


def test_finalize_overwrites_busy_zero_byte_dest(tmp_path: Path) -> None:
    """A leftover wrong-size dest (the raced 0-byte file) is replaced, not
    treated as done — the case that wedged Lioness S02E02."""
    from homeTheater.acquisition.torrent.importer import LocalLibraryTarget

    src = tmp_path / "src.mkv"
    src.write_bytes(b"v" * 2000)
    lib = tmp_path / "lib"
    dest = lib / "TV Shows" / "S" / "Season 02" / "ep.mkv"
    dest.parent.mkdir(parents=True)
    dest.write_bytes(b"")  # 0-byte leftover from an interrupted/raced import

    out = LocalLibraryTarget(str(lib)).import_file(str(src), "TV Shows/S/Season 02", "ep.mkv")

    assert Path(out).read_bytes() == b"v" * 2000
    assert not Path(str(dest) + ".part").exists()


def test_finalize_raises_retryable_when_nas_holds_dest_busy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If the NAS won't release the dest (EBUSY on both replace and remove), the
    error is clear and the completed .part is left for the next sweep."""
    import errno as _errno

    from homeTheater.acquisition.torrent import importer
    from homeTheater.acquisition.torrent.importer import ImportError_, LocalLibraryTarget

    src = tmp_path / "src.mkv"
    src.write_bytes(b"w" * 1500)
    lib = tmp_path / "lib"
    dest = lib / "Movies" / "M" / "M.mkv"
    dest.parent.mkdir(parents=True)
    dest.write_bytes(b"")

    def busy(*_a: object, **_k: object) -> None:
        raise OSError(_errno.EBUSY, "Resource busy")

    monkeypatch.setattr(importer.os, "replace", busy)
    monkeypatch.setattr(importer.os, "remove", busy)

    target = LocalLibraryTarget(str(lib))
    with pytest.raises(ImportError_, match="busy"):
        target.import_file(str(src), "Movies/M", "M.mkv")
    # the freshly-copied .part survives for the retry
    assert (dest.parent / "M.mkv.part").read_bytes() == b"w" * 1500


def test_import_eio_raises_nas_unavailable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An EIO mid-copy is classified as a transport fault (retryable), and the
    partial .part is kept for the resumable retry."""
    import errno as _errno

    from homeTheater.acquisition.torrent import importer
    from homeTheater.acquisition.torrent.importer import LocalLibraryTarget, NasUnavailableError

    src = tmp_path / "src.mkv"
    src.write_bytes(b"q" * 4000)
    lib = tmp_path / "lib"

    real_replace = importer.os.replace

    def eio_replace(*_a: object, **_k: object) -> None:
        raise OSError(_errno.EIO, "Input/output error")

    monkeypatch.setattr(importer.os, "replace", eio_replace)
    # the whole finalize path faults, so _finalize_local exhausts its fallback
    monkeypatch.setattr(importer.os, "remove", eio_replace)
    monkeypatch.setattr(importer.os, "rename", eio_replace)

    with pytest.raises(NasUnavailableError, match="faulted"):
        LocalLibraryTarget(str(lib)).import_file(str(src), "Movies/M", "M.mkv")
    monkeypatch.setattr(importer.os, "replace", real_replace)


def test_non_transport_oserror_is_plain_import_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import errno as _errno

    from homeTheater.acquisition.torrent import importer
    from homeTheater.acquisition.torrent.importer import ImportError_, NasUnavailableError

    src = tmp_path / "src.mkv"
    src.write_bytes(b"q" * 100)

    def eacces(*_a: object, **_k: object) -> None:
        raise OSError(_errno.EACCES, "Permission denied")

    monkeypatch.setattr(importer.os, "replace", eacces)
    monkeypatch.setattr(importer.os, "remove", eacces)
    monkeypatch.setattr(importer.os, "rename", eacces)
    with pytest.raises(ImportError_) as ei:
        importer.LocalLibraryTarget(str(tmp_path / "lib")).import_file(
            str(src), "Movies/M", "M.mkv"
        )
    assert not isinstance(ei.value, NasUnavailableError)  # a real error, not a backoff


@respx.mock
async def test_sync_defers_remaining_imports_on_nas_fault(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When one completed import faults on the NAS link, the rest of the sweep is
    deferred (not attempted) so we don't thrash a faulting share."""
    _write_config(
        tmp_path, dry_run=False, monkeypatch=monkeypatch, library_base_dir=str(tmp_path / "lib")
    )
    _reset()
    from homeTheater.acquisition.torrent import service
    from homeTheater.db import init_db, session_scope
    from homeTheater.db.models import Candidate, CandidateSource, CandidateStatus, Download, Title

    init_db()
    with session_scope() as s:
        for i in range(2):
            t = Title(tmdb_id=500 + i, title=f"M{i}", year=2000, kind=TitleKind.movie)
            s.add(t)
            s.flush()
            c = Candidate(
                title_id=t.id, source=CandidateSource.manual, status=CandidateStatus.downloading
            )
            s.add(c)
            s.flush()
            s.add(
                Download(
                    candidate_id=c.id, external_id=str(i) * 40, state="downloading", release=f"M{i}"
                )
            )

    dl_dir = tmp_path / "dl"
    dl_dir.mkdir()
    (dl_dir / "a.mkv").write_bytes(b"x" * 100)
    (dl_dir / "b.mkv").write_bytes(b"y" * 100)

    def status_for(name: str, h: str) -> dict:
        return {
            "hashString": h,
            "name": name,
            "percentDone": 1.0,
            "status": 6,
            "downloadDir": str(dl_dir),
            "error": 0,
            "errorString": "",
        }

    respx.post(TRANSMISSION).mock(
        side_effect=[
            httpx.Response(409, headers={"X-Transmission-Session-Id": "s"}),
            httpx.Response(
                200,
                json={
                    "result": "success",
                    "arguments": {"torrents": [status_for("a.mkv", "0" * 40)]},
                },
            ),
            httpx.Response(
                200,
                json={
                    "result": "success",
                    "arguments": {"torrents": [status_for("b.mkv", "1" * 40)]},
                },
            ),
        ]
    )

    calls = {"n": 0}
    from homeTheater.acquisition.torrent.importer import NasUnavailableError

    def fault_first(*_a: object, **_k: object) -> str:
        calls["n"] += 1
        raise NasUnavailableError(
            "NAS link faulted copying 'a.mkv' (Input/output error); backing off."
        )

    monkeypatch.setattr(service, "import_completed_movie", fault_first, raising=False)
    # patch where it's imported lazily inside _finish_completed
    import homeTheater.acquisition.torrent.importer as imp

    monkeypatch.setattr(imp, "import_completed_movie", fault_first)

    from homeTheater.acquisition import sync_downloads
    from homeTheater.config import get_config

    stats = await sync_downloads(get_config())

    # only the first completed import was attempted; the second was deferred
    assert calls["n"] == 1
    assert any("NAS unavailable" in e for e in stats.errors)


@respx.mock
async def test_grab_screens_out_executable_before_download(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A release with a clean listing name but an .exe inside is removed right
    after the magnet is added (metadata phase) — never left downloading — and
    banned so the same hash isn't re-grabbed."""
    _write_config(tmp_path, dry_run=False, monkeypatch=monkeypatch)
    _reset()
    cid = _seed_approved()

    respx.get(f"{APIBAY}/q.php").mock(
        return_value=httpx.Response(
            200,
            json=[
                {
                    "id": "1",
                    "name": "The Matrix 1999 1080p BluRay x264",  # clean listing
                    "info_hash": HASH,
                    "seeders": "500",
                    "leechers": "1",
                    "size": "1500000000",
                }
            ],
        )
    )
    add_ok = {
        "result": "success",
        "arguments": {"torrent-added": {"hashString": HASH, "name": "The Matrix 1999"}},
    }
    # metadata resolves to a single .exe → torrent-get returns that file list
    meta = {
        "result": "success",
        "arguments": {
            "torrents": [
                {
                    "hashString": HASH,
                    "name": "The Matrix 1999",
                    "percentDone": 0.0,
                    "status": 4,
                    "downloadDir": "/d",
                    "error": 0,
                    "errorString": "",
                    "files": [{"name": "The Matrix 1999 1080p .exe", "length": 1500000000}],
                }
            ]
        },
    }
    route = respx.post(TRANSMISSION).mock(
        side_effect=[
            httpx.Response(409, headers={"X-Transmission-Session-Id": "s"}),
            httpx.Response(200, json=add_ok),  # torrent-add
            httpx.Response(200, json={"result": "success", "arguments": {}}),  # torrent-set
            httpx.Response(200, json=meta),  # torrent-get (screen)
            httpx.Response(200, json={"result": "success", "arguments": {}}),  # torrent-remove
        ]
    )

    from homeTheater.acquisition import queue_candidate
    from homeTheater.config import get_config
    from homeTheater.db import session_scope
    from homeTheater.db.models import Candidate, CandidateStatus, Download

    outcome = await queue_candidate(get_config(), cid)

    assert not outcome.queued and "dropped" in outcome.message
    removes = [c for c in route.calls if b'"torrent-remove"' in c.request.content]
    assert removes and b'"delete-local-data":true' in removes[0].request.content
    with session_scope() as s:
        dl = s.query(Download).one()  # a ban record, not an active download
        assert dl.state == "failed" and "removed:" in dl.error
        # candidate stays approvable so the next cycle tries a different release
        assert s.get(Candidate, cid).status == CandidateStatus.approved


@respx.mock
async def test_grab_keeps_clean_release(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A release whose metadata is a real media file downloads normally."""
    _write_config(tmp_path, dry_run=False, monkeypatch=monkeypatch)
    _reset()
    cid = _seed_approved()

    respx.get(f"{APIBAY}/q.php").mock(return_value=httpx.Response(200, json=_apibay_rows()))
    add_ok = {
        "result": "success",
        "arguments": {"torrent-added": {"hashString": HASH, "name": "The Matrix 1999 1080p"}},
    }
    meta = {
        "result": "success",
        "arguments": {
            "torrents": [
                {
                    "hashString": HASH,
                    "name": "The Matrix 1999 1080p",
                    "percentDone": 0.0,
                    "status": 4,
                    "downloadDir": "/d",
                    "error": 0,
                    "errorString": "",
                    "files": [
                        {"name": "The.Matrix.1999.1080p.BluRay.x264.mkv", "length": 1500000000}
                    ],
                }
            ]
        },
    }
    respx.post(TRANSMISSION).mock(
        side_effect=[
            httpx.Response(409, headers={"X-Transmission-Session-Id": "s"}),
            httpx.Response(200, json=add_ok),
            httpx.Response(200, json=meta),
        ]
    )

    from homeTheater.acquisition import queue_candidate
    from homeTheater.config import get_config
    from homeTheater.db import session_scope
    from homeTheater.db.models import Candidate, CandidateStatus, Download

    outcome = await queue_candidate(get_config(), cid)

    assert outcome.queued
    with session_scope() as s:
        dl = s.query(Download).one()
        assert dl.state == "downloading" and dl.external_id == HASH
        assert s.get(Candidate, cid).status == CandidateStatus.queued


def test_resume_appends_from_partial_part(tmp_path: Path) -> None:
    """A partial .part from the same source is resumed (append), not re-copied."""
    from homeTheater.acquisition.torrent import importer
    from homeTheater.acquisition.torrent.importer import LocalLibraryTarget

    src = tmp_path / "src.mkv"
    src.write_bytes(bytes(range(256)) * 40)  # 10240 bytes, deterministic
    lib = tmp_path / "lib"
    dest_dir = lib / "Movies" / "M"
    dest_dir.mkdir(parents=True)
    part = dest_dir / "M.mkv.part"
    part.write_bytes(src.read_bytes()[:6000])  # a prior faulted copy left 6000 bytes
    importer._write_sidecar(str(part), importer._source_stamp(src.stat(), None))

    seen: list[int] = []
    out = LocalLibraryTarget(str(lib)).import_file(
        str(src), "Movies/M", "M.mkv", lambda c, t: seen.append(c)
    )

    assert Path(out).read_bytes() == src.read_bytes()  # correct, no corruption
    assert seen and seen[0] == 6000  # progress started from the resume point


class _TransmissionRules:
    """Applies RPC calls the way Transmission does: ``torrent-add`` ignores arguments
    it doesn't define, which seed limits are, and only ``torrent-set`` changes them.
    The test then asks what the torrent ended up with, not what the client sent."""

    TORRENT_ADD_ARGS = frozenset({"filename", "paused", "download-dir"})

    def __init__(self) -> None:
        self.torrents: dict[str, dict] = {}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        import json as _json

        body = _json.loads(request.content)
        args = body["arguments"]
        if body["method"] == "torrent-add":
            kept = {k: v for k, v in args.items() if k in self.TORRENT_ADD_ARGS}
            self.torrents[HASH] = {"seedRatioMode": 0, **kept}
            added = {"torrent-added": {"hashString": HASH, "name": "x"}}
            return httpx.Response(200, json={"result": "success", "arguments": added})
        if body["method"] == "torrent-set":
            for infohash in args["ids"]:
                self.torrents[infohash].update(
                    {k: v for k, v in args.items() if k.startswith("seedRatio")}
                )
        return httpx.Response(200, json={"result": "success", "arguments": {}})


@respx.mock
async def test_a21_seed_limit_actually_reaches_the_torrent() -> None:
    """A finished torrent has to stop uploading (we're not a seedbox). Seed limits on
    ``torrent-add`` are silently dropped, so they have to go through ``torrent-set``."""
    rules = _TransmissionRules()
    respx.post(TRANSMISSION).mock(side_effect=rules)
    async with httpx.AsyncClient() as http:
        await TransmissionClient(TRANSMISSION, http).add_magnet(
            "magnet:?xt=urn:btih:" + HASH, download_dir=None, seed_ratio_limit=0.0
        )

    assert rules.torrents[HASH]["seedRatioMode"] == 1
    assert rules.torrents[HASH]["seedRatioLimit"] == 0.0


@respx.mock
async def test_a21_negative_ratio_means_seed_indefinitely() -> None:
    rules = _TransmissionRules()
    respx.post(TRANSMISSION).mock(side_effect=rules)
    async with httpx.AsyncClient() as http:
        await TransmissionClient(TRANSMISSION, http).add_magnet(
            "magnet:?xt=urn:btih:" + HASH, download_dir=None, seed_ratio_limit=-1.0
        )

    assert rules.torrents[HASH]["seedRatioMode"] == 2
    assert "seedRatioLimit" not in rules.torrents[HASH]


@respx.mock
async def test_a21_failed_seed_limit_still_returns_the_added_torrent() -> None:
    """The torrent is in the client by then: losing track of it is worse."""

    def respond(request: httpx.Request) -> httpx.Response:
        if b'"torrent-set"' in request.content:
            return httpx.Response(500)
        added = {"torrent-added": {"hashString": HASH, "name": "x"}}
        return httpx.Response(200, json={"result": "success", "arguments": added})

    respx.post(TRANSMISSION).mock(side_effect=respond)
    async with httpx.AsyncClient() as http:
        got = await TransmissionClient(TRANSMISSION, http).add_magnet(
            "magnet:?xt=urn:btih:" + HASH, download_dir=None, seed_ratio_limit=0.0
        )

    assert got.infohash == HASH


@respx.mock
async def test_restart_keeps_quarantine_ban_and_picks_different_release(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Restarting a candidate whose grab was quarantined must keep the ban and
    grab a *different* release — not delete the ban and re-pick the same fake."""
    _write_config(tmp_path, dry_run=False, monkeypatch=monkeypatch)
    _reset()
    cid = _seed_approved()

    from homeTheater.db import session_scope
    from homeTheater.db.models import Candidate, CandidateStatus, Download

    bad = "f" * 40
    with session_scope() as s:
        s.add(
            Download(
                candidate_id=cid,
                external_id=bad,
                state="failed",
                release="The Matrix 1999 1080p WEB",
                error="removed: executable 'x.exe' and no media (likely malware)",
            )
        )
        s.get(Candidate, cid).status = CandidateStatus.failed

    # Search still returns the banned fake (top) + a clean 1080p release.
    rows = [
        {
            "id": "9",
            "name": "The Matrix 1999 1080p WEB",
            "info_hash": bad,
            "seeders": "999",
            "leechers": "1",
            "size": "1",
        },
        *_apibay_rows(),
    ]
    respx.get(f"{APIBAY}/q.php").mock(return_value=httpx.Response(200, json=rows))
    add_ok = {
        "result": "success",
        "arguments": {"torrent-added": {"hashString": HASH, "name": "ok"}},
    }
    meta = {
        "result": "success",
        "arguments": {
            "torrents": [
                {
                    "hashString": HASH,
                    "name": "ok",
                    "percentDone": 0.0,
                    "status": 4,
                    "downloadDir": "/d",
                    "error": 0,
                    "errorString": "",
                    "files": [{"name": "The.Matrix.1999.1080p.BluRay.x264.mkv", "length": 1}],
                }
            ]
        },
    }
    respx.post(TRANSMISSION).mock(
        side_effect=[
            httpx.Response(409, headers={"X-Transmission-Session-Id": "s"}),
            httpx.Response(200, json=add_ok),  # torrent-add
            httpx.Response(200, json=meta),  # screen torrent-get
        ]
    )

    from homeTheater.acquisition import restart_candidate
    from homeTheater.config import get_config

    outcome = await restart_candidate(get_config(), cid)

    assert outcome.queued
    with session_scope() as s:
        rows = {(d.external_id, d.state) for d in s.query(Download).all()}
        assert (bad, "failed") in rows  # ban record survived the restart
        assert (HASH, "downloading") in rows  # a different, clean release grabbed


def test_build_query_strips_apostrophes() -> None:
    """Scene releases drop apostrophes: "Widow's Bay" must search as "Widows Bay"
    (the apostrophe form returns 0 hits on the indexer)."""
    from homeTheater.acquisition.torrent.select import build_query
    from homeTheater.db.models import TitleKind

    assert build_query("Widow's Bay", 2026, TitleKind.series, season=1) == "Widows Bay S01"
    assert build_query("Marvel’s Agents", None, TitleKind.series, season=2) == "Marvels Agents S02"
    assert build_query("Bob's Burgers", None, TitleKind.movie, None) == "Bobs Burgers"
    assert build_query("The Matrix", 1999, TitleKind.movie) == "The Matrix 1999"


def test_select_require_hd_rejects_cam_sd_and_unknown_resolution() -> None:
    """require_hd drops cam/ts/tc/screener sources, avi/xvid containers, and
    releases with no detectable HD resolution (the fake-WEB-DL shape)."""
    from homeTheater.acquisition.torrent.select import select_release

    good = TorrentRelease(
        "pb", "Bad Apples 2025 1080p WEB-DL x265-BONE", 1500, 1, None, infohash="a" * 40
    )
    junk = [
        TorrentRelease("pb", "Bad Apples 2025 HDTS x264", 9000, 1, None, infohash="b" * 40),
        TorrentRelease("pb", "Bad Apples 2025 TELESYNC 720p", 9000, 1, None, infohash="c" * 40),
        TorrentRelease("pb", "Bad.Apples.2025.HDRip.XviD.AC3", 9000, 1, None, infohash="d" * 40),
        TorrentRelease(
            "pb", "Bad Apples (2026) WEB-DL [Ukr Dub]", 9000, 1, None, infohash="e" * 40
        ),
        TorrentRelease("pb", "Bad Apples 2025 CAM", 9000, 1, None, infohash="f" * 40),
    ]
    picked = select_release(
        [*junk, good], allowed_resolutions=["1080p", "2160p"], min_seeders=1, require_hd=True
    )
    # Every junk release out-seeds the good one, but all are rejected.
    assert picked is not None and picked.infohash == "a" * 40

    # Each junk release alone yields nothing under require_hd.
    for j in junk:
        assert select_release([j], allowed_resolutions=["1080p", "2160p"], min_seeders=1) is None


def test_select_require_hd_false_keeps_unknown_resolution() -> None:
    """With require_hd off, an unlabeled release is still a (last-ranked) option."""
    from homeTheater.acquisition.torrent.select import select_release

    rel = TorrentRelease("pb", "Some Movie WEB-DL", 50, 1, None, infohash="a" * 40)
    assert (
        select_release([rel], allowed_resolutions=["1080p"], min_seeders=1, require_hd=True) is None
    )
    keep = select_release([rel], allowed_resolutions=[], min_seeders=1, require_hd=False)
    assert keep is not None


def test_low_quality_tag_not_matched_inside_words() -> None:
    """Short tags (ts/tc) must not fire inside real words."""
    from homeTheater.acquisition.torrent.select import select_release

    rel = TorrentRelease("pb", "Guts 2025 1080p WEB-DL x265", 100, 1, None, infohash="a" * 40)
    picked = select_release([rel], allowed_resolutions=["1080p"], min_seeders=1, require_hd=True)
    assert picked is not None  # "Guts" is not a telesync


@respx.mock
async def test_movie_year_fallback_grabs_real_hd_when_year_mismatches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """TMDb year 2026 but releases say 2025: the year query finds only a fake, so
    a title-only retry grabs the real HD release."""
    _write_config(tmp_path, dry_run=False, monkeypatch=monkeypatch)
    _reset()
    from homeTheater.db import init_db, session_scope
    from homeTheater.db.models import Candidate, CandidateSource, CandidateStatus, Title

    init_db()
    with session_scope() as s:
        t = Title(tmdb_id=777, title="Bad Apples", year=2026, kind=TitleKind.movie)
        s.add(t)
        s.flush()
        c = Candidate(
            title_id=t.id, source=CandidateSource.discovery, status=CandidateStatus.approved
        )
        s.add(c)
        s.flush()
        cid = c.id

    def respond(request):  # year query -> fake only; title-only -> real HD
        q = request.url.params.get("q", "")
        if q == "Bad Apples 2026":
            return httpx.Response(
                200, json=[_row_q("Bad Apples (2026) WEB-DL [Ukr Dub]", "e" * 40)]
            )
        if q == "Bad Apples":
            return httpx.Response(
                200,
                json=[
                    _row_q("Bad Apples (2026) WEB-DL [Ukr Dub]", "e" * 40, 9000),
                    _row_q("Bad Apples 2025 1080p WEB-DL x265-BONE", HASH, 1500),
                ],
            )
        return httpx.Response(200, json=[])

    respx.get(f"{APIBAY}/q.php").mock(side_effect=respond)
    respx.post(TRANSMISSION).mock(
        side_effect=[
            httpx.Response(409, headers={"X-Transmission-Session-Id": "s"}),
            httpx.Response(
                200,
                json={
                    "result": "success",
                    "arguments": {"torrent-added": {"hashString": HASH, "name": "ok"}},
                },
            ),
            httpx.Response(
                200,
                json={
                    "result": "success",
                    "arguments": {
                        "torrents": [
                            {
                                "hashString": HASH,
                                "name": "ok",
                                "percentDone": 0.0,
                                "status": 4,
                                "downloadDir": "/d",
                                "error": 0,
                                "errorString": "",
                                "files": [
                                    {
                                        "name": "Bad.Apples.2025.1080p.WEB-DL.x265-BONE.mkv",
                                        "length": 1,
                                    }
                                ],
                            }
                        ]
                    },
                },
            ),
        ]
    )

    from homeTheater.acquisition import queue_candidate
    from homeTheater.config import get_config
    from homeTheater.db.models import Download

    outcome = await queue_candidate(get_config(), cid)
    assert outcome.queued
    with session_scope() as s:
        assert s.query(Download).one().external_id == HASH  # the real 2025 HD, not the fake


def _row_q(name: str, infohash: str, seeders: int = 100) -> dict:
    return {
        "id": "1",
        "name": name,
        "info_hash": infohash,
        "seeders": str(seeders),
        "leechers": "1",
        "size": "1500000000",
    }


@respx.mock
async def test_grab_refused_when_local_disk_low(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A critically-low download dir makes the grab fail fast with a clear
    message instead of starting a download that would ENOSPC."""
    _write_config(tmp_path, dry_run=False, monkeypatch=monkeypatch)
    _reset()
    cid = _seed_approved()

    # Force a tiny free-space reading + a high threshold so the guard trips.
    import homeTheater.acquisition.torrent.service as svc

    monkeypatch.setattr(svc, "_free_gb", lambda path: 0.3)
    from homeTheater.config import get_config

    cfg = get_config()
    object.__setattr__(cfg.torrent, "min_free_gb", 5.0)

    from homeTheater.acquisition import queue_candidate
    from homeTheater.db import session_scope
    from homeTheater.db.models import Download

    outcome = await queue_candidate(cfg, cid)
    assert not outcome.queued and "low local disk space" in outcome.message
    with session_scope() as s:
        assert s.query(Download).count() == 0  # nothing grabbed


def test_select_movie_rejects_tv_episode_matches() -> None:
    """A movie search must not grab a TV episode whose title contains the movie
    name ("Digger" -> "Moonshiners S16E04 Digger Knows Best")."""
    from homeTheater.acquisition.torrent.select import select_release

    episode = TorrentRelease(
        "pb",
        "Moonshiners S16E04 Digger Knows Best 1080p WEB-DL H264-RAWR",
        900,
        1,
        None,
        infohash="a" * 40,
    )
    real = TorrentRelease(
        "pb", "Digger 2026 1080p WEB-DL x265-BONE", 50, 1, None, infohash="b" * 40
    )

    # Without movie=, the high-seeded episode would win.
    assert (
        select_release([episode], allowed_resolutions=["1080p"], min_seeders=1, movie=True) is None
    )
    picked = select_release(
        [episode, real], allowed_resolutions=["1080p"], min_seeders=1, movie=True
    )
    assert picked is not None and picked.infohash == "b" * 40  # the actual movie


def test_select_movie_title_and_year_guards() -> None:
    """A movie grab requires the release's title to BE the movie and its year to
    be within ±1 — rejecting same-word junk and different-year films."""
    from homeTheater.acquisition.torrent.select import select_release

    reject = [
        TorrentRelease(
            "pb",
            "OnlyTarts.24.06.28.Era.Queen.Gold.Digger.XXX.1080p",
            9000,
            1,
            None,
            infohash="a" * 40,
        ),
        TorrentRelease(
            "pb",
            "Moonshiners S16E04 Digger Knows Best 1080p WEB-DL",
            9000,
            1,
            None,
            infohash="b" * 40,
        ),
        TorrentRelease(
            "pb", "Digger 2020 1080p AMZN WEB-DL x264", 9000, 1, None, infohash="c" * 40
        ),
    ]
    real = TorrentRelease(
        "pb", "Digger 2026 1080p WEB-DL x265-BONE", 20, 1, None, infohash="d" * 40
    )

    # All the high-seeded junk is rejected; only the real 2026 Digger qualifies.
    assert (
        select_release(
            [*reject],
            allowed_resolutions=["1080p"],
            min_seeders=1,
            movie=True,
            expected_title="Digger",
            expected_year=2026,
        )
        is None
    )
    picked = select_release(
        [*reject, real],
        allowed_resolutions=["1080p"],
        min_seeders=1,
        movie=True,
        expected_title="Digger",
        expected_year=2026,
    )
    assert picked is not None and picked.infohash == "d" * 40

    # ±1 year drift (Bad Apples TMDb 2026 vs release 2025) is still accepted.
    ba = TorrentRelease("pb", "Bad Apples 2025 1080p WEB-DL x265", 100, 1, None, infohash="e" * 40)
    assert (
        select_release(
            [ba],
            allowed_resolutions=["1080p"],
            min_seeders=1,
            movie=True,
            expected_title="Bad Apples",
            expected_year=2026,
        )
        is not None
    )


# --- knaben source ----------------------------------------------------------

KNABEN = "http://knaben.test"


@respx.mock
async def test_knaben_source_parses_hits_and_prefers_live_seeders() -> None:
    from homeTheater.acquisition.torrent.sources import KnabenSource

    magnet = f"magnet:?xt=urn:btih:{'C' * 40}&dn=Seized"
    route = respx.post(f"{KNABEN}/v1").mock(
        return_value=httpx.Response(
            200,
            json={
                "hits": [
                    {  # a day-old upload: the indexer still says 0, the swarm is alive
                        "title": "Seized (2026) 1080p WEBRip 5.1 x264 -YTS",
                        "hash": "C" * 40,
                        "magnetUrl": magnet,
                        "seeders": 0,
                        "liveSeeders": 184,
                        "peers": 0,
                        "livePeers": 59,
                        "bytes": 1_857_573_356,
                    },
                    {"title": "Seized 2026 720p", "hash": "d" * 40, "seeders": 7, "bytes": 0},
                    {"title": "Link only 1080p", "hash": None, "link": "http://x/a.torrent"},
                    {"title": "", "hash": "e" * 40},
                    "junk",
                ]
            },
        )
    )
    async with httpx.AsyncClient() as http:
        src = KnabenSource(KNABEN, http, timeout=5.0)
        results = await src.search("Seized 2026", TitleKind.movie)

    assert [r.title for r in results] == [
        "Seized (2026) 1080p WEBRip 5.1 x264 -YTS",
        "Seized 2026 720p",
    ]
    top, other = results
    assert (top.source, top.seeders, top.leechers) == ("knaben", 184, 59)
    assert top.btih() == "c" * 40 and top.magnet_uri() == magnet
    assert top.size_bytes == 1_857_573_356
    assert other.size_bytes is None and other.magnet_uri() is not None  # built from the hash
    sent = json.loads(route.calls.last.request.content)
    assert sent["query"] == "Seized 2026" and sent["categories"][0] == 3000000


@respx.mock
async def test_knaben_source_tolerates_an_unexpected_body() -> None:
    from homeTheater.acquisition.torrent.sources import KnabenSource

    respx.post(f"{KNABEN}/v1").mock(return_value=httpx.Response(200, json={"hits": None}))
    async with httpx.AsyncClient() as http:
        src = KnabenSource(KNABEN, http, timeout=5.0)
        assert await src.search("Some Show S01", TitleKind.series) == []


async def test_build_sources_includes_knaben() -> None:
    from homeTheater.acquisition.torrent import service as torrent_service
    from homeTheater.config.settings import Torrent

    config = SimpleNamespace(torrent=Torrent(enabled_sources=["piratebay", "knaben"]))
    async with httpx.AsyncClient() as http:
        sources = torrent_service._build_sources(config, http)  # type: ignore[arg-type]
    assert [s.name for s in sources] == ["piratebay", "knaben"]
