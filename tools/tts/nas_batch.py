"""One NAS-authenticated dispatch; retrieve is a separate idempotent command, never publishes."""
import argparse, fcntl, io, json, os, re, subprocess, tempfile, time, uuid, wave, zipfile
from pathlib import Path
from tts_batch import VOICE, encode, sha, validate
from drive_put import check_uri

HERE=Path(__file__).resolve().parent
LIMIT=200*1024*1024
MIME="application/zip"
DRIVE="https://www.googleapis.com/drive/v3/files"

def require(condition, msg):
    if not condition:raise ValueError(msg)

def google():
    from google.oauth2.credentials import Credentials
    from google.auth.transport.requests import AuthorizedSession
    return AuthorizedSession(Credentials.from_authorized_user_file(os.environ["RADIO_DRIVE_CREDENTIALS"],
                                scopes=["https://www.googleapis.com/auth/drive.file"]))

def reserve(client,name,mime):
    r=client.get(DRIVE+"/generateIds",params={"count":1,"space":"drive"},timeout=20)
    r.raise_for_status()
    fid=r.json()["ids"][0]
    meta={"id":fid,"name":name,"mimeType":mime}
    if os.environ.get("RADIO_DRIVE_PARENT"):meta["parents"]=[os.environ["RADIO_DRIVE_PARENT"]]
    r=client.post("https://www.googleapis.com/upload/drive/v3/files",
                  params={"uploadType":"resumable","fields":"id,size"},
                  headers={"X-Upload-Content-Type":mime},json=meta,timeout=25)
    r.raise_for_status()
    check_uri(r.headers["Location"])
    return {"id":fid,"uri":r.headers["Location"]}

def download(client,fid,cap):
    require(re.fullmatch(r"[A-Za-z0-9_-]+",fid),"bad file id")
    with client.get(DRIVE+"/"+fid,params={"alt":"media"},stream=True,timeout=(10,90)) as r:
        if r.status_code==404:raise FileNotFoundError("Drive object not yet visible or not accessible")
        r.raise_for_status()
        raw=bytearray()
        for chunk in r.iter_content(512*1024):
            require(len(raw)+len(chunk)<=cap,"download too large")
            raw.extend(chunk)
        return bytes(raw)

def verify(raw,req,reference,*,voice=VOICE):
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        names=z.namelist()
        require(len(set(names))==len(names)==len(req["lines"])+1,"unexpected members")
        require(sum(i.file_size for i in z.infolist())<=LIMIT,"expanded too large")
        require(z.getinfo("cues.json").file_size<1024*1024,"cue sheet too large")
        doc=json.loads(z.read("cues.json"))
        require(doc["publishable"] is False and doc["voice"]==voice and doc["referenceId"]==reference
                and doc["jobId"]==req["jobId"] and doc["seed"]==req["seed"] and doc["sampleRate"]==24000
                and doc["requestSha256"]==sha(encode(req)),"wrong identity")
        for i,(cue,row) in enumerate(zip(doc["cues"],req["lines"],strict=True),1):
            require((cue["id"],cue["ttsText"],cue["file"])==(row["id"],row["text"],f"{i:03}.wav"),"stale cue")
            wav=z.read(cue["file"])
            require(sha(wav)==cue["sha256"],"wav hash mismatch")
            with wave.open(io.BytesIO(wav)) as w:
                n=w.getnframes()
                require(w.getparams()[:3]==(1,2,24000) and 6000<n<960000 and len(w.readframes(n))==n*2,"bad wav")

def plan(dirs,ref,batch,*,voice=VOICE):
    require(1<=batch<=32,"use a measured batch <=32")
    run=uuid.uuid4().hex
    packs=[]
    seen=set()
    for folder in dirs:
        m=json.loads((folder/"nas_manifest.json").read_bytes())
        req=json.loads((folder/"request.json").read_bytes())
        validate(req)
        require(m["voiceVersion"]==voice and m.get("referenceId") in ("",None,ref),"wrong voice or ref")
        require(m["jobId"]==folder.name and re.fullmatch(r"[\w-]+",folder.name),"job mismatch")
        require(m["expectedCount"]==len(req["lines"]) and m["seed"]==req["seed"] and m["gapMs"]==req["gap_ms"]
                and m["lineHashes"]=={r["id"]:sha(r["text"].strip().encode())[:24] for r in req["lines"]},"manifest mismatch")
        require(not seen.intersection(m["lineHashes"]),"duplicate rows across packs")
        seen.update(m["lineHashes"])
        if not packs:day,rev=m["serviceDate"],m["revision"]
        require((day,rev)==(m["serviceDate"],m["revision"]),"mixed dates/revisions")
        packs.append(dict(request=dict(req,jobId=m["jobId"],referenceId=ref),manifestSha=sha(encode(m))))
    require(0<len(packs)==len(set(p["request"]["jobId"] for p in packs)),"duplicate or empty jobs")
    return dict(run=run,serviceDate=day,revision=rev,referenceId=ref,batch=batch,packs=packs)

