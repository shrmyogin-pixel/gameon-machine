"""Optional script writer for movie mode: NVIDIA Nemotron through an OpenAI-compatible endpoint (NVIDIA NIM by default).

Switch: `[ai] writer = "nemotron"` in config.toml (default `"claude"`). It is only a different way to produce the reply
text for the SAME prompt `movie.build_prompt` builds, so everything after it is unchanged and still applies in full:
`movie.validate` (JSON shape, hook rules, word counts, profanity), `fact_problems` (source-only facts, scores, years),
the TMDB / Wikidata checks, the no-footage and repeat checks, and the credit line, which is built from the draft's real
sources and never from model text. Nothing here checks content or relaxes a rule.

Tiers: Nano answers first (fast, cheap, thinking off). Ultra with thinking on takes over when Nano's reply has no JSON
object in it, and for every retry after a rejected reply (the retry note says "Your previous reply was rejected").

Settings, read from .env or the environment (never logged or printed):
  LLM_API_KEY                required
  LLM_BASE_URL               default https://integrate.api.nvidia.com/v1 (or a local Ollama / vLLM URL)
  NEMOTRON_NANO_MODEL        default nvidia/nemotron-3-nano-30b-a3b
  NEMOTRON_ULTRA_MODEL       default nvidia/nemotron-3-ultra-550b-a55b

Only the prompt text is sent: public source articles and voice.md. No keys, paths or personal data are in it.
Standard library only, so there is no new dependency.
"""
from __future__ import annotations

import base64
import json
import logging
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from .config import Config, get_env_key
from .editor import EditorError

log = logging.getLogger("clipper")


def _env(name: str, default: str = "") -> str:
    """A setting from .env or the environment (the project's get_env_key). Never print or log what it returns."""
    return get_env_key(name) or default


def api_timeout(cfg: Config) -> int:
    """Seconds one API call may take: [llm] api_timeout (default 90), never above [ai] timeout_seconds. Short on purpose:
    a provider that hangs must hand over to the next one in the chain, not hold the Short for minutes."""
    return max(5, min(int(cfg.ai["timeout_seconds"]), int((cfg.raw.get("llm") or {}).get("api_timeout", 90))))


def guard_url(url: str) -> None:
    """In offline mode (CLIPPER_OFFLINE=1, set by tests/__init__.py) only reserved `.invalid` hosts may be called."""
    if os.environ.get("CLIPPER_OFFLINE") and not (urllib.parse.urlparse(url).hostname or "").endswith(".invalid"):
        raise EditorError("offline mode: refusing to call a real host")

DEFAULT_BASE_URL = "https://integrate.api.nvidia.com/v1"
DEFAULT_NANO = "nvidia/nemotron-3-nano-30b-a3b"
DEFAULT_ULTRA = "nvidia/nemotron-3-ultra-550b-a55b"
RETRY_MARKER = "previous reply was rejected"          # the note movie.write_draft appends after a rejected reply

_THINK = re.compile(r"<think>.*?</think>", re.S | re.I)
_FENCE_START = re.compile(r"^```(?:json)?\s*", re.I)
_FENCE_END = re.compile(r"\s*```$")


def clean_reply(text: str) -> str:
    """The reply without a reasoning block or code fences, so movie.validate sees only the JSON object."""
    out = _THINK.sub("", text or "")
    if "</think>" in out.lower():                      # an unopened block: keep what follows the last closing tag
        out = re.split(r"</think>", out, flags=re.I)[-1]
    out = _FENCE_START.sub("", out.strip())
    return _FENCE_END.sub("", out).strip()


def has_json_object(text: str) -> bool:
    start, end = text.find("{"), text.rfind("}")
    if not 0 <= start < end:
        return False
    try:
        return isinstance(json.loads(text[start:end + 1]), dict)
    except ValueError:
        return False


def _content(prompt: str, images: tuple | list):
    """The user message content: plain text, or text plus images as inline JPEG/PNG data URLs (vision models)."""
    if not images:
        return prompt
    parts: list = [{"type": "text", "text": prompt}]
    for path in images:
        p = Path(path)
        mime = "image/png" if p.suffix.lower() == ".png" else "image/jpeg"
        data = base64.b64encode(p.read_bytes()).decode("ascii")
        parts.append({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{data}"}})
    return parts


def _chat(cfg: Config, model: str, prompt: str, thinking: bool, temperature: float,
          images: tuple | list = ()) -> str:
    key = _env("LLM_API_KEY")
    if not key:
        raise EditorError("writer = \"nemotron\" but LLM_API_KEY is not set (.env or environment)")
    base = _env("LLM_BASE_URL", DEFAULT_BASE_URL).rstrip("/")
    guard_url(base)
    try:
        content = _content(prompt, images)
    except OSError as exc:
        raise EditorError(f"could not read an image: {type(exc).__name__}")
    body = json.dumps({
        "model": model,
        "messages": [{"role": "user", "content": content}],
        "temperature": temperature,
        "chat_template_kwargs": {"enable_thinking": thinking},
    }).encode("utf-8")
    req = urllib.request.Request(base + "/chat/completions", data=body, method="POST", headers={
        "Authorization": "Bearer " + key, "Content-Type": "application/json", "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=api_timeout(cfg)) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        raise EditorError(f"nemotron HTTP {exc.code}")                 # never echo the body or headers: they may name the key
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise EditorError(f"could not reach nemotron: {type(exc).__name__}")
    try:
        content = data["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError):
        raise EditorError("nemotron reply had no message content")
    if not isinstance(content, str) or not content.strip():
        raise EditorError("nemotron returned an empty reply")
    return clean_reply(content)


DEFAULT_VISION = "nvidia/nemotron-3.5-super-vl-120b-a12b"


def chat_nano(cfg: Config, prompt: str) -> str:
    """One quick Nano call (thinking off, temperature 0) for small yes/no style questions. Raises EditorError."""
    return _chat(cfg, _env("NEMOTRON_NANO_MODEL", DEFAULT_NANO), prompt, thinking=False, temperature=0.0)


def vision_model() -> str:
    """NEMOTRON_VISION_MODEL, else the NEMOTRON_OMNI_MODEL from .env, else the catalog's super-vl model."""
    return _env("NEMOTRON_VISION_MODEL") or _env("NEMOTRON_OMNI_MODEL") or DEFAULT_VISION


def chat_vision(cfg: Config, prompt: str, images: list, model: str = "") -> str:
    """One call with images attached (contact sheets). Thinking off. Raises EditorError on any failure."""
    return _chat(cfg, model or vision_model(), prompt, thinking=False, temperature=0.0, images=images)


def call_nemotron_writer(cfg: Config, prompt: str) -> str:
    """One writer call. Returns reply text for movie.validate; raises EditorError on any transport failure."""
    nano = _env("NEMOTRON_NANO_MODEL", DEFAULT_NANO)
    ultra = _env("NEMOTRON_ULTRA_MODEL", DEFAULT_ULTRA)
    if RETRY_MARKER not in prompt:
        try:
            reply = _chat(cfg, nano, prompt, thinking=False, temperature=0.3)
        except EditorError as exc:                      # a retired / unreachable Nano model must not cost the attempt
            log.warning("movie: nemotron nano failed (%s); escalating to ultra", exc)
        else:
            if has_json_object(reply):
                return reply
            log.info("movie: nemotron nano gave no JSON object; escalating to ultra")
    return _chat(cfg, ultra, prompt, thinking=True, temperature=0.2)
