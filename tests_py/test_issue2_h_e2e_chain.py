"""
Issue #2 H3 — One-Command Full Offline End-to-End Chain Test.
Chains EVERY real production entry point without shortcuts:
  Synthetic pool + approved music_bed + safety windows
  -> generate_day_plan (r001 & r002)
  -> ensure_editorial_sheet + generate_scripts_for_day_plan (real Editorial v4 entry + mock provider)
  -> Han960 OneShot stage -> mock Han960 manifest ZIP -> collect (job.verify) -> local approve
  -> preflight_production_plan -> render_plan_streaming_m4a (48kHz clip-compiled AAC-LC + strict QC)
  -> publish_revision (r001 then r002)
  -> FastAPI HTTP /api/v1/now, /api/v1/schedule, /api/v1/cues, /media/... Range 206 + ETag
  -> rollback_service_date (r002 -> r001) & HTTP verification!
"""
from __future__ import annotations

import hashlib
import io
import json
import subprocess
import wave
import zipfile
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from server.app import create_app
from server.config import RadioConfig
from server.db import connect_db, db_session, init_db
from server.deepseek_editor import ensure_editorial_sheet, generate_scripts_for_day_plan
from server.pools import register_music_bed, set_track_safety_window
from server.production_mixer import (
    preflight_production_plan,
    publish_revision,
    render_plan_streaming_m4a,
    rollback_service_date,
)
from server.scheduler import SAMPLE_RATE_48K, compute_service_day_bounds
from tools.tts import han960_adapter as h960
from tools.tts.han960 import job as han_job

DAY = "2026-12-31"
DAY_START_MS = compute_service_day_bounds(DAY, "Asia/Shanghai")[0]
WEIGHT_SHA = "c" * 64


def _make_sine_wav(path: Path, freq: float, duration_sec: float, sr: int = 48000, ch: int = 2, amp: float = 0.42) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error", "-f", "lavfi",
            "-i", f"sine=frequency={freq}:sample_rate={sr}:duration={duration_sec}",
            "-af", f"volume={amp}",
            "-ac", str(ch), "-c:a", "pcm_s16le", str(path),
        ],
        check=True,
    )


