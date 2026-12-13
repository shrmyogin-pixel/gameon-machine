"""RunPod for movie mode: `python -m clipper runpod check | push-worker | voice`, and optional NVENC rendering.

Scripts, footage, QA and review always stay on this PC. Two things can be offloaded to a Pod running
pod/voice_worker.py: the cloned voiceover, and (with [movie] render_on = "runpod") the final FFmpeg render. Both first
look for the worker's heartbeat on the volume, so with no Pod nothing waits: edge-tts and local h264_qsv are used.

`voice` is meant to be [movie] voice_clone_command: it syncs your voice sample and one script to your network volume
with rclone, waits for pod/voice_worker.py (running on a GPU Pod YOU start and stop) to answer, downloads the .wav and
removes the job's files. If anything fails, movie-tts falls back to edge-tts.

This file never creates, starts, stops or deletes a Pod or volume: nothing here starts billing. (pod_session.py does,
and only for the batch Pod it created itself; see its docstring.)
Settings come from .env (never printed, never put on a command line):
    RUNPOD_API_KEY, RUNPOD_S3_ACCESS_KEY, RUNPOD_S3_SECRET_KEY, RUNPOD_VOLUME_ID, RUNPOD_DATACENTER
"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path

from .config import PROJECT_ROOT, get_env_key
from .proc import BELOW_NORMAL_PRIORITY_CLASS, CREATE_NO_WINDOW

log = logging.getLogger("clipper")

API = "https://api.runpod.io/v2"          # checked against the live API: /pods and /network-volumes answer 200
NAMES = ("RUNPOD_API_KEY", "RUNPOD_S3_ACCESS_KEY", "RUNPOD_S3_SECRET_KEY", "RUNPOD_VOLUME_ID", "RUNPOD_DATACENTER")
STORAGE = NAMES[1:]
ROOT = "movie-voice"                     # the only folder on the volume this helper touches
WORKER = PROJECT_ROOT / "pod" / "voice_worker.py"
STARTER = PROJECT_ROOT / "pod" / "start_worker.sh"
POLL_SECONDS = 10
BEAT_FRESH = 120                         # a heartbeat older than this means no worker
BEAT_LOST = 180                          # while waiting for a render
RENDER_WAIT = 900
FONTS = ("impact.ttf", "seguibl.ttf", "arial.ttf", "arialbd.ttf")      # the fonts the movie captions name
QUICK = ["--retries", "1", "--low-level-retries", "1", "--contimeout", "10s", "--timeout", "20s"]
WAIT_SECONDS = 840                       # below [movie] voice_clone_timeout


class RunpodError(Exception):
    pass


def find_rclone() -> str | None:
    found = shutil.which("rclone")
    if found:
        return found
    winget = Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft" / "WinGet"      # before PATH is refreshed
    for pattern in ("Links/rclone.exe", "Packages/Rclone.Rclone_*/*/rclone.exe"):
        hits = sorted(winget.glob(pattern))
        if hits:
            return str(hits[-1])
    return None


def values(names: tuple = STORAGE) -> dict:
    got = {n: get_env_key(n) for n in names}
    missing = [n for n, v in got.items() if not v]
    if missing:
        raise RunpodError("not set in .env: " + ", ".join(missing))
    return got


def rclone_env(v: dict) -> dict:
    """An rclone remote called `runpod` defined only in the child's environment: no config file, no keys in argv."""
    dc = v["RUNPOD_DATACENTER"].upper()
    remote = {"TYPE": "s3", "PROVIDER": "Other", "ACCESS_KEY_ID": v["RUNPOD_S3_ACCESS_KEY"],
              "SECRET_ACCESS_KEY": v["RUNPOD_S3_SECRET_KEY"], "REGION": dc,
              "ENDPOINT": f"https://s3api-{dc.lower()}.runpod.io/", "NO_CHECK_BUCKET": "true",
              "SIGN_ACCEPT_ENCODING": "false"}                      # RunPod answers 403 SignatureDoesNotMatch otherwise
    return {**os.environ, **{f"RCLONE_CONFIG_RUNPOD_{k}": val for k, val in remote.items()}}


