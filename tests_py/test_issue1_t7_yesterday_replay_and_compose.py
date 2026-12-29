from __future__ import annotations

import hashlib
import json
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml
from fastapi.testclient import TestClient

from server.app import create_app
from server.config import RadioConfig
from server.db import connect_db, init_db


def _seed_published_day(cfg: RadioConfig, service_date: str, revision: str, mode: str = "live") -> None:
    rev_dir = cfg.broadcast_dir / service_date / revision
    rev_dir.mkdir(parents=True, exist_ok=True)
    media_bytes = b"FAKE-M4A-DATA" * 64
    (rev_dir / "day.m4a").write_bytes(media_bytes)
    manifest = {
        "channelId": "CH0713",
        "serviceDate": service_date,
        "revision": revision,
        "mode": mode,
        "durationMs": 60000,
        "dayStartMs": 1766937600000,
        "events": [
            {
                "id": f"ev-{service_date}-1",
                "kind": "M",
                "title": f"Song {service_date}",
                "subtitle": "Artist",
                "stationTime": "00:00:00",
                "startMs": 0,
                "endMs": 60000,
                "credit": "Artist",
                "teaser": None,
                "isSpecial": False,
                "spokenLines": [],
            }
        ],
    }
    cues = {
        "serviceDate": service_date,
        "revision": revision,
        "durationMs": 60000,
        "cues": [
            {
                "id": f"cue-{service_date}-1",
                "eventId": f"ev-{service_date}-1",
                "startMs": 1000,
                "spokenEndMs": 4000,
                "hideMs": 4500,
                "text": f"台词 {service_date}",
            }
        ],
    }
    (rev_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    (rev_dir / "cues.json").write_text(json.dumps(cues, ensure_ascii=False), encoding="utf-8")

    conn = connect_db(cfg.db_path)
    try:
        conn.execute(
            """
            INSERT OR REPLACE INTO published_days (
                service_date, revision, mode, timezone, day_start_ms, duration_ms,
                media_rel_path, manifest_rel_path, cues_rel_path, etag, published_at
            ) VALUES (?, ?, ?, 'Asia/Shanghai', 1766937600000, 60000, ?, ?, ?, ?, '2026-12-29T00:00:00Z')
            """,
            (
                service_date,
                revision,
                mode,
                f"{service_date}/{revision}/day.m4a",
                f"{service_date}/{revision}/manifest.json",
                f"{service_date}/{revision}/cues.json",
                f'"{hashlib.sha256(media_bytes).hexdigest()[:16]}"',
            ),
        )
        conn.commit()
    finally:
        conn.close()


def test_t7_yesterday_replay_schedule_and_cues_work_when_today_is_offline_or_evergreen(tmp_path: Path) -> None:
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
    init_db(cfg.db_path)

    # Yesterday (2026-12-29) is published, today (2026-12-30) is NOT published (offline!)
    _seed_published_day(cfg, "2026-12-29", "r001", mode="live")
    tz = ZoneInfo("Asia/Shanghai")
    today_ms = int(datetime(2026, 12, 30, 10, 0, tzinfo=tz).timestamp() * 1000)
    client = TestClient(create_app(cfg, clock_fn=lambda: today_ms))

    # /api/v1/now is honestly offline
    assert client.get("/api/v1/now").json()["mode"] == "offline"

    # Pinned yesterday replay still serves schedule & full cues!
    sched = client.get("/api/v1/schedule?day=2026-12-29&rev=r001")
    assert sched.status_code == 200
    assert sched.json()["items"][0]["status"] == "past"

    cues = client.get("/api/v1/cues?day=2026-12-29&rev=r001&fromMs=0&toMs=60000")
    assert cues.status_code == 200
    assert len(cues.json()["cues"]) == 1

    # Now add evergreen for today -> /api/v1/now returns evergreen, and yesterday replay STILL works cleanly!
    _seed_published_day(cfg, "evergreen", "r001-evergreen", mode="evergreen")
    assert client.get("/api/v1/now").json()["mode"] == "evergreen"
    sched2 = client.get("/api/v1/schedule?day=2026-12-29&rev=r001")
    assert sched2.status_code == 200
    assert sched2.json()["items"][0]["status"] == "past"
    cues2 = client.get("/api/v1/cues?day=2026-12-29&rev=r001&fromMs=0&toMs=60000")
    assert cues2.status_code == 200
    assert len(cues2.json()["cues"]) == 1


def test_t7_docker_compose_cold_start_worker_profile_assets_and_sidecars() -> None:
    compose = yaml.safe_load(Path("docker-compose.yml").read_text(encoding="utf-8"))
    svcs = compose["services"]

    # radio-web starts by default without profiles
    assert "profiles" not in svcs["radio-web"]

    # radio-worker is opt-in via 'worker' profile, mounts /assets:ro, passes strict capacity
    worker = svcs["radio-worker"]
    assert "worker" in worker["profiles"]
    assert worker["environment"]["RADIO_ASSETS_DIR"] == "/assets"
    assert "RADIO_WORKER_STRICT_CAPACITY" in worker["environment"]
    assert any(":/assets:ro" in v for v in worker["volumes"])

    # Optional isolated sidecars for owner login (ncm-cli & tts-runner)
    assert "ncm" in svcs["ncm-cli"]["profiles"]
    assert "tts" in svcs["tts-runner"]["profiles"]
