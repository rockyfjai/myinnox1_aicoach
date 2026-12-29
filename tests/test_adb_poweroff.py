import http.client
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

import autopilot
import server


class AdbPoweroffTriggerTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.tmpdir.name)
        self.orig = (
            server.DATA_DIR,
            server.TELEMETRY_DIR,
            server.CLEAN_TRAINING_LOG_PATH,
            server.AUTH_CACHE_PATH,
            server.AUTOPILOT_CONFIG_PATH,
            server.AUTOPILOT_STATE_PATH,
        )
        server.DATA_DIR = self.data_dir
        server.TELEMETRY_DIR = self.data_dir / "telemetry"
        server.CLEAN_TRAINING_LOG_PATH = self.data_dir / "clean_training_log.jsonl"
        server.AUTH_CACHE_PATH = self.data_dir / "auth_cache.json"
        server.AUTOPILOT_CONFIG_PATH = self.data_dir / "autopilot_config.json"
        server.AUTOPILOT_STATE_PATH = self.data_dir / "autopilot_state.json"

        server.AUTOPILOT_CONFIG_PATH.write_text(
            json.dumps({"enabled": True, "provider": "gemini", "model": "gemini-3.5-flash-lite", "apiKey": "test-key"}),
            encoding="utf-8",
        )
        server.AUTH_CACHE_PATH.write_text(
            json.dumps({"token": "test-token", "languageId": "en"}),
            encoding="utf-8",
        )
        server._update_pipeline_status(running=False, step="idle", progress=0, error=None)

    def tearDown(self):
        (
            server.DATA_DIR,
            server.TELEMETRY_DIR,
            server.CLEAN_TRAINING_LOG_PATH,
            server.AUTH_CACHE_PATH,
            server.AUTOPILOT_CONFIG_PATH,
            server.AUTOPILOT_STATE_PATH,
        ) = self.orig
        server._update_pipeline_status(running=False, step="idle", progress=0, error=None)
        self.tmpdir.cleanup()

    def test_adb_monitor_edge_trigger_only_on_true_to_false(self):
        # Sequence: initial False, then False, True, True, False, False
        states = iter([False, False, True, True, False, False])
        stop_ev = threading.Event()
        triggered_calls = []

        def fake_is_adb():
            try:
                return next(states)
            except StopIteration:
                stop_ev.set()
                return False

        def fake_wait(timeout):
            if stop_ev.is_set():
                return True
            return False

        stop_ev.wait = fake_wait
        with mock.patch.object(server.Handler, "_is_adb_connected", side_effect=fake_is_adb), \
             mock.patch.object(server.Handler, "_handle_poweroff_trigger", side_effect=lambda **kw: triggered_calls.append(kw)):
            server.Handler._adb_poweroff_monitor_loop(stop_ev, poll_sec=0.01)
            # Give spawned daemon thread a moment
            threading.Event().wait(0.05)

        self.assertEqual(len(triggered_calls), 1)
        self.assertEqual(triggered_calls[0]["delay_sec"], 15.0)
        self.assertEqual(triggered_calls[0]["trigger_source"], "adb_disconnect")

    def test_poweroff_trigger_skips_when_no_valid_workout(self):
        slept = []
        with mock.patch.object(autopilot, "upstream_api", return_value={"data": {"records": []}}):
            res = server.Handler._handle_poweroff_trigger(
                delay_sec=15.0,
                trigger_source="adb_disconnect",
                sleep_fn=lambda d: slept.append(d),
            )
        self.assertEqual(slept, [15.0])
        self.assertTrue(res["ok"])
        self.assertTrue(res["skipped"])
        self.assertIn("跳過生成", res["reason"])

    def test_poweroff_trigger_runs_once_for_new_valid_session_and_deduplicates(self):
        day_dir = server.TELEMETRY_DIR / "2026-12-13"
        day_dir.mkdir(parents=True, exist_ok=True)
        (day_dir / "set_01_100000.json").write_text(
            json.dumps({
                "set_number": 1,
                "start_time": "2026-12-13T10:00:00",
                "end_time": "2026-12-13T10:00:35",
                "reps": 10,
                "max_rom_l": 340,
                "max_rom_r": 340,
                "avg_vel": 380,
                "tut_sec": 30,
            }),
            encoding="utf-8",
        )
        worker_calls = []

        def fake_worker(sid, sess, cfg, token, lang):
            worker_calls.append(sid)
            server._update_pipeline_status(running=False, step="completed", progress=100)

        with mock.patch.object(server.Handler, "_run_autopilot_worker", side_effect=fake_worker):
            res1 = server.Handler._handle_poweroff_trigger(delay_sec=0, trigger_source="adb_disconnect")
            self.assertTrue(res1["ok"])
            self.assertTrue(res1.get("triggered"))
            self.assertEqual(len(worker_calls), 1)

            state = json.loads(server.AUTOPILOT_STATE_PATH.read_text(encoding="utf-8"))
            self.assertEqual(state["last_processed_session_id"], res1["session_id"])

            # Second trigger with no new sets must skip
            with mock.patch.object(autopilot, "upstream_api", return_value={"data": {"records": []}}):
                res2 = server.Handler._handle_poweroff_trigger(delay_sec=0, trigger_source="adb_disconnect")
            self.assertTrue(res2["skipped"])
            self.assertEqual(len(worker_calls), 1)

    def test_http_trigger_on_poweroff_endpoint(self):
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            with mock.patch.object(autopilot, "upstream_api", return_value={"data": {"records": []}}):
                conn.request(
                    "POST",
                    "/api/autopilot/trigger-on-poweroff",
                    body=json.dumps({"delaySeconds": 0, "sync": True}),
                    headers={"Content-Type": "application/json"},
                )
                resp = conn.getresponse()
                data = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(resp.status, 200)
            self.assertTrue(data["ok"])
            self.assertTrue(data["skipped"])
            conn.close()
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
