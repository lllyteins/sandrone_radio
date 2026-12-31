"""
Issue #2 D — 48 kHz Clip-Compiled Continuous Music Bed / Intro / Outro / Dry Mixer Regression Suite.
Verifies all 4 D2 integration cases + all 3 D4 positive cases + steady-state dB accuracy (<= 2 dB),
dry isolation (>= 35 dB), zero pumping across inter-line pauses, loop crossfade cleanliness,
and safety-window / vocal / missing-bed / content-hash-mismatch negative cases.
"""
from __future__ import annotations

import hashlib
import json
import math
import struct
import subprocess
from pathlib import Path
from typing import Any

import pytest

from server.config import RadioConfig
from server.db import connect_db, init_db
from server.deepseek_editor import compute_script_hash, validate_slot_output
from server.pools import register_music_bed, set_track_safety_window
from server.production_mixer import PreflightBlockedError, render_plan_streaming_m4a
from server.scheduler import SAMPLE_RATE_48K


def _make_sine_wav(path: Path, freq: float, duration_sec: float, sr: int = 48000, ch: int = 2, amp: float = 0.45) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error", "-f", "lavfi",
            "-i", f"sine=frequency={freq}:sample_rate={sr}:duration={duration_sec}",
            "-af", f"volume={amp}",
            "-ac", str(ch), "-c:a", "pcm_s16le", str(path),
        ],
        check=True,
    )


def _decode_m4a_mono_float(path: Path) -> list[float]:
    res = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(path), "-ar", "48000", "-ac", "1", "-f", "s16le", "-"],
        capture_output=True,
        check=True,
    )
    n = len(res.stdout) // 2
    vals = struct.unpack(f"<{n}h", res.stdout)
    return [v / 32768.0 for v in vals]


def _band_power(samples: list[float], sr: int, freq: float) -> float:
    n = len(samples)
    if n == 0:
        return 0.0
    w = 2.0 * math.pi * freq / sr
    cos_w = math.cos(w)
    sin_w = math.sin(w)
    re_acc = 0.0
    im_acc = 0.0
    c, s = 1.0, 0.0
    for x in samples:
        re_acc += x * c
        im_acc += x * s
        c, s = c * cos_w - s * sin_w, s * cos_w + c * sin_w
    return math.sqrt(re_acc * re_acc + im_acc * im_acc) / n


def _db_ratio(a: float, b: float) -> float:
    return 20.0 * math.log10(max(a, 1e-9) / max(b, 1e-9))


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
        assets_dir=tmp_path / "assets",
    )
    cfg.ensure_dirs()
    init_db(cfg.db_path)
    return cfg


