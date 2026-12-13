"""Trend radar for movie Shorts: which films people are looking at now, and which are about to peak.

Signals, all public and metadata only (nothing is signed in to, nothing downloaded but text):
    Wikipedia page views (search interest and its velocity), Netflix's published weekly Top 10, Wikipedia's weekly US
    box-office list, the film trade feeds in config/movie_watchlist.json (news recency and mentions, Easter-egg and
    upcoming-release stories) and view counts of this week's trailer uploads on YouTube.
Social networks are not read. A missing signal scores 0; it is never guessed.

pre-score (0-10) = velocity (3) + recency (2.5) + buzz (2.5) + hook strength (2, added once the hook is written).
"""
from __future__ import annotations

import json
import logging
import math
import re
import time
import urllib.parse
from datetime import date, datetime, timedelta, timezone

from . import movie_media, newsimage, watchlist
from .config import Config

log = logging.getLogger("clipper")

CACHE_HOURS = 3
API = "https://en.wikipedia.org/w/api.php"
NETFLIX = "https://www.netflix.com/tudum/top10/data/all-weeks-global.tsv"
TRAILER_QUERIES = ("official trailer movie", "official teaser trailer movie")
EGGS = re.compile(r"easter egg|post[- ]credits?|ending explained|hidden (?:detail|nod|reference|clue)|fan theor|"
                  r"you (?:may have )?missed|callback|breakdown", re.I)
UPCOMING = re.compile(r"teaser|first (?:look|footage)|casting|joins .{0,40}cast|cast as|to star|release date|"
                      r"fan theor|leak|set photos|filming|sequel|in development", re.I)
LEAKS = re.compile(r"\b(leak(?:s|ed)?|rumou?rs?|rumou?red|reportedly|insiders?|scoop|set (?:photos?|videos?|footage|leaks?)|"
                   r"spotted (?:filming|on set)|on[- ]set|behind[- ]the[- ]scenes|test screenings?|early (?:reactions?|screenings?)|"
                   r"concept art|storyboards?|script (?:leak|details?)|plot (?:leak|details)|filming (?:photos|footage)|"
                   r"unscripted|improvis\w+)\b", re.I)
QUOTED = re.compile(r"(?:^|[\s(])['‘]([A-Z0-9][^'‘’]{1,60}?)['’](?=[\s,.:;!?)]|$)")
TRAILER_TITLE = re.compile(r"^(.*?)\s*(?:\||-|–|—)?\s*(?:official\s+|final\s+|new\s+)?(?:teaser\s+)?(?:trailer|teaser)\b", re.I)
NOT_FILMS = re.compile(r"^(list of|deaths in|special:|wikipedia:|main page)|season \d|\bseries\b|\bepisode\b", re.I)


def norm(title: str) -> str:
    """The comparable form of a film title: no year / "(film)" suffix, lower-case words only."""
    text = re.sub(r"\s*\((?:\d{4} )?(?:[a-z]+ )?film\)\s*$", "", title or "", flags=re.I)
    return " ".join(re.findall(r"[a-z0-9]+", text.lower().replace("’", "").replace("'", "")))


def mentions(title: str, text: str) -> bool:
    """The film's name in a headline. A one-word name is only a film when capitalised AND quoted or called one
    ("hit Steps", "King trailer"), so "Steps back" or "Stephen King" do not count."""
    key = norm(title)
    if len(key) < 3:
        return False
    if " " not in key:
        word = re.sub(r"\s*\(.*\)$", "", title).strip()
        w = re.escape(word)
        return bool(re.search(rf"['‘\"“]{w}['’\"”,]|\b(?i:film|movie|hit|sequel|thriller|comedy) {w}\b|"
                              rf"(?<![A-Za-z0-9]){w} (?i:movie|film|sequel|trailer|teaser|box office|ending)\b", text))
    return f" {key} " in f" {norm(text)} "


# ------------------------------------------------------------------ signals
def _get(url: str, limit: int = 4_000_000) -> str:
    raw, _ = newsimage.download_retry(url, limit, 40, tries=2)
    return raw.decode("utf-8", "replace")


def _wiki(params: dict) -> dict:
    return json.loads(_get(f"{API}?{urllib.parse.urlencode({'format': 'json', **params})}"))


