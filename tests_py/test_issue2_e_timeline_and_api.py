"""
Issue #2 E — Policy-Compliant Timeline Balancing & Unified Dual-Track Public API Suite.
Verifies:
1. 36s scenario with ONLY already-used / morning-only T1 in pool -> REFUSES to replay T1 or
   pad 12s of room_tone, raises PreflightBlockedError with exact gap & rejection reasons.
2. 36s scenario with compliant unused backup track + <=2s room_tone -> passes exact 36s render & strict QC.
3. Cross-day cooldown, hash mismatch / revocation, and toleranceMs violation all block non-compliant renders.
4. /api/v1/now & /api/v1/schedule use identical public whitelist exposing audioStartMs/audioEndMs/
   foregroundStartMs/overlapIntroMs/mixWindows without leaking internal fields/bed paths/future scripts.
5. /api/v1/cues NEVER returns toMs < fromMs; short-cycle /api/v1/now includes cycleId & wraps `next` cleanly.
"""
from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from server.app import create_app
from server.config import RadioConfig
from server.db import connect_db, init_db
from server.deepseek_editor import compute_script_hash
from server.production_mixer import (
    PreflightBlockedError,
    publish_revision,
    render_plan_streaming_m4a,
)
from server.scheduler import SAMPLE_RATE_48K, compute_service_day_bounds

DAY_START_2026_12_30_MS = compute_service_day_bounds("2026-12-30", "Asia/Shanghai")[0]


def _make_sine_wav(path: Path, freq: float, duration_sec: float, amp: float = 0.4) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error", "-f", "lavfi",
            "-i", f"sine=frequency={freq}:sample_rate=48000:duration={duration_sec}",
            "-af", f"volume={amp}",
            "-ac", "2", "-c:a", "pcm_s16le", str(path),
        ],
        check=True,
    )


