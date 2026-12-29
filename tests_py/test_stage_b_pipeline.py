from __future__ import annotations

import json
import zipfile
from pathlib import Path

import pytest

from server.db import connect_db, db_session, init_db
from server.deepseek_editor import (
    generate_scripts_for_day_plan,
    rewrite_single_line,
)
from server.jobs import acquire_or_reuse_job, complete_job, fail_job
from server.pools import add_all_playable_tracks_to_pool, import_pool_metadata
from server.scanner import scan_music_library
from server.scheduler import SAMPLE_RATE_48K, compute_service_day_bounds, generate_day_plan
from server.synth_test_audio import generate_test_music_track, generate_voice_cadence_clip
from server.tts_exchange import export_tts_packages, import_tts_zip


def _seed_library(tmp_path: Path, count: int = 8) -> tuple[Path, Path]:
    music_dir = tmp_path / "music"
    db_path = tmp_path / "state" / "radio.sqlite3"
    music_dir.mkdir(parents=True, exist_ok=True)
    # Create synthetic tracks with varied lengths (~3-5 minutes represented accurately via DB durations
    # or fast short WAVs scaled in DB for quick 24h virtual-clock testing)
    for i in range(count):
        wav = music_dir / f"track_{i:02d}.wav"
        generate_test_music_track(wav, duration_sec=2.0 + (i % 3) * 0.5, root_hz=240.0 + i * 20, tempo_bpm=72 + i * 4)
    scan_music_library(music_dir, db_path)
    # Give tracks realistic 3-5 minute sample durations in DB for 24h scheduling test
    with db_session(db_path) as conn:
        rows = conn.execute("SELECT id, rel_path FROM tracks ORDER BY rel_path ASC").fetchall()
        for idx, r in enumerate(rows):
            dur_sec = 180 + idx * 25
            conn.execute(
                "UPDATE tracks SET duration_samples_48k = ?, title = ?, artist = ? WHERE id = ?",
                (dur_sec * SAMPLE_RATE_48K, f"曲目 {idx + 1}", f"艺人 {(idx % 4) + 1}", r["id"]),
            )
    return music_dir, db_path


def _build_valid_tts_zip(
    pack_request_json: Path,
    out_zip: Path,
    work_dir: Path,
    publishable: bool = True,
    corrupt_path_traversal: bool = False,
    drop_last_line: bool = False,
    duplicate_first_id: bool = False,
    mutate_first_text: bool = False,
    wrong_seed: int | None = None,
) -> Path:
    req = json.loads(pack_request_json.read_text(encoding="utf-8"))
    lines = list(req["lines"])
    if drop_last_line and len(lines) > 1:
        lines = lines[:-1]

    cues = []
    wav_files: list[tuple[str, Path]] = []
    cursor_ms = 0
    for idx, item in enumerate(lines):
        cid = lines[0]["id"] if (duplicate_first_id and idx == 1) else item["id"]
        txt = "被篡改的旧稿文本" if (mutate_first_text and idx == 0) else item["text"]
        fname = f"{idx + 1:03d}.wav"
        clip_path = work_dir / f"gen_{idx}_{fname}"
        generate_voice_cadence_clip(clip_path, duration_ms=1400, pitch_hz=280.0)
        cues.append(
            {
                "id": cid,
                "file": fname,
                "displayText": txt,
                "ttsText": txt,
                "startMs": cursor_ms,
                "speechEndMs": cursor_ms + 1400,
                "durationMs": 1400,
            }
        )
        wav_files.append((fname, clip_path))
        cursor_ms += 1400 + int(req.get("gap_ms", 480))

    cues_doc = {
        "sampleRate": 24000,
        "durationMs": cursor_ms,
        "gapMs": req.get("gap_ms", 480),
        "referenceId": "test-ref-v1",
        "seed": wrong_seed if wrong_seed is not None else req.get("seed", 713),
        "voice": "sandrone-test-v1",
        "publishable": publishable,
        "cues": cues,
    }
    with zipfile.ZipFile(out_zip, "w") as zf:
        zf.writestr("request.json", pack_request_json.read_text(encoding="utf-8"))
        zf.writestr("cues.json", json.dumps(cues_doc, ensure_ascii=False))
        for fname, path in wav_files:
            zf.write(path, arcname=fname)
        if corrupt_path_traversal:
            zf.writestr("../evil.wav", b"nope")
    return out_zip


