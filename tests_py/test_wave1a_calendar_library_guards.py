from __future__ import annotations

import shutil
import subprocess
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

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
from server.worker import resolve_holiday_tag_for_date, worker_tick


def _make_mp3(path: Path, freq: int, duration_sec: float = 3.0, title: str = "T", artist: str = "A") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error", "-f", "lavfi",
            "-i", f"sine=frequency={freq}:sample_rate=48000:duration={duration_sec}",
            "-ac", "2", "-c:a", "libmp3lame", "-b:a", "96k",
            "-metadata", f"title={title}", "-metadata", f"artist={artist}",
            str(path),
        ],
        check=True,
    )


def test_w1_1_ordinary_dates_and_calendar_facts_do_not_crash_worker(tmp_path: Path) -> None:
    cfg = RadioConfig(
        channel_id="CH0713",
        timezone="Asia/Shanghai",
        music_dir=tmp_path / "unmounted_music",
        state_dir=tmp_path / "state",
        work_dir=tmp_path / "work",
        broadcast_dir=tmp_path / "broadcast",
        exchange_dir=tmp_path / "exchange",
        static_dist_dir=tmp_path / "dist",
    )
    cfg.ensure_dirs()
    init_db(cfg.db_path)

    tz = ZoneInfo("Asia/Shanghai")
    # Ordinary dates must reach scan (aborted_unmounted) instead of crashing with OperationalError
    for target_date in ("2027-01-02", "2027-01-03", "2027-06-01"):
        res = worker_tick(
            cfg,
            now_local=datetime(2027, 1, 1, 8, 5, tzinfo=tz),
            target_date=target_date,
            pool_id="default",
        )
        assert res["holidayTag"] is None
        assert any(a.startswith("scan_aborted_snapshot_preserved:aborted_unmounted") for a in res["actions"])

    # Valid vs expired custom holiday fact
    conn = connect_db(cfg.db_path)
    try:
        conn.execute(
            """
            INSERT INTO calendar_facts (id, date_start, date_end, tz, region, category, fact_tier, content, source, verified_at)
            VALUES ('fact-spring-festival', '2027-02-06', '2027-02-08', 'Asia/Shanghai', 'CN', 'holiday', 'station_calendar', '春节', 'test', '2027-01-01T00:00:00Z')
            """
        )
        conn.commit()
    finally:
        conn.close()

    assert resolve_holiday_tag_for_date(cfg.db_path, "2027-02-07") == "fact-spring-festival"
    assert resolve_holiday_tag_for_date(cfg.db_path, "2027-02-09") is None
    assert resolve_holiday_tag_for_date(cfg.db_path, "2027-01-01") == "new_year"
    assert resolve_holiday_tag_for_date(cfg.db_path, "2026-12-31") == "new_year_eve"

    # Already-published date returns early without error
    conn = connect_db(cfg.db_path)
    try:
        conn.execute(
            """
            INSERT INTO published_days (service_date, revision, mode, timezone, day_start_ms, duration_ms,
                media_rel_path, manifest_rel_path, cues_rel_path, etag, published_at)
            VALUES ('2027-06-01', 'r001', 'live', 'Asia/Shanghai', 1811779200000, 86400000,
                '2027-06-01/r001/day.m4a', '2027-06-01/r001/manifest.json', '2027-06-01/r001/cues.json', 'e', '2027-05-31T22:00:00Z')
            """
        )
        conn.commit()
    finally:
        conn.close()

    pub_res = worker_tick(cfg, now_local=datetime(2027, 5, 31, 8, 5, tzinfo=tz), target_date="2027-06-01")
    assert pub_res["actions"] == ["already_published:2027-06-01/r001"]


