from __future__ import annotations

import hashlib
import subprocess
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from server.config import RadioConfig
from server.db import connect_db, init_db
from server.jobs import LeaseLostError, acquire_or_reuse_job, heartbeat_job, verify_job_lease
from server.production_mixer import publish_revision, render_plan_streaming_m4a
from server.scheduler import SAMPLE_RATE_48K
from server.worker import worker_tick


def _make_wav(path: Path, freq: int = 440, dur: float = 4.0) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error", "-f", "lavfi",
            "-i", f"sine=frequency={freq}:sample_rate=48000:duration={dur}",
            "-ac", "2", "-c:a", "pcm_s16le", str(path),
        ],
        check=True,
    )
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _seed_4s_plan(cfg: RadioConfig, day: str = "2026-12-30", rev: str = "r001") -> None:
    cfg.ensure_dirs()
    init_db(cfg.db_path)
    sha = _make_wav(cfg.music_dir / "t1.wav", 440, 4.0)
    now = "2026-12-29T00:00:00Z"
    conn = connect_db(cfg.db_path)
    try:
        conn.execute(
            """
            INSERT INTO tracks (id, recording_key, work_key, rel_path, content_hash, bytes, mtime_ns,
                duration_samples_48k, title, artist, playable, updated_at)
            VALUES ('t1', 'rk1', 'wk1', 't1.wav', ?, 1000, 1, ?, 'T1', 'A', 1, ?)
            """,
            (sha, 4 * SAMPLE_RATE_48K, now),
        )
        conn.execute(
            """
            INSERT INTO day_plans (service_date, revision, timezone, seed, input_hash, status, pool_id, speech_budget_sec, total_duration_samples_48k, created_at, updated_at)
            VALUES (?, ?, 'Asia/Shanghai', 's', 'ih-4s', 'validated', 'default', 0, ?, ?, ?)
            """,
            (day, rev, 4 * SAMPLE_RATE_48K, now, now),
        )
        conn.execute(
            """
            INSERT INTO plan_events (event_id, service_date, revision, seq, kind, daypart, title, track_id, start_sample, end_sample)
            VALUES ('M-1', ?, ?, 1, 'M', 'evening', 'T1', 't1', 0, ?)
            """,
            (day, rev, 4 * SAMPLE_RATE_48K),
        )
        conn.commit()
    finally:
        conn.close()


def test_w3_2_expired_lease_cannot_resurrect_via_heartbeat(tmp_path: Path) -> None:
    db_path = tmp_path / "lease.sqlite3"
    init_db(db_path)

    job = acquire_or_reuse_job(db_path, "2026-12-30", "r001", "render", "h1", lease_owner="worker-A", lease_seconds=60)
    # Expire lease
    conn = connect_db(db_path)
    try:
        conn.execute("UPDATE jobs SET lease_until = '2000-01-01T00:00:00+00:00' WHERE job_id = ?", (job.job_id,))
        conn.commit()
    finally:
        conn.close()

    with pytest.raises(LeaseLostError):
        verify_job_lease(db_path, job)

    # Heartbeat on an expired lease MUST fail (cannot resurrect epoch 1!)
    with pytest.raises(LeaseLostError):
        heartbeat_job(db_path, job, lease_seconds=300)

    # Only a fresh takeover incrementing to epoch 2 succeeds
    job2 = acquire_or_reuse_job(db_path, "2026-12-30", "r001", "render", "h1", lease_owner="worker-B", lease_seconds=300)
    assert job2.lease_epoch == 2


