"""Keyed media sources for movie Shorts. Each is OFF until its key is in .env (never printed or logged):

* TMDB_API_KEY (themoviedb.org, free): what is trending this week, and film stills / backdrops. Credit: the notice in
  TMDB_NOTICE goes in the description of any Short made while the key is set.
* FLICKR_API_KEY (flickr.com, free): photos whose licence is CC BY, CC BY-SA, CC0 or Public Domain Mark. Every photo
  carries its own credit line (photographer, licence, page), and is never cached without it.

Nothing here raises: a source that fails is simply empty.
"""
from __future__ import annotations

import json
import logging
import urllib.parse
import urllib.request

from .config import get_env_key

log = logging.getLogger("clipper")

AGENT = "Mozilla/5.0 (compatible; cinemaspark-research/1.0)"
TMDB = "https://api.themoviedb.org/3"
TMDB_IMAGES = "https://image.tmdb.org/t/p/original"
TMDB_NOTICE = "This product uses the TMDB API but is not endorsed or certified by TMDB."
FLICKR = "https://www.flickr.com/services/rest/"
# Flickr licence ids: 4 CC BY, 5 CC BY-SA, 9 CC0, 10 Public Domain Mark
FLICKR_LICENSES = {"4": "CC BY 2.0", "5": "CC BY-SA 2.0", "9": "CC0", "10": "Public Domain Mark"}


def _get(url: str, headers: dict | None = None, timeout: float = 20.0) -> dict:
    req = urllib.request.Request(url, headers={"User-Agent": AGENT, **(headers or {})})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read(3_000_000).decode("utf-8", "replace"))


def tmdb_enabled() -> bool:
    return bool(get_env_key("TMDB_API_KEY"))


def _tmdb(path: str, params: dict | None = None, timeout: float = 20.0) -> dict:
    """A v4 read token (long, starts 'eyJ') is sent as a header, a v3 key as a parameter."""
    key = get_env_key("TMDB_API_KEY") or ""
    headers, query = {}, dict(params or {})
    if key.startswith("eyJ"):
        headers["Authorization"] = f"Bearer {key}"
    else:
        query["api_key"] = key
    return _get(f"{TMDB}{path}?{urllib.parse.urlencode(query)}", headers, timeout)


def trending_films(limit: int = 20) -> list[tuple[str, str]]:
    """[(title, release year)] trending this week on TMDB, most popular first; [] without a key."""
    if not tmdb_enabled():
        return []
    try:
        rows = _tmdb("/trending/movie/week").get("results", [])[:limit]
        return [(r["title"], (r.get("release_date") or "")[:4]) for r in rows if r.get("title")]
    except Exception as exc:
        log.info("tmdb: trending failed (%s: %s)", type(exc).__name__, str(exc)[:80])
        return []


def upcoming_films(limit: int = 10) -> dict[str, str]:
    """{title: release date} of the most popular upcoming films in TMDB (cached by movie_metadata); {} without a key."""
    if not tmdb_enabled():
        return {}
    from .movie_metadata import shared_client
    rows = sorted(shared_client().get_tmdb_upcoming(), key=lambda r: -float(r.get("popularity") or 0))[:limit]
    return {r["title"]: r.get("release_date", "") for r in rows if r.get("title")}


def tmdb_hits(film: str, year: str = "", limit: int = 10) -> list[dict]:
    """Backdrops of a film as image-search hits ({'url','title','page','width','height','source'}); [] without a key."""
    if not tmdb_enabled():
        return []
    try:
        found = _tmdb("/search/movie", {"query": film, **({"year": year} if str(year).isdigit() else {})}).get("results", [])
        if not found:
            return []
        movie = found[0]
        images = _tmdb(f"/movie/{movie['id']}/images", {"include_image_language": "null"}).get("backdrops", [])
        images = sorted(images, key=lambda i: -float(i.get("vote_average") or 0))[:limit]
        return [{"url": TMDB_IMAGES + i["file_path"], "title": f"{movie['title']} still",
                 "page": f"https://www.themoviedb.org/movie/{movie['id']}", "width": int(i.get("width") or 0),
                 "height": int(i.get("height") or 0), "source": "tmdb",
                 "year_checked": str(year).isdigit()} for i in images if i.get("file_path")]
    except Exception as exc:
        log.info("tmdb: images failed for %r (%s: %s)", film, type(exc).__name__, str(exc)[:80])
        return []


def flickr_hits(query: str, limit: int = 12) -> list[dict]:
    """Creative Commons / public-domain Flickr photos for a search, each with its own `credit`; [] without a key."""
    key = get_env_key("FLICKR_API_KEY")
    if not key:
        return []
    try:
        data = _get(FLICKR + "?" + urllib.parse.urlencode({
            "method": "flickr.photos.search", "api_key": key, "format": "json", "nojsoncallback": 1, "text": query,
            "license": ",".join(FLICKR_LICENSES), "sort": "relevance", "safe_search": 1, "content_type": 1,
            "per_page": limit, "extras": "license,owner_name,url_o,url_k,url_h,url_l"}))
        out = []
        for p in (data.get("photos") or {}).get("photo", []):
            size = next(((p[f"url_{s}"], int(p.get(f"width_{s}") or 0), int(p.get(f"height_{s}") or 0))
                         for s in ("o", "k", "h", "l") if p.get(f"url_{s}")), None)
            licence = FLICKR_LICENSES.get(str(p.get("license")))
            if not size or not licence:
                continue
            page = f"https://www.flickr.com/photos/{p['owner']}/{p['id']}"
            out.append({"url": size[0], "title": p.get("title") or query, "page": page, "width": size[1],
                        "height": size[2], "source": "flickr",
                        "credit": f"Photo: {p.get('ownername') or 'Flickr user'} / Flickr, {licence}, {page}"})
        return out
    except Exception as exc:
        log.info("flickr: search failed for %r (%s: %s)", query, type(exc).__name__, str(exc)[:80])
        return []


def image_hits(film: str, year: str = ""):
    """The extra image sources for one film as a function of the search query (what fetch_topic_images asks for)."""
    asked: list[bool] = []

    def extra(query: str) -> list[dict]:
        hits = []
        if not asked:                                           # the film's own stills once, not for every query
            asked.append(True)
            hits = tmdb_hits(film, year)
        return hits + flickr_hits(query)
    return extra
