"""Model router: every AI job asks for a ROLE, and a chain of providers answers, so one model being down, overloaded or
retired never stops a Short.

Roles and their default chains (override in config.toml with `[llm] writer = ["claude", "nemotron"]`, etc.):
  writer  the movie script writer         claude -> nemotron (Nano, then Ultra) -> gemini -> openrouter (free only)
  vet     the frame / picture check       gemini -> claude -> openrouter (only providers that can look at pictures)
  screen  the cheap pre-screen of sources nemotron (Nano) -> gemini (flash-lite) -> openrouter
  research the story plan made before the writer (movie_brief.py)   gemini -> nemotron (Nano) -> openrouter -> claude

How it behaves:
  * ask() tries the providers in order and returns the first reply that `accept` likes. A provider that fails is put on
    a cooldown (a long one for a bad key or a retired model, a short one for overload or a timeout) and skipped until it
    ends, so a dead model costs one failed call, not one per source. If EVERY provider is cooling, they are all tried
    anyway, soonest-ready first: nothing is ever "unavailable".
  * A reply that `accept` rejects (no JSON object, say) moves on to the next provider with no cooldown; if none is
    accepted the first reply is returned, so the caller's own validation and retry note still apply.
  * ask_all() asks all providers at once and returns every reply (an ensemble, used by the picture check).
  * Whoever answers, the caller's strict checks still run on the reply (movie.validate, movie_vet.parse). The router never
    relaxes a rule; it only decides who is asked.
"""
from __future__ import annotations

import logging
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Callable

from .config import Config
from .editor import EditorError

log = logging.getLogger("clipper")

DEFAULT_CHAINS: dict[str, tuple[str, ...]] = {
    "writer": ("claude", "nemotron", "gemini", "openrouter"),
    "vet": ("gemini", "claude", "openrouter"),
    "screen": ("nemotron", "gemini", "openrouter"),
    "research": ("gemini", "nemotron", "openrouter", "claude"),     # the story plan before the writer: Claude only as a last resort
}
CAN_SEE = {"claude", "gemini", "openrouter"}        # providers that can judge pictures (openrouter: free vision models, if any)
LONG, SHORT, BRIEF = 1800.0, 120.0, 20.0            # cooldown seconds

_lock = threading.Lock()
_retry_at: dict[str, float] = {}                    # provider -> time.monotonic() when it may be tried again


# ------------------------------------------------------------------ providers
def _claude(cfg: Config, role: str, prompt_for: Callable[[str], str], folder: Path, images: list) -> str:
    from .editor import call_claude
    files = ", ".join(str(Path(p).resolve()) for p in images)
    return call_claude(cfg, prompt_for(files), folder)


def _nemotron(cfg: Config, role: str, prompt_for: Callable[[str], str], folder: Path, images: list) -> str:
    from . import nemotron
    text = prompt_for("")
    return nemotron.chat_nano(cfg, text) if role in ("screen", "research") else nemotron.call_nemotron_writer(cfg, text)


def _gemini(cfg: Config, role: str, prompt_for: Callable[[str], str], folder: Path, images: list) -> str:
    from . import gemini
    model = {"screen": gemini.fast_model(), "writer": gemini.text_model(), "research": gemini.text_model()}.get(role, "")
    return gemini.chat(cfg, prompt_for("the attached images"), images, model=model)


def _openrouter(cfg: Config, role: str, prompt_for: Callable[[str], str], folder: Path, images: list) -> str:
    """Last resort, FREE models only (see openrouter.py: ids not ending in ':free' are never sent)."""
    from . import openrouter
    return openrouter.chat(cfg, prompt_for("the attached images"), images)


PROVIDERS: dict[str, Callable] = {"claude": _claude, "nemotron": _nemotron, "gemini": _gemini,
                                  "openrouter": _openrouter}


# ------------------------------------------------------------------ health
def cooldown_for(message: str) -> float:
    """How long to leave a provider alone after this error: long for a bad key / retired model / missing setting,
    a couple of minutes for overload or a timeout, a moment for anything else."""
    m = message.lower()
    if re.search(r"http (401|403|404|410)\b", m) or "is not set" in m:
        return LONG
    if re.search(r"http (429|5\d\d)\b", m) or any(w in m for w in ("timed out", "timeout", "could not reach")):
        return SHORT
    return BRIEF


def mark_down(name: str, message: str) -> None:
    wait = cooldown_for(message)
    with _lock:
        _retry_at[name] = time.monotonic() + wait
    log.warning("llm: %s failed (%s); resting it for %d s", name, message[:100], wait)