def test_w3_1_worker_a_loses_lease_at_rename_boundary_and_never_publishes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = RadioConfig(
        channel_id="CH0713",
        timezone="Asia/Shanghai",
        music_dir=tmp_path / "music",
        state_dir=tmp_path / "state",
        work_dir=tmp_path / "work",
        broadcast_dir=tmp_path / "broadcast",
        exchange_dir=tmp_path / "exchange",
        static_dist_dir=tmp_path / "dist",
    )
    _seed_4s_plan(cfg)

    monkeypatch.setattr(
        "server.production_mixer.compute_service_day_bounds",
        lambda _d, _tz="Asia/Shanghai": (1767024000000, 1767024004000, 4 * SAMPLE_RATE_48K),
    )

    # Hook Path.rename: right after staging_dir.rename(target_dir), expire A's lease and let B take over to epoch 2!
    real_rename = Path.rename
    hooked = {"done": False}

    def hijack_after_rename(self: Path, target: Path):
        res = real_rename(self, target)
        if not hooked["done"] and self.name.startswith(".staging-r001"):
            hooked["done"] = True
            conn = connect_db(cfg.db_path)
            try:
                conn.execute("UPDATE jobs SET lease_until = '2000-01-01T00:00:00+00:00' WHERE step = 'render'")
                conn.commit()
            finally:
                conn.close()
            jb = acquire_or_reuse_job(
                cfg.db_path, "2026-12-30", "r001", "render", "2026-12-30-r001", lease_owner="worker-B", lease_seconds=600
            )
            assert jb.lease_epoch == 2
        return res

    monkeypatch.setattr(Path, "rename", hijack_after_rename)

    tz = ZoneInfo("Asia/Shanghai")
    out_a = worker_tick(
        cfg,
        now_local=datetime(2026, 12, 29, 22, 5, tzinfo=tz),
        target_date="2026-12-30",
        revision="r001",
        lease_owner="worker-A",
    )
    assert hooked["done"] is True
    assert any(a.startswith("render_lease_lost:") for a in out_a["actions"])
    # CRITICAL: A MUST stop immediately on lease loss and NEVER proceed to publish in the same tick!
    assert not any(a.startswith("published:") for a in out_a["actions"])

    conn = connect_db(cfg.db_path)
    try:
        pub = conn.execute("SELECT * FROM published_days WHERE service_date = '2026-12-30'").fetchone()
        assert pub is None
        render_job = conn.execute("SELECT lease_owner, lease_epoch, status FROM jobs WHERE step = 'render'").fetchone()
        assert render_job["lease_owner"] == "worker-B"
        assert render_job["lease_epoch"] == 2
        assert render_job["status"] == "running"
    finally:
        conn.close()


def test_w3_1_commit_failure_after_rename_recovers_cleanly_without_immutable_deadlock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = RadioConfig(
        channel_id="CH0713",
        timezone="Asia/Shanghai",
        music_dir=tmp_path / "music",
        state_dir=tmp_path / "state",
        work_dir=tmp_path / "work",
        broadcast_dir=tmp_path / "broadcast",
        exchange_dir=tmp_path / "exchange",
        static_dist_dir=tmp_path / "dist",
    )
    _seed_4s_plan(cfg)

    monkeypatch.setattr(
        "server.production_mixer.compute_service_day_bounds",
        lambda _d, _tz="Asia/Shanghai": (1767024000000, 1767024004000, 4 * SAMPLE_RATE_48K),
    )

    # Inject a one-shot failure right when committing status='ready' AFTER staging_dir.rename(target_dir) succeeded!
    import server.production_mixer as pm
    real_db_session = pm.db_session
    injected = {"tripped": False}

    from contextlib import contextmanager

    @contextmanager
    def failing_ready_commit(db_p: Path):
        if (cfg.broadcast_dir / "2026-12-30" / "r001" / "day.m4a").is_file() and not injected["tripped"]:
            injected["tripped"] = True
            raise RuntimeError("simulated DB commit failure right after rename")
        with real_db_session(db_p) as c:
            yield c

    monkeypatch.setattr(pm, "db_session", failing_ready_commit)

    with pytest.raises(RuntimeError, match="simulated DB commit failure right after rename"):
        render_plan_streaming_m4a(cfg, "2026-12-30", "r001")

    # target_dir MUST remain intact and day_plans.status MUST remain 'rendering' (NOT rolled back to 'validated'!)
    assert (cfg.broadcast_dir / "2026-12-30" / "r001" / "day.m4a").is_file()
    conn = connect_db(cfg.db_path)
    try:
        st = conn.execute("SELECT status FROM day_plans WHERE service_date='2026-12-30'").fetchone()["status"]
        assert st == "rendering"
    finally:
        conn.close()

    # Restore db_session -> next worker retry reconciles installed artifact and registers 'ready', then publishes!
    monkeypatch.setattr(pm, "db_session", real_db_session)
    res = render_plan_streaming_m4a(cfg, "2026-12-30", "r001")
    assert res.media_path.is_file()

    conn = connect_db(cfg.db_path)
    try:
        st2 = conn.execute("SELECT status FROM day_plans WHERE service_date='2026-12-30'").fetchone()["status"]
        assert st2 == "ready"
    finally:
        conn.close()

    pub = publish_revision(cfg, "2026-12-30", "r001", strict_production_qc=True)
    assert pub["revision"] == "r001"
