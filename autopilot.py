#!/usr/bin/env python3
"""
Headless Auto-Pipeline for MyInnoX1:
1. Reads auth_cache.json, autopilot_config.json, body_metrics.json, ai_coach_settings.json, clean_training_log.jsonl.
2. Fetches action library & recent workout history from Innodigym cloud API.
3. Builds Prompt v4 (injecting verified telemetry micro-metrics & body composition).
4. Calls Gemini / OpenAI-compatible API with json_object response_format.
5. Strictly validates & hydrates myinnox1-routines v2 before replacing [AI] programs.
6. Optionally notifies a configured Webhook URL.

Uses Python 3 standard library only.
"""

from __future__ import annotations

import datetime as dt
import json
import re
import statistics
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote

UPSTREAM = "https://power.renhesports.com"

GOALS = {
    "fat_loss": "Fat Loss & Muscle Retention: 5 exercises per session (~45-50 min), high mechanical tension, Eccentric/Chains on heavy compounds, strict Double Progression.",
    "hypertrophy": "Hypertrophy & Size: accumulate 8-12 RM compound / 10-16 RM isolation volume, include isolation pump work, and give extra focus to side/rear delts and arms.",
    "strength": "Strength & Overload: use heavy 4-8 RM compound loads, 120-180s compound rest, avoid Drop Sets, and emphasize heavy Eccentric (mode 1) and Chains (mode 2).",
    "custom": "Custom Goal: follow the user's Custom notes as the primary objective.",
}

GOAL_STRATEGIES = {
    "fat_loss": {
        "rep_ranges": "**8-12 reps** compounds, **12-16 reps** isolations",
        "comp_lo": "8",
        "comp_hi": "12",
        "iso_lo": "12",
        "iso_hi": "16",
        "calibration": "Fat Loss & Muscle Retention: use straight sets by default; apply a Drop Set selectively only on stalled lifts or lagging muscle groups (never when recovery is compromised).",
    },
    "hypertrophy": {
        "rep_ranges": "**8-12 reps** compounds, **10-15 or 12-16 reps** isolations",
        "comp_lo": "8",
        "comp_hi": "12",
        "iso_lo": "10–12",
        "iso_hi": "15–16",
        "calibration": "Hypertrophy / Muscle Gain: higher total volume tolerated; use Drop Set finishers selectively on final sets of isolation/accessory lifts (unless recovery is compromised), alongside Ramp-Up steps on primary compounds.",
    },
    "strength": {
        "rep_ranges": "**4-6 or 5-8 reps** compounds, **8-12 reps** isolations",
        "comp_lo": "4–5",
        "comp_hi": "6–8",
        "iso_lo": "8",
        "iso_hi": "12",
        "calibration": "Strength: avoid Drop Sets so neural fatigue does not limit top-end load; use Ramp-Up steps on primary compounds and extend compound `restSeconds` to **120-180s**.",
    },
    "custom": {
        "rep_ranges": "Fat Loss (`8-12` / `12-16`), Hypertrophy (`8-12` / `10-15 or 12-16`), Strength (`4-6 or 5-8` / `8-12`, `120-180s` compound rest, avoid Drop Sets) per Custom Remarks",
        "comp_lo": "range lower bound (8, or 4–5 for Strength)",
        "comp_hi": "range upper bound (12, or 6–8 for Strength)",
        "iso_lo": "range lower bound (12, or 8 for Strength)",
        "iso_hi": "range upper bound (16, or 12 for Strength)",
        "calibration": "Custom: calibrate straight sets vs Drop Sets and rest intervals (`90-120s` hypertrophy/fat loss, `120-180s` strength) to match Custom Remarks and recovery state.",
    },
}

SPLITS = {
    "auto": "Auto / Best for Goal",
    "ppl_upper": "Push / Pull / Legs / Upper / Shoulders-Arms",
    "upper_lower": "Upper / Lower Split",
    "full_body": "Full Body Split",
}

TYPE_NAMES = {1: "stretch", 2: "warmup", 3: "strength"}
LOAD_NAMES = {0: "none", 1: "per_side", 2: "combined"}
MODE_NAMES = {0: "Standard", 1: "Eccentric", 2: "Chains", 3: "Speed"}
WEEKDAYS = {"mon", "tue", "wed", "thu", "fri", "sat", "sun"}
LEVELS = {"beginner", "intermediate", "advanced"}


def _http_json(
    url: str,
    method: str = "GET",
    headers: Optional[Dict[str, str]] = None,
    payload: Optional[Any] = None,
    timeout: float = 30.0,
) -> Any:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    if data is not None and "Content-Type" not in (headers or {}):
        req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def upstream_api(
    path: str,
    token: str,
    language_id: str = "en",
    method: str = "GET",
    payload: Optional[Any] = None,
) -> Any:
    sep = "&" if "?" in path else "?"
    full_path = f"/api{path}{sep}languageId={quote(language_id)}"
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }
    return _http_json(UPSTREAM + full_path, method=method, headers=headers, payload=payload, timeout=25.0)


def extract_json_text(text: str) -> Optional[Dict[str, Any]]:
    """Strip markdown ```json fences and parse balanced JSON object."""
    s = str(text or "").strip().lstrip("\ufeff")
    if not s:
        return None
    m = re.search(r"```(?:json)?\s*([\s\S]*?)```", s, re.IGNORECASE)
    if m:
        s = m.group(1).strip()
    try:
        obj = json.loads(s)
        if isinstance(obj, dict):
            return obj
    except json.JSONDecodeError:
        pass
    first = s.find("{")
    last = s.rfind("}")
    if first != -1 and last > first:
        try:
            obj = json.loads(s[first : last + 1])
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            pass
    return None


def compute_suggested_kgtl3(raw_peak_rom: int) -> Optional[int]:
    if raw_peak_rom <= 0:
        return None
    val = int(round((raw_peak_rom * 0.99) / 10.0) * 10)
    return max(200, min(800, val))


def extract_action_rom_map(clean_sessions: List[dict]) -> Dict[int, int]:
    """Return {actionId: suggested_kgTL3} from valid (TUT <= 120s, ROM <= 1000mm) latest clean telemetry."""
    latest_by_aid: Dict[int, Tuple[str, int]] = {}
    for sess in clean_sessions or []:
        if not isinstance(sess, dict) or not isinstance(sess.get("sets"), list):
            continue
        d_str = str(sess.get("date") or "")[:10]
        for s in sess["sets"]:
            if not isinstance(s, dict):
                continue
            aid = s.get("actionId")
            if not isinstance(aid, int) or aid <= 0:
                continue
            tut = float(s.get("tut_sec") if s.get("tut_sec") is not None else (s.get("duration_s") or 0.0))
            if tut > 120.0:
                continue
            rom = max(int(s.get("max_rom_l") or 0), int(s.get("max_rom_r") or 0))
            if rom < 200 or rom > 1000:
                continue
            prev = latest_by_aid.get(aid)
            if prev is None or d_str > prev[0] or (d_str == prev[0] and rom > prev[1]):
                latest_by_aid[aid] = (d_str, rom)
    out: Dict[int, int] = {}
    for aid, (_, peak) in latest_by_aid.items():
        tl3 = compute_suggested_kgtl3(peak)
        if tl3 is not None:
            out[aid] = tl3
    return out


def _default_target_mcv_range(action_name: str) -> str:
    n = (action_name or "").lower()
    if any(k in n for k in ("deadlift", "rdl", "romanian", "hinge", "good morning")):
        return "450–700 mm/s"
    if any(k in n for k in ("squat", "lunge", "split")):
        return "550–800 mm/s"
    if any(k in n for k in ("press", "pushup", "push-up", "dip")):
        return "400–650 mm/s"
    if any(k in n for k in ("row", "pulldown", "pull-down", "pullup", "pull-up", "chin")):
        return "550–850 mm/s"
    return "600–1000 mm/s"


