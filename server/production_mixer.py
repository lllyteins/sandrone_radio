from __future__ import annotations

import json
import math
import re
import shutil
import struct
import subprocess
import time
import uuid
from array import array
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

try:
    import numpy as _np  # optional fast path; stdlib array('f') fallback always works
except Exception:  # pragma: no cover
    _np = None

from .config import RadioConfig
from .db import connect_db, db_session, init_db
from .deepseek_editor import find_audible_neighbors, is_parallel_ambient_b_event
from .mixer import build_demo_90s_broadcast
from .scanner import measure_loudness, probe_audio, sha256_file
from .scheduler import (
    ARTIST_COOLDOWN_MS,
    RECORDING_COOLDOWN_MS,
    SAMPLE_RATE_48K,
    WORK_COOLDOWN_MS,
    _daypart_matches,
    compute_service_day_bounds,
    daypart_for_minute,
)


class DiskSpaceError(RuntimeError):
    """Raised when available disk space is below the required safety watermark."""


class PreflightBlockedError(RuntimeError):
    """Raised when a production render or publish fails read-only preflight verification."""

    def __init__(self, reasons: list[str]):
        self.reasons = reasons
        super().__init__("Preflight blocked: " + "; ".join(reasons))


def required_disk_mb_for_duration(duration_sec: float) -> int:
    """
    Compute required free disk space in MB based on estimated 160kbps AAC output (~20 KB/s)
    plus staging, remuxing, and safety headroom (3.2x output, floor 512 MB; ~5.5 GB for 24h).
    """
    est_output_mb = (max(60.0, duration_sec) * 20_000) / (1024 * 1024)
    return max(512, int(round(est_output_mb * 3.2)))


def check_disk_watermark(target_dir: Path, min_free_mb: int = 512) -> int:
    target_dir.mkdir(parents=True, exist_ok=True)
    usage = shutil.disk_usage(target_dir)
    free_mb = usage.free // (1024 * 1024)
    if free_mb < min_free_mb:
        raise DiskSpaceError(
            f"Insufficient disk space at {target_dir}: {free_mb} MB free < {min_free_mb} MB watermark"
        )
    return int(free_mb)


