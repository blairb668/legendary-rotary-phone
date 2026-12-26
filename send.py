#!/usr/bin/env python3
"""Buildkite replacement for the Colab notebook: send a job to the Avrea VM.
The VM downloads, encodes, uploads videos + logs to Oracle Object Storage, then pauses itself."""
import os, re, sys, time, pathlib, json, shlex, subprocess, shutil, datetime as dt
from urllib.parse import urlparse

def env(k, d=""): return os.environ.get(k, "").strip() or d
def flag(k, d): return env(k, "1" if d else "0").lower() in ("1", "true", "yes")
def secret(k):
    if env(k): return env(k)
    try: r = subprocess.run(["buildkite-agent", "secret", "get", k], capture_output=True, text=True)
    except FileNotFoundError: return ""
    return r.stdout.strip() if r.returncode == 0 else ""

# every setting is an env var (set them in .buildkite/pipeline.yml); the value here is the default
AVR_TOKEN, ORACLE_PAR_URL = secret("AVR_TOKEN"), secret("ORACLE_PAR_URL")   # secrets: never put these in the repo
# --- Avrea ---
AVR_ORG, VM_NAME, VM_SIZE = env("AVR_ORG"), env("VM_NAME", "encoded"), env("VM_SIZE", "4-vcpu")
SANDBOX = env("SANDBOX")                  # use another VM id / name
MAX_HOURS = int(env("MAX_HOURS", "8"))
CPU = int((re.match(r"(\d+)", VM_SIZE) or [0, 4])[1])
SELF_PAUSE = flag("SELF_PAUSE", True)
NET_CHECK = flag("NET_CHECK", True)
FORCE_PUSH = flag("FORCE_PUSH", False)
# --- Encode ---
CRF, PRESET = env("CRF", "23"), env("PRESET")
MAXRATE, BUFSIZE, SCALE = env("MAXRATE"), env("BUFSIZE"), env("SCALE", "1280:720")
# --- Auto CRF ---
AUTO_CRF = not flag("SKIP_TEST", False)
TARGET_KBPS = int(env("TARGET_KBPS", "1020"))
TEST_EACH = flag("TEST_EACH", True)
TEST_CRFS = [float(x) for x in env("TEST_CRFS", "23 26").replace(",", " ").split()]
TEST_CRFS = [int(x) if x.is_integer() else x for x in TEST_CRFS]
SAMPLE_CLIP = int(env("SAMPLE_CLIP", "10"))
SAMPLE_STEP = int(env("SAMPLE_STEP", "60"))
SAMPLE_MAX_SECS = int(env("SAMPLE_MAX_SECS", "600"))
TEST_VERIFY = flag("TEST_VERIFY", True)
TEST_USE_CAP = flag("TEST_USE_CAP", False)
# --- Files ---
EXTS = {".mp4", ".mov", ".avi", ".mkv", ".flv", ".wmv", ".webm", ".mpeg", ".mpg", ".m4v"}
LINKS_FILE = env("LINKS_FILE", "links.txt")
DOWNLOAD_PARALLEL = int(env("DOWNLOAD_PARALLEL", "2"))
MIN_FREE_GB = int(env("MIN_FREE_GB", "3"))
BATCH_COUNT = int(env("BATCH_COUNT", "0"))        # 0 = all links
# --- Oracle upload ---
ORACLE_PREFIX = env("ORACLE_PREFIX", "encoded/" + time.strftime("%Y-%m-%d_%H%M", time.gmtime()))
ZIP_SERIES = flag("ZIP_SERIES", True)
VOLUME_SIZE = env("VOLUME_SIZE", "5900m")
MAX_ZIP_MB = int(env("MAX_ZIP_MB", "10000"))
UPLOAD_PARALLEL = int(env("UPLOAD_PARALLEL", "2"))
UPLOAD_LOGS = flag("UPLOAD_LOGS", True)
STOP_AFTER_UPLOAD = flag("STOP_AFTER_UPLOAD", True)
if PRESET not in ("", "ultrafast", "superfast", "veryfast", "faster", "fast", "medium", "slow", "slower", "veryslow", "placebo"):
    sys.exit(f"PRESET looks wrong: {PRESET!r}")
if not re.fullmatch(r"\d+(\.\d+)?", CRF): sys.exit(f"CRF looks wrong: {CRF!r}")
LOG, STATE = pathlib.Path("avrea_log.txt").resolve(), pathlib.Path("avrea_batch.json").resolve()
DEST_DIR = "./out"

def log(msg):
    try:
        with open(LOG, "a") as fh: fh.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} | {msg}\n")
    except Exception: pass
def load_state():
    try: return json.loads(STATE.read_text())
    except Exception: return None
def sval(key, default=None):
    return (load_state() or {}).get(key, default)

WORK = "/home/user/work"   # folder on the VM; the real path (your VM home + /work) is set the moment we connect
TTL = f"{max(1, min(int(MAX_HOURS), 168))}h"

JOB_SH = r"""#!/bin/bash
exec >> __WORK__/job.log 2>&1
SUDO=""; [ "$(id -u)" != "0" ] && SUDO="sudo -n"
mkdir -p __WORK__/in __WORK__/out __WORK__/tmp __WORK__/status __WORK__/crf __WORK__/results
echo $(( $(date +%s) + __MAXSEC__ )) > __WORK__/deadline          # cell 3q pushes this back when you add videos
( while [ $(date +%s) -lt $(cat __WORK__/deadline) ]; do sleep 60; done; echo "MAX_HOURS reached: pausing the VM"; rm -f __WORK__/hold; bash __WORK__/stop.sh ) &      # watchdog
WATCHDOG=$!
export DEBIAN_FRONTEND=noninteractive WORK=__WORK__
export THREADS=__THREADS__ CRF=__CRF__ PRESET=__PRESET__ MAXRATE=__MAXRATE__ BUFSIZE=__BUFSIZE__ SCALE=__SCALE__
export TARGET_KBPS=__TARGET__ TEST_EACH=__TESTEACH__ TEST_VERIFY=__VERIFY__ CRFS=__TESTCRFS__ SAMPLE_CLIP=__CLIP__ SAMPLE_STEP=__STEP__ SAMPLE_MAX_SECS=__MAXS__
export TEST_MAXRATE=__TMAX__ TEST_BUFSIZE=__TBUF__ PUSH=__PUSH__
export DL_PARALLEL=__DLPAR__ MIN_FREE_GB=__MINFREE__
if ! command -v ffmpeg >/dev/null || ! command -v curl >/dev/null || ! command -v python3 >/dev/null; then
  $SUDO apt-get update -qq && $SUDO apt-get install -y -qq ffmpeg python3 python3-pip curl
fi
export PATH="$HOME/.local/bin:$PATH"
if ! command -v ffmpeg >/dev/null; then
  echo "ffmpeg is still missing (no sudo/apt?): trying a static build"
  mkdir -p $HOME/.local/bin && cd /tmp && curl -L --fail -o ff.tar.xz https://johnvansickle.com/ffmpeg/releases/ffmpeg-release-amd64-static.tar.xz && tar xf ff.tar.xz && cp ffmpeg-*-static/ffmpeg ffmpeg-*-static/ffprobe $HOME/.local/bin/
  cd __WORK__
fi
command -v gdown >/dev/null || { $SUDO pip3 install -q --break-system-packages gdown || $SUDO pip3 install -q gdown || pip3 install -q --user gdown || true; }
export PATH="$PATH:$HOME/.local/bin"
python3 __WORK__/fetch.py          # runs download scripts, if any were sent
python3 __WORK__/encode.py
sync
kill $WATCHDOG 2>/dev/null
bash __WORK__/stop.sh        # the VM pauses itself here if SELF_PAUSE is on; the disk with the results is kept
"""
def make_script():
    cpu = globals().get("THREADS_N") or sval("cpu") or CPU
    auto = bool(AUTO_CRF and TARGET_KBPS)
    push = globals().get("PUSH_ACTIVE") if globals().get("PUSH_ACTIVE") is not None else sval("push", False)
    return (JOB_SH.replace("__WORK__", WORK).replace("__MAXSEC__", str(int(MAX_HOURS * 3600)))
                  .replace("__THREADS__", str(int(cpu)))
                  .replace("__CRF__", shlex.quote(str(CRF))).replace("__PRESET__", shlex.quote(PRESET))
                  .replace("__MAXRATE__", shlex.quote(MAXRATE)).replace("__BUFSIZE__", shlex.quote(BUFSIZE))
                  .replace("__SCALE__", shlex.quote(SCALE))
                  .replace("__TARGET__", shlex.quote(str(TARGET_KBPS) if auto else ""))
                  .replace("__TESTEACH__", "1" if TEST_EACH else "0").replace("__VERIFY__", "1" if TEST_VERIFY else "0")
                  .replace("__TESTCRFS__", shlex.quote(" ".join(map(str, TEST_CRFS))))
                  .replace("__CLIP__", str(SAMPLE_CLIP)).replace("__STEP__", str(SAMPLE_STEP)).replace("__MAXS__", str(SAMPLE_MAX_SECS))
                  .replace("__TMAX__", shlex.quote(MAXRATE if TEST_USE_CAP else "")).replace("__TBUF__", shlex.quote(BUFSIZE if TEST_USE_CAP else ""))
                  .replace("__PUSH__", "1" if push else "0")
                  .replace("__DLPAR__", str(max(1, int(DOWNLOAD_PARALLEL)))).replace("__MINFREE__", str(MIN_FREE_GB)))

NAME_FROM_SERVER = flag("NAME_FROM_SERVER", True)   # True = the file name comes from the server of each link (Content-Disposition, else the final URL after redirects);
                          # the name in your txt is only the fallback when the server gives none. False = use the names in the txt.
_SRV_NAMES = {}
def server_name(url):
    """Real file name of a link, asked from its server (cached). Returns None if it cannot be found."""
    if url in _SRV_NAMES: return _SRV_NAMES[url]
    import urllib.request, urllib.parse
    q = url
    m = re.search(r"(?:/d/|[?&]id=)([-\w]{20,})", url)
    if "google.com" in url and m: q = f"https://drive.usercontent.google.com/download?id={m.group(1)}&export=download&confirm=t"
    name = None
    for method, hdr in (("HEAD", {}), ("GET", {"Range": "bytes=0-0"}), ("GET", {"User-Agent": "Wget/1.21", "Accept": "*/*"})):
        try:
            req = urllib.request.Request(q, method=method, headers={"User-Agent": "Mozilla/5.0", **hdr})   # only the headers are read
            with urllib.request.urlopen(req, timeout=25) as r:
                cd = r.headers.get("Content-Disposition") or ""
                m1 = re.search(r"filename\*\s*=\s*[\w-]+'[^']*'([^;]+)", cd, re.I)
                m2 = re.search(r'filename\s*=\s*"?([^";]+)"?', cd, re.I)
                if m1: name = urllib.parse.unquote(m1.group(1).strip())
                elif m2: name = urllib.parse.unquote(m2.group(1).strip())
                else:
                    base = os.path.basename(urllib.parse.unquote(urlparse(r.geturl()).path))
                    if pathlib.Path(base).suffix.lower() in EXTS: name = base
            if name: break
        except Exception: continue
    name = re.sub(r"[\\/:*?\"<>|]", "_", name).strip() if name else None
    _SRV_NAMES[url] = name
    return name

