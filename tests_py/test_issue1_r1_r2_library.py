from __future__ import annotations

import shutil
import subprocess
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from server.config import RadioConfig
from server.db import connect_db, init_db
from server.library import (
    approve_recordings_to_pool,
    get_library_summary,
    scan_library_snapshot,
)
from server.pools import add_all_playable_tracks_to_pool
from server.scanner import scan_music_library
from server.scheduler import _load_pool_candidates, analyze_pool_capacity
from server.worker import worker_tick


def _make_mp3(path: Path, freq: int, duration_sec: float, title: str, artist: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        "ffmpeg",
        "-y",
        "-v",
        "error",
        "-f",
        "lavfi",
        "-i",
        f"sine=frequency={freq}:sample_rate=48000:duration={duration_sec}",
        "-ac",
        "2",
        "-c:a",
        "libmp3lame",
        "-b:a",
        "128k",
        "-metadata",
        f"title={title}",
        "-metadata",
        f"artist={artist}",
        str(path),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True)
    assert res.returncode == 0, res.stderr


def test_r1_legacy_trk_migration_preserves_pools_policies_history_and_idempotency(tmp_path: Path) -> None:
    music_dir = tmp_path / "music"
    db_path = tmp_path / "state" / "radio.sqlite3"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    init_db(db_path)

    f1 = music_dir / "track_a.mp3"
    f2 = music_dir / "track_b.mp3"
    _make_mp3(f1, 440, 4.0, "Legacy Alpha", "Composer One")
    _make_mp3(f2, 554, 5.0, "Legacy Beta", "Composer Two")

    # Legacy scan creates trk-* rows
    scan_music_library(music_dir, db_path)
    add_all_playable_tracks_to_pool(db_path, "default")
    add_all_playable_tracks_to_pool(db_path, "evening_picks")

    conn = connect_db(db_path)
    try:
        t1 = conn.execute("SELECT id FROM tracks WHERE rel_path = 'track_a.mp3'").fetchone()["id"]
        t2 = conn.execute("SELECT id FROM tracks WHERE rel_path = 'track_b.mp3'").fetchone()["id"]
        assert t1.startswith("trk-") and t2.startswith("trk-")

        # Customize policies across multiple pools
        conn.execute(
            """
            UPDATE pool_members
            SET favorite = 1, weight = 2.5, banned = 1, allowed_dayparts_json = '["evening"]'
            WHERE pool_id = 'default' AND track_id = ?
            """,
            (t1,),
        )
        conn.execute(
            """
            UPDATE pool_members
            SET favorite = 1, weight = 2.5, banned = 0, allowed_dayparts_json = '["night"]'
            WHERE pool_id = 'default' AND track_id = ?
            """,
            (t2,),
        )
        conn.execute(
            """
            UPDATE pool_members
            SET favorite = 1, weight = 3.0
            WHERE pool_id = 'evening_picks' AND track_id = ?
            """,
            (t2,),
        )
        # Attach historical plan_events & play_history references
        conn.execute(
            """
            INSERT INTO day_plans (service_date, revision, seed, input_hash, status, pool_id, created_at, updated_at)
            VALUES ('2026-12-20', 'r001', 's', 'h', 'published', 'default', '2026-12-20T00:00:00Z', '2026-12-20T00:00:00Z')
            """
        )
        conn.execute(
            """
            INSERT INTO plan_events (event_id, service_date, revision, seq, kind, title, track_id, start_sample, end_sample)
            VALUES ('ev-hist-1', '2026-12-20', 'r001', 1, 'M', 'Legacy Alpha', ?, 0, 192000)
            """,
            (t1,),
        )
        conn.execute(
            """
            INSERT INTO play_history (service_date, track_id, recording_key, work_key, artist, played_at_ms)
            VALUES ('2026-12-20', ?, 'rk', 'wk', 'Composer One', 1700000000000)
            """,
            (t1,),
        )
        conn.commit()
    finally:
        conn.close()

    # First snapshot scan must migrate trk-* -> rv-* WITHOUT dropping pool_members or auto-approving
    snap1 = scan_library_snapshot(music_dir, db_path)
    assert snap1.status == "completed"
    assert snap1.new_recordings == 2

    conn = connect_db(db_path)
    try:
        pms_default = conn.execute(
            "SELECT pm.*, t.rel_path, t.playable FROM pool_members pm JOIN tracks t ON t.id = pm.track_id WHERE pm.pool_id = 'default' ORDER BY t.rel_path"
        ).fetchall()
        assert len(pms_default) == 2
        assert pms_default[0]["track_id"].startswith("rv-")
        assert pms_default[0]["weight"] == 2.5
        assert pms_default[0]["favorite"] == 1
        assert pms_default[0]["banned"] == 1
        assert pms_default[0]["allowed_dayparts_json"] == '["evening"]'
        # Unapproved recordings must NOT become playable automatically
        assert pms_default[0]["playable"] == 0
        assert pms_default[1]["weight"] == 2.5
        assert pms_default[1]["favorite"] == 1
        assert pms_default[1]["banned"] == 0
        assert pms_default[1]["playable"] == 0

        # Multi-pool preserved
        pm_evening = conn.execute(
            "SELECT * FROM pool_members WHERE pool_id = 'evening_picks' ORDER BY weight DESC"
        ).fetchall()
        assert len(pm_evening) == 2
        assert pm_evening[0]["weight"] == 3.0
        assert pm_evening[0]["favorite"] == 1

        # Historical references migrated to rv-*
        ev_hist = conn.execute("SELECT track_id, recording_version_id FROM plan_events WHERE event_id = 'ev-hist-1'").fetchone()
        assert ev_hist["track_id"] == pms_default[0]["track_id"]
        assert ev_hist["recording_version_id"] == pms_default[0]["track_id"]
        ph = conn.execute("SELECT track_id FROM play_history WHERE service_date = '2026-12-20'").fetchone()
        assert ph["track_id"] == pms_default[0]["track_id"]
    finally:
        conn.close()

    # Re-running snapshot scan is completely idempotent
    snap2 = scan_library_snapshot(music_dir, db_path)
    assert snap2.status == "completed"
    assert snap2.unchanged_files == 2

    # Explicit batch approval preserves custom weight/favorite/banned
    app_res = approve_recordings_to_pool(db_path, "default", approve_all_clean_pending=True)
    assert app_res["approvedCount"] == 2

    conn = connect_db(db_path)
    try:
        cands = _load_pool_candidates(conn, "default")
        # Track A is still banned=1 -> excluded from scheduler candidates; Track B is eligible with weight=2.5
        assert len(cands) == 1
        assert cands[0]["rel_path"] == "track_b.mp3"
        assert cands[0]["weight"] == 2.5
        assert cands[0]["favorite"] == 1
    finally:
        conn.close()

    # Same-path content replacement must NOT inherit approval or pool eligibility
    _make_mp3(f2, 740, 6.0, "Replaced Beta", "Composer Three")
    snap3 = scan_library_snapshot(music_dir, db_path)
    assert snap3.replaced_files == 1
    summary = get_library_summary(db_path)
    assert summary["approvedEligibleCount"] == 1  # only track_a remains approved (though banned in default pool)
    conn = connect_db(db_path)
    try:
        assert _load_pool_candidates(conn, "default") == []
    finally:
        conn.close()


