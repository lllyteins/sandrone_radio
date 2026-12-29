"""Owner-side ncm-cli 0.1.7 read-only adapter. Does not play, download, or store audio."""
import json, subprocess

def ask(action, *options):
    if action not in {"created","collected","get","tracks"}:
        raise ValueError("read-only")
    result=subprocess.run(["ncm-cli","playlist",action,*options,"--output","json"],
                          capture_output=True,text=True,timeout=25,stdin=subprocess.DEVNULL)
    try: obj=json.loads(result.stdout)
    except ValueError:raise RuntimeError("unavailable capability or non-JSON; check ncm-cli commands") from None
    if result.returncode or obj.get("code")!=200 or "data" not in obj:
        raise RuntimeError(f"playlist {action} failed: {obj.get('code')}; keep previous snapshot")
    return obj["data"]

def lists(kind="created",offset=0,limit=20,call=ask):
    if kind not in {"created","collected"} or offset<0 or not 1<=limit<=500:raise ValueError("invalid page")
    data=call(kind,"--offset",str(offset),"--limit",str(limit))
    return int(data["recordCount"]),[dict(id=str(x["id"]),title=x["name"],count=int(x["trackCount"]))
                                     for x in data["records"]]

def get_playlist(playlist_id,call=ask):
    pid=str(playlist_id)
    if not 0<len(pid)<=256 or pid.startswith("-"):raise ValueError("bad playlist ID")
    def detail():
        data=call("get","--playlistId",pid)
        if str(data["id"])!=pid:raise ValueError("unexpected playlist")
        return int(data["trackCount"]),data["trackUpdateTime"]
    before=detail()
    size=before[0]
    if not 0<size<=20000:raise ValueError("empty/oversize; require owner review")
    rows=[]
    seen=set()
    for _ in range(700):
        if len(rows)>=size:break
        page=call("tracks","--playlistId",pid,"--offset",str(len(rows)),"--limit","30")
        if not isinstance(page,list) or not page:raise ValueError("incomplete playlist")
        ident=tuple(str(x["id"]) for x in page)
        if ident in seen:raise ValueError("repeated page")
        seen.add(ident)
        for r in page:
            if not isinstance(r.get("duration"),int) or r["duration"]<=0:raise ValueError("duration missing")
            rows.append(dict(position=len(rows),songId=str(r["id"]),originalId=str(r["originalId"]),
                title=r["name"],durationMs=r["duration"],album=(r.get("album") or {}).get("name"),
                artists=[a["name"] for a in r.get("artists") or []],
                localPlayerCandidate=r.get("visible") is True and r.get("playFlag") is True
                                     and r.get("freeTrailFlag") is False,
                nasStatus="metadata_only"))
    if len(rows)!=size or before!=detail():raise ValueError("changed or incomplete; keep previous snapshot")
    return rows
