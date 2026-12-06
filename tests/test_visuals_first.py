"""Visuals first: a film's clips and stills are gathered and frame-checked BEFORE the script is written or voiced, kept for
the render, and a film that cannot be illustrated costs no writer call. No network, no Claude."""
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from clipper import movie, movie_batch
from clipper.movie import MovieError


def source(film="Dunkirk"):
    return movie.Source(1, "Wikipedia", film, "https://en.wikipedia.org/wiki/Dunkirk_(2017_film)", "t", None, film, {"why": ""})


class Files(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.cfg = SimpleNamespace(data_dir=self.root, raw={"movie": {}}, news={"image_timeout": 5}, ai={"retries": 1})

    def items(self, folder, clips, stills):
        folder.mkdir(parents=True, exist_ok=True)
        out = []
        for kind, n, prefix in (("clip", clips, "news_video_"), ("still", stills, "news_image_")):
            rows = []
            for i in range(1, n + 1):
                f = folder / f"{prefix}{i}.{'mp4' if kind == 'clip' else 'jpg'}"
                f.write_bytes(b"x")
                rows.append({"file": f, "url": f"u{i}", "credit": "c", "kind": "topic", "film": 0})
            out.append(rows)
        return out


class SaveAndLoad(Files):
    def test_round_trip_copies_the_files_into_the_shorts_folder(self):
        folder = movie_batch.visuals_dir(self.cfg, "Dunkirk", "2017")
        clips, stills = self.items(folder, 3, 2)
        movie_batch.save_visuals(folder, clips, stills, True, ["poster"])
        short = self.root / "short"
        short.mkdir()
        got = movie_batch.load_visuals(self.cfg, "Dunkirk", "2017", short)
        self.assertEqual((len(got[0]), len(got[1]), got[2], got[3]), (3, 2, True, ["poster"]))
        self.assertTrue(all(Path(r["file"]).parent == short and Path(r["file"]).is_file() for r in got[0] + got[1]))
        self.assertEqual(got[0][0]["credit"], "c")                    # the credit travels with the clip

    def test_nothing_gathered_or_a_missing_file_gives_none(self):
        self.assertIsNone(movie_batch.load_visuals(self.cfg, "Nobody", "1999"))
        folder = movie_batch.visuals_dir(self.cfg, "Dunkirk", "2017")
        clips, stills = self.items(folder, 2, 1)
        movie_batch.save_visuals(folder, clips, stills, True, [])
        clips[0]["file"].unlink()
        self.assertIsNone(movie_batch.load_visuals(self.cfg, "Dunkirk", "2017"))

    def test_old_visuals_are_not_reused_and_are_swept(self):
        folder = movie_batch.visuals_dir(self.cfg, "Dunkirk", "2017")
        clips, stills = self.items(folder, 2, 1)
        movie_batch.save_visuals(folder, clips, stills, True, [])
        data = movie._read_json(folder / "manifest.json", {})
        data["at"] = (datetime.now(timezone.utc) - timedelta(hours=movie_batch.VISUALS_HOURS + 1)).isoformat()
        movie.write_json(folder / "manifest.json", data)
        self.assertIsNone(movie_batch.load_visuals(self.cfg, "Dunkirk", "2017"))
        old = datetime.now().timestamp() - 3600 * (movie_batch.VISUALS_HOURS + 2)
        import os
        os.utime(folder, (old, old))
        movie_batch._sweep_visuals(self.cfg)
        self.assertFalse(folder.exists())

    def test_drop_removes_the_gathered_folder(self):
        folder = movie_batch.visuals_dir(self.cfg, "Dunkirk", "2017")
        self.items(folder, 1, 1)
        movie_batch.drop_visuals(self.cfg, "Dunkirk", "2017")
        self.assertFalse(folder.exists())


class Prepare(Files):
    def run_prepare(self, clips, stills, clip_error=None):
        folder = movie_batch.visuals_dir(self.cfg, "Dunkirk", "2017")

        def get_clips(cfg, wl, draft, f, need):
            if clip_error:
                raise clip_error
            return self.items(f, clips, 0)[0]

        def get_stills(cfg, wl, draft, f, need, c):
            return self.items(f, 0, stills)[1]
        with mock.patch.object(movie_batch, "collect_clips", side_effect=get_clips), \
                mock.patch.object(movie_batch, "collect_stills", side_effect=get_stills), \
                mock.patch.object(movie_batch, "screen", side_effect=lambda cfg, d, items, f, kept=(): (items, [])), \
                mock.patch("clipper.render.has_audio", return_value=False):
            return movie_batch.prepare_visuals(self.cfg, {}, source(), "Dunkirk", "2017"), folder

    def test_enough_visuals_are_kept_for_the_render(self):
        (ok, why), folder = self.run_prepare(clips=6, stills=8)
        self.assertEqual((ok, why), (True, ""))
        self.assertTrue((folder / "manifest.json").is_file())
        clips, stills, *_ = movie_batch.load_visuals(self.cfg, "Dunkirk", "2017")
        self.assertEqual((len(clips), len(stills)), (6, 8))

    def test_too_few_is_refused_and_leaves_nothing_behind(self):
        (ok, why), folder = self.run_prepare(clips=2, stills=2)         # Dunkirk on 6 Dec: 2 clips and 2 stills
        self.assertFalse(ok)
        self.assertIn("need", why)
        self.assertFalse(folder.exists())

    def test_a_failing_search_lets_the_film_through(self):
        (ok, why), folder = self.run_prepare(clips=0, stills=0, clip_error=RuntimeError("network"))
        self.assertTrue(ok)
        self.assertFalse(folder.exists())

    def test_an_earlier_gather_is_reused_without_searching_again(self):
        self.run_prepare(clips=6, stills=8)
        with mock.patch.object(movie_batch, "collect_clips", side_effect=AssertionError("searched again")):
            self.assertEqual(movie_batch.prepare_visuals(self.cfg, {}, source(), "Dunkirk", "2017"), (True, ""))


class WriterGate(unittest.TestCase):
    def run_draft(self, enough, flag=True, film=""):
        cfg = SimpleNamespace(raw={"movie": {"visuals_first": flag}}, ai={"retries": 0}, news={"image_timeout": 5})
        wl = {"settings": {"film_repeat_days": 0}}
        writer, noted = [], []
        with mock.patch.object(movie, "source_sets", side_effect=lambda *a, **k: iter([[source()]])), \
                mock.patch.object(movie, "verify_film", return_value={}), \
                mock.patch.object(movie, "without_footage", return_value=set()), \
                mock.patch.object(movie, "source_gap", return_value=""), \
                mock.patch.object(movie, "duplicate_of", return_value=""), \
                mock.patch.object(movie, "work_dir", return_value=Path(tempfile.gettempdir())), \
                mock.patch.object(movie, "remember_skip"), mock.patch.object(movie, "recently_skipped", return_value=False), \
                mock.patch.object(movie, "note_no_footage", side_effect=lambda c, f: noted.append(f)), \
                mock.patch.object(movie, "build_prompt", return_value="p"), \
                mock.patch.object(movie, "call_writer", side_effect=lambda *a, **k: writer.append(1) or "{}"), \
                mock.patch.object(movie, "validate", side_effect=MovieError("x")), \
                mock.patch.object(movie_batch, "prepare_visuals", return_value=(enough, "only 2 clip(s) and 2 still(s): need 11 visuals")) as prep:
            with self.assertRaises(MovieError):
                movie.write_draft(cfg, wl, {"name": "practical_stunts"}, {"pattern": "p", "id": "i"}, [], {"films": []}, [], film)
        return len(writer), noted, prep.call_count

    def test_a_film_that_cannot_be_illustrated_is_noted_and_checked_once(self):
        calls, noted, prepared = self.run_draft(enough=False)         # the check runs beside the writer
        self.assertEqual(prepared, 1)
        self.assertEqual(noted, ["Dunkirk"])                          # and is passed over for the next day

    def test_a_good_script_for_a_film_without_footage_is_dropped(self):
        cfg = SimpleNamespace(raw={"movie": {"visuals_first": True}}, ai={"retries": 0}, news={"image_timeout": 5})
        draft = SimpleNamespace(films=["Dunkirk"], hook="h", sources=[], year="2017", verified={}, score=1.0)
        with mock.patch.object(movie, "source_sets", side_effect=lambda *a, **k: iter([[source()]])),                 mock.patch.object(movie, "verify_film", return_value={}),                 mock.patch.object(movie, "without_footage", return_value=set()),                 mock.patch.object(movie, "source_gap", return_value=""),                 mock.patch.object(movie, "duplicate_of", return_value=""),                 mock.patch.object(movie, "work_dir", return_value=Path(tempfile.gettempdir())),                 mock.patch.object(movie, "remember_skip"), mock.patch.object(movie, "recently_skipped", return_value=False),                 mock.patch.object(movie, "note_no_footage"), mock.patch.object(movie, "build_prompt", return_value="p"),                 mock.patch.object(movie, "call_writer", return_value="{}"), mock.patch.object(movie, "validate", return_value=draft),                 mock.patch.object(movie_batch, "prepare_visuals", return_value=(False, "only 1 clip")):
            with self.assertRaisesRegex(MovieError, "only 1 clip"):
                movie.write_draft(cfg, {"settings": {"film_repeat_days": 0}}, {"name": "practical_stunts"},
                                  {"pattern": "p", "id": "i"}, [], {"films": []}, [], "")

    def test_a_film_with_enough_footage_goes_to_the_writer(self):
        calls, noted, _ = self.run_draft(enough=True)
        self.assertGreaterEqual(calls, 1)
        self.assertEqual(noted, [])

    def test_off_by_default_and_never_for_a_film_chosen_by_hand(self):
        self.assertEqual(self.run_draft(enough=False, flag=False)[2], 0)
        self.assertEqual(self.run_draft(enough=False, film="Dunkirk (2017 film)")[2], 0)


class Config(unittest.TestCase):
    def test_switched_on_in_config_toml(self):
        from clipper.config import load_config
        self.assertIs(movie.settings(load_config())["visuals_first"], True)


if __name__ == "__main__":
    unittest.main()
