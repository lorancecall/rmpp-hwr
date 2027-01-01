#!/usr/bin/env python3
"""hwr: one command for the personal handwriting model loop.

  hwr install [--model DIR]  install on the tablet (UI add-on, recognizer, model); again after OS updates
  hwr uninstall [--purge]  remove from the tablet
  hwr pull [--delete]      fetch practice notebooks (any folder; sidecars also from the tablet's registry) +
                           corrected conversions -> hwr-data/collected; nothing on the tablet changes unless
                           --delete (corrected conversions removed, fully written notebooks to the trash)
  hwr practice [N] [--text story|talk|notes|FILE.txt]... [--list]
                           new notebook rmpp-practice-N (N lines, default 100) from the texts, onto the tablet;
                           notebooks from your own FILE.txt are for your own model, `contribute` leaves them out
  hwr practice --v2 [N] [--lang ko|en]
                           structured pages (N pages, default 8) for your language + English + digits;
                           notebooks go into the tablet folder "hwr-db/<lang>"
  hwr tidy [--lang ko]     move older practice notebooks (top level or "hwr-db") into "hwr-db/<lang>"
  hwr contribute [--lang ko]  share practice pages with rmpp-hwr-db (data/<lang>/); --lang: only that language.
                           Structured pages, and line notebooks known to hold only the built-in texts; lists every
                           sentence and asks before anything is sent
  hwr upload               copy hwr-data/collected to the training work dir (data/personal)
  hwr train [NAME]         upload, then personal synth -> fine-tune -> export + judge (see train/README.md)
  hwr status               training jobs and the last lines of the newest log
  hwr fetch NAME           download export/NAME/rec.onnx -> hwr-train/out/NAME, then eval it
  hwr run NAME [--clean run|all|none]
                           hands-off `train` + wait + `fetch` (checksums verified) + clean the backend; run it again
                           with the same NAME to resume after an interruption (see train/README.md)
  hwr clean [--run NAME]   delete the whole work dir on the backend (asks first), or only one run's files
  hwr eval [NAME]          error rate (CER) of a model on your eval lines; no NAME = the model on the tablet
  hwr deploy NAME [--as V] install hwr-train/out/NAME on the tablet as the next rmpp-hwr-korean-v0.N
                           (replaces older models of the language; `hwr rollback` goes one step back; versions in hwr-train/out/releases.json)
  hwr rollback             put the previous model back on the tablet
  hwr models               list downloaded models and their eval results
  hwr sync                 copy train/ (jobs, scripts) and the backend settings to the work dir
  hwr setup                one-time setup of the work dir (PaddleOCR, packages, dict)
  hwr dataset PATH NAME    copy a downloaded dataset folder to <work>/data/NAME (e.g. IAM-OnDB -> iamondb)
  hwr job JOB [ARGS] [--res gpu|gpu-short|cpu|cpu-big]
                           run any train/jobs/JOB (e.g. probe.sh, eval.sh export/x/rec.onnx, gen_base.sh)

Settings come from rmpp-hwr/.env (template: .env.example; environment variables win). Training runs on
HWR_BACKEND=local (this computer's GPU) or HWR_BACKEND=slurm (a cluster over ssh, jobs via sbatch).
"""
import argparse
import datetime as dt
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

DEV = Path(__file__).resolve().parents[2]                 # rmpp-dev
HWR = DEV / "rmpp-hwr"
DATA = Path(os.environ.get("HWR_DATA", DEV / "hwr-data"))
COLLECTED = DATA / "collected"
OUT = DEV / "hwr-train" / "out"
COLLECT = HWR / "collect" / "collect.py"
EXE = HWR / "target" / "release" / ("rmpp-hwr.exe" if os.name == "nt" else "rmpp-hwr")
BASE_MODEL = HWR / "model"                                # base rec.onnx + dict.txt
TRAIN = HWR / "train"                                     # jobs/, scripts/, patches/ copied to the work dir


def load_env(path):
    """KEY=VALUE lines; '#' starts a comment (at line start, or after whitespace)."""
    vals = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            vals[k.strip()] = re.split(r"\s+#", v, maxsplit=1)[0].strip()
    return vals


ENV = load_env(HWR / ".env")


def cfg(key, default=""):
    return os.environ.get(key) or ENV.get(key) or default


def need(key):
    v = cfg(key)
    if not v:
        sys.exit(f"{key} is not set: add it to {HWR / '.env'} (see .env.example)")
    return v


SDK = DEV / "sdk"                                         # cross-build kit next to this repo (build.sh's ../sdk)


def host_ort():
    """onnxruntime for the host recognizer (`hwr eval`, `hwr qc`, `hwr fetch`): HWR_ORT, else the copy in the sdk
    for this computer (win-x64, linux-x64, linux-aarch64 or osx 1.31.1), else the library inside an installed
    onnxruntime Python package (its wheels carry it: `pip install onnxruntime==1.31.1`)."""
    if cfg("HWR_ORT"):
        return Path(cfg("HWR_ORT")).expanduser()
    import platform
    arm = platform.machine().lower() in ("aarch64", "arm64")
    if os.name == "nt":
        sdk, pat = SDK / "onnxruntime-win-x64-1.31.1" / "lib" / "onnxruntime.dll", "onnxruntime.dll"
    elif sys.platform == "darwin":
        sdk = SDK / f"onnxruntime-osx-{'arm64' if arm else 'x86_64'}-1.31.1" / "lib" / "libonnxruntime.dylib"
        pat = "libonnxruntime*.dylib"
    else:
        sdk, pat = SDK / f"onnxruntime-linux-{'aarch64' if arm else 'x64'}-1.31.1" / "lib" / "libonnxruntime.so", "libonnxruntime.so*"
    if sdk.exists():
        return sdk
    import importlib.util
    spec = importlib.util.find_spec("onnxruntime")
    if spec and spec.origin:
        found = sorted((Path(spec.origin).parent / "capi").glob(pat))
        if found:
            return found[0]
    return sdk


def recognizer_env():
    """Environment for the host recognizer (EXE); exits with a hint when it or onnxruntime is missing."""
    ort = host_ort()
    if not EXE.exists():
        sys.exit(f"no host recognizer at {EXE}: build it with `cargo build --release` in {HWR}")
    if not ort.exists():
        sys.exit(f"no onnxruntime at {ort}: set HWR_ORT in {HWR / '.env'} to this computer's onnxruntime library "
                 "(1.31.1: onnxruntime.dll, libonnxruntime.so or libonnxruntime.dylib)")
    return {**os.environ, "ORT_DYLIB_PATH": str(ort), "PYTHONIOENCODING": "utf-8"}


TABLET = cfg("RMPP_HOST", "rmpp")
TABLET_CMDS = {"pull", "practice", "tidy", "eval", "deploy", "rollback", "models", "install", "uninstall"}


def pick_tablet():
    """Use RMPP_HOST, or RMPP_HOST_ALT (e.g. a Tailscale ssh alias) when the first one does not answer."""
    global TABLET
    alt = cfg("RMPP_HOST_ALT")
    if not alt or alt == TABLET:
        return
    probe = lambda h: subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=6", h, "true"],
                                     capture_output=True).returncode == 0
    if not probe(TABLET) and probe(alt):
        print(f"{TABLET} does not answer; using {alt}", file=sys.stderr)
        TABLET = alt
DEV_DIR = "/home/root/.local/share/rmpp-hwr"
PRELOAD_DIR = "/usr/lib/rmpp"   # rmpp-preload 0.2+: every rmpp system file lives here (launch, preload.d, <add-on>/)
XOCHITL = "/home/root/.local/share/remarkable/xochitl"
EVAL_DOC = cfg("HWR_EVAL_DOC")                              # its first EVAL_N lines are never trained on
EVAL_N = int(cfg("HWR_EVAL_N", "12"))


def run(cmd, **kw):
    print("+", cmd if isinstance(cmd, str) else " ".join(map(str, cmd)), file=sys.stderr)
    return subprocess.run(cmd, check=True, **kw)


def ssh(host, script, capture=False):
    r = subprocess.run(["ssh", "-o", "ConnectTimeout=20", host, script], check=True,
                       capture_output=capture, text=True, encoding="utf-8")
    return r.stdout if capture else None


def py():
    return sys.executable


def restart_xochitl():
    ssh(TABLET, "systemctl reset-failed xochitl; systemctl restart xochitl; sleep 2; systemctl is-active xochitl")


# ---- tablet data ----
def cmd_pull(a):
    sidecars = []
    for j in sorted(DATA.glob("practice-*.json")):
        if not (COLLECTED / "practice" / j.name).exists():
            sidecars += ["--sidecar", str(j)]
    run([py(), "-I", str(COLLECT), "pull", "--host", cfg("RMPP_IP") or TABLET, "--key", str(Path(cfg("RMPP_KEY", "~/.ssh/id_ed25519_rmpp")).expanduser()),
         "--out", str(COLLECTED), *sidecars, *(["--delete"] if a.delete else [])], env={**os.environ, "PYTHONIOENCODING": "utf-8"})
    tsv = COLLECTED / "dataset.tsv"
    n = sum(1 for _ in tsv.open(encoding="utf-8")) if tsv.exists() else 0
    print(f"{n} labelled lines in {tsv}")


