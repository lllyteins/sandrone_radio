from __future__ import annotations

import csv
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .db import db_session, init_db

VALID_FACT_TIERS = {"station_calendar", "verified_work", "workshop_lore"}
VALID_SPOILER_LEVELS = {"safe", "memory_only", "blocked"}
DEFAULT_SEED_PATH = Path(__file__).resolve().parent / "fixtures" / "calendar_facts_seed.json"


@dataclass
class FactImportResult:
    total: int
    valid: int
    rejected: list[str]
    applied: bool


def _load_fact_rows(path: Path) -> list[dict[str, Any]]:
    if path.suffix.lower() == ".json":
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, list):
            raise ValueError("Calendar facts JSON must be an array")
        return data
    if path.suffix.lower() == ".csv":
        with path.open("r", encoding="utf-8-sig", newline="") as f:
            return list(csv.DictReader(f))
    raise ValueError(f"Unsupported facts format: {path.suffix}")


def import_calendar_facts(
    db_path: Path,
    source_path: Path,
    preview_only: bool = True,
) -> FactImportResult:
    """Import or dry-run preview verified calendar/work/lore facts into SQLite."""
    init_db(db_path)
    rows = _load_fact_rows(source_path)
    now_iso = datetime.now(timezone.utc).isoformat()
    valid_rows: list[dict[str, Any]] = []
    rejected: list[str] = []

    for row in rows:
        fid = str(row.get("id") or "").strip()
        d_start = str(row.get("date_start") or "").strip()
        d_end = str(row.get("date_end") or "").strip()
        content = str(row.get("content") or "").strip()
        source = str(row.get("source") or "").strip()
        fact_tier = str(row.get("fact_tier") or "station_calendar").strip()
        spoiler_level = str(row.get("spoiler_level") or "safe").strip()

        if not fid or not d_start or not d_end or not content or not source:
            rejected.append(f"{fid or '<missing-id>'}: missing required fields")
            continue
        if fact_tier not in VALID_FACT_TIERS:
            rejected.append(f"{fid}: invalid fact_tier '{fact_tier}'")
            continue
        if spoiler_level not in VALID_SPOILER_LEVELS:
            rejected.append(f"{fid}: invalid spoiler_level '{spoiler_level}'")
            continue

        valid_rows.append(
            {
                "id": fid,
                "date_start": d_start,
                "date_end": d_end,
                "tz": str(row.get("tz") or "Asia/Shanghai").strip(),
                "region": str(row.get("region") or "global").strip(),
                "category": str(row.get("category") or "lore").strip(),
                "fact_tier": fact_tier,
                "character_relations": str(row.get("character_relations") or "").strip(),
                "content": content,
                "source": source,
                "verified_at": str(row.get("verified_at") or now_iso).strip(),
                "spoiler_level": spoiler_level,
            }
        )

    if not preview_only and valid_rows:
        with db_session(db_path) as conn:
            for item in valid_rows:
                conn.execute(
                    """
                    INSERT INTO calendar_facts (
                        id, date_start, date_end, tz, region, category, fact_tier,
                        character_relations, content, source, verified_at, spoiler_level
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        date_start=excluded.date_start,
                        date_end=excluded.date_end,
                        tz=excluded.tz,
                        region=excluded.region,
                        category=excluded.category,
                        fact_tier=excluded.fact_tier,
                        character_relations=excluded.character_relations,
                        content=excluded.content,
                        source=excluded.source,
                        verified_at=excluded.verified_at,
                        spoiler_level=excluded.spoiler_level
                    """,
                    (
                        item["id"],
                        item["date_start"],
                        item["date_end"],
                        item["tz"],
                        item["region"],
                        item["category"],
                        item["fact_tier"],
                        item["character_relations"],
                        item["content"],
                        item["source"],
                        item["verified_at"],
                        item["spoiler_level"],
                    ),
                )

    return FactImportResult(
        total=len(rows),
        valid=len(valid_rows),
        rejected=rejected,
        applied=not preview_only,
    )


def seed_offline_calendar_facts(db_path: Path) -> FactImportResult:
    """Load the bundled offline calendar & work facts seed."""
    return import_calendar_facts(db_path, DEFAULT_SEED_PATH, preview_only=False)
