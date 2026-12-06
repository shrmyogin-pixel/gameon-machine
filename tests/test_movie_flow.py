"""Movie flow: lean writer budget, repeats skipped without a re-ask, leak flagging, sparse-feed catalog fallback.
No network, no Claude."""
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest import mock

from clipper import movie, movie_trends

NOW = datetime(2026, 12, 6, tzinfo=timezone.utc)


def cfg(**extra):
    return SimpleNamespace(raw={"movie": extra}, ai={"retries": 1}, news={"image_timeout": 5})


class Budget(unittest.TestCase):
    def test_default_is_three_and_two_buckets_get_five(self):
        self.assertEqual(movie.attempts_for(cfg(), "easter_eggs"), 3)
        self.assertEqual(movie.attempts_for(cfg(), "critic_consensus"), 5)
        self.assertEqual(movie.attempts_for(cfg(), "talk_of_town"), 5)

    def test_config_number_wins_for_every_bucket(self):
        self.assertEqual(movie.attempts_for(cfg(writer_attempts=2), "talk_of_town"), 2)
        self.assertEqual(movie.attempts_for(cfg(writer_attempts=0), "easter_eggs"), 1)
        self.assertEqual(movie.attempts_for(cfg(writer_attempts="x"), "easter_eggs"), 3)


class RepeatNote(unittest.TestCase):
    PAST = [{"film": "Pulp Fiction", "angle": "director_signature", "url": "", "hook": "x", "created": ""},
            {"film": "Heat", "angle": "showdown", "url": "", "hook": "y", "created": ""}]

    def test_lists_only_this_angles_films(self):
        note = movie.angle_repeat_note(self.PAST, "director_signature")
        self.assertIn("Pulp Fiction", note)
        self.assertNotIn("Heat", note)
        self.assertEqual(movie.angle_repeat_note(self.PAST, "easter_eggs"), "")
        self.assertEqual(movie.angle_repeat_note(self.PAST, "announcements_roundup"), "")


class WriterSkipsRepeatWithoutReask(unittest.TestCase):
    def test_a_repeat_costs_one_writer_call_per_source(self):
        wl = {"settings": {"film_repeat_days": 0}}
        bucket = {"name": "easter_eggs"}
        past = [{"film": "Heat", "angle": "easter_eggs", "url": "", "hook": "", "created": ""}]
        src = lambda i: movie.Source(1, "Wikipedia", f"Film {i}", f"https://en.wikipedia.org/wiki/F{i}", "t", None, f"Film {i}",
                                     {"why": ""})
        draft = SimpleNamespace(films=["Heat"], hook="Totally new words here today", sources=[src(0)], year="", verified={})
        calls = []
        with mock.patch.object(movie, "source_sets", side_effect=lambda *a, **k: iter([[src(i)] for i in range(6)])), \
                mock.patch.object(movie, "verify_film", return_value={}), \
                mock.patch.object(movie, "without_footage", return_value=set()), \
                mock.patch.object(movie, "build_prompt", return_value="p"), \
                mock.patch.object(movie, "work_dir", return_value=__import__("pathlib").Path(".")), \
                mock.patch("clipper.editor.call_claude", side_effect=lambda *a: calls.append(1) or "{}"), \
                mock.patch.object(movie, "validate", return_value=draft):
            with self.assertRaises(movie.MovieError):
                movie.write_draft(cfg(), wl, bucket, {"pattern": "p", "id": "i"}, [], {"films": []}, past)
        self.assertEqual(len(calls), 3)          # 3 sources, one call each: no second ask of a repeat


class Leaks(unittest.TestCase):
    def test_pattern(self):
        for t in ("Set photos reveal the villain", "Leaked script details for the sequel", "Insiders say Bond is reportedly cast",
                  "Behind-the-scenes look at the stunt", "Rumored plot of Doomsday"):
            self.assertTrue(movie_trends.LEAKS.search(t), t)
        for t in ("Box office tops $100 million", "Review: a quiet drama"):
            self.assertFalse(movie_trends.LEAKS.search(t), t)

    def test_leak_rows_newest_first_and_marked_by_build(self):
        rows = [{"title": "Set photos of Doomsday", "published": "2026-12-05T00:00:00+00:00"},
                {"title": "Box office record", "published": "2026-12-05T00:00:00+00:00"},
                {"title": "Leaked plot of Bond 26", "published": "2026-12-06T00:00:00+00:00"}]
        got = movie_trends.leak_rows(rows)
        self.assertEqual([r["title"] for r in got], ["Leaked plot of Bond 26", "Set photos of Doomsday"])

    def test_leak_note_in_prompt_only_for_leak_rows(self):
        self.assertIn("never state it as confirmed", movie.LEAK_NOTE)
        self.assertIn("reportedly", movie.LEAK_NOTE)


class SparseFallback(unittest.TestCase):
    def test_catalog_added_only_when_asked(self):
        wl = {"settings": {"catalog_fallback": False}}
        bucket = {"name": "easter_eggs", "films": ["Heat (film)"]}
        self.assertEqual(movie.trending_articles(wl, bucket, {"films": []}, NOW), [])
        got = movie.trending_articles(wl, bucket, {"films": []}, NOW, catalog=True)
        self.assertEqual([a for a, _ in got], ["Heat (film)"])

    def test_source_sets_uses_catalog_when_feeds_sparse(self):
        wl = {"settings": {}, "feeds": {}}
        bucket = {"name": "easter_eggs", "feeds": ["X"], "films": ["Heat (film)"]}
        seen = {}
        orig = movie.trending_articles

        def spy(wl_, b, radar, now=None, catalog=False):
            seen["catalog"] = catalog
            return orig(wl_, b, radar, now, catalog)
        with mock.patch.object(movie, "feed_sources", return_value=[]), \
                mock.patch.object(movie, "trending_articles", side_effect=spy), \
                mock.patch.object(movie, "article_source", return_value=None):
            list(movie.source_sets(cfg(), wl, bucket, {"films": []}))
        self.assertTrue(seen["catalog"])
        seen.clear()
        wl["settings"]["sparse_fallback"] = False
        with mock.patch.object(movie, "feed_sources", return_value=[]), \
                mock.patch.object(movie, "trending_articles", side_effect=spy), \
                mock.patch.object(movie, "article_source", return_value=None):
            list(movie.source_sets(cfg(), wl, bucket, {"films": []}))
        self.assertFalse(seen["catalog"])


class WatchlistShape(unittest.TestCase):
    def test_all_buckets_and_experiments_have_feeds(self):
        wl = movie.load_watchlist()
        names = [b["name"] for b in wl["buckets"]]
        self.assertIn("cinema_experiments", names)
        exp = next(b for b in wl["buckets"] if b["name"] == "cinema_experiments")
        self.assertTrue(exp["feeds"])
        for f in exp["feeds"]:
            self.assertIn(f, wl["feeds"])


if __name__ == "__main__":
    unittest.main()
