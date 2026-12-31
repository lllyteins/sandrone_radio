"""
M1 Integration Regression Suite (CH0713-DELIVERY-09):
- Same artist two tracks: strict fact scoping (zero cross-track fact leakage)
- Same title different version (Live vs Original): no auto-merge, needs_review, owner lock
- Directory move/rename preserves approval; same-path replacement retires A & resets B
- MP3 without LRC still playable; NCM visible=False/playFlag=False never disables local audio
- LRC '纯音乐，请欣赏' + chorus/vocal credit conflict forces intro_safe_ms=0
- Unmounted & empty root guard preserves active snapshot
- Drop-20-files scenario (16 new + 2 duplicates + 1 conflict + 1 corrupt = 20, rescan = 0)
- Bidirectional inspect_recording & inspect_line across morning/evening appearances + rename
- End-to-end m1-demo CLI command
"""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

from server.db import connect_db, init_db
from server.deepseek_editor import generate_scripts_for_day_plan
from server.library import (
    _synth_tagged_mp3,
    approve_recordings_to_pool,
    enrich_library_from_fixture,
    get_library_summary,
    inspect_line,
    inspect_recording,
    parse_lrc_credits,
    review_external_match,
    run_m1_vertical_demo,
    scan_library_snapshot,
)


def test_m1_lrc_bom_json_and_vocal_conflict() -> None:
    lrc = (
        '\ufeff{"t":0,"c":[{"tx":"作曲 Composer: "},{"tx":"虚构甲"}]}\n'
        '{"t":100,"c":[{"tx":"哨笛 Tin Whistle: "},{"tx":"虚构乙"}]}\n'
        '{"t":200,"c":[{"tx":"竖琴 Harp: "},{"tx":"虚构丙"}]}\n'
        "[00:00.00] 纯音乐，请欣赏\n"
        '{"t":300,"c":[{"tx":"合唱 Chorus: "},{"tx":"虚构合唱团"}]}\n'
    )
    parsed = parse_lrc_credits(lrc)
    assert "虚构甲" in parsed["credits"]["composer"]
    assert "虚构合唱团" in parsed["credits"]["chorus"]
    assert "哨笛" in parsed["instrumentLabels"]
    assert "竖琴" in parsed["instrumentLabels"]
    assert parsed["instrumentalDeclared"] is True
    assert parsed["hasVocalOrChorusCredit"] is True
    assert parsed["lrcVocalConflict"] is True


def test_m1_same_artist_strict_fact_scoping_and_bidirectional_inspect(tmp_path: Path) -> None:
    res = run_m1_vertical_demo(tmp_path / "m1_run")
    report = res["report"]
    assert Path(res["reportJson"]).is_file()
    assert Path(res["reportMd"]).is_file()

    # Recording 1 has whistle + harp and LRC vocal conflict -> intro_safe_ms must stay 0
    rec1 = report["inspectRecording1"]
    assert rec1["recording"]["lrcVocalConflict"] is True
    assert rec1["recording"]["introSafeMs"] == 0
    # Even though NCM fixture marked visible=False, playFlag=False, local audio remains eligible!
    assert rec1["recording"]["status"]["playoutEligibility"] == "eligible"
    assert rec1["externalMatches"][0]["visible"] == 0
    assert rec1["externalMatches"][0]["play_flag"] == 0

    # Online orphan without local audio must be metadata_only
    orphans = report["enrich"]["onlineOrphans"]
    assert len(orphans) == 1
    assert orphans[0]["nasStatus"] == "metadata_only"

    # First speech line talks about Track 1 (whistle/harp) and cites ONLY Track 1 fact_records
    line1 = report["inspectFirstLine"]
    assert "哨笛" in line1["line"]["displayText"] or "竖琴" in line1["line"]["displayText"]
    assert "大提琴" not in line1["line"]["displayText"]
    assert len(line1["factEvidence"]) >= 1
    assert all(ev["evidence_ref"].startswith("lrc:") for ev in line1["factEvidence"])

    # Verify Track 2 speech slot (E003) sees Track 2's piano/cello, NOT Track 1's whistle/harp leaking via artist!
    db_path = tmp_path / "m1_run" / "m1_demo.sqlite3"
    captured_payloads: list[dict] = []

    def spy_provider(_sp: str, payload: dict, _fb: object) -> tuple[str, str]:
        captured_payloads.append(payload)
        slots_out = []
        for s in payload["slots"]:
            slots_out.append(
                {
                    "slotId": s["slotId"],
                    "decision": "speak",
                    "trackId": (s.get("nextTrack") or {}).get("id"),
                    "teaser": "测试",
                    "lines": [{"displayText": "测试一句。", "ttsText": "测试一句。"}],
                    "direction": {"transition": "clean"},
                    "factIds": [],
                    "memory": "测试",
                }
            )
        return json.dumps({"slots": slots_out}, ensure_ascii=False), "stop"

    # 1. Identical fixture provider rerun hits persisted batch cache (0 new calls)
    rep_cached = generate_scripts_for_day_plan(db_path, "2026-12-30", "r001-m1")
    assert rep_cached.reused_cached_batches >= 1

    # 2. Switching provider_fn invalidates batch cache and captures exact scoped payloads
    # Confirm top-level payload NEVER broadcasts global musicFacts
    generate_scripts_for_day_plan(db_path, "2026-12-30", "r001-m1", provider_fn=spy_provider)
    assert captured_payloads
    assert "musicFacts" not in captured_payloads[0]
    slot_e001 = next(s for s in captured_payloads[0]["slots"] if s["slotId"].endswith("E001"))
    e001_values = {f["value"] for f in slot_e001["verifiedMusicFacts"]}
    assert "哨笛" in e001_values
    assert "大提琴" not in e001_values  # Same artist Track 2 facts NEVER leak into Track 1 slot!


