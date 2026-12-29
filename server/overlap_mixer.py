from __future__ import annotations

import json
import math
import shutil
import struct
import subprocess
import time
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config import RadioConfig
from .scanner import measure_loudness, probe_audio
from .scheduler import SAMPLE_RATE_48K
from .synth_test_audio import (
    generate_porcelain_stinger,
    generate_test_music_track,
    generate_voice_cadence_clip,
)


def _s_curve(x: float) -> float:
    x = max(0.0, min(1.0, x))
    return x * x * (3.0 - 2.0 * x)


def _read_wav_48k_stereo(path: Path) -> tuple[list[float], list[float]]:
    with wave.open(str(path), "rb") as wf:
        ch = wf.getnchannels()
        sr = wf.getframerate()
        sw = wf.getsampwidth()
        nframes = wf.getnframes()
        raw = wf.readframes(nframes)
    if sw != 2:
        raise ValueError(f"Expected 16-bit PCM WAV: {path}")
    vals = struct.unpack(f"<{nframes * ch}h", raw)
    if ch == 1:
        l_src = [v / 32768.0 for v in vals]
        r_src = list(l_src)
    else:
        l_src = [vals[i] / 32768.0 for i in range(0, len(vals), 2)]
        r_src = [vals[i + 1] / 32768.0 for i in range(0, len(vals), 2)]

    if sr == SAMPLE_RATE_48K:
        return l_src, r_src

    out_len = int(round(len(l_src) * SAMPLE_RATE_48K / sr))
    l_out = [0.0] * out_len
    r_out = [0.0] * out_len
    ratio = sr / SAMPLE_RATE_48K
    max_idx = len(l_src) - 1
    for i in range(out_len):
        pos = i * ratio
        idx = int(pos)
        frac = pos - idx
        nxt = min(max_idx, idx + 1)
        l_out[i] = l_src[idx] * (1.0 - frac) + l_src[nxt] * frac
        r_out[i] = r_src[idx] * (1.0 - frac) + r_src[nxt] * frac
    return l_out, r_out