def cmd_practice(a):
    a.count = a.count or (8 if a.v2 else 100)
    env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
    texts = [x for t in (a.text or []) for x in ("--text", t)]
    if a.list:
        run([py(), "-I", str(COLLECT), "texts", *texts], env=env)
        return
    # rmpp-practice-<lines>, then -<lines>-2, -3 ... when that size exists already
    stem, k = f"practice-{a.count}", 1
    while (DATA / f"{stem}.json").exists():
        k += 1
        stem = f"practice-{a.count}-{k}"
    pdf = DATA / f"{stem}.pdf"
    seed = int(dt.datetime.now().timestamp()) % 1_000_000
    if a.v2:   # structured pages: count = number of pages
        stem, k = f"practice-v2-{a.count}p", 1
        while (DATA / f"{stem}.json").exists():
            k += 1
            stem = f"practice-v2-{a.count}p-{k}"
        pdf = DATA / f"{stem}.pdf"
        run([py(), "-I", str(COLLECT), "practice2", "--out", str(pdf), "--pages", str(a.count), "--seed", str(seed),
             "--lang", a.lang or cfg("HWR_LANG", "ko"), *(["--kinds", a.kinds] if a.kinds else [])], env=env)
    else:
        avoid = [x for j in sorted(DATA.glob("practice-*.json")) for x in ("--avoid", str(j))]
        run([py(), "-I", str(COLLECT), "practice", "--out", str(pdf), "--count", str(a.count), "--seed", str(seed),
             *texts, *avoid], env=env)
    if a.no_upload:
        print(f"wrote {pdf} (not uploaded)")
        return
    lang = (a.lang or cfg("HWR_LANG", "ko")) if a.v2 else "ko"      # line notebooks are Korean + English
    stage = Path(tempfile.mkdtemp(prefix=f"{stem}-"))
    folder = tablet_folder(lang, stage)
    run([py(), "-I", str(COLLECT), "make-doc", "--pdf", str(pdf), "--name", f"rmpp-{stem}", "--out", str(stage),
         "--parent", folder], env=env)
    # relative names: scp would read "C:\..." as a host name
    run(["scp", "-q", "-r", *[p.name for p in stage.iterdir()], f"{TABLET}:{XOCHITL}/"], cwd=stage)
    # the sidecar (with doc_id from make-doc) goes to the tablet's registry: the tablet lists the notebook and
    # `hwr pull` on any computer finds its layout
    side = json.loads(pdf.with_suffix(".json").read_text(encoding="utf-8"))
    if side.get("doc_id"):
        ssh(TABLET, f"mkdir -p {DEV_DIR}/practice")
        run(["scp", "-q", pdf.with_suffix(".json").name, f"{TABLET}:{DEV_DIR}/practice/{side['doc_id']}.json"], cwd=DATA)
    restart_xochitl()
    shutil.rmtree(stage, ignore_errors=True)
    print(f"rmpp-{stem} ({a.count} {'pages' if a.v2 else 'lines'}) is on the tablet, in the folder {FOLDER}/{lang}")


FOLDER = "hwr-db"   # tablet folder; practice notebooks in FOLDER/<lang>/ (pull finds them by name, wherever they are)


def find_folder(name, parent=""):
    """Id of the tablet folder (CollectionType) `name` inside `parent` ("" = top level), or None."""
    out = ssh(TABLET, f"cd {XOCHITL} && for f in $(grep -l CollectionType *.metadata 2>/dev/null); do "
                      "echo; echo \"== ${f%.metadata}\"; cat $f; done; true", capture=True)
    for part in re.split(r"^== ", out, flags=re.M)[1:]:
        fid, _, text = part.partition("\n")
        try:
            m = json.loads(text)
        except ValueError:
            continue
        if m.get("type") == "CollectionType" and m.get("visibleName") == name and m.get("parent", "") == parent \
                and not m.get("deleted"):
            return fid.strip()
    return None


def new_folder(stage, name, parent=""):
    """Write the files of a new tablet folder into `stage` (copied to the tablet with the notebook)."""
    fid = str(uuid.uuid4())
    meta = {"deleted": False, "lastModified": str(int(time.time() * 1000)), "metadatamodified": False,
            "modified": False, "parent": parent, "pinned": False, "synced": False, "type": "CollectionType",
            "version": 0, "visibleName": name}
    (stage / f"{fid}.metadata").write_text(json.dumps(meta, indent=4))
    (stage / f"{fid}.content").write_text(json.dumps({"tags": []}, indent=4))
    return fid


def tablet_folder(lang, stage=None):
    """Id of the tablet folder FOLDER/<lang> (practice notebooks and Conversions of one language). Missing folders
    are written into `stage` when given; otherwise None is returned for them."""
    root = find_folder(FOLDER)
    if not root and stage is None:
        return None
    root = root or new_folder(stage, FOLDER)
    sub = find_folder(lang, root)
    if not sub and stage is None:
        return None
    return sub or new_folder(stage, lang, root)


def cmd_tidy(a):
    """Move practice notebooks at the top level or directly in FOLDER into FOLDER/<lang>."""
    lang = a.lang or cfg("HWR_LANG", "ko")
    stage = Path(tempfile.mkdtemp(prefix="hwr-folder-"))
    root = find_folder(FOLDER)
    fid = tablet_folder(lang, stage)
    made = list(stage.iterdir())
    if made:
        run(["scp", "-q", *[p.name for p in made], f"{TABLET}:{XOCHITL}/"], cwd=stage)
    shutil.rmtree(stage, ignore_errors=True)
    parents = [""] + ([root] if root else [])
    moved = ssh(TABLET, f"cd {XOCHITL} && for f in $(grep -l 'visibleName.: .rmpp-practice' *.metadata 2>/dev/null); do "
                        + " ".join(f"grep -q 'parent.: \"{p}\"' $f && sed -i 's/\"parent\": \"{p}\"/\"parent\": \"{fid}\"/' $f && echo $f;"
                                   for p in parents)
                        + " done; true", capture=True).split()
    if moved or made:
        restart_xochitl()
    print(f"{len(moved)} practice notebook(s) moved into {FOLDER}/{lang}")


# ---- training backends: local GPU or Slurm cluster (settings in .env) ----
# Slurm resources per kind of job; the local backend runs everything on HWR_LOCAL_GPU.
RES = {"gpu": ("gpu", 10, "48G", "06:00:00"), "gpu-short": ("gpu", 4, "16G", "00:40:00"),
       "cpu": ("cpu", 8, "16G", "01:00:00"), "cpu-big": ("cpu", 32, "64G", "03:00:00"),
       "tiny": ("cpu", 1, "1G", "00:05:00")}


