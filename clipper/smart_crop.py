"""Subject-aware 16:9 -> 9:16 cropping for media-job cuts: a hybrid head / person / motion anchor with a clean centre fallback.

For every cut the source is sampled at several timestamps (not one frame). Each sample is read for a subject:

    1. a FACE (OpenCV Haar cascades: frontal, and profile both ways),
    2. else a PERSON / upper body (Haar upper-body, then OpenCV's HOG people detector),
    3. else MOTION (where the picture changed between neighbouring samples),
    4. else nothing: the crop stays centred, exactly the old behaviour.

Shot changes inside the sampled window are found (histogram + pixel difference) and the crop state is RESET at each one:
a new shot starts on its own subject, it never slides in from the previous shot. Inside a shot the horizontal crop position
follows the subject with a dead zone (small moves are ignored) and a maximum pan speed, so there is no jitter; every value is
clamped inside the frame. A full-height 9:16 crop of a landscape frame keeps all the headroom above the head by construction;
for a source narrower than 9:16 (the crop is then shorter than the frame) the vertical position keeps `headroom` x the face
height above the head.

Everything optional is optional: no OpenCV, no numpy frames, an ffmpeg hiccup, a detector error or a timeout all end in
`None` (use the plain centred crop). Nothing here can fail a job.

Switch: config.toml `[media_job] smart_crop = "auto" | "faces" | "motion" | "off"` (default auto); the environment variable
MEDIA_JOB_SMART_CROP overrides it. Tuning keys in the same table: smart_crop_samples_per_second, smart_crop_max_samples,
smart_crop_dead_zone, smart_crop_max_pan, smart_crop_headroom, smart_crop_shot_threshold, smart_crop_timeout.
"""
from __future__ import annotations

import logging
import os
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

log = logging.getLogger("clipper")

MODES = ("auto", "faces", "motion", "off")
SAMPLE_WIDTH = 480
DEFAULTS = {"smart_crop": "auto", "smart_crop_samples_per_second": 2.5, "smart_crop_max_samples": 10,
            "smart_crop_dead_zone": 0.10,      # of the crop width: a subject that moves less than this does not move the crop
            "smart_crop_max_pan": 0.35,        # crop widths per second at most
            "smart_crop_headroom": 0.5,        # face heights kept above the head (narrow sources only)
            "smart_crop_shot_threshold": 0.45, "smart_crop_timeout": 30.0}
_warned: set[str] = set()


def settings(cfg) -> dict:
    """The [media_job] table over the defaults, with the MEDIA_JOB_SMART_CROP override; unusable values fall back."""
    raw = {**DEFAULTS, **(cfg.raw.get("media_job", {}) if cfg is not None else {})}
    mode = str(os.environ.get("MEDIA_JOB_SMART_CROP") or raw["smart_crop"]).strip().lower()
    if mode not in MODES:
        if mode not in _warned:
            _warned.add(mode)
            log.warning("media-job: smart_crop = %r is not one of %s; using auto", mode, MODES)
        mode = "auto"
    out = {"mode": mode}
    for key, default in DEFAULTS.items():
        if key == "smart_crop":
            continue
        try:
            value = float(raw[key])
            out[key[len("smart_crop_"):]] = value if value > 0 else float(default)
        except (TypeError, ValueError):
            out[key[len("smart_crop_"):]] = float(default)
    return out


# ------------------------------------------------------------------ what a sample shows
@dataclass
class Anchor:
    kind: str            # 'face' | 'person' | 'motion'
    cx: float            # subject centre, 0..1 of the frame width
    top: float = 0.0     # top of the head / body, 0..1 of the frame height
    h: float = 0.0       # its height, 0..1 of the frame height


class Detectors:
    """OpenCV cascades and the HOG people detector, loaded once and only if OpenCV is installed."""
    _lock = threading.Lock()
    _loaded = False
    cv2 = None
    frontal = profile = upper = hog = None

    @classmethod
    def load(cls) -> bool:
        with cls._lock:
            if cls._loaded:
                return cls.cv2 is not None
            cls._loaded = True
            try:
                import cv2
                base = cv2.data.haarcascades
                cls.frontal = cv2.CascadeClassifier(base + "haarcascade_frontalface_default.xml")
                cls.profile = cv2.CascadeClassifier(base + "haarcascade_profileface.xml")
                cls.upper = cv2.CascadeClassifier(base + "haarcascade_upperbody.xml")
                cls.hog = cv2.HOGDescriptor()
                cls.hog.setSVMDetector(cv2.HOGDescriptor_getDefaultPeopleDetector())
                cls.cv2 = cv2
            except Exception as exc:
                log.info("media-job: smart crop: OpenCV detectors unavailable (%s); motion / centre only", type(exc).__name__)
                cls.cv2 = None
            return cls.cv2 is not None


