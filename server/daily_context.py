"""
Multi-Source Real-Time Daily Context Engine for Sandrone Radio (CH 0713) v5.

Gathers, sanitizes, and caches 6 grounded real-world & character context sources:
1. Live Weather (Open-Meteo, free & keyless, default Shanghai 31.2304, 121.4737)
2. Curated Light News RSS (sspai, gcores, 36kr, ithome; filtered for calm radio tone)
3. On This Day in History (Baidu Baike eventsOnHistory JSON, prioritizing music/science/tech/arts)
4. Exact Time-of-Day Urban Human Rhythm + Holidays / Solar Terms
5. Sandrone & Fatui Character Micro-Events (Columbina, afternoon tea, Pulonia, 7-day cooldown)
6. NetEase Cloud Music (NCM) Hot Comments sanitized into anonymous "listener notes"

All live network fetches have strict timeouts, clean offline fallback, and zero hallucination:
only verified facts returned by these collectors are persisted into SQLite `fact_records`.
"""
from __future__ import annotations

import hashlib
import html
import json
import os
import re
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from .db import db_session, init_db

LORE_BANK_PATH = Path(__file__).resolve().parent / "data" / "sandrone_lore_bank.json"

DEFAULT_CITY = os.environ.get("RADIO_CITY", "上海")
DEFAULT_LAT = float(os.environ.get("RADIO_CITY_LAT", "31.2304"))
DEFAULT_LON = float(os.environ.get("RADIO_CITY_LON", "121.4737"))
DEFAULT_RSS_FEEDS: tuple[tuple[str, str], ...] = (
    ("少数派", "https://sspai.com/feed"),
    ("机核", "https://www.gcores.com/rss"),
    ("36氪", "https://36kr.com/feed"),
    ("IT之家", "https://www.ithome.com/rss/"),
)

# WMO Weather interpretation codes -> natural Chinese descriptions + sensory hints
_WMO_CODE_MAP: dict[int, tuple[str, str]] = {
    0: ("晴朗", "天空清透，空气干爽"),
    1: ("大部晴朗", "云不多，光线干净"),
    2: ("多云", "云层薄厚不一，天色柔和"),
    3: ("阴天", "天色压得低，适合室内灯光"),
    45: ("有雾", "窗外蒙着一层淡雾"),
    48: ("冻雾", "雾气带着冷意，玻璃容易结霜"),
    51: ("细毛毛雨", "细雨沾在玻璃上，路面微湿"),
    53: ("毛毛雨", "雨丝细密，空气润湿"),
    55: ("密毛毛雨", "雨声轻密，空气微凉"),
    61: ("小雨", "窗外下着小雨，街灯在湿路面上拉长"),
    63: ("中雨", "雨势不小，正好躲在屋里听歌"),
    65: ("大雨", "雨点打在窗檐上很密，室内显得更安静"),
    71: ("小雪", "飘着细雪，世界静得像按了静音"),
    73: ("中雪", "雪落得密，空气清冷"),
    75: ("大雪", "大雪纷飞，最适合守着热茶和留声机"),
    80: ("阵雨", "一阵一阵的雨，说停就停"),
    81: ("中等阵雨", "雨势起伏不定"),
    95: ("雷阵雨", "远处有闷雷和急雨"),
}

# Filter out harsh/distressing/clickbait/spam news items unsuitable for a calm companion radio
_RSS_BLOCK_RE = re.compile(
    r"(死亡|遇难|坠机|枪击|爆炸|战争|导弹|地震|台风预警|诈骗|犯罪|判刑|逮捕|涉黄|赌博|"
    r"股价暴跌|爆雷|裁员|破产|领券|立减|补贴|京东|淘宝|拼多多|双十一|618|限时特惠|推广|"
    r"震惊|必看|惨案|自杀|谋杀|袭击|政变|冲突升级)"
)
_RSS_PREFER_RE = re.compile(
    r"(音乐|唱片|耳机|声音|电影|动画|游戏|原声|独立游戏|天文|太空|望远镜|火箭|科学|物理|"
    r"咖啡|茶|书|阅读|设计|摄影|建筑|城市|上海|展览|博物馆|手表|机械|AI|开源|芯片|机器人|复古)"
)

