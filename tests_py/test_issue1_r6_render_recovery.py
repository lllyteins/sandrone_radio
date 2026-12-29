from __future__ import annotations

import hashlib
import subprocess
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from server.config import RadioConfig
from server.db import connect_db, init_db
from server.jobs import LeaseLostError, LeaseRenewer, acquire_or_reuse_job
from server.production_mixer import render_plan_streaming_m4a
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


def _seed_validated_short_plan(cfg: RadioConfig, day: str = "2026-12-30", rev: str = "r001") -> None:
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
            VALUES (?, ?, 'Asia/Shanghai', 's', 'h', 'validated', 'default', 0, ?, ?, ?)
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


def test_r6_popen_oserror_and_post_encode_failure_recover_for_retry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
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
    _seed_validated_short_plan(cfg)

    # 1. Inject OSError at subprocess.Popen (exact Issue #1 R6 repro)
    real_popen = subprocess.Popen
    calls = {"encode": 0}

    def fail_first_popen(*args, **kwargs):
        cmd = args[0] if args else kwargs.get("args", [])
        is_encode = isinstance(cmd, (list, tuple)) and "pipe:0" in cmd
        if is_encode:
            calls["encode"] += 1
            if calls["encode"] == 1:
                raise OSError("simulated ffmpeg spawn failure")
        return real_popen(*args, **kwargs)

    monkeypatch.setattr("server.production_mixer.subprocess.Popen", fail_first_popen)
    with pytest.raises(OSError, match="simulated ffmpeg spawn failure"):
        render_plan_streaming_m4a(cfg, "2026-12-30", "r001", allow_short_test=True)

    # Status MUST be rolled back to 'validated' (NOT stuck in 'rendering'!)
    conn = connect_db(cfg.db_path)
    try:
        st = conn.execute("SELECT status FROM day_plans WHERE service_date='2026-12-30'").fetchone()["status"]
        assert st == "validated"
    finally:
        conn.close()

    # 2. Inject failure during post-encode probe_audio -> still recovers to 'validated' & cleans staging
    import server.production_mixer as pm

    real_probe = pm.probe_audio
    monkeypatch.setattr(pm, "probe_audio", lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("probe failed")))
    with pytest.raises(RuntimeError, match="probe failed"):
        render_plan_streaming_m4a(cfg, "2026-12-30", "r001", allow_short_test=True)

    conn = connect_db(cfg.db_path)
    try:
        st2 = conn.execute("SELECT status FROM day_plans WHERE service_date='2026-12-30'").fetchone()["status"]
        assert st2 == "validated"
    finally:
        conn.close()

    # 3. Restore probe_audio -> retry succeeds cleanly and transitions to 'ready'!
    monkeypatch.setattr(pm, "probe_audio", real_probe)
    res = render_plan_streaming_m4a(cfg, "2026-12-30", "r001", allow_short_test=True)
    assert res.media_path.is_file()
    assert calls["encode"] == 3

    conn = connect_db(cfg.db_path)
    try:
        st3 = conn.execute("SELECT status FROM day_plans WHERE service_date='2026-12-30'").fetchone()["status"]
        assert st3 == "ready"
    finally:
        conn.close()

    # 4. Simulate crash AFTER target_dir rename but BEFORE DB commit ('rendering' with complete target_dir)
    conn = connect_db(cfg.db_path)
    try:
        conn.execute("UPDATE day_plans SET status = 'rendering' WHERE service_date = '2026-12-30'")
        conn.commit()
    finally:
        conn.close()

    encode_before = calls["encode"]
    rec_res = render_plan_streaming_m4a(cfg, "2026-12-30", "r001", allow_short_test=True)
    assert rec_res.media_path.is_file()
    # Reconciled existing verified artifact WITHOUT re-running FFmpeg encode!
    assert calls["encode"] == encode_before
    conn = connect_db(cfg.db_path)
    try:
        st4 = conn.execute("SELECT status FROM day_plans WHERE service_date='2026-12-30'").fetchone()["status"]
        assert st4 == "ready"
    finally:
        conn.close()


def test_r6_background_lease_renewer_and_stale_worker_fencing(tmp_path: Path) -> None:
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
    _seed_validated_short_plan(cfg)

    # 1. Background LeaseRenewer periodically refreshes lease_until
    job_a = acquire_or_reuse_job(cfg.db_path, "2026-12-30", "r001", "render", "h1", lease_owner="worker-A", lease_seconds=60)
    with LeaseRenewer(cfg.db_path, job_a, lease_seconds=60, interval_sec=0.05) as ren:
        time.sleep(0.18)
    assert ren.renew_count >= 1
    assert ren.lease_lost_error is None

    # 2. Simulate lease takeover by worker-B -> stale worker-A is fenced from committing or rolling back!
    conn = connect_db(cfg.db_path)
    try:
        conn.execute("UPDATE jobs SET lease_until = '2000-01-01T00:00:00+00:00' WHERE job_id = ?", (job_a.job_id,))
        conn.commit()
    finally:
        conn.close()

    job_b = acquire_or_reuse_job(cfg.db_path, "2026-12-30", "r001", "render", "h1", lease_owner="worker-B", lease_seconds=600)
    assert job_b.lease_epoch == job_a.lease_epoch + 1

    # Stale worker-A must fail with LeaseLostError and NOT write target_dir or alter DB status
    with pytest.raises(LeaseLostError):
        render_plan_streaming_m4a(cfg, "2026-12-30", "r001", lease_job=job_a, allow_short_test=True)

    assert not (cfg.broadcast_dir / "2026-12-30" / "r001").exists()
    conn = connect_db(cfg.db_path)
    try:
        st = conn.execute("SELECT status FROM day_plans WHERE service_date='2026-12-30'").fetchone()["status"]
        assert st == "validated"
    finally:
        conn.close()
