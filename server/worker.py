from __future__ import annotations

import logging
import os
import time
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from .config import RadioConfig, load_config
from .db import connect_db, init_db
from .deepseek_editor import generate_scripts_for_day_plan
from .jobs import acquire_or_reuse_job, complete_job, fail_job
from .pools import add_all_playable_tracks_to_pool
from .production_mixer import build_and_publish_evergreen, publish_revision, render_plan_streaming_m4a
from .scanner import scan_music_library
from .scheduler import generate_day_plan
from .tts_exchange import export_tts_packages

logger = logging.getLogger("sandrone_radio.worker")


def worker_tick(
    config: RadioConfig,
    now_local: datetime | None = None,
    pool_id: str = "default",
) -> dict[str, Any]:
    """
    Single idempotent pass of the NAS daily production worker:
    - Ensures an emergency evergreen broadcast exists.
    - Respects configurable local schedule hours (08:00 scan+plan, 09:00 script+export,
      18:00 voice check, 20:00 render, 22:00 pre-publish) using leased idempotent jobs.
    - Never overwrites an already-published live day revision.
    """
    config.ensure_dirs()
    init_db(config.db_path)

    tz = ZoneInfo(config.timezone)
    now_dt = now_local or datetime.now(tz)
    tomorrow = (now_dt + timedelta(days=1)).strftime("%Y-%m-%d")
    hour = now_dt.hour
    revision = "r001"
    actions: list[str] = []

    # Always maintain an emergency evergreen fallback
    conn = connect_db(config.db_path)
    try:
        has_evergreen = conn.execute(
            "SELECT 1 FROM published_days WHERE service_date = 'evergreen'"
        ).fetchone()
    finally:
        conn.close()

    if not has_evergreen:
        build_and_publish_evergreen(config)
        actions.append("built_evergreen")

    # 08:00+ Scan library & plan tomorrow
    if hour >= 8:
        job = acquire_or_reuse_job(config.db_path, tomorrow, revision, "scan_and_plan", f"{tomorrow}-{pool_id}")
        if not job.already_completed:
            try:
                scan_music_library(config.music_dir, config.db_path)
                add_all_playable_tracks_to_pool(config.db_path, pool_id)
                plan = generate_day_plan(config.db_path, config.channel_id, tomorrow, pool_id, revision=revision, tz_name=config.timezone)
                complete_job(config.db_path, job.job_id, {"events": plan.total_events})
                actions.append(f"planned:{tomorrow}/{revision}")
            except Exception as exc:
                fail_job(config.db_path, job.job_id, str(exc))
                actions.append(f"plan_failed:{exc}")

    # 09:00+ Generate scripts & export Colab TTS package
    if hour >= 9:
        job = acquire_or_reuse_job(config.db_path, tomorrow, revision, "script_and_export", f"{tomorrow}-{revision}")
        if not job.already_completed:
            try:
                rep = generate_scripts_for_day_plan(config.db_path, tomorrow, revision)
                exp = export_tts_packages(config.db_path, config.exchange_dir, tomorrow, revision)
                complete_job(
                    config.db_path,
                    job.job_id,
                    {"lines": rep.total_lines, "exportedPacks": len(exp.packs)},
                )
                actions.append(f"scripted_and_exported:{tomorrow}/{revision}")
            except Exception as exc:
                fail_job(config.db_path, job.job_id, str(exc))
                actions.append(f"script_failed:{exc}")

    # 20:00+ Render ready/validated plan (if not already rendered)
    if hour >= 20:
        job = acquire_or_reuse_job(config.db_path, tomorrow, revision, "render", f"{tomorrow}-{revision}")
        if not job.already_completed:
            try:
                res = render_plan_streaming_m4a(config, tomorrow, revision)
                complete_job(config.db_path, job.job_id, {"durationMs": res.duration_ms})
                actions.append(f"rendered:{tomorrow}/{revision}")
            except Exception as exc:
                fail_job(config.db_path, job.job_id, str(exc))
                actions.append(f"render_failed:{exc}")

    # 22:00+ Pre-publish tomorrow
    if hour >= 22:
        job = acquire_or_reuse_job(config.db_path, tomorrow, revision, "publish", f"{tomorrow}-{revision}")
        if not job.already_completed:
            try:
                publish_revision(config, tomorrow, revision, mode="live")
                complete_job(config.db_path, job.job_id, {"published": True})
                actions.append(f"published:{tomorrow}/{revision}")
            except Exception as exc:
                fail_job(config.db_path, job.job_id, str(exc))
                actions.append(f"publish_failed:{exc}")

    return {"nowLocal": now_dt.isoformat(), "targetDate": tomorrow, "actions": actions}


def run_worker_forever() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    interval_sec = int(os.environ.get("RADIO_WORKER_INTERVAL_SEC", "300"))
    cfg = load_config()
    logger.info("Sandrone Radio worker started (channel=%s, interval=%ss)", cfg.channel_id, interval_sec)
    while True:
        try:
            out = worker_tick(cfg)
            if out["actions"]:
                logger.info("Worker tick actions: %s", out["actions"])
        except Exception as exc:
            logger.exception("Worker tick error: %s", exc)
        time.sleep(interval_sec)


if __name__ == "__main__":
    run_worker_forever()
