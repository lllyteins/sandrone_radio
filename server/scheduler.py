from __future__ import annotations

import hashlib
import json
import math
import random
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from .db import db_session, init_db

SAMPLE_RATE_48K = 48_000
POLICY_VERSION = "v2.1"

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


# 8 continuous non-overlapping segments covering 00:00-24:00 (splitting late_night into front/back)
DAY_SEGMENTS: tuple[dict[str, Any], ...] = (
    {"id": "late_night_early", "daypart": "late_night", "start_min": 0, "end_min": 330, "weight": 25, "label": "深夜前半"},
    {"id": "dawn", "daypart": "dawn", "start_min": 330, "end_min": 480, "weight": 15, "label": "清晨"},
    {"id": "morning", "daypart": "morning", "start_min": 480, "end_min": 690, "weight": 28, "label": "上午"},
    {"id": "noon", "daypart": "noon", "start_min": 690, "end_min": 840, "weight": 17, "label": "午间"},
    {"id": "afternoon", "daypart": "afternoon", "start_min": 840, "end_min": 1020, "weight": 21, "label": "午后"},
    {"id": "evening", "daypart": "evening", "start_min": 1020, "end_min": 1170, "weight": 21, "label": "傍晚"},
    {"id": "night", "daypart": "night", "start_min": 1170, "end_min": 1350, "weight": 26, "label": "入夜"},
    {"id": "late_night_late", "daypart": "late_night", "start_min": 1350, "end_min": 1440, "weight": 7, "label": "深夜后半"},
)


def segment_for_minute(local_minute: int) -> dict[str, Any]:
    m = max(0, min(1439, int(local_minute) % 1440))
    for seg in DAY_SEGMENTS:
        if seg["start_min"] <= m < seg["end_min"]:
            return seg
    return DAY_SEGMENTS[-1]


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
    "afternoon": {"songs_between_talk": 3, "speech_sec": 26, "max_han": 105, "max_lines": 4, "special_chance": 0.06, "label": "午后"},
    "evening": {"songs_between_talk": 2, "speech_sec": 26, "max_han": 105, "max_lines": 4, "special_chance": 0.12, "label": "傍晚"},
    "night": {"songs_between_talk": 2, "speech_sec": 24, "max_han": 105, "max_lines": 4, "special_chance": 0.10, "label": "入夜"},
    "late_night": {"songs_between_talk": 4, "speech_sec": 18, "max_han": 75, "max_lines": 3, "special_chance": 0.05, "label": "深夜"},
}


