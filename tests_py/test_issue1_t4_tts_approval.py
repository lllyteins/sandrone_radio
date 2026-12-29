from __future__ import annotations

import io
import json
import wave
import zipfile
from pathlib import Path

import pytest

from server.config import RadioConfig
from server.db import connect_db, init_db
from server.deepseek_editor import compute_script_hash
from server.production_mixer import preflight_production_plan
from server.tts_exchange import (
    approve_tts_takes_locally,
    export_tts_packages,
    import_tts_zip,
    revoke_tts_review,
)


def _make_wav_bytes(amplitude: int = 1200, frames: int = 24000) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(24000)
        sample = amplitude.to_bytes(2, byteorder="little", signed=True)
        wf.writeframes(sample * frames)
    return buf.getvalue()


def _seed_day_line(db_path: Path, day: str, rev: str, line_id: str, text: str) -> None:
    now = "2026-12-29T00:00:00Z"
    conn = connect_db(db_path)
    try:
        conn.execute(
            """
            INSERT INTO day_plans (service_date, revision, timezone, seed, input_hash, status, pool_id, speech_budget_sec, total_duration_samples_48k, created_at, updated_at)
            VALUES (?, ?, 'Asia/Shanghai', 's', 'h', 'scripted', 'default', 60, 480000, ?, ?)
            """,
            (day, rev, now, now),
        )
        conn.execute(
            """
            INSERT INTO plan_events (event_id, service_date, revision, seq, kind, daypart, title, start_sample, end_sample)
            VALUES (?, ?, ?, 1, 'L', 'evening', '开场', 0, 480000)
            """,
            (f"ev-{day}", day, rev),
        )
        conn.execute(
            """
            INSERT INTO plan_lines (line_id, service_date, revision, event_id, seq, display_text, tts_text, script_hash, status, publishable)
            VALUES (?, ?, ?, ?, 1, ?, ?, ?, 'pending_voice', 0)
            """,
            (line_id, day, rev, f"ev-{day}", text, text, compute_script_hash(text)),
        )
        conn.commit()
    finally:
        conn.close()


def test_t4_unified_local_approval_preflight_tamper_and_cross_day_revocation(tmp_path: Path) -> None:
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

    text = "傍晚的风吹过工坊窗沿。"
    _seed_day_line(cfg.db_path, "2026-12-30", "r001", "L-D1-01", text)

    exp1 = export_tts_packages(
        cfg.db_path,
        cfg.exchange_dir,
        "2026-12-30",
        "r001",
        voice_version="owner-v1",
        reference_id="ref-sha-001",
        purpose="production",
    )
    assert len(exp1.packs) == 1
    job_id = exp1.packs[0].job_id

    wav_bytes = _make_wav_bytes(1400)
    zpath = cfg.work_dir / "candidate.zip"
    with zipfile.ZipFile(zpath, "w") as zf:
        zf.writestr("1.wav", wav_bytes)
        zf.writestr(
            "cues.json",
            json.dumps(
                {
                    "seed": 713,
                    "sampleRate": 24000,
                    "publishable": True,
                    "voice": "owner-v1",
                    "referenceId": "ref-sha-001",
                    "cues": [{"id": "L-D1-01", "file": "1.wav", "ttsText": text}],
                },
                ensure_ascii=False,
            ),
        )

    # 1. Foreign ZIP with publishable=true CANNOT self-approve when require_publishable=True without local_reviewer
    with pytest.raises(ValueError, match="local_reviewer"):
        import_tts_zip(cfg.db_path, cfg.exchange_dir, cfg.state_dir, job_id, zpath, require_publishable=True)

    # 2. Importing without local_reviewer lands as unapproved candidate (publishable=0)
    imp = import_tts_zip(cfg.db_path, cfg.exchange_dir, cfg.state_dir, job_id, zpath, require_publishable=False)
    assert imp.publishable is False

    # Preflight MUST reject unapproved candidate
    pf_unapproved = preflight_production_plan(cfg, "2026-12-30", "r001", allow_short_test=True)
    assert pf_unapproved.ok is False

    # Next day export MUST NOT reuse unapproved candidate from cache
    _seed_day_line(cfg.db_path, "2026-12-31", "r001", "L-D2-01", text)
    exp_d2_before = export_tts_packages(
        cfg.db_path,
        cfg.exchange_dir,
        "2026-12-31",
        "r001",
        voice_version="owner-v1",
        reference_id="ref-sha-001",
        purpose="production",
    )
    assert exp_d2_before.reused_from_cache == 0
    assert len(exp_d2_before.packs) == 1

    # 3. Local owner approval promotes candidate -> preflight passes & cross-day cache reuses it!
    conn = connect_db(cfg.db_path)
    try:
        ck = conn.execute("SELECT cache_key, wav_rel_path FROM voice_takes").fetchone()
    finally:
        conn.close()

    app = approve_tts_takes_locally(
        cfg.db_path,
        cfg.state_dir,
        run_id="run-local-001",
        service_date="2026-12-30",
        revision="r001",
        cache_keys=[ck["cache_key"]],
        reviewer="owner",
        rights_id="rights-owner-01",
    )
    assert app["planStatus"] == "validated"

    pf_ok = preflight_production_plan(cfg, "2026-12-30", "r001", allow_short_test=True)
    assert pf_ok.ok is True, pf_ok.reasons

    # Cross-day reuse now hits the locally approved cache!
    exp_d2_after = export_tts_packages(
        cfg.db_path,
        cfg.exchange_dir,
        "2026-12-31",
        "r001",
        voice_version="owner-v1",
        reference_id="ref-sha-001",
        purpose="production",
    )
    assert exp_d2_after.reused_from_cache == 1
    assert len(exp_d2_after.packs) == 0

    # 4. Tampering with on-disk WAV breaks SHA check in preflight!
    wav_disk = cfg.state_dir / ck["wav_rel_path"]
    orig_bytes = wav_disk.read_bytes()
    wav_disk.write_bytes(_make_wav_bytes(2200))
    pf_tampered = preflight_production_plan(cfg, "2026-12-30", "r001", allow_short_test=True)
    assert pf_tampered.ok is False
    assert any("approved_wav_sha_mismatch" in r for r in pf_tampered.reasons)
    wav_disk.write_bytes(orig_bytes)

    # 5. Revoking approval blocks preflight AND prevents cross-day reuse on D3!
    revoke_tts_review(cfg.db_path, "run-local-001", revoked_by="owner", reason="re-record")
    pf_revoked = preflight_production_plan(cfg, "2026-12-30", "r001", allow_short_test=True)
    assert pf_revoked.ok is False

    _seed_day_line(cfg.db_path, "2027-01-01", "r001", "L-D3-01", text)
    exp_d3 = export_tts_packages(
        cfg.db_path,
        cfg.exchange_dir,
        "2027-01-01",
        "r001",
        voice_version="owner-v1",
        reference_id="ref-sha-001",
        purpose="production",
    )
    assert exp_d3.reused_from_cache == 0
    assert len(exp_d3.packs) == 1
