"""Pod session: caps, request shape, safe terminate. No network, no Pod."""
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from clipper import pod_session as ps
from clipper import runpod_helper as rh
from clipper.config import load_config

STATE = {"created": 1000.0, "cost_per_hr": 0.89, "max_minutes": 90, "max_usd": 2.0, "dead_minutes": 12}


class CapTests(unittest.TestCase):
    def test_carry_on_inside_every_limit(self):
        self.assertEqual(ps.over_limits(STATE, 1000 + 600, 1000 + 590), "")

    def test_runtime_cap(self):
        self.assertIn("runtime", ps.over_limits({**STATE, "max_usd": 99}, 1000 + 91 * 60, 1000 + 91 * 60))

    def test_spend_cap_fires_before_a_long_runtime_cap(self):
        why = ps.over_limits({**STATE, "max_minutes": 600, "max_usd": 1.0}, 1000 + 70 * 60, 1000 + 70 * 60)
        self.assertIn("spend", why)

    def test_a_silent_worker_ends_the_session(self):
        self.assertIn("silent", ps.over_limits(STATE, 1000 + 30 * 60, 1000 + 10 * 60))


class GpuOrderTests(unittest.TestCase):
    def test_l4_is_asked_first_and_a_type_without_nvenc_goes_last(self):
        gpus = ps.DEFAULTS["gpus"]
        self.assertEqual(gpus[0], "NVIDIA L4")
        self.assertEqual(ps.gpu_order(gpus, []), gpus)
        self.assertEqual(ps.gpu_order(gpus, ["NVIDIA L4"]), gpus[1:] + ["NVIDIA L4"])
        self.assertEqual(ps.gpu_order(gpus, ["NVIDIA L4", "NVIDIA GeForce RTX 5090"])[0], "NVIDIA GeForce RTX 4090")


class LeftoverHeartbeat(unittest.TestCase):
    """A Pod ended a moment ago leaves a heartbeat that looks fresh; `up` must not take it for a worker started by hand."""
    def run_live(self, ended_ago, beats):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "s.json"
            if ended_ago is not None:
                path.with_name("runpod_last_end.json").write_text(json.dumps({"at": time.time() - ended_ago}))
            slept = []
            with mock.patch.object(ps, "state_path", return_value=path),                     mock.patch.object(ps, "beat_now", side_effect=list(beats)):
                got = ps.live_beat(None, {}, sleep=slept.append)
        return got, slept

    def test_a_heartbeat_right_after_down_is_waited_out(self):
        got, slept = self.run_live(ended_ago=20, beats=[{"nvenc": True}, None])
        self.assertIsNone(got)                                          # gone after the wait: a new Pod is started
        self.assertEqual(len(slept), 1)
        self.assertGreater(slept[0], 100)

    def test_a_worker_that_survives_the_wait_is_a_real_one(self):
        got, _ = self.run_live(ended_ago=20, beats=[{"nvenc": True}, {"nvenc": True}])
        self.assertEqual(got, {"nvenc": True})

    def test_an_old_end_or_no_end_changes_nothing(self):
        self.assertEqual(self.run_live(ended_ago=900, beats=[{"nvenc": True}]), ({"nvenc": True}, []))
        self.assertEqual(self.run_live(ended_ago=None, beats=[{"nvenc": True}]), ({"nvenc": True}, []))
        self.assertEqual(self.run_live(ended_ago=20, beats=[None]), (None, []))

    def test_down_leaves_the_marker(self):
        cfg = load_config()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "s.json"
            path.write_text(json.dumps({**STATE, "pod_id": "mine", "created": time.time()}))
            with mock.patch.object(ps, "state_path", return_value=path),                     mock.patch.object(rh, "values", return_value={"RUNPOD_API_KEY": "k"}),                     mock.patch.object(ps, "terminate", return_value=True):
                ps.down(cfg)
            self.assertLess(abs(json.loads(path.with_name("runpod_last_end.json").read_text())["at"] - time.time()), 5)


class BodyTests(unittest.TestCase):
    def test_body_mounts_the_volume_and_starts_the_worker(self):
        b = ps.pod_body(ps.DEFAULTS, "NVIDIA GeForce RTX 4090", "vol1", "EU-RO-1", "1204-0900")
        self.assertEqual(b["mounts"], {"network": [{"volumeId": "vol1", "path": "/workspace"}]})
        self.assertEqual(b["dataCenterIds"], ["EU-RO-1"])
        self.assertIn("video", b["env"]["NVIDIA_DRIVER_CAPABILITIES"])
        self.assertIn("start_worker.sh", json.loads(b["args"])["cmd"][0])
        self.assertNotIn("RUNPOD_API_KEY", json.dumps(b))             # the key is never sent into the Pod


class TerminateTests(unittest.TestCase):
    def test_terminate_confirms_by_reading_back(self):
        calls = []
        def fake(method, path, key, body=None, timeout=45):
            calls.append(method)
            if method == "GET":
                raise rh.RunpodError("RunPod API GET pods answered HTTP 404")
            return {}
        with mock.patch.object(ps, "api", side_effect=fake):
            self.assertTrue(ps.terminate("k", "pod1"))
        self.assertEqual(calls, ["DELETE", "GET"])

    def test_terminate_reports_failure_when_the_pod_stays(self):
        with mock.patch.object(ps, "api", return_value={"id": "pod1"}), mock.patch.object(ps.time, "sleep"):
            self.assertFalse(ps.terminate("k", "pod1"))

    def test_down_without_a_session_does_nothing(self):
        cfg = load_config()
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(ps, "state_path", return_value=Path(tmp) / "s.json"), \
                mock.patch.object(ps, "api") as api:
            self.assertTrue(ps.down(cfg))
        api.assert_not_called()                                         # nothing of ours: no other Pod is ever touched

    def test_down_only_ends_the_recorded_pod_and_clears_the_file(self):
        cfg = load_config()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "s.json"
            path.write_text(json.dumps({**STATE, "pod_id": "mine", "created": time.time()}))
            with mock.patch.object(ps, "state_path", return_value=path), \
                    mock.patch.object(rh, "values", return_value={"RUNPOD_API_KEY": "k"}), \
                    mock.patch.object(ps, "terminate", return_value=True) as term:
                self.assertTrue(ps.down(cfg))
            term.assert_called_once_with("k", "mine")
            self.assertFalse(path.exists())

    def test_a_failed_terminate_keeps_the_file_so_the_watchdog_and_next_down_retry(self):
        cfg = load_config()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "s.json"
            path.write_text(json.dumps({**STATE, "pod_id": "mine", "created": time.time()}))
            with mock.patch.object(ps, "state_path", return_value=path), \
                    mock.patch.object(rh, "values", return_value={"RUNPOD_API_KEY": "k"}), \
                    mock.patch.object(ps, "terminate", return_value=False):
                self.assertFalse(ps.down(cfg))
            self.assertTrue(path.exists())


if __name__ == "__main__":
    unittest.main()