class Backend:
    def __init__(self):
        self.kind = cfg("HWR_BACKEND", "local")
        if self.kind == "slurm":
            self.host, self.work, self.setup = need("HWR_SLURM_HOST"), need("HWR_SLURM_WORK"), cfg("HWR_SLURM_SETUP")
            if not self.work.startswith("/"):
                sys.exit(f"HWR_SLURM_WORK must be an absolute path on the cluster, not {self.work!r} (Git Bash rewrites "
                         "/paths in environment variables: put it in .env, or set MSYS_NO_PATHCONV=1)")
        elif self.kind == "local":
            self.host, self.work, self.setup = None, need("HWR_LOCAL_WORK"), cfg("HWR_LOCAL_SETUP")
        else:
            sys.exit(f"HWR_BACKEND must be local or slurm, not {self.kind!r}")

    def sh(self, script, capture=False):
        """Run a bash script in the work dir."""
        script = f"cd '{self.work}' && {script}"
        if self.kind == "slurm":
            return ssh(self.host, script, capture=capture)
        r = subprocess.run(["bash", "-c", script], check=True, capture_output=capture, text=True, encoding="utf-8")
        return r.stdout if capture else None

    def site(self):
        """code/site.sh, sourced by jobs/run.sh at the start of every job."""
        lines = ["# written by `hwr sync` from rmpp-hwr/.env", f"export HWR_WORK='{self.work}'"]
        for k in ("HWR_AMP", "HWR_AMP_DTYPE", "HWR_AMP_LEVEL"):
            lines.append(f"export {k}='{cfg(k, {'HWR_AMP': '0', 'HWR_AMP_DTYPE': 'float16', 'HWR_AMP_LEVEL': 'O1'}[k])}'")
        if self.kind == "local":
            lines.append(f"export CUDA_VISIBLE_DEVICES='{cfg('HWR_LOCAL_GPU', '0')}'")
        if self.setup:
            lines.append(self.setup)
        return "\n".join(lines) + "\n"

    def sync(self):
        """train/{jobs,scripts,patches,requirements.txt} + site.sh -> <work>/code"""
        with tempfile.TemporaryDirectory() as t:
            code = Path(t) / "code"
            shutil.copytree(TRAIN, code, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
            (code / "site.sh").write_bytes(self.site().encode("utf-8"))
            for f in code.rglob("*.sh"):   # LF line endings for bash on the other side
                f.write_bytes(f.read_bytes().replace(b"\r\n", b"\n"))
            self.put(Path(t), ["code"], ".", clean="code")
        # the marker that lets `hwr clean` delete this folder (it refuses folders without it)
        self.sh(f"test -f {MARK} || echo 'work dir of rmpp-hwr tools/hwr.py; `hwr clean` may delete this folder' > {MARK}")
        print(f"synced train/ to {self.kind}:{self.work}/code")

    def raw(self, script, capture=False):
        """Run a bash script on the backend without changing into the work dir."""
        if self.kind == "slurm":
            return ssh(self.host, script, capture=capture)
        r = subprocess.run(["bash", "-c", script], check=True, capture_output=capture, text=True, encoding="utf-8")
        return r.stdout if capture else None

    def put(self, src, names, dst_rel, clean=None):
        """Copy names from local dir src into <work>/dst_rel (clean = subdir to delete first)."""
        if self.kind == "slurm":
            tar = subprocess.Popen(["tar", "-C", str(src), "-cf", "-", *names], stdout=subprocess.PIPE)
            pre = f"rm -rf '{self.work}/{clean}'; " if clean else ""
            subprocess.run(["ssh", self.host, f"{pre}mkdir -p '{self.work}/{dst_rel}' && tar -C '{self.work}/{dst_rel}' -xf -"],
                           stdin=tar.stdout, check=True)
            tar.wait()
        else:
            dst = Path(self.work) / dst_rel
            if clean:
                shutil.rmtree(Path(self.work) / clean, ignore_errors=True)
            dst.mkdir(parents=True, exist_ok=True)
            for n in names:
                s = Path(src) / n
                if s.is_dir():
                    shutil.copytree(s, dst / n, dirs_exist_ok=True)
                else:
                    shutil.copy2(s, dst / n)

    def get(self, rel, local_path):
        if self.kind == "slurm":
            run(["scp", "-q", f"{self.host}:{self.work}/{rel}", str(local_path)])
        else:
            shutil.copy2(Path(self.work) / rel, local_path)

    def submit(self, name, steps, env=None, on_job=None):
        """steps = [(job, [args], res)], run in order; each starts only if the previous one succeeded.
        env: extra variables for every step, e.g. {"EPOCHS": "4"} (read by the job scripts).
        on_job(job name, id): called after each sbatch (Slurm). Returns [(job name, id)] ([] for local)."""
        pre = " ".join(f"{k}={v}" for k, v in (env or {}).items())
        pre = f"env {pre} " if pre else ""
        jobs = []
        if self.kind == "slurm":
            prev = None
            for job, args, res in steps:
                kind, cpus, mem, time = RES[res]
                part = need(f"HWR_SLURM_{kind.upper()}_PARTITION")
                opts = ["-p", part, "-c", str(cpus), f"--mem={mem}", "-t", time]
                if cfg(f"HWR_SLURM_{kind.upper()}_QOS"):
                    opts += ["--qos", cfg(f"HWR_SLURM_{kind.upper()}_QOS")]
                if kind == "gpu":
                    opts += [f"--gres={cfg('HWR_SLURM_GPU_GRES', 'gpu:1')}"]
                if cfg("HWR_SLURM_ACCOUNT"):
                    opts += ["-A", cfg("HWR_SLURM_ACCOUNT")]
                if prev:
                    opts += [f"--dependency=afterok:{prev}"]
                jn = f"hwr-{name}-{Path(job).stem}"
                wrap = pre + " ".join(["bash", "code/jobs/run.sh", job, *args])
                prev = self.sh(f"mkdir -p logs && sbatch --parsable -J {jn} -o logs/{jn}-%j.out {' '.join(opts)} "
                               f"--wrap '{wrap}'", capture=True).strip().split(";")[0]
                print(f"submitted {jn}: job {prev}")
                jobs.append((jn, prev))
                if on_job:
                    on_job(jn, prev)
        else:
            cmds = [f"{pre}bash code/jobs/run.sh {job} {' '.join(args)} > logs/hwr-{name}-{Path(job).stem}.log 2>&1"
                    for job, args, _ in steps]
            script = (f"cd '{self.work}' && mkdir -p logs && echo running > logs/hwr-{name}.state && "
                      f"( {' && '.join(cmds)} ) && echo done > logs/hwr-{name}.state || echo failed > logs/hwr-{name}.state")
            flags = {"creationflags": 0x00000008 | 0x00000200} if os.name == "nt" else {"start_new_session": True}
            subprocess.Popen(["bash", "-c", script], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, **flags)
            print(f"started hwr-{name} locally in the background ({len(steps)} step(s)); logs in {self.work}/logs")
        return jobs

    def status(self, lines):
        q = ("squeue -u $USER -h -o '%i %j %T %M/%l' | grep ' hwr-' || echo 'no hwr jobs queued'; "
             if self.kind == "slurm" else
             "for f in logs/hwr-*.state; do [ -e \"$f\" ] && echo \"$(basename $f .state): $(cat $f)\"; done; ")
        return self.sh(q + f"f=$(ls -t logs/*.out logs/*.log 2>/dev/null | head -n 1); [ -n \"$f\" ] && echo \"== $f\" && tail -n {lines} $f; "
                       "ls -t export 2>/dev/null | head -n 5; test -f best.txt && echo best: $(cat best.txt) $(cat best_cer.txt 2>/dev/null); true",
                       capture=True)


def cmd_sync(a):
    Backend().sync()


def cmd_setup(a):
    b = Backend()
    b.sync()
    b.submit("setup", [("setup.sh", [], "gpu-short")])


def cmd_job(a):
    b = Backend()
    b.sync()
    b.submit(a.name or Path(a.job).stem, [(a.job, a.args, a.res)])


def excluded():
    """hwr-data/collected/exclude.txt: sample paths (as in dataset.tsv) never used for training or sharing,
    for lines whose writing does not match the label (e.g. other writing in the band). '#' = comment."""
    f = COLLECTED / "exclude.txt"
    if not f.exists():
        return set()
    return {l.split("#")[0].strip() for l in f.read_text(encoding="utf-8").splitlines() if l.split("#")[0].strip()}


def cmd_upload(a):
    if not (COLLECTED / "dataset.tsv").exists():
        sys.exit("nothing collected yet: run `hwr pull` first")
    # eval.txt: the held-out lines (first HWR_EVAL_N of HWR_EVAL_DOC); gen.py never trains on them
    rows = [l.split("\t")[0] for l in (COLLECTED / "dataset.tsv").read_text(encoding="utf-8").splitlines() if "\t" in l]
    held = [p for p in rows if EVAL_DOC and f"/{EVAL_DOC}/" in p and Path(p).stem.isdigit() and int(Path(p).stem) < EVAL_N]
    if not held:
        sys.exit("no eval lines found: set HWR_EVAL_DOC in .env (the practice notebook kept for evaluation)")
    (COLLECTED / "eval.txt").write_text("\n".join(held) + "\n", encoding="utf-8")
    b = Backend()
    skip = excluded()
    with tempfile.TemporaryDirectory() as t:   # dataset.tsv without the lines listed in exclude.txt
        keep = [l for l in (COLLECTED / "dataset.tsv").read_text(encoding="utf-8").splitlines()
                if "\t" in l and l.split("\t")[0] not in skip]
        (Path(t) / "dataset.tsv").write_text("\n".join(keep) + "\n", encoding="utf-8", newline="\n")
        b.put(Path(t), ["dataset.tsv"], "data/personal")
    if skip:
        print(f"left out {len(skip)} line(s) listed in {COLLECTED / 'exclude.txt'}")
    b.put(COLLECTED, ["eval.txt", "samples"], "data/personal")
    print(b.sh("wc -l < data/personal/dataset.tsv", capture=True).strip(), "lines in data/personal")


def cmd_dataset(a):
    """Copy a downloaded dataset folder (e.g. IAM-OnDB with lineStrokes/ and ascii/) to <work>/data/NAME."""
    src = Path(a.path).resolve()
    if not src.is_dir():
        sys.exit(f"{src} is not a folder")
    b = Backend()
    b.put(src.parent, [src.name], "data")
    if src.name != a.name:
        b.sh(f"rm -rf data/{a.name} && mv data/{src.name} data/{a.name}")
    print(b.sh(f"du -sh data/{a.name}", capture=True).strip())


def cmd_train(a):
    name = a.name or "my-" + dt.datetime.now().strftime("%Y%m%d-%H%M")
    b = Backend()
    cmd_upload(a)
    b.sync()
    env = {k: v for k, v in (("EPOCHS", a.epochs), ("LR", a.lr), ("FROM", a.from_)) if v}
    b.submit(name, [("gen_personal.sh", [name], "cpu"), ("train.sh", [name], "gpu"), ("export.sh", [name], "gpu-short")], env)
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "last-train.txt").write_text(name + "\n", encoding="utf-8")
    print(f"started {name}; check with `hwr status`, then `hwr fetch {name}`")


def cmd_status(a):
    print(Backend().status(a.lines))


def cmd_fetch(a):
    dst = OUT / a.name
    dst.mkdir(parents=True, exist_ok=True)
    Backend().get(f"export/{a.name}/rec.onnx", dst / "rec.onnx")
    shutil.copy(BASE_MODEL / "dict.txt", dst / "dict.txt")
    print(f"downloaded {dst / 'rec.onnx'}")
    cmd_eval(argparse.Namespace(name=a.name))


# ---- hands-off training: upload -> submit -> wait -> fetch + verify -> clean (`hwr run`, `hwr clean`) ----
MARK = ".hwr-work"                        # written by `hwr sync`; `hwr clean` refuses a work dir without it
RUNS = OUT / "runs"                       # one state file per `hwr run` (resumes after a restart)
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
EXPORT_FILES = ["rec.onnx", "dict.txt", "summary.txt", "personal_cer.txt", "DONE"]
LIVE = {"PENDING", "RUNNING", "CONFIGURING", "COMPLETING", "REQUEUED", "REQUEUE_HOLD", "REQUEUE_FED", "RESIZING",
        "SUSPENDED", "STAGE_OUT", "SIGNALING", "UNKNOWN"}


def log(msg):
    print(f"[{dt.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}", flush=True)


def q(s):
    import shlex
    return shlex.quote(str(s))


def run_steps(name, selftest):
    if selftest:   # pipeline check: two chained CPU steps of a few seconds, no data, no Python env
        return [("selftest.sh", [name, "1"], "tiny"), ("selftest.sh", [name, "2"], "tiny")]
    return [("gen_personal.sh", [name], "cpu"), ("train.sh", [name], "gpu"), ("export.sh", [name], "gpu-short")]


def work_guard(b):
    """Checks before anything in the work dir is deleted. Returns its real path, or None when it does not exist.
    Exits on: an empty or relative path, '..', '/', the home dir or one of its parents, a path with fewer than two
    levels, or a folder without the marker that `hwr sync` writes."""
    w = (b.work or "").strip()
    if not w:
        sys.exit("refusing to delete: the work dir is not set")
    absolute = w.startswith("/") or (b.kind == "local" and re.match(r"^[A-Za-z]:[/\\]", w))
    if not absolute or ".." in re.split(r"[/\\]", w):
        sys.exit(f"refusing to delete: the work dir {w!r} is not a plain absolute path")
    out = b.raw(f"w={q(w)}; [ -d \"$w\" ] || {{ echo MISSING; exit 0; }}; "
                "echo \"REAL $(cd \"$w\" && pwd -P)\"; echo \"HOME $(cd ~ && pwd -P)\"; "
                f"[ -f \"$w/{MARK}\" ] && echo MARK; true", capture=True)
    if "MISSING" in out.split():
        return None
    info = {l.split(" ", 1)[0]: l.split(" ", 1)[1] if " " in l else "" for l in out.splitlines() if l.strip()}
    real, home = info.get("REAL", "").rstrip("/"), info.get("HOME", "").rstrip("/")
    if not real or not home or real == home or home.startswith(real + "/") or len([p for p in real.split("/") if p]) < 2:
        sys.exit(f"refusing to delete {w} ({real}): it is the root, one level below it, or the home dir or one of its parents")
    if "MARK" not in info:
        sys.exit(f"refusing to delete {w}: no {MARK} marker there (only folders `hwr sync` has used are deleted)")
    return real