def netflix_films(text: str) -> dict[str, int]:
    """{title: best rank} of the films in the newest week of Netflix's Top 10 file."""
    lines = text.splitlines()
    if len(lines) < 2:
        return {}
    head = lines[0].split("\t")
    rows = [dict(zip(head, ln.split("\t"))) for ln in lines[1:]]
    newest = max(r.get("week", "") for r in rows)
    out: dict[str, int] = {}
    for r in rows:
        if r.get("week") == newest and r.get("category", "").startswith("Films"):
            title, rank = r.get("show_title", ""), int(r.get("weekly_rank") or 10)
            out[title] = min(rank, out.get(title, 99))
    return out


def box_office_films(year: int) -> list[str]:
    """The last weekend number-one films, newest last."""
    data = _wiki({"action": "parse", "prop": "wikitext", "page": f"List_of_{year}_box_office_number-one_films_in_the_United_States"})
    # the film column of the first (weekly) table only: it comes before the gross, while the notes after it name
    # records held by older films, and the later tables list the year's biggest films
    weekly = data["parse"]["wikitext"]["*"].split("{|", 1)[-1].split("\n|}", 1)[0]
    found = [name for row in weekly.split("|-")
             for name in re.findall(r"''\[\[([^\]|]+)(?:\|[^\]]*)?\]\]''", row.split("$", 1)[0])]
    return list(dict.fromkeys(found))[-4:]


def top_viewed(day: date) -> list[str]:
    url = f"https://wikimedia.org/api/rest_v1/metrics/pageviews/top/en.wikipedia/all-access/{day:%Y/%m/%d}"
    articles = json.loads(_get(url))["items"][0]["articles"]
    return [a["article"].replace("_", " ") for a in articles
            if re.search(r"\((?:\d{4} )?(?:[a-z]+ )?film\)$", a["article"].replace("_", " "), re.I)][:15]


def trailer_views() -> dict[str, int]:
    out: dict[str, int] = {}
    for query in TRAILER_QUERIES:
        url = watchlist.SEARCH_URL.format(q=urllib.parse.quote(query))
        for item in watchlist.clean_items(watchlist.fetch_metadata(url, 20), 20):
            m = TRAILER_TITLE.match(item["title"])
            title = m[1].strip(" |-–—:") if m else ""
            if 2 < len(title) < 60 and not NOT_FILMS.search(title):
                out[title] = max(item["views"], out.get(title, 0))
    return out


def resolve_articles(titles: list[str], year: int) -> dict[str, dict]:
    """{title: {article, year}} for the titles that have a film article (Wikipedia's short description says "film")."""
    options: dict[str, list[str]] = {}
    for t in titles:
        if "|" in t or "#" in t:
            continue
        options[t] = [t] if t.endswith("film)") else [f"{t} ({year} film)", f"{t} ({year - 1} film)", f"{t} (film)", t]
    wanted = list(dict.fromkeys(a for group in options.values() for a in group))
    found: dict[str, tuple] = {}
    for i in range(0, len(wanted), 40):
        data = _wiki({"action": "query", "prop": "description", "redirects": 1, "titles": "|".join(wanted[i:i + 40])})
        query = data.get("query") or {}
        moved = {m["from"]: m["to"] for key in ("normalized", "redirects") for m in query.get(key, [])}
        pages = {p["title"]: p.get("description", "") for p in query.get("pages", {}).values() if "missing" not in p}
        for asked in wanted[i:i + 40]:
            final = moved.get(asked, asked)
            final = moved.get(final, final)
            what = pages.get(final, "")
            if re.search(r"\bfilm\b", what, re.I) and not re.search(r"series|franchise|soundtrack|list of", what, re.I):
                m = re.search(r"\b(19|20)\d\d\b", what)
                found[asked] = (final, m[0] if m else "")
    out = {}
    for title, group in options.items():
        hit = next((found[a] for a in group if a in found), None)
        if hit:
            out[title] = {"article": hit[0], "year": hit[1]}
    return out


def page_views(articles: list[str], days: int = 17) -> dict[str, list[int]]:
    """{article: daily views, oldest first} from Wikipedia's own page-view data."""
    out: dict[str, dict] = {}
    for i in range(0, len(articles), 20):
        params = {"action": "query", "prop": "pageviews", "pvipdays": days, "titles": "|".join(articles[i:i + 20])}
        more: dict = {}
        for _ in range(12):
            data = _wiki({**params, **more})
            for page in ((data.get("query") or {}).get("pages") or {}).values():
                for day, n in (page.get("pageviews") or {}).items():
                    if n is not None:
                        out.setdefault(page["title"], {})[day] = int(n)
            more = data.get("continue") or {}
            if not more:
                break
    return {title: [v[d] for d in sorted(v)] for title, v in out.items()}


