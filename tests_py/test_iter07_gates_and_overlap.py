from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from server.app import create_app
from server.cli import main as cli_main
from server.config import RadioConfig
from server.db import connect_db, db_session, init_db
from server.deepseek_editor import generate_scripts_for_day_plan
from server.mixer import build_demo_90s_broadcast
from server.overlap_mixer import build_audition_tape
from server.pools import add_all_playable_tracks_to_pool, ensure_pool, import_pool_metadata
from server.production_mixer import (
    PreflightBlockedError,
    cleanup_old_revisions,
    preflight_production_plan,
    publish_revision,
    render_plan_streaming_m4a,
)
from server.scanner import scan_music_library
from server.scheduler import SAMPLE_RATE_48K, compute_service_day_bounds, generate_day_plan
from server.synth_test_audio import generate_test_music_track
from server.worker import resolve_holiday_tag_for_date, worker_tick


def _make_cfg(tmp_path: Path) -> RadioConfig:
    cfg = RadioConfig(
        channel_id="CH0713",
        timezone="Asia/Shanghai",
        music_dir=tmp_path / "music",
        state_dir=tmp_path / "state",
        work_dir=tmp_path / "work",
        broadcast_dir=tmp_path / "broadcast",
        exchange_dir=tmp_path / "exchange",
        static_dist_dir=tmp_path / "dist",
    )
    cfg.ensure_dirs()
    init_db(cfg.db_path)
    return cfg


def test_iter07_section1_probe_blocks_preview_voiced_unvoiced_and_truncated_renders(tmp_path: Path):
    """
    Exact regression for Iter 07 Section 1 probe:
    - Plan A (preview_voiced with publishable=0 take) and Plan B (awaiting_voice with 0 takes)
      MUST both be blocked by read-only preflight AND production render AND publish_revision.
    - max_events_limit is strictly forbidden for production renders.
    """
    cfg = _make_cfg(tmp_path)
    generate_test_music_track(cfg.music_dir / "track_a.wav", duration_sec=5.0, root_hz=261.6, tempo_bpm=78)
    scan_music_library(cfg.music_dir, cfg.db_path)
    add_all_playable_tracks_to_pool(cfg.db_path, "default")

    # Plan A: scripted -> preview_voiced (publishable=0)
    generate_day_plan(cfg.db_path, "CH0713", "2026-12-29", "default", revision="rA", speech_budget_sec=60)
    generate_scripts_for_day_plan(cfg.db_path, "2026-12-29", "rA")
    with db_session(cfg.db_path) as conn:
        conn.execute(
            "UPDATE day_plans SET status = 'preview_voiced' WHERE service_date = '2026-12-29' AND revision = 'rA'"
        )
        conn.execute(
            "UPDATE plan_lines SET publishable = 0 WHERE service_date = '2026-12-29' AND revision = 'rA'"
        )

    pf_a = preflight_production_plan(cfg, "2026-12-29", "rA")
    assert pf_a.ok is False
    assert any("preview_voiced" in r or "publishable=0" in r for r in pf_a.reasons)

    with pytest.raises(PreflightBlockedError):
        render_plan_streaming_m4a(cfg, "2026-12-29", "rA")
    with pytest.raises(PreflightBlockedError):
        render_plan_streaming_m4a(cfg, "2026-12-29", "rA", max_events_limit=3)
    with pytest.raises(PreflightBlockedError):
        publish_revision(cfg, "2026-12-29", "rA", strict_production_qc=True)

    # Plan B: awaiting_voice (no takes)
    generate_day_plan(cfg.db_path, "CH0713", "2026-12-29", "default", revision="rB", speech_budget_sec=60)
    generate_scripts_for_day_plan(cfg.db_path, "2026-12-29", "rB")
    with db_session(cfg.db_path) as conn:
        conn.execute(
            "UPDATE day_plans SET status = 'awaiting_voice' WHERE service_date = '2026-12-29' AND revision = 'rB'"
        )

    pf_b = preflight_production_plan(cfg, "2026-12-29", "rB")
    assert pf_b.ok is False
    with pytest.raises(PreflightBlockedError):
        render_plan_streaming_m4a(cfg, "2026-12-29", "rB")
    with pytest.raises(PreflightBlockedError):
        publish_revision(cfg, "2026-12-29", "rB", strict_production_qc=True)