def _largest(boxes) -> tuple | None:
    boxes = [tuple(int(v) for v in b) for b in boxes if len(b) == 4]
    return max(boxes, key=lambda b: b[2] * b[3]) if boxes else None


def find_face(gray) -> tuple | None:
    """Largest face (x, y, w, h) of a gray frame: frontal first, then profiles facing either way. None without OpenCV."""
    if not Detectors.load():
        return None
    sh, sw = gray.shape[:2]
    small = max(24, int(sh * 0.08))
    try:
        box = _largest(Detectors.frontal.detectMultiScale(gray, 1.1, 5, minSize=(small, small)))
        if box:
            return box
        box = _largest(Detectors.profile.detectMultiScale(gray, 1.1, 4, minSize=(small, small)))
        if box:
            return box
        flipped = Detectors.cv2.flip(gray, 1)
        box = _largest(Detectors.profile.detectMultiScale(flipped, 1.1, 4, minSize=(small, small)))
        return (sw - box[0] - box[2], box[1], box[2], box[3]) if box else None
    except Exception as exc:
        log.debug("media-job: smart crop face detector failed: %s", exc)
        return None


def find_person(gray) -> tuple | None:
    """Largest upper body / person (x, y, w, h) of a gray frame, or None."""
    if not Detectors.load():
        return None
    sh = gray.shape[0]
    try:
        box = _largest(Detectors.upper.detectMultiScale(gray, 1.1, 3, minSize=(int(sh * 0.2), int(sh * 0.2))))
        if box:
            return box
        rects, _weights = Detectors.hog.detectMultiScale(gray, winStride=(8, 8), padding=(8, 8), scale=1.05)
        return _largest(rects)
    except Exception as exc:
        log.debug("media-job: smart crop person detector failed: %s", exc)
        return None


def find_motion(gray, other) -> float | None:
    """x centre (0..1) of what changed between two gray frames, or None when nothing moved enough / the whole picture
    changed (a camera move or a flash is not a subject)."""
    import numpy as np
    diff = np.abs(gray.astype(np.int16) - other.astype(np.int16)).astype(np.uint8)
    if Detectors.load():
        diff = Detectors.cv2.GaussianBlur(diff, (9, 9), 0)
    active = diff > 18
    share = float(active.mean())
    if not 0.004 <= share <= 0.60:
        return None
    columns = (diff * active).sum(axis=0).astype(float)
    total = columns.sum()
    if total <= 0:
        return None
    return float((columns * (np.arange(len(columns)) + 0.5)).sum() / total / len(columns))


def read_sample(gray, neighbour, mode: str) -> Anchor | None:
    """The subject of one sample by the chain face -> person -> motion; `mode` limits the chain."""
    sh, sw = gray.shape[:2]
    if mode in ("auto", "faces"):
        face = find_face(gray)
        if face:
            return Anchor("face", (face[0] + face[2] / 2) / sw, face[1] / sh, face[3] / sh)
        if mode == "auto":
            person = find_person(gray)
            if person:
                return Anchor("person", (person[0] + person[2] / 2) / sw, person[1] / sh, person[3] / sh)
    if mode in ("auto", "motion") and neighbour is not None:
        cx = find_motion(gray, neighbour)
        if cx is not None:
            return Anchor("motion", cx)
    return None