# ------------------------------------------------------------------ scoring
def velocity(views: list[int]) -> float:
    """Last 3 days against the days before: 1.0 = flat."""
    if len(views) < 7:
        return 0.0
    recent, before = views[-3:], views[:-3]
    base = sum(before) / len(before)
    return sum(recent) / len(recent) / base if base else 0.0


def score_parts(film: dict, now: datetime) -> dict:
    views = film.get("views") or []
    speed = velocity(views)
    v = 3.0 * min(max(speed - 1.0, 0.0) / 2.0, 1.0)
    ages = [(now - datetime.fromisoformat(m["published"])).total_seconds() / 3600 for m in film.get("news", [])
            if m.get("published")]
    r = 2.5 * max(0.0, 1.0 - min(ages) / 96) if ages else 0.0
    if film.get("netflix") or film.get("box_office") or film.get("tmdb_rank") or film.get("tmdb_upcoming"):
        r = max(r, 1.5)                                       # on a current chart is current
    daily = sum(views[-3:]) / 3 if views else 0.0
    buzz = (1.2 * min(math.log10(daily + 1) / 5, 1.0) + 0.6 * min(len(film.get("news", [])) / 5, 1.0)
            + (0.7 * (11 - film["netflix"]) / 10 if film.get("netflix") else 0.0) + (0.7 if film.get("box_office") else 0.0)
            + (0.7 * (21 - film["tmdb_rank"]) / 20 if film.get("tmdb_rank") else 0.0)
            + (0.5 if film.get("tmdb_upcoming") else 0.0)
            + 0.7 * min(math.log10(film.get("trailer_views", 0) + 1) / 7, 1.0))
    return {"velocity": round(v, 2), "recency": round(r, 2), "buzz": round(min(buzz, 2.5), 2),
            "views_per_day": round(daily), "view_ratio": round(speed, 2)}


def trend_score(film: dict) -> float:
    s = film["parts"]
    return round(s["velocity"] + s["recency"] + s["buzz"], 2)


def pre_score(parts: dict, hook_total: float) -> float:
    """0-10: the trend signals plus up to 2 points for the hook's own score (0-10)."""
    return round(parts.get("velocity", 0) + parts.get("recency", 0) + parts.get("buzz", 0)
                 + 2.0 * min(max(hook_total, 0.0), 10.0) / 10.0, 2)


def describe(film: dict) -> str:
    """The signals in words, for the writer and the review dashboard's record."""
    p, bits = film["parts"], []
    if p["views_per_day"]:
        bits.append(f"{p['views_per_day']:,} Wikipedia views a day ({p['view_ratio']}x its usual)")
    if film.get("netflix"):
        bits.append(f"Netflix Top 10 films rank {film['netflix']}")
    if film.get("box_office"):
        bits.append("recent US box-office number one")
    if film.get("tmdb_rank"):
        bits.append(f"TMDB trending rank {film['tmdb_rank']} this week")
    if film.get("tmdb_upcoming"):
        bits.append(f"TMDB upcoming: releases {film['tmdb_upcoming']}")
    if film.get("trailer_views"):
        bits.append(f"trailer upload with {film['trailer_views']:,} views this week")
    if film.get("news"):
        bits.append(f"{len(film['news'])} trade headline(s)")
    return "; ".join(bits) or "no trend signal"


MIN_VIEWS, MIN_TRAILER_VIEWS = 3000, 1_000_000


def recognisable(film: dict) -> bool:
    """Something a general audience has heard of: on a chart, a big trailer, or real search interest."""
    return bool(film.get("netflix") or film.get("box_office") or film.get("tmdb_rank") or film.get("tmdb_upcoming")
                or film.get("trailer_views", 0) >= MIN_TRAILER_VIEWS
                or film.get("parts", {}).get("views_per_day", 0) >= MIN_VIEWS)


# ------------------------------------------------------------------ feeds
FEED_CACHE_MINUTES = 30
# Reddit refuses the default client name; its public RSS answers a descriptive one. Never signed in to.
REDDIT_AGENT = "python:cinemaspark-trends:v1.0 (local research script)"
REDDIT_NOISE = re.compile(r"submitted by\s+/?u/\S+|/?u/[A-Za-z0-9_-]{3,}|\[link\]|\[comments\]", re.I)
_feed_cache: dict[str, tuple[float, object]] = {}


