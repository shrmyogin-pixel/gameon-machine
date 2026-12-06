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
from datetime import datetime, timedelta, timezone
from pathlib import Path

import re

from . import (db, hookbank, movie, movie_beats, movie_cta, movie_frame, movie_hashtags, movie_media, movie_qa, movie_route,
               movie_vet, qa)
from .config import PROJECT_ROOT, Config, expand_path
from .movie import MAX_SECONDS, Draft, MovieError, NoFootage
from .movie_trends import norm as movie_trends_norm

log = logging.getLogger("clipper")

PLATFORM = "movie"
MIN_CLIPS = 10                 # clips for a "video" Short (fewer = a "mixed" one)
MIN_VISUALS = 7                # the fewest visuals (clips + stills) of any movie Short
CUT_MIN, CUT_MAX = 2.5, 5.5    # 4.0 refused films that had 7-9 good visuals (Se7en, Terminator 2); the opening shot stays short
MAX_VISUALS = 28
MOVIE_TAIL = 0.03              # picture after the voiceover: with the voice's own 0.05 s, under 0.15 s of quiet at the end
FILMS_PER_SLOT = 3             # a film without footage is replaced by the next candidate, this many films at most
STILL_SUFFIXES = ("movie still", "film scene", "official still", "production still", "movie scene 4k", "film screenshot",
                  "widescreen still", "movie still HD")
# not a picture from the film: artwork with text, merchandise, video thumbnails
NOT_A_STILL = re.compile(r"\b(poster|wallpaper|logo|title card|thumbnail|fan ?art|blu-?ray|dvd|cover|interview|premiere|"
                         r"red carpet|trailer thumbnail|merch|ebay|etsy|redbubble|posterazzi|pinterest|cinemacon|d23|"
                         r"comic[- ]?con|presentation|panel|on stage|convention|attends|photocall|gala|"
                         r"title treatment)\b", re.I)
NOT_FOOTAGE = re.compile(r"\b(interview|featurette|behind the scenes|bts|making of|red carpet|premiere|junket|q ?& ?a|"
                         r"tv spot compilation|season \d+|episodes?|s\d+ ?e\d+|full movie|watch free)\b", re.I)
SPARE = 8                      # extra candidates collected, so the frame check can refuse some (and repeats)
PLATFORM_WORDS = {"Netflix", "Prime", "Amazon", "Apple", "Hulu", "Disney"}      # they also publish the namesake


