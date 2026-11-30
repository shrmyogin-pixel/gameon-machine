"""RunPod voice cloning for movie mode: `python -m clipper runpod check | push-worker | voice`.

Only the voiceover is made on RunPod; footage, rendering (1080x1920, h264_qsv, one render) and review stay on this PC.
`voice` is meant to be [movie] voice_clone_command: it syncs your voice sample and one script to your network volume
with rclone, waits for pod/voice_worker.py (running on a GPU Pod YOU start and stop) to answer, downloads the .wav and
removes the job's files. If anything fails, movie-tts falls back to edge-tts.

This file never creates, starts, stops or deletes a Pod or volume: nothing here starts billing.
Settings come from .env (never printed, never put on a command line):
    RUNPOD_API_KEY, RUNPOD_S3_ACCESS_KEY, RUNPOD_S3_SECRET_KEY, RUNPOD_VOLUME_ID, RUNPOD_DATACENTER
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

from .config import PROJECT_ROOT, get_env_key
from .proc import BELOW_NORMAL_PRIORITY_CLASS, CREATE_NO_WINDOW

log = logging.getLogger("clipper")

API = "https://api.runpod.io/v2"
NAMES = ("RUNPOD_API_KEY", "RUNPOD_S3_ACCESS_KEY", "RUNPOD_S3_SECRET_KEY", "RUNPOD_VOLUME_ID", "RUNPOD_DATACENTER")
STORAGE = NAMES[1:]
ROOT = "movie-voice"                     # the only folder on the volume this helper touches
WORKER = PROJECT_ROOT / "pod" / "voice_worker.py"
POLL_SECONDS = 10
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


def api_volumes(key: str, timeout: float = 20) -> list[dict]:
    """Read-only: the account's network volumes."""
    req = urllib.request.Request(f"{API}/network-volumes", headers={"Authorization": f"Bearer {key}",
                                                                    "User-Agent": "gameon-clipper/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read()).get("networkVolumes") or []
    except urllib.error.HTTPError as exc:
        raise RunpodError(f"RunPod API answered HTTP {exc.code}" + (" (check the key and its scopes)" if exc.code in (401, 403) else ""))
    except (OSError, ValueError) as exc:
        raise RunpodError(f"RunPod API not reachable ({type(exc).__name__})")


def check() -> int:
    """Print what is set up. 0 only when the API key and the volume storage both answered."""
    ok = True
    print(f"rclone: {find_rclone() or 'NOT INSTALLED'}")
    for name in NAMES:
        print(f"{name}: {'set' if get_env_key(name) else 'not set'}")
    try:
        volumes = api_volumes(values(("RUNPOD_API_KEY",))["RUNPOD_API_KEY"])
        print(f"RunPod API: connected, {len(volumes)} network volume(s)")
        for vol in volumes:
            print(f"  {vol.get('id')}  {vol.get('name')}  {vol.get('size')} GB  {vol.get('dataCenter')}")
    except RunpodError as exc:
        ok = False
        print(f"RunPod API: NOT VERIFIED: {exc}")
    try:
        v = values()
        rclone(["lsf", f"runpod:{v['RUNPOD_VOLUME_ID']}", "--max-depth", "1"], v, timeout=90)
        print("Volume storage (rclone): connected")
    except RunpodError as exc:
        ok = False
        print(f"Volume storage (rclone): NOT VERIFIED: {exc}")
    return 0 if ok else 1


def push_worker() -> int:
    v = values()
    rclone(["copyto", WORKER, remote(v, WORKER.name)], v)
    print(f"Copied {WORKER.name} to the volume. On the Pod: python /workspace/{ROOT}/{WORKER.name}")
    return 0


def clone(ref: Path, text_file: Path, out: Path, wait: float = WAIT_SECONDS, poll: float = POLL_SECONDS) -> None:
    """One voiceover in the sample's voice, made by the Pod worker. Raises RunpodError."""
    v = values()
    for f in (ref, text_file):
        if not f.is_file():
            raise RunpodError(f"{f.name} not found")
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


def run(args) -> int:
    try:
        if args.action == "check":
            return check()
        if args.action == "push-worker":
            return push_worker()
        if not (args.ref and args.text_file and args.out):
            print("runpod voice needs --ref, --text-file and --out")
            return 2
        clone(Path(args.ref), Path(args.text_file), Path(args.out))
        return 0
    except RunpodError as exc:
        print(f"runpod: {exc}")
        return 1
