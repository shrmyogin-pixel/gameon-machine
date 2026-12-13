"""CinemaSpark's ending: a silent animated Follow + Subscribe pill over the last seconds. Nothing about it is spoken,
so the narration can end on a lead-in that runs straight into the opening hook when the Short repeats.

The pill is drawn into the captions' ASS file (vector shapes, no extra input), so it renders the same on this PC and
on a RunPod Pod. Movie Shorts only: gaming Shorts never get a call-to-action.
"""
from __future__ import annotations

from .render import W, _ass_time

SHOW_SECONDS = 3.0                   # the pill is on screen for the final seconds
CAPTION_Y_ABOVE = 1040               # where captions go while the pill is up: clear of it
PILL_X, PILL_Y = W // 2, 1228        # the whole group stays inside y 1150-1350, clear of the right-hand buttons
PILL_W, PILL_H = 640, 118
HANDLE_Y = 1322
CLICK_AFTER, CLICK_TRAVEL = 1.0, 0.6
GOLD, WHITE, DARK = "&H0000D4FF&", "&H00FFFFFF&", "&H00141414&"      # ASS colours are BGR
BELL = ("m 30 0 b 34 0 36 3 36 6 b 48 9 52 20 52 32 b 52 44 56 48 60 52 l 0 52 b 4 48 8 44 8 32 "
        "b 8 20 12 9 24 6 b 24 3 26 0 30 0 m 22 56 l 38 56 b 36 66 24 66 22 56")
CURSOR = "m 0 0 l 0 54 l 13 42 l 22 62 l 32 58 l 23 39 l 40 38"


def starts_at(total: float) -> float:
    return round(max(total - SHOW_SECONDS, 0.0), 2)


def _pill_path(w: int, h: int) -> str:
    r = h // 2
    return (f"m {r} 0 l {w - r} 0 b {w} 0 {w} {h} {w - r} {h} l {r} {h} b 0 {h} 0 0 {r} 0")


def events(start: float, total: float, handle: str, font: str, pill_y: int = PILL_Y, handle_y: int = HANDLE_Y,
           label_text: str = "FOLLOW + SUBSCRIBE") -> list[str]:
    """ASS Dialogue lines: a gold pill pops in, a cursor clicks it, it turns white and the bell rings."""
    click = round(min(start + CLICK_AFTER, total - 0.5), 2)
    press = int((click - start) * 1000)
    out: list[str] = []

    def add(layer: int, a: float, b: float, tags: str, text: str) -> None:
        out.append(f"Dialogue: {layer},{_ass_time(a)},{_ass_time(b)},Cta,,0,0,0,,{{{tags}}}{text}")

    def shape(layer, a, b, x, y, colour, path, extra="", border=0):
        add(layer, a, b, f"\\an5\\pos({x},{y})\\bord{border}\\3c{DARK}\\shad0\\1c{colour}{extra}\\p1", path + "{\\p0}")

    pop = "\\fscx60\\fscy60\\t(0,160,\\fscx108\\fscy108)\\t(160,260,\\fscx100\\fscy100)"
    dip = f"\\t({press - 90},{press},\\fscx93\\fscy93)"
    bounce = "\\fscx93\\fscy93\\t(0,140,\\fscx106\\fscy106)\\t(140,240,\\fscx100\\fscy100)"
    pill = _pill_path(PILL_W, PILL_H)
    shape(4, start, click, PILL_X, pill_y, GOLD, pill, pop + dip, border=4)
    shape(4, click, total, PILL_X, pill_y, WHITE, pill, bounce, border=4)
    label = f"\\an5\\pos({PILL_X + 34},{pill_y})\\fn{font}\\fs46\\bord0\\shad0\\1c{DARK}"
    add(5, start, total, label + "\\fad(120,0)", label_text)
    bell_x = PILL_X - PILL_W // 2 + 62
    shape(5, start, click, bell_x, pill_y, DARK, BELL)
    ring = "".join(f"\\t({i * 90},{(i + 1) * 90},\\frz{angle})" for i, angle in enumerate((22, -20, 16, -12, 7, 0)))
    shape(5, click, total, bell_x, pill_y, DARK, BELL, ring)
    add(5, start, total, f"\\an5\\pos({PILL_X},{handle_y})\\fn{font}\\fs40\\bord4\\3c{DARK}\\shad0\\1c{WHITE}\\fad(120,0)",
        handle)
    arrive = int((click - start) * 1000)
    leave = max(arrive - int(CLICK_TRAVEL * 1000), 0)
    add(6, start, total, f"\\an7\\move({PILL_X + 300},{pill_y + 56},{PILL_X + 250},{pill_y + 14},{leave},{arrive})\\bord3\\3c{DARK}"
        f"\\shad0\\1c{WHITE}\\t({arrive - 80},{arrive},\\fscx82\\fscy82)\\t({arrive},{arrive + 120},\\fscx100\\fscy100)\\p1",
        CURSOR + "{\\p0}")
    return out
