"""
Offline tests for Sandrone Radio v5 Real FM Showrunner:
- Multi-source daily context collectors & filters (weather, RSS, On-This-Day, clock slice, lore bank, NCM comments)
- Editorial v5 prompt loading & verified daily_context + NCM fact binding
- Seamless FM audio transitions: bed_to_intro & outro_to_intro in compile_timeline_clips
- True-peak <= -1.0 dBTP check with alimiter on rendered M4A
"""
from __future__ import annotations

import hashlib
import json
import math
import struct
import wave
from pathlib import Path
from typing import Any

from server.config import RadioConfig
from server.daily_context import (
    build_daily_context_bundle,
    clean_ncm_hot_comment,
    fetch_on_this_day,
    fetch_rss_headlines,
    fetch_shanghai_weather,
    get_clock_and_calendar_slice,
    import_ncm_comments_as_facts,
    select_lore_vignettes,
)
from server.db import connect_db, db_session, init_db
from server.deepseek_editor import generate_scripts_for_day_plan
from server.pools import register_music_bed
from server.production_mixer import (
    SAMPLE_RATE_48K,
    compile_timeline_clips,
    render_plan_streaming_m4a,
)
from server.tts_exchange import approve_tts_takes_locally


def _write_tone_wav(path: Path, *, sr: int, channels: int, duration_sec: float, freq: float, amp: float = 0.25) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    n = int(round(sr * duration_sec))
    frames = bytearray()
    for i in range(n):
        v = int(max(-32767, min(32767, round(math.sin(2.0 * math.pi * freq * i / sr) * amp * 32767))))
        if channels == 2:
            frames.extend(struct.pack("<hh", v, v))
        else:
            frames.extend(struct.pack("<h", v))
    with wave.open(str(path), "wb") as wf:
        wf.setparams((channels, 2, sr, 0, "NONE", ""))
        wf.writeframes(bytes(frames))


def test_v5_daily_context_collectors_and_filters(tmp_path: Path) -> None:
    # 1. Weather sensory translation
    fake_weather = json.dumps(
        {
            "current": {
                "time": "2027-01-02T23:00",
                "temperature_2m": -0.4,
                "apparent_temperature": -3.5,
                "relative_humidity_2m": 73,
                "weather_code": 2,
                "wind_speed_10m": 8.2,
            },
            "daily": {
                "temperature_2m_max": [7.5],
                "temperature_2m_min": [-1.0],
                "sunrise": ["2027-01-02T06:53"],
                "sunset": ["2027-01-02T17:04"],
            },
        }
    )
    w = fetch_shanghai_weather(fetcher=lambda u, timeout=8.0: fake_weather)
    assert w is not None
    assert w["city"] == "上海"
    assert w["temperatureC"] == -0.4
    assert "冷得刺骨" in w["sensoryHint"]

    # 2. RSS filtering: drops disaster/spam, keeps calm tech/culture news
    fake_rss = """<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0"><channel><title>Test</title>
      <item><title>震惊！双十一限时特惠领券立减500元</title><description>推广广告</description></item>
      <item><title>某地发生重大坠机事故多人遇难</title><description>灾难新闻</description></item>
      <item><title>独立游戏配乐中的室内乐编配趋势：如何用大提琴讲故事</title><description>聊聊近年独立游戏原声里的声音设计。</description></item>
      <item><title>开源天文望远镜项目发布冬夜星图观测指南</title><description>适合冬季晴夜观测猎户座星云。</description></item>
    </channel></rss>"""
    news = fetch_rss_headlines(feeds=(("机核", "https://example.test/rss"),), fetcher=lambda u, timeout=7.0: fake_rss)
    assert len(news) == 2
    assert all("特惠" not in n["title"] and "遇难" not in n["title"] for n in news)

    # 3. On This Day filtering
    fake_otd = json.dumps(
        {
            "01": {
                "0102": [
                    {"year": "1959", "title": "苏联发射首个飞越月球的人类探测器<a href='#'>月球1号</a>", "desc": "人类航天里程碑"},
                    {"year": "1942", "title": "某地爆发惨烈战争与轰炸", "desc": "惨案"},
                    {"year": "1843", "title": "瓦格纳歌剧《漂泊的荷兰人》在德累斯顿首演", "desc": "音乐史名作"},
                ]
            }
        }
    )
    otd = fetch_on_this_day(1, 2, fetcher=lambda u, timeout=7.0: fake_otd)
    assert len(otd) == 2
    assert all("轰炸" not in o["title"] for o in otd)
    assert any("1843" == o["year"] for o in otd)

    # 4. Clock slice & Lore bank (with Columbina & cooldown)
    clk = get_clock_and_calendar_slice("2027-01-02", 23)
    assert clk["holiday"] == "元旦假期"
    assert clk["timeBand"] == "深夜"
    assert "十一点" in clk["peopleDoing"]

    lore = select_lore_vignettes("2027-01-02", daypart="night", count=2)
    assert len(lore) == 2
    assert any("哥伦比娅" in (x.get("characters") or []) for x in lore)

    # 5. NCM hot comment cleaning & DB persistence
    assert clean_ncm_hot_comment("前排打卡yyds！！") is None
    assert clean_ncm_hot_comment("短") is None
    good = clean_ncm_hot_comment("每次冬夜戴上耳机听这段前奏钢琴，就会想起看完《乔西与虎与鱼们》走出影院的那阵冷风。")
    assert good is not None and "乔西与虎与鱼们" in good

    db_path = tmp_path / "radio.sqlite3"
    init_db(db_path)
    imp = import_ncm_comments_as_facts(
        db_path,
        {
            "rv-track-1": [
                {"id": "c1", "likedCount": 9999, "content": "日推打卡！骨头社yyds！"},
                {"id": "c2", "likedCount": 3200, "content": "每次冬夜戴上耳机听这段前奏钢琴，就会想起看完《乔西与虎与鱼们》走出影院的那阵冷风。"},
            ]
        },
    )
    assert imp["inserted"] == 1 and imp["skipped"] == 1

    # 6. Full bundle persists verified daily_context facts into SQLite
    def _mock_fetch(url: str, timeout: float = 8.0) -> str:
        if "open-meteo" in url:
            return fake_weather
        if "eventsOnHistory" in url:
            return fake_otd
        return fake_rss

    bundle = build_daily_context_bundle(
        service_date="2027-01-02",
        hour=23,
        db_path=db_path,
        daypart="night",
        allow_network=True,
        fetcher=_mock_fetch,
    )
    assert "weather" in bundle["factMap"]
    assert bundle["weather"]["factId"].startswith("fr-")
    conn = connect_db(db_path)
    try:
        cnt = conn.execute("SELECT COUNT(*) FROM fact_records WHERE scope_kind = 'daily_context' AND scope_id = '2027-01-02'").fetchone()[0]
        assert cnt >= 4
    finally:
        conn.close()


