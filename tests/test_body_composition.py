import base64
import http.client
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

import autopilot
import server


class BodyCompositionTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.tmpdir.name)
        self.orig_paths = (
            server.DATA_DIR,
            server.BODY_METRICS_PATH,
            server.BODY_COMPOSITION_HISTORY_PATH,
            server.COACH_PROFILE_PATH,
            server.AI_COACH_SETTINGS_PATH,
            server.AUTOPILOT_CONFIG_PATH,
        )
        server.DATA_DIR = self.data_dir
        server.BODY_METRICS_PATH = self.data_dir / "body_metrics.json"
        server.BODY_COMPOSITION_HISTORY_PATH = self.data_dir / "body_composition_history.json"
        server.COACH_PROFILE_PATH = self.data_dir / "coach_profile.json"
        server.AI_COACH_SETTINGS_PATH = self.data_dir / "ai_coach_settings.json"
        server.AUTOPILOT_CONFIG_PATH = self.data_dir / "autopilot_config.json"

    def tearDown(self):
        (
            server.DATA_DIR,
            server.BODY_METRICS_PATH,
            server.BODY_COMPOSITION_HISTORY_PATH,
            server.COACH_PROFILE_PATH,
            server.AI_COACH_SETTINGS_PATH,
            server.AUTOPILOT_CONFIG_PATH,
        ) = self.orig_paths
        self.tmpdir.cleanup()

    def test_ingest_body_composition_and_trunk_fat_tag(self):
        payload = {
            "measured_at": "2026-12-12T08:15:00",
            "weight_kg": 76.5,
            "body_fat_pct": 20.4,
            "fat_mass_kg": 15.6,
            "skeletal_muscle_kg": 34.8,
            "muscle_mass_kg": 57.5,
            "lean_body_mass_kg": 60.9,
            "bmr_kcal": 1685,
            "visceral_fat": 8,
            "whr": 0.87,
            "segments": {
                "left_arm": {"muscle_kg": 3.2, "fat_kg": 0.7},
                "right_arm": {"muscle_kg": 3.55, "fat_kg": 0.7},
                "trunk": {"muscle_kg": 25.0, "fat_kg": 9.5},
                "left_leg": {"muscle_kg": 8.6, "fat_kg": 2.0},
                "right_leg": {"muscle_kg": 8.6, "fat_kg": 2.0},
            },
        }
        record, rows = server._ingest_body_composition(payload)
        self.assertEqual(record["date"], "2026-12-12")
        self.assertEqual(record["measured_at"], "2026-12-12T08:15:00")
        self.assertEqual(record["bmr_kcal"], 1685.0)
        self.assertEqual(record["muscle_mass_kg"], 57.5)
        self.assertEqual(record["visceral_fat"], 8.0)
        self.assertEqual(record["whr"], 0.87)
        self.assertTrue(any("[TRUNK FAT PRIORITY]" in t for t in record["tags"]))
        self.assertTrue(any("[ASYMMETRY ALERT: Left Arm lags" in t for t in record["tags"]))

        self.assertTrue(server.BODY_COMPOSITION_HISTORY_PATH.is_file())
        self.assertTrue(server.BODY_METRICS_PATH.is_file())
        self.assertTrue(server.COACH_PROFILE_PATH.is_file())

        profile = json.loads(server.COACH_PROFILE_PATH.read_text(encoding="utf-8"))
        self.assertEqual(profile["body_composition"]["overall"]["weightKg"], 76.5)
        self.assertEqual(profile["body_composition_latest"]["whr"], 0.87)
        self.assertTrue(any("[TRUNK FAT PRIORITY]" in t for t in profile["body_composition_tags"]))
        self.assertEqual(len(rows), 1)

        top_line, section = autopilot.format_body_composition_status(rows)
        self.assertIn("Weight 76.5 kg", top_line)
        self.assertIn("Segments:", section)
        self.assertIn("Right Arm Muscle 3.55kg / Fat 0.70kg", section)
        self.assertIn("Trunk Muscle 25.00kg / Fat 9.50kg", section)
        self.assertIn("[TRUNK FAT PRIORITY]", section)

    def test_parse_multipart_image(self):
        boundary = "----TestBoundary123"
        img_bytes = b"\x89PNG\r\n\x1a\nfake-png"
        body = (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="image"; filename="fitdays.png"\r\n'
            f"Content-Type: image/png\r\n\r\n"
        ).encode("utf-8") + img_bytes + f"\r\n--{boundary}--\r\n".encode("utf-8")
        parsed_bytes, mime = server.Handler._parse_multipart_image(f"multipart/form-data; boundary={boundary}", body)
        self.assertEqual(parsed_bytes, img_bytes)
        self.assertEqual(mime, "image/png")

    def test_http_endpoints_json_and_ocr(self):
        server.AUTOPILOT_CONFIG_PATH.write_text(
            json.dumps({"provider": "gemini", "model": "gemini-3.5-flash-lite", "apiKey": "test-key"}),
            encoding="utf-8",
        )
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            # 1. Test POST /api/body-composition
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.request(
                "POST",
                "/api/body-composition",
                body=json.dumps({"measured_at": "2026-12-01", "weight_kg": 78.0, "body_fat_pct": 21.5, "skeletal_muscle_kg": 34.5}),
                headers={"Content-Type": "application/json"},
            )
            resp = conn.getresponse()
            data = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(resp.status, 200)
            self.assertTrue(data["ok"])
            self.assertEqual(data["record"]["weight_kg"], 78.0)

            # 2. Test POST /api/body-composition/ocr (Base64 JSON with mocked Gemini)
            fake_gemini_resp = {
                "candidates": [{
                    "content": {
                        "parts": [{
                            "text": json.dumps({
                                "measured_at": "2026-12-12T09:00:00",
                                "weight_kg": 76.8,
                                "body_fat_pct": 20.1,
                                "fat_mass_kg": 15.4,
                                "skeletal_muscle_kg": 34.9,
                                "lean_body_mass_kg": 61.4,
                                "bmr_kcal": 1702,
                                "visceral_fat": 8,
                                "whr": 0.86,
                                "segments": {
                                    "left_arm": {"muscle_kg": 3.3, "fat_kg": 0.7},
                                    "right_arm": {"muscle_kg": 3.3, "fat_kg": 0.7},
                                    "trunk": {"muscle_kg": 25.2, "fat_kg": 9.2},
                                    "left_leg": {"muscle_kg": 8.7, "fat_kg": 2.1},
                                    "right_leg": {"muscle_kg": 8.7, "fat_kg": 2.1},
                                },
                            })
                        }]
                    }
                }]
            }

            class _FakeResp:
                def __enter__(self):
                    return self
                def __exit__(self, *args):
                    return False
                def read(self):
                    return json.dumps(fake_gemini_resp).encode("utf-8")

            with mock.patch("urllib.request.urlopen", return_value=_FakeResp()):
                conn.request(
                    "POST",
                    "/api/body-composition/ocr",
                    body=json.dumps({"image": base64.b64encode(b"fake-jpg").decode("ascii"), "mimeType": "image/jpeg"}),
                    headers={"Content-Type": "application/json"},
                )
                ocr_resp = conn.getresponse()
                ocr_data = json.loads(ocr_resp.read().decode("utf-8"))
            self.assertEqual(ocr_resp.status, 200)
            self.assertTrue(ocr_data["ok"])
            self.assertEqual(ocr_data["record"]["weight_kg"], 76.8)
            self.assertEqual(len(ocr_data["snapshots"]), 2)
            self.assertTrue(any("[RECOMP / FAT LOSS ON TRACK]" in tag for tag in ocr_data["tags"]))
            self.assertTrue(any("[TRUNK FAT PRIORITY]" in tag for tag in ocr_data["tags"]))
            conn.close()
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
