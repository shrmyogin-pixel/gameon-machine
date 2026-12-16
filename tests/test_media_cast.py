"""media-job character matching: which cut wants whom, and which footage it gets. No network, no Claude, no ffmpeg."""
import unittest
from pathlib import Path
from unittest import mock

from clipper import media_cast as mc
from clipper.media_job import Cut, Visual

CAST = mc.parse_cast({"cast": {
    "Paul Atreides": {"actor": "Timothee Chalamet", "say": ["Paul"]},
    "Chani": {"actor": "Zendaya", "say": ["Chani"]},
    "Doctor Doom": {"actor": "Robert Downey Jr.", "say": ["Doom", "Doctor Doom"]}}})


def words(text, step=0.5):
    return [[i * step, i * step + 0.4, w] for i, w in enumerate(text.split())]


def video(name="01_trailer.mp4"):
    return Visual(Path(name), "video", 120.0)


def still(name, weak=""):
    return Visual(Path(name), "still", weak=weak)


class Wanted(unittest.TestCase):
    def test_the_character_named_during_the_cut(self):
        w = words("one two three four five six Chani seven eight nine ten eleven")
        self.assertEqual(mc.wanted(w, [90, 90], 30, CAST), [None, "Chani"])

    def test_a_possessive_counts(self):
        self.assertEqual(mc.wanted(words("Chani\u2019s story changes"), [90], 30, CAST), ["Chani"])

    def test_the_first_name_in_a_cut_wins(self):
        self.assertEqual(mc.wanted(words("Chani leaves Paul behind"), [90], 30, CAST), ["Chani"])

    def test_the_rest_of_the_sentence_stays_on_them(self):
        w = words("Chani one two three four five six seven eight nine ten end.")
        self.assertEqual(mc.wanted(w, [90, 90], 30, CAST), ["Chani", "Chani"])

    def test_the_next_sentence_does_not(self):
        w = words("Chani one two three four five. six seven eight nine ten")
        self.assertEqual(mc.wanted(w, [90, 90], 30, CAST), ["Chani", None])

    def test_doomsday_is_not_doom(self):
        self.assertEqual(mc.wanted(words("Avengers: Doomsday is coming"), [90], 30, CAST), [None])

    def test_no_cast_means_nothing_to_match(self):
        self.assertEqual(mc.parse_cast({}), {})


class Reply(unittest.TestCase):
    def test_only_listed_characters_and_real_tiles_are_kept(self):
        reply = '{"frames": {"2": {"Chani": 0.3, "Somebody": 0.5}, "99": {"Chani": 0.5}, "3": {"Paul Atreides": 1.7}, "4": {}}}'
        self.assertEqual(mc.parse_reply(reply, 5, CAST), {2: {"Chani": 0.3}, 3: {"Paul Atreides": 1.0}})

    def test_prose_is_not_an_answer(self):
        with self.assertRaises(ValueError):
            mc.parse_reply("I cannot tell", 5, CAST)


class Framing(unittest.TestCase):
    def test_the_vertical_window_is_centred_on_the_face(self):
        import numpy as np
        frame = np.tile(np.arange(1920, dtype=np.int32), (1080, 1))
        window = mc.vertical(frame, 0.75)
        self.assertEqual(window.shape, (1080, 608))
        self.assertAlmostEqual((window[0, 0] + window[0, -1]) / 2, 1440, delta=2)

    def test_a_face_at_the_edge_keeps_the_window_inside_the_picture(self):
        import numpy as np
        frame = np.tile(np.arange(1920, dtype=np.int32), (1080, 1))
        self.assertEqual(mc.vertical(frame, 0.02)[0, 0], 0)
        self.assertEqual(mc.vertical(frame, 0.99)[0, -1], 1919)


