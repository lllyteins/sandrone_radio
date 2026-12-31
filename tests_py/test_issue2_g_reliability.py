from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from server.app import create_app
from server.config import RadioConfig
from server.db import connect_db, db_session, init_db
from server.deepseek_editor import (
    assess_script_readiness,
    generate_scripts_for_day_plan,
    retry_failed_slots,
    validate_batch_response,
)
from server.jobs import LeaseLostError, acquire_or_reuse_job
from server.mixer import build_demo_90s_broadcast
from server.production_mixer import (
    PreflightBlockedError,
    preflight_production_plan,
    publish_revision,
    rollback_service_date,
)
from server.scheduler import SAMPLE_RATE_48K
from server.tts_exchange import (
    _finalize_plan_voice_status,
    approve_tts_takes_locally,
    export_tts_packages,
    revoke_tts_review,
)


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
        assets_dir=tmp_path / "assets",
    )
    cfg.ensure_dirs()
    init_db(cfg.db_path)
    return cfg


def _make_wav(path: Path, dur_sec: float = 1.0, freq: int = 440) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", f"sine=frequency={freq}:duration={dur_sec}",
            "-ar", "48000", "-ac", "2", str(path),
        ],
        check=True,
    )


def _clone_revision_dir(src_dir: Path, dst_dir: Path, new_rev: str, voice_deps: list[dict] | None = None) -> None:
    if dst_dir.exists():
        shutil.rmtree(dst_dir)
    shutil.copytree(src_dir, dst_dir)
    mf = json.loads((dst_dir / "manifest.json").read_text(encoding="utf-8"))
    mf["revision"] = new_rev
    if voice_deps is not None:
        mf["voiceDependencies"] = voice_deps
    (dst_dir / "manifest.json").write_text(json.dumps(mf, ensure_ascii=False, indent=2), encoding="utf-8")
    cs = {fn: hashlib.sha256((dst_dir / fn).read_bytes()).hexdigest() for fn in ("day.m4a", "manifest.json", "cues.json")}
    (dst_dir / "checksums.json").write_text(json.dumps(cs, indent=2), encoding="utf-8")