# On-This-Day filtering: keep music/science/arts/tech/history milestones, skip heavy disasters
_OTD_BLOCK_RE = re.compile(r"(大屠杀|战争|轰炸|政变|地震|空难|海难|处决|暗杀|暴乱|侵略|惨案|逝世|去世|病逝)")
_OTD_PREFER_RE = re.compile(
    r"(音乐|交响|钢琴|歌剧|唱片|广播|电台|电影|动画|文学|小说|科学|发现|发明|望远镜|"
    r"航天|卫星|月球|计算机|数学|物理|化学|钟表|机械|铁路|大学|博物馆|诺贝尔|画家|作曲)"
)

# NetEase Cloud Music hot comment noise filters
_NCM_NOISE_RE = re.compile(
    r"(yyds|打卡|签到|日推|前排|热评|点赞|赞我|互赞|刷屏|复制粘贴|加微信|vx|qq群|广告|代练|"
    r"考试必过|高考加油|考研上岸|明天表白|分手的第|第\d+天|祝我生日快乐|许愿|锦鲤|接好运|"
    r"bushi|doge|哈哈哈哈哈|笑死|绝绝子|家人们谁懂)"
)
_HTML_TAG_RE = re.compile(r"<[^>]+>")


def _strip_html(text: str) -> str:
    s = _HTML_TAG_RE.sub("", html.unescape(text or ""))
    s = s.replace("|", "：").replace("\r", " ").replace("\n", " ")
    return re.sub(r"\s+", " ", s).strip()


def _http_get_text(url: str, *, timeout: float = 8.0) -> str:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "SandroneRadio/5.0 (+CH0713; local-personal-radio)",
            "Accept": "application/json, application/rss+xml, application/xml, text/xml;q=0.9, */*;q=0.8",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
        return raw.decode("utf-8", errors="replace")


def fetch_shanghai_weather(
    *,
    city: str = DEFAULT_CITY,
    lat: float = DEFAULT_LAT,
    lon: float = DEFAULT_LON,
    tz: str = "Asia/Shanghai",
    timeout: float = 8.0,
    fetcher: Any | None = None,
) -> dict[str, Any] | None:
    """Fetch real-time + daily weather from keyless Open-Meteo and translate into radio sensory cues."""
    url = (
        f"https://api.open-meteo.com/v1/forecast?"
        f"latitude={lat:.4f}&longitude={lon:.4f}"
        f"&current=temperature_2m,apparent_temperature,relative_humidity_2m,weather_code,wind_speed_10m"
        f"&daily=temperature_2m_max,temperature_2m_min,sunrise,sunset,weather_code"
        f"&timezone={tz.replace('/', '%2F')}&forecast_days=1"
    )
    try:
        raw = (fetcher or _http_get_text)(url, timeout=timeout)
        data = json.loads(raw)
        cur = data.get("current") or {}
        daily = data.get("daily") or {}
        temp = float(cur["temperature_2m"])
        feels = float(cur.get("apparent_temperature", temp))
        humidity = int(round(float(cur.get("relative_humidity_2m", 60))))
        wcode = int(cur.get("weather_code", 0))
        wind = float(cur.get("wind_speed_10m", 0.0))
        condition, sensory = _WMO_CODE_MAP.get(wcode, ("多云", "天色平静"))

        tmax = float((daily.get("temperature_2m_max") or [temp])[0])
        tmin = float((daily.get("temperature_2m_min") or [temp])[0])
        sunrise = str((daily.get("sunrise") or [""])[0])[-5:]
        sunset = str((daily.get("sunset") or [""])[0])[-5:]

        if feels <= 2.0:
            temp_feel = "冷得刺骨，窗户容易起雾，手不太想伸出被窝"
        elif feels <= 10.0:
            temp_feel = "带着冬日凉意，适合热茶和暖色灯光"
        elif feels <= 20.0:
            temp_feel = "气温舒服，风里带一点清凉"
        elif feels <= 28.0:
            temp_feel = "温暖甚至微热，窗边有晚风会舒服很多"
        else:
            temp_feel = "闷热，适合冰饮和清透一点的器乐"

        summary = (
            f"{city}实时天气（{cur.get('time', '')}）：{condition}，气温 {temp:.1f}°C"
            f"（体感 {feels:.1f}°C），相对湿度 {humidity}%，风速 {wind:.1f} km/h；"
            f"今日气温 {tmin:.0f}°C–{tmax:.0f}°C"
            + (f"，日出 {sunrise}、日落 {sunset}" if sunrise and sunset else "")
            + f"。感官氛围：{sensory}，{temp_feel}。"
        )
        return {
            "city": city,
            "observedAt": cur.get("time", ""),
            "temperatureC": round(temp, 1),
            "apparentTemperatureC": round(feels, 1),
            "humidityPct": humidity,
            "windKmh": round(wind, 1),
            "weatherCode": wcode,
            "condition": condition,
            "tempMinC": round(tmin, 1),
            "tempMaxC": round(tmax, 1),
            "sunrise": sunrise,
            "sunset": sunset,
            "sensoryHint": f"{sensory}；{temp_feel}",
            "summary": summary,
            "source": "open-meteo",
        }
    except Exception:
        return None


