import datetime as dt
import io
import json
import struct
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

import autopilot
import collector
import server
import telemetry_engine


def _build_frame(payload_body: bytes) -> bytes:
    body = bytearray(payload_body)
    body[0] = len(body) + 4
    pre = bytes([0xF5]) + bytes(body)
    crc = collector.calc_crc16(pre)
    inner = bytes(body) + struct.pack("<H", crc)
    out = bytearray([0xF5])
    for b in inner:
        if b in (0xF5, 0xFA, 0xF4):
            out.append(0xF4)
            out.append(b ^ 0x10)
        else:
            out.append(b)
    out.append(0xFA)
    return bytes(out)


def _pkt_0902(status_flag: int, w_raw: int) -> bytes:
    body = bytearray(16)
    body[2] = 0x09
    body[3] = 0x02
    body[5] = status_flag
    struct.pack_into(">H", body, 14, w_raw)
    return _build_frame(bytes(body))


def _pkt_0914(l_pos: int, l_vel: int, r_pos: int, r_vel: int) -> bytes:
    body = bytearray(28)
    body[2] = 0x09
    body[3] = 0x14
    struct.pack_into(">hh", body, 14, l_pos, l_vel)
    struct.pack_into(">hh", body, 24, r_pos, r_vel)
    return _build_frame(bytes(body))


