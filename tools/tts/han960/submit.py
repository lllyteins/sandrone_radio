"""One local invocation. Requires POSIX, Python 3.12+, authenticated google-colab-cli 0.8.1."""
import argparse, fcntl, json, os, re, shutil, signal, subprocess, sys, tempfile, time, uuid, zipfile
from pathlib import Path
try:
    from .job import FILES, archive, check_ref, read_rows, require, sha, verify
except ImportError:
    from job import FILES, archive, check_ref, read_rows, require, sha, verify

ROOT = Path(__file__).resolve().parent
CHUNK = 12<<20
REMOTE = '''
import hashlib, json, shutil, subprocess, sys, urllib.error, urllib.request, zipfile
from pathlib import Path
base = Path("/content")
work = base/"one"
work.mkdir(mode=0o700)
job = work/"job.zip"
with job.open("xb") as dst:
    for i in range(count):
        part = base/f"in{i:04}.bin"
        with part.open("rb") as f:
            shutil.copyfileobj(f,dst)
        part.unlink()
with job.open("rb") as f:
    if hashlib.file_digest(f,"sha256").hexdigest()!=digest:
        raise ValueError("transfer checksum")
with zipfile.ZipFile(job) as z:
    for n in z.namelist():
        if not n or "/" in n or n.startswith("."):
            raise ValueError("unexpected entry")
        with z.open(n) as src, (work/n).open("xb") as dst:
            shutil.copyfileobj(src,dst)
job.unlink()
pull_cfg = base/".drive_pull.json"
if pull_cfg.exists():
    try:
        spec = json.loads(pull_cfg.read_text(encoding="utf-8"))
        fid = spec["file_id"]
        tok = spec["token"]
        exp_sha = spec["sha256"]
        url = f"https://www.googleapis.com/drive/v3/files/{fid}?alt=media"
        import time as _time
        vpath = work/"voice.zip"
        for _att in range(4):
            req = urllib.request.Request(url, headers={"Authorization": f"Bearer {tok}"})
            h_dl = hashlib.sha256()
            if vpath.exists():
                vpath.unlink()
            try:
                with urllib.request.urlopen(req, timeout=300) as resp, vpath.open("xb") as out_f:
                    while True:
                        buf = resp.read(4 << 20)
                        if not buf:
                            break
                        h_dl.update(buf)
                        out_f.write(buf)
                break
            except urllib.error.HTTPError as _e:
                if _e.code in (403, 429, 500, 502, 503) and _att < 3:
                    _time.sleep(3.0 * (_att + 1))
                    continue
                raise
        if h_dl.hexdigest() != exp_sha:
            raise ValueError("cloud drive voice.zip sha256 mismatch")
    finally:
        pull_cfg.unlink(missing_ok=True)
subprocess.run([sys.executable,"worker.py"],cwd=work,check=True)
h = hashlib.sha256()
n = 0
with (work/"result.zip").open("rb") as f:
    while True:
        data = f.read(chunk)
        if not data: break
        h.update(data)
        (base/f"out{n:04}.bin").write_bytes(data)
        n += 1
(base/"done.txt").write_text(json.dumps(dict(n=n,sha=h.hexdigest())))
'''

