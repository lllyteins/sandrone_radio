"""Owner-side batch runner. Never starts a GPU without explicit submit. No auto-publish."""
import argparse
import fcntl
import io
import json
import os
import re
import struct
import subprocess
import tempfile
import time
import wave
import zipfile
from datetime import date, datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import nas_batch as nas
import tts_batch as batch
from nas_batch import require
from tts_batch import encode, sha
from server.config import load_config
from server.db import db_session
from server import tts_exchange as tx

LAB_REF = "cb0d3243da20d449b0f56162d16d483913243049c94502b92da9346fcf641451"
SETTINGS = dict(model=batch.CKPT["1.7B-Base"], language="Chinese", streaming=False,
                prompt="speaker-only-v1", engine="qwen-tts-0.1.1-fp16-sdpa",
                temperature=.78, topK=40, topP=.96, repetitionPenalty=1.06)


def resolve_model_settings(profile):
    """
    Build deterministic model_settings for cache-key isolation.
    - Legacy/default qwen-1.7b profiles keep SETTINGS unchanged.
    - Han960 W8 profiles (provider == 'han960-w8') bind real tools/tts/han960/t4.json,
      baseRevision, weightsSha256, tokenizerMapVersion, inferenceVersion, and splitVersion.
    - Unknown providers raise ValueError immediately (NEVER silently fall back to 1.7B!).
    """
    prov = str(profile.get("provider") or "qwen-1.7b").strip().lower()
    if prov == "han960-w8":
        import han960_adapter
        return han960_adapter.build_han960_model_settings(profile)
    if prov == "qwen-1.7b":
        return dict(SETTINGS)
    raise ValueError(f"unsupported TTS provider: {prov!r} (expected 'han960-w8' or 'qwen-1.7b')")


def read(path):
    return json.loads(path.read_bytes())


