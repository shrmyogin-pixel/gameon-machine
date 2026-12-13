"""Token-burn fixes: a junk one-word skip is retried on the next model, and a source the writer refused is not paid for
again on the next run (dry runs included). No network, no Claude."""
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from clipper import movie

LINK = "https://en.wikipedia.org/wiki/Batman"


def cfg(**extra):
    return SimpleNamespace(raw={"movie": extra}, ai={"retries": 1, "writer": "auto"}, news={"image_timeout": 5})


def source(title):
    return movie.Source(1, "Wikipedia", title, f"https://en.wikipedia.org/wiki/{title.replace(' ', '_')}", "t", None, title,
                        {"why": ""})


class JunkSkips(unittest.TestCase):
    def test_junk_skips_are_not_usable_and_real_ones_are(self):
        for junk in ('{"skip": "no"}', '{"skip": "why"}', "prose", '{"skip": "not enough"}'):
            self.assertFalse(movie.usable_reply(junk), junk)
        self.assertTrue(movie.usable_reply('{"skip": "the source has no post-credits scene at all"}'))
        self.assertTrue(movie.usable_reply('{"films": ["x"], "hooks": []}'))

    def test_the_auto_writer_asks_with_that_test(self):
        with mock.patch("clipper.llm.ask", return_value="{}") as ask:
            movie.call_writer(cfg(), "p", Path("."))
        self.assertIs(ask.call_args.kwargs["accept"], movie.usable_reply)


class SkipMemory(unittest.TestCase):
    def test_roundtrip_expiry_and_per_bucket(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(movie, "work_dir", return_value=Path(tmp)):
            c = cfg()
            now = datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc)
            self.assertFalse(movie.recently_skipped(c, "showdown", LINK, now))
            movie.remember_skip(c, "showdown", LINK, now)
            self.assertTrue(movie.recently_skipped(c, "showdown", LINK, now + timedelta(hours=23)))
            self.assertFalse(movie.recently_skipped(c, "showdown", LINK, now + timedelta(hours=25)))
            self.assertFalse(movie.recently_skipped(c, "score_sound", LINK, now))

    def test_it_can_be_switched_off(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(movie, "work_dir", return_value=Path(tmp)):
            c = cfg(skip_memory_hours=0)
            movie.remember_skip(c, "showdown", LINK)
            self.assertFalse(movie.recently_skipped(c, "showdown", LINK))

    def test_a_refused_source_costs_one_call_then_none(self):
        wl = {"settings": {"film_repeat_days": 0}}
        calls = []
        sets = lambda *a, **k: iter([[source(f"Film {i}")] for i in range(3)])
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(movie, "work_dir", return_value=Path(tmp)), \
                mock.patch.object(movie, "source_sets", side_effect=sets), \
                mock.patch.object(movie, "verify_film", return_value={}), \
                mock.patch.object(movie, "without_footage", return_value=set()), \
                mock.patch.object(movie, "build_prompt", return_value="p"), \
                mock.patch("clipper.editor.call_claude", side_effect=lambda *a: calls.append(1) or "{}"), \
                mock.patch.object(movie, "validate", return_value=None):
            for run in (1, 2):
                with self.assertRaises(movie.MovieError):
                    movie.write_draft(cfg(), wl, {"name": "easter_eggs"}, {"pattern": "p", "id": "i"}, [], {"films": []}, [])
                if run == 1:
                    self.assertEqual(len(calls), 3)          # every source asked once and refused
        self.assertEqual(len(calls), 3)                      # the second run asked nobody


if __name__ == "__main__":
    unittest.main()
