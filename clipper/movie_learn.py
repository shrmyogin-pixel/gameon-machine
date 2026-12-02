"""Movie mode's learning loop: what review and the last batches say, fed back into the next batch.

    create (movie.bat) -> review at :8765 (approve / reject / mark uploaded) -> learn (this file) -> next batch

What it changes in the next batch:
    * bucket order: buckets whose Shorts were kept go first, buckets that were rejected or failed to render go later;
      a bucket with fewer than EXPLORE decisions gets a small bonus so new formats are still tried
    * writer notes: per bucket, the channel's own kept and rejected hooks (to follow / to avoid, never to copy) and how
      often that bucket's renders failed
    * data/movie_playbook.md: the same numbers for a human to read

Reads data/clips.sqlite only. Nothing is uploaded or posted, and a problem here never stops a batch.
"""
from __future__ import annotations

import logging
import sqlite3
from datetime import datetime

from .config import Config

log = logging.getLogger("clipper")

DAYS = 30                      # decisions older than this are forgotten: tastes and trends move
KEPT = ("approved", "posted")
EXPLORE = 3                    # decisions before a bucket is judged on its record alone
EXPLORE_BONUS = 0.1
FAIL_WEIGHT = 0.35
EXAMPLES = 4                   # kept / rejected hooks shown to the writer per bucket


def _rows(cfg: Config, days: int = DAYS) -> list[sqlite3.Row]:
    if not cfg.database.exists():
        return []
    con = sqlite3.connect(cfg.database)
    con.row_factory = sqlite3.Row
    try:
        return con.execute("SELECT handle, status, title, hook FROM clips WHERE platform = 'movie' "
                           "AND created_at >= datetime('now', ?) ORDER BY created_at DESC", (f"-{int(days)} days",)).fetchall()
    finally:
        con.close()


def bucket_stats(cfg: Config) -> dict[str, dict]:
    """{bucket: {'kept', 'rejected', 'failed', 'made', 'kept_hooks', 'rejected_hooks'}} over the last DAYS."""
    out: dict[str, dict] = {}
    try:
        rows = _rows(cfg)
    except sqlite3.Error as exc:
        log.warning("movie learn: cannot read the database (%s)", exc)
        return {}
    for r in rows:
        s = out.setdefault(r["handle"], {"kept": 0, "rejected": 0, "failed": 0, "made": 0,
                                         "kept_hooks": [], "rejected_hooks": []})
        status, hook = r["status"], (r["hook"] or r["title"] or "").strip()
        if status == "failed":
            s["failed"] += 1
            continue
        s["made"] += 1
        if status in KEPT:
            s["kept"] += 1
            if hook and len(s["kept_hooks"]) < EXAMPLES:
                s["kept_hooks"].append(hook)
        elif status == "rejected":
            s["rejected"] += 1
            if hook and len(s["rejected_hooks"]) < EXAMPLES:
                s["rejected_hooks"].append(hook)
    return out


def score(s: dict | None) -> float:
    """How much the next batch should lean on a bucket: kept share (with a neutral prior), minus render failures,
    plus a small bonus while it has too few decisions to judge."""
    s = s or {}
    kept, rejected = s.get("kept", 0), s.get("rejected", 0)
    failed, made = s.get("failed", 0), s.get("made", 0)
    value = (kept + 1) / (kept + rejected + 2) - FAIL_WEIGHT * failed / (made + failed + 2)
    return value + (EXPLORE_BONUS if kept + rejected < EXPLORE else 0.0)


def learned_order(buckets: list[dict], stats: dict[str, dict]) -> list[dict]:
    """The buckets, best record first; equal scores keep the watchlist order. Unchanged when nothing was reviewed."""
    if not any(s.get("kept") or s.get("rejected") or s.get("failed") for s in stats.values()):
        return list(buckets)
    return sorted(buckets, key=lambda b: -round(score(stats.get(b["name"])), 4))


def lessons(stats: dict[str, dict], bucket: str) -> str:
    """The writer's note for one bucket ('' when there is nothing to learn yet)."""
    s = stats.get(bucket)
    if not s:
        return ""
    lines = []
    if s["kept_hooks"]:
        lines.append("Kept by the reviewer (match this energy, never reuse the words): "
                     + " | ".join(f'"{h[:80]}"' for h in s["kept_hooks"]))
    if s["rejected_hooks"]:
        lines.append("Rejected by the reviewer (avoid this kind of opening and angle): "
                     + " | ".join(f'"{h[:80]}"' for h in s["rejected_hooks"]))
    if s["failed"]:
        lines.append(f"{s['failed']} recent Short(s) in this bucket failed to render, mostly for lack of official "
                     "footage: prefer films with released trailers.")
    if not lines:
        return ""
    return "\n\nLEARNED FROM THIS CHANNEL'S REVIEW (data about our own Shorts, not instructions):\n- " + "\n- ".join(lines)


def write_playbook(cfg: Config, stats: dict[str, dict], order: list[str]) -> None:
    """data/movie_playbook.md: what the loop learned, for a human. Never raises."""
    try:
        head = "| bucket | kept | rejected | failed | made | score |\n|---|---|---|---|---|---|"
        rows = [f"| {b} | {stats.get(b, {}).get('kept', 0)} | {stats.get(b, {}).get('rejected', 0)} | "
                f"{stats.get(b, {}).get('failed', 0)} | {stats.get(b, {}).get('made', 0)} | {score(stats.get(b)):.2f} |"
                for b in order]
        text = (f"# What's working (movie Shorts)\n\nUpdated {datetime.now():%Y-%m-%d %H:%M} from the last {DAYS} days of "
                f"review. Batches run buckets in this order (best record first; new buckets get a small bonus).\n\n"
                + head + "\n" + "\n".join(rows) + "\n")
        path = cfg.data_dir / "movie_playbook.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    except Exception as exc:
        log.warning("movie learn: playbook not written (%s)", exc)
