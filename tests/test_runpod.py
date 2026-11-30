"""The RunPod helper with rclone mocked: nothing is uploaded and no Pod is touched."""
import tempfile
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
        self.assertNotIn("/pods", source)
        self.assertNotIn('method="POST"', source)

    def test_command_line(self):
        with mock.patch.object(rp, "run", return_value=0) as run:
            self.assertEqual(main(["runpod", "voice", "--ref", "a", "--text-file", "b", "--out", "c"]), 0)
        self.assertEqual(run.call_args[0][0].action, "voice")


class Worker(unittest.TestCase):
    def test_long_scripts_are_split_at_sentences(self):
        import runpy
        chunks = runpy.run_path(str(PROJECT_ROOT / "pod" / "voice_worker.py"))["chunks"]
        text = "This is one sentence of the script. " * 30
        parts = chunks(text)
        self.assertGreater(len(parts), 1)
        self.assertTrue(all(len(p) <= 280 for p in parts))
        self.assertEqual(" ".join(parts), text.strip())


if __name__ == "__main__":
    unittest.main()
