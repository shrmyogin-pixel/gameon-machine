"""The shared video B-roll fetcher: up to 15 short, high-action clips for every news Short (news, gta, creators, tech, promo).

Sources, in this order, until there are enough clips:
  1. assets/gameplay/<game-slug>/   your own recordings
  2. YouTube via yt-dlp             VERIFIED channels only; with [news] official_only, only publisher / platform channels
                                    ([news] official_channels, the game's own channel, or its Steam developer / publisher)
  3. Steam store trailers           the publisher's official promotional videos (public store API, no key)
  4. Wikimedia Commons              freely licensed videos, credited with author and license (not with official_only)

Nothing is signed in to or unlocked: age-restricted, private and live videos are left alone. Source audio is dropped,
every source is credited, and a downloaded video is deleted as soon as its clips are cut. Everything is best-effort:
any failure returns fewer clips (the Short then uses pictures).
"""
from __future__ import annotations

import html
import json
import logging
import re
import shutil
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path

from . import creators, newsimage
from .imagesearch import topic_slug, topic_tokens
from .render import ENCODER_ARGS, _slot, pick_encoder
from .topics import topic_words
from .worker import ClipError, _ffmpeg, probe_duration

log = logging.getLogger("clipper")

CLIP_SECONDS = 4.5                 # 3-4 s on screen plus the transition into the next visual
INTRO_SKIP, OUTRO_SKIP = 5.0, 10.0  # studio logos at the start, end cards at the end
PER_VIDEO = 4                      # clips from one source video, so a Short shows at least two when it can
MIN_MOTION = 4.0                   # mean pixel change between samples; below this it is a still card or menu
EXTENSIONS = {".mp4", ".mov", ".mkv", ".webm"}
ALLOWED_HOSTS = (".steamstatic.com", "upload.wikimedia.org")
BLOCKED_DESCRIPTORS = {2, 3, 4}    # Steam: frequent violence / gore, adult-only sexual content, frequent nudity
WARN_DESCRIPTORS = BLOCKED_DESCRIPTORS | {1}      # dashboard warning: also "some nudity or sexual content"
STEAM = "https://store.steampowered.com/api/"
TRAILERS_PER_GAME = 4
DOWNLOAD_WORKERS = 3                 # most videos downloaded at the same time (a hard ceiling; [news] download_workers may lower it)
YT_RESULTS, YT_DOWNLOADS = 8, 4    # search hits looked at per query; videos downloaded per Short
YT_MIN_S, YT_MAX_S = 20, 1200
YT_MAX_BYTES = 300_000_000
# not footage of the thing itself, or not fit for the channel
YT_UNWANTED = re.compile(r"\b(react(?:s|ion|ing)?|concept|fan[- ]?made|fake|parody|podcast|leak(?:s|ed)?|mods?|modded|"
                         r"review|explained|theor(?:y|ies)|cheats?|hacks?|gore|brutal|fatalit(?:y|ies)|18\+|nsfw|"
                         r"casino|gambling|betting)\b", re.I)


def _json(url: str, timeout: float):
    raw, _ = newsimage.download_retry(url, 3_000_000, timeout, tries=2)
    return json.loads(raw.decode("utf-8", "replace"))


def _allowed(url: str) -> bool:
    parts = urllib.parse.urlparse(url or "")
    host = parts.hostname or ""
    return parts.scheme == "https" and any(host == h.lstrip(".") or host.endswith("." + h.lstrip(".")) for h in ALLOWED_HOSTS)


def _name(text: str) -> str:
    """Lower-case words only, with the usual spellings of one name made equal."""
    text = (text or "").lower().replace("’", "").replace("'", "")
    name = " ".join(re.findall(r"[a-z0-9]+", text))
    name = re.sub(r"\bgrand theft auto\b", "gta", name)
    return re.sub(r"\bgta vi\b", "gta 6", re.sub(r"\bgta v\b", "gta 5", name))


def same_game(topic: str, store_name: str) -> bool:
    """Footage of the wrong game is worse than a picture: the store entry must be the game itself (or, for a name of
    two or more words, that game with a subtitle). A number right after it means a different sequel."""
    t, n = _name(topic), _name(store_name)
    if not t or re.search(r"\b(soundtrack|demo|playtest|dlc|season pass|pack|artbook|server)\b", n):
        return False
    if t == n:
        return True
    rest = n[len(t) + 1:] if n.startswith(t + " ") else ""
    return len(t.split()) >= 2 and bool(rest) and not re.match(r"(\d+|[ivx]+)\b", rest)


