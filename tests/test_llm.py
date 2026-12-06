"""Model router: failover, cooldowns, accept-based moves, picture roles, the ensemble, custom chains and the offline guard.
Providers are replaced by fakes, so no model, no network and no .env are touched."""
import time
import unittest
import urllib.request
from pathlib import Path
from unittest import mock

from clipper import llm, nemotron
from clipper.config import load_config
from clipper.editor import EditorError


def fake(reply=None, error=None, log=None, name=""):
    def provider(cfg, role, prompt_for, folder, images):
        if log is not None:
            log.append((name, prompt_for("FILES")))
        if error is not None:
            raise error
        return reply
    return provider


class RouterTests(unittest.TestCase):
    def setUp(self):
        llm.reset()
        self.addCleanup(llm.reset)
        self.cfg = load_config()
        self.cfg.raw['llm'] = {}                    # the built-in chains: config.toml's own [llm] order is tested below
        self.calls: list = []

    def providers(self, **kw):
        table = {n: fake(log=self.calls, name=n, **spec) for n, spec in kw.items()}
        return mock.patch.dict(llm.PROVIDERS, table, clear=True)

    def ask(self, role="writer", **kw):
        return llm.ask(self.cfg, role, "the prompt", Path("."), **kw)

    def test_first_provider_answers_and_the_rest_are_not_asked(self):
        with self.providers(claude={"reply": "A"}, nemotron={"reply": "B"}, gemini={"reply": "C"}):
            self.assertEqual(self.ask(), "A")
        self.assertEqual([c[0] for c in self.calls], ["claude"])

    def test_a_failure_moves_to_the_next_and_rests_the_failed_one(self):
        with self.providers(claude={"error": EditorError("claude timed out after 240s")}, nemotron={"reply": "B"},
                            gemini={"reply": "C"}):
            self.assertEqual(self.ask(), "B")
            self.assertIn("claude", llm.resting())
            self.calls.clear()
            self.assertEqual(self.ask(), "B")                       # claude is resting: not asked again
        self.assertEqual([c[0] for c in self.calls], ["nemotron"])

    def test_when_everything_is_resting_everything_is_still_tried_soonest_first(self):
        with self.providers(claude={"error": EditorError("claude HTTP 503")}, nemotron={"error": EditorError("nemotron HTTP 404")},
                            gemini={"error": EditorError("gemini HTTP 503")}):
            with self.assertRaises(EditorError) as ctx:
                self.ask()
            self.calls.clear()
            with self.assertRaises(EditorError):
                self.ask()
        self.assertEqual(len(self.calls), 3)                          # nothing was refused for resting
        self.assertEqual(self.calls[-1][0], "nemotron")                # the long (404) cooldown goes last
        self.assertIn("every model failed", str(ctx.exception))
        self.assertIn("claude HTTP 503", str(ctx.exception))           # the primary's own message is kept

    def test_an_unusable_reply_moves_on_without_a_cooldown(self):
        usable = lambda text: "{" in text
        with self.providers(claude={"reply": "prose"}, nemotron={"reply": '{"a": 1}'}, gemini={"reply": "C"}):
            self.assertEqual(self.ask(accept=usable), '{"a": 1}')
        self.assertEqual(llm.resting(), {})

    def test_when_no_reply_is_usable_the_first_one_comes_back_for_the_callers_own_checks(self):
        with self.providers(claude={"reply": "prose 1"}, nemotron={"reply": "prose 2"}):
            self.assertEqual(self.ask(accept=lambda t: "{" in t), "prose 1")

    def test_a_provider_bug_is_a_failure_not_a_crash(self):
        with self.providers(claude={"error": KeyError("boom")}, nemotron={"reply": "B"}):
            self.assertEqual(self.ask(), "B")

    def test_picture_roles_only_ask_providers_that_can_see(self):
        with self.providers(gemini={"reply": "G"}, claude={"reply": "C"}, nemotron={"reply": "N"}):
            self.cfg.raw["llm"] = {"vet": ["nemotron", "gemini", "claude"]}
            self.assertEqual(self.ask("vet", images=[Path("a.jpg")]), "G")
        self.assertEqual([c[0] for c in self.calls], ["gemini"])

    def test_the_prompt_can_name_the_picture_files(self):
        with self.providers(gemini={"reply": "G"}):
            llm.ask(self.cfg, "vet", lambda files: f"look at {files}", Path("."), images=[Path("a.jpg")])
        self.assertEqual(self.calls[0][1], "look at FILES")

    def test_custom_chains_come_from_config_and_unknown_names_are_ignored(self):
        self.cfg.raw["llm"] = {"writer": ["gemini", "nope", "claude"]}
        with self.providers(claude={"reply": "C"}, gemini={"reply": "G"}):
            self.assertEqual(self.ask(), "G")
        self.assertEqual(llm.chain(self.cfg, "writer"), ["gemini", "claude"])

    def test_ensemble_returns_every_answer_and_leaves_out_failures(self):
        with self.providers(gemini={"reply": "G"}, claude={"error": EditorError("claude timed out")}):
            self.assertEqual(llm.ask_all(self.cfg, "vet", "p", Path("."), images=[Path("a.jpg")]), [("gemini", "G")])
        self.assertIn("claude", llm.resting())

    def test_ensemble_with_no_answers_raises(self):
        with self.providers(gemini={"error": EditorError("gemini HTTP 503")}, claude={"error": EditorError("claude exited 1")}):
            with self.assertRaises(EditorError):
                llm.ask_all(self.cfg, "vet", "p", Path("."), images=[Path("a.jpg")])

    def test_cooldown_lengths(self):
        self.assertEqual(llm.cooldown_for("nemotron HTTP 410"), llm.LONG)
        self.assertEqual(llm.cooldown_for("gemini HTTP 404"), llm.LONG)
        self.assertEqual(llm.cooldown_for("GEMINI_API_KEY is not set (.env or environment)"), llm.LONG)
        self.assertEqual(llm.cooldown_for("gemini HTTP 503"), llm.SHORT)
        self.assertEqual(llm.cooldown_for("claude timed out after 240s"), llm.SHORT)
        self.assertEqual(llm.cooldown_for("could not reach nemotron: URLError"), llm.SHORT)
        self.assertEqual(llm.cooldown_for("claude exited 1"), llm.BRIEF)

    def test_resting_counts_down_and_clears(self):
        llm.mark_down("claude", "claude HTTP 503")
        self.assertGreater(llm.resting()["claude"], 100)
        llm.mark_up("claude")
        self.assertEqual(llm.resting(), {})