def test_r2_partial_missing_duplicate_fallback_corrupt_and_recovery(tmp_path: Path) -> None:
    music_dir = tmp_path / "music"
    db_path = tmp_path / "state" / "radio.sqlite3"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    init_db(db_path)

    f5 = music_dir / "five_sec.mp3"
    f4 = music_dir / "four_sec.mp3"
    f5_backup = tmp_path / "backup_five_sec.mp3"
    _make_mp3(f5, 440, 5.0, "Five Sec", "Artist A")
    _make_mp3(f4, 523, 4.0, "Four Sec", "Artist B")
    shutil.copy2(f5, f5_backup)

    scan_library_snapshot(music_dir, db_path)
    approve_recordings_to_pool(db_path, "default", approve_all_clean_pending=True)
    s0 = get_library_summary(db_path)
    assert s0["approvedEligibleCount"] == 2
    assert 8.5 <= s0["approvedTotalDurationSec"] <= 9.5

    # 1. Partial missing: delete 5s file -> summary, capacity, and scheduler all agree on 4s only
    f5.unlink()
    res_miss = scan_library_snapshot(music_dir, db_path)
    assert res_miss.status == "completed"
    assert res_miss.discovered_count == 1
    s1 = get_library_summary(db_path)
    assert s1["approvedEligibleCount"] == 1
    assert 3.5 <= s1["approvedTotalDurationSec"] <= 4.5
    cap1 = analyze_pool_capacity(db_path, "default", speech_budget_sec=0)
    assert cap1["uniquePlayableTracks"] == 1
    assert 3.5 <= cap1["uniquePlayableSec"] <= 4.5

    # 2. Recovery: restore identical 5s file -> auto-aligned and original approval preserved
    shutil.copy2(f5_backup, f5)
    res_rec = scan_library_snapshot(music_dir, db_path)
    assert res_rec.status == "completed"
    s2 = get_library_summary(db_path)
    assert s2["approvedEligibleCount"] == 2
    assert 8.5 <= s2["approvedTotalDurationSec"] <= 9.5

    # 3. Exact duplicate fallback: add copy of f5, then delete original f5 -> still eligible via copy!
    f5_copy = music_dir / "copies" / "five_sec_copy.mp3"
    f5_copy.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(f5, f5_copy)
    res_dup = scan_library_snapshot(music_dir, db_path)
    assert res_dup.duplicate_files == 1
    f5.unlink()
    scan_library_snapshot(music_dir, db_path)
    s3 = get_library_summary(db_path)
    assert s3["approvedEligibleCount"] == 2
    conn = connect_db(db_path)
    try:
        cands = _load_pool_candidates(conn, "default")
        rels = {c["rel_path"] for c in cands}
        assert "copies/five_sec_copy.mp3" in rels
        assert "four_sec.mp3" in rels
    finally:
        conn.close()

    # 4. Corrupt source file: overwrite f4 with garbage -> excluded from summary & scheduler
    f4.write_bytes(b"NOT_A_VALID_MP3_STREAM" * 16)
    res_cor = scan_library_snapshot(music_dir, db_path)
    assert res_cor.corrupt_files == 1
    s4 = get_library_summary(db_path)
    assert s4["approvedEligibleCount"] == 1
    conn = connect_db(db_path)
    try:
        cands = _load_pool_candidates(conn, "default")
        assert len(cands) == 1
        assert cands[0]["rel_path"] == "copies/five_sec_copy.mp3"
    finally:
        conn.close()


