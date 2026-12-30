"""
CH0713 M1 Library Layer:
- Read-only discovery & snapshot staging (scan_runs -> library_snapshots)
- Four-layer identity: source_files -> recording_versions -> work_key + external_matches
- Audio tag probing (ID3/Vorbis/MP4), LRC credit parsing (BOM, standard, NCM JSON lines)
- Optional offline NCM enrichment & multi-evidence matching (auto vs needs_review vs owner locked)
- Five-dimensional status tracking & bidirectional inspect (recording <-> plan/lines <-> facts)
- Self-contained M1 vertical slice demo (zero accounts, zero NAS, zero GPU)
"""
from __future__ import annotations

import hashlib
import json
import re
import subprocess
import unicodedata
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .db import db_session, init_db

SUPPORTED_EXTS = {".mp3", ".flac", ".wav", ".m4a", ".ogg"}
SAMPLE_RATE_48K = 48000


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()

TEMP_SUFFIXES = (".part", ".tmp", ".crdownload", ".downloading", ".partial")
VERSION_KEYWORDS = (
    "live",
    "remix",
    "instrumental",
    "acoustic",
    "concert",
    "orchestral",
    "off vocal",
    "inst",
    "piano ver",
    "short ver",
    "tv size",
    "demo",
)

CREDIT_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("composer", re.compile(r"^(?:作曲|Composer)\b[^:：]{0,24}[:：]\s*(.+)$", re.IGNORECASE)),
    ("arranger", re.compile(r"^(?:编曲|編曲|Arranger)\b[^:：]{0,24}[:：]\s*(.+)$", re.IGNORECASE)),
    ("lyricist", re.compile(r"^(?:作词|作詞|Lyricist)\b[^:：]{0,24}[:：]\s*(.+)$", re.IGNORECASE)),
    ("chorus", re.compile(r"^(?:合唱|和声|和聲|Chorus|Choir)\b[^:：]{0,24}[:：]\s*(.+)$", re.IGNORECASE)),
    ("vocals", re.compile(r"^(?:人声|人聲|演唱|Vocal|Vocals|Singer)\b[^:：]{0,24}[:：]\s*(.+)$", re.IGNORECASE)),
    ("mixing", re.compile(r"^(?:混音|录混|录音|母带|制作人|Mixing|Mastering|Producer)\b[^:：]{0,24}[:：]\s*(.+)$", re.IGNORECASE)),
    (
        "instruments",
        re.compile(
            r"^(?:演奏|乐器|樂器|哨笛|竖琴|豎琴|钢琴|鋼琴|小提琴|大提琴|吉他|长笛|長笛|手风琴|Tin Whistle|Whistle|Harp|Piano|Violin|Cello|Flute|Guitar|Accordion|Strings?)\b[^:：]{0,32}[:：]\s*(.+)$",
            re.IGNORECASE,
        ),
    ),
]

INSTRUMENT_KEYWORDS = (
    "哨笛",
    "竖琴",
    "豎琴",
    "钢琴",
    "鋼琴",
    "小提琴",
    "大提琴",
    "长笛",
    "長笛",
    "手风琴",
    "吉他",
    "Tin Whistle",
    "Whistle",
    "Harp",
    "Piano",
    "Violin",
    "Cello",
    "Flute",
)

LRC_TS_RE = re.compile(r"^(\[\d{1,3}:\d{2}(?:[.:]\d{1,3})?\])+\s*")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def normalize_text(value: str) -> str:
    norm = unicodedata.normalize("NFKC", value or "").strip().lower()
    norm = re.sub(r"\s+", " ", norm)
    return norm


def extract_version_tag(title: str, explicit_version: str = "") -> str:
    if explicit_version.strip():
        return normalize_text(explicit_version)
    low = normalize_text(title)
    found: list[str] = []
    for kw in VERSION_KEYWORDS:
        if re.search(rf"(?:^|[\s(\[【\-_/]){re.escape(kw)}(?:$|[\s)\]】\-_/])", low):
            found.append(kw)
    return ",".join(sorted(set(found)))


def strip_version_from_title(title: str) -> str:
    norm = normalize_text(title)
    # Strip trailing parenthetical version tags like "(Live)" or "（Instrumental）"
    def _repl(match: re.Match[str]) -> str:
        inner = match.group(1)
        if any(kw in inner for kw in VERSION_KEYWORDS):
            return ""
        return match.group(0)

    cleaned = re.sub(r"\s*[\(\[【]([^)\]】]+)[\)\]】]", _repl, norm)
    return re.sub(r"\s+", " ", cleaned).strip()


def make_work_key(artist: str, title: str) -> str:
    base_title = strip_version_from_title(title)
    base_artist = normalize_text(artist)
    raw = f"{base_artist}::{base_title}"
    return "wk-" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def parse_lrc_credits(lrc_text: str) -> dict[str, Any]:
    """
    Parse LRC sidecar supporting:
    - UTF-8 BOM
    - Standard [mm:ss.xx] lines
    - NCM JSON lines: {"t":0,"c":[{"tx":"作曲 Composer: "},{"tx":"虚构甲"}]}
    NEVER treats credit timestamps as first_vocal_ms and NEVER leaks full lyrics to LLM.
    """
    cleaned = lrc_text.lstrip("\ufeff")
    credits: dict[str, list[str]] = {
        "composer": [],
        "arranger": [],
        "lyricist": [],
        "vocals": [],
        "chorus": [],
        "instruments": [],
        "mixing": [],
    }
    instrument_labels: list[str] = []
    instrumental_declared = False

    for raw_line in cleaned.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        text_line = line
        if line.startswith("{") and line.endswith("}"):
            try:
                obj = json.loads(line)
                if isinstance(obj, dict) and isinstance(obj.get("c"), list):
                    text_line = "".join(str(part.get("tx") or "") for part in obj["c"] if isinstance(part, dict)).strip()
            except json.JSONDecodeError:
                pass
        else:
            text_line = LRC_TS_RE.sub("", line).strip()

        if not text_line:
            continue
        if re.search(r"纯音乐|純音樂|请欣赏|請欣賞", text_line):
            instrumental_declared = True

        matched_credit = False
        for field_key, pat in CREDIT_PATTERNS:
            m = pat.match(text_line)
            if m:
                matched_credit = True
                val = m.group(1).strip()
                if field_key == "instruments":
                    # Preserve both instrument name and performer, e.g., "哨笛: 虚构丙"
                    label_part = text_line.split(":", 1)[0].split("：", 1)[0].strip()
                    entry = f"{label_part}: {val}" if label_part else val
                    if entry not in credits["instruments"]:
                        credits["instruments"].append(entry)
                    for kw in INSTRUMENT_KEYWORDS:
                        if kw.lower() in text_line.lower() and kw not in instrument_labels:
                            instrument_labels.append(kw)
                else:
                    if val and val not in credits[field_key]:
                        credits[field_key].append(val)
                break

        if not matched_credit and ":" in text_line or "：" in text_line:
            for kw in INSTRUMENT_KEYWORDS:
                if kw.lower() in text_line.lower():
                    if text_line not in credits["instruments"]:
                        credits["instruments"].append(text_line)
                    if kw not in instrument_labels:
                        instrument_labels.append(kw)

    has_vocal_or_chorus = bool(credits["vocals"] or credits["chorus"])
    lrc_vocal_conflict = bool(instrumental_declared and has_vocal_or_chorus)

    return {
        "credits": credits,
        "instrumentLabels": instrument_labels,
        "instrumentalDeclared": instrumental_declared,
        "hasVocalOrChorusCredit": has_vocal_or_chorus,
        "lrcVocalConflict": lrc_vocal_conflict,
    }