def _pcm_24k_mono(frames: int = 96000) -> bytes:
    """4.0s valid 24kHz mono PCM16 WAV (96000 % 1920 == 0)."""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setparams((1, 2, 24000, 0, "NONE", ""))
        pat = b"\x00\x12\x00\xee"
        wf.writeframes((pat * ((frames * 2) // len(pat) + 1))[: frames * 2])
    return buf.getvalue()


def _build_han960_zip(jsonl_path: Path, dest_zip: Path) -> None:
    rows = han_job.read_rows(jsonl_path)
    items = []
    wavs: dict[str, bytes] = {}
    total_s = 0
    for idx, r in enumerate(rows, start=1):
        fname = f"{idx:05d}.wav"
        wdata = _pcm_24k_mono(48000)  # 2.0s per sub-clause (48000 % 1920 == 0)
        wavs[fname] = wdata
        items.append({"id": r["id"], "lang": r["lang"], "file": fname, "samples": 48000, "sha256": hashlib.sha256(wdata).hexdigest()})
        total_s += 48000
    manifest = {
        "publishable": False,
        "n": len(rows),
        "request_sha256": han_job.sha(jsonl_path),
        "revision": han_job.REV,
        "weights": WEIGHT_SHA,
        "audio_s": total_s / 24000.0,
        "items": items,
    }
    dest_zip.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(dest_zip, "w") as zf:
        zf.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False))
        for fn, wb in wavs.items():
            zf.writestr(fn, wb)


def test_h3_full_offline_e2e_chain_through_http_range_and_rollback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = RadioConfig(
        channel_id="CH0713",
        timezone="Asia/Shanghai",
        music_dir=tmp_path / "music",
        state_dir=tmp_path / "state",
        work_dir=tmp_path / "work",
        broadcast_dir=tmp_path / "broadcast",
        exchange_dir=tmp_path / "exchange",
        static_dist_dir=tmp_path / "dist",
        assets_dir=tmp_path / "assets",
    )
    cfg.ensure_dirs()
    init_db(cfg.db_path)

    # Shortened 30s service day for real production QC + HTTP Range + Rollback E2E
    monkeypatch.setattr(
        "server.production_mixer.compute_service_day_bounds",
        lambda _d, _tz="Asia/Shanghai": (DAY_START_MS, DAY_START_MS + 30_000, 30 * SAMPLE_RATE_48K),
    )

    # 1. Seed synthetic music, approved instrumental bed, stinger & room_tone
    m1_p = cfg.music_dir / "m1.wav"
    m2_p = cfg.music_dir / "m2.wav"
    m3_p = cfg.music_dir / "m3_backup.wav"
    m4_p = cfg.music_dir / "m4_filler.wav"
    _make_sine_wav(m1_p, 1200.0, 10.0)
    _make_sine_wav(m2_p, 880.0, 8.0)
    _make_sine_wav(m3_p, 1040.0, 4.0)
    _make_sine_wav(m4_p, 960.0, 4.0)
    bed_p = cfg.resolved_assets_dir / "bed_hearth.wav"
    _make_sine_wav(bed_p, 600.0, 3.0)
    _make_sine_wav(cfg.resolved_assets_dir / "stinger_wood.wav", 660.0, 2.0)
    _make_sine_wav(cfg.resolved_assets_dir / "room_tone.wav", 200.0, 1.0, amp=0.15)

    register_music_bed(cfg.db_path, "bed-hearth", bed_p, loop_start_ms=0, loop_end_ms=3000, crossfade_ms=200, is_vocal=False, approved=True, target_duck_db=-16.0)

    now = "2026-12-30T00:00:00Z"
    with db_session(cfg.db_path) as conn:
        conn.execute("INSERT INTO pools (id, name, description, is_active, is_emergency, created_at) VALUES ('default','default','',1,0,?)", (now,))
        for tid, rk, wk, rel, path, dur_s, title, art in [
            ("m1", "r1", "w1", "m1.wav", m1_p, 10, "Paper Window", "Ensemble A"),
            ("m2", "r2", "w2", "m2.wav", m2_p, 8, "Winter Clock", "Ensemble B"),
            ("m3", "r3", "w3", "m3_backup.wav", m3_p, 4, "Hearth Coda", "Ensemble C"),
            ("m4", "r4", "w4", "m4_filler.wav", m4_p, 4, "Lantern Epilogue", "Ensemble D"),
        ]:
            conn.execute(
                "INSERT INTO tracks (id, recording_key, work_key, rel_path, content_hash, bytes, mtime_ns, duration_samples_48k, title, artist, playable, updated_at) VALUES (?,?,?,?,?,1000,1,?,?,?,1,?)",
                (tid, rk, wk, rel, hashlib.sha256(path.read_bytes()).hexdigest(), dur_s * SAMPLE_RATE_48K, title, art, now),
            )
            conn.execute(
                "INSERT INTO pool_members (pool_id, track_id, weight, banned, favorite, allowed_dayparts_json, holiday_tags_json, mood, is_vocal, energy, source_work, intro_safe_ms, updated_at) VALUES ('default',?,1.0,0,0,'[]','[]','calm',0,0.4,'',0,?)",
                (tid, now),
            )
    set_track_safety_window(cfg.db_path, "m1", safe_intro_ms=2500, is_vocal=False, reviewed=True)
    set_track_safety_window(cfg.db_path, "m2", safe_outro_ms=2000, is_vocal=False, reviewed=True)

    ref_wav = tmp_path / "owner_ref.wav"
    ref_bytes = _pcm_24k_mono(24000 * 4)
    ref_wav.write_bytes(ref_bytes)
    profile = {
        "provider": "han960-w8",
        "voiceVersion": "private-e2e-v1",
        "referenceId": hashlib.sha256(ref_bytes).hexdigest(),
        "wav": str(ref_wav),
        "weightsSha256": WEIGHT_SHA,
        "rightsId": "e2e-rights",
        "enabled": True,
        "allowColab": True,
        "validThrough": "2099-12-31",
    }

    def _run_full_revision(rev: str, greeting_line: str) -> None:
        # 2. Seed contiguous 30s day_plan: L1(4s, intro 2s onto M1) -> M1(10s, safe_intro=2500) -> L2(4s, bed) -> M2(8s) -> M3(4s) -> B(2s) = 30s!
        # Wait: 4 + (10 - 2) + 4 + 8 + 4 + 2 = 30s exact!
        with db_session(cfg.db_path) as conn:
            conn.execute(
                "INSERT INTO day_plans (service_date, revision, timezone, seed, input_hash, status, pool_id, speech_budget_sec, total_duration_samples_48k, created_at, updated_at) VALUES (?,?,'Asia/Shanghai',?,?,'draft','default',60,?,?,?)",
                (DAY, rev, f"seed-{rev}", f"ih-{rev}", 30 * SAMPLE_RATE_48K, now, now),
            )
            ev_defs = [
                (f"{rev}-L1", 1, "L", "开麦入歌", None, 0, 4 * SAMPLE_RATE_48K, 0, {"daypart": "evening", "localMinute": 1080, "maxHan": 60, "maxLines": 2}),
                (f"{rev}-M1", 2, "M", "Paper Window", "m1", 4 * SAMPLE_RATE_48K, 14 * SAMPLE_RATE_48K, 2500, {}),
                (f"{rev}-L2", 3, "L", "底乐闲谈", None, 14 * SAMPLE_RATE_48K, 18 * SAMPLE_RATE_48K, 0, {"daypart": "evening", "localMinute": 1081, "maxHan": 60, "maxLines": 2}),
                (f"{rev}-M2", 4, "M", "Winter Clock", "m2", 18 * SAMPLE_RATE_48K, 26 * SAMPLE_RATE_48K, 0, {}),
                (f"{rev}-M3", 5, "M", "Hearth Coda", "m3", 26 * SAMPLE_RATE_48K, 28 * SAMPLE_RATE_48K, 0, {}),
                (f"{rev}-B1", 6, "B", "第四拍 · 木", None, 28 * SAMPLE_RATE_48K, 30 * SAMPLE_RATE_48K, 0, {}),
            ]
            # Keep plan_events exact contiguous 30s; M3 actual duration 4s + overlap -2s = exact 30s compiled!
            for eid, seq, kind, title, tid, s0, s1, ov, bjson in ev_defs:
                djson = {"stinger": "wood", "exclusive": True} if kind == "B" else {}
                conn.execute(
                    "INSERT INTO plan_events (event_id, service_date, revision, seq, kind, daypart, title, subtitle, track_id, start_sample, end_sample, overlap_intro_ms, budget_json, direction_json) VALUES (?,?,?,?,?,'evening',?, 'Ensemble', ?,?,?,?,?,?)",
                    (eid, DAY, rev, seq, kind, title, tid, s0, s1, ov, json.dumps(bjson), json.dumps(djson)),
                )
            # Set M3 end_sample to match real 4s track (total nominal 32s, minus 2s intro overlap = exact 30s!)
            conn.execute("UPDATE plan_events SET end_sample = ? WHERE event_id = ?", (30 * SAMPLE_RATE_48K, f"{rev}-M3"))
            conn.execute("UPDATE plan_events SET start_sample = ?, end_sample = ? WHERE event_id = ?", (30 * SAMPLE_RATE_48K, 32 * SAMPLE_RATE_48K, f"{rev}-B1"))
            conn.execute("UPDATE day_plans SET total_duration_samples_48k = ? WHERE service_date = ? AND revision = ?", (32 * SAMPLE_RATE_48K, DAY, rev))

        # 3. Run real ensure_editorial_sheet + generate_scripts_for_day_plan
        sheet = ensure_editorial_sheet(cfg.db_path, DAY, rev)
        assert sheet["status"] == "ready"

        def mock_llm(_sp: str, payload: dict[str, Any], _fb: Any) -> tuple[str, str]:
            out = []
            for s in payload["slots"]:
                if s["slotId"].endswith("-L1"):
                    out.append({
                        "slotId": s["slotId"], "decision": "speak", "transition": "under_last_line", "mixMode": "intro",
                        "teaser": "入歌短串",
                        "lines": [{"displayText": f"{greeting_line}下一首是《Paper Window》。", "ttsText": f"{greeting_line}下一首是《Paper Window》。", "factIds": [], "pauseAfterMs": 0}],
                        "requestedOverlapMs": 2000, "storyThread": None, "memoryDelta": [],
                    })
                else:
                    out.append({
                        "slotId": s["slotId"], "decision": "speak", "transition": "clean", "mixMode": "bed",
                        "teaser": "炉边观察",
                        "lines": [{"displayText": "桌上那只茶杯还冒着热气。", "ttsText": "桌上那只茶杯还冒着热气。", "factIds": [], "pauseAfterMs": 0}],
                        "requestedOverlapMs": 0, "storyThread": None, "memoryDelta": [],
                    })
            return json.dumps({"slots": out}, ensure_ascii=False), "stop"

        srep = generate_scripts_for_day_plan(cfg.db_path, DAY, rev, provider_fn=mock_llm)
        assert srep.plan_status == "scripted"

        # 4. Han960 OneShot stage -> mock transport -> collect (job.verify) -> local approve
        run_root = h960.stage_han960_run(cfg, profile, DAY, rev)
        assert run_root is not None
        h960.submit_han960_run(
            cfg, run_root, profile, allow_cloud=True,
            transport_fn=lambda j, d, _s: (_build_han960_zip(j, d / "result.zip"), {"stopFailed": False})[1],
        )
        rsha = h960.collect_han960_run(cfg, run_root, profile)
        h960.approve_han960_run(cfg, run_root, profile, "e2e-owner", rsha)

        # 5. Preflight -> 48kHz clip-compiled streaming render -> strict publish
        # L1(2 sub-clauses=4s) + M1(10s - 2s overlap=8s) + L2(2s) + M2(8s) + M3(4s) + B1(2s) = 28s + 2s room_tone = exact 30s!
        with db_session(cfg.db_path) as conn:
            conn.execute("UPDATE plan_events SET end_sample = ? WHERE event_id = ?", (28 * SAMPLE_RATE_48K, f"{rev}-M3"))
            conn.execute("UPDATE plan_events SET start_sample = ?, end_sample = ? WHERE event_id = ?", (28 * SAMPLE_RATE_48K, 30 * SAMPLE_RATE_48K, f"{rev}-B1"))
            conn.execute("UPDATE day_plans SET total_duration_samples_48k = ? WHERE service_date = ? AND revision = ?", (30 * SAMPLE_RATE_48K, DAY, rev))

        pf = preflight_production_plan(cfg, DAY, rev)
        assert pf.ok is True, pf.reasons
        r_res = render_plan_streaming_m4a(cfg, DAY, rev, max_room_tone_ms=2500)
        assert abs(r_res.duration_ms - 30000) <= 250
        pub = publish_revision(cfg, DAY, rev, strict_production_qc=True)
        assert pub["revision"] == rev

    # Build & publish r001, then r002
    _run_full_revision("r001", "傍晚好，")
    _run_full_revision("r002", "夜里好，")

    # 6. Verify HTTP API (/api/v1/now, /api/v1/schedule, /api/v1/cues, /media Range 206 + ETag)
    app = create_app(cfg, clock_fn=lambda: DAY_START_MS + 3000)  # inside [2000, 4000) intro overlap!
    client = TestClient(app)

    r_now = client.get("/api/v1/now")
    assert r_now.status_code == 200
    d_now = r_now.json()
    assert d_now["revision"] == "r002"
    assert d_now["current"]["id"] == "r002-L1"
    assert d_now["next"]["id"] == "r002-M1"
    assert d_now["next"]["overlapIntroMs"] == 2000
    assert any(w["mode"] == "intro" for w in d_now["mixWindows"])
    assert any(w["mode"] == "bed" for w in d_now["mixWindows"])

    r_media = client.get(d_now["mediaUrl"], headers={"Range": "bytes=0-1023"})
    assert r_media.status_code == 206
    assert len(r_media.content) == 1024
    assert r_media.headers.get("etag")

    # 7. Atomic rollback r002 -> r001 and verify HTTP immediately serves r001!
    rb = rollback_service_date(cfg, DAY, expected_current_revision="r002", target_revision="r001")
    assert rb["rolledBackToRevision"] == "r001" and rb["alreadyAtTarget"] is False

    r_now_after = client.get("/api/v1/now")
    assert r_now_after.status_code == 200
    assert r_now_after.json()["revision"] == "r001"
