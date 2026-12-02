"""Frame-level checks of a finished movie Short, on top of movie_batch.picture_problems (black / frozen middle, file contract)
and face_behind_pill: what a viewer would see wrong that a decode check never notices.

* GHOST   - two captions on screen at the same spot at once (read from the Short's own captions.ass, no pixels needed);
* DARK    - the opening frame, or a run of frames, is nearly black: nothing hooks;
* FACE    - a face sits under the hook title or a caption line (the layout promises nothing covers faces);
* LOGO    - an unchanging edge-heavy patch in a corner we do not use: a third-party watermark baked into the footage.

Off-topic pictures cannot be judged from pixels without a large model, which this 8 GB PC does not run: that stays with
movie_batch.screen() (source and title checks on each candidate) and the human look at the contact sheet.
Everything only warns, and never raises: a failed check is logged and skipped.
"""
from __future__ import annotations

import logging
import re
from pathlib import Path

from . import movie_frame
from .news_render import MOVIE_CAPTION_Y, MOVIE_HOOK_BOTTOM
from .render import GLUE_WORDS

log = logging.getLogger("clipper")

OVERLAP = 0.06                      # seconds two captions may share before it shows as a ghost
SAME_POS = 60                        # px: captions this close vertically sit on top of each other
SAMPLES = 14
DARK_MEAN = 18                      # mean brightness (0-255) below which a frame counts as black
CAPTION_BAND = 95                   # px above and below the caption line's centre
HOOK_BAND = 300                     # px the opening title reaches up from MOVIE_HOOK_BOTTOM
# Corners nothing of ours uses (our badge is top left, the source line bottom left, the pill in the middle). Left-over
# patches: x0, x1, y0, y1.
FREE_CORNERS = {"top right": (780, 1080, 90, 330), "bottom right": (780, 1080, 1480, 1760)}
GLUE_LINES_MAX = 2                  # captions ending on a filler word (the, of, with ...) tolerated per Short
STATIC_SHARE, STATIC_FRAMES = 0.01, 0.85    # a corner is a logo when 1 % of its pixels are an edge in 85 % of the frames


def _seconds(stamp: str) -> float:
    h, m, s = stamp.split(":")
    return int(h) * 3600 + int(m) * 60 + float(s)


def _lines_of(ass_text: str) -> list[str]:
    """The distinct caption lines in order (every word of a line has its own event showing the whole line)."""
    out: list[str] = []
    for line in ass_text.splitlines():
        parts = line.split(",", 9)
        if line.startswith("Dialogue:") and len(parts) == 10 and parts[3] == "Cap":
            text = re.sub(r"\{[^}]*\}", "", parts[9]).strip()
            if text and (not out or out[-1] != text):
                out.append(text)
    return out


def caption_problems(ass_text: str) -> list[str]:
    """Ghosted / doubled captions, a hook title that is still up when the first caption appears, and caption lines that end on a filler
    word (they read as cut off)."""
    rows = []
    for line in ass_text.splitlines():
        if not line.startswith("Dialogue:"):
            continue
        parts = line.split(",", 9)
        if len(parts) < 10:
            continue
        try:
            pos = re.search(r"\\pos\((-?\d+),(-?\d+)\)", parts[9])
            rows.append((parts[3], _seconds(parts[1]), _seconds(parts[2]), int(pos[2]) if pos else -1))
        except (ValueError, IndexError):
            continue
    caps = sorted((r for r in rows if r[0] == "Cap"), key=lambda r: r[1])
    notes = []
    for a, b in zip(caps, caps[1:]):
        if a[2] - b[1] > OVERLAP and abs(a[3] - b[3]) < SAME_POS:
            notes.append(f"two captions overlap at {b[1]:.1f}s (ghosted text)")
            break
    lines = _lines_of(ass_text)
    glue = [t for t in lines if re.sub(r"[^\w']", "", t.split()[-1]).lower() in GLUE_WORDS]
    if len(glue) > GLUE_LINES_MAX:
        notes.append(f"{len(glue)} captions end on a filler word (e.g. '{glue[0]}'): they read as cut off")
    hooks = [r for r in rows if r[0] == "Hook"]
    if hooks and caps and hooks[0][2] - caps[0][1] > OVERLAP:
        notes.append(f"the hook title is still on screen when the first caption starts at {caps[0][1]:.1f}s")
    return notes


def _under(face, top: int, bottom: int) -> bool:
    x, y, w, h = face
    return y + h * 0.15 < bottom and y + h * 0.85 > top


def frame_problems(clip: Path, total: float, hook_seconds: float = 3.0, cta_from: float | None = None) -> list[str]:
    """Sampled frames of the finished clip: dark opening / gaps, faces under text, corner logos."""
    import cv2
    import numpy as np
    moments = tuple(round(0.05 + (total - 0.3) * i / (SAMPLES - 1), 2) for i in range(SAMPLES))
    frames = movie_frame.video_frames(clip, moments)
    if len(frames) < SAMPLES // 2:
        return ["too few frames could be read to check the picture"]
    seen = list(zip(moments, frames))              # video_frames skips unreadable ones: times are only approximate then
    gray = [cv2.cvtColor(f, cv2.COLOR_BGR2GRAY) for f in frames]
    notes = []
    if float(gray[0].mean()) < DARK_MEAN:
        notes.append("the opening frame is nearly black: nothing hooks in the first moment")
    if movie_frame.black_run([float(g.mean()) for g in gray]):
        notes.append("two or more sampled frames in a row are nearly black (a dark gap)")
    finder = movie_frame._cascade()
    for (second, _), g in zip(seen, gray):
        if cta_from is not None and second >= cta_from:
            continue                                     # the pill's ending is face_behind_pill's job
        top, bottom = ((MOVIE_HOOK_BOTTOM - HOOK_BAND, MOVIE_HOOK_BOTTOM) if second < hook_seconds
                       else (MOVIE_CAPTION_Y - CAPTION_BAND, MOVIE_CAPTION_Y + CAPTION_BAND))
        if any(_under(f, top, bottom) for f in finder.detectMultiScale(g, 1.1, 7, minSize=(200, 200))):
            notes.append(f"a face sits under the {'hook title' if second < hook_seconds else 'caption'} near {second:.1f}s")
            break
    body = [g for (second, _), g in zip(seen, gray) if cta_from is None or second < cta_from]
    if len(body) >= 5:
        for name, (x0, x1, y0, y1) in FREE_CORNERS.items():
            edges = np.stack([cv2.dilate(cv2.Canny(g[y0:y1, x0:x1], 80, 160), np.ones((3, 3), np.uint8)) > 0 for g in body])
            static = float(((edges.mean(axis=0)) >= STATIC_FRAMES).mean())
            if static >= STATIC_SHARE:
                notes.append(f"a fixed overlay in the {name} corner looks like a third-party watermark ({static:.0%} static edges)")
    return notes


def problems(folder: Path, analysis: dict) -> list[str]:
    """All frame-level notes for a finished Short. Never raises."""
    out: list[str] = []
    try:
        ass = folder / "captions.ass"
        if ass.is_file():
            out += caption_problems(ass.read_text(encoding="utf-8", errors="replace"))
        clip = folder / "clip.mp4"
        render = analysis.get("render") or {}
        cta = (analysis.get("movie") or {}).get("cta") or {}
        if clip.is_file() and render.get("duration_s"):
            out += frame_problems(clip, float(render["duration_s"]), float(render.get("hook_seconds") or 3.0),
                                  float(cta["from"]) if cta.get("from") is not None else None)
    except Exception:
        log.exception("[%s] frame QA could not run (ignored)", folder.name)
    return out
