"""
Native Han960 OneShot daily batch adapter (Issue #2 F).
Unifies export -> per-line multi-language cache & dedup -> JSONL chunking -> controlled submit ->
.part staging & tools/tts/han960/job.py verification -> sub-clause PCM reassembly ->
local human approval transaction -> restart reconciliation.

Never executes cloud GPU jobs without explicit allow_cloud=True and profile.allowColab=True.
Never writes publishable=1 before local owner review & approval.
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import uuid
import wave
import zipfile
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

from server import tts_exchange as tx
from server.db import db_session, init_db
from tools.tts.han960 import job as han_job

HAN960_DIR = Path(__file__).resolve().parent / "han960"
T4_PROFILE_PATH = HAN960_DIR / "t4.json"
MAX_ROWS_PER_JSONL = 1024
DEFAULT_SPLIT_VERSION = "han960-split-v1"
DEFAULT_TOKENIZER_MAP_VERSION = "han960-vocab-16200-v1"
DEFAULT_INFERENCE_VERSION = "han960-t4-fp16-scaled-v1"
LAB_REF = "cb0d3243da20d449b0f56162d16d483913243049c94502b92da9346fcf641451"

_HIRAGANA_KATAKANA_RE = re.compile(r"[\u3040-\u309f\u30a0-\u30ff]")
_HANGUL_RE = re.compile(r"[\uac00-\ud7af]")
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_LATIN_WORD_RE = re.compile(r"[A-Za-z][A-Za-z0-9'& .-]{1,}")
_QUOTED_TITLE_RE = re.compile(r"(《[^》]+》|「[^」]+」|\"[^\"]+\")")


def _require(ok: Any, why: str) -> None:
    if not ok:
        raise ValueError(why)


def _sha_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            b = f.read(1 << 20)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def _canon_bytes(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as fp:
        fp.write(json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8"))
        fp.flush()
        os.fsync(fp.fileno())
    os.replace(fp.name, path)


def load_t4_profile() -> dict[str, Any]:
    return json.loads(T4_PROFILE_PATH.read_text(encoding="utf-8"))


def build_han960_model_settings(profile: dict[str, Any]) -> dict[str, Any]:
    """
    Build authoritative Han960 model_settings directly from tools/tts/han960/t4.json + job.REV
    + pinned weightsSha256 (han.safetensors SHA, separate from archiveSha256!).
    Rejects missing/invalid weightsSha256 — never falls back silently to 1.7B!
    """
    weights_sha = str(profile.get("weightsSha256") or "").strip().lower()
    _require(bool(re.fullmatch(r"[0-9a-f]{64}", weights_sha)), "han960-w8 requires 64-hex weightsSha256")
    t4 = load_t4_profile()
    conf = t4.get("confirmation") or {}
    cd = t4.get("chosen_decode") or [4, 1000]
    return {
        "provider": "han960-w8",
        "model": str(profile.get("model") or han_job.MODEL),
        "baseRevision": str(profile.get("baseRevision") or han_job.REV),
        "weightsSha256": weights_sha,
        "tokenizerMapVersion": str(profile.get("tokenizerMapVersion") or DEFAULT_TOKENIZER_MAP_VERSION),
        "inferenceVersion": str(profile.get("inferenceVersion") or DEFAULT_INFERENCE_VERSION),
        "splitVersion": str(profile.get("splitVersion") or DEFAULT_SPLIT_VERSION),
        "backboneSchedule": f"{conf.get('batch', 64)}->{conf.get('shrink', 16)}",
        "vocoderBudget": f"{cd[0]}/{cd[1]}",
        "t4Profile": t4,
        "streaming": False,
    }


def detect_clause_lang(text: str) -> str:
    """Detect primary language of a single clause without falsely flipping Chinese sentences to English."""
    s = text.strip()
    if not s:
        return "zh"
    if _HIRAGANA_KATAKANA_RE.search(s):
        return "ja"
    if _HANGUL_RE.search(s):
        return "ko"
    cjk_count = len(_CJK_RE.findall(s))
    latin_count = sum(1 for ch in s if ("A" <= ch <= "Z") or ("a" <= ch <= "z"))
    if cjk_count > 0:
        return "zh"
    if latin_count > 0:
        return "en"
    return "zh"


def _estimate_bpe_tokens(text: str) -> int:
    """Conservative upper-bound BPE token estimator when offline without HF tokenizer."""
    cjk = len(_CJK_RE.findall(text)) + len(_HIRAGANA_KATAKANA_RE.findall(text)) + len(_HANGUL_RE.findall(text))
    other = max(0, len(text) - cjk)
    return cjk + (other + 2) // 3 + 1


def _split_long_clause(text: str, max_tokens: int = 85) -> list[str]:
    """Split long clauses at natural punctuation boundaries (never truncating characters!)."""
    s = text.strip()
    if _estimate_bpe_tokens(s) <= max_tokens:
        return [s]
    parts = re.split(r"(?<=[。！？!?；;，,])\s*", s)
    parts = [p.strip() for p in parts if p.strip()]
    if len(parts) <= 1:
        # Word/char safe split for unpunctuated long strings (never drops characters)
        chunks: list[str] = []
        cur = ""
        for ch in s:
            if cur and _estimate_bpe_tokens(cur + ch) > max_tokens:
                chunks.append(cur.strip())
                cur = ch
            else:
                cur += ch
        if cur.strip():
            chunks.append(cur.strip())
        return chunks

    merged: list[str] = []
    buf = ""
    for part in parts:
        cand = (buf + part) if not buf else (buf + (" " if buf[-1].isascii() and part[0].isascii() else "") + part)
        if buf and _estimate_bpe_tokens(cand) > max_tokens:
            merged.append(buf.strip())
            buf = part
        else:
            buf = cand
    if buf.strip():
        merged.append(buf.strip())
    # Recursively ensure every sub-part fits max_tokens
    final: list[str] = []
    for m in merged:
        if _estimate_bpe_tokens(m) > max_tokens and len(m) < len(s):
            final.extend(_split_long_clause(m, max_tokens=max_tokens))
        else:
            final.append(m)
    return final


def plan_han960_clauses(
    line_id: str,
    tts_text: str,
    *,
    lang_override: str | None = None,
    max_tokens: int = 85,
    whole_paragraph: bool = False,
) -> list[dict[str, str]]:
    """
    F2 #5 + v5.1 Whole-Paragraph Mode: Plan Han960 synthesis clauses for a single plan_line:
    - Validates forbidden special tokens (<|, \\ufffd, non-printable).
    - When whole_paragraph=True: keeps the entire paragraph as ONE single continuous utterance
      (up to max(max_tokens, 240) tokens, no quote splitting) to prevent prosody/timbre jumps!
    - When whole_paragraph=False (legacy default): preserves foreign titles at quote boundaries
      and splits > max_tokens clauses at natural punctuation boundaries.
    """
    s = tts_text.strip()
    _require(bool(s), f"empty tts_text for {line_id}")
    _require("<|" not in s and "\ufffd" not in s and s.replace("\u3000", " ").isprintable(), f"illegal chars in {line_id}")

    safe_prefix = re.sub(r"[^a-zA-Z0-9_.:-]", "_", line_id)[:72]
    _require(bool(safe_prefix), f"invalid line_id {line_id}")

    if whole_paragraph:
        lang = lang_override or detect_clause_lang(s)
        _require(lang in han_job.LANG, f"unsupported lang {lang}")
        eff_max = max(max_tokens, 240)
        pieces = _split_long_clause(s, max_tokens=eff_max)
        return [{"subId": f"{safe_prefix}.p{i}", "lang": lang, "text": piece} for i, piece in enumerate(pieces, start=1)]

    raw_segments: list[tuple[str, str]] = []
    if lang_override:
        _require(lang_override in han_job.LANG, f"unsupported lang {lang_override}")
        raw_segments.append((lang_override, s))
    else:
        # Check for quoted foreign title inside a CJK sentence (e.g., 下一首是《Paper Window》。)
        tokens = _QUOTED_TITLE_RE.split(s)
        has_mixed_quote = False
        if len(tokens) > 1:
            base_lang = detect_clause_lang("".join(tokens[0::2]))
            for q_idx in range(1, len(tokens), 2):
                inner = tokens[q_idx][1:-1].strip()
                q_lang = detect_clause_lang(inner)
                if inner and q_lang != base_lang:
                    has_mixed_quote = True
                    break
        if has_mixed_quote:
            for idx_t, seg in enumerate(tokens):
                seg_s = seg.strip()
                if not seg_s:
                    continue
                if idx_t % 2 == 1:
                    inner = seg_s[1:-1].strip()
                    if inner:
                        raw_segments.append((detect_clause_lang(inner), inner))
                else:
                    # Skip standalone trailing punctuation left after removing quotes
                    if re.fullmatch(r"[。！？!?，,、；;：:\s]+", seg_s):
                        continue
                    raw_segments.append((detect_clause_lang(seg_s), seg_s))
        else:
            raw_segments.append((detect_clause_lang(s), s))

    out: list[dict[str, str]] = []
    sub_idx = 0
    for lang, seg_text in raw_segments:
        _require(lang in han_job.LANG, f"unsupported detected lang {lang}")
        for piece in _split_long_clause(seg_text, max_tokens=max_tokens):
            sub_idx += 1
            out.append({"subId": f"{safe_prefix}.p{sub_idx}", "lang": lang, "text": piece})
    _require(len(out) >= 1, f"no synthesis clauses produced for {line_id}")
    return out


def compute_han960_line_cache_key(
    *,
    script_hash: str,
    clauses: list[dict[str, str]],
    voice_version: str,
    model_settings_hash: str,
    reference_id: str,
    seed: int = 713,
    purpose: str = "production",
    reading_version: str = "v1",
) -> str:
    """
    F2 #2 Per-line Han960 cache identity:
    Binds script_hash + exact (lang, text) clause sequence + split/reading version +
    voice_version + model_settings_hash (provider, weightsSha256, baseRevision, tokenizerMapVersion,
    inferenceVersion, t4Profile, policy) + reference_id + seed + purpose.
    - Same text in different lang -> DIFFERENT cache key!
    - Editing 1 line -> invalidates ONLY that 1 line!
    """
    clause_sig = _sha_bytes(_canon_bytes([[c["lang"], c["text"]] for c in clauses]))[:16]
    composite_script = f"{script_hash}:h960:{clause_sig}:{reading_version}"
    return tx.compute_voice_cache_key(
        composite_script,
        voice_version,
        model_settings_hash,
        reference_id=reference_id,
        seed=seed,
        purpose=purpose,
    )


def validate_han960_profile(profile: dict[str, Any], service_date: str, *, cloud: bool = False) -> dict[str, Any]:
    """
    F2 #3: Validate owner profile rights, expiry, voiceVersion, referenceId, and mutually exclusive
    --archive/--sha256/[--base] vs --ref mode. Never allows both archive and ref simultaneously!
    """
    prov = str(profile.get("provider") or "").strip().lower()
    _require(prov == "han960-w8", f"expected provider=han960-w8, got {prov!r}")
    _require(re.fullmatch(r"private-[a-z0-9-]{1,60}", str(profile.get("voiceVersion") or "")), "invalid voiceVersion")
    today = datetime.now(ZoneInfo("Asia/Shanghai")).date()
    _require(
        profile.get("enabled") is True
        and bool(str(profile.get("rightsId") or "").strip())
        and date.fromisoformat(str(profile["validThrough"])) >= max(today, date.fromisoformat(service_date)),
        "profile disabled, expired or missing rights record",
    )
    _require(not cloud or profile.get("allowColab") is True, "cloud use disabled in profile")

    ref_id = str(profile.get("referenceId") or "").strip().lower()
    _require(bool(re.fullmatch(r"[0-9a-f]{64}", ref_id)) and ref_id != LAB_REF, "invalid or lab referenceId")

    has_local_archive = bool(profile.get("archivePath"))
    has_drive = bool(profile.get("driveFileId") or profile.get("drivePath"))
    has_ref_wav = bool(profile.get("wav"))
    if not has_local_archive and not has_drive and bool(profile.get("archiveSha256")):
        has_local_archive = True
    _require(
        sum(1 for flag in (has_local_archive, has_drive, has_ref_wav) if flag) == 1,
        "han960-w8 requires EXACTLY ONE of archivePath+archiveSha256, driveFileId/drivePath+archiveSha256, or wav (--ref), never both",
    )

    if has_local_archive:
        mode = "archive"
    elif has_drive:
        mode = "drive"
    else:
        mode = "ref"

    archive_sha = None
    drive_file_id = None
    drive_path = None
    if mode == "archive":
        archive_sha = str(profile.get("archiveSha256") or "").strip().lower()
        _require(bool(re.fullmatch(r"[0-9a-f]{64}", archive_sha)), "archive mode requires 64-hex archiveSha256")
        arch_path = Path(str(profile["archivePath"]))
        _require(arch_path.is_absolute() and arch_path.is_file(), "archivePath must be an existing absolute path")
        _require(_sha_file(arch_path) == archive_sha, "archivePath SHA-256 mismatch")
        if profile.get("baseWeightsPath"):
            bp = Path(str(profile["baseWeightsPath"]))
            _require(bp.is_absolute() and bp.is_file(), "baseWeightsPath must exist")
    elif mode == "drive":
        archive_sha = str(profile.get("archiveSha256") or "").strip().lower()
        _require(bool(re.fullmatch(r"[0-9a-f]{64}", archive_sha)), "drive mode requires 64-hex archiveSha256")
        drive_file_id = str(profile.get("driveFileId") or "").strip() or None
        drive_path = str(profile.get("drivePath") or "").strip() or None
        _require(bool(drive_file_id) != bool(drive_path), "drive mode requires exactly one of driveFileId or drivePath")
        if drive_file_id:
            _require(bool(re.fullmatch(r"[A-Za-z0-9_-]{10,128}", drive_file_id)), "invalid driveFileId")
        _require(not profile.get("baseWeightsPath"), "baseWeightsPath is not used in cloud drive mode")
    else:
        wav_path = Path(str(profile["wav"]))
        _require(wav_path.is_absolute() and wav_path.is_file(), "ref wav path must exist")
        han_job.check_ref(wav_path)
        _require(_sha_file(wav_path) == ref_id, "reference WAV SHA-256 changed")

    base_settings = build_han960_model_settings(profile)
    policy_digest = _sha_bytes(_canon_bytes([profile["rightsId"], ref_id]))
    full_settings = {**base_settings, "policy": policy_digest}
    return {
        "mode": mode,
        "voiceVersion": str(profile["voiceVersion"]),
        "referenceId": ref_id,
        "weightsSha256": base_settings["weightsSha256"],
        "archiveSha256": archive_sha,
        "driveFileId": drive_file_id,
        "drivePath": drive_path,
        "modelSettings": full_settings,
        "modelSettingsHash": tx._hash_model_settings(full_settings),
    }


def _check_approved_cache(cfg: Any, db: Any, key: str) -> str | None:
    row = db.execute("SELECT * FROM voice_takes WHERE cache_key = ?", (key,)).fetchone()
    if row is None:
        return None
    rel = Path("voice_cache") / "production" / f"{key}.wav"
    _require(
        bool(row["approved_by"])
        and bool(row["approved_at"])
        and int(row["publishable"]) == 1
        and row["purpose"] == "production"
        and row["wav_rel_path"] == str(rel)
        and row["take_id"] == f"tk-{key}",
        "cache lacks local approval",
    )
    stored = db.execute("SELECT wav_sha FROM tts_review_wavs WHERE cache_key = ?", (key,)).fetchone()
    wav_file = cfg.state_dir / rel
    _require(bool(stored) and wav_file.is_file() and _sha_file(wav_file) == stored[0], "cached media changed or missing")
    return str(row["take_id"])


def _active_pointer_path(cfg: Any, service_date: str, revision: str) -> Path:
    _require(
        date.fromisoformat(service_date).isoformat() == service_date
        and bool(re.fullmatch(r"[\w-]{1,64}", revision)),
        "invalid date/revision",
    )
    return cfg.state_dir / f"tts-active-{service_date}-{revision}.json"


def stage_han960_run(
    cfg: Any,
    profile: dict[str, Any],
    service_date: str,
    revision: str,
    *,
    lang_overrides: dict[str, str] | None = None,
    reading_version: str = "v1",
    replace_run: str | None = None,
    seed: int = 713,
    whole_paragraph: bool | None = None,
) -> Path | None:
    """
    F2 #2/#4/#6: Merge ALL missing lines for (service_date, revision) into ONE Han960 run:
    - Checks script readiness (blocks script_failed).
    - Reuses locally approved cached takes; if 0 missing lines remain, advances plan status
      to 'validated' and returns None (0 cloud submission!).
    - Deduplicates identical cache keys across lines (101 lines with 1 dup -> 100 unique rows -> 101 backfills).
    - Chunks > 1024 unique JSONL rows cleanly without ever dropping tail rows.
    - Never writes local paths, rightsId, or song catalog into JSONL.
    """
    init_db(cfg.db_path)
    validated = validate_han960_profile(profile, service_date, cloud=False)
    pointer = _active_pointer_path(cfg, service_date, revision)
    previous = json.loads(pointer.read_text(encoding="utf-8"))["run"] if pointer.exists() else None
    _require(previous == replace_run, "existing run: resume it, or explicitly pass replace_run=<exact run id>")

    overrides = dict(lang_overrides or {})
    now_iso = datetime.now(timezone.utc).isoformat()

    with db_session(cfg.db_path) as db:
        plan = db.execute(
            "SELECT status FROM day_plans WHERE service_date = ? AND revision = ?",
            (service_date, revision),
        ).fetchone()
        _require(
            plan is not None and plan["status"] in ("scripted", "awaiting_voice", "preview_voiced"),
            f"plan not editable for TTS staging (status={plan['status'] if plan else None})",
        )
        from server.deepseek_editor import assess_script_readiness
        readiness = assess_script_readiness(db, service_date, revision)
        _require(readiness["ok"], f"script not ready: invalid={len(readiness['invalidSlots'])}, missing={len(readiness['missingSlots'])}")

        lines = [
            dict(r)
            for r in db.execute(
                "SELECT * FROM plan_lines WHERE service_date = ? AND revision = ? ORDER BY event_id ASC, seq ASC",
                (service_date, revision),
            ).fetchall()
        ]
        _require(bool(lines), "no lines: skip GPU, verify music-only separately")

        reused_count = 0
        pending_line_entries: list[dict[str, Any]] = []
        unique_key_to_clauses: dict[str, list[dict[str, str]]] = {}
        unique_jsonl_rows: list[dict[str, str]] = []
        dedup_idx = 0

        use_whole_para = bool(profile.get("wholeParagraph", False)) if whole_paragraph is None else bool(whole_paragraph)
        for ln in lines:
            lid = str(ln["line_id"])
            text = str(ln["tts_text"]).strip()
            expected_sh = _sha_bytes(text.encode("utf-8"))[:24]
            _require(ln["script_hash"] == expected_sh, f"stale script_hash on {lid}")

            clauses = plan_han960_clauses(
                lid, text, lang_override=overrides.get(lid), whole_paragraph=use_whole_para
            )
            ckey = compute_han960_line_cache_key(
                script_hash=expected_sh,
                clauses=clauses,
                voice_version=validated["voiceVersion"],
                model_settings_hash=validated["modelSettingsHash"],
                reference_id=validated["referenceId"],
                seed=seed,
                purpose="production",
                reading_version=reading_version,
            )

            cached_take = _check_approved_cache(cfg, db, ckey)
            if cached_take is not None:
                vt = db.execute("SELECT duration_ms FROM voice_takes WHERE cache_key = ?", (ckey,)).fetchone()
                db.execute(
                    """
                    UPDATE plan_lines
                    SET take_id = ?, voice_version = ?, duration_ms = ?, publishable = 1, status = 'voiced'
                    WHERE line_id = ?
                    """,
                    (cached_take, validated["voiceVersion"], int(vt["duration_ms"]), lid),
                )
                reused_count += 1
                continue

            if ckey not in unique_key_to_clauses:
                dedup_idx += 1
                assigned_clauses: list[dict[str, str]] = []
                for c_idx, c in enumerate(clauses, start=1):
                    row_id = f"u{dedup_idx:05d}.p{c_idx}"
                    assigned_clauses.append({"id": row_id, "lang": c["lang"], "text": c["text"]})
                    unique_jsonl_rows.append({"id": row_id, "lang": c["lang"], "text": c["text"]})
                unique_key_to_clauses[ckey] = assigned_clauses

            pending_line_entries.append(
                {
                    "lineId": lid,
                    "eventId": str(ln["event_id"]),
                    "seq": int(ln["seq"]),
                    "scriptHash": expected_sh,
                    "ttsText": text,
                    "cacheKey": ckey,
                    "subIds": [c["id"] for c in unique_key_to_clauses[ckey]],
                    "langs": [c["lang"] for c in unique_key_to_clauses[ckey]],
                }
            )

        if not pending_line_entries:
            tx._finalize_plan_voice_status(db, service_date, revision, now_iso)
            _atomic_write_json(pointer, {"run": None, "allCached": True, "reusedCount": reused_count})
            return None

        db.execute(
            "UPDATE day_plans SET status = 'awaiting_voice', updated_at = ? WHERE service_date = ? AND revision = ?",
            (now_iso, service_date, revision),
        )

    run_id = uuid.uuid4().hex
    root = cfg.exchange_dir / "runs" / run_id
    root.mkdir(parents=True, exist_ok=False)

    # Chunk UTF-8 (no BOM) JSONL strictly <= MAX_ROWS_PER_JSONL (1024)
    chunks_meta: list[dict[str, Any]] = []
    for chunk_idx, start in enumerate(range(0, len(unique_jsonl_rows), MAX_ROWS_PER_JSONL), start=1):
        chunk_rows = unique_jsonl_rows[start : start + MAX_ROWS_PER_JSONL]
        fname = f"chunk-{chunk_idx:03d}.jsonl"
        fpath = root / fname
        payload_bytes = ("\n".join(json.dumps(r, ensure_ascii=False, separators=(",", ":")) for r in chunk_rows) + "\n").encode("utf-8")
        fpath.write_bytes(payload_bytes)
        # Validate with genuine han960 job.read_rows right at stage time!
        han_job.read_rows(fpath)
        chunks_meta.append(
            {
                "chunkIndex": chunk_idx,
                "file": fname,
                "rowCount": len(chunk_rows),
                "sha256": _sha_bytes(payload_bytes),
                "rowIds": [r["id"] for r in chunk_rows],
            }
        )

    pending_doc = {
        "schemaVersion": "han960-run-v1",
        "run": run_id,
        "provider": "han960-w8",
        "mode": validated["mode"],
        "state": "pending",
        "serviceDate": service_date,
        "revision": revision,
        "seed": seed,
        "purpose": "production",
        "readingVersion": reading_version,
        "voiceVersion": validated["voiceVersion"],
        "referenceId": validated["referenceId"],
        "weightsSha256": validated["weightsSha256"],
        "archiveSha256": validated["archiveSha256"],
        "baseRevision": han_job.REV,
        "modelSettings": validated["modelSettings"],
        "modelSettingsHash": validated["modelSettingsHash"],
        "reusedCachedLines": reused_count,
        "pendingLineCount": len(pending_line_entries),
        "uniqueCacheKeyCount": len(unique_key_to_clauses),
        "uniqueRowCount": len(unique_jsonl_rows),
        "chunks": chunks_meta,
        "lines": pending_line_entries,
        "createdAt": now_iso,
    }
    _atomic_write_json(root / "pending.json", pending_doc)
    _atomic_write_json(
        pointer,
        {
            "run": run_id,
            "provider": "han960-w8",
            "pin": _sha_bytes(_canon_bytes(pending_doc)),
        },
    )
    return root


def _verify_run_current(cfg: Any, root: Path, profile: dict[str, Any], *, cloud: bool = False) -> tuple[dict[str, Any], dict[str, Any]]:
    pending = json.loads((root / "pending.json").read_text(encoding="utf-8"))
    day, rev = pending["serviceDate"], pending["revision"]
    pointer = _active_pointer_path(cfg, day, rev)
    _require(pointer.exists(), "missing active run pointer")
    anchor = json.loads(pointer.read_text(encoding="utf-8"))
    _require(anchor.get("run") == root.name == pending["run"], "run superseded or retired")

    validated = validate_han960_profile(profile, day, cloud=cloud)
    _require(
        validated["voiceVersion"] == pending["voiceVersion"]
        and validated["referenceId"] == pending["referenceId"]
        and validated["weightsSha256"] == pending["weightsSha256"]
        and validated["modelSettingsHash"] == pending["modelSettingsHash"],
        "profile identity or model settings changed since staging",
    )

    with db_session(cfg.db_path) as db:
        plan = db.execute(
            "SELECT status FROM day_plans WHERE service_date = ? AND revision = ?",
            (day, rev),
        ).fetchone()
        _require(plan is not None and plan["status"] == "awaiting_voice", "plan status changed")
        wanted = {ln["lineId"]: (ln["scriptHash"], ln["ttsText"]) for ln in pending["lines"]}
        rows = db.execute(
            "SELECT line_id, tts_text, script_hash, status, publishable, take_id FROM plan_lines WHERE service_date = ? AND revision = ?",
            (day, rev),
        ).fetchall()
        for r in rows:
            lid = str(r["line_id"])
            txt = str(r["tts_text"]).strip()
            _require(r["script_hash"] == _sha_bytes(txt.encode("utf-8"))[:24], f"edited without rehash: {lid}")
            if lid in wanted:
                exp_sh, exp_txt = wanted.pop(lid)
                _require(r["script_hash"] == exp_sh and txt == exp_txt, f"script changed since stage: {lid}")
            else:
                _require(r["status"] == "voiced" and int(r["publishable"]) == 1 and bool(r["take_id"]), f"unvoiced line missing from run: {lid}")
        _require(not wanted, f"lines disappeared since stage: {sorted(wanted)}")

    for ch in pending["chunks"]:
        fpath = root / ch["file"]
        _require(fpath.is_file() and _sha_file(fpath) == ch["sha256"], f"chunk JSONL tampered: {ch['file']}")

    return pending, validated


def submit_han960_run(
    cfg: Any,
    root: Path,
    profile: dict[str, Any],
    *,
    allow_cloud: bool = False,
    transport_fn: Callable[[Path, Path, dict[str, Any]], dict[str, Any]] | None = None,
    timeout_sec: int = 1800,
) -> dict[str, Any]:
    """
    F2 #3/#6/#8: Controlled Han960 submission.
    - Requires allow_cloud=True AND profile.allowColab=True.
    - Refuses duplicate submit if already submitted or unresolved session exists.
    - Uses mutually exclusive --archive/--sha256/[--base] OR --ref when invoking submit.py.
    - Tracks session cleanup explicitly: if stop fails, leaves pending_cleanup_session & raises!
    """
    _require(allow_cloud is True, "explicit allow_cloud=True opt-in required")
    pending, _ = _verify_run_current(cfg, root, profile, cloud=True)
    state_file = root / "state.json"
    if state_file.exists():
        st = json.loads(state_file.read_text(encoding="utf-8"))
        _require(st.get("state") == "pending", f"run already in state={st.get('state')}; collect or reconcile instead of submitting twice")

    # Refuse if any other run has an unresolved active session
    runs_dir = cfg.exchange_dir / "runs"
    for other_sess in runs_dir.glob("*/chunk-*/session.txt"):
        raise ValueError(f"unresolved active session exists at {other_sess}; reconcile/stop first")

    now_iso = datetime.now(timezone.utc).isoformat()
    state_doc: dict[str, Any] = {
        "run": pending["run"],
        "state": "submitted",
        "submittedAt": now_iso,
        "chunks": [],
        "unresolvedSessions": [],
    }
    _atomic_write_json(state_file, state_doc)

    for ch in pending["chunks"]:
        chunk_idx = int(ch["chunkIndex"])
        jsonl_path = root / ch["file"]
        dest_dir = root / f"chunk-{chunk_idx:03d}-out"
        spec = {
            "mode": pending["mode"],
            "archivePath": profile.get("archivePath"),
            "archiveSha256": pending.get("archiveSha256"),
            "driveFileId": profile.get("driveFileId"),
            "drivePath": profile.get("drivePath"),
            "baseWeightsPath": profile.get("baseWeightsPath"),
            "refPath": profile.get("wav"),
            "weightsSha256": pending["weightsSha256"],
            "baseRevision": pending["baseRevision"],
            "timeoutSec": timeout_sec,
        }

        if transport_fn is not None:
            t_res = transport_fn(jsonl_path, dest_dir, spec) or {}
            if t_res.get("stopFailed"):
                sess_id = str(t_res.get("sessionId") or f"han-{pending['run'][:10]}")
                dest_dir.mkdir(parents=True, exist_ok=True)
                (dest_dir / "session.txt").write_text(sess_id, encoding="utf-8")
                state_doc["state"] = "cleanup_required"
                state_doc["unresolvedSessions"].append({"chunkIndex": chunk_idx, "sessionId": sess_id})
                _atomic_write_json(state_file, state_doc)
                raise RuntimeError(f"Han960 session stop failed for {sess_id}; retained session marker for cleanup")
            state_doc["chunks"].append(
                {
                    "chunkIndex": chunk_idx,
                    "destDir": str(dest_dir.relative_to(root)),
                    "stopReturned": True,
                    "sessionId": t_res.get("sessionId"),
                }
            )
        else:
            # Real controlled invocation of tools/tts/han960/submit.py (mutually exclusive --archive vs --drive-* vs --ref)
            cmd = [sys.executable, str(HAN960_DIR / "submit.py"), str(jsonl_path), str(dest_dir)]
            if pending["mode"] == "archive":
                cmd.extend(["--archive", str(profile["archivePath"]), "--sha256", str(pending["archiveSha256"])])
                if profile.get("baseWeightsPath"):
                    cmd.extend(["--base", str(profile["baseWeightsPath"])])
            elif pending["mode"] == "drive":
                if profile.get("driveFileId"):
                    cmd.extend(["--drive-file-id", str(profile["driveFileId"])])
                else:
                    cmd.extend(["--drive-path", str(profile["drivePath"])])
                cmd.extend(["--sha256", str(pending["archiveSha256"]), "--weights-sha256", str(pending["weightsSha256"])])
            else:
                cmd.extend(["--ref", str(profile["wav"])])
            cmd.extend(["--timeout", str(timeout_sec)])

            proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
            session_marker = dest_dir / "session.txt"
            stop_marker = dest_dir / "stop-returned.txt"
            if session_marker.exists() and not stop_marker.exists():
                sess_id = session_marker.read_text(encoding="utf-8").strip()
                state_doc["state"] = "cleanup_required"
                state_doc["unresolvedSessions"].append({"chunkIndex": chunk_idx, "sessionId": sess_id})
                _atomic_write_json(state_file, state_doc)
                raise RuntimeError(f"Han960 submit exited rc={proc.returncode} with unresolved session {sess_id}")
            if proc.returncode != 0:
                state_doc["state"] = "submit_failed"
                state_doc["error"] = (proc.stderr or proc.stdout)[-400:]
                _atomic_write_json(state_file, state_doc)
                raise RuntimeError(f"Han960 submit.py failed (rc={proc.returncode}): {(proc.stderr or proc.stdout)[-300:]}")
            state_doc["chunks"].append(
                {
                    "chunkIndex": chunk_idx,
                    "destDir": str(dest_dir.relative_to(root)),
                    "stopReturned": stop_marker.exists(),
                }
            )

    state_doc["state"] = "received"
    state_doc["receivedAt"] = datetime.now(timezone.utc).isoformat()
    _atomic_write_json(state_file, state_doc)
    return state_doc


def _concat_pcm16_24k_mono(wav_bytes_list: list[bytes]) -> tuple[bytes, int, float]:
    """
    Concatenate verified 24kHz mono PCM16 sub-clause WAVs into one clean WAV without adding
    extra NAS preview gaps (inter-line pauses are owned exclusively by the 48kHz mixer).
    """
    pcm_parts: list[bytes] = []
    total_frames = 0
    max_abs = 0
    for wb in wav_bytes_list:
        with wave.open(io.BytesIO(wb), "rb") as wf:
            _require(
                (wf.getframerate(), wf.getnchannels(), wf.getsampwidth()) == (24000, 1, 2),
                "sub-clause WAV must be 24kHz mono PCM16",
            )
            n = wf.getnframes()
            raw = wf.readframes(n)
            _require(len(raw) == 2 * n and n > 0, "empty sub-clause PCM")
            for (sample,) in struct.iter_unpack("<h", raw):
                a = abs(sample)
                if a > max_abs:
                    max_abs = a
            pcm_parts.append(raw)
            total_frames += n
    _require(total_frames > 0 and max_abs > 0, "assembled WAV is silent")
    out_buf = io.BytesIO()
    with wave.open(out_buf, "wb") as out_w:
        out_w.setparams((1, 2, 24000, 0, "NONE", ""))
        out_w.writeframes(b"".join(pcm_parts))
    dur_ms = int(round((total_frames * 1000) / 24000.0))
    import math as _math
    peak_db = round(20.0 * _math.log10(max(max_abs, 1) / 32768.0), 2)
    return out_buf.getvalue(), dur_ms, peak_db


def collect_han960_run(
    cfg: Any,
    root: Path,
    profile: dict[str, Any],
) -> str:
    """
    F2 #7: Receive & verify all Han960 result.zip chunks via genuine tools/tts/han960/job.verify,
    reassemble multi-clause lines cleanly, write verified-candidate/ + local review ticket,
    and return review ticket SHA-256. NEVER writes voice_takes or sets publishable=1!
    """
    pending, _ = _verify_run_current(cfg, root, profile, cloud=False)
    state_file = root / "state.json"
    _require(state_file.exists(), "run has not been submitted")
    state_doc = json.loads(state_file.read_text(encoding="utf-8"))
    _require(not state_doc.get("unresolvedSessions"), "cannot collect while unresolved GPU session exists")

    cand_dir = root / "verified-candidate"
    stage_tmp = root / ".collect.part"
    if stage_tmp.exists():
        shutil.rmtree(stage_tmp)
    stage_tmp.mkdir(parents=True, exist_ok=True)

    wav_by_row_id: dict[str, bytes] = {}
    chunk_receipts: dict[str, dict[str, Any]] = {}

    for ch in pending["chunks"]:
        chunk_idx = int(ch["chunkIndex"])
        jsonl_path = root / ch["file"]
        dest_dir = root / f"chunk-{chunk_idx:03d}-out"
        result_zip = dest_dir / "result.zip"
        _require(result_zip.is_file(), f"missing result.zip for chunk {chunk_idx} (partial download or incomplete run)")

        # Stage copy to .part before verification
        part_zip = stage_tmp / f"chunk-{chunk_idx:03d}.result.part"
        shutil.copy2(result_zip, part_zip)

        # Genuine Han960 contract verification (publishable=False, base REV, weightsSha256, 24k mono PCM16, %1920==0)
        manifest = han_job.verify(part_zip, jsonl_path, expected_weight=pending["weightsSha256"])
        _require(manifest["publishable"] is False, "remote result must always have publishable=false")
        _require(manifest["revision"] == pending["baseRevision"], "Han960 base revision mismatch")

        with zipfile.ZipFile(part_zip, "r") as zf:
            for item in manifest["items"]:
                rid = item["id"]
                _require(rid not in wav_by_row_id, f"duplicate row id across chunks: {rid}")
                wav_by_row_id[rid] = zf.read(item["file"])

        final_chunk_zip = stage_tmp / f"chunk-{chunk_idx:03d}.zip"
        part_zip.rename(final_chunk_zip)
        chunk_receipts[ch["file"]] = {
            "zipSha256": _sha_file(final_chunk_zip),
            "manifest": {
                "n": manifest["n"],
                "audio_s": manifest["audio_s"],
                "revision": manifest["revision"],
                "weights": manifest["weights"],
                "request_sha256": manifest["request_sha256"],
                "publishable": False,
            },
        }

    # Reassemble unique cacheKey takes (100 unique takes for 101 lines!)
    assembled_dir = stage_tmp / "assembled"
    assembled_dir.mkdir(parents=True, exist_ok=True)
    takes_meta: dict[str, dict[str, Any]] = {}
    for ln in pending["lines"]:
        ckey = ln["cacheKey"]
        if ckey in takes_meta:
            continue
        sub_ids = ln["subIds"]
        sub_wavs = []
        for sid in sub_ids:
            _require(sid in wav_by_row_id, f"missing synthesized sub-clause {sid}")
            sub_wavs.append(wav_by_row_id[sid])
        wav_bytes, dur_ms, peak_db = _concat_pcm16_24k_mono(sub_wavs)
        out_wav = assembled_dir / f"{ckey}.wav"
        out_wav.write_bytes(wav_bytes)
        takes_meta[ckey] = {
            "cacheKey": ckey,
            "wavFile": f"assembled/{ckey}.wav",
            "wavSha256": _sha_bytes(wav_bytes),
            "durationMs": dur_ms,
            "peakDb": peak_db,
            "subIds": list(sub_ids),
            "langs": list(ln["langs"]),
        }

    receipt_doc = {
        "schemaVersion": "han960-verified-candidate-v1",
        "run": pending["run"],
        "serviceDate": pending["serviceDate"],
        "revision": pending["revision"],
        "baseRevision": pending["baseRevision"],
        "weightsSha256": pending["weightsSha256"],
        "publishable": False,
        "chunks": chunk_receipts,
        "takes": takes_meta,
    }
    _atomic_write_json(stage_tmp / "verified_candidate.json", receipt_doc)

    if cand_dir.exists():
        shutil.rmtree(cand_dir)
    stage_tmp.rename(cand_dir)

    ticket = {
        "run": pending["run"],
        "provider": "han960-w8",
        "task": _sha_bytes(_canon_bytes(pending)),
        "candidateSha": _sha_file(cand_dir / "verified_candidate.json"),
        "chunks": {k: v["zipSha256"] for k, v in chunk_receipts.items()},
        "takes": {k: v["wavSha256"] for k, v in takes_meta.items()},
    }
    saved_ticket = cfg.state_dir / f"review-{pending['run']}.json"
    if saved_ticket.exists():
        _require(json.loads(saved_ticket.read_text(encoding="utf-8")) == ticket, "changed review candidate on re-collect")
    else:
        _atomic_write_json(saved_ticket, ticket)

    state_doc["state"] = "verified"
    state_doc["verifiedAt"] = datetime.now(timezone.utc).isoformat()
    _atomic_write_json(state_file, state_doc)
    return _sha_bytes(_canon_bytes(ticket))


def approve_han960_run(
    cfg: Any,
    root: Path,
    profile: dict[str, Any],
    reviewer: str,
    review_sha: str,
) -> dict[str, Any]:
    """
    F2 #8: Local human approval transaction for Han960 verified candidates.
    - Requires valid reviewer & matching review_sha.
    - Re-verifies all assembled WAVs, candidate receipt, active run pointer, and unchanged DB scripts.
    - Atomically installs production takes into state/voice_cache/production/, populates voice_takes,
      tts_review_wavs, tts_reviews, backfills ALL plan_lines (100 unique -> 101 lines), and advances
      plan status to 'validated' (NEVER publishes!).
    """
    _require(bool(reviewer and reviewer.strip()) and bool(review_sha), "owner reviewer and review_sha required")
    ticket_path = cfg.state_dir / f"review-{root.name}.json"
    _require(ticket_path.is_file(), "missing local review ticket; run collect first")
    ticket = json.loads(ticket_path.read_text(encoding="utf-8"))
    _require(ticket["run"] == root.name and _sha_bytes(_canon_bytes(ticket)) == review_sha, "wrong review_sha")

    pending, _ = _verify_run_current(cfg, root, profile, cloud=False)
    _require(ticket["task"] == _sha_bytes(_canon_bytes(pending)), "task changed since collect")

    cand_dir = root / "verified-candidate"
    cand_json = cand_dir / "verified_candidate.json"
    _require(cand_json.is_file() and _sha_file(cand_json) == ticket["candidateSha"], "verified candidate tampered")
    cand = json.loads(cand_json.read_text(encoding="utf-8"))

    # Re-verify every assembled WAV & chunk archive SHA before entering DB transaction
    for chunk_name, exp_sha in ticket["chunks"].items():
        c_idx = next(c["chunkIndex"] for c in pending["chunks"] if c["file"] == chunk_name)
        c_zip = cand_dir / f"chunk-{c_idx:03d}.zip"
        _require(c_zip.is_file() and _sha_file(c_zip) == exp_sha, f"chunk archive tampered: {chunk_name}")

    day, rev = pending["serviceDate"], pending["revision"]
    voice = pending["voiceVersion"]
    mh = pending["modelSettingsHash"]
    now_iso = datetime.now(timezone.utc).isoformat()
    prod_folder = cfg.state_dir / "voice_cache" / "production"
    prod_folder.mkdir(parents=True, exist_ok=True)

    verified_wavs: dict[str, tuple[bytes, int, float, str]] = {}
    for ckey, exp_wav_sha in ticket["takes"].items():
        tinfo = cand["takes"][ckey]
        wpath = cand_dir / tinfo["wavFile"]
        _require(wpath.is_file(), f"missing assembled WAV for {ckey}")
        raw = wpath.read_bytes()
        _require(_sha_bytes(raw) == exp_wav_sha, f"assembled WAV tampered for {ckey}")
        dur_ms, peak_db = tx._validate_pcm16_24k_mono_wav(raw)
        verified_wavs[ckey] = (raw, dur_ms, peak_db, exp_wav_sha)

    with tempfile.TemporaryDirectory(dir=prod_folder) as tmp_dir:
        for ckey, (raw, _, _, _) in verified_wavs.items():
            (Path(tmp_dir) / f"{ckey}.wav").write_bytes(raw)

        with db_session(cfg.db_path) as db:
            db.execute("BEGIN IMMEDIATE")
            anchor = json.loads(_active_pointer_path(cfg, day, rev).read_text(encoding="utf-8"))
            _require(anchor.get("run") == root.name, "run superseded during approval")

            # Re-verify every pending line still matches DB script_hash & text inside txn
            for ln in pending["lines"]:
                row = db.execute(
                    "SELECT tts_text, script_hash FROM plan_lines WHERE line_id = ? AND service_date = ? AND revision = ?",
                    (ln["lineId"], day, rev),
                ).fetchone()
                _require(
                    row is not None
                    and row["script_hash"] == ln["scriptHash"]
                    and str(row["tts_text"]).strip() == ln["ttsText"],
                    f"script changed before approval: {ln['lineId']}",
                )

            for ckey, (_, dur_ms, peak_db, wsha) in verified_wavs.items():
                src = Path(tmp_dir) / f"{ckey}.wav"
                dst = prod_folder / f"{ckey}.wav"
                try:
                    os.link(src, dst)
                except FileExistsError:
                    _require(_sha_file(dst) == wsha, f"production cache conflict for {ckey}")
                take_id = f"tk-{ckey}"
                sample_line = next(ln for ln in pending["lines"] if ln["cacheKey"] == ckey)
                db.execute(
                    """
                    INSERT OR IGNORE INTO voice_takes (
                        cache_key, take_id, script_hash, voice_version, model_settings_hash,
                        wav_rel_path, duration_ms, peak_db, sample_rate, channels,
                        publishable, purpose, created_at, approved_at, approved_by
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 24000, 1, 1, 'production', ?, ?, ?)
                    """,
                    (
                        ckey,
                        take_id,
                        sample_line["scriptHash"],
                        voice,
                        mh,
                        str(dst.relative_to(cfg.state_dir)),
                        dur_ms,
                        peak_db,
                        now_iso,
                        now_iso,
                        reviewer.strip(),
                    ),
                )
                db.execute("INSERT OR IGNORE INTO tts_review_wavs VALUES (?, ?, ?)", (ckey, wsha, root.name))

            for ln in pending["lines"]:
                ckey = ln["cacheKey"]
                _, dur_ms, _, _ = verified_wavs[ckey]
                take_id = f"tk-{ckey}"
                n = db.execute(
                    """
                    UPDATE plan_lines
                    SET take_id = ?, voice_version = ?, duration_ms = ?, publishable = 1, status = 'voiced'
                    WHERE line_id = ? AND service_date = ? AND revision = ? AND script_hash = ?
                    """,
                    (take_id, voice, dur_ms, ln["lineId"], day, rev, ln["scriptHash"]),
                ).rowcount
                _require(n == 1, f"failed to backfill plan_line {ln['lineId']}")

            db.execute(
                "INSERT INTO tts_reviews VALUES (?, ?, ?, ?, ?, ?, ?)",
                (root.name, day, rev, review_sha, reviewer.strip(), now_iso, profile["rightsId"]),
            )
            _, final_status = tx._finalize_plan_voice_status(db, day, rev, now_iso)
            _require(final_status == "validated", f"plan did not reach validated (status={final_status})")

    state_file = root / "state.json"
    if state_file.exists():
        st = json.loads(state_file.read_text(encoding="utf-8"))
        st["state"] = "reviewed"
        st["approvedAt"] = now_iso
        st["reviewer"] = reviewer.strip()
        _atomic_write_json(state_file, st)

    return {
        "run": root.name,
        "serviceDate": day,
        "revision": rev,
        "uniqueTakesInstalled": len(verified_wavs),
        "linesBackfilled": len(pending["lines"]),
        "planStatus": "validated",
        "published": False,
    }


def reconcile_han960_run(cfg: Any, root: Path) -> dict[str, Any]:
    """
    F2 #8 Restart reconciliation: inspects run directory & session markers BEFORE deciding
    next safe action so restarts never spawn a second GPU session when results already exist
    or an active session needs explicit cleanup.
    """
    pending = json.loads((root / "pending.json").read_text(encoding="utf-8"))
    state_file = root / "state.json"
    state_doc = json.loads(state_file.read_text(encoding="utf-8")) if state_file.exists() else {"state": "pending"}

    unresolved = []
    for ch in pending["chunks"]:
        dest = root / f"chunk-{int(ch['chunkIndex']):03d}-out"
        if (dest / "session.txt").exists() and not (dest / "stop-returned.txt").exists():
            unresolved.append((dest / "session.txt").read_text(encoding="utf-8").strip())

    all_zips_present = all(
        (root / f"chunk-{int(ch['chunkIndex']):03d}-out" / "result.zip").is_file()
        for ch in pending["chunks"]
    )
    cand_present = (root / "verified-candidate" / "verified_candidate.json").is_file()

    if unresolved:
        next_action = "cleanup_session_first"
    elif state_doc.get("state") == "reviewed":
        next_action = "completed"
    elif cand_present:
        next_action = "approve"
    elif all_zips_present:
        next_action = "collect"
    elif state_doc.get("state") == "submitted":
        next_action = "inspect_partial_or_replace_run"
    else:
        next_action = "submit"

    return {
        "run": pending["run"],
        "serviceDate": pending["serviceDate"],
        "revision": pending["revision"],
        "state": state_doc.get("state"),
        "allResultZipsPresent": all_zips_present,
        "verifiedCandidatePresent": cand_present,
        "unresolvedSessions": unresolved,
        "nextAction": next_action,
    }
