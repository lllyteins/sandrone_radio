"""
CH0713-DELIVERY-11 Regressions:
1. E-06: Unified tts_reviews/tts_review_wavs/tts_review_revocations migration,
   foreign preview ZIP cannot self-grant publishable=true, and audited revoke_tts_review.
2. E-08: Worker splits 'script' and 'export_tts' checkpoints so export failure resumes
   without rewriting scripts on the next tick.
3. E-05: v3 schema alignment + true per-line line_fact_refs attribution (2-line test:
   line 1 casual banter -> 0 refs; line 2 cites Track B whistle -> ONLY Track B fact).
"""
from __future__ import annotations

import hashlib
import io
import json
import wave
import zipfile
from datetime import datetime
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest

from server.config import RadioConfig
from server.db import connect_db, db_session, init_db
from server.deepseek_editor import generate_scripts_for_day_plan
from server.library import inspect_line
from server.tts_exchange import (
    compute_voice_cache_key,
    export_tts_packages,
    import_tts_zip,
    revoke_tts_review,
)
from server.worker import worker_tick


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
    init_db(cfg.db_path)
    return cfg


def _pcm_24k_mono(frames: int = 8000) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setparams((1, 2, 24000, 0, "NONE", ""))
        wf.writeframes(b"\x00\x08\x00\xf8" * (frames // 2))
    return buf.getvalue()


def test_iter11_foreign_preview_zip_cannot_self_approve_and_revocation_works(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    day, rev = "2026-12-30", "r001"
    line_text = "傍晚好，今天先听这一段。"
    s_hash = hashlib.sha256(line_text.encode("utf-8")).hexdigest()[:24]

    with db_session(cfg.db_path) as conn:
        # Confirm unified migration created tts_reviews, tts_review_wavs, tts_review_revocations
        tables = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        assert {"tts_reviews", "tts_review_wavs", "tts_review_revocations"}.issubset(tables)

        conn.execute(
            "INSERT INTO day_plans(service_date,revision,seed,input_hash,status,pool_id,created_at,updated_at) "
            "VALUES (?,?,713,'h','scripted','default','t','t')",
            (day, rev),
        )
        conn.execute(
            "INSERT INTO plan_events(event_id,service_date,revision,seq,kind,title,start_sample,end_sample) "
            "VALUES ('E1',?,?,1,'L','demo',0,480000)",
            (day, rev),
        )
        conn.execute(
            "INSERT INTO plan_lines(line_id,service_date,revision,event_id,seq,display_text,tts_text,script_hash) "
            "VALUES ('L1',?,?,'E1',1,?,?,?)",
            (day, rev, line_text, line_text, s_hash),
        )

    # 1. Export as purpose='preview'; build foreign ZIP falsely claiming publishable=True -> MUST REJECT!
    exp = export_tts_packages(
        cfg.db_path, cfg.exchange_dir, day, rev,
        voice_version="ch0713-ono-anna-test-v1", reference_id="ref-abc", purpose="preview",
    )
    pack = exp.packs[0]
    wav_bytes = _pcm_24k_mono()
    forged_zip = tmp_path / "forged.zip"
    with zipfile.ZipFile(forged_zip, "w") as zf:
        zf.writestr("001.wav", wav_bytes)
        zf.writestr(
            "cues.json",
            json.dumps(
                {
                    "sampleRate": 24000,
                    "seed": 713,
                    "voice": "ch0713-ono-anna-test-v1",
                    "referenceId": "ref-abc",
                    "publishable": True,
                    "cues": [
                        {
                            "id": "L1",
                            "file": "001.wav",
                            "ttsText": line_text,
                            "sha256": hashlib.sha256(wav_bytes).hexdigest(),
                        }
                    ],
                },
                ensure_ascii=False,
            ),
        )

    with pytest.raises(ValueError, match="cannot self-grant publishable=true"):
        import_tts_zip(cfg.db_path, cfg.exchange_dir, cfg.state_dir, pack.job_id, forged_zip)

    # 2. Simulate an approved production run and test audited revocation
    ck = compute_voice_cache_key(s_hash, "private-v1", "mh1", "ref-priv", 713, "production")
    tk = f"tk-{ck}"
    with db_session(cfg.db_path) as conn:
        conn.execute(
            """
            INSERT INTO voice_takes(
                cache_key,take_id,script_hash,voice_version,model_settings_hash,wav_rel_path,
                duration_ms,peak_db,sample_rate,channels,publishable,purpose,created_at,approved_at,approved_by
            ) VALUES (?,?,?,?,?,?,333,-12.0,24000,1,1,'production','t','t','owner')
            """,
            (ck, tk, s_hash, "private-v1", "mh1", f"voice_cache/production/{ck}.wav"),
        )
        conn.execute("INSERT INTO tts_review_wavs VALUES (?, ?, 'run-001')", (ck, "sha-wav"))
        conn.execute(
            "INSERT INTO tts_reviews VALUES ('run-001', ?, ?, 'rsha', 'owner', 't', 'rights-1')",
            (day, rev),
        )
        conn.execute(
            "UPDATE plan_lines SET take_id=?, publishable=1, status='voiced' WHERE line_id='L1'",
            (tk,),
        )
        conn.execute("UPDATE day_plans SET status='validated' WHERE service_date=? AND revision=?", (day, rev))

    rev_res = revoke_tts_review(cfg.db_path, "run-001", revoked_by="owner", reason="bad_pronunciation")
    assert rev_res["revokedTakes"] == 1
    assert rev_res["revokedLines"] == 1

    conn = connect_db(cfg.db_path)
    try:
        assert conn.execute("SELECT publishable FROM voice_takes WHERE cache_key=?", (ck,)).fetchone()[0] == 0
        assert conn.execute("SELECT publishable, status FROM plan_lines WHERE line_id='L1'").fetchone()[:2] == (0, "pending_voice")
        assert conn.execute("SELECT status FROM day_plans WHERE service_date=? AND revision=?", (day, rev)).fetchone()[0] == "awaiting_voice"
        assert conn.execute("SELECT COUNT(*) FROM tts_review_revocations WHERE run='run-001'").fetchone()[0] == 1
    finally:
        conn.close()


def test_iter11_worker_resumes_export_without_rewriting_script(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    day, rev = "2026-12-31", "r001"
    with db_session(cfg.db_path) as conn:
        conn.execute(
            "INSERT INTO day_plans(service_date,revision,seed,input_hash,status,pool_id,created_at,updated_at) "
            "VALUES (?,?,713,'h','draft','default','t','t')",
            (day, rev),
        )
        conn.execute(
            "INSERT INTO plan_events(event_id,service_date,revision,seq,kind,daypart,title,start_sample,end_sample,budget_json) "
            "VALUES ('E1',?,?,1,'L','evening','开麦',0,480000,'{\"localMinute\":1080,\"daypart\":\"evening\",\"maxHan\":100,\"maxLines\":3}')",
            (day, rev),
        )

    t_0900 = datetime(2026, 12, 30, 9, 0, tzinfo=ZoneInfo("Asia/Shanghai"))
    t_0905 = datetime(2026, 12, 30, 9, 5, tzinfo=ZoneInfo("Asia/Shanghai"))

    # Tick 1: script succeeds, export_tts raises transient IO error -> plan stays 'scripted'
    with patch("server.worker.export_tts_packages", side_effect=OSError("disk temporarily busy")):
        r1 = worker_tick(cfg, now_local=t_0900, target_date=day, revision=rev)
    assert any(a.startswith("scripted:") for a in r1["actions"])
    assert any(a.startswith("export_failed:") for a in r1["actions"])

    # Tick 2: script MUST NOT be called again; export_tts resumes cleanly from 'scripted' -> 'awaiting_voice'
    with patch("server.worker.generate_scripts_for_day_plan", side_effect=AssertionError("script must not rerun!")):
        r2 = worker_tick(cfg, now_local=t_0905, target_date=day, revision=rev)
    assert any(a.startswith("exported_tts:") for a in r2["actions"])


def test_iter11_e05_v3_per_line_fact_attribution(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    day, rev = "2026-12-31", "r001"
    with db_session(cfg.db_path) as conn:
        conn.execute(
            "INSERT INTO tracks(id,recording_key,work_key,rel_path,content_hash,bytes,mtime_ns,duration_samples_48k,title,artist,updated_at) "
            "VALUES ('rv-b','rk-b','wk-b','b.mp3','hb',100,1,480000,'雪夜哨笛','虚构乐团','t')"
        )
        conn.execute(
            "INSERT INTO fact_records(fact_id,scope_kind,scope_id,field_name,value,source,observed_at,evidence_ref) "
            "VALUES ('B.f9','recording','rv-b','instrument','哨笛','local_lrc','t','lrc:abc123')"
        )
        conn.execute(
            "INSERT INTO day_plans(service_date,revision,seed,input_hash,status,pool_id,created_at,updated_at) "
            "VALUES (?,?,713,'h','draft','default','t','t')",
            (day, rev),
        )
        conn.execute(
            "INSERT INTO plan_events(event_id,service_date,revision,seq,kind,daypart,title,start_sample,end_sample,budget_json) "
            "VALUES ('L11',?,?,1,'L','evening','傍晚开麦',0,480000,'{\"localMinute\":1080,\"daypart\":\"evening\",\"maxHan\":120,\"maxLines\":3}')",
            (day, rev),
        )
        conn.execute(
            "INSERT INTO plan_events(event_id,service_date,revision,seq,kind,daypart,title,track_id,recording_version_id,start_sample,end_sample) "
            "VALUES ('M12',?,?,2,'M','evening','雪夜哨笛','rv-b','rv-b',480000,960000)",
            (day, rev),
        )

    def v3_provider(_sp: str, _payload: dict, _fb: object) -> tuple[str, str]:
        return (
            json.dumps(
                {
                    "slots": [
                        {
                            "slotId": "L11",
                            "decision": "speak",
                            "transition": "preannounce",
                            "teaser": "名单里的意外",
                            "lines": [
                                {
                                    "displayText": "傍晚好，刚才路过修伞铺。",
                                    "ttsText": "傍晚好，刚才路过修伞铺。",
                                    "factIds": [],
                                    "pauseAfterMs": 300,
                                },
                                {
                                    "displayText": "名单里还有一支哨笛，这首我想听完。",
                                    "ttsText": "名单里还有一支哨笛，这首我想听完。",
                                    "factIds": ["B.f9"],
                                    "pauseAfterMs": 420,
                                },
                            ],
                            "requestedOverlapMs": 0,
                            "storyThread": None,
                            "memoryDelta": [],
                        }
                    ]
                },
                ensure_ascii=False,
            ),
            "stop",
        )

    rep = generate_scripts_for_day_plan(cfg.db_path, day, rev, provider_fn=v3_provider)
    assert rep.total_lines == 2

    insp_l1 = inspect_line(cfg.db_path, "L11-L01")
    insp_l2 = inspect_line(cfg.db_path, "L11-L02")
    # Line 1 (casual banter) MUST have ZERO factEvidence; Line 2 MUST have ONLY B.f9!
    assert len(insp_l1["factEvidence"]) == 0
    assert [e["fact_version_id"] for e in insp_l2["factEvidence"]] == ["B.f9"]
    assert insp_l2["factEvidence"][0]["target_music_event_id"] == "M12"