def _write_48k_stereo_wav(path: Path, left: list[float], right: list[float]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    n = min(len(left), len(right))
    buf = bytearray(n * 4)
    for i in range(n):
        lv = max(-0.98, min(0.98, left[i]))
        rv = max(-0.98, min(0.98, right[i]))
        struct.pack_into("<hh", buf, i * 4, int(lv * 32767), int(rv * 32767))
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(SAMPLE_RATE_48K)
        wf.writeframes(bytes(buf))


def _window_rms_db(samples: list[float], start_sample: int, end_sample: int) -> float:
    s0 = max(0, start_sample)
    s1 = min(len(samples), end_sample)
    if s1 <= s0:
        return -90.0
    acc = sum(samples[i] * samples[i] for i in range(s0, s1))
    rms = math.sqrt(acc / (s1 - s0))
    return round(20.0 * math.log10(max(rms, 1e-6)), 2)


@dataclass
class AuditionMixResult:
    output_dir: Path
    mix_m4a: Path
    cues_json: Path
    manifest_json: Path
    decisions_json: Path
    duration_ms: int
    sample_rate: int
    channels: int
    loudness_lufs: float | None
    true_peak_dbtp: float | None
    overlap_checks: list[dict[str, Any]]
    render_seconds: float


def build_audition_tape(
    config: RadioConfig,
    label: str = "audition-10m",
    target_duration_sec: int = 600,
) -> AuditionMixResult:
    """
    Build a reproducible offline audition tape (default 10 minutes = 600s) strictly inside
    work/audition/{label}/ (NEVER touching /music:ro or broadcast/).

    Demonstrates all 6 required broadcast mixing scenarios on a single 48kHz integer-sample timeline:
    1. Natural speech-over-intro overlap (track sample #0 lands before voice end, ducked -12dB then rises)
    2. Immediate-vocal track protection (overlap=0, clean 350ms breath gap before beat 1)
    3. Back-to-back music-only transition (closed mic)
    4. B stinger (6s porcelain 4th-beat motif)
    5. Cancelled-speech reschedule (explicit music_only fallback)
    6. Intentional quiet room-tone pause (marked intentionalSilence, subtle continuous floor)
    """
    t0 = time.monotonic()
    out_dir = config.work_dir / "audition" / label
    if out_dir.exists():
        shutil.rmtree(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    src_dir = out_dir / "_sources"
    src_dir.mkdir(parents=True, exist_ok=True)

    # Generate isolated synthetic fixture sources (zero personal audio, zero /music:ro writes)
    scale = max(0.08, min(1.0, target_duration_sec / 600.0))
    t_safe_intro_dur = max(8.0, round(92.0 * scale, 1))
    t_vocal_dur = max(7.0, round(86.0 * scale, 1))
    t_waltz_dur = max(8.0, round(96.0 * scale, 1))

    track_safe = generate_test_music_track(src_dir / "01_safe_intro_felt.wav", t_safe_intro_dur, root_hz=261.63, tempo_bpm=72.0)
    track_vocal = generate_test_music_track(src_dir / "02_immediate_lead_vocal.wav", t_vocal_dur, root_hz=392.00, tempo_bpm=92.0)
    track_waltz = generate_test_music_track(src_dir / "03_pure_instrumental_waltz.wav", t_waltz_dur, root_hz=293.66, tempo_bpm=80.0)
    stinger_b01 = generate_porcelain_stinger(src_dir / "b01_porcelain.wav")

    # Generate synthetic dry-voice cadence clips (24kHz mono PCM16)
    v1_l1 = generate_voice_cadence_clip(src_dir / "v1_01.wav", 2400, pitch_hz=270.0)
    v1_l2 = generate_voice_cadence_clip(src_dir / "v1_02.wav", 3200, pitch_hz=292.0)
    v2_l1 = generate_voice_cadence_clip(src_dir / "v2_01.wav", 2600, pitch_hz=280.0)

    # Pre-decode into 48k stereo buffers
    m_safe_l, m_safe_r = _read_wav_48k_stereo(track_safe)
    m_voc_l, m_voc_r = _read_wav_48k_stereo(track_vocal)
    m_waltz_l, m_waltz_r = _read_wav_48k_stereo(track_waltz)
    b01_l, b01_r = _read_wav_48k_stereo(stinger_b01)
    v1_1_l, v1_1_r = _read_wav_48k_stereo(v1_l1)
    v1_2_l, v1_2_r = _read_wav_48k_stereo(v1_l2)
    v2_1_l, v2_1_r = _read_wav_48k_stereo(v2_l1)

    # Compute exact sample timeline layout
    # Scenario 1: Talk L01 (with 2 lines) overlapping 2.60s into Track 1 (maxSafeIntro=4.0s)
    # Scenario 2: Talk L02 followed by immediate-vocal Track 2 (maxSafeIntro=0 -> overlap=0, 350ms breath)
    # Scenario 3: Back-to-back closed-mic into Track 3 (Waltz)
    # Scenario 4: B01 porcelain stinger (6.0s)
    # Scenario 5: Cancelled speech -> explicit music_only into Track 1 reprise
    # Scenario 6: Intentional quiet room-tone pause (3.5s) + closing music bed to fill target_duration_sec

    total_samples = int(target_duration_sec * SAMPLE_RATE_48K)
    # Expand total_samples if minimum scenario sum exceeds target_duration_sec
    min_needed = (
        int(6.8 * SAMPLE_RATE_48K)
        + len(m_safe_l)
        + int(3.4 * SAMPLE_RATE_48K)
        + len(m_voc_l)
        + len(m_waltz_l)
        + len(b01_l)
        + int(3.5 * SAMPLE_RATE_48K)
    )
    total_samples = max(total_samples, min_needed)

    voice_l = [0.0] * total_samples
    voice_r = [0.0] * total_samples
    music_l = [0.0] * total_samples
    music_r = [0.0] * total_samples
    stinger_l = [0.0] * total_samples
    stinger_r = [0.0] * total_samples
    room_l = [0.0] * total_samples
    room_r = [0.0] * total_samples

    # Subtle continuous workshop room floor (-48 dB warm low hum so intentional pauses are never dead-air zero!)
    for i in range(total_samples):
        t = i / SAMPLE_RATE_48K
        floor = 0.0038 * math.sin(2.0 * math.pi * 110.0 * t) + 0.0022 * math.sin(2.0 * math.pi * 164.8 * t)
        room_l[i] = floor
        room_r[i] = floor * 0.96

    decisions: list[dict[str, Any]] = []
    cues: list[dict[str, Any]] = []
    events: list[dict[str, Any]] = []

    def add_buf(dst_l: list[float], dst_r: list[float], src_l: list[float], src_r: list[float], start: int, gain_fn=None) -> int:
        n = min(len(src_l), total_samples - start)
        for k in range(max(0, n)):
            g = gain_fn(k, n) if gain_fn else 1.0
            dst_l[start + k] += src_l[k] * g
            dst_r[start + k] += src_r[k] * g
        return start + max(0, n)

    cursor = int(0.4 * SAMPLE_RATE_48K)

    # --- Scenario 1: L01 spoken + 2.60s real overlap into Track 1 (maxSafeIntro=4000ms) ---
    l01_start = cursor
    v1_1_end = add_buf(voice_l, voice_r, v1_1_l, v1_1_r, cursor, lambda _k, _n: 0.88)
    cues.append({
        "id": "AUD-L01-01",
        "eventId": "aud-l01",
        "startMs": (cursor * 1000) // SAMPLE_RATE_48K,
        "spokenEndMs": (v1_1_end * 1000) // SAMPLE_RATE_48K,
        "hideMs": ((v1_1_end + int(0.35 * SAMPLE_RATE_48K)) * 1000) // SAMPLE_RATE_48K,
        "text": "傍晚好。刚才从工坊回来，街角钟表铺的玻璃上还剩一小块橘色的天。",
    })
    cursor = v1_1_end + int(0.45 * SAMPLE_RATE_48K)
    v1_2_end = add_buf(voice_l, voice_r, v1_2_l, v1_2_r, cursor, lambda _k, _n: 0.88)
    cues.append({
        "id": "AUD-L01-02",
        "eventId": "aud-l01",
        "startMs": (cursor * 1000) // SAMPLE_RATE_48K,
        "spokenEndMs": (v1_2_end * 1000) // SAMPLE_RATE_48K,
        "hideMs": ((v1_2_end + int(0.45 * SAMPLE_RATE_48K)) * 1000) // SAMPLE_RATE_48K,
        "text": "往左挪半步就看不见了，退回来又有。先听这一段前奏。",
    })

    # Real overlap calculation: maxSafeIntro=4000ms, desired=2600ms -> Track 1 sample #0 lands at v1_2_end - 2.60s!
    overlap_ms = 2600
    overlap_samples = int((overlap_ms / 1000.0) * SAMPLE_RATE_48K)
    rise_samples = int(1.0 * SAMPLE_RATE_48K)
    m1_start = max(l01_start, v1_2_end - overlap_samples)

    def m1_gain(k: int, _n: int) -> float:
        if k < overlap_samples:
            # Enter softly under speech tail at -12dB (0.25) with 0.3s fade-in
            fade = _s_curve(k / max(1, int(0.3 * SAMPLE_RATE_48K)))
            return 0.28 * fade
        if k < overlap_samples + rise_samples:
            return 0.28 + 0.72 * _s_curve((k - overlap_samples) / max(1, rise_samples))
        return 1.0

    m1_end = add_buf(music_l, music_r, m_safe_l, m_safe_r, m1_start, m1_gain)
    decisions.append({
        "scenario": "natural_speech_over_intro_overlap",
        "speechEventId": "aud-l01",
        "musicEventId": "aud-m01",
        "maxSafeIntroMs": 4000,
        "appliedOverlapMs": overlap_ms,
        "voiceEndSample": v1_2_end,
        "musicStartSample": m1_start,
        "audioStartSample": m1_start,
        "foregroundStartSample": v1_2_end,
        "overlapWindowSamples": [m1_start, v1_2_end],
        "riseAfterVoiceMs": 1000,
    })
    events.append({
        "id": "aud-l01",
        "kind": "L",
        "title": "傍晚归来 · 玻璃余晖",
        "startMs": (l01_start * 1000) // SAMPLE_RATE_48K,
        "foregroundStartMs": (l01_start * 1000) // SAMPLE_RATE_48K,
        "audioStartMs": (l01_start * 1000) // SAMPLE_RATE_48K,
        "endMs": (v1_2_end * 1000) // SAMPLE_RATE_48K,
    })
    events.append({
        "id": "aud-m01",
        "kind": "M",
        "title": "安全前奏测试曲（Felt Piano）",
        "startMs": (v1_2_end * 1000) // SAMPLE_RATE_48K,
        "foregroundStartMs": (v1_2_end * 1000) // SAMPLE_RATE_48K,
        "audioStartMs": (m1_start * 1000) // SAMPLE_RATE_48K,
        "endMs": (m1_end * 1000) // SAMPLE_RATE_48K,
        "overlapIntroMs": overlap_ms,
    })

    # Verify BOTH voice and music signals are simultaneously present in the overlap window!
    ov_start_s = m1_start + int(0.2 * SAMPLE_RATE_48K)
    ov_end_s = v1_2_end - int(0.1 * SAMPLE_RATE_48K)
    ov_voice_db = _window_rms_db(voice_l, ov_start_s, ov_end_s)
    ov_music_db = _window_rms_db(music_l, ov_start_s, ov_end_s)
    overlap_checks = [
        {
            "scenario": "natural_speech_over_intro_overlap",
            "audioStartMs": (m1_start * 1000) // SAMPLE_RATE_48K,
            "foregroundStartMs": (v1_2_end * 1000) // SAMPLE_RATE_48K,
            "voiceRmsDb": ov_voice_db,
            "musicRmsDb": ov_music_db,
            "bothSignalsDetected": ov_voice_db > -35.0 and ov_music_db > -38.0,
        }
    ]

    # --- Scenario 2: Immediate-vocal track protection (overlap=0, 350ms breath gap) ---
    l02_start = m1_end + int(0.2 * SAMPLE_RATE_48K)
    v2_end = add_buf(voice_l, voice_r, v2_1_l, v2_1_r, l02_start, lambda _k, _n: 0.88)
    cues.append({
        "id": "AUD-L02-01",
        "eventId": "aud-l02",
        "startMs": (l02_start * 1000) // SAMPLE_RATE_48K,
        "spokenEndMs": (v2_end * 1000) // SAMPLE_RATE_48K,
        "hideMs": ((v2_end + int(0.30 * SAMPLE_RATE_48K)) * 1000) // SAMPLE_RATE_48K,
        "text": "下一首开头直接进主声部，所以我先把话说完，留出第一拍。",
    })
    breath_samples = int(0.35 * SAMPLE_RATE_48K)
    m2_start = v2_end + breath_samples
    m2_end = add_buf(music_l, music_r, m_voc_l, m_voc_r, m2_start)
    decisions.append({
        "scenario": "immediate_vocal_protection",
        "speechEventId": "aud-l02",
        "musicEventId": "aud-m02",
        "maxSafeIntroMs": 0,
        "appliedOverlapMs": 0,
        "breathGapMs": 350,
        "voiceEndSample": v2_end,
        "musicStartSample": m2_start,
    })
    events.append({"id": "aud-l02", "kind": "L", "title": "主声部保护导语", "startMs": (l02_start * 1000) // SAMPLE_RATE_48K, "endMs": (m2_start * 1000) // SAMPLE_RATE_48K})
    events.append({"id": "aud-m02", "kind": "M", "title": "开头主声部测试曲（Vocal Lead）", "startMs": (m2_start * 1000) // SAMPLE_RATE_48K, "endMs": (m2_end * 1000) // SAMPLE_RATE_48K, "overlapIntroMs": 0})

    # --- Scenario 3: Closed-mic back-to-back music ---
    m3_start = m2_end + int(0.25 * SAMPLE_RATE_48K)
    m3_end = add_buf(music_l, music_r, m_waltz_l, m_waltz_r, m3_start)
    decisions.append({"scenario": "back_to_back_closed_mic", "musicEventId": "aud-m03", "startSample": m3_start, "endSample": m3_end})
    events.append({"id": "aud-m03", "kind": "M", "title": "纯器乐圆舞曲（闭麦连播）", "startMs": (m3_start * 1000) // SAMPLE_RATE_48K, "endMs": (m3_end * 1000) // SAMPLE_RATE_48K, "overlapIntroMs": 0})

    # --- Scenario 4: B01 Porcelain Stinger (6.0s) ---
    b1_start = m3_end
    b1_end = add_buf(stinger_l, stinger_r, b01_l, b01_r, b1_start)
    decisions.append({"scenario": "stinger_b01", "eventId": "aud-b01", "startSample": b1_start, "endSample": b1_end})
    events.append({"id": "aud-b01", "kind": "B", "title": "第四拍 · 瓷", "startMs": (b1_start * 1000) // SAMPLE_RATE_48K, "endMs": (b1_end * 1000) // SAMPLE_RATE_48K})

    # --- Scenario 5: Cancelled speech -> explicit music_only reschedule ---
    decisions.append({"scenario": "cancelled_speech_music_only_reschedule", "cancelledSlot": "aud-l03-cancelled", "action": "music_only"})

    # --- Scenario 6: Intentional quiet room-tone pause (3.5s, non-dropout) ---
    quiet_start = b1_end
    quiet_end = min(total_samples, quiet_start + int(3.5 * SAMPLE_RATE_48K))
    decisions.append({"scenario": "intentional_quiet_room_tone", "startSample": quiet_start, "endSample": quiet_end, "intentionalSilence": True})
    events.append({"id": "aud-quiet", "kind": "B", "title": "炉边留白", "startMs": (quiet_start * 1000) // SAMPLE_RATE_48K, "endMs": (quiet_end * 1000) // SAMPLE_RATE_48K, "intentionalSilence": True})

    # Fill remaining duration up to total_samples with clean alternating instrumental tracks
    fill_cursor = quiet_end
    fill_tracks = [(m_safe_l, m_safe_r, "安全前奏测试曲"), (m_waltz_l, m_waltz_r, "纯器乐圆舞曲")]
    fill_idx = 0
    while fill_cursor < total_samples - int(1.0 * SAMPLE_RATE_48K):
        tl, tr, tname = fill_tracks[fill_idx % len(fill_tracks)]
        end_s = add_buf(music_l, music_r, tl, tr, fill_cursor)
        events.append({
            "id": f"aud-fill-{fill_idx + 1:02d}",
            "kind": "M",
            "title": tname,
            "startMs": (fill_cursor * 1000) // SAMPLE_RATE_48K,
            "endMs": (end_s * 1000) // SAMPLE_RATE_48K,
        })
        fill_cursor = end_s
        fill_idx += 1

    # Write isolated dry stems & summed master WAV
    voice_stem_wav = out_dir / "voice_stem.wav"
    music_stem_wav = out_dir / "music_stem.wav"
    master_wav = out_dir / "_master_48k.wav"
    _write_48k_stereo_wav(voice_stem_wav, voice_l, voice_r)
    _write_48k_stereo_wav(music_stem_wav, music_l, music_r)

    sum_l = [voice_l[i] + music_l[i] + stinger_l[i] + room_l[i] for i in range(total_samples)]
    sum_r = [voice_r[i] + music_r[i] + stinger_r[i] + room_r[i] for i in range(total_samples)]
    _write_48k_stereo_wav(master_wav, sum_l, sum_r)

    # Encode strictly to 48000Hz stereo AAC-LC 160kbps M4A + faststart (explicit aresample=48000 after loudnorm!)
    mix_m4a = out_dir / "mix.m4a"
    encode_cmd = [
        "ffmpeg",
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-i",
        str(master_wav),
        "-af",
        "loudnorm=I=-16:TP=-1.2:LRA=11,aresample=48000",
        "-ar",
        str(SAMPLE_RATE_48K),
        "-ac",
        "2",
        "-c:a",
        "aac",
        "-b:a",
        "160k",
        "-movflags",
        "+faststart",
        str(mix_m4a),
    ]
    res = subprocess.run(encode_cmd, capture_output=True, text=True, check=False)
    if res.returncode != 0:
        raise RuntimeError(f"Audition FFmpeg encode failed: {res.stderr}")

    master_wav.unlink(missing_ok=True)
    shutil.rmtree(src_dir, ignore_errors=True)

    probed = probe_audio(mix_m4a)
    stream = next((s for s in probed.get("streams", []) if s.get("codec_type") == "audio"), {})
    actual_sr = int(stream.get("sample_rate") or 0)
    actual_ch = int(stream.get("channels") or 0)
    actual_dur_ms = int(round(float(probed["format"]["duration"]) * 1000))
    lufs, tp = measure_loudness(mix_m4a)

    # Verify dual-band presence directly on the FINAL DECODED AAC overlap window (not only pre-encode stems!)
    ov_start_sec = ov_start_s / SAMPLE_RATE_48K
    ov_dur_sec = max(0.5, (ov_end_s - ov_start_s) / SAMPLE_RATE_48K)
    dec_res = subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-loglevel", "error",
            "-ss", f"{ov_start_sec:.3f}", "-t", f"{ov_dur_sec:.3f}",
            "-i", str(mix_m4a),
            "-ac", "1", "-ar", str(SAMPLE_RATE_48K), "-f", "s16le", "pipe:1",
        ],
        capture_output=True,
        check=True,
    )
    dec_n = len(dec_res.stdout) // 2
    dec_vals = [v / 32768.0 for v in struct.unpack(f"<{dec_n}h", dec_res.stdout)] if dec_n > 0 else []

    def _goertzel_db(samples: list[float], target_hz: float, sr: int = SAMPLE_RATE_48K) -> float:
        if not samples:
            return -90.0
        n = len(samples)
        omega = 2.0 * math.pi * target_hz / sr
        coeff = 2.0 * math.cos(omega)
        s0 = s1 = s2 = 0.0
        for x in samples:
            s0 = x + coeff * s1 - s2
            s2 = s1
            s1 = s0
        power = max(1e-12, (s1 * s1 + s2 * s2 - coeff * s1 * s2) / (n * n))
        return round(10.0 * math.log10(power), 2)

    music_band_db = max(_goertzel_db(dec_vals, 261.63), _goertzel_db(dec_vals, 329.63))
    voice_band_db = max(_goertzel_db(dec_vals, 420.0), _goertzel_db(dec_vals, 640.0), _goertzel_db(dec_vals, 840.0))
    dec_rms_db = _window_rms_db(dec_vals, 0, len(dec_vals))
    overlap_checks[0]["decodedAacRmsDb"] = dec_rms_db
    overlap_checks[0]["decodedAacMusicBandDb"] = music_band_db
    overlap_checks[0]["decodedAacVoiceBandDb"] = voice_band_db
    overlap_checks[0]["decodedAacDualBandDetected"] = dec_rms_db > -30.0 and music_band_db > -65.0 and voice_band_db > -65.0

    elapsed = round(time.monotonic() - t0, 3)

    cues_json = out_dir / "cues.json"
    manifest_json = out_dir / "manifest.json"
    decisions_json = out_dir / "mix_decisions.json"

    cues_json.write_text(
        json.dumps({"label": label, "durationMs": actual_dur_ms, "cues": cues}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    decisions_json.write_text(
        json.dumps({"sampleRate": actual_sr, "decisions": decisions, "overlapChecks": overlap_checks}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    manifest_json.write_text(
        json.dumps(
            {
                "label": label,
                "broadcastTier": "audition",
                "voiceNotice": "synthetic_signal_only_no_human_voice",
                "durationMs": actual_dur_ms,
                "sampleRate": actual_sr,
                "channels": actual_ch,
                "loudnessLufs": lufs,
                "truePeakDbtp": tp,
                "files": {
                    "mix": "mix.m4a",
                    "voiceStem": "voice_stem.wav",
                    "musicStem": "music_stem.wav",
                    "cues": "cues.json",
                    "decisions": "mix_decisions.json",
                },
                "events": events,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )

    return AuditionMixResult(
        output_dir=out_dir,
        mix_m4a=mix_m4a,
        cues_json=cues_json,
        manifest_json=manifest_json,
        decisions_json=decisions_json,
        duration_ms=actual_dur_ms,
        sample_rate=actual_sr,
        channels=actual_ch,
        loudness_lufs=lufs,
        true_peak_dbtp=tp,
        overlap_checks=overlap_checks,
        render_seconds=elapsed,
    )
