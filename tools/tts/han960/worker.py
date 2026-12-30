"""Run once in a fresh dedicated Colab T4 working directory."""
import os, subprocess, sys
from pathlib import Path
from job import read_rows, require, archive, check_ref

def main():
    os.umask(0o077)
    require(not sys.flags.optimize and not os.getenv("PYTHONOPTIMIZE"),"disable Python -O")
    read_rows("lines.jsonl")
    ref, pack = Path("reference.wav"), Path("voice.zip")
    require(ref.is_file()!=pack.is_file(),"provide exactly one voice input")
    require(not any(Path(p).exists() for p in ("output","result.zip","result.part","packed","deps")),
            "use a fresh working directory")
    if ref.is_file():
        check_ref(ref)
    else:
        archive(pack,Path("voice.sha256").read_text().strip(),Path("packed"))
    env = dict(os.environ,PYTHONPATH=str(Path("deps").resolve()),USE_TF="0",USE_FLAX="0",
               TOKENIZERS_PARALLELISM="false",HF_HUB_DISABLE_TELEMETRY="1",
               HF_HUB_DISABLE_IMPLICIT_TOKEN="1",PYTHONUNBUFFERED="1")
    def run(*args, cpu=False):
        subprocess.run([sys.executable,*args],check=True,
                       env=dict(env,CUDA_VISIBLE_DEVICES="") if cpu else env)
    run("-c","import torch; assert torch.cuda.device_count()==1 and torch.cuda.get_device_name() in ('Tesla T4','NVIDIA T4'), 'T4 required'")
    run("-m","pip","install","-q","--target","deps","--no-deps","--upgrade",
        "qwen-tts==0.1.1","transformers==4.57.3","huggingface_hub==0.36.0",
        "tokenizers==0.22.2","sox==1.5.0","onnxruntime==1.24.4","accelerate==1.12.0")
    run("-c","import qwen_tts, torch, transformers, librosa, safetensors, soundfile; print(torch.__version__,torch.version.cuda,transformers.__version__)")
    if ref.is_file():
        run("han.py",cpu=True)
    run("multi.py")

if __name__=="__main__":
    main()
