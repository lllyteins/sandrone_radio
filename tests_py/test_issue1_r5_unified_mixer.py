from __future__ import annotations

import hashlib
import json
import math
import struct
import subprocess
from pathlib import Path

import pytest

from server.config import RadioConfig
from server.db import connect_db, init_db
from server.deepseek_editor import compute_script_hash
from server.production_mixer import (
    build_and_publish_evergreen,
    detect_unexpected_silences,
    preflight_production_plan,
    render_plan_streaming_m4a,
)
from server.scheduler import SAMPLE_RATE_48K


def _make_sine_wav(path: Path, freq: float, duration_sec: float, sr: int = 48000, ch: int = 2, amp: float = 0.45) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        "ffmpeg",
        "-y",
        "-v",
        "error",
        "-f",
        "lavfi",
        "-i",
        f"sine=frequency={freq}:sample_rate={sr}:duration={duration_sec}",
        "-af",
        f"volume={amp}",
        "-ac",
        str(ch),
        "-c:a",
        "pcm_s16le",
        str(path),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True)
    assert res.returncode == 0, res.stderr


def _band_power(samples: list[float], sr: int, freq: float) -> float:
    n = len(samples)
    if n == 0:
        return 0.0
    w = 2.0 * math.pi * freq / sr
    cos_w = math.cos(w)
    sin_w = math.sin(w)
    re_acc = 0.0
    im_acc = 0.0
    # Use trigonometric recurrence for speed
    c, s = 1.0, 0.0
    for x in samples:
        re_acc += x * c
        im_acc += x * s
        c, s = c * cos_w - s * sin_w, s * cos_w + c * sin_w
    return math.sqrt(re_acc * re_acc + im_acc * im_acc) / n


def _decode_m4a_mono_float(path: Path) -> list[float]:
    res = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(path), "-ar", "48000", "-ac", "1", "-f", "s16le", "-"],
        capture_output=True,
        check=True,
    )
    n = len(res.stdout) // 2
    vals = struct.unpack(f"<{n}h", res.stdout)
    return [v / 32768.0 for v in vals]


