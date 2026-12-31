from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .config import load_config
from .db import connect_db, init_db
from .deepseek_editor import generate_scripts_for_day_plan, retry_failed_slots, rewrite_single_line
from .mixer import build_demo_90s_broadcast
from .overlap_mixer import build_audition_tape
from .pools import add_all_playable_tracks_to_pool, import_pool_metadata
from .production_mixer import (
    build_and_publish_evergreen,
    cleanup_old_revisions,
    publish_revision,
    render_plan_streaming_m4a,
    rollback_service_date,
)
from .library import (
    approve_recordings_to_pool,
    enrich_library_from_fixture,
    get_library_summary,
    inspect_line,
    inspect_recording,
    review_external_match,
    run_m1_vertical_demo,
    scan_library_snapshot,
)
from .scanner import scan_music_library
from .scheduler import analyze_pool_capacity, generate_day_plan
from .synth_test_audio import ensure_demo_source_assets
from .tts_exchange import export_tts_packages, import_tts_zip
from .worker import worker_tick


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Sandrone Radio CH0713 NAS/Local CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("init-demo", help="Generate synthetic test audio, scan library, mix 90s M4A, and publish")
    sub.add_parser("scan", help="Scan read-only music directory into SQLite")

    p_pool = sub.add_parser("import-pool", help="Import/preview track metadata CSV or JSON into a pool")
    p_pool.add_argument("--pool", required=True, help="Pool ID")
    p_pool.add_argument("--file", required=True, help="Path to CSV or JSON metadata file")
    p_pool.add_argument("--apply", action="store_true", help="Apply changes (omit for dry-run preview)")

    p_plan = sub.add_parser("plan", help="Deterministically schedule a full 24h service day")
    p_plan.add_argument("--date", required=True, help="Service date YYYY-MM-DD")
    p_plan.add_argument("--pool", default="default", help="Pool ID")
    p_plan.add_argument("--rev", default="r001", help="Revision ID")
    p_plan.add_argument("--budget-sec", type=int, default=2400, help="Daily speech soft budget in seconds")
    p_plan.add_argument("--holiday", default=None, help="Optional holiday tag")
    p_plan.add_argument("--strict-capacity", action="store_true", help="Fail if pool cannot cover 24h without excessive looping")

    p_lscan = sub.add_parser("library-scan", help="Read-only snapshot-protected library scan (M1)")
    p_lscan.add_argument("--music-dir", default=None, help="Optional music directory override")
    p_lscan.add_argument("--root-id", default="default")
    p_lscan.add_argument("--auto-approve-pool", default=None, help="Optional explicitly authorized pool for clean new tracks")

    sub.add_parser("library-summary", help="Show active library snapshot summary and gaps")

    p_lenrich = sub.add_parser("library-enrich", help="Enrich local recordings from sanitized offline NCM fixture")
    p_lenrich.add_argument("--from-fixture", required=True, help="Path to sanitized NCM fixture JSON")

    p_mrev = sub.add_parser("matches-review", help="List, lock, or reject external match candidates for a recording")
    p_mrev.add_argument("--recording-id", required=True)
    p_mrev.add_argument("--action", choices=["list", "lock", "reject"], default="list")
    p_mrev.add_argument("--candidate-id", default=None)
    p_mrev.add_argument("--from-fixture", default=None)

    p_lapp = sub.add_parser("library-approve", help="Approve clean pending recordings into a target pool")
    p_lapp.add_argument("--pool", required=True)
    p_lapp.add_argument("--recording-id", action="append", default=None)
    p_lapp.add_argument("--all-eligible", action="store_true")

    p_linsp = sub.add_parser("library-inspect", help="Bidirectional traceability for recording or spoken line")
    p_linsp.add_argument("--recording-id", default=None)
    p_linsp.add_argument("--line-id", default=None)

    p_m1 = sub.add_parser("m1-demo", help="Run self-contained offline M1 vertical slice demo and write report")
    p_m1.add_argument("--work-dir", default="runtime/m1-demo")

    p_pcap = sub.add_parser("pool-capacity", help="Dry-run pool 24h duration and 7-daypart capacity analysis (M2)")
    p_pcap.add_argument("--pool", default="default")
    p_pcap.add_argument("--budget-sec", type=int, default=2400)

    p_script = sub.add_parser("script", help="Generate and validate scripts for a frozen day plan")
    p_script.add_argument("--date", required=True)
    p_script.add_argument("--rev", default="r001")

    p_retry = sub.add_parser("retry-failed-slots", help="Retry ONLY invalid/missing editorial slots (preserving voiced takes)")
    p_retry.add_argument("--date", required=True)
    p_retry.add_argument("--rev", default="r001")
    p_retry.add_argument("--max-requests", type=int, default=None)

    p_rewrite = sub.add_parser("rewrite-line", help="Edit a single line and invalidate only its voice take")
    p_rewrite.add_argument("--line-id", required=True)
    p_rewrite.add_argument("--display", required=True)
    p_rewrite.add_argument("--tts", default=None)

    p_exp = sub.add_parser("export-tts", help="Export pending TTS lines into Colab-compatible task packs")
    p_exp.add_argument("--date", required=True)
    p_exp.add_argument("--rev", default="r001")
    p_exp.add_argument("--voice-version", default="ch0713-ono-anna-test-v1")
    p_exp.add_argument("--reference-id", default="")
    p_exp.add_argument("--purpose", choices=["preview", "production"], default="preview")

    p_imp = sub.add_parser("import-tts", help="Validate and import a returned Colab TTS ZIP by jobId")
    p_imp.add_argument("--job-id", required=True)
    p_imp.add_argument("--zip", required=True)
    p_imp.add_argument("--require-publishable", action="store_true")

    p_mix = sub.add_parser("build-demo-broadcast", help="Mix and publish 90s real-audio test broadcast in isolated demo_sandbox")
    p_mix.add_argument("--date", default=None, help="Service date YYYY-MM-DD")
    p_mix.add_argument("--rev", default="r001-demo90s", help="Revision identifier")

    p_render = sub.add_parser("render", help="Stream-render a scheduled day_plan into M4A + faststart")
    p_render.add_argument("--date", required=True)
    p_render.add_argument("--rev", default="r001")
    p_render.add_argument("--max-events", type=int, default=None, help="Optional limit for short test renders")

    p_pub = sub.add_parser("publish", help="Atomically publish a verified rendered revision")
    p_pub.add_argument("--date", required=True)
    p_pub.add_argument("--rev", default="r001")

    p_rb = sub.add_parser("rollback", help="Roll back a service date to its previous published revision")
    p_rb.add_argument("--date", required=True)

    sub.add_parser("build-evergreen", help="Build and publish undated emergency evergreen broadcast")
    p_aud = sub.add_parser("build-audition-10m", help="Build reproducible 10-minute 48k overlap audition tape in work/audition/")
    p_aud.add_argument("--label", default="audition-10m")
    p_aud.add_argument("--duration-sec", type=int, default=600)
    p_cln = sub.add_parser("cleanup", help="Preview (dry-run) or remove unreferenced old broadcast revisions")
    p_cln.add_argument("--confirm", action="store_true", help="Actually delete unreferenced revisions (omit for dry-run)")
    sub.add_parser("worker-once", help="Run a single idempotent daily worker pass")

    sub.add_parser("jobs", help="List recent pipeline jobs")
    sub.add_parser("status", help="Show current tracks and published broadcast status")

    args = parser.parse_args(argv)
    cfg = load_config()
    cfg.ensure_dirs()
    init_db(cfg.db_path)

    if args.command == "init-demo":
        from dataclasses import replace

        demo_state = cfg.state_dir / "demo_sandbox"
        demo_work = cfg.work_dir / "demo_sandbox"
        demo_broadcast = cfg.broadcast_dir / "demo_sandbox"
        demo_cfg = replace(
            cfg,
            state_dir=demo_state,
            work_dir=demo_work,
            broadcast_dir=demo_broadcast,
        )
        demo_cfg.ensure_dirs()
        init_db(demo_cfg.db_path)

        assets = ensure_demo_source_assets(None, demo_cfg.work_dir)
        scan_res = scan_music_library(assets["fixtures_dir"], demo_cfg.db_path)
        add_all_playable_tracks_to_pool(demo_cfg.db_path, "demo_default")
        mix_res = build_demo_90s_broadcast(demo_cfg)
        print(
            json.dumps(
                {
                    "isolatedSandbox": True,
                    "demoDbPath": str(demo_cfg.db_path),
                    "demoBroadcastDir": str(demo_cfg.broadcast_dir),
                    "scan": scan_res.__dict__,
                    "broadcast": {
                        "serviceDate": mix_res.service_date,
                        "revision": mix_res.revision,
                        "mediaPath": str(mix_res.media_path),
                        "durationMs": mix_res.duration_ms,
                        "loudnessLufs": mix_res.loudness_lufs,
                        "truePeakDbtp": mix_res.true_peak_dbtp,
                        "duckingDeltaDb": mix_res.ducking_delta_db,
                    },
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    if args.command == "scan":
        print(json.dumps(scan_music_library(cfg.music_dir, cfg.db_path).__dict__, ensure_ascii=False, indent=2))
        return 0

    if args.command == "import-pool":
        res = import_pool_metadata(cfg.db_path, args.pool, Path(args.file), preview_only=not args.apply)
        print(json.dumps(res.__dict__, ensure_ascii=False, indent=2))
        return 0

    if args.command == "plan":
        res = generate_day_plan(
            cfg.db_path,
            cfg.channel_id,
            args.date,
            args.pool,
            revision=args.rev,
            tz_name=cfg.timezone,
            speech_budget_sec=args.budget_sec,
            holiday_tag=args.holiday,
            strict_capacity=bool(args.strict_capacity),
        )
        print(json.dumps(res.__dict__, ensure_ascii=False, indent=2))
        return 0

    if args.command == "library-scan":
        mdir = Path(args.music_dir) if args.music_dir else cfg.music_dir
        res = scan_library_snapshot(mdir, cfg.db_path, root_id=args.root_id, auto_approve_pool=args.auto_approve_pool)
        print(json.dumps(res.__dict__, ensure_ascii=False, indent=2))
        return 0

    if args.command == "library-summary":
        print(json.dumps(get_library_summary(cfg.db_path), ensure_ascii=False, indent=2))
        return 0

    if args.command == "library-enrich":
        print(json.dumps(enrich_library_from_fixture(cfg.db_path, Path(args.from_fixture)), ensure_ascii=False, indent=2))
        return 0

    if args.command == "matches-review":
        fpath = Path(args.from_fixture) if args.from_fixture else None
        print(
            json.dumps(
                review_external_match(cfg.db_path, args.recording_id, args.action, args.candidate_id, fpath),
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    if args.command == "library-approve":
        print(
            json.dumps(
                approve_recordings_to_pool(
                    cfg.db_path,
                    args.pool,
                    recording_ids=args.recording_id,
                    approve_all_clean_pending=bool(args.all_eligible),
                ),
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    if args.command == "library-inspect":
        if args.recording_id:
            print(json.dumps(inspect_recording(cfg.db_path, args.recording_id), ensure_ascii=False, indent=2))
            return 0
        if args.line_id:
            print(json.dumps(inspect_line(cfg.db_path, args.line_id), ensure_ascii=False, indent=2))
            return 0
        raise ValueError("Provide either --recording-id or --line-id")

    if args.command == "m1-demo":
        out = run_m1_vertical_demo(Path(args.work_dir).resolve())
        print(
            json.dumps(
                {
                    "reportJson": out["reportJson"],
                    "reportMd": out["reportMd"],
                    "summary": out["report"]["summary"],
                    "enrich": out["report"]["enrich"],
                    "script": out["report"]["script"],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    if args.command == "pool-capacity":
        print(
            json.dumps(
                analyze_pool_capacity(cfg.db_path, args.pool, speech_budget_sec=args.budget_sec),
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    if args.command == "script":
        res = generate_scripts_for_day_plan(cfg.db_path, args.date, args.rev)
        print(json.dumps(res.__dict__, ensure_ascii=False, indent=2))
        return 0

    if args.command == "retry-failed-slots":
        res = retry_failed_slots(cfg.db_path, args.date, args.rev, max_requests=args.max_requests)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.command == "rewrite-line":
        res = rewrite_single_line(cfg.db_path, args.line_id, args.display, args.tts)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.command == "export-tts":
        res = export_tts_packages(
            cfg.db_path,
            cfg.exchange_dir,
            args.date,
            args.rev,
            voice_version=args.voice_version,
            reference_id=args.reference_id,
            purpose=args.purpose,
        )
        print(
            json.dumps(
                {
                    "serviceDate": res.service_date,
                    "revision": res.revision,
                    "reusedFromCache": res.reused_from_cache,
                    "exportedLines": res.exported_lines,
                    "packs": [
                        {"jobId": p.job_id, "dir": str(p.pack_dir), "lineCount": p.line_count}
                        for p in res.packs
                    ],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    if args.command == "import-tts":
        res = import_tts_zip(
            cfg.db_path,
            cfg.exchange_dir,
            cfg.state_dir,
            args.job_id,
            Path(args.zip),
            require_publishable=args.require_publishable,
        )
        print(json.dumps(res.__dict__, ensure_ascii=False, indent=2))
        return 0

    if args.command == "build-demo-broadcast":
        from dataclasses import replace

        demo_state = cfg.state_dir / "demo_sandbox"
        demo_work = cfg.work_dir / "demo_sandbox"
        demo_broadcast = cfg.broadcast_dir / "demo_sandbox"
        demo_cfg = replace(cfg, state_dir=demo_state, work_dir=demo_work, broadcast_dir=demo_broadcast)
        demo_cfg.ensure_dirs()
        init_db(demo_cfg.db_path)
        mix_res = build_demo_90s_broadcast(demo_cfg, service_date=args.date, revision=args.rev)
        print(
            json.dumps(
                {
                    "isolatedSandbox": True,
                    "serviceDate": mix_res.service_date,
                    "revision": mix_res.revision,
                    "mediaPath": str(mix_res.media_path),
                    "durationMs": mix_res.duration_ms,
                    "loudnessLufs": mix_res.loudness_lufs,
                    "truePeakDbtp": mix_res.true_peak_dbtp,
                    "duckingDeltaDb": mix_res.ducking_delta_db,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    if args.command == "render":
        res = render_plan_streaming_m4a(cfg, args.date, args.rev, max_events_limit=args.max_events)
        print(
            json.dumps(
                {
                    "serviceDate": res.service_date,
                    "revision": res.revision,
                    "mediaPath": str(res.media_path),
                    "durationMs": res.duration_ms,
                    "renderSeconds": res.render_seconds,
                    "loudnessLufs": res.loudness_lufs,
                    "truePeakDbtp": res.true_peak_dbtp,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    if args.command == "publish":
        print(json.dumps(publish_revision(cfg, args.date, args.rev), ensure_ascii=False, indent=2))
        return 0

    if args.command == "rollback":
        print(json.dumps(rollback_service_date(cfg, args.date), ensure_ascii=False, indent=2))
        return 0

    if args.command == "build-evergreen":
        print(json.dumps(build_and_publish_evergreen(cfg), ensure_ascii=False, indent=2))
        return 0

    if args.command == "build-audition-10m":
        res = build_audition_tape(cfg, label=args.label, target_duration_sec=args.duration_sec)
        print(
            json.dumps(
                {
                    "outputDir": str(res.output_dir),
                    "mixM4a": str(res.mix_m4a),
                    "durationMs": res.duration_ms,
                    "sampleRate": res.sample_rate,
                    "channels": res.channels,
                    "loudnessLufs": res.loudness_lufs,
                    "truePeakDbtp": res.true_peak_dbtp,
                    "overlapChecks": res.overlap_checks,
                    "renderSeconds": res.render_seconds,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    if args.command == "cleanup":
        print(json.dumps(cleanup_old_revisions(cfg, dry_run=not args.confirm), ensure_ascii=False, indent=2))
        return 0

    if args.command == "worker-once":
        print(json.dumps(worker_tick(cfg), ensure_ascii=False, indent=2))
        return 0

    if args.command == "jobs":
        conn = connect_db(cfg.db_path)
        try:
            rows = [dict(r) for r in conn.execute("SELECT * FROM jobs ORDER BY updated_at DESC LIMIT 30").fetchall()]
            print(json.dumps(rows, ensure_ascii=False, indent=2))
        finally:
            conn.close()
        return 0

    if args.command == "status":
        conn = connect_db(cfg.db_path)
        try:
            tracks = conn.execute("SELECT COUNT(*) AS n FROM tracks WHERE playable = 1").fetchone()["n"]
            pub = conn.execute(
                "SELECT service_date, revision, mode, duration_ms, published_at FROM published_days ORDER BY published_at DESC LIMIT 1"
            ).fetchone()
            print(
                json.dumps(
                    {
                        "playableTracks": tracks,
                        "latestPublished": dict(pub) if pub else None,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
        finally:
            conn.close()
        return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())