def title_matches(topic: str, title: str, channel: str = "") -> bool:
    """A video counts when its title (or channel) names every distinctive word of the topic, and not a later sequel."""
    tokens = topic_tokens(_name(topic))
    text = _name(f"{title} {channel}")
    if not tokens or not all(re.search(rf"\b{re.escape(t)}\b", text) for t in tokens):
        return False
    return not re.search(rf"\b{re.escape(_name(topic))} (?:\d{{1,2}}|ii|iii|iv|v|vi)\b", _name(title))


def other_film(film: str, title: str, year: str = "", avoid: list | tuple = ()) -> bool:
    """True when a title names another entry of the franchise: "Blade Runner 2049" / "Blade Runner 2099" for the 1982
    "Blade Runner", a later part, or a word listed in `avoid` (sequels without a number). The film's own year is fine
    (this year and next when it is unknown)."""
    name, text = _name(film), _name(title)
    own = {year} if year else {str(date.today().year), str(date.today().year + 1)}
    after = re.findall(rf"\b{re.escape(name)} (\d{{1,4}}|ii|iii|iv|vi|part \w+|chapter \w+)\b", text)
    return any(a not in own for a in after) or any(re.search(rf"\b{re.escape(_name(w))}\b", text) for w in avoid)


# ------------------------------------------------------------------ sources
def own_sources(topic: str, root: Path) -> list[dict]:
    folder = root / topic_slug(topic)
    if not folder.is_dir():
        return []
    return [{"url": str(f), "source": "own", "credit": f"Video: own recording ({f.name})"}
            for f in sorted(folder.iterdir()) if f.suffix.lower() in EXTENSIONS]


def video_text(url: str) -> str:
    """A YouTube video's title and description (metadata only); "" when it cannot be read."""
    try:
        with _ydl({"skip_download": True}) as ydl:
            data = ydl.extract_info(url, download=False)
        return f"{data.get('title', '')} {data.get('description', '')}"
    except Exception as exc:
        log.info("video search: no description (%s)", type(exc).__name__)
        return ""


def queries(topic: str, kind: str) -> list[str]:
    if kind == "movie":
        return [f"{topic} official trailer", f"{topic} official clip", f"{topic} official teaser"]
    if kind == "creator":
        return [f"{topic} stream highlights", f"{topic} official"]
    if kind in ("tech", "pick"):
        return [f"{topic} official reveal", f"{topic} official trailer"]
    return [f"{topic} official trailer", f"{topic} gameplay"]


# words a publisher adds to its channel name ("Bethesda Softworks", "Nintendo of America")
CHANNEL_TAIL = re.compile(r"(?: (?:official|entertainment|studios?|interactive|inc|llc|ltd|co|corporation|softworks|"
                          r"of america|north america|america|europe|uk|usa|us))+$")


def channel_key(name: str) -> str:
    return CHANNEL_TAIL.sub("", _name(name))


def is_official(entry: dict, topic: str, official: set, kind: str = "") -> bool:
    """The channel belongs to a publisher or platform holder: it is listed (`official`, as channel_key values), or its
    name is exactly the game's (never assumed for a creator story, where that would be the creator's own channel)."""
    channel = str(entry.get("channel") or "")
    if channel_key(channel) in official:
        return True
    game = _name(topic)
    # nor for a film: a channel named like the title is usually something else ("Heartland" the TV series)
    return kind not in ("creator", "movie") and _name(channel) in (game, f"{game} official")


def official_names(cfg, topic: str, timeout: float) -> set:
    """channel_key values that count as official for this topic: the configured list plus the game's Steam developers
    and publishers."""
    names = list(cfg.news.get("official_channels", []))
    try:
        app = steam_app(topic, timeout)
        if app:
            names += [*(app[2].get("developers") or []), *(app[2].get("publishers") or [])]
    except Exception as exc:
        log.info("video search: no Steam publisher for %r (%s)", topic, type(exc).__name__)
    return {k for k in (channel_key(str(n)) for n in names) if k}