def test_iter07b_1_init_demo_is_strictly_isolated_from_production_db_and_music(tmp_path: Path, monkeypatch):
    """
    07b #1 regression:
    Running `init-demo` after scanning real tracks MUST NOT mark real tracks `missing_file`,
    MUST NOT inject fixture/cup SFX into production pools, and MUST NOT touch production `published_days`.
    """
    cfg = _make_cfg(tmp_path)
    generate_test_music_track(cfg.music_dir / "real_song_1.wav", duration_sec=4.0, root_hz=261.6, tempo_bpm=78)
    generate_test_music_track(cfg.music_dir / "real_song_2.wav", duration_sec=4.5, root_hz=329.6, tempo_bpm=82)
    scan_music_library(cfg.music_dir, cfg.db_path)
    add_all_playable_tracks_to_pool(cfg.db_path, "default")

    # Record production published_days pointer
    build_demo_90s_broadcast(cfg, service_date="2026-12-29", revision="r-prod")

    monkeypatch.setenv("RADIO_MUSIC_DIR", str(cfg.music_dir))
    monkeypatch.setenv("RADIO_STATE_DIR", str(cfg.state_dir))
    monkeypatch.setenv("RADIO_WORK_DIR", str(cfg.work_dir))
    monkeypatch.setenv("RADIO_BROADCAST_DIR", str(cfg.broadcast_dir))
    monkeypatch.setenv("RADIO_EXCHANGE_DIR", str(cfg.exchange_dir))
    monkeypatch.setenv("RADIO_STATIC_DIST_DIR", str(cfg.static_dist_dir))

    rc = cli_main(["init-demo"])
    assert rc == 0

    conn = connect_db(cfg.db_path)
    try:
        tracks = conn.execute("SELECT rel_path, playable, disabled_reason FROM tracks ORDER BY rel_path").fetchall()
        assert len(tracks) == 2
        assert all(t["playable"] == 1 and t["disabled_reason"] is None for t in tracks)
        assert {t["rel_path"] for t in tracks} == {"real_song_1.wav", "real_song_2.wav"}

        pub = conn.execute("SELECT service_date, revision FROM published_days").fetchall()
        assert len(pub) == 1
        assert pub[0]["service_date"] == "2026-12-29"
        assert pub[0]["revision"] == "r-prod"
    finally:
        conn.close()

    # Demo artifacts live strictly inside demo_sandbox
    assert (cfg.state_dir / "demo_sandbox" / "radio.sqlite3").is_file()