def fetch_rss_headlines(
    feeds: tuple[tuple[str, str], ...] = DEFAULT_RSS_FEEDS,
    *,
    max_items: int = 5,
    timeout: float = 7.0,
    fetcher: Any | None = None,
) -> list[dict[str, Any]]:
    """Fetch and filter calm, radio-worthy light news headlines from curated Chinese RSS feeds."""
    candidates: list[tuple[int, dict[str, Any]]] = []
    seen_titles: set[str] = set()

    for source_name, url in feeds:
        try:
            xml_text = (fetcher or _http_get_text)(url, timeout=timeout)
            root = ET.fromstring(xml_text)
        except Exception:
            continue

        # Support both RSS 2.0 (<item>) and Atom (<entry>)
        entries = root.findall(".//item")
        is_atom = False
        if not entries:
            entries = root.findall(".//{http://www.w3.org/2005/Atom}entry")
            is_atom = True

        per_source = 0
        for el in entries[:25]:
            if is_atom:
                title = _strip_html(el.findtext("{http://www.w3.org/2005/Atom}title") or "")
                desc = _strip_html(
                    el.findtext("{http://www.w3.org/2005/Atom}summary")
                    or el.findtext("{http://www.w3.org/2005/Atom}content")
                    or ""
                )
                pub = _strip_html(
                    el.findtext("{http://www.w3.org/2005/Atom}updated")
                    or el.findtext("{http://www.w3.org/2005/Atom}published")
                    or ""
                )
            else:
                title = _strip_html(el.findtext("title") or "")
                desc = _strip_html(el.findtext("description") or "")
                pub = _strip_html(el.findtext("pubDate") or "")

            if len(title) < 8 or len(title) > 90:
                continue
            norm = re.sub(r"\W+", "", title.lower())
            if norm in seen_titles:
                continue
            if _RSS_BLOCK_RE.search(title) or _RSS_BLOCK_RE.search(desc[:140]):
                continue

            seen_titles.add(norm)
            score = 10
            if _RSS_PREFER_RE.search(title):
                score += 8
            if _RSS_PREFER_RE.search(desc[:180]):
                score += 4
            if source_name in ("少数派", "机核"):
                score += 3  # Higher radio/culture/lifestyle affinity
            snippet = desc[:120].rstrip("，,；; ")
            candidates.append(
                (
                    score,
                    {
                        "source": source_name,
                        "title": title,
                        "summary": snippet if snippet and snippet != title else "",
                        "publishedAt": pub[:32],
                    },
                )
            )
            per_source += 1
            if per_source >= 4:
                break

    candidates.sort(key=lambda x: (-x[0], x[1]["source"], x[1]["title"]))
    # Ensure diversity across sources (at most 2 per feed)
    picked: list[dict[str, Any]] = []
    source_counts: dict[str, int] = {}
    for _, item in candidates:
        sc = source_counts.get(item["source"], 0)
        if sc >= 2:
            continue
        source_counts[item["source"]] = sc + 1
        picked.append(item)
        if len(picked) >= max_items:
            break
    return picked


def fetch_on_this_day(
    month: int,
    day: int,
    *,
    max_items: int = 3,
    timeout: float = 7.0,
    fetcher: Any | None = None,
) -> list[dict[str, Any]]:
    """Fetch curated Chinese 'On This Day' milestones from Baidu Baike JSON, prioritizing music/science/arts."""
    mm = f"{month:02d}"
    mmdd = f"{month:02d}{day:02d}"
    url = f"https://baike.baidu.com/cms/home/eventsOnHistory/{mm}.json"
    try:
        raw = (fetcher or _http_get_text)(url, timeout=timeout)
        doc = json.loads(raw)
        rows = (doc.get(mm) or {}).get(mmdd) or []
    except Exception:
        return []

    scored: list[tuple[int, dict[str, Any]]] = []
    for r in rows:
        year = str(r.get("year") or "").strip()
        title = _strip_html(str(r.get("title") or ""))
        desc = _strip_html(str(r.get("desc") or ""))
        if not year or len(title) < 6:
            continue
        blob = f"{title} {desc}"
        if _OTD_BLOCK_RE.search(blob):
            continue
        score = 5
        if _OTD_PREFER_RE.search(blob):
            score += 12
        # Prefer modern/relatable historical range (1700-2024)
        if year.isdigit() and 1700 <= int(year) <= 2024:
            score += 4
        scored.append(
            (
                score,
                {
                    "year": year,
                    "title": title[:110],
                    "desc": desc[:140],
                    "source": "baike-on-this-day",
                },
            )
        )

    scored.sort(key=lambda x: (-x[0], x[1]["year"]))
    return [it for _, it in scored[:max_items]]


