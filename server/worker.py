from __future__ import annotations

import logging
import os
import socket
import time
import uuid
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from .calendar_facts import seed_offline_calendar_facts
from .config import RadioConfig, load_config
from .db import connect_db, init_db
from .deepseek_editor import generate_scripts_for_day_plan
from .jobs import acquire_or_reuse_job, complete_job, fail_job, heartbeat_job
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
    return f"worker-{socket.gethostname()}-{os.getpid()}-{uuid.uuid4().hex[:8]}"


def resolve_holiday_tag_for_date(db_path, service_date: str) -> str | None:
    """
    Resolve holiday_tag strictly from tomorrow's target service_date and verified calendar_facts,
    NEVER from the host machine's current date!
    """
    conn = connect_db(db_path)
    try:
        row = conn.execute(
            """
            SELECT id, content FROM calendar_facts
            WHERE date_start <= ? AND date_end >= ? AND category = 'holiday' AND spoiler_level != 'blocked'
            ORDER BY id ASC LIMIT 1
            """,
            (service_date, service_date),
        ).fetchone()
        if not row:
            return None
        fid = str(row["id"]).lower()
        content = str(row["content"])
        if "0101" in fid or "元旦" in content:
            return "new_year"
        if "1231" in fid or "年末" in content:
            return "year_end"
        if "1225" in fid or "圣诞" in content:
            return "winter_holiday"
        return fid
    finally:
        conn.close()


