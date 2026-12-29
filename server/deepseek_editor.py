from __future__ import annotations

import hashlib
import json
import os
import random
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import httpx

from .db import db_session, init_db

PROMPTS_DIR = Path(__file__).resolve().parent / "prompts"
SYSTEM_PROMPT_V1_PATH = PROMPTS_DIR / "system_v1.txt"

ALLOWED_SLOT_KEYS = {"slotId", "decision", "trackId", "teaser", "lines", "direction", "factIds", "memory"}
ALLOWED_LINE_KEYS = {"displayText", "ttsText"}
BANNED_CLICHES = ("各位听众大家好", "接下来让我们", "亲爱的听众朋友", "欢迎收听本台直播")
STAGE_DIRECTION_RE = re.compile(r"[\[\]〔〕【】]|（[^）]{1,12}）|\(\d+[:：]\d+\)")
TIMESTAMP_RE = re.compile(r"\b\d{1,2}:\d{2}(:\d{2})?\b")


def compute_script_hash(tts_text: str) -> str:
    return hashlib.sha256(tts_text.strip().encode("utf-8")).hexdigest()[:24]


def _count_han_and_chars(text: str) -> int:
    return len(re.sub(r"\s+", "", text))


def load_system_prompt_v1() -> str:
    return SYSTEM_PROMPT_V1_PATH.read_text(encoding="utf-8").strip()


@dataclass
class DeepSeekConfig:
    provider: str = "fixture"  # 'fixture' (default) | 'deepseek'
    base_url: str = "https://api.deepseek.com"
    model: str = "deepseek-flash"
    api_key: str | None = None
    timeout_sec: float = 45.0
    max_retries: int = 3


def load_deepseek_config() -> DeepSeekConfig:
    provider = os.environ.get("DEEPSEEK_PROVIDER", "fixture").strip().lower()
    base_url = os.environ.get("DEEPSEEK_BASE_URL", "https://api.deepseek.com").rstrip("/")
    model = os.environ.get("DEEPSEEK_MODEL", "deepseek-flash").strip()
    api_key = os.environ.get("DEEPSEEK_API_KEY")
    key_file = os.environ.get("DEEPSEEK_API_KEY_FILE")
    if not api_key and key_file and Path(key_file).is_file():
        api_key = Path(key_file).read_text(encoding="utf-8").strip()
    return DeepSeekConfig(
        provider=provider,
        base_url=base_url,
        model=model,
        api_key=api_key,
    )


def validate_slot_output(
    slot_out: Any,
    spec: dict[str, Any],
) -> list[str]:
    """Programmatic hard validation of a single model slot output."""
    errors: list[str] = []
    if not isinstance(slot_out, dict):
        return ["slot output must be a JSON object"]

    extra_keys = set(slot_out.keys()) - ALLOWED_SLOT_KEYS
    if extra_keys:
        errors.append(f"unexpected keys: {sorted(extra_keys)}")

    if slot_out.get("slotId") != spec["slotId"]:
        errors.append(f"slotId mismatch: got {slot_out.get('slotId')}, expected {spec['slotId']}")

    decision = slot_out.get("decision")
    if decision not in ("speak", "music_only"):
        errors.append(f"invalid decision: {decision}")
        return errors

    valid_track_ids = {
        t["id"]
        for t in (spec.get("prevTrack"), spec.get("nextTrack"))
        if isinstance(t, dict) and t.get("id")
    }
    track_id = slot_out.get("trackId")
    if track_id is not None and valid_track_ids and track_id not in valid_track_ids:
        errors.append(f"hallucinated trackId: {track_id} not in {sorted(valid_track_ids)}")

    allowed_facts = set(spec.get("allowedFactIds") or [])
    fact_ids = slot_out.get("factIds", [])
    if not isinstance(fact_ids, list) or any(f not in allowed_facts for f in fact_ids):
        errors.append(f"invalid factIds: {fact_ids} not subset of {sorted(allowed_facts)}")

    lines = slot_out.get("lines")
    if not isinstance(lines, list):
        errors.append("lines must be a list")
        return errors

    if decision == "music_only":
        if len(lines) != 0:
            errors.append("music_only decision must have empty lines")
        return errors

    if len(lines) == 0:
        errors.append("speak decision requires at least 1 line")
    if len(lines) > int(spec["maxLines"]):
        errors.append(f"line count {len(lines)} exceeds maxLines {spec['maxLines']}")

    total_chars = 0
    for idx, line in enumerate(lines):
        if not isinstance(line, dict):
            errors.append(f"line[{idx}] must be an object")
            continue
        extra_l = set(line.keys()) - ALLOWED_LINE_KEYS
        if extra_l:
            errors.append(f"line[{idx}] unexpected keys: {sorted(extra_l)}")
        display_text = str(line.get("displayText") or "").strip()
        tts_text = str(line.get("ttsText") or "").strip()
        if not display_text or not tts_text:
            errors.append(f"line[{idx}] empty displayText or ttsText")
            continue
        if "|" in tts_text or "\n" in tts_text:
            errors.append(f"line[{idx}] ttsText contains illegal pipe or newline")
        if STAGE_DIRECTION_RE.search(tts_text):
            errors.append(f"line[{idx}] ttsText contains stage direction or brackets")
        if TIMESTAMP_RE.search(tts_text):
            errors.append(f"line[{idx}] ttsText contains raw clock timestamp")
        for cliché in BANNED_CLICHES:
            if cliché in display_text or cliché in tts_text:
                errors.append(f"line[{idx}] contains prohibited cliche: {cliché}")
        total_chars += _count_han_and_chars(display_text)

    if total_chars > int(spec["maxHan"]):
        errors.append(f"total chars {total_chars} exceeds maxHan {spec['maxHan']}")

    return errors


