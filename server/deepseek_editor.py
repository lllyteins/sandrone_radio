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
from .scheduler import SAMPLE_RATE_48K, daypart_for_minute, segment_for_minute

PROMPTS_DIR = Path(__file__).resolve().parent / "prompts"
SYSTEM_PROMPT_V1_PATH = PROMPTS_DIR / "system_v1.txt"
SYSTEM_PROMPT_V2_PATH = PROMPTS_DIR / "system_v2.txt"
SYSTEM_PROMPT_V3_PATH = PROMPTS_DIR / "system_v3.txt"
SYSTEM_PROMPT_V4_PATH = PROMPTS_DIR / "system_v4.txt"
PLAN_DAY_PROMPT_V4_PATH = PROMPTS_DIR / "plan_day_v4.txt"
SYSTEM_PROMPT_V5_PATH = PROMPTS_DIR / "system_v5.txt"
PLAN_DAY_PROMPT_V5_PATH = PROMPTS_DIR / "plan_day_v5.txt"

VALIDATOR_VERSION = "v4.2"
PLANNER_VERSION = "plan_day_v4.1"
ALLOWED_ANGLE_PURPOSES = {"daily", "curation", "detail", "bridge", "culture"}
ALLOWED_SHEET_ROOT_KEYS = {"dayFocus", "sections", "thread"}
ALLOWED_SECTION_KEYS = {"sectionId", "angles", "holdReason"}
ALLOWED_ANGLE_KEYS = {"purpose", "reason", "factIds"}
ALLOWED_THREAD_KEYS = {"threadId", "beats"}
ALLOWED_BEAT_KEYS = {"sectionId", "beat", "change", "standaloneFallback"}


class FrozenModelMismatchError(ValueError):
    """Raised when attempting to re-script an already frozen/published revision with a different provider/model."""

ALLOWED_SLOT_KEYS = {
    "slotId",
    "decision",
    "trackId",
    "transition",
    "mixMode",
    "teaser",
    "lines",
    "direction",
    "factIds",
    "memory",
    "requestedOverlapMs",
    "storyThread",
    "memoryDelta",
}
ALLOWED_MIX_MODES = {"dry", "intro", "outro", "bed", "bed_to_intro", "outro_to_intro"}
ALLOWED_LINE_KEYS = {"displayText", "ttsText", "factIds", "pauseAfterMs"}
BANNED_CLICHES = ("各位听众大家好", "接下来让我们", "亲爱的听众朋友", "欢迎收听本台直播")
STAGE_DIRECTION_RE = re.compile(r"[\[\]〔〕【】]|（[^）]{1,12}）|\(\d+[:：]\d+\)")
TIMESTAMP_RE = re.compile(r"\b\d{1,2}:\d{2}(:\d{2})?\b")

DAYPART_ACTIVITY_CONTEXT: dict[str, dict[str, Any]] = {
    "dawn": {
        "activityBefore": "刚烧开第一壶热水，顺手看了一眼窗台温度计",
        "location": "工坊茶水台与窗边",
        "visibleProps": ["茶壶", "温度计", "昨晚留下的唱片"],
        "storyBeat": "清晨开机，声音轻，先让房间醒过来",
    },
    "morning": {
        "activityBefore": "整理昨晚摊在桌上的图纸和铜尺",
        "location": "工坊长桌",
        "visibleProps": ["铜尺", "旧图纸", "苦咖啡杯"],
        "storyBeat": "上午干活间隙，简短开麦",
    },
    "noon": {
        "activityBefore": "刚停下手头的校准，泡了一壶热茶配点心",
        "location": "炉边小茶几",
        "visibleProps": ["茶杯", "点心碟", "装订旧笔记"],
        "storyBeat": "午间歇脚，从刚听过的乐器细节聊开",
    },
    "afternoon": {
        "activityBefore": "从排练厅或材料铺带回一卷新纸和两颗零件",
        "location": "工坊书架旁",
        "visibleProps": ["纸卷", "工具盒", "唱机"],
        "storyBeat": "午后连播间隙的轻闲观察",
    },
    "evening": {
        "activityBefore": "刚从外面工坊和街角钟表铺回来，外套还带着凉气",
        "location": "工坊炉边扶手椅",
        "visibleProps": ["旧笔记", "茶杯与杯碟", "暖炉火光"],
        "storyBeat": "傍晚归来，带进一件刚路过时多看了一眼的细节",
    },
    "night": {
        "activityBefore": "翻看另一头寄来的旧放映带或手边唱片封套",
        "location": "工坊炉边扶手椅",
        "visibleProps": ["放映带盒", "黑胶封套", "瓷杯"],
        "storyBeat": "入夜闲谈，可自然回收傍晚的某一件小事",
    },
    "late_night": {
        "activityBefore": "把桌上的工具收齐，只留一盏暖光和炉火",
        "location": "工坊炉边",
        "visibleProps": ["摊开的笔记", "暖炉余烬", "收音机"],
        "storyBeat": "深夜少说，留白给听众与长曲，不催睡",
    },
}


def compute_script_hash(tts_text: str) -> str:
    return hashlib.sha256(tts_text.strip().encode("utf-8")).hexdigest()[:24]


def _count_han_and_chars(text: str) -> int:
    return len(re.sub(r"\s+", "", text))


def load_system_prompt_v1() -> str:
    return SYSTEM_PROMPT_V1_PATH.read_text(encoding="utf-8").strip()


def load_system_prompt_v2() -> str:
    return SYSTEM_PROMPT_V2_PATH.read_text(encoding="utf-8").strip()


def load_system_prompt_v3() -> str:
    if SYSTEM_PROMPT_V3_PATH.is_file():
        return SYSTEM_PROMPT_V3_PATH.read_text(encoding="utf-8").strip()
    return load_system_prompt_v2()


def load_system_prompt_v4() -> str:
    if SYSTEM_PROMPT_V4_PATH.is_file():
        return SYSTEM_PROMPT_V4_PATH.read_text(encoding="utf-8").strip()
    return load_system_prompt_v3()


def load_plan_day_prompt_v4() -> str:
    if PLAN_DAY_PROMPT_V4_PATH.is_file():
        return PLAN_DAY_PROMPT_V4_PATH.read_text(encoding="utf-8").strip()
    raise FileNotFoundError(f"Missing daily planner prompt: {PLAN_DAY_PROMPT_V4_PATH}")


@dataclass
class DeepSeekConfig:
    provider: str = "fixture"  # 'fixture' (default) | 'deepseek'
    base_url: str = "https://api.deepseek.com"
    model: str = "deepseek-flash"
    api_key: str | None = None
    timeout_sec: float = 45.0
    max_retries: int = 3
    max_batches: int = 80
    max_requests: int = 120
    max_degraded_ratio: float = 0.5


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


def validate_slot_output(slot_out: Any, spec: dict[str, Any]) -> list[str]:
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

    brief = spec.get("editorialBrief") if isinstance(spec.get("editorialBrief"), dict) else None
    if brief is not None and brief.get("purpose") == "hold" and decision != "music_only":
        errors.append("editorialBrief.purpose=hold requires music_only decision")

    transition = slot_out.get("transition")
    if transition is not None and transition not in ("clean", "preannounce", "under_last_line"):
        errors.append(f"invalid transition: {transition}")

    mix_mode = slot_out.get("mixMode")
    if mix_mode is not None and mix_mode not in ALLOWED_MIX_MODES:
        errors.append(f"invalid mixMode: {mix_mode}")

    safe_intro_ms = int(spec.get("safeIntroMs") or 0)
    safe_outro_ms = int(spec.get("safeOutroMs") or 0)
    brief_max_overlap = int(brief.get("maxOverlapMs") or 0) if brief is not None else safe_intro_ms
    brief_max_outro = int(brief.get("maxOutroMs") or safe_outro_ms) if brief is not None else safe_outro_ms
    req_overlap_present = "requestedOverlapMs" in slot_out
    req_overlap = slot_out.get("requestedOverlapMs")

    # D2 Case 3 / D3 #2 strict contract: when editorialBrief is present (or mixMode is set),
    # omitting requestedOverlapMs or passing null on a speak slot is rejected as incomplete!
    if decision == "speak" and (brief is not None or mix_mode is not None):
        if not req_overlap_present or req_overlap is None:
            errors.append("requestedOverlapMs is required for speak slots (use 0 for no overlap)")

    if req_overlap is not None:
        if not isinstance(req_overlap, int) or isinstance(req_overlap, bool) or req_overlap < 0:
            errors.append(f"invalid requestedOverlapMs: {req_overlap}")
        elif decision == "music_only" and req_overlap != 0:
            errors.append("music_only decision must have requestedOverlapMs=0")
        elif mix_mode == "dry" and req_overlap != 0:
            errors.append("mixMode=dry must have requestedOverlapMs=0")
        elif mix_mode == "bed" and req_overlap != 0:
            errors.append("mixMode=bed must have requestedOverlapMs=0")
        elif mix_mode == "outro":
            cap_out = min(safe_outro_ms, brief_max_outro) if brief is not None else safe_outro_ms
            if cap_out <= 0 or req_overlap <= 0 or req_overlap > cap_out:
                errors.append(f"mixMode=outro requestedOverlapMs {req_overlap} out of allowed cap 1..{cap_out}")
        elif transition == "under_last_line" or mix_mode == "intro":
            cap = min(safe_intro_ms, brief_max_overlap) if brief is not None else safe_intro_ms
            if cap <= 0 or req_overlap <= 0 or req_overlap > cap:
                errors.append(f"requestedOverlapMs {req_overlap} out of allowed overlap cap 1..{cap}")
        elif transition is not None and transition != "under_last_line" and req_overlap != 0:
            errors.append("requestedOverlapMs must be 0 unless transition is under_last_line or mixMode is intro/outro")

    if decision == "speak" and mix_mode == "intro":
        if not spec.get("nextTrack") or safe_intro_ms <= 0:
            errors.append("mixMode=intro requires audible nextTrack and safeIntroMs > 0")
        if brief is not None and (not brief.get("canPre") or brief_max_overlap <= 0):
            errors.append("mixMode=intro requires editorialBrief.canPre=true and maxOverlapMs > 0")
    if decision == "speak" and mix_mode == "outro":
        if not spec.get("prevTrack") or safe_outro_ms <= 0:
            errors.append("mixMode=outro requires audible prevTrack and safeOutroMs > 0")
        if brief is not None and not brief.get("canBack"):
            errors.append("mixMode=outro requires editorialBrief.canBack=true")
    if decision == "speak" and mix_mode == "bed":
        allowed_modes = brief.get("allowedMixModes") if brief is not None else None
        if allowed_modes is not None and "bed" not in allowed_modes:
            errors.append("mixMode=bed is not permitted by editorialBrief.allowedMixModes")

    if decision == "speak" and transition == "preannounce":
        if not spec.get("nextTrack"):
            errors.append("preannounce requires an audible nextTrack")
        if brief is not None and not brief.get("canPre"):
            errors.append("preannounce requires editorialBrief.canPre=true")
    if decision == "speak" and transition == "under_last_line":
        if not spec.get("nextTrack") or safe_intro_ms <= 0:
            errors.append("under_last_line requires audible nextTrack and safeIntroMs > 0")
        if brief is not None and (not brief.get("canPre") or brief_max_overlap <= 0):
            errors.append("under_last_line requires editorialBrief.canPre=true and maxOverlapMs > 0")
        if req_overlap is None or (isinstance(req_overlap, int) and not isinstance(req_overlap, bool) and req_overlap <= 0):
            errors.append("under_last_line requires positive requestedOverlapMs")

    if brief is not None and "storyThread" in slot_out:
        st = slot_out.get("storyThread")
        allowed_thread = brief.get("threadId")
        if st is not None and st != allowed_thread:
            errors.append(f"storyThread {st!r} does not match editorialBrief.threadId {allowed_thread!r}")

    if "memoryDelta" in slot_out and slot_out.get("memoryDelta") is not None:
        md = slot_out.get("memoryDelta")
        if not isinstance(md, list) or any(not isinstance(x, str) or not x.strip() for x in md):
            errors.append("memoryDelta must be a list of non-empty strings")
        elif decision == "music_only" and len(md) > 0:
            errors.append("music_only decision must have empty memoryDelta")
        elif brief is not None and len(md) > 1:
            errors.append("memoryDelta must contain at most 1 concise state entry")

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
        if "factIds" in line:
            lf = line.get("factIds")
            if not isinstance(lf, list) or any(f not in allowed_facts for f in lf):
                errors.append(f"line[{idx}] invalid factIds: {lf} not subset of {sorted(allowed_facts)}")
        if "pauseAfterMs" in line and line.get("pauseAfterMs") is not None:
            pms = line.get("pauseAfterMs")
            max_pause = 1000 if brief is not None else 10000
            if not isinstance(pms, int) or isinstance(pms, bool) or pms < 0 or pms > max_pause:
                errors.append(f"line[{idx}] invalid pauseAfterMs: {pms}")
            elif brief is not None and idx == len(lines) - 1 and pms != 0:
                errors.append(f"line[{idx}] final line pauseAfterMs must be 0")
        total_chars += _count_han_and_chars(display_text)

    if total_chars > int(spec["maxHan"]):
        errors.append(f"total chars {total_chars} exceeds maxHan {spec['maxHan']}")

    return errors


