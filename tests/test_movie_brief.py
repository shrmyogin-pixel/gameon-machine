"""The story plan before the writer, the merged / new buckets, and the relaxed style checks. No network, no Claude."""
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from clipper import gemini, llm, movie, movie_brief
from clipper.editor import EditorError

NEW = ("budget_vs_gross", "practical_stunts", "franchise_order", "film_connections", "trailer_poster_breakdown",
       "awards_trivia", "cast_reunions")
TEXT = ("Quiet River was filmed on a budget of $2 million in a farmhouse near Leeds. It grossed $75 million worldwide after a "
        "surprise opening weekend. The director rewrote the ending after test screenings with a local crowd. Critics called "
        "the quiet pacing its greatest strength and audiences kept coming back for weeks.")


def source(text=TEXT, title="Quiet River"):
    return movie.Source(1, "Wikipedia", title, "https://en.wikipedia.org/wiki/Quiet_River", text, None, title, {"why": ""})


def cfg(**extra):
    return SimpleNamespace(raw={"movie": extra}, ai={"retries": 1, "writer": "auto"}, news={"image_timeout": 5})


GOOD = {"ok": True, "movie_title": "Quiet River",
        "key_facts": ["It was made on a budget of $2 million in a farmhouse near Leeds",
                      "It grossed $75 million worldwide after a surprise opening weekend",
                      "A secret fact about a dragon that is nowhere in the source at all"],
        "hook_ideas": ["Quiet River cost almost nothing and made millions", "x"], "twist_or_payoff": "the gross dwarfed the budget",
        "context": "back in cinemas this week"}


class SeenByThePlanner(unittest.TestCase):
    def test_every_section_gets_a_share_of_a_long_source(self):
        text = "Lead sentence.\n[Filming]\n" + "Shot in a tower. " * 300 + "\n[Stunts]\n" + "Real fall from the roof. " * 300
        seen = movie_brief.excerpt(text, 3000)
        self.assertLessEqual(len(seen), 3000)
        self.assertIn("[Stunts]", seen)                          # a plain cut at 3000 characters would stop inside [Filming]
        self.assertIn("Real fall", seen)
        self.assertEqual(movie_brief.excerpt("short", 3000), "short")
        self.assertEqual(len(movie_brief.excerpt("x" * 9000, 3000)), 3000)     # no sections: the old plain cut

    def test_a_film_angle_stays_in_its_own_buckets(self):
        wl = movie.load_watchlist()
        src = [SimpleNamespace(film="Dunkirk")]
        self.assertIn("tick", movie.angle_for(wl, src, "score_sound")["hook_words"])
        self.assertEqual(movie.angle_for(wl, src, "practical_stunts"), {})        # the clock/countdown hook is for the sound Short
        self.assertEqual(movie.angle_note(wl, src, "budget_vs_gross"), "")
        self.assertIn("tick", movie.angle_for(wl, src)["hook_words"])             # no bucket named: unchanged


