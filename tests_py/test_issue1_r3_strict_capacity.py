from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from server.config import RadioConfig
from server.db import connect_db, init_db
from server.scheduler import (
    InsufficientPoolCapacityError,
    SAMPLE_RATE_48K,
    analyze_pool_capacity,
    generate_day_plan,
)
from server.worker import worker_tick


def _seed_pool(db_path: Path, pool_id: str, total_tracks: int, late_night_only_count: int) -> None:
    init_db(db_path)
    now = "2026-12-29T00:00:00Z"
    other_dayparts = json.dumps(["dawn", "morning", "noon", "afternoon", "evening", "night"])
    late_only = json.dumps(["late_night"])
    conn = connect_db(db_path)
    try:
        conn.execute(
            "INSERT OR IGNORE INTO pools (id, name, description, is_active, is_emergency, created_at) VALUES (?, ?, '', 1, 0, ?)",
            (pool_id, pool_id, now),
        )
        for i in range(total_tracks):
            tid = f"rv-syn-{i:04d}"
            dp_json = late_only if i < late_night_only_count else other_dayparts
            conn.execute(
                """
                INSERT INTO tracks (
                    id, recording_key, work_key, rel_path, content_hash, bytes, mtime_ns,
                    duration_samples_48k, title, artist, tags_json, loudness_lufs, true_peak_dbtp,
                    intro_safe_ms, first_vocal_ms, playable, disabled_reason, updated_at
                ) VALUES (?, ?, ?, ?, ?, 1000, 1, ?, ?, ?, '{}', -16.0, -1.5, 0, NULL, 1, NULL, ?)
                """,
                (
                    tid,
                    f"rk-{i:04d}",
                    f"wk-{i:04d}",
                    f"syn_{i:04d}.mp3",
                    f"sha-{i:04d}",
                    240 * SAMPLE_RATE_48K,
                    f"Track {i}",
                    f"Artist {i}",
                    now,
                ),
            )
            conn.execute(
                """
                INSERT INTO pool_members (
                    pool_id, track_id, weight, banned, favorite, allowed_dayparts_json,
                    holiday_tags_json, mood, is_vocal, energy, source_work, intro_safe_ms, updated_at
                ) VALUES (?, ?, 1.0, 0, 0, ?, '[]', 'calm', 0, 0.4, '', 0, ?)
                """,
                (pool_id, tid, dp_json, now),
            )
        conn.commit()
    finally:
        conn.close()


def test_r3_strict_capacity_blocks_starved_late_night_daypart_and_reports_shortfall(tmp_path: Path) -> None:
    db_path = tmp_path / "radio.sqlite3"
    # Exact reproduction of Issue #1 R3: 360 x 240s = 86,400s total,
    # but only 15 tracks (3,600s) allowed in late_night (which requires ~25,200s!).
    _seed_pool(db_path, "main", total_tracks=360, late_night_only_count=15)

    cap = analyze_pool_capacity(db_path, "main", speech_budget_sec=0)
    assert cap["strictFeasible"] is False
    assert "late_night" in cap["restrictedDayparts"]
    assert cap["daypartShortfalls"]["late_night"] > 20000.0
    assert cap["daypartCoverage"]["late_night"]["requiredSec"] > 24000.0

    with pytest.raises(InsufficientPoolCapacityError) as exc_info:
        generate_day_plan(
            db_path,
            "CH0713",
            "2026-12-30",
            "main",
            revision="r001",
            speech_budget_sec=0,
            strict_capacity=True,
        )
    assert "late_night" in exc_info.value.report["restrictedDayparts"]

    # Confirm nothing was persisted when strict check fails
    conn = connect_db(db_path)
    try:
        assert conn.execute("SELECT COUNT(*) AS c FROM day_plans").fetchone()["c"] == 0
    finally:
        conn.close()

    # Explicit opt-in allow_unbounded_demo_repeat=True still allows demo/small-pool scheduling
    plan = generate_day_plan(
        db_path,
        "CH0713",
        "2026-12-30",
        "main",
        revision="r001",
        speech_budget_sec=0,
        strict_capacity=True,
        allow_recording_repeat=True,
        allow_unbounded_demo_repeat=True,
    )
    assert plan.music_events > 0


def test_r3_worker_defaults_to_strict_capacity_enabled(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("RADIO_WORKER_STRICT_CAPACITY", raising=False)
    music_dir = tmp_path / "music"
    music_dir.mkdir(parents=True, exist_ok=True)
    cfg = RadioConfig(
        channel_id="CH0713",
        timezone="Asia/Shanghai",
        music_dir=music_dir,
        state_dir=tmp_path / "state",
        work_dir=tmp_path / "work",
        broadcast_dir=tmp_path / "broadcast",
        exchange_dir=tmp_path / "exchange",
        static_dist_dir=tmp_path / "dist",
    )
    cfg.ensure_dirs()
    _seed_pool(cfg.db_path, "main", total_tracks=360, late_night_only_count=15)

    tz = ZoneInfo("Asia/Shanghai")
    res = worker_tick(cfg, now_local=datetime(2026, 12, 29, 8, 5, tzinfo=tz), pool_id="main")
    assert any(a.startswith("plan_failed:") for a in res["actions"])
    assert not any(a.startswith("planned:") for a in res["actions"])