def probe_audio_metadata(file_path: Path) -> dict[str, Any]:
    """
    Probe full audio metadata via ffprobe + verify actual audio decodability at 48kHz.
    Embedded cover video streams are detected as has_embedded_cover and NEVER counted as audio.
    """
    probe = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_format",
            "-show_streams",
            "-of",
            "json",
            str(file_path),
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    if probe.returncode != 0:
        raise RuntimeError(f"ffprobe_failed: {probe.stderr.strip()[:200]}")

    data = json.loads(probe.stdout or "{}")
    streams = data.get("streams") or []
    fmt = data.get("format") or {}
    audio_streams = [s for s in streams if s.get("codec_type") == "audio"]
    if not audio_streams:
        raise RuntimeError("no_audio_stream")

    has_cover = any(
        s.get("codec_type") == "video"
        and (
            (s.get("disposition") or {}).get("attached_pic") == 1
            or s.get("codec_name") in ("mjpeg", "png", "webp", "bmp")
        )
        for s in streams
    )

    a0 = audio_streams[0]
    raw_tags: dict[str, str] = {}
    for src in (fmt.get("tags") or {}, a0.get("tags") or {}):
        if isinstance(src, dict):
            for k, v in src.items():
                if v is not None and str(v).strip():
                    raw_tags[str(k).lower()] = str(v).strip()

    # Stream-decode to 48kHz stereo s16le in 64KB chunks while draining stderr concurrently
    # in a daemon thread + enforcing an overall deadline to prevent pipe deadlock or hangs.
    import threading
    import time as _time

    proc = subprocess.Popen(
        [
            "ffmpeg",
            "-v",
            "error",
            "-i",
            str(file_path),
            "-map",
            "0:a:0",
            "-ar",
            str(SAMPLE_RATE_48K),
            "-ac",
            "2",
            "-f",
            "s16le",
            "-",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    total_bytes = 0
    stderr_buf = bytearray()
    stderr_cap = 8192
    timed_out = threading.Event()
    assert proc.stdout is not None and proc.stderr is not None

    def _drain_stderr() -> None:
        assert proc.stderr is not None
        try:
            while True:
                chunk = proc.stderr.read(4096)
                if not chunk:
                    break
                if len(stderr_buf) < stderr_cap:
                    stderr_buf.extend(chunk[: stderr_cap - len(stderr_buf)])
        except Exception:
            pass

    def _watchdog() -> None:
        timed_out.set()
        try:
            proc.kill()
        except Exception:
            pass

    err_thread = threading.Thread(target=_drain_stderr, daemon=True)
    timer = threading.Timer(60.0, _watchdog)
    err_thread.start()
    timer.start()
    try:
        while True:
            chunk = proc.stdout.read(65536)
            if not chunk:
                break
            total_bytes += len(chunk)
        rc = proc.wait(timeout=5)
    except Exception:
        try:
            proc.kill()
            proc.wait(timeout=5)
        except Exception:
            pass
        raise
    finally:
        timer.cancel()
        err_thread.join(timeout=2.0)
        try:
            proc.stdout.close()
        except Exception:
            pass
        try:
            proc.stderr.close()
        except Exception:
            pass

    if timed_out.is_set():
        raise RuntimeError(f"decode_timeout: {bytes(stderr_buf).decode('utf-8', errors='ignore')[:200]}")
    if rc != 0 or total_bytes < 4:
        raise RuntimeError(f"decode_failed: {bytes(stderr_buf).decode('utf-8', errors='ignore')[:200]}")

    decoded_samples_48k = total_bytes // 4  # 2 channels * 2 bytes

    # Filename fallback ONLY when title/artist missing from embedded tags
    stem = file_path.stem
    fallback_artist = ""
    fallback_title = stem
    if " - " in stem:
        parts = stem.split(" - ", 1)
        fallback_artist = parts[0].strip()
        fallback_title = parts[1].strip() or stem

    title = raw_tags.get("title") or fallback_title
    artist = raw_tags.get("artist") or fallback_artist or "Unknown Artist"
    album_artist = raw_tags.get("album_artist") or raw_tags.get("albumartist") or ""
    album = raw_tags.get("album") or ""
    disc_text = raw_tags.get("disc") or raw_tags.get("tpos") or raw_tags.get("discsubtitle") or ""
    track_number = raw_tags.get("track") or raw_tags.get("trck") or ""
    composer = raw_tags.get("composer") or ""
    release_date = raw_tags.get("date") or raw_tags.get("year") or ""
    genre = raw_tags.get("genre") or ""
    isrc = raw_tags.get("isrc") or raw_tags.get("tsrc") or ""
    version_tag = extract_version_tag(title)

    # Keep only curated safe tags (never pass arbitrary private comments to LLM)
    curated_tags = {
        k: v
        for k, v in {
            "title": title,
            "artist": artist,
            "albumArtist": album_artist,
            "album": album,
            "disc": disc_text,
            "track": track_number,
            "composer": composer,
            "date": release_date,
            "genre": genre,
            "isrc": isrc,
            "versionTag": version_tag,
        }.items()
        if v
    }

    return {
        "title": title,
        "artist": artist,
        "album_artist": album_artist,
        "album": album,
        "disc_text": disc_text,
        "track_number": track_number,
        "composer": composer,
        "release_date": release_date,
        "genre": genre,
        "isrc": isrc,
        "version_tag": version_tag,
        "codec": str(a0.get("codec_name") or ""),
        "sample_rate": int(a0.get("sample_rate") or SAMPLE_RATE_48K),
        "channels": int(a0.get("channels") or 2),
        "bitrate": int(fmt.get("bit_rate") or a0.get("bit_rate") or 0),
        "has_embedded_cover": 1 if has_cover else 0,
        "duration_samples_48k": decoded_samples_48k,
        "loudness_lufs": -16.0,
        "true_peak_dbtp": -1.5,
        "lra_lu": 5.0,
        "source_tags": curated_tags,
    }


def _upsert_local_facts(
    conn: Any,
    rec_id: str,
    meta: dict[str, Any],
    lrc_info: dict[str, Any] | None,
    file_sha: str,
    lrc_sha: str | None,
    now_iso: str,
) -> None:
    """Persist structured, strictly scoped fact_records for a single recording_version."""
    # Remove only stale local_tags/local_lrc facts for this recording (never touch owner_override or ncm)
    conn.execute(
        "DELETE FROM fact_records WHERE scope_kind = 'recording' AND scope_id = ? AND source IN ('local_tags', 'local_lrc')",
        (rec_id,),
    )

    def _add(field_name: str, value: str, source: str, evidence_ref: str, conflict_note: str = "") -> None:
        if not value.strip():
            return
        fid = "fr-" + hashlib.sha256(f"{rec_id}|{field_name}|{value}|{source}".encode("utf-8")).hexdigest()[:16]
        conn.execute(
            """
            INSERT OR REPLACE INTO fact_records (
                fact_id, scope_kind, scope_id, field_name, value, source,
                observed_at, confidence, review_state, valid_from, valid_to,
                evidence_ref, conflict_note
            ) VALUES (?, 'recording', ?, ?, ?, ?, ?, 1.0, 'approved', '1970-01-01', '2999-12-31', ?, ?)
            """,
            (fid, rec_id, field_name, value.strip(), source, now_iso, evidence_ref, conflict_note),
        )

    if meta.get("composer"):
        _add("composer", meta["composer"], "local_tags", f"file:{file_sha[:12]}")
    if meta.get("album"):
        _add("album", meta["album"], "local_tags", f"file:{file_sha[:12]}")
    if meta.get("disc_text"):
        _add("disc", meta["disc_text"], "local_tags", f"file:{file_sha[:12]}")

    if lrc_info and lrc_sha:
        creds = lrc_info.get("credits") or {}
        for k in ("composer", "arranger", "lyricist", "vocals", "chorus", "mixing"):
            for item in creds.get(k) or []:
                _add(k, item, "local_lrc", f"lrc:{lrc_sha[:12]}")
        for inst in creds.get("instruments") or []:
            _add("instrument_credit", inst, "local_lrc", f"lrc:{lrc_sha[:12]}")
        for lbl in lrc_info.get("instrumentLabels") or []:
            _add("instrument", lbl, "local_lrc", f"lrc:{lrc_sha[:12]}")


@dataclass
class LibraryScanResult:
    scan_run_id: str
    snapshot_id: str | None
    status: str
    root_path: str
    discovered_count: int = 0
    unique_recordings: int = 0
    new_recordings: int = 0
    duplicate_files: int = 0
    moved_files: int = 0
    replaced_files: int = 0
    corrupt_files: int = 0
    conflict_files: int = 0
    skipped_unstable: int = 0
    unchanged_files: int = 0
    error_reason: str | None = None
    details: list[dict[str, Any]] = field(default_factory=list)


def _merge_legacy_same_content_tracks(
    conn: Any,
    rec_id: str,
    file_sha: str,
    now_iso: str,
) -> None:
    """
    Order-independent deterministic migration of all legacy `trk-*` rows sharing `content_hash == file_sha`
    into canonical `rec_id`:
    - Groups all pool_members across (rec_id + all legacy rows) per pool_id before writing:
      * banned: OR (banned always wins)
      * favorite: OR
      * weight: max()
      * is_vocal: OR
      * intro_safe_ms: min() (most conservative)
      * allowed_dayparts: intersection of all non-empty restrictions (never expands permission;
        records 'legacy_merge_daypart_conflict' on recording_versions if disjoint)
      * holiday_tags: sorted union
    - Migrates plan_events and play_history references, then deletes the legacy `trk-*` rows.
    """
    legacy_rows = conn.execute(
        "SELECT id FROM tracks WHERE content_hash = ? AND id != ? ORDER BY id ASC",
        (file_sha, rec_id),
    ).fetchall()
    if not legacy_rows:
        return

    old_ids = [r["id"] for r in legacy_rows]
    all_ids = [rec_id] + old_ids
    q_all = ",".join("?" for _ in all_ids)
    all_pms = [
        dict(r)
        for r in conn.execute(
            f"SELECT * FROM pool_members WHERE track_id IN ({q_all}) ORDER BY pool_id ASC, track_id ASC",
            all_ids,
        ).fetchall()
    ]

    by_pool: dict[str, list[dict[str, Any]]] = {}
    for pm in all_pms:
        by_pool.setdefault(pm["pool_id"], []).append(pm)

    daypart_conflict = False
    for pool_id, group in by_pool.items():
        banned = 1 if any(int(r.get("banned") or 0) for r in group) else 0
        favorite = 1 if any(int(r.get("favorite") or 0) for r in group) else 0
        weight = max(float(r.get("weight") or 1.0) for r in group)
        is_vocal = 1 if any(int(r.get("is_vocal") or 0) for r in group) else 0
        intro_safe_ms = 0 if is_vocal else min(int(r.get("intro_safe_ms") or 0) for r in group)

        non_empty_dp_sets: list[set[str]] = []
        for r in group:
            dps = [str(x) for x in json.loads(r.get("allowed_dayparts_json") or "[]") if str(x).strip()]
            if dps:
                non_empty_dp_sets.append(set(dps))
        if not non_empty_dp_sets:
            merged_dps: list[str] = []
        else:
            inter = set.intersection(*non_empty_dp_sets)
            if inter:
                merged_dps = sorted(inter)
            else:
                daypart_conflict = True
                # Keep the most restrictive (smallest) sorted set rather than expanding to all dayparts
                merged_dps = sorted(min(non_empty_dp_sets, key=lambda s: (len(s), sorted(s))))

        holiday_union: set[str] = set()
        for r in group:
            for h in json.loads(r.get("holiday_tags_json") or "[]"):
                if str(h).strip():
                    holiday_union.add(str(h).strip())

        # Deterministic metadata pick from sorted group
        ref = group[0]
        mood = next((r["mood"] for r in group if r.get("mood") and r["mood"] != "calm"), ref.get("mood") or "calm")
        energy = float(ref.get("energy") if ref.get("energy") is not None else 0.4)
        bpm = next((r["bpm"] for r in group if r.get("bpm") is not None), None)
        source_work = next((r["source_work"] for r in group if r.get("source_work")), "")

        conn.execute(
            """
            INSERT INTO pool_members (
                pool_id, track_id, weight, banned, favorite, allowed_dayparts_json,
                holiday_tags_json, mood, is_vocal, energy, bpm, source_work, intro_safe_ms, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(pool_id, track_id) DO UPDATE SET
                weight=excluded.weight,
                banned=excluded.banned,
                favorite=excluded.favorite,
                allowed_dayparts_json=excluded.allowed_dayparts_json,
                holiday_tags_json=excluded.holiday_tags_json,
                mood=excluded.mood,
                is_vocal=excluded.is_vocal,
                energy=excluded.energy,
                bpm=excluded.bpm,
                source_work=excluded.source_work,
                intro_safe_ms=excluded.intro_safe_ms,
                updated_at=excluded.updated_at
            """,
            (
                pool_id,
                rec_id,
                weight,
                banned,
                favorite,
                json.dumps(merged_dps, ensure_ascii=False),
                json.dumps(sorted(holiday_union), ensure_ascii=False),
                mood,
                is_vocal,
                energy,
                bpm,
                source_work,
                intro_safe_ms,
                now_iso,
            ),
        )

    if daypart_conflict:
        rv = conn.execute("SELECT reason_codes_json FROM recording_versions WHERE id = ?", (rec_id,)).fetchone()
        if rv:
            codes = json.loads(rv["reason_codes_json"] or "[]")
            if "legacy_merge_daypart_conflict" not in codes:
                codes.append("legacy_merge_daypart_conflict")
                conn.execute(
                    "UPDATE recording_versions SET reason_codes_json = ?, updated_at = ? WHERE id = ?",
                    (json.dumps(codes, ensure_ascii=False), now_iso, rec_id),
                )

    for old_id in old_ids:
        conn.execute(
            """
            UPDATE plan_events
            SET track_id = ?, recording_version_id = COALESCE(recording_version_id, ?)
            WHERE track_id = ?
            """,
            (rec_id, rec_id, old_id),
        )
        conn.execute(
            "UPDATE play_history SET track_id = ? WHERE track_id = ?",
            (rec_id, old_id),
        )
        conn.execute("DELETE FROM tracks WHERE id = ?", (old_id,))


def _migrate_legacy_track_row(
    conn: Any,
    rec_id: str,
    file_sha: str,
    work_key: str,
    rel_path: str,
    size_bytes: int,
    mtime_ns: int,
    meta: dict[str, Any],
    playable: int,
    disabled_reason: str | None,
    now_iso: str,
) -> None:
    """
    Safely upsert `tracks` for `rec_id` WITHOUT triggering `INSERT OR REPLACE` cascade deletes
    on `pool_members`, and deterministically merge all legacy same-content `trk-*` rows.
    """
    # 1. Retire any DIFFERENT-content track currently occupying `rel_path`
    occupant = conn.execute(
        "SELECT id, content_hash FROM tracks WHERE rel_path = ? AND id != ?",
        (rel_path, rec_id),
    ).fetchone()
    if occupant and occupant["content_hash"] != file_sha:
        conn.execute(
            """
            UPDATE tracks
            SET rel_path = ?, playable = 0, disabled_reason = 'replaced_at_path', updated_at = ?
            WHERE id = ?
            """,
            (f"{rel_path}#superseded-{occupant['id'][-8:]}", now_iso, occupant["id"]),
        )

    # 2. Release `rel_path` from any legacy same-content track before upserting `rec_id`
    legacy_rows = conn.execute(
        "SELECT id, rel_path FROM tracks WHERE content_hash = ? AND id != ?",
        (file_sha, rec_id),
    ).fetchall()
    for leg in legacy_rows:
        if leg["rel_path"] == rel_path:
            conn.execute(
                "UPDATE tracks SET rel_path = ?, updated_at = ? WHERE id = ?",
                (f"{rel_path}#migrating-{leg['id'][-8:]}", now_iso, leg["id"]),
            )

    # 3. Upsert canonical `rec_id` row in `tracks` (NEVER `INSERT OR REPLACE`)
    existing_rec_track = conn.execute("SELECT id FROM tracks WHERE id = ?", (rec_id,)).fetchone()
    if existing_rec_track:
        conn.execute(
            """
            UPDATE tracks
            SET recording_key = ?, work_key = ?, rel_path = ?, content_hash = ?, bytes = ?,
                mtime_ns = ?, duration_samples_48k = ?, title = ?, artist = ?, tags_json = ?,
                loudness_lufs = ?, true_peak_dbtp = ?, playable = ?, disabled_reason = ?, updated_at = ?
            WHERE id = ?
            """,
            (
                f"rec-{file_sha[:16]}",
                work_key,
                rel_path,
                file_sha,
                size_bytes,
                mtime_ns,
                meta["duration_samples_48k"],
                meta["title"],
                meta["artist"],
                json.dumps(meta["source_tags"], ensure_ascii=False),
                meta["loudness_lufs"],
                meta["true_peak_dbtp"],
                playable,
                disabled_reason,
                now_iso,
                rec_id,
            ),
        )
    else:
        conn.execute(
            """
            INSERT INTO tracks (
                id, recording_key, work_key, rel_path, content_hash, bytes, mtime_ns,
                duration_samples_48k, title, artist, tags_json, loudness_lufs, true_peak_dbtp,
                intro_safe_ms, first_vocal_ms, playable, disabled_reason, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, NULL, ?, ?, ?)
            """,
            (
                rec_id,
                f"rec-{file_sha[:16]}",
                work_key,
                rel_path,
                file_sha,
                size_bytes,
                mtime_ns,
                meta["duration_samples_48k"],
                meta["title"],
                meta["artist"],
                json.dumps(meta["source_tags"], ensure_ascii=False),
                meta["loudness_lufs"],
                meta["true_peak_dbtp"],
                playable,
                disabled_reason,
                now_iso,
            ),
        )

    # 4. Order-independent merge of all legacy same-content `trk-*` pool_members & history
    _merge_legacy_same_content_tracks(conn, rec_id, file_sha, now_iso)


def _reconcile_recording_availability(conn: Any, now_iso: str) -> None:
    """
    Aggregate source_files per recording_version so summary, capacity, scheduler, and preflight
    always agree on the exact playable set:
    - >=1 available source_file: local_availability='available', switch tracks.rel_path to an
      available copy if needed, preserve existing owner_approval (eligible iff approved).
    - 0 available source_files: mark recording missing/corrupt (unless already replaced),
      playout_eligibility='blocked', and tracks.playable=0.
    """
    recs = conn.execute("SELECT * FROM recording_versions").fetchall()
    for rec in recs:
        rec_id = rec["id"]
        sfs = conn.execute(
            """
            SELECT rel_path, availability FROM source_files
            WHERE recording_version_id = ?
            ORDER BY CASE availability WHEN 'available' THEN 0 WHEN 'missing' THEN 1 ELSE 2 END, rel_path ASC
            """,
            (rec_id,),
        ).fetchall()
        avail_sfs = [s for s in sfs if s["availability"] == "available"]
        reasons = [
            c
            for c in json.loads(rec["reason_codes_json"] or "[]")
            if c not in ("missing_all_sources", "corrupt_all_sources")
        ]

        if avail_sfs:
            primary_rel = avail_sfs[0]["rel_path"]
            is_approved = rec["owner_approval"] == "approved"
            new_elig = "eligible" if is_approved else "blocked"
            conn.execute(
                """
                UPDATE recording_versions
                SET local_availability = 'available', playout_eligibility = ?,
                    reason_codes_json = ?, updated_at = ?
                WHERE id = ?
                """,
                (new_elig, json.dumps(reasons, ensure_ascii=False), now_iso, rec_id),
            )
            tr = conn.execute("SELECT id, rel_path FROM tracks WHERE id = ?", (rec_id,)).fetchone()
            if tr:
                if tr["rel_path"] != primary_rel:
                    conflict = conn.execute(
                        "SELECT id FROM tracks WHERE rel_path = ? AND id != ?",
                        (primary_rel, rec_id),
                    ).fetchone()
                    if conflict:
                        conn.execute(
                            "UPDATE tracks SET rel_path = ?, playable = 0, updated_at = ? WHERE id = ?",
                            (f"{primary_rel}#superseded-{conflict['id'][-8:]}", now_iso, conflict["id"]),
                        )
                conn.execute(
                    """
                    UPDATE tracks
                    SET rel_path = ?, playable = ?, disabled_reason = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        primary_rel,
                        1 if new_elig == "eligible" else 0,
                        None if new_elig == "eligible" else ",".join(reasons) or "blocked",
                        now_iso,
                        rec_id,
                    ),
                )
        else:
            if rec["local_availability"] == "replaced":
                conn.execute(
                    "UPDATE tracks SET playable = 0, disabled_reason = 'replaced_at_path', updated_at = ? WHERE id = ?",
                    (now_iso, rec_id),
                )
                continue
            has_corrupt = any(s["availability"] == "corrupt" for s in sfs)
            new_avail = "corrupt" if (has_corrupt and not any(s["availability"] == "missing" for s in sfs)) else "missing"
            reason_code = "corrupt_all_sources" if new_avail == "corrupt" else "missing_all_sources"
            if reason_code not in reasons:
                reasons.append(reason_code)
            conn.execute(
                """
                UPDATE recording_versions
                SET local_availability = ?, playout_eligibility = 'blocked',
                    reason_codes_json = ?, updated_at = ?
                WHERE id = ?
                """,
                (new_avail, json.dumps(reasons, ensure_ascii=False), now_iso, rec_id),
            )
            conn.execute(
                "UPDATE tracks SET playable = 0, disabled_reason = ?, updated_at = ? WHERE id = ?",
                (reason_code, now_iso, rec_id),
            )

    # Isolate any unmigrated legacy `trk-*` tracks not backed by a recording_version (missing/corrupt before migration)
    conn.execute(
        """
        UPDATE tracks
        SET playable = 0, disabled_reason = 'unmigrated_legacy_missing', updated_at = ?
        WHERE id NOT IN (SELECT id FROM recording_versions)
          AND playable != 0
        """,
        (now_iso,),
    )


def scan_library_snapshot(
    music_dir: Path,
    db_path: Path,
    root_id: str = "default",
    auto_approve_pool: str | None = None,
    max_drop_ratio: float = 0.5,
    min_drop_count: int = 10,
    allow_large_drop: bool = False,
) -> LibraryScanResult:
    """
    Read-only snapshot-protected library scan.
    - Stages into scan_runs first; commits library_snapshots ONLY on clean completion.
    - Unmounted or unexpectedly empty root aborts without wiping previous active snapshot.
    - Performs file hashing, LRC parsing, and FFmpeg/ffprobe analysis OUTSIDE SQLite write transactions.
    - Explicitly migrates legacy `trk-*` rows into `rv-*` without losing `pool_members` attributes.
    - Reconciles per-recording availability across all source_files (partial missing, copies, recovery).
    """
    init_db(db_path)
    now_iso = _now_iso()
    scan_run_id = f"scan-{uuid.uuid4().hex[:12]}"

    with db_session(db_path) as conn:
        conn.execute(
            """
            INSERT INTO scan_runs (scan_run_id, root_id, root_path, status, started_at)
            VALUES (?, ?, ?, 'running', ?)
            """,
            (scan_run_id, root_id, str(music_dir), now_iso),
        )
        prev_snap = conn.execute(
            "SELECT * FROM library_snapshots WHERE root_id = ? AND is_active = 1 ORDER BY created_at DESC LIMIT 1",
            (root_id,),
        ).fetchone()
        prev_count = int(prev_snap["track_count"]) if prev_snap else 0

    if not music_dir.exists() or not music_dir.is_dir():
        reason = f"root_unmounted_or_missing: {music_dir}"
        with db_session(db_path) as conn:
            conn.execute(
                "UPDATE scan_runs SET status = 'aborted_unmounted', finished_at = ?, error_reason = ? WHERE scan_run_id = ?",
                (_now_iso(), reason, scan_run_id),
            )
        return LibraryScanResult(
            scan_run_id=scan_run_id,
            snapshot_id=prev_snap["snapshot_id"] if prev_snap else None,
            status="aborted_unmounted",
            root_path=str(music_dir),
            error_reason=reason,
        )

    all_entries = sorted(p for p in music_dir.rglob("*") if p.is_file())
    skipped_unstable = 0
    audio_candidates: list[Path] = []
    for p in all_entries:
        low_name = p.name.lower()
        if any(low_name.endswith(sfx) for sfx in TEMP_SUFFIXES):
            skipped_unstable += 1
            continue
        if p.suffix.lower() in SUPPORTED_EXTS:
            audio_candidates.append(p)

    # Guard against empty mount wiping an existing populated library
    if len(audio_candidates) == 0 and prev_count > 0:
        reason = f"empty_root_guard: previous snapshot had {prev_count} files, refusing to wipe active snapshot"
        with db_session(db_path) as conn:
            conn.execute(
                "UPDATE scan_runs SET status = 'aborted_empty_guard', finished_at = ?, error_reason = ? WHERE scan_run_id = ?",
                (_now_iso(), reason, scan_run_id),
            )
        return LibraryScanResult(
            scan_run_id=scan_run_id,
            snapshot_id=prev_snap["snapshot_id"] if prev_snap else None,
            status="aborted_empty_guard",
            root_path=str(music_dir),
            error_reason=reason,
        )

    # Guard against sudden non-empty mass drop (e.g. disconnected subdirectory / partial mount)
    if prev_count > 0 and not allow_large_drop:
        dropped = prev_count - len(audio_candidates)
        drop_ratio = dropped / prev_count
        if dropped >= min_drop_count and drop_ratio >= max_drop_ratio:
            reason = (
                f"drop_guard: discovered {len(audio_candidates)} vs previous {prev_count} "
                f"(dropped {dropped}, {drop_ratio:.0%}); refusing to wipe active snapshot without allow_large_drop=True"
            )
            with db_session(db_path) as conn:
                conn.execute(
                    "UPDATE scan_runs SET status = 'aborted_drop_guard', finished_at = ?, error_reason = ? WHERE scan_run_id = ?",
                    (_now_iso(), reason, scan_run_id),
                )
            return LibraryScanResult(
                scan_run_id=scan_run_id,
                snapshot_id=prev_snap["snapshot_id"] if prev_snap else None,
                status="aborted_drop_guard",
                root_path=str(music_dir),
                discovered_count=len(audio_candidates),
                error_reason=reason,
            )

    # Phase 1: Short read-only DB snapshot of current state
    with db_session(db_path) as conn:
        existing_sf_by_rel = {
            r["rel_path"]: dict(r)
            for r in conn.execute("SELECT * FROM source_files WHERE root_id = ?", (root_id,)).fetchall()
        }
        existing_rv_by_sha = {
            r["content_sha"]: dict(r)
            for r in conn.execute("SELECT * FROM recording_versions").fetchall()
        }

    # Phase 2: Perform ALL file I/O, hashing, LRC parsing, and FFmpeg probing OUTSIDE any DB transaction
    staged: list[dict[str, Any]] = []
    present_rels: set[str] = set()
    for audio_path in audio_candidates:
        rel_path = audio_path.relative_to(music_dir).as_posix()
        present_rels.add(rel_path)
        st = audio_path.stat()
        prev_sf = existing_sf_by_rel.get(rel_path)

        lrc_path = audio_path.with_suffix(".lrc")
        lrc_rel = lrc_path.relative_to(music_dir).as_posix() if lrc_path.is_file() else None
        lrc_sha = _sha256_file(lrc_path) if lrc_path.is_file() else None

        if (
            prev_sf
            and prev_sf["availability"] == "available"
            and prev_sf["size_bytes"] == st.st_size
            and prev_sf["mtime_ns"] == st.st_mtime_ns
            and prev_sf.get("lrc_sha") == lrc_sha
            and prev_sf.get("recording_version_id")
        ):
            staged.append({"kind": "unchanged", "rel_path": rel_path, "prev_sf": prev_sf})
            continue

        if (
            prev_sf
            and prev_sf["availability"] == "available"
            and prev_sf["size_bytes"] == st.st_size
            and prev_sf["mtime_ns"] == st.st_mtime_ns
            and prev_sf.get("recording_version_id")
            and prev_sf.get("lrc_sha") != lrc_sha
        ):
            lrc_info = (
                parse_lrc_credits(lrc_path.read_text(encoding="utf-8", errors="replace"))
                if lrc_path.is_file()
                else None
            )
            staged.append(
                {
                    "kind": "lrc_only",
                    "rel_path": rel_path,
                    "prev_sf": prev_sf,
                    "lrc_rel": lrc_rel,
                    "lrc_sha": lrc_sha,
                    "lrc_info": lrc_info,
                }
            )
            continue

        file_sha = _sha256_file(audio_path)
        try:
            meta = probe_audio_metadata(audio_path)
        except Exception as exc:
            staged.append(
                {
                    "kind": "corrupt",
                    "rel_path": rel_path,
                    "st": st,
                    "prev_sf": prev_sf,
                    "file_sha": file_sha,
                    "lrc_rel": lrc_rel,
                    "lrc_sha": lrc_sha,
                    "error": str(exc),
                }
            )
            continue

        lrc_info = (
            parse_lrc_credits(lrc_path.read_text(encoding="utf-8", errors="replace"))
            if lrc_path.is_file()
            else None
        )
        staged.append(
            {
                "kind": "probed",
                "rel_path": rel_path,
                "st": st,
                "prev_sf": prev_sf,
                "file_sha": file_sha,
                "meta": meta,
                "lrc_rel": lrc_rel,
                "lrc_sha": lrc_sha,
                "lrc_info": lrc_info,
            }
        )

    res = LibraryScanResult(
        scan_run_id=scan_run_id,
        snapshot_id=None,
        status="completed",
        root_path=str(music_dir),
        discovered_count=len(audio_candidates),
        skipped_unstable=skipped_unstable,
    )

    # Phase 3: Short write transaction to commit snapshot, migrations, and availability reconciliation
    with db_session(db_path) as conn:
        existing_sf_by_rel = {
            r["rel_path"]: dict(r)
            for r in conn.execute("SELECT * FROM source_files WHERE root_id = ?", (root_id,)).fetchall()
        }
        existing_rv_by_sha = {
            r["content_sha"]: dict(r)
            for r in conn.execute("SELECT * FROM recording_versions").fetchall()
        }
        existing_work_keys: dict[str, list[str]] = {}
        for r in existing_rv_by_sha.values():
            existing_work_keys.setdefault(r["work_key"], []).append(r["id"])

        seen_rels: set[str] = set()
        seen_shas_this_run: dict[str, str] = {}
        disappeared_by_sha: dict[str, str] = {}
        for rel, sf in existing_sf_by_rel.items():
            if rel not in present_rels and sf.get("file_sha") and sf.get("availability") == "available":
                disappeared_by_sha[sf["file_sha"]] = rel

        for item in staged:
            rel_path = item["rel_path"]
            seen_rels.add(rel_path)
            kind = item["kind"]
            prev_sf = existing_sf_by_rel.get(rel_path)

            if kind == "unchanged":
                res.unchanged_files += 1
                if prev_sf:
                    seen_shas_this_run.setdefault(prev_sf["file_sha"], rel_path)
                continue

            if kind == "lrc_only":
                assert prev_sf is not None
                rec_id = prev_sf["recording_version_id"]
                lrc_info = item["lrc_info"]
                lrc_rel = item["lrc_rel"]
                lrc_sha = item["lrc_sha"]
                rec_row = conn.execute("SELECT * FROM recording_versions WHERE id = ?", (rec_id,)).fetchone()
                meta_stub = json.loads(rec_row["source_tags_json"] or "{}") if rec_row else {}
                _upsert_local_facts(conn, rec_id, meta_stub, lrc_info, prev_sf["file_sha"], lrc_sha, now_iso)
                lrc_conflict = 1 if (lrc_info and lrc_info["lrcVocalConflict"]) else 0
                conn.execute(
                    """
                    UPDATE recording_versions
                    SET lrc_credits_json = ?, lrc_vocal_conflict = ?,
                        intro_safe_ms = CASE WHEN ? = 1 THEN 0 ELSE intro_safe_ms END,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (json.dumps(lrc_info or {}, ensure_ascii=False), lrc_conflict, lrc_conflict, now_iso, rec_id),
                )
                conn.execute(
                    "UPDATE source_files SET lrc_rel_path = ?, lrc_sha = ?, updated_at = ? WHERE id = ?",
                    (lrc_rel, lrc_sha, now_iso, prev_sf["id"]),
                )
                res.unchanged_files += 1
                seen_shas_this_run.setdefault(prev_sf["file_sha"], rel_path)
                continue

            if kind == "corrupt":
                st = item["st"]
                file_sha = item["file_sha"]
                lrc_rel = item["lrc_rel"]
                lrc_sha = item["lrc_sha"]
                sf_id = prev_sf["id"] if prev_sf else f"sf-{hashlib.sha256(f'{root_id}|{rel_path}'.encode()).hexdigest()[:16]}"
                prev_rec_id = prev_sf.get("recording_version_id") if prev_sf else None
                conn.execute(
                    """
                    INSERT OR REPLACE INTO source_files (
                        id, root_id, rel_path, size_bytes, mtime_ns, file_sha,
                        availability, recording_version_id, lrc_rel_path, lrc_sha, reason, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, 'corrupt', ?, ?, ?, ?, ?)
                    """,
                    (sf_id, root_id, rel_path, st.st_size, st.st_mtime_ns, file_sha, prev_rec_id, lrc_rel, lrc_sha, item["error"], now_iso),
                )
                res.corrupt_files += 1
                res.details.append({"relPath": rel_path, "category": "corrupt", "reason": item["error"]})
                continue

            # kind == "probed"
            st = item["st"]
            file_sha = item["file_sha"]
            meta = item["meta"]
            lrc_rel = item["lrc_rel"]
            lrc_sha = item["lrc_sha"]
            lrc_info = item["lrc_info"]

            # Case A: Same rel_path replaced with DIFFERENT content_sha -> retire old A, create brand new unapproved B
            is_replaced = bool(prev_sf and prev_sf.get("file_sha") and prev_sf["file_sha"] != file_sha)
            if is_replaced and prev_sf.get("recording_version_id"):
                old_rec_id = prev_sf["recording_version_id"]
                conn.execute(
                    """
                    UPDATE recording_versions
                    SET local_availability = 'replaced', playout_eligibility = 'blocked',
                        reason_codes_json = '["replaced_at_path"]', updated_at = ?
                    WHERE id = ?
                    """,
                    (now_iso, old_rec_id),
                )
                old_track = conn.execute("SELECT id FROM tracks WHERE rel_path = ?", (rel_path,)).fetchone()
                if old_track:
                    conn.execute(
                        """
                        UPDATE tracks
                        SET rel_path = ?, playable = 0, disabled_reason = 'replaced_at_path', updated_at = ?
                        WHERE id = ?
                        """,
                        (f"{rel_path}#superseded-{old_track['id'][-8:]}", now_iso, old_track["id"]),
                    )

            # Case B: Exact content_sha already exists in recording_versions
            if file_sha in existing_rv_by_sha:
                existing_rv = existing_rv_by_sha[file_sha]
                rec_id = existing_rv["id"]
                sf_id = prev_sf["id"] if prev_sf else f"sf-{hashlib.sha256(f'{root_id}|{rel_path}'.encode()).hexdigest()[:16]}"

                if file_sha in disappeared_by_sha:
                    old_rel = disappeared_by_sha.pop(file_sha)
                    conn.execute(
                        "DELETE FROM source_files WHERE root_id = ? AND rel_path = ?",
                        (root_id, old_rel),
                    )
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO source_files (
                            id, root_id, rel_path, size_bytes, mtime_ns, file_sha,
                            availability, recording_version_id, lrc_rel_path, lrc_sha, reason, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, 'available', ?, ?, ?, 'moved_from:' || ?, ?)
                        """,
                        (sf_id, root_id, rel_path, st.st_size, st.st_mtime_ns, file_sha, rec_id, lrc_rel, lrc_sha, old_rel, now_iso),
                    )
                    res.moved_files += 1
                    res.details.append({"relPath": rel_path, "category": "moved", "recordingId": rec_id, "from": old_rel})
                elif prev_sf and prev_sf.get("availability") != "available":
                    # Restored file at same path after missing/corrupt! Preserve existing approval.
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO source_files (
                            id, root_id, rel_path, size_bytes, mtime_ns, file_sha,
                            availability, recording_version_id, lrc_rel_path, lrc_sha, reason, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, 'available', ?, ?, ?, 'restored', ?)
                        """,
                        (sf_id, root_id, rel_path, st.st_size, st.st_mtime_ns, file_sha, rec_id, lrc_rel, lrc_sha, now_iso),
                    )
                    res.unchanged_files += 1
                    res.details.append({"relPath": rel_path, "category": "restored", "recordingId": rec_id})
                else:
                    # Exact duplicate file at a second path! Link source_file without inflating pool weight
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO source_files (
                            id, root_id, rel_path, size_bytes, mtime_ns, file_sha,
                            availability, recording_version_id, lrc_rel_path, lrc_sha, reason, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, 'available', ?, ?, ?, 'exact_duplicate', ?)
                        """,
                        (sf_id, root_id, rel_path, st.st_size, st.st_mtime_ns, file_sha, rec_id, lrc_rel, lrc_sha, now_iso),
                    )
                    res.duplicate_files += 1
                    res.details.append({"relPath": rel_path, "category": "duplicate", "recordingId": rec_id})
                # Also deterministically merge any legacy `trk-*` rows sharing this content_sha
                _merge_legacy_same_content_tracks(conn, rec_id, file_sha, now_iso)
                seen_shas_this_run.setdefault(file_sha, rel_path)
                continue

            # Case C: Brand-new recording_version
            rec_id = f"rv-{file_sha[:16]}"
            work_key = make_work_key(meta["artist"], meta["title"])
            lrc_conflict = 1 if (lrc_info and lrc_info["lrcVocalConflict"]) else 0

            has_version_conflict = False
            reason_codes: list[str] = []
            if work_key in existing_work_keys:
                has_version_conflict = True
                reason_codes.append("version_conflict_needs_review")
            if lrc_conflict:
                reason_codes.append("lrc_vocal_conflict")
            if is_replaced:
                reason_codes.append("replaced_needs_reapproval")

            if auto_approve_pool and not has_version_conflict and not is_replaced:
                owner_approval = "approved"
                playout_eligibility = "eligible"
            else:
                owner_approval = "pending"
                playout_eligibility = "blocked"
                if "pending_owner_approval" not in reason_codes:
                    reason_codes.append("pending_owner_approval")

            match_state = "needs_review" if has_version_conflict else "unmatched"

            conn.execute(
                """
                INSERT INTO recording_versions (
                    id, content_sha, work_key, title, artist, album_artist, album,
                    disc_text, track_number, composer, release_date, genre, isrc,
                    version_tag, codec, sample_rate, channels, bitrate, has_embedded_cover,
                    duration_samples_48k, loudness_lufs, true_peak_dbtp, lra_lu,
                    source_tags_json, lrc_credits_json, lrc_vocal_conflict, analysis_version,
                    local_availability, match_state, owner_approval, analysis_state,
                    playout_eligibility, intro_safe_ms, first_vocal_ms, first_vocal_confirmed,
                    reason_codes_json, updated_at
                ) VALUES (
                    ?, ?, ?, ?, ?, ?, ?,
                    ?, ?, ?, ?, ?, ?,
                    ?, ?, ?, ?, ?, ?,
                    ?, ?, ?, ?,
                    ?, ?, ?, 'v1',
                    'available', ?, ?, 'ready',
                    ?, 0, NULL, 0,
                    ?, ?
                )
                """,
                (
                    rec_id,
                    file_sha,
                    work_key,
                    meta["title"],
                    meta["artist"],
                    meta["album_artist"],
                    meta["album"],
                    meta["disc_text"],
                    meta["track_number"],
                    meta["composer"],
                    meta["release_date"],
                    meta["genre"],
                    meta["isrc"],
                    meta["version_tag"],
                    meta["codec"],
                    meta["sample_rate"],
                    meta["channels"],
                    meta["bitrate"],
                    meta["has_embedded_cover"],
                    meta["duration_samples_48k"],
                    meta["loudness_lufs"],
                    meta["true_peak_dbtp"],
                    meta["lra_lu"],
                    json.dumps(meta["source_tags"], ensure_ascii=False),
                    json.dumps(lrc_info or {}, ensure_ascii=False),
                    lrc_conflict,
                    match_state,
                    owner_approval,
                    playout_eligibility,
                    json.dumps(reason_codes, ensure_ascii=False),
                    now_iso,
                ),
            )
            existing_rv_by_sha[file_sha] = {"id": rec_id, "work_key": work_key, "content_sha": file_sha}
            existing_work_keys.setdefault(work_key, []).append(rec_id)

            sf_id = prev_sf["id"] if prev_sf else f"sf-{hashlib.sha256(f'{root_id}|{rel_path}'.encode()).hexdigest()[:16]}"
            conn.execute(
                """
                INSERT OR REPLACE INTO source_files (
                    id, root_id, rel_path, size_bytes, mtime_ns, file_sha,
                    availability, recording_version_id, lrc_rel_path, lrc_sha, reason, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'available', ?, ?, ?, NULL, ?)
                """,
                (sf_id, root_id, rel_path, st.st_size, st.st_mtime_ns, file_sha, rec_id, lrc_rel, lrc_sha, now_iso),
            )

            # Sync into legacy tracks table & explicitly migrate any legacy same-content `trk-*` rows
            _migrate_legacy_track_row(
                conn=conn,
                rec_id=rec_id,
                file_sha=file_sha,
                work_key=work_key,
                rel_path=rel_path,
                size_bytes=st.st_size,
                mtime_ns=st.st_mtime_ns,
                meta=meta,
                playable=1 if playout_eligibility == "eligible" else 0,
                disabled_reason=None if playout_eligibility == "eligible" else ",".join(reason_codes),
                now_iso=now_iso,
            )

            _upsert_local_facts(conn, rec_id, meta, lrc_info, file_sha, lrc_sha, now_iso)

            if auto_approve_pool and owner_approval == "approved":
                conn.execute(
                    "INSERT OR IGNORE INTO pools (id, name, description, is_active, is_emergency, created_at) VALUES (?, ?, '', 1, 0, ?)",
                    (auto_approve_pool, auto_approve_pool, now_iso),
                )
                conn.execute(
                    """
                    INSERT OR IGNORE INTO pool_members (
                        pool_id, track_id, weight, banned, favorite, allowed_dayparts_json,
                        holiday_tags_json, mood, is_vocal, energy, source_work, intro_safe_ms, updated_at
                    ) VALUES (?, ?, 1.0, 0, 0, '[]', '[]', 'calm', 0, 0.4, '', 0, ?)
                    """,
                    (auto_approve_pool, rec_id, now_iso),
                )

            if is_replaced:
                res.replaced_files += 1
                res.details.append({"relPath": rel_path, "category": "replaced", "recordingId": rec_id})
            elif has_version_conflict:
                res.conflict_files += 1
                res.details.append({"relPath": rel_path, "category": "conflict", "recordingId": rec_id, "reasons": reason_codes})
            else:
                res.new_recordings += 1
                res.details.append({"relPath": rel_path, "category": "new", "recordingId": rec_id})
            seen_shas_this_run.setdefault(file_sha, rel_path)

        # Mark remaining disappeared source_files as missing (NOT those that moved!)
        for rel, sf in existing_sf_by_rel.items():
            if rel not in seen_rels and sf.get("availability") == "available":
                still_exists = conn.execute("SELECT 1 FROM source_files WHERE id = ?", (sf["id"],)).fetchone()
                if still_exists:
                    conn.execute(
                        "UPDATE source_files SET availability = 'missing', reason = 'missing_file', updated_at = ? WHERE id = ?",
                        (now_iso, sf["id"]),
                    )

        # Reconcile per-recording availability across all source_files (handles partial missing, copies, and recovery)
        _reconcile_recording_availability(conn, now_iso)

        unique_rec_count = conn.execute(
            "SELECT COUNT(*) AS c FROM recording_versions WHERE local_availability = 'available'"
        ).fetchone()["c"]
        res.unique_recordings = int(unique_rec_count)

        snapshot_id = f"snap-{uuid.uuid4().hex[:12]}"
        conn.execute("UPDATE library_snapshots SET is_active = 0 WHERE root_id = ?", (root_id,))
        conn.execute(
            """
            INSERT INTO library_snapshots (snapshot_id, scan_run_id, root_id, is_active, track_count, unique_recordings, created_at)
            VALUES (?, ?, ?, 1, ?, ?, ?)
            """,
            (snapshot_id, scan_run_id, root_id, res.discovered_count, res.unique_recordings, now_iso),
        )
        conn.execute(
            """
            UPDATE scan_runs
            SET status = 'completed', finished_at = ?, discovered_count = ?, unique_recordings = ?,
                new_recordings = ?, duplicate_files = ?, moved_files = ?, replaced_files = ?,
                corrupt_files = ?, conflict_files = ?, skipped_unstable = ?, summary_json = ?
            WHERE scan_run_id = ?
            """,
            (
                _now_iso(),
                res.discovered_count,
                res.unique_recordings,
                res.new_recordings,
                res.duplicate_files,
                res.moved_files,
                res.replaced_files,
                res.corrupt_files,
                res.conflict_files,
                res.skipped_unstable,
                json.dumps(res.details, ensure_ascii=False),
                scan_run_id,
            ),
        )
        res.snapshot_id = snapshot_id

    return res


def _score_ncm_candidate(rec: dict[str, Any], song: dict[str, Any]) -> tuple[float, list[str], bool]:
    """
    Score a local recording_version against an NCM song candidate.
    Returns (confidence, reasons, hard_conflict).
    """
    reasons: list[str] = []
    hard_conflict = False
    score = 0.0

    rec_title_full = normalize_text(rec["title"])
    rec_title_base = strip_version_from_title(rec["title"])
    rec_artist = normalize_text(rec["artist"])
    rec_ver = rec.get("version_tag") or extract_version_tag(rec["title"])
    rec_dur_ms = int(round(int(rec["duration_samples_48k"]) / SAMPLE_RATE_48K * 1000))

    cand_title = str(song.get("name") or song.get("title") or "")
    cand_title_full = normalize_text(cand_title)
    cand_title_base = strip_version_from_title(cand_title)
    cand_artists = [
        normalize_text(a["name"] if isinstance(a, dict) else str(a))
        for a in (song.get("artists") or [])
    ]
    cand_ver = extract_version_tag(cand_title)
    cand_dur_ms = int(song.get("duration") or song.get("durationMs") or 0)

    # Version token conflict check (never auto-merge Live vs Studio or Remix vs Original)
    if rec_ver != cand_ver:
        hard_conflict = True
        reasons.append(f"version_mismatch: local='{rec_ver or 'original'}' vs candidate='{cand_ver or 'original'}'")

    if rec_title_full == cand_title_full:
        score += 0.45
        reasons.append("exact_title_match")
    elif rec_title_base and rec_title_base == cand_title_base:
        score += 0.35
        reasons.append("base_title_match")
    else:
        return 0.0, ["title_mismatch"], True

    if rec_artist and any(rec_artist == a or rec_artist in a or a in rec_artist for a in cand_artists):
        score += 0.30
        reasons.append("artist_match")
    else:
        hard_conflict = True
        reasons.append("artist_missing_or_mismatch")

    rec_album = normalize_text(rec.get("album") or "")
    cand_album = normalize_text(
        (song.get("album") or {}).get("name", "") if isinstance(song.get("album"), dict) else str(song.get("album") or "")
    )
    if rec_album and cand_album and (rec_album == cand_album or rec_album in cand_album or cand_album in rec_album):
        score += 0.10
        reasons.append("album_match")

    dur_diff = abs(rec_dur_ms - cand_dur_ms) if cand_dur_ms > 0 else 999999
    if dur_diff <= 2000:
        score += 0.15
        reasons.append(f"duration_within_2s({dur_diff}ms)")
    else:
        hard_conflict = True
        reasons.append(f"duration_diff_exceeds_2s({dur_diff}ms)")

    return round(min(1.0, score), 3), reasons, hard_conflict


def _extract_ncm_facts(
    conn: Any,
    rec_id: str,
    song: dict[str, Any],
    lyric_text: str | None,
    album_obj: dict[str, Any] | None,
    now_iso: str,
) -> None:
    """Persist NCM-enriched facts with explicit scope_kind (recording vs album)."""
    song_id = str(song.get("id") or "")
    conn.execute(
        "DELETE FROM fact_records WHERE scope_id = ? AND source LIKE 'ncm_%'",
        (rec_id,),
    )

    if lyric_text:
        parsed = parse_lrc_credits(lyric_text)
        creds = parsed["credits"]
        for k in ("composer", "arranger", "lyricist", "vocals", "chorus", "mixing"):
            for item in creds.get(k) or []:
                fid = "fr-" + hashlib.sha256(f"{rec_id}|ncm|{k}|{item}".encode()).hexdigest()[:16]
                conn.execute(
                    """
                    INSERT OR REPLACE INTO fact_records (
                        fact_id, scope_kind, scope_id, field_name, value, source,
                        observed_at, confidence, review_state, valid_from, valid_to, evidence_ref
                    ) VALUES (?, 'recording', ?, ?, ?, 'ncm_lyric', ?, 0.9, 'approved', '1970-01-01', '2999-12-31', ?)
                    """,
                    (fid, rec_id, k, item, now_iso, f"ncm:song:{song_id}"),
                )
        for inst in creds.get("instruments") or []:
            fid = "fr-" + hashlib.sha256(f"{rec_id}|ncm|inst|{inst}".encode()).hexdigest()[:16]
            conn.execute(
                """
                INSERT OR REPLACE INTO fact_records (
                    fact_id, scope_kind, scope_id, field_name, value, source,
                    observed_at, confidence, review_state, valid_from, valid_to, evidence_ref
                ) VALUES (?, 'recording', ?, 'instrument_credit', ?, 'ncm_lyric', ?, 0.9, 'approved', '1970-01-01', '2999-12-31', ?)
                """,
                (fid, rec_id, inst, now_iso, f"ncm:song:{song_id}"),
            )
        for lbl in parsed.get("instrumentLabels") or []:
            fid = "fr-" + hashlib.sha256(f"{rec_id}|ncm|lbl|{lbl}".encode()).hexdigest()[:16]
            conn.execute(
                """
                INSERT OR REPLACE INTO fact_records (
                    fact_id, scope_kind, scope_id, field_name, value, source,
                    observed_at, confidence, review_state, valid_from, valid_to, evidence_ref
                ) VALUES (?, 'recording', ?, 'instrument', ?, 'ncm_lyric', ?, 0.9, 'approved', '1970-01-01', '2999-12-31', ?)
                """,
                (fid, rec_id, lbl, now_iso, f"ncm:song:{song_id}"),
            )

    if album_obj and album_obj.get("id"):
        album_scope = f"album:ncm:{album_obj['id']}"
        for fld, key in (("album_release_date", "releaseDate"), ("album_company", "company"), ("album_description", "description")):
            val = str(album_obj.get(key) or "").strip()
            if val:
                fid = "fr-" + hashlib.sha256(f"{album_scope}|{fld}|{val}".encode()).hexdigest()[:16]
                conn.execute(
                    """
                    INSERT OR REPLACE INTO fact_records (
                        fact_id, scope_kind, scope_id, field_name, value, source,
                        observed_at, confidence, review_state, valid_from, valid_to, evidence_ref
                    ) VALUES (?, 'album', ?, ?, ?, 'ncm_album', ?, 0.9, 'approved', '1970-01-01', '2999-12-31', ?)
                    """,
                    (fid, album_scope, fld, val, now_iso, f"ncm:album:{album_obj['id']}"),
                )


def enrich_library_from_fixture(db_path: Path, fixture_path: Path) -> dict[str, Any]:
    """
    Match local recording_versions against a sanitized offline NCM fixture JSON.
    - Respects owner-locked matches first.
    - Auto-matches ONLY unique high-confidence candidates (score >= 0.85, no hard conflict, margin >= 0.15).
    - Keeps visible=false/playFlag=false entries as valid metadata without disabling local playout.
    - Reports unmatched online entries as metadata_only orphans.
    """
    init_db(db_path)
    doc = json.loads(fixture_path.read_text(encoding="utf-8"))
    songs: list[dict[str, Any]] = doc.get("songs") or []
    lyrics_map: dict[str, str] = {str(k): str(v) for k, v in (doc.get("lyrics") or {}).items()}
    albums_map: dict[str, dict[str, Any]] = {str(k): v for k, v in (doc.get("albums") or {}).items()}
    now_iso = _now_iso()

    auto_matched = 0
    needs_review = 0
    unmatched_local = 0
    matched_song_ids: set[str] = set()

    with db_session(db_path) as conn:
        recs = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM recording_versions WHERE local_availability = 'available'"
            ).fetchall()
        ]
        for rec in recs:
            rec_id = rec["id"]
            # Respect owner-locked match first
            locked = conn.execute(
                "SELECT * FROM external_matches WHERE recording_version_id = ? AND state = 'locked'",
                (rec_id,),
            ).fetchone()
            if locked:
                matched_song_ids.add(str(locked["external_song_id"]))
                continue

            scored: list[tuple[float, bool, list[str], dict[str, Any]]] = []
            for song in songs:
                sc, reasons, hard_conflict = _score_ncm_candidate(rec, song)
                if sc > 0:
                    scored.append((sc, hard_conflict, reasons, song))

            scored.sort(key=lambda x: (-x[0], x[1]))
            conn.execute(
                "DELETE FROM external_matches WHERE recording_version_id = ? AND state != 'locked'",
                (rec_id,),
            )

            if not scored:
                unmatched_local += 1
                continue

            top_score, top_conflict, top_reasons, top_song = scored[0]
            second_score = scored[1][0] if len(scored) > 1 else 0.0
            is_unique_high = (
                not top_conflict
                and top_score >= 0.85
                and (len(scored) == 1 or (top_score - second_score) >= 0.15)
            )

            if is_unique_high:
                state = "auto_matched"
                auto_matched += 1
                matched_song_ids.add(str(top_song["id"]))
                conn.execute(
                    "UPDATE recording_versions SET match_state = 'auto_matched', updated_at = ? WHERE id = ?",
                    (now_iso, rec_id),
                )
                album_id = str((top_song.get("album") or {}).get("id") or "")
                _extract_ncm_facts(
                    conn,
                    rec_id,
                    top_song,
                    lyrics_map.get(str(top_song["id"])),
                    albums_map.get(album_id),
                    now_iso,
                )
            else:
                state = "needs_review"
                needs_review += 1
                conn.execute(
                    "UPDATE recording_versions SET match_state = 'needs_review', updated_at = ? WHERE id = ?",
                    (now_iso, rec_id),
                )

            # Persist top 3 candidates for review/audit
            for rank, (sc, _hc, reasons, song) in enumerate(scored[:3]):
                cand_state = state if rank == 0 else "candidate"
                album_dict = song.get("album") if isinstance(song.get("album"), dict) else {}
                song_id_str = str(song.get("id") or "")
                em_id = f"em-{hashlib.sha256(f'{rec_id}|{song_id_str}'.encode()).hexdigest()[:16]}"
                conn.execute(
                    """
                    INSERT OR REPLACE INTO external_matches (
                        id, recording_version_id, provider, external_song_id, external_original_id,
                        title, artists_json, album_id, album_title, duration_ms,
                        visible, play_flag, confidence, state, reasons_json, metadata_json, updated_at
                    ) VALUES (?, ?, 'ncm', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        em_id,
                        rec_id,
                        str(song.get("id") or ""),
                        str(song.get("originalId") or ""),
                        str(song.get("name") or song.get("title") or ""),
                        json.dumps(
                            [a["name"] if isinstance(a, dict) else str(a) for a in (song.get("artists") or [])],
                            ensure_ascii=False,
                        ),
                        str(album_dict.get("id") or ""),
                        str(album_dict.get("name") or ""),
                        int(song.get("duration") or song.get("durationMs") or 0),
                        1 if song.get("visible") is True else (0 if song.get("visible") is False else None),
                        1 if song.get("playFlag") is True else (0 if song.get("playFlag") is False else None),
                        sc,
                        cand_state,
                        json.dumps(reasons, ensure_ascii=False),
                        json.dumps(
                            {
                                "albumScope": f"album:ncm:{album_dict.get('id')}" if album_dict.get("id") else "",
                                "freeTrailFlag": song.get("freeTrailFlag"),
                            },
                            ensure_ascii=False,
                        ),
                        now_iso,
                    ),
                )

    online_orphans = [
        {
            "songId": str(s.get("id") or ""),
            "title": str(s.get("name") or s.get("title") or ""),
            "nasStatus": "metadata_only",
        }
        for s in songs
        if str(s.get("id") or "") not in matched_song_ids
    ]

    return {
        "autoMatched": auto_matched,
        "needsReview": needs_review,
        "unmatchedLocal": unmatched_local,
        "onlineOrphans": online_orphans,
    }