def test_r2_worker_aborts_downstream_when_scan_unmounted_without_affecting_published(tmp_path: Path) -> None:
    missing_music = tmp_path / "unmounted_music"
    config = RadioConfig(
        channel_id="CH0713",
        timezone="Asia/Shanghai",
        music_dir=missing_music,
        state_dir=tmp_path / "state",
        work_dir=tmp_path / "work",
        broadcast_dir=tmp_path / "broadcast",
        exchange_dir=tmp_path / "exchange",
        static_dist_dir=tmp_path / "dist",
    )
    config.ensure_dirs()
    init_db(config.db_path)

    # Seed an already-published today broadcast that must remain untouched
    conn = connect_db(config.db_path)
    try:
        conn.execute(
            """
            INSERT INTO published_days (
                service_date, revision, mode, timezone, day_start_ms, duration_ms,
                media_rel_path, manifest_rel_path, cues_rel_path, etag, published_at
            )
            VALUES (
                '2026-12-29', 'r001', 'live', 'Asia/Shanghai', 1766937600000, 86400000,
                '2026-12-29/r001/day.m4a', '2026-12-29/r001/manifest.json', '2026-12-29/r001/cues.json',
                'etag-1', '2026-12-28T22:00:00Z'
            )
            """
        )
        conn.commit()
    finally:
        conn.close()

    now_local = datetime(2026, 12, 29, 9, 5, tzinfo=ZoneInfo("Asia/Shanghai"))
    res = worker_tick(config, now_local=now_local, pool_id="default", strict_capacity=True)

    assert any(a.startswith("scan_aborted_snapshot_preserved:aborted_unmounted") for a in res["actions"])
    assert not any(a.startswith("planned:") for a in res["actions"])
    assert not any(a.startswith("scripted:") for a in res["actions"])
    assert not any(a.startswith("exported_tts:") for a in res["actions"])

    conn = connect_db(config.db_path)
    try:
        # No tomorrow plan created
        plan_row = conn.execute("SELECT * FROM day_plans WHERE service_date = '2026-12-30'").fetchone()
        assert plan_row is None
        # Job recorded as failed (retryable)
        job_row = conn.execute("SELECT status, error_message FROM jobs WHERE service_date = '2026-12-30' AND step = 'scan_and_plan'").fetchone()
        assert job_row is not None
        assert job_row["status"] == "failed"
        assert "aborted_unmounted" in (job_row["error_message"] or "")
        # Existing published broadcast untouched
        pub = conn.execute("SELECT revision FROM published_days WHERE service_date = '2026-12-29'").fetchone()
        assert pub["revision"] == "r001"
    finally:
        conn.close()