def detect_unexpected_silences(
    audio_path: Path,
    noise_db: float = -55.0,
    min_duration_sec: float = 0.8,
) -> list[tuple[float, float]]:
    """Run FFmpeg silencedetect to catch dead-air dropouts during QC."""
    cmd = [
        "ffmpeg",
        "-hide_banner",
        "-nostats",
        "-i",
        str(audio_path),
        "-af",
        f"silencedetect=noise={noise_db}dB:d={min_duration_sec}",
        "-f",
        "null",
        "-",
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if res.returncode != 0:
        raise PreflightBlockedError(
            [f"FFmpeg silencedetect failed (rc={res.returncode}): {res.stderr.strip()[:200]}"]
        )
    starts = [float(m) for m in re.findall(r"silence_start:\s*([0-9.]+)", res.stderr)]
    ends = [float(m) for m in re.findall(r"silence_end:\s*([0-9.]+)", res.stderr)]
    out: list[tuple[float, float]] = []
    for idx, s in enumerate(starts):
        e = ends[idx] if idx < len(ends) else s + min_duration_sec
        out.append((round(s, 3), round(e, 3)))
    return out


@dataclass
class PreflightResult:
    ok: bool
    service_date: str
    revision: str
    reasons: list[str] = field(default_factory=list)


def _resolve_b_asset_path(config: RadioConfig, direction: dict[str, Any]) -> Path | None:
    """
    Unified B-event (stinger / room-tone) asset resolver shared by preflight AND render:
    1. Explicit `assetPath` / `asset_path` (absolute, or relative to assets_dir / state_dir).
    2. Named `stinger` (e.g. "wood") -> assets_dir/{stinger_<name>,<name>}.{wav,flac,mp3,m4a}.
    3. `intentionalRoomTone` -> assets_dir/room_tone.{wav,flac,mp3,m4a}.
    """
    search_roots = [config.resolved_assets_dir, config.state_dir / "assets", config.state_dir]

    rel = direction.get("assetPath") or direction.get("asset_path")
    if rel:
        p = Path(str(rel))
        if p.is_absolute():
            return p if p.is_file() else None
        for root in search_roots:
            cand = root / p
            if cand.is_file():
                return cand
        return None

    stinger = direction.get("stinger")
    if stinger:
        stem = str(stinger).strip()
        for root in search_roots[:2]:
            for prefix in (f"stinger_{stem}", stem):
                for ext in (".wav", ".flac", ".mp3", ".m4a"):
                    cand = root / f"{prefix}{ext}"
                    if cand.is_file():
                        return cand

    if direction.get("intentionalRoomTone"):
        for root in search_roots[:2]:
            for stem in ("room_tone", "room-tone", "workshop_room_tone"):
                for ext in (".wav", ".flac", ".mp3", ".m4a"):
                    cand = root / f"{stem}{ext}"
                    if cand.is_file():
                        return cand

    return None


def _db_to_gain(db: float) -> float:
    return float(10.0 ** (db / 20.0))


def _eval_envelope_segment(
    knots: list[dict[str, Any]],
    c0: int,
    c1: int,
) -> Any:
    """
    Evaluate piecewise-continuous C1 S-curve gain envelope over [c0, c1).
    Returns numpy float32 array (frames,) if numpy is available, else array('f').
    """
    n = c1 - c0
    if not knots:
        return _np.ones(n, dtype=_np.float32) if _np is not None else array("f", [1.0] * n)

    if _np is not None:
        idx = _np.arange(c0, c1, dtype=_np.float64)
        out = _np.empty(n, dtype=_np.float64)
        k0_s = float(knots[0]["sample"])
        k0_g = float(knots[0]["gain"])
        kl_s = float(knots[-1]["sample"])
        kl_g = float(knots[-1]["gain"])
        out[idx <= k0_s] = k0_g
        out[idx >= kl_s] = kl_g
        for i in range(len(knots) - 1):
            a_s = float(knots[i]["sample"])
            b_s = float(knots[i + 1]["sample"])
            a_g = float(knots[i]["gain"])
            b_g = float(knots[i + 1]["gain"])
            if b_s <= c0 or a_s >= c1 or b_s <= a_s:
                continue
            mask = (idx >= a_s) & (idx <= b_s)
            if not _np.any(mask):
                continue
            if abs(b_g - a_g) < 1e-7:
                out[mask] = a_g
            else:
                t = (idx[mask] - a_s) / (b_s - a_s)
                if knots[i + 1].get("curve", "scurve") == "linear":
                    s = t
                else:
                    s = t * t * (3.0 - 2.0 * t)
                out[mask] = a_g + (b_g - a_g) * s
        return out.astype(_np.float32)

    out_arr = array("f", [1.0] * n)
    k0_s = int(knots[0]["sample"])
    k0_g = float(knots[0]["gain"])
    kl_s = int(knots[-1]["sample"])
    kl_g = float(knots[-1]["gain"])
    for off in range(n):
        pos = c0 + off
        if pos <= k0_s:
            out_arr[off] = k0_g
            continue
        if pos >= kl_s:
            out_arr[off] = kl_g
            continue
        g_val = kl_g
        for i in range(len(knots) - 1):
            a_s = int(knots[i]["sample"])
            b_s = int(knots[i + 1]["sample"])
            if a_s <= pos <= b_s:
                a_g = float(knots[i]["gain"])
                b_g = float(knots[i + 1]["gain"])
                if b_s <= a_s or abs(b_g - a_g) < 1e-7:
                    g_val = a_g
                else:
                    t = (pos - a_s) / float(b_s - a_s)
                    s = t if knots[i + 1].get("curve", "scurve") == "linear" else (t * t * (3.0 - 2.0 * t))
                    g_val = a_g + (b_g - a_g) * s
                break
        out_arr[off] = g_val
    return out_arr


def _decode_full_pcm_f32le_48k_stereo(path: Path) -> bytes:
    cmd = [
        "ffmpeg",
        "-v",
        "error",
        "-i",
        str(path),
        "-map",
        "0:a:0",
        "-ar",
        str(SAMPLE_RATE_48K),
        "-ac",
        "2",
        "-f",
        "f32le",
        "-",
    ]
    res = subprocess.run(cmd, capture_output=True, check=False)
    if res.returncode != 0 or len(res.stdout) < 8:
        raise RuntimeError(f"FFmpeg f32le decode failed for {path}: {res.stderr.decode('utf-8', 'ignore')[:200]}")
    return res.stdout


class _ClipStreamReader:
    """
    Memory-bounded 48kHz stereo float32 clip reader:
    - Non-looping clips stream lazily via FFmpeg f32le stdout pipe (constant RAM even for 24h days!).
    - Looping clips (music bed / ambient room tone) decode once and render exact crossfaded loop phase
      seamlessly across arbitrary chunk boundaries (zero clicks at loop wrap or chunk edges).
    """

    def __init__(self, clip: dict[str, Any]) -> None:
        self.clip = clip
        self.path = Path(clip["sourcePath"])
        self.loop = bool(clip.get("loop"))
        self.source_in = int(clip.get("sourceInSample") or 0)
        self._proc: subprocess.Popen[bytes] | None = None
        self._eof = False
        self._loop_buf: Any = None  # numpy (N, 2) float32 or array('f')
        self._loop_len = 0
        self._loop_start = 0
        self._loop_end = 0
        self._xfade = 0
        self._pos = 0  # frames emitted since clip startSample

    def _ensure_open(self) -> None:
        if self.loop:
            if self._loop_buf is None:
                raw = _decode_full_pcm_f32le_48k_stereo(self.path)
                if _np is not None:
                    arr = _np.frombuffer(raw, dtype=_np.float32).reshape(-1, 2)
                    self._loop_buf = arr
                    self._loop_len = int(arr.shape[0])
                else:
                    arr = array("f")
                    arr.frombytes(raw)
                    self._loop_buf = arr
                    self._loop_len = len(arr) // 2
                if self._loop_len <= 0:
                    raise RuntimeError(f"Looping clip decoded to 0 frames: {self.path}")
                ls = max(0, min(self._loop_len - 1, int(self.clip.get("loopStartSample") or 0)))
                le = int(self.clip.get("loopEndSample") or 0)
                le = self._loop_len if le <= ls else min(self._loop_len, le)
                self._loop_start = ls
                self._loop_end = le
                span = max(1, le - ls)
                req_xf = max(0, int(self.clip.get("crossfadeSamples") or 0))
                self._xfade = min(req_xf, span // 4)
            return

        if self._proc is None and not self._eof:
            cmd = [
                "ffmpeg",
                "-v",
                "error",
                "-i",
                str(self.path),
                "-map",
                "0:a:0",
                "-ar",
                str(SAMPLE_RATE_48K),
                "-ac",
                "2",
                "-f",
                "f32le",
                "pipe:1",
            ]
            self._proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            if self.source_in > 0 and self._proc.stdout is not None:
                skip_bytes = self.source_in * 8
                while skip_bytes > 0:
                    got = self._proc.stdout.read(min(skip_bytes, 65536))
                    if not got:
                        break
                    skip_bytes -= len(got)

    def read_frames(self, count: int) -> Any:
        self._ensure_open()
        if self.loop:
            return self._read_loop_frames(count)
        assert self._proc is not None and self._proc.stdout is not None
        need_bytes = count * 8
        buf = bytearray()
        while len(buf) < need_bytes:
            chunk = self._proc.stdout.read(need_bytes - len(buf))
            if not chunk:
                self._eof = True
                break
            buf.extend(chunk)
        if len(buf) < need_bytes:
            buf.extend(bytes(need_bytes - len(buf)))
        self._pos += count
        if _np is not None:
            return _np.frombuffer(bytes(buf), dtype=_np.float32).reshape(count, 2)
        out = array("f")
        out.frombytes(bytes(buf))
        return out

    def _read_loop_frames(self, count: int) -> Any:
        """Seamless crossfaded loop synthesis across [loop_start, loop_end)."""
        ls = self._loop_start
        le = self._loop_end
        xf = self._xfade
        span = max(1, le - ls)
        eff_cycle = max(1, span - xf)

        if _np is not None:
            out = _np.empty((count, 2), dtype=_np.float32)
            pos_vec = _np.arange(self._pos, self._pos + count, dtype=_np.int64) + self.source_in
            if xf <= 0 or span <= 2:
                idx = ls + (pos_vec % span)
                out[:] = self._loop_buf[idx]
            else:
                cycle_pos = pos_vec % eff_cycle
                first_cycle = pos_vec < eff_cycle
                idx_main = ls + cycle_pos
                out[:] = self._loop_buf[idx_main]
                # Crossfade tail of previous cycle (le - xf .. le) into head of new cycle (ls .. ls + xf)
                in_xf = (~first_cycle) & (cycle_pos < xf)
                if _np.any(in_xf):
                    t = (cycle_pos[in_xf].astype(_np.float32) / float(xf)) * (math.pi * 0.5)
                    w_in = _np.sin(t)[:, None]
                    w_out = _np.cos(t)[:, None]
                    tail_idx = (le - xf) + cycle_pos[in_xf]
                    out[in_xf] = self._loop_buf[idx_main[in_xf]] * w_in + self._loop_buf[tail_idx] * w_out
            self._pos += count
            return out

        out = array("f", [0.0] * (count * 2))
        buf = self._loop_buf
        for i in range(count):
            p = self._pos + i + self.source_in
            if xf <= 0 or span <= 2:
                src_i = ls + (p % span)
                out[i * 2] = buf[src_i * 2]
                out[i * 2 + 1] = buf[src_i * 2 + 1]
            else:
                cp = p % eff_cycle
                src_i = ls + cp
                if p >= eff_cycle and cp < xf:
                    ang = (cp / float(xf)) * (math.pi * 0.5)
                    wi = math.sin(ang)
                    wo = math.cos(ang)
                    ti = (le - xf) + cp
                    out[i * 2] = buf[src_i * 2] * wi + buf[ti * 2] * wo
                    out[i * 2 + 1] = buf[src_i * 2 + 1] * wi + buf[ti * 2 + 1] * wo
                else:
                    out[i * 2] = buf[src_i * 2]
                    out[i * 2 + 1] = buf[src_i * 2 + 1]
        self._pos += count
        return out

    def close(self) -> None:
        if self._proc is not None:
            try:
                if self._proc.stdout:
                    self._proc.stdout.close()
                if self._proc.stderr:
                    self._proc.stderr.close()
                self._proc.terminate()
                self._proc.wait(timeout=3)
            except Exception:
                try:
                    self._proc.kill()
                except Exception:
                    pass
            self._proc = None


def _stream_compiled_clips_to_ffmpeg(
    clips: list[dict[str, Any]],
    total_samples: int,
    ffmpeg_stdin: Any,
    chunk_frames: int = SAMPLE_RATE_48K,
) -> None:
    """
    D4 Chunked float32 clip accumulator:
    Streams active clips over [0, total_samples) in chunk_frames windows (48k = 1s = 384 KB RAM),
    evaluates continuous S-curve gain envelopes across chunk edges, applies soft peak limiting
    in float32 (preventing s16 pre-clipping), and pipes s16le to FFmpeg.
    """
    ordered = sorted(clips, key=lambda c: (int(c["startSample"]), int(c["endSample"])))
    readers: dict[str, _ClipStreamReader] = {}
    try:
        cursor = 0
        while cursor < total_samples:
            c0 = cursor
            c1 = min(total_samples, cursor + chunk_frames)
            n = c1 - c0

            if _np is not None:
                acc = _np.zeros((n, 2), dtype=_np.float32)
            else:
                acc = array("f", [0.0] * (n * 2))

            for clip in ordered:
                cs = int(clip["startSample"])
                ce = int(clip["endSample"])
                cid = clip["clipId"]
                if ce <= c0:
                    if cid in readers:
                        readers.pop(cid).close()
                    continue
                if cs >= c1:
                    break

                ov0 = max(c0, cs)
                ov1 = min(c1, ce)
                ov_n = ov1 - ov0
                if ov_n <= 0:
                    continue

                reader = readers.get(cid)
                if reader is None:
                    reader = _ClipStreamReader(clip)
                    readers[cid] = reader
                pcm = reader.read_frames(ov_n)
                env = _eval_envelope_segment(clip.get("gainEnvelope") or [], ov0, ov1)

                dst_off = ov0 - c0
                if _np is not None:
                    acc[dst_off : dst_off + ov_n] += pcm * env[:, None]
                else:
                    for i in range(ov_n):
                        g = env[i]
                        di = (dst_off + i) * 2
                        acc[di] += pcm[i * 2] * g
                        acc[di + 1] += pcm[i * 2 + 1] * g

                if ov1 >= ce and cid in readers:
                    readers.pop(cid).close()

            # Soft peak limiter in float32 (threshold 0.95, ceiling < 0.99) -> s16le
            if _np is not None:
                abs_a = _np.abs(acc)
                over = abs_a > 0.95
                if _np.any(over):
                    acc[over] = _np.sign(acc[over]) * (0.95 + 0.04 * _np.tanh((abs_a[over] - 0.95) / 0.04))
                pcm_s16 = _np.clip(_np.rint(acc * 32767.0), -32768, 32767).astype("<i2")
                ffmpeg_stdin.write(pcm_s16.tobytes())
            else:
                out_h = array("h", [0] * (n * 2))
                for i in range(n * 2):
                    v = acc[i]
                    av = abs(v)
                    if av > 0.95:
                        v = math.copysign(0.95 + 0.04 * math.tanh((av - 0.95) / 0.04), v)
                    iv = int(round(v * 32767.0))
                    out_h[i] = 32767 if iv > 32767 else (-32768 if iv < -32768 else iv)
                ffmpeg_stdin.write(out_h.tobytes())

            cursor = c1
    finally:
        for r in readers.values():
            r.close()


def _resolve_approved_bed(
    conn_beds: list[dict[str, Any]],
    config: RadioConfig,
    direction: dict[str, Any],
    daypart: str,
) -> tuple[dict[str, Any] | None, Path | None, str | None]:
    """Resolve an approved, non-vocal instrumental music bed and verify file + content_hash."""
    req_bed_id = str(direction.get("bedId") or "").strip()
    candidates = [b for b in conn_beds if int(b.get("approved") or 0) == 1 and int(b.get("is_vocal") or 0) == 0]
    if req_bed_id:
        candidates = [b for b in candidates if b["bed_id"] == req_bed_id]
        if not candidates:
            return None, None, f"bed_not_approved_or_missing:{req_bed_id}"
    else:
        candidates = [
            b
            for b in candidates
            if not b.get("allowed_dayparts") or daypart in b.get("allowed_dayparts", [])
        ]
        if not candidates:
            return None, None, "no_approved_bed"

    for b in candidates:
        rel = str(b["rel_path"])
        p = Path(rel)
        resolved = p if p.is_absolute() else None
        if resolved is None:
            for root in (config.resolved_assets_dir, config.state_dir, config.music_dir):
                cand_p = root / rel
                if cand_p.is_file():
                    resolved = cand_p
                    break
        if resolved is None or not resolved.is_file():
            continue
        if b.get("content_hash") and sha256_file(resolved) != b["content_hash"]:
            continue
        return b, resolved, None
    return None, None, "bed_file_missing_or_hash_mismatch"


def _measure_pcm_samples_48k(path: Path) -> int:
    """Measure exact decoded 48kHz stereo sample count for a short WAV/voice asset."""
    return len(_decode_full_pcm_s16le_48k_stereo(path)) // 4


def compile_timeline_clips(
    *,
    config: RadioConfig,
    events: list[dict[str, Any]],
    tracks_by_id: dict[str, dict[str, Any]],
    lines_by_event: dict[str, list[dict[str, Any]]],
    approved_beds: list[dict[str, Any]],
    music_root: Path,
) -> dict[str, Any]:
    """
    D3 / E2 Single-Source 48kHz Integer-Sample Timeline Compiler.
    Compiles active events into exact integer 48kHz `clips[]`, `manifestEvents[]`, `cues[]`,
    `mixWindows[]`, `mixDecisions[]`, and `voiceDependencies[]` BEFORE any encoding happens!
    Supports:
      - dry: intentional dry voice (0 music overlap)
      - intro: next track enters at voiceEnd - x (sample #0 preserved, continuous into foreground)
      - outro: host enters at prevMusicEnd - x over verified safe outro (prev music never truncated)
      - bed: continuous approved instrumental music bed held steady across speech & inter-line pauses
      - parallel ambient B: overlays without advancing main cursor or breaking adjacency
      - exclusive B (stinger / timeAnnouncement / exclusive / tail / legacy {}): advances cursor & breaks adjacency
    """
    def _line_pause_samples(line_row: dict[str, Any], is_last: bool) -> int:
        if is_last:
            return 0
        raw_pms = line_row.get("pause_after_ms")
        pms = 320 if raw_pms is None else max(0, min(10000, int(raw_pms)))
        return (pms * SAMPLE_RATE_48K) // 1000

    # Step 1: Remove empty music_only L/P slots before adjacency resolution (D3 #3)
    active_events: list[dict[str, Any]] = []
    mix_decisions: list[dict[str, Any]] = []
    for ev in events:
        if ev["kind"] in ("L", "P"):
            ev_lines = lines_by_event.get(ev["event_id"], [])
            if not ev_lines:
                mix_decisions.append(
                    {
                        "eventId": ev["event_id"],
                        "kind": ev["kind"],
                        "action": "omitted_music_only_no_silence_hole",
                        "requestedMode": "music_only",
                        "appliedMode": "music_only",
                        "requestedMs": 0,
                        "effectiveMs": 0,
                        "sourceVersion": None,
                        "clampOrFallbackReason": None,
                    }
                )
                continue
        active_events.append(ev)

    clips: list[dict[str, Any]] = []
    manifest_events: list[dict[str, Any]] = []
    cues_out: list[dict[str, Any]] = []
    mix_windows: list[dict[str, Any]] = []
    voice_dependencies: list[dict[str, Any]] = []

    clip_seq = 0
    cursor_samples = 0
    pending_intro: dict[str, Any] | None = None
    last_music_entry: dict[str, Any] | None = None  # {event_id, clip, manifest_ev, audio_start, end_sample, safe_outro_ms, source_version}
    last_main_event_start = 0

    def _next_clip_id(role: str, eid: str) -> str:
        nonlocal clip_seq
        clip_seq += 1
        return f"clip-{clip_seq:05d}-{role}-{eid}"

    def _fmt_station_time(ms: int) -> str:
        hh = (ms // 3_600_000) % 24
        mm = (ms // 60_000) % 60
        ss = (ms // 1_000) % 60
        return f"{hh:02d}:{mm:02d}:{ss:02d}"

    for idx, ev in enumerate(active_events):
        ev_samples = int(ev["end_sample"]) - int(ev["start_sample"])
        if ev_samples <= 0 and ev["kind"] in ("M", "B"):
            continue

        if ev["kind"] == "M" and ev["track_id"] in tracks_by_id:
            tr = tracks_by_id[ev["track_id"]]
            track_file = music_root / tr["rel_path"]
            if not track_file.is_file():
                raise FileNotFoundError(f"Missing track file during timeline compile: {track_file}")

            # Exact sample count clamped to ev_samples (respecting actual decoded length)
            track_samples = ev_samples
            intro_overlap_s = 0
            host_eid_for_intro: str | None = None
            intro_duck_gain = _db_to_gain(-12.0)

            if pending_intro is not None and pending_intro["nextMusicEventId"] == ev["event_id"]:
                intro_overlap_s = min(int(pending_intro["overlapSamples"]), track_samples // 2)
                host_eid_for_intro = str(pending_intro["hostEventId"])
                intro_duck_gain = float(pending_intro["duckGain"])
                # Record exact effective overlap back onto host's mixDecision without clobbering compound FM modes!
                host_md = pending_intro["mixDecision"]
                is_compound = host_md.get("appliedMode") in ("bed_to_intro", "outro_to_intro")
                eff_intro_ms = (intro_overlap_s * 1000) // SAMPLE_RATE_48K
                if is_compound:
                    host_md["introOverlapMs"] = eff_intro_ms
                else:
                    host_md["effectiveMs"] = eff_intro_ms
                if intro_overlap_s <= 0:
                    host_md["appliedMode"] = "bed" if host_md.get("appliedMode") == "bed_to_intro" else ("outro" if host_md.get("appliedMode") == "outro_to_intro" else "dry")
                    host_md["clampOrFallbackReason"] = "music_too_short_for_intro_overlap"
                elif intro_overlap_s < int(pending_intro["rawRequestedSamples"]):
                    host_md["clampOrFallbackReason"] = host_md["clampOrFallbackReason"] or "clamped_to_safe_or_half_limit"
                pending_intro = None
            else:
                pending_intro = None

            if intro_overlap_s > 0:
                audio_start = cursor_samples - intro_overlap_s
                fg_start = cursor_samples
                audio_end = audio_start + track_samples
                # Smooth 600ms swell-in so the incoming track rises naturally under Sandrone's closing sentence!
                fade_in_s = min((600 * SAMPLE_RATE_48K) // 1000, max(1, intro_overlap_s // 3))
                rise_s = min((900 * SAMPLE_RATE_48K) // 1000, max(1, audio_end - fg_start))
                envelope = [
                    {"sample": audio_start, "gain": 0.0, "curve": "scurve"},
                    {"sample": audio_start + fade_in_s, "gain": intro_duck_gain, "curve": "scurve"},
                    {"sample": fg_start, "gain": intro_duck_gain, "curve": "hold"},
                    {"sample": fg_start + rise_s, "gain": 1.0, "curve": "scurve"},
                    {"sample": audio_end, "gain": 1.0, "curve": "hold"},
                ]
                mix_windows.append(
                    {
                        "mode": "intro",
                        "startMs": (audio_start * 1000) // SAMPLE_RATE_48K,
                        "endMs": (fg_start * 1000) // SAMPLE_RATE_48K,
                        "hostId": host_eid_for_intro,
                        "musicId": ev["event_id"],
                    }
                )
            else:
                audio_start = cursor_samples
                fg_start = cursor_samples
                audio_end = audio_start + track_samples
                envelope = [
                    {"sample": audio_start, "gain": 1.0, "curve": "hold"},
                    {"sample": audio_end, "gain": 1.0, "curve": "hold"},
                ]

            m_clip = {
                "clipId": _next_clip_id("music", ev["event_id"]),
                "role": "music",
                "eventId": ev["event_id"],
                "foregroundEventId": ev["event_id"],
                "sourcePath": str(track_file),
                "sourceId": str(ev["track_id"]),
                "sourceVersion": str(tr.get("content_hash") or ""),
                "sourceInSample": 0,
                "startSample": audio_start,
                "endSample": audio_end,
                "loop": False,
                "loopStartSample": 0,
                "loopEndSample": 0,
                "crossfadeSamples": 0,
                "gainEnvelope": envelope,
            }
            clips.append(m_clip)

            fg_start_ms = (fg_start * 1000) // SAMPLE_RATE_48K
            audio_start_ms = (audio_start * 1000) // SAMPLE_RATE_48K
            ev_end_ms = (audio_end * 1000) // SAMPLE_RATE_48K
            m_manifest = {
                "id": ev["event_id"],
                "kind": "M",
                "title": ev["title"],
                "subtitle": ev.get("subtitle"),
                "stationTime": _fmt_station_time(fg_start_ms),
                "startMs": fg_start_ms,
                "audioStartMs": audio_start_ms,
                "audioEndMs": ev_end_ms,
                "foregroundStartMs": fg_start_ms,
                "overlapIntroMs": (intro_overlap_s * 1000) // SAMPLE_RATE_48K,
                "overlapOutroMs": 0,
                "endMs": ev_end_ms,
                "credit": ev.get("subtitle"),
                "teaser": ev.get("teaser"),
                "isSpecial": bool(ev.get("is_special")),
                "spokenLines": [],
            }
            manifest_events.append(m_manifest)
            mix_decisions.append(
                {
                    "eventId": ev["event_id"],
                    "kind": "M",
                    "audioStartSample": audio_start,
                    "foregroundStartSample": fg_start,
                    "overlapSamples": intro_overlap_s,
                    "sourceVersion": str(tr.get("content_hash") or ""),
                }
            )
            last_main_event_start = fg_start
            cursor_samples = audio_end

            # Effective safe outro from frozen event or reviewed track metadata
            tr_safe_outro = int(ev.get("overlap_outro_ms") or 0)
            if tr_safe_outro <= 0 and int(tr.get("safety_reviewed") or 0) == 1:
                tr_safe_outro = int(tr.get("safe_outro_ms") or 0)
            last_music_entry = {
                "eventId": ev["event_id"],
                "clip": m_clip,
                "manifestEv": m_manifest,
                "audioStart": audio_start,
                "endSample": audio_end,
                "trackSamples": track_samples,
                "safeOutroMs": tr_safe_outro,
                "sourceVersion": str(tr.get("content_hash") or ""),
            }

        elif ev["kind"] == "B":
            direction = json.loads(ev.get("direction_json") or "{}")
            b_asset = _resolve_b_asset_path(config, direction)
            if b_asset is None:
                raise FileNotFoundError(f"B event {ev['event_id']} missing required audio asset")

            has_following = any(
                active_events[k]["kind"] in ("M", "L", "P") for k in range(idx + 1, len(active_events))
            )
            is_parallel = is_parallel_ambient_b_event(ev, has_following_active_event=has_following)

            if is_parallel:
                # D2 Case 4: Parallel ambient layer does NOT advance main cursor and does NOT break adjacency!
                amb_start = last_main_event_start
                amb_end = amb_start + ev_samples
                amb_gain = _db_to_gain(float(direction.get("ambientGainDb", -18.0)))
                fade_s = min((120 * SAMPLE_RATE_48K) // 1000, max(1, ev_samples // 6))
                clips.append(
                    {
                        "clipId": _next_clip_id("ambient", ev["event_id"]),
                        "role": "ambient",
                        "eventId": ev["event_id"],
                        "foregroundEventId": None,
                        "sourcePath": str(b_asset),
                        "sourceId": b_asset.name,
                        "sourceVersion": sha256_file(b_asset)[:16],
                        "sourceInSample": 0,
                        "startSample": amb_start,
                        "endSample": amb_end,
                        "loop": True,
                        "loopStartSample": 0,
                        "loopEndSample": 0,
                        "crossfadeSamples": (100 * SAMPLE_RATE_48K) // 1000,
                        "gainEnvelope": [
                            {"sample": amb_start, "gain": 0.0, "curve": "scurve"},
                            {"sample": amb_start + fade_s, "gain": amb_gain, "curve": "scurve"},
                            {"sample": amb_end - fade_s, "gain": amb_gain, "curve": "hold"},
                            {"sample": amb_end, "gain": 0.0, "curve": "scurve"},
                        ],
                    }
                )
                mix_decisions.append(
                    {
                        "eventId": ev["event_id"],
                        "kind": "B",
                        "role": "parallel_ambient",
                        "assetFile": b_asset.name,
                        "startSample": amb_start,
                        "endSample": amb_end,
                        "advancesTimeline": False,
                    }
                )
                # Note: do NOT clear pending_intro or last_music_entry — parallel ambient preserves adjacency!
            else:
                # Exclusive B (stinger / timeAnnouncement / exclusive / tailBalance / legacy {}):
                # breaks adjacency and advances main timeline cursor!
                pending_intro = None
                last_music_entry = None
                is_loop_b = bool(direction.get("intentionalRoomTone") or direction.get("tailBalance"))
                if not is_loop_b:
                    actual_b_s = _measure_pcm_samples_48k(b_asset)
                    if actual_b_s < ev_samples:
                        raise ValueError(
                            f"Non-looping B asset {b_asset.name} is too short ({actual_b_s} < {ev_samples} samples); refusing zero-padding"
                        )
                b_start = cursor_samples
                b_end = cursor_samples + ev_samples
                clips.append(
                    {
                        "clipId": _next_clip_id("stinger", ev["event_id"]),
                        "role": "stinger",
                        "eventId": ev["event_id"],
                        "foregroundEventId": ev["event_id"],
                        "sourcePath": str(b_asset),
                        "sourceId": b_asset.name,
                        "sourceVersion": sha256_file(b_asset)[:16],
                        "sourceInSample": 0,
                        "startSample": b_start,
                        "endSample": b_end,
                        "loop": is_loop_b,
                        "loopStartSample": 0,
                        "loopEndSample": 0,
                        "crossfadeSamples": (100 * SAMPLE_RATE_48K) // 1000 if is_loop_b else 0,
                        "gainEnvelope": [
                            {"sample": b_start, "gain": 1.0, "curve": "hold"},
                            {"sample": b_end, "gain": 1.0, "curve": "hold"},
                        ],
                    }
                )
                ev_start_ms = (b_start * 1000) // SAMPLE_RATE_48K
                ev_end_ms = (b_end * 1000) // SAMPLE_RATE_48K
                manifest_events.append(
                    {
                        "id": ev["event_id"],
                        "kind": "B",
                        "title": ev["title"],
                        "subtitle": ev.get("subtitle"),
                        "stationTime": _fmt_station_time(ev_start_ms),
                        "startMs": ev_start_ms,
                        "audioStartMs": ev_start_ms,
                        "audioEndMs": ev_end_ms,
                        "foregroundStartMs": ev_start_ms,
                        "endMs": ev_end_ms,
                        "credit": None,
                        "teaser": ev.get("teaser"),
                        "isSpecial": bool(ev.get("is_special")),
                        "spokenLines": [],
                    }
                )
                mix_decisions.append(
                    {
                        "eventId": ev["event_id"],
                        "kind": "B",
                        "role": "exclusive",
                        "assetFile": b_asset.name,
                        "samples": ev_samples,
                        "advancesTimeline": True,
                    }
                )
                last_main_event_start = b_start
                cursor_samples = b_end

        else:
            # Spoken slot ('L' or 'P')
            pending_intro = None
            ev_lines = lines_by_event.get(ev["event_id"], [])
            line_records: list[dict[str, Any]] = []
            speech_samples = 0
            for l_i, line in enumerate(ev_lines):
                wav_rel = line.get("wav_rel_path")
                wav_path = (config.state_dir / wav_rel) if wav_rel else None
                if not wav_path or not wav_path.is_file():
                    raise FileNotFoundError(f"Missing voice WAV during compile: {wav_rel}")
                line_samples = _measure_pcm_samples_48k(wav_path)
                if line_samples <= 0:
                    continue
                pause_s = _line_pause_samples(line, l_i == len(ev_lines) - 1)
                wav_sha = line.get("approved_wav_sha") or sha256_file(wav_path)
                voice_dependencies.append(
                    {
                        "lineId": line["line_id"],
                        "takeId": line.get("take_id"),
                        "cacheKey": line.get("take_cache_key"),
                        "wavRelPath": wav_rel,
                        "wavSha": wav_sha,
                        "reviewRun": line.get("approval_run"),
                    }
                )
                line_records.append(
                    {
                        "line": line,
                        "wavPath": wav_path,
                        "wavSha": wav_sha,
                        "samples": line_samples,
                        "pauseSamples": pause_s,
                    }
                )
                speech_samples += line_samples + pause_s

            if speech_samples <= 0:
                continue

            ev_dir = json.loads(ev.get("direction_json") or "{}")
            ev_budget = json.loads(ev.get("budget_json") or "{}")
            ev_brief = ev_budget.get("editorialBrief") if isinstance(ev_budget.get("editorialBrief"), dict) else {}
            prev_m, next_m, _ = find_audible_neighbors(active_events, idx)

            raw_mix_mode = ev_dir.get("mixMode")
            transition = ev_dir.get("transition")
            raw_req_ov = ev_dir.get("requestedOverlapMs")
            # STRICT D2 Case 3: missing/null/bool/negative requestedOverlapMs ALWAYS treated as 0 (NEVER default 2600!)
            if isinstance(raw_req_ov, bool) or raw_req_ov is None:
                req_ov_ms = 0
            else:
                try:
                    req_ov_ms = max(0, int(raw_req_ov))
                except Exception:
                    req_ov_ms = 0

            # Resolve requested mode (supports v5 FM compound bridges: bed_to_intro, outro_to_intro)
            if raw_mix_mode in ("dry", "intro", "outro", "bed", "bed_to_intro", "outro_to_intro"):
                requested_mode = str(raw_mix_mode)
            elif transition == "clean" or req_ov_ms <= 0:
                requested_mode = "dry"
            elif transition == "under_last_line" or (transition is None and req_ov_ms > 0):
                requested_mode = "intro"
            else:
                requested_mode = "dry"

            applied_mode = "dry"
            effective_ms = 0
            clamp_reason: str | None = None
            source_version: str | None = None
            v_start = cursor_samples
            outro_overlap_s = 0

            # Mode 1: OUTRO (or leading half of OUTRO_TO_INTRO)
            if requested_mode in ("outro", "outro_to_intro"):
                raw_outro_ms = ev_dir.get("outroOverlapMs")
                eff_req_outro_ms = (
                    max(0, int(raw_outro_ms))
                    if (raw_outro_ms is not None and not isinstance(raw_outro_ms, bool))
                    else req_ov_ms
                )
                if (
                    prev_m is None
                    or last_music_entry is None
                    or last_music_entry["eventId"] != prev_m["event_id"]
                ):
                    clamp_reason = "no_audible_previous_music"
                elif last_music_entry["safeOutroMs"] <= 0:
                    clamp_reason = "no_verified_safe_outro"
                elif eff_req_outro_ms <= 0:
                    clamp_reason = "requested_overlap_zero"
                else:
                    safe_out_s = (last_music_entry["safeOutroMs"] * SAMPLE_RATE_48K) // 1000
                    req_out_s = (eff_req_outro_ms * SAMPLE_RATE_48K) // 1000
                    cap_s = min(safe_out_s, last_music_entry["trackSamples"] // 2, speech_samples // 2 if requested_mode == "outro_to_intro" else speech_samples)
                    outro_overlap_s = min(req_out_s, cap_s)
                    if outro_overlap_s > 0:
                        applied_mode = "outro"
                        effective_ms = (outro_overlap_s * 1000) // SAMPLE_RATE_48K
                        source_version = last_music_entry["sourceVersion"]
                        if outro_overlap_s < req_out_s:
                            clamp_reason = "clamped_to_safe_outro_limit"
                        v_start = last_music_entry["endSample"] - outro_overlap_s
                        # Duck previous music smoothly without truncating its outro tail!
                        pm_clip = last_music_entry["clip"]
                        pm_end = last_music_entry["endSample"]
                        duck_g = _db_to_gain(float(ev_dir.get("duckDb", -12.0)))
                        ramp_down_s = min((200 * SAMPLE_RATE_48K) // 1000, max(1, (v_start - last_music_entry["audioStart"]) // 2))
                        fade_out_s = min((180 * SAMPLE_RATE_48K) // 1000, max(1, outro_overlap_s // 4))
                        # Trim previous trailing unity hold knot and splice smooth duck + fade-out
                        base_knots = [k for k in pm_clip["gainEnvelope"] if int(k["sample"]) < (v_start - ramp_down_s)]
                        base_knots.extend(
                            [
                                {"sample": v_start - ramp_down_s, "gain": 1.0, "curve": "hold"},
                                {"sample": v_start, "gain": duck_g, "curve": "scurve"},
                                {"sample": pm_end - fade_out_s, "gain": duck_g, "curve": "hold"},
                                {"sample": pm_end, "gain": 0.0, "curve": "scurve"},
                            ]
                        )
                        pm_clip["gainEnvelope"] = base_knots
                        # Update previous music foreground endMs -> v_start while keeping audioEndMs = pm_end!
                        last_music_entry["manifestEv"]["endMs"] = (v_start * 1000) // SAMPLE_RATE_48K
                        last_music_entry["manifestEv"]["overlapOutroMs"] = effective_ms
                        mix_windows.append(
                            {
                                "mode": "outro",
                                "startMs": (v_start * 1000) // SAMPLE_RATE_48K,
                                "endMs": (pm_end * 1000) // SAMPLE_RATE_48K,
                                "hostId": ev["event_id"],
                                "musicId": prev_m["event_id"],
                            }
                        )
                    else:
                        clamp_reason = "outro_window_too_short"

            v_end = v_start + speech_samples

            # Emit exact voice clips and exact sample-aligned subtitle cues
            offset_in_slot = 0
            for lr in line_records:
                ln = lr["line"]
                ls = lr["samples"]
                c_s = v_start + offset_in_slot
                c_e = c_s + ls
                clips.append(
                    {
                        "clipId": _next_clip_id("voice", ln["line_id"]),
                        "role": "voice",
                        "eventId": ev["event_id"],
                        "foregroundEventId": ev["event_id"],
                        "sourcePath": str(lr["wavPath"]),
                        "sourceId": str(ln.get("take_id") or ln["line_id"]),
                        "sourceVersion": str(lr["wavSha"])[:16],
                        "sourceInSample": 0,
                        "startSample": c_s,
                        "endSample": c_e,
                        "loop": False,
                        "loopStartSample": 0,
                        "loopEndSample": 0,
                        "crossfadeSamples": 0,
                        "gainEnvelope": [
                            {"sample": c_s, "gain": 1.0, "curve": "hold"},
                            {"sample": c_e, "gain": 1.0, "curve": "hold"},
                        ],
                    }
                )
                c_start_ms = (c_s * 1000) // SAMPLE_RATE_48K
                c_end_ms = (c_e * 1000) // SAMPLE_RATE_48K
                cues_out.append(
                    {
                        "id": ln["line_id"],
                        "eventId": ev["event_id"],
                        "startMs": c_start_ms,
                        "spokenEndMs": c_end_ms,
                        "hideMs": c_end_ms + 300,
                        "text": ln["display_text"],
                    }
                )
                offset_in_slot += ls + lr["pauseSamples"]

            # Pre-compute incoming intro overlap for intro / bed_to_intro / outro_to_intro
            computed_intro_overlap_s = 0
            computed_intro_raw_req_s = 0
            intro_clamp_note: str | None = None
            if requested_mode in ("intro", "bed_to_intro", "outro_to_intro"):
                raw_intro_ms = ev_dir.get("introOverlapMs")
                eff_req_intro_ms = (
                    max(0, int(raw_intro_ms))
                    if (raw_intro_ms is not None and not isinstance(raw_intro_ms, bool))
                    else req_ov_ms
                )
                if next_m is None:
                    intro_clamp_note = "no_audible_next_music"
                elif requested_mode == "intro" and transition == "clean":
                    intro_clamp_note = "transition_clean_forbids_overlap"
                else:
                    safe_intro_ms = int(next_m.get("overlap_intro_ms") or 0)
                    if safe_intro_ms <= 0:
                        tr_n = tracks_by_id.get(next_m["track_id"]) or {}
                        if int(tr_n.get("safety_reviewed") or 0) == 1:
                            safe_intro_ms = int(tr_n.get("intro_safe_ms") or 0)
                    brief_cap_ms = (
                        int(ev_brief["maxOverlapMs"])
                        if ("maxOverlapMs" in ev_brief and ev_brief["maxOverlapMs"] is not None)
                        else safe_intro_ms
                    )
                    eff_cap_ms = min(safe_intro_ms, brief_cap_ms) if ev_brief else safe_intro_ms
                    if eff_cap_ms <= 0:
                        intro_clamp_note = "safe_intro_or_brief_cap_zero"
                    elif eff_req_intro_ms <= 0:
                        intro_clamp_note = "requested_overlap_zero"
                    else:
                        computed_intro_raw_req_s = (eff_req_intro_ms * SAMPLE_RATE_48K) // 1000
                        max_intro_s = min((eff_cap_ms * SAMPLE_RATE_48K) // 1000, speech_samples // 2)
                        computed_intro_overlap_s = min(computed_intro_raw_req_s, max_intro_s)
                        if computed_intro_overlap_s <= 0:
                            intro_clamp_note = "speech_too_short_for_overlap"
                        elif computed_intro_overlap_s < computed_intro_raw_req_s:
                            intro_clamp_note = "clamped_to_safe_intro_or_half_speech"

            # Mode 2: BED (pure bed, bed_to_intro, or optional middle bridge inside long outro_to_intro)
            bed_applied = False
            if requested_mode in ("bed", "bed_to_intro") or (
                requested_mode == "outro_to_intro"
                and (v_end - computed_intro_overlap_s) - (v_start + outro_overlap_s) > (2 * SAMPLE_RATE_48K)
            ):
                bed_row, bed_path, bed_err = _resolve_approved_bed(
                    approved_beds, config, ev_dir, str(ev.get("daypart") or "night")
                )
                if bed_row is None or bed_path is None:
                    if requested_mode in ("bed", "bed_to_intro") and ev_dir.get("promisesBedPlaying"):
                        raise PreflightBlockedError(
                            [f"Slot {ev['event_id']} script promises active bed but {bed_err}"]
                        )
                    if requested_mode == "bed":
                        applied_mode = "dry"
                        clamp_reason = bed_err or "no_approved_bed"
                else:
                    bed_applied = True
                    bed_source_ver = f"{bed_row['bed_id']}:{bed_row['version']}:{str(bed_row['content_hash'])[:12]}"
                    bed_duck_db = float(ev_dir.get("bedDuckDb", bed_row.get("target_duck_db", -17.0)))
                    bed_duck_gain = _db_to_gain(bed_duck_db)

                    if requested_mode == "outro_to_intro" and outro_overlap_s > 0:
                        # Crossfade bed IN as previous music outro ends!
                        bed_start = max(v_start, v_start + outro_overlap_s - (800 * SAMPLE_RATE_48K) // 1000)
                        fade_in_s = (900 * SAMPLE_RATE_48K) // 1000
                    else:
                        bed_start = v_start
                        fade_in_s = min((220 * SAMPLE_RATE_48K) // 1000, max(1, speech_samples // 8))

                    if computed_intro_overlap_s > 0 and requested_mode in ("bed_to_intro", "outro_to_intro"):
                        # Smoothly crossfade bed OUT as next song's intro swells in under Sandrone's closing sentence!
                        intro_entry = v_end - computed_intro_overlap_s
                        xfade_out_s = min((1200 * SAMPLE_RATE_48K) // 1000, max(1, computed_intro_overlap_s // 2))
                        bed_end = min(v_end, intro_entry + xfade_out_s)
                        fade_out_s = xfade_out_s
                    else:
                        bed_end = v_end
                        fade_out_s = min((350 * SAMPLE_RATE_48K) // 1000, max(1, (bed_end - bed_start) // 8))

                    if bed_end - bed_start > (fade_in_s + fade_out_s + 240):
                        clips.append(
                            {
                                "clipId": _next_clip_id("bed", ev["event_id"]),
                                "role": "bed",
                                "eventId": ev["event_id"],
                                "foregroundEventId": None,
                                "sourcePath": str(bed_path),
                                "sourceId": str(bed_row["bed_id"]),
                                "sourceVersion": bed_source_ver,
                                "sourceInSample": 0,
                                "startSample": bed_start,
                                "endSample": bed_end,
                                "loop": True,
                                "loopStartSample": int(bed_row.get("loop_start_sample") or 0),
                                "loopEndSample": int(bed_row.get("loop_end_sample") or 0),
                                "crossfadeSamples": (int(bed_row.get("crossfade_ms") or 200) * SAMPLE_RATE_48K) // 1000,
                                # Constant gain across speech & inter-line pauses -> ZERO pumping!
                                "gainEnvelope": [
                                    {"sample": bed_start, "gain": 0.0, "curve": "scurve"},
                                    {"sample": bed_start + fade_in_s, "gain": bed_duck_gain, "curve": "scurve"},
                                    {"sample": bed_end - fade_out_s, "gain": bed_duck_gain, "curve": "hold"},
                                    {"sample": bed_end, "gain": 0.0, "curve": "scurve"},
                                ],
                            }
                        )
                        mix_windows.append(
                            {
                                "mode": "bed",
                                "startMs": (bed_start * 1000) // SAMPLE_RATE_48K,
                                "endMs": (bed_end * 1000) // SAMPLE_RATE_48K,
                                "hostId": ev["event_id"],
                                "musicId": None,
                                "bedId": str(bed_row["bed_id"]),
                            }
                        )
                        if requested_mode in ("bed", "bed_to_intro"):
                            applied_mode = "bed"
                            effective_ms = ((bed_end - bed_start) * 1000) // SAMPLE_RATE_48K
                            source_version = bed_source_ver

            # Mode 3: INTRO (standalone intro, trailing half of bed_to_intro, or trailing half of outro_to_intro)
            host_mix_decision = {
                "eventId": ev["event_id"],
                "kind": ev["kind"],
                "requestedMode": requested_mode,
                "appliedMode": applied_mode,
                "requestedMs": req_ov_ms if requested_mode in ("intro", "outro") else (
                    (speech_samples * 1000) // SAMPLE_RATE_48K if requested_mode in ("bed", "bed_to_intro", "outro_to_intro") else 0
                ),
                "effectiveMs": effective_ms,
                "sourceVersion": source_version,
                "clampOrFallbackReason": clamp_reason,
            }

            if requested_mode in ("intro", "bed_to_intro", "outro_to_intro"):
                if computed_intro_overlap_s > 0 and next_m is not None:
                    tr_n = tracks_by_id.get(next_m["track_id"]) or {}
                    if requested_mode == "intro":
                        host_mix_decision["appliedMode"] = "intro"
                        host_mix_decision["effectiveMs"] = (computed_intro_overlap_s * 1000) // SAMPLE_RATE_48K
                        host_mix_decision["sourceVersion"] = str(tr_n.get("content_hash") or "")
                        host_mix_decision["clampOrFallbackReason"] = intro_clamp_note
                    elif requested_mode == "bed_to_intro":
                        host_mix_decision["appliedMode"] = "bed_to_intro" if bed_applied else "intro"
                        host_mix_decision["effectiveMs"] = (speech_samples * 1000) // SAMPLE_RATE_48K if bed_applied else (computed_intro_overlap_s * 1000) // SAMPLE_RATE_48K
                        host_mix_decision["introOverlapMs"] = (computed_intro_overlap_s * 1000) // SAMPLE_RATE_48K
                        host_mix_decision["clampOrFallbackReason"] = intro_clamp_note
                    else:  # outro_to_intro
                        host_mix_decision["appliedMode"] = "outro_to_intro" if outro_overlap_s > 0 else ("bed_to_intro" if bed_applied else "intro")
                        host_mix_decision["introOverlapMs"] = (computed_intro_overlap_s * 1000) // SAMPLE_RATE_48K
                        host_mix_decision["outroOverlapMs"] = (outro_overlap_s * 1000) // SAMPLE_RATE_48K
                        host_mix_decision["effectiveMs"] = (speech_samples * 1000) // SAMPLE_RATE_48K if bed_applied else ((outro_overlap_s + computed_intro_overlap_s) * 1000) // SAMPLE_RATE_48K
                        host_mix_decision["clampOrFallbackReason"] = intro_clamp_note or clamp_reason
                    pending_intro = {
                        "hostEventId": ev["event_id"],
                        "nextMusicEventId": next_m["event_id"],
                        "overlapSamples": computed_intro_overlap_s,
                        "rawRequestedSamples": computed_intro_raw_req_s,
                        "duckGain": _db_to_gain(float(ev_dir.get("duckDb", -12.0))),
                        "mixDecision": host_mix_decision,
                    }
                elif requested_mode == "intro":
                    host_mix_decision["clampOrFallbackReason"] = intro_clamp_note
                elif requested_mode == "bed_to_intro" and intro_clamp_note:
                    host_mix_decision["clampOrFallbackReason"] = f"bed_only_fallback:{intro_clamp_note}"

            mix_decisions.append(host_mix_decision)

            ev_start_ms = (v_start * 1000) // SAMPLE_RATE_48K
            ev_end_ms = (v_end * 1000) // SAMPLE_RATE_48K
            manifest_events.append(
                {
                    "id": ev["event_id"],
                    "kind": ev["kind"],
                    "title": ev["title"],
                    "subtitle": ev.get("subtitle"),
                    "stationTime": _fmt_station_time(ev_start_ms),
                    "startMs": ev_start_ms,
                    "audioStartMs": ev_start_ms,
                    "audioEndMs": ev_end_ms,
                    "foregroundStartMs": ev_start_ms,
                    "endMs": ev_end_ms,
                    "mixMode": host_mix_decision["appliedMode"],
                    "credit": None,
                    "teaser": ev.get("teaser"),
                    "isSpecial": bool(ev.get("is_special")),
                    "spokenLines": [lr["line"]["display_text"] for lr in line_records],
                }
            )
            last_main_event_start = v_start
            cursor_samples = max(cursor_samples, v_end)
            last_music_entry = None

    # Total samples covers the max endSample of all compiled clips (at least cursor_samples)
    total_samples = max(cursor_samples, max((int(c["endSample"]) for c in clips), default=0))
    return {
        "clips": clips,
        "manifestEvents": manifest_events,
        "cues": cues_out,
        "mixWindows": mix_windows,
        "mixDecisions": mix_decisions,
        "voiceDependencies": voice_dependencies,
        "totalSamples": total_samples,
    }


def _decode_full_pcm_s16le_48k_stereo(path: Path) -> bytes:
    cmd = [
        "ffmpeg",
        "-v",
        "error",
        "-i",
        str(path),
        "-map",
        "0:a:0",
        "-ar",
        str(SAMPLE_RATE_48K),
        "-ac",
        "2",
        "-f",
        "s16le",
        "-",
    ]
    res = subprocess.run(cmd, capture_output=True, check=False)
    if res.returncode != 0 or len(res.stdout) < 4:
        raise RuntimeError(f"FFmpeg decode failed for {path}: {res.stderr.decode('utf-8', 'ignore')[:200]}")
    return res.stdout


def _decode_b_asset_pcm(path: Path, target_samples: int, loop_if_short: bool = False) -> bytes:
    """
    Decode a B-event asset at 48kHz stereo s16le WITHOUT pre-padding zeros:
    - If shorter than target_samples and loop_if_short=True (e.g. room_tone), seamlessly loop raw audio.
    - If shorter than target_samples and loop_if_short=False, raise ValueError instead of injecting silence.
    """
    raw = _decode_full_pcm_s16le_48k_stereo(path)
    need_bytes = target_samples * 4
    if len(raw) >= need_bytes:
        return raw[:need_bytes]
    if not raw:
        raise RuntimeError(f"B asset decoded to 0 bytes: {path}")
    if loop_if_short:
        chunks = []
        rem = need_bytes
        while rem > 0:
            take = min(rem, len(raw))
            chunks.append(raw[:take])
            rem -= take
        return b"".join(chunks)
    raise ValueError(
        f"Non-looping B asset {path.name} is too short ({len(raw) // 4} < {target_samples} samples); refusing zero-padding"
    )


def preflight_production_plan(
    config: RadioConfig,
    service_date: str,
    revision: str,
    source_root: Path | None = None,
    allow_short_test: bool = False,
    allow_rendering_recovery: bool = False,
) -> PreflightResult:
    """
    Strictly READ-ONLY preflight gate before any production render:
    - Never mutates day_plans.status.
    - Requires day_plans.status == 'validated' (rejects draft, scripted, awaiting_voice, preview_voiced, failed).
    - Requires contiguous events covering exact expected service day samples (unless allow_short_test=True for audition).
    - Verifies every music track file exists & matches content_hash.
    - Verifies every B event resolves to a real decodable audio asset (a B-only day with no audio asset is blocked!).
    - Verifies every spoken event (L/P) that is NOT explicitly music_only has all lines voiced,
      publishable=1 on both plan_lines and voice_takes, matching script_hash, and decodable WAV.
    """
    reasons: list[str] = []
    music_root = source_root or config.music_dir
    init_db(config.db_path)

    conn = connect_db(config.db_path)
    try:
        plan = conn.execute(
            "SELECT * FROM day_plans WHERE service_date = ? AND revision = ?",
            (service_date, revision),
        ).fetchone()
        if not plan:
            return PreflightResult(False, service_date, revision, [f"DayPlan {service_date}/{revision} not found"])

        allowed_statuses = ("validated", "rendering") if allow_rendering_recovery else ("validated",)
        if plan["status"] not in allowed_statuses:
            reasons.append(
                f"DayPlan status is '{plan['status']}', required 'validated' for production render"
            )

        events = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM plan_events WHERE service_date = ? AND revision = ? ORDER BY seq ASC",
                (service_date, revision),
            ).fetchall()
        ]
        if not events:
            reasons.append("DayPlan has zero events")
            return PreflightResult(False, service_date, revision, reasons)

        # Contiguity & full-day duration verification
        if not allow_short_test:
            _, _, expected_samples = compute_service_day_bounds(service_date, plan["timezone"])
            if events[0]["start_sample"] != 0:
                reasons.append(f"First event starts at sample {events[0]['start_sample']} != 0")
            if events[-1]["end_sample"] != expected_samples:
                reasons.append(
                    f"Plan total samples {events[-1]['end_sample']} != expected {expected_samples}"
                )
        for i in range(1, len(events)):
            if events[i]["start_sample"] != events[i - 1]["end_sample"]:
                reasons.append(
                    f"Non-contiguous boundary between seq {events[i-1]['seq']} and {events[i]['seq']}"
                )

        # Verify every music track exists & matches content_hash, and every B event has a real asset
        tracks = {
            r["id"]: dict(r)
            for r in conn.execute(
                """
                SELECT t.id, t.rel_path, t.content_hash, t.playable,
                       rv.id AS rv_id, rv.local_availability, rv.owner_approval, rv.playout_eligibility
                FROM tracks t
                LEFT JOIN recording_versions rv ON rv.id = t.id
                """
            ).fetchall()
        }
        checked_track_hashes: dict[str, bool] = {}
        has_playable_content = False
        for ev in events:
            if ev["kind"] == "M":
                has_playable_content = True
                tid = ev["track_id"]
                tr = tracks.get(tid)
                if not tr or not tr["playable"]:
                    reasons.append(f"Event {ev['event_id']} references missing/unplayable track {tid}")
                    continue
                if tr.get("rv_id") is not None and (
                    tr.get("local_availability") != "available"
                    or tr.get("owner_approval") != "approved"
                    or tr.get("playout_eligibility") != "eligible"
                ):
                    reasons.append(
                        f"Event {ev['event_id']} recording {tid} not eligible "
                        f"(availability={tr.get('local_availability')}, approval={tr.get('owner_approval')}, eligibility={tr.get('playout_eligibility')})"
                    )
                    continue
                tpath = music_root / tr["rel_path"]
                if not tpath.is_file():
                    reasons.append(f"Track file missing on disk for {ev['event_id']}: {tr['rel_path']}")
                    continue
                if tid not in checked_track_hashes:
                    actual_hash = sha256_file(tpath)
                    checked_track_hashes[tid] = actual_hash == tr["content_hash"]
                if not checked_track_hashes[tid]:
                    reasons.append(f"Track content_hash mismatch for {tr['rel_path']}")
            elif ev["kind"] == "B":
                direction = json.loads(ev.get("direction_json") or "{}")
                b_asset = _resolve_b_asset_path(config, direction)
                if b_asset is None:
                    reasons.append(
                        f"B event {ev['event_id']} missing required audio asset (no stinger/room-tone file configured)"
                    )
                else:
                    has_playable_content = True

        # Verify spoken lines & voice takes (unified with local tts_reviews approval & WAV SHA check)
        from .tts_exchange import verify_take_local_approval

        lines = [
            dict(r)
            for r in conn.execute(
                """
                SELECT pl.*, vt.cache_key AS take_cache_key, vt.wav_rel_path,
                       vt.publishable AS take_publishable, vt.script_hash AS take_script_hash
                FROM plan_lines pl
                LEFT JOIN voice_takes vt ON vt.take_id = pl.take_id
                WHERE pl.service_date = ? AND pl.revision = ?
                ORDER BY pl.event_id ASC, pl.seq ASC
                """,
                (service_date, revision),
            ).fetchall()
        ]
        lines_by_ev: dict[str, list[dict[str, Any]]] = {}
        for l in lines:
            lines_by_ev.setdefault(l["event_id"], []).append(l)

        # Unified read-only script readiness check (G2: shared with editor/voice/worker)
        from .deepseek_editor import assess_script_readiness
        script_readiness = assess_script_readiness(conn, service_date, revision)
        for bad in script_readiness["invalidSlots"]:
            reasons.append(f"Spoken event {bad['slotId']} failed editorial validation ({','.join(bad['reasons'])})")
        for miss_id in script_readiness["missingSlots"]:
            reasons.append(f"Spoken event {miss_id} has no lines and is not explicit music_only")

        for ev in events:
            if ev["kind"] not in ("L", "P"):
                continue
            ev_lines = lines_by_ev.get(ev["event_id"], [])
            if not ev_lines:
                continue
            has_playable_content = True
            for l in ev_lines:
                if l["status"] != "voiced" or not l["take_id"]:
                    reasons.append(f"Line {l['line_id']} missing voiced take (status={l['status']})")
                    continue
                if l["publishable"] != 1 or l["take_publishable"] != 1:
                    reasons.append(f"Line {l['line_id']} is marked publishable=0 (preview/unapproved candidate)")
                if l["take_script_hash"] != l["script_hash"]:
                    reasons.append(f"Line {l['line_id']} take script_hash mismatch")
                wav_rel = l.get("wav_rel_path")
                if not wav_rel or not (config.state_dir / wav_rel).is_file():
                    reasons.append(f"Line {l['line_id']} WAV missing on disk: {wav_rel}")
                elif l.get("take_cache_key"):
                    ok_rev, rev_reason = verify_take_local_approval(
                        conn, config.state_dir, l["take_cache_key"], wav_rel
                    )
                    if not ok_rev:
                        reasons.append(f"Line {l['line_id']} lacks valid local TTS approval ({rev_reason})")

        if not has_playable_content:
            reasons.append("DayPlan contains no playable music, voice, or verified B audio assets")
    finally:
        conn.close()

    return PreflightResult(ok=len(reasons) == 0, service_date=service_date, revision=revision, reasons=reasons)


@dataclass
class RenderPlanResult:
    service_date: str
    revision: str
    media_path: Path
    duration_ms: int
    render_seconds: float
    loudness_lufs: float | None
    true_peak_dbtp: float | None
    sample_rate: int
    broadcast_tier: str


def _decode_to_pcm_s16le_48k_stereo(path: Path, max_samples: int) -> bytes:
    max_sec = max_samples / SAMPLE_RATE_48K
    cmd = [
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        "error",
        "-i",
        str(path),
        "-t",
        f"{max_sec:.6f}",
        "-ar",
        str(SAMPLE_RATE_48K),
        "-ac",
        "2",
        "-f",
        "s16le",
        "pipe:1",
    ]
    res = subprocess.run(cmd, capture_output=True, check=False)
    if res.returncode != 0:
        raise RuntimeError(f"FFmpeg decode failed for {path.name}: {res.stderr.decode('utf-8', 'ignore')}")
    expected_bytes = max_samples * 4
    raw = res.stdout
    if len(raw) >= expected_bytes:
        return raw[:expected_bytes]
    return raw + bytes(expected_bytes - len(raw))


def _load_recent_cooldown_maps(
    conn: Any,
    service_date: str,
    day_start_ms: int,
) -> tuple[dict[str, int], dict[str, int], dict[str, int]]:
    """Load recording/work/artist cooldown timestamps from play_history and previous published day."""
    from datetime import timedelta as _td

    last_rec: dict[str, int] = {}
    last_work: dict[str, int] = {}
    last_artist: dict[str, int] = {}
    for h in conn.execute(
        "SELECT recording_key, work_key, artist, played_at_ms FROM play_history WHERE played_at_ms >= ? AND played_at_ms < ?",
        (day_start_ms - RECORDING_COOLDOWN_MS, day_start_ms),
    ).fetchall():
        ts = int(h["played_at_ms"])
        last_rec[h["recording_key"]] = max(last_rec.get(h["recording_key"], -10**15), ts)
        last_work[h["work_key"]] = max(last_work.get(h["work_key"], -10**15), ts)
        last_artist[h["artist"]] = max(last_artist.get(h["artist"], -10**15), ts)

    prev_date = (datetime.strptime(service_date, "%Y-%m-%d") - _td(days=1)).strftime("%Y-%m-%d")
    prev_pub = conn.execute(
        "SELECT revision, day_start_ms FROM published_days WHERE service_date = ?",
        (prev_date,),
    ).fetchone()
    if prev_pub:
        p_start = int(prev_pub["day_start_ms"])
        for pev in conn.execute(
            """
            SELECT pe.start_sample, t.recording_key, t.work_key, t.artist
            FROM plan_events pe JOIN tracks t ON t.id = pe.track_id
            WHERE pe.service_date = ? AND pe.revision = ? AND pe.kind = 'M'
            """,
            (prev_date, prev_pub["revision"]),
        ).fetchall():
            ts = p_start + (int(pev["start_sample"]) * 1000) // SAMPLE_RATE_48K
            if day_start_ms - RECORDING_COOLDOWN_MS <= ts < day_start_ms:
                last_rec[pev["recording_key"]] = max(last_rec.get(pev["recording_key"], -10**15), ts)
                last_work[pev["work_key"]] = max(last_work.get(pev["work_key"], -10**15), ts)
                last_artist[pev["artist"]] = max(last_artist.get(pev["artist"], -10**15), ts)
    return last_rec, last_work, last_artist


def _select_policy_compliant_fillers(
    *,
    deficit_samples: int,
    base_end_sample: int,
    day_start_ms: int,
    pool_fillers: list[dict[str, Any]],
    active_events: list[dict[str, Any]],
    tracks_by_id: dict[str, dict[str, Any]],
    music_root: Path,
    last_rec_ms: dict[str, int],
    last_work_ms: dict[str, int],
    last_artist_ms: dict[str, int],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int, list[dict[str, Any]]]:
    """
    E2 #3 Policy-Compliant Filler Selector:
    Re-verifies every filler candidate against file existence, content_hash, allowed_dayparts
    at the actual insertion time, and recording/work/artist cooldowns (including all already-scheduled
    music in this plan + play_history + yesterday's published day). NEVER replays recently aired tracks
    or violates allowed_dayparts!
    """
    # Seed same-day cooldowns from already-scheduled music events
    rec_ms = dict(last_rec_ms)
    work_ms = dict(last_work_ms)
    artist_ms = dict(last_artist_ms)
    used_tids: set[str] = set()
    for ev in active_events:
        if ev["kind"] == "M" and ev.get("track_id"):
            tid = str(ev["track_id"])
            used_tids.add(tid)
            tr = tracks_by_id.get(tid) or {}
            ev_ts = day_start_ms + (int(ev.get("start_sample") or 0) * 1000) // SAMPLE_RATE_48K
            if tr.get("recording_key"):
                rec_ms[tr["recording_key"]] = max(rec_ms.get(tr["recording_key"], -10**15), ev_ts)
            if tr.get("work_key"):
                work_ms[tr["work_key"]] = max(work_ms.get(tr["work_key"], -10**15), ev_ts)
            if tr.get("artist"):
                artist_ms[tr["artist"]] = max(artist_ms.get(tr["artist"], -10**15), ev_ts)

    chosen_events: list[dict[str, Any]] = []
    decisions: list[dict[str, Any]] = []
    rejected_log: list[dict[str, Any]] = []
    rem = deficit_samples
    cur_sample = base_end_sample
    filler_idx = 0

    for cand in pool_fillers:
        if rem <= 0:
            break
        cid = str(cand["id"])
        c_dur = int(cand["duration_samples_48k"])
        if c_dur <= 0 or c_dur > rem:
            rejected_log.append({"trackId": cid, "reason": "duration_exceeds_deficit"})
            continue

        cur_sec = cur_sample // SAMPLE_RATE_48K
        cur_min = int((cur_sec // 60) % 1440)
        cur_dp = daypart_for_minute(cur_min)
        cur_ms = day_start_ms + (cur_sample * 1000) // SAMPLE_RATE_48K

        if not _daypart_matches(cand.get("allowed_dayparts") or [], cur_dp):
            rejected_log.append({"trackId": cid, "reason": f"daypart_forbidden:{cur_dp}"})
            continue
        if cid in used_tids or (cur_ms - rec_ms.get(cand["recording_key"], -10**15)) < RECORDING_COOLDOWN_MS:
            rejected_log.append({"trackId": cid, "reason": "recording_cooldown_violation"})
            continue
        if (cur_ms - work_ms.get(cand["work_key"], -10**15)) < WORK_COOLDOWN_MS:
            rejected_log.append({"trackId": cid, "reason": "work_cooldown_violation"})
            continue
        if (cur_ms - artist_ms.get(cand["artist"], -10**15)) < ARTIST_COOLDOWN_MS:
            rejected_log.append({"trackId": cid, "reason": "artist_cooldown_violation"})
            continue

        tfile = music_root / cand["rel_path"]
        if not tfile.is_file():
            rejected_log.append({"trackId": cid, "reason": "file_missing"})
            continue
        if cand.get("content_hash") and sha256_file(tfile) != cand["content_hash"]:
            rejected_log.append({"trackId": cid, "reason": "content_hash_mismatch"})
            continue

        filler_idx += 1
        ev_id = f"M-fill-{filler_idx:03d}"
        chosen_events.append(
            {
                "event_id": ev_id,
                "kind": "M",
                "daypart": cur_dp,
                "title": cand["title"],
                "subtitle": cand["artist"],
                "track_id": cid,
                "start_sample": cur_sample,
                "end_sample": cur_sample + c_dur,
                "overlap_intro_ms": 0,
                "teaser": None,
                "direction_json": json.dumps({"balancedFiller": True}),
                "is_special": 0,
            }
        )
        decisions.append(
            {
                "eventId": ev_id,
                "action": "balanced_filler_track",
                "trackId": cid,
                "daypart": cur_dp,
                "samples": c_dur,
            }
        )
        used_tids.add(cid)
        rec_ms[cand["recording_key"]] = cur_ms
        work_ms[cand["work_key"]] = cur_ms
        artist_ms[cand["artist"]] = cur_ms
        cur_sample += c_dur
        rem -= c_dur

    return chosen_events, decisions, rem, rejected_log


def render_plan_streaming_m4a(
    config: RadioConfig,
    service_date: str,
    revision: str,
    min_free_mb: int | None = None,
    max_events_limit: int | None = None,
    source_root: Path | None = None,
    broadcast_tier: str = "production",
    lease_job: Any | None = None,
    run_id: str | None = None,
    allow_short_test: bool = False,
    max_room_tone_ms: int = 2000,
    strict_tolerance: bool = False,
) -> RenderPlanResult:
    """
    Stream-render a scheduled day_plan into continuous 48kHz stereo PCM -> single-pass
    AAC-LC 48kHz stereo 160kbps M4A (+faststart, loudnorm + explicit aresample=48000).

    Strict safety gates:
    - Production renders (broadcast_tier == 'production') MUST pass read-only preflight_production_plan()
      AND CANNOT use max_events_limit! Any truncated/audition render MUST use broadcast_tier='audition',
      which outputs strictly to work/audition/ and NEVER occupies broadcast/{day}/{revision}.
    - Full-stage recovery across Popen, encoding, probing, manifest writing, rename, and DB commit.
    - When lease_job is supplied, verifies owner + lease_epoch before entering rendering, before
      atomic rename, and before rolling back status on failure.
    """
    is_audition = broadcast_tier != "production" or max_events_limit is not None
    if broadcast_tier == "production" and max_events_limit is not None:
        raise PreflightBlockedError(
            ["max_events_limit is forbidden for production renders; use broadcast_tier='audition'"]
        )

    init_db(config.db_path)
    if not is_audition:
        pf = preflight_production_plan(
            config,
            service_date,
            revision,
            source_root=source_root,
            allow_short_test=allow_short_test,
            allow_rendering_recovery=True,
        )
        if not pf.ok:
            raise PreflightBlockedError(pf.reasons)

    music_root = source_root or config.music_dir
    t0 = time.monotonic()

    with db_session(config.db_path) as conn:
        plan = conn.execute(
            "SELECT * FROM day_plans WHERE service_date = ? AND revision = ?",
            (service_date, revision),
        ).fetchone()
        if not plan:
            raise ValueError(f"DayPlan {service_date}/{revision} not found")
        prev_status = plan["status"]

        events = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM plan_events WHERE service_date = ? AND revision = ? ORDER BY seq ASC",
                (service_date, revision),
            ).fetchall()
        ]
        if max_events_limit is not None:
            events = events[:max_events_limit]

        tracks_by_id = {
            r["id"]: dict(r)
            for r in conn.execute(
                "SELECT id, recording_key, work_key, rel_path, title, artist, content_hash, intro_safe_ms, safe_outro_ms, safety_reviewed FROM tracks"
            ).fetchall()
        }
        day_start_ms_for_bal, _, _ = compute_service_day_bounds(service_date, plan["timezone"])
        hist_rec_ms, hist_work_ms, hist_artist_ms = _load_recent_cooldown_maps(
            conn, service_date, day_start_ms_for_bal
        )
        approved_beds = []
        for br in conn.execute(
            "SELECT * FROM music_beds WHERE approved = 1 AND is_vocal = 0 ORDER BY bed_id ASC"
        ).fetchall():
            bd = dict(br)
            bd["allowed_dayparts"] = json.loads(bd.get("allowed_dayparts_json") or "[]")
            approved_beds.append(bd)
        lines_by_event: dict[str, list[dict[str, Any]]] = {}
        for lr in conn.execute(
            """
            SELECT pl.*, vt.wav_rel_path, vt.cache_key AS take_cache_key,
                   w.wav_sha AS approved_wav_sha, w.run AS approval_run
            FROM plan_lines pl
            LEFT JOIN voice_takes vt ON vt.take_id = pl.take_id
            LEFT JOIN tts_review_wavs w ON w.cache_key = vt.cache_key
            WHERE pl.service_date = ? AND pl.revision = ?
            ORDER BY pl.event_id ASC, pl.seq ASC
            """,
            (service_date, revision),
        ).fetchall():
            d = dict(lr)
            lines_by_event.setdefault(d["event_id"], []).append(d)

        # Pre-load compliant filler candidates from the plan's pool for 48kHz service-day length balancing
        from .scheduler import _load_pool_candidates
        pool_fillers = _load_pool_candidates(conn, plan["pool_id"]) if plan["pool_id"] else []
        for pf_tr in pool_fillers:
            tracks_by_id.setdefault(pf_tr["id"], pf_tr)

    total_est_sec = sum(max(0, int(e["end_sample"]) - int(e["start_sample"])) for e in events) / SAMPLE_RATE_48K
    needed_mb = min_free_mb if min_free_mb is not None else required_disk_mb_for_duration(total_est_sec)
    check_disk_watermark(config.work_dir, min_free_mb=needed_mb)

    if is_audition:
        target_parent = config.work_dir / "audition" / service_date
        target_parent.mkdir(parents=True, exist_ok=True)
        target_dir = target_parent / revision
        if target_dir.exists():
            shutil.rmtree(target_dir)
    else:
        check_disk_watermark(config.broadcast_dir, min_free_mb=needed_mb)
        target_parent = config.broadcast_dir / service_date
        target_parent.mkdir(parents=True, exist_ok=True)
        target_dir = target_parent / revision
        if target_dir.exists():
            # Three-stage crash recovery (staging -> installed_pending_ready -> ready):
            # If target_dir was already installed by a prior attempt whose DB 'ready' commit failed or crashed,
            # verify artifact integrity + input_hash + voice approvals and complete registration without re-encoding.
            if prev_status in ("rendering", "validated"):
                try:
                    mf = _verify_broadcast_artifact(
                        target_dir,
                        expected_service_date=service_date,
                        expected_revision=revision,
                        strict_production_qc=not allow_short_test,
                        tz_name=config.timezone,
                    )
                    mf_ih = mf.get("planInputHash")
                    if mf_ih is not None and mf_ih != plan["input_hash"]:
                        raise PreflightBlockedError(
                            [f"Installed artifact planInputHash {mf_ih} != current plan {plan['input_hash']}"]
                        )
                    with db_session(config.db_path) as conn:
                        if lease_job is not None:
                            from .jobs import assert_job_lease_in_conn
                            assert_job_lease_in_conn(conn, lease_job)
                        cur = conn.execute(
                            "UPDATE day_plans SET status = 'ready', updated_at = ? WHERE service_date = ? AND revision = ? AND status IN ('rendering', 'validated')",
                            (datetime.now(timezone.utc).isoformat(), service_date, revision),
                        )
                        if cur.rowcount != 1:
                            from .jobs import LeaseLostError
                            raise LeaseLostError(f"Could not commit recovered ready status for {service_date}/{revision}")
                    rm = mf.get("renderMetrics") or {}
                    return RenderPlanResult(
                        service_date=service_date,
                        revision=revision,
                        media_path=target_dir / "day.m4a",
                        duration_ms=int(mf["durationMs"]),
                        render_seconds=float(rm.get("renderSeconds") or 0.0),
                        loudness_lufs=rm.get("loudnessLufs"),
                        true_peak_dbtp=rm.get("truePeakDbtp"),
                        sample_rate=int(mf.get("sampleRate") or SAMPLE_RATE_48K),
                        broadcast_tier=str(mf.get("broadcastTier") or broadcast_tier),
                    )
                except PreflightBlockedError:
                    with db_session(config.db_path) as conn:
                        is_pub = conn.execute(
                            "SELECT 1 FROM published_days WHERE service_date = ? AND revision = ?",
                            (service_date, revision),
                        ).fetchone()
                    if is_pub:
                        raise FileExistsError(
                            f"Immutable published revision already exists at {target_dir}"
                        )
                    if prev_status == "rendering":
                        shutil.rmtree(target_dir)
                    else:
                        raise FileExistsError(
                            f"Unverified existing revision at {target_dir}; refusing to overwrite"
                        )
            else:
                raise FileExistsError(
                    f"Immutable revision already exists at {target_dir}; allocate a new revision ID"
                )

    eff_run_id = run_id or (f"e{lease_job.lease_epoch}-{lease_job.job_id[-6:]}" if lease_job is not None else uuid.uuid4().hex[:8])
    staging_dir = target_parent / f".staging-{revision}-{eff_run_id}"
    m4a_staging = staging_dir / "day.m4a"
    rollback_status = "validated" if prev_status == "rendering" else prev_status

    if not is_audition:
        if lease_job is not None:
            from .jobs import verify_job_lease
            verify_job_lease(config.db_path, lease_job)
        with db_session(config.db_path) as conn:
            conn.execute(
                "UPDATE day_plans SET status = 'rendering', updated_at = ? WHERE service_date = ? AND revision = ? AND status IN ('validated', 'rendering')",
                (datetime.now(timezone.utc).isoformat(), service_date, revision),
            )

    proc: subprocess.Popen[bytes] | None = None
    renamed_to_target = False
    try:
        if staging_dir.exists():
            shutil.rmtree(staging_dir)
        staging_dir.mkdir(parents=True, exist_ok=True)

        # Pre-compile exact 48kHz integer-sample timeline BEFORE spawning FFmpeg encoder (D3 #3 / E2 #1)
        compiled = compile_timeline_clips(
            config=config,
            events=events,
            tracks_by_id=tracks_by_id,
            lines_by_event=lines_by_event,
            approved_beds=approved_beds,
            music_root=music_root,
        )

        # Rebalance compiled 48kHz timeline to exact target service-day duration for production renders (E2 #2-#4)
        timeline_audit: dict[str, Any] = {
            "plannedSamples48k": int(plan["total_duration_samples_48k"] or 0),
            "initialCompiledSamples48k": int(compiled["totalSamples"]),
            "roomToneMsUsed": 0,
            "rejectedFillers": [],
            "driftEvents": [],
        }

        if not is_audition:
            _, _, day_target_samples = compute_service_day_bounds(service_date, plan["timezone"])
            target_day_samples = int(plan["total_duration_samples_48k"]) if allow_short_test else day_target_samples
            deficit = target_day_samples - int(compiled["totalSamples"])

            if deficit != 0:
                bal_events = list(events)
                extra_decisions: list[dict[str, Any]] = []

                if deficit > 0 and pool_fillers:
                    chosen_fills, fill_decs, deficit, rejected_fills = _select_policy_compliant_fillers(
                        deficit_samples=deficit,
                        base_end_sample=int(compiled["totalSamples"]),
                        day_start_ms=day_start_ms_for_bal,
                        pool_fillers=pool_fillers,
                        active_events=bal_events,
                        tracks_by_id=tracks_by_id,
                        music_root=music_root,
                        last_rec_ms=hist_rec_ms,
                        last_work_ms=hist_work_ms,
                        last_artist_ms=hist_artist_ms,
                    )
                    bal_events.extend(chosen_fills)
                    extra_decisions.extend(fill_decs)
                    timeline_audit["rejectedFillers"] = rejected_fills

                if deficit > 0:
                    max_rt_samples = (max(0, int(max_room_tone_ms)) * SAMPLE_RATE_48K) // 1000
                    rt_asset = _resolve_b_asset_path(config, {"intentionalRoomTone": True})
                    if rt_asset is not None and deficit <= max_rt_samples:
                        bal_events.append(
                            {
                                "event_id": "B-balance-tail",
                                "kind": "B",
                                "title": "炉边余温 · 时长配平",
                                "subtitle": "工坊环境声",
                                "track_id": None,
                                "start_sample": 0,
                                "end_sample": deficit,
                                "overlap_intro_ms": 0,
                                "teaser": None,
                                "direction_json": json.dumps({"intentionalRoomTone": True, "tailBalance": True}),
                                "is_special": 0,
                            }
                        )
                        rt_ms = (deficit * 1000) // SAMPLE_RATE_48K
                        timeline_audit["roomToneMsUsed"] = rt_ms
                        extra_decisions.append(
                            {"eventId": "B-balance-tail", "action": "balanced_room_tone_tail", "samples": deficit, "ms": rt_ms}
                        )
                        deficit = 0
                    elif abs(deficit) > (250 * SAMPLE_RATE_48K) // 1000:
                        rej_summary = ", ".join(
                            f"{r['trackId']}:{r['reason']}" for r in timeline_audit["rejectedFillers"][:6]
                        )
                        cap_note = (
                            f"room_tone_cap_exceeded(need={deficit / SAMPLE_RATE_48K:.2f}s>cap={max_room_tone_ms / 1000.0:.2f}s)"
                            if rt_asset is not None
                            else "no_room_tone_asset"
                        )
                        raise PreflightBlockedError(
                            [
                                f"Compiled production timeline is short by {deficit / SAMPLE_RATE_48K:.2f}s "
                                f"(target={target_day_samples / SAMPLE_RATE_48K:.2f}s); {cap_note}; "
                                f"rejected_fillers=[{rej_summary}]"
                            ]
                        )

                if deficit < 0:
                    excess = -deficit
                    if bal_events and bal_events[-1]["kind"] == "B":
                        tail_dir = json.loads(bal_events[-1].get("direction_json") or "{}")
                        tail_len = int(bal_events[-1]["end_sample"]) - int(bal_events[-1]["start_sample"])
                        if tail_dir.get("intentionalRoomTone") and tail_len > excess:
                            bal_events[-1] = dict(bal_events[-1])
                            bal_events[-1]["end_sample"] = int(bal_events[-1]["start_sample"]) + (tail_len - excess)
                            excess = 0
                    if excess > (250 * SAMPLE_RATE_48K) // 1000:
                        raise PreflightBlockedError(
                            [
                                f"Compiled production timeline exceeds service day by {excess / SAMPLE_RATE_48K:.2f}s; refusing to truncate speech"
                            ]
                        )

                compiled = compile_timeline_clips(
                    config=config,
                    events=bal_events,
                    tracks_by_id=tracks_by_id,
                    lines_by_event=lines_by_event,
                    approved_beds=approved_beds,
                    music_root=music_root,
                )
                compiled["mixDecisions"].extend(extra_decisions)

        # E2 #2: Record planned vs actual drift & enforce toleranceMs on exact-time anchors / strict_tolerance
        planned_by_id = {e["event_id"]: e for e in events}
        tolerance_violations: list[str] = []
        for mev in compiled["manifestEvents"]:
            pev = planned_by_id.get(mev["id"])
            if not pev:
                continue
            planned_ms = (int(pev["start_sample"]) * 1000) // SAMPLE_RATE_48K
            actual_ms = int(mev["startMs"])
            drift_ms = actual_ms - planned_ms
            if drift_ms != 0:
                p_budget = json.loads(pev.get("budget_json") or "{}")
                tol_ms = p_budget.get("toleranceMs")
                exceeded = tol_ms is not None and abs(drift_ms) > int(tol_ms)
                timeline_audit["driftEvents"].append(
                    {
                        "eventId": mev["id"],
                        "plannedStartMs": planned_ms,
                        "actualStartMs": actual_ms,
                        "driftMs": drift_ms,
                        "toleranceMs": tol_ms,
                        "exceeded": exceeded,
                    }
                )
                if exceeded and (strict_tolerance or bool(p_budget.get("exactTimeAllowed"))):
                    tolerance_violations.append(
                        f"Event {mev['id']} drifted {drift_ms}ms > toleranceMs {tol_ms}ms"
                    )
        if tolerance_violations and not is_audition:
            raise PreflightBlockedError(tolerance_violations)
        timeline_audit["finalCompiledSamples48k"] = int(compiled["totalSamples"])

        cues_out = compiled["cues"]
        manifest_events = compiled["manifestEvents"]
        mix_decisions = compiled["mixDecisions"]
        mix_windows = compiled["mixWindows"]
        voice_dependencies = compiled["voiceDependencies"]
        compiled_clips = compiled["clips"]
        total_compiled_samples = int(compiled["totalSamples"])

        # Explicit alimiter (-1.8 dB) + aresample=48000 AFTER loudnorm prevents both
        # single-pass dynamic true-peak overshoot (> -1.0 dBTP) and loudnorm's 96/192kHz upsampling!
        encode_cmd = [
            "ffmpeg",
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "s16le",
            "-ar",
            str(SAMPLE_RATE_48K),
            "-ac",
            "2",
            "-i",
            "pipe:0",
            "-af",
            "loudnorm=I=-16:TP=-1.5:LRA=11,alimiter=limit=-1.8dB:attack=5:release=50:level=disabled,aresample=48000",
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
            str(m4a_staging),
        ]
        proc = subprocess.Popen(
            encode_cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        assert proc.stdin is not None

        _stream_compiled_clips_to_ffmpeg(compiled_clips, total_compiled_samples, proc.stdin)

        proc.stdin.close()
        stderr_out = proc.stderr.read().decode("utf-8", "ignore") if proc.stderr else ""
        rc = proc.wait()
        proc = None
        if rc != 0:
            raise RuntimeError(f"FFmpeg streaming encode failed (rc={rc}): {stderr_out}")

        probed = probe_audio(m4a_staging)
        actual_dur_ms = int(round(float(probed["format"]["duration"]) * 1000))
        audio_stream = next((s for s in probed.get("streams", []) if s.get("codec_type") == "audio"), {})
        actual_sr = int(audio_stream.get("sample_rate") or 0)
        lufs, tp = measure_loudness(m4a_staging)
        m4a_hash = sha256_file(m4a_staging)
        etag = f'"{m4a_hash[:24]}"'
        render_sec = round(time.monotonic() - t0, 3)

        day_start_ms, _, _ = compute_service_day_bounds(service_date, config.timezone)
        effective_tier = "audition" if is_audition else broadcast_tier

        (staging_dir / "cues.json").write_text(
            json.dumps(
                {"serviceDate": service_date, "revision": revision, "durationMs": actual_dur_ms, "cues": cues_out},
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        (staging_dir / "manifest.json").write_text(
            json.dumps(
                {
                    "channelId": config.channel_id,
                    "serviceDate": service_date,
                    "revision": revision,
                    "planInputHash": plan["input_hash"],
                    "mode": "audition" if is_audition else "live",
                    "broadcastTier": effective_tier,
                    "timezone": config.timezone,
                    "dayStartMs": day_start_ms,
                    "durationMs": actual_dur_ms,
                    "compiledSamples48k": total_compiled_samples,
                    "sampleRate": actual_sr,
                    "mediaFile": "day.m4a",
                    "etag": etag,
                    "renderMetrics": {
                        "renderSeconds": render_sec,
                        "loudnessLufs": lufs,
                        "truePeakDbtp": tp,
                    },
                    "voiceDependencies": voice_dependencies,
                    "mixWindows": mix_windows,
                    "mixDecisions": mix_decisions,
                    "timelineAudit": timeline_audit,
                    "events": manifest_events,
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        (staging_dir / "checksums.json").write_text(
            json.dumps(
                {
                    "day.m4a": m4a_hash,
                    "manifest.json": sha256_file(staging_dir / "manifest.json"),
                    "cues.json": sha256_file(staging_dir / "cues.json"),
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )

        # Verify lease owner + epoch + expiry immediately BEFORE atomic directory rename!
        if lease_job is not None:
            from .jobs import verify_job_lease
            verify_job_lease(config.db_path, lease_job)

        staging_dir.rename(target_dir)
        renamed_to_target = True

        if not is_audition:
            with db_session(config.db_path) as conn:
                if lease_job is not None:
                    from .jobs import assert_job_lease_in_conn
                    assert_job_lease_in_conn(conn, lease_job)
                cur = conn.execute(
                    "UPDATE day_plans SET status = 'ready', updated_at = ? WHERE service_date = ? AND revision = ? AND status = 'rendering'",
                    (datetime.now(timezone.utc).isoformat(), service_date, revision),
                )
                if cur.rowcount != 1:
                    from .jobs import LeaseLostError
                    raise LeaseLostError(
                        f"Refused ready commit for {service_date}/{revision}: status was concurrently modified"
                    )
    except Exception as exc:
        from .jobs import LeaseLostError, verify_job_lease

        if proc is not None:
            try:
                proc.kill()
                proc.wait(timeout=5)
            except Exception:
                pass
        # Only remove THIS run's own staging directory (never target_dir once renamed!)
        if not renamed_to_target:
            shutil.rmtree(staging_dir, ignore_errors=True)
        # If rename ALREADY succeeded and only DB commit failed, keep status='rendering'
        # so the next recovery attempt reconciles the installed target_dir instead of hitting FileExistsError!
        if not is_audition and not renamed_to_target and not isinstance(exc, LeaseLostError):
            can_rollback = True
            if lease_job is not None:
                try:
                    verify_job_lease(config.db_path, lease_job)
                except LeaseLostError:
                    can_rollback = False
            if can_rollback:
                with db_session(config.db_path) as conn:
                    conn.execute(
                        "UPDATE day_plans SET status = ?, updated_at = ? WHERE service_date = ? AND revision = ? AND status = 'rendering'",
                        (rollback_status, datetime.now(timezone.utc).isoformat(), service_date, revision),
                    )
        raise

    return RenderPlanResult(
        service_date=service_date,
        revision=revision,
        media_path=target_dir / "day.m4a",
        duration_ms=actual_dur_ms,
        render_seconds=render_sec,
        loudness_lufs=lufs,
        true_peak_dbtp=tp,
        sample_rate=actual_sr,
        broadcast_tier=effective_tier,
    )


def _verify_broadcast_artifact(
    rev_dir: Path,
    expected_service_date: str,
    expected_revision: str,
    strict_production_qc: bool = True,
    tz_name: str = "Asia/Shanghai",
) -> dict[str, Any]:
    """
    Independently verify all 3 files, all 3 checksums, 48kHz stereo sample rate,
    decoded service-day duration (within AAC priming/padding tolerance), non-empty events,
    finite loudness/true-peak, and prolonged silence QC.
    """
    import math

    manifest_path = rev_dir / "manifest.json"
    cues_path = rev_dir / "cues.json"
    media_path = rev_dir / "day.m4a"
    checksums_path = rev_dir / "checksums.json"

    for p in (manifest_path, cues_path, media_path, checksums_path):
        if not p.is_file():
            raise PreflightBlockedError([f"Missing required artifact file: {p.name}"])

    checksums = json.loads(checksums_path.read_text(encoding="utf-8"))
    for fname, p in (("day.m4a", media_path), ("manifest.json", manifest_path), ("cues.json", cues_path)):
        if sha256_file(p) != checksums.get(fname):
            raise PreflightBlockedError([f"Checksum mismatch for {fname}"])

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if manifest.get("serviceDate") != expected_service_date or manifest.get("revision") != expected_revision:
        raise PreflightBlockedError(["Manifest serviceDate/revision mismatch"])

    if strict_production_qc and manifest.get("broadcastTier") != "production":
        raise PreflightBlockedError(
            [f"Cannot publish non-production broadcastTier '{manifest.get('broadcastTier')}' as live"]
        )

    cues_doc = json.loads(cues_path.read_text(encoding="utf-8"))
    if not isinstance(cues_doc.get("cues"), list):
        raise PreflightBlockedError(["Invalid cues.json: missing 'cues' list"])

    probed = probe_audio(media_path)
    stream = next((s for s in probed.get("streams", []) if s.get("codec_type") == "audio"), None)
    if not stream:
        raise PreflightBlockedError(["Media file contains no audio stream"])
    sr = int(stream.get("sample_rate") or 0)
    ch = int(stream.get("channels") or 0)
    if sr != SAMPLE_RATE_48K:
        raise PreflightBlockedError([f"Expected 48000Hz audio, got {sr}Hz"])
    if ch != 2:
        raise PreflightBlockedError([f"Expected 2-channel stereo audio, got {ch} channels"])

    probed_dur_sec = float(stream.get("duration") or probed.get("format", {}).get("duration") or 0.0)
    probed_dur_ms = int(round(probed_dur_sec * 1000))

    if strict_production_qc:
        events = manifest.get("events")
        if not isinstance(events, list) or len(events) == 0:
            raise PreflightBlockedError(["Production manifest has zero events"])

        if expected_service_date != "evergreen":
            eff_tz = str(manifest.get("timezone") or tz_name)
            _, _, expected_samples = compute_service_day_bounds(expected_service_date, eff_tz)
            expected_dur_ms = (expected_samples * 1000) // SAMPLE_RATE_48K
            manifest_dur_ms = int(manifest.get("durationMs") or 0)
            if abs(manifest_dur_ms - expected_dur_ms) > 250:
                raise PreflightBlockedError(
                    [f"Manifest durationMs {manifest_dur_ms} != expected service day {expected_dur_ms}ms"]
                )
            if abs(probed_dur_ms - expected_dur_ms) > 500:
                raise PreflightBlockedError(
                    [f"Decoded audio duration {probed_dur_ms}ms != expected service day {expected_dur_ms}ms"]
                )
            first_start = int(events[0].get("startMs", -1))
            last_end = int(events[-1].get("endMs", -1))
            if first_start != 0 or abs(last_end - expected_dur_ms) > 250:
                raise PreflightBlockedError(
                    [f"Manifest event bounds [{first_start}, {last_end}] do not cover [0, {expected_dur_ms}]"]
                )

        lufs, tp = measure_loudness(media_path)
        if lufs is None or tp is None or not math.isfinite(lufs) or not math.isfinite(tp):
            raise PreflightBlockedError([f"Invalid/non-finite loudness measurement: lufs={lufs}, tp={tp}"])
        if tp > -1.0:
            raise PreflightBlockedError([f"True peak {tp} dBTP exceeds production ceiling"])

        silences = detect_unexpected_silences(media_path, noise_db=-55.0, min_duration_sec=2.5)
        if silences:
            raise PreflightBlockedError([f"Unexpected prolonged silence detected in production master: {silences[:3]}"])

    return manifest


def _verify_frozen_voice_dependencies(
    conn: Any,
    config: RadioConfig,
    manifest: dict[str, Any],
) -> None:
    """Verify every frozen voiceDependency in manifest against local tts_reviews & WAV SHA."""
    voice_deps = manifest.get("voiceDependencies") or []
    if not voice_deps:
        return
    from .tts_exchange import verify_take_local_approval

    dep_errors: list[str] = []
    for dep in voice_deps:
        ck = dep.get("cacheKey")
        wrel = dep.get("wavRelPath")
        frozen_sha = dep.get("wavSha")
        if not ck:
            dep_errors.append(f"Missing cacheKey in manifest voiceDependencies for {dep.get('lineId')}")
            continue
        ok_rev, rev_reason = verify_take_local_approval(conn, config.state_dir, ck, wrel)
        if not ok_rev:
            dep_errors.append(f"Voice dependency {dep.get('lineId')} failed approval re-check ({rev_reason})")
        elif frozen_sha and wrel and (config.state_dir / wrel).is_file():
            actual_sha = sha256_file(config.state_dir / wrel)
            if actual_sha != frozen_sha:
                dep_errors.append(f"Voice dependency {dep.get('lineId')} WAV SHA changed since render")
    if dep_errors:
        raise PreflightBlockedError(dep_errors)


def _sync_aired_play_history(
    conn: Any,
    service_date: str,
    revision: str,
    manifest: dict[str, Any],
    now_ms: int,
) -> None:
    """
    Sync play_history using actual COMPILED audioStartMs/startMs from the effective manifest:
    - Preserves already-aired entries (played_at_ms <= now_ms) from prior revision on the same day
      that occurred before a mid-day switch (does not wipe already-played facts).
    - Removes unplayed future placeholders (played_at_ms > now_ms).
    - Inserts only music events from the effective manifest whose compiled audioStartMs <= now_ms.
    """
    conn.execute("DELETE FROM play_history WHERE service_date = ? AND played_at_ms > ?", (service_date, now_ms))
    day_start_ms = int(manifest.get("dayStartMs") or 0)
    ev_track_map: dict[str, dict[str, Any]] = {}
    for row in conn.execute(
        """
        SELECT pe.event_id, pe.track_id, t.recording_key, t.work_key, t.artist
        FROM plan_events pe
        JOIN tracks t ON t.id = pe.track_id
        WHERE pe.service_date = ? AND pe.revision = ? AND pe.kind = 'M'
        """,
        (service_date, revision),
    ).fetchall():
        ev_track_map[row["event_id"]] = dict(row)

    existing_keys = {
        (r["track_id"], int(r["played_at_ms"]))
        for r in conn.execute(
            "SELECT track_id, played_at_ms FROM play_history WHERE service_date = ?",
            (service_date,),
        ).fetchall()
    }
    for mev in manifest.get("events") or []:
        if mev.get("kind") != "M":
            continue
        tr = ev_track_map.get(mev.get("id") or "")
        if not tr:
            continue
        compiled_offset_ms = int(mev.get("audioStartMs", mev.get("startMs", 0)))
        played_at = day_start_ms + compiled_offset_ms
        if played_at <= now_ms and (tr["track_id"], played_at) not in existing_keys:
            conn.execute(
                """
                INSERT INTO play_history (track_id, recording_key, work_key, artist, service_date, played_at_ms)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (tr["track_id"], tr["recording_key"], tr["work_key"], tr["artist"], service_date, played_at),
            )
            existing_keys.add((tr["track_id"], played_at))


def publish_revision(
    config: RadioConfig,
    service_date: str,
    revision: str,
    mode: str = "live",
    strict_production_qc: bool = True,
    lease_job: Any | None = None,
) -> dict[str, Any]:
    """
    Independently verify ready status, all 3 checksums, 48kHz stereo format, full-day duration,
    finite loudness, and silence QC, then transactionally switch published_days pointer
    (preserving prior revision in published_history). On failure, existing pointer is NEVER modified.
    """
    init_db(config.db_path)
    rev_dir = config.broadcast_dir / service_date / revision

    if strict_production_qc and mode == "live":
        conn = connect_db(config.db_path)
        try:
            plan = conn.execute(
                "SELECT status FROM day_plans WHERE service_date = ? AND revision = ?",
                (service_date, revision),
            ).fetchone()
            if not plan or plan["status"] != "ready":
                raise PreflightBlockedError(
                    [f"Cannot publish {service_date}/{revision}: day_plan status is '{plan['status'] if plan else 'missing'}' (expected 'ready')"]
                )
        finally:
            conn.close()

    manifest = _verify_broadcast_artifact(
        rev_dir,
        service_date,
        revision,
        strict_production_qc=strict_production_qc,
        tz_name=config.timezone,
    )

    # Re-verify every frozen voiceDependency against local tts_reviews BEFORE switching pointer!
    if mode == "live":
        conn = connect_db(config.db_path)
        try:
            _verify_frozen_voice_dependencies(conn, config, manifest)
        finally:
            conn.close()

    now_iso = datetime.now(timezone.utc).isoformat()
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)

    with db_session(config.db_path) as conn:
        if lease_job is not None:
            from .jobs import assert_job_lease_in_conn
            assert_job_lease_in_conn(conn, lease_job)
        if mode == "live":
            _verify_frozen_voice_dependencies(conn, config, manifest)
        prev = conn.execute(
            "SELECT * FROM published_days WHERE service_date = ?",
            (service_date,),
        ).fetchone()
        if prev and prev["revision"] != revision:
            conn.execute(
                """
                INSERT INTO published_history (
                    service_date, revision, mode, media_rel_path, manifest_rel_path,
                    cues_rel_path, etag, duration_ms, day_start_ms, timezone, published_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    prev["service_date"],
                    prev["revision"],
                    prev["mode"],
                    prev["media_rel_path"],
                    prev["manifest_rel_path"],
                    prev["cues_rel_path"],
                    prev["etag"],
                    prev["duration_ms"],
                    prev["day_start_ms"],
                    prev["timezone"],
                    prev["published_at"],
                ),
            )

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
                service_date,
                revision,
                mode,
                manifest.get("timezone", config.timezone),
                int(manifest["dayStartMs"]),
                int(manifest["durationMs"]),
                f"{service_date}/{revision}/day.m4a",
                f"{service_date}/{revision}/manifest.json",
                f"{service_date}/{revision}/cues.json",
                manifest["etag"],
                now_iso,
            ),
        )
        conn.execute(
            "UPDATE day_plans SET status = 'published', updated_at = ? WHERE service_date = ? AND revision = ?",
            (now_iso, service_date, revision),
        )
        _sync_aired_play_history(conn, service_date, revision, manifest, now_ms)

    return {
        "serviceDate": service_date,
        "revision": revision,
        "mode": mode,
        "publishedAt": now_iso,
    }


def rollback_service_date(
    config: RadioConfig,
    service_date: str,
    strict_production_qc: bool = True,
    lease_job: Any | None = None,
    expected_current_revision: str | None = None,
    target_revision: str | None = None,
) -> dict[str, Any]:
    """
    Atomically roll back published_days to the prior verified revision (G1):
    - Supports manual calls (lease_job=None) AND worker calls (lease_job verified in write txn).
    - Performs slow media/checksum/QC/voiceDependency verification OUTSIDE the write transaction.
    - Rejects rollback to any revision whose media is corrupted/missing or whose TTS review was revoked.
    - Re-checks expectedCurrentRevision (CAS), history row, voice approvals, and lease inside a short
      write transaction so concurrent pointer updates abort cleanly without losing history or corrupting pointer.
    - Idempotent retry when target_revision is supplied and already active.
    """
    init_db(config.db_path)

    # Phase 1: Read-only snapshot of current pointer and target history row (outside write txn)
    conn = connect_db(config.db_path)
    try:
        cur_pub = conn.execute(
            "SELECT * FROM published_days WHERE service_date = ?",
            (service_date,),
        ).fetchone()
        if not cur_pub:
            raise ValueError(f"No published revision exists for {service_date}")
        cur_rev = str(cur_pub["revision"])

        if target_revision is not None and cur_rev == target_revision:
            return {
                "serviceDate": service_date,
                "rolledBackToRevision": target_revision,
                "alreadyAtTarget": True,
            }

        if expected_current_revision is not None and cur_rev != expected_current_revision:
            raise PreflightBlockedError(
                [f"Pointer changed before rollback: current={cur_rev}, expected={expected_current_revision}"]
            )

        if target_revision is not None:
            prev = conn.execute(
                """
                SELECT * FROM published_history
                WHERE service_date = ? AND revision = ?
                ORDER BY id DESC LIMIT 1
                """,
                (service_date, target_revision),
            ).fetchone()
        else:
            prev = conn.execute(
                """
                SELECT * FROM published_history
                WHERE service_date = ?
                ORDER BY id DESC LIMIT 1
                """,
                (service_date,),
            ).fetchone()
        if not prev:
            raise ValueError(f"No prior revision available to roll back for {service_date}")
        prev_dict = dict(prev)
    finally:
        conn.close()

    # Phase 2: Slow artifact QC & voice approval verification OUTSIDE write transaction
    rev_dir = config.broadcast_dir / service_date / prev_dict["revision"]
    manifest = _verify_broadcast_artifact(
        rev_dir,
        service_date,
        prev_dict["revision"],
        strict_production_qc=strict_production_qc,
        tz_name=config.timezone,
    )
    if prev_dict.get("etag") and manifest.get("etag") and str(manifest["etag"]) != str(prev_dict["etag"]):
        raise PreflightBlockedError(
            [f"Rollback target {prev_dict['revision']} etag mismatch: manifest={manifest['etag']} != history={prev_dict['etag']}"]
        )

    conn = connect_db(config.db_path)
    try:
        _verify_frozen_voice_dependencies(conn, config, manifest)
    finally:
        conn.close()

    now_iso = datetime.now(timezone.utc).isoformat()
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)

    # Phase 3: Short atomic write transaction with CAS pointer check, history check, approval recheck & lease check
    with db_session(config.db_path) as conn:
        if lease_job is not None:
            from .jobs import assert_job_lease_in_conn
            assert_job_lease_in_conn(conn, lease_job)

        _verify_frozen_voice_dependencies(conn, config, manifest)

        still_hist = conn.execute(
            "SELECT id, revision, etag FROM published_history WHERE id = ? AND service_date = ?",
            (prev_dict["id"], service_date),
        ).fetchone()
        if not still_hist or still_hist["revision"] != prev_dict["revision"]:
            raise PreflightBlockedError(
                [f"Rollback history row {prev_dict['id']} changed concurrently; aborting rollback"]
            )

        cur = conn.execute(
            """
            UPDATE published_days
            SET revision = ?, mode = ?, media_rel_path = ?, manifest_rel_path = ?,
                cues_rel_path = ?, etag = ?, duration_ms = ?, day_start_ms = ?,
                timezone = ?, published_at = ?
            WHERE service_date = ? AND revision = ?
            """,
            (
                prev_dict["revision"],
                prev_dict["mode"],
                prev_dict["media_rel_path"],
                prev_dict["manifest_rel_path"],
                prev_dict["cues_rel_path"],
                prev_dict["etag"],
                prev_dict["duration_ms"],
                prev_dict["day_start_ms"],
                prev_dict["timezone"],
                now_iso,
                service_date,
                cur_rev,
            ),
        )
        if cur.rowcount != 1:
            raise PreflightBlockedError(
                [f"Published pointer for {service_date} changed concurrently from {cur_rev}; rollback aborted"]
            )

        conn.execute("DELETE FROM published_history WHERE id = ?", (prev_dict["id"],))
        _sync_aired_play_history(conn, service_date, prev_dict["revision"], manifest, now_ms)

        # Record rollback audit trail in target day_plans.summary_json if row exists
        dp_row = conn.execute(
            "SELECT summary_json FROM day_plans WHERE service_date = ? AND revision = ?",
            (service_date, prev_dict["revision"]),
        ).fetchone()
        if dp_row:
            sdoc = json.loads(dp_row["summary_json"] or "{}")
            audits = list(sdoc.get("rollbackAudit") or [])
            audits.append(
                {
                    "fromRevision": cur_rev,
                    "toRevision": prev_dict["revision"],
                    "historyId": prev_dict["id"],
                    "at": now_iso,
                }
            )
            sdoc["rollbackAudit"] = audits
            conn.execute(
                "UPDATE day_plans SET status = 'published', summary_json = ?, updated_at = ? WHERE service_date = ? AND revision = ?",
                (json.dumps(sdoc, ensure_ascii=False), now_iso, service_date, prev_dict["revision"]),
            )

    return {
        "serviceDate": service_date,
        "fromRevision": cur_rev,
        "rolledBackToRevision": prev_dict["revision"],
        "alreadyAtTarget": False,
        "rolledBackAt": now_iso,
    }


def build_and_publish_evergreen(
    config: RadioConfig,
    revision: str = "r001-evergreen",
    evergreen_asset_dir: Path | None = None,
) -> dict[str, Any]:
    """
    Publish an approved, undated evergreen broadcast strictly from pre-approved evergreen assets
    (NEVER invokes build_demo_90s_broadcast).
    If no approved evergreen bundle exists, raises FileNotFoundError so the station stays honestly offline.
    """
    config.ensure_dirs()
    init_db(config.db_path)
    src_dir = evergreen_asset_dir or (config.resolved_assets_dir / "evergreen")
    required = ("day.m4a", "manifest.json", "cues.json", "checksums.json")
    if not src_dir.is_dir() or not all((src_dir / fn).is_file() for fn in required):
        raise FileNotFoundError(
            f"Approved undated evergreen bundle not found at {src_dir}; "
            "refusing to substitute 90s demo broadcast (station remains offline)"
        )

    _verify_broadcast_artifact(
        src_dir,
        expected_service_date="evergreen",
        expected_revision=revision,
        strict_production_qc=False,
        tz_name=config.timezone,
    )

    target_parent = config.broadcast_dir / "evergreen"
    target_parent.mkdir(parents=True, exist_ok=True)
    target_dir = target_parent / revision
    staging_dir = target_parent / f".staging-{revision}"
    if staging_dir.exists():
        shutil.rmtree(staging_dir)
    shutil.copytree(src_dir, staging_dir)
    if target_dir.exists():
        shutil.rmtree(target_dir)
    staging_dir.rename(target_dir)

    manifest = json.loads((target_dir / "manifest.json").read_text(encoding="utf-8"))
    duration_ms = int(manifest["durationMs"])
    etag = str(manifest.get("etag") or f'"{sha256_file(target_dir / "day.m4a")[:24]}"')

    with db_session(config.db_path) as conn:
        conn.execute(
            """
            INSERT OR REPLACE INTO published_days (
                service_date, revision, mode, timezone, day_start_ms, duration_ms,
                media_rel_path, manifest_rel_path, cues_rel_path, etag, published_at
            ) VALUES ('evergreen', ?, 'evergreen', ?, 0, ?, ?, ?, ?, ?, ?)
            """,
            (
                revision,
                config.timezone,
                duration_ms,
                f"evergreen/{revision}/day.m4a",
                f"evergreen/{revision}/manifest.json",
                f"evergreen/{revision}/cues.json",
                etag,
                datetime.now(timezone.utc).isoformat(),
            ),
        )

    return {
        "serviceDate": "evergreen",
        "revision": revision,
        "mode": "evergreen",
        "durationMs": duration_ms,
        "mediaPath": str(target_dir / "day.m4a"),
    }


def _load_protected_revision_refs(db_path: Path, extra: set[tuple[str, str]] | None = None) -> set[tuple[str, str]]:
    protected = set(extra or set())
    conn = connect_db(db_path)
    try:
        for row in conn.execute("SELECT service_date, revision FROM published_days").fetchall():
            protected.add((row["service_date"], row["revision"]))
        for row in conn.execute("SELECT service_date, revision FROM published_history").fetchall():
            protected.add((row["service_date"], row["revision"]))
        for row in conn.execute(
            "SELECT service_date, revision FROM day_plans WHERE status IN ('ready', 'rendering', 'published')"
        ).fetchall():
            protected.add((row["service_date"], row["revision"]))
    finally:
        conn.close()
    return protected


def cleanup_old_revisions(
    config: RadioConfig,
    protected_refs: set[tuple[str, str]] | None = None,
    dry_run: bool = True,
) -> dict[str, Any]:
    """
    Safe retention cleanup (dry_run=True by default!).
    Strictly enumerates ONLY formal YYYY-MM-DD service date directories containing verified revision
    manifests — automatically excluding demo_sandbox, evergreen, unknown hierarchies, and .staging-*.
    Re-reads the DB protected set immediately before deletion when dry_run=False.
    """
    date_dir_re = re.compile(r"^\d{4}-\d{2}-\d{2}$")
    protected = _load_protected_revision_refs(config.db_path, protected_refs)

    candidates: list[str] = []
    removed: list[str] = []
    if not config.broadcast_dir.exists():
        return {"dryRun": dry_run, "candidates": candidates, "removed": removed}

    for day_dir in sorted(config.broadcast_dir.iterdir()):
        if not day_dir.is_dir() or not date_dir_re.match(day_dir.name):
            continue
        for rev_dir in sorted(day_dir.iterdir()):
            if not rev_dir.is_dir() or rev_dir.name.startswith(".staging-"):
                continue
            if not (rev_dir / "manifest.json").is_file():
                continue
            if (day_dir.name, rev_dir.name) in protected:
                continue
            rel = f"{day_dir.name}/{rev_dir.name}"
            candidates.append(rel)
            if not dry_run:
                # Re-verify protected set immediately before destructive delete
                live_protected = _load_protected_revision_refs(config.db_path, protected_refs)
                if (day_dir.name, rev_dir.name) in live_protected:
                    continue
                shutil.rmtree(rev_dir)
                removed.append(rel)
    return {"dryRun": dry_run, "candidates": candidates, "removed": removed}
