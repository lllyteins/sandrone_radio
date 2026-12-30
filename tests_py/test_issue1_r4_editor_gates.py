from __future__ import annotations

import json
from pathlib import Path

from server.db import connect_db, init_db
from server.deepseek_editor import (
    DeepSeekConfig,
    generate_scripts_for_day_plan,
    load_system_prompt_v3,
)
from server.tts_exchange import export_tts_packages


def _seed_mini_plan(db_path: Path, service_date: str = "2026-12-30", revision: str = "r001") -> None:
    init_db(db_path)
    now = "2026-12-29T00:00:00Z"
    conn = connect_db(db_path)
    try:
        conn.execute(
            """
            INSERT INTO day_plans (service_date, revision, timezone, seed, input_hash, status, pool_id, speech_budget_sec, total_duration_samples_48k, created_at, updated_at)
            VALUES (?, ?, 'Asia/Shanghai', 'seed', 'ih', 'draft', 'default', 60, 1440000, ?, ?)
            """,
            (service_date, revision, now, now),
        )
        conn.execute(
            """
            INSERT INTO plan_events (event_id, service_date, revision, seq, kind, daypart, title, start_sample, end_sample, budget_json)
            VALUES ('L01', ?, ?, 1, 'L', 'evening', '开场', 0, 720000, '{"maxHan": 100, "maxLines": 3, "plannedLocalTime": "18:00"}')
            """,
            (service_date, revision),
        )
        conn.execute(
            """
            INSERT INTO plan_events (event_id, service_date, revision, seq, kind, daypart, title, start_sample, end_sample, budget_json)
            VALUES ('L02', ?, ?, 2, 'L', 'evening', '过渡', 720000, 1440000, '{"maxHan": 100, "maxLines": 3, "plannedLocalTime": "18:10"}')
            """,
            (service_date, revision),
        )
        conn.commit()
    finally:
        conn.close()


def test_r4_system_v3_prompt_declares_slots_root_wrapper_and_example() -> None:
    prompt = load_system_prompt_v3()
    assert '{"slots": [...]}' in prompt
    assert '"slots": [' in prompt
    assert '"pauseAfterMs"' in prompt


def test_r4_validation_failure_degradation_blocks_validated_while_voluntary_music_only_passes(tmp_path: Path) -> None:
    # Case 1: Provider returns bare single object without root {"slots": [...]} -> validation fails -> script_failed!
    db1 = tmp_path / "fail.sqlite3"
    _seed_mini_plan(db1)

    def bad_root_provider(_sys: str, payload: dict, _err: dict | None) -> tuple[str, str]:
        sid = payload["slots"][0]["slotId"]
        # Wrong root structure (missing "slots" wrapper)
        return (
            json.dumps(
                {
                    "slotId": sid,
                    "decision": "speak",
                    "transition": "preannounce",
                    "teaser": "test",
                    "lines": [{"displayText": "测试一句。", "ttsText": "测试一句。", "factIds": [], "pauseAfterMs": 200}],
                    "requestedOverlapMs": 0,
                },
                ensure_ascii=False,
            ),
            "stop",
        )

    rep = generate_scripts_for_day_plan(
        db1,
        "2026-12-30",
        "r001",
        provider_fn=bad_root_provider,
        batch_size=1,
    )
    assert rep.degraded_to_music_only == 2
    assert rep.total_lines == 0

    conn = connect_db(db1)
    try:
        row = conn.execute("SELECT status, summary_json FROM day_plans WHERE service_date='2026-12-30'").fetchone()
        assert row["status"] == "script_failed"
        ed_rep = json.loads(row["summary_json"])["editorialReport"]
        assert ed_rep["blockedByFailureGate"] is True
        assert "L01" in ed_rep["failureReasons"]
        assert "L02" in ed_rep["failureReasons"]
    finally:
        conn.close()

    # Exporting on a validation-failed plan must be explicitly rejected and NEVER promote to 'validated'!
    import pytest as _pytest

    with _pytest.raises(ValueError, match="script_failed"):
        export_tts_packages(
            db1,
            tmp_path / "ex1",
            "2026-12-30",
            "r001",
            voice_version="v1",
            purpose="production",
        )
    conn = connect_db(db1)
    try:
        st = conn.execute("SELECT status FROM day_plans WHERE service_date='2026-12-30'").fetchone()["status"]
        assert st == "script_failed"
    finally:
        conn.close()

    # Case 2: Legitimate voluntary music_only (valid root {"slots": [...]}) -> scripted -> 0-pack export -> validated!
    db2 = tmp_path / "music_only.sqlite3"
    _seed_mini_plan(db2)

    def voluntary_music_only_provider(_sys: str, payload: dict, _err: dict | None) -> tuple[str, str]:
        slots_out = [
            {
                "slotId": s["slotId"],
                "decision": "music_only",
                "transition": "clean",
                "teaser": "安静听完这几首。",
                "lines": [],
                "requestedOverlapMs": 0,
            }
            for s in payload["slots"]
        ]
        return json.dumps({"slots": slots_out}, ensure_ascii=False), "stop"

    rep2 = generate_scripts_for_day_plan(
        db2,
        "2026-12-30",
        "r001",
        provider_fn=voluntary_music_only_provider,
        batch_size=2,
    )
    assert rep2.degraded_to_music_only == 0
    assert rep2.total_lines == 0

    conn = connect_db(db2)
    try:
        st2 = conn.execute("SELECT status FROM day_plans WHERE service_date='2026-12-30'").fetchone()["status"]
        assert st2 == "scripted"
    finally:
        conn.close()

    export_tts_packages(
        db2,
        tmp_path / "ex2",
        "2026-12-30",
        "r001",
        voice_version="v1",
        purpose="production",
    )
    conn = connect_db(db2)
    try:
        st2_after = conn.execute("SELECT status FROM day_plans WHERE service_date='2026-12-30'").fetchone()["status"]
        assert st2_after == "validated"
    finally:
        conn.close()