def _seed_d2_case(
    tmp_path: Path,
    *,
    safe_intro_ms: int,
    l_direction: dict[str, Any],
    l_budget: dict[str, Any] | None = None,
    insert_b_between: dict[str, Any] | None = None,
) -> tuple[RadioConfig, Path, dict[str, Any]]:
    cfg = _make_cfg(tmp_path)
    voice_rel = "voice_cache/production/v.wav"
    voice_path = cfg.state_dir / voice_rel
    _make_sine_wav(voice_path, 440.0, 6.0, sr=48000, ch=2, amp=0.45)
    voice_sha = hashlib.sha256(voice_path.read_bytes()).hexdigest()

    m1_path = cfg.music_dir / "m1.wav"
    _make_sine_wav(m1_path, 1200.0, 8.0, sr=48000, ch=2, amp=0.45)
    m1_sha = hashlib.sha256(m1_path.read_bytes()).hexdigest()

    if insert_b_between is not None:
        _make_sine_wav(cfg.resolved_assets_dir / "room_tone.wav", 660.0, 6.0, sr=48000, ch=2, amp=0.45)
        _make_sine_wav(cfg.resolved_assets_dir / "stinger_wood.wav", 660.0, 6.0, sr=48000, ch=2, amp=0.45)

    now = "2026-12-31T00:00:00Z"
    txt = "傍晚好，这是测试口播。"
    sh = compute_script_hash(txt)
    conn = connect_db(cfg.db_path)
    try:
        conn.execute(
            """
            INSERT INTO tracks (id, recording_key, work_key, rel_path, content_hash, bytes, mtime_ns,
                duration_samples_48k, title, artist, intro_safe_ms, safety_reviewed, playable, updated_at)
            VALUES ('m1','rk1','wk1','m1.wav',?,1000,1,?,'M1','A',?,1,1,?)
            """,
            (m1_sha, 8 * SAMPLE_RATE_48K, safe_intro_ms, now),
        )
        conn.execute(
            """
            INSERT INTO voice_takes (cache_key, take_id, script_hash, voice_version, model_settings_hash,
                wav_rel_path, duration_ms, peak_db, sample_rate, channels, publishable, purpose, approved_at, approved_by, created_at)
            VALUES ('ck1','tk1',?,'v1','ms',?,6000,-3.0,48000,2,1,'production',?,'owner',?)
            """,
            (sh, voice_rel, now, now),
        )
        conn.execute("INSERT INTO tts_reviews VALUES ('run1','2026-12-31','r001','rsha','owner',?,'r1')", (now,))
        conn.execute("INSERT INTO tts_review_wavs VALUES ('ck1',?,'run1')", (voice_sha,))
        total_s = (14 + (6 if insert_b_between else 0)) * SAMPLE_RATE_48K
        conn.execute(
            """
            INSERT INTO day_plans (service_date, revision, timezone, seed, input_hash, status, pool_id, speech_budget_sec, total_duration_samples_48k, created_at, updated_at)
            VALUES ('2026-12-31','r001','Asia/Shanghai','s','h','validated','default',60,?,?,?)
            """,
            (total_s, now, now),
        )
        seq = 1
        conn.execute(
            """
            INSERT INTO plan_events (event_id, service_date, revision, seq, kind, daypart, title, start_sample, end_sample, budget_json, direction_json)
            VALUES ('L1','2026-12-31','r001',?,'L','evening','L1',0,?,?,?)
            """,
            (seq, 6 * SAMPLE_RATE_48K, json.dumps(l_budget or {}, ensure_ascii=False), json.dumps(l_direction, ensure_ascii=False)),
        )
        cur_s = 6 * SAMPLE_RATE_48K
        if insert_b_between is not None:
            seq += 1
            conn.execute(
                """
                INSERT INTO plan_events (event_id, service_date, revision, seq, kind, daypart, title, start_sample, end_sample, direction_json)
                VALUES ('B1','2026-12-31','r001',?,'B','evening','B1',?,?,?)
                """,
                (seq, cur_s, cur_s + 6 * SAMPLE_RATE_48K, json.dumps(insert_b_between, ensure_ascii=False)),
            )
            cur_s += 6 * SAMPLE_RATE_48K
        seq += 1
        conn.execute(
            """
            INSERT INTO plan_events (event_id, service_date, revision, seq, kind, daypart, title, track_id, start_sample, end_sample, overlap_intro_ms, direction_json)
            VALUES ('M1','2026-12-31','r001',?,'M','evening','M1','m1',?,?,?,'{}')
            """,
            (seq, cur_s, cur_s + 8 * SAMPLE_RATE_48K, safe_intro_ms),
        )
        conn.execute(
            """
            INSERT INTO plan_lines (line_id, service_date, revision, event_id, seq, display_text, tts_text, script_hash, take_id, voice_version, duration_ms, pause_after_ms, publishable, status)
            VALUES ('L1-01','2026-12-31','r001','L1',1,?,?,?,'tk1','v1',6000,0,1,'voiced')
            """,
            (txt, txt, sh),
        )
        conn.commit()
    finally:
        conn.close()

    res = render_plan_streaming_m4a(cfg, "2026-12-31", "r001", broadcast_tier="audition")
    mf = json.loads((res.media_path.parent / "manifest.json").read_text(encoding="utf-8"))
    return cfg, res.media_path, mf


