from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from server.config import RadioConfig
from server.db import connect_db, init_db
from server.deepseek_editor import generate_scripts_for_day_plan
from server.scheduler import (
    InsufficientPoolCapacityError,
    SAMPLE_RATE_48K,
    analyze_pool_capacity,
    generate_day_plan,
)
from server.tts_exchange import export_tts_packages
from server.worker import worker_tick


def _seed_pool(db_path: Path, pool_id: str, specs: list[tuple[int, list[str]]]) -> None:
    init_db(db_path)
    now = "2026-12-29T00:00:00Z"
    conn = connect_db(db_path)
    try:
        conn.execute(
            "INSERT OR IGNORE INTO pools (id, name, description, is_active, is_emergency, created_at) VALUES (?, ?, '', 1, 0, ?)",
            (pool_id, pool_id, now),
        )
        idx = 0
        for count, dps in specs:
            dp_json = json.dumps(dps)
            for _ in range(count):
                tid = f"rv-w1b-{idx:04d}"
                conn.execute(
                    """
                    INSERT INTO tracks (
                        id, recording_key, work_key, rel_path, content_hash, bytes, mtime_ns,
                        duration_samples_48k, title, artist, tags_json, loudness_lufs, true_peak_dbtp,
                        intro_safe_ms, first_vocal_ms, playable, disabled_reason, updated_at
                    ) VALUES (?, ?, ?, ?, ?, 1000, 1, ?, ?, ?, '{}', -16.0, -1.5, 0, NULL, 1, NULL, ?)
                    """,
                    (tid, f"rk-{idx:04d}", f"wk-{idx:04d}", f"t_{idx:04d}.mp3", f"sha-{idx:04d}", 240 * SAMPLE_RATE_48K, f"T{idx}", f"A{idx}", now),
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
                idx += 1
        conn.commit()
    finally:
        conn.close()


def test_w1_3_subset_hall_bottleneck_and_bounded_repeat_guard(tmp_path: Path) -> None:
    # Exact reproduction of Review 04 R3: 106 tracks shared by dawn + late_night (25,440s < ~34,143s)
    db1 = tmp_path / "hall.sqlite3"
    _seed_pool(
        db1,
        "main",
        [
            (106, ["dawn", "late_night"]),
            (394, ["morning", "noon", "afternoon", "evening", "night"]),
        ],
    )
    cap = analyze_pool_capacity(db1, "main", speech_budget_sec=0)
    assert cap["strictFeasible"] is False
    assert set(cap["bottleneckSubset"]) == {"dawn", "late_night"}
    assert cap["recommendedAdditionalSec"] > 8000.0
    assert cap["recommendedAdditionalTracks"] >= 34

    # Bounded repeat guard: 1 track (240s) with allow_recording_repeat=True MUST NOT loop 359 times!
    db2 = tmp_path / "single.sqlite3"
    _seed_pool(db2, "tiny", [(1, [])])
    with pytest.raises(InsufficientPoolCapacityError) as exc:
        generate_day_plan(
            db2,
            "CH0713",
            "2026-12-30",
            "tiny",
            revision="r001",
            speech_budget_sec=0,
            strict_capacity=True,
            allow_recording_repeat=True,
        )
    assert "bounded_repeat_exceeded" in " ".join(exc.value.report["reasons"])


def _seed_three_slot_plan(db_path: Path, day: str = "2026-12-30", rev: str = "r001") -> None:
    init_db(db_path)
    now = "2026-12-29T00:00:00Z"
    conn = connect_db(db_path)
    try:
        conn.execute(
            """
            INSERT INTO day_plans (service_date, revision, timezone, seed, input_hash, status, pool_id, speech_budget_sec, total_duration_samples_48k, created_at, updated_at)
            VALUES (?, ?, 'Asia/Shanghai', 's', 'h', 'draft', 'default', 90, 2880000, ?, ?)
            """,
            (day, rev, now, now),
        )
        for i, (eid, dp, lmin) in enumerate([("L01", "evening", 1050), ("L02", "evening", 1060), ("L03", "evening", 1070)], start=1):
            conn.execute(
                """
                INSERT INTO plan_events (event_id, service_date, revision, seq, kind, daypart, title, start_sample, end_sample, budget_json)
                VALUES (?, ?, ?, ?, 'L', ?, ?, ?, ?, ?)
                """,
                (eid, day, rev, i, dp, f"Slot {i}", (i - 1) * 960000, i * 960000, json.dumps({"maxHan": 100, "maxLines": 3, "localMinute": lmin})),
            )
        conn.commit()
    finally:
        conn.close()


def test_w1_4_request_budget_blocks_overrun_worker_fails_job_and_export_blocked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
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
    _seed_three_slot_plan(cfg.db_path)

    calls = {"n": 0}

    def partial_bad_provider(_sys: str, payload: dict, _err: dict | None) -> tuple[str, str]:
        calls["n"] += 1
        # Only L01 valid; L02 & L03 missing -> 2/3 failed (> 0.5 threshold)
        return (
            json.dumps(
                {
                    "slots": [
                        {
                            "slotId": "L01",
                            "decision": "speak",
                            "transition": "preannounce",
                            "teaser": "valid",
                            "lines": [{"displayText": "有效的一句。", "ttsText": "有效的一句。", "factIds": [], "pauseAfterMs": 200}],
                            "requestedOverlapMs": 0,
                        }
                    ]
                },
                ensure_ascii=False,
            ),
            "stop",
        )

    # Hard request budget max_requests=1 MUST prevent retry call (calls["n"] == 1!)
    rep = generate_scripts_for_day_plan(
        cfg.db_path,
        "2026-12-30",
        "r001",
        provider_fn=partial_bad_provider,
        batch_size=3,
        max_requests=1,
    )
    assert calls["n"] == 1
    assert rep.api_requests_count == 1
    assert rep.plan_status == "script_failed"
    assert rep.blocked_by_failure_gate is True

    # Manual export_tts_packages MUST reject script_failed even though L01 left a pending line!
    with pytest.raises(ValueError, match="script_failed"):
        export_tts_packages(cfg.db_path, cfg.exchange_dir, "2026-12-30", "r001", voice_version="v1", purpose="production")

    # Worker tick MUST fail the script job instead of marking completed/scripted
    conn = connect_db(cfg.db_path)
    try:
        conn.execute("UPDATE day_plans SET status = 'draft' WHERE service_date = '2026-12-30'")
        conn.commit()
    finally:
        conn.close()

    import server.worker as wmod

    monkeypatch.setattr(
        wmod,
        "generate_scripts_for_day_plan",
        lambda db, d, r: generate_scripts_for_day_plan(db, d, r, provider_fn=partial_bad_provider, batch_size=3, max_requests=1),
    )
    tz = ZoneInfo("Asia/Shanghai")
    out = worker_tick(cfg, now_local=datetime(2026, 12, 29, 9, 5, tzinfo=tz), target_date="2026-12-30", revision="r001")
    assert any(a.startswith("script_failed:") for a in out["actions"])
    assert not any(a.startswith("scripted:") for a in out["actions"])

    conn = connect_db(cfg.db_path)
    try:
        job = conn.execute("SELECT status FROM jobs WHERE service_date = '2026-12-30' AND step = 'script'").fetchone()
        assert job["status"] == "failed"
    finally:
        conn.close()


def test_w1_4_successful_batch_persisted_and_reused_after_second_batch_crash(tmp_path: Path) -> None:
    db = tmp_path / "batch_cache.sqlite3"
    _seed_three_slot_plan(db)
    # Put L01 in batch 1 (batch_size=1), L02 in batch 2, L03 in batch 3
    seen_slots: list[str] = []
    fail_l02 = {"yes": True}

    def flaky_provider(_sys: str, payload: dict, _err: dict | None) -> tuple[str, str]:
        sid = payload["slots"][0]["slotId"]
        seen_slots.append(sid)
        if sid == "L02" and fail_l02["yes"]:
            raise RuntimeError("transient network error on batch 2")
        return (
            json.dumps(
                {
                    "slots": [
                        {
                            "slotId": sid,
                            "decision": "speak",
                            "transition": "preannounce",
                            "teaser": f"teaser {sid}",
                            "lines": [{"displayText": f"正常台词 {sid}。", "ttsText": f"正常台词 {sid}。", "factIds": [], "pauseAfterMs": 200}],
                            "requestedOverlapMs": 0,
                        }
                    ]
                },
                ensure_ascii=False,
            ),
            "stop",
        )

    # First run: L01 succeeds & persists to editorialBatchCache, then L02 throws!
    with pytest.raises(RuntimeError, match="transient network error"):
        generate_scripts_for_day_plan(db, "2026-12-30", "r001", provider_fn=flaky_provider, batch_size=1)
    assert seen_slots == ["L01", "L02"]

    # Second run after recovery: L01 MUST be reused from cache (NOT requested again!)
    fail_l02["yes"] = False
    rep = generate_scripts_for_day_plan(db, "2026-12-30", "r001", provider_fn=flaky_provider, batch_size=1)
    assert rep.plan_status == "scripted"
    assert rep.reused_cached_batches == 1
    assert seen_slots.count("L01") == 1  # Never re-paid!
    assert rep.total_lines == 3
