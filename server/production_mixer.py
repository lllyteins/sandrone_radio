from __future__ import annotations

import json
import shutil
import subprocess
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from .config import RadioConfig
from .db import connect_db, db_session, init_db
from .mixer import build_demo_90s_broadcast
from .scanner import measure_loudness, probe_audio, sha256_file
from .scheduler import SAMPLE_RATE_48K, compute_service_day_bounds


class DiskSpaceError(RuntimeError):
    """Raised when available disk space is below the configured safety watermark."""


def check_disk_watermark(target_dir: Path, min_free_mb: int = 512) -> int:
    """Verify free disk space in MB; raises DiskSpaceError if below watermark."""
    target_dir.mkdir(parents=True, exist_ok=True)
    usage = shutil.disk_usage(target_dir)
    free_mb = usage.free // (1024 * 1024)
    if free_mb < min_free_mb:
        raise DiskSpaceError(
            f"Insufficient disk space at {target_dir}: {free_mb} MB free < {min_free_mb} MB watermark"
        )
    return int(free_mb)


@dataclass
class RenderPlanResult:
    service_date: str
    revision: str
    media_path: Path
    duration_ms: int
    render_seconds: float
    loudness_lufs: float | None
    true_peak_dbtp: float | None


def _decode_to_pcm_s16le_48k_stereo(path: Path, max_samples: int) -> bytes:
    """Decode an audio file cleanly to raw 48kHz stereo signed 16-bit PCM bytes."""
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
    min_free_mb: int = 512,
    max_events_limit: int | None = None,
    source_root: Path | None = None,
    broadcast_tier: str = "production",
) -> RenderPlanResult:
    """
    Stream-render a scheduled day_plan directly into a single continuous 48kHz stereo PCM pipe ->
    single-pass AAC-LC 48k stereo 160kbps M4A (+faststart, loudnorm -16 LUFS / TP <= -1.2 dBTP).
    - Stages on the SAME filesystem as broadcast_dir and refuses overwriting existing immutable revisions.
    - Reads real selected track files from source_root (default config.music_dir, read-only) and validated WAVs.
    """
    check_disk_watermark(config.work_dir, min_free_mb=min_free_mb)
    check_disk_watermark(config.broadcast_dir, min_free_mb=min_free_mb)
    init_db(config.db_path)

    target_parent = config.broadcast_dir / service_date
    target_parent.mkdir(parents=True, exist_ok=True)
    target_dir = target_parent / revision
    if target_dir.exists():
        raise FileExistsError(
            f"Immutable revision already exists at {target_dir}; allocate a new revision ID instead of overwriting"
        )

    music_root = source_root or config.music_dir
    t0 = time.monotonic()
    with db_session(config.db_path) as conn:
        plan = conn.execute(
            "SELECT * FROM day_plans WHERE service_date = ? AND revision = ?",
            (service_date, revision),
        ).fetchone()
        if not plan:
            raise ValueError(f"DayPlan {service_date}/{revision} not found")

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

        conn.execute(
            "UPDATE day_plans SET status = 'rendering', updated_at = ? WHERE service_date = ? AND revision = ?",
            (datetime.now(timezone.utc).isoformat(), service_date, revision),
        )

    staging_dir = target_parent / f".staging-{revision}"
    if staging_dir.exists():
        shutil.rmtree(staging_dir)
    staging_dir.mkdir(parents=True, exist_ok=True)
    m4a_staging = staging_dir / "day.m4a"

    # Spawn single-pass FFmpeg AAC-LC 160k +faststart encoder reading continuous 48k stereo s16le PCM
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
        "loudnorm=I=-16:TP=-1.2:LRA=11",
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
                if track_file.is_file():
                    pcm = _decode_to_pcm_s16le_48k_stereo(track_file, ev_samples)
                else:
                    pcm = bytes(ev_samples * 4)
                proc.stdin.write(pcm)
            else:
                # Spoken / stinger event: write voiced clips sequentially or clean silence
                ev_lines = lines_by_event.get(ev["event_id"], [])
                written_samples = 0
                for line in ev_lines:
                    wav_rel = line.get("wav_rel_path")
                    wav_path = (config.state_dir / wav_rel) if wav_rel else None
                    if wav_path and wav_path.is_file():
                        line_dur_ms = int(line.get("duration_ms") or 1200)
                        line_samples = min(ev_samples - written_samples, (line_dur_ms * SAMPLE_RATE_48K) // 1000)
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
                    # Stream remaining silence in 1-second chunks (zero large allocations)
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
        raise

    probed = probe_audio(m4a_staging)
    actual_dur_ms = int(round(float(probed["format"]["duration"]) * 1000))
    lufs, tp = measure_loudness(m4a_staging)
    m4a_hash = sha256_file(m4a_staging)
    etag = f'"{m4a_hash[:24]}"'
    render_sec = round(time.monotonic() - t0, 3)

    day_start_ms, _, _ = compute_service_day_bounds(service_date, config.timezone)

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
                "mode": "live",
                "broadcastTier": broadcast_tier,
                "timezone": config.timezone,
                "dayStartMs": day_start_ms,
                "durationMs": actual_dur_ms,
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

    # Atomic same-filesystem rename into immutable broadcast/{serviceDate}/{revision}/
    staging_dir.rename(target_dir)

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
    )


