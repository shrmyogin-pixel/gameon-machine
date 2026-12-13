"""Review server for media-job folders: `python -m clipper media-review` (http://127.0.0.1:8766/, localhost only).

The Game On Review dashboard (review.py) for `media_jobs/<slug>/`: one card per job with both videos, the editable
Title / Description / Tags, the locked "Sources & Credits:" line, Copy rows for the YouTube, Instagram and TikTok
hashtags, and the same actions with the same rules (db.ACTIONS): Save edits, Open Folder, Approve, Reject, Mark
Uploaded, Undo. Edits are saved to the job's upload_pack.json and description.txt (media_job.save_edit).

Reject and Mark Uploaded delete the job's generated files at once, as the dashboard deletes a clip's folder: the videos,
the downloaded trailers and stills (assets/), the metadata files and the work folder. job.json and script.txt (the job's
definition) and status.json (the decision) are kept, so the job can be rendered again. Nothing is ever uploaded.

Safety is the dashboard's: bound to 127.0.0.1, Host and Origin checked, POST bodies must be JSON and under 64 KB, and the
browser only names a job by its slug (never a path); a slug must be an existing job folder directly inside the root.
"""
from __future__ import annotations

import json
import logging
import mimetypes
import re
import shutil
import threading
import time
import webbrowser
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from . import db, media_job
from .db import CREDIT_PREFIX

log = logging.getLogger("clipper")

HOST = "127.0.0.1"
DEFAULT_PORT = 8766
PAGE = Path(__file__).with_name("media_review_page.html")
MAX_BODY = 64 * 1024
CHUNK = 256 * 1024
VIDEOS = tuple(media_job.EXPORT_NAMES)                                   # reels_clean.mp4, shorts_yt.mp4
STATUS_FILE = "status.json"
SLUG = re.compile(r"[a-z0-9][a-z0-9-]{0,80}")
# what Reject / Mark Uploaded delete; job.json, script.txt and status.json stay
GENERATED = (*VIDEOS, "description.txt", "upload_pack.json", "plan.json", "assets", "_work", "index.html")
STATUS_LABEL = {"rendered": "To Review", "approved": "Approved", "rejected": "Rejected", "posted": "Uploaded",
                "unrendered": "Not rendered"}
ACTIVE = ("rendered", "approved")


# ------------------------------------------------------------------ job folders and their status
def job_dirs(root: Path) -> list[Path]:
    try:
        return sorted(p for p in root.iterdir() if p.is_dir() and SLUG.fullmatch(p.name) and (p / "job.json").is_file())
    except OSError:
        return []


ACTIVITY_FILES = (*VIDEOS, "plan.json", "upload_pack.json", "status.json", "job.json")


def last_activity(folder: Path) -> float:
    """When a job was last rendered, edited or decided (newest mtime of its videos / metadata / status / job.json)."""
    best = 0.0
    for name in ACTIVITY_FILES:
        try:
            best = max(best, (folder / name).stat().st_mtime)
        except OSError:
            pass
    return best


def newest_first(folders: list[Path]) -> list[Path]:
    """The review order: the most recently worked-on job first, ties by name."""
    return sorted(sorted(folders, key=lambda p: p.name), key=last_activity, reverse=True)


def find_job(root: Path, slug: str) -> Path | None:
    """The job folder a slug from the browser names, or None. Only a real job folder directly inside the root counts."""
    if not SLUG.fullmatch(slug or ""):
        return None
    folder = root / slug
    return folder if folder.is_dir() and (folder / "job.json").is_file() and folder.resolve().parent == root.resolve() else None


def read_status(folder: Path) -> dict:
    try:
        data = json.loads((folder / STATUS_FILE).read_text(encoding="utf-8"))
        if isinstance(data, dict) and data.get("status") in STATUS_LABEL:
            return data
    except (OSError, ValueError):
        pass
    rendered = all((folder / n).is_file() for n in VIDEOS) and (folder / "upload_pack.json").is_file()
    return {"status": "rendered" if rendered else "unrendered"}


