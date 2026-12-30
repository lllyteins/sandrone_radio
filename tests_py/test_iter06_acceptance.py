from __future__ import annotations

import json
import os
import shutil
import zipfile
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from server.app import create_app
from server.calendar_facts import import_calendar_facts, seed_offline_calendar_facts
from server.config import RadioConfig
from server.db import connect_db, db_session
from server.deepseek_editor import generate_scripts_for_day_plan
from server.mixer import build_demo_90s_broadcast
from server.pools import add_all_playable_tracks_to_pool, import_pool_metadata
from server.production_mixer import render_plan_streaming_m4a
from server.scanner import scan_music_library
from server.scheduler import (
    SAMPLE_RATE_48K,
    UnschedulableDaypartError,
    daypart_for_minute,
    generate_day_plan,
)
from server.synth_test_audio import (
    ensure_demo_source_assets,
    ensure_three_track_fixture_library,
    generate_voice_cadence_clip,
)
from server.tts_exchange import export_tts_packages, import_tts_zip


def _make_cfg(tmp_path: Path) -> RadioConfig:
    cfg = RadioConfig(
        channel_id="CH0713",
        timezone="Asia/Shanghai",
        music_dir=tmp_path / "music_ro",
        state_dir=tmp_path / "state",
        work_dir=tmp_path / "work",
        broadcast_dir=tmp_path / "broadcast",
        exchange_dir=tmp_path / "exchange",
        static_dist_dir=tmp_path / "dist",
    )
    cfg.music_dir.mkdir(parents=True, exist_ok=True)
    cfg.ensure_dirs()
    return cfg


def test_iter06_readonly_music_boundary_and_scanner_duplicates_rename_restore(tmp_path: Path):
    cfg = _make_cfg(tmp_path)
    # Lock music_dir strictly read-only (0555) and verify ensure_demo_source_assets NEVER writes into it!
    os.chmod(cfg.music_dir, 0o555)
    try:
        assets = ensure_demo_source_assets(cfg.music_dir, cfg.work_dir)
        assert list(cfg.music_dir.iterdir()) == []
        assert assets["fixtures_dir"] == cfg.work_dir / "fixtures"
    finally:
        os.chmod(cfg.music_dir, 0o755)

    # Test 3-track fixture library + duplicate copy + missing-then-restored + default intro_safe_ms == 0
    lib_dir = ensure_three_track_fixture_library(cfg.work_dir)
    dup_path = lib_dir / "01_safe_intro_felt_copy.wav"
    shutil.copy2(lib_dir / "01_safe_intro_felt.wav", dup_path)

    s1 = scan_music_library(lib_dir, cfg.db_path)
    assert s1.scanned == 4
    assert s1.playable == 4

    conn = connect_db(cfg.db_path)
    try:
        rows = conn.execute("SELECT id, rel_path, recording_key, intro_safe_ms FROM tracks ORDER BY rel_path").fetchall()
        assert len(rows) == 4
        # Strict default intro_safe_ms MUST be 0 (not 4000!)
        assert all(r["intro_safe_ms"] == 0 for r in rows)
        # Duplicate files have distinct track IDs but share recording_key
        by_path = {r["rel_path"]: r for r in rows}
        assert by_path["01_safe_intro_felt.wav"]["id"] != by_path["01_safe_intro_felt_copy.wav"]["id"]
        assert by_path["01_safe_intro_felt.wav"]["recording_key"] == by_path["01_safe_intro_felt_copy.wav"]["recording_key"]
    finally:
        conn.close()

    # Delete copy -> marked missing; restore copy -> restored playable=1 without error
    dup_path.unlink()
    s2 = scan_music_library(lib_dir, cfg.db_path)
    assert s2.missing_marked == 1
    shutil.copy2(lib_dir / "01_safe_intro_felt.wav", dup_path)
    s3 = scan_music_library(lib_dir, cfg.db_path)
    assert s3.playable == 4


def test_iter06_strict_daypart_enforcement_never_plays_evening_track_in_morning(tmp_path: Path):
    cfg = _make_cfg(tmp_path)
    lib_dir = ensure_three_track_fixture_library(cfg.work_dir)
    scan_music_library(lib_dir, cfg.db_path)

    # Set ALL 3 tracks strictly to evening-only & is_vocal=1 -> scheduler MUST refuse (NOT schedule in morning!)
    meta = tmp_path / "evening_only.json"
    meta.write_text(
        json.dumps(
            [
                {"rel_path": "01_safe_intro_felt.wav", "allowed_dayparts": ["evening"], "is_vocal": True, "intro_safe_ms": 4000},
                {"rel_path": "02_immediate_lead_vocal.wav", "allowed_dayparts": ["evening"], "is_vocal": True, "intro_safe_ms": 4000},
                {"rel_path": "03_pure_instrumental_waltz.wav", "allowed_dayparts": ["evening"], "is_vocal": True, "intro_safe_ms": 4000},
            ]
        ),
        encoding="utf-8",
    )
    import_pool_metadata(cfg.db_path, "evening-only-pool", meta, preview_only=False)
    with pytest.raises(UnschedulableDaypartError):
        generate_day_plan(cfg.db_path, "CH0713", "2026-12-29", "evening-only-pool", revision="r001")