def submit(a):
    os.umask(0o077)
    require(shutil.which("colab"),"install and authorize google-colab-cli first")
    request = a.request.resolve()
    rows = read_rows(request)
    weight = None
    drive_pull = None
    if a.ref:
        require(not a.sha256 and not a.base and not a.weights_sha256,"--sha256/--base/--weights-sha256 incompatible with --ref")
        check_ref(a.ref)
    elif a.archive:
        weight = archive(a.archive,a.sha256 or "")
    else:
        require(bool(re.fullmatch(r"[0-9a-f]{64}", (a.sha256 or "").strip().lower())), "--drive-* requires 64-hex --sha256 (archive SHA-256)")
        require(bool(re.fullmatch(r"[0-9a-f]{64}", (a.weights_sha256 or "").strip().lower())), "--drive-* requires 64-hex --weights-sha256 (han.safetensors SHA-256)")
        require(not a.base, "--base is only for local --archive mode")
        try:
            from . import drive_token as dt
        except ImportError:
            import drive_token as dt
        tok, tok_src = dt.mint_short_lived_drive_token()
        meta = dt.resolve_drive_file(tok, file_id=a.drive_file_id, drive_path=a.drive_path)
        print(f"Cloud Drive pull ready ({tok_src}): id={meta['id']} name={meta['name']} size={meta['size']}", flush=True)
        weight = a.weights_sha256.strip().lower()
        drive_pull = {"file_id": meta["id"], "token": tok, "sha256": a.sha256.strip().lower()}
    name = "han"+uuid.uuid4().hex[:14]
    with (Path.home()/".han960-t4.lock").open("a+") as lock, tempfile.TemporaryDirectory() as td:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        a.dest.mkdir(mode=0o700)
        d = Path(td)
        with zipfile.ZipFile(d/"job.zip","x") as z:
            for n in FILES:
                z.write(ROOT/n,n)
            z.write(request,"lines.jsonl")
            if a.ref:
                z.write(a.ref,"reference.wav")
            elif a.archive:
                z.write(a.archive,"voice.zip")
                z.writestr("voice.sha256",a.sha256)
                if a.base:
                    from delta import prepare
                    extra = d/"delta.safetensors"
                    prepare(a.archive,a.base,rows,extra)
                    if extra.exists():
                        z.write(extra,extra.name)
                    z.writestr("no-base-download","1")
            else:
                z.writestr("voice.sha256",a.sha256.strip().lower())
        digest = sha(d/"job.zip")
        size = (d/"job.zip").stat().st_size
        count = (size+CHUNK-1)//CHUNK
        run = d/"run.py"
        run.write_text(f"count={count}\ndigest={digest!r}\nchunk={CHUNK}\n"+REMOTE)
        compile(run.read_text(),"run.py","exec")
        deadline = time.monotonic()+a.timeout
        def cli(verb,*args):
            left = deadline-time.monotonic()
            if left<=0:
                raise TimeoutError("job timeout")
            subprocess.run(["colab",verb,"-s",name,*map(str,args)],stdin=subprocess.DEVNULL,
                           timeout=min(left,360) if verb!="exec" else left,check=True)
        print("T4 session:",name,flush=True)
        marker = a.dest/"session.txt"
        marker.write_text(name)
        tmp = a.dest/"result.part"
        try:
            cli("new","--gpu","T4")
            with (d/"job.zip").open("rb") as f:
                for i in range(count):
                    part = d/f"in{i:04}.bin"
                    part.write_bytes(f.read(CHUNK))
                    cli("upload",part,"/content/"+part.name)
                    part.unlink()
            if drive_pull is not None:
                dp_path = d/".drive_pull.json"
                dp_path.write_text(json.dumps(drive_pull), encoding="utf-8")
                os.chmod(dp_path, 0o600)
                try:
                    cli("upload", dp_path, "/content/.drive_pull.json")
                finally:
                    dp_path.unlink(missing_ok=True)
            cli("exec","--timeout","0","-f",run)
            cli("download","/content/done.txt",d/"receipt")
            rec = json.loads((d/"receipt").read_text())
            require(1<=rec["n"]<=1+(len(rows)*1800000)//CHUNK,"result part count")
            with tmp.open("xb") as f:
                for i in range(rec["n"]):
                    part = d/f"out{i:04}.bin"
                    cli("download","/content/"+part.name,part)
                    f.write(part.read_bytes())
                    part.unlink()
        finally:
            subprocess.run(["colab","stop","-s",name],check=True,timeout=90,stdin=subprocess.DEVNULL)
            marker.rename(a.dest/"stop-returned.txt")
        require(sha(tmp)==rec["sha"],"result transfer checksum")
        m = verify(tmp,request,weight)
        tmp.rename(a.dest/"result.zip")
        print("VERIFIED",m["n"],"WAVs",m["audio_s"],"s; publishable=false")

if __name__=="__main__":
    p = argparse.ArgumentParser()
    p.add_argument("request",type=Path)
    p.add_argument("dest",type=Path)
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--ref",type=Path)
    g.add_argument("--archive",type=Path)
    g.add_argument("--drive-file-id",help="Google Drive file ID for cloud-only W8 pull (zero NAS weight storage)")
    g.add_argument("--drive-path",help="MyDrive-relative path for cloud-only W8 pull (e.g. CH0713/Han960-W8/Han960-xxx.zip)")
    p.add_argument("--sha256",help="Expected SHA-256 of voice.zip archive")
    p.add_argument("--weights-sha256",help="Expected SHA-256 of inner han.safetensors (required for --drive-*)")
    p.add_argument("--base",type=Path,help="pinned public model.safetensors, on NAS only")
    p.add_argument("--timeout",type=int,default=1800)
    def terminate(signum,frame):
        raise SystemExit(128+signum)
    signal.signal(signal.SIGTERM,terminate)
    submit(p.parse_args())
