"""Offline checks against the delivered repository. Use a disposable SQLite DB, no paid calls."""
import io,json,sys,tempfile,subprocess,hashlib,zipfile,wave
from pathlib import Path
from datetime import datetime
from zoneinfo import ZoneInfo
from unittest.mock import patch
sys.path.insert(0,str(Path.cwd()))
from server import worker,production_mixer as pm,tts_exchange as tts,jobs
from server.db import init_db,db_session
from server.config import load_config
from server.deepseek_editor import compute_script_hash

day,rev="2026-12-30","r001"
def q(sql,args=()):
    with db_session(c.db_path) as conn:
        res=conn.execute(sql,args)
        if res.description:return [tuple(r) for r in res.fetchall()]
def status():
    return q("SELECT status FROM day_plans")[0][0]
def init(tmp):
    global c
    c=load_config(Path(tmp))
    c.ensure_dirs()
    init_db(c.db_path)
    q("""INSERT INTO day_plans(service_date,revision,seed,input_hash,status,pool_id,total_duration_samples_48k,created_at,updated_at)
        VALUES (?,?,'713','test','validated','default',4147200000,'t','t')""",(day,rev))
    q("""INSERT INTO plan_events(event_id,service_date,revision,seq,kind,title,start_sample,end_sample,direction_json)
        VALUES ('E',?,?,1,'B','room',0,4147200000,'{"intentionalRoomTone":true}')""",(day,rev))

with tempfile.TemporaryDirectory() as tmp:
    init(tmp)
    print("B only preflight",pm.preflight_production_plan(c,day,rev))
    # Only expensive rendering is stubbed: simulate the real validated->ready transition
    for step,key in [("scan_and_plan",day+"-default"),("script_and_export",day+"-"+rev)]:
        job=jobs.acquire_or_reuse_job(c.db_path,day,rev,step,key)
        jobs.complete_job(c.db_path,job.job_id)
    def rendered(*a):
        q("UPDATE day_plans SET status='ready'")
        return pm.RenderPlanResult(day,rev,Path(tmp),86400000,360,None,None,48000,"production")
    with patch.object(worker,"render_plan_streaming_m4a",side_effect=rendered),patch.object(worker,"publish_revision") as pub:
        for hour in (20,22):
            print(hour,worker.worker_tick(c,datetime(2026,12,29,hour,tzinfo=ZoneInfo("Asia/Shanghai")))["actions"], status())
        print("publish calls",pub.call_count)
    root=c.broadcast_dir/day/rev
    root.mkdir(parents=True)
    subprocess.run(["ffmpeg","-v","error","-f","lavfi","-i","sine=frequency=410:duration=3:sample_rate=48000",
                    "-ac","2","-c:a","aac",str(root/"day.m4a")],check=True)
    (root/"manifest.json").write_text(json.dumps(dict(serviceDate=day,revision=rev,mode="live",broadcastTier="production",
        durationMs=3000,dayStartMs=1798560000000,etag="short",events=[])))
    (root/"cues.json").write_text('{"cues":[]}')
    (root/"checksums.json").write_text(json.dumps({f.name:hashlib.sha256(f.read_bytes()).hexdigest() for f in root.iterdir()}))
    print("Strict publish result",pm.publish_revision(c,day,rev),q("select mode,duration_ms from published_days"))
    a=jobs.acquire_or_reuse_job(c.db_path,day,rev,"lease","same","one",lease_seconds=-1)
    b=jobs.acquire_or_reuse_job(c.db_path,day,rev,"lease","same","two")
    jobs.complete_job(c.db_path,a.job_id,{"source":"stale"})
    print("stale completion",q("select lease_owner,status,result_json from jobs where step='lease'"))

with tempfile.TemporaryDirectory() as tmp:
    init(tmp)
    text="晚上好。"
    q("UPDATE day_plans SET status='scripted'")
    q("UPDATE plan_events SET kind='L',direction_json='{}'")
    q("INSERT INTO plan_lines(line_id,service_date,revision,event_id,seq,display_text,tts_text,script_hash) VALUES ('L',?,?,'E',1,?,?,?)",
      (day,rev,text,text,compute_script_hash(text)))
    def export(ref):
        return tts.export_tts_packages(c.db_path,c.exchange_dir,day,rev,voice_version="lab",reference_id=ref)
    first=export("ref1").packs[0]
    def make_take(ok):
        buf=io.BytesIO()
        with wave.open(buf,"wb") as w:
            w.setparams((1,2,24000,0,"NONE",""));w.writeframes(b"\x10\x01"*24000)
        with zipfile.ZipFile(c.work_dir/"take.zip","w") as z:
            z.writestr("1.wav",buf.getvalue())
            z.writestr("cues.json",json.dumps(dict(seed=713,sampleRate=24000,publishable=ok,voice="lab",referenceId="ref1",
                cues=[dict(id="L",file="1.wav",ttsText=text)])))
        return tts.import_tts_zip(c.db_path,c.exchange_dir,c.state_dir,first.job_id,c.work_dir/"take.zip")
    make_take(True)
    q("UPDATE day_plans SET status='scripted'")
    q("UPDATE plan_lines SET status='pending_voice',take_id=NULL,publishable=0")
    exp=export("ref2")
    print("ref2 reused ref1",exp.reused_from_cache,"new packs",len(exp.packs),"state",status())
    make_take(False)
    print("after importing older preview",q("SELECT publishable FROM voice_takes"),"state",status())
