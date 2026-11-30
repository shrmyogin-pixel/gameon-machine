# RunPod voice cloning for movie mode

Only the voiceover is made on RunPod. Rendering, QA and review stay on this PC and are unchanged.

## One-time setup (you, in the RunPod console)
1. Create an API key (Settings), a network volume (this costs money while it exists) and, on the same page as API keys,
   an **S3 API key** for the volume's datacenter.
2. Add these lines to `.env` (never commit it, never paste the values into a chat):

       RUNPOD_API_KEY=...
       RUNPOD_S3_ACCESS_KEY=user_...
       RUNPOD_S3_SECRET_KEY=rps_...
       RUNPOD_VOLUME_ID=...
       RUNPOD_DATACENTER=...        (for example EU-RO-1)

3. `.venv\Scripts\python.exe -m clipper runpod check` must say both are connected.
4. `.venv\Scripts\python.exe -m clipper runpod push-worker`
5. In `config.toml`, under `[movie]`:

       voice_clone_command = ['.venv\Scripts\python.exe', "-m", "clipper", "runpod", "voice", "--ref", "{ref}", "--text-file", "{text_file}", "--out", "{out}"]

## Each session
1. Start a GPU Pod with the volume attached at `/workspace` (billed while it runs).
2. On the Pod: `pip install chatterbox-tts`, then `python /workspace/movie-voice/voice_worker.py`.
3. On the PC: `movie.bat`.
4. **Stop the Pod** in the console. The worker exiting does not stop billing.

If the Pod does not answer within 14 minutes, that Short uses edge-tts and the log says why. Every Short waits that
long when the Pod is off, so set `voice_clone_command = []` again when you do not plan to start one.
