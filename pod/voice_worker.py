"""Runs ON A RUNPOD GPU POD (not on your PC): answers the voice jobs `python -m clipper runpod voice` puts on the volume.

    pip install chatterbox-tts
    python /workspace/movie-voice/voice_worker.py

Model: Chatterbox by Resemble AI (MIT licence; its output carries an inaudible watermark). Clone only your own voice.
It exits after IDLE_MINUTES without a job. Exiting does NOT stop the Pod: stop it in the RunPod console to end billing.
"""
from __future__ import annotations

import os
import re
import time
from pathlib import Path

ROOT = Path(os.environ.get("MOVIE_VOICE_ROOT", "/workspace/movie-voice"))
IDLE_MINUTES = float(os.environ.get("IDLE_MINUTES", "20"))
CHUNK_CHARS = 280            # long text is cut off by the model, so it is spoken a few sentences at a time
PAUSE_SECONDS = 0.18


def chunks(text: str, limit: int = CHUNK_CHARS) -> list[str]:
    out: list[str] = []
    for sentence in re.split(r"(?<=[.!?])\s+", " ".join(text.split())):
        if out and len(out[-1]) + len(sentence) < limit:
            out[-1] += " " + sentence
        elif sentence:
            out.append(sentence)
    return out


def main() -> None:
    import torch
    import torchaudio
    from chatterbox.tts import ChatterboxTTS

    model = ChatterboxTTS.from_pretrained(device="cuda")
    print(f"ready, watching {ROOT / 'jobs'}")
    last = time.monotonic()
    while time.monotonic() - last < IDLE_MINUTES * 60:
        for ready in sorted((ROOT / "jobs").glob("*/ready")):
            job = ready.parent
            result = ROOT / "results" / job.name
            if (result / "done").exists() or (result / "error.txt").exists():
                continue
            result.mkdir(parents=True, exist_ok=True)
            try:
                pause = torch.zeros(1, int(model.sr * PAUSE_SECONDS))
                parts = []
                for piece in chunks((job / "script.txt").read_text(encoding="utf-8")):
                    parts += [model.generate(piece, audio_prompt_path=str(job / "voice.wav")).cpu(), pause]
                torchaudio.save(str(result / "voice.wav"), torch.cat(parts, dim=1), model.sr)
                (result / "done").write_text("1")
                print(f"done {job.name}")
            except Exception as exc:
                (result / "error.txt").write_text(f"{type(exc).__name__}: {exc}"[:500])
                print(f"failed {job.name}: {exc}")
            last = time.monotonic()
        time.sleep(3)
    print("idle: exiting. Stop the Pod in the console to end billing.")


if __name__ == "__main__":
    main()
