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
    direction = 1 if sum(map(ord, path.name)) % 2 else -1
    trim = f"crop={box[2]}:{box[3]}:{box[0]}:{box[1]}," if box else ""
    return (f"{trim}crop=w='min(iw,ih*9/16)/{ZOOM}':h='ow*16/9'"
            f":x='clip({fx:.4f}*iw-ow/2+({direction})*(t/4-0.5)*{DRIFT},0,iw-ow)'"
            f":y='clip({fy:.4f}*ih-{TARGET_Y}*oh,0,ih-oh)',scale=1080:1920:flags=lanczos,setsar=1")


def prep_still(src: Path, dst: Path) -> Path:
    """A picture cut to 1620x2880 (1.5x the frame, for a sharp zoom) around its subject, bars removed."""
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