TECH_KINDS = ("tech", "pick")
# a company alone is not a product: "Lenovo" would give any laptop for a story about one handheld
MAKERS = set("""nvidia amd intel lenovo asus acer msi dell alienware razer corsair logitech steelseries hyperx sony
microsoft samsung lg apple google meta qualcomm gigabyte valve""".split())
PLATFORMS = set("playstation xbox nintendo steam pc windows android".split())


def product_words(subject: str) -> list[str]:
    """The words a video title must contain to be about this product; [] when the subject is only a company or platform."""
    words = [w for w in _name(subject).split() if w not in MAKERS]
    return words if any(w not in PLATFORMS for w in words) else []


def names_product(subject: str, title: str) -> bool:
    words, text = product_words(subject), _name(title)
    return bool(words) and all(re.search(rf"\b{re.escape(w)}\b", text) for w in words)


def usable_hit(topic: str, entry: dict, exclude: str = "") -> bool:
    title, channel = str(entry.get("title") or ""), str(entry.get("channel") or "")
    duration = entry.get("duration") or 0
    text = f"{title} {channel}"
    return bool(entry.get("id") and entry.get("channel_is_verified")
                and entry.get("live_status") not in ("is_live", "is_upcoming")
                and YT_MIN_S <= duration <= YT_MAX_S
                and entry["id"] not in (exclude or "")
                and title_matches(topic, title, channel)
                and not YT_UNWANTED.search(title)
                and not newsimage.GAMBLING_SOURCE.search(text)
                and not creators.UNSUITABLE.search(title))


class _Quiet:
    def debug(self, msg): pass
    def info(self, msg): pass
    def warning(self, msg): pass
    def error(self, msg): log.debug("yt-dlp: %s", str(msg)[:160])


def _ydl(options: dict):
    import yt_dlp
    return yt_dlp.YoutubeDL({"quiet": True, "no_warnings": True, "logger": _Quiet(), "noplaylist": True,
                             "socket_timeout": 20, **options})


def youtube_sources(topic: str, kind: str, exclude: str = "", official: set | None = None,
                    unwanted=None) -> list[dict]:
    """Verified-channel search hits, official ones first; with `official`, publisher channels only. [] on any failure."""
    results = YT_RESULTS if official is None else YT_RESULTS * 2      # most hits are not publishers: look further
    hits: dict[str, dict] = {}
    for query in queries(topic, kind):
        try:
            with _ydl({"extract_flat": True}) as ydl:
                found = ydl.extract_info(f"ytsearch{results}:{query}", download=False)
        except Exception as exc:
            log.info("video search: youtube failed for %r (%s: %s)", query, type(exc).__name__, str(exc)[:100])
            continue
        for entry in (found or {}).get("entries") or []:
            if (entry and usable_hit(topic, entry, exclude)
                    and not (unwanted and unwanted(str(entry.get("title") or "")))
                    and (official is None or is_official(entry, topic, official, kind))
                    and (kind not in TECH_KINDS or names_product(topic, str(entry.get("title") or "")))):
                hits.setdefault(entry["id"], entry)
        if len(hits) >= YT_DOWNLOADS * 2:
            break
    ranked = sorted(hits.values(), key=lambda e: not re.search(r"\b(official|trailer|reveal)\b", e["title"], re.I))
    return [{"url": f"https://www.youtube.com/watch?v={e['id']}", "source": "youtube",
             "credit": f"Video: {' '.join(str(e['channel']).split())} (YouTube) https://youtu.be/{e['id']}"}
            for e in ranked]


SIGN_IN = re.compile(r"sign in|\bage\b|log ?in|private video|members[- ]only|video unavailable", re.I)
_refused: set[str] = set()            # videos that need a sign-in (age gate, private, members): never tried twice per run


def download_youtube(url: str, folder: Path, any_site: bool = False) -> Path | None:
    """The video stream only (no audio), 720p-1080p, into `folder`. None when it cannot be had without signing in.
    `any_site` = another site (Dailymotion): its streams do not use the codecs named below."""
    if url in _refused:
        return None
    options = {"format": ("bv*[height<=1080][height>=480]/bv*[height<=1080]" if any_site else
                          "bv*[height<=1080][height>=720][vcodec^=avc1]/bv*[height<=1080][height>=720][vcodec^=vp9]"),
               "outtmpl": str(folder / "source_%(id)s.%(ext)s"), "max_filesize": YT_MAX_BYTES, "retries": 2}
    try:
        with _ydl(options) as ydl:
            info = ydl.extract_info(url, download=True)
        path = Path(info["requested_downloads"][0]["filepath"])
        return path if path.is_file() else None
    except Exception as exc:
        if SIGN_IN.search(str(exc)):
            _refused.add(url)                                  # no sign-in is ever used: the next source is tried at once
        log.info("video search: could not download %s (%s: %s)", url, type(exc).__name__, str(exc)[:120])
        return None


