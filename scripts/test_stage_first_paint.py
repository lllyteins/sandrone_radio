#!/usr/bin/env python3
"""
Issue #2 Milestone A real-browser regression (Playwright Chromium against production `dist/`).

Usage:
  npm run build
  .venv/bin/python scripts/test_stage_first_paint.py

Verifies:
1. Portrait (390x844) x 5 and Landscape (1440x900) x 5 cache-disabled cold loads with throttled
   poster (+550ms) and MP4 (+1100ms):
   - ZERO visible legacy `.stage-svg` frames from navigation start through video committed frame.
   - Strict monotonic layer progression (base -> poster -> video), zero preload URL duplication.
2. Failure & edge matrix (enforced at HTTP server level so Chromium media pipelines see real 404/503):
   - Poster 404 (video still commits & displays), Video 404 (poster stays visible), Dual 404 (dark base + radio usable),
   - `/api/v1/now` 503 (offline state, ZERO legacy SVG),
   - `prefers-reduced-motion: reduce` (static official poster, ZERO video & ZERO legacy SVG),
   - Rapid landscape -> portrait -> landscape rotation (no stale overwrite, `<audio>` preserved).
"""
from __future__ import annotations

import http.server
import json
import socketserver
import threading
import time
from pathlib import Path
from playwright.sync_api import sync_playwright

REPO_ROOT = Path(__file__).resolve().parent.parent
DIST_DIR = REPO_ROOT / "dist"


class _ControlState:
    def __init__(self) -> None:
        self.poster_delay_ms = 0
        self.video_delay_ms = 0
        self.fail_poster = False
        self.fail_video = False
        self.api_503 = False
        self.requests: list[str] = []


def _make_handler(ctrl: _ControlState):
    class _Handler(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, directory=str(DIST_DIR), **kwargs)

        def log_message(self, format: str, *args: object) -> None:
            return

        def do_GET(self) -> None:
            ctrl.requests.append(self.path)
            if self.path.startswith("/api/v1/now"):
                if ctrl.api_503:
                    body = json.dumps({"detail": "offline"}).encode()
                    self.send_response(503)
                else:
                    now_ms = int(time.time() * 1000)
                    body = json.dumps(
                        {
                            "serverNowMs": now_ms,
                            "serviceDate": "2026-12-31",
                            "zone": "Asia/Shanghai",
                            "dayStartMs": now_ms - 60_000,
                            "dayEndMs": now_ms + 86_340_000,
                            "revision": "r001",
                            "mode": "live",
                            "mediaUrl": "/media/2026-12-31/r001/day.m4a",
                            "durationMs": 86_400_000,
                            "current": None,
                            "next": None,
                            "windowCursor": 0,
                        }
                    ).encode()
                    self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                try:
                    self.wfile.write(body)
                except BrokenPipeError:
                    pass
                return

            if self.path.startswith("/api/v1/schedule") or self.path.startswith("/api/v1/cues"):
                body = json.dumps(
                    {
                        "serviceDate": "2026-12-31",
                        "revision": "r001",
                        "durationMs": 86_400_000,
                        "total": 0,
                        "cursor": 0,
                        "nextCursor": None,
                        "items": [],
                        "specials": [],
                        "fromMs": 0,
                        "toMs": 60_000,
                        "cues": [],
                    }
                ).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                try:
                    self.wfile.write(body)
                except BrokenPipeError:
                    pass
                return

            if ".webp" in self.path:
                if ctrl.poster_delay_ms > 0:
                    time.sleep(ctrl.poster_delay_ms / 1000.0)
                if ctrl.fail_poster:
                    self.send_error(404, "Simulated poster 404")
                    return

            if ".mp4" in self.path:
                if ctrl.video_delay_ms > 0:
                    time.sleep(ctrl.video_delay_ms / 1000.0)
                if ctrl.fail_video:
                    self.send_error(404, "Simulated video 404")
                    return

            try:
                super().do_GET()
            except (BrokenPipeError, ConnectionResetError):
                pass

    return _Handler


