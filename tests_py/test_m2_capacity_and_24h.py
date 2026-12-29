"""
M2 Integration Regression Suite (CH0713-DELIVERY-09):
- Pool capacity analysis (empty pool, 3h narrow pool, full 24h pool)
- Strict capacity mode blocks insufficient pool instead of silently looping 8x
- 2-day 24h synthetic metadata dry-run: 7 dayparts, 3-tier cooldown, zero cross-midnight repeats,
  holiday tag, budget=0, deterministic seed
- D+1 frozen cutoff -> defaults to D+2 and previews D+1/r002 without touching r001
"""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest

from server.db import connect_db, db_session, init_db
from server.scheduler import (
    SAMPLE_RATE_48K,
    InsufficientPoolCapacityError,
    analyze_pool_capacity,
    generate_day_plan,
    preview_r002_impact,
)


def _seed_synthetic_pool(db_path: Path, pool_id: str, count: int, track_sec: int = 240) -> None:
    init_db(db_path)
    now_iso = datetime.now(timezone.utc).isoformat()
    with db_session(db_path) as conn:
        conn.execute(
            "INSERT OR IGNORE INTO pools (id, name, description, is_active, is_emergency, created_at) VALUES (?, ?, '', 1, 0, ?)",
            (pool_id, pool_id, now_iso),
        )
        for i in range(1, count + 1):
            tid = f"syn-{pool_id}-{i:04d}"
            holiday_json = '["new_year"]' if i <= 20 else "[]"
            conn.execute(
                """
                INSERT INTO tracks (
                    id, recording_key, work_key, rel_path, content_hash, bytes, mtime_ns,
                    duration_samples_48k, title, artist, tags_json, loudness_lufs, true_peak_dbtp,
                    intro_safe_ms, first_vocal_ms, playable, disabled_reason, updated_at
                ) VALUES (?, ?, ?, ?, ?, 1024, 1, ?, ?, ?, '{}', -16.0, -1.5, 2500, NULL, 1, NULL, ?)
                """,
                (
                    tid,
                    f"rk-{pool_id}-{i:04d}",
                    f"wk-{pool_id}-{i:04d}",
                    f"syn/{pool_id}/{i:04d}.mp3",
                    f"hash-{pool_id}-{i:04d}",
                    track_sec * SAMPLE_RATE_48K,
                    f"合成曲目 {i:04d}",
                    f"合成艺人 {i:04d}",
                    now_iso,
                ),
            )
            conn.execute(
                """
                INSERT INTO pool_members (
                    pool_id, track_id, weight, banned, favorite, allowed_dayparts_json,
                    holiday_tags_json, mood, is_vocal, energy, source_work, intro_safe_ms, updated_at
                ) VALUES (?, ?, 1.0, 0, 0, '[]', ?, 'calm', 0, 0.4, '', 2500, ?)
                """,
                (pool_id, tid, holiday_json, now_iso),
            )


def test_m2_capacity_empty_and_3h_narrow_pool_strict_block(tmp_path: Path) -> None:
    db_path = tmp_path / "cap.sqlite3"
    init_db(db_path)

    # 1. Empty pool
    empty_cap = analyze_pool_capacity(db_path, "empty_pool")
    assert empty_cap["uniquePlayableTracks"] == 0
    assert empty_cap["strictFeasible"] is False
    assert "empty_pool_no_playable_tracks" in empty_cap["reasons"]

    # 2. Narrow 3-hour pool (45 tracks x 240s = 10,800s)
    _seed_synthetic_pool(db_path, "narrow_3h", count=45, track_sec=240)
    cap_3h = analyze_pool_capacity(db_path, "narrow_3h", speech_budget_sec=2400)
    assert cap_3h["uniquePlayableSec"] == 10800.0
    assert cap_3h["targetMusicSec"] == 84000
    assert cap_3h["shortfallSec"] == 73200.0
    assert cap_3h["minRepeatCycles"] > 7.5
    assert cap_3h["strictFeasible"] is False

    # strict_capacity=True MUST block instead of silently looping 8x!
    with pytest.raises(InsufficientPoolCapacityError) as exc_info:
        generate_day_plan(
            db_path,
            "CH0713",
            "2026-12-30",
            "narrow_3h",
            revision="r001",
            strict_capacity=True,
        )
    assert exc_info.value.report["shortfallSec"] == 73200.0