def summarize_telemetry_for_prompt(clean_sessions: List[dict]) -> Dict[str, dict]:
    by_key: Dict[str, List[dict]] = {}
    for sess in clean_sessions:
        if not isinstance(sess, dict) or not isinstance(sess.get("sets"), list):
            continue
        d_str = str(sess.get("date") or "")[:10]
        for s in sess["sets"]:
            if not isinstance(s, dict) or (not s.get("actionId") and not s.get("action_name")):
                continue
            aid = s.get("actionId")
            name = str(s.get("action_name") or "").strip()
            mode = int(s.get("mode") or 0)
            key = f"{aid if aid else name.lower()}|{mode}"
            by_key.setdefault(key, []).append({**s, "date": d_str})

    out: Dict[str, dict] = {}
    for key, sets in by_key.items():
        sets = [
            x for x in sets
            if float(x.get("tut_sec") if x.get("tut_sec") is not None else (x.get("duration_s") or 0.0)) <= 120.0
        ]
        if not sets:
            continue
        sets.sort(key=lambda x: (str(x.get("date", "")), str(x.get("start_time", ""))))
        dates = sorted({str(x.get("date") or "") for x in sets if x.get("date")})
        for di, cur_date in enumerate(dates):
            raw_latest = [x for x in sets if x["date"] == cur_date]
            # Exclude failed heavy trial sets (<=5 reps followed by lighter set) and opening ramp-up warmups (<=70% max)
            non_failed = []
            for idx_s, x in enumerate(raw_latest):
                xw = float(x.get("weight_kg") or 0.0)
                xr = int(x.get("reps") or 0)
                if xr <= 5 and xw > 0 and any(float(y.get("weight_kg") or 0.0) < xw - 0.1 for y in raw_latest[idx_s + 1:]):
                    continue
                non_failed.append(x)
            if not non_failed:
                non_failed = raw_latest
            max_w_day = max((float(x.get("weight_kg") or 0.0) for x in non_failed), default=0.0)
            latest_sets = [
                x for idx_s, x in enumerate(non_failed)
                if not (
                    len(non_failed) > 1
                    and max_w_day > 0
                    and 0 < float(x.get("weight_kg") or 0.0) <= max_w_day * 0.70
                    and any(float(y.get("weight_kg") or 0.0) > float(x.get("weight_kg") or 0.0) for y in non_failed[idx_s + 1:])
                )
            ] or non_failed
            prev_sets = [x for x in sets if x["date"] < cur_date]

            last_s = latest_sets[-1]
            latest_w = round(float(last_s.get("weight_kg") or 0.0), 1)
            vels_latest = [float(x.get("avg_vel") or 0) for x in latest_sets if float(x.get("avg_vel") or 0) > 0]
            # Same-weight cross-day velocity comparison ONLY (prevents misleading cross-load comparisons)
            vels_prev = [
                float(x.get("avg_vel") or 0)
                for x in prev_sets
                if float(x.get("avg_vel") or 0) > 0
                and latest_w > 0
                and round(float(x.get("weight_kg") or 0.0), 1) == latest_w
            ]
            avg_vel_latest = sum(vels_latest) / len(vels_latest) if vels_latest else 0.0
            avg_vel_prev = sum(vels_prev) / len(vels_prev) if vels_prev else 0.0

            max_l = max((int(x.get("max_rom_l") or 0) for x in latest_sets if int(x.get("max_rom_l") or 0) <= 1000), default=0)
            max_r = max((int(x.get("max_rom_r") or 0) for x in latest_sets if int(x.get("max_rom_r") or 0) <= 1000), default=0)
            raw_peak_rom = max(max_l, max_r)
            if raw_peak_rom < 200:
                valid_hist_roms = [
                    max(int(x.get("max_rom_l") or 0), int(x.get("max_rom_r") or 0))
                    for x in sets
                    if x["date"] <= cur_date and 200 <= max(int(x.get("max_rom_l") or 0), int(x.get("max_rom_r") or 0)) <= 1000
                ]
                raw_peak_rom = valid_hist_roms[-1] if valid_hist_roms else 0
            suggested_tl3 = compute_suggested_kgtl3(raw_peak_rom) if raw_peak_rom >= 200 else None
            rests = [int(round(float(x["rest_since_prev_sec"]))) for x in latest_sets if x.get("rest_since_prev_sec") is not None]
            avg_rest = round(sum(rests) / len(rests)) if rests else None

            max_pause_count = max((int(x.get("pause_count") or 0) for x in latest_sets), default=0)
            max_pause_sec = max((float(x.get("max_pause_sec") or 0.0) for x in latest_sets), default=0.0)

            # VBT %VL, Best/Min MCV, Peak Vel (require >= 2 valid reps for VL%)
            vl_pct = None
            best_mcv = 0
            min_mcv = 0
            for x in reversed(latest_sets):
                b_val = int(x.get("best_rep_mcv") or x.get("best_mcv_mm_s") or 0)
                m_val = int(x.get("min_rep_mcv") or x.get("last_rep_mcv") or x.get("last_mcv_mm_s") or 0)
                if x.get("velocity_loss_pct") is not None and b_val > 0 and m_val > 0:
                    vl_pct = float(x["velocity_loss_pct"])
                    best_mcv = b_val
                    min_mcv = m_val
                    break
                if int(x.get("reps") or 0) >= 2 and isinstance(x.get("peaks"), list) and len(x["peaks"]) >= 2:
                    try:
                        import telemetry_engine as _te
                        vl_p, b_m, m_m, _ = _te.compute_vbt_from_peaks(x["peaks"])
                        if vl_p is not None and b_m > 0:
                            vl_pct, best_mcv, min_mcv = vl_p, b_m, m_m
                            break
                    except Exception:
                        pass

            peak_vel = max((int(x.get("peak_vel") or 0) for x in latest_sets), default=0)

            # Personalized Target MCV from same-weight + same-mode history, or conservative movement-type fallback
            same_w_bests = [
                int(x.get("best_rep_mcv") or x.get("best_mcv_mm_s") or 0)
                for x in sets
                if x["date"] <= cur_date
                and (latest_w <= 0 or round(float(x.get("weight_kg") or 0.0), 1) == latest_w)
                and int(x.get("best_rep_mcv") or x.get("best_mcv_mm_s") or 0) > 0
            ]
            if same_w_bests:
                hist_best = max(same_w_bests)
                target_txt = f"Target {int(round(hist_best * 0.75))}–{hist_best} mm/s"
            else:
                ex_name = str(last_s.get("action_name") or "").strip()
                target_txt = f"Target {_default_target_mcv_range(ex_name)}"

            # Actual Tempo (eccentric / concentric)
            eccs = [float(x.get("avg_eccentric_sec") or 0) for x in latest_sets if float(x.get("avg_eccentric_sec") or 0) > 0]
            cons = [float(x.get("avg_concentric_sec") or 0) for x in latest_sets if float(x.get("avg_concentric_sec") or 0) > 0]
            tempo_txt = f", Tempo {sum(eccs) / len(eccs):.1f}s↓/{sum(cons) / len(cons):.1f}s↑" if (eccs and cons) else ""

            # Per-set compact breakdown (only valid working sets)
            per_set_items: List[str] = []
            for s_idx, x in enumerate(latest_sets, 1):
                s_reps = int(x.get("reps") or 0)
                s_w = round(float(x.get("weight_kg") or 0.0), 1)
                s_w_str = f"{s_w:g}kg" if s_w > 0 else "--"
                s_vl = x.get("velocity_loss_pct")
                s_bm = int(x.get("best_rep_mcv") or x.get("best_mcv_mm_s") or 0)
                s_mm = int(x.get("min_rep_mcv") or x.get("last_rep_mcv") or x.get("last_mcv_mm_s") or 0)
                if (s_vl is None or s_bm <= 0 or s_mm <= 0) and s_reps >= 2 and isinstance(x.get("peaks"), list) and len(x["peaks"]) >= 2:
                    try:
                        import telemetry_engine as _te
                        s_vl, s_bm, s_mm, _ = _te.compute_vbt_from_peaks(x["peaks"])
                    except Exception:
                        pass
                s_ecc = float(x.get("avg_eccentric_sec") or 0.0)
                s_con = float(x.get("avg_concentric_sec") or 0.0)
                s_metrics: List[str] = []
                if s_vl is not None and s_bm > 0 and s_mm > 0:
                    s_metrics.append(f"VL {float(s_vl):.0f}%, MCV {s_bm}→{s_mm}")
                elif float(x.get("avg_vel") or 0) > 0:
                    s_metrics.append(f"Avg {round(float(x['avg_vel']))}")
                if s_ecc > 0 and s_con > 0:
                    s_metrics.append(f"{s_ecc:.1f}s↓/{s_con:.1f}s↑")
                s_art = int(x.get("filtered_artifact_reps") or 0)
                if s_art > 0:
                    s_metrics.append(f"filtered {s_art} artifact")
                s_detail = f" ({', '.join(s_metrics)})" if s_metrics else ""
                per_set_items.append(f"S{s_idx} {s_reps}x{s_w_str}{s_detail}")
            per_set_txt = f" | Sets: {' | '.join(per_set_items)}" if per_set_items else ""

            lr_notes: List[str] = []
            for x in latest_sets:
                l, r = int(x.get("max_rom_l") or 0), int(x.get("max_rom_r") or 0)
                if min(l, r) < 50:
                    continue
                is_uni = bool(x.get("is_unilateral") or (l >= 80 and r < 50) or (r >= 80 and l < 50))
                if is_uni:
                    continue
                m = max(l, r)
                if m > 0 and abs(l - r) / m > 0.10:
                    diff_pct = abs(l - r) / m * 100.0
                    lr_notes.append(f"(L/R diff {diff_pct:.1f}%)")
                    break

            rest_txt = f"{avg_rest}s" if avg_rest is not None else "--"
            vbt_parts: List[str] = []
            if vl_pct is not None and best_mcv > 0 and min_mcv > 0:
                peak_part = f", Peak {peak_vel} mm/s" if peak_vel > 0 else ""
                vbt_parts.append(f"VL {vl_pct:.1f}% (MCV {best_mcv}→{min_mcv} mm/s{peak_part})")
            elif avg_vel_latest > 0:
                vbt_parts.append(f"Avg Vel {round(avg_vel_latest)}mm/s")
            if avg_vel_prev > 0 and avg_vel_latest > 0 and latest_w > 0:
                vbt_parts.append(f"Avg Vel {round(avg_vel_latest)}mm/s (prev @{latest_w:g}kg: {round(avg_vel_prev)}mm/s)" if not vbt_parts or vbt_parts[0].startswith("VL") else f"prev @{latest_w:g}kg: {round(avg_vel_prev)}mm/s")
            vbt_parts.append(target_txt)
            vbt_txt = ", ".join(vbt_parts)

            pause_txt = f"Pauses {max_pause_count} (max {max_pause_sec:.1f}s)" if max_pause_count > 0 else "Pauses 0"
            rom_txt = f" [Actual Max ROM: {raw_peak_rom}mm -> set kgTL3: {suggested_tl3}]" if suggested_tl3 is not None else ""
            if suggested_tl3 is not None and key.endswith("|2") and suggested_tl3 < 500:
                eff_pct = int(round(raw_peak_rom / 500.0 * 100))
                rom_txt += f" [Chains ROM note: measured peak ROM {raw_peak_rom}mm (~{eff_pct}% of 500mm stroke); set kgTL3: {suggested_tl3}]"
            lr_txt = (" " + " ".join(lr_notes)) if lr_notes else ""
            summary = f"Telemetry ({cur_date}): ROM {max_l}/{max_r}mm{lr_txt}, {vbt_txt}{tempo_txt}, Rest {rest_txt}, {pause_txt}{per_set_txt}{rom_txt}"
            entry = {"date": cur_date, "summary": summary, "actual_max_rom": raw_peak_rom, "suggested_tl3": suggested_tl3}
            out[f"{key}|{cur_date}"] = entry
            if di == len(dates) - 1:
                out[key] = entry
    return out


def _wants_exclude_alternating(settings: Optional[dict]) -> bool:
    """Return True if user remarks express dislike/avoidance of Alternating movements."""
    if not isinstance(settings, dict):
        return False
    notes = str(settings.get("customNotes") or settings.get("remarks") or "").lower()
    if not notes:
        return False
    cues = (
        "not prefer alternating",
        "no alternating",
        "avoid alternating",
        "dislike alternating",
        "don't like alternating",
        "dont like alternating",
        "exclude alternating",
        "without alternating",
        "不喜歡 alternating",
        "不要 alternating",
        "排除 alternating",
        "不喜歡交替",
        "不要交替",
        "避免交替",
    )
    return any(c in notes for c in cues)


def _wants_exclude_hip_thrust(settings: Optional[dict]) -> bool:
    """Return True if user remarks express avoidance of Hip Thrust movements."""
    if not isinstance(settings, dict):
        return False
    notes = str(settings.get("customNotes") or settings.get("remarks") or "").lower()
    if not notes:
        return False
    return any(cue in notes for cue in ("hip thrust", "no hip", "avoid hip", "臀推"))


def _find_bilateral_substitute(alt_name: str, action_map: Dict[int, dict]) -> Optional[dict]:
    """Find a bilateral counterpart in action_map (e.g. Seated Alternating Leg Extension -> Seated Leg Extension)."""
    stripped = re.sub(r"\balternating\b", "", alt_name, flags=re.IGNORECASE)
    target = re.sub(r"\s+", " ", stripped).strip().lower()
    if not target:
        return None
    for act in action_map.values():
        cand = re.sub(r"\s+", " ", str(act.get("name") or "")).strip().lower()
        if cand == target and "alternating" not in cand:
            return act
    return None


def serialize_active_plans_baseline(programs: List[dict]) -> List[dict]:
    """Convert cloud [AI] program details into compact myinnox1-routines baseline JSON."""
    baseline: List[dict] = []

    def _compact_steps(raw_list: Any) -> List[dict]:
        out: List[dict] = []
        if not isinstance(raw_list, list):
            return out
        for st in raw_list:
            if not isinstance(st, dict):
                continue
            aid = st.get("actionId") if st.get("actionId") is not None else st.get("actionLibraryId")
            if aid is None:
                continue
            ct = int(st.get("countType") or 1)
            val = int(st.get("count") if st.get("count") is not None else (st.get("seconds") if ct == 2 else st.get("reps") or 10))
            raw_sw = float(st.get("sideWeight") or 0)
            w_kg = round(raw_sw / 10.0, 1) if raw_sw > 0 else round(float(st.get("weightKg") or 0.0), 1)
            sets = int(st.get("sets") if st.get("sets") is not None else (st.get("groupNum") or 3))
            rest_s = int(st.get("restTime") if st.get("restTime") is not None else (st.get("restSeconds") or st.get("rest") or 60))
            item = {
                "actionId": aid,
                "name": str(st.get("actionName") or st.get("name") or f"Action {aid}").strip(),
                "sets": sets,
                "restSeconds": rest_s,
                "weightKg": w_kg,
                "mode": int(st.get("mode") or 0),
            }
            if ct == 2:
                item["seconds"] = val
            else:
                item["reps"] = val
            out.append(item)
        return out

    for p in programs or []:
        if not isinstance(p, dict):
            continue
        name = str(p.get("name") or "").strip()
        if not name:
            continue
        warm = _compact_steps(p.get("warmUpStepList") or p.get("warmUp"))
        main = _compact_steps(p.get("mainStepList") or p.get("main"))
        cool = _compact_steps(p.get("relaxStepList") or p.get("cooldown"))
        if not main and isinstance(p.get("courseStepList"), list):
            warm = _compact_steps([s for s in p["courseStepList"] if isinstance(s, dict) and int(s.get("stage") or 0) == 1])
            main = _compact_steps([s for s in p["courseStepList"] if isinstance(s, dict) and int(s.get("stage") or 2) == 2])
            cool = _compact_steps([s for s in p["courseStepList"] if isinstance(s, dict) and int(s.get("stage") or 0) == 3])
        if not main:
            continue
        baseline.append({
            "name": name,
            "description": str(p.get("description") or "")[:160],
            "warmUp": warm,
            "main": main,
            "cooldown": cool,
        })
    return baseline