def rclone(args: list, v: dict, timeout: float = 300) -> str:
    exe = find_rclone()
    if not exe:
        raise RunpodError("rclone is not installed (winget install Rclone.Rclone)")
    flags = (CREATE_NO_WINDOW | BELOW_NORMAL_PRIORITY_CLASS) if sys.platform == "win32" else 0
    try:
        done = subprocess.run([exe, *map(str, args)], env=rclone_env(v), capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=timeout, creationflags=flags)
    except subprocess.TimeoutExpired:
        raise RunpodError(f"rclone {args[0]} timed out")
    if done.returncode != 0:
        raise RunpodError(f"rclone {args[0]} failed (exit {done.returncode}): {done.stderr.strip()[-250:]}")
    return done.stdout


def remote(v: dict, *parts: str) -> str:
    return "/".join([f"runpod:{v['RUNPOD_VOLUME_ID']}", ROOT, *parts])


def worker_status(v: dict) -> dict | None:
    """The worker's heartbeat when it is fresh, else None (no Pod, no worker, or storage unreachable). Quick."""
    try:
        # Age from the storage server's modification time, not the Pod's own clock, which need not match this PC's.
        listing = json.loads(rclone(["lsjson", remote(v, "heartbeat.json"), *QUICK], v, timeout=45))
        stamp = datetime.fromisoformat(listing[0]["ModTime"].replace("Z", "+00:00"))
        if abs((datetime.now(timezone.utc) - stamp).total_seconds()) >= BEAT_FRESH:
            return None
        return json.loads(rclone(["cat", remote(v, "heartbeat.json"), *QUICK], v, timeout=45))
    except (RunpodError, ValueError, KeyError, TypeError, IndexError):
        return None


def _as_list(data, key: str) -> list[dict]:
    """The API answers an object; a bare list is accepted too."""
    data = data.get(key) if isinstance(data, dict) else data
    return [d for d in data if isinstance(d, dict)] if isinstance(data, list) else []


