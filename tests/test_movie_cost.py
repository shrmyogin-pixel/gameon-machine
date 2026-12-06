"""Cost-first movie fixes: per-bucket catalog fallback, source gate before any lookup, no pointless re-asks, the hard
7-Short cap across refills, writer length guidance, and the filming_locations / quote_origins buckets. No network, no Claude."""
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from clipper import movie, movie_batch
from clipper.config import load_config

LIVE = ("critic_consensus", "audience_split", "micro_essay", "aged_audit", "ending_explained")


def source(text="t", title="Film"):
    return movie.Source(1, "Wikipedia", title, "https://en.wikipedia.org/wiki/F", text, None, title, {"why": ""})


def cfg(retries=1):
    return SimpleNamespace(raw={"movie": {}}, ai={"retries": retries}, news={"image_timeout": 5})


class CatalogFallback(unittest.TestCase):
    def setUp(self):
        self.wl = movie.load_watchlist()
        self.by = {b["name"]: b for b in self.wl["buckets"]}

    def test_live_buckets_keep_trending_and_enable_their_list(self):
        for name in LIVE:
            self.assertIs(self.by[name]["trending"], True, name)
            self.assertIs(self.by[name]["catalog_fallback"], True, name)
            self.assertGreaterEqual(len(self.by[name]["films"]), 3, name)
        self.assertFalse(self.wl["settings"]["catalog_fallback"])       # every other bucket is unchanged

    def test_list_fills_in_when_the_radar_has_nothing(self):
        got = movie.trending_articles(self.wl, self.by["critic_consensus"], {"films": []})
        self.assertEqual([a for a, _ in got], self.by["critic_consensus"]["films"])
        self.assertEqual(movie.trending_articles(self.wl, self.by["easter_eggs"], {"films": []}), [])

    def test_trending_film_comes_first_then_the_list(self):
        film = {"article": "Hot Film", "year": "2020", "title": "Hot Film", "parts": {"velocity": 1.0, "recency": 1.0, "buzz": 1.0}}
        with mock.patch.object(movie.movie_trends, "describe", return_value="trending"):
            got = movie.trending_articles(self.wl, self.by["aged_audit"], {"films": [film]})
        self.assertEqual(got[0][0], "Hot Film")
        self.assertEqual([a for a, _ in got[1:]], self.by["aged_audit"]["films"])


class CheapGateFirst(unittest.TestCase):
    def run_draft(self, text, validate_error=None, retries=1, bucket="critic_consensus"):
        wl = {"settings": {"film_repeat_days": 0}}
        calls, lookups = [], []
        srcs = lambda *a, **k: iter([[source(text, f"Film {i}")] for i in range(3)])
        with mock.patch.object(movie, "source_sets", side_effect=srcs), \
                mock.patch.object(movie, "verify_film", side_effect=lambda *a: lookups.append(1) or {}), \
                mock.patch.object(movie, "without_footage", return_value=set()), \
                mock.patch.object(movie, "build_prompt", return_value="p"), \
                mock.patch.object(movie, "work_dir", return_value=Path(".")), \
                mock.patch.object(movie, "remember_skip"), mock.patch.object(movie, "recently_skipped", return_value=False), \
                mock.patch("clipper.editor.call_claude", side_effect=lambda *a: calls.append(1) or "{}"), \
                mock.patch.object(movie, "validate", side_effect=validate_error or movie.MovieError("x")):
            with self.assertRaises(movie.MovieError):
                movie.write_draft(cfg(retries), wl, {"name": bucket}, {"pattern": "p", "id": "i"}, [], {"films": []}, [])
        return len(calls), len(lookups)

    def test_a_source_that_cannot_carry_the_bucket_costs_no_lookup_and_no_call(self):
        self.assertEqual(self.run_draft("A film that critics liked."), (0, 0))      # no Rotten Tomatoes / Metacritic

    def test_a_source_error_is_not_asked_twice(self):
        text = "Rotten Tomatoes. " + " ".join(f"Critic{i} Name{i} of Paper{i} wrote it." for i in range(8))
        err = movie.MovieError("the source says nothing about the film's lighting")
        self.assertEqual(self.run_draft(text, err, bucket="easter_eggs"), (3, 3))   # one call per source, not two

    def test_a_weak_hook_is_retried_and_the_next_source_still_tried(self):
        err = movie.MovieError("the first hook reads like an encyclopedia line; open on a curiosity gap")
        calls, _ = self.run_draft("t", err, retries=1, bucket="easter_eggs")
        self.assertEqual(calls, 6)                                                  # ask + one redo, on each of 3 sources
        calls, _ = self.run_draft("t", err, retries=2, bucket="easter_eggs")
        self.assertEqual(calls, 9)                                                  # never cut short by the repeat itself

    def test_critic_floor(self):
        thin = "Rotten Tomatoes gave it 80%. Variety liked it."
        self.assertIn("too few critics", movie.source_gap("critic_consensus", [source(thin)]))
        rich = "Rotten Tomatoes. " + " ".join(f"Roger{i} Smith{i} of Paper{i} wrote that it works." for i in range(6))
        self.assertEqual(movie.source_gap("critic_consensus", [source(rich)]), "")


