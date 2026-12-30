"""Optional CPU-side optimization. No model inference, no network, no private voice data in delta."""
import json, struct, zipfile
from job import BASE_SHA, require, sha

def prepare(pack, base, rows, dst):
    import numpy as np
    from safetensors.numpy import save_file
    from tokenizers import Tokenizer
    require(sha(base)==BASE_SHA, "wrong public base file")
    with zipfile.ZipFile(pack) as z:
        tok = Tokenizer.from_str(z.read("tokenizer.json").decode())
        with z.open("han.safetensors") as f:
            n, = struct.unpack("<Q",f.read(8))
            require(n<32<<20,"header")
            desc = json.loads(f.read(n))["row_ids"]
            a,b = desc["data_offsets"]
            require(desc["dtype"]=="I32" and b-a==4*desc["shape"][0],"row ids")
            f.seek(8+n+a)
            keep = np.frombuffer(f.read(b-a),dtype="<i4")
    needed = set()
    for r in rows:
        ids = tok.encode(r["text"],add_special_tokens=False).ids
        require(1<=len(ids)<=85 and tok.decode(ids,skip_special_tokens=False)==r["text"],r["id"])
        needed.update(ids)
    ids = sorted(needed.difference(keep.tolist()))
    if ids:
        # Read original BF16 bits directly: numpy has no standard BF16 dtype.
        with base.open("rb") as f:
            n, = struct.unpack("<Q",f.read(8))
            desc = json.loads(f.read(n))["talker.model.text_embedding.weight"]
            shape = desc["shape"]
            require(desc["dtype"]=="BF16" and shape==[151936,2048],"embedding format")
            buf = []
            for i in ids:
                require(0<=i<shape[0],"token index")
                f.seek(8+n+desc["data_offsets"][0]+4096*i)
                buf.append(f.read(4096))
        data = np.frombuffer(b"".join(buf),dtype="<i2").reshape(len(ids),2048)
        save_file({"ids":np.array(ids,dtype=np.int64),"bits":data},str(dst))
    print("extra public text rows:",len(ids))