def busy_jobs(b, pattern):
    """Ids of the user's queued/running Slurm jobs whose name matches the shell pattern (e.g. hwr-*)."""
    if b.kind != "slurm":
        return []
    out = b.raw("squeue -u $USER -h -o '%i %j'", capture=True)
    import fnmatch
    return [l.split()[0] for l in out.splitlines() if len(l.split()) == 2 and fnmatch.fnmatch(l.split()[1], pattern)]


def clean_all(b, yes=False):
    """Delete the whole work dir (everything hwr put there, including a Python env inside it)."""
    real = work_guard(b)
    if real is None:
        print(f"nothing to delete: {b.kind}:{b.work} does not exist")
        return
    if busy_jobs(b, "hwr-*"):
        sys.exit("refusing to delete the work dir while hwr jobs are queued or running (hwr status)")
    w = b.work
    size = b.raw(f"timeout 300 du -sh {q(w)} 2>/dev/null | cut -f1; true", capture=True).strip() or "?"
    top = b.raw(f"ls -A {q(w)}", capture=True).split()
    print(f"will delete {b.kind}:{w} ({real}, {size}) with everything in it:\n  " + " ".join(top))
    if not yes:
        if not sys.stdin.isatty():
            sys.exit("not deleted: confirm with --yes when there is no terminal")
        try:
            answer = input(f"type the folder name ({Path(w).name}) to delete it: ").strip()
        except EOFError:
            answer = ""
        if answer != Path(w).name:
            sys.exit("not deleted")
    b.raw(f"rm -rf -- {q(w)}")
    if b.raw(f"test -e {q(w)} && echo left || true", capture=True).strip():
        sys.exit(f"{w} is still there (permissions?): check it by hand")
    log(f"deleted {b.kind}:{w}")


def clean_run(b, name):
    """Delete what one run left in the work dir: its export, logs, config and training lists, the uploaded personal
    data (data/personal and the personal validation lines made from it) and code/. Its checkpoints go too, except
    the weights export.sh promoted to best.txt (the next `hwr train` starts from them)."""
    if not NAME_RE.match(name):
        sys.exit(f"bad run name {name!r}")
    real = work_guard(b)
    if real is None:
        print(f"nothing to delete: {b.kind}:{b.work} does not exist")
        return
    if busy_jobs(b, f"hwr-{name}-*"):
        sys.exit(f"refusing to clean {name} while its jobs are queued or running")
    paths = [f"export/{name}", f"cfg_{name}.yml", f"data/train/pers_{name}", f"data/train/pers_{name}.list",
             f"data/train/replay_{name}.list", f"data/train/list_{name}.txt", "data/personal",
             "data/val/personal_val", "data/val/personal_val_5.txt", "code", f"logs/hwr-{name}.state"]
    def script(delete):
        each = 'rm -rf -- "$p"' if delete else 'echo "$p"'
        promoted = ('find "$ck" -mindepth 1 -maxdepth 1 ! -name latest.pdparams ! -name latest.states -exec rm -rf -- {} +'
                    if delete else 'echo "$ck (all but latest.pdparams/.states: best.txt points there)"')
        whole = 'rm -rf -- "$ck"' if delete else 'echo "$ck"'
        return (f"cd -- {q(b.work)} || exit 1\n"
                f"best=$(cat best.txt 2>/dev/null || true); ck=ckpt/{name}\n"
                f"for p in {' '.join(q(p) for p in paths)} logs/hwr-{name}-*; do [ -e \"$p\" ] && {each}; done\n"
                f"if [ -d \"$ck\" ]; then case \"$best\" in */ckpt/{name}/latest) {promoted};; *) {whole};; esac; fi\n"
                "true\n")
    listed = b.raw(script(False), capture=True).strip()
    if not listed:
        log(f"nothing of {name} left in {b.kind}:{b.work}")
        return
    log(f"deleting from {b.kind}:{b.work}:\n  " + listed.replace("\n", "\n  "))
    b.raw(script(True))
    log(f"cleaned {name}")


def cmd_clean(a):
    b = Backend()
    if a.run:
        clean_run(b, a.run)
    else:
        clean_all(b, a.yes)


def job_states(b, jobs):
    """{job id: (state, reason)} of submitted Slurm jobs; raises on ssh failure."""
    ids = ",".join(j for _, j in jobs)
    r = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=30", "-o", "ServerAliveInterval=30",
                        b.host, f"sacct -X -n -P -j {ids} -o JobID,State 2>/dev/null; echo ---; "
                                f"squeue -h -j {ids} -o '%i|%T|%r' 2>/dev/null; true"],
                       capture_output=True, text=True, encoding="utf-8", timeout=300)
    if r.returncode != 0 or "---" not in r.stdout:
        raise OSError(f"ssh exit {r.returncode}: {r.stderr.strip()[-200:]}")
    acct, queue = r.stdout.split("---", 1)
    st = {j: ("UNKNOWN", "") for _, j in jobs}
    for l in acct.splitlines():
        p = l.strip().split("|")
        if len(p) >= 2 and p[0] in st:
            st[p[0]] = (p[1].split()[0] if p[1].split() else "UNKNOWN", "")
    for l in queue.splitlines():
        p = l.strip().split("|")
        if len(p) >= 3 and p[0] in st:
            st[p[0]] = (p[1], p[2])
    return st


def wait_jobs(b, st, interval):
    """Poll until every step finished. True = all completed; False = a step failed (the rest is cancelled).
    ssh failures are retried with a growing pause (up to 30 min), so a network hiccup only delays the run."""
    if b.kind == "local":
        while True:
            s = b.sh(f"cat logs/hwr-{st['name']}.state 2>/dev/null || echo running", capture=True).strip()
            if s in ("done", "failed"):
                log(f"{st['name']}: {s}")
                return s == "done"
            time.sleep(interval)
    jobs, last, fails, unseen = st["jobs"], None, 0, 0
    while True:
        try:
            states = job_states(b, jobs)
            fails = 0
            unseen = unseen + 1 if any(states[j][0] == "UNKNOWN" for _, j in jobs) else 0
            if unseen > 30:   # neither sacct nor squeue knows a job for 30 polls in a row
                log("a job is unknown to sacct and squeue; treating the run as failed")
                return False
        except (OSError, subprocess.TimeoutExpired) as e:
            fails += 1
            pause = min(interval * fails, 1800)
            log(f"cannot reach {b.host} ({e}); trying again in {pause} s")
            time.sleep(pause)
            continue
        line = ", ".join(f"{jn.rsplit('-', 1)[-1]} {states[j][0]}" + (f" ({states[j][1]})" if states[j][1] not in ("", "None") else "")
                         for jn, j in jobs)
        if line != last:
            log(line)
            last = line
        bad = [j for _, j in jobs if states[j][0] not in LIVE and states[j][0] != "COMPLETED"
               or states[j][1].startswith("DependencyNeverSatisfied")]
        if bad:
            rest = [j for _, j in jobs if states[j][0] in LIVE]
            if rest:
                log(f"a step failed; cancelling {' '.join(rest)}")
                try:
                    ssh(b.host, f"scancel {' '.join(rest)}")
                except subprocess.CalledProcessError as e:
                    log(f"scancel failed ({e}); cancel by hand: scancel {' '.join(rest)}")
            return False
        if all(states[j][0] == "COMPLETED" for _, j in jobs):
            return True
        time.sleep(interval)


def sha256(path):
    import hashlib
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def fetch_verified(b, rels, dst):
    """Copy work-dir files (relative paths) into dst/<basename> and check each against the backend's size and
    sha256. Returns the list of local files; exits if one does not match (nothing is deleted then)."""
    if not rels:
        return []
    man = b.sh("for f in " + " ".join(q(r) for r in rels) + "; do [ -f \"$f\" ] && "
               "printf '%s %s %s\\n' \"$(wc -c < \"$f\" | tr -d ' ')\" \"$(sha256sum < \"$f\" | cut -d' ' -f1)\" \"$f\"; done; true",
               capture=True)
    want = {l.split(" ", 2)[2]: (int(l.split(" ", 2)[0]), l.split(" ", 2)[1]) for l in man.splitlines() if l.count(" ") >= 2}
    missing = [r for r in rels if r not in want]
    if missing:
        sys.exit(f"not on the backend: {', '.join(missing)}; nothing was deleted")
    dst.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as t:
        if b.kind == "slurm":   # one tar stream over ssh; extracted with Python (no scp path quirks on Windows)
            import tarfile
            p = subprocess.Popen(["ssh", "-o", "ConnectTimeout=30", b.host,
                                  f"cd {q(b.work)} && tar -cf - " + " ".join(q(r) for r in rels)], stdout=subprocess.PIPE)
            with tarfile.open(fileobj=p.stdout, mode="r|") as tf:
                tf.extractall(t, filter="data")
            if p.wait() != 0:
                sys.exit("download failed; nothing was deleted (run the same command again)")
        else:
            for r in rels:
                (Path(t) / r).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(Path(b.work) / r, Path(t) / r)
        got = []
        for r in rels:
            f = Path(t) / r
            size, digest = want[r]
            if not f.is_file() or f.stat().st_size != size or sha256(f) != digest:
                sys.exit(f"{r}: the downloaded copy does not match the backend's (size/sha256); nothing was deleted")
            out = dst / Path(r).name
            shutil.copy2(f, out)
            if out.stat().st_size != size or sha256(out) != digest:
                sys.exit(f"{out}: copy does not match; nothing was deleted")
            got.append(out)
    log(f"fetched and verified {len(got)} file(s) (size + sha256) -> {dst}")
    return got


def save_run(st):
    RUNS.mkdir(parents=True, exist_ok=True)
    f = RUNS / f"{st['name']}.json"
    tmp = f.with_suffix(".tmp")
    tmp.write_text(json.dumps(st, indent=1) + "\n", encoding="utf-8")
    os.replace(tmp, f)


