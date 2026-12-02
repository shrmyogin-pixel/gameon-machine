"""How a movie Short frames 16:9 pictures and footage on 1080x1920: no bars, full bleed, the face (else the action) kept
in the upper middle, above the captions and the Shorts bottom bar. Also: plain title cards, and the CinemaSpark mark.

Only movie Shorts use this; gaming Shorts keep their square-over-blur framing.
"""
from __future__ import annotations

import logging
from pathlib import Path

log = logging.getLogger("clipper")

TARGET_Y = 0.40            # where the subject's centre goes: about y=800, above the captions (y=1180)
ZOOM = 1.06                # a little margin, so there is room to place the subject and to pan
DRIFT = 60                 # source pixels a clip pans over its cut
SAMPLES = (0.3, 1.2, 2.1, 3.0, 3.9)


def video_frames(path: Path, seconds: tuple = SAMPLES) -> list:
    import cv2
    cap = cv2.VideoCapture(str(path))
    try:
        out = []
        for second in seconds:
            cap.set(cv2.CAP_PROP_POS_MSEC, second * 1000)
            ok, img = cap.read()
            if ok:
                out.append(img)
        return out
    finally:
        cap.release()


def black_run(means: list, longest: int = 2) -> bool:
    """`longest` or more consecutive (nearly) black frames: a fade or a blank gap that would show on screen."""
    run = 0
    for mean in means:
        run = run + 1 if mean < 18 else 0
        if run >= longest:
            return True
    return False


def has_black_frames(path: Path, seconds: float = 4.2) -> bool:
    """Every frame of the part a cut can show is looked at, not samples."""
    import cv2
    cap = cv2.VideoCapture(str(path))
    try:
        fps = cap.get(cv2.CAP_PROP_FPS) or 30
        means = []
        while len(means) < int(seconds * fps):
            ok, img = cap.read()
            if not ok:
                break
            means.append(float(img[::8, ::8].mean()))
        return black_run(means)
    finally:
        cap.release()