DAILYMOTION = "https://api.dailymotion.com/videos?"
ARCHIVE = "https://archive.org/"
FREE_LICENSE = re.compile(r"publicdomain|creativecommons\.org/(?:licenses/(?:by|by-sa)/|publicdomain)", re.I)


# what a non-studio upload may be: a trailer-sized promo, never a film, a recording or a "free download"
PROMO_TITLE = re.compile(r"\bofficial\b.{0,40}\b(?:trailer|teaser|tv spot|featurette|clip)\b|"
                         r"\b(?:trailer|teaser|tv spot|featurette|clip)\b.{0,40}\bofficial\b", re.I)
NOT_A_PROMO = re.compile(r"full (?:movie|film)|\bcam(?:rip)?\b|\bhdts?\b|\bhdrip\b|\bdvdrip\b|download|free|watch online|"
                         r"\bpart \d\b|\bepisode\b|\bs\d+e\d+\b|reaction|review|explained|breakdown|recap|"
                         r"fan[- ]?(?:made|cut)|parody|\bmod\b|gameplay", re.I)
OPEN_MAX_S = 300                      # a trailer, not a film
OPEN_CLIPS_MAX = 4                    # clips per Short that come from accounts other than the studio's


def dailymotion_sources(topic: str, kind: str, studios: set, unwanted=None, timeout: float = 20.0,
                        open_accounts: bool = False, accounts: set | None = None) -> list[dict]:
    """Videos on Dailymotion: a studio's OWN account always; with `open_accounts` also the listed `accounts` (channel_key
    values of established film outlets; verified ones when no list is given), but only
    a trailer-sized promo titled "official" (never a film, a recording or a download), at most one video per account
    and studios first. [] on failure."""
    hits: dict[str, dict] = {}
    for query in queries(topic, kind)[:2]:
        try:
            found = _json(DAILYMOTION + urllib.parse.urlencode({
                "search": query, "limit": 25, "sort": "relevance",
                "fields": "id,title,duration,owner.screenname,owner.verified,url,private,explicit"}), timeout)
        except Exception as exc:
            log.info("video search: dailymotion failed for %r (%s: %s)", query, type(exc).__name__, str(exc)[:100])
            continue
        for v in found.get("list") or []:
            owner, title = str(v.get("owner.screenname") or ""), str(v.get("title") or "")
            studio = channel_key(owner) in studios
            if not (v.get("id") and not v.get("private") and not v.get("explicit")
                    and YT_MIN_S <= (v.get("duration") or 0) <= (YT_MAX_S if studio else OPEN_MAX_S)
                    and title_matches(topic, title, "" if not studio else owner)
                    and not YT_UNWANTED.search(title) and not (unwanted and unwanted(title))):
                continue
            listed = channel_key(owner) in accounts if accounts else v.get("owner.verified") is True
            if not studio and not (open_accounts and listed and PROMO_TITLE.search(title)
                                   and not NOT_A_PROMO.search(title)):
                continue                                      # verified organisations only, and an OFFICIAL promo title
            hits.setdefault(v["id"], {**v, "studio": studio})
    ranked = sorted(hits.values(), key=lambda v: not v["studio"])
    out, owners = [], set()
    for v in ranked:
        owner = " ".join(str(v["owner.screenname"]).split())
        if owner.lower() in owners:                           # different accounts, not one account's whole catalogue
            continue
        owners.add(owner.lower())
        credit = (f"Video: {owner} (Dailymotion) {v['url']}" if v["studio"] else
                  f"Video: {topic} promo as posted by {owner} (Dailymotion) {v['url']}; the footage belongs to its studio")
        out.append({"url": v["url"], "source": "dailymotion", "studio": v["studio"], "credit": credit})
    return out[:YT_DOWNLOADS + (2 if open_accounts else 0)]


