"""Runs ON A RUNPOD GPU POD (not on your PC): renders movie Shorts with NVENC and, if chatterbox is installed, clones
the voiceover. The PC (`clipper/runpod_helper.py`) puts jobs on the network volume; this answers them one at a time.

    apt-get update && apt-get install -y ffmpeg
    pip install chatterbox-tts                      (only for voice cloning)
    python3 /workspace/movie-voice/voice_worker.py

A heartbeat file says the worker is alive and what it can do; without a fresh one the PC renders locally.
Voice model: Chatterbox by Resemble AI (MIT licence; its output carries an inaudible watermark). Clone only your own voice.
It exits after IDLE_MINUTES without a job. Exiting does NOT stop the Pod: stop it in the RunPod console to end billing.
"""
from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path

ROOT = Path(os.environ.get("MOVIE_VOICE_ROOT", "/workspace/movie-voice"))
IDLE_MINUTES = float(os.environ.get("IDLE_MINUTES", "240"))
FFMPEG = os.environ.get("FFMPEG", "ffmpeg")
BEAT_SECONDS = 15
CHUNK_CHARS = 280            # long text is cut off by the model, so it is spoken a few sentences at a time
PAUSE_SECONDS = 0.18
RENDER_TIMEOUT = 900
NO_AUDIO_NEEDED = (".png", ".jpg", ".jpeg", ".webp", ".wav", ".mp3", ".m4a", ".ogg", ".flac")      # every other input needs -an
SIZE, MAX_SECONDS = "1080x1920", 58.0       # the size of stills (s=) and of clips (scale=)


def chunks(text: str, limit: int = CHUNK_CHARS) -> list[str]:
    out: list[str] = []
    for sentence in re.split(r"(?<=[.!?])\s+", " ".join(text.split())):
        if out and len(out[-1]) + len(sentence) < limit:
            out[-1] += " " + sentence
        elif sentence:
            out.append(sentence)
    return out


def has_nvenc() -> bool:
    """A real test encode: a Pod without a GPU (or without the driver's video capability) fails it."""
    if not shutil.which(FFMPEG):
        return False
    test = [FFMPEG, "-hide_banner", "-v", "error", "-f", "lavfi", "-i", "color=c=black:s=320x240:d=0.4:r=30",
            "-c:v", "h264_nvenc", "-pix_fmt", "yuv420p", "-f", "null", "-"]
    return subprocess.run(test, capture_output=True, timeout=60).returncode == 0


def beat(state: dict) -> None:
    tmp = ROOT / "heartbeat.part"
    tmp.write_text(json.dumps({**state, "at": int(time.time())}))
    os.replace(tmp, ROOT / "heartbeat.json")


def check_manifest(manifest: dict, job: Path) -> list[str]:
    """The ffmpeg arguments, refused unless they keep the rules and only read files inside the job folder."""
    args = manifest["args"]
    if not isinstance(args, list) or not all(isinstance(a, str) for a in args):
        raise ValueError("args must be a list of strings")
    for i, a in enumerate(args):
        if a == "-i":
            if not args[i + 1].lower().endswith(NO_AUDIO_NEEDED) and (i == 0 or args[i - 1] != "-an"):
                raise ValueError("a video input must be muted with -an")
            source = (job / args[i + 1]).resolve()
            if job.resolve() not in source.parents or not source.is_file():
                raise ValueError(f"input {args[i + 1]} is not in the bundle")
    graph = args[args.index("-filter_complex") + 1]
    if re.search(r"\ba?movie=", graph):
        raise ValueError("the filter graph may not open files")
    for ref in re.findall(r"\b(?:filename|fontsdir)=([^:,;\[\]]+)", graph):
        if ref.strip("'\"") not in ("captions.ass", "fonts"):
            raise ValueError(f"the filter graph may only read captions.ass and fonts, not {ref}")
    if args[args.index("-c:v") + 1] != "h264_nvenc":
        raise ValueError("only h264_nvenc renders here")
    if not 0 < float(args[args.index("-t") + 1]) < MAX_SECONDS or not re.search(r"\bs=1080x1920\b|\bscale=1080:1920\b", graph):
        raise ValueError(f"not a {SIZE} Short under {MAX_SECONDS:g}s")
    return args


def render(job: Path, result: Path) -> None:
    args = check_manifest(json.loads((job / "manifest.json").read_text(encoding="utf-8")), job)
    part = (result / "clip.part.mp4").resolve()
    command = [FFMPEG, "-y", "-hide_banner", "-v", "error", *args, str(part)]
    if shutil.which("nice"):
        command = ["nice", "-n", "10", *command]
    done = subprocess.run(command, cwd=job, capture_output=True, text=True, errors="replace", timeout=RENDER_TIMEOUT)
    if done.returncode != 0:
        raise RuntimeError(f"ffmpeg exit {done.returncode}: {done.stderr.strip()[-400:]}")
    os.replace(part, result / "clip.mp4")


class Voice:
    model = None

    def speak(self, job: Path, result: Path) -> None:
        import torch
        import torchaudio
        from chatterbox.tts import ChatterboxTTS
        if self.model is None:
            self.model = ChatterboxTTS.from_pretrained(device="cuda")
        pause = torch.zeros(1, int(self.model.sr * PAUSE_SECONDS))
        parts = []
        for piece in chunks((job / "script.txt").read_text(encoding="utf-8")):
            parts += [self.model.generate(piece, audio_prompt_path=str(job / "voice.wav")).cpu(), pause]
        torchaudio.save(str(result / "voice.wav"), torch.cat(parts, dim=1), self.model.sr)


def pending(kind: str, results: str) -> list[tuple[Path, Path]]:
    out = []
    for ready in sorted((ROOT / kind).glob("*/ready")):
        result = ROOT / results / ready.parent.name
        if not (result / "done").exists() and not (result / "error.txt").exists():
            out.append((ready.parent, result))
    return out


def main() -> None:
    for folder in ("jobs", "results", "render", "render_results"):
        (ROOT / folder).mkdir(parents=True, exist_ok=True)
    state = {"nvenc": has_nvenc(), "voice": importlib.util.find_spec("chatterbox") is not None}
    print(f"ready in {ROOT}: NVENC {'yes' if state['nvenc'] else 'NO'}, voice cloning {'yes' if state['voice'] else 'no'}")
    stop = threading.Event()

    def pulse():                                  # keeps beating while a long job runs
        while not stop.is_set():
            beat(state)
            stop.wait(BEAT_SECONDS)

    beater = threading.Thread(target=pulse, daemon=True)
    beater.start()
    voice = Voice()
    last = time.monotonic()
    try:
        while time.monotonic() - last < IDLE_MINUTES * 60:
            work = [(voice.speak, j, r) for j, r in pending("jobs", "results")]
            work += [(render, j, r) for j, r in pending("render", "render_results")]
            for action, job, result in work:
                result.mkdir(parents=True, exist_ok=True)
                try:
                    action(job, result)
                    (result / "done").write_text("1")
                    print(f"done {job.parent.name}/{job.name}")
                except Exception as exc:
                    (result / "error.txt").write_text(f"{type(exc).__name__}: {exc}"[:600])
                    print(f"failed {job.name}: {exc}")
                last = time.monotonic()
            time.sleep(3)
    finally:
        stop.set()
        beater.join(timeout=5)
        (ROOT / "heartbeat.json").unlink(missing_ok=True)
    print("idle: exiting. Stop the Pod in the console to end billing.")


if __name__ == "__main__":
    main()