def provision(task,client):
    for i,p in enumerate(task["packs"]):
        p.update(reserve(client,f'{task["run"]}-{i:03}.zip',MIME))
    task["done"]=reserve(client,task["run"]+"-_SUCCESS.json","application/json")
    return json.loads(encode(task),object_hook=lambda d:{k:v for k,v in d.items() if k!="uri"})

def launch(task,ref,run_dir,call=subprocess.run):
    name="radio-"+task["run"][:16]
    until=time.monotonic()+5400
    def cli(verb,*args,limit=90):
        call(["colab",verb,"-s",name,*map(str,args)],check=True,stdin=subprocess.DEVNULL,
             timeout=max(1,min(limit,until-time.monotonic())))
    with tempfile.TemporaryDirectory() as tmp:
        path=Path(tmp)/"task.json"
        path.write_bytes(encode(task))
        lease=run_dir/"session"
        lease.write_text(name)
        try:
            cli("new","--gpu","T4",limit=180)
            for src,dst in [(HERE/"tts_batch.py","tts_batch.py"),(HERE/"drive_put.py","drive_put.py"),
                            (ref,"reference.wav" if "candidate" in task else "test-reference-ja.wav"),(path,"task.json")]:
                cli("upload",src,"/content/"+dst)
            cli("exec","--timeout","0","-f",HERE/"run_colab.py",limit=5400)
        finally:
            call(["colab","stop","-s",name],timeout=90,check=True,stdin=subprocess.DEVNULL)
            lease.unlink()

def receive(run_dir,client,get=download,*,voice=VOICE):
    spec=json.loads((run_dir/"expected.json").read_bytes())
    done=json.loads(get(client,spec["done"]["id"],1024*1024))
    require(done["publishable"] is False and all(done[k]==spec[k] for k in ("run","serviceDate","revision","referenceId")),
            "receipt mismatch")
    require(len(done["packs"])==len(spec["packs"])>0,"incomplete run")
    require(("candidate" in spec) == (voice != VOICE), "wrong receiver")
    dest=run_dir/("verified-preview" if voice==VOICE else "verified-candidate")
    if dest.exists():
        require((dest/"_SUCCESS.json").read_bytes()==encode(done),"receipt changed")
    with tempfile.TemporaryDirectory(dir=run_dir) as root:
        staging=Path(root)/"verified"
        staging.mkdir()
        for p,item in zip(spec["packs"],done["packs"],strict=True):
            req=p["request"]
            require(p["id"]==item["id"] and req["jobId"]==item["jobId"] and 0<item["bytes"]<=LIMIT,"unexpected pack")
            name=req["jobId"]+".zip"
            raw=(dest/name).read_bytes() if dest.exists() else get(client,p["id"],item["bytes"])
            require(len(raw)==item["bytes"] and sha(raw)==item["sha256"],"pack hash mismatch")
            verify(raw,req,spec["referenceId"],voice=voice)
            if not dest.exists():(staging/name).write_bytes(raw)
        if not dest.exists():
            (staging/"_SUCCESS.json").write_bytes(encode(done))
            staging.rename(dest)
    return dest

def main():
    os.umask(0o077)
    a=argparse.ArgumentParser()
    a.add_argument("action",choices=["submit","receive"])
    a.add_argument("root",type=Path)
    a.add_argument("--ref",type=Path)
    a.add_argument("--batch",type=int,default=8)
    a.add_argument("--packs",nargs="+",type=Path)
    args=a.parse_args()
    if args.action=="receive":
        print(receive(args.root,google()));return
    if not args.packs or not args.ref:a.error("submit requires --packs and --ref (stock lab reference)")
    require(sha(args.ref.read_bytes())=="cb0d3243da20d449b0f56162d16d483913243049c94502b92da9346fcf641451",
            "this preview runner only accepts the bundled synthetic reference")
    args.root.mkdir(parents=True,exist_ok=True)
    with (args.root/".single-gpu.lock").open("a") as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        require(not any(args.root.glob("*/session")),"check recorded session via colab sessions before retry")
        task=plan(args.packs,sha(args.ref.read_bytes()),args.batch)
        run_dir=args.root/task["run"]
        run_dir.mkdir()
        print("Run directory:",run_dir,flush=True)
        expected=provision(task,google())
        (run_dir/"expected.json").write_bytes(encode(expected))
        launch(task,args.ref,run_dir)
        print("stop returned; check colab sessions; use receive separately")

if __name__=="__main__":main()
