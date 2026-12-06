"""Nano pre-screen: only skips on a clear fits=false, fails open on everything else, off unless configured and an editor's
note exists. Plus the image payload the vision call sends. No network and no .env: the model call is stubbed."""
import base64
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from clipper import nemotron, prescreen
from clipper.config import load_config
from clipper.editor import EditorError

NOTES = "other writer notes\nEDITOR'S NOTE FOR THIS SHORT: Marvel only; skip non-Marvel films"
SOURCES = [SimpleNamespace(outlet="Variety", title="Dune: Part Three premiere", text="x" * 500)]


def cfg_with(prescreen_on=True):
    cfg = load_config()
    cfg.raw.setdefault("ai", {})["prescreen"] = prescreen_on
    return cfg


class PrescreenTests(unittest.TestCase):
    def setUp(self):
        prescreen.reset()
        self.addCleanup(prescreen.reset)

    def run_with(self, reply, cfg=None, notes=NOTES):
        stub = mock.patch.object(nemotron, "chat_nano", **({"side_effect": reply} if isinstance(reply, Exception)
                                                            else {"return_value": reply}))
        with stub as m:
            return prescreen.off_note(cfg or cfg_with(), notes, SOURCES), m

    def test_editor_note_is_extracted_from_the_radar_notes(self):
        self.assertEqual(prescreen.editor_note(NOTES), "Marvel only; skip non-Marvel films")
        self.assertEqual(prescreen.editor_note("no note here"), "")
        self.assertEqual(prescreen.editor_note(""), "")

    def test_a_clear_miss_is_skipped_with_its_reason(self):
        out, m = self.run_with('{"fits": false, "why": "about Dune, not Marvel"}')
        self.assertEqual(out, "prescreen: about Dune, not Marvel")
        prompt = m.call_args.args[1]
        self.assertIn("Marvel only", prompt)
        self.assertIn("Dune: Part Three premiere", prompt)
        self.assertLess(len(prompt), 2500)                       # rows are trimmed, not the whole article

    def test_everything_else_lets_the_source_through(self):
        for reply in ('{"fits": true, "why": "ok"}', '{"fits": false}', '{"fits": false, "why": "  "}',
                      '{"fits": "no", "why": "x"}', "prose", "{broken", "[]"):
            with self.subTest(reply=reply):
                self.assertEqual(self.run_with(reply)[0], "")

    def test_off_by_default_and_without_a_note(self):
        out, m = self.run_with('{"fits": false, "why": "x"}', cfg=cfg_with(False))
        self.assertEqual(out, "")
        m.assert_not_called()
        out, m = self.run_with('{"fits": false, "why": "x"}', notes="no note")
        self.assertEqual(out, "")
        m.assert_not_called()

    def test_a_failed_call_lets_the_source_through(self):
        self.assertEqual(self.run_with(EditorError("nemotron HTTP 500"))[0], "")

    def test_three_failures_in_a_row_switch_it_off(self):
        stub = mock.patch.object(nemotron, "chat_nano", side_effect=EditorError("down"))
        with stub as m:
            for _ in range(5):
                prescreen.off_note(cfg_with(), NOTES, SOURCES)
        self.assertEqual(m.call_count, prescreen.BREAKER_LIMIT)

    def test_a_success_resets_the_failure_count(self):
        seq = [EditorError("down"), EditorError("down"), '{"fits": true, "why": "ok"}', EditorError("down"),
               EditorError("down"), '{"fits": false, "why": "wrong franchise"}']
        with mock.patch.object(nemotron, "chat_nano", side_effect=seq):
            outs = [prescreen.off_note(cfg_with(), NOTES, SOURCES) for _ in seq]
        self.assertEqual(outs[-1], "prescreen: wrong franchise")


class VisionPayloadTests(unittest.TestCase):
    def test_images_become_data_urls_after_the_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            jpg = Path(tmp) / "a.jpg"
            jpg.write_bytes(b"\xff\xd8jpegbytes")
            png = Path(tmp) / "b.png"
            png.write_bytes(b"\x89PNGbytes")
            parts = nemotron._content("look", [jpg, png])
        self.assertEqual(parts[0], {"type": "text", "text": "look"})
        self.assertEqual(parts[1]["image_url"]["url"], "data:image/jpeg;base64," + base64.b64encode(b"\xff\xd8jpegbytes").decode())
        self.assertTrue(parts[2]["image_url"]["url"].startswith("data:image/png;base64,"))

    def test_no_images_keeps_plain_text(self):
        self.assertEqual(nemotron._content("hello", []), "hello")

    def test_vision_model_prefers_vision_then_omni_then_default(self):
        env = {}
        with mock.patch.object(nemotron, "get_env_key", side_effect=lambda n: env.get(n)):
            self.assertEqual(nemotron.vision_model(), nemotron.DEFAULT_VISION)
            env["NEMOTRON_OMNI_MODEL"] = "omni-x"
            self.assertEqual(nemotron.vision_model(), "omni-x")
            env["NEMOTRON_VISION_MODEL"] = "vl-y"
            self.assertEqual(nemotron.vision_model(), "vl-y")

    def test_an_unreadable_image_is_an_editor_error_not_a_crash(self):
        with mock.patch.object(nemotron, "get_env_key", side_effect=lambda n: {"LLM_API_KEY": "k"}.get(n)):
            with self.assertRaises(EditorError):
                nemotron.chat_vision(load_config(), "p", [Path("does-not-exist.jpg")])


if __name__ == "__main__":
    unittest.main()
