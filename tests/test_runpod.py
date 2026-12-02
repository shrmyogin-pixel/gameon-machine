"""The RunPod helper with rclone mocked: nothing is uploaded and no Pod is touched."""
import json
from datetime import datetime, timedelta, timezone
import runpy
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from clipper import runpod_helper as rp
from clipper.cli import main
from clipper.config import PROJECT_ROOT

SECRETS = {"RUNPOD_S3_ACCESS_KEY": "user_abc", "RUNPOD_S3_SECRET_KEY": "rps_secret", "RUNPOD_VOLUME_ID": "vol1",
           "RUNPOD_DATACENTER": "EU-RO-1", "RUNPOD_API_KEY": "rpa_key"}


class Helper(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        (self.dir / "my_voice.wav").write_bytes(b"voice")
        (self.dir / "script.txt").write_text("Hello there.")
        patcher = mock.patch.object(rp, "get_env_key", SECRETS.get)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.calls = []

    def fake(self, listing="done\nvoice.wav\n"):
        def run(args, v, timeout=300):
            self.calls.append([str(a) for a in args])
            if args[0] == "lsjson" and str(args[1]).endswith("heartbeat.json"):
                return json.dumps([{"ModTime": datetime.now(timezone.utc).isoformat()}])
            if args[0] == "cat" and str(args[1]).endswith("heartbeat.json"):
                return json.dumps({"voice": True, "nvenc": True})
            return listing if args[0] == "lsf" else ""
        return mock.patch.object(rp, "rclone", run)

    def clone(self, **kw):
        rp.clone(self.dir / "my_voice.wav", self.dir / "script.txt", self.dir / "out.wav", poll=0, **kw)

    def test_sync_only_touches_this_jobs_folder_and_the_sample_is_removed(self):
        with self.fake():
            self.clone()
        sync = next(c for c in self.calls if c[0] == "sync")
        self.assertRegex(sync[2], r"^runpod:vol1/movie-voice/jobs/[0-9a-f]{16}$")
        self.assertTrue(any(c[0] == "deletefile" and c[1].endswith("/voice.wav") and "/jobs/" in c[1] for c in self.calls))
        self.assertFalse([c for c in self.calls if c[0] in ("purge", "delete")])
        self.assertTrue(any(c[0] == "copyto" and c[2] == str(self.dir / "out.wav") for c in self.calls))

    def test_no_answer_and_worker_errors_are_reported_and_cleaned_up(self):
        with self.fake(listing=""), self.assertRaisesRegex(rp.RunpodError, "no answer"):
            self.clone(wait=0)
        self.assertTrue([c for c in self.calls if c[0] == "deletefile"])
        with self.fake(listing="error.txt\n"), self.assertRaisesRegex(rp.RunpodError, "worker failed"):
            self.clone()

    def test_keys_travel_in_the_environment_never_on_the_command_line(self):
        env = rp.rclone_env(SECRETS)
        self.assertEqual(env["RCLONE_CONFIG_RUNPOD_SECRET_ACCESS_KEY"], "rps_secret")
        self.assertEqual(env["RCLONE_CONFIG_RUNPOD_ENDPOINT"], "https://s3api-eu-ro-1.runpod.io/")
        self.assertEqual(env["RCLONE_CONFIG_RUNPOD_SIGN_ACCEPT_ENCODING"], "false")
        with mock.patch.object(rp, "find_rclone", return_value="rclone"), mock.patch("subprocess.run") as run:
            run.return_value = mock.Mock(returncode=0, stdout="", stderr="")
            rp.rclone(["lsf", "runpod:vol1"], SECRETS)
        self.assertNotIn("rps_secret", " ".join(run.call_args[0][0]))

    def test_it_never_manages_pods(self):
        source = (PROJECT_ROOT / "clipper" / "runpod_helper.py").read_text(encoding="utf-8")
        self.assertNotIn("/pods/", source)                 # only the read-only list; never one Pod's endpoints
        for verb in ("POST", "PUT", "PATCH", "DELETE"):
            self.assertNotIn(f'method="{verb}"', source)
        self.assertNotIn("data=", source)                  # urllib turns a request with a body into a POST

    def test_command_line(self):
        with mock.patch.object(rp, "run", return_value=0) as run:
            self.assertEqual(main(["runpod", "voice", "--ref", "a", "--text-file", "b", "--out", "c"]), 0)
        self.assertEqual(run.call_args[0][0].action, "voice")


class NoPod(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(rp, "get_env_key", SECRETS.get)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_without_a_fresh_heartbeat_nothing_is_uploaded_or_waited_for(self):
        old = (datetime.now(timezone.utc) - timedelta(seconds=999)).isoformat()
        for answer in ("", json.dumps([{"ModTime": old}])):
            calls = []

            def run(args, v, timeout=300):
                calls.append(args[0])
                return answer
            with mock.patch.object(rp, "rclone", run), tempfile.TemporaryDirectory() as tmp:
                for name in ("v.wav", "s.txt"):
                    (Path(tmp) / name).write_text("x")
                with self.assertRaisesRegex(rp.RunpodError, "no Pod worker"):
                    rp.render(None, [], "h264_qsv", Path(tmp) / "a.ass", 40.0, Path(tmp) / "o.mp4")
                with self.assertRaisesRegex(rp.RunpodError, "no Pod worker"):
                    rp.clone(Path(tmp) / "v.wav", Path(tmp) / "s.txt", Path(tmp) / "o.wav")
            self.assertEqual(calls, ["lsjson", "lsjson"])

    def test_the_pod_is_opt_in_in_code_and_switched_on_in_config(self):
        from clipper import movie
        from clipper.config import load_config
        cfg = load_config()
        self.assertEqual(cfg.raw["movie"]["render_on"], "runpod")          # no running Pod = this PC at once
        self.assertEqual(cfg.raw["movie"]["voice_clone_command"][1:5], ["-m", "clipper", "runpod", "voice"])
        cfg.raw["movie"] = {}
        self.assertEqual(movie.settings(cfg)["render_on"], "local")
        self.assertEqual(cfg.render["max_renders"], 1)

    def test_a_pod_failure_renders_on_this_pc(self):
        source = (PROJECT_ROOT / "clipper" / "news_render.py").read_text(encoding="utf-8")
        self.assertIn('if rendered_on == "local":', source)


class Billing(unittest.TestCase):
    def test_running_pods_are_named(self):
        lines = rp.pod_lines([{"id": "p1", "name": "gpu", "desiredStatus": "RUNNING", "costPerHr": 0.4}, {"id": "p2", "desiredStatus": "EXITED"}])
        self.assertIn("1 RUNNING AND BILLING", lines[0])
        self.assertIn("$0.4/hr", lines[1])
        self.assertIn("none running", rp.pod_lines([{"desiredStatus": "EXITED"}])[0])


class Bundle(unittest.TestCase):
    def test_same_command_with_relative_paths_and_nvenc(self):
        from clipper.render import ENCODER_ARGS, FONT_DIRS, _fp
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ("clip.mp4", "voice.wav", "captions.ass"):
                (root / name).write_bytes(b"x")
            graph = f"[0:v]scale=1,s=1080x1920[v];ass=filename='{_fp(root / 'captions.ass')}':fontsdir='{_fp(Path(FONT_DIRS))}'"
            args = ["-an", "-i", root / "clip.mp4", "-i", root / "voice.wav", "-filter_complex", graph, "-map", "[v]",
                    "-c:v", "h264_qsv", *ENCODER_ARGS["h264_qsv"], "-t", "40.000", "-metadata", "title=T"]
            stage = root / "stage"
            stage.mkdir()
            rp.build_bundle(stage, args, "h264_qsv", root / "captions.ass", 40.0)
            sent = json.loads((stage / "manifest.json").read_text())["args"]
            self.assertEqual(sent[:5], ["-an", "-i", "in/00.mp4", "-i", "in/01.wav"])
            self.assertNotIn(str(root).replace("\\", "/"), " ".join(sent))
            self.assertIn("filename='captions.ass':fontsdir='fonts'", sent[sent.index("-filter_complex") + 1])
            self.assertEqual(sent[sent.index("-c:v") + 1], "h264_nvenc")
            self.assertEqual(sent[-4:], ["-t", "40.000", "-metadata", "title=T"])
            check = runpy.run_path(str(PROJECT_ROOT / "pod" / "voice_worker.py"))["check_manifest"]
            from clipper.news_render import video_chain
            clips_only = list(sent)                  # a Short made of clips has no stills filter at all
            clips_only[sent.index("-filter_complex") + 1] = video_chain(0, 30)
            check_args = {"args": clips_only}
            self.assertEqual(check(check_args, stage), clips_only)
            self.assertEqual(check({"args": sent}, stage), sent)
            for bad in (["-i", "../../etc/passwd"], ["-t", "61"]):
                broken = list(sent)
                i = broken.index(bad[0])
                broken[i + 1] = bad[1]
                with self.assertRaises(ValueError):
                    check({"args": broken}, stage)


class Worker(unittest.TestCase):
    def test_long_scripts_are_split_at_sentences(self):
        chunks = runpy.run_path(str(PROJECT_ROOT / "pod" / "voice_worker.py"))["chunks"]
        text = "This is one sentence of the script. " * 30
        parts = chunks(text)
        self.assertGreater(len(parts), 1)
        self.assertTrue(all(len(p) <= 280 for p in parts))
        self.assertEqual(" ".join(parts), text.strip())


if __name__ == "__main__":
    unittest.main()