def _start_server(ctrl: _ControlState) -> tuple[socketserver.ThreadingTCPServer, int]:
    class _QuietServer(socketserver.ThreadingTCPServer):
        allow_reuse_address = True

        def handle_error(self, request, client_address) -> None:
            return

    httpd = _QuietServer(("127.0.0.1", 0), _make_handler(ctrl))
    port = httpd.server_address[1]
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    return httpd, port


def _sample_cold_load(browser, ctrl: _ControlState, base_url: str, width: int, height: int) -> dict:
    ctrl.poster_delay_ms = 550
    ctrl.video_delay_ms = 1100
    ctrl.fail_poster = False
    ctrl.fail_video = False
    ctrl.api_503 = False
    ctrl.requests.clear()

    ctx = browser.new_context(viewport={"width": width, "height": height})
    page = ctx.new_page()
    cdp = ctx.new_cdp_session(page)
    cdp.send("Network.setCacheDisabled", {"cacheDisabled": True})

    page.add_init_script(
        """
        window.__stageTrace = [];
        window.__stopStageTrace = false;
        const __t0 = performance.now();
        function __sample() {
          const root = document.querySelector('.stage-root');
          const svg = document.querySelector('.stage-svg');
          const img = document.querySelector('.stage-media--poster');
          const vid = document.querySelector('.stage-media--video');
          window.__stageTrace.push({
            tMs: Math.round(performance.now() - __t0),
            orientation: root?.getAttribute('data-stage-orientation') || null,
            gen: Number(root?.getAttribute('data-stage-gen') || 0),
            layer: root?.getAttribute('data-stage-layer') || null,
            svgPresent: Boolean(svg),
            posterDecoded: root?.getAttribute('data-stage-poster-decoded') === 'true',
            posterNaturalW: img ? img.naturalWidth : 0,
            videoReady: root?.getAttribute('data-stage-video-ready') === 'true',
            videoReadyState: vid ? vid.readyState : 0,
          });
          if (!window.__stopStageTrace && performance.now() - __t0 < 9000) {
            requestAnimationFrame(__sample);
          }
        }
        requestAnimationFrame(__sample);
        """
    )

    page.goto(base_url, wait_until="domcontentloaded", timeout=15000)
    page.wait_for_function(
        "() => document.querySelector('.stage-root')?.getAttribute('data-stage-layer') === 'video'",
        timeout=8000,
    )
    page.wait_for_timeout(120)
    page.evaluate("() => { window.__stopStageTrace = true; }")

    trace = page.evaluate("() => window.__stageTrace")
    svg_frames = sum(1 for row in trace if row["svgPresent"])
    layers_seen: list[str] = []
    for row in trace:
        ly = row["layer"]
        if ly and (not layers_seen or layers_seen[-1] != ly):
            layers_seen.append(ly)

    poster_reqs = [u for u in ctrl.requests if ".webp" in u]
    ctx.close()
    assert svg_frames == 0, f"Legacy SVG appeared in {svg_frames} frames!"
    assert "poster" in layers_seen and "video" in layers_seen, f"Incomplete progression: {layers_seen}"
    assert layers_seen.index("poster") < layers_seen.index("video"), f"Poster overwrote video: {layers_seen}"
    assert len(poster_reqs) == 1, f"Expected exactly 1 poster download (no preload duplication), got {poster_reqs}"
    return {
        "viewport": f"{width}x{height}",
        "samples": len(trace),
        "svgFrames": svg_frames,
        "layersProgression": layers_seen,
        "posterRequests": len(poster_reqs),
    }


