#!/usr/bin/env python3
"""
Local proxy + static server for the INNODIGYM Power program editor.

Why a proxy: power.renhesports.com doesn't send CORS headers, so the browser
can't call it directly from a page served on localhost. This process forwards
anything under /api/* to the real API, unmodified, and serves the static
frontend for everything else. It stores no credentials itself — the token
lives only in the browser (localStorage) and is forwarded per-request via the
Authorization header the frontend sets.
"""
import base64
import csv
import hashlib
import hmac
import http.server
import io
import json
import os
import re
import secrets
import subprocess
import threading
import time
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta
from email.parser import BytesParser
from email.policy import default as email_policy
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlsplit

try:
    import collector
except ImportError:
    collector = None
try:
    import autopilot
except ImportError:
    autopilot = None
try:
    import telemetry_engine
except ImportError:
    telemetry_engine = None

UPSTREAM = "https://power.renhesports.com"
PORT = 8787
DATA_DIR = Path(__file__).resolve().parent / "data"
BODY_METRICS_PATH = DATA_DIR / "body_metrics.json"
BODY_COMPOSITION_HISTORY_PATH = DATA_DIR / "body_composition_history.json"
BODY_METRICS_LOCK = threading.Lock()
AI_COACH_SETTINGS_PATH = DATA_DIR / "ai_coach_settings.json"
COACH_PROFILE_PATH = DATA_DIR / "coach_profile.json"
AI_COACH_SETTINGS_LOCK = threading.Lock()
TELEMETRY_DIR = DATA_DIR / "telemetry"
CLEAN_TRAINING_LOG_PATH = DATA_DIR / "clean_training_log.jsonl"
CLEAN_LOG_LOCK = threading.Lock()
AUTH_CACHE_PATH = DATA_DIR / "auth_cache.json"
SECRET_KEY_PATH = DATA_DIR / ".secret_key"
SESSION_COOKIE_MAX_AGE = 90 * 24 * 3600  # 90 days
AUTOPILOT_CONFIG_PATH = DATA_DIR / "autopilot_config.json"
APP_CONFIG_PATH = DATA_DIR / "config.json"
AUTOPILOT_STATE_PATH = DATA_DIR / "autopilot_state.json"
AUTOPILOT_LOCK = threading.Lock()
MODE_LABELS = {0: "Standard", 1: "Eccentric", 2: "Chains", 3: "Speed"}

DEFAULT_AUTOPILOT_CONFIG = {
    "enabled": True,
    "provider": "gemini",
    "endpoint": "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
    "model": "gemini-2.5-pro",
    "apiKey": "",
    "webhookUrl": "",
    "localFallbackUrl": "",
    "localFallbackModel": "",
}

PIPELINE_STALE_TIMEOUT_SEC = 600.0
PIPELINE_STATUS_LOCK = threading.Lock()
PIPELINE_STATUS = {
    "running": False,
    "progress": 0,
    "step": "idle",
    "message": "",
    "active_model": "",
    "error": None,
    "session_id": None,
    "saved_routines": [],
    "started_ts": None,
    "finished_ts": None,
}


def _update_pipeline_status(**fields):
    with PIPELINE_STATUS_LOCK:
        PIPELINE_STATUS.update(fields)


def _expire_stale_pipeline_if_needed():
    """Reset PIPELINE_STATUS if a background job has been running past PIPELINE_STALE_TIMEOUT_SEC."""
    now_mono = time.monotonic()
    with PIPELINE_STATUS_LOCK:
        st = PIPELINE_STATUS.get("started_ts")
        if PIPELINE_STATUS.get("running") and st is not None and (now_mono - st) > PIPELINE_STALE_TIMEOUT_SEC:
            ui_lang = _read_coach_profile_lang()
            timeout_msg = (
                "❌ Failed: Auto-Pipeline timed out (status auto-reset)"
                if ui_lang == "en"
                else "❌ 失敗：Auto-Pipeline 執行逾時（已自動重置狀態）"
            )
            PIPELINE_STATUS.update({
                "running": False,
                "step": "failed",
                "message": timeout_msg,
                "error": "Pipeline timed out (stale job auto-reset)",
                "finished_ts": now_mono,
            })


def _get_pipeline_status_snapshot():
    _expire_stale_pipeline_if_needed()
    with PIPELINE_STATUS_LOCK:
        snap = dict(PIPELINE_STATUS)
    st = snap.pop("started_ts", None)
    ft = snap.pop("finished_ts", None)
    if st is not None and isinstance(st, (int, float)) and st > 0:
        end_t = time.monotonic() if snap.get("running") else (ft if (isinstance(ft, (int, float)) and ft >= st) else time.monotonic())
        raw_el = end_t - st
        snap["elapsed_sec"] = round(raw_el, 1) if 0.0 <= raw_el <= 86400.0 else 0.0
    else:
        snap["elapsed_sec"] = 0.0
    return snap


def _valid_iso_date(value):
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        return False
    try:
        return date.fromisoformat(value).isoformat() == value
    except ValueError:
        return False


def _read_body_metrics():
    if not BODY_METRICS_PATH.exists():
        return []
    with BODY_METRICS_PATH.open("r", encoding="utf-8") as f:
        rows = json.load(f)
    if not isinstance(rows, list):
        raise ValueError("body_metrics.json must contain a JSON array")
    normalized = []
    for row in rows:
        if not isinstance(row, dict) or not _valid_iso_date(row.get("date")):
            continue
        snapshot = dict(row)
        raw_circumferences = snapshot.get("circumferences")
        circumferences = dict(raw_circumferences) if isinstance(raw_circumferences, dict) else {}
        # Older snapshots stored one arm/thigh measurement; expose it for both sides
        # until the user records separate left/right values.
        if circumferences.get("armLeftCm") is None and circumferences.get("armCm") is not None:
            circumferences["armLeftCm"] = circumferences["armCm"]
        if circumferences.get("armRightCm") is None and circumferences.get("armCm") is not None:
            circumferences["armRightCm"] = circumferences["armCm"]
        if circumferences.get("thighLeftCm") is None and circumferences.get("thighCm") is not None:
            circumferences["thighLeftCm"] = circumferences["thighCm"]
        if circumferences.get("thighRightCm") is None and circumferences.get("thighCm") is not None:
            circumferences["thighRightCm"] = circumferences["thighCm"]
        snapshot["circumferences"] = circumferences
        normalized.append(snapshot)
    return sorted(normalized, key=lambda row: row["date"])


def _non_empty(value):
    return value is not None and not (isinstance(value, str) and not value.strip()) and not (isinstance(value, (dict, list)) and not value)


def _merge_non_empty(existing, incoming):
    merged = dict(existing) if isinstance(existing, dict) else {}
    for key, value in incoming.items():
        if not _non_empty(value):
            continue
        if isinstance(value, dict):
            merged[key] = _merge_non_empty(merged.get(key), value)
        else:
            merged[key] = value
    return merged


def _read_body_composition_history():
    if not BODY_COMPOSITION_HISTORY_PATH.exists():
        return []
    with BODY_COMPOSITION_HISTORY_PATH.open("r", encoding="utf-8") as f:
        rows = json.load(f)
    if not isinstance(rows, list):
        raise ValueError("body_composition_history.json must contain a JSON array")
    return sorted([r for r in rows if isinstance(r, dict) and _valid_iso_date(r.get("date"))], key=lambda r: r.get("measured_at") or r["date"])