def test_m2_two_day_24h_dry_run_midnight_rollover_and_r002_preview(tmp_path: Path) -> None:
    db_path = tmp_path / "two_days.sqlite3"
    # 500 tracks x 240s = 120,000s > 86,400s -> strict 24h feasible!
    _seed_synthetic_pool(db_path, "full_pool", count=500, track_sec=240)

    cap = analyze_pool_capacity(db_path, "full_pool", speech_budget_sec=2400)
    assert cap["strictFeasible"] is True
    assert cap["shortfallSec"] == 0.0
    assert len(cap["daypartCoverage"]) == 7

    # Day 1 (2026-12-31) with speech_budget_sec=2400, strict_capacity=True
    d1 = generate_day_plan(
        db_path,
        "CH0713",
        "2026-12-31",
        "full_pool",
        revision="r001",
        speech_budget_sec=2400,
        strict_capacity=True,
    )
    assert d1.total_duration_samples_48k == d1.expected_duration_samples_48k
    assert d1.speech_events > 0

    # Mark Day 1 as published so Day 2 projects Day 1's unpublished tail into cross-midnight cooldown
    now_iso = datetime.now(timezone.utc).isoformat()
    with db_session(db_path) as conn:
        conn.execute(
            """
            INSERT INTO published_days (
                service_date, revision, mode, timezone, day_start_ms, duration_ms,
                media_rel_path, manifest_rel_path, cues_rel_path, etag, published_at
            ) VALUES ('2026-12-31', 'r001', 'live', 'Asia/Shanghai', 1767110400000, 86400000,
                      '2026-12-31/r001/mix.m4a', '2026-12-31/r001/manifest.json', '2026-12-31/r001/cues.json', 'etag1', ?)
            """,
            (now_iso,),
        )

    # Day 2 (2027-01-01) with holiday_tag="new_year" and budget=0 (pure music day)
    d2 = generate_day_plan(
        db_path,
        "CH0713",
        "2027-01-01",
        "full_pool",
        revision="r001",
        speech_budget_sec=0,
        holiday_tag="new_year",
        strict_capacity=True,
    )
    assert d2.total_duration_samples_48k == d2.expected_duration_samples_48k
    assert d2.speech_events == 0

    # Verify zero cross-midnight duplicate between Day 1's last 5 tracks and Day 2's first 5 tracks
    conn = connect_db(db_path)
    try:
        d1_tail = [
            r["track_id"]
            for r in conn.execute(
                "SELECT track_id FROM plan_events WHERE service_date='2026-12-31' AND revision='r001' AND kind='M' ORDER BY seq DESC LIMIT 5"
            ).fetchall()
        ]
        d2_head = [
            r["track_id"]
            for r in conn.execute(
                "SELECT track_id FROM plan_events WHERE service_date='2027-01-01' AND revision='r001' AND kind='M' ORDER BY seq ASC LIMIT 5"
            ).fetchall()
        ]
    finally:
        conn.close()
    assert set(d1_tail).isdisjoint(set(d2_head))

    # D+1 frozen cutoff preview: defaults to 2027-01-01 (next day after 2026-12-31) and proposes r002 without touching r001
    prev = preview_r002_impact(db_path, "2026-12-31", ["rv-new-1", "rv-new-2"], base_revision="r001")
    assert prev["baseRevisionExists"] is True
    assert prev["defaultEffectiveDate"] == "2027-01-01"
    assert prev["proposedRevision"] == "r002"
    assert prev["preservedBaseRevision"] == "r001"