def _pos_float_bc(v: Any) -> Optional[float]:
    if v is None or isinstance(v, bool) or v == "":
        return None
    try:
        n = float(v)
        return n if (n == n and n > 0 and n != float("inf")) else None
    except (TypeError, ValueError):
        return None


def format_body_composition_status(body_snapshots: List[dict]) -> Tuple[str, str]:
    """Build (body_top_line, body_section_text) matching AIKitCore.bodyCompositionStatus()."""
    rows = sorted(
        [s for s in (body_snapshots or []) if isinstance(s, dict) and isinstance(s.get("date"), str) and len(s["date"]) == 10],
        key=lambda s: s["date"],
    )
    if not rows:
        return "Body Composition: No snapshot recorded.", ""

    latest = rows[-1]
    latest_dt = dt.date.fromisoformat(latest["date"])
    prior_week = [s for s in rows[:-1] if (latest_dt - dt.date.fromisoformat(s["date"])).days >= 7]
    previous = prior_week[-1] if prior_week else (rows[-2] if len(rows) > 1 else None)

    ov = latest.get("overall") or {}
    prev_ov = (previous.get("overall") or {}) if previous else {}
    overall_defs = (
        ("Weight", "weightKg", "kg", 2, True),
        ("Body Fat", "bodyFatPct", "%", 1, False),
        ("Skeletal Muscle", "skeletalMuscleKg", "kg", 2, True),
    )
    overall_parts = []
    overall_plain = []
    for label, key, unit, digits, unit_space in overall_defs:
        val = _pos_float_bc(ov.get(key))
        if val is None:
            continue
        val_txt = f"{val:.{digits}f}{'%' if unit == '%' else f' {unit}'}"
        raw_val = ov.get(key)
        overall_plain.append(f"{label} {raw_val}{'%' if unit == '%' else f' {unit}'}")
        p_val = _pos_float_bc(prev_ov.get(key))
        if p_val is not None:
            d = val - p_val
            d_txt = f"{'+' if d >= 0 else ''}{d:.{digits}f}{' ' + unit if unit != '%' and unit_space else unit}"
            overall_parts.append(f"{label} {val_txt} ({d_txt})")
        else:
            overall_parts.append(f"{label} {val_txt}")

    lines = ["## Body Composition Status"]
    if overall_parts:
        lines.append(f"Overall ({latest['date']}): " + " | ".join(overall_parts))

    circ = latest.get("circumferences") or {}
    prev_circ = (previous.get("circumferences") or {}) if previous else {}
    circ_parts = []
    for label, key in (
        ("Waist", "waistCm"),
        ("Chest", "chestCm"),
        ("Left Arm", "armLeftCm"),
        ("Right Arm", "armRightCm"),
        ("Left Thigh", "thighLeftCm"),
        ("Right Thigh", "thighRightCm"),
    ):
        val = _pos_float_bc(circ.get(key))
        if val is None:
            continue
        p_val = _pos_float_bc(prev_circ.get(key))
        if p_val is not None:
            d = val - p_val
            circ_parts.append(f"{label} {val:.1f} cm ({'+' if d >= 0 else ''}{d:.1f} cm)")
        else:
            circ_parts.append(f"{label} {val:.1f} cm")
    if circ_parts:
        lines.append(f"Circumferences ({latest['date']}): " + ", ".join(circ_parts))

    segs = latest.get("segments") or {}
    prev_segs = (previous.get("segments") or {}) if previous else {}
    seg_lines = []
    for key, name in (
        ("rightArm", "Right Arm"),
        ("leftArm", "Left Arm"),
        ("trunk", "Trunk"),
        ("rightLeg", "Right Leg"),
        ("leftLeg", "Left Leg"),
    ):
        s = segs.get(key) or {}
        ps = prev_segs.get(key) or {}
        parts = []
        for field, label in (("muscleKg", "Muscle"), ("fatKg", "Fat")):
            val = _pos_float_bc(s.get(field))
            if val is None:
                continue
            p_val = _pos_float_bc(ps.get(field))
            if p_val is not None:
                d = val - p_val
                parts.append(f"{label} {val:.2f}kg ({'+' if d >= 0 else ''}{d:.2f}kg)")
            else:
                parts.append(f"{label} {val:.2f}kg")
        if parts:
            seg_lines.append(f"{name} " + " / ".join(parts))
    if seg_lines:
        lines.append("Segments: " + "; ".join(seg_lines))

    for rk, lk, label in (("rightArm", "leftArm", "Arm"), ("rightLeg", "leftLeg", "Leg")):
        rm = _pos_float_bc((segs.get(rk) or {}).get("muscleKg"))
        lm = _pos_float_bc((segs.get(lk) or {}).get("muscleKg"))
        if rm is not None and lm is not None:
            diff = round(abs(lm - rm), 2)
            pct = 0.0 if (rm + lm) == 0 else diff / ((rm + lm) / 2.0) * 100.0
            if diff >= 0.3 or pct >= 5.0:
                lagging = "Left" if lm < rm else "Right"
                lines.append(f"[ASYMMETRY ALERT: {lagging} {label} lags by {diff:.2f}kg ({pct:.1f}%) - include unilateral isolation work]")

    tr = segs.get("trunk") or {}
    tr_m = _pos_float_bc(tr.get("muscleKg"))
    tr_f = _pos_float_bc(tr.get("fatKg"))
    limb_ratios = []
    for k in ("rightArm", "leftArm", "rightLeg", "leftLeg"):
        s = segs.get(k) or {}
        lm = _pos_float_bc(s.get("muscleKg"))
        lf = _pos_float_bc(s.get("fatKg"))
        if lm is not None and lf is not None and (lm + lf) > 0:
            limb_ratios.append(lf / (lm + lf))
    if tr_m is not None and tr_f is not None and (tr_m + tr_f) > 0 and len(limb_ratios) >= 2:
        tr_ratio = tr_f / (tr_m + tr_f)
        avg_limb = sum(limb_ratios) / len(limb_ratios)
        if tr_ratio > avg_limb:
            lines.append(f"[TRUNK FAT PRIORITY] Trunk fat is {tr_ratio * 100:.1f}% of trunk segment mass, above the {avg_limb * 100:.1f}% average for measured limbs.")

    for lk, rk, label, threshold in (("armLeftCm", "armRightCm", "Arm circumference", 1.0), ("thighLeftCm", "thighRightCm", "Thigh circumference", 1.5)):
        lv = _pos_float_bc(circ.get(lk))
        rv = _pos_float_bc(circ.get(rk))
        if lv is not None and rv is not None and abs(lv - rv) >= threshold:
            weaker = "Left" if lv < rv else "Right"
            lines.append(f"{weaker} {label} is {abs(lv - rv):.1f} cm smaller ({lv:.1f} vs {rv:.1f} cm).")

    top_line = f"Body Composition ({latest['date']}): " + " | ".join(overall_plain) if overall_plain else f"Body Composition ({latest['date']}): Recorded"
    section = ("\n\n" + "\n".join(lines)) if len(lines) > 1 else ""
    return top_line, section


def normalize_ui_lang(ui_lang: Optional[str]) -> str:
    s = str(ui_lang or "").strip().lower()
    if s in ("zh", "zh-hk", "zh-tw", "zh-hant"):
        return "zh-HK"
    if s.startswith("en"):
        return "en"
    return "en" if s else "zh-HK"


MAX_WARMUP_ACTIONS = 8
MAX_STRETCH_ACTIONS = 8
RECENT_HISTORY_DAYS = 45
EXCLUDED_ACTION_IDS = {509, 646, 575, 602}
EXCLUDED_STRENGTH_PATTERNS = ("alternating", "hip thrust", "lying fly", "lying rope crunch")
EXCLUDED_BODYWEIGHT_PREFIXES = ("mat ", "double loop", "single loop")


def _filter_library_for_prompt(
    actions: List[dict],
    settings: dict,
    current_plans: Optional[List[dict]] = None,
) -> List[dict]:
    include_custom = settings.get("includeCustomActions", True)
    exclude_alt = _wants_exclude_alternating(settings)
    exclude_hip = _wants_exclude_hip_thrust(settings)

    baseline_ids = set()
    for p in (current_plans or []):
        if not isinstance(p, dict):
            continue
        for k in ("warmUpStepList", "mainStepList", "coolDownStepList", "warmUp", "main", "cooldown"):
            for st in (p.get(k) or []):
                if isinstance(st, dict):
                    aid = st.get("actionLibraryId") or st.get("actionId")
                    if isinstance(aid, int):
                        baseline_ids.add(aid)

    strength_list: List[dict] = []
    warmup_list: List[dict] = []
    stretch_list: List[dict] = []

    for a in sorted((x for x in actions if isinstance(x, dict) and isinstance(x.get("id"), int)), key=lambda x: x["id"]):
        if not include_custom and a.get("custom"):
            continue
        name = str(a.get("name") or "").strip()
        nlow = name.lower()
        atype = TYPE_NAMES.get(a.get("actionType"), "strength")
        side_num = a.get("sideNum", 0)

        if atype == "warmup":
            warmup_list.append(a)
        elif atype == "stretch":
            stretch_list.append(a)
        else:
            # Strength: keep only loaded cable actions; exclude bodyweight/mat/loop & banned moves
            if a["id"] in EXCLUDED_ACTION_IDS or side_num == 0:
                continue
            if any(nlow.startswith(pref) for pref in EXCLUDED_BODYWEIGHT_PREFIXES):
                continue
            if any(pat in nlow for pat in EXCLUDED_STRENGTH_PATTERNS):
                continue
            if exclude_hip and "hip thrust" in nlow:
                continue
            if exclude_alt and "alternating" in nlow:
                continue
            strength_list.append(a)

    def _cap_support(items: List[dict], limit: int) -> List[dict]:
        if len(items) <= limit:
            return items
        pinned = [a for a in items if a["id"] in baseline_ids]
        others = [a for a in items if a["id"] not in baseline_ids and not a.get("custom")]
        if len(pinned) + len(others) < limit:
            others.extend(a for a in items if a["id"] not in baseline_ids and a.get("custom"))
        kept = (pinned + others)[:limit]
        kept.sort(key=lambda x: x["id"])
        return kept

    combined = _cap_support(warmup_list, MAX_WARMUP_ACTIONS) + _cap_support(stretch_list, MAX_STRETCH_ACTIONS) + strength_list
    combined.sort(key=lambda x: x["id"])
    return combined


def _filter_failed_trial_sets(sets: List[Tuple[float, int]]) -> List[Tuple[float, int]]:
    """Drop 1-5 rep heavy trial sets that are followed by a noticeably lighter set in the same session."""
    if len(sets) <= 1:
        return list(sets)
    kept: List[Tuple[float, int]] = []
    for i, (w, r) in enumerate(sets):
        if r <= 5 and any(w2 < w - 0.1 for (w2, _r2) in sets[i + 1:]):
            continue
        kept.append((w, r))
    return kept if kept else list(sets)


def compute_effective_load_baseline(
    ordered_sessions: List[Tuple[str, List[Tuple[float, int]]]],
) -> Tuple[Tuple[float, int], float]:
    """Return (valid_peak_set, latest_working_baseline_kg) excluding failed <=5-rep trial sets."""
    cleaned_sessions = [_filter_failed_trial_sets(ss) for _, ss in ordered_sessions if ss]
    effective_sets = [(w, r) for ss in cleaned_sessions for (w, r) in ss if r >= 6]
    if not effective_sets:
        effective_sets = [s for ss in cleaned_sessions for s in ss]
    if not effective_sets:
        effective_sets = [s for _, ss in ordered_sessions for s in ss]
    peak = max(effective_sets, key=lambda s: (s[0], s[1]))

    latest_cleaned = cleaned_sessions[-1] if cleaned_sessions else []
    latest_eff = [(w, r) for (w, r) in latest_cleaned if r >= 6] or latest_cleaned
    weights = [w for w, _ in latest_eff]
    if not weights:
        baseline_kg = peak[0]
    elif len(weights) == 1:
        baseline_kg = weights[0]
    elif len(weights) == 2:
        baseline_kg = weights[-1]
    else:
        baseline_kg = round(float(statistics.median(weights)), 1)
    return peak, round(float(baseline_kg), 1)


