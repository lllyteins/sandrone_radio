from __future__ import annotations

import hashlib
import json
import math
import shutil
import struct
import subprocess
import wave
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from .config import RadioConfig
from .db import db_session, init_db
from .scanner import measure_loudness, probe_audio, sha256_file
from .synth_test_audio import (
    SAMPLE_RATE,
    ensure_demo_source_assets,
    generate_voice_cadence_clip,
)

# Exact 90-second 《第四只茶杯》 captions (ms)
DEMO_90S_CAPTIONS = [
    {"id": "D-L03-01", "eventId": "ev-l03", "startMs": 6220, "spokenEndMs": 7098, "hideMs": 7638, "text": "先别调。"},
    {"id": "D-L03-02", "eventId": "ev-l03", "startMs": 7780, "spokenEndMs": 9854, "hideMs": 10394, "text": "那点儿杂音是我这里的。"},
    {"id": "D-L03-03", "eventId": "ev-l03", "startMs": 11280, "spokenEndMs": 13793, "hideMs": 14333, "text": "……法洁欧，把柜门打开。"},
    {"id": "D-P01-01", "eventId": "ev-p01", "startMs": 15520, "spokenEndMs": 18587, "hideMs": 19127, "text": "这排杯子，按杯口的厚度排。"},
    {"id": "D-P01-02", "eventId": "ev-p01", "startMs": 20490, "spokenEndMs": 23247, "hideMs": 23787, "text": "对，最薄的那只放在最后。"},
    {"id": "D-P01-03", "eventId": "ev-p01", "startMs": 31460, "spokenEndMs": 33119, "hideMs": 33659, "text": "一、二、三。"},
    {"id": "D-P01-04", "eventId": "ev-p01", "startMs": 35360, "spokenEndMs": 37411, "hideMs": 37951, "text": "……法洁欧，第四只呢？"},
    {"id": "D-P01-05", "eventId": "ev-p01", "startMs": 40920, "spokenEndMs": 42811, "hideMs": 43351, "text": "我知道今晚只有我。"},
    {"id": "D-P01-06", "eventId": "ev-p01", "startMs": 46230, "spokenEndMs": 48244, "hideMs": 48784, "text": "嗯，金边有道缺口。"},
    {"id": "D-P01-07", "eventId": "ev-p01", "startMs": 49110, "spokenEndMs": 49933, "hideMs": 50473, "text": "不是摔的。"},
    {"id": "D-P01-08", "eventId": "ev-p01", "startMs": 51030, "spokenEndMs": 54819, "hideMs": 55359, "text": "……有人拿小勺敲着它，给一首歌打拍子。"},
    {"id": "D-P01-09", "eventId": "ev-p01", "startMs": 56580, "spokenEndMs": 57900, "hideMs": 58440, "text": "往左挪一点。"},
    {"id": "D-P01-10", "eventId": "ev-p01", "startMs": 59640, "spokenEndMs": 61887, "hideMs": 62427, "text": "她以前伸手就够得着。"},
    {"id": "D-P01-11", "eventId": "ev-p01", "startMs": 70620, "spokenEndMs": 72768, "hideMs": 73308, "text": "……以后，就照这样摆。"},
]

DEMO_90S_EVENTS = [
    {
        "id": "ev-m03",
        "code": "M03",
        "kind": "M",
        "title": "窗上的六角星（测试尾奏）",
        "subtitle": "器乐测试轨",
        "stationTime": "23:12:45",
        "startMs": 0,
        "endMs": 6000,
        "credit": "第七频段测试合成",
        "isSpecial": False,
    },
    {
        "id": "ev-l03",
        "code": "L03",
        "kind": "L",
        "title": "试音",
        "subtitle": "口播",
        "stationTime": "23:12:51",
        "startMs": 6000,
        "endMs": 15000,
        "teaser": "有点杂音，来源在桌子的另一头。",
        "isSpecial": False,
    },
    {
        "id": "ev-p01",
        "code": "P01",
        "kind": "P",
        "title": "第四只茶杯",
        "subtitle": "炉边茶会手记",
        "stationTime": "23:13:00",
        "startMs": 15000,
        "endMs": 75000,
        "teaser": "柜门一开，杯沿的金线被火光照亮了。她伸手把图纸往旁边推了推。",
        "isSpecial": True,
    },
    {
        "id": "ev-b01",
        "code": "B01",
        "kind": "B",
        "title": "第四拍 · 瓷",
        "subtitle": "台标",
        "stationTime": "23:14:00",
        "startMs": 75000,
        "endMs": 81000,
        "teaser": None,
        "isSpecial": False,
    },
    {
        "id": "ev-m04",
        "code": "M04",
        "kind": "M",
        "title": "给空位的圆舞曲（测试开头）",
        "subtitle": "器乐测试轨",
        "stationTime": "23:14:06",
        "startMs": 81000,
        "endMs": 90000,
        "credit": "第七频段测试合成",
        "isSpecial": False,
    },
]