def test_d2_all_four_cases_and_steady_state_db_accuracy(tmp_path: Path) -> None:
    # --- Case 1: safe=0, clean, requested=0 (+ negative: positive request rejected when safe=0) ---
    spec1 = {
        "slotId": "L1", "daypart": "evening", "maxHan": 80, "maxLines": 4,
        "safeIntroMs": 0, "nextTrack": {"id": "m1", "title": "M1", "artist": "A"},
        "editorialBrief": {"purpose": "daily", "canPre": True, "maxOverlapMs": 0},
    }
    valid_out1 = {
        "slotId": "L1", "decision": "speak", "transition": "clean", "teaser": "t",
        "lines": [{"displayText": "一句干声。", "ttsText": "一句干声。", "factIds": [], "pauseAfterMs": 0}],
        "requestedOverlapMs": 0, "storyThread": None, "memoryDelta": [],
    }
    assert validate_slot_output(valid_out1, spec1) == []
    bad_pos = {**valid_out1, "transition": "under_last_line", "requestedOverlapMs": 1000}
    assert len(validate_slot_output(bad_pos, spec1)) >= 1

    _, m4a1, mf1 = _seed_d2_case(tmp_path / "c1", safe_intro_ms=0, l_direction={"decision": "speak", "transition": "clean", "requestedOverlapMs": 0})
    m1_1 = next(e for e in mf1["events"] if e["id"] == "M1")
    assert m1_1["audioStartMs"] == 6000 and m1_1["foregroundStartMs"] == 6000 and m1_1["overlapIntroMs"] == 0
    s1 = _decode_m4a_mono_float(m4a1)
    p1200_ov1 = _band_power(s1[int(4.5 * 48000) : int(5.5 * 48000)], 48000, 1200.0)
    p1200_norm1 = _band_power(s1[int(8.5 * 48000) : int(9.5 * 48000)], 48000, 1200.0)
    # Dry isolation: 1200 Hz during voice window is >= 35 dB below normal music!
    assert _db_ratio(p1200_ov1, p1200_norm1) <= -35.0

    # --- Case 2: safe=2000, under_last_line, requested=2000 ---
    spec2 = {
        "slotId": "L1", "daypart": "evening", "maxHan": 80, "maxLines": 4,
        "safeIntroMs": 2000, "nextTrack": {"id": "m1", "title": "M1", "artist": "A"},
        "editorialBrief": {"purpose": "daily", "canPre": True, "maxOverlapMs": 2000},
    }
    valid_out2 = {**valid_out1, "transition": "under_last_line", "requestedOverlapMs": 2000}
    assert validate_slot_output(valid_out2, spec2) == []
    _, m4a2, mf2 = _seed_d2_case(tmp_path / "c2", safe_intro_ms=2000, l_direction={"decision": "speak", "transition": "under_last_line", "requestedOverlapMs": 2000})
    m1_2 = next(e for e in mf2["events"] if e["id"] == "M1")
    assert m1_2["audioStartMs"] == 4000 and m1_2["foregroundStartMs"] == 6000 and m1_2["overlapIntroMs"] == 2000
    assert any(w["mode"] == "intro" and w["startMs"] == 4000 and w["endMs"] == 6000 for w in mf2["mixWindows"])
    s2 = _decode_m4a_mono_float(m4a2)
    p440_ov2 = _band_power(s2[int(4.5 * 48000) : int(5.5 * 48000)], 48000, 440.0)
    p1200_ov2 = _band_power(s2[int(4.5 * 48000) : int(5.5 * 48000)], 48000, 1200.0)
    p1200_norm2 = _band_power(s2[int(8.5 * 48000) : int(9.5 * 48000)], 48000, 1200.0)
    assert p440_ov2 > 0.04 and p1200_ov2 > 0.01
    # Steady-state ducking accuracy: target -12 dB within <= 2 dB error!
    duck_db_2 = _db_ratio(p1200_ov2, p1200_norm2)
    assert -14.0 <= duck_db_2 <= -10.0, f"Expected -12dB +/-2dB, got {duck_db_2:.2f} dB"

    # --- Case 3: safe=2500, clean, canPre=False, maxOverlapMs=0, OMIT requestedOverlapMs ---
    spec3 = {
        "slotId": "L1", "daypart": "evening", "maxHan": 80, "maxLines": 4,
        "safeIntroMs": 2500, "nextTrack": {"id": "m1", "title": "M1", "artist": "A"},
        "editorialBrief": {"purpose": "daily", "canPre": False, "maxOverlapMs": 0},
    }
    incomplete_out3 = {k: v for k, v in valid_out1.items() if k != "requestedOverlapMs"}
    errs3 = validate_slot_output(incomplete_out3, spec3)
    assert any("requestedOverlapMs is required" in e for e in errs3)
    # Historical DB row omitting requestedOverlapMs MUST NEVER secretly overlap!
    _, m4a3, mf3 = _seed_d2_case(
        tmp_path / "c3",
        safe_intro_ms=2500,
        l_direction={"decision": "speak", "transition": "clean"},
        l_budget={"editorialBrief": {"canPre": False, "maxOverlapMs": 0}},
    )
    m1_3 = next(e for e in mf3["events"] if e["id"] == "M1")
    assert m1_3["audioStartMs"] == 6000 and m1_3["overlapIntroMs"] == 0
    s3 = _decode_m4a_mono_float(m4a3)
    p1200_ov3 = _band_power(s3[int(4.5 * 48000) : int(5.5 * 48000)], 48000, 1200.0)
    p1200_norm3 = _band_power(s3[int(8.5 * 48000) : int(9.5 * 48000)], 48000, 1200.0)
    assert _db_ratio(p1200_ov3, p1200_norm3) <= -35.0

    # --- Case 4a: Case 2 + PARALLEL ambient B -> B does NOT advance timeline, M1 STILL enters at 4s ---
    _, m4a4a, mf4a = _seed_d2_case(
        tmp_path / "c4a",
        safe_intro_ms=2000,
        l_direction={"decision": "speak", "transition": "under_last_line", "requestedOverlapMs": 2000},
        insert_b_between={"intentionalRoomTone": True},
    )
    m1_4a = next(e for e in mf4a["events"] if e["id"] == "M1")
    assert m1_4a["audioStartMs"] == 4000 and m1_4a["foregroundStartMs"] == 6000 and m1_4a["overlapIntroMs"] == 2000
    s4a = _decode_m4a_mono_float(m4a4a)
    assert _band_power(s4a[int(4.5 * 48000) : int(5.5 * 48000)], 48000, 1200.0) > 0.01

    # --- Case 4b: Exclusive stinger B -> breaks adjacency, advances cursor, M1 enters at 12s with 0 overlap ---
    _, _m4a4b, mf4b = _seed_d2_case(
        tmp_path / "c4b",
        safe_intro_ms=2000,
        l_direction={"decision": "speak", "transition": "under_last_line", "requestedOverlapMs": 2000},
        insert_b_between={"stinger": "wood", "exclusive": True},
    )
    m1_4b = next(e for e in mf4b["events"] if e["id"] == "M1")
    assert m1_4b["audioStartMs"] == 12000 and m1_4b["foregroundStartMs"] == 12000 and m1_4b["overlapIntroMs"] == 0


