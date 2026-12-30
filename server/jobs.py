from __future__ import annotations

import json
import threading
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .db import db_session, init_db


class LeaseLostError(RuntimeError):
    """Raised when a worker attempts to heartbeat, complete, or fail a job whose lease was lost."""


def assert_job_lease_in_conn(conn, job: "JobRecord") -> None:
    """In-transaction fencing assertion: raises LeaseLostError if owner, epoch, or expiry no longer valid."""
    now_iso = datetime.now(timezone.utc).isoformat()
    row = conn.execute(
        """
        SELECT status, lease_owner, lease_epoch, lease_until
        FROM jobs WHERE job_id = ?
        """,
        (job.job_id,),
    ).fetchone()
    if (
        not row
        or row["status"] != "running"
        or row["lease_owner"] != job.lease_owner
        or int(row["lease_epoch"] or 0) != int(job.lease_epoch)
        or (row["lease_until"] is not None and str(row["lease_until"]) <= now_iso)
    ):
        raise LeaseLostError(
            f"Lease lost for job {job.job_id} (owner={job.lease_owner}, epoch={job.lease_epoch})"
        )


def verify_job_lease(db_path: Path, job: "JobRecord") -> None:
    """Read-only fencing verification: raises LeaseLostError if owner, epoch, or expiry no longer matches."""
    with db_session(db_path) as conn:
        assert_job_lease_in_conn(conn, job)


