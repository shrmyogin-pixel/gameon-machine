"""`media-job --job-dir media_jobs/<slug>`: one self-contained job folder -> reels_clean.mp4 + shorts_yt.mp4.

job.json: {slug, badge, script, sources: [youtube / themoviedb urls]}   (script.txt is the same script)

1. Visual supply   sources are fetched into assets/NN_* (NN = the source's number): YouTube trailers with yt-dlp
                   (video stream only), TMDB backdrops as high-res stills. A source that cannot be fetched is logged
                   and skipped, never fatal: long trailers are sub-clipped, stills get a Ken Burns (zoompan) move, so a
                   cut lands every 2.5-3.5 s whatever was found. Letterbox bars are cropped away before the 9:16 crop.
2. Voice           edge-tts, one call per sentence, ffmpeg silenceremove at both ends of each, joined with 0.10 s gaps (the
                   speech starts at 0.00 s), loudnorm to -14 LUFS (two pass). Kevin MacLeod music under it at 12 % volume.
3. Framing         centre-crop to 1080x1920 (setsar=1), no blur bars, no "Source:" burn-in; the badge sits below the
                   status bar and the karaoke captions are centred at 58 % of the height.
4. Export          H.264 yuv420p + AAC, -map_metadata -1: reels_clean.mp4 (no Subscribe badge) and shorts_yt.mp4 (the
                   Subscribe + bell pill over the last 3 s). The credits go to description.txt, never onto the picture.

Source audio is never used (CLAUDE.md rule 1); the Short is commentary over reframed clips.
"""
from __future__ import annotations

import asyncio
import contextlib
from datetime import date
import hashlib
import json
import logging
import math
import re
import shutil
import subprocess
import sys
import urllib.parse
import urllib.request
import wave
from collections import Counter
from dataclasses import dataclass, field
from itertools import zip_longest
from pathlib import Path

from . import movie_cta, music
from .config import Config, expand_path, get_env_key
from .db import CREDIT_PREFIX
from .profanity import mask
from .proc import run
from .render import (ENCODER_ARGS, FONT_DIRS, H, W, RenderError, _ass_text, _ass_time, _ffmpeg, _ffmpeg_out, _fp,
                     caption_fonts, pick_encoder, pop_caption_events)

log = logging.getLogger("clipper")

FPS = 30
X264_ARGS = ["-preset", "slow", "-crf", "18", "-maxrate", "10M", "-bufsize", "20M"]   # the local software encode
GAP = 0.10                                   # seconds between sentences (spec: 0.08-0.12)
LOOP_FADE = 0.03                             # music de-click at the very end; a real fade-out would be heard at the loop
CUT_MIN, CUT_MAX, CUT_TARGET = 2.5, 3.5, 3.0
VOICE_LUFS = -14.0
MUSIC_VOLUME = 0.12                          # linear: the music bed is at 12 % of its own level
SILENCE_DB = -50
BADGE_Y = 170                                # top edge of the badge text: below the status bar / Shorts top bar
CAPTION_Y = round(H * 0.58)                  # 1114: captions are centred at 58 % of the height
CTA_PILL_Y, CTA_HANDLE_Y = 1330, 1424        # lower than the movie default
CTA_CAPTION_Y = movie_cta.CAPTION_Y_ABOVE    # captions while the pill is up: a popped two-line caption at 58 % reaches it
MAX_SECONDS = 58.0
STILL_MIN_WIDTH = 1280
VIDEO_EXTS = {".mp4", ".mkv", ".webm", ".mov", ".m4v"}
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp"}
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
ABBREV = re.compile(r"(?:\b(?:[A-Za-z]\.){2,}$|\b(?:Jr|Sr|Mr|Mrs|Ms|Dr|vs|St|No)\.$)")


class JobError(Exception):
    pass


