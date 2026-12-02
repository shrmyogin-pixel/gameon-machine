"""Beat pacing of a movie Short: does the cut list, the narration and the ending form one clean loop?

A pure check on numbers the batch already has (word timestamps, cut lengths, the pill's start). It only warns, like
qa.py: the review page shows the notes and a human decides. Rules, in the order a viewer meets them:

* HOOK    - the voice starts at once (the first frame already speaks) and the first cut is not a long hold;
* BEATS   - every cut is a visible change, none lingers (a new visual at least every ~4 s), none flashes by;
* ALIGN   - most cuts land where a spoken phrase ends, so picture and narration change together;
* OUTRO   - no spoken goodbye: the last words are story, and the follow pill is silent and in the final seconds;
* LOOP    - the voice ends within a hair of the last frame, so the end runs straight back into the opening.
"""
from __future__ import annotations

import re

FIRST_WORD_BY = 0.6          # seconds: the first spoken word starts by here
FIRST_CUT_MAX = 4.0          # the opening shot may not hold longer than this
CUT_SHORTEST, CUT_LONGEST = 1.0, 4.6
ALIGN_WITHIN, ALIGN_SHARE = 0.35, 0.5       # a cut is "aligned" when a phrase ends within 0.35 s; half of them should be
LOOP_GAP = 0.25              # silence allowed between the last word and the last frame
OUTRO = re.compile(r"\b(subscribe|follow|like (?:and|the)|comment below|thanks? for watching|see you|"
                   r"until next time|next time|bye|that'?s (?:it|all)|stay tuned|hit the bell)\b", re.I)
PHRASE_END = (".", "?", "!", ",", ":", ";")


def _end(word) -> str:
    return str(word[2]).rstrip("\"')")[-1:]


def check_beats(words: list, cut_seconds: list, total: float, cta_from: float | None = None) -> list[str]:
    """Pacing notes for one Short ([] = clean). `words` are (start, end, text); `cut_seconds` the length of each cut."""
    notes: list[str] = []
    if not words or not cut_seconds:
        return ["no narration timing or cut list to check the pacing against"]
    first, last = float(words[0][0]), float(words[-1][1])
    if first > FIRST_WORD_BY:
        notes.append(f"the voice starts at {first:.2f}s: the opening needs a hook from the first frame")
    if cut_seconds[0] > FIRST_CUT_MAX:
        notes.append(f"the opening shot holds {cut_seconds[0]:.1f}s: cut by {FIRST_CUT_MAX:g}s")
    long_cuts = [i + 1 for i, s in enumerate(cut_seconds) if s > CUT_LONGEST]
    short_cuts = [i + 1 for i, s in enumerate(cut_seconds) if s < CUT_SHORTEST]
    if long_cuts:
        notes.append(f"cut(s) {', '.join(map(str, long_cuts))} linger over {CUT_LONGEST:g}s: the picture goes stale")
    if short_cuts:
        notes.append(f"cut(s) {', '.join(map(str, short_cuts))} flash by in under {CUT_SHORTEST:g}s")
    marks = [float(w[1]) for w in words if _end(w) in PHRASE_END]
    edges, t = [], 0.0
    for s in cut_seconds[:-1]:
        t += s
        edges.append(t)
    if edges and marks:
        aligned = sum(any(abs(e - m) <= ALIGN_WITHIN for m in marks) for e in edges)
        if aligned / len(edges) < ALIGN_SHARE:
            notes.append(f"only {aligned} of {len(edges)} cuts land on a spoken phrase: picture and narration drift apart")
    spoken_end = " ".join(str(w[2]) for w in words[-14:])
    if OUTRO.search(spoken_end):
        notes.append("the narration ends with a spoken outro; the follow call-to-action must stay silent (on-screen only)")
    if total - last > LOOP_GAP:
        notes.append(f"{total - last:.2f}s of quiet after the last word: the loop back to the start has a gap")
    if cta_from is not None and not total - 6.0 <= cta_from < total - 1.0:
        notes.append(f"the follow pill starts at {cta_from:.1f}s: it belongs in the final seconds of a {total:.1f}s Short")
    return notes