def validate_batch_response(
    raw_content: str,
    slot_specs: list[dict[str, Any]],
) -> tuple[dict[str, dict[str, Any]], dict[str, list[str]]]:
    """
    Validate raw JSON response against exact slot set.
    Returns (valid_slots_by_id, errors_by_slot_id).
    """
    spec_map = {s["slotId"]: s for s in slot_specs}
    if not raw_content or not raw_content.strip():
        return {}, {sid: ["blank model content"] for sid in spec_map}

    try:
        parsed = json.loads(raw_content)
    except json.JSONDecodeError as exc:
        return {}, {sid: [f"invalid JSON: {exc}"] for sid in spec_map}

    if not isinstance(parsed, dict) or not isinstance(parsed.get("slots"), list):
        return {}, {sid: ["root JSON must contain 'slots' array"] for sid in spec_map}

    valid: dict[str, dict[str, Any]] = {}
    errors: dict[str, list[str]] = {}
    seen: set[str] = set()

    for slot_out in parsed["slots"]:
        sid = slot_out.get("slotId") if isinstance(slot_out, dict) else None
        if sid not in spec_map:
            errors[str(sid or "_unknown")] = [f"hallucinated slotId: {sid}"]
            continue
        if sid in seen:
            errors[sid] = ["duplicate slotId"]
            continue
        seen.add(sid)
        slot_errs = validate_slot_output(slot_out, spec_map[sid])
        if slot_errs:
            errors[sid] = slot_errs
        else:
            valid[sid] = slot_out

    for sid in spec_map:
        if sid not in seen:
            errors[sid] = ["missing slotId in response"]

    return valid, errors


def fixture_provider_call(
    _system_prompt: str,
    user_payload: dict[str, Any],
    _retry_feedback: dict[str, list[str]] | None = None,
) -> tuple[str, str]:
    """Deterministic zero-key fixture provider for offline tests and NAS dry-runs."""
    slots_out = []
    for idx, spec in enumerate(user_payload["slots"]):
        next_track = spec.get("nextTrack") or {}
        prev_track = spec.get("prevTrack") or {}
        track_id = next_track.get("id") or prev_track.get("id")
        title = next_track.get("title") or prev_track.get("title") or "下一段音乐"
        dp = user_payload.get("daypart", "night")
        if dp == "overnight" and idx % 2 == 1:
            slots_out.append(
                {
                    "slotId": spec["slotId"],
                    "decision": "music_only",
                    "trackId": track_id,
                    "teaser": "炉火轻响，留给音乐。",
                    "lines": [],
                    "direction": {"transition": "clean"},
                    "factIds": [],
                    "memory": "",
                }
            )
        else:
            line1 = f"刚才把尺子放回抽屉，顺手校了一下唱机转速。"
            line2 = f"接着听《{title}》，中间留一点空气。"
            slots_out.append(
                {
                    "slotId": spec["slotId"],
                    "decision": "speak",
                    "trackId": track_id,
                    "teaser": f"整理桌面间隙，接着听《{title}》。",
                    "lines": [
                        {"displayText": line1, "ttsText": line1},
                        {"displayText": line2, "ttsText": line2},
                    ],
                    "direction": {
                        "transition": "under_last_line" if spec.get("safeIntroMs", 0) >= 2000 else "clean"
                    },
                    "factIds": [],
                    "memory": f"校对唱机后接入《{title}》",
                }
            )
    return json.dumps({"slots": slots_out}, ensure_ascii=False), "stop"