# ------------------------------------------------------------------ job file
def load_job(job_dir: Path) -> dict:
    try:
        job = json.loads((job_dir / "job.json").read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise JobError(f"cannot read {job_dir / 'job.json'}: {exc}")
    for key in ("slug", "badge", "script"):
        if not str(job.get(key, "")).strip():
            raise JobError(f"job.json has no '{key}'")
    job["script"] = " ".join(str(job["script"]).split())
    job["sources"], job["source_meta"] = normalize_sources(job.get("sources", []))
    if not job.get("bucket") and job.get("category"):             # "category" is the review dashboard's name for the bucket
        job["bucket"] = CATEGORY_ALIASES.get(str(job["category"]), str(job["category"]))
    return job


CATEGORY_ALIASES = {"trailer_breakdown": "trailer_poster_breakdown", "casting_news": "announcements_roundup"}
SOURCE_KINDS = ("trailer", "teaser", "tv_spot", "interview", "featurette", "clip", "press", "image")


def normalize_sources(raw) -> tuple[list[str], list[dict]]:
    """job.json "sources" -> (urls, meta). An entry is a link, or an object:
         {"url": ..., "kind": "teaser|trailer|tv_spot|interview|featurette|clip|press|image",
          "mirrors": [other links to the same thing, tried when the first fails], "start": 12, "end": 95}
    `start` / `end` (seconds) limit which part of a video may be cut. `meta` runs parallel to the urls."""
    urls: list[str] = []
    meta: list[dict] = []
    for item in raw or []:
        entry = item if isinstance(item, dict) else {"url": item}
        url = str(entry.get("url") or "").strip()
        if not url:
            continue
        kind = re.sub(r"[\s-]+", "_", str(entry.get("kind") or "").strip().lower())
        mirrors = entry.get("mirrors") or entry.get("fallbacks") or []
        mirrors = [mirrors] if isinstance(mirrors, str) else list(mirrors)

        def seconds(key):
            try:
                value = float(entry.get(key))
                return value if value >= 0 else None
            except (TypeError, ValueError):
                return None
        urls.append(url)
        meta.append({"kind": kind if kind in SOURCE_KINDS else "", "mirrors": [str(m).strip() for m in mirrors if str(m).strip()],
                     "start": seconds("start"), "end": seconds("end")})
    return urls, meta


# ------------------------------------------------------------------ script warnings (they never stop a job)
MAX_WORDS = 95
LABELLED = re.compile(r"\b(?:theor(?:y|ies|i[sz]e[sd]?)|rumou?r(?:s|ed)?|leak(?:s|ed)?|reportedly|alleged(?:ly)?|unconfirmed|"
                      r"speculat\w*|fans (?:think|believe)|what if)\b", re.I)
SPECULATIVE = re.compile(r"\b(?:might|could (?:be|mean)|may (?:be|have)|probably|apparently|supposedly|secretly|insiders?|"
                         r"sources (?:say|claim)|word is|set to return|hints? (?:at|that)|teas(?:es|ing) that)\b", re.I)


def script_warnings(job: dict) -> list[str]:
    script = str(job.get("script", ""))
    out = []
    words = len(script.split())
    if words > MAX_WORDS:
        out.append(f"script is {words} words (over {MAX_WORDS}): the Short will run long")
    if not LABELLED.search(script):
        cues = list(dict.fromkeys(m[0].lower() for m in SPECULATIVE.finditer(script)))
        if "THEORY" in str(job.get("badge", "")).upper():
            out.append("the badge says THEORY but the script never calls it a theory: check it is not told as fact")
        elif cues:
            out.append("possible unlabelled theory or rumor (" + ", ".join(cues[:4]) + "): say it is a theory / rumor, or cut it")
    return out


# ------------------------------------------------------------------ the TRAILER BREAKDOWN rule
UPCOMING_BADGE, FALLBACK_BADGE = "TRAILER BREAKDOWN", "CINEMA SPARK"


def tmdb_release_dates(job: dict) -> list[tuple[str, str]]:
    """[(film title, release_date 'YYYY-MM-DD' or '')] for every film the job's TMDB sources point at (needs TMDB_API_KEY)."""
    out: list[tuple[str, str]] = []
    if not get_env_key("TMDB_API_KEY"):
        return out
    from .movie_media import _tmdb
    for url in job["sources"]:
        if "themoviedb.org" not in urllib.parse.urlparse(url).netloc:
            continue
        m = re.search(r"/movie/(\d+)", url)
        film = m[1] if m else _tmdb_search(url)
        if not film:
            out.append((url, ""))                     # a film that cannot be looked up is not shown to be upcoming
            continue
        try:
            info = _tmdb(f"/movie/{film}", {})
            out.append((str(info.get("title") or film), str(info.get("release_date") or "")))
        except Exception as exc:
            log.info("media-job: tmdb film %s lookup failed (%s)", film, type(exc).__name__)
            out.append((film, ""))
    return out


def enforce_badge(job: dict, today: date | None = None, dates: list[tuple[str, str]] | None = None) -> tuple[str, str]:
    """-> (badge to use, reason when it was changed else ''). TRAILER BREAKDOWN is for upcoming films only: every film
    the job's TMDB sources name must have a release_date strictly after today. Anything else (released, no date, no TMDB
    source, no key) cannot be shown to be upcoming, so the badge becomes CINEMA SPARK."""
    badge = str(job["badge"]).strip()
    if badge.upper() != UPCOMING_BADGE:
        return badge, ""
    today = today or date.today()
    rows = tmdb_release_dates(job) if dates is None else dates
    if not rows:
        return FALLBACK_BADGE, f"{UPCOMING_BADGE} needs a TMDB release date after {today}; none could be read"
    for title, released in rows:
        try:
            when = date.fromisoformat(released)
        except ValueError:
            return FALLBACK_BADGE, f"{title}: no release date, so it is not shown to be upcoming"
        if when <= today:
            return FALLBACK_BADGE, f"{title} came out {when} (not after {today})"
    return badge, ""


# ------------------------------------------------------------------ 1. visual supply
@dataclass
class Visual:
    path: Path
    kind: str                     # 'video' | 'still'
    dur: float = 0.0
    crop: str | None = None       # a cropdetect result that removes letterbox bars
    credit: str = ""
    source: str = ""              # the job.json source URL this file came from
    width: int = 0                # picture size as the file has it
    height: int = 0
    label: str = ""               # the source's kind: teaser, trailer, tv_spot, interview, ...
    span: tuple | None = None     # (start, end) seconds of the video the job allows to be cut
    weak: str = ""                # a still that is a wide banner or a title / logo card: used only when little else exists
    digest: str = ""              # a still's content hash: the same picture under another job's file name is still the same


def video_key(url: str) -> str:
    """One name for a video however its link is written (watch?v=ID&t=20s, youtu.be/ID); other links are used whole."""
    parts = urllib.parse.urlparse(url)
    if "youtu.be" in parts.netloc:
        return "yt:" + parts.path.strip("/")
    if "youtube.com" in parts.netloc:
        vid = urllib.parse.parse_qs(parts.query).get("v", [""])[0]
        if vid:
            return "yt:" + vid
    return url.split("#")[0]


@dataclass
class BatchLedger:
    """What the jobs of one batch have already used, so the next job reaches for something else: source videos, the time
    ranges cut from them, TMDB backdrops (by file, with the positions they held in the film's ranked list), and how many
    Ken Burns moves have been handed out (the next job starts its rotation elsewhere)."""
    videos: set = field(default_factory=set)
    ranges: dict = field(default_factory=dict)         # video key -> [(start, end)]
    stills: set = field(default_factory=set)           # TMDB image file names
    picks: dict = field(default_factory=dict)          # TMDB film id -> {positions in its ranked backdrop list}
    moves: int = 0
    shown: set = field(default_factory=set)            # content hashes of stills earlier jobs put on screen

    def overlap(self, key: str, start: float, end: float) -> float:
        return sum(max(0.0, min(end, b) - max(start, a)) for a, b in self.ranges.get(key, []))

    def use_range(self, key: str, start: float, end: float) -> None:
        self.videos.add(key)
        self.ranges.setdefault(key, []).append((round(start, 2), round(end, 2)))


def _download(url: str, dest: Path, timeout: float = 40.0) -> bool:
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    tmp = dest.with_name(dest.name + ".part")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = resp.read(40_000_000)
        tmp.write_bytes(data)
        from PIL import Image
        with Image.open(tmp) as im:
            im.verify()
        with Image.open(tmp) as im:
            if im.width < STILL_MIN_WIDTH:
                return False
        tmp.replace(dest)
        return True
    except Exception as exc:
        log.info("media-job: download of %s failed (%s: %s)", url[:90], type(exc).__name__, str(exc)[:80])
        return False
    finally:
        tmp.unlink(missing_ok=True)


def _fetch_youtube(url: str, assets: Path, number: int) -> None:
    stem = f"{number:02d}_trailer"
    cmd = [sys.executable, "-m", "yt_dlp", "--no-playlist", "--no-warnings", "--socket-timeout", "20", "--retries", "2",
           "-f", "bv*[height<=1080][vcodec^=avc1]/bv*[height<=1080]/b[height<=1080]/b",
           "--print-to-file", "%(channel)s | %(title)s | %(webpage_url)s", str(assets / f"{stem}.credit.txt"),
           "-o", str(assets / f"{stem}.%(ext)s"), url]
    for _attempt in range(2):                         # a dropped connection leaves a .part file that the retry resumes
        code, out = run(cmd, timeout=900)
        if code == 0:
            break
    if code != 0:
        raise JobError(f"yt-dlp exit {code}: {out.strip()[-160:]}")


def _tmdb_search(url: str) -> str | None:
    """The id of the first film TMDB finds for a themoviedb.org/search?query=<title> link (needs TMDB_API_KEY)."""
    query = urllib.parse.parse_qs(urllib.parse.urlparse(url).query).get("query", [""])[0].strip()
    if not query or not get_env_key("TMDB_API_KEY"):
        return None
    from .movie_media import _tmdb
    try:
        rows = _tmdb("/search/movie", {"query": query}).get("results", [])
    except Exception as exc:
        log.info("media-job: tmdb search %r failed (%s)", query, type(exc).__name__)
        return None
    return str(rows[0]["id"]) if rows else None


def _fragment(url: str) -> dict:
    """The #pick=1,2&pool=backdrops+posters&take=8 part of a TMDB link as {key: value}."""
    return {k: v[0] for k, v in urllib.parse.parse_qs(urllib.parse.urlparse(url).fragment).items()}


def _pools(frag: dict) -> set[str]:
    """Which TMDB image lists a link draws from: backdrops (default; 'stills' is the same), posters, or all."""
    names = {n for n in re.split(r"[+,\s]+", str(frag.get("pool", "")).lower()) if n}
    if names & {"all", "both"}:
        return {"backdrops", "posters"}
    out = set()
    if names & {"backdrops", "stills", "backgrounds"}:
        out.add("backdrops")
    if "posters" in names:
        out.add("posters")
    return out or {"backdrops"}


def _tmdb_target(url: str) -> tuple[str, str] | None:
    m = re.search(r"/(movie|tv)/(\d+)", url)
    if m:
        return m[1], m[2]
    film = _tmdb_search(url)                          # a themoviedb.org/search?query=... link names the film by title
    return ("movie", film) if film else None


def _tmdb_backdrops(url: str, ledger: BatchLedger | None = None) -> list[str]:
    """Image URLs (original size) for a themoviedb.org link, best first. API when a key is set, else the page.

    The pool: backdrops (default; `#pool=stills` is the same), `#pool=posters`, or `#pool=all`. They form ONE ranked list,
    backdrops first (TMDB votes), then posters; `#pick=16,29,30` takes exactly those positions of that list, in that order
    (how a job asks for a character or a scene instead of the top-voted promo art). `#take=N` is how many to download
    (default 6). Without a pick the list is filtered to large images (backdrops 1920+ wide, relaxed to 1280+ when there are
    too few; posters 1000+), and posters join as a last resort when a film has almost no backdrops.

    With a `ledger`, images an earlier job of the batch already used go last (a pick that was taken is replaced by the
    next-best unused positions), so two jobs on the same film do not show the same pictures."""
    target = _tmdb_target(url)
    if not target:
        return []
    media, film = target
    frag = _fragment(url)
    pools = _pools(frag)
    pick = frag.get("pick")
    try:
        take = max(1, min(int(frag.get("take", 6)), 20))
    except ValueError:
        take = 6
    taken = ledger.stills if ledger else set()
    if get_env_key("TMDB_API_KEY"):
        from .movie_media import TMDB_IMAGES, _tmdb
        langs = "en,null" if "posters" in pools else "null"
        for params in ({"include_image_language": langs}, {}):
            try:
                data = _tmdb(f"/{media}/{film}/images", params)
            except Exception as exc:
                log.info("media-job: tmdb images for %s failed (%s)", film, type(exc).__name__)
                data = {}

            def ranked(rows):
                rows = [r for r in rows or [] if r.get("file_path")]
                rows.sort(key=lambda r: -float(r.get("vote_average") or 0))
                return rows
            back, posters = ranked(data.get("backdrops")), ranked(data.get("posters"))
            rows = (back if "backdrops" in pools else []) + (posters if "posters" in pools else [])
            ranked_rows = list(enumerate(rows))
            used = lambda r: r["file_path"].lstrip("/") in taken
            if pick and rows:
                want = [i for i in (int(x) for x in pick.split(",") if x.strip().isdigit()) if i < len(rows)]
                chosen = [i for i in want if not used(rows[i])]
                spare = [i for i, r in ranked_rows if i not in want and not used(r)]
                chosen += spare[:len(want) - len(chosen)]
                chosen += [i for i in want if i not in chosen][:len(want) - len(chosen)]      # nothing unused is left
                if ledger is not None:
                    ledger.picks.setdefault(film, set()).update(chosen)
                return [TMDB_IMAGES + rows[i]["file_path"] for i in chosen]

            def big(rows_, floor_b, floor_p):
                out = []
                for i, r in rows_:
                    floor = floor_p if r in posters else floor_b
                    if int(r.get("width") or 0) >= floor:
                        out.append((i, r))
                return out
            cand = big(ranked_rows, 1920, 1000)
            if len(cand) < take:                                      # a deeper pool: the smaller backdrops too
                cand = big(ranked_rows, 1280, 1000)
            if len(cand) < min(take, 3) and "posters" not in pools:   # almost no backdrops: posters as a last resort
                extra = [(len(rows) + k, r) for k, r in enumerate(posters) if int(r.get("width") or 0) >= 1000]
                cand += extra
                rows = rows + posters
            if cand:
                cand.sort(key=lambda t: (used(t[1]), -float(t[1].get("vote_average") or 0)))
                if ledger is not None:
                    ledger.picks.setdefault(film, set()).update(i for i, _ in cand[:take])
                return [TMDB_IMAGES + r["file_path"] for _, r in cand[:max(take, 8)]]
    if media != "movie":
        return []
    try:                                             # no key / no result: the public page lists the same files
        req = urllib.request.Request(f"https://www.themoviedb.org/movie/{film}/images/backdrops",
                                     headers={"User-Agent": UA, "Accept-Language": "en-US"})
        with urllib.request.urlopen(req, timeout=25) as resp:
            html = resp.read(3_000_000).decode("utf-8", "replace")
    except Exception as exc:
        log.info("media-job: tmdb page %s failed (%s)", url[:80], type(exc).__name__)
        return []
    files = list(dict.fromkeys(re.findall(r"image\.tmdb\.org/t/p/[\w]+/(\w+\.jpg)", html)))
    files.sort(key=lambda f: f in taken)                 # stable: unused first, page order kept
    return [f"https://image.tmdb.org/t/p/original/{f}" for f in files[:max(take, 8)]]


def _fetch_tmdb(url: str, assets: Path, number: int, ledger: BatchLedger | None = None) -> int:
    got = 0
    links = _tmdb_backdrops(url, ledger)
    frag = _fragment(url)
    try:
        limit = len(links) if frag.get("pick") else max(1, min(int(frag.get("take", 6)), 20))
    except ValueError:
        limit = 6
    for link in links:
        if _download(link, assets / f"{number:02d}_backdrop_{got + 1}.jpg"):
            got += 1
            if ledger is not None:
                ledger.stills.add(link.rsplit("/", 1)[-1])
        if got >= limit:
            break
    if not got:
        raise JobError("no backdrop could be downloaded")
    return got


def reuse_downloaded(url: str, assets: Path, number: int) -> bool:
    """When a download is refused (bot check, rate limit), copy the same video from another job folder next to this
    one, if an earlier job already downloaded it: NN_* of that job whose job.json source has the same video id."""
    key = video_key(url)
    for other in sorted(assets.parent.parent.iterdir()):
        job_file = other / "job.json"
        if other == assets.parent or not job_file.is_file():
            continue
        try:
            sources = normalize_sources(json.loads(job_file.read_text(encoding="utf-8-sig")).get("sources", []))[0]
        except (OSError, ValueError):
            continue
        for n, src in enumerate(sources, 1):
            if video_key(str(src)) != key:
                continue
            files = [f for f in (other / "assets").glob(f"{n:02d}_*") if f.suffix.lower() in VIDEO_EXTS and f.stat().st_size > 20_000]
            for f in files:
                shutil.copyfile(f, assets / f"{number:02d}_{f.name[3:]}")
                credit = f.with_suffix(".credit.txt")
                if credit.is_file():
                    shutil.copyfile(credit, (assets / f"{number:02d}_{f.name[3:]}").with_suffix(".credit.txt"))
            if files:
                log.info("media-job: reused the copy of %s that %s downloaded", key, other.name)
                return True
    return False


def _fetch_direct(url: str, assets: Path, number: int) -> bool:
    """A link straight to a picture or a video file (a press kit, a studio's CDN, a mirror). False when it is neither."""
    parts = urllib.parse.urlparse(url)
    ext = Path(parts.path).suffix.lower()
    host = parts.netloc.replace("www.", "")
    if ext in IMAGE_EXTS:
        if not _download(url, assets / f"{number:02d}_image{ext}"):
            raise JobError("the picture could not be downloaded (or is under 1280 px wide)")
        (assets / f"{number:02d}_image.credit.txt").write_text(f"{host} | {url}", encoding="utf-8")
        return True
    if ext in VIDEO_EXTS:
        dest = assets / f"{number:02d}_clip{ext}"
        tmp = dest.with_name(dest.name + ".part")
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=40) as resp, tmp.open("wb") as f:
                size = 0
                while chunk := resp.read(1 << 20):
                    size += len(chunk)
                    if size > 600_000_000:
                        raise JobError("the video file is over 600 MB")
                    f.write(chunk)
            if size < 20_000:
                raise JobError("the video file is empty")
            tmp.replace(dest)
        finally:
            tmp.unlink(missing_ok=True)
        (assets / f"{number:02d}_clip.credit.txt").write_text(f"{host} | {url}", encoding="utf-8")
        return True
    return False


