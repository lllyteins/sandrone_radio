from __future__ import annotations

import hashlib
import io
import json
import subprocess
import sys
import wave
import zipfile
from datetime import datetime
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest

from server import jobs, production_mixer as pm, tts_exchange as tts, worker
from server.config import load_config
from server.db import db_session, init_db
from server.deepseek_editor import compute_script_hash
from server.jobs import LeaseLostError

# Ensure integrations/ncm is importable
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from integrations.ncm import ncm_reader


def _init_day(tmp_path: Path, day: str = "2026-12-30", rev: str = "r001"):
    cfg = load_config(tmp_path)
    cfg.ensure_dirs()
    init_db(cfg.db_path)
    with db_session(cfg.db_path) as conn:
        conn.execute(
            """
            INSERT INTO day_plans(
                service_date, revision, seed, input_hash, status, pool_id,
                total_duration_samples_48k, created_at, updated_at
            ) VALUES (?, ?, '713', 'test', 'validated', 'default', 4147200000, 't', 't')
            """,
            (day, rev),
        )
        conn.execute(
            """
            INSERT INTO plan_events(
                event_id, service_date, revision, seq, kind, title,
                start_sample, end_sample, direction_json
            ) VALUES ('E', ?, ?, 1, 'B', 'room', 0, 4147200000, '{"intentionalRoomTone":true}')
            """,
            (day, rev),
        )
    return cfg


def test_iter08_p0_3_b_only_plan_without_audio_asset_is_blocked(tmp_path: Path):
    """P0 #3 inverted probe: B-only day with NO audio asset MUST fail preflight."""
    cfg = _init_day(tmp_path)
    pf = pm.preflight_production_plan(cfg, "2026-12-30", "r001")
    assert pf.ok is False
    assert any("B event E missing required audio asset" in r for r in pf.reasons)


def test_iter08_p0_1_worker_20_render_then_22_publish_across_separate_ticks(tmp_path: Path):
    """P0 #1 inverted probe: 20:00 renders validated->ready; 22:00 separate tick publishes ready->published."""
    cfg = _init_day(tmp_path)
    day, rev = "2026-12-30", "r001"
    # Attach a real B asset file so preflight passes cleanly
    b_wav = cfg.state_dir / "b_room.wav"
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setparams((2, 2, 48000, 0, "NONE", ""))
        wf.writeframes(b"\x00\x02" * 48000 * 2)
    b_wav.write_bytes(buf.getvalue())
    with db_session(cfg.db_path) as conn:
        conn.execute(
            "UPDATE plan_events SET direction_json = ? WHERE event_id = 'E'",
            (json.dumps({"assetPath": str(b_wav)}),),
        )

    def fake_render(*args, **kwargs):
        with db_session(cfg.db_path) as conn:
            conn.execute("UPDATE day_plans SET status = 'ready' WHERE service_date = ? AND revision = ?", (day, rev))
        return pm.RenderPlanResult(day, rev, tmp_path / "day.m4a", 86400000, 1.0, -16.0, -2.0, 48000, "production")

    def fake_publish(*args, **kwargs):
        with db_session(cfg.db_path) as conn:
            conn.execute("UPDATE day_plans SET status = 'published' WHERE service_date = ? AND revision = ?", (day, rev))
        return {"serviceDate": day, "revision": rev, "mode": "live"}

    tz = ZoneInfo("Asia/Shanghai")
    with patch.object(worker, "render_plan_streaming_m4a", side_effect=fake_render) as m_render, \
         patch.object(worker, "publish_revision", side_effect=fake_publish) as m_pub:
        out20 = worker.worker_tick(cfg, datetime(2026, 12, 29, 20, 0, tzinfo=tz))
        assert f"rendered:{day}/{rev}" in out20["actions"]
        assert m_render.call_count == 1
        assert m_pub.call_count == 0

        # Separate tick at 22:00 (simulating process restart with zero in-memory state!)
        out22 = worker.worker_tick(cfg, datetime(2026, 12, 29, 22, 0, tzinfo=tz))
        assert f"published:{day}/{rev}" in out22["actions"]
        assert m_render.call_count == 1  # MUST NOT re-render 'ready'!
        assert m_pub.call_count == 1


