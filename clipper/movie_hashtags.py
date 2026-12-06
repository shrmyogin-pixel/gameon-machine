"""Instagram and TikTok hashtags for a finished movie Short (CinemaSpark).

Pure functions, no network. The signals are the ones the pipeline already holds: the film, the people TMDB / Wikidata
confirmed for it (`draft.verified`: directors and cast), the trend signals the radar wrote (`signals["why"]`: Netflix,
box office, upcoming, trailer, leak) and the bucket's niche. Each list is 4 to 5 tags, ends with #CinemaSpark, and never
contains a catch-all tag (#fyp, #viral, #love ...): those reach nobody who wants this Short. Instagram is capped at 5.
"""
from __future__ import annotations

import re
import unicodedata

CHANNEL_TAG = "#CinemaSpark"
INSTAGRAM_MAX = 5
TIKTOK_MAX = 5
MIN_TAGS = 4
MAX_TAG_CHARS = 30

# reach-chasing or empty tags: never added, whatever the source
BANNED = {"fyp", "foryou", "foryoupage", "fy", "viral", "trending", "trend", "love", "instagood", "explore", "reels",
          "reel", "shorts", "short", "follow", "followme", "like", "likeforlike", "l4l", "f4f", "tiktok", "instagram",
          "photooftheday", "fun", "happy", "cute", "video", "videos", "xyzbca", "goviral", "capcut", "edit", "new",
          "memes", "meme", "comedy", "music", "movies", "movie", "film", "cinema"}

# the niche of each bucket: (tags for Instagram, tags for TikTok), most specific first
CATEGORY = {
    "talk_of_town": (["#MovieNews", "#Hollywood"], ["#MovieNews", "#MovieTok"]),
    "hype_watch": (["#UpcomingMovies", "#MovieNews"], ["#UpcomingMovies", "#MovieTok"]),
    "showdown": (["#WhoDidItBest", "#MovieDebate"], ["#WhoDidItBest", "#MovieTok"]),
    "score_sound": (["#FilmScore", "#FilmComposer"], ["#FilmScore", "#MovieMusic"]),
    "post_credits": (["#PostCreditsScene", "#MovieDetails"], ["#PostCredits", "#MovieTok"]),
    "director_signature": (["#FilmDirector", "#Filmmaking"], ["#FilmDirector", "#FilmTok"]),
    "actor_spotlight": (["#MovieTrivia", "#ActorFacts"], ["#MovieTrivia", "#MovieTok"]),
    "quote_origins": (["#MovieQuotes", "#FamousLines"], ["#MovieQuotes", "#MovieTok"]),
    "alternate_cut": (["#DeletedScenes", "#AlternateEnding"], ["#DeletedScenes", "#FilmTok"]),
    "true_story": (["#TrueStory", "#BasedOnATrueStory"], ["#TrueStory", "#MovieTok"]),
    "fan_theories": (["#FanTheory", "#MovieTheories"], ["#FanTheory", "#MovieTok"]),
    "announcements_roundup": (["#UpcomingMovies", "#ComingSoon"], ["#UpcomingMovies", "#MovieTok"]),
    "casting_what_if": (["#CastingFacts", "#WhatIf"], ["#CastingFacts", "#MovieTok"]),
    "critic_consensus": (["#MovieReview", "#FilmCritics"], ["#MovieReview", "#FilmTok"]),
    "micro_essay": (["#Filmmaking", "#Cinematography"], ["#FilmTok", "#Filmmaking"]),
    "production_design": (["#ProductionDesign", "#MovieProps"], ["#MovieProps", "#BehindTheScenes"]),
    "filming_locations": (["#FilmingLocations", "#MovieLocations"], ["#FilmingLocations", "#TravelTok"]),
    "global_cinema": (["#WorldCinema", "#InternationalFilm"], ["#WorldCinema", "#FilmTok"]),
    "cult_comeback": (["#CultClassic", "#CultMovies"], ["#CultClassic", "#FilmTok"]),
    "easter_eggs": (["#EasterEggs", "#MovieDetails"], ["#EasterEggs", "#MovieTok"]),
    "ending_explained": (["#EndingExplained", "#MovieEnding"], ["#EndingExplained", "#MovieTok"]),
    "budget_vs_gross": (["#BoxOffice", "#MovieBudget"], ["#BoxOffice", "#MovieTok"]),
    "practical_stunts": (["#Stunts", "#PracticalEffects"], ["#Stunts", "#BehindTheScenes"]),
    "franchise_order": (["#WatchOrder", "#MovieFranchise"], ["#WatchOrder", "#MovieTok"]),
    "film_connections": (["#FilmConnections", "#CinematicUniverse"], ["#FilmConnections", "#FilmTok"]),
    "trailer_poster_breakdown": (["#TrailerBreakdown", "#MovieTrailer"], ["#TrailerBreakdown", "#MovieTok"]),
    "awards_trivia": (["#OscarsTrivia", "#AwardsSeason"], ["#Oscars", "#FilmTok"]),
    "cast_reunions": (["#CastReunion", "#MovieNews"], ["#CastReunion", "#MovieTok"]),
    "cinema_experiments": (["#BehindTheScenes", "#FilmFacts"], ["#BehindTheScenes", "#FilmTok"]),
    "comic_vs_screen": (["#ComicBooks", "#SuperheroMovies"], ["#ComicsVsMovies", "#MovieTok"]),
}
# what a trend signal sentence (movie_trends.describe) says -> a tag, first match wins; only when the signal is real
TREND = (
    (re.compile(r"\bleak|rumou?r|reportedly", re.I), "#MovieRumors"),
    (re.compile(r"\bNetflix\b", re.I), "#Netflix"),
    (re.compile(r"\bbox[- ]office\b", re.I), "#BoxOffice"),
    (re.compile(r"\bupcoming\b|\breleases \d{4}", re.I), "#ComingSoon"),
    (re.compile(r"\btrailer\b|\bteaser\b", re.I), "#MovieTrailer"),
)
FILLERS_INSTAGRAM = ["#MovieFacts", "#Cinephile"]
FILLERS_TIKTOK = ["#MovieTok", "#FilmTok", "#MovieFacts"]


