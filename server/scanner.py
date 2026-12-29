from __future__ import annotations

import hashlib
import json
import re
import subprocess
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .db import db_session, init_db

SUPPORTED_EXTENSIONS = {".flac", ".wav", ".mp3", ".m4a", ".ogg"}


@dataclass
class ScanSummary:
    scanned: int
    playable: int
    unplayable: int
    missing_marked: int


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def probe_audio(path: Path) -> dict:
    """Run ffprobe to inspect audio duration, stream info, and tags."""
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-show_entries",
        "format=duration,size:format_tags=title,artist,album:stream=codec_type,sample_rate,channels,duration",
        "-of",
        "json",
        str(path),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if res.returncode != 0:
        raise RuntimeError(res.stderr.strip() or f"ffprobe failed for {path.name}")
    return json.loads(res.stdout)


def measure_loudness(path: Path) -> tuple[float | None, float | None]:
    """Measure integrated LUFS and true peak (dBTP) using FFmpeg loudnorm filter."""
    cmd = [
        "ffmpeg",
        "-hide_banner",
        "-nostats",
        "-i",
        str(path),
        "-af",
        "loudnorm=I=-16:TP=-1.2:LRA=11:print_format=json",
        "-f",
        "null",
        "-",
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, check=False)
    match = re.search(r"\{\s*\"input_i\"[\s\S]*?\}", res.stderr)
    if not match:
        return None, None
    try:
        data = json.loads(match.group(0))
        lufs = float(data["input_i"]) if data.get("input_i") not in (None, "-inf", "inf") else None
        tp = float(data["input_tp"]) if data.get("input_tp") not in (None, "-inf", "inf") else None
        return lufs, tp
    except (ValueError, KeyError, json.JSONDecodeError):
        return None, None


