"""Build a one-voice Qwen TTS package from the pinned public release."""
import concurrent.futures, hashlib, json, shutil, sys, time
from pathlib import Path
import requests
from panel import coverage

MODEL = 'Qwen/Qwen3-TTS-12Hz-0.6B-Base'
REV = '5d83992436eae1d760afd27aff78a71d676296fc'
SRC, OUT = Path('public'), Path('packed')
START = '<|im_start|>assistant\n'
TEXT = 'talker.model.text_embedding.weight'

def sha(p):
    with p.open('rb') as f:
        return hashlib.file_digest(f,'sha256').hexdigest()

def fetch():
    info=requests.get(f'https://huggingface.co/api/models/{MODEL}/revision/{REV}?blobs=true',timeout=30)
    info.raise_for_status()
    files={i['rfilename']:i for i in info.json()['siblings']}
    names=['config.json','model.safetensors','speech_tokenizer/config.json','speech_tokenizer/model.safetensors',
           'vocab.json','merges.txt','tokenizer_config.json']
    names.extend(n for n in ['tokenizer.json','special_tokens_map.json','added_tokens.json'] if n in files)
    def get(name):
        dst=SRC/name
        dst.parent.mkdir(exist_ok=True,parents=True)
        meta=files[name]
        expected=meta.get('lfs',{}).get('sha256')
        assert expected or not name.endswith('safetensors')
        if dst.is_file() and dst.stat().st_size==meta['size'] and (not expected or sha(dst)==expected):
            return
        tmp=dst.with_suffix('.part')
        for attempt in range(2):
            try:
                with requests.get(f'https://huggingface.co/{MODEL}/resolve/{REV}/{name}',stream=True,timeout=90) as r:
                    r.raise_for_status()
                    with tmp.open('wb') as f:
                        for part in r.iter_content(4<<20):
                            f.write(part)
                assert tmp.stat().st_size==meta['size'],name
                assert not expected or sha(tmp)==expected,name
                tmp.replace(dst)
                print('verified',name,dst.stat().st_size)
                return
            except (requests.RequestException,AssertionError):
                if attempt: raise RuntimeError('public download failed: '+name) from None
    with concurrent.futures.ThreadPoolExecutor(4) as pool:
        list(pool.map(get,names))
    return {k:files[k]['lfs']['sha256'] for k in names if 'lfs' in files[k]}

def vocabulary(tok, config, rows, lines):
    controls=[config.tts_bos_token_id,config.tts_eos_token_id,config.tts_pad_token_id]
    required=set(range(256))|set(controls)|set(tok.all_special_ids)
    def include(strings):
        for ids in tok(strings,add_special_tokens=False)['input_ids']:
            required.update(ids)
    include([START,'<|im_end|>\n', '，。？！……：；、“”《》—（）·～「」『』0123456789']+lines)
    for lo,hi in [(0x3400,0x4dc0),(0x4e00,0xa000),(0x3000,0x3100),(0xff01,0xff60)]:
        include([chr(i) for i in range(lo,hi)])
    minimum=len(required)
    # Prefer frequent BPE merges. Include any new script *before* fixing rows.
    for i in range(len(tok)):
        if len(required)>=rows: break
        required.add(i)
    assert max(required)<config.talker_config.text_vocab_size
    return sorted(required),minimum

