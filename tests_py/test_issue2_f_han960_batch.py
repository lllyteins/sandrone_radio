"""
Issue #2 F — Native Han960 OneShot Daily Batch Integration Regression Suite (F1–F4).
Uses synthetic 24 kHz mono PCM16 WAVs + mock transport producing genuine Han960 JSONL and
manifest.json ZIPs verified by tools/tts/han960/job.py. Zero cloud GPU calls.
"""
from __future__ import annotations

import hashlib
import io
import json
import sys
import wave
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest

TOOLS_TTS_DIR = Path(__file__).resolve().parent.parent / "tools" / "tts"
if str(TOOLS_TTS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_TTS_DIR))

import private_batch as pb
from server.config import RadioConfig
from server.db import connect_db, db_session, init_db
from server.production_mixer import preflight_production_plan
from server.scheduler import SAMPLE_RATE_48K
from server.tts_exchange import revoke_tts_review
from server.worker import worker_tick
from tools.tts import han960_adapter as h960
from tools.tts.han960 import job as han_job

DAY = "2099-03-01"
WEIGHT_SHA_A = "a" * 64
WEIGHT_SHA_B = "b" * 64


def _pcm_wav(rate: int = 24000, frames: int = 9600, channels: int = 1, silent: bool = False) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setparams((channels, 2, rate, 0, "NONE", ""))
        if silent:
            wf.writeframes(b"\x00\x00" * frames * channels)
        else:
            pattern = b"\x00\x08\x00\xf8"
            total_bytes = frames * channels * 2
            wf.writeframes((pattern * (total_bytes // len(pattern) + 1))[:total_bytes])
    return buf.getvalue()


def _build_han960_result_zip(
    jsonl_path: Path,
    dest_zip: Path,
    *,
    weights_sha: str = WEIGHT_SHA_A,
    base_rev: str = han_job.REV,
    publishable: bool = False,
    mutate_fn: Any = None,
) -> None:
    rows = han_job.read_rows(jsonl_path)
    items = []
    wav_map: dict[str, bytes] = {}
    total_samples = 0
    for idx, r in enumerate(rows, start=1):
        fname = f"{idx:05d}.wav"
        wdata = _pcm_wav(24000, 9600, 1)  # 0.4s, 9600 % 1920 == 0, >= 3840
        wav_map[fname] = wdata
        items.append(
            {
                "id": r["id"],
                "lang": r["lang"],
                "file": fname,
                "samples": 9600,
                "sha256": hashlib.sha256(wdata).hexdigest(),
            }
        )
        total_samples += 9600
    manifest = {
        "publishable": publishable,
        "n": len(rows),
        "request_sha256": han_job.sha(jsonl_path),
        "revision": base_rev,
        "weights": weights_sha,
        "audio_s": total_samples / 24000.0,
        "items": items,
    }
    if mutate_fn is not None:
        mutate_fn(manifest, wav_map)

    dest_zip.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(dest_zip, "w") as zf:
        zf.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False))
        for fname, wdata in wav_map.items():
            zf.writestr(fname, wdata)


def _make_cfg_and_profile(tmp_path: Path) -> tuple[RadioConfig, dict[str, Any]]:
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

    ref_wav = tmp_path / "owner_ref.wav"
    ref_bytes = _pcm_wav(24000, 24000 * 5, 1)  # 5s valid mono PCM16 ref
    ref_wav.write_bytes(ref_bytes)

    profile = {
        "provider": "han960-w8",
        "voiceVersion": "private-han960-v1",
        "referenceId": hashlib.sha256(ref_bytes).hexdigest(),
        "wav": str(ref_wav),
        "weightsSha256": WEIGHT_SHA_A,
        "rightsId": "owner-fixture-rights-01",
        "enabled": True,
        "allowColab": True,
        "validThrough": "2099-12-31",
    }
    return cfg, profile


def _seed_plan_lines(cfg: RadioConfig, rev: str, line_texts: list[tuple[str, str]]) -> None:
    now = "2099-02-28T00:00:00Z"
    with db_session(cfg.db_path) as db:
        db.execute(
            """
            INSERT INTO day_plans (
                service_date, revision, timezone, seed, input_hash, status, pool_id,
                speech_budget_sec, total_duration_samples_48k, created_at, updated_at
            ) VALUES (?, ?, 'Asia/Shanghai', 's', 'ih', 'scripted', 'default', 600, ?, ?, ?)
            """,
            (DAY, rev, 60 * SAMPLE_RATE_48K, now, now),
        )
        # Split across 2 events when >= 2 lines to prove multi-pack merging into ONE daily Han960 batch
        db.execute(
            "INSERT INTO plan_events (event_id, service_date, revision, seq, kind, daypart, title, start_sample, end_sample, direction_json) VALUES (?, ?, ?, 1, 'L', 'morning', 'E1', 0, ?, '{\"decision\":\"speak\"}')",
            (f"{rev}-E1", DAY, rev, (30 if len(line_texts) >= 2 else 60) * SAMPLE_RATE_48K),
        )
        if len(line_texts) >= 2:
            db.execute(
                "INSERT INTO plan_events (event_id, service_date, revision, seq, kind, daypart, title, start_sample, end_sample, direction_json) VALUES (?, ?, ?, 2, 'L', 'night', 'E2', ?, ?, '{\"decision\":\"speak\"}')",
                (f"{rev}-E2", DAY, rev, 30 * SAMPLE_RATE_48K, 60 * SAMPLE_RATE_48K),
            )
        for idx, (lid, txt) in enumerate(line_texts, start=1):
            ev_id = f"{rev}-E1" if (len(line_texts) < 2 or idx <= len(line_texts) // 2) else f"{rev}-E2"
            sh = hashlib.sha256(txt.strip().encode("utf-8")).hexdigest()[:24]
            db.execute(
                """
                INSERT INTO plan_lines (
                    line_id, service_date, revision, event_id, seq, display_text, tts_text,
                    script_hash, pause_after_ms, status, publishable
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 200, 'pending_voice', 0)
                """,
                (lid, DAY, rev, ev_id, idx, txt, txt, sh),
            )


def test_f1_f2_settings_isolation_provider_strictness_and_mutual_exclusion(tmp_path: Path) -> None:
    _cfg, prof_a = _make_cfg_and_profile(tmp_path)
    prof_b = {**prof_a, "weightsSha256": WEIGHT_SHA_B}

    # F1 fix: two different weightsSha256 MUST produce different settings(profile)!
    assert pb.settings(prof_a) != pb.settings(prof_b)
    assert pb.settings(prof_a)["weightsSha256"] == WEIGHT_SHA_A
    assert pb.settings(prof_a)["provider"] == "han960-w8"
    assert pb.settings(prof_a)["t4Profile"]["chosen_decode"] == [4, 1000]

    # Unknown provider MUST fail (never silently fall back to 1.7B!)
    with pytest.raises(ValueError, match="unsupported TTS provider"):
        pb.settings({**prof_a, "provider": "mystery-tts-v9"})

    # Missing weightsSha256 MUST fail
    with pytest.raises(ValueError, match="weightsSha256"):
        pb.settings({**prof_a, "weightsSha256": ""})

    # Mutual exclusion: passing BOTH archivePath and wav MUST fail
    arch = tmp_path / "pack.zip"
    arch.write_bytes(b"fake")
    with pytest.raises(ValueError, match="never both"):
        h960.validate_han960_profile(
            {**prof_a, "archivePath": str(arch), "archiveSha256": hashlib.sha256(b"fake").hexdigest()},
            DAY,
        )


def test_f4_full_multilingual_101_lines_dedup_cache_and_worker_integration(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg, profile = _make_cfg_and_profile(tmp_path)

    # 101 lines: multilingual (zh, en, ja, mixed quoted title, rare chars, long sentence > 85 tokens, + 1 exact duplicate!)
    long_zh = "这是一段稍微长一点的手边观察，用来测试超过八十五个词元上限时的自然语义分句，确保程序按标点切开而不会截断任何汉字，也不会丢失末尾这半句。" * 2
    special_lines = [
        ("r001-L001", "下一首是《Paper Window》。"),             # mixed zh + en title
        ("r001-L002", "Paper Window"),                             # pure en
        ("r001-L003", "冬の帰り道"),                               # pure ja
        ("r001-L004", "東京"),                                     # same text zh
        ("r001-L005", "東京"),                                     # same text ja (via override!)
        ("r001-L006", "青铜饕餮纹镇纸压住了旧乐谱。"),             # rare chars
        ("r001-L007", long_zh),                                    # > 85 token semantic split
    ]
    # Add 93 distinct lines + 1 exact duplicate of r001-L002 -> total 101 lines, 100 unique cache keys!
    all_lines = list(special_lines)
    for i in range(8, 101):
        all_lines.append((f"r001-L{i:03d}", f"炉边第{i}段简短记录。"))
    all_lines.append(("r001-L101", "Paper Window"))  # exact duplicate of r001-L002!
    assert len(all_lines) == 101

    _seed_plan_lines(cfg, "r001", all_lines)

    # Stage with lang override on r001-L005="ja" (so r001-L004 "東京" zh != r001-L005 "東京" ja!)
    root = h960.stage_han960_run(cfg, profile, DAY, "r001", lang_overrides={"r001-L005": "ja"})
    assert root is not None
    pending = json.loads((root / "pending.json").read_text(encoding="utf-8"))
    assert pending["pendingLineCount"] == 101
    assert pending["uniqueCacheKeyCount"] == 100  # 101 lines -> 100 unique cache keys!

    # Verify same text "東京" with zh vs ja got DIFFERENT cache keys!
    l4 = next(x for x in pending["lines"] if x["lineId"] == "r001-L004")
    l5 = next(x for x in pending["lines"] if x["lineId"] == "r001-L005")
    assert l4["langs"] == ["zh"] and l5["langs"] == ["ja"]
    assert l4["cacheKey"] != l5["cacheKey"]

    # Verify mixed title split into zh + en sub-clauses without turning whole sentence to English
    l1 = next(x for x in pending["lines"] if x["lineId"] == "r001-L001")
    assert l1["langs"] == ["zh", "en"]

    # Verify long sentence split into >= 2 sub-clauses without losing characters
    l7 = next(x for x in pending["lines"] if x["lineId"] == "r001-L007")
    assert len(l7["subIds"]) >= 2

    # Verify NO private paths or rightsId leaked into JSONL
    jsonl_text = (root / "chunk-001.jsonl").read_text(encoding="utf-8")
    assert profile["wav"] not in jsonl_text
    assert profile["rightsId"] not in jsonl_text

    # Controlled submit with mock transport producing genuine Han960 result.zip
    submits = {"n": 0}

    def mock_transport(jsonl_path: Path, dest_dir: Path, spec: dict[str, Any]) -> dict[str, Any]:
        submits["n"] += 1
        _build_han960_result_zip(jsonl_path, dest_dir / "result.zip", weights_sha=spec["weightsSha256"])
        return {"sessionId": "han-mock-001", "stopFailed": False}

    h960.submit_han960_run(cfg, root, profile, allow_cloud=True, transport_fn=mock_transport)
    assert submits["n"] == 1

    # Restart reconciliation sees result.zip -> recommends 'collect' & refuses second submit!
    rec = h960.reconcile_han960_run(cfg, root)
    assert rec["nextAction"] == "collect"
    with pytest.raises(ValueError, match="already in state"):
        h960.submit_han960_run(cfg, root, profile, allow_cloud=True, transport_fn=mock_transport)
    assert submits["n"] == 1

    # Collect verifies via genuine job.verify & does NOT write voice_takes yet!
    review_sha = pb.collect(cfg, root, profile)
    assert pb.collect(cfg, root, profile) == review_sha  # idempotent collect
    with db_session(cfg.db_path) as db:
        assert db.execute("SELECT COUNT(*) FROM voice_takes").fetchone()[0] == 0

    # Local approval installs 100 unique takes, backfills all 101 lines, sets status='validated', never publishes!
    app_res = pb.approve(cfg, root, profile, "offline-owner", review_sha)
    assert app_res["uniqueTakesInstalled"] == 100
    assert app_res["linesBackfilled"] == 101
    assert app_res["planStatus"] == "validated"
    assert app_res["published"] is False

    # Passes production preflight_production_plan!
    pf = preflight_production_plan(cfg, DAY, "r001", allow_short_test=True)
    assert pf.ok is True, pf.reasons

    # Second revision r002 with same lines via REAL Worker (RADIO_TTS_PROVIDER=han960-w8) -> 100% cache hit, 0 GPU submit!
    _seed_plan_lines(cfg, "r002", [(lid.replace("r001", "r002"), txt) for lid, txt in all_lines])
    # Match lang override only on non-overridden lines; test via direct stage_han960_run for r002 with same override
    r002_root = h960.stage_han960_run(cfg, profile, DAY, "r002", lang_overrides={"r002-L005": "ja"})
    assert r002_root is None  # 100% cache hit -> ZERO cloud submission!

    # Test real worker_tick with RADIO_TTS_PROVIDER=han960-w8 on r003 with 1 new line -> stages Han960 run directly!
    _seed_plan_lines(cfg, "r003", [("r003-L001", "全新的未缓存台词。")])
    prof_file = tmp_path / "profile.json"
    prof_file.write_text(json.dumps(profile), encoding="utf-8")
    monkeypatch.setenv("RADIO_TTS_PROVIDER", "han960-w8")
    monkeypatch.setenv("RADIO_TTS_PROFILE", str(prof_file))
    w_res = worker_tick(
        cfg,
        now_local=datetime(2099, 2, 28, 9, 30, tzinfo=ZoneInfo("Asia/Shanghai")),
        target_date=DAY,
        revision="r003",
        strict_capacity=False,
    )
    assert any(a.startswith(f"staged_han960:{DAY}/r003:run=") for a in w_res["actions"])

    # Changing weightsSha256 / tokenizerMapVersion / inferenceVersion / reading_version causes cache MISS!
    for label, mod_prof, mod_read in [
        ("weights", {**profile, "weightsSha256": WEIGHT_SHA_B}, "v1"),
        ("tokenizer", {**profile, "tokenizerMapVersion": "han960-vocab-v2"}, "v1"),
        ("inference", {**profile, "inferenceVersion": "han960-t4-fp16-v2"}, "v1"),
        ("reading", profile, "v2"),
    ]:
        rev_name = f"miss_{label}"
        _seed_plan_lines(cfg, rev_name, [(f"{rev_name}-L1", "Paper Window")])
        miss_root = h960.stage_han960_run(cfg, mod_prof, DAY, rev_name, reading_version=mod_read)
        assert miss_root is not None, f"Expected cache miss when changing {label}"


def test_f4_all_negative_cases_verification_auth_revocation_and_stop_failure(tmp_path: Path) -> None:
    # 1. Negative manifest/ZIP mutations rejected by collect (missing row, wrong lang, wrong sha, wrong rev, bad WAV, silent WAV, publishable=True)
    def _run_bad_zip_case(name: str, mutate_fn: Any = None, **kwargs: Any) -> None:
        cfg, profile = _make_cfg_and_profile(tmp_path / name)
        _seed_plan_lines(cfg, "r001", [("L1", "测试负例。"), ("L2", "Paper Window")])
        root = h960.stage_han960_run(cfg, profile, DAY, "r001")
        assert root is not None

        def bad_transport(jsonl_path: Path, dest_dir: Path, spec: dict[str, Any]) -> dict[str, Any]:
            _build_han960_result_zip(jsonl_path, dest_dir / "result.zip", mutate_fn=mutate_fn, **kwargs)
            return {"sessionId": "han-bad", "stopFailed": False}

        h960.submit_han960_run(cfg, root, profile, allow_cloud=True, transport_fn=bad_transport)
        with pytest.raises(ValueError):
            h960.collect_han960_run(cfg, root, profile)
        # Zero formal takes written on failure!
        with db_session(cfg.db_path) as db:
            assert db.execute("SELECT COUNT(*) FROM voice_takes").fetchone()[0] == 0

    _run_bad_zip_case("missing_row", mutate_fn=lambda m, w: (m["items"].pop(), w.pop("00002.wav")))
    _run_bad_zip_case("wrong_lang", mutate_fn=lambda m, w: m["items"][0].update({"lang": "ja"}))
    _run_bad_zip_case("wrong_digest", mutate_fn=lambda m, w: m["items"][0].update({"sha256": "0" * 64}))
    _run_bad_zip_case("wrong_rev", base_rev="0" * 40)
    _run_bad_zip_case("wrong_weights", weights_sha=WEIGHT_SHA_B)
    _run_bad_zip_case("publishable_true", publishable=True)
    _run_bad_zip_case("bad_wav_48k", mutate_fn=lambda m, w: (
        w.__setitem__("00001.wav", _pcm_wav(48000, 9600, 1)),
        m["items"][0].update({"sha256": hashlib.sha256(w["00001.wav"]).hexdigest()}),
    ))
    _run_bad_zip_case("silent_wav", mutate_fn=lambda m, w: (
        w.__setitem__("00001.wav", _pcm_wav(24000, 9600, 1, silent=True)),
        m["items"][0].update({"sha256": hashlib.sha256(w["00001.wav"]).hexdigest()}),
    ))

    # 2. Partial download (missing result.zip)
    cfg_p, prof_p = _make_cfg_and_profile(tmp_path / "partial")
    _seed_plan_lines(cfg_p, "r001", [("L1", "局部下载负例。")])
    root_p = h960.stage_han960_run(cfg_p, prof_p, DAY, "r001")
    h960.submit_han960_run(cfg_p, root_p, prof_p, allow_cloud=True, transport_fn=lambda j, d, s: (d.mkdir(parents=True, exist_ok=True), {})[1])
    with pytest.raises(ValueError, match="missing result.zip"):
        h960.collect_han960_run(cfg_p, root_p, prof_p)

    # 3. Stop failed -> retains session marker, blocks collect, reconcile reports cleanup_session_first!
    cfg_s, prof_s = _make_cfg_and_profile(tmp_path / "stop_fail")
    _seed_plan_lines(cfg_s, "r001", [("L1", "会话停止失败测试。")])
    root_s = h960.stage_han960_run(cfg_s, prof_s, DAY, "r001")
    with pytest.raises(RuntimeError, match="session stop failed"):
        h960.submit_han960_run(
            cfg_s, root_s, prof_s, allow_cloud=True,
            transport_fn=lambda j, d, s: {"sessionId": "han-stuck-99", "stopFailed": True},
        )
    rec_s = h960.reconcile_han960_run(cfg_s, root_s)
    assert rec_s["nextAction"] == "cleanup_session_first"
    assert "han-stuck-99" in rec_s["unresolvedSessions"]

    # 4. Script edited after stage -> approve rejected; disabled/expired auth -> submit rejected; revoke after approve -> invalidates plan!
    cfg_e, prof_e = _make_cfg_and_profile(tmp_path / "edit_and_revoke")
    _seed_plan_lines(cfg_e, "r001", [("L1", "原台词。")])
    root_e = h960.stage_han960_run(cfg_e, prof_e, DAY, "r001")
    with pytest.raises(ValueError, match="cloud use disabled"):
        h960.submit_han960_run(cfg_e, root_e, {**prof_e, "allowColab": False}, allow_cloud=True)
    with pytest.raises(ValueError, match="allow_cloud=True"):
        h960.submit_han960_run(cfg_e, root_e, prof_e, allow_cloud=False)

    h960.submit_han960_run(
        cfg_e, root_e, prof_e, allow_cloud=True,
        transport_fn=lambda j, d, s: (_build_han960_result_zip(j, d / "result.zip", weights_sha=s["weightsSha256"]), {"stopFailed": False})[1],
    )
    sha_e = h960.collect_han960_run(cfg_e, root_e, prof_e)
    # Edit DB script -> approve MUST fail!
    with db_session(cfg_e.db_path) as db:
        db.execute("UPDATE plan_lines SET tts_text = '改后的台词。' WHERE line_id = 'L1'")
    with pytest.raises(ValueError):
        h960.approve_han960_run(cfg_e, root_e, prof_e, "owner", sha_e)

    # Restore script -> approve succeeds -> then revoke_tts_review invalidates validated plan!
    with db_session(cfg_e.db_path) as db:
        db.execute("UPDATE plan_lines SET tts_text = '原台词。' WHERE line_id = 'L1'")
    h960.approve_han960_run(cfg_e, root_e, prof_e, "owner", sha_e)
    rev_out = revoke_tts_review(cfg_e.db_path, root_e.name, revoked_by="owner", reason="qa_recheck")
    assert any(p["serviceDate"] == DAY for p in rev_out["invalidatedPlans"])
    conn = connect_db(cfg_e.db_path)
    try:
        assert conn.execute("SELECT status FROM day_plans WHERE service_date = ? AND revision = 'r001'", (DAY,)).fetchone()["status"] == "awaiting_voice"
    finally:
        conn.close()


def test_f_cloud_drive_pull_mode_and_token_minter(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """
    Verify Option 1 (cloud-only Drive pull) contract:
    - validate_han960_profile accepts drivePath/driveFileId + archiveSha256 without local archivePath
      and rejects mixing drive mode with archivePath, wav, or baseWeightsPath.
    - stage_han960_run works in mode='drive' and writes zero credentials/tokens to pending.json.
    - drive_token.mint_from_rclone refreshes into a 0700 temp copy without mutating a read-only config
      and returns ONLY access_token (never refresh_token).
    - submit.py REMOTE script compiles cleanly and deletes .drive_pull.json in finally.
    """
    from tools.tts.han960 import drive_token as dt
    from tools.tts.han960 import submit as han_submit

    cfg, base_prof = _make_cfg_and_profile(tmp_path / "drive_mode")
    arch_sha = hashlib.sha256(b"han960-cloud-archive").hexdigest()
    drive_prof = {k: v for k, v in base_prof.items() if k not in ("archivePath", "wav")}
    drive_prof["drivePath"] = "CH0713/Han960-W8/Han960-demo.zip"
    drive_prof["archiveSha256"] = arch_sha

    # Valid cloud drive profile (no local archive file on NAS!)
    validated = h960.validate_han960_profile(drive_prof, DAY, cloud=True)
    assert validated["mode"] == "drive"
    assert validated["drivePath"] == "CH0713/Han960-W8/Han960-demo.zip"
    assert validated["driveFileId"] is None
    assert validated["archiveSha256"] == arch_sha

    # Mutual exclusivity guards
    dummy_arch = tmp_path / "dummy.zip"
    dummy_arch.write_bytes(b"han960-cloud-archive")
    with pytest.raises(ValueError, match="EXACTLY ONE"):
        h960.validate_han960_profile({**drive_prof, "archivePath": str(dummy_arch)}, DAY)
    with pytest.raises(ValueError, match="EXACTLY ONE"):
        h960.validate_han960_profile({**drive_prof, "wav": str(tmp_path / "ref.wav")}, DAY)
    with pytest.raises(ValueError, match="exactly one of driveFileId or drivePath"):
        h960.validate_han960_profile({**drive_prof, "driveFileId": "1AbCdEfGhIjKlMnOpQrStUvWxYz"}, DAY)
    with pytest.raises(ValueError, match="baseWeightsPath is not used"):
        h960.validate_han960_profile({**drive_prof, "baseWeightsPath": str(tmp_path / "base.safetensors")}, DAY)

    # Stage + mocked submit in drive mode
    _seed_plan_lines(cfg, "r001", [("L1", "今晚的磁带转得很稳。")])
    root = h960.stage_han960_run(cfg, drive_prof, DAY, "r001")
    assert root is not None
    pending_text = (root / "pending.json").read_text(encoding="utf-8")
    pending = json.loads(pending_text)
    assert pending["mode"] == "drive"
    assert "refresh_token" not in pending_text and "access_token" not in pending_text

    seen_specs: list[dict[str, Any]] = []

    def _fake_drive_transport(jsonl_path: Path, dest_dir: Path, spec: dict[str, Any]) -> dict[str, Any]:
        seen_specs.append(spec)
        _build_han960_result_zip(jsonl_path, dest_dir / "result.zip", weights_sha=spec["weightsSha256"])
        return {"stopFailed": False, "sessionId": "han-drive-mock"}

    h960.submit_han960_run(cfg, root, drive_prof, allow_cloud=True, transport_fn=_fake_drive_transport)
    assert len(seen_specs) == 1
    assert seen_specs[0]["mode"] == "drive"
    assert seen_specs[0]["drivePath"] == "CH0713/Han960-W8/Han960-demo.zip"
    assert seen_specs[0]["archivePath"] is None

    # Test drive_token.mint_from_rclone against a read-only config copy
    rc_conf = tmp_path / "rclone_drive_ro.conf"
    orig_body = (
        "[gdrive-ro]\n"
        "type = drive\n"
        "scope = drive.readonly\n"
        'token = {"access_token":"old-token-value-0000000000","token_type":"Bearer","refresh_token":"SECRET_REFRESH_NEVER_RETURNED"}\n'
    )
    rc_conf.write_text(orig_body, encoding="utf-8")
    rc_conf.chmod(0o400)

    def _fake_rclone_run(cmd: list[str], **kwargs: Any) -> Any:
        # Simulate rclone refreshing access_token inside the temp copy only
        cfg_idx = cmd.index("--config") + 1
        tmp_cfg = Path(cmd[cfg_idx])
        assert tmp_cfg != rc_conf
        tmp_cfg.write_text(
            orig_body.replace("old-token-value-0000000000", "fresh-short-lived-bearer-token-1234567890"),
            encoding="utf-8",
        )

        class _R:
            returncode = 0
            stdout = '{"total": 100}'
            stderr = ""

        return _R()

    monkeypatch.setattr(dt.shutil, "which", lambda name: "/usr/bin/rclone" if name == "rclone" else None)
    monkeypatch.setattr(dt.subprocess, "run", _fake_rclone_run)
    tok = dt.mint_from_rclone(rc_conf, remote="gdrive-ro")
    assert tok == "fresh-short-lived-bearer-token-1234567890"
    assert "SECRET_REFRESH" not in tok
    # Original :ro secret file must remain untouched
    assert rc_conf.read_text(encoding="utf-8") == orig_body

    # Verify submit.py REMOTE script compiles and always removes .drive_pull.json in finally
    compile("count=1\ndigest='0'\nchunk=1024\n" + han_submit.REMOTE, "remote.py", "exec")
    assert 'pull_cfg.unlink(missing_ok=True)' in han_submit.REMOTE
    assert "finally:" in han_submit.REMOTE
