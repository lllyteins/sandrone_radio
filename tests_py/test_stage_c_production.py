from __future__ import annotations

from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from server.app import create_app
from server.config import RadioConfig
from server.deepseek_editor import generate_scripts_for_day_plan
from server.pools import add_all_playable_tracks_to_pool
from server.production_mixer import (
    DiskSpaceError,
    build_and_publish_evergreen,
    check_disk_watermark,
    cleanup_old_revisions,
    publish_revision,
    render_plan_streaming_m4a,
    rollback_service_date,
)
from server.scanner import scan_music_library
from server.scheduler import generate_day_plan
from server.synth_test_audio import generate_test_music_track


def _make_cfg(tmp_path: Path) -> RadioConfig:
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
    cfg.ensure_dirs()
    return cfg


def test_stage_c_streaming_render_publish_rollback_evergreen_and_midnight_rollover(tmp_path: Path):
    cfg = _make_cfg(tmp_path)

    # 1. Disk watermark guard refuses absurdly high requirement cleanly
    with pytest.raises(DiskSpaceError):
        check_disk_watermark(cfg.work_dir, min_free_mb=10_000_000_000)

    # 2. Seed short real audio tracks, scan, pool, plan & script two revisions for 2026-12-29 and one for 2026-12-30
    for i in range(3):
        generate_test_music_track(
            cfg.music_dir / f"short_{i}.wav",
            duration_sec=3.0 + i * 0.5,
            root_hz=260.0 + i * 30,
            tempo_bpm=78,
        )
    scan_music_library(cfg.music_dir, cfg.db_path)
    add_all_playable_tracks_to_pool(cfg.db_path, "default")

    generate_day_plan(cfg.db_path, "CH0713", "2026-12-29", "default", revision="r001", speech_budget_sec=60)
    generate_scripts_for_day_plan(cfg.db_path, "2026-12-29", "r001")

    # Iter 07 gate: truncated max_events_limit MUST be blocked in production tier
    from server.production_mixer import PreflightBlockedError
    with pytest.raises(PreflightBlockedError):
        render_plan_streaming_m4a(cfg, "2026-12-29", "r001", max_events_limit=4)

    # Audition tier cleanly renders truncated preview into work/audition/ (never broadcast/)
    aud = render_plan_streaming_m4a(cfg, "2026-12-29", "r001", max_events_limit=4, broadcast_tier="audition")
    assert aud.media_path.is_file()
    assert aud.duration_ms > 5_000
    assert "audition" in str(aud.media_path)

    # Build verified 48kHz broadcast artifacts for rollover/rollback testing using build_demo_90s_broadcast
    # Note: build_demo_90s_broadcast writes r001 directly into published_days; publishing r002 archives r001 in published_history!
    from server.mixer import build_demo_90s_broadcast
    build_demo_90s_broadcast(cfg, service_date="2026-12-29", revision="r001")
    # Build r002 into broadcast_dir without clobbering published_days before publish_revision archives r001
    import shutil
    r1_dir = cfg.broadcast_dir / "2026-12-29" / "r001"
    r2_dir = cfg.broadcast_dir / "2026-12-29" / "r002"
    shutil.copytree(r1_dir, r2_dir)
    # Update revision inside copied manifest.json & checksums.json cleanly
    import hashlib, json
    mf = json.loads((r2_dir / "manifest.json").read_text(encoding="utf-8"))
    mf["revision"] = "r002"
    (r2_dir / "manifest.json").write_text(json.dumps(mf, ensure_ascii=False, indent=2), encoding="utf-8")
    cs = {}
    for fn in ("day.m4a", "manifest.json", "cues.json"):
        cs[fn] = hashlib.sha256((r2_dir / fn).read_bytes()).hexdigest()
    (r2_dir / "checksums.json").write_text(json.dumps(cs, indent=2), encoding="utf-8")
    publish_revision(cfg, "2026-12-29", "r002", strict_production_qc=False)

    rb = rollback_service_date(cfg, "2026-12-29", strict_production_qc=False)
    assert rb["rolledBackToRevision"] == "r001"

    # Build Day 2 (2026-12-30) and stage an approved undated Evergreen asset bundle
    build_demo_90s_broadcast(cfg, service_date="2026-12-30", revision="r001")
    publish_revision(cfg, "2026-12-30", "r001", strict_production_qc=False)
    ev_src = cfg.resolved_assets_dir / "evergreen"
    ev_src.parent.mkdir(parents=True, exist_ok=True)
    # Prepare an explicit undated evergreen bundle in assets/evergreen (simulating owner-approved asset)
    ev_tmp = build_demo_90s_broadcast(cfg, service_date="evergreen", revision="r001-evergreen", mode="evergreen")
    shutil.copytree(ev_tmp.media_path.parent, ev_src)
    shutil.rmtree(ev_tmp.media_path.parent)
    build_and_publish_evergreen(cfg)

    # 3. Verify UTC+8 midnight rollover: 23:59:55 on 12-29 -> 00:00:05 on 12-30 -> 00:00:05 on 12-31 (evergreen!)
    tz = ZoneInfo("Asia/Shanghai")
    clock = {"ms": int(datetime(2026, 12, 29, 23, 59, 55, tzinfo=tz).timestamp() * 1000)}
    app = create_app(cfg, clock_fn=lambda: clock["ms"])
    client = TestClient(app)

    now_d1 = client.get("/api/v1/now").json()
    assert now_d1["serviceDate"] == "2026-12-29"
    assert now_d1["revision"] == "r001"
    assert now_d1["mode"] == "live"

    # Pre-fetch /api/v1/next-day returns Day 2 metadata without scripts
    nxt = client.get("/api/v1/next-day").json()
    assert nxt["ready"] is True
    assert nxt["serviceDate"] == "2026-12-30"
    assert "events" not in nxt
    assert "cues" not in nxt

    # Cross UTC+8 midnight to 2026-12-30 00:00:05 -> live Day 2
    clock["ms"] = int(datetime(2026, 12, 30, 0, 0, 5, tzinfo=tz).timestamp() * 1000)
    now_d2 = client.get("/api/v1/now").json()
    assert now_d2["serviceDate"] == "2026-12-30"
    assert now_d2["mode"] == "live"

    # Cross UTC+8 midnight to 2026-12-31 00:00:05 (no Day 3 published) -> evergreen fallback!
    clock["ms"] = int(datetime(2026, 12, 31, 0, 0, 5, tzinfo=tz).timestamp() * 1000)
    now_d3 = client.get("/api/v1/now").json()
    assert now_d3["mode"] == "evergreen"
    assert now_d3["serviceDate"] == "evergreen"

    # 4. Retention cleanup: inspect candidates list (not dict keys!), protect rollback history & demo_sandbox,
    #    and verify an obsolete unreferenced formal revision IS listed and deleted on dry_run=False.
    sandbox_dir = cfg.broadcast_dir / "demo_sandbox" / "2026-12-29" / "r001-demo90s"
    sandbox_dir.mkdir(parents=True, exist_ok=True)
    (sandbox_dir / "manifest.json").write_text('{"serviceDate":"2026-12-29","revision":"r001-demo90s"}', encoding="utf-8")

    obsolete_dir = cfg.broadcast_dir / "2026-12-28" / "r999"
    obsolete_dir.mkdir(parents=True, exist_ok=True)
    (obsolete_dir / "manifest.json").write_text('{"serviceDate":"2026-12-28","revision":"r999"}', encoding="utf-8")

    preview = cleanup_old_revisions(cfg, dry_run=True)
    assert "2026-12-29/r001" not in preview["candidates"]  # r001 is live!
    assert "demo_sandbox/2026-12-29" not in preview["candidates"]
    assert "2026-12-29/r002" in preview["candidates"]  # superseded rolled-back revision
    assert "2026-12-28/r999" in preview["candidates"]
    assert preview["removed"] == []

    applied = cleanup_old_revisions(cfg, dry_run=False)
    assert "2026-12-28/r999" in applied["removed"]
    assert "2026-12-29/r002" in applied["removed"]
    assert not obsolete_dir.exists()
    assert sandbox_dir.is_dir()
    assert (cfg.broadcast_dir / "2026-12-29" / "r001" / "day.m4a").is_file()
    assert (cfg.broadcast_dir / "evergreen" / "r001-evergreen" / "day.m4a").is_file()
