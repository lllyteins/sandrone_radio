from __future__ import annotations

import csv
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .db import db_session, init_db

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
    Import or preview track pool metadata from CSV/JSON.
    Enforces safe vocal protection: if is_vocal is True or intro_safe_ms is unspecified,
    intro_safe_ms defaults to 0 so speech never talks over vocals.
    """
    init_db(db_path)
    ensure_pool(db_path, pool_id, name=pool_id)
    raw_rows = load_metadata_rows(source_path)
    now_iso = datetime.now(timezone.utc).isoformat()

    matched_rows: list[dict[str, Any]] = []
    unmatched: list[str] = []

    with db_session(db_path) as conn:
        for row in raw_rows:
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

            is_vocal = _parse_bool(row.get("is_vocal", row.get("isVocal", False)))
            raw_intro = row.get("intro_safe_ms", row.get("introSafeMs"))
            # Safety rule: never talk over vocals unless explicitly non-vocal with measured intro
            if is_vocal or raw_intro in (None, ""):
                intro_safe_ms = 0
            else:
                intro_safe_ms = max(0, int(float(raw_intro)))

            allowed_dayparts = [
                d for d in _parse_list(row.get("allowed_dayparts", row.get("allowedDayparts"))) if d in VALID_DAYPARTS
            ]
            holiday_tags = _parse_list(row.get("holiday_tags", row.get("holidayTags")))
            weight = max(0.1, float(row.get("weight", 1.0) or 1.0))
            banned = _parse_bool(row.get("banned", False))
            favorite = _parse_bool(row.get("favorite", False))
            mood = str(row.get("mood") or "calm").strip()
            energy = max(0.0, min(1.0, float(row.get("energy", 0.4) or 0.4)))
            bpm_raw = row.get("bpm")
            bpm = float(bpm_raw) if bpm_raw not in (None, "") else None
            source_work = str(row.get("source_work") or row.get("sourceWork") or "").strip()

            normalized = {
                "pool_id": pool_id,
                "track_id": track["id"],
                "rel_path": track["rel_path"],
                "weight": weight,
                "banned": banned,
                "favorite": favorite,
                "allowed_dayparts": allowed_dayparts,
                "holiday_tags": holiday_tags,
                "mood": mood,
                "is_vocal": is_vocal,
                "energy": energy,
                "bpm": bpm,
                "source_work": source_work,
                "intro_safe_ms": intro_safe_ms,
            }
            matched_rows.append(normalized)

            if not preview_only:
                conn.execute(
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
                        track["id"],
                        weight,
                        1 if banned else 0,
                        1 if favorite else 0,
                        json.dumps(allowed_dayparts, ensure_ascii=False),
                        json.dumps(holiday_tags, ensure_ascii=False),
                        mood,
                        1 if is_vocal else 0,
                        energy,
                        bpm,
                        source_work,
                        intro_safe_ms,
                        now_iso,
                    ),
                )
                conn.execute(
                    "UPDATE tracks SET intro_safe_ms = ?, updated_at = ? WHERE id = ?",
                    (intro_safe_ms, now_iso, track["id"]),
                )

    return PoolImportPreview(
        pool_id=pool_id,
        matched=len(matched_rows),
        unmatched_paths=unmatched,
        applied=not preview_only,
        rows=matched_rows,
    )


def add_all_playable_tracks_to_pool(db_path: Path, pool_id: str, is_emergency: bool = False) -> int:
    """Convenience helper to populate a pool with all currently playable tracks."""
    init_db(db_path)
    ensure_pool(db_path, pool_id, name=pool_id, is_emergency=is_emergency)
    now_iso = datetime.now(timezone.utc).isoformat()
    count = 0
    with db_session(db_path) as conn:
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
