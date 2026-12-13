"""Frame-vet reviewer switch: Claude stays the default; Gemini answers first when asked and Claude takes over on any
failure; a failed check is still never a pass. No network, no Claude, no real pictures."""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from clipper import llm, movie_vet
from clipper.config import load_config
from clipper.editor import EditorError

GOOD = '{"reject": [{"n": 2, "why": "poster", "what": "key art"}]}'


def cfg_with(vetter=None):
    cfg = load_config()
    # the live config.toml may pick another reviewer: a test states the one it means, "claude" unless told otherwise
    cfg.raw.setdefault("ai", {})["vetter"] = vetter or "claude"
    cfg.raw["llm"] = {}                      # and the built-in chains: the live [llm] vet chain is Claude only for now
    return cfg


class VetterTests(unittest.TestCase):
    def setUp(self):
        llm.reset()                                              # cooldowns from earlier tests must not leak in
        self.addCleanup(llm.reset)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.folder = Path(self.tmp.name)
        self.sheet = self.folder / "vet_1.jpg"
        self.sheet.write_bytes(b"\xff\xd8")
        patcher = mock.patch.object(movie_vet, "sheets", side_effect=lambda *a, **k: [self._fresh_sheet()])
        patcher.start()
        self.addCleanup(patcher.stop)

    def _fresh_sheet(self):
        self.sheet.write_bytes(b"\xff\xd8")                      # vet() deletes its sheets when done
        return self.sheet

    def vet(self, cfg):
        return movie_vet.vet(cfg, ["Film"], "2026", "about", ["a.jpg", "b.jpg", "c.jpg"], self.folder)

    def test_default_is_claude_and_never_touches_gemini(self):
        with mock.patch("clipper.editor.call_claude", return_value=GOOD) as claude, \
                mock.patch("clipper.gemini.chat") as gem:
            self.assertEqual(self.vet(cfg_with()), {1: "poster: key art"})
        claude.assert_called_once()
        gem.assert_not_called()
        self.assertIn(str(self.sheet.resolve()), claude.call_args.args[1])         # Claude still gets the file paths

    def test_gemini_answers_first_with_the_images_attached(self):
        with mock.patch("clipper.editor.call_claude") as claude, \
                mock.patch("clipper.gemini.chat", return_value=GOOD) as gem:
            self.assertEqual(self.vet(cfg_with("gemini")), {1: "poster: key art"})
        claude.assert_not_called()
        prompt = gem.call_args.args[1]
        self.assertIn("the attached images", prompt)
        self.assertNotIn(str(self.sheet.resolve()), prompt)
        self.assertEqual(gem.call_args.args[2], [self.sheet])

    def test_a_gemini_failure_falls_back_to_claude(self):
        with mock.patch("clipper.editor.call_claude", return_value=GOOD) as claude, \
                mock.patch("clipper.gemini.chat", side_effect=EditorError("gemini HTTP 503")):
            self.assertEqual(self.vet(cfg_with("gemini")), {1: "poster: key art"})
        claude.assert_called_once()

    def test_an_unparseable_gemini_reply_is_retried_with_claude(self):
        with mock.patch("clipper.editor.call_claude", return_value=GOOD) as claude, \
                mock.patch("clipper.gemini.chat", return_value="I think tile 2 is bad") as gem:
            self.assertEqual(self.vet(cfg_with("gemini")), {1: "poster: key art"})
        gem.assert_called_once()
        claude.assert_called_once()

    def test_when_both_fail_the_check_is_not_a_pass(self):
        with mock.patch("clipper.editor.call_claude", side_effect=EditorError("claude timed out")), \
                mock.patch("clipper.gemini.chat", side_effect=EditorError("gemini HTTP 503")):
            self.assertIsNone(self.vet(cfg_with("gemini")))                      # None = "visuals not checked"

    def test_ensemble_refuses_what_either_reviewer_flags(self):
        other = '{"reject": [{"n": 3, "why": "watermark", "what": "logo"}]}'
        with mock.patch("clipper.editor.call_claude", return_value=GOOD),                 mock.patch("clipper.gemini.chat", return_value=other):
            self.assertEqual(self.vet(cfg_with("ensemble")), {1: "poster: key art", 2: "watermark: logo"})

    def test_ensemble_survives_one_reviewer_failing_but_not_both(self):
        with mock.patch("clipper.editor.call_claude", return_value=GOOD),                 mock.patch("clipper.gemini.chat", side_effect=EditorError("gemini HTTP 503")):
            self.assertEqual(self.vet(cfg_with("ensemble")), {1: "poster: key art"})
        llm.reset()
        with mock.patch("clipper.editor.call_claude", side_effect=EditorError("x")),                 mock.patch("clipper.gemini.chat", side_effect=EditorError("gemini HTTP 503")):
            self.assertIsNone(self.vet(cfg_with("ensemble")))

    def test_nothing_to_check_needs_no_reviewer(self):
        with mock.patch("clipper.gemini.chat") as gem, mock.patch("clipper.editor.call_claude") as claude:
            self.assertEqual(movie_vet.vet(cfg_with("gemini"), ["F"], "", "", [], self.folder), {})
        gem.assert_not_called()
        claude.assert_not_called()


if __name__ == "__main__":
    unittest.main()
