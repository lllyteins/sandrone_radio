"""Offline, no credentials, no GPU. Optional real lab ZIP and deployed server importer."""
import contextlib, io, json, os, subprocess, sys, tempfile, unittest, wave, zipfile
from pathlib import Path
from unittest.mock import patch
import drive_put as remote
import nas_batch as nas
import tts_batch as batch

class Replay:
    def call(self,texts,seed):
        return [self.wavs[t] for t in texts],dict(batch=len(texts),capped=0)

def audio():
    e=Replay()
    if "RADIO_LAB_ZIP" in os.environ:
        with zipfile.ZipFile(os.environ["RADIO_LAB_ZIP"]) as results:
            ref=results.read("test-reference-ja.wav")
            raw=results.read("result.zip")
        with zipfile.ZipFile(io.BytesIO(raw)) as pack:
            doc=json.loads(pack.read("cues.json"))
            e.wavs={r["ttsText"]:pack.read(r["file"]) for r in doc["cues"]}
        nas.verify(raw,batch.demo(),batch.sha(ref))
    else:
        ref=b"fixture"
        buf=io.BytesIO()
        with wave.open(buf,"wb") as w:
            w.setparams((1,2,24000,0,"NONE",""));w.writeframes(b"\x00\x02"*24000)
        e.wavs={s:buf.getvalue() for s in batch.SAMPLE}
    e.ref_id=batch.sha(ref)
    Path("test-reference-ja.wav").write_bytes(ref)
    return e