def test_iter08_p0_2_three_second_master_rejected_by_strict_publish(tmp_path: Path):
    """P0 #2 inverted probe: 3.000s 48k stereo AAC with valid hashes MUST be rejected by strict publish_revision."""
    cfg = _init_day(tmp_path)
    day, rev = "2026-12-30", "r001"
    with db_session(cfg.db_path) as conn:
        conn.execute("UPDATE day_plans SET status = 'ready' WHERE service_date = ? AND revision = ?", (day, rev))

    root = cfg.broadcast_dir / day / rev
    root.mkdir(parents=True)
    subprocess.run(
        [
            "ffmpeg", "-v", "error", "-f", "lavfi",
            "-i", "sine=frequency=410:duration=3:sample_rate=48000",
            "-ac", "2", "-c:a", "aac", str(root / "day.m4a"),
        ],
        check=True,
    )
    (root / "manifest.json").write_text(
        json.dumps(
            dict(
                serviceDate=day,
                revision=rev,
                mode="live",
                broadcastTier="production",
                durationMs=3000,
                dayStartMs=1798560000000,
                etag="short",
                events=[],
            )
        ),
        encoding="utf-8",
    )
    (root / "cues.json").write_text('{"cues":[]}', encoding="utf-8")
    (root / "checksums.json").write_text(
        json.dumps({f.name: hashlib.sha256(f.read_bytes()).hexdigest() for f in root.iterdir()}),
        encoding="utf-8",
    )

    with pytest.raises(pm.PreflightBlockedError):
        pm.publish_revision(cfg, day, rev, mode="live", strict_production_qc=True)

    with db_session(cfg.db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM published_days").fetchone()[0] == 0


def test_iter08_p0_5_stale_lease_owner_cannot_complete_job(tmp_path: Path):
    """P0 #5 inverted probe: owner 'one' loses expired lease to 'two' and MUST fail to complete."""
    cfg = _init_day(tmp_path)
    day, rev = "2026-12-30", "r001"
    a = jobs.acquire_or_reuse_job(cfg.db_path, day, rev, "lease", "same", "one", lease_seconds=-1)
    b = jobs.acquire_or_reuse_job(cfg.db_path, day, rev, "lease", "same", "two", lease_seconds=300)
    assert b.lease_epoch == a.lease_epoch + 1

    # Both fencing token AND legacy job_id calls from stale owner MUST raise LeaseLostError!
    with pytest.raises(LeaseLostError):
        jobs.complete_job(cfg.db_path, a, {"source": "stale"})
    with pytest.raises(LeaseLostError):
        jobs.complete_job(cfg.db_path, a.job_id, {"source": "stale"})

    with db_session(cfg.db_path) as conn:
        row = conn.execute("SELECT lease_owner, status, result_json FROM jobs WHERE step = 'lease'").fetchone()
        assert row["lease_owner"] == "two"
        assert row["status"] == "running"
        assert row["result_json"] == "{}"

    # Active owner 'two' completes cleanly
    jobs.complete_job(cfg.db_path, b, {"source": "two"})
    with db_session(cfg.db_path) as conn:
        row = conn.execute("SELECT status FROM jobs WHERE step = 'lease'").fetchone()
        assert row["status"] == "completed"


def test_iter08_p0_4_tts_reference_isolation_and_preview_never_downgrades_approved(tmp_path: Path):
    """P0 #4 inverted probe: ref2 does NOT reuse ref1; preview import does NOT downgrade approved take."""
    cfg = _init_day(tmp_path)
    day, rev = "2026-12-30", "r001"
    text = "晚上好。"
    with db_session(cfg.db_path) as conn:
        conn.execute("UPDATE day_plans SET status = 'scripted'")
        conn.execute("UPDATE plan_events SET kind = 'L', direction_json = '{}'")
        conn.execute(
            """
            INSERT INTO plan_lines(line_id, service_date, revision, event_id, seq, display_text, tts_text, script_hash)
            VALUES ('L', ?, ?, 'E', 1, ?, ?, ?)
            """,
            (day, rev, text, text, compute_script_hash(text)),
        )

    first = tts.export_tts_packages(
        cfg.db_path, cfg.exchange_dir, day, rev, voice_version="lab", reference_id="ref1", purpose="production"
    ).packs[0]

    def _import_take(ok: bool):
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            wf.setparams((1, 2, 24000, 0, "NONE", ""))
            wf.writeframes(b"\x10\x01" * 24000)
        zpath = cfg.work_dir / f"take_{ok}.zip"
        with zipfile.ZipFile(zpath, "w") as zf:
            zf.writestr("1.wav", buf.getvalue())
            zf.writestr(
                "cues.json",
                json.dumps(
                    dict(
                        seed=713,
                        sampleRate=24000,
                        publishable=ok,
                        voice="lab",
                        referenceId="ref1",
                        cues=[dict(id="L", file="1.wav", ttsText=text)],
                    )
                ),
            )
        return tts.import_tts_zip(
            cfg.db_path,
            cfg.exchange_dir,
            cfg.state_dir,
            first.job_id,
            zpath,
            local_reviewer="test-owner" if ok else None,
        )

    # Import approved production take for ref1
    res_prod = _import_take(True)
    assert res_prod.publishable is True

    # Reset line and export for ref2 -> MUST NOT reuse ref1 cache!
    with db_session(cfg.db_path) as conn:
        conn.execute("UPDATE day_plans SET status = 'scripted'")
        conn.execute("UPDATE plan_lines SET status = 'pending_voice', take_id = NULL, publishable = 0")

    exp_ref2 = tts.export_tts_packages(
        cfg.db_path, cfg.exchange_dir, day, rev, voice_version="lab", reference_id="ref2", purpose="production"
    )
    assert exp_ref2.reused_from_cache == 0
    assert len(exp_ref2.packs) == 1

    # Restore ref1 approved line and import an older preview ZIP -> MUST NOT downgrade approved take or plan!
    exp_ref1_again = tts.export_tts_packages(
        cfg.db_path, cfg.exchange_dir, day, rev, voice_version="lab", reference_id="ref1", purpose="production"
    )
    assert exp_ref1_again.reused_from_cache == 1
    assert len(exp_ref1_again.packs) == 0
    with db_session(cfg.db_path) as conn:
        # 0-pack export MUST finalize status to 'validated' (not stuck in 'scripted'!)
        assert conn.execute("SELECT status FROM day_plans").fetchone()[0] == "validated"

    _import_take(False)
    with db_session(cfg.db_path) as conn:
        # Approved production take stays publishable=1 in production dir, and day_plan stays 'validated'!
        prod_takes = conn.execute("SELECT publishable, purpose FROM voice_takes WHERE purpose = 'production'").fetchall()
        assert len(prod_takes) == 1 and prod_takes[0]["publishable"] == 1
        assert conn.execute("SELECT status FROM day_plans").fetchone()[0] == "validated"


def test_iter08_ncm_reader_offline_fake_runner():
    """08D NCM read-only adapter offline tests (no login, fake runner)."""
    def fake_call(action, *options):
        if action == "created":
            return {"recordCount": 1, "records": [{"id": "p123", "name": "冬夜歌单", "trackCount": 2}]}
        if action == "get":
            return {"id": "p123", "trackCount": 2, "trackUpdateTime": 1700000000000}
        if action == "tracks":
            return [
                {
                    "id": "enc1",
                    "originalId": 1001,
                    "name": "Gymnopedie No.1",
                    "duration": 208000,
                    "album": {"name": "Satie"},
                    "artists": [{"name": "Erik Satie"}],
                    "visible": True,
                    "playFlag": True,
                    "freeTrailFlag": False,
                },
                {
                    "id": "enc2",
                    "originalId": 1002,
                    "name": "Trial Track",
                    "duration": 180000,
                    "album": {"name": "Album"},
                    "artists": [{"name": "Artist"}],
                    "visible": True,
                    "playFlag": True,
                    "freeTrailFlag": True,
                },
            ]
        raise AssertionError(f"unexpected action {action}")

    cnt, pls = ncm_reader.lists("created", call=fake_call)
    assert cnt == 1 and pls[0]["id"] == "p123"

    rows = ncm_reader.get_playlist("p123", call=fake_call)
    assert len(rows) == 2
    assert rows[0]["localPlayerCandidate"] is True
    assert rows[1]["localPlayerCandidate"] is False
    assert all(r["nasStatus"] == "metadata_only" for r in rows)

    # Reject changed trackUpdateTime mid-sync
    calls = {"get": 0}
    def changing_call(action, *options):
        if action == "get":
            calls["get"] += 1
            return {"id": "p123", "trackCount": 2, "trackUpdateTime": 1000 + calls["get"]}
        return fake_call(action, *options)

    with pytest.raises(ValueError, match="changed or incomplete"):
        ncm_reader.get_playlist("p123", call=changing_call)
