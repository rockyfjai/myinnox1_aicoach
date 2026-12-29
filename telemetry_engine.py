#!/usr/bin/env python3
"""
Shared pure-function telemetry physics & session-grouping engine (Single Source of Truth).
Used by both collector.py (live capture) and server.py (recalculation, grouping, alignment).
Uses Python standard library only.
"""

from __future__ import annotations

import datetime as dt
import math
import os
import statistics
from typing import Any, Dict, List, Optional, Tuple

SESSION_MERGE_WINDOW_SEC = float(os.environ.get("SESSION_MERGE_WINDOW_SEC", "3600.0"))
MICRO_PULL_MIN_SEC = float(os.environ.get("MICRO_PULL_MIN_SEC", "6.0"))
MICRO_PULL_MIN_REPS = int(os.environ.get("MICRO_PULL_MIN_REPS", "2"))
PROTECTED_SET_MIN_SEC = 15.0
PROTECTED_SET_MIN_REPS = 5
PROFILE_BINS = 16
HIGH_PLATEAU_MAX_SEC = 3.5
HIGH_PLATEAU_VEL_THRESH = 35
HIGH_PLATEAU_ARTIFACT_SEC = 2.0
HIGH_PLATEAU_PEAK_RATIO = 1.35
GAP_CUTOFF_SEC = 5.0
GAP_BOTTOM_ROM_RATIO = 0.15
REP_WIDTH_OUTLIER_RATIO = 2.5
SHORT_REST_ADJUST_MAX_SEC = 15.0
SHORT_REST_ADJUST_TUT_MAX_SEC = 15.0


def is_protected_working_set(s: Dict[str, Any]) -> bool:
    """Ironclad protection: motor-engaged sets >= 15s and >= 5 reps are never purged as junk."""
    dur = float(s.get("tut_sec") if s.get("tut_sec") is not None else (s.get("duration_s") or 0.0))
    reps = int(s.get("telemetry_reps") if s.get("telemetry_reps") is not None else (s.get("reps") or 0))
    return dur >= PROTECTED_SET_MIN_SEC and reps >= PROTECTED_SET_MIN_REPS


