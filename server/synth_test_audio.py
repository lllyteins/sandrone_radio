from __future__ import annotations

import math
import struct
import wave
from pathlib import Path

SAMPLE_RATE = 48_000


def _write_stereo_wav(path: Path, samples_l: list[float], samples_r: list[float]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    n = min(len(samples_l), len(samples_r))
    buf = bytearray(n * 4)
    for i in range(n):
        l_val = max(-1.0, min(1.0, samples_l[i]))
        r_val = max(-1.0, min(1.0, samples_r[i]))
        struct.pack_into("<hh", buf, i * 4, int(l_val * 32767), int(r_val * 32767))
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(SAMPLE_RATE)
        wf.writeframes(bytes(buf))


def _write_mono_wav(path: Path, samples: list[float], sample_rate: int = 24_000) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    buf = bytearray(len(samples) * 2)
    for i, val in enumerate(samples):
        clamped = max(-1.0, min(1.0, val))
        struct.pack_into("<h", buf, i * 2, int(clamped * 32767))
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(bytes(buf))


def generate_test_music_track(path: Path, duration_sec: float, root_hz: float, tempo_bpm: float) -> Path:
    """Generate a warm, reproducible synthetic instrumental WAV (48kHz stereo)."""
    total = int(duration_sec * SAMPLE_RATE)
    beat_sec = 60.0 / tempo_bpm
    chord_ratios = [1.0, 1.25, 1.5, 1.875]  # Major 7th gentle felt-piano feel
    left = [0.0] * total
    right = [0.0] * total

    for i in range(total):
        t = i / SAMPLE_RATE
        beat_idx = int(t / beat_sec)
        beat_pos = (t % beat_sec) / beat_sec
        env = math.exp(-3.2 * beat_pos) * (1.0 - math.exp(-80.0 * beat_pos))
        # Subtle warm sustained pad + gentle plucked melody
        note_hz = root_hz * chord_ratios[beat_idx % len(chord_ratios)]
        plucked = 0.22 * env * (
            math.sin(2.0 * math.pi * note_hz * t)
            + 0.35 * math.sin(4.0 * math.pi * note_hz * t)
        )
        pad = 0.14 * math.sin(2.0 * math.pi * (root_hz * 0.5) * t)
        fade_in = min(1.0, t / 0.25)
        fade_out = min(1.0, max(0.0, (duration_sec - t) / 0.35))
        amp = fade_in * fade_out
        left[i] = (plucked * 0.92 + pad) * amp
        right[i] = (plucked * 1.08 + pad * 0.96) * amp

    _write_stereo_wav(path, left, right)
    return path


def generate_porcelain_stinger(path: Path) -> Path:
    """
    Generate B01 「第四拍 · 瓷」 (6.0s):
    - Music box 3 chimes at 0.0s, 0.6s, 1.2s
    - Intentional empty 4th beat at 1.8s
    - Soft porcelain cup chime at 3.0s
    """
    duration_sec = 6.0
    total = int(duration_sec * SAMPLE_RATE)
    left = [0.0] * total
    right = [0.0] * total

    notes = [
        (0.0, 1046.50, 0.55, 0.30),  # C6
        (0.6, 1174.66, 0.55, 0.28),  # D6
        (1.2, 1318.51, 0.55, 0.28),  # E6
        # 1.8s: intentionally silent 4th beat
        (3.0, 1760.00, 1.80, 0.22),  # Porcelain cup resonance
    ]

    for start_s, freq, decay_s, gain in notes:
        s0 = int(start_s * SAMPLE_RATE)
        length = int(decay_s * SAMPLE_RATE)
        for k in range(length):
            idx = s0 + k
            if idx >= total:
                break
            dt = k / SAMPLE_RATE
            env = math.exp(-dt * (4.5 / decay_s)) * (1.0 - math.exp(-400.0 * dt))
            sig = gain * env * (
                math.sin(2.0 * math.pi * freq * dt)
                + 0.25 * math.sin(2.0 * math.pi * freq * 2.71 * dt)
            )
            left[idx] += sig
            right[idx] += sig * 0.95

    _write_stereo_wav(path, left, right)
    return path


def generate_voice_cadence_clip(path: Path, duration_ms: int, pitch_hz: float = 285.0) -> Path:
    """
    Generate a clean synthetic voice-formant cadence clip (24kHz mono PCM16, matching TTS contract)
    so the Stage A mixer can demonstrate audible speech & ducking without any external TTS API.
    """
    sr = 24_000
    total = max(1, int((duration_ms / 1000.0) * sr))
    samples = [0.0] * total
    syllable_hz = 4.2
    for i in range(total):
        t = i / sr
        fade_in = min(1.0, t / 0.03)
        fade_out = min(1.0, max(0.0, (duration_ms / 1000.0 - t) / 0.04))
        cadence = 0.55 + 0.45 * math.sin(2.0 * math.pi * syllable_hz * t)
        f0 = pitch_hz * (1.0 + 0.04 * math.sin(2.0 * math.pi * 1.3 * t))
        sig = (
            0.34 * math.sin(2.0 * math.pi * f0 * t)
            + 0.16 * math.sin(2.0 * math.pi * f0 * 2.0 * t)
            + 0.08 * math.sin(2.0 * math.pi * f0 * 3.0 * t)
        )
        samples[i] = sig * cadence * fade_in * fade_out
    _write_mono_wav(path, samples, sample_rate=sr)
    return path


def generate_cup_click_clip(path: Path, soft: bool = False) -> Path:
    """Generate a short subtle porcelain cup placement sound (0.35s, 48kHz stereo)."""
    total = int(0.35 * SAMPLE_RATE)
    gain = 0.16 if soft else 0.28
    left = [0.0] * total
    right = [0.0] * total
    for i in range(total):
        t = i / SAMPLE_RATE
        env = math.exp(-26.0 * t) * (1.0 - math.exp(-900.0 * t))
        sig = gain * env * (
            math.sin(2.0 * math.pi * 1420.0 * t)
            + 0.45 * math.sin(2.0 * math.pi * 2890.0 * t)
        )
        left[i] = sig
        right[i] = sig * 0.94
    _write_stereo_wav(path, left, right)
    return path


def ensure_demo_source_assets(music_dir: Path, work_dir: Path) -> dict[str, Path]:
    """Generate reproducible local music & synthetic test audio assets (zero secrets/external files)."""
    music_dir.mkdir(parents=True, exist_ok=True)
    work_dir.mkdir(parents=True, exist_ok=True)

    m03 = music_dir / "01_hex_star_outro.wav"
    m04 = music_dir / "02_empty_chair_waltz.wav"
    b01 = work_dir / "b01_porcelain_stinger.wav"
    cup_normal = work_dir / "sfx_cup_normal.wav"
    cup_soft = work_dir / "sfx_cup_soft.wav"

    if not m03.exists():
        generate_test_music_track(m03, duration_sec=18.0, root_hz=261.63, tempo_bpm=72.0)
    if not m04.exists():
        generate_test_music_track(m04, duration_sec=26.0, root_hz=293.66, tempo_bpm=84.0)
    if not b01.exists():
        generate_porcelain_stinger(b01)
    if not cup_normal.exists():
        generate_cup_click_clip(cup_normal, soft=False)
    if not cup_soft.exists():
        generate_cup_click_clip(cup_soft, soft=True)

    return {
        "m03": m03,
        "m04": m04,
        "b01": b01,
        "cup_normal": cup_normal,
        "cup_soft": cup_soft,
    }
