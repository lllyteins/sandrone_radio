from __future__ import annotations

import hashlib
import io
import json
import math
import struct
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
) -> str:
    return hashlib.sha256(
        f"{script_hash}|{voice_version}|{model_settings_hash}".encode("utf-8")
    ).hexdigest()[:24]


def _hash_model_settings(model_settings: dict[str, Any]) -> str:
    canonical = json.dumps(model_settings, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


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
) -> ExportSummary:
    """
    Export pending TTS lines for (service_date, revision) into Colab-compatible task packs:
    - Links cached voice_takes matching (script_hash, voice_version, model_settings_hash).
      By default ONLY reuses publishable=1 takes so preview takes NEVER hijack production!
    - Batches remaining lines (<= 100 lines/pack, <= 90 chars/line, no '|' or newline).
    """
    init_db(db_path)
    settings = model_settings or {"model": "Qwen3-TTS-1.7B-Base", "language": "Chinese", "streaming": False}
    settings_hash = _hash_model_settings(settings)

    reused = 0
    pending: list[dict[str, Any]] = []

    with db_session(db_path) as conn:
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
            if row["status"] == "voiced" and row["take_id"] and (allow_preview_cache or row["publishable"] == 1):
                continue

            cache_key = compute_voice_cache_key(row["script_hash"], voice_version, settings_hash)
            if allow_preview_cache:
                cached = conn.execute(
                    "SELECT * FROM voice_takes WHERE cache_key = ?",
                    (cache_key,),
                ).fetchone()
            else:
                cached = conn.execute(
                    "SELECT * FROM voice_takes WHERE cache_key = ? AND publishable = 1",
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

    packs: list[ExportedPack] = []
    seen_ids: set[str] = set()
    outgoing_root = exchange_dir / "outgoing"
    outgoing_root.mkdir(parents=True, exist_ok=True)

    for batch_idx in range(0, len(pending), MAX_LINES_PER_PACK):
        chunk = pending[batch_idx : batch_idx + MAX_LINES_PER_PACK]
        part_num = batch_idx // MAX_LINES_PER_PACK + 1
        job_id = f"tts-{service_date.replace('-', '')}-{revision}-p{part_num:02d}"
        pack_dir = outgoing_root / job_id
        pack_dir.mkdir(parents=True, exist_ok=True)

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
            "serviceDate": service_date,
            "revision": revision,
            "voiceVersion": voice_version,
            "referenceId": reference_id,
            "modelSettings": settings,
            "modelSettingsHash": settings_hash,
            "seed": seed,
            "gapMs": gap_ms,
            "expectedCount": len(req_lines),
            "lineHashes": line_hashes,
            "exportedAt": datetime.now(timezone.utc).isoformat(),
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
                (datetime.now(timezone.utc).isoformat(), service_date, revision),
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
    if nframes <= 0:
        raise ValueError("Empty WAV clip")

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
) -> ImportSummary:
    """
    Validate and transactionally import a Colab TTS return ZIP against its NAS manifest.
    - Never executes code or extracts raw references/unknown files.
    - Rejects path traversal, zip bombs, wrong day/job/scriptHash, missing/duplicate IDs,
      and invalid WAV specs.
    - Stores validated clips in content-addressed voice_cache so single-line edits reuse valid takes.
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
        if "seed" not in cues_doc or int(cues_doc["seed"]) != int(manifest["seed"]):
            raise ValueError(f"Seed missing or mismatch: zip={cues_doc.get('seed')} vs manifest={manifest['seed']}")

        raw_publishable = cues_doc.get("publishable")
        if not isinstance(raw_publishable, bool):
            raise ValueError("cues.json 'publishable' must be a strict boolean (true/false)")
        publishable = raw_publishable
        if require_publishable and not publishable:
            raise ValueError("ZIP is marked publishable=false and cannot be promoted to production")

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

            # Mandatory ttsText hash verification against manifest scriptHash
            cue_tts = str(cue.get("ttsText") or "").strip()
            if not cue_tts:
                raise ValueError(f"Cue '{cid}' missing required ttsText for scriptHash verification")
            got_hash = compute_script_hash(cue_tts)
            if got_hash != expected_hashes[cid]:
                raise ValueError(f"Stale scriptHash for {cid}: text does not match manifest")

            wav_bytes = zf.read(cfile)
            dur_ms, peak_db = _validate_pcm16_24k_mono_wav(wav_bytes)
            cache_key = compute_voice_cache_key(expected_hashes[cid], voice_version, settings_hash)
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

    # Write validated WAVs into content-addressed voice_cache and commit transactionally
    cache_dir = state_dir / "voice_cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    now_iso = datetime.now(timezone.utc).isoformat()

    for item in validated_items:
        rel_path = f"voice_cache/{item['cache_key']}.wav"
        target_wav = state_dir / rel_path
        tmp_wav = state_dir / f"{rel_path}.tmp"
        tmp_wav.write_bytes(item["wav_bytes"])
        tmp_wav.rename(target_wav)
        item["wav_rel_path"] = rel_path

    with db_session(db_path) as conn:
        for item in validated_items:
            conn.execute(
                """
                INSERT INTO voice_takes (
                    cache_key, take_id, script_hash, voice_version, model_settings_hash,
                    wav_rel_path, duration_ms, peak_db, sample_rate, channels, publishable, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
                ON CONFLICT(cache_key) DO UPDATE SET
                    duration_ms=excluded.duration_ms,
                    peak_db=excluded.peak_db,
                    publishable=excluded.publishable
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
                    now_iso,
                ),
            )
            cur = conn.execute(
                """
                UPDATE plan_lines
                SET take_id = ?, voice_version = ?, duration_ms = ?, publishable = ?, status = 'voiced'
                WHERE line_id = ? AND service_date = ? AND revision = ? AND script_hash = ?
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
                ),
            )
            if cur.rowcount != 1:
                raise ValueError(
                    f"Stale or superseded line '{item['line_id']}' for {service_date}/{revision} (0 rows updated)"
                )

        remaining_unvoiced = conn.execute(
            "SELECT COUNT(*) AS n FROM plan_lines WHERE service_date = ? AND revision = ? AND status != 'voiced'",
            (service_date, revision),
        ).fetchone()["n"]
        remaining_unpublishable = conn.execute(
            "SELECT COUNT(*) AS n FROM plan_lines WHERE service_date = ? AND revision = ? AND publishable != 1",
            (service_date, revision),
        ).fetchone()["n"]
        all_voiced = remaining_unvoiced == 0
        if all_voiced:
            # publishable=false takes NEVER promote plan to production 'validated'!
            next_status = "validated" if remaining_unpublishable == 0 else "preview_voiced"
            conn.execute(
                "UPDATE day_plans SET status = ?, updated_at = ? WHERE service_date = ? AND revision = ?",
                (next_status, now_iso, service_date, revision),
            )

    return ImportSummary(
        job_id=job_id,
        service_date=service_date,
        revision=revision,
        imported_lines=len(validated_items),
        publishable=publishable,
        all_plan_lines_voiced=all_voiced,
    )
