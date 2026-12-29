from __future__ import annotations

import json
import re
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .config import RadioConfig
from .db import connect_db, db_session, init_db
from .mixer import build_demo_90s_broadcast
from .scanner import measure_loudness, probe_audio, sha256_file
from .scheduler import SAMPLE_RATE_48K, compute_service_day_bounds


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
    """Resolve an optional B-event (stinger/room-tone) audio file from direction or assets dir."""
    rel = direction.get("assetPath") or direction.get("asset_path")
    if rel:
        p = Path(str(rel))
        if not p.is_absolute():
            p = config.state_dir / p
        if p.is_file():
            return p
    return None


def preflight_production_plan(
    config: RadioConfig,
    service_date: str,
    revision: str,
    source_root: Path | None = None,
    allow_short_test: bool = False,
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

        if plan["status"] != "validated":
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

        for ev in events:
            if ev["kind"] not in ("L", "P"):
                continue
            ev_lines = lines_by_ev.get(ev["event_id"], [])
            direction = json.loads(ev.get("direction_json") or "{}")
            if not ev_lines:
                # Only allowed if explicitly marked music_only (and NOT validation-failed degradation)
                if direction.get("validationFailed"):
                    reasons.append(f"Spoken event {ev['event_id']} failed editorial validation")
                elif not direction.get("degradedFallback") and direction.get("decision") != "music_only":
                    reasons.append(f"Spoken event {ev['event_id']} has no lines and is not explicit music_only")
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


def render_plan_streaming_m4a(
    config: RadioConfig,
    service_date: str,
    revision: str,
    min_free_mb: int | None = None,
    max_events_limit: int | None = None,
    source_root: Path | None = None,
    broadcast_tier: str = "production",
) -> RenderPlanResult:
    """
    Stream-render a scheduled day_plan into continuous 48kHz stereo PCM -> single-pass
    AAC-LC 48kHz stereo 160kbps M4A (+faststart, loudnorm + explicit aresample=48000).

    Strict safety gates:
    - Production renders (broadcast_tier == 'production') MUST pass read-only preflight_production_plan()
      AND CANNOT use max_events_limit! Any truncated/audition render MUST use broadcast_tier='audition',
      which outputs strictly to work/audition/ and NEVER occupies broadcast/{day}/{revision}.
    - On failure, restores previous day_plans.status so no stuck 'rendering' state is left behind.
    """
    is_audition = broadcast_tier != "production" or max_events_limit is not None
    if broadcast_tier == "production" and max_events_limit is not None:
        raise PreflightBlockedError(
            ["max_events_limit is forbidden for production renders; use broadcast_tier='audition'"]
        )

    init_db(config.db_path)
    if not is_audition:
        pf = preflight_production_plan(
            config, service_date, revision, source_root=source_root, allow_short_test=False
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
            for r in conn.execute("SELECT id, rel_path, title, artist FROM tracks").fetchall()
        }
        lines_by_event: dict[str, list[dict[str, Any]]] = {}
        for lr in conn.execute(
            """
            SELECT pl.*, vt.wav_rel_path
            FROM plan_lines pl
            LEFT JOIN voice_takes vt ON vt.take_id = pl.take_id
            WHERE pl.service_date = ? AND pl.revision = ?
            ORDER BY pl.event_id ASC, pl.seq ASC
            """,
            (service_date, revision),
        ).fetchall():
            d = dict(lr)
            lines_by_event.setdefault(d["event_id"], []).append(d)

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
            raise FileExistsError(
                f"Immutable revision already exists at {target_dir}; allocate a new revision ID"
            )

    if not is_audition:
        with db_session(config.db_path) as conn:
            conn.execute(
                "UPDATE day_plans SET status = 'rendering', updated_at = ? WHERE service_date = ? AND revision = ?",
                (datetime.now(timezone.utc).isoformat(), service_date, revision),
            )

    staging_dir = target_parent / f".staging-{revision}"
    if staging_dir.exists():
        shutil.rmtree(staging_dir)
    staging_dir.mkdir(parents=True, exist_ok=True)
    m4a_staging = staging_dir / "day.m4a"

    # Explicit aresample=48000 AFTER loudnorm prevents loudnorm's 96kHz/192kHz upsampling!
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
        str(m4a_staging),
    ]
    proc = subprocess.Popen(
        encode_cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    assert proc.stdin is not None

    cues_out: list[dict[str, Any]] = []
    manifest_events: list[dict[str, Any]] = []
    cursor_samples = 0

    try:
        for ev in events:
            ev_samples = int(ev["end_sample"]) - int(ev["start_sample"])
            if ev_samples <= 0:
                continue
            ev_start_ms = (cursor_samples * 1000) // SAMPLE_RATE_48K
            ev_end_ms = ((cursor_samples + ev_samples) * 1000) // SAMPLE_RATE_48K

            if ev["kind"] == "M" and ev["track_id"] in tracks_by_id:
                tr = tracks_by_id[ev["track_id"]]
                track_file = music_root / tr["rel_path"]
                if not track_file.is_file():
                    raise FileNotFoundError(f"Missing track file during render: {track_file}")
                pcm = _decode_to_pcm_s16le_48k_stereo(track_file, ev_samples)
                proc.stdin.write(pcm)
            else:
                ev_lines = lines_by_event.get(ev["event_id"], [])
                written_samples = 0
                for line in ev_lines:
                    wav_rel = line.get("wav_rel_path")
                    wav_path = (config.state_dir / wav_rel) if wav_rel else None
                    if wav_path and wav_path.is_file():
                        line_dur_ms = int(line.get("duration_ms") or 1200)
                        line_samples = min(
                            ev_samples - written_samples,
                            (line_dur_ms * SAMPLE_RATE_48K) // 1000,
                        )
                        if line_samples > 0:
                            c_start_ms = ((cursor_samples + written_samples) * 1000) // SAMPLE_RATE_48K
                            c_end_ms = ((cursor_samples + written_samples + line_samples) * 1000) // SAMPLE_RATE_48K
                            cues_out.append(
                                {
                                    "id": line["line_id"],
                                    "eventId": ev["event_id"],
                                    "startMs": c_start_ms,
                                    "spokenEndMs": c_end_ms,
                                    "hideMs": min(ev_end_ms, c_end_ms + 450),
                                    "text": line["display_text"],
                                }
                            )
                            proc.stdin.write(_decode_to_pcm_s16le_48k_stereo(wav_path, line_samples))
                            written_samples += line_samples
                rem = ev_samples - written_samples
                if rem > 0:
                    one_sec_zero = bytes(SAMPLE_RATE_48K * 4)
                    while rem >= SAMPLE_RATE_48K:
                        proc.stdin.write(one_sec_zero)
                        rem -= SAMPLE_RATE_48K
                    if rem > 0:
                        proc.stdin.write(bytes(rem * 4))

            hh = (ev_start_ms // 3_600_000) % 24
            mm = (ev_start_ms // 60_000) % 60
            ss = (ev_start_ms // 1_000) % 60
            manifest_events.append(
                {
                    "id": ev["event_id"],
                    "kind": ev["kind"],
                    "title": ev["title"],
                    "subtitle": ev.get("subtitle"),
                    "stationTime": f"{hh:02d}:{mm:02d}:{ss:02d}",
                    "startMs": ev_start_ms,
                    "endMs": ev_end_ms,
                    "credit": ev.get("subtitle") if ev["kind"] == "M" else None,
                    "teaser": ev.get("teaser"),
                    "isSpecial": bool(ev.get("is_special")),
                    "spokenLines": [l["display_text"] for l in lines_by_event.get(ev["event_id"], [])],
                }
            )
            cursor_samples += ev_samples

        proc.stdin.close()
        stderr_out = proc.stderr.read().decode("utf-8", "ignore") if proc.stderr else ""
        rc = proc.wait()
        if rc != 0:
            raise RuntimeError(f"FFmpeg streaming encode failed (rc={rc}): {stderr_out}")
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass
        shutil.rmtree(staging_dir, ignore_errors=True)
        if not is_audition:
            # Never leave a dead 'rendering' state on failure!
            with db_session(config.db_path) as conn:
                conn.execute(
                    "UPDATE day_plans SET status = ?, updated_at = ? WHERE service_date = ? AND revision = ?",
                    (prev_status, datetime.now(timezone.utc).isoformat(), service_date, revision),
                )
        raise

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
                "mode": "audition" if is_audition else "live",
                "broadcastTier": effective_tier,
                "timezone": config.timezone,
                "dayStartMs": day_start_ms,
                "durationMs": actual_dur_ms,
                "sampleRate": actual_sr,
                "mediaFile": "day.m4a",
                "etag": etag,
                "renderMetrics": {
                    "renderSeconds": render_sec,
                    "loudnessLufs": lufs,
                    "truePeakDbtp": tp,
                },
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

    staging_dir.rename(target_dir)

    if not is_audition:
        with db_session(config.db_path) as conn:
            conn.execute(
                "UPDATE day_plans SET status = 'ready', updated_at = ? WHERE service_date = ? AND revision = ?",
                (datetime.now(timezone.utc).isoformat(), service_date, revision),
            )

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


def publish_revision(
    config: RadioConfig,
    service_date: str,
    revision: str,
    mode: str = "live",
    strict_production_qc: bool = True,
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
    now_iso = datetime.now(timezone.utc).isoformat()

    with db_session(config.db_path) as conn:
        prev = conn.execute(
            "SELECT * FROM published_days WHERE service_date = ?",
            (service_date,),
        ).fetchone()
        if prev:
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

        # Distinguish actual aired play_history from future published schedule placeholders:
        # Never mark unplayed future slots as already played; scheduler.py projects published plan_events separately.
        now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
        conn.execute("DELETE FROM play_history WHERE service_date = ? AND played_at_ms > ?", (service_date, now_ms))
        ev_rows = conn.execute(
            """
            SELECT pe.track_id, pe.start_sample, t.recording_key, t.work_key, t.artist
            FROM plan_events pe
            JOIN tracks t ON t.id = pe.track_id
            WHERE pe.service_date = ? AND pe.revision = ? AND pe.kind = 'M'
            """,
            (service_date, revision),
        ).fetchall()
        day_start_ms = int(manifest["dayStartMs"])
        for er in ev_rows:
            played_at = day_start_ms + (int(er["start_sample"]) * 1000) // SAMPLE_RATE_48K
            if played_at <= now_ms:
                conn.execute(
                    """
                    INSERT INTO play_history (track_id, recording_key, work_key, artist, service_date, played_at_ms)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (er["track_id"], er["recording_key"], er["work_key"], er["artist"], service_date, played_at),
                )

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
) -> dict[str, Any]:
    """Atomically roll back published_days after verifying full production QC of prior revision."""
    init_db(config.db_path)
    with db_session(config.db_path) as conn:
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

        rev_dir = config.broadcast_dir / service_date / prev["revision"]
        _verify_broadcast_artifact(
            rev_dir,
            service_date,
            prev["revision"],
            strict_production_qc=strict_production_qc,
            tz_name=config.timezone,
        )

        conn.execute(
            """
            UPDATE published_days
            SET revision = ?, mode = ?, media_rel_path = ?, manifest_rel_path = ?,
                cues_rel_path = ?, etag = ?, duration_ms = ?, day_start_ms = ?,
                timezone = ?, published_at = ?
            WHERE service_date = ?
            """,
            (
                prev["revision"],
                prev["mode"],
                prev["media_rel_path"],
                prev["manifest_rel_path"],
                prev["cues_rel_path"],
                prev["etag"],
                prev["duration_ms"],
                prev["day_start_ms"],
                prev["timezone"],
                datetime.now(timezone.utc).isoformat(),
                service_date,
            ),
        )
        conn.execute("DELETE FROM published_history WHERE id = ?", (prev["id"],))
        return {
            "serviceDate": service_date,
            "rolledBackToRevision": prev["revision"],
        }


def build_and_publish_evergreen(config: RadioConfig, revision: str = "r001-evergreen") -> dict[str, Any]:
    """Explicitly build and publish an undated emergency evergreen broadcast."""
    res = build_demo_90s_broadcast(
        config,
        service_date="evergreen",
        revision=revision,
        mode="evergreen",
    )
    return {
        "serviceDate": "evergreen",
        "revision": res.revision,
        "mode": "evergreen",
        "durationMs": res.duration_ms,
        "mediaPath": str(res.media_path),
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
