"""Extra sources for movie Shorts besides Wikipedia and the news feeds (all free, all credited):

* Marvel Database and DC Database (Fandom wikis, text under CC BY-SA 3.0): a comic storyline's own plot.
* Wikidata (CC0): who made a film, what it is based on.

Everything here never raises: a source that cannot be read is simply missing.
"""
from __future__ import annotations

import json
import logging
import re
import urllib.parse
import urllib.request

log = logging.getLogger("clipper")

AGENT = "Mozilla/5.0 (compatible; cinemaspark-research/1.0)"
FANDOM = {"marvel": ("marvel.fandom.com", "Marvel Database"), "dc": ("dc.fandom.com", "DC Database")}
FANDOM_LICENSE = "CC BY-SA 3.0"
SKIP_HEADINGS = re.compile(r"^(see also|references|trivia|notes|links|gallery|appearances|credits|"
                           r"creators|publication|reading order|collected editions|recommended reading|"
                           r"in other media|other media)\b", re.I)


def _json(url: str, timeout: float = 25.0) -> dict:
    req = urllib.request.Request(url, headers={"User-Agent": AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read(6_000_000).decode("utf-8", "replace"))


def _words(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]{3,}", text.lower())) - {"the", "and", "storyline", "event"}


def fandom_page(host: str, title: str, timeout: float = 25.0) -> str:
    """The wiki's own page title for `title`: the exact one, else the best search hit sharing its words. '' = none."""
    base = f"https://{host}/api.php?"
    exact = _json(base + urllib.parse.urlencode({"action": "query", "format": "json", "titles": title,
                                                  "redirects": 1}), timeout)
    page = next(iter((exact.get("query") or {}).get("pages", {}).values()), {})
    if page and "missing" not in page and str(page.get("pageid", "-1")) != "-1":
        return page["title"]
    found = _json(base + urllib.parse.urlencode({"action": "query", "format": "json", "list": "search",
                                                  "srsearch": title, "srlimit": 5}), timeout)
    want = _words(title)
    for hit in (found.get("query") or {}).get("search", []):
        got = _words(hit["title"])
        if want and len(want & got) >= max(1, len(want) - 1) and "/" not in hit["title"]:
            return hit["title"]
    return ""


def fandom_text(wiki: str, title: str, limit: int = 9000, timeout: float = 25.0) -> tuple[str, str, str]:
    """(page title, page URL, plain text of its summary / synopsis sections) or ('', '', '') when unreadable."""
    try:
        host, _ = FANDOM[wiki]
        page = fandom_page(host, title, timeout)
        if not page:
            return "", "", ""
        data = _json(f"https://{host}/api.php?" + urllib.parse.urlencode(
            {"action": "parse", "format": "json", "prop": "text", "redirects": 1, "page": page,
             "disableeditsection": 1}), timeout)["parse"]
        from bs4 import BeautifulSoup
        soup = BeautifulSoup(data["text"]["*"], "html.parser")
        for node in soup.select("aside, .toc, table, sup, script, style, .navbox, .reference, .mw-editsection"):
            node.decompose()
        parts, skipping = [], False
        for node in soup.find_all(["h2", "h3", "p", "li"]):
            text = node.get_text(" ", strip=True)
            if not text:
                continue
            if node.name in ("h2", "h3"):
                skipping = bool(SKIP_HEADINGS.match(text))
                if not skipping:
                    parts.append(f"[{text}]")
            elif not skipping:
                parts.append(text)
        body = "\n".join(parts)[:limit]
        return data["title"], f"https://{host}/wiki/{urllib.parse.quote(data['title'].replace(' ', '_'))}", body
    except Exception as exc:
        log.info("movie sources: no %s wiki text for %r (%s: %s)", wiki, title, type(exc).__name__, str(exc)[:80])
        return "", "", ""


def wikidata_facts(film: str, timeout: float = 25.0) -> tuple[str, str]:
    """(Wikidata item URL, one line of structured facts: based on, director, date, cast) for a film, or ('', '')."""
    try:
        api = "https://www.wikidata.org/w/api.php?"
        search = _json(api + urllib.parse.urlencode({"action": "wbsearchentities", "format": "json", "language": "en",
                                                      "search": film, "limit": 6, "type": "item"}), timeout)
        item = next((i for i in search.get("search", []) if re.search(r"\bfilm\b", i.get("description", ""), re.I)), None)
        if not item:
            return "", ""
        entity = _json(api + urllib.parse.urlencode({"action": "wbgetentities", "format": "json", "ids": item["id"],
                                                      "props": "claims|labels", "languages": "en"}), timeout)
        claims = entity["entities"][item["id"]]["claims"]

        def ids(prop: str, n: int = 5) -> list[str]:
            return [c["mainsnak"]["datavalue"]["value"]["id"] for c in claims.get(prop, [])
                    if c.get("mainsnak", {}).get("datavalue")][:n]
        wanted = {p: ids(p) for p in ("P144", "P57", "P161", "P674")}
        every = sorted({q for qs in wanted.values() for q in qs})
        labels = {}
        if every:
            names = _json(api + urllib.parse.urlencode({"action": "wbgetentities", "format": "json",
                                                         "ids": "|".join(every), "props": "labels",
                                                         "languages": "en"}), timeout)
            labels = {q: (v.get("labels", {}).get("en") or {}).get("value", "") for q, v in names["entities"].items()}

        def join(prop: str) -> str:
            return ", ".join(x for x in (labels.get(q, "") for q in wanted[prop]) if x)
        date = next((c["mainsnak"]["datavalue"]["value"]["time"][1:5] for c in claims.get("P577", [])
                     if c.get("mainsnak", {}).get("datavalue")), "")
        bits = [f"{item.get('label', film)} ({item.get('description', 'film')})"]
        for label, prop in (("based on", "P144"), ("director", "P57"), ("cast", "P161"), ("characters", "P674")):
            if value := join(prop):
                bits.append(f"{label}: {value}")
        if date:
            bits.append(f"released {date}")
        return f"https://www.wikidata.org/wiki/{item['id']}", "; ".join(bits)
    except Exception as exc:
        log.info("movie sources: no Wikidata facts for %r (%s: %s)", film, type(exc).__name__, str(exc)[:80])
        return "", ""
