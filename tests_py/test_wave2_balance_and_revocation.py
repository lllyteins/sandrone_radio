from __future__ import annotations

import hashlib
import io
import json
import math
import struct
import subprocess
import wave
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from server.config import RadioConfig
from server.db import connect_db, init_db
from server.deepseek_editor import compute_script_hash
from server.production_mixer import (
    PreflightBlockedError,
    _decode_b_asset_pcm,
    preflight_production_plan,
    publish_revision,
    render_plan_streaming_m4a,
)
from server.scheduler import SAMPLE_RATE_48K
from server.tts_exchange import (
    approve_tts_takes_locally,
    export_tts_packages,
    import_tts_zip,
    revoke_tts_review,
)
from server.worker import worker_tick


def _make_sine_wav(path: Path, freq: float, duration_sec: float, sr: int = 48000, ch: int = 2, amp: float = 0.4) -> None:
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


def _sec_has_audio(pcm_s16le_stereo: bytes, sec_idx: int) -> bool:
    start = sec_idx * SAMPLE_RATE_48K * 4
    end = (sec_idx + 1) * SAMPLE_RATE_48K * 4
    chunk = pcm_s16le_stereo[start:end]
    vals = struct.unpack(f"<{len(chunk)//2}h", chunk)
    rms = math.sqrt(sum(v * v for v in vals) / max(1, len(vals))) / 32768.0
    return rms > 0.01


def test_w2_1_short_b_asset_loops_cleanly_and_non_looping_short_rejected(tmp_path: Path) -> None:
    short_rt = tmp_path / "room_tone.wav"
    _make_sine_wav(short_rt, 220.0, 1.0, sr=48000, ch=2, amp=0.2)

    pcm_6s = _decode_b_asset_pcm(short_rt, 6 * SAMPLE_RATE_48K, loop_if_short=True)
    assert len(pcm_6s) == 6 * SAMPLE_RATE_48K * 4
    per_sec = [_sec_has_audio(pcm_6s, i) for i in range(6)]
    assert per_sec == [True, True, True, True, True, True]

    with pytest.raises(ValueError, match="too short"):
        _decode_b_asset_pcm(short_rt, 6 * SAMPLE_RATE_48K, loop_if_short=False)