def format_rest_duration(seconds: Optional[float]) -> Optional[str]:
    if seconds is None:
        return None
    mins = int(seconds // 60)
    secs = int(round(seconds % 60))
    if secs == 60:
        mins += 1
        secs = 0
    return f"{mins:02d}m {secs:02d}s"


def compute_rest_sec(
    current_start_ts: Optional[float],
    prev_end_ts: Optional[float],
    merge_window_sec: float = SESSION_MERGE_WINDOW_SEC,
) -> Tuple[Optional[float], Optional[str]]:
    if current_start_ts is None or prev_end_ts is None:
        return None, None
    delta = float(current_start_ts) - float(prev_end_ts)
    if 0.0 <= delta <= merge_window_sec:
        rest_sec = round(delta, 1)
        return rest_sec, format_rest_duration(rest_sec)
    return None, None


def analyze_set(
    samples: List[Tuple[float, int, int, int, int]],
    peak_prominence_mm: int = 120,
    manual_range: Optional[Tuple[float, float]] = None,
) -> dict:
    """
    Pure-Python sliding-window peak detector, Setup Phase filter, Net ROM,
    Valley Intra-Set Rest-Pause detector, and fatigue analyzer.

    samples: list of (rel_time_s, left_pos_mm, right_pos_mm, left_vel, right_vel)
    manual_range: optional (start_sec, end_sec) overriding automatic Gap Cutoff / High-Plateau filters.
    """
    empty_res = {
        "reps": 0,
        "filtered_artifact_reps": 0,
        "duration_s": 0.0,
        "raw_duration_s": 0.0,
        "auto_range": None,
        "manual_range": None,
        "left_max_rom_mm": 0,
        "right_max_rom_mm": 0,
        "max_rom_mm": 0,
        "is_unilateral": False,
        "active_side": None,
        "pause_count": 0,
        "max_pause_sec": 0.0,
        "total_pause_sec": 0.0,
        "avg_vel": 0.0,
        "peak_vel": 0,
        "peaks": [],
        "rom_drop_pct": 0.0,
        "vel_drop_pct": 0.0,
        "velocity_loss_pct": None,
        "best_rep_mcv": 0,
        "min_rep_mcv": 0,
        "last_rep_mcv": 0,
        "best_mcv_mm_s": 0,
        "last_mcv_mm_s": 0,
        "avg_concentric_sec": 0.0,
        "avg_eccentric_sec": 0.0,
        "waveform_energy": 0.0,
        "concentric_eccentric_ratio": 1.0,
        "avg_rep_sec": 0.0,
        "normalized_rep_profile": [],
        "diagnosis": "CLEAN (No movement detected)",
    }
    if not samples:
        return empty_res

    raw_duration_s = round(max(0.0, float(samples[-1][0])), 2)
    applied_manual_range: Optional[List[float]] = None
    if (
        manual_range is not None
        and isinstance(manual_range, (list, tuple))
        and len(manual_range) >= 2
    ):
        try:
            mr_start = max(0.0, float(manual_range[0]))
            mr_end = min(float(samples[-1][0]), float(manual_range[1]))
            if mr_end > mr_start:
                applied_manual_range = [round(mr_start, 2), round(mr_end, 2)]
                samples = [s for s in samples if mr_start <= float(s[0]) <= mr_end]
        except (TypeError, ValueError):
            applied_manual_range = None

    if not samples:
        empty_res["raw_duration_s"] = raw_duration_s
        empty_res["manual_range"] = applied_manual_range
        return empty_res

    # Combined displacement envelope (max of left/right) and 3-sample moving average
    raw_pos = [max(s[1], s[2]) for s in samples]
    n = len(raw_pos)
    smooth_pos = [
        (raw_pos[max(0, i - 1)] + raw_pos[i] + raw_pos[min(n - 1, i + 1)]) / 3.0
        for i in range(n)
    ]

    # Pass 1: Hysteresis state-machine peak detection with minimum 100mm excursion for light isolation movements
    min_prom = min(100, peak_prominence_mm)
    candidates: List[dict] = []
    min_val = smooth_pos[0]
    min_idx = 0
    rise_start_idx = 0
    max_val = smooth_pos[0]
    max_idx = 0
    looking_for_peak = True

    for i, val in enumerate(smooth_pos):
        if looking_for_peak:
            if val > max_val:
                max_val = val
                max_idx = i
            elif val < max_val - min_prom:
                excursion = max_val - min_val
                if excursion >= min_prom:
                    win_start = max(0, max_idx - 12)
                    concentric_vel = max(
                        max(abs(samples[k][3]), abs(samples[k][4]))
                        for k in range(win_start, max_idx + 1)
                    )
                    candidates.append(
                        {
                            "time_s": round(samples[max_idx][0], 2),
                            "peak_mm": int(round(raw_pos[max_idx])),
                            "excursion_mm": float(excursion),
                            "concentric_vel": int(concentric_vel),
                            "start_idx": rise_start_idx,
                            "peak_idx": max_idx,
                            "end_idx": i,
                        }
                    )
                looking_for_peak = False
                min_val = val
                min_idx = i
        else:
            if val < min_val:
                min_val = val
                min_idx = i
            elif val > min_val + min_prom:
                if candidates:
                    candidates[-1]["end_idx"] = min_idx
                rise_start_idx = min_idx
                while rise_start_idx < i and smooth_pos[rise_start_idx + 1] <= min_val + 10.0:
                    rise_start_idx += 1
                looking_for_peak = True
                max_val = val
                max_idx = i

    if not looking_for_peak and candidates:
        candidates[-1]["end_idx"] = min_idx

    if looking_for_peak and (max_val - min_val) >= min_prom and raw_pos[-1] < max_val - 100:
        win_start = max(0, max_idx - 12)
        concentric_vel = max(
            max(abs(samples[k][3]), abs(samples[k][4]))
            for k in range(win_start, max_idx + 1)
        )
        end_min_idx = max_idx
        end_min_val = smooth_pos[max_idx]
        for k in range(max_idx + 1, n):
            if smooth_pos[k] < end_min_val:
                end_min_val = smooth_pos[k]
                end_min_idx = k
        candidates.append(
            {
                "time_s": round(samples[max_idx][0], 2),
                "peak_mm": int(round(raw_pos[max_idx])),
                "excursion_mm": float(max_val - min_val),
                "concentric_vel": int(concentric_vel),
                "start_idx": rise_start_idx,
                "peak_idx": max_idx,
                "end_idx": end_min_idx,
            }
        )

    # Pass 2: Adaptive Hysteresis (>= 60% of median ROM and >= 100mm)
    if candidates:
        med_exc = statistics.median(c["excursion_mm"] for c in candidates)
        min_adaptive = max(100.0, 0.60 * med_exc)
        valid_cands = [c for c in candidates if c["excursion_mm"] >= min_adaptive]
    else:
        valid_cands = []

    # Pass 3: Setup Phase, High-Position Plateau & Anomalous Width Exclusion
    # 3a. Detect high-position static plateaus (> 3.5s with near-zero velocity at elevated position)
    def _max_high_plateau_sec(cand: dict) -> float:
        s_i, e_i = cand["start_idx"], cand["end_idx"]
        seg = samples[s_i : e_i + 1]
        if len(seg) < 2:
            return 0.0
        seg_pos = [max(x[1], x[2]) for x in seg]
        base_pos = min(seg_pos)
        elevated_thresh = max(80.0, base_pos + 0.30 * max(1.0, cand["excursion_mm"]))
        max_hold = 0.0
        hold_start: Optional[float] = None
        hold_end: Optional[float] = None
        for x in seg:
            pos_v = max(x[1], x[2])
            vel_v = max(abs(x[3]), abs(x[4]))
            if pos_v >= elevated_thresh and vel_v < HIGH_PLATEAU_VEL_THRESH:
                if hold_start is None:
                    hold_start = x[0]
                hold_end = x[0]
            else:
                if hold_start is not None and hold_end is not None:
                    max_hold = max(max_hold, hold_end - hold_start)
                hold_start = None
                hold_end = None
        if hold_start is not None and hold_end is not None:
            max_hold = max(max_hold, hold_end - hold_start)
        return max_hold

    filtered_artifact_reps = 0

    if applied_manual_range is None:
        # 3a-0. Long bottom-rest Gap Cutoff (> 5.0s at < 15% median_rom between consecutive peaks)
        if len(valid_cands) >= 2:
            med_rom_gap = statistics.median(c["excursion_mm"] for c in valid_cands)
            if med_rom_gap > 0:
                bottom_thresh = max(40.0, GAP_BOTTOM_ROM_RATIO * med_rom_gap)
                cutoff_idx: Optional[int] = None
                for k in range(len(valid_cands) - 1):
                    p_curr = valid_cands[k]["peak_idx"]
                    p_next = valid_cands[k + 1]["peak_idx"]
                    gap_slice = samples[p_curr : p_next + 1]
                    rest_start: Optional[float] = None
                    rest_end: Optional[float] = None
                    max_bottom_rest = 0.0
                    for x in gap_slice:
                        if max(x[1], x[2]) <= bottom_thresh:
                            if rest_start is None:
                                rest_start = x[0]
                            rest_end = x[0]
                        else:
                            if rest_start is not None and rest_end is not None:
                                max_bottom_rest = max(max_bottom_rest, rest_end - rest_start)
                            rest_start = None
                            rest_end = None
                    if rest_start is not None and rest_end is not None:
                        max_bottom_rest = max(max_bottom_rest, rest_end - rest_start)
                    if max_bottom_rest > GAP_CUTOFF_SEC:
                        cutoff_idx = k + 1
                        break
                if cutoff_idx is not None:
                    filtered_artifact_reps += len(valid_cands) - cutoff_idx
                    valid_cands = valid_cands[:cutoff_idx]

        # 3a-1. End-of-Set / High-Plateau Artifact Filter (peak > 1.35 * median_rom AND > 2.0s at >= 80% peak)
        def _max_top80_hold_sec(cand: dict, is_last: bool) -> float:
            s_i = cand["start_idx"]
            e_i = (len(samples) - 1) if is_last else cand["end_idx"]
            seg = samples[s_i : e_i + 1]
            if len(seg) < 2:
                return 0.0
            top_thresh = 0.80 * max(1.0, float(cand["peak_mm"]))
            max_hold = 0.0
            h_start: Optional[float] = None
            h_end: Optional[float] = None
            for x in seg:
                if max(x[1], x[2]) >= top_thresh:
                    if h_start is None:
                        h_start = x[0]
                    h_end = x[0]
                else:
                    if h_start is not None and h_end is not None:
                        max_hold = max(max_hold, h_end - h_start)
                    h_start = None
                    h_end = None
            if h_start is not None and h_end is not None:
                max_hold = max(max_hold, h_end - h_start)
            return max_hold

        if len(valid_cands) >= 2:
            med_rom_art = statistics.median(c["excursion_mm"] for c in valid_cands)
            if med_rom_art > 0:
                kept_cands = []
                total_c = len(valid_cands)
                for idx_c, c in enumerate(valid_cands):
                    is_tall_outlier = (
                        float(c["peak_mm"]) > HIGH_PLATEAU_PEAK_RATIO * med_rom_art
                        or float(c["excursion_mm"]) > HIGH_PLATEAU_PEAK_RATIO * med_rom_art
                    )
                    if is_tall_outlier and _max_top80_hold_sec(c, idx_c == total_c - 1) > HIGH_PLATEAU_ARTIFACT_SEC:
                        filtered_artifact_reps += 1
                        continue
                    kept_cands.append(c)
                if kept_cands:
                    valid_cands = kept_cands

        if len(valid_cands) >= 2:
            non_plateau = [c for c in valid_cands if _max_high_plateau_sec(c) <= HIGH_PLATEAU_MAX_SEC]
            if non_plateau:
                filtered_artifact_reps += len(valid_cands) - len(non_plateau)
                valid_cands = non_plateau

        # 3b. Drop reps whose duration/width is > 2.5x the set's median rep width
        if len(valid_cands) >= 3:
            widths = [max(0.1, samples[c["end_idx"]][0] - samples[c["start_idx"]][0]) for c in valid_cands]
            med_width = statistics.median(widths)
            if med_width > 0:
                filtered_w = [
                    c for c, w in zip(valid_cands, widths)
                    if w <= REP_WIDTH_OUTLIER_RATIO * med_width
                ]
                if filtered_w:
                    valid_cands = filtered_w

        # 3c. Drop Peak 1 if >35% different from subsequent stable median ROM
        tut_samples = samples
        if len(valid_cands) >= 3:
            stable_med = statistics.median(c["excursion_mm"] for c in valid_cands[1:])
            if stable_med > 0 and abs(valid_cands[0]["excursion_mm"] - stable_med) / stable_med > 0.35:
                valid_cands = valid_cands[1:]
    else:
        tut_samples = samples

    # Working Phase window: from first valid rep start (after Setup) to last valid rep end
    work_start_idx = valid_cands[0]["start_idx"] if valid_cands else 0
    work_end_idx = valid_cands[-1]["end_idx"] if valid_cands else (len(samples) - 1)
    if valid_cands:
        rep_start = valid_cands[0]["start_idx"]
        for k in range(valid_cands[0]["peak_idx"], max(0, rep_start) - 1, -1):
            if raw_pos[k] < 80:
                rep_start = k
                break
        rep_start = max(rep_start, work_start_idx)
        if rep_start < work_end_idx:
            tut_samples = samples[rep_start : work_end_idx + 1]
    working_samples = samples[work_start_idx : work_end_idx + 1] or samples

    # Net ROM = Peak - Working Baseline (eliminates uneven handle start offsets)
    work_l = [s[1] for s in working_samples]
    work_r = [s[2] for s in working_samples]
    left_max_rom_mm = max(0, max(work_l) - min(work_l))
    right_max_rom_mm = max(0, max(work_r) - min(work_r))
    max_rom_mm = max(left_max_rom_mm, right_max_rom_mm)
    is_unilateral = False
    active_side: Optional[str] = None
    if left_max_rom_mm >= 80 and right_max_rom_mm < 35:
        is_unilateral = True
        active_side = "L"
    elif right_max_rom_mm >= 80 and left_max_rom_mm < 35:
        is_unilateral = True
        active_side = "R"

    # Valley Intra-Set Rest-Pause Detection (strictly between Peak 2 and Last Peak)
    pause_count = 0
    max_pause_sec = 0.0
    total_pause_sec = 0.0
    if len(valid_cands) >= 3:
        scan_start = valid_cands[1]["peak_idx"]
        scan_end = valid_cands[-1]["peak_idx"]
        scan_slice = samples[scan_start : scan_end + 1]
        if scan_slice:
            scan_pos = [max(s[1], s[2]) for s in scan_slice]
            p_min, p_max = min(scan_pos), max(scan_pos)
            valley_ceil = p_min + 0.25 * max(1, p_max - p_min)
            pause_min_sec = float(os.environ.get("PAUSE_MIN_SEC", "1.65"))
            cur_start: Optional[float] = None
            cur_end: Optional[float] = None
            for s in scan_slice:
                pos_v = max(s[1], s[2])
                vel_v = max(abs(s[3]), abs(s[4]))
                if pos_v <= valley_ceil and vel_v < 40:
                    if cur_start is None:
                        cur_start = s[0]
                    cur_end = s[0]
                else:
                    if cur_start is not None and cur_end is not None:
                        dur = cur_end - cur_start
                        if dur >= pause_min_sec:
                            pause_count += 1
                            total_pause_sec += dur
                            if dur > max_pause_sec:
                                max_pause_sec = dur
                    cur_start = None
                    cur_end = None
            if cur_start is not None and cur_end is not None:
                dur = cur_end - cur_start
                if dur >= pause_min_sec:
                    pause_count += 1
                    total_pause_sec += dur
                    if dur > max_pause_sec:
                        max_pause_sec = dur

    # Effective TUT from active samples (falling back to full span when short)
    active_samples = [
        s for s in tut_samples
        if max(s[1], s[2]) >= 40 and max(abs(s[3]), abs(s[4])) >= 15
    ]
    if len(active_samples) >= 2:
        duration_s = round(max(0.0, active_samples[-1][0] - active_samples[0][0]), 2)
    else:
        duration_s = round(max(0.0, tut_samples[-1][0] - tut_samples[0][0]), 2)

    # Waveform energy metric (integrated excursion & velocity) for sequence matching
    waveform_energy = round(
        sum(max(abs(s[3]), abs(s[4])) for s in working_samples) / 1000.0
        + sum(c["excursion_mm"] for c in valid_cands) / 100.0,
        2,
    )

    peaks: List[dict] = []
    for idx, c in enumerate(valid_cands):
        s_i, p_i = c["start_idx"], c["peak_idx"]
        con_t = samples[p_i][0] - samples[s_i][0]
        if con_t >= 0.08 and c["excursion_mm"] > 0:
            mcv_val = int(round(c["excursion_mm"] / con_t))
        else:
            mcv_val = int(c["concentric_vel"])
        peaks.append({
            "rep": idx + 1,
            "time_s": c["time_s"],
            "peak_mm": c["peak_mm"],
            "excursion_mm": int(round(c["excursion_mm"])),
            "concentric_vel": c["concentric_vel"],
            "mcv": mcv_val,
        })

    reps = len(peaks)
    rom_drop_pct = 0.0
    vel_drop_pct = 0.0

    if reps >= 4:
        first_roms = [p["excursion_mm"] for p in peaks[:3]]
        last_roms = [p["excursion_mm"] for p in (peaks[-3:] if reps >= 6 else peaks[-2:])]
        first_vels = [p["concentric_vel"] for p in peaks[:3]]
        last_vels = [p["concentric_vel"] for p in (peaks[-3:] if reps >= 6 else peaks[-2:])]
    elif reps == 3:
        first_roms = [p["excursion_mm"] for p in peaks[:2]]
        last_roms = [p["excursion_mm"] for p in peaks[-1:]]
        first_vels = [p["concentric_vel"] for p in peaks[:2]]
        last_vels = [p["concentric_vel"] for p in peaks[-1:]]
    else:
        first_roms = last_roms = first_vels = last_vels = []

    if first_roms and statistics.mean(first_roms) > 0:
        rom_drop_pct = round(
            ((statistics.mean(last_roms) - statistics.mean(first_roms)) / statistics.mean(first_roms)) * 100.0,
            1,
        )
    if first_vels and statistics.mean(first_vels) > 0:
        vel_drop_pct = round(
            ((statistics.mean(last_vels) - statistics.mean(first_vels)) / statistics.mean(first_vels)) * 100.0,
            1,
        )

    if reps >= 3 and (rom_drop_pct < -5.0 or vel_drop_pct < -30.0):
        diagnosis = f"NEAR FAILURE (ROM Drop {rom_drop_pct:+.1f}%, Vel Drop {vel_drop_pct:+.1f}%, struggled at end)"
    else:
        diagnosis = "CLEAN (Consistent ROM, ready to progress)"

    avg_vel = round(statistics.mean(p["concentric_vel"] for p in peaks), 1) if peaks else 0.0
    peak_vel = int(max((p["concentric_vel"] for p in peaks), default=0))
    velocity_loss_pct, best_rep_mcv, min_rep_mcv, last_rep_mcv = compute_vbt_from_peaks(peaks)

    # Waveform & ROM Signature: concentric/eccentric ratio, avg rep sec, actual tempo, 16-bin profile
    ce_ratios: List[float] = []
    rep_durs: List[float] = []
    con_durs: List[float] = []
    ecc_durs: List[float] = []
    resampled_profiles: List[List[float]] = []
    for c in valid_cands:
        s_i, p_i, e_i = c["start_idx"], c["peak_idx"], c["end_idx"]
        t_start = samples[s_i][0]
        t_peak = samples[p_i][0]
        t_end = samples[e_i][0]
        con_t = max(0.05, t_peak - t_start)
        ecc_t = max(0.05, t_end - t_peak)
        con_durs.append(con_t)
        ecc_durs.append(ecc_t)
        ce_ratios.append(con_t / ecc_t)
        rep_durs.append(max(0.1, t_end - t_start))
        seg_vals = smooth_pos[s_i : e_i + 1]
        if len(seg_vals) >= 2:
            lo_v = min(seg_vals)
            span = max(1.0, max(seg_vals) - lo_v)
            norm_seg = [(v - lo_v) / span for v in seg_vals]
            m = len(norm_seg)
            prof: List[float] = []
            for b in range(PROFILE_BINS):
                pos_f = (b / (PROFILE_BINS - 1)) * (m - 1)
                idx0 = int(math.floor(pos_f))
                idx1 = min(m - 1, idx0 + 1)
                frac = pos_f - idx0
                prof.append(norm_seg[idx0] * (1.0 - frac) + norm_seg[idx1] * frac)
            resampled_profiles.append(prof)

    concentric_eccentric_ratio = round(statistics.mean(ce_ratios), 2) if ce_ratios else 1.0
    avg_rep_sec = round(statistics.mean(rep_durs), 2) if rep_durs else 0.0
    avg_concentric_sec = round(statistics.mean(con_durs), 2) if con_durs else 0.0
    avg_eccentric_sec = round(statistics.mean(ecc_durs), 2) if ecc_durs else 0.0
    normalized_rep_profile = (
        [round(statistics.mean(p[b] for p in resampled_profiles), 4) for b in range(PROFILE_BINS)]
        if resampled_profiles
        else []
    )

    return {
        "reps": reps,
        "filtered_artifact_reps": filtered_artifact_reps,
        "duration_s": duration_s,
        "raw_duration_s": raw_duration_s,
        "auto_range": (
            [round(float(samples[work_start_idx][0]), 2), round(float(samples[work_end_idx][0]), 2)]
            if applied_manual_range is None
            else None
        ),
        "manual_range": applied_manual_range,
        "left_max_rom_mm": int(left_max_rom_mm),
        "right_max_rom_mm": int(right_max_rom_mm),
        "max_rom_mm": int(max_rom_mm),
        "is_unilateral": is_unilateral,
        "active_side": active_side,
        "pause_count": pause_count,
        "max_pause_sec": round(max_pause_sec, 1),
        "total_pause_sec": round(total_pause_sec, 1),
        "avg_vel": avg_vel,
        "peak_vel": peak_vel,
        "peaks": peaks,
        "rom_drop_pct": rom_drop_pct,
        "vel_drop_pct": vel_drop_pct,
        "velocity_loss_pct": velocity_loss_pct,
        "best_rep_mcv": best_rep_mcv,
        "min_rep_mcv": min_rep_mcv,
        "last_rep_mcv": last_rep_mcv,
        "best_mcv_mm_s": best_rep_mcv,
        "last_mcv_mm_s": last_rep_mcv,
        "avg_concentric_sec": avg_concentric_sec,
        "avg_eccentric_sec": avg_eccentric_sec,
        "waveform_energy": waveform_energy,
        "concentric_eccentric_ratio": concentric_eccentric_ratio,
        "avg_rep_sec": avg_rep_sec,
        "normalized_rep_profile": normalized_rep_profile,
        "diagnosis": diagnosis,
    }


def compute_vbt_from_peaks(peaks: List[dict]) -> Tuple[Optional[float], int, int, int]:
    """
    Compute Velocity Loss (%VL), Best Rep MCV, Min Rep MCV, and Last Rep MCV from rep peaks.
    Returns (None, best, min, last) when fewer than 2 valid reps are present.
    """
    mcvs = [
        float(p.get("mcv") if p.get("mcv") is not None else (p.get("concentric_vel") or 0))
        for p in (peaks or [])
        if isinstance(p, dict) and not p.get("artifact")
    ]
    mcvs = [v for v in mcvs if v > 0]
    if not mcvs:
        return None, 0, 0, 0
    best_mcv = int(round(max(mcvs)))
    min_mcv = int(round(min(mcvs)))
    last_mcv = int(round(mcvs[-1]))
    if len(mcvs) < 2:
        return None, best_mcv, min_mcv, last_mcv
    vl_pct = round(max(0.0, (best_mcv - min_mcv) / best_mcv * 100.0), 1) if best_mcv > 0 else None
    return vl_pct, best_mcv, min_mcv, last_mcv


def _effective_max_rom(s: Dict[str, Any]) -> float:
    ml = float(s.get("max_rom_l") if s.get("max_rom_l") is not None else (s.get("left_max_rom_mm") or 0.0))
    mr = float(s.get("max_rom_r") if s.get("max_rom_r") is not None else (s.get("right_max_rom_mm") or 0.0))
    mm = float(s.get("max_rom_mm") or 0.0)
    return max(ml, mr, mm)


def compute_waveform_similarity(s1: Dict[str, Any], s2: Dict[str, Any]) -> Optional[float]:
    """Return 0..1 similarity between two sets' normalized rep profiles, or None if unavailable."""
    p1 = s1.get("normalized_rep_profile")
    p2 = s2.get("normalized_rep_profile")
    if not isinstance(p1, list) or not isinstance(p2, list) or len(p1) != len(p2) or not p1:
        return None
    mae = sum(abs(float(a) - float(b)) for a, b in zip(p1, p2)) / len(p1)
    # Also factor in concentric/eccentric ratio similarity when present
    r1 = float(s1.get("concentric_eccentric_ratio") or 1.0)
    r2 = float(s2.get("concentric_eccentric_ratio") or 1.0)
    ratio_pen = min(0.35, abs(r1 - r2) / max(r1, r2, 1.0) * 0.35)
    return round(max(0.0, min(1.0, 1.0 - mae * 1.5 - ratio_pen)), 3)


def check_set_continuity(
    candidate: Dict[str, Any],
    reference: Dict[str, Any],
    max_rom_diff_pct: float = 0.25,
    min_profile_sim: float = 0.60,
) -> Tuple[bool, Optional[str]]:
    """
    Compare ROM and waveform profile between two sets expected to belong to the same exercise.
    Returns (is_consistent, mismatch_reason).
    """
    rom_a = _effective_max_rom(candidate)
    rom_b = _effective_max_rom(reference)
    if rom_a >= 40.0 and rom_b >= 40.0:
        rom_diff = abs(rom_a - rom_b) / max(rom_a, rom_b)
        if rom_diff > max_rom_diff_pct:
            return False, f"ROM mismatch ({int(rom_a)}mm vs {int(rom_b)}mm, {rom_diff * 100:.0f}% diff)"
    sim = compute_waveform_similarity(candidate, reference)
    if sim is not None and sim < min_profile_sim:
        return False, f"Waveform profile mismatch (similarity {sim:.2f})"
    return True, None


def _parse_set_epoch(s: Dict[str, Any], field_time: str = "start_time") -> Optional[float]:
    ts_key = "start_timestamp" if field_time == "start_time" else "end_timestamp"
    ts = s.get(ts_key)
    if isinstance(ts, (int, float)):
        return float(ts)
    d_str = str(s.get("date") or "").strip()
    t_str = str(s.get(field_time) or "").strip()
    if d_str and t_str:
        try:
            return dt.datetime.strptime(f"{d_str} {t_str[:8]}", "%Y-%m-%d %H:%M:%S").timestamp()
        except ValueError:
            return None
    return None


def filter_short_rest_adjustments(sets: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """
    Mark false pulley-adjustment sets when rest < 15s AND (TUT <= 15s or low-confidence)
    AND ROM/action/waveform is inconsistent with the preceding valid set.
    Recalculates rest_since_prev_sec across remaining non-ignored sets.
    """
    prev_valid: Optional[Dict[str, Any]] = None
    for s in sets:
        if s.get("ignored") or s.get("confidence") == "noise":
            s["rest_since_prev_sec"] = None
            s["rest_formatted"] = None
            continue
        s_ts = _parse_set_epoch(s, "start_time")
        p_end_ts = _parse_set_epoch(prev_valid, "end_time") if prev_valid is not None else None
        if prev_valid is not None and s_ts is not None and p_end_ts is not None:
            gap = s_ts - p_end_ts
            if 0.0 <= gap < SHORT_REST_ADJUST_MAX_SEC:
                tut = float(s.get("tut_sec") if s.get("tut_sec") is not None else (s.get("duration_s") or 0.0))
                conf = str(s.get("confidence") or "")
                is_low_conf = conf in ("needs_review", "review", "unmatched", "mismatch", "uncertain")
                a1 = prev_valid.get("actionId") or prev_valid.get("action_name")
                a2 = s.get("actionId") or s.get("action_name")
                diff_action = bool(a1 and a2 and str(a1) != str(a2))
                consistent_wave, _ = check_set_continuity(s, prev_valid)
                if (tut <= SHORT_REST_ADJUST_TUT_MAX_SEC or is_low_conf) and (diff_action or not consistent_wave):
                    s["ignored"] = True
                    s["confidence"] = "noise"
                    s["ignore_reason"] = "short_rest_pulley_adjustment"
                    s["rest_since_prev_sec"] = None
                    s["rest_formatted"] = None
                    continue
        prev_valid = s
    return sets


def _format_time_with_offset(hms: str, day_offset: int) -> str:
    if day_offset > 0:
        return f"{hms} (+{day_offset})"
    return hms


def _day_offset_between(base_date_str: str, target_date_str: str) -> int:
    try:
        d0 = dt.date.fromisoformat(base_date_str)
        d1 = dt.date.fromisoformat(target_date_str)
        return max(0, (d1 - d0).days)
    except ValueError:
        return 0


def _end_date_for_set(s: Dict[str, Any]) -> str:
    end_iso = str(s.get("end_time_iso") or "").strip()
    if len(end_iso) >= 10:
        return end_iso[:10]
    d_str = str(s.get("date") or "")
    s_hms = str(s.get("start_time") or "00:00:00")
    e_hms = str(s.get("end_time") or s_hms)
    if d_str and e_hms < s_hms:
        try:
            return (dt.date.fromisoformat(d_str) + dt.timedelta(days=1)).isoformat()
        except ValueError:
            pass
    return d_str


def group_sessions(
    sets: List[Dict[str, Any]],
    merge_window_sec: float = SESSION_MERGE_WINDOW_SEC,
) -> List[Dict[str, Any]]:
    """
    Group chronological sets into workout sessions using continuous inter-set gap
    (default 60 min / 3600s), allowing workouts to span across midnight (00:00)
    under the session_start date.
    """
    sessions: List[Dict[str, Any]] = []
    current: Optional[Dict[str, Any]] = None
    prev_end_ts: Optional[float] = None

    for s in sets:
        s_ts = _parse_set_epoch(s, "start_time")
        e_ts = _parse_set_epoch(s, "end_time")
        rest = s.get("rest_since_prev_sec")
        gap = (
            (float(s_ts) - float(prev_end_ts))
            if (current is not None and s_ts is not None and prev_end_ts is not None)
            else None
        )
        if current is not None and (
            (gap is not None and 0.0 <= gap <= merge_window_sec)
            or (gap is None and rest is not None and 0.0 <= float(rest) <= merge_window_sec)
        ):
            if gap is not None:
                s["rest_since_prev_sec"] = round(gap, 1)
                s["rest_formatted"] = format_rest_duration(s["rest_since_prev_sec"])
            current["sets"].append(s)
        else:
            s["rest_since_prev_sec"] = None
            s["rest_formatted"] = None
            sid = f"{s['date']}_{str(s['start_time']).replace(':', '')}"
            current = {"session_id": sid, "date": s["date"], "sets": [s]}
            sessions.append(current)
        prev_end_ts = e_ts if e_ts is not None else (s_ts if s_ts is not None else prev_end_ts)

    for sess in sessions:
        ss = sess["sets"]
        filter_short_rest_adjustments(ss)

        # Recalculate rest_since_prev_sec strictly between consecutive non-ignored sets
        prev_valid_end_ts: Optional[float] = None
        for x in ss:
            if x.get("ignored") or x.get("confidence") == "noise":
                x["rest_since_prev_sec"] = None
                x["rest_formatted"] = None
                continue
            xs_ts = _parse_set_epoch(x, "start_time")
            xe_ts = _parse_set_epoch(x, "end_time")
            if prev_valid_end_ts is not None and xs_ts is not None and 0.0 <= (xs_ts - prev_valid_end_ts) <= merge_window_sec:
                r_sec = round(xs_ts - prev_valid_end_ts, 1)
                x["rest_since_prev_sec"] = r_sec
                x["rest_formatted"] = format_rest_duration(r_sec)
            else:
                x["rest_since_prev_sec"] = None
                x["rest_formatted"] = None
            prev_valid_end_ts = xe_ts if xe_ts is not None else (xs_ts if xs_ts is not None else prev_valid_end_ts)

        base_date = sess["date"]
        for x in ss:
            d_off = _day_offset_between(base_date, str(x.get("date") or base_date))
            ed_off = _day_offset_between(base_date, _end_date_for_set(x))
            x["day_offset"] = d_off
            x["end_day_offset"] = ed_off
            x["start_time_display"] = _format_time_with_offset(str(x.get("start_time") or ""), d_off)
            x["end_time_display"] = _format_time_with_offset(str(x.get("end_time") or ""), ed_off)

        active_ss = [x for x in ss if not (x.get("ignored") or x.get("confidence") == "noise")]
        stat_ss = active_ss or ss
        first, last = stat_ss[0], stat_ss[-1]
        sess["start_time"] = first["start_time"]
        sess["end_time"] = last["end_time"]
        sess["end_day_offset"] = int(last.get("end_day_offset") or 0)
        sess["end_time_display"] = _format_time_with_offset(str(last["end_time"]), sess["end_day_offset"])
        sess["set_count"] = len(active_ss) if active_ss else len(ss)
        sess["total_tut_sec"] = round(sum(float(x.get("tut_sec") or 0.0) for x in stat_ss), 1)
        rests = [float(x["rest_since_prev_sec"]) for x in stat_ss if x.get("rest_since_prev_sec") is not None]
        sess["avg_rest_sec"] = round(sum(rests) / len(rests), 1) if rests else None
        clean_drops = [
            float(x.get("rom_dropoff_pct") or 0.0)
            for x in stat_ss
            if x.get("confidence") not in ("mismatch", "uncertain")
        ]
        sess["avg_rom_dropoff_pct"] = round(sum(clean_drops) / len(clean_drops), 1) if clean_drops else 0.0
        f_ts = _parse_set_epoch(first, "start_time")
        l_ts = _parse_set_epoch(last, "end_time")
        if f_ts is not None and l_ts is not None:
            sess["total_session_sec"] = round(max(0.0, l_ts - f_ts), 1)
        else:
            sess["total_session_sec"] = round(sess["total_tut_sec"] + sum(rests), 1)

    sessions.reverse()  # newest first
    return sessions