@dataclass(frozen=True)
class RhythmConfig:
    """
    Configurable 8-segment rhythm & host-presence policy (Issue #2 B).
    Every parameter is folded into day_plans.input_hash so changes cannot silently reuse frozen plans.
    """
    version: str = "rhythm_v1"
    segment_weights: tuple[tuple[str, int], ...] = (
        ("late_night_early", 25),
        ("dawn", 15),
        ("morning", 28),
        ("noon", 17),
        ("afternoon", 21),
        ("evening", 21),
        ("night", 26),
        ("late_night_late", 7),
    )
    short_bridge_sec: int = 10      # 6-12s short bridge
    short_max_han: int = 55
    short_max_lines: int = 2
    standard_sec: int = 24          # 16-28s life/music observation
    standard_max_han: int = 105
    standard_max_lines: int = 4
    special_sec: int = 48           # 30-55s special segment
    special_max_han: int = 220
    special_max_lines: int = 10
    standard_share: float = 0.25    # ~40 standard + ~120 short at 160 slots = 2,160s
    special_reserve_sec: int = 160  # shared reserve for specials + duration variance
    max_specials_per_day: int = 2
    max_quiet_gap_day_sec: int = 20 * 60        # 05:30-22:30
    max_quiet_gap_late_night_sec: int = 40 * 60 # 00:00-05:30 & 22:30-24:00
    min_gap_between_talk_sec: int = 210         # soft anti-clumping spacing
    floor_budget_ratio: float = 0.55            # reserve future segment floors so morning never starves evening
    floor_count_ratio: float = 0.50
    borrow_cap_ratio: float = 0.15
    head_target_max_sec: int = 18 * 60          # early first talk so cross-day quiet gap <= 40 min
    tail_target_max_sec: int = 18 * 60          # late last talk so cross-day quiet gap <= 40 min
    night_21_24_min_slots: int = 8
    late_2230_24_min_slots: int = 2

    def weight_map(self) -> dict[str, int]:
        return {k: max(0, int(v)) for k, v in self.segment_weights}

    def max_quiet_gap_for_daypart(self, dp: str) -> int:
        return self.max_quiet_gap_late_night_sec if dp == "late_night" else self.max_quiet_gap_day_sec

    def canonical_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "segment_weights": [[k, int(v)] for k, v in self.segment_weights],
            "short_bridge_sec": int(self.short_bridge_sec),
            "short_max_han": int(self.short_max_han),
            "short_max_lines": int(self.short_max_lines),
            "standard_sec": int(self.standard_sec),
            "standard_max_han": int(self.standard_max_han),
            "standard_max_lines": int(self.standard_max_lines),
            "special_sec": int(self.special_sec),
            "special_max_han": int(self.special_max_han),
            "special_max_lines": int(self.special_max_lines),
            "standard_share": round(float(self.standard_share), 4),
            "special_reserve_sec": int(self.special_reserve_sec),
            "max_specials_per_day": int(self.max_specials_per_day),
            "max_quiet_gap_day_sec": int(self.max_quiet_gap_day_sec),
            "max_quiet_gap_late_night_sec": int(self.max_quiet_gap_late_night_sec),
            "min_gap_between_talk_sec": int(self.min_gap_between_talk_sec),
            "floor_budget_ratio": round(float(self.floor_budget_ratio), 4),
            "floor_count_ratio": round(float(self.floor_count_ratio), 4),
            "borrow_cap_ratio": round(float(self.borrow_cap_ratio), 4),
            "head_target_max_sec": int(self.head_target_max_sec),
            "tail_target_max_sec": int(self.tail_target_max_sec),
            "night_21_24_min_slots": int(self.night_21_24_min_slots),
            "late_2230_24_min_slots": int(self.late_2230_24_min_slots),
        }

    def canonical_fingerprint(self) -> str:
        return hashlib.sha256(
            json.dumps(self.canonical_dict(), sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()[:16]


class RevisionImmutableError(ValueError):
    """Raised when attempting to overwrite an existing revision with changed inputs or non-draft status."""


# Real FM Radio v5.1 cadence preset: spoken bridge between EVERY adjacent pair of tracks,
# alternating crisp short bridges (12-18s) and rich themed chats (22-34s), single-shot whole-paragraph TTS!
RADIO_V5_FM_RHYTHM = RhythmConfig(
    version="rhythm-v5.1-fm-every-track",
    short_bridge_sec=16,
    short_max_han=105,
    short_max_lines=1,
    standard_sec=28,
    standard_max_han=195,
    standard_max_lines=1,
    special_sec=45,
    special_max_han=220,
    special_max_lines=1,
    standard_share=0.50,
    max_quiet_gap_day_sec=5 * 60,
    max_quiet_gap_late_night_sec=6 * 60,
    min_gap_between_talk_sec=90,
    head_target_max_sec=4 * 60,
    tail_target_max_sec=5 * 60,
)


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


def _deterministic_unit(seed: str, key: str) -> float:
    digest = hashlib.sha256(f"{seed}|{key}".encode("utf-8")).digest()
    val = int.from_bytes(digest[:8], "big")
    return val / float(1 << 64)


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
        d["effective_outro_safe_ms"] = 0  # populated when track safety metadata is verified (Milestone D)
        out.append(d)
    return out


def _pick_next_track(
    *,
    candidates: list[dict[str, Any]],
    emergency_candidates: list[dict[str, Any]],
    dp: str,
    remaining_samples: int,
    cursor_ms: int,
    cursor_samples: int,
    music_count: int,
    holiday_music_count: int,
    holiday_tag: str | None,
    last_rec_ms: dict[str, int],
    last_work_ms: dict[str, int],
    last_artist_ms: dict[str, int],
    last_energy: float,
    rng: random.Random,
    relaxations: list[dict[str, Any]],
    seq_hint: int,
) -> dict[str, Any] | None:
    """Select one compliant track for `dp` without ever violating allowed_dayparts."""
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
            relaxations.append({"seq": seq_hint, "daypart": dp, "reason": "used_approved_emergency_pool"})

    if not fitting:
        daypart_any = [c for c in candidates + emergency_candidates if _daypart_matches(c["allowed_dayparts"], dp)]
        if not daypart_any:
            raise UnschedulableDaypartError(
                f"No compliant tracks allowed in daypart '{dp}' (refusing to violate allowed_dayparts)"
            )
        return None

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
        relaxations.append(
            {"seq": seq_hint, "offsetMs": (cursor_samples * 1000) // SAMPLE_RATE_48K, "reason": relax_step}
        )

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

    return _sample_weighted(rng, scored)


def _compute_segment_allocations(
    speech_budget_sec: int,
    rhythm: RhythmConfig,
) -> tuple[dict[str, int], dict[str, int], dict[str, int], dict[str, int], int]:
    """
    Compute per-segment target budget, floor budget, target count, floor count, and special reserve.
    Ensures morning can NEVER steal evening/night/late-night floors.
    """
    weights = rhythm.weight_map()
    seg_ids = [s["id"] for s in DAY_SEGMENTS]
    if speech_budget_sec <= 0:
        zeros = {sid: 0 for sid in seg_ids}
        return zeros, dict(zeros), dict(zeros), dict(zeros), 0

    special_reserve = (
        min(rhythm.special_reserve_sec, int(speech_budget_sec * 0.10))
        if speech_budget_sec >= rhythm.special_sec * 3 and rhythm.max_specials_per_day > 0
        else 0
    )
    normal_pool = max(0, speech_budget_sec - special_reserve)
    total_w = max(1, sum(weights.get(sid, 0) for sid in seg_ids))
    avg_slot_sec = max(
        float(rhythm.short_bridge_sec),
        (1.0 - rhythm.standard_share) * rhythm.short_bridge_sec + rhythm.standard_share * rhythm.standard_sec,
    )

    target_budget: dict[str, int] = {}
    floor_budget: dict[str, int] = {}
    target_count: dict[str, int] = {}
    floor_count: dict[str, int] = {}
    for sid in seg_ids:
        w = weights.get(sid, 0)
        tb = int(round(normal_pool * (w / total_w)))
        fb = int(math.floor(tb * rhythm.floor_budget_ratio))
        max_short_in_tb = tb // max(1, rhythm.short_bridge_sec)
        tc = min(max_short_in_tb, max(1 if tb >= rhythm.short_bridge_sec else 0, int(round(tb / avg_slot_sec))))
        if sid == "late_night_late" and max_short_in_tb >= rhythm.late_2230_24_min_slots:
            tc = max(tc, min(max_short_in_tb, max(rhythm.late_2230_24_min_slots + 3, 5)))
            fb = max(fb, min(tb, (rhythm.late_2230_24_min_slots + 1) * rhythm.short_bridge_sec))
        fc = max(1 if tc > 0 else 0, int(math.floor(tc * rhythm.floor_count_ratio)))
        target_budget[sid] = tb
        floor_budget[sid] = fb
        target_count[sid] = tc
        floor_count[sid] = fc
    return target_budget, floor_budget, target_count, floor_count, special_reserve


def _select_segment_opportunities(
    *,
    seg: dict[str, Any],
    seg_opps: list[dict[str, Any]],
    seg_spend_cap_sec: int,
    seg_target_count: int,
    seg_floor_count: int,
    last_voice_end_sec: float,
    has_spoken_today: bool,
    remaining_total_budget_sec: int,
    remaining_special_reserve_sec: int,
    specials_used_so_far: int,
    rhythm: RhythmConfig,
    seed: str,
    is_first_segment: bool,
    is_last_segment: bool,
) -> tuple[list[int], dict[int, str], int, int]:
    """
    Non-greedy opportunity selection inside a single continuous segment:
      1) Quiet-gap deadline / head-tail anchor coverage (picks highest-scoring gap before deadline).
      2) Fill up to segment target count by splitting largest remaining quiet gaps + scoring mix/diversity.
      3) Assign tiers (short / standard / special) strictly within seg_spend_cap_sec & total budget.
      4) Local swap refinement to reduce peak quiet gap without clumping.
    Returns (sorted_selected_indices, tier_by_idx, spent_sec, specials_added).
    """
    if not seg_opps or seg_spend_cap_sec < rhythm.short_bridge_sec or remaining_total_budget_sec < rhythm.short_bridge_sec:
        for opp in seg_opps:
            opp["blockReason"] = "budget_zero" if remaining_total_budget_sec <= 0 else "budget_exhausted"
        return [], {}, 0, 0

    max_slots_by_budget = min(len(seg_opps), seg_spend_cap_sec // max(1, rhythm.short_bridge_sec))
    if max_slots_by_budget <= 0:
        for opp in seg_opps:
            opp["blockReason"] = "budget_exhausted"
        return [], {}, 0, 0

    dp = seg["daypart"]
    max_gap_sec = float(rhythm.max_quiet_gap_for_daypart(dp))
    # Planning margin (80%) accounts for discrete track granularity & speech insertion drift
    plan_gap_sec = max(float(rhythm.min_gap_between_talk_sec), max_gap_sec * 0.80)

    times = [opp["plannedSample"] / SAMPLE_RATE_48K for opp in seg_opps]
    seg_end_sec = float(seg["end_min"] * 60)

    def _base_score(idx: int) -> float:
        opp = seg_opps[idx]
        s = 1.0
        if opp["safeHeadSamples"] > 0:
            s += 0.45
        if opp["safeTailSamples"] > 0:
            s += 0.35
        if opp.get("hardAnchor"):
            s += 0.60
        # Slight preference for boundaries where adjacent tracks differ in mood/artist (handled via gapId tiebreak)
        s += 0.15 * _deterministic_unit(seed, opp["gapId"])
        return s

    selected: set[int] = set()
    hard_selected: set[int] = set()

    # Pass A: Head protection (first segment) + quiet-gap deadline covering
    cursor_last_v = last_voice_end_sec if has_spoken_today else 0.0

    if is_first_segment and not has_spoken_today and times:
        head_limit = min(float(rhythm.head_target_max_sec), plan_gap_sec)
        head_cands = [i for i, t in enumerate(times) if t <= head_limit]
        if not head_cands:
            head_cands = [0]
        # Prefer an opportunity after at least 1-2 tracks (~5-14 min) rather than t=0
        best_head = max(
            head_cands,
            key=lambda i: _base_score(i) + (0.4 if 240.0 <= times[i] <= head_limit else 0.0),
        )
        selected.add(best_head)
        hard_selected.add(best_head)
        cursor_last_v = times[best_head] + rhythm.short_bridge_sec

    # Forward deadline scan across the segment so no quiet gap exceeds plan_gap_sec
    pos = (max(selected) + 1) if selected else 0
    while pos < len(seg_opps) and len(selected) < max_slots_by_budget:
        # Check if we can reach the next opportunity without exceeding plan_gap_sec
        deadline = cursor_last_v + plan_gap_sec
        # Find all opportunities strictly inside (pos..end) before deadline
        in_window = [i for i in range(pos, len(seg_opps)) if times[i] <= deadline]
        if not in_window:
            # A single track was longer than plan_gap_sec: take the very first opportunity right after it!
            selected.add(pos)
            hard_selected.add(pos)
            cursor_last_v = times[pos] + rhythm.short_bridge_sec
            pos += 1
            continue

        # Check if remaining distance to segment end already fits within plan_gap_sec
        if (seg_end_sec - cursor_last_v) <= plan_gap_sec and (not is_last_segment or (seg_end_sec - cursor_last_v) <= rhythm.tail_target_max_sec):
            break

        # Choose the best-scoring opportunity in the latter 60% of the window (avoids overly short bursts)
        window_span = max(1.0, deadline - cursor_last_v)
        best_idx = max(
            in_window,
            key=lambda i: (
                _base_score(i)
                + 1.2 * min(1.0, (times[i] - cursor_last_v) / window_span)
                - (1.5 if (times[i] - cursor_last_v) < rhythm.min_gap_between_talk_sec else 0.0)
            ),
        )
        selected.add(best_idx)
        hard_selected.add(best_idx)
        cursor_last_v = times[best_idx] + rhythm.short_bridge_sec
        pos = best_idx + 1

    # Tail anchor for the last segment (22:30-24:00) so cross-day quiet gap stays well within 40 min
    if is_last_segment and len(selected) < max_slots_by_budget:
        last_sel_t = times[max(selected)] if selected else cursor_last_v
        if (seg_end_sec - last_sel_t) > rhythm.tail_target_max_sec:
            tail_cands = [
                i for i in range(len(seg_opps))
                if i not in selected and (seg_end_sec - times[i]) <= rhythm.tail_target_max_sec
            ]
            if not tail_cands and len(seg_opps) - 1 not in selected:
                tail_cands = [len(seg_opps) - 1]
            if tail_cands:
                best_tail = max(tail_cands, key=lambda i: _base_score(i) + 0.5 * (times[i] / max(1.0, seg_end_sec)))
                selected.add(best_tail)
                hard_selected.add(best_tail)

    # Pass B: Fill up to segment target count by splitting the largest gaps with best-scoring opportunities
    effective_target = min(max_slots_by_budget, max(seg_target_count, seg_floor_count, len(selected)))
    while len(selected) < effective_target:
        ordered = sorted(selected)
        best_cand: int | None = None
        best_val = -1e9
        for i in range(len(seg_opps)):
            if i in selected:
                continue
            t = times[i]
            # Distance to nearest selected neighbor (or segment boundaries)
            prev_t = last_voice_end_sec if has_spoken_today else float(seg["start_min"] * 60)
            next_t = seg_end_sec
            for s_idx in ordered:
                if times[s_idx] < t:
                    prev_t = times[s_idx] + rhythm.short_bridge_sec
                elif times[s_idx] > t:
                    next_t = times[s_idx]
                    break
            left_gap = max(0.0, t - prev_t)
            right_gap = max(0.0, next_t - t)
            min_side = min(left_gap, right_gap)
            parent_gap = left_gap + right_gap

            score = _base_score(i)
            # Strongly reward splitting large gaps near their midpoint
            score += (parent_gap / max(60.0, max_gap_sec)) * 2.5
            score += (min_side / max(60.0, max_gap_sec)) * 1.5
            if min_side < rhythm.min_gap_between_talk_sec:
                # Only allow close spacing if we still haven't met floor count
                if len(selected) >= seg_floor_count:
                    score -= 4.0
                else:
                    score -= 1.0
            if score > best_val:
                best_val = score
                best_cand = i
        if best_cand is None or (best_val < 0.0 and len(selected) >= seg_floor_count):
            break
        selected.add(best_cand)

    # Pass D (before tiering): Local swap refinement to reduce peak quiet gap
    ordered = sorted(selected)
    for _ in range(2):
        improved = False
        for pos_in_ord, cur_idx in enumerate(list(ordered)):
            if cur_idx in hard_selected:
                continue
            prev_t = (
                times[ordered[pos_in_ord - 1]] + rhythm.short_bridge_sec
                if pos_in_ord > 0
                else (last_voice_end_sec if has_spoken_today else float(seg["start_min"] * 60))
            )
            next_t = times[ordered[pos_in_ord + 1]] if pos_in_ord + 1 < len(ordered) else seg_end_sec
            cur_peak = max(times[cur_idx] - prev_t, next_t - (times[cur_idx] + rhythm.short_bridge_sec))
            best_swap = cur_idx
            best_peak = cur_peak
            for delta in (-1, 1):
                cand = cur_idx + delta
                if 0 <= cand < len(seg_opps) and cand not in selected:
                    cand_left = times[cand] - prev_t
                    cand_right = next_t - (times[cand] + rhythm.short_bridge_sec)
                    cand_peak = max(cand_left, cand_right)
                    if (
                        cand_left >= rhythm.min_gap_between_talk_sec
                        and cand_right >= rhythm.min_gap_between_talk_sec
                        and cand_peak + 15.0 < best_peak
                    ):
                        best_peak = cand_peak
                        best_swap = cand
            if best_swap != cur_idx:
                selected.remove(cur_idx)
                selected.add(best_swap)
                ordered = sorted(selected)
                improved = True
        if not improved:
            break

    ordered = sorted(selected)

    # Pass C: Assign tiers (short / standard / special) within seg_spend_cap_sec & total budget
    tier_by_idx: dict[int, str] = {i: "short" for i in ordered}
    spent_sec = len(ordered) * rhythm.short_bridge_sec
    specials_added = 0

    # Upgrade selected slots to standard (~standard_share, well-spaced)
    std_delta = max(0, rhythm.standard_sec - rhythm.short_bridge_sec)
    desired_std = int(round(len(ordered) * rhythm.standard_share))
    if std_delta > 0 and desired_std > 0:
        # Spread standard slots evenly across ordered indices
        ranked_for_std = sorted(
            ordered,
            key=lambda i: _base_score(i) + (0.25 if seg_opps[i]["safeHeadSamples"] > 0 else 0.0),
            reverse=True,
        )
        std_chosen: list[int] = []
        for idx in ranked_for_std:
            if len(std_chosen) >= desired_std:
                break
            if spent_sec + std_delta > seg_spend_cap_sec:
                break
            if spent_sec + std_delta > remaining_total_budget_sec:
                break
            # Avoid back-to-back standard segments when short bridges exist
            ord_pos = ordered.index(idx)
            if any(abs(ordered.index(s) - ord_pos) <= 1 for s in std_chosen):
                continue
            tier_by_idx[idx] = "standard"
            spent_sec += std_delta
            std_chosen.append(idx)

    # Optional special slot in eligible segments, charging full special duration against total budget
    spec_delta = max(0, rhythm.special_sec - rhythm.short_bridge_sec)
    special_eligible_dps = ("afternoon", "evening", "night", "late_night")
    if (
        ordered
        and dp in special_eligible_dps
        and specials_used_so_far < rhythm.max_specials_per_day
        and remaining_special_reserve_sec >= spec_delta
        and spent_sec + spec_delta <= remaining_total_budget_sec
    ):
        roll = _deterministic_unit(seed, f"special|{seg['id']}")
        chance = float(DAYPART_SPEECH_RULES[dp].get("special_chance", 0.0))
        if roll < chance * 3.0:
            # Pick a middle short slot to promote to special
            short_cands = [i for i in ordered if tier_by_idx[i] == "short"]
            if short_cands:
                mid_idx = short_cands[len(short_cands) // 2]
                tier_by_idx[mid_idx] = "special"
                spent_sec += spec_delta
                specials_added = 1

    # Pass E: Honest blockReason & intentionalRun classification on unselected opportunities
    budget_left_in_seg = seg_spend_cap_sec - spent_sec
    run_start: int | None = None
    for i, opp in enumerate(seg_opps):
        if i in selected:
            opp["selected"] = True
            opp["slotTier"] = tier_by_idx[i]
            opp["blockReason"] = None
            opp["intentionalRun"] = False
            if run_start is not None:
                run_len = i - run_start
                if run_len >= 4 and budget_left_in_seg >= rhythm.short_bridge_sec:
                    for r_idx in range(run_start, i):
                        seg_opps[r_idx]["intentionalRun"] = True
                        seg_opps[r_idx]["intentionalRunReason"] = "musical_flow_run"
                run_start = None
        else:
            opp["selected"] = False
            opp["slotTier"] = None
            if budget_left_in_seg < rhythm.short_bridge_sec:
                opp["blockReason"] = "budget_exhausted"
                opp["intentionalRun"] = False
                run_start = None
            else:
                opp["blockReason"] = "not_selected_spacing"
                if run_start is None:
                    run_start = i
    if run_start is not None:
        run_len = len(seg_opps) - run_start
        if run_len >= 4 and budget_left_in_seg >= rhythm.short_bridge_sec:
            for r_idx in range(run_start, len(seg_opps)):
                seg_opps[r_idx]["intentionalRun"] = True
                seg_opps[r_idx]["intentionalRunReason"] = "musical_flow_run"

    return ordered, tier_by_idx, spent_sec, specials_added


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
    rhythm_config: RhythmConfig | None = None,
) -> DayPlanResult:
    """
    Deterministically schedule a full local service day across 8 continuous segments / 7 dayparts.
    - Separates lightweight speech opportunities from occupied speech events.
    - Reserves future segment floors so morning NEVER starves evening / late-night.
    - Supports short bridges (6-12s), standard observations (16-28s), and specials (30-55s).
    - STRICT daypart compliance: NEVER falls back to tracks forbidden in the current daypart!
    - Pre-planning NEVER writes to play_history.
    """
    init_db(db_path)
    rhythm = rhythm_config or RhythmConfig()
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

        # Project previous PUBLISHED service day's scheduled music events (never unpublished drafts)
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

        snapshot_sig = "|".join(
            f"{c['id']}:{c['content_hash']}:{c['weight']}:{c['effective_intro_safe_ms']}:{','.join(c['allowed_dayparts'])}"
            for c in candidates
        )
        pool_hash = hashlib.sha256(snapshot_sig.encode("utf-8")).hexdigest()[:16]
        rhythm_fp = rhythm.canonical_fingerprint()
        seed_input = f"{channel_id}|{service_date}|{pool_hash}|{POLICY_VERSION}|{rhythm_fp}"
        seed = hashlib.sha256(seed_input.encode("utf-8")).hexdigest()
        input_hash = hashlib.sha256(
            f"{seed}|{speech_budget_sec}|{holiday_tag or ''}|{rhythm_fp}".encode("utf-8")
        ).hexdigest()[:20]

        rng = random.Random(seed)
        relaxations: list[dict[str, Any]] = []
        events: list[dict[str, Any]] = []
        all_opportunities: list[dict[str, Any]] = []

        seg_target_budget, seg_floor_budget, seg_target_count, seg_floor_count, special_reserve = (
            _compute_segment_allocations(speech_budget_sec, rhythm)
        )

        cursor_samples = 0
        seq = 0
        gap_seq = 0
        music_count = 0
        holiday_music_count = 0
        speech_count = 0
        used_speech_sec = 0
        used_special_sec = 0
        specials_used = 0
        last_energy = 0.4
        last_speech_daypart: str | None = None
        last_voice_end_sec = 0.0
        has_spoken_today = False
        prev_emitted_track: dict[str, Any] | None = None

        stinger_samples = 6 * SAMPLE_RATE_48K
        hard_music_end = max(0, target_samples - stinger_samples)

        purpose_cycle = ("bridge", "back_announce", "observation", "pre_announce")
        purpose_idx = 0

        for seg_idx, seg in enumerate(DAY_SEGMENTS):
            dp = seg["daypart"]
            rules = DAYPART_SPEECH_RULES[dp]
            seg_end_samples = min(hard_music_end, int(seg["end_min"] * 60 * SAMPLE_RATE_48K))
            if cursor_samples >= seg_end_samples:
                continue

            # B2 #4 formula: cap spend by min(seg_rem + borrow, total_rem - future_floors - special_reserve)
            future_floors_sec = sum(seg_floor_budget[DAY_SEGMENTS[j]["id"]] for j in range(seg_idx + 1, len(DAY_SEGMENTS)))
            rem_total_sec = max(0, speech_budget_sec - used_speech_sec)
            rem_special_sec = max(0, special_reserve - used_special_sec)
            seg_borrow = int(math.floor(seg_target_budget[seg["id"]] * rhythm.borrow_cap_ratio))
            if seg_idx == len(DAY_SEGMENTS) - 1:
                # Last segment has no future segments; allow using its target + leftover pool if needed
                seg_spend_cap_sec = min(
                    max(seg_target_budget[seg["id"]] + seg_borrow, seg_target_count[seg["id"]] * rhythm.short_bridge_sec + 40),
                    rem_total_sec,
                )
            else:
                seg_spend_cap_sec = min(
                    seg_target_budget[seg["id"]] + seg_borrow,
                    max(0, rem_total_sec - future_floors_sec - rem_special_sec),
                )

            # Reserve room for speech so NO track in segment k shifts across seg_end_samples
            reserved_speech_samples = seg_spend_cap_sec * SAMPLE_RATE_48K
            music_phase_limit = max(cursor_samples, seg_end_samples - reserved_speech_samples)

            # Step 1: Pick legal music sequence for segment k (tracks never cut, strict daypart)
            seg_tracks: list[dict[str, Any]] = []
            sim_cursor = cursor_samples
            while sim_cursor < music_phase_limit and sim_cursor < hard_music_end:
                rem_total_samples = hard_music_end - sim_cursor
                sim_ms = day_start_ms + (sim_cursor * 1000) // SAMPLE_RATE_48K
                chosen = _pick_next_track(
                    candidates=candidates,
                    emergency_candidates=emergency_candidates,
                    dp=dp,
                    remaining_samples=rem_total_samples,
                    cursor_ms=sim_ms,
                    cursor_samples=sim_cursor,
                    music_count=music_count + len(seg_tracks),
                    holiday_music_count=holiday_music_count,
                    holiday_tag=holiday_tag,
                    last_rec_ms=last_rec_ms,
                    last_work_ms=last_work_ms,
                    last_artist_ms=last_artist_ms,
                    last_energy=last_energy,
                    rng=rng,
                    relaxations=relaxations,
                    seq_hint=seq + len(seg_tracks) + 1,
                )
                if chosen is None:
                    break
                seg_tracks.append(chosen)
                last_energy = float(chosen["energy"])
                if holiday_tag and holiday_tag in chosen["holiday_tags"]:
                    holiday_music_count += 1
                last_rec_ms[chosen["recording_key"]] = sim_ms
                last_work_ms[chosen["work_key"]] = sim_ms
                last_artist_ms[chosen["artist"]] = sim_ms
                sim_cursor += int(chosen["duration_samples_48k"])

            if not seg_tracks:
                continue

            # Step 2: Build lightweight Opportunities at every inter-track boundary in segment k
            # Boundary b=0 sits BEFORE seg_tracks[0] (only if a track already played in an earlier segment);
            # boundary b (1..len(seg_tracks)) sits AFTER seg_tracks[b-1].
            seg_opps: list[dict[str, Any]] = []
            opp_by_boundary: dict[int, dict[str, Any]] = {}
            approx_sample = cursor_samples
            boundary_start = 0 if prev_emitted_track is not None else 1
            for b in range(boundary_start, len(seg_tracks) + 1):
                if b > 0:
                    approx_sample += int(seg_tracks[b - 1]["duration_samples_48k"])
                if approx_sample >= hard_music_end:
                    break
                p_track = prev_emitted_track if b == 0 else seg_tracks[b - 1]
                n_track = seg_tracks[b] if b < len(seg_tracks) else None
                safe_head_ms = int(n_track["effective_intro_safe_ms"]) if n_track else 0
                safe_tail_ms = int(p_track.get("effective_outro_safe_ms", 0)) if p_track else 0
                eligible_modes = ["dry", "bed"]
                if safe_head_ms > 0:
                    eligible_modes.append("intro")
                if safe_tail_ms > 0:
                    eligible_modes.append("outro")
                approx_min = int(((approx_sample // SAMPLE_RATE_48K) // 60) % 1440)
                is_hard_anchor = (b == 0 and prev_emitted_track is not None) or (approx_min in (0, 30))
                gap_seq += 1
                opp = {
                    "gapId": f"G{service_date.replace('-', '')}-{revision}-{gap_seq:04d}",
                    "boundaryIndex": b,
                    "segmentId": seg["id"],
                    "daypart": dp,
                    "prevRecordingVersionId": p_track["id"] if p_track else None,
                    "nextRecordingVersionId": n_track["id"] if n_track else None,
                    "plannedSample": approx_sample,
                    "eligibleModes": eligible_modes,
                    "safeHeadSamples": (safe_head_ms * SAMPLE_RATE_48K) // 1000,
                    "safeTailSamples": (safe_tail_ms * SAMPLE_RATE_48K) // 1000,
                    "hardAnchor": is_hard_anchor,
                    "blockReason": None,
                    "selected": False,
                    "slotTier": None,
                    "purpose": None,
                    "intentionalRun": False,
                    "intentionalRunReason": None,
                }
                seg_opps.append(opp)
                opp_by_boundary[b] = opp

            # Step 3: Non-greedy opportunity selection within segment k
            sel_indices, tier_by_idx, _seg_spent_est, seg_specials = _select_segment_opportunities(
                seg=seg,
                seg_opps=seg_opps,
                seg_spend_cap_sec=seg_spend_cap_sec,
                seg_target_count=seg_target_count[seg["id"]],
                seg_floor_count=seg_floor_count[seg["id"]],
                last_voice_end_sec=last_voice_end_sec,
                has_spoken_today=has_spoken_today,
                remaining_total_budget_sec=rem_total_sec,
                remaining_special_reserve_sec=rem_special_sec,
                specials_used_so_far=specials_used,
                rhythm=rhythm,
                seed=seed,
                is_first_segment=(seg_idx == 0),
                is_last_segment=(seg_idx == len(DAY_SEGMENTS) - 1),
            )
            sel_boundary_to_tier: dict[int, str] = {
                seg_opps[i]["boundaryIndex"]: tier_by_idx[i] for i in sel_indices
            }

            def _emit_speech_at_cursor(opp: dict[str, Any], tier: str) -> None:
                nonlocal seq, speech_count, used_speech_sec, used_special_sec, specials_used
                nonlocal cursor_samples, last_speech_daypart, last_voice_end_sec, has_spoken_today, purpose_idx
                is_special = tier == "special"
                if is_special:
                    dur_sec = rhythm.special_sec
                    max_han = rhythm.special_max_han
                    max_lines = rhythm.special_max_lines
                    ev_kind = "P"
                elif tier == "standard":
                    dur_sec = rhythm.standard_sec
                    max_han = rhythm.standard_max_han
                    max_lines = rhythm.standard_max_lines
                    ev_kind = "L"
                else:
                    dur_sec = rhythm.short_bridge_sec
                    max_han = rhythm.short_max_han
                    max_lines = rhythm.short_max_lines
                    ev_kind = "L"

                dur_samples = dur_sec * SAMPLE_RATE_48K
                if used_speech_sec + dur_sec > speech_budget_sec:
                    opp["selected"] = False
                    opp["blockReason"] = "budget_exhausted"
                    return
                if cursor_samples + dur_samples > hard_music_end:
                    opp["selected"] = False
                    opp["blockReason"] = "day_end_boundary"
                    return

                cursor_sec = cursor_samples // SAMPLE_RATE_48K
                local_min = int((cursor_sec // 60) % 1440)
                hh, mm = divmod(local_min, 60)
                planned_local_time = f"{hh:02d}:{mm:02d}"
                actual_dp = daypart_for_minute(local_min)
                actual_seg = segment_for_minute(local_min)
                actual_rules = DAYPART_SPEECH_RULES[actual_dp]

                greeting_allowed = (last_speech_daypart != actual_dp) or (mm in (0, 1, 29, 30, 31))
                exact_time_allowed = mm in (0, 30)
                last_speech_daypart = actual_dp

                purpose = "special" if is_special else purpose_cycle[purpose_idx % len(purpose_cycle)]
                purpose_idx += 1
                opp["purpose"] = purpose
                opp["plannedSample"] = cursor_samples

                seq += 1
                speech_count += 1
                used_speech_sec += dur_sec
                if is_special:
                    used_special_sec += dur_sec
                    specials_used += 1
                ev_id = f"D{service_date.replace('-', '')}-{revision}-{seq:04d}"
                opp["eventId"] = ev_id

                budget_meta = {
                    "plannedLocalTime": planned_local_time,
                    "localMinute": local_min,
                    "daypart": actual_dp,
                    "segmentId": actual_seg["id"],
                    "slotTier": tier,
                    "purpose": purpose,
                    "gapId": opp["gapId"],
                    "eligibleModes": list(opp["eligibleModes"]),
                    "safeIntroMs": (opp["safeHeadSamples"] * 1000) // SAMPLE_RATE_48K,
                    "safeOutroMs": (opp["safeTailSamples"] * 1000) // SAMPLE_RATE_48K,
                    "hardAnchor": bool(opp["hardAnchor"]),
                    "greetingAllowed": greeting_allowed,
                    "exactTimeAllowed": exact_time_allowed,
                    "toleranceMs": 45_000 if exact_time_allowed else 300_000,
                    "maxHan": max_han,
                    "maxLines": max_lines,
                    "targetSpeechMs": dur_sec * 1000,
                }
                title_suffix = "短串" if tier == "short" else "口播"
                events.append(
                    {
                        "event_id": ev_id,
                        "seq": seq,
                        "kind": ev_kind,
                        "daypart": actual_dp,
                        "title": "炉边茶会手记" if is_special else f"{actual_rules['label']} · {title_suffix}",
                        "subtitle": "特别栏目" if is_special else title_suffix,
                        "track_id": None,
                        "start_sample": cursor_samples,
                        "end_sample": cursor_samples + dur_samples,
                        "overlap_intro_ms": 0,
                        "teaser": None,
                        "budget": budget_meta,
                        "direction": {"slotTier": tier, "gapId": opp["gapId"], "purpose": purpose},
                        "is_special": 1 if is_special else 0,
                    }
                )
                cursor_samples += dur_samples
                last_voice_end_sec = cursor_samples / SAMPLE_RATE_48K
                has_spoken_today = True

            # Step 4: Emit interleaved speech & music in exact sample coordinates
            if 0 in sel_boundary_to_tier and 0 in opp_by_boundary:
                _emit_speech_at_cursor(opp_by_boundary[0], sel_boundary_to_tier[0])

            for t_idx, track in enumerate(seg_tracks):
                dur_samples = int(track["duration_samples_48k"])
                if cursor_samples + dur_samples > hard_music_end:
                    break
                cursor_sec = cursor_samples // SAMPLE_RATE_48K
                local_min = int((cursor_sec // 60) % 1440)
                hh, mm = divmod(local_min, 60)
                planned_local_time = f"{hh:02d}:{mm:02d}"
                actual_dp = daypart_for_minute(local_min)
                seq += 1
                music_count += 1
                ev_id = f"D{service_date.replace('-', '')}-{revision}-{seq:04d}"
                events.append(
                    {
                        "event_id": ev_id,
                        "seq": seq,
                        "kind": "M",
                        "daypart": actual_dp,
                        "title": track["title"],
                        "subtitle": track["artist"],
                        "track_id": track["id"],
                        "start_sample": cursor_samples,
                        "end_sample": cursor_samples + dur_samples,
                        "overlap_intro_ms": track["effective_intro_safe_ms"],
                        "teaser": None,
                        "budget": {"plannedLocalTime": planned_local_time, "localMinute": local_min, "daypart": actual_dp},
                        "direction": {"isVocal": bool(track["is_vocal"])},
                        "is_special": 0,
                    }
                )
                cursor_samples += dur_samples
                prev_emitted_track = track

                b_after = t_idx + 1
                if b_after in opp_by_boundary:
                    opp_by_boundary[b_after]["plannedSample"] = cursor_samples
                    if b_after in sel_boundary_to_tier:
                        _emit_speech_at_cursor(opp_by_boundary[b_after], sel_boundary_to_tier[b_after])

            all_opportunities.extend(seg_opps)

            # Step 5: Top up any remaining room inside segment k (< seg_end_samples) with compliant tracks
            # while keeping quiet-gap guard active!
            while cursor_samples < seg_end_samples and cursor_samples < hard_music_end:
                rem_total_samples = hard_music_end - cursor_samples
                cur_ms = day_start_ms + (cursor_samples * 1000) // SAMPLE_RATE_48K
                cur_min = int(((cursor_samples // SAMPLE_RATE_48K) // 60) % 1440)
                cur_dp = daypart_for_minute(cur_min)
                chosen = _pick_next_track(
                    candidates=candidates,
                    emergency_candidates=emergency_candidates,
                    dp=cur_dp,
                    remaining_samples=rem_total_samples,
                    cursor_ms=cur_ms,
                    cursor_samples=cursor_samples,
                    music_count=music_count,
                    holiday_music_count=holiday_music_count,
                    holiday_tag=holiday_tag,
                    last_rec_ms=last_rec_ms,
                    last_work_ms=last_work_ms,
                    last_artist_ms=last_artist_ms,
                    last_energy=last_energy,
                    rng=rng,
                    relaxations=relaxations,
                    seq_hint=seq + 1,
                )
                if chosen is None:
                    break
                dur_samples = int(chosen["duration_samples_48k"])
                hh, mm = divmod(cur_min, 60)
                seq += 1
                music_count += 1
                last_energy = float(chosen["energy"])
                if holiday_tag and holiday_tag in chosen["holiday_tags"]:
                    holiday_music_count += 1
                last_rec_ms[chosen["recording_key"]] = cur_ms
                last_work_ms[chosen["work_key"]] = cur_ms
                last_artist_ms[chosen["artist"]] = cur_ms
                ev_id = f"D{service_date.replace('-', '')}-{revision}-{seq:04d}"
                events.append(
                    {
                        "event_id": ev_id,
                        "seq": seq,
                        "kind": "M",
                        "daypart": cur_dp,
                        "title": chosen["title"],
                        "subtitle": chosen["artist"],
                        "track_id": chosen["id"],
                        "start_sample": cursor_samples,
                        "end_sample": cursor_samples + dur_samples,
                        "overlap_intro_ms": chosen["effective_intro_safe_ms"],
                        "teaser": None,
                        "budget": {"plannedLocalTime": f"{hh:02d}:{mm:02d}", "localMinute": cur_min, "daypart": cur_dp},
                        "direction": {"isVocal": bool(chosen["is_vocal"])},
                        "is_special": 0,
                    }
                )
                cursor_samples += dur_samples
                prev_emitted_track = chosen

                # Record trailing opportunity & insert short bridge if approaching quiet-gap limit or last-segment tail
                cur_sec_f = cursor_samples / SAMPLE_RATE_48K
                max_gap_cur = float(rhythm.max_quiet_gap_for_daypart(cur_dp))
                gap_so_far = cur_sec_f - (last_voice_end_sec if has_spoken_today else 0.0)
                need_tail_anchor = (
                    seg_idx == len(DAY_SEGMENTS) - 1
                    and (86400.0 - cur_sec_f) <= rhythm.tail_target_max_sec
                    and (86400.0 - last_voice_end_sec) > rhythm.tail_target_max_sec
                )
                gap_seq += 1
                top_opp = {
                    "gapId": f"G{service_date.replace('-', '')}-{revision}-{gap_seq:04d}",
                    "boundaryIndex": -1,
                    "segmentId": segment_for_minute(int((cur_sec_f // 60) % 1440))["id"],
                    "daypart": daypart_for_minute(int((cur_sec_f // 60) % 1440)),
                    "prevRecordingVersionId": chosen["id"],
                    "nextRecordingVersionId": None,
                    "plannedSample": cursor_samples,
                    "eligibleModes": ["dry", "bed"],
                    "safeHeadSamples": 0,
                    "safeTailSamples": (int(chosen.get("effective_outro_safe_ms", 0)) * SAMPLE_RATE_48K) // 1000,
                    "hardAnchor": bool(need_tail_anchor),
                    "blockReason": None,
                    "selected": False,
                    "slotTier": None,
                    "purpose": None,
                    "intentionalRun": False,
                    "intentionalRunReason": None,
                }
                if (
                    speech_budget_sec > 0
                    and (gap_so_far >= max_gap_cur * 0.72 or need_tail_anchor)
                    and used_speech_sec + rhythm.short_bridge_sec <= speech_budget_sec
                    and cursor_samples + rhythm.short_bridge_sec * SAMPLE_RATE_48K <= hard_music_end
                ):
                    top_opp["selected"] = True
                    top_opp["slotTier"] = "short"
                    _emit_speech_at_cursor(top_opp, "short")
                else:
                    top_opp["blockReason"] = (
                        "budget_exhausted" if used_speech_sec + rhythm.short_bridge_sec > speech_budget_sec else "not_selected_spacing"
                    )
                all_opportunities.append(top_opp)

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
                    "direction": {"stinger": "wood", "exclusive": True},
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

        # Compact opportunity records for summary_json (excludes transient boundaryIndex)
        persisted_opps = [
            {
                "gapId": o["gapId"],
                "segmentId": o["segmentId"],
                "daypart": o["daypart"],
                "prevRecordingVersionId": o["prevRecordingVersionId"],
                "nextRecordingVersionId": o["nextRecordingVersionId"],
                "plannedSample": o["plannedSample"],
                "eligibleModes": o["eligibleModes"],
                "safeHeadSamples": o["safeHeadSamples"],
                "safeTailSamples": o["safeTailSamples"],
                "hardAnchor": o["hardAnchor"],
                "blockReason": o["blockReason"],
                "selected": o["selected"],
                "slotTier": o["slotTier"],
                "intentionalRun": o["intentionalRun"],
                "intentionalRunReason": o["intentionalRunReason"],
                "eventId": o.get("eventId"),
            }
            for o in all_opportunities
        ]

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
                        "rhythmConfig": rhythm.canonical_dict(),
                        "rhythmFingerprint": rhythm_fp,
                        "opportunitiesCount": len(persisted_opps),
                        "opportunities": persisted_opps,
                        "backfillRounds": 0,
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


def _percentile(values: list[float], p: float) -> float | None:
    if not values:
        return None
    s = sorted(values)
    if len(s) == 1:
        return round(s[0], 2)
    idx = (len(s) - 1) * p
    lo = int(math.floor(idx))
    hi = int(math.ceil(idx))
    frac = idx - lo
    return round(s[lo] + (s[hi] - s[lo]) * frac, 2)


def _fmt_hhmmss(sec: float) -> str:
    s = max(0, int(round(sec)))
    hh, rem = divmod(s, 3600)
    mm, ss = divmod(rem, 60)
    return f"{hh:02d}:{mm:02d}:{ss:02d}"


def _interval_overlap_sec(a0: float, a1: float, b0: float, b1: float) -> float:
    return max(0.0, min(a1, b1) - max(a0, b0))


def _evaluate_spoken_stage(
    *,
    stage_name: str,
    intervals: list[dict[str, Any]],
    day_duration_sec: float,
    speech_budget_sec: int,
    rhythm: RhythmConfig,
    music_events: list[dict[str, Any]],
    rejected_or_muted_slots: list[dict[str, Any]],
    prev_tail_quiet_sec: float | None = None,
) -> dict[str, Any]:
    """
    Compute full B3 rhythm analytics for one stage (candidate / scripted / voiced / rendered).
    Adjacent sub-segments sharing the same eventId are merged so 1 multi-line slot counts as 1 spoken.
    """
    ordered = sorted(intervals, key=lambda x: (x["voiceStartSec"], x["voiceEndSec"]))
    merged: list[dict[str, Any]] = []
    for item in ordered:
        if merged and item.get("eventId") and merged[-1].get("eventId") == item.get("eventId"):
            merged[-1]["voiceEndSec"] = max(merged[-1]["voiceEndSec"], item["voiceEndSec"])
        else:
            merged.append(dict(item))

    tier_counts = {"short": 0, "standard": 0, "special": 0}
    by_segment = {s["id"]: 0 for s in DAY_SEGMENTS}
    w_1930_2230 = 0
    w_2100_2400 = 0
    w_2230_2400 = 0
    total_voice_sec = 0.0

    for m in merged:
        vs = float(m["voiceStartSec"])
        ve = max(vs, float(m["voiceEndSec"]))
        total_voice_sec += ve - vs
        tier = str(m.get("slotTier") or "short")
        if tier not in tier_counts:
            tier = "short"
        tier_counts[tier] += 1
        local_min = int((vs // 60) % 1440)
        seg = segment_for_minute(local_min)
        by_segment[seg["id"]] += 1
        if 19.5 * 3600 <= vs < 22.5 * 3600:
            w_1930_2230 += 1
        if 21.0 * 3600 <= vs < 24.0 * 3600:
            w_2100_2400 += 1
        if 22.5 * 3600 <= vs < 24.0 * 3600:
            w_2230_2400 += 1

    # Gaps: internal startGap, internal quietGap, plus head/tail quiet gaps
    start_gaps: list[float] = []
    internal_quiet_gaps: list[float] = []
    all_quiet_windows: list[dict[str, Any]] = []

    def _classify_gap_reason(g_start: float, g_end: float, dur: float) -> str:
        if speech_budget_sec <= 0:
            return "speech_budget_zero"
        # Did a single music track span almost the whole gap?
        for mev in music_events:
            ms0 = mev["startSample"] / SAMPLE_RATE_48K
            ms1 = mev["endSample"] / SAMPLE_RATE_48K
            if (ms1 - ms0) > rhythm.max_quiet_gap_day_sec and _interval_overlap_sec(g_start, g_end, ms0, ms1) >= (ms1 - ms0) * 0.8:
                return "single_track_exceeds_max_quiet_gap"
        muted_inside = [
            s for s in rejected_or_muted_slots if g_start <= s["startSec"] <= g_end
        ]
        if muted_inside:
            reasons = sorted({str(s.get("reason") or "music_only") for s in muted_inside})
            return "+".join(reasons)
        return "normal_spacing"

    def _gap_segment_ids(g_start: float, g_end: float) -> list[str]:
        out: list[str] = []
        for s in DAY_SEGMENTS:
            if _interval_overlap_sec(g_start, g_end, s["start_min"] * 60.0, s["end_min"] * 60.0) > 0.0:
                out.append(s["id"])
        return out

    if not merged:
        head_quiet = day_duration_sec
        tail_quiet = day_duration_sec
        all_quiet_windows.append(
            {
                "startSec": 0.0,
                "endSec": day_duration_sec,
                "startLocal": _fmt_hhmmss(0.0),
                "endLocal": _fmt_hhmmss(day_duration_sec),
                "durationSec": round(day_duration_sec, 2),
                "segmentIds": [s["id"] for s in DAY_SEGMENTS],
                "reason": _classify_gap_reason(0.0, day_duration_sec, day_duration_sec),
            }
        )
    else:
        head_quiet = max(0.0, float(merged[0]["voiceStartSec"]))
        tail_quiet = max(0.0, day_duration_sec - float(merged[-1]["voiceEndSec"]))
        all_quiet_windows.append(
            {
                "startSec": 0.0,
                "endSec": float(merged[0]["voiceStartSec"]),
                "startLocal": _fmt_hhmmss(0.0),
                "endLocal": _fmt_hhmmss(merged[0]["voiceStartSec"]),
                "durationSec": round(head_quiet, 2),
                "segmentIds": _gap_segment_ids(0.0, float(merged[0]["voiceStartSec"])),
                "reason": _classify_gap_reason(0.0, float(merged[0]["voiceStartSec"]), head_quiet),
            }
        )
        for i in range(1, len(merged)):
            prev_s = float(merged[i - 1]["voiceStartSec"])
            prev_e = float(merged[i - 1]["voiceEndSec"])
            cur_s = float(merged[i]["voiceStartSec"])
            sg = max(0.0, cur_s - prev_s)
            qg = max(0.0, cur_s - prev_e)
            start_gaps.append(sg)
            internal_quiet_gaps.append(qg)
            all_quiet_windows.append(
                {
                    "startSec": round(prev_e, 2),
                    "endSec": round(cur_s, 2),
                    "startLocal": _fmt_hhmmss(prev_e),
                    "endLocal": _fmt_hhmmss(cur_s),
                    "durationSec": round(qg, 2),
                    "segmentIds": _gap_segment_ids(prev_e, cur_s),
                    "reason": _classify_gap_reason(prev_e, cur_s, qg),
                }
            )
        all_quiet_windows.append(
            {
                "startSec": round(float(merged[-1]["voiceEndSec"]), 2),
                "endSec": round(day_duration_sec, 2),
                "startLocal": _fmt_hhmmss(merged[-1]["voiceEndSec"]),
                "endLocal": _fmt_hhmmss(day_duration_sec),
                "durationSec": round(tail_quiet, 2),
                "segmentIds": _gap_segment_ids(float(merged[-1]["voiceEndSec"]), day_duration_sec),
                "reason": _classify_gap_reason(float(merged[-1]["voiceEndSec"]), day_duration_sec, tail_quiet),
            }
        )

    # Boundary-intersected daytime (05:30-22:30) and late-night (00:00-05:30 & 22:30-24:00) quiet gaps
    day_start_sec = 330 * 60.0
    day_end_sec = 1350 * 60.0
    daytime_max_quiet = 0.0
    late_night_max_quiet = 0.0
    for w in all_quiet_windows:
        gs, ge = float(w["startSec"]), float(w["endSec"])
        d_ov = _interval_overlap_sec(gs, ge, day_start_sec, day_end_sec)
        ln_ov = _interval_overlap_sec(gs, ge, 0.0, day_start_sec) + _interval_overlap_sec(gs, ge, day_end_sec, day_duration_sec)
        daytime_max_quiet = max(daytime_max_quiet, d_ov)
        late_night_max_quiet = max(late_night_max_quiet, ln_ov)

    cross_day_quiet = round(prev_tail_quiet_sec + head_quiet, 2) if prev_tail_quiet_sec is not None else None
    if cross_day_quiet is not None:
        late_night_max_quiet = max(late_night_max_quiet, cross_day_quiet)

    # 30-min fixed windows (48 buckets) and 1-min step rolling 30-min windows (1411 buckets)
    fixed_counts = [0] * 48
    starts_sec = [float(m["voiceStartSec"]) for m in merged]
    for s in starts_sec:
        b = min(47, max(0, int(s // 1800)))
        fixed_counts[b] += 1
    fixed_dist = {
        "zero": sum(1 for c in fixed_counts if c == 0),
        "one": sum(1 for c in fixed_counts if c == 1),
        "two": sum(1 for c in fixed_counts if c == 2),
        "threePlus": sum(1 for c in fixed_counts if c >= 3),
    }

    # Two-pointer 1-min rolling 30-min windows over [0, 1410] minutes
    rolling_counts: list[int] = []
    lo = 0
    hi = 0
    n_s = len(starts_sec)
    for start_m in range(0, 1440 - 30 + 1):
        w0 = start_m * 60.0
        w1 = (start_m + 30) * 60.0
        while lo < n_s and starts_sec[lo] < w0:
            lo += 1
        while hi < n_s and starts_sec[hi] < w1:
            hi += 1
        rolling_counts.append(hi - lo)
    rolling_dist = {
        "min": min(rolling_counts) if rolling_counts else 0,
        "p50": _percentile([float(c) for c in rolling_counts], 0.50),
        "max": max(rolling_counts) if rolling_counts else 0,
        "zeroWindows": sum(1 for c in rolling_counts if c == 0),
    }

    worst5 = sorted(all_quiet_windows, key=lambda x: -x["durationSec"])[:5]

    within_budget = total_voice_sec <= float(speech_budget_sec) + 1e-6
    night_ok = w_2100_2400 >= rhythm.night_21_24_min_slots
    late_ok = w_2230_2400 >= rhythm.late_2230_24_min_slots
    day_gap_ok = daytime_max_quiet <= float(rhythm.max_quiet_gap_day_sec) + 1e-6
    ln_gap_ok = late_night_max_quiet <= float(rhythm.max_quiet_gap_late_night_sec) + 1e-6
    cross_ok = (cross_day_quiet is None) or (cross_day_quiet <= float(rhythm.max_quiet_gap_late_night_sec) + 1e-6)

    failure_reasons: list[str] = []
    if speech_budget_sec <= 0:
        failure_reasons.append("speech_budget_zero")
    if not within_budget:
        failure_reasons.append(f"voice_budget_exceeded:{round(total_voice_sec, 1)}s>{speech_budget_sec}s")
    if not night_ok:
        failure_reasons.append(f"night_21_24_below_target:{w_2100_2400}<{rhythm.night_21_24_min_slots}")
    if not late_ok:
        failure_reasons.append(f"late_2230_24_below_target:{w_2230_2400}<{rhythm.late_2230_24_min_slots}")
    if not day_gap_ok:
        failure_reasons.append(f"daytime_quiet_gap_exceeded:{round(daytime_max_quiet / 60.0, 2)}m>{rhythm.max_quiet_gap_day_sec / 60.0:.1f}m")
    if not ln_gap_ok:
        failure_reasons.append(f"late_night_quiet_gap_exceeded:{round(late_night_max_quiet / 60.0, 2)}m>{rhythm.max_quiet_gap_late_night_sec / 60.0:.1f}m")
    if not cross_ok:
        failure_reasons.append(f"cross_day_quiet_gap_exceeded:{round((cross_day_quiet or 0.0) / 60.0, 2)}m>{rhythm.max_quiet_gap_late_night_sec / 60.0:.1f}m")

    all_quiet_values = [w["durationSec"] for w in all_quiet_windows]
    return {
        "stage": stage_name,
        "spokenCount": len(merged),
        "tierCounts": tier_counts,
        "totalVoiceSec": round(total_voice_sec, 2),
        "speechBudgetSec": speech_budget_sec,
        "bySegment": by_segment,
        "windowCounts": {
            "19:30-22:30": w_1930_2230,
            "21:00-24:00": w_2100_2400,
            "22:30-24:00": w_2230_2400,
        },
        "startGapSec": {
            "p50": _percentile(start_gaps, 0.50),
            "p95": _percentile(start_gaps, 0.95),
            "max": round(max(start_gaps), 2) if start_gaps else None,
        },
        "quietGapSec": {
            "p50": _percentile(internal_quiet_gaps, 0.50),
            "p95": _percentile(internal_quiet_gaps, 0.95),
            "max": round(max(all_quiet_values), 2) if all_quiet_values else None,
            "internalMax": round(max(internal_quiet_gaps), 2) if internal_quiet_gaps else None,
        },
        "headQuietGapSec": round(head_quiet, 2),
        "tailQuietGapSec": round(tail_quiet, 2),
        "crossDayQuietGapSec": cross_day_quiet,
        "daytimeMaxQuietGapSec": round(daytime_max_quiet, 2),
        "lateNightMaxQuietGapSec": round(late_night_max_quiet, 2),
        "fixed30mDistribution": fixed_dist,
        "rolling30mDistribution": rolling_dist,
        "worst5QuietGaps": worst5,
        "checks": {
            "withinBudget": within_budget,
            "night21_24Ok": night_ok,
            "late2230_24Ok": late_ok,
            "daytimeQuietGapOk": day_gap_ok,
            "lateNightQuietGapOk": ln_gap_ok,
            "crossDayQuietGapOk": cross_ok,
            "passed": (
                speech_budget_sec > 0
                and within_budget
                and night_ok
                and late_ok
                and day_gap_ok
                and ln_gap_ok
                and cross_ok
            ),
            "failureReasons": failure_reasons,
        },
    }


def analyze_schedule_rhythm(
    db_path: Path,
    service_date: str,
    revision: str = "r001",
    *,
    prev_service_date: str | None = None,
    prev_revision: str = "r001",
    manifest: dict[str, Any] | None = None,
    rhythm_config: RhythmConfig | None = None,
) -> dict[str, Any]:
    """
    B3 Rhythm & Host-Presence Analyzer.
    Reports candidate / scripted / voiced / rendered as 4 strictly separate columns (never substituting one for another).
    """
    init_db(db_path)
    rhythm = rhythm_config or RhythmConfig()

    prev_tails: dict[str, float | None] = {"candidate": None, "scripted": None, "voiced": None, "rendered": None}
    if prev_service_date:
        prev_rep = analyze_schedule_rhythm(
            db_path,
            prev_service_date,
            prev_revision,
            rhythm_config=rhythm,
        )
        for st_name in ("candidate", "scripted", "voiced"):
            st = prev_rep["stages"].get(st_name)
            if st is not None:
                prev_tails[st_name] = st["tailQuietGapSec"]

    with db_session(db_path) as conn:
        plan = conn.execute(
            "SELECT * FROM day_plans WHERE service_date = ? AND revision = ?",
            (service_date, revision),
        ).fetchone()
        if not plan:
            raise ValueError(f"Plan {service_date}/{revision} not found")

        day_duration_sec = int(plan["total_duration_samples_48k"] or (86400 * SAMPLE_RATE_48K)) / SAMPLE_RATE_48K
        speech_budget_sec = int(plan["speech_budget_sec"] or 0)

        ev_rows = conn.execute(
            """
            SELECT event_id, seq, kind, daypart, start_sample, end_sample, budget_json, direction_json, is_special
            FROM plan_events
            WHERE service_date = ? AND revision = ?
            ORDER BY seq ASC
            """,
            (service_date, revision),
        ).fetchall()

        line_rows = conn.execute(
            """
            SELECT pl.event_id, pl.seq, pl.duration_ms, pl.pause_after_ms, pl.take_id,
                   pl.publishable, pl.status AS line_status
            FROM plan_lines pl
            WHERE pl.service_date = ? AND pl.revision = ?
            ORDER BY pl.event_id, pl.seq ASC
            """,
            (service_date, revision),
        ).fetchall()

    lines_by_ev: dict[str, list[dict[str, Any]]] = {}
    for lr in line_rows:
        lines_by_ev.setdefault(str(lr["event_id"]), []).append(dict(lr))

    music_events: list[dict[str, Any]] = []
    candidate_intervals: list[dict[str, Any]] = []
    scripted_intervals: list[dict[str, Any]] = []
    voiced_intervals: list[dict[str, Any]] = []
    muted_or_failed: list[dict[str, Any]] = []

    for r in ev_rows:
        kind = str(r["kind"])
        s0 = int(r["start_sample"])
        s1 = int(r["end_sample"])
        if kind == "M":
            music_events.append({"eventId": r["event_id"], "startSample": s0, "endSample": s1})
            continue
        if kind not in ("L", "P"):
            continue

        budget = json.loads(r["budget_json"] or "{}")
        direction = json.loads(r["direction_json"] or "{}")
        tier = str(budget.get("slotTier") or ("special" if int(r["is_special"] or 0) else "standard"))
        vs = s0 / SAMPLE_RATE_48K
        ve = s1 / SAMPLE_RATE_48K
        ev_id = str(r["event_id"])
        candidate_intervals.append({"eventId": ev_id, "voiceStartSec": vs, "voiceEndSec": ve, "slotTier": tier})

        decision = direction.get("decision")
        ev_lines = lines_by_ev.get(ev_id, [])
        if decision == "speak" and ev_lines:
            # Estimate scripted duration from line durations if present, else planned slot duration
            line_dur_ms = sum(int(l.get("duration_ms") or 0) + int(l.get("pause_after_ms") or 0) for l in ev_lines)
            s_end = vs + (line_dur_ms / 1000.0) if line_dur_ms > 0 else ve
            scripted_intervals.append({"eventId": ev_id, "voiceStartSec": vs, "voiceEndSec": s_end, "slotTier": tier})

            all_voiced = all(
                bool(l.get("take_id")) and l.get("line_status") in ("voiced", "approved", "rendered")
                for l in ev_lines
            )
            if all_voiced:
                v_dur_ms = sum(
                    int(l.get("duration_ms") or 0) + int(l.get("pause_after_ms") or 0)
                    for l in ev_lines
                )
                v_end = vs + (v_dur_ms / 1000.0) if v_dur_ms > 0 else s_end
                voiced_intervals.append({"eventId": ev_id, "voiceStartSec": vs, "voiceEndSec": v_end, "slotTier": tier})
        else:
            if (
                direction.get("validationFailed")
                or direction.get("degradedFallback")
                or direction.get("validationErrors")
                or decision == "invalid"
            ):
                reason = "script_invalid"
            elif decision == "music_only":
                reason = "voluntary_music_only"
            elif budget.get("editorialBrief", {}).get("purpose") == "hold":
                reason = "editorial_hold"
            else:
                reason = "unscripted"
            muted_or_failed.append({"eventId": ev_id, "startSec": vs, "reason": reason})

    rendered_stage = None
    if manifest is not None:
        rendered_intervals: list[dict[str, Any]] = []
        for mev in manifest.get("events") or []:
            if mev.get("kind") in ("L", "P") and (mev.get("lines") or mev.get("voiceDurationMs", 0) > 0):
                vs = float(mev.get("startMs", 0)) / 1000.0
                ve = float(mev.get("endMs", mev.get("startMs", 0))) / 1000.0
                if ve > vs:
                    tier = "special" if mev.get("kind") == "P" else ("short" if (ve - vs) <= 14.0 else "standard")
                    rendered_intervals.append(
                        {"eventId": str(mev.get("id") or ""), "voiceStartSec": vs, "voiceEndSec": ve, "slotTier": tier}
                    )
        rendered_stage = _evaluate_spoken_stage(
            stage_name="rendered",
            intervals=rendered_intervals,
            day_duration_sec=day_duration_sec,
            speech_budget_sec=speech_budget_sec,
            rhythm=rhythm,
            music_events=music_events,
            rejected_or_muted_slots=muted_or_failed,
            prev_tail_quiet_sec=prev_tails["rendered"],
        )

    stages = {
        "candidate": _evaluate_spoken_stage(
            stage_name="candidate",
            intervals=candidate_intervals,
            day_duration_sec=day_duration_sec,
            speech_budget_sec=speech_budget_sec,
            rhythm=rhythm,
            music_events=music_events,
            rejected_or_muted_slots=[],
            prev_tail_quiet_sec=prev_tails["candidate"],
        ),
        "scripted": _evaluate_spoken_stage(
            stage_name="scripted",
            intervals=scripted_intervals,
            day_duration_sec=day_duration_sec,
            speech_budget_sec=speech_budget_sec,
            rhythm=rhythm,
            music_events=music_events,
            rejected_or_muted_slots=muted_or_failed,
            prev_tail_quiet_sec=prev_tails["scripted"],
        ),
        "voiced": _evaluate_spoken_stage(
            stage_name="voiced",
            intervals=voiced_intervals,
            day_duration_sec=day_duration_sec,
            speech_budget_sec=speech_budget_sec,
            rhythm=rhythm,
            music_events=music_events,
            rejected_or_muted_slots=muted_or_failed,
            prev_tail_quiet_sec=prev_tails["voiced"],
        ),
        "rendered": rendered_stage,
    }

    return {
        "serviceDate": service_date,
        "revision": revision,
        "dayDurationSec": round(day_duration_sec, 2),
        "speechBudgetSec": speech_budget_sec,
        "stages": stages,
    }


def backfill_quiet_gaps_after_scripting(
    db_path: Path,
    service_date: str,
    revision: str = "r001",
    *,
    max_promotions: int = 8,
    rhythm_config: RhythmConfig | None = None,
) -> dict[str, Any]:
    """
    B2 #6 Bounded 1-round post-script backfill.
    When voluntary `music_only` releases speech budget and leaves a quiet gap exceeding policy targets,
    promotes nearby unselected opportunities (max 1 round, never mutating frozen/published revisions or
    already-voiced slots, and strictly honoring speech_budget_sec).
    """
    init_db(db_path)
    rhythm = rhythm_config or RhythmConfig()

    with db_session(db_path) as conn:
        plan = conn.execute(
            "SELECT * FROM day_plans WHERE service_date = ? AND revision = ?",
            (service_date, revision),
        ).fetchone()
        if not plan:
            raise ValueError(f"Plan {service_date}/{revision} not found")
        if plan["status"] in ("frozen", "published", "voiced", "mixed"):
            raise RevisionImmutableError(
                f"Cannot backfill non-mutable plan {service_date}/{revision} (status={plan['status']}); create a new revision"
            )

        summary = json.loads(plan["summary_json"] or "{}")
        if int(summary.get("backfillRounds") or 0) >= 1:
            return {
                "serviceDate": service_date,
                "revision": revision,
                "promotedEventIds": [],
                "unresolvedWindows": [],
                "skippedReason": "max_backfill_rounds_reached",
            }

        speech_budget_sec = int(plan["speech_budget_sec"] or 0)
        if speech_budget_sec <= 0:
            return {
                "serviceDate": service_date,
                "revision": revision,
                "promotedEventIds": [],
                "unresolvedWindows": [],
                "skippedReason": "speech_budget_zero",
            }

        opportunities: list[dict[str, Any]] = list(summary.get("opportunities") or [])
        ev_rows = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM plan_events WHERE service_date = ? AND revision = ? ORDER BY seq ASC",
                (service_date, revision),
            ).fetchall()
        ]

        # Classify existing L/P slots into spoken / voluntary_music_only / invalid / hold
        account = {"spoken": 0, "voluntary_music_only": 0, "invalid": 0, "hold": 0}
        committed_sec = 0
        spoken_intervals: list[tuple[float, float]] = []
        for ev in ev_rows:
            if ev["kind"] not in ("L", "P"):
                continue
            b = json.loads(ev["budget_json"] or "{}")
            d = json.loads(ev["direction_json"] or "{}")
            dec = d.get("decision")
            dur_s = max(1, (int(ev["end_sample"]) - int(ev["start_sample"])) // SAMPLE_RATE_48K)
            if dec == "speak":
                account["spoken"] += 1
                committed_sec += dur_s
                spoken_intervals.append((ev["start_sample"] / SAMPLE_RATE_48K, ev["end_sample"] / SAMPLE_RATE_48K))
            elif (
                d.get("validationFailed")
                or d.get("degradedFallback")
                or d.get("validationErrors")
                or dec == "invalid"
            ):
                account["invalid"] += 1
            elif b.get("editorialBrief", {}).get("purpose") == "hold":
                account["hold"] += 1
            elif dec == "music_only":
                account["voluntary_music_only"] += 1

        remaining_budget = max(0, speech_budget_sec - committed_sec)
        spoken_intervals.sort()

        # Identify quiet gaps exceeding segment limit
        day_dur_sec = int(plan["total_duration_samples_48k"] or (86400 * SAMPLE_RATE_48K)) / SAMPLE_RATE_48K
        gap_windows: list[tuple[float, float]] = []
        prev_e = 0.0
        for vs, ve in spoken_intervals:
            gap_windows.append((prev_e, vs))
            prev_e = ve
        gap_windows.append((prev_e, day_dur_sec))

        promoted_opps: list[dict[str, Any]] = []
        unresolved: list[dict[str, Any]] = []
        for gs, ge in gap_windows:
            mid_min = int((((gs + ge) * 0.5) // 60) % 1440)
            dp = daypart_for_minute(mid_min)
            limit = float(rhythm.max_quiet_gap_for_daypart(dp))
            if (ge - gs) <= limit:
                continue
            if remaining_budget < rhythm.short_bridge_sec or len(promoted_opps) >= max_promotions:
                unresolved.append(
                    {"startLocal": _fmt_hhmmss(gs), "endLocal": _fmt_hhmmss(ge), "durationSec": round(ge - gs, 1), "reason": "budget_or_round_cap"}
                )
                continue
            # Find unselected opportunity nearest midpoint inside (gs + 180, ge - 180)
            mid = (gs + ge) * 0.5
            cands = [
                o
                for o in opportunities
                if not o.get("selected")
                and o.get("blockReason") not in ("budget_zero", "day_end_boundary")
                and (gs + 120.0) <= (o["plannedSample"] / SAMPLE_RATE_48K) <= (ge - 120.0)
            ]
            if not cands:
                unresolved.append(
                    {"startLocal": _fmt_hhmmss(gs), "endLocal": _fmt_hhmmss(ge), "durationSec": round(ge - gs, 1), "reason": "no_unoccupied_opportunity"}
                )
                continue
            best = min(cands, key=lambda o: abs((o["plannedSample"] / SAMPLE_RATE_48K) - mid))
            best["selected"] = True
            best["slotTier"] = "short"
            best["blockReason"] = None
            best["promotedByBackfill"] = True
            promoted_opps.append(best)
            remaining_budget -= rhythm.short_bridge_sec

        promoted_ids: list[str] = []
        if promoted_opps:
            max_seq = max((int(e["seq"]) for e in ev_rows), default=0)
            dur_samples = rhythm.short_bridge_sec * SAMPLE_RATE_48K
            for idx_p, opp in enumerate(promoted_opps, start=1):
                ev_id = f"D{service_date.replace('-', '')}-{revision}-BF{idx_p:03d}"
                opp["eventId"] = ev_id
                start_s = int(opp["plannedSample"])
                local_min = int(((start_s // SAMPLE_RATE_48K) // 60) % 1440)
                hh, mm = divmod(local_min, 60)
                dp = daypart_for_minute(local_min)
                seg = segment_for_minute(local_min)
                rules = DAYPART_SPEECH_RULES[dp]
                # Insert with a fractional-ordering re-sequence below
                ev_rows.append(
                    {
                        "event_id": ev_id,
                        "service_date": service_date,
                        "revision": revision,
                        "seq": max_seq + idx_p,
                        "kind": "L",
                        "daypart": dp,
                        "title": f"{rules['label']} · 补位短串",
                        "subtitle": "补位短串",
                        "track_id": None,
                        "start_sample": start_s,
                        "end_sample": start_s + dur_samples,
                        "overlap_intro_ms": 0,
                        "teaser": None,
                        "budget_json": json.dumps(
                            {
                                "plannedLocalTime": f"{hh:02d}:{mm:02d}",
                                "localMinute": local_min,
                                "daypart": dp,
                                "segmentId": seg["id"],
                                "slotTier": "short",
                                "purpose": "bridge",
                                "gapId": opp["gapId"],
                                "eligibleModes": list(opp.get("eligibleModes") or ["dry", "bed"]),
                                "safeIntroMs": (int(opp.get("safeHeadSamples") or 0) * 1000) // SAMPLE_RATE_48K,
                                "safeOutroMs": (int(opp.get("safeTailSamples") or 0) * 1000) // SAMPLE_RATE_48K,
                                "hardAnchor": False,
                                "greetingAllowed": False,
                                "exactTimeAllowed": False,
                                "toleranceMs": 300_000,
                                "maxHan": rhythm.short_max_han,
                                "maxLines": rhythm.short_max_lines,
                                "targetSpeechMs": rhythm.short_bridge_sec * 1000,
                                "promotedByBackfill": True,
                            },
                            ensure_ascii=False,
                        ),
                        "direction_json": json.dumps({"slotTier": "short", "gapId": opp["gapId"], "promotedByBackfill": True}, ensure_ascii=False),
                        "is_special": 0,
                    }
                )
                promoted_ids.append(ev_id)

            # Re-sort chronologically and update seq cleanly without disturbing existing event_ids/plan_lines
            ev_rows.sort(key=lambda e: (int(e["start_sample"]), 0 if e["kind"] in ("L", "P") else 1, str(e["event_id"])))
            # Assign temporary high seqs to avoid UNIQUE(service_date, revision, seq) collisions
            for i, ev in enumerate(ev_rows):
                if ev["event_id"] in promoted_ids:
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
                            100_000 + i,
                            ev["kind"],
                            ev["daypart"],
                            ev["title"],
                            ev["subtitle"],
                            ev["track_id"],
                            ev["start_sample"],
                            ev["end_sample"],
                            ev["overlap_intro_ms"],
                            ev["teaser"],
                            ev["budget_json"],
                            ev["direction_json"],
                            ev["is_special"],
                        ),
                    )
                else:
                    conn.execute(
                        "UPDATE plan_events SET seq = ? WHERE event_id = ?",
                        (100_000 + i, ev["event_id"]),
                    )
            for i, ev in enumerate(ev_rows, start=1):
                conn.execute("UPDATE plan_events SET seq = ? WHERE event_id = ?", (i, ev["event_id"]))

        summary["opportunities"] = opportunities
        summary["backfillRounds"] = int(summary.get("backfillRounds") or 0) + 1
        summary["backfillReport"] = {
            "accounting": account,
            "promotedEventIds": promoted_ids,
            "unresolvedWindows": unresolved,
        }
        conn.execute(
            "UPDATE day_plans SET summary_json = ?, updated_at = ? WHERE service_date = ? AND revision = ?",
            (json.dumps(summary, ensure_ascii=False), datetime.now(timezone.utc).isoformat(), service_date, revision),
        )

    return {
        "serviceDate": service_date,
        "revision": revision,
        "accounting": account,
        "promotedEventIds": promoted_ids,
        "unresolvedWindows": unresolved,
    }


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