def deepseek_http_call(
    cfg: DeepSeekConfig,
    system_prompt: str,
    user_payload: dict[str, Any],
    retry_feedback: dict[str, list[str]] | None = None,
) -> tuple[str, str]:
    """
    Real DeepSeek API client (only invoked when DEEPSEEK_PROVIDER=deepseek and key is configured).
    Follows https://api-docs.deepseek.com/zh-cn/guides/json_mode with thinking disabled,
    bounded jittered backoff on 429/5xx honoring Retry-After, and hard stop on 401/402.
    """
    if not cfg.api_key:
        raise RuntimeError("DEEPSEEK_API_KEY is not configured")

    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": json.dumps(user_payload, ensure_ascii=False)},
    ]
    if retry_feedback:
        messages.append(
            {
                "role": "user",
                "content": "上次输出未通过结构校验，请仅修正以下错误并重新输出合法 JSON："
                + json.dumps(retry_feedback, ensure_ascii=False),
            }
        )

    body = {
        "model": cfg.model,
        "messages": messages,
        "stream": False,
        "thinking": {"type": "disabled"},
        "response_format": {"type": "json_object"},
        "max_tokens": min(4096, 420 * max(1, len(user_payload.get("slots", [])))),
    }

    url = f"{cfg.base_url}/chat/completions"
    headers = {
        "Authorization": f"Bearer {cfg.api_key}",
        "Content-Type": "application/json",
    }

    for attempt in range(cfg.max_retries):
        try:
            with httpx.Client(timeout=httpx.Timeout(10.0, read=cfg.timeout_sec)) as client:
                resp = client.post(url, headers=headers, json=body)
        except httpx.HTTPError as exc:
            if attempt + 1 >= cfg.max_retries:
                raise RuntimeError(f"DeepSeek network error: {exc}") from exc
            time.sleep((2**attempt) + random.uniform(0.1, 0.5))
            continue

        if resp.status_code in (401, 402):
            raise RuntimeError(f"DeepSeek auth/balance failure (HTTP {resp.status_code}) — stopping immediately")
        if resp.status_code in (429, 500, 502, 503, 504):
            if attempt + 1 >= cfg.max_retries:
                raise RuntimeError(f"DeepSeek transient failure HTTP {resp.status_code}")
            retry_after = resp.headers.get("Retry-After")
            wait_s = float(retry_after) if retry_after and retry_after.isdigit() else (2**attempt) + random.uniform(0.2, 0.8)
            time.sleep(min(wait_s, 15.0))
            continue
        if resp.status_code >= 400:
            raise RuntimeError(f"DeepSeek HTTP {resp.status_code}: {resp.text[:200]}")

        data = resp.json()
        choice = (data.get("choices") or [{}])[0]
        content = (choice.get("message") or {}).get("content") or ""
        finish_reason = choice.get("finish_reason") or "stop"
        return content, finish_reason

    raise RuntimeError("DeepSeek exhausted retries")


ProviderCallable = Callable[[str, dict[str, Any], dict[str, list[str]] | None], tuple[str, str]]


@dataclass
class ScriptGenerationReport:
    service_date: str
    revision: str
    provider: str
    total_slots: int
    spoken_slots: int
    degraded_to_music_only: int
    total_lines: int
    retried_slots: int


