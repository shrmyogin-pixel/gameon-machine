import os
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import numpy as np

from clipper import smart_crop as sc


def cfg(**media):
    return SimpleNamespace(raw={"media_job": media}, ffmpeg="ffmpeg")


class Settings(unittest.TestCase):
    def test_default_is_auto_and_env_overrides(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("MEDIA_JOB_SMART_CROP", None)
            self.assertEqual(sc.settings(cfg())["mode"], "auto")
            self.assertEqual(sc.settings(cfg(smart_crop="faces"))["mode"], "faces")
        with mock.patch.dict(os.environ, {"MEDIA_JOB_SMART_CROP": "off"}):
            self.assertEqual(sc.settings(cfg(smart_crop="auto"))["mode"], "off")

    def test_bad_values_fall_back(self):
        with mock.patch.dict(os.environ, {"MEDIA_JOB_SMART_CROP": "banana"}):
            self.assertEqual(sc.settings(cfg())["mode"], "auto")
        os.environ.pop("MEDIA_JOB_SMART_CROP", None)
        s = sc.settings(cfg(smart_crop_dead_zone="x", smart_crop_max_pan=-1))
        self.assertEqual(s["dead_zone"], 0.10)
        self.assertEqual(s["max_pan"], 0.35)


class Geometry(unittest.TestCase):
    def test_window_is_9_16_and_even_inside_the_frame(self):
        self.assertEqual(sc.window(1920, 1080)[1], 1080)
        cw, ch = sc.window(1920, 804)
        self.assertEqual((cw % 2, ch % 2), (0, 0))
        self.assertAlmostEqual(cw / ch, 9 / 16, delta=0.01)
        cw, ch = sc.window(600, 1200)                  # narrower than 9:16: full width, shorter window
        self.assertEqual(cw, 600)
        self.assertLessEqual(ch, 1200)

    def test_target_x_is_clamped(self):
        cwf = sc.crop_fraction(1920, 1080)
        self.assertEqual(sc.target_x(0.0, cwf), 0.0)
        self.assertAlmostEqual(sc.target_x(1.0, cwf), 1 - cwf)
        self.assertAlmostEqual(sc.target_x(0.5, cwf), 0.5 - cwf / 2)

    def test_headroom_is_kept_above_the_head_in_a_short_window(self):
        face = sc.Anchor("face", 0.5, top=0.30, h=0.20)
        y = sc.headroom_y([face], 1000, 700, 0.5)
        self.assertLessEqual(y, 0.30 * 1000 - 0.5 * 0.20 * 1000 + 1)     # head sits >= half a face below the top
        self.assertEqual(sc.headroom_y([face], 1000, 1000, 0.5), 0)       # full height: nothing to place
        self.assertEqual(sc.headroom_y([], 1000, 700, 0.5), 150)          # no face: centred
        low = sc.Anchor("face", 0.5, top=0.95, h=0.2)
        self.assertEqual(sc.headroom_y([low], 1000, 700, 0.5), 300)       # clamped inside the frame


class Smoothing(unittest.TestCase):
    CWF = 0.3

    def test_starts_on_the_first_target_without_sliding_in(self):
        path = sc.smooth_segment([0, 0.4, 0.8], [0.5, 0.5, 0.5], self.CWF, 0.1, 0.35)
        self.assertEqual({x for _, x in path}, {0.5})

    def test_small_moves_inside_the_dead_zone_are_ignored(self):
        path = sc.smooth_segment([0, 0.4, 0.8], [0.40, 0.41, 0.39], self.CWF, 0.1, 0.35)
        self.assertEqual({x for _, x in path}, {0.40})

    def test_pan_speed_is_limited(self):
        path = sc.smooth_segment([0, 0.4], [0.0, 0.7], self.CWF, 0.1, 0.35)
        moved = path[1][1] - path[0][1]
        self.assertAlmostEqual(moved, 0.35 * self.CWF * 0.4, places=6)

    def test_no_targets_means_centred_and_gaps_take_the_nearest(self):
        centre = (1 - self.CWF) / 2
        self.assertEqual(sc.smooth_segment([0, 1], [None, None], self.CWF, 0.1, 0.35), [(0, centre)])
        path = sc.smooth_segment([0, 0.4, 0.8], [None, 0.5, None], self.CWF, 0.1, 0.35)
        self.assertEqual({x for _, x in path}, {0.5})

    def test_values_stay_inside_the_frame(self):
        path = sc.smooth_segment([0, 0.4, 0.8, 1.2], [0.0, 0.7, 0.7, 0.0], self.CWF, 0.0001, 5.0)
        self.assertTrue(all(0 <= x <= 1 - self.CWF + 1e-9 for _, x in path))


class Expression(unittest.TestCase):
    def test_constant_and_stepped_paths(self):
        self.assertEqual(sc.x_expression([[(0, 0.5), (0.4, 0.5)]], [], 1000), "500")
        e = sc.x_expression([[(0, 0.1)], [(1.0, 0.6)]], [0.9], 1000)
        self.assertEqual(e, "if(lt(t,0.9),100,600)")
        moving = sc.x_expression([[(0, 0.1), (1, 0.2)]], [], 1000)
        self.assertIn("(t-0)", moving)
        self.assertEqual(moving.count("("), moving.count(")"))


class Detection(unittest.TestCase):
    def frame(self, x0=None, size=20, base=40):
        f = np.full((90, 160), base, np.uint8)
        if x0 is not None:
            f[30:30 + size, x0:x0 + size] = 230
        return f

    def test_motion_finds_what_moved(self):
        cx = sc.find_motion(self.frame(100), self.frame(None))
        self.assertIsNotNone(cx)
        self.assertAlmostEqual(cx, 110 / 160, delta=0.08)

    def test_no_change_or_a_whole_frame_flash_is_not_a_subject(self):
        self.assertIsNone(sc.find_motion(self.frame(), self.frame()))
        self.assertIsNone(sc.find_motion(np.full((90, 160), 250, np.uint8), np.full((90, 160), 20, np.uint8)))

    def test_shot_changes_are_found(self):
        a, b = self.frame(base=30), self.frame(base=200)
        self.assertEqual(sc.shot_changes([a, a, b, b], 0.45), [2])
        self.assertEqual(sc.shot_changes([a, a, a], 0.45), [])

    def test_chain_falls_back_face_person_motion_none(self):
        g = self.frame(100)
        with mock.patch.object(sc, "find_face", return_value=(10, 10, 20, 20)):
            self.assertEqual(sc.read_sample(g, self.frame(), "auto").kind, "face")
        with mock.patch.object(sc, "find_face", return_value=None), \
                mock.patch.object(sc, "find_person", return_value=(40, 10, 30, 60)):
            a = sc.read_sample(g, self.frame(), "auto")
            self.assertEqual((a.kind, round(a.cx, 2)), ("person", round(55 / 160, 2)))
        with mock.patch.object(sc, "find_face", return_value=None), mock.patch.object(sc, "find_person", return_value=None):
            self.assertEqual(sc.read_sample(g, self.frame(), "auto").kind, "motion")
            self.assertIsNone(sc.read_sample(self.frame(), self.frame(), "auto"))
            self.assertIsNone(sc.read_sample(g, self.frame(), "faces"))      # faces-only mode never uses motion

    def test_a_missing_detector_library_is_not_an_error(self):
        with mock.patch.object(sc.Detectors, "load", return_value=False):
            self.assertIsNone(sc.find_face(self.frame()))
            self.assertIsNone(sc.find_person(self.frame()))


class Plan(unittest.TestCase):
    S = {**{k[len("smart_crop_"):]: float(v) for k, v in sc.DEFAULTS.items() if k != "smart_crop"}, "mode": "auto"}

    def frames(self, n=6):
        return [np.full((90, 160), 60, np.uint8) for _ in range(n)], [i * 0.4 for i in range(n)]

    def test_nothing_found_means_no_plan(self):
        frames, times = self.frames()
        with mock.patch.object(sc, "read_sample", return_value=None):
            self.assertIsNone(sc._plan(frames, times, 1920, 804, self.S))

    def test_a_face_gives_a_clamped_window_toward_it(self):
        frames, times = self.frames()
        with mock.patch.object(sc, "read_sample", return_value=sc.Anchor("face", 0.8, 0.2, 0.3)):
            plan = sc._plan(frames, times, 1920, 804, self.S)
        self.assertEqual(plan.method, "face")
        self.assertTrue(plan.vf.startswith("crop=452:804:x='min(max("))
        x = float(plan.vf.split("max(")[1].split(",0)")[0])
        self.assertAlmostEqual(x, (0.8 - 452 / 1920 / 2) * 1920, delta=2)

    def test_shots_are_planned_separately(self):
        a, b = np.full((90, 160), 30, np.uint8), np.full((90, 160), 220, np.uint8)
        frames, times = [a, a, b, b], [0, 0.4, 0.8, 1.2]
        anchors = iter([sc.Anchor("face", 0.2, 0.2, 0.2)] * 2 + [sc.Anchor("face", 0.8, 0.2, 0.2)] * 2)
        with mock.patch.object(sc, "read_sample", side_effect=lambda *a_, **k: next(anchors)):
            plan = sc._plan(frames, times, 1920, 1080, self.S)
        self.assertEqual(plan.detail["shots"], 2)
        self.assertIn("lt(t,0.6)", plan.vf)                # the step sits between the two shots

    def test_off_mode_and_errors_never_raise(self):
        c = cfg(smart_crop="off")
        self.assertIsNone(sc.plan_video_crop(c, Path("x.mp4"), 0, 3, 1920, 1080, None))
        c = cfg(smart_crop="auto")
        with mock.patch.object(sc, "_extract", side_effect=RuntimeError("boom")):
            self.assertIsNone(sc.plan_video_crop(c, Path("x.mp4"), 0, 3, 1920, 1080, None))
        with mock.patch.object(sc, "_extract", return_value=([], [])):
            self.assertIsNone(sc.plan_video_crop(c, Path("x.mp4"), 0, 3, 1920, 1080, None))
        self.assertIsNone(sc.plan_still_crop(c, Path("does-not-exist.jpg")))


from clipper import smart_crop  # noqa: E402


class RedLogo(unittest.TestCase):
    def frame(self, level=85, noise=8, lettering=True):
        import numpy as np
        rs = np.random.RandomState(3)
        f = np.zeros((270, 480, 3))
        f[..., 0] = level + rs.normal(0, noise, (270, 480))
        f[..., 1:] = 6
        if lettering:
            f[110:160, 110:370] = 215
        return np.clip(f, 0, 255).astype(np.uint8)

    def test_silver_lettering_on_flat_dark_red(self):
        self.assertTrue(smart_crop.is_red_card(self.frame()))

    def test_the_fade_out_without_lettering(self):
        self.assertTrue(smart_crop.is_red_card(self.frame(level=60, noise=6, lettering=False)))

    def test_it_is_found_inside_letterbox_bars(self):
        f = self.frame()
        f[:40] = 0
        f[-40:] = 0
        self.assertTrue(smart_crop.is_red_card(f))

    def test_a_bright_red_shot_is_not_a_logo(self):
        self.assertFalse(smart_crop.is_red_card(self.frame(level=185, noise=25)))

    def test_a_textured_red_shot_is_not_a_logo(self):
        self.assertFalse(smart_crop.is_red_card(self.frame(level=110, noise=50)))

    def test_an_ordinary_or_black_frame_is_not_a_logo(self):
        import numpy as np
        self.assertFalse(smart_crop.is_red_card(np.full((270, 480, 3), 120, np.uint8)))
        self.assertFalse(smart_crop.is_red_card(np.zeros((270, 480, 3), np.uint8)))

    def check(self, colour_frames):
        import numpy as np
        from unittest import mock
        gray = [np.random.RandomState(1).randint(0, 255, (270, 480)).astype(np.uint8)] * 4
        calls = []

        def extract(cfg, path, start, dur, *args, rgb=False):
            calls.append((dur, rgb))
            return (colour_frames if rgb else gray), []
        with mock.patch.object(smart_crop, "_extract", extract):
            clean = smart_crop.window_is_clean(None, "t.mp4", 24.0, 3.0, None, 1920, 1080)
        return clean, calls

    def test_a_window_leading_into_the_logo_is_rejected(self):
        plain = self.frame(level=185, noise=25)
        clean, calls = self.check([plain] * 9 + [self.frame()] * 2)
        self.assertFalse(clean)
        self.assertIn((3.0 + smart_crop.RED_LOOKAHEAD, True), calls)

    def test_a_single_red_frame_does_not_reject_a_window(self):
        plain = self.frame(level=185, noise=25)
        self.assertTrue(self.check([plain] * 10 + [self.frame()])[0])


if __name__ == "__main__":
    unittest.main()


class Bumpers(unittest.TestCase):
    def test_cards_are_recognised(self):
        black = np.zeros((90, 160), np.uint8)
        white = np.full((90, 160), 250, np.uint8)
        flat = np.full((90, 160), 120, np.uint8)
        logo = np.full((90, 160), 8, np.uint8)
        logo[40:50, 60:100] = 230                                    # a mark on black
        rng = np.random.default_rng(1)
        scene = rng.integers(40, 200, (90, 160)).astype(np.uint8)
        self.assertTrue(all(sc.is_card(f) for f in (black, white, flat, logo)))
        self.assertFalse(sc.is_card(scene))

    def test_unreadable_window_counts_as_clean_and_flag_works(self):
        with mock.patch.object(sc, "_extract", side_effect=RuntimeError("x")):
            self.assertTrue(sc.window_is_clean(cfg(), Path("x.mp4"), 0, 3, None, 1920, 1080))
        with mock.patch.dict(os.environ, {"MEDIA_JOB_BUMPER_GUARD": "off"}):
            self.assertFalse(sc.bumper_guard_on(cfg()))
        os.environ.pop("MEDIA_JOB_BUMPER_GUARD", None)
        self.assertTrue(sc.bumper_guard_on(cfg()))
        self.assertFalse(sc.bumper_guard_on(cfg(bumper_guard=False)))