def api_volumes(key: str, timeout: float = 20) -> list[dict]:
    """Read-only: the account's network volumes."""
    req = urllib.request.Request(f"{API}/network-volumes", headers={"Authorization": f"Bearer {key}",
                                                                    "User-Agent": "gameon-clipper/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return _as_list(json.loads(resp.read()), "networkVolumes")
    except urllib.error.HTTPError as exc:
        raise RunpodError(f"RunPod API answered HTTP {exc.code}" + (" (check the key and its scopes)" if exc.code in (401, 403) else ""))
    except (OSError, ValueError) as exc:
        raise RunpodError(f"RunPod API not reachable ({type(exc).__name__})")


def api_pods(key: str, timeout: float = 20) -> list[dict]:
    """Read-only: the account's Pods, so `check` can say what is billing."""
    req = urllib.request.Request(f"{API}/pods", headers={"Authorization": f"Bearer {key}", "User-Agent": "gameon-clipper/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return _as_list(json.loads(resp.read()), "pods")
    except urllib.error.HTTPError as exc:
        raise RunpodError(f"RunPod API answered HTTP {exc.code}")
    except (OSError, ValueError, AttributeError) as exc:
        raise RunpodError(f"RunPod API not reachable ({type(exc).__name__})")


def pod_lines(pods: list[dict]) -> list[str]:
    running = [p for p in pods if (p.get("desiredStatus") or p.get("status")) in ("RUNNING", "STARTING", "PROVISIONING")]
    if not running:
        return [f"Pods: none running ({len(pods)} stopped or ended). The network volume still bills while it exists."]
    return [f"Pods: {len(running)} RUNNING AND BILLING - stop in the console when you are done:"] + [
        f"  {p.get('id')}  {p.get('name')}  {p.get('desiredStatus') or p.get('status')}"
        + (f"  ${p.get('costPerHr') or p.get('cost')}/hr" if p.get("costPerHr") or p.get("cost") else "")
        for p in running]


def check() -> int:
    """Print what is set up. 0 when the volume storage answered; the API listings are extra information only."""
    ok = True
    print(f"rclone: {find_rclone() or 'NOT INSTALLED'}")
    for name in NAMES:
        print(f"{name}: {'set' if get_env_key(name) else 'not set'}")
    try:
        volumes = api_volumes(values(("RUNPOD_API_KEY",))["RUNPOD_API_KEY"])
        print(f"RunPod API: connected, {len(volumes)} network volume(s)")
        for vol in volumes:
            print(f"  {vol.get('id')}  {vol.get('name')}  {vol.get('size')} GB  {vol.get('dataCenterId') or vol.get('dataCenter')}")
    except RunpodError as exc:
        print(f"RunPod API: not read ({exc}); it only lists volumes and Pods, rendering does not need it")
    try:
        print("\n".join(pod_lines(api_pods(values(("RUNPOD_API_KEY",))["RUNPOD_API_KEY"]))))
    except RunpodError as exc:
        print(f"Pods: not read ({exc})")
    try:
        v = values()
        rclone(["lsf", f"runpod:{v['RUNPOD_VOLUME_ID']}", "--max-depth", "1"], v, timeout=90)
        print("Volume storage (rclone): connected")
    except RunpodError as exc:
        ok = False
        print(f"Volume storage (rclone): NOT VERIFIED: {exc}")
    if ok:
        beat = worker_status(values())
        print("Pod worker: " + (f"running (NVENC {'yes' if beat.get('nvenc') else 'no'}, voice cloning "
                                f"{'yes' if beat.get('voice') else 'no'})" if beat else "not running (movie mode works locally)"))
    return 0 if ok else 1


def push_worker() -> int:
    v = values()
    with tempfile.TemporaryDirectory() as tmp:
        starter = Path(tmp) / STARTER.name                      # bash cannot run Windows line endings
        starter.write_bytes(STARTER.read_bytes().replace(bytes([13, 10]), bytes([10])))
        for source in (WORKER, starter):
            rclone(["copyto", source, remote(v, source.name)], v)
    print(f"Copied {WORKER.name} and {STARTER.name} to the volume. On the Pod: bash /workspace/{ROOT}/{STARTER.name}")
    return 0


def clone(ref: Path, text_file: Path, out: Path, wait: float = WAIT_SECONDS, poll: float = POLL_SECONDS) -> None:
    """One voiceover in the sample's voice, made by the Pod worker. Raises RunpodError."""
    v = values()
    for f in (ref, text_file):
        if not f.is_file():
            raise RunpodError(f"{f.name} not found")
    if not (worker_status(v) or {}).get("voice"):          # nothing is uploaded and nothing waits
        raise RunpodError("no Pod worker with voice cloning is running")
    job = uuid.uuid4().hex[:16]
    jobs, results = remote(v, "jobs", job), remote(v, "results", job)
    with tempfile.TemporaryDirectory() as tmp:
        stage = Path(tmp) / "job"
        stage.mkdir()
        shutil.copyfile(ref, stage / "voice.wav")
        shutil.copyfile(text_file, stage / "script.txt")
        ready = Path(tmp) / "ready"
        ready.write_text("1", encoding="ascii")
        try:
            rclone(["sync", stage, jobs], v)               # this job's own folder: sync never touches anything else
            rclone(["copyto", ready, f"{jobs}/ready"], v)  # last, so the worker never reads half a job
            deadline = time.monotonic() + wait
            while True:
                names = rclone(["lsf", results], v, timeout=90).split()
                if "error.txt" in names:
                    raise RunpodError("the Pod worker failed: " + rclone(["cat", f"{results}/error.txt"], v)[-250:])
                if "done" in names:
                    break
                if time.monotonic() >= deadline:
                    raise RunpodError("no answer from the Pod: is it running, with voice_worker.py started?")
                time.sleep(poll)
            rclone(["copyto", f"{results}/voice.wav", out], v)
        finally:                                           # your voice sample does not stay on the volume
            for path in (f"{jobs}/ready", f"{jobs}/voice.wav", f"{jobs}/script.txt", f"{results}/done",
                         f"{results}/voice.wav", f"{results}/error.txt"):
                try:
                    rclone(["deletefile", path], v, timeout=60)
                except RunpodError:
                    pass                                   # it was never there


# ------------------------------------------------------------------ rendering on the Pod
def build_bundle(stage: Path, args: list, encoder: str, ass: Path, total: float) -> None:
    """Copy every input of the local ffmpeg command into `stage` and write manifest.json with the same command for the
    Pod: relative paths, the Pod's NVENC settings, nothing else changed."""
    from .render import ENCODER_ARGS, FONT_DIRS, _fp
    (stage / "in").mkdir(parents=True)
    (stage / "fonts").mkdir()
    shutil.copyfile(ass, stage / "captions.ass")
    for name in FONTS:
        source = Path(FONT_DIRS) / name
        if source.is_file():
            shutil.copyfile(source, stage / "fonts" / name)
    out: list[str] = []
    copied: dict[str, str] = {}
    for i, arg in enumerate(args):
        if i and str(args[i - 1]) == "-i":
            source = Path(arg)
            if str(source) not in copied:
                copied[str(source)] = f"in/{len(copied):02d}{source.suffix.lower()}"
                shutil.copyfile(source, stage / copied[str(source)])
            out.append(copied[str(source)])
        else:
            out.append(str(arg))
    graph = out.index("-filter_complex") + 1
    for local, there in ((_fp(ass), "captions.ass"), (_fp(Path(FONT_DIRS)), "fonts")):
        if local not in out[graph]:
            raise RunpodError("the filter graph does not look as expected")
        out[graph] = out[graph].replace(local, there)
    start = out.index("-c:v") + 1
    out[start:start + 1 + len(ENCODER_ARGS[encoder])] = ["h264_nvenc", *ENCODER_ARGS["h264_nvenc"]]
    (stage / "manifest.json").write_text(json.dumps({"version": 1, "args": out, "seconds": total}), encoding="utf-8")


def check_output(cfg, clip: Path, total: float) -> None:
    """The downloaded MP4 must be what was asked for before it replaces a local render."""
    from .render import _ffmpeg_out
    _, info = _ffmpeg_out(cfg, ["-i", clip], timeout=60)
    length = re.search(r"Duration: (\d+):(\d+):([\d.]+)", info)
    seconds = int(length[1]) * 3600 + int(length[2]) * 60 + float(length[3]) if length else 0.0
    if not (re.search(r"Video: h264\b.*\b1080x1920\b", info) and re.search(r"Audio:", info)
            and re.search(r"Video: .*\byuv420p", info)):
        raise RunpodError("the Pod's file is not a 1080x1920 H.264 video with sound")
    from .movie import MAX_SECONDS
    if not (abs(seconds - total) < 1.0 and seconds < MAX_SECONDS):
        raise RunpodError(f"the Pod's file is {seconds:.1f}s, expected {total:.1f}s")


def render(cfg, args: list, encoder: str, ass: Path, total: float, out: Path,
           wait: float = RENDER_WAIT, poll: float = POLL_SECONDS) -> str:
    """Run the prepared render on the Pod and download it to `out` -> the encoder used. Raises RunpodError at once
    when no worker with NVENC is running, so the caller renders locally."""
    v = values()
    if not (worker_status(v) or {}).get("nvenc"):
        raise RunpodError("no Pod worker with NVENC is running")
    job = uuid.uuid4().hex[:16]
    there, results = remote(v, "render", job), remote(v, "render_results", job)
    with tempfile.TemporaryDirectory() as tmp:
        stage = Path(tmp) / "bundle"
        stage.mkdir()
        build_bundle(stage, args, encoder, ass, total)
        ready = Path(tmp) / "ready"
        ready.write_text("1", encoding="ascii")
        try:
            rclone(["sync", stage, there], v, timeout=900)          # this job's own folder only
            rclone(["copyto", ready, f"{there}/ready"], v)
            deadline = time.monotonic() + wait
            alive = time.monotonic()
            while True:
                names = rclone(["lsf", results], v, timeout=90).split()
                if "error.txt" in names:
                    raise RunpodError("the Pod render failed: " + rclone(["cat", f"{results}/error.txt"], v)[-300:])
                if "done" in names:
                    break
                if worker_status(v):
                    alive = time.monotonic()
                if time.monotonic() - alive > BEAT_LOST or time.monotonic() >= deadline:
                    raise RunpodError("the Pod stopped answering during the render")
                time.sleep(poll)
            rclone(["copyto", f"{results}/clip.mp4", out], v, timeout=900)
            check_output(cfg, out, total)
        finally:
            for path in (there, results):
                try:
                    rclone(["delete", path], v, timeout=180)
                except RunpodError:
                    pass
    return "h264_nvenc"


def run(args) -> int:
    try:
        if args.action == "check":
            return check()
        if args.action == "push-worker":
            return push_worker()
        if args.action in ("up", "down", "status", "watch"):
            from . import pod_session
            from .config import load_config
            cfg = load_config()
            if args.action == "up":
                return pod_session.up(cfg)
            if args.action == "down":
                return 0 if pod_session.down(cfg) else 1
            if args.action == "watch":
                return pod_session.watch(cfg)
            return pod_session.status(cfg)
        if not (args.ref and args.text_file and args.out):
            print("runpod voice needs --ref, --text-file and --out")
            return 2
        clone(Path(args.ref), Path(args.text_file), Path(args.out))
        return 0
    except RunpodError as exc:
        print(f"runpod: {exc}")
        return 1
