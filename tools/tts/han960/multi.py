"""One Han960 load, mixed-language prefills, one sequence of batched graph replays."""
import json, time, zipfile
from pathlib import Path
import requests, soundfile as sf, torch
from safetensors import safe_open
from batch import Engine, Slot, decode, seed, sync
from han import TEXT, load
from job import BASE_SHA, LANG, MODEL, REV, read_rows, require, sha, verify

def original_ids(tok, rows):
    result = []
    for r in rows:
        ids = tok.encode(r["text"], add_special_tokens=False)
        require(1<=len(ids)<=245 and not set(ids).intersection(tok.all_special_ids)
                and tok.decode(ids, clean_up_tokenization_spaces=False)==r["text"],
                f"split or correct line {r['id']} (1..245 exact BPE tokens)")
        result.append(ids)
    return result

def missing_ids(ids, lookup):
    return sorted({i for line in ids for i in line}.difference(lookup))

def public_embedding(ids):
    if Path("no-base-download").is_file():
        from safetensors.torch import load_file
        d = load_file("delta.safetensors")
        require(d["ids"].tolist()==ids and d["bits"].dtype==torch.int16, "wrong or stale delta")
        return d["bits"].view(torch.bfloat16)
    p = Path("public/model.safetensors")
    if not p.exists():
        p.parent.mkdir(exist_ok=True)
        tmp = p.with_suffix(".part")
        with requests.get(f"https://huggingface.co/{MODEL}/resolve/{REV}/model.safetensors",
                          stream=True, timeout=(20,120)) as r, tmp.open("xb") as f:
            r.raise_for_status()
            for chunk in r.iter_content(4<<20):
                f.write(chunk)
        require(sha(tmp)==BASE_SHA,"public model SHA256")
        tmp.replace(p)
    else:
        require(sha(p)==BASE_SHA,"cached public model SHA256")
    with safe_open(str(p), framework="pt", device="cpu") as model:
        return model.get_tensor(TEXT).index_select(0, torch.tensor(ids)).to(torch.bfloat16)

def append_rows(e, ids, extra):
    table = e.talk.model.text_embedding
    w = table.weight
    require(len(e.lookup)==w.size(0) and tuple(extra.shape)==(len(ids),w.size(1))
            and not set(ids).intersection(e.lookup) and torch.isfinite(extra).all().item(), "row mismatch")
    joined = torch.cat([w,extra.to(w)])
    e.talk.model.text_embedding = torch.nn.Embedding.from_pretrained(joined,freeze=True)
    e.lookup.update({k:w.size(0)+j for j,k in enumerate(ids)})
    e.tc.text_vocab_size = joined.size(0)

def language_prefix(e, langs):
    # Same nine positions as Engine.fixed, only replace the explicit language slot.
    lang_ids = [e.tc.codec_language_id[LANG[k]] for k in langs]
    require(len(e.role)==3 and e.fixed.size(0)==9, "unexpected prefix")
    fixed = e.fixed[None].expand(len(langs),-1,-1).clone()
    fixed[:,len(e.role)+2] = e.emb(torch.tensor(lang_ids,device=e.device)) + e.pad
    return fixed

class Multi(Engine):
    def prefill(self, rows):
        texts = [r["mapped"] for r in rows]
        fixed = language_prefix(self,[r["lang"] for r in rows])
        lengths = [len(t)+11 for t in texts]
        n = max(lengths)
        ids = torch.tensor([[0]*(n-k)+t for k,t in zip(lengths,texts)],device=self.device)
        projected = self.talk.text_projection(self.talk.model.text_embedding(ids))+self.codec_pad
        x = self.spk.new_zeros((len(rows),n,1024))
        for j,t in enumerate(texts):
            x[j,-lengths[j]:-len(t)-2] = fixed[j]
            x[j,-len(t)-2:-2] = projected[j,-len(t):]
        x[:,-2] = self.eot+self.codec_pad
        x[:,-1] = self.end
        left = n-torch.tensor(lengths,device=self.device)
        pos = torch.arange(n,device=self.device)[None]-left[:,None]
        pre = self.talk.model(inputs_embeds=x,attention_mask=(pos>=0).long(),
                              position_ids=pos.clamp_min(0),use_cache=True,return_dict=True)
        return pre,left,n

