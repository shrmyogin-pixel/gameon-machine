"""Movie Shorts, stage 2 (`movie-batch`) and stage 3 (`movie-qa`).

movie-batch renders what `movie-tts` queued, one at a time: footage from official studio channels only (video stream
only, no source audio), stills when footage is short, then the normal 1080x1920 news renderer with background music.
A Short shows 10+ muted clips (cuts of 2-3.5 s) or 20+ stills, otherwise the slot is skipped. Nothing is uploaded.
"""
from __future__ import annotations

import json
import logging
import math
import shutil
from datetime import datetime
from pathlib import Path

from . import db, hookbank, movie, qa
from .config import PROJECT_ROOT, Config
from .movie import MAX_SECONDS, Draft, MovieError

log = logging.getLogger("clipper")

PLATFORM = "movie"
MIN_CLIPS, MIN_STILLS = 10, 20
CUT_MIN, CUT_MAX = 2.0, 3.5
MAX_VISUALS = 28
STILL_SUFFIXES = ("movie still", "film scene", "official still", "production still", "behind the scenes",
                  "movie scene 4k", "cast on set", "film screenshot")


def plan_cuts(total: float, clips: int, stills: int) -> tuple[str, int, int]:
    """-> (mode, clips shown, stills shown). Every cut lasts CUT_MIN..CUT_MAX seconds (stills may go a little faster in
    an all-stills Short). Raises MovieError when neither 10 clips nor 20 stills are possible."""
    most = int((total + 1e-9) // CUT_MIN)
    least = math.ceil((total - 1e-9) / CUT_MAX)
    if clips >= MIN_CLIPS:
        use = min(clips, most, MAX_VISUALS)
        pad = max(least - use, 0)
        if use >= MIN_CLIPS and pad <= stills:
            return "video", use, pad
    if stills >= MIN_STILLS:
        return "photo", 0, max(MIN_STILLS, min(stills, most, MAX_VISUALS))
    raise MovieError(f"only {clips} clip(s) and {stills} still(s): need {MIN_CLIPS} clips or {MIN_STILLS} stills")


def interleave(clips: list, stills: list) -> list:
    """Clips with the padding stills spread evenly between them."""
    if not clips:
        return list(stills)
    out, step, used = [], len(clips) / (len(stills) + 1), 0
    for i, clip in enumerate(clips, start=1):
        out.append(clip)
        if used < len(stills) and i >= step * (used + 1):
            out.append(stills[used])
            used += 1
    return out + stills[used:]


# ------------------------------------------------------------------ visuals
def unwanted_for(wl: dict, draft: Draft, film: str):
    """A test for video / picture titles that belong to another film of the franchise."""
    from .videosearch import other_film
    year = draft.year if film == draft.films[0] else ""
    avoid = wl["settings"].get("not_footage", {}).get(film, [])
    return lambda title: other_film(film, title, year, avoid)


def black_bars(path: Path) -> str:
    """The ffmpeg crop that removes a clip's letterbox / pillarbox bars ('' = none worth removing)."""
    import cv2
    import numpy as np
    cap = cv2.VideoCapture(str(path))
    try:
        frames = []
        for second in (0.3, 1.2, 2.1, 3.0, 3.9):
            cap.set(cv2.CAP_PROP_POS_MSEC, second * 1000)
            ok, img = cap.read()
            if ok:
                frames.append(cv2.cvtColor(img, cv2.COLOR_BGR2GRAY))
    finally:
        cap.release()
    if not frames:
        return ""
    light = np.max(np.stack(frames), axis=0)
    rows = np.where(np.percentile(light, 97, axis=1) > 28)[0]
    cols = np.where(np.percentile(light, 97, axis=0) > 28)[0]
    if not len(rows) or not len(cols):
        return ""
    height, width = light.shape
    w, h = (int(cols[-1] - cols[0] + 1) // 2) * 2, (int(rows[-1] - rows[0] + 1) // 2) * 2
    if (w >= width * 0.97 and h >= height * 0.97) or w < width * 0.4 or h < height * 0.4:
        return ""                                      # no bars, or a mostly dark scene that is not safe to crop
    return f"crop={w}:{h}:{int(cols[0])}:{int(rows[0])}"


def collect_clips(cfg: Config, wl: dict, draft: Draft, folder: Path, need: int) -> list[dict]:
    """Muted clips of the Short's film(s) from official studio channels (own recordings first)."""
    from . import videosearch
    from .news import _recently_used_clips
    if not cfg.news.get("video", True):
        return []
    out: list[dict] = []
    seen = _recently_used_clips(cfg)
    each = math.ceil(need / len(draft.films))
    for i, film in enumerate(draft.films):
        sub = folder / f"film{i}"
        sub.mkdir(exist_ok=True)
        try:
            got = videosearch.fetch_clips(cfg, [film], sub, PROJECT_ROOT / "assets" / "movies", min(each, need - len(out)),
                                          float(cfg.news["image_timeout"]), kind="movie",
                                          youtube=bool(cfg.news.get("youtube", True)), seen=seen,
                                          official=wl["settings"]["official_channels"],
                                          unwanted=unwanted_for(wl, draft, film))
        except Exception:
            log.exception("movie: video hunt for %s failed (using stills)", film)
            got = []
        for clip in got:
            dest = folder / f"news_video_{len(out) + 1}.mp4"
            Path(clip["file"]).replace(dest)
            out.append({**clip, "file": dest})
        shutil.rmtree(sub, ignore_errors=True)
        if len(out) >= need:
            break
    return out


def collect_stills(cfg: Config, wl: dict, draft: Draft, folder: Path, need: int, clips: list[dict]) -> list[dict]:
    """Distinct stills: the article's own pictures, searched film stills, then frames of the fetched clips."""
    from . import imagesearch
    from .news import Story, clip_frames
    from .newsimage import fetch_news_images, set_wikimedia_contact
    set_wikimedia_contact(str(cfg.news.get("wikimedia_contact", "")))
    timeout = float(cfg.news["image_timeout"])
    out: list[dict] = []
    main = draft.sources[0]
    if not main.film and len(draft.films) == 1:
        try:
            story = Story(1, main.outlet, main.title, "", main.link, main.published or datetime.now())
            out = [{**f, "kind": "article"} for f in fetch_news_images(story, folder, timeout, 8)]
        except Exception:
            log.exception("movie: article pictures failed (ignored)")
    for i, film in enumerate(draft.films):
        want = math.ceil((need - len(out)) / (len(draft.films) - i))
        if want <= 0:
            break
        known = imagesearch.hashes_of([v["file"] for v in out])
        extra = imagesearch.fetch_topic_images(film, folder, cfg.data_dir / "image_cache" / "movies", want, known,
                                               len(out) + 1, timeout, suffixes=STILL_SUFFIXES, max_downloads=need * 3,
                                              unwanted=unwanted_for(wl, draft, film))
        out += [{**f, "kind": "topic"} for f in extra]
    if len(out) < need:
        out += clip_frames(clips, folder, [v["file"] for v in out], need - len(out))
    return out


# ------------------------------------------------------------------ one Short
def new_folder(cfg: Config, bucket: str) -> Path:
    """data/clips/movie-<bucket>-<YYYYMMDD-HHMMSS>/ (a number is added if that exists)."""
    base = f"{PLATFORM}-{bucket.replace('_', '-')}-{datetime.now():%Y%m%d-%H%M%S}"
    folder, n = cfg.clips_dir / base, 1
    while folder.exists():
        n += 1
        folder = cfg.clips_dir / f"{base}-{n}"
    folder.mkdir(parents=True)
    return folder


def render_short(cfg: Config, wl: dict, item_dir: Path, max_seconds: float) -> Path:
    from .news import choose_music
    from .news_render import TAIL_SECONDS, render_news_video
    from .render import has_audio
    data = json.loads((item_dir / "item.json").read_text(encoding="utf-8"))
    draft = movie.from_json(data["draft"])
    words, dur = data["words"], float(data["duration"])
    total = dur + TAIL_SECONDS
    if total >= max_seconds or total >= MAX_SECONDS:
        raise MovieError(f"{total:.1f}s is not under {min(max_seconds, MAX_SECONDS):g}s")
    main = draft.sources[0]
    folder = new_folder(cfg, draft.bucket)
    db.add_clip(cfg.database, PLATFORM, draft.bucket, folder.name, stream=main.link, lang="en", moment_kind="movie",
                moment_at=datetime.now().isoformat(timespec="seconds"),
                source_url=None if main.film else main.link)
    try:
        shutil.copyfile(item_dir / "voiceover.wav", folder / "voiceover.wav")
        (folder / "script.txt").write_text(draft.script + "\n", encoding="utf-8")
        need = min(MAX_VISUALS, max(MIN_CLIPS, int(total // 2.6)))
        clips = collect_clips(cfg, wl, draft, folder, need)
        for clip in clips:
            if has_audio(cfg, clip["file"]):
                raise MovieError(f"{clip['file'].name} still has source audio")
        try:                                                      # enough clips to need no stills at all?
            mode, n_clips, n_stills = plan_cuts(total, len(clips), 0)
            stills: list[dict] = []
        except MovieError:
            stills = collect_stills(cfg, wl, draft, folder, MIN_STILLS + 2, clips)
            mode, n_clips, n_stills = plan_cuts(total, len(clips), len(stills))
        shown_clips, shown_stills = clips[:n_clips], stills[:n_stills]
        visuals = interleave([c["file"] for c in shown_clips], [s["file"] for s in shown_stills])
        track = choose_music(cfg, folder.name)
        info = {"hook": draft.hook, "headline": draft.headline, "kind": "news", "outlet": main.outlet.split(" (")[0],
                "title": draft.title, "images": visuals, "music": track, "lang": "en", "subjects": draft.films,
                "badge": draft.badge, "voice_file": "voiceover.wav", "exact_cuts": True,
                "crops": {str(c["file"]): black_bars(c["file"]) for c in shown_clips}}
        if movie.settings(cfg)["render_on"] == "runpod":
            from . import runpod_helper
            info["remote_render"] = runpod_helper.render
        render = render_news_video(cfg, folder, info, words, dur)
        render.update(mode=mode, clips=len(shown_clips), stills=len(shown_stills), source_audio="stripped")

        # a frame taken from a clip still needs that clip's credit
        urls = {s["url"] for s in shown_stills if s["kind"] == "frame"}
        credited = shown_clips + [c for c in clips[n_clips:] if c["url"] in urls]
        credit = movie.credit_line(draft, list(dict.fromkeys(c["credit"] for c in credited)))
        music = render.get("music")
        lines = [draft.description]
        if draft.bucket == "ending_explained":
            lines.append("Contains spoilers.")
        if any(s.film for s in draft.sources):
            lines.append("Facts adapted from Wikipedia, CC BY-SA 4.0: https://creativecommons.org/licenses/by-sa/4.0/")
        if any(s["kind"] != "frame" for s in shown_stills):
            lines.append("Stills: article pictures and web image search; artwork belongs to its studios and owners")
        if music and music.get("attribution"):
            lines.append(music["attribution"])
        analysis = {
            "post": True, "status": "edited", "autopost": False, "needs_human_review": True,
            "score": None, "banger": False, "sensitive": draft.sensitive, "sensitive_reason": draft.sensitive_reason,
            "start": 0.0, "end": round(dur, 2), "title": draft.title, "hook": draft.hook.upper(), "meme_caption": [],
            "tags": draft.tags, "hashtags": draft.hashtags, "description": draft.description,
            "description_full": "\n".join([*lines, credit]), "credit_line": credit,
            "movie": {"bucket": draft.bucket, "films": draft.films, "headline": main.title, "script": draft.script,
                      "voice": data["voice"], "critics": draft.critics, "mature": draft.mature,
                      "sources": [{"outlet": s.outlet, "url": s.link} for s in draft.sources]},
            "news": {"headline": "" if main.film else main.title},
            "music": ({"title": music["title"], "file": music["file"], "attribution": music.get("attribution")}
                      if music else None),
            "render": render}
        movie.write_json(folder / "analysis.json", analysis)
        db.record_analysis(cfg.database, folder.name, analysis, folder / "analysis.json")
        db.record_files(cfg.database, folder.name, folder)
        db.set_clip_status(cfg.database, folder.name, "rendered")
        db.set_mature_flag(cfg.database, folder.name, draft.mature)        # a warning tag; never skips the story
        qa.record(cfg, folder, analysis["description_full"])
        _bookkeeping(cfg, folder, draft, shown_clips, shown_stills)
        return folder
    except Exception as exc:
        try:
            db.set_clip_status(cfg.database, folder.name, "failed", f"movie: {exc}"[:300])
        except Exception:
            pass
        raise


def _bookkeeping(cfg: Config, folder: Path, draft: Draft, clips: list[dict], stills: list[dict]) -> None:
    """Hook use, repeat protection and routing. A failure here never loses a finished Short."""
    def step(what, action):
        try:
            action()
        except Exception:
            log.exception("[%s] could not %s (ignored)", folder.name, what)

    def hook():
        db.set_hook(cfg.database, folder.name, draft.hook_pattern)
        hookbank.record_use(cfg, draft.hook_pattern)

    def prints():
        from .imagesearch import hashes_of
        from .videosearch import window_prints
        db.add_used_pictures(cfg.database, hashes_of([s["file"] for s in stills]))
        db.add_used_clips(cfg.database, [p for c in clips for p in window_prints(c["file"])])

    def route():
        from .routing import assign_routes
        assign_routes(cfg)

    step("count the hook pattern", hook)
    step("remember the film", lambda: movie.remember(cfg, draft))
    step("remember its footage", prints)
    step("route it", route)


# ------------------------------------------------------------------ stage 2
def run_batch(cfg: Config, count: int, only: list[str] | None = None, dry_run: bool = False,
              max_seconds: float = MAX_SECONDS, bank_file: Path | None = None) -> dict:
    """Render the queued Shorts, at most `count`, one at a time. -> {'made': [folders], 'failed': [(bucket, why)]}."""
    if cfg.raw.get("general", {}).get("autopost", False):
        log.warning("config has autopost=true; ignored - this tool never uploads")
    db.init_db(cfg.database)
    wl = movie.load_watchlist()
    queue_file = movie.work_dir(cfg) / "queue.json"
    queue = movie._read_json(queue_file, {})
    items = [Path(p) for p in queue.get("items", []) if (Path(p) / "item.json").is_file()]
    if only:
        items = [p for p in items if any(p.name.endswith(f"-{name}") for name in only)]
    items = items[:max(1, int(count))]
    result = {"made": [], "failed": [], "queued": [p.name for p in items]}
    if dry_run:
        return result
    seen_buckets: set[str] = set()
    for item in items:
        bucket = item.name.split("-", 3)[-1]
        if bucket in seen_buckets:
            continue
        seen_buckets.add(bucket)
        try:
            folder = render_short(cfg, wl, item, min(float(max_seconds), MAX_SECONDS))
            result["made"].append(str(folder))
            shutil.rmtree(item, ignore_errors=True)
        except Exception as exc:
            log.exception("movie: %s failed to render", bucket)
            result["failed"].append((bucket, str(exc)[:300]))
    movie.write_json(movie.work_dir(cfg) / "last_batch.json", {"made": result["made"], "run_id": queue.get("run_id")})
    return result


# ------------------------------------------------------------------ stage 3
def check_short(cfg: Config, folder: Path) -> list[str]:
    """Problems of one finished movie Short ([] = passed)."""
    from .worker import probe_duration
    try:
        analysis = json.loads((folder / "analysis.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ["analysis.json is missing or unreadable"]
    problems = qa.check(cfg, folder / "clip.mp4", analysis.get("description_full", ""))
    try:
        seconds = probe_duration(cfg, folder / "clip.mp4")
        if seconds >= MAX_SECONDS:
            problems.append(f"{seconds:.1f}s long, must be under {MAX_SECONDS:g}s")
    except Exception as exc:
        problems.append(f"could not read the length ({str(exc)[:80]})")
    render = analysis.get("render") or {}
    if render.get("clips", 0) < MIN_CLIPS and render.get("stills", 0) < MIN_STILLS:
        problems.append(f"too few visuals: {render.get('clips', 0)} clips, {render.get('stills', 0)} stills")
    if render.get("source_audio") != "stripped":
        problems.append("source audio was not confirmed stripped")
    if not render.get("music"):
        problems.append("no background music")
    if analysis.get("autopost") is not False:
        problems.append("autopost is not false")
    return problems


def run_qa(cfg: Config, latest: int) -> list[tuple[str, list[str]]]:
    """The newest batch's Shorts (at most `latest`), re-checked; problems are saved for the dashboard."""
    made = movie._read_json(movie.work_dir(cfg) / "last_batch.json", {}).get("made", [])
    out = []
    for path in made[-max(1, int(latest)):]:
        folder = Path(path)
        if not folder.is_dir():
            continue                                              # already rejected / uploaded in the dashboard
        problems = check_short(cfg, folder)
        try:
            db.set_qa(cfg.database, folder.name, problems)
        except Exception:
            log.exception("movie: could not save the QA result (ignored)")
        out.append((folder.name, problems))
    return out