def test_iter06_system_v2_time_aware_batches_facts_and_preserve_voiced_on_rerun(tmp_path: Path):
    cfg = _make_cfg(tmp_path)
    lib_dir = ensure_three_track_fixture_library(cfg.work_dir)
    scan_music_library(lib_dir, cfg.db_path)
    # Use bundled personal-path-free CSV metadata + offline calendar_facts seed
    sample_csv = Path(__file__).resolve().parent.parent / "docs" / "sample_pool_metadata.csv"
    imp_pool = import_pool_metadata(cfg.db_path, "fixture-pool", sample_csv, preview_only=False)
    assert imp_pool.matched == 3

    # Scale durations in DB for realistic 24h day
    with db_session(cfg.db_path) as conn:
        for idx, r in enumerate(conn.execute("SELECT id FROM tracks ORDER BY rel_path").fetchall()):
            conn.execute("UPDATE tracks SET duration_samples_48k = ? WHERE id = ?", ((210 + idx * 30) * SAMPLE_RATE_48K, r["id"]))

    facts_res = seed_offline_calendar_facts(cfg.db_path)
    assert facts_res.valid >= 5
    assert facts_res.applied is True

    # Verify 7-daypart mapping for 07:13, 12:20, 17:36, 21:50, 23:13
    assert daypart_for_minute(7 * 60 + 13) == "dawn"
    assert daypart_for_minute(12 * 60 + 20) == "noon"
    assert daypart_for_minute(17 * 60 + 36) == "evening"
    assert daypart_for_minute(21 * 60 + 50) == "night"
    assert daypart_for_minute(23 * 60 + 13) == "late_night"

    generate_day_plan(cfg.db_path, "CH0713", "2026-12-29", "fixture-pool", revision="r001", speech_budget_sec=900)

    # Capture every payload sent to provider and assert:
    # 1. No batch ever crosses daypart boundaries
    # 2. All 26 required independent per-slot fields are present
    # 3. avoidOpenings becomes non-empty on subsequent batches
    # 4. Vocal track (02_immediate_lead_vocal.wav) ALWAYS has safeIntroMs == 0
    seen_batches = []

    def inspecting_provider(sys_prompt, payload, retry_fb):
        from server.deepseek_editor import fixture_provider_call

        assert ("你过的是一整天" in sys_prompt or "你在过自己的一天" in sys_prompt)
        dayparts = {s["daypart"] for s in payload["slots"]}
        assert len(dayparts) == 1, f"Batch crossed dayparts: {dayparts}"
        for s in payload["slots"]:
            for key in (
                "slotId", "serviceDate", "timezone", "plannedLocalTime", "localMinute",
                "daypart", "greetingAllowed", "exactTimeAllowed", "toleranceMs", "kind",
                "storyBeat", "activityBefore", "location", "visibleProps", "continuityState",
                "openThreads", "avoidOpenings", "recentlyUsedImages", "safeIntroMs",
                "allowedFactIds", "maxHan", "maxLines", "targetSpeechMs",
            ):
                assert key in s
            if s.get("nextTrack") and "02_immediate_lead_vocal" in s["nextTrack"]["title"]:
                assert s["safeIntroMs"] == 0
        seen_batches.append(payload)
        return fixture_provider_call(sys_prompt, payload, retry_fb)

    rep = generate_scripts_for_day_plan(cfg.db_path, "2026-12-29", "r001", provider_fn=inspecting_provider)
    assert rep.prompt_version in ("system_v2", "system_v3", "system_v4")
    assert rep.total_lines > 10
    assert len(seen_batches) >= 3
    assert any(len(b["avoidOpenings"]) > 0 for b in seen_batches[1:])

    # Mark 1 event's lines as 'voiced' and re-run script -> voiced lines MUST be preserved and budget_json intact!
    conn = connect_db(cfg.db_path)
    try:
        first_line = conn.execute("SELECT event_id, line_id, display_text FROM plan_lines LIMIT 1").fetchone()
        conn.execute("UPDATE plan_lines SET status = 'voiced', take_id = 'tk-keep' WHERE event_id = ?", (first_line["event_id"],))
        conn.commit()
    finally:
        conn.close()

    rep2 = generate_scripts_for_day_plan(cfg.db_path, "2026-12-29", "r001")
    assert rep2.skipped_already_voiced_slots == 1
    conn = connect_db(cfg.db_path)
    try:
        kept = conn.execute("SELECT status, take_id FROM plan_lines WHERE line_id = ?", (first_line["line_id"],)).fetchone()
        assert kept["status"] == "voiced"
        assert kept["take_id"] == "tk-keep"
        ev_budget = conn.execute("SELECT budget_json FROM plan_events WHERE event_id = ?", (first_line["event_id"],)).fetchone()["budget_json"]
        assert "plannedLocalTime" in json.loads(ev_budget)
    finally:
        conn.close()


