from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from server.config import RadioConfig
from server.db import connect_db, db_session, init_db
from server.deepseek_editor import (
    generate_scripts_for_day_plan,
    load_plan_day_prompt_v4,
    load_system_prompt_v4,
    validate_batch_response,
)
from server.production_mixer import render_plan_streaming_m4a
from server.scheduler import SAMPLE_RATE_48K
from server.tts_exchange import approve_tts_takes_locally, import_tts_zip

REPO_ROOT = Path(__file__).resolve().parent.parent
DAY_V4_FIXTURE = REPO_ROOT / "examples" / "day_v4.json"


def _make_wav(path: Path, dur_sec: float = 1.0, freq: int = 440) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency={freq}:duration={dur_sec}",
            "-ar",
            "48000",
            "-ac",
            "2",
            str(path),
        ],
        check=True,
    )


def test_v4_prompts_and_9_golden_cases_pass() -> None:
    plan_prompt = load_plan_day_prompt_v4()
    sys_prompt = load_system_prompt_v4()
    assert "dayFocus" in plan_prompt and "thread" in plan_prompt
    assert "editorialBrief" in sys_prompt and "pauseAfterMs" in sys_prompt

    data = json.loads(DAY_V4_FIXTURE.read_text(encoding="utf-8"))
    cases = data["cases"]
    assert len(cases) == 9
    for case in cases:
        spec = case["spec"]
        raw = json.dumps(case["expected"], ensure_ascii=False)
        valid, errors = validate_batch_response(raw, [spec])
        assert errors == {}, f"{spec['slotId']} failed: {errors}"
        assert spec["slotId"] in valid


def test_v4_negative_contract_cases_rejected() -> None:
    data = json.loads(DAY_V4_FIXTURE.read_text(encoding="utf-8"))
    by_id = {c["spec"]["slotId"]: c for c in data["cases"]}

    # 1. Remove typewriter fact from L17 -> rejected
    l17 = by_id["L17"]
    spec_no_fact = {**l17["spec"], "allowedFactIds": []}
    _, errs = validate_batch_response(json.dumps(l17["expected"], ensure_ascii=False), [spec_no_fact])
    assert "L17" in errs

    # 2. Tighten maxLines on P15 -> rejected
    p15 = by_id["P15"]
    spec_tight_lines = {**p15["spec"], "maxLines": 2}
    _, errs = validate_batch_response(json.dumps(p15["expected"], ensure_ascii=False), [spec_tight_lines])
    assert "P15" in errs

    # 3. Tighten maxHan on L09 -> rejected
    l09 = by_id["L09"]
    spec_tight_han = {**l09["spec"], "maxHan": 10}
    _, errs = validate_batch_response(json.dumps(l09["expected"], ensure_ascii=False), [spec_tight_han])
    assert "L09" in errs

    # 4. purpose=hold returning speak -> rejected
    l22_spec = by_id["L22"]["spec"]
    bad_hold = {
        "slots": [
            {
                "slotId": "L22",
                "decision": "speak",
                "transition": "clean",
                "teaser": "不该说",
                "lines": [{"displayText": "不该开麦。", "ttsText": "不该开麦。", "factIds": [], "pauseAfterMs": 0}],
                "requestedOverlapMs": 0,
                "storyThread": None,
                "memoryDelta": [],
            }
        ]
    }
    _, errs = validate_batch_response(json.dumps(bad_hold, ensure_ascii=False), [l22_spec])
    assert "L22" in errs

    # 5. preannounce when canPre=False -> rejected
    l06_spec = by_id["L06"]["spec"]
    bad_pre = json.loads(json.dumps(by_id["L06"]["expected"]))
    bad_pre["slots"][0]["transition"] = "preannounce"
    _, errs = validate_batch_response(json.dumps(bad_pre, ensure_ascii=False), [l06_spec])
    assert "L06" in errs

    # 6. requestedOverlapMs exceeding maxOverlapMs -> rejected
    l18 = by_id["L18"]
    bad_ov = json.loads(json.dumps(l18["expected"]))
    bad_ov["slots"][0]["requestedOverlapMs"] = 1500  # > maxOverlapMs 1200
    _, errs = validate_batch_response(json.dumps(bad_ov, ensure_ascii=False), [l18["spec"]])
    assert "L18" in errs

    # 7. storyThread mismatch & final line pauseAfterMs != 0 -> rejected
    bad_thread = json.loads(json.dumps(l09["expected"]))
    bad_thread["slots"][0]["storyThread"] = "wrong-thread"
    bad_thread["slots"][0]["lines"][-1]["pauseAfterMs"] = 250
    _, errs = validate_batch_response(json.dumps(bad_thread, ensure_ascii=False), [l09["spec"]])
    assert "L09" in errs and len(errs["L09"]) >= 2


