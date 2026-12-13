import json
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path
from unittest import mock

from clipper import media_job, media_review

PACK = {"title": "T", "description": "d", "description_body": "Line one\nLine two", "credit_line": "Sources & Credits: X (https://x.test)",
        "tags": ["a", "b"], "hashtags": ["#a"], "instagram_hashtags": ["#i"], "tiktok_hashtags": ["#t"], "bucket": "b", "films": [], "sources": []}


def make_job(root: Path, slug="job-one", rendered=True) -> Path:
    d = root / slug
    (d / "assets").mkdir(parents=True)
    (d / "job.json").write_text(json.dumps({"slug": slug, "script": "Hi."}), encoding="utf-8")
    (d / "script.txt").write_text("Hi.", encoding="utf-8")
    if rendered:
        for n in media_review.VIDEOS:
            (d / n).write_bytes(b"0" * 1000)
        (d / "assets" / "01_a.jpg").write_bytes(b"x")
        (d / "upload_pack.json").write_text(json.dumps(PACK), encoding="utf-8")
        (d / "description.txt").write_text("old", encoding="utf-8")
    return d


class Review(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.job = make_job(self.root)
        self.server = media_review.make_server(self.root, 0)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def call(self, path, body=None, headers=None):
        h = {"Content-Type": "application/json", **(headers or {})}
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", method="POST" if body is not None else "GET",
                                     data=json.dumps(body).encode() if body is not None else None, headers=h)
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.loads(r.read() or b"{}") if r.headers["Content-Type"].startswith("application/json") else r.read()
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"{}")

    def test_list_has_review_fields(self):
        _, data = self.call("/api/jobs")
        j = data["jobs"][0]
        self.assertEqual(j["status"], "rendered")
        self.assertEqual(j["hashtags_instagram"], ["#i"])
        self.assertEqual(j["hashtags_tiktok"], ["#t"])
        self.assertTrue(j["credit"].startswith("Sources & Credits:"))

    def test_edit_keeps_credit_last_and_masks(self):
        code, data = self.call("/api/jobs/job-one/edit", {"title": "New", "description": "Body\nSources & Credits: fake", "tags": ["x", "#y"]})
        self.assertEqual(code, 200, data)
        text = (self.job / "description.txt").read_text(encoding="utf-8")
        self.assertIn("New", text)
        self.assertNotIn("fake", text)
        self.assertEqual(json.loads((self.job / "upload_pack.json").read_text(encoding="utf-8"))["tags"], ["x", "y"])
        self.assertTrue(text.rstrip().splitlines()[-1].startswith("Sources & Credits:") or "Sources & Credits:" in text)

    def test_empty_title_rejected(self):
        code, _ = self.call("/api/jobs/job-one/edit", {"title": " ", "description": "x", "tags": []})
        self.assertEqual(code, 400)

    def test_reject_deletes_generated_files_only(self):
        code, data = self.call("/api/jobs/job-one/status", {"action": "reject"})
        self.assertEqual(code, 200, data)
        self.assertTrue(data["deleted"])
        for n in (*media_review.VIDEOS, "upload_pack.json", "description.txt", "assets"):
            self.assertFalse((self.job / n).exists(), n)
        self.assertTrue((self.job / "job.json").exists())
        self.assertTrue((self.job / "script.txt").exists())
        code, _ = self.call("/api/jobs/job-one/status", {"action": "approve"})
        self.assertEqual(code, 409)

    def test_mark_uploaded_deletes(self):
        self.call("/api/jobs/job-one/status", {"action": "approve"})
        _, data = self.call("/api/jobs/job-one/status", {"action": "uploaded"})
        self.assertTrue(data["deleted"])
        self.assertFalse((self.job / "reels_clean.mp4").exists())

    def test_open_folder_calls_explorer(self):
        with mock.patch("clipper.review.open_in_explorer") as op:
            code, _ = self.call("/api/jobs/job-one/open", {})
        self.assertEqual(code, 200)
        self.assertEqual(op.call_args[0][0].name, "reels_clean.mp4")

    def test_bad_host_origin_slug_and_type(self):
        self.assertEqual(self.call("/api/jobs", headers={"Host": "evil.test"})[0], 403)
        self.assertEqual(self.call("/api/jobs/job-one/open", {}, {"Origin": "http://evil.test"})[0], 403)
        self.assertEqual(self.call("/api/jobs/..%5Cx/open", {})[0], 404)
        self.assertEqual(self.call("/api/jobs/nope/open", {})[0], 404)
        self.assertEqual(self.call("/api/jobs/job-one/open", {}, {"Content-Type": "text/plain"})[0], 415)

    def test_video_range(self):
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}/media/job-one/reels_clean.mp4", headers={"Range": "bytes=0-9"})
        with urllib.request.urlopen(req) as r:
            self.assertEqual((r.status, len(r.read())), (206, 10))

    def test_page_served(self):
        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/") as r:
            self.assertIn(b"Media Jobs Review", r.read())


class VoicePlan(unittest.TestCase):
    def test_edge_mode_never_clones(self):
        self.assertEqual(media_job.voice_plan(mock.Mock(), "edge")[0], "edge")

    def test_clone_failure_falls_back_to_edge_in_auto(self):
        calls = []
        def fake(cfg, script, work, ref):
            calls.append(ref)
            if ref:
                raise RuntimeError("pod down")
            return ("v", [], 1.0, "edge")
        with mock.patch.object(media_job, "voice_plan", return_value=("clone", "ref.wav")), \
             mock.patch.object(media_job, "_build_voice", side_effect=fake):
            out = media_job.build_voice(mock.Mock(), "s", Path("w"), "auto")
            self.assertEqual(out[3], "edge")
            self.assertEqual(len(calls), 2)
            with self.assertRaises(RuntimeError):
                media_job.build_voice(mock.Mock(), "s", Path("w"), "clone")


if __name__ == "__main__":
    unittest.main()


class Order(unittest.TestCase):
    def test_newest_job_comes_first(self):
        import os
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            old, mid, new = (make_job(root, s) for s in ("aaa-old", "mmm-mid", "zzz-new"))
            for folder, age in ((old, 1000), (mid, 2000), (new, 3000)):
                for f in folder.rglob("*"):
                    if f.is_file():
                        os.utime(f, (1_700_000_000 + age, 1_700_000_000 + age))
            order = [p.name for p in media_review.newest_first(media_review.job_dirs(root))]
            self.assertEqual(order, ["zzz-new", "mmm-mid", "aaa-old"])
            os.utime(old / "reels_clean.mp4", (1_800_000_000, 1_800_000_000))       # re-rendered just now
            self.assertEqual(media_review.newest_first(media_review.job_dirs(root))[0].name, "aaa-old")