class LeaseRenewer:
    """Background daemon thread that periodically renews a job lease during long-running steps."""

    def __init__(
        self,
        db_path: Path,
        job: "JobRecord",
        lease_seconds: int = 1800,
        interval_sec: float = 30.0,
        on_heartbeat: Any | None = None,
    ) -> None:
        self.db_path = db_path
        self.job = job
        self.lease_seconds = lease_seconds
        self.interval_sec = max(0.05, float(interval_sec))
        self.on_heartbeat = on_heartbeat
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.lease_lost_error: LeaseLostError | None = None
        self.renew_count = 0

    def _run(self) -> None:
        while not self._stop.wait(self.interval_sec):
            try:
                heartbeat_job(self.db_path, self.job, lease_seconds=self.lease_seconds)
                self.renew_count += 1
                if self.on_heartbeat:
                    self.on_heartbeat()
            except LeaseLostError as exc:
                self.lease_lost_error = exc
                self._stop.set()
                break
            except Exception:
                # Transient SQLite contention: retry on next interval
                continue

    def __enter__(self) -> "LeaseRenewer":
        self._thread = threading.Thread(target=self._run, name=f"lease-{self.job.job_id}", daemon=True)
        self._thread.start()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)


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
    lease_owner: str = "worker-local"
    lease_epoch: int = 1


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
    Atomically acquire a fenced leased job keyed by (service_date, revision, step, input_hash).
    - Increments a monotonic `lease_epoch` on every acquisition/takeover.
    - If already 'completed', returns already_completed=True.
    - If currently leased by an active owner whose lease hasn't expired, raises RuntimeError.
    - If failed or lease expired, atomically takes over with conditional UPDATE and new lease_epoch.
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
                    lease_owner=str(existing["lease_owner"] or lease_owner),
                    lease_epoch=int(existing["lease_epoch"] or 0),
                )
            new_attempts = int(existing["attempts"]) + 1
            new_epoch = int(existing["lease_epoch"] or 0) + 1
            cur = conn.execute(
                """
                UPDATE jobs
                SET status = 'running', lease_owner = ?, lease_until = ?, lease_epoch = ?,
                    heartbeat_at = ?, attempts = ?, error_message = NULL, updated_at = ?
                WHERE job_id = ?
                  AND (
                    status != 'running'
                    OR lease_until IS NULL
                    OR lease_until <= ?
                    OR lease_owner = ?
                  )
                """,
                (
                    lease_owner,
                    lease_until_iso,
                    new_epoch,
                    now_iso,
                    new_attempts,
                    now_iso,
                    existing["job_id"],
                    now_iso,
                    lease_owner,
                ),
            )
            if cur.rowcount != 1:
                raise RuntimeError(
                    f"Job {existing['job_id']} is actively leased by {existing['lease_owner']} until {existing['lease_until']}"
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
                lease_owner=lease_owner,
                lease_epoch=new_epoch,
            )

        job_id = f"job-{uuid.uuid4().hex[:12]}"
        conn.execute(
            """
            INSERT INTO jobs (
                job_id, service_date, revision, step, input_hash, status,
                lease_owner, lease_until, lease_epoch, heartbeat_at, attempts, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, 'running', ?, ?, 1, ?, 1, ?, ?)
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
            lease_owner=lease_owner,
            lease_epoch=1,
        )


def _resolve_fencing(
    job_or_id: JobRecord | str,
    lease_owner: str | None,
    lease_epoch: int | None,
) -> tuple[str, str | None, int | None]:
    if isinstance(job_or_id, JobRecord):
        return (
            job_or_id.job_id,
            lease_owner if lease_owner is not None else job_or_id.lease_owner,
            lease_epoch if lease_epoch is not None else job_or_id.lease_epoch,
        )
    return job_or_id, lease_owner, lease_epoch


def heartbeat_job(
    db_path: Path,
    job_id: JobRecord | str,
    lease_seconds: int = 300,
    lease_owner: str | None = None,
    lease_epoch: int | None = None,
) -> None:
    jid, owner, epoch = _resolve_fencing(job_id, lease_owner, lease_epoch)
    now = datetime.now(timezone.utc)
    now_iso = now.isoformat()
    lease_until = (now + timedelta(seconds=lease_seconds)).isoformat()
    with db_session(db_path) as conn:
        if owner is not None and epoch is not None:
            cur = conn.execute(
                """
                UPDATE jobs
                SET heartbeat_at = ?, lease_until = ?, updated_at = ?
                WHERE job_id = ? AND status = 'running' AND lease_owner = ? AND lease_epoch = ?
                  AND (lease_until IS NULL OR lease_until > ?)
                """,
                (now_iso, lease_until, now_iso, jid, owner, epoch, now_iso),
            )
            if cur.rowcount != 1:
                raise LeaseLostError(
                    f"Cannot renew lease for {jid}: lease expired or owned by another owner/epoch (expected {owner}@{epoch})"
                )
        else:
            cur = conn.execute(
                """
                UPDATE jobs
                SET heartbeat_at = ?, lease_until = ?, updated_at = ?
                WHERE job_id = ? AND status = 'running' AND (lease_until IS NULL OR lease_until > ?)
                """,
                (now_iso, lease_until, now_iso, jid, now_iso),
            )
            if cur.rowcount != 1:
                raise LeaseLostError(f"Cannot renew lease for {jid}: lease expired or not running")


def complete_job(
    db_path: Path,
    job_id: JobRecord | str,
    result: dict[str, Any] | None = None,
    lease_owner: str | None = None,
    lease_epoch: int | None = None,
) -> None:
    """
    Conditionally mark a job completed ONLY if the caller still holds an active, matching lease.
    Stale owners or expired leases are strictly rejected with LeaseLostError!
    """
    jid, owner, epoch = _resolve_fencing(job_id, lease_owner, lease_epoch)
    now_iso = datetime.now(timezone.utc).isoformat()
    with db_session(db_path) as conn:
        if owner is not None and epoch is not None:
            cur = conn.execute(
                """
                UPDATE jobs
                SET status = 'completed', lease_until = NULL, result_json = ?, updated_at = ?
                WHERE job_id = ? AND status = 'running' AND lease_owner = ? AND lease_epoch = ?
                  AND (lease_until IS NULL OR lease_until > ?)
                """,
                (json.dumps(result or {}, ensure_ascii=False), now_iso, jid, owner, epoch, now_iso),
            )
        else:
            # Even legacy callers passing only job_id cannot complete a job whose lease was stolen (epoch > 1)
            # or already expired!
            cur = conn.execute(
                """
                UPDATE jobs
                SET status = 'completed', lease_until = NULL, result_json = ?, updated_at = ?
                WHERE job_id = ? AND status = 'running' AND lease_epoch = 1
                  AND (lease_until IS NULL OR lease_until > ?)
                """,
                (json.dumps(result or {}, ensure_ascii=False), now_iso, jid, now_iso),
            )
        if cur.rowcount != 1:
            raise LeaseLostError(
                f"Refused stale completion for job {jid}: lease was lost, expired, or superseded"
            )


def fail_job(
    db_path: Path,
    job_id: JobRecord | str,
    error_message: str,
    lease_owner: str | None = None,
    lease_epoch: int | None = None,
) -> None:
    jid, owner, epoch = _resolve_fencing(job_id, lease_owner, lease_epoch)
    now_iso = datetime.now(timezone.utc).isoformat()
    with db_session(db_path) as conn:
        if owner is not None and epoch is not None:
            cur = conn.execute(
                """
                UPDATE jobs
                SET status = 'failed', lease_until = NULL, error_message = ?, updated_at = ?
                WHERE job_id = ? AND status = 'running' AND lease_owner = ? AND lease_epoch = ?
                  AND (lease_until IS NULL OR lease_until > ?)
                """,
                (error_message[:500], now_iso, jid, owner, epoch, now_iso),
            )
        else:
            cur = conn.execute(
                """
                UPDATE jobs
                SET status = 'failed', lease_until = NULL, error_message = ?, updated_at = ?
                WHERE job_id = ? AND status = 'running' AND lease_epoch = 1
                  AND (lease_until IS NULL OR lease_until > ?)
                """,
                (error_message[:500], now_iso, jid, now_iso),
            )
        if cur.rowcount != 1:
            raise LeaseLostError(f"Refused stale fail_job for {jid}: lease was lost, expired, or superseded")