# ------------------------------------------------------------------ shots, tracks, smoothing
def shot_changes(frames: list, threshold: float) -> list[int]:
    """Indexes i where a new shot starts between frame i-1 and i (colour histogram distance or a big pixel jump)."""
    import numpy as np
    cuts = []
    prev_hist = None
    for i, f in enumerate(frames):
        hist = np.bincount((f // 8).ravel(), minlength=32).astype(float)
        hist /= max(hist.sum(), 1.0)
        if prev_hist is not None:
            jump = float(np.abs(f.astype(np.int16) - frames[i - 1].astype(np.int16)).mean())
            if 0.5 * float(np.abs(hist - prev_hist).sum()) > threshold or jump > 55:
                cuts.append(i)
        prev_hist = hist
    return cuts


def crop_fraction(src_w: int, src_h: int) -> float:
    """Width of the 9:16 crop as a fraction of the frame width (1.0 when the frame is not wider than 9:16)."""
    return min(1.0, (src_h * 9 / 16) / src_w)


def target_x(anchor_cx: float, cwf: float) -> float:
    """Left edge (fraction of frame width) of a crop of width `cwf` centred on the subject, clamped inside the frame."""
    return min(max(anchor_cx - cwf / 2, 0.0), 1.0 - cwf)


def smooth_segment(times: list[float], targets: list[float | None], cwf: float, dead_zone: float, max_pan: float) -> list[tuple[float, float]]:
    """One shot's crop path [(t, x)], x = left edge as a fraction of the frame width. The path starts exactly on the first
    target (a clean reset, no slide-in); then it ignores moves inside the dead zone and never pans faster than max_pan
    crop widths per second. Missing targets take the nearest known one; none at all = centred."""
    centre = (1.0 - cwf) / 2
    known = [(t, x) for t, x in zip(times, targets) if x is not None]
    if not known:
        return [(times[0], centre)]
    filled = []
    for t in times:
        filled.append(min(known, key=lambda p: abs(p[0] - t))[1])
    cur = filled[0]
    path = [(times[0], cur)]
    for i in range(1, len(times)):
        dt = max(times[i] - times[i - 1], 1e-3)
        gap = filled[i] - cur
        if abs(gap) > dead_zone * cwf:
            aim = filled[i] - (dead_zone * cwf / 2) * (1 if gap > 0 else -1)      # stop at the dead zone's edge: no ping-pong
            step = aim - cur
            limit = max_pan * cwf * dt
            cur += max(-limit, min(limit, step))
        cur = min(max(cur, 0.0), 1.0 - cwf)
        path.append((times[i], cur))
    return path


def _num(x: float) -> str:
    return f"{x:.2f}".rstrip("0").rstrip(".")


def x_expression(paths: list[list[tuple[float, float]]], boundaries: list[float], src_w: int) -> str:
    """ffmpeg crop `x` (pixels) over the cut's time `t`: linear between a shot's points, a hard step at each shot boundary."""
    def segment(path: list[tuple[float, float]]) -> str:
        pts = [(t, round(x * src_w, 1)) for t, x in path]
        slim = [pts[0]] + [p for i, p in enumerate(pts[1:-1], 1) if not (p[1] == pts[i - 1][1] == pts[i + 1][1])] + ([pts[-1]] if len(pts) > 1 else [])
        if all(p[1] == slim[0][1] for p in slim):
            return _num(slim[0][1])
        expr = _num(slim[-1][1])
        for (t0, x0), (t1, x1) in reversed(list(zip(slim, slim[1:]))):
            expr = f"if(lt(t,{_num(t1)}),{_num(x0)}+({_num(x1 - x0)})*(t-{_num(t0)})/{_num(t1 - t0)},{expr})"
        return expr
    out = segment(paths[-1])
    for path, edge in reversed(list(zip(paths[:-1], boundaries))):
        out = f"if(lt(t,{_num(edge)}),{segment(path)},{out})"
    return out


# ------------------------------------------------------------------ plans
@dataclass
class CropPlan:
    method: str                                   # 'face' | 'person' | 'motion'
    vf: str                                       # the crop filter: a 9:16 window with a time-varying x
    detail: dict = field(default_factory=dict)


def window(src_w: int, src_h: int) -> tuple[int, int]:
    """(width, height) in pixels of the 9:16 window, even numbers, inside the frame."""
    if src_w * 16 >= src_h * 9:                   # landscape or square: full height
        cw, ch = int(src_h * 9 / 16) // 2 * 2, src_h // 2 * 2
    else:                                         # narrower than 9:16: full width
        cw, ch = src_w // 2 * 2, int(src_w * 16 / 9) // 2 * 2
    return max(cw, 2), max(ch, 2)


def headroom_y(anchors: list[Anchor], src_h: int, ch: int, headroom: float) -> int:
    """Top of a window `ch` high so the head keeps `headroom` face heights above it; centred without a face; clamped."""
    spare = src_h - ch
    if spare <= 0:
        return 0
    faces = sorted(a for a in ((a.top, a.h) for a in anchors if a.kind == "face"))
    if not faces:
        bodies = [a.top for a in anchors if a.kind == "person"]
        if bodies:                                  # no face read, but a body: keep its top in the window
            return int(min(max((min(bodies) - 0.05) * src_h, 0), spare))
        return spare // 2
    top, height = faces[len(faces) // 2]
    return int(min(max((top - headroom * height) * src_h, 0), spare))


def _extract(cfg, path: Path, start: float, dur: float, lb_crop: str | None, src_w: int, src_h: int, fps: float, count: int, timeout: float,
             rgb: bool = False):
    """Gray (or, with `rgb`, colour) sample frames of the cut (letterbox already cropped, scaled to SAMPLE_WIDTH wide) -> (frames, times)."""
    import numpy as np
    sw = SAMPLE_WIDTH
    sh = max(2, int(round(sw * src_h / src_w / 2)) * 2)
    exe = shutil.which(cfg.ffmpeg) or cfg.ffmpeg
    chain = ([f"crop={lb_crop}"] if lb_crop else []) + [f"fps={fps:.4f}", f"scale={sw}:{sh}:flags=area"]
    cmd = [exe, "-v", "error", "-ss", f"{start:.2f}", "-t", f"{dur:.2f}", "-i", str(path), "-an", "-vf", ",".join(chain),
           "-frames:v", str(count), "-f", "rawvideo", "-pix_fmt", "rgb24" if rgb else "gray", "-"]
    done = subprocess.run(cmd, capture_output=True, timeout=timeout)
    data = done.stdout
    shape = (sh, sw, 3) if rgb else (sh, sw)
    size = sw * sh * (3 if rgb else 1)
    n = len(data) // size
    if done.returncode != 0 or n == 0:
        return [], []
    frames = [np.frombuffer(data, np.uint8, size, i * size).reshape(shape).copy() for i in range(n)]
    return frames, [i / fps for i in range(n)]


def _plan(frames: list, times: list[float], src_w: int, src_h: int, s: dict, still: bool = False) -> CropPlan | None:
    mode = s["mode"]
    started = time.monotonic()
    anchors: list[Anchor | None] = []
    for i, f in enumerate(frames):
        if time.monotonic() - started > s["timeout"]:
            return None
        other = frames[i + 1] if i + 1 < len(frames) else (frames[i - 1] if i else None)
        anchors.append(read_sample(f, other, mode))
    real = [a for a in anchors if a]
    if not real:
        return None                                   # nothing found anywhere: the plain centred crop
    cuts = shot_changes(frames, s["shot_threshold"]) if len(frames) > 1 else []
    bounds = [0] + cuts + [len(frames)]
    cwf = crop_fraction(src_w, src_h)
    cw, ch = window(src_w, src_h)
    paths, edges = [], []
    for a, b in zip(bounds, bounds[1:]):
        seg = anchors[a:b]
        best = next((k for k in ("face", "person", "motion") if any(x and x.kind == k for x in seg)), None)
        targets = [target_x(x.cx, cwf) if x and x.kind == best else None for x in seg]    # one kind of subject per shot
        path = smooth_segment(times[a:b], targets, cwf, s["dead_zone"], s["max_pan"])
        if a:
            edges.append((times[a - 1] + times[a]) / 2)
            path[0] = (edges[-1], path[0][1])            # the new shot's crop is in place from the cut itself
        paths.append(path)
    x_px = x_expression(paths, edges, src_w)
    y = headroom_y(real, src_h, ch, s["headroom"])
    method = next(k for k in ("face", "person", "motion") if any(a.kind == k for a in real))
    vf = f"crop={cw}:{ch}:x='min(max({x_px},0),iw-ow)':y={y}"
    detail = {"samples": len(frames), "shots": len(paths), "kinds": sorted({a.kind for a in real})}
    heads = [a.top - s["headroom"] * a.h if a.kind == "face" else a.top - 0.05 for a in real if a.kind != "motion"]
    if heads:                                        # top of the headroom, as a fraction of the cropped window
        detail["safe_top"] = min(max((min(heads) * src_h - y) / ch, 0.0), 1.0)
    return CropPlan(method, vf, detail)


def plan_video_crop(cfg, path: Path, start: float, dur: float, src_w: int, src_h: int, lb_crop: str | None) -> CropPlan | None:
    """The crop filter for one trailer cut, or None for the plain centred crop. Never raises."""
    try:
        s = settings(cfg)
        if s["mode"] == "off" or src_w <= 0 or src_h <= 0:
            return None
        fps = min(s["samples_per_second"], s["max_samples"] / max(dur, 0.1))
        count = max(2, min(int(s["max_samples"]), int(dur * fps) + 1))
        frames, times = _extract(cfg, path, start, dur, lb_crop, src_w, src_h, fps, count, s["timeout"])
        if len(frames) < 1:
            return None
        return _plan(frames, times, src_w, src_h, s)
    except Exception as exc:
        log.info("media-job: smart crop skipped for %s (%s: %s)", Path(path).name, type(exc).__name__, str(exc)[:100])
        return None


_still_cache: dict = {}


def plan_still_crop(cfg, path: Path) -> CropPlan | None:
    """The crop filter for a still (one frame, one shot): a fixed x toward the subject. Cached per file. Never raises."""
    try:
        s = settings(cfg)
        if s["mode"] == "off":
            return None
        key = (str(path), Path(path).stat().st_mtime_ns, s["mode"])
        if key in _still_cache:
            return _still_cache[key]
        from PIL import Image
        import numpy as np
        with Image.open(path) as im:
            src_w, src_h = im.size
            small = im.convert("L").resize((SAMPLE_WIDTH, max(2, round(SAMPLE_WIDTH * src_h / src_w))))
        plan = _plan([np.asarray(small, dtype=np.uint8)], [0.0], src_w, src_h, {**s, "mode": "faces" if s["mode"] == "motion" else s["mode"]})
        _still_cache[key] = plan
        return plan
    except Exception as exc:
        log.info("media-job: smart crop skipped for %s (%s: %s)", Path(path).name, type(exc).__name__, str(exc)[:100])
        return None


# ------------------------------------------------------------------ studio logos, bumpers and title cards
def is_card(gray) -> bool:
    """True for a frame that is a card rather than picture: pure black or white, one flat colour, or a mark / text on a
    flat black background (a studio logo, a billing block, 'in theaters'). A dark film scene has texture in its shadows
    (noise, gradients), a card's background is flat, and that is what separates them."""
    import numpy as np
    mean, std = float(gray.mean()), float(gray.std())
    if mean < 14 or mean > 238 or std < 7:
        return True
    dark = gray[gray < 90]
    bright = float((gray > 190).mean())
    return (mean < 32 and float(np.median(gray)) < 14 and 0.003 <= bright <= 0.10
            and dark.size > 0 and float(dark.std()) < 5.0)


BANNER_ASPECT = 2.2          # wider than this leaves under a quarter of the picture in a 9:16 window


def still_problem(path: Path) -> str:
    """'banner' for a very wide image, 'card' for a logo / title card, '' for a usable picture. Never raises."""
    try:
        import numpy as np
        from PIL import Image
        with Image.open(path) as im:
            w, h = im.size
            if w / h > BANNER_ASPECT:
                return "banner"
            colour = im.convert("RGB").resize((SAMPLE_WIDTH, max(2, round(SAMPLE_WIDTH * h / w))))
        card = is_card(np.asarray(colour.convert("L"), dtype=np.uint8)) or is_red_card(np.asarray(colour, dtype=np.uint8))
        return "card" if card else ""
    except Exception:
        return ""


RED_LOOKAHEAD = 2.5          # the Marvel intro is a comic-page flip for this long before its red card forms


def is_red_card(rgb) -> bool:
    """True for a studio logo on flat dark red (the Marvel Studios intro, and its fade-out). Red-lit film shots are
    either much brighter or much more textured in their reds. `rgb` is height x width x 3; letterbox rows are ignored."""
    import numpy as np
    f = rgb.astype(np.int16)
    rows = np.flatnonzero(f.sum(2).mean(1) > 30)
    if len(rows) < 20:
        return False
    f = f[rows[0]:rows[-1] + 1]
    r, g, b = f[..., 0], f[..., 1], f[..., 2]
    red = (r > 40) & (r > 2.2 * g) & (r > 2.2 * b)
    if red.mean() < 0.60:
        return False
    mean, std = float(r[red].mean()), float(r[red].std())
    lettering = float((f.min(2) > 140).mean())
    return mean < 115 and std < 38 and (lettering >= 0.02 or std < 15)


def bumper_guard_on(cfg) -> bool:
    raw = os.environ.get("MEDIA_JOB_BUMPER_GUARD") or (cfg.raw.get("media_job", {}) if cfg is not None else {}).get("bumper_guard", True)
    return str(raw).strip().lower() not in ("0", "off", "false", "no")


def window_is_clean(cfg, path: Path, start: float, length: float, lb_crop: str | None, src_w: int, src_h: int) -> bool:
    """False when two of four frames spread over [start, start + length] are cards (see is_card), or when two frames from
    start to RED_LOOKAHEAD past the end are a red logo card (see is_red_card). A window that cannot be read counts as
    clean: the guard only ever moves a cut, it never stops one."""
    try:
        frames, _ = _extract(cfg, path, start, length, lb_crop, src_w, src_h, 4 / max(length, 0.5), 4, 20.0)
        if sum(is_card(f) for f in frames) >= 2:          # a single fade frame is normal; a card holds for a second or more
            return False
        span = length + RED_LOOKAHEAD
        colour, _ = _extract(cfg, path, start, span, lb_crop, src_w, src_h, 2.0, int(span * 2) + 1, 20.0, rgb=True)
        return sum(is_red_card(f) for f in colour) < 2
    except Exception as exc:
        log.info("media-job: bumper guard skipped for %s (%s)", Path(path).name, type(exc).__name__)
        return True
