"""Execute inside a disposable, dedicated T4 runtime only."""
import os, shutil, subprocess, sys, time
from pathlib import Path

def run(root, lab=False):
    start=time.monotonic()
    def cmd(*args):
        import threading
        with subprocess.Popen([str(x) for x in args],cwd=root,stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT,text=True,errors="replace") as proc:
            timer=threading.Timer(max(1,(1190 if lab else 5400)-(time.monotonic()-start)),proc.kill)
            timer.start()
            try:
                for line in proc.stdout:
                    if "upload_id=" not in line and "https://" not in line:
                        print(line.strip()[:400],flush=True)
                if proc.wait():raise RuntimeError(f"step {Path(args[0]).name} failed ({proc.returncode})")
            finally:
                timer.cancel()
    cmd("nvidia-smi","--query-gpu=name,memory.total","--format=csv")
    py=root/"env/bin/python"
    if not py.exists():
        cmd(sys.executable,"-m","venv","--without-pip","--system-site-packages",root/"env")
    if not shutil.which("sox"):
        cmd("apt-get","-qq","update")
        cmd("apt-get","-qq","install","-y","sox")
    cmd(py,"-m","pip","install","-q","--disable-pip-version-check","qwen-tts==0.1.1",
        "transformers==4.57.3","accelerate==1.12.0","huggingface-hub>=0.34,<1")
    print("environment ready",round(time.monotonic()-start,1),flush=True)
    cmd(py,"-u","tts_batch.py",*(["--lab"] if lab else []))

if __name__=="__main__":
    run(Path("/content"))