def worker_tick(
    config: RadioConfig,
    now_local: datetime | None = None,
    pool_id: str = "default",
    auto_expand_pool: bool = False,
    lease_owner: str | None = None,
) -> dict[str, Any]:
    """
    Single idempotent pass of the NAS daily production worker:
    - Uses a unique per-instance lease_owner.
    - NEVER expands a manually curated pool unless auto_expand_pool=True is explicitly requested!
    - NEVER auto-publishes synthetic 90s demo_synth audio as evergreen.
    - NEVER overwrites an already-published live day revision with fixed 'r001'.
    - Resolves tomorrow's holiday_tag from tomorrow's target service_date & verified calendar_facts.
    - Enforces strict step dependency chain (08:00 plan -> 09:00 script/export -> 18:00 voice check
      -> 20:00 render ONLY when preflight passes -> 22:00 pre-publish ONLY when ready).
    """
    config.ensure_dirs()
    init_db(config.db_path)
    owner = lease_owner or make_worker_owner()

    # Write worker heartbeat file for Docker healthcheck
    hb_file = config.state_dir / "worker_heartbeat.txt"
    hb_file.write_text(f"{datetime.now().isoformat()} {owner}\n", encoding="utf-8")

    # Seed offline calendar_facts if table is completely empty
    conn = connect_db(config.db_path)
    try:
        fact_cnt = conn.execute("SELECT COUNT(*) AS n FROM calendar_facts").fetchone()["n"]
    finally:
        conn.close()
    if fact_cnt == 0:
        seed_offline_calendar_facts(config.db_path)

    tz = ZoneInfo(config.timezone)
    now_dt = now_local or datetime.now(tz)
    tomorrow = (now_dt + timedelta(days=1)).strftime("%Y-%m-%d")
    hour = now_dt.hour
    revision = "r001"
    actions: list[str] = []

    # Never overwrite an already-published live day
    conn = connect_db(config.db_path)
    try:
        already_pub = conn.execute(
            "SELECT revision FROM published_days WHERE service_date = ?",
            (tomorrow,),
        ).fetchone()
    finally:
        conn.close()
    if already_pub:
        return {
            "nowLocal": now_dt.isoformat(),
            "targetDate": tomorrow,
            "holidayTag": resolve_holiday_tag_for_date(config.db_path, tomorrow),
            "actions": [f"already_published:{tomorrow}/{already_pub['revision']}"],
        }

    holiday_tag = resolve_holiday_tag_for_date(config.db_path, tomorrow)

    # 08:00+ Scan library & plan tomorrow (respecting curated pool boundary!)
    plan_ok = False
    if hour >= 8:
        job = acquire_or_reuse_job(
            config.db_path, tomorrow, revision, "scan_and_plan", f"{tomorrow}-{pool_id}", lease_owner=owner
        )
        if job.already_completed:
            plan_ok = True
        else:
            try:
                scan_music_library(config.music_dir, config.db_path)
                if auto_expand_pool:
                    add_all_playable_tracks_to_pool(config.db_path, pool_id)
                plan = generate_day_plan(
                    config.db_path,
                    config.channel_id,
                    tomorrow,
                    pool_id,
                    revision=revision,
                    tz_name=config.timezone,
                    holiday_tag=holiday_tag,
                )
                heartbeat_job(config.db_path, job.job_id)
                complete_job(
                    config.db_path,
                    job.job_id,
                    {"events": plan.total_events, "holidayTag": holiday_tag},
                )
                actions.append(f"planned:{tomorrow}/{revision}:holiday={holiday_tag}")
                plan_ok = True
            except Exception as exc:
                fail_job(config.db_path, job.job_id, str(exc))
                actions.append(f"plan_failed:{exc}")

    # 09:00+ Script & export TTS ONLY if plan succeeded
    script_ok = False
    if hour >= 9 and plan_ok:
        job = acquire_or_reuse_job(
            config.db_path, tomorrow, revision, "script_and_export", f"{tomorrow}-{revision}", lease_owner=owner
        )
        if job.already_completed:
            script_ok = True
        else:
            try:
                rep = generate_scripts_for_day_plan(config.db_path, tomorrow, revision)
                exp = export_tts_packages(config.db_path, config.exchange_dir, tomorrow, revision)
                complete_job(
                    config.db_path,
                    job.job_id,
                    {"lines": rep.total_lines, "exportedPacks": len(exp.packs)},
                )
                actions.append(f"scripted_and_exported:{tomorrow}/{revision}")
                script_ok = True
            except Exception as exc:
                fail_job(config.db_path, job.job_id, str(exc))
                actions.append(f"script_failed:{exc}")

    # 18:00+ Voice completeness check
    if hour >= 18 and script_ok:
        pf = preflight_production_plan(config, tomorrow, revision)
        if not pf.ok:
            actions.append(f"voice_check_pending:{len(pf.reasons)}_issues")
        else:
            actions.append("voice_check_ready")

    # 20:00+ Render ONLY if preflight passes (status == 'validated' & all takes publishable)
    render_ok = False
    if hour >= 20 and script_ok:
        pf = preflight_production_plan(config, tomorrow, revision)
        if pf.ok:
            job = acquire_or_reuse_job(
                config.db_path, tomorrow, revision, "render", f"{tomorrow}-{revision}", lease_owner=owner
            )
            if job.already_completed:
                render_ok = True
            else:
                try:
                    res = render_plan_streaming_m4a(config, tomorrow, revision)
                    complete_job(config.db_path, job.job_id, {"durationMs": res.duration_ms})
                    actions.append(f"rendered:{tomorrow}/{revision}")
                    render_ok = True
                except Exception as exc:
                    fail_job(config.db_path, job.job_id, str(exc))
                    actions.append(f"render_failed:{exc}")
        else:
            actions.append(f"render_blocked:{pf.reasons[0]}")

    # 22:00+ Pre-publish ONLY if render succeeded & status == 'ready'
    if hour >= 22 and render_ok:
        job = acquire_or_reuse_job(
            config.db_path, tomorrow, revision, "publish", f"{tomorrow}-{revision}", lease_owner=owner
        )
        if not job.already_completed:
            try:
                publish_revision(config, tomorrow, revision, mode="live", strict_production_qc=True)
                complete_job(config.db_path, job.job_id, {"published": True})
                actions.append(f"published:{tomorrow}/{revision}")
            except Exception as exc:
                fail_job(config.db_path, job.job_id, str(exc))
                actions.append(f"publish_failed:{exc}")

    return {
        "nowLocal": now_dt.isoformat(),
        "targetDate": tomorrow,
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
