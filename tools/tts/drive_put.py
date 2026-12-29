"""Upload immutable packs first and a completion receipt last. No OAuth token on the GPU."""
import hashlib, json, re, time
from pathlib import Path
from urllib.parse import urlsplit

def check_uri(uri):
    u=urlsplit(uri)
    if u.scheme!="https" or u.netloc not in ("www.googleapis.com","content.googleapis.com") or not u.path.startswith("/upload/drive/v3/files") or u.fragment:
        raise ValueError("unexpected Drive upload endpoint")

def put(uri, data, mime, file_id, send=None):
    import requests
    check_uri(uri)
    send=send or requests.put
    offset=0
    size=len(data)
    probe=False
    for attempt in range(6):
        payload=b"" if probe else data[offset:]
        span=f"bytes */{size}" if probe else f"bytes {offset}-{size-1}/{size}"
        try:
            r=send(uri,data=payload,headers={"Content-Type":mime,"Content-Range":span},
                   timeout=(10,100),allow_redirects=False)
        except requests.RequestException:
            probe=True
        else:
            if r.status_code in (200,201):
                if r.json().get("id")!=file_id:raise RuntimeError("Drive ID mismatch")
                return
            if r.status_code==308:
                last=r.headers.get("Range")
                if last and not re.fullmatch(r"bytes=0-\d+",last):raise RuntimeError("bad offset")
                offset=int(last.split("-")[1])+1 if last else 0
                if offset>size:raise RuntimeError("offset past end")
                probe=offset==size
                continue
            if r.status_code not in (408,429,500,502,503,504):
                raise RuntimeError(f"Drive upload rejected ({r.status_code})")
            probe=True
        time.sleep(min(2**attempt,12))
    raise RuntimeError("Drive upload attempts exhausted")

def dispatch(engine,render,report,upload=put):
    task=json.loads(Path("task.json").read_bytes())
    if task["referenceId"]!=engine.ref_id:raise ValueError("reference mismatch")
    receipt={k:task[k] for k in ("run","serviceDate","revision","referenceId")}
    receipt.update(publishable=False,packs=[])
    report["packs"]=[]
    for entry in task["packs"]:
        req=entry["request"]
        output=Path("latest-pack.zip")
        metrics=render(engine,req,task["batch"],output)
        data=output.read_bytes()
        upload(entry["uri"],data,"application/zip",entry["id"])
        receipt["packs"].append(dict(jobId=req["jobId"],id=entry["id"],bytes=len(data),
                                     sha256=hashlib.sha256(data).hexdigest()))
        report["packs"].append(metrics)
        output.unlink()
    if not receipt["packs"]:raise ValueError("empty run")
    receipt["metrics"]=report["packs"]
    upload(task["done"]["uri"],json.dumps(receipt).encode(),"application/json",task["done"]["id"])