def preflight(b):
    """A training run needs a set-up work dir (`hwr setup`, `hwr job gen_base.sh`)."""
    need_paths = ["PaddleOCR/tools/train.py", "data/dict.txt", "data/train/train_list.txt"]
    out = b.raw(f"cd {q(b.work)} 2>/dev/null || {{ echo NOWORK; exit 0; }}; for p in {' '.join(need_paths)}; do "
                "[ -e \"$p\" ] || echo \"missing $p\"; done; "
                "[ -e \"$(cat best.txt 2>/dev/null || echo pretrained/korean).pdparams\" ] || "
                "[ -e pretrained/korean.pdparams ] || echo 'missing pretrained/korean.pdparams'; true", capture=True)
    if out.strip():
        sys.exit(f"the work dir {b.kind}:{b.work} is not ready for training:\n  "
                 + ("it does not exist" if "NOWORK" in out else out.strip().replace("\n", "\n  "))
                 + "\nset it up first: hwr setup, hwr job gen_base.sh --res cpu-big (train/README.md)")


def cmd_run(a):
    """upload + sync -> submit -> wait -> fetch + verify -> clean. Safe to run again with the same NAME after an
    interruption (closed terminal, reboot, network): it continues where it stopped."""
    name = a.name
    if not NAME_RE.match(name) or name == "runs":
        sys.exit(f"bad run name {name!r}: letters, digits, '.', '_', '-'")
    b = Backend()
    path = RUNS / f"{name}.json"
    st = json.loads(path.read_text(encoding="utf-8")) if path.exists() else None
    if st:
        if (st["kind"], st["host"], st["work"]) != (b.kind, b.host, b.work):
            sys.exit(f"{name} was started on {st['kind']}:{st['work']}, not {b.kind}:{b.work}; "
                     f"use another name or restore that setting ({path})")
        if st["phase"] == "done":
            print(f"{name} is finished ({st.get('result')}); results in {st.get('out')}; state {path}")
            return
        log(f"resuming {name} (phase {st['phase']})")
    else:
        if (OUT / name).exists() and not a.selftest:
            sys.exit(f"{OUT / name} exists already: pick another name")
        st = {"name": name, "kind": b.kind, "host": b.host, "work": b.work, "selftest": a.selftest,
              "env": {k: v for k, v in (("EPOCHS", a.epochs), ("LR", a.lr), ("FROM", a.from_)) if v},
              "phase": "new", "jobs": [], "started": dt.datetime.now().isoformat(timespec="seconds")}
        if a.selftest_fail:
            st["env"]["FAIL"] = "1"
    if a.clean or "clean" not in st:
        st["clean"] = a.clean or cfg("HWR_RUN_CLEAN", "run")
    if st["clean"] not in ("run", "all", "none"):
        sys.exit(f"HWR_RUN_CLEAN / --clean must be run, all or none, not {st['clean']!r}")
    st["out"] = str(RUNS / f"{name}-selftest" if st["selftest"] else OUT / name)
    save_run(st)
    if st["selftest"]:
        b.setup = ""        # selftest.sh needs no Python env
    if st["phase"] in ("new", "submitting"):
        if st["jobs"] and b.kind == "slurm":   # an interrupted submit: drop the partial chain, then submit again
            log(f"cancelling the partly submitted jobs {' '.join(j for _, j in st['jobs'])}")
            ssh(b.host, f"scancel {' '.join(j for _, j in st['jobs'])}; true")
        st["jobs"] = []
        if not st["selftest"]:
            preflight(b)
            cmd_upload(a)
        b.sync()
        st["phase"] = "submitting"
        save_run(st)

        def on_job(jn, jid):
            st["jobs"].append([jn, jid])
            save_run(st)
        b.submit(name, run_steps(name, st["selftest"]), st["env"], on_job)
        st["phase"] = "submitted"
        save_run(st)
        log(f"submitted {name}; waiting (every {a.interval} s). Interrupt any time: `hwr run {name}` continues")
    if st["phase"] == "submitted":
        st["result"] = "ok" if wait_jobs(b, st, a.interval) else "failed"
        st["phase"] = "finished"
        save_run(st)
    out = Path(st["out"])
    if st["phase"] == "finished":
        logs = [l for l in b.sh(f"ls logs/hwr-{name}-* 2>/dev/null; true", capture=True).split() if l]
        files = []
        if st["result"] == "ok":
            have = b.sh("for f in " + " ".join(EXPORT_FILES) + f"; do [ -f export/{name}/$f ] && echo $f; done; true",
                        capture=True).split()
            if "rec.onnx" not in have or "DONE" not in have:
                log(f"export/{name} has no rec.onnx or DONE: treating the run as failed")
                st["result"] = "failed"
            else:
                files = [f"export/{name}/{f}" for f in have]
        fetch_verified(b, files, out)
        fetch_verified(b, logs, out / "logs")
        if st["result"] == "ok" and (out / "rec.onnx").stat().st_size == 0:
            sys.exit(f"{out / 'rec.onnx'} is empty; nothing was deleted")
        st["phase"] = "fetched"
        save_run(st)
    if st["phase"] == "fetched":
        if st["clean"] == "all":
            clean_all(b, yes=True)
        elif st["clean"] == "run":
            clean_run(b, name)
        else:
            log("cleaning skipped (--clean none)")
        st["phase"] = "cleaned"
        save_run(st)
    if st["phase"] == "cleaned":
        if st["result"] == "ok" and not st["selftest"]:
            try:
                cmd_eval(argparse.Namespace(name=name))
            except SystemExit as e:
                log(f"eval skipped ({e}); run `hwr eval {name}` where the recognizer is built")
        st["phase"] = "done"
        st["finished"] = dt.datetime.now().isoformat(timespec="seconds")
        save_run(st)
    log(f"{name}: {st['result']}; results and logs in {out}")
    if st["result"] != "ok":
        sys.exit(1)


# ---- evaluation ----
def lev(x, y):
    d = list(range(len(y) + 1))
    for i, cx in enumerate(x, 1):
        p, d[0] = d[0], i
        for j, cy in enumerate(y, 1):
            p, d[j] = d[j], min(d[j] + 1, d[j - 1] + 1, p + (cx != cy))
    return d[-1]


def eval_dir(model_dir):
    rows = [l.rstrip("\n").split("\t") for l in (COLLECTED / "dataset.tsv").open(encoding="utf-8") if "\t" in l]
    evals = [r for r in rows if f"/{EVAL_DOC}/" in r[0] and int(Path(r[0]).stem) < EVAL_N]
    if not evals:
        sys.exit("eval lines not found in hwr-data/collected (run `hwr pull`)")
    env = recognizer_env()
    res = subprocess.run([str(EXE), str(model_dir), *[str(COLLECTED / r[0]) for r in rows]],
                         capture_output=True, text=True, encoding="utf-8", env=env, check=True).stdout
    hyp = {}
    for line in res.splitlines():
        m = re.match(r"(.*\.png): (.*?)  \(conf", line)
        if m: hyp[Path(m.group(1)).resolve()] = m.group(2)

    def cer(rs):
        e = n = 0
        for path, gt in rs:
            h = hyp.get((COLLECTED / path).resolve(), "")
            e += lev(gt, h); n += len(gt)
        return e / max(n, 1)
    return cer(evals), cer(rows), len(rows), [(gt, hyp.get((COLLECTED / p).resolve(), "")) for p, gt in evals[:3]]


def cmd_qc(a):
    """Per-line checks of hwr-data/collected before training; writes qc.tsv and lists lines to look at.
    Labels come from the practice prompt (or the corrected text), so a line written differently from its prompt
    (skipped word, typo, extra text) gets a wrong label: those show up as a high base-model CER or an unusual
    width per character."""
    from PIL import Image
    rows = [l.rstrip("\n").split("\t") for l in (COLLECTED / "dataset.tsv").open(encoding="utf-8") if "\t" in l]
    env = recognizer_env()
    res = subprocess.run([str(EXE), str(BASE_MODEL), *[str(COLLECTED / r[0]) for r in rows]],
                         capture_output=True, text=True, encoding="utf-8", env=env, check=True).stdout
    hyp = {}
    for line in res.splitlines():
        m = re.match(r"(.*\.png): (.*?)  \(conf ([0-9.]+)", line)
        if m: hyp[Path(m.group(1)).resolve()] = (m.group(2), float(m.group(3)))
    info = []
    for p, t in rows:
        w, h = Image.open(COLLECTED / p).size
        hy, conf = hyp.get((COLLECTED / p).resolve(), ("", 0.0))
        # expected width in "Hangul syllable units": Latin letters, digits and punctuation are narrower
        n = sum(1.0 if "가" <= c <= "힣" else 0.4 if c == " " else 0.6 for c in t)
        info.append(dict(path=p, text=t, hyp=hy, conf=conf, cer=lev(t, hy) / max(len(t), 1), chars=len(t),
                         w48=w * 48 / h, ppc=(w * 48 / h) / max(n, 1)))
    med = sorted(i["ppc"] for i in info)[len(info) // 2]
    skip = excluded()
    grid_dirs = {f.parent.name for f in COLLECTED.glob("samples/practice_*/strokes.json")
                 if '"rmpp-hwr/practice@2"' in f.read_text(encoding="utf-8")[:4000]}
    for i in info:
        f = []
        if i["chars"] > 40: f.append("too-long(>40 chars: dropped by training)")
        if i["cer"] > a.cer: f.append(f"base-CER {i['cer']:.2f} (check label)")
        if i["ppc"] < med * 0.55: f.append("narrow (missing writing?)")
        if i["ppc"] > med * 1.8 and i["path"].split("/")[1] not in grid_dirs:   # v2 cells space letters out
            f.append("wide (extra writing?)")
        if i["path"] in skip: f.append("excluded (exclude.txt)")
        if i["w48"] > 1920: f.append("wider than 1920 px at height 48")
        i["flags"] = "; ".join(f)
    out = COLLECTED / "qc.tsv"
    with out.open("w", encoding="utf-8") as fh:
        fh.write("path\tchars\tbase_cer\tconf\tpx_per_char\tflags\ttext\tbase_output\n")
        for i in info:
            fh.write(f"{i['path']}\t{i['chars']}\t{i['cer']:.3f}\t{i['conf']:.2f}\t{i['ppc']:.1f}\t{i['flags']}\t{i['text']}\t{i['hyp']}\n")
    bad = [i for i in info if i["flags"]]
    print(f"{len(info)} lines, median {med:.1f} px/char at height 48; {len(bad)} flagged -> {out}")
    for i in sorted(bad, key=lambda i: -i["cer"]):
        print(f"  {i['path']}\n    label: {i['text']}\n    base:  {i['hyp']}\n    {i['flags']}")


# ---- open dataset (rmpp-hwr-db) ----
DB_FORMAT = "rmpp-hwr-db/page@1"
OLD_MIX = ["ko", "en", "digits"]


def writer_info(consent=None):
    """hwr-data/writer.json: a random writer id made once on this PC, plus the consent issue number."""
    import uuid
    f = DATA / "writer.json"
    w = json.loads(f.read_text(encoding="utf-8")) if f.exists() else {"writer": str(uuid.uuid4())}
    if consent:
        w["consent_issue"] = int(consent)
    DATA.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps(w, indent=1), encoding="utf-8")
    return w


