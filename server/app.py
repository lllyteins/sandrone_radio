from __future__ import annotations

import json
import re
import time
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse

from .config import RadioConfig, load_config
from .db import connect_db, init_db

RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")
SAFE_SEGMENT_RE = re.compile(r"^[A-Za-z0-9._-]+$")


def _now_ms() -> int:
    return int(time.time() * 1000)


def _load_active_published(config: RadioConfig, clock_ms: int) -> dict[str, Any] | None:
    if not config.db_path.exists():
        return None
    tz = ZoneInfo(config.timezone)
    today_str = datetime.fromtimestamp(clock_ms / 1000.0, tz=tz).strftime("%Y-%m-%d")

    conn = connect_db(config.db_path)
    try:
        row = conn.execute(
            "SELECT * FROM published_days WHERE service_date = ?",
            (today_str,),
        ).fetchone()
        if row:
            return dict(row)
        # Missing today's broadcast -> switch ONLY to approved undated evergreen emergency programme.
        # NEVER pick an arbitrary latest row (which could prematurely air tomorrow's pre-published day!).
        evergreen = conn.execute(
            "SELECT * FROM published_days WHERE service_date = 'evergreen' OR mode = 'evergreen' ORDER BY published_at DESC LIMIT 1"
        ).fetchone()
        if evergreen:
            d = dict(evergreen)
            d["mode"] = "evergreen"
            return d
        return None
    finally:
        conn.close()


def _project_public_event(ev: dict[str, Any], status: str) -> dict[str, Any]:
    """
    Strict whitelist projection shared by /api/v1/now AND /api/v1/schedule (E3):
    - NEVER exposes directorNote, arrangementNote, internal paths, bed paths, or admin fields.
    - Exposes mutually exclusive foreground startMs/endMs PLUS additive audio timing
      (audioStartMs, audioEndMs, foregroundStartMs, overlapIntroMs, overlapOutroMs).
    - Future/current events ONLY expose public teaser (or fallback "台标 · 即将播出" for B).
    - Past events may include spokenLines for transcript review.
    """
    teaser = ev.get("teaser")
    if not teaser and ev.get("kind") == "B":
        teaser = "台标 · 即将播出"

    start_ms = int(ev["startMs"])
    end_ms = int(ev["endMs"])
    audio_start_ms = int(ev.get("audioStartMs", start_ms))
    audio_end_ms = int(ev.get("audioEndMs", end_ms))
    fg_start_ms = int(ev.get("foregroundStartMs", start_ms))

    out: dict[str, Any] = {
        "id": ev["id"],
        "kind": ev["kind"],
        "title": ev["title"],
        "subtitle": ev.get("subtitle"),
        "stationTime": ev.get("stationTime", ""),
        "startMs": start_ms,
        "endMs": end_ms,
        "audioStartMs": audio_start_ms,
        "audioEndMs": audio_end_ms,
        "foregroundStartMs": fg_start_ms,
        "overlapIntroMs": int(ev.get("overlapIntroMs", 0)),
        "overlapOutroMs": int(ev.get("overlapOutroMs", 0)),
        "isSpecial": bool(ev.get("isSpecial", False)),
        "status": status,
    }
    if ev.get("kind") == "M":
        out["credit"] = ev.get("credit") or "第七频段器乐"
    else:
        out["teaser"] = teaser
        if status == "past" and ev.get("spokenLines"):
            out["spokenLines"] = list(ev["spokenLines"])
    return out


def _project_public_mix_windows(manifest: dict[str, Any]) -> list[dict[str, Any]]:
    """Strict public whitelist for mixWindows (no internal bed paths or admin fields)."""
    out: list[dict[str, Any]] = []
    for w in manifest.get("mixWindows") or []:
        mode = str(w.get("mode") or "")
        if mode not in ("intro", "outro", "bed"):
            continue
        out.append(
            {
                "mode": mode,
                "startMs": int(w["startMs"]),
                "endMs": int(w["endMs"]),
                "hostId": w.get("hostId"),
                "musicId": w.get("musicId"),
            }
        )
    return out


def _compute_cycle_id(pub: dict[str, Any], server_now_ms: int) -> str:
    duration_ms = int(pub["duration_ms"])
    base_start = int(pub["day_start_ms"])
    if duration_ms <= 0 or duration_ms >= 86_000_000:
        return f"{pub['service_date']}:{pub['revision']}"
    cycle_idx = (server_now_ms - base_start) // duration_ms
    return f"{pub['service_date']}:{pub['revision']}:c{cycle_idx}"