@dataclass
class BuildBroadcastResult:
    service_date: str
    revision: str
    media_path: Path
    manifest_path: Path
    duration_ms: int
    loudness_lufs: float | None
    true_peak_dbtp: float | None
    ducking_delta_db: float


def _read_wav_as_48k_stereo(path: Path) -> tuple[list[float], list[float]]:
    with wave.open(str(path), "rb") as wf:
        ch = wf.getnchannels()
        sr = wf.getframerate()
        sw = wf.getsampwidth()
        nframes = wf.getnframes()
        raw = wf.readframes(nframes)
    if sw != 2:
        raise ValueError(f"Expected 16-bit PCM in {path}")
    vals = struct.unpack(f"<{nframes * ch}h", raw)
    if ch == 1:
        l_src = [v / 32768.0 for v in vals]
        r_src = list(l_src)
    else:
        l_src = [vals[i] / 32768.0 for i in range(0, len(vals), 2)]
        r_src = [vals[i + 1] / 32768.0 for i in range(0, len(vals), 2)]

    if sr == SAMPLE_RATE:
        return l_src, r_src

    # Linear resample to 48kHz
    out_len = int(round(len(l_src) * SAMPLE_RATE / sr))
    l_out = [0.0] * out_len
    r_out = [0.0] * out_len
    ratio = sr / SAMPLE_RATE
    max_idx = len(l_src) - 1
    for i in range(out_len):
        pos = i * ratio
        idx = int(pos)
        frac = pos - idx
        nxt = min(max_idx, idx + 1)
        l_out[i] = l_src[idx] * (1.0 - frac) + l_src[nxt] * frac
        r_out[i] = r_src[idx] * (1.0 - frac) + r_src[nxt] * frac
    return l_out, r_out


def _rms_db(samples: list[float], start_s: float, end_s: float) -> float:
    i0 = max(0, int(start_s * SAMPLE_RATE))
    i1 = min(len(samples), int(end_s * SAMPLE_RATE))
    if i1 <= i0:
        return -90.0
    acc = sum(samples[i] * samples[i] for i in range(i0, i1))
    rms = math.sqrt(acc / (i1 - i0))
    return 20.0 * math.log10(max(rms, 1e-6))


def _s_curve(t: float) -> float:
    t = max(0.0, min(1.0, t))
    return t * t * (3.0 - 2.0 * t)