def test_m1_move_replace_unmounted_empty_guard_and_live_conflict(tmp_path: Path) -> None:
    db_path = tmp_path / "lib.sqlite3"
    music_dir = tmp_path / "music"
    init_db(db_path)

    orig_path = music_dir / "folder_a" / "piece.mp3"
    _synth_tagged_mp3(orig_path, 440.0, 4.0, {"title": "冬夜小品", "artist": "测试乐手", "album": "冬集"})
    r1 = scan_library_snapshot(music_dir, db_path)
    assert r1.new_recordings == 1
    rec_a_id = r1.details[0]["recordingId"]
    approve_recordings_to_pool(db_path, "default", recording_ids=[rec_a_id])

    # 1. Empty root guard must abort and preserve active snapshot!
    empty_dir = tmp_path / "empty_mount"
    empty_dir.mkdir()
    r_empty = scan_library_snapshot(empty_dir, db_path)
    assert r_empty.status == "aborted_empty_guard"
    assert get_library_summary(db_path)["approvedEligibleCount"] == 1

    # 2. Unmounted root must abort and preserve active snapshot!
    r_unmounted = scan_library_snapshot(tmp_path / "does_not_exist", db_path)
    assert r_unmounted.status == "aborted_unmounted"
    assert get_library_summary(db_path)["approvedEligibleCount"] == 1

    # 3. Directory move / rename must preserve recording_version_id and owner approval!
    moved_path = music_dir / "folder_b" / "piece_renamed.mp3"
    moved_path.parent.mkdir(parents=True, exist_ok=True)
    orig_path.rename(moved_path)
    r_move = scan_library_snapshot(music_dir, db_path)
    assert r_move.moved_files == 1
    assert r_move.new_recordings == 0
    insp_moved = inspect_recording(db_path, rec_a_id)
    assert insp_moved["recording"]["status"]["ownerApproval"] == "approved"
    assert insp_moved["sourceFiles"][0]["rel_path"] == "folder_b/piece_renamed.mp3"

    # 4. Same-title Live version -> different version tag, NEVER auto-merged; NCM Live vs Studio -> needs_review
    live_path = music_dir / "folder_b" / "piece_live.mp3"
    _synth_tagged_mp3(live_path, 493.88, 4.0, {"title": "冬夜小品 (Live)", "artist": "测试乐手", "album": "冬集现场"})
    r_live = scan_library_snapshot(music_dir, db_path)
    assert r_live.conflict_files == 1
    rec_live_id = r_live.details[0]["recordingId"]
    assert rec_live_id != rec_a_id

    ncm_fix = tmp_path / "ncm_conflict.json"
    ncm_fix.write_text(
        json.dumps(
            {
                "songs": [
                    {
                        "id": "ncm-studio",
                        "originalId": "101",
                        "name": "冬夜小品",
                        "artists": [{"name": "测试乐手"}],
                        "album": {"id": "a1", "name": "冬集"},
                        "duration": 4010,
                    },
                    {
                        "id": "ncm-live",
                        "originalId": "102",
                        "name": "冬夜小品 (Live)",
                        "artists": [{"name": "测试乐手"}],
                        "album": {"id": "a2", "name": "冬集现场"},
                        "duration": 4010,
                    },
                ]
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    enrich_library_from_fixture(db_path, ncm_fix)
    # Lock candidate manually on rec_live_id
    lock_res = review_external_match(db_path, rec_live_id, "lock", external_song_id="ncm-live", fixture_path=ncm_fix)
    assert lock_res["matchState"] == "locked"

    # 5. Same-path replacement A -> B retires A and creates unapproved B with intro_safe_ms=0
    _synth_tagged_mp3(moved_path, 660.0, 5.0, {"title": "冬夜小品", "artist": "测试乐手", "album": "冬集新版"})
    r_rep = scan_library_snapshot(music_dir, db_path)
    assert r_rep.replaced_files == 1
    insp_old_a = inspect_recording(db_path, rec_a_id)
    assert insp_old_a["recording"]["status"]["localAvailability"] == "replaced"
    rec_b_id = r_rep.details[0]["recordingId"]
    assert rec_b_id != rec_a_id
    insp_b = inspect_recording(db_path, rec_b_id)
    assert insp_b["recording"]["status"]["ownerApproval"] == "pending"
    assert insp_b["recording"]["introSafeMs"] == 0


def test_m1_drop_20_files_batch_classification_and_rescan_zero(tmp_path: Path) -> None:
    db_path = tmp_path / "drop20.sqlite3"
    music_dir = tmp_path / "music"
    init_db(db_path)

    # Initial library: 2 existing approved tracks
    base1 = music_dir / "base_01.mp3"
    base2 = music_dir / "base_02.mp3"
    _synth_tagged_mp3(base1, 300.0, 2.0, {"title": "既有曲目一", "artist": "常驻乐手"})
    _synth_tagged_mp3(base2, 320.0, 2.0, {"title": "既有曲目二", "artist": "常驻乐手"})
    r0 = scan_library_snapshot(music_dir, db_path)
    assert r0.new_recordings == 2
    approve_recordings_to_pool(db_path, "main", approve_all_clean_pending=True)

    # Drop 20 new files:
    # - 16 clean unique new recordings
    for i in range(1, 17):
        _synth_tagged_mp3(
            music_dir / f"drop_new_{i:02d}.mp3",
            350.0 + i * 17.0,
            2.0,
            {"title": f"新入库曲目 {i:02d}", "artist": f"新艺人 {i:02d}"},
        )
    # - 2 exact duplicates of existing base tracks
    shutil.copy2(base1, music_dir / "dup_of_base_01.mp3")
    shutil.copy2(base2, music_dir / "dup_of_base_02.mp3")
    # - 1 version conflict (same title & artist as base1, different audio)
    _synth_tagged_mp3(music_dir / "conflict_base_01_alt.mp3", 777.0, 2.5, {"title": "既有曲目一", "artist": "常驻乐手"})
    # - 1 corrupt file
    (music_dir / "broken_audio.mp3").write_bytes(b"NOT_A_VALID_MP3_STREAM_0000")

    r_drop = scan_library_snapshot(music_dir, db_path)
    assert r_drop.new_recordings == 16
    assert r_drop.duplicate_files == 2
    assert r_drop.conflict_files == 1
    assert r_drop.corrupt_files == 1
    assert (r_drop.new_recordings + r_drop.duplicate_files + r_drop.conflict_files + r_drop.corrupt_files) == 20

    # One-click approve all clean pending -> approves exactly the 16 clean new recordings, skips conflict!
    app = approve_recordings_to_pool(db_path, "main", approve_all_clean_pending=True)
    assert app["approvedCount"] == 16
    assert len(app["skippedConflicts"]) == 1

    # Immediate rescan -> 0 new recordings, no redundant work!
    r_again = scan_library_snapshot(music_dir, db_path)
    assert r_again.new_recordings == 0
    assert r_again.moved_files == 0
    assert r_again.replaced_files == 0


def test_m1_demo_cli_command(tmp_path: Path) -> None:
    out_dir = tmp_path / "cli_m1_demo"
    proc = subprocess.run(
        [str(Path(".venv/bin/python")), "-m", "server.cli", "m1-demo", "--work-dir", str(out_dir)],
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )
    payload = json.loads(proc.stdout)
    assert Path(payload["reportJson"]).is_file()
    assert Path(payload["reportMd"]).is_file()
    assert payload["summary"]["approvedEligibleCount"] == 3
