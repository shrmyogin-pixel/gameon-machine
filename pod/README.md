# RunPod for movie mode: voice cloning and NVENC rendering

Scripts, footage, QA and the review dashboard stay on this PC. A Pod can do two things:

| What | Setting in `config.toml` under `[movie]` (both are on) | Without a running worker |
|---|---|---|
| Cloned voiceover | the `voice_clone_command` line below (`[]` = off) | edge-tts, at once |
| Final render (NVENC) | `render_on = "runpod"` (`"local"` = off) | this PC's `h264_qsv`, at once |

## One-time setup
1. In the RunPod console: an API key, a network volume (billed while it exists) and an **S3 API key**.
2. In `.env` (never commit it, never paste the values into a chat):

       RUNPOD_API_KEY=...
       RUNPOD_S3_ACCESS_KEY=user_...
       RUNPOD_S3_SECRET_KEY=rps_...
       RUNPOD_VOLUME_ID=kvrb8z9iat
       RUNPOD_DATACENTER=EU-RO-1

3. `.venv\Scripts\python.exe -m clipper runpod check` must show both connections.
4. `.venv\Scripts\python.exe -m clipper runpod push-worker` (again after any change in `pod/`).
5. For the cloned voice (already set):

       voice_clone_command = ['.venv\Scripts\python.exe', "-m", "clipper", "runpod", "voice", "--ref", "{ref}", "--text-file", "{text_file}", "--out", "{out}"]

6. For rendering on the Pod (already set):

       render_on = "runpod"

## Each session
1. Console: deploy a **GPU** Pod (for example a PyTorch template) in **EU-RO-1** with volume `kvrb8z9iat` mounted at
   `/workspace`. It is billed while it runs.
2. In the Pod's terminal:

       bash /workspace/movie-voice/start_worker.sh

   It installs FFmpeg, puts `chatterbox-tts` and its model on the volume (first start only) and runs the worker; add
   `--no-voice` if you only want rendering. The worker must print `NVENC yes` and, for your voice, `voice cloning yes`. If it prints `NVENC NO`, set the
   Pod's environment variable `NVIDIA_DRIVER_CAPABILITIES=all` or pick another template; the PC keeps rendering locally.
3. On the PC: `.venv\Scripts\python.exe -m clipper runpod check` shows `Pod worker: running`, then `movie.bat`.
4. **Stop the Pod** in the console. The worker exiting (after 20 idle minutes) does not stop billing.
   `python -m clipper runpod check` lists any Pod still running. Stopping or ending a Pod clears its container disk
   (FFmpeg is reinstalled next time); the network volume keeps the voice engine and model, and bills until deleted.
   RunPod's command-line `--stop-after` / `--terminate-after` options were never enforced: do not rely on them.
   If no GPU is in stock in EU-RO-1, wait or try another GPU type there: the volume stays where it is.

## What is sent
Per render: that Short's clips and stills, voiceover, music track, watermark, captions, the FFmpeg command and four
Windows font files the captions use (Impact, Segoe UI Black, Arial). They are deleted from the volume after the render.
Per voiceover: your voice sample and the script, also deleted afterwards.


## Automatic session (movie.bat)
`movie.bat` now runs `python -m clipper runpod up` before the voiceovers and `runpod down` when the batch ends. `up`
creates a fresh Pod on volume `kvrb8z9iat` (GPU list in `config.toml [runpod] gpus`, tried in order), starts
`start_worker.sh` inside it, waits for the heartbeat and replaces a host that has no NVENC (up to 3 hosts). `down`
terminates it and reads it back; the volume (voice engine, model) is kept. A detached watchdog (`runpod watch`) also ends
the Pod at `max_minutes` (90) or `max_usd` (2.00), or when the worker is silent for 12 minutes, even if movie.bat dies.
Only the Pod recorded in `data/runpod_session.json` is ever terminated; a worker you start by hand is used and left alone.
`runpod status` shows the session; `runpod down` ends it by hand; `[runpod] auto = false` turns it off.
If the PC itself is off, nothing local can end the Pod: `runpod check` and the console are the last resort.