class SevenCap(unittest.TestCase):
    def test_refill_stops_at_the_limit(self):
        result = {"made": [f"f{i}" for i in range(7)], "failed": [("easter_eggs", "x")]}
        with mock.patch.object(movie, "replacement") as repl:
            movie_batch.refill(SimpleNamespace(), {}, {}, ["1", "2"], result, 58.0, None, 7)
        repl.assert_not_called()
        self.assertEqual(len(result["made"]), 7)

    def test_refill_fills_up_to_the_limit_and_no_further(self):
        result = {"made": [f"f{i}" for i in range(6)], "failed": []}
        with mock.patch.object(movie, "replacement", return_value=Path("q")), \
                mock.patch.object(movie_batch, "render_slot", return_value=Path("done")):
            movie_batch.refill(SimpleNamespace(), {}, {}, ["1", "2", "3"], result, 58.0, None, 7)
        self.assertEqual(len(result["made"]), 7)

    def test_default_count_is_seven(self):
        self.assertEqual(movie.DEFAULT_COUNT, 7)


class WriterGuidance(unittest.TestCase):
    def test_limits_are_the_spec(self):
        self.assertEqual((movie.HOOK_MAX_WORDS, movie.CLOSING_MAX_WORDS), (9, 12))

    def test_prompt_states_the_total_and_body_ranges(self):
        wl = movie.load_watchlist()
        text = movie.build_prompt(load_config(), wl, "score_sound", [source()], {"pattern": "p", "id": "i"}, [])
        self.assertIn("110-130 words in all", text)      # aim: 5 words inside the 105-135 limits
        self.assertIn("hook 9 words at most", text)
        self.assertIn("105-121 words", text)             # 105 + a 5-word hook = 110; 121 + a 9-word hook = 130
        self.assertIn("3-12 words", text)