def save(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as fp:
        fp.write(encode(data))
        fp.flush()
        os.fsync(fp.fileno())
    os.replace(fp.name, path)


def reference(profile, day, cloud=False):
    # The private profile, rights record and original path stay on the owner machine.
    require(re.fullmatch(r"private-[a-z0-9-]{1,60}", profile["voiceVersion"]), "voice version")
    today = datetime.now(ZoneInfo("Asia/Shanghai")).date()
    require(profile["enabled"] is True and profile["rightsId"].strip()
            and date.fromisoformat(profile["validThrough"]) >= max(today, date.fromisoformat(day)),
            "profile disabled, expired or missing rights record")
    require(not cloud or profile.get("allowColab") is True, "cloud use disabled")
    source = Path(profile["wav"])
    require(source.is_absolute() and source.stat().st_size <= 2_000_000, "reference path or size")
    raw = source.read_bytes()
    require(sha(raw) == profile["referenceId"] != LAB_REF, "reference changed or lab voice")
    with wave.open(io.BytesIO(raw)) as f:
        rate, count = f.getframerate(), f.getnframes()
        require(f.getnchannels() == 1 and f.getsampwidth() == 2 and rate in (24000, 32000)
                and 3*rate <= count <= 12*rate, "need 3–12s mono PCM16 WAV at 24/32k")
        pcm = f.readframes(count)
        require(len(pcm) == 2*count and max(abs(x[0]) for x in struct.iter_unpack("<h", pcm)) > 160,
                "empty or truncated reference")
    # Strip ancillary WAV tags before exporting. Pin the transport digest separately.
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setparams((1, 2, rate, 0, "NONE", ""))
        w.writeframes(pcm)
    require(sha(buf.getvalue()) != LAB_REF, "lab voice")
    return buf.getvalue()


def identity(profile, raw):
    return dict(voiceVersion=profile["voiceVersion"], referenceId=sha(raw))


def settings(profile):
    return dict(resolve_model_settings(profile), policy=sha(encode([profile["rightsId"], profile["referenceId"]])))


def check_cache(cfg, db, key):
    row = db.execute("SELECT * FROM voice_takes WHERE cache_key=?", (key,)).fetchone()
    if row is None:
        return None
    path = Path("voice_cache")/"production"/(key+".wav")
    require(row["approved_by"] and row["approved_at"] and row["publishable"] == 1
            and row["purpose"] == "production" and row["wav_rel_path"] == str(path)
            and row["take_id"] == "tk-"+key, "cache lacks local approval")
    stored = db.execute("SELECT wav_sha FROM tts_review_wavs WHERE cache_key=?", (key,)).fetchone()
    require(stored and sha((cfg.state_dir/path).read_bytes()) == stored[0], "cached media changed")
    return row["take_id"]


def active_path(cfg, day, rev):
    require(date.fromisoformat(day).isoformat() == day and re.fullmatch(r"[\w-]{1,64}", rev),
            "invalid date/revision")
    return cfg.state_dir / f"tts-active-{day}-{rev}.json"


def build_task(cfg, dirs, profile, ident, size):
    require(type(size) is int and 1 <= size <= 8, "use 1..8, lower on long lines")
    task = nas.plan(dirs, ident["referenceId"], size, voice=ident["voiceVersion"])
    export_ids = set()
    for folder, pack in zip(dirs, task["packs"], strict=True):
        m = read(folder/"nas_manifest.json")
        require(m["purpose"] == "production" and m["referenceId"] == ident["referenceId"]
                and m["modelSettings"] == settings(profile)
                and m["modelSettingsHash"] == tx._hash_model_settings(settings(profile))
                and m["seed"] == 713, "wrong purpose, reference or settings")
        export_ids.add(m["runId"])
        pack["request"].update(candidate=ident, manifestSha=pack["manifestSha"])
    require(len(export_ids) == 1, "mixed exports")
    task.update(candidate=ident, exportId=export_ids.pop())
    return task


def stage(cfg, profile, day, rev, size, replace=None):
    prov = str(profile.get("provider") or "qwen-1.7b").strip().lower()
    if prov == "han960-w8":
        import han960_adapter
        return han960_adapter.stage_han960_run(cfg, profile, day, rev, replace_run=replace)
    require(prov == "qwen-1.7b", f"unsupported TTS provider: {prov!r}")
    pointer = active_path(cfg, day, rev)
    raw = reference(profile, day)
    ident = identity(profile, raw)
    previous = read(pointer)["run"] if pointer.exists() else None
    require(previous == replace, "existing run: resume it, or explicitly replace its exact ID")
    with db_session(cfg.db_path) as db:
        row = db.execute("SELECT status FROM day_plans WHERE service_date=? AND revision=?",
                         (day, rev)).fetchone()
        require(row and row[0] in ("scripted", "awaiting_voice", "preview_voiced"), "not editable")
        lines = db.execute("SELECT * FROM plan_lines WHERE service_date=? AND revision=?",
                           (day, rev)).fetchall()
        require(lines, "no lines: skip GPU, verify music-only separately")
        for line in lines:
            require(line["script_hash"] == sha(line["tts_text"].strip().encode())[:24], "stale line")
            key = tx.compute_voice_cache_key(line["script_hash"], ident["voiceVersion"],
                tx._hash_model_settings(settings(profile)), ident["referenceId"], 713, "production")
            check_cache(cfg, db, key)
    result = tx.export_tts_packages(cfg.db_path, cfg.exchange_dir, day, rev,
        voice_version=ident["voiceVersion"], model_settings=settings(profile),
        reference_id=ident["referenceId"], purpose="production")
    if not result.packs:
        save(pointer, {"run": None})
        return None
    task = build_task(cfg, [p.pack_dir for p in result.packs], profile, ident, size)
    root = cfg.exchange_dir/"runs"/task["run"]
    root.mkdir(parents=True, exist_ok=False)
    save(root/"pending.json", task)
    save(pointer, {"run": task["run"], "pin": sha(encode(task))})
    return root


def check_lines(cfg, db, task):
    args = (task["serviceDate"], task["revision"])
    plan = db.execute("SELECT status FROM day_plans WHERE service_date=? AND revision=?", args).fetchone()
    require(plan and plan[0] == "awaiting_voice", "plan advanced or cancelled")
    wanted = {r["id"]: r["text"] for p in task["packs"] for r in p["request"]["lines"]}
    rows = db.execute("SELECT * FROM plan_lines WHERE service_date=? AND revision=?", args).fetchall()
    for row in rows:
        text = row["tts_text"].strip()
        require(row["script_hash"] == sha(text.encode())[:24], "edited without rehash")
        if row["line_id"] in wanted:
            require(wanted.pop(row["line_id"]) == text, "script changed")
        else:
            m = read(cfg.exchange_dir/"outgoing"/task["packs"][0]["request"]["jobId"]/"nas_manifest.json")
            key = tx.compute_voice_cache_key(row["script_hash"], m["voiceVersion"], m["modelSettingsHash"],
                                             m["referenceId"], m["seed"], "production")
            require(row["status"] == "voiced" and row["publishable"] == 1 and row["take_id"]
                    and row["take_id"] == check_cache(cfg, db, key), "incomplete run")
    require(not wanted, "line disappeared")


def current(cfg, root, profile, cloud=False):
    task = read(root/"pending.json")
    day, rev = task["serviceDate"], task["revision"]
    anchor = read(active_path(cfg, day, rev))
    require(root.name == task["run"] == anchor["run"] and anchor["pin"] == sha(encode(task)),
            "retired run or changed request")
    raw = reference(profile, day, cloud)
    dirs = [cfg.exchange_dir/"outgoing"/p["request"]["jobId"] for p in task["packs"]]
    fresh = build_task(cfg, dirs, profile, identity(profile, raw), task["batch"])
    require(dict(fresh, run=root.name) == task, "stale export")
    with db_session(cfg.db_path) as db:
        check_lines(cfg, db, task)
    return task, raw


def submit(cfg, root, profile, allow_cloud=True, transport_fn=None):
    prov = str(profile.get("provider") or "qwen-1.7b").strip().lower()
    if prov == "han960-w8":
        import han960_adapter
        return han960_adapter.submit_han960_run(cfg, root, profile, allow_cloud=allow_cloud, transport_fn=transport_fn)
    require(prov == "qwen-1.7b", f"unsupported TTS provider: {prov!r}")
    task, raw = current(cfg, root, profile, cloud=True)
    require(not (root/"expected.json").exists(), "already submitted: collect or reconcile")
    expected = nas.provision(task, nas.google())
    save(root/"expected.json", expected)
    with tempfile.TemporaryDirectory(dir=None) as d:
        wav = Path(d)/"reference.wav"
        wav.write_bytes(raw)
        nas.launch(task, wav, root)


def collect(cfg, root, profile):
    prov = str(profile.get("provider") or "qwen-1.7b").strip().lower()
    if prov == "han960-w8":
        import han960_adapter
        return han960_adapter.collect_han960_run(cfg, root, profile)
    require(prov == "qwen-1.7b", f"unsupported TTS provider: {prov!r}")
    task, _ = current(cfg, root, profile)
    spec = read(root/"expected.json")
    # The approved identity comes from the local pending manifest, not the remote ZIP.
    require({k: v for k, v in spec.items() if k not in ("done", "packs")} ==
            {k: v for k, v in task.items() if k != "packs"} and
            [{k: v for k, v in p.items() if k != "id"} for p in spec["packs"]] == task["packs"],
            "transport manifest changed")
    dest = nas.receive(root, nas.google(), voice=profile["voiceVersion"])
    ticket = {"run": root.name, "task": sha(encode(task)), "receipt": sha((dest/"_SUCCESS.json").read_bytes()),
              "zips": {p["request"]["jobId"]: sha((dest/(p["request"]["jobId"]+".zip")).read_bytes())
                       for p in task["packs"]}}
    saved = cfg.state_dir/f"review-{root.name}.json"
    require(not saved.exists() or read(saved) == ticket, "changed review")
    save(saved, ticket)
    return sha(encode(ticket))


def expire(root):
    lease = root/"session"
    name = lease.read_text().strip()
    require(name == "radio-"+root.name[:16] and time.time()-lease.stat().st_mtime > 5700,
            "unexpected or still active session")
    subprocess.run(["colab","stop","-s",name], check=True, timeout=90, stdin=subprocess.DEVNULL)
    lease.unlink()


def main():
    os.umask(0o077)
    cli = argparse.ArgumentParser()
    cli.add_argument("action", choices=["stage","submit","collect","approve","expire","reconcile"])
    cli.add_argument("--profile", type=Path)
    cli.add_argument("--date")
    cli.add_argument("--rev")
    cli.add_argument("--run")
    cli.add_argument("--replace-run")
    cli.add_argument("--batch", type=int, default=8)
    cli.add_argument("--reviewer")
    cli.add_argument("--review-sha")
    cli.add_argument("--allow-cloud", action="store_true")
    a = cli.parse_args()
    cfg = load_config()
    runs = cfg.exchange_dir/"runs"
    runs.mkdir(parents=True, exist_ok=True)
    if a.action != "stage":
        require(re.fullmatch("[0-9a-f]{32}", a.run or ""), "explicit run required")
        root = runs/a.run
    with (runs/".single-gpu.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if a.action == "expire":
            return expire(root)
        if a.action == "reconcile":
            import han960_adapter
            print(json.dumps(han960_adapter.reconcile_han960_run(cfg, root), ensure_ascii=False, indent=2))
            return
        require(a.profile and a.profile.is_file(), "owner profile required")
        profile = read(a.profile)
        if a.action in ("stage","submit"):
            require(not any(runs.glob("*/session")) and not any(runs.glob("*/chunk-*/session.txt")), "unresolved session; reconcile first")
        if a.action == "stage":
            folder = stage(cfg, profile, a.date, a.rev, a.batch, a.replace_run)
            print(folder.name if folder else "no pending lines; skip GPU")
        elif a.action == "submit":
            require(a.allow_cloud, "explicit cloud opt-in required")
            submit(cfg, root, profile)
        elif a.action == "collect":
            print("candidate only; review SHA:", collect(cfg, root, profile))
        else:
            approve(cfg, root, profile, a.reviewer, a.review_sha)
            print("local approval recorded; not published")


def approve(cfg, root, profile, reviewer, digest):
    prov = str(profile.get("provider") or "qwen-1.7b").strip().lower()
    if prov == "han960-w8":
        import han960_adapter
        return han960_adapter.approve_han960_run(cfg, root, profile, reviewer, digest)
    require(prov == "qwen-1.7b", f"unsupported TTS provider: {prov!r}")
    require(reviewer and reviewer.strip() and digest, "owner review required")
    ticket = read(cfg.state_dir/f"review-{root.name}.json")
    require(ticket["run"] == root.name and sha(encode(ticket)) == digest, "wrong review digest")
    task, _ = current(cfg, root, profile)
    require(ticket["task"] == sha(encode(task)), "changed task")
    day, rev = task["serviceDate"], task["revision"]
    dest = root/"verified-candidate"
    require(ticket["receipt"] == sha((dest/"_SUCCESS.json").read_bytes()), "changed receipt")
    voice = task["candidate"]["voiceVersion"]
    mh = tx._hash_model_settings(settings(profile))
    now = datetime.now(timezone.utc).isoformat()
    rows = []
    folder = cfg.state_dir/"voice_cache"/"production"
    folder.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=folder) as tmp:
        for p in task["packs"]:
            req = p["request"]
            job = req["jobId"]
            raw = (dest/(job+".zip")).read_bytes()
            require(sha(raw) == ticket["zips"][job], "unreviewed archive")
            nas.verify(raw, req, task["referenceId"], voice=voice)
            with zipfile.ZipFile(io.BytesIO(raw)) as z:
                doc = json.loads(z.read("cues.json"))
                require(doc["model"] == SETTINGS["model"], "model mismatch")
                for cue in doc["cues"]:
                    wav = z.read(cue["file"])
                    ms, peak = tx._validate_pcm16_24k_mono_wav(wav)
                    script = sha(cue["ttsText"].strip().encode())[:24]
                    key = tx.compute_voice_cache_key(script, voice, mh, task["referenceId"],
                                                     req["seed"], "production")
                    f = Path(tmp)/(key+".wav")
                    require(not f.exists() or f.read_bytes() == wav, "conflicting takes")
                    f.write_bytes(wav)
                    rows.append((cue["id"], key, script, ms, peak))
        with db_session(cfg.db_path) as db:
            db.execute("BEGIN IMMEDIATE")
            check_lines(cfg, db, task)
            require(read(active_path(cfg, day, rev))["run"] == root.name, "superseded")
            db.execute("""CREATE TABLE IF NOT EXISTS tts_review_wavs
                (cache_key TEXT PRIMARY KEY,wav_sha TEXT NOT NULL,run TEXT NOT NULL)""")
            for line, key, script, ms, peak in rows:
                src = Path(tmp)/(key+".wav")
                out = folder/src.name
                try:
                    os.link(src, out)
                except FileExistsError:
                    require(sha(out.read_bytes()) == sha(src.read_bytes()), "cache conflict")
                take = "tk-"+key
                check_cache(cfg, db, key)
                db.execute("""INSERT OR IGNORE INTO voice_takes
                    (cache_key,take_id,script_hash,voice_version,model_settings_hash,wav_rel_path,
                     duration_ms,peak_db,sample_rate,channels,publishable,purpose,created_at,approved_at,approved_by)
                    VALUES (?,?,?,?,?,?,?,?,24000,1,1,'production',?,?,?)""",
                    (key,take,script,voice,mh,str(out.relative_to(cfg.state_dir)),ms,peak,now,now,reviewer))
                db.execute("INSERT OR IGNORE INTO tts_review_wavs VALUES (?,?,?)",
                           (key, sha(src.read_bytes()), root.name))
                require(check_cache(cfg, db, key) == take, "cache row conflict")
                n = db.execute("""UPDATE plan_lines SET take_id=?,voice_version=?,duration_ms=?,
                    publishable=1,status='voiced' WHERE line_id=? AND service_date=? AND revision=?
                    AND script_hash=?""", (take,voice,ms,line,day,rev,script)).rowcount
                require(n == 1, "line mismatch")
            db.execute("""CREATE TABLE IF NOT EXISTS tts_reviews
                (run TEXT PRIMARY KEY,service_date TEXT,revision TEXT,review_sha TEXT,
                 reviewer TEXT,approved_at TEXT,rights_id TEXT)""")
            db.execute("INSERT INTO tts_reviews VALUES (?,?,?,?,?,?,?)",
                       (root.name,day,rev,digest,reviewer,now,profile["rightsId"]))
            require(tx._finalize_plan_voice_status(db, day, rev, now)[1] == "validated",
                    "not all lines approved")


if __name__ == "__main__":
    main()