def test_r5_unified_48k_mixer_omits_music_only_mixes_overlap_and_b_asset_with_zero_silences(tmp_path: Path) -> None:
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

    # Create distinguishable-frequency test assets:
    # - Voice: 440 Hz (6s, 24kHz mono)
    # - Track 1 (overlap-safe intro): 1200 Hz (8s, 48kHz stereo)
    # - Track 2 (vocal-first, overlap=0): 880 Hz (6s, 48kHz stereo)
    # - B stinger ("wood"): 660 Hz (6s, 48kHz stereo)
    voice_rel = "voice_cache/production/ck-r5-voice.wav"
    voice_path = cfg.state_dir / voice_rel
    _make_sine_wav(voice_path, 440.0, 6.0, sr=24000, ch=1, amp=0.5)
    voice_sha = hashlib.sha256(voice_path.read_bytes()).hexdigest()

    t1_path = cfg.music_dir / "t1_intro_safe.wav"
    t2_path = cfg.music_dir / "t2_vocal_first.wav"
    _make_sine_wav(t1_path, 1200.0, 8.0, sr=48000, ch=2, amp=0.45)
    _make_sine_wav(t2_path, 880.0, 6.0, sr=48000, ch=2, amp=0.45)

    b_path = assets_dir / "stinger_wood.wav"
    _make_sine_wav(b_path, 660.0, 6.0, sr=48000, ch=2, amp=0.45)

    now = "2026-12-29T00:00:00Z"
    line_text = "傍晚好，这首的前奏可以先轻轻进来。"
    s_hash = compute_script_hash(line_text)
    t1_sha = hashlib.sha256(t1_path.read_bytes()).hexdigest()
    t2_sha = hashlib.sha256(t2_path.read_bytes()).hexdigest()

    conn = connect_db(cfg.db_path)
    try:
        conn.execute(
            """
            INSERT INTO tracks (id, recording_key, work_key, rel_path, content_hash, bytes, mtime_ns,
                duration_samples_48k, title, artist, playable, updated_at)
            VALUES ('t1', 'rk1', 'wk1', 't1_intro_safe.wav', ?, 1000, 1, ?, 'Intro Safe', 'A', 1, ?)
            """,
            (t1_sha, 8 * SAMPLE_RATE_48K, now),
        )
        conn.execute(
            """
            INSERT INTO tracks (id, recording_key, work_key, rel_path, content_hash, bytes, mtime_ns,
                duration_samples_48k, title, artist, playable, updated_at)
            VALUES ('t2', 'rk2', 'wk2', 't2_vocal_first.wav', ?, 1000, 1, ?, 'Vocal First', 'B', 1, ?)
            """,
            (t2_sha, 6 * SAMPLE_RATE_48K, now),
        )
        conn.execute(
            """
            INSERT INTO voice_takes (cache_key, take_id, script_hash, voice_version, model_settings_hash,
                wav_rel_path, duration_ms, peak_db, sample_rate, channels, publishable, purpose, approved_at, approved_by, created_at)
            VALUES ('ck-r5-voice', 'tk-r5-voice', ?, 'v1', 'ms', ?, 6000, -3.0, 24000, 1, 1, 'production', ?, 'owner', ?)
            """,
            (s_hash, voice_rel, now, now),
        )
        conn.execute(
            "INSERT INTO tts_reviews VALUES ('run-r5', '2026-12-30', 'r001', 'rsha', 'owner', ?, 'rights-1')",
            (now,),
        )
        conn.execute(
            "INSERT INTO tts_review_wavs VALUES ('ck-r5-voice', ?, 'run-r5')",
            (voice_sha,),
        )
        # Nominal plan: L_empty(10s) -> L_spoken(6s) -> M1(8s, overlap=2000ms) -> M2(6s, overlap=0) -> B_wood(6s)
        conn.execute(
            """
            INSERT INTO day_plans (service_date, revision, timezone, seed, input_hash, status, pool_id, speech_budget_sec, total_duration_samples_48k, created_at, updated_at)
            VALUES ('2026-12-30', 'r001', 'Asia/Shanghai', 's', 'h', 'validated', 'default', 60, ?, ?, ?)
            """,
            (36 * SAMPLE_RATE_48K, now, now),
        )
        events = [
            ("L-empty", 1, "L", "空白槽", None, 0, 10 * SAMPLE_RATE_48K, 0, json.dumps({"decision": "music_only"})),
            ("L-spoken", 2, "L", "开场口播", None, 10 * SAMPLE_RATE_48K, 16 * SAMPLE_RATE_48K, 0, json.dumps({"decision": "speak", "requestedOverlapMs": 2000})),
            ("M-1", 3, "M", "Intro Safe", "t1", 16 * SAMPLE_RATE_48K, 24 * SAMPLE_RATE_48K, 2000, "{}"),
            ("M-2", 4, "M", "Vocal First", "t2", 24 * SAMPLE_RATE_48K, 30 * SAMPLE_RATE_48K, 0, "{}"),
            ("B-1", 5, "B", "整点台标", None, 30 * SAMPLE_RATE_48K, 36 * SAMPLE_RATE_48K, 0, json.dumps({"stinger": "wood"})),
        ]
        for eid, seq, kind, title, tid, s0, s1, ov, djson in events:
            conn.execute(
                """
                INSERT INTO plan_events (event_id, service_date, revision, seq, kind, daypart, title, track_id, start_sample, end_sample, overlap_intro_ms, direction_json)
                VALUES (?, '2026-12-30', 'r001', ?, ?, 'evening', ?, ?, ?, ?, ?, ?)
                """,
                (eid, seq, kind, title, tid, s0, s1, ov, djson),
            )
        conn.execute(
            """
            INSERT INTO plan_lines (line_id, service_date, revision, event_id, seq, display_text, tts_text, script_hash, take_id, voice_version, duration_ms, publishable, status)
            VALUES ('L-spoken-01', '2026-12-30', 'r001', 'L-spoken', 1, ?, ?, ?, 'tk-r5-voice', 'v1', 6000, 1, 'voiced')
            """,
            (line_text, line_text, s_hash),
        )
        conn.commit()
    finally:
        conn.close()

    # 1. Preflight resolves stinger:"wood" from assets_dir automatically
    pf = preflight_production_plan(cfg, "2026-12-30", "r001", allow_short_test=True)
    assert pf.ok is True, pf.reasons

    # 2. Render via unified 48k streaming mixer
    res = render_plan_streaming_m4a(
        cfg,
        "2026-12-30",
        "r001",
        broadcast_tier="audition",
    )
    assert res.media_path.is_file()

    # 3. Strict silence QC (-55 dB / 2.5 s) on decoded AAC -> ZERO unexpected silences!
    silences = detect_unexpected_silences(res.media_path, noise_db=-55.0, min_duration_sec=2.5)
    assert silences == [], f"Unexpected silences found in decoded AAC: {silences}"

    # 4. Verify manifest timeline: L-empty omitted, M-1 has audioStartMs < foregroundStartMs
    manifest = json.loads((res.media_path.parent / "manifest.json").read_text(encoding="utf-8"))
    ev_ids = [e["id"] for e in manifest["events"]]
    assert "L-empty" not in ev_ids
    assert ev_ids == ["L-spoken", "M-1", "M-2", "B-1"]
    m1 = next(e for e in manifest["events"] if e["id"] == "M-1")
    assert m1["overlapIntroMs"] == 2000
    assert m1["audioStartMs"] == 4000
    assert m1["foregroundStartMs"] == 6000

    # 5. Decode final AAC and assert dual-band overlap (440 Hz + 1200 Hz) AND B-asset 660 Hz energy!
    samples = _decode_m4a_mono_float(res.media_path)
    # Overlap window [4.5s, 5.5s): both 440Hz (voice) and 1200Hz (ducked music intro) must be present!
    ov_slice = samples[int(4.5 * 48000) : int(5.5 * 48000)]
    assert _band_power(ov_slice, 48000, 440.0) > 0.05
    assert _band_power(ov_slice, 48000, 1200.0) > 0.015

    # B stinger window (last 4s of the 24s compiled output: 6s + 6s + 6s + 6s = 24s -> [19s, 23s)): 660Hz must be strong!
    b_slice = samples[int(19.0 * 48000) : int(23.0 * 48000)]
    assert _band_power(b_slice, 48000, 660.0) > 0.05


def test_r5_evergreen_refuses_demo_fallback_when_no_approved_asset_exists(tmp_path: Path) -> None:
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

    with pytest.raises(FileNotFoundError, match="refusing to substitute 90s demo"):
        build_and_publish_evergreen(cfg)