class LocationsAndQuotes(unittest.TestCase):
    def setUp(self):
        self.wl = movie.load_watchlist()
        self.by = {b["name"]: b for b in self.wl["buckets"]}

    def test_configured(self):
        for name, badge in (("filming_locations", "FILMING LOCATIONS"), ("quote_origins", "QUOTE ORIGINS")):
            b = self.by[name]
            self.assertEqual(b["badge"], badge)
            self.assertIs(b["evergreen"], True)
            self.assertIs(b["trending"], False)
            self.assertGreaterEqual(len(b["films"]), 10)
            self.assertIn(name, movie.TASKS)
            self.assertIn(name, movie.GATES)
            self.assertIn(name, movie.SCRIPT_ANGLE)
            self.assertIn(name, movie.RELEASED_ONLY)
            self.assertGreaterEqual(sum(h["bucket"] == name for h in self.wl["hook_patterns"]), 3)

    def test_filming_gate(self):
        good = "It was filmed in Matamata, New Zealand. Principal photography took place on the Alexander farm. Today it is a tourist attraction."
        self.assertEqual(movie.source_gap("filming_locations", [source(good)]), "")
        self.assertTrue(movie.source_gap("filming_locations", [source("A film about a man. It was released in March.")]))
        no_today = "It was filmed in Matamata, New Zealand. Principal photography took place on the Alexander farm."
        self.assertIn("today", movie.source_gap("filming_locations", [source(no_today)]))

    def test_quote_gate(self):
        good = 'The famous line "You\'re gonna need a bigger boat" was improvised by the actor; the quote is on the AFI list.'
        self.assertEqual(movie.source_gap("quote_origins", [source(good)]), "")
        no_origin = 'The famous line "You\'re gonna need a bigger boat" is on the AFI list of movie quotes.'
        self.assertIn("came from", movie.source_gap("quote_origins", [source(no_origin)]))
        self.assertTrue(movie.source_gap("quote_origins", [source("A film about a man. It was released in March.")]))

    def test_new_hooks_keep_the_old_ones(self):
        ids = [h["id"] for h in self.wl["hook_patterns"]]
        self.assertEqual(len(ids), len(set(ids)))
        for old in ("mv3_talk_01", "mv4_score_01", "mv4_cult_03"):
            self.assertIn(old, ids)


class ClaudeFirstBuckets(unittest.TestCase):
    """A bucket's "writer_provider" asks that provider first; the configured chain follows if it fails or is resting."""
    def setUp(self):
        from clipper import llm
        self.llm = llm
        llm.reset()
        self.addCleanup(llm.reset)
        self.cfg = load_config()
        self.cfg.raw["llm"] = {"writer": ["nemotron", "gemini", "claude", "openrouter"]}
        self.calls = []

    def table(self, **errors):
        def make(name):
            def provider(cfg, role, prompt_for, folder, images):
                self.calls.append(name)
                if name in errors:
                    raise movie_editor_error(errors[name])
                return '{"ok": 1}'
            return provider
        return mock.patch.dict(self.llm.PROVIDERS, {n: make(n) for n in ("claude", "nemotron", "gemini", "openrouter")}, clear=True)

    def test_default_chain_keeps_claude_third(self):
        with self.table():
            self.llm.ask(self.cfg, "writer", "p", Path("."))
        self.assertEqual(self.calls, ["nemotron"])

    def test_claude_first_when_the_bucket_asks(self):
        with self.table():
            self.llm.ask(self.cfg, "writer", "p", Path("."), first="claude")
        self.assertEqual(self.calls, ["claude"])

    def test_falls_back_to_the_chain_in_order_when_claude_fails(self):
        with self.table(claude="claude timed out"):
            self.llm.ask(self.cfg, "writer", "p", Path("."), first="claude")
        self.assertEqual(self.calls, ["claude", "nemotron"])

    def test_a_resting_claude_is_not_forced_to_the_front(self):
        self.llm.mark_down("claude", "claude timed out")
        with self.table():
            self.llm.ask(self.cfg, "writer", "p", Path("."), first="claude")
        self.assertEqual(self.calls, ["nemotron"])

    def test_an_unknown_provider_is_ignored(self):
        with self.table():
            self.llm.ask(self.cfg, "writer", "p", Path("."), first="gpt")
        self.assertEqual(self.calls, ["nemotron"])

    def test_call_writer_passes_the_bucket_provider_in_auto_mode(self):
        self.cfg.ai["writer"] = "auto"
        with mock.patch.object(self.llm, "ask", return_value="{}") as ask:
            movie.call_writer(self.cfg, "p", Path("."), "claude")
        self.assertEqual(ask.call_args.kwargs["first"], "claude")

    def test_the_five_buckets_are_claude_first_and_the_rest_are_not(self):
        wl = movie.load_watchlist()
        claude = {b["name"] for b in wl["buckets"] if b.get("writer_provider") == "claude"}
        self.assertEqual(claude, {"showdown", "score_sound", "post_credits", "director_signature", "quote_origins"})
        self.assertEqual(len(wl["buckets"]), 26)


def movie_editor_error(message):
    from clipper.editor import EditorError
    return EditorError(message)


if __name__ == "__main__":
    unittest.main()