def is_reddit(url: str) -> bool:
    return (urllib.parse.urlsplit(url).hostname or "").endswith("reddit.com")


def parse_url(url: str):
    """One feed, read at most every FEED_CACHE_MINUTES in this process (every bucket asks for the same feeds)."""
    import feedparser
    from .news import USER_AGENT
    hit = _feed_cache.get(url)
    if hit and time.time() - hit[0] < FEED_CACHE_MINUTES * 60:
        return hit[1]
    parsed = feedparser.parse(url, agent=REDDIT_AGENT if is_reddit(url) else USER_AGENT)
    _feed_cache[url] = (time.time(), parsed)
    return parsed


def scrub(text: str) -> str:
    """A Reddit post's text without user names or link furniture: people's handles are never repeated."""
    return " ".join(REDDIT_NOISE.sub(" ", text or "").split())


NAMED = re.compile(r"\b(?:[A-Z][a-zA-Z]+|[A-Z]{2,}|\d{3})\b")
# headline words that say nothing about which story it is (most headlines are in title case)
STOP_NAMES = set("""the and for with from into over this that these those what when where which while why how who
whose will would could should have has had been being their there here then than just more most best worst every
first last next final new old official exclusive review reviews trailer teaser movie movies film films show shows
series season episode star stars says said reveals revealed reveal explains explained gets get got makes make made
takes take takes look looks looking like after before about again still even only also back down out off sets set
year years day days week weeks time times one two three four five big huge real really now all its his her they
you your our not but can just why streaming release released director actor actress box office opening weekend
update updates watch fans fan returns return""".split())
COMMON_SHARE = 0.12            # a word in more of the day's headlines than this is not a story's name
_df_cache: dict[int, tuple[int, dict]] = {}


def names_in(title: str) -> set[str]:
    """The capitalised words of a headline ("Villeneuve", "Bond", "Doomsday"), lower-cased, generic ones left out."""
    return {w.lower() for w in NAMED.findall(title or "") if len(w) > 2 and w.lower() not in STOP_NAMES}


def _doc_freq(rows: list[dict]) -> dict:
    key = id(rows)
    hit = _df_cache.get(key)
    if hit and hit[0] == len(rows):
        return hit[1]
    df: dict[str, int] = {}
    for r in rows:
        for w in names_in(r.get("title", "")):
            df[w] = df.get(w, 0) + 1
    _df_cache[key] = (len(rows), df)
    return df


def coverage(title: str, rows: list[dict], outlet: str = "") -> int:
    """How many OTHER outlets ran a headline sharing a distinctive name with this one: the talk of the town is covered
    widely. Words in more than COMMON_SHARE of the headlines do not count (they are not one story's)."""
    df = _doc_freq(rows)
    limit = max(3, COMMON_SHARE * len(rows))
    mine = {w for w in names_in(title) if df.get(w, 0) <= limit}
    if not mine:
        return 0
    return len({r["outlet"] for r in rows if r.get("outlet") != outlet and mine & names_in(r.get("title", ""))})


# ------------------------------------------------------------------ the radar
def feed_rows(wl: dict, hours: float, now: datetime) -> list[dict]:
    from .news import HARD_SKIP, parse_feed
    rows, seen = [], set()
    for name, url in wl["feeds"].items():
        try:
            parsed = parse_url(url)
            for s in parse_feed(name, parsed, now - timedelta(hours=hours)):
                s.summary = scrub(s.summary) if is_reddit(url) else s.summary
                text = f"{s.title} {s.summary}"
                if s.link not in seen and not HARD_SKIP.search(f"{text} {s.link}") and not watchlist.PROMOTIONAL.search(text):
                    seen.add(s.link)
                    rows.append({"outlet": s.outlet, "title": s.title, "summary": s.summary, "link": s.link,
                                 "published": s.published.isoformat()})
        except Exception as exc:
            log.warning("movie radar: feed %s failed (%s)", name, type(exc).__name__)
    return rows


def _safe(what: str, action, default):
    try:
        return action()
    except Exception as exc:
        log.warning("movie radar: no %s signal (%s: %s)", what, type(exc).__name__, str(exc)[:100])
        return default


