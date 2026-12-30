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
POLICY_VERSION = "v2.0"

RECORDING_COOLDOWN_MS = 24 * 3600 * 1000
WORK_COOLDOWN_MS = 8 * 3600 * 1000
ARTIST_COOLDOWN_MS = 45 * 60 * 1000
MAX_HOLIDAY_SHARE = 0.25


class UnschedulableDaypartError(ValueError):
    """Raised when a daypart has zero compliant tracks (never falls back to daypart-forbidden tracks)."""


def compute_service_day_bounds(service_date: str, tz_name: str = "Asia/Shanghai") -> tuple[int, int, int]:
    """
    Compute (day_start_ms, day_end_ms, duration_samples_48k) from adjacent local midnights.
    For Asia/Shanghai: strictly 86,400,000 ms = 4,147,200,000 samples at 48kHz.
    """
    tz = ZoneInfo(tz_name)
    d0 = datetime.strptime(service_date, "%Y-%m-%d").replace(tzinfo=tz)
    next_date = (datetime.strptime(service_date, "%Y-%m-%d") + timedelta(days=1)).strftime("%Y-%m-%d")
    d1 = datetime.strptime(next_date, "%Y-%m-%d").replace(tzinfo=tz)
    start_ms = int(d0.timestamp() * 1000)
    end_ms = int(d1.timestamp() * 1000)
    duration_ms = end_ms - start_ms
    duration_samples = (duration_ms * SAMPLE_RATE_48K) // 1000
    return start_ms, end_ms, duration_samples


def daypart_for_minute(local_minute: int) -> str:
    """
    7 configurable dayparts (minutes from local midnight):
    - dawn (清晨): 05:30–08:00 (330–480)
    - morning (上午): 08:00–11:30 (480–690)
    - noon (午间): 11:30–14:00 (690–840)
    - afternoon (午后): 14:00–17:00 (840–1020)
    - evening (傍晚): 17:00–19:30 (1020–1170)
    - night (入夜): 19:30–22:30 (1170–1350)
    - late_night (深夜): 22:30–05:30 (1350–1440, 0–330)
    """
    m = local_minute % 1440
    if 330 <= m < 480:
        return "dawn"
    if 480 <= m < 690:
        return "morning"
    if 690 <= m < 840:
        return "noon"
    if 840 <= m < 1020:
        return "afternoon"
    if 1020 <= m < 1170:
        return "evening"
    if 1170 <= m < 1350:
        return "night"
    return "late_night"


def _daypart_matches(allowed_dayparts: list[str], dp: str) -> bool:
    if not allowed_dayparts:
        return True
    if dp in allowed_dayparts:
        return True
    # Legacy alias compatibility
    if dp == "late_night" and "overnight" in allowed_dayparts:
        return True
    if dp in ("noon", "afternoon") and "daytime" in allowed_dayparts:
        return True
    return False


DAYPART_DURATION_SEC: dict[str, int] = {
    "dawn": 150 * 60,        # 05:30-08:00 (9,000s)
    "morning": 210 * 60,     # 08:00-11:30 (12,600s)
    "noon": 150 * 60,        # 11:30-14:00 (9,000s)
    "afternoon": 180 * 60,   # 14:00-17:00 (10,800s)
    "evening": 150 * 60,     # 17:00-19:30 (9,000s)
    "night": 180 * 60,       # 19:30-22:30 (10,800s)
    "late_night": 420 * 60,  # 22:30-05:30 (25,200s)
}

