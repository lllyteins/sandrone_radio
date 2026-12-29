from __future__ import annotations

import json
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .db import db_session, init_db


@dataclass
class JobRecord:
    job_id: str
    service_date: str
    revision: str
    step: str
    input_hash: str
    status: str
    attempts: int
    already_completed: bool


def acquire_or_reuse_job(
    db_path: Path,
    service_date: str,
    revision: str,
    step: str,
    input_hash: str,
    lease_owner: str = "worker-local",
    lease_seconds: int = 300,
) -> JobRecord:
    """
    Idempotently acquire a leased job keyed by (service_date, revision, step, input_hash).
    - If already 'completed', returns already_completed=True so interrupted pipelines resume
      without re-running completed steps or double-charging script APIs.
    - If currently leased by an active owner whose lease hasn't expired, raises RuntimeError.
    - If failed or lease expired, re-acquires and increments attempts.
    """
    init_db(db_path)
    now = datetime.now(timezone.utc)
    now_iso = now.isoformat()
    lease_until_iso = (now + timedelta(seconds=lease_seconds)).isoformat()

    with db_session(db_path) as conn:
        existing = conn.execute(
            """
            SELECT * FROM jobs
            WHERE service_date = ? AND revision = ? AND step = ? AND input_hash = ?
            """,
            (service_date, revision, step, input_hash),
        ).fetchone()

        if existing:
            if existing["status"] == "completed":
                return JobRecord(
                    job_id=existing["job_id"],
                    service_date=service_date,
                    revision=revision,
                    step=step,
                    input_hash=input_hash,
                    status="completed",
                    attempts=int(existing["attempts"]),
                    already_completed=True,
                )
            if existing["status"] == "running" and existing["lease_until"]:
                if existing["lease_until"] > now_iso and existing["lease_owner"] != lease_owner:
                    raise RuntimeError(
                        f"Job {existing['job_id']} is actively leased by {existing['lease_owner']} until {existing['lease_until']}"
                    )
            new_attempts = int(existing["attempts"]) + 1
            conn.execute(
                """
                UPDATE jobs
                SET status = 'running', lease_owner = ?, lease_until = ?, heartbeat_at = ?,
                    attempts = ?, error_message = NULL, updated_at = ?
                WHERE job_id = ?
                """,
                (lease_owner, lease_until_iso, now_iso, new_attempts, now_iso, existing["job_id"]),
            )
            return JobRecord(
                job_id=existing["job_id"],
                service_date=service_date,
                revision=revision,
                step=step,
                input_hash=input_hash,
                status="running",
                attempts=new_attempts,
                already_completed=False,
            )

        job_id = f"job-{uuid.uuid4().hex[:12]}"
        conn.execute(
            """
            INSERT INTO jobs (
                job_id, service_date, revision, step, input_hash, status,
                lease_owner, lease_until, heartbeat_at, attempts, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, 'running', ?, ?, ?, 1, ?, ?)
            """,
            (
                job_id,
                service_date,
                revision,
                step,
                input_hash,
                lease_owner,
                lease_until_iso,
                now_iso,
                now_iso,
                now_iso,
            ),
        )
        return JobRecord(
            job_id=job_id,
            service_date=service_date,
            revision=revision,
            step=step,
            input_hash=input_hash,
            status="running",
            attempts=1,
            already_completed=False,
        )


def heartbeat_job(db_path: Path, job_id: str, lease_seconds: int = 300) -> None:
    now = datetime.now(timezone.utc)
    lease_until = (now + timedelta(seconds=lease_seconds)).isoformat()
    with db_session(db_path) as conn:
        conn.execute(
            "UPDATE jobs SET heartbeat_at = ?, lease_until = ?, updated_at = ? WHERE job_id = ?",
            (now.isoformat(), lease_until, now.isoformat(), job_id),
        )


def complete_job(db_path: Path, job_id: str, result: dict[str, Any] | None = None) -> None:
    now_iso = datetime.now(timezone.utc).isoformat()
    with db_session(db_path) as conn:
        conn.execute(
            """
            UPDATE jobs
            SET status = 'completed', lease_until = NULL, result_json = ?, updated_at = ?
            WHERE job_id = ?
            """,
            (json.dumps(result or {}, ensure_ascii=False), now_iso, job_id),
        )


def fail_job(db_path: Path, job_id: str, error_message: str) -> None:
    now_iso = datetime.now(timezone.utc).isoformat()
    with db_session(db_path) as conn:
        conn.execute(
            """
            UPDATE jobs
            SET status = 'failed', lease_until = NULL, error_message = ?, updated_at = ?
            WHERE job_id = ?
            """,
            (error_message[:500], now_iso, job_id),
        )