WEEKDAY_ORDER = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
_WEEKDAY_FULL = {
    "mon": "monday", "tue": "tuesday", "wed": "wednesday",
    "thu": "thursday", "fri": "friday", "sat": "saturday", "sun": "sunday",
}


def detect_last_completed_day(
    baseline_plans: List[dict],
    cloud_workouts: List[dict],
) -> Optional[dict]:
    """Match the latest workout date's actionIds against baseline_plans to find the last completed routine."""
    if not baseline_plans or not cloud_workouts:
        return None
    dated_aids: Dict[str, set] = {}
    for w in cloud_workouts:
        if not isinstance(w, dict):
            continue
        d_str = str(w.get("startTime") or w.get("createTime") or "")[:10]
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", d_str):
            continue
        for item in (w.get("extData") or []):
            if isinstance(item, dict) and isinstance(item.get("actionId"), int) and item["actionId"] > 1:
                dated_aids.setdefault(d_str, set()).add(item["actionId"])
    if not dated_aids:
        return None
    last_date = max(dated_aids.keys())
    last_aids = dated_aids[last_date]
    best_idx = 0
    best_overlap = -1
    for idx, bp in enumerate(baseline_plans):
        plan_aids = {
            int(st["actionId"])
            for st in (bp.get("main") or [])
            if isinstance(st, dict) and isinstance(st.get("actionId"), int)
        }
        overlap = len(last_aids & plan_aids)
        if overlap > best_overlap:
            best_overlap = overlap
            best_idx = idx
    if best_overlap <= 0:
        return None
    return {
        "matched_index": best_idx,
        "matched_plan": baseline_plans[best_idx],
        "last_date": last_date,
        "overlap": best_overlap,
    }


def pick_single_day_plan(
    baseline_plans: List[dict],
    target_weekday: Optional[str] = None,
    cloud_workouts: Optional[List[dict]] = None,
) -> Optional[dict]:
    if not baseline_plans:
        return None
    raw_sel = str(target_weekday or "").strip()
    sel_low = raw_sel.lower()
    if sel_low.startswith("plan:"):
        try:
            idx = int(sel_low.split(":", 1)[1])
            if 0 <= idx < len(baseline_plans):
                return baseline_plans[idx]
        except ValueError:
            pass
    if sel_low in ("", "last_completed", "same_day", "next_day"):
        det = detect_last_completed_day(baseline_plans, cloud_workouts or [])
        if det is not None:
            idx = int(det["matched_index"])
            if sel_low == "next_day":
                idx = (idx + 1) % len(baseline_plans)
            return baseline_plans[idx]
        if sel_low in ("last_completed", "same_day", "next_day"):
            sel_low = dt.date.today().strftime("%a").lower()[:3]

    wd = sel_low[:3]
    if wd not in WEEKDAY_ORDER:
        wd = dt.date.today().strftime("%a").lower()[:3]
    wd_idx = WEEKDAY_ORDER.index(wd)
    full_name = _WEEKDAY_FULL.get(wd, wd)
    for bp in baseline_plans:
        nlow = str(bp.get("name") or "").lower()
        if re.search(rf"\b({wd}|{full_name})\b", nlow) or re.search(rf"\bday\s*{wd_idx + 1}\b", nlow):
            return bp
    return baseline_plans[wd_idx % len(baseline_plans)]