ARCHIVES = (".zip", ".rar", ".7z")

def parse_links(text, start=0):
    """Text of a links file -> list of {name, stem, url}. Name line + link line, 'Name | link', or just a link."""
    out, used, pairs, pending = [], set(), [], ""
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"): continue
        if line.startswith(("http://", "https://")): pairs.append((pending, line)); pending = ""
        elif "|" in line and line.split("|", 1)[1].strip().startswith(("http://", "https://")):
            n_, u_ = (x.strip() for x in line.split("|", 1)); pairs.append((n_, u_)); pending = ""
        else:
            if pending: print(f"SKIPPED (name without a link): {pending[:60]}")
            pending = line
    if pending: print(f"SKIPPED (name without a link): {pending[:60]}")
    for i, (name, url) in enumerate(pairs, start + 1):
        sn = server_name(url) if NAME_FROM_SERVER else None
        if sn: name = sn
        elif NAME_FROM_SERVER: print(f"  (server gave no file name for link {i}, using {'the txt name' if name else 'a numbered name'})")
        if name.lower().endswith(ARCHIVES):
            print(f"SKIPPED archive link (unzip it and send the videos as files): {name}"); continue
        if not name: name = f"video_{i:03d}.mp4"
        elif pathlib.Path(name).suffix.lower() not in EXTS: name += ".mp4"
        name = re.sub(r"[\\/\t\n]", "_", name)
        if pathlib.Path(name).stem in used: name = f"{pathlib.Path(name).stem}_{i}{pathlib.Path(name).suffix}"
        used.add(pathlib.Path(name).stem)
        out.append({"name": name, "stem": pathlib.Path(name).stem, "url": url})
    return out

def read_links():
    p = pathlib.Path(LINKS_FILE)
    if not p.exists():
        print(f"links file not found: {p}  (set UPLOAD_LINKS = True in cell 3, or put one link per line in it)"); return []
    out = parse_links(p.read_text(errors="replace"))
    if out and NAME_FROM_SERVER:      # a copy with the server's file names; your own file is left as it is
        try: p.with_name(p.stem + "_named.txt").write_text("".join(f"{r['name']}\n{r['url']}\n\n" for r in out))
        except OSError: pass
    return out

# ---------------- Avrea helpers: the `avr` CLI manages the VM, plain SSH / rsync run commands and move files ----------------
ORG = ["--org", AVR_ORG] if AVR_ORG else []
KEYDIR  = pathlib.Path.home() / ".avr-encode"; KEY = KEYDIR / "id_ed25519"; SSH_CFG = KEYDIR / "ssh_config"; ALIAS = "avr-vm"
_SESSION = {"ref": None, "ok_until": 0.0}
_q = shlex.quote
_STATES = ("PENDING", "STARTING", "RUNNING", "PAUSING", "PAUSED", "STOPPING", "DELETING", "FAILED")

def avr(*args, timeout=300):
    """Run the avr CLI. Returns (exit code, stdout, stdout+stderr)."""
    try:
        r = subprocess.run(["avr", *args], capture_output=True, text=True, timeout=timeout)
        return r.returncode, r.stdout or "", (r.stdout or "") + (r.stderr or "")
    except subprocess.TimeoutExpired:
        return 124, "", f"avr {' '.join(args[:3])} timed out after {timeout}s"
    except FileNotFoundError:
        return 127, "", "the avr CLI is not installed: run cell 2"

def _walk(o):
    if isinstance(o, dict):
        yield o
        for v in o.values(): yield from _walk(v)
    elif isinstance(o, list):
        for v in o: yield from _walk(v)

def vm_info(ref):
    """State of a VM by id or name, or None if it does not exist / cannot be read."""
    rc, so, al = avr("vm", "show", str(ref).strip(), "--json", *ORG, timeout=120)
    if rc != 0: return None
    state = None
    try:
        for d in _walk(json.loads(so)):
            s = d.get("state") or d.get("status")
            if isinstance(s, str) and s.upper() in _STATES: state = s.upper(); break
    except Exception:
        m = re.search(r"\b(" + "|".join(_STATES) + r")\b", so); state = m.group(1) if m else None
    return {"state": state or "UNKNOWN", "text": so}

def vm_state(ref):
    i = vm_info(ref)
    return i["state"] if i else "GONE"

def ensure_key():
    KEYDIR.mkdir(parents=True, exist_ok=True)
    if not KEY.exists():
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(KEY), "-C", "colab-encode"], check=True)

def refresh_ssh(ref):
    rc, so, al = avr("vm", "ssh-config", str(ref).strip(), "-i", str(KEY), "--host-alias", ALIAS, *ORG, timeout=120)
    if rc != 0 or "Host" not in so:
        raise RuntimeError("avr vm ssh-config failed (is the VM RUNNING?): " + al[-300:])
    SSH_CFG.write_text(so)

def _ssh_base():
    return ["ssh", "-F", str(SSH_CFG), "-o", "BatchMode=yes", "-o", "ConnectTimeout=30",
            "-o", "ServerAliveInterval=30", "-o", "ServerAliveCountMax=6", ALIAS]