def review_external_match(
    db_path: Path,
    recording_version_id: str,
    action: str,
    external_song_id: str | None = None,
    fixture_path: Path | None = None,
) -> dict[str, Any]:
    """Owner review action: 'lock' a candidate, 'reject' all candidates, or 'list'."""
    init_db(db_path)
    now_iso = _now_iso()
    with db_session(db_path) as conn:
        if action == "list":
            rows = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM external_matches WHERE recording_version_id = ? ORDER BY confidence DESC",
                    (recording_version_id,),
                ).fetchall()
            ]
            return {"recordingVersionId": recording_version_id, "candidates": rows}

        if action == "reject":
            conn.execute(
                "UPDATE external_matches SET state = 'rejected', updated_at = ? WHERE recording_version_id = ?",
                (now_iso, recording_version_id),
            )
            conn.execute(
                "UPDATE recording_versions SET match_state = 'rejected', updated_at = ? WHERE id = ?",
                (now_iso, recording_version_id),
            )
            return {"recordingVersionId": recording_version_id, "matchState": "rejected"}

        if action == "lock":
            if not external_song_id:
                raise ValueError("external_song_id is required for action='lock'")
            target = conn.execute(
                "SELECT * FROM external_matches WHERE recording_version_id = ? AND external_song_id = ?",
                (recording_version_id, external_song_id),
            ).fetchone()
            if not target:
                raise ValueError(f"Candidate {external_song_id} not found for {recording_version_id}")
            conn.execute(
                "UPDATE external_matches SET state = 'candidate', updated_at = ? WHERE recording_version_id = ?",
                (now_iso, recording_version_id),
            )
            conn.execute(
                "UPDATE external_matches SET state = 'locked', updated_at = ? WHERE id = ?",
                (now_iso, target["id"]),
            )
            conn.execute(
                "UPDATE recording_versions SET match_state = 'locked', updated_at = ? WHERE id = ?",
                (now_iso, recording_version_id),
            )
            if fixture_path and fixture_path.is_file():
                doc = json.loads(fixture_path.read_text(encoding="utf-8"))
                song = next((s for s in (doc.get("songs") or []) if str(s.get("id")) == str(external_song_id)), None)
                if song:
                    lyrics_map = {str(k): str(v) for k, v in (doc.get("lyrics") or {}).items()}
                    albums_map = {str(k): v for k, v in (doc.get("albums") or {}).items()}
                    album_id = str((song.get("album") or {}).get("id") or "")
                    _extract_ncm_facts(
                        conn,
                        recording_version_id,
                        song,
                        lyrics_map.get(str(external_song_id)),
                        albums_map.get(album_id),
                        now_iso,
                    )
            return {"recordingVersionId": recording_version_id, "matchState": "locked", "externalSongId": external_song_id}

        raise ValueError(f"Unsupported action: {action}")