def build_headless_prompt(
    actions: List[dict],
    settings: dict,
    body_snapshots: List[dict],
    clean_sessions: List[dict],
    cloud_workouts: List[dict],
    current_plans: Optional[List[dict]] = None,
    ui_lang: str = "zh-HK",
    rebuild_split: bool = False,
    single_day: bool = False,
    target_weekday: Optional[str] = None,
) -> str:
    filtered = _filter_library_for_prompt(actions, settings, current_plans=current_plans)
    exclude_alt = _wants_exclude_alternating(settings)
    lib_ids = {a["id"] for a in filtered}

    lib_lines = ["id | name | type | level | parts | load | measure"]
    for a in filtered:
        aid = a["id"]
        name = re.sub(r"\s*[|\r\n]+\s*", " ", str(a.get("name") or "")).strip()
        atype = TYPE_NAMES.get(a.get("actionType"), "strength")
        lvl = ["beginner", "intermediate", "advanced"][min(2, max(0, (int(a.get("level") or 1) - 1)))]
        parts = ",".join(str(p.get("name") or p) if isinstance(p, dict) else str(p) for p in (a.get("bodyParts") or []))
        load = LOAD_NAMES.get(a.get("sideNum", 0), "none")
        measure = "seconds" if a.get("countType") == 2 else "reps"
        lib_lines.append(f"{aid} | {name} | {atype} | {lvl} | {parts} | {load} | {measure}")

    # Summarize history + telemetry (whitelist + recent 45-day modes)
    tel_map = summarize_telemetry_for_prompt(clean_sessions)
    hist_groups: Dict[Tuple[int, int], Dict[str, List[Tuple[float, int]]]] = {}
    name_by_id: Dict[int, str] = {a["id"]: str(a.get("name") or "").strip() for a in filtered}
    side_by_id: Dict[int, str] = {a["id"]: LOAD_NAMES.get(a.get("sideNum", 0), "unknown") for a in filtered}
    all_dates: List[str] = []

    for w in cloud_workouts:
        d_str = str(w.get("startTime") or w.get("createTime") or "")[:10]
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", d_str):
            continue
        all_dates.append(d_str)
        for item in (w.get("extData") or []):
            if not isinstance(item, dict):
                continue
            aid = item.get("actionId")
            reps = int(item.get("count") or 0)
            raw_w = float(item.get("weight") or 0)
            load_kg = round(raw_w / 10.0, 1)
            if not isinstance(aid, int) or aid <= 1 or aid not in lib_ids or reps <= 0 or load_kg <= 0:
                continue
            if side_by_id.get(aid) == "none":
                continue
            raw_m = item.get("powerMode") if item.get("powerMode") is not None else item.get("mode")
            mode = int(raw_m) if raw_m is not None and str(raw_m).isdigit() and 0 <= int(raw_m) <= 3 else 0
            hist_groups.setdefault((aid, mode), {}).setdefault(d_str, []).append((load_kg, reps))

    cutoff_str: Optional[str] = None
    if all_dates:
        try:
            ref_d = dt.date.fromisoformat(max(all_dates))
            cutoff_str = (ref_d - dt.timedelta(days=RECENT_HISTORY_DAYS)).isoformat()
        except ValueError:
            cutoff_str = None

    recent_modes_by_aid: Dict[int, set] = {}
    latest_mode_by_aid: Dict[int, Tuple[str, int]] = {}
    for (aid, mode), sess_map in hist_groups.items():
        if not sess_map:
            continue
        m_latest = max(sess_map.keys())
        if cutoff_str and m_latest >= cutoff_str:
            recent_modes_by_aid.setdefault(aid, set()).add(mode)
        prev = latest_mode_by_aid.get(aid)
        if prev is None or m_latest > prev[0]:
            latest_mode_by_aid[aid] = (m_latest, mode)

    baseline_plans = serialize_active_plans_baseline(current_plans or [])
    single_day_active = bool(single_day and baseline_plans)
    raw_target = str(target_weekday or "").strip() or "last_completed"
    target_wd = raw_target.lower()[:3]
    if target_wd not in WEEKDAY_ORDER:
        target_wd = dt.date.today().strftime("%a").lower()[:3]
    if single_day_active:
        chosen_plan = pick_single_day_plan(baseline_plans, raw_target, cloud_workouts=cloud_workouts)
        effective_baseline_plans = [chosen_plan] if chosen_plan else []
        target_action_ids = {
            int(st["actionId"])
            for st in ((chosen_plan or {}).get("main") or [])
            if isinstance(st.get("actionId"), int)
        }
        # If chosen_plan's name mentions a weekday, prefer that weekday for schedule output
        for _wd in WEEKDAY_ORDER:
            if re.search(rf"\b({_wd}|{_WEEKDAY_FULL[_wd]})\b", str((chosen_plan or {}).get("name") or "").lower()):
                target_wd = _wd
                break
    else:
        effective_baseline_plans = baseline_plans
        target_action_ids = set()
    progress_only = single_day_active or ((not rebuild_split) and bool(baseline_plans))
    prescribed_by_aid_mode: Dict[Tuple[int, int], float] = {}
    prescribed_by_aid: Dict[int, float] = {}
    prescribed_step_by_aid_mode: Dict[Tuple[int, int], dict] = {}
    prescribed_step_by_aid: Dict[int, dict] = {}
    for bp in effective_baseline_plans:
        for st in (bp.get("main") or []):
            try:
                s_aid = int(st.get("actionId"))
                s_mode = int(st.get("mode") or 0)
                s_w = float(st.get("weightKg") or 0.0)
                s_sets = int(st.get("sets") or 3)
                s_reps = int(st.get("reps") or st.get("seconds") or 0)
            except (TypeError, ValueError):
                continue
            if s_w > 0:
                if s_w >= prescribed_by_aid_mode.get((s_aid, s_mode), 0.0):
                    prescribed_by_aid_mode[(s_aid, s_mode)] = s_w
                    prescribed_step_by_aid_mode[(s_aid, s_mode)] = {"sets": s_sets, "reps": s_reps, "weightKg": s_w}
                if s_w >= prescribed_by_aid.get(s_aid, 0.0):
                    prescribed_by_aid[s_aid] = s_w
                    prescribed_step_by_aid[s_aid] = {"sets": s_sets, "reps": s_reps, "weightKg": s_w}

    hist_lines: List[str] = []
    for (aid, mode), sess_map in sorted(hist_groups.items()):
        if single_day_active and aid not in target_action_ids:
            continue
        ordered = sorted(sess_map.items(), key=lambda kv: kv[0])
        if not ordered:
            continue
        if aid in recent_modes_by_aid:
            if mode not in recent_modes_by_aid[aid]:
                continue
        elif aid in latest_mode_by_aid and mode != latest_mode_by_aid[aid][1]:
            continue
        peak, working_baseline_kg = compute_effective_load_baseline(ordered)
        latest_date, latest_sets = ordered[-1]
        sets_str = ", ".join(f"{r}x{w}kg" for w, r in latest_sets)
        mode_name = MODE_NAMES.get(mode, "Standard")
        aname = name_by_id.get(aid, f"Action {aid}")
        tel = tel_map.get(f"{aid}|{mode}|{latest_date}") or tel_map.get(f"{aname.lower()}|{mode}|{latest_date}")
        tel_note = ""
        if tel and tel.get("date") == latest_date:
            tel_note = f" | {tel['summary']}"
            if side_by_id.get(aid) == "per_side":
                tel_note = re.sub(r"\s*\(L/R diff [^)]+\)", "", tel_note)
        prescribed_kg = prescribed_by_aid_mode.get((aid, mode))
        if prescribed_kg is None:
            prescribed_kg = prescribed_by_aid.get(aid)
        prescribed_step = prescribed_step_by_aid_mode.get((aid, mode)) or prescribed_step_by_aid.get(aid)
        prescribed_note = ""
        if prescribed_step and prescribed_step.get("reps", 0) > 0:
            prescribed_note = f" [Prescribed Default: {prescribed_step['sets']}x{prescribed_step['reps']} @ {prescribed_step['weightKg']:g}kg]"
        lowered_note = ""
        if prescribed_kg is not None and prescribed_kg > 0 and working_baseline_kg < prescribed_kg - 0.1:
            lowered_note = f" [USER LOWERED LOAD: prescribed {prescribed_kg:.1f}kg -> actual {working_baseline_kg:.1f}kg]"
        hist_lines.append(
            f"{aid} | {aname} | {side_by_id.get(aid, 'unknown')} | {mode_name} | "
            f"Peak: {peak[0]}kg x {peak[1]} | Working Baseline: {working_baseline_kg}kg | "
            f"Latest ({latest_date}): {sets_str}{tel_note}{prescribed_note}{lowered_note}"
        )

    goal = settings.get("trainingGoal", "hypertrophy")
    gs = GOAL_STRATEGIES.get(goal, GOAL_STRATEGIES["hypertrophy"])
    days = int(settings.get("daysPerWeek", 5))
    split = settings.get("splitPreference", "auto")
    notes = str(settings.get("customNotes") or settings.get("remarks") or "").strip() or "None provided."

    body_top_line, body_txt = format_body_composition_status(body_snapshots)

    alt_rule = "\n- STRICTLY FORBIDDEN: Do NOT select any 'Alternating' movements." if exclude_alt else ""

    if effective_baseline_plans:
        baseline_json = json.dumps(effective_baseline_plans, ensure_ascii=False, separators=(",", ":"))
        baseline_section = (
            "\n\n## Current Active Routines (Baseline)\n"
            "Preserve routine names, schedule, warmUp/cooldown, and main actionId sequences & order UNCHANGED:\n"
            f"{baseline_json}"
        )
        if single_day_active:
            target_rname = str(effective_baseline_plans[0].get("name") or "[AI] Routine")
            incremental_rule = (
                f"\n- SINGLE-DAY / TODAY ONLY MODE ({target_wd.upper()}, HIGHEST PRIORITY): Output ONLY 1 routine in \"routines\" "
                f"(array length MUST be 1, named \"{target_rname}\") and 1 matching entry in \"schedule\" for \"{target_wd}\". "
                "Keep ALL warmUp/cooldown and main actionIds & order UNCHANGED. Focus 100% on calibrating `sets`, `reps`/`seconds`, "
                "`weightKg`, `restSeconds`, Chains `kgTL3`, `description`, and `coach_summary` from 3-tier VBT telemetry and Body Composition Status."
            )
        elif progress_only:
            incremental_rule = (
                "\n- PROGRESS-ONLY MODE / INCREMENTAL PROGRESSION (HIGHEST PRIORITY): Keep ALL existing routine names, weekday schedule, warmUp/cooldown, "
                "and main actionId sequences & order from 'Current Active Routines (Baseline)' UNCHANGED. Do NOT substitute, add, or remove exercises. "
                "Focus 100% on calibrating `sets`, `reps`/`seconds`, `weightKg`, `restSeconds`, Chains `kgTL3`, `description`, and `coach_summary` "
                "from 3-tier VBT telemetry and Body Composition Status."
            )
        else:
            incremental_rule = (
                "\n- INCREMENTAL PROGRESSION (HIGHEST PRIORITY): Keep exact routine names, split, and main actionId sequence from "
                "'Current Active Routines'. Calibrate weightKg, sets, reps/seconds, and restSeconds from objective telemetry "
                "(ROM Drop-off %, Avg Vel, Intra-Set Pauses, Actual Rest) and Body Composition Status."
            )
    else:
        baseline_section = ""
        incremental_rule = ""

    if single_day_active:
        routines_count_rule = f"- Create ONLY 1 routine in \"routines\" (for `{target_wd}`, exact name \"{effective_baseline_plans[0].get('name')}\"), plus 1 entry in \"schedule\" for `{target_wd}`."
        action_id_rule = "- Keep ONLY the exact `actionId`s from 'Current Active Routines (Baseline)'; do NOT introduce new actionIds or swap exercises."
        library_section = ""
    elif progress_only:
        routines_count_rule = f"- Create {days} distinct routines in \"routines\" (unique names <= 60 chars, prefixed with \"[AI] \"), plus \"schedule\" mapping weekdays (mon..sun)."
        action_id_rule = "- Keep ONLY the exact `actionId`s from 'Current Active Routines (Baseline)'; do NOT introduce new actionIds or swap exercises."
        library_section = ""
    else:
        routines_count_rule = f"- Create {days} distinct routines in \"routines\" (unique names <= 60 chars, prefixed with \"[AI] \"), plus \"schedule\" mapping weekdays (mon..sun)."
        action_id_rule = "- Use ONLY valid actionId integers from Library; respect \"measure\" (`reps` 1-100 or `seconds` 5-600)."
        library_section = f"\n\n## Library\n{chr(10).join(lib_lines)}"

    lang_norm = normalize_ui_lang(ui_lang)
    if lang_norm == "en":
        coach_lang_desc = (
            "1-2 concise English sentences (~15-35 words) highlighting which lift progressed (+reps/+kg) from low VL% "
            "or was held/reduced due to fast eccentric, ROM drop, or late-set fatigue (quality over blind loading)"
        )
        coach_example = "Bench press stayed crisp (VL 18%), +1.5kg; pulldown eccentric rushed (<1.5s), holding 35kg for control."
        routine_lang_rule = "English"
    else:
        coach_lang_desc = (
            "50-80 Hong Kong Traditional Chinese chars highlighting which lift progressed (+reps/+kg) from low VL% "
            "or was held/reduced due to fast eccentric (<1.5s), ROM drop, or late-set fatigue (quality over blind loading)"
        )
        coach_example = "臥推VL僅18%餘力足，加磅1.5kg；下拉末組收繩過快兼掉速，維持35kg鞏固離心控制。"
        routine_lang_rule = "zh-HK Traditional Chinese"

    return f"""# MyInnoX1 routine builder

## Role
Strength coach for Innodigym / MyInnoX1 digital cable machine. Reply with ONLY ONE valid JSON object (`format: "myinnox1-routines"`, `version: 2`).

## Constraints & Goal
- Custom Remarks: {notes}
- {body_top_line}
- Goal: {GOALS.get(goal, GOALS['hypertrophy'])} ({days} days/week, {SPLITS.get(split, SPLITS['auto'])}){alt_rule}{incremental_rule}

## Coaching & Double Progression (Autonomous)
{routines_count_rule}
{action_id_rule}
- `mode`: 0 (Standard), 1 (Eccentric), 2 (Chains), 3 (Speed). Omit `modeParam` on mode 0/1/3. For mode 2 (Chains), check `[Actual Max ROM: ...mm -> set kgTL3: ...]` and set `"modeParam": {{"kgTL1": <round(weightKg*8.5)>, "kgTL2": <round(weightKg*11.5)>, "kgTL3": <suggested_kgTL3_200_to_800>}}` (default 500 only if no ROM recorded; if `[Chains ROM note]` shows <500mm, lower `kgTL3` without blindly raising `weightKg`).
- Goal-Driven Multi-Step Calibration: {gs['calibration']}
- Autonomous VBT & STRICT Double Progression (Reps First: {gs['rep_ranges']}; prioritize `Latest` clean working-set weight / `Working Baseline` over historical `Peak`; ideal eccentric target `2-3s↓`):
  - **Default `reps` Baseline Lock:** Use each exercise's current prescribed `reps` in `## Current Active Routines (Baseline)` (also shown as `[Prescribed Default: ...]` in History) as the **default `reps` baseline** when calibrating. Add `+1~2 reps` from that prescribed `reps` when completed easily, or hold that prescribed `reps` when fatigued — do NOT jump back to a fixed range lower bound unless advancing `weightKg` in `Stage 2`.
  - Evaluate **Per-Set Breakdown (`Sets: S1 ...`)**, **Actual Tempo (`s↓/s↑`)**, **`VL%`**, **ROM Drop-off %**, **Intra-Set Pauses**, and **Actual Rest** together using 3-tier VBT Auto-Throttle & Auto-Brake:
  - **1. Too Easy / RIR 3-4+ (`VL < 20-25%`, stable ROM, no long pauses, eccentric `>= 1.5-2.0s↓`):** Clear spare capacity. In `Stage 1`, aggressively add `+2 reps`; once ALL working sets hit the upper bound (`{gs['comp_hi']}` compound / `{gs['iso_hi']}` isolation), advance directly to `Stage 2` weight increase (+1.5-2.5 kg upper, +2.5-4 kg lower, rounded to 0.5 kg steps) and reset reps to `{gs['comp_lo']}` / `{gs['iso_lo']}`.
  - **2. Optimal Stimulus / RIR 1-2 (`VL 25-40%`, natural concentric slowdown on last 2-3 reps, stable ROM, final-set eccentric `>= 1.5s↓`):** Ideal mechanical tension zone; hold current cadence and progress steadily via `Stage 1 -> Stage 2` (requiring ALL working sets at upper bound AND final-set avg eccentric `>= 1.5s↓` to advance weight).
  - **3. Excess Fatigue / Cheating (`VL > 45%`, `ROM Drop-off > 15%`, or rushed eccentric `< 1.5s↓`):** Even if reps are met, load is excessive or momentum-driven. **NEVER increase weight**; either **hold `weightKg` to consolidate** (extend `restSeconds` to 90-120s, or 120-180s for Strength) OR **proactively reduce `weightKg` by `-1.5 ~ 2.5 kg`** to restore full ROM and controlled `2-3s↓` eccentric (top lockout pause MUST be `<= 1`s), and note this in `description`.
  - **Mandatory Load Reduction / User-Lowered Load Rule:** If `[USER LOWERED LOAD: prescribed X -> actual Y]` appears, or if the latest working sets failed to reach the target rep-range lower bound (compound `< {gs['comp_lo']} reps`, isolation `< {gs['iso_lo']} reps`), you MUST lower `weightKg` down to the actual lighter weight completed (or `-1~2 kg` further for clean form and eccentric control) and restart Double Progression from that lighter load. NEVER jump back up to the overly heavy prescribed weight.
- Include a concise routine `description` (<= 300 chars, in the user's UI language: {routine_lang_rule}) listing recommended **Tempo** (`ecc-bottom-con-top`, e.g. `3-1-X-0`; top lockout pause MUST be `<= 1`s to prevent >1.5s auto-unload) and **Target Velocity** (e.g. `>500 mm/s`) for main lifts, plus a safety reminder (keep wireless dial within reach). Do NOT add `seconds` to `reps` exercises.

## User Performance History
{chr(10).join(hist_lines) if hist_lines else "No loaded strength history found."}{body_txt}{baseline_section}{library_section}

## Output JSON Schema
Include "coach_summary" ({coach_lang_desc}) and non-empty "main" (5-6 exercises per routine):
{{
  "format": "myinnox1-routines",
  "version": 2,
  "coach_summary": "{coach_example}",
  "routines": [
    {{
      "name": "[AI] Day 1 - Upper Push",
      "warmUp": [{{"actionId": 1, "sets": 1, "seconds": 30, "restSeconds": 10, "weightKg": 5.0, "mode": 0}}],
      "main": [{{"actionId": 2, "sets": 3, "reps": 10, "restSeconds": 90, "weightKg": 20.0, "mode": 0}}],
      "cooldown": [{{"actionId": 3, "sets": 1, "seconds": 30, "restSeconds": 0, "weightKg": 5.0, "mode": 0}}]
    }}
  ],
  "schedule": [{{"weekday": "mon", "routine": "[AI] Day 1 - Upper Push"}}]
}}
"""


def normalize_routines_schema(data: Any) -> dict:
    """Normalize synonymous/case-variant stage keys and tolerate bare routine arrays."""
    if isinstance(data, list):
        data = {"format": "myinnox1-routines", "version": 2, "coach_summary": "", "routines": data}
    if not isinstance(data, dict):
        return data
    if "coach_summary" not in data or data.get("coach_summary") is None:
        data["coach_summary"] = ""
    routines = data.get("routines")
    if not isinstance(routines, list):
        return data
    main_aliases = (
        "main", "Main", "MAIN", "exercises", "Exercises", "steps", "Steps",
        "mainWorkout", "main_workout", "workouts", "mainSets", "main_sets",
    )
    warm_aliases = ("warmUp", "warmup", "WarmUp", "warm_up", "Warmup")
    cool_aliases = ("cooldown", "coolDown", "CoolDown", "cool_down", "Cooldown")
    for r in routines:
        if not isinstance(r, dict):
            continue
        if not isinstance(r.get("main"), list) or not r["main"]:
            for k in main_aliases:
                val = r.get(k)
                if isinstance(val, list) and val:
                    r["main"] = val
                    break
        if not isinstance(r.get("warmUp"), list) or not r["warmUp"]:
            for k in warm_aliases:
                val = r.get(k)
                if isinstance(val, list) and val:
                    r["warmUp"] = val
                    break
        if not isinstance(r.get("cooldown"), list) or not r["cooldown"]:
            for k in cool_aliases:
                val = r.get(k)
                if isinstance(val, list) and val:
                    r["cooldown"] = val
                    break
    return data


