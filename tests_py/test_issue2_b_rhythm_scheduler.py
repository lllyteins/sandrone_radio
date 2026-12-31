"""
Issue #2 B — Rhythm Scheduler & 21-Day Matrix Regression Suite.
Verifies:
- 21-day matrix (123s / 180s / 240s x 7 consecutive days) with controllable all-writable short-bridge provider:
  * >= 8 spoken slots in 21:00-24:00, >= 2 after 22:30
  * daytime (05:30-22:30) max quietGap <= 20 min
  * late-night (00:00-05:30 & 22:30-24:00) and cross-day max quietGap <= 40 min
  * total voice budget <= 2,400s
  * 4 separate stage columns (candidate / scripted / voiced / rendered) never substituted
- 20% voluntary music_only + bounded 1-round backfill
- 3 consecutive invalid/rejected slots
- Mixed short/long tracks and single track > 20 min (never cut, honestly reported as failed)
- budget=0, 1-track pool, cross-day cooldown, empty daypart pool
- Deterministic seed + rhythm config hashed into input_hash (immutable frozen revision)
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from server.db import db_session, init_db
from server.deepseek_editor import generate_scripts_for_day_plan
from server.scheduler import (
    DAY_SEGMENTS,
    SAMPLE_RATE_48K,
    RevisionImmutableError,
    RhythmConfig,
    UnschedulableDaypartError,
    analyze_schedule_rhythm,
    backfill_quiet_gaps_after_scripting,
    generate_day_plan,
)
from tests_py.test_m2_capacity_and_24h import _seed_synthetic_pool


def _all_writable_short_bridge_provider(
    _system_prompt: str,
    user_payload: dict[str, Any],
    _retry_feedback: dict[str, list[str]] | None = None,
) -> tuple[str, str]:
    """Controllable test provider that always writes a short compliant bridge (independent of copy quality)."""
    out = []
    for idx, spec in enumerate(user_payload["slots"]):
        t = f"炉边这会儿刚好换盘，接着听下一首。（{idx + 1}）"
        # Strip parens/digits that might look like stage directions
        line = "炉边这会儿刚好换盘，接着把下一段放出来。"
        out.append(
            {
                "slotId": spec["slotId"],
                "decision": "speak",
                "transition": "clean",
                "teaser": "换盘短串",
                "lines": [{"displayText": line, "ttsText": line, "factIds": [], "pauseAfterMs": 0}],
                "requestedOverlapMs": 0,
                "storyThread": None,
                "memoryDelta": [],
            }
        )
    return json.dumps({"slots": out}, ensure_ascii=False), "stop"


def test_b3_21_day_matrix_rhythm_and_cross_day(tmp_path: Path) -> None:
    days = ["2026-12-31"] + [f"2027-01-0{i}" for i in range(1, 7)]
    for sec in (123, 180, 240):
        db = tmp_path / f"plan_{sec}.sqlite3"
        _seed_synthetic_pool(db, "p", int(86400 / sec) + 40, sec)
        with db_session(db) as conn:
            conn.execute("UPDATE pool_members SET intro_safe_ms = 0, is_vocal = 0")

        prev_day: str | None = None
        for day in days:
            res = generate_day_plan(db, "CH0713", day, "p", strict_capacity=True)
            assert res.total_duration_samples_48k == res.expected_duration_samples_48k
            assert res.estimated_speech_sec <= 2400

            rep_before = analyze_schedule_rhythm(
                db, day, "r001", prev_service_date=prev_day, prev_revision="r001"
            )
            cand = rep_before["stages"]["candidate"]
            assert cand["checks"]["passed"] is True, f"sec={sec} day={day} cand failed: {cand['checks']}"
            assert cand["windowCounts"]["21:00-24:00"] >= 8
            assert cand["windowCounts"]["22:30-24:00"] >= 2
            assert cand["daytimeMaxQuietGapSec"] <= 20 * 60
            assert cand["lateNightMaxQuietGapSec"] <= 40 * 60
            assert cand["totalVoiceSec"] <= 2400
            if prev_day is not None:
                assert cand["crossDayQuietGapSec"] is not None
                assert cand["crossDayQuietGapSec"] <= 40 * 60

            # Four columns strictly separated: scripted & voiced are 0 before scripting, rendered is None
            assert rep_before["stages"]["scripted"]["spokenCount"] == 0
            assert rep_before["stages"]["voiced"]["spokenCount"] == 0
            assert rep_before["stages"]["rendered"] is None
            assert set(cand["bySegment"].keys()) == {s["id"] for s in DAY_SEGMENTS}
            assert len(cand["worst5QuietGaps"]) == 5
            assert sum(cand["fixed30mDistribution"].values()) == 48

            # On day 1 and day 2 of each track length, also verify full scripting stage + cross-day scripted gap!
            if day in ("2026-12-31", "2027-01-01"):
                srep = generate_scripts_for_day_plan(
                    db, day, "r001", provider_fn=_all_writable_short_bridge_provider
                )
                assert srep.spoken_slots == cand["spokenCount"]
                assert srep.degraded_to_music_only == 0
                rep_after = analyze_schedule_rhythm(
                    db,
                    day,
                    "r001",
                    prev_service_date=prev_day if day == "2027-01-01" else None,
                    prev_revision="r001",
                )
                scr = rep_after["stages"]["scripted"]
                assert scr["checks"]["passed"] is True, f"sec={sec} day={day} scripted failed: {scr['checks']}"
                assert scr["windowCounts"]["21:00-24:00"] >= 8
                assert scr["windowCounts"]["22:30-24:00"] >= 2
                assert scr["daytimeMaxQuietGapSec"] <= 20 * 60
                assert scr["lateNightMaxQuietGapSec"] <= 40 * 60
                assert scr["totalVoiceSec"] <= 2400
                assert rep_after["stages"]["voiced"]["spokenCount"] == 0  # still unvoiced
            prev_day = day


def test_b3_20pct_voluntary_music_only_and_bounded_backfill(tmp_path: Path) -> None:
    db = tmp_path / "backfill.sqlite3"
    _seed_synthetic_pool(db, "p", 420, 240)
    generate_day_plan(db, "CH0713", "2026-12-31", "p", strict_capacity=True)

    # Provider turns every 5th slot (20%) into voluntary music_only, plus a cluster in afternoon to create >20m gap
    call_counter = {"n": 0}

    def provider_20pct(_sys: str, payload: dict[str, Any], _fb: Any) -> tuple[str, str]:
        slots_out = []
        for spec in payload["slots"]:
            idx = call_counter["n"]
            call_counter["n"] += 1
            local_min = int(spec.get("localMinute") or 0)
            force_cluster = 900 <= local_min <= 935  # 15:00-15:35 cluster
            if force_cluster or (idx % 5 == 0):
                slots_out.append(
                    {
                        "slotId": spec["slotId"],
                        "decision": "music_only",
                        "transition": "clean",
                        "teaser": "",
                        "lines": [],
                        "requestedOverlapMs": 0,
                    }
                )
            else:
                line = "手头的活停一拍，先听完这一段。"
                slots_out.append(
                    {
                        "slotId": spec["slotId"],
                        "decision": "speak",
                        "transition": "clean",
                        "teaser": "短串",
                        "lines": [{"displayText": line, "ttsText": line, "factIds": [], "pauseAfterMs": 0}],
                        "requestedOverlapMs": 0,
                    }
                )
        return json.dumps({"slots": slots_out}, ensure_ascii=False), "stop"

    generate_scripts_for_day_plan(db, "2026-12-31", "r001", provider_fn=provider_20pct)
    rep_before = analyze_schedule_rhythm(db, "2026-12-31", "r001")
    assert rep_before["stages"]["scripted"]["daytimeMaxQuietGapSec"] > 20 * 60

    # Round 1 bounded backfill promotes nearby unselected opportunities in the >20m gap
    bf1 = backfill_quiet_gaps_after_scripting(db, "2026-12-31", "r001")
    assert bf1["accounting"]["voluntary_music_only"] > 0
    assert len(bf1["promotedEventIds"]) >= 1

    # Round 2 is strictly blocked (max 1 bounded round)
    bf2 = backfill_quiet_gaps_after_scripting(db, "2026-12-31", "r001")
    assert bf2["promotedEventIds"] == []
    assert bf2["skippedReason"] == "max_backfill_rounds_reached"

    # Frozen plan refuses in-place backfill
    with db_session(db) as conn:
        conn.execute("UPDATE day_plans SET status = 'frozen' WHERE service_date = '2026-12-31' AND revision = 'r001'")
    with pytest.raises(RevisionImmutableError):
        backfill_quiet_gaps_after_scripting(db, "2026-12-31", "r001")


def test_b3_three_consecutive_rejects_and_honest_failure(tmp_path: Path) -> None:
    db = tmp_path / "rejects.sqlite3"
    _seed_synthetic_pool(db, "p", 420, 240)
    generate_day_plan(db, "CH0713", "2026-12-31", "p", strict_capacity=True)

    # Reject 3 consecutive daytime slots in 10:00-10:40
    rejected_ids: set[str] = set()
    with db_session(db) as conn:
        rows = conn.execute(
            "SELECT event_id FROM plan_events WHERE service_date='2026-12-31' AND kind IN ('L','P') AND start_sample >= ? ORDER BY seq ASC LIMIT 3",
            (10 * 3600 * SAMPLE_RATE_48K,),
        ).fetchall()
        rejected_ids = {r["event_id"] for r in rows}
    assert len(rejected_ids) == 3

    def reject_provider(_sys: str, payload: dict[str, Any], _fb: Any) -> tuple[str, str]:
        slots_out = []
        for spec in payload["slots"]:
            if spec["slotId"] in rejected_ids:
                # Return invalid schema (banned cliché) so validator rejects it
                slots_out.append(
                    {
                        "slotId": spec["slotId"],
                        "decision": "speak",
                        "transition": "clean",
                        "teaser": "bad",
                        "lines": [{"displayText": "各位听众大家好！", "ttsText": "各位听众大家好！", "factIds": []}],
                    }
                )
            else:
                line = "这段琴声收尾利落，接着换下一盘。"
                slots_out.append(
                    {
                        "slotId": spec["slotId"],
                        "decision": "speak",
                        "transition": "clean",
                        "teaser": "短串",
                        "lines": [{"displayText": line, "ttsText": line, "factIds": [], "pauseAfterMs": 0}],
                        "requestedOverlapMs": 0,
                    }
                )
        return json.dumps({"slots": slots_out}, ensure_ascii=False), "stop"

    srep = generate_scripts_for_day_plan(db, "2026-12-31", "r001", provider_fn=reject_provider)
    assert srep.plan_status == "script_failed"
    assert srep.degraded_to_music_only == 3

    rep = analyze_schedule_rhythm(db, "2026-12-31", "r001")
    scr = rep["stages"]["scripted"]
    # Gap created by 3 consecutive rejected slots (~25-30m) MUST NOT be reported as passed!
    assert scr["daytimeMaxQuietGapSec"] > 20 * 60
    assert scr["checks"]["daytimeQuietGapOk"] is False
    assert scr["checks"]["passed"] is False
    assert any("script_invalid" in w["reason"] for w in scr["worst5QuietGaps"])


def test_b3_edge_cases_mixed_long_track_zero_budget_single_track_empty_daypart_and_determinism(tmp_path: Path) -> None:
    # 1. Single track > 20 min (25 min = 1500s) mixed with short tracks: NEVER cut, honestly reports failure
    db_long = tmp_path / "long.sqlite3"
    _seed_synthetic_pool(db_long, "mix", 200, 120)
    now_iso = datetime.now(timezone.utc).isoformat()
    with db_session(db_long) as conn:
        # Make several tracks 1500s (25 min) with high weight so at least one lands in daytime
        for i in range(1, 25):
            tid = f"syn-mix-{i:04d}"
            conn.execute("UPDATE tracks SET duration_samples_48k = ? WHERE id = ?", (1500 * SAMPLE_RATE_48K, tid))
            conn.execute("UPDATE pool_members SET weight = 8.0 WHERE track_id = ?", (tid,))
    res_long = generate_day_plan(db_long, "CH0713", "2026-12-31", "mix", strict_capacity=False)
    assert res_long.total_duration_samples_48k == res_long.expected_duration_samples_48k
    # Verify NO 1500s track was ever truncated
    with db_session(db_long) as conn:
        long_rows = conn.execute(
            """
            SELECT pe.start_sample, pe.end_sample, t.duration_samples_48k
            FROM plan_events pe JOIN tracks t ON t.id = pe.track_id
            WHERE pe.service_date = '2026-12-31' AND t.duration_samples_48k = ?
            """,
            (1500 * SAMPLE_RATE_48K,),
        ).fetchall()
    assert len(long_rows) >= 1
    for r in long_rows:
        assert (r["end_sample"] - r["start_sample"]) == r["duration_samples_48k"]
    rep_long = analyze_schedule_rhythm(db_long, "2026-12-31", "r001")
    cand_long = rep_long["stages"]["candidate"]
    if cand_long["daytimeMaxQuietGapSec"] > 20 * 60:
        assert cand_long["checks"]["passed"] is False
        assert any("single_track_exceeds_max_quiet_gap" in w["reason"] for w in cand_long["worst5QuietGaps"])

    # 2. Budget = 0: zero speech, full 24h music, honest checks.passed=False
    db_zero = tmp_path / "zero.sqlite3"
    _seed_synthetic_pool(db_zero, "p", 400, 240)
    res_z = generate_day_plan(db_zero, "CH0713", "2026-12-31", "p", speech_budget_sec=0, strict_capacity=True)
    assert res_z.speech_events == 0
    assert res_z.estimated_speech_sec == 0
    rep_z = analyze_schedule_rhythm(db_zero, "2026-12-31", "r001")
    assert rep_z["stages"]["candidate"]["checks"]["passed"] is False
    assert "speech_budget_zero" in rep_z["stages"]["candidate"]["checks"]["failureReasons"]

    # 3. Only 1 track available (strict_capacity=False)
    db_one = tmp_path / "one.sqlite3"
    _seed_synthetic_pool(db_one, "one", 1, 240)
    res_one = generate_day_plan(db_one, "CH0713", "2026-12-31", "one", strict_capacity=False)
    assert res_one.total_duration_samples_48k == res_one.expected_duration_samples_48k
    assert res_one.speech_events > 20

    # 4. Empty daypart pool raises UnschedulableDaypartError
    db_emp = tmp_path / "empty_dp.sqlite3"
    _seed_synthetic_pool(db_emp, "dp_only", 30, 240)
    with db_session(db_emp) as conn:
        conn.execute("UPDATE pool_members SET allowed_dayparts_json = '[\"morning\"]'")
    with pytest.raises(UnschedulableDaypartError):
        generate_day_plan(db_emp, "CH0713", "2026-12-31", "dp_only", strict_capacity=False)

    # 5. Deterministic seed + rhythm config changes input_hash & protects frozen revision
    db_det = tmp_path / "det.sqlite3"
    _seed_synthetic_pool(db_det, "p", 400, 240)
    r1 = generate_day_plan(db_det, "CH0713", "2026-12-31", "p", revision="r001", strict_capacity=True)
    # Re-running with identical config returns idempotently
    r1_again = generate_day_plan(db_det, "CH0713", "2026-12-31", "p", revision="r001", strict_capacity=True)
    assert r1_again.seed == r1.seed
    assert r1_again.speech_events == r1.speech_events
    # Changing RhythmConfig changes input_hash -> cannot overwrite immutable r001!
    alt_cfg = RhythmConfig(short_bridge_sec=8, standard_sec=20)
    with pytest.raises(RevisionImmutableError):
        generate_day_plan(db_det, "CH0713", "2026-12-31", "p", revision="r001", strict_capacity=True, rhythm_config=alt_cfg)
    # Creating r002 with alt_cfg succeeds and leaves r001 untouched
    r2 = generate_day_plan(db_det, "CH0713", "2026-12-31", "p", revision="r002", strict_capacity=True, rhythm_config=alt_cfg)
    assert r2.seed != r1.seed
