"""One declarative table of where a movie Short's assets and heavy work come from, in the order they are tried.

The idea (a catalog where every entry declares what it needs, instead of `if` chains scattered over the code) is taken
from the model catalogs of Open-Higgsfield-AI (MIT) and open-higgsfield; no code is copied. This module only *reports*:
each step still decides for itself and falls back on its own, so a missing key or a Pod that is off never stops a Short.
Nothing here touches the network; whether a RunPod worker is actually running is checked at the moment of use
(runpod_helper.worker_status).

Limits of this PC (8 GB RAM Core i5): nothing heavy runs locally beyond ffmpeg (QSV) and OpenCV's Haar cascade. GPU work
goes to RunPod (EU-RO-1, volume kvrb8z9iat at /workspace) or is skipped for a lighter local engine.
"""
from __future__ import annotations

from dataclasses import dataclass

from . import movie
from .config import Config, get_env_key


@dataclass(frozen=True)
class Route:
    name: str
    does: str
    needs: tuple = ()                 # .env keys that must be set
    setting: str = ""                 # [movie] setting that switches it on (must be truthy / equal `value`)
    value: str = ""
    fallback: str = ""                # what happens instead when it is off


ROUTES = (
    Route("cache", "pictures and clips already downloaded (data/image_cache, movie_work)"),
    Route("tmdb+wikidata", "film facts, release years and entity checks (Wikidata is CC0)", needs=("TMDB_API_KEY",),
          fallback="Wikipedia and trade articles only"),
    Route("web", "article pictures, web image search, free-licence photos"),
    Route("runpod-voice", "cloned voiceover on the Pod's GPU",
          needs=("RUNPOD_S3_ACCESS_KEY", "RUNPOD_S3_SECRET_KEY", "RUNPOD_VOLUME_ID", "RUNPOD_DATACENTER"),
          setting="voice_clone_command", fallback="edge-tts on this PC"),
    Route("runpod-render", "NVENC render on the Pod", needs=("RUNPOD_S3_ACCESS_KEY", "RUNPOD_S3_SECRET_KEY",
                                                              "RUNPOD_VOLUME_ID", "RUNPOD_DATACENTER"),
          setting="render_on", value="runpod", fallback="QSV render on this PC"),
)


def available(route: Route, settings: dict, have=get_env_key) -> bool:
    if any(not have(key) for key in route.needs):
        return False
    if route.setting:
        got = settings.get(route.setting)
        return bool(got) if not route.value else got == route.value
    return True


def plan(cfg: Config, have=get_env_key) -> list[dict]:
    """[{name, does, on, fallback}] in trying order."""
    settings = movie.settings(cfg)
    return [{"name": r.name, "does": r.does, "on": available(r, settings, have), "fallback": r.fallback} for r in ROUTES]


def summary(cfg: Config, have=get_env_key) -> str:
    return "; ".join(f"{r['name']} {'on' if r['on'] else 'off -> ' + (r['fallback'] or 'skipped')}" for r in plan(cfg, have))