def _fetch_one(url: str, assets: Path, number: int, ledger: BatchLedger | None) -> None:
    """One link, by what it is: YouTube / a video page (yt-dlp), TMDB images, or a direct picture / video file."""
    host = urllib.parse.urlparse(url).netloc.lower()
    if "themoviedb.org" in host:
        _fetch_tmdb(url, assets, number, ledger)
    elif "youtube.com" in host or "youtu.be" in host:
        _fetch_youtube(url, assets, number)
    elif not _fetch_direct(url, assets, number):      # Dailymotion, Vimeo, a press / article page with an embedded video
        _fetch_youtube(url, assets, number)


def gather_assets(job: dict, assets: Path, ledger: BatchLedger | None = None) -> None:
    """Fill assets/ with one numbered group of files per source. Idempotent. A source may list `mirrors` (tried in order
    when the first link fails); when every link fails, a copy another job already downloaded is used; a source that still
    gives nothing is skipped and never stops the job."""
    assets.mkdir(parents=True, exist_ok=True)
    meta = job.get("source_meta") or [{}] * len(job["sources"])
    for number, url in enumerate(job["sources"], 1):
        have = [p for p in assets.glob(f"{number:02d}_*") if p.suffix.lower() in VIDEO_EXTS | IMAGE_EXTS
                and p.stat().st_size > 20_000]
        if have:
            continue
        links = [url, *meta[number - 1].get("mirrors", [])]
        if ledger is not None and video_key(url) in ledger.videos:
            log.info("media-job: %s: source %d was already used by an earlier job of this batch; its cuts will come "
                     "from other parts of the video", job["slug"], number)
        failures: list[str] = []
        for link in links:
            try:
                _fetch_one(link, assets, number, ledger)
                if link != url:
                    log.info("media-job: %s: source %d came from its mirror %s", job["slug"], number, link[:80])
                break
            except Exception as exc:
                failures.append(f"{link[:60]}: {str(exc)[:120]}")
                for stale in assets.glob(f"{number:02d}_*.part"):
                    stale.unlink(missing_ok=True)
        else:
            if any(reuse_downloaded(link, assets, number) for link in links):
                continue
            log.warning("media-job: %s: source %d (%s) skipped: %s", job["slug"], number, url, " | ".join(failures))


def _video_info(cfg: Config, path: Path) -> tuple[float, int, int]:
    code, out = _ffmpeg_out(cfg, ["-i", str(path)], timeout=60)
    d = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", out)
    s = re.search(r"Video:.*?,\s*(\d{2,5})x(\d{2,5})", out)
    if not d or not s:
        raise JobError("unreadable")
    return int(d[1]) * 3600 + int(d[2]) * 60 + float(d[3]), int(s[1]), int(s[2])


def detect_letterbox(cfg: Config, path: Path, dur: float, iw: int, ih: int) -> str | None:
    """'w:h:x:y' of the picture without black bars (the widest steady crop over three spots), or None."""
    best: tuple[int, str] | None = None
    for frac in (0.2, 0.5, 0.8):
        ss = max(min(dur * frac, dur - 6), 0)
        _, out = _ffmpeg_out(cfg, ["-ss", f"{ss:.1f}", "-i", str(path), "-t", "5", "-an", "-vf",
                                   "fps=3,cropdetect=limit=24:round=2:reset=0", "-f", "null", "-"], timeout=120)
        crops = re.findall(r"crop=(\d+):(\d+):(\d+):(\d+)", out)
        if len(crops) < 6:
            continue
        w, h, x, y = (int(v) for v in Counter(crops).most_common(1)[0][0])
        if w >= 0.7 * iw and h >= 0.4 * ih and (best is None or w * h > best[0]):
            best = (w * h, f"{w}:{h}:{x}:{y}")
    if best and (iw - int(best[1].split(":")[0]) >= 8 or ih - int(best[1].split(":")[1]) >= 8):
        return best[1]
    return None


def load_visuals(cfg: Config, assets: Path) -> list[Visual]:
    out: list[Visual] = []
    for p in sorted(assets.iterdir()):
        ext = p.suffix.lower()
        if not p.is_file() or p.stat().st_size < 20_000:
            continue
        credit_file = p.with_suffix(".credit.txt")
        credit = credit_file.read_text(encoding="utf-8", errors="replace").strip() if credit_file.is_file() else ""
        try:
            if ext in VIDEO_EXTS:
                dur, iw, ih = _video_info(cfg, p)
                if dur < 3:
                    continue
                out.append(Visual(p, "video", dur, detect_letterbox(cfg, p, dur, iw, ih), credit, "", iw, ih))
            elif ext in IMAGE_EXTS:
                from PIL import Image
                with Image.open(p) as im:
                    if im.width < STILL_MIN_WIDTH:
                        continue
                    size = im.size
                from . import smart_crop
                out.append(Visual(p, "still", 0.0, None, credit, "", size[0], size[1], weak=smart_crop.still_problem(p),
                                  digest=hashlib.sha1(p.read_bytes()).hexdigest()))
        except Exception as exc:
            log.warning("media-job: %s is unusable (%s)", p.name, str(exc)[:80])
    return out


# ------------------------------------------------------------------ cut plan
MIN_STILLS = 3


def choose_stills(stills: list[Visual], have_video: bool, ledger: BatchLedger | None) -> list[Visual]:
    """Clean, unused stills first. Banners / cards and pictures an earlier job of the batch showed are left out, and
    come back (unused before weak) only as far as needed to reach MIN_STILLS in a job with no video."""
    shown = ledger.shown if ledger is not None else set()
    seen = lambda v: bool(v.digest) and v.digest in shown
    good = [v for v in stills if not v.weak and not seen(v)]
    rest = sorted((v for v in stills if v.weak or seen(v)), key=lambda v: (bool(v.weak), seen(v)))
    need = 0 if have_video and good else max(MIN_STILLS - len(good), 0)
    return good + rest[:need]


def plan_frames(total: float) -> list[int]:
    """Frame counts of the cuts: every one between 2.5 and 3.5 s, as even as the total allows."""
    frames = round(total * FPS)
    n = max(1, round(total / CUT_TARGET))
    while n > 1 and frames / n < CUT_MIN * FPS:
        n -= 1
    while frames / n > CUT_MAX * FPS:
        n += 1
    base, extra = divmod(frames, n)
    return [base + (1 if i < extra else 0) for i in range(n)]


@dataclass
class Cut:
    visual: Visual
    start: float = 0.0            # video: where in the trailer
    motion: int = 0               # still: which Ken Burns move
    frames: int = 0
    path: Path | None = None
    crop: str = "center"          # how the 9:16 window was placed: face | person | motion | center
    character: str = ""           # who this cut was matched to (job.json "cast"), if anyone