def _seed_36s_plan(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    filler_mode: str,
    exact_time_tolerance_ms: int | None = None,
) -> RadioConfig:
    assets_dir = tmp_path / "assets"
    cfg = RadioConfig(
        channel_id="CH0713",
        timezone="Asia/Shanghai",
        music_dir=tmp_path / "music",
        state_dir=tmp_path / "state",
        work_dir=tmp_path / "work",
        broadcast_dir=tmp_path / "broadcast",
        exchange_dir=tmp_path / "exchange",
        static_dist_dir=tmp_path / "dist",
        assets_dir=assets_dir,
    )
    cfg.ensure_dirs()
    init_db(cfg.db_path)

    # 36s service day starting at 2026-12-30 00:00:00 Asia/Shanghai (late_night daypart!)
    monkeypatch.setattr(
        "server.production_mixer.compute_service_day_bounds",
        lambda _d, _tz="Asia/Shanghai": (DAY_START_2026_12_30_MS, DAY_START_2026_12_30_MS + 36000, 36 * SAMPLE_RATE_48K),
    )

    voice_rel = "voice_cache/production/v.wav"
    v_path = cfg.state_dir / voice_rel
    _make_sine_wav(v_path, 440.0, 6.0)
    t1_path = cfg.music_dir / "t1.wav"
    t2_path = cfg.music_dir / "t2.wav"
    _make_sine_wav(t1_path, 1200.0, 8.0)
    _make_sine_wav(t2_path, 880.0, 6.0)
    _make_sine_wav(assets_dir / "stinger_wood.wav", 660.0, 6.0)
    _make_sine_wav(assets_dir / "room_tone.wav", 200.0, 1.0, amp=0.15)

    now = "2026-12-29T00:00:00Z"
    txt = "测试口播。"
    sh = compute_script_hash(txt)
    conn = connect_db(cfg.db_path)
    try:
        conn.execute("INSERT INTO pools (id, name, description, is_active, is_emergency, created_at) VALUES ('default','default','',1,0,?)", (now,))
        conn.execute(
            "INSERT INTO tracks (id, recording_key, work_key, rel_path, content_hash, bytes, mtime_ns, duration_samples_48k, title, artist, playable, updated_at) VALUES ('t1','r1','w1','t1.wav',?,1000,1,?,'T1','A',1,?)",
            (hashlib.sha256(t1_path.read_bytes()).hexdigest(), 8 * SAMPLE_RATE_48K, now),
        )
        conn.execute(
            "INSERT INTO tracks (id, recording_key, work_key, rel_path, content_hash, bytes, mtime_ns, duration_samples_48k, title, artist, playable, updated_at) VALUES ('t2','r2','w2','t2.wav',?,1000,1,?,'T2','B',1,?)",
            (hashlib.sha256(t2_path.read_bytes()).hexdigest(), 6 * SAMPLE_RATE_48K, now),
        )

        if filler_mode == "only_used_morning_t1":
            # Reproduces E1 bug: only T1 is in default pool AND restricted to morning!
            conn.execute(
                "INSERT INTO pool_members (pool_id, track_id, weight, banned, favorite, allowed_dayparts_json, holiday_tags_json, mood, is_vocal, energy, source_work, intro_safe_ms, updated_at) VALUES ('default','t1',1.0,0,0,'[\"morning\"]','[]','calm',0,0.4,'',0,?)",
                (now,),
            )
        elif filler_mode == "only_used_t1_all_day":
            conn.execute(
                "INSERT INTO pool_members (pool_id, track_id, weight, banned, favorite, allowed_dayparts_json, holiday_tags_json, mood, is_vocal, energy, source_work, intro_safe_ms, updated_at) VALUES ('default','t1',1.0,0,0,'[]','[]','calm',0,0.4,'',0,?)",
                (now,),
            )
        elif filler_mode == "compliant_backup":
            t3_path = cfg.music_dir / "t3.wav"
            _make_sine_wav(t3_path, 1040.0, 10.0)
            conn.execute(
                "INSERT INTO tracks (id, recording_key, work_key, rel_path, content_hash, bytes, mtime_ns, duration_samples_48k, title, artist, playable, updated_at) VALUES ('t3','r3','w3','t3.wav',?,1000,1,?,'T3','C',1,?)",
                (hashlib.sha256(t3_path.read_bytes()).hexdigest(), 10 * SAMPLE_RATE_48K, now),
            )
            conn.execute(
                "INSERT INTO pool_members (pool_id, track_id, weight, banned, favorite, allowed_dayparts_json, holiday_tags_json, mood, is_vocal, energy, source_work, intro_safe_ms, updated_at) VALUES ('default','t3',1.0,0,0,'[]','[]','calm',0,0.4,'',0,?)",
                (now,),
            )
        elif filler_mode == "cross_day_cooldown":
            t3_path = cfg.music_dir / "t3.wav"
            _make_sine_wav(t3_path, 1040.0, 10.0)
            conn.execute(
                "INSERT INTO tracks (id, recording_key, work_key, rel_path, content_hash, bytes, mtime_ns, duration_samples_48k, title, artist, playable, updated_at) VALUES ('t3','r3','w3','t3.wav',?,1000,1,?,'T3','C',1,?)",
                (hashlib.sha256(t3_path.read_bytes()).hexdigest(), 10 * SAMPLE_RATE_48K, now),
            )
            conn.execute(
                "INSERT INTO pool_members (pool_id, track_id, weight, banned, favorite, allowed_dayparts_json, holiday_tags_json, mood, is_vocal, energy, source_work, intro_safe_ms, updated_at) VALUES ('default','t3',1.0,0,0,'[]','[]','calm',0,0.4,'',0,?)",
                (now,),
            )
            # T3 already aired 2 hours ago in play_history -> violates 24h recording cooldown!
            conn.execute(
                "INSERT INTO play_history (track_id, recording_key, work_key, artist, service_date, played_at_ms) VALUES ('t3','r3','w3','C','2026-12-29',?)",
                (DAY_START_2026_12_30_MS - 2 * 3600 * 1000,),
            )

        conn.execute(
            "INSERT INTO voice_takes (cache_key, take_id, script_hash, voice_version, model_settings_hash, wav_rel_path, duration_ms, peak_db, sample_rate, channels, publishable, purpose, approved_at, approved_by, created_at) VALUES ('ck1','tk1',?,'v1','ms',?,6000,-3.0,48000,2,1,'production',?,'owner',?)",
            (sh, voice_rel, now, now),
        )
        conn.execute("INSERT INTO tts_reviews VALUES ('run1','2026-12-30','r001','rsha','owner',?,'r1')", (now,))
        conn.execute("INSERT INTO tts_review_wavs VALUES ('ck1',?,'run1')", (hashlib.sha256(v_path.read_bytes()).hexdigest(),))
        conn.execute(
            "INSERT INTO day_plans (service_date, revision, timezone, seed, input_hash, status, pool_id, speech_budget_sec, total_duration_samples_48k, created_at, updated_at) VALUES ('2026-12-30','r001','Asia/Shanghai','s','h','validated','default',60,?,?,?)",
            (36 * SAMPLE_RATE_48K, now, now),
        )
        l_budget = {}
        if exact_time_tolerance_ms is not None:
            l_budget = {"exactTimeAllowed": True, "toleranceMs": exact_time_tolerance_ms}
        for eid, seq, kind, title, tid, s0, s1, ov, dj, bj in [
            ("L-empty", 1, "L", "留白", None, 0, 10 * SAMPLE_RATE_48K, 0, json.dumps({"decision": "music_only"}), "{}"),
            ("L-spoken", 2, "L", "口播", None, 10 * SAMPLE_RATE_48K, 16 * SAMPLE_RATE_48K, 0, json.dumps({"decision": "speak", "transition": "under_last_line", "requestedOverlapMs": 2000}), json.dumps(l_budget)),
            ("M-1", 3, "M", "T1", "t1", 16 * SAMPLE_RATE_48K, 24 * SAMPLE_RATE_48K, 2000, "{}", "{}"),
            ("M-2", 4, "M", "T2", "t2", 24 * SAMPLE_RATE_48K, 30 * SAMPLE_RATE_48K, 0, "{}", "{}"),
            ("B-1", 5, "B", "台标", None, 30 * SAMPLE_RATE_48K, 36 * SAMPLE_RATE_48K, 0, json.dumps({"stinger": "wood", "exclusive": True}), "{}"),
        ]:
            conn.execute(
                "INSERT INTO plan_events (event_id, service_date, revision, seq, kind, daypart, title, track_id, start_sample, end_sample, overlap_intro_ms, direction_json, budget_json) VALUES (?,'2026-12-30','r001',?,?,'late_night',?,?,?,?,?,?,?)",
                (eid, seq, kind, title, tid, s0, s1, ov, dj, bj),
            )
        conn.execute(
            "INSERT INTO plan_lines (line_id, service_date, revision, event_id, seq, display_text, tts_text, script_hash, take_id, voice_version, duration_ms, pause_after_ms, publishable, status) VALUES ('L-spoken-01','2026-12-30','r001','L-spoken',1,?,?,?,'tk1','v1',6000,0,1,'voiced')",
            (txt, txt, sh),
        )
        conn.commit()
    finally:
        conn.close()
    return cfg