class OfflineGuardTests(unittest.TestCase):
    def test_tests_run_offline_and_real_hosts_are_refused_before_any_request(self):
        import os
        self.assertEqual(os.environ.get("CLIPPER_OFFLINE"), "1")        # set by tests/__init__.py
        with mock.patch.object(nemotron, "get_env_key", side_effect=lambda n: {"LLM_API_KEY": "k"}.get(n)):
            with mock.patch.object(urllib.request, "urlopen") as op:
                with self.assertRaises(EditorError) as ctx:
                    nemotron._chat(load_config(), "m", "p", thinking=False, temperature=0.0)
        self.assertIn("offline", str(ctx.exception))
        op.assert_not_called()

    def test_invalid_hosts_are_allowed(self):
        nemotron.guard_url("https://example.invalid/v1")                 # no exception

    def test_api_timeout_is_short_and_configurable(self):
        cfg = load_config()
        self.assertEqual(nemotron.api_timeout(cfg), 45)                  # config.toml's own value
        cfg.raw["llm"] = {}
        self.assertEqual(nemotron.api_timeout(cfg), 90)                  # the built-in default
        cfg.raw["llm"] = {"api_timeout": 30}
        self.assertEqual(nemotron.api_timeout(cfg), 30)
        cfg.raw["llm"] = {"api_timeout": 9999}
        self.assertEqual(nemotron.api_timeout(cfg), int(cfg.ai["timeout_seconds"]))




class ConfiguredChains(unittest.TestCase):
    """config.toml routes Claude quota last: Nemotron and Gemini write, Gemini vets, Nano screens."""
    def test_config_order(self):
        cfg = load_config()
        for role in ("writer", "research", "vet"):                       # Claude only for now (see config.toml)
            self.assertEqual(llm.chain(cfg, role), ["claude"], role)
        self.assertEqual(llm.chain(cfg, "screen"), ["nemotron", "gemini", "openrouter"])
        self.assertEqual(cfg.ai["vetter"], "claude")
        self.assertIs(cfg.ai["prescreen"], True)


if __name__ == "__main__":
    unittest.main()