def archive_sources(topic: str, year: str, timeout: float = 25.0) -> list[dict]:
    """Internet Archive films that carry a public-domain or Creative Commons (BY / BY-SA) licence AND the film's year.
    Only old films have any, so a modern title finds nothing. [] on failure."""
    if not str(year).isdigit():
        return []
    try:
        phrase = " ".join(re.findall(r"[A-Za-z0-9']+", topic))
        found = _json(ARCHIVE + "advancedsearch.php?" + urllib.parse.urlencode({
            "q": f'title:("{phrase}") AND mediatype:movies AND licenseurl:(*)', "fl[]": ["identifier", "title", "year", "licenseurl"],
            "rows": 8, "output": "json"}, doseq=True), timeout)
        out = []
        for doc in (found.get("response") or {}).get("docs", []):
            licence = str(doc.get("licenseurl") or "")
            doc_year = str(doc.get("year") or "")
            if (not FREE_LICENSE.search(licence) or not doc_year.isdigit() or abs(int(doc_year) - int(year)) > 1
                    or not title_matches(topic, str(doc.get("title") or ""))):
                continue
            meta = _json(f"{ARCHIVE}metadata/{doc['identifier']}", timeout)
            files = [f for f in meta.get("files", []) if str(f.get("name", "")).lower().endswith(".mp4")
                     and 0 < int(f.get("size") or 0) <= 300_000_000]
            if files:
                best = max(files, key=lambda f: int(f.get("size") or 0))
                out.append({"url": f"{ARCHIVE}download/{doc['identifier']}/{urllib.parse.quote(best['name'])}",
                            "source": "archive",
                            "credit": f"Video: {doc.get('title')} ({doc_year}), Internet Archive, "
                                      f"{licence}, {ARCHIVE}details/{doc['identifier']}"})
        return out[:2]
    except Exception as exc:
        log.info("video search: archive failed for %r (%s: %s)", topic, type(exc).__name__, str(exc)[:100])
        return []


def steam_app(topic: str, timeout: float) -> tuple[int, str, dict] | None:
    """(app id, store name, details) of the game itself, None when the store has no such game. Raises on a failed lookup."""
    found = _json(STEAM + "storesearch/?" + urllib.parse.urlencode({"term": topic, "l": "english", "cc": "US"}), timeout)
    app = next((i for i in found.get("items", []) if i.get("type") == "app" and same_game(topic, i.get("name", ""))), None)
    if not app:
        return None
    appid = int(app["id"])
    return appid, app["name"], _json(STEAM + f"appdetails?appids={appid}&l=english&cc=US", timeout)[str(appid)]["data"]


def _descriptors(data: dict) -> set:
    return set((data.get("content_descriptors") or {}).get("ids") or [])


def mature_flag(subjects: list[str], timeout: float = 15.0) -> str:
    """For the review dashboard only (nothing is skipped): the story's games Steam flags for gore or sexual content,
    comma separated. '' = none flagged (or not sold on Steam); 'unchecked' = Steam could not be asked."""
    flagged, failed = [], False
    for topic in [t.strip() for t in subjects if t and topic_words(t)]:
        try:
            app = steam_app(topic, timeout)
        except Exception as exc:
            log.info("steam flags: lookup failed for %r (%s: %s)", topic, type(exc).__name__, str(exc)[:100])
            failed = True
            continue
        if app and WARN_DESCRIPTORS & _descriptors(app[2]):
            flagged.append(app[1])
    return ", ".join(dict.fromkeys(flagged)) or ("unchecked" if failed else "")


def steam_sources(topic: str, timeout: float) -> list[dict]:
    try:
        app = steam_app(topic, timeout)
        if not app:
            return []
        appid, name, data = app
        if BLOCKED_DESCRIPTORS & _descriptors(data):
            log.info("video search: %s trailers skipped (store marks gore or sexual content)", name)
            return []
        credit = (f"Video: official {data.get('name', name)} trailers (c) "
                  f"{', '.join(data.get('publishers') or ['the publisher'])}, https://store.steampowered.com/app/{appid}/")
        return [{"url": m["hls_h264"], "source": "steam", "credit": credit}
                for m in (data.get("movies") or [])[:TRAILERS_PER_GAME] if _allowed(m.get("hls_h264", ""))]
    except Exception as exc:
        log.info("video search: steam failed for %r (%s: %s)", topic, type(exc).__name__, str(exc)[:100])
        return []


