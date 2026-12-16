"""The `movie-tts`, `movie-batch` and `movie-qa` commands (movie.bat runs them in that order, as separate processes)."""
from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

from .config import Config, expand_path

COMMANDS = ("movie-tts", "movie-batch", "movie-qa", "competitors", "media-job", "media-review")


def count_arg(text: str) -> int:
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"'{text}' is not a number")
    if not 1 <= value <= 30:
        raise argparse.ArgumentTypeError("choose 1-30 (buckets are cycled past one each)")
    return value


def add_parsers(sub) -> None:
    tts = sub.add_parser("movie-tts", help="movie Shorts stage 1: scripts, source checks and voiceovers (no video)")
    batch = sub.add_parser("movie-batch", help="movie Shorts stage 2: render the queued voiceovers one at a time")
    for p in (tts, batch):
        p.add_argument("--count", type=count_arg, default=7,
                       help="Shorts to make (1-30, default 7): the next buckets in rotation (data/movie_rotation_state.json), "
                            "round again past the last; a bucket with nothing left is replaced by the next")
        p.add_argument("--bucket", action="append", help="only this bucket (repeatable)")
        p.add_argument("--dry-run", action="store_true", help="write nothing but the printed result")
        p.add_argument("--max-seconds", type=float, default=58.0, help="length ceiling; never above 58")
        p.add_argument("--hook-bank", help="hook bank file (default data/hook_bank.json)")
        p.add_argument("--film", help='this Wikipedia film article only, e.g. "Dunkirk (2017 film)" (needs --bucket)')
        p.add_argument("--remake", action="store_true", help="allow repeating an earlier film / angle (with --film)")
        p.add_argument("--note", help="a one-off instruction for the script writer, e.g. a retirement farewell angle")
    tts.add_argument("--voice-ref", help="voice sample for cloning (default [movie] voice_ref)")
    batch.add_argument("--max-renders", type=int, choices=[1], default=1, help="always 1 on this PC")
    batch.add_argument("--mute-source", action="store_true", help="source audio is always stripped; accepted for movie.bat")
    batch.add_argument("--autopost-false", action="store_true", help="nothing is ever uploaded; accepted for movie.bat")
    check = sub.add_parser("movie-qa", help="movie Shorts stage 3: re-check the last batch")
    check.add_argument("--latest", type=count_arg, default=3, help="how many of the last batch to check")
    check.add_argument("--frames", action="store_true", help="also save a contact sheet of each in data/movie_work/qa")
    job = sub.add_parser("media-job", help="render job folders (job.json + assets/) to reels_clean.mp4 and shorts_yt.mp4")
    job.add_argument("--job-dir", action="append", required=True,
                     help="a job folder, e.g. media_jobs/dune-1-2-recap (repeatable); a folder of job folders runs them all")
    job.add_argument("--metadata-only", action="store_true",
                     help="rewrite description.txt and upload_pack.json of finished jobs; no download, no render")
    job.add_argument("--voice", choices=("auto", "clone", "edge"), default="auto",
                     help="auto (default): your cloned voice (voices/my_voice.wav on the RunPod worker) when set up, else "
                          "edge-tts; clone: only the cloned voice; edge: edge-tts")
    job.add_argument("--runpod", choices=("auto", "on", "off"), default="auto",
                     help="auto (default): start the RunPod worker (like movie.bat, capped by [runpod]) when the voice is "
                          "cloned or [movie] render_on = runpod, and end it when the run finishes; on / off force it")
    rev = sub.add_parser("media-review", help="review server for media-job folders (cards, edits, approve / reject / delete)")
    rev.add_argument("--dir", default="media_jobs", help="the folder of job folders (default media_jobs)")
    rev.add_argument("--port", type=int, default=8766, help="port on 127.0.0.1 (default 8766)")
    rev.add_argument("--no-browser", action="store_true", help="do not open the browser")
    intel = sub.add_parser("competitors", help="movie mode: similar channels' patterns and scored film candidates")
    intel.add_argument("--refresh", action="store_true", help="read the channels again even if read today")
    intel.add_argument("--no-ai", action="store_true", help="signal scores only, no Claude call")