class Contract(unittest.TestCase):
    def setUp(self):
        stack=contextlib.ExitStack()
        self.addCleanup(stack.close)
        tmp=stack.enter_context(tempfile.TemporaryDirectory())
        stack.enter_context(contextlib.chdir(tmp))
        self.e=audio()
        self.dirs=[]
        for i in range(2):
            path=Path(f"tts-20261230-r001-p0{i+1}")
            path.mkdir()
            self.dirs.append(path)
            req=batch.demo()
            req.pop("jobId")
            req["lines"]=req["lines"][5*i:5*i+5]
            manifest=dict(jobId=path.name,serviceDate="2026-12-30",revision="r001",voiceVersion=batch.VOICE,
                seed=713,gapMs=480,expectedCount=5,lineHashes={r["id"]:batch.sha(r["text"].encode())[:24] for r in req["lines"]})
            (path/"request.json").write_bytes(batch.encode(req))
            (path/"nas_manifest.json").write_bytes(batch.encode(manifest))
        self.spec=nas.plan(self.dirs,self.e.ref_id,4)
        self.remote={}
        def allocate(client,name,mime):
            return dict(id=name,uri="https://www.googleapis.com/upload/drive/v3/files?upload_id=dummy")
        with patch.object(nas,"reserve",side_effect=allocate):
            expected=nas.provision(self.spec,None)
        self.assertNotIn(b"upload_id",batch.encode(expected))
        Path("expected.json").write_bytes(batch.encode(expected))
        Path("task.json").write_bytes(batch.encode(self.spec))
    def send(self):
        remote.dispatch(self.e,batch.render,{},lambda url,data,mime,ident:self.remote.update({ident:data}))
    def receive(self):
        return nas.receive(Path.cwd(),None,lambda _,fid,limit:self.remote[fid])
    def test_roundtrip(self):
        self.send()
        self.assertTrue(list(self.remote)[-1].endswith("_SUCCESS.json"))
        path=self.receive()
        self.assertEqual(len(list(path.glob("*.zip"))),2)
        self.assertEqual(self.receive(),path)
    def test_incomplete(self):
        self.send()
        self.remote.pop(self.spec["done"]["id"])
        with self.assertRaises(KeyError):self.receive()
        self.assertFalse(Path("verified-preview").exists())
    def test_corrupt_second_zip(self):
        self.send()
        self.remote[self.spec["packs"][1]["id"]]=b"truncated"
        with self.assertRaises(ValueError):self.receive()
        self.assertFalse(Path("verified-preview").exists())
    def test_wrong_day(self):
        self.send()
        fid=self.spec["done"]["id"]
        self.remote[fid]=self.remote[fid].replace(b"2026-12-30",b"2026-12-29")
        with self.assertRaises(ValueError):self.receive()
    def test_resume(self):
        import requests
        spans=[]
        def fake(uri,**kwargs):
            spans.append(kwargs["headers"]["Content-Range"])
            if len(spans)==1:raise requests.Timeout()
            r=requests.Response()
            if len(spans)==2:
                r.status_code=308;r.headers["Range"]="bytes=0-3"
            else:
                r.status_code=200;r._content=b'{"id":"slot"}'
            return r
        with patch("time.sleep"):
            remote.put(self.spec["done"]["uri"],b"12345678","text/plain","slot",fake)
        self.assertEqual(spans,["bytes 0-7/8","bytes */8","bytes 4-7/8"])
    def test_upload_failure(self):
        ids=[]
        def fail(uri,data,mime,fid):
            ids.append(fid)
            if len(ids)==2:raise RuntimeError()
        with self.assertRaises(RuntimeError):remote.dispatch(self.e,batch.render,{},fail)
        self.assertNotIn(self.spec["done"]["id"],ids)
    def test_release(self):
        for fail in ("new","upload","exec",None):
            cmds=[]
            def fake(argv,**kwargs):
                cmds.append(argv)
                if argv[1]==fail:raise subprocess.TimeoutExpired(argv,1)
            try:nas.launch(self.spec,Path("test-reference-ja.wav"),Path.cwd(),fake)
            except subprocess.TimeoutExpired:pass
            self.assertEqual(cmds[-1][1],"stop")
            self.assertEqual(cmds[0][3],cmds[-1][3])
            self.assertNotIn("upload_id",str(cmds))
    @unittest.skipUnless(os.environ.get("RADIO_SERVER_ROOT"),"set RADIO_SERVER_ROOT to test repository importer")
    def test_server(self):
        sys.path.insert(0,os.environ["RADIO_SERVER_ROOT"])
        from server.db import init_db,db_session
        from server.tts_exchange import export_tts_packages,import_tts_zip
        from server.deepseek_editor import compute_script_hash
        db=Path("radio.sqlite3")
        init_db(db)
        day,rev="2026-12-30","r001"
        with db_session(db) as c:
            c.execute("INSERT INTO day_plans(service_date,revision,seed,input_hash,status,pool_id,created_at,updated_at) VALUES (?,?,'713','s','scripted','default','t','t')",(day,rev))
            c.execute("INSERT INTO plan_events(event_id,service_date,revision,seq,kind,title,start_sample,end_sample) VALUES ('slot',?,?,1,'L','test',0,4800000)",(day,rev))
            for i,text in enumerate(batch.SAMPLE):
                c.execute("INSERT INTO plan_lines(line_id,service_date,revision,event_id,seq,display_text,tts_text,script_hash) VALUES (?,?,?,'slot',?,?,?,?)",(f"L{i+1:02}",day,rev,i,text,text,compute_script_hash(text)))
        pack,=export_tts_packages(db,Path("exchange"),day,rev,voice_version=batch.VOICE,reference_id=self.e.ref_id).packs
        task=nas.plan([pack.pack_dir],self.e.ref_id,5)
        req=task["packs"][0]["request"]
        out=Path("return.zip")
        batch.render(self.e,req,5,out)
        nas.verify(out.read_bytes(),req,self.e.ref_id)
        args=(db,Path("exchange"),Path("state"),pack.job_id,out)
        with self.assertRaises(ValueError):import_tts_zip(*args,require_publishable=True)
        res=import_tts_zip(*args)
        self.assertEqual((res.imported_lines,res.publishable,res.all_plan_lines_voiced),(10,False,True))
        with db_session(db) as c:
            self.assertEqual(c.execute("SELECT status FROM day_plans").fetchone()[0],"preview_voiced")

if __name__=="__main__":unittest.main(verbosity=2)
