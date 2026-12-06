"""Optional Nemotron script writer: the config switch, Nano -> Ultra escalation, reply cleaning, and that nothing after the
writer is bypassed. No network: urlopen is mocked."""
import io
import json
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

from clipper import movie, nemotron
from clipper.config import load_config
from clipper.editor import EditorError

GOOD = '{"films": ["Spider-Man: Brand New Day"], "script_body": "x"}'


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def reply(text: str) -> FakeResponse:
    return FakeResponse(json.dumps({"choices": [{"message": {"content": text}}]}).encode())


def sent(call) -> dict:
    return json.loads(call.args[0].data.decode())


class CleanReplyTests(unittest.TestCase):
    def test_strips_reasoning_block_and_fences(self):
        raw = '<think>maybe {"a": 1} first</think>\n```json\n{"skip": "no"}\n```'
        self.assertEqual(nemotron.clean_reply(raw), '{"skip": "no"}')

    def test_unopened_think_tag_keeps_the_text_after_it(self):
        self.assertEqual(nemotron.clean_reply('reasoning {x}</think>{"a": 1}'), '{"a": 1}')

    def test_has_json_object(self):
        self.assertTrue(nemotron.has_json_object('words {"a": 1} words'))
        self.assertFalse(nemotron.has_json_object("no braces"))
        self.assertFalse(nemotron.has_json_object("{broken"))
        self.assertFalse(nemotron.has_json_object("{not: json}"))


class TierTests(unittest.TestCase):
    def setUp(self):
        self.cfg = load_config()
        # the settings lookup is stubbed, so these tests never read the real .env and never reach the network
        self.env = {"LLM_API_KEY": "sk-test-secret", "LLM_BASE_URL": "https://example.invalid/v1"}
        patcher = mock.patch.object(nemotron, "get_env_key", side_effect=lambda name: self.env.get(name))
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_nano_answers_first_with_thinking_off(self):
        with mock.patch("urllib.request.urlopen", return_value=reply(GOOD)) as op:
            out = nemotron.call_nemotron_writer(self.cfg, "prompt")
        self.assertEqual(out, GOOD)
        self.assertEqual(op.call_count, 1)
        body = sent(op.call_args)
        self.assertEqual(body["model"], nemotron.DEFAULT_NANO)
        self.assertFalse(body["chat_template_kwargs"]["enable_thinking"])
        self.assertEqual(op.call_args.args[0].full_url, "https://example.invalid/v1/chat/completions")

    def test_escalates_to_ultra_with_thinking_when_nano_has_no_json(self):
        with mock.patch("urllib.request.urlopen", side_effect=[reply("sorry, prose"), reply(GOOD)]) as op:
            out = nemotron.call_nemotron_writer(self.cfg, "prompt")
        self.assertEqual(out, GOOD)
        self.assertEqual(op.call_count, 2)
        body = sent(op.call_args)
        self.assertEqual(body["model"], nemotron.DEFAULT_ULTRA)
        self.assertTrue(body["chat_template_kwargs"]["enable_thinking"])

    def test_a_failed_nano_call_escalates_to_ultra_instead_of_failing(self):
        gone = urllib.error.HTTPError("https://example.invalid", 410, "gone", {}, io.BytesIO(b""))
        with mock.patch("urllib.request.urlopen", side_effect=[gone, reply(GOOD)]) as op:
            out = nemotron.call_nemotron_writer(self.cfg, "prompt")
        self.assertEqual(out, GOOD)
        self.assertEqual(op.call_count, 2)
        self.assertEqual(sent(op.call_args)["model"], nemotron.DEFAULT_ULTRA)

    def test_when_both_tiers_fail_the_error_surfaces(self):
        gone = urllib.error.HTTPError("https://example.invalid", 410, "gone", {}, io.BytesIO(b""))
        with mock.patch("urllib.request.urlopen", side_effect=[gone, gone]):
            with self.assertRaises(EditorError):
                nemotron.call_nemotron_writer(self.cfg, "prompt")

    def test_retry_after_a_rejected_reply_goes_straight_to_ultra(self):
        note = "\n\nYour previous reply was rejected: hook too long. Reply again with ONLY the JSON object."
        with mock.patch("urllib.request.urlopen", return_value=reply(GOOD)) as op:
            nemotron.call_nemotron_writer(self.cfg, "prompt" + note)
        self.assertEqual(op.call_count, 1)
        self.assertEqual(sent(op.call_args)["model"], nemotron.DEFAULT_ULTRA)

    def test_missing_key_is_an_editor_error(self):
        self.env.pop("LLM_API_KEY")
        with mock.patch("urllib.request.urlopen") as op:
            with self.assertRaises(EditorError) as ctx:
                nemotron.call_nemotron_writer(self.cfg, "prompt")
        self.assertIn("LLM_API_KEY", str(ctx.exception))
        op.assert_not_called()

    def test_http_error_never_echoes_the_key_or_body(self):
        err = urllib.error.HTTPError("https://example.invalid", 401, "no", {}, io.BytesIO(b"bad key sk-test-secret"))
        with mock.patch("urllib.request.urlopen", side_effect=err):
            with self.assertRaises(EditorError) as ctx:
                nemotron.call_nemotron_writer(self.cfg, "prompt")
        self.assertIn("401", str(ctx.exception))
        self.assertNotIn("sk-test-secret", str(ctx.exception))

    def test_network_failure_and_empty_reply_are_editor_errors(self):
        with mock.patch("urllib.request.urlopen", side_effect=urllib.error.URLError("down")):
            with self.assertRaises(EditorError):
                nemotron.call_nemotron_writer(self.cfg, "prompt")
        with mock.patch("urllib.request.urlopen", return_value=reply("  ")):
            with self.assertRaises(EditorError):
                nemotron.call_nemotron_writer(self.cfg, "prompt")


class SwitchTests(unittest.TestCase):
    def cfg(self, writer="claude"):                        # config.toml may be switched to another writer: pin it
        cfg = load_config()
        cfg.raw.setdefault("ai", {})["writer"] = writer
        return cfg

    def test_default_is_claude(self):
        cfg = load_config()
        cfg.raw["ai"] = {}                                   # nothing in config.toml: the built-in default
        self.assertEqual(cfg.ai["writer"], "claude")

    def test_claude_is_the_default_path(self):
        with mock.patch("clipper.editor.call_claude", return_value="claude reply") as claude, \
                mock.patch("clipper.nemotron.call_nemotron_writer") as nemo:
            out = movie.call_writer(self.cfg(), "p", Path("."))
        self.assertEqual(out, "claude reply")
        claude.assert_called_once()
        nemo.assert_not_called()

    def test_nemotron_only_when_switched_on(self):
        with mock.patch("clipper.editor.call_claude") as claude, \
                mock.patch("clipper.nemotron.call_nemotron_writer", return_value="nemo reply") as nemo:
            out = movie.call_writer(self.cfg("Nemotron"), "p", Path("."))
        self.assertEqual(out, "nemo reply")
        nemo.assert_called_once()
        claude.assert_not_called()

    def test_unknown_writer_is_refused(self):
        with self.assertRaises(movie.MovieError):
            movie.call_writer(self.cfg("gpt"), "p", Path("."))

    def test_validate_still_rejects_a_reply_that_is_not_a_json_object(self):
        # whatever the writer returns goes through the same strict checks as Claude's reply
        cfg = self.cfg("nemotron")
        with self.assertRaises(movie.MovieError):
            movie.validate(cfg, {}, {"name": "talk_of_town"}, [], "just prose, no object", {"id": "p"}, [])


if __name__ == "__main__":
    unittest.main()
