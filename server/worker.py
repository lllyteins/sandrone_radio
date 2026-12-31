from __future__ import annotations

import logging
import os
import socket
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from .config import RadioConfig, load_config
from .db import connect_db, init_db
from .calendar_facts import seed_offline_calendar_facts
from .deepseek_editor import ensure_editorial_sheet, generate_scripts_for_day_plan
from .jobs import LeaseLostError, LeaseRenewer, acquire_or_reuse_job, complete_job, fail_job, heartbeat_job
from .pools import add_all_playable_tracks_to_pool
from .production_mixer import (
    preflight_production_plan,
    publish_revision,
    render_plan_streaming_m4a,
)
from .scanner import scan_music_library
from .scheduler import generate_day_plan
from .tts_exchange import export_tts_packages

logger = logging.getLogger("sandrone_radio.worker")


def make_worker_owner() -> str:
    return f"worker-{socket.gethostname()}-{os.getpid()}-{uuid.uuid4().hex[:6]}"


def resolve_holiday_tag_for_date(db_path: Path, service_date: str) -> str | None:
    """Resolve holiday tag strictly from target service_date (YYYY-MM-DD) & verified calendar_facts."""
    mmdd = service_date[5:10]
    if mmdd == "01-01":
        return "new_year"
    if mmdd == "12-31":
        return "new_year_eve"
    if mmdd in ("12-24", "12-25"):
        return "christmas"
    if mmdd in ("12-26", "12-27", "12-28", "12-29", "12-30"):
        return "post_christmas"

    conn = connect_db(db_path)
    try:
        row = conn.execute(
            """
            SELECT id, content FROM calendar_facts
            WHERE category = 'holiday'
              AND date_start <= ?
              AND date_end >= ?
            ORDER BY id DESC LIMIT 1
            """,
            (service_date, service_date),
        ).fetchone()
        if not row:
            return None
        fid = str(row["id"])
        # Map canonical station calendar IDs to pool holiday_tags where applicable
        if fid.endswith("0101"):
            return "new_year"
        if fid.endswith("1231"):
            return "new_year_eve"
        return fid
    finally:
        conn.close()


def _get_plan_status(db_path: Path, service_date: str, revision: str) -> str | None:
    conn = connect_db(db_path)
    try:
        row = conn.execute(
            "SELECT status FROM day_plans WHERE service_date = ? AND revision = ?",
            (service_date, revision),
        ).fetchone()
        return str(row["status"]) if row else None
    finally:
        conn.close()


def _resolve_target_revision(db_path: Path, service_date: str, explicit_revision: str | None) -> str:
    if explicit_revision:
        return explicit_revision
    conn = connect_db(db_path)
    try:
        row = conn.execute(
            """
            SELECT revision FROM day_plans
            WHERE service_date = ? AND status != 'superseded'
            ORDER BY updated_at DESC, revision DESC LIMIT 1
            """,
            (service_date,),
        ).fetchone()
        return str(row["revision"]) if row else "r001"
    finally:
        conn.close()