def write_status(folder: Path, data: dict) -> None:
    (folder / STATUS_FILE).write_text(json.dumps(data, indent=1), encoding="utf-8")


def now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def review_action(folder: Path, action: str) -> dict:
    """The dashboard's rules (db.ACTIONS): which status each action leads to and may start from."""
    if action not in db.ACTIONS:
        raise db.ReviewError(f"unknown action '{action}'")
    new, allowed = db.ACTIONS[action]
    cur = read_status(folder)
    if cur["status"] not in allowed:
        raise db.ReviewError(f"cannot {action} a job that is '{cur['status']}'", 409)
    if cur.get("files_deleted_at") and new in ("approved", "rendered"):
        raise db.ReviewError("this job's files were deleted when it was rejected / uploaded; render it again", 409)
    data = {**cur, "status": new, "reviewed_at": now()}
    if new == "posted":
        data["posted_at"] = now()
    if new == "rendered":
        data.pop("posted_at", None)
    write_status(folder, data)
    return data


def _remove(path: Path) -> bool:
    """Delete a file or folder; a locked one (a player still has it open) is retried a few times. True when it is gone."""
    for attempt in range(6):
        try:
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path)
            else:
                path.unlink(missing_ok=True)
            return True
        except OSError:
            time.sleep(0.4 * (attempt + 1))
    return not path.exists()


def discard(folder: Path, reason: str) -> dict:
    """Delete the generated files of a rejected / uploaded job -> {'deleted': bool, 'left': [names]}. Only the names in
    GENERATED directly inside the job folder are touched."""
    left = [name for name in GENERATED if (folder / name).exists() and not _remove(folder / name)]
    out = {"deleted": not left, "left": left}
    if not left:
        write_status(folder, {**read_status(folder), "files_deleted_at": now()})
        log.info("[%s] media review: %s: files deleted", folder.name, reason)
    else:
        log.error("[%s] media review: could not delete %s yet (a file is in use); retry after closing the players",
                  folder.name, left)
    return out


# ------------------------------------------------------------------ what the browser gets
def job_view(folder: Path) -> dict:
    st = read_status(folder)
    deleted = bool(st.get("files_deleted_at"))
    try:
        job = media_job.load_job(folder)
    except media_job.JobError:
        job = {"slug": folder.name, "badge": "", "sources": []}
    pack: dict = {}
    if not deleted:
        try:
            pack = media_job.load_pack(folder)
        except media_job.JobError:
            pack = {}
    plan = {}
    try:
        plan = json.loads((folder / "plan.json").read_text(encoding="utf-8")) if not deleted else {}
    except (OSError, ValueError):
        pass
    videos = {n: (f"/media/{folder.name}/{n}" if (folder / n).is_file() else None) for n in VIDEOS}
    local = None
    if not deleted:
        local = next((str(folder / n) for n in VIDEOS if (folder / n).is_file()), str(folder))
    return {
        "slug": folder.name, "badge": plan.get("badge") or job.get("badge", ""), "status": st["status"],
        "status_label": STATUS_LABEL.get(st["status"], st["status"]), "files_deleted": deleted,
        "can_review": st["status"] in db.REVIEW_STATUSES,
        "title": pack.get("title") or job.get("title", ""),
        "description_body": pack.get("description_body", ""), "credit": pack.get("credit_line", ""),
        "tags": pack.get("tags", []), "hashtags_youtube": pack.get("hashtags", []),
        "hashtags_instagram": pack.get("instagram_hashtags", []), "hashtags_tiktok": pack.get("tiktok_hashtags", []),
        "bucket": pack.get("bucket", job.get("bucket", "")), "films": pack.get("films", job.get("films", [])),
        "seconds": plan.get("duration"), "voice": plan.get("voice", ""), "music": (plan.get("music") or {}).get("title", ""),
        "cuts": len(plan.get("cuts", [])), "videos": videos, "local_path": local,
        "video_labels": VIDEOS, "reviewed_at": st.get("reviewed_at", ""),
    }