def test_v4_audible_adjacency_blocks_across_stinger_but_not_ambient_bed(tmp_path: Path) -> None:
    db_path = tmp_path / "state" / "radio.db"
    init_db(db_path)
    day = "2027-01-12"
    rev = "r01"
    with db_session(db_path) as conn:
        for tid, title in (("t1", "Song One"), ("t2", "Song Two"), ("t3", "Song Three")):
            conn.execute(
                """
                INSERT INTO tracks (
                    id, recording_key, work_key, rel_path, content_hash, bytes, mtime_ns,
                    duration_samples_48k, title, artist, updated_at
                ) VALUES (?, ?, ?, ?, ?, 1000, 1, 480000, ?, 'Artist', '2027-01-01T00:00:00Z')
                """,
                (tid, tid, f"wk-{tid}", f"{tid}.wav", f"sha-{tid}", title),
            )
            conn.execute(
                """
                INSERT INTO fact_records (
                    fact_id, scope_kind, scope_id, field_name, value, source, observed_at, review_state
                ) VALUES (?, 'recording', ?, 'instrument', ?, 'test', '2027-01-01T00:00:00Z', 'approved')
                """,
                (f"fr-{tid}", tid, f"inst-{tid}"),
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
        # Sequence: M1 -> B(stinger) -> L1 -> B(ambient) -> M2 -> L2 -> B(stinger) -> M3
        events = [
            ("M1", 1, "M", "t1", 0, 480000, 0, "{}"),
            ("B1", 2, "B", None, 480000, 528000, 0, json.dumps({"stinger": "wood"})),
            ("L1", 3, "L", None, 528000, 624000, 0, "{}"),
            ("B2", 4, "B", None, 624000, 672000, 0, json.dumps({"intentionalRoomTone": True})),
            ("M2", 5, "M", "t2", 672000, 1152000, 2000, "{}"),
            ("L2", 6, "L", None, 1152000, 1248000, 0, "{}"),
            ("B3", 7, "B", None, 1248000, 1296000, 0, json.dumps({"stinger": "chime"})),
            ("M3", 8, "M", "t3", 1296000, 1440000, 2500, "{}"),
        ]
        for eid, seq, kind, tid, s0, s1, ov, djson in events:
            budget = json.dumps({"daypart": "morning", "localMinute": 540 + seq}) if kind == "L" else "{}"
            conn.execute(
                """
                INSERT INTO plan_events (
                    event_id, service_date, revision, seq, kind, daypart, title, track_id,
                    start_sample, end_sample, overlap_intro_ms, budget_json, direction_json
                ) VALUES (?, ?, ?, ?, ?, 'morning', ?, ?, ?, ?, ?, ?, ?)
                """,
                (eid, day, rev, seq, kind, eid, tid, s0, s1, ov, budget, djson),
            )

    captured_specs: dict[str, dict] = {}

    def spy_provider(_sp: str, payload: dict, _fb: dict | None) -> tuple[str, str]:
        slots_out = []
        for s in payload["slots"]:
            captured_specs[s["slotId"]] = s
            slots_out.append(
                {
                    "slotId": s["slotId"],
                    "decision": "speak",
                    "transition": "clean",
                    "teaser": "t",
                    "lines": [{"displayText": "简短一句。", "ttsText": "简短一句。", "factIds": [], "pauseAfterMs": 0}],
                    "requestedOverlapMs": 0,
                    "storyThread": None,
                    "memoryDelta": [],
                }
            )
        return json.dumps({"slots": slots_out}, ensure_ascii=False), "stop"

    rep = generate_scripts_for_day_plan(db_path, day, rev, provider_fn=spy_provider)
    assert rep.prompt_version == "system_v4"

    # L1: prev blocked by stinger B1; next NOT blocked by ambient B2 -> sees M2 & fr-t2
    l1 = captured_specs["L1"]
    assert l1["prevTrack"] is None
    assert l1["editorialBrief"]["canBack"] is False
    assert l1["nextTrack"]["id"] == "t2"
    assert l1["editorialBrief"]["canPre"] is True
    assert "fr-t1" not in l1["allowedFactIds"]
    assert "fr-t2" in l1["allowedFactIds"]

    # L2: prev is M2; next blocked by stinger B3 -> nextTrack None, safeIntroMs=0, fr-t3 excluded
    l2 = captured_specs["L2"]
    assert l2["prevTrack"]["id"] == "t2"
    assert l2["editorialBrief"]["canBack"] is True
    assert l2["nextTrack"] is None
    assert l2["editorialBrief"]["canPre"] is False
    assert l2["safeIntroMs"] == 0
    assert "fr-t3" not in l2["allowedFactIds"]


def test_v4_requires_dependency_resolution_and_memory_replay_on_cache_hit(tmp_path: Path) -> None:
    db_path = tmp_path / "state" / "radio.db"
    init_db(db_path)
    day = "2027-01-12"
    rev = "r01"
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
        # L09 (morning, will return music_only), L12 (noon, requires L09, has standaloneFallback),
        # L20 (night, requires L09, NO standaloneFallback -> auto hold),
        # L21 (late_night, sees memoryDelta from L12 even on cached rerun!)
        slots = [
            ("L09", 1, "morning", 560, {"purpose": "daily", "reason": "起头", "threadId": "ding", "beat": "open", "requires": []}),
            (
                "L12",
                2,
                "noon",
                750,
                {
                    "purpose": "daily",
                    "reason": "回收",
                    "threadId": "ding",
                    "beat": "advance",
                    "requires": ["L09"],
                    "standaloneFallback": "关了唱机，杯子还在响。原来是袖扣碰着杯沿了。",
                },
            ),
            ("L20", 3, "night", 1210, {"purpose": "daily", "reason": "收尾", "threadId": "ding", "beat": "close", "requires": ["L09"]}),
            ("L21", 4, "late_night", 1380, {"purpose": "daily", "reason": "深夜闲谈", "threadId": None, "requires": []}),
        ]
        for eid, seq, dp, lmin, brief in slots:
            conn.execute(
                """
                INSERT INTO plan_events (
                    event_id, service_date, revision, seq, kind, daypart, title,
                    start_sample, end_sample, budget_json
                ) VALUES (?, ?, ?, ?, 'L', ?, ?, ?, ?, ?)
                """,
                (
                    eid,
                    day,
                    rev,
                    seq,
                    dp,
                    eid,
                    (seq - 1) * 48000,
                    seq * 48000,
                    json.dumps({"daypart": dp, "localMinute": lmin, "editorialBrief": brief}, ensure_ascii=False),
                ),
            )

    seen_payloads: dict[str, dict] = {}
    calls = 0

    def mock_provider(_sp: str, payload: dict, _fb: dict | None) -> tuple[str, str]:
        nonlocal calls
        calls += 1
        out = []
        for s in payload["slots"]:
            seen_payloads[s["slotId"]] = s
            sid = s["slotId"]
            if sid == "L09" or s["editorialBrief"]["purpose"] == "hold":
                out.append(
                    {
                        "slotId": sid,
                        "decision": "music_only",
                        "transition": "clean",
                        "teaser": "",
                        "lines": [],
                        "requestedOverlapMs": 0,
                        "storyThread": None,
                        "memoryDelta": [],
                    }
                )
            elif sid == "L12":
                out.append(
                    {
                        "slotId": sid,
                        "decision": "speak",
                        "transition": "clean",
                        "teaser": "袖扣",
                        "lines": [
                            {"displayText": "关了唱机，杯子还在响。", "ttsText": "关了唱机，杯子还在响。", "factIds": [], "pauseAfterMs": 220},
                            {"displayText": "原来是袖扣碰着杯沿了。", "ttsText": "原来是袖扣碰着杯沿了。", "factIds": [], "pauseAfterMs": 0},
                        ],
                        "requestedOverlapMs": 0,
                        "storyThread": None,
                        "memoryDelta": ["发现是袖扣碰着杯沿。"],
                    }
                )
            else:
                out.append(
                    {
                        "slotId": sid,
                        "decision": "speak",
                        "transition": "clean",
                        "teaser": "夜里",
                        "lines": [{"displayText": "桌上这盏灯先留着。", "ttsText": "桌上这盏灯先留着。", "factIds": [], "pauseAfterMs": 0}],
                        "requestedOverlapMs": 0,
                        "storyThread": None,
                        "memoryDelta": [],
                    }
                )
        return json.dumps({"slots": out}, ensure_ascii=False), "stop"

    rep1 = generate_scripts_for_day_plan(db_path, day, rev, provider_fn=mock_provider)
    assert rep1.api_requests_count == 4
    # L12 was downgraded to standaloneFallback with threadId=None
    assert seen_payloads["L12"]["editorialBrief"]["reason"] == "关了唱机，杯子还在响。原来是袖扣碰着杯沿了。"
    assert seen_payloads["L12"]["editorialBrief"]["threadId"] is None
    # L20 had no standaloneFallback -> downgraded to purpose=hold -> music_only
    assert seen_payloads["L20"]["editorialBrief"]["purpose"] == "hold"
    # L21 received memoryDelta from L12 in openThreads
    assert "发现是袖扣碰着杯沿。" in seen_payloads["L21"]["openThreads"]

    # Check DB persistence of memory_note and pause_after_ms
    conn = connect_db(db_path)
    try:
        l12_ev = conn.execute("SELECT memory_note FROM plan_events WHERE event_id = 'L12'").fetchone()
        assert l12_ev["memory_note"] == "发现是袖扣碰着杯沿。"
        l12_lines = conn.execute(
            "SELECT seq, pause_after_ms FROM plan_lines WHERE event_id = 'L12' ORDER BY seq ASC"
        ).fetchall()
        assert [r["pause_after_ms"] for r in l12_lines] == [220, 0]
    finally:
        conn.close()

    # Second run hits batch cache completely (0 new API calls!)
    rep2 = generate_scripts_for_day_plan(db_path, day, rev, provider_fn=mock_provider)
    assert rep2.api_requests_count == 0
    assert rep2.reused_cached_batches == 4


def test_v4_pause_after_ms_consumed_by_48k_mixer(tmp_path: Path) -> None:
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
    init_db(cfg.db_path)
    day = "2027-01-12"
    rev = "r01"

    w1 = cfg.state_dir / "voice_cache" / "l1.wav"
    w2 = cfg.state_dir / "voice_cache" / "l2.wav"
    _make_wav(w1, dur_sec=1.0, freq=440)
    _make_wav(w2, dur_sec=1.0, freq=660)

    with db_session(cfg.db_path) as conn:
        conn.execute(
            """
            INSERT INTO day_plans (
                service_date, revision, timezone, seed, input_hash, status, pool_id,
                total_duration_samples_48k, created_at, updated_at
            ) VALUES (?, ?, 'Asia/Shanghai', 's1', 'ih1', 'validated', 'p1', ?, '2027-01-01T00:00:00Z', '2027-01-01T00:00:00Z')
            """,
            (day, rev, int(2.65 * SAMPLE_RATE_48K)),
        )
        conn.execute(
            """
            INSERT INTO plan_events (
                event_id, service_date, revision, seq, kind, daypart, title,
                start_sample, end_sample
            ) VALUES ('L01', ?, ?, 1, 'L', 'morning', 'L01', 0, ?)
            """,
            (day, rev, int(2.65 * SAMPLE_RATE_48K)),
        )
        for idx, (lid, tid, ck, wrel, pms) in enumerate(
            [
                ("L01-L01", "tk-1", "ck-1", "voice_cache/l1.wav", 650),
                ("L01-L02", "tk-2", "ck-2", "voice_cache/l2.wav", 0),
            ],
            start=1,
        ):
            conn.execute(
                """
                INSERT INTO voice_takes (
                    cache_key, take_id, script_hash, voice_version, model_settings_hash,
                    wav_rel_path, duration_ms, peak_db, sample_rate, channels, publishable, created_at
                ) VALUES (?, ?, ?, 'v1', 'm1', ?, 1000, -3.0, 48000, 2, 1, '2027-01-01T00:00:00Z')
                """,
                (ck, tid, f"sh-{idx}", wrel),
            )
            conn.execute(
                """
                INSERT INTO plan_lines (
                    line_id, service_date, revision, event_id, seq, display_text, tts_text,
                    script_hash, take_id, duration_ms, pause_after_ms, publishable, status
                ) VALUES (?, ?, ?, 'L01', ?, '台词', '台词', ?, ?, 1000, ?, 1, 'voiced')
                """,
                (lid, day, rev, idx, f"sh-{idx}", tid, pms),
            )

    approve_tts_takes_locally(
        cfg.db_path,
        cfg.state_dir,
        run_id="run-v4-pause",
        service_date=day,
        revision=rev,
        reviewer="owner",
        cache_keys=["ck-1", "ck-2"],
    )

    res = render_plan_streaming_m4a(
        cfg,
        day,
        rev,
        min_free_mb=10,
        broadcast_tier="audition",
        allow_short_test=True,
    )
    cues_doc = json.loads((res.media_path.parent / "cues.json").read_text(encoding="utf-8"))
    cues = cues_doc["cues"]
    assert cues_doc["durationMs"] == 2650
    assert len(cues) == 2
    # Line 1 is 1000ms, followed by exact pause_after_ms=650ms -> Line 2 starts at 1650ms!
    assert cues[0]["startMs"] == 0
    assert cues[0]["spokenEndMs"] == 1000
    assert cues[1]["startMs"] == 1650
    assert cues[1]["spokenEndMs"] == 2650