def get_clock_and_calendar_slice(
    service_date: str,
    hour: int,
    *,
    city: str = DEFAULT_CITY,
    tz: str = "Asia/Shanghai",
) -> dict[str, Any]:
    """Build realistic human-rhythm context for the current date, holiday/solar-term, and exact hour."""
    d = date.fromisoformat(service_date)
    weekday_cn = ["星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日"][d.weekday()]
    is_weekend = d.weekday() >= 5

    # Major fixed solar holidays & seasonal windows
    md = (d.month, d.day)
    holiday = None
    if md == (1, 1):
        holiday = "元旦"
    elif md in ((1, 2), (1, 3)):
        holiday = "元旦假期"
    elif md == (2, 14):
        holiday = "情人节"
    elif md == (5, 1):
        holiday = "劳动节"
    elif md == (6, 1):
        holiday = "儿童节"
    elif md == (10, 1):
        holiday = "国庆节"
    elif md == (12, 24):
        holiday = "平安夜"
    elif md == (12, 25):
        holiday = "圣诞节"
    elif md == (12, 31):
        holiday = "跨年夜"

    # Approximate solar terms around key dates
    solar_terms = {
        (1, 5): "小寒", (1, 6): "小寒", (1, 20): "大寒",
        (2, 4): "立春", (3, 20): "春分", (4, 4): "清明", (4, 5): "清明",
        (5, 5): "立夏", (6, 21): "夏至", (8, 7): "立秋", (9, 22): "秋分",
        (11, 7): "立冬", (12, 21): "冬至", (12, 22): "冬至",
    }
    solar_term = solar_terms.get(md)

    # Hour-accurate Shanghai urban life rhythm (vivid & restrained, never cheesy)
    if 0 <= hour < 5:
        band = "凌晨深更"
        people_doing = "整座城市几乎都熄了灯，只剩还没睡着的夜猫子、值夜班的人，或者刚收尾完最后一件事对着屏幕发呆的人"
    elif 5 <= hour < 8:
        band = "清晨"
        people_doing = "天色刚发亮，早起的人在烧水冲咖啡、赶早班地铁，窗外街道慢慢有了声响"
    elif 8 <= hour < 11:
        band = "上午"
        people_doing = (
            "假期或周末的上午，刚睡到自然醒、懒洋洋决定今天怎么打发时间"
            if (is_weekend or holiday)
            else "刚到工位或者通勤路上，泡好第一杯咖啡，准备应付上午那一堆待办"
        )
    elif 11 <= hour < 14:
        band = "午间"
        people_doing = "刚吃完午饭，太阳正亮，最适合放空二十分钟、喝口茶缓一缓"
    elif 14 <= hour < 17:
        band = "午后"
        people_doing = "下午三四点最容易犯困，手边的茶续了第二遍，正好需要几首有意思的曲子提提神"
    elif 17 <= hour < 20:
        band = "傍晚"
        people_doing = "天色暗下来，下班回家的路上、或者厨房刚端上热饭，一天紧绷的弦刚开始松开"
    elif 20 <= hour < 22:
        band = "入夜"
        people_doing = "晚饭收拾完，真正属于自己的两三个小时才刚开始——看书、打游戏、折腾手头喜欢的小玩意"
    else:
        band = "深夜"
        people_doing = (
            f"{holiday}的夜里十一点多，刚洗完澡窝进暖和的屋里，或者还在桌前磨着今天最后一点事不肯早睡"
            if holiday
            else "快十一点了，末班地铁差不多收车，洗完澡靠在床头刷手机，或者还在桌灯下慢慢收尾"
        )

    day_label = f"{d.year}年{d.month}月{d.day}日 {weekday_cn}"
    if holiday:
        day_label += f"（{holiday}）"
    if solar_term:
        day_label += f" · {solar_term}"

    return {
        "serviceDate": service_date,
        "hour": hour,
        "timezone": tz,
        "city": city,
        "dayLabel": day_label,
        "weekday": weekday_cn,
        "isWeekend": is_weekend,
        "holiday": holiday,
        "solarTerm": solar_term,
        "timeBand": band,
        "peopleDoing": people_doing,
    }


