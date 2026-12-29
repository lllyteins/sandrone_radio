"""CH0713 Qwen3-TTS single-GPU worker. Lab preview or explicitly configured candidate; never approves. No credentials in source."""
import gc, hashlib, io, json, os, sys, time, zipfile
from pathlib import Path

os.environ.update(HF_HUB_DISABLE_PROGRESS_BARS="1", HF_HUB_DISABLE_TELEMETRY="1",
                  HF_HUB_DISABLE_IMPLICIT_TOKEN="1", HF_HUB_DOWNLOAD_TIMEOUT="100",
                  TRANSFORMERS_VERBOSITY="error", TOKENIZERS_PARALLELISM="false")
clock = time.monotonic
START = clock()
JP = "こんばんは。時計の音が聞こえますか。お茶が冷める前に、次の曲をお届けします。"
CKPT = {"0.6B-CustomVoice":"85e237c12c027371202489a0ec509ded67b5e4b5",
        "1.7B-Base":"fd4b254389122332181a7c3db7f27e918eec64e3"}
VOICE = "ch0713-ono-anna-test-v1"
SAMPLE = [
 "晚上好，欢迎来到第七频段。","壁炉里，那根松木刚刚响了一声。",
 "这本书我已经翻到最后一页了。","你猜，书签为什么还夹在开头？",
 "因为有个笨蛋把目录装反了。","先别急着笑，茶还烫着呢。",
 "窗外的雪，把钟楼的轮廓都盖住了。","听见了吗？钢琴的低音刚好落在整点。",
 "把灯调暗一点，接下来这首慢慢听。","我就在这里，等你把这杯茶喝完。"]

def sha(data):
    return hashlib.sha256(data).hexdigest()

def encode(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",",":")).encode()

def demo():
    return {"jobId":"lab-0713","seed":713,"gap_ms":480,
            "lines":[{"id":f"L{i:02}","text":s} for i,s in enumerate(SAMPLE,1)]}

def validate(req):
    import re
    rows = req["lines"]
    if not 1 <= len(rows) <= 100 or len({r["id"] for r in rows}) != len(rows):
        raise ValueError("expected 1..100 unique line IDs")
    for r in rows:
        if not re.fullmatch(r"[\w.:-]{1,128}", r["id"]) or not 0 < len(r["text"].strip()) <= 90 or any(x in r["text"] for x in "|\r\n"):
            raise ValueError("invalid line")
    if not isinstance(req["seed"], int):
        raise ValueError("seed required")

def load(name):
    from huggingface_hub import snapshot_download
    from qwen_tts import Qwen3TTSModel
    print("loading",name,flush=True)
    folder = snapshot_download("Qwen/Qwen3-TTS-12Hz-"+name, revision=CKPT[name], token=False,
                               max_workers=3, ignore_patterns=["*.md",".gitattributes"])
    return Qwen3TTSModel.from_pretrained(folder, device_map="cuda:0", dtype=torch.float16, attn_implementation="sdpa")

def wav(arr, sr):
    a = np.asarray(arr, dtype=np.float32).reshape(-1)
    if sr != 24000 or not .25 < len(a)/sr < 40 or not np.isfinite(a).all() or max(abs(a.min()),abs(a.max())) < .005:
        raise ValueError("bad waveform")
    buf = io.BytesIO()
    sf.write(buf, a * min(1., .93/float(np.abs(a).max())), sr, subtype="PCM_16", format="WAV")
    return buf.getvalue()

