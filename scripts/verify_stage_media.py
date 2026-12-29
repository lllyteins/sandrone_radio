#!/usr/bin/env python3
"""
Verify stage media assets in public/radio/ (and dist/radio/ if built):
- Checks exact dimensions, H.264 codec, 24fps, 720 frames, 30.000s duration, 48kHz stereo AAC audio
- Runs a full FFmpeg decode pass to catch stream corruption
- Checks poster dimensions & non-empty WebP files
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

EXPECTED_VIDEOS = {
    "sandrone-workshop-desktop-loop.mp4": {"width": 1280, "height": 720, "frames": 720, "duration": 30.0},
    "sandrone-workshop-mobile-loop.mp4": {"width": 720, "height": 1280, "frames": 720, "duration": 30.0},
}
EXPECTED_POSTERS = {
    "sandrone-workshop-desktop.webp": {"width": 1280, "height": 720},
    "sandrone-workshop-mobile.webp": {"width": 720, "height": 1280},
}


def ffprobe_json(path: Path) -> dict:
    res = subprocess.run(
        ["ffprobe", "-v", "error", "-show_format", "-show_streams", "-of", "json", str(path)],
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(res.stdout)


def verify_dir(radio_dir: Path) -> None:
    print(f"Verifying stage media in {radio_dir} ...")
    for fname, spec in EXPECTED_VIDEOS.items():
        p = radio_dir / fname
        if not p.is_file():
            raise RuntimeError(f"Missing video: {p}")
        info = ffprobe_json(p)
        vstream = next((s for s in info["streams"] if s["codec_type"] == "video"), None)
        astream = next((s for s in info["streams"] if s["codec_type"] == "audio"), None)
        if not vstream or not astream:
            raise RuntimeError(f"{p}: missing video or audio stream")
        assert vstream["codec_name"] == "h264", f"{p}: expected h264, got {vstream['codec_name']}"
        assert int(vstream["width"]) == spec["width"], f"{p}: width {vstream['width']} != {spec['width']}"
        assert int(vstream["height"]) == spec["height"], f"{p}: height {vstream['height']} != {spec['height']}"
        assert vstream["r_frame_rate"] == "24/1", f"{p}: fps {vstream['r_frame_rate']} != 24/1"
        assert int(vstream.get("nb_frames") or 0) == spec["frames"], f"{p}: frames {vstream.get('nb_frames')} != {spec['frames']}"
        dur = float(info["format"]["duration"])
        assert abs(dur - spec["duration"]) < 0.05, f"{p}: duration {dur} != {spec['duration']}"
        assert astream["codec_name"] == "aac", f"{p}: audio codec {astream['codec_name']} != aac"
        assert int(astream["sample_rate"]) == 48000, f"{p}: audio sr {astream['sample_rate']} != 48000"
        assert int(astream["channels"]) == 2, f"{p}: audio ch {astream['channels']} != 2"

        # Full decode check (catches truncated/corrupt frames)
        dec = subprocess.run(
            ["ffmpeg", "-v", "error", "-i", str(p), "-f", "null", "-"],
            capture_output=True,
            text=True,
            check=False,
        )
        if dec.returncode != 0 or dec.stderr.strip():
            raise RuntimeError(f"{p}: decode check failed: {dec.stderr.strip()}")
        print(f"  OK video: {fname} ({spec['width']}x{spec['height']}, 24fps, 720f, {dur:.3f}s, AAC 48k stereo)")

    for fname, spec in EXPECTED_POSTERS.items():
        p = radio_dir / fname
        if not p.is_file() or p.stat().st_size == 0:
            raise RuntimeError(f"Missing/empty poster: {p}")
        info = ffprobe_json(p)
        vstream = next((s for s in info["streams"] if s["codec_type"] == "video"), None)
        if not vstream:
            raise RuntimeError(f"{p}: no image stream")
        assert int(vstream["width"]) == spec["width"], f"{p}: width {vstream['width']} != {spec['width']}"
        assert int(vstream["height"]) == spec["height"], f"{p}: height {vstream['height']} != {spec['height']}"
        print(f"  OK poster: {fname} ({spec['width']}x{spec['height']}, {p.stat().st_size} bytes)")


def main() -> int:
    root = Path(__file__).resolve().parent.parent
    verify_dir(root / "public" / "radio")
    dist_radio = root / "dist" / "radio"
    if dist_radio.is_dir():
        verify_dir(dist_radio)
    else:
        print("Note: dist/radio not present (run `npm run build` to verify dist bundle too).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