def run_on(sb, cmd, timeout=120):
    """Run a bash script on the VM over SSH. `sb` is ignored (kept so the old call style still works). Returns (output, exit code)."""
    try:
        r = subprocess.run(_ssh_base() + ["bash", "-s"], input=cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        _SESSION["ok_until"] = 0; return f"TIMEOUT after {timeout}s", 124
    out = r.stdout or ""
    if r.returncode != 0 and r.stderr: out += "\n" + r.stderr[-300:]
    if r.returncode == 255: _SESSION["ok_until"] = 0      # ssh itself failed: re-check the VM next time
    return out, r.returncode

def put_bytes(path, data, timeout=600):
    """Write bytes / text to a file on the VM (through a .part file, then rename)."""
    if isinstance(data, str): data = data.encode()
    d = str(pathlib.PurePosixPath(path).parent)
    r = subprocess.run(_ssh_base() + [f"mkdir -p {_q(d)} && cat > {_q(path)}.part && mv {_q(path)}.part {_q(path)}"],
                       input=data, capture_output=True, timeout=timeout)
    if r.returncode != 0: raise RuntimeError("upload failed: " + (r.stderr or b"").decode("utf-8", "replace")[-200:])

def _ssh_e():
    return f"ssh -F {SSH_CFG} -o BatchMode=yes -o ServerAliveInterval=30 -o ServerAliveCountMax=6"

def _transfer(src, dst, timeout=None):
    if shutil.which("rsync"): cmd = ["rsync", "-a", "--partial", "-e", _ssh_e(), src, dst]
    else: cmd = ["scp", "-q", "-F", str(SSH_CFG), "-o", "BatchMode=yes", src, dst]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if r.returncode != 0: raise RuntimeError("transfer failed: " + (r.stderr or "")[-200:])

def pull(remote, local):
    """VM -> Colab (resumable with rsync)."""
    _transfer(f"{ALIAS}:{remote}", str(local))

def push_to_vm(local, remote):
    """Colab -> VM (resumable with rsync)."""
    _transfer(str(local), f"{ALIAS}:{remote}")

def _connect(ref, resumed=False):
    """Make SSH work for this VM: install our key, write the ssh config (host key pinned), wait for SSH, learn the home folder."""
    global WORK
    ensure_key()
    if _SESSION["ref"] != ref:
        rc, _, al = avr("vm", "update", ref, "--ssh-key", f"@{KEY}.pub", *ORG, timeout=120)
        if rc != 0: print("could not install the SSH key on the VM:", al[-250:])
    if resumed or _SESSION["ref"] != ref or not SSH_CFG.exists(): refresh_ssh(ref)
    t0 = time.time()
    while True:
        out, rc = run_on(None, "echo HOME=$HOME", 30)
        m = re.search(r"HOME=(\S+)", out)
        if rc == 0 and m: break
        if time.time() - t0 > 180: raise RuntimeError("cannot SSH into the VM: " + out[-300:])
        time.sleep(8)
    WORK = m.group(1).rstrip("/") + "/work"
    _SESSION.update(ref=ref, ok_until=time.time() + 60)

def wake_vm(vmid, max_wait=900):
    """Make sure the VM is RUNNING (resumes a paused one) and SSH works. Returns the ssh alias (the 'handle' used by the other helpers)."""
    ref = str(vmid).strip()
    if _SESSION["ref"] == ref and time.time() < _SESSION["ok_until"]: return ALIAS
    t0, last, resumed = time.time(), None, False
    while True:
        info = vm_info(ref)
        if info is None: raise RuntimeError(f"VM {ref} not found (deleted, wrong id, or avr is not signed in: run cell 2)")
        st = info["state"]
        if st == "RUNNING": break
        if st in ("DELETING", "FAILED"): raise RuntimeError(f"VM {ref} is {st}")
        if time.time() - t0 > max_wait: raise RuntimeError(f"VM {ref} did not reach RUNNING (state {st})")
        if st == "PAUSED":
            rc, _, al = avr("vm", "resume", ref, "--wait", *ORG, timeout=600); resumed = True
            if rc != 0: print("resume:", al[-200:]); time.sleep(10)
        else:
            if st != last: print(f"waiting for the VM (state {st}) ..."); last = st
            time.sleep(6)
    _connect(ref, resumed or _SESSION["ref"] != ref)
    return ALIAS

def stop_vm(ref):
    """Pause the VM through avr: the disk (with the results) is kept."""
    st = vm_state(ref)
    if st in ("PAUSED", "PAUSING", "DELETING", "GONE"): return f"VM state: {st} (nothing to pause)"
    rc, _, al = avr("vm", "pause", str(ref).strip(), "--wait", *ORG, timeout=600)
    _SESSION["ok_until"] = 0
    return "VM paused: the disk is kept (check billing with: avr vm usage)" if rc == 0 else "pause FAILED: " + al[-200:]

def vmx(vmid, cmd, tries=3, timeout=120, quiet=False):
    """Run a shell command on the VM (resumes it first). Returns the output text."""
    txt = ""
    for _ in range(tries):
        try:
            wake_vm(vmid); out, code = run_on(None, cmd, timeout)
            txt = out + f"\n[exit {code}]"; break
        except Exception as e:
            txt = "EXEC ERROR " + str(e)[:300]; _SESSION["ok_until"] = 0; time.sleep(10)
    if not quiet: print(txt); print("-" * 30)
    return txt

def put(vmid, path, text):
    wake_vm(vmid); put_bytes(path, text)
def get_text(vmid, path):
    wake_vm(vmid); out, rc = run_on(None, f"cat {_q(path)}", 120)
    if rc != 0: raise FileNotFoundError(path)
    return out
def remote_size(sb, path):
    out, rc = run_on(None, f"stat -c %s {_q(path)}", 30)
    s = out.strip().split()[0] if out.strip() else ""
    return int(s) if rc == 0 and s.isdigit() else None

ENCODE_PY = r'''
import os, re, sys, time, pathlib, subprocess, datetime, threading, shutil, fcntl, contextlib

W = pathlib.Path(os.environ.get("WORK", "/tmp/work"))
for d in ("in", "out", "tmp", "status", "crf", "results"): (W / d).mkdir(parents=True, exist_ok=True)
(W / "tmp" / ".w").write_text("x"); (W / "tmp" / ".w").unlink()      # fail loudly in job.log if the work folder is not writable
NAMES, URLS = [], {}          # QUEUE_V2: re-read from files.txt / links.tsv while running, so videos can be added
def read_queue():
    NAMES[:] = [n for n in (W / "files.txt").read_text().splitlines() if n.strip()]
    URLS.update(l.split("\t", 1) for l in (W / "links.tsv").read_text().splitlines() if "\t" in l)
@contextlib.contextmanager
def qlock():
    with open(W / "queue.lock", "a") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX); yield
read_queue()
def from_colab(name): return URLS.get(name) == "local-file"
TEST_EACH = os.environ.get("TEST_EACH", "1") == "1"               # 1 = every video gets its own CRF test
DL_PAR = max(1, int(os.environ.get("DL_PARALLEL", "1")))          # how many videos are downloaded at the same time
MIN_FREE = float(os.environ.get("MIN_FREE_GB", "3")) * 1e9        # no NEW download starts below this much free disk
dl_failed, _pool = {}, []
CRF, PRESET = os.environ.get("CRF", "19.2"), os.environ.get("PRESET", "")          # CRF = fallback / used when the test is off
MAXRATE, BUFSIZE, SCALE = os.environ.get("MAXRATE", ""), os.environ.get("BUFSIZE", ""), os.environ.get("SCALE", "1280:720")
OPT_PRESET = ["-preset", PRESET] if PRESET else []
OPT_RATE = ["-maxrate", MAXRATE, "-bufsize", BUFSIZE] if MAXRATE else []
THREADS = os.environ.get("THREADS", "4")
TARGET = os.environ.get("TARGET_KBPS", "").strip()

def _w(name, msg):
    try:
        with open(W / name, "a") as fh:
            fh.write(f"{datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%d %H:%M:%S')} | {msg}\n")
    except OSError: pass
def ev(msg):
    print(msg, flush=True); _w("events.log", msg); _w("encode.log", msg)
_FF_LAST = {}
def _ff(tag, line):
    """EVERY ffmpeg line goes to ffmpeg_full.log (banner, x265 params, streams, warnings, summary); the -stats progress lines only every 30 s"""
    if line.startswith(("frame=", "size=")) and "Lsize=" not in line:
        now = time.time()
        if now - _FF_LAST.get(tag, 0) < 30: return
        _FF_LAST[tag] = now
    _w("ffmpeg_full.log", f"[{tag}] {line[:600]}")
BR_RE = re.compile(r"bitrate=\s*([\d.]+)\s*kbits/s")
VID_RE = re.compile(r"video:\s*(\d+)\s*kB")
TIME_RE = re.compile(r"time=(\d+):(\d+):([\d.]+)")

def status(stem, msg):
    ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{stem[:30]}] {msg}", flush=True); _w("encode.log", f"[{stem[:30]}] {msg}")
    tmp = W / "status" / f".{stem}.tmp"
    tmp.write_text(f"{ts} | {msg}")
    os.replace(tmp, W / "status" / f"{stem}.txt")

def video_kbps(path):
    """video-only kb/s of a finished file (sum of video packet sizes / duration); None if it fails"""
    try:
        o = subprocess.check_output(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "packet=size",
                                     "-of", "csv=p=0", str(path)], timeout=900).decode().split()
        d = float(subprocess.check_output(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                                           "-of", "default=noprint_wrappers=1:nokey=1", str(path)]).decode().strip())
        return sum(int(x.split(",")[0]) for x in o if x.strip()) * 8 / 1000 / d
    except Exception:
        return None

def run_ffmpeg(cmd, stem, tag):
    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    last, tail, buf, posted = "", [], "", 0.0
    info = {"kbps": None, "secs": None, "vkb": None}
    def scan(p):
        m = BR_RE.search(p)
        if m: info["kbps"] = float(m.group(1))
        m = TIME_RE.search(p)
        if m: info["secs"] = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
        m = VID_RE.search(p)
        if m: info["vkb"] = int(m.group(1))
    while True:
        chunk = os.read(proc.stderr.fileno(), 4096)
        if not chunk: break
        buf += chunk.decode("utf-8", "replace")
        parts = re.split(r"[\r\n]", buf); buf = parts.pop()
        for p in parts:
            if p.strip(): last = p.strip(); tail.append(last); scan(p); _ff(f"final {stem[:30]}", last)
        tail = tail[-30:]
        if last and time.time() - posted > 30:
            posted = time.time(); status(stem, f"{tag}encoding | {last}")
    if buf.strip(): tail.append(buf.strip()); scan(buf); _ff(f"final {stem[:30]}", buf.strip())
    if proc.wait() != 0:
        raise RuntimeError("ffmpeg: " + " | ".join(tail[-4:]))
    _w("encode.log", f"[{stem[:30]}] ffmpeg final: " + " | ".join(tail[-3:]))
    return info

def run_dl(cmd, stem, tag, part):
    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    last, tail, buf, posted = "", [], "", 0.0
    while True:
        chunk = os.read(proc.stderr.fileno(), 4096)
        if not chunk: break
        buf += chunk.decode("utf-8", "replace")
        parts = re.split(r"[\r\n]", buf); buf = parts.pop()
        for p in parts:
            if p.strip(): last = p.strip(); tail.append(last)
        tail = tail[-10:]
        if time.time() - posted > 30:
            posted = time.time()
            try: gb = part.stat().st_size / 1e9
            except OSError: gb = 0.0
            status(stem, f"{tag}downloading | {gb:.2f} GB | {last[-80:]}")
    rc = proc.wait()
    if rc != 0:
        raise RuntimeError((" | ".join(tail[-3:]) or f"exit {rc}")[-200:])

def download(name, stem, tag):
    dst = W / "in" / name
    if dst.exists(): return
    url = URLS.get(name)
    if not url: raise RuntimeError("no link for " + name)
    part = W / "tmp" / (name + ".part")
    m = re.search(r"(?:/d/|[?&]id=)([-\w]{20,})", url)
    if "google.com" in url and m:
        fid = m.group(1)
        tries = [["gdown", f"https://drive.google.com/uc?id={fid}", "-O", str(part)],
                 ["curl", "-L", "--fail", "-#", "-o", str(part), f"https://drive.usercontent.google.com/download?id={fid}&export=download&confirm=t"]]
    else:
        tries = [["curl", "-L", "--fail", "-#", "-o", str(part), url]]
    err = ""
    for cmd in tries:
        part.unlink(missing_ok=True)
        status(stem, f"{tag}downloading | starting ({cmd[0]})")
        try:
            run_dl(cmd, stem, tag, part)
            if part.stat().st_size < int(os.environ.get("MIN_BYTES", "1000000")):
                raise RuntimeError("downloaded file is tiny (link not shared with everyone, or Drive quota exceeded?)")
            status(stem, f"{tag}downloaded {part.stat().st_size / 1e9:.2f} GB, waiting for its turn")
            os.replace(part, dst)
            ev(f"DOWNLOADED {name} | {dst.stat().st_size / 1e9:.2f} GB")
            return
        except Exception as e:
            err = str(e)[-200:]
            part.unlink(missing_ok=True)
    raise RuntimeError("download failed: " + err)

def is_failed(stem):
    try: return "| FAILED" in (W / "status" / f"{stem}.txt").read_text()
    except OSError: return False

def ensure_pool():
    if _pool: return
    claimed, lock = set(), threading.Lock()
    ev(f"DOWNLOADS START | {DL_PAR} at a time")
    def worker():
        while True:
            name = None
            with lock:
                for n in list(NAMES):
                    stem = pathlib.PurePosixPath(n).stem
                    if n in claimed or from_colab(n) or is_done(stem) or is_failed(stem) or (W / "in" / n).exists(): continue
                    name = n; claimed.add(n); break
            if not name: time.sleep(5); continue
            stem = pathlib.PurePosixPath(name).stem
            while shutil.disk_usage(W).free < MIN_FREE:
                status(stem, "queued | waiting for free disk space"); time.sleep(20)
            try: download(name, stem, "")
            except Exception as e:
                dl_failed[name] = str(e)[-250:]; status(stem, "FAILED " + dl_failed[name]); ev(f"DOWNLOAD FAILED {name} | {dl_failed[name]}")
            finally:
                with lock: claimed.discard(name)
    for _ in range(DL_PAR):
        t = threading.Thread(target=worker, daemon=True); t.start(); _pool.append(t)

def is_done(stem):
    """finished = its result is on disk, OR its status file says done (the result may already be fetched and removed by Colab)"""
    if (W / "out" / f"{stem}.mkv").exists(): return True
    try: return "| done" in (W / "status" / f"{stem}.txt").read_text()
    except OSError: return False

def read_crf_file(p):
    try:
        v = p.read_text().strip()
        return v if re.fullmatch(r"\d+(\.\d+)?", v) else None
    except OSError: return None

def run_test(name, stem):
    """crf_test.py on ONE video; returns the recommended CRF or None."""
    env = dict(os.environ, TEST_NAME=name, WORK=str(W))
    (W / "results" / f"{stem}.txt").unlink(missing_ok=True)
    subprocess.run(["python3", str(W / "test_crf.py")], env=env)
    try: m = re.search(r"RECOMMENDED_CRF=([0-9.]+)", (W / "results" / f"{stem}.txt").read_text())
    except OSError: m = None
    return m.group(1) if m else None

def crf_for(name, stem):
    """CRF for this video: its own file (crf/<stem>.txt) > skip.txt (cell 4c) > its own test > one shared test > CRF from cell 1."""
    own = W / "crf" / f"{stem}.txt"
    c = read_crf_file(own)
    if c: return c
    sk = read_crf_file(W / "skip.txt")
    if sk:
        ev(f"CRF | {stem[:40]}: test skipped, using CRF {sk}"); own.write_text(sk); return sk
    if not TARGET:
        own.write_text(CRF); return CRF
    if not TEST_EACH:
        g = read_crf_file(W / "crf.txt")
        if g: own.write_text(g); return g
    status(stem, "CRF test | starting")
    c = run_test(name, stem)
    sk = read_crf_file(W / "skip.txt")           # the test may have been killed by cell 4c meanwhile
    if not c and sk: c = sk; ev(f"CRF | {stem[:40]}: test skipped from Colab, using CRF {c}")
    if c:
        ev(f"CRF TEST DONE | {stem[:40]} -> CRF {c}")
        if not TEST_EACH: (W / "crf.txt").write_text(c)
    else:
        c = CRF; ev(f"CRF TEST FAILED | {stem[:40]}: falling back to CRF {c}")
    own.write_text(c)
    return c

def process(i, name):
    stem = pathlib.PurePosixPath(name).stem
    tag = f"[{i}/{N}] "
    src, tmp, out = W / "in" / name, W / "tmp" / f"{stem}.mkv", W / "out" / f"{stem}.mkv"
    if is_done(stem):
        if not (W / "status" / f"{stem}.txt").exists() or "| done" not in (W / "status" / f"{stem}.txt").read_text(): status(stem, "done")
        return
    try:
        if not src.exists(): raise RuntimeError(dl_failed.get(name) or "the video is not on the VM")
        crf = crf_for(name, stem)
        status(stem, tag + "encoding | starting")
        cmd = ["ffmpeg", "-nostdin", "-y", "-hide_banner", "-loglevel", "info", "-stats",
               "-i", str(src), "-c:v", "libx265", *OPT_PRESET, "-map", "0",
               "-crf", crf, *OPT_RATE,
               "-scodec", "copy", "-vf", f"scale={SCALE}", "-c:a", "copy", "-threads", THREADS, str(tmp)]
        ev(f"{tag}ENCODE START {name} | CRF {crf} | " + " ".join(cmd))
        t0 = time.time()
        info = run_ffmpeg(cmd, stem, tag)
        secs = time.time() - t0
        in_b = src.stat().st_size
        os.replace(tmp, out)
        out_b = out.stat().st_size
        src.unlink()
        vk = video_kbps(out) or (info["vkb"] * 1024 * 8 / 1000 / info["secs"] if info["vkb"] and info["secs"] else None)
        short = f"video {vk:.0f} kb/s" if vk else "video ? kb/s"
        if vk and TARGET: short += f" (target {TARGET}, {(vk - float(TARGET)) / float(TARGET) * 100:+.1f}%)"
        short += f" | CRF {crf}"
        allk = f"{info['kbps']:.0f}" if info["kbps"] else "?"
        ev(f"{tag}ENCODED {name} | {short} | whole file {allk} kb/s (incl. audio/subs copied) | {in_b / 1e9:.2f} GB -> {out_b / 1e9:.2f} GB | took {secs / 60:.1f} min")
        status(stem, "done | " + short)
    except Exception as e:
        ev(f"{tag}FAILED {name} | {str(e)[-300:]}")
        status(stem, "FAILED " + str(e)[-300:])
        try: tmp.unlink()
        except FileNotFoundError: pass

ev(f"JOB START | {len(NAMES)} video(s) | fallback CRF {CRF} | preset {PRESET or 'default'} | maxrate {MAXRATE or 'none'} | scale {SCALE} | "
   f"target {TARGET or 'none (no test)'} | test {'EACH video' if TARGET and TEST_EACH else ('one video' if TARGET else 'off')}")
for n in NAMES:
    st = pathlib.PurePosixPath(n).stem
    if not is_done(st): status(st, "queued")
ensure_pool()
waiting = 0
while True:
    with qlock():
        read_queue()
        pending = [n for n in NAMES if not is_done(pathlib.PurePosixPath(n).stem) and not is_failed(pathlib.PurePosixPath(n).stem)]
        if not pending:
            ev("ALL DONE")
            (W / "done.flag").write_text("done")        # written under the lock: nothing can be added unnoticed
            break
    pick = None
    for n in pending:                                    # the first one that is ready, so a slow upload does not block the others
        stem = pathlib.PurePosixPath(n).stem
        bad = W / "push_failed" / f"{stem}.txt"
        if from_colab(n) and bad.exists() and not (W / "in" / n).exists():
            status(stem, "FAILED upload from Colab: " + bad.read_text()[-200:]); ev(f"UPLOAD FAILED {n}")
        elif (W / "in" / n).exists(): pick = n; break
    if pick:
        N = len(NAMES); process(NAMES.index(pick) + 1, pick); waiting = 0
    else:
        if waiting % 60 == 0:
            for n in pending:
                if from_colab(n): status(pathlib.PurePosixPath(n).stem, "waiting for the upload from Colab")
        time.sleep(5); waiting += 1
'''
TEST_PY = r'''import os, re, math, subprocess, time, pathlib, datetime

W = pathlib.Path(os.environ.get("WORK", "/tmp/work"))
for d in ("in", "out", "tmp", "status", "results"): (W / d).mkdir(parents=True, exist_ok=True)
CRFS = sorted(set(float(x) for x in os.environ["CRFS"].split()))
TARGET = float(os.environ["TARGET_KBPS"])
CLIP, STEP, MAXS = (float(os.environ[k]) for k in ("SAMPLE_CLIP", "SAMPLE_STEP", "SAMPLE_MAX_SECS"))
PRESET, MAXRATE, BUFSIZE = os.environ.get("PRESET", ""), os.environ.get("TEST_MAXRATE", ""), os.environ.get("TEST_BUFSIZE", "")
SCALE, THREADS = os.environ["SCALE"], os.environ["THREADS"]
VERIFY = os.environ.get("TEST_VERIFY", "1") == "1"
BASE = CRFS[0]
src = W / "in" / os.environ["TEST_NAME"]
STEM = src.stem
BR_RE = re.compile(r"bitrate=\s*([\d.]+)\s*kbits/s")
VID_RE = re.compile(r"video:\s*(\d+)\s*kB")
TIME_RE = re.compile(r"time=(\d+):(\d+):([\d.]+)")

def now(): return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
def _w(name, msg):
    try:
        with open(W / name, "a") as fh: fh.write(f"{now()} | {msg}\n")
    except OSError: pass
def tlog(msg): _w("test.log", f"[{STEM[:30]}] {msg}"); _w("encode.log", f"[test {STEM[:30]}] {msg}")
def ev(msg): print(msg, flush=True); _w("events.log", f"[test {STEM[:30]}] {msg}"); tlog(msg)
_FF_LAST = {}
def _ff(tag, line):
    """EVERY ffmpeg line goes to ffmpeg_full.log (banner, x265 params, streams, warnings, summary); the -stats progress lines only every 30 s"""
    if line.startswith(("frame=", "size=")) and "Lsize=" not in line:
        now = time.time()
        if now - _FF_LAST.get(tag, 0) < 30: return
        _FF_LAST[tag] = now
    _w("ffmpeg_full.log", f"[{tag}] {line[:600]}")
def status(msg):
    print(msg, flush=True); tlog(msg)
    tmp = W / "status" / f".{STEM}.tmp"
    tmp.write_text(f"{now()} | CRF test | {msg}")
    os.replace(tmp, W / "status" / f"{STEM}.txt")

def duration(p):
    return float(subprocess.check_output(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                 "-of", "default=noprint_wrappers=1:nokey=1", str(p)]).decode().strip())

def encode(starts, clip, crf, tag):
    out = W / "tmp" / f"t_{STEM}_{crf:g}.mkv"
    cmd = ["ffmpeg", "-nostdin", "-y", "-hide_banner", "-loglevel", "info", "-stats"]
    for t in starts: cmd += ["-ss", f"{t:.1f}", "-t", f"{clip:g}", "-i", str(src)]
    n = len(starts)
    graph = "".join(f"[{i}:v:0]" for i in range(n)) + f"concat=n={n}:v=1:a=0[c];[c]scale={SCALE}[v]"
    cmd += ["-filter_complex", graph, "-map", "[v]", "-an", "-c:v", "libx265"]
    if PRESET: cmd += ["-preset", PRESET]
    cmd += ["-crf", f"{crf:g}"]
    if MAXRATE: cmd += ["-maxrate", MAXRATE, "-bufsize", BUFSIZE]
    cmd += ["-threads", THREADS, str(out)]
    tlog("ffmpeg cmd: " + " ".join(cmd))
    t0 = time.time()
    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    last, tail, buf, posted = "", [], "", 0.0
    info = {"kbps": None, "secs": None, "vkb": None}
    def scan(p):
        m = BR_RE.search(p)
        if m: info["kbps"] = float(m.group(1))
        m = TIME_RE.search(p)
        if m: info["secs"] = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
        m = VID_RE.search(p)
        if m: info["vkb"] = int(m.group(1))
    while True:
        chunk = os.read(proc.stderr.fileno(), 4096)
        if not chunk: break
        buf += chunk.decode("utf-8", "replace")
        parts = re.split(r"[\r\n]", buf); buf = parts.pop()
        for p in parts:
            if p.strip(): last = p.strip(); tail.append(last); scan(p); _ff(f"test {STEM[:30]} {tag}", last)
        tail = tail[-10:]
        if last and time.time() - posted > 15:
            posted = time.time(); status(f"{tag} | {last}")
    if buf.strip(): tail.append(buf.strip()); scan(buf); _ff(f"test {STEM[:30]} {tag}", buf.strip())
    if proc.wait() != 0:
        out.unlink(missing_ok=True)
        raise RuntimeError("ffmpeg: " + " | ".join(tail[-3:]))
    secs = time.time() - t0
    tlog("ffmpeg final: " + " | ".join(tail[-3:]))
    kbps = info["kbps"]
    if info["vkb"] and info["secs"]:                       # video-only figure from ffmpeg's own summary line
        kbps = info["vkb"] * 1024 * 8 / 1000 / info["secs"]
    if kbps is None: raise RuntimeError("no bitrate found in the ffmpeg output")
    dur = info["secs"] or len(starts) * clip
    out.unlink(missing_ok=True)
    return kbps, secs, dur

rows = []
def add(row=""):
    rows.append(row)
    if row: ev(row)
try:
    TOTAL = duration(src)
    nsteps = len(CRFS) + 1 + (1 if VERIFY else 0)
    add(f"Video: {src.name}")
    add(f"Length {TOTAL/60:.0f} min")
    add(f"Target: {TARGET:g} kb/s (video only; bitrates are read from ffmpeg's own output)")

    # 1) comparison: 3 clips at 10/42/93 %, every test CRF
    cclip = min(30.0, TOTAL / 10)
    cstarts = [TOTAL * p / 100 for p in (10, 42, 93)]
    pts = []
    for k, crf in enumerate(CRFS, 1):
        status(f"compare CRF {crf:g} ({k}/{nsteps}) | starting")
        kb, secs, dur = encode(cstarts, cclip, crf, f"compare CRF {crf:g} ({k}/{nsteps})")
        pts.append((crf, kb))
        add(f"CRF {crf:g}: {kb:.0f} kb/s (comparison, 3 x {cclip:g}s, {secs:.0f}s to encode)")
    if len(pts) < 2: raise RuntimeError("need at least 2 CRFs in TEST_CRFS")
    for (c1, k1), (c2, k2) in zip(pts, pts[1:]):
        add(f"Step {c1:g} -> {c2:g}: down {(k1 - k2) / k1 * 100:.2f}% | up {(k1 - k2) / k2 * 100:.2f}%")
    s = math.log(pts[0][1] / pts[-1][1]) / (pts[-1][0] - pts[0][0])      # ln-bitrate lost per CRF point
    note = ""
    if not s > 0: s, note = math.log(1.15), " (comparison not usable, assumed 15% per CRF point)"
    add(f"Rate of change: {(1 - math.exp(-s)) * 100:.2f}% less bitrate per CRF point{note}")

    # 2) longer sample at the base CRF
    n_max = max(1, int(MAXS // CLIP))
    step = max(STEP, TOTAL / n_max)
    starts, pos = [], 0.0
    while pos + 1 < TOTAL and len(starts) < n_max:
        starts.append(pos); pos += step
    k = len(CRFS) + 1
    status(f"sample CRF {BASE:g} ({k}/{nsteps}) | starting")
    sk, ssecs, sdur = encode(starts, CLIP, BASE, f"sample CRF {BASE:g} ({k}/{nsteps})")
    add(f"CRF {BASE:g} sample ({len(starts)} clips x {CLIP:g}s every {step:.0f}s): {sk:.0f} kb/s | est. full encode {ssecs * TOTAL / sdur / 60:.0f} min")

    # 3) apply the rate of change to reach the target
    est = round(min(40.0, max(10.0, BASE + math.log(sk / TARGET) / s)), 1)
    add(f"Estimated CRF for {TARGET:g} kb/s: {est:g} (sample {sk:.0f} -> {TARGET:g} kb/s = {(TARGET / sk - 1) * 100:+.1f}%)")
    final = est
    if VERIFY:
        k += 1
        status(f"verify CRF {est:g} ({k}/{nsteps}) | starting")
        vk, _, _ = encode(starts, CLIP, est, f"verify CRF {est:g} ({k}/{nsteps})")
        add(f"Verify CRF {est:g}: {vk:.0f} kb/s ({(vk - TARGET) / TARGET * 100:+.1f}% vs target)")
        final = round(min(40.0, max(10.0, est + math.log(vk / TARGET) / s)), 1)
        add(f"Refined CRF after verify: {final:g}")
    add(f"Est. full video stream size at target: {TARGET * TOTAL / 8 / 1000:.0f} MB")
    add(f"RECOMMENDED_CRF={final:g}")
    (W / "results" / f"{STEM}.txt").write_text("\n".join(rows))
    status("FINISHED")
except Exception as e:
    (W / "results" / f"{STEM}.txt").write_text("FAILED " + str(e)[-400:])
    ev("CRF TEST FAILED | " + str(e)[-300:])
    status("FAILED " + str(e)[-300:])
'''


os.makedirs("./build/ib", exist_ok=True)
pathlib.Path("./build/ib/encode.py").write_text(ENCODE_PY.lstrip("\n"))
pathlib.Path("./build/ib/test_crf.py").write_text(TEST_PY.lstrip("\n"))

def start_job(vmid):
    """Start job.sh detached on the VM and VERIFY it stays running. Returns True / False."""
    wake_vm(vmid)
    check = f'test -e {WORK}/job.log && pgrep -f "[b]ash {WORK}/job.sh" >/dev/null && echo RUNNING'
    run_on(None, f"cd {WORK}; nohup setsid bash {WORK}/job.sh > {WORK}/job.out 2>&1 < /dev/null & disown; sleep 2; echo started", 60)
    time.sleep(10)
    out, _ = run_on(None, check, 30)
    return "RUNNING" in out

def create_vm():
    """Create the VM (tries smaller tiers if refused). Returns the number of vCPUs."""
    ensure_key()
    sizes = list(dict.fromkeys([VM_SIZE, "4-vcpu", "2-vcpu"]))
    for size in sizes:
        print(f"creating VM '{VM_NAME}' ({size}, TTL {TTL}) ...")
        rc, so, al = avr("vm", "create", "--name", VM_NAME, "--os", "linux", "--size", size, "--ssh-key", f"@{KEY}.pub",
                         "--ttl", TTL, "--wait", "--wait-timeout", "600", "--json", *ORG, timeout=900)
        if rc == 0:
            print("created.")
            return int((re.match(r"(\d+)", size) or [0, 2])[1])
        print(f"create with {size} refused: {al[-250:]}")
    raise RuntimeError("could not create a VM: check `avr vm capabilities` for the sizes and quotas of your account and lower VM_SIZE in cell 1")

def net_check(vmid, recs):
    """Which hosts of the links can the VM NOT reach? Any HTTP answer counts as reachable."""
    targets = {(urlparse(r["url"]).scheme or "https") + "://" + urlparse(r["url"]).netloc for r in recs if urlparse(r["url"]).netloc}
    if any("google.com" in t for t in targets): targets |= {"https://drive.google.com", "https://drive.usercontent.google.com"}
    targets = sorted(targets)[:8]
    cmd = "; ".join(f'echo "{t} $(curl -s -o /dev/null -m 20 -w %{{http_code}} {t}/)"' for t in targets)
    out = vmx(vmid, cmd, timeout=240, quiet=True)
    return [l.split()[0] for l in out.splitlines() if re.fullmatch(r"\S+ 000", l.strip())]

def launch_vm(recs):
    """REUSE the existing VM (or create it the first time), clean the old batch, upload the job files, start the job.
    Returns (vmid, running, push)."""
    global THREADS_N, PUSH_ACTIVE
    stamp = lambda: time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime())
    ref = SANDBOX.strip() or VM_NAME
    info = vm_info(ref)
    if info and info["state"] in ("FAILED", "DELETING"):
        print(f"VM {ref} is {info['state']}: deleting it and creating a fresh one")
        avr("vm", "delete", ref, "--yes", "--wait", *ORG, timeout=400); info = None
    if info is None:
        if SANDBOX.strip(): raise RuntimeError(f"VM {SANDBOX!r} not found")
        create_vm()
    else:
        print("reusing VM", ref, "| state:", info["state"])
    wake_vm(ref)
    avr("vm", "update", ref, "--ttl", TTL, *ORG, timeout=120)          # restart the TTL window: it pauses itself MAX_HOURS from now
    out, _ = run_on(None, "nproc", 30)
    cpu = int(out.strip().split()[0]) if out.strip().split()[:1] and out.strip().split()[0].isdigit() else CPU
    cmd = (f'pkill -9 -f "[f]inish.sh"; pkill -9 -f "[p]ost.py"; pkill -9 -f "[b]ash {WORK}/job.sh"; pkill -9 -f "[e]ncode.py"; pkill -9 -f "[t]est_crf.py"; pkill -9 -f "[f]fmpeg"; sleep 2; '
           f'mkdir -p {WORK} && cd {WORK} && rm -rf in out tmp out_old status crf results push_failed uploaded crf.txt skip.txt done.flag post.done post.failed post.out finish.sh finish.out hold logs_*.txt *.log job.out; '
           f'mkdir -p in out tmp status crf results && df -h {WORK} | tail -1')
    print("old job stopped, old files cleaned:", run_on(None, cmd, 180)[0].strip())
    THREADS_N = cpu
    out, _ = run_on(None, f"mkdir -p {WORK}/in {WORK}/out {WORK}/tmp {WORK}/status {WORK}/crf {WORK}/results && test -w {WORK}/in && echo FOLDERS_OK", 60)
    if "FOLDERS_OK" not in out: raise RuntimeError("could not create work folders: " + out[:200])
    # can the VM reach the links? if not, Colab uploads the videos (cell 4e)
    push_mode = bool(FORCE_PUSH)
    if NET_CHECK and not push_mode:
        blocked = net_check(ref, recs)
        if blocked:
            push_mode = True
            print(f"\nThe VM cannot reach: {', '.join(blocked)}")
            print("-> PUSH mode: Colab downloads each video and uploads it to the VM. Run cell 4e after this cell and keep Colab open until it finishes.\n")
        else: print("network check OK: the VM can reach your links")
    PUSH_ACTIVE = push_mode
    try:
        put_ = lambda n, t: put_bytes(f"{WORK}/{n}", t)
        put_("encode.py", pathlib.Path("./build/ib/encode.py").read_text())
        put_("test_crf.py", pathlib.Path("./build/ib/test_crf.py").read_text())
        put_("job.sh", make_script())
        put_("vm_ref.txt", ref)
        # stop.sh runs when the job ends (or at MAX_HOURS). By default it does nothing: the VM pauses at its TTL, or when cell 5 / 7 pauses it.
        # SELF_PAUSE = True: avr is installed on the VM and your token is stored in ~/.avr_env (chmod 600) so the VM can pause itself right away.
        if SELF_PAUSE and os.environ.get("AVR_TOKEN"):
            rc, _, al = avr("vm", "bootstrap", ref, "--install-avr", "-i", str(KEY), *ORG, timeout=600)
            if rc != 0: print("could not install avr on the VM (SELF_PAUSE will not work; the TTL still pauses it):", al[-200:])
            env_txt = f"export AVR_TOKEN={_q(os.environ['AVR_TOKEN'])}\n" + (f"export AVR_ORG={_q(AVR_ORG)}\n" if AVR_ORG else "")
            put_bytes(WORK[:-len("/work")] + "/.avr_env", env_txt)
            run_on(None, "chmod 600 ~/.avr_env", 30)
            put_("stop.sh", f'#!/bin/bash\n[ -n "$(find {WORK}/hold -mmin -10 2>/dev/null)" ] && exit 0\n. "$HOME/.avr_env"; sleep 5; "$HOME/.local/bin/avr" vm pause {_q(ref)} >/dev/null 2>&1\n')
        else:
            if SELF_PAUSE: print("SELF_PAUSE needs an API key in AVR_TOKEN (not a browser sign-in): the VM will pause at its TTL instead.")
            put_("stop.sh", "#!/bin/bash\n# nothing to do: the VM pauses at its TTL, or when you run cell 5 / 7\ntrue\n")
        run_on(None, f"chmod 700 {WORK}/stop.sh", 30)
        put_("files.txt", "\n".join(f["name"] for f in recs))
        put_("meta.json", json.dumps([{"name": f["name"], "stem": f["stem"], "mtime": f["mtime"]} for f in recs]))
        put_("links.tsv", "\n".join(f["name"] + "\t" + f["url"] for f in recs))
        for f in recs: put_(f"status/{f['stem']}.txt", f"{stamp()} | queued")
    except Exception as e:
        print("FAILED while uploading job files (VM kept, id above):", str(e)[:300]); raise
    return ref, start_job(ref), push_mode

