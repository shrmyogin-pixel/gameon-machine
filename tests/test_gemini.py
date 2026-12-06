"""Gemini client: request shape, error handling, settings. No network and no .env: the settings lookup and urlopen are
stubbed."""
import io
import json
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

from clipper import gemini
from clipper.config import load_config
from clipper.editor import EditorError


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def reply(text):
    return FakeResponse(json.dumps({"choices": [{"message": {"content": text}}]}).encode())


class GeminiTests(unittest.TestCase):
    def setUp(self):
        self.env = {"GEMINI_API_KEY": "g-test-secret", "GEMINI_BASE_URL": "https://gemini.example.invalid/v1beta/openai"}
        patcher = mock.patch.object(gemini, "get_env_key", side_effect=lambda n: self.env.get(n))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.cfg = load_config()

    def test_request_shape_is_openai_compatible_without_nvidia_fields(self):
        with tempfile.TemporaryDirectory() as tmp:
            img = Path(tmp) / "s.jpg"
            img.write_bytes(b"\xff\xd8x")
            with mock.patch("urllib.request.urlopen", return_value=reply('{"reject": []}')) as op:
                out = gemini.chat(self.cfg, "check", [img])
        req = op.call_args.args[0]
        body = json.loads(req.data.decode())
        self.assertEqual(out, '{"reject": []}')
        self.assertEqual(req.full_url, "https://gemini.example.invalid/v1beta/openai/chat/completions")
        self.assertEqual(req.get_header("Authorization"), "Bearer g-test-secret")
        self.assertEqual(body["model"], gemini.DEFAULT_VISION)
        self.assertNotIn("chat_template_kwargs", body)
        self.assertEqual(body["messages"][0]["content"][1]["type"], "image_url")

    def test_settings_override_model_and_base(self):
        self.env.update({"GEMINI_VISION_MODEL": "gemini-x", "GEMINI_BASE_URL": "https://example.invalid/v1/"})
        self.assertEqual(gemini.text_model(), "gemini-x")
        self.assertEqual(gemini.fast_model(), gemini.DEFAULT_FAST)
        with mock.patch("urllib.request.urlopen", return_value=reply("{}")) as op:
            gemini.chat(self.cfg, "p")
        self.assertEqual(op.call_args.args[0].full_url, "https://example.invalid/v1/chat/completions")
        self.assertEqual(json.loads(op.call_args.args[0].data.decode())["model"], "gemini-x")

    def test_missing_key_never_reaches_the_network(self):
        self.env.clear()
        with mock.patch("urllib.request.urlopen") as op:
            with self.assertRaises(EditorError) as ctx:
                gemini.chat(self.cfg, "p")
        self.assertIn("GEMINI_API_KEY", str(ctx.exception))
        op.assert_not_called()

    def test_http_error_is_a_status_code_only(self):
        err = urllib.error.HTTPError("https://x.invalid", 403, "no", {}, io.BytesIO(b"key g-test-secret rejected"))
        with mock.patch("urllib.request.urlopen", side_effect=err):
            with self.assertRaises(EditorError) as ctx:
                gemini.chat(self.cfg, "p")
        self.assertIn("403", str(ctx.exception))
        self.assertNotIn("g-test-secret", str(ctx.exception))

    def test_empty_reply_and_network_failure_are_editor_errors(self):
        with mock.patch("urllib.request.urlopen", return_value=reply(" ")):
            with self.assertRaises(EditorError):
                gemini.chat(self.cfg, "p")
        with mock.patch("urllib.request.urlopen", side_effect=urllib.error.URLError("down")):
            with self.assertRaises(EditorError):
                gemini.chat(self.cfg, "p")

    def test_models_strips_the_prefix_and_sorts(self):
        payload = FakeResponse(json.dumps({"data": [{"id": "models/gemini-b"}, {"id": "models/gemini-a"}, "junk"]}).encode())
        with mock.patch("urllib.request.urlopen", return_value=payload) as op:
            self.assertEqual(gemini.models(self.cfg), ["gemini-a", "gemini-b"])
        self.assertEqual(op.call_args.args[0].get_method(), "GET")


if __name__ == "__main__":
    unittest.main()