def approve_recordings_to_pool(
    db_path: Path,
    pool_id: str,
    recording_ids: list[str] | None = None,
    approve_all_clean_pending: bool = False,
) -> dict[str, Any]:
    """
    Explicit owner approval workflow:
    Promotes specified (or all clean non-conflicting pending) recording_versions to
    owner_approval='approved', playout_eligibility='eligible', tracks.playable=1, and adds to pool_members.
    """
    init_db(db_path)
    now_iso = _now_iso()
    approved_ids: list[str] = []
    skipped_conflicts: list[str] = []

    with db_session(db_path) as conn:
        conn.execute(
            "INSERT OR IGNORE INTO pools (id, name, description, is_active, is_emergency, created_at) VALUES (?, ?, '', 1, 0, ?)",
            (pool_id, pool_id, now_iso),
        )
        if recording_ids:
            q_marks = ",".join("?" for _ in recording_ids)
            rows = conn.execute(
                f"SELECT * FROM recording_versions WHERE id IN ({q_marks}) AND local_availability = 'available'",
                recording_ids,
            ).fetchall()
        elif approve_all_clean_pending:
            rows = conn.execute(
                "SELECT * FROM recording_versions WHERE local_availability = 'available' AND owner_approval = 'pending'"
            ).fetchall()
        else:
            rows = []

        for r in rows:
            reasons = json.loads(r["reason_codes_json"] or "[]")
            if approve_all_clean_pending and "version_conflict_needs_review" in reasons:
                skipped_conflicts.append(r["id"])
                continue
            new_reasons = [c for c in reasons if c not in ("pending_owner_approval", "replaced_needs_reapproval", "version_conflict_needs_review")]
            conn.execute(
                """
                UPDATE recording_versions
                SET owner_approval = 'approved', playout_eligibility = 'eligible',
                    reason_codes_json = ?, updated_at = ?
                WHERE id = ?
                """,
                (json.dumps(new_reasons, ensure_ascii=False), now_iso, r["id"]),
            )
            conn.execute(
                "UPDATE tracks SET playable = 1, disabled_reason = NULL, updated_at = ? WHERE id = ?",
                (now_iso, r["id"]),
            )
            conn.execute(
                """
                INSERT OR IGNORE INTO pool_members (
                    pool_id, track_id, weight, banned, favorite, allowed_dayparts_json,
                    holiday_tags_json, mood, is_vocal, energy, source_work, intro_safe_ms, updated_at
                ) VALUES (?, ?, 1.0, 0, 0, '[]', '[]', 'calm', 0, 0.4, '', ?, ?)
                """,
                (pool_id, r["id"], int(r["intro_safe_ms"] or 0), now_iso),
            )
            approved_ids.append(r["id"])

    return {"poolId": pool_id, "approvedCount": len(approved_ids), "approvedIds": approved_ids, "skippedConflicts": skipped_conflicts}