def test_d4_positive_outro_and_continuous_16s_bed_without_pumping(tmp_path: Path) -> None:
    # --- Positive 1: OUTRO (M1 8s 1200Hz safe_outro=2500ms -> L1 6s 440Hz outro 2000ms) ---
    cfg_o = _make_cfg(tmp_path / "outro")
    m1_p = cfg_o.music_dir / "m1.wav"
    v1_p = cfg_o.state_dir / "voice_cache/production/v1.wav"
    _make_sine_wav(m1_p, 1200.0, 8.0, sr=48000, ch=2, amp=0.45)
    _make_sine_wav(v1_p, 440.0, 6.0, sr=48000, ch=2, amp=0.45)
    m1_sha = hashlib.sha256(m1_p.read_bytes()).hexdigest()
    v1_sha = hashlib.sha256(v1_p.read_bytes()).hexdigest()
    now = "2026-12-31T00:00:00Z"
    sh = compute_script_hash("压上首尾奏。")
    conn = connect_db(cfg_o.db_path)
    try:
        conn.execute(
            "INSERT INTO tracks (id, recording_key, work_key, rel_path, content_hash, bytes, mtime_ns, duration_samples_48k, title, artist, safe_outro_ms, safety_reviewed, playable, updated_at) VALUES ('m1','r1','w1','m1.wav',?,1000,1,?,'M1','A',2500,1,1,?)",
            (m1_sha, 8 * SAMPLE_RATE_48K, now),
        )
        conn.execute(
            "INSERT INTO voice_takes (cache_key, take_id, script_hash, voice_version, model_settings_hash, wav_rel_path, duration_ms, peak_db, sample_rate, channels, publishable, purpose, approved_at, approved_by, created_at) VALUES ('ck1','tk1',?,'v1','ms','voice_cache/production/v1.wav',6000,-3.0,48000,2,1,'production',?,'owner',?)",
            (sh, now, now),
        )
        conn.execute("INSERT INTO tts_reviews VALUES ('run1','2026-12-31','r001','rsha','owner',?,'r1')", (now,))
        conn.execute("INSERT INTO tts_review_wavs VALUES ('ck1',?,'run1')", (v1_sha,))
        conn.execute(
            "INSERT INTO day_plans (service_date, revision, timezone, seed, input_hash, status, pool_id, speech_budget_sec, total_duration_samples_48k, created_at, updated_at) VALUES ('2026-12-31','r001','Asia/Shanghai','s','h','validated','default',60,?,?,?)",
            (14 * SAMPLE_RATE_48K, now, now),
        )
        conn.execute(
            "INSERT INTO plan_events (event_id, service_date, revision, seq, kind, daypart, title, track_id, start_sample, end_sample, overlap_outro_ms) VALUES ('M1','2026-12-31','r001',1,'M','evening','M1','m1',0,?,2500)",
            (8 * SAMPLE_RATE_48K,),
        )
        conn.execute(
            "INSERT INTO plan_events (event_id, service_date, revision, seq, kind, daypart, title, start_sample, end_sample, direction_json) VALUES ('L1','2026-12-31','r001',2,'L','evening','L1',?,?,?)",
            (8 * SAMPLE_RATE_48K, 14 * SAMPLE_RATE_48K, json.dumps({"decision": "speak", "mixMode": "outro", "requestedOverlapMs": 2000})),
        )
        conn.execute(
            "INSERT INTO plan_lines (line_id, service_date, revision, event_id, seq, display_text, tts_text, script_hash, take_id, voice_version, duration_ms, pause_after_ms, publishable, status) VALUES ('L1-01','2026-12-31','r001','L1',1,'压上首尾奏。','压上首尾奏。',?,'tk1','v1',6000,0,1,'voiced')",
            (sh,),
        )
        conn.commit()
    finally:
        conn.close()

    res_o = render_plan_streaming_m4a(cfg_o, "2026-12-31", "r001", broadcast_tier="audition")
    mf_o = json.loads((res_o.media_path.parent / "manifest.json").read_text(encoding="utf-8"))
    m1_o = next(e for e in mf_o["events"] if e["id"] == "M1")
    l1_o = next(e for e in mf_o["events"] if e["id"] == "L1")
    assert m1_o["endMs"] == 6000 and m1_o["audioEndMs"] == 8000 and m1_o["overlapOutroMs"] == 2000
    assert l1_o["startMs"] == 6000 and l1_o["endMs"] == 12000
    assert any(w["mode"] == "outro" and w["startMs"] == 6000 and w["endMs"] == 8000 for w in mf_o["mixWindows"])
    so = _decode_m4a_mono_float(res_o.media_path)
    p1200_solo = _band_power(so[int(2.0 * 48000) : int(3.0 * 48000)], 48000, 1200.0)
    p1200_out = _band_power(so[int(6.3 * 48000) : int(7.3 * 48000)], 48000, 1200.0)
    p440_out = _band_power(so[int(6.3 * 48000) : int(7.3 * 48000)], 48000, 440.0)
    assert p440_out > 0.04
    duck_out_db = _db_ratio(p1200_out, p1200_solo)
    assert -14.0 <= duck_out_db <= -10.0, f"Outro duck expected -12dB +/-2dB, got {duck_out_db:.2f} dB"

    # --- Positive 2: CONTINUOUS 16s BED (2 x 7.5s voice lines + 1.0s pause = 16.0s; short 3.0s looping bed @ 1000Hz) ---
    cfg_b = _make_cfg(tmp_path / "bed")
    bed_p = cfg_b.resolved_assets_dir / "bed_lofi.wav"
    _make_sine_wav(bed_p, 1000.0, 3.0, sr=48000, ch=2, amp=0.45)
    register_music_bed(cfg_b.db_path, "bed-1", bed_p, loop_start_ms=0, loop_end_ms=3000, crossfade_ms=200, is_vocal=False, approved=True, target_duck_db=-16.0)

    va_p = cfg_b.state_dir / "voice_cache/production/va.wav"
    vb_p = cfg_b.state_dir / "voice_cache/production/vb.wav"
    _make_sine_wav(va_p, 440.0, 7.5, sr=48000, ch=2, amp=0.45)
    _make_sine_wav(vb_p, 440.0, 7.5, sr=48000, ch=2, amp=0.45)
    m_after = cfg_b.music_dir / "m_after.wav"
    _make_sine_wav(m_after, 1500.0, 6.0, sr=48000, ch=2, amp=0.45)

    conn = connect_db(cfg_b.db_path)
    try:
        conn.execute(
            "INSERT INTO tracks (id, recording_key, work_key, rel_path, content_hash, bytes, mtime_ns, duration_samples_48k, title, artist, playable, updated_at) VALUES ('ma','ra','wa','m_after.wav',?,1000,1,?,'After','B',1,?)",
            (hashlib.sha256(m_after.read_bytes()).hexdigest(), 6 * SAMPLE_RATE_48K, now),
        )
        for idx_l, (ck, tk, rel, p) in enumerate([("cka", "tka", "voice_cache/production/va.wav", va_p), ("ckb", "tkb", "voice_cache/production/vb.wav", vb_p)], start=1):
            sh_l = compute_script_hash(f"台词{idx_l}")
            conn.execute(
                "INSERT INTO voice_takes (cache_key, take_id, script_hash, voice_version, model_settings_hash, wav_rel_path, duration_ms, peak_db, sample_rate, channels, publishable, purpose, approved_at, approved_by, created_at) VALUES (?,?,?,'v1','ms',?,7500,-3.0,48000,2,1,'production',?,'owner',?)",
                (ck, tk, sh_l, rel, now, now),
            )
            conn.execute("INSERT INTO tts_review_wavs VALUES (?,?,'runb')", (ck, hashlib.sha256(p.read_bytes()).hexdigest()))
        conn.execute("INSERT INTO tts_reviews VALUES ('runb','2026-12-31','r001','rsha','owner',?,'r1')", (now,))
        conn.execute(
            "INSERT INTO day_plans (service_date, revision, timezone, seed, input_hash, status, pool_id, speech_budget_sec, total_duration_samples_48k, created_at, updated_at) VALUES ('2026-12-31','r001','Asia/Shanghai','s','h','validated','default',60,?,?,?)",
            (22 * SAMPLE_RATE_48K, now, now),
        )
        conn.execute(
            "INSERT INTO plan_events (event_id, service_date, revision, seq, kind, daypart, title, start_sample, end_sample, direction_json) VALUES ('L-bed','2026-12-31','r001',1,'L','evening','L-bed',0,?,?)",
            (16 * SAMPLE_RATE_48K, json.dumps({"decision": "speak", "mixMode": "bed", "bedId": "bed-1", "requestedOverlapMs": 0})),
        )
        conn.execute(
            "INSERT INTO plan_events (event_id, service_date, revision, seq, kind, daypart, title, track_id, start_sample, end_sample) VALUES ('M-after','2026-12-31','r001',2,'M','evening','After','ma',?,?)",
            (16 * SAMPLE_RATE_48K, 22 * SAMPLE_RATE_48K),
        )
        conn.execute(
            "INSERT INTO plan_lines (line_id, service_date, revision, event_id, seq, display_text, tts_text, script_hash, take_id, voice_version, duration_ms, pause_after_ms, publishable, status) VALUES ('L-bed-01','2026-12-31','r001','L-bed',1,'台词1','台词1',?,'tka','v1',7500,1000,1,'voiced')",
            (compute_script_hash("台词1"),),
        )
        conn.execute(
            "INSERT INTO plan_lines (line_id, service_date, revision, event_id, seq, display_text, tts_text, script_hash, take_id, voice_version, duration_ms, pause_after_ms, publishable, status) VALUES ('L-bed-02','2026-12-31','r001','L-bed',2,'台词2','台词2',?,'tkb','v1',7500,0,1,'voiced')",
            (compute_script_hash("台词2"),),
        )
        conn.commit()
    finally:
        conn.close()

    res_b = render_plan_streaming_m4a(cfg_b, "2026-12-31", "r001", broadcast_tier="audition")
    mf_b = json.loads((res_b.media_path.parent / "manifest.json").read_text(encoding="utf-8"))
    # Bed MUST NOT be emitted as an 'M' music event!
    assert [e["id"] for e in mf_b["events"]] == ["L-bed", "M-after"]
    assert any(w["mode"] == "bed" and w["startMs"] == 0 and w["endMs"] == 16000 and w["bedId"] == "bed-1" for w in mf_b["mixWindows"])
    sb = _decode_m4a_mono_float(res_b.media_path)

    # Line 1 [2.0, 3.0), Inter-line Pause [7.7, 8.3), Line 2 [11.0, 12.0), After [17.5, 18.5)
    p440_l1 = _band_power(sb[int(2.0 * 48000) : int(3.0 * 48000)], 48000, 440.0)
    p1000_l1 = _band_power(sb[int(2.0 * 48000) : int(3.0 * 48000)], 48000, 1000.0)
    p440_pause = _band_power(sb[int(7.7 * 48000) : int(8.3 * 48000)], 48000, 440.0)
    p1000_pause = _band_power(sb[int(7.7 * 48000) : int(8.3 * 48000)], 48000, 1000.0)
    p440_l2 = _band_power(sb[int(11.0 * 48000) : int(12.0 * 48000)], 48000, 440.0)
    p1000_l2 = _band_power(sb[int(11.0 * 48000) : int(12.0 * 48000)], 48000, 1000.0)
    p1000_after = _band_power(sb[int(17.5 * 48000) : int(18.5 * 48000)], 48000, 1000.0)
    p1500_after = _band_power(sb[int(17.5 * 48000) : int(18.5 * 48000)], 48000, 1500.0)

    assert p440_l1 > 0.04 and p440_l2 > 0.04
    assert _db_ratio(p440_pause, p440_l1) <= -30.0  # voice silent during pause
    assert p1000_l1 > 0.005 and p1000_pause > 0.005 and p1000_l2 > 0.005
    # ZERO pumping during pause: bed level in pause stays within +/- 1.5 dB of line 1 & line 2!
    assert abs(_db_ratio(p1000_pause, p1000_l1)) <= 1.5
    assert abs(_db_ratio(p1000_pause, p1000_l2)) <= 1.5
    # ZERO residual bed tail after speech ends!
    assert p1500_after > 0.04
    assert _db_ratio(p1000_after, p1500_after) <= -35.0