def _has_empty_main_routine(data: dict) -> bool:
    if not isinstance(data, dict):
        return True
    routines = data.get("routines")
    if not isinstance(routines, list) or not routines:
        return True
    for r in routines:
        if not isinstance(r, dict):
            return True
        m = r.get("main")
        if not isinstance(m, list) or len(m) == 0:
            return True
    return False


def validate_and_hydrate_routines(
    data: dict,
    actions: List[dict],
    expected_days: Optional[int] = None,
    settings: Optional[dict] = None,
    rom_map: Optional[Dict[int, int]] = None,
    baseline_weights: Optional[Dict[int, float]] = None,
) -> Tuple[List[dict], List[dict], List[str]]:
    """
    Strictly validate myinnox1-routines v1/v2 against the action library and hydrate steps into /course/custom/save bodies.
    Returns (save_bodies, schedule, errors).
    """
    data = normalize_routines_schema(data)
    errors: List[str] = []
    exclude_alt = _wants_exclude_alternating(settings)
    exclude_hip = _wants_exclude_hip_thrust(settings)
    if not isinstance(data, dict) or data.get("format") != "myinnox1-routines":
        return [], [], ["Response JSON must have format == 'myinnox1-routines'."]
    routines = data.get("routines")
    if not isinstance(routines, list) or not (1 <= len(routines) <= 7):
        return [], [], ["'routines' must be a list of 1 to 7 routines."]
    if expected_days and len(routines) != expected_days:
        errors.append(f"Expected {expected_days} routines, got {len(routines)}.")

    action_map: Dict[int, dict] = {a["id"]: a for a in actions if isinstance(a, dict) and isinstance(a.get("id"), int)}
    seen_names = set()
    save_bodies: List[dict] = []

    for r_idx, r in enumerate(routines):
        if not isinstance(r, dict):
            errors.append(f"Routine #{r_idx + 1} must be an object.")
            continue
        raw_name = str(r.get("name") or "").strip()
        if not raw_name:
            errors.append(f"Routine #{r_idx + 1} is missing 'name'.")
            continue
        name = raw_name if raw_name.startswith("[AI]") else f"[AI] {raw_name}"
        name = name[:60]
        if name.lower() in seen_names:
            errors.append(f"Duplicate routine name: {name}")
            continue
        seen_names.add(name.lower())

        main_list = r.get("main")
        if not isinstance(main_list, list) or not main_list:
            errors.append(f"Routine '{name}' must have at least 1 step in 'main'.")
            continue

        def hydrate_list(steps_in: Any, stage: int) -> List[dict]:
            out: List[dict] = []
            if not isinstance(steps_in, list):
                return out
            for s_idx, st in enumerate(steps_in):
                if not isinstance(st, dict):
                    errors.append(f"{name} stage {stage} step {s_idx + 1}: must be an object.")
                    continue
                aid = st.get("actionId")
                if not isinstance(aid, int) or aid not in action_map:
                    errors.append(f"{name} stage {stage} step {s_idx + 1}: unknown actionId {aid}.")
                    continue
                act = action_map[aid]
                if exclude_hip and "hip thrust" in str(act.get("name") or "").lower():
                    errors.append(f"{name} stage {stage} step {s_idx + 1}: '{act.get('name')}' violates user constraint (no Hip Thrust).")
                    continue
                if exclude_alt and "alternating" in str(act.get("name") or "").lower():
                    sub = _find_bilateral_substitute(str(act.get("name") or ""), action_map)
                    if sub is not None:
                        if aid == 675 and isinstance(st.get("reps"), int) and st["reps"] >= 16:
                            st = {**st, "reps": max(8, st["reps"] // 2)}
                        aid = sub["id"]
                        act = sub
                    else:
                        errors.append(f"{name} stage {stage} step {s_idx + 1}: '{act.get('name')}' violates user constraint (no Alternating).")
                        continue
                sets = st.get("sets")
                if not isinstance(sets, int) or not (1 <= sets <= 10):
                    errors.append(f"{name} stage {stage} step {s_idx + 1}: sets must be 1..10.")
                    continue
                is_sec = act.get("countType") == 2
                if is_sec:
                    val = st.get("seconds")
                    if not isinstance(val, int) or not (5 <= val <= 600):
                        errors.append(f"{name} stage {stage} step {s_idx + 1}: seconds 5..600 required.")
                        continue
                else:
                    val = st.get("reps")
                    if not isinstance(val, int) or not (1 <= val <= 100):
                        errors.append(f"{name} stage {stage} step {s_idx + 1}: reps 1..100 required.")
                        continue
                rest = st.get("restSeconds", 30)
                if not isinstance(rest, int) or not (0 <= rest <= 300):
                    rest = 30
                w_kg = st.get("weightKg", 10.0)
                try:
                    w_kg_f = round(float(w_kg if w_kg is not None else 10.0), 1)
                except (TypeError, ValueError):
                    errors.append(f"{name} stage {stage} step {s_idx + 1}: invalid weightKg.")
                    continue
                if not (0.0 <= w_kg_f <= 300.0):
                    errors.append(f"{name} stage {stage} step {s_idx + 1}: weightKg out of range 0..300.")
                    continue
                if baseline_weights and aid in baseline_weights:
                    base_w = float(baseline_weights[aid] or 0.0)
                    if base_w >= 5.0:
                        max_delta = max(10.0, base_w * 0.35)
                        w_kg_f = max(max(0.0, round(base_w - max_delta, 1)), min(w_kg_f, round(base_w + max_delta, 1)))
                side_weight = int(round(w_kg_f * 10))
                mode = st.get("mode", 0)
                if not isinstance(mode, int) or mode not in (0, 1, 2, 3):
                    mode = 0
                raw_mp = st.get("modeParam")
                parsed_mp: Optional[dict] = None
                if isinstance(raw_mp, dict):
                    parsed_mp = dict(raw_mp)
                elif isinstance(raw_mp, str) and raw_mp.strip():
                    try:
                        tmp_mp = json.loads(raw_mp.strip())
                        if isinstance(tmp_mp, dict):
                            parsed_mp = tmp_mp
                    except Exception:
                        parsed_mp = None

                if mode == 2:
                    tl3_fallback = (rom_map or {}).get(aid, 500)
                    mp_obj = dict(parsed_mp) if isinstance(parsed_mp, dict) else {}
                    if not mp_obj.get("kgTL1") or int(mp_obj.get("kgTL1", 0)) <= 0:
                        mp_obj["kgTL1"] = int(round(side_weight * 0.85))
                    if not mp_obj.get("kgTL2") or int(mp_obj.get("kgTL2", 0)) <= 0:
                        mp_obj["kgTL2"] = int(round(side_weight * 1.15))
                    raw_tl3 = mp_obj.get("kgTL3")
                    try:
                        tl3_val = int(round(float(raw_tl3))) if raw_tl3 is not None else tl3_fallback
                    except (TypeError, ValueError):
                        tl3_val = tl3_fallback
                    if tl3_val <= 0 or (tl3_val == 500 and aid in (rom_map or {}) and rom_map[aid] < 480):
                        tl3_val = tl3_fallback
                    mp_obj["kgTL3"] = max(200, min(800, tl3_val))
                    mp_str = json.dumps(mp_obj)
                elif parsed_mp is not None and len(parsed_mp) > 0:
                    mp_str = json.dumps(parsed_mp)
                elif isinstance(raw_mp, str) and raw_mp.strip():
                    mp_str = raw_mp.strip()
                elif mode == 1:
                    mp_str = json.dumps({"kgLX1": int(round(side_weight * 1.2)), "kgLX2": side_weight})
                elif mode == 3:
                    mp_str = json.dumps({"kgSD1": 500})
                else:
                    mp_str = "{}"

                out.append({
                    "sort": len(out) + 1,
                    "actionLibraryId": aid,
                    "actionName": act.get("name") or f"Action {aid}",
                    "actionNo": act.get("actionNo"),
                    "actionType": act.get("actionType"),
                    "picUrl": act.get("picUrl"),
                    "videoUrl": act.get("videoUrl"),
                    "stage": stage,
                    "count": val,
                    "consume": act.get("consume"),
                    "sideNum": act.get("sideNum", 0),
                    "countType": 2 if is_sec else 1,
                    "sideWeight": side_weight,
                    "muscleGroups": act.get("muscleGroups"),
                    "muscleParts": act.get("muscleParts"),
                    "trainingPoint": act.get("trainingPoint"),
                    "reqParts": act.get("reqParts"),
                    "restTime": rest,
                    "groupNum": sets,
                    "mode": mode,
                    "modeParam": mp_str,
                    "breathTip": act.get("breathTip"),
                    "custom": bool(act.get("custom")),
                    "duration": 12,
                })
            return out

        warm = hydrate_list(r.get("warmUp"), 1)
        main = hydrate_list(main_list, 2)
        cool = hydrate_list(r.get("cooldown"), 3)
        if not main:
            continue

        lvl_map = {"beginner": 1, "intermediate": 2, "advanced": 3}
        default_cover = "https://power.renhesports.com/filestore/power/course/COVER_RACK_1_4.jpg"
        save_bodies.append({
            "name": name,
            "description": str(r.get("description") or "")[:300],
            "level": lvl_map.get(str(r.get("level") or "intermediate").lower(), 2),
            "courseType": 1,
            "smallImg": default_cover,
            "detailsImg": default_cover,
            "deviceCategory": 7,
            "sportType": 2,
            "muscleParts": "1",
            "tags": None,
            "custom": None,
            "heartRateMin": 0,
            "heartRateMax": 0,
            "actionNum": None,
            "deviceTypeList": ["35"],
            "partsList": ["1"],
            "warmUpStepList": warm,
            "mainStepList": main,
            "relaxStepList": cool,
            "duration": sum(int(st.get("duration") or 12) for st in main),
            "capacity": sum(int(st.get("consume") or 0) * 10 for st in main),
        })

    if errors:
        return [], [], errors

    sched_out: List[dict] = []
    for item in (data.get("schedule") or []):
        if isinstance(item, dict) and item.get("weekday") in WEEKDAYS:
            rn = str(item.get("routine") or "").strip()
            full_rn = rn if rn.startswith("[AI]") else f"[AI] {rn}"
            if full_rn.lower() in seen_names:
                sched_out.append({"weekday": item["weekday"], "routine": full_rn})

    return save_bodies, sched_out, []


GEMINI_FALLBACK_MODELS = ("gemini-2.5-pro", "gemini-2.5-flash", "gemini-4-helium")
MAX_LLM_REQUESTS_PER_PIPELINE = 5


def _normalize_chat_completions_url(raw_url: str) -> str:
    u = str(raw_url or "").strip().rstrip("/")
    if not u:
        return ""
    if u.endswith("/chat/completions"):
        return u
    if u.endswith("/v1") or u.endswith("/v1beta/openai"):
        return f"{u}/chat/completions"
    return f"{u}/v1/chat/completions"


def _extract_http_error_message(exc: urllib.error.HTTPError) -> str:
    err_msg = str(exc)
    try:
        err_body = exc.read().decode("utf-8", errors="replace")
        err_json = json.loads(err_body)
        if isinstance(err_json, list) and err_json:
            err_json = err_json[0]
        if isinstance(err_json, dict):
            err_obj = err_json.get("error")
            if isinstance(err_obj, dict) and err_obj.get("message"):
                return str(err_obj["message"])
            if err_json.get("message"):
                return str(err_json["message"])
    except Exception:
        pass
    return err_msg


def _is_transient_llm_error(status_code: Optional[int], err_msg: str) -> bool:
    if status_code in (429, 500, 502, 503, 504):
        return True
    low = (err_msg or "").lower()
    return any(tok in low for tok in ("503", "429", "high demand", "rate limit", "overloaded", "unavailable", "timed out", "timeout"))


def _msg(ui_lang: str, en_text: str, zh_text: str) -> str:
    return en_text if str(ui_lang or "").strip().lower().startswith("en") else zh_text


def call_llm_for_routines(
    config: dict,
    prompt: str,
    on_status: Optional[Any] = None,
    sleep_fn: Any = time.sleep,
    max_requests: int = MAX_LLM_REQUESTS_PER_PIPELINE,
    ui_lang: str = "zh-HK",
) -> Tuple[Optional[dict], str, str]:
    is_en = str(ui_lang or "").strip().lower().startswith("en")
    endpoint = str(config.get("endpoint") or "").strip()
    model = str(config.get("model") or "").strip()
    api_key = str(config.get("apiKey") or "").strip()
    if not endpoint or not model:
        return None, model, "Auto-Pilot endpoint or model is not configured."

    def _notify(progress: int, message: str, active_model: str) -> None:
        if callable(on_status):
            try:
                on_status(progress=progress, step="calling_llm", message=message, active_model=active_model)
            except Exception:
                pass

    # Direct local Ollama mode (e.g. model="local:qwen3:14b" or custom :11434 endpoint)
    if model.lower().startswith("local:"):
        direct_local_model = model.split(":", 1)[1].strip() or str(config.get("localFallbackModel") or "").strip() or "qwen3:14b"
        direct_local_url = _normalize_chat_completions_url(
            str(config.get("localFallbackUrl") or endpoint or os.environ.get("LOCAL_OLLAMA_URL", "http://localhost:11434"))
        )
        _notify(
            65,
            f"Calling local model ({direct_local_model})..." if is_en else f"正在直連本地模型 ({direct_local_model})...",
            f"local:{direct_local_model}",
        )
        local_prompt = f"{prompt}\n/no_think" if "qwen3" in direct_local_model.lower() else prompt
        local_body = {
            "model": direct_local_model,
            "messages": [{"role": "user", "content": local_prompt}],
            "temperature": 0.2,
            "max_tokens": 8192,
            "reasoning_effort": "none",
            "options": {"num_ctx": 12288},
        }
        try:
            res = _http_json(direct_local_url, method="POST", headers={"Content-Type": "application/json"}, payload=local_body, timeout=240.0)
            content = ""
            if isinstance(res, dict):
                choices = res.get("choices") or []
                if choices and isinstance(choices[0], dict):
                    content = str((choices[0].get("message") or {}).get("content") or "")
                elif "response" in res:
                    content = str(res["response"] or "")
            parsed = extract_json_text(content)
            if parsed:
                parsed = normalize_routines_schema(parsed)
                if not _has_empty_main_routine(parsed):
                    return parsed, f"local:{direct_local_model}", ""
            return None, f"local:{direct_local_model}", f"local:{direct_local_model} did not return valid routines JSON."
        except Exception as exc:
            return None, f"local:{direct_local_model}", str(exc)

    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    is_gemini = model.startswith("gemini-") or config.get("provider") == "gemini" or "generativelanguage.googleapis.com" in endpoint
    if not is_gemini and ":11434" in endpoint:
        endpoint = _normalize_chat_completions_url(endpoint)
    models_to_try = [model] + ([m for m in GEMINI_FALLBACK_MODELS if m != model] if is_gemini else [])
    retry_delays = (2.0,)

    last_err = "LLM returned empty"
    last_model = model
    total_requests = 0
    for m_idx, cand_model in enumerate(models_to_try):
        if total_requests >= max_requests:
            break
        last_model = cand_model
        if m_idx == 0:
            _notify(65, f"Calling {cand_model} to generate routines..." if is_en else f"正在呼叫 {cand_model} 生成下週課表...", cand_model)
        else:
            _notify(78 + min(6, m_idx * 3), f"Model busy, switching to fallback {cand_model}..." if is_en else f"模型繁忙，正在切換備援模型 {cand_model}...", cand_model)

        body = {
            "model": cand_model,
            "messages": [{"role": "user", "content": prompt}],
            "temperature": 0.2,
            "max_tokens": 8192,
            "response_format": {"type": "json_object"},
        }
        for attempt in range(len(retry_delays) + 1):
            if total_requests >= max_requests:
                break
            total_requests += 1
            status_code: Optional[int] = None
            incomplete_output = False
            try:
                res = _http_json(endpoint, method="POST", headers=headers, payload=body, timeout=45.0)
                content = ""
                if isinstance(res, dict):
                    choices = res.get("choices") or []
                    if choices and isinstance(choices[0], dict):
                        msg = choices[0].get("message") or {}
                        content = str(msg.get("content") or "")
                    elif "response" in res:
                        content = str(res["response"] or "")
                parsed = extract_json_text(content)
                if not parsed:
                    last_err = f"{cand_model} did not return valid JSON."
                    incomplete_output = True
                else:
                    parsed = normalize_routines_schema(parsed)
                    if _has_empty_main_routine(parsed):
                        last_err = f"{cand_model} returned routines with empty 'main' array."
                        incomplete_output = True
                    else:
                        print(f"[Auto-Pipeline] LLM succeeded with model: {cand_model}")
                        return parsed, cand_model, ""
            except urllib.error.HTTPError as exc:
                status_code = getattr(exc, "code", None)
                last_err = _extract_http_error_message(exc)
            except Exception as exc:
                last_err = str(exc)

            if total_requests >= max_requests:
                break

            if incomplete_output:
                if attempt < len(retry_delays):
                    delay = retry_delays[attempt]
                    _notify(
                        min(77, 68 + attempt * 4),
                        _msg(
                            ui_lang,
                            f"Incomplete routines, regenerating ({cand_model}, retry #{attempt + 1} in {int(delay)}s)...",
                            f"課表動作不完整，正在重新生成（{cand_model}，{int(delay)}s 後第 {attempt + 1} 次重試）...",
                        ),
                        cand_model,
                    )
                    sleep_fn(delay)
                    continue
                break

            if _is_transient_llm_error(status_code, last_err):
                next_model = models_to_try[m_idx + 1] if (m_idx + 1) < len(models_to_try) else None
                if next_model:
                    msg = _msg(
                        ui_lang,
                        f"Model {cand_model} busy, switching to {next_model}...",
                        f"模型 {cand_model} 繁忙，立即切換至 {next_model}...",
                    )
                    print(f"[Auto-Pipeline] {msg} ({last_err[:120]})")
                    _notify(78 + min(6, (m_idx + 1) * 3), msg, next_model)
                break
            if status_code in (401, 403):
                # Hard auth error shouldn't spam fallbacks
                return None, cand_model, last_err
            break

    local_url = _normalize_chat_completions_url(str(config.get("localFallbackUrl") or ""))
    if local_url:
        local_model = str(config.get("localFallbackModel") or "").strip() or "local-model"
        msg = _msg(
            ui_lang,
            f"All cloud models busy, switching to local model ({local_model})...",
            f"雲端模型全線繁忙，正在切換本地模型 ({local_model})...",
        )
        print(f"[Auto-Pipeline] {msg} ({last_err[:120]})")
        _notify(88, msg, f"local:{local_model}")
        local_prompt = f"{prompt}\n/no_think" if "qwen3" in local_model.lower() else prompt
        local_body = {
            "model": local_model,
            "messages": [{"role": "user", "content": local_prompt}],
            "temperature": 0.2,
            "max_tokens": 8192,
            "reasoning_effort": "none",
            "options": {"num_ctx": 12288},
        }
        try:
            try:
                res = _http_json(local_url, method="POST", headers={"Content-Type": "application/json"}, payload=local_body, timeout=240.0)
            except urllib.error.HTTPError as exc:
                if getattr(exc, "code", None) == 400:
                    minimal_body = {
                        "model": local_model,
                        "messages": [{"role": "user", "content": local_prompt}],
                        "temperature": 0.2,
                        "max_tokens": 8192,
                    }
                    res = _http_json(local_url, method="POST", headers={"Content-Type": "application/json"}, payload=minimal_body, timeout=240.0)
                else:
                    raise
            content = ""
            if isinstance(res, dict):
                choices = res.get("choices") or []
                if choices and isinstance(choices[0], dict):
                    content = str((choices[0].get("message") or {}).get("content") or "")
                elif "response" in res:
                    content = str(res["response"] or "")
            parsed = extract_json_text(content)
            if parsed:
                parsed = normalize_routines_schema(parsed)
                if not _has_empty_main_routine(parsed):
                    print(f"[Auto-Pipeline] LLM succeeded with local LM Studio: {local_model}")
                    return parsed, f"local:{local_model}", ""
                last_err = f"local:{local_model} returned routines with empty 'main' array."
            else:
                last_err = f"local:{local_model} did not return valid JSON."
        except Exception as exc:
            last_err = f"local:{local_model} failed: {exc}"

    return None, last_model, last_err


def _extract_main_steps_map(programs: List[dict]) -> Tuple[Dict[str, dict], Dict[str, dict], int]:
    """Extract main-stage exercise maps keyed by str(actionId) and normalized lowercase name."""
    by_id: Dict[str, dict] = {}
    by_name: Dict[str, dict] = {}
    total_sets = 0
    for prog in programs or []:
        if not isinstance(prog, dict):
            continue
        steps = prog.get("mainStepList")
        if not isinstance(steps, list):
            raw_steps = prog.get("courseStepList") or prog.get("steps") or prog.get("stepList") or prog.get("actionList") or []
            steps = [s for s in raw_steps if isinstance(s, dict) and int(s.get("stage") or 2) == 2]
        for st in steps:
            if not isinstance(st, dict):
                continue
            aid = st.get("actionId") if st.get("actionId") is not None else st.get("actionLibraryId")
            name = str(st.get("actionName") or st.get("name") or (f"Action {aid}" if aid is not None else "")).strip()
            if aid is None and not name:
                continue
            raw_sw = float(st.get("sideWeight") or 0)
            w_kg = round(raw_sw / 10.0, 1) if raw_sw > 0 else round(float(st.get("weightKg") or 0.0), 1)
            sets = int(st.get("sets") if st.get("sets") is not None else (st.get("groupNum") or 0))
            reps = int(st.get("count") if st.get("count") is not None else (st.get("reps") or st.get("seconds") or 0))
            count_type = int(st.get("countType") or (2 if st.get("seconds") is not None and st.get("reps") is None else 1))
            rest_sec = int(st.get("restTime") if st.get("restTime") is not None else (st.get("restSeconds") or st.get("rest") or 0))
            mode = int(st.get("mode") or 0)
            kgtl3: Optional[int] = None
            raw_mp = st.get("modeParam")
            mp_dict: Optional[dict] = None
            if isinstance(raw_mp, dict):
                mp_dict = raw_mp
            elif isinstance(raw_mp, str) and raw_mp.strip():
                try:
                    tmp_mp = json.loads(raw_mp.strip())
                    if isinstance(tmp_mp, dict):
                        mp_dict = tmp_mp
                except Exception:
                    mp_dict = None
            if mode == 2 and isinstance(mp_dict, dict) and mp_dict.get("kgTL3") is not None:
                try:
                    kgtl3 = int(round(float(mp_dict["kgTL3"])))
                except (TypeError, ValueError):
                    kgtl3 = None
            total_sets += sets
            entry = {
                "actionId": aid,
                "name": name,
                "weight_kg": w_kg,
                "sets": sets,
                "reps": reps,
                "countType": count_type,
                "rest_sec": rest_sec,
                "mode": mode,
                "kgtl3": kgtl3,
            }
            if aid is not None:
                key = str(aid)
                prev = by_id.get(key)
                if prev is None or w_kg > prev["weight_kg"]:
                    by_id[key] = entry
            if name:
                nkey = name.lower()
                prev_n = by_name.get(nkey)
                if prev_n is None or w_kg > prev_n["weight_kg"]:
                    by_name[nkey] = entry
    return by_id, by_name, total_sets


_MODE_ZH = {0: "標準", 1: "離心", 2: "彈力鏈", 3: "等速"}
_MODE_EN = {0: "Standard", 1: "Eccentric", 2: "Chains", 3: "Speed"}


def compute_plan_diff_summary(
    old_programs: List[dict],
    new_bodies: List[dict],
    clean_sets: Optional[List[dict]] = None,
    used_model: str = "",
    coach_summary: str = "",
    ui_lang: str = "zh-HK",
) -> Dict[str, Any]:
    """Build deterministic Plan Diff + LLM coach_summary for Home Assistant Webhook & UI."""
    is_en = normalize_ui_lang(ui_lang) == "en"
    old_by_id, old_by_name, _ = _extract_main_steps_map(old_programs)
    new_by_id, _, _ = _extract_main_steps_map(new_bodies)

    fatigued_aids = set()
    fatigued_names = set()
    for cs in clean_sets or []:
        if not isinstance(cs, dict):
            continue
        if int(cs.get("pause_count") or 0) >= 1 or bool(cs.get("is_drop_set")):
            if cs.get("actionId") is not None:
                fatigued_aids.add(str(cs["actionId"]))
            if cs.get("action_name"):
                fatigued_names.add(str(cs["action_name"]).strip().lower())

    matched_old_keys = set()
    added_entries: List[dict] = []
    change_blocks: List[str] = []
    flat_changes: List[str] = []

    for aid, new_ex in new_by_id.items():
        name_low = new_ex["name"].lower()
        old_ex = old_by_id.get(aid) or old_by_name.get(name_low)
        if old_ex is None:
            added_entries.append(new_ex)
            continue
        if old_ex.get("actionId") is not None:
            matched_old_keys.add(str(old_ex["actionId"]))
        matched_old_keys.add(old_ex["name"].lower())

        new_w = new_ex["weight_kg"]
        old_w = old_ex["weight_kg"]
        new_sets = new_ex["sets"]
        old_sets = old_ex["sets"]
        new_reps = new_ex["reps"]
        old_reps = old_ex["reps"]
        old_rest = int(old_ex.get("rest_sec") or 0)
        new_rest = int(new_ex.get("rest_sec") or 0)
        old_mode = int(old_ex.get("mode") or 0)
        new_mode = int(new_ex.get("mode") or 0)
        old_tl3 = old_ex.get("kgtl3")
        new_tl3 = new_ex.get("kgtl3")
        u_sfx = "s" if new_ex.get("countType") == 2 else ""

        w_changed = abs(new_w - old_w) >= 0.1
        sr_changed = (new_sets != old_sets or new_reps != old_reps) and (old_sets > 0 or old_reps > 0)
        rest_changed = new_rest > 0 and old_rest > 0 and new_rest != old_rest
        mode_changed = new_mode != old_mode
        tl3_changed = new_mode == 2 and new_tl3 is not None and (old_tl3 != new_tl3 if old_tl3 is not None else old_mode != 2)
        is_fatigued = aid in fatigued_aids or name_low in fatigued_names

        if not (w_changed or sr_changed or rest_changed or mode_changed or tl3_changed or is_fatigued):
            continue

        parts: List[str] = []
        if is_en:
            if w_changed:
                parts.append(f"Weight: {old_w:g}kg → {new_w:g}kg")
            elif sr_changed or tl3_changed or is_fatigued:
                parts.append(f"Weight: {new_w:g}kg (hold)")

            if sr_changed:
                parts.append(f"Reps: {old_sets}×{old_reps}{u_sfx} → {new_sets}×{new_reps}{u_sfx}")
            elif w_changed:
                parts.append(f"Reps: {new_sets}×{new_reps}{u_sfx}")

            if rest_changed:
                rest_note = " (fatigue consolidation, extended recovery)" if (is_fatigued and new_rest > old_rest) else ""
                parts.append(f"Rest: {old_rest}s → {new_rest}s{rest_note}")

            if mode_changed:
                parts.append(f"Mode: {_MODE_EN.get(old_mode, str(old_mode))} → {_MODE_EN.get(new_mode, str(new_mode))}")

            if tl3_changed:
                prev_tl3 = old_tl3 if old_tl3 is not None else 500
                parts.append(f"ROM: kgTL3 {prev_tl3} → {new_tl3}mm")

            if is_fatigued and not (w_changed or sr_changed or rest_changed or mode_changed or tl3_changed):
                parts.append(f"Reps: {new_sets}×{new_reps}{u_sfx}")
                if new_rest > 0:
                    parts.append(f"Rest: {new_rest}s (fatigue consolidation)")
        else:
            if w_changed:
                parts.append(f"重量：{old_w:g}kg → {new_w:g}kg")
            elif sr_changed or tl3_changed or is_fatigued:
                parts.append(f"重量：{new_w:g}kg（維持）")

            if sr_changed:
                parts.append(f"次數：{old_sets}×{old_reps}{u_sfx} → {new_sets}×{new_reps}{u_sfx}")
            elif w_changed:
                parts.append(f"次數：{new_sets}×{new_reps}{u_sfx}")

            if rest_changed:
                rest_note = "（組內停頓偏多，延長恢復）" if (is_fatigued and new_rest > old_rest) else ""
                parts.append(f"休息：{old_rest}s → {new_rest}s{rest_note}")

            if mode_changed:
                parts.append(f"模式：{_MODE_ZH.get(old_mode, str(old_mode))} → {_MODE_ZH.get(new_mode, str(new_mode))}")

            if tl3_changed:
                prev_tl3 = old_tl3 if old_tl3 is not None else 500
                parts.append(f"行程：kgTL3 {prev_tl3} → {new_tl3}mm")

            if is_fatigued and not (w_changed or sr_changed or rest_changed or mode_changed or tl3_changed):
                parts.append(f"次數：{new_sets}×{new_reps}{u_sfx}")
                if new_rest > 0:
                    parts.append(f"休息：{new_rest}s（組內停頓／力竭鞏固）")

        detail_line = " | ".join(parts)
        change_blocks.append(f"• {new_ex['name']}\n  {detail_line}")
        flat_changes.append(f"{new_ex['name']}: {detail_line}")

    removed_entries = [
        ex for k, ex in old_by_id.items()
        if k not in matched_old_keys and ex["name"].lower() not in matched_old_keys
    ]

    for idx, new_ex in enumerate(added_entries):
        u_sfx = "s" if new_ex.get("countType") == 2 else ""
        if is_en:
            rest_txt = f" | Rest: {new_ex['rest_sec']}s" if new_ex.get("rest_sec") else ""
            tl3_txt = f" | ROM: kgTL3 {new_ex['kgtl3']}mm" if (new_ex.get("mode") == 2 and new_ex.get("kgtl3")) else ""
            detail = f"Weight: {new_ex['weight_kg']:g}kg | Reps: {new_ex['sets']}×{new_ex['reps']}{u_sfx}{rest_txt}{tl3_txt}"
            if idx < len(removed_entries):
                old_rm = removed_entries[idx]
                header = f"• {old_rm['name']} replaced with {new_ex['name']}"
                flat_changes.append(f"{old_rm['name']} replaced with {new_ex['name']}: {detail}")
            else:
                header = f"• Added: {new_ex['name']}"
                flat_changes.append(f"Added {new_ex['name']}: {detail}")
        else:
            rest_txt = f" | 休息：{new_ex['rest_sec']}s" if new_ex.get("rest_sec") else ""
            tl3_txt = f" | 行程：kgTL3 {new_ex['kgtl3']}mm" if (new_ex.get("mode") == 2 and new_ex.get("kgtl3")) else ""
            detail = f"重量：{new_ex['weight_kg']:g}kg | 次數：{new_ex['sets']}×{new_ex['reps']}{u_sfx}{rest_txt}{tl3_txt}"
            if idx < len(removed_entries):
                old_rm = removed_entries[idx]
                header = f"• {old_rm['name']} 替換為 {new_ex['name']}"
                flat_changes.append(f"{old_rm['name']} 替換為 {new_ex['name']}: {detail}")
            else:
                header = f"• 新增：{new_ex['name']}"
                flat_changes.append(f"新增 {new_ex['name']}: {detail}")
        change_blocks.append(f"{header}\n  {detail}")

    for old_rm in removed_entries[len(added_entries):]:
        if is_en:
            change_blocks.append(f"• Removed: {old_rm['name']}")
            flat_changes.append(f"Removed: {old_rm['name']}")
        else:
            change_blocks.append(f"• 移除：{old_rm['name']}")
            flat_changes.append(f"移除：{old_rm['name']}")

    if not change_blocks:
        msg_no_change = "All parameters unchanged (consolidation phase)" if is_en else "所有動作參數維持不變（鞏固階段）"
        change_blocks.append(f"• {msg_no_change}")
        flat_changes.append(msg_no_change)

    trimmed_blocks = change_blocks[:8]
    trimmed_flat = flat_changes[:8]
    lines: List[str] = []
    clean_coach = str(coach_summary or "").strip()
    if is_en:
        model_tag = f" (Model: {used_model})" if used_model else ""
        lines.append(f"[MyInnoX1] Routines Auto-Updated{model_tag}")
        if clean_coach:
            lines.append(f"Coach Summary: {clean_coach}")
    else:
        model_tag = f"（使用模型：{used_model}）" if used_model else ""
        lines.append(f"[MyInnoX1] 課表已自動微調{model_tag}")
        if clean_coach:
            lines.append(f"教練點評：{clean_coach}")
    lines.append("")
    lines.extend(trimmed_blocks)
    message = "\n".join(lines)
    if len(message) > 1500:
        message = message[:1497] + "..."
    return {"changes": trimmed_flat, "coach_summary": clean_coach, "message": message}


def send_webhook(webhook_url: str, payload: dict) -> None:
    url = str(webhook_url or "").strip()
    if not url:
        return
    try:
        _http_json(url, method="POST", headers={"Content-Type": "application/json"}, payload=payload, timeout=10.0)
    except Exception:
        pass


def notify_ha_plan_updated(
    webhook_url: str,
    source: str = "autopilot",
    coach_summary: str = "",
    routine_count: int = 0,
    ui_lang: str = "zh-HK",
    message: str = "",
    title: str = "",
    extra: Optional[dict] = None,
) -> bool:
    url = str(webhook_url or "").strip()
    if not url:
        return False
    lang_norm = normalize_ui_lang(ui_lang)
    is_en = lang_norm == "en"
    clean_summary = str(coach_summary or "").strip()[:240]
    count = int(routine_count or 0)

    if source == "manual_import":
        hook_title = title or ("[MyInnoX1] Manual JSON Import Applied" if is_en else "[MyInnoX1] 手動貼入課表已套用")
        if not message:
            lines = [
                f"Source: Manual JSON Import | Routines applied: {count}"
                if is_en
                else f"來源：手動貼入課表（Manual JSON Import）｜已套用課表：{count} 份"
            ]
            if clean_summary:
                lines.append(f"Coach Summary: {clean_summary}" if is_en else f"教練點評：{clean_summary}")
            r_names = (extra or {}).get("routines") if isinstance(extra, dict) else None
            if isinstance(r_names, list) and r_names:
                lines.append("")
                lines.extend(f"• {str(n).strip()}" for n in r_names[:8] if str(n).strip())
            message = "\n".join(lines)
        event_name = "myinnox1_manual_import"
    else:
        hook_title = title or ("[MyInnoX1] Routines Auto-Updated" if is_en else "[MyInnoX1] 課表已自動微調")
        event_name = "myinnox1_autopilot_success"

    payload: Dict[str, Any] = {
        "title": hook_title,
        "ui_lang": lang_norm,
        "message": message,
        "source": source,
        "routine_count": count,
        "coach_summary": clean_summary,
        "event": event_name,
        "timestamp": dt.datetime.now().isoformat(timespec="seconds"),
    }
    if isinstance(extra, dict):
        payload.update(extra)
    send_webhook(url, payload)
    return True