def get_library_summary(db_path: Path) -> dict[str, Any]:
    init_db(db_path)
    with db_session(db_path) as conn:
        snap = conn.execute(
            "SELECT * FROM library_snapshots WHERE is_active = 1 ORDER BY created_at DESC LIMIT 1"
        ).fetchone()
        last_run = conn.execute(
            "SELECT * FROM scan_runs ORDER BY started_at DESC LIMIT 1"
        ).fetchone()
        recs = [dict(r) for r in conn.execute("SELECT * FROM recording_versions").fetchall()]
        corrupt = conn.execute("SELECT COUNT(*) AS c FROM source_files WHERE availability = 'corrupt'").fetchone()["c"]

        avail = [r for r in recs if r["local_availability"] == "available"]
        approved = [r for r in avail if r["owner_approval"] == "approved" and r["playout_eligibility"] == "eligible"]
        pending = [r for r in avail if r["owner_approval"] == "pending"]
        conflicts = [r for r in avail if r["match_state"] == "needs_review" or "version_conflict_needs_review" in (r["reason_codes_json"] or "")]
        approved_sec = sum(int(r["duration_samples_48k"]) for r in approved) / SAMPLE_RATE_48K

        return {
            "activeSnapshotId": snap["snapshot_id"] if snap else None,
            "lastScanStatus": last_run["status"] if last_run else "never_scanned",
            "lastScanAt": last_run["finished_at"] if last_run else None,
            "discoveredFiles": int(snap["track_count"]) if snap else 0,
            "uniqueAvailableRecordings": len(avail),
            "approvedEligibleCount": len(approved),
            "approvedTotalDurationSec": round(approved_sec, 2),
            "pendingApprovalCount": len(pending),
            "needsReviewCount": len(conflicts),
            "corruptFilesCount": int(corrupt),
        }


