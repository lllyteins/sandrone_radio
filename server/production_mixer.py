from __future__ import annotations

import json
import re
import shutil
import subprocess
import time
import uuid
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


def _mix_pcm_s16le_overlap(voice_tail: bytes, music_head: bytes, duck_gain: float = 0.2512) -> bytes:
    """Mix 48kHz stereo s16le voice tail with ducked music intro (sample #0 preserved)."""
    from array import array

    v = array("h")
    m = array("h")
    v.frombytes(voice_tail)
    m.frombytes(music_head)
    n = min(len(v), len(m))
    out = array("h", [0] * n)
    for i in range(n):
        val = int(v[i] + m[i] * duck_gain)
        if val > 32767:
            val = 32767
        elif val < -32768:
            val = -32768
        out[i] = val
    return out.tobytes()


def _apply_s_curve_gain_s16le(pcm: bytes, start_gain: float = 0.2512, end_gain: float = 1.0) -> bytes:
    """Smoothly raise 48kHz stereo s16le gain from duck_gain back to 1.0 via S-curve."""
    from array import array

    arr = array("h")
    arr.frombytes(pcm)
    frames = len(arr) // 2
    if frames <= 0:
        return pcm
    inv = 1.0 / max(1, frames - 1)
    span = end_gain - start_gain
    for f in range(frames):
        t = f * inv
        g = start_gain + span * (t * t * (3.0 - 2.0 * t))
        idx = f * 2
        lv = int(arr[idx] * g)
        rv = int(arr[idx + 1] * g)
        arr[idx] = 32767 if lv > 32767 else (-32768 if lv < -32768 else lv)
        arr[idx + 1] = 32767 if rv > 32767 else (-32768 if rv < -32768 else rv)
    return arr.tobytes()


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
            for r in conn.execute("SELECT id, rel_path, title, artist FROM tracks").fetchall()
        }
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
        mix_decisions: list[dict[str, Any]] = []
        voice_dependencies: list[dict[str, Any]] = []
        cursor_samples = 0

        # Filter out empty music_only L/P events so they NEVER emit dead silence holes!
        active_events: list[dict[str, Any]] = []
        for ev in events:
            if ev["kind"] in ("L", "P"):
                ev_lines = lines_by_event.get(ev["event_id"], [])
                if not ev_lines:
                    mix_decisions.append(
                        {
                            "eventId": ev["event_id"],
                            "kind": ev["kind"],
                            "action": "omitted_music_only_no_silence_hole",
                        }
                    )
                    continue
            active_events.append(ev)

        # Rebalance compiled 48kHz timeline to exact target service-day duration for production renders
        def _line_pause_samples(line_row: dict[str, Any], is_last: bool) -> int:
            if is_last:
                return 0
            raw_pms = line_row.get("pause_after_ms")
            pms = 320 if raw_pms is None else max(0, min(10000, int(raw_pms)))
            return (pms * SAMPLE_RATE_48K) // 1000

        if not is_audition:
            _, _, day_target_samples = compute_service_day_bounds(service_date, plan["timezone"])
            target_day_samples = int(plan["total_duration_samples_48k"]) if allow_short_test else day_target_samples

            def _estimate_compiled_samples(ev_list: list[dict[str, Any]]) -> int:
                est = 0
                prev_ov = 0
                for j, e in enumerate(ev_list):
                    if e["kind"] == "M":
                        s = int(e["end_sample"]) - int(e["start_sample"])
                        ov = min(prev_ov, s // 2) if prev_ov > 0 else 0
                        est += s - ov
                        prev_ov = 0
                    elif e["kind"] == "B":
                        est += max(0, int(e["end_sample"]) - int(e["start_sample"]))
                        prev_ov = 0
                    else:
                        el = lines_by_event.get(e["event_id"], [])
                        sp_s = 0
                        for li, ln in enumerate(el):
                            wp = (config.state_dir / ln["wav_rel_path"]) if ln.get("wav_rel_path") else None
                            if wp and wp.is_file():
                                sp_s += len(_decode_full_pcm_s16le_48k_stereo(wp)) // 4
                            sp_s += _line_pause_samples(ln, li == len(el) - 1)
                        est += sp_s
                        nxt = ev_list[j + 1] if (j + 1) < len(ev_list) else None
                        if nxt and nxt["kind"] == "M":
                            safe_ms = int(nxt.get("overlap_intro_ms") or 0)
                            edir = json.loads(e.get("direction_json") or "{}")
                            req_ms = edir.get("requestedOverlapMs")
                            if safe_ms > 0 and (req_ms is None or int(req_ms) > 0):
                                eff_ms = min(safe_ms, int(req_ms) if req_ms is not None else min(safe_ms, 2600))
                                prev_ov = min((eff_ms * SAMPLE_RATE_48K) // 1000, sp_s // 2)
                            else:
                                prev_ov = 0
                        else:
                            prev_ov = 0
                return est

            est_total = _estimate_compiled_samples(active_events)
            deficit = target_day_samples - est_total
            used_tids = {e.get("track_id") for e in active_events if e["kind"] == "M" and e.get("track_id")}
            filler_idx = 0

            # 1. Fill deficit with compliant unused tracks from the plan's pool
            if deficit > 0 and pool_fillers:
                ordered_fillers = [f for f in pool_fillers if f["id"] not in used_tids] + [
                    f for f in pool_fillers if f["id"] in used_tids
                ]
                for cand in ordered_fillers:
                    c_dur = int(cand["duration_samples_48k"])
                    if c_dur <= 0 or c_dur > deficit:
                        continue
                    tfile = music_root / cand["rel_path"]
                    if not tfile.is_file():
                        continue
                    filler_idx += 1
                    active_events.append(
                        {
                            "event_id": f"M-fill-{filler_idx:03d}",
                            "kind": "M",
                            "title": cand["title"],
                            "subtitle": cand["artist"],
                            "track_id": cand["id"],
                            "start_sample": 0,
                            "end_sample": c_dur,
                            "overlap_intro_ms": 0,
                            "teaser": None,
                            "direction_json": "{}",
                            "is_special": 0,
                        }
                    )
                    deficit -= c_dur
                    mix_decisions.append({"eventId": f"M-fill-{filler_idx:03d}", "action": "balanced_filler_track", "samples": c_dur})
                    if deficit <= 0:
                        break

            # 2. Fill remaining tail with loopable room_tone B asset (no dead silence!)
            if deficit > 0:
                rt_asset = _resolve_b_asset_path(config, {"intentionalRoomTone": True})
                if rt_asset is not None:
                    active_events.append(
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
                            "direction_json": json.dumps({"intentionalRoomTone": True}),
                            "is_special": 0,
                        }
                    )
                    mix_decisions.append({"eventId": "B-balance-tail", "action": "balanced_room_tone_tail", "samples": deficit})
                    deficit = 0
                elif abs(deficit) > (250 * SAMPLE_RATE_48K) // 1000:
                    raise PreflightBlockedError(
                        [
                            f"Compiled production timeline is short by {deficit / SAMPLE_RATE_48K:.2f}s "
                            f"(target={target_day_samples / SAMPLE_RATE_48K:.2f}s) and no compliant filler track or loopable room_tone is available"
                        ]
                    )

            # 3. Trim excess from trailing loopable B room_tone if present; refuse truncating speech!
            if deficit < 0:
                excess = -deficit
                if active_events and active_events[-1]["kind"] == "B":
                    tail_dir = json.loads(active_events[-1].get("direction_json") or "{}")
                    tail_len = int(active_events[-1]["end_sample"]) - int(active_events[-1]["start_sample"])
                    if tail_dir.get("intentionalRoomTone") and tail_len > excess:
                        active_events[-1] = dict(active_events[-1])
                        active_events[-1]["end_sample"] = int(active_events[-1]["start_sample"]) + (tail_len - excess)
                        excess = 0
                if excess > (250 * SAMPLE_RATE_48K) // 1000:
                    raise PreflightBlockedError(
                        [f"Compiled production timeline exceeds service day by {excess / SAMPLE_RATE_48K:.2f}s; refusing to truncate speech"]
                    )

        pending_overlap_voice_pcm: bytes = b""
        pending_overlap_samples = 0

        for idx, ev in enumerate(active_events):
            ev_samples = int(ev["end_sample"]) - int(ev["start_sample"])
            if ev_samples <= 0:
                continue

            if ev["kind"] == "M" and ev["track_id"] in tracks_by_id:
                tr = tracks_by_id[ev["track_id"]]
                track_file = music_root / tr["rel_path"]
                if not track_file.is_file():
                    raise FileNotFoundError(f"Missing track file during render: {track_file}")
                pcm = _decode_to_pcm_s16le_48k_stereo(track_file, ev_samples)
                track_samples = len(pcm) // 4
                if track_samples <= 0:
                    raise RuntimeError(f"Decoded 0 samples for track {track_file}")

                overlap_s = min(pending_overlap_samples, track_samples // 2) if pending_overlap_voice_pcm else 0
                if overlap_s > 0:
                    # Flush any un-overlapped prefix of pending voice if track was shorter than expected
                    if overlap_s < pending_overlap_samples:
                        extra = (pending_overlap_samples - overlap_s) * 4
                        proc.stdin.write(pending_overlap_voice_pcm[:extra])
                        pending_overlap_voice_pcm = pending_overlap_voice_pcm[extra:]
                    mixed_head = _mix_pcm_s16le_overlap(
                        pending_overlap_voice_pcm[: overlap_s * 4],
                        pcm[: overlap_s * 4],
                        duck_gain=0.2512,
                    )
                    proc.stdin.write(mixed_head)
                    rise_s = min(SAMPLE_RATE_48K, track_samples - overlap_s)
                    if rise_s > 0:
                        risen = _apply_s_curve_gain_s16le(
                            pcm[overlap_s * 4 : (overlap_s + rise_s) * 4],
                            start_gain=0.2512,
                            end_gain=1.0,
                        )
                        proc.stdin.write(risen)
                    rem_offset = (overlap_s + rise_s) * 4
                    if rem_offset < len(pcm):
                        proc.stdin.write(pcm[rem_offset:])
                    audio_start_sample = cursor_samples - overlap_s
                    foreground_start_sample = cursor_samples
                    cursor_samples += track_samples - overlap_s
                    pending_overlap_voice_pcm = b""
                    pending_overlap_samples = 0
                else:
                    if pending_overlap_voice_pcm:
                        proc.stdin.write(pending_overlap_voice_pcm)
                        pending_overlap_voice_pcm = b""
                        pending_overlap_samples = 0
                    proc.stdin.write(pcm)
                    audio_start_sample = cursor_samples
                    foreground_start_sample = cursor_samples
                    cursor_samples += track_samples

                fg_start_ms = (foreground_start_sample * 1000) // SAMPLE_RATE_48K
                audio_start_ms = (audio_start_sample * 1000) // SAMPLE_RATE_48K
                ev_end_ms = (cursor_samples * 1000) // SAMPLE_RATE_48K
                hh = (fg_start_ms // 3_600_000) % 24
                mm = (fg_start_ms // 60_000) % 60
                ss = (fg_start_ms // 1_000) % 60
                manifest_events.append(
                    {
                        "id": ev["event_id"],
                        "kind": "M",
                        "title": ev["title"],
                        "subtitle": ev.get("subtitle"),
                        "stationTime": f"{hh:02d}:{mm:02d}:{ss:02d}",
                        "startMs": fg_start_ms,
                        "audioStartMs": audio_start_ms,
                        "foregroundStartMs": fg_start_ms,
                        "overlapIntroMs": (overlap_s * 1000) // SAMPLE_RATE_48K,
                        "endMs": ev_end_ms,
                        "credit": ev.get("subtitle"),
                        "teaser": ev.get("teaser"),
                        "isSpecial": bool(ev.get("is_special")),
                        "spokenLines": [],
                    }
                )
                mix_decisions.append(
                    {
                        "eventId": ev["event_id"],
                        "kind": "M",
                        "audioStartSample": audio_start_sample,
                        "foregroundStartSample": foreground_start_sample,
                        "overlapSamples": overlap_s,
                    }
                )
            elif ev["kind"] == "B":
                if pending_overlap_voice_pcm:
                    proc.stdin.write(pending_overlap_voice_pcm)
                    pending_overlap_voice_pcm = b""
                    pending_overlap_samples = 0
                direction = json.loads(ev.get("direction_json") or "{}")
                b_asset = _resolve_b_asset_path(config, direction)
                if b_asset is None:
                    raise FileNotFoundError(f"B event {ev['event_id']} missing required audio asset")
                b_pcm = _decode_b_asset_pcm(
                    b_asset,
                    ev_samples,
                    loop_if_short=bool(direction.get("intentionalRoomTone")),
                )
                b_samples = len(b_pcm) // 4
                proc.stdin.write(b_pcm)
                ev_start_ms = (cursor_samples * 1000) // SAMPLE_RATE_48K
                ev_end_ms = ((cursor_samples + b_samples) * 1000) // SAMPLE_RATE_48K
                hh = (ev_start_ms // 3_600_000) % 24
                mm = (ev_start_ms // 60_000) % 60
                ss = (ev_start_ms // 1_000) % 60
                manifest_events.append(
                    {
                        "id": ev["event_id"],
                        "kind": "B",
                        "title": ev["title"],
                        "subtitle": ev.get("subtitle"),
                        "stationTime": f"{hh:02d}:{mm:02d}:{ss:02d}",
                        "startMs": ev_start_ms,
                        "audioStartMs": ev_start_ms,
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
                        "assetFile": b_asset.name,
                        "samples": b_samples,
                    }
                )
                cursor_samples += b_samples
            else:
                if pending_overlap_voice_pcm:
                    proc.stdin.write(pending_overlap_voice_pcm)
                    pending_overlap_voice_pcm = b""
                    pending_overlap_samples = 0

                ev_lines = lines_by_event.get(ev["event_id"], [])
                speech_chunks: list[bytes] = []
                written_samples = 0
                ev_start_sample = cursor_samples
                for l_i, line in enumerate(ev_lines):
                    wav_rel = line.get("wav_rel_path")
                    wav_path = (config.state_dir / wav_rel) if wav_rel else None
                    if not wav_path or not wav_path.is_file():
                        raise FileNotFoundError(f"Missing voice WAV during render: {wav_rel}")
                    line_pcm = _decode_full_pcm_s16le_48k_stereo(wav_path)
                    line_samples = len(line_pcm) // 4
                    if line_samples <= 0:
                        continue
                    voice_dependencies.append(
                        {
                            "lineId": line["line_id"],
                            "takeId": line.get("take_id"),
                            "cacheKey": line.get("take_cache_key"),
                            "wavRelPath": wav_rel,
                            "wavSha": line.get("approved_wav_sha") or sha256_file(wav_path),
                            "reviewRun": line.get("approval_run"),
                        }
                    )
                    c_start_ms = ((ev_start_sample + written_samples) * 1000) // SAMPLE_RATE_48K
                    c_end_ms = ((ev_start_sample + written_samples + line_samples) * 1000) // SAMPLE_RATE_48K
                    cues_out.append(
                        {
                            "id": line["line_id"],
                            "eventId": ev["event_id"],
                            "startMs": c_start_ms,
                            "spokenEndMs": c_end_ms,
                            "hideMs": c_end_ms + 300,
                            "text": line["display_text"],
                        }
                    )
                    speech_chunks.append(line_pcm)
                    written_samples += line_samples
                    pause_s = _line_pause_samples(line, l_i == len(ev_lines) - 1)
                    if pause_s > 0:
                        speech_chunks.append(bytes(pause_s * 4))
                        written_samples += pause_s

                full_speech_pcm = b"".join(speech_chunks)
                speech_samples = len(full_speech_pcm) // 4
                if speech_samples <= 0:
                    continue

                # Determine safe overlap with the immediately following M event (beat-1 vocal protection!)
                next_ev = active_events[idx + 1] if (idx + 1) < len(active_events) else None
                overlap_s = 0
                if next_ev and next_ev["kind"] == "M":
                    safe_intro_ms = int(next_ev.get("overlap_intro_ms") or 0)
                    ev_dir = json.loads(ev.get("direction_json") or "{}")
                    req_overlap_ms = ev_dir.get("requestedOverlapMs")
                    if safe_intro_ms > 0 and (req_overlap_ms is None or int(req_overlap_ms) > 0):
                        eff_ms = min(
                            safe_intro_ms,
                            int(req_overlap_ms) if req_overlap_ms is not None else min(safe_intro_ms, 2600),
                        )
                        overlap_s = min((eff_ms * SAMPLE_RATE_48K) // 1000, speech_samples // 2)

                if overlap_s > 0:
                    split_byte = (speech_samples - overlap_s) * 4
                    if split_byte > 0:
                        proc.stdin.write(full_speech_pcm[:split_byte])
                    pending_overlap_voice_pcm = full_speech_pcm[split_byte:]
                    pending_overlap_samples = overlap_s
                else:
                    proc.stdin.write(full_speech_pcm)

                ev_start_ms = (ev_start_sample * 1000) // SAMPLE_RATE_48K
                ev_end_ms = ((ev_start_sample + speech_samples) * 1000) // SAMPLE_RATE_48K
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
                        "audioStartMs": ev_start_ms,
                        "foregroundStartMs": ev_start_ms,
                        "endMs": ev_end_ms,
                        "credit": None,
                        "teaser": ev.get("teaser"),
                        "isSpecial": bool(ev.get("is_special")),
                        "spokenLines": [l["display_text"] for l in ev_lines],
                    }
                )
                cursor_samples += speech_samples

        if pending_overlap_voice_pcm:
            proc.stdin.write(pending_overlap_voice_pcm)
            pending_overlap_voice_pcm = b""
            pending_overlap_samples = 0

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
                    "sampleRate": actual_sr,
                    "mediaFile": "day.m4a",
                    "etag": etag,
                    "renderMetrics": {
                        "renderSeconds": render_sec,
                        "loudnessLufs": lufs,
                        "truePeakDbtp": tp,
                    },
                    "voiceDependencies": voice_dependencies,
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
