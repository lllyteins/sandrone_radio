"""Standard-library input and output contract. No Colab, Torch or Drive import."""
import hashlib, io, json, re, shutil, wave, zipfile
from pathlib import Path

LANG = dict(zh="chinese", ja="japanese", en="english", ko="korean",
            fr="french", de="german", ru="russian", es="spanish",
            it="italian", pt="portuguese")
MODEL = "Qwen/Qwen3-TTS-12Hz-0.6B-Base"
REV = "5d83992436eae1d760afd27aff78a71d676296fc"
BASE_SHA = "180b3b10eb1c9f1b4db7806d5475bae3071c0243c299d49926bab1da3b6946f6"
FILES = ("render.py", "han.py", "batch.py", "panel.py", "t4.json",
         "job.py", "worker.py", "multi.py")

def require(ok, why):
    if not ok:
        raise ValueError(why)

def sha(p):
    with Path(p).open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()

def read_rows(p):
    rows, ids = [], set()
    for i, line in enumerate(Path(p).read_text(encoding="utf-8-sig").splitlines(), 1):
        r = json.loads(line)
        require(isinstance(r, dict) and set(r) == {"id", "lang", "text"}, f"schema at {i}")
        k, s = r["id"], r["text"]
        require(isinstance(k,str) and re.fullmatch(r"[a-zA-Z0-9_.:-]{1,96}", k)
                and k not in ids, f"id at {i}")
        require(isinstance(r["lang"],str) and r["lang"] in LANG and isinstance(s,str)
                and s.strip() and len(s)<=1000 and "<|" not in s and "\ufffd" not in s
                and s.replace("\u3000"," ").isprintable(), f"text/lang at {i}")
        ids.add(k)
        rows.append(r)
    require(1 <= len(rows) <= 1024, "1..1024 inputs")
    return rows

def check_ref(path):
    with wave.open(str(path), "rb") as f:
        n, sr = f.getnframes(), f.getframerate()
        require(f.getnchannels()==1 and f.getsampwidth()==2 and 16000<=sr<=96000
                and 3*sr<=n<=30*sr, "mono PCM16 WAV, 16-96 kHz, 3..30 s")
        data = f.readframes(n)
        require(len(data)==2*n and any(data), "empty or truncated reference")

def archive(path, digest, dest=None):
    require(re.fullmatch("[a-f0-9]{64}", digest) and sha(path)==digest, "archive SHA256")
    need = {"han.safetensors","build.json","config.json","decoder.json",
            "tokenizer_config.json","vocab.json","merges.txt","SHA256.json"}
    allow = need | {"special_tokens_map.json","added_tokens.json","tokenizer.json","chat_template.jinja"}
    with zipfile.ZipFile(path) as z:
        names = set(z.namelist())
        require(need<=names<=allow and len(names)==len(z.infolist())
                and sum(f.file_size for f in z.infolist())<1_300_000_000, "packed layout")
        info, hashes = json.loads(z.read("build.json")), json.loads(z.read("SHA256.json"))
        require(info["model"]==MODEL and info["revision"]==REV and info["quantized_matrices"]==233
                and info["public_weights"]["model.safetensors"]==BASE_SHA
                and set(hashes)==names-{"SHA256.json"} and hashes["han.safetensors"]==info["sha256"]
                and info["size"]==z.getinfo("han.safetensors").file_size, "incompatible pack")
        if dest is not None:
            dest.mkdir()
            for name, want in hashes.items():
                with z.open(name) as src, (dest/name).open("xb") as dst:
                    shutil.copyfileobj(src, dst, 4<<20)
                require(sha(dest/name)==want, "pack entry checksum")
        return info["sha256"]

def verify(result, request, expected_weight=None):
    rows = read_rows(request)
    with zipfile.ZipFile(result) as z:
        names = ["manifest.json"] + [f"{i:05}.wav" for i in range(1,len(rows)+1)]
        require(sorted(z.namelist())==sorted(names) and z.testzip() is None, "result ZIP")
        m = json.loads(z.read("manifest.json"))
        require(m["publishable"] is False and m["n"]==len(rows)==len(m["items"])
                and m["request_sha256"]==sha(request) and m["revision"]==REV, "receipt")
        if expected_weight:
            require(m["weights"]==expected_weight, "wrong W8 pack")
        for r, item, name in zip(rows, m["items"], names[1:], strict=True):
            data = z.read(name)
            require(item["id"]==r["id"] and item["lang"]==r["lang"] and item["file"]==name
                    and item["sha256"]==hashlib.sha256(data).hexdigest(), "row or digest mismatch")
            with wave.open(io.BytesIO(data)) as f:
                n = f.getnframes()
                require((f.getframerate(),f.getnchannels(),f.getsampwidth())==(24000,1,2)
                        and n==item["samples"] and n>=3840 and n%1920==0, "bad WAV format or duration")
                pcm = f.readframes(n)
                require(len(pcm)==2*n and any(pcm), "empty or truncated WAV")
        require(abs(sum(x["samples"] for x in m["items"])/24000-m["audio_s"])<1e-6, "duration")
    return m

if __name__ == "__main__":
    import sys
    m = verify(*sys.argv[1:])
    print("VERIFIED",m["n"],m["audio_s"],"publishable=false")
