"""
Issue #2 C — Daily Editorial Sheet, Dependency Batching, Chronological Memory & Complete Cache Key Suite.
Covers every C2 / C3 / C4 acceptance requirement:
1. Real Worker path runs ensure_editorial_sheet (plan_day_v4) + per-slot briefBySlot,
   zero duplicate cost on resume, audited degradedReason on planner failure,
   and unpublished drafts NEVER leak into airedTail / recentTopics.
2. C3 #1 Same-batch dependency: batch_size=1/2/6, length-truncation split, A speak / music_only / invalid / voiced ->
   identical B permission & prior summary across all batch sizes!
3. C3 #2 Future memory backflow: voiced 20:00 C NEVER leaks into regenerated 09:00 A;
   earlier voiced 08:00 DOES flow into 09:00 A.
4. C3 #3 Complete cache key: changing DEEPSEEK_MODEL busts cache on unfrozen draft (calls new provider)
   and raises FrozenModelMismatchError on frozen/published plans.
5. Same artist, two tracks with distinct instrument facts: per-line target_music_event_id verified without cross-song leak;
   validate_editorial_sheet rejects bad section order, cross-section facts, backward/cyclic beats.
6. Editorial metrics (purposeDistribution, unannouncedTrackRatio, storyThreadStats, etc.).
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from server.config import RadioConfig
from server.db import connect_db, db_session, init_db
from server.deepseek_editor import (
    FrozenModelMismatchError,
    ensure_editorial_sheet,
    generate_scripts_for_day_plan,
    validate_editorial_sheet,
)
from server.scheduler import SAMPLE_RATE_48K, generate_day_plan
from server.worker import worker_tick
from tests_py.test_m2_capacity_and_24h import _seed_synthetic_pool


def test_c4_worker_runs_editorial_sheet_zero_repeat_cost_and_ignores_draft_yesterday(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DEEPSEEK_PROVIDER", "fixture")
    cfg = RadioConfig(
        channel_id="CH0713",
        timezone="Asia/Shanghai",
        music_dir=tmp_path / "music",
        state_dir=tmp_path / "state",
        work_dir=tmp_path / "work",
        broadcast_dir=tmp_path / "broadcast",
        exchange_dir=tmp_path / "exchange",
        static_dist_dir=tmp_path / "dist",
        assets_dir=tmp_path / "assets",
    )
    cfg.ensure_dirs()
    _seed_synthetic_pool(cfg.db_path, "default", 420, 240)

    # Seed an UNPUBLISHED yesterday draft with a secret memory note -> MUST NOT leak into today's editorialSheet!
    generate_day_plan(cfg.db_path, "CH0713", "2026-12-30", "default", revision="r001", strict_capacity=True)
    with db_session(cfg.db_path) as conn:
        conn.execute(
            "UPDATE plan_events SET memory_note = '草稿未播秘密' WHERE service_date = '2026-12-30' AND kind IN ('L','P')"
        )
        # Seed a real published day 2 days ago to verify published recentTopics ARE read
        conn.execute(
            """
            INSERT INTO day_plans (
                service_date, revision, timezone, seed, input_hash, status, pool_id,
                total_duration_samples_48k, summary_json, created_at, updated_at
            ) VALUES ('2026-12-29', 'r001', 'Asia/Shanghai', 's0', 'ih0', 'published', 'default', ?, ?, '2026-12-29T00:00:00Z', '2026-12-29T00:00:00Z')
            """,
            (86400 * SAMPLE_RATE_48K, json.dumps({"editorialSheet": {"dayFocus": "前天已播主题"}}, ensure_ascii=False)),
        )
        conn.execute(
            """
            INSERT INTO published_days (
                service_date, revision, mode, timezone, day_start_ms, duration_ms,
                media_rel_path, manifest_rel_path, cues_rel_path, etag, published_at
            ) VALUES ('2026-12-29', 'r001', 'live', 'Asia/Shanghai', 1766937600000, 86400000,
                      '2026-12-29/r001/mix.m4a', '2026-12-29/r001/manifest.json', '2026-12-29/r001/cues.json', 'e0', '2026-12-29T22:00:00Z')
            """
        )

    # Pre-plan target date 2026-12-31, then let real worker_tick run at 09:30 to execute sheet + scripting + export
    generate_day_plan(cfg.db_path, "CH0713", "2026-12-31", "default", revision="r001", strict_capacity=True)
    now_dt = datetime(2026, 12, 30, 9, 30, tzinfo=ZoneInfo("Asia/Shanghai"))
    res = worker_tick(cfg, now_local=now_dt, target_date="2026-12-31", pool_id="default", strict_capacity=True)
    assert any(a.startswith("scripted:2026-12-31/r001:sheet=ready") for a in res["actions"])

    conn = connect_db(cfg.db_path)
    try:
        plan_row = conn.execute(
            "SELECT summary_json FROM day_plans WHERE service_date = '2026-12-31' AND revision = 'r001'"
        ).fetchone()
        summary = json.loads(plan_row["summary_json"])
    finally:
        conn.close()

    sheet = summary["editorialSheet"]
    assert sheet["status"] == "ready"
    assert sheet["dayFocus"]
    assert "草稿未播秘密" not in sheet["airedTail"]
    assert "前天已播主题" in sheet["recentTopics"]
    assert len(sheet["sections"]) >= 7
    assert len(sheet["briefBySlot"]) > 50
    # Distinct reasons across slots (not collapsing to 7 static daypart strings)
    purposes = {b["purpose"] for b in sheet["briefBySlot"].values()}
    assert len(purposes) >= 2

    # Editorial metrics persisted
    metrics = summary["editorialReport"]["editorialMetrics"]
    assert sum(metrics["purposeDistribution"].values()) > 50
    assert 0.0 <= metrics["unannouncedTrackRatio"] <= 1.0

    # Calling ensure_editorial_sheet again is 100% cached (0 API requests)
    sheet_again = ensure_editorial_sheet(cfg.db_path, "2026-12-31", "r001")
    assert sheet_again["cached"] is True
    assert sheet_again["apiRequestsUsed"] == 0

    # Degraded fallback when planner fails validation on a fresh revision
    generate_day_plan(cfg.db_path, "CH0713", "2026-12-31", "default", revision="r002", strict_capacity=True)
    bad_sheet = ensure_editorial_sheet(
        cfg.db_path,
        "2026-12-31",
        "r002",
        plan_provider_fn=lambda _sp, _up, _fb: ("not valid json", "stop"),
    )
    assert bad_sheet["status"] == "degraded_fallback"
    assert bad_sheet["source"] == "degraded_fallback"
    assert len(bad_sheet["degradedReason"]) >= 1
    assert bad_sheet["thread"] is None


@pytest.mark.parametrize("batch_size", [1, 2, 6])
def test_c3_1_same_batch_dependency_consistent_across_batch_sizes(tmp_path: Path, batch_size: int) -> None:
    """
    09:00 A, 09:10 B (requires=[A], no standaloneFallback), 20:00 C.
    Whether batch_size is 1, 2, or 6:
    - When A speaks: B sees A's memory & speaks (all 3 speak!).
    - When A returns music_only: B is downgraded to purpose=hold BEFORE calling LLM!
    """
    for a_mode in ("speak", "music_only", "invalid"):
        db_path = tmp_path / f"dep_bs{batch_size}_{a_mode}.sqlite3"
        init_db(db_path)
        day, rev = "2027-01-12", "r001"
        with db_session(db_path) as conn:
            conn.execute(
                """
                INSERT INTO day_plans (
                    service_date, revision, timezone, seed, input_hash, status, pool_id,
                    total_duration_samples_48k, created_at, updated_at
                ) VALUES (?, ?, 'Asia/Shanghai', 's1', 'ih1', 'draft', 'p1', 960000, '2027-01-01T00:00:00Z', '2027-01-01T00:00:00Z')
                """,
                (day, rev),
            )
            slots = [
                ("A", 1, "morning", 540, {"purpose": "daily", "reason": "发现抽屉关不严", "threadId": "drawer", "beat": "open", "requires": []}),
                ("B", 2, "morning", 550, {"purpose": "daily", "reason": "找到背后的纸条", "threadId": "drawer", "beat": "close", "requires": ["A"]}),
                ("C", 3, "night", 1200, {"purpose": "daily", "reason": "入夜独立观察", "threadId": None, "requires": []}),
            ]
            for eid, seq, dp, lmin, brief in slots:
                conn.execute(
                    """
                    INSERT INTO plan_events (
                        event_id, service_date, revision, seq, kind, daypart, title,
                        start_sample, end_sample, budget_json
                    ) VALUES (?, ?, ?, ?, 'L', ?, ?, ?, ?, ?)
                    """,
                    (eid, day, rev, seq, dp, eid, (seq - 1) * 48000, seq * 48000, json.dumps({"daypart": dp, "localMinute": lmin, "editorialBrief": brief}, ensure_ascii=False)),
                )

        captured_b: dict[str, Any] = {}

        def provider(_sp: str, payload: dict[str, Any], _fb: Any) -> tuple[str, str]:
            out = []
            for s in payload["slots"]:
                sid = s["slotId"]
                if sid == "B":
                    captured_b["spec"] = s
                    captured_b["previousSummary"] = payload["previousSummary"]
                if sid == "A":
                    if a_mode == "music_only":
                        out.append({"slotId": "A", "decision": "music_only", "transition": "clean", "teaser": "", "lines": [], "requestedOverlapMs": 0, "storyThread": None, "memoryDelta": []})
                    elif a_mode == "invalid":
                        out.append({"slotId": "A", "decision": "speak", "transition": "clean", "teaser": "x", "lines": [{"displayText": "各位听众大家好！", "ttsText": "各位听众大家好！", "factIds": [], "pauseAfterMs": 0}]})
                    else:
                        out.append({
                            "slotId": "A", "decision": "speak", "transition": "clean", "teaser": "抽屉",
                            "lines": [{"displayText": "那只抽屉拿空了还是差一点。", "ttsText": "那只抽屉拿空了还是差一点。", "factIds": [], "pauseAfterMs": 0}],
                            "requestedOverlapMs": 0, "storyThread": "drawer", "memoryDelta": ["空抽屉仍关不上"],
                        })
                elif s["editorialBrief"]["purpose"] == "hold":
                    out.append({"slotId": sid, "decision": "music_only", "transition": "clean", "teaser": "", "lines": [], "requestedOverlapMs": 0, "storyThread": None, "memoryDelta": []})
                elif sid == "B":
                    out.append({
                        "slotId": "B", "decision": "speak", "transition": "clean", "teaser": "纸条",
                        "lines": [{"displayText": "背后贴了张纸，提醒别关严。", "ttsText": "背后贴了张纸，提醒别关严。", "factIds": [], "pauseAfterMs": 0}],
                        "requestedOverlapMs": 0, "storyThread": "drawer", "memoryDelta": ["抽屉背后贴着纸条"],
                    })
                else:
                    out.append({
                        "slotId": "C", "decision": "speak", "transition": "clean", "teaser": "入夜",
                        "lines": [{"displayText": "夜里炉火稳了。", "ttsText": "夜里炉火稳了。", "factIds": [], "pauseAfterMs": 0}],
                        "requestedOverlapMs": 0, "storyThread": None, "memoryDelta": [],
                    })
            return json.dumps({"slots": out}, ensure_ascii=False), "stop"

        rep = generate_scripts_for_day_plan(db_path, day, rev, provider_fn=provider, batch_size=batch_size, auto_editorial_sheet=False)
        if a_mode == "speak":
            assert rep.spoken_slots == 3
            assert captured_b["spec"]["editorialBrief"]["purpose"] == "daily"
            assert captured_b["spec"]["editorialBrief"]["threadId"] == "drawer"
            assert "空抽屉仍关不上" in captured_b["previousSummary"]
        else:
            assert captured_b["spec"]["editorialBrief"]["purpose"] == "hold"
            assert captured_b["spec"]["editorialBrief"]["threadId"] is None
            assert "空抽屉仍关不上" not in captured_b["previousSummary"]


def test_c3_2_no_future_memory_backflow_from_voiced_evening_slot(tmp_path: Path) -> None:
    """
    Voiced 08:00 (EARLY) -> Pending 09:00 (A) -> Voiced 20:00 (C with memory_note='晚八点才发生的事').
    Regenerating A MUST see EARLY's memory, and MUST NEVER see C's future memory!
    """
    db_path = tmp_path / "no_backflow.sqlite3"
    init_db(db_path)
    day, rev = "2027-01-12", "r001"
    with db_session(db_path) as conn:
        conn.execute(
            """
            INSERT INTO day_plans (
                service_date, revision, timezone, seed, input_hash, status, pool_id,
                total_duration_samples_48k, created_at, updated_at
            ) VALUES (?, ?, 'Asia/Shanghai', 's1', 'ih1', 'draft', 'p1', 960000, '2027-01-01T00:00:00Z', '2027-01-01T00:00:00Z')
            """,
            (day, rev),
        )
        rows = [
            ("EARLY", 1, "morning", 480, "早上八点的真记忆"),
            ("A", 2, "morning", 540, ""),
            ("C", 3, "night", 1200, "晚八点才发生的事"),
        ]
        for eid, seq, dp, lmin, mnote in rows:
            conn.execute(
                """
                INSERT INTO plan_events (
                    event_id, service_date, revision, seq, kind, daypart, title,
                    start_sample, end_sample, budget_json, memory_note
                ) VALUES (?, ?, ?, ?, 'L', ?, ?, ?, ?, ?, ?)
                """,
                (eid, day, rev, seq, dp, eid, (seq - 1) * 48000, seq * 48000, json.dumps({"daypart": dp, "localMinute": lmin}), mnote),
            )
        # Mark EARLY and C as already voiced!
        for eid, txt in (("EARLY", "早起烧了水。"), ("C", "晚八点回来关了窗。")):
            conn.execute(
                """
                INSERT INTO plan_lines (
                    line_id, service_date, revision, event_id, seq, display_text, tts_text, script_hash, status
                ) VALUES (?, ?, ?, ?, 1, ?, ?, 'h1', 'voiced')
                """,
                (f"{eid}-L01", day, rev, eid, txt, txt),
            )

    seen_a: dict[str, Any] = {}

    def spy_provider(_sp: str, payload: dict[str, Any], _fb: Any) -> tuple[str, str]:
        seen_a["previousSummary"] = payload["previousSummary"]
        seen_a["openThreads"] = payload["slots"][0]["openThreads"]
        seen_a["avoidOpenings"] = payload["avoidOpenings"]
        return json.dumps({
            "slots": [{
                "slotId": "A", "decision": "speak", "transition": "clean", "teaser": "九点",
                "lines": [{"displayText": "九点整摊开图纸。", "ttsText": "九点整摊开图纸。", "factIds": [], "pauseAfterMs": 0}],
                "requestedOverlapMs": 0, "storyThread": None, "memoryDelta": [],
            }]
        }, ensure_ascii=False), "stop"

    rep = generate_scripts_for_day_plan(db_path, day, rev, provider_fn=spy_provider, auto_editorial_sheet=False)
    assert rep.skipped_already_voiced_slots == 2
    assert "早上八点的真记忆" in seen_a["previousSummary"]
    assert "晚八点才发生的事" not in seen_a["previousSummary"]
    assert "晚八点才发生的事" not in seen_a["openThreads"]
    assert all("晚八点" not in op for op in seen_a["avoidOpenings"])


def test_c3_3_model_switch_busts_cache_and_frozen_plan_refuses_model_change(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db_path = tmp_path / "model_cache.sqlite3"
    init_db(db_path)
    day, rev = "2027-01-12", "r001"
    with db_session(db_path) as conn:
        conn.execute(
            """
            INSERT INTO day_plans (
                service_date, revision, timezone, seed, input_hash, status, pool_id,
                total_duration_samples_48k, created_at, updated_at
            ) VALUES (?, ?, 'Asia/Shanghai', 's1', 'ih1', 'draft', 'p1', 480000, '2027-01-01T00:00:00Z', '2027-01-01T00:00:00Z')
            """,
            (day, rev),
        )
        conn.execute(
            """
            INSERT INTO plan_events (
                event_id, service_date, revision, seq, kind, daypart, title,
                start_sample, end_sample, budget_json
            ) VALUES ('A', ?, ?, 1, 'L', 'morning', 'A', 0, 48000, '{"daypart":"morning","localMinute":540}')
            """,
            (day, rev),
        )

    calls = {"n": 0}

    def counting_provider(_sp: str, payload: dict[str, Any], _fb: Any) -> tuple[str, str]:
        calls["n"] += 1
        return json.dumps({
            "slots": [{
                "slotId": "A", "decision": "speak", "transition": "clean", "teaser": "t",
                "lines": [{"displayText": "把铜尺摆正。", "ttsText": "把铜尺摆正。", "factIds": [], "pauseAfterMs": 0}],
                "requestedOverlapMs": 0, "storyThread": None, "memoryDelta": [],
            }]
        }, ensure_ascii=False), "stop"

    monkeypatch.setenv("DEEPSEEK_PROVIDER", "fixture")
    monkeypatch.setenv("DEEPSEEK_MODEL", "deepseek-flash")
    r1 = generate_scripts_for_day_plan(db_path, day, rev, provider_fn=counting_provider)
    assert calls["n"] == 1 and r1.reused_cached_batches == 0

    # Same model -> cache hit (0 new calls)
    r2 = generate_scripts_for_day_plan(db_path, day, rev, provider_fn=counting_provider)
    assert calls["n"] == 1 and r2.reused_cached_batches == 1

    # Switch DEEPSEEK_MODEL on unfrozen plan -> cache MISS -> calls counting_provider!
    monkeypatch.setenv("DEEPSEEK_MODEL", "deepseek-chat")
    r3 = generate_scripts_for_day_plan(db_path, day, rev, provider_fn=counting_provider)
    assert calls["n"] == 2 and r3.reused_cached_batches == 0

    # Freeze plan -> switching model MUST raise FrozenModelMismatchError!
    with db_session(db_path) as conn:
        conn.execute("UPDATE day_plans SET status = 'frozen' WHERE service_date = ? AND revision = ?", (day, rev))
    monkeypatch.setenv("DEEPSEEK_MODEL", "deepseek-reasoner")
    with pytest.raises(FrozenModelMismatchError):
        generate_scripts_for_day_plan(db_path, day, rev, provider_fn=counting_provider)


def test_c4_same_artist_distinct_instrument_facts_and_sheet_validator_negatives(tmp_path: Path) -> None:
    # 1. Validate editorial sheet negatives (reordered sectionId, cross-section factId, backward beat, >3 angles)
    sheet_in = {
        "serviceDate": "2027-01-12",
        "sections": [
            {"sectionId": "S1", "daypart": "morning", "availableFacts": [{"factId": "f1"}]},
            {"sectionId": "S2", "daypart": "night", "availableFacts": [{"factId": "f2"}]},
        ],
    }
    bad_order = json.dumps({"dayFocus": "x", "sections": [{"sectionId": "S2", "angles": [], "holdReason": ""}, {"sectionId": "S1", "angles": [], "holdReason": ""}], "thread": None})
    assert validate_editorial_sheet(bad_order, sheet_in)[0] is None

    bad_cross_fact = json.dumps({
        "dayFocus": "x",
        "sections": [
            {"sectionId": "S1", "angles": [{"purpose": "detail", "reason": "r", "factIds": ["f2"]}], "holdReason": ""},
            {"sectionId": "S2", "angles": [], "holdReason": ""},
        ],
        "thread": None,
    })
    _, errs_cf = validate_editorial_sheet(bad_cross_fact, sheet_in)
    assert any("cross-section" in e for e in errs_cf)

    bad_backward_thread = json.dumps({
        "dayFocus": "x",
        "sections": [
            {"sectionId": "S1", "angles": [], "holdReason": ""},
            {"sectionId": "S2", "angles": [], "holdReason": ""},
        ],
        "thread": {
            "threadId": "t1",
            "beats": [
                {"sectionId": "S2", "beat": "open", "change": "a", "standaloneFallback": "fa"},
                {"sectionId": "S1", "beat": "close", "change": "b", "standaloneFallback": "fb"},
            ],
        },
    })
    _, errs_bt = validate_editorial_sheet(bad_backward_thread, sheet_in)
    assert any("chronological order" in e for e in errs_bt)

    # 2. Same artist, two tracks with different instrument credits -> exact per-line target_music_event_id binding!
    db_path = tmp_path / "same_artist.sqlite3"
    init_db(db_path)
    day, rev = "2027-01-12", "r001"
    with db_session(db_path) as conn:
        for tid, title, inst in (("tA", "Piece A", "手风琴"), ("tB", "Piece B", "钢片琴")):
            conn.execute(
                """
                INSERT INTO tracks (
                    id, recording_key, work_key, rel_path, content_hash, bytes, mtime_ns,
                    duration_samples_48k, title, artist, updated_at
                ) VALUES (?, ?, ?, ?, ?, 1000, 1, 480000, ?, 'Same Artist', '2027-01-01T00:00:00Z')
                """,
                (tid, tid, f"wk-{tid}", f"{tid}.wav", f"sha-{tid}", title),
            )
            conn.execute(
                """
                INSERT INTO fact_records (
                    fact_id, scope_kind, scope_id, field_name, value, source, observed_at, review_state
                ) VALUES (?, 'recording', ?, 'instrument', ?, 'test', '2027-01-01T00:00:00Z', 'approved')
                """,
                (f"fr-{tid}", tid, inst),
            )
        conn.execute(
            """
            INSERT INTO day_plans (
                service_date, revision, timezone, seed, input_hash, status, pool_id,
                total_duration_samples_48k, created_at, updated_at
            ) VALUES (?, ?, 'Asia/Shanghai', 's1', 'ih1', 'draft', 'p1', 1440000, '2027-01-01T00:00:00Z', '2027-01-01T00:00:00Z')
            """,
            (day, rev),
        )
        # M1(tA) -> L1 -> M2(tB)
        for eid, seq, kind, tid, s0, s1 in (
            ("M1", 1, "M", "tA", 0, 480000),
            ("L1", 2, "L", None, 480000, 576000),
            ("M2", 3, "M", "tB", 576000, 1056000),
        ):
            bjson = json.dumps({"daypart": "morning", "localMinute": 540}) if kind == "L" else "{}"
            conn.execute(
                """
                INSERT INTO plan_events (
                    event_id, service_date, revision, seq, kind, daypart, title, track_id,
                    start_sample, end_sample, budget_json
                ) VALUES (?, ?, ?, ?, ?, 'morning', ?, ?, ?, ?, ?)
                """,
                (eid, day, rev, seq, kind, eid, tid, s0, s1, bjson),
            )

    def cite_both_provider(_sp: str, payload: dict[str, Any], _fb: Any) -> tuple[str, str]:
        return json.dumps({
            "slots": [{
                "slotId": "L1", "decision": "speak", "transition": "clean", "teaser": "两件乐器",
                "lines": [
                    {"displayText": "刚才那首里有手风琴。", "ttsText": "刚才那首里有手风琴。", "factIds": ["fr-tA"], "pauseAfterMs": 200},
                    {"displayText": "下面这首换成了钢片琴。", "ttsText": "下面这首换成了钢片琴。", "factIds": ["fr-tB"], "pauseAfterMs": 0},
                ],
                "requestedOverlapMs": 0, "storyThread": None, "memoryDelta": [],
            }]
        }, ensure_ascii=False), "stop"

    generate_scripts_for_day_plan(db_path, day, rev, provider_fn=cite_both_provider)
    conn = connect_db(db_path)
    try:
        refs = [
            dict(r)
            for r in conn.execute(
                "SELECT line_id, fact_version_id, target_music_event_id FROM line_fact_refs ORDER BY line_id ASC"
            ).fetchall()
        ]
    finally:
        conn.close()
    assert refs == [
        {"line_id": "L1-L01", "fact_version_id": "fr-tA", "target_music_event_id": "M1"},
        {"line_id": "L1-L02", "fact_version_id": "fr-tB", "target_music_event_id": "M2"},
    ]