def test_pool_import_preview_and_vocal_protection(tmp_path: Path):
    _, db_path = _seed_library(tmp_path, count=3)
    meta_json = tmp_path / "pool_meta.json"
    meta_json.write_text(
        json.dumps(
            [
                {"rel_path": "track_00.wav", "weight": 2.0, "is_vocal": True, "intro_safe_ms": 5000, "mood": "warm"},
                {"rel_path": "track_01.wav", "weight": 1.2, "is_vocal": False, "intro_safe_ms": 3500, "favorite": True},
                {"rel_path": "nonexistent.wav", "weight": 1.0},
            ],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    # Dry-run preview does NOT write to DB
    preview = import_pool_metadata(db_path, "main-pool", meta_json, preview_only=True)
    assert preview.matched == 2
    assert preview.unmatched_paths == ["nonexistent.wav"]
    assert preview.applied is False
    # Vocal track MUST have intro_safe_ms forced to 0
    assert preview.rows[0]["intro_safe_ms"] == 0
    assert preview.rows[1]["intro_safe_ms"] == 3500

    # Apply writes to DB
    applied = import_pool_metadata(db_path, "main-pool", meta_json, preview_only=False)
    assert applied.applied is True
    conn = connect_db(db_path)
    try:
        cnt = conn.execute("SELECT COUNT(*) AS n FROM pool_members WHERE pool_id = 'main-pool'").fetchone()["n"]
        assert cnt == 2
    finally:
        conn.close()


def test_deterministic_24h_plan_exact_samples_no_gaps_and_no_history_pollution(tmp_path: Path):
    _, db_path = _seed_library(tmp_path, count=10)
    add_all_playable_tracks_to_pool(db_path, "winter-pool")

    _, _, expected_samples = compute_service_day_bounds("2026-12-30", "Asia/Shanghai")
    assert expected_samples == 4_147_200_000  # Exact 86,400,000ms at 48kHz

    plan1 = generate_day_plan(db_path, "CH0713", "2026-12-30", "winter-pool", revision="r001", speech_budget_sec=1200)
    plan2 = generate_day_plan(db_path, "CH0713", "2026-12-30", "winter-pool", revision="r002", speech_budget_sec=1200)

    assert plan1.seed == plan2.seed
    assert plan1.total_duration_samples_48k == expected_samples
    assert plan1.estimated_speech_sec <= 1200
    assert plan1.music_events > 100
    assert plan1.speech_events > 10

    # Verify zero gaps, zero overlaps, and pre-planning NEVER wrote to play_history
    conn = connect_db(db_path)
    try:
        evs = conn.execute(
            "SELECT * FROM plan_events WHERE service_date = '2026-12-30' AND revision = 'r001' ORDER BY seq ASC"
        ).fetchall()
        assert evs[0]["start_sample"] == 0
        assert evs[-1]["end_sample"] == expected_samples
        for i in range(1, len(evs)):
            assert evs[i]["start_sample"] == evs[i - 1]["end_sample"]
            assert evs[i]["end_sample"] > evs[i]["start_sample"]

        hist_count = conn.execute("SELECT COUNT(*) AS n FROM play_history").fetchone()["n"]
        assert hist_count == 0
    finally:
        conn.close()


def test_deepseek_fault_injection_retry_degrade_and_single_line_rewrite(tmp_path: Path):
    _, db_path = _seed_library(tmp_path, count=6)
    add_all_playable_tracks_to_pool(db_path, "winter-pool")
    generate_day_plan(db_path, "CH0713", "2026-12-30", "winter-pool", revision="r001", speech_budget_sec=120)

    # Fault-injecting provider: blank JSON on 1st call, hallucinated trackId on 2nd call -> degrades cleanly to music_only
    calls = {"n": 0}

    def faulty_provider(_sp, payload, _fb):
        calls["n"] += 1
        if calls["n"] == 1:
            return "   ", "stop"  # Blank content!
        # Return hallucinated trackId and banned cliche
        bad_slots = [
            {
                "slotId": s["slotId"],
                "decision": "speak",
                "trackId": "trk-HALLUCINATED-999",
                "teaser": "bad",
                "lines": [{"displayText": "各位听众大家好！", "ttsText": "各位听众大家好！"}],
                "direction": {},
                "factIds": ["fact-DOES-NOT-EXIST"],
                "memory": "",
            }
            for s in payload["slots"]
        ]
        return json.dumps({"slots": bad_slots}, ensure_ascii=False), "stop"

    report_bad = generate_scripts_for_day_plan(db_path, "2026-12-30", "r001", provider_fn=faulty_provider)
    assert report_bad.retried_slots == report_bad.total_slots
    assert report_bad.degraded_to_music_only == report_bad.total_slots
    assert report_bad.total_lines == 0

    # Now run clean fixture provider
    report_ok = generate_scripts_for_day_plan(db_path, "2026-12-30", "r001")
    assert report_ok.total_lines >= 4
    assert report_ok.degraded_to_music_only == 0

    # Export TTS packs, import valid ZIP, then edit ONLY 1 line -> other takes remain voiced!
    exchange_dir = tmp_path / "exchange"
    state_dir = tmp_path / "state"
    work_dir = tmp_path / "work"
    work_dir.mkdir(parents=True, exist_ok=True)

    exp1 = export_tts_packages(db_path, exchange_dir, "2026-12-30", "r001")
    assert len(exp1.packs) == 1
    pack = exp1.packs[0]

    # Security & integrity rejection tests:
    # 1. Path traversal rejected
    bad_zip_trav = _build_valid_tts_zip(pack.request_json_path, work_dir / "trav.zip", work_dir, corrupt_path_traversal=True)
    with pytest.raises(ValueError, match="Unsafe ZIP member"):
        import_tts_zip(db_path, exchange_dir, state_dir, pack.job_id, bad_zip_trav)

    # 2. Missing line rejected
    bad_zip_miss = _build_valid_tts_zip(pack.request_json_path, work_dir / "miss.zip", work_dir, drop_last_line=True)
    with pytest.raises(ValueError, match="Missing expected lines"):
        import_tts_zip(db_path, exchange_dir, state_dir, pack.job_id, bad_zip_miss)

    # 3. Duplicate ID rejected
    bad_zip_dup = _build_valid_tts_zip(pack.request_json_path, work_dir / "dup.zip", work_dir, duplicate_first_id=True)
    with pytest.raises(ValueError, match="Duplicate cue id"):
        import_tts_zip(db_path, exchange_dir, state_dir, pack.job_id, bad_zip_dup)

    # 4. Stale scriptHash rejected
    bad_zip_stale = _build_valid_tts_zip(pack.request_json_path, work_dir / "stale.zip", work_dir, mutate_first_text=True)
    with pytest.raises(ValueError, match="Stale scriptHash"):
        import_tts_zip(db_path, exchange_dir, state_dir, pack.job_id, bad_zip_stale)

    # 5. publishable=false rejected when require_publishable=True
    unpub_zip = _build_valid_tts_zip(pack.request_json_path, work_dir / "unpub.zip", work_dir, publishable=False)
    with pytest.raises(ValueError, match="publishable=false"):
        import_tts_zip(db_path, exchange_dir, state_dir, pack.job_id, unpub_zip, require_publishable=True)

    # 6. Valid ZIP succeeds
    ok_zip = _build_valid_tts_zip(pack.request_json_path, work_dir / "ok.zip", work_dir, publishable=True)
    imp = import_tts_zip(db_path, exchange_dir, state_dir, pack.job_id, ok_zip, require_publishable=True, local_reviewer="owner")
    assert imp.imported_lines == pack.line_count
    assert imp.all_plan_lines_voiced is True

    # 7. Single-line manual rewrite invalidates ONLY that 1 line; re-export exports ONLY 1 line!
    req_data = json.loads(pack.request_json_path.read_text(encoding="utf-8"))
    first_line_id = req_data["lines"][0]["id"]
    rew = rewrite_single_line(db_path, first_line_id, "把茶杯往左挪了一点。", "把茶杯往左挪了一点。")
    assert rew["invalidatedTake"] is True

    exp2 = export_tts_packages(db_path, exchange_dir, "2026-12-30", "r001")
    assert exp2.exported_lines == 1
    assert len(exp2.packs) == 1
    assert exp2.packs[0].line_count == 1


def test_job_idempotency_and_crash_recovery(tmp_path: Path):
    db_path = tmp_path / "state" / "radio.sqlite3"
    init_db(db_path)

    j1 = acquire_or_reuse_job(db_path, "2026-12-30", "r001", "script", "hash-abc")
    assert j1.already_completed is False
    assert j1.attempts == 1

    # Simulate crash/failure -> retry resumes with attempts=2
    fail_job(db_path, j1, "transient timeout")
    j2 = acquire_or_reuse_job(db_path, "2026-12-30", "r001", "script", "hash-abc")
    assert j2.job_id == j1.job_id
    assert j2.attempts == 2
    assert j2.already_completed is False

    # Complete -> subsequent call reuses completed job without re-running!
    complete_job(db_path, j2, {"lines": 12})
    j3 = acquire_or_reuse_job(db_path, "2026-12-30", "r001", "script", "hash-abc")
    assert j3.already_completed is True
    assert j3.job_id == j1.job_id
