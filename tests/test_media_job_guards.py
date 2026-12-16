"""media-job guardrails: banner / card stills, batch de-duplication, head-safe moves, loop ending, caption vs Subscribe
pill, script warnings, validation before a Pod, and the setup script. No network, no renders."""
import argparse
import contextlib
import io
import json
import logging
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import numpy as np
from PIL import Image

from clipper import media_job, movie_cli, smart_crop
from clipper.media_job import BatchLedger, Cut, Visual


def still(name, weak="", digest=""):
    return Visual(Path(name), "still", weak=weak, digest=digest)


class StillFilter(unittest.TestCase):
    def problem(self, pixels):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "x.png"
            Image.fromarray(pixels.astype(np.uint8)).save(path)
            return smart_crop.still_problem(path)

    def test_a_wide_banner(self):
        self.assertEqual(self.problem(np.random.RandomState(1).randint(0, 255, (400, 1600))), "banner")

    def test_a_logo_on_black(self):
        card = np.zeros((720, 1280))
        card[320:400, 500:780] = 255
        self.assertEqual(self.problem(card), "card")

    def test_an_ordinary_backdrop(self):
        self.assertEqual(self.problem(np.random.RandomState(2).randint(0, 255, (720, 1280))), "")

    def test_an_unreadable_file_is_not_an_error(self):
        self.assertEqual(smart_crop.still_problem(Path("does-not-exist.jpg")), "")

    def test_weak_stills_are_left_out_when_there_is_video(self):
        good, bad = still("02_a.jpg"), still("02_b.jpg", weak="banner")
        self.assertEqual(media_job.choose_stills([bad, good], True, None), [good])

    def test_weak_stills_come_back_when_there_is_nothing_else(self):
        bad = [still("02_a.jpg", weak="card"), still("02_b.jpg", weak="banner")]
        self.assertEqual(len(media_job.choose_stills(bad, False, None)), 2)


class BatchDeduplication(unittest.TestCase):
    def test_the_same_picture_under_another_name_is_not_shown_again(self):
        ledger = BatchLedger()
        media_job.plan_cuts([still("01_a.jpg", digest="same")], [90] * 3, 1, ledger)
        fresh = [still(f"02_{i}.jpg", digest=f"new{i}") for i in range(3)]
        cuts = media_job.plan_cuts([still("02_copy.jpg", digest="same"), *fresh], [90] * 6, 1, ledger)
        self.assertNotIn("same", {c.visual.digest for c in cuts})

    def test_an_already_used_picture_is_still_better_than_no_job(self):
        ledger = BatchLedger(shown={"same"})
        cuts = media_job.plan_cuts([still("02_copy.jpg", digest="same")], [90] * 3, 1, ledger)
        self.assertEqual(len(cuts), 3)

    def test_the_bumper_guard_does_not_move_a_cut_onto_a_used_slice(self):
        used = lambda t: 1.0 if 30 <= t <= 41 else 0.0
        clean = lambda v, start, length: start != 42
        out = media_job.clean_starts([42.0], 30, 60, 3.0, Visual(Path("t.mp4"), "video"), clean, used)
        self.assertEqual(out, [43.0])
        nearer_but_used = media_job.clean_starts([42.0], 30, 60, 3.0, Visual(Path("t.mp4"), "video"),
                                                 lambda v, s, l: s != 42, lambda t: 1.0 if 41 <= t <= 50 else 0.0)
        self.assertEqual(nearer_but_used, [40.0])

    def test_a_job_after_a_full_turn_does_not_replay_the_first_jobs_moves(self):
        ledger = BatchLedger()
        make = lambda tag: [still(f"01_{tag}{i}.jpg") for i in range(8)]
        first = media_job.plan_cuts(make("a"), [90] * 8, 0, ledger)
        second = media_job.plan_cuts(make("b"), [90] * 8, 0, ledger)
        self.assertNotEqual([c.motion for c in first], [c.motion for c in second])


