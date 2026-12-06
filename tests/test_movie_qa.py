"""Beat pacing and frame checks of a movie Short, plus the delivery constraints that must never change."""
import json
import tempfile
import unittest
from pathlib import Path

import cv2
import numpy as np

from unittest import mock

from clipper import movie, movie_beats, movie_cli, movie_qa, movie_route, pacing, render
from clipper.config import PROJECT_ROOT, load_config

WORDS = [(0.1 + i * 0.5, 0.5 + i * 0.5, w) for i, w in enumerate(
    "Nobody expected this. The film cost almost nothing, and it won everything. Here is why.".split())]
END = WORDS[-1][1]


class Beats(unittest.TestCase):
    def test_a_clean_short_has_no_notes(self):
        cuts = [3.0, 3.0, 3.0]
        words = [(0.1, 0.5, "Hook."), (2.6, 3.0, "Two."), (5.6, 6.0, "Three."), (8.4, 8.9, "End.")]
        self.assertEqual(movie_beats.check_beats(words, cuts, 9.0, cta_from=6.0), [])

    def test_slow_start_long_cut_and_gap_are_noted(self):
        words = [(1.2, 1.6, "Late."), (8.0, 8.4, "Done.")]
        notes = " | ".join(movie_beats.check_beats(words, [6.0, 3.0], 9.5))
        for part in ("voice starts", "opening shot holds", "linger", "quiet after the last word"):
            self.assertIn(part, notes)

    def test_a_spoken_outro_is_refused(self):
        words = [(0.1, 0.4, "Great."), (0.5, 0.9, "Please"), (1.0, 1.4, "follow"), (1.5, 1.9, "and"), (2.0, 2.4, "subscribe.")]
        self.assertTrue(any("outro" in n for n in movie_beats.check_beats(words, [1.2, 1.2], 2.5)))

    def test_pill_must_be_in_the_final_seconds(self):
        words = [(0.1, 8.9, "Story.")]
        self.assertTrue(any("follow pill" in n for n in movie_beats.check_beats(words, [4.5, 4.5], 9.0, cta_from=1.0)))


class Captions(unittest.TestCase):
    ASS = ("Dialogue: 2,0:00:00.00,{hook},Hook,,0,0,0,,{{\\pos(540,1385)}}X\n"
           "Dialogue: 1,0:00:03.00,0:00:03.50,Cap,,0,0,0,,{{\\pos(540,1290)}}A\n"
           "Dialogue: 1,{second},0:00:04.00,Cap,,0,0,0,,{{\\pos(540,1290)}}B\n")

    def test_back_to_back_captions_are_fine_and_overlap_is_a_ghost(self):
        clean = self.ASS.format(hook="0:00:03.00", second="0:00:03.50")
        self.assertEqual(movie_qa.caption_problems(clean), [])
        ghost = self.ASS.format(hook="0:00:03.00", second="0:00:03.30")
        self.assertTrue(any("overlap" in n for n in movie_qa.caption_problems(ghost)))

    def test_hook_still_up_at_the_first_caption(self):
        late = self.ASS.format(hook="0:00:03.60", second="0:00:03.50")
        self.assertTrue(any("hook title" in n for n in movie_qa.caption_problems(late)))


class Pacing(unittest.TestCase):
    WORDS = [[0.0, 0.4, "Hello"], [1.0, 1.4, "there."], [2.2, 2.6, "Next"], [3.0, 3.3, "one"]]

    def test_movie_pauses_are_capped_tighter_and_news_is_unchanged(self):
        self.assertEqual(pacing.plan_trim(self.WORDS), [(1.55, 2.05)])               # news: only pauses over 0.7 s
        cuts = pacing.plan_trim(self.WORDS, **pacing.MOVIE_GAP)
        kept = [round(b - a, 2) for (a, b) in [(0.4, 1.0), (1.4, 2.2)]]
        left = [round(g - (b - a), 2) for g, (a, b) in zip(kept, cuts)]
        self.assertEqual(left, [0.24, 0.36])                                         # within a sentence / after one
        self.assertTrue(all(a >= 0.4 and b <= 2.2 for a, b in cuts))                  # never inside speech

    def test_a_pause_that_is_already_short_is_left_alone(self):
        tight = [[0.0, 0.4, "a"], [0.6, 1.0, "b"], [1.3, 1.6, "c"]]
        self.assertEqual(pacing.plan_trim(tight, **pacing.MOVIE_GAP), [])


class CaptionChunks(unittest.TestCase):
    RUN = [(i * 0.3, i * 0.3 + 0.25, w) for i, w in enumerate(
        "Mark Zuckerberg says he wore the same grey shirt in the film.".split())]

    def lines(self, tidy):
        return [" ".join(w[2] for w in line) for line in render._split_run(self.RUN, 3, tidy)]

    def test_tidy_lines_do_not_end_on_filler_words_or_split_names(self):
        tidy = self.lines(True)
        self.assertEqual(" ".join(tidy), " ".join(w[2] for w in self.RUN))             # every word, in order
        self.assertTrue(all(len(line.split()) <= 3 for line in tidy))
        for line in tidy[:-1]:
            self.assertNotIn(line.split()[-1].lower(), render.GLUE_WORDS, line)
        self.assertTrue(any("Mark Zuckerberg" in line for line in tidy))
        self.assertTrue(any(line.split()[-1].lower() in render.GLUE_WORDS for line in self.lines(False)[:-1]))

    def test_other_modes_keep_their_old_even_split(self):
        self.assertEqual([len(line.split()) for line in self.lines(False)], [3, 3, 3, 3])

    def test_the_qa_notes_captions_that_end_on_filler_words(self):
        ass = "".join(f"Dialogue: 1,0:00:0{i}.00,0:00:0{i}.90,Cap,,0,0,0,,{{\\an5\\pos(540,1290)}}{t}\n"
                      for i, t in enumerate(["HE WENT TO THE", "SHE ATE WITH", "THEY SAW A", "IT IS THE"]))
        self.assertTrue(any("filler word" in n for n in movie_qa.caption_problems(ass)))

    def test_captions_stay_inside_the_safe_zone(self):
        from clipper.news_render import MOVIE_CAPTION_Y
        from clipper import movie_cta
        size = render.caption_fonts("en")["cap_size"]
        for y in (MOVIE_CAPTION_Y, movie_cta.CAPTION_Y_ABOVE):
            self.assertLessEqual(y + size * render.CAP_LINE_H * 1.1, render.SAFE_BOTTOM)
            self.assertGreaterEqual(y - size * render.CAP_LINE_H, 190)               # below the Shorts top bar