def inspect_recording(db_path: Path, recording_version_id: str) -> dict[str, Any]:
    """Trace a recording_version forward to all plans, linked speeches, lines, facts, and play history."""
    init_db(db_path)
    with db_session(db_path) as conn:
        rec = conn.execute("SELECT * FROM recording_versions WHERE id = ?", (recording_version_id,)).fetchone()
        if not rec:
            raise ValueError(f"recording_version {recording_version_id} not found")
        sources = [
            dict(r)
            for r in conn.execute("SELECT * FROM source_files WHERE recording_version_id = ?", (recording_version_id,)).fetchall()
        ]
        matches = [
            dict(r)
            for r in conn.execute("SELECT * FROM external_matches WHERE recording_version_id = ? ORDER BY confidence DESC", (recording_version_id,)).fetchall()
        ]
        facts = [
            dict(r)
            for r in conn.execute("SELECT * FROM fact_records WHERE scope_id = ?", (recording_version_id,)).fetchall()
        ]
        music_events = [
            dict(r)
            for r in conn.execute(
                "SELECT event_id, service_date, revision, seq, start_sample, end_sample, daypart FROM plan_events WHERE track_id = ? OR recording_version_id = ? ORDER BY service_date, revision, seq",
                (recording_version_id, recording_version_id),
            ).fetchall()
        ]
        appearances: list[dict[str, Any]] = []
        for mev in music_events:
            links = [
                dict(r)
                for r in conn.execute(
                    "SELECT speech_event_id, role, position FROM event_music_links WHERE music_event_id = ?",
                    (mev["event_id"],),
                ).fetchall()
            ]
            linked_speeches = []
            for lk in links:
                lines = [
                    dict(r)
                    for r in conn.execute(
                        "SELECT line_id, seq, display_text, tts_text FROM plan_lines WHERE event_id = ? ORDER BY seq",
                        (lk["speech_event_id"],),
                    ).fetchall()
                ]
                linked_speeches.append({**lk, "lines": lines})
            appearances.append({**mev, "linkedSpeeches": linked_speeches})

        history = [
            dict(r)
            for r in conn.execute(
                "SELECT service_date, played_at_ms FROM play_history WHERE track_id = ? ORDER BY played_at_ms DESC",
                (recording_version_id,),
            ).fetchall()
        ]

        return {
            "recording": {
                "id": rec["id"],
                "title": rec["title"],
                "artist": rec["artist"],
                "album": rec["album"],
                "versionTag": rec["version_tag"],
                "workKey": rec["work_key"],
                "durationSec": round(int(rec["duration_samples_48k"]) / SAMPLE_RATE_48K, 3),
                "lrcVocalConflict": bool(rec["lrc_vocal_conflict"]),
                "introSafeMs": int(rec["intro_safe_ms"]),
                "status": {
                    "localAvailability": rec["local_availability"],
                    "matchState": rec["match_state"],
                    "ownerApproval": rec["owner_approval"],
                    "analysisState": rec["analysis_state"],
                    "playoutEligibility": rec["playout_eligibility"],
                    "reasonCodes": json.loads(rec["reason_codes_json"] or "[]"),
                },
            },
            "sourceFiles": sources,
            "externalMatches": matches,
            "facts": facts,
            "appearances": appearances,
            "playHistory": history,
        }