def build():
    begin=time.perf_counter()
    hashes=fetch()
    dl=time.perf_counter()-begin
    import torch, librosa, soundfile as sf
    from transformers import Qwen2TokenizerFast
    from safetensors import safe_open
    from safetensors.torch import save_file
    from qwen_tts.core.models.modeling_qwen3_tts import Qwen3TTSConfig,Qwen3TTSSpeakerEncoder,mel_spectrogram
    cfg=Qwen3TTSConfig.from_pretrained(str(SRC))
    tok=Qwen2TokenizerFast.from_pretrained(str(SRC))
    device='cuda' if torch.cuda.is_available() else 'cpu'
    bf=torch.bfloat16
    OUT.mkdir(exist_ok=True)
    tok.save_pretrained(str(OUT))
    shutil.copy(SRC/'config.json',OUT/'config.json')
    shutil.copy(SRC/'speech_tokenizer/config.json',OUT/'decoder.json')
    voice,sr=sf.read('reference.wav',dtype='float32')
    assert voice.ndim==1 and 3<=len(voice)/sr<=30
    voice=librosa.resample(voice,orig_sr=sr,target_sr=24000)
    feat=mel_spectrogram(torch.from_numpy(voice)[None],n_fft=1024,num_mels=128,sampling_rate=24000,
                         hop_size=256,win_size=1024,fmin=0,fmax=12000).transpose(1,2)
    pack={}
    with torch.inference_mode(),safe_open(str(SRC/'model.safetensors'),framework='pt') as src:
        enc=Qwen3TTSSpeakerEncoder(cfg.speaker_encoder_config).eval()
        enc.load_state_dict({k[16:]:src.get_tensor(k) for k in src.keys() if k.startswith('speaker_encoder.')})
        # FP32 speaker frontend on CPU keeps conditioning independent of GPU type.
        pack['voice']=enc(feat).reshape(-1).to(bf).contiguous()
        assert torch.isfinite(pack['voice']).all() and pack['voice'].norm()>0
        del enc
        for k in src.keys():
            if not k.startswith('talker.') or k==TEXT: continue
            w=src.get_tensor(k)
            if w.ndim==2 and ('.layers.' in k or k.startswith('talker.text_projection.')):
                x=w.to(device=device,dtype=torch.float32)
                scale=(x.abs().amax(1,keepdim=True)/127).clamp_min(1e-12)
                pack[k]=(x/scale).round().clamp(-127,127).to(torch.int8).cpu()
                pack[k+'.scale']=scale.to(bf).cpu()
            else:
                pack[k]=w.to(bf)
        with safe_open(str(SRC/'speech_tokenizer/model.safetensors'),framework='pt') as codec:
            for k in codec.keys():
                if k.startswith('decoder.'):
                    pack[k]=codec.get_tensor(k).to(bf)
        assert any(k.startswith('decoder.') for k in pack)
        remaining=960000000-sum(w.nbytes for w in pack.values())
        target=(remaining-200000)//(2*cfg.talker_config.text_hidden_size+4)
        lines=coverage()
        if Path('scripts.txt').is_file():
            lines+=Path('scripts.txt').read_text().splitlines()
        rows,minimum=vocabulary(tok,cfg,target,lines)
        pack['row_ids']=torch.tensor(rows,dtype=torch.int32)
        pack[TEXT]=src.get_tensor(TEXT).index_select(0,pack['row_ids']).to(bf)
        save_file(pack,str(OUT/'han.safetensors'))
    report=dict(model=MODEL,revision=REV,public_weights=hashes,reference_sha256=sha(Path('reference.wav')),
                size=(OUT/'han.safetensors').stat().st_size,sha256=sha(OUT/'han.safetensors'),
                total_bytes=sum(p.stat().st_size for p in OUT.iterdir() if p.name!='build.json'),
                text_rows=len(rows),mandatory_rows=minimum,original_rows=cfg.talker_config.text_vocab_size,
                quantized_matrices=sum(k.endswith('.weight.scale') for k in pack),coverage_lines=len(lines),
                download_s=round(dl,3),build_incl_download_s=round(time.perf_counter()-begin,3))
    (OUT/'build.json').write_text(json.dumps(report,indent=2))
    print('BUILT',report)

def load(device):
    import torch
    from transformers import Qwen2TokenizerFast
    from safetensors.torch import load_file
    from qwen_tts.core.models.modeling_qwen3_tts import Qwen3TTSConfig,Qwen3TTSTalkerForConditionalGeneration
    from qwen_tts.core.tokenizer_12hz.modeling_qwen3_tts_tokenizer_v2 import (
        Qwen3TTSTokenizerV2Decoder,Qwen3TTSTokenizerV2Config)
    cfg=Qwen3TTSConfig.from_pretrained(str(OUT))
    tok=Qwen2TokenizerFast.from_pretrained(str(OUT))
    dec_cfg=Qwen3TTSTokenizerV2Config.from_dict(json.loads((OUT/'decoder.json').read_text())).decoder_config
    raw=load_file(str(OUT/'han.safetensors'))
    rows=raw.pop('row_ids').tolist()
    lookup={x:i for i,x in enumerate(rows)}
    # Turing has FP16 tensor cores, not native BF16. Keep the serialized W8 package unchanged.
    dtype=(torch.float16 if torch.device(device).type=='cuda' and torch.cuda.get_device_capability()[0]<8
           else torch.bfloat16)
    speaker=raw.pop('voice').to(device=device,dtype=dtype)
    tc=cfg.talker_config
    tc.text_vocab_size=len(rows)
    tc._attn_implementation=tc.code_predictor_config._attn_implementation=dec_cfg._attn_implementation='sdpa'
    from transformers.modeling_utils import no_init_weights
    with no_init_weights():
        talk=Qwen3TTSTalkerForConditionalGeneration(tc)
        decoder=Qwen3TTSTokenizerV2Decoder(dec_cfg)
    for prefix,module in [('talker.',talk),('decoder.',decoder)]:
        state={}
        for k in list(raw):
            if not k.startswith(prefix) or k.endswith('.weight.scale'): continue
            t=raw.pop(k)
            if t.dtype==torch.int8:
                t=(t.to(device=device,dtype=torch.float32)*raw.pop(k+'.scale').to(device=device,dtype=torch.float32)).to(dtype)
            elif t.is_floating_point():
                t=t.to(device=device,dtype=dtype)
            else:
                t=t.to(device)
            state[k[len(prefix):]]=t
        module.load_state_dict(state,strict=True,assign=True)
        module.eval().to(device)
    assert not raw
    return talk,decoder,cfg,tok,lookup,speaker

if __name__=='__main__':
    if sys.argv[1:] == ['check']:
        talk,dec,cfg,tok,lookup,spk=load('cpu')
        assert all(i in lookup for s in coverage() for i in tok.encode(s,add_special_tokens=False))
        print('CLEAN RELOAD OK',len(lookup),spk.shape,len(talk.model.layers),dec.total_upsample)
    else:
        build()
