from __future__ import annotations

import json
from pathlib import Path

import pytest

from server.config import load_config
from server.db import connect_db, db_session, init_db
from server.deepseek_editor import generate_scripts_for_day_plan
from server.overlap_mixer import build_audition_tape
from server.pools import add_all_playable_tracks_to_pool
from server.production_mixer import cleanup_old_revisions, preflight_production_plan
from server.scanner import scan_music_library
from server.scheduler import RevisionImmutableError, allocate_next_revision, generate_day_plan
from server.synth_test_audio import generate_test_music_track


def test_iter08e_1_cleanup_never_touches_demo_sandbox_and_deletes_obsolete_formal_rev(tmp_path: Path):
    """08E #1: cleanup ignores demo_sandbox/evergreen/unknown dirs and removes only unreferenced YYYY-MM-DD revisions."""
    cfg = load_config(tmp_path)
    cfg.ensure_dirs()
    init_db(cfg.db_path)

    sandbox = cfg.broadcast_dir / "demo_sandbox" / "2026-12-29" / "r001-demo90s"
    sandbox.mkdir(parents=True)
    (sandbox / "manifest.json").write_text('{"serviceDate":"2026-12-29"}', encoding="utf-8")

    obsolete = cfg.broadcast_dir / "2026-12-28" / "r099"
    obsolete.mkdir(parents=True)
    (obsolete / "manifest.json").write_text('{"serviceDate":"2026-12-28","revision":"r099"}', encoding="utf-8")

    dry = cleanup_old_revisions(cfg, dry_run=True)
    assert "demo_sandbox/2026-12-29" not in dry["candidates"]
    assert "2026-12-28/r099" in dry["candidates"]
    assert dry["removed"] == []

    real = cleanup_old_revisions(cfg, dry_run=False)
    assert "2026-12-28/r099" in real["removed"]
    assert not obsolete.exists()
    assert sandbox.is_dir()


def test_iter08e_2_immutable_revision_forbids_overwrite_and_allocates_r002(tmp_path: Path):
    """08E #2: repeating identical plan returns read-only result; changed inputs on same rev raise RevisionImmutableError."""
    cfg = load_config(tmp_path)
    cfg.ensure_dirs()
    init_db(cfg.db_path)

    generate_test_music_track(cfg.music_dir / "m1.wav", duration_sec=6.0, root_hz=261.6, tempo_bpm=78)
    scan_music_library(cfg.music_dir, cfg.db_path)
    add_all_playable_tracks_to_pool(cfg.db_path, "default")

    p1 = generate_day_plan(cfg.db_path, "CH0713", "2026-12-30", "default", revision="r001", speech_budget_sec=60)
    generate_scripts_for_day_plan(cfg.db_path, "2026-12-30", "r001")

    conn = connect_db(cfg.db_path)
    try:
        orig_lines = conn.execute(
            "SELECT COUNT(*) FROM plan_lines WHERE service_date='2026-12-30' AND revision='r001'"
        ).fetchone()[0]
        assert orig_lines > 0
    finally:
        conn.close()

    # Identical inputs -> returns read-only result WITHOUT wiping plan_lines or resetting status!
    p1_same = generate_day_plan(cfg.db_path, "CH0713", "2026-12-30", "default", revision="r001", speech_budget_sec=60)
    assert p1_same.revision == p1.revision
    conn = connect_db(cfg.db_path)
    try:
        assert conn.execute(
            "SELECT COUNT(*) FROM plan_lines WHERE service_date='2026-12-30' AND revision='r001'"
        ).fetchone()[0] == orig_lines
        assert conn.execute(
            "SELECT status FROM day_plans WHERE service_date='2026-12-30' AND revision='r001'"
        ).fetchone()[0] == "scripted"
    finally:
        conn.close()

    # Different budget on same r001 -> MUST raise RevisionImmutableError!
    with pytest.raises(RevisionImmutableError):
        generate_day_plan(cfg.db_path, "CH0713", "2026-12-30", "default", revision="r001", speech_budget_sec=120)

    # Allocating next revision cleanly produces r002 while r001 remains intact
    next_rev = allocate_next_revision(cfg.db_path, "2026-12-30")
    assert next_rev == "r002"
    p2 = generate_day_plan(cfg.db_path, "CH0713", "2026-12-30", "default", revision=next_rev, speech_budget_sec=120)
    assert p2.revision == "r002"