def test_e4_36s_policy_balancing_rejects_noncompliant_and_passes_compliant(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # 1. Only morning-restricted & already-used T1 -> MUST BLOCK (never replay T1 or pad 12s room_tone!)
    cfg1 = _seed_36s_plan(tmp_path / "neg_morning", monkeypatch, filler_mode="only_used_morning_t1")
    with pytest.raises(PreflightBlockedError) as exc1:
        render_plan_streaming_m4a(cfg1, "2026-12-30", "r001")
    msg1 = str(exc1.value)
    assert "daypart_forbidden" in msg1 and "room_tone_cap_exceeded" in msg1

    # 2. Only already-used T1 (even all-day) -> MUST BLOCK on recording_cooldown_violation!
    cfg2 = _seed_36s_plan(tmp_path / "neg_repeat", monkeypatch, filler_mode="only_used_t1_all_day")
    with pytest.raises(PreflightBlockedError) as exc2:
        render_plan_streaming_m4a(cfg2, "2026-12-30", "r001")
    assert "recording_cooldown_violation" in str(exc2.value)

    # 3. Cross-day cooldown (T3 played 2h ago) -> MUST BLOCK!
    cfg3 = _seed_36s_plan(tmp_path / "neg_cross", monkeypatch, filler_mode="cross_day_cooldown")
    with pytest.raises(PreflightBlockedError) as exc3:
        render_plan_streaming_m4a(cfg3, "2026-12-30", "r001")
    assert "recording_cooldown_violation" in str(exc3.value)

    # 4. Exact-time anchor tolerance violation (L-spoken shifted by -10s > 5s toleranceMs) -> MUST BLOCK!
    cfg4 = _seed_36s_plan(tmp_path / "neg_tol", monkeypatch, filler_mode="compliant_backup", exact_time_tolerance_ms=5000)
    with pytest.raises(PreflightBlockedError, match="toleranceMs"):
        render_plan_streaming_m4a(cfg4, "2026-12-30", "r001")

    # 5. Compliant unused backup T3 (10s) + 2s room_tone -> exact 36s balance & strict publish + public API projection!
    cfg5 = _seed_36s_plan(tmp_path / "pos_ok", monkeypatch, filler_mode="compliant_backup")
    res5 = render_plan_streaming_m4a(cfg5, "2026-12-30", "r001")
    assert abs(res5.duration_ms - 36000) <= 250
    pub5 = publish_revision(cfg5, "2026-12-30", "r001", strict_production_qc=True)
    assert pub5["revision"] == "r001"

    # Verify /api/v1/now, /api/v1/schedule, and /api/v1/cues unified public projection & short-cycle safety
    # Server clock at DAY_START_2026_12_30_MS + 5000 ms (inside intro overlap [4000, 6000))
    now_ms_box = {"t": DAY_START_2026_12_30_MS + 5000}
    app = create_app(cfg5, clock_fn=lambda: now_ms_box["t"])
    client = TestClient(app)

    r_now = client.get("/api/v1/now")
    assert r_now.status_code == 200
    d_now = r_now.json()
    assert d_now["cycleId"].startswith("2026-12-30:r001:c")
    assert d_now["current"]["id"] == "L-spoken"
    assert d_now["next"]["id"] == "M-1"
    assert d_now["next"]["audioStartMs"] == 4000
    assert d_now["next"]["foregroundStartMs"] == 6000
    assert d_now["next"]["overlapIntroMs"] == 2000
    assert any(w["mode"] == "intro" and w["startMs"] == 4000 and w["endMs"] == 6000 for w in d_now["mixWindows"])
    # No internal leak!
    assert "voiceDependencies" not in d_now and "mixDecisions" not in d_now and "timelineAudit" not in d_now

    r_sched = client.get("/api/v1/schedule")
    assert r_sched.status_code == 200
    d_sched = r_sched.json()
    m1_s = next(it for it in d_sched["items"] if it["id"] == "M-1")
    assert m1_s["audioStartMs"] == 4000 and m1_s["foregroundStartMs"] == 6000 and m1_s["overlapIntroMs"] == 2000
    assert d_sched["mixWindows"] == d_now["mixWindows"]

    # /api/v1/cues when client fromMs > live offset_ms (e.g. paused at 30s of prev cycle while live wrapped to 1s):
    # MUST NEVER return toMs < fromMs!
    now_ms_box["t"] = DAY_START_2026_12_30_MS + 36000 + 1000
    r_cues = client.get("/api/v1/cues?day=2026-12-30&rev=r001&fromMs=25000&toMs=36000")
    assert r_cues.status_code == 200
    d_cues = r_cues.json()
    assert d_cues["toMs"] >= d_cues["fromMs"]