def build(cfg: Config, wl: dict, now: datetime | None = None) -> dict:
    """{'films': [ranked candidates], 'rows': [feed rows], 'built': iso}."""
    now = now or datetime.now(timezone.utc)
    rows = feed_rows(wl, float(wl["settings"].get("feed_hours", 96)), now)
    netflix = _safe("Netflix chart", lambda: netflix_films(_get(NETFLIX)), {})
    office = _safe("box-office", lambda: box_office_films(now.year), [])
    viewed = _safe("Wikipedia top views", lambda: top_viewed(now.date() - timedelta(days=2)), [])
    trailers = _safe("trailer", trailer_views, {})
    tmdb = _safe("TMDB trending", lambda: dict(
        (title, rank) for rank, (title, _year) in enumerate(movie_media.trending_films(), 1)), {})
    upcoming = _safe("TMDB upcoming", movie_media.upcoming_films, {})
    quoted = [q.strip(" ,.") for r in rows for q in QUOTED.findall(r["title"])]
    titles = [t for t in dict.fromkeys([*netflix, *office, *viewed, *trailers, *tmdb, *upcoming, *quoted]) if not NOT_FILMS.search(t)]
    articles = _safe("Wikipedia article", lambda: resolve_articles(titles[:80], now.year), {})
    views = _safe("page view", lambda: page_views(list(dict.fromkeys(a["article"] for a in articles.values()))), {})
    films: dict[str, dict] = {}
    for title in titles:
        info = articles.get(title)
        name = info["article"] if info else title
        key = norm(name)
        if not key:
            continue
        film = films.setdefault(key, {"title": re.sub(r"\s*\((?:\d{4} )?(?:[a-z]+ )?film\)$", "", name),
                                      "article": info["article"] if info else "", "year": info["year"] if info else "",
                                      "views": views.get(name, []), "news": []})
        if title in netflix:
            film["netflix"] = min(netflix[title], film.get("netflix", 99))
        if title in office:
            film["box_office"] = True
        if title in tmdb:
            film["tmdb_rank"] = min(tmdb[title], film.get("tmdb_rank", 99))
        if title in upcoming:
            film["tmdb_upcoming"] = upcoming[title]                 # its release date
        if title in trailers:
            film["trailer_views"] = max(trailers[title], film.get("trailer_views", 0))
    for film in films.values():
        film["news"] = [r for r in rows if mentions(film["title"], r["title"])]
        text = " ".join(f"{r['title']} {r['summary']}" for r in film["news"])
        film["eggs"] = bool(EGGS.search(text))
        film["upcoming"] = (bool(UPCOMING.search(text)) or bool(film["year"] and int(film["year"]) > now.year)
                            or bool(film.get("tmdb_upcoming")))
        film["parts"] = score_parts(film, now)
    ranked = sorted((f for f in films.values() if recognisable(f)), key=trend_score, reverse=True)
    for r in rows:
        r["leak"] = bool(LEAKS.search(r["title"]))
    return {"films": ranked[:60], "rows": rows, "leaks": leak_rows(rows), "built": now.isoformat()}


def leak_rows(rows: list[dict], limit: int = 40) -> list[dict]:
    """Headlines of the feeds that report a leak, rumour, set scoop or behind-the-scenes detail, newest first. They are
    still ordinary feed rows: HARD_SKIP and the promo filter ran in feed_rows(), and the writer is told they are unconfirmed."""
    found = [r for r in rows if LEAKS.search(r.get("title", ""))]
    return sorted(found, key=lambda r: r.get("published", ""), reverse=True)[:limit]


def radar(cfg: Config, wl: dict, refresh: bool = False) -> dict:
    """The radar, rebuilt at most every CACHE_HOURS. Never raises."""
    path = cfg.data_dir / "movie_work" / "radar.json"
    try:
        if not refresh and path.is_file() and time.time() - path.stat().st_mtime < CACHE_HOURS * 3600:
            return json.loads(path.read_text(encoding="utf-8"))
        data = build(cfg, wl)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        log.info("movie radar: %d films ranked; top: %s", len(data["films"]),
                 ", ".join(f"{f['title']} {trend_score(f)}" for f in data["films"][:6]))
        return data
    except Exception:
        log.exception("movie radar failed (ignored)")
        return {"films": [], "rows": [], "built": ""}


def film_for(data: dict, title: str) -> dict | None:
    key = norm(title)
    return next((f for f in data.get("films", []) if norm(f["title"]) == key or norm(f.get("article", "")) == key), None)


def best_film_in(data: dict, text: str) -> dict | None:
    """The highest-ranked film a headline names."""
    return next((f for f in data.get("films", []) if mentions(f["title"], text)), None)
