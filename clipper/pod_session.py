"""Pod session for movie mode: `python -m clipper runpod up | down | status | watch`.

movie.bat calls `up` before the voiceovers and `down` when the batch ends (any way it ends), so voice cloning and the
NVENC render run on a Pod that exists only for that batch:

  up      creates a fresh GPU Pod on your network volume (so a stopped Pod that cannot restart is never the problem), starts
          pod/start_worker.sh inside it, waits for the worker's heartbeat, and retries another GPU / host when the worker
          has no NVENC. A worker you started yourself (fresh heartbeat) is used as it is and never terminated by us.
          It also starts a detached WATCHDOG process.
  down    TERMINATES the Pod this session created (container disk goes; the network volume with the voice engine stays) and
          reads it back to confirm. Safe to run twice.
  watch   the watchdog: terminates the Pod when the runtime cap or the spend cap is reached, or when the worker has been
          silent for `dead_minutes`. It is a separate process, so it still fires if movie.bat or this PC's Python crashes.
  status  what the session state file says, and what is billing.

Safety (all in config.toml [runpod]): max_minutes (default 90) and max_usd (default 2.00) are hard caps: the earlier one wins.
RunPod's own stop-after was never enforced, so the cap is enforced here. If the PC itself is switched off the watchdog dies
with it: `python -m clipper runpod check` and the console are the last resort, and the README says so.

Only Pods this module created are ever terminated: the session file records the id, and `down` refuses any other.
Settings in .env (never printed): RUNPOD_API_KEY, RUNPOD_VOLUME_ID, RUNPOD_DATACENTER (+ the S3 keys the heartbeat read needs).
"""
from __future__ import annotations

import json
import logging
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from . import runpod_helper as rh
from .config import Config, PROJECT_ROOT
from .proc import CREATE_NO_WINDOW

log = logging.getLogger("clipper")

DEFAULTS = {
    "auto": True,
    "gpus": ["NVIDIA L4", "NVIDIA GeForce RTX 5090", "NVIDIA GeForce RTX 4090"],      # the ones in EU-RO-1, where the volume is
    "image": "runpod/pytorch:1.0.2-cu1281-torch280-ubuntu2404",
    "disk_gb": 30,
    "max_minutes": 90,
    "max_usd": 2.00,
    "boot_timeout_minutes": 15,
    "nvenc_attempts": 4,
    "dead_minutes": 12,
}
STATE = "runpod_session.json"


def settings(cfg: Config | None) -> dict:
    return {**DEFAULTS, **((cfg.raw.get("runpod") if cfg is not None else None) or {})}


def state_path(cfg: Config | None) -> Path:
    base = cfg.data_dir if cfg is not None else PROJECT_ROOT / "data"
    return base / STATE