def _write_body_composition_history(rows):
    BODY_COMPOSITION_HISTORY_PATH.parent.mkdir(parents=True, exist_ok=True)
    temp_path = BODY_COMPOSITION_HISTORY_PATH.with_suffix(".json.tmp")
    ordered = sorted(rows, key=lambda r: r.get("measured_at") or r["date"])
    with temp_path.open("w", encoding="utf-8") as f:
        json.dump(ordered, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(temp_path, BODY_COMPOSITION_HISTORY_PATH)


def _pos_float(val):
    if val is None or isinstance(val, bool) or val == "":
        return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    if num != num or num <= 0 or num == float("inf"):
        return None
    return round(num, 3)


def _normalize_measured_at(val):
    raw = str(val or "").strip()
    if raw:
        cleaned = raw.replace("/", "-").replace(" ", "T")
        m = re.match(r"^(\d{4}-\d{2}-\d{2})(?:T(\d{2}:\d{2}(?::\d{2})?))?", cleaned)
        if m and _valid_iso_date(m.group(1)):
            d_str = m.group(1)
            t_str = m.group(2)
            if t_str and len(t_str) == 5:
                t_str += ":00"
            return (f"{d_str}T{t_str}" if t_str else d_str), d_str
    today_str = date.today().isoformat()
    return datetime.now().isoformat(timespec="seconds"), today_str


def _normalize_body_composition_payload(payload):
    if not isinstance(payload, dict):
        raise ValueError("Body composition payload must be a JSON object")
    measured_at, snap_date = _normalize_measured_at(payload.get("measured_at") or payload.get("measuredAt") or payload.get("date"))
    raw_segs = payload.get("segments") if isinstance(payload.get("segments"), dict) else {}

    def _seg(snake_key, camel_key):
        src = raw_segs.get(snake_key) or raw_segs.get(camel_key) or payload.get(snake_key) or payload.get(camel_key) or {}
        if not isinstance(src, dict):
            src = {}
        return {
            "muscle_kg": _pos_float(src.get("muscle_kg") if "muscle_kg" in src else src.get("muscleKg")),
            "fat_kg": _pos_float(src.get("fat_kg") if "fat_kg" in src else src.get("fatKg")),
        }

    raw_circ = payload.get("circumferences") if isinstance(payload.get("circumferences"), dict) else {}
    la_src = raw_segs.get("left_arm") or raw_segs.get("leftArm") or payload.get("left_arm") or payload.get("leftArm") or {}
    ra_src = raw_segs.get("right_arm") or raw_segs.get("rightArm") or payload.get("right_arm") or payload.get("rightArm") or {}
    ll_src = raw_segs.get("left_leg") or raw_segs.get("leftLeg") or payload.get("left_leg") or payload.get("leftLeg") or {}
    rl_src = raw_segs.get("right_leg") or raw_segs.get("rightLeg") or payload.get("right_leg") or payload.get("rightLeg") or {}
    tr_src = raw_segs.get("trunk") or payload.get("trunk") or {}

    circumferences = {
        "chest_cm": _pos_float(raw_circ.get("chest_cm") or raw_circ.get("chestCm") or (tr_src.get("chest_cm") if isinstance(tr_src, dict) else None) or payload.get("chest_cm") or payload.get("chestCm")),
        "waist_cm": _pos_float(raw_circ.get("waist_cm") or raw_circ.get("waistCm") or (tr_src.get("waist_cm") if isinstance(tr_src, dict) else None) or payload.get("waist_cm") or payload.get("waistCm")),
        "arm_left_cm": _pos_float(raw_circ.get("arm_left_cm") or raw_circ.get("armLeftCm") or (la_src.get("circumference_cm") if isinstance(la_src, dict) else None) or payload.get("arm_left_cm") or payload.get("armLeftCm")),
        "arm_right_cm": _pos_float(raw_circ.get("arm_right_cm") or raw_circ.get("armRightCm") or (ra_src.get("circumference_cm") if isinstance(ra_src, dict) else None) or payload.get("arm_right_cm") or payload.get("armRightCm")),
        "thigh_left_cm": _pos_float(raw_circ.get("thigh_left_cm") or raw_circ.get("thighLeftCm") or (ll_src.get("thigh_cm") if isinstance(ll_src, dict) else None) or payload.get("thigh_left_cm") or payload.get("thighLeftCm")),
        "thigh_right_cm": _pos_float(raw_circ.get("thigh_right_cm") or raw_circ.get("thighRightCm") or (rl_src.get("thigh_cm") if isinstance(rl_src, dict) else None) or payload.get("thigh_right_cm") or payload.get("thighRightCm")),
    }

    overall_src = payload.get("overall") if isinstance(payload.get("overall"), dict) else {}
    record = {
        "date": snap_date,
        "measured_at": measured_at,
        "weight_kg": _pos_float(payload.get("weight_kg") if "weight_kg" in payload else (payload.get("weightKg") if "weightKg" in payload else overall_src.get("weightKg"))),
        "body_fat_pct": _pos_float(payload.get("body_fat_pct") if "body_fat_pct" in payload else (payload.get("bodyFatPct") if "bodyFatPct" in payload else overall_src.get("bodyFatPct"))),
        "fat_mass_kg": _pos_float(payload.get("fat_mass_kg") if "fat_mass_kg" in payload else (payload.get("fatMassKg") if "fatMassKg" in payload else overall_src.get("fatMassKg"))),
        "skeletal_muscle_kg": _pos_float(payload.get("skeletal_muscle_kg") if "skeletal_muscle_kg" in payload else (payload.get("skeletalMuscleKg") if "skeletalMuscleKg" in payload else overall_src.get("skeletalMuscleKg"))),
        "muscle_mass_kg": _pos_float(payload.get("muscle_mass_kg") if "muscle_mass_kg" in payload else (payload.get("muscleMassKg") if "muscleMassKg" in payload else overall_src.get("muscleMassKg"))),
        "lean_body_mass_kg": _pos_float(payload.get("lean_body_mass_kg") if "lean_body_mass_kg" in payload else (payload.get("leanBodyMassKg") if "leanBodyMassKg" in payload else overall_src.get("leanBodyMassKg"))),
        "bmr_kcal": _pos_float(payload.get("bmr_kcal") if "bmr_kcal" in payload else (payload.get("bmrKcal") if "bmrKcal" in payload else overall_src.get("bmrKcal"))),
        "visceral_fat": _pos_float(payload.get("visceral_fat") if "visceral_fat" in payload else (payload.get("visceralFat") if "visceralFat" in payload else overall_src.get("visceralFat"))),
        "whr": _pos_float(payload.get("whr") if "whr" in payload else overall_src.get("whr")),
        "segments": {
            "left_arm": _seg("left_arm", "leftArm"),
            "right_arm": _seg("right_arm", "rightArm"),
            "trunk": _seg("trunk", "trunk"),
            "left_leg": _seg("left_leg", "leftLeg"),
            "right_leg": _seg("right_leg", "rightLeg"),
        },
        "circumferences": circumferences,
        "source": str(payload.get("source") or "api").strip() or "api",
    }
    return record


def _to_body_metrics_snapshot(record):
    seg_map = (
        ("leftArm", "left_arm"),
        ("rightArm", "right_arm"),
        ("trunk", "trunk"),
        ("leftLeg", "left_leg"),
        ("rightLeg", "right_leg"),
    )
    segments = {}
    for camel_k, snake_k in seg_map:
        s = record.get("segments", {}).get(snake_k, {})
        seg_obj = {}
        if s.get("muscle_kg") is not None:
            seg_obj["muscleKg"] = s["muscle_kg"]
        if s.get("fat_kg") is not None:
            seg_obj["fatKg"] = s["fat_kg"]
        if seg_obj:
            segments[camel_k] = seg_obj

    overall = {}
    for camel_k, snake_k in (
        ("weightKg", "weight_kg"),
        ("bodyFatPct", "body_fat_pct"),
        ("skeletalMuscleKg", "skeletal_muscle_kg"),
        ("muscleMassKg", "muscle_mass_kg"),
        ("fatMassKg", "fat_mass_kg"),
        ("leanBodyMassKg", "lean_body_mass_kg"),
        ("bmrKcal", "bmr_kcal"),
        ("visceralFat", "visceral_fat"),
        ("whr", "whr"),
    ):
        if record.get(snake_k) is not None:
            overall[camel_k] = record[snake_k]

    circ = {}
    c_src = record.get("circumferences") or {}
    for camel_k, snake_k in (
        ("chestCm", "chest_cm"),
        ("waistCm", "waist_cm"),
        ("armLeftCm", "arm_left_cm"),
        ("armRightCm", "arm_right_cm"),
        ("thighLeftCm", "thigh_left_cm"),
        ("thighRightCm", "thigh_right_cm"),
    ):
        if c_src.get(snake_k) is not None:
            circ[camel_k] = c_src[snake_k]

    snap = {"date": record["date"]}
    if overall:
        snap["overall"] = overall
    if segments:
        snap["segments"] = segments
    if circ:
        snap["circumferences"] = circ
    return snap


def _compute_body_composition_tags(all_snaps):
    if not all_snaps:
        return []
    rows = sorted([s for s in all_snaps if isinstance(s, dict) and _valid_iso_date(s.get("date"))], key=lambda s: s["date"])
    if not rows:
        return []
    latest = rows[-1]
    latest_day = date.fromisoformat(latest["date"])
    prior_week = [s for s in rows[:-1] if (latest_day - date.fromisoformat(s["date"])).days >= 7]
    previous = prior_week[-1] if prior_week else (rows[-2] if len(rows) > 1 else None)

    tags = []
    segs = latest.get("segments") if isinstance(latest.get("segments"), dict) else {}
    for right_k, left_k, label in (("rightArm", "leftArm", "Arm"), ("rightLeg", "leftLeg", "Leg")):
        r_m = _pos_float((segs.get(right_k) or {}).get("muscleKg"))
        l_m = _pos_float((segs.get(left_k) or {}).get("muscleKg"))
        if r_m is None or l_m is None:
            continue
        diff = round(abs(l_m - r_m), 2)
        pct = 0.0 if (r_m + l_m) == 0 else (diff / ((r_m + l_m) / 2.0)) * 100.0
        if diff >= 0.3 or pct >= 5.0:
            lagging = "Left" if l_m < r_m else "Right"
            tags.append(f"[ASYMMETRY ALERT: {lagging} {label} lags by {diff:.2f}kg ({pct:.1f}%) - include unilateral isolation work]")

    trunk = segs.get("trunk") or {}
    tr_m = _pos_float(trunk.get("muscleKg"))
    tr_f = _pos_float(trunk.get("fatKg"))
    limb_ratios = []
    for k in ("rightArm", "leftArm", "rightLeg", "leftLeg"):
        s = segs.get(k) or {}
        lm = _pos_float(s.get("muscleKg"))
        lf = _pos_float(s.get("fatKg"))
        if lm is not None and lf is not None and (lm + lf) > 0:
            limb_ratios.append(lf / (lm + lf))
    if tr_m is not None and tr_f is not None and (tr_m + tr_f) > 0 and len(limb_ratios) >= 2:
        trunk_ratio = tr_f / (tr_m + tr_f)
        avg_limb_ratio = sum(limb_ratios) / len(limb_ratios)
        if trunk_ratio > avg_limb_ratio:
            tags.append(f"[TRUNK FAT PRIORITY] Trunk fat is {trunk_ratio * 100:.1f}% of trunk segment mass, above the {avg_limb_ratio * 100:.1f}% average for measured limbs.")

    lat_ov = latest.get("overall") if isinstance(latest.get("overall"), dict) else {}
    lat_circ = latest.get("circumferences") if isinstance(latest.get("circumferences"), dict) else {}
    if previous:
        prev_ov = previous.get("overall") if isinstance(previous.get("overall"), dict) else {}
        prev_circ = previous.get("circumferences") if isinstance(previous.get("circumferences"), dict) else {}

        def _delta(d_cur, d_prev, key):
            v1 = _pos_float(d_cur.get(key))
            v0 = _pos_float(d_prev.get(key))
            return (v1 - v0) if (v1 is not None and v0 is not None) else None

        bf_delta = _delta(lat_ov, prev_ov, "bodyFatPct")
        smm_delta = _delta(lat_ov, prev_ov, "skeletalMuscleKg")
        waist_delta = _delta(lat_circ, prev_circ, "waistCm")
        limb_changes = [d for d in (_delta(lat_circ, prev_circ, k) for k in ("armLeftCm", "armRightCm", "thighLeftCm", "thighRightCm")) if d is not None]
        has_held = smm_delta is not None or len(limb_changes) > 0
        limbs_held = all(v >= 0 for v in limb_changes)
        if ((waist_delta is not None and waist_delta <= -0.5) or (bf_delta is not None and bf_delta <= -0.4)) and has_held and (smm_delta is None or smm_delta >= 0) and limbs_held:
            tags.append("[RECOMP / FAT LOSS ON TRACK]")
        if (smm_delta is not None and smm_delta <= -0.3) or any((_delta(lat_circ, prev_circ, k) or 0) <= -0.5 for k in ("armLeftCm", "armRightCm", "chestCm", "thighLeftCm", "thighRightCm")):
            tags.append("[RECOVERY ALERT]")

    for lk, rk, label, threshold in (("armLeftCm", "armRightCm", "Arm circumference", 1.0), ("thighLeftCm", "thighRightCm", "Thigh circumference", 1.5)):
        lv = _pos_float(lat_circ.get(lk))
        rv = _pos_float(lat_circ.get(rk))
        if lv is not None and rv is not None and abs(lv - rv) >= threshold:
            weaker = "Left" if lv < rv else "Right"
            tags.append(f"[ASYMMETRY ALERT: {weaker} {label} lags by {abs(lv - rv):.1f} cm - include unilateral isolation work]")
    return tags


def _normalize_ui_lang(val):
    s = str(val or "").strip().lower()
    if s in ("zh", "zh-hk", "zh-tw", "zh-hant"):
        return "zh-HK"
    if s.startswith("en"):
        return "en"
    return "en" if s else "zh-HK"


def _read_coach_profile_lang():
    try:
        if COACH_PROFILE_PATH.is_file():
            cp = json.loads(COACH_PROFILE_PATH.read_text(encoding="utf-8"))
            if isinstance(cp, dict) and cp.get("ui_lang"):
                return _normalize_ui_lang(cp["ui_lang"])
    except Exception:
        pass
    return "zh-HK"


def _read_coach_profile_notify_on_failure():
    try:
        if COACH_PROFILE_PATH.is_file():
            cp = json.loads(COACH_PROFILE_PATH.read_text(encoding="utf-8"))
            if isinstance(cp, dict) and isinstance(cp.get("notify_on_failure"), bool):
                return cp["notify_on_failure"]
    except Exception:
        pass
    return False


def _sync_coach_profile(settings=None, body_snaps=None, ui_lang=None, notify_on_failure=None):
    """Persist unified /app/data/coach_profile.json combining preferences, remarks, ui_lang, notify_on_failure, and latest body composition."""
    try:
        s = settings if isinstance(settings, dict) else _read_ai_coach_settings()
        snaps = body_snaps if isinstance(body_snaps, list) else _read_body_metrics()
        latest = snaps[-1] if snaps else None
        tags = _compute_body_composition_tags(snaps)
        resolved_lang = _normalize_ui_lang(ui_lang) if ui_lang is not None else _read_coach_profile_lang()
        resolved_notify_fail = bool(notify_on_failure) if notify_on_failure is not None else _read_coach_profile_notify_on_failure()
        try:
            hist = _read_body_composition_history()
            latest_hist = hist[-1] if hist else None
        except Exception:
            latest_hist = None
        profile = {
            "ui_lang": resolved_lang,
            "notify_on_failure": resolved_notify_fail,
            "trainingGoal": s.get("trainingGoal", "hypertrophy"),
            "daysPerWeek": s.get("daysPerWeek", 5),
            "splitPreference": s.get("splitPreference", "auto"),
            "remarks": s.get("customNotes", ""),
            "customNotes": s.get("customNotes", ""),
            "includeCustomActions": s.get("includeCustomActions", True),
            "body_composition": latest,
            "body_composition_latest": latest_hist,
            "body_composition_tags": tags,
            "updated_at": datetime.now().isoformat(timespec="seconds"),
        }
        COACH_PROFILE_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = COACH_PROFILE_PATH.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(profile, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, COACH_PROFILE_PATH)
        return profile
    except Exception:
        return {}


def _write_body_metrics(rows):
    BODY_METRICS_PATH.parent.mkdir(parents=True, exist_ok=True)
    temp_path = BODY_METRICS_PATH.with_suffix(".json.tmp")
    with temp_path.open("w", encoding="utf-8") as f:
        json.dump(sorted(rows, key=lambda row: row["date"]), f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(temp_path, BODY_METRICS_PATH)
    _sync_coach_profile(body_snaps=rows)


def _ingest_body_composition(payload):
    record = _normalize_body_composition_payload(payload)
    snap = _to_body_metrics_snapshot(record)
    with BODY_METRICS_LOCK:
        rows = _read_body_metrics()
        found = False
        for i, row in enumerate(rows):
            if row["date"] == snap["date"]:
                merged = _merge_non_empty(row, snap)
                merged["date"] = snap["date"]
                rows[i] = merged
                found = True
                break
        if not found:
            rows.append(_merge_non_empty({}, snap))
        rows.sort(key=lambda row: row["date"])
        tags = _compute_body_composition_tags(rows)
        record["tags"] = tags

        hist = _read_body_composition_history()
        h_found = False
        rec_key = record.get("measured_at") or record["date"]
        for i, h_row in enumerate(hist):
            row_key = h_row.get("measured_at") or h_row.get("date")
            if row_key == rec_key or (len(rec_key) == 10 and h_row.get("date") == record["date"]):
                merged_h = _merge_non_empty(h_row, record)
                merged_h["date"] = record["date"]
                merged_h["measured_at"] = record["measured_at"]
                merged_h["tags"] = tags
                hist[i] = merged_h
                record = merged_h
                h_found = True
                break
        if not h_found:
            hist.append(record)
        _write_body_composition_history(hist)
        _write_body_metrics(rows)
    return record, rows


def _read_ai_coach_settings():
    if not AI_COACH_SETTINGS_PATH.exists():
        return {"trainingGoal": "hypertrophy", "daysPerWeek": 5, "splitPreference": "auto", "customNotes": "", "includeCustomActions": True}
    with AI_COACH_SETTINGS_PATH.open("r", encoding="utf-8") as f:
        settings = json.load(f)
    if not isinstance(settings, dict):
        raise ValueError("ai_coach_settings.json must contain a JSON object")
    goal = settings.get("trainingGoal")
    days = settings.get("daysPerWeek")
    split = settings.get("splitPreference")
    return {
        "trainingGoal": goal if isinstance(goal, str) and goal in {"fat_loss", "hypertrophy", "strength", "custom"} else "hypertrophy",
        "daysPerWeek": days if isinstance(days, int) and not isinstance(days, bool) and days in {3, 4, 5, 6} else 5,
        "splitPreference": split if isinstance(split, str) and split in {"auto", "ppl_upper", "upper_lower", "full_body"} else "auto",
        "customNotes": settings.get("customNotes", "")[:500] if isinstance(settings.get("customNotes", ""), str) else "",
        "includeCustomActions": settings.get("includeCustomActions") if isinstance(settings.get("includeCustomActions"), bool) else True,
    }


def _write_ai_coach_settings(settings):
    AI_COACH_SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
    temp_path = AI_COACH_SETTINGS_PATH.with_suffix(".json.tmp")
    with temp_path.open("w", encoding="utf-8") as f:
        json.dump(settings, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(temp_path, AI_COACH_SETTINGS_PATH)
    _sync_coach_profile(settings=settings)


class Handler(http.server.SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory="static", **kwargs)

    def log_message(self, fmt, *args):
        # Keep container logs readable; comment out to see every request.
        print("%s - %s" % (self.address_string(), fmt % args))

    def end_headers(self):
        # Static files are tiny and change on every deploy; without this the
        # browser heuristically caches an old app.js against a new index.html.
        if not self.path.startswith("/api/"):
            self.send_header("Cache-Control", "no-cache")
        super().end_headers()

    def do_GET(self):
        path = urlsplit(self.path).path
        if path == "/api/body-metrics":
            self.body_metrics_get()
        elif path == "/api/body-composition":
            self.body_composition_get()
        elif path == "/api/ai-coach-settings":
            self.ai_coach_settings_get()
        elif path == "/api/coach-profile":
            self._json_response(200, _sync_coach_profile())
        elif path == "/api/auth/session":
            self.auth_session_get()
        elif path == "/api/autopilot/config":
            self.autopilot_config_get()
        elif path == "/api/settings":
            self.app_settings_get()
        elif path == "/api/autopilot/status":
            self.autopilot_status_get()
        elif path == "/api/telemetry":
            self.telemetry_get()
        elif path == "/api/telemetry/status":
            self.telemetry_status_get()
        elif path == "/api/telemetry/sessions":
            self.telemetry_sessions_get()
        elif path == "/api/telemetry/clean-log":
            self.telemetry_clean_log_get()
        elif path == "/api/telemetry/export":
            self.telemetry_export_get()
        elif path.startswith("/api/telemetry/sets/"):
            set_id = unquote(path[len("/api/telemetry/sets/"):])
            self.telemetry_set_get(set_id)
        elif path.startswith("/api/"):
            self.proxy("GET")
        elif self.path == "/favicon.ico":
            self.send_response(204)
            self.end_headers()
        else:
            super().do_GET()

    def do_POST(self):
        path = urlsplit(self.path).path
        if path == "/api/body-metrics":
            self.body_metrics_post()
        elif path == "/api/body-composition":
            self.body_composition_post()
        elif path == "/api/body-composition/ocr":
            self.body_composition_ocr_post()
        elif path == "/api/ai-coach-settings":
            self.ai_coach_settings_post()
        elif path == "/api/ui-lang":
            self.ui_lang_post()
        elif path == "/api/auth-cache":
            self.auth_cache_post()
        elif path == "/api/auth/logout":
            self.auth_session_delete()
        elif path == "/api/autopilot/config":
            self.autopilot_config_post()
        elif path == "/api/settings":
            self.app_settings_post()
        elif path == "/api/autopilot/test":
            self.autopilot_test_post()
        elif path == "/api/autopilot/trigger-on-poweroff":
            self.autopilot_trigger_on_poweroff_post()
        elif path == "/api/autopilot/notify-plan-updated":
            self.autopilot_notify_plan_updated_post()
        elif path.startswith("/api/telemetry/sessions/") and path.endswith("/auto-pipeline"):
            sid = unquote(path[len("/api/telemetry/sessions/"):-len("/auto-pipeline")])
            self.telemetry_session_autopilot_post(sid)
        elif path.startswith("/api/telemetry/sessions/") and path.endswith("/match"):
            sid = unquote(path[len("/api/telemetry/sessions/"):-len("/match")])
            self.telemetry_session_match_post(sid)
        elif path.startswith("/api/telemetry/sessions/") and path.endswith("/approve"):
            sid = unquote(path[len("/api/telemetry/sessions/"):-len("/approve")])
            self.telemetry_session_approve_post(sid)
        elif path.startswith("/api/telemetry/sets/") and path.endswith("/trim"):
            set_id = unquote(path[len("/api/telemetry/sets/"):-len("/trim")])
            self.telemetry_set_trim_post(set_id)
        elif path.startswith("/api/telemetry/sets/") and path.endswith("/reps"):
            set_id = unquote(path[len("/api/telemetry/sets/"):-len("/reps")])
            self.telemetry_set_reps_post(set_id)
        elif path.startswith("/api/"):
            self.proxy("POST")
        else:
            self.send_error(404)

    def do_PUT(self):
        if self.path.startswith("/api/"):
            self.proxy("PUT")
        else:
            self.send_error(404)

    def do_DELETE(self):
        path = urlsplit(self.path).path
        if path.startswith("/api/body-metrics/"):
            date_path = unquote(path[len("/api/body-metrics/"):])
            self.body_metrics_delete(date_path if "/" not in date_path else "")
        elif path.startswith("/api/telemetry/sets/"):
            set_id = unquote(path[len("/api/telemetry/sets/"):])
            self.telemetry_set_delete(set_id)
        elif path == "/api/auth/session":
            self.auth_session_delete()
        elif path.startswith("/api/"):
            self.proxy("DELETE")
        else:
            self.send_error(404)

    def proxy(self, method):
        url = UPSTREAM + self.path
        length = int(self.headers.get("Content-Length", 0) or 0)
        body = self.rfile.read(length) if length else None

        req = urllib.request.Request(url, data=body, method=method)
        auth = self.headers.get("Authorization")
        if auth:
            req.add_header("Authorization", auth)
            if auth.lower().startswith("bearer "):
                tok = auth[7:].strip()
                if tok:
                    qs_lang = (parse_qs(urlsplit(self.path).query).get("languageId") or ["en"])[0]
                    self._save_auth_cache_silent(tok, qs_lang)
        ctype = self.headers.get("Content-Type")
        req.add_header("Content-Type", ctype or "application/json")

        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                self._relay(resp.status, resp.read(), resp.headers.get("Content-Type"))
        except urllib.error.HTTPError as e:
            self._relay(e.code, e.read(), e.headers.get("Content-Type") if e.headers else None)
        except Exception as e:  # noqa: BLE001 - surface any proxy failure to the UI
            payload = json.dumps({"error": True, "proxyError": str(e)}).encode()
            self._relay(502, payload, "application/json")

    def _json_response(self, status, payload):
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def body_metrics_get(self):
        try:
            with BODY_METRICS_LOCK:
                rows = _read_body_metrics()
            self._json_response(200, rows)
        except (OSError, ValueError, json.JSONDecodeError) as e:
            self._json_response(500, {"error": "Could not read body metrics", "detail": str(e)})

    def body_metrics_post(self):
        try:
            length = int(self.headers.get("Content-Length", 0) or 0)
            if length <= 0 or length > 1_000_000:
                self._json_response(400, {"error": "Expected a JSON snapshot under 1 MB"})
                return
            snapshot = json.loads(self.rfile.read(length).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
            self._json_response(400, {"error": "Invalid JSON snapshot"})
            return
        if not isinstance(snapshot, dict) or not _valid_iso_date(snapshot.get("date")):
            self._json_response(400, {"error": "Snapshot date must be a valid YYYY-MM-DD date"})
            return
        try:
            with BODY_METRICS_LOCK:
                rows = _read_body_metrics()
                found = False
                for i, row in enumerate(rows):
                    if row["date"] == snapshot["date"]:
                        merged = _merge_non_empty(row, snapshot)
                        merged["date"] = snapshot["date"]
                        rows[i] = merged
                        found = True
                        break
                if not found:
                    rows.append(_merge_non_empty({}, snapshot))
                rows.sort(key=lambda row: row["date"])
                _write_body_metrics(rows)
            self._json_response(200, rows)
        except (OSError, ValueError, json.JSONDecodeError) as e:
            self._json_response(500, {"error": "Could not save body metrics", "detail": str(e)})

    def body_metrics_delete(self, snapshot_date):
        if not _valid_iso_date(snapshot_date):
            self._json_response(400, {"error": "Date must be a valid YYYY-MM-DD date"})
            return
        try:
            with BODY_METRICS_LOCK:
                rows = _read_body_metrics()
                kept = [row for row in rows if row["date"] != snapshot_date]
                if len(kept) == len(rows):
                    self._json_response(404, {"error": "Snapshot not found"})
                    return
                _write_body_metrics(kept)
            self._json_response(200, kept)
        except (OSError, ValueError, json.JSONDecodeError) as e:
            self._json_response(500, {"error": "Could not delete body metrics", "detail": str(e)})

    def body_composition_get(self):
        try:
            with BODY_METRICS_LOCK:
                rows = _read_body_composition_history()
            self._json_response(200, rows)
        except (OSError, ValueError, json.JSONDecodeError) as e:
            self._json_response(500, {"error": "Could not read body composition history", "detail": str(e)})

    def body_composition_post(self):
        try:
            length = int(self.headers.get("Content-Length", 0) or 0)
            if length <= 0 or length > 1_000_000:
                self._json_response(400, {"error": "Expected a JSON payload under 1 MB"})
                return
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
            self._json_response(400, {"error": "Invalid JSON payload"})
            return
        if not isinstance(payload, dict):
            self._json_response(400, {"error": "Payload must be a JSON object"})
            return
        try:
            record, rows = _ingest_body_composition(payload)
            self._json_response(200, {
                "ok": True,
                "record": record,
                "tags": record.get("tags", []),
                "snapshots": rows,
            })
        except (OSError, ValueError, json.JSONDecodeError) as e:
            self._json_response(500, {"error": "Could not save body composition", "detail": str(e)})

    @staticmethod
    def _parse_multipart_image(content_type, raw_body):
        header = f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode("latin-1")
        msg = BytesParser(policy=email_policy).parsebytes(header + raw_body)
        if not msg.is_multipart():
            return None, None
        for part in msg.iter_parts():
            disp = part.get("Content-Disposition", "")
            name = part.get_param("name", header="content-disposition")
            filename = part.get_filename()
            if filename or name in ("image", "file", "report", "photo") or (disp and "filename=" in disp):
                data = part.get_payload(decode=True)
                mime = part.get_content_type() or "image/jpeg"
                if data:
                    return data, mime
        return None, None

    @staticmethod
    def _fitdays_ocr_schema():
        seg_props = {
            "type": "OBJECT",
            "properties": {
                "muscle_kg": {"type": "NUMBER", "nullable": True},
                "fat_kg": {"type": "NUMBER", "nullable": True},
            },
        }
        return {
            "type": "OBJECT",
            "properties": {
                "measured_at": {"type": "STRING", "nullable": True, "description": "Measurement date and time in ISO format YYYY-MM-DDTHH:MM:SS or YYYY-MM-DD"},
                "weight_kg": {"type": "NUMBER", "nullable": True},
                "body_fat_pct": {"type": "NUMBER", "nullable": True},
                "fat_mass_kg": {"type": "NUMBER", "nullable": True},
                "skeletal_muscle_kg": {"type": "NUMBER", "nullable": True},
                "muscle_mass_kg": {"type": "NUMBER", "nullable": True},
                "lean_body_mass_kg": {"type": "NUMBER", "nullable": True},
                "bmr_kcal": {"type": "NUMBER", "nullable": True},
                "visceral_fat": {"type": "NUMBER", "nullable": True},
                "whr": {"type": "NUMBER", "nullable": True},
                "segments": {
                    "type": "OBJECT",
                    "properties": {
                        "left_arm": seg_props,
                        "right_arm": seg_props,
                        "trunk": seg_props,
                        "left_leg": seg_props,
                        "right_leg": seg_props,
                    },
                },
            },
        }

    @classmethod
    def _call_gemini_body_ocr(cls, cfg, image_bytes, mime_type):
        api_key = str(cfg.get("apiKey") or os.environ.get("GEMINI_API_KEY") or "").strip()
        if not api_key:
            raise ValueError("Gemini API key is not configured. Please set it in AI Coach -> Auto-Pilot settings.")
        b64_data = base64.b64encode(image_bytes).decode("ascii")
        model = str(cfg.get("model") or "gemini-2.5-pro").strip() or "gemini-2.5-pro"
        endpoint = str(cfg.get("endpoint") or "").strip()
        is_gemini = model.startswith("gemini-") or cfg.get("provider", "gemini") == "gemini" or "generativelanguage.googleapis.com" in endpoint

        prompt = (
            "Extract all body composition metrics from this Fitdays+ / smart scale / InBody report image. "
            "The report may be in Traditional Chinese, Simplified Chinese, or English. "
            "Map fields accurately: "
            "measured_at (measurement date/time in ISO YYYY-MM-DDTHH:MM:SS or YYYY-MM-DD), "
            "weight_kg (體重/Weight in kg), body_fat_pct (體脂率/脂肪率/PBF %), "
            "fat_mass_kg (脂肪量/體脂肪重 kg), skeletal_muscle_kg (骨骼肌重/骨骼肌 kg), "
            "muscle_mass_kg (肌肉量/總肌肉重 kg), "
            "lean_body_mass_kg (去脂體重/除脂體重/Lean Body Mass kg), bmr_kcal (基礎代謝率/BMR kcal), "
            "visceral_fat (內臟脂肪等級/Visceral Fat), whr (腰臀比/WHR). "
            "For segments (節段肌肉/節段脂肪), extract muscle_kg and fat_kg for each of: "
            "left_arm (左上肢/左臂), right_arm (右上肢/右臂), trunk (軀幹/躯干), left_leg (左下肢/左腿), right_leg (右下肢/右腿). "
            "Convert any lbs values to kg (lbs * 0.45359237). Return null for any metric not visible in the image."
        )

        if is_gemini:
            fallback_models = ("gemini-2.5-pro", "gemini-4-helium", "gemini-2.5-flash", "gemini-3.8-flash")
            models_to_try = [model] + [m for m in fallback_models if m != model]
            last_err = "Gemini OCR failed"
            for cand_model in models_to_try:
                url = f"https://generativelanguage.googleapis.com/v1beta/models/{quote(cand_model, safe='')}:generateContent"
                body = {
                    "contents": [{
                        "parts": [
                            {"text": prompt},
                            {"inline_data": {"mime_type": mime_type, "data": b64_data}},
                        ]
                    }],
                    "generationConfig": {
                        "temperature": 0.1,
                        "responseMimeType": "application/json",
                        "responseSchema": cls._fitdays_ocr_schema(),
                    },
                }
                req = urllib.request.Request(
                    url,
                    data=json.dumps(body).encode("utf-8"),
                    headers={"Content-Type": "application/json", "x-goog-api-key": api_key},
                    method="POST",
                )
                try:
                    with urllib.request.urlopen(req, timeout=60) as resp:
                        res = json.loads(resp.read().decode("utf-8"))
                    cands = res.get("candidates") or []
                    text_out = ""
                    if cands and isinstance(cands[0], dict):
                        parts = ((cands[0].get("content") or {}).get("parts")) or []
                        text_out = "".join(str(p.get("text") or "") for p in parts if isinstance(p, dict))
                    if not text_out.strip():
                        last_err = f"{cand_model} returned empty OCR response"
                        continue
                    parsed = json.loads(text_out)
                    if isinstance(parsed, dict):
                        return parsed, cand_model
                    last_err = f"{cand_model} returned non-object JSON"
                except urllib.error.HTTPError as e:
                    err_body = ""
                    try:
                        err_body = e.read().decode("utf-8", errors="replace")
                    except Exception:
                        pass
                    last_err = f"HTTP {e.code}: {err_body[:300] or e.reason}"
                    if e.code in (429, 500, 502, 503, 504):
                        continue
                    raise RuntimeError(last_err)
                except Exception as e:
                    last_err = str(e)
            raise RuntimeError(last_err)
        else:
            body = {
                "model": model,
                "messages": [{
                    "role": "user",
                    "content": [
                        {"type": "text", "text": prompt},
                        {"type": "image_url", "image_url": {"url": f"data:{mime_type};base64,{b64_data}"}},
                    ],
                }],
                "temperature": 0.1,
                "response_format": {"type": "json_object"},
            }
            req = urllib.request.Request(
                endpoint,
                data=json.dumps(body).encode("utf-8"),
                headers={"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=60) as resp:
                res = json.loads(resp.read().decode("utf-8"))
            content = (((res.get("choices") or [{}])[0].get("message") or {}).get("content")) or ""
            return json.loads(content), model

    def body_composition_ocr_post(self):
        try:
            length = int(self.headers.get("Content-Length", 0) or 0)
            if length <= 0 or length > 15_000_000:
                self._json_response(400, {"error": "Expected an image upload under 15 MB"})
                return
            raw_body = self.rfile.read(length)
        except Exception as e:
            self._json_response(400, {"error": f"Failed to read upload body: {e}"})
            return

        content_type = self.headers.get("Content-Type", "")
        image_bytes = None
        mime_type = "image/jpeg"

        if "multipart/form-data" in content_type.lower():
            image_bytes, detected_mime = self._parse_multipart_image(content_type, raw_body)
            if detected_mime:
                mime_type = detected_mime
        else:
            try:
                payload = json.loads(raw_body.decode("utf-8"))
                if not isinstance(payload, dict):
                    raise ValueError("JSON body must be an object")
                b64_str = str(payload.get("image") or payload.get("image_base64") or payload.get("data") or payload.get("file") or "").strip()
                if payload.get("mimeType") or payload.get("mime_type"):
                    mime_type = str(payload.get("mimeType") or payload.get("mime_type")).strip()
                m = re.match(r"^data:(image/[a-zA-Z0-9.+-]+);base64,(.*)$", b64_str, re.DOTALL)
                if m:
                    mime_type = m.group(1)
                    b64_str = m.group(2)
                if b64_str:
                    image_bytes = base64.b64decode(b64_str)
            except Exception as e:
                self._json_response(400, {"error": f"Invalid base64 image JSON: {e}"})
                return

        if not image_bytes:
            self._json_response(400, {"error": "No image data found in request"})
            return

        with AUTOPILOT_LOCK:
            cfg = self._read_autopilot_config()

        try:
            extracted, used_model = self._call_gemini_body_ocr(cfg, image_bytes, mime_type)
            extracted["source"] = "fitdays_ocr"
            record, rows = _ingest_body_composition(extracted)
            self._json_response(200, {
                "ok": True,
                "record": record,
                "tags": record.get("tags", []),
                "snapshots": rows,
                "model": used_model,
            })
        except ValueError as e:
            self._json_response(400, {"ok": False, "error": str(e)})
        except Exception as e:
            self._json_response(502, {"ok": False, "error": f"OCR extraction failed: {e}"})

    def ai_coach_settings_get(self):
        try:
            with AI_COACH_SETTINGS_LOCK:
                settings = _read_ai_coach_settings()
            self._json_response(200, settings)
        except (OSError, ValueError, json.JSONDecodeError) as e:
            self._json_response(500, {"error": "Could not read AI Coach settings", "detail": str(e)})

    def ai_coach_settings_post(self):
        try:
            length = int(self.headers.get("Content-Length", 0) or 0)
            if length <= 0 or length > 100_000:
                self._json_response(400, {"error": "Expected AI Coach settings under 100 KB"})
                return
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
            self._json_response(400, {"error": "Invalid AI Coach settings JSON"})
            return
        if not isinstance(payload, dict) or not isinstance(payload.get("customNotes", ""), str):
            self._json_response(400, {"error": "customNotes must be a string"})
            return
        # Old clients sent only customNotes; omitted preference fields keep defaults.
        goal = payload.get("trainingGoal", "hypertrophy")
        days = payload.get("daysPerWeek", 5)
        split = payload.get("splitPreference", "auto")
        include_custom = payload.get("includeCustomActions", True)
        if not isinstance(goal, str) or goal not in {"fat_loss", "hypertrophy", "strength", "custom"}:
            self._json_response(400, {"error": "Invalid trainingGoal"})
            return
        if isinstance(days, bool) or not isinstance(days, int) or days not in {3, 4, 5, 6}:
            self._json_response(400, {"error": "daysPerWeek must be 3, 4, 5, or 6"})
            return
        if not isinstance(split, str) or split not in {"auto", "ppl_upper", "upper_lower", "full_body"}:
            self._json_response(400, {"error": "Invalid splitPreference"})
            return
        if not isinstance(include_custom, bool):
            self._json_response(400, {"error": "includeCustomActions must be a boolean"})
            return
        settings = {
            "trainingGoal": goal, "daysPerWeek": days, "splitPreference": split,
            "customNotes": payload.get("customNotes", "")[:500], "includeCustomActions": include_custom,
        }
        try:
            with AI_COACH_SETTINGS_LOCK:
                _write_ai_coach_settings(settings)
            self._json_response(200, settings)
        except OSError as e:
            self._json_response(500, {"error": "Could not save AI Coach settings", "detail": str(e)})

    def ui_lang_post(self):
        try:
            length = int(self.headers.get("Content-Length", 0) or 0)
            if length <= 0 or length > 4096:
                self._json_response(400, {"error": "Expected small JSON payload"})
                return
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
            self._json_response(400, {"error": "Invalid JSON payload"})
            return
        if not isinstance(payload, dict) or not payload.get("ui_lang"):
            self._json_response(400, {"error": "ui_lang is required"})
            return
        norm_lang = _normalize_ui_lang(payload.get("ui_lang"))
        _sync_coach_profile(ui_lang=norm_lang)
        self._json_response(200, {"ok": True, "ui_lang": norm_lang})

    @staticmethod
    def _resolve_set_paths(set_id):
        m = re.fullmatch(r"(\d{4}-\d{2}-\d{2})/(set_[A-Za-z0-9_]+)", str(set_id or "").strip())
        if not m or not _valid_iso_date(m.group(1)):
            return None, None
        day_dir = TELEMETRY_DIR / m.group(1)
        stem = m.group(2)
        return day_dir / f"{stem}.json", day_dir / f"{stem}.csv"

    @staticmethod
    def _read_csv_samples(csv_path):
        samples = []
        if not csv_path or not csv_path.is_file():
            return samples
        try:
            with csv_path.open("r", encoding="utf-8", newline="") as f:
                reader = csv.reader(f)
                next(reader, None)  # header
                for row in reader:
                    if len(row) >= 5:
                        samples.append([float(row[0]), int(float(row[1])), int(float(row[2])), int(float(row[3])), int(float(row[4]))])
        except (OSError, ValueError):
            pass
        return samples

    @staticmethod
    def _load_telemetry_sets(date_filter=None):
        sets = []
        if not TELEMETRY_DIR.is_dir():
            return sets
        day_dirs = [TELEMETRY_DIR / date_filter] if date_filter else sorted(
            (p for p in TELEMETRY_DIR.iterdir() if p.is_dir() and _valid_iso_date(p.name)),
            key=lambda p: p.name,
        )
        for day_dir in day_dirs:
            if not day_dir.is_dir():
                continue
            for jf in sorted(day_dir.glob("set_*.json")):
                try:
                    raw = json.loads(jf.read_text(encoding="utf-8"))
                    if not isinstance(raw, dict):
                        continue
                    d_str = str(raw.get("date") or day_dir.name)
                    s_time = str(raw.get("start_time") or raw.get("time") or "00:00:00")
                    tut = float(raw.get("tut_sec") if raw.get("tut_sec") is not None else (raw.get("duration_s") or 0.0))
                    e_time = raw.get("end_time")
                    if not e_time and raw.get("end_time_iso"):
                        e_time = str(raw["end_time_iso"])[-8:]
                    max_l = int(raw.get("max_rom_l") if raw.get("max_rom_l") is not None else (raw.get("left_max_rom_mm") or 0))
                    max_r = int(raw.get("max_rom_r") if raw.get("max_rom_r") is not None else (raw.get("right_max_rom_mm") or 0))
                    dropoff = float(raw.get("rom_dropoff_pct") if raw.get("rom_dropoff_pct") is not None else (raw.get("rom_drop_pct") or 0.0))
                    peaks = raw.get("peaks") if isinstance(raw.get("peaks"), list) else []
                    peak_vel = int(raw.get("peak_vel") if raw.get("peak_vel") is not None else max((int(p.get("concentric_vel", 0) or 0) for p in peaks), default=0))
                    raw.setdefault("set_id", f"{day_dir.name}/{jf.stem}")
                    raw["date"] = d_str
                    raw["start_time"] = s_time
                    raw["end_time"] = e_time or s_time
                    raw["tut_sec"] = round(tut, 1)
                    raw["max_rom_l"] = max_l
                    raw["max_rom_r"] = max_r
                    raw["rom_dropoff_pct"] = round(dropoff, 1)
                    raw["peak_vel"] = peak_vel
                    if (raw.get("velocity_loss_pct") is None or raw.get("min_rep_mcv") is None) and telemetry_engine is not None and peaks:
                        vl_p, b_mcv, m_mcv, l_mcv = telemetry_engine.compute_vbt_from_peaks(peaks)
                        raw.setdefault("velocity_loss_pct", vl_p)
                        if raw.get("velocity_loss_pct") is None:
                            raw["velocity_loss_pct"] = vl_p
                        raw["best_rep_mcv"] = int(raw.get("best_rep_mcv") or b_mcv)
                        raw["min_rep_mcv"] = int(raw.get("min_rep_mcv") or m_mcv)
                        raw["last_rep_mcv"] = int(raw.get("last_rep_mcv") or l_mcv)
                        raw["best_mcv_mm_s"] = raw["best_rep_mcv"]
                        raw["last_mcv_mm_s"] = raw["last_rep_mcv"]
                    if raw.get("avg_concentric_sec") is None and raw.get("avg_rep_sec") and raw.get("concentric_eccentric_ratio"):
                        rep_s = float(raw["avg_rep_sec"])
                        ce_r = float(raw["concentric_eccentric_ratio"])
                        if rep_s > 0 and ce_r > 0:
                            raw["avg_eccentric_sec"] = round(rep_s / (1.0 + ce_r), 2)
                            raw["avg_concentric_sec"] = round(rep_s - raw["avg_eccentric_sec"], 2)
                    if raw.get("is_unilateral") is None:
                        if max_l >= 80 and max_r < 35:
                            raw["is_unilateral"] = True
                            raw["active_side"] = "L"
                        elif max_r >= 80 and max_l < 35:
                            raw["is_unilateral"] = True
                            raw["active_side"] = "R"
                        else:
                            raw["is_unilateral"] = False
                            raw["active_side"] = None
                    sets.append(raw)
                except (OSError, json.JSONDecodeError, ValueError):
                    continue
        sets.sort(key=lambda s: (
            float(s.get("start_timestamp")) if isinstance(s.get("start_timestamp"), (int, float))
            else (Handler._parse_local_epoch(f"{s.get('date', '')} {s.get('start_time', '')}") or 0.0),
            str(s.get("date", "")),
            str(s.get("start_time", "")),
            int(s.get("set_number", 0) or 0),
        ))
        return sets

    @staticmethod
    def _group_sessions(sets):
        if telemetry_engine is not None:
            return telemetry_engine.group_sessions(sets)
        sessions = []
        current = None
        prev_end_ts = None
        for s in sets:
            s_ts = s.get("start_timestamp")
            e_ts = s.get("end_timestamp")
            rest = s.get("rest_since_prev_sec")
            gap = (float(s_ts) - float(prev_end_ts)) if (current is not None and isinstance(s_ts, (int, float)) and isinstance(prev_end_ts, (int, float))) else None
            if current is not None and ((rest is not None and float(rest) <= 3600.0) or (gap is not None and 0.0 <= gap <= 3600.0)):
                if rest is None and gap is not None:
                    s["rest_since_prev_sec"] = round(gap, 1)
                current["sets"].append(s)
            else:
                s["rest_since_prev_sec"] = None
                sid = f"{s['date']}_{str(s['start_time']).replace(':', '')}"
                current = {"session_id": sid, "date": s["date"], "sets": [s]}
                sessions.append(current)
            prev_end_ts = e_ts if isinstance(e_ts, (int, float)) else s_ts

        for sess in sessions:
            ss = sess["sets"]
            first, last = ss[0], ss[-1]
            sess["start_time"] = first["start_time"]
            sess["end_time"] = last["end_time"]
            sess["set_count"] = len(ss)
            sess["total_tut_sec"] = round(sum(float(x.get("tut_sec") or 0.0) for x in ss), 1)
            rests = [float(x["rest_since_prev_sec"]) for x in ss if x.get("rest_since_prev_sec") is not None]
            sess["avg_rest_sec"] = round(sum(rests) / len(rests), 1) if rests else None
            drops = [float(x.get("rom_dropoff_pct") or 0.0) for x in ss]
            sess["avg_rom_dropoff_pct"] = round(sum(drops) / len(drops), 1) if drops else 0.0
            if isinstance(first.get("start_timestamp"), (int, float)) and isinstance(last.get("end_timestamp"), (int, float)):
                sess["total_session_sec"] = round(max(0.0, float(last["end_timestamp"]) - float(first["start_timestamp"])), 1)
            else:
                sess["total_session_sec"] = round(sess["total_tut_sec"] + sum(rests), 1)

        sessions.reverse()  # newest first
        return sessions

    def telemetry_get(self):
        qs = parse_qs(urlsplit(self.path).query)
        date_filter = (qs.get("date") or [None])[0]
        if date_filter is not None and not _valid_iso_date(date_filter):
            self._json_response(400, {"error": "Invalid date filter; expected YYYY-MM-DD"})
            return
        self._json_response(200, self._load_telemetry_sets(date_filter=date_filter))

    def telemetry_status_get(self):
        if collector is not None:
            snap = collector.get_collector_status(TELEMETRY_DIR)
        else:
            dev_ip = (self._read_app_config().get("adb_device_ip") or "").split(":")[0]
            snap = {"status": "waiting", "device_ip": dev_ip, "last_set_end_time": None, "today_sets": 0}
            sf = TELEMETRY_DIR / "collector_status.json"
            if sf.is_file():
                try:
                    snap.update(json.loads(sf.read_text(encoding="utf-8")))
                except (OSError, json.JSONDecodeError):
                    pass
        today_str = date.today().isoformat()
        today_sets = self._load_telemetry_sets(date_filter=today_str)
        snap["today_sets"] = len(today_sets)
        if today_sets:
            snap["last_set_end_time"] = today_sets[-1].get("end_time_iso") or snap.get("last_set_end_time")
        self._json_response(200, snap)

    @staticmethod
    def _read_clean_log():
        if not CLEAN_TRAINING_LOG_PATH.is_file():
            return []
        rows = []
        try:
            for line in CLEAN_TRAINING_LOG_PATH.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                    if isinstance(obj, dict) and obj.get("session_id"):
                        rows.append(obj)
                except json.JSONDecodeError:
                    continue
        except OSError:
            pass
        return rows

    @staticmethod
    def _write_clean_log(rows):
        CLEAN_TRAINING_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = CLEAN_TRAINING_LOG_PATH.with_suffix(".jsonl.tmp")
        content = "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + ("\n" if rows else "")
        tmp.write_text(content, encoding="utf-8")
        tmp.replace(CLEAN_TRAINING_LOG_PATH)

    def _fetch_upstream_json(self, api_path, auth_header, method="GET", payload=None):
        if "languageId=" not in api_path:
            sep = "&" if "?" in api_path else "?"
            api_path = f"{api_path}{sep}languageId=en"
        req = urllib.request.Request(
            UPSTREAM + api_path,
            data=(json.dumps(payload).encode("utf-8") if payload is not None else None),
            method=method,
        )
        if auth_header:
            req.add_header("Authorization", auth_header)
        req.add_header("Content-Type", "application/json")
        with urllib.request.urlopen(req, timeout=15) as resp:
            return json.loads(resp.read().decode("utf-8"))

    @staticmethod
    def _parse_local_epoch(val):
        if isinstance(val, (int, float)):
            return float(val) / 1000.0 if val > 1e12 else float(val)
        s = str(val or "").strip()
        if not s:
            return None
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
            try:
                return datetime.strptime(s[:19], fmt).timestamp()
            except ValueError:
                continue
        return None

    def _extract_cloud_sets_for_date(self, date_str, body_workouts=None, target_start_ts=None):
        workouts = body_workouts if isinstance(body_workouts, list) else None
        cloud_error = None
        if workouts is None:
            auth = self.headers.get("Authorization")
            if not auth:
                tok = str(self._read_auth_cache().get("token") or "").strip()
                if tok:
                    auth = f"Bearer {tok}"
            if auth:
                try:
                    from urllib.parse import quote
                    base_d = date.fromisoformat(date_str)
                    start_q = quote(f"{(base_d - timedelta(days=1)).isoformat()} 00:00:00")
                    end_q = quote(f"{(base_d + timedelta(days=1)).isoformat()} 23:59:59")
                    listed = self._fetch_upstream_json(
                        f"/api/sport/record/list?page=1&size=50&startTime={start_q}&endTime={end_q}",
                        auth,
                    )
                    listed_data = listed.get("data") if isinstance(listed, dict) else listed
                    if isinstance(listed_data, dict):
                        rows = listed_data.get("records") or listed_data.get("list") or listed_data.get("rows") or []
                    elif isinstance(listed_data, list):
                        rows = listed_data
                    else:
                        rows = []
                    workouts = []
                    for r in rows:
                        if not isinstance(r, dict):
                            continue
                        rid = r.get("sportRecordId") or r.get("recordId")
                        if not rid:
                            continue
                        det = self._fetch_upstream_json(f"/api/sport/record/detail?recordId={rid}", auth)
                        if isinstance(det, dict) and isinstance(det.get("data"), dict):
                            workouts.append(det["data"])
                        elif isinstance(det, dict) and isinstance(det.get("extData"), list):
                            workouts.append(det)
                except Exception as exc:
                    cloud_error = str(exc)
                    workouts = []
            else:
                cloud_error = "Missing Authorization token (please log in first)"
                workouts = []

        return Handler._extract_cloud_sets_from_workouts(workouts, target_start_ts=target_start_ts, cloud_error=cloud_error)

    @staticmethod
    def _extract_cloud_sets_from_workouts(workouts, target_start_ts=None, cloud_error=None):
        # Keep only workouts with >= 1 valid (count > 0) set
        valid_workouts = []
        for w in workouts:
            if not isinstance(w, dict):
                continue
            ext_raw = w.get("extData")
            if isinstance(ext_raw, str):
                try:
                    ext_raw = json.loads(ext_raw)
                except json.JSONDecodeError:
                    ext_raw = None
            if not isinstance(ext_raw, list):
                continue
            valid_ext = [x for x in ext_raw if isinstance(x, dict) and int(x.get("count") or 0) > 0]
            if not valid_ext:
                continue
            w_ts = Handler._parse_local_epoch(w.get("startTime"))
            valid_workouts.append((w, valid_ext, w_ts))

        if target_start_ts is not None and valid_workouts:
            in_window = [
                (abs(w_ts - target_start_ts), w, ext)
                for (w, ext, w_ts) in valid_workouts
                if w_ts is not None and abs(w_ts - target_start_ts) <= 7200.0
            ]
            if in_window:
                in_window.sort(key=lambda item: item[0])
                _, best_w, best_ext = in_window[0]
                chosen = [(best_w, best_ext)]
            else:
                chosen = []
                if cloud_error is None:
                    cloud_error = "No cloud workout found within ±2 hours of session start"
        else:
            chosen = [(w, ext) for (w, ext, _) in valid_workouts]

        cloud_sets = []
        actions_seen = {}
        for w, valid_ext in chosen:
            ext_sorted = sorted(valid_ext, key=lambda x: int(x.get("sort") or 0))
            for item in ext_sorted:
                reps = int(item.get("count") or 0)
                aid = item.get("actionId")
                aname = str(item.get("actionName") or item.get("name") or (f"Action {aid}" if aid is not None else "")).strip()
                raw_w = float(item.get("weight") or 0)
                weight_kg = round(raw_w / 10.0, 1) if raw_w > 0 else 0.0
                raw_m = item.get("powerMode") if item.get("powerMode") is not None else item.get("mode")
                mode = int(raw_m) if raw_m is not None and str(raw_m).isdigit() else 0
                dur = float(item.get("duration") or 0)
                if aid is not None and aname:
                    actions_seen[str(aid)] = {"actionId": aid, "action_name": aname, "weight_kg": weight_kg, "mode": mode}
                cloud_sets.append({
                    "actionId": aid,
                    "action_name": aname,
                    "weight_kg": weight_kg,
                    "mode": mode,
                    "mode_name": MODE_LABELS.get(mode, f"Mode {mode}"),
                    "reps": reps,
                    "duration_sec": dur,
                })
        return cloud_sets, list(actions_seen.values()), cloud_error

    @staticmethod
    def _merge_cloud_drop_sets(cloud_sets, tel_sets):
        """Pre-merge adjacent same-action cloud rows where weight drops mid-set without motor disengage."""
        if len(cloud_sets) < 2:
            return list(cloud_sets)
        valid_tel = [
            ts for ts in tel_sets
            if max(int(ts.get("max_rom_l") or 0), int(ts.get("max_rom_r") or 0)) >= 20
        ]
        if not valid_tel:
            return list(cloud_sets)

        merged = []
        i = 0
        n = len(cloud_sets)
        while i < n:
            if i + 1 < n:
                c1, c2 = cloud_sets[i], cloud_sets[i + 1]
                same_action = (
                    (c1.get("actionId") is not None and c1.get("actionId") == c2.get("actionId"))
                    or (c1.get("action_name") and c1.get("action_name") == c2.get("action_name"))
                )
                w1, w2 = float(c1.get("weight_kg") or 0.0), float(c2.get("weight_kg") or 0.0)
                if same_action and w2 < w1:
                    sum_reps = int(c1.get("reps") or 0) + int(c2.get("reps") or 0)
                    sum_dur = int(c1.get("duration_sec") or 0) + int(c2.get("duration_sec") or 0)
                    lo = max(0, len(merged) - 2)
                    hi = min(len(valid_tel), len(merged) + 4)
                    nearby_tel = valid_tel[lo:hi] or valid_tel
                    matches_single_tel = any(
                        abs(float(ts.get("tut_sec") or 0) - sum_dur) <= 12.0
                        and abs(int(ts.get("reps") or 0) - sum_reps) <= 2
                        for ts in nearby_tel
                    )
                    if matches_single_tel:
                        w1_str = f"{w1:g}"
                        w2_str = f"{w2:g}"
                        merged.append({
                            **c1,
                            "weight_kg": w1,
                            "weight_label": f"{w1_str} → {w2_str} kg",
                            "is_drop_set": True,
                            "drop_detail": f"{int(c1.get('reps') or 0)}x{w1_str}kg + {int(c2.get('reps') or 0)}x{w2_str}kg",
                            "reps": sum_reps,
                            "duration_sec": sum_dur,
                        })
                        i += 2
                        continue
            merged.append(cloud_sets[i])
            i += 1
        return merged

    @staticmethod
    def _align_sequences(tel_sets, cloud_sets):
        cloud_sets = Handler._merge_cloud_drop_sets(cloud_sets, tel_sets)
        n_t, n_c = len(tel_sets), len(cloud_sets)
        if not n_c:
            return [{**ts, "ignored": False, "confidence": "unmatched"} for ts in tel_sets], "needs_review"

        valid_indices = [
            i for i, ts in enumerate(tel_sets)
            if max(int(ts.get("max_rom_l") or 0), int(ts.get("max_rom_r") or 0)) >= 20
        ]
        n_v = len(valid_indices)
        matched_map = {}  # tel_idx -> cloud_idx

        def pair_cost(t_idx, c_idx):
            ts, cs = tel_sets[t_idx], cloud_sets[c_idx]
            dur_diff = abs(float(cs["duration_sec"]) - float(ts.get("tut_sec") or 0))
            rep_diff = abs(int(cs["reps"]) - int(ts.get("reps") or 0))
            energy = float(ts.get("waveform_energy") or 0.0)
            # Small tie-breaker preferring genuine higher-energy sets over accidental taps
            energy_penalty = 5.0 if (energy > 0 and energy < 2.0 and float(cs["duration_sec"]) >= 10.0) else 0.0
            return dur_diff + 2.0 * rep_diff + energy_penalty

        if n_v >= n_c and n_v > 0:
            # Match all n_c cloud sets to best n_c telemetry segments in chronological order
            INF = 1e18
            dp = [[INF] * (n_v + 1) for _ in range(n_c + 1)]
            take = [[False] * (n_v + 1) for _ in range(n_c + 1)]
            for j in range(n_v + 1):
                dp[0][j] = 0.0
            for i in range(1, n_c + 1):
                for j in range(i, n_v + 1):
                    skip_cost = dp[i][j - 1]
                    use_cost = dp[i - 1][j - 1] + pair_cost(valid_indices[j - 1], i - 1)
                    if use_cost <= skip_cost:
                        dp[i][j] = use_cost
                        take[i][j] = True
                    else:
                        dp[i][j] = skip_cost
            i, j = n_c, n_v
            while i > 0 and j > 0:
                if take[i][j]:
                    matched_map[valid_indices[j - 1]] = i - 1
                    i -= 1
                    j -= 1
                else:
                    j -= 1
        elif n_v > 0:
            # n_v < n_c: match all n_v telemetry segments to best n_v cloud sets in chronological order
            INF = 1e18
            dp = [[INF] * (n_c + 1) for _ in range(n_v + 1)]
            take = [[False] * (n_c + 1) for _ in range(n_v + 1)]
            for j in range(n_c + 1):
                dp[0][j] = 0.0
            for i in range(1, n_v + 1):
                for j in range(i, n_c + 1):
                    skip_cost = dp[i][j - 1]
                    use_cost = dp[i - 1][j - 1] + pair_cost(valid_indices[i - 1], j - 1)
                    if use_cost <= skip_cost:
                        dp[i][j] = use_cost
                        take[i][j] = True
                    else:
                        dp[i][j] = skip_cost
            i, j = n_v, n_c
            while i > 0 and j > 0:
                if take[i][j]:
                    matched_map[valid_indices[i - 1]] = j - 1
                    i -= 1
                    j -= 1
                else:
                    j -= 1

        aligned = []
        for t_idx, ts in enumerate(tel_sets):
            if t_idx in matched_map:
                cs = cloud_sets[matched_map[t_idx]]
                tut = float(ts.get("tut_sec") or 0)
                is_high = abs(float(cs["duration_sec"]) - tut) <= 12.0
                aligned.append({
                    **ts,
                    "actionId": cs["actionId"],
                    "action_name": cs["action_name"],
                    "weight_kg": cs["weight_kg"],
                    "weight_label": cs.get("weight_label"),
                    "is_drop_set": bool(cs.get("is_drop_set")),
                    "drop_detail": cs.get("drop_detail"),
                    "mode": cs["mode"],
                    "mode_name": cs["mode_name"],
                    "telemetry_reps": ts.get("reps"),
                    "reps": cs["reps"],  # Cloud History is authoritative for reps
                    "cloud_reps": cs["reps"],
                    "cloud_duration_sec": cs["duration_sec"],
                    "ignored": False,
                    "confidence": "high" if is_high else "needs_review",
                })
            else:
                is_prot = (
                    telemetry_engine.is_protected_working_set(ts)
                    if telemetry_engine is not None
                    else (float(ts.get("tut_sec") or 0.0) >= 15.0 and int(ts.get("reps") or 0) >= 5)
                )
                aligned.append({
                    **ts,
                    "actionId": None,
                    "action_name": "",
                    "weight_kg": 0.0,
                    "mode": 0,
                    "mode_name": "Standard",
                    "cloud_reps": None,
                    "cloud_duration_sec": None,
                    "ignored": not is_prot,
                    "protected": is_prot,
                    "confidence": "unmatched" if is_prot else "noise",
                })

        # Requirement 2: ROM & Waveform continuity check across same-exercise sets
        if telemetry_engine is not None:
            action_refs = {}
            for item in aligned:
                if item.get("ignored") or not item.get("action_name"):
                    continue
                akey = str(item.get("actionId") if item.get("actionId") is not None else item.get("action_name"))
                if akey not in action_refs:
                    action_refs[akey] = item
                else:
                    ok_cont, reason = telemetry_engine.check_set_continuity(item, action_refs[akey])
                    if not ok_cont:
                        item["confidence"] = "mismatch"
                        item["mismatch_reason"] = reason

            # Requirement 4: Filter < 15s short-rest + low-confidence/short-TUT + inconsistent adjustment sets
            telemetry_engine.filter_short_rest_adjustments(aligned)

        high_count = sum(1 for item in aligned if not item.get("ignored") and item.get("confidence") == "high")

        # Recalculate Rest Time strictly between consecutive non-ignored sets (Set[N].start - Set[N-1].end)
        merge_win = telemetry_engine.SESSION_MERGE_WINDOW_SEC if telemetry_engine is not None else 3600.0
        prev_end_ts = None
        for item in aligned:
            if item.get("ignored"):
                item["rest_since_prev_sec"] = None
                item["rest_formatted"] = None
                continue
            s_ts = (
                telemetry_engine._parse_set_epoch(item, "start_time")
                if telemetry_engine is not None
                else item.get("start_timestamp")
            )
            e_ts = (
                telemetry_engine._parse_set_epoch(item, "end_time")
                if telemetry_engine is not None
                else item.get("end_timestamp")
            )
            if prev_end_ts is not None and isinstance(s_ts, (int, float)) and 0.0 <= (float(s_ts) - float(prev_end_ts)) <= merge_win:
                rest_s = round(float(s_ts) - float(prev_end_ts), 1)
                mins, secs = int(rest_s // 60), int(round(rest_s % 60))
                if secs == 60:
                    mins += 1
                    secs = 0
                item["rest_since_prev_sec"] = rest_s
                item["rest_formatted"] = f"{mins:02d}m {secs:02d}s"
            else:
                item["rest_since_prev_sec"] = None
                item["rest_formatted"] = None
            prev_end_ts = e_ts if isinstance(e_ts, (int, float)) else s_ts

        overall = "high" if (len(matched_map) > 0 and high_count == len(matched_map)) else "needs_review"
        return aligned, overall

    def telemetry_sessions_get(self):
        sessions = self._group_sessions(self._load_telemetry_sets())
        with CLEAN_LOG_LOCK:
            approved_map = {r["session_id"]: r for r in self._read_clean_log()}
        for sess in sessions:
            app = approved_map.get(sess["session_id"])
            sess["approved"] = app is not None
            if app and isinstance(app.get("sets"), list):
                by_id = {s.get("set_id"): s for s in app["sets"] if s.get("set_id")}
                for s in sess["sets"]:
                    m = by_id.get(s.get("set_id"))
                    if m:
                        s["actionId"] = m.get("actionId")
                        s["action_name"] = m.get("action_name", "")
                        s["weight_kg"] = m.get("weight_kg", 0.0)
                        s["mode"] = m.get("mode", 0)
                        s["mode_name"] = m.get("mode_name", MODE_LABELS.get(int(m.get("mode") or 0), "Standard"))
                        s["confidence"] = "high"
                        if m.get("manual_range") is not None:
                            s["manual_range"] = m.get("manual_range")
                        if m.get("manual_reps") is not None:
                            s["manual_reps"] = m.get("manual_reps")
                            s["reps"] = int(m.get("manual_reps"))
        self._json_response(200, sessions)

    @staticmethod
    def _backfill_vbt_on_clean_sessions(rows):
        """Ensure existing clean_training_log rows carry VBT (VL%, best/min MCV) and Tempo from disk CSV/JSON."""
        if telemetry_engine is None or not isinstance(rows, list):
            return rows
        for sess in rows:
            if not isinstance(sess, dict) or not isinstance(sess.get("sets"), list):
                continue
            for s in sess["sets"]:
                if not isinstance(s, dict):
                    continue
                has_vbt = (
                    s.get("velocity_loss_pct") is not None
                    and int(s.get("best_rep_mcv") or s.get("best_mcv_mm_s") or 0) > 0
                    and int(s.get("min_rep_mcv") or 0) > 0
                )
                if has_vbt:
                    continue
                set_id = s.get("set_id")
                if not set_id:
                    continue
                json_path, csv_path = Handler._resolve_set_paths(set_id)
                if csv_path is not None and csv_path.is_file():
                    samples = Handler._read_csv_samples(csv_path)
                    if samples:
                        mr = s.get("manual_range")
                        if mr is None and json_path is not None and json_path.is_file():
                            try:
                                mr = json.loads(json_path.read_text(encoding="utf-8")).get("manual_range")
                            except (OSError, json.JSONDecodeError):
                                mr = None
                        analysis = telemetry_engine.analyze_set(samples, manual_range=mr)
                        if mr is not None:
                            s["manual_range"] = analysis.get("manual_range")
                        s["velocity_loss_pct"] = analysis.get("velocity_loss_pct")
                        s["best_rep_mcv"] = int(analysis.get("best_rep_mcv") or 0)
                        s["min_rep_mcv"] = int(analysis.get("min_rep_mcv") or 0)
                        s["last_rep_mcv"] = int(analysis.get("last_rep_mcv") or 0)
                        s["best_mcv_mm_s"] = s["best_rep_mcv"]
                        s["last_mcv_mm_s"] = s["last_rep_mcv"]
                        s["filtered_artifact_reps"] = int(analysis.get("filtered_artifact_reps") or 0)
                        if not s.get("avg_concentric_sec"):
                            s["avg_concentric_sec"] = float(analysis.get("avg_concentric_sec") or 0.0)
                        if not s.get("avg_eccentric_sec"):
                            s["avg_eccentric_sec"] = float(analysis.get("avg_eccentric_sec") or 0.0)
                        continue
                if json_path is not None and json_path.is_file():
                    try:
                        raw = json.loads(json_path.read_text(encoding="utf-8"))
                        peaks = raw.get("peaks") if isinstance(raw, dict) and isinstance(raw.get("peaks"), list) else []
                        if peaks:
                            vl_p, b_m, m_m, l_m = telemetry_engine.compute_vbt_from_peaks(peaks)
                            s["velocity_loss_pct"] = vl_p
                            s["best_rep_mcv"] = b_m
                            s["min_rep_mcv"] = m_m
                            s["last_rep_mcv"] = l_m
                            s["best_mcv_mm_s"] = b_m
                            s["last_mcv_mm_s"] = l_m
                        if not s.get("avg_concentric_sec") and raw.get("avg_concentric_sec"):
                            s["avg_concentric_sec"] = float(raw.get("avg_concentric_sec") or 0.0)
                        if not s.get("avg_eccentric_sec") and raw.get("avg_eccentric_sec"):
                            s["avg_eccentric_sec"] = float(raw.get("avg_eccentric_sec") or 0.0)
                    except (OSError, json.JSONDecodeError, ValueError):
                        pass
        return rows

    def telemetry_clean_log_get(self):
        with CLEAN_LOG_LOCK:
            rows = self._read_clean_log()
        self._backfill_vbt_on_clean_sessions(rows)
        self._json_response(200, rows)

    @staticmethod
    def _quarantine_and_purge_junk(aligned_sets):
        """Move unmatched non-protected junk sets to _junk_quarantine and purge files > 24h old."""
        quarantine_root = TELEMETRY_DIR / "_junk_quarantine"
        purged = 0
        for s in aligned_sets:
            if not s.get("ignored"):
                continue
            is_prot = (
                telemetry_engine.is_protected_working_set(s)
                if telemetry_engine is not None
                else (float(s.get("tut_sec") or 0.0) >= 15.0 and int(s.get("reps") or 0) >= 5)
            )
            if is_prot:
                continue
            set_id = s.get("set_id")
            if not set_id:
                continue
            json_path, csv_path = Handler._resolve_set_paths(set_id)
            for p in (json_path, csv_path):
                if p is not None and p.is_file():
                    dest_dir = quarantine_root / p.parent.name
                    dest_dir.mkdir(parents=True, exist_ok=True)
                    try:
                        p.replace(dest_dir / p.name)
                        purged += 1
                    except OSError:
                        pass
        # Purge quarantined junk files older than 24 hours
        if quarantine_root.is_dir():
            cutoff = datetime.now().timestamp() - 24 * 3600
            for f in quarantine_root.rglob("*"):
                if f.is_file():
                    try:
                        if f.stat().st_mtime < cutoff:
                            f.unlink()
                    except OSError:
                        pass
        return purged

    def telemetry_session_match_post(self, session_id):
        sessions = self._group_sessions(self._load_telemetry_sets())
        sess = next((s for s in sessions if s["session_id"] == session_id), None)
        if not sess:
            self._json_response(404, {"error": "Telemetry session not found"})
            return
        try:
            length = int(self.headers.get("Content-Length", 0) or 0)
            body = json.loads(self.rfile.read(length).decode("utf-8")) if length > 0 else {}
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
            body = {}
        target_ts = self._parse_local_epoch(f"{sess['date']} {sess['start_time']}")
        if target_ts is None and sess["sets"]:
            target_ts = sess["sets"][0].get("start_timestamp")
        cloud_sets, available_actions, cloud_error = self._extract_cloud_sets_for_date(
            sess["date"],
            body_workouts=body.get("history_workouts") if isinstance(body, dict) else None,
            target_start_ts=target_ts,
        )
        aligned_sets, overall_conf = self._align_sequences(sess["sets"], cloud_sets)
        purged_files = 0
        if cloud_sets:
            purged_files = self._quarantine_and_purge_junk(aligned_sets)
            aligned_sets = [s for s in aligned_sets if not s.get("ignored")]
        matched_count = sum(1 for s in aligned_sets if s.get("action_name"))
        self._json_response(200, {
            "session_id": session_id,
            "date": sess["date"],
            "confidence": overall_conf,
            "cloud_set_count": len(cloud_sets),
            "matched_count": matched_count,
            "telemetry_set_count": len(aligned_sets),
            "purged_junk_files": purged_files,
            "cloud_error": cloud_error,
            "available_actions": available_actions,
            "sets": aligned_sets,
        })

    def telemetry_session_approve_post(self, session_id):
        try:
            length = int(self.headers.get("Content-Length", 0) or 0)
            if length <= 0 or length > 2_000_000:
                self._json_response(400, {"error": "Expected JSON payload under 2 MB"})
                return
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
            self._json_response(400, {"error": "Invalid JSON payload"})
            return
        if not isinstance(payload, dict) or not isinstance(payload.get("sets"), list) or not payload["sets"]:
            self._json_response(400, {"error": "Session sets array is required"})
            return
        clean_sets = []
        for s in payload["sets"]:
            if not isinstance(s, dict) or s.get("ignored"):
                continue
            mode = int(s.get("mode") or 0)
            clean_sets.append({
                "set_id": s.get("set_id"),
                "set_number": s.get("set_number"),
                "start_time": s.get("start_time"),
                "end_time": s.get("end_time"),
                "tut_sec": s.get("tut_sec"),
                "rest_since_prev_sec": s.get("rest_since_prev_sec"),
                "reps": int(s.get("reps") or 0),
                "max_rom_l": int(s.get("max_rom_l") or 0),
                "max_rom_r": int(s.get("max_rom_r") or 0),
                "is_unilateral": bool(s.get("is_unilateral")),
                "active_side": s.get("active_side"),
                "pause_count": int(s.get("pause_count") or 0),
                "max_pause_sec": float(s.get("max_pause_sec") or 0.0),
                "total_pause_sec": float(s.get("total_pause_sec") or 0.0),
                "rom_dropoff_pct": float(s.get("rom_dropoff_pct") or 0.0),
                "avg_vel": float(s.get("avg_vel") or 0.0),
                "peak_vel": int(s.get("peak_vel") or 0),
                "actionId": s.get("actionId"),
                "action_name": str(s.get("action_name") or "").strip(),
                "weight_kg": round(float(s.get("weight_kg") or 0.0), 1),
                "is_drop_set": bool(s.get("is_drop_set")),
                "drop_detail": s.get("drop_detail"),
                "weight_label": s.get("weight_label"),
                "mode": mode,
                "mode_name": MODE_LABELS.get(mode, f"Mode {mode}"),
                "manual_range": s.get("manual_range"),
                "manual_reps": s.get("manual_reps"),
                "velocity_loss_pct": s.get("velocity_loss_pct"),
                "best_rep_mcv": int(s.get("best_rep_mcv") or 0),
                "min_rep_mcv": int(s.get("min_rep_mcv") or 0),
                "last_rep_mcv": int(s.get("last_rep_mcv") or 0),
                "best_mcv_mm_s": int(s.get("best_mcv_mm_s") or s.get("best_rep_mcv") or 0),
                "last_mcv_mm_s": int(s.get("last_mcv_mm_s") or s.get("last_rep_mcv") or 0),
                "avg_concentric_sec": float(s.get("avg_concentric_sec") or 0.0),
                "avg_eccentric_sec": float(s.get("avg_eccentric_sec") or 0.0),
                "filtered_artifact_reps": int(s.get("filtered_artifact_reps") or 0),
            })
        record = {
            "session_id": session_id,
            "date": str(payload.get("date") or ""),
            "start_time": str(payload.get("start_time") or ""),
            "end_time": str(payload.get("end_time") or ""),
            "total_session_sec": float(payload.get("total_session_sec") or 0.0),
            "total_tut_sec": float(payload.get("total_tut_sec") or 0.0),
            "avg_rest_sec": payload.get("avg_rest_sec"),
            "approved_at": datetime.now().isoformat(timespec="seconds"),
            "sets": clean_sets,
        }
        try:
            with CLEAN_LOG_LOCK:
                rows = [r for r in self._read_clean_log() if r.get("session_id") != session_id]
                rows.append(record)
                rows.sort(key=lambda r: (str(r.get("date", "")), str(r.get("start_time", ""))))
                self._write_clean_log(rows)
                total = len(rows)
            self._json_response(200, {"approved": True, "session_id": session_id, "total_approved_sessions": total})
        except OSError as e:
            self._json_response(500, {"error": "Could not save clean training log", "detail": str(e)})

    def telemetry_set_get(self, set_id):
        json_path, csv_path = self._resolve_set_paths(set_id)
        if not json_path or not json_path.is_file():
            self._json_response(404, {"error": "Telemetry set not found"})
            return
        try:
            data = json.loads(json_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as e:
            self._json_response(500, {"error": "Could not read telemetry set", "detail": str(e)})
            return
        data["set_id"] = set_id
        data["samples"] = self._read_csv_samples(csv_path)
        if data["samples"] and telemetry_engine is not None:
            if data.get("auto_range") is None or data.get("raw_duration_s") is None:
                auto_res = telemetry_engine.analyze_set(data["samples"])
                data.setdefault("auto_range", auto_res.get("auto_range"))
                data.setdefault("raw_duration_s", auto_res.get("raw_duration_s"))
        self._json_response(200, data)

    def telemetry_set_trim_post(self, set_id):
        if telemetry_engine is None:
            self._json_response(500, {"error": "Telemetry engine unavailable"})
            return
        json_path, csv_path = self._resolve_set_paths(set_id)
        if not json_path or not json_path.is_file() or not csv_path or not csv_path.is_file():
            self._json_response(404, {"error": "Telemetry set or raw CSV not found"})
            return
        try:
            length = int(self.headers.get("Content-Length", 0) or 0)
            if length <= 0 or length > 64_000:
                self._json_response(400, {"error": "Expected JSON payload under 64 KB"})
                return
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
            self._json_response(400, {"error": "Invalid JSON payload"})
            return
        if not isinstance(payload, dict):
            self._json_response(400, {"error": "JSON object expected"})
            return
        samples = self._read_csv_samples(csv_path)
        if not samples:
            self._json_response(400, {"error": "No waveform samples available for this set"})
            return
        raw_dur = float(samples[-1][0])
        reset_flag = bool(payload.get("reset"))
        mr_in = None if reset_flag else payload.get("manual_range")
        manual_range = None
        if mr_in is not None:
            if not isinstance(mr_in, (list, tuple)) or len(mr_in) < 2:
                self._json_response(400, {"error": "manual_range must be [start_sec, end_sec] or null"})
                return
            try:
                s_val = max(0.0, float(mr_in[0]))
                e_val = min(raw_dur, float(mr_in[1]))
            except (TypeError, ValueError):
                self._json_response(400, {"error": "manual_range values must be numeric"})
                return
            if e_val <= s_val:
                self._json_response(400, {"error": "End time must be greater than Start time"})
                return
            manual_range = (round(s_val, 2), round(e_val, 2))

        auto_analysis = telemetry_engine.analyze_set(samples)
        analysis = auto_analysis if manual_range is None else telemetry_engine.analyze_set(samples, manual_range=manual_range)
        try:
            raw = json.loads(json_path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                raw = {}
        except (OSError, json.JSONDecodeError):
            raw = {}

        auto_reps = int(analysis.get("reps") or 0)
        kept_manual_reps = raw.get("manual_reps")
        updated_fields = {
            "manual_range": analysis.get("manual_range"),
            "auto_range": auto_analysis.get("auto_range"),
            "raw_duration_s": auto_analysis.get("raw_duration_s"),
            "auto_reps": auto_reps,
            "reps": int(kept_manual_reps) if kept_manual_reps is not None else auto_reps,
            "filtered_artifact_reps": int(analysis.get("filtered_artifact_reps") or 0),
            "duration_s": float(analysis.get("duration_s") or 0.0),
            "tut_sec": round(float(analysis.get("duration_s") or 0.0), 1),
            "left_max_rom_mm": int(analysis.get("left_max_rom_mm") or 0),
            "right_max_rom_mm": int(analysis.get("right_max_rom_mm") or 0),
            "max_rom_l": int(analysis.get("left_max_rom_mm") or 0),
            "max_rom_r": int(analysis.get("right_max_rom_mm") or 0),
            "max_rom_mm": int(analysis.get("max_rom_mm") or 0),
            "is_unilateral": bool(analysis.get("is_unilateral")),
            "active_side": analysis.get("active_side"),
            "pause_count": int(analysis.get("pause_count") or 0),
            "max_pause_sec": float(analysis.get("max_pause_sec") or 0.0),
            "total_pause_sec": float(analysis.get("total_pause_sec") or 0.0),
            "rom_drop_pct": float(analysis.get("rom_drop_pct") or 0.0),
            "rom_dropoff_pct": round(float(analysis.get("rom_drop_pct") or 0.0), 1),
            "vel_drop_pct": float(analysis.get("vel_drop_pct") or 0.0),
            "avg_vel": float(analysis.get("avg_vel") or 0.0),
            "peak_vel": int(analysis.get("peak_vel") or 0),
            "velocity_loss_pct": analysis.get("velocity_loss_pct"),
            "best_rep_mcv": int(analysis.get("best_rep_mcv") or 0),
            "min_rep_mcv": int(analysis.get("min_rep_mcv") or 0),
            "last_rep_mcv": int(analysis.get("last_rep_mcv") or 0),
            "best_mcv_mm_s": int(analysis.get("best_rep_mcv") or 0),
            "last_mcv_mm_s": int(analysis.get("last_rep_mcv") or 0),
            "avg_concentric_sec": float(analysis.get("avg_concentric_sec") or 0.0),
            "avg_eccentric_sec": float(analysis.get("avg_eccentric_sec") or 0.0),
            "waveform_energy": float(analysis.get("waveform_energy") or 0.0),
            "concentric_eccentric_ratio": float(analysis.get("concentric_eccentric_ratio") or 1.0),
            "avg_rep_sec": float(analysis.get("avg_rep_sec") or 0.0),
            "normalized_rep_profile": analysis.get("normalized_rep_profile") or [],
            "peaks": analysis.get("peaks") or [],
            "diagnosis": analysis.get("diagnosis") or "",
        }
        raw.update(updated_fields)
        try:
            tmp_j = json_path.with_suffix(".json.tmp")
            tmp_j.write_text(json.dumps(raw, indent=2, ensure_ascii=False), encoding="utf-8")
            tmp_j.replace(json_path)
        except OSError as e:
            self._json_response(500, {"error": "Could not save trimmed set", "detail": str(e)})
            return

        # Sync recalculated VBT/ROM metrics into clean_training_log.jsonl if this set is already approved
        try:
            with CLEAN_LOG_LOCK:
                rows = self._read_clean_log()
                changed = False
                for sess in rows:
                    if not isinstance(sess, dict) or not isinstance(sess.get("sets"), list):
                        continue
                    for cs in sess["sets"]:
                        if isinstance(cs, dict) and cs.get("set_id") == set_id:
                            for k in (
                                "manual_range", "reps", "tut_sec", "max_rom_l", "max_rom_r",
                                "is_unilateral", "active_side", "pause_count", "max_pause_sec",
                                "total_pause_sec", "rom_dropoff_pct", "avg_vel", "peak_vel",
                                "velocity_loss_pct", "best_rep_mcv", "min_rep_mcv", "last_rep_mcv",
                                "best_mcv_mm_s", "last_mcv_mm_s", "avg_concentric_sec",
                                "avg_eccentric_sec", "filtered_artifact_reps",
                            ):
                                cs[k] = updated_fields[k]
                            changed = True
                if changed:
                    self._write_clean_log(rows)
        except OSError:
            pass

        raw["set_id"] = set_id
        raw["samples"] = samples
        self._json_response(200, raw)

    def telemetry_set_reps_post(self, set_id):
        json_path, csv_path = self._resolve_set_paths(set_id)
        if not json_path or not json_path.is_file():
            self._json_response(404, {"error": "Telemetry set not found"})
            return
        try:
            length = int(self.headers.get("Content-Length", 0) or 0)
            if length <= 0 or length > 16_000:
                self._json_response(400, {"error": "Expected JSON payload under 16 KB"})
                return
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
            self._json_response(400, {"error": "Invalid JSON payload"})
            return
        if not isinstance(payload, dict):
            self._json_response(400, {"error": "JSON object expected"})
            return
        try:
            raw = json.loads(json_path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                raw = {}
        except (OSError, json.JSONDecodeError) as e:
            self._json_response(500, {"error": "Could not read telemetry set", "detail": str(e)})
            return

        reset_flag = bool(payload.get("reset"))
        mr_in = None if reset_flag else payload.get("manual_reps")
        if mr_in is None:
            # Restore auto-computed reps from waveform (respecting manual_range if set)
            restored_reps = raw.get("auto_reps")
            if csv_path is not None and csv_path.is_file() and telemetry_engine is not None:
                samples = self._read_csv_samples(csv_path)
                if samples:
                    analysis = telemetry_engine.analyze_set(samples, manual_range=raw.get("manual_range"))
                    restored_reps = int(analysis.get("reps") or 0)
            if restored_reps is None:
                restored_reps = int(raw.get("reps") or 0)
            raw["manual_reps"] = None
            raw["reps"] = int(restored_reps)
        else:
            try:
                rep_val = int(mr_in)
            except (TypeError, ValueError):
                self._json_response(400, {"error": "manual_reps must be an integer or null"})
                return
            if rep_val < 0 or rep_val > 200:
                self._json_response(400, {"error": "manual_reps must be between 0 and 200"})
                return
            if raw.get("auto_reps") is None:
                raw["auto_reps"] = int(raw.get("reps") or 0)
            raw["manual_reps"] = rep_val
            raw["reps"] = rep_val

        try:
            tmp_j = json_path.with_suffix(".json.tmp")
            tmp_j.write_text(json.dumps(raw, indent=2, ensure_ascii=False), encoding="utf-8")
            tmp_j.replace(json_path)
        except OSError as e:
            self._json_response(500, {"error": "Could not save manual reps", "detail": str(e)})
            return

        try:
            with CLEAN_LOG_LOCK:
                rows = self._read_clean_log()
                changed = False
                for sess in rows:
                    if not isinstance(sess, dict) or not isinstance(sess.get("sets"), list):
                        continue
                    for cs in sess["sets"]:
                        if isinstance(cs, dict) and cs.get("set_id") == set_id:
                            cs["reps"] = int(raw["reps"])
                            cs["manual_reps"] = raw.get("manual_reps")
                            changed = True
                if changed:
                    self._write_clean_log(rows)
        except OSError:
            pass

        raw["set_id"] = set_id
        self._json_response(200, raw)

    def telemetry_set_delete(self, set_id):
        json_path, csv_path = self._resolve_set_paths(set_id)
        if not json_path or (not json_path.exists() and not csv_path.exists()):
            self._json_response(404, {"error": "Telemetry set not found"})
            return
        try:
            if json_path.exists():
                json_path.unlink()
            if csv_path.exists():
                csv_path.unlink()
            self._json_response(200, {"deleted": set_id})
        except OSError as e:
            self._json_response(500, {"error": "Could not delete telemetry set", "detail": str(e)})

    def telemetry_export_get(self):
        qs = parse_qs(urlsplit(self.path).query)
        fmt = ((qs.get("format") or ["json"])[0] or "json").lower()
        set_id = (qs.get("set_id") or [None])[0]
        session_id = (qs.get("session_id") or [None])[0]

        if set_id:
            json_path, csv_path = self._resolve_set_paths(set_id)
            if not json_path or not json_path.is_file():
                self._json_response(404, {"error": "Telemetry set not found"})
                return
            fname = set_id.replace("/", "_")
            if fmt == "csv":
                data = csv_path.read_bytes() if csv_path.is_file() else b""
                self._download_response(200, data, "text/csv; charset=utf-8", f"{fname}.csv")
                return
            data = json.loads(json_path.read_text(encoding="utf-8"))
            data["samples"] = self._read_csv_samples(csv_path)
            self._download_response(200, json.dumps(data, indent=2, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8", f"{fname}.json")
            return

        sessions = self._group_sessions(self._load_telemetry_sets())
        target = next((s for s in sessions if s["session_id"] == session_id), sessions[0] if sessions else None)
        if not target:
            self._json_response(404, {"error": "No telemetry session found"})
            return
        fname = f"telemetry_{target['session_id']}"
        if fmt == "csv":
            buf = io.StringIO()
            w = csv.writer(buf)
            w.writerow(["set_id", "set_number", "date", "start_time", "end_time", "tut_sec", "rest_since_prev_sec", "reps", "max_rom_l", "max_rom_r", "rom_dropoff_pct", "avg_vel", "peak_vel", "diagnosis"])
            for s in target["sets"]:
                w.writerow([s.get("set_id"), s.get("set_number"), s.get("date"), s.get("start_time"), s.get("end_time"), s.get("tut_sec"), s.get("rest_since_prev_sec"), s.get("reps"), s.get("max_rom_l"), s.get("max_rom_r"), s.get("rom_dropoff_pct"), s.get("avg_vel"), s.get("peak_vel"), s.get("diagnosis")])
            self._download_response(200, buf.getvalue().encode("utf-8"), "text/csv; charset=utf-8", f"{fname}.csv")
            return
        out = dict(target)
        out["sets"] = [dict(s, samples=self._read_csv_samples(self._resolve_set_paths(s["set_id"])[1])) for s in target["sets"]]
        self._download_response(200, json.dumps(out, indent=2, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8", f"{fname}.json")

    def _download_response(self, status, data, content_type, filename):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    @staticmethod
    def _get_or_create_secret_key():
        if SECRET_KEY_PATH.is_file():
            try:
                val = SECRET_KEY_PATH.read_text(encoding="utf-8").strip()
                if len(val) >= 32:
                    return val
            except OSError:
                pass
        key = secrets.token_hex(32)
        try:
            SECRET_KEY_PATH.parent.mkdir(parents=True, exist_ok=True)
            tmp = SECRET_KEY_PATH.with_suffix(".tmp")
            tmp.write_text(key, encoding="utf-8")
            tmp.replace(SECRET_KEY_PATH)
        except OSError:
            pass
        return key

    @staticmethod
    def _sign_session_cookie(token):
        secret = Handler._get_or_create_secret_key().encode("utf-8")
        sig = hmac.new(secret, str(token).encode("utf-8"), hashlib.sha256).hexdigest()[:24]
        return f"v1.{sig}"

    @staticmethod
    def _read_auth_cache():
        if not AUTH_CACHE_PATH.is_file():
            return {}
        try:
            data = json.loads(AUTH_CACHE_PATH.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, json.JSONDecodeError):
            return {}

    @staticmethod
    def _save_auth_cache_silent(token, language_id="en", email=None, refresh_token=None, account=None):
        if not token:
            return
        try:
            AUTH_CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
            existing = Handler._read_auth_cache()
            next_email = email if email else existing.get("email")
            next_refresh = refresh_token if refresh_token else existing.get("refreshToken")
            next_account = account if account is not None else existing.get("account")
            if (
                existing.get("token") == token
                and existing.get("languageId") == (language_id or "en")
                and existing.get("email") == next_email
                and existing.get("refreshToken") == next_refresh
            ):
                return
            payload = {
                "token": token,
                "languageId": language_id or "en",
                "updated_at": datetime.now().isoformat(timespec="seconds"),
            }
            if next_email:
                payload["email"] = next_email
            if next_refresh:
                payload["refreshToken"] = next_refresh
            if next_account is not None:
                payload["account"] = next_account
            tmp = AUTH_CACHE_PATH.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
            tmp.replace(AUTH_CACHE_PATH)
        except OSError:
            pass

    def _json_response_with_cookie(self, status, data, cookie_header=None):
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        if cookie_header:
            self.send_header("Set-Cookie", cookie_header)
        self.end_headers()
        self.wfile.write(body)

    def auth_session_get(self):
        with AUTOPILOT_LOCK:
            cache = self._read_auth_cache()
        tok = str(cache.get("token") or "").strip()
        if not tok:
            self._json_response(200, {"authenticated": False})
            return
        cookie_val = self._sign_session_cookie(tok)
        cookie = f"myinnox1_session={cookie_val}; Path=/; Max-Age={SESSION_COOKIE_MAX_AGE}; SameSite=Lax"
        self._json_response_with_cookie(200, {
            "authenticated": True,
            "token": tok,
            "email": cache.get("email") or "Member",
            "languageId": cache.get("languageId") or "en",
            "refreshToken": cache.get("refreshToken") or "",
            "account": cache.get("account"),
        }, cookie_header=cookie)

    def auth_session_delete(self):
        with AUTOPILOT_LOCK:
            try:
                if AUTH_CACHE_PATH.is_file():
                    AUTH_CACHE_PATH.unlink()
            except OSError:
                pass
        cookie = "myinnox1_session=; Path=/; Max-Age=0; SameSite=Lax"
        self._json_response_with_cookie(200, {"authenticated": False, "cleared": True}, cookie_header=cookie)

    @staticmethod
    def _read_app_config():
        cfg = {
            "adb_device_ip": os.environ.get("ADB_SERIAL", "").strip(),
            "local_ollama_url": os.environ.get("LOCAL_OLLAMA_URL", "http://localhost:11434").strip(),
            "gemini_api_key": os.environ.get("GEMINI_API_KEY", "").strip(),
        }
        if APP_CONFIG_PATH.is_file():
            try:
                raw = json.loads(APP_CONFIG_PATH.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    for k in ("adb_device_ip", "local_ollama_url", "gemini_api_key"):
                        if isinstance(raw.get(k), str) and raw[k].strip():
                            cfg[k] = raw[k].strip()
            except (OSError, json.JSONDecodeError):
                pass
        return cfg

    @classmethod
    def _read_autopilot_config(cls):
        cfg = dict(DEFAULT_AUTOPILOT_CONFIG)
        if AUTOPILOT_CONFIG_PATH.is_file():
            try:
                raw = json.loads(AUTOPILOT_CONFIG_PATH.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    cfg.update({k: raw[k] for k in DEFAULT_AUTOPILOT_CONFIG if k in raw})
                    if cfg.get("model") in ("gemini-3.5-flash-lite", "gemini-2.5-flash", "gemini-4-hydrogen"):
                        cfg["model"] = "gemini-2.5-pro"
                        try:
                            tmp = AUTOPILOT_CONFIG_PATH.with_suffix(".json.tmp")
                            tmp.write_text(json.dumps(cfg, indent=2, ensure_ascii=False), encoding="utf-8")
                            tmp.replace(AUTOPILOT_CONFIG_PATH)
                        except OSError:
                            pass
            except (OSError, json.JSONDecodeError):
                pass
        app_cfg = cls._read_app_config()
        if not str(cfg.get("apiKey") or "").strip() and app_cfg.get("gemini_api_key"):
            cfg["apiKey"] = app_cfg["gemini_api_key"]
        if not str(cfg.get("localFallbackUrl") or "").strip() and app_cfg.get("local_ollama_url"):
            cfg["localFallbackUrl"] = app_cfg["local_ollama_url"]
        return cfg

    def app_settings_get(self):
        with AUTOPILOT_LOCK:
            cfg = self._read_app_config()
        self._json_response(200, {
            "adb_device_ip": cfg["adb_device_ip"],
            "local_ollama_url": cfg["local_ollama_url"],
            "gemini_api_key": self._mask_key(cfg["gemini_api_key"]),
            "has_gemini_api_key": bool(cfg["gemini_api_key"]),
        })

    def app_settings_post(self):
        try:
            length = int(self.headers.get("Content-Length", 0) or 0)
            payload = json.loads(self.rfile.read(length).decode("utf-8")) if length > 0 else {}
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
            self._json_response(400, {"error": "Invalid JSON"})
            return
        if not isinstance(payload, dict):
            self._json_response(400, {"error": "Expected JSON object"})
            return
        with AUTOPILOT_LOCK:
            cfg = self._read_app_config()
            if isinstance(payload.get("adb_device_ip"), str):
                cfg["adb_device_ip"] = payload["adb_device_ip"].strip()
            if isinstance(payload.get("local_ollama_url"), str):
                cfg["local_ollama_url"] = payload["local_ollama_url"].strip() or "http://localhost:11434"
            new_key = payload.get("gemini_api_key")
            if isinstance(new_key, str) and "••••" not in new_key:
                cfg["gemini_api_key"] = new_key.strip()
            APP_CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
            tmp = APP_CONFIG_PATH.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(cfg, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
            tmp.replace(APP_CONFIG_PATH)

            # Keep autopilot_config.json in sync when fields are updated
            ap_cfg = self._read_autopilot_config()
            if cfg["local_ollama_url"]:
                ap_cfg["localFallbackUrl"] = cfg["local_ollama_url"]
            if isinstance(new_key, str) and "••••" not in new_key:
                ap_cfg["apiKey"] = cfg["gemini_api_key"]
            AUTOPILOT_CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
            ap_tmp = AUTOPILOT_CONFIG_PATH.with_suffix(".json.tmp")
            ap_tmp.write_text(json.dumps(ap_cfg, indent=2, ensure_ascii=False), encoding="utf-8")
            ap_tmp.replace(AUTOPILOT_CONFIG_PATH)

        if collector is not None:
            collector.update_collector_status(
                export_dir=TELEMETRY_DIR,
                device_ip=cfg["adb_device_ip"].split(":")[0],
            )
        self._json_response(200, {
            "adb_device_ip": cfg["adb_device_ip"],
            "local_ollama_url": cfg["local_ollama_url"],
            "gemini_api_key": self._mask_key(cfg["gemini_api_key"]),
            "has_gemini_api_key": bool(cfg["gemini_api_key"]),
        })

    @staticmethod
    def _mask_key(key):
        s = str(key or "").strip()
        if not s:
            return ""
        if len(s) <= 8:
            return "••••"
        return f"{s[:4]}••••{s[-4:]}"

    def auth_cache_post(self):
        try:
            length = int(self.headers.get("Content-Length", 0) or 0)
            payload = json.loads(self.rfile.read(length).decode("utf-8")) if length > 0 else {}
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
            self._json_response(400, {"error": "Invalid JSON"})
            return
        tok = str(payload.get("token") or "").strip() if isinstance(payload, dict) else ""
        if tok.lower().startswith("bearer "):
            tok = tok[7:].strip()
        lang = str(payload.get("languageId") or "en").strip() if isinstance(payload, dict) else "en"
        email = str(payload.get("email") or "").strip() if isinstance(payload, dict) else ""
        refresh_token = str(payload.get("refreshToken") or "").strip() if isinstance(payload, dict) else ""
        account = payload.get("account") if isinstance(payload, dict) else None
        if not tok:
            self._json_response(400, {"error": "token is required"})
            return
        with AUTOPILOT_LOCK:
            self._save_auth_cache_silent(tok, lang, email=email or None, refresh_token=refresh_token or None, account=account)
        cookie_val = self._sign_session_cookie(tok)
        cookie = f"myinnox1_session={cookie_val}; Path=/; Max-Age={SESSION_COOKIE_MAX_AGE}; SameSite=Lax"
        self._json_response_with_cookie(200, {"cached": True}, cookie_header=cookie)

    def autopilot_config_get(self):
        with AUTOPILOT_LOCK:
            cfg = self._read_autopilot_config()
        masked = dict(cfg)
        masked["hasApiKey"] = bool(str(cfg.get("apiKey") or "").strip())
        masked["apiKey"] = self._mask_key(cfg.get("apiKey"))
        self._json_response(200, masked)

    def autopilot_config_post(self):
        try:
            length = int(self.headers.get("Content-Length", 0) or 0)
            payload = json.loads(self.rfile.read(length).decode("utf-8")) if length > 0 else {}
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
            self._json_response(400, {"error": "Invalid JSON"})
            return
        if not isinstance(payload, dict):
            self._json_response(400, {"error": "Expected JSON object"})
            return
        with AUTOPILOT_LOCK:
            cfg = self._read_autopilot_config()
            if "enabled" in payload:
                cfg["enabled"] = bool(payload["enabled"])
            if isinstance(payload.get("provider"), str) and payload["provider"] in ("gemini", "custom"):
                cfg["provider"] = payload["provider"]
            if isinstance(payload.get("endpoint"), str) and payload["endpoint"].strip():
                cfg["endpoint"] = payload["endpoint"].strip()
            if isinstance(payload.get("model"), str) and payload["model"].strip():
                cfg["model"] = payload["model"].strip()
            if isinstance(payload.get("webhookUrl"), str):
                cfg["webhookUrl"] = payload["webhookUrl"].strip()
            if isinstance(payload.get("localFallbackUrl"), str):
                cfg["localFallbackUrl"] = payload["localFallbackUrl"].strip()
            if isinstance(payload.get("localFallbackModel"), str):
                cfg["localFallbackModel"] = payload["localFallbackModel"].strip()
            new_key = payload.get("apiKey")
            if isinstance(new_key, str) and new_key.strip() and "••••" not in new_key:
                cfg["apiKey"] = new_key.strip()
            AUTOPILOT_CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
            tmp = AUTOPILOT_CONFIG_PATH.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(cfg, indent=2, ensure_ascii=False), encoding="utf-8")
            tmp.replace(AUTOPILOT_CONFIG_PATH)
        masked = dict(cfg)
        masked["hasApiKey"] = bool(str(cfg.get("apiKey") or "").strip())
        masked["apiKey"] = self._mask_key(cfg.get("apiKey"))
        self._json_response(200, masked)

    def autopilot_test_post(self):
        if autopilot is None:
            self._json_response(500, {"ok": False, "error": "autopilot module unavailable"})
            return
        try:
            length = int(self.headers.get("Content-Length", 0) or 0)
            payload = json.loads(self.rfile.read(length).decode("utf-8")) if length > 0 else {}
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
            payload = {}
        with AUTOPILOT_LOCK:
            cfg = self._read_autopilot_config()
        if isinstance(payload, dict):
            if isinstance(payload.get("endpoint"), str) and payload["endpoint"].strip():
                cfg["endpoint"] = payload["endpoint"].strip()
            if isinstance(payload.get("model"), str) and payload["model"].strip():
                cfg["model"] = payload["model"].strip()
            k = payload.get("apiKey")
            if isinstance(k, str) and k.strip() and "••••" not in k:
                cfg["apiKey"] = k.strip()
        try:
            headers = {"Content-Type": "application/json"}
            if cfg.get("apiKey"):
                headers["Authorization"] = f"Bearer {cfg['apiKey']}"
            res = autopilot._http_json(
                cfg["endpoint"],
                method="POST",
                headers=headers,
                payload={"model": cfg["model"], "messages": [{"role": "user", "content": "Reply with {\"ok\":true}"}], "max_tokens": 32},
                timeout=45.0,
            )
            content = ((res.get("choices") or [{}])[0].get("message") or {}).get("content", "OK")
            self._json_response(200, {"ok": True, "reply": str(content)[:120]})
        except urllib.error.HTTPError as exc:
            err_msg = str(exc)
            try:
                err_body = exc.read().decode("utf-8", errors="replace")
                err_json = json.loads(err_body)
                if isinstance(err_json, list) and err_json:
                    err_json = err_json[0]
                if isinstance(err_json, dict):
                    err_obj = err_json.get("error")
                    if isinstance(err_obj, dict) and err_obj.get("message"):
                        err_msg = str(err_obj["message"])
                    elif err_json.get("message"):
                        err_msg = str(err_json["message"])
            except Exception:
                pass
            self._json_response(200, {"ok": False, "error": err_msg})
        except Exception as exc:
            self._json_response(200, {"ok": False, "error": str(exc)})

    def autopilot_status_get(self):
        self._json_response(200, _get_pipeline_status_snapshot())

    def telemetry_session_autopilot_post(self, session_id):
        if autopilot is None:
            self._json_response(500, {"ok": False, "error": "autopilot module unavailable"})
            return
        try:
            length = int(self.headers.get("Content-Length", 0) or 0)
            req_body = json.loads(self.rfile.read(length).decode("utf-8")) if length > 0 else {}
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
            req_body = {}
        force = bool(req_body.get("force")) if isinstance(req_body, dict) else False
        rebuild_split = bool(req_body.get("rebuild_split")) if isinstance(req_body, dict) else False
        single_day = bool(req_body.get("single_day")) if isinstance(req_body, dict) else False
        target_weekday = str(req_body.get("target_weekday") or "").strip().lower() if isinstance(req_body, dict) else ""
        req_ui_lang = str(req_body.get("ui_lang") or "").strip() if isinstance(req_body, dict) else ""
        if req_ui_lang:
            ui_lang = "en" if req_ui_lang.lower().startswith("en") else "zh-HK"
        else:
            ui_lang = _read_coach_profile_lang()

        with AUTOPILOT_LOCK:
            cfg = self._read_autopilot_config()
        if not force and not cfg.get("enabled", True):
            self._json_response(200, {"ok": False, "skipped": True, "reason": "Auto-Pilot is disabled"})
            return

        sessions = self._group_sessions(self._load_telemetry_sets())
        sess = next((s for s in sessions if s["session_id"] == session_id), None)
        if not sess:
            self._json_response(404, {"ok": False, "error": "Telemetry session not found"})
            return

        with CLEAN_LOG_LOCK:
            existing_rows = self._read_clean_log()
            existing_entry = next((r for r in existing_rows if r.get("session_id") == session_id), None)
        if not force and existing_entry and existing_entry.get("auto_processed"):
            valid_sess_sets = [
                s for s in sess.get("sets", [])
                if max(int(s.get("max_rom_l") or 0), int(s.get("max_rom_r") or 0)) >= 20
            ]
            if len(valid_sess_sets) <= len(existing_entry.get("sets") or []):
                self._json_response(200, {"ok": True, "skipped": True, "reason": "Session already auto-processed"})
                return

        auth_cache = self._read_auth_cache()
        token = str(auth_cache.get("token") or "").strip()
        lang = str(auth_cache.get("languageId") or "en").strip()
        if not token:
            self._json_response(400, {"ok": False, "error": "No cached cloud login token (open web UI once while logged in)."})
            return

        _expire_stale_pipeline_if_needed()
        with PIPELINE_STATUS_LOCK:
            if PIPELINE_STATUS.get("running"):
                snap = dict(PIPELINE_STATUS)
                self._json_response(202, {"ok": True, "accepted": True, "already_running": True, "session_id": snap.get("session_id"), "status": _get_pipeline_status_snapshot()})
                return
            PIPELINE_STATUS.update({
                "running": True,
                "progress": 5,
                "step": "starting",
                "message": "Starting Auto-Pipeline background job..." if ui_lang == "en" else "正在啟動 Auto-Pipeline 背景任務...",
                "active_model": str(cfg.get("model") or ""),
                "error": None,
                "session_id": session_id,
                "saved_routines": [],
                "started_ts": time.monotonic(),
                "finished_ts": None,
            })

        threading.Thread(
            target=self._run_autopilot_worker,
            args=(session_id, sess, cfg, token, lang, rebuild_split, single_day, target_weekday, ui_lang),
            name=f"autopilot-worker-{session_id}",
            daemon=True,
        ).start()
        self._json_response(202, {"ok": True, "accepted": True, "session_id": session_id, "status": _get_pipeline_status_snapshot()})

    @classmethod
    def _run_autopilot_worker(cls, session_id, sess, cfg, token, lang, rebuild_split=False, single_day=False, target_weekday=None, ui_lang=None):
        active_ui_lang = ("en" if str(ui_lang).lower().startswith("en") else "zh-HK") if ui_lang else _read_coach_profile_lang()
        def _msg(en_txt, zh_txt):
            return en_txt if active_ui_lang == "en" else zh_txt

        def _fail(err_msg):
            failed_step = str(_get_pipeline_status_snapshot().get("step") or "unknown")
            _update_pipeline_status(
                running=False,
                step="failed",
                message=_msg(f"❌ Failed: {err_msg}", f"❌ 失敗：{err_msg}"),
                error=err_msg,
                finished_ts=time.monotonic(),
            )
            if not _read_coach_profile_notify_on_failure():
                return
            short_err = str(err_msg or "Unknown error").strip()[:220]
            if active_ui_lang == "en":
                fail_title = "[MyInnoX1] Auto-Pipeline Failed"
                fail_msg = f"Failed stage: {failed_step}\nReason: {short_err}"
            else:
                fail_title = "[MyInnoX1] Auto-Pipeline 失敗"
                fail_msg = f"失敗階段：{failed_step}\n錯誤原因：{short_err}"
            autopilot.send_webhook(cfg.get("webhookUrl", ""), {
                "title": fail_title,
                "message": fail_msg,
                "ui_lang": active_ui_lang,
                "event": "myinnox1_autopilot_failed",
                "session_id": session_id,
                "failed_step": failed_step,
                "error": short_err,
                "active_model": _get_pipeline_status_snapshot().get("active_model"),
                "timestamp": datetime.now().isoformat(timespec="seconds"),
            })

        # Step 1: 15% Sync cloud history
        _update_pipeline_status(
            progress=15,
            step="sync_history",
            message=_msg("Syncing latest cloud history and aligning timeline...", "正在從雲端同步最新 History 並鎖定訓練時間軸..."),
        )
        try:
            base_d = date.fromisoformat(sess["date"])
            start_q = quote(f"{(base_d - timedelta(days=1)).isoformat()} 00:00:00")
            end_q = quote(f"{(base_d + timedelta(days=1)).isoformat()} 23:59:59")
            listed = autopilot.upstream_api(f"/sport/record/list?page=1&size=50&startTime={start_q}&endTime={end_q}", token, lang)
            raw_data = listed.get("data") if isinstance(listed, dict) else listed
            rows = (raw_data.get("records") or raw_data.get("list") or []) if isinstance(raw_data, dict) else (raw_data if isinstance(raw_data, list) else [])
            workouts = []
            for r in rows:
                rid = r.get("sportRecordId") or r.get("recordId") if isinstance(r, dict) else None
                if not rid:
                    continue
                det = autopilot.upstream_api(f"/sport/record/detail?recordId={rid}", token, lang)
                if isinstance(det, dict) and isinstance(det.get("data"), dict):
                    workouts.append(det["data"])
        except Exception as exc:
            _fail(str(exc))
            return

        # Step 2: 35% Align telemetry & Drop-Set coalescing
        _update_pipeline_status(
            progress=35,
            step="align_telemetry",
            message=_msg("Aligning physical waveform telemetry (Net ROM / Rest-Pause / Drop-Set)...", "正在執行物理波形對齊（Net ROM / Rest-Pause / Drop-Set 合併）..."),
        )
        try:
            sess_date = str(sess.get("date") or date.today().isoformat())
            sess_start = str(sess.get("start_time") or "")
            sess_end = str(sess.get("end_time") or "")
            target_ts = cls._parse_local_epoch(f"{sess_date} {sess_start}".strip()) if sess_start else None
            cloud_sets, _, _ = cls._extract_cloud_sets_from_workouts(workouts, target_start_ts=target_ts)
            raw_sets = sess.get("sets") if isinstance(sess.get("sets"), list) else []
            aligned_sets, _ = cls._align_sequences(raw_sets, cloud_sets)
            cls._quarantine_and_purge_junk(aligned_sets)
            clean_sets = [
                {
                    "set_id": s.get("set_id"), "set_number": s.get("set_number"),
                    "start_time": s.get("start_time"), "end_time": s.get("end_time"),
                    "tut_sec": s.get("tut_sec"), "rest_since_prev_sec": s.get("rest_since_prev_sec"),
                    "reps": int(s.get("reps") or 0),
                    "max_rom_l": int(s.get("max_rom_l") or 0), "max_rom_r": int(s.get("max_rom_r") or 0),
                    "is_unilateral": bool(s.get("is_unilateral")), "active_side": s.get("active_side"),
                    "pause_count": int(s.get("pause_count") or 0),
                    "max_pause_sec": float(s.get("max_pause_sec") or 0.0),
                    "total_pause_sec": float(s.get("total_pause_sec") or 0.0),
                    "rom_dropoff_pct": float(s.get("rom_dropoff_pct") or 0.0),
                    "avg_vel": float(s.get("avg_vel") or 0.0), "peak_vel": int(s.get("peak_vel") or 0),
                    "velocity_loss_pct": s.get("velocity_loss_pct"),
                    "best_rep_mcv": int(s.get("best_rep_mcv") or s.get("best_mcv_mm_s") or 0),
                    "min_rep_mcv": int(s.get("min_rep_mcv") or 0),
                    "last_rep_mcv": int(s.get("last_rep_mcv") or s.get("last_mcv_mm_s") or 0),
                    "best_mcv_mm_s": int(s.get("best_rep_mcv") or s.get("best_mcv_mm_s") or 0),
                    "last_mcv_mm_s": int(s.get("last_rep_mcv") or s.get("last_mcv_mm_s") or 0),
                    "avg_concentric_sec": float(s.get("avg_concentric_sec") or 0.0),
                    "avg_eccentric_sec": float(s.get("avg_eccentric_sec") or 0.0),
                    "actionId": s.get("actionId"), "action_name": str(s.get("action_name") or "").strip(),
                    "weight_kg": round(float(s.get("weight_kg") or 0.0), 1),
                    "is_drop_set": bool(s.get("is_drop_set")), "drop_detail": s.get("drop_detail"), "weight_label": s.get("weight_label"),
                    "filtered_artifact_reps": int(s.get("filtered_artifact_reps") or 0),
                    "mode": int(s.get("mode") or 0), "mode_name": MODE_LABELS.get(int(s.get("mode") or 0), "Standard"),
                }
                for s in aligned_sets if not s.get("ignored") and s.get("action_name")
            ]
            if not clean_sets:
                _fail("No matched non-empty sets to approve.")
                return

            # Step 3: 50% Write clean_training_log.jsonl & load body composition
            _update_pipeline_status(
                progress=50,
                step="approve_log",
                message=_msg("Saving clean telemetry log and loading body composition...", "正在寫入 AI Coach 乾淨訓練庫並載入最新體組成數據..."),
            )
            record = {
                "session_id": session_id, "date": sess_date,
                "start_time": sess_start, "end_time": sess_end,
                "total_session_sec": sess.get("total_session_sec") or 0,
                "total_tut_sec": sess.get("total_tut_sec") or 0,
                "avg_rest_sec": sess.get("avg_rest_sec") or 0,
                "auto_processed": True,
                "approved_at": datetime.now().isoformat(timespec="seconds"), "sets": clean_sets,
            }
            with CLEAN_LOG_LOCK:
                all_clean = [r for r in cls._read_clean_log() if r.get("session_id") != session_id]
                all_clean.append(record)
                all_clean.sort(key=lambda r: (str(r.get("date", "")), str(r.get("start_time", ""))))
                cls._write_clean_log(all_clean)
            cls._backfill_vbt_on_clean_sessions(all_clean)
        except Exception as exc:
            _fail(f"Telemetry alignment failed: {exc}")
            return

        # Step 4: 65%-85% Call LLM with retry & fallback chain
        try:
            act_res = autopilot.upstream_api("/action/list", token, lang)
            actions = act_res.get("data") if isinstance(act_res, dict) and isinstance(act_res.get("data"), list) else []
            w_start = quote(f"{(date.today() - timedelta(days=90)).isoformat()} 00:00:00")
            w_end = quote(f"{(date.today() + timedelta(days=1)).isoformat()} 23:59:59")
            hist_list = autopilot.upstream_api(f"/sport/record/list?page=1&size=60&startTime={w_start}&endTime={w_end}", token, lang)
            h_raw = hist_list.get("data") if isinstance(hist_list, dict) else hist_list
            h_rows = (h_raw.get("records") or h_raw.get("list") or []) if isinstance(h_raw, dict) else (h_raw if isinstance(h_raw, list) else [])
            recent_workouts = []
            for r in h_rows[:30]:
                rid = r.get("sportRecordId") or r.get("recordId") if isinstance(r, dict) else None
                if rid:
                    det = autopilot.upstream_api(f"/sport/record/detail?recordId={rid}", token, lang)
                    if isinstance(det, dict) and isinstance(det.get("data"), dict):
                        recent_workouts.append(det["data"])
            settings = _read_ai_coach_settings()
            if COACH_PROFILE_PATH.is_file():
                try:
                    cp = json.loads(COACH_PROFILE_PATH.read_text(encoding="utf-8"))
                    if isinstance(cp, dict) and not settings.get("customNotes") and cp.get("remarks"):
                        settings["customNotes"] = str(cp["remarks"])[:500]
                except Exception:
                    pass
            body_snaps = _read_body_metrics()
            ui_lang = _read_coach_profile_lang()
            _sync_coach_profile(settings=settings, body_snaps=body_snaps, ui_lang=ui_lang)
            latest_ov = (body_snaps[-1].get("overall") or {}) if body_snaps else {}
            body_log_str = (
                f"{latest_ov.get('weightKg', '-')}kg / {latest_ov.get('bodyFatPct', '-')}%BF / {latest_ov.get('skeletalMuscleKg', '-')}kg SMM"
                if latest_ov else _msg("No body snapshot", "無體組成快照")
            )
            notes_len = len(str(settings.get("customNotes") or "").strip())
            # Fetch existing [AI] programs BEFORE assembling prompt so LLM calibrates existing skeleton
            existing_progs = (autopilot.upstream_api("/course/custom/list", token, lang) or {}).get("data") or []
            old_programs = []
            old_ids_to_delete = []
            for p in existing_progs:
                if isinstance(p, dict) and p.get("id") is not None and str(p.get("name") or "").startswith("[AI]"):
                    old_ids_to_delete.append(p["id"])
                    try:
                        p_det = autopilot.upstream_api(f"/course/custom/detail?id={p['id']}", token, lang)
                        if isinstance(p_det, dict) and isinstance(p_det.get("data"), dict):
                            old_programs.append(p_det["data"])
                        else:
                            old_programs.append(p)
                    except Exception:
                        old_programs.append(p)

            print(f"[Auto-Pipeline] Loaded profile: ui_lang={active_ui_lang}, body=[{body_log_str}], remarks_chars={notes_len}, goal={settings.get('trainingGoal')}, baseline_plans={len(old_programs)}")
            _update_pipeline_status(
                progress=55,
                step="approve_log",
                message=_msg(
                    f"Loaded body metrics ({body_log_str}), notes ({notes_len} chars), and {len(old_programs)} baseline plan(s); building Prompt...",
                    f"已載入體組成（{body_log_str}）、備註（{notes_len} 字元）與現有 {len(old_programs)} 份課表基準，正在組裝 Prompt...",
                ),
            )
            single_day_active = bool(single_day and old_programs)
            prompt = autopilot.build_headless_prompt(
                actions, settings, body_snaps, all_clean, recent_workouts,
                current_plans=old_programs, ui_lang=active_ui_lang, rebuild_split=rebuild_split,
                single_day=single_day_active, target_weekday=target_weekday,
            )

            def _on_llm_status(progress, step, message, active_model):
                _update_pipeline_status(progress=progress, step=step, message=message, active_model=active_model)

            llm_json, used_model, llm_err = autopilot.call_llm_for_routines(cfg, prompt, on_status=_on_llm_status, ui_lang=active_ui_lang)
            if llm_err or not llm_json:
                _fail(llm_err or "LLM returned empty")
                return

            # Step 5: 92% Validate & write cloud Plans
            _update_pipeline_status(
                progress=92,
                step="validating_plan",
                message=_msg("Validating JSON schema & actionIds and syncing cloud Plans...", "正在校驗 JSON 結構與 actionId 安全性，並寫入雲端 Plans..."),
                active_model=used_model,
            )
            baseline_weights = {}
            for p_base in autopilot.serialize_active_plans_baseline(old_programs):
                for st_base in (p_base.get("main") or []):
                    aid_b = st_base.get("actionId")
                    w_b = float(st_base.get("weightKg") or 0.0)
                    if isinstance(aid_b, int) and w_b > baseline_weights.get(aid_b, 0.0):
                        baseline_weights[aid_b] = w_b

            save_bodies, _, val_errors = autopilot.validate_and_hydrate_routines(
                llm_json,
                actions,
                expected_days=1 if single_day_active else int(settings.get("daysPerWeek", 5)),
                settings=settings,
                rom_map=autopilot.extract_action_rom_map(all_clean),
                baseline_weights=baseline_weights or None,
            )
            if val_errors:
                _fail("; ".join(val_errors))
                return
            # Safe Single-Day Merge: when updating 1 routine out of >1 existing [AI] plans, only replace the matching routine
            if (single_day_active or len(save_bodies) == 1) and len(old_programs) > 1:
                saved_lower = {str(b.get("name") or "").strip().lower() for b in save_bodies}
                matched_old = [
                    p for p in old_programs
                    if str(p.get("name") or "").strip().lower() in saved_lower
                ]
                if not matched_old and single_day_active:
                    chosen = autopilot.pick_single_day_plan(autopilot.serialize_active_plans_baseline(old_programs), target_weekday, cloud_workouts=recent_workouts)
                    if chosen:
                        cname = str(chosen.get("name") or "").strip().lower()
                        matched_old = [p for p in old_programs if str(p.get("name") or "").strip().lower() == cname]
                matched_ids = {p.get("id") for p in matched_old if p.get("id") is not None}
                old_ids_to_delete = [oid for oid in old_ids_to_delete if oid in matched_ids]
                old_programs = matched_old if matched_old else []
        except Exception as exc:
            _fail(str(exc))
            return

        try:
            # Step B: Create ALL new [AI] programs first and verify code == 200 (using pre-fetched old_ids_to_delete)
            saved_names = []
            for body in save_bodies:
                save_res = autopilot.upstream_api("/course/custom/save", token, lang, method="POST", payload=body)
                if not isinstance(save_res, dict) or save_res.get("code") != 200:
                    err_detail = save_res.get("msg") if isinstance(save_res, dict) else str(save_res)
                    raise RuntimeError(f"Cloud save failed for '{body['name']}': {err_detail}")
                saved_names.append(body["name"])

            # Step C: Verify new [AI] programs are actually present in GET /course/custom/list
            after_list = (autopilot.upstream_api("/course/custom/list", token, lang) or {}).get("data") or []
            new_ids_set = {
                p.get("id") for p in after_list
                if isinstance(p, dict) and p.get("id") is not None and p.get("id") not in set(old_ids_to_delete) and str(p.get("name") or "") in set(saved_names)
            }
            if len(new_ids_set) < len(saved_names):
                found_names = {str(p.get("name") or "") for p in after_list if isinstance(p, dict) and p.get("id") not in set(old_ids_to_delete)}
                missing = [n for n in saved_names if n not in found_names]
                if missing:
                    raise RuntimeError(f"Cloud verification failed: missing saved plans {missing}")

            # Step D: Atomic swap complete -> now safely delete old [AI] programs
            deleted = 0
            for old_id in old_ids_to_delete:
                autopilot.upstream_api(f"/course/custom/delete/{old_id}", token, lang, method="POST")
                deleted += 1
        except Exception as exc:
            _fail(str(exc))
            return

        coach_summary = str((llm_json or {}).get("coach_summary") or "").strip()[:240]
        diff_info = autopilot.compute_plan_diff_summary(
            old_programs, save_bodies, clean_sets=clean_sets, used_model=used_model, coach_summary=coach_summary, ui_lang=active_ui_lang
        )
        autopilot.notify_ha_plan_updated(
            cfg.get("webhookUrl", ""),
            source="autopilot",
            coach_summary=diff_info["coach_summary"],
            routine_count=len(saved_names),
            ui_lang=active_ui_lang,
            message=diff_info["message"],
            extra={
                "model": used_model,
                "changes": diff_info["changes"],
                "session_id": session_id,
                "active_model": used_model,
                "deleted_old": deleted,
                "saved_routines": saved_names,
            },
        )
        cls._save_autopilot_state({"last_processed_session_id": session_id, "last_processed_at": datetime.now().isoformat(timespec="seconds")})
        print(f"[Auto-Pipeline] Completed ({used_model}):\n{diff_info['message']}")
        _update_pipeline_status(
            running=False,
            progress=100,
            step="completed",
            active_model=used_model,
            saved_routines=saved_names,
            changes=diff_info["changes"],
            error=None,
            message=_msg(
                f"✅ Routines updated (Model: {used_model}) and notification sent!\n{diff_info['message']}",
                f"✅ 課表已成功更新（使用模型：{used_model}）並已推送通知！\n{diff_info['message']}",
            ),
            finished_ts=time.monotonic(),
        )

    @staticmethod
    def _read_autopilot_state():
        if not AUTOPILOT_STATE_PATH.is_file():
            return {}
        try:
            raw = json.loads(AUTOPILOT_STATE_PATH.read_text(encoding="utf-8"))
            return raw if isinstance(raw, dict) else {}
        except (OSError, json.JSONDecodeError):
            return {}

    @classmethod
    def _save_autopilot_state(cls, updates):
        with AUTOPILOT_LOCK:
            state = cls._read_autopilot_state()
            state.update(updates)
            AUTOPILOT_STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
            tmp = AUTOPILOT_STATE_PATH.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            os.replace(tmp, AUTOPILOT_STATE_PATH)

    @staticmethod
    def _is_adb_connected():
        try:
            proc = subprocess.run(["adb", "devices"], capture_output=True, text=True, timeout=5)
            if proc.returncode == 0:
                for line in proc.stdout.splitlines()[1:]:
                    parts = line.strip().split()
                    if len(parts) >= 2 and parts[1] == "device":
                        return True
                return False
        except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
            pass
        if collector is not None:
            try:
                return bool(collector.get_collector_status(TELEMETRY_DIR).get("adb_connected"))
            except Exception:
                pass
        return False

    @classmethod
    def _handle_poweroff_trigger(cls, delay_sec=15.0, trigger_source="adb_disconnect", force=False, sleep_fn=time.sleep):
        if delay_sec and delay_sec > 0:
            sleep_fn(delay_sec)
        if autopilot is None:
            return {"ok": False, "skipped": True, "reason": "autopilot module unavailable"}

        with AUTOPILOT_LOCK:
            cfg = cls._read_autopilot_config()
            state = cls._read_autopilot_state()
        if not force and not cfg.get("enabled", True):
            print(f"[Auto-Pipeline] {trigger_source}: Auto-Pilot is disabled, skipping.")
            return {"ok": True, "skipped": True, "reason": "Auto-Pilot is disabled"}

        auth_cache = cls._read_auth_cache()
        token = str(auth_cache.get("token") or "").strip()
        lang = str(auth_cache.get("languageId") or "en").strip()
        if not token:
            print(f"[Auto-Pipeline] {trigger_source}: No cached cloud login token, skipping.")
            return {"ok": False, "skipped": True, "reason": "No cached cloud login token"}

        with PIPELINE_STATUS_LOCK:
            if PIPELINE_STATUS.get("running"):
                print(f"[Auto-Pipeline] {trigger_source}: Pipeline already running, skipping.")
                return {"ok": True, "skipped": True, "reason": "Pipeline already running"}

        sessions = cls._group_sessions(cls._load_telemetry_sets())
        last_sid = state.get("last_processed_session_id")
        last_cloud_id = state.get("last_processed_cloud_id")

        with CLEAN_LOG_LOCK:
            clean_rows = cls._read_clean_log()
        clean_by_sid = {r.get("session_id"): r for r in clean_rows if isinstance(r, dict)}

        target_sess = None
        for sess in reversed(sessions):
            sid = sess.get("session_id")
            valid_sets = [
                s for s in sess.get("sets", [])
                if max(int(s.get("max_rom_l") or 0), int(s.get("max_rom_r") or 0)) >= 20
            ]
            if not valid_sets:
                continue
            existing_entry = clean_by_sid.get(sid)
            already_done = (sid == last_sid) or (existing_entry and existing_entry.get("auto_processed"))
            prev_count = len((existing_entry or {}).get("sets") or [])
            if sid == last_sid:
                prev_count = max(prev_count, int(state.get("last_processed_set_count") or 0))
            if not force and already_done and len(valid_sets) <= prev_count:
                break
            target_sess = sess
            break

        cloud_record_id = None
        if target_sess is None:
            today_d = date.today()
            start_q = quote(f"{(today_d - timedelta(days=1)).isoformat()} 00:00:00")
            end_q = quote(f"{today_d.isoformat()} 23:59:59")
            try:
                listed = autopilot.upstream_api(f"/sport/record/list?page=1&size=10&startTime={start_q}&endTime={end_q}", token, lang)
                raw_data = listed.get("data") if isinstance(listed, dict) else listed
                rows = (raw_data.get("records") or raw_data.get("list") or []) if isinstance(raw_data, dict) else (raw_data if isinstance(raw_data, list) else [])
                for r in rows:
                    if not isinstance(r, dict):
                        continue
                    rid = r.get("sportRecordId") or r.get("recordId")
                    if not rid:
                        continue
                    if not force and str(rid) == str(last_cloud_id):
                        break
                    det = autopilot.upstream_api(f"/sport/record/detail?recordId={rid}", token, lang)
                    det_data = det.get("data") if isinstance(det, dict) else None
                    if not isinstance(det_data, dict):
                        continue
                    ext_data = det_data.get("extData") or []
                    valid_steps = [
                        x for x in ext_data
                        if isinstance(x, dict) and float(x.get("weight") or 0) > 0 and int(x.get("count") or 0) > 0
                    ]
                    if valid_steps:
                        c_start_full = str(det_data.get("startTime") or "")
                        c_end_full = str(det_data.get("endTime") or "")
                        c_date = c_start_full[:10] if len(c_start_full) >= 10 else today_d.isoformat()
                        if not _valid_iso_date(c_date):
                            c_date = today_d.isoformat()
                        target_sess = {
                            "session_id": f"cloud_{rid}",
                            "date": c_date,
                            "start_time": c_start_full[11:19] if len(c_start_full) >= 19 else "",
                            "end_time": c_end_full[11:19] if len(c_end_full) >= 19 else "",
                            "total_session_sec": 0,
                            "total_tut_sec": 0,
                            "avg_rest_sec": 0,
                            "sets": [],
                        }
                        cloud_record_id = str(rid)
                        break
            except Exception as exc:
                print(f"[Auto-Pipeline] {trigger_source}: Cloud workout check failed: {exc}")

        if target_sess is None:
            msg = "ADB 斷開但無新有效訓練紀錄，跳過生成"
            print(f"[Auto-Pipeline] {trigger_source}: {msg}")
            return {"ok": True, "skipped": True, "reason": msg}

        target_sid = target_sess["session_id"]
        valid_target_count = sum(
            1 for s in target_sess.get("sets", [])
            if max(int(s.get("max_rom_l") or 0), int(s.get("max_rom_r") or 0)) >= 20
        )
        state_updates = {
            "last_processed_session_id": target_sid,
            "last_processed_set_count": valid_target_count,
            "last_trigger_source": trigger_source,
        }
        if cloud_record_id:
            state_updates["last_processed_cloud_id"] = cloud_record_id
        cls._save_autopilot_state(state_updates)

        ui_lang = _read_coach_profile_lang()
        _expire_stale_pipeline_if_needed()
        with PIPELINE_STATUS_LOCK:
            if PIPELINE_STATUS.get("running"):
                return {"ok": True, "skipped": True, "reason": "Pipeline already running"}
            PIPELINE_STATUS.update({
                "running": True,
                "progress": 5,
                "step": "starting",
                "message": (
                    f"Workout end detected ({trigger_source}), starting Auto-Pipeline..."
                    if ui_lang == "en"
                    else f"偵測到訓練結束 ({trigger_source})，正在啟動 Auto-Pipeline..."
                ),
                "active_model": str(cfg.get("model") or ""),
                "error": None,
                "session_id": target_sid,
                "saved_routines": [],
                "started_ts": time.monotonic(),
                "finished_ts": None,
            })

        print(f"[Auto-Pipeline] {trigger_source}: Valid new workout confirmed ({target_sid}); running Auto-Pipeline...")
        cls._run_autopilot_worker(target_sid, target_sess, cfg, token, lang)
        return {"ok": True, "triggered": True, "session_id": target_sid}

    @classmethod
    def _adb_poweroff_monitor_loop(cls, stop_event, poll_sec=12.0):
        last_adb_connected = cls._is_adb_connected()
        print(f"[ADB Monitor] Started (poll={poll_sec}s, initial_connected={last_adb_connected})")
        while not stop_event.wait(poll_sec):
            curr = cls._is_adb_connected()
            if last_adb_connected and not curr:
                print("[ADB Monitor] ADB disconnected (True -> False); scheduling power-off Auto-Pipeline check in 15s...")
                threading.Thread(
                    target=cls._handle_poweroff_trigger,
                    kwargs={"delay_sec": 15.0, "trigger_source": "adb_disconnect"},
                    name="adb-poweroff-trigger",
                    daemon=True,
                ).start()
            last_adb_connected = curr

    def autopilot_notify_plan_updated_post(self):
        try:
            length = int(self.headers.get("Content-Length", 0) or 0)
            payload = json.loads(self.rfile.read(length).decode("utf-8")) if length > 0 else {}
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
            self._json_response(400, {"ok": False, "error": "Invalid JSON"})
            return
        if not isinstance(payload, dict):
            self._json_response(400, {"ok": False, "error": "Expected JSON object"})
            return
        with AUTOPILOT_LOCK:
            cfg = self._read_autopilot_config()
        ui_lang = _read_coach_profile_lang()
        source = str(payload.get("source") or "manual_import").strip() or "manual_import"
        routine_count = int(payload.get("routine_count") or 0)
        coach_summary = str(payload.get("coach_summary") or "").strip()
        routines = payload.get("routines") if isinstance(payload.get("routines"), list) else []
        sent = False
        if autopilot is not None:
            sent = autopilot.notify_ha_plan_updated(
                cfg.get("webhookUrl", ""),
                source=source,
                coach_summary=coach_summary,
                routine_count=routine_count,
                ui_lang=ui_lang,
                extra={"routines": routines[:10]},
            )
        self._json_response(200, {"ok": True, "sent": sent})

    def autopilot_trigger_on_poweroff_post(self):
        if autopilot is None:
            self._json_response(500, {"ok": False, "error": "autopilot module unavailable"})
            return
        try:
            length = int(self.headers.get("Content-Length", 0) or 0)
            req_body = json.loads(self.rfile.read(length).decode("utf-8")) if length > 0 else {}
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
            req_body = {}
        if not isinstance(req_body, dict):
            req_body = {}
        delay_sec = float(req_body.get("delaySeconds", 15.0))
        force = bool(req_body.get("force", False))
        sync = bool(req_body.get("sync", False))
        if sync:
            res = self._handle_poweroff_trigger(delay_sec=delay_sec, trigger_source="poweroff_webhook", force=force)
            self._json_response(200, res)
            return
        threading.Thread(
            target=self._handle_poweroff_trigger,
            kwargs={"delay_sec": delay_sec, "trigger_source": "poweroff_webhook", "force": force},
            name="poweroff-webhook-trigger",
            daemon=True,
        ).start()
        self._json_response(202, {"ok": True, "accepted": True, "delaySeconds": delay_sec, "trigger": "poweroff_webhook"})

    def _relay(self, status, data, content_type):
        self.send_response(status)
        self.send_header("Content-Type", content_type or "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class ReuseThreadingHTTPServer(http.server.ThreadingHTTPServer):
    allow_reuse_address = True


if __name__ == "__main__":
    with AUTOPILOT_LOCK:
        Handler._read_autopilot_config()
    _sync_coach_profile()
    stop_event = threading.Event()
    enable_collector = os.environ.get("ENABLE_TELEMETRY_COLLECTOR", "1").strip().lower() not in {"0", "false", "no", "off"}
    if enable_collector and collector is not None:
        t = threading.Thread(
            target=collector.run_collector_background,
            kwargs={"export_dir": TELEMETRY_DIR, "stop_event": stop_event},
            name="telemetry-collector",
            daemon=True,
        )
        t.start()
        print(f"Telemetry collector daemon started (output: {TELEMETRY_DIR})")
    threading.Thread(
        target=Handler._adb_poweroff_monitor_loop,
        args=(stop_event, 12.0),
        name="adb-poweroff-monitor",
        daemon=True,
    ).start()
    server = ReuseThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print(f"Serving on http://0.0.0.0:{PORT}  (proxying /api/* to {UPSTREAM})")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop_event.set()
        server.server_close()