DAYPART_SPEECH_RULES: dict[str, dict[str, Any]] = {
    "dawn": {"songs_between_talk": 3, "speech_sec": 22, "max_han": 85, "max_lines": 4, "special_chance": 0.0, "label": "清晨"},
    "morning": {"songs_between_talk": 2, "speech_sec": 24, "max_han": 95, "max_lines": 4, "special_chance": 0.0, "label": "上午"},
    "noon": {"songs_between_talk": 3, "speech_sec": 24, "max_han": 95, "max_lines": 4, "special_chance": 0.0, "label": "午间"},
    "afternoon": {"songs_between_talk": 3, "speech_sec": 28, "max_han": 110, "max_lines": 5, "special_chance": 0.05, "label": "午后"},
    "evening": {"songs_between_talk": 2, "speech_sec": 32, "max_han": 135, "max_lines": 6, "special_chance": 0.12, "label": "傍晚"},
    "night": {"songs_between_talk": 2, "speech_sec": 30, "max_han": 125, "max_lines": 5, "special_chance": 0.10, "label": "入夜"},
    "late_night": {"songs_between_talk": 4, "speech_sec": 20, "max_han": 75, "max_lines": 3, "special_chance": 0.05, "label": "深夜"},
}


class RevisionImmutableError(ValueError):
    """Raised when attempting to overwrite an existing revision with changed inputs or non-draft status."""


def allocate_next_revision(db_path: Path, service_date: str) -> str:
    """Allocate the next sequential revision identifier (r001 -> r002 -> ...) for a service_date."""
    init_db(db_path)
    with db_session(db_path) as conn:
        rows = conn.execute(
            "SELECT revision FROM day_plans WHERE service_date = ?",
            (service_date,),
        ).fetchall()
    max_num = 0
    for r in rows:
        rev = str(r["revision"])
        if rev.startswith("r") and rev[1:].isdigit():
            max_num = max(max_num, int(rev[1:]))
    return f"r{max_num + 1:03d}"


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