def read_state(cfg) -> dict | None:
    try:
        return json.loads(state_path(cfg).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def write_state(cfg, data: dict | None) -> None:
    path = state_path(cfg)
    if data is None:
        path.unlink(missing_ok=True)
        return
    path.write_text(json.dumps(data, indent=1), encoding="utf-8")


# ------------------------------------------------------------------ REST
def api(method: str, path: str, key: str, body: dict | None = None, timeout: float = 45):
    req = urllib.request.Request(f"{rh.API}{path}", method=method, headers={
        "Authorization": f"Bearer {key}", "User-Agent": "gameon-clipper/1.0", "Content-Type": "application/json",
        "Accept": "application/json"}, data=json.dumps(body).encode() if body is not None else None)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            return json.loads(raw) if raw.strip() else {}
    except urllib.error.HTTPError as exc:
        raise rh.RunpodError(f"RunPod API {method} {path.split('/')[1] if '/' in path else path} answered HTTP {exc.code}")
    except (OSError, ValueError) as exc:
        raise rh.RunpodError(f"RunPod API not reachable ({type(exc).__name__})")


def pod_body(s: dict, gpu: str, volume: str, datacenter: str, stamp: str) -> dict:
    """The create request: the same volume at /workspace, video + compute driver features (NVENC needs `video`), and the
    worker as the container's command, so nobody has to open a terminal."""
    return {
        "name": f"gameon-movie-{stamp}", "image": s["image"], "disk": int(s["disk_gb"]),
        "gpu": {"id": gpu, "count": 1, "minCudaVersion": "12.8"},
        "cloud": "SECURE", "dataCenterIds": [datacenter] if datacenter else [],
        "mounts": {"network": [{"volumeId": volume, "path": "/workspace"}]},
        "env": {"NVIDIA_DRIVER_CAPABILITIES": "compute,utility,video"},
        "args": json.dumps({"entrypoint": ["/bin/bash", "-c"],
                            "cmd": [f"bash /workspace/{rh.ROOT}/{rh.STARTER.name}"]}),
    }


def terminate(key: str, pod_id: str) -> bool:
    """Terminate and read back. True when the Pod is gone (or was already). Retries, because this is the money path."""
    for attempt in range(4):
        try:
            api("DELETE", f"/pods/{pod_id}", key)
        except rh.RunpodError as exc:
            if "HTTP 404" in str(exc):
                return True
            log.warning("runpod: terminate attempt %d failed: %s", attempt + 1, exc)
        try:
            api("GET", f"/pods/{pod_id}", key)
        except rh.RunpodError as exc:
            if "HTTP 404" in str(exc):
                return True
        time.sleep(3 * (attempt + 1))
    return False


def beat_now(v: dict) -> dict | None:
    return rh.worker_status(v)


def ended_marker(cfg: Config | None) -> Path:
    return state_path(cfg).with_name("runpod_last_end.json")


def live_beat(cfg: Config | None, v: dict, sleep=time.sleep) -> dict | None:
    """The worker's heartbeat, but not the leftover of a Pod this session ended a moment ago: that heartbeat looks fresh for
    up to BEAT_FRESH seconds, and `up` took it for a worker started by hand and started nothing (no cloned voice, no NVENC)."""
    beat = beat_now(v)
    if not beat:
        return None
    try:
        ended = float(json.loads(ended_marker(cfg).read_text(encoding="utf-8"))["at"])
    except (OSError, ValueError, KeyError, TypeError):
        return beat
    wait = ended + rh.BEAT_FRESH + 10 - time.time()
    if wait > 0:
        print(f"runpod: the heartbeat is from the Pod that was just ended; waiting {wait:.0f} s for it to clear")
        sleep(wait)
        return beat_now(v)
    return beat


# ------------------------------------------------------------------ up / down
def up(cfg: Config) -> int:
    s = settings(cfg)
    if not s["auto"]:
        print("runpod: [runpod] auto = false; not starting a Pod")
        return 0
    try:
        v = rh.values()
    except rh.RunpodError as exc:
        print(f"runpod: {exc}; the batch continues on this PC")
        return 1
    key = v["RUNPOD_API_KEY"] if "RUNPOD_API_KEY" in v else rh.values(("RUNPOD_API_KEY",))["RUNPOD_API_KEY"]
    old = read_state(cfg)
    if old:
        print(f"runpod: an earlier session ({old.get('pod_id')}) was left behind; ending it first")
        if not down(cfg, quiet=True):
            print("runpod: COULD NOT END THE EARLIER POD. Stop it in the console. Not starting another.")
            return 1
    if live_beat(cfg, v):
        print("runpod: a worker is already running (started by hand); using it and leaving it alone")
        return 0
    stamp = datetime.now().strftime("%m%d-%H%M")
    deadline_cap = time.time() + float(s["max_minutes"]) * 60
    kept: dict | None = None               # a worker that has voice but no NVENC: kept while a better host is looked for
    no_nvenc: list[str] = []               # GPU types whose host gave no NVENC: the next attempt tries another type first
    for attempt in range(int(s["nvenc_attempts"])):
        pod = place(s, key, v, stamp, no_nvenc)
        if pod is None:
            break
        state = {"pod_id": pod["id"], "created": time.time(), "cost_per_hr": float(pod.get("cost") or 1.0),
                 "gpu": (pod.get("gpu") or {}).get("id"), "max_minutes": float(s["max_minutes"]),
                 "max_usd": float(s["max_usd"]), "dead_minutes": float(s["dead_minutes"]), "owned": True}
        if kept is None:
            write_state(cfg, state)
            spawn_watchdog()
        beat = None
        boot_end = min(time.time() + float(s["boot_timeout_minutes"]) * 60, deadline_cap)
        while time.time() < boot_end:
            time.sleep(rh.POLL_SECONDS)
            beat = beat_now(v)
            if beat and beat.get("pod_id", pod["id"]) == pod["id"]:
                break
        if not beat:
            print(f"runpod: {pod['id']} started no worker in {s['boot_timeout_minutes']} min; ending it")
            terminate(key, pod["id"])
            if kept is None:
                write_state(cfg, None)
            continue
        print(f"runpod: worker up on {pod['id']}: NVENC {'yes' if beat.get('nvenc') else 'NO'}, "
              f"voice cloning {'yes' if beat.get('voice') else 'NO'}")
        if beat.get("nvenc"):
            if kept:
                terminate(key, kept["pod_id"])
            write_state(cfg, state if kept else read_state(cfg) or state)
            return 0
        if kept:                                                  # this one is no better: end it, keep the earlier
            terminate(key, pod["id"])
        else:
            kept = state
        no_nvenc.append(state["gpu"])
        print("runpod: this host has no NVENC; looking for another (the voice worker stays until one is found)")
    if kept:
        print("runpod: no NVENC host found; keeping the voice worker, the render runs on this PC")
        return 0
    print("runpod: no worker could be started; the batch continues on this PC (edge-tts voice, local render)")
    write_state(cfg, None)
    return 1


def gpu_order(gpus: list[str], no_nvenc: list[str]) -> list[str]:
    """The configured order, with the types whose host gave no NVENC moved to the back (a different type, then a new host)."""
    return [g for g in gpus if g not in no_nvenc] + [g for g in gpus if g in no_nvenc]


def place(s: dict, key: str, v: dict, stamp: str, no_nvenc: list[str] | None = None) -> dict | None:
    """Create a Pod on the first GPU type in the list that can be placed (a new host each time)."""
    for gpu in gpu_order(list(s["gpus"]), no_nvenc or []):
        try:
            pod = api("POST", "/pods", key, pod_body(s, gpu, v["RUNPOD_VOLUME_ID"], v["RUNPOD_DATACENTER"], stamp))
            if pod.get("id"):
                print(f"runpod: created {pod['id']} ({gpu}, ${pod.get('cost')}/h)")
                return pod
        except rh.RunpodError as exc:
            print(f"runpod: {gpu}: {exc}")
    return None


def down(cfg: Config, quiet: bool = False) -> bool:
    """Terminate the Pod this session created. True when nothing of ours is left running."""
    state = read_state(cfg)
    if not state:
        if not quiet:
            print("runpod: no session Pod to end")
        return True
    key = rh.values(("RUNPOD_API_KEY",))["RUNPOD_API_KEY"]
    spent = (time.time() - float(state.get("created", time.time()))) / 3600 * float(state.get("cost_per_hr", 0))
    if terminate(key, state["pod_id"]):
        write_state(cfg, None)
        try:
            ended_marker(cfg).write_text(json.dumps({"at": time.time()}), encoding="utf-8")
        except OSError:
            pass
        print(f"runpod: ended {state['pod_id']} (about ${spent:.2f} for this session; the network volume is kept)")
        return True
    print(f"runpod: COULD NOT CONFIRM {state['pod_id']} ended. Check the console NOW.")
    return False


def spawn_watchdog() -> None:
    try:
        subprocess.Popen([sys.executable, "-m", "clipper", "runpod", "watch"], cwd=str(PROJECT_ROOT),
                         creationflags=CREATE_NO_WINDOW | getattr(subprocess, "DETACHED_PROCESS", 0),
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError as exc:
        print(f"runpod: could not start the watchdog ({type(exc).__name__}); down at the end still ends the Pod")


def over_limits(state: dict, now: float, last_beat: float) -> str:
    """Why the session must end now ('' = carry on). Pure, so it can be tested."""
    minutes = (now - float(state["created"])) / 60
    if minutes >= float(state["max_minutes"]):
        return f"runtime cap {state['max_minutes']:.0f} min reached"
    spent = minutes / 60 * float(state["cost_per_hr"])
    if spent >= float(state["max_usd"]):
        return f"spend cap ${state['max_usd']:.2f} reached"
    if (now - last_beat) / 60 >= float(state["dead_minutes"]):
        return f"worker silent for {state['dead_minutes']:.0f} min"
    return ""


def watch(cfg: Config, interval: float = 30.0) -> int:
    """The watchdog loop. Exits when the session file is gone (down ran) or after it has ended the Pod."""
    key = rh.values(("RUNPOD_API_KEY",))["RUNPOD_API_KEY"]
    try:
        v = rh.values()
    except rh.RunpodError:
        v = None
    me = read_state(cfg)
    if not me:
        return 0
    last_beat = time.time()
    while True:
        state = read_state(cfg)
        if not state or state.get("pod_id") != me["pod_id"]:
            return 0
        if v and beat_now(v):
            last_beat = time.time()
        reason = over_limits(state, time.time(), last_beat)
        if reason:
            log.warning("runpod watchdog: %s; ending %s", reason, state["pod_id"])
            if terminate(key, state["pod_id"]):
                write_state(cfg, None)
            return 0
        time.sleep(interval)


def status(cfg: Config) -> int:
    state = read_state(cfg)
    if not state:
        print("runpod session: none")
    else:
        mins = (time.time() - float(state["created"])) / 60
        print(f"runpod session: {state['pod_id']} ({state.get('gpu')}) running {mins:.0f} min, about "
              f"${mins / 60 * float(state['cost_per_hr']):.2f} of ${state['max_usd']:.2f}, "
              f"cap {state['max_minutes']:.0f} min")
    return 0
