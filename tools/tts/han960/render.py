"""Batch worker: one UTF-8 line per request, local files only. No notebook or Drive API."""
import time
T0 = time.perf_counter()
import argparse
import json
from pathlib import Path

import soundfile as sf
import torch

from batch import Engine, Slot, decode, seed, sync
from han import load, sha


@torch.inference_mode()
def render(request, dest, tuning):
    lines = request.read_text(encoding='utf-8-sig').splitlines()
    if not lines or not all(s.strip() for s in lines):
        raise ValueError('Supply one nonempty line per request')
    config = json.loads(tuning.read_text())
    if torch.cuda.device_count() != 1 or torch.cuda.get_device_name() != config['device']:
        raise ValueError('Use a single GPU matching the tuning report')
    best = config['confirmation']
    width, shrink = best['batch'], best['shrink']
    if width not in (16, 32, 64, 128, 256) or shrink not in (0, width//4):
        raise ValueError('Invalid batch configuration')
    bs, budget = config['chosen_decode']
    meta = json.loads(Path('packed/build.json').read_text())
    if sha(Path('packed/han.safetensors')) != meta['sha256']:
        raise ValueError('Weight checksum mismatch')
    torch.set_num_threads(2)
    e = Engine(load('cuda'))
    if str(e.spk.dtype) != config['compute_dtype']:
        raise ValueError('Model precision differs from the tuned configuration')
    lengths = [len(e.ids(s)) for s in lines]
    if min(lengths)<1 or max(lengths)>85:
        raise ValueError('Split long sentences first (1–85 text tokens per request)')
    order = sorted(range(len(lines)), key=lengths.__getitem__)
    dest.mkdir(parents=True, exist_ok=False)
    slot = Slot(e, width)
    slot.capture([width, shrink] if shrink else [width])
    ready = sync()
    print('RENDER READY', len(lines), width, shrink, bs, budget, 'setup_s', round(ready-T0,3), flush=True)
    codes = []
    for start in range(0,len(lines),width):
        texts = [lines[j] for j in order[start:start+width]]
        chunk, _ = slot.generate(texts, [seed(t) for t in texts], shrink)
        codes.extend(chunk)
    ar = sync()
    del slot
    waves, stats = decode(e, codes, bs, budget)
    decoded = sync()
    items = [None]*len(lines)
    for j, w in zip(order, waves, strict=True):
        name = f'{j+1:05d}.wav'
        if not torch.isfinite(w).all() or w.abs().max().item()==0:
            raise ValueError(f'Invalid audio for line {j+1}')
        sf.write(dest/name, w.numpy(), 24000, subtype='PCM_16')
        items[j] = dict(file=name, samples=w.numel())
    end = sync()
    audio = sum(i['samples'] for i in items)/24000
    result = dict(device=config['device'], weights=meta['sha256'], request_sha256=sha(request),
                  batch=width, shrink=shrink, decoder=[bs,budget], n=len(lines),
                  audio_s=audio, setup_s=ready-T0, ar_s=ar-ready, decode_s=decoded-ar,
                  write_s=end-decoded, total_s=end-T0, warm_x=audio/(end-ready),
                  cold_x=audio/(end-T0), peak_gib=torch.cuda.max_memory_allocated()/2**30,
                  decode_groups=stats['groups'])
    print('RENDER DONE', json.dumps(result), flush=True)
    (dest/'manifest.json').write_text(json.dumps(dict(**result,items=items),indent=2))


if __name__ == '__main__':
    cli = argparse.ArgumentParser()
    cli.add_argument('request',type=Path)
    cli.add_argument('dest',type=Path)
    cli.add_argument('--tuning',type=Path,default=Path('report.json'))
    args = cli.parse_args()
    render(args.request,args.dest,args.tuning)