def validate_batch_response(
    raw_content: str,
    slot_specs: list[dict[str, Any]],
) -> tuple[dict[str, dict[str, Any]], dict[str, list[str]]]:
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
    """
    Deterministic offline TEST STUB provider (clearly tagged fixtureStub=True, NOT production copy).
    Generates distinct daypart-aware lines so offline pipeline & blind-time tests can verify
    morning / noon / evening / night differentiation without API keys.
    """
    daypart_templates: dict[str, list[tuple[str, str, str]]] = {
        "dawn": [
            ("第一壶水刚烧开，杯口还冒着白气。", "先放一首音色没那么高的，慢慢听。", "第一壶水刚烧开"),
            ("昨晚忘收的乐谱角微微卷了起来。", "我拿黄铜镇纸压住，接着播下一段。", "乐谱角压了镇纸"),
        ],
        "morning": [
            ("把昨夜的铜尺擦干净放回槽里，手边总算清静了。", "干活间隙，让这段琴声走一遍。", "擦净铜尺"),
            ("刚把待核的零件清单划掉两行。", "剩下的等这首放完再接着算。", "划掉两行清单"),
        ],
        "noon": [
            ("午间歇一会儿，热茶配两块不甜的酥饼正好。", "你手边要是正忙，听下面那几个低音就好。", "午间茶歇"),
            ("把桌面往左挪出半掌空位，刚好放下茶碟。", "这首节奏稳，适合慢慢翻两页。", "桌面腾出半掌空位"),
        ],
        "afternoon": [
            ("刚才去街口材料铺拿了一卷图纸，顺路看了会儿橱窗。", "先听曲子，纸卷等会再拆。", "材料铺带回纸卷"),
            ("午后的光线斜斜落在桌角，正好照见唱针灰尘。", "吹干净了，下一段可以起。", "清掉唱针灰尘"),
        ],
        "evening": [
            ("刚才从工坊回来，街角钟表铺的玻璃上还剩一小块橘色的天。", "往左挪半步就看不见了，退回来又有。", "钟表铺玻璃上的橘色余晖"),
            ("外套上还带着外面傍晚的凉气，先坐回炉边暖一暖。", "这一首留给收工回来的路。", "傍晚归来回炉边"),
        ],
        "night": [
            ("把白天顺手带回的两颗螺丝收进抽屉，法洁欧别再翻出来了。", "今晚这首的左手和声很耐听。", "两颗螺丝收进抽屉"),
            ("刚重翻了另一头寄来的旧放映带封套，里头夹了张手写便签。", "先听完这段再接着看。", "放映带盒里的便签"),
        ],
        "late_night": [
            ("这首有点长，正好。你手上那一页可以慢慢看完。", "炉火还稳，先不急着收尾。", "留给深夜长曲"),
            ("桌上的工具都归位了，只留这一盏小灯。", "接下来的两段交给乐器自己走。", "工具归位只留小灯"),
        ],
    }

    slots_out = []
    for idx, spec in enumerate(user_payload["slots"]):
        dp = spec.get("daypart") or user_payload.get("daypart", "night")
        next_track = spec.get("nextTrack") or {}
        prev_track = spec.get("prevTrack") or {}
        track_id = next_track.get("id") or prev_track.get("id")
        bank = daypart_templates.get(dp, daypart_templates["night"])
        l1, l2, mem = bank[(int(spec.get("localMinute", 0)) + idx) % len(bank)]

        brief = spec.get("editorialBrief") if isinstance(spec.get("editorialBrief"), dict) else {}
        if brief.get("purpose") == "hold" or (dp == "late_night" and idx % 2 == 1):
            slots_out.append(
                {
                    "slotId": spec["slotId"],
                    "decision": "music_only",
                    "transition": "clean",
                    "teaser": "",
                    "lines": [],
                    "requestedOverlapMs": 0,
                    "storyThread": None,
                    "memoryDelta": [],
                }
            )
        else:
            bound_facts = spec.get("verifiedMusicFacts") or []
            inst_facts = [f for f in bound_facts if f.get("fieldName") == "instrument"]
            cited_ids: list[str] = []
            if inst_facts:
                inst_names = "、".join(f["value"] for f in inst_facts[:2])
                l1 = f"我本来只打算看一眼演奏名单，结果看见了{inst_names}。"
                l2 = "有点意思。这一首，我也想安静听完。"
                mem = f"演奏名单里的{inst_names}"
                cited_ids = [f["factId"] for f in inst_facts[:2]]
            can_overlap = (
                bool(spec.get("nextTrack"))
                and int(spec.get("safeIntroMs", 0)) >= 2000
                and bool(brief.get("canPre", True))
                and int(brief.get("maxOverlapMs", spec.get("safeIntroMs", 0))) > 0
            )
            eff_ov = min(800, int(spec.get("safeIntroMs", 0)), int(brief.get("maxOverlapMs", 800))) if can_overlap else 0
            slots_out.append(
                {
                    "slotId": spec["slotId"],
                    "decision": "speak",
                    "transition": "under_last_line" if eff_ov > 0 else "clean",
                    "teaser": mem,
                    "lines": [
                        {"displayText": l1, "ttsText": l1, "factIds": cited_ids, "pauseAfterMs": 240},
                        {"displayText": l2, "ttsText": l2, "factIds": [], "pauseAfterMs": 0},
                    ],
                    "requestedOverlapMs": eff_ov,
                    "storyThread": brief.get("threadId"),
                    "memoryDelta": [mem] if mem else [],
                }
            )
    return json.dumps({"slots": slots_out}, ensure_ascii=False), "stop"


def deepseek_http_call(
    cfg: DeepSeekConfig,
    system_prompt: str,
    user_payload: dict[str, Any],
    retry_feedback: dict[str, list[str]] | None = None,
) -> tuple[str, str]:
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
        "max_tokens": min(4096, 900 * max(1, len(user_payload.get("slots", [])))),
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
    prompt_version: str
    total_slots: int
    skipped_already_voiced_slots: int
    spoken_slots: int
    degraded_to_music_only: int
    total_lines: int
    retried_slots: int
    batches_count: int
    plan_status: str = "scripted"
    blocked_by_failure_gate: bool = False
    api_requests_count: int = 0
    reused_cached_batches: int = 0
    failure_reasons: dict[str, list[str]] | None = None


def _group_slots_without_crossing_daypart(
    slot_specs: list[dict[str, Any]],
    max_batch_size: int = 6,
) -> list[list[dict[str, Any]]]:
    """
    Group slots into batches that NEVER cross:
    - a daypart boundary,
    - a 60-minute scene window,
    - max_batch_size, OR
    - an intra-batch `requires` dependency boundary (C3 #1 fix: prerequisite A is always
      submitted, validated, and replayed before building the batch containing dependent B!).
    """
    batches: list[list[dict[str, Any]]] = []
    current: list[dict[str, Any]] = []
    current_ids: set[str] = set()
    for spec in slot_specs:
        if not current:
            current.append(spec)
            current_ids.add(spec["slotId"])
            continue
        same_dp = current[0]["daypart"] == spec["daypart"]
        within_hour = (int(spec["localMinute"]) - int(current[0]["localMinute"])) < 60
        reqs = {
            str(r)
            for r in ((spec.get("editorialBrief") or {}).get("requires") or [])
            if r
        }
        depends_on_current = bool(reqs & current_ids)
        if same_dp and within_hour and len(current) < max_batch_size and not depends_on_current:
            current.append(spec)
            current_ids.add(spec["slotId"])
        else:
            batches.append(current)
            current = [spec]
            current_ids = {spec["slotId"]}
    if current:
        batches.append(current)
    return batches


def validate_editorial_sheet(
    raw_content: str,
    sheet_input: dict[str, Any],
) -> tuple[dict[str, Any] | None, list[str]]:
    """
    Programmatic hard validator for plan_day_v4 daily editorial sheet output (C2 #2).
    Validates exact sectionId order, 0-3 angles per section, section-scoped factIds,
    and optional single story thread (2-3 beats in strict open -> [advance] -> close chronological order).
    """
    if not raw_content or not raw_content.strip():
        return None, ["blank editorial sheet response"]
    try:
        parsed = json.loads(raw_content)
    except json.JSONDecodeError as exc:
        return None, [f"invalid editorial sheet JSON: {exc}"]
    if not isinstance(parsed, dict):
        return None, ["editorial sheet root must be a JSON object"]

    errors: list[str] = []
    extra_root = set(parsed.keys()) - ALLOWED_SHEET_ROOT_KEYS
    if extra_root:
        errors.append(f"unexpected root keys: {sorted(extra_root)}")

    day_focus = parsed.get("dayFocus")
    if not isinstance(day_focus, str) or not day_focus.strip():
        errors.append("dayFocus must be a non-empty string")

    input_sections = list(sheet_input.get("sections") or [])
    expected_ids = [s["sectionId"] for s in input_sections]
    section_pos = {sid: i for i, sid in enumerate(expected_ids)}
    allowed_facts_by_sec = {
        s["sectionId"]: {f["factId"] for f in (s.get("availableFacts") or [])}
        for s in input_sections
    }

    out_sections = parsed.get("sections")
    if not isinstance(out_sections, list):
        errors.append("sections must be a list")
        return None, errors

    actual_ids = [s.get("sectionId") if isinstance(s, dict) else None for s in out_sections]
    if actual_ids != expected_ids:
        errors.append(f"sectionId order/set mismatch: got {actual_ids}, expected {expected_ids}")
        return None, errors

    for sec in out_sections:
        sid = sec["sectionId"]
        extra_s = set(sec.keys()) - ALLOWED_SECTION_KEYS
        if extra_s:
            errors.append(f"{sid}: unexpected section keys {sorted(extra_s)}")
        hold_reason = sec.get("holdReason", "")
        if not isinstance(hold_reason, str):
            errors.append(f"{sid}: holdReason must be a string")
        angles = sec.get("angles")
        if not isinstance(angles, list) or len(angles) > 3:
            errors.append(f"{sid}: angles must be a list of 0..3 items")
            continue
        sec_allowed_facts = allowed_facts_by_sec[sid]
        seen_reasons: set[str] = set()
        for a_idx, ang in enumerate(angles):
            if not isinstance(ang, dict):
                errors.append(f"{sid}.angles[{a_idx}]: must be an object")
                continue
            extra_a = set(ang.keys()) - ALLOWED_ANGLE_KEYS
            if extra_a:
                errors.append(f"{sid}.angles[{a_idx}]: unexpected keys {sorted(extra_a)}")
            purpose = ang.get("purpose")
            if purpose not in ALLOWED_ANGLE_PURPOSES:
                errors.append(f"{sid}.angles[{a_idx}]: invalid purpose {purpose!r}")
            reason = ang.get("reason")
            if not isinstance(reason, str) or not reason.strip():
                errors.append(f"{sid}.angles[{a_idx}]: reason must be non-empty")
            else:
                norm_r = reason.strip()
                if norm_r in seen_reasons:
                    errors.append(f"{sid}.angles[{a_idx}]: duplicate angle reason")
                seen_reasons.add(norm_r)
            fids = ang.get("factIds")
            if not isinstance(fids, list):
                errors.append(f"{sid}.angles[{a_idx}]: factIds must be a list")
            else:
                bad_fids = [fid for fid in fids if fid not in sec_allowed_facts]
                if bad_fids:
                    errors.append(f"{sid}.angles[{a_idx}]: unknown or cross-section factIds {bad_fids}")

    thread = parsed.get("thread")
    if thread is not None:
        if not isinstance(thread, dict):
            errors.append("thread must be null or an object")
        else:
            extra_t = set(thread.keys()) - ALLOWED_THREAD_KEYS
            if extra_t:
                errors.append(f"thread: unexpected keys {sorted(extra_t)}")
            tid = thread.get("threadId")
            if not isinstance(tid, str) or not tid.strip():
                errors.append("thread.threadId must be a non-empty string")
            beats = thread.get("beats")
            if not isinstance(beats, list) or len(beats) not in (2, 3):
                errors.append("thread.beats must contain 2 or 3 beats")
            else:
                expected_beat_seq = ["open", "close"] if len(beats) == 2 else ["open", "advance", "close"]
                prev_pos = -1
                for b_idx, b in enumerate(beats):
                    if not isinstance(b, dict):
                        errors.append(f"thread.beats[{b_idx}]: must be an object")
                        continue
                    extra_b = set(b.keys()) - ALLOWED_BEAT_KEYS
                    if extra_b:
                        errors.append(f"thread.beats[{b_idx}]: unexpected keys {sorted(extra_b)}")
                    b_sid = b.get("sectionId")
                    if b_sid not in section_pos:
                        errors.append(f"thread.beats[{b_idx}]: unknown sectionId {b_sid!r}")
                    else:
                        pos = section_pos[b_sid]
                        if pos <= prev_pos:
                            errors.append(
                                f"thread.beats[{b_idx}]: sectionId {b_sid!r} violates strictly increasing chronological order"
                            )
                        prev_pos = pos
                    if b.get("beat") != expected_beat_seq[b_idx]:
                        errors.append(
                            f"thread.beats[{b_idx}]: beat must be {expected_beat_seq[b_idx]!r}, got {b.get('beat')!r}"
                        )
                    if not isinstance(b.get("change"), str) or not str(b.get("change")).strip():
                        errors.append(f"thread.beats[{b_idx}]: change must be non-empty")
                    if not isinstance(b.get("standaloneFallback"), str) or not str(b.get("standaloneFallback")).strip():
                        errors.append(f"thread.beats[{b_idx}]: standaloneFallback must be non-empty")

    if errors:
        return None, errors
    return parsed, []