def test_d4_safety_negatives_vocal_bed_missing_bed_and_hash_invalidation(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path / "neg")
    bed_p = cfg.resolved_assets_dir / "vbed.wav"
    _make_sine_wav(bed_p, 800.0, 2.0)

    # 1. Vocal bed CANNOT be approved!
    with pytest.raises(ValueError, match="is_vocal"):
        register_music_bed(cfg.db_path, "bad-vbed", bed_p, is_vocal=True, approved=True)

    # 2. Missing bed falls back cleanly to dry with audited clampOrFallbackReason='no_approved_bed'
    _, _m4a, mf = _seed_d2_case(
        tmp_path / "nobed",
        safe_intro_ms=0,
        l_direction={"decision": "speak", "mixMode": "bed", "requestedOverlapMs": 0},
    )
    l_md = next(d for d in mf["mixDecisions"] if d["eventId"] == "L1")
    assert l_md["requestedMode"] == "bed"
    assert l_md["appliedMode"] == "dry"
    assert l_md["clampOrFallbackReason"] == "no_approved_bed"

    # 3. Script promising active bed when none is approved MUST block (never silently downgrade!)
    with pytest.raises(PreflightBlockedError, match="no_approved_bed"):
        _seed_d2_case(
            tmp_path / "promise_bed",
            safe_intro_ms=0,
            l_direction={"decision": "speak", "mixMode": "bed", "promisesBedPlaying": True, "requestedOverlapMs": 0},
        )

    # 4. Track safety window: beat-1 vocal -> 0, unreviewed -> 0, content_hash mismatch -> rejected!
    now = "2026-12-31T00:00:00Z"
    conn = connect_db(cfg.db_path)
    try:
        conn.execute(
            "INSERT INTO tracks (id, recording_key, work_key, rel_path, content_hash, bytes, mtime_ns, duration_samples_48k, title, artist, playable, updated_at) VALUES ('tv','rv','wv','tv.wav','sha-v1',1000,1,?,'V','A',1,?)",
            (10 * SAMPLE_RATE_48K, now),
        )
        conn.commit()
    finally:
        conn.close()

    res_v = set_track_safety_window(cfg.db_path, "tv", safe_intro_ms=2500, first_vocal_ms=0, is_vocal=True, reviewed=True)
    assert res_v["safeIntroMs"] == 0  # beat-1 vocal protection!

    res_unrev = set_track_safety_window(cfg.db_path, "tv", safe_intro_ms=2500, is_vocal=False, reviewed=False)
    assert res_unrev["safeIntroMs"] == 0  # unreviewed -> 0!

    with pytest.raises(ValueError, match="content_hash mismatch"):
        set_track_safety_window(cfg.db_path, "tv", safe_intro_ms=2000, expected_content_hash="sha-v2")