def test_w1_2_stale_legacy_tracks_isolated_and_duplicate_policy_merge_order_independent(tmp_path: Path) -> None:
    # Part A: Stale missing/corrupt legacy trk-* rows must NEVER leak into candidates/capacity
    m1 = tmp_path / "m1"
    db1 = tmp_path / "db1.sqlite3"
    init_db(db1)
    f1, f2, f3 = m1 / "one.mp3", m1 / "two.mp3", m1 / "three.mp3"
    _make_mp3(f1, 440, 3.0, "One", "A")
    _make_mp3(f2, 523, 3.0, "Two", "B")
    _make_mp3(f3, 659, 3.0, "Three", "C")

    scan_music_library(m1, db1)
    add_all_playable_tracks_to_pool(db1, "default")

    # Remove f1, corrupt f2 BEFORE running first snapshot scan
    f1.unlink()
    f2.write_bytes(b"CORRUPT_DATA" * 20)
    scan_library_snapshot(m1, db1)
    scan_library_snapshot(m1, db1)

    assert get_library_summary(db1)["approvedEligibleCount"] == 0
    assert analyze_pool_capacity(db1, "default", speech_budget_sec=0)["uniquePlayableTracks"] == 0
    conn = connect_db(db1)
    try:
        assert _load_pool_candidates(conn, "default") == []
    finally:
        conn.close()

    # Part B: Order-independent duplicate policy merge (a.mp3 vs z.mp3 same content)
    for restricted_name in ("a.mp3", "z.mp3"):
        m2 = tmp_path / f"dup_{restricted_name}"
        db2 = tmp_path / f"dup_{restricted_name}.sqlite3"
        init_db(db2)
        pa, pz = m2 / "a.mp3", m2 / "z.mp3"
        _make_mp3(pa, 440, 3.0, "Same", "Artist")
        shutil.copy2(pa, pz)

        scan_music_library(m2, db2)
        add_all_playable_tracks_to_pool(db2, "default")

        conn = connect_db(db2)
        try:
            tid = conn.execute("SELECT id FROM tracks WHERE rel_path = ?", (restricted_name,)).fetchone()["id"]
            conn.execute(
                """
                UPDATE pool_members
                SET banned = 1, favorite = 1, weight = 2.5, allowed_dayparts_json = '["night"]'
                WHERE pool_id = 'default' AND track_id = ?
                """,
                (tid,),
            )
            conn.commit()
        finally:
            conn.close()

        scan_library_snapshot(m2, db2)
        scan_library_snapshot(m2, db2)
        approve_recordings_to_pool(db2, "default", approve_all_clean_pending=True)

        conn = connect_db(db2)
        try:
            pms = conn.execute("SELECT * FROM pool_members WHERE pool_id = 'default'").fetchall()
            assert len(pms) == 1
            assert pms[0]["banned"] == 1
            assert pms[0]["favorite"] == 1
            assert pms[0]["weight"] == 2.5
            assert pms[0]["allowed_dayparts_json"] == '["night"]'
            # Banned recording excluded from candidates regardless of file order
            assert _load_pool_candidates(conn, "default") == []
        finally:
            conn.close()


def test_w1_2_non_empty_mass_drop_guard_preserves_snapshot(tmp_path: Path) -> None:
    music_dir = tmp_path / "music"
    db_path = tmp_path / "drop.sqlite3"
    init_db(db_path)

    sub = music_dir / "album_sub"
    _make_mp3(music_dir / "keep.mp3", 440, 2.0, "Keep", "A")
    for i in range(11):
        _make_mp3(sub / f"s_{i:02d}.mp3", 450 + i * 20, 2.0, f"Sub {i}", "B")

    r1 = scan_library_snapshot(music_dir, db_path)
    assert r1.status == "completed"
    assert r1.discovered_count == 12
    approve_recordings_to_pool(db_path, "default", approve_all_clean_pending=True)
    assert get_library_summary(db_path)["approvedEligibleCount"] == 12

    # Remove subdirectory with 11/12 tracks -> drop guard MUST abort and preserve active snapshot!
    shutil.rmtree(sub)
    r2 = scan_library_snapshot(music_dir, db_path)
    assert r2.status == "aborted_drop_guard"
    assert r2.snapshot_id == r1.snapshot_id
    assert get_library_summary(db_path)["approvedEligibleCount"] == 12

    # Explicit confirmation allow_large_drop=True permits intentional bulk removal
    r3 = scan_library_snapshot(music_dir, db_path, allow_large_drop=True)
    assert r3.status == "completed"
    assert get_library_summary(db_path)["approvedEligibleCount"] == 1