def synthetic(path: Path, logo: bool, dark_start: bool = False, seconds: int = 3) -> None:
    out = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*"mp4v"), 10, (1080, 1920))
    rng = np.random.default_rng(1)
    for n in range(seconds * 10):
        frame = np.full((1920, 1080, 3), 0 if dark_start and n < 12 else 90, np.uint8)
        if not (dark_start and n < 12):
            blobs = cv2.resize(rng.integers(30, 200, (12, 7, 3), dtype=np.uint8), (1080, 1920))   # footage that changes
            frame = cv2.GaussianBlur(blobs, (0, 0), 25)
            if logo:
                cv2.putText(frame, "STUDIO", (820, 220), cv2.FONT_HERSHEY_DUPLEX, 2.2, (255, 255, 255), 6)
                cv2.rectangle(frame, (800, 120), (1060, 260), (255, 255, 255), 4)
        out.write(frame)
    out.release()


class Frames(unittest.TestCase):
    def check(self, **kw):
        with tempfile.TemporaryDirectory() as tmp:
            clip = Path(tmp) / "clip.mp4"
            synthetic(clip, **kw)
            return movie_qa.frame_problems(clip, 3.0, hook_seconds=1.0, cta_from=None)

    def test_a_fixed_corner_logo_is_found_and_a_clean_clip_passes(self):
        self.assertTrue(any("top right" in n for n in self.check(logo=True)))
        self.assertEqual([n for n in self.check(logo=False) if "watermark" in n], [])

    def test_a_dark_opening_is_found(self):
        self.assertTrue(any("opening frame" in n for n in self.check(logo=False, dark_start=True)))


class Routes(unittest.TestCase):
    def test_routes_follow_keys_and_settings_without_touching_the_network(self):
        cfg = load_config()
        none = {r["name"]: r for r in movie_route.plan(cfg, have=lambda k: None)}
        self.assertTrue(none["cache"]["on"] and none["web"]["on"])
        for name in ("tmdb+wikidata", "runpod-voice", "runpod-render"):
            self.assertFalse(none[name]["on"], name)
        every = {r["name"]: r for r in movie_route.plan(cfg, have=lambda k: "x")}
        self.assertTrue(every["tmdb+wikidata"]["on"])
        self.assertIn("edge-tts", movie_route.summary(cfg, have=lambda k: None))


class HandPicked(unittest.TestCase):
    """--film articles and --note: how a one-off Short (for example a farewell tribute) is asked for."""

    def test_note_is_a_movie_tts_and_movie_batch_option(self):
        import argparse
        parser = argparse.ArgumentParser()
        movie_cli.add_parsers(parser.add_subparsers(dest="command"))
        for command in ("movie-tts", "movie-batch"):
            args = parser.parse_args([command, "--bucket", "actor_spotlight", "--film", "Michael Caine", "--note", "a tribute"])
            self.assertEqual((args.note, args.film), ("a tribute", "Michael Caine"))

    def test_a_hand_picked_article_with_no_matching_section_gets_a_sample(self):
        cfg, bucket = load_config(), {"name": "actor_spotlight", "must": "talk"}      # no sections: it normally uses news feeds
        with mock.patch.object(movie, "wiki_text", return_value="Lead.\n\n== Career ==\nHe acted in many films."):
            self.assertIsNone(movie.article_source(cfg, bucket, "Michael Caine", {"film": "x"}))
            source = movie.article_source(cfg, bucket, "Michael Caine", {"film": "x"}, by_hand=True)
        self.assertIsNotNone(source)
        self.assertIn("acted in many films", source.text if hasattr(source, "text") else str(source))


class Constraints(unittest.TestCase):
    """What the Short is promised to be; changing any of these must be a decision, not an accident."""

    def test_delivery_settings(self):
        cfg = load_config()
        self.assertEqual(int(cfg.render["max_renders"]), 1)
        self.assertIs(cfg.raw.get("autopost", cfg.raw.get("general", {}).get("autopost")), False)
        self.assertLess(movie.MAX_SECONDS, 60)
        self.assertEqual(movie.MAX_SECONDS, 58.0)

    def test_buckets_and_follow_line(self):
        self.assertIn("cinema_experiments", movie.BUCKET_NAMES)
        cfg = load_config()
        self.assertEqual(movie.settings(cfg)["channel_handle"], "@CinemaSparkTV")
        self.assertIn("@CinemaSparkTV", movie.follow_line(cfg))

    def test_hook_bank_entries_are_kept(self):
        hooks = json.loads((PROJECT_ROOT / "data" / "hook_bank.json").read_text(encoding="utf-8"))["hooks"]
        self.assertGreaterEqual(len(hooks), 74)


if __name__ == "__main__":
    unittest.main()