def _load_pool_candidates(conn, pool_id: str) -> list[dict[str, Any]]:
    has_active_snapshot = (
        conn.execute("SELECT 1 FROM library_snapshots WHERE is_active = 1 LIMIT 1").fetchone()
        is not None
    )
    if has_active_snapshot:
        # Production snapshot-enabled DB: strictly require verified recording_versions backing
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
            JOIN recording_versions rv ON rv.id = t.id
            WHERE pm.pool_id = ?
              AND t.playable = 1
              AND pm.banned = 0
              AND t.duration_samples_48k > 0
              AND rv.local_availability = 'available'
              AND rv.owner_approval = 'approved'
              AND rv.playout_eligibility = 'eligible'
            ORDER BY t.id ASC
            """,
            (pool_id,),
        ).fetchall()
    else:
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
            LEFT JOIN recording_versions rv ON rv.id = t.id
            WHERE pm.pool_id = ?
              AND t.playable = 1
              AND pm.banned = 0
              AND t.duration_samples_48k > 0
              AND (
                  rv.id IS NULL
                  OR (
                      rv.local_availability = 'available'
                      AND rv.owner_approval = 'approved'
                      AND rv.playout_eligibility = 'eligible'
                  )
              )
            ORDER BY t.id ASC
            """,
            (pool_id,),
        ).fetchall()
    out: list[dict[str, Any]] = []
    for r in rows:
        d = dict(r)
        d["allowed_dayparts"] = json.loads(d["allowed_dayparts_json"] or "[]")
        d["holiday_tags"] = json.loads(d["holiday_tags_json"] or "[]")
        d["effective_intro_safe_ms"] = 0 if d["is_vocal"] else int(d["intro_safe_ms"] or 0)
        out.append(d)
    return out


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
    strict_capacity: bool = False,
    allow_recording_repeat: bool = False,
    max_repeats_per_recording: int = 2,
    min_repeat_gap_sec: int = 4 * 3600,
    allow_unbounded_demo_repeat: bool = False,
) -> DayPlanResult:
    """
    Deterministically schedule a full local service day across 7 dayparts.
    - STRICT daypart compliance: NEVER falls back to tracks forbidden in the current daypart!
      If the primary pool lacks compliant tracks for a daypart, checks approved is_emergency=1
      evergreen pools; if still none, raises UnschedulableDaypartError.
    - Freezes pool snapshot, effective intro_safe_ms (0 for vocals), and per-slot local time
      into budget_json so editorial scriptwriting never reads stale track defaults.
    - Pre-planning NEVER writes to play_history.
    """
    init_db(db_path)
    day_start_ms, _day_end_ms, target_samples = compute_service_day_bounds(service_date, tz_name)

    if strict_capacity and not allow_recording_repeat:
        cap = analyze_pool_capacity(
            db_path,
            pool_id,
            day_duration_sec=target_samples // SAMPLE_RATE_48K,
            speech_budget_sec=speech_budget_sec,
        )
        if not cap["strictFeasible"]:
            raise InsufficientPoolCapacityError(cap)

    with db_session(db_path) as conn:
        candidates = _load_pool_candidates(conn, pool_id)
        if not candidates:
            raise ValueError(f"Pool '{pool_id}' has no playable unbanned tracks")

        # Load any approved emergency pool as compliant fallback ONLY when primary pool lacks a daypart
        emergency_pools = conn.execute(
            "SELECT id FROM pools WHERE is_emergency = 1 AND is_active = 1 ORDER BY id ASC"
        ).fetchall()
        emergency_candidates: list[dict[str, Any]] = []
        for ep in emergency_pools:
            emergency_candidates.extend(_load_pool_candidates(conn, ep["id"]))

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

        # Also project previous PUBLISHED service day's scheduled music events (including unplayed evening tail!)
        # Unpublished drafts are NEVER projected.
        prev_date = (datetime.strptime(service_date, "%Y-%m-%d") - timedelta(days=1)).strftime("%Y-%m-%d")
        prev_pub = conn.execute(
            "SELECT revision, day_start_ms FROM published_days WHERE service_date = ?",
            (prev_date,),
        ).fetchone()
        if prev_pub:
            prev_day_start_ms = int(prev_pub["day_start_ms"])
            prev_ev_rows = conn.execute(
                """
                SELECT pe.start_sample, t.recording_key, t.work_key, t.artist
                FROM plan_events pe
                JOIN tracks t ON t.id = pe.track_id
                WHERE pe.service_date = ? AND pe.revision = ? AND pe.kind = 'M'
                """,
                (prev_date, prev_pub["revision"]),
            ).fetchall()
            for pev in prev_ev_rows:
                ts = prev_day_start_ms + (int(pev["start_sample"]) * 1000) // SAMPLE_RATE_48K
                if day_start_ms - RECORDING_COOLDOWN_MS <= ts < day_start_ms:
                    rk, wk, art = pev["recording_key"], pev["work_key"], pev["artist"]
                    last_rec_ms[rk] = max(last_rec_ms.get(rk, -10**15), ts)
                    last_work_ms[wk] = max(last_work_ms.get(wk, -10**15), ts)
                    last_artist_ms[art] = max(last_artist_ms.get(art, -10**15), ts)

        # Freeze full candidate snapshot (order, dayparts, intro_safe_ms, vocal flags)
        snapshot_sig = "|".join(
            f"{c['id']}:{c['content_hash']}:{c['weight']}:{c['effective_intro_safe_ms']}:{','.join(c['allowed_dayparts'])}"
            for c in candidates
        )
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
        last_speech_daypart: str | None = None

        all_possible = candidates + emergency_candidates
        min_track_samples = min(c["duration_samples_48k"] for c in all_possible)
        stinger_samples = 6 * SAMPLE_RATE_48K

        # Spread speech budget evenly across the day instead of spending it all right after midnight
        while target_samples - cursor_samples >= min_track_samples + stinger_samples:
            cursor_sec = cursor_samples // SAMPLE_RATE_48K
            cursor_ms = day_start_ms + (cursor_samples * 1000) // SAMPLE_RATE_48K
            local_minute = int((cursor_sec // 60) % 1440)
            hh, mm = divmod(local_minute, 60)
            planned_local_time = f"{hh:02d}:{mm:02d}"
            dp = daypart_for_minute(local_minute)
            rules = DAYPART_SPEECH_RULES[dp]
            remaining_samples = target_samples - cursor_samples

            # Proportional budget pacing so late evening still has speech budget!
            day_progress = cursor_samples / max(1, target_samples)
            allowed_so_far_sec = int(speech_budget_sec * min(1.0, day_progress + 0.12))

            can_speak = (
                music_count > 0
                and songs_since_talk >= rules["songs_between_talk"]
                and used_speech_sec + rules["speech_sec"] <= min(speech_budget_sec, allowed_so_far_sec)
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

                # Greeting allowed only on daypart transition, top/half hour, or after >= 3 tracks
                greeting_allowed = (last_speech_daypart != dp) or (mm in (0, 1, 29, 30, 31))
                exact_time_allowed = mm in (0, 30)
                last_speech_daypart = dp

                budget_meta = {
                    "plannedLocalTime": planned_local_time,
                    "localMinute": local_minute,
                    "daypart": dp,
                    "greetingAllowed": greeting_allowed,
                    "exactTimeAllowed": exact_time_allowed,
                    "toleranceMs": 45_000 if exact_time_allowed else 300_000,
                    "maxHan": 220 if is_special else rules["max_han"],
                    "maxLines": 10 if is_special else rules["max_lines"],
                    "targetSpeechMs": dur_sec * 1000,
                }
                events.append(
                    {
                        "event_id": ev_id,
                        "seq": seq,
                        "kind": ev_kind,
                        "daypart": dp,
                        "title": "炉边茶会手记" if is_special else f"{rules['label']} · 口播",
                        "subtitle": "特别栏目" if is_special else "口播",
                        "track_id": None,
                        "start_sample": cursor_samples,
                        "end_sample": cursor_samples + dur_samples,
                        "overlap_intro_ms": 0,
                        "teaser": None,
                        "budget": budget_meta,
                        "direction": {},
                        "is_special": 1 if is_special else 0,
                    }
                )
                cursor_samples += dur_samples
                continue

            # STRICT daypart filter: NEVER fall back to tracks forbidden in `dp`!
            fitting = [
                c
                for c in candidates
                if c["duration_samples_48k"] <= remaining_samples
                and _daypart_matches(c["allowed_dayparts"], dp)
            ]
            if not fitting and emergency_candidates:
                fitting = [
                    c
                    for c in emergency_candidates
                    if c["duration_samples_48k"] <= remaining_samples
                    and _daypart_matches(c["allowed_dayparts"], dp)
                ]
                if fitting:
                    relaxations.append({"seq": seq + 1, "daypart": dp, "reason": "used_approved_emergency_pool"})

            if not fitting:
                # Check if any track in this daypart exists at all vs just tail room
                daypart_any = [c for c in candidates + emergency_candidates if _daypart_matches(c["allowed_dayparts"], dp)]
                if not daypart_any:
                    raise UnschedulableDaypartError(
                        f"No compliant tracks allowed in daypart '{dp}' (refusing to violate allowed_dayparts)"
                    )
                break

            allow_holiday = holiday_tag is not None and (
                music_count < 4 or (holiday_music_count / max(1, music_count)) < MAX_HOLIDAY_SHARE
            )

            selected_pool: list[dict[str, Any]] = []
            relax_step = None
            for level, (check_rec, check_work, check_art) in enumerate(
                [
                    (True, True, True),
                    (True, True, False),
                    (True, False, False),
                    (False, False, False),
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
                    "overlap_intro_ms": chosen["effective_intro_safe_ms"],
                    "teaser": None,
                    "budget": {"plannedLocalTime": planned_local_time, "localMinute": local_minute, "daypart": dp},
                    "direction": {"isVocal": bool(chosen["is_vocal"])},
                    "is_special": 0,
                }
            )
            cursor_samples += dur_samples

        # Tail reconciliation: NEVER violate daypart constraints in the tail either!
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
                    "budget": {"plannedLocalTime": "23:59", "localMinute": 1439, "daypart": "late_night"},
                    "direction": {"stinger": "wood"},
                    "is_special": 0,
                }
            )
            cursor_samples += stinger_samples
            remaining = target_samples - cursor_samples

        if remaining > 0:
            tail_fit = sorted(
                [
                    c
                    for c in candidates + emergency_candidates
                    if c["duration_samples_48k"] <= remaining
                    and _daypart_matches(c["allowed_dayparts"], "late_night")
                ],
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
                        "overlap_intro_ms": chosen["effective_intro_safe_ms"],
                        "teaser": None,
                        "budget": {"plannedLocalTime": "23:59", "localMinute": 1439, "daypart": "late_night"},
                        "direction": {"tailReconciled": True, "isVocal": bool(chosen["is_vocal"])},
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
                    "budget": {"plannedLocalTime": "23:59", "localMinute": 1439, "daypart": "late_night"},
                    "direction": {"intentionalRoomTone": True},
                    "is_special": 0,
                }
            )
            cursor_samples = target_samples

        # Post-schedule hard constraint verification in strict mode (before persisting anything!)
        if strict_capacity and not allow_unbounded_demo_repeat:
            if not allow_recording_repeat:
                rec_relaxations = [
                    r
                    for r in relaxations
                    if r.get("reason") in ("relax_recording_cooldown", "relax_holiday_and_all_cooldowns")
                ]
                rec_counts: dict[str, int] = {}
                repeat_dayparts: set[str] = set()
                for ev in events:
                    if ev["kind"] == "M" and ev.get("track_id"):
                        tid = str(ev["track_id"])
                        rec_counts[tid] = rec_counts.get(tid, 0) + 1
                        if rec_counts[tid] > 1:
                            repeat_dayparts.add(str(ev["daypart"]))
                if rec_relaxations or repeat_dayparts:
                    cap_report = analyze_pool_capacity(
                        db_path,
                        pool_id,
                        day_duration_sec=target_samples // SAMPLE_RATE_48K,
                        speech_budget_sec=speech_budget_sec,
                    )
                    cap_report["strictFeasible"] = False
                    cap_report["recordingRelaxationCount"] = len(rec_relaxations)
                    cap_report["repeatedDayparts"] = sorted(repeat_dayparts)
                    cap_report["reasons"] = list(cap_report["reasons"]) + [
                        f"recording_cooldown_violated:count={len(rec_relaxations)}:dayparts={','.join(sorted(repeat_dayparts))}"
                    ]
                    raise InsufficientPoolCapacityError(cap_report)
            else:
                # Bounded repeat guard: enforce max_repeats_per_recording & min_repeat_gap_sec
                rec_times: dict[str, list[int]] = {}
                over_limit: list[str] = []
                gap_violations: list[str] = []
                min_gap_samples = int(min_repeat_gap_sec) * SAMPLE_RATE_48K
                for ev in events:
                    if ev["kind"] == "M" and ev.get("track_id"):
                        tid = str(ev["track_id"])
                        ts_list = rec_times.setdefault(tid, [])
                        if ts_list and (int(ev["start_sample"]) - ts_list[-1]) < min_gap_samples:
                            gap_violations.append(tid)
                        ts_list.append(int(ev["start_sample"]))
                        if len(ts_list) > max_repeats_per_recording:
                            over_limit.append(tid)
                if over_limit or gap_violations:
                    cap_report = analyze_pool_capacity(
                        db_path,
                        pool_id,
                        day_duration_sec=target_samples // SAMPLE_RATE_48K,
                        speech_budget_sec=speech_budget_sec,
                    )
                    cap_report["strictFeasible"] = False
                    cap_report["boundedRepeatViolations"] = {
                        "maxRepeatsAllowed": max_repeats_per_recording,
                        "minRepeatGapSec": min_repeat_gap_sec,
                        "overRepeatCount": len(set(over_limit)),
                        "gapViolationCount": len(set(gap_violations)),
                    }
                    cap_report["reasons"] = list(cap_report["reasons"]) + [
                        f"bounded_repeat_exceeded:max={max_repeats_per_recording}:over={len(set(over_limit))}:gap={len(set(gap_violations))}"
                    ]
                    raise InsufficientPoolCapacityError(cap_report)

        existing_plan = conn.execute(
            "SELECT * FROM day_plans WHERE service_date = ? AND revision = ?",
            (service_date, revision),
        ).fetchone()
        if existing_plan is not None:
            if existing_plan["input_hash"] == input_hash:
                summary = json.loads(existing_plan["summary_json"] or "{}")
                rel_log = json.loads(existing_plan["relaxation_log_json"] or "[]")
                return DayPlanResult(
                    service_date=service_date,
                    revision=revision,
                    seed=str(existing_plan["seed"]),
                    total_events=int(summary.get("totalEvents") or 0),
                    music_events=int(summary.get("musicEvents") or 0),
                    speech_events=int(summary.get("speechEvents") or 0),
                    total_duration_samples_48k=int(existing_plan["total_duration_samples_48k"] or 0),
                    expected_duration_samples_48k=target_samples,
                    estimated_speech_sec=int(summary.get("estimatedSpeechSec") or 0),
                    relaxations=rel_log,
                )
            raise RevisionImmutableError(
                f"Revision {service_date}/{revision} already exists (status={existing_plan['status']}) and is immutable; "
                f"create a new revision instead of overwriting"
            )

        now_iso = datetime.now(timezone.utc).isoformat()
        conn.execute(
            """
            INSERT INTO day_plans (
                service_date, revision, timezone, seed, input_hash, status, parent_revision,
                pool_id, speech_budget_sec, total_duration_samples_48k, relaxation_log_json,
                summary_json, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, 'draft', ?, ?, ?, ?, ?, ?, ?, ?)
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
                        "poolSnapshotHash": pool_hash,
                    },
                    ensure_ascii=False,
                ),
                now_iso,
                now_iso,
            ),
        )
        for ev in events:
            conn.execute(
                """
                INSERT INTO plan_events (
                    event_id, service_date, revision, seq, kind, daypart, title, subtitle,
                    track_id, start_sample, end_sample, overlap_intro_ms, teaser,
                    budget_json, direction_json, is_special
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                    json.dumps(ev["budget"], ensure_ascii=False),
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


class InsufficientPoolCapacityError(RuntimeError):
    """Raised in strict_capacity mode when pool duration cannot sustain a full service day without excessive looping."""

    def __init__(self, report: dict[str, Any]):
        self.report = report
        super().__init__(
            f"Pool '{report['poolId']}' insufficient for strict 24h schedule: "
            f"unique={report['uniquePlayableSec']}s, target={report['targetMusicSec']}s, "
            f"shortfall={report['shortfallSec']}s, reasons={report['reasons']}"
        )


def analyze_pool_capacity(
    db_path: Path,
    pool_id: str,
    day_duration_sec: int = 86400,
    speech_budget_sec: int = 2400,
) -> dict[str, Any]:
    """
    M2-01 Pool capacity dry-run based on real 48kHz decoded sample durations (NEVER track count alone).
    Reports unique playable duration, minimum repeat cycles, repeat ratio, shortfall seconds,
    per-daypart coverage across all 7 dayparts, and whether strict 24h scheduling is feasible.
    """
    init_db(db_path)
    target_music_sec = max(0, day_duration_sec - speech_budget_sec)
    with db_session(db_path) as conn:
        candidates = _load_pool_candidates(conn, pool_id)

    unique_by_rec: dict[str, dict[str, Any]] = {}
    for c in candidates:
        unique_by_rec.setdefault(c["recording_key"], c)
    unique_tracks = list(unique_by_rec.values())

    unique_playable_sec = sum(int(t["duration_samples_48k"]) for t in unique_tracks) / SAMPLE_RATE_48K
    shortfall_sec = max(0.0, target_music_sec - unique_playable_sec)
    min_repeat_cycles = (target_music_sec / unique_playable_sec) if unique_playable_sec > 0 else float("inf")
    repeat_ratio = max(0.0, (target_music_sec - unique_playable_sec) / target_music_sec) if target_music_sec > 0 else 0.0

    daypart_coverage: dict[str, dict[str, Any]] = {}
    daypart_shortfalls: dict[str, float] = {}
    restricted_dayparts: list[str] = []
    all_dayparts = ["dawn", "morning", "noon", "afternoon", "evening", "night", "late_night"]
    music_ratio = (target_music_sec / day_duration_sec) if day_duration_sec > 0 else 1.0
    dp_required_list: list[float] = []
    for dp in all_dayparts:
        dp_tracks = [t for t in unique_tracks if _daypart_matches(t["allowed_dayparts"], dp)]
        dp_sec = sum(int(t["duration_samples_48k"]) for t in dp_tracks) / SAMPLE_RATE_48K
        dp_window_sec = DAYPART_DURATION_SEC[dp] * (day_duration_sec / 86400.0)
        dp_required_sec = max(0.0, dp_window_sec * music_ratio - (dp_window_sec / 3600.0) * 6.0)
        dp_required_list.append(dp_required_sec)
        dp_shortfall = max(0.0, dp_required_sec - dp_sec)
        daypart_coverage[dp] = {
            "trackCount": len(dp_tracks),
            "totalSec": round(dp_sec, 1),
            "requiredSec": round(dp_required_sec, 1),
            "shortfallSec": round(dp_shortfall, 1),
        }
        if dp_shortfall > 0.0:
            restricted_dayparts.append(dp)
            daypart_shortfalls[dp] = round(dp_shortfall, 1)

    # Hall's Marriage Theorem check across all 127 non-empty subsets of the 7 dayparts:
    # prevents double-counting shared recordings across multiple dayparts!
    track_masks: list[tuple[float, int]] = []
    for t in unique_tracks:
        t_mask = 0
        for idx_dp, dp in enumerate(all_dayparts):
            if _daypart_matches(t["allowed_dayparts"], dp):
                t_mask |= 1 << idx_dp
        track_masks.append((int(t["duration_samples_48k"]) / SAMPLE_RATE_48K, t_mask))

    bottleneck_subset: list[str] = []
    max_subset_shortfall = 0.0
    subset_shortfalls: list[dict[str, Any]] = []
    for mask in range(1, 1 << len(all_dayparts)):
        sub_req = sum(dp_required_list[i] for i in range(len(all_dayparts)) if mask & (1 << i))
        sub_avail = sum(dur for dur, tm in track_masks if (tm & mask) != 0)
        sub_short = max(0.0, sub_req - sub_avail)
        if sub_short > 0.0:
            sub_names = [all_dayparts[i] for i in range(len(all_dayparts)) if mask & (1 << i)]
            if sub_short > max_subset_shortfall:
                max_subset_shortfall = sub_short
                bottleneck_subset = sub_names
            if len(sub_names) > 1:
                subset_shortfalls.append(
                    {
                        "dayparts": sub_names,
                        "requiredSec": round(sub_req, 1),
                        "availableSec": round(sub_avail, 1),
                        "shortfallSec": round(sub_short, 1),
                    }
                )
    subset_shortfalls.sort(key=lambda x: -x["shortfallSec"])

    effective_shortfall = max(shortfall_sec, max_subset_shortfall)

    reasons: list[str] = []
    if len(unique_tracks) == 0:
        reasons.append("empty_pool_no_playable_tracks")
    if shortfall_sec > 0:
        reasons.append(f"shortfall_{int(round(shortfall_sec))}s_requires_{round(min_repeat_cycles, 2)}x_cycles")
    if restricted_dayparts:
        detail = ",".join(f"{dp}(-{int(round(daypart_shortfalls[dp]))}s)" for dp in restricted_dayparts)
        reasons.append(f"restricted_dayparts:{detail}")
    if max_subset_shortfall > 0 and len(bottleneck_subset) > 1:
        reasons.append(f"subset_shortfall:{'+'.join(bottleneck_subset)}(-{int(round(max_subset_shortfall))}s)")

    strict_feasible = (
        len(unique_tracks) > 0
        and shortfall_sec == 0
        and not restricted_dayparts
        and max_subset_shortfall == 0.0
    )
    avg_track_sec = (unique_playable_sec / len(unique_tracks)) if unique_tracks else 240.0
    recommended_additional_tracks = (
        int(round(effective_shortfall / max(60.0, avg_track_sec))) if effective_shortfall > 0 else 0
    )

    return {
        "poolId": pool_id,
        "uniquePlayableTracks": len(unique_tracks),
        "uniquePlayableSec": round(unique_playable_sec, 1),
        "targetMusicSec": target_music_sec,
        "shortfallSec": round(effective_shortfall, 1),
        "minRepeatCycles": round(min_repeat_cycles, 2) if unique_playable_sec > 0 else None,
        "repeatRatio": round(repeat_ratio, 3),
        "daypartCoverage": daypart_coverage,
        "daypartShortfalls": daypart_shortfalls,
        "restrictedDayparts": restricted_dayparts,
        "bottleneckSubset": bottleneck_subset,
        "subsetShortfalls": subset_shortfalls[:5],
        "recommendedAdditionalSec": round(effective_shortfall, 1),
        "recommendedAdditionalTracks": recommended_additional_tracks,
        "strictFeasible": strict_feasible,
        "reasons": reasons,
    }


def preview_r002_impact(
    db_path: Path,
    frozen_service_date: str,
    new_recording_ids: list[str],
    base_revision: str = "r001",
) -> dict[str, Any]:
    """
    M2-03 D+1 vs D+2 cutoff preview:
    When D+1/r001 is already frozen, new tracks default to D+2.
    This read-only preview explains the default next effective date and estimates the exact
    impact if the owner explicitly chooses to create D+1/r002 (never modifying r001).
    """
    init_db(db_path)
    d_dt = datetime.strptime(frozen_service_date, "%Y-%m-%d").date()
    default_effective_date = (d_dt + timedelta(days=1)).strftime("%Y-%m-%d")
    with db_session(db_path) as conn:
        plan = conn.execute(
            "SELECT * FROM day_plans WHERE service_date = ? AND revision = ?",
            (frozen_service_date, base_revision),
        ).fetchone()
        if not plan:
            return {
                "frozenServiceDate": frozen_service_date,
                "baseRevisionExists": False,
                "defaultEffectiveDate": frozen_service_date,
                "proposedRevision": base_revision,
                "preservedBaseRevision": None,
                "estimatedAffectedSpeechSlots": 0,
                "estimatedLinesToRevoice": 0,
            }
        next_rev = allocate_next_revision(db_path, frozen_service_date)
        speech_count = conn.execute(
            "SELECT COUNT(*) AS c FROM plan_events WHERE service_date = ? AND revision = ? AND kind IN ('L', 'P')",
            (frozen_service_date, base_revision),
        ).fetchone()["c"]
        affected_slots = min(int(speech_count), max(1, len(new_recording_ids) * 2))
        return {
            "frozenServiceDate": frozen_service_date,
            "baseRevisionExists": True,
            "baseRevisionStatus": plan["status"],
            "defaultEffectiveDate": default_effective_date,
            "proposedRevision": next_rev,
            "preservedBaseRevision": base_revision,
            "newRecordingCount": len(new_recording_ids),
            "estimatedAffectedSpeechSlots": affected_slots,
            "estimatedLinesToRevoice": affected_slots * 2,
            "note": "Default puts new tracks into next unfrozen service day; explicit r002 preserves r001 until full QC passes.",
        }

