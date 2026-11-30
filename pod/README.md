# RunPod for movie mode: voice cloning and NVENC rendering

Scripts, footage, QA and the review dashboard stay on this PC. A Pod can do two things:

| What | Switch on in `config.toml` under `[movie]` | Without a running worker |
|---|---|---|
| Cloned voiceover | the `voice_clone_command` line below | edge-tts, at once |
| Final render (NVENC) | `render_on = "runpod"` (default `"local"`) | this PC's `h264_qsv`, at once |

## One-time setup
1. In the RunPod console: an API key, a network volume (billed while it exists) and an **S3 API key**.
2. In `.env` (never commit it, never paste the values into a chat):

       RUNPOD_API_KEY=...
       RUNPOD_S3_ACCESS_KEY=user_...
       RUNPOD_S3_SECRET_KEY=rps_...
       RUNPOD_VOLUME_ID=kvrb8z9iat
       RUNPOD_DATACENTER=EU-RO-1

3. `.venv\Scripts\python.exe -m clipper runpod check` must show both connections.
4. `.venv\Scripts\python.exe -m clipper runpod push-worker` (again after any change to `pod/voice_worker.py`).
5. For the cloned voice:

       voice_clone_command = ['.venv\Scripts\python.exe', "-m", "clipper", "runpod", "voice", "--ref", "{ref}", "--text-file", "{text_file}", "--out", "{out}"]

6. For rendering on the Pod:

       render_on = "runpod"

## Each session
1. Console: deploy a **GPU** Pod (for example a PyTorch template) in **EU-RO-1** with volume `kvrb8z9iat` mounted at
   `/workspace`. It is billed while it runs.
2. In the Pod's terminal:

       apt-get update && apt-get install -y ffmpeg
       pip install chatterbox-tts
       python3 /workspace/movie-voice/voice_worker.py

   Skip the `pip` line if you only want rendering. The worker must print `NVENC yes`. If it prints `NVENC NO`, set the
   Pod's environment variable `NVIDIA_DRIVER_CAPABILITIES=all` or pick another template; the PC keeps rendering locally.
3. On the PC: `.venv\Scripts\python.exe -m clipper runpod check` shows `Pod worker: running`, then `movie.bat`.
4. **Stop the Pod** in the console. The worker exiting (after 20 idle minutes) does not stop billing.

## What is sent
Per render: that Short's clips and stills, voiceover, music track, watermark, captions, the FFmpeg command and four
Windows font files the captions use (Impact, Segoe UI Black, Arial). They are deleted from the volume after the render.
Per voiceover: your voice sample and the script, also deleted afterwards.
