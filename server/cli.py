from __future__ import annotations

import argparse
import json
import sys

from .config import load_config
from .db import connect_db, init_db
from .mixer import build_demo_90s_broadcast
from .scanner import scan_music_library
from .synth_test_audio import ensure_demo_source_assets


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Sandrone Radio CH0713 NAS/Local CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("init-demo", help="Generate synthetic test audio, scan library, mix 90s M4A, and publish")
    sub.add_parser("scan", help="Scan read-only music directory into SQLite")
    p_mix = sub.add_parser("build-demo-broadcast", help="Mix and publish 90s real-audio test broadcast")
    p_mix.add_argument("--date", default=None, help="Service date YYYY-MM-DD")
    p_mix.add_argument("--rev", default="r001-demo90s", help="Revision identifier")
    sub.add_parser("status", help="Show current tracks and published broadcast status")

    args = parser.parse_args(argv)
    cfg = load_config()
    cfg.ensure_dirs()
    init_db(cfg.db_path)

    if args.command == "init-demo":
        ensure_demo_source_assets(cfg.music_dir, cfg.work_dir)
        scan_res = scan_music_library(cfg.music_dir, cfg.db_path)
        mix_res = build_demo_90s_broadcast(cfg)
        print(
            json.dumps(
                {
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
        scan_res = scan_music_library(cfg.music_dir, cfg.db_path)
        print(json.dumps(scan_res.__dict__, ensure_ascii=False, indent=2))
        return 0

    if args.command == "build-demo-broadcast":
        mix_res = build_demo_90s_broadcast(cfg, service_date=args.date, revision=args.rev)
        print(
            json.dumps(
                {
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
