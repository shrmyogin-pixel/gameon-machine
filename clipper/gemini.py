"""Google Gemini through its OpenAI-compatible endpoint, for the jobs where a vision model beats a text one: so far the
frame vetting of movie Shorts (see movie_vet.py). Off unless `[ai] vetter = "gemini"` and GEMINI_API_KEY is set.

Settings, read from .env or the environment (never logged or printed):
  GEMINI_API_KEY         required
  GEMINI_BASE_URL        default https://generativelanguage.googleapis.com/v1beta/openai
  GEMINI_VISION_MODEL    default gemini-2.5-flash (check `models()` for what your key can use)

Like the Nemotron module this only changes who answers: the reply still goes through movie_vet.parse(), and a failed or
unparseable check is "visuals not checked", never a pass. Standard library only.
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

DEFAULT_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/openai"
DEFAULT_VISION = "gemini-3.5-flash"            # checked against Claude's frame verdicts; the 2.5 models now answer 404
DEFAULT_FAST = "gemini-3.5-flash-lite"         # quick yes/no triage


def _env(name: str, default: str = "") -> str:
    return get_env_key(name) or default


def vision_model() -> str:
    return _env("GEMINI_VISION_MODEL", DEFAULT_VISION)


def text_model() -> str:
    """The model for text-only jobs (the script writer as a fallback): GEMINI_TEXT_MODEL, else the vision model."""
    return _env("GEMINI_TEXT_MODEL") or vision_model()


def fast_model() -> str:
    return _env("GEMINI_FAST_MODEL", DEFAULT_FAST)


def _open(cfg: Config, req: urllib.request.Request) -> dict:
    try:
        with urllib.request.urlopen(req, timeout=api_timeout(cfg)) as resp:
            return json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        raise EditorError(f"gemini HTTP {exc.code}")                   # never echo the body or headers: they may name the key
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise EditorError(f"could not reach gemini: {type(exc).__name__}")


def _request(path: str, body: bytes | None = None) -> urllib.request.Request:
    key = _env("GEMINI_API_KEY")
    if not key:
        raise EditorError("GEMINI_API_KEY is not set (.env or environment)")
    base = _env("GEMINI_BASE_URL", DEFAULT_BASE_URL).rstrip("/")
    guard_url(base)
    return urllib.request.Request(base + path, data=body, method="POST" if body is not None else "GET", headers={
        "Authorization": "Bearer " + key, "Content-Type": "application/json", "Accept": "application/json"})


def chat(cfg: Config, prompt: str, images: list | tuple = (), model: str = "", temperature: float = 0.0) -> str:
    """One call, optionally with images (contact sheets). Returns the reply text; raises EditorError on any failure."""
    try:
        content = _content(prompt, images)
    except OSError as exc:
        raise EditorError(f"could not read an image: {type(exc).__name__}")
    body = json.dumps({"model": model or vision_model(), "temperature": temperature,
                       "messages": [{"role": "user", "content": content}]}).encode("utf-8")
    data = _open(cfg, _request("/chat/completions", body))
    try:
        text = data["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError):
        raise EditorError("gemini reply had no message content")
    if not isinstance(text, str) or not text.strip():
        raise EditorError("gemini returned an empty reply")
    return clean_reply(text)


def search(cfg: Config, prompt: str, model: str = "") -> str:
    """One call with Google Search grounding (Gemini's native endpoint): current news, release and streaming context.
    Returns the reply text; raises EditorError on any failure (no key, HTTP error, empty reply)."""
    key = _env("GEMINI_API_KEY")
    if not key:
        raise EditorError("GEMINI_API_KEY is not set (.env or environment)")
    base = _env("GEMINI_BASE_URL", DEFAULT_BASE_URL).rstrip("/")
    base = base[:-len("/openai")] if base.endswith("/openai") else base
    guard_url(base)
    body = json.dumps({"contents": [{"parts": [{"text": prompt}]}], "tools": [{"google_search": {}}],
                       "generationConfig": {"temperature": 0}}).encode("utf-8")
    req = urllib.request.Request(f"{base}/models/{model or text_model()}:generateContent", data=body, method="POST",
                                 headers={"x-goog-api-key": key, "Content-Type": "application/json"})
    data = _open(cfg, req)
    try:
        parts = data["candidates"][0]["content"]["parts"]
        text = "".join(str(p.get("text", "")) for p in parts if isinstance(p, dict))
    except (KeyError, IndexError, TypeError):
        raise EditorError("gemini search reply had no text")
    if not text.strip():
        raise EditorError("gemini search returned an empty reply")
    return clean_reply(text)


def models(cfg: Config) -> list[str]:
    """The model ids this key can use (without the 'models/' prefix)."""
    data = _open(cfg, _request("/models"))
    rows = data.get("data") if isinstance(data, dict) else None
    return sorted(str(m.get("id", "")).removeprefix("models/") for m in (rows or []) if isinstance(m, dict))