def test_w2_1_production_render_balances_36s_day_and_passes_strict_publish(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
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

    # Shorten service day bounds to 36s for real production E2E (preflight -> render -> strict publish)
    monkeypatch.setattr(
        "server.production_mixer.compute_service_day_bounds",
        lambda _d, _tz="Asia/Shanghai": (1767024000000, 1767024036000, 36 * SAMPLE_RATE_48K),
    )

    voice_rel = "voice_cache/production/ck-w2-v1.wav"
    voice_path = cfg.state_dir / voice_rel
    _make_sine_wav(voice_path, 440.0, 6.0, sr=24000, ch=1, amp=0.45)
    voice_sha = hashlib.sha256(voice_path.read_bytes()).hexdigest()

    t1_path = cfg.music_dir / "t1.wav"
    t2_path = cfg.music_dir / "t2.wav"
    t3_path = cfg.music_dir / "t3_backup.wav"
    _make_sine_wav(t1_path, 1200.0, 8.0, sr=48000, ch=2, amp=0.4)
    _make_sine_wav(t2_path, 880.0, 6.0, sr=48000, ch=2, amp=0.4)
    # Compliant 10s backup filler track (distinct recording/work/artist, allowed in evening) + 2s room_tone = exact 12s balance!
    _make_sine_wav(t3_path, 1040.0, 10.0, sr=48000, ch=2, amp=0.4)
    _make_sine_wav(assets_dir / "stinger_wood.wav", 660.0, 6.0, sr=48000, ch=2, amp=0.4)
    _make_sine_wav(assets_dir / "room_tone.wav", 200.0, 1.0, sr=48000, ch=2, amp=0.15)

    now = "2026-12-29T00:00:00Z"
    txt = "傍晚好，这是配平后的正式渲染测试。"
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
        conn.execute(
            "INSERT INTO tracks (id, recording_key, work_key, rel_path, content_hash, bytes, mtime_ns, duration_samples_48k, title, artist, playable, updated_at) VALUES ('t3','r3','w3','t3_backup.wav',?,1000,1,?,'T3 Backup','C',1,?)",
            (hashlib.sha256(t3_path.read_bytes()).hexdigest(), 10 * SAMPLE_RATE_48K, now),
        )
        conn.execute(
            "INSERT INTO pool_members (pool_id, track_id, weight, banned, favorite, allowed_dayparts_json, holiday_tags_json, mood, is_vocal, energy, source_work, intro_safe_ms, updated_at) VALUES ('default','t3',1.0,0,0,'[]','[]','calm',0,0.4,'',0,?)",
            (now,),
        )
        conn.execute(
            "INSERT INTO voice_takes (cache_key, take_id, script_hash, voice_version, model_settings_hash, wav_rel_path, duration_ms, peak_db, sample_rate, channels, publishable, purpose, approved_at, approved_by, created_at) VALUES ('ck-w2-v1','tk-w2-v1',?,'v1','ms',?,6000,-3.0,24000,1,1,'production',?,'owner',?)",
            (sh, voice_rel, now, now),
        )
        conn.execute("INSERT INTO tts_reviews VALUES ('run-w2', '2026-12-30', 'r001', 'rsha', 'owner', ?, 'r1')", (now,))
        conn.execute("INSERT INTO tts_review_wavs VALUES ('ck-w2-v1', ?, 'run-w2')", (voice_sha,))
        conn.execute(
            "INSERT INTO day_plans (service_date, revision, timezone, seed, input_hash, status, pool_id, speech_budget_sec, total_duration_samples_48k, created_at, updated_at) VALUES ('2026-12-30','r001','Asia/Shanghai','s','h','validated','default',60,?,?,?)",
            (36 * SAMPLE_RATE_48K, now, now),
        )
        for eid, seq, kind, title, tid, s0, s1, ov, dj in [
            ("L-empty", 1, "L", "留白", None, 0, 10 * SAMPLE_RATE_48K, 0, json.dumps({"decision": "music_only"})),
            ("L-spoken", 2, "L", "口播", None, 10 * SAMPLE_RATE_48K, 16 * SAMPLE_RATE_48K, 0, json.dumps({"decision": "speak", "requestedOverlapMs": 2000})),
            ("M-1", 3, "M", "T1", "t1", 16 * SAMPLE_RATE_48K, 24 * SAMPLE_RATE_48K, 2000, "{}"),
            ("M-2", 4, "M", "T2", "t2", 24 * SAMPLE_RATE_48K, 30 * SAMPLE_RATE_48K, 0, "{}"),
            ("B-1", 5, "B", "台标", None, 30 * SAMPLE_RATE_48K, 36 * SAMPLE_RATE_48K, 0, json.dumps({"stinger": "wood"})),
        ]:
            conn.execute(
                "INSERT INTO plan_events (event_id, service_date, revision, seq, kind, daypart, title, track_id, start_sample, end_sample, overlap_intro_ms, direction_json) VALUES (?,'2026-12-30','r001',?,?,'evening',?,?,?,?,?,?)",
                (eid, seq, kind, title, tid, s0, s1, ov, dj),
            )
        conn.execute(
            "INSERT INTO plan_lines (line_id, service_date, revision, event_id, seq, display_text, tts_text, script_hash, take_id, voice_version, duration_ms, publishable, status) VALUES ('L-spoken-01','2026-12-30','r001','L-spoken',1,?,?,?,'tk-w2-v1','v1',6000,1,'voiced')",
            (txt, txt, sh),
        )
        conn.commit()
    finally:
        conn.close()

    pf = preflight_production_plan(cfg, "2026-12-30", "r001")
    assert pf.ok is True, pf.reasons

    res = render_plan_streaming_m4a(cfg, "2026-12-30", "r001")
    assert abs(res.duration_ms - 36000) <= 250

    pub = publish_revision(cfg, "2026-12-30", "r001", strict_production_qc=True)
    assert pub["serviceDate"] == "2026-12-30"
    assert pub["revision"] == "r001"


def test_w2_2_cross_day_revocation_invalidates_ready_d2_blocks_publish_and_allows_reapproval(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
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
    init_db(cfg.db_path)

    monkeypatch.setattr(
        "server.production_mixer.compute_service_day_bounds",
        lambda _d, _tz="Asia/Shanghai": (1767024000000, 1767024010000, 10 * SAMPLE_RATE_48K),
    )

    text = "跨日复用的问候语，持续十秒。"
    s_hash = compute_script_hash(text)
    now = "2026-12-29T00:00:00Z"

    def _seed_day(day: str, lid: str) -> None:
        conn = connect_db(cfg.db_path)
        try:
            conn.execute(
                "INSERT INTO day_plans (service_date, revision, timezone, seed, input_hash, status, pool_id, speech_budget_sec, total_duration_samples_48k, created_at, updated_at) VALUES (?,'r001','Asia/Shanghai','s','h','scripted','default',10,?,?,?)",
                (day, 10 * SAMPLE_RATE_48K, now, now),
            )
            conn.execute(
                "INSERT INTO plan_events (event_id, service_date, revision, seq, kind, daypart, title, start_sample, end_sample) VALUES (?,?,'r001',1,'L','evening','问候',0,?)",
                (f"ev-{day}", day, 10 * SAMPLE_RATE_48K),
            )
            conn.execute(
                "INSERT INTO plan_lines (line_id, service_date, revision, event_id, seq, display_text, tts_text, script_hash, status, publishable) VALUES (?,?,'r001',?,1,?,?,?,'pending_voice',0)",
                (lid, day, f"ev-{day}", text, text, s_hash),
            )
            conn.commit()
        finally:
            conn.close()

    _seed_day("2026-12-30", "L-D1")
    _seed_day("2026-12-31", "L-D2")

    # Export D1, import 10s 440Hz WAV as candidate, then locally approve D1
    exp1 = export_tts_packages(cfg.db_path, cfg.exchange_dir, "2026-12-30", "r001", voice_version="v1", reference_id="ref1", purpose="production")
    wav_tmp = tmp_path / "voice10s.wav"
    _make_sine_wav(wav_tmp, 440.0, 10.0, sr=24000, ch=1, amp=0.45)
    zpath = cfg.work_dir / "d1.zip"
    import zipfile
    with zipfile.ZipFile(zpath, "w") as zf:
        zf.writestr("1.wav", wav_tmp.read_bytes())
        zf.writestr("cues.json", json.dumps({"seed": 713, "sampleRate": 24000, "publishable": True, "voice": "v1", "referenceId": "ref1", "cues": [{"id": "L-D1", "file": "1.wav", "ttsText": text}]}))
    import_tts_zip(cfg.db_path, cfg.exchange_dir, cfg.state_dir, exp1.packs[0].job_id, zpath, require_publishable=False)

    conn = connect_db(cfg.db_path)
    try:
        ck = conn.execute("SELECT cache_key FROM voice_takes").fetchone()["cache_key"]
    finally:
        conn.close()

    approve_tts_takes_locally(cfg.db_path, cfg.state_dir, "run-d1", "2026-12-30", "r001", [ck], reviewer="owner")

    # D2 reuses approved cache -> validated -> render to ready!
    exp2 = export_tts_packages(cfg.db_path, cfg.exchange_dir, "2026-12-31", "r001", voice_version="v1", reference_id="ref1", purpose="production")
    assert exp2.reused_from_cache == 1
    render_plan_streaming_m4a(cfg, "2026-12-31", "r001")

    # Revoke D1 WITHOUT deleting D2 artifact dir first -> verify BOTH status downgrade AND publish_revision rejection!
    rev_res = revoke_tts_review(cfg.db_path, "run-d1", revoked_by="owner", reason="re-record")
    assert any(p["serviceDate"] == "2026-12-31" for p in rev_res["invalidatedPlans"])

    conn = connect_db(cfg.db_path)
    try:
        st_d2 = conn.execute("SELECT status FROM day_plans WHERE service_date='2026-12-31'").fetchone()["status"]
        assert st_d2 == "awaiting_voice"
    finally:
        conn.close()

    # Worker at 22:05 MUST NOT publish revoked D2
    tz = ZoneInfo("Asia/Shanghai")
    w_out = worker_tick(cfg, now_local=datetime(2026, 12, 30, 22, 5, tzinfo=tz), target_date="2026-12-31", revision="r001")
    assert not any(a.startswith("published:") for a in w_out["actions"])

    # Even if someone forced D2 status back to 'ready', publish_revision MUST reject via voiceDependencies check!
    conn = connect_db(cfg.db_path)
    try:
        conn.execute("UPDATE day_plans SET status = 'ready' WHERE service_date='2026-12-31'")
        conn.commit()
    finally:
        conn.close()
    with pytest.raises(PreflightBlockedError, match="failed approval re-check"):
        publish_revision(cfg, "2026-12-31", "r001", strict_production_qc=True)

    # Re-approving under a fresh run_id works cleanly without getting stuck!
    conn = connect_db(cfg.db_path)
    try:
        conn.execute("UPDATE day_plans SET status = 'awaiting_voice' WHERE service_date='2026-12-31'")
        conn.commit()
    finally:
        conn.close()
    reapp = approve_tts_takes_locally(cfg.db_path, cfg.state_dir, "run-d1-v2", "2026-12-30", "r001", [ck], reviewer="owner")
    assert reapp["approvedCount"] == 1
    exp2_again = export_tts_packages(cfg.db_path, cfg.exchange_dir, "2026-12-31", "r001", voice_version="v1", reference_id="ref1", purpose="production")
    assert exp2_again.reused_from_cache == 1