def fixture_plan_day_provider(
    _plan_prompt: str,
    sheet_input: dict[str, Any],
    _retry_feedback: dict[str, list[str]] | None = None,
) -> tuple[str, str]:
    """
    Deterministic offline TEST/FIXTURE daily planner running through the exact same
    plan_day_v4 input/validation/mapping path (never hand-injected briefs).
    """
    service_date = str(sheet_input.get("serviceDate") or "2027-01-01")
    recent_topics = set(sheet_input.get("recentTopics") or [])
    focus_bank = [
        "以听点反差和短串留白为主的一天",
        "留意手边小零件与乐器织体的一天",
        "少寒暄、把过渡交给编曲落差的一天",
        "从慢热器乐到入夜回收小事的一天",
        "把说话收短、把完整乐段留给房间的一天",
        "留意曲间转折与细微手边动作的一天",
        "安静挑曲、只说真正有意思的一处细节",
    ]
    seed_int = int(hashlib.sha256(service_date.encode("utf-8")).hexdigest()[:8], 16)
    day_focus = focus_bank[seed_int % len(focus_bank)]
    for offset in range(len(focus_bank)):
        cand = focus_bank[(seed_int + offset) % len(focus_bank)]
        if cand not in recent_topics:
            day_focus = cand
            break

    dp_daily_angles = {
        "late_night": "夜深只留一盏小灯，少说两句把长曲留给房间",
        "dawn": "清晨第一壶水刚开，先让低亮度器乐把房间叫醒",
        "morning": "上午摊开图纸干活间隙，简短交代手边顺手的事",
        "noon": "午间茶歇换一口气，不急着把话说满",
        "afternoon": "午后整理桌面与旧纸卷，挑一件不起眼的小判断",
        "evening": "傍晚刚从外面回来，把凉气和路过的小细节留在门口",
        "night": "入夜坐回炉边，慢慢听完几首耐听的编配",
    }
    sections_in = list(sheet_input.get("sections") or [])
    sections_out: list[dict[str, Any]] = []
    for idx, sec in enumerate(sections_in):
        sid = sec["sectionId"]
        dp = sec["daypart"]
        avail_facts = list(sec.get("availableFacts") or [])
        angles: list[dict[str, Any]] = []
        if avail_facts:
            f0 = avail_facts[0]
            angles.append(
                {
                    "purpose": "detail",
                    "reason": f"只讲已核实的{f0['fieldName']}听点，不延伸未证实背景",
                    "factIds": [f0["factId"]],
                }
            )
        if sec.get("hasPairVerified"):
            angles.append(
                {
                    "purpose": "curation",
                    "reason": "保留紧邻两首之间的节奏与音色落差，说明为何中间不垫歌",
                    "factIds": [],
                }
            )
        angles.append(
            {
                "purpose": "daily",
                "reason": dp_daily_angles.get(dp, "简短交代眼下手边的小事，不必强行报曲"),
                "factIds": [],
            }
        )
        if len(angles) < 3:
            angles.append(
                {
                    "purpose": "bridge",
                    "reason": "极短过门承接，两句以内把空间还给音乐",
                    "factIds": [],
                }
            )
        sections_out.append(
            {
                "sectionId": sid,
                "angles": angles[:3],
                "holdReason": "连播反差明显或深夜长曲段尽量不插话",
            }
        )

    thread_obj = None
    if len(sections_in) >= 3:
        # Pick 3 spaced sections (or 2 if tight) in strictly increasing chronological order
        s_open = sections_in[min(1, len(sections_in) - 3)]["sectionId"]
        s_adv = sections_in[len(sections_in) // 2]["sectionId"]
        s_close = sections_in[-1]["sectionId"]
        tid_suffix = service_date.replace("-", "")[-4:]
        if len({s_open, s_adv, s_close}) == 3:
            thread_obj = {
                "threadId": f"drawer-{tid_suffix}",
                "beats": [
                    {
                        "sectionId": s_open,
                        "beat": "open",
                        "change": "发现桌边抽屉差一点关不严，拿空里面的物件还是差一点",
                        "standaloneFallback": "手边那只抽屉总是差一点才关得严，先放着不管。",
                    },
                    {
                        "sectionId": s_adv,
                        "beat": "advance",
                        "change": "回头细看才发现抽屉背后贴了张纸条，原来是故意留的缝",
                        "standaloneFallback": "刚发现抽屉背后贴着张纸，原来是有人特意留了条缝。",
                    },
                    {
                        "sectionId": s_close,
                        "beat": "close",
                        "change": "夜里收工把东西归位，照原样给它留回那条缝",
                        "standaloneFallback": "收工把工具放回抽屉，顺手给它留了条透气的缝。",
                    },
                ],
            }

    return (
        json.dumps({"dayFocus": day_focus, "sections": sections_out, "thread": thread_obj}, ensure_ascii=False),
        "stop",
    )


def _build_degraded_editorial_sheet(
    sheet_input: dict[str, Any],
    reasons: list[str],
) -> dict[str, Any]:
    """Minimal audited fallback sheet when planner fails or budget is zero (C2 #2)."""
    recent = set(sheet_input.get("recentTopics") or [])
    fallback_focus = "以音乐为主、仅保留独立短观察与已核实听点"
    if fallback_focus in recent:
        fallback_focus = f"以音乐为主的克制编排（{sheet_input.get('serviceDate', '')}）"
    sections_out = []
    for sec in sheet_input.get("sections") or []:
        angles = []
        avail_facts = list(sec.get("availableFacts") or [])
        if avail_facts:
            angles.append(
                {
                    "purpose": "detail",
                    "reason": "仅陈述已核实曲目听点",
                    "factIds": [avail_facts[0]["factId"]],
                }
            )
        angles.append({"purpose": "bridge", "reason": "简短换盘承接，无强造话题", "factIds": []})
        sections_out.append(
            {
                "sectionId": sec["sectionId"],
                "angles": angles[:2],
                "holdReason": "策划降级模式，素材不足时直接留白给音乐",
            }
        )
    return {
        "dayFocus": fallback_focus,
        "sections": sections_out,
        "thread": None,
        "degradedReason": list(reasons),
    }


def _map_editorial_sheet_to_slot_briefs(
    sheet: dict[str, Any],
    sections_meta: list[dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    """
    Deterministically map validated daily editorialSheet angles & thread beats to per-slot
    read-only editorialBriefs (C2 #3). Never writes to plan_events.budget_json.
    """
    brief_by_slot: dict[str, dict[str, Any]] = {}
    sec_by_id = {s["sectionId"]: s for s in sheet.get("sections") or []}
    meta_by_id = {m["sectionId"]: m for m in sections_meta}

    # First map thread beats to chosen well-spaced slots (if thread exists)
    thread = sheet.get("thread")
    thread_slot_assignments: dict[str, dict[str, Any]] = {}
    if isinstance(thread, dict) and thread.get("beats"):
        prev_beat_slot_id: str | None = None
        tid = str(thread["threadId"])
        for b in thread["beats"]:
            meta = meta_by_id.get(b["sectionId"])
            if not meta or not meta["slots"]:
                continue
            # Prefer a non-special standard/middle slot in that section
            slot_list = meta["slots"]
            chosen_slot = slot_list[len(slot_list) // 2]
            for s in slot_list:
                if s.get("slotTier") == "standard":
                    chosen_slot = s
                    break
            sid = chosen_slot["slotId"]
            thread_slot_assignments[sid] = {
                "purpose": "daily",
                "reason": str(b["change"]),
                "threadId": tid,
                "beat": str(b["beat"]),
                "requires": [prev_beat_slot_id] if prev_beat_slot_id else [],
                "standaloneFallback": str(b["standaloneFallback"]),
                "angleFactIds": [],
            }
            prev_beat_slot_id = sid

    # Next map section angles deterministically across remaining slots with rolling variety
    purpose_roll_order = ("daily", "curation", "detail", "bridge", "culture")
    global_slot_idx = 0
    for meta in sections_meta:
        sec_id = meta["sectionId"]
        sec_out = sec_by_id.get(sec_id) or {"angles": [], "holdReason": ""}
        angles = list(sec_out.get("angles") or [])
        for local_idx, slot in enumerate(meta["slots"]):
            sid = slot["slotId"]
            slot_fact_ids = set(slot.get("allowedFactIds") or [])
            if sid in thread_slot_assignments:
                t_assign = thread_slot_assignments[sid]
                brief_by_slot[sid] = {
                    "sectionId": sec_id,
                    "purpose": t_assign["purpose"],
                    "reason": t_assign["reason"],
                    "threadId": t_assign["threadId"],
                    "beat": t_assign["beat"],
                    "requires": list(t_assign["requires"]),
                    "standaloneFallback": t_assign["standaloneFallback"],
                    "canBack": bool(slot["canBack"]),
                    "canPre": bool(slot["canPre"]),
                    "pairVerified": bool(slot["pairVerified"]),
                    "maxOverlapMs": int(slot["safeIntroMs"]) if slot["canPre"] else 0,
                    "allowedFactIds": list(slot.get("allowedFactIds") or []),
                }
                global_slot_idx += 1
                continue

            # Pick an eligible angle for this slot (respecting fact intersection & pairVerified!)
            chosen_angle: dict[str, Any] | None = None
            if angles:
                # Try rotating across angles for diversity, preferring detail when slot has matching facts
                eligible_angles = []
                for ang in angles:
                    afids = [fid for fid in (ang.get("factIds") or []) if fid in slot_fact_ids]
                    if ang["purpose"] == "detail" and (ang.get("factIds") and not afids):
                        continue
                    if ang["purpose"] == "curation" and not (slot["pairVerified"] or slot["canBack"] or slot["canPre"]):
                        continue
                    eligible_angles.append((ang, afids))
                if eligible_angles:
                    # Short bridges prefer bridge/curation/detail; standard prefers daily/detail/curation
                    pick_idx = (global_slot_idx + local_idx) % len(eligible_angles)
                    chosen_angle, matched_fids = eligible_angles[pick_idx]
                    if slot.get("slotTier") == "short":
                        for ang, af in eligible_angles:
                            if ang["purpose"] == "bridge":
                                chosen_angle, matched_fids = ang, af
                                break
                else:
                    matched_fids = []
            else:
                matched_fids = []

            if chosen_angle is not None:
                purpose = str(chosen_angle["purpose"])
                reason = str(chosen_angle["reason"])
            else:
                fallback_p = purpose_roll_order[global_slot_idx % len(purpose_roll_order)]
                if fallback_p == "detail" and not slot_fact_ids:
                    fallback_p = "daily"
                if fallback_p == "curation" and not slot["pairVerified"]:
                    fallback_p = "bridge"
                purpose = "bridge" if slot.get("slotTier") == "short" else fallback_p
                reason = str(sec_out.get("holdReason") or "简短承接，把空间留给音乐")

            brief_by_slot[sid] = {
                "sectionId": sec_id,
                "purpose": purpose,
                "reason": reason,
                "threadId": None,
                "requires": [],
                "canBack": bool(slot["canBack"]),
                "canPre": bool(slot["canPre"]),
                "pairVerified": bool(slot["pairVerified"]),
                "maxOverlapMs": int(slot["safeIntroMs"]) if slot["canPre"] else 0,
                "allowedFactIds": list(slot.get("allowedFactIds") or []),
                "suggestedFactIds": list(matched_fids),
            }
            global_slot_idx += 1

    return brief_by_slot


def ensure_editorial_sheet(
    db_path: Path,
    service_date: str,
    revision: str,
    *,
    plan_provider_fn: ProviderCallable | None = None,
    max_requests: int | None = None,
    cfg: DeepSeekConfig | None = None,
) -> dict[str, Any]:
    """
    C2 Daily Editorial Sheet step shared identically by CLI and Worker.
    Runs after day_plan is frozen and BEFORE slot scripting:
    - Uses ONLY published yesterday airedTail & past 7 published days recentTopics (never drafts).
    - Validates output strictly against plan_day_v4 schema; falls back cleanly with audited degradedReason.
    - Maps angles & thread beats into read-only briefBySlot without mutating plan_events.budget_json.
    - Freezes editorialSheet into day_plans.summary_json; idempotent on resume (0 repeat cost).
    """
    init_db(db_path)
    eff_cfg = cfg or load_deepseek_config()
    plan_prompt = load_plan_day_prompt_v4()
    plan_prompt_sha = hashlib.sha256(plan_prompt.encode("utf-8")).hexdigest()[:16]

    with db_session(db_path) as conn:
        plan = conn.execute(
            "SELECT * FROM day_plans WHERE service_date = ? AND revision = ?",
            (service_date, revision),
        ).fetchone()
        if not plan:
            raise ValueError(f"DayPlan {service_date}/{revision} not found")

        summary_doc = json.loads(plan["summary_json"] or "{}")
        existing_sheet = summary_doc.get("editorialSheet")
        if (
            isinstance(existing_sheet, dict)
            and existing_sheet.get("planInputHash") == plan["input_hash"]
            and existing_sheet.get("planPromptSha") == plan_prompt_sha
            and isinstance(existing_sheet.get("briefBySlot"), dict)
            and existing_sheet.get("status") in ("ready", "degraded_fallback")
        ):
            return {
                **existing_sheet,
                "cached": True,
                "apiRequestsUsed": 0,
                "externalRequestsUsed": 0,
            }

        events = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM plan_events WHERE service_date = ? AND revision = ? ORDER BY seq ASC",
                (service_date, revision),
            ).fetchall()
        ]
        tracks_by_id = {
            r["id"]: dict(r)
            for r in conn.execute("SELECT id, work_key, title, artist FROM tracks").fetchall()
        }
        scoped_fact_rows = [
            dict(r)
            for r in conn.execute(
                """
                SELECT * FROM fact_records
                WHERE review_state = 'approved'
                  AND valid_from <= ? AND valid_to >= ?
                """,
                (service_date, service_date),
            ).fetchall()
        ]
        facts_by_scope: dict[str, list[dict[str, Any]]] = {}
        for fr in scoped_fact_rows:
            facts_by_scope.setdefault(fr["scope_id"], []).append(fr)

        album_scope_by_rec: dict[str, str] = {}
        for em in conn.execute(
            "SELECT recording_version_id, album_id FROM external_matches WHERE state IN ('locked', 'auto_matched') AND album_id != ''"
        ).fetchall():
            album_scope_by_rec[em["recording_version_id"]] = f"album:ncm:{em['album_id']}"

        # Yesterday's PUBLISHED airedTail ONLY (unpublished drafts are NEVER read as yesterday's memory!)
        from datetime import timedelta as _td
        d_obj = datetime.strptime(service_date, "%Y-%m-%d").date()
        prev_date = (d_obj - _td(days=1)).strftime("%Y-%m-%d")
        week_ago = (d_obj - _td(days=7)).strftime("%Y-%m-%d")

        aired_tail: list[str] = []
        prev_pub = conn.execute(
            "SELECT revision FROM published_days WHERE service_date = ?",
            (prev_date,),
        ).fetchone()
        if prev_pub:
            tail_rows = conn.execute(
                """
                SELECT memory_note, teaser FROM plan_events
                WHERE service_date = ? AND revision = ? AND kind IN ('L', 'P')
                  AND (COALESCE(memory_note, '') != '' OR COALESCE(teaser, '') != '')
                ORDER BY seq DESC LIMIT 3
                """,
                (prev_date, prev_pub["revision"]),
            ).fetchall()
            for tr in reversed(tail_rows):
                note = str(tr["memory_note"] or tr["teaser"] or "").strip()
                if note:
                    aired_tail.append(note)

        # Past 7 PUBLISHED days' topic deduplication summary (never drafts)
        recent_topics: list[str] = []
        pub_week = conn.execute(
            """
            SELECT pd.service_date, dp.summary_json
            FROM published_days pd
            JOIN day_plans dp ON dp.service_date = pd.service_date AND dp.revision = pd.revision
            WHERE pd.service_date >= ? AND pd.service_date < ?
            ORDER BY pd.service_date DESC
            """,
            (week_ago, service_date),
        ).fetchall()
        for pw in pub_week:
            try:
                ps = json.loads(pw["summary_json"] or "{}")
            except Exception:
                ps = {}
            es = ps.get("editorialSheet") or {}
            df = str(es.get("dayFocus") or "").strip()
            if df and df not in recent_topics:
                recent_topics.append(df)

        # Group L/P slots chronologically by the 8 continuous segments
        grouped: list[tuple[str, str, list[dict[str, Any]]]] = []
        for idx, ev in enumerate(events):
            if ev["kind"] not in ("L", "P"):
                continue
            budget = json.loads(ev.get("budget_json") or "{}")
            local_min = int(budget.get("localMinute", ((int(ev["start_sample"]) // SAMPLE_RATE_48K) // 60) % 1440))
            seg = segment_for_minute(local_min)
            seg_id = str(budget.get("segmentId") or seg["id"])
            dp = str(budget.get("daypart") or ev.get("daypart") or seg["daypart"])

            prev_m, next_m, pair_verified = _find_audible_neighbors(events, idx)
            prev_t = tracks_by_id.get(prev_m["track_id"]) if prev_m and prev_m["track_id"] else None
            next_t = tracks_by_id.get(next_m["track_id"]) if next_m and next_m["track_id"] else None
            can_back = prev_m is not None and prev_t is not None
            can_pre = next_m is not None and next_t is not None
            safe_intro_ms = int(next_m["overlap_intro_ms"]) if (can_pre and next_m) else 0

            slot_facts: list[dict[str, Any]] = []
            seen_f: set[str] = set()
            for m_ev, t_row in ((prev_m, prev_t), (next_m, next_t)):
                if not m_ev or not t_row:
                    continue
                rec_id = m_ev.get("recording_version_id") or t_row["id"]
                for sc in (rec_id, t_row.get("work_key") or "", album_scope_by_rec.get(rec_id, "")):
                    if not sc:
                        continue
                    for fr in facts_by_scope.get(sc, []):
                        if fr["fact_id"] not in seen_f:
                            seen_f.add(fr["fact_id"])
                            slot_facts.append(
                                {
                                    "factId": fr["fact_id"],
                                    "scopeKind": fr["scope_kind"],
                                    "fieldName": fr["field_name"],
                                    "value": fr["value"],
                                }
                            )

            slot_meta = {
                "slotId": ev["event_id"],
                "localMinute": local_min,
                "daypart": dp,
                "slotTier": str(budget.get("slotTier") or ("special" if ev.get("is_special") else "standard")),
                "canBack": can_back,
                "canPre": can_pre,
                "pairVerified": pair_verified,
                "safeIntroMs": safe_intro_ms,
                "allowedFactIds": [f["factId"] for f in slot_facts],
                "facts": slot_facts,
            }
            if not grouped or grouped[-1][0] != seg_id:
                grouped.append((seg_id, dp, [slot_meta]))
            else:
                grouped[-1][2].append(slot_meta)

        sections_input: list[dict[str, Any]] = []
        sections_meta: list[dict[str, Any]] = []
        for s_idx, (seg_id, dp, s_slots) in enumerate(grouped, start=1):
            sec_id = f"S{s_idx}"
            sec_facts: list[dict[str, Any]] = []
            seen_sf: set[str] = set()
            for sl in s_slots:
                for f in sl["facts"]:
                    if f["factId"] not in seen_sf:
                        seen_sf.add(f["factId"])
                        sec_facts.append(f)
            has_pair = any(sl["pairVerified"] for sl in s_slots)
            sections_input.append(
                {
                    "sectionId": sec_id,
                    "segmentId": seg_id,
                    "daypart": dp,
                    "slotCount": len(s_slots),
                    "hasPairVerified": has_pair,
                    "availableFacts": sec_facts[:12],
                }
            )
            sections_meta.append({"sectionId": sec_id, "segmentId": seg_id, "daypart": dp, "slots": s_slots})

        sheet_input = {
            "serviceDate": service_date,
            "timezone": plan["timezone"],
            "airedTail": aired_tail,
            "recentTopics": recent_topics,
            "sections": sections_input,
        }
        input_summary_hash = hashlib.sha256(
            json.dumps(sheet_input, sort_keys=True, ensure_ascii=False).encode("utf-8")
        ).hexdigest()[:16]

        # Decide which planner callable runs & whether it charges external API request counter
        uses_external = (plan_provider_fn is not None) or (eff_cfg.provider == "deepseek")
        if plan_provider_fn is not None:
            planner_call = plan_provider_fn
            source_name = getattr(plan_provider_fn, "__name__", "custom_planner")
        elif eff_cfg.provider == "deepseek":
            planner_call = lambda sp, up, fb: deepseek_http_call(eff_cfg, sp, up, fb)
            source_name = f"deepseek:{eff_cfg.model}"
        else:
            planner_call = fixture_plan_day_provider
            source_name = "fixture_plan_day"

        eff_budget = max_requests if max_requests is not None else eff_cfg.max_requests
        reqs_used = 0
        validated_sheet: dict[str, Any] | None = None
        degraded_reasons: list[str] = []

        if not sections_input:
            validated_sheet = {"dayFocus": "全天纯音乐播出", "sections": [], "thread": None}
            sheet_status = "ready"
        elif eff_budget <= 0:
            degraded_reasons = ["request_budget_zero"]
            validated_sheet = _build_degraded_editorial_sheet(sheet_input, degraded_reasons)
            sheet_status = "degraded_fallback"
            source_name = "degraded_fallback"
        else:
            try:
                reqs_used += 1
                raw, _ = planner_call(plan_prompt, sheet_input, None)
                parsed, errs = validate_editorial_sheet(raw, sheet_input)
                if parsed is None and reqs_used < eff_budget:
                    reqs_used += 1
                    raw2, _ = planner_call(plan_prompt, sheet_input, {"editorialSheet": errs})
                    parsed, errs = validate_editorial_sheet(raw2, sheet_input)
                if parsed is not None:
                    validated_sheet = parsed
                    sheet_status = "ready"
                else:
                    degraded_reasons = list(errs)
                    validated_sheet = _build_degraded_editorial_sheet(sheet_input, degraded_reasons)
                    sheet_status = "degraded_fallback"
                    source_name = "degraded_fallback"
            except Exception as exc:
                degraded_reasons = [f"planner_exception:{exc}"]
                validated_sheet = _build_degraded_editorial_sheet(sheet_input, degraded_reasons)
                sheet_status = "degraded_fallback"
                source_name = "degraded_fallback"

        brief_by_slot = _map_editorial_sheet_to_slot_briefs(validated_sheet, sections_meta)
        now_iso = datetime.now(timezone.utc).isoformat()
        sheet_record = {
            "status": sheet_status,
            "plannerVersion": PLANNER_VERSION,
            "planPromptSha": plan_prompt_sha,
            "planInputHash": plan["input_hash"],
            "inputSummaryHash": input_summary_hash,
            "provider": eff_cfg.provider,
            "model": eff_cfg.model,
            "source": source_name,
            "degradedReason": degraded_reasons,
            "dayFocus": validated_sheet["dayFocus"],
            "sections": validated_sheet["sections"],
            "thread": validated_sheet.get("thread"),
            "airedTail": aired_tail,
            "recentTopics": recent_topics,
            "briefBySlot": brief_by_slot,
            "frozenAt": now_iso,
        }
        summary_doc["editorialSheet"] = sheet_record
        conn.execute(
            "UPDATE day_plans SET summary_json = ?, updated_at = ? WHERE service_date = ? AND revision = ?",
            (json.dumps(summary_doc, ensure_ascii=False), now_iso, service_date, revision),
        )

    return {
        **sheet_record,
        "cached": False,
        "apiRequestsUsed": reqs_used,
        "externalRequestsUsed": reqs_used if uses_external else 0,
    }


def is_parallel_ambient_b_event(
    ev: dict[str, Any],
    *,
    has_following_active_event: bool = True,
) -> bool:
    """
    Single unified B-event role classifier shared by deepseek_editor AND production_mixer (D2 Case 4):
    - Non-exclusive ambient room-tone (`intentionalRoomTone=True`, NOT `stinger`/`exclusive`/`timeAnnouncement`/`tailBalance`)
      running between events (or explicitly marked `parallel=True`) is a PARALLEL ambient layer:
      it does NOT block music adjacency and does NOT advance the main foreground timeline cursor.
    - Stingers, time announcements, exclusive packaging, tail-balance pads, end-of-day room tone,
      and legacy `{}` B events with unknown role are conservatively EXCLUSIVE (advance cursor & block adjacency).
    """
    if ev.get("kind") != "B":
        return False
    try:
        bdir = json.loads(ev.get("direction_json") or "{}")
    except Exception:
        bdir = {}
    if not isinstance(bdir, dict):
        return False
    if bdir.get("stinger") or bdir.get("exclusive") or bdir.get("timeAnnouncement") or bdir.get("tailBalance"):
        return False
    if bdir.get("parallel") is True:
        return True
    return bool(bdir.get("intentionalRoomTone")) and has_following_active_event


def _is_blocking_audible_event(ev: dict[str, Any], *, has_following_active_event: bool = True) -> bool:
    """
    True audible adjacency rule shared by editor & mixer (D2 Case 4):
    - Music ('M') is not a blocker (it is the target neighbor).
    - Another speech/special slot ('L', 'P') blocks music adjacency.
    - Exclusive B-events (stingers, time announcements, exclusive packaging, legacy empty B) block adjacency.
    - Parallel ambient room-tone beds do NOT block music adjacency.
    """
    kind = ev.get("kind")
    if kind == "M":
        return False
    if kind in ("L", "P"):
        return True
    if kind == "B":
        return not is_parallel_ambient_b_event(ev, has_following_active_event=has_following_active_event)
    return True


def find_audible_neighbors(
    events: list[dict[str, Any]],
    idx: int,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None, bool]:
    """
    Unified audible adjacency resolver shared between deepseek_editor and production_mixer.
    Finds strictly audible adjacent previous/next music events around events[idx],
    plus whether the next two audible events form an uninterrupted distinct music pair.
    """
    prev_m: dict[str, Any] | None = None
    for j in range(idx - 1, -1, -1):
        if events[j]["kind"] == "M":
            prev_m = events[j]
            break
        if _is_blocking_audible_event(events[j], has_following_active_event=True):
            break

    next_m: dict[str, Any] | None = None
    next_m_idx: int | None = None
    for j in range(idx + 1, len(events)):
        if events[j]["kind"] == "M":
            next_m = events[j]
            next_m_idx = j
            break
        has_more = any(events[k]["kind"] in ("M", "L", "P") for k in range(j + 1, len(events)))
        if _is_blocking_audible_event(events[j], has_following_active_event=has_more):
            break

    pair_verified = False
    if next_m is not None and next_m_idx is not None:
        for k in range(next_m_idx + 1, len(events)):
            if events[k]["kind"] == "M":
                if events[k].get("track_id") != next_m.get("track_id"):
                    pair_verified = True
                break
            has_more = any(events[m]["kind"] in ("M", "L", "P") for m in range(k + 1, len(events)))
            if _is_blocking_audible_event(events[k], has_following_active_event=has_more):
                break

    return prev_m, next_m, pair_verified


_find_audible_neighbors = find_audible_neighbors


def _extract_memory_entries(slot_out: dict[str, Any]) -> list[str]:
    """
    Unified memory adapter (Editorial v4):
    Projects approved speak outputs' memoryDelta (or legacy memory) into memory entries.
    Rejected, failed, or music_only slots NEVER enter memory.
    """
    if not isinstance(slot_out, dict):
        return []
    out_dir = slot_out.get("direction") or {}
    if slot_out.get("decision") != "speak" or out_dir.get("validationFailed") or not slot_out.get("lines"):
        return []
    entries: list[str] = []
    md = slot_out.get("memoryDelta")
    if isinstance(md, list):
        for item in md:
            s = str(item or "").strip()
            if s:
                entries.append(s)
    if not entries:
        legacy_mem = str(slot_out.get("memory") or "").strip()
        if legacy_mem:
            entries.append(legacy_mem)
    return entries


def _resolve_slot_dependencies(
    spec: dict[str, Any],
    approved_spoken_slots: set[str],
) -> dict[str, Any]:
    """
    Resolve editorialBrief.requires BEFORE calling the LLM.
    If any required prerequisite slot was omitted, failed, or music_only:
    - With standaloneFallback: downgrade to standalone daily/original reason and clear threadId/beat/requires.
    - Without standaloneFallback: downgrade to purpose='hold' (music_only).
    """
    s_copy = dict(spec)
    raw_brief = s_copy.get("editorialBrief")
    if not isinstance(raw_brief, dict):
        return s_copy
    brief = dict(raw_brief)
    reqs = [str(r) for r in (brief.get("requires") or []) if r]
    if reqs and any(r not in approved_spoken_slots for r in reqs):
        fallback = str(brief.get("standaloneFallback") or "").strip()
        if fallback:
            brief["reason"] = fallback
            brief["threadId"] = None
            brief.pop("beat", None)
            brief["requires"] = []
        else:
            brief["purpose"] = "hold"
            brief["reason"] = "前置铺垫未成立，本槽改为留白"
            brief["threadId"] = None
            brief.pop("beat", None)
            brief["requires"] = []
    s_copy["editorialBrief"] = brief
    return s_copy


def load_system_prompt_v5() -> str:
    return SYSTEM_PROMPT_V5_PATH.read_text(encoding="utf-8")


def load_plan_day_prompt_v5() -> str:
    return PLAN_DAY_PROMPT_V5_PATH.read_text(encoding="utf-8")


def generate_scripts_for_day_plan(
    db_path: Path,
    service_date: str,
    revision: str,
    provider_fn: ProviderCallable | None = None,
    batch_size: int = 6,
    max_requests: int | None = None,
    only_failed_slots: bool = False,
    plan_provider_fn: ProviderCallable | None = None,
    auto_editorial_sheet: bool = True,
    prompt_version: str = "v4",
    daily_context: dict[str, Any] | None = None,
) -> ScriptGenerationReport:
    """
    Generate & validate time-aware radio scripts using Editorial v4 or v5 (real-time FM showrunner):
    - Automatically ensures a frozen daily editorialSheet before scripting (shared by CLI & Worker).
    - Batches strictly within a single daypart, <= 60-min window, AND splits at `requires`
      dependency boundaries & voiced checkpoints (C3 #1 & #2).
    - Traverses ALL events (voiced + pending) in single chronological broadcast order so future
      voiced events NEVER leak memory back into earlier slots (C3 #2).
    - Canonical batch cache key binds provider, model, generation config, BOTH prompt SHAs,
      validator version, editorialSheet hash, exact prior state, facts, neighbors & budgets (C3 #3).
    - When prompt_version='v5' or daily_context is supplied, uses system_v5.txt and binds verified
      daily_context facts (live weather, curated RSS light news, On-This-Day) + NCM listener notes!
    - NEVER deletes already-voiced plan_lines or overwrites plan_events.budget_json on rerun!
    """
    init_db(db_path)
    cfg = load_deepseek_config()
    use_v5 = (prompt_version in ("v5", "system_v5")) or (daily_context is not None)
    system_prompt = load_system_prompt_v5() if use_v5 else load_system_prompt_v4()
    plan_prompt = load_plan_day_prompt_v5() if use_v5 else load_plan_day_prompt_v4()
    sys_prompt_sha = hashlib.sha256(system_prompt.encode("utf-8")).hexdigest()[:16]
    plan_prompt_sha = hashlib.sha256(plan_prompt.encode("utf-8")).hexdigest()[:16]
    prompt_version = "system_v5" if use_v5 else "system_v4"

    if provider_fn is None:
        if cfg.provider == "deepseek":
            provider_fn = lambda sp, up, fb: deepseek_http_call(cfg, sp, up, fb)
        else:
            provider_fn = fixture_provider_call

    # C3 #3: Refuse silently re-scripting an already frozen/published revision under a different model/provider
    with db_session(db_path) as pre_conn:
        pre_plan = pre_conn.execute(
            "SELECT status, summary_json FROM day_plans WHERE service_date = ? AND revision = ?",
            (service_date, revision),
        ).fetchone()
        if not pre_plan:
            raise ValueError(f"DayPlan {service_date}/{revision} not found")
        if pre_plan["status"] in ("frozen", "published", "ready", "validated"):
            prev_rep = (json.loads(pre_plan["summary_json"] or "{}").get("editorialReport") or {})
            prev_model = prev_rep.get("model")
            prev_prov = prev_rep.get("provider")
            if (prev_model and prev_model != cfg.model) or (prev_prov and prev_prov != cfg.provider):
                raise FrozenModelMismatchError(
                    f"Plan {service_date}/{revision} is {pre_plan['status']} with {prev_prov}/{prev_model}; "
                    f"cannot switch to {cfg.provider}/{cfg.model} in-place — create a new revision instead"
                )

    eff_max_requests = max_requests if max_requests is not None else cfg.max_requests
    sheet_ext_requests = 0
    sheet_record: dict[str, Any] = {}
    if auto_editorial_sheet:
        sheet_record = ensure_editorial_sheet(
            db_path,
            service_date,
            revision,
            plan_provider_fn=plan_provider_fn,
            max_requests=eff_max_requests,
            cfg=cfg,
        )
        sheet_ext_requests = int(sheet_record.get("externalRequestsUsed") or 0)

    with db_session(db_path) as conn:
        plan = conn.execute(
            "SELECT * FROM day_plans WHERE service_date = ? AND revision = ?",
            (service_date, revision),
        ).fetchone()
        if not plan:
            raise ValueError(f"DayPlan {service_date}/{revision} not found")

        plan_summary_doc = json.loads(plan["summary_json"] or "{}")
        frozen_sheet = plan_summary_doc.get("editorialSheet") if isinstance(plan_summary_doc.get("editorialSheet"), dict) else {}
        brief_by_slot: dict[str, dict[str, Any]] = dict(frozen_sheet.get("briefBySlot") or {})

        events = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM plan_events WHERE service_date = ? AND revision = ? ORDER BY seq ASC",
                (service_date, revision),
            ).fetchall()
        ]
        tracks_by_id = {
            r["id"]: dict(r)
            for r in conn.execute("SELECT id, work_key, title, artist FROM tracks").fetchall()
        }
        facts = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM calendar_facts WHERE date_start <= ? AND date_end >= ? AND spoiler_level != 'blocked'",
                (service_date, service_date),
            ).fetchall()
        ]
        station_calendar_fact_ids = [f["id"] for f in facts if f["category"] != "music"]

        scoped_fact_rows = [
            dict(r)
            for r in conn.execute(
                """
                SELECT * FROM fact_records
                WHERE review_state = 'approved'
                  AND valid_from <= ? AND valid_to >= ?
                """,
                (service_date, service_date),
            ).fetchall()
        ]
        facts_by_scope: dict[str, list[dict[str, Any]]] = {}
        fact_by_id: dict[str, dict[str, Any]] = {}
        for fr in scoped_fact_rows:
            facts_by_scope.setdefault(fr["scope_id"], []).append(fr)
            fact_by_id[fr["fact_id"]] = fr

        album_scope_by_rec: dict[str, str] = {}
        for em in conn.execute(
            "SELECT recording_version_id, album_id FROM external_matches WHERE state IN ('locked', 'auto_matched') AND album_id != ''"
        ).fetchall():
            album_scope_by_rec[em["recording_version_id"]] = f"album:ncm:{em['album_id']}"

        # Collect already-voiced lines by event_id (NEVER replayed upfront — replayed in chronological order!)
        voiced_lines_by_ev: dict[str, list[dict[str, Any]]] = {}
        for lr in conn.execute(
            """
            SELECT event_id, display_text FROM plan_lines
            WHERE service_date = ? AND revision = ? AND status = 'voiced'
            ORDER BY event_id ASC, seq ASC
            """,
            (service_date, revision),
        ).fetchall():
            voiced_lines_by_ev.setdefault(lr["event_id"], []).append(dict(lr))
        voiced_event_ids = set(voiced_lines_by_ev.keys())

        # Seed avoidOpenings ONLY from past PUBLISHED days (never drafts or future slots!)
        past_openings = [
            str(r["display_text"])[:10]
            for r in conn.execute(
                """
                SELECT pl.display_text
                FROM plan_lines pl
                JOIN published_days pd ON pd.service_date = pl.service_date AND pd.revision = pl.revision
                WHERE pl.service_date < ? AND pl.seq = 1
                ORDER BY pl.service_date DESC, pl.line_id DESC LIMIT 12
                """,
                (service_date,),
            ).fetchall()
        ]

        # Build unified chronological stream of ("voiced", ev) and ("pending", spec)
        timeline_stream: list[tuple[str, dict[str, Any]]] = []
        slot_specs: list[dict[str, Any]] = []
        slot_music_links: dict[str, list[tuple[str, str, int]]] = {}
        skipped_voiced = 0

        for idx, ev in enumerate(events):
            if ev["kind"] not in ("L", "P"):
                continue
            if ev["event_id"] in voiced_event_ids:
                skipped_voiced += 1
                timeline_stream.append(("voiced", ev))
                continue

            prev_m, next_m, pair_verified = _find_audible_neighbors(events, idx)
            prev_t = tracks_by_id.get(prev_m["track_id"]) if prev_m and prev_m["track_id"] else None
            next_t = tracks_by_id.get(next_m["track_id"]) if next_m and next_m["track_id"] else None
            can_back = prev_m is not None and prev_t is not None
            can_pre = next_m is not None and next_t is not None

            links_for_slot: list[tuple[str, str, int]] = []
            if prev_m:
                links_for_slot.append((prev_m["event_id"], "previous", 0))
            if next_m:
                links_for_slot.append((next_m["event_id"], "next", 1))
            slot_music_links[ev["event_id"]] = links_for_slot

            budget = json.loads(ev.get("budget_json") or "{}")
            local_minute = int(
                budget.get("localMinute", ((int(ev["start_sample"]) // SAMPLE_RATE_48K) // 60) % 1440)
            )
            hh, mm = divmod(local_minute, 60)
            planned_local_time = str(budget.get("plannedLocalTime") or f"{hh:02d}:{mm:02d}")
            dp = str(budget.get("daypart") or ev.get("daypart") or daypart_for_minute(local_minute))
            ctx = DAYPART_ACTIVITY_CONTEXT.get(dp, DAYPART_ACTIVITY_CONTEXT["night"])

            frozen_safe_intro_ms = int(next_m["overlap_intro_ms"]) if (can_pre and next_m) else 0

            bound_music_facts: list[dict[str, Any]] = []
            bound_fact_ids: list[str] = list(station_calendar_fact_ids)
            seen_fids: set[str] = set(bound_fact_ids)

            for role_name, m_ev, t_row in (("previous", prev_m, prev_t), ("next", next_m, next_t)):
                if not m_ev or not t_row:
                    continue
                rec_id = m_ev.get("recording_version_id") or t_row["id"]
                scopes_to_check = [rec_id, t_row.get("work_key") or ""]
                if rec_id in album_scope_by_rec:
                    scopes_to_check.append(album_scope_by_rec[rec_id])
                for sc_id in scopes_to_check:
                    if not sc_id:
                        continue
                    for fr in facts_by_scope.get(sc_id, []):
                        if fr["fact_id"] not in seen_fids:
                            seen_fids.add(fr["fact_id"])
                            bound_fact_ids.append(fr["fact_id"])
                            bound_music_facts.append(
                                {
                                    "factId": fr["fact_id"],
                                    "role": role_name,
                                    "targetMusicEventId": m_ev["event_id"],
                                    "scopeKind": fr["scope_kind"],
                                    "fieldName": fr["field_name"],
                                    "value": fr["value"],
                                    "source": fr["source"],
                                    "evidenceRef": fr["evidence_ref"],
                                }
                            )

            exact_titles = {
                str(t["title"]).strip().lower()
                for t in (prev_t, next_t)
                if t and str(t.get("title") or "").strip()
            }
            legacy_matched_details: list[str] = []
            for f in facts:
                if f["category"] == "music" and exact_titles:
                    content_low = f["content"].lower()
                    if any(ttl in content_low for ttl in exact_titles):
                        legacy_matched_details.append(f["content"])
                        if f["id"] not in seen_fids:
                            seen_fids.add(f["id"])
                            bound_fact_ids.append(f["id"])

            # Bind today's verified daily_context facts (live weather, curated RSS news, On-This-Day)
            for dc_f in facts_by_scope.get(service_date, []):
                if dc_f.get("scope_kind") == "daily_context" and dc_f["fact_id"] not in seen_fids:
                    seen_fids.add(dc_f["fact_id"])
                    bound_fact_ids.append(dc_f["fact_id"])

            matched_music_details = [
                f"{mf['fieldName']}: {mf['value']} ({mf['scopeKind']})" for mf in bound_music_facts
            ] + legacy_matched_details

            # Use explicit frozen budget_json.editorialBrief if present; otherwise use editorialSheet briefBySlot
            sheet_brief = dict(brief_by_slot.get(ev["event_id"]) or {})
            explicit_brief = dict(budget.get("editorialBrief") or {})
            raw_brief = explicit_brief if explicit_brief else sheet_brief

            # Rights can ONLY be narrowed, NEVER expanded beyond real audible neighbors & safety windows!
            eff_can_back = bool(can_back and raw_brief.get("canBack", True))
            eff_can_pre = bool(can_pre and raw_brief.get("canPre", True))
            eff_pair_verified = bool(pair_verified and raw_brief.get("pairVerified", pair_verified))
            eff_max_overlap = (
                min(frozen_safe_intro_ms, int(raw_brief.get("maxOverlapMs", frozen_safe_intro_ms)))
                if (eff_can_pre and frozen_safe_intro_ms > 0)
                else 0
            )
            editorial_brief: dict[str, Any] = {
                "purpose": str(raw_brief.get("purpose") or ("detail" if bound_music_facts else "daily")),
                "reason": str(raw_brief.get("reason") or ctx["storyBeat"]),
                "threadId": raw_brief.get("threadId", None),
                "requires": [str(r) for r in (raw_brief.get("requires") or []) if r],
                "canBack": eff_can_back,
                "canPre": eff_can_pre,
                "pairVerified": eff_pair_verified,
                "maxOverlapMs": max(0, eff_max_overlap),
            }
            if raw_brief.get("hookType"):
                editorial_brief["hookType"] = str(raw_brief["hookType"])
            if raw_brief.get("beat"):
                editorial_brief["beat"] = str(raw_brief["beat"])
            if raw_brief.get("standaloneFallback"):
                editorial_brief["standaloneFallback"] = str(raw_brief["standaloneFallback"])

            spec_obj = {
                "slotId": ev["event_id"],
                "serviceDate": service_date,
                "timezone": plan["timezone"],
                "plannedLocalTime": planned_local_time,
                "localMinute": local_minute,
                "daypart": dp,
                "greetingAllowed": bool(budget.get("greetingAllowed", False)),
                "exactTimeAllowed": bool(budget.get("exactTimeAllowed", False)),
                "toleranceMs": int(budget.get("toleranceMs", 300_000)),
                "kind": ev["kind"],
                "storyBeat": ctx["storyBeat"],
                "activityBefore": ctx["activityBefore"],
                "location": ctx["location"],
                "visibleProps": list(ctx["visibleProps"]),
                "continuityState": {},
                "openThreads": [],
                "avoidOpenings": [],
                "recentlyUsedImages": [],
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
                "_prevEventId": prev_m["event_id"] if prev_m else None,
                "_prevRecId": (prev_m.get("recording_version_id") or prev_t["id"]) if (prev_m and prev_t) else None,
                "_nextEventId": next_m["event_id"] if next_m else None,
                "_nextRecId": (next_m.get("recording_version_id") or next_t["id"]) if (next_m and next_t) else None,
                "_promotedByBackfill": bool(budget.get("promotedByBackfill")),
                "verifiedMusicDetails": matched_music_details,
                "verifiedMusicFacts": bound_music_facts,
                "safeIntroMs": frozen_safe_intro_ms,
                "allowedFactIds": bound_fact_ids,
                "editorialBrief": editorial_brief,
                "maxHan": int(budget.get("maxHan", 110)),
                "maxLines": int(budget.get("maxLines", 5)),
                "targetSpeechMs": int(budget.get("targetSpeechMs", 24_000)),
            }
            slot_specs.append(spec_obj)
            timeline_stream.append(("pending", spec_obj))

        # Partition unified chronological stream into ("voiced", ev) checkpoints and ("batch", specs) units
        # so pending batches NEVER cross a voiced checkpoint, daypart, 60-min window, or `requires` edge!
        work_queue: list[tuple[str, Any]] = []
        pending_buf: list[dict[str, Any]] = []
        for item_kind, item_obj in timeline_stream:
            if item_kind == "voiced":
                if pending_buf:
                    for b in _group_slots_without_crossing_daypart(pending_buf, max_batch_size=batch_size):
                        work_queue.append(("batch", b))
                    pending_buf = []
                work_queue.append(("voiced", item_obj))
            else:
                pending_buf.append(item_obj)
        if pending_buf:
            for b in _group_slots_without_crossing_daypart(pending_buf, max_batch_size=batch_size):
                work_queue.append(("batch", b))

        spoken_slots = 0
        voluntary_music_only = 0
        degraded = 0
        degraded_reasons: dict[str, list[str]] = {}
        retried_slots = 0
        total_lines = 0
        approved_spoken_slots: set[str] = set()
        memories: list[str] = []
        previous_summary = ""
        avoid_openings: list[str] = list(past_openings)
        recent_images: list[str] = []
        resolved: dict[str, dict[str, Any]] = {}
        effective_briefs: dict[str, dict[str, Any]] = {}
        batches_executed = 0
        api_requests_count = sheet_ext_requests
        reused_cached_batches = 0

        batch_cache: dict[str, dict[str, dict[str, Any]]] = dict(plan_summary_doc.get("editorialBatchCache") or {})
        editorial_sheet_hash = hashlib.sha256(
            json.dumps(frozen_sheet, sort_keys=True, ensure_ascii=False).encode("utf-8")
        ).hexdigest()[:16]

        def _replay_voiced_event(ev: dict[str, Any]) -> None:
            nonlocal previous_summary
            eid = ev["event_id"]
            approved_spoken_slots.add(eid)
            mn = str(ev.get("memory_note") or "").strip()
            if mn:
                memories.append(mn)
            vlines = voiced_lines_by_ev.get(eid, [])
            if vlines:
                op = str(vlines[0].get("display_text") or "").strip()[:8]
                if op:
                    avoid_openings.append(op)
                full_v = "".join(str(x.get("display_text") or "") for x in vlines)
                for img_word in ("黄昏", "窗", "风", "茶杯", "钟表铺", "炉火"):
                    if img_word in full_v:
                        recent_images.append(img_word)
            previous_summary = "；".join(memories[-4:])

        def _replay_slot_state(slot_id: str, out: dict[str, Any]) -> None:
            nonlocal previous_summary
            out_dir = out.get("direction") or {}
            out_lines = out.get("lines") or []
            if out.get("decision") == "speak" and out_lines and not out_dir.get("validationFailed"):
                approved_spoken_slots.add(slot_id)
                for mem_entry in _extract_memory_entries(out):
                    memories.append(mem_entry)
                opening = str(out_lines[0].get("displayText") or "").strip()[:8]
                if opening:
                    avoid_openings.append(opening)
                full_txt = "".join(str(x.get("displayText") or "") for x in out_lines)
                for img_word in ("黄昏", "窗", "风", "茶杯", "钟表铺", "炉火"):
                    if img_word in full_txt:
                        recent_images.append(img_word)
                previous_summary = "；".join(memories[-4:])

        def _batch_cache_key(b_specs: list[dict[str, Any]]) -> str:
            prov_name = (
                getattr(provider_fn, "__qualname__", None)
                or getattr(provider_fn, "__name__", None)
                or cfg.provider
            )
            canon = {
                "promptVersion": prompt_version,
                "systemPromptSha": sys_prompt_sha,
                "planPromptSha": plan_prompt_sha,
                "validatorVersion": VALIDATOR_VERSION,
                "provider": cfg.provider,
                "providerFn": prov_name,
                "model": cfg.model,
                "generationConfig": {
                    "thinking": "disabled",
                    "response_format": "json_object",
                    "max_tokens_per_slot": 900,
                },
                "planInputHash": plan["input_hash"],
                "editorialSheetHash": editorial_sheet_hash,
                "previousSummary": previous_summary,
                "openThreads": memories[-3:],
                "avoidOpenings": avoid_openings[-8:],
                "recentlyUsedImages": recent_images[-6:],
                "slots": [
                    {
                        "slotId": s["slotId"],
                        "daypart": s["daypart"],
                        "localMinute": s["localMinute"],
                        "greetingAllowed": s["greetingAllowed"],
                        "exactTimeAllowed": s["exactTimeAllowed"],
                        "prev": [
                            s.get("_prevEventId"),
                            s.get("_prevRecId"),
                            (s.get("prevTrack") or {}).get("title"),
                            (s.get("prevTrack") or {}).get("artist"),
                        ],
                        "next": [
                            s.get("_nextEventId"),
                            s.get("_nextRecId"),
                            (s.get("nextTrack") or {}).get("title"),
                            (s.get("nextTrack") or {}).get("artist"),
                        ],
                        "facts": s.get("allowedFactIds") or [],
                        "factVersions": [
                            [mf["factId"], mf.get("evidenceRef") or "", mf.get("value") or ""]
                            for mf in (s.get("verifiedMusicFacts") or [])
                        ],
                        "editorialBrief": s.get("editorialBrief"),
                        "budget": [s["maxHan"], s["maxLines"], s["targetSpeechMs"], s["safeIntroMs"]],
                    }
                    for s in b_specs
                ],
            }
            return hashlib.sha256(json.dumps(canon, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()[:24]

        def _persist_batch_cache() -> None:
            plan_summary_doc["editorialBatchCache"] = batch_cache
            conn.execute(
                "UPDATE day_plans SET summary_json = ?, updated_at = ? WHERE service_date = ? AND revision = ?",
                (json.dumps(plan_summary_doc, ensure_ascii=False), datetime.now(timezone.utc).isoformat(), service_date, revision),
            )
            conn.commit()

        while work_queue:
            w_kind, w_obj = work_queue.pop(0)
            if w_kind == "voiced":
                _replay_voiced_event(w_obj)
                continue

            batch = w_obj
            if not batch:
                continue

            # Resolve editorialBrief.requires against chronologically approved spoken slots BEFORE cache/LLM
            resolved_batch = [_resolve_slot_dependencies(s, approved_spoken_slots) for s in batch]
            for rs in resolved_batch:
                effective_briefs[rs["slotId"]] = dict(rs.get("editorialBrief") or {})

            bkey = _batch_cache_key(resolved_batch)
            cached_batch = batch_cache.get(bkey)
            if cached_batch and all(s["slotId"] in cached_batch for s in resolved_batch):
                reused_cached_batches += 1
                for s in resolved_batch:
                    resolved[s["slotId"]] = cached_batch[s["slotId"]]
                    _replay_slot_state(s["slotId"], resolved[s["slotId"]])
                continue

            # Partial cache hit during only_failed_slots: NEVER leak later cached slots into earlier uncached ones!
            if only_failed_slots and cached_batch:
                leading_cached: list[dict[str, Any]] = []
                idx_first_uncached = 0
                for idx_s, s in enumerate(resolved_batch):
                    if s["slotId"] in cached_batch:
                        leading_cached.append(s)
                        idx_first_uncached = idx_s + 1
                    else:
                        break
                for s in leading_cached:
                    resolved[s["slotId"]] = cached_batch[s["slotId"]]
                    _replay_slot_state(s["slotId"], resolved[s["slotId"]])
                rem_specs = resolved_batch[idx_first_uncached:]
                if not rem_specs:
                    reused_cached_batches += 1
                    continue
                resolved_batch = [
                    s for s in rem_specs if s["slotId"] not in cached_batch
                ]
                # If trailing slots were cached, re-queue them AFTER the uncached prefix so order stays strict!
                if len(resolved_batch) < len(rem_specs):
                    first_miss_run: list[dict[str, Any]] = []
                    rest_after: list[dict[str, Any]] = []
                    in_miss = True
                    for s in rem_specs:
                        if in_miss and s["slotId"] not in cached_batch:
                            first_miss_run.append(s)
                        else:
                            in_miss = False
                            rest_after.append(s)
                    if rest_after:
                        work_queue.insert(0, ("batch", rest_after))
                    resolved_batch = first_miss_run

            if batches_executed >= cfg.max_batches or api_requests_count >= eff_max_requests:
                remaining_batches = [resolved_batch] + [obj for k, obj in work_queue if k == "batch"]
                for rem_batch in remaining_batches:
                    for s in rem_batch:
                        if s["slotId"] in resolved:
                            continue
                        degraded += 1
                        degraded_reasons[s["slotId"]] = [
                            f"request_budget_exceeded:requests={api_requests_count}/{eff_max_requests}"
                        ]
                        resolved[s["slotId"]] = {
                            "slotId": s["slotId"],
                            "decision": "music_only",
                            "trackId": (s.get("nextTrack") or {}).get("id"),
                            "teaser": "留白给音乐。",
                            "lines": [],
                            "direction": {
                                "transition": "clean",
                                "degradedFallback": True,
                                "validationFailed": True,
                                "failureReasons": degraded_reasons[s["slotId"]],
                            },
                            "factIds": [],
                            "memory": "",
                            "storyThread": None,
                            "memoryDelta": [],
                        }
                break
            batches_executed += 1

            # Inject up-to-date chronological continuity per slot
            enriched_batch = []
            for spec in resolved_batch:
                s_copy = {k: v for k, v in spec.items() if not k.startswith("_")}
                s_copy["openThreads"] = memories[-3:]
                s_copy["avoidOpenings"] = avoid_openings[-8:]
                s_copy["recentlyUsedImages"] = recent_images[-6:]
                s_copy["continuityState"] = {"previousSummary": previous_summary}
                enriched_batch.append(s_copy)

            payload = {
                "serviceDate": service_date,
                "timezone": plan["timezone"],
                "daypart": enriched_batch[0]["daypart"],
                "holidayFacts": [f for f in facts if f["category"] == "holiday"],
                "loreFacts": [f for f in facts if f["category"] == "lore"],
                "previousSummary": previous_summary,
                "avoidOpenings": avoid_openings[-8:],
                "slots": enriched_batch,
            }
            if daily_context is not None:
                payload["dailyContext"] = daily_context

            api_requests_count += 1
            raw, finish_reason = provider_fn(system_prompt, payload, None)
            if finish_reason == "length" and len(resolved_batch) > 1:
                mid = len(resolved_batch) // 2
                work_queue.insert(0, ("batch", resolved_batch[mid:]))
                work_queue.insert(0, ("batch", resolved_batch[:mid]))
                continue

            valid_map, err_map = validate_batch_response(raw, enriched_batch)
            resolved.update(valid_map)

            failed_specs = [s for s in enriched_batch if s["slotId"] not in valid_map]
            if failed_specs:
                if api_requests_count < eff_max_requests:
                    retried_slots += len(failed_specs)
                    retry_payload = {**payload, "slots": failed_specs}
                    api_requests_count += 1
                    raw2, _ = provider_fn(system_prompt, retry_payload, err_map)
                    valid_map2, err_map2 = validate_batch_response(raw2, failed_specs)
                    resolved.update(valid_map2)
                else:
                    err_map2 = {s["slotId"]: [f"request_budget_exceeded:requests={api_requests_count}/{eff_max_requests}"] for s in failed_specs}

                for s in failed_specs:
                    if s["slotId"] not in resolved:
                        degraded += 1
                        reasons_for_slot = err_map2.get(s["slotId"]) or err_map.get(s["slotId"]) or ["validation_failed"]
                        degraded_reasons[s["slotId"]] = list(reasons_for_slot)
                        resolved[s["slotId"]] = {
                            "slotId": s["slotId"],
                            "decision": "music_only",
                            "trackId": (s.get("nextTrack") or {}).get("id"),
                            "teaser": "留白给音乐。",
                            "lines": [],
                            "direction": {
                                "transition": "clean",
                                "degradedFallback": True,
                                "validationFailed": True,
                                "failureReasons": list(reasons_for_slot),
                            },
                            "factIds": [],
                            "memory": "",
                        }

            batch_valid_only = {
                s["slotId"]: resolved[s["slotId"]]
                for s in enriched_batch
                if not (resolved[s["slotId"]].get("direction") or {}).get("validationFailed")
            }
            if batch_valid_only:
                entry = dict(batch_cache.get(bkey) or {})
                entry.update(batch_valid_only)
                batch_cache[bkey] = entry
                _persist_batch_cache()

            for s in enriched_batch:
                _replay_slot_state(s["slotId"], resolved[s["slotId"]])

        # Persist ONLY newly generated (non-voiced) events & compute C4 editorialMetrics
        purpose_dist: dict[str, int] = {}
        unannounced_count = 0
        opening_seen: set[str] = set()
        duplicate_openings = 0
        backfilled_slots = 0
        thread_stats = {
            "threadId": (frozen_sheet.get("thread") or {}).get("threadId") if isinstance(frozen_sheet.get("thread"), dict) else None,
            "totalBeats": 0,
            "succeededBeats": 0,
            "fallbackBeats": 0,
            "heldBeats": 0,
        }

        for spec in slot_specs:
            sid = spec["slotId"]
            out = resolved[sid]
            lines = out.get("lines") or []
            out_dir = out.get("direction") or {}
            orig_brief = spec.get("editorialBrief") or {}
            eff_brief = effective_briefs.get(sid) or orig_brief

            p_key = str(eff_brief.get("purpose") or "daily")
            purpose_dist[p_key] = purpose_dist.get(p_key, 0) + 1
            if spec.get("_promotedByBackfill"):
                backfilled_slots += 1
            if orig_brief.get("threadId"):
                thread_stats["totalBeats"] += 1
                if eff_brief.get("threadId") and out.get("decision") == "speak" and lines:
                    thread_stats["succeededBeats"] += 1
                elif eff_brief.get("purpose") == "hold":
                    thread_stats["heldBeats"] += 1
                elif out.get("decision") == "speak" and lines:
                    thread_stats["fallbackBeats"] += 1

            if out["decision"] == "speak" and lines:
                spoken_slots += 1
                full_disp = "".join(str(ln.get("displayText") or "") for ln in lines)
                op_key = str(lines[0].get("displayText") or "").strip()[:6]
                if op_key:
                    if op_key in opening_seen:
                        duplicate_openings += 1
                    opening_seen.add(op_key)
                titles_to_check = [
                    str((spec.get(k) or {}).get("title") or "").strip()
                    for k in ("prevTrack", "nextTrack")
                    if (spec.get(k) or {}).get("title")
                ]
                if not any(t and t in full_disp for t in titles_to_check):
                    unannounced_count += 1
            elif out["decision"] == "music_only" and not out_dir.get("validationFailed") and not out_dir.get("degradedFallback"):
                voluntary_music_only += 1

            conn.execute(
                "DELETE FROM plan_lines WHERE service_date = ? AND revision = ? AND event_id = ? AND status != 'voiced'",
                (service_date, revision, sid),
            )
            conn.execute(
                "DELETE FROM event_music_links WHERE service_date = ? AND revision = ? AND speech_event_id = ?",
                (service_date, revision, sid),
            )
            for music_eid, role_name, pos_idx in slot_music_links.get(sid, []):
                conn.execute(
                    """
                    INSERT INTO event_music_links (
                        service_date, revision, speech_event_id, music_event_id, role, position
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (service_date, revision, sid, music_eid, role_name, pos_idx),
                )

            dir_payload = dict(out.get("direction") or {})
            dir_payload["decision"] = out.get("decision", "speak")
            if out.get("transition"):
                dir_payload["transition"] = out["transition"]
            if out.get("mixMode"):
                dir_payload["mixMode"] = out["mixMode"]
            if out.get("requestedOverlapMs") is not None:
                dir_payload["requestedOverlapMs"] = int(out["requestedOverlapMs"])
            if "storyThread" in out:
                dir_payload["storyThread"] = out.get("storyThread")
            if "memoryDelta" in out:
                dir_payload["memoryDelta"] = list(out.get("memoryDelta") or [])
            if dir_payload["decision"] == "music_only":
                lines = []

            projected_memories = _extract_memory_entries(out)
            memory_note_str = "；".join(projected_memories)

            has_per_line_facts = any("factIds" in ln for ln in lines)
            if has_per_line_facts:
                agg: list[str] = []
                for ln in lines:
                    for fid in ln.get("factIds") or []:
                        if fid not in agg:
                            agg.append(fid)
                cited_fact_ids = agg
            else:
                cited_fact_ids = list(out.get("factIds") or [])

            raw_teaser = out.get("teaser")
            if isinstance(raw_teaser, list):
                teaser_str = " · ".join(str(x).strip() for x in raw_teaser if str(x).strip())
            elif raw_teaser is None:
                teaser_str = ""
            else:
                teaser_str = str(raw_teaser).strip()
            conn.execute(
                """
                UPDATE plan_events
                SET teaser = ?, direction_json = ?, memory_note = ?, fact_ids_json = ?
                WHERE event_id = ?
                """,
                (
                    teaser_str,
                    json.dumps(dir_payload, ensure_ascii=False),
                    memory_note_str,
                    json.dumps(cited_fact_ids, ensure_ascii=False),
                    sid,
                ),
            )
            slot_mf_by_id = {mf["factId"]: mf for mf in spec.get("verifiedMusicFacts") or []}
            for l_idx, line in enumerate(lines, start=1):
                line_id = f"{sid}-L{l_idx:02d}"
                d_txt = str(line["displayText"]).strip()
                t_txt = str(line["ttsText"]).strip()
                s_hash = compute_script_hash(t_txt)
                raw_pause = line.get("pauseAfterMs")
                if raw_pause is None:
                    pause_ms = 0 if l_idx == len(lines) else 320
                else:
                    pause_ms = max(0, min(10000, int(raw_pause)))
                conn.execute(
                    """
                    INSERT INTO plan_lines (
                        line_id, service_date, revision, event_id, seq,
                        display_text, tts_text, script_hash, pause_after_ms, status
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending_voice')
                    """,
                    (line_id, service_date, revision, sid, l_idx, d_txt, t_txt, s_hash, pause_ms),
                )
                conn.execute("DELETE FROM line_fact_refs WHERE line_id = ?", (line_id,))
                line_fids = list(line.get("factIds") or []) if has_per_line_facts else (cited_fact_ids if l_idx == 1 else [])
                for fid in line_fids:
                    mf = slot_mf_by_id.get(fid)
                    fr = fact_by_id.get(fid)
                    conn.execute(
                        """
                        INSERT INTO line_fact_refs (
                            line_id, fact_version_id, target_music_event_id, scope_kind
                        ) VALUES (?, ?, ?, ?)
                        """,
                        (
                            line_id,
                            fid,
                            mf["targetMusicEventId"] if mf else None,
                            (mf["scopeKind"] if mf else (fr["scope_kind"] if fr else "station_calendar")),
                        ),
                    )
                total_lines += 1

        now_iso = datetime.now(timezone.utc).isoformat()
        readiness = assess_script_readiness(conn, service_date, revision)
        total_attempted = len(slot_specs)
        exceeded_failure_gate = (degraded > 0) or (not readiness["ok"])
        next_plan_status = "script_failed" if exceeded_failure_gate else "scripted"
        existing_summary = dict(plan_summary_doc)
        existing_summary["editorialReport"] = {
            "provider": cfg.provider,
            "model": cfg.model,
            "promptVersion": prompt_version,
            "systemPromptSha": sys_prompt_sha,
            "planPromptSha": plan_prompt_sha,
            "validatorVersion": VALIDATOR_VERSION,
            "editorialSheetStatus": frozen_sheet.get("status"),
            "editorialSheetSource": frozen_sheet.get("source"),
            "totalSlots": total_attempted,
            "spokenSlots": spoken_slots,
            "voluntaryMusicOnly": voluntary_music_only,
            "degradedValidationFailures": degraded,
            "retriedSlots": retried_slots,
            "batchesExecuted": batches_executed,
            "apiRequestsCount": api_requests_count,
            "sheetRequestsCount": int(sheet_record.get("apiRequestsUsed") or 0),
            "maxRequestsBudget": eff_max_requests,
            "reusedCachedBatches": reused_cached_batches,
            "blockedByFailureGate": exceeded_failure_gate,
            "failureReasons": degraded_reasons,
            "readiness": readiness,
            "editorialMetrics": {
                "purposeDistribution": purpose_dist,
                "unannouncedTrackRatio": round(unannounced_count / max(1, spoken_slots), 3),
                "voluntaryMusicOnly": voluntary_music_only,
                "rejectedSlots": degraded,
                "backfilledSlots": backfilled_slots,
                "duplicateOpeningCount": duplicate_openings,
                "storyThreadStats": thread_stats,
            },
            "updatedAt": now_iso,
        }
        conn.execute(
            "UPDATE day_plans SET status = ?, summary_json = ?, updated_at = ? WHERE service_date = ? AND revision = ?",
            (next_plan_status, json.dumps(existing_summary, ensure_ascii=False), now_iso, service_date, revision),
        )

    return ScriptGenerationReport(
        service_date=service_date,
        revision=revision,
        provider=cfg.provider,
        prompt_version=prompt_version,
        total_slots=len(slot_specs),
        skipped_already_voiced_slots=skipped_voiced,
        spoken_slots=spoken_slots,
        degraded_to_music_only=degraded,
        total_lines=total_lines,
        retried_slots=retried_slots,
        batches_count=batches_executed,
        plan_status=next_plan_status,
        blocked_by_failure_gate=exceeded_failure_gate,
        api_requests_count=api_requests_count,
        reused_cached_batches=reused_cached_batches,
        failure_reasons=degraded_reasons,
    )


def assess_script_readiness(conn: Any, service_date: str, revision: str) -> dict[str, Any]:
    """
    Single read-only source of truth shared by editor, TTS export/finalize, preflight, worker, and CLI.
    Classifies EVERY L/P event strictly into one of:
      speak | voluntary_music_only | hold | invalid | missing
    Any invalid or missing slot causes ok=False (fail-closed).
    """
    lp_events = [
        dict(r)
        for r in conn.execute(
            """
            SELECT event_id, kind, budget_json, direction_json
            FROM plan_events
            WHERE service_date = ? AND revision = ? AND kind IN ('L', 'P')
            ORDER BY seq ASC
            """,
            (service_date, revision),
        ).fetchall()
    ]
    lines_by_ev: dict[str, list[dict[str, Any]]] = {}
    for lr in conn.execute(
        """
        SELECT line_id, event_id, display_text, tts_text, status
        FROM plan_lines
        WHERE service_date = ? AND revision = ?
        ORDER BY event_id ASC, seq ASC
        """,
        (service_date, revision),
    ).fetchall():
        lines_by_ev.setdefault(lr["event_id"], []).append(dict(lr))

    counts = {
        "speak": 0,
        "voluntary_music_only": 0,
        "hold": 0,
        "invalid": 0,
        "missing": 0,
    }
    invalid_slots: list[dict[str, Any]] = []
    missing_slots: list[str] = []

    for ev in lp_events:
        eid = ev["event_id"]
        ev_lines = lines_by_ev.get(eid, [])
        try:
            direction = json.loads(ev.get("direction_json") or "{}")
        except Exception:
            direction = {}
        try:
            budget = json.loads(ev.get("budget_json") or "{}")
        except Exception:
            budget = {}
        brief = budget.get("editorialBrief") if isinstance(budget.get("editorialBrief"), dict) else {}

        decision = direction.get("decision")
        has_val_fail = bool(direction.get("validationFailed")) or bool(direction.get("degradedFallback"))
        fail_reasons = list(direction.get("failureReasons") or [])

        if has_val_fail:
            counts["invalid"] += 1
            invalid_slots.append(
                {"slotId": eid, "reasons": fail_reasons or ["validation_failed"]}
            )
            continue

        if decision == "music_only":
            if ev_lines:
                counts["invalid"] += 1
                invalid_slots.append(
                    {"slotId": eid, "reasons": ["music_only_has_residual_lines"]}
                )
            elif brief.get("purpose") == "hold":
                counts["hold"] += 1
            else:
                counts["voluntary_music_only"] += 1
            continue

        if ev_lines:
            bad_lines = [
                ln["line_id"]
                for ln in ev_lines
                if not str(ln.get("display_text") or "").strip()
                or not str(ln.get("tts_text") or "").strip()
            ]
            if bad_lines:
                counts["invalid"] += 1
                invalid_slots.append(
                    {"slotId": eid, "reasons": [f"empty_line_text:{','.join(bad_lines)}"]}
                )
            else:
                counts["speak"] += 1
            continue

        if decision == "speak":
            counts["invalid"] += 1
            invalid_slots.append({"slotId": eid, "reasons": ["speak_decision_missing_lines"]})
        else:
            counts["missing"] += 1
            missing_slots.append(eid)

    ok = len(invalid_slots) == 0 and len(missing_slots) == 0
    if ok:
        next_action = "ready_for_voice"
    elif invalid_slots:
        next_action = "retry_failed_slots"
    else:
        next_action = "run_script"

    return {
        "ok": ok,
        "serviceDate": service_date,
        "revision": revision,
        "totalSlots": len(lp_events),
        "counts": counts,
        "invalidSlots": invalid_slots,
        "missingSlots": missing_slots,
        "nextAction": next_action,
    }


def retry_failed_slots(
    db_path: Path,
    service_date: str,
    revision: str,
    provider_fn: ProviderCallable | None = None,
    max_requests: int | None = None,
) -> dict[str, Any]:
    """
    Targeted repair entry for unresolved invalid/missing slots (G2):
    - Preserves already-voiced takes and valid cached slots.
    - Invalidates cache entries for failed slots AND any non-voiced downstream slots whose
      editorialBrief.requires depends on them.
    - Records structured attempt/remainingBudget/nextAction diagnostics.
    """
    init_db(db_path)
    with db_session(db_path) as conn:
        before = assess_script_readiness(conn, service_date, revision)
        if before["ok"]:
            return {
                "serviceDate": service_date,
                "revision": revision,
                "repaired": False,
                "readiness": before,
                "nextAction": "ready_for_voice",
            }
        plan = conn.execute(
            "SELECT summary_json FROM day_plans WHERE service_date = ? AND revision = ?",
            (service_date, revision),
        ).fetchone()
        if not plan:
            raise ValueError(f"DayPlan {service_date}/{revision} not found")
        summary_doc = json.loads(plan["summary_json"] or "{}")
        failed_ids = {x["slotId"] for x in before["invalidSlots"]} | set(before["missingSlots"])

        # Collect transitive downstream dependents whose editorialBrief.requires touches a failed slot
        lp_rows = conn.execute(
            "SELECT event_id, budget_json FROM plan_events WHERE service_date = ? AND revision = ? AND kind IN ('L', 'P') ORDER BY seq ASC",
            (service_date, revision),
        ).fetchall()
        sheet_briefs = (summary_doc.get("editorialSheet") or {}).get("briefBySlot") or {}
        affected = set(failed_ids)
        changed = True
        while changed:
            changed = False
            for r in lp_rows:
                eid = r["event_id"]
                if eid in affected:
                    continue
                b = json.loads(r["budget_json"] or "{}")
                merged_brief = {**(sheet_briefs.get(eid) or {}), **(b.get("editorialBrief") or {})}
                reqs = set(merged_brief.get("requires") or [])
                if reqs & affected:
                    affected.add(eid)
                    changed = True

        # Strip ONLY affected slots from editorialBatchCache so healthy slots stay cached
        bcache = dict(summary_doc.get("editorialBatchCache") or {})
        cleaned_cache: dict[str, dict[str, Any]] = {}
        for bk, bmap in bcache.items():
            if not isinstance(bmap, dict):
                continue
            rem = {sid: val for sid, val in bmap.items() if sid not in affected}
            if rem:
                cleaned_cache[bk] = rem
        summary_doc["editorialBatchCache"] = cleaned_cache
        repair_attempt = int(summary_doc.get("repairAttempts") or 0) + 1
        summary_doc["repairAttempts"] = repair_attempt
        conn.execute(
            "UPDATE day_plans SET summary_json = ?, updated_at = ? WHERE service_date = ? AND revision = ?",
            (json.dumps(summary_doc, ensure_ascii=False), datetime.now(timezone.utc).isoformat(), service_date, revision),
        )

    rep = generate_scripts_for_day_plan(
        db_path,
        service_date,
        revision,
        provider_fn=provider_fn,
        max_requests=max_requests,
        only_failed_slots=True,
    )
    with db_session(db_path) as conn:
        after = assess_script_readiness(conn, service_date, revision)
        # If voice takes already exist for everything and scripts are now clean, recompute status via tts_exchange
        if after["ok"]:
            from .tts_exchange import _finalize_plan_voice_status
            _, final_st = _finalize_plan_voice_status(
                conn, service_date, revision, datetime.now(timezone.utc).isoformat()
            )
        else:
            final_st = rep.plan_status

    eff_budget = max_requests if max_requests is not None else load_deepseek_config().max_requests
    return {
        "serviceDate": service_date,
        "revision": revision,
        "attempt": repair_attempt,
        "affectedSlots": sorted(affected),
        "apiRequestsUsed": rep.api_requests_count,
        "remainingBudget": max(0, eff_budget - rep.api_requests_count),
        "planStatus": final_st,
        "readiness": after,
        "nextAction": after["nextAction"] if not after["ok"] else ("ready_to_render" if final_st == "validated" else "export_tts"),
    }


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