def counts(root: Path) -> dict:
    out: dict[str, int] = {}
    for folder in job_dirs(root):
        s = read_status(folder)["status"]
        out[s] = out.get(s, 0) + 1
    return out


class Handler(BaseHTTPRequestHandler):
    server_version = "media-review"
    protocol_version = "HTTP/1.1"

    @property
    def root(self) -> Path:
        return self.server.root

    def log_message(self, fmt, *args):
        log.debug("media review http: " + fmt, *args)

    # ---------------------------------------------------------------- helpers
    def _send(self, status: int, body: bytes, ctype: str, extra: dict | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'self'; style-src 'self' 'unsafe-inline'; "
                         "script-src 'self' 'unsafe-inline'; media-src 'self'; img-src 'self' data:; frame-ancestors 'none'")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, status: int, data, close: bool = False) -> None:
        self._send(status, json.dumps(data, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8",
                   {"Connection": "close"} if close else None)

    def _error(self, status: int, message: str) -> None:
        self.close_connection = True
        self._json(status, {"error": message}, close=True)

    def _host_ok(self) -> bool:
        return (self.headers.get("Host") or "").lower() in self.server.allowed_hosts

    def _origin_ok(self) -> bool:
        origin = self.headers.get("Origin")
        return origin is None or origin.lower() in {f"http://{h}" for h in self.server.allowed_hosts}

    # ---------------------------------------------------------------- GET
    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        try:
            if not self._host_ok():
                return self._error(HTTPStatus.FORBIDDEN, "bad Host header")
            url = urlsplit(self.path)
            if url.path == "/":
                return self._send(200, PAGE.read_bytes(), "text/html; charset=utf-8")
            if url.path == "/api/jobs":
                return self._list(parse_qs(url.query))
            m = re.fullmatch(r"/media/([a-z0-9-]+)/([a-z0-9_.]+)", url.path)
            if m:
                return self._media(m.group(1), m.group(2))
            self._error(404, "not found")
        except (ConnectionError, TimeoutError):
            pass
        except Exception:
            log.exception("media review GET %s failed", self.path)
            self._error(500, "internal error (see data/logs/clipper.log)")

    def _list(self, q: dict) -> None:
        want = (q.get("status") or ["active"])[0].strip() or "active"
        jobs = []
        for folder in newest_first(job_dirs(self.root)):
            view = job_view(folder)
            if want == "all" or view["status"] == want or (want == "active" and view["status"] in ACTIVE):
                jobs.append(view)
        self._json(200, {"jobs": jobs, "counts": counts(self.root)})

    def _media(self, slug: str, name: str) -> None:
        folder = find_job(self.root, slug)
        if folder is None or name not in VIDEOS or not (folder / name).is_file():
            return self._error(404, "not found")
        path = folder / name
        size = path.stat().st_size
        start, end, status = 0, size - 1, 200
        rng = re.fullmatch(r"bytes=(\d*)-(\d*)", self.headers.get("Range") or "")
        if rng and (rng[1] or rng[2]):
            start = int(rng[1]) if rng[1] else max(size - int(rng[2]), 0)
            end = min(int(rng[2]), size - 1) if rng[1] and rng[2] else size - 1
            if start > end or start >= size:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            status = 206
        self.send_response(status)
        self.send_header("Content-Type", mimetypes.guess_type(name)[0] or "video/mp4")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if self.command == "HEAD":
            return
        with path.open("rb") as f:
            f.seek(start)
            left = end - start + 1
            while left > 0:
                chunk = f.read(min(CHUNK, left))
                if not chunk:
                    break
                self.wfile.write(chunk)
                left -= len(chunk)

    # ---------------------------------------------------------------- POST
    def _open(self, folder: Path) -> None:
        st = read_status(folder)
        if st.get("files_deleted_at"):
            return self._error(404, "this job's files are gone (rejected or uploaded jobs are deleted)")
        target = next((folder / n for n in VIDEOS if (folder / n).is_file()), folder)
        from .review import open_in_explorer
        try:
            open_in_explorer(target)
        except OSError as exc:
            return self._error(500, str(exc))
        log.info("[%s] media review: opened in Explorer: %s", folder.name, target)
        self._json(200, {"opened": str(target)})

    def do_POST(self):
        try:
            if not self._host_ok() or not self._origin_ok():
                return self._error(HTTPStatus.FORBIDDEN, "request not allowed")
            if (self.headers.get("Content-Type") or "").split(";")[0].strip().lower() != "application/json":
                return self._error(415, "send application/json")
            m = re.fullmatch(r"/api/jobs/([a-z0-9-]+)/(status|edit|open)", urlsplit(self.path).path)
            if not m:
                return self._error(404, "not found")
            length = int(self.headers.get("Content-Length") or 0)
            if length > MAX_BODY:
                return self._error(413, "request too large")
            try:
                body = json.loads(self.rfile.read(length) or b"{}")
                if not isinstance(body, dict):
                    raise ValueError
            except ValueError:
                return self._error(400, "body must be a JSON object")
            folder = find_job(self.root, m.group(1))
            if folder is None:
                return self._error(404, "not found")
            try:
                if m.group(2) == "open":
                    return self._open(folder)
                if m.group(2) == "status":
                    action = str(body.get("action", ""))
                    st = review_action(folder, action)
                    log.info("[%s] media review: %s -> %s", folder.name, action, st["status"])
                    out = {}
                    if st["status"] in ("rejected", "posted"):          # reject / mark uploaded: the files go now
                        out = discard(folder, "rejected" if st["status"] == "rejected" else "uploaded")
                    return self._json(200, {"job": job_view(folder), "counts": counts(self.root), **out})
                if read_status(folder).get("files_deleted_at"):
                    raise db.ReviewError("this job's files were deleted; there is nothing to edit", 409)
                try:
                    media_job.save_edit(folder, body.get("title", ""), body.get("description", ""), body.get("tags", []))
                except media_job.EditError as exc:
                    raise db.ReviewError(str(exc))
                except media_job.JobError as exc:
                    raise db.ReviewError(str(exc), 409)
            except db.ReviewError as exc:
                return self._error(exc.http, str(exc))
            self._json(200, {"job": job_view(folder), "counts": counts(self.root)})
        except (ConnectionError, TimeoutError):
            pass
        except Exception:
            log.exception("media review POST %s failed", self.path)
            self._error(500, "internal error (see data/logs/clipper.log)")


def make_server(root: Path, port: int = DEFAULT_PORT) -> ThreadingHTTPServer:
    """Create (not start) the server, bound to localhost only. port=0 picks a free port (tests)."""
    server = ThreadingHTTPServer((HOST, port), Handler)
    server.daemon_threads = True
    real = server.server_address[1]
    server.root = Path(root).resolve()
    server.allowed_hosts = {f"{HOST}:{real}", f"localhost:{real}"}
    return server


def run_review(root: Path, port: int = DEFAULT_PORT, open_browser: bool = True) -> int:
    root = Path(root)
    if not root.is_dir():
        print(f"{root} is not a folder")
        return 1
    try:
        server = make_server(root, port)
    except OSError as exc:
        print(f"Cannot start the media review on {HOST}:{port}: {exc}")
        print("Is it already running? Try another port with --port.")
        return 1
    url = f"http://{HOST}:{server.server_address[1]}/"
    print(f"Media review: {url}   ({len(job_dirs(root))} job folder(s) in {root}; localhost only; Ctrl+C to stop)")
    if open_browser:
        threading.Timer(0.5, webbrowser.open, args=(url,)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
    finally:
        server.server_close()
    return 0