@torch.inference_mode()
def main():
    t0 = time.perf_counter()
    request = Path("lines.jsonl")
    rows = read_rows(request)
    cfg = json.loads(Path("t4.json").read_text())
    require(torch.cuda.device_count()==1 and torch.cuda.get_device_name() in ("Tesla T4","NVIDIA T4"),
            "use one T4")
    meta = json.loads(Path("packed/build.json").read_text())
    require(meta["sha256"]==sha("packed/han.safetensors") and meta["revision"]==REV,"weights")
    torch.set_num_threads(2)
    e = Multi(load("cuda"))
    require(str(e.spk.dtype)==cfg["compute_dtype"], "dtype")
    ids = original_ids(e.tok,rows)
    missing = missing_ids(ids,e.lookup)
    if missing:
        append_rows(e,missing,public_embedding(missing))
    for r, raw in zip(rows,ids,strict=True):
        r["mapped"] = [e.lookup[t] for t in raw]
        require(LANG[r["lang"]] in e.tc.codec_language_id, "unsupported language")
    width, shrink = (cfg["confirmation"][k] for k in ("batch","shrink"))
    bs, budget = cfg["chosen_decode"]
    require((width, shrink, bs, budget)==(64,16,4,1000), "wrong T4 profile")
    max_tok = max(len(r["mapped"]) for r in rows)
    if max_tok > 85:
        # Whole-paragraph continuous synthesis mode: keeps KV VRAM < 2 GiB on T4 while
        # supporting up to 245 BPE tokens (~300 chars) and 768 acoustic frames (~61.4s).
        eff_width = min(16, max(1, len(rows)))
        eff_shrink = min(8, eff_width)
        eff_prefix = max(96, max_tok + 16)
        eff_limit = 768
        slot = Slot(e, eff_width, limit=eff_limit, prefix=eff_prefix)
        slot.capture([eff_width, eff_shrink])
    else:
        eff_width, eff_shrink = width, shrink
        slot = Slot(e, eff_width)
        slot.capture([eff_width, eff_shrink])
    order = sorted(range(len(rows)),key=lambda i:len(rows[i]["mapped"]))
    ready = sync()
    codes = []
    for start in range(0,len(rows),eff_width):
        chunk = [rows[i] for i in order[start:start+eff_width]]
        out,_ = slot.generate(chunk,[seed(r["text"]) for r in chunk],eff_shrink)
        codes.extend(out)
    ar = sync()
    del slot
    eff_budget = max(budget, max(len(c) for c in codes))
    waves,_ = decode(e,codes,bs,eff_budget)
    decoded = sync()
    dest = Path("output")
    dest.mkdir()
    items = [None]*len(rows)
    for j,w in zip(order,waves,strict=True):
        require(torch.isfinite(w).all().item() and w.abs().max().item()>0, "invalid sample")
        p = dest/f"{j+1:05d}.wav"
        sf.write(p,w.numpy(),24000,subtype="PCM_16")
        r = rows[j]
        items[j] = dict(id=r["id"],lang=r["lang"],tokens=len(r["mapped"]),
                        file=p.name,samples=w.numel(),sha256=sha(p))
    end = sync()
    m = dict(publishable=False,version="han960-multi-1",device=torch.cuda.get_device_name(),
             revision=REV,weights=meta["sha256"],request_sha256=sha(request),n=len(rows),
             added_rows=len(missing),profile=cfg,setup_s=ready-t0,ar_s=ar-ready,
             decode_s=decoded-ar,write_s=end-decoded,total_s=end-t0,
             audio_s=sum(x["samples"] for x in items)/24000,items=items)
    (dest/"manifest.json").write_text(json.dumps(m,indent=2))
    tmp = Path("result.part")
    with zipfile.ZipFile(tmp,"x") as z:
        for p in sorted(dest.iterdir()):
            z.write(p,p.name)
    verify(tmp,request,meta["sha256"])
    tmp.rename("result.zip")
    print("VERIFIED",len(rows),"WAVs",m["audio_s"],"seconds; added rows",len(missing))

if __name__=="__main__":
    main()