def worker_tick(
    config: RadioConfig,
    now_local: datetime | None = None,
    pool_id: str | None = None,
    auto_expand_pool: bool = False,
    lease_owner: str | None = None,
    revision: str | None = None,
    target_date: str | None = None,
    voice_version: str | None = None,
    reference_id: str = "",
    strict_capacity: bool | None = None,
) -> dict[str, Any]:
    """
    Single idempotent pass of the NAS daily production worker driven strictly by persistent DB state:
    - 08:00+ : if no plan exists -> snapshot scan & plan -> status='draft'
    - 09:00+ :
        1) if status == 'draft' -> script -> status='scripted'
        2) if status == 'scripted' -> export_tts -> status='awaiting_voice' (resumable if export failed!)
    - 18:00+ : if status in ('scripted','awaiting_voice','preview_voiced','validated') -> voice check
    - 20:00+ : if status == 'validated' -> preflight & render -> status='ready'
    - 22:00+ : if status == 'ready' -> independently verify & atomic publish -> status='published'
    - status == 'published' (or already in published_days for target revision) -> idempotent no-op.
    Never relies on in-memory `render_ok` across ticks or restarts, and fences all job commits with owner+epoch.
    """
    from .library import scan_library_snapshot

    config.ensure_dirs()
    init_db(config.db_path)
    owner = lease_owner or make_worker_owner()
    effective_pool = pool_id or os.environ.get("RADIO_WORKER_POOL_ID", "default")
    eff_strict_cap = (
        strict_capacity
        if strict_capacity is not None
        else os.environ.get("RADIO_WORKER_STRICT_CAPACITY", "1").strip().lower() in ("1", "true", "yes")
    )

    hb_file = config.state_dir / "worker_heartbeat.txt"

    def _touch_heartbeat() -> None:
        hb_file.write_text(f"{datetime.now().isoformat()} {owner}\n", encoding="utf-8")

    _touch_heartbeat()

    conn = connect_db(config.db_path)
    try:
        fact_cnt = conn.execute("SELECT COUNT(*) AS n FROM calendar_facts").fetchone()["n"]
    finally:
        conn.close()
    if fact_cnt == 0:
        seed_offline_calendar_facts(config.db_path)

    tz = ZoneInfo(config.timezone)
    now_dt = now_local or datetime.now(tz)
    tomorrow = target_date or (now_dt + timedelta(days=1)).strftime("%Y-%m-%d")
    hour = now_dt.hour
    target_rev = _resolve_target_revision(config.db_path, tomorrow, revision)
    actions: list[str] = []

    # Check if THIS target revision is already published BEFORE resolving holiday tags or starting jobs
    conn = connect_db(config.db_path)
    try:
        already_pub = conn.execute(
            "SELECT revision FROM published_days WHERE service_date = ?",
            (tomorrow,),
        ).fetchone()
    finally:
        conn.close()
    if already_pub and (revision is None or already_pub["revision"] == target_rev):
        return {
            "nowLocal": now_dt.isoformat(),
            "targetDate": tomorrow,
            "revision": already_pub["revision"],
            "holidayTag": None,
            "actions": [f"already_published:{tomorrow}/{already_pub['revision']}"],
        }

    holiday_tag = resolve_holiday_tag_for_date(config.db_path, tomorrow)

    plan_status = _get_plan_status(config.db_path, tomorrow, target_rev)

    # 08:00+ Snapshot-protected scan & plan tomorrow if no plan exists yet
    if hour >= 8 and plan_status is None:
        job = acquire_or_reuse_job(
            config.db_path, tomorrow, target_rev, "scan_and_plan", f"{tomorrow}-{effective_pool}", lease_owner=owner
        )
        if not job.already_completed:
            try:
                with LeaseRenewer(config.db_path, job, lease_seconds=300, interval_sec=30.0, on_heartbeat=_touch_heartbeat) as renewer:
                    snap_res = scan_library_snapshot(
                        config.music_dir,
                        config.db_path,
                        root_id="default",
                        auto_approve_pool=effective_pool if auto_expand_pool else None,
                    )
                    if snap_res.status.startswith("aborted_"):
                        actions.append(f"scan_aborted_snapshot_preserved:{snap_res.status}")
                        fail_job(
                            config.db_path,
                            job,
                            f"scan_aborted:{snap_res.status}:{snap_res.error_reason or ''}",
                        )
                        return {
                            "nowLocal": now_dt.isoformat(),
                            "targetDate": tomorrow,
                            "revision": target_rev,
                            "holidayTag": holiday_tag,
                            "actions": actions,
                        }
                    elif auto_expand_pool:
                        add_all_playable_tracks_to_pool(config.db_path, effective_pool)
                    plan = generate_day_plan(
                        config.db_path,
                        config.channel_id,
                        tomorrow,
                        effective_pool,
                        revision=target_rev,
                        tz_name=config.timezone,
                        holiday_tag=holiday_tag,
                        strict_capacity=eff_strict_cap,
                    )
                    if renewer.lease_lost_error is not None:
                        raise renewer.lease_lost_error
                heartbeat_job(config.db_path, job)
                _touch_heartbeat()
                complete_job(config.db_path, job, {"events": plan.total_events, "holidayTag": holiday_tag})
                actions.append(f"planned:{tomorrow}/{target_rev}:holiday={holiday_tag}")
            except LeaseLostError as exc:
                actions.append(f"plan_lease_lost:{exc}")
                return {
                    "nowLocal": now_dt.isoformat(),
                    "targetDate": tomorrow,
                    "revision": target_rev,
                    "holidayTag": holiday_tag,
                    "actions": actions,
                }
            except Exception as exc:
                try:
                    fail_job(config.db_path, job, str(exc))
                except LeaseLostError:
                    pass
                actions.append(f"plan_failed:{exc}")
        plan_status = _get_plan_status(config.db_path, tomorrow, target_rev)

    # 09:00+ Checkpoint A: Write scripts ONLY if plan_status == 'draft'
    if hour >= 9 and plan_status == "draft":
        job = acquire_or_reuse_job(
            config.db_path, tomorrow, target_rev, "script", f"{tomorrow}-{target_rev}", lease_owner=owner
        )
        if not job.already_completed:
            try:
                with LeaseRenewer(config.db_path, job, lease_seconds=300, interval_sec=30.0, on_heartbeat=_touch_heartbeat) as renewer:
                    sheet = ensure_editorial_sheet(config.db_path, tomorrow, target_rev)
                    rep = generate_scripts_for_day_plan(config.db_path, tomorrow, target_rev)
                    if renewer.lease_lost_error is not None:
                        raise renewer.lease_lost_error
                heartbeat_job(config.db_path, job)
                _touch_heartbeat()
                if rep.blocked_by_failure_gate or rep.plan_status == "script_failed":
                    err_msg = f"editorial_failure_gate:degraded={rep.degraded_to_music_only}/total={rep.total_slots}"
                    fail_job(config.db_path, job, err_msg)
                    actions.append(f"script_failed:{tomorrow}/{target_rev}:{err_msg}")
                else:
                    complete_job(
                        config.db_path,
                        job,
                        {
                            "lines": rep.total_lines,
                            "apiRequests": rep.api_requests_count,
                            "editorialSheetStatus": sheet.get("status"),
                            "editorialSheetSource": sheet.get("source"),
                        },
                    )
                    actions.append(f"scripted:{tomorrow}/{target_rev}:sheet={sheet.get('status')}")
            except LeaseLostError as exc:
                actions.append(f"script_lease_lost:{exc}")
                return {
                    "nowLocal": now_dt.isoformat(),
                    "targetDate": tomorrow,
                    "revision": target_rev,
                    "holidayTag": holiday_tag,
                    "actions": actions,
                }
            except Exception as exc:
                try:
                    fail_job(config.db_path, job, str(exc))
                except LeaseLostError:
                    pass
                actions.append(f"script_failed:{exc}")
        plan_status = _get_plan_status(config.db_path, tomorrow, target_rev)

    # 09:00+ Checkpoint B: Export TTS independently when plan_status == 'scripted' (resumable if export failed!)
    if hour >= 9 and plan_status == "scripted":
        job = acquire_or_reuse_job(
            config.db_path, tomorrow, target_rev, "export_tts", f"{tomorrow}-{target_rev}", lease_owner=owner
        )
        if not job.already_completed:
            try:
                tts_provider = os.environ.get("RADIO_TTS_PROVIDER", "qwen-1.7b").strip().lower()
                if tts_provider == "han960-w8":
                    profile_path_str = os.environ.get("RADIO_TTS_PROFILE", "").strip()
                    if not profile_path_str or not Path(profile_path_str).is_file():
                        raise ValueError("RADIO_TTS_PROVIDER=han960-w8 requires existing RADIO_TTS_PROFILE path")
                    import json as _json
                    from tools.tts import han960_adapter
                    profile_doc = _json.loads(Path(profile_path_str).read_text(encoding="utf-8"))
                    run_root = han960_adapter.stage_han960_run(config, profile_doc, tomorrow, target_rev)
                    heartbeat_job(config.db_path, job)
                    _touch_heartbeat()
                    if run_root is None:
                        complete_job(config.db_path, job, {"provider": "han960-w8", "allCached": True})
                        actions.append(f"voiced_from_cache_han960:{tomorrow}/{target_rev}")
                    else:
                        complete_job(config.db_path, job, {"provider": "han960-w8", "runId": run_root.name})
                        actions.append(f"staged_han960:{tomorrow}/{target_rev}:run={run_root.name}")
                elif tts_provider == "qwen-1.7b":
                    eff_voice = voice_version or os.environ.get("RADIO_VOICE_VERSION", "ch0713-production-v1")
                    exp = export_tts_packages(
                        config.db_path,
                        config.exchange_dir,
                        tomorrow,
                        target_rev,
                        voice_version=eff_voice,
                        reference_id=reference_id,
                    )
                    heartbeat_job(config.db_path, job)
                    _touch_heartbeat()
                    complete_job(config.db_path, job, {"provider": "qwen-1.7b", "exportedPacks": len(exp.packs)})
                    actions.append(f"exported_tts:{tomorrow}/{target_rev}:packs={len(exp.packs)}")
                else:
                    raise ValueError(f"Unsupported RADIO_TTS_PROVIDER: {tts_provider!r}")
            except LeaseLostError as exc:
                actions.append(f"export_lease_lost:{exc}")
            except Exception as exc:
                try:
                    fail_job(config.db_path, job, str(exc))
                except LeaseLostError:
                    pass
                actions.append(f"export_failed:{exc}")
        plan_status = _get_plan_status(config.db_path, tomorrow, target_rev)

    # 18:00+ Voice completeness check (only while awaiting voice / validated)
    if hour >= 18 and plan_status in ("scripted", "awaiting_voice", "preview_voiced", "validated"):
        pf = preflight_production_plan(config, tomorrow, target_rev)
        if not pf.ok:
            actions.append(f"voice_check_pending:{len(pf.reasons)}_issues")
        else:
            actions.append("voice_check_ready")

    # 20:00+ Render when persistent status == 'validated' OR recovering an interrupted 'rendering' plan
    if hour >= 20 and plan_status in ("validated", "rendering"):
        # If recovering from 'rendering', allow render_plan_streaming_m4a to reconcile or re-render after lease check
        pf_ok = True
        pf_reason = ""
        if plan_status == "validated":
            pf = preflight_production_plan(config, tomorrow, target_rev)
            pf_ok = pf.ok
            pf_reason = pf.reasons[0] if pf.reasons else ""
        if pf_ok:
            job = acquire_or_reuse_job(
                config.db_path, tomorrow, target_rev, "render", f"{tomorrow}-{target_rev}",
                lease_owner=owner, lease_seconds=1800,
            )
            if not job.already_completed:
                try:
                    _touch_heartbeat()
                    with LeaseRenewer(
                        config.db_path,
                        job,
                        lease_seconds=1800,
                        interval_sec=30.0,
                        on_heartbeat=_touch_heartbeat,
                    ) as renewer:
                        res = render_plan_streaming_m4a(
                            config,
                            tomorrow,
                            target_rev,
                            lease_job=job,
                        )
                        if renewer.lease_lost_error is not None:
                            raise renewer.lease_lost_error
                    heartbeat_job(config.db_path, job, lease_seconds=1800)
                    _touch_heartbeat()
                    complete_job(config.db_path, job, {"durationMs": res.duration_ms})
                    actions.append(f"rendered:{tomorrow}/{target_rev}")
                except LeaseLostError as exc:
                    actions.append(f"render_lease_lost:{exc}")
                    # Immediately stop this tick on lease loss: NEVER continue into publish!
                    return {
                        "nowLocal": now_dt.isoformat(),
                        "targetDate": tomorrow,
                        "revision": target_rev,
                        "holidayTag": holiday_tag,
                        "actions": actions,
                    }
                except Exception as exc:
                    try:
                        fail_job(config.db_path, job, str(exc))
                    except LeaseLostError:
                        pass
                    actions.append(f"render_failed:{exc}")
        else:
            actions.append(f"render_blocked:{pf_reason}")
        plan_status = _get_plan_status(config.db_path, tomorrow, target_rev)

    # 22:00+ Pre-publish driven strictly by persistent status == 'ready' (survives separate ticks & restarts!)
    if hour >= 22 and plan_status == "ready":
        job = acquire_or_reuse_job(
            config.db_path, tomorrow, target_rev, "publish", f"{tomorrow}-{target_rev}", lease_owner=owner
        )
        if not job.already_completed:
            try:
                _touch_heartbeat()
                with LeaseRenewer(config.db_path, job, lease_seconds=300, interval_sec=30.0, on_heartbeat=_touch_heartbeat) as renewer:
                    publish_revision(
                        config,
                        tomorrow,
                        target_rev,
                        mode="live",
                        strict_production_qc=True,
                        lease_job=job,
                    )
                    if renewer.lease_lost_error is not None:
                        raise renewer.lease_lost_error
                complete_job(config.db_path, job, {"published": True})
                actions.append(f"published:{tomorrow}/{target_rev}")
            except LeaseLostError as exc:
                actions.append(f"publish_lease_lost:{exc}")
                return {
                    "nowLocal": now_dt.isoformat(),
                    "targetDate": tomorrow,
                    "revision": target_rev,
                    "holidayTag": holiday_tag,
                    "actions": actions,
                }
            except Exception as exc:
                try:
                    fail_job(config.db_path, job, str(exc))
                except LeaseLostError:
                    pass
                actions.append(f"publish_failed:{exc}")

    return {
        "nowLocal": now_dt.isoformat(),
        "targetDate": tomorrow,
        "revision": target_rev,
        "holidayTag": holiday_tag,
        "actions": actions,
    }


def run_worker_forever() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    interval_sec = int(os.environ.get("RADIO_WORKER_INTERVAL_SEC", "300"))
    cfg = load_config()
    owner = make_worker_owner()
    logger.info("Sandrone Radio worker started (owner=%s, channel=%s, interval=%ss)", owner, cfg.channel_id, interval_sec)
    while True:
        try:
            out = worker_tick(cfg, lease_owner=owner)
            if out["actions"]:
                logger.info("Worker tick actions: %s", out["actions"])
        except Exception as exc:
            logger.exception("Worker tick error: %s", exc)
        time.sleep(interval_sec)


if __name__ == "__main__":
    run_worker_forever()