def test_iter08e_3_same_path_replacement_retires_track_a_and_requires_fresh_review_for_b(tmp_path: Path):
    """08E #3: replacing approved instrumental A (intro_safe_ms=4000) at same path with vocal B retires A and starts B at 0ms."""
    cfg = load_config(tmp_path)
    cfg.ensure_dirs()
    init_db(cfg.db_path)

    song_path = cfg.music_dir / "slot_track.wav"
    generate_test_music_track(song_path, duration_sec=6.0, root_hz=261.6, tempo_bpm=78)
    scan_music_library(cfg.music_dir, cfg.db_path)
    add_all_playable_tracks_to_pool(cfg.db_path, "default")

    with db_session(cfg.db_path) as conn:
        tr_a = conn.execute("SELECT id, recording_key, content_hash FROM tracks WHERE rel_path='slot_track.wav'").fetchone()
        conn.execute("UPDATE tracks SET intro_safe_ms = 4000 WHERE id = ?", (tr_a["id"],))
        conn.execute("UPDATE pool_members SET intro_safe_ms = 4000 WHERE track_id = ?", (tr_a["id"],))

    generate_day_plan(cfg.db_path, "CH0713", "2026-12-30", "default", revision="r001", speech_budget_sec=0)
    with db_session(cfg.db_path) as conn:
        conn.execute("UPDATE day_plans SET status='validated' WHERE service_date='2026-12-30' AND revision='r001'")

    # Replace file at EXACT SAME PATH with different audio content B!
    generate_test_music_track(song_path, duration_sec=7.0, root_hz=440.0, tempo_bpm=110)
    scan_music_library(cfg.music_dir, cfg.db_path)

    conn = connect_db(cfg.db_path)
    try:
        old_a = conn.execute("SELECT * FROM tracks WHERE id = ?", (tr_a["id"],)).fetchone()
        new_b = conn.execute("SELECT * FROM tracks WHERE rel_path = 'slot_track.wav'").fetchone()
        assert old_a is not None
        assert old_a["playable"] == 0
        assert old_a["disabled_reason"] == "replaced_at_path"
        assert old_a["recording_key"] == tr_a["recording_key"]

        assert new_b is not None
        assert new_b["id"] != tr_a["id"]
        assert new_b["intro_safe_ms"] == 0  # NEVER inherits A's 4000ms!
        b_pool = conn.execute("SELECT * FROM pool_members WHERE track_id = ?", (new_b["id"],)).fetchone()
        assert b_pool is None  # B requires fresh pool approval!
    finally:
        conn.close()

    # Old plan referencing retired A MUST fail preflight!
    pf = preflight_production_plan(cfg, "2026-12-30", "r001")
    assert pf.ok is False


def test_iter08e_4_overlap_mixer_audio_vs_foreground_split_and_decoded_aac_dual_band(tmp_path: Path):
    """08E #4: verify explicit audioStartSample < foregroundStartSample AND decoded AAC dual-band detection."""
    cfg = load_config(tmp_path)
    cfg.ensure_dirs()
    init_db(cfg.db_path)

    aud = build_audition_tape(cfg, label="test-08e", target_duration_sec=60)
    dec_doc = json.loads(aud.decisions_json.read_text(encoding="utf-8"))
    d0 = dec_doc["decisions"][0]
    assert d0["audioStartSample"] < d0["foregroundStartSample"]
    assert d0["foregroundStartSample"] - d0["audioStartSample"] == int(2.6 * 48000)

    mf = json.loads(aud.manifest_json.read_text(encoding="utf-8"))
    m01 = next(e for e in mf["events"] if e["id"] == "aud-m01")
    assert m01["audioStartMs"] < m01["foregroundStartMs"]
    assert m01["startMs"] == m01["foregroundStartMs"]

    ov = aud.overlap_checks[0]
    assert ov["bothSignalsDetected"] is True
    assert ov["decodedAacDualBandDetected"] is True