def generate_scripts_for_day_plan(
    db_path: Path,
    service_date: str,
    revision: str,
    provider_fn: ProviderCallable | None = None,
    batch_size: int = 6,
) -> ScriptGenerationReport:
    """
    Generate & validate radio scripts for all speech events (L/P) in a frozen day_plan.
    - Default provider is 'fixture' (zero API calls).
    - Schema failures retry ONLY the failed slots once with concrete error feedback;
      persistent failures degrade cleanly to 'music_only'.
    """
    init_db(db_path)
    cfg = load_deepseek_config()
    system_prompt = load_system_prompt_v1()

    if provider_fn is None:
        if cfg.provider == "deepseek":
            provider_fn = lambda sp, up, fb: deepseek_http_call(cfg, sp, up, fb)
        else:
            provider_fn = fixture_provider_call

    with db_session(db_path) as conn:
        plan = conn.execute(
            "SELECT * FROM day_plans WHERE service_date = ? AND revision = ?",
            (service_date, revision),
        ).fetchone()
        if not plan:
            raise ValueError(f"DayPlan {service_date}/{revision} not found")

        events = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM plan_events WHERE service_date = ? AND revision = ? ORDER BY seq ASC",
                (service_date, revision),
            ).fetchall()
        ]
        tracks_by_id = {
            r["id"]: dict(r)
            for r in conn.execute("SELECT id, title, artist, intro_safe_ms FROM tracks").fetchall()
        }
        facts = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM calendar_facts WHERE date_start <= ? AND date_end >= ? AND spoiler_level = 'safe'",
                (service_date, service_date),
            ).fetchall()
        ]
        allowed_fact_ids = [f["id"] for f in facts]

        # Build slot specs strictly from frozen plan + neighbor tracks (minimal fields only)
        slot_specs: list[dict[str, Any]] = []
        for idx, ev in enumerate(events):
            if ev["kind"] not in ("L", "P"):
                continue
            prev_m = next((events[j] for j in range(idx - 1, -1, -1) if events[j]["kind"] == "M"), None)
            next_m = next((events[j] for j in range(idx + 1, len(events)) if events[j]["kind"] == "M"), None)
            prev_t = tracks_by_id.get(prev_m["track_id"]) if prev_m and prev_m["track_id"] else None
            next_t = tracks_by_id.get(next_m["track_id"]) if next_m and next_m["track_id"] else None
            direction = json.loads(ev["direction_json"] or "{}")

            slot_specs.append(
                {
                    "slotId": ev["event_id"],
                    "daypart": ev["daypart"],
                    "prevTrack": (
                        {"id": prev_t["id"], "title": prev_t["title"], "artist": prev_t["artist"]}
                        if prev_t
                        else None
                    ),
                    "nextTrack": (
                        {"id": next_t["id"], "title": next_t["title"], "artist": next_t["artist"]}
                        if next_t
                        else None
                    ),
                    "safeIntroMs": int(next_t["intro_safe_ms"]) if next_t else 0,
                    "maxHan": int(direction.get("maxHan", 110)),
                    "maxLines": int(direction.get("maxLines", 5)),
                    "targetSpeechMs": int(direction.get("targetSpeechMs", 24_000)),
                    "allowedFactIds": allowed_fact_ids,
                }
            )

        spoken_slots = 0
        degraded = 0
        retried_slots = 0
        total_lines = 0
        previous_summary = ""
        memories: list[str] = []

        # Process in small batches (splits batch automatically if finish_reason == 'length')
        queue: list[list[dict[str, Any]]] = [
            slot_specs[i : i + batch_size] for i in range(0, len(slot_specs), batch_size)
        ]

        resolved: dict[str, dict[str, Any]] = {}
        while queue:
            batch = queue.pop(0)
            if not batch:
                continue
            payload = {
                "serviceDate": service_date,
                "timezone": plan["timezone"],
                "daypart": batch[0]["daypart"],
                "holidayFacts": [f for f in facts if f["category"] == "holiday"],
                "loreFacts": [f for f in facts if f["category"] == "lore"],
                "musicFacts": [f for f in facts if f["category"] == "music"],
                "previousSummary": previous_summary,
                "avoidOpenings": [],
                "slots": batch,
            }

            raw, finish_reason = provider_fn(system_prompt, payload, None)
            if finish_reason == "length" and len(batch) > 1:
                mid = len(batch) // 2
                queue.insert(0, batch[mid:])
                queue.insert(0, batch[:mid])
                continue

            valid_map, err_map = validate_batch_response(raw, batch)
            resolved.update(valid_map)

            # Retry ONLY failed slots once with concrete error feedback
            failed_specs = [s for s in batch if s["slotId"] not in valid_map]
            if failed_specs:
                retried_slots += len(failed_specs)
                retry_payload = {**payload, "slots": failed_specs}
                raw2, _ = provider_fn(system_prompt, retry_payload, err_map)
                valid_map2, _ = validate_batch_response(raw2, failed_specs)
                resolved.update(valid_map2)

                # Persistent failures degrade cleanly to music_only
                for s in failed_specs:
                    if s["slotId"] not in resolved:
                        degraded += 1
                        resolved[s["slotId"]] = {
                            "slotId": s["slotId"],
                            "decision": "music_only",
                            "trackId": (s.get("nextTrack") or {}).get("id"),
                            "teaser": "留白给音乐。",
                            "lines": [],
                            "direction": {"transition": "clean", "degradedFallback": True},
                            "factIds": [],
                            "memory": "",
                        }

            for s in batch:
                mem = resolved[s["slotId"]].get("memory")
                if mem:
                    memories.append(str(mem))
            previous_summary = "；".join(memories[-4:])

        # Persist validated events & lines
        conn.execute(
            "DELETE FROM plan_lines WHERE service_date = ? AND revision = ?",
            (service_date, revision),
        )

        for spec in slot_specs:
            sid = spec["slotId"]
            out = resolved[sid]
            lines = out.get("lines") or []
            if out["decision"] == "speak" and lines:
                spoken_slots += 1
            conn.execute(
                """
                UPDATE plan_events
                SET teaser = ?, direction_json = ?, memory_note = ?, fact_ids_json = ?
                WHERE event_id = ?
                """,
                (
                    out.get("teaser"),
                    json.dumps(out.get("direction") or {}, ensure_ascii=False),
                    out.get("memory") or "",
                    json.dumps(out.get("factIds") or [], ensure_ascii=False),
                    sid,
                ),
            )
            for l_idx, line in enumerate(lines, start=1):
                line_id = f"{sid}-L{l_idx:02d}"
                d_txt = str(line["displayText"]).strip()
                t_txt = str(line["ttsText"]).strip()
                s_hash = compute_script_hash(t_txt)
                conn.execute(
                    """
                    INSERT INTO plan_lines (
                        line_id, service_date, revision, event_id, seq,
                        display_text, tts_text, script_hash, status
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending_voice')
                    """,
                    (line_id, service_date, revision, sid, l_idx, d_txt, t_txt, s_hash),
                )
                total_lines += 1

        now_iso = datetime.now(timezone.utc).isoformat()
        conn.execute(
            "UPDATE day_plans SET status = 'scripted', updated_at = ? WHERE service_date = ? AND revision = ?",
            (now_iso, service_date, revision),
        )

    return ScriptGenerationReport(
        service_date=service_date,
        revision=revision,
        provider=cfg.provider,
        total_slots=len(slot_specs),
        spoken_slots=spoken_slots,
        degraded_to_music_only=degraded,
        total_lines=total_lines,
        retried_slots=retried_slots,
    )


