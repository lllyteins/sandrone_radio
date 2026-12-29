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
    r1 = render_plan_streaming_m4a(cfg, "2026-12-29", "r001", max_events_limit=4)
    assert r1.media_path.is_file()
    assert r1.duration_ms > 5_000

    generate_day_plan(cfg.db_path, "CH0713", "2026-12-29", "default", revision="r002", speech_budget_sec=60)
    generate_scripts_for_day_plan(cfg.db_path, "2026-12-29", "r002")
    r2 = render_plan_streaming_m4a(cfg, "2026-12-29", "r002", max_events_limit=4)
    assert r2.media_path.is_file()

    # Publish r001 -> publish r002 -> rollback restores r001 atomically!
    publish_revision(cfg, "2026-12-29", "r001")
    publish_revision(cfg, "2026-12-29", "r002")
    rb = rollback_service_date(cfg, "2026-12-29")
    assert rb["rolledBackToRevision"] == "r001"

    # Build Day 2 (2026-12-30) and undated Evergreen emergency programme
    generate_day_plan(cfg.db_path, "CH0713", "2026-12-30", "default", revision="r001", speech_budget_sec=60)
    render_plan_streaming_m4a(cfg, "2026-12-30", "r001", max_events_limit=4)
    publish_revision(cfg, "2026-12-30", "r001")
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

    # 4. Retention cleanup removes unreferenced r002 while strictly protecting published r001 & evergreen
    removed = cleanup_old_revisions(cfg)
    assert "2026-12-29/r002" in removed
    assert (cfg.broadcast_dir / "2026-12-29" / "r001" / "day.m4a").is_file()
    assert (cfg.broadcast_dir / "evergreen" / "r001-evergreen" / "day.m4a").is_file()
