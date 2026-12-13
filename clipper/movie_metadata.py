"""Film facts for CinemaSpark movie Shorts: TMDB (key from .env) cross-checked with Wikidata (CC0), cached locally.

`MovieMetadataClient.verify_movie(title, year)` is called before a script is written, so the title, release year,
director and cast the writer sees (and the credit line names) belong to the right film. Everything is free to use:
TMDB needs the credit in `movie_media.TMDB_NOTICE`, Wikidata is CC0. Nothing here raises: a source that cannot be read
is simply missing, and keys are never printed or logged.

Cache: data/movie_metadata_cache.json (7 days). Wikidata is slow and polite-use only, so every lookup is cached.
"""
from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

WIKIDATA_API_URL = "https://www.wikidata.org/w/api.php"
WIKIDATA_SPARQL_URL = "https://query.wikidata.org/sparql"
TMDB_BASE_URL = "https://api.themoviedb.org/3"
DEFAULT_USER_AGENT = "CinemaSparkPipeline/1.0 (https://www.youtube.com/@CinemaSparkTV)"
# the only .env settings this module reads (the rest of .env stays out of the process environment)
ENV_KEYS = ("TMDB_API_KEY", "TMDB_READ_ACCESS_TOKEN", "WIKIDATA_SPARQL_URL", "WIKIDATA_USER_AGENT")
FILM_WORDS = ("film", "movie", "animated")


def load_dotenv_if_present(env_path: Path | None = None) -> None:
    """Load the ENV_KEYS lines of .env into os.environ without overriding values that are already set."""
    path = env_path or (Path(__file__).resolve().parent.parent / ".env")
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    for raw_line in lines:
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        if key in ENV_KEYS and key not in os.environ:
            os.environ[key] = val.strip().strip('"').strip("'")


def _plain(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(text or "").lower()).strip()


_SHARED: "MovieMetadataClient | None" = None


def shared_client() -> "MovieMetadataClient":
    """One client per process, so the cache file is read once."""
    global _SHARED
    if _SHARED is None:
        _SHARED = MovieMetadataClient()
    return _SHARED


def _year(date_text: str) -> int | None:
    m = re.match(r"\s*\+?(\d{4})", date_text or "")
    return int(m[1]) if m else None