# ---------------- send a new batch / add to the queue ----------------
def pick_links_file():
    global LINKS_FILE
    from google.colab import files as _cf
    print("choose your links.txt ..."); up = _cf.upload()
    if not up: return
    name, data = next(iter(up.items()))
    dst = pathlib.Path("./build/links.txt"); dst.write_bytes(data); LINKS_FILE = str(dst)
    if name != "links.txt": pathlib.Path(name).unlink(missing_ok=True)
    print("using", dst)

def pick_videos():
    from google.colab import files as _cf
    mine = pathlib.Path("./build/mine"); mine.mkdir(exist_ok=True)
    print("choose your video files ..."); up = _cf.upload()
    for n in up: shutil.move(n, mine / n)
    return [str(mine / n) for n in up]

def gather_videos(use_links, folder, paths, extra_links=""):
    recs = (read_links() if use_links else []) + (parse_links(extra_links, start=int(time.time()) % 100000) if extra_links.strip() else [])
    for r in recs: r["mtime"] = time.time()
    paths = [pathlib.Path(p) for p in paths]
    if folder:
        if not pathlib.Path(folder).is_dir(): raise RuntimeError(f"folder not found: {folder} (is Drive mounted?)")
        paths += sorted(pathlib.Path(folder).iterdir(), key=lambda p: [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", p.name)])
    for p in paths:
        if not p.is_file():
            if not p.exists(): print("not found:", p)
            continue
        if p.suffix.lower() in EXTS:
            name = re.sub(r"[\t\n]", "_", p.name)
            recs.append({"name": name, "stem": pathlib.Path(name).stem, "url": "local-file", "mtime": p.stat().st_mtime, "local": str(p)})
    used, out = {}, []
    for r in recs:                                    # same source twice = once; same name from two sources = _2, _3
        src = r.get("local") or r["url"]; stem, k = r["stem"], 2
        if src in used.values(): continue
        while stem in used: stem = f"{r['stem']}_{k}"; k += 1
        r.update(stem=stem, name=stem + pathlib.Path(r["name"]).suffix); used[stem] = src; out.append(r)
    return out

def vm_busy(vmid):
    """'' if nothing is running there (or the VM is paused / gone), else what it is doing."""
    if vm_state(vmid) != "RUNNING": return ""
    wake_vm(vmid)
    out, _ = run_on(None, f'if pgrep -f "[e]ncode.py" >/dev/null || {{ pgrep -f "[b]ash {WORK}/job.sh" >/dev/null && [ ! -e {WORK}/done.flag ]; }}; then echo ENC; '
                          f'elif pgrep -f "[p]ost.py" >/dev/null; then echo UPL; fi', 30)
    return "encoding" if "ENC" in out else ("uploading" if "UPL" in out else "")

def send_files(vmid, files):
    """Videos Colab has to deliver (your own files, or links the VM cannot reach), one at a time. Resumable."""
    for f in files:
        stem, name = f["stem"], f["name"]
        out, _ = run_on(wake_vm(vmid), f'test -e {WORK}/in/{_q(name)} -o -e {WORK}/out/{_q(stem + ".mkv")} && echo PRESENT; grep -q "| done" {WORK}/status/{_q(stem + ".txt")} 2>/dev/null && echo DONE', 30)
        if "PRESENT" in out or "DONE" in out: print("already on the VM / finished:", name); continue
        local = pathlib.Path(f.get("local") or f"./build/feed/{name}")
        run_on(None, f"rm -f {WORK}/push_failed/{_q(stem + '.txt')}", 30)
        try:
            if not f.get("local"):
                local.parent.mkdir(parents=True, exist_ok=True); print(f"downloading {name} in Colab ...")
                m = re.search(r"(?:/d/|[?&]id=)([-\w]{20,})", f["url"])
                cmd = ["gdown", f"https://drive.google.com/uc?id={m.group(1)}", "-O", str(local)] if "google.com" in f["url"] and m else ["curl", "-L", "--fail", "-sS", "-o", str(local), f["url"]]
                r = subprocess.run(cmd, capture_output=True, text=True)
                if r.returncode != 0 or not local.exists() or local.stat().st_size < 1_000_000: raise RuntimeError("download failed: " + (r.stderr or "tiny file")[-150:])
            if not local.exists(): raise RuntimeError(f"file is missing in Colab: {local}")
            while True:
                free = run_on(wake_vm(vmid), f"df --output=avail -B1 {WORK} | tail -1", 30)[0].strip()
                if not free.isdigit() or int(free) > MIN_FREE_GB * 1e9 + local.stat().st_size: break
                print(f"VM disk is nearly full ({int(free) / 1e9:.1f} GB free): waiting ..."); time.sleep(60)
            size = local.stat().st_size; print(f"sending {name} ({size / 1e9:.2f} GB) ..."); t0 = time.time()
            push_to_vm(local, f"{WORK}/tmp/{stem}.up")
            if remote_size(None, f"{WORK}/tmp/{stem}.up") != size: raise RuntimeError("upload size mismatch")
            run_on(None, f"mv {WORK}/tmp/{_q(stem + '.up')} {WORK}/in/{_q(name)}", 60)
            print(f"  sent ({size / 1e6 / max(time.time() - t0, 1):.1f} MB/s)"); log(f"SENT {name} to {vmid}")
            if str(local).startswith(("./build/mine/", "./build/feed/")): local.unlink(missing_ok=True)
        except Exception as ex:
            print(f"  FAILED {name}: {str(ex)[:200]}  (run cell 3q with the same video to retry)")
            try: run_on(None, f"mkdir -p {WORK}/push_failed && echo {_q(str(ex)[:180])} > {WORK}/push_failed/{_q(stem + '.txt')}", 30)
            except Exception: pass
    if files: print("\nall files handled. Watch with cell 5.")

def send_new_batch(recs):
    global FORCE_PUSH
    links = [r for r in recs if not r.get("local")]
    keep = FORCE_PUSH
    try:
        ref_push = bool(FORCE_PUSH)
        ref = SANDBOX.strip() or VM_NAME
        if links and NET_CHECK and not ref_push and vm_info(ref):
            wake_vm(ref); ref_push = bool(net_check(ref, links))
        send = [dict(r) for r in recs if r.get("local") or ref_push]
        queued = [dict(r, url="local-file") if ref_push else r for r in recs]
        FORCE_PUSH = False
        net, globals()["NET_CHECK"] = NET_CHECK, False
        try: vmid, running, _ = launch_vm(queued)
        finally: globals()["NET_CHECK"] = net
    except Exception as ex:
        print("\nLaunch failed:", str(ex)[:400]); return
    finally: FORCE_PUSH = keep
    STATE.write_text(json.dumps({"vmId": vmid, "files": recs, "launched": time.time(), "cpu": THREADS_N, "push": bool(send), "work": WORK}))
    log(f"LAUNCHED {vmid} with {len(recs)} video(s): " + ", ".join(r["stem"][:40] for r in recs))
    if not running: print(f"\nThe job would not stay running. Run cell 4b, then cell 3q for any files."); return
    print(f"\nlaunched {vmid}." + ("" if send else " You can close Colab; watch with cell 5."))
    if NET_CHECK and links and not ref_push:
        if net_check(vmid, links): print("WARNING: the VM cannot reach some of these links. Set FORCE_PUSH = True in cell 1 and send again so Colab downloads them.")
    send_files(vmid, send)

QUEUE_PY = r'''
import json, os, sys, fcntl, time, pathlib
W = pathlib.Path(sys.argv[1]); new = json.loads((W / "add.json").read_text())
def rd(p):
    try: return p.read_text()
    except OSError: return ""
with open(W / "queue.lock", "a") as lk:
    fcntl.flock(lk, fcntl.LOCK_EX)
    names = [n for n in rd(W / "files.txt").splitlines() if n.strip()]
    urls = dict(l.split("\t", 1) for l in rd(W / "links.tsv").splitlines() if "\t" in l)
    meta = json.loads(rd(W / "meta.json") or "[]")
    have = {m["stem"]: m for m in meta}
    res = []
    for r in new:
        stem, k = r["stem"], 2
        while stem in have and r["url"] != "local-file" and urls.get(have[stem]["name"]) != r["url"]:
            stem = f"{r['stem']}_{k}"; k += 1
        st = rd(W / "status" / f"{stem}.txt")
        if stem in have:
            name = have[stem]["name"]
            if "| done" in st: res.append(dict(r, stem=stem, name=name, state="done")); continue
            if "| FAILED" not in st: res.append(dict(r, stem=stem, name=name, state="queued already")); continue
        else:
            name = stem + os.path.splitext(r["name"])[1]
            names.append(name); meta.append({"name": name, "stem": stem, "mtime": r["mtime"]}); have[stem] = meta[-1]
        urls[name] = r["url"]
        (W / "push_failed" / f"{stem}.txt").unlink(missing_ok=True)
        (W / "status" / f"{stem}.txt").write_text(time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime()) + " | queued")
        res.append(dict(r, stem=stem, name=name, state="added"))
    for fn, txt in (("files.txt", "\n".join(names)), ("links.tsv", "\n".join(n + "\t" + urls[n] for n in names if n in urls)), ("meta.json", json.dumps(meta))):
        (W / (fn + ".new")).write_text(txt); os.replace(W / (fn + ".new"), W / fn)
    finished = (W / "done.flag").exists()
    if any(r["state"] == "added" for r in res):
        with open(W / "events.log", "a") as fh: fh.write(time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime()) + " | QUEUE ADD | " + ", ".join(r["name"] for r in res if r["state"] == "added") + "\n")
print("RESULT " + json.dumps({"files": res, "finished": finished, "total": len(names)}))
'''

def add_to_queue(recs):
    st = load_state()
    ref = st["vmId"] if st else (SANDBOX.strip() or VM_NAME)
    if not vm_info(ref): print("no VM yet: start the first batch with cell 3"); return
    sb = wake_vm(ref)
    run_on(sb, f"touch {WORK}/hold", 30)                  # no self-pause while we are adding
    try:
        have = run_on(sb, f"test -e {WORK}/meta.json && echo BATCH; grep -q QUEUE_V2 {WORK}/encode.py 2>/dev/null && echo V2", 30)[0]
        if "BATCH" not in have: print("no batch on that VM yet: use cell 3"); return
        busy = vm_busy(ref)
        if "V2" not in have:
            if busy: print(f"The running job was started by the OLD notebook and cannot take new videos. It is still {busy}: nothing was touched. Run this cell again when it has finished."); return
            put_bytes(WORK + "/encode.py", pathlib.Path("./build/ib/encode.py").read_text())
        links = [r for r in recs if not r.get("local")]
        blocked = bool(links) and (FORCE_PUSH or (NET_CHECK and bool(net_check(ref, links))))
        payload = [dict({k: r[k] for k in ("name", "stem", "mtime", "url")}, src=i) for i, r in enumerate(recs)]
        for p in payload:
            if blocked: p["url"] = "local-file"
        put_bytes(WORK + "/add.json", json.dumps(payload))
        put_bytes(WORK + "/queue.py", QUEUE_PY)
        out, _ = run_on(None, f"python3 {WORK}/queue.py {_q(WORK)}", 60)
        res = next((json.loads(l[7:]) for l in out.splitlines() if l.startswith("RESULT ")), None)
        if not res: print("could not add to the queue:", out[-400:]); return
        state = st or {"vmId": ref, "files": [], "work": WORK}
        send = []
        for r in res["files"]:
            orig = recs[r["src"]]
            rec = dict(orig, name=r["name"], stem=r["stem"])
            print(f"  {r['state']}: {r['name']}")
            state["files"] = [f for f in state["files"] if f["stem"] != rec["stem"]] + [rec]
            if r["state"] != "done" and r["url"] == "local-file": send.append(rec)
        STATE.write_text(json.dumps(state))
        run_on(None, f"echo $(( $(date +%s) + {int(MAX_HOURS * 3600)} )) > {WORK}/deadline", 30)
        avr("vm", "update", ref, "--ttl", TTL, *ORG, timeout=120)
        need_start = any(r["state"] != "done" for r in res["files"]) and (res["finished"] or not vm_busy(ref))
        if need_start:
            print("the earlier videos are finished: starting the job again for the new ones")
            while vm_busy(ref) == "uploading": print("  waiting for the current upload to end ..."); run_on(None, f"touch {WORK}/hold", 30); time.sleep(30)
            run_on(None, f'pkill -9 -f "[f]inish.sh"; pkill -9 -f "[b]ash {WORK}/job.sh"; pkill -9 -f "[s]leep 60"; rm -f {WORK}/done.flag {WORK}/post.done {WORK}/post.failed', 30)
            put_bytes(WORK + "/job.sh", make_script())
            put_bytes(WORK + "/test_crf.py", pathlib.Path("./build/ib/test_crf.py").read_text())
            had_watcher = "Y" in run_on(None, f"test -e {WORK}/finish.sh && echo Y", 30)[0]
            if start_job(ref): print("job RUNNING")
            else: print("job NOT running: run cell 4b"); return
            if had_watcher and not getattr(start_job, "_bh", False):
                run_on(None, f"cd {WORK}; nohup setsid bash {WORK}/finish.sh > {WORK}/finish.out 2>&1 < /dev/null & disown", 30)
        log(f"QUEUE {ref}: " + ", ".join(f"{r['name']} ({r['state']})" for r in res["files"]))
        print(f"queue now has {res['total']} video(s)")
        send_files(ref, send)
    finally:
        try: run_on(None, f"rm -f {WORK}/hold", 30)
        except Exception: pass

POST_PY = r'''
import os, re, sys, shutil, subprocess, time, pathlib, datetime, json
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import quote
from urllib.request import Request, urlopen

W = pathlib.Path(os.environ["WORK"]); OUT = W / "out"; UPD = W / "uploaded"; UPD.mkdir(exist_ok=True)
PAR_URL, PREFIX = os.environ["ORACLE_PAR_URL"], os.environ.get("ORACLE_PREFIX", "").strip("/")
ZIP = os.environ.get("ZIP_SERIES", "1") == "1"; VOL = os.environ.get("VOLUME_SIZE", "5900m")
MAXB = int(os.environ.get("MAX_ZIP_MB", "10000")) * 1024 * 1024; PAR = max(1, int(os.environ.get("UPLOAD_PARALLEL", "2")))
SEND_LOGS = os.environ.get("UPLOAD_LOGS", "1") == "1"; VMREF = re.sub(r"[^A-Za-z0-9_-]+", "_", os.environ.get("VM_REF", "vm"))[:30]
VIDEO = (".mp4", ".mkv", ".avi", ".mov", ".wmv", ".flv", ".webm", ".m4v"); SUBS = (".srt", ".ass", ".vtt", ".sub")
SKIP = (".part", ".tmp", ".nfo", ".txt", ".exe", ".url")

def log(m):
    line = f"{datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%d %H:%M:%S')} | {m}"
    print(line, flush=True)
    for n in ("post.log", "events.log"):
        try:
            with open(W / n, "a") as fh: fh.write(line + "\n")
        except OSError: pass

def nkey(s): return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", s)]
def natsorted(a): return sorted(a, key=nkey)
def dir_size(p): return sum(os.path.getsize(os.path.join(d, f)) for d, _, fs in os.walk(p) for f in fs)

def find_7z():
    for n in ("7z", "7zz", "7za"):
        if shutil.which(n): return n
    sudo = [] if os.geteuid() == 0 else ["sudo", "-n"]
    subprocess.run(sudo + ["apt-get", "install", "-y", "-qq", "p7zip-full"], capture_output=True)
    for n in ("7z", "7zz", "7za"):
        if shutil.which(n): return n
    return None

def zip_group(z7, name, paths):
    gdir = OUT / name; gdir.mkdir(exist_ok=True)
    move = list(paths)
    for p in paths:
        for e in SUBS:
            s = os.path.splitext(p)[0] + e
            if os.path.exists(s) and s not in move: move.append(s)
    for p in move:
        dst = gdir / os.path.basename(p)
        if str(dst) != p and not dst.exists(): shutil.move(p, dst)
    size = dir_size(gdir)
    cmd = [z7, "a", "-mx0", "-mmt=on", f"{name}.zip", name]
    if size > MAXB: cmd.insert(2, f"-v{VOL}")
    log(f"ZIP {name} | {len(paths)} video(s) | {size / 1e9:.2f} GB" + (f" | split {VOL}" if size > MAXB else ""))
    r = subprocess.run(cmd, cwd=OUT, capture_output=True, text=True)
    if r.returncode != 0:
        log(f"ZIP FAILED {name}: {(r.stdout + r.stderr)[-200:]} (files put back, uploaded as .mkv)")
        for p in move:
            b = gdir / os.path.basename(p)
            if b.exists(): shutil.move(str(b), p)
        shutil.rmtree(gdir, ignore_errors=True)
        for f in OUT.glob(f"{name}.zip*"): f.unlink()
        return
    shutil.rmtree(gdir)

def zip_step():
    z7 = find_7z()
    if not z7: log("7z is not available (no sudo?): skipping the zip step, uploading the .mkv files"); return
    vids = natsorted(str(p) for p in OUT.iterdir() if p.is_file() and p.name.lower().endswith(VIDEO))
    rx = re.compile(r"(?i)(?:^(.*?)[.\s_-]+)?S(\d{1,2})(?:[EX\-]|\b)")
    groups = defaultdict(list)
    for v in vids:
        m = rx.search(os.path.basename(v))
        if m:
            t = re.sub(r"[\W_]+", " ", re.sub(r"['\u2019]", "", m.group(1) or "Season")).strip().lower()
            groups[f"{t}_S{m.group(2)}"].append(v)
    for k in natsorted(groups):
        vs = natsorted(groups[k])
        if len(vs) > 3: zip_group(z7, os.path.splitext(os.path.basename(vs[0]))[0], vs)

def root_folder():
    return PREFIX

def upload(path, folder):
    name = os.path.basename(path)
    if (UPD / name).exists(): return True
    url = PAR_URL.rstrip("/") + "/" + quote((folder + "/" if folder else "") + name)
    size = os.path.getsize(path) / 1e6
    for a in range(1, 4):
        log(f"UPLOADING {name} ({size:.0f} MB) attempt {a}")
        t0 = time.time()
        r = subprocess.run(["curl", "-g", "-sS", "--fail", "-T", path, url], capture_output=True, text=True)
        if r.returncode == 0:
            (UPD / name).write_text(str(int(time.time()))); log(f"UPLOADED {name} | {size / max(time.time() - t0, 1):.1f} MB/s"); return True
        log(f"UPLOAD FAILED {name}: curl exit {r.returncode} {(r.stderr or '').replace(PAR_URL, '<PAR>')[-150:]}"); time.sleep(15 * a)
    return False

def upload_logs(folder):
    """ONE text file with every log + the last status line of every video."""
    parts = []
    for n in ("events.log", "post.log", "encode.log", "test.log", "ffmpeg_full.log", "job.log"):
        p = W / n
        try:
            if p.exists() and p.stat().st_size: parts.append(f"===== {n} =====\n" + p.read_text(errors="replace"))
        except OSError: pass
    stat = []
    for p in sorted((W / "status").glob("*.txt")):
        try: stat.append(f"{p.stem}: {p.read_text(errors='replace').strip()}")
        except OSError: pass
    if stat: parts.append("===== status of every video =====\n" + "\n".join(stat))
    f = W / f"logs_{VMREF}_{time.strftime('%Y%m%d-%H%M%S', time.gmtime())}.txt"
    f.write_text("\n\n".join(parts) or "no logs found")
    return upload(str(f), folder)

log("POST START | zip " + ("on" if ZIP else "off") + " | upload to Oracle")
if ZIP: zip_step()
files = natsorted(str(p) for p in OUT.iterdir() if p.is_file() and not p.name.lower().endswith(SKIP)) if OUT.exists() else []
folder = root_folder()
log(f"{len(files)} file(s) to upload" + (f" into folder {folder}" if folder else ""))
with ThreadPoolExecutor(max_workers=PAR) as ex: ok = list(ex.map(lambda f: upload(f, folder), files))
bad = [os.path.basename(f) for f, g in zip(files, ok) if not g]
log(("POST FAILED for: " + ", ".join(bad)) if bad else "POST DONE: everything is uploaded")
if SEND_LOGS:
    log("LOGS UPLOADED" if upload_logs(folder) else "LOG UPLOAD FAILED (the logs stay on the VM)")
(W / ("post.failed" if bad else "post.done")).write_text("\n".join(bad) if bad else "ok")      # written LAST: cell 5 may pause the VM only after this
'''

FINISH_SH = r'''#!/bin/bash
# waits for the encode to end (done.flag), or for job.sh to have died, then uploads and (if everything went well) pauses the VM
cd __WORK__
seen=0; gone=0
while true; do
  [ -e __WORK__/done.flag ] && break
  if pgrep -f "[b]ash __WORK__/job.sh" >/dev/null; then seen=1; gone=0
  elif [ $seen = 1 ]; then gone=$((gone+1)); [ $gone -ge 6 ] && break; fi
  sleep 20
done
. __WORK__/.bh_env
python3 __WORK__/post.py >> __WORK__/post.out 2>&1
if [ -e __WORK__/done.flag ] && [ -e __WORK__/post.done ] && [ -z "$(find __WORK__/hold -mmin -10 2>/dev/null)" ]; then
  __PAUSE__
fi
'''

def install_post(vmid):
    """Write the upload files on the VM and start the watcher. Runs right BEFORE the encode job starts. Returns True if the watcher runs."""
    wake_vm(vmid)
    if "BUSY" in run_on(None, "pgrep -f '[p]ost.py' >/dev/null && echo BUSY", 30)[0]:
        return True                                         # an upload is running right now: leave it alone
    env_txt = "".join(f"export {k}={shlex.quote(str(v))}\n" for k, v in dict(
        WORK=WORK, ORACLE_PAR_URL=ORACLE_PAR_URL, ORACLE_PREFIX=ORACLE_PREFIX, ZIP_SERIES="1" if ZIP_SERIES else "0", VOLUME_SIZE=VOLUME_SIZE,
        MAX_ZIP_MB=MAX_ZIP_MB, UPLOAD_PARALLEL=UPLOAD_PARALLEL, UPLOAD_LOGS="1" if UPLOAD_LOGS else "0", VM_REF=str(vmid)).items())
    put_bytes(WORK + "/.bh_env", env_txt); run_on(None, f"chmod 600 {WORK}/.bh_env", 30)
    put_bytes(WORK + "/post.py", POST_PY)
    put_bytes(WORK + "/stop.sh", "#!/bin/bash\ntrue\n")          # job.sh runs stop.sh when the encode ends: it must NOT pause the VM before the upload
    pause = "true"
    if STOP_AFTER_UPLOAD and os.environ.get("AVR_TOKEN"):
        have = run_on(None, 'test -x "$HOME/.local/bin/avr" && test -e "$HOME/.avr_env" && echo HAVE', 30)[0]
        if "HAVE" not in have:
            rc, _, al = avr("vm", "bootstrap", str(vmid), "--install-avr", "-i", str(KEY), *ORG, timeout=600)
            if rc != 0: print("could not install avr on the VM (it will pause at its TTL / from cell 5 instead):", al[-200:])
            else:
                put_bytes(WORK[:-len("/work")] + "/.avr_env", f"export AVR_TOKEN={shlex.quote(os.environ['AVR_TOKEN'])}\n" + (f"export AVR_ORG={shlex.quote(AVR_ORG)}\n" if AVR_ORG else ""))
                run_on(None, "chmod 600 ~/.avr_env", 30); have = "HAVE"
        if "HAVE" in have:
            pause = f'. "$HOME/.avr_env"; sleep 5; "$HOME/.local/bin/avr" vm pause {shlex.quote(str(vmid))} >/dev/null 2>&1'
    elif STOP_AFTER_UPLOAD:
        print("No API key in AVR_TOKEN: the VM will not pause itself; cell 5 pauses it when the uploads are done (or the TTL does).")
    put_bytes(WORK + "/finish.sh", FINISH_SH.replace("__WORK__", WORK).replace("__PAUSE__", pause))
    out, _ = run_on(None, f"pkill -f '[f]inish.sh'; rm -f {WORK}/post.done {WORK}/post.failed; cd {WORK}; "
                          f"nohup setsid bash {WORK}/finish.sh > {WORK}/finish.out 2>&1 < /dev/null & disown; sleep 2; "
                          f"pgrep -f '[f]inish.sh' >/dev/null && echo WATCHING", 60)
    ok = "WATCHING" in out
    print("upload watcher installed on the VM (it works even if Colab disconnects)" if ok else "WARNING: the upload watcher did NOT start: " + out[-200:])
    if ok: log(f"UPLOAD WATCHER installed on {vmid} (zip={ZIP_SERIES}, logs={UPLOAD_LOGS}, stop_after={STOP_AFTER_UPLOAD})")
    return ok

# hook it into every job start (cell 3 launch, 4b restart, 4d re-encode, cell 5 auto-restart): the watcher is installed BEFORE the encode runs
if not getattr(start_job, "_bh", False): _start_job_orig = start_job
def start_job(vmid):
    if not install_post(vmid): raise RuntimeError("upload watcher not installed: not starting the encode without it (fix the message above and run cell 4b)")
    return _start_job_orig(vmid)
start_job._bh = True

# cell 5 / 7 must not pause the VM while the upload is still running
if not getattr(stop_vm, "_bh", False): _stop_vm_orig = stop_vm
def stop_vm(ref):
    if vm_state(ref) == "RUNNING":
        out, _ = run_on(None, f"[ -e {WORK}/finish.sh ] && [ ! -e {WORK}/post.done ] && [ ! -e {WORK}/post.failed ] && echo BLOCK || echo OK", 30)
        if "BLOCK" in out: return "uploads are still running on the VM: NOT pausing it yet (it pauses itself when they finish)"
    return _stop_vm_orig(ref)
stop_vm._bh = True


FETCH_PY = r'''
import os, re, json, time, fcntl, shutil, pathlib, subprocess
W = pathlib.Path(__file__).resolve().parent
EXTS = (".mp4", ".mkv", ".avi", ".mov", ".wmv", ".flv", ".webm", ".mpeg", ".mpg", ".m4v")
def rd(p):
    try: return p.read_text()
    except OSError: return ""
def ev(m):
    line = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime()) + " | " + m
    print(line, flush=True)
    with open(W / "events.log", "a") as fh: fh.write(line + "\n")

for script in sorted((W / "scripts").glob("*.py")):
    mark = script.with_suffix(".done")
    if mark.exists(): continue
    inc = W / "incoming" / script.stem; inc.mkdir(parents=True, exist_ok=True)
    # Colab / Kaggle folders do not exist on the VM: point them at our own folder
    code = re.sub(r"/(?:kaggle/working|content/drive/MyDrive|content)(?=[/\"'])", str(inc), script.read_text())
    run = inc.parent / (script.stem + "_run.py"); run.write_text(code)
    for attempt in range(1, 4):
        ev(f"SCRIPT {script.name} attempt {attempt}")
        rc = subprocess.run(["python3", "-u", str(run)], cwd=inc).returncode
        if rc == 0: break
        time.sleep(30)
    if rc != 0:
        ev(f"FAILED SCRIPT {script.name} (exit {rc}): nothing from it is encoded, see job.log"); continue
    found = sorted(p for p in inc.rglob("*") if p.is_file() and p.suffix.lower() in EXTS)
    if not found: ev(f"FAILED SCRIPT {script.name}: it downloaded no videos")
    with open(W / "queue.lock", "a") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        names = [n for n in rd(W / "files.txt").splitlines() if n.strip()]
        links = [l for l in rd(W / "links.tsv").splitlines() if l.strip()]
        meta = json.loads(rd(W / "meta.json") or "[]")
        stems = {m["stem"] for m in meta}
        for p in found:
            base = re.sub(r"[\t\n]", "_", p.stem); stem, k = base, 2
            while stem in stems: stem = f"{base}_{k}"; k += 1
            name = stem + p.suffix
            stems.add(stem); names.append(name); links.append(name + "\tlocal-file")
            meta.append({"name": name, "stem": stem, "mtime": p.stat().st_mtime})
            shutil.move(str(p), W / "in" / name)
            ev(f"DOWNLOADED {name}")
        (W / "files.txt").write_text("\n".join(names))
        (W / "links.tsv").write_text("\n".join(links))
        (W / "meta.json").write_text(json.dumps(meta))
    mark.write_text("ok")
'''

def is_script(text):
    if not re.search(r"^(?:import \w|from [\w.]+ import )", text, re.M): return False
    compile(text, "links.txt", "exec")      # a broken script fails the build here, not on the VM
    return True

def main():
    if not AVR_TOKEN: sys.exit("missing secret AVR_TOKEN")
    if not ORACLE_PAR_URL.startswith("https://"): sys.exit("missing secret ORACLE_PAR_URL")
    os.environ["AVR_TOKEN"] = AVR_TOKEN
    if AVR_ORG: os.environ["AVR_ORG"] = AVR_ORG
    text = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else LINKS_FILE).read_text(encoding="utf-8-sig").replace("\r\n", "\n")
    script = is_script(text)
    recs = [] if script else parse_links(text)
    if BATCH_COUNT: recs = recs[:BATCH_COUNT]
    for r in recs: r["mtime"] = time.time()
    if not script and not recs: sys.exit("links file has no links and is not a Python script")
    rc, _, al = avr("auth", "status")
    if rc != 0: sys.exit("avr sign-in failed: " + al[-300:])
    ensure_key()
    ref = SANDBOX or VM_NAME
    if vm_info(ref) and not flag("DISCARD_OLD", False):
        wake_vm(ref)
        if vm_busy(ref) and not flag("REPLACE_RUNNING", False): sys.exit("the VM is still encoding / uploading. Nothing was touched.")
        out, _ = run_on(None, f"cd {WORK} 2>/dev/null && ls out/* >/dev/null 2>&1 && [ ! -e post.done ] && echo UNSENT", 30)
        if "UNSENT" in out: sys.exit("the last batch has results that were not uploaded. Set DISCARD_OLD=1 to delete them.")

    global launch_vm
    original = launch_vm
    def launch_with_scripts(queued):
        # upload fetch.py + the script just before the job starts
        global start_job
        inner = start_job
        def start_after_files(vmid):
            run_on(wake_vm(vmid), f"rm -rf {WORK}/scripts {WORK}/incoming {WORK}/fetch.log", 60)
            put_bytes(WORK + "/fetch.py", FETCH_PY)
            if script: put_bytes(WORK + "/scripts/links.py", text)
            return inner(vmid)
        start_job = start_after_files
        try: return original(queued)
        finally: start_job = inner
    launch_vm = launch_with_scripts

    print("download script detected: the VM will run it" if script else f"{len(recs)} link(s)")
    send_new_batch(recs)
    wake_vm(ref)
    out, _ = run_on(None, f"pgrep -f '[f]inish.sh' >/dev/null && echo WATCHING", 30)
    if "WATCHING" not in out: sys.exit("launch did not complete: no upload watcher on the VM (see messages above)")
    print(f"\nThe VM now works on its own and uploads to Oracle under {ORACLE_PREFIX}/")

if __name__ == "__main__":
    main()