def test_iter07b_2_500_tracks_cross_day_cooldown_zero_violations_without_fake_play_history(tmp_path: Path):
    """
    07b #2 quantitative regression:
    500 distinct 4-minute tracks (unique work_key & artist), speech_budget_sec=0.
    Schedule 12/29 -> mark published in published_days (with 0 rows in play_history) -> schedule 12/30.
    Verify: ~359 tracks per day, 0 relaxations, play_history still empty, and ZERO tracks < 24h apart!
    """
    cfg = _make_cfg(tmp_path)
    dur_samples = 240 * SAMPLE_RATE_48K  # 4 minutes
    now_iso = datetime.now().isoformat()

    ensure_pool(cfg.db_path, "big500", "500 Track Pool")
    with db_session(cfg.db_path) as conn:
        for i in range(500):
            tid = f"trk-{i:04d}"
            conn.execute(
                """
                INSERT INTO tracks (
                    id, recording_key, work_key, rel_path, content_hash, bytes, mtime_ns,
                    duration_samples_48k, title, artist, playable, updated_at
                ) VALUES (?, ?, ?, ?, ?, 1000, 1, ?, ?, ?, 1, ?)
                """,
                (tid, f"rec-{i:04d}", f"work-{i:04d}", f"t{i:04d}.wav", f"h{i:04d}", dur_samples, f"Track {i}", f"Artist {i}", now_iso),
            )
            conn.execute(
                """
                INSERT INTO pool_members (
                    pool_id, track_id, weight, banned, favorite, allowed_dayparts_json,
                    holiday_tags_json, is_vocal, energy, intro_safe_ms, updated_at
                ) VALUES ('big500', ?, 1.0, 0, 0, '[]', '[]', 0, 3, 2000, ?)
                """,
                (tid, now_iso),
            )

    d1 = generate_day_plan(cfg.db_path, "CH0713", "2026-12-29", "big500", revision="r001", speech_budget_sec=0)
    assert d1.music_events >= 355
    assert len(d1.relaxations) == 0

    # Mark 12/29 published WITHOUT polluting play_history with future unplayed slots!
    d1_start_ms, _, _ = compute_service_day_bounds("2026-12-29", "Asia/Shanghai")
    with db_session(cfg.db_path) as conn:
        conn.execute(
            """
            INSERT INTO published_days (
                service_date, revision, mode, timezone, day_start_ms, duration_ms,
                media_rel_path, manifest_rel_path, cues_rel_path, etag, published_at
            ) VALUES ('2026-12-29', 'r001', 'live', 'Asia/Shanghai', ?, 86400000,
                      '2026-12-29/r001/day.m4a', '2026-12-29/r001/manifest.json',
                      '2026-12-29/r001/cues.json', 'etag1', ?)
            """,
            (d1_start_ms, now_iso),
        )

    d2 = generate_day_plan(cfg.db_path, "CH0713", "2026-12-30", "big500", revision="r001", speech_budget_sec=0)
    assert d2.music_events >= 355
    assert len(d2.relaxations) == 0

    d2_start_ms, _, _ = compute_service_day_bounds("2026-12-30", "Asia/Shanghai")
    conn = connect_db(cfg.db_path)
    try:
        # play_history must NOT have been falsely populated by pre-scheduling!
        assert conn.execute("SELECT COUNT(*) FROM play_history").fetchone()[0] == 0

        e1 = conn.execute(
            "SELECT track_id, start_sample FROM plan_events WHERE service_date='2026-12-29' AND revision='r001' AND kind='M'"
        ).fetchall()
        e2 = conn.execute(
            "SELECT track_id, start_sample FROM plan_events WHERE service_date='2026-12-30' AND revision='r001' AND kind='M'"
        ).fetchall()
    finally:
        conn.close()

    t1_map = {r["track_id"]: d1_start_ms + (int(r["start_sample"]) * 1000) // SAMPLE_RATE_48K for r in e1}
    violations = 0
    for r in e2:
        tid = r["track_id"]
        if tid in t1_map:
            t2_ms = d2_start_ms + (int(r["start_sample"]) * 1000) // SAMPLE_RATE_48K
            if t2_ms - t1_map[tid] < 24 * 3600 * 1000:
                violations += 1
    assert violations == 0


def test_iter07_pools_readonly_preview_invalid_daypart_and_worker_curated_pool(tmp_path: Path):
    """
    - pools.py: preview_only=True MUST NOT overwrite ('safe','应急曲库',is_emergency=1)
    - pools.py: misspelled allowed_dayparts raises row_errors instead of widening to []
    - worker.py: curated pool with Track A only NEVER pulls in Track B across 2 worker runs
    - worker.py: 12/31 planning 01/01 resolves holiday_tag='new_year'
    """
    cfg = _make_cfg(tmp_path)
    generate_test_music_track(cfg.music_dir / "track_a.wav", duration_sec=4.0, root_hz=261.6, tempo_bpm=78)
    generate_test_music_track(cfg.music_dir / "track_b.wav", duration_sec=4.0, root_hz=392.0, tempo_bpm=84)
    scan_music_library(cfg.music_dir, cfg.db_path)

    ensure_pool(cfg.db_path, "safe", "应急曲库", "批准应急池", is_emergency=True)

    bad_csv = tmp_path / "bad_meta.csv"
    bad_csv.write_text(
        "rel_path,title,allowed_dayparts\n"
        "track_a.wav,Track A,evning;midnite\n",
        encoding="utf-8",
    )
    prev = import_pool_metadata(cfg.db_path, "safe", bad_csv, preview_only=True)
    assert prev.applied is False
    assert len(prev.row_errors) == 1

    conn = connect_db(cfg.db_path)
    try:
        row = conn.execute("SELECT name, is_emergency FROM pools WHERE id = 'safe'").fetchone()
        assert row["name"] == "应急曲库"
        assert row["is_emergency"] == 1
    finally:
        conn.close()

    # Curated pool containing ONLY track_a
    ensure_pool(cfg.db_path, "curated", "手工精选")
    with db_session(cfg.db_path) as conn:
        tr_a = conn.execute("SELECT id FROM tracks WHERE rel_path = 'track_a.wav'").fetchone()["id"]
        conn.execute(
            """
            INSERT INTO pool_members (
                pool_id, track_id, weight, banned, favorite, allowed_dayparts_json,
                holiday_tags_json, is_vocal, energy, intro_safe_ms, updated_at
            ) VALUES ('curated', ?, 1.0, 0, 1, '[]', '[]', 0, 3, 2000, ?)
            """,
            (tr_a, datetime.now().isoformat()),
        )

    # Run worker twice on curated pool (auto_expand_pool=False by default)
    tz = ZoneInfo("Asia/Shanghai")
    worker_tick(cfg, now_local=datetime(2026, 12, 29, 8, 10, tzinfo=tz), pool_id="curated", auto_expand_pool=False)
    worker_tick(cfg, now_local=datetime(2026, 12, 29, 8, 15, tzinfo=tz), pool_id="curated", auto_expand_pool=False)

    conn = connect_db(cfg.db_path)
    try:
        members = conn.execute(
            "SELECT t.rel_path FROM pool_members pm JOIN tracks t ON t.id = pm.track_id WHERE pm.pool_id = 'curated'"
        ).fetchall()
        assert [m["rel_path"] for m in members] == ["track_a.wav"]
    finally:
        conn.close()

    assert resolve_holiday_tag_for_date(cfg.db_path, "2027-01-01") == "new_year"


def test_iter07_overlap_mixer_48k_dual_signal_and_cross_day_cues_isolation(tmp_path: Path):
    """
    - overlap_mixer builds a 48kHz stereo audition tape with true dual-signal overlap detection,
      vocal protection, consecutive music, B jingle, canceled-talk replan, and intentional silence.
    - /api/v1/cues?day=...&rev=r001 isolates two consecutive days both using rev=r001.
    """
    cfg = _make_cfg(tmp_path)
    aud = build_audition_tape(cfg, label="test-90s", target_duration_sec=90)
    assert aud.mix_m4a.is_file()
    assert (aud.output_dir / "voice_stem.wav").is_file()
    assert (aud.output_dir / "music_stem.wav").is_file()
    assert aud.sample_rate == 48000
    assert aud.channels == 2
    assert len(aud.overlap_checks) >= 1
    assert all(c["bothSignalsDetected"] is True for c in aud.overlap_checks)
    assert aud.true_peak_dbtp is not None and aud.true_peak_dbtp <= -1.2

    # Two consecutive days both using r001 must not collide on /api/v1/cues
    build_demo_90s_broadcast(cfg, service_date="2026-12-29", revision="r001")
    build_demo_90s_broadcast(cfg, service_date="2026-12-30", revision="r001")
    # Differentiate Day 2 cues.json to prove day= selects the right file
    d2_cues_path = cfg.broadcast_dir / "2026-12-30" / "r001" / "cues.json"
    d2_cues = json.loads(d2_cues_path.read_text(encoding="utf-8"))
    d2_cues["cues"][0]["text"] = "次日专属台词校验"
    d2_cues_path.write_text(json.dumps(d2_cues, ensure_ascii=False), encoding="utf-8")

    tz = ZoneInfo("Asia/Shanghai")
    now_d2 = int(datetime(2026, 12, 30, 0, 1, 0, tzinfo=tz).timestamp() * 1000)
    app = create_app(cfg, clock_fn=lambda: now_d2)
    client = TestClient(app)

    c1 = client.get("/api/v1/cues?day=2026-12-29&rev=r001&fromMs=0&toMs=20000").json()
    c2 = client.get("/api/v1/cues?day=2026-12-30&rev=r001&fromMs=0&toMs=20000").json()
    assert c1["cues"][0]["text"] != "次日专属台词校验"
    assert c2["cues"][0]["text"] == "次日专属台词校验"
