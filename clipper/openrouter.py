"""OpenRouter as the last-resort fallback model, restricted to FREE models only.

Settings, read from .env or the environment (never logged or printed):
  OPENROUTER_API_KEY      required
  OPENROUTER_MODELS       optional comma list of model ids to try in order; anything not ending in ":free" is dropped
  OPENROUTER_BASE_URL     default https://openrouter.ai/api/v1

Hard rule: a model id is only ever sent if it ends with ":free". There is no setting that turns that off, so this module
cannot spend credit. With no usable free model listed, the discovery call picks from the account's own ":free" models.
Same contract as the other clients: any failure is an EditorError carrying a status code only, and whoever answers, the
caller's strict checks (validate(), parse()) still run on the reply. Standard library only.
"""
from __future__ import annotations

import json
import logging
import urllib.error
import urllib.request

from .config import Config, get_env_key
from .editor import EditorError
from .nemotron import _content, api_timeout, clean_reply, guard_url

log = logging.getLogger("clipper")

DEFAULT_BASE_URL = "https://openrouter.ai/api/v1"
FREE = ":free"
PREFERRED = ("nvidia/nemotron-3-super-120b-a12b:free", "meta-llama/llama-3.3-70b-instruct:free",
             "google/gemma-3-27b-it:free", "openai/gpt-oss-120b:free")
MAX_TRIES = 4


def _env(name: str, default: str = "") -> str:
    return get_env_key(name) or default


def free_only(ids) -> list[str]:
    """The ids that are free models (end in ':free'), order kept, duplicates dropped."""
    out: list[str] = []
    for i in ids:
        i = str(i).strip()
        if i.endswith(FREE) and i != FREE and i not in out:
            out.append(i)
    return out


def _request(path: str, body: bytes | None = None) -> urllib.request.Request:
    key = _env("OPENROUTER_API_KEY")
    if not key:
        raise EditorError("OPENROUTER_API_KEY is not set (.env or environment)")
    base = _env("OPENROUTER_BASE_URL", DEFAULT_BASE_URL).rstrip("/")
    guard_url(base)
    return urllib.request.Request(base + path, data=body, method="POST" if body is not None else "GET", headers={
        "Authorization": "Bearer " + key, "Content-Type": "application/json", "Accept": "application/json"})


def _open(cfg: Config, req: urllib.request.Request) -> dict:
    try:
        with urllib.request.urlopen(req, timeout=api_timeout(cfg)) as resp:
            return json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        raise EditorError(f"openrouter HTTP {exc.code}")
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise EditorError(f"could not reach openrouter: {type(exc).__name__}")


def models(cfg: Config) -> list[str]:
    """Every free model id the account can see."""
    data = _open(cfg, _request("/models"))
    rows = data.get("data") if isinstance(data, dict) else None
    return free_only(m.get("id", "") for m in (rows or []) if isinstance(m, dict))


def candidates(cfg: Config) -> list[str]:
    configured = free_only(_env("OPENROUTER_MODELS").split(","))
    return (configured or list(PREFERRED))[:MAX_TRIES]


def _one(cfg: Config, model: str, prompt: str, images, temperature: float) -> str:
    if not model.endswith(FREE):                            # belt and braces: never send a paid model id
        raise EditorError("openrouter: refusing a model that is not free")
    try:
        content = _content(prompt, images)
    except OSError as exc:
        raise EditorError(f"could not read an image: {type(exc).__name__}")
    body = json.dumps({"model": model, "temperature": temperature,
                       "messages": [{"role": "user", "content": content}]}).encode("utf-8")
    data = _open(cfg, _request("/chat/completions", body))
    try:
        text = data["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError):
        raise EditorError("openrouter reply had no message content")
    if not isinstance(text, str) or not text.strip():
        raise EditorError("openrouter returned an empty reply")
    return clean_reply(text)


def chat(cfg: Config, prompt: str, images: list | tuple = (), temperature: float = 0.2) -> str:
    """Try the free models in order (a missing, busy or empty one moves on to the next). Raises EditorError when none
    answered; a missing key stops at once."""
    tried: list[str] = []
    ids = candidates(cfg)
    for n, model in enumerate(ids):
        try:
            return _one(cfg, model, prompt, images, temperature)
        except EditorError as exc:
            if "is not set" in str(exc):
                raise
            tried.append(f"{model.split('/')[-1]}: {exc}")
            if n == 0 and "HTTP 404" in str(exc):           # the stock list is stale: ask the account what is free now
                try:
                    found = [m for m in models(cfg) if m not in ids][:MAX_TRIES]
                except EditorError:
                    found = []
                ids = ids + found
    raise EditorError("openrouter: no free model answered (" + "; ".join(tried)[:200] + ")")
