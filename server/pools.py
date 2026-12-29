from __future__ import annotations

import csv
import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .db import connect_db, db_session, init_db

VALID_DAYPARTS = {
    "dawn",
    "morning",
    "noon",
    "afternoon",
    "evening",
    "night",
    "late_night",
    # Legacy aliases preserved for backward compatibility
    "overnight",
    "daytime",
}


@dataclass
class PoolImportPreview:
    pool_id: str
    matched: int
    unmatched_paths: list[str]
    applied: bool
    rows: list[dict[str, Any]]
    row_errors: list[str] = field(default_factory=list)


def ensure_pool(
    db_path: Path,
    pool_id: str,
    name: str,
    description: str = "",
    is_emergency: bool = False,
) -> None:
    init_db(db_path)
    now_iso = datetime.now(timezone.utc).isoformat()
    with db_session(db_path) as conn:
        conn.execute(
            """
            INSERT INTO pools (id, name, description, is_active, is_emergency, created_at)
            VALUES (?, ?, ?, 1, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                name=excluded.name,
                description=excluded.description,
                is_emergency=excluded.is_emergency
            """,
            (pool_id, name, description, 1 if is_emergency else 0, now_iso),
        )


def _parse_bool(val: Any) -> bool:
    if isinstance(val, bool):
        return val
    return str(val or "").strip().lower() in {"1", "true", "yes", "y"}


def _parse_list(val: Any) -> list[str]:
    if isinstance(val, list):
        return [str(x).strip() for x in val if str(x).strip()]
    if not val:
        return []
    return [x.strip() for x in str(val).split(",") if x.strip()]


def load_metadata_rows(path: Path) -> list[dict[str, Any]]:
    suffix = path.suffix.lower()
    if suffix == ".json":
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, list):
            raise ValueError("JSON metadata import must be an array of objects")
        return data
    if suffix == ".csv":
        with path.open("r", encoding="utf-8-sig", newline="") as f:
            return list(csv.DictReader(f))
    raise ValueError(f"Unsupported metadata import format: {suffix}")


