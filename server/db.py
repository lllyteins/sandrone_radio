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

CREATE TABLE IF NOT EXISTS jobs (
    job_id TEXT PRIMARY KEY,
    service_date TEXT NOT NULL,
    revision TEXT NOT NULL,
    step TEXT NOT NULL,
    input_hash TEXT NOT NULL,
    status TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    error_message TEXT,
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
"""


def connect_db(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=10.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA busy_timeout=5000;")
    conn.execute("PRAGMA foreign_keys=ON;")
    return conn


def init_db(db_path: Path) -> None:
    conn = connect_db(db_path)
    try:
        conn.executescript(SCHEMA_SQL)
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