def _ascii(text: str) -> str:
    return unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode()


def tag_of(text: str, camel: bool = True) -> str:
    """"The Big Lebowski (1998 film)" -> "#TheBigLebowski"; "" when nothing usable is left."""
    text = re.sub(r"\s*\((?:\d{4} )?(?:[A-Za-z]+ )?(?:film|movie)\)\s*$", "", _ascii(text), flags=re.I)
    text = re.sub(r"\s*\(\d{4}\)\s*$", "", text)
    words = re.findall(r"[A-Za-z0-9]+", text)
    if not words:
        return ""
    body = "".join(w[:1].upper() + w[1:] for w in words) if camel else "".join(words)
    if body.isdigit() or len(body) < 4 or len(body) + 1 > MAX_TAG_CHARS:
        return ""
    return "#" + body


def _banned(tag: str) -> bool:
    return tag.lstrip("#").lower() in BANNED


def _people(bucket: str, verified: dict, actors: list) -> list[str]:
    """The person the Short is most about: the director for craft buckets, the actors a showdown names, else the lead."""
    directors = [d for d in (verified or {}).get("directors") or [] if isinstance(d, str)]
    cast = [c.get("name", "") if isinstance(c, dict) else str(c) for c in (verified or {}).get("cast") or []]
    if bucket in ("director_signature", "micro_essay", "score_sound", "production_design", "alternate_cut", "cinema_experiments"):
        order = [*directors[:1], *cast[:1]]
    elif bucket in ("showdown", "actor_spotlight", "casting_what_if"):
        named = [a for a in actors if isinstance(a, str)]
        order = [*named[:1], *cast[:1], *directors[:1]]
    else:
        order = [*cast[:1], *directors[:1]]
    tags = []
    for name in order:
        tag = tag_of(name)
        if tag and not _banned(tag) and tag not in tags and " " in name.strip():
            tags.append(tag)
    return tags


def _trend(signals_text: str) -> str:
    for pattern, tag in TREND:
        if pattern.search(signals_text or ""):
            return tag
    return ""


def _pack(candidates: list[str], fillers: list[str], limit: int) -> list[str]:
    """Candidates in priority order, de-duplicated (case-insensitive), banned ones dropped, #CinemaSpark always last."""
    out: list[str] = []
    seen = {CHANNEL_TAG.lower()}

    def add(tag: str) -> None:
        if tag and tag.lower() not in seen and not _banned(tag) and len(out) < limit - 1:
            seen.add(tag.lower())
            out.append(tag)
    for tag in candidates:
        add(tag)
    for tag in fillers:
        if len(out) >= MIN_TAGS - 1:
            break
        add(tag)
    return [*out, CHANNEL_TAG]


def build(bucket: str, films: list, verified: dict | None = None, signals: dict | None = None,
          actors: list | None = None) -> dict:
    """{"instagram": [4-5 tags], "tiktok": [4-5 tags]} for one Short."""
    insta_cat, tok_cat = CATEGORY.get(bucket, (["#MovieFacts"], ["#MovieTok"]))
    film = tag_of(films[0]) if films else ""
    if not film and verified:
        film = tag_of((verified or {}).get("canonical_title", ""))
    people = _people(bucket, verified or {}, actors or [])
    trend = _trend((signals or {}).get("why", ""))
    instagram = _pack([film, *people[:1], insta_cat[0], trend, *insta_cat[1:]], FILLERS_INSTAGRAM, INSTAGRAM_MAX)
    tiktok = _pack([film, tok_cat[0], *people[:1], trend, *tok_cat[1:]], FILLERS_TIKTOK, TIKTOK_MAX)
    return {"instagram": instagram[:INSTAGRAM_MAX], "tiktok": tiktok[:TIKTOK_MAX]}


def from_analysis(analysis: dict) -> dict:
    """The stored hashtags of a rendered Short; for an older Short without them, built from what its analysis.json holds."""
    stored = analysis.get("social_hashtags")
    if isinstance(stored, dict) and stored.get("instagram") and stored.get("tiktok"):
        return {"instagram": [str(t) for t in stored["instagram"]], "tiktok": [str(t) for t in stored["tiktok"]]}
    movie = analysis.get("movie")
    if not isinstance(movie, dict):
        return {"instagram": [], "tiktok": []}
    return build(str(movie.get("bucket", "")), movie.get("films") or [], movie.get("verified") or {},
                 movie.get("signals") or {}, movie.get("actors") or [])
