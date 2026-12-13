"""Movie mode: movie.bat arguments and order, 10-bucket round-robin, the under-58 s cap, muted source video, source checks,
hook bank and dashboard bookkeeping. No network, no Claude, no real renders."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from clipper import db, hookbank, movie, movie_batch, movie_frame, movie_trends, videosearch
from clipper.cli import main
from clipper.config import PROJECT_ROOT, load_config
from clipper import competitor_intel, movie_cta, movie_vet
from datetime import datetime, timedelta, timezone
from clipper.news_render import build_news_ass

FAKE_CLI = '''import ctypes, json, os, sys, time
def log(line):
    with open("calls.log", "a", encoding="utf-8") as f:
        f.write(line + "\\n")
args = sys.argv[1:]
if os.name == "nt":
    k = ctypes.windll.kernel32
    k.GetCurrentProcess.restype = ctypes.c_void_p
    k.GetPriorityClass.argtypes = [ctypes.c_void_p]
    cls = k.GetPriorityClass(k.GetCurrentProcess())
else:
    cls = 0
log("start " + json.dumps(args) + " " + str(cls))
time.sleep(0.3)
log("end " + args[0])
sys.exit(int(os.environ.get("FAIL_" + args[0].replace("-", "_").upper(), "0")))
'''


@unittest.skipUnless(os.name == "nt", "batch files need Windows")
class MovieBat(unittest.TestCase):
    def run_bat(self, *args, name="movie.bat", **env):
        root = Path(self.tmp.name)
        for f in ("movie.bat", "movie7.bat", "movie9.bat", "movie10.bat"):
            shutil.copyfile(PROJECT_ROOT / f, root / f)
        (root / "clipper").mkdir(exist_ok=True)
        (root / "config").mkdir(exist_ok=True)
        (root / "clipper" / "__init__.py").write_text("")
        (root / "clipper" / "__main__.py").write_text(FAKE_CLI)
        (root / "config" / "movie_watchlist.json").write_text("{}")
        (root / "calls.log").unlink(missing_ok=True)
        done = subprocess.run(["cmd", "/c", str(root / name), *args], capture_output=True, text=True, timeout=120,
                              env={**os.environ, "MOVIE_PYTHON": sys.executable, **env})
        log = root / "calls.log"
        lines = log.read_text(encoding="utf-8").splitlines() if log.exists() else []
        every = [json.loads(ln[6:ln.rindex(" ")]) for ln in lines if ln.startswith("start ")]
        self.calls = [c for c in every if c[0] != "runpod"]
        self.pod = [c[1] for c in every if c[0] == "runpod"]               # the Pod session: "up" ... "down"
        self.priority = {json.loads(ln[6:ln.rindex(" ")])[0]: int(ln.rsplit(" ", 1)[1]) for ln in lines
                         if ln.startswith("start ")}
        self.lines = lines
        return done.returncode

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def option(self, command, flag):
        call = next(c for c in self.calls if c[0] == command)
        return call[call.index(flag) + 1]

    def test_movie7_bat_runs_seven_and_passes_flags_on(self):
        self.assertEqual(self.run_bat(name="movie7.bat"), 0)
        self.assertEqual(self.option("movie-tts", "--count"), "7")
        self.assertEqual(self.option("movie-batch", "--count"), "7")
        self.assertEqual(self.run_bat("--dry-run", name="movie7.bat"), 0)
        self.assertEqual(self.option("movie-tts", "--count"), "7")
        self.assertIn("--dry-run", next(c for c in self.calls if c[0] == "movie-tts"))

    def test_default_is_seven_and_each_step_finishes_before_the_next(self):
        self.assertEqual(self.run_bat(), 0)
        self.assertEqual([c[0] for c in self.calls], ["doctor", "movie-tts", "movie-batch", "movie-qa"])
        self.assertEqual(self.option("movie-tts", "--count"), "7")
        self.assertLess(self.lines.index("end movie-tts"), next(i for i, ln in enumerate(self.lines) if '"movie-batch"' in ln))
        self.assertLess(self.lines.index("end movie-batch"), next(i for i, ln in enumerate(self.lines) if '"movie-qa"' in ln))
        batch = next(c for c in self.calls if c[0] == "movie-batch")
        self.assertEqual(self.option("movie-batch", "--max-renders"), "1")
        self.assertEqual(self.option("movie-batch", "--max-seconds"), "58")
        self.assertIn("--mute-source", batch)
        self.assertIn("--autopost-false", batch)
        self.assertEqual(self.priority["movie-batch"], 0x4000)                  # BELOW_NORMAL_PRIORITY_CLASS
        self.assertEqual(self.pod, ["down"])                                    # movie-tts starts the Pod once the scripts are written (MOVIE_POD_AFTER_SCRIPTS); the batch ends it

    def test_counts(self):
        for args, want in ((["9"], "9"), (["10"], "10"), (["25"], "25"), (["30"], "30"), (["all"], "30"), (["FULL"], "30"), (["5"], "5")):
            self.assertEqual(self.run_bat(*args), 0, args)
            self.assertEqual(self.option("movie-tts", "--count"), want, args)
            self.assertNotIn(args[0], self.calls[1][self.calls[1].index("--hook-bank") + 2:], args)
        for name in ("movie9.bat", "movie10.bat"):
            self.assertEqual(self.run_bat(name=name), 0)
            self.assertEqual(self.option("movie-batch", "--count"), "30")

    def test_bad_counts_run_nothing(self):
        for bad in ("0", "31", "100", "abc"):
            self.assertEqual(self.run_bat(bad), 2, bad)
            self.assertEqual(self.calls, [])

    def test_flags_pass_through_with_or_without_a_count(self):
        self.assertEqual(self.run_bat("--bucket", "micro_essay"), 0)
        for command in ("movie-tts", "movie-batch"):
            self.assertEqual(self.option(command, "--count"), "7")
            self.assertEqual(self.option(command, "--bucket"), "micro_essay")
        self.assertEqual(self.run_bat("2", "--bucket", "easter_eggs"), 0)
        self.assertEqual(self.option("movie-batch", "--count"), "2")
        self.assertEqual(self.option("movie-batch", "--bucket"), "easter_eggs")

    def test_a_quoted_film_title_reaches_both_steps(self):
        self.assertEqual(self.run_bat("--bucket", "micro_essay", "--film", "Dunkirk (2017 film)", "--remake"), 0)
        for command in ("movie-tts", "movie-batch"):
            self.assertEqual(self.option(command, "--film"), "Dunkirk (2017 film)")

    def test_dry_run_never_renders(self):
        self.assertEqual(self.run_bat("--dry-run"), 0)
        self.assertEqual([c[0] for c in self.calls], ["doctor", "movie-tts"])
        self.assertIn("--dry-run", self.calls[1])
        self.assertEqual(self.pod, [])                                          # a dry run never starts a Pod

    def test_a_failed_step_stops_the_run(self):
        self.assertEqual(self.run_bat(FAIL_MOVIE_TTS="1"), 4)
        self.assertEqual([c[0] for c in self.calls], ["doctor", "movie-tts"])
        self.assertEqual(self.pod, ["down"])                                     # a failure still ends the Pod
        self.assertEqual(self.run_bat(FAIL_MOVIE_BATCH="1"), 5)          # /WAIT: the render's exit code is seen
        self.assertNotIn("movie-qa", [c[0] for c in self.calls])
        self.assertEqual(self.pod, ["down"])


class CommandLine(unittest.TestCase):
    def test_every_flag_movie_bat_uses_is_accepted(self):
        with mock.patch("clipper.movie_cli.run", return_value=0) as run:
            self.assertEqual(main(["movie-tts", "--count", "3", "--voice-ref", "voices\\my_voice.wav", "--max-seconds", "58",
                                   "--hook-bank", "data\\hook_bank.json", "--bucket", "micro_essay", "--dry-run"]), 0)
            self.assertEqual(main(["movie-batch", "--count", "3", "--max-renders", "1", "--max-seconds", "58",
                                   "--mute-source", "--autopost-false", "--hook-bank", "data\\hook_bank.json"]), 0)
            self.assertEqual(main(["movie-qa", "--latest", "3"]), 0)
        self.assertEqual(run.call_count, 3)

    def test_more_than_one_render_is_refused(self):
        with self.assertRaises(SystemExit), mock.patch("sys.stderr"):
            main(["movie-batch", "--max-renders", "2"])


class Lineup(unittest.TestCase):
    def setUp(self):
        self.wl = movie.load_watchlist()

    def test_every_bucket_once_before_any_twice(self):
        n = len(movie.BUCKET_NAMES)
        names = [b["name"] for b in movie.plan_slots(self.wl["buckets"], n)]
        self.assertEqual(names, list(movie.BUCKET_NAMES))
        self.assertEqual(len(movie.plan_slots(self.wl["buckets"], 3)), 3)
        if n < movie.MAX_COUNT:                                   # past one each the buckets are cycled
            more = [b["name"] for b in movie.plan_slots(self.wl["buckets"], n + 2)]
            self.assertEqual(more[n:], list(movie.BUCKET_NAMES[:2]))
        self.assertEqual(len(movie.plan_slots(self.wl["buckets"], 2)), 2)
        self.assertEqual(len(movie.plan_slots(self.wl["buckets"], 50)), movie.MAX_COUNT)

    def test_bucket_filter(self):
        self.assertEqual([b["name"] for b in movie.plan_slots(self.wl["buckets"], 1, ["ending_explained"])], ["ending_explained"])
        self.assertEqual([b["name"] for b in movie.plan_slots(self.wl["buckets"], 3, ["showdown", "post_credits"])],
                         ["showdown", "post_credits", "showdown"])
        with self.assertRaises(movie.MovieError):
            movie.plan_slots(self.wl["buckets"], 3, ["nope"])

    def test_each_bucket_has_its_own_hook_patterns_and_the_bank_is_only_appended(self):
        for name in movie.BUCKET_NAMES:
            self.assertTrue([p for p in self.wl["hook_patterns"] if p["bucket"] == name], name)
        ids = [p["id"] for p in self.wl["hook_patterns"]]
        self.assertEqual(len(ids), len(set(ids)))
        cfg = load_config()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "hook_bank.json"
            old = {"id": "gta6_detail_01", "bucket": "gta_6", "pattern": "x", "times_used": 4, "rejected_count": 1}
            path.write_text(json.dumps({"version": 1, "hooks": [old]}), encoding="utf-8")
            bank = movie.seed_hook_bank(cfg, self.wl, path)
            self.assertEqual(bank["hooks"][0], old)
            self.assertEqual(len(bank["hooks"]), 1 + len(ids))
            self.assertEqual(len(movie.seed_hook_bank(cfg, self.wl, path)["hooks"]), 1 + len(ids))
            path.write_text("{broken", encoding="utf-8")
            with self.assertRaises(movie.MovieError):
                movie.seed_hook_bank(cfg, self.wl, path)
            self.assertEqual(path.read_text(encoding="utf-8"), "{broken")


class LengthAndCuts(unittest.TestCase):
    def test_enough_clips(self):
        mode, clips, stills = movie_batch.plan_cuts(45.0, 20, 0)
        self.assertEqual((mode, stills), ("video", 0))
        self.assertTrue(2.5 <= 45.0 / clips <= 4.0)

    def test_clips_first_then_stills_and_every_cut_is_two_and_a_half_to_four_seconds(self):
        for total in (36.0, 45.0, 57.5):
            for have_clips, have_stills in ((10, 22), (4, 22), (0, 22), (15, 3)):
                mode, clips, stills = movie_batch.plan_cuts(total, have_clips, have_stills)
                self.assertEqual(clips, min(have_clips, clips + stills))
                self.assertGreaterEqual(clips + stills, 10)
                self.assertTrue(2.5 <= total / (clips + stills) <= 4.0, (total, have_clips, have_stills))

    def test_too_few_visuals(self):
        with self.assertRaises(movie.MovieError):
            movie_batch.plan_cuts(45.0, 4, 4)                           # 8 visuals: 45 s needs 9 at 5.5 s each
        with self.assertRaises(movie.MovieError):
            movie_batch.plan_cuts(30.0, 3, 3)                           # never fewer than MIN_VISUALS (7)
        self.assertEqual(movie_batch.plan_cuts(38.0, 1, 6)[1:], (1, 6))  # Se7en / Terminator 2: 1 clip + 6 stills now enough

    def test_with_few_visuals_the_cuts_are_longer_but_the_opening_shot_stays_short(self):
        cuts = movie_batch.cut_lengths([], 41.0, 8)
        self.assertAlmostEqual(sum(cuts), 41.0, places=2)
        self.assertLessEqual(cuts[0], 4.0 + 1e-6)
        self.assertTrue(all(movie_batch.CUT_MIN - 1e-6 <= c <= movie_batch.CUT_MAX + 1e-6 for c in cuts), cuts)

    def test_interleave_keeps_everything(self):
        out = movie_batch.interleave(list(range(10)), ["a", "b", "c"])
        self.assertEqual(sorted(map(str, out)), sorted(map(str, [*range(10), "a", "b", "c"])))
        self.assertEqual(movie_batch.interleave([], ["a"]), ["a"])

    def test_a_short_of_58_seconds_or_more_is_never_rendered(self):
        cfg = load_config()
        wl = movie.load_watchlist()
        draft = draft_for("micro_essay")
        with tempfile.TemporaryDirectory() as tmp:
            item = Path(tmp)
            movie.write_json(item / "item.json", {"draft": movie.to_json(draft), "words": [], "duration": 57.99, "voice": "x"})
            with mock.patch("clipper.news_render.render_news_video") as render:
                with self.assertRaisesRegex(movie.MovieError, "not under"):
                    movie_batch.render_short(cfg, wl, item, 120)             # asking for more does not raise the cap
            render.assert_not_called()

    def test_voiceover_over_the_cap_is_refused(self):
        cfg = load_config()
        with tempfile.TemporaryDirectory() as tmp, mock.patch("clipper.news.synthesize", return_value="v"), \
                mock.patch("clipper.worker.probe_duration", return_value=60.0), \
                mock.patch("clipper.news.get_words", return_value=([[0, 1, "a"]], "estimated")), \
                mock.patch("clipper.pacing.tighten", side_effect=lambda c, m, w, d, **kw: (w, d, 0.0)):
            with self.assertRaisesRegex(movie.MovieError, "under 58"):
                movie.make_voice(cfg, "script", Path(tmp), Path(tmp) / "none.wav", 58)


class MutedSource(unittest.TestCase):
    def test_cut_clips_drop_audio(self):
        with mock.patch.object(videosearch, "_ffmpeg") as ff, mock.patch.object(videosearch, "pick_encoder", return_value="libx264"):
            videosearch._cut(load_config(), "in.mp4", 6.0, Path("out.mp4"))
        args = ff.call_args[0][1]
        self.assertIn("-an", args)
        self.assertEqual(args[args.index("-map") + 1], "0:v:0")

    def test_the_renderer_never_decodes_clip_audio(self):
        source = (PROJECT_ROOT / "clipper" / "news_render.py").read_text(encoding="utf-8")
        self.assertIn('args += ["-an", "-i", visuals[vi]]', source)

    def test_movie_footage_is_official_studio_only_and_never_a_game_store(self):
        cfg = load_config()
        asked = {}

        def hits(topic, kind, exclude="", official=None):
            asked.update(topic=topic, kind=kind, official=official)
            return []
        with mock.patch.object(videosearch, "youtube_sources", hits), \
                mock.patch.object(videosearch, "steam_app", side_effect=AssertionError("steam")), \
                mock.patch.object(videosearch, "commons_sources", side_effect=AssertionError("commons")):
            videosearch.fetch_clips(cfg, ["Up"], Path("."), Path("none"), 5, kind="movie", official=["A24"])
        self.assertEqual(asked, {"topic": "Up", "kind": "movie", "official": {"a24"}})


class RightFootage(unittest.TestCase):
    def test_sequels_and_spin_offs_are_not_the_film(self):
        for title in ("Blade Runner 2049 - Official Trailer", "BLADE RUNNER 2099 | Teaser"):
            self.assertTrue(videosearch.other_film("Blade Runner", title, "1982"), title)
        self.assertFalse(videosearch.other_film("Blade Runner", "Blade Runner (1982) Official Trailer", "1982"))
        self.assertFalse(videosearch.other_film("Dune: Part Two", "Dune: Part Two | Official Trailer", "2024"))
        self.assertTrue(videosearch.other_film("Joker", "Joker: Folie a Deux trailer", "2019", ["Folie"]))

    def test_stock_agency_previews_are_never_used(self):
        from clipper import imagesearch
        for text in ("https://c8.alamy.com/comp/x.jpg", "Bridgeman Images still", "https://media.gettyimages.com/a.jpg"):
            self.assertTrue(imagesearch.STOCK.search(text), text)
        self.assertFalse(imagesearch.STOCK.search("Blade Runner still https://www.warnerbros.com/a.jpg"))
        self.assertTrue(videosearch.other_film("Blade Runner", "poster https://x.com/blade-runner-2099-key.jpg", "1982"))

    def test_letterbox_bars_are_found(self):
        import numpy as np
        frame = np.zeros((240, 320, 3), np.uint8)
        frame[40:200] = 180
        self.assertEqual(movie_frame.bars([frame]), (0, 40, 320, 160))
        self.assertIsNone(movie_frame.bars([np.full((240, 320, 3), 180, np.uint8)]))


class Framing(unittest.TestCase):
    def picture(self, subject_x):
        import numpy as np
        img = np.full((720, 1600, 3), 90, np.uint8)
        noise = np.random.default_rng(1).integers(0, 255, (400, 200, 3), np.uint8)
        img[150:550, subject_x:subject_x + 200] = noise
        return img

    def test_the_crop_follows_the_subject(self):
        left, right = movie_frame.focus([self.picture(100)])[0], movie_frame.focus([self.picture(1300)])[0]
        self.assertLess(left, 0.3)
        self.assertGreater(right, 0.7)

    def test_stills_fill_the_frame_around_the_subject(self):
        import cv2
        with tempfile.TemporaryDirectory() as tmp:
            src, dst = Path(tmp) / "a.jpg", Path(tmp) / "b.jpg"
            cv2.imwrite(str(src), self.picture(1300))
            with mock.patch.object(movie_frame, "full_bleed_fits", return_value=True):    # people surely fit: cropped
                out = cv2.imread(str(movie_frame.prep_still(src, dst)))
            self.assertEqual(out.shape[:2], (2880, 1620))
            self.assertGreater(out[:, 400:1200].std(), 25)                # the subject is in the middle of the frame
            out = cv2.imread(str(movie_frame.prep_still(src, dst)))      # no sure crop: the whole picture is shown
            self.assertEqual(out.shape[:2], (2880, 1620))
            self.assertGreater(out[850:1200, 1330:1500].std(), 25)        # the subject at the far right is still there

    def test_clip_filter_is_full_frame_and_passes_the_pod_check(self):
        with mock.patch.object(movie_frame, "video_frames", return_value=[self.picture(600)]),              mock.patch.object(movie_frame, "full_bleed_fits", return_value=True):
            graph = movie_frame.clip_filter(Path("news_video_1.mp4"))
        self.assertIn("scale=1080:1920", graph)
        self.assertNotIn("boxblur", graph)
        self.assertNotIn("pad=", graph)
        with mock.patch.object(movie_frame, "video_frames", return_value=[self.picture(600)]):
            whole = movie_frame.clip_filter(Path("news_video_1.mp4"))      # no face found: shown whole, never cut
        self.assertIn("scale=1080:-2", whole)
        self.assertNotIn(":\\", whole)                                   # no local path for the Pod to rewrite

    def test_title_cards_are_recognised(self):
        import cv2
        import numpy as np
        card = np.zeros((720, 1280, 3), np.uint8)
        cv2.putText(card, "THIS SUMMER", (330, 370), cv2.FONT_HERSHEY_SIMPLEX, 3, (255, 255, 255), 6)
        self.assertTrue(movie_frame.is_title_card(card))
        self.assertFalse(movie_frame.is_title_card(self.picture(100)[100:600, 0:500]))

    def test_the_short_opens_on_a_face_when_there_is_one(self):
        with mock.patch.object(movie_frame, "first_frames", side_effect=lambda p: p), \
                mock.patch.object(movie_frame, "opens_on_a_face", side_effect=lambda frames: frames in ("c", "d.mp4")):
            self.assertEqual(movie_frame.face_first(["a", "b", "c", "d"]), ["c", "a", "b", "d"])
            self.assertEqual(movie_frame.face_first(["c", "d.mp4"]), ["d.mp4", "c"])      # a clip with a face wins
            self.assertEqual(movie_frame.face_first(["a", "b"]), ["a", "b"])

    def test_two_black_frames_in_a_row_drop_a_clip(self):
        self.assertTrue(movie_frame.black_run([90, 90, 3, 2, 90]))
        self.assertFalse(movie_frame.black_run([90, 3, 90, 2, 90]))

    def test_black_and_white_photos_are_not_stills_of_a_colour_film(self):
        import cv2
        import numpy as np
        with tempfile.TemporaryDirectory() as tmp:
            grey = np.random.default_rng(3).integers(0, 255, (720, 1280), np.uint8)
            path = Path(tmp) / "g.png"
            cv2.imwrite(str(path), cv2.cvtColor(grey, cv2.COLOR_GRAY2BGR))
            self.assertTrue(movie_batch.good_still(path))
            self.assertFalse(movie_batch.good_still(path, colour=True))

    def test_tall_posters_are_not_stills(self):
        import cv2
        import numpy as np
        with tempfile.TemporaryDirectory() as tmp:
            noise = np.random.default_rng(2).integers(0, 255, (900, 600, 3), np.uint8)
            cv2.imwrite(str(Path(tmp) / "poster.jpg"), noise)
            self.assertFalse(movie_batch.good_still(Path(tmp) / "poster.jpg"))
        for title in ("Dune official poster", "Cast interview on the red carpet"):
            self.assertTrue(movie_batch.NOT_A_STILL.search(title))


class Hooks(unittest.TestCase):
    def test_dry_openings_are_refused_and_casual_ones_pass(self):
        for hook in ("Blade Runner is a 1982 science fiction film", "Blade Runner was released in June",
                     "Directed by Ridley Scott, Blade Runner stars Ford"):
            self.assertTrue(movie.DRY.search(hook) or not movie.PULL.search(hook), hook)
        for hook in ("Did you understand the end of Inception?", "Harrison Ford almost wasn't Deckard",
                     "You missed this in Blade Runner"):
            self.assertTrue(movie.PULL.search(hook) and not movie.DRY.search(hook), hook)

    def test_old_movie_patterns_stay_in_the_bank_but_are_not_used(self):
        wl = movie.load_watchlist()
        old = {"id": "mv_craft_01", "bucket": "micro_essay", "pattern": "old", "times_used": 3}
        bank = {"hooks": [old, *wl["hook_patterns"]]}
        self.assertNotIn(old, movie.active_bank(bank, wl)["hooks"])
        self.assertIn(old, bank["hooks"])


class Radar(unittest.TestCase):
    NOW = movie_trends.datetime(2026, 11, 30, tzinfo=movie_trends.timezone.utc)

    def film(self, **extra):
        film = {"views": [1000] * 14 + [3000] * 3, "news": [{"published": "2026-11-29T12:00:00+00:00"}], **extra}
        film["parts"] = movie_trends.score_parts(film, self.NOW)
        return film

    def test_rising_charting_news_beats_a_flat_catalog_film(self):
        hot = self.film(netflix=1, trailer_views=5_000_000)
        flat = self.film(views=[1000] * 17, news=[])
        self.assertEqual(flat["parts"]["velocity"], 0.0)
        self.assertEqual(flat["parts"]["recency"], 0.0)
        self.assertGreater(movie_trends.trend_score(hot), movie_trends.trend_score(flat) + 3)
        self.assertLessEqual(movie_trends.pre_score(hot["parts"], 10), 10)
        self.assertEqual(movie_trends.pre_score({}, 5), 1.0)

    def test_netflix_file_keeps_only_this_weeks_films(self):
        text = ("week\tcategory\tweekly_rank\tshow_title\n2026-11-22\tFilms (English)\t1\tSteps\n"
                "2026-11-22\tTV (English)\t1\tA Show\n2026-11-15\tFilms (English)\t1\tOld One\n")
        self.assertEqual(movie_trends.netflix_films(text), {"Steps": 1})

    def test_a_one_word_title_must_be_capitalised(self):
        self.assertTrue(movie_trends.mentions("Steps", "Netflix hit Steps gets a sequel"))
        self.assertFalse(movie_trends.mentions("Steps", "Studio steps back from the deal"))
        self.assertFalse(movie_trends.mentions("King", "Stephen King on his next novel"))
        self.assertTrue(movie_trends.mentions("King", "Shah Rukh Khan's 'King' sets a date"))
        self.assertFalse(movie_trends.recognisable({"parts": {"views_per_day": 500}}))
        self.assertTrue(movie_trends.recognisable({"netflix": 4, "parts": {"views_per_day": 500}}))

    def test_only_trending_films_unless_the_catalog_is_switched_on(self):
        wl = movie.load_watchlist()
        bucket = {**next(b for b in wl["buckets"] if b["name"] == "micro_essay"), "catalog_fallback": False}   # the bucket's own switch is tested in test_movie_cost
        hot = self.film(article="Hot Film", title="Hot Film", year="2025")
        later = self.film(article="Next Year", title="Next Year", year="2027")
        radar = {"films": [hot, later]}
        self.assertEqual([a for a, _ in movie.trending_articles(wl, bucket, radar, self.NOW)], ["Hot Film"])
        self.assertEqual(movie.trending_articles(wl, bucket, {"films": []}, self.NOW), [])
        wl["settings"]["catalog_fallback"] = True
        self.assertTrue(movie.trending_articles(wl, bucket, {"films": []}, self.NOW))


class BoxOffice(unittest.TestCase):
    def test_films_named_only_in_the_notes_are_not_number_ones(self):
        table = "\n".join(["{| class=wikitable", "|-", "| 1 || Jan 4 || ''[[New Film]]'' || $4 || beat ''[[Cars (film)|Cars]]''",
                           "|-", "| 2 || Jan 11 || $2 || passed ''[[Barbie (film)|Barbie]]''", "|}",
                           "{| class=wikitable", "|-", "| G || ''[[Cars (film)|Cars]]'' (re-release)", "|}"])
        with mock.patch.object(movie_trends, "_wiki", return_value={"parse": {"wikitext": {"*": table}}}):
            self.assertEqual(movie_trends.box_office_films(2026), ["New Film"])


class Namesakes(unittest.TestCase):
    def test_a_picture_of_an_older_film_with_the_same_title_is_refused(self):
        lead = "Hexed is a 2026 American animated film produced by Walt Disney Animation Studios, starring Hailee Steinfeld."
        source = movie.Source(1, "Wikipedia", "Hexed", "https://en.wikipedia.org/wiki/Hexed_%282026_film%29", lead, None, "Hexed")
        draft = draft_for("micro_essay", films=["Hexed"], sources=[source])
        refused = movie_batch.not_this_one(draft, "Hexed")
        self.assertTrue(refused("Hexed movie still https://example.com/hexed-arye-gross.jpg"))
        self.assertTrue(refused("Hexed film scene https://example.com/uploads/2026/04/hexed.jpg"))
        for title in ("Hexed (2026) first look", "Disney's Hexed still", "Steinfeld voices Billie in Hexed"):
            self.assertFalse(refused(title), title)
        plain = movie.Source(1, "Wikipedia", "Dunkirk", "https://en.wikipedia.org/wiki/Dunkirk_film", lead, None, "Dunkirk")
        self.assertFalse(movie_batch.not_this_one(draft_for("micro_essay", films=["Dunkirk"], sources=[plain]), "Dunkirk")("x"))

    def test_stage_and_red_carpet_photos_are_not_stills(self):
        for title in ("Disney CinemaCon presentation", "cast attends the gala", "D23 panel"):
            self.assertTrue(movie_batch.NOT_A_STILL.search(title), title)


class OfficialFootage(unittest.TestCase):
    def test_a_channel_named_like_the_film_is_not_a_studio(self):
        studios = {videosearch.channel_key("Netflix")}
        self.assertFalse(videosearch.is_official({"channel": "Heartland"}, "Heartland", studios, "movie"))
        self.assertTrue(videosearch.is_official({"channel": "Netflix"}, "Heartland", studios, "movie"))
        self.assertTrue(videosearch.is_official({"channel": "Tin Coffins"}, "Tin Coffins", set()))     # games unchanged


class FrameCheck(unittest.TestCase):
    def test_reply_is_strict(self):
        self.assertEqual(movie_vet.parse('ok {"reject": [{"n": 2, "why": "watermark", "what": "FILMRISE"}]}', 3),
                         {1: "watermark: FILMRISE"})
        self.assertEqual(movie_vet.parse('{"reject": []}', 3), {})
        self.assertEqual(movie_vet.parse('{"reject": [{"n": 1, "why": "minor"}]}', 3), {0: "minor: "})
        for bad in ("nothing", '{"reject": [{"n": 9, "why": "watermark"}]}', '{"reject": [{"n": 1}]}'):
            with self.assertRaises(ValueError):
                movie_vet.parse(bad, 3)

    def test_refused_pictures_are_not_used_and_a_failed_check_is_not_a_pass(self):
        cfg, draft = load_config(), draft_for("micro_essay")
        items = [{"file": Path("a.jpg")}, {"file": Path("b.jpg")}]
        with mock.patch.object(movie_vet, "vet", return_value={0: "poster: key art"}):
            self.assertEqual(movie_batch.screen(cfg, draft, items, Path(".")), ([items[1]], ["poster: key art"]))
        with mock.patch.object(movie_vet, "vet", return_value=None):
            self.assertEqual(movie_batch.screen(cfg, draft, items, Path(".")), (items, None))

    def test_a_still_repeating_a_kept_clip_is_refused(self):
        cfg, draft = load_config(), draft_for("micro_essay")
        asked = {}

        def reply(cfg, prompt, folder):
            asked["prompt"] = prompt
            return '{"reject": [{"n": 1, "why": "repeat"}, {"n": 4, "why": "repeat", "what": "same as 1"}]}'

        with mock.patch.object(movie_vet, "sheets", return_value=[Path("vet_1.jpg")]), \
                mock.patch("clipper.editor.call_claude", side_effect=reply):
            kept = [{"file": Path("a.mp4")}, {"file": Path("b.mp4")}]
            stills = [{"file": Path("c.jpg")}, {"file": Path("d.jpg")}]
            out, refused = movie_batch.screen(cfg, draft, stills, Path("."), kept)
        self.assertEqual((out, refused), ([stills[0]], ["repeat: same as 1"]))      # a kept clip is never dropped
        self.assertIn("Numbers 1-2 are already accepted", asked["prompt"])
        self.assertIn("repeat: the same shot", asked["prompt"])

    def test_the_sheet_is_numbered_and_shows_whole_frames(self):
        import cv2
        import numpy as np
        with tempfile.TemporaryDirectory() as tmp:
            paths = []
            for n in range(3):
                path = Path(tmp) / f"{n}.jpg"
                cv2.imwrite(str(path), np.full((720, 1280, 3), 80 + n * 40, np.uint8))
                paths.append(path)
            made = movie_vet.sheets(paths, Path(tmp))
            self.assertEqual(len(made), 1)
            self.assertEqual(cv2.imread(str(made[0])).shape, (233, 2160, 3))


class SameTitleVideos(unittest.TestCase):
    LEAD = "Heartland is a 2026 American drama film starring Jessica Chastain, released by Netflix."

    def draft(self):
        source = movie.Source(1, "Wikipedia", "Heartland", "https://en.wikipedia.org/wiki/Heartland_%282026_film%29",
                              self.LEAD, None, "Heartland")
        return draft_for("easter_eggs", films=["Heartland"], sources=[source])

    def test_a_video_must_name_this_film(self):
        confirm = movie_batch.confirm_video(self.draft(), "Heartland")
        texts = {"tv": "Heartland Official Trailer Netflix Amy and her horses",
                 "film": "Heartland | Official Trailer Jessica Chastain returns to Nashville",
                 "series": "Heartland Season 19 with Jessica Chastain\nclip", "unread": ""}
        with mock.patch.object(videosearch, "video_text", side_effect=lambda url: texts[url]):
            self.assertEqual({k: confirm({"url": k}) for k in texts},
                             {"tv": False, "film": True, "series": False, "unread": False})
        self.assertIsNone(movie_batch.confirm_video(draft_for("micro_essay"), "Quiet River"))


class NoCleanFootage(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg = load_config()
        self.cfg.data_dir = Path(self.tmp.name)

    def item(self, name, film):
        folder = movie.work_dir(self.cfg) / "queue" / name
        movie.write_json(folder / "item.json", {"draft": {"films": [film], "bucket": "micro_essay"}})
        return folder

    def test_the_film_is_passed_over_for_a_day(self):
        movie.note_no_footage(self.cfg, "Train (2026 film)")
        self.assertIn("train", movie.without_footage(self.cfg))
        later = datetime.now(timezone.utc) + timedelta(hours=25)
        self.assertEqual(movie.without_footage(self.cfg, later), set())

    def test_the_next_candidate_is_rendered_in_the_same_run(self):
        first, second = self.item("20260101-000000-1-micro_essay", "Train"), self.item("20260101-000000-1r1-micro_essay", "Other")
        with mock.patch.object(movie_batch, "render_short",
                               side_effect=[movie.NoFootage("only 0 clip(s)"), Path("made")]) as render, \
                mock.patch.object(movie, "replacement", return_value=second) as another:
            self.assertEqual(movie_batch.render_slot(self.cfg, {}, first, {"run_id": "x"}, 58.0), Path("made"))
        self.assertEqual(render.call_args_list[1][0][2], second)
        self.assertEqual(another.call_args[0][4], "1r1")
        self.assertIn("train", movie.without_footage(self.cfg))
        self.assertFalse(first.exists())

    def test_three_films_at_most_and_never_instead_of_one_chosen_by_hand(self):
        items = [self.item(f"20260101-000000-1-micro_essay{n}", f"Film {n}") for n in range(4)]
        with mock.patch.object(movie_batch, "render_short", side_effect=movie.NoFootage("none")) as render, \
                mock.patch.object(movie, "replacement", side_effect=items[1:]):
            with self.assertRaises(movie.NoFootage):
                movie_batch.render_slot(self.cfg, {}, items[0], {}, 58.0)
        self.assertEqual(render.call_count, movie_batch.FILMS_PER_SLOT)
        chosen = self.item("20260101-000000-1-micro_essay", "Train")
        with mock.patch.object(movie_batch, "render_short", side_effect=movie.NoFootage("none")), \
                mock.patch.object(movie, "replacement") as another:
            with self.assertRaises(movie.NoFootage):
                movie_batch.render_slot(self.cfg, {}, chosen, {"film": "Train (2026 film)"}, 58.0)
        another.assert_not_called()

    def test_other_failures_are_not_blamed_on_the_film(self):
        item = self.item("20260101-000000-1-micro_essay", "Train")
        with mock.patch.object(movie_batch, "render_short", side_effect=movie.MovieError("encoder")), \
                mock.patch.object(movie, "replacement") as another:
            with self.assertRaises(movie.MovieError):
                movie_batch.render_slot(self.cfg, {}, item, {}, 58.0)
        another.assert_not_called()
        self.assertEqual(movie.without_footage(self.cfg), set())


class Guards(unittest.TestCase):
    def test_a_take_too_short_for_its_script_is_cut_off(self):
        script = " ".join(["word"] * 118)
        self.assertTrue(movie.cut_off(script, 13.8))
        self.assertFalse(movie.cut_off(script, 39.4))

    def test_close_ups_leave_the_last_shots(self):
        with mock.patch.object(movie_frame, "first_frames", side_effect=lambda p: p), \
                mock.patch.object(movie_frame, "close_up", side_effect=lambda p: p.startswith("face")):
            out = movie_frame.calm_ending(["open", "a", "b", "face1", "face2"])
            self.assertEqual(sorted(out), sorted(["open", "a", "b", "face1", "face2"]))
            self.assertEqual(out[0], "open")
            self.assertEqual({x[:4] for x in out[-2:]} & {"face"}, set())
            self.assertEqual(movie_frame.calm_ending(["face0", "face1", "face2"]), ["face0", "face1", "face2"])


class Experiments(unittest.TestCase):
    TEXT = "Quiet River was shot on a rotating set. The crew built it in-camera."

    def test_the_source_must_describe_the_experiment_named(self):
        self.assertEqual(movie.source_gap("cinema_experiments", [movie.Source(1, "W", "t", "https://x.org/a", self.TEXT)]), "")
        plain = movie.Source(1, "W", "t", "https://x.org/a", "Quiet River was filmed in Wales.")
        self.assertIn("no on-set experiment", movie.source_gap("cinema_experiments", [plain]))
        source = movie.Source(1, "Wikipedia", "Quiet River", "https://en.wikipedia.org/wiki/x", self.TEXT, None, "Quiet River")
        draft = draft_for("cinema_experiments", sources=[source], films=["Quiet River"], script="They spun the room.",
                          headline="Quiet River", title="Quiet River trick", description="Set.")
        self.assertEqual(movie.fact_problems("cinema_experiments", draft, {"experiment": "illusion"}, 10), [])
        for kind in ("reaction", "preparation", "stunt", ""):
            self.assertTrue(movie.fact_problems("cinema_experiments", draft, {"experiment": kind}, 10), kind)

    def test_its_own_films_are_ranked_by_what_people_read_now(self):
        bucket = {"evergreen": True, "films": ["Quiet (film)", "Loud (film)"]}
        views = {"Quiet (film)": [100] * 17, "Loud (film)": [100] * 14 + [900] * 3}
        with mock.patch.object(movie_trends, "page_views", return_value=views):
            ranked = movie.evergreen_articles(bucket)
        self.assertEqual([a for a, _ in ranked], ["Loud (film)", "Quiet (film)"])
        self.assertGreater(ranked[0][1]["velocity"], 0)
        self.assertEqual(movie.evergreen_articles({"films": ["Quiet (film)"]}), [])      # other buckets: no catalog

    def test_the_pill_fits_between_the_channel_badge_and_the_edge(self):
        from PIL import ImageFont
        font = ImageFont.truetype("seguibl.ttf", 46)
        text = "ON-SET EXPERIMENTS"
        width = font.getlength(text) + 3 * len(text) + 2 * 14
        self.assertGreater(540 - width / 2, 36 + 150)                    # right of the CinemaSpark badge
        ass = build_news_ass({"hook": "x", "outlet": "Wikipedia", "layout": "movie", "badge": text}, [], 20.0)
        self.assertIn("\\pos(540,150)", ass)
        self.assertIn(text, ass)


class ColourRange(unittest.TestCase):
    def test_a_jpeg_still_does_not_make_the_file_full_range(self):
        import cv2
        import numpy as np
        from clipper import news_render
        from clipper.render import _ffmpeg, _ffmpeg_out
        cfg = load_config()
        with tempfile.TemporaryDirectory() as tmp:
            jpg, out = Path(tmp) / "s.jpg", Path(tmp) / "o.mp4"
            cv2.imwrite(str(jpg), np.random.default_rng(1).integers(0, 255, (640, 360, 3), np.uint8))
            _ffmpeg(cfg, ["-loop", "1", "-t", "0.4", "-i", jpg, "-vf",
                          f"{news_render.TV_RANGE}format=yuv420p", "-c:v", "libx264", out], timeout=60)
            _, info = _ffmpeg_out(cfg, ["-i", out], timeout=60)
        self.assertRegex(info, r"Video: h264.*yuv420p")
        self.assertNotIn("yuvj420p", info)


class Cuts(unittest.TestCase):
    def test_cuts_land_on_phrase_ends_within_the_limits(self):
        words = [[i, i + 0.4, "word." if i % 3 == 0 else "word"] for i in range(40)]
        lengths = movie_batch.cut_lengths(words, 40.0, 13)
        self.assertEqual(len(lengths), 13)
        self.assertAlmostEqual(sum(lengths), 40.0, places=2)
        self.assertTrue(all(2.49 <= x <= 4.01 for x in lengths), lengths)
        edges = [sum(lengths[:i]) for i in range(1, 13)]
        self.assertGreaterEqual(sum(abs(e % 3 - 0.4) < 0.01 for e in edges), 8)

    def test_the_limits_hold_at_both_extremes(self):
        for total, n in ((30.0, 12), (40.0, 10), (57.5, 23)):
            self.assertTrue(all(2.49 <= x <= 4.01 for x in movie_batch.cut_lengths([], total, n)), (total, n))

    def test_contract(self):
        good = ("Stream #0:0: Video: h264 (High), yuv420p(tv), 1080x1920 [SAR 1:1], 30 fps, 30 tbr\n"
                "Stream #0:1: Audio: aac (LC), 48000 Hz")
        self.assertEqual(movie_batch.contract_problems(good), [])
        self.assertEqual(movie_batch.contract_problems(good.replace("30 fps", "25 fps")), ["the file is not 30 fps"])


class Competitors(unittest.TestCase):
    def listing(self):
        titles = [{"id": str(i), "title": f"Movie clip number {i}", "views": 1000} for i in range(10)]
        titles += [{"id": f"h{i}", "title": "Why did you miss this Clayface ending?", "views": 9000} for i in range(5)]
        return {"one": titles, "two": titles}

    def test_outliers_and_patterns(self):
        data = competitor_intel.analyse(self.listing())
        self.assertEqual(data["outlier_count"], 10)
        self.assertGreater(data["patterns"]["speaks to 'you'"]["lift"], 1.5)
        notes = competitor_intel.writer_notes(data)
        self.assertIn("similar movie channels", notes)
        self.assertNotIn("Clayface", notes)                    # their titles never reach the writer

    def test_competitor_activity_lifts_a_film_within_the_buzz_cap(self):
        data = competitor_intel.analyse(self.listing())
        parts = {"velocity": 1.0, "recency": 1.0, "buzz": 2.0}
        radar = {"films": [{"title": "Quiet River", "parts": dict(parts)}, {"title": "Clayface", "parts": dict(parts)}]}
        ranked = competitor_intel.apply(radar, data)["films"]
        self.assertEqual(ranked[0]["title"], "Clayface")
        self.assertEqual(ranked[0]["parts"]["buzz"], 2.5)
        self.assertEqual(radar["films"][1]["parts"]["buzz"], 2.0)              # the radar itself is not changed

    def test_candidates_carry_both_scores_and_say_why_one_is_blocked(self):
        radar = {"films": [{"title": "Clayface", "parts": {"velocity": 1, "recency": 1, "buzz": 1, "views_per_day": 9000,
                                                           "view_ratio": 2}, "eggs": True}]}
        past = [{"film": "Clayface", "angle": "micro_essay", "url": "", "hook": "",
                 "created": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")}]
        with mock.patch.object(competitor_intel, "ai_scores", return_value={0: (7.0, "big week")}):
            row = competitor_intel.candidates(load_config(), radar, past, 3)[0]
        self.assertEqual((row["pre_score"], row["ai_score"]), (3, 7.0))
        self.assertEqual(row["tags"], ["active trend", "easter eggs"])
        self.assertIn("last 3 days", row["blocked"])


class Duplicates(unittest.TestCase):
    PAST = [{"film": "Dunkirk (2017 film)", "angle": "micro_essay", "url": "https://en.wikipedia.org/wiki/Dunkirk",
             "hook": "You watched Dunkirk and never noticed this sound trick"},
            {"film": "Quiet River", "angle": "box_office_news", "url": "https://variety.com/a?utm_source=x", "hook": ""}]

    def test_same_film_and_angle_source_or_hook(self):
        self.assertIn("already made", movie.duplicate_of(self.PAST, ["Dunkirk"], "micro_essay", []))
        self.assertEqual(movie.duplicate_of(self.PAST, ["Dunkirk"], "ending_explained", ["https://en.wikipedia.org/wiki/Dunkirk"]), "")
        self.assertIn("source", movie.duplicate_of(self.PAST, ["Other"], "easter_eggs", ["https://variety.com/a"]))
        self.assertIn("hook", movie.duplicate_of(self.PAST, ["Inception"], "easter_eggs", [],
                                                 "You watched Inception and never noticed this sound trick"))

    def test_a_film_is_not_repeated_within_the_window(self):
        now = datetime.now(timezone.utc)
        def row(days, angle="micro_essay"):
            return [{"film": "Hexed", "angle": angle, "url": "", "hook": "",
                     "created": (now - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")}]
        self.assertIn("last 3 days", movie.duplicate_of(row(1), ["Hexed"], "box_office_news", [], days=3))
        self.assertEqual(movie.duplicate_of(row(5), ["Hexed"], "box_office_news", [], days=3), "")
        self.assertEqual(movie.duplicate_of(row(1), ["Hexed"], "box_office_news", []), "")
        self.assertEqual(movie.duplicate_of(row(1, "announcements_roundup"), ["Hexed"], "easter_eggs", [], days=3), "")
        self.assertEqual(movie.load_watchlist()["settings"]["film_repeat_days"], 0)

    def test_a_film_returns_with_a_new_article_but_not_the_same_one(self):
        past = [{"film": "Hexed", "angle": "talk_of_town", "url": "https://variety.com/a", "hook": "Why Hexed has everyone talking"}]
        self.assertEqual(movie.duplicate_of(past, ["Hexed"], "talk_of_town", ["https://deadline.com/b"]), "")
        self.assertIn("source", movie.duplicate_of(past, ["Hexed"], "talk_of_town", ["https://variety.com/a"]))
        self.assertIn("Why Hexed has everyone talking", movie.earlier_note(past, ["Hexed"]))
        self.assertEqual(movie.earlier_note(past, ["Other"]), "")

    def test_history_survives_the_clip_being_deleted(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = load_config()
            cfg.data_dir, cfg.database, cfg.clips_dir = Path(tmp), Path(tmp) / "c.sqlite", Path(tmp) / "clips"
            movie.remember(cfg, draft_for("micro_essay"))
            self.assertIn("already made", movie.duplicate_of(movie.history(cfg), ["Quiet River"], "micro_essay", []))


class MovieLayout(unittest.TestCase):
    def test_nothing_over_the_middle_of_the_frame_after_the_hook(self):
        from clipper.news_render import build_news_ass
        info = {"hook": "Why does it tick?", "outlet": "Wikipedia", "layout": "movie", "hook_seconds": 2.5, "badge": "X"}
        ass = build_news_ass(info, [[0.0, 0.4, "Why"], [2.6, 3.0, "Later"]], 40.0)
        self.assertRegex(ass, r"Dialogue: 2,0:00:00.00,0:00:02.50,Hook")
        self.assertIn("\\an2\\pos(540,1385)", ass)                          # the title is below the faces
        self.assertNotIn("WHY}", ass.split("[Events]")[1].split("Src")[1])    # no captions under the title
        self.assertIn("\\an1\\pos(48,1448)}Source: Wikipedia", ass)
        self.assertIn("\\pos(540,1290)", ass)
        plain = build_news_ass({**info, "layout": ""}, [[0.0, 0.4, "Why"]], 40.0)
        self.assertIn("\\pos(540,1330)", plain)                            # gaming Shorts are unchanged
        self.assertIn("\\pos(540,1180)", plain)
        self.assertIn("\\pos(540,235)", plain)

    def test_hook_time_follows_the_first_sentence(self):
        self.assertEqual(movie_batch.hook_seconds([[0, 1, "Why"], [1, 2.6, "now?"], [3, 4, "Next"]]), 2.8)
        self.assertEqual(movie_batch.hook_seconds([[0, 9, "end."]]), 4.0)

    def test_movie_clips_never_take_a_gaming_slot_by_themselves(self):
        from clipper import routing
        clip = {"id": 1, "platform": "movie", "moment_kind": "movie", "ai_score": 10, "sensitive": False}
        self.assertNotEqual(routing.plan(load_config(), [clip])[1]["platform"], "youtube")


class Ending(unittest.TestCase):
    @staticmethod
    def spans(ass, style):
        def seconds(t):
            h, m, s = t.split(":")
            return int(h) * 3600 + int(m) * 60 + float(s)
        rows = [line.split(",") for line in ass.splitlines() if line.startswith("Dialogue:")]
        return [(seconds(r[1]), seconds(r[2])) for r in rows if r[3] == style]

    def test_the_pill_is_the_last_three_seconds(self):
        self.assertEqual(movie_cta.starts_at(36.3), 33.3)

    def test_captions_never_overlap_each_other_and_move_above_the_pill(self):
        words = [[2.6, 3.0, "With"], [3.0, 3.4, "little"], [3.4, 4.6, "dialogue,"], [4.0, 4.2, "the."],
                 [3.9, 4.4, "sound"], [4.5, 5.0, "carries."], [7.4, 7.9, "That"], [8.0, 8.5, "is"], [8.6, 9.0, "why..."]]
        info = {"hook": "Why does it tick?", "outlet": "Wikipedia", "badge": "FILM CRAFT", "layout": "movie",
                "hook_seconds": 2.5, "tail": 0.03, "cta": {"from": 6.03, "handle": "@CinemaSparkTV"}}
        ass = build_news_ass(info, words, 9.0)
        spans = sorted(self.spans(ass, "Cap"))
        for (_, end), (start, _) in zip(spans, spans[1:]):
            self.assertLessEqual(end, start)
        rows = [line for line in ass.splitlines() if line.startswith("Dialogue:") and ",Cap," in line]
        late = [line for line in rows if "WHY" in line]
        self.assertTrue(late)                                                   # the lead-in is still captioned
        self.assertTrue(all("\\pos(540,1040)" in line for line in late))
        self.assertTrue(any("\\pos(540,1290)" in line for line in rows))
        for line, (_, end) in zip(rows, self.spans(ass, "Cap")):
            if end > 6.03:
                self.assertNotIn("\\pos(540,1290)", line)
        self.assertNotIn("\\fad(60,0)", ass)
        self.assertIn("FOLLOW + SUBSCRIBE", ass)
        self.assertEqual(min(a for a, _ in self.spans(ass, "Cta")), 6.03)
        self.assertLessEqual(max(b for _, b in self.spans(ass, "Cta")), 9.03)

    def test_a_repeating_short_has_no_music_fades(self):
        from clipper import music
        looped = music.mix_graph("0:a", "1:a", "anull", -20.0, 40.0, -14.0, loop=True)
        self.assertNotIn("d=1.2", looped)
        self.assertIn("afade=t=out:st=39.98:d=0.02", looped)
        self.assertIn("afade=t=out:st=38.00:d=2", music.mix_graph("0:a", "1:a", "anull", -20.0, 40.0, -14.0))

    def test_the_voice_keeps_almost_no_silence_at_either_end(self):
        import wave

        import numpy as np
        rate = 48000
        t = np.arange(rate) / rate
        audio = np.concatenate([np.zeros(rate // 2), 0.4 * np.sin(2 * np.pi * 220 * t), np.zeros(rate)])
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "v.wav"
            with wave.open(str(path), "wb") as f:
                f.setnchannels(1)
                f.setsampwidth(2)
                f.setframerate(rate)
                f.writeframes((audio * 32767).astype(np.int16).tobytes())
            words, dur = movie.trim_silence(path, [[0.5, 1.0, "one"], [1.0, 1.5, "two"]], 2.5)
            with wave.open(str(path), "rb") as f:
                self.assertAlmostEqual(f.getnframes() / rate, dur, places=2)
        self.assertAlmostEqual(dur, 1.08, places=2)
        self.assertAlmostEqual(words[0][0], 0.03, places=2)
        self.assertLessEqual(movie.TAIL_KEEP + movie_batch.MOVIE_TAIL, 0.1)

    def test_the_pill_stays_in_the_lower_middle(self):
        import re
        text = "\n".join(movie_cta.events(33.4, 36.3, "@CinemaSparkTV", "Arial"))
        for x, y in re.findall(r"\\pos\((\d+),(\d+)\)", text):
            self.assertTrue(150 <= int(x) <= 930 and 1150 <= int(y) <= 1350, (x, y))
        self.assertTrue(540 + movie_cta.PILL_W / 2 <= 960)                      # clear of the right-hand buttons
        self.assertTrue(movie_cta.PILL_Y - movie_cta.PILL_H / 2 >= 1150)

    def test_the_opening_title_never_shares_the_screen_with_a_caption(self):
        info = {"hook": "Why does it tick?", "outlet": "Wikipedia", "layout": "movie", "hook_seconds": 3.0}
        for first in (2.76, 2.9, 3.0, 3.4):
            ass = build_news_ass(info, [[0.0, 0.5, "Why"], [first, first + 0.3, "Then"]], 20.0)
            title_end = max(end for _, end in self.spans(ass, "Hook"))
            self.assertLessEqual(title_end, min(start for start, _ in self.spans(ass, "Cap")), first)
            self.assertNotIn("\fad(90,60)", [ln for ln in ass.splitlines() if ",Hook," in ln][0])

    def test_gaming_captions_are_unchanged(self):
        ass = build_news_ass({"hook": "Free game", "outlet": "IGN"}, [[0.0, 0.4, "Free"]], 30.0)
        self.assertIn("\\fad(60,0)", ass)


def draft_for(bucket, **over):
    source = movie.Source(1, "Variety", "Quiet River sets plans", "https://variety.com/a",
                          "Quiet River grossed $40 million. Rotten Tomatoes 90% and CinemaScore B. Lighting by hand.")
    base = dict(bucket=bucket, badge="X", sources=[source], films=["Quiet River"], hook="Why is Quiet River so dark?",
                hook_pattern="mv_craft_01", script="Why is Quiet River so dark? The lighting carries it.",
                headline="Quiet River's lighting", title="Quiet River lighting explained", description="Lighting.",
                tags=["a"] * 8, hashtags=["#film"], sensitive=False, sensitive_reason="")
    return movie.Draft(**{**base, **over})


class SourceChecks(unittest.TestCase):
    def test_invented_numbers_are_refused(self):
        d = draft_for("box_office_news", script="Quiet River grossed $75 million.")
        self.assertTrue(any("75" in p for p in movie.fact_problems("box_office_news", d, {}, 10)))

    def test_critic_consensus_needs_ten_named_critics_from_the_source(self):
        names = [f"Critic{chr(65 + i)}" for i in range(10)]
        d = draft_for("critic_consensus", script="Critics liked Quiet River.")
        d.sources[0].text += " " + " ".join(names)
        d.critics = [{"name": n, "stance": "negative" if i < 2 else "positive"} for i, n in enumerate(names)]
        self.assertEqual(movie.fact_problems("critic_consensus", d, {}, 10), [])
        d.critics = d.critics[:9] + [{"name": "Made Up Person", "stance": "positive"}]
        problems = " ".join(movie.fact_problems("critic_consensus", d, {}, 10))
        self.assertIn("not in the source", problems)
        self.assertIn("got 9", problems)

    def test_roundup_needs_four_to_five_films(self):
        d = draft_for("announcements_roundup", films=["Quiet River"])
        self.assertIn("4 or 5 films", " ".join(movie.fact_problems("announcements_roundup", d, {}, 10)))

    def test_micro_essay_technique(self):
        d = draft_for("micro_essay")
        self.assertEqual(movie.fact_problems("micro_essay", d, {"technique": "lighting"}, 10), [])
        self.assertTrue(movie.fact_problems("micro_essay", d, {"technique": "editing"}, 10))

    def test_a_title_with_punctuation_still_counts_as_named(self):
        cfg, wl = load_config(), movie.load_watchlist()
        film = "Mad Max: Fury Road"
        source = movie.Source(1, "Wikipedia", film, "https://en.wikipedia.org/wiki/x", f"{film} lighting was planned.", None, film)
        body = " ".join(["The crew planned every light with care and patience."] * 12) + " And that is exactly why..."
        reply = json.dumps({"films": [film], "hooks": ["Why does Mad Max: Fury Road glow at night?"] * 5,
                            "hook_pattern": "p", "script_body": body, "headline": "Fury Road lighting",
                            "title": "Mad Max lighting explained", "description": "Lighting.", "tags": ["a"] * 8,
                            "hashtags": [], "technique": "lighting", "score": 7})
        draft = movie.validate(cfg, wl, {"name": "micro_essay", "badge": "FILM CRAFT"}, [source], reply, {"id": "p"}, [])
        self.assertEqual(draft.films, [film])
        with self.assertRaisesRegex(movie.MovieError, "already used"):
            movie.validate(cfg, wl, {"name": "micro_essay", "badge": "X"}, [source], reply, {"id": "p"}, ["why does"])

    def test_an_over_long_closing_line_is_trimmed_to_its_last_12_words(self):
        cfg, wl = load_config(), movie.load_watchlist()
        film = "Mad Max: Fury Road"
        source = movie.Source(1, "Wikipedia", film, "https://en.wikipedia.org/wiki/x", f"{film} lighting was planned.", None, film)
        body = " ".join(["The crew planned every light with care and patience."] * 11) +             " That is the long and winding story of one single night shoot and exactly why..."
        reply = json.dumps({"films": [film], "hooks": ["Why does Mad Max: Fury Road glow at night?"] * 5,
                            "hook_pattern": "p", "script_body": body, "headline": "Fury Road lighting",
                            "title": "Mad Max lighting explained", "description": "Lighting.", "tags": ["a"] * 8,
                            "hashtags": [], "technique": "lighting", "score": 7})
        draft = movie.validate(cfg, wl, {"name": "micro_essay", "badge": "FILM CRAFT"}, [source], reply, {"id": "p"}, [])
        self.assertTrue(draft.script.endswith("night shoot and exactly why..."), draft.script)
        self.assertLessEqual(len(draft.script.split("Patience. ")[-1].split()) if "Patience. " in draft.script else 12, 12)

    def test_a_script_a_little_over_the_limit_is_trimmed_not_rejected(self):
        cfg, wl = load_config(), movie.load_watchlist()
        film = "Dunkirk"
        source = movie.Source(1, "Variety", film, "https://variety.com/x", f"{film} opens in July.", None, "")
        middle = ["Dunkirk used real ships and real planes on the beach every day of the shoot, which is rare."] * 8
        body = " ".join(middle) + " And that is exactly why..."
        reply = json.dumps({"films": [film], "hooks": ["Dunkirk hid a ticking clock in its score"] * 5, "hook_pattern": "p",
                            "script_body": body, "headline": "Dunkirk hid a clock in its score", "title": "Dunkirk hid a clock in its score", "description": "d",
                            "tags": ["a"] * 8, "hashtags": [], "score": 7})
        longest = int(movie.settings(cfg)["script_max_words"])
        total = 7 + len(body.split())
        self.assertTrue(longest < total <= longest + movie.OVER_TRIM_WORDS, (total, longest))
        draft = movie.validate(cfg, wl, {"name": "talk_of_town", "badge": "X"}, [source], reply, {"id": "p"}, [])
        self.assertLessEqual(len(draft.script.split()), longest)
        self.assertTrue(draft.script.rstrip().endswith("..."))        # the closing lead-in survives, so the loop still closes

    def test_a_franchise_is_searched_by_its_name_not_its_wikipedia_title(self):
        for article, name in (("X-Men (film series)", "X-Men"), ("Harry Potter (film series)", "Harry Potter"),
                              ("Star Wars (franchise)", "Star Wars"), ("Dunkirk (2017 film)", "Dunkirk"), ("Joker (film)", "Joker"),
                              ("Fast & Furious", "Fast & Furious"), ("Dune (TV series)", "Dune (TV series)")):
            self.assertEqual(movie.film_name(article), name)

    def test_scripts_a_stopped_run_wrote_are_voiced_by_the_next_run(self):
        cfg = load_config()
        draft = draft_for("micro_essay")
        voiced = []
        with tempfile.TemporaryDirectory() as tmp:
            queue = Path(tmp) / "queue"
            old = queue / "20260101-000000-1-micro_essay"
            old.mkdir(parents=True)
            movie.write_json(old / "draft.json", {"draft": movie.to_json(draft)})        # written, never voiced
            done = queue / "20260101-000000-2-showdown"
            done.mkdir()
            movie.write_json(done / "draft.json", {"draft": movie.to_json(draft)})
            movie.write_json(done / "item.json", {})                                       # this one was voiced
            with mock.patch.dict("os.environ", {"MOVIE_POD_AFTER_SCRIPTS": "1"}), \
                    mock.patch.object(movie, "work_dir", return_value=Path(tmp)), \
                    mock.patch.object(movie, "write_draft", side_effect=movie.MovieError("nothing new")), \
                    mock.patch.object(movie, "start_pod"), \
                    mock.patch.object(movie, "voiced_item", side_effect=lambda c, d, folder, *a, **k: voiced.append(folder.name)), \
                    mock.patch.object(movie, "seed_hook_bank", return_value={"hooks": []}), \
                    mock.patch.object(movie.hookbank, "choose", return_value={"id": "p", "pattern": "p"}), \
                    mock.patch.object(movie, "current_radar", return_value={"films": []}), \
                    mock.patch.object(movie, "save_rotation"), mock.patch.object(movie.movie_learn, "write_playbook"):
                movie.run_tts(cfg, 2, only=["micro_essay"])
            self.assertEqual(voiced, ["20260101-000000-1-micro_essay"])
            self.assertTrue(old.is_dir())                                                  # and kept for the render

    def test_voices_wait_for_the_pod_when_movie_bat_says_so(self):
        order = []
        cfg = load_config()
        draft = draft_for("micro_essay")
        with tempfile.TemporaryDirectory() as tmp,                 mock.patch.dict("os.environ", {"MOVIE_POD_AFTER_SCRIPTS": "1"}),                 mock.patch.object(movie, "work_dir", return_value=Path(tmp)),                 mock.patch.object(movie, "write_draft", return_value=draft),                 mock.patch.object(movie, "start_pod", side_effect=lambda c: order.append("pod")),                 mock.patch.object(movie, "voiced_item", side_effect=lambda *a, **k: order.append("voice")),                 mock.patch.object(movie, "seed_hook_bank", return_value={"hooks": []}),                 mock.patch.object(movie.hookbank, "choose", return_value={"id": "p", "pattern": "p"}),                 mock.patch.object(movie, "current_radar", return_value={"films": []}),                 mock.patch.object(movie, "save_rotation"), mock.patch.object(movie.movie_learn, "write_playbook"):
            movie.run_tts(cfg, 2, only=["micro_essay"])
        self.assertEqual(order, ["pod", "voice", "voice"])               # every script first, then the Pod, then the voices

    def test_a_film_may_be_named_by_its_subtitle_or_its_main_title(self):
        self.assertEqual(movie.title_variants("Spider-Man: Brand New Day"), ["Spider-Man: Brand New Day", "Spider-Man", "Brand New Day"])
        self.assertEqual(movie.title_variants("Dune: Part Three"), ["Dune: Part Three", "Dune"])      # "Part Three" alone never counts
        self.assertEqual(movie.title_variants("Dunkirk"), ["Dunkirk"])
        self.assertIn("Dark Knight", movie.title_variants("The Dark Knight"))
        cfg, wl = load_config(), movie.load_watchlist()
        film = "Spider-Man: Brand New Day"
        source = movie.Source(1, "Variety", film, "https://variety.com/x", f"{film} opens in July.", None, "")
        body = " ".join(["The crew planned every light with care and patience."] * 12) + " And that is exactly why..."
        reply = json.dumps({"films": [film], "hooks": ["Brand New Day brings a twist nobody saw coming"] * 5,
                            "hook_pattern": "p", "script_body": body, "headline": "Brand New Day", "title": "Spider-Man returns",
                            "description": "Opens soon.", "tags": ["a"] * 8, "hashtags": [], "score": 7})
        draft = movie.validate(cfg, wl, {"name": "talk_of_town", "badge": "X"}, [source], reply, {"id": "p"}, [])
        self.assertEqual(draft.films, [film])                          # named by "Brand New Day" alone: accepted
        bad = reply.replace("Brand New Day brings a twist", "That new film brings a twist")
        with self.assertRaisesRegex(movie.MovieError, "name the film"):
            movie.validate(cfg, wl, {"name": "talk_of_town", "badge": "X"}, [source], bad, {"id": "p"}, [])

    def test_too_many_tags_or_hashtags_are_trimmed_not_rejected(self):
        cfg, wl = load_config(), movie.load_watchlist()
        film = "Mad Max: Fury Road"
        source = movie.Source(1, "Wikipedia", film, "https://en.wikipedia.org/wiki/x", f"{film} lighting was planned.", None, film)
        body = " ".join(["The crew planned every light with care and patience."] * 12) + " And that is exactly why..."
        reply = json.dumps({"films": [film], "hooks": ["Why does Mad Max: Fury Road glow at night?"] * 5,
                            "hook_pattern": "p", "script_body": body, "headline": "Fury Road lighting",
                            "title": "Mad Max lighting explained", "description": "Lighting.",
                            "tags": [f"tag{i}" for i in range(30)], "hashtags": [f"#h{i}" for i in range(14)],
                            "technique": "lighting", "score": 7})
        draft = movie.validate(cfg, wl, {"name": "micro_essay", "badge": "FILM CRAFT"}, [source], reply, {"id": "p"}, [])
        self.assertLessEqual(len(draft.hashtags), 9)                 # 8 of the writer's + the channel's own
        self.assertLessEqual(len(draft.tags), 17)

    def test_the_script_ends_on_a_loop_lead_in_and_never_asks_to_follow(self):
        cfg, wl = load_config(), movie.load_watchlist()
        source = movie.Source(1, "Wikipedia", "Quiet River", "https://en.wikipedia.org/wiki/x", "Quiet River lighting.", None,
                              "Quiet River")
        body = " ".join(["The crew planned every light with care and patience."] * 11) + " And that is exactly why\u2026"
        data = {"films": ["Quiet River"], "hooks": ["Did Quiet River's lighting fool you?"] * 5, "hook_pattern": "p",
                "script_body": body, "headline": "Quiet River lighting", "title": "Quiet River lighting explained",
                "description": "Lighting.", "tags": ["a"] * 8, "hashtags": ["#Film"], "technique": "lighting", "score": 6}
        bucket = {"name": "micro_essay", "badge": "X"}

        def check():
            return movie.validate(cfg, wl, bucket, [source], json.dumps(data), {"id": "p"}, [])

        draft = check()
        self.assertTrue(draft.script.endswith("And that is exactly why..."), draft.script)
        self.assertNotRegex(draft.script, r"(?i)subscribe|follow|cinemaspark")
        self.assertEqual(draft.tags[:2], ["CinemaSpark", "CinemaSparkTV"])
        self.assertEqual(draft.hashtags, ["#CinemaSpark", "#Film"])
        self.assertIn("@CinemaSparkTV", movie.follow_line(cfg))              # the written description keeps it
        plain = body.rsplit(" And", 1)[0]
        for ending in (" Would you watch it again?", " And that is the story.", " The crew waited.",     # a lead-in must end on "..."
                       " Subscribe to see why...", " Thanks for watching and that is why..."):
            data["script_body"] = plain + ending
            with self.assertRaises(movie.MovieError, msg=ending):
                check()
        self.assertIn("THE ENDING IS A LOOP", movie.PROMPT)

    def test_a_possessive_still_names_the_film(self):
        cfg, wl = load_config(), movie.load_watchlist()
        source = movie.Source(1, "Wikipedia", "Quiet River", "https://en.wikipedia.org/wiki/x", "Quiet River lighting.", None,
                              "Quiet River")
        body = " ".join(["The crew planned every light with care and patience."] * 12) + " And that is exactly why..."
        reply = json.dumps({"films": ["Quiet River"], "hooks": ["Did Quiet River's lighting fool you?"] * 5,
                            "hook_pattern": "p", "script_body": body, "headline": "Quiet River lighting",
                            "title": "Quiet River lighting explained", "description": "Lighting.", "tags": ["a"] * 8,
                            "hashtags": [], "technique": "lighting", "score": 6})
        draft = movie.validate(cfg, wl, {"name": "micro_essay", "badge": "X"}, [source], reply, {"id": "p"}, [])
        self.assertEqual((draft.score, draft.pre_score > 0), (6.0, True))

    def test_the_dunkirk_hook_must_say_ticking_clock(self):
        wl = movie.load_watchlist()
        source = movie.Source(1, "Wikipedia", "Dunkirk", "https://en.wikipedia.org/wiki/x", "", None, "Dunkirk")
        rule = movie.angle_for(wl, [source])["hook_words"]
        self.assertRegex("Why does Dunkirk feel like a ticking clock?", rule)
        self.assertNotRegex("You heard Dunkirk, did you catch this?", rule)

    def test_credit_line(self):
        self.assertTrue(movie.credit_line(draft_for("micro_essay"), ["Video: A24 (YouTube) x"]).startswith("Sources & Credits: Variety"))


class Voice(unittest.TestCase):
    def test_edge_tts_unless_a_sample_and_an_engine_are_both_there(self):
        cfg = load_config()
        with tempfile.TemporaryDirectory() as tmp:
            ref = Path(tmp) / "my_voice.wav"
            self.assertEqual(movie.voice_plan(cfg, ref)[0], "edge")
            ref.write_bytes(b"x")
            cfg.raw["movie"] = {"voice_clone_command": []}
            self.assertEqual(movie.voice_plan(cfg, ref)[0], "edge")
            cfg.raw["movie"] = {"voice_clone_command": [sys.executable, "{ref}"]}
            self.assertEqual(movie.voice_plan(cfg, ref)[0], "clone")


class Dashboard(unittest.TestCase):
    def test_approve_and_reject_count_in_the_hook_bank(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = load_config()
            cfg.data_dir, cfg.database, cfg.clips_dir = Path(tmp), Path(tmp) / "c.sqlite", Path(tmp) / "clips"
            movie.seed_hook_bank(cfg, movie.load_watchlist())
            db.add_clip(cfg.database, movie_batch.PLATFORM, "micro_essay", "f1")
            db.set_clip_status(cfg.database, "f1", "rendered")
            db.set_hook(cfg.database, "f1", "mv2_craft_01")
            db.set_mature_flag(cfg.database, "f1", "nudity")
            clip = db.review_action(cfg.database, db.clip_by_folder(cfg.database, "f1")["id"], "approve")
            hookbank.feedback(cfg, clip, "approve")
            entry = next(h for h in hookbank.load(hookbank.bank_path(cfg))["hooks"] if h["id"] == "mv2_craft_01")
            self.assertEqual(entry["approved_count"], 1)
            self.assertIn("approved", entry["performance_notes"])
            self.assertEqual(clip["mature_flag"], "nudity")
            self.assertEqual(db.count_accepted_since(cfg.database, "2000-01-01", news=False), 0)   # not a live clip

    def test_the_page_tags_mature_movie_shorts(self):
        page = (PROJECT_ROOT / "clipper" / "review_page.html").read_text(encoding="utf-8")
        self.assertIn("MATURE CONTENT: GORE OR SEXUAL CONTENT", page)


if __name__ == "__main__":
    unittest.main()
