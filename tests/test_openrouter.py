"""OpenRouter fallback: only ':free' model ids are ever sent; failures are status codes only. No network."""
import io
import json
import unittest
import urllib.error
from unittest import mock

from clipper import openrouter
from clipper.config import load_config
from clipper.editor import EditorError


class Resp(io.BytesIO):
    def __enter__(self): return self
    def __exit__(self, *a): return False


def ok(text):
    return Resp(json.dumps({"choices": [{"message": {"content": text}}]}).encode())


class OpenRouterTests(unittest.TestCase):
    def setUp(self):
        self.env = {"OPENROUTER_API_KEY": "or-secret", "OPENROUTER_BASE_URL": "https://or.example.invalid/api/v1"}
        p = mock.patch.object(openrouter, "get_env_key", side_effect=lambda n: self.env.get(n))
        p.start(); self.addCleanup(p.stop)
        self.cfg = load_config()

    def test_free_only_drops_paid_ids(self):
        self.assertEqual(openrouter.free_only(["a/b:free", "openai/gpt-4o", ":free", "a/b:free", "c/d:free "]),
                         ["a/b:free", "c/d:free"])

    def test_configured_paid_models_are_never_sent(self):
        self.env["OPENROUTER_MODELS"] = "openai/gpt-4o, x/y:free"
        with mock.patch("urllib.request.urlopen", return_value=ok("hi")) as op:
            self.assertEqual(openrouter.chat(self.cfg, "p"), "hi")
        self.assertEqual(json.loads(op.call_args.args[0].data)["model"], "x/y:free")
        self.assertEqual(op.call_args.args[0].get_header("Authorization"), "Bearer or-secret")

    def test_a_paid_id_is_refused_even_if_called_directly(self):
        with mock.patch("urllib.request.urlopen") as op:
            with self.assertRaises(EditorError):
                openrouter._one(self.cfg, "openai/gpt-4o", "p", (), 0.0)
        op.assert_not_called()

    def test_moves_to_the_next_free_model_on_failure(self):
        self.env["OPENROUTER_MODELS"] = "a/a:free,b/b:free"
        seq = [urllib.error.HTTPError("u", 429, "x", {}, io.BytesIO(b"or-secret")), ok("second")]
        with mock.patch("urllib.request.urlopen", side_effect=seq):
            self.assertEqual(openrouter.chat(self.cfg, "p"), "second")

    def test_all_failing_raises_without_the_key(self):
        self.env["OPENROUTER_MODELS"] = "a/a:free"
        with mock.patch("urllib.request.urlopen", side_effect=urllib.error.HTTPError("u", 500, "x", {}, io.BytesIO(b"or-secret"))):
            with self.assertRaises(EditorError) as ctx:
                openrouter.chat(self.cfg, "p")
        self.assertNotIn("or-secret", str(ctx.exception))

    def test_missing_key_stops_at_once(self):
        self.env.clear()
        with mock.patch("urllib.request.urlopen") as op:
            with self.assertRaises(EditorError) as ctx:
                openrouter.chat(self.cfg, "p")
        self.assertIn("OPENROUTER_API_KEY", str(ctx.exception))
        op.assert_not_called()


if __name__ == "__main__":
    unittest.main()