def test_iter06_immutable_revision_no_future_day_leak_and_strict_tts_bool(tmp_path: Path):
    cfg = _make_cfg(tmp_path)

    # 1. Immutable revision cannot be overwritten in-place
    build_demo_90s_broadcast(cfg, service_date="2026-12-30", revision="r001-tomorrow")
    with pytest.raises(FileExistsError):
        build_demo_90s_broadcast(cfg, service_date="2026-12-30", revision="r001-tomorrow")

    # 2. On 2026-12-29 when only tomorrow (2026-12-30) is pre-published and no evergreen exists:
    # /api/v1/now MUST return offline, NEVER prematurely broadcast tomorrow!
    tz = ZoneInfo("Asia/Shanghai")
    today_ms = int(datetime(2026, 12, 29, 17, 36, 0, tzinfo=tz).timestamp() * 1000)
    app = create_app(cfg, clock_fn=lambda: today_ms)
    client = TestClient(app)
    assert client.get("/api/v1/now").json()["mode"] == "offline"

    # 3. TTS strict boolean check: publishable="false" (string!) must be rejected, and publishable=False must set preview_voiced
    lib_dir = ensure_three_track_fixture_library(cfg.work_dir)
    scan_music_library(lib_dir, cfg.db_path)
    add_all_playable_tracks_to_pool(cfg.db_path, "p")
    with db_session(cfg.db_path) as conn:
        for r in conn.execute("SELECT id FROM tracks").fetchall():
            conn.execute("UPDATE tracks SET duration_samples_48k = ? WHERE id = ?", (240 * SAMPLE_RATE_48K, r["id"]))
    generate_day_plan(cfg.db_path, "CH0713", "2026-12-29", "p", revision="r001", speech_budget_sec=90)
    generate_scripts_for_day_plan(cfg.db_path, "2026-12-29", "r001")
    exp = export_tts_packages(cfg.db_path, cfg.exchange_dir, "2026-12-29", "r001")
    pack = exp.packs[0]
    req = json.loads(pack.request_json_path.read_text(encoding="utf-8"))

    # Build ZIP with string "false" for publishable -> MUST raise ValueError
    bad_bool_zip = cfg.work_dir / "bad_bool.zip"
    cues = []
    with zipfile.ZipFile(bad_bool_zip, "w") as zf:
        for i, line in enumerate(req["lines"]):
            clip = cfg.work_dir / f"c_{i}.wav"
            generate_voice_cadence_clip(clip, 1200)
            fname = f"{i+1:03d}.wav"
            zf.write(clip, arcname=fname)
            cues.append({"id": line["id"], "file": fname, "displayText": line["text"], "ttsText": line["text"], "startMs": i * 1600, "speechEndMs": i * 1600 + 1200, "durationMs": 1200})
        zf.writestr("cues.json", json.dumps({"sampleRate": 24000, "seed": 713, "voice": "sandrone-test-v1", "referenceId": "ref-1", "publishable": "false", "cues": cues}))

    with pytest.raises(ValueError, match="strict boolean"):
        import_tts_zip(cfg.db_path, cfg.exchange_dir, cfg.state_dir, pack.job_id, bad_bool_zip)

    # Real boolean false -> succeeds into preview_voiced (NOT production 'validated'!)
    preview_zip = cfg.work_dir / "preview_false.zip"
    with zipfile.ZipFile(preview_zip, "w") as zf:
        for i, line in enumerate(req["lines"]):
            clip = cfg.work_dir / f"c_{i}.wav"
            fname = f"{i+1:03d}.wav"
            zf.write(clip, arcname=fname)
        zf.writestr("cues.json", json.dumps({"sampleRate": 24000, "seed": 713, "voice": "sandrone-test-v1", "referenceId": "ref-1", "publishable": False, "cues": cues}))

    import_tts_zip(cfg.db_path, cfg.exchange_dir, cfg.state_dir, pack.job_id, preview_zip, require_publishable=False)
    conn = connect_db(cfg.db_path)
    try:
        st = conn.execute("SELECT status FROM day_plans WHERE service_date = '2026-12-29' AND revision = 'r001'").fetchone()["status"]
        assert st == "preview_voiced"
    finally:
        conn.close()
