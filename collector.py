#!/usr/bin/env python3
"""
Innodigym Omni X1 Pro - Zero-Dependency USB ADB + strace Telemetry Collector & Fatigue Analyzer.

Supports:
  1. Offline replay mode: python collector.py --replay strace_uart.txt
  2. Live wired USB ADB mode (default): python collector.py

Memory-safe streaming design (< 25 MB RSS on 1 GB RAM SBCs like BTT Pi).
Uses Python 3 standard library only.
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
import os
import re
import select
import signal
import statistics
import struct
import subprocess
import sys
import threading
import time
import urllib.request
from collections import deque
from pathlib import Path
from typing import Deque, Dict, List, Optional, Tuple

from telemetry_engine import (
    MICRO_PULL_MIN_REPS,
    MICRO_PULL_MIN_SEC,
    SESSION_MERGE_WINDOW_SEC,
    analyze_set,
    compute_rest_sec,
    is_protected_working_set,
)


# ---------------------------------------------------------------------------
# Protocol Constants
# ---------------------------------------------------------------------------
FRAME_HEADER = 0xF5
FRAME_TAIL = 0xFA
ESCAPE_BYTE = 0xF0
CRC_POLY = 0xA327
CRC_INIT = 0xFFFF

# Regexes for strace output parsing (read-only telemetry)
RE_SYSCALL_HEADER = re.compile(
    r"^(?:\[pid\s+\d+\]\s+|\d+\s+)?(?:(\d{2}:\d{2}:\d{2}\.\d+)\s+)?(?:<\.\.\.\s+)?(read)\(\d+,"
    r"|^(?:\[pid\s+\d+\]\s+|\d+\s+)?(?:(\d{2}:\d{2}:\d{2}\.\d+)\s+)?<\.\.\.\s+(read)\s+resumed>"
)
RE_HEX_LINE = re.compile(r"^\s*\|\s*[0-9a-fA-F]{5}\s+((?:[0-9a-fA-F]{2}\s+){1,16})")

_STOP_REQUESTED = False


def _handle_signal(signum, frame) -> None:
    global _STOP_REQUESTED
    _STOP_REQUESTED = True


# ---------------------------------------------------------------------------
# Minimal .env Loader (No python-dotenv)
# ---------------------------------------------------------------------------
def load_dotenv(env_path: Path) -> None:
    """Load key=value pairs from .env into os.environ if not already set."""
    if not env_path.is_file():
        return
    with env_path.open("r", encoding="utf-8") as f:
        for raw_line in f:
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = val


# ---------------------------------------------------------------------------
# Frame Decoding & CRC-16
# ---------------------------------------------------------------------------
def calc_crc16(data: bytes) -> int:
    crc = CRC_INIT
    for b in data:
        crc ^= b & 0xFF
        for _ in range(8):
            if crc & 1:
                crc = (crc >> 1) ^ CRC_POLY
            else:
                crc >>= 1
    return crc & 0xFFFF


def unescape_frame(raw: bytes) -> bytes:
    """Restore 0xF0-escaped bytes: [0xF0, 0x0X] -> 0xF0 | (x & 0x0F), updating length."""
    if len(raw) < 5:
        return raw
    out = bytearray([raw[0], 0])
    i = 2
    end = len(raw) - 1
    while i < end:
        if raw[i] == ESCAPE_BYTE and (i + 1) < end and raw[i + 1] < ESCAPE_BYTE:
            out.append(ESCAPE_BYTE | (raw[i + 1] & 0x0F))
            i += 2
        else:
            out.append(raw[i])
            i += 1
    out.append(raw[-1])
    out[1] = len(out) & 0xFF
    return bytes(out)


def verify_crc(frame: bytes) -> bool:
    if len(frame) < 6 or frame[0] != FRAME_HEADER or frame[-1] != FRAME_TAIL:
        return False
    expected = calc_crc16(frame[:-3])
    actual = frame[-3] | (frame[-2] << 8)
    return expected == actual


# ---------------------------------------------------------------------------
# Sliding-Window Rep & Fatigue Analyzer (Single Source of Truth: telemetry_engine.py)
# ---------------------------------------------------------------------------


def _get_configured_adb_target() -> str:
    env_val = os.environ.get("ADB_SERIAL", "").strip()
    cfg_path = Path(__file__).resolve().parent / "data" / "config.json"
    if cfg_path.is_file():
        try:
            raw = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                val = str(raw.get("adb_device_ip") or "").strip()
                if val:
                    return val
        except (OSError, json.JSONDecodeError):
            pass
    return env_val


# ---------------------------------------------------------------------------
# Real-Time Set State Machine & Exporter
# ---------------------------------------------------------------------------
_STATUS_LOCK = threading.Lock()
_COLLECTOR_STATUS: Dict[str, object] = {
    "status": "waiting",
    "device_ip": _get_configured_adb_target().split(":")[0],
    "last_set_end_time": None,
    "today_sets": 0,
}


def update_collector_status(
    export_dir: Optional[Path] = None,
    status: Optional[str] = None,
    device_ip: Optional[str] = None,
    last_set_end_time: Optional[str] = None,
    today_sets: Optional[int] = None,
) -> Dict[str, object]:
    with _STATUS_LOCK:
        if status is not None:
            _COLLECTOR_STATUS["status"] = status
        if device_ip is not None:
            _COLLECTOR_STATUS["device_ip"] = device_ip
        if last_set_end_time is not None:
            _COLLECTOR_STATUS["last_set_end_time"] = last_set_end_time
        if today_sets is not None:
            _COLLECTOR_STATUS["today_sets"] = int(today_sets)
        snap = dict(_COLLECTOR_STATUS)
    if export_dir is not None:
        try:
            export_dir.mkdir(parents=True, exist_ok=True)
            (export_dir / "collector_status.json").write_text(
                json.dumps(snap, ensure_ascii=False), encoding="utf-8"
            )
        except OSError:
            pass
    return snap


def get_collector_status(export_dir: Optional[Path] = None) -> Dict[str, object]:
    with _STATUS_LOCK:
        snap = dict(_COLLECTOR_STATUS)
    if export_dir is not None and snap.get("last_set_end_time") is None:
        status_file = export_dir / "collector_status.json"
        if status_file.is_file():
            try:
                disk = json.loads(status_file.read_text(encoding="utf-8"))
                if isinstance(disk, dict):
                    snap["last_set_end_time"] = disk.get("last_set_end_time")
                    if not snap.get("today_sets"):
                        snap["today_sets"] = int(disk.get("today_sets", 0) or 0)
            except (OSError, json.JSONDecodeError, ValueError):
                pass
    return snap


class WorkoutStateMachine:
    def __init__(
        self,
        export_dir: Path,
        start_threshold_mm: int = 60,
        idle_timeout_sec: float = 15.0,
        idle_delta_mm: int = 30,
        peak_prominence_mm: int = 120,
        poll_interval_ms: int = 110,
        raw_dir: Optional[Path] = None,
        record_raw: bool = True,
        overwrite_existing: bool = True,
        raw_retention_days: int = 14,
        raw_flush_every: int = 25,
    ) -> None:
        self.export_dir = export_dir
        self.start_threshold_mm = start_threshold_mm
        self.idle_timeout_sec = idle_timeout_sec
        self.idle_delta_mm = idle_delta_mm
        self.peak_prominence_mm = peak_prominence_mm
        self.poll_interval_sec = poll_interval_ms / 1000.0
        env_raw_dir = os.environ.get("RAW_LOG_DIR", "").strip()
        self.raw_dir = raw_dir or (Path(env_raw_dir) if env_raw_dir else export_dir.parent / "raw")
        self.record_raw = record_raw
        self.overwrite_existing = overwrite_existing
        self.raw_retention_days = max(1, int(raw_retention_days))
        self.raw_flush_every = max(1, int(raw_flush_every))
        self._raw_buf: List[str] = []
        self._raw_buf_date: str = ""

        self.in_set = False
        self.set_counter = 0
        self.current_date_str = ""
        self.min_valid_rom_mm = int(os.environ.get("MIN_VALID_ROM_MM", "100"))
        self.min_valid_tut_sec = float(os.environ.get("MIN_VALID_TUT_SEC", "3.0"))
        self.idle_zero_timeout_sec = float(os.environ.get("IDLE_ZERO_TIMEOUT_SEC", "2.5"))
        self.seen_status_pkt = False
        self.motor_engaged = False
        self.weight_confirmed = False
        self.zero_idle_since: Optional[float] = None
        self.last_set_end_ts: Optional[float] = None
        self.last_set_end_iso: Optional[str] = None
        self.session_set_count = 0
        self.current_session_id: Optional[str] = None
        self.last_set_finalize_wall_ts: Optional[float] = None
        self.auto_triggered_sessions: set = set()
        self.retrigger_sessions: set = set()
        self.autopilot_idle_sec = float(os.environ.get("AUTOPILOT_IDLE_SEC", "300.0"))
        self.l_zero: Optional[int] = None
        self.r_zero: Optional[int] = None
        self.idle_l_buf: Deque[int] = deque(maxlen=15)
        self.idle_r_buf: Deque[int] = deque(maxlen=15)
        self._last_raw_pos: Tuple[int, int] = (0, 0)

        self.set_start_ts: float = 0.0
        self.set_start_dt: Optional[dt.datetime] = None
        self.anchor_pos_mm: int = 0
        self.last_active_ts: float = 0.0
        self.last_active_wall_ts: float = 0.0
        self.samples: List[Tuple[float, int, int, int, int]] = []
        self._synthetic_ts: float = 0.0
        self._last_strace_dt: Optional[dt.datetime] = None
        if self.record_raw:
            self._cleanup_old_raw_logs()
        self._load_existing_today_state()

    def _load_existing_today_state(self) -> None:
        today_str = dt.date.today().isoformat()
        day_dir = self.export_dir / today_str
        if not day_dir.is_dir():
            return
        files = sorted(day_dir.glob("set_*.json"))
        if not files:
            return
        self.current_date_str = today_str
        max_num = 0
        latest_end_ts: Optional[float] = None
        latest_end_iso: Optional[str] = None
        for jf in files:
            try:
                data = json.loads(jf.read_text(encoding="utf-8"))
                if not isinstance(data, dict):
                    continue
                n = int(data.get("set_number", 0) or 0)
                if n > max_num:
                    max_num = n
                ets = data.get("end_timestamp")
                if isinstance(ets, (int, float)) and (latest_end_ts is None or ets > latest_end_ts):
                    latest_end_ts = float(ets)
                    latest_end_iso = data.get("end_time_iso")
            except (OSError, json.JSONDecodeError, ValueError):
                continue
        self.set_counter = max_num or len(files)
        self.last_set_end_ts = latest_end_ts
        self.last_set_end_iso = latest_end_iso
        update_collector_status(
            export_dir=self.export_dir,
            last_set_end_time=latest_end_iso,
            today_sets=self.set_counter,
        )

    def _cleanup_old_raw_logs(self, ref_date: Optional[dt.date] = None) -> int:
        if not self.raw_dir.is_dir():
            return 0
        today = ref_date or dt.date.today()
        cutoff = today - dt.timedelta(days=self.raw_retention_days)
        removed = 0
        for p in self.raw_dir.glob("*.log"):
            try:
                file_date = dt.date.fromisoformat(p.stem)
            except ValueError:
                try:
                    file_date = dt.date.fromtimestamp(p.stat().st_mtime)
                except OSError:
                    continue
            if file_date < cutoff:
                try:
                    p.unlink(missing_ok=True)
                    removed += 1
                except OSError:
                    pass
        return removed

    def flush_raw_log(self) -> None:
        if not self._raw_buf:
            return
        date_str = self._raw_buf_date or dt.date.today().isoformat()
        try:
            self.raw_dir.mkdir(parents=True, exist_ok=True)
            log_path = self.raw_dir / f"{date_str}.log"
            with log_path.open("a", encoding="utf-8") as f:
                f.write("\n".join(self._raw_buf) + "\n")
            self._raw_buf.clear()
        except OSError as exc:
            print(f"[RAW] Failed to flush raw packet log: {exc}", file=sys.stderr)

    def _record_raw_packet(self, op: str, raw_bytes: bytes, ts_dt: dt.datetime) -> None:
        if not self.record_raw:
            return
        date_str = ts_dt.strftime("%Y-%m-%d")
        if self._raw_buf_date and date_str != self._raw_buf_date:
            self.flush_raw_log()
            self._cleanup_old_raw_logs(ts_dt.date())
        self._raw_buf_date = date_str
        line = json.dumps(
            {
                "ts": ts_dt.strftime("%Y-%m-%d %H:%M:%S.%f"),
                "op": op,
                "hex": raw_bytes.hex(),
            },
            separators=(",", ":"),
        )
        self._raw_buf.append(line)
        if len(self._raw_buf) >= self.raw_flush_every:
            self.flush_raw_log()

    def _parse_ts_string(self, ts_str: str) -> Optional[dt.datetime]:
        for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%dT%H:%M:%S.%f", "%Y-%m-%d %H:%M:%S"):
            try:
                return dt.datetime.strptime(ts_str, fmt)
            except ValueError:
                continue
        return None

    def _resolve_raw_ts(self, ts_str: Optional[str]) -> dt.datetime:
        now = dt.datetime.now()
        if not ts_str:
            return now
        parsed = self._parse_ts_string(ts_str)
        if parsed is not None:
            return parsed
        try:
            t_obj = dt.datetime.strptime(ts_str, "%H:%M:%S.%f").time()
            base_date = self._last_strace_dt.date() if self._last_strace_dt is not None else now.date()
            return dt.datetime.combine(base_date, t_obj)
        except ValueError:
            return now

    def _parse_strace_ts(self, ts_str: Optional[str]) -> Tuple[float, dt.datetime]:
        now = dt.datetime.now()
        if ts_str:
            parsed = self._parse_ts_string(ts_str)
            if parsed is not None:
                self._last_strace_dt = parsed
                return parsed.timestamp(), parsed
            t_obj = dt.datetime.strptime(ts_str, "%H:%M:%S.%f").time()
            base_date = self._last_strace_dt.date() if self._last_strace_dt is not None else now.date()
            full_dt = dt.datetime.combine(base_date, t_obj)
            if self._last_strace_dt is not None and (self._last_strace_dt - full_dt).total_seconds() > 43200:
                full_dt = full_dt + dt.timedelta(days=1)
            self._last_strace_dt = full_dt
            return full_dt.timestamp(), full_dt
        # Fallback for strace logs without -tt
        self._synthetic_ts += self.poll_interval_sec
        return self._synthetic_ts, now

    def handle_packet(self, syscall: str, raw_bytes: bytes, ts_str: Optional[str]) -> None:
        if len(raw_bytes) < 6 or raw_bytes[0] != FRAME_HEADER or raw_bytes[-1] != FRAME_TAIL:
            return
        frame = unescape_frame(raw_bytes)
        if not verify_crc(frame):
            return

        cmd = frame[3]

        # Motor -> Host 0x0902 status flag / weight:
        # Only treat as OFF when BOTH status_flag == 0 AND w_raw == 0 (never drop working sets if w_raw is 0/absent while status_flag > 0)
        if syscall == "read" and cmd == 0x09 and len(frame) >= 17 and frame[4] == 0x02:
            self._record_raw_packet("0902", raw_bytes, self._resolve_raw_ts(ts_str))
            self.seen_status_pkt = True
            status_flag = frame[6]
            w_raw = struct.unpack_from(">H", frame, 15)[0]
            prev_engaged = self.motor_engaged
            self.motor_engaged = (status_flag > 0) or (w_raw > 0)
            if w_raw > 0:
                self.weight_confirmed = True
            if prev_engaged and not self.motor_engaged and self.in_set:
                if len(self.samples) > 10:
                    self.finalize_set()
                else:
                    self.in_set = False
                    self.samples.clear()
                    self.weight_confirmed = False
            elif not self.motor_engaged and not self.in_set:
                self.weight_confirmed = False
            return

        # Motor -> Host 0x0914 real-time displacement & velocity telemetry
        if syscall == "read" and cmd == 0x09 and len(frame) >= 31 and frame[4] == 0x14:
            l_pos_raw, l_vel = struct.unpack_from(">hh", frame, 15)
            r_pos_raw, r_vel = struct.unpack_from(">hh", frame, 25)
            ts_sec, ts_dt = self._parse_strace_ts(ts_str)
            self._record_raw_packet("0914", raw_bytes, ts_dt)

            self._last_raw_pos = (l_pos_raw, r_pos_raw)

            if self.l_zero is None or self.r_zero is None:
                self.l_zero = l_pos_raw
                self.r_zero = r_pos_raw

            l_pos = abs(l_pos_raw - self.l_zero)
            r_pos = abs(r_pos_raw - self.r_zero)
            max_pos = max(l_pos, r_pos)

            if not self.in_set:
                # Track standby baseline zero while stationary (low velocity)
                if max_pos < 100 and max(abs(l_vel), abs(r_vel)) < 25:
                    self.idle_l_buf.append(l_pos_raw)
                    self.idle_r_buf.append(r_pos_raw)
                    if len(self.idle_l_buf) == self.idle_l_buf.maxlen:
                        self.l_zero = int(statistics.median(self.idle_l_buf))
                        self.r_zero = int(statistics.median(self.idle_r_buf))

                # Strict Gate: if 0x0902 status packets are observed, require motor_engaged before starting a set
                if self.seen_status_pkt and not self.motor_engaged:
                    return

                trigger_mm = 15 if self.seen_status_pkt else self.start_threshold_mm
                if max_pos > trigger_mm:
                    self.in_set = True
                    self.zero_idle_since = None
                    self.set_start_ts = ts_sec
                    self.set_start_dt = ts_dt
                    self.anchor_pos_mm = max_pos
                    self.last_active_ts = ts_sec
                    self.last_active_wall_ts = time.time()
                    # Include initial 0 mm baseline anchor so Rep 1 concentric excursion is fully captured
                    self.samples = [(0.0, 0, 0, 0, 0), (0.0, l_pos, r_pos, l_vel, r_vel)]
                    print(f"[{ts_dt.strftime('%H:%M:%S')}] Set started (pos={max_pos} mm)")
            else:
                rel_t = round(ts_sec - self.set_start_ts, 3)
                self.samples.append((rel_t, l_pos, r_pos, l_vel, r_vel))

                # Clean Cutoff: if unloaded/returned to resting zero for >= 2.5s, finalize immediately
                if max_pos < 50 and max(abs(l_vel), abs(r_vel)) < 25:
                    if self.zero_idle_since is None:
                        self.zero_idle_since = ts_sec
                    elif (ts_sec - self.zero_idle_since) >= self.idle_zero_timeout_sec and len(self.samples) > 10:
                        self.finalize_set()
                        return
                else:
                    self.zero_idle_since = None

                if abs(max_pos - self.anchor_pos_mm) >= self.idle_delta_mm:
                    self.anchor_pos_mm = max_pos
                    self.last_active_ts = ts_sec
                    self.last_active_wall_ts = time.time()
                elif (ts_sec - self.last_active_ts) >= self.idle_timeout_sec:
                    self.finalize_set()

    def finalize_set(self) -> None:
        self.flush_raw_log()
        if not self.in_set or not self.samples:
            self.in_set = False
            self.samples.clear()
            return

        # Analyze mechanics & fatigue BEFORE creating any files
        analysis = analyze_set(self.samples, self.peak_prominence_mm)
        # Tier 2 Micro-Pull Discard: drop < 6s or < 2 reps試拉雜訊 immediately;
        # When weight field was 0/absent (not confirmed), require >= 3 reps and >= 150mm ROM to filter pulley adjustments without killing real sets.
        # Protected Working Sets (>= 15s and >= 5 reps) are always preserved.
        is_protected = is_protected_working_set(analysis)
        is_micro_pull = (
            float(analysis.get("duration_s") or 0.0) < MICRO_PULL_MIN_SEC
            or int(analysis.get("reps") or 0) < MICRO_PULL_MIN_REPS
        )
        unconfirmed_noise = (
            not self.weight_confirmed
            and (int(analysis.get("reps") or 0) < 3 or int(analysis.get("max_rom_mm") or 0) < 150)
        )
        if not is_protected and (is_micro_pull or unconfirmed_noise or analysis["max_rom_mm"] < 20 or len(self.samples) < 5):
            # Discard micro-pull / zero-movement noise and re-anchor baseline
            self.l_zero, self.r_zero = self._last_raw_pos
            self.idle_l_buf.clear()
            self.idle_r_buf.clear()
            self.in_set = False
            self.zero_idle_since = None
            self.samples.clear()
            self.weight_confirmed = False
            return

        now_dt = self.set_start_dt or dt.datetime.now()
        date_str = now_dt.strftime("%Y-%m-%d")
        if date_str != self.current_date_str:
            self.current_date_str = date_str
            self.set_counter = 0

        self.set_counter += 1
        time_tag = now_dt.strftime("%H%M%S")
        time_hms = now_dt.strftime("%H:%M:%S")

        day_dir = self.export_dir / date_str
        if not self.overwrite_existing and day_dir.is_dir() and any(day_dir.glob(f"set_*_{time_tag}.json")):
            end_ts = round(self.set_start_ts + analysis["duration_s"], 3)
            end_dt = now_dt + dt.timedelta(seconds=analysis["duration_s"])
            self.last_set_end_ts = end_ts
            self.last_set_end_iso = end_dt.isoformat(timespec="seconds")
            print(f"     [SKIP] Existing set preserved for {date_str}/{time_tag} (use --force to overwrite)")
            self.in_set = False
            self.samples.clear()
            self.weight_confirmed = False
            return

        day_dir.mkdir(parents=True, exist_ok=True)

        stem = f"set_{self.set_counter:02d}_{time_tag}"
        csv_path = day_dir / f"{stem}.csv"
        json_path = day_dir / f"{stem}.json"
        summary_path = day_dir / "daily_summary.txt"

        # 1. Write raw curve CSV
        with csv_path.open("w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(["timestamp_s", "left_pos_mm", "right_pos_mm", "left_vel", "right_vel"])
            w.writerows(self.samples)

        # 2. Write structured JSON report
        end_ts = round(self.set_start_ts + analysis["duration_s"], 3)
        end_dt = now_dt + dt.timedelta(seconds=analysis["duration_s"])
        end_hms = end_dt.strftime("%H:%M:%S")
        end_iso = end_dt.isoformat(timespec="seconds")

        rest_since_prev_sec, rest_formatted = compute_rest_sec(
            self.set_start_ts, self.last_set_end_ts, SESSION_MERGE_WINDOW_SEC
        )

        report = {
            "set_id": f"{date_str}/{stem}",
            "set_number": self.set_counter,
            "date": date_str,
            "time": time_hms,
            "start_time": time_hms,
            "end_time": end_hms,
            "start_timestamp": round(self.set_start_ts, 3),
            "end_timestamp": end_ts,
            "start_time_iso": now_dt.isoformat(timespec="seconds"),
            "end_time_iso": end_iso,
            "tut_sec": round(analysis["duration_s"], 1),
            "rest_since_prev_sec": rest_since_prev_sec,
            "rest_formatted": rest_formatted,
            "max_rom_l": analysis["left_max_rom_mm"],
            "max_rom_r": analysis["right_max_rom_mm"],
            "rom_dropoff_pct": analysis["rom_drop_pct"],
            "reference_frame": "back_to_tablet_chest_press",
            **analysis,
        }

        with json_path.open("w", encoding="utf-8") as f:
            json.dump(report, f, indent=2, ensure_ascii=False)

        self.last_set_end_ts = end_ts
        self.last_set_end_iso = end_iso
        if rest_since_prev_sec is None or not self.current_session_id:
            self.session_set_count = 1
            self.current_session_id = f"{date_str}_{time_tag}"
        else:
            self.session_set_count += 1
            # If follow-up sets arrive within the merge window after 5-min Auto-Pilot fired,
            # allow re-triggering so the new sets merge into the same session and re-sync.
            if self.current_session_id in self.auto_triggered_sessions:
                self.auto_triggered_sessions.discard(self.current_session_id)
                self.retrigger_sessions.add(self.current_session_id)
        self.last_set_finalize_wall_ts = time.time()
        update_collector_status(
            export_dir=self.export_dir,
            last_set_end_time=end_iso,
            today_sets=self.set_counter,
        )

        # 3. Append daily summary line
        diag_short = "NEAR FAILURE" if analysis["diagnosis"].startswith("NEAR FAILURE") else "CLEAN"
        summary_line = (
            f"[{time_hms}] Set {self.set_counter} | "
            f"{analysis['reps']} reps | {analysis['duration_s']:.1f}s | "
            f"ROM: {analysis['max_rom_mm']}mm (L:{analysis['left_max_rom_mm']} R:{analysis['right_max_rom_mm']}) | "
            f"ROM Drop: {analysis['rom_drop_pct']:+.1f}% | {diag_short}"
        )
        with summary_path.open("a", encoding="utf-8") as f:
            f.write(summary_line + "\n")

        print(f"  -> {summary_line}")
        print(f"     Diagnosis: {analysis['diagnosis']}")
        print(f"     Saved: {csv_path.name}, {json_path.name}")

        self.in_set = False
        self.samples.clear()
        self.weight_confirmed = False

    def check_end_of_session_trigger(self) -> None:
        if (
            self.in_set
            or not self.current_session_id
            or self.current_session_id in self.auto_triggered_sessions
            or self.last_set_finalize_wall_ts is None
        ):
            return
        if (time.time() - self.last_set_finalize_wall_ts) < self.autopilot_idle_sec:
            return
        sid = self.current_session_id
        self.auto_triggered_sessions.add(sid)
        is_retrigger = sid in self.retrigger_sessions
        self.retrigger_sessions.discard(sid)
        if self.session_set_count < 3:
            return
        port = int(os.environ.get("PORT", "8787"))
        url = f"http://127.0.0.1:{port}/api/telemetry/sessions/{sid}/auto-pipeline"
        payload = b'{"force":true}' if is_retrigger else b'{"force":false}'

        def _fire() -> None:
            try:
                req = urllib.request.Request(
                    url,
                    data=payload,
                    method="POST",
                    headers={"Content-Type": "application/json"},
                )
                with urllib.request.urlopen(req, timeout=120.0) as resp:
                    print(f"[Auto-Pipeline] Triggered for {sid}: HTTP {resp.status}")
            except Exception as exc:
                print(f"[Auto-Pipeline] Trigger failed for {sid}: {exc}", file=sys.stderr)

        threading.Thread(target=_fire, name=f"autopilot-{sid}", daemon=True).start()


# ---------------------------------------------------------------------------
# Streaming Strace Line Processor
# ---------------------------------------------------------------------------
def process_strace_stream(
    line_iter,
    sm: WorkoutStateMachine,
    stop_event: Optional[threading.Event] = None,
    live_select: bool = False,
) -> None:
    current_syscall: Optional[str] = None
    current_ts: Optional[str] = None
    hex_buf: List[int] = []

    def _should_stop() -> bool:
        return _STOP_REQUESTED or (stop_event is not None and stop_event.is_set())

    def flush_block() -> None:
        nonlocal hex_buf
        if current_syscall and hex_buf:
            sm.handle_packet(current_syscall, bytes(hex_buf), current_ts)
        hex_buf = []

    def handle_line(line: str) -> None:
        nonlocal current_syscall, current_ts
        m_hex = RE_HEX_LINE.match(line)
        if m_hex and current_syscall is not None:
            hex_buf.extend(int(b, 16) for b in m_hex.group(1).split())
            return

        m_hdr = RE_SYSCALL_HEADER.match(line)
        if m_hdr:
            flush_block()
            current_ts = m_hdr.group(1) or m_hdr.group(3)
            current_syscall = m_hdr.group(2) or m_hdr.group(4)
        elif line.strip():
            flush_block()
            current_syscall = None

    if live_select and os.name != "nt" and hasattr(line_iter, "fileno"):
        fd = line_iter.fileno()
        buf = b""
        while not _should_stop():
            ready, _, _ = select.select([fd], [], [], 1.0)
            if not ready:
                if sm.in_set and (time.time() - sm.last_active_wall_ts) >= sm.idle_timeout_sec:
                    flush_block()
                    current_syscall = None
                    sm.finalize_set()
                sm.check_end_of_session_trigger()
                continue
            chunk = os.read(fd, 4096)
            if not chunk:
                break
            buf += chunk
            while b"\n" in buf:
                raw_line, buf = buf.split(b"\n", 1)
                handle_line(raw_line.decode("utf-8", errors="ignore"))
        if buf:
            handle_line(buf.decode("utf-8", errors="ignore"))
    else:
        for line in line_iter:
            if _should_stop():
                break
            handle_line(line)

    flush_block()


# ---------------------------------------------------------------------------
# Wired USB ADB Helper Functions
# ---------------------------------------------------------------------------
def run_adb(adb_bin: str, args: List[str], timeout: float = 5.0) -> str:
    res = subprocess.run(
        [adb_bin, *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="ignore",
        timeout=timeout,
    )
    return res.stdout.strip()


def find_usb_device(adb_bin: str) -> Optional[str]:
    target = _get_configured_adb_target()
    try:
        out = run_adb(adb_bin, ["devices"], timeout=5.0)
    except Exception:
        out = ""
    for line in out.splitlines()[1:]:
        parts = line.strip().split()
        if len(parts) >= 2 and parts[1] == "device":
            if not target or parts[0] == target:
                return parts[0]
    if not target:
        return None
    try:
        run_adb(adb_bin, ["connect", target], timeout=5.0)
        out = run_adb(adb_bin, ["devices"], timeout=5.0)
        for line in out.splitlines()[1:]:
            parts = line.strip().split()
            if len(parts) >= 2 and parts[1] == "device" and parts[0] == target:
                return target
    except Exception:
        pass
    return None


def find_uart_tid(adb_bin: str, serial: str, pkg: str, target_dev: str, fd_num: int) -> Optional[Tuple[str, int]]:
    try:
        pid_out = run_adb(adb_bin, ["-s", serial, "shell", f"pidof {pkg}"], timeout=5.0)
    except Exception:
        return None
    if not pid_out:
        return None
    pid = pid_out.split()[0]

    # Dynamically discover current FD number and thread ID pointing to target_dev
    cmd = (
        f"su 0 sh -c 'for fd in /proc/{pid}/fd/*; do "
        f"l=$(readlink $fd 2>/dev/null); "
        f"case \"$l\" in *{target_dev}*) f=$(basename $fd); "
        f"for p in /proc/{pid}/task/*; do "
        f"if [ \"$(readlink $p/fd/$f 2>/dev/null)\" = \"$l\" ]; then echo $(basename $p) $f; exit 0; fi; "
        f"done; echo {pid} $f; exit 0;; esac; "
        f"done'"
    )
    try:
        res = run_adb(adb_bin, ["-s", serial, "shell", cmd], timeout=5.0).strip().split()
    except Exception:
        return None
    if len(res) == 2 and res[0].isdigit() and res[1].isdigit():
        return res[0], int(res[1])
    return None


def _sleep_interruptible(seconds: float, stop_event: Optional[threading.Event]) -> None:
    if stop_event is not None:
        stop_event.wait(seconds)
    else:
        time.sleep(seconds)


def run_adb_live_loop(
    adb_bin: str,
    sm: WorkoutStateMachine,
    pkg: str,
    dev_node: str,
    fd_num: int,
    stop_event: Optional[threading.Event] = None,
) -> None:
    def _should_stop() -> bool:
        return _STOP_REQUESTED or (stop_event is not None and stop_event.is_set())

    print(f"[ADB] Waiting for wireless ADB device ({pkg} -> {dev_node}, FD {fd_num})...")
    target_ip = _get_configured_adb_target().split(":")[0]
    update_collector_status(export_dir=sm.export_dir, status="waiting", device_ip=target_ip)
    while not _should_stop():
        sm.check_end_of_session_trigger()
        target_ip = _get_configured_adb_target().split(":")[0]
        serial = find_usb_device(adb_bin)
        if not serial:
            update_collector_status(export_dir=sm.export_dir, status="waiting", device_ip=target_ip)
            _sleep_interruptible(3.0, stop_event)
            continue

        res = find_uart_tid(adb_bin, serial, pkg, dev_node, fd_num)
        if not res:
            update_collector_status(export_dir=sm.export_dir, status="waiting", device_ip=serial.split(":")[0])
            _sleep_interruptible(2.0, stop_event)
            continue
        tid, fd_num = res

        print(f"[ADB] Attached to device={serial}, UART_TID={tid}, FD={fd_num}")
        update_collector_status(export_dir=sm.export_dir, status="attached", device_ip=serial.split(":")[0])
        strace_cmd = (
            f"su 0 strace -f -tt -p {tid} -e trace=read "
            f"-e read={fd_num} -s 256"
        )
        proc = None
        try:
            proc = subprocess.Popen(
                [adb_bin, "-s", serial, "shell", strace_cmd],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="ignore",
                bufsize=1,
            )
            assert proc.stdout is not None
            process_strace_stream(proc.stdout, sm, stop_event=stop_event, live_select=True)
        except Exception as exc:
            print(f"[ADB] Stream error (will retry): {exc}", file=sys.stderr)
        finally:
            update_collector_status(export_dir=sm.export_dir, status="waiting", device_ip=serial.split(":")[0])
            if proc is not None and proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
            if sm.in_set:
                sm.finalize_set()
            sm.flush_raw_log()

        if not _should_stop():
            print("[ADB] Stream ended/disconnected. Reconnecting in 3s...")
            _sleep_interruptible(3.0, stop_event)


def build_state_machine_from_env(
    base_dir: Path,
    export_dir: Optional[Path] = None,
    record_raw: bool = True,
    overwrite_existing: bool = True,
) -> Tuple[WorkoutStateMachine, Path, str]:
    load_dotenv(base_dir / ".env")
    resolved_export_dir = export_dir or Path(
        os.environ.get("EXPORT_DIR", str(base_dir / "data" / "telemetry"))
    )
    start_threshold_mm = int(os.environ.get("START_THRESHOLD_MM", "60"))
    idle_timeout_sec = float(os.environ.get("IDLE_TIMEOUT_SEC", "15"))
    idle_delta_mm = int(os.environ.get("IDLE_DELTA_MM", "30"))
    peak_prominence_mm = int(os.environ.get("PEAK_PROMINENCE_MM", "120"))
    poll_interval_ms = int(os.environ.get("POLL_INTERVAL_MS", "110"))
    adb_bin = os.environ.get("ADB_PATH", "adb")

    sm = WorkoutStateMachine(
        export_dir=resolved_export_dir,
        start_threshold_mm=start_threshold_mm,
        idle_timeout_sec=idle_timeout_sec,
        idle_delta_mm=idle_delta_mm,
        peak_prominence_mm=peak_prominence_mm,
        poll_interval_ms=poll_interval_ms,
        record_raw=record_raw,
        overwrite_existing=overwrite_existing,
    )
    return sm, resolved_export_dir, adb_bin


def replay_raw_log(log_path: Path, sm: WorkoutStateMachine) -> int:
    count = 0
    with log_path.open("r", encoding="utf-8", errors="ignore") as f:
        for line in f:
            raw_line = line.strip()
            if not raw_line:
                continue
            try:
                rec = json.loads(raw_line)
            except json.JSONDecodeError:
                continue
            if not isinstance(rec, dict):
                continue
            hex_payload = rec.get("hex")
            if not isinstance(hex_payload, str) or not hex_payload:
                continue
            try:
                raw_bytes = bytes.fromhex(hex_payload)
            except ValueError:
                continue
            ts_str = rec.get("ts") if isinstance(rec.get("ts"), str) else None
            sm.handle_packet("read", raw_bytes, ts_str)
            count += 1
    if sm.in_set:
        sm.finalize_set()
    return count


def _is_raw_jsonl_log(path: Path) -> bool:
    if path.suffix.lower() == ".log":
        return True
    try:
        with path.open("r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                s = line.strip()
                if s:
                    return s.startswith("{")
    except OSError:
        pass
    return False


def run_collector_background(
    export_dir: Optional[Path] = None,
    stop_event: Optional[threading.Event] = None,
) -> None:
    """Safe daemon-thread entry point for server.py lifecycle integration."""
    base_dir = Path(__file__).resolve().parent
    sm, resolved_export_dir, adb_bin = build_state_machine_from_env(base_dir, export_dir=export_dir)
    resolved_export_dir.mkdir(parents=True, exist_ok=True)
    while not (_STOP_REQUESTED or (stop_event is not None and stop_event.is_set())):
        try:
            run_adb_live_loop(
                adb_bin,
                sm,
                pkg="com.jp.imrun",
                dev_node="/dev/ttyS4",
                fd_num=141,
                stop_event=stop_event,
            )
        except Exception as exc:
            print(f"[ADB] Collector error (retrying in 5s): {exc}", file=sys.stderr)
            _sleep_interruptible(5.0, stop_event)


# ---------------------------------------------------------------------------
# Entry Point
# ---------------------------------------------------------------------------
def main() -> int:
    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)

    base_dir = Path(__file__).resolve().parent

    parser = argparse.ArgumentParser(
        description="Innodigym Omni X1 Pro ADB+strace collector & fatigue analyzer."
    )
    parser.add_argument(
        "--replay",
        type=Path,
        default=None,
        help="Offline replay mode: path to raw packet log (.log) or strace log (.txt)",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Overwrite existing set files during --replay",
    )
    args = parser.parse_args()

    is_replay = args.replay is not None
    sm, export_dir, adb_bin = build_state_machine_from_env(
        base_dir,
        record_raw=not is_replay,
        overwrite_existing=(args.force if is_replay else True),
    )

    if args.replay is not None:
        if not args.replay.is_file():
            print(f"[ERROR] Replay file not found: {args.replay}", file=sys.stderr)
            return 1
        print(f"[REPLAY] Reading {args.replay} -> exporting to {export_dir} (force={args.force})")
        if _is_raw_jsonl_log(args.replay):
            pkt_count = replay_raw_log(args.replay, sm)
            print(f"[REPLAY] Replayed {pkt_count} raw packets.")
        else:
            with args.replay.open("r", encoding="utf-8", errors="ignore") as f:
                process_strace_stream(f, sm)
            if sm.in_set:
                sm.finalize_set()
        print("[REPLAY] Done.")
        return 0

    run_adb_live_loop(adb_bin, sm, pkg="com.jp.imrun", dev_node="/dev/ttyS4", fd_num=141)
    return 0


if __name__ == "__main__":
    sys.exit(main())