def test_g1_rollback_normal_idempotent_and_negative_matrix(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    day = "2026-12-31"

    # Seed r001 with an approved voice dependency so we can also test revoked-approval rollback rejection
    wav_rel = "voice_cache/r1_line.wav"
    _make_wav(cfg.state_dir / wav_rel, dur_sec=1.0)
    wav_sha = hashlib.sha256((cfg.state_dir / wav_rel).read_bytes()).hexdigest()
    with db_session(cfg.db_path) as conn:
        conn.execute(
            """
            INSERT INTO voice_takes (
                cache_key, take_id, script_hash, voice_version, model_settings_hash,
                wav_rel_path, duration_ms, peak_db, sample_rate, channels, publishable, created_at
            ) VALUES ('ck-r1', 'tk-r1', 'sh1', 'v1', 'm1', ?, 1000, -3.0, 48000, 2, 1, 't')
            """,
            (wav_rel,),
        )
    approve_tts_takes_locally(
        cfg.db_path, cfg.state_dir, run_id="run-r1", service_date=day, revision="r001", reviewer="owner", cache_keys=["ck-r1"]
    )

    build_demo_90s_broadcast(cfg, service_date=day, revision="r001")
    r1_dir = cfg.broadcast_dir / day / "r001"
    # Attach voiceDependencies to r001 manifest & recompute checksums
    _clone_revision_dir(
        r1_dir,
        cfg.broadcast_dir / day / "r001_tmp",
        "r001",
        voice_deps=[{"lineId": "L1-L01", "takeId": "tk-r1", "cacheKey": "ck-r1", "wavRelPath": wav_rel, "wavSha": wav_sha}],
    )
    shutil.rmtree(r1_dir)
    (cfg.broadcast_dir / day / "r001_tmp").rename(r1_dir)
    publish_revision(cfg, day, "r001", strict_production_qc=False)

    # No history yet -> ValueError
    with pytest.raises(ValueError, match="No prior revision"):
        rollback_service_date(cfg, day, strict_production_qc=False)

    # Publish r002 (archives r001 in published_history)
    r2_dir = cfg.broadcast_dir / day / "r002"
    _clone_revision_dir(r1_dir, r2_dir, "r002", voice_deps=[])
    publish_revision(cfg, day, "r002", strict_production_qc=False)

    # Negative 1: Expired/wrong lease rejected, r002 & history remain intact
    job = acquire_or_reuse_job(cfg.db_path, day, "r002", "rollback", "ih-rb", lease_owner="w1")
    with db_session(cfg.db_path) as conn:
        conn.execute("UPDATE jobs SET lease_epoch = lease_epoch + 1 WHERE job_id = ?", (job.job_id,))
    with pytest.raises(LeaseLostError):
        rollback_service_date(cfg, day, strict_production_qc=False, lease_job=job)

    # Negative 2: Concurrent pointer mismatch rejected
    with pytest.raises(PreflightBlockedError, match="Pointer changed"):
        rollback_service_date(cfg, day, strict_production_qc=False, expected_current_revision="r999")

    # Negative 3: Corrupted r001 manifest rejected, r002 stays active
    orig_mf_bytes = (r1_dir / "manifest.json").read_bytes()
    (r1_dir / "manifest.json").write_text('{"corrupt":true}', encoding="utf-8")
    with pytest.raises(PreflightBlockedError):
        rollback_service_date(cfg, day, strict_production_qc=False)
    (r1_dir / "manifest.json").write_bytes(orig_mf_bytes)

    # Negative 4: Revoked TTS review on r001 blocks rollback!
    revoke_tts_review(cfg.db_path, "run-r1", revoked_by="owner", reason="bad_take")
    with pytest.raises(PreflightBlockedError, match="approval re-check"):
        rollback_service_date(cfg, day, strict_production_qc=False)

    # Re-approve r001 take, then normal rollback succeeds!
    approve_tts_takes_locally(
        cfg.db_path, cfg.state_dir, run_id="run-r1-reapproved", service_date=day, revision="r001", reviewer="owner", cache_keys=["ck-r1"]
    )
    rb = rollback_service_date(cfg, day, strict_production_qc=False, expected_current_revision="r002")
    assert rb["rolledBackToRevision"] == "r001"
    assert rb["alreadyAtTarget"] is False

    # Idempotent retry with target_revision='r001' does NOT double-rollback!
    rb_again = rollback_service_date(cfg, day, strict_production_qc=False, target_revision="r001")
    assert rb_again["alreadyAtTarget"] is True
    assert rb_again["rolledBackToRevision"] == "r001"

    # Verify HTTP /api/v1/now + Range 206 reflect r001 cleanly
    app = create_app(cfg, clock_fn=lambda: int(json.loads((r1_dir / "manifest.json").read_text())["dayStartMs"]) + 5000)
    client = TestClient(app)
    now_res = client.get("/api/v1/now").json()
    assert now_res["revision"] == "r001"
    media_res = client.get(now_res["mediaUrl"], headers={"Range": "bytes=0-1023"})
    assert media_res.status_code == 206


def test_g2_partial_failure_never_enters_validated_and_targeted_retry_repairs_it(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    day, rev = "2026-12-31", "r001"
    wav_rel = "voice_cache/good_line.wav"
    _make_wav(cfg.state_dir / wav_rel, dur_sec=1.0)

    with db_session(cfg.db_path) as conn:
        conn.execute(
            """
            INSERT INTO day_plans (
                service_date, revision, timezone, seed, input_hash, status, pool_id,
                total_duration_samples_48k, created_at, updated_at
            ) VALUES (?, ?, 'Asia/Shanghai', 's1', 'ih1', 'awaiting_voice', 'p1', ?, 't', 't')
            """,
            (day, rev, 10 * SAMPLE_RATE_48K),
        )
        # L01: voiced & approved; L02: validationFailed partial failure!
        conn.execute(
            """
            INSERT INTO plan_events (
                event_id, service_date, revision, seq, kind, daypart, title,
                start_sample, end_sample, budget_json, direction_json
            ) VALUES
              ('L01', ?, ?, 1, 'L', 'morning', 'L01', 0, 240000, '{"daypart":"morning","localMinute":540}', '{"decision":"speak","transition":"clean"}'),
              ('L02', ?, ?, 2, 'L', 'morning', 'L02', 240000, 480000, '{"daypart":"morning","localMinute":550}', '{"decision":"music_only","validationFailed":true,"degradedFallback":true,"failureReasons":["bad_json"]}')
            """,
            (day, rev, day, rev),
        )
        conn.execute(
            """
            INSERT INTO voice_takes (
                cache_key, take_id, script_hash, voice_version, model_settings_hash,
                wav_rel_path, duration_ms, peak_db, sample_rate, channels, publishable, created_at
            ) VALUES ('ck-l1', 'tk-l1', 'sh-l1', 'v1', 'm1', ?, 1000, -3.0, 48000, 2, 1, 't')
            """,
            (wav_rel,),
        )
        conn.execute(
            """
            INSERT INTO plan_lines (
                line_id, service_date, revision, event_id, seq, display_text, tts_text,
                script_hash, take_id, duration_ms, pause_after_ms, publishable, status
            ) VALUES ('L01-L01', ?, ?, 'L01', 1, '正常台词。', '正常台词。', 'sh-l1', 'tk-l1', 1000, 0, 1, 'voiced')
            """,
            (day, rev),
        )
    approve_tts_takes_locally(
        cfg.db_path, cfg.state_dir, run_id="run-l1", service_date=day, revision=rev, reviewer="owner", cache_keys=["ck-l1"]
    )

    # 1. Shared readiness gate MUST report ok=False and identify L02
    conn = connect_db(cfg.db_path)
    try:
        rd = assess_script_readiness(conn, day, rev)
        assert rd["ok"] is False
        assert rd["counts"]["speak"] == 1
        assert rd["counts"]["invalid"] == 1
        assert rd["invalidSlots"][0]["slotId"] == "L02"
        all_v, st = _finalize_plan_voice_status(conn, day, rev, "2026-12-31T00:00:00Z")
        assert all_v is False
        assert st == "script_failed"
    finally:
        conn.close()

    # 2. Export AND preflight MUST both reject the partial failure
    with pytest.raises(ValueError, match="script_failed"):
        export_tts_packages(cfg.db_path, cfg.exchange_dir, day, rev)
    pf = preflight_production_plan(cfg, day, rev, allow_short_test=True)
    assert pf.ok is False
    assert any("L02" in r for r in pf.reasons)

    # 3. Targeted retry_failed_slots repairs ONLY L02 without touching voiced L01!
    seen_ids: list[str] = []

    def repair_provider(_sp: str, payload: dict, _fb: object) -> tuple[str, str]:
        slots_out = []
        for s in payload["slots"]:
            seen_ids.append(s["slotId"])
            slots_out.append(
                {
                    "slotId": s["slotId"],
                    "decision": "speak",
                    "transition": "clean",
                    "teaser": "修好了",
                    "lines": [{"displayText": "补好的这一句。", "ttsText": "补好的这一句。", "factIds": [], "pauseAfterMs": 0}],
                    "requestedOverlapMs": 0,
                    "storyThread": None,
                    "memoryDelta": [],
                }
            )
        return json.dumps({"slots": slots_out}, ensure_ascii=False), "stop"

    repair_res = retry_failed_slots(cfg.db_path, day, rev, provider_fn=repair_provider)
    assert seen_ids == ["L02"]  # L01 was already voiced and MUST NOT be rewritten!
    assert repair_res["readiness"]["ok"] is True
    assert repair_res["planStatus"] == "awaiting_voice"

    # L01's voiced take is completely intact!
    conn = connect_db(cfg.db_path)
    try:
        l1 = conn.execute("SELECT take_id, status, publishable FROM plan_lines WHERE line_id = 'L01-L01'").fetchone()
        assert (l1["take_id"], l1["status"], l1["publishable"]) == ("tk-l1", "voiced", 1)
    finally:
        conn.close()


def test_g2_voluntary_music_only_and_zero_budget_pass_readiness(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    day, rev = "2026-12-31", "r002"
    with db_session(cfg.db_path) as conn:
        conn.execute(
            """
            INSERT INTO day_plans (
                service_date, revision, timezone, seed, input_hash, status, pool_id,
                speech_budget_sec, total_duration_samples_48k, created_at, updated_at
            ) VALUES (?, ?, 'Asia/Shanghai', 's1', 'ih2', 'scripted', 'p1', 0, 480000, 't', 't')
            """,
            (day, rev),
        )
        conn.execute(
            """
            INSERT INTO plan_events (
                event_id, service_date, revision, seq, kind, daypart, title,
                start_sample, end_sample, budget_json, direction_json
            ) VALUES ('L01', ?, ?, 1, 'L', 'late_night', 'L01', 0, 480000, '{}', '{"decision":"music_only","transition":"clean"}')
            """,
            (day, rev),
        )
        rd = assess_script_readiness(conn, day, rev)
        assert rd["ok"] is True
        assert rd["counts"]["voluntary_music_only"] == 1
        all_v, st = _finalize_plan_voice_status(conn, day, rev, "2026-12-31T00:00:00Z")
        assert all_v is True
        assert st == "validated"


def test_g3_negative_final_line_nonzero_pause_rejected() -> None:
    spec = {
        "slotId": "L11",
        "maxLines": 3,
        "maxHan": 120,
        "allowedFactIds": ["B.f9"],
        "nextTrack": {"id": "rv-b", "title": "雪夜哨笛", "artist": "虚构乐团"},
        "safeIntroMs": 0,
        "editorialBrief": {"purpose": "detail", "canPre": True, "canBack": False, "maxOverlapMs": 0, "threadId": None},
    }
    bad = {
        "slots": [
            {
                "slotId": "L11",
                "decision": "speak",
                "transition": "preannounce",
                "teaser": "测试",
                "lines": [
                    {"displayText": "第一句。", "ttsText": "第一句。", "factIds": [], "pauseAfterMs": 300},
                    {"displayText": "末句不应非零停顿。", "ttsText": "末句不应非零停顿。", "factIds": ["B.f9"], "pauseAfterMs": 420},
                ],
                "requestedOverlapMs": 0,
                "storyThread": None,
                "memoryDelta": [],
            }
        ]
    }
    valid, errs = validate_batch_response(json.dumps(bad, ensure_ascii=False), [spec])
    assert valid == {}
    assert "L11" in errs and any("final line pauseAfterMs must be 0" in e for e in errs["L11"])