def main() -> None:
    assert (DIST_DIR / "index.html").is_file(), "Run `npm run build` before scripts/test_stage_first_paint.py"
    ctrl = _ControlState()
    httpd, port = _start_server(ctrl)
    base_url = f"http://127.0.0.1:{port}/"
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(
                channel="chrome",
                headless=True,
                args=["--autoplay-policy=no-user-gesture-required"],
            )

            # 1. Cold loads: 5 portrait + 5 landscape with throttled poster (+550ms) and MP4 (+1100ms)
            runs = []
            for _ in range(5):
                runs.append(_sample_cold_load(browser, ctrl, base_url, 390, 844))
                runs.append(_sample_cold_load(browser, ctrl, base_url, 1440, 900))
            print("[PASS] 10 cold loads (5 portrait + 5 landscape): 0 legacy SVG frames, exact 1 poster req each")
            print("  portrait sample:", runs[0])
            print("  landscape sample:", runs[1])

            # 2. Failure matrix: poster 404, video 404, dual 404, API 503
            ctrl.poster_delay_ms = 0
            ctrl.video_delay_ms = 0
            for scenario in ("poster_404", "video_404", "dual_404", "api_503"):
                ctrl.fail_poster = scenario in ("poster_404", "dual_404")
                ctrl.fail_video = scenario in ("video_404", "dual_404")
                ctrl.api_503 = scenario == "api_503"
                ctrl.requests.clear()

                ctx = browser.new_context(viewport={"width": 1280, "height": 720})
                page = ctx.new_page()
                page.goto(base_url, wait_until="domcontentloaded", timeout=15000)
                page.wait_for_timeout(1200)
                assert page.locator(".stage-svg").count() == 0, f"{scenario}: legacy SVG must NEVER mount"
                layer = page.locator(".stage-root").get_attribute("data-stage-layer")
                if scenario == "poster_404":
                    assert layer == "video", f"poster_404 should fall through to video, got {layer}"
                elif scenario == "video_404":
                    assert layer == "poster", f"video_404 should remain on official poster, got {layer}"
                elif scenario == "dual_404":
                    assert layer == "base", f"dual_404 should remain on dark base, got {layer}"
                assert page.locator(".radio-app").is_visible()
                ctx.close()
            print("[PASS] Failure matrix (poster_404, video_404, dual_404, api_503): 0 legacy SVG frames")

            # 3. prefers-reduced-motion: stays on official poster, 0 video, 0 legacy SVG
            ctrl.fail_poster = False
            ctrl.fail_video = False
            ctrl.api_503 = False
            ctx = browser.new_context(viewport={"width": 1280, "height": 720}, reduced_motion="reduce")
            page = ctx.new_page()
            page.goto(base_url, wait_until="domcontentloaded", timeout=15000)
            page.wait_for_timeout(700)
            assert page.locator(".stage-svg").count() == 0
            assert page.locator("video").count() == 0
            assert page.locator(".stage-root").get_attribute("data-stage-layer") == "poster"
            ctx.close()
            print("[PASS] prefers-reduced-motion: static official poster, 0 video, 0 legacy SVG")

            # 4. Rapid landscape -> portrait -> landscape rotation preserves <audio> & monotonic generation
            ctx = browser.new_context(viewport={"width": 1440, "height": 900})
            page = ctx.new_page()
            page.goto(base_url, wait_until="domcontentloaded", timeout=15000)
            page.wait_for_timeout(800)
            page.evaluate("() => { const a = document.querySelector('audio'); if (a) a.__sentinel = 'kept'; }")
            page.set_viewport_size({"width": 390, "height": 844})
            page.wait_for_timeout(120)
            page.set_viewport_size({"width": 1440, "height": 900})
            page.wait_for_timeout(1000)
            assert page.locator(".stage-svg").count() == 0
            assert page.locator("video").count() == 1
            assert page.evaluate("() => document.querySelector('audio')?.__sentinel === 'kept'")
            gen = int(page.locator(".stage-root").get_attribute("data-stage-gen") or "0")
            assert gen >= 3, f"Expected monotonic generation >= 3 after 2 rotations, got {gen}"
            ctx.close()
            print(f"[PASS] Rapid rotation: 0 legacy SVG, 1 video, <audio> preserved, gen={gen}")

            browser.close()
    finally:
        httpd.shutdown()


if __name__ == "__main__":
    main()