def plan_cuts(total: float, clips: int, stills: int) -> tuple[str, int, int]:
    """-> (mode, clips shown, stills shown). Every cut lasts CUT_MIN..CUT_MAX seconds and there are at least MIN_VISUALS
    of them; clips are used first and stills fill the rest. Raises MovieError when there are too few of both."""
    most = min(int((total + 1e-9) // CUT_MIN), MAX_VISUALS)
    least = max(MIN_VISUALS, math.ceil((total - 1e-9) / CUT_MAX))
    n = min(most, clips + stills)
    if n < least:
        raise NoFootage(f"only {clips} clip(s) and {stills} still(s): need {least} visuals")
    use = min(clips, n)
    mode = "video" if use >= MIN_CLIPS else "mixed" if use else "photo"
    return mode, use, n - use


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
def good_still(path: Path, colour: bool = False) -> bool:
    """A widescreen picture that is not a title card (posters are tall; save_picture already refused low-res ones)."""
    import cv2
    img = cv2.imread(str(path))
    if img is None or img.shape[1] < img.shape[0] * 1.3 or movie_frame.is_title_card(img):
        return False
    return not (colour and movie_frame.is_monochrome(img))     # a black-and-white photo is not from a colour film


def unwanted_for(wl: dict, draft: Draft, film: str):
    """A test for video / picture titles that belong to another film of the franchise."""
    from .videosearch import other_film
    year = draft.year if film == draft.films[0] else ""
    avoid = wl["settings"].get("not_footage", {}).get(film, [])
    return lambda title: other_film(film, title, year, avoid)


# capitalised words of a film's opening sentences that would fit any film
COMMON = {"American", "British", "Indian", "Korean", "Japanese", "French", "Pictures", "Studios", "Animation", "Films",
          "Productions", "Entertainment", "Released", "English", "United", "States", "Kingdom", "Directed", "Written",
          "Produced", "Starring", "Based", "Their", "Company", "January", "February", "March", "April", "August",
          "September", "October", "November", "December"}


def namesake_year(draft: Draft, film: str) -> str:
    """The year when Wikipedia files this film as "<title> (2026 film)", i.e. other films have the same title."""
    from urllib.parse import unquote
    main = draft.sources[0]
    if film != draft.films[0] or not main.film:
        return ""
    found = re.search(r"\((?:(\d{4}) )?film\)", unquote(main.link).replace("_", " "))
    return (found[1] or draft.year) if found else ""


def confirm_video(draft: Draft, film: str):
    """For a film that shares its title: a video counts only when its description names this year or these people."""
    from . import videosearch
    if not namesake_year(draft, film):
        return None
    refused = not_this_one(draft, film, PLATFORM_WORDS)

    def confirm(video: dict) -> bool:
        text = videosearch.video_text(video["url"])
        if text and not refused(text) and not NOT_FOOTAGE.search(text.split("\n")[0]):
            return True
        log.info("movie: video not confirmed as this %s: %s", film, video["url"])
        return False
    return confirm


def not_this_one(draft: Draft, film: str, ignore: set | frozenset = frozenset()):
    """A test for pictures that may show a namesake: nothing names this film's year, studio or people."""
    year = namesake_year(draft, film)
    if not year:
        return lambda text: False
    title = set(re.findall(r"\w+", film.lower()))
    names = {w for w in re.findall(r"\b[A-Z][a-z]{4,}\b", draft.sources[0].text[:900])
             if w not in COMMON and w not in ignore and w.lower() not in title}
    mark = re.compile(r"(?<![0-9a-z])(?:" + "|".join([year, *sorted(names)]) + r")(?![0-9a-z])", re.I)
    return lambda text: not mark.search(re.sub(r"/uploads/\d{4}/", "/", text))      # an upload date says nothing


def either(*tests):
    return lambda text: any(test(text) for test in tests)


def shown_before(cfg: Config, wl: dict, read) -> list:
    """Fingerprints (read = db.recent_used_clips / _pictures) of what Shorts showed in the last scene_repeat_days."""
    days = float(wl["settings"].get("scene_repeat_days", 0))
    if days <= 0:
        return []
    since = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
    try:
        return read(cfg.database, since)
    except Exception:
        log.exception("movie: could not read what was shown before (ignored)")
        return []


def collect_clips(cfg: Config, wl: dict, draft: Draft, folder: Path, need: int) -> list[dict]:
    """Muted clips of the Short's film(s) from official studio channels (own recordings first)."""
    from . import videosearch
    if not cfg.news.get("video", True):
        return []
    out: list[dict] = []
    seen = shown_before(cfg, wl, db.recent_used_clips)
    each = math.ceil(need / len(draft.films))
    for i, film in enumerate(draft.films):
        sub = folder / f"film{i}"
        sub.mkdir(exist_ok=True)
        try:
            got = videosearch.fetch_clips(cfg, [film], sub, PROJECT_ROOT / "assets" / "movies", min(each, need - len(out)),
                                          float(cfg.news["image_timeout"]), kind="movie",
                                          youtube=bool(cfg.news.get("youtube", True)), seen=seen,
                                          official=wl["settings"]["official_channels"],
                                          unwanted=either(unwanted_for(wl, draft, film), NOT_FOOTAGE.search),
                                          confirm=confirm_video(draft, film), year=str(draft.year or ""),
                                          open_accounts=bool(wl["settings"].get("dailymotion_any_account")),
                                          accounts=wl["settings"].get("dailymotion_accounts"))
        except Exception:
            log.exception("movie: video hunt for %s failed (using stills)", film)
            got = []
        for clip in got:
            if movie_frame.mostly_title_card(movie_frame.video_frames(Path(clip["file"]))):
                log.info("movie: dropped a title-card clip")
                continue
            if movie_frame.has_black_frames(Path(clip["file"])):
                log.info("movie: dropped a clip that goes black")
                continue
            dest = folder / f"news_video_{len(out) + 1}.mp4"
            Path(clip["file"]).replace(dest)
            out.append({**clip, "file": dest, "film": i})
        shutil.rmtree(sub, ignore_errors=True)
        if len(out) >= need:
            break
    return out


def collect_stills(cfg: Config, wl: dict, draft: Draft, folder: Path, need: int, clips: list[dict]) -> list[dict]:
    """Distinct stills: the article's own pictures, searched film stills, then frames of the fetched clips."""
    from . import imagesearch
    from .news import Story, clip_frames
    from .newsimage import fetch_news_images, is_duplicate, set_wikimedia_contact
    set_wikimedia_contact(str(cfg.news.get("wikimedia_contact", "")))
    timeout = float(cfg.news["image_timeout"])
    out: list[dict] = []
    main = draft.sources[0]
    colour = int(draft.year or 0) >= 1980                     # e.g. real 1940 photographs turn up for a war film
    usable = lambda path: good_still(path, colour)
    web = bool(wl["settings"].get("web_image_search"))         # False: only sources whose owner and licence are known
    if web and not main.film and len(draft.films) == 1:
        try:
            story = Story(1, main.outlet, main.title, "", main.link, main.published or datetime.now())
            out = [{**f, "kind": "article"} for f in fetch_news_images(story, folder, timeout, 8) if usable(f["file"])]
        except Exception:
            log.exception("movie: article pictures failed (ignored)")
    seen = shown_before(cfg, wl, db.recent_used_pictures)
    if seen:
        out = [f for f in out if not any(is_duplicate(h, s)
                                         for h in imagesearch.hashes_of([f["file"]]) for s in seen)]
    for i, film in enumerate(draft.films):
        want = math.ceil((need - len(out)) / (len(draft.films) - i))
        if want <= 0:
            break
        known = imagesearch.hashes_of([v["file"] for v in out]) + seen
        year = namesake_year(draft, film)                      # searched and cached apart from the older namesake
        extra = imagesearch.fetch_topic_images(
            film, folder, cfg.data_dir / "image_cache" / f"movies{'' if web else '_free'}{year}", want, known,
            100 + len(out), timeout,
            suffixes=tuple(f"{year} {s}" for s in STILL_SUFFIXES) if year else STILL_SUFFIXES, max_downloads=need * 3,
            unwanted=either(unwanted_for(wl, draft, film), NOT_A_STILL.search, not_this_one(draft, film)),
            accept=usable, extra=movie_media.image_hits(film, str(draft.year or "")), web=web)
        out += [{**f, "kind": "topic", "film": i} for f in extra]
    if len(out) < need:
        out += [f for f in clip_frames(clips, folder, [v["file"] for v in out], need - len(out)) if usable(f["file"])]
    return out


def screen(cfg: Config, draft: Draft, items: list[dict], folder: Path,
           kept: list | tuple = ()) -> tuple[list[dict], list[str] | None]:
    """The candidates the frame check lets through, and what it refused (None = it could not be done). A candidate
    showing the same shot as an earlier one, or as one of the `kept` items, is refused as a repeat."""
    verdict = movie_vet.vet(cfg, draft.films, draft.year, draft.sources[0].text, [i["file"] for i in items], folder,
                            [i["file"] for i in kept])
    if verdict is None:
        return items, None
    for n, why in verdict.items():
        log.info("movie: refused %s (%s)", Path(items[n]["file"]).name, why)
    return [item for n, item in enumerate(items) if n not in verdict], [verdict[n] for n in sorted(verdict)]


# ------------------------------------------------------------------ visuals first
VISUALS_HOURS = 12             # a film's gathered visuals are reused this long, then gathered again
PREFLIGHT_SECONDS = 44.0       # a long voiceover: how many visuals to gather for it
PREFLIGHT_LEAST_SECONDS = 38.0 # a typical short one: fewer visuals than THIS needs means the film cannot be illustrated


def visuals_dir(cfg: Config, film: str, year: str) -> Path:
    key = re.sub(r"[^a-z0-9]+", "_", f"{film}_{year}".lower()).strip("_")[:60] or "film"
    return movie.work_dir(cfg) / "visuals" / key


def drop_visuals(cfg: Config, film: str, year: str) -> None:
    shutil.rmtree(visuals_dir(cfg, film, year), ignore_errors=True)


def _sweep_visuals(cfg: Config) -> None:
    """Gathered visuals of films that never got a script are removed after VISUALS_HOURS."""
    root = movie.work_dir(cfg) / "visuals"
    if not root.is_dir():
        return
    cutoff = datetime.now(timezone.utc) - timedelta(hours=VISUALS_HOURS)
    for sub in root.iterdir():
        try:
            if sub.is_dir() and datetime.fromtimestamp(sub.stat().st_mtime, timezone.utc) < cutoff:
                shutil.rmtree(sub, ignore_errors=True)
        except OSError:
            pass


def save_visuals(folder: Path, clips: list[dict], stills: list[dict], checked: bool, refused: list[str]) -> None:
    def rows(items):
        return [{**i, "file": str(Path(i["file"]).relative_to(folder))} for i in items]
    (folder / "manifest.json").write_text(json.dumps(
        {"at": datetime.now(timezone.utc).isoformat(), "clips": rows(clips), "stills": rows(stills), "checked": checked,
         "refused": refused}, ensure_ascii=False, default=str, indent=1), encoding="utf-8")


def load_visuals(cfg: Config, film: str, year: str, into: Path | None = None):
    """-> (clips, stills, checked, refused) gathered before the script was written, or None. With `into`, the files are
    copied there (the Short's own folder) and the rows point at the copies."""
    folder = visuals_dir(cfg, film, year)
    data = movie._read_json(folder / "manifest.json", None)
    if not isinstance(data, dict):
        return None
    try:
        if datetime.now(timezone.utc) - datetime.fromisoformat(data["at"]) > timedelta(hours=VISUALS_HOURS):
            return None
        out = []
        for key in ("clips", "stills"):
            rows = []
            for row in data[key]:
                src = folder / row["file"]
                if not src.is_file():
                    return None
                dest = (into / src.name) if into else src
                if into:
                    shutil.copyfile(src, dest)
                rows.append({**row, "file": dest})
            out.append(rows)
        return out[0], out[1], bool(data.get("checked")), list(data.get("refused") or [])
    except (KeyError, ValueError, OSError, TypeError):
        return None


def prepare_visuals(cfg: Config, wl: dict, source, film: str, year: str) -> tuple[bool, str]:
    """Gather and frame-check a film's clips and stills BEFORE its script is written or voiced (movie-tts). -> (True, '')
    when there are enough to fill a Short, (False, why) when not, so no writer call or voice is spent on a film that cannot
    be illustrated. The result is kept for the render, which reuses it instead of searching again. A failure of the
    search itself lets the film through (the render then searches as it always did)."""
    from types import SimpleNamespace
    import time
    from .render import has_audio
    if (cached := load_visuals(cfg, film, year)) is not None:
        clips, stills = cached[0], cached[1]
        try:
            plan_cuts(PREFLIGHT_LEAST_SECONDS, len(clips), len(stills))
            return True, ""
        except NoFootage as exc:
            return False, str(exc)
    _sweep_visuals(cfg)
    proxy = SimpleNamespace(films=[film], year=year, sources=[source], bucket="", actors=[])
    folder = visuals_dir(cfg, film, year)
    shutil.rmtree(folder, ignore_errors=True)
    folder.mkdir(parents=True, exist_ok=True)
    need = min(MAX_VISUALS, max(MIN_CLIPS, int((PREFLIGHT_SECONDS + MOVIE_TAIL) // CUT_MIN)))
    began = time.monotonic()
    try:
        clips = [c for c in collect_clips(cfg, wl, proxy, folder, min(need + SPARE // 2, MAX_VISUALS))
                 if not has_audio(cfg, c["file"])]
        clips, refused = screen(cfg, proxy, clips, folder)
        checked = refused is not None
        refused = refused or []
        stills: list[dict] = []
        if len(clips) < need:
            stills = collect_stills(cfg, wl, proxy, folder, need - len(clips) + SPARE, clips)
            stills, more = screen(cfg, proxy, stills, folder, clips)
            checked, refused = checked and more is not None, refused + (more or [])
    except Exception:
        log.exception("movie: visuals check for %s failed (the render will search again)", film)
        shutil.rmtree(folder, ignore_errors=True)
        return True, ""
    took = time.monotonic() - began
    try:
        plan_cuts(PREFLIGHT_LEAST_SECONDS, len(clips), len(stills))
    except NoFootage as exc:
        log.info("movie: visuals first: %s: %s (%.0f s); the writer is not asked", film, exc, took)
        shutil.rmtree(folder, ignore_errors=True)
        return False, str(exc)
    save_visuals(folder, clips, stills, checked, refused)
    log.info("movie: visuals first: %s: %d clip(s), %d still(s) ready in %.0f s", film, len(clips), len(stills), took)
    return True, ""


def cut_lengths(words: list, total: float, n: int) -> list[float]:
    """Seconds of each of `n` cuts: every one CUT_MIN..CUT_MAX, landing on the end of a spoken phrase where one is near."""
    marks = [float(w[1]) for w in words if str(w[2]).rstrip('"\'').endswith((".", "?", "!", ",", ":", ";"))]
    cuts = [0.0]
    for i in range(1, n):
        low = max(cuts[-1] + CUT_MIN, total - (n - i) * CUT_MAX)
        high = min(cuts[-1] + CUT_MAX, total - (n - i) * CUT_MIN)
        if i == 1:
            high = min(high, max(movie_beats.FIRST_CUT_MAX, low))      # the opening shot never holds long if the rest can carry it
        ideal = min(max(i * total / n, low), max(high, low))
        near = [m for m in marks if low <= m <= high]
        cuts.append(min(near, key=lambda m: abs(m - ideal)) if near else ideal)
    cuts.append(total)
    return [round(b - a, 3) for a, b in zip(cuts, cuts[1:])]


# ------------------------------------------------------------------ one Short
def hook_seconds(words: list) -> float:
    """How long the big hook stays: until its sentence has been spoken, 2-4 s. After that the frame is clear."""
    end = next((w[1] for w in words if str(w[2]).rstrip('"\'').endswith((".", "?", "!"))), 3.0)
    return round(min(max(end + 0.2, 2.0), 4.0), 2)


def new_folder(cfg: Config, bucket: str) -> Path:
    """data/clips/movie-<bucket>-<YYYYMMDD-HHMMSS>/ (a number is added if that exists)."""
    base = f"{PLATFORM}-{bucket.replace('_', '-')}-{datetime.now():%Y%m%d-%H%M%S}"
    folder, n = cfg.clips_dir / base, 1
    while folder.exists():
        n += 1
        folder = cfg.clips_dir / f"{base}-{n}"
    folder.mkdir(parents=True)
    return folder


def mention_times(words: list, names: list[str]) -> list[float | None]:
    """When each name is first said (seconds), searching on from the previous one; None when it never is."""
    out, start = [], 0
    for name in names:
        parts = set(movie.name_parts(name))
        hit = next((i for i in range(start, len(words))
                    if re.sub(r"[^a-z]", "", str(words[i][2]).lower().split("'")[0]) in parts), None)
        out.append(float(words[hit][0]) if hit is not None else None)
        start = hit + 1 if hit is not None else start
    return out


PORTRAIT_MIN = 600             # shortest side of a usable actor portrait
PHOTO_LEAD = 1.0               # an actor's photo starts at most this long before their name is said
PHOTO_LATE = 2.5               # ...or, named late in the previous cut, at most this long after it
PORTRAITS_EACH = 4            # different photos looked for per actor: a later mention shows another one
ACTOR_WORDS = re.compile(r"\b(actor|actress|performer|comedian|filmmaker)\b", re.I)
PHOTO_FILE = re.compile(r"\.(jpe?g|png)$", re.I)


COMMONS_API = "https://commons.wikimedia.org/w/api.php"
WIKIDATA_API = "https://www.wikidata.org/w/api.php"
PHOTO_PAUSE = 1.5              # seconds between Wikimedia requests: their robot policy, and no 429 bursts


def _api(cfg: Config, base: str, query: dict) -> dict:
    """One Wikimedia API call, paced. A 429 raises (WikimediaBusy / HTTPError): the caller gives up, never retries."""
    import time
    import urllib.parse
    from .newsimage import download_retry
    time.sleep(PHOTO_PAUSE)
    raw, _ = download_retry(f"{base}?{urllib.parse.urlencode({'format': 'json', **query})}", 3_000_000,
                            float(cfg.news["image_timeout"]), tries=1)
    return json.loads(raw.decode("utf-8", "replace"))


def portrait_candidates(cfg: Config, actors: list[str]) -> dict[int, list[tuple[str, str]]]:
    """{actor index: [(file name, picture url)]}: the Wikipedia article's lead photo, then the files of the actor's OWN
    Commons category (Wikidata P373), so a namesake ("Tom Holland" the director) is never shown. Only when the article
    describes an actor. Commons hosts only freely licensed files. Fewer candidates on any error, never an error."""
    out: dict[int, list[tuple[str, str]]] = {i: [] for i in range(len(actors))}
    try:
        data = _api(cfg, movie.WIKI_API, {"action": "query", "prop": "pageimages|description|pageprops",
                                          "piprop": "thumbnail|name", "pithumbsize": 1920, "ppprop": "wikibase_item",
                                          "redirects": 1, "titles": "|".join(actors)}).get("query") or {}
    except Exception as exc:
        log.info("movie: no actor photos (Wikipedia: %s)", type(exc).__name__)
        return out
    moved = {m["from"]: m["to"] for key in ("normalized", "redirects") for m in data.get(key, [])}
    pages = {pg.get("title"): pg for pg in (data.get("pages") or {}).values()}
    found = {}
    for i, actor in enumerate(actors):
        page = pages.get(moved.get(moved.get(actor, actor), moved.get(actor, actor))) or {}
        if ACTOR_WORDS.search(page.get("description") or ""):        # not sure it is this actor: no photos at all
            found[i] = page
            lead = (page.get("thumbnail") or {}).get("source", "")
            if lead and "/wikipedia/commons/" in lead:
                out[i].append((page.get("pageimage", ""), lead))
    ids = {i: (pg.get("pageprops") or {}).get("wikibase_item") for i, pg in found.items()}
    ids = {i: q for i, q in ids.items() if q}
    if not ids:
        return out
    try:
        entities = _api(cfg, WIKIDATA_API, {"action": "wbgetentities", "ids": "|".join(ids.values()),
                                            "props": "claims"}).get("entities") or {}
    except Exception as exc:
        log.info("movie: no Commons categories (Wikidata: %s)", type(exc).__name__)
        return out
    for i, qid in ids.items():
        claim = ((entities.get(qid) or {}).get("claims") or {}).get("P373") or [{}]
        category = ((claim[0].get("mainsnak") or {}).get("datavalue") or {}).get("value")
        if not category:
            continue
        try:
            files = _api(cfg, COMMONS_API, {"action": "query", "generator": "categorymembers",
                                            "gcmtitle": f"Category:{category}", "gcmtype": "file", "gcmlimit": 40,
                                            "prop": "imageinfo", "iiprop": "url|size", "iiurlwidth": 1920})
        except Exception as exc:
            log.info("movie: no Commons photos of %s (%s)", actors[i], type(exc).__name__)
            return out                                          # Wikimedia is busy: ask nothing more now
        have = {n for n, _ in out[i]}
        for pg in ((files.get("query") or {}).get("pages") or {}).values():
            name = pg.get("title", "").removeprefix("File:")
            info = (pg.get("imageinfo") or [{}])[0]
            if (PHOTO_FILE.search(name) and name.replace(" ", "_") not in {h.replace(" ", "_") for h in have}
                    and min(info.get("width", 0), info.get("height", 0)) >= PORTRAIT_MIN):
                out[i].append((name, info.get("thumburl") or info.get("url", "")))
    return out


def actor_portraits(cfg: Config, actors: list[str], folder: Path, avoid: list | None = None) -> dict[int, list[dict]]:
    """{actor index: [pictures]}: up to PORTRAITS_EACH different free photos per actor, each with a face, none a
    repeat of another or of a picture recent Shorts showed (`avoid`, fingerprints). Never raises."""
    import cv2
    import random
    import time
    import urllib.parse
    from .imagesearch import hash_of
    from .newsimage import download_retry, is_duplicate, set_wikimedia_contact
    set_wikimedia_contact(str(cfg.news.get("wikimedia_contact", "")))
    try:
        candidates = portrait_candidates(cfg, actors)
    except Exception as exc:
        log.info("movie: no actor portraits (%s)", type(exc).__name__)
        return {}
    recent = list(avoid or [])
    seen: list = []
    out: dict[int, list[dict]] = {}

    def keep(i: int, actor: str, dest: Path, name: str) -> None:
        out.setdefault(i, []).append(
            {"file": dest, "kind": "portrait", "film": i, "actor": actor,
             "credit": f"Photo of {actor}: Wikimedia Commons https://commons.wikimedia.org/wiki/File:"
                       f"{urllib.parse.quote(name.replace(' ', '_'))}"})

    for i, actor in enumerate(actors):
        options = candidates.get(i, [])
        lead, rest = options[:1], options[1:]
        random.Random(f"{actor}{datetime.now():%Y%m%d%H}").shuffle(rest)   # a different set from Short to Short
        spare = None                   # a photo recent Shorts showed: used only if this actor would get none
        for name, url in [*lead, *rest][:PORTRAITS_EACH * 2]:
            if len(out.get(i, [])) >= PORTRAITS_EACH:
                break
            dest = folder / f"portrait_{i}_{len(out.get(i, []))}.jpg"
            try:
                time.sleep(PHOTO_PAUSE)
                raw, _ = download_retry(url, 15_000_000, float(cfg.news["image_timeout"]), tries=1)
                dest.write_bytes(raw)
                img = cv2.imread(str(dest))
                mark = hash_of(dest)
                if (img is None or min(img.shape[:2]) < PORTRAIT_MIN or not movie_frame.opens_on_a_face([img])
                        or mark is None or any(is_duplicate(mark, old) for old in seen)):
                    dest.unlink(missing_ok=True)
                    continue
                if any(is_duplicate(mark, old) for old in recent):
                    if spare is None:
                        spare = (dest.with_name(f"portrait_{i}_spare.jpg"), name, mark)
                        dest.replace(spare[0])
                    else:
                        dest.unlink(missing_ok=True)
                    continue
            except Exception as exc:
                log.info("movie: a photo of %s was not used (%s)", actor, type(exc).__name__)
                dest.unlink(missing_ok=True)
                if "429" in str(exc) or type(exc).__name__ == "WikimediaBusy":
                    if spare and not out.get(i):
                        keep(i, actor, spare[0], spare[1])
                    return out                                  # Wikimedia asked us to slow down: stop here
                continue
            seen.append(mark)
            keep(i, actor, dest, name)
        if spare and not out.get(i):
            seen.append(spare[2])
            keep(i, actor, spare[0], spare[1])                  # better a repeat than no face at all
        elif spare:
            spare[0].unlink(missing_ok=True)
    log.info("movie: actor photos: %s", ", ".join(f"{a} {len(out.get(i, []))}" for i, a in enumerate(actors)))
    return out


def name_moments(words: list, names: list[str]) -> list[tuple[float, int]]:
    """[(seconds, actor index)] for every time an actor's name is said, first name or surname."""
    keys = [set(movie.name_parts(n)) for n in names]
    out = []
    for w in words:
        word = re.sub(r"[^a-z]", "", str(w[2]).lower().split("'")[0])
        for i, parts in enumerate(keys):
            if word in parts and not (out and out[-1][1] == i and float(w[0]) - out[-1][0] < 1.5):
                out.append((float(w[0]), i))                     # "Tobey Maguire" is one mention, not two
    return out


def follow_script(draft: Draft, words: list, total: float, clips: list[dict], stills: list[dict],
                  n: int, portraits: dict | None = None) -> list[dict] | None:
    """For a Short comparing several films (showdown): `n` visuals in cut order, each cut taken from the film whose
    actor the narration is talking about at that moment (from the word where the actor is named until the next one).
    With `portraits` ({actor: [photos]}), a cut in which an actor's name is said shows a photo of that actor - a
    different one each time - and their film follows. None when the actors cannot all be found in the voiceover;
    then the usual order is kept."""
    if len(draft.films) < 2 or len(draft.actors) != len(draft.films) or n <= 0:
        return None
    times = mention_times(words, draft.actors)
    if any(t is None for t in times):
        log.info("movie: not every actor is named in the voiceover; visuals keep the usual order")
        return None
    pools: dict = {i: [] for i in range(len(draft.films))}
    loose: list[dict] = []
    for item in [*clips, *stills]:                         # clips first within each film
        (pools[item["film"]] if item.get("film") in pools else loose).append(item)
    photos = {i: list(v if isinstance(v, list) else [v]) for i, v in (portraits or {}).items()}
    moments = name_moments(words, draft.actors)
    out, at, nxt = [], 0.0, 0
    for length in cut_lengths(words, total, n):
        middle = at + length / 2
        seg = max([i for i, t in enumerate(times) if t <= middle] or [0])
        order = sorted(pools, key=lambda i: (abs(i - seg), i))     # its own film, else the nearest one
        due = []                       # names said before this cut's opening moment: a photo never shows early
        while nxt < len(moments) and moments[nxt][0] < at + min(PHOTO_LEAD, length / 2):
            due.append(moments[nxt])
            nxt += 1
        said = [i for t, i in due[-1:] if t >= at - PHOTO_LATE and photos.get(i)]
        last = out[-1] if out else {}
        pick = None
        if said and not (last.get("kind") == "portrait" and last.get("film") == said[0]):
            pick = photos[said[0]].pop(0)                          # that actor's face as the name is said
        pick = pick or next((pools[i].pop(0) for i in order if pools[i]), None) or (loose.pop(0) if loose else None)
        if pick is None:
            break
        out.append(pick)
        at += length
    return out if len(out) == n else None


def render_short(cfg: Config, wl: dict, item_dir: Path, max_seconds: float) -> Path:
    from .news import _recently_used_pictures, choose_music
    from .news_render import render_news_video
    from .render import has_audio
    data = json.loads((item_dir / "item.json").read_text(encoding="utf-8"))
    draft = movie.from_json(data["draft"])
    words, dur = data["words"], float(data["duration"])
    total = dur + MOVIE_TAIL
    if total >= max_seconds or total >= MAX_SECONDS:
        raise MovieError(f"{total:.1f}s is not under {min(max_seconds, MAX_SECONDS):g}s")
    main = draft.sources[0]
    folder = new_folder(cfg, draft.bucket)
    db.add_clip(cfg.database, PLATFORM, draft.bucket, folder.name, stream=main.link, lang="en", moment_kind="movie",
                moment_at=datetime.now().isoformat(timespec="seconds"), pre_score=draft.pre_score,
                source_url=None if main.film else main.link)
    try:
        shutil.copyfile(item_dir / "voiceover.wav", folder / "voiceover.wav")
        (folder / "script.txt").write_text(draft.script + "\n", encoding="utf-8")
        need = min(MAX_VISUALS, max(MIN_CLIPS, int(total // CUT_MIN)))
        ready = (load_visuals(cfg, main.film, draft.year, folder)
                 if main.film and len(draft.films) == 1 and movie_trends_norm(draft.films[0]) == movie_trends_norm(main.film)
                 else None)                                       # gathered and frame-checked before the script (visuals first)
        if ready:
            clips, stills, checked, refused = ready
            log.info("movie: %s: using the %d clip(s) and %d still(s) gathered before the script", main.film, len(clips), len(stills))
        else:
            clips = collect_clips(cfg, wl, draft, folder, min(need + SPARE // 2, MAX_VISUALS))
            for clip in clips:
                if has_audio(cfg, clip["file"]):
                    raise MovieError(f"{clip['file'].name} still has source audio")
            clips, refused = screen(cfg, draft, clips, folder)
            checked = refused is not None
            refused = refused or []
            stills = []
        if len(clips) >= need:                                    # enough clips to need no stills at all
            mode, n_clips, n_stills = plan_cuts(total, len(clips), 0)
        else:
            short = need - len(clips) - len(stills)               # the gathered stills first, then more only if short
            if short > 0 or not ready:
                extra = collect_stills(cfg, wl, draft, folder, max(short, 0) + SPARE, clips)
                extra, more = screen(cfg, draft, extra, folder, [*clips, *stills])
                stills = [*stills, *extra]
                checked, refused = checked and more is not None, refused + (more or [])
            mode, n_clips, n_stills = plan_cuts(total, len(clips), len(stills))
        shown_clips, shown_stills = clips[:n_clips], stills[:n_stills]
        visuals = movie_frame.calm_ending(movie_frame.face_first(
            interleave([c["file"] for c in shown_clips], [s["file"] for s in shown_stills])))
        faces = (actor_portraits(cfg, draft.actors, folder, _recently_used_pictures(cfg))
                 if len(draft.actors) >= 2 else {})
        if aligned := follow_script(draft, words, total, clips, stills, n_clips + n_stills, faces):
            visuals = [x["file"] for x in aligned]             # each actor's film while the script talks about them
            shown_clips = [x for x in aligned if x in clips]
            shown_stills = [x for x in aligned if x in stills or x.get("kind") == "portrait"]
        track = choose_music(cfg, folder.name)
        info = {"hook": draft.hook, "headline": draft.headline, "kind": "news", "outlet": main.outlet.split(" (")[0],
                "title": draft.title, "images": visuals, "music": track, "lang": "en", "subjects": draft.films,
                "badge": draft.badge, "voice_file": "voiceover.wav", "exact_cuts": True,
                "framing": "focus", "layout": "movie", "hard_cuts": True,
                "hook_seconds": hook_seconds(words), "watermark": movie_frame.channel_mark(
                    expand_path(str(movie.settings(cfg)["watermark_file"])), str(movie.settings(cfg)["channel_name"])),
                "cut_seconds": cut_lengths(words, total, len(visuals)),
                "crops": {str(c["file"]): movie_frame.clip_filter(c["file"]) for c in shown_clips}}
        channel = movie.settings(cfg)
        info.update(tail=MOVIE_TAIL, loop=True,
                    cta={"from": movie_cta.starts_at(total), "handle": channel["channel_handle"]})
        if movie.settings(cfg)["render_on"] == "runpod":
            from . import runpod_helper
            info["remote_render"] = runpod_helper.render
        render = render_news_video(cfg, folder, info, words, dur)
        render.update(mode=mode, clips=len(shown_clips), stills=len(shown_stills), source_audio="stripped",
                      third_party_clips=sum(bool(c.get("third_party")) for c in shown_clips), hook_seconds=info["hook_seconds"],
                      visuals_checked=checked, visuals_refused=refused)

        # a frame taken from a clip still needs that clip's credit
        urls = {s["url"] for s in shown_stills if s["kind"] == "frame"}
        credited = shown_clips + [c for c in clips[n_clips:] if c["url"] in urls]
        photos = [s["credit"] for s in shown_stills if s.get("credit")]      # free-licence photos: actors, Flickr
        credit = movie.credit_line(draft, list(dict.fromkeys([*(c["credit"] for c in credited), *photos])))
        music = render.get("music")
        lines = [draft.description, movie.follow_line(cfg)]
        if draft.bucket == "ending_explained":
            lines.append("Contains spoilers.")
        if any(s.outlet.startswith("Wikipedia") for s in draft.sources):
            lines.append("Facts adapted from Wikipedia, CC BY-SA 4.0: https://creativecommons.org/licenses/by-sa/4.0/")
        if any("Fandom" in s.outlet for s in draft.sources):
            lines.append("Comic facts adapted from the Marvel / DC Database (Fandom), CC BY-SA 3.0: "
                         "https://creativecommons.org/licenses/by-sa/3.0/")
        if any(s["kind"] not in ("frame", "portrait") for s in shown_stills):
            lines.append("Stills: article pictures and web image search; artwork belongs to its studios and owners")
        if movie_media.tmdb_enabled():
            lines.append(movie_media.TMDB_NOTICE)
        if music and music.get("attribution"):
            lines.append(music["attribution"])
        analysis = {
            "post": True, "status": "edited", "autopost": False, "needs_human_review": True,
            "score": draft.score, "reason": draft.score_reason, "banger": False, "sensitive": draft.sensitive, "sensitive_reason": draft.sensitive_reason,
            "start": 0.0, "end": round(dur, 2), "title": draft.title, "hook": draft.hook.upper(), "meme_caption": [],
            "tags": draft.tags, "hashtags": draft.hashtags, "description": draft.description,
            "social_hashtags": movie_hashtags.build(draft.bucket, draft.films, draft.verified, draft.signals, draft.actors),
            "description_full": "\n".join([*lines, credit]), "credit_line": credit,
            "movie": {"channel": channel["channel_name"], "handle": channel["channel_handle"], "cta": info.get("cta"),
                      "bucket": draft.bucket, "films": draft.films, "headline": main.title, "script": draft.script,
                      "voice": data["voice"], "critics": draft.critics, "mature": draft.mature,
                      "signals": draft.signals, "pre_score": draft.pre_score, "ai_score": draft.score,
                      "actors": draft.actors, "verified": {k: (draft.verified or {}).get(k) for k in
                                                           ("canonical_title", "directors", "cast") if (draft.verified or {}).get(k)},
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
        third = render["third_party_clips"]
        notes = movie_beats.check_beats(words, info["cut_seconds"], total, float(info["cta"]["from"]))
        if third:
            notes.append(f"{third} clip(s) come from other accounts' uploads (Dailymotion), not a studio channel: "
                         "check the footage and watch for a copyright claim")
        qa.record(cfg, folder, analysis["description_full"], notes or None)
        _bookkeeping(cfg, folder, draft, shown_clips, shown_stills)
        if main.film:
            drop_visuals(cfg, main.film, draft.year)             # the copies in the Short's folder are all that is needed now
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
def render_slot(cfg: Config, wl: dict, item: Path, queue: dict, max_seconds: float,
                bank_file: Path | None = None) -> Path:
    """Render one queued slot. A film with too little clean footage is noted and, unless the user chose it with
    --film, the next candidate is written, voiced and rendered instead. Raises the last failure."""
    bucket = item.name.split("-", 3)[-1]
    label = item.name.split("-")[2]
    for attempt in range(1, FILMS_PER_SLOT + 1):
        try:
            folder = render_short(cfg, wl, item, max_seconds)
            shutil.rmtree(item, ignore_errors=True)
            return folder
        except NoFootage as exc:
            draft = movie._read_json(item / "item.json", {}).get("draft") or {}
            if bucket == "announcements_roundup" or not draft.get("films"):
                raise
            movie.note_no_footage(cfg, draft["films"][0])
            shutil.rmtree(item, ignore_errors=True)
            if queue.get("film") or attempt == FILMS_PER_SLOT:
                raise
            log.warning("movie: %s: %s: %s; trying the next candidate", bucket, draft["films"][0], exc)
            try:
                item = movie.replacement(cfg, wl, bucket, queue, f"{label}r{attempt}", max_seconds, bank_file)
            except Exception as why:
                raise NoFootage(f"{draft['films'][0]}: {exc}; no other candidate: {str(why)[:160]}")


REFILL_TRIES = 3               # other buckets tried for each slot that rendered nothing


def refill(cfg: Config, wl: dict, queue: dict, lost: list[str], result: dict, seconds: float,
           bank_file: Path | None, limit: int | None = None) -> None:
    """Each lost slot is written, voiced and rendered again from another bucket, so a batch is not cut short by
    a few films without footage. Buckets that already failed in this batch are not asked again. `limit` is a hard
    cap: once that many Shorts are made, nothing more is written, voiced or rendered."""
    failed = {b for b, _ in result["failed"]}
    spare = [b for b in movie.BUCKET_NAMES if b not in failed]
    for label in lost:
        for k in range(REFILL_TRIES):
            if not spare or (limit is not None and len(result["made"]) >= limit):
                return
            bucket = spare.pop(0)
            try:
                item = movie.replacement(cfg, wl, bucket, queue, f"{label}x{k}", seconds, bank_file)
                folder = render_slot(cfg, wl, item, queue, seconds, bank_file)
                result["made"].append(str(folder))
                log.info("movie: lost slot %s refilled from %s", label, bucket)
                spare.append(bucket)                       # it worked: it may serve again later
                break
            except Exception as exc:
                log.warning("movie: refill from %s failed: %s", bucket, str(exc)[:200])
                result["failed"].append((bucket, str(exc)[:300]))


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
    limit = max(1, int(count))                                # 7 for movie.bat / movie7.bat: refills never go past it
    items = items[:limit]
    result = {"made": [], "failed": [], "queued": [p.name for p in items]}
    if dry_run:
        return result
    seconds = min(float(max_seconds), MAX_SECONDS)
    log.info("movie: routes: %s", movie_route.summary(cfg))
    lost: list[str] = []                                   # slots that rendered nothing, to be refilled below
    for item in items:                                     # a bucket may hold several slots in a long batch
        bucket = item.name.split("-", 3)[-1]
        try:
            folder = render_slot(cfg, wl, item, queue, seconds, bank_file)
            result["made"].append(str(folder))
        except Exception as exc:
            log.exception("movie: %s failed to render", bucket)
            result["failed"].append((bucket, str(exc)[:300]))
            lost.append(item.name.split("-")[2])
    if lost and not queue.get("film") and not only:
        refill(cfg, wl, queue, lost, result, seconds, bank_file, limit)
    movie.write_json(movie.work_dir(cfg) / "last_batch.json", {"made": result["made"], "run_id": queue.get("run_id")})
    return result


# ------------------------------------------------------------------ stage 3
def picture_problems(cfg: Config, clip: Path) -> list[str]:
    """One pass over the finished Short: black or frozen stretches in the middle of the frame (the text above and below
    does not hide them), and the delivery contract of the file itself."""
    from .render import _ffmpeg_out, _slot
    if not clip.is_file():
        return []
    with _slot(cfg):
        _, out = _ffmpeg_out(cfg, ["-i", clip, "-an", "-vf",
                                   "crop=iw:ih*0.2:0:ih*0.3,blackdetect=d=0.1:pix_th=0.08,freezedetect=n=-60dB:d=2",
                                   "-f", "null", "-"], timeout=300)
    return [*(f"black picture at {float(x):.1f}s" for x in re.findall(r"black_start:([\d.]+)", out)),
            *(f"frozen picture at {float(x):.1f}s" for x in re.findall(r"freeze_start: ([\d.]+)", out)),
            *contract_problems(out.split("Output #0")[0])]


def contract_problems(info: str) -> list[str]:
    """What `ffmpeg -i` must say about a finished movie Short."""
    want = {"H.264 video": r"Video: h264\b", "yuv420p": r"Video: .*\byuv420p", "1080x1920": r"Video: .*\b1080x1920\b",
            "30 fps": r"Video: .*\b30 fps\b", "AAC sound": r"Audio: aac\b"}
    return [f"the file is not {name}" for name, regex in want.items() if not re.search(regex, info)]


def face_behind_pill(clip: Path, start: float, end: float) -> bool:
    """A face where the Follow + Subscribe pill sits (sampled frames of the ending)."""
    import cv2
    finder = movie_frame._cascade()
    left, right = movie_cta.PILL_X - movie_cta.PILL_W // 2, movie_cta.PILL_X + movie_cta.PILL_W // 2
    top, bottom = movie_cta.PILL_Y - movie_cta.PILL_H // 2, movie_cta.PILL_Y + movie_cta.PILL_H // 2
    moments = tuple(start + (end - start) * x for x in (0.15, 0.5, 0.85))
    for frame in movie_frame.video_frames(clip, moments):
        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        for x, y, w, h in finder.detectMultiScale(gray, scaleFactor=1.1, minNeighbors=7, minSize=(200, 200)):
            if x < right and x + w > left and y + h * 0.15 < bottom and y + h * 0.85 > top:
                return True
    return False


def contact_sheet(cfg: Config, folder: Path) -> Path:
    """A frame every 2 s of a finished Short, for looking at it: data/movie_work/qa/<name>.jpg (not in the clip folder)."""
    from .render import _ffmpeg_out, _slot
    out = movie.work_dir(cfg) / "qa" / f"{folder.name}.jpg"
    out.parent.mkdir(parents=True, exist_ok=True)
    with _slot(cfg):
        _ffmpeg_out(cfg, ["-i", folder / "clip.mp4", "-an", "-vf", "fps=1/2,scale=270:480,tile=6x5", "-frames:v", "1",
                          "-update", "1", out], timeout=300)
    return out


def check_short(cfg: Config, folder: Path) -> list[str]:
    """Problems of one finished movie Short ([] = passed)."""
    from .worker import probe_duration
    try:
        analysis = json.loads((folder / "analysis.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ["analysis.json is missing or unreadable"]
    problems = qa.check(cfg, folder / "clip.mp4", analysis.get("description_full", ""))
    problems += picture_problems(cfg, folder / "clip.mp4")
    problems += movie_qa.problems(folder, analysis)
    try:
        seconds = probe_duration(cfg, folder / "clip.mp4")
        if seconds >= MAX_SECONDS:
            problems.append(f"{seconds:.1f}s long, must be under {MAX_SECONDS:g}s")
    except Exception as exc:
        problems.append(f"could not read the length ({str(exc)[:80]})")
    render = analysis.get("render") or {}
    cuts, length = render.get("clips", 0) + render.get("stills", 0), float(render.get("duration_s") or 0)
    if cuts < MIN_VISUALS:
        problems.append(f"too few visuals: {render.get('clips', 0)} clips, {render.get('stills', 0)} stills")
    elif not CUT_MIN - 0.05 <= length / cuts <= CUT_MAX + 0.05:
        problems.append(f"cuts last {length / cuts:.1f}s, outside {CUT_MIN:g}-{CUT_MAX:g}s")
    if render.get("visuals_checked") is False:
        problems.append("the pictures were not checked for watermarks or wrong footage: look at every shot")
    cta = (analysis.get("movie") or {}).get("cta")
    if cta and (folder / "clip.mp4").is_file() and face_behind_pill(folder / "clip.mp4", float(cta["from"]), length):
        problems.append("a face may be behind the Follow + Subscribe pill")
    if render.get("source_audio") != "stripped":
        problems.append("source audio was not confirmed stripped")
    if not render.get("music"):
        problems.append("no background music")
    if analysis.get("autopost") is not False:
        problems.append("autopost is not false")
    return problems


def run_qa(cfg: Config, latest: int, frames: bool = False) -> list[tuple[str, list[str]]]:
    """The newest batch's Shorts (at most `latest`), re-checked; problems are saved for the dashboard."""
    made = movie._read_json(movie.work_dir(cfg) / "last_batch.json", {}).get("made", [])
    out = []
    for path in made[-max(1, int(latest)):]:
        folder = Path(path)
        if not folder.is_dir():
            continue                                              # already rejected / uploaded in the dashboard
        problems = check_short(cfg, folder)
        if (frames or problems) and (folder / "clip.mp4").is_file():      # a flagged Short always gets its sheet
            try:
                sheet = contact_sheet(cfg, folder)
                log.info("movie: contact sheet: %s", sheet)
                if problems:
                    problems.append(f"look at the contact sheet: {sheet}")
            except Exception:
                log.exception("movie: could not make the contact sheet (ignored)")
        try:
            db.set_qa(cfg.database, folder.name, problems)
        except Exception:
            log.exception("movie: could not save the QA result (ignored)")
        out.append((folder.name, problems))
    return out
