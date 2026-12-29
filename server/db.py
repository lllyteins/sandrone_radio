from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS tracks (
    id TEXT PRIMARY KEY,
    recording_key TEXT NOT NULL,
    work_key TEXT NOT NULL,
    rel_path TEXT NOT NULL UNIQUE,
    content_hash TEXT NOT NULL,
    bytes INTEGER NOT NULL,
    mtime_ns INTEGER NOT NULL,
    duration_samples_48k INTEGER NOT NULL,
    title TEXT NOT NULL,
    artist TEXT NOT NULL,
    tags_json TEXT NOT NULL DEFAULT '{}',
    loudness_lufs REAL,
    true_peak_dbtp REAL,
    intro_safe_ms INTEGER NOT NULL DEFAULT 0,
    first_vocal_ms INTEGER,
    playable INTEGER NOT NULL DEFAULT 1,
    disabled_reason TEXT,
    last_played_at TEXT,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS pools (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    is_active INTEGER NOT NULL DEFAULT 1,
    is_emergency INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS pool_members (
    pool_id TEXT NOT NULL,
    track_id TEXT NOT NULL,
    weight REAL NOT NULL DEFAULT 1.0,
    banned INTEGER NOT NULL DEFAULT 0,
    favorite INTEGER NOT NULL DEFAULT 0,
    allowed_dayparts_json TEXT NOT NULL DEFAULT '[]',
    holiday_tags_json TEXT NOT NULL DEFAULT '[]',
    mood TEXT NOT NULL DEFAULT 'calm',
    is_vocal INTEGER NOT NULL DEFAULT 0,
    energy REAL NOT NULL DEFAULT 0.4,
    bpm REAL,
    source_work TEXT NOT NULL DEFAULT '',
    intro_safe_ms INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (pool_id, track_id),
    FOREIGN KEY (pool_id) REFERENCES pools(id) ON DELETE CASCADE,
    FOREIGN KEY (track_id) REFERENCES tracks(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS calendar_facts (
    id TEXT PRIMARY KEY,
    date_start TEXT NOT NULL,
    date_end TEXT NOT NULL,
    tz TEXT NOT NULL DEFAULT 'Asia/Shanghai',
    region TEXT NOT NULL DEFAULT 'global',
    category TEXT NOT NULL,
    fact_tier TEXT NOT NULL DEFAULT 'station_calendar',
    character_relations TEXT NOT NULL DEFAULT '',
    content TEXT NOT NULL,
    source TEXT NOT NULL,
    verified_at TEXT NOT NULL,
    spoiler_level TEXT NOT NULL DEFAULT 'safe'
);

CREATE TABLE IF NOT EXISTS day_plans (
    service_date TEXT NOT NULL,
    revision TEXT NOT NULL,
    timezone TEXT NOT NULL DEFAULT 'Asia/Shanghai',
    seed TEXT NOT NULL,
    input_hash TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'draft',
    parent_revision TEXT,
    pool_id TEXT NOT NULL,
    speech_budget_sec INTEGER NOT NULL DEFAULT 2400,
    total_duration_samples_48k INTEGER NOT NULL DEFAULT 0,
    relaxation_log_json TEXT NOT NULL DEFAULT '[]',
    summary_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (service_date, revision)
);

CREATE TABLE IF NOT EXISTS plan_events (
    event_id TEXT PRIMARY KEY,
    service_date TEXT NOT NULL,
    revision TEXT NOT NULL,
    seq INTEGER NOT NULL,
    kind TEXT NOT NULL,
    daypart TEXT NOT NULL DEFAULT 'night',
    title TEXT NOT NULL,
    subtitle TEXT,
    track_id TEXT,
    start_sample INTEGER NOT NULL,
    end_sample INTEGER NOT NULL,
    overlap_intro_ms INTEGER NOT NULL DEFAULT 0,
    teaser TEXT,
    budget_json TEXT NOT NULL DEFAULT '{}',
    direction_json TEXT NOT NULL DEFAULT '{}',
    memory_note TEXT,
    fact_ids_json TEXT NOT NULL DEFAULT '[]',
    is_special INTEGER NOT NULL DEFAULT 0,
    FOREIGN KEY (service_date, revision) REFERENCES day_plans(service_date, revision) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS plan_lines (
    line_id TEXT PRIMARY KEY,
    service_date TEXT NOT NULL,
    revision TEXT NOT NULL,
    event_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    display_text TEXT NOT NULL,
    tts_text TEXT NOT NULL,
    script_hash TEXT NOT NULL,
    take_id TEXT,
    voice_version TEXT,
    duration_ms INTEGER,
    start_sample INTEGER,
    end_sample INTEGER,
    publishable INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'pending_voice',
    FOREIGN KEY (event_id) REFERENCES plan_events(event_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS voice_takes (
    cache_key TEXT PRIMARY KEY,
    take_id TEXT NOT NULL,
    script_hash TEXT NOT NULL,
    voice_version TEXT NOT NULL,
    model_settings_hash TEXT NOT NULL,
    wav_rel_path TEXT NOT NULL,
    duration_ms INTEGER NOT NULL,
    peak_db REAL NOT NULL,
    sample_rate INTEGER NOT NULL,
    channels INTEGER NOT NULL,
    publishable INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS published_days (
    service_date TEXT PRIMARY KEY,
    revision TEXT NOT NULL,
    mode TEXT NOT NULL DEFAULT 'live',
    timezone TEXT NOT NULL DEFAULT 'Asia/Shanghai',
    day_start_ms INTEGER NOT NULL,
    duration_ms INTEGER NOT NULL,
    media_rel_path TEXT NOT NULL,
    manifest_rel_path TEXT NOT NULL,
    cues_rel_path TEXT NOT NULL,
    etag TEXT NOT NULL,
    published_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS published_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    service_date TEXT NOT NULL,
    revision TEXT NOT NULL,
    mode TEXT NOT NULL,
    media_rel_path TEXT NOT NULL,
    manifest_rel_path TEXT NOT NULL,
    cues_rel_path TEXT NOT NULL,
    etag TEXT NOT NULL,
    duration_ms INTEGER NOT NULL,
    day_start_ms INTEGER NOT NULL,
    timezone TEXT NOT NULL,
    published_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS jobs (
    job_id TEXT PRIMARY KEY,
    service_date TEXT NOT NULL,
    revision TEXT NOT NULL,
    step TEXT NOT NULL,
    input_hash TEXT NOT NULL,
    status TEXT NOT NULL,
    lease_owner TEXT,
    lease_until TEXT,
    lease_epoch INTEGER NOT NULL DEFAULT 0,
    heartbeat_at TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    error_message TEXT,
    result_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(service_date, revision, step, input_hash)
);

CREATE TABLE IF NOT EXISTS play_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    track_id TEXT NOT NULL,
    recording_key TEXT NOT NULL,
    work_key TEXT NOT NULL,
    artist TEXT NOT NULL,
    service_date TEXT NOT NULL,
    played_at_ms INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_plan_events_day_rev ON plan_events(service_date, revision, seq);
CREATE INDEX IF NOT EXISTS idx_plan_lines_day_rev ON plan_lines(service_date, revision, event_id, seq);
CREATE INDEX IF NOT EXISTS idx_play_history_time ON play_history(played_at_ms);
"""


def connect_db(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=10.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA busy_timeout=5000;")
    conn.execute("PRAGMA foreign_keys=ON;")
    return conn


def _ensure_column(conn: sqlite3.Connection, table: str, col: str, ddl: str) -> None:
    cols = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    if col not in cols:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")


def init_db(db_path: Path) -> None:
    conn = connect_db(db_path)
    try:
        conn.executescript(SCHEMA_SQL)
        _ensure_column(conn, "plan_events", "budget_json", "TEXT NOT NULL DEFAULT '{}'")
        _ensure_column(conn, "calendar_facts", "region", "TEXT NOT NULL DEFAULT 'global'")
        _ensure_column(conn, "calendar_facts", "fact_tier", "TEXT NOT NULL DEFAULT 'station_calendar'")
        _ensure_column(conn, "calendar_facts", "character_relations", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "jobs", "lease_epoch", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(conn, "voice_takes", "purpose", "TEXT NOT NULL DEFAULT 'preview'")
        _ensure_column(conn, "voice_takes", "approved_at", "TEXT")
        _ensure_column(conn, "voice_takes", "approved_by", "TEXT")
        conn.commit()
    finally:
        conn.close()


@contextmanager
def db_session(db_path: Path) -> Iterator[sqlite3.Connection]:
    conn = connect_db(db_path)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