def anonymize(strokes_json, writer):
    """One local strokes.json (practice v2) -> list of rmpp-hwr-db page records. Only the template, the pen data
    and the stroke assignment are kept: no document ids, names, file paths or times."""
    import hashlib
    src = json.loads(strokes_json.read_text(encoding="utf-8"))
    doc = strokes_json.parent.name                       # local folder name; only used inside the hash
    session = hashlib.sha256(f"{writer}:{doc}".encode()).hexdigest()[:16]
    t = src["template"]
    tmpl = {k: t[k] for k in ("format", "page_px", "dpi", "seed", "page_kinds")}
    tmpl["languages"] = t.get("languages") or OLD_MIX      # notebooks made before language mixes: Korean
    out = []
    # same patterns as rmpp-hwr-db/scripts/validate.py: practice prompts that merely look like contact data
    # (random phone numbers, e-mail-like words) are left out rather than rejected by the dataset CI
    private = [re.compile(p) for p in (r"[\w.+-]+@[\w-]+\.[\w.]+", r"https?://", r"www\.",
                                       r"\b01[016789]-?\d{3,4}-?\d{4}\b", r"\b\d{6}-?[1-4]\d{6}\b")]
    for p in sorted(src["pages"], key=int):
        pi = int(p)
        skip = {int(Path(p).stem) for p in excluded() if p.startswith(f"samples/{doc}/") and Path(p).stem.isdigit()}
        items = [i for i in t["items"] if i["page"] == pi and i["id"] not in skip
                 and not any(x.search(i["text"]) for x in private)]
        ids = {i["id"] for i in items}
        assign = [a for a in src["assign"] if a["id"] in ids]
        # Only strokes that belong to a shared item: no stray writing outside the bands/cells (notes, tests,
        # ink inserted by tools), and nothing from left-out items. Indices are renumbered.
        used = sorted({i for a in assign for i in a["strokes"]})
        new = {old: k for k, old in enumerate(used)}
        assign = [{**a, "strokes": [new[i] for i in a["strokes"]],
                   **({"cells": [[new[i] for i in c] for c in a["cells"]]} if "cells" in a else {})} for a in assign]
        page_strokes = src["pages"][p]
        out.append((session, pi, {
            "format": DB_FORMAT, "writer": writer, "session": session, "page": pi,
            "template": {**tmpl, "page_kind": t["page_kinds"][pi]},
            "items": items, "assign": assign,
            "strokes": [{"tool": page_strokes[i]["tool"],
                         "points": [[round(v, 1) for v in pt] for pt in page_strokes[i]["points"]]} for i in used],
        }))
    return out


def shareable(template):
    """Only printed sentences go into the dataset: structured pages (built from the bundled texts), and line
    notebooks whose sidecar says they hold no text of the writer's own. Notebooks without that mark (made before
    it existed) may hold anything, so they are left out."""
    return template.get("format") == "rmpp-hwr/practice@2" or template.get("own_text") is False