def _emit_reps(sm: collector.WorkoutStateMachine, base_hms: str, reps: int, peak_mm: int, step_sec: float = 0.14) -> float:
    t = 0.2
    step_pts = [0, int(peak_mm * 0.25), int(peak_mm * 0.5), int(peak_mm * 0.75), peak_mm, peak_mm, int(peak_mm * 0.75), int(peak_mm * 0.5), int(peak_mm * 0.25), 0, 0]
    for _ in range(reps):
        for pos in step_pts:
            hh, mm, ss = base_hms.split(":")
            total_s = int(hh) * 3600 + int(mm) * 60 + int(ss) + t
            ch = int(total_s // 3600)
            cm = int((total_s % 3600) // 60)
            cs = total_s % 60
            ts = f"{ch:02d}:{cm:02d}:{int(cs):02d}.{int((cs % 1) * 1e6):06d}"
            sm.handle_packet("read", _pkt_0914(pos, 140, pos, 140), ts)
            t += step_sec
    return t


class TelemetryArchitectureTests(unittest.TestCase):
    def test_tier1_standby_and_tier2_micro_pull_discarded(self):
        with tempfile.TemporaryDirectory() as td:
            sm = collector.WorkoutStateMachine(export_dir=Path(td))
            # Tier 1: Standby movement while motor disengaged must be ignored
            sm.handle_packet("read", _pkt_0902(0, 0), "22:10:00.000000")
            sm.handle_packet("read", _pkt_0914(0, 0, 0, 0), "22:10:00.100000")
            for i in range(1, 10):
                sm.handle_packet("read", _pkt_0914(250, 80, 250, 80), f"22:10:0{i}.000000")
            self.assertFalse(sm.in_set)

            # Tier 2: Motor engaged micro-pull (< 6s, 1 rep試拉) must be discarded without file creation
            sm.handle_packet("read", _pkt_0902(1, 100), "22:10:20.000000")
            sm.handle_packet("read", _pkt_0914(0, 0, 0, 0), "22:10:20.100000")
            _emit_reps(sm, "22:10:20", reps=1, peak_mm=180, step_sec=0.15)
            sm.handle_packet("read", _pkt_0902(0, 0), "22:10:23.000000")
            self.assertEqual(len(list(Path(td).glob("*/*.json"))), 0)

            # Real light-load Bicep Curl (>= 6s, 5 reps, 140mm ROM) MUST be saved
            sm.handle_packet("read", _pkt_0902(1, 100), "22:11:00.000000")
            sm.handle_packet("read", _pkt_0914(0, 0, 0, 0), "22:11:00.100000")
            dur = _emit_reps(sm, "22:11:00", reps=5, peak_mm=140, step_sec=0.13)
            sm.handle_packet("read", _pkt_0902(0, 0), f"22:11:{int(dur)+2:02d}.000000")

            files = list(Path(td).glob("*/*.json"))
            self.assertEqual(len(files), 1)
            data = json.loads(files[0].read_text(encoding="utf-8"))
            self.assertGreaterEqual(data["reps"], 4)
            self.assertGreaterEqual(data["duration_s"], 6.0)
            self.assertGreaterEqual(data["max_rom_l"], 140)

    def test_eight_minute_rest_merges_same_session_and_retriggers_autopilot(self):
        with tempfile.TemporaryDirectory() as td:
            sm = collector.WorkoutStateMachine(export_dir=Path(td))
            sm.handle_packet("read", _pkt_0902(1, 200), "22:00:00.000000")
            sm.handle_packet("read", _pkt_0914(0, 0, 0, 0), "22:00:00.100000")
            dur1 = _emit_reps(sm, "22:00:00", reps=4, peak_mm=220, step_sec=0.15)
            sm.handle_packet("read", _pkt_0902(0, 0), f"22:00:{int(dur1)+2:02d}.000000")

            sid = sm.current_session_id
            self.assertIsNotNone(sid)
            sm.auto_triggered_sessions.add(sid)

            # 8 minutes later (within 20-minute merge window)
            sm.handle_packet("read", _pkt_0902(1, 100), "22:08:30.000000")
            sm.handle_packet("read", _pkt_0914(0, 0, 0, 0), "22:08:30.100000")
            dur2 = _emit_reps(sm, "22:08:30", reps=5, peak_mm=140, step_sec=0.15)
            sm.handle_packet("read", _pkt_0902(0, 0), f"22:08:{30 + int(dur2) + 2:02d}.000000")

            self.assertEqual(sm.current_session_id, sid)
            self.assertNotIn(sid, sm.auto_triggered_sessions)
            self.assertIn(sid, sm.retrigger_sessions)

            sessions = telemetry_engine.group_sessions([
                {"date": "2026-12-08", "start_time": "22:00:00", "end_time": "22:00:40", "start_timestamp": 1000.0, "end_timestamp": 1040.0, "tut_sec": 40.0, "max_rom_l": 400, "max_rom_r": 400},
                {"date": "2026-12-08", "start_time": "22:18:40", "end_time": "22:19:10", "start_timestamp": 2120.0, "end_timestamp": 2150.0, "tut_sec": 30.0, "max_rom_l": 140, "max_rom_r": 140},
            ])
            self.assertEqual(len(sessions), 1)
            self.assertEqual(sessions[0]["set_count"], 2)
            self.assertEqual(sessions[0]["sets"][1]["rest_since_prev_sec"], 1080.0)

    def test_tier3_unmatched_junk_ignored_while_protected_set_never_dropped(self):
        tel_sets = [
            {"set_id": "s1", "tut_sec": 32.0, "reps": 10, "max_rom_l": 500, "max_rom_r": 500, "waveform_energy": 18.0},
            {"set_id": "junk_short", "tut_sec": 7.0, "reps": 2, "max_rom_l": 120, "max_rom_r": 120, "waveform_energy": 1.2},
            {"set_id": "protected_extra", "tut_sec": 38.0, "reps": 10, "max_rom_l": 150, "max_rom_r": 150, "waveform_energy": 12.0},
        ]
        cloud_sets = [
            {"actionId": 10, "action_name": "Seated Lat Pulldown", "weight_kg": 30.0, "mode": 0, "mode_name": "Standard", "reps": 10, "duration_sec": 32},
        ]
        aligned, _ = server.Handler._align_sequences(tel_sets, cloud_sets)
        # s1 matched; junk_short (<15s or <5 reps) marked ignored/noise; protected_extra (>=15s and >=5 reps) NEVER dropped!
        self.assertEqual(aligned[0]["action_name"], "Seated Lat Pulldown")
        self.assertTrue(aligned[1]["ignored"])
        self.assertEqual(aligned[1]["confidence"], "noise")
        self.assertFalse(aligned[2]["ignored"])
        self.assertTrue(aligned[2]["protected"])
        self.assertEqual(aligned[2]["confidence"], "unmatched")

    def test_cloud_in_set_drop_set_pre_merge_barbell_curl(self):
        tel_sets = [
            {"set_id": "s15", "tut_sec": 43.0, "reps": 10, "max_rom_l": 160, "max_rom_r": 160, "waveform_energy": 14.0},
            {"set_id": "s16", "tut_sec": 39.0, "reps": 11, "max_rom_l": 160, "max_rom_r": 160, "waveform_energy": 13.5},
            {"set_id": "s17", "tut_sec": 41.0, "reps": 10, "max_rom_l": 155, "max_rom_r": 155, "waveform_energy": 12.8},
        ]
        cloud_sets = [
            {"actionId": 20, "action_name": "Barbell Curl", "weight_kg": 10.0, "mode": 0, "mode_name": "Standard", "reps": 10, "duration_sec": 43},
            {"actionId": 20, "action_name": "Barbell Curl", "weight_kg": 9.5, "mode": 0, "mode_name": "Standard", "reps": 10, "duration_sec": 38},
            {"actionId": 20, "action_name": "Barbell Curl", "weight_kg": 10.0, "mode": 0, "mode_name": "Standard", "reps": 3, "duration_sec": 17},
            {"actionId": 20, "action_name": "Barbell Curl", "weight_kg": 7.5, "mode": 0, "mode_name": "Standard", "reps": 7, "duration_sec": 23},
        ]
        aligned, conf = server.Handler._align_sequences(tel_sets, cloud_sets)
        self.assertEqual(len(aligned), 3)
        self.assertEqual(sum(a["reps"] for a in aligned), 30)
        self.assertTrue(aligned[2]["is_drop_set"])
        self.assertEqual(aligned[2]["drop_detail"], "3x10kg + 7x7.5kg")
        self.assertEqual(aligned[2]["weight_label"], "10 → 7.5 kg")
        self.assertEqual(conf, "high")

    def test_autopilot_retry_503_and_fallback_to_gemini_38_flash(self):
        cfg = {
            "provider": "gemini",
            "endpoint": "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
            "model": "gemini-2.5-pro",
            "apiKey": "test-key",
        }
        status_events = []
        sleeps = []
        called_models = []

        def fake_http(url, method="GET", headers=None, payload=None, timeout=30.0):
            m = payload["model"]
            called_models.append(m)
            if m == "gemini-2.5-pro":
                raise urllib.error.HTTPError(
                    url, 503, "Service Unavailable", {},
                    io.BytesIO(b'{"error":{"message":"This model is currently experiencing high demand."}}')
                )
            return {
                "choices": [{
                    "message": {
                        "content": json.dumps({
                            "format": "myinnox1-routines",
                            "version": 2,
                            "routines": [{
                                "name": "[AI] Day 1",
                                "main": [{"actionId": 1, "sets": 3, "reps": 10, "restSeconds": 90, "weightKg": 20.0, "mode": 0}],
                            }],
                        })
                    }
                }]
            }

        with mock.patch.object(autopilot, "_http_json", side_effect=fake_http):
            parsed, used_model, err = autopilot.call_llm_for_routines(
                cfg,
                "prompt",
                on_status=lambda **kw: status_events.append(kw),
                sleep_fn=lambda sec: sleeps.append(sec),
            )
        self.assertEqual(err, "")
        self.assertIsNotNone(parsed)
        self.assertEqual(used_model, "gemini-2.5-flash")
        self.assertEqual(sleeps, [])
        self.assertEqual(
            called_models,
            ["gemini-2.5-pro", "gemini-2.5-flash"],
        )
        self.assertTrue(any("立即切換至 gemini-2.5-flash" in e["message"] for e in status_events))

        # Verify Fail-Fast across all models when all return 503 (no wasted retries)
        all_503_calls = []
        def always_503(url, method="GET", headers=None, payload=None, timeout=30.0):
            all_503_calls.append(payload["model"])
            raise urllib.error.HTTPError(
                url, 503, "Service Unavailable", {},
                io.BytesIO(b'{"error":{"message":"503 high demand"}}')
            )

        with mock.patch.object(autopilot, "_http_json", side_effect=always_503):
            parsed2, _, err2 = autopilot.call_llm_for_routines(cfg, "prompt", sleep_fn=lambda _: None)
        self.assertIsNone(parsed2)
        self.assertEqual(all_503_calls, ["gemini-2.5-pro", "gemini-2.5-flash", "gemini-4-helium"])

        # Verify starting from gemini-4-helium still reaches gemini-2.5-flash, and all-cloud-503 falls back to local Ollama/LM Studio
        local_calls = []
        local_payloads = []
        def cloud_503_then_local(url, method="GET", headers=None, payload=None, timeout=30.0):
            local_calls.append((url, payload["model"]))
            if "192.168.1.100" not in url:
                raise urllib.error.HTTPError(
                    url, 503, "Service Unavailable", {},
                    io.BytesIO(b'{"error":{"message":"high demand"}}')
                )
            local_payloads.append((payload, timeout))
            return {
                "choices": [{
                    "message": {
                        "content": json.dumps({
                            "format": "myinnox1-routines",
                            "version": 2,
                            "routines": [{
                                "name": "[AI] Day 1",
                                "main": [{"actionId": 1, "sets": 3, "reps": 10, "restSeconds": 90, "weightKg": 20.0, "mode": 0}],
                            }],
                        })
                    }
                }]
            }

        cfg_local = {
            **cfg,
            "model": "gemini-4-helium",
            "localFallbackUrl": "http://192.168.1.100:1234/v1",
            "localFallbackModel": "qwen3:14b",
        }
        with mock.patch.object(autopilot, "_http_json", side_effect=cloud_503_then_local):
            parsed3, used3, err3 = autopilot.call_llm_for_routines(cfg_local, "prompt", sleep_fn=lambda _: None)
        self.assertEqual(err3, "")
        self.assertIsNotNone(parsed3)
        self.assertEqual(used3, "local:qwen3:14b")
        self.assertEqual(len(local_payloads), 1)
        lp, l_timeout = local_payloads[0]
        self.assertEqual(l_timeout, 240.0)
        self.assertEqual(lp.get("reasoning_effort"), "none")
        self.assertEqual(lp.get("options"), {"num_ctx": 12288})
        self.assertTrue(lp["messages"][0]["content"].endswith("/no_think"))
        self.assertEqual(
            local_calls,
            [
                ("https://generativelanguage.googleapis.com/v1beta/openai/chat/completions", "gemini-4-helium"),
                ("https://generativelanguage.googleapis.com/v1beta/openai/chat/completions", "gemini-2.5-pro"),
                ("https://generativelanguage.googleapis.com/v1beta/openai/chat/completions", "gemini-2.5-flash"),
                ("http://192.168.1.100:1234/v1/chat/completions", "qwen3:14b"),
            ],
        )

    def test_schema_normalization_and_empty_main_retry(self):
        # 1. Synonymous key normalization (exercises/mainWorkout -> main, warmup -> warmUp, coolDown -> cooldown)
        raw = {
            "format": "myinnox1-routines",
            "version": 2,
            "routines": [
                {
                    "name": "[AI] Day 1",
                    "warmup": [{"actionId": 1, "sets": 1, "seconds": 30, "restSeconds": 10, "weightKg": 5, "mode": 0}],
                    "exercises": [{"actionId": 2, "sets": 3, "reps": 10, "restSeconds": 90, "weightKg": 20, "mode": 0}],
                    "coolDown": [{"actionId": 3, "sets": 1, "seconds": 30, "restSeconds": 0, "weightKg": 5, "mode": 0}],
                }
            ],
        }
        norm = autopilot.normalize_routines_schema(raw)
        self.assertEqual(len(norm["routines"][0]["main"]), 1)
        self.assertEqual(len(norm["routines"][0]["warmUp"]), 1)
        self.assertEqual(len(norm["routines"][0]["cooldown"]), 1)

        # 2. Empty 'main' array triggers retry with max_tokens=8192 and succeeds on valid output
        cfg = {
            "provider": "gemini",
            "endpoint": "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
            "model": "gemini-3.8-flash",
            "apiKey": "test-key",
        }
        attempts = {"n": 0}
        seen_max_tokens = []
        status_events = []

        def fake_http(url, method="GET", headers=None, payload=None, timeout=30.0):
            attempts["n"] += 1
            seen_max_tokens.append(payload.get("max_tokens"))
            if attempts["n"] == 1:
                return {"choices": [{"message": {"content": json.dumps({"format": "myinnox1-routines", "version": 2, "routines": [{"name": "[AI] Day 1", "main": []}]})}}]}
            return {"choices": [{"message": {"content": json.dumps(raw)}}]}

        with mock.patch.object(autopilot, "_http_json", side_effect=fake_http):
            parsed, used_model, err = autopilot.call_llm_for_routines(
                cfg,
                "prompt",
                on_status=lambda **kw: status_events.append(kw),
                sleep_fn=lambda _: None,
            )
        self.assertEqual(err, "")
        self.assertIsNotNone(parsed)
        self.assertEqual(attempts["n"], 2)
        self.assertEqual(seen_max_tokens, [8192, 8192])
        self.assertTrue(any("課表動作不完整" in e["message"] for e in status_events))

    def test_plan_diff_summary_for_webhook(self):
        old_programs = [{
            "name": "[AI] Day 2 - Upper Pull",
            "mainStepList": [
                {"actionId": 10, "actionName": "Lat Pulldown", "stage": 2, "sets": 4, "count": 10, "sideWeight": 450, "restTime": 90, "mode": 0},
                {"actionId": 15, "actionName": "Seated Row", "stage": 2, "sets": 3, "count": 10, "sideWeight": 350, "restTime": 90, "mode": 2, "modeParam": '{"kgTL1":298,"kgTL2":403,"kgTL3":500}'},
                {"actionId": 20, "actionName": "Barbell Curl", "stage": 2, "sets": 3, "count": 10, "sideWeight": 100, "restTime": 60, "mode": 0},
                {"actionId": 30, "actionName": "Face Pull", "stage": 2, "sets": 3, "count": 12, "sideWeight": 245, "restTime": 60, "mode": 0},
            ],
        }]
        new_bodies = [{
            "name": "[AI] Day 2 - Upper Pull",
            "mainStepList": [
                {"actionId": 10, "actionName": "Lat Pulldown", "stage": 2, "sets": 4, "count": 8, "sideWeight": 475, "restTime": 105, "mode": 0},
                {"actionId": 15, "actionName": "Seated Row", "stage": 2, "sets": 3, "count": 12, "sideWeight": 350, "restTime": 90, "mode": 2, "modeParam": '{"kgTL1":298,"kgTL2":403,"kgTL3":410}'},
                {"actionId": 20, "actionName": "Barbell Curl", "stage": 2, "sets": 3, "count": 10, "sideWeight": 100, "restTime": 90, "mode": 0},
                {"actionId": 40, "actionName": "Rear Delt Fly", "stage": 2, "sets": 3, "count": 12, "sideWeight": 120, "restTime": 60, "mode": 0},
            ],
        }]
        clean_sets = [
            {"actionId": 20, "action_name": "Barbell Curl", "is_drop_set": True, "pause_count": 0},
        ]
        diff = autopilot.compute_plan_diff_summary(
            old_programs,
            new_bodies,
            clean_sets=clean_sets,
            used_model="gemini-4-hydrogen",
            coach_summary="二頭彎舉偵測到組內減磅力竭，維持10kg並延長休息；下拉速度充裕上調2.5kg。",
        )
        self.assertIn("[MyInnoX1] 課表已自動微調（使用模型：gemini-4-hydrogen）", diff["message"])
        self.assertIn("教練點評：二頭彎舉偵測到組內減磅力竭", diff["message"])
        self.assertIn("重量：45kg → 47.5kg | 次數：4×10 → 4×8 | 休息：90s → 105s", diff["message"])
        self.assertIn("重量：35kg（維持） | 次數：3×10 → 3×12 | 行程：kgTL3 500 → 410mm", diff["message"])
        self.assertIn("休息：60s → 90s（組內停頓偏多，延長恢復）", diff["message"])
        self.assertIn("Face Pull 替換為 Rear Delt Fly", diff["message"])

        # Graceful degradation when coach_summary is empty/omitted
        diff_no_coach = autopilot.compute_plan_diff_summary(
            old_programs, new_bodies, clean_sets=clean_sets, used_model="gemini-3.8-flash"
        )
        self.assertNotIn("教練點評", diff_no_coach["message"])

    def test_remarks_constraints_and_alternating_exclusion(self):
        actions = [
            {"id": 674, "name": "Seated Leg Extension", "actionType": 3, "level": 1, "sideNum": 1, "countType": 1, "bodyParts": ["Legs"]},
            {"id": 675, "name": "Seated Alternating Leg Extension", "actionType": 3, "level": 1, "sideNum": 1, "countType": 1, "bodyParts": ["Legs"]},
            {"id": 515, "name": "Alternating Bench Press", "actionType": 3, "level": 1, "sideNum": 1, "countType": 1, "bodyParts": ["Chest"]},
        ]
        settings = {
            "trainingGoal": "fat_loss",
            "daysPerWeek": 5,
            "splitPreference": "auto",
            "customNotes": "Not prefer alternating movements",
            "includeCustomActions": False,
        }
        body_snaps = [{"date": "2026-12-08", "overall": {"weightKg": 77.0, "bodyFatPct": 20.2, "skeletalMuscleKg": 35.0}}]
        prompt = autopilot.build_headless_prompt(actions, settings, body_snaps, [], [])
        self.assertIn("## Constraints & Goal", prompt)
        self.assertIn("Not prefer alternating movements", prompt)
        self.assertIn("Weight 77.0 kg | Body Fat 20.2% | Skeletal Muscle 35.0 kg", prompt)
        self.assertIn("674 | Seated Leg Extension", prompt)
        self.assertNotIn("675 | Seated Alternating Leg Extension", prompt)

        # Validator auto-swaps Seated Alternating Leg Extension (675, 20 reps) -> Seated Leg Extension (674, 10 reps)
        llm_data = {
            "format": "myinnox1-routines",
            "version": 2,
            "routines": [{
                "name": "[AI] Day 3 - Legs",
                "main": [{"actionId": 675, "sets": 3, "reps": 20, "restSeconds": 90, "weightKg": 25.0, "mode": 0}],
            }],
        }
        save_bodies, _, errs = autopilot.validate_and_hydrate_routines(llm_data, actions, settings=settings)
        self.assertEqual(errs, [])
        self.assertEqual(save_bodies[0]["mainStepList"][0]["actionLibraryId"], 674)
        self.assertEqual(save_bodies[0]["mainStepList"][0]["actionName"], "Seated Leg Extension")
        self.assertEqual(save_bodies[0]["mainStepList"][0]["count"], 10)
        self.assertEqual(save_bodies[0]["mainStepList"][0]["groupNum"], 3)
        self.assertEqual(save_bodies[0]["mainStepList"][0]["restTime"], 90)
        for req_k in ("courseType", "smallImg", "detailsImg", "deviceCategory", "sportType", "muscleParts", "deviceTypeList", "partsList"):
            self.assertIn(req_k, save_bodies[0])

        # Validator rejects Alternating action with no bilateral substitute
        llm_bad = {
            "format": "myinnox1-routines",
            "version": 2,
            "routines": [{
                "name": "[AI] Day 1 - Push",
                "main": [{"actionId": 515, "sets": 3, "reps": 10, "restSeconds": 90, "weightKg": 20.0, "mode": 0}],
            }],
        }
        _, _, errs2 = autopilot.validate_and_hydrate_routines(llm_bad, actions, settings=settings)
        self.assertTrue(any("no Alternating" in e for e in errs2))

    def test_baseline_active_plans_injection_and_rest_diff(self):
        actions = [
            {"id": 10, "name": "Bench Press (Bar)", "actionType": 3, "level": 1, "sideNum": 1, "countType": 1, "bodyParts": ["Chest"]},
            {"id": 20, "name": "Seated Row", "actionType": 3, "level": 1, "sideNum": 1, "countType": 1, "bodyParts": ["Back"]},
        ]
        settings = {"trainingGoal": "fat_loss", "daysPerWeek": 5, "splitPreference": "auto", "customNotes": ""}
        current_plans = [{
            "name": "[AI] Day 1 - Upper Push",
            "description": "Upper push",
            "mainStepList": [
                {"actionLibraryId": 10, "actionName": "Bench Press (Bar)", "groupNum": 3, "count": 8, "countType": 1, "restTime": 90, "sideWeight": 325, "mode": 0},
                {"actionLibraryId": 20, "actionName": "Seated Row", "groupNum": 3, "count": 10, "countType": 1, "restTime": 90, "sideWeight": 350, "mode": 0},
            ],
        }]
        prompt = autopilot.build_headless_prompt(actions, settings, [], [], [], current_plans=current_plans)
        self.assertIn("## Current Active Routines (Baseline)", prompt)
        self.assertIn("INCREMENTAL PROGRESSION", prompt)
        self.assertIn("[AI] Day 1 - Upper Push", prompt)

        new_bodies = [{
            "name": "[AI] Day 1 - Upper Push",
            "mainStepList": [
                {"actionLibraryId": 10, "actionName": "Bench Press (Bar)", "groupNum": 3, "count": 8, "countType": 1, "restTime": 90, "sideWeight": 340, "mode": 0},
                {"actionLibraryId": 20, "actionName": "Seated Row", "groupNum": 3, "count": 10, "countType": 1, "restTime": 120, "sideWeight": 350, "mode": 0},
            ],
        }]
        diff = autopilot.compute_plan_diff_summary(current_plans, new_bodies, used_model="gemini-4-hydrogen")
        self.assertIn("Bench Press (Bar): 重量：32.5kg → 34kg | 次數：3×8", diff["changes"])
        self.assertIn("Seated Row: 休息：90s → 120s", diff["changes"])

    def test_chains_rom_calibration_and_strict_double_progression(self):
        actions = [
            {"id": 10, "name": "Bench Press (Bar)", "actionType": 3, "level": 1, "sideNum": 1, "countType": 1, "bodyParts": ["Chest"]},
        ]
        settings = {"trainingGoal": "hypertrophy", "daysPerWeek": 5, "splitPreference": "auto", "customNotes": ""}
        clean_sessions = [{
            "session_id": "2026-12-12_100000",
            "date": "2026-12-12",
            "sets": [{
                "actionId": 10,
                "action_name": "Bench Press (Bar)",
                "mode": 2,
                "reps": 10,
                "max_rom_l": 342,
                "max_rom_r": 338,
                "rom_dropoff_pct": -4.0,
                "avg_vel": 380,
                "tut_sec": 28,
                "rest_since_prev_sec": 90,
            }],
        }]
        recent_workouts = [{
            "startTime": "2026-12-12 10:00:00",
            "extData": [{
                "actionId": 10,
                "powerMode": 2,
                "weight": 200,
                "count": 10,
            }],
        }]
        rom_map = autopilot.extract_action_rom_map(clean_sessions)
        self.assertEqual(rom_map, {10: 340})

        prompt = autopilot.build_headless_prompt(actions, settings, [], clean_sessions, recent_workouts)
        self.assertIn("[Actual Max ROM: 342mm -> set kgTL3: 340]", prompt)
        self.assertIn("[Chains ROM note:", prompt)
        self.assertIn("STRICT Double Progression", prompt)

        llm_out = {
            "format": "myinnox1-routines",
            "version": 2,
            "routines": [{
                "name": "[AI] Day 1 - Push",
                "main": [
                    {"actionId": 10, "sets": 3, "reps": 11, "restSeconds": 90, "weightKg": 20.0, "mode": 2},
                ],
            }],
        }
        save_bodies, _, errs = autopilot.validate_and_hydrate_routines(llm_out, actions, settings=settings, rom_map=rom_map)
        self.assertEqual(errs, [])
        mp = json.loads(save_bodies[0]["mainStepList"][0]["modeParam"])
        self.assertEqual(mp, {"kgTL1": 170, "kgTL2": 230, "kgTL3": 340})

    def test_setup_high_plateau_and_wide_peak_excluded_from_reps_and_tut(self):
        samples = []
        t = 0.0
        # 0s - 13s: High plateau at 480mm with low velocity noise (setup / hold)
        while t < 13.0:
            pos = 0 if t < 0.3 else 480
            vel = 150 if t < 0.5 else 10
            samples.append((round(t, 2), pos, pos, vel, vel))
            t += 0.2
        # 13s - 18s: Pause at 140mm with near-zero velocity
        while t < 18.0:
            samples.append((round(t, 2), 140, 140, 5, 5))
            t += 0.2
        # 18s - 37.2s: 6 clean 3.2s working reps (0 -> 480 -> 0)
        rep_wave = [0, 120, 260, 390, 480, 470, 360, 240, 120, 20, 0]
        for _ in range(6):
            for p in rep_wave:
                vel = 220 if p in (120, 260, 390, 480) else 150
                samples.append((round(t, 2), p, p, vel, vel))
                t += 0.28

        res = telemetry_engine.analyze_set(samples)
        self.assertEqual(res["reps"], 6)
        self.assertLess(res["duration_s"], 22.0)
        self.assertGreater(res["duration_s"], 12.0)
        self.assertEqual(len(res["normalized_rep_profile"]), 16)
        self.assertGreater(res["concentric_eccentric_ratio"], 0.0)

    def test_rom_and_waveform_continuity_flags_mismatch(self):
        prof_a = [0.0, 0.2, 0.5, 0.85, 1.0, 0.9, 0.6, 0.3, 0.1, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]
        tel_sets = [
            {"set_id": "s1", "tut_sec": 35.0, "reps": 10, "max_rom_l": 480, "max_rom_r": 480, "normalized_rep_profile": prof_a, "concentric_eccentric_ratio": 0.9},
            {"set_id": "s2", "tut_sec": 34.0, "reps": 10, "max_rom_l": 465, "max_rom_r": 470, "normalized_rep_profile": prof_a, "concentric_eccentric_ratio": 0.95},
            {"set_id": "s3", "tut_sec": 33.0, "reps": 10, "max_rom_l": 210, "max_rom_r": 215, "normalized_rep_profile": prof_a, "concentric_eccentric_ratio": 0.9},
        ]
        cloud_sets = [
            {"actionId": 50, "action_name": "Straight-Arm Pulldown", "weight_kg": 25.0, "mode": 0, "mode_name": "Standard", "reps": 10, "duration_sec": 35},
            {"actionId": 50, "action_name": "Straight-Arm Pulldown", "weight_kg": 25.0, "mode": 0, "mode_name": "Standard", "reps": 10, "duration_sec": 34},
            {"actionId": 50, "action_name": "Straight-Arm Pulldown", "weight_kg": 25.0, "mode": 0, "mode_name": "Standard", "reps": 10, "duration_sec": 33},
        ]
        aligned, overall = server.Handler._align_sequences(tel_sets, cloud_sets)
        self.assertEqual(aligned[0]["confidence"], "high")
        self.assertEqual(aligned[1]["confidence"], "high")
        self.assertEqual(aligned[2]["confidence"], "mismatch")
        self.assertIn("ROM mismatch", aligned[2]["mismatch_reason"])
        self.assertEqual(overall, "needs_review")

    def test_midnight_crossing_session_merged_with_day_offset(self):
        sessions = telemetry_engine.group_sessions([
            {
                "set_id": "2026-12-17/set_01", "date": "2026-12-17",
                "start_time": "23:52:26", "end_time": "23:53:02",
                "start_timestamp": 1797569546.0, "end_timestamp": 1797569582.0,
                "tut_sec": 36.0, "reps": 10, "max_rom_l": 480, "max_rom_r": 480,
            },
            {
                "set_id": "2026-12-18/set_01", "date": "2026-12-18",
                "start_time": "00:05:00", "end_time": "00:05:40",
                "start_timestamp": 1797570300.0, "end_timestamp": 1797570340.0,
                "tut_sec": 40.0, "reps": 10, "max_rom_l": 470, "max_rom_r": 470,
            },
        ])
        self.assertEqual(len(sessions), 1)
        sess = sessions[0]
        self.assertEqual(sess["date"], "2026-12-17")
        self.assertEqual(sess["set_count"], 2)
        self.assertEqual(sess["end_day_offset"], 1)
        self.assertEqual(sess["end_time_display"], "00:05:40 (+1)")
        self.assertEqual(sess["sets"][1]["day_offset"], 1)
        self.assertEqual(sess["sets"][1]["start_time_display"], "00:05:00 (+1)")
        self.assertEqual(sess["sets"][1]["rest_since_prev_sec"], 718.0)

    def test_weight_off_pulley_adjustment_and_short_rest_filtered(self):
        # Part A1: Explicit OFF (status_flag=0, w_raw=0) must NOT start a set
        with tempfile.TemporaryDirectory() as td:
            sm = collector.WorkoutStateMachine(export_dir=Path(td))
            sm.handle_packet("read", _pkt_0902(0, 0), "23:50:00.000000")
            sm.handle_packet("read", _pkt_0914(0, 0, 0, 0), "23:50:00.100000")
            _emit_reps(sm, "23:50:00", reps=4, peak_mm=350, step_sec=0.15)
            self.assertFalse(sm.in_set)
            self.assertEqual(len(list(Path(td).glob("*/*.json"))), 0)

        # Part A2: status_flag=1, w_raw=0: <3 reps or <150mm ROM discarded, >=3 reps and >=150mm ROM preserved!
        with tempfile.TemporaryDirectory() as td:
            sm = collector.WorkoutStateMachine(export_dir=Path(td))
            # 2 reps -> discarded
            sm.handle_packet("read", _pkt_0902(1, 0), "23:50:00.000000")
            sm.handle_packet("read", _pkt_0914(0, 0, 0, 0), "23:50:00.100000")
            dur_bad = _emit_reps(sm, "23:50:00", reps=2, peak_mm=200, step_sec=0.15)
            sm.handle_packet("read", _pkt_0914(0, 0, 0, 0), f"23:50:{int(dur_bad)+1:02d}.000000")
            sm.handle_packet("read", _pkt_0902(0, 0), f"23:50:{int(dur_bad)+2:02d}.000000")
            self.assertEqual(len(list(Path(td).glob("*/*.json"))), 0)

            # 5 reps, 350mm ROM -> preserved even when w_raw=0!
            sm.handle_packet("read", _pkt_0902(1, 0), "23:51:00.000000")
            sm.handle_packet("read", _pkt_0914(0, 0, 0, 0), "23:51:00.100000")
            dur_ok = _emit_reps(sm, "23:51:00", reps=5, peak_mm=350, step_sec=0.16)
            sm.handle_packet("read", _pkt_0902(0, 0), f"23:51:{int(dur_ok)+2:02d}.000000")
            self.assertEqual(len(list(Path(td).glob("*/*.json"))), 1)

        # Part B: Short rest (<15s) + <=15s TUT + inconsistent ROM/action is filtered & rest recalculated
        tel_sets = [
            {
                "set_id": "s7", "date": "2026-12-17",
                "start_time": "23:52:26", "end_time": "23:53:02",
                "start_timestamp": 1000.0, "end_timestamp": 1036.0,
                "tut_sec": 36.0, "reps": 10, "max_rom_l": 480, "max_rom_r": 480,
            },
            {
                "set_id": "s_adj", "date": "2026-12-17",
                "start_time": "23:53:06", "end_time": "23:53:19",
                "start_timestamp": 1040.0, "end_timestamp": 1053.0,
                "tut_sec": 13.0, "reps": 4, "max_rom_l": 210, "max_rom_r": 210,
            },
            {
                "set_id": "s8", "date": "2026-12-17",
                "start_time": "23:55:00", "end_time": "23:55:35",
                "start_timestamp": 1154.0, "end_timestamp": 1189.0,
                "tut_sec": 35.0, "reps": 10, "max_rom_l": 475, "max_rom_r": 475,
            },
        ]
        cloud_sets = [
            {"actionId": 50, "action_name": "Straight-Arm Pulldown", "weight_kg": 25.0, "mode": 0, "mode_name": "Standard", "reps": 10, "duration_sec": 36},
            {"actionId": 50, "action_name": "Straight-Arm Pulldown", "weight_kg": 25.0, "mode": 0, "mode_name": "Standard", "reps": 10, "duration_sec": 35},
        ]
        aligned, _ = server.Handler._align_sequences(tel_sets, cloud_sets)
        self.assertFalse(aligned[0]["ignored"])
        self.assertTrue(aligned[1]["ignored"])
        self.assertEqual(aligned[1]["confidence"], "noise")
        self.assertFalse(aligned[2]["ignored"])
        self.assertEqual(aligned[2]["rest_since_prev_sec"], 118.0)

    def test_prompt_facts_only_no_prescriptive_tags_and_guardrails(self):
        actions = [
            {"id": 10, "name": "Lat Pulldown", "actionType": 3, "level": 1, "sideNum": 1, "countType": 1, "bodyParts": ["Back"]},
            {"id": 99, "name": "Barbell Hip Thrust", "actionType": 3, "level": 1, "sideNum": 2, "countType": 1, "bodyParts": ["Legs"]},
        ]
        settings = {
            "trainingGoal": "fat_loss",
            "daysPerWeek": 5,
            "splitPreference": "auto",
            "customNotes": "Avoid hip thrust",
            "includeCustomActions": False,
        }
        clean_sessions = [{
            "session_id": "2026-12-17_220000",
            "date": "2026-12-17",
            "sets": [{
                "actionId": 10, "action_name": "Lat Pulldown", "mode": 0, "reps": 10,
                "max_rom_l": 480, "max_rom_r": 475, "rom_dropoff_pct": -12.5,
                "avg_vel": 360, "tut_sec": 34, "rest_since_prev_sec": 65,
                "pause_count": 2, "max_pause_sec": 3.2,
            }],
        }]
        cloud_workouts = [{
            "startTime": "2026-12-17 22:00:00",
            "extData": [{"actionId": 10, "powerMode": 0, "weight": 300, "count": 10}],
        }]
        body_snaps = [
            {"date": "2026-12-01", "overall": {"weightKg": 78.0, "bodyFatPct": 21.0, "skeletalMuscleKg": 35.0}},
            {"date": "2026-12-17", "overall": {"weightKg": 77.2, "bodyFatPct": 20.5, "skeletalMuscleKg": 34.5}},
        ]
        prompt = autopilot.build_headless_prompt(actions, settings, body_snaps, clean_sessions, cloud_workouts)
        self.assertIn("ROM 480/475mm", prompt)
        self.assertIn("Avg Vel 360mm/s", prompt)
        self.assertIn("Rest 65s", prompt)
        self.assertIn("Pauses 2 (max 3.2s)", prompt)
        self.assertIn("VL < 20-25%", prompt)
        self.assertIn("VL 25-40%", prompt)
        self.assertIn("VL > 45%", prompt)
        self.assertNotIn("99 | Barbell Hip Thrust", prompt)
        for forbidden in ("READY TO PROGRESS", "EFFECTIVE STIMULUS", "REST-PAUSE DETECTED", "RECOVERY ALERT", "PLATEAU ALERT"):
            self.assertNotIn(forbidden, prompt)

        # Safety guardrail: single-step weight jump cap against baseline_weights
        llm_spike = {
            "format": "myinnox1-routines",
            "version": 2,
            "routines": [{
                "name": "[AI] Day 1 - Pull",
                "main": [{"actionId": 10, "sets": 3, "reps": 10, "restSeconds": 90, "weightKg": 80.0, "mode": 0}],
            }],
        }
        save_bodies, _, errs = autopilot.validate_and_hydrate_routines(
            llm_spike, actions, settings=settings, baseline_weights={10: 30.0}
        )
        self.assertEqual(errs, [])
        # 30.0 + max(10.0, 30*0.35=10.5) = 40.5 kg -> sideWeight 405
        self.assertEqual(save_bodies[0]["mainStepList"][0]["sideWeight"], 405)

    def test_ui_lang_persistence_prompt_and_notification_templates(self):
        actions = [{"id": 10, "name": "Bench Press (Bar)", "actionType": 3, "level": 1, "sideNum": 1, "countType": 1, "bodyParts": ["Chest"]}]
        settings = {"trainingGoal": "hypertrophy", "daysPerWeek": 5, "splitPreference": "auto", "customNotes": ""}
        prompt_en = autopilot.build_headless_prompt(actions, settings, [], [], [], ui_lang="en")
        prompt_zh = autopilot.build_headless_prompt(actions, settings, [], [], [], ui_lang="zh-HK")
        self.assertIn("concise English sentences", prompt_en)
        self.assertIn("Hong Kong Traditional Chinese chars", prompt_zh)

        old_programs = [{
            "name": "[AI] Day 1 - Push",
            "mainStepList": [
                {"actionId": 10, "actionName": "Bench Press (Bar)", "sets": 3, "count": 8, "sideWeight": 325, "restTime": 90, "mode": 0},
                {"actionId": 20, "actionName": "Belt Squat", "sets": 3, "count": 10, "sideWeight": 600, "restTime": 90, "mode": 2, "modeParam": '{"kgTL1":510,"kgTL2":690,"kgTL3":500}'},
            ],
        }]
        new_bodies = [{
            "name": "[AI] Day 1 - Push",
            "mainStepList": [
                {"actionId": 10, "actionName": "Bench Press (Bar)", "sets": 3, "count": 9, "sideWeight": 325, "restTime": 105, "mode": 0},
                {"actionId": 20, "actionName": "Belt Squat", "sets": 3, "count": 11, "sideWeight": 600, "restTime": 90, "mode": 2, "modeParam": '{"kgTL1":510,"kgTL2":690,"kgTL3":410}'},
            ],
        }]
        diff_en = autopilot.compute_plan_diff_summary(
            old_programs, new_bodies, used_model="gemini-4-hydrogen", coach_summary="Holding weight and adding reps.", ui_lang="en"
        )
        self.assertIn("[MyInnoX1] Routines Auto-Updated (Model: gemini-4-hydrogen)", diff_en["message"])
        self.assertIn("Coach Summary: Holding weight and adding reps.", diff_en["message"])
        self.assertIn("Weight: 32.5kg (hold) | Reps: 3×8 → 3×9 | Rest: 90s → 105s", diff_en["message"])
        self.assertIn("Weight: 60kg (hold) | Reps: 3×10 → 3×11 | ROM: kgTL3 500 → 410mm", diff_en["message"])

        diff_unchanged_en = autopilot.compute_plan_diff_summary(old_programs, old_programs, used_model="gemini-4-hydrogen", ui_lang="en")
        self.assertIn("All parameters unchanged (consolidation phase)", diff_unchanged_en["message"])
        diff_unchanged_zh = autopilot.compute_plan_diff_summary(old_programs, old_programs, used_model="gemini-4-hydrogen", ui_lang="zh-HK")
        self.assertIn("所有動作參數維持不變（鞏固階段）", diff_unchanged_zh["message"])

        # coach_profile.json ui_lang persistence
        with tempfile.TemporaryDirectory() as td:
            cp_path = Path(td) / "coach_profile.json"
            with mock.patch.object(server, "COACH_PROFILE_PATH", cp_path):
                server._sync_coach_profile(settings=settings, body_snaps=[], ui_lang="en")
                self.assertEqual(server._read_coach_profile_lang(), "en")
                # Subsequent sync without ui_lang preserves "en"
                server._sync_coach_profile(settings=settings, body_snaps=[])
                self.assertEqual(json.loads(cp_path.read_text(encoding="utf-8"))["ui_lang"], "en")

    def test_slim_prompt_library_and_history_pruning(self):
        actions = [
            # 10 warmups -> capped to 8
            *[{"id": 100 + i, "name": f"Warmup {i}", "actionType": 2, "level": 1, "sideNum": 0, "countType": 2} for i in range(10)],
            # 10 stretches -> capped to 8
            *[{"id": 200 + i, "name": f"Stretch {i}", "actionType": 1, "level": 1, "sideNum": 0, "countType": 2} for i in range(10)],
            # Bodyweight / Mat / Loop / Banned strength -> excluded
            {"id": 301, "name": "Push Up", "actionType": 3, "level": 1, "sideNum": 0, "countType": 1},
            {"id": 302, "name": "Mat Plank", "actionType": 3, "level": 1, "sideNum": 1, "countType": 2},
            {"id": 303, "name": "Double Loop Pull", "actionType": 3, "level": 1, "sideNum": 1, "countType": 1},
            {"id": 304, "name": "Single Loop Curl", "actionType": 3, "level": 1, "sideNum": 1, "countType": 1},
            {"id": 305, "name": "Barbell Hip Thrust", "actionType": 3, "level": 1, "sideNum": 2, "countType": 1},
            {"id": 306, "name": "Lying Fly", "actionType": 3, "level": 1, "sideNum": 1, "countType": 1},
            {"id": 307, "name": "Lying Rope Crunch", "actionType": 3, "level": 1, "sideNum": 2, "countType": 1},
            # Valid loaded cable strength
            {"id": 401, "name": "Seated Lat Pulldown", "actionType": 3, "level": 1, "sideNum": 1, "countType": 1, "bodyParts": ["Back"]},
        ]
        settings = {"trainingGoal": "fat_loss", "daysPerWeek": 5, "splitPreference": "auto", "customNotes": ""}
        cloud_workouts = [
            # Stale (>45 days) mode 2 on 401 AND banned 305 -> both should be excluded
            {"startTime": "2026-09-01 10:00:00", "extData": [
                {"actionId": 401, "powerMode": 2, "weight": 300, "count": 10},
                {"actionId": 305, "powerMode": 0, "weight": 500, "count": 10},
            ]},
            # Recent (within 45 days) mode 0 on 401 -> kept
            {"startTime": "2026-12-15 10:00:00", "extData": [
                {"actionId": 401, "powerMode": 0, "weight": 350, "count": 10},
            ]},
        ]
        prompt = autopilot.build_headless_prompt(actions, settings, [], [], cloud_workouts)
        self.assertIn("401 | Seated Lat Pulldown", prompt)
        for excluded_id in ("301 |", "302 |", "303 |", "304 |", "305 |", "306 |", "307 |"):
            self.assertNotIn(excluded_id, prompt)
        self.assertIn("107 | Warmup 7", prompt)
        self.assertNotIn("108 | Warmup 8", prompt)
        self.assertIn("207 | Stretch 7", prompt)
        self.assertNotIn("208 | Stretch 8", prompt)
        self.assertIn("401 | Seated Lat Pulldown | per_side | Standard", prompt)
        self.assertNotIn("401 | Seated Lat Pulldown | per_side | Chains", prompt)

    def test_vbt_velocity_loss_and_same_weight_comparison(self):
        # 1. analyze_set computes VL% and MCV for >= 3 reps, omits VL% for < 3 reps
        samples_4 = []
        t = 0.0
        # 4 reps slowing down: concentric times 0.5s, 0.55s, 0.7s, 0.8s over 400mm
        for con_dt in (0.5, 0.55, 0.7, 0.8):
            samples_4.append((round(t, 2), 0, 0, 0, 0))
            samples_4.append((round(t + con_dt * 0.5, 2), 200, 200, 500, 500))
            samples_4.append((round(t + con_dt, 2), 400, 400, 400, 400))
            samples_4.append((round(t + con_dt + 0.5, 2), 200, 200, -300, -300))
            samples_4.append((round(t + con_dt + 1.0, 2), 0, 0, -200, -200))
            t += con_dt + 1.2

        res4 = telemetry_engine.analyze_set(samples_4)
        self.assertEqual(res4["reps"], 4)
        self.assertIsNotNone(res4["velocity_loss_pct"])
        self.assertGreater(res4["velocity_loss_pct"], 20.0)
        self.assertGreater(res4["best_rep_mcv"], res4["min_rep_mcv"])
        self.assertGreater(res4["avg_concentric_sec"], 0.0)
        self.assertGreater(res4["avg_eccentric_sec"], 0.0)

        res1 = telemetry_engine.analyze_set(samples_4[:5])  # 1 rep (< 2)
        self.assertEqual(res1["reps"], 1)
        self.assertIsNone(res1["velocity_loss_pct"])

        # 2. Same-weight cross-day velocity comparison + Min MCV + Peak + Target + Tempo
        clean_same_w = [
            {"date": "2026-12-10", "sets": [{"actionId": 10, "action_name": "Row", "mode": 0, "weight_kg": 30.0, "reps": 10, "max_rom_l": 500, "max_rom_r": 500, "avg_vel": 420}]},
            {"date": "2026-12-17", "sets": [{"actionId": 10, "action_name": "Row", "mode": 0, "weight_kg": 30.0, "reps": 10, "max_rom_l": 525, "max_rom_r": 506, "avg_vel": 450, "peak_vel": 1119, "velocity_loss_pct": 21.5, "best_rep_mcv": 780, "min_rep_mcv": 612, "last_rep_mcv": 612, "avg_eccentric_sec": 2.8, "avg_concentric_sec": 0.7, "rest_since_prev_sec": 128, "pause_count": 0}]},
        ]
        s_same = autopilot.summarize_telemetry_for_prompt(clean_same_w)["10|0"]["summary"]
        self.assertIn("VL 21.5% (MCV 780→612 mm/s, Peak 1119 mm/s)", s_same)
        self.assertIn("prev @30kg: 420mm/s", s_same)
        self.assertIn("Target 585–780 mm/s", s_same)
        self.assertIn("Tempo 2.8s↓/0.7s↑", s_same)

        clean_diff_w = [
            {"date": "2026-12-10", "sets": [{"actionId": 10, "action_name": "Row", "mode": 0, "weight_kg": 25.0, "reps": 10, "max_rom_l": 500, "max_rom_r": 500, "avg_vel": 520}]},
            {"date": "2026-12-17", "sets": [{"actionId": 10, "action_name": "Row", "mode": 0, "weight_kg": 30.0, "reps": 10, "max_rom_l": 525, "max_rom_r": 506, "avg_vel": 450, "peak_vel": 1119, "velocity_loss_pct": 21.5, "best_rep_mcv": 780, "min_rep_mcv": 612, "last_rep_mcv": 612, "rest_since_prev_sec": 128, "pause_count": 0}]},
        ]
        s_diff = autopilot.summarize_telemetry_for_prompt(clean_diff_w)["10|0"]["summary"]
        self.assertIn("VL 21.5% (MCV 780→612 mm/s, Peak 1119 mm/s)", s_diff)
        self.assertNotIn("prev @", s_diff)

        # Fallback movement-type Target MCV
        self.assertEqual(autopilot._default_target_mcv_range("Bench Press"), "400–650 mm/s")
        self.assertEqual(autopilot._default_target_mcv_range("Belt Squat"), "550–800 mm/s")
        self.assertEqual(autopilot._default_target_mcv_range("Romanian Deadlift"), "450–700 mm/s")
        self.assertEqual(autopilot._default_target_mcv_range("Seated Row"), "550–850 mm/s")
        self.assertEqual(autopilot._default_target_mcv_range("Bicep Curl"), "600–1000 mm/s")

    def test_sanity_filter_latest_rom_and_excluded_ids(self):
        # 1. Historical 1467mm outlier and >120s TUT must NOT pollute kgTL3; single-cable 0-20mm must NOT trigger L/R diff
        clean_sessions = [
            {"date": "2026-12-01", "sets": [
                {"actionId": 10, "action_name": "Seated Chest Fly", "mode": 2, "weight_kg": 15.0, "reps": 10, "max_rom_l": 1467, "max_rom_r": 1467, "tut_sec": 35.0},
            ]},
            {"date": "2026-12-17", "sets": [
                {"actionId": 10, "action_name": "Seated Chest Fly", "mode": 2, "weight_kg": 15.0, "reps": 10, "max_rom_l": 562, "max_rom_r": 606, "tut_sec": 34.0, "avg_vel": 420},
                {"actionId": 10, "action_name": "Seated Chest Fly", "mode": 2, "weight_kg": 15.0, "reps": 20, "max_rom_l": 900, "max_rom_r": 900, "tut_sec": 155.0, "avg_vel": 100},
                {"actionId": 20, "action_name": "Face Pull", "mode": 0, "weight_kg": 20.0, "reps": 12, "max_rom_l": 450, "max_rom_r": 12, "tut_sec": 28.0, "avg_vel": 500},
            ]},
        ]
        tel = autopilot.summarize_telemetry_for_prompt(clean_sessions)
        fly_sum = tel["10|2"]["summary"]
        self.assertIn("ROM 562/606mm", fly_sum)
        self.assertIn("[Actual Max ROM: 606mm -> set kgTL3: 600]", fly_sum)
        self.assertNotIn("1467", fly_sum)
        self.assertNotIn("900", fly_sum)

        fp_sum = tel["20|0"]["summary"]
        self.assertNotIn("L/R diff", fp_sum)

        # 2. Banned IDs 509, 646, 575, 602 excluded from Library and History
        actions = [
            {"id": 509, "name": "Belt Hip Thrust", "actionType": 3, "level": 1, "sideNum": 2, "countType": 1},
            {"id": 646, "name": "Weighted Hip Thrust (Bar)", "actionType": 3, "level": 1, "sideNum": 2, "countType": 1},
            {"id": 575, "name": "Lying Fly", "actionType": 3, "level": 1, "sideNum": 1, "countType": 1},
            {"id": 602, "name": "Lying Rope Crunch", "actionType": 3, "level": 1, "sideNum": 2, "countType": 1},
            {"id": 10, "name": "Seated Chest Fly", "actionType": 3, "level": 1, "sideNum": 1, "countType": 1},
        ]
        prompt = autopilot.build_headless_prompt(actions, {"trainingGoal": "fat_loss", "daysPerWeek": 5}, [], clean_sessions, [])
        for bad in ("509 |", "646 |", "575 |", "602 |"):
            self.assertNotIn(bad, prompt)
        self.assertIn("10 | Seated Chest Fly", prompt)

        # 3. Abnormal ROM < 200mm (0/132mm) must NOT overwrite kgTL3, and stale telemetry date must NOT attach to newer Latest date
        sess_abnormal = [
            {"date": "2026-12-09", "sets": [
                {"actionId": 504, "action_name": "Belt Squat", "mode": 0, "weight_kg": 60.0, "reps": 10, "max_rom_l": 420, "max_rom_r": 430, "tut_sec": 30.0, "avg_vel": 600},
            ]},
            {"date": "2026-12-15", "sets": [
                {"actionId": 10, "action_name": "Seated Chest Fly", "mode": 2, "weight_kg": 15.0, "reps": 10, "max_rom_l": 0, "max_rom_r": 132, "tut_sec": 25.0, "avg_vel": 300},
            ]},
        ]
        rom_map_abn = autopilot.extract_action_rom_map(sess_abnormal)
        self.assertNotIn(10, rom_map_abn)
        self.assertEqual(rom_map_abn[504], 430)

        acts_504 = [{"id": 504, "name": "Belt Squat", "actionType": 3, "level": 1, "sideNum": 2, "countType": 1}]
        cw_504 = [{"startTime": "2026-12-15 10:00:00", "extData": [{"actionId": 504, "powerMode": 0, "weight": 600, "count": 10}]}]
        p_504 = autopilot.build_headless_prompt(acts_504, {"trainingGoal": "fat_loss", "daysPerWeek": 5}, [], sess_abnormal, cw_504)
        self.assertIn("Latest (2026-12-15)", p_504)
        self.assertNotIn("Telemetry (2026-12-09)", p_504)

        # 4. Alternating permanently excluded even with empty customNotes, and VBT backfill works on legacy clean_log rows
        acts_alt = [
            {"id": 515, "name": "Alternating Bench Press", "actionType": 3, "level": 1, "sideNum": 1, "countType": 1},
            {"id": 10, "name": "Bench Press", "actionType": 3, "level": 1, "sideNum": 1, "countType": 1},
        ]
        p_alt = autopilot.build_headless_prompt(acts_alt, {"trainingGoal": "fat_loss", "daysPerWeek": 5, "customNotes": ""}, [], [], [])
        self.assertNotIn("515 |", p_alt)
        self.assertTrue(p_alt.startswith("# MyInnoX1 routine builder\n"))

        with tempfile.TemporaryDirectory() as td:
            day_dir = Path(td) / "2026-12-17"
            day_dir.mkdir(parents=True, exist_ok=True)
            (day_dir / "set_01_220000.json").write_text(json.dumps({
                "peaks": [
                    {"rep": 1, "time_s": 1.0, "peak_mm": 400, "concentric_vel": 780, "mcv": 780},
                    {"rep": 2, "time_s": 3.0, "peak_mm": 400, "concentric_vel": 636, "mcv": 636},
                ]
            }), encoding="utf-8")
            rows = [{"date": "2026-12-17", "sets": [{"set_id": "2026-12-17/set_01_220000", "actionId": 10, "action_name": "Bench Press", "reps": 2}]}]
            with mock.patch.object(server, "TELEMETRY_DIR", Path(td)):
                server.Handler._backfill_vbt_on_clean_sessions(rows)
            self.assertEqual(rows[0]["sets"][0]["best_rep_mcv"], 780)
            self.assertEqual(rows[0]["sets"][0]["min_rep_mcv"], 636)
            self.assertEqual(rows[0]["sets"][0]["velocity_loss_pct"], 18.5)

    def test_autopilot_failure_never_sends_success_webhook_and_respects_notify_on_failure(self):
        sess = {"session_id": "2026-12-21_220000", "date": "2026-12-21", "start_time": "22:00:00", "end_time": "22:05:00", "total_session_sec": 300, "total_tut_sec": 40, "avg_rest_sec": 90, "sets": []}
        cfg = {"webhookUrl": "http://ha.local/api/webhook/test", "model": "gemini-4-hydrogen", "apiKey": "k"}

        with tempfile.TemporaryDirectory() as td:
            cp_path = Path(td) / "coach_profile.json"
            with mock.patch.object(server, "COACH_PROFILE_PATH", cp_path), \
                 mock.patch.object(autopilot, "upstream_api", side_effect=OSError("[Errno -5] No address associated with hostname")), \
                 mock.patch.object(autopilot, "send_webhook") as mock_hook:
                # Default notify_on_failure=False -> completely silent on failure
                server._sync_coach_profile(settings={"trainingGoal": "fat_loss", "daysPerWeek": 5}, body_snaps=[], ui_lang="zh-HK", notify_on_failure=False)
                server.Handler._run_autopilot_worker(sess["session_id"], sess, cfg, "tok", "en")
                mock_hook.assert_not_called()

                # notify_on_failure=True -> sends localized failure alert only (never success diff)
                server._sync_coach_profile(settings={"trainingGoal": "fat_loss", "daysPerWeek": 5}, body_snaps=[], ui_lang="zh-HK", notify_on_failure=True)
                server.Handler._run_autopilot_worker(sess["session_id"], sess, cfg, "tok", "en")
                self.assertEqual(mock_hook.call_count, 1)
                payload_zh = mock_hook.call_args[0][1]
                self.assertEqual(payload_zh["event"], "myinnox1_autopilot_failed")
                self.assertEqual(payload_zh["title"], "[MyInnoX1] Auto-Pipeline 失敗")
                self.assertIn("失敗階段：sync_history", payload_zh["message"])
                self.assertIn("Errno -5", payload_zh["message"])

                # English failure alert
                mock_hook.reset_mock()
                server._sync_coach_profile(settings={"trainingGoal": "fat_loss", "daysPerWeek": 5}, body_snaps=[], ui_lang="en", notify_on_failure=True)
                server.Handler._run_autopilot_worker(sess["session_id"], sess, cfg, "tok", "en")
                self.assertEqual(mock_hook.call_count, 1)
                payload_en = mock_hook.call_args[0][1]
                self.assertEqual(payload_en["title"], "[MyInnoX1] Auto-Pipeline Failed")
                self.assertIn("Failed stage: sync_history", payload_en["message"])

    def test_raw_packet_log_written_before_filtering_and_rotated_after_14_days(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            export_dir = base / "telemetry"
            raw_dir = base / "raw"
            raw_dir.mkdir(parents=True, exist_ok=True)
            today = dt.date.today()
            old_d = (today - dt.timedelta(days=20)).isoformat()
            edge_d = (today - dt.timedelta(days=14)).isoformat()
            recent_d = (today - dt.timedelta(days=1)).isoformat()
            # Pre-seed old and recent raw logs relative to today
            old_log = raw_dir / f"{old_d}.log"
            edge_log = raw_dir / f"{edge_d}.log"
            recent_log = raw_dir / f"{recent_d}.log"
            old_log.write_text(f'{{"ts":"{old_d} 10:00:00.000000","op":"0902","hex":"00"}}\n', encoding="utf-8")
            edge_log.write_text(f'{{"ts":"{edge_d} 10:00:00.000000","op":"0902","hex":"00"}}\n', encoding="utf-8")
            recent_log.write_text(f'{{"ts":"{recent_d} 10:00:00.000000","op":"0902","hex":"00"}}\n', encoding="utf-8")

            sm = collector.WorkoutStateMachine(
                export_dir=export_dir,
                raw_dir=raw_dir,
                record_raw=True,
                raw_flush_every=2,
            )
            # Startup cleanup should already have deleted > 14 days old log
            self.assertFalse(old_log.exists())
            self.assertTrue(edge_log.exists())
            self.assertTrue(recent_log.exists())
            # Calling _cleanup_old_raw_logs explicitly on tomorrow's date deletes the 14-day edge log
            removed = sm._cleanup_old_raw_logs(ref_date=today + dt.timedelta(days=1))
            self.assertEqual(removed, 1)
            self.assertFalse(edge_log.exists())
            self.assertTrue(recent_log.exists())

            # Send standby 0x0902 (motor off) + 0x0914 packets that are filtered out by motor_engaged
            today_str = today.isoformat()
            sm.handle_packet("read", _pkt_0902(0, 0), f"{today_str} 18:00:00.100000")
            sm.handle_packet("read", _pkt_0914(150, 150, 100, 100), f"{today_str} 18:00:00.200000")
            sm.flush_raw_log()

            today_log = raw_dir / f"{today_str}.log"
            self.assertTrue(today_log.is_file())
            lines = [json.loads(x) for x in today_log.read_text(encoding="utf-8").splitlines() if x.strip()]
            self.assertEqual([x["op"] for x in lines], ["0902", "0914"])
            self.assertFalse(sm.in_set)
            self.assertEqual(list(export_dir.glob("2026-12-21/set_*.json")), [])

    def test_raw_log_replay_reconstructs_sets_and_respects_force(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            export_1 = base / "telemetry_1"
            raw_dir = base / "raw"
            sm = collector.WorkoutStateMachine(
                export_dir=export_1,
                raw_dir=raw_dir,
                record_raw=True,
                raw_flush_every=10,
            )
            # Record a valid 5-rep set on 2026-12-19
            sm._last_strace_dt = dt.datetime(2026, 12, 19, 20, 0, 0)
            sm.handle_packet("read", _pkt_0902(1, 200), "2026-12-19 20:00:01.000000")
            sm.handle_packet("read", _pkt_0914(0, 0, 0, 0), "2026-12-19 20:00:01.050000")
            _emit_reps(sm, base_hms="20:00:01", reps=5, peak_mm=450, step_sec=0.16)
            sm.finalize_set()

            log_path = raw_dir / "2026-12-19.log"
            self.assertTrue(log_path.is_file())
            self.assertTrue(collector._is_raw_jsonl_log(log_path))

            # Replay into a clean export dir (record_raw=False, overwrite_existing=False)
            export_2 = base / "telemetry_2"
            sm_replay = collector.WorkoutStateMachine(
                export_dir=export_2,
                raw_dir=raw_dir,
                record_raw=False,
                overwrite_existing=False,
            )
            pkt_count = collector.replay_raw_log(log_path, sm_replay)
            self.assertGreater(pkt_count, 10)
            replayed_jsons = sorted((export_2 / "2026-12-19").glob("set_*.json"))
            self.assertEqual(len(replayed_jsons), 1)
            data = json.loads(replayed_jsons[0].read_text(encoding="utf-8"))
            self.assertEqual(data["reps"], 5)

            # Mark existing file and verify non-force replay preserves it
            data["marker"] = "keep"
            replayed_jsons[0].write_text(json.dumps(data), encoding="utf-8")
            sm_replay_noforce = collector.WorkoutStateMachine(
                export_dir=export_2,
                raw_dir=raw_dir,
                record_raw=False,
                overwrite_existing=False,
            )
            collector.replay_raw_log(log_path, sm_replay_noforce)
            after_noforce = json.loads(replayed_jsons[0].read_text(encoding="utf-8"))
            self.assertEqual(after_noforce.get("marker"), "keep")

            # Force replay overwrites existing file
            sm_replay_force = collector.WorkoutStateMachine(
                export_dir=export_2,
                raw_dir=raw_dir,
                record_raw=False,
                overwrite_existing=True,
            )
            collector.replay_raw_log(log_path, sm_replay_force)
            replayed_jsons_after = sorted((export_2 / "2026-12-19").glob("set_*.json"))
            self.assertNotIn("marker", json.loads(replayed_jsons_after[-1].read_text(encoding="utf-8")))

    def test_effective_baseline_filters_failed_trial_sets_and_flags_user_lowered_load(self):
        # 1. Failed heavy trial set (5x42kg) followed by 8x37.5kg must not inflate Peak or Working Baseline
        peak, baseline = autopilot.compute_effective_load_baseline([
            ("2026-12-20", [(42.0, 5), (37.5, 8), (37.5, 8)]),
        ])
        self.assertEqual(peak, (37.5, 8))
        self.assertEqual(baseline, 37.5)

        # 2. Prescribed 39.0kg vs actual 32.0kg emits [USER LOWERED LOAD: prescribed 39.0kg -> actual 32.0kg]
        acts = [{"id": 10, "name": "Bench Press", "actionType": 3, "level": 1, "sideNum": 1, "countType": 1}]
        cw = [{
            "startTime": "2026-12-21 10:00:00",
            "extData": [
                {"actionId": 10, "powerMode": 0, "weight": 390, "count": 4},
                {"actionId": 10, "powerMode": 0, "weight": 320, "count": 10},
                {"actionId": 10, "powerMode": 0, "weight": 320, "count": 10},
            ],
        }]
        cur_plans = [{
            "name": "[AI] Day 1 - Upper",
            "main": [{"actionId": 10, "name": "Bench Press", "sets": 3, "reps": 10, "restSeconds": 90, "weightKg": 39.0, "mode": 0}],
        }]
        prompt = autopilot.build_headless_prompt(
            acts, {"trainingGoal": "fat_loss", "daysPerWeek": 5, "customNotes": ""}, [], [], cw, current_plans=cur_plans
        )
        self.assertIn("Peak: 32.0kg x 10", prompt)
        self.assertIn("Working Baseline: 32.0kg", prompt)
        self.assertIn("[USER LOWERED LOAD: prescribed 39.0kg -> actual 32.0kg]", prompt)
        self.assertIn("Mandatory Load Reduction / User-Lowered Load Rule", prompt)
        self.assertNotIn("Never reduce a logged working load without a reason in the notes.", prompt)

    def test_per_set_telemetry_tempo_and_double_progression_gates(self):
        acts = [{"id": 10, "name": "Bench Press", "actionType": 3, "level": 1, "sideNum": 1, "countType": 1}]
        cw = [{
            "startTime": "2026-12-22 10:00:00",
            "extData": [
                {"actionId": 10, "powerMode": 0, "weight": 200, "count": 10},
                {"actionId": 10, "powerMode": 0, "weight": 390, "count": 10},
                {"actionId": 10, "powerMode": 0, "weight": 390, "count": 8},
            ],
        }]
        clean_sessions = [{
            "date": "2026-12-22",
            "sets": [
                {"actionId": 10, "action_name": "Bench Press", "mode": 0, "start_time": "10:00:00", "reps": 10, "weight_kg": 20.0, "max_rom_l": 450, "max_rom_r": 450, "tut_sec": 30, "velocity_loss_pct": 5.0, "best_rep_mcv": 600, "min_rep_mcv": 570, "avg_eccentric_sec": 2.0, "avg_concentric_sec": 0.6},
                {"actionId": 10, "action_name": "Bench Press", "mode": 0, "start_time": "10:02:00", "reps": 10, "weight_kg": 39.0, "max_rom_l": 480, "max_rom_r": 480, "tut_sec": 35, "velocity_loss_pct": 14.0, "best_rep_mcv": 420, "min_rep_mcv": 361, "avg_eccentric_sec": 2.7, "avg_concentric_sec": 0.8},
                {"actionId": 10, "action_name": "Bench Press", "mode": 0, "start_time": "10:05:00", "reps": 8, "weight_kg": 39.0, "max_rom_l": 470, "max_rom_r": 470, "tut_sec": 32, "velocity_loss_pct": 35.0, "best_rep_mcv": 390, "min_rep_mcv": 253, "avg_eccentric_sec": 1.8, "avg_concentric_sec": 1.0},
            ],
        }]
        prompt = autopilot.build_headless_prompt(
            acts, {"trainingGoal": "fat_loss", "daysPerWeek": 5, "customNotes": ""}, [], clean_sessions, cw
        )
        # Warmup 20kg set must be excluded from Per-Set Breakdown; working sets S1 & S2 must be present with Tempo & MCV
        self.assertNotIn("10x20kg (", prompt)
        self.assertIn("Sets: S1 10x39kg (VL 14%, MCV 420→361, 2.7s↓/0.8s↑) | S2 8x39kg (VL 35%, MCV 390→253, 1.8s↓/1.0s↑)", prompt)
        self.assertIn("12-16 reps", prompt)
        self.assertIn(">= 1.5s↓", prompt)
        self.assertIn("< 1.5s↓", prompt)
        self.assertIn("ROM Drop-off > 15%", prompt)
        self.assertIn("-1.5 ~ 2.5 kg", prompt)
        self.assertIn("quality over blind loading", prompt)

    def test_valley_peak_valley_tempo_matches_tut_per_rep(self):
        # 6 reps: each rep rises 0->500mm in 1.2s (Concentric) and lowers 500->0mm in 3.0s (Eccentric)
        samples = []
        t = 0.0
        dt_step = 0.1
        for _ in range(6):
            # Concentric: 12 steps * 0.1s = 1.2s (0 -> 500mm)
            for k in range(12):
                pos = int(round(500.0 * (k / 12.0)))
                samples.append((round(t, 2), pos, pos, 400, 400))
                t += dt_step
            # Peak at 500mm
            samples.append((round(t, 2), 500, 500, 50, 50))
            t += dt_step
            # Controlled slow Eccentric: 29 steps * 0.1s = 2.9s (500 -> 0mm)
            for k in range(1, 30):
                pos = int(round(500.0 * (1.0 - k / 30.0)))
                samples.append((round(t, 2), pos, pos, 150, 150))
                t += dt_step
            samples.append((round(t, 2), 0, 0, 0, 0))
            t += dt_step

        analysis = telemetry_engine.analyze_set(samples)
        self.assertEqual(analysis["reps"], 6)
        self.assertGreaterEqual(analysis["avg_concentric_sec"], 1.0)
        self.assertLessEqual(analysis["avg_concentric_sec"], 1.5)
        self.assertGreaterEqual(analysis["avg_eccentric_sec"], 2.7)
        self.assertLessEqual(analysis["avg_eccentric_sec"], 3.3)
        tempo_sum = analysis["avg_concentric_sec"] + analysis["avg_eccentric_sec"]
        tut_per_rep = analysis["duration_s"] / analysis["reps"]
        self.assertLess(abs(tempo_sum - tut_per_rep), 0.5)

        # Baseline offset invariance: shifting all positions by +700mm must yield identical Max ROM & ROM Drop-off
        shifted = [(ts, l + 700, r + 700, lv, rv) for (ts, l, r, lv, rv) in samples]
        shifted_analysis = telemetry_engine.analyze_set(shifted)
        self.assertEqual(shifted_analysis["max_rom_mm"], analysis["max_rom_mm"])
        self.assertEqual(shifted_analysis["rom_drop_pct"], analysis["rom_drop_pct"])

    def test_prompt_adapts_dynamically_to_training_goal(self):
        acts = [{"id": 10, "name": "Bench Press", "actionType": 3, "level": 1, "sideNum": 1, "countType": 1}]
        p_fat = autopilot.build_headless_prompt(acts, {"trainingGoal": "fat_loss", "daysPerWeek": 5}, [], [], [])
        p_hyp = autopilot.build_headless_prompt(acts, {"trainingGoal": "hypertrophy", "daysPerWeek": 5}, [], [], [])
        p_str = autopilot.build_headless_prompt(acts, {"trainingGoal": "strength", "daysPerWeek": 5}, [], [], [])

        self.assertIn("**8-12 reps** compounds, **12-16 reps** isolations", p_fat)
        self.assertIn("straight sets by default", p_fat)

        self.assertIn("**10-15 or 12-16 reps** isolations", p_hyp)
        self.assertIn("Drop Set finishers selectively", p_hyp)

        self.assertIn("**4-6 or 5-8 reps** compounds, **8-12 reps** isolations", p_str)
        self.assertIn("avoid Drop Sets", p_str)
        self.assertIn("120-180s", p_str)
        self.assertIn(">= 1.5s↓", p_str)

    def test_dual_mode_progress_only_omits_library_unless_rebuild_split(self):
        acts = [
            {"id": 10, "name": "Bench Press", "actionType": 3, "level": 1, "sideNum": 1, "countType": 1},
            {"id": 20, "name": "Cable Row", "actionType": 3, "level": 1, "sideNum": 2, "countType": 1},
        ]
        cur_plans = [{
            "name": "[AI] Day 1 - Upper",
            "main": [{"actionId": 10, "name": "Bench Press", "sets": 3, "reps": 10, "restSeconds": 90, "weightKg": 30.0, "mode": 0}],
        }]
        # Default (rebuild_split=False) -> Progress-Only mode: no ## Library, has baseline skeleton & VBT rules
        p_prog = autopilot.build_headless_prompt(acts, {"trainingGoal": "fat_loss", "daysPerWeek": 5}, [], [], [], current_plans=cur_plans)
        self.assertNotIn("## Library", p_prog)
        self.assertNotIn("from Library", p_prog)
        self.assertNotIn("library table", p_prog.lower())
        self.assertNotIn("from the library", p_prog.lower())
        self.assertIn("PROGRESS-ONLY MODE", p_prog)
        self.assertIn("## Current Active Routines (Baseline)", p_prog)
        self.assertIn("VL < 20-25%", p_prog)
        self.assertIn(">= 1.5s↓", p_prog)

        # rebuild_split=True -> includes ## Library for manual split/exercise rebuild
        p_rebuild = autopilot.build_headless_prompt(
            acts, {"trainingGoal": "fat_loss", "daysPerWeek": 5}, [], [], [], current_plans=cur_plans, rebuild_split=True
        )
        self.assertIn("## Library", p_rebuild)
        self.assertIn("20 | Cable Row", p_rebuild)

    def test_notify_ha_plan_updated_manual_import_and_autopilot(self):
        with mock.patch.object(autopilot, "send_webhook") as mock_hook:
            # Empty webhook -> False, no call
            self.assertFalse(autopilot.notify_ha_plan_updated("", source="manual_import", routine_count=3))
            mock_hook.assert_not_called()

            # Manual JSON Import (zh-HK)
            ok_zh = autopilot.notify_ha_plan_updated(
                "http://ha.local/api/webhook/test",
                source="manual_import",
                coach_summary="臥推輕鬆完成，加磅1.5kg。",
                routine_count=2,
                ui_lang="zh-HK",
                extra={"routines": ["[AI] Day 1 - Push", "[AI] Day 2 - Pull"]},
            )
            self.assertTrue(ok_zh)
            self.assertEqual(mock_hook.call_count, 1)
            p_zh = mock_hook.call_args[0][1]
            self.assertEqual(p_zh["event"], "myinnox1_manual_import")
            self.assertIn("手動貼入課表", p_zh["title"])
            self.assertIn("Manual JSON Import", p_zh["message"])
            self.assertIn("2 份", p_zh["message"])
            self.assertIn("臥推輕鬆完成，加磅1.5kg。", p_zh["message"])
            self.assertIn("[AI] Day 1 - Push", p_zh["message"])

            # Manual JSON Import (en)
            mock_hook.reset_mock()
            ok_en = autopilot.notify_ha_plan_updated(
                "http://ha.local/api/webhook/test",
                source="manual_import",
                coach_summary="Progressed bench press +1.5kg.",
                routine_count=1,
                ui_lang="en",
            )
            self.assertTrue(ok_en)
            p_en = mock_hook.call_args[0][1]
            self.assertEqual(p_en["title"], "[MyInnoX1] Manual JSON Import Applied")
            self.assertIn("Source: Manual JSON Import | Routines applied: 1", p_en["message"])
            self.assertIn("Progressed bench press +1.5kg.", p_en["message"])

    def test_single_day_mode_slims_baseline_and_history_to_target_weekday(self):
        acts = [
            {"id": 10, "name": "Bench Press", "actionType": 3, "level": 1, "sideNum": 1, "countType": 1},
            {"id": 20, "name": "Cable Row", "actionType": 3, "level": 1, "sideNum": 2, "countType": 1},
            {"id": 30, "name": "Squat", "actionType": 3, "level": 1, "sideNum": 2, "countType": 1},
        ]
        cur_plans = [
            {"name": "[AI] Mon - Push", "main": [{"actionId": 10, "name": "Bench Press", "sets": 3, "reps": 10, "restSeconds": 90, "weightKg": 30.0, "mode": 0}]},
            {"name": "[AI] Tue - Pull", "main": [{"actionId": 20, "name": "Cable Row", "sets": 3, "reps": 10, "restSeconds": 90, "weightKg": 40.0, "mode": 0}]},
            {"name": "[AI] Wed - Legs", "main": [{"actionId": 30, "name": "Squat", "sets": 3, "reps": 10, "restSeconds": 90, "weightKg": 50.0, "mode": 0}]},
        ]
        cw = [{
            "startTime": "2026-12-22 10:00:00",
            "extData": [
                {"actionId": 10, "powerMode": 0, "weight": 300, "count": 10},
                {"actionId": 20, "powerMode": 0, "weight": 400, "count": 10},
                {"actionId": 30, "powerMode": 0, "weight": 500, "count": 10},
            ],
        }]
        body = [{"date": "2026-12-22", "overall": {"weightKg": 77.0, "bodyFatPct": 20.0, "skeletalMuscleKg": 35.0}}]
        p = autopilot.build_headless_prompt(
            acts, {"trainingGoal": "fat_loss", "daysPerWeek": 5}, body, [], cw,
            current_plans=cur_plans, single_day=True, target_weekday="tue",
        )
        self.assertNotIn("## Library", p)
        self.assertIn("SINGLE-DAY / TODAY ONLY MODE (TUE", p)
        self.assertIn("[AI] Tue - Pull", p)
        self.assertNotIn("[AI] Mon - Push", p)
        self.assertNotIn("[AI] Wed - Legs", p)
        self.assertIn("20 | Cable Row", p)
        self.assertNotIn("10 | Bench Press", p)
        self.assertNotIn("30 | Squat", p)
        self.assertIn("Body Composition (2026-12-22)", p)
        self.assertIn("VL < 20-25%", p)

        # Validate 1-routine hydration succeeds with expected_days=1
        single_out = {
            "format": "myinnox1-routines",
            "version": 2,
            "routines": [{"name": "[AI] Tue - Pull", "main": [{"actionId": 20, "sets": 3, "reps": 11, "restSeconds": 90, "weightKg": 40.0, "mode": 0}]}],
            "schedule": [{"weekday": "tue", "routine": "[AI] Tue - Pull"}],
        }
        bodies, _, errs = autopilot.validate_and_hydrate_routines(single_out, acts, expected_days=1)
        self.assertEqual(errs, [])
        self.assertEqual(len(bodies), 1)

    def test_single_day_last_completed_and_prescribed_default_reps_lock(self):
        acts = [
            {"id": 10, "name": "Bench Press", "actionType": 3, "level": 1, "sideNum": 1, "countType": 1},
            {"id": 20, "name": "Cable Row", "actionType": 3, "level": 1, "sideNum": 2, "countType": 1},
            {"id": 30, "name": "Lat Pulldown", "actionType": 3, "level": 1, "sideNum": 2, "countType": 1},
        ]
        cur_plans = [
            {"name": "[AI] Day 1 - Push", "main": [{"actionId": 10, "sets": 3, "reps": 9, "restSeconds": 90, "weightKg": 30.0, "mode": 0}]},
            {"name": "[AI] Day 2 - Upper Pull", "main": [
                {"actionId": 20, "sets": 3, "reps": 11, "restSeconds": 90, "weightKg": 40.0, "mode": 0},
                {"actionId": 30, "sets": 3, "reps": 10, "restSeconds": 90, "weightKg": 35.0, "mode": 0},
            ]},
        ]
        cw = [
            {"createTime": "2026-12-20 18:00:00", "extData": [{"actionId": 10, "powerMode": 0, "weight": 300, "count": 9}]},
            {"createTime": "2026-12-22 19:00:00", "extData": [
                {"actionId": 20, "powerMode": 0, "weight": 400, "count": 11},
                {"actionId": 30, "powerMode": 0, "weight": 350, "count": 10},
            ]},
        ]
        det = autopilot.detect_last_completed_day(cur_plans, cw)
        self.assertIsNotNone(det)
        self.assertEqual(det["matched_plan"]["name"], "[AI] Day 2 - Upper Pull")
        self.assertEqual(det["last_date"], "2026-12-22")

        next_plan = autopilot.pick_single_day_plan(cur_plans, "next_day", cloud_workouts=cw)
        self.assertEqual(next_plan["name"], "[AI] Day 1 - Push")

        p = autopilot.build_headless_prompt(
            acts, {"trainingGoal": "fat_loss", "daysPerWeek": 5}, [], [], cw,
            current_plans=cur_plans, single_day=True, target_weekday="last_completed",
        )
        self.assertIn("[AI] Day 2 - Upper Pull", p)
        self.assertNotIn("[AI] Day 1 - Push", p)
        self.assertIn("[Prescribed Default: 3x11 @ 40kg]", p)
        self.assertIn("Default `reps` Baseline Lock", p)

    def test_manual_range_trim_recalculates_vbt_and_syncs_clean_log(self):
        # Build synthetic 4-rep waveform where Rep 1 (0..3s) is fast setup, Reps 2-3 (4..10s) are clean,
        # and Rep 4 (11..15s) is a slow fatigued/junk rep.
        samples = []
        t = 0.0
        def _add_rep(start_t, up_sec, down_sec, peak_mm):
            nonlocal t
            steps_up = max(2, int(round(up_sec / 0.1)))
            steps_dn = max(2, int(round(down_sec / 0.1)))
            vel_up = int(round(peak_mm / max(0.1, up_sec)))
            vel_dn = int(round(peak_mm / max(0.1, down_sec)))
            for k in range(steps_up + 1):
                pos = int(round(peak_mm * (k / steps_up)))
                samples.append((round(start_t + k * 0.1, 2), pos, pos, vel_up, vel_up))
            for k in range(1, steps_dn + 1):
                pos = int(round(peak_mm * (1.0 - k / steps_dn)))
                samples.append((round(start_t + (steps_up + k) * 0.1, 2), pos, pos, -vel_dn, -vel_dn))
            t = start_t + (steps_up + steps_dn) * 0.1

        _add_rep(0.0, 0.5, 1.0, 500)   # Rep 1: MCV ~1000 mm/s (0.0 - 1.5s)
        _add_rep(2.0, 0.8, 1.5, 500)   # Rep 2: MCV ~625 mm/s (2.0 - 4.3s)
        _add_rep(4.8, 1.0, 1.5, 500)   # Rep 3: MCV ~500 mm/s (4.8 - 7.3s)
        _add_rep(8.0, 2.0, 1.5, 500)   # Rep 4: MCV ~250 mm/s (8.0 - 11.5s)

        full_res = telemetry_engine.analyze_set(samples)
        self.assertEqual(full_res["reps"], 4)
        self.assertIsNotNone(full_res["velocity_loss_pct"])

        # Trim to [1.8, 7.6] -> keeps only Rep 2 & Rep 3 (excludes Rep 1 & Rep 4)
        trimmed_res = telemetry_engine.analyze_set(samples, manual_range=(1.8, 7.6))
        self.assertEqual(trimmed_res["reps"], 2)
        self.assertEqual(trimmed_res["manual_range"], [1.8, 7.6])
        self.assertNotEqual(trimmed_res["velocity_loss_pct"], full_res["velocity_loss_pct"])
        self.assertLess(trimmed_res["velocity_loss_pct"], full_res["velocity_loss_pct"])

        # HTTP endpoint test: POST /api/telemetry/sets/<set_id>/trim preserves CSV, updates JSON & clean_training_log.jsonl
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            day_dir = tmp_path / "2026-12-25"
            day_dir.mkdir(parents=True, exist_ok=True)
            set_id = "2026-12-25/set_01_120000"
            csv_path = day_dir / "set_01_120000.csv"
            json_path = day_dir / "set_01_120000.json"
            clean_path = tmp_path / "clean_training_log.jsonl"

            csv_lines = ["time_s,left_pos_mm,right_pos_mm,left_vel,right_vel"] + [
                f"{s[0]},{s[1]},{s[2]},{s[3]},{s[4]}" for s in samples
            ]
            csv_text = "\n".join(csv_lines) + "\n"
            csv_path.write_text(csv_text, encoding="utf-8")
            json_path.write_text(json.dumps({
                "set_id": set_id, "date": "2026-12-25", "start_time": "12:00:00",
                "end_time": "12:00:12", "reps": full_res["reps"],
                "velocity_loss_pct": full_res["velocity_loss_pct"],
            }), encoding="utf-8")
            clean_path.write_text(json.dumps({
                "session_id": "2026-12-25_120000",
                "date": "2026-12-25",
                "sets": [{"set_id": set_id, "reps": full_res["reps"], "velocity_loss_pct": full_res["velocity_loss_pct"]}],
            }) + "\n", encoding="utf-8")

            orig_tel, orig_clean = server.TELEMETRY_DIR, server.CLEAN_TRAINING_LOG_PATH
            server.TELEMETRY_DIR = tmp_path
            server.CLEAN_TRAINING_LOG_PATH = clean_path
            try:
                import threading
                import urllib.request
                from http.server import ThreadingHTTPServer
                httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
                port = httpd.server_address[1]
                th = threading.Thread(target=httpd.serve_forever, daemon=True)
                th.start()
                try:
                    req = urllib.request.Request(
                        f"http://127.0.0.1:{port}/api/telemetry/sets/2026-12-25%2Fset_01_120000/trim",
                        data=json.dumps({"manual_range": [1.8, 7.6]}).encode("utf-8"),
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    with urllib.request.urlopen(req, timeout=5) as resp:
                        out = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(out["reps"], 2)
                    self.assertEqual(out["manual_range"], [1.8, 7.6])
                    self.assertEqual(csv_path.read_text(encoding="utf-8"), csv_text)

                    clean_rows = server.Handler._read_clean_log()
                    self.assertEqual(clean_rows[0]["sets"][0]["reps"], 2)
                    self.assertEqual(clean_rows[0]["sets"][0]["manual_range"], [1.8, 7.6])
                    self.assertEqual(clean_rows[0]["sets"][0]["velocity_loss_pct"], out["velocity_loss_pct"])

                    # Reset Auto restores original full auto-filtered reps and clears manual_range
                    req_reset = urllib.request.Request(
                        f"http://127.0.0.1:{port}/api/telemetry/sets/2026-12-25%2Fset_01_120000/trim",
                        data=json.dumps({"reset": True, "manual_range": None}).encode("utf-8"),
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    with urllib.request.urlopen(req_reset, timeout=5) as resp:
                        out_reset = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(out_reset["reps"], 4)
                    self.assertIsNone(out_reset["manual_range"])
                finally:
                    httpd.shutdown()
                    httpd.server_close()
            finally:
                server.TELEMETRY_DIR = orig_tel
                server.CLEAN_TRAINING_LOG_PATH = orig_clean

    def test_pipeline_status_elapsed_sec_sanity_and_monotonic(self):
        with server.PIPELINE_STATUS_LOCK:
            orig = dict(server.PIPELINE_STATUS)
        try:
            server._update_pipeline_status(
                running=False,
                step="completed",
                started_ts=100.0,
                finished_ts=142.5,
            )
            snap = server._get_pipeline_status_snapshot()
            self.assertEqual(snap["elapsed_sec"], 42.5)

            # Corrupt/epoch mismatch (> 86400s) must clamp safely to 0.0
            server._update_pipeline_status(
                running=False,
                step="completed",
                started_ts=100.0,
                finished_ts=1795279185.0,
            )
            snap_bad = server._get_pipeline_status_snapshot()
            self.assertEqual(snap_bad["elapsed_sec"], 0.0)
        finally:
            with server.PIPELINE_STATUS_LOCK:
                server.PIPELINE_STATUS.clear()
                server.PIPELINE_STATUS.update(orig)

    def test_call_llm_for_routines_respects_en_ui_lang(self):
        from unittest.mock import patch
        statuses = []
        def _fake_http(url, method="GET", headers=None, payload=None, timeout=10.0):
            if "11434" in url or "1234" in url:
                return {"choices": [{"message": {"content": json.dumps({
                    "format": "myinnox1-routines", "version": 2,
                    "routines": [{"name": "[AI] Day 1", "main": [{"actionId": 10, "sets": 3, "reps": 10}]}],
                })}}]}
            raise RuntimeError("HTTP 503: high demand")

        with patch.object(autopilot, "_http_json", side_effect=_fake_http):
            parsed, used, err = autopilot.call_llm_for_routines(
                {
                    "provider": "gemini",
                    "model": "gemini-2.5-pro",
                    "endpoint": "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
                    "localFallbackUrl": "http://127.0.0.1:11434/v1/chat/completions",
                    "localFallbackModel": "qwen3:14b",
                },
                "test prompt",
                on_status=lambda **kw: statuses.append(kw.get("message", "")),
                sleep_fn=lambda _: None,
                ui_lang="en",
            )
        self.assertEqual(err, "")
        self.assertEqual(used, "local:qwen3:14b")
        self.assertTrue(any("All cloud models busy, switching to local model (qwen3:14b)" in m for m in statuses))
        self.assertFalse(any("\u4e00" <= ch <= "\u9fff" for m in statuses for ch in m))

    def test_manual_reps_override_reset_and_sync_clean_log(self):
        samples = [
            (0.0, 0, 0, 0, 0),
            (0.5, 500, 500, 1000, 1000),
            (1.5, 0, 0, -500, -500),
            (2.0, 500, 500, 800, 800),
            (3.0, 0, 0, -500, -500),
            (3.5, 500, 500, 600, 600),
            (4.5, 0, 0, -500, -500),
        ]
        res = telemetry_engine.analyze_set(samples)
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            day_dir = tmp_path / "2026-12-26"
            day_dir.mkdir(parents=True, exist_ok=True)
            set_id = "2026-12-26/set_01_010000"
            csv_path = day_dir / "set_01_010000.csv"
            json_path = day_dir / "set_01_010000.json"
            clean_path = tmp_path / "clean_training_log.jsonl"

            csv_text = "time_s,left_pos_mm,right_pos_mm,left_vel,right_vel\n" + "\n".join(
                f"{s[0]},{s[1]},{s[2]},{s[3]},{s[4]}" for s in samples
            ) + "\n"
            csv_path.write_text(csv_text, encoding="utf-8")
            json_path.write_text(json.dumps({
                "set_id": set_id, "date": "2026-12-26", "start_time": "01:00:00",
                "reps": res["reps"], "velocity_loss_pct": res["velocity_loss_pct"],
                "best_rep_mcv": res["best_rep_mcv"], "min_rep_mcv": res["min_rep_mcv"],
            }), encoding="utf-8")
            clean_path.write_text(json.dumps({
                "session_id": "2026-12-26_010000", "date": "2026-12-26",
                "sets": [{
                    "set_id": set_id, "reps": res["reps"],
                    "velocity_loss_pct": res["velocity_loss_pct"],
                    "best_rep_mcv": res["best_rep_mcv"], "min_rep_mcv": res["min_rep_mcv"],
                }],
            }) + "\n", encoding="utf-8")

            orig_tel, orig_clean = server.TELEMETRY_DIR, server.CLEAN_TRAINING_LOG_PATH
            server.TELEMETRY_DIR = tmp_path
            server.CLEAN_TRAINING_LOG_PATH = clean_path
            try:
                import threading
                import urllib.request
                from http.server import ThreadingHTTPServer
                httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
                port = httpd.server_address[1]
                th = threading.Thread(target=httpd.serve_forever, daemon=True)
                th.start()
                try:
                    # Override reps to 10 (e.g. synced from Official History)
                    req = urllib.request.Request(
                        f"http://127.0.0.1:{port}/api/telemetry/sets/2026-12-26%2Fset_01_010000/reps",
                        data=json.dumps({"manual_reps": 10}).encode("utf-8"),
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    with urllib.request.urlopen(req, timeout=5) as resp:
                        out = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(out["reps"], 10)
                    self.assertEqual(out["manual_reps"], 10)
                    self.assertEqual(out["velocity_loss_pct"], res["velocity_loss_pct"])
                    self.assertEqual(csv_path.read_text(encoding="utf-8"), csv_text)

                    clean_rows = server.Handler._read_clean_log()
                    self.assertEqual(clean_rows[0]["sets"][0]["reps"], 10)
                    self.assertEqual(clean_rows[0]["sets"][0]["manual_reps"], 10)
                    self.assertEqual(clean_rows[0]["sets"][0]["velocity_loss_pct"], res["velocity_loss_pct"])

                    # Reset back to auto-computed reps
                    req_reset = urllib.request.Request(
                        f"http://127.0.0.1:{port}/api/telemetry/sets/2026-12-26%2Fset_01_010000/reps",
                        data=json.dumps({"reset": True, "manual_reps": None}).encode("utf-8"),
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    with urllib.request.urlopen(req_reset, timeout=5) as resp:
                        out_reset = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(out_reset["reps"], res["reps"])
                    self.assertIsNone(out_reset["manual_reps"])

                    clean_rows_after = server.Handler._read_clean_log()
                    self.assertEqual(clean_rows_after[0]["sets"][0]["reps"], res["reps"])
                    self.assertIsNone(clean_rows_after[0]["sets"][0]["manual_reps"])
                finally:
                    httpd.shutdown()
                    httpd.server_close()
            finally:
                server.TELEMETRY_DIR = orig_tel
                server.CLEAN_TRAINING_LOG_PATH = orig_clean

    def test_high_plateau_artifact_and_gap_cutoff_filtered_from_vbt(self):
        # Simulate Belt Squat Set #4: 10 normal reps (~450mm, 0-37s) + 12s bottom rest (37-49s)
        # + 800mm unrack/hang plateau (49-65s) with slow 94mm/s concentric rise.
        def _build_samples(include_gap: bool):
            samples = []
            t = 0.0
            dt_step = 0.1
            for r in range(10):
                # Concentric: ~0.9s to 450mm (~500 -> 420 mm/s)
                con_steps = 9 if r < 5 else 10
                for k in range(con_steps):
                    pos = int(round(450.0 * (k / con_steps)))
                    samples.append((round(t, 2), pos, pos, 460, 460))
                    t += dt_step
                samples.append((round(t, 2), 450, 450, 30, 30))
                t += dt_step
                # Eccentric: 2.0s back to 0mm
                for k in range(1, 21):
                    pos = int(round(450.0 * (1.0 - k / 20.0)))
                    samples.append((round(t, 2), pos, pos, -220, -220))
                    t += dt_step
                samples.append((round(t, 2), 0, 0, 0, 0))
                t += dt_step
            if include_gap:
                # 12s bottom rest at 20mm (< 15% of 450mm)
                for _ in range(120):
                    samples.append((round(t, 2), 20, 20, 0, 0))
                    t += dt_step
            # 800mm high plateau artifact (rises slowly ~94mm/s, holds > 640mm for 6s with jitter)
            for k in range(1, 86):
                pos = int(round(800.0 * (k / 85.0)))
                samples.append((round(t, 2), pos, pos, 94, 94))
                t += dt_step
            for k in range(60):
                jitter_v = 40 if (k % 2 == 0) else -40
                samples.append((round(t, 2), 795 + (k % 5), 795 + (k % 5), jitter_v, jitter_v))
                t += dt_step
            for k in range(1, 11):
                pos = int(round(800.0 * (1.0 - k / 10.0)))
                samples.append((round(t, 2), pos, pos, -400, -400))
                t += dt_step
            return samples

        res_with_gap = telemetry_engine.analyze_set(_build_samples(include_gap=True))
        self.assertEqual(res_with_gap["reps"], 10)
        self.assertGreaterEqual(res_with_gap["filtered_artifact_reps"], 1)
        self.assertGreaterEqual(res_with_gap["min_rep_mcv"], 350)
        self.assertIsNotNone(res_with_gap["velocity_loss_pct"])
        self.assertLess(res_with_gap["velocity_loss_pct"], 25.0)

        # Even without a >5s bottom gap, High-Plateau Artifact filter (>1.35*median & >2s at >=80% peak) catches it
        res_no_gap = telemetry_engine.analyze_set(_build_samples(include_gap=False))
        self.assertEqual(res_no_gap["reps"], 10)
        self.assertGreaterEqual(res_no_gap["filtered_artifact_reps"], 1)
        self.assertGreaterEqual(res_no_gap["min_rep_mcv"], 350)
        self.assertLess(res_no_gap["velocity_loss_pct"], 25.0)


if __name__ == "__main__":
    unittest.main()