def scan_music_library(music_dir: Path, db_path: Path) -> ScanSummary:
    """
    Scan read-only music_dir for supported audio files, measure duration_samples_48k and loudness,
    track renames via content_hash, and mark vanished files unplayable without touching source files.
    """
    init_db(db_path)
    now_iso = datetime.now(timezone.utc).isoformat()
    found_rel_paths: set[str] = set()
    scanned = 0
    playable = 0
    unplayable = 0

    files = (
        sorted(
            p
            for p in music_dir.rglob("*")
            if p.is_file() and p.suffix.lower() in SUPPORTED_EXTENSIONS
        )
        if music_dir.exists()
        else []
    )

    with db_session(db_path) as conn:
        for file_path in files:
            scanned += 1
            rel_path = file_path.relative_to(music_dir).as_posix()
            found_rel_paths.add(rel_path)
            st = file_path.stat()

            existing = conn.execute(
                "SELECT id, content_hash, bytes, mtime_ns, playable, disabled_reason FROM tracks WHERE rel_path = ?",
                (rel_path,),
            ).fetchone()
            if (
                existing
                and existing["bytes"] == st.st_size
                and existing["mtime_ns"] == st.st_mtime_ns
                and existing["disabled_reason"] != "missing_file"
            ):
                if existing["playable"]:
                    playable += 1
                else:
                    unplayable += 1
                continue

            content_hash = sha256_file(file_path)
            # If a DIFFERENT recording replaced the file at the exact same rel_path:
            # retire old track A in-place (preserving its immutable id, recording_key, work_key, artist & history!)
            # so old plans referencing A fail preflight cleanly, and insert a brand-new unapproved track B!
            if existing and existing["content_hash"] != content_hash:
                archived_rel = f"{rel_path}#superseded-{existing['id'][-8:]}"
                conn.execute(
                    """
                    UPDATE tracks
                    SET rel_path = ?, playable = 0, disabled_reason = 'replaced_at_path', updated_at = ?
                    WHERE id = ?
                    """,
                    (archived_rel, now_iso, existing["id"]),
                )
                existing = None

            # Bind track_id to (rel_path, content_hash) so a new recording at the same path gets a fresh ID
            # and NEVER inherits old track A's intro_safe_ms, pool_members approval, or last_played_at!
            track_id = (
                existing["id"]
                if existing
                else f"trk-{hashlib.sha256(f'{rel_path}|{content_hash}'.encode('utf-8')).hexdigest()[:12]}"
            )
            recording_key = f"rec-{content_hash[:16]}"
            stem = file_path.stem

            # Preserve last_played_at ONLY if this exact content_hash was previously scanned (e.g. renamed file)
            prev_by_hash = conn.execute(
                "SELECT last_played_at FROM tracks WHERE content_hash = ? AND last_played_at IS NOT NULL ORDER BY updated_at DESC LIMIT 1",
                (content_hash,),
            ).fetchone()
            inherited_last_played = prev_by_hash["last_played_at"] if prev_by_hash else None

            try:
                probed = probe_audio(file_path)
                fmt = probed.get("format", {})
                streams = [s for s in probed.get("streams", []) if s.get("codec_type") == "audio"]
                if not streams:
                    raise RuntimeError("no audio stream")
                duration_sec = float(fmt.get("duration") or streams[0].get("duration") or 0.0)
                if duration_sec <= 0.1:
                    raise RuntimeError("duration too short")
                duration_samples_48k = int(round(duration_sec * 48_000))
                tags = fmt.get("tags") or {}
                title = str(tags.get("title") or stem)
                artist = str(tags.get("artist") or "未标艺人")
                work_key = f"wrk-{hashlib.sha1(title.lower().encode('utf-8')).hexdigest()[:12]}"
                lufs, tp = measure_loudness(file_path)
                is_playable = 1
                disabled_reason = None
                playable += 1
            except Exception as exc:
                duration_samples_48k = 0
                title = stem
                artist = "未知"
                work_key = f"wrk-{hashlib.sha1(stem.lower().encode('utf-8')).hexdigest()[:12]}"
                lufs, tp = None, None
                is_playable = 0
                disabled_reason = str(exc)
                unplayable += 1

            conn.execute(
                """
                INSERT INTO tracks (
                    id, recording_key, work_key, rel_path, content_hash, bytes, mtime_ns,
                    duration_samples_48k, title, artist, tags_json, loudness_lufs, true_peak_dbtp,
                    intro_safe_ms, first_vocal_ms, playable, disabled_reason, last_played_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(rel_path) DO UPDATE SET
                    id=excluded.id,
                    recording_key=excluded.recording_key,
                    work_key=excluded.work_key,
                    content_hash=excluded.content_hash,
                    bytes=excluded.bytes,
                    mtime_ns=excluded.mtime_ns,
                    duration_samples_48k=excluded.duration_samples_48k,
                    title=excluded.title,
                    artist=excluded.artist,
                    loudness_lufs=excluded.loudness_lufs,
                    true_peak_dbtp=excluded.true_peak_dbtp,
                    playable=excluded.playable,
                    disabled_reason=excluded.disabled_reason,
                    last_played_at=COALESCE(tracks.last_played_at, excluded.last_played_at),
                    updated_at=excluded.updated_at
                """,
                (
                    track_id,
                    recording_key,
                    work_key,
                    rel_path,
                    content_hash,
                    st.st_size,
                    st.st_mtime_ns,
                    duration_samples_48k,
                    title,
                    artist,
                    json.dumps({}, ensure_ascii=False),
                    lufs,
                    tp,
                    0,  # Strict default: 0ms safe intro until explicitly measured/approved
                    None,
                    is_playable,
                    disabled_reason,
                    inherited_last_played,
                    now_iso,
                ),
            )

        # Mark missing files unplayable without deleting history
        missing_marked = 0
        rows = conn.execute("SELECT rel_path FROM tracks WHERE playable = 1").fetchall()
        for row in rows:
            if row["rel_path"] not in found_rel_paths:
                conn.execute(
                    "UPDATE tracks SET playable = 0, disabled_reason = 'missing_file', updated_at = ? WHERE rel_path = ?",
                    (now_iso, row["rel_path"]),
                )
                missing_marked += 1

    return ScanSummary(
        scanned=scanned,
        playable=playable,
        unplayable=unplayable,
        missing_marked=missing_marked,
    )