def run(cfg: Config, args, log: logging.Logger) -> int:
    from . import movie, movie_batch
    try:
        sys.stdout.reconfigure(errors="replace")
    except Exception:
        pass
    console = logging.StreamHandler()
    console.setFormatter(logging.Formatter("%(asctime)s %(message)s", "%H:%M:%S"))
    log.addHandler(console)
    try:
        if args.command == "media-job":
            from . import media_job
            bad = 0
            folders = []
            for given in args.job_dir:                      # a folder of job folders stands for each job inside it
                path = expand_path(given)
                inside = sorted(p for p in path.iterdir() if (p / "job.json").is_file()) if path.is_dir() else []
                folders += [str(p) for p in inside] if inside and not (path / "job.json").is_file() else [given]
            if args.metadata_only:
                for folder in folders:
                    try:
                        pack = media_job.backfill_metadata(cfg, expand_path(folder))
                        print(f"{Path(folder).name}: metadata written: {pack['title']!r}, {len(pack['tags'])} tags, "
                              f"{len(pack['instagram_hashtags'])} IG / {len(pack['tiktok_hashtags'])} TikTok hashtags")
                    except media_job.JobError as exc:
                        print(f"{Path(folder).name}: FAILED: {exc}")
                        bad += 1
                return 1 if bad else 0
            valid = []                                # every job file is read before a paid Pod can be started
            for folder in folders:
                try:
                    media_job.load_job(expand_path(folder))
                    valid.append(folder)
                except media_job.JobError as exc:
                    print(f"{folder}: FAILED: {exc}")
                    bad += 1
            if not valid:
                print("No valid job folder; nothing was started or rendered.")
                return 1
            folders = valid
            with media_job.pod(cfg, media_job.wants_pod(cfg, args.runpod, args.voice)) as pod_up:   # one Pod for the whole run
                ledger = media_job.BatchLedger()      # what earlier jobs of this run used: clips, time ranges, stills
                for folder in folders:
                    try:
                        res = media_job.check_result(
                            cfg, media_job.run_job(cfg, expand_path(folder), voice_mode=args.voice, remote=pod_up, ledger=ledger))
                    except media_job.JobError as exc:
                        print(f"{folder}: FAILED: {exc}")
                        bad += 1
                        continue
                    print(f"{res.slug}: {'OK' if res.ok else 'FAILED'}  {res.notes.get('videos', 0)} trailer(s), "
                          f"{res.notes.get('stills', 0)} still(s), {len(res.notes.get('cuts', []))} cuts, "
                          f"voice: {res.notes.get('voice', '?')}, encoded on: "
                          f"{', '.join(sorted(set(res.notes.get('rendered_on', {}).values()))) or '-'}")
                    for name, path in res.files.items():
                        print(f"  {path}")
                    for warning in res.notes.get("warnings", []):
                        print(f"  WARNING: {warning}")
                    if res.notes.get("cast"):
                        print(f"  CHARACTERS: {res.notes['cast']}")
                    if res.notes.get("badge_changed"):
                        print(f"  NOTE: badge changed to CINEMA SPARK: {res.notes['badge_changed']}")
                    for problem in res.problems:
                        print(f"  PROBLEM: {problem}")
                    bad += 0 if res.ok else 1
            return 1 if bad else 0
        if args.command == "media-review":
            from . import media_review
            return media_review.run_review(expand_path(args.dir), args.port, not args.no_browser)
        if args.command == "competitors":
            from . import competitor_intel
            return competitor_intel.run(cfg, args.refresh, not args.no_ai)
        if args.command == "movie-qa":
            rows = movie_batch.run_qa(cfg, args.latest, args.frames)
            for name, problems in rows:
                print(f"  {name}: " + ("passed" if not problems else "; ".join(problems)))
            if not rows:
                print("No Short from the last batch to check.")
            return 0 if rows and not any(p for _, p in rows) else 1
        bank = expand_path(args.hook_bank) if args.hook_bank else None
        if bank:                                               # one bank for the counts, the seed and the dashboard
            from . import hookbank
            if bank.resolve() != hookbank.bank_path(cfg).resolve():
                print(f"--hook-bank must be {hookbank.bank_path(cfg)} (the dashboard counts there)")
                return 2
        if args.command == "movie-tts":
            if args.remake and not args.film:
                print("--remake needs --film: the duplicate guard is never switched off for a whole batch")
                return 2
            ref = expand_path(args.voice_ref) if args.voice_ref else None
            queue = movie.run_tts(cfg, args.count, ref, args.bucket, args.dry_run, args.max_seconds, bank,
                                  args.film or "", args.remake, args.note or "")
            for name, why in queue["failed"]:
                print(f"  NO SHORT for {name}: {why}")
            if args.dry_run:
                for d in queue["drafts"]:
                    print(f"\n[{d['bucket']}] {d['title']}  (hook pattern {d['hook_pattern']})\n  {d['script']}")
                    print(f"  AI {d['score']:g}  pre-score {d['pre_score']:g}  ({d['signals'].get('why', '')})")
                    for s in d["sources"]:
                        print(f"  source: {s['outlet']} {s['link']}")
                    if d["mature"]:
                        print(f"  mature warning: {d['mature']}")
                print("\nDry run: nothing was voiced, rendered or saved.")
                return 0 if queue["drafts"] else 1
            print(f"{len(queue['items'])} voiceover(s) ready, {len(queue['failed'])} slot(s) without one.")
            return 0 if queue["items"] else 1
        result = movie_batch.run_batch(cfg, args.count, args.bucket, args.dry_run, args.max_seconds, bank)
        if args.dry_run:
            print("Dry run. Queued: " + (", ".join(result["queued"]) or "nothing"))
            return 0
        for path in result["made"]:
            print(f"  MADE: {Path(path)}")
        for name, why in result["failed"]:
            print(f"  FAILED: {name}: {why}")
        print(f"{len(result['made'])} movie Short(s) ready. Review them with: python -m clipper review")
        print("Nothing was uploaded.")
        return 0 if result["made"] else 1
    except movie.MovieError as exc:
        print(f"{args.command}: {exc}")
        return 2