def import_pool_metadata(
    db_path: Path,
    pool_id: str,
    source_path: Path,
    preview_only: bool = True,
) -> PoolImportPreview:
    """
    Import or dry-run preview track pool metadata from CSV/JSON.
    - When preview_only=True: STRICTLY READ-ONLY (never creates or modifies pools or members!).
    - When preview_only=False: creates pool via INSERT OR IGNORE only if absent, preserving
      existing name, description, and is_emergency flag!
    - Rejects any row whose non-empty allowed_dayparts contains invalid/misspelled dayparts
      instead of silently widening it to [] (all-day)!
    """
    # Parse and validate file BEFORE touching DB
    raw_rows = load_metadata_rows(source_path)
    init_db(db_path)

    matched_rows: list[dict[str, Any]] = []
    unmatched: list[str] = []
    row_errors: list[str] = []

    conn = connect_db(db_path)
    try:
        for row_idx, row in enumerate(raw_rows, start=1):
            rel_path = str(row.get("rel_path") or row.get("relPath") or "").strip()
            track_id = str(row.get("track_id") or row.get("trackId") or "").strip()

            track = None
            if track_id:
                track = conn.execute("SELECT id, rel_path FROM tracks WHERE id = ?", (track_id,)).fetchone()
            elif rel_path:
                track = conn.execute("SELECT id, rel_path FROM tracks WHERE rel_path = ?", (rel_path,)).fetchone()

            if not track:
                unmatched.append(rel_path or track_id or "<empty>")
                continue

            # Strict daypart validation: NEVER silently drop misspelled dayparts into []!
            raw_dayparts = _parse_list(row.get("allowed_dayparts", row.get("allowedDayparts")))
            invalid_dp = [d for d in raw_dayparts if d not in VALID_DAYPARTS]
            if invalid_dp:
                row_errors.append(
                    f"row {row_idx} ({track['rel_path']}): invalid allowed_dayparts {invalid_dp}"
                )
                continue

            is_vocal = _parse_bool(row.get("is_vocal", row.get("isVocal", False)))
            raw_intro = row.get("intro_safe_ms", row.get("introSafeMs"))
            if is_vocal or raw_intro in (None, ""):
                intro_safe_ms = 0
            else:
                intro_safe_ms = max(0, int(float(raw_intro)))

            holiday_tags = _parse_list(row.get("holiday_tags", row.get("holidayTags")))
            weight = max(0.1, float(row.get("weight", 1.0) or 1.0))
            banned = _parse_bool(row.get("banned", False))
            favorite = _parse_bool(row.get("favorite", False))
            mood = str(row.get("mood") or "calm").strip()
            energy = max(0.0, min(1.0, float(row.get("energy", 0.4) or 0.4)))
            bpm_raw = row.get("bpm")
            bpm = float(bpm_raw) if bpm_raw not in (None, "") else None
            source_work = str(row.get("source_work") or row.get("sourceWork") or "").strip()

            matched_rows.append(
                {
                    "pool_id": pool_id,
                    "track_id": track["id"],
                    "rel_path": track["rel_path"],
                    "weight": weight,
                    "banned": banned,
                    "favorite": favorite,
                    "allowed_dayparts": raw_dayparts,
                    "holiday_tags": holiday_tags,
                    "mood": mood,
                    "is_vocal": is_vocal,
                    "energy": energy,
                    "bpm": bpm,
                    "source_work": source_work,
                    "intro_safe_ms": intro_safe_ms,
                }
            )
    finally:
        conn.close()

    if preview_only or not matched_rows:
        return PoolImportPreview(
            pool_id=pool_id,
            matched=len(matched_rows),
            unmatched_paths=unmatched,
            applied=False,
            rows=matched_rows,
            row_errors=row_errors,
        )

    if row_errors:
        raise ValueError("Pool metadata import aborted due to invalid rows: " + "; ".join(row_errors))

    now_iso = datetime.now(timezone.utc).isoformat()
    with db_session(db_path) as wconn:
        # Create pool ONLY if it does not exist; NEVER overwrite existing name/description/is_emergency!
        wconn.execute(
            """
            INSERT OR IGNORE INTO pools (id, name, description, is_active, is_emergency, created_at)
            VALUES (?, ?, '', 1, 0, ?)
            """,
            (pool_id, pool_id, now_iso),
        )
        for item in matched_rows:
            wconn.execute(
                """
                INSERT INTO pool_members (
                    pool_id, track_id, weight, banned, favorite, allowed_dayparts_json,
                    holiday_tags_json, mood, is_vocal, energy, bpm, source_work,
                    intro_safe_ms, updated_at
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
                    item["track_id"],
                    item["weight"],
                    1 if item["banned"] else 0,
                    1 if item["favorite"] else 0,
                    json.dumps(item["allowed_dayparts"], ensure_ascii=False),
                    json.dumps(item["holiday_tags"], ensure_ascii=False),
                    item["mood"],
                    1 if item["is_vocal"] else 0,
                    item["energy"],
                    item["bpm"],
                    item["source_work"],
                    item["intro_safe_ms"],
                    now_iso,
                ),
            )
            wconn.execute(
                "UPDATE tracks SET intro_safe_ms = ?, updated_at = ? WHERE id = ?",
                (item["intro_safe_ms"], now_iso, item["track_id"]),
            )

    return PoolImportPreview(
        pool_id=pool_id,
        matched=len(matched_rows),
        unmatched_paths=unmatched,
        applied=True,
        rows=matched_rows,
        row_errors=row_errors,
    )


def add_all_playable_tracks_to_pool(db_path: Path, pool_id: str, is_emergency: bool = False) -> int:
    """Explicit helper to populate an auto-all pool with all currently playable tracks."""
    init_db(db_path)
    now_iso = datetime.now(timezone.utc).isoformat()
    count = 0
    with db_session(db_path) as conn:
        conn.execute(
            """
            INSERT OR IGNORE INTO pools (id, name, description, is_active, is_emergency, created_at)
            VALUES (?, ?, '', 1, ?, ?)
            """,
            (pool_id, pool_id, 1 if is_emergency else 0, now_iso),
        )
        rows = conn.execute("SELECT id, intro_safe_ms FROM tracks WHERE playable = 1").fetchall()
        for r in rows:
            conn.execute(
                """
                INSERT OR IGNORE INTO pool_members (
                    pool_id, track_id, weight, banned, favorite, allowed_dayparts_json,
                    holiday_tags_json, mood, is_vocal, energy, bpm, source_work,
                    intro_safe_ms, updated_at
                ) VALUES (?, ?, 1.0, 0, 0, '[]', '[]', 'calm', 0, 0.4, NULL, '', ?, ?)
                """,
                (pool_id, r["id"], int(r["intro_safe_ms"] or 0), now_iso),
            )
            count += 1
    return count