def load_lore_bank() -> list[dict[str, Any]]:
    if not LORE_BANK_PATH.is_file():
        return []
    return json.loads(LORE_BANK_PATH.read_text(encoding="utf-8"))


def select_lore_vignettes(
    service_date: str,
    *,
    daypart: str | None = None,
    recent_lore_ids: set[str] | None = None,
    count: int = 2,
    seed: str = "",
) -> list[dict[str, Any]]:
    """Deterministically pick fresh Sandrone/Columbina/teatime/Pulonia vignettes respecting 7-day cooldown."""
    bank = load_lore_bank()
    recent = set(recent_lore_ids or set())
    pool = [item for item in bank if item["id"] not in recent]
    if len(pool) < count:
        pool = list(bank)

    def _rank(item: dict[str, Any]) -> tuple[int, str]:
        dp_match = 0 if (not daypart or daypart in (item.get("dayparts") or [])) else 1
        # Give gentle preference to including at least one Columbina/teatime card
        h = hashlib.sha256(f"{service_date}|{seed}|{item['id']}".encode("utf-8")).hexdigest()
        return (dp_match, h)

    pool.sort(key=_rank)
    picked = pool[:count]
    # Ensure at least one Columbina/teatime entry when available and count >= 2
    if count >= 2 and not any("哥伦比娅" in (p.get("characters") or []) for p in picked):
        col = next((x for x in pool[count:] if "哥伦比娅" in (x.get("characters") or [])), None)
        if col is not None:
            picked[-1] = col
    return picked


def clean_ncm_hot_comment(raw_text: str) -> str | None:
    """
    Sanitize a raw NetEase Cloud Music hot comment into an anonymous, radio-usable listener note.
    Returns None if the comment is spam, pure meme/check-in, too short, or low quality.
    """
    s = re.sub(r"\s+", " ", (raw_text or "")).strip()
    if len(s) < 14 or len(s) > 260:
        return None
    if _NCM_NOISE_RE.search(s):
        return None
    # Reject URLs / @mentions / excessive emoji spam
    if "http://" in s or "https://" in s or "@" in s:
        return None
    # Trim cleanly if slightly long
    if len(s) > 130:
        cut = re.split(r"(?<=[。！？!?])", s)
        buf = ""
        for seg in cut:
            if len(buf) + len(seg) <= 130:
                buf += seg
            else:
                break
        s = buf.strip() or (s[:126].rstrip("，,、 ") + "……")
    return s


def import_ncm_comments_as_facts(
    db_path: Path,
    comments_by_track: dict[str, list[dict[str, Any]]],
    *,
    max_per_track: int = 2,
) -> dict[str, int]:
    """
    Clean and persist NCM hot comments into `fact_records` (field_name='ncm_listener_note',
    source='ncm_comment') so Editorial v5 can cite them honestly via verified factIds.
    Usernames are NEVER persisted.
    """
    init_db(db_path)
    now_iso = datetime.now(timezone.utc).isoformat()
    inserted = 0
    skipped = 0

    with db_session(db_path) as conn:
        for track_id, raw_list in comments_by_track.items():
            conn.execute(
                "DELETE FROM fact_records WHERE scope_id = ? AND source = 'ncm_comment'",
                (track_id,),
            )
            # Sort by likedCount desc
            ordered = sorted(raw_list, key=lambda x: -int(x.get("likedCount") or 0))
            kept = 0
            for item in ordered:
                cleaned = clean_ncm_hot_comment(str(item.get("content") or ""))
                if not cleaned:
                    skipped += 1
                    continue
                likes = int(item.get("likedCount") or 0)
                val = f"{cleaned}（网易云热评参考，赞数 {likes}）" if likes > 0 else cleaned
                fid = "fr-" + hashlib.sha256(f"{track_id}|ncm_comment|{cleaned}".encode("utf-8")).hexdigest()[:16]
                conn.execute(
                    """
                    INSERT OR REPLACE INTO fact_records (
                        fact_id, scope_kind, scope_id, field_name, value, source,
                        observed_at, confidence, review_state, valid_from, valid_to, evidence_ref
                    ) VALUES (?, 'recording', ?, 'ncm_listener_note', ?, 'ncm_comment', ?, 0.85, 'approved', '1970-01-01', '2999-12-31', ?)
                    """,
                    (fid, track_id, val, now_iso, f"ncm:comment:{item.get('id', 'hot')}"),
                )
                inserted += 1
                kept += 1
                if kept >= max_per_track:
                    break

    return {"inserted": inserted, "skipped": skipped}


