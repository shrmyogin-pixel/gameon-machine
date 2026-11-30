"""Movie mode: movie.bat arguments and order, 9-bucket round-robin, the under-58 s cap, muted source video, source checks,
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

from clipper import db, hookbank, movie, movie_batch, videosearch
from clipper.cli import main
from clipper.config import PROJECT_ROOT, load_config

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
        for f in ("movie.bat", "movie9.bat"):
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
        self.calls = [json.loads(ln[6:ln.rindex(" ")]) for ln in lines if ln.startswith("start ")]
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

    def test_default_is_three_and_each_step_finishes_before_the_next(self):
        self.assertEqual(self.run_bat(), 0)
        self.assertEqual([c[0] for c in self.calls], ["doctor", "movie-tts", "movie-batch", "movie-qa"])
        self.assertEqual(self.option("movie-tts", "--count"), "3")
        self.assertLess(self.lines.index("end movie-tts"), next(i for i, ln in enumerate(self.lines) if '"movie-batch"' in ln))
        self.assertLess(self.lines.index("end movie-batch"), next(i for i, ln in enumerate(self.lines) if '"movie-qa"' in ln))
        batch = next(c for c in self.calls if c[0] == "movie-batch")
        self.assertEqual(self.option("movie-batch", "--max-renders"), "1")
        self.assertEqual(self.option("movie-batch", "--max-seconds"), "58")
        self.assertIn("--mute-source", batch)
        self.assertIn("--autopost-false", batch)
        self.assertEqual(self.priority["movie-batch"], 0x4000)                  # BELOW_NORMAL_PRIORITY_CLASS

    def test_counts(self):
        for args, want in ((["9"], "9"), (["all"], "9"), (["FULL"], "9"), (["5"], "5")):
            self.assertEqual(self.run_bat(*args), 0, args)
            self.assertEqual(self.option("movie-tts", "--count"), want, args)
            self.assertNotIn(args[0], self.calls[1][self.calls[1].index("--hook-bank") + 2:], args)
        self.assertEqual(self.run_bat(name="movie9.bat"), 0)
        self.assertEqual(self.option("movie-batch", "--count"), "9")

    def test_bad_counts_run_nothing(self):
        for bad in ("0", "10", "abc"):
            self.assertEqual(self.run_bat(bad), 2, bad)
            self.assertEqual(self.calls, [])

    def test_flags_pass_through_with_or_without_a_count(self):
        self.assertEqual(self.run_bat("--bucket", "micro_essay"), 0)
        for command in ("movie-tts", "movie-batch"):
            self.assertEqual(self.option(command, "--count"), "3")
            self.assertEqual(self.option(command, "--bucket"), "micro_essay")
        self.assertEqual(self.run_bat("2", "--bucket", "easter_eggs"), 0)
        self.assertEqual(self.option("movie-batch", "--count"), "2")
        self.assertEqual(self.option("movie-batch", "--bucket"), "easter_eggs")

    def test_dry_run_never_renders(self):
        self.assertEqual(self.run_bat("--dry-run"), 0)
        self.assertEqual([c[0] for c in self.calls], ["doctor", "movie-tts"])
        self.assertIn("--dry-run", self.calls[1])

    def test_a_failed_step_stops_the_run(self):
        self.assertEqual(self.run_bat(FAIL_MOVIE_TTS="1"), 4)
        self.assertEqual([c[0] for c in self.calls], ["doctor", "movie-tts"])
        self.assertEqual(self.run_bat(FAIL_MOVIE_BATCH="1"), 5)          # /WAIT: the render's exit code is seen
        self.assertNotIn("movie-qa", [c[0] for c in self.calls])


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

    def test_nine_distinct_buckets_one_each(self):
        names = [b["name"] for b in movie.plan_slots(self.wl["buckets"], 9)]
        self.assertEqual(names, list(movie.BUCKET_NAMES))
        self.assertEqual(len(movie.plan_slots(self.wl["buckets"], 3)), 3)
        self.assertEqual(len(movie.plan_slots(self.wl["buckets"], 50)), 9)

    def test_bucket_filter(self):
        self.assertEqual([b["name"] for b in movie.plan_slots(self.wl["buckets"], 3, ["ending_explained"])], ["ending_explained"])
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
        self.assertTrue(2.0 <= 45.0 / clips <= 3.5)

    def test_ten_clips_are_padded_so_no_cut_exceeds_three_and_a_half_seconds(self):
        mode, clips, stills = movie_batch.plan_cuts(50.0, 10, 22)
        self.assertEqual((mode, clips), ("video", 10))
        self.assertTrue(2.0 <= 50.0 / (clips + stills) <= 3.5)

    def test_stills_only(self):
        self.assertEqual(movie_batch.plan_cuts(45.0, 4, 22), ("photo", 0, 22))
        with self.assertRaises(movie.MovieError):
            movie_batch.plan_cuts(45.0, 9, 19)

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
            movie.write_json(item / "item.json", {"draft": movie.to_json(draft), "words": [], "duration": 57.8, "voice": "x"})
            with mock.patch("clipper.news_render.render_news_video") as render:
                with self.assertRaisesRegex(movie.MovieError, "not under"):
                    movie_batch.render_short(cfg, wl, item, 120)             # asking for more does not raise the cap
            render.assert_not_called()

    def test_voiceover_over_the_cap_is_refused(self):
        cfg = load_config()
        with tempfile.TemporaryDirectory() as tmp, mock.patch("clipper.news.synthesize", return_value="v"), \
                mock.patch("clipper.worker.probe_duration", return_value=60.0), \
                mock.patch("clipper.news.get_words", return_value=([[0, 1, "a"]], "estimated")), \
                mock.patch("clipper.pacing.tighten", side_effect=lambda c, m, w, d: (w, d, 0.0)):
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

    def test_letterbox_bars_are_cropped(self):
        import cv2
        import numpy as np
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "c.mp4"
            out = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*"mp4v"), 10, (320, 240))
            frame = np.zeros((240, 320, 3), np.uint8)
            frame[40:200] = 180
            for _ in range(50):
                out.write(frame)
            out.release()
            w, h, x, y = map(int, movie_batch.black_bars(path)[5:].split(":"))
            self.assertEqual((w, x), (320, 0))
            self.assertTrue(abs(h - 160) <= 4 and abs(y - 40) <= 4)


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
        body = " ".join(["The crew planned every light with care and patience."] * 12) + " Would you notice it?"
        reply = json.dumps({"films": [film], "hooks": ["Why does Mad Max: Fury Road glow at night?"] * 5,
                            "hook_pattern": "p", "script_body": body, "headline": "Fury Road lighting",
                            "title": "Mad Max lighting explained", "description": "Lighting.", "tags": ["a"] * 8,
                            "hashtags": [], "technique": "lighting"})
        draft = movie.validate(cfg, wl, {"name": "micro_essay", "badge": "FILM CRAFT"}, [source], reply, {"id": "p"}, [])
        self.assertEqual(draft.films, [film])
        with self.assertRaisesRegex(movie.MovieError, "already used"):
            movie.validate(cfg, wl, {"name": "micro_essay", "badge": "X"}, [source], reply, {"id": "p"}, ["why does"])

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
            db.set_hook(cfg.database, "f1", "mv_craft_01")
            db.set_mature_flag(cfg.database, "f1", "nudity")
            clip = db.review_action(cfg.database, db.clip_by_folder(cfg.database, "f1")["id"], "approve")
            hookbank.feedback(cfg, clip, "approve")
            entry = next(h for h in hookbank.load(hookbank.bank_path(cfg))["hooks"] if h["id"] == "mv_craft_01")
            self.assertEqual(entry["approved_count"], 1)
            self.assertIn("approved", entry["performance_notes"])
            self.assertEqual(clip["mature_flag"], "nudity")
            self.assertEqual(db.count_accepted_since(cfg.database, "2000-01-01", news=False), 0)   # not a live clip

    def test_the_page_tags_mature_movie_shorts(self):
        page = (PROJECT_ROOT / "clipper" / "review_page.html").read_text(encoding="utf-8")
        self.assertIn("MATURE CONTENT: GORE OR SEXUAL CONTENT", page)


if __name__ == "__main__":
    unittest.main()
