"""Offline integration only: real SQLite/ZIP and synthetic PCM, no accounts or GPU."""
import contextlib
import io
import os
import tempfile
import unittest
import wave
from pathlib import Path
from unittest.mock import Mock, patch

import drive_put
import private_batch as p
from server.config import RadioConfig
from server.db import db_session, init_db

DAY, REV = "2099-03-01", "r001"


def pcm(rate, frames):
    data = io.BytesIO()
    with wave.open(data, "wb") as f:
        f.setparams((1, 2, rate, 0, "NONE", ""))
        f.writeframes(b"\x00\x08\x00\xf8"*(frames//2))
    return data.getvalue()


class Trial(unittest.TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        temp = stack.enter_context(tempfile.TemporaryDirectory())
        stack.enter_context(contextlib.chdir(temp))
        self.cfg = RadioConfig("CH0713", "Asia/Shanghai",
            *(Path(temp)/s for s in ("music","state","work","broadcast","exchange","web")))
        self.cfg.ensure_dirs()
        init_db(self.cfg.db_path)
        self.plan(REV)
        raw = pcm(32000, 203840)
        ref = Path(temp)/"owner.wav"
        ref.write_bytes(raw)
        self.profile = dict(voiceVersion="private-unit-v1", referenceId=p.sha(raw),
            wav=str(ref), rightsId="fixture-unit-only", enabled=True, validThrough="2099-12-31")
        self.root = p.stage(self.cfg, self.profile, DAY, REV, 4)
        self.remote = {}
        stack.enter_context(patch.object(p.nas, "google", return_value=None))
        stack.enter_context(patch.object(p.nas, "reserve", side_effect=lambda c,n,m: dict(id=n,uri="dummy")))
        stack.enter_context(patch.object(p.nas, "launch", side_effect=self.launch))
        real = p.nas.receive
        stack.enter_context(patch.object(p.nas, "receive",
            side_effect=lambda root,c,voice: real(root,c,lambda _,k,limit:self.remote[k],voice=voice)))

    def plan(self, rev):
        with db_session(self.cfg.db_path) as db:
            db.execute("""INSERT INTO day_plans(service_date,revision,seed,input_hash,status,pool_id,
                created_at,updated_at) VALUES (?,?,713,'t','scripted','default','t','t')""",(DAY,rev))
            db.execute("""INSERT INTO plan_events(event_id,service_date,revision,seq,kind,title,
                start_sample,end_sample) VALUES (?,?,?,1,'L','demo',0,4800000)""",(rev,DAY,rev))
            for n in range(101):
                text = "句子"+str(n%100)
                db.execute("""INSERT INTO plan_lines(line_id,service_date,revision,event_id,seq,
                    display_text,tts_text,script_hash) VALUES (?,?,?,?,?,?,?,?)""",
                    (rev+str(n),DAY,rev,rev,n,text,text,p.sha(text.encode())[:24]))

    def launch(self, task, wav, root):
        self.assertEqual(p.sha(wav.read_bytes()),task["referenceId"])
        self.assertNotIn(self.profile["wav"],p.encode(task).decode())
        self.assertNotIn(self.profile["rightsId"],p.encode(task).decode())
        p.save(Path("task.json"), task)
        engine = Mock(voice=task["candidate"]["voiceVersion"],ref_id=task["referenceId"],
                      reuse={},repeated={(713,"句子0")})
        engine.call.side_effect = lambda texts,seed: ([pcm(24000,8000)]*len(texts),dict(capped=0))
        drive_put.dispatch(engine, p.batch.render, {}, lambda _,data,m,k:self.remote.update({k:data}))
        self.assertEqual(sum(len(x.args[0]) for x in engine.call.call_args_list),100)

    def send(self):
        self.profile["allowColab"] = True
        p.submit(self.cfg,self.root,self.profile)
        self.assertNotIn("dummy", (self.root/"expected.json").read_text())

    def review(self):
        self.send()
        return p.collect(self.cfg,self.root,self.profile)

    def test_multipack_local_review_then_cache(self):
        digest = self.review()
        self.assertEqual(p.collect(self.cfg,self.root,self.profile),digest)
        with db_session(self.cfg.db_path) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM voice_takes").fetchone()[0],0)
        p.approve(self.cfg,self.root,self.profile,"offline-owner",digest)
        with db_session(self.cfg.db_path) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM voice_takes").fetchone()[0],100)
            self.assertEqual(db.execute("SELECT SUM(publishable) FROM plan_lines").fetchone()[0],101)
            self.assertEqual(db.execute("SELECT status FROM day_plans").fetchone()[0],"validated")
            self.assertEqual(db.execute("SELECT COUNT(*) FROM published_days").fetchone()[0],0)
        self.plan("r002")
        self.assertIsNone(p.stage(self.cfg,self.profile,DAY,"r002",4))
        next((self.cfg.state_dir/"voice_cache"/"production").glob("*.wav")).write_bytes(b"bad")
        self.plan("r003")
        with self.assertRaises(ValueError):
            p.stage(self.cfg,self.profile,DAY,"r003",4)

    def test_cloud_disabled_or_policy_changed(self):
        for edit in ({}, {"enabled":False}, {"validThrough":"2025-01-01"}, {"referenceId":"bad"}):
            with self.assertRaises(ValueError):
                p.submit(self.cfg,self.root,dict(self.profile,**edit))
        p.nas.launch.assert_not_called()

    def test_no_second_session(self):
        self.send()
        with self.assertRaises(ValueError):
            p.submit(self.cfg,self.root,self.profile)
        p.nas.launch.assert_called_once()

    def test_stale_manifest(self):
        task = p.read(self.root/"pending.json")
        folder = self.cfg.exchange_dir/"outgoing"/task["packs"][0]["request"]["jobId"]
        path = folder/"nas_manifest.json"
        p.save(path,dict(p.read(path),purpose="preview"))
        with self.assertRaises(ValueError):
            self.send()
        p.nas.launch.assert_not_called()

    def test_superseded(self):
        self.send()
        p.stage(self.cfg,self.profile,DAY,REV,4,self.root.name)
        with self.assertRaises(ValueError):
            p.collect(self.cfg,self.root,self.profile)

    def test_changed_text(self):
        digest = self.review()
        with db_session(self.cfg.db_path) as db:
            db.execute("UPDATE plan_lines SET tts_text='新稿' WHERE seq=1")
        with self.assertRaises(ValueError):
            p.approve(self.cfg,self.root,self.profile,"owner",digest)

    def test_ticket_and_media(self):
        digest = self.review()
        with self.assertRaises(ValueError):
            p.approve(self.cfg,self.root,self.profile,"owner","wrong")
        next((self.root/"verified-candidate").glob("*.zip")).write_bytes(b"changed")
        with self.assertRaises(ValueError):
            p.approve(self.cfg,self.root,self.profile,"owner",digest)
        with db_session(self.cfg.db_path) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM voice_takes").fetchone()[0],0)

    def test_cleanup_specific_expired_lease(self):
        lease = self.root/"session"
        name = "radio-"+self.root.name[:16]
        lease.write_text(name)
        with patch.object(p.subprocess,"run") as call:
            with self.assertRaises(ValueError):
                p.expire(self.root)
            call.assert_not_called()
            os.utime(lease,(1,1))
            p.expire(self.root)
            self.assertEqual(call.call_args.args[0],["colab","stop","-s",name])

    def test_32k_prompt_handled_once(self):
        import soundfile
        raw = p.reference(self.profile,DAY)
        Path("reference.wav").write_bytes(raw)
        with patch.object(p.batch,"torch",Mock(),create=True), \
             patch.object(p.batch,"sf",soundfile,create=True), patch.object(p.batch,"load") as load:
            p.batch.Engine(p.identity(self.profile,raw))
            args = load.return_value.create_voice_clone_prompt.call_args.kwargs
            samples, rate = args["ref_audio"]
            self.assertEqual((len(samples),rate),(152880,24000))
            self.assertTrue(args["x_vector_only_mode"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