class HeadSafety(unittest.TestCase):
    settings = smart_crop.settings(None)

    def plan(self, anchor):
        with mock.patch.object(smart_crop, "read_sample", return_value=anchor):
            return smart_crop._plan([np.zeros((270, 480), np.uint8)], [0.0], 1920, 1080, {**self.settings, "mode": "auto"})

    def test_a_face_sets_the_top_of_its_headroom(self):
        self.assertAlmostEqual(self.plan(smart_crop.Anchor("face", 0.5, 0.20, 0.20)).detail["safe_top"], 0.10, places=3)

    def test_motion_alone_sets_no_limit(self):
        self.assertNotIn("safe_top", self.plan(smart_crop.Anchor("motion", 0.5)).detail)

    def test_a_body_without_a_face_stays_in_a_narrow_sources_window(self):
        body = [smart_crop.Anchor("person", 0.5, 0.08, 0.8)]
        self.assertLess(smart_crop.headroom_y(body, 3000, 1920, 0.5), (3000 - 1920) // 2)

    def vf(self, plan):
        cut = Cut(still("01_a.jpg"), motion=6, frames=90)
        with mock.patch.object(media_job, "_smart_still_crop", return_value=plan), \
                mock.patch.object(media_job, "_ffmpeg") as ff:
            media_job.render_cut(None, cut, Path("out.mp4"))
        args = ff.call_args[0][1]
        return args[args.index("-vf") + 1]

    def test_the_ken_burns_move_is_clamped_to_it(self):
        plan = smart_crop.CropPlan("face", "crop=608:1080:x=0:y=0", {"safe_top": 0.04})
        self.assertIn(",ih*0.0400)", self.vf(plan))

    def test_no_subject_leaves_the_move_alone(self):
        self.assertNotIn("min(", self.vf(None).split("zoompan")[1])

    def test_a_smart_crop_ffmpeg_refuses_is_retried_centred(self):
        cut = Cut(Visual(Path("01_t.mp4"), "video", 60.0, width=1920, height=1080), start=10.0, frames=90)
        with mock.patch.object(media_job, "_smart_video_crop", return_value="crop=BROKEN"), \
                mock.patch.object(media_job, "_ffmpeg", side_effect=[media_job.RenderError("bad filter"), None]) as ff:
            media_job.render_cut(None, cut, Path("out.mp4"))
        self.assertEqual(ff.call_count, 2)
        self.assertNotIn("BROKEN", " ".join(map(str, ff.call_args[0][1])))
        self.assertEqual(cut.crop, "center")


class LoopEnding(unittest.TestCase):
    def test_the_music_has_only_a_declick_at_the_end(self):
        with mock.patch.object(media_job.music, "ensure_music", return_value=[]), \
                mock.patch.object(media_job.music, "pick_track", return_value={"path": Path("m.mp3")}), \
                mock.patch("clipper.worker.probe_duration", return_value=120.0), \
                mock.patch.object(media_job, "_ffmpeg") as ff:
            media_job.mix_audio(None, Path("v.wav"), 30.0, "slug", Path("o.wav"))
        args = ff.call_args[0][1]
        graph = args[args.index("-filter_complex") + 1]
        self.assertIn("afade=t=out:st=29.970:d=0.03", graph)
        self.assertIn("volume=0.12", graph)

    def test_the_video_ends_within_one_frame_of_the_last_word(self):
        class Stop(Exception):
            pass
        for spoken in (26.301, 31.999, 40.0):
            seen = []

            def plan(total):
                seen.append(total)
                raise Stop

            with tempfile.TemporaryDirectory() as tmp:
                Path(tmp, "job.json").write_text(json.dumps({"slug": "s", "badge": "X", "script": "Hi."}), encoding="utf-8")
                with mock.patch.object(media_job, "gather_assets"), \
                        mock.patch.object(media_job, "load_visuals", return_value=[]), \
                        mock.patch.object(media_job, "build_voice", return_value=(Path("v.wav"), [], spoken, "test")), \
                        mock.patch.object(media_job, "loudnorm_voice"), \
                        mock.patch.object(media_job, "mix_audio", return_value=None), \
                        mock.patch.object(media_job, "trim_mix", return_value=0.0), \
                        mock.patch.object(media_job, "plan_frames", plan), \
                        mock.patch.object(media_job.log, "exception"):
                    media_job.run_job(None, Path(tmp))
            self.assertGreaterEqual(seen[0], spoken - 0.001)
            self.assertLess(seen[0] - spoken, 1 / media_job.FPS + 0.001)


class VoiceTrim(unittest.TestCase):
    RATE = 48000

    def take(self, tmp, noise_db):
        """0.3 s of noise (or digital silence), 1 s of loud tone, 0.3 s of noise again."""
        import wave
        rs = np.random.RandomState(7)
        n = int(1.6 * self.RATE)
        x = np.zeros(n) if noise_db is None else rs.uniform(-1, 1, n) * 10 ** (noise_db / 20)
        a, b = int(0.3 * self.RATE), int(1.3 * self.RATE)
        x[a:b] += 0.8 * np.sin(2 * np.pi * 220 * np.arange(b - a) / self.RATE + np.pi / 2)
        path = Path(tmp) / "raw.wav"
        with wave.open(str(path), "wb") as f:
            f.setnchannels(1)
            f.setsampwidth(2)
            f.setframerate(self.RATE)
            f.writeframes((x * 32767).astype(np.int16).tobytes())
        return path

    def test_a_clean_take_keeps_the_fixed_threshold(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(media_job.silence_threshold(self.take(tmp, None)), -50)

    def test_a_noisy_take_gets_a_threshold_above_its_noise(self):
        with tempfile.TemporaryDirectory() as tmp:
            threshold = media_job.silence_threshold(self.take(tmp, -46))
        self.assertGreater(threshold, -46)
        self.assertLess(threshold, -30)

    def test_the_threshold_never_comes_close_to_speech(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertLess(media_job.silence_threshold(self.take(tmp, -20)), -30)

    def test_the_word_offset_is_where_speech_starts_not_where_noise_does(self):
        with tempfile.TemporaryDirectory() as tmp:
            raw = self.take(tmp, -46)
            self.assertLess(media_job._lead_removed(raw, -50), 0.02)                     # the bug
            self.assertAlmostEqual(media_job._lead_removed(raw, media_job.silence_threshold(raw)), 0.3, delta=0.02)

    @unittest.skipUnless(shutil.which("ffmpeg"), "needs ffmpeg")
    def test_ffmpeg_trims_the_noise_from_both_ends(self):
        with tempfile.TemporaryDirectory() as tmp:
            raw, out = self.take(tmp, -46), Path(tmp) / "trimmed.wav"
            chain = media_job.silence_chain(media_job.silence_threshold(raw))
            subprocess.run(["ffmpeg", "-v", "error", "-i", str(raw), "-af", chain, "-c:a", "pcm_s16le", str(out)],
                           check=True, timeout=60)
            data, rate = media_job._read_wav(out)
        self.assertAlmostEqual(len(data) / rate, 1.0, delta=0.05)


class CaptionsAndPill(unittest.TestCase):
    cfg = SimpleNamespace(raw={})
    words = [[1.0, 1.5, "EARLY"], [1.5, 2.0, "WORDS"], [2.0, 2.6, "HERE."],
             [28.0, 28.6, "LATE"], [28.6, 29.2, "LOOP"], [29.2, 29.9, "LINE"]]

    def captions(self, subscribe):
        ass = media_job.build_ass(self.cfg, "B", self.words, 30.0, subscribe)
        return [line for line in ass.splitlines() if ",Cap," in line and line.startswith("Dialogue")]

    def test_captions_move_up_while_the_pill_is_on_screen(self):
        lines = self.captions(True)
        self.assertTrue(all(f"\\pos(540,{media_job.CTA_CAPTION_Y})" in x for x in lines if "LATE" in x))
        self.assertTrue(all(f"\\pos(540,{media_job.CAPTION_Y})" in x for x in lines if "EARLY" in x))

    def test_a_line_that_straddles_the_pills_arrival_moves_as_a_whole(self):
        line = [f"Dialogue: 1,0:00:26.{a},0:00:27.{b},Cap,,0,0,0,,{{\\an5\\pos(540,1114)}}SAME WORDS"
                for a, b in (("10", "00"), ("50", "40"))]
        out = media_job.captions_above_pill(line, 27.0)
        self.assertTrue(all("\\pos(540,1040)" in x for x in out))

    def test_the_reels_version_never_moves_its_captions(self):
        self.assertTrue(all(f"\\pos(540,{media_job.CAPTION_Y})" in x for x in self.captions(False)))


class ScriptWarnings(unittest.TestCase):
    def warn(self, script, badge="CINEMA SPARK"):
        return media_job.script_warnings({"script": script, "badge": badge})

    def test_95_words_is_fine_and_96_warns(self):
        self.assertEqual(self.warn(" ".join(["word"] * 95)), [])
        self.assertIn("96 words", self.warn(" ".join(["word"] * 96))[0])

    def test_unlabelled_speculation_warns(self):
        self.assertIn("unlabelled", self.warn("Insiders say Doom might be Tony Stark.")[0])

    def test_labelled_speculation_does_not(self):
        self.assertEqual(self.warn("One fan theory says Doom might be Tony Stark."), [])
        self.assertEqual(self.warn("He is reportedly set to return."), [])

    def test_a_theory_badge_over_a_script_told_as_fact(self):
        self.assertIn("THEORY", self.warn("Captain America caused the multiverse collapse.", "MARVEL THEORY")[0])

    def test_a_plain_factual_script(self):
        self.assertEqual(self.warn("Die Hard was filmed in Fox Plaza."), [])


class BadgeFailsClosed(unittest.TestCase):
    def test_one_failed_lookup_beside_an_upcoming_film_loses_the_badge(self):
        def tmdb(path, params):
            if path.endswith("/2"):
                raise OSError("timeout")
            return {"title": "New", "release_date": "2999-01-01"}
        job = {"badge": "TRAILER BREAKDOWN", "sources": ["https://www.themoviedb.org/movie/1", "https://www.themoviedb.org/movie/2"]}
        with mock.patch.object(media_job, "get_env_key", return_value="k"), mock.patch("clipper.movie_media._tmdb", tmdb):
            self.assertEqual(media_job.enforce_badge(job)[0], "CINEMA SPARK")

    def test_a_metadata_rewrite_keeps_the_badge_the_render_used(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "job.json").write_text(json.dumps({"slug": "s", "badge": "TRAILER BREAKDOWN", "script": "x"}), encoding="utf-8")
            Path(tmp, "plan.json").write_text(json.dumps({"badge": "CINEMA SPARK"}), encoding="utf-8")
            with mock.patch.object(media_job, "write_metadata") as write, \
                    mock.patch.object(media_job, "track_for", return_value=None):
                media_job.backfill_metadata(None, Path(tmp))
        self.assertEqual(write.call_args[0][2]["badge"], "CINEMA SPARK")


class ValidationBeforeThePod(unittest.TestCase):
    def test_a_mistyped_job_dir_never_reaches_the_pod(self):
        args = argparse.Namespace(command="media-job", job_dir=["no/such/job"], metadata_only=False, voice="auto", runpod="on")
        logger = logging.getLogger("test-media-job-guards")
        out = io.StringIO()
        with mock.patch.object(media_job, "pod") as pod, mock.patch.object(media_job, "wants_pod") as wants, \
                contextlib.redirect_stdout(out):
            code = movie_cli.run(None, args, logger)
        logger.handlers.clear()
        self.assertEqual(code, 1)
        pod.assert_not_called()
        wants.assert_not_called()
        self.assertIn("nothing was started", out.getvalue())


@unittest.skipUnless(shutil.which("powershell"), "Windows PowerShell only")
class SetupScript(unittest.TestCase):
    def test_existing_job_folders_are_left_byte_for_byte(self):
        script = Path(__file__).resolve().parents[1] / "media_jobs_setup.ps1"
        with tempfile.TemporaryDirectory() as tmp:
            shutil.copy(script, tmp)
            kept = Path(tmp) / "media_jobs" / "dune-1-2-recap"
            kept.mkdir(parents=True)
            (kept / "job.json").write_bytes(b"my edited job")
            done = subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
                                   str(Path(tmp) / script.name)], capture_output=True, text=True, timeout=120)
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertEqual({p.name: p.read_bytes() for p in kept.iterdir()}, {"job.json": b"my edited job"})
            self.assertTrue((Path(tmp) / "media_jobs" / "gxk-supernova-timeline" / "job.json").is_file())


if __name__ == "__main__":
    unittest.main()