def rewrite_single_line(
    db_path: Path,
    line_id: str,
    new_display_text: str,
    new_tts_text: str | None = None,
) -> dict[str, Any]:
    """
    Manual single-line script edit: recomputes script_hash and invalidates ONLY this line's
    voice take (take_id=NULL, status='pending_voice'), leaving every other line's take intact!
    """
    init_db(db_path)
    display_clean = new_display_text.strip()
    tts_clean = (new_tts_text or new_display_text).strip()
    if not display_clean or not tts_clean or "|" in tts_clean or "\n" in tts_clean:
        raise ValueError("Invalid line text (empty or contains '|' or newline)")

    new_hash = compute_script_hash(tts_clean)
    with db_session(db_path) as conn:
        row = conn.execute("SELECT * FROM plan_lines WHERE line_id = ?", (line_id,)).fetchone()
        if not row:
            raise ValueError(f"Line {line_id} not found")
        changed = row["script_hash"] != new_hash
        conn.execute(
            """
            UPDATE plan_lines
            SET display_text = ?,
                tts_text = ?,
                script_hash = ?,
                take_id = CASE WHEN ? THEN NULL ELSE take_id END,
                duration_ms = CASE WHEN ? THEN NULL ELSE duration_ms END,
                publishable = CASE WHEN ? THEN 0 ELSE publishable END,
                status = CASE WHEN ? THEN 'pending_voice' ELSE status END
            WHERE line_id = ?
            """,
            (display_clean, tts_clean, new_hash, changed, changed, changed, changed, line_id),
        )
        if changed:
            conn.execute(
                "UPDATE day_plans SET status = 'awaiting_voice', updated_at = ? WHERE service_date = ? AND revision = ?",
                (datetime.now(timezone.utc).isoformat(), row["service_date"], row["revision"]),
            )
    return {
        "lineId": line_id,
        "scriptHash": new_hash,
        "invalidatedTake": changed,
    }