def mark_up(name: str) -> None:
    with _lock:
        _retry_at.pop(name, None)


def resting() -> dict[str, int]:
    """{provider: seconds left on its cooldown}, for the doctor and the logs."""
    now = time.monotonic()
    with _lock:
        return {n: round(t - now) for n, t in _retry_at.items() if t > now}


def reset() -> None:
    """For tests: forget every cooldown."""
    with _lock:
        _retry_at.clear()


# ------------------------------------------------------------------ routing
def chain(cfg: Config, role: str) -> list[str]:
    custom = (cfg.raw.get("llm") or {}).get(role)
    names = custom if isinstance(custom, list) and custom else DEFAULT_CHAINS[role]
    return [n for n in names if n in PROVIDERS]


def _ordered(cfg: Config, role: str, pictures: bool) -> list[str]:
    names = [n for n in chain(cfg, role) if not pictures or n in CAN_SEE]
    now = time.monotonic()
    with _lock:
        ready = [n for n in names if _retry_at.get(n, 0.0) <= now]
        cooling = sorted((n for n in names if n not in ready), key=lambda n: _retry_at[n])
    return ready + cooling                                   # a resting provider is a last resort, never a refusal


def _as_prompt(prompt: str | Callable[[str], str]) -> Callable[[str], str]:
    return prompt if callable(prompt) else (lambda files: prompt)


def _prefer(names: list[str], first: str) -> list[str]:
    """`first` moved to the front when it is in the chain AND ready; a provider that is resting stays where it was."""
    with _lock:
        ready = _retry_at.get(first, 0.0) <= time.monotonic()
    return [first, *(n for n in names if n != first)] if first in names and ready else names


def ask(cfg: Config, role: str, prompt: str | Callable[[str], str], folder: Path, images: list | tuple = (),
        accept: Callable[[str], bool] | None = None, first: str = "") -> str:
    """The first usable reply from the role's chain. `prompt` is text, or a function of the picture-files text for
    prompts that name their images. Raises EditorError only when every provider failed."""
    names = _ordered(cfg, role, bool(images))
    if first:                                                 # a per-job preference (movie bucket "writer_provider")
        names = _prefer(names, first)
    if not names:
        raise EditorError(f"no model can do '{role}'")
    prompt_for, pics = _as_prompt(prompt), list(images)
    errors: list[str] = []
    first_error: EditorError | None = None
    first_reply: str | None = None
    for name in names:
        try:
            reply = PROVIDERS[name](cfg, role, prompt_for, folder, pics)
        except EditorError as exc:
            mark_down(name, str(exc))
            errors.append(f"{name}: {exc}")
            first_error = first_error or exc
            continue
        except Exception as exc:                              # a provider bug must not take the Short down with it
            mark_down(name, f"{type(exc).__name__}")
            errors.append(f"{name}: {type(exc).__name__}")
            first_error = first_error or EditorError(f"{name} failed: {type(exc).__name__}")
            continue
        if accept is None or accept(reply):
            mark_up(name)
            if errors:
                log.info("llm: %s answered for '%s' after: %s", name, role, "; ".join(errors)[:200])
            return reply
        errors.append(f"{name}: reply not usable")
        first_reply = first_reply if first_reply is not None else reply
    if first_reply is not None:
        return first_reply
    raise EditorError(f"{first_error} (every model failed for '{role}': {'; '.join(errors)[:300]})")


def ask_all(cfg: Config, role: str, prompt: str | Callable[[str], str], folder: Path, images: list | tuple = ()
            ) -> list[tuple[str, str]]:
    """Every provider in the role's chain asked at once -> [(provider, reply)] in chain order, failures left out.
    Raises EditorError when none answered."""
    names = _ordered(cfg, role, bool(images))
    if not names:
        raise EditorError(f"no model can do '{role}'")
    prompt_for, pics = _as_prompt(prompt), list(images)

    def one(name: str):
        try:
            return name, PROVIDERS[name](cfg, role, prompt_for, folder, pics), ""
        except EditorError as exc:
            return name, None, str(exc)
        except Exception as exc:
            return name, None, type(exc).__name__

    with ThreadPoolExecutor(max_workers=len(names)) as pool:
        results = list(pool.map(one, names))
    out, errors = [], []
    for name, reply, error in results:
        if reply is None:
            mark_down(name, error)
            errors.append(f"{name}: {error}")
        else:
            mark_up(name)
            out.append((name, reply))
    if not out:
        raise EditorError(f"every model failed for '{role}': {'; '.join(errors)[:300]}")
    return out