def inspect_line(db_path: Path, line_id: str) -> dict[str, Any]:
    """Trace a spoken line backward to its speech event, linked music versions, and exact fact evidence."""
    init_db(db_path)
    with db_session(db_path) as conn:
        line = conn.execute("SELECT * FROM plan_lines WHERE line_id = ?", (line_id,)).fetchone()
        if not line:
            raise ValueError(f"line {line_id} not found")
        ev = conn.execute("SELECT * FROM plan_events WHERE event_id = ?", (line["event_id"],)).fetchone()
        links = [
            dict(r)
            for r in conn.execute(
                """
                SELECT eml.role, eml.music_event_id, pe.track_id, pe.recording_version_id, pe.title, pe.subtitle
                FROM event_music_links eml
                JOIN plan_events pe ON pe.event_id = eml.music_event_id
                WHERE eml.speech_event_id = ?
                ORDER BY eml.position
                """,
                (line["event_id"],),
            ).fetchall()
        ]
        fact_refs = [
            dict(r)
            for r in conn.execute(
                """
                SELECT lfr.fact_version_id, lfr.target_music_event_id, lfr.scope_kind,
                       fr.field_name, fr.value, fr.source, fr.evidence_ref
                FROM line_fact_refs lfr
                LEFT JOIN fact_records fr ON fr.fact_id = lfr.fact_version_id
                WHERE lfr.line_id = ?
                """,
                (line_id,),
            ).fetchall()
        ]
        return {
            "line": {
                "lineId": line["line_id"],
                "eventId": line["event_id"],
                "serviceDate": line["service_date"],
                "revision": line["revision"],
                "displayText": line["display_text"],
                "ttsText": line["tts_text"],
            },
            "speechEvent": {
                "eventId": ev["event_id"],
                "daypart": ev["daypart"],
                "teaser": ev["teaser"],
            } if ev else None,
            "linkedMusicEvents": links,
            "factEvidence": fact_refs,
        }