def test_v5_editorial_daily_context_binding_and_fm_compound_mixing(tmp_path: Path) -> None:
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
    for d in (cfg.music_dir, cfg.state_dir, cfg.work_dir, cfg.broadcast_dir, cfg.exchange_dir):
        d.mkdir(parents=True, exist_ok=True)
    init_db(cfg.db_path)

    # Create 2 tracks + 1 approved bed + 2 voice takes
    t1 = cfg.music_dir / "track1.wav"
    t2 = cfg.music_dir / "track2.wav"
    bed = cfg.state_dir / "assets" / "bed_night.wav"
    _write_tone_wav(t1, sr=48000, channels=2, duration_sec=14.0, freq=220.0, amp=0.55)
    _write_tone_wav(t2, sr=48000, channels=2, duration_sec=14.0, freq=330.0, amp=0.55)
    _write_tone_wav(bed, sr=48000, channels=2, duration_sec=16.0, freq=165.0, amp=0.22)

    register_music_bed(
        cfg.db_path,
        "bed-night-v5",
        bed,
        rel_path="assets/bed_night.wav",
        loop_start_ms=1000,
        loop_end_ms=14000,
        crossfade_ms=400,
        approved=True,
        is_vocal=False,
        target_duck_db=-17.5,
    )

    day, rev = "2027-01-02", "r001-v5test"
    now_iso = "2027-01-02T15:00:00+00:00"
    with db_session(cfg.db_path) as conn:
        for tid, rel, title in (("tr-1", "track1.wav", "Winter Strings"), ("tr-2", "track2.wav", "Warm Piano")):
            p_tr = cfg.music_dir / rel
            h = hashlib.sha256(p_tr.read_bytes()).hexdigest()
            conn.execute(
                """
                INSERT INTO tracks (
                    id, recording_key, work_key, rel_path, content_hash, bytes, mtime_ns,
                    duration_samples_48k, title, artist, intro_safe_ms, safe_outro_ms, safety_reviewed, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?, 'Tester', 5000, 4000, 1, ?)
                """,
                (tid, f"rk-{tid}", f"wk-{tid}", rel, h, p_tr.stat().st_size, 14 * SAMPLE_RATE_48K, title, now_iso),
            )
        conn.execute(
            """
            INSERT INTO day_plans (
                service_date, revision, timezone, seed, input_hash, status, pool_id,
                speech_budget_sec, total_duration_samples_48k, summary_json, created_at, updated_at
            ) VALUES (?, ?, 'Asia/Shanghai', 'seed-v5', 'ih-v5', 'draft', 'default', 60, ?, '{}', ?, ?)
            """,
            (day, rev, 35 * SAMPLE_RATE_48K, now_iso, now_iso),
        )
        # Event 1: L01 (bed_to_intro -> M01)
        # Event 2: M01 (14s)
        # Event 3: L02 (outro_to_intro: M01 outro -> middle bed -> M02 intro)
        # Event 4: M02 (14s)
        ev_rows = [
            ("L01", 1, "L", "night", "上海冬夜开麦", "口播", None, 0, 10 * SAMPLE_RATE_48K, 0, 0,
             json.dumps({"editorialBrief": {"purpose": "daily", "hookType": "weather_clock_opener", "canBack": False, "canPre": True, "maxOverlapMs": 4500}}, ensure_ascii=False),
             json.dumps({"mixMode": "bed_to_intro", "bedId": "bed-night-v5", "requestedOverlapMs": 4000}, ensure_ascii=False)),
            ("M01", 2, "M", "night", "Winter Strings", "Tester", "tr-1", 10 * SAMPLE_RATE_48K, 24 * SAMPLE_RATE_48K, 5000, 4000, "{}", "{}"),
            ("L02", 3, "L", "night", "尾奏平滑串联", "口播", None, 24 * SAMPLE_RATE_48K, 34 * SAMPLE_RATE_48K, 0, 0,
             json.dumps({"editorialBrief": {"purpose": "bridge", "hookType": "lore_teatime_vignette", "canBack": True, "canPre": True, "maxOverlapMs": 4500}}, ensure_ascii=False),
             json.dumps({"mixMode": "outro_to_intro", "bedId": "bed-night-v5", "outroOverlapMs": 3000, "introOverlapMs": 3500, "requestedOverlapMs": 3500}, ensure_ascii=False)),
            ("M02", 4, "M", "night", "Warm Piano", "Tester", "tr-2", 34 * SAMPLE_RATE_48K, 48 * SAMPLE_RATE_48K, 5000, 4000, "{}", "{}"),
        ]
        for eid, seq, kind, dp, title, sub, tid, ss, es, oi, oo, bjson, djson in ev_rows:
            conn.execute(
                """
                INSERT INTO plan_events (
                    event_id, service_date, revision, seq, kind, daypart, title, subtitle,
                    track_id, start_sample, end_sample, overlap_intro_ms, overlap_outro_ms,
                    budget_json, direction_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (eid, day, rev, seq, kind, dp, title, sub, tid, ss, es, oi, oo, bjson, djson),
            )

    bundle = build_daily_context_bundle(
        service_date=day,
        hour=23,
        db_path=cfg.db_path,
        daypart="night",
        allow_network=False,
    )
    # Also seed a verified daily weather fact so v5 provider can cite it
    with db_session(cfg.db_path) as conn:
        conn.execute(
            """
            INSERT INTO fact_records (
                fact_id, scope_kind, scope_id, field_name, value, source,
                observed_at, confidence, review_state, valid_from, valid_to, evidence_ref
            ) VALUES ('fr-weather-sh-01', 'daily_context', ?, 'live_weather', '上海实时气温 -0.4°C', 'open-meteo', ?, 0.95, 'approved', ?, ?, 'weather:sh')
            """,
            (day, now_iso, day, day),
        )
    bundle["weather"] = {"city": "上海", "temperatureC": -0.4, "factId": "fr-weather-sh-01", "summary": "上海实时气温 -0.4°C"}

    captured_prompts: list[tuple[str, dict[str, Any]]] = []

    def _fake_v5_provider(sys_prompt: str, user_payload: dict[str, Any], _fb: Any) -> tuple[str, str]:
        captured_prompts.append((sys_prompt, user_payload))
        out_slots = []
        for s in user_payload["slots"]:
            if s["slotId"] == "L01":
                assert "fr-weather-sh-01" in s["allowedFactIds"]
                out_slots.append(
                    {
                        "slotId": "L01",
                        "decision": "speak",
                        "transition": "under_last_line",
                        "teaser": "上海零下冬夜开麦",
                        "requestedOverlapMs": 4000,
                        "storyThread": None,
                        "memoryDelta": [],
                        "lines": [
                            {"displayText": "上海这会儿已经零下零点四度了。", "ttsText": "上海这会儿已经零下零点四度了。", "factIds": ["fr-weather-sh-01"], "pauseAfterMs": 400},
                            {"displayText": "先放一首慢一点的弦乐暖暖屋子。", "ttsText": "先放一首慢一点的弦乐暖暖屋子。", "factIds": [], "pauseAfterMs": 0},
                        ],
                    }
                )
            else:
                out_slots.append(
                    {
                        "slotId": "L02",
                        "decision": "speak",
                        "transition": "under_last_line",
                        "teaser": "哥伦比娅的下午茶会",
                        "requestedOverlapMs": 3500,
                        "storyThread": None,
                        "memoryDelta": [],
                        "lines": [
                            {"displayText": "下午茶会哥伦比娅把红茶放凉了都没动。", "ttsText": "下午茶会哥伦比娅把红茶放凉了都没动。", "factIds": [], "pauseAfterMs": 400},
                            {"displayText": "顺手给你接下一首钢琴曲。", "ttsText": "顺手给你接下一首钢琴曲。", "factIds": [], "pauseAfterMs": 0},
                        ],
                    }
                )
        return json.dumps({"slots": out_slots}, ensure_ascii=False), "stop"

    rep = generate_scripts_for_day_plan(
        cfg.db_path,
        day,
        rev,
        provider_fn=_fake_v5_provider,
        auto_editorial_sheet=False,
        prompt_version="v5",
        daily_context=bundle,
    )
    assert rep.spoken_slots == 2 and rep.degraded_to_music_only == 0
    assert "真实 FM 电台 v5" in captured_prompts[0][0]
    assert captured_prompts[0][1]["dailyContext"]["weather"]["temperatureC"] == -0.4

    # Restore compound FM mixModes (deepseek_editor writes transition/requestedOverlapMs; mixMode stays preserved or set)
    cache_keys = []
    with db_session(cfg.db_path) as conn:
        conn.execute(
            "UPDATE plan_events SET direction_json = ? WHERE service_date = ? AND revision = ? AND event_id = 'L01'",
            (json.dumps({"decision": "speak", "transition": "under_last_line", "mixMode": "bed_to_intro", "bedId": "bed-night-v5", "requestedOverlapMs": 4000}), day, rev),
        )
        conn.execute(
            "UPDATE plan_events SET direction_json = ? WHERE service_date = ? AND revision = ? AND event_id = 'L02'",
            (json.dumps({"decision": "speak", "transition": "under_last_line", "mixMode": "outro_to_intro", "bedId": "bed-night-v5", "outroOverlapMs": 3000, "introOverlapMs": 3500, "requestedOverlapMs": 3500}), day, rev),
        )
        lines = [dict(r) for r in conn.execute("SELECT * FROM plan_lines WHERE service_date = ? AND revision = ? ORDER BY event_id, seq", (day, rev)).fetchall()]
        for ln in lines:
            ck = f"ck-{ln['line_id']}"
            tk = f"tk-{ck}"
            wav_rel = f"voice_cache/production/{ck}.wav"
            _write_tone_wav(cfg.state_dir / wav_rel, sr=24000, channels=1, duration_sec=5.0, freq=440.0, amp=0.35)
            cache_keys.append(ck)
            conn.execute(
                """
                INSERT INTO voice_takes (
                    cache_key, take_id, script_hash, voice_version, model_settings_hash,
                    wav_rel_path, duration_ms, peak_db, sample_rate, channels, publishable, created_at, purpose
                ) VALUES (?, ?, ?, 'private-v5-test', 'ms-v5', ?, 5000, -9.0, 24000, 1, 0, ?, 'production')
                """,
                (ck, tk, ln["script_hash"], wav_rel, now_iso),
            )
            conn.execute("UPDATE plan_lines SET take_id = ?, voice_version = 'private-v5-test', duration_ms = 5000, status = 'voiced' WHERE line_id = ?", (tk, ln["line_id"]))

    approve_tts_takes_locally(cfg.db_path, cfg.state_dir, "run-v5-test", day, rev, cache_keys, reviewer="owner")

    # Compile clips & verify BOTH bed_to_intro and outro_to_intro windows + continuous middle bed!
    with db_session(cfg.db_path) as conn:
        events = [dict(r) for r in conn.execute("SELECT * FROM plan_events WHERE service_date = ? AND revision = ? ORDER BY seq", (day, rev)).fetchall()]
        tracks_by_id = {r["id"]: dict(r) for r in conn.execute("SELECT * FROM tracks").fetchall()}
        beds = [dict(r) for r in conn.execute("SELECT * FROM music_beds WHERE approved = 1").fetchall()]
        for b in beds:
            b["allowed_dayparts"] = json.loads(b.get("allowed_dayparts_json") or "[]")
        lbe: dict[str, list[dict[str, Any]]] = {}
        for lr in conn.execute(
            "SELECT pl.*, vt.wav_rel_path, vt.cache_key AS take_cache_key FROM plan_lines pl JOIN voice_takes vt ON vt.take_id = pl.take_id WHERE pl.service_date = ? AND pl.revision = ? ORDER BY pl.event_id, pl.seq",
            (day, rev),
        ).fetchall():
            lbe.setdefault(lr["event_id"], []).append(dict(lr))
        compiled = compile_timeline_clips(
            config=cfg, events=events, tracks_by_id=tracks_by_id, lines_by_event=lbe, approved_beds=beds, music_root=cfg.music_dir
        )
        conn.execute("UPDATE day_plans SET total_duration_samples_48k = ? WHERE service_date = ? AND revision = ?", (compiled["totalSamples"], day, rev))

    decs = {d["eventId"]: d for d in compiled["mixDecisions"]}
    assert decs["L01"]["appliedMode"] == "bed_to_intro"
    assert decs["L01"]["introOverlapMs"] == 4000
    assert decs["L02"]["appliedMode"] == "outro_to_intro"
    assert decs["L02"]["outroOverlapMs"] == 3000
    assert decs["L02"]["introOverlapMs"] == 3500
    # Verify both bed & intro windows emitted for L01, and outro + middle bed + intro emitted for L02!
    l01_modes = {w["mode"] for w in compiled["mixWindows"] if w["hostId"] == "L01"}
    l02_modes = {w["mode"] for w in compiled["mixWindows"] if w["hostId"] == "L02"}
    assert l01_modes == {"bed", "intro"}
    assert l02_modes == {"outro", "bed", "intro"}

    # Render full M4A via production_mixer (with alimiter!) and verify true_peak <= -1.0 dBTP!
    res = render_plan_streaming_m4a(cfg, day, rev, min_free_mb=64, broadcast_tier="production", allow_short_test=True)
    assert res.media_path.is_file()
    assert res.true_peak_dbtp <= -1.0, f"alimiter should enforce true_peak <= -1.0 dBTP, got {res.true_peak_dbtp}"


def test_v5_1_whole_paragraph_han960_and_every_track_rhythm() -> None:
    import py_compile
    from server.scheduler import RADIO_V5_FM_RHYTHM
    from tools.tts.han960_adapter import plan_han960_clauses

    # 1. Whole-paragraph mode keeps a full 170-char paragraph (with quoted English title) as ONE single continuous utterance
    paragraph = (
        "现在上海窗外已经跌到零下一度了，风把玻璃吹得轻轻作响。"
        "刚才去茶室拿温水，顺手替哥伦比娅把她放凉的红茶换了一壶。"
        "一百多年前的今天，天文学家还在为不存在的行星争论不休，人类总喜欢在冬夜里给未知起名字。"
        "既然都这个点还没睡，就接着听下一首《Heartbreaking Reality》，让弦乐慢慢铺开吧。"
    )
    clauses_whole = plan_han960_clauses("R4-L01-L01", paragraph, whole_paragraph=True)
    assert len(clauses_whole) == 1
    assert clauses_whole[0]["lang"] == "zh"
    assert clauses_whole[0]["text"] == paragraph

    # Legacy default mode still splits quoted foreign titles (backwards compatible for Issue #2 F)
    clauses_legacy = plan_han960_clauses("R4-L01-L01", paragraph, whole_paragraph=False)
    assert len(clauses_legacy) > 1

    # 2. v5.1 FM rhythm enforces single-line whole-paragraph slots and tight max gap
    assert RADIO_V5_FM_RHYTHM.short_max_lines == 1
    assert RADIO_V5_FM_RHYTHM.standard_max_lines == 1
    assert RADIO_V5_FM_RHYTHM.max_quiet_gap_day_sec <= 300

    # 3. tools/tts/han960/multi.py compiles cleanly
    multi_py = Path(__file__).resolve().parent.parent / "tools" / "tts" / "han960" / "multi.py"
    py_compile.compile(str(multi_py), doraise=True)