class MovieMetadataClient:
    """Combines TMDB (from .env) and Wikidata (CC0) with local JSON caching."""

    def __init__(
        self,
        cache_path: Path | None = None,
        user_agent: str = DEFAULT_USER_AGENT,
        ttl_seconds: int = 86400 * 7,
        timeout: float = 12.0,
    ) -> None:
        load_dotenv_if_present()
        self.tmdb_api_key = os.getenv("TMDB_API_KEY", "").strip()
        self.tmdb_bearer_token = os.getenv("TMDB_READ_ACCESS_TOKEN", "").strip()
        self.wikidata_sparql_url = os.getenv("WIKIDATA_SPARQL_URL", WIKIDATA_SPARQL_URL).strip()
        self.user_agent = os.getenv("WIKIDATA_USER_AGENT", user_agent).strip()
        self.ttl_seconds = ttl_seconds
        self.timeout = timeout

        default_cache = Path(__file__).resolve().parent.parent / "data" / "movie_metadata_cache.json"
        self.cache_path = cache_path or default_cache
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        self._cache: dict[str, dict[str, Any]] = self._load_cache()

    def _load_cache(self) -> dict[str, dict[str, Any]]:
        if not self.cache_path.exists():
            return {}
        try:
            data = json.loads(self.cache_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, json.JSONDecodeError):
            return {}

    def _save_cache(self) -> None:
        tmp = self.cache_path.with_name(self.cache_path.name + ".part")
        try:
            tmp.write_text(json.dumps(self._cache, indent=2, ensure_ascii=False), encoding="utf-8")
            tmp.replace(self.cache_path)                      # never a half-written cache
        except OSError:
            tmp.unlink(missing_ok=True)

    def _get_cached(self, key: str) -> Any | None:
        entry = self._cache.get(key)
        if not isinstance(entry, dict):
            return None
        ts = entry.get("ts", 0)
        if time.time() - ts <= self.ttl_seconds:
            return entry.get("value")
        return None

    def _set_cached(self, key: str, value: Any) -> None:
        self._cache[key] = {"ts": time.time(), "value": value}
        self._save_cache()

    def _http_json(
        self,
        url: str,
        headers: dict[str, str] | None = None,
        retries: int = 2,
    ) -> Any | None:
        req_headers = {
            "User-Agent": self.user_agent,
            "Accept": "application/json",
        }
        if headers:
            req_headers.update(headers)

        for attempt in range(retries + 1):
            try:
                req = Request(url, headers=req_headers, method="GET")
                with urlopen(req, timeout=self.timeout) as resp:
                    raw = resp.read(6_000_000).decode("utf-8")
                    return json.loads(raw)
            except (HTTPError, URLError, TimeoutError, json.JSONDecodeError, OSError):
                if attempt < retries:
                    time.sleep(0.5 * (attempt + 1))
        return None

    # ---------------- TMDB METHODS ----------------

    def tmdb_configured(self) -> bool:
        return bool(self.tmdb_api_key or self.tmdb_bearer_token)

    def _tmdb_headers(self) -> dict[str, str]:
        if self.tmdb_bearer_token:
            return {"Authorization": f"Bearer {self.tmdb_bearer_token}"}
        return {}

    def _tmdb_url(self, path: str, params: dict[str, Any] | None = None) -> str:
        query: dict[str, Any] = dict(params or {})
        if self.tmdb_api_key and not self.tmdb_bearer_token:
            query["api_key"] = self.tmdb_api_key
        qs = urlencode({k: v for k, v in query.items() if v is not None and v != ""})
        return f"{TMDB_BASE_URL}{path}?{qs}" if qs else f"{TMDB_BASE_URL}{path}"

    def search_tmdb_movie(self, title: str, year: int | None = None) -> dict[str, Any] | None:
        if not self.tmdb_configured():
            return None
        cache_key = f"tmdb:search:{title.lower().strip()}:{year or ''}"
        cached = self._get_cached(cache_key)
        if cached is not None:
            return cached

        params: dict[str, Any] = {
            "query": title,
            "include_adult": "false",
            "language": "en-US",
        }
        if year:
            params["year"] = year

        data = self._http_json(self._tmdb_url("/search/movie", params), headers=self._tmdb_headers())
        results = data.get("results") if isinstance(data, dict) else None
        top = results[0] if isinstance(results, list) and results else None
        if top:
            self._set_cached(cache_key, top)
        return top

    def get_tmdb_movie_details(self, tmdb_id: int) -> dict[str, Any] | None:
        if not self.tmdb_configured():
            return None
        cache_key = f"tmdb:movie:{tmdb_id}"
        cached = self._get_cached(cache_key)
        if cached is not None:
            return cached

        data = self._http_json(
            self._tmdb_url(f"/movie/{tmdb_id}", {"append_to_response": "credits", "language": "en-US"}),
            headers=self._tmdb_headers(),
        )
        if isinstance(data, dict) and data.get("id"):
            self._set_cached(cache_key, data)
            return data
        return None

    def get_tmdb_upcoming(self, region: str = "US") -> list[dict[str, Any]]:
        if not self.tmdb_configured():
            return []
        cache_key = f"tmdb:upcoming:{region}"
        cached = self._get_cached(cache_key)
        if isinstance(cached, list):
            return cached

        data = self._http_json(
            self._tmdb_url("/movie/upcoming", {"region": region, "language": "en-US", "page": 1}),
            headers=self._tmdb_headers(),
        )
        results = data.get("results") if isinstance(data, dict) and isinstance(data.get("results"), list) else []
        if results:                                           # an empty answer is a failure, not worth keeping a week
            self._set_cached(cache_key, results)
        return results

    # ---------------- WIKIDATA (CC0) METHODS ----------------

    def search_wikidata_film(self, title: str, limit: int = 5) -> list[dict[str, str]]:
        cache_key = f"wd:search:{title.lower().strip()}:{limit}"
        cached = self._get_cached(cache_key)
        if isinstance(cached, list):
            return cached

        qs = urlencode(
            {
                "action": "wbsearchentities",
                "search": title,
                "language": "en",
                "type": "item",
                "limit": limit,
                "format": "json",
            }
        )
        data = self._http_json(f"{WIKIDATA_API_URL}?{qs}")
        raw_items = data.get("search") if isinstance(data, dict) and isinstance(data.get("search"), list) else []
        out = [
            {
                "qid": str(item.get("id", "")),
                "label": str(item.get("label", "")),
                "description": str(item.get("description", "")),
            }
            for item in raw_items
            if item.get("id")
        ]
        if out:
            self._set_cached(cache_key, out)
        return out

    def query_wikidata_film_facts(self, qid: str) -> dict[str, Any]:
        qid_clean = qid.strip().upper()
        if not re.fullmatch(r"Q\d+", qid_clean):              # it is placed inside a query: digits only
            return {}
        cache_key = f"wd:facts:{qid_clean}"
        cached = self._get_cached(cache_key)
        if isinstance(cached, dict):
            return cached

        sparql = f"""
        SELECT ?itemLabel ?date ?directorLabel (GROUP_CONCAT(DISTINCT ?castLabel; SEPARATOR=", ") AS ?castList) WHERE {{
          BIND(wd:{qid_clean} AS ?item)
          OPTIONAL {{ ?item wdt:P577 ?date. }}
          OPTIONAL {{ ?item wdt:P57 ?director. }}
          OPTIONAL {{ ?item wdt:P161 ?cast. }}
          SERVICE wikibase:label {{ bd:serviceParam wikibase:language "en". }}
        }}
        GROUP BY ?itemLabel ?date ?directorLabel
        LIMIT 1
        """
        url = f"{self.wikidata_sparql_url}?{urlencode({'query': sparql, 'format': 'json'})}"
        data = self._http_json(url)
        bindings = (
            data.get("results", {}).get("bindings", [])
            if isinstance(data, dict) and isinstance(data.get("results"), dict)
            else []
        )
        row = bindings[0] if bindings else {}
        facts = {
            "qid": qid_clean,
            "title": row.get("itemLabel", {}).get("value", ""),
            "release_date": row.get("date", {}).get("value", ""),
            "director": row.get("directorLabel", {}).get("value", ""),
            "cast": row.get("castList", {}).get("value", ""),
            "license": "CC0",
        }
        if row:
            self._set_cached(cache_key, facts)
        return facts

    # ---------------- COMBINED VERIFICATION ----------------

    def verify_movie(self, title: str, year: int | None = None) -> dict[str, Any]:
        """Cross-check a movie using TMDB (from .env) and Wikidata (CC0).

        -> {query_title, canonical_title, release_date, release_year, tmdb_id, wikidata_qid, directors, cast, sources,
            year_conflict}. `sources` is empty when nothing could be confirmed; `year_conflict` is True when `year` was
            given and a source says the film is from another year (so it is probably a different film)."""
        tmdb_hit = self.search_tmdb_movie(title, year=year)
        tmdb_details = self.get_tmdb_movie_details(int(tmdb_hit["id"])) if tmdb_hit and tmdb_hit.get("id") else None

        wd_candidates = self.search_wikidata_film(title, limit=5)
        films = [c for c in wd_candidates if any(k in c.get("description", "").lower() for k in FILM_WORDS)]
        wd_best = next((c for c in films if year and str(year) in c.get("description", "")), films[0] if films else None)
        wd_facts = self.query_wikidata_film_facts(wd_best["qid"]) if wd_best and wd_best.get("qid") else {}

        sources: list[str] = []
        if tmdb_details:
            sources.append("TMDB")
        if wd_facts.get("qid") and wd_facts.get("title"):
            sources.append("Wikidata (CC0)")

        directors: list[str] = []
        cast_names: list[str] = []
        if isinstance(tmdb_details, dict):
            credits = tmdb_details.get("credits") or {}
            directors = [
                str(person.get("name"))
                for person in (credits.get("crew") or [])
                if person.get("job") == "Director" and person.get("name")
            ]
            cast_names = [
                str(person.get("name"))
                for person in (credits.get("cast") or [])[:6]
                if person.get("name")
            ]

        canonical_title = (
            (tmdb_details or {}).get("title")
            or wd_facts.get("title")
            or title
        )
        release_date = (
            (tmdb_details or {}).get("release_date")
            or wd_facts.get("release_date")
            or ""
        )
        years = {y for y in (_year((tmdb_details or {}).get("release_date", "")), _year(wd_facts.get("release_date", ""))) if y}
        # a search is fuzzy ("Logan" 1976 finds "Logan's Run"): the facts only count when the title is the same one
        matches = _plain(canonical_title) == _plain(title) or any(
            _plain(x) == _plain(title) for x in ((tmdb_details or {}).get("original_title"), wd_facts.get("title")) if x)
        conflict = bool(matches and year and years and all(abs(y - int(year)) > 1 for y in years))

        return {
            "query_title": title,
            "title_match": matches,
            "canonical_title": canonical_title,
            "release_date": release_date,
            "release_year": _year(release_date),
            "tmdb_id": (tmdb_details or {}).get("id"),
            "wikidata_qid": wd_facts.get("qid"),
            "directors": directors or ([wd_facts["director"]] if wd_facts.get("director") else []),
            "cast": cast_names or ([x.strip() for x in wd_facts["cast"].split(",") if x.strip()][:6] if wd_facts.get("cast") else []),
            "sources": sources,
            "year_conflict": conflict,
        }
