from __future__ import annotations

import hashlib
import json
import random
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from .db import db_session, init_db

SAMPLE_RATE_48K = 48_000
POLICY_VERSION = "v1.0"

RECORDING_COOLDOWN_MS = 24 * 3600 * 1000
WORK_COOLDOWN_MS = 8 * 3600 * 1000
ARTIST_COOLDOWN_MS = 45 * 60 * 1000
MAX_HOLIDAY_SHARE = 0.25


def compute_service_day_bounds(service_date: str, tz_name: str = "Asia/Shanghai") -> tuple[int, int, int]:
    """
    Compute (day_start_ms, day_end_ms, duration_samples_48k) from adjacent local midnights.
    For Asia/Shanghai: strictly 86,400,000 ms = 4,147,200,000 samples at 48kHz.
    """
    tz = ZoneInfo(tz_name)
    d0 = datetime.strptime(service_date, "%Y-%m-%d").replace(tzinfo=tz)
    d1 = (d0 + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    # Re-localize next calendar day cleanly for DST-aware timezones
    next_date = (datetime.strptime(service_date, "%Y-%m-%d") + timedelta(days=1)).strftime("%Y-%m-%d")
    d1 = datetime.strptime(next_date, "%Y-%m-%d").replace(tzinfo=tz)
    start_ms = int(d0.timestamp() * 1000)
    end_ms = int(d1.timestamp() * 1000)
    duration_ms = end_ms - start_ms
    duration_samples = (duration_ms * SAMPLE_RATE_48K) // 1000
    return start_ms, end_ms, duration_samples


def daypart_for_hour(hour: int) -> str:
    if 0 <= hour < 6:
        return "overnight"
    if 6 <= hour < 10:
        return "morning"
    if 10 <= hour < 17:
        return "daytime"
    if 17 <= hour < 22:
        return "evening"
    return "late_night"


# Target music-tracks-per-talk cadence & speech duration bounds by daypart
DAYPART_SPEECH_RULES: dict[str, dict[str, Any]] = {
    "overnight": {"songs_between_talk": 4, "speech_sec": 18, "max_han": 65, "max_lines": 3, "special_chance": 0.0},
    "morning": {"songs_between_talk": 2, "speech_sec": 24, "max_han": 95, "max_lines": 4, "special_chance": 0.0},
    "daytime": {"songs_between_talk": 3, "speech_sec": 28, "max_han": 115, "max_lines": 5, "special_chance": 0.0},
    "evening": {"songs_between_talk": 2, "speech_sec": 34, "max_han": 140, "max_lines": 6, "special_chance": 0.12},
    "late_night": {"songs_between_talk": 2, "speech_sec": 26, "max_han": 110, "max_lines": 5, "special_chance": 0.08},
}


@dataclass
class DayPlanResult:
    service_date: str
    revision: str
    seed: str
    total_events: int
    music_events: int
    speech_events: int
    total_duration_samples_48k: int
    expected_duration_samples_48k: int
    estimated_speech_sec: int
    relaxations: list[dict[str, Any]]


def _sample_weighted(rng: random.Random, scored: list[tuple[dict[str, Any], float]]) -> dict[str, Any]:
    total = sum(max(0.0001, w) for _, w in scored)
    pick = rng.random() * total
    acc = 0.0
    for item, w in scored:
        acc += max(0.0001, w)
        if acc >= pick:
            return item
    return scored[-1][0]


def generate_day_plan(
    db_path: Path,
    channel_id: str,
    service_date: str,
    pool_id: str,
    revision: str = "r001",
    tz_name: str = "Asia/Shanghai",
    speech_budget_sec: int = 2400,
    parent_revision: str | None = None,
    holiday_tag: str | None = None,
) -> DayPlanResult:
    """
    Deterministically schedule a full local service day (exact 86,400,000ms = 4,147,200,000 samples in Shanghai)
    with zero gaps, zero overlaps, cross-midnight cooldowns, holiday share cap, graceful relaxation logging,
    and tail reconciliation without truncating any music track.
    Pre-planning NEVER writes to play_history.
    """
    init_db(db_path)
    day_start_ms, day_end_ms, target_samples = compute_service_day_bounds(service_date, tz_name)

    with db_session(db_path) as conn:
        rows = conn.execute(
            """
            SELECT
                t.id, t.recording_key, t.work_key, t.rel_path, t.content_hash,
                t.duration_samples_48k, t.title, t.artist,
                pm.weight, pm.banned, pm.favorite, pm.allowed_dayparts_json,
                pm.holiday_tags_json, pm.mood, pm.is_vocal, pm.energy, pm.bpm,
                pm.source_work, pm.intro_safe_ms
            FROM pool_members pm
            JOIN tracks t ON t.id = pm.track_id
            WHERE pm.pool_id = ? AND t.playable = 1 AND pm.banned = 0 AND t.duration_samples_48k > 0
            ORDER BY t.id ASC
            """,
            (pool_id,),
        ).fetchall()

        if not rows:
            raise ValueError(f"Pool '{pool_id}' has no playable unbanned tracks")

        candidates: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            d["allowed_dayparts"] = json.loads(d["allowed_dayparts_json"] or "[]")
            d["holiday_tags"] = json.loads(d["holiday_tags_json"] or "[]")
            candidates.append(d)

        # Load recent 24h play history strictly before day_start_ms (cross-midnight cooldown)
        hist_rows = conn.execute(
            """
            SELECT recording_key, work_key, artist, played_at_ms
            FROM play_history
            WHERE played_at_ms >= ? AND played_at_ms < ?
            """,
            (day_start_ms - RECORDING_COOLDOWN_MS, day_start_ms),
        ).fetchall()

        last_rec_ms: dict[str, int] = {}
        last_work_ms: dict[str, int] = {}
        last_artist_ms: dict[str, int] = {}
        for h in hist_rows:
            ts = int(h["played_at_ms"])
            rk, wk, art = h["recording_key"], h["work_key"], h["artist"]
            last_rec_ms[rk] = max(last_rec_ms.get(rk, -10**15), ts)
            last_work_ms[wk] = max(last_work_ms.get(wk, -10**15), ts)
            last_artist_ms[art] = max(last_artist_ms.get(art, -10**15), ts)

        # Freeze pool snapshot hash for deterministic seeding
        snapshot_sig = "|".join(f"{c['id']}:{c['content_hash']}:{c['weight']}" for c in candidates)
        pool_hash = hashlib.sha256(snapshot_sig.encode("utf-8")).hexdigest()[:16]
        seed_input = f"{channel_id}|{service_date}|{pool_hash}|{POLICY_VERSION}"
        seed = hashlib.sha256(seed_input.encode("utf-8")).hexdigest()
        input_hash = hashlib.sha256(
            f"{seed}|{speech_budget_sec}|{holiday_tag or ''}".encode("utf-8")
        ).hexdigest()[:20]

        rng = random.Random(seed)
        relaxations: list[dict[str, Any]] = []
        events: list[dict[str, Any]] = []

        cursor_samples = 0
        seq = 0
        music_count = 0
        holiday_music_count = 0
        speech_count = 0
        used_speech_sec = 0
        songs_since_talk = 0
        last_energy = 0.4

        min_track_samples = min(c["duration_samples_48k"] for c in candidates)
        stinger_samples = 6 * SAMPLE_RATE_48K  # 6.0s stinger

        # Main scheduling loop leaving clean room for tail reconciliation
        while target_samples - cursor_samples >= min_track_samples + stinger_samples:
            cursor_ms = day_start_ms + (cursor_samples * 1000) // SAMPLE_RATE_48K
            hour = int(((cursor_samples // SAMPLE_RATE_48K) // 3600) % 24)
            dp = daypart_for_hour(hour)
            rules = DAYPART_SPEECH_RULES[dp]
            remaining_samples = target_samples - cursor_samples

            # Decide whether to place a talk/special card before next music track
            can_speak = (
                music_count > 0
                and songs_since_talk >= rules["songs_between_talk"]
                and used_speech_sec + rules["speech_sec"] <= speech_budget_sec
                and remaining_samples > (rules["speech_sec"] * SAMPLE_RATE_48K + min_track_samples + stinger_samples)
            )
            if can_speak:
                is_special = rng.random() < rules["special_chance"] and (used_speech_sec + 55 <= speech_budget_sec)
                dur_sec = 55 if is_special else rules["speech_sec"]
                dur_samples = dur_sec * SAMPLE_RATE_48K
                seq += 1
                speech_count += 1
                used_speech_sec += dur_sec
                songs_since_talk = 0
                ev_kind = "P" if is_special else "L"
                ev_id = f"D{service_date.replace('-', '')}-{revision}-{seq:04d}"
                events.append(
                    {
                        "event_id": ev_id,
                        "seq": seq,
                        "kind": ev_kind,
                        "daypart": dp,
                        "title": "炉边茶会手记" if is_special else f"{dp} 串词",
                        "subtitle": "特别栏目" if is_special else "口播",
                        "track_id": None,
                        "start_sample": cursor_samples,
                        "end_sample": cursor_samples + dur_samples,
                        "overlap_intro_ms": 0,
                        "teaser": None,
                        "direction": {
                            "maxHan": 220 if is_special else rules["max_han"],
                            "maxLines": 10 if is_special else rules["max_lines"],
                            "targetSpeechMs": dur_sec * 1000,
                        },
                        "is_special": 1 if is_special else 0,
                    }
                )
                cursor_samples += dur_samples
                continue

            # Select next music track that fits cleanly without truncation
            fitting = [
                c
                for c in candidates
                if c["duration_samples_48k"] <= remaining_samples
                and (not c["allowed_dayparts"] or dp in c["allowed_dayparts"])
            ]
            if not fitting:
                fitting = [c for c in candidates if c["duration_samples_48k"] <= remaining_samples]
            if not fitting:
                break

            # Enforce holiday cap (<= 25%)
            allow_holiday = holiday_tag is not None and (
                music_count < 4 or (holiday_music_count / max(1, music_count)) < MAX_HOLIDAY_SHARE
            )

            # Apply strict cooldowns with graceful relaxation ladder
            selected_pool: list[dict[str, Any]] = []
            relax_step = None
            for level, (check_rec, check_work, check_art) in enumerate(
                [
                    (True, True, True),
                    (True, True, False),   # 1. relax artist
                    (True, False, False),  # 2. relax work
                    (False, False, False), # 3. relax recording
                ]
            ):
                filtered = []
                for c in fitting:
                    if not allow_holiday and holiday_tag and holiday_tag in c["holiday_tags"]:
                        continue
                    if check_rec and (cursor_ms - last_rec_ms.get(c["recording_key"], -10**15)) < RECORDING_COOLDOWN_MS:
                        continue
                    if check_work and (cursor_ms - last_work_ms.get(c["work_key"], -10**15)) < WORK_COOLDOWN_MS:
                        continue
                    if check_art and (cursor_ms - last_artist_ms.get(c["artist"], -10**15)) < ARTIST_COOLDOWN_MS:
                        continue
                    filtered.append(c)
                if filtered:
                    selected_pool = filtered
                    if level > 0:
                        relax_step = ["none", "relax_artist_cooldown", "relax_work_cooldown", "relax_recording_cooldown"][level]
                    break

            if not selected_pool:
                selected_pool = fitting
                relax_step = "relax_holiday_and_all_cooldowns"

            if relax_step:
                relaxations.append({"seq": seq + 1, "offsetMs": (cursor_samples * 1000) // SAMPLE_RATE_48K, "reason": relax_step})

            # Score by weight, favorite, energy smoothness, and holiday boost
            scored: list[tuple[dict[str, Any], float]] = []
            for c in selected_pool:
                w = float(c["weight"])
                if c["favorite"]:
                    w *= 1.35
                if holiday_tag and allow_holiday and holiday_tag in c["holiday_tags"]:
                    w *= 1.4
                energy_diff = abs(float(c["energy"]) - last_energy)
                w *= max(0.35, 1.15 - energy_diff)
                scored.append((c, w))

            chosen = _sample_weighted(rng, scored)
            dur_samples = int(chosen["duration_samples_48k"])
            seq += 1
            music_count += 1
            songs_since_talk += 1
            last_energy = float(chosen["energy"])
            if holiday_tag and holiday_tag in chosen["holiday_tags"]:
                holiday_music_count += 1

            last_rec_ms[chosen["recording_key"]] = cursor_ms
            last_work_ms[chosen["work_key"]] = cursor_ms
            last_artist_ms[chosen["artist"]] = cursor_ms

            ev_id = f"D{service_date.replace('-', '')}-{revision}-{seq:04d}"
            events.append(
                {
                    "event_id": ev_id,
                    "seq": seq,
                    "kind": "M",
                    "daypart": dp,
                    "title": chosen["title"],
                    "subtitle": chosen["artist"],
                    "track_id": chosen["id"],
                    "start_sample": cursor_samples,
                    "end_sample": cursor_samples + dur_samples,
                    "overlap_intro_ms": 0 if chosen["is_vocal"] else int(chosen["intro_safe_ms"] or 0),
                    "teaser": None,
                    "direction": {"isVocal": bool(chosen["is_vocal"])},
                    "is_special": 0,
                }
            )
            cursor_samples += dur_samples

        # Tail reconciliation: fit a closing stinger (6s) if room, then fill exact remaining samples
        # with loopable workshop room tone (no truncated songs!)
        remaining = target_samples - cursor_samples
        if remaining >= stinger_samples:
            seq += 1
            ev_id = f"D{service_date.replace('-', '')}-{revision}-{seq:04d}"
            events.append(
                {
                    "event_id": ev_id,
                    "seq": seq,
                    "kind": "B",
                    "daypart": "late_night",
                    "title": "第四拍 · 木",
                    "subtitle": "台标",
                    "track_id": None,
                    "start_sample": cursor_samples,
                    "end_sample": cursor_samples + stinger_samples,
                    "overlap_intro_ms": 0,
                    "teaser": None,
                    "direction": {"stinger": "wood"},
                    "is_special": 0,
                }
            )
            cursor_samples += stinger_samples
            remaining = target_samples - cursor_samples

        if remaining > 0:
            # Try one last full fitting track before room-tone seal
            tail_fit = sorted(
                [c for c in candidates if c["duration_samples_48k"] <= remaining],
                key=lambda x: x["duration_samples_48k"],
                reverse=True,
            )
            if tail_fit:
                chosen = tail_fit[0]
                dur_samples = int(chosen["duration_samples_48k"])
                seq += 1
                music_count += 1
                ev_id = f"D{service_date.replace('-', '')}-{revision}-{seq:04d}"
                events.append(
                    {
                        "event_id": ev_id,
                        "seq": seq,
                        "kind": "M",
                        "daypart": "late_night",
                        "title": chosen["title"],
                        "subtitle": chosen["artist"],
                        "track_id": chosen["id"],
                        "start_sample": cursor_samples,
                        "end_sample": cursor_samples + dur_samples,
                        "overlap_intro_ms": 0,
                        "teaser": None,
                        "direction": {"tailReconciled": True},
                        "is_special": 0,
                    }
                )
                cursor_samples += dur_samples
                remaining = target_samples - cursor_samples

        if remaining > 0:
            seq += 1
            ev_id = f"D{service_date.replace('-', '')}-{revision}-{seq:04d}"
            events.append(
                {
                    "event_id": ev_id,
                    "seq": seq,
                    "kind": "B",
                    "daypart": "late_night",
                    "title": "炉边余温 · 换日衔接",
                    "subtitle": "工坊环境声",
                    "track_id": None,
                    "start_sample": cursor_samples,
                    "end_sample": target_samples,
                    "overlap_intro_ms": 0,
                    "teaser": "炉火轻响，等待次日零点。",
                    "direction": {"intentionalRoomTone": True},
                    "is_special": 0,
                }
            )
            cursor_samples = target_samples

        now_iso = datetime.now(timezone.utc).isoformat()
        conn.execute(
            """
            INSERT INTO day_plans (
                service_date, revision, timezone, seed, input_hash, status, parent_revision,
                pool_id, speech_budget_sec, total_duration_samples_48k, relaxation_log_json,
                summary_json, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, 'draft', ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(service_date, revision) DO UPDATE SET
                seed=excluded.seed,
                input_hash=excluded.input_hash,
                status='draft',
                total_duration_samples_48k=excluded.total_duration_samples_48k,
                relaxation_log_json=excluded.relaxation_log_json,
                summary_json=excluded.summary_json,
                updated_at=excluded.updated_at
            """,
            (
                service_date,
                revision,
                tz_name,
                seed,
                input_hash,
                parent_revision,
                pool_id,
                speech_budget_sec,
                cursor_samples,
                json.dumps(relaxations, ensure_ascii=False),
                json.dumps(
                    {
                        "totalEvents": len(events),
                        "musicEvents": music_count,
                        "speechEvents": speech_count,
                        "estimatedSpeechSec": used_speech_sec,
                    },
                    ensure_ascii=False,
                ),
                now_iso,
                now_iso,
            ),
        )
        conn.execute(
            "DELETE FROM plan_events WHERE service_date = ? AND revision = ?",
            (service_date, revision),
        )
        for ev in events:
            conn.execute(
                """
                INSERT INTO plan_events (
                    event_id, service_date, revision, seq, kind, daypart, title, subtitle,
                    track_id, start_sample, end_sample, overlap_intro_ms, teaser,
                    direction_json, is_special
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ev["event_id"],
                    service_date,
                    revision,
                    ev["seq"],
                    ev["kind"],
                    ev["daypart"],
                    ev["title"],
                    ev["subtitle"],
                    ev["track_id"],
                    ev["start_sample"],
                    ev["end_sample"],
                    ev["overlap_intro_ms"],
                    ev["teaser"],
                    json.dumps(ev["direction"], ensure_ascii=False),
                    ev["is_special"],
                ),
            )

    return DayPlanResult(
        service_date=service_date,
        revision=revision,
        seed=seed,
        total_events=len(events),
        music_events=music_count,
        speech_events=speech_count,
        total_duration_samples_48k=cursor_samples,
        expected_duration_samples_48k=target_samples,
        estimated_speech_sec=used_speech_sec,
        relaxations=relaxations,
    )