class Engine:
    def __init__(self, private=None):
        torch.manual_seed(713)
        self.voice = VOICE
        if private is not None:
            from scipy.signal import resample_poly
            ref = Path("reference.wav")
            data = ref.read_bytes()
            self.ref_id = sha(data)
            self.voice = private["voiceVersion"]
            if self.ref_id != private["referenceId"] or self.voice == VOICE:
                raise ValueError("wrong candidate profile")
            samples, rate = sf.read(io.BytesIO(data), dtype="float32")
            if rate not in (24000, 32000) or samples.ndim != 1 or not 3*rate <= len(samples) <= 12*rate:
                raise ValueError("bad candidate reference")
            if rate == 32000:
                samples = resample_poly(samples, 3, 4).astype("float32")
            self.model = load("1.7B-Base")
            self.prompt = self.model.create_voice_clone_prompt(
                ref_audio=(samples,24000), x_vector_only_mode=True)
            self.reuse = {}
            torch.cuda.synchronize()
            return
        ref = Path("test-reference-ja.wav")
        if not ref.exists():
            m = load("0.6B-CustomVoice")
            audio, sr = m.generate_custom_voice(text=JP, language="Japanese", speaker="Ono_Anna", max_new_tokens=260)
            ref.write_bytes(wav(audio[0], sr))
            del m, audio
            gc.collect()
            torch.cuda.empty_cache()
        self.ref_id = sha(ref.read_bytes())
        self.model = load("1.7B-Base")
        self.prompt = self.model.create_voice_clone_prompt(ref_audio=str(ref), x_vector_only_mode=True)
        torch.cuda.synchronize()

    def call(self, texts, seed):
        torch.manual_seed(seed)
        torch.cuda.synchronize()
        torch.cuda.reset_peak_memory_stats()
        t = clock()
        cap = max(100, max(map(len,texts))*6+20)
        out, sr = self.model.generate_voice_clone(text=texts, language="Chinese", voice_clone_prompt=self.prompt,
            non_streaming_mode=True, temperature=.78, top_k=40, top_p=.96, repetition_penalty=1.06, max_new_tokens=cap)
        torch.cuda.synchronize()
        elapsed = clock()-t
        if sr != 24000 or len(out) != len(texts):
            raise ValueError("model output mismatch")
        durations = [len(x)/sr for x in out]
        good = [wav(x,sr) for x in out]
        stat = dict(batch=len(out),wall=round(elapsed,3),audio=round(sum(durations),3),
                    xrt=round(sum(durations)/elapsed,3),linesMin=round(len(texts)*60/elapsed,2),
                    minSec=round(min(durations),2),maxSec=round(max(durations),2),
                    peakMiB=round(torch.cuda.max_memory_allocated()/2**20),
                    reservedMiB=round(torch.cuda.max_memory_reserved()/2**20),
                    capped=sum(t*12>=cap-2 for t in durations))
        print("BATCH",encode(stat).decode(),flush=True)
        return good,stat

def save_report(report):
    Path("report.json").write_bytes(encode(report))

def render(engine, req, batch, target):
    validate(req)
    if req.get("referenceId", engine.ref_id) != engine.ref_id:
        raise ValueError("unexpected reference")
    if not 1 <= batch <= 128:
        raise ValueError("batch out of bounds")
    lines = req["lines"]
    order = sorted(range(len(lines)), key=lambda i:(len(lines[i]["text"]),i))
    clips,stats = {},[]
    def group(indices):
        texts = [lines[i]["text"] for i in indices]
        seed = (req["seed"]+int(sha(encode(texts))[:8],16)) % (2**31)
        try:
            audio,metrics = engine.call(texts,seed)
        except torch.cuda.OutOfMemoryError:
            if len(indices)==1: raise
        else:
            if metrics["capped"]:
                raise ValueError("token limit; review/split this line")
            stats.append(metrics)
            clips.update(zip(indices,audio))
            return
        gc.collect()
        torch.cuda.empty_cache()
        mid = len(indices)//2
        group(indices[:mid]); group(indices[mid:])
    # Keep only repeated private lines for this run. Identical script keys need identical PCM.
    if hasattr(engine, "reuse"):
        seen = {}
        for i in order:
            seen.setdefault((req["seed"], lines[i]["text"]), i)
        todo = [i for key,i in seen.items() if key not in engine.reuse]
        for start in range(0,len(todo),batch):
            group(todo[start:start+batch])
        for i,r in enumerate(lines):
            key = (req["seed"], r["text"])
            if key in engine.reuse:
                clips[i] = engine.reuse[key]
            else:
                clips[i] = clips[seen[key]]
                if key in engine.repeated:
                    engine.reuse[key] = clips[i]
    else:
        for i in range(0,len(lines),batch):
            group(order[i:i+batch])
    doc = dict(jobId=req["jobId"],voice=getattr(engine,"voice",VOICE),referenceId=engine.ref_id,model=CKPT["1.7B-Base"],
               sampleRate=24000,seed=req["seed"],publishable=False,requestSha256=sha(encode(req)),cues=[])
    with zipfile.ZipFile(target,"w",compression=zipfile.ZIP_DEFLATED,compresslevel=2) as archive:
        for i,r in enumerate(lines):
            name = f"{i+1:03}.wav"
            archive.writestr(name, clips[i])
            doc["cues"].append({"id":r["id"],"file":name,"ttsText":r["text"],"sha256":sha(clips[i])})
        archive.writestr("cues.json",encode(doc))
    return stats