def persist_daily_context_facts(
    db_path: Path,
    bundle: dict[str, Any],
) -> dict[str, str]:
    """
    Persist today's fetched weather, RSS news, and On-This-Day entries into `fact_records`
    (scope_type='daily_context', scope_id=service_date) and return a map of label -> fact_id.
    """
    init_db(db_path)
    day = str(bundle["serviceDate"])
    now_iso = datetime.now(timezone.utc).isoformat()
    fact_map: dict[str, str] = {}

    with db_session(db_path) as conn:
        conn.execute(
            "DELETE FROM fact_records WHERE scope_kind = 'daily_context' AND scope_id = ?",
            (day,),
        )

        def _put(field_name: str, value: str, source: str, ev_ref: str) -> str:
            fid = "fr-" + hashlib.sha256(f"{day}|{field_name}|{value}".encode("utf-8")).hexdigest()[:16]
            conn.execute(
                """
                INSERT OR REPLACE INTO fact_records (
                    fact_id, scope_kind, scope_id, field_name, value, source,
                    observed_at, confidence, review_state, valid_from, valid_to, evidence_ref
                ) VALUES (?, 'daily_context', ?, ?, ?, ?, ?, 0.95, 'approved', ?, ?, ?)
                """,
                (fid, day, field_name, value, source, now_iso, day, day, ev_ref),
            )
            return fid

        if bundle.get("weather"):
            w = bundle["weather"]
            fid = _put("live_weather", w["summary"], w.get("source", "open-meteo"), f"weather:{w.get('city')}")
            w["factId"] = fid
            fact_map["weather"] = fid

        for i, item in enumerate(bundle.get("rssNews") or [], start=1):
            val = f"[{item['source']}] {item['title']}" + (f"：{item['summary']}" if item.get("summary") else "")
            fid = _put("rss_news", val, f"rss:{item['source']}", f"rss:{i}")
            item["factId"] = fid
            fact_map[f"news_{i}"] = fid

        for i, item in enumerate(bundle.get("onThisDay") or [], start=1):
            val = f"{item['year']}年的今天：{item['title']}" + (f"（{item['desc']}）" if item.get("desc") else "")
            fid = _put("on_this_day", val, item.get("source", "baike-on-this-day"), f"otd:{i}")
            item["factId"] = fid
            fact_map[f"otd_{i}"] = fid

    return fact_map


def build_daily_context_bundle(
    *,
    service_date: str,
    hour: int | None = None,
    city: str = DEFAULT_CITY,
    lat: float = DEFAULT_LAT,
    lon: float = DEFAULT_LON,
    tz: str = "Asia/Shanghai",
    db_path: Path | None = None,
    recent_lore_ids: set[str] | None = None,
    daypart: str | None = None,
    allow_network: bool = True,
    fetcher: Any | None = None,
) -> dict[str, Any]:
    """
    Build the complete v5 daily context bundle for Sandrone Radio.
    Never fails the pipeline if an external feed times out; degrades cleanly per-source.
    """
    d = date.fromisoformat(service_date)
    if hour is None:
        hour = datetime.now(ZoneInfo(tz)).hour

    clock_slice = get_clock_and_calendar_slice(service_date, hour, city=city, tz=tz)
    lore = select_lore_vignettes(service_date, daypart=daypart, recent_lore_ids=recent_lore_ids, count=2)

    weather = (
        fetch_shanghai_weather(city=city, lat=lat, lon=lon, tz=tz, fetcher=fetcher)
        if allow_network
        else None
    )
    rss_news = fetch_rss_headlines(fetcher=fetcher) if allow_network else []
    on_this_day = fetch_on_this_day(d.month, d.day, fetcher=fetcher) if allow_network else []

    bundle: dict[str, Any] = {
        "schemaVersion": "daily-context-v5",
        "serviceDate": service_date,
        "generatedAt": datetime.now(timezone.utc).isoformat(),
        "clockSlice": clock_slice,
        "weather": weather,
        "rssNews": rss_news,
        "onThisDay": on_this_day,
        "loreVignettes": lore,
    }

    if db_path is not None:
        bundle["factMap"] = persist_daily_context_facts(db_path, bundle)

    return bundle