def plan_cuts(visuals: list[Visual], frames: list[int], seed: int, ledger: BatchLedger | None = None,
              guard=None) -> list[Cut]:
    """Spread the cuts over the sources: trailers get sub-clips along their length, stills get a move each time they
    are used, and the order alternates between sources so the same picture never plays twice in a row."""
    n = len(frames)
    length = max(frames) / FPS
    videos = [v for v in visuals if v.kind == "video"]
    stills = choose_stills([v for v in visuals if v.kind == "still"], bool(videos), ledger)
    groups: dict[str, list[Visual]] = {}
    for v in stills:                                           # alternate between the source films / pages
        groups.setdefault(v.path.name[:2], []).append(v)
    stills = [v for rank in zip_longest(*groups.values()) for v in rank if v is not None]

    def window(v: Visual) -> tuple[float, float]:
        a = 8.0 if v.dur > 40 else 0.5                         # past the studio logos / bumper
        b = v.dur - (10.0 if v.dur > 70 else 3.0 if v.dur > 20 else 1.0)   # before the billing / end cards
        if v.label in ("interview", "featurette", "clip", "press"):
            a, b = (2.0 if v.dur > 20 else 0.0), v.dur - (2.0 if v.dur > 20 else 0.5)    # no logo card to skip, but a breath
        if v.span:                                             # the job's own limits, kept inside the file
            lo, hi = v.span
            a = max(a if lo is None else lo, 0.0)
            b = min(b if hi is None else hi, v.dur - 0.5)
        return a, max(b, a + length)

    caps = {id(v): max(1, int((window(v)[1] - window(v)[0]) // length)) for v in videos}
    caps.update({id(v): 3 for v in stills})                    # one still may be used up to three times, each with its own move
    want = {id(v): 0 for v in visuals}
    order = videos + stills
    if not order:
        raise JobError("no usable clip or still was found for this job")

    def deal(group: list[Visual], count: int, extra: int = 0) -> int:
        """Hand out `count` cuts one at a time, round-robin, each source up to its cap (+ extra); returns what is left."""
        while count:
            moved = False
            for v in group:
                if count and want[id(v)] < caps[id(v)] + extra:
                    want[id(v)] += 1
                    count -= 1
                    moved = True
            if not moved:
                break
        return count

    share = 0.3 if len(videos) > 1 else 0.5                  # trailers carry most of the Short; with one trailer, stills carry half
    still_share = min(len(stills) * 3, math.ceil(n * share)) if videos else n
    left = deal(videos, n - still_share) + still_share      # what the trailers cannot take goes to the stills
    left = deal(stills, left)
    extra = 0
    while left:                                              # every source is full: clips may overlap, stills repeat
        extra += 1
        left = deal(order, left, extra)
    slots: dict[int, list[Cut]] = {}
    for v in order:
        k = want[id(v)]
        if not k:
            continue
        if v.kind == "video":
            a, b = window(v)
            span = max(b - a - length, 0.0)
            starts = [a + span * (j + 0.5) / k for j in range(k)]
            if ledger is not None and v.source:
                starts = distinct_starts(starts, a, a + span, length, ledger, video_key(v.source))
            if guard is not None:
                taken = None
                if ledger is not None and v.source:
                    taken = lambda t, key=video_key(v.source): ledger.overlap(key, t, t + length)
                starts = clean_starts(starts, a, a + span, length, v, guard, taken)
            slots[id(v)] = [Cut(v, start=round(s, 2)) for s in starts]
        else:
            slots[id(v)] = [Cut(v) for j in range(k)]
    cuts: list[Cut] = []
    queues = [slots[id(v)] for v in order if id(v) in slots]
    while any(queues):
        for q in queues:
            if q:
                cuts.append(q.pop(0))
    if len(cuts) != len(frames):
        raise JobError(f"cut plan has {len(cuts)} cuts for {len(frames)} slots")
    for cut, f in zip(cuts, frames):
        cut.frames = f
    # a batch walks one rotation across its jobs, shifted a step each full turn so no job replays the first one's moves
    used = assign_motions(cuts, base=3 * ledger.moves + ledger.moves // len(MOTIONS) if ledger else seed)
    if ledger is not None:
        ledger.moves += used
        ledger.shown |= {c.visual.digest for c in cuts if c.visual.digest}
        for cut in cuts:
            if cut.visual.kind == "video" and cut.visual.source:
                ledger.use_range(video_key(cut.visual.source), cut.start, cut.start + cut.frames / FPS)
    return cuts


def clean_starts(starts: list[float], lo: float, hi: float, length: float, v: Visual, guard, taken=None) -> list[float]:
    """Move any start whose window shows a logo / bumper / title card (guard(v, start, length) is False) to the nearest
    window of [lo, hi] (1 s grid) that does not, keeping the windows of this video apart. When no clean window exists the
    wanted start stays: a guard never fails a job."""
    grid = [lo + i for i in range(int(max(hi - lo, 0)) + 1)] or [lo]
    out: list[float] = []
    for want in starts:
        pick = want
        if not guard(v, want, length):
            for cand in sorted(grid, key=lambda t: (taken(t) if taken else 0.0, abs(t - want))):
                if all(abs(cand - o) >= length for o in out) and guard(v, cand, length):
                    pick = cand
                    break
            else:
                log.warning("media-job: no logo-free window found near %.1fs of %s; keeping it", want, v.path.name)
        out.append(pick)
    return out


def distinct_starts(starts: list[float], lo: float, hi: float, length: float, ledger: BatchLedger, key: str) -> list[float]:
    """Move each wanted start to the nearest spot (0.5 s grid) of [lo, hi] whose `length` seconds do not overlap what
    earlier jobs cut from this video or what this job already placed; when the video is used up, the least-overlapping spot."""
    placed: list[float] = []
    out: list[float] = []
    grid = [lo + 0.5 * i for i in range(int(max(hi - lo, 0) / 0.5) + 1)] or [lo]
    for want in starts:
        def cost(t: float) -> tuple[float, float]:
            mine = sum(max(0.0, min(t + length, q + length) - max(t, q)) for q in placed)
            return (ledger.overlap(key, t, t + length) + mine, abs(t - want))
        best = min(grid, key=cost)
        placed.append(best)
        out.append(best)
    return out


# ------------------------------------------------------------------ 2. voice and music
def split_sentences(script: str) -> list[str]:
    parts = re.split(r"(?<=[.!?])\s+", script.strip())
    out: list[str] = []
    for part in parts:
        if out and ABBREV.search(out[-1]):                     # 'B.E.A.S.T. glove', 'Jr. Smith' stay together
            out[-1] += " " + part
        else:
            out.append(part)
    return [s for s in out if s.strip()]


async def _speak(text: str, voice: str, rate: str, pitch: str, out: Path) -> list[tuple[float, float, str]]:
    import edge_tts
    words: list[tuple[float, float, str]] = []

    async def go() -> None:
        comm = edge_tts.Communicate(text, voice, rate=rate, pitch=pitch, boundary="WordBoundary")
        with out.open("wb") as f:
            async for chunk in comm.stream():
                if chunk["type"] == "audio":
                    f.write(chunk["data"])
                elif chunk["type"] == "WordBoundary":
                    a = chunk["offset"] / 1e7
                    words.append((a, a + chunk["duration"] / 1e7, str(chunk["text"])))
    await asyncio.wait_for(go(), timeout=60)
    return words


def speak(cfg: Config, text: str, out: Path, voice: str) -> tuple[str, list]:
    """edge-tts with retries (the service sometimes returns nothing) -> (voice used, word boundaries)."""
    import time
    from .news import FALLBACK_VOICES
    rate, pitch = str(cfg.news["rate"]), str(cfg.news["pitch"])
    last = "no attempt"
    for v in [voice, *[x for x in FALLBACK_VOICES if x != voice]]:
        for attempt in range(1, 4):
            try:
                out.unlink(missing_ok=True)
                words = asyncio.run(_speak(text, v, rate, pitch, out))
                if out.is_file() and out.stat().st_size > 2000:
                    return v, words
                last = "empty audio"
            except Exception as exc:
                last = f"{type(exc).__name__}: {str(exc)[:80]}"
            time.sleep(1.5 * attempt)
    raise JobError(f"edge-tts could not voice the sentence ({last})")


def _read_wav(path: Path):
    import numpy as np
    with wave.open(str(path), "rb") as f:
        if f.getsampwidth() != 2 or f.getnchannels() != 1:
            raise JobError(f"{path.name}: expected 16-bit mono")
        return np.frombuffer(f.readframes(f.getnframes()), np.int16), f.getframerate()


FLOOR_MARGIN_DB = 12                         # trim what is within this much of the take's own noise floor...
SPEECH_GUARD_DB = 30                         # ...but never anything closer than this to the take's loudest sample


def silence_threshold(raw: Path) -> float:
    """The dB level under which the ends of this take count as silence. A clean take (edge-tts) gets SILENCE_DB; a take
    with hiss or room tone (the cloned voice) gets a level just above its measured noise floor."""
    import numpy as np
    data, rate = _read_wav(raw)
    win = max(rate // 50, 1)                                    # 20 ms windows
    n = len(data) // win
    if n < 5:
        return float(SILENCE_DB)
    peaks = np.abs(data[:n * win].astype(np.int32)).reshape(n, win).max(axis=1)
    db = 20 * np.log10(np.maximum(peaks, 1) / 32767)
    floor = float(np.percentile(db, 10))
    ceiling = float(db.max()) - SPEECH_GUARD_DB
    return round(max(float(SILENCE_DB), min(floor + FLOOR_MARGIN_DB, ceiling)), 1)


def _lead_removed(raw: Path, threshold_db: float) -> float:
    """Seconds silenceremove cut from the front of `raw` (found by matching the trimmed take's first loud sample)."""
    import numpy as np
    data, r = _read_wav(raw)
    thr = 10 ** (threshold_db / 20) * 32767
    loud = np.flatnonzero(np.abs(data.astype(np.int32)) > thr)
    return float(loud[0]) / r if len(loud) else 0.0


def silence_chain(threshold_db: float) -> str:
    one = f"silenceremove=start_periods=1:start_threshold={threshold_db:g}dB:start_silence=0:detection=peak,areverse"
    return f"{one},{one}"


CLONED = "cloned voice"


def voice_plan(cfg: Config, mode: str = "auto") -> tuple[str, str]:
    """-> ('clone' | 'edge', detail). 'auto' clones the channel owner's voice (voices/my_voice.wav, [movie]
    voice_clone_command, made on the RunPod worker) when that is set up, else edge-tts; 'clone' insists; 'edge' never clones."""
    if mode == "edge":
        return "edge", "edge-tts was asked for"
    from . import movie
    ref = expand_path(str(movie.settings(cfg)["voice_ref"]))
    plan, why = movie.voice_plan(cfg, ref)
    if plan == "clone":
        return "clone", str(ref)
    if mode == "clone":
        raise JobError(f"voice cloning is not available: {why}")
    return "edge", why


def clone_sentence(cfg: Config, text: str, mp3: Path, ref: Path, work: Path, i: int) -> list:
    """One sentence in the cloned voice (made on the Pod worker) -> mp3, and its word timings on the take's own clock."""
    from . import movie
    from .news import get_words
    from .worker import probe_duration
    txt, wav = work / f"s{i:02d}.txt", work / f"s{i:02d}_clone.wav"
    txt.write_text(text + "\n", encoding="utf-8")
    movie.clone_voice(cfg, txt, ref, wav)                       # raises MovieError when no worker answers
    _ffmpeg(cfg, ["-i", wav, "-vn", "-c:a", "libmp3lame", "-q:a", "2", mp3], timeout=120)
    words, _how = get_words(cfg, mp3, text, probe_duration(cfg, mp3))
    return [(float(w[0]), float(w[1]), str(w[2])) for w in words]


def build_voice(cfg: Config, script: str, work: Path, mode: str = "auto") -> tuple[Path, list[list], float, str]:
    """-> (voice wav, word timings [[start, end, word]], seconds, voice name). Speech starts at 0.00 s.

    The whole Short is in ONE voice: the cloned voice when it is planned, and if any sentence of it fails the whole
    Short is voiced again with edge-tts (unless mode == 'clone', which fails instead)."""
    plan, detail = voice_plan(cfg, mode)
    if plan == "clone":
        try:
            return _build_voice(cfg, script, work, Path(detail))
        except Exception as exc:
            if mode == "clone":
                raise
            log.warning("media-job: the cloned voice failed (%s); voicing the whole Short with edge-tts", str(exc)[:200])
    else:
        log.info("media-job: voice: edge-tts (%s)", detail)
    return _build_voice(cfg, script, work, None)


def _build_voice(cfg: Config, script: str, work: Path, ref: Path | None) -> tuple[Path, list[list], float, str]:
    import numpy as np
    work.mkdir(parents=True, exist_ok=True)
    sentences = split_sentences(script)
    voice = CLONED if ref else str(cfg.news["voice"])
    pieces, words, t = [], [], 0.0
    gap = np.zeros(round(GAP * 48000), np.int16)
    for i, text in enumerate(sentences, 1):
        mp3, raw, trimmed = work / f"s{i:02d}.mp3", work / f"s{i:02d}_raw.wav", work / f"s{i:02d}.wav"
        if ref:
            bounds = clone_sentence(cfg, text, mp3, ref, work, i)
        else:
            voice, bounds = speak(cfg, text, mp3, voice)
        _ffmpeg(cfg, ["-i", mp3, "-ar", "48000", "-ac", "1", "-c:a", "pcm_s16le", raw], timeout=120)
        threshold = silence_threshold(raw)
        _ffmpeg(cfg, ["-i", raw, "-af", silence_chain(threshold), "-ar", "48000", "-ac", "1", "-c:a", "pcm_s16le", trimmed],
                timeout=120)
        data, rate = _read_wav(trimmed)
        if len(data) < rate * 0.3:
            raise JobError(f"sentence {i} came out empty after trimming")
        lead = _lead_removed(raw, threshold)
        dur = len(data) / rate
        if bounds:
            for a, b, w in bounds:
                a2, b2 = min(max(a - lead, 0.0), dur), min(max(b - lead, 0.0), dur)
                words.append([round(t + a2, 3), round(t + max(b2, a2 + 0.04), 3), w])
        else:
            toks = text.split()
            total_chars = sum(len(w) for w in toks) or 1
            at = 0.0
            for w in toks:
                share = dur * len(w) / total_chars
                words.append([round(t + at, 3), round(t + at + share, 3), w])
                at += share
        pieces.append(data)
        if i < len(sentences):
            pieces.append(gap)
        t += dur + (GAP if i < len(sentences) else 0.0)
    joined = work / "voice_joined.wav"
    audio = np.concatenate(pieces)
    with wave.open(str(joined), "wb") as f:
        f.setnchannels(1)
        f.setsampwidth(2)
        f.setframerate(48000)
        f.writeframes(audio.tobytes())
    try:                                              # captions show the script's own spelling with this timing
        from .news import spell_from_script
        words = spell_from_script(words, script)
    except Exception:
        pass
    return joined, words, len(audio) / 48000, voice


def loudnorm_voice(cfg: Config, src: Path, out: Path) -> None:
    """Two-pass loudnorm to -14 LUFS (true peak -1.5)."""
    base = f"loudnorm=I={VOICE_LUFS:g}:TP=-1.5:LRA=11"
    _, text = _ffmpeg_out(cfg, ["-i", str(src), "-af", base + ":print_format=json", "-f", "null", "-"], timeout=300)
    m = re.search(r"\{[^{}]*\"input_i\"[^{}]*\}", text)
    chain = base
    if m:
        try:
            s = json.loads(m[0])
            chain = (f"{base}:measured_I={s['input_i']}:measured_TP={s['input_tp']}:measured_LRA={s['input_lra']}:"
                     f"measured_thresh={s['input_thresh']}:offset={s['target_offset']}:linear=true")
        except (ValueError, KeyError):
            pass
    _ffmpeg(cfg, ["-i", src, "-af", chain + ",aresample=48000", "-ar", "48000", "-ac", "1", "-c:a", "pcm_s16le", out], timeout=300)


def measure_lufs(cfg: Config, path: Path) -> float | None:
    """Integrated loudness (LUFS) of a file's audio, or None when it cannot be measured."""
    _, text = _ffmpeg_out(cfg, ["-i", str(path), "-vn", "-af", "ebur128", "-f", "null", "-"], timeout=300)
    found = re.findall(r"I:\s+(-?\d+(?:\.\d+)?) LUFS", text)
    return float(found[-1]) if found else None


def trim_gain(measured: float | None, target: float = VOICE_LUFS) -> float:
    """dB to add so a measured loudness lands on the target; 0 when it is already within 0.4 LU or cannot be trusted."""
    if measured is None or abs(target - measured) <= 0.4 or not -40 < measured < 0:
        return 0.0
    return round(max(min(target - measured, 6.0), -6.0), 2)


def trim_mix(cfg: Config, mix: Path) -> float:
    """Bring the finished mix (voice + music) to -14 LUFS with a plain gain and the 0.95 limiter -> the dB applied.
    Loudnorm on the voice alone lands low for a dynamic voice (the cloned one), so the mix is measured as well."""
    gain = trim_gain(measure_lufs(cfg, mix))
    if gain:
        tmp = mix.with_name(mix.stem + "_trim.wav")
        _ffmpeg(cfg, ["-i", mix, "-af", f"volume={gain}dB,alimiter=limit=0.95:level=disabled", "-ar", "48000",
                      "-c:a", "pcm_s16le", tmp], timeout=300)
        tmp.replace(mix)
    return gain


def mix_audio(cfg: Config, voice: Path, total: float, slug: str, out: Path) -> dict | None:
    """voice (-14 LUFS) + a Kevin MacLeod track at 12 % volume -> out (48 kHz stereo wav). Returns the track used."""
    from .worker import probe_duration
    tracks = music.ensure_music(cfg)
    track = music.pick_track(tracks, slug)
    voice_chain = f"[0:a]aresample=48000,pan=stereo|c0=0.7071*c0|c1=0.7071*c0,apad=whole_dur={total:.3f}[v]"
    if not track:
        _ffmpeg(cfg, ["-i", voice, "-filter_complex", voice_chain.replace("[v]", "[a]"), "-map", "[a]", "-t", f"{total:.3f}",
                      "-ar", "48000", "-c:a", "pcm_s16le", out], timeout=300)
        return None
    try:
        off = music.start_offset(probe_duration(cfg, track["path"]), total, slug)
    except Exception:
        off = 0.0
    fade_out = max(total - LOOP_FADE, 0.0)
    graph = (voice_chain + f";[1:a]aresample=48000,aformat=channel_layouts=stereo,volume={MUSIC_VOLUME},"
             f"afade=t=in:st=0:d=0.5,afade=t=out:st={fade_out:.3f}:d={LOOP_FADE}[m];"
             f"[v][m]amix=inputs=2:duration=first:normalize=0,alimiter=limit=0.95:level=disabled[a]")
    _ffmpeg(cfg, ["-i", voice, "-stream_loop", "-1", "-ss", f"{off}", "-i", track["path"], "-filter_complex", graph,
                  "-map", "[a]", "-t", f"{total:.3f}", "-ar", "48000", "-c:a", "pcm_s16le", out], timeout=300)
    return track


# ------------------------------------------------------------------ 3. picture
SEG_ARGS = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "14", "-pix_fmt", "yuv420p", "-an"]
FILL = f"scale={W}:{H}:force_original_aspect_ratio=increase:flags=lanczos,crop={W}:{H},setsar=1"
MOTIONS = [                      # (zoom, x, y) of the zoompan; `on` = output frame, F = frames in the cut
    ("1+0.14*on/{F}", "iw/2-iw/zoom/2", "ih/2-ih/zoom/2"),                # 0 push in
    ("1.12", "(iw-iw/zoom)*on/{F}", "ih/2-ih/zoom/2"),                    # 1 drift right
    ("1.14-0.14*on/{F}", "iw/2-iw/zoom/2", "ih/2-ih/zoom/2"),             # 2 pull out
    ("1.12", "(iw-iw/zoom)*(1-on/{F})", "ih/2-ih/zoom/2"),                # 3 drift left
    ("1.12", "iw/2-iw/zoom/2", "(ih-ih/zoom)*(1-on/{F})"),                # 4 tilt up
    ("1+0.14*on/{F}", "(iw-iw/zoom)*0.15", "(ih-ih/zoom)*0.15"),          # 5 push in toward the top left
    ("1.12", "iw/2-iw/zoom/2", "(ih-ih/zoom)*on/{F}"),                    # 6 tilt down
    ("1+0.14*on/{F}", "(iw-iw/zoom)*0.85", "(ih-ih/zoom)*0.85"),          # 7 push in toward the bottom right
]


def assign_motions(cuts: list["Cut"], base: int = 0) -> int:
    """Give every still cut its Ken Burns move, in playing order: 3 steps round the 8 moves each time, so neighbours always
    differ in direction and the same still gets different moves. `base` shifts the start (jobs of a batch start elsewhere).
    -> how many still cuts were given a move."""
    n = 0
    for cut in cuts:
        if cut.visual.kind == "still":
            cut.motion = (base + 3 * n) % len(MOTIONS)
            n += 1
    return n


def render_cut(cfg: Config, cut: Cut, out: Path) -> None:
    f = cut.frames
    v = cut.visual
    if v.kind == "video":
        crop = f"crop={v.crop}," if v.crop else ""
        smart = _smart_video_crop(cfg, cut)
        chain = lambda window: f"{crop}{window}{FILL},fps={FPS},tpad=stop_mode=clone:stop_duration=2,format=yuv420p"
        args = ["-ss", f"{cut.start:.2f}", "-i", v.path, "-vf", chain(smart + "," if smart else ""), "-frames:v", str(f)]
        if smart:
            try:
                _ffmpeg(cfg, [*args, *SEG_ARGS, "-r", str(FPS), out], timeout=600)
                return
            except RenderError as exc:
                log.warning("media-job: smart crop of %s failed in ffmpeg (%s); using the centre crop", v.path.name, str(exc)[:100])
                cut.crop = "center"
                args[args.index("-vf") + 1] = chain("")
    else:
        z, x, y = (m.replace("{F}", str(f)) for m in MOTIONS[cut.motion % len(MOTIONS)])
        plan = _smart_still_crop(cfg, cut)
        safe = plan.detail.get("safe_top") if plan else None
        if safe is not None:                                  # zooms and tilts stop short of the headroom above the head
            y = f"min({y},ih*{safe:.4f})"
        first = (plan.vf if plan else "crop='if(gt(iw/ih,9/16),ih*9/16,iw)':'if(gt(iw/ih,9/16),ih,iw*16/9)'")
        vf = (f"{first},"
              f"scale={W * 2}:{H * 2}:flags=lanczos,zoompan=z='{z}':x='{x}':y='{y}':d={f}:s={W}x{H}:fps={FPS},"
              "scale=out_range=tv,setsar=1,format=yuv420p")      # a JPEG is full range: tag the cut as tv range
        args = ["-i", v.path, "-vf", vf, "-frames:v", str(f)]
    _ffmpeg(cfg, [*args, *SEG_ARGS, "-r", str(FPS), out], timeout=600)


def _smart_video_crop(cfg: Config, cut: Cut) -> str:
    """The subject-aware 9:16 window of a trailer cut ('' = the plain centred crop). Never raises."""
    v = cut.visual
    try:
        from . import smart_crop
        w, h = v.width, v.height
        if v.crop:                                          # the picture inside the letterbox bars
            cw, ch = (int(n) for n in v.crop.split(":")[:2])
            w, h = cw, ch
        plan = smart_crop.plan_video_crop(cfg, v.path, cut.start, cut.frames / FPS, w, h, v.crop)
    except Exception as exc:
        log.info("media-job: smart crop skipped (%s)", type(exc).__name__)
        return ""
    cut.crop = plan.method if plan else "center"
    return plan.vf if plan else ""


def _smart_still_crop(cfg: Config, cut: Cut):
    try:
        from . import smart_crop
        plan = smart_crop.plan_still_crop(cfg, cut.visual.path)
    except Exception as exc:
        log.info("media-job: smart crop skipped (%s)", type(exc).__name__)
        plan = None
    cut.crop = plan.method if plan else "center"
    return plan


def build_cuts(cfg: Config, cuts: list[Cut], work: Path, stills: list[Visual]) -> Path:
    """Render every cut and join them. A trailer cut that will not decode becomes a Ken Burns of a still."""
    work.mkdir(parents=True, exist_ok=True)
    lines = []
    for i, cut in enumerate(cuts, 1):
        seg = work / f"cut_{i:02d}.mp4"
        try:
            render_cut(cfg, cut, seg)
        except RenderError as exc:
            if not stills:
                raise
            log.warning("media-job: cut %d from %s failed (%s); using a still instead", i, cut.visual.path.name,
                        str(exc)[:100])
            cut.visual, cut.motion = stills[i % len(stills)], (cut.motion + 3 * i) % len(MOTIONS)
            render_cut(cfg, cut, seg)
        cut.path = seg
        lines.append(f"file '{seg.name}'")
    (work / "cuts.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    joined = work / "cuts.mp4"
    _ffmpeg(cfg, ["-f", "concat", "-safe", "0", "-i", work / "cuts.txt", "-c", "copy", joined], timeout=300)
    return joined


# ------------------------------------------------------------------ overlays
def ass_header(f: dict) -> str:
    return f"""[Script Info]
ScriptType: v4.00+
PlayResX: {W}
PlayResY: {H}
WrapStyle: 0
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Cap,{f['Cap']},{f['cap_size']},&H00FFFFFF,&H000000FF,&H00101010,&H00000000,{f['bold']},0,0,0,100,100,1,0,1,9,6,5,90,90,0,1
Style: Badge,{f['head']},46,&H00141414,&H000000FF,&H0000D4FF,&H0000D4FF,0,0,0,0,100,100,3,0,3,14,0,8,90,90,0,1
Style: Cta,{f['head']},46,&H00FFFFFF,&H000000FF,&H00101010,&H00000000,0,0,0,0,100,100,0,0,1,0,0,5,0,0,0,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""


def captions_above_pill(events: list[str], pill_from: float) -> list[str]:
    """Move every caption line that is on screen at or after `pill_from` up to CTA_CAPTION_Y. A line (the run of events
    with the same words) moves as a whole, so it never jumps between two of its words."""
    def words(event: str) -> str:
        return re.sub(r"\{[^}]*\}", "", event.split(",", 9)[9])

    def ends(event: str) -> float:
        h, m, s = event.split(",", 3)[2].split(":")
        return int(h) * 3600 + int(m) * 60 + float(s)

    out, i = [], 0
    while i < len(events):
        j = i + 1
        while j < len(events) and words(events[j]) == words(events[i]):
            j += 1
        line = events[i:j]
        if max(map(ends, line)) > pill_from:
            line = [e.replace(f"\\pos({W // 2},{CAPTION_Y})", f"\\pos({W // 2},{CTA_CAPTION_Y})") for e in line]
        out += line
        i = j
    return out


def build_ass(cfg: Config, badge: str, words: list, total: float, subscribe: bool) -> str:
    f = caption_fonts("en")
    lines = [f"Dialogue: 3,{_ass_time(0)},{_ass_time(total)},Badge,,0,0,0,,"
             f"{{\\an8\\pos({W // 2},{BADGE_Y})\\fad(150,0)}}{_ass_text(mask(badge.upper()))}"]
    safe = [[a, b, mask(w)] for a, b, w in words]
    captions = pop_caption_events(safe, 0.0, total, "en", y=CAPTION_Y, per=3, solid=True)
    lines += captions_above_pill(captions, movie_cta.starts_at(total)) if subscribe else captions
    if subscribe:
        handle = str(cfg.raw.get("movie", {}).get("channel_handle", "@CinemaSparkTV"))
        lines += movie_cta.events(movie_cta.starts_at(total), total, _ass_text(handle), f["head"],
                                  pill_y=CTA_PILL_Y, handle_y=CTA_HANDLE_Y, label_text="SUBSCRIBE")
    return ass_header(f) + "\n".join(lines) + "\n"


# ------------------------------------------------------------------ 4. export
def export_args(cuts_mp4: Path, audio: Path, ass: Path, total: float, name: str) -> list:
    """The ffmpeg arguments of one export without its output file. One filter graph, so the same command can run on this
    PC or on the Pod worker (which only accepts a muted picture input, scale=1080:1920, captions.ass and h264_nvenc)."""
    graph = (f"[0:v]scale={W}:{H}:flags=lanczos,ass=filename='{_fp(ass)}':fontsdir='{_fp(Path(FONT_DIRS))}',"
             "setsar=1,format=yuv420p[v]")
    return ["-an", "-i", cuts_mp4, "-i", audio, "-filter_complex", graph, "-map", "[v]", "-map", "1:a:0",
            "-c:v", name, *(X264_ARGS if name == "libx264" else ENCODER_ARGS[name]), "-pix_fmt", "yuv420p", "-r", str(FPS), "-g", "60",
            "-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709",
            "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2", "-t", f"{total:.3f}",
            "-map_metadata", "-1", "-map_chapters", "-1", "-fflags", "+bitexact", "-flags:v", "+bitexact",
            "-flags:a", "+bitexact", "-movflags", "+faststart", "-f", "mp4"]


def encode(cfg: Config, cuts_mp4: Path, audio: Path, ass: Path, total: float, out: Path, remote: bool = False) -> str:
    """Encode one export -> where it ran ('runpod' | 'local'). With `remote` the Pod's NVENC worker is tried first and any
    problem falls back to this PC (hardware encoder, then libx264)."""
    tmp = out.with_name(out.stem + ".tmp.mp4")
    enc = pick_encoder(cfg)
    if remote:
        try:
            from . import runpod_helper
            hw = enc if enc != "libx264" else "h264_nvenc"      # the Pod's worker encodes with NVENC only
            runpod_helper.render(cfg, export_args(cuts_mp4, audio, ass, total, hw), hw, ass, total, tmp)
            tmp.replace(out)
            return "runpod"
        except Exception as exc:
            tmp.unlink(missing_ok=True)
            log.warning("media-job: not rendered on the Pod (%s); rendering here", str(exc)[:200])
    for name in dict.fromkeys([enc, "libx264"]):
        try:
            _ffmpeg(cfg, [*export_args(cuts_mp4, audio, ass, total, name), tmp], timeout=1800)
            tmp.replace(out)
            return "local"
        except RenderError as exc:
            tmp.unlink(missing_ok=True)
            if name == "libx264":
                raise
            log.warning("media-job: %s failed (%s); retrying with libx264", name, str(exc)[:120])
    raise RenderError("no encoder worked")


# ------------------------------------------------------------------ RunPod session
def wants_pod(cfg: Config, setting: str = "auto", voice_mode: str = "auto") -> bool:
    """Should this run start the RunPod worker (voice cloning and the NVENC render)? 'off' never, 'on' always (when the
    account is set up); 'auto' when the voice would be cloned or [movie] render_on = "runpod"."""
    if setting == "off":
        return False
    from . import movie, pod_session
    if not get_env_key("RUNPOD_API_KEY") or not pod_session.settings(cfg)["auto"]:
        return False
    if setting == "on":
        return True
    try:
        cloned = voice_mode != "edge" and voice_plan(cfg, voice_mode)[0] == "clone"
    except JobError:
        cloned = False
    return cloned or str(movie.settings(cfg)["render_on"]) == "runpod"


@contextlib.contextmanager
def pod(cfg: Config, enabled: bool):
    """The RunPod worker for the duration of a run, like movie.bat: `runpod up` first, `runpod down` whatever happens
    (the session ends only the Pod it created; the caps are [runpod] max_minutes / max_usd). A Pod that does not start
    leaves the voice to edge-tts and the render to this PC."""
    if not enabled:
        yield False
        return
    from . import pod_session
    s = pod_session.settings(cfg)
    print(f"RunPod: starting a GPU Pod for the cloned voice and the render (caps: {s['max_minutes']} min / "
          f"${float(s['max_usd']):.2f}); it is ended when this run finishes")
    try:
        up = pod_session.up(cfg) == 0
    except Exception:
        log.exception("media-job: the RunPod worker did not start (edge-tts voice, local render)")
        up = False
    try:
        yield up
    finally:
        try:
            pod_session.down(cfg, quiet=True)
        except Exception:
            log.exception("media-job: COULD NOT END THE POD; check the RunPod console")


# ------------------------------------------------------------------ verification
def probe(path: Path) -> dict:
    exe = shutil.which("ffprobe") or "ffprobe"
    r = subprocess.run([exe, "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path)],
                       capture_output=True, text=True, encoding="utf-8")
    if r.returncode != 0:
        raise JobError(f"ffprobe failed: {r.stderr.strip()[-120:]}")
    return json.loads(r.stdout)


def verify(cfg: Config, path: Path) -> list[str]:
    """Problems with an exported file (empty = valid): streams, size, pixel format, length, tags, audible, speech at 0.0 s."""
    if not path.is_file() or path.stat().st_size < 100_000:
        return [f"{path.name} is missing or tiny"]
    try:
        info = probe(path)
    except Exception as exc:
        return [str(exc)]
    bad = []
    v = next((s for s in info["streams"] if s["codec_type"] == "video"), None)
    a = next((s for s in info["streams"] if s["codec_type"] == "audio"), None)
    if not v:
        bad.append("no video stream")
    else:
        if v.get("codec_name") != "h264" or v.get("pix_fmt") != "yuv420p":
            bad.append(f"video is {v.get('codec_name')}/{v.get('pix_fmt')}")
        if (v.get("width"), v.get("height")) != (W, H):
            bad.append(f"size {v.get('width')}x{v.get('height')}")
        if v.get("sample_aspect_ratio", "1:1") not in ("1:1", "0:1"):
            bad.append(f"sar {v.get('sample_aspect_ratio')}")
    if not a:
        bad.append("no audio stream")
    elif a.get("codec_name") != "aac":
        bad.append(f"audio is {a.get('codec_name')}")
    dur = float(info["format"].get("duration") or 0)
    if not 5 < dur < MAX_SECONDS:
        bad.append(f"duration {dur:.1f}s")
    tags = {k.lower() for k in (info["format"].get("tags") or {})} - {"major_brand", "minor_version", "compatible_brands"}
    if tags:
        bad.append(f"metadata left: {sorted(tags)}")
    if a:
        code, out = _ffmpeg_out(cfg, ["-i", str(path), "-t", "0.15", "-vn", "-af", "volumedetect", "-f", "null", "-"], timeout=60)
        m = re.search(r"max_volume:\s*(-?[\d.]+) dB", out)
        if not m or float(m[1]) < -35:
            bad.append("no speech in the first 0.15 s")
        code, out = _ffmpeg_out(cfg, ["-i", str(path), "-vn", "-af", "volumedetect", "-f", "null", "-"], timeout=120)
        m = re.search(r"mean_volume:\s*(-?[\d.]+) dB", out)
        if not m or float(m[1]) < -45:
            bad.append("audio is silent")
    return bad


def measure_lufs(cfg: Config, path: Path) -> float | None:
    _, out = _ffmpeg_out(cfg, ["-i", str(path), "-vn", "-af", "loudnorm=print_format=json", "-f", "null", "-"], timeout=300)
    m = re.search(r"\"input_i\"\s*:\s*\"(-?[\d.]+)\"", out)
    return float(m[1]) if m else None


# ------------------------------------------------------------------ upload metadata
# The same fields the review dashboard shows for a movie Short (title 10-60 characters, a one-line description of at
# most 90, 8-15 tags led by the channel's, YouTube hashtags, 4-5 Instagram and 4-5 TikTok hashtags) and the same
# upload-sheet layout as export.py; the description ends with the required "Sources & Credits:" line.
BADGE_BUCKET = {                       # the film bucket a badge belongs to (movie_hashtags.CATEGORY); job.json "bucket" wins
    "TRAILER BREAKDOWN": "trailer_poster_breakdown", "MARVEL BREAKDOWN": "trailer_poster_breakdown",
    "MARVEL THEORY": "fan_theories", "MONSTERVERSE RECAP": "franchise_order", "CINEMA SPARK": "talk_of_town",
}
TITLE_MIN, TITLE_MAX, DESCRIPTION_MAX = 10, 60, 90
TAGS_MIN, TAGS_MAX = 8, 15
FILLER_TAGS = ["movie news", "movie trailer", "film facts", "movie breakdown", "cinema", "movie shorts"]
EXPORT_NAMES = {"reels_clean.mp4": "Instagram Reels / TikTok (no Subscribe badge)",
                "shorts_yt.mp4": "YouTube Shorts (Subscribe + bell)"}


def _cut_at_word(text: str, limit: int) -> str:
    text = " ".join(text.split())
    if len(text) <= limit:
        return text
    return text[:limit].rsplit(" ", 1)[0].rstrip(" ,;:-—") if " " in text[:limit] else text[:limit]


def clean_source_link(url: str) -> str:
    """The page to credit: a YouTube watch link without the time stamp, a TMDB film page without /images or #pick."""
    parts = urllib.parse.urlparse(url)
    host = parts.netloc.lower()
    if "youtube.com" in host:
        v = urllib.parse.parse_qs(parts.query).get("v", [""])[0]
        return f"https://www.youtube.com/watch?v={v}" if v else url.split("#")[0]
    if "youtu.be" in host:
        return f"https://www.youtube.com/watch?v={parts.path.strip('/')}"
    m = re.match(r"(/movie/\d+[^/]*)", parts.path)
    if "themoviedb.org" in host and m:
        return f"https://www.themoviedb.org{m[1]}"
    return url.split("#")[0]


def used_sources(job: dict, plan: dict, assets: Path) -> list[dict]:
    """The job's sources that the cuts really use, in source order: [{number, url, link, kind, outlet}]."""
    numbers = sorted({int(m[1]) for c in plan.get("cuts", []) if (m := re.match(r"(\d+)_", str(c.get("file", ""))))})
    out = []
    for n in numbers:
        if not 1 <= n <= len(job["sources"]):
            continue
        url = job["sources"][n - 1]
        link = clean_source_link(url)
        if "youtu" in urllib.parse.urlparse(url).netloc:
            channel = ""
            for p in sorted(assets.glob(f"{n:02d}_*.credit.txt")):
                channel = p.read_text(encoding="utf-8", errors="replace").split(" | ")[0].strip()
            outlet = f"{channel} (YouTube)" if channel and channel != "NA" else "YouTube"
            kind = "trailer"
        elif "themoviedb" in urllib.parse.urlparse(url).netloc:
            outlet, kind = "TMDB", "still"
        else:
            outlet, kind = urllib.parse.urlparse(url).netloc.replace("www.", ""), "other"
        declared = ((job.get("source_meta") or [{}] * n)[n - 1] or {}).get("kind", "")
        out.append({"number": n, "url": url, "link": link, "kind": declared or kind, "outlet": outlet})
    return out


def default_title(job: dict) -> str:
    first = re.split(r"(?<=[.!?])\s+", job["script"])[0].rstrip(".!?")
    title = _cut_at_word(first, TITLE_MAX)
    if len(title) < TITLE_MIN:
        title = _cut_at_word(f"{job['badge'].title()}: {job['slug'].replace('-', ' ')}", TITLE_MAX)
    return title


def default_description(job: dict) -> str:
    sentences = re.split(r"(?<=[.!?])\s+", job["script"])
    return _cut_at_word(sentences[1] if len(sentences) > 1 else sentences[0], DESCRIPTION_MAX)


def build_upload_pack(cfg: Config, job: dict, plan: dict, track: dict | None, assets: Path) -> dict:
    """Everything the upload form needs for one job. Raises JobError when an authored field breaks a review rule."""
    from . import movie, movie_hashtags, movie_media
    chan = movie.settings(cfg)
    bucket = str(job.get("bucket") or BADGE_BUCKET.get(job["badge"].upper(), "talk_of_town"))
    films = [str(f) for f in job.get("films") or []]
    actors = [str(a) for a in job.get("actors") or []]
    title = mask(str(job.get("title") or default_title(job)).strip())
    if not TITLE_MIN <= len(title) <= TITLE_MAX:
        raise JobError(f"title must be {TITLE_MIN}-{TITLE_MAX} characters, got {len(title)}: {title!r}")
    description = mask(_cut_at_word(str(job.get("description") or default_description(job)), DESCRIPTION_MAX))

    sources = used_sources(job, plan, assets)
    credit = "Sources & Credits: " + "; ".join(dict.fromkeys(f"{s['outlet']}, {s['link']}" for s in sources))
    if not sources:
        raise JobError("no source of this job is used by its cuts; there is nothing to credit")
    channels = [s["outlet"].replace(" (YouTube)", "") for s in sources if s["kind"] == "trailer"]
    parts = []
    if channels:
        parts.append("official trailers by " + ", ".join(dict.fromkeys(channels)) + " via YouTube")
    if any(s["kind"] == "still" for s in sources):
        parts.append("film stills from TMDB")
    footage = ("Footage: " + " and ".join(parts) + ". Narration, captions and edit are ours; footage and artwork belong "
               "to their studios and owners, shown for commentary.")
    lines = [description, movie.follow_line(cfg), footage]
    if any(s["kind"] == "still" for s in sources):
        lines.append(movie_media.TMDB_NOTICE)
    attribution = music.attribution_line(track)
    if attribution:
        lines.append(mask(attribution))

    people = {"cast": [{"name": a} for a in actors]} if actors else {}
    social = movie_hashtags.build(bucket, films, people, {}, actors)
    tags = movie.branded([mask(str(t)) for t in job.get("tags") or []],
                         [chan["channel_name"], chan["channel_handle"].lstrip("@")])
    for extra in (*films, *actors, *FILLER_TAGS):
        if len(tags) >= TAGS_MIN:
            break
        if extra.lower() not in {t.lower() for t in tags}:
            tags.append(extra)
    tags = tags[:TAGS_MAX]
    hashtags = movie.branded([t for t in social["instagram"] if t != movie_hashtags.CHANNEL_TAG][:7],
                             ["#" + chan["channel_name"].replace(" ", "")])[:8]
    return {"title": title, "description": description, "description_body": "\n".join(lines), "credit_line": credit,
            "tags": tags, "hashtags": hashtags, "instagram_hashtags": social["instagram"],
            "tiktok_hashtags": social["tiktok"], "bucket": bucket, "films": films, "actors": actors,
            "sources": [{"outlet": s["outlet"], "url": s["link"], "kind": s["kind"]} for s in sources],
            "music": ({"title": track.get("title"), "attribution": attribution} if track else None)}


def full_description(pack: dict) -> str:
    """What is pasted into the upload form: the body, the YouTube hashtags, and the locked credit line last."""
    return "\n\n".join(x for x in (pack["description_body"].strip(), " ".join(pack["hashtags"]), pack["credit_line"]) if x)


def render_upload_sheet(pack: dict, mp4_names: list[str]) -> str:
    """The upload sheet text (description.txt): the export.py layout plus the Instagram and TikTok hashtag sections."""
    from . import export
    from .export import SHEET_RULE
    full = full_description(pack)
    tags = export.fit_tags(pack["tags"])
    sheet = "\n".join([
        "UPLOAD SHEET - copy each section into YouTube Studio / Reels / TikTok. Nothing was uploaded for you.", "",
        SHEET_RULE, "TITLE", SHEET_RULE, pack["title"], "",
        SHEET_RULE, export.DESCRIPTION_HEADER, SHEET_RULE, full, "",
        SHEET_RULE, "HASHTAGS (YouTube; already inside the description)", SHEET_RULE, " ".join(pack["hashtags"]), "",
        SHEET_RULE, f"TAGS (comma separated, {sum(len(t) for t in tags)} characters)", SHEET_RULE, ", ".join(tags), "",
        SHEET_RULE, "INSTAGRAM HASHTAGS", SHEET_RULE, " ".join(pack["instagram_hashtags"]), "",
        SHEET_RULE, "TIKTOK HASHTAGS", SHEET_RULE, " ".join(pack["tiktok_hashtags"]), "",
        SHEET_RULE, "NOT FOR PASTING", SHEET_RULE,
        *[f"Video file:  {n}  -> {EXPORT_NAMES.get(n, '')}" for n in mp4_names],
        f"Bucket:      {pack['bucket']}", f"Films:       {', '.join(pack['films']) or '-'}", ""])
    export.verify_sheet(sheet)                       # the description must end with the credit line
    return sheet


def write_metadata(cfg: Config, job_dir: Path, job: dict, plan: dict, track: dict | None) -> dict:
    """description.txt (upload sheet) and upload_pack.json (the same fields, machine readable). Videos are not touched."""
    pack = build_upload_pack(cfg, job, plan, track, job_dir / "assets")
    names = [n for n in EXPORT_NAMES if (job_dir / n).is_file()] or list(EXPORT_NAMES)
    (job_dir / "description.txt").write_text(render_upload_sheet(pack, names), encoding="utf-8")
    out = {**pack, "description_full": full_description(pack), "files": {n: EXPORT_NAMES[n] for n in names}}
    (job_dir / "upload_pack.json").write_text(json.dumps(out, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return out


class EditError(JobError):
    """A human edit that breaks a rule (the review dashboard's rules)."""


def load_pack(job_dir: Path) -> dict:
    try:
        return json.loads((Path(job_dir) / "upload_pack.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise JobError(f"no readable upload_pack.json in {Path(job_dir).name} ({exc})")


def save_edit(job_dir: Path, title: str, description: str, tags: list) -> dict:
    """A human edit of title / description / tags, saved to upload_pack.json and description.txt exactly as the review
    dashboard does it: profanity masked, the 'Sources & Credits:' line locked and re-attached, the hashtags untouched."""
    job_dir = Path(job_dir)
    pack = load_pack(job_dir)
    title = mask(str(title)).strip()
    if not title:
        raise EditError("title cannot be empty")
    if len(title) > 100:
        raise EditError("title is longer than 100 characters")
    body = "\n".join(ln for ln in mask(str(description)).splitlines() if not ln.startswith(CREDIT_PREFIX)).strip()
    if not isinstance(tags, list):
        raise EditError("tags must be a list")
    clean: list[str] = []
    for t in tags:
        t = mask(str(t)).strip().lstrip("#").strip()
        if t and t.lower() not in {c.lower() for c in clean}:
            clean.append(t[:40])
    if len(clean) > 30:
        raise EditError("at most 30 tags")
    pack.update(title=title, description_body=body, tags=clean,
                description=next((ln.strip() for ln in body.splitlines() if ln.strip()), ""))
    pack["description_full"] = full_description(pack)
    if len(pack["description_full"]) > 5000:
        raise EditError("description is longer than 5000 characters")
    pack["human_edited"] = True
    names = [n for n in EXPORT_NAMES if (job_dir / n).is_file()] or list(pack.get("files") or EXPORT_NAMES)
    sheet = render_upload_sheet(pack, names)                    # also re-checks that the credit line ends the description
    (job_dir / "upload_pack.json").write_text(json.dumps(pack, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    (job_dir / "description.txt").write_text(sheet, encoding="utf-8")
    return pack


def track_for(cfg: Config, plan: dict, slug: str) -> dict | None:
    """The music track a job was rendered with: the one recorded in plan.json, else the one the render chose for this slug
    (the choice is a hash of the slug over the track list, so it can be repeated)."""
    tracks = music.ensure_music(cfg)
    wanted = (plan.get("music") or {}).get("file")
    if wanted:
        for t in tracks:
            if t.get("file") == wanted:
                return t
    return music.pick_track(tracks, slug)


def backfill_metadata(cfg: Config, job_dir: Path) -> dict:
    """Rewrite description.txt and upload_pack.json of a finished job from its job.json, plan.json and assets/.
    No download, no render: the .mp4 files are never opened for writing."""
    job_dir = job_dir.resolve()
    job = load_job(job_dir)
    try:
        plan = json.loads((job_dir / "plan.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise JobError(f"{job['slug']}: no readable plan.json ({exc}); render this job first")
    job["badge"] = plan.get("badge") or job["badge"]                  # the badge the render was allowed to use
    return write_metadata(cfg, job_dir, job, plan, track_for(cfg, plan, job["slug"]))


# ------------------------------------------------------------------ one job
@dataclass
class Result:
    slug: str
    ok: bool
    files: dict = field(default_factory=dict)
    problems: list = field(default_factory=list)
    notes: dict = field(default_factory=dict)


def run_job(cfg: Config, job_dir: Path, voice_mode: str = "auto", remote: bool = False,
            ledger: BatchLedger | None = None) -> Result:
    """Render one job folder. `voice_mode`: 'auto' (the owner's cloned voice when set up, else edge-tts), 'clone', 'edge'.
    `remote`: try the Pod's NVENC worker for the final encode (the caller started the Pod, see pod())."""
    job_dir = job_dir.resolve()
    job = load_job(job_dir)
    slug = job["slug"]
    res = Result(slug, False)
    work = job_dir / "_work"
    try:
        badge, why = enforce_badge(job)
        if why:
            log.warning("media-job: %s: badge %s -> %s (%s)", slug, job["badge"], badge, why)
            res.notes["badge_changed"] = why
        job["badge"] = badge
        res.notes["warnings"] = script_warnings(job)
        for warning in res.notes["warnings"]:
            log.warning("media-job: %s: %s", slug, warning)
        log.info("media-job: %s: gathering sources", slug)
        gather_assets(job, job_dir / "assets", ledger)
        visuals = load_visuals(cfg, job_dir / "assets")
        for v in visuals:                                  # NN_* files belong to job source NN
            n = int(v.path.name[:2]) if v.path.name[:2].isdigit() else 0
            if 1 <= n <= len(job["sources"]):
                v.source = job["sources"][n - 1]
                info = (job.get("source_meta") or [{}] * n)[n - 1]
                v.label = info.get("kind", "")
                if info.get("start") is not None or info.get("end") is not None:
                    v.span = (info.get("start"), info.get("end"))
        res.notes["videos"] = sum(v.kind == "video" for v in visuals)
        res.notes["stills"] = sum(v.kind == "still" for v in visuals)

        log.info("media-job: %s: voice", slug)
        joined, words, _dur, voice = build_voice(cfg, job["script"], work / "voice", voice_mode)
        voice_wav = work / "voice.wav"
        loudnorm_voice(cfg, joined, voice_wav)
        total = round(math.ceil(_dur * FPS) / FPS, 3)         # ends on the first frame boundary after the last word
        if total >= MAX_SECONDS - 0.5:
            raise JobError(f"the Short would be {total:.1f}s; it must stay under {MAX_SECONDS:g}s")
        mix = work / "mix.wav"
        track = mix_audio(cfg, voice_wav, total, slug, mix)
        res.notes["mix_trim_db"] = trim_mix(cfg, mix)
        res.notes["voice"], res.notes["music"] = voice, (track or {}).get("title", "none")

        frames = plan_frames(total)
        guard = None
        from . import smart_crop
        if smart_crop.bumper_guard_on(cfg):
            def guard(v, start, length):                   # no studio logo, bumper or title card inside a cut
                w, h = (int(n) for n in v.crop.split(":")[:2]) if v.crop else (v.width, v.height)
                return smart_crop.window_is_clean(cfg, v.path, start, length, v.crop, w, h)
        cuts = plan_cuts(visuals, frames, seed=sum(map(ord, slug)), ledger=ledger, guard=guard)
        from . import media_cast
        try:
            cast = media_cast.match(cfg, job, cuts, visuals, words, FPS, ledger, guard, work / "cast")
        except Exception:
            log.exception("media-job: %s: character matching failed; keeping the planned cuts", slug)
            cast = None
        if job.get("cast"):
            res.notes["cast"] = ("not checked: the cuts are as planned" if cast is None else
                                 f"{cast['matched']} of {cast['named']} cuts that name a character show them"
                                 + (f"; no footage found of {', '.join(cast['missing'])}" if cast["missing"] else "")
                                 + (f"; INCOMPLETE: {cast['unchecked']} file(s) could not be checked (Claude unavailable),"
                                    " run the job again" if cast.get("unchecked") else ""))
        log.info("media-job: %s: %d cuts of %.2f-%.2fs over %d source file(s)", slug, len(cuts), min(frames) / FPS,
                 max(frames) / FPS, len({id(c.visual) for c in cuts}))
        cuts_mp4 = build_cuts(cfg, cuts, work / "cuts", [v for v in visuals if v.kind == "still"])
        (job_dir / "plan.json").write_text(json.dumps({
            "duration": total, "voice": voice, "words": words, "badge": badge,
            "music": ({"file": track.get("file"), "title": track.get("title")} if track else None),
            "cuts": [{"file": c.visual.path.name, "kind": c.visual.kind, "start": c.start, "motion": c.motion, "crop": c.crop, "character": c.character, "source_kind": c.visual.label,
                      "seconds": round(c.frames / FPS, 3)} for c in cuts]}, indent=1), encoding="utf-8")
        res.notes["cuts"] = [round(c.frames / FPS, 2) for c in cuts]

        for name, subscribe in (("reels_clean.mp4", False), ("shorts_yt.mp4", True)):
            ass = work / f"{Path(name).stem}.ass"
            ass.write_text(build_ass(cfg, job["badge"], words, total, subscribe), encoding="utf-8")
            log.info("media-job: %s: encoding %s", slug, name)
            res.notes.setdefault("rendered_on", {})[name] = encode(cfg, cuts_mp4, mix, ass, total, job_dir / name, remote)
            res.files[name] = job_dir / name
        write_metadata(cfg, job_dir, job, json.loads((job_dir / "plan.json").read_text(encoding="utf-8")), track)
        res.ok = True
    except Exception as exc:
        log.exception("media-job: %s failed", slug)
        res.problems.append(f"{type(exc).__name__}: {exc}")
    finally:
        if res.ok:
            shutil.rmtree(work, ignore_errors=True)
    return res


def check_result(cfg: Config, res: Result) -> Result:
    for name in ("reels_clean.mp4", "shorts_yt.mp4"):
        path = Path(res.files[name]) if name in res.files else None
        if path is None:
            res.problems.append(f"{name} was not made")
            continue
        res.problems += [f"{name}: {p}" for p in verify(cfg, path)]
    cuts = res.notes.get("cuts", [])
    if any(not CUT_MIN - 0.04 <= c <= CUT_MAX + 0.04 for c in cuts):
        res.problems.append(f"a cut is outside {CUT_MIN}-{CUT_MAX}s: {cuts}")
    res.ok = res.ok and not res.problems
    return res