def commons_sources(topic: str, timeout: float, year: str = "") -> list[dict]:
    params = {"action": "query", "format": "json", "generator": "search", "gsrnamespace": "6", "gsrlimit": "10",
              "gsrsearch": f"{topic} filetype:video", "prop": "videoinfo", "viprop": "url|size|extmetadata"}
    try:
        data = _json("https://commons.wikimedia.org/w/api.php?" + urllib.parse.urlencode(params), timeout)
        out = []
        for page in ((data.get("query") or {}).get("pages") or {}).values():
            info = (page.get("videoinfo") or [{}])[0]
            url = str(info.get("url", "")).split("?")[0]
            if int(info.get("height") or 0) < 720 or int(info.get("size") or 0) > 200_000_000:
                continue
            if not title_matches(topic, page.get("title", "")) or not _allowed(url):
                continue
            meta = info.get("extmetadata") or {}
            if year and year not in f"{page.get('title', '')} {(meta.get('ImageDescription') or {}).get('value', '')}":
                continue                                      # a film's title alone could be any other video

            def field(key: str, fallback: str) -> str:
                value = re.sub(r"<[^>]+>", "", html.unescape(str((meta.get(key) or {}).get("value", ""))))
                return " ".join(value.split())[:80] or fallback
            credit = (f"Video: {field('Artist', 'Wikimedia Commons contributor')}, {field('LicenseShortName', 'see file page')}, "
                      f"{info.get('descriptionurl', url)}")
            out.append({"url": url, "source": "commons", "credit": credit})
        return out[:3]
    except Exception as exc:
        log.info("video search: commons failed for %r (%s: %s)", topic, type(exc).__name__, str(exc)[:100])
        return []