def _synth_tagged_mp3(
    out_path: Path,
    freq_hz: float,
    duration_sec: float,
    tags: dict[str, str],
) -> None:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        "ffmpeg",
        "-y",
        "-v",
        "error",
        "-f",
        "lavfi",
        "-i",
        f"sine=frequency={freq_hz}:sample_rate=48000:duration={duration_sec}",
        "-ac",
        "2",
        "-c:a",
        "libmp3lame",
        "-b:a",
        "128k",
    ]
    for k, v in tags.items():
        cmd.extend(["-metadata", f"{k}={v}"])
    cmd.append(str(out_path))
    subprocess.run(cmd, check=True, timeout=30)


def run_m1_vertical_demo(work_dir: Path) -> dict[str, Any]:
    """
    Reproducible offline M1 vertical slice demo (zero accounts, zero NAS, zero commercial audio):
    1. Synthesizes tagged MP3s + LRC sidecars (including same-artist 2 tracks, vocal conflict, no-LRC track)
    2. Runs snapshot scan
    3. Enriches from sanitized offline NCM fixture (including visible=false/playFlag=false & online orphan)
    4. Approves clean tracks into pool
    5. Freezes a mini plan + runs strict fact-scoped deepseek_editor (fixture)
    6. Runs bidirectional inspect & writes m1_report.json + m1_report.md
    """
    from .deepseek_editor import generate_scripts_for_day_plan

    work_dir.mkdir(parents=True, exist_ok=True)
    music_dir = work_dir / "music"
    db_path = work_dir / "m1_demo.sqlite3"
    if db_path.exists():
        db_path.unlink()
    init_db(db_path)

    # 1. Generate synthetic tagged MP3s (same artist "虚构乐团" with DIFFERENT instruments!)
    t1_path = music_dir / "01_snow_whistle.mp3"
    _synth_tagged_mp3(
        t1_path,
        440.0,
        6.0,
        {
            "title": "雪夜工坊的哨笛",
            "artist": "虚构乐团",
            "album": "冬夜手记 OST",
            "disc": "Disc 1 - 炉边",
            "track": "1",
            "composer": "虚构甲",
        },
    )
    t1_path.with_suffix(".lrc").write_text(
        '\ufeff{"t":0,"c":[{"tx":"作曲 Composer: "},{"tx":"虚构甲"}]}\n'
        '{"t":100,"c":[{"tx":"哨笛 Tin Whistle: "},{"tx":"虚构乙"}]}\n'
        '{"t":200,"c":[{"tx":"竖琴 Harp: "},{"tx":"虚构丙"}]}\n'
        "[00:00.50]纯音乐，请欣赏\n"
        '{"t":300,"c":[{"tx":"合唱 Chorus: "},{"tx":"虚构室内合唱团"}]}\n',
        encoding="utf-8",
    )

    t2_path = music_dir / "02_clockwork_piano.mp3"
    _synth_tagged_mp3(
        t2_path,
        523.25,
        6.0,
        {
            "title": "钟楼里的慢板",
            "artist": "虚构乐团",
            "album": "旧钟楼集 OST",
            "disc": "Disc 2 - 钟塔",
            "track": "2",
            "composer": "虚构丁",
        },
    )
    t2_path.with_suffix(".lrc").write_text(
        "[00:00.00] 钢琴 Piano: 虚构戊\n[00:00.10] 大提琴 Cello: 虚构己\n",
        encoding="utf-8",
    )

    t3_path = music_dir / "03_no_lrc_piece.mp3"
    _synth_tagged_mp3(
        t3_path,
        659.25,
        5.0,
        {
            "title": "无边车小曲",
            "artist": "虚构独奏者",
            "album": "离线测试集",
        },
    )

    # 2. Scan snapshot
    scan_res = scan_library_snapshot(music_dir, db_path, root_id="m1_demo")

    # 3. Enrich from sanitized offline NCM fixture (note visible=False, playFlag=False on song 1)
    ncm_fixture = work_dir / "ncm_fixture.json"
    ncm_fixture.write_text(
        json.dumps(
            {
                "songs": [
                    {
                        "id": "ncm-song-001",
                        "originalId": "900001",
                        "name": "雪夜工坊的哨笛",
                        "artists": [{"name": "虚构乐团"}],
                        "album": {"id": "ncm-alb-001", "name": "冬夜手记 OST"},
                        "duration": 6020,
                        "visible": False,
                        "playFlag": False,
                        "freeTrailFlag": False,
                    },
                    {
                        "id": "ncm-song-002",
                        "originalId": "900002",
                        "name": "钟楼里的慢板",
                        "artists": [{"name": "虚构乐团"}],
                        "album": {"id": "ncm-alb-002", "name": "旧钟楼集 OST"},
                        "duration": 6010,
                        "visible": True,
                        "playFlag": True,
                        "freeTrailFlag": False,
                    },
                    {
                        "id": "ncm-orphan-999",
                        "originalId": "999999",
                        "name": "仅在线歌单曲目",
                        "artists": [{"name": "远程艺人"}],
                        "album": {"id": "ncm-alb-999", "name": "未下载专辑"},
                        "duration": 210000,
                        "visible": True,
                        "playFlag": True,
                    },
                ],
                "albums": {
                    "ncm-alb-001": {
                        "id": "ncm-alb-001",
                        "releaseDate": "2026-11-15",
                        "company": "虚构工坊唱片",
                        "description": "冬夜室内乐合集（专辑级背景）",
                    }
                },
                "lyrics": {},
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    enrich_res = enrich_library_from_fixture(db_path, ncm_fixture)

    # 4. Approve clean tracks into pool
    approve_res = approve_recordings_to_pool(db_path, "m1_pool", approve_all_clean_pending=True)

    # 5. Create a small frozen day_plan with 2 speech slots (before track 1, and before track 2)
    service_date = "2026-12-30"
    revision = "r001-m1"
    with db_session(db_path) as conn:
        recs = [
            dict(r)
            for r in conn.execute("SELECT * FROM recording_versions ORDER BY title ASC").fetchall()
        ]
        by_title = {r["title"]: r for r in recs}
        r1 = by_title["雪夜工坊的哨笛"]
        r2 = by_title["钟楼里的慢板"]
        r3 = by_title["无边车小曲"]
        now_iso = _now_iso()
        conn.execute(
            """
            INSERT INTO day_plans (
                service_date, revision, timezone, seed, input_hash, status, pool_id,
                library_snapshot_id, policy_version, total_duration_samples_48k, created_at, updated_at
            ) VALUES (?, ?, 'Asia/Shanghai', 'm1-seed', 'm1-hash', 'draft', 'm1_pool', ?, 'v3', ?, ?, ?)
            """,
            (service_date, revision, scan_res.snapshot_id, 48000 * 60, now_iso, now_iso),
        )
        events_seed = [
            (f"{service_date}-{revision}-E001", 1, "L", "evening", "傍晚开麦 · 谈第一首", None, None, 0, 48000 * 15, 0, {"localMinute": 1080, "plannedLocalTime": "18:00", "daypart": "evening", "greetingAllowed": True, "maxHan": 120, "maxLines": 4}),
            (f"{service_date}-{revision}-E002", 2, "M", "evening", r1["title"], r1["artist"], r1["id"], 48000 * 15, 48000 * 21, 0, {}),
            (f"{service_date}-{revision}-E003", 3, "L", "evening", "傍晚过场 · 谈第二首", None, None, 48000 * 21, 48000 * 36, 0, {"localMinute": 1085, "plannedLocalTime": "18:05", "daypart": "evening", "greetingAllowed": False, "maxHan": 120, "maxLines": 4}),
            (f"{service_date}-{revision}-E004", 4, "M", "evening", r2["title"], r2["artist"], r2["id"], 48000 * 36, 48000 * 42, 0, {}),
            (f"{service_date}-{revision}-E005", 5, "M", "evening", r3["title"], r3["artist"], r3["id"], 48000 * 42, 48000 * 47, 0, {}),
        ]
        for eid, seq, kind, dp, title, sub, tid, s0, s1, ov, bdg in events_seed:
            conn.execute(
                """
                INSERT INTO plan_events (
                    event_id, service_date, revision, seq, kind, daypart, title, subtitle,
                    track_id, recording_version_id, start_sample, end_sample, overlap_intro_ms, budget_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (eid, service_date, revision, seq, kind, dp, title, sub, tid, tid, s0, s1, ov, json.dumps(bdg, ensure_ascii=False)),
            )

    script_res = generate_scripts_for_day_plan(db_path, service_date, revision)

    # 6. Bidirectional inspect
    rec1_inspect = inspect_recording(db_path, r1["id"])
    rec2_inspect = inspect_recording(db_path, r2["id"])
    line1_id = f"{service_date}-{revision}-E001-L01"
    line1_inspect = inspect_line(db_path, line1_id)
    summary = get_library_summary(db_path)

    report = {
        "mode": "M1_OFFLINE_VERTICAL_DEMO",
        "workDir": str(work_dir),
        "summary": summary,
        "scan": scan_res.__dict__,
        "enrich": enrich_res,
        "approve": approve_res,
        "script": script_res.__dict__,
        "inspectRecording1": rec1_inspect,
        "inspectRecording2": rec2_inspect,
        "inspectFirstLine": line1_inspect,
    }
    report_json = work_dir / "m1_report.json"
    report_md = work_dir / "m1_report.md"
    report_json.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    md_lines = [
        "# CH0713 M1 纵向闭环离线报告（PREVIEW / FIXTURE）",
        "",
        f"- 工作目录：`{work_dir}`",
        f"- 活动快照：`{summary['activeSnapshotId']}`",
        f"- 发现文件：{summary['discoveredFiles']} ｜ 唯一录音：{summary['uniqueAvailableRecordings']} ｜ 已批准可播：{summary['approvedEligibleCount']}（{summary['approvedTotalDurationSec']}s）",
        f"- NCM 离线补全：自动匹配 {enrich_res['autoMatched']}，待人工审核 {enrich_res['needsReview']}，仅在线孤项 {len(enrich_res['onlineOrphans'])}",
        "",
        "## 录音 1 溯源（《雪夜工坊的哨笛》）",
        f"- `recording_version_id`：`{rec1_inspect['recording']['id']}`",
        f"- LRC 纯音乐与合唱冲突拦截：`lrcVocalConflict={rec1_inspect['recording']['lrcVocalConflict']}`，`introSafeMs={rec1_inspect['recording']['introSafeMs']}`",
        f"- 线上 `visible=False, playFlag=False` 下本地资格：`{rec1_inspect['recording']['status']['playoutEligibility']}`",
        f"- 绑定事实数：{len(rec1_inspect['facts'])}",
        "",
        "## 首句台词反向溯源",
        f"- `lineId`：`{line1_inspect['line']['lineId']}`",
        f"- 屏幕台词：{line1_inspect['line']['displayText']}",
        f"- 关联曲目数：{len(line1_inspect['linkedMusicEvents'])} ｜ 引用事实证据数：{len(line1_inspect['factEvidence'])}",
    ]
    report_md.write_text("\n".join(md_lines) + "\n", encoding="utf-8")
    return {"reportJson": str(report_json), "reportMd": str(report_md), "report": report}
