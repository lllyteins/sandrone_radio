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
    pause_after_ms INTEGER NOT NULL DEFAULT 320,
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

CREATE TABLE IF NOT EXISTS schema_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS scan_runs (
    scan_run_id TEXT PRIMARY KEY,
    root_id TEXT NOT NULL,
    root_path TEXT NOT NULL,
    status TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    discovered_count INTEGER NOT NULL DEFAULT 0,
    unique_recordings INTEGER NOT NULL DEFAULT 0,
    new_recordings INTEGER NOT NULL DEFAULT 0,
    duplicate_files INTEGER NOT NULL DEFAULT 0,
    moved_files INTEGER NOT NULL DEFAULT 0,
    replaced_files INTEGER NOT NULL DEFAULT 0,
    corrupt_files INTEGER NOT NULL DEFAULT 0,
    conflict_files INTEGER NOT NULL DEFAULT 0,
    skipped_unstable INTEGER NOT NULL DEFAULT 0,
    error_reason TEXT,
    summary_json TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS library_snapshots (
    snapshot_id TEXT PRIMARY KEY,
    scan_run_id TEXT NOT NULL,
    root_id TEXT NOT NULL,
    is_active INTEGER NOT NULL DEFAULT 0,
    track_count INTEGER NOT NULL DEFAULT 0,
    unique_recordings INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS recording_versions (
    id TEXT PRIMARY KEY,
    content_sha TEXT NOT NULL UNIQUE,
    work_key TEXT NOT NULL,
    title TEXT NOT NULL,
    artist TEXT NOT NULL,
    album_artist TEXT NOT NULL DEFAULT '',
    album TEXT NOT NULL DEFAULT '',
    disc_text TEXT NOT NULL DEFAULT '',
    track_number TEXT NOT NULL DEFAULT '',
    composer TEXT NOT NULL DEFAULT '',
    release_date TEXT NOT NULL DEFAULT '',
    genre TEXT NOT NULL DEFAULT '',
    isrc TEXT NOT NULL DEFAULT '',
    version_tag TEXT NOT NULL DEFAULT '',
    codec TEXT NOT NULL DEFAULT '',
    sample_rate INTEGER NOT NULL DEFAULT 48000,
    channels INTEGER NOT NULL DEFAULT 2,
    bitrate INTEGER NOT NULL DEFAULT 0,
    has_embedded_cover INTEGER NOT NULL DEFAULT 0,
    duration_samples_48k INTEGER NOT NULL DEFAULT 0,
    loudness_lufs REAL,
    true_peak_dbtp REAL,
    lra_lu REAL,
    source_tags_json TEXT NOT NULL DEFAULT '{}',
    lrc_credits_json TEXT NOT NULL DEFAULT '{}',
    lrc_vocal_conflict INTEGER NOT NULL DEFAULT 0,
    analysis_version TEXT NOT NULL DEFAULT 'v1',
    local_availability TEXT NOT NULL DEFAULT 'available',
    match_state TEXT NOT NULL DEFAULT 'unmatched',
    owner_approval TEXT NOT NULL DEFAULT 'pending',
    analysis_state TEXT NOT NULL DEFAULT 'ready',
    playout_eligibility TEXT NOT NULL DEFAULT 'blocked',
    intro_safe_ms INTEGER NOT NULL DEFAULT 0,
    first_vocal_ms INTEGER,
    first_vocal_confirmed INTEGER NOT NULL DEFAULT 0,
    reason_codes_json TEXT NOT NULL DEFAULT '[]',
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS source_files (
    id TEXT PRIMARY KEY,
    root_id TEXT NOT NULL,
    rel_path TEXT NOT NULL,
    size_bytes INTEGER NOT NULL,
    mtime_ns INTEGER NOT NULL,
    file_sha TEXT,
    availability TEXT NOT NULL DEFAULT 'available',
    recording_version_id TEXT,
    lrc_rel_path TEXT,
    lrc_sha TEXT,
    reason TEXT,
    updated_at TEXT NOT NULL,
    UNIQUE(root_id, rel_path)
);

CREATE TABLE IF NOT EXISTS external_matches (
    id TEXT PRIMARY KEY,
    recording_version_id TEXT NOT NULL,
    provider TEXT NOT NULL DEFAULT 'ncm',
    external_song_id TEXT NOT NULL,
    external_original_id TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL,
    artists_json TEXT NOT NULL DEFAULT '[]',
    album_id TEXT NOT NULL DEFAULT '',
    album_title TEXT NOT NULL DEFAULT '',
    duration_ms INTEGER NOT NULL DEFAULT 0,
    visible INTEGER,
    play_flag INTEGER,
    confidence REAL NOT NULL DEFAULT 0.0,
    state TEXT NOT NULL DEFAULT 'needs_review',
    reasons_json TEXT NOT NULL DEFAULT '[]',
    metadata_json TEXT NOT NULL DEFAULT '{}',
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS fact_records (
    fact_id TEXT PRIMARY KEY,
    scope_kind TEXT NOT NULL,
    scope_id TEXT NOT NULL,
    field_name TEXT NOT NULL,
    value TEXT NOT NULL,
    source TEXT NOT NULL,
    observed_at TEXT NOT NULL,
    confidence REAL NOT NULL DEFAULT 1.0,
    review_state TEXT NOT NULL DEFAULT 'approved',
    valid_from TEXT NOT NULL DEFAULT '1970-01-01',
    valid_to TEXT NOT NULL DEFAULT '2999-12-31',
    evidence_ref TEXT NOT NULL DEFAULT '',
    conflict_note TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS owner_overrides (
    id TEXT PRIMARY KEY,
    recording_version_id TEXT NOT NULL,
    field_name TEXT NOT NULL,
    value_json TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS event_music_links (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    service_date TEXT NOT NULL,
    revision TEXT NOT NULL,
    speech_event_id TEXT NOT NULL,
    music_event_id TEXT NOT NULL,
    role TEXT NOT NULL,
    position INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS line_fact_refs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    line_id TEXT NOT NULL,
    fact_version_id TEXT NOT NULL,
    target_music_event_id TEXT,
    scope_kind TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tts_review_wavs (
    cache_key TEXT PRIMARY KEY,
    wav_sha TEXT NOT NULL,
    run TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tts_reviews (
    run TEXT PRIMARY KEY,
    service_date TEXT,
    revision TEXT,
    review_sha TEXT,
    reviewer TEXT,
    approved_at TEXT,
    rights_id TEXT
);

CREATE TABLE IF NOT EXISTS tts_review_revocations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run TEXT NOT NULL,
    revoked_at TEXT NOT NULL,
    revoked_by TEXT NOT NULL,
    reason TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS music_beds (
    bed_id TEXT PRIMARY KEY,
    rel_path TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    duration_samples_48k INTEGER NOT NULL,
    loop_start_sample INTEGER NOT NULL DEFAULT 0,
    loop_end_sample INTEGER NOT NULL DEFAULT 0,
    crossfade_ms INTEGER NOT NULL DEFAULT 200,
    is_vocal INTEGER NOT NULL DEFAULT 0,
    approved INTEGER NOT NULL DEFAULT 0,
    allowed_dayparts_json TEXT NOT NULL DEFAULT '[]',
    target_duck_db REAL NOT NULL DEFAULT -16.0,
    version TEXT NOT NULL DEFAULT 'v1',
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_plan_events_day_rev ON plan_events(service_date, revision, seq);
CREATE INDEX IF NOT EXISTS idx_plan_lines_day_rev ON plan_lines(service_date, revision, event_id, seq);
CREATE INDEX IF NOT EXISTS idx_play_history_time ON play_history(played_at_ms);
CREATE INDEX IF NOT EXISTS idx_source_files_rec ON source_files(recording_version_id);
CREATE INDEX IF NOT EXISTS idx_fact_records_scope ON fact_records(scope_kind, scope_id);
CREATE INDEX IF NOT EXISTS idx_event_music_links_speech ON event_music_links(speech_event_id);
CREATE INDEX IF NOT EXISTS idx_event_music_links_music ON event_music_links(music_event_id);
CREATE INDEX IF NOT EXISTS idx_line_fact_refs_line ON line_fact_refs(line_id);
CREATE INDEX IF NOT EXISTS idx_tts_review_wavs_run ON tts_review_wavs(run);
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
        _ensure_column(conn, "plan_events", "recording_version_id", "TEXT")
        _ensure_column(conn, "plan_events", "overlap_outro_ms", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(conn, "tracks", "safe_outro_ms", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(conn, "tracks", "last_vocal_end_ms", "INTEGER")
        _ensure_column(conn, "tracks", "safety_reviewed", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(conn, "tracks", "safety_source", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "tracks", "safety_version", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "pool_members", "safe_outro_ms", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(conn, "pool_members", "safety_reviewed", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(conn, "plan_lines", "pause_after_ms", "INTEGER NOT NULL DEFAULT 320")
        _ensure_column(conn, "day_plans", "library_snapshot_id", "TEXT")
        _ensure_column(conn, "day_plans", "pool_snapshot_id", "TEXT")
        _ensure_column(conn, "day_plans", "facts_version", "TEXT")
        _ensure_column(conn, "day_plans", "policy_version", "TEXT NOT NULL DEFAULT 'v2'")
        _ensure_column(conn, "calendar_facts", "region", "TEXT NOT NULL DEFAULT 'global'")
        _ensure_column(conn, "calendar_facts", "fact_tier", "TEXT NOT NULL DEFAULT 'station_calendar'")
        _ensure_column(conn, "calendar_facts", "character_relations", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "jobs", "lease_epoch", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(conn, "voice_takes", "purpose", "TEXT NOT NULL DEFAULT 'preview'")
        _ensure_column(conn, "voice_takes", "approved_at", "TEXT")
        _ensure_column(conn, "voice_takes", "approved_by", "TEXT")
        conn.execute(
            "INSERT OR REPLACE INTO schema_meta (key, value) VALUES ('schema_version', '3')"
        )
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