# ------------------------------------------------------------------ choosing and cutting
def start_times(duration: float, n: int) -> list[float]:
    """Up to `n` non-overlapping clip starts spread over a video, skipping its first 5 s and last 10 s."""
    lo, hi = INTRO_SKIP, duration - OUTRO_SKIP - CLIP_SECONDS
    if hi < lo:
        return []
    n = max(1, min(n, int((hi - lo) // CLIP_SECONDS) + 1))
    step = (hi - lo) / max(n - 1, 1)
    return [round(lo + i * step, 2) for i in range(n)]


def motion_score(path: Path, start: float = 0.0) -> float:
    """How much happens in the window at `start`: mean change between frames 0.6 s apart. 0 for a window that is mostly
    black, flat or unreadable."""
    import cv2
    import numpy as np
    cap = cv2.VideoCapture(str(path))
    try:
        frames = []
        for i in range(6):
            cap.set(cv2.CAP_PROP_POS_MSEC, (start + 0.3 + i * 0.6) * 1000)
            ok, img = cap.read()
            if ok:
                frames.append(cv2.resize(cv2.cvtColor(img, cv2.COLOR_BGR2GRAY), (160, 90)).astype(np.int16))
    finally:
        cap.release()
    if len(frames) < 4 or sum(f.mean() >= 22 and f.std() >= 18 for f in frames) < len(frames) - 1:
        return 0.0
    return float(np.mean([np.abs(a - b).mean() for a, b in zip(frames, frames[1:])]))


def window_prints(path: Path, start: float = 0.0) -> list[tuple[int, int]]:
    """Fingerprints of up to three frames of the clip that starts at `start`; dark or flat frames say nothing and are
    left out (they would all look alike)."""
    import cv2
    cap = cv2.VideoCapture(str(path))
    try:
        out = []
        for offset in (0.5, 2.0, 3.5):
            cap.set(cv2.CAP_PROP_POS_MSEC, (start + offset) * 1000)
            ok, img = cap.read()
            if ok and cv2.cvtColor(img, cv2.COLOR_BGR2GRAY).std() >= 18:
                out.append(newsimage.fingerprint(img))
        return out
    finally:
        cap.release()


def shown_before(prints: list, seen: list) -> bool:
    """Two of a clip's frames (or its only usable one) look like frames an earlier Short showed."""
    if not prints or not seen:
        return False
    matches = sum(any(newsimage.is_duplicate(p, s) for s in seen) for p in prints)
    return matches >= min(2, len(prints))


def best_windows(scored: list[tuple[float, float]], n: int) -> list[float]:
    """[(start, motion)] -> the starts of the `n` liveliest windows, in playing order; still ones are never used."""
    top = sorted((s for s in scored if s[1] >= MIN_MOTION), key=lambda s: -s[1])[:max(n, 0)]
    return sorted(start for start, _ in top)


def _cut(cfg, url: str, start: float, dest: Path) -> bool:
    encoder = pick_encoder(cfg)
    try:
        with _slot(cfg):                                   # counts as an encode: [render] max_renders
            _ffmpeg(cfg, ["-ss", f"{start:.2f}", "-i", url, "-t", str(CLIP_SECONDS), "-map", "0:v:0", "-an",
                          "-vf", "scale=-2:'min(1080,ih)',fps=30", "-c:v", encoder, *ENCODER_ARGS[encoder],
                          "-pix_fmt", "yuv420p", dest], timeout=120)
        return dest.is_file()
    except (ClipError, OSError) as exc:
        log.info("video search: could not cut a clip (%s)", str(exc)[:120])
        dest.unlink(missing_ok=True)
        return False


def _remote_duration(cfg, url: str) -> float:
    from .proc import run
    exe = shutil.which(cfg.ffmpeg) or cfg.ffmpeg
    _, out = run([exe, "-hide_banner", "-i", url], timeout=60, low_priority=True)
    m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", out)
    if not m:
        raise ClipError("could not read the length of a remote video")
    return int(m[1]) * 3600 + int(m[2]) * 60 + float(m[3])


def clips_from(cfg, video: dict, folder: Path, want: int, first_n: int, seen: list | None = None) -> list[dict]:
    """Up to `want` lively clips from one source video, saved as folder/news_video_<n>.mp4. Windows that look like
    footage in `seen` (recent Shorts) are never used."""
    local: Path | None = None
    try:
        if video["source"] == "own":
            local = Path(video["url"])
        elif video["source"] in ("youtube", "dailymotion"):
            if "_download" in video:                           # fetched ahead, in parallel (see fetch_clips)
                local = video["_download"].result()
            else:
                local = download_youtube(video["url"], folder, any_site=video["source"] != "youtube")
            if local is None:
                return []
        src = str(local) if local else video["url"]
        duration = probe_duration(cfg, local) if local else _remote_duration(cfg, src)
        made: list[tuple[float, float, Path]] = []        # (start, motion, trial file)
        if local:                                          # score first, cut only the best
            windows = [s for s in start_times(duration, 16) if not (seen and shown_before(window_prints(local, s), seen))]
            starts = best_windows([(s, motion_score(local, s)) for s in windows], want)
        else:                                              # a stream: cut a few more than needed, then keep the best
            starts = start_times(duration, want + 2)
        for i, start in enumerate(starts):
            trial = folder / f"trial_{i}.mp4"
            if _cut(cfg, src, start, trial):
                if not local and seen and shown_before(window_prints(trial), seen):    # a stream: checked once cut
                    trial.unlink(missing_ok=True)
                    continue
                made.append((start, motion_score(trial), trial))
        keep = set(best_windows([(s, m) for s, m, _ in made], want))
        out = []
        for start, _, trial in made:
            if start in keep:
                dest = folder / f"news_video_{first_n + len(out)}.mp4"
                trial.replace(dest)
                out.append({"file": dest, "url": None if video["source"] == "own" else video["url"],
                            "source": video["source"], "credit": video["credit"],
                            "third_party": video.get("studio", True) is False})
            else:
                trial.unlink(missing_ok=True)
        return out
    except Exception as exc:
        log.info("video search: unusable video (%s: %s)", type(exc).__name__, str(exc)[:120])
        return []
    finally:
        for leftover in [*([local] if local and video["source"] != "own" else []), *folder.glob("trial_*")]:
            leftover.unlink(missing_ok=True)                   # this video's download and its trial cuts


def fetch_clips(cfg, subjects: list[str], folder: Path, own_root: Path, need: int = 5, timeout: float = 15.0,
                kind: str = "", exclude: str = "", youtube: bool = True, seen: list | None = None,
                official: list | None = None, unwanted=None, confirm=None, year: str = "",
                open_accounts: bool = False, accounts: list | None = None) -> list[dict]:
    """Up to `need` clips for the first of `subjects` that has footage. A generic subject ("Steam", "PlayStation") is
    not searched: it would match anything. `exclude` is a URL whose video must not be used; `seen` is footage recent
    Shorts showed (see window_prints), which is skipped.

    kind="movie": own recordings and YouTube only, from the `official` studio channels (never a game store).

    -> [{'file', 'url', 'source', 'credit'}]. Never raises."""
    workers = max(1, min(DOWNLOAD_WORKERS, int((cfg.news.get("download_workers", DOWNLOAD_WORKERS)) if cfg is not None else 1)))
    pool = ThreadPoolExecutor(max_workers=workers)
    try:
        return _fetch_clips(cfg, pool, subjects, folder, own_root, need, timeout, kind, exclude, youtube, seen, official,
                            unwanted, confirm, year, open_accounts, accounts)
    finally:
        pool.shutdown(wait=True, cancel_futures=True)        # downloads still running finish; the rest never start
        for leftover in folder.glob("source_*"):             # partial or unused downloads
            leftover.unlink(missing_ok=True)


def _prefetch(pool, folder: Path, videos: list[dict], confirm) -> None:
    """Start downloading the candidate videos now (at most the pool's workers at once) so the first one is ready while
    the next ones are still coming; clips_from then reads each result in the same order as before."""
    for video in videos:
        if video["source"] in ("youtube", "dailymotion") and (not confirm or confirm(video)):
            video["_download"] = pool.submit(download_youtube, video["url"], folder, video["source"] != "youtube")


SOURCE_NAMES = ("own", "youtube", "dailymotion", "archive", "commons (dated)", "steam", "commons")


def _fetch_clips(cfg, pool, subjects, folder, own_root, need, timeout, kind, exclude, youtube, seen, official, unwanted,
                 confirm, year, open_accounts, accounts) -> list[dict]:
    downloads = YT_DOWNLOADS + (3 if seen else 0)          # some sources may have nothing new left
    official_only = bool(cfg is not None and cfg.news.get("official_only", True))
    movie = kind == "movie"                                # a film title may be made of everyday words
    studios = {channel_key(n) for n in official or []}
    for topic in [t.strip() for t in subjects if t and (movie or topic_words(t))]:
        if kind in TECH_KINDS and not product_words(topic):
            continue
        kept: list[dict] = []
        sources = [lambda: own_sources(topic, own_root),
                   lambda: youtube_sources(topic, kind, exclude, **({"official": studios if movie else
                                                           official_names(cfg, topic, timeout)}
                                                           if official_only or movie else {}),
                                           **({"unwanted": unwanted} if unwanted else {}))[:downloads] if youtube else [],
                   lambda: dailymotion_sources(topic, kind, studios, unwanted, open_accounts=open_accounts,
                                       accounts={channel_key(a) for a in accounts or []})[:downloads + 2]
                   if movie and youtube else [],
                   lambda: archive_sources(topic, year, timeout) if movie else [],
                   lambda: commons_sources(topic, timeout, year) if movie and year else [],
                   lambda: [] if movie else steam_sources(topic, timeout),
                   lambda: [] if official_only or movie else commons_sources(topic, timeout)]
        for label, find in zip(SOURCE_NAMES, sources):
            began = time.monotonic()
            found = find()
            if found:
                log.info("video search: %s gave %d video(s) for %r in %.0f s", label, len(found), topic, time.monotonic() - began)
            _prefetch(pool, folder, found, confirm)
            for video in found:
                if len(kept) >= need:
                    return kept
                third = sum(bool(c.get("third_party")) for c in kept)
                if video.get("studio", True) is False and third >= OPEN_CLIPS_MAX:
                    continue                                  # other accounts' footage stays a minority of the Short
                if confirm and video["source"] in ("youtube", "dailymotion") and not confirm(video):
                    continue
                kept += clips_from(cfg, video, folder,
                                   min(PER_VIDEO if video.get("studio", True) else 2, need - len(kept),
                                       OPEN_CLIPS_MAX - third if video.get("studio", True) is False else PER_VIDEO),
                                   len(kept) + 1,
                                   **({"seen": seen} if seen else {}))
        if kept:
            return kept
    return []