def build_demo_90s_broadcast(
    config: RadioConfig,
    service_date: str | None = None,
    revision: str = "r001-demo90s",
    mode: str = "live",
) -> BuildBroadcastResult:
    """
    Build a real 90-second 48kHz stereo M4A broadcast (+faststart, -16 LUFS target, <= -1.2 dBTP)
    from local scanned music + synthetic voice cadence + porcelain stinger, with audible ducking
    and exact silence windows (25-31s & 64-69s no voice/music bed; 29.6s silent beat).
    Atomically stages and publishes into immutable broadcast/{day}/{revision}/.
    """
    config.ensure_dirs()
    init_db(config.db_path)

    tz = ZoneInfo(config.timezone)
    now_local = datetime.now(tz)
    svc_date = service_date or now_local.strftime("%Y-%m-%d")
    if svc_date == "evergreen":
        day_start_dt = now_local.replace(hour=0, minute=0, second=0, microsecond=0)
    else:
        day_start_dt = datetime.strptime(svc_date, "%Y-%m-%d").replace(tzinfo=tz)
    day_start_ms = int(day_start_dt.timestamp() * 1000)

    assets = ensure_demo_source_assets(config.music_dir, config.work_dir)
    total_sec = 90.0
    total_samples = int(total_sec * SAMPLE_RATE)

    music_l = [0.0] * total_samples
    music_r = [0.0] * total_samples
    voice_l = [0.0] * total_samples
    voice_r = [0.0] * total_samples
    sfx_l = [0.0] * total_samples
    sfx_r = [0.0] * total_samples

    # 1. Music layer: M03 [0, 10.26s) with ducking under L03 starting at 5.78s (-12dB) and fading out 7.22-10.26s
    m03_l, m03_r = _read_wav_as_48k_stereo(assets["m03"])
    m03_end = int(10.26 * SAMPLE_RATE)
    for i in range(min(m03_end, len(m03_l))):
        t = i / SAMPLE_RATE
        gain = 1.0
        if 5.78 <= t < 6.22:
            # Smooth S-curve duck down to -12 dB (0.25)
            gain = 1.0 - 0.75 * _s_curve((t - 5.78) / 0.44)
        elif 6.22 <= t < 7.22:
            gain = 0.25
        elif 7.22 <= t < 10.26:
            gain = 0.25 * (1.0 - _s_curve((t - 7.22) / 3.04))
        music_l[i] += m03_l[i] * gain
        music_r[i] += m03_r[i] * gain

    # Measure audible ducking delta on M03: normal (1.0s-5.0s) vs ducked under voice (6.25s-7.20s)
    normal_db = _rms_db(music_l, 1.0, 5.0)
    ducked_db = _rms_db(music_l, 6.25, 7.20)
    ducking_delta_db = round(normal_db - ducked_db, 2)

    # 2. Music layer: M04 strings float in at 71.088s under last line (-12dB), restore cleanly after voice into 81-90s
    m04_l, m04_r = _read_wav_as_48k_stereo(assets["m04"])
    m04_start = int(71.088 * SAMPLE_RATE)
    for k in range(total_samples - m04_start):
        if k >= len(m04_l):
            break
        t = 71.088 + k / SAMPLE_RATE
        if t < 75.0:
            # Soft ducked float-in under final line (71.088-75.0)
            gain = 0.22 * _s_curve((t - 71.088) / 1.5)
        elif t < 81.0:
            # Step back during B01 porcelain stinger
            gain = 0.08
        elif t < 82.8:
            # S-curve restore to full level
            gain = 0.08 + 0.92 * _s_curve((t - 81.0) / 1.8)
        else:
            gain = 1.0
        idx = m04_start + k
        music_l[idx] += m04_l[k] * gain
        music_r[idx] += m04_r[k] * gain

    # 3. Stinger layer: B01 porcelain stinger [75.0s, 81.0s)
    b01_l, b01_r = _read_wav_as_48k_stereo(assets["b01"])
    b01_start = int(75.0 * SAMPLE_RATE)
    for k in range(min(len(b01_l), total_samples - b01_start)):
        sfx_l[b01_start + k] += b01_l[k]
        sfx_r[b01_start + k] += b01_r[k]

    # 4. SFX layer: cup clicks at 26.0, 27.2, 28.4s (29.6s intentionally silent!) and soft 4th at 64.8s
    cup_l, cup_r = _read_wav_as_48k_stereo(assets["cup_normal"])
    cup_soft_l, cup_soft_r = _read_wav_as_48k_stereo(assets["cup_soft"])
    for beat_s in (26.0, 27.2, 28.4):
        s0 = int(beat_s * SAMPLE_RATE)
        for k in range(min(len(cup_l), total_samples - s0)):
            sfx_l[s0 + k] += cup_l[k]
            sfx_r[s0 + k] += cup_r[k]
    s4 = int(64.8 * SAMPLE_RATE)
    for k in range(min(len(cup_soft_l), total_samples - s4)):
        sfx_l[s4 + k] += cup_soft_l[k]
        sfx_r[s4 + k] += cup_soft_r[k]

    # 5. Voice layer: synthetic voice cadence aligned to exact 14 caption intervals
    voice_dir = config.work_dir / "demo_voices"
    voice_dir.mkdir(parents=True, exist_ok=True)
    for idx_c, cue in enumerate(DEMO_90S_CAPTIONS):
        dur_ms = cue["spokenEndMs"] - cue["startMs"]
        clip_path = voice_dir / f"{cue['id']}.wav"
        generate_voice_cadence_clip(clip_path, dur_ms, pitch_hz=275.0 + (idx_c % 3) * 14.0)
        vl, vr = _read_wav_as_48k_stereo(clip_path)
        s0 = int((cue["startMs"] / 1000.0) * SAMPLE_RATE)
        for k in range(min(len(vl), total_samples - s0)):
            voice_l[s0 + k] += vl[k] * 0.85
            voice_r[s0 + k] += vr[k] * 0.85

    # Sum layers cleanly into continuous 48k stereo PCM staging WAV
    staging_dir = config.work_dir / f"staging-{svc_date}-{revision}"
    if staging_dir.exists():
        shutil.rmtree(staging_dir)
    staging_dir.mkdir(parents=True, exist_ok=True)

    pcm_wav = staging_dir / "mix_48k.wav"
    buf = bytearray(total_samples * 4)
    for i in range(total_samples):
        l_val = max(-0.98, min(0.98, music_l[i] + voice_l[i] + sfx_l[i]))
        r_val = max(-0.98, min(0.98, music_r[i] + voice_r[i] + sfx_r[i]))
        struct.pack_into("<hh", buf, i * 4, int(l_val * 32767), int(r_val * 32767))
    with wave.open(str(pcm_wav), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(SAMPLE_RATE)
        wf.writeframes(bytes(buf))

    # Single-pass AAC-LC 48k stereo 160kbps M4A + faststart + loudnorm (-16 LUFS, TP <= -1.2 dBTP)
    m4a_staging = staging_dir / "day.m4a"
    encode_cmd = [
        "ffmpeg",
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-i",
        str(pcm_wav),
        "-af",
        "loudnorm=I=-16:TP=-1.2:LRA=11",
        "-ar",
        "48000",
        "-ac",
        "2",
        "-c:a",
        "aac",
        "-b:a",
        "160k",
        "-movflags",
        "+faststart",
        str(m4a_staging),
    ]
    res = subprocess.run(encode_cmd, capture_output=True, text=True, check=False)
    if res.returncode != 0:
        raise RuntimeError(f"FFmpeg encode failed: {res.stderr}")

    # Remove intermediate PCM WAV from staging before publishing
    pcm_wav.unlink(missing_ok=True)

    # Verify encoded M4A with ffprobe & loudnorm measurement
    probed = probe_audio(m4a_staging)
    actual_dur_ms = int(round(float(probed["format"]["duration"]) * 1000))
    lufs, tp = measure_loudness(m4a_staging)
    m4a_hash = sha256_file(m4a_staging)
    etag = f'"{m4a_hash[:24]}"'

    # Write cues.json (relative ms from programme start)
    cues_payload = {
        "serviceDate": svc_date,
        "revision": revision,
        "durationMs": actual_dur_ms,
        "cues": DEMO_90S_CAPTIONS,
    }
    (staging_dir / "cues.json").write_text(
        json.dumps(cues_payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    # Write manifest.json (contains events with spokenLines attached for past-card projection)
    events_with_lines = []
    for ev in DEMO_90S_EVENTS:
        ev_copy = dict(ev)
        ev_copy["spokenLines"] = [c["text"] for c in DEMO_90S_CAPTIONS if c["eventId"] == ev["id"]]
        events_with_lines.append(ev_copy)

    manifest_payload = {
        "channelId": config.channel_id,
        "serviceDate": svc_date,
        "revision": revision,
        "mode": mode,
        "timezone": config.timezone,
        "dayStartMs": day_start_ms,
        "durationMs": actual_dur_ms,
        "mediaFile": "day.m4a",
        "etag": etag,
        "audioMetrics": {
            "loudnessLufs": lufs,
            "truePeakDbtp": tp,
            "duckingDeltaDb": ducking_delta_db,
        },
        "events": events_with_lines,
    }
    (staging_dir / "manifest.json").write_text(
        json.dumps(manifest_payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    checksums = {
        "day.m4a": m4a_hash,
        "manifest.json": sha256_file(staging_dir / "manifest.json"),
        "cues.json": sha256_file(staging_dir / "cues.json"),
    }
    (staging_dir / "checksums.json").write_text(
        json.dumps(checksums, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    # Atomic publish into immutable broadcast/{serviceDate}/{revision}/
    target_parent = config.broadcast_dir / svc_date
    target_parent.mkdir(parents=True, exist_ok=True)
    target_dir = target_parent / revision
    if target_dir.exists():
        shutil.rmtree(target_dir)
    staging_dir.rename(target_dir)

    now_iso = datetime.now(timezone.utc).isoformat()
    with db_session(config.db_path) as conn:
        conn.execute(
            """
            INSERT INTO published_days (
                service_date, revision, mode, timezone, day_start_ms, duration_ms,
                media_rel_path, manifest_rel_path, cues_rel_path, etag, published_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(service_date) DO UPDATE SET
                revision=excluded.revision,
                mode=excluded.mode,
                timezone=excluded.timezone,
                day_start_ms=excluded.day_start_ms,
                duration_ms=excluded.duration_ms,
                media_rel_path=excluded.media_rel_path,
                manifest_rel_path=excluded.manifest_rel_path,
                cues_rel_path=excluded.cues_rel_path,
                etag=excluded.etag,
                published_at=excluded.published_at
            """,
            (
                svc_date,
                revision,
                mode,
                config.timezone,
                day_start_ms,
                actual_dur_ms,
                f"{svc_date}/{revision}/day.m4a",
                f"{svc_date}/{revision}/manifest.json",
                f"{svc_date}/{revision}/cues.json",
                etag,
                now_iso,
            ),
        )

    return BuildBroadcastResult(
        service_date=svc_date,
        revision=revision,
        media_path=target_dir / "day.m4a",
        manifest_path=target_dir / "manifest.json",
        duration_ms=actual_dur_ms,
        loudness_lufs=lufs,
        true_peak_dbtp=tp,
        ducking_delta_db=ducking_delta_db,
    )
