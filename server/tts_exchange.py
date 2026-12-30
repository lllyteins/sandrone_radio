from __future__ import annotations

import hashlib
import io
import json
import math
import struct
import uuid
import wave
import zipfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any

from .db import db_session, init_db
from .deepseek_editor import compute_script_hash

MAX_LINES_PER_PACK = 100
MAX_LINE_CHARS = 90
MAX_ZIP_UNCOMPRESSED_BYTES = 200 * 1024 * 1024  # 200 MB zip-bomb guard
EXPECTED_TTS_SAMPLE_RATE = 24_000


def compute_voice_cache_key(
    script_hash: str,
    voice_version: str,
    model_settings_hash: str,
    reference_id: str = "",
    seed: int = 713,
    purpose: str = "preview",
) -> str:
    """
    Content-addressed cache key binding:
    normalized text hash + voiceVersion + modelSettingsHash + referenceId + seed + purpose.
    Ensures changing referenceId or mixing preview/production NEVER collides!
    """
    return hashlib.sha256(
        f"{script_hash}|{voice_version}|{model_settings_hash}|{reference_id}|{seed}|{purpose}".encode("utf-8")
    ).hexdigest()[:24]


def _hash_model_settings(model_settings: dict[str, Any]) -> str:
    canonical = json.dumps(model_settings, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def verify_take_local_approval(
    conn,
    state_dir: Path | None,
    cache_key: str,
    wav_rel_path: str | None = None,
) -> tuple[bool, str]:
    """
    Authoritative local approval check for a voice take:
    - Must have a matching tts_review_wavs -> tts_reviews record with non-empty approved_at.
    - Its review run must NOT appear in tts_review_revocations.
    - When state_dir & wav_rel_path are provided, the on-disk WAV SHA256 must match tts_review_wavs.wav_sha.
    """
    row = conn.execute(
        """
        SELECT w.wav_sha, w.run, r.approved_at, r.reviewer
        FROM tts_review_wavs w
        JOIN tts_reviews r ON r.run = w.run
        WHERE w.cache_key = ?
        """,
        (cache_key,),
    ).fetchone()
    if not row or not row["approved_at"]:
        return False, "missing_local_tts_review"

    revoked = conn.execute(
        "SELECT 1 FROM tts_review_revocations WHERE run = ? LIMIT 1",
        (row["run"],),
    ).fetchone()
    if revoked:
        return False, f"tts_review_revoked:{row['run']}"

    if state_dir is not None and wav_rel_path:
        wav_path = state_dir / wav_rel_path
        if not wav_path.is_file():
            return False, f"approved_wav_missing:{wav_rel_path}"
        actual_sha = hashlib.sha256(wav_path.read_bytes()).hexdigest()
        if actual_sha != row["wav_sha"]:
            return False, f"approved_wav_sha_mismatch:{cache_key}"

    return True, "ok"


def approve_tts_takes_locally(
    db_path: Path,
    state_dir: Path,
    run_id: str,
    service_date: str,
    revision: str,
    cache_keys: list[str],
    reviewer: str,
    rights_id: str = "local-owner",
) -> dict[str, Any]:
    """
    Explicit local owner approval for previously imported/candidate voice takes:
    - Hashes on-disk WAVs, records tts_reviews + tts_review_wavs,
      marks voice_takes publishable=1 & purpose='production', updates matching plan_lines,
      and recomputes day_plans.status.
    """
    init_db(db_path)
    if not reviewer or not reviewer.strip():
        raise ValueError("reviewer is required for local TTS approval")
    if not cache_keys:
        raise ValueError("cache_keys cannot be empty")
    now_iso = datetime.now(timezone.utc).isoformat()
    wav_hashes: list[tuple[str, str]] = []

    with db_session(db_path) as conn:
        for ck in cache_keys:
            vt = conn.execute("SELECT * FROM voice_takes WHERE cache_key = ?", (ck,)).fetchone()
            if not vt:
                raise ValueError(f"voice_take {ck!r} not found")
            wav_path = state_dir / vt["wav_rel_path"]
            if not wav_path.is_file():
                raise ValueError(f"WAV file missing for {ck!r}: {vt['wav_rel_path']}")
            wsha = hashlib.sha256(wav_path.read_bytes()).hexdigest()
            wav_hashes.append((ck, wsha))

        review_sha = hashlib.sha256(
            "|".join(f"{ck}:{wsha}" for ck, wsha in sorted(wav_hashes)).encode("utf-8")
        ).hexdigest()

        conn.execute(
            """
            INSERT OR REPLACE INTO tts_reviews (
                run, service_date, revision, review_sha, reviewer, approved_at, rights_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (run_id, service_date, revision, review_sha, reviewer.strip(), now_iso, rights_id),
        )
        for ck, wsha in wav_hashes:
            conn.execute(
                "INSERT OR REPLACE INTO tts_review_wavs (cache_key, wav_sha, run) VALUES (?, ?, ?)",
                (ck, wsha, run_id),
            )
            conn.execute(
                """
                UPDATE voice_takes
                SET publishable = 1, purpose = 'production', approved_at = ?, approved_by = ?
                WHERE cache_key = ?
                """,
                (now_iso, reviewer.strip(), ck),
            )
            take_id = conn.execute(
                "SELECT take_id FROM voice_takes WHERE cache_key = ?",
                (ck,),
            ).fetchone()["take_id"]
            conn.execute(
                """
                UPDATE plan_lines
                SET publishable = 1, status = 'voiced'
                WHERE take_id = ?
                """,
                (take_id,),
            )

        all_voiced, new_status = _finalize_plan_voice_status(conn, service_date, revision, now_iso)

    return {
        "runId": run_id,
        "approvedCount": len(wav_hashes),
        "reviewSha": review_sha,
        "allVoiced": all_voiced,
        "planStatus": new_status,
    }


def _finalize_plan_voice_status(conn, service_date: str, revision: str, now_iso: str) -> tuple[bool, str]:
    """
    Recompute day_plans.status from actual plan_lines state:
    - If plan is 'script_failed' -> NEVER promote to 'validated'
    - If 0 lines exist ONLY because speech slots failed editorial validation (degradedFallback / validationFailed)
      -> keep/mark 'script_failed' and NEVER promote to 'validated'
    - Legitimate pure-music plan (voluntary music_only or 0 speech budget) or all lines voiced & publishable=1 -> 'validated'
    - All lines voiced but >=1 preview (publishable=0) -> 'preview_voiced'
    - Any line still pending_voice -> 'awaiting_voice'
    Never downgrades an already 'ready' or 'published' plan!
    """
    plan = conn.execute(
        "SELECT status FROM day_plans WHERE service_date = ? AND revision = ?",
        (service_date, revision),
    ).fetchone()
    if not plan or plan["status"] in ("ready", "published"):
        return True, (str(plan["status"]) if plan else "missing")
    if plan["status"] == "script_failed":
        return False, "script_failed"

    total_lines = conn.execute(
        "SELECT COUNT(*) AS n FROM plan_lines WHERE service_date = ? AND revision = ?",
        (service_date, revision),
    ).fetchone()["n"]
    unvoiced = conn.execute(
        "SELECT COUNT(*) AS n FROM plan_lines WHERE service_date = ? AND revision = ? AND status != 'voiced'",
        (service_date, revision),
    ).fetchone()["n"]
    unpublishable = conn.execute(
        "SELECT COUNT(*) AS n FROM plan_lines WHERE service_date = ? AND revision = ? AND publishable != 1",
        (service_date, revision),
    ).fetchone()["n"]

    if total_lines == 0:
        ev_dirs = conn.execute(
            "SELECT direction_json FROM plan_events WHERE service_date = ? AND revision = ? AND kind IN ('L', 'P')",
            (service_date, revision),
        ).fetchall()
        has_degraded_failure = any(
            bool(json.loads(r["direction_json"] or "{}").get("validationFailed"))
            or bool(json.loads(r["direction_json"] or "{}").get("degradedFallback"))
            for r in ev_dirs
        )
        if has_degraded_failure:
            conn.execute(
                "UPDATE day_plans SET status = 'script_failed', updated_at = ? WHERE service_date = ? AND revision = ?",
                (now_iso, service_date, revision),
            )
            return False, "script_failed"

    if unvoiced == 0:
        new_status = "validated" if unpublishable == 0 else "preview_voiced"
    else:
        new_status = "awaiting_voice"

    conn.execute(
        "UPDATE day_plans SET status = ?, updated_at = ? WHERE service_date = ? AND revision = ?",
        (new_status, now_iso, service_date, revision),
    )
    return (unvoiced == 0), new_status


@dataclass
class ExportedPack:
    job_id: str
    pack_dir: Path
    request_json_path: Path
    lines_txt_path: Path
    manifest_path: Path
    line_count: int


@dataclass
class ExportSummary:
    service_date: str
    revision: str
    reused_from_cache: int
    exported_lines: int
    packs: list[ExportedPack]


def export_tts_packages(
    db_path: Path,
    exchange_dir: Path,
    service_date: str,
    revision: str,
    voice_version: str = "sandrone-test-v1",
    model_settings: dict[str, Any] | None = None,
    seed: int = 713,
    gap_ms: int = 480,
    reference_id: str | None = None,
    allow_preview_cache: bool = False,
    purpose: str | None = None,
) -> ExportSummary:
    """
    Export pending TTS lines for (service_date, revision) into Colab-compatible task packs:
    - Binds cache lookup to (script_hash, voice_version, model_settings_hash, reference_id, seed, purpose).
    - Changing reference_id ALWAYS misses old reference's cache and exports fresh packs!
    - When 0 new packs are needed (all cached or pure music), calls finalize so day_plans.status advances cleanly.
    """
    init_db(db_path)
    settings = model_settings or {"model": "Qwen3-TTS-1.7B-Base", "language": "Chinese", "streaming": False}
    settings_hash = _hash_model_settings(settings)
    ref_norm = str(reference_id or "").strip()
    eff_purpose = purpose or ("preview" if allow_preview_cache else "production")
    now_iso = datetime.now(timezone.utc).isoformat()

    reused = 0
    pending: list[dict[str, Any]] = []

    with db_session(db_path) as conn:
        plan_row = conn.execute(
            "SELECT status FROM day_plans WHERE service_date = ? AND revision = ?",
            (service_date, revision),
        ).fetchone()
        if plan_row and plan_row["status"] == "script_failed":
            raise ValueError(
                f"DayPlan {service_date}/{revision} is in 'script_failed' state and cannot be exported for TTS"
            )
        rows = conn.execute(
            """
            SELECT * FROM plan_lines
            WHERE service_date = ? AND revision = ?
            ORDER BY event_id ASC, seq ASC
            """,
            (service_date, revision),
        ).fetchall()

        for r in rows:
            row = dict(r)
            cache_key = compute_voice_cache_key(
                row["script_hash"],
                voice_version,
                settings_hash,
                reference_id=ref_norm,
                seed=seed,
                purpose=eff_purpose,
            )
            # Only skip an already-voiced line if its bound take matches THIS exact identity:
            # - When reference_id is explicitly provided, cache_key MUST match (ref1 -> ref2 always misses!)
            # - When reference_id is omitted, keep already-voiced take matching voice_version + settings_hash
            if row["status"] == "voiced" and row["take_id"]:
                bound = conn.execute(
                    "SELECT cache_key, voice_version, model_settings_hash, publishable FROM voice_takes WHERE take_id = ?",
                    (row["take_id"],),
                ).fetchone()
                if bound and (allow_preview_cache or bound["publishable"] == 1):
                    if ref_norm:
                        if bound["cache_key"] == cache_key:
                            continue
                    elif bound["voice_version"] == voice_version and bound["model_settings_hash"] == settings_hash:
                        continue

            if allow_preview_cache:
                cached = conn.execute(
                    "SELECT * FROM voice_takes WHERE cache_key = ?",
                    (cache_key,),
                ).fetchone()
            else:
                cached = conn.execute(
                    """
                    SELECT vt.* FROM voice_takes vt
                    JOIN tts_review_wavs w ON w.cache_key = vt.cache_key
                    JOIN tts_reviews r ON r.run = w.run
                    WHERE vt.cache_key = ?
                      AND vt.publishable = 1
                      AND vt.purpose = 'production'
                      AND r.approved_at IS NOT NULL
                      AND NOT EXISTS (
                          SELECT 1 FROM tts_review_revocations rev WHERE rev.run = r.run
                      )
                    """,
                    (cache_key,),
                ).fetchone()
            if cached:
                conn.execute(
                    """
                    UPDATE plan_lines
                    SET take_id = ?, voice_version = ?, duration_ms = ?, publishable = ?, status = 'voiced'
                    WHERE line_id = ?
                    """,
                    (
                        cached["take_id"],
                        cached["voice_version"],
                        cached["duration_ms"],
                        cached["publishable"],
                        row["line_id"],
                    ),
                )
                reused += 1
            else:
                pending.append(row)

        if not pending:
            _finalize_plan_voice_status(conn, service_date, revision, now_iso)

    packs: list[ExportedPack] = []
    seen_ids: set[str] = set()
    outgoing_root = exchange_dir / "outgoing"
    outgoing_root.mkdir(parents=True, exist_ok=True)
    run_id = uuid.uuid4().hex[:12]

    for batch_idx in range(0, len(pending), MAX_LINES_PER_PACK):
        chunk = pending[batch_idx : batch_idx + MAX_LINES_PER_PACK]
        part_num = batch_idx // MAX_LINES_PER_PACK + 1
        base_job_id = f"tts-{service_date.replace('-', '')}-{revision}-p{part_num:02d}"
        job_id = base_job_id
        pack_dir = outgoing_root / job_id
        if pack_dir.exists():
            # Never silently overwrite an existing immutable manifest directory!
            job_id = f"{base_job_id}-{run_id[:6]}"
            pack_dir = outgoing_root / job_id
        pack_dir.mkdir(parents=True, exist_ok=False)

        req_lines = []
        txt_lines = []
        line_hashes: dict[str, str] = {}

        for row in chunk:
            lid = row["line_id"]
            tts_text = row["tts_text"].strip()
            if lid in seen_ids:
                raise ValueError(f"Duplicate line_id in export: {lid}")
            if "|" in tts_text or "\n" in tts_text or "\r" in tts_text:
                raise ValueError(f"Illegal '|' or newline in tts_text for {lid}")
            if len(tts_text) > MAX_LINE_CHARS:
                raise ValueError(f"Line {lid} exceeds {MAX_LINE_CHARS} chars ({len(tts_text)})")
            seen_ids.add(lid)
            req_lines.append({"id": lid, "text": tts_text})
            txt_lines.append(f"{lid}|{tts_text}")
            line_hashes[lid] = row["script_hash"]

        req_path = pack_dir / "request.json"
        req_path.write_text(
            json.dumps({"lines": req_lines, "gap_ms": gap_ms, "seed": seed}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        lines_path = pack_dir / "lines.txt"
        lines_path.write_text("\n".join(txt_lines) + "\n", encoding="utf-8")

        manifest_path = pack_dir / "nas_manifest.json"
        manifest_payload = {
            "jobId": job_id,
            "runId": run_id,
            "serviceDate": service_date,
            "revision": revision,
            "voiceVersion": voice_version,
            "referenceId": ref_norm or None,
            "purpose": eff_purpose,
            "modelSettings": settings,
            "modelSettingsHash": settings_hash,
            "seed": seed,
            "gapMs": gap_ms,
            "expectedCount": len(req_lines),
            "lineHashes": line_hashes,
            "exportedAt": now_iso,
        }
        manifest_path.write_text(
            json.dumps(manifest_payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        packs.append(
            ExportedPack(
                job_id=job_id,
                pack_dir=pack_dir,
                request_json_path=req_path,
                lines_txt_path=lines_path,
                manifest_path=manifest_path,
                line_count=len(req_lines),
            )
        )

    if pending:
        with db_session(db_path) as conn:
            conn.execute(
                "UPDATE day_plans SET status = 'awaiting_voice', updated_at = ? WHERE service_date = ? AND revision = ?",
                (now_iso, service_date, revision),
            )

    return ExportSummary(
        service_date=service_date,
        revision=revision,
        reused_from_cache=reused,
        exported_lines=len(pending),
        packs=packs,
    )


def _is_safe_zip_member(name: str) -> bool:
    if not name or "\\" in name or name.startswith("/"):
        return False
    p = PurePosixPath(name)
    if p.is_absolute() or ".." in p.parts:
        return False
    return True


def _validate_pcm16_24k_mono_wav(raw_bytes: bytes) -> tuple[int, float]:
    """Validate 24kHz mono PCM16 WAV bytes; returns (duration_ms, peak_db)."""
    try:
        with wave.open(io.BytesIO(raw_bytes), "rb") as wf:
            channels = wf.getnchannels()
            sr = wf.getframerate()
            sw = wf.getsampwidth()
            nframes = wf.getnframes()
            pcm = wf.readframes(nframes)
    except Exception as exc:
        raise ValueError(f"Invalid WAV format: {exc}") from exc

    if sr != EXPECTED_TTS_SAMPLE_RATE:
        raise ValueError(f"Expected {EXPECTED_TTS_SAMPLE_RATE}Hz WAV, got {sr}Hz")
    if channels != 1:
        raise ValueError(f"Expected mono WAV (1 channel), got {channels}")
    if sw != 2:
        raise ValueError(f"Expected 16-bit PCM WAV, got {sw * 8}-bit")
    if nframes <= 0 or len(pcm) != nframes * 2:
        raise ValueError("Empty or truncated WAV clip")

    duration_ms = int(round((nframes / sr) * 1000))
    if duration_ms < 100:
        raise ValueError(f"WAV clip too short ({duration_ms}ms)")

    samples = struct.unpack(f"<{nframes}h", pcm)
    peak = max(abs(s) for s in samples) / 32768.0
    if peak < 1e-3:
        raise ValueError("WAV clip is effectively silent")
    peak_db = round(20.0 * math.log10(max(peak, 1e-6)), 2)
    return duration_ms, peak_db


@dataclass
class ImportSummary:
    job_id: str
    service_date: str
    revision: str
    imported_lines: int
    publishable: bool
    all_plan_lines_voiced: bool


def import_tts_zip(
    db_path: Path,
    exchange_dir: Path,
    state_dir: Path,
    job_id: str,
    zip_path: Path,
    require_publishable: bool = False,
    local_reviewer: str | None = None,
    rights_id: str = "local-owner",
) -> ImportSummary:
    """
    Validate and transactionally import a Colab TTS return ZIP against its NAS manifest:
    - Physically isolates preview vs production cache dirs (`voice_cache/preview/` vs `voice_cache/production/`).
    - Verifies active plan lines BEFORE writing any bytes to disk.
    - NEVER overwrites an approved production take (`publishable=1`) with an older preview take (`publishable=0`).
    """
    init_db(db_path)
    manifest_path = exchange_dir / "outgoing" / job_id / "nas_manifest.json"
    if not manifest_path.is_file():
        raise ValueError(f"NAS manifest not found for job {job_id}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

    expected_hashes: dict[str, str] = manifest["lineHashes"]
    voice_version: str = manifest["voiceVersion"]
    settings_hash: str = manifest["modelSettingsHash"]
    service_date: str = manifest["serviceDate"]
    revision: str = manifest["revision"]
    manifest_seed: int = int(manifest["seed"])

    if not zip_path.is_file():
        raise ValueError(f"ZIP file not found: {zip_path}")

    with zipfile.ZipFile(zip_path, "r") as zf:
        infos = zf.infolist()
        total_uncompressed = 0
        for info in infos:
            if not _is_safe_zip_member(info.filename):
                raise ValueError(f"Unsafe ZIP member path rejected: {info.filename}")
            total_uncompressed += info.file_size
        if total_uncompressed > MAX_ZIP_UNCOMPRESSED_BYTES:
            raise ValueError(f"ZIP uncompressed size {total_uncompressed} exceeds limit")

        if "cues.json" not in zf.namelist():
            raise ValueError("ZIP missing required cues.json")
        cues_doc = json.loads(zf.read("cues.json").decode("utf-8"))

        if int(cues_doc.get("sampleRate", 0)) != EXPECTED_TTS_SAMPLE_RATE:
            raise ValueError(f"cues.json sampleRate must be {EXPECTED_TTS_SAMPLE_RATE}")
        if "seed" not in cues_doc or int(cues_doc["seed"]) != manifest_seed:
            raise ValueError(f"Seed missing or mismatch: zip={cues_doc.get('seed')} vs manifest={manifest_seed}")

        raw_publishable = cues_doc.get("publishable")
        if not isinstance(raw_publishable, bool):
            raise ValueError("cues.json 'publishable' must be a strict boolean (true/false)")

        # Local NAS manifest purpose + explicit local_reviewer are authoritative.
        # A foreign ZIP can NEVER self-grant publishable=true without local owner approval!
        manifest_purpose = str(manifest.get("purpose") or "preview").strip().lower()
        if manifest_purpose not in ("preview", "production"):
            raise ValueError(f"Unsupported manifest purpose: {manifest_purpose!r}")
        if manifest_purpose != "production" and raw_publishable:
            raise ValueError("Foreign ZIP cannot self-grant publishable=true for a non-production manifest")

        reviewer_clean = str(local_reviewer or "").strip()
        publishable = bool(raw_publishable and manifest_purpose == "production" and reviewer_clean)
        if require_publishable and not publishable:
            if not raw_publishable:
                raise ValueError("ZIP is marked publishable=false and cannot be promoted to production")
            if not reviewer_clean:
                raise ValueError(
                    "Production TTS import requires explicit local_reviewer approval (or private_batch.py approve); "
                    "foreign ZIP cannot self-approve"
                )
            raise ValueError("ZIP cannot be promoted to production")

        take_purpose = manifest_purpose

        got_voice = str(cues_doc.get("voice") or "").strip()
        if not got_voice or got_voice != voice_version:
            raise ValueError(f"Voice version missing or mismatch: zip={got_voice!r} vs manifest={voice_version!r}")
        got_ref = str(cues_doc.get("referenceId") or "").strip()
        if not got_ref:
            raise ValueError("cues.json missing required referenceId")
        expected_ref = str(manifest.get("referenceId") or "").strip()
        if expected_ref and got_ref != expected_ref:
            raise ValueError(f"referenceId mismatch: zip={got_ref!r} vs manifest={expected_ref!r}")

        raw_cues = cues_doc.get("cues")
        if not isinstance(raw_cues, list) or len(raw_cues) == 0:
            raise ValueError("cues.json has empty cues array")

        seen_ids: set[str] = set()
        validated_items: list[dict[str, Any]] = []

        for cue in raw_cues:
            cid = str(cue.get("id") or "")
            cfile = str(cue.get("file") or "")
            if cid not in expected_hashes:
                raise ValueError(f"Unexpected cue id '{cid}' (wrong day/job or extra line)")
            if cid in seen_ids:
                raise ValueError(f"Duplicate cue id '{cid}' in cues.json")
            seen_ids.add(cid)

            if not _is_safe_zip_member(cfile) or not cfile.lower().endswith(".wav"):
                raise ValueError(f"Invalid or unsafe cue audio filename: {cfile}")
            if cfile not in zf.namelist():
                raise ValueError(f"Missing WAV file '{cfile}' referenced by cue '{cid}'")

            cue_tts = str(cue.get("ttsText") or "").strip()
            if not cue_tts:
                raise ValueError(f"Cue '{cid}' missing required ttsText for scriptHash verification")
            got_hash = compute_script_hash(cue_tts)
            if got_hash != expected_hashes[cid]:
                raise ValueError(f"Stale scriptHash for {cid}: text does not match manifest")

            wav_bytes = zf.read(cfile)
            if cue.get("sha256") and hashlib.sha256(wav_bytes).hexdigest() != cue["sha256"]:
                raise ValueError(f"WAV sha256 mismatch for {cid}")
            dur_ms, peak_db = _validate_pcm16_24k_mono_wav(wav_bytes)
            cache_key = compute_voice_cache_key(
                expected_hashes[cid],
                voice_version,
                settings_hash,
                reference_id=got_ref,
                seed=manifest_seed,
                purpose=take_purpose,
            )
            validated_items.append(
                {
                    "line_id": cid,
                    "script_hash": expected_hashes[cid],
                    "cache_key": cache_key,
                    "take_id": f"tk-{cache_key[:12]}",
                    "duration_ms": dur_ms,
                    "peak_db": peak_db,
                    "wav_bytes": wav_bytes,
                }
            )

        missing_ids = set(expected_hashes.keys()) - seen_ids
        if missing_ids:
            raise ValueError(f"Missing expected lines in ZIP: {sorted(missing_ids)[:5]}")

    now_iso = datetime.now(timezone.utc).isoformat()

    # Verify active plan lines BEFORE writing any bytes to disk!
    with db_session(db_path) as conn:
        for item in validated_items:
            row = conn.execute(
                """
                SELECT line_id, script_hash, status, publishable FROM plan_lines
                WHERE line_id = ? AND service_date = ? AND revision = ?
                """,
                (item["line_id"], service_date, revision),
            ).fetchone()
            if not row or row["script_hash"] != item["script_hash"]:
                raise ValueError(
                    f"Stale TTS import rejected before disk write: line {item['line_id']} no longer matches active plan_lines"
                )

    # Write validated WAVs into purpose-isolated content-addressed voice_cache
    cache_dir = state_dir / "voice_cache" / take_purpose
    cache_dir.mkdir(parents=True, exist_ok=True)
    for item in validated_items:
        rel_path = f"voice_cache/{take_purpose}/{item['cache_key']}.wav"
        target_wav = state_dir / rel_path
        tmp_wav = state_dir / f"{rel_path}.tmp"
        tmp_wav.write_bytes(item["wav_bytes"])
        tmp_wav.rename(target_wav)
        item["wav_rel_path"] = rel_path

    with db_session(db_path) as conn:
        review_run_id = f"import-{job_id}"
        if publishable and reviewer_clean:
            review_sha = hashlib.sha256(
                "|".join(
                    f"{it['cache_key']}:{hashlib.sha256(it['wav_bytes']).hexdigest()}"
                    for it in sorted(validated_items, key=lambda x: x["cache_key"])
                ).encode("utf-8")
            ).hexdigest()
            conn.execute(
                """
                INSERT OR REPLACE INTO tts_reviews (
                    run, service_date, revision, review_sha, reviewer, approved_at, rights_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (review_run_id, service_date, revision, review_sha, reviewer_clean, now_iso, rights_id),
            )
        for item in validated_items:
            wav_sha = hashlib.sha256(item["wav_bytes"]).hexdigest()
            # Never overwrite an approved production take with a preview take
            conn.execute(
                """
                INSERT INTO voice_takes (
                    cache_key, take_id, script_hash, voice_version, model_settings_hash,
                    wav_rel_path, duration_ms, peak_db, sample_rate, channels,
                    publishable, purpose, approved_at, approved_by, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?)
                ON CONFLICT(cache_key) DO UPDATE SET
                    duration_ms=excluded.duration_ms,
                    peak_db=excluded.peak_db,
                    publishable=CASE WHEN voice_takes.publishable = 1 THEN 1 ELSE excluded.publishable END,
                    purpose=CASE WHEN voice_takes.publishable = 1 THEN voice_takes.purpose ELSE excluded.purpose END,
                    approved_at=CASE WHEN voice_takes.publishable = 1 THEN voice_takes.approved_at ELSE excluded.approved_at END,
                    approved_by=CASE WHEN voice_takes.publishable = 1 THEN voice_takes.approved_by ELSE excluded.approved_by END
                """,
                (
                    item["cache_key"],
                    item["take_id"],
                    item["script_hash"],
                    voice_version,
                    settings_hash,
                    item["wav_rel_path"],
                    item["duration_ms"],
                    item["peak_db"],
                    EXPECTED_TTS_SAMPLE_RATE,
                    1 if publishable else 0,
                    take_purpose,
                    now_iso if publishable else None,
                    reviewer_clean if publishable else None,
                    now_iso,
                ),
            )
            if publishable and reviewer_clean:
                conn.execute(
                    "INSERT OR REPLACE INTO tts_review_wavs (cache_key, wav_sha, run) VALUES (?, ?, ?)",
                    (item["cache_key"], wav_sha, review_run_id),
                )
            # Do not downgrade an already approved (publishable=1) plan_line with a preview import
            cur = conn.execute(
                """
                UPDATE plan_lines
                SET take_id = ?, voice_version = ?, duration_ms = ?, publishable = ?, status = 'voiced'
                WHERE line_id = ? AND service_date = ? AND revision = ? AND script_hash = ?
                  AND (? = 1 OR publishable = 0)
                """,
                (
                    item["take_id"],
                    voice_version,
                    item["duration_ms"],
                    1 if publishable else 0,
                    item["line_id"],
                    service_date,
                    revision,
                    item["script_hash"],
                    1 if publishable else 0,
                ),
            )
            if cur.rowcount == 0:
                # Either line was already publishable=1 and we attempted a preview import (preserve!), or stale
                existing_line = conn.execute(
                    "SELECT publishable FROM plan_lines WHERE line_id = ? AND service_date = ? AND revision = ? AND script_hash = ?",
                    (item["line_id"], service_date, revision, item["script_hash"]),
                ).fetchone()
                if not existing_line:
                    raise ValueError(
                        f"Stale TTS import rejected: line {item['line_id']} no longer matches active plan_lines"
                    )

        all_voiced, _ = _finalize_plan_voice_status(conn, service_date, revision, now_iso)

    return ImportSummary(
        job_id=job_id,
        service_date=service_date,
        revision=revision,
        imported_lines=len(validated_items),
        publishable=publishable,
        all_plan_lines_voiced=all_voiced,
    )


def revoke_tts_review(
    db_path: Path,
    run_id: str,
    revoked_by: str,
    reason: str = "owner_revoked",
    broadcast_dir: Path | None = None,
) -> dict[str, Any]:
    """
    Audited local revocation of a previously approved TTS run:
    - Collects ALL unpublished (service_date, revision) plans referencing any affected take BEFORE unbinding
    - Records revocation in tts_review_revocations
    - Marks associated voice_takes as publishable=0, approved_at=NULL, approved_by=NULL
    - Invalidates bound plan_lines (publishable=0, take_id=NULL, status='pending_voice')
    - Atomically downgrades ALL affected unpublished day_plans (validated / rendering / ready) back to 'awaiting_voice',
      invalidates their render jobs so they must re-render after re-approval, and removes unpublished ready artifacts
      when broadcast_dir is supplied
    - NEVER alters an already-published broadcast file.
    """
    import shutil as _shutil

    init_db(db_path)
    if not revoked_by or not revoked_by.strip():
        raise ValueError("revoked_by is required")
    now_iso = datetime.now(timezone.utc).isoformat()

    affected_unpublished: list[tuple[str, str]] = []

    with db_session(db_path) as conn:
        rev_row = conn.execute("SELECT * FROM tts_reviews WHERE run = ?", (run_id,)).fetchone()
        if not rev_row:
            raise ValueError(f"tts_review run {run_id!r} not found")

        wav_rows = conn.execute(
            "SELECT cache_key FROM tts_review_wavs WHERE run = ?",
            (run_id,),
        ).fetchall()
        cache_keys = [r["cache_key"] for r in wav_rows]
        take_ids = [f"tk-{ck}" for ck in cache_keys]

        revoked_takes = 0
        revoked_lines = 0
        affected_plans_set: set[tuple[str, str]] = set()
        if rev_row["service_date"] and rev_row["revision"]:
            affected_plans_set.add((str(rev_row["service_date"]), str(rev_row["revision"])))

        if cache_keys:
            q_ck = ",".join("?" for _ in cache_keys)
            actual_tids = [
                r["take_id"]
                for r in conn.execute(
                    f"SELECT take_id FROM voice_takes WHERE cache_key IN ({q_ck})",
                    cache_keys,
                ).fetchall()
            ]
            all_tids = list(dict.fromkeys(take_ids + actual_tids))
            q_tk = ",".join("?" for _ in all_tids)

            # Collect ALL cross-day plans referencing these takes BEFORE unbinding!
            for pr in conn.execute(
                f"SELECT DISTINCT service_date, revision FROM plan_lines WHERE take_id IN ({q_tk})",
                all_tids,
            ).fetchall():
                affected_plans_set.add((str(pr["service_date"]), str(pr["revision"])))

            revoked_takes = conn.execute(
                f"UPDATE voice_takes SET publishable = 0, approved_at = NULL, approved_by = NULL WHERE cache_key IN ({q_ck})",
                cache_keys,
            ).rowcount
            revoked_lines = conn.execute(
                f"""
                UPDATE plan_lines
                SET publishable = 0, take_id = NULL, status = 'pending_voice'
                WHERE take_id IN ({q_tk})
                """,
                all_tids,
            ).rowcount

        for svc_date, rev in sorted(affected_plans_set):
            is_pub = conn.execute(
                "SELECT 1 FROM published_days WHERE service_date = ? AND revision = ?",
                (svc_date, rev),
            ).fetchone()
            if is_pub:
                continue
            cur = conn.execute(
                """
                UPDATE day_plans
                SET status = 'awaiting_voice', updated_at = ?
                WHERE service_date = ? AND revision = ? AND status IN ('validated', 'rendering', 'ready')
                """,
                (now_iso, svc_date, rev),
            )
            if cur.rowcount > 0:
                affected_unpublished.append((svc_date, rev))
                # Invalidate any completed/running render job so it will re-render after re-approval
                conn.execute(
                    """
                    UPDATE jobs
                    SET status = 'failed', error_message = ?, updated_at = ?
                    WHERE service_date = ? AND revision = ? AND step = 'render'
                    """,
                    (f"tts_review_revoked:{run_id}", now_iso, svc_date, rev),
                )

        conn.execute(
            """
            INSERT INTO tts_review_revocations (run, revoked_at, revoked_by, reason)
            VALUES (?, ?, ?, ?)
            """,
            (run_id, now_iso, revoked_by.strip(), reason.strip() or "owner_revoked"),
        )

    if broadcast_dir is not None:
        for svc_date, rev in affected_unpublished:
            unpub_dir = broadcast_dir / svc_date / rev
            if unpub_dir.is_dir():
                _shutil.rmtree(unpub_dir, ignore_errors=True)

    return {
        "run": run_id,
        "serviceDate": rev_row["service_date"],
        "revision": rev_row["revision"],
        "revokedTakes": revoked_takes,
        "revokedLines": revoked_lines,
        "invalidatedPlans": [{"serviceDate": d, "revision": r} for d, r in affected_unpublished],
        "revokedBy": revoked_by.strip(),
        "revokedAt": now_iso,
    }