def _compute_cycle_window(pub: dict[str, Any], server_now_ms: int) -> tuple[int, int, int]:
    """
    Compute (day_start_ms, day_end_ms, offset_ms) for the active broadcast.
    For a full 24h day (duration >= 86_400_000ms), uses day_start_ms directly.
    For a short Stage-A test loop (e.g. 90s), aligns deterministically to wall clock modulo duration_ms
    so multiple clients always synchronize to the exact same millisecond.
    """
    duration_ms = int(pub["duration_ms"])
    base_start = int(pub["day_start_ms"])
    if duration_ms <= 0:
        return base_start, base_start, 0
    if duration_ms >= 86_000_000:
        offset = max(0, min(duration_ms, server_now_ms - base_start))
        return base_start, base_start + duration_ms, offset

    offset = (server_now_ms - base_start) % duration_ms
    cycle_start = server_now_ms - offset
    return cycle_start, cycle_start + duration_ms, offset


def _parse_byte_range(range_header: str, file_size: int) -> tuple[int, int] | None:
    """
    Parse RFC 9110 single byte range header.
    Returns (start, end) inclusive, or None if unsatisfiable (416).
    """
    m = RANGE_RE.match(range_header.strip())
    if not m:
        return None
    start_s, end_s = m.group(1), m.group(2)
    if start_s == "" and end_s == "":
        return None
    if start_s == "":
        # Suffix range: last N bytes
        suffix = int(end_s)
        if suffix <= 0 or file_size == 0:
            return None
        start = max(0, file_size - suffix)
        end = file_size - 1
    else:
        start = int(start_s)
        end = int(end_s) if end_s != "" else file_size - 1
        if start >= file_size:
            return None
        end = min(end, file_size - 1)
        if start > end:
            return None
    return start, end


def _file_chunk_iterator(path: Path, start: int, length: int, chunk_size: int = 65536):
    with path.open("rb") as f:
        f.seek(start)
        remaining = length
        while remaining > 0:
            chunk = f.read(min(chunk_size, remaining))
            if not chunk:
                break
            remaining -= len(chunk)
            yield chunk


