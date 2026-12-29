from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from server.app import create_app
from server.config import RadioConfig
from server.mixer import build_demo_90s_broadcast
from server.scanner import scan_music_library
from server.synth_test_audio import ensure_demo_source_assets


def _make_test_config(tmp_path: Path) -> RadioConfig:
    return RadioConfig(
        channel_id="CH0713",
        timezone="Asia/Shanghai",
        music_dir=tmp_path / "music",
        state_dir=tmp_path / "state",
        work_dir=tmp_path / "work",
        broadcast_dir=tmp_path / "broadcast",
        exchange_dir=tmp_path / "exchange",
        static_dist_dir=tmp_path / "dist",
    )


def test_stage_a_vertical_slice_scan_mix_range_and_sync(tmp_path: Path):
    cfg = _make_test_config(tmp_path)
    cfg.ensure_dirs()

    # Before publishing: /healthz is 200, /readyz is 503, /api/v1/now is offline
    # 2026-12-29 17:36:00 Asia/Shanghai
    fixed_clock = {"ms": 1_798_536_960_000}
    app = create_app(cfg, clock_fn=lambda: fixed_clock["ms"])
    client = TestClient(app)

    assert client.get("/healthz").status_code == 200
    assert client.get("/readyz").status_code == 503
    assert client.get("/api/v1/now").json()["mode"] == "offline"

    # 1. Generate synthetic test music into isolated work/fixtures (never writing to /music:ro) & scan
    assets = ensure_demo_source_assets(None, cfg.work_dir)
    scan_summary = scan_music_library(assets["fixtures_dir"], cfg.db_path)
    assert scan_summary.scanned == 5
    assert scan_summary.playable == 5
    assert scan_summary.unplayable == 0

    # 2. Mix 90s real-audio M4A with audible ducking & loudnorm
    mix = build_demo_90s_broadcast(cfg, service_date="2026-12-29", revision="r001-test")
    assert mix.media_path.is_file()
    assert 89_500 <= mix.duration_ms <= 90_600
    assert mix.ducking_delta_db >= 9.0, f"Expected audible ducking >= 9dB, got {mix.ducking_delta_db}"
    if mix.loudness_lufs is not None:
        assert -18.5 <= mix.loudness_lufs <= -13.5
    if mix.true_peak_dbtp is not None:
        assert mix.true_peak_dbtp <= -0.8

    # 3. /readyz is now 200
    ready = client.get("/readyz")
    assert ready.status_code == 200
    assert ready.json()["ready"] is True

    # 4. Two clients querying /api/v1/now at the same wall-clock ms align identically
    r_a = client.get("/api/v1/now")
    r_b = client.get("/api/v1/now")
    assert r_a.status_code == 200
    assert "no-store" in r_a.headers.get("cache-control", "")
    data_a = r_a.json()
    data_b = r_b.json()
    assert data_a["mode"] == "live"
    assert data_a["mediaUrl"] == "/media/2026-12-29/r001-test/day.m4a"
    target_a = data_a["serverNowMs"] - data_a["dayStartMs"]
    target_b = data_b["serverNowMs"] - data_b["dayStartMs"]
    assert target_a == target_b

    # 5. Anti-spoiler whitelist projection at t=0ms (inside M03, before L03/P01/B01)
    # Force clock to exact start of cycle (offset = 0)
    fixed_clock["ms"] = data_a["dayStartMs"]
    sched = client.get("/api/v1/schedule").json()
    items_by_id = {item["id"]: item for item in sched["items"]}
    assert "directorNote" not in items_by_id["ev-b01"]
    assert "arrangementNote" not in items_by_id["ev-b01"]
    assert items_by_id["ev-b01"]["teaser"] == "台标 · 即将播出"
    # Future spoken card P01 must NOT leak spokenLines
    assert "spokenLines" not in items_by_id["ev-p01"]

    # Cues at t=0ms must NOT return future lines at 60s
    cues_at_0 = client.get("/api/v1/cues?fromMs=0&toMs=90000").json()["cues"]
    assert all(c["startMs"] <= 5000 for c in cues_at_0)

    # Move clock to t=76800ms (inside B01): P01 is now past so spokenLines are allowed
    fixed_clock["ms"] = data_a["dayStartMs"] + 76_800
    sched_past = client.get("/api/v1/schedule").json()
    p01_past = next(i for i in sched_past["items"] if i["id"] == "ev-p01")
    assert p01_past["status"] == "past"
    assert len(p01_past["spokenLines"]) == 11

    # 6. RFC 9110 Range requests (200 / 206 / 416 / HEAD / If-Range)
    media_url = data_a["mediaUrl"]
    head_res = client.head(media_url)
    assert head_res.status_code == 200
    assert head_res.headers["accept-ranges"] == "bytes"
    assert head_res.headers["content-type"] == "audio/mp4"
    total_bytes = int(head_res.headers["content-length"])
    etag = head_res.headers["etag"]
    assert total_bytes > 50_000

    p206 = client.get(media_url, headers={"Range": "bytes=0-1023"})
    assert p206.status_code == 206
    assert p206.headers["content-range"] == f"bytes 0-1023/{total_bytes}"
    assert len(p206.content) == 1024

    suffix206 = client.get(media_url, headers={"Range": "bytes=-512"})
    assert suffix206.status_code == 206
    assert len(suffix206.content) == 512

    p416 = client.get(media_url, headers={"Range": f"bytes={total_bytes + 100}-"})
    assert p416.status_code == 416
    assert p416.headers["content-range"] == f"bytes */{total_bytes}"

    # If-Range mismatch falls back to full 200
    if_range_miss = client.get(media_url, headers={"Range": "bytes=0-1023", "If-Range": '"stale-etag"'})
    assert if_range_miss.status_code == 200
    assert len(if_range_miss.content) == total_bytes

    # If-Range match honors 206
    if_range_hit = client.get(media_url, headers={"Range": "bytes=0-1023", "If-Range": etag})
    assert if_range_hit.status_code == 206
    assert len(if_range_hit.content) == 1024