def bench(engine,report):
    # Same length distribution at powers of two. Repeat 8 and the observed best safe tier.
    curves=report["curve"]=[]
    stable=report["repeat"]=[]
    samples=[]
    total=report["totalMiB"]
    same=["壁炉里的松木又响了一声。","茶杯边缘还留着一点温度。","窗外的钟楼已经落满了雪。","你先听听这段钢琴的低音。"]
    def trial(n,seed):
        waves,stat=engine.call([same[i%4] for i in range(n)],seed)
        samples.append((f"n{n}-s{seed}.wav",waves[-1]))
        return stat
    for n in [1,2,4,8,16,32,64,128]:
        if clock()-START>660:
            report["stop"]="time budget"; break
        try:
            stat=trial(n,713)
        except torch.cuda.OutOfMemoryError:
            report["stop"]=f"OOM at {n}"; break
        except Exception as exc:
            report["stop"]=f"{type(exc).__name__} at {n}: {str(exc)[:180]}"; break
        curves.append(stat);save_report(report)
        if stat["reservedMiB"]>=total*.85 or stat["peakMiB"]>=total*.78:
            report["stop"]="VRAM safety threshold";break
        if n>=16 and stat["linesMin"]<curves[-2]["linesMin"]*.92:
            report["stop"]="throughput regressed";break
    else:report["stop"]="test ceiling 128"
    gc.collect();torch.cuda.empty_cache()
    safe=[s for s in curves if s["peakMiB"]<total*.78 and not s["capped"]]
    if safe:
        best=max(safe,key=lambda r:r["linesMin"])["batch"]
        for n in dict.fromkeys([min(8,best),best]):
            for seed in (714,715):
                if clock()-START>800:break
                try:stable.append(trial(n,seed))
                except Exception as exc:
                    report["repeatStop"]=f"{type(exc).__name__} at {n}";break
                save_report(report)
    with zipfile.ZipFile("spot-checks.zip","w",zipfile.ZIP_DEFLATED) as z:
        for k,x in samples:z.writestr(k,x)

def main():
    global torch, np, sf
    import torch,numpy as np,soundfile as sf
    if not torch.cuda.is_available():
        raise RuntimeError("GPU required")
    if "--lab" in sys.argv and "T4" not in torch.cuda.get_device_name():
        raise RuntimeError("Lab is budgeted for T4 only")
    with torch.inference_mode():
        report=dict(gpu=torch.cuda.get_device_name(),torch=str(torch.__version__),
                    totalMiB=round(torch.cuda.get_device_properties(0).total_memory/2**20),ckpt=CKPT)
        print("GPU",report,flush=True)
        private = None
        if "--lab" not in sys.argv:
            task = json.loads(Path("task.json").read_bytes())
            private = task.get("candidate")
            if private is not None:
                if private["referenceId"] != task["referenceId"] or "T4" not in torch.cuda.get_device_name():
                    raise ValueError("wrong candidate task or GPU")
                if any(p["request"]["candidate"] != private for p in task["packs"]):
                    raise ValueError("mixed candidate profiles")
        engine=Engine(private)
        if private is not None:
            from collections import Counter
            counts = Counter((p["request"]["seed"], r["text"]) for p in task["packs"]
                             for r in p["request"]["lines"])
            engine.repeated = {k for k,n in counts.items() if n > 1}
        report["referenceId"]=engine.ref_id
        report["coldSec"]=round(clock()-START,3)
        if "--lab" in sys.argv:
            req=demo()
            Path("request.json").write_bytes(encode(req))
            report["warmup"]=engine.call(["晚上好，欢迎收听。"],710)[1]
            save_report(report)
            try:
                report["demo"]=render(engine,req,5,"result.zip")
            except Exception as exc:
                print("Retry preview as singletons:",repr(exc)[:280],flush=True)
                report["previewRetry"]=type(exc).__name__
                report["demo"]=render(engine,req,1,"result.zip")
            save_report(report)
            bench(engine,report)
        else:
            from drive_put import dispatch
            dispatch(engine,render,report)
        report["totalSec"]=round(clock()-START,2)
        save_report(report)
        print("COMPLETE",report["totalSec"],"s",flush=True)

if __name__=="__main__":main()