def create_app(config: RadioConfig | None = None, clock_fn=_now_ms) -> FastAPI:
    cfg = config or load_config()
    cfg.ensure_dirs()
    init_db(cfg.db_path)

    app = FastAPI(title="Sandrone Radio CH0713", docs_url=None, redoc_url=None)

    @app.get("/healthz")
    def healthz():
        return {"status": "ok", "channel": cfg.channel_id}

    @app.get("/readyz")
    def readyz():
        pub = _load_active_published(cfg, clock_fn())
        if not pub:
            return JSONResponse(
                status_code=503,
                content={"ready": False, "reason": "no_published_broadcast"},
            )
        media_path = cfg.broadcast_dir / pub["media_rel_path"]
        if not media_path.is_file():
            return JSONResponse(
                status_code=503,
                content={"ready": False, "reason": "media_file_missing"},
            )
        return {
            "ready": True,
            "serviceDate": pub["service_date"],
            "revision": pub["revision"],
            "mode": pub["mode"],
        }

    @app.get("/api/v1/now")
    def get_now():
        now_ms = clock_fn()
        pub = _load_active_published(cfg, now_ms)
        if not pub:
            return JSONResponse(
                content={
                    "serverNowMs": now_ms,
                    "serviceDate": None,
                    "zone": cfg.timezone,
                    "dayStartMs": None,
                    "dayEndMs": None,
                    "revision": None,
                    "cycleId": None,
                    "mode": "offline",
                    "mediaUrl": None,
                    "durationMs": 0,
                    "current": None,
                    "next": None,
                    "mixWindows": [],
                    "windowCursor": 0,
                },
                headers={"Cache-Control": "no-store"},
            )

        manifest_path = cfg.broadcast_dir / pub["manifest_rel_path"]
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        day_start_ms, day_end_ms, offset_ms = _compute_cycle_window(pub, now_ms)
        events = manifest.get("events", [])

        current_ev = None
        next_ev = None
        current_idx = 0
        is_short_loop = int(pub["duration_ms"]) < 86_000_000
        for idx, ev in enumerate(events):
            if int(ev["startMs"]) <= offset_ms < int(ev["endMs"]):
                current_ev = _project_public_event(ev, "current")
                current_idx = idx
                if idx + 1 < len(events):
                    next_ev = _project_public_event(events[idx + 1], "future")
                elif is_short_loop and len(events) > 0:
                    next_ev = _project_public_event(events[0], "future")
                break

        payload = {
            "serverNowMs": now_ms,
            "serviceDate": pub["service_date"],
            "zone": pub["timezone"],
            "dayStartMs": day_start_ms,
            "dayEndMs": day_end_ms,
            "revision": pub["revision"],
            "cycleId": _compute_cycle_id(pub, now_ms),
            "mode": pub["mode"],
            "mediaUrl": f"/media/{pub['service_date']}/{pub['revision']}/day.m4a",
            "durationMs": int(pub["duration_ms"]),
            "current": current_ev,
            "next": next_ev,
            "mixWindows": _project_public_mix_windows(manifest),
            "windowCursor": current_idx,
        }
        return JSONResponse(content=payload, headers={"Cache-Control": "no-store"})

    @app.get("/api/v1/next-day")
    def get_next_day():
        """Pre-fetch tomorrow's metadata before midnight without exposing future scripts."""
        now_ms = clock_fn()
        tz = ZoneInfo(cfg.timezone)
        today_dt = datetime.fromtimestamp(now_ms / 1000.0, tz=tz)
        from datetime import timedelta
        tomorrow_str = (today_dt + timedelta(days=1)).strftime("%Y-%m-%d")
        conn = connect_db(cfg.db_path)
        try:
            row = conn.execute(
                "SELECT service_date, revision, mode, day_start_ms, duration_ms, etag FROM published_days WHERE service_date = ?",
                (tomorrow_str,),
            ).fetchone()
            if not row:
                row = conn.execute(
                    "SELECT service_date, revision, mode, day_start_ms, duration_ms, etag FROM published_days WHERE service_date = 'evergreen' OR mode = 'evergreen' LIMIT 1"
                ).fetchone()
        finally:
            conn.close()

        if not row:
            return JSONResponse(
                content={"ready": False, "serviceDate": tomorrow_str, "mode": "offline"},
                headers={"Cache-Control": "no-store"},
            )
        return JSONResponse(
            content={
                "ready": True,
                "serviceDate": row["service_date"],
                "revision": row["revision"],
                "mode": row["mode"],
                "dayStartMs": int(row["day_start_ms"]),
                "durationMs": int(row["duration_ms"]),
                "mediaUrl": f"/media/{row['service_date']}/{row['revision']}/day.m4a",
            },
            headers={"Cache-Control": "no-store"},
        )

    def _is_visible_published(svc_date: str, revision: str, now_ms: int) -> bool:
        """Only allow currently published or historical revisions <= today (or evergreen). Never leak future days."""
        today_str = datetime.fromtimestamp(now_ms / 1000, tz=ZoneInfo(cfg.timezone)).strftime("%Y-%m-%d")
        if svc_date != "evergreen" and svc_date > today_str:
            return False
        conn = connect_db(cfg.db_path)
        try:
            row = conn.execute(
                "SELECT 1 FROM published_days WHERE service_date = ? AND revision = ?",
                (svc_date, revision),
            ).fetchone()
            if row:
                return True
            hist = conn.execute(
                "SELECT 1 FROM published_history WHERE service_date = ? AND revision = ?",
                (svc_date, revision),
            ).fetchone()
            return hist is not None
        finally:
            conn.close()

    @app.get("/api/v1/schedule")
    def get_schedule(
        day: str | None = Query(default=None),
        rev: str | None = Query(default=None),
        cursor: int = Query(default=0, ge=0),
        limit: int = Query(default=50, ge=1, le=200),
    ):
        now_ms = clock_fn()
        pub = _load_active_published(cfg, now_ms)
        if day and rev:
            svc_date, revision = day, rev
        else:
            if not pub:
                raise HTTPException(status_code=404, detail="no_published_broadcast")
            svc_date = day or pub["service_date"]
            revision = rev or pub["revision"]

        if not SAFE_SEGMENT_RE.match(svc_date) or not SAFE_SEGMENT_RE.match(revision):
            raise HTTPException(status_code=400, detail="invalid_identifier")
        if not _is_visible_published(svc_date, revision, now_ms):
            raise HTTPException(status_code=404, detail="revision_not_published_or_future")

        manifest_path = cfg.broadcast_dir / svc_date / revision / "manifest.json"
        if not manifest_path.is_file():
            raise HTTPException(status_code=404, detail="manifest_not_found")

        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        today_str = datetime.fromtimestamp(now_ms / 1000.0, tz=ZoneInfo(cfg.timezone)).strftime("%Y-%m-%d")
        # Project past service dates as fully aired even when today is offline or evergreen!
        if svc_date != "evergreen" and svc_date < today_str:
            offset_ms = int(manifest["durationMs"])
        elif pub is not None and pub["service_date"] == svc_date and pub["revision"] == revision:
            _, _, offset_ms = _compute_cycle_window(pub, now_ms)
        else:
            dur_ms = max(1, int(manifest.get("durationMs") or 1))
            if svc_date == "evergreen":
                offset_ms = now_ms % dur_ms
            else:
                day_start = int(manifest.get("dayStartMs") or 0)
                offset_ms = max(0, min(dur_ms, now_ms - day_start))
        raw_events = manifest.get("events", [])

        projected: list[dict[str, Any]] = []
        specials: list[dict[str, Any]] = []
        for ev in raw_events:
            start_ms = int(ev["startMs"])
            end_ms = int(ev["endMs"])
            if offset_ms >= end_ms:
                status = "past"
            elif start_ms <= offset_ms < end_ms:
                status = "current"
            else:
                status = "future"
            item = _project_public_event(ev, status)
            projected.append(item)
            if item["isSpecial"]:
                specials.append(item)

        page = projected[cursor : cursor + limit]
        next_cursor = cursor + limit if cursor + limit < len(projected) else None
        return JSONResponse(
            content={
                "serviceDate": svc_date,
                "revision": revision,
                "durationMs": int(manifest["durationMs"]),
                "total": len(projected),
                "cursor": cursor,
                "nextCursor": next_cursor,
                "items": page,
                "specials": specials,
                "mixWindows": _project_public_mix_windows(manifest),
            },
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/api/v1/cues")
    def get_cues(
        day: str | None = Query(default=None),
        rev: str | None = Query(default=None),
        fromMs: int = Query(default=0, ge=0),
        toMs: int = Query(default=90_000, ge=0),
    ):
        now_ms = clock_fn()
        pub = _load_active_published(cfg, now_ms)
        if day and rev:
            svc_date, revision = day, rev
        else:
            if not pub:
                raise HTTPException(status_code=404, detail="no_published_broadcast")
            svc_date = day or pub["service_date"]
            revision = rev or pub["revision"]

        if not SAFE_SEGMENT_RE.match(svc_date) or not SAFE_SEGMENT_RE.match(revision):
            raise HTTPException(status_code=400, detail="invalid_identifier")
        if not _is_visible_published(svc_date, revision, now_ms):
            raise HTTPException(status_code=404, detail="revision_not_published_or_future")

        cues_path = cfg.broadcast_dir / svc_date / revision / "cues.json"
        if not cues_path.is_file():
            raise HTTPException(status_code=404, detail="cues_not_found")

        data = json.loads(cues_path.read_text(encoding="utf-8"))
        today_str = datetime.fromtimestamp(now_ms / 1000.0, tz=ZoneInfo(cfg.timezone)).strftime("%Y-%m-%d")
        # For a past service_date (replay), allow full duration even when today is offline or evergreen!
        if svc_date != "evergreen" and svc_date < today_str:
            allowed_ceiling_ms = min(toMs, int(data.get("durationMs") or toMs))
        elif pub is not None and pub["service_date"] == svc_date and pub["revision"] == revision:
            _, _, offset_ms = _compute_cycle_window(pub, now_ms)
            allowed_ceiling_ms = min(toMs, offset_ms + 5_000)
        else:
            dur_ms = max(1, int(data.get("durationMs") or 1))
            if svc_date == "evergreen":
                offset_ms = now_ms % dur_ms
            else:
                offset_ms = dur_ms
            allowed_ceiling_ms = min(toMs, offset_ms + 5_000)

        # Guard against toMs < fromMs empty-polling trap on short cycle rollover
        effective_to_ms = max(fromMs, allowed_ceiling_ms) if allowed_ceiling_ms < fromMs else allowed_ceiling_ms
        matched = []
        if allowed_ceiling_ms >= fromMs:
            for cue in data.get("cues", []):
                c_start = int(cue["startMs"])
                c_hide = int(cue["hideMs"])
                if c_hide > fromMs and c_start <= allowed_ceiling_ms:
                    matched.append(
                        {
                            "id": cue["id"],
                            "eventId": cue["eventId"],
                            "startMs": c_start,
                            "spokenEndMs": int(cue["spokenEndMs"]),
                            "hideMs": c_hide,
                            "text": cue["text"],
                        }
                    )

        return JSONResponse(
            content={
                "serviceDate": svc_date,
                "revision": revision,
                "fromMs": fromMs,
                "toMs": effective_to_ms,
                "cues": matched,
            },
            headers={"Cache-Control": "no-store"},
        )

    @app.api_route("/media/{day}/{revision}/day.m4a", methods=["GET", "HEAD"])
    def serve_media(
        day: str,
        revision: str,
        request: Request,
        range_header: str | None = Header(default=None, alias="Range"),
        if_range: str | None = Header(default=None, alias="If-Range"),
    ):
        if not SAFE_SEGMENT_RE.match(day) or not SAFE_SEGMENT_RE.match(revision):
            raise HTTPException(status_code=400, detail="invalid_media_path")
        if not _is_visible_published(day, revision, clock_fn()):
            raise HTTPException(status_code=404, detail="media_not_published_or_future")

        media_path = (cfg.broadcast_dir / day / revision / "day.m4a").resolve()
        try:
            media_path.relative_to(cfg.broadcast_dir.resolve())
        except ValueError:
            raise HTTPException(status_code=403, detail="forbidden")

        if not media_path.is_file():
            raise HTTPException(status_code=404, detail="media_not_found")

        file_size = media_path.stat().st_size
        manifest_path = media_path.parent / "manifest.json"
        etag = f'"{file_size}-{int(media_path.stat().st_mtime)}"'
        if manifest_path.is_file():
            try:
                etag = json.loads(manifest_path.read_text(encoding="utf-8")).get("etag", etag)
            except Exception:
                pass

        base_headers = {
            "Accept-Ranges": "bytes",
            "ETag": etag,
            "Cache-Control": "public, max-age=31536000, immutable",
        }

        # Honor If-Range: if mismatched, ignore Range and serve full 200
        effective_range = range_header
        if effective_range and if_range and if_range.strip() != etag:
            effective_range = None

        if not effective_range:
            headers = {**base_headers, "Content-Length": str(file_size)}
            if request.method == "HEAD":
                return Response(status_code=200, headers=headers, media_type="audio/mp4")
            return StreamingResponse(
                _file_chunk_iterator(media_path, 0, file_size),
                status_code=200,
                headers=headers,
                media_type="audio/mp4",
            )

        parsed = _parse_byte_range(effective_range, file_size)
        if parsed is None:
            return Response(
                status_code=416,
                headers={**base_headers, "Content-Range": f"bytes */{file_size}"},
            )

        start, end = parsed
        length = end - start + 1
        headers = {
            **base_headers,
            "Content-Range": f"bytes {start}-{end}/{file_size}",
            "Content-Length": str(length),
        }
        if request.method == "HEAD":
            return Response(status_code=206, headers=headers, media_type="audio/mp4")
        return StreamingResponse(
            _file_chunk_iterator(media_path, start, length),
            status_code=206,
            headers=headers,
            media_type="audio/mp4",
        )

    # Serve built Vite dist/ assets and SPA routes (/ and /demo)
    @app.get("/{full_path:path}")
    def serve_frontend(full_path: str):
        if full_path.startswith("api/") or full_path.startswith("media/"):
            raise HTTPException(status_code=404, detail="not_found")
        dist = cfg.static_dist_dir
        if not dist.is_dir():
            return JSONResponse(
                status_code=200,
                content={"message": "Frontend dist not built yet. Run npm run build."},
            )
        candidate = (dist / full_path).resolve()
        try:
            candidate.relative_to(dist.resolve())
            if full_path and candidate.is_file():
                return FileResponse(candidate)
        except ValueError:
            pass
        index_html = dist / "index.html"
        if index_html.is_file():
            return FileResponse(index_html)
        raise HTTPException(status_code=404, detail="index_not_found")

    return app


app = create_app()