class Assign(unittest.TestCase):
    def tags(self, spans):
        t = [{} for _ in range(int(120 / mc.STEP))]
        for name, a, b in spans:
            for i in range(int(a / mc.STEP), int(b / mc.STEP)):
                t[i][name] = 0.5
        return t

    def run_assign(self, cuts, want, visuals, tags, blocked=lambda v, s, l: False):
        return mc.assign(cuts, want, visuals, tags, 30, lambda v: (8.0, 110.0), blocked)

    def test_a_cut_moves_to_where_the_character_is(self):
        v = video()
        cuts = [Cut(v, start=20.0, frames=90)]
        report = self.run_assign(cuts, ["Chani"], [v], {v.path.name: self.tags([("Chani", 60, 66)])})
        self.assertTrue(58.5 <= cuts[0].start <= 63.5)
        self.assertEqual((cuts[0].character, report["matched"]), ("Chani", 1))

    def test_a_cut_that_already_shows_them_stays(self):
        v = video()
        cuts = [Cut(v, start=60.0, frames=90)]
        self.run_assign(cuts, ["Chani"], [v], {v.path.name: self.tags([("Chani", 58, 66)])})
        self.assertEqual(cuts[0].start, 60.0)

    def test_a_shot_of_them_alone_beats_a_two_shot(self):
        v = video()
        cuts = [Cut(v, start=20.0, frames=90)]
        tags = {v.path.name: self.tags([("Paul Atreides", 40, 46), ("Chani", 40, 46), ("Paul Atreides", 90, 96)])}
        self.run_assign(cuts, ["Paul Atreides"], [v], tags)
        self.assertGreater(cuts[0].start, 85)

    def test_a_window_that_is_only_half_them_is_refused(self):
        v = video()
        cuts = [Cut(v, start=20.0, frames=90)]
        report = self.run_assign(cuts, ["Chani"], [v], {v.path.name: self.tags([("Chani", 60, 61)])})
        self.assertEqual(report["matched"], 0)

    def test_a_window_with_a_title_card_is_refused(self):
        v = video()
        cuts = [Cut(v, start=60.0, frames=90)]
        report = self.run_assign(cuts, ["Chani"], [v], {v.path.name: self.tags([("Chani", 60, 63), (mc.CARD, 61, 62)])})
        self.assertEqual(report["matched"], 0)

    def test_two_cuts_do_not_get_the_same_seconds(self):
        v = video()
        cuts = [Cut(v, start=20.0, frames=90), Cut(v, start=30.0, frames=90)]
        self.run_assign(cuts, ["Chani", "Chani"], [v], {v.path.name: self.tags([("Chani", 60, 72)])})
        self.assertGreaterEqual(abs(cuts[0].start - cuts[1].start), 2.7)

    def test_a_blocked_window_is_not_used(self):
        v = video()
        cuts = [Cut(v, start=20.0, frames=90)]
        tags = {v.path.name: self.tags([("Chani", 40, 45), ("Chani", 90, 95)])}
        self.run_assign(cuts, ["Chani"], [v], tags, blocked=lambda vis, s, l: s < 70)
        self.assertGreater(cuts[0].start, 80)

    def test_a_still_is_used_when_no_video_shows_them(self):
        v, s = video(), still("03_backdrop_1.jpg")
        cuts = [Cut(v, start=20.0, frames=90)]
        self.run_assign(cuts, ["Chani"], [v, s], {v.path.name: self.tags([]), s.path.name: [{"Chani": 0.5}]})
        self.assertIs(cuts[0].visual, s)

    def test_a_shot_too_short_for_the_cut_becomes_a_frozen_frame(self):
        v, frozen = video(), still("01_frame_0061000.jpg")
        cuts = [Cut(v, start=20.0, frames=90)]
        asked = []
        report = mc.assign(cuts, ["Chani"], [v], {v.path.name: self.tags([("Chani", 60, 62)])}, 30, lambda x: (8.0, 110.0),
                           freeze=lambda vis, t, x: asked.append(t) or frozen)
        self.assertIs(cuts[0].visual, frozen)
        self.assertTrue(60 <= asked[0] < 62)
        self.assertEqual(report["matched"], 1)

    def test_a_frozen_frame_of_them_alone_beats_a_moving_two_shot(self):
        v, frozen = video(), still("01_frame_0091000.jpg")
        cuts = [Cut(v, start=20.0, frames=90)]
        tags = {v.path.name: self.tags([("Paul Atreides", 40, 46), ("Chani", 40, 46), ("Paul Atreides", 90, 92)])}
        mc.assign(cuts, ["Paul Atreides"], [v], tags, 30, lambda x: (8.0, 110.0), freeze=lambda vis, t, x: frozen)
        self.assertIs(cuts[0].visual, frozen)

    def test_a_single_stray_frame_is_not_frozen(self):
        self.assertEqual(mc.best_moments(self.tags([("Chani", 60, 60.5)]), 8.0, 110.0, "Chani"), [])

    def test_the_same_frozen_frame_is_not_used_for_two_cuts(self):
        v = video()
        cuts = [Cut(v, start=20.0, frames=90), Cut(v, start=30.0, frames=90)]
        tags = {v.path.name: self.tags([("Chani", 60, 62), ("Chani", 90, 91.5)])}
        mc.assign(cuts, ["Chani", "Chani"], [v], tags, 30, lambda x: (8.0, 110.0),
                  freeze=lambda vis, t, x: still(f"01_frame_{int(t)}.jpg"))
        self.assertEqual([c.visual.kind for c in cuts], ["still", "still"])
        self.assertNotEqual(cuts[0].visual.path, cuts[1].visual.path)

    def test_a_banner_is_not_brought_back(self):
        v, s = video(), still("03_backdrop_1.jpg", weak="banner")
        cuts = [Cut(v, start=20.0, frames=90)]
        report = self.run_assign(cuts, ["Chani"], [v, s], {s.path.name: [{"Chani": 0.5}]})
        self.assertIs(cuts[0].visual, v)
        self.assertEqual(report["missing"], ["Chani"])

    def test_no_footage_of_them_leaves_the_plan_alone(self):
        v = video()
        cuts = [Cut(v, start=20.0, frames=90)]
        report = self.run_assign(cuts, ["Chani"], [v], {v.path.name: self.tags([])})
        self.assertEqual((cuts[0].start, report), (20.0, {"named": 1, "matched": 0, "missing": ["Chani"]}))


class Match(unittest.TestCase):
    job = {"slug": "s", "cast": {"Chani": {"actor": "Zendaya"}}}

    def test_a_job_without_a_cast_never_asks_claude(self):
        with mock.patch.object(mc, "tag") as tag:
            self.assertIsNone(mc.match(None, {"slug": "s"}, [], [], [], 30))
        tag.assert_not_called()

    def test_a_partly_failed_check_is_reported(self):
        v, s = video(), still("03_backdrop_1.jpg")
        def tag(cfg, visual, cast):
            if visual is s:
                raise RuntimeError("usage limit")
            return [{}] * 240
        with mock.patch.object(mc, "tag", side_effect=tag):
            report = mc.match(None, self.job, [Cut(v, start=20.0, frames=90)], [v, s], words("Chani arrives"), 30)
        self.assertEqual(report["unchecked"], 1)

    def test_claude_being_down_leaves_the_cuts_as_planned(self):
        v = video()
        cuts = [Cut(v, start=20.0, frames=90)]
        with mock.patch.object(mc, "tag", side_effect=RuntimeError("down")):
            self.assertIsNone(mc.match(None, self.job, cuts, [v], words("Chani arrives"), 30))
        self.assertEqual(cuts[0].start, 20.0)


if __name__ == "__main__":
    unittest.main()