def publish_revision(
    config: RadioConfig,
    service_date: str,
    revision: str,
    mode: str = "live",
) -> dict[str, Any]:
    """
    Verify checksums and transactionally switch published_days pointer to (service_date, revision),
    archiving any prior revision in published_history for instant rollback.
    """
    init_db(config.db_path)
    rev_dir = config.broadcast_dir / service_date / revision
    manifest_path = rev_dir / "manifest.json"
    cues_path = rev_dir / "cues.json"
    media_path = rev_dir / "day.m4a"
    checksums_path = rev_dir / "checksums.json"

    for p in (manifest_path, cues_path, media_path, checksums_path):
        if not p.is_file():
            raise ValueError(f"Cannot publish incomplete revision {service_date}/{revision}: missing {p.name}")

    checksums = json.loads(checksums_path.read_text(encoding="utf-8"))
    if sha256_file(media_path) != checksums.get("day.m4a"):
        raise ValueError(f"Checksum mismatch for {media_path}")

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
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

    return {
        "serviceDate": service_date,
        "revision": revision,
        "mode": mode,
        "publishedAt": now_iso,
    }


def rollback_service_date(config: RadioConfig, service_date: str) -> dict[str, Any]:
    """Atomically roll back published_days for service_date to the most recent prior revision in published_history."""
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

        media_path = config.broadcast_dir / prev["media_rel_path"]
        if not media_path.is_file():
            raise ValueError(f"Prior revision media missing on disk: {prev['media_rel_path']}")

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
    """Build and publish an undated emergency evergreen broadcast (mode='evergreen')."""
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


def cleanup_old_revisions(
    config: RadioConfig,
    protected_refs: set[tuple[str, str]] | None = None,
) -> list[str]:
    """
    Remove unreferenced broadcast revisions while strictly protecting:
    - All currently published revisions in published_days
    - Evergreen emergency revisions
    - Any revision in protected_refs (e.g. active replay listeners)
    """
    protected = set(protected_refs or set())
    conn = connect_db(config.db_path)
    try:
        for row in conn.execute("SELECT service_date, revision FROM published_days").fetchall():
            protected.add((row["service_date"], row["revision"]))
    finally:
        conn.close()

    removed: list[str] = []
    if not config.broadcast_dir.exists():
        return removed

    for day_dir in sorted(config.broadcast_dir.iterdir()):
        if not day_dir.is_dir() or day_dir.name == "evergreen":
            continue
        for rev_dir in sorted(day_dir.iterdir()):
            if not rev_dir.is_dir():
                continue
            if (day_dir.name, rev_dir.name) in protected:
                continue
            shutil.rmtree(rev_dir)
            removed.append(f"{day_dir.name}/{rev_dir.name}")
    return removed