class Plan(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.folder = Path(self.tmp.name)
        movie_brief.reset()

    def plan(self, reply, **kw):
        with mock.patch.object(llm, "ask", return_value=reply if isinstance(reply, str) else json.dumps(reply)) as ask:
            out = movie_brief.plan(cfg(**kw), {}, {"name": "budget_vs_gross"}, [source()], {"rows": []}, "task", self.folder,
                                   "Quiet River")
        return out, ask

    def test_off_unless_the_config_turns_it_on(self):
        self.assertFalse(movie_brief.enabled(cfg()))
        self.assertTrue(movie_brief.enabled(cfg(brief=True)))

    def test_traceable_facts_only(self):
        self.assertTrue(movie_brief.traceable("It grossed $75 million worldwide", TEXT))
        self.assertFalse(movie_brief.traceable("It grossed $750 million worldwide", TEXT))          # a number the source lacks
        self.assertFalse(movie_brief.traceable("A secret fact about a dragon nobody mentioned", TEXT))
        self.assertFalse(movie_brief.traceable("Too short", TEXT))

    def test_a_good_plan_keeps_only_traceable_facts_and_the_contract_fields(self):
        brief, ask = self.plan(GOOD)
        self.assertEqual(len(brief["key_facts"]), 2)                       # the dragon fact is dropped
        for key in ("movie_title", "angle_type", "key_facts", "hook_ideas", "twist_or_payoff", "target_words", "sources"):
            self.assertIn(key, brief)
        self.assertEqual((brief["angle_type"], brief["target_words"]), ("budget_vs_gross", "115-128"))
        self.assertEqual(brief["sources"][0]["link"], "https://en.wikipedia.org/wiki/Quiet_River")
        self.assertEqual(ask.call_args.args[1], "research")                # the cheap role, not the writer's

    def test_the_second_candidate_call_is_cached(self):
        self.plan(GOOD)
        with mock.patch.object(llm, "ask", side_effect=AssertionError("asked twice")):
            again = movie_brief.plan(cfg(), {}, {"name": "budget_vs_gross"}, [source()], {"rows": []}, "t", self.folder, "Quiet River")
        self.assertEqual(again["movie_title"], "Quiet River")

    def test_an_expired_cache_is_asked_again(self):
        self.plan(GOOD)
        later = datetime.now(timezone.utc) + timedelta(hours=13)
        with mock.patch.object(llm, "ask", return_value=json.dumps(GOOD)) as ask:
            movie_brief.plan(cfg(), {}, {"name": "budget_vs_gross"}, [source()], {"rows": []}, "t", self.folder, "Quiet River", later)
        ask.assert_called_once()

    def test_the_planner_can_say_the_source_has_no_story(self):
        with self.assertRaises(movie_brief.BriefGap):
            self.plan({"ok": False, "why": "the source gives no figures"})

    def test_untraceable_facts_fall_back_to_the_sources_own_sentences(self):
        brief, _ = self.plan({"ok": True, "key_facts": ["Invented fact about a spaceship launch in 1999", "Another invented one 42"]})
        self.assertGreaterEqual(len(brief["key_facts"]), 2)
        self.assertTrue(all(movie_brief.traceable(f, TEXT) for f in brief["key_facts"]))

    def test_a_dead_research_model_still_gives_a_plan_from_the_source(self):
        with mock.patch.object(llm, "ask", side_effect=EditorError("every model failed")):
            brief = movie_brief.plan(cfg(), {}, {"name": "budget_vs_gross"}, [source()], {"rows": []}, "t", self.folder, "Quiet River")
        self.assertGreaterEqual(len(brief["key_facts"]), 2)

    def test_a_source_with_no_usable_sentences_is_a_gap(self):
        with mock.patch.object(llm, "ask", side_effect=EditorError("down")), self.assertRaises(movie_brief.BriefGap):
            movie_brief.plan(cfg(), {}, {"name": "budget_vs_gross"}, [source("Short.")], {"rows": []}, "t", self.folder, "Quiet River")

    def test_render_block(self):
        brief, _ = self.plan(GOOD)
        text = movie_brief.render(brief)
        self.assertIn("STORY PLAN", text)
        self.assertIn("115-128", text)
        self.assertIn("Fact 1:", text)

    def test_web_search_is_off_by_default_and_gives_up_after_three_failures(self):
        with mock.patch.object(gemini, "search") as search:
            self.assertEqual(movie_brief.web_context(cfg(), "Quiet River", "x"), "")
            search.assert_not_called()
        with mock.patch.object(gemini, "search", side_effect=EditorError("gemini HTTP 400")) as search:
            for _ in range(5):
                movie_brief.web_context(cfg(research_search=True), "Quiet River", "x")
            self.assertEqual(search.call_count, movie_brief.WEB_FAILURE_LIMIT)
        with mock.patch.object(gemini, "search", return_value="Back in cinemas  this week.") as search:
            movie_brief.reset()
            self.assertEqual(movie_brief.web_context(cfg(research_search=True), "Quiet River", "x"), "Back in cinemas this week.")


class WriterGate(unittest.TestCase):
    """write_draft asks the writer only when the story plan has real facts."""
    def run_draft(self, brief_side_effect, film=""):
        wl = {"settings": {"film_repeat_days": 0}}
        calls, prompts = [], []
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(movie, "work_dir", return_value=Path(tmp)), \
                mock.patch.object(movie, "source_sets", side_effect=lambda *a, **k: iter([[source()]])), \
                mock.patch.object(movie, "verify_film", return_value={}), \
                mock.patch.object(movie, "without_footage", return_value=set()), \
                mock.patch.object(movie, "build_prompt", side_effect=lambda *a, **k: prompts.append(a[-1]) or "p"), \
                mock.patch.object(movie_brief, "plan", side_effect=brief_side_effect), \
                mock.patch("clipper.editor.call_claude", side_effect=lambda *a: calls.append(1) or "{}"), \
                mock.patch.object(movie, "validate", return_value=None):
            with self.assertRaises(movie.MovieError) as err:
                movie.write_draft(cfg(brief=True), wl, {"name": "easter_eggs"}, {"pattern": "p", "id": "i"}, [],
                                  {"films": []}, [], film)
        return len(calls), prompts, str(err.exception)

    def test_no_plan_no_writer_call(self):
        calls, _, why = self.run_draft(movie_brief.BriefGap("no facts"))
        self.assertEqual(calls, 0)
        self.assertIn("no usable story plan", why)

    def test_a_plan_is_given_to_the_writer(self):
        brief = {"movie_title": "Quiet River", "angle_type": "easter_eggs", "key_facts": ["a fact here", "b fact here"],
                 "hook_ideas": [], "twist_or_payoff": "p", "target_words": "115-128", "context": "", "sources": [], "web": False}
        calls, prompts, _ = self.run_draft([brief])
        self.assertEqual(calls, 1)
        self.assertIn("STORY PLAN", prompts[0])

    def test_a_film_chosen_by_hand_is_written_even_without_a_plan(self):
        calls, _, _ = self.run_draft(movie_brief.BriefGap("no facts"), film="Quiet River")
        self.assertEqual(calls, 1)


class BucketsAndStyle(unittest.TestCase):
    def setUp(self):
        self.wl = movie.load_watchlist()
        self.by = {b["name"]: b for b in self.wl["buckets"]}

    def test_thirty_buckets_with_the_merges_applied(self):
        self.assertEqual(len(movie.BUCKET_NAMES), 30)
        self.assertEqual([b["name"] for b in self.wl["buckets"]], list(movie.BUCKET_NAMES))
        for gone in ("audience_split", "aged_audit", "box_office_news"):
            self.assertNotIn(gone, movie.BUCKET_NAMES)
            self.assertNotIn(gone, movie.TASKS)
        self.assertIn("audience measure", movie.TASKS["critic_consensus"])
        self.assertIn("re-evaluated", movie.TASKS["cult_comeback"])

    def test_the_seven_new_angles(self):
        hooks = [h["bucket"] for h in self.wl["hook_patterns"]]
        for name in NEW:
            b = self.by[name]
            self.assertTrue(b["badge"].isupper(), name)
            self.assertGreaterEqual(len(b["films"]), 10, name)
            for table in (movie.TASKS, movie.GATES, movie.SCRIPT_ANGLE):
                self.assertIn(name, table)
            self.assertGreaterEqual(hooks.count(name), 3, name)
        ids = [h["id"] for h in self.wl["hook_patterns"]]
        self.assertEqual(len(ids), len(set(ids)))
        for old in ("mv3_talk_01", "mv4_score_01", "mv5_loc_01"):
            self.assertIn(old, ids)

    def test_live_buzz_first_and_catalogs_behind_it(self):
        for name in ("critic_consensus", "micro_essay", "ending_explained", "cult_comeback", "trailer_poster_breakdown"):
            self.assertIs(self.by[name].get("trending"), True, name)
            self.assertIs(self.by[name].get("catalog_fallback"), True, name)

    def test_gates_refuse_empty_sources_and_accept_real_ones(self):
        plain = source("A film about a man who goes to the shops. It was released in March.")
        for name in NEW:
            self.assertTrue(movie.source_gap(name, [plain]), name)
        good = {
            "budget_vs_gross": TEXT,
            "practical_stunts": "The stunt team rehearsed the car chase for weeks. A stunt double jumped from a helicopter, and the "
                                "crash was real with no CGI and a harness hidden in frame.",
            "franchise_order": "The films in chronological order differ from release order. The prequel is set before the first film, "
                               "and the sequel and reboot follow the series timeline.",
            "film_connections": "A cameo links it to the shared universe. The sequel references the first film, and a crossover "
                                "connects both stories in the same universe.",
            "trailer_poster_breakdown": "The teaser trailer showed no faces. The poster and a viral marketing campaign followed, and "
                                        "the promotional footage was unveiled at a festival.",
            "awards_trivia": "It won the Academy Award for Best Picture after a long campaign, beat a nominated rival in an upset and "
                             "set a record at the ceremony. The Golden Globes and BAFTAs also nominated it.",
            "cast_reunions": "The two stars reunite after a collaboration decades ago. It is their second collaboration, a follow-up "
                             "to the earlier film.",
        }
        for name, text in good.items():
            self.assertEqual(movie.source_gap(name, [source(text)]), "", name)

    def test_a_reunion_script_never_gets_personal(self):
        d = movie.Draft(bucket="cast_reunions", badge="X", sources=[source()], films=["Quiet River"], hook="Hook here now?",
                        hook_pattern="p", script="They reunite for the sequel after their divorce.", headline="h", title="t",
                        description="d", tags=[], hashtags=[], sensitive=False, sensitive_reason="")
        problems = movie.fact_problems("cast_reunions", d, {}, 10)
        self.assertTrue(any("careers only" in p for p in problems), problems)

    def test_the_loop_ending_accepts_any_unfinished_lead_in(self):
        for ok in ("And that is exactly why...", "He never told anyone the real reason for...", "Nobody noticed the quiet…".replace("…", "...")):
            self.assertTrue(movie.LOOP_END.search(ok), ok)
        for bad in ("It ended there.", "Follow for more.", "..."):
            self.assertFalse(movie.LOOP_END.search(bad), bad)

    def test_a_punchy_non_dry_hook_is_not_called_an_encyclopedia_line(self):
        self.assertFalse(movie.DRY.search("Quiet River cost almost nothing"))
        self.assertTrue(movie.DRY.search("Quiet River is a 1982 science fiction film"))

    def test_description_is_cut_not_rejected(self):
        long = {"description": "word " * 40, "headline": "Quiet River"}
        self.assertLessEqual(len(movie._description(long)), 90)
        self.assertEqual(movie._description({"description": "", "headline": "Quiet River cost little"}), "Quiet River cost little")
        self.assertEqual(movie._description({"description": "Short line here.\nsecond line"}), "Short line here.")

    def test_default_batches_and_word_targets(self):
        self.assertEqual((movie.TARGET_MIN_WORDS, movie.TARGET_MAX_WORDS), (115, 128))
        self.assertEqual((movie.HOOK_MAX_WORDS, movie.CLOSING_MAX_WORDS, movie.DEFAULT_COUNT), (9, 12, 7))


class Search(unittest.TestCase):
    def test_gemini_search_reads_the_grounded_reply(self):
        reply = {"candidates": [{"content": {"parts": [{"text": "Opens Friday. "}, {"text": "Strong buzz."}]}}]}
        with mock.patch.object(gemini, "_open", return_value=reply) as opened, mock.patch.object(gemini, "guard_url"), \
                mock.patch.object(gemini, "_env", side_effect=lambda n, d="": "key" if n == "GEMINI_API_KEY" else d):
            self.assertEqual(gemini.search(SimpleNamespace(), "p"), "Opens Friday. Strong buzz.")
        req = opened.call_args.args[1]
        self.assertIn(":generateContent", req.full_url)
        self.assertNotIn("/openai", req.full_url)
        self.assertIn("google_search", req.data.decode())

    def test_search_errors_are_editor_errors(self):
        with mock.patch.object(gemini, "_env", return_value=""), self.assertRaises(EditorError):
            gemini.search(SimpleNamespace(), "p")
        with mock.patch.object(gemini, "_open", return_value={}), \
                mock.patch.object(gemini, "_env", side_effect=lambda n, d="": "key" if n == "GEMINI_API_KEY" else d), \
                self.assertRaises(EditorError):
            gemini.search(SimpleNamespace(), "p")

    def test_research_chain_keeps_claude_last(self):
        self.assertEqual(llm.DEFAULT_CHAINS["research"][0], "gemini")
        self.assertEqual(llm.DEFAULT_CHAINS["research"][-1], "claude")


if __name__ == "__main__":
    unittest.main()