def bars(frames: list) -> tuple[int, int, int, int] | None:
    """(x, y, w, h) of the picture inside letterbox / pillarbox bars; None when there are none worth removing."""
    import cv2
    import numpy as np
    if not frames:
        return None
    light = np.max(np.stack([cv2.cvtColor(f, cv2.COLOR_BGR2GRAY) for f in frames]), axis=0)
    rows = np.where(np.percentile(light, 97, axis=1) > 28)[0]
    cols = np.where(np.percentile(light, 97, axis=0) > 28)[0]
    if not len(rows) or not len(cols):
        return None
    height, width = light.shape
    x, y = int(cols[0]), int(rows[0])
    w, h = (int(cols[-1] - cols[0] + 1) // 2) * 2, (int(rows[-1] - rows[0] + 1) // 2) * 2
    if (w >= width * 0.99 and h >= height * 0.99) or w < width * 0.4 or h < height * 0.4:
        return None                                    # no bars, or a mostly dark scene that is not safe to crop
    return x, y, w, h


def _cascade():
    import cv2
    return cv2.CascadeClassifier(cv2.data.haarcascades + "haarcascade_frontalface_default.xml")


def opens_on_a_face(frames: list) -> bool:
    """A face in the clip's first moments: the strongest opening shot, and rarely a lettered trailer card."""
    import cv2
    finder = _cascade()
    for f in frames:
        gray = cv2.cvtColor(cv2.resize(f, (640, max(round(f.shape[0] * 640 / f.shape[1]), 2))), cv2.COLOR_BGR2GRAY)
        if len(finder.detectMultiScale(gray, scaleFactor=1.1, minNeighbors=6, minSize=(gray.shape[0] // 8,) * 2)):
            return True
    return False


def first_frames(path) -> list:
    """What a visual shows at the start: a clip's first moments, or the picture itself."""
    import cv2
    if Path(path).suffix.lower() == ".mp4":
        return video_frames(path, (0.1, 0.6, 1.2))
    img = cv2.imread(str(path))
    return [] if img is None else [img]


def is_monochrome(frame) -> bool:
    import cv2
    return float(cv2.cvtColor(frame, cv2.COLOR_BGR2HSV)[..., 1].mean()) < 12


def close_up(frames: list) -> bool:
    """A face so large that the lower-middle overlays would sit on it."""
    import cv2
    finder = _cascade()
    for f in frames:
        gray = cv2.cvtColor(cv2.resize(f, (640, max(round(f.shape[0] * 640 / f.shape[1]), 2))), cv2.COLOR_BGR2GRAY)
        size = gray.shape[0] * 2 // 5
        if len(finder.detectMultiScale(gray, scaleFactor=1.1, minNeighbors=4, minSize=(size, size))):
            return True
    return False


def calm_ending(paths: list, last: int = 2) -> list:
    """The same visuals with no close-up among the `last` ones (where the pill is) when others can take their place.
    The opening visual never moves."""
    out = list(paths)
    tail = range(max(len(out) - last, 1), len(out))
    close = {str(p) for p in out[1:] if close_up(first_frames(p))}
    for i in tail:
        if str(out[i]) not in close:
            continue
        for j in range(tail.start - 1, 0, -1):
            if str(out[j]) not in close:
                out[i], out[j] = out[j], out[i]
                break
    return out


def face_first(paths: list) -> list:
    """The same visuals with the first one that opens on a face moved to the front (clips are looked at first)."""
    for i, path in sorted(enumerate(paths), key=lambda p: Path(p[1]).suffix.lower() != ".mp4"):
        if opens_on_a_face(first_frames(path)):
            return [path, *paths[:i], *paths[i + 1:]]
    return list(paths)


FIT_MARGIN = 0.03          # a face this close (fraction of the width) to the crop's edge counts as cut
FACE_SHARE = 0.5           # faces must be found in at least this share of the frames to trust a full-bleed crop
WIDE_CENTRE_Y = 0.36       # "wide" layout: where the whole picture's centre sits (about y=690): a 16:9 band ends
                           # near y=1000, clear of the captions (y=1290, or y=1040 while the Follow pill shows)


def faces_in(frames: list, neighbours: int = 6) -> list[list[tuple[float, float]]]:
    """Per frame, every clear face as (left, right) fractions of the picture width."""
    import cv2
    finder, out = _cascade(), []
    for f in frames:
        scale = 640 / f.shape[1]
        g = cv2.cvtColor(cv2.resize(f, (640, max(round(f.shape[0] * scale), 2))), cv2.COLOR_BGR2GRAY)
        h, w = g.shape
        hits = finder.detectMultiScale(g, scaleFactor=1.1, minNeighbors=neighbours, minSize=(h // 9, h // 9))
        out.append([(x / w, (x + fw) / w) for x, y, fw, fh in hits])
    return out


def crop_share(width: int, height: int) -> float:
    """How much of the picture's width a full-bleed 9:16 crop keeps (1.0 = all of it)."""
    return min(1.0, height * 9 / 16 / ZOOM / max(width, 1))


def full_bleed_fits(frames: list, fx: float) -> bool:
    """A full-bleed crop is used only when it surely shows the people whole: faces are found in most frames and every
    one of them sits inside the crop. Masks, helmets, profiles, crowds, wide action and two-shots fail this, and are
    shown whole instead (layout "wide") - never half a character."""
    if not frames:
        return False
    h, w = frames[0].shape[:2]
    share = crop_share(w, h)
    if share >= 0.9:                                  # already about 9:16 (the zoom margin aside)
        return True
    per_frame = faces_in(frames)
    if sum(1 for faces in per_frame if faces) < max(1, FACE_SHARE * len(frames)):
        return False
    drift = DRIFT / 2 / max(w, 1)                     # the crop pans this far either way over a cut
    left = max(0.0, min(fx - share / 2, 1 - share))
    lo, hi = left + drift + FIT_MARGIN, left + share - drift - FIT_MARGIN
    return all(lo <= a and b <= hi for faces in per_frame for a, b in faces)


def focus(frames: list) -> tuple[float, float]:
    """(x, y) of the subject as fractions of the picture: the largest faces, else where the detail and movement are."""
    import cv2
    import numpy as np
    if not frames:
        return 0.5, TARGET_Y
    grays = []
    for f in frames:
        scale = 640 / f.shape[1]
        grays.append(cv2.cvtColor(cv2.resize(f, (640, max(round(f.shape[0] * scale), 2))), cv2.COLOR_BGR2GRAY))
    h, w = grays[0].shape
    finder, faces = _cascade(), []
    for g in grays:
        hits = finder.detectMultiScale(g, scaleFactor=1.1, minNeighbors=5, minSize=(h // 9, h // 9))
        if len(hits):
            x, y, fw, fh = max(hits, key=lambda r: r[2] * r[3])
            faces.append(((x + fw / 2) / w, (y + fh / 2) / h))
    if faces:
        return float(np.median([p[0] for p in faces])), float(np.median([p[1] for p in faces]))
    energy = sum(np.abs(cv2.Sobel(g, cv2.CV_32F, 1, 0)) for g in grays)
    for a, b in zip(grays, grays[1:]):
        energy = energy + 3 * cv2.absdiff(a, b).astype(np.float32)
    columns = energy.sum(axis=0)
    columns = np.maximum(columns - np.median(columns), 0)          # an evenly busy background says nothing
    if columns.sum() <= 0:
        return 0.5, TARGET_Y
    x = float((columns * np.arange(w)).sum() / columns.sum() / w)
    return x, 0.5


def is_title_card(frame) -> bool:
    """Text or a logo on a flat background (a studio card, "THIS SUMMER", a release date): not worth showing."""
    import cv2
    import numpy as np
    small = cv2.cvtColor(cv2.resize(frame, (160, 90), interpolation=cv2.INTER_AREA), cv2.COLOR_BGR2GRAY).astype(np.int16)
    flat = float((np.abs(small - np.median(small)) <= 10).mean())
    return flat >= 0.80


def mostly_title_card(frames: list) -> bool:
    return bool(frames) and sum(is_title_card(f) for f in frames) * 2 > len(frames)


def clip_filter(path: Path) -> str:
    """The ffmpeg filter that turns a clip into a full 1080x1920 frame around its subject, panning slowly."""
    frames = video_frames(path)
    box = bars(frames)
    if box:
        x, y, w, h = box
        frames = [f[y:y + h, x:x + w] for f in frames]
    fx, fy = focus(frames)
    trim = f"crop={box[2]}:{box[3]}:{box[0]}:{box[1]}," if box else ""
    if not full_bleed_fits(frames, fx):
        log.info("movie frame: %s shown whole (no sure full-bleed crop)", path.name)
        return trim + wide_filter(path)
    direction = 1 if sum(map(ord, path.name)) % 2 else -1
    return (f"{trim}crop=w='min(iw,ih*9/16)/{ZOOM}':h='ow*16/9'"
            f":x='clip({fx:.4f}*iw-ow/2+({direction})*(t/4-0.5)*{DRIFT},0,iw-ow)'"
            f":y='clip({fy:.4f}*ih-{TARGET_Y}*oh,0,ih-oh)',scale=1080:1920:flags=lanczos,setsar=1")


def wide_filter(path: Path) -> str:
    """The whole picture, full width, over a darkened blur of itself: nothing of anyone is cut off. The labels are
    unique per clip because every clip's chain shares one filter graph."""
    tag = "w" + "".join(c for c in path.stem if c.isalnum())[-12:] + str(sum(map(ord, str(path))) % 9973)
    return (f"split[{tag}a][{tag}b];"
            f"[{tag}a]scale=270:480:force_original_aspect_ratio=increase,crop=270:480,boxblur=10:2,"
            f"eq=brightness=-0.10,scale=1080:1920[{tag}g];"
            f"[{tag}b]scale=1080:-2:flags=lanczos[{tag}f];"
            f"[{tag}g][{tag}f]overlay=0:'min(max({WIDE_CENTRE_Y}*H-h/2,0),H-h)',setsar=1")


def wide_still(img):
    """A 1620x2880 canvas with the whole picture across its width over a darkened blur of it (see wide_filter)."""
    import cv2
    h, w = img.shape[:2]
    scale = max(1620 / w, 2880 / h)
    bg = cv2.resize(img, (round(w * scale), round(h * scale)), interpolation=cv2.INTER_AREA)
    bh, bw = bg.shape[:2]
    bg = bg[(bh - 2880) // 2:(bh - 2880) // 2 + 2880, (bw - 1620) // 2:(bw - 1620) // 2 + 1620]
    bg = cv2.convertScaleAbs(cv2.GaussianBlur(bg, (0, 0), 28), alpha=0.82)
    fh = min(round(h * 1620 / w), 2880)
    fg = cv2.resize(img, (1620, fh), interpolation=cv2.INTER_LANCZOS4)
    top = min(max(round(WIDE_CENTRE_Y * 2880 - fh / 2), 0), 2880 - fh)
    bg[top:top + fh, :] = fg
    return bg


def prep_still(src: Path, dst: Path) -> Path:
    """A picture made 1620x2880 (1.5x the frame, for a sharp zoom), bars removed: cut around its subject when the
    people surely fit (full_bleed_fits), otherwise shown whole over a blur of itself."""
    import cv2
    img = cv2.imread(str(src))
    if img is None or min(img.shape[:2]) < 100:
        from .render import RenderError
        raise RenderError(f"{src.name} is not a usable picture")
    box = bars([img])
    if box:
        x, y, w, h = box
        img = img[y:y + h, x:x + w]
    fx, fy = focus([img])
    if not full_bleed_fits([img], fx):
        cv2.imwrite(str(dst), wide_still(img), [cv2.IMWRITE_JPEG_QUALITY, 95])
        return dst
    h, w = img.shape[:2]
    scale = max(1620 / w, 2880 / h) * ZOOM
    img = cv2.resize(img, (round(w * scale), round(h * scale)), interpolation=cv2.INTER_LANCZOS4)
    h, w = img.shape[:2]
    x = min(max(round(fx * w - 810), 0), w - 1620)
    y = min(max(round(fy * h - TARGET_Y * 2880), 0), h - 2880)
    cv2.imwrite(str(dst), img[y:y + 2880, x:x + 1620], [cv2.IMWRITE_JPEG_QUALITY, 95])
    return dst


def still_motion(kind: int, frames: int) -> str:
    """Slow zoom in or out held on the subject (which prep_still already placed), with a very small drift."""
    p = f"(on/{max(frames, 1)})"
    zin, zout = f"z='1+0.10*{p}'", f"z='1+0.10*(1-{p})'"
    cx, cy = "(iw-iw/zoom)/2", f"(ih-ih/zoom)*{TARGET_Y}"
    moves = [f"{zin}:x='{cx}':y='{cy}'", f"{zout}:x='{cx}':y='{cy}'",
             f"{zin}:x='{cx}+(iw-iw/zoom)*0.2*({p}-0.5)':y='{cy}'",
             f"{zout}:x='{cx}-(iw-iw/zoom)*0.2*({p}-0.5)':y='{cy}'"]
    return moves[kind % len(moves)]


def channel_mark(path: Path, name: str = "CinemaSpark") -> Path:
    """A transparent text watermark for the movie channel, drawn once (replace the file with a real logo any time)."""
    if path.is_file():
        return path
    from PIL import Image, ImageDraw, ImageFont
    words = (name[:6], name[6:]) if name == "CinemaSpark" else (name,)
    font = ImageFont.truetype("impact.ttf", 120)
    sizes = [font.getbbox(w.upper(), stroke_width=7) for w in words]
    width = max(b[2] - b[0] for b in sizes) + 20
    img = Image.new("RGBA", (width, 140 * len(words) + 10), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    for i, word in enumerate(words):
        draw.text((10, 140 * i), word.upper(), font=font, stroke_width=7, stroke_fill=(16, 16, 16, 255),
                  fill=(255, 212, 0, 255) if i else (255, 255, 255, 255))
    path.parent.mkdir(parents=True, exist_ok=True)
    img.save(path)
    return path