def cmd_contribute(a):
    """Share practice pages with the open dataset: anonymize, show them and ask, commit to a branch of a fork,
    open a PR."""
    repo = cfg("HWR_DB_REPO", "lorancecall/rmpp-hwr-db")
    w = writer_info(a.consent)
    if not w.get("consent_issue"):
        sys.exit(f"First join (consent form): https://github.com/{repo}/issues/new?template=join.yml\n"
                 f"then run: hwr contribute --consent <issue number>")
    files = sorted(COLLECTED.glob("samples/practice_*/strokes.json"))
    tmpl = {f: json.loads(f.read_text(encoding="utf-8"))["template"] for f in files}
    if a.lang:     # only notebooks of this language (the first language of their mix)
        files = [f for f in files if (tmpl[f].get("languages") or OLD_MIX)[0] == a.lang]
    for f in files:
        if not shareable(tmpl[f]):
            print(f"left out {f.parent.name}: " + ("made from your own text" if tmpl[f].get("own_text") else
                                                   "line notebook of unknown origin (it may hold your own text)"))
    files = [f for f in files if shareable(tmpl[f])]
    if not files:
        sys.exit("no practice pages to share yet: `hwr practice --v2`, write them, then `hwr pull`")
    import hashlib
    shared = w.get("shared", {})
    if isinstance(shared, list):                          # older writer.json: names only
        shared = {k: "" for k in shared}
    # exclude.txt lines count too, so a line excluded after sharing is taken out of the shared pages
    skipped = {f: "\n".join(sorted(p for p in excluded() if p.startswith(f"samples/{f.parent.name}/"))) for f in files}
    digest = {f.parent.name: hashlib.sha256(f.read_bytes() + skipped[f].encode()).hexdigest()[:16] for f in files}
    # new notebooks, and notebooks changed since the last contribution (their pages are replaced)
    todo = files if a.all else [f for f in files if shared.get(f.parent.name) != digest[f.parent.name]]
    if not todo:
        print("everything collected is already shared"); return
    wid = w["writer"]
    pages = {f: anonymize(f, wid) for f in todo}
    print("These pages will be public (CC BY 4.0):")
    for f in todo:
        for _, pi, rec in pages[f]:
            print(f"  {f.parent.name} page {pi + 1}: {len(rec['strokes'])} strokes")
            for it in rec["items"]:
                print(f"    {it['text']}")
    if not a.dry_run:
        try:
            answer = input("Send them? Type yes: ").strip().lower()
        except EOFError:
            answer = ""
        if answer != "yes":
            sys.exit("nothing sent")
    clone = DATA / "rmpp-hwr-db"
    if not clone.exists():
        run(["gh", "repo", "clone", repo, str(clone)])
    git = lambda *x, **k: run(["git", "-C", str(clone), *x], **k)
    git("fetch", "-q", "origin"); git("checkout", "-q", "-B", "main", "origin/main")
    branch = f"contrib/{wid[:8]}-{dt.datetime.now().strftime('%Y%m%d%H%M%S')}"
    git("checkout", "-q", "-B", branch)
    meta = {"writer": wid, "consent_issue": w["consent_issue"], "license": "CC-BY-4.0"}
    for k in ("handedness", "age_band"):
        if w.get(k): meta[k] = w[k]
    n = 0
    for f in todo:
        q = json.loads((f.parent / "qc.json").read_text(encoding="utf-8")) if (f.parent / "qc.json").exists() else {}
        recs = pages[f]
        if not recs:
            continue
        # one folder per language: data/<the writer's language (first of the mix)>/<writer>/
        wdir = clone / "data" / recs[0][2]["template"]["languages"][0] / wid
        wdir.mkdir(parents=True, exist_ok=True)
        (wdir / "writer.json").write_text(json.dumps(meta, indent=1) + "\n", encoding="utf-8", newline="\n")
        for session, pi, rec in recs:
            rec["qc"] = [x for x in q.get("items", []) if x["id"] in {i["id"] for i in rec["items"]}]
            dst = wdir / session / f"page-{pi:02d}.json"
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_text(json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n", encoding="utf-8", newline="\n")
            n += 1
    git("add", "data")
    shared = {**shared, **{f.parent.name: digest[f.parent.name] for f in todo}}
    if subprocess.run(["git", "-C", str(clone), "diff", "--cached", "--quiet"]).returncode == 0:
        print("the dataset has these pages already")
        if not a.dry_run:
            w["shared"] = shared
            (DATA / "writer.json").write_text(json.dumps(w, indent=1), encoding="utf-8")
        return
    # Anonymous author on purpose. The address must not belong to anyone: GitHub credits a commit to whichever
    # account owns its email (contributor@users.noreply.github.com is a real user). .invalid is reserved (RFC 2606).
    run(["git", "-C", str(clone), "-c", "user.name=rmpp-hwr contributor",
         "-c", "user.email=contributor@rmpp-hwr-db.invalid", "commit", "-q", "-m",
         f"Add {n} page(s) from writer {wid[:8]}"])
    if a.dry_run:
        print(f"dry run: {n} page(s) committed on {branch} in {clone}; nothing pushed"); return
    me = subprocess.run(["gh", "api", "user", "--jq", ".login"], capture_output=True, text=True, check=True).stdout.strip()
    if me.lower() != repo.split("/")[0].lower():          # contributors work from a fork
        run(["gh", "repo", "fork", repo, "--clone=false", "--remote=false"], cwd=clone)
    run(["git", "-C", str(clone), "-c", "credential.helper=", "-c", "credential.helper=!gh auth git-credential",
         "push", "-q", f"https://github.com/{me}/{repo.split('/')[1]}.git", f"HEAD:{branch}"])
    run(["gh", "pr", "create", "-R", repo, "--head", f"{me}:{branch}", "--base", "main",
         "--title", f"Handwriting pages from writer {wid[:8]}",
         "--body", f"Consent: #{w['consent_issue']}\n\n{n} practice page(s), format `{DB_FORMAT}`. "
                   "Created with `hwr contribute`; no personal data."])
    w["shared"] = shared
    (DATA / "writer.json").write_text(json.dumps(w, indent=1), encoding="utf-8")


def cmd_eval(a):
    if a.name:
        d = OUT / a.name
    else:  # the model on the tablet
        d = Path(tempfile.mkdtemp(prefix="tablet-model-"))
        run(["scp", "-q", f"{TABLET}:{DEV_DIR}/rec.onnx", f"{TABLET}:{DEV_DIR}/dict.txt", str(d)])
    if not (d / "rec.onnx").exists():
        sys.exit(f"no model at {d}")
    if not (d / "dict.txt").exists():
        shutil.copy(BASE_MODEL / "dict.txt", d / "dict.txt")
    e12, eall, n, ex = eval_dir(d)
    label = a.name or "tablet"
    print(f"{label}: eval CER {e12:.3f} on {EVAL_N} held-out lines, {eall:.3f} on all {n} lines (includes trained lines)")
    for gt, h in ex:
        print(f"  {gt}\n  -> {h}")
    if a.name:
        (d / "eval.json").write_text(json.dumps({"eval12": e12, "all": eall, "lines": n,
                                                 "time": dt.datetime.now().isoformat(timespec="minutes")}), encoding="utf-8")


def cmd_models(a):
    names = {v.get("run"): k for k, v in releases().items()}
    for d in sorted(OUT.glob("*/rec.onnx")):
        j = d.parent / "eval.json"
        r = json.loads(j.read_text(encoding="utf-8")) if j.exists() else {}
        print(f"{d.parent.name:16} {names.get(d.parent.name, ''):22} eval {r.get('eval12', float('nan')):.3f}  "
              f"all {r.get('all', float('nan')):.3f}")
    print(ssh(TABLET, f"echo tablet: $(head -n 1 {DEV_DIR}/model.txt 2>/dev/null || echo base model)", capture=True).strip())


# ---- install on the tablet ----
UI_SO = HWR / "build" / "librmpp-hwr-ui.so"
REC_SO = HWR / "target" / "aarch64-unknown-linux-gnu" / "release" / "librmpp_hwr.so"


def cmd_install(a):
    """Put rmpp-hwr on the tablet: UI add-on in /usr/lib (loaded by rmpp-preload), recognizer, onnxruntime and
    model in /home. A model already on the tablet (e.g. your personal one) is kept unless --model is given.
    Run again after a reMarkable OS update (it replaces /usr/lib)."""
    ort_so = Path(cfg("HWR_ORT_AARCH64", str(SDK / "onnxruntime-linux-aarch64-1.31.1" / "lib" / "libonnxruntime.so.1.31.1")))
    ui_so, rec_so = UI_SO, REC_SO
    if a.release or not (UI_SO.exists() and REC_SO.exists() and ort_so.exists()):
        # no local build: prebuilt files from the GitHub release
        import urllib.request
        tag = a.release or "latest"
        base = f"https://github.com/{cfg('HWR_REPO', 'lorancecall/rmpp-hwr')}/releases/" + \
               ("latest/download" if tag == "latest" else f"download/{tag}")
        cache = DATA / "release" / tag
        cache.mkdir(parents=True, exist_ok=True)
        for n in ("librmpp-hwr-ui.so", "librmpp_hwr.so", "libonnxruntime.so"):
            if not (cache / n).exists() or tag == "latest":
                print(f"downloading {n} ({tag})")
                part = cache / f"{n}.part"        # a broken download must not stay under the real name
                urllib.request.urlretrieve(f"{base}/{n}", part)
                os.replace(part, cache / n)
        ui_so, rec_so, ort_so = cache / "librmpp-hwr-ui.so", cache / "librmpp_hwr.so", cache / "libonnxruntime.so"
    preload_rmpp = ssh(TABLET, f"test -x {PRELOAD_DIR}/launch && echo ok || true", capture=True).strip() == "ok"
    if not preload_rmpp and not ssh(TABLET, "test -d /usr/lib/rmpp-preload.d && echo ok || true", capture=True).strip():
        sys.exit("rmpp-preload is not installed on the tablet: `vellum add rmpp-preload` "
                 "(https://github.com/lorancecall/rmpp-packages), then run `hwr install` again")
    has_model = ssh(TABLET, f"test -f {DEV_DIR}/rec.onnx && echo yes || true", capture=True).strip() == "yes"
    model = Path(a.model) if a.model else (None if has_model else BASE_MODEL)
    with tempfile.TemporaryDirectory() as t:
        st = Path(t)
        shutil.copy(ui_so, st / "librmpp-hwr-ui.so.new")
        shutil.copy(rec_so, st / "librmpp_hwr.so.new")
        shutil.copy(ort_so, st / "libonnxruntime.so.new")
        if model:
            shutil.copy(model / "rec.onnx", st / "rec.onnx.new")
            shutil.copy((model / "dict.txt") if (model / "dict.txt").exists() else BASE_MODEL / "dict.txt", st / "dict.txt.new")
            if (model / "model.txt").exists():   # the model's name in Settings > Handwriting
                shutil.copy(model / "model.txt", st / "model.txt.new")
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import texts                                          # practice texts from this checkout
        texts.build(st / "texts.tar")
        ssh(TABLET, f"mkdir -p {DEV_DIR}/practice")
        run(["scp", "-q", *[p.name for p in st.iterdir()], f"{TABLET}:{DEV_DIR}/"], cwd=st)
    names = ["librmpp_hwr.so", "libonnxruntime.so"] + \
        (["rec.onnx", "dict.txt"] if model else []) + \
        (["model.txt"] if model and (model / "model.txt").exists() else [])
    mv = " && ".join(f"mv -f {DEV_DIR}/{n}.new {DEV_DIR}/{n}" for n in names)
    common = ("set -e\n"
              f"{mv}\n"
              f"rm -rf {DEV_DIR}/texts.new && mkdir -p {DEV_DIR}/texts.new && tar -xf {DEV_DIR}/texts.tar -C {DEV_DIR}/texts.new\n"
              f"rm -rf {DEV_DIR}/texts && mv {DEV_DIR}/texts.new {DEV_DIR}/texts && rm -f {DEV_DIR}/texts.tar\n")
    if preload_rmpp:
        # rmpp-preload 0.2+: the UI library in /usr/lib/rmpp/rmpp-hwr, a link in /usr/lib/rmpp/preload.d. The loaded
        # library is renamed (not deleted) until xochitl restarts, so / can go back to read-only afterwards.
        L = f"{PRELOAD_DIR}/rmpp-hwr/librmpp-hwr-ui.so"
        ssh(TABLET, common +
                    "mount -o remount,rw /\n"
                    f"mkdir -p {PRELOAD_DIR}/rmpp-hwr {PRELOAD_DIR}/preload.d {PRELOAD_DIR}/.trash\n"
                    f"cp {DEV_DIR}/librmpp-hwr-ui.so.new {L}.new && rm -f {DEV_DIR}/librmpp-hwr-ui.so.new\n"
                    f"[ ! -e {L} ] || mv -f {L} {L}.old\n"
                    f"mv -f {L}.new {L}\n"
                    f"ln -sfn ../rmpp-hwr/librmpp-hwr-ui.so {PRELOAD_DIR}/preload.d/60-rmpp-hwr.so\n"
                    "rm -f /usr/lib/rmpp-preload.d/60-rmpp-hwr.so\n"
                    f"[ ! -e /usr/lib/rmpp-hwr ] || mv /usr/lib/rmpp-hwr {PRELOAD_DIR}/.trash/rmpp-hwr.$$\n"
                    "sync\n"
                    "systemctl reset-failed xochitl || true\n"
                    "systemctl restart xochitl\n"
                    "sleep 3\n"
                    f"rm -rf {L}.old {PRELOAD_DIR}/.trash\n"
                    "sync\n"
                    "mount -o remount,ro / || echo 'warning: / is still read-write'\n"
                    "systemctl is-active xochitl")
        print(f"rmpp-hwr installed ({'model ' + str(model) if model else 'kept the model on the tablet'}); "
              "Convert page is in the toolbar, settings in Settings > Handwriting")
        return
    ssh(TABLET, common +
                "mount -o remount,rw /\n"
                "mkdir -p /usr/lib/rmpp-hwr\n"
                f"cp {DEV_DIR}/librmpp-hwr-ui.so.new /usr/lib/rmpp-hwr/librmpp-hwr-ui.so.new\n"
                "mv -f /usr/lib/rmpp-hwr/librmpp-hwr-ui.so.new /usr/lib/rmpp-hwr/librmpp-hwr-ui.so\n"
                f"rm -f {DEV_DIR}/librmpp-hwr-ui.so.new\n"
                "ln -sf /usr/lib/rmpp-hwr/librmpp-hwr-ui.so /usr/lib/rmpp-preload.d/60-rmpp-hwr.so\n"
                "sync\n"
                "systemctl reset-failed xochitl || true\n"
                "systemctl restart xochitl\n"
                "sleep 3\n"
                "mount -o remount,ro / || echo 'warning: / is still read-write'\n"
                "systemctl is-active xochitl")
    print(f"rmpp-hwr installed ({'model ' + str(model) if model else 'kept the model on the tablet'}); "
          "Convert page is in the toolbar, settings in Settings > Handwriting")


def cmd_uninstall(a):
    """Remove the UI add-on and the recognizer; with --purge also the model, records and settings."""
    extra = f"rm -rf {DEV_DIR} /home/root/.config/rmpp-hwr\n" if a.purge else \
        f"rm -f {DEV_DIR}/librmpp_hwr.so* {DEV_DIR}/libonnxruntime.so\n"
    # unlink first, restart (nothing loads it any more), then delete: / can go back to read-only
    ssh(TABLET, "set -e\n"
                "mount -o remount,rw /\n"
                f"rm -f {PRELOAD_DIR}/preload.d/60-rmpp-hwr.so /usr/lib/rmpp-preload.d/60-rmpp-hwr.so\n"
                "systemctl reset-failed xochitl || true\n"
                "systemctl restart xochitl\n"
                "sleep 3\n"
                f"rm -rf {PRELOAD_DIR}/rmpp-hwr /usr/lib/rmpp-hwr\n"
                "sync\n"
                "mount -o remount,ro / || echo 'warning: / is still read-write'\n" + extra)
    print("rmpp-hwr removed" + (" with all data" if a.purge else "; model, records and settings kept (--purge removes them)"))


# ---- tablet model ----
MODEL_NAME = "rmpp-hwr-korean"          # base model: rmpp-hwr-korean-base; personal models: -v0.1, -v0.2, ...
MODEL_LANG = "ko"                        # language code in models/<version>/pack.json (ko, en, ja, zh, latin)
RELEASES = OUT / "releases.json"          # {"rmpp-hwr-korean-v0.2": {"run": "fix3", "eval12": ..., "time": ...}}


def releases():
    return json.loads(RELEASES.read_text(encoding="utf-8")) if RELEASES.exists() else {}


def release_name(run_name):
    """The version name of a training run: the one it was deployed under before, else the next free v0.N."""
    rel = releases()
    for k, v in rel.items():
        if v.get("run") == run_name:
            return k
    n = max([int(m.group(1)) for k in rel if (m := re.search(r"-v0\.(\d+)$", k))] or [0]) + 1
    return f"{MODEL_NAME}-v0.{n}"


def cmd_deploy(a):
    d = OUT / a.name
    if not (d / "rec.onnx").exists():
        sys.exit(f"no model at {d}: run `hwr fetch {a.name}`")
    r = json.loads((d / "eval.json").read_text(encoding="utf-8")) if (d / "eval.json").exists() else {}
    ver = a.as_ or release_name(a.name)
    desc = ver + (f" (error {r['eval12'] * 100:.0f}%)" if "eval12" in r else "")
    rel = releases()
    rel[ver] = {"run": a.name, **({"eval12": r["eval12"]} if "eval12" in r else {}),
                "time": dt.datetime.now().strftime("%Y-%m-%d")}
    OUT.mkdir(parents=True, exist_ok=True)
    RELEASES.write_text(json.dumps(rel, indent=1) + "\n", encoding="utf-8")
    backup_tablet()
    with tempfile.TemporaryDirectory() as t:
        (Path(t) / "model.txt").write_text(desc + "\n", encoding="utf-8")
        (Path(t) / "pack.json").write_text(json.dumps({"language": MODEL_LANG}) + "\n", encoding="utf-8")
        run(["scp", "-q", "rec.onnx", f"{TABLET}:{DEV_DIR}/"], cwd=d)
        run(["scp", "-q", "model.txt", "pack.json", f"{TABLET}:{DEV_DIR}/"], cwd=t)
    # keep every deployed version under models/<version>/ so Settings > Handwriting can switch between them;
    # pack.json tells the picker which language group the model belongs to
    ssh(TABLET, f"cd {DEV_DIR} && mkdir -p models/{ver} && cp rec.onnx dict.txt model.txt pack.json models/{ver}/")
    # The new version replaces the older ones of the same language (models/<id>/ whose pack.json names MODEL_LANG);
    # packs of other languages stay. rec.onnx.prev (backup_tablet) still allows one `hwr rollback`.
    gone = ssh(TABLET, f"cd {DEV_DIR}/models && for d in */; do d=${{d%/}}; [ \"$d\" = '{ver}' ] && continue; "
                       f"grep -qE '\"language\": *\"{MODEL_LANG}\"' \"$d/pack.json\" 2>/dev/null && rm -rf \"$d\" && echo $d; "
                       "done; true", capture=True).split()
    restart_xochitl()   # the recognizer caches the model after first use
    print(f"installed: {desc} (also kept in {DEV_DIR}/models/{ver})"
          + (f"; removed older {MODEL_LANG} models: {', '.join(gone)}" if gone else ""))


def backup_tablet():
    ssh(TABLET, f"cd {DEV_DIR} && cp rec.onnx rec.onnx.prev && (cp model.txt model.txt.prev 2>/dev/null || rm -f model.txt.prev)")


def cmd_rollback(a):
    ssh(TABLET, f"cd {DEV_DIR} && test -f rec.onnx.prev && mv rec.onnx.prev rec.onnx && "
                f"(test -f model.txt.prev && mv model.txt.prev model.txt || rm -f model.txt)")
    restart_xochitl()
    print("previous model restored")


def main():
    for f in (sys.stdout, sys.stderr): f.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(prog="hwr", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sp = ap.add_subparsers(dest="cmd", required=True)
    p = sp.add_parser("pull", help="collect practice notebooks and corrected conversions from the tablet")
    p.add_argument("--delete", action="store_true", help="then remove corrected conversions and move fully written "
                   "practice notebooks to the tablet's trash (one xochitl restart)")
    p.add_argument("--keep", action="store_true", help=argparse.SUPPRESS)   # the default now
    p.set_defaults(f=cmd_pull)
    p = sp.add_parser("practice", help="new practice notebook rmpp-practice-<count> on the tablet")
    p.add_argument("count", nargs="?", type=int, help="lines to write (default 100); with --v2: pages (default 8)")
    p.add_argument("--text", action="append", help="story / talk / notes / your own .txt (repeatable; default all); "
                   "`contribute` never shares a notebook made from your own .txt")
    p.add_argument("--list", action="store_true", help="show the available texts")
    p.add_argument("--no-upload", action="store_true", help="only write the PDF")
    p.add_argument("--v2", action="store_true", help="structured pages (cells, guides, sizes); count = pages")
    p.add_argument("--kinds", help="v2 page kinds, comma list of grid,digits,english,free (default: a mix)")
    p.add_argument("--lang", help="v2: your language (ko, en; default HWR_LANG or ko); pages mix it with English and digits")
    p.set_defaults(f=cmd_practice)
    p = sp.add_parser("tidy", help='move practice notebooks at the top level or in "hwr-db" into "hwr-db/<lang>"')
    p.add_argument("--lang", help="language folder (default HWR_LANG or ko)")
    p.set_defaults(f=cmd_tidy)
    sp.add_parser("upload").set_defaults(f=cmd_upload)
    p = sp.add_parser("qc", help="check collected lines (labels vs writing) before training")
    p.add_argument("--cer", type=float, default=0.6, help="flag lines whose base-model CER is above this")
    p.set_defaults(f=cmd_qc)
    p = sp.add_parser("train"); p.add_argument("name", nargs="?")
    p.add_argument("--epochs", help="training epochs (default 2)"); p.add_argument("--lr", help="learning rate (default 5e-5)")
    p.add_argument("--from", dest="from_", choices=["best", "base"], help="start from best.txt (default) or the base model")
    p.set_defaults(f=cmd_train)
    p = sp.add_parser("run", help="train hands-off: upload -> train -> wait -> fetch + verify -> clean the backend")
    p.add_argument("name", help="run name (letters, digits, . _ -); run the same command again to resume")
    p.add_argument("--epochs", help="training epochs (default 2)"); p.add_argument("--lr", help="learning rate (default 5e-5)")
    p.add_argument("--from", dest="from_", choices=["best", "base"], help="start from best.txt (default) or the base model")
    p.add_argument("--clean", choices=["run", "all", "none"], help="after the verified fetch delete: this run's files "
                   "and the uploaded personal data (run, default; HWR_RUN_CLEAN), the whole work dir (all), or nothing")
    p.add_argument("--interval", type=int, default=120, help="seconds between status checks (default 120)")
    p.add_argument("--selftest", action="store_true", help="check the pipeline with two tiny CPU jobs (no data, no env)")
    p.add_argument("--selftest-fail", action="store_true", help=argparse.SUPPRESS)
    p.set_defaults(f=cmd_run)
    p = sp.add_parser("clean", help="delete the work dir on the backend (everything hwr put there), or one run's files")
    p.add_argument("--run", metavar="NAME", help="only that run's files and the uploaded personal data (as `hwr run`)")
    p.add_argument("--yes", action="store_true", help="do not ask before deleting the whole work dir")
    p.set_defaults(f=cmd_clean)
    p = sp.add_parser("status"); p.add_argument("--lines", type=int, default=3); p.set_defaults(f=cmd_status)
    p = sp.add_parser("fetch"); p.add_argument("name"); p.set_defaults(f=cmd_fetch)
    p = sp.add_parser("eval"); p.add_argument("name", nargs="?"); p.set_defaults(f=cmd_eval)
    p = sp.add_parser("deploy", help="install a trained model on the tablet as the next rmpp-hwr-korean-v0.N")
    p.add_argument("name", help="training run (hwr-train/out/NAME)")
    p.add_argument("--as", dest="as_", help="version name to use instead of the next rmpp-hwr-korean-v0.N")
    p.set_defaults(f=cmd_deploy)
    sp.add_parser("rollback").set_defaults(f=cmd_rollback)
    sp.add_parser("models").set_defaults(f=cmd_models)
    p = sp.add_parser("install", help="install rmpp-hwr on the tablet (needs rmpp-preload)")
    p.add_argument("--model", help="model folder with rec.onnx (+ dict.txt) to install; default: keep the tablet's")
    p.add_argument("--release", help="use prebuilt files from this GitHub release tag (default when there is no local build)")
    p.set_defaults(f=cmd_install)
    p = sp.add_parser("uninstall", help="remove rmpp-hwr from the tablet")
    p.add_argument("--purge", action="store_true", help="also delete model, records and settings")
    p.set_defaults(f=cmd_uninstall)
    sp.add_parser("sync").set_defaults(f=cmd_sync)
    sp.add_parser("setup").set_defaults(f=cmd_setup)
    p = sp.add_parser("contribute", help="share practice pages with the open dataset (anonymized PR); "
                       "lists them and asks first, never your own texts")
    p.add_argument("--consent", type=int, help="number of your join issue in the dataset repo (once)")
    p.add_argument("--all", action="store_true", help="also re-share pages shared before")
    p.add_argument("--dry-run", action="store_true", help="commit locally, do not push or open a PR")
    p.add_argument("--lang", help="only notebooks of this language (ko, en, ...)")
    p.set_defaults(f=cmd_contribute)
    p = sp.add_parser("dataset", help="copy a downloaded dataset folder to <work>/data/NAME")
    p.add_argument("path"); p.add_argument("name"); p.set_defaults(f=cmd_dataset)
    p = sp.add_parser("job", help="run train/jobs/JOB on the backend")
    p.add_argument("job"); p.add_argument("args", nargs="*")
    p.add_argument("--res", choices=sorted(RES), default="gpu-short")
    p.add_argument("--name", help="job name (default: the job file name)")
    p.set_defaults(f=cmd_job)
    a = ap.parse_args()
    if a.cmd in TABLET_CMDS:
        pick_tablet()
    a.f(a)


if __name__ == "__main__":
    main()
