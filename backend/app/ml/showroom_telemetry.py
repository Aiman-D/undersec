"""Showroom display telemetry: ingestion, health rules and per-device anomaly scoring.

Each kiosk PC runs ``agents/kiosk_agent.py``, which reads real hardware metrics
(psutil, ``nvidia-smi``, and optional app-reported FPS / touch latency) and POSTs them
to ``/health/showroom/telemetry/{device_id}``. Nothing here is generated.

Status per device:
  * OFFLINE  – no report for ``OFFLINE_AFTER_S``
  * CRITICAL – hard limits (GPU ≥ 88 °C, video signal lost, chassis tamper switch open)
  * WARNING  – soft limits (GPU ≥ 78 °C, touch latency ≥ 35 ms, FPS < 60 % of target,
               CPU or memory ≥ 90 %) or a statistical anomaly (|z| ≥ 3 vs the device's own history)
  * HEALTHY  – otherwise

``anomaly_score`` (0-100) is the largest absolute z-score of any metric against that
device's rolling baseline, scaled ×20 and capped at 100.
"""

from __future__ import annotations

import json
import os
import statistics
import threading
import time
from collections import deque

OFFLINE_AFTER_S = float(os.getenv("TELEMETRY_OFFLINE_AFTER_S", "30"))
HISTORY_POINTS = 120
BASELINE_MIN = 10
DEVICES_FILE = os.getenv("SHOWROOM_DEVICES_FILE", os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "showroom_devices.json"))

NUMERIC_METRICS = ("fps", "gpu_temp_c", "gpu_util_pct", "vram_usage_pct", "cpu_pct", "mem_pct", "cpu_temp_c", "touch_latency_ms", "panel_temp_c")

DIAGNOSTIC_KEYS = (
    "fps",
    "target_fps",
    "frame_time_ms",
    "gpu_temp_c",
    "gpu_util_pct",
    "vram_usage_pct",
    "cpu_pct",
    "mem_pct",
    "disk_pct",
    "cpu_temp_c",
    "panel_temp_c",
    "touch_latency_ms",
    "touch_points_active",
    "signal_lock",
    "chassis_tamper",
    "uptime_s",
)


def _load_devices() -> list[dict]:
    if os.path.exists(DEVICES_FILE):
        with open(DEVICES_FILE) as f:
            return json.load(f)
    return []


SHOWROOM_DISPLAYS = _load_devices()

_lock = threading.Lock()
_latest: dict[str, dict] = {}
_history: dict[str, deque] = {}


def _device_config(device_id: str) -> dict:
    cfg = next((d for d in SHOWROOM_DISPLAYS if d["id"] == device_id), None)
    return cfg or {"id": device_id, "name": device_id, "location": "unregistered", "model": "unknown", "target_fps": 60}


def ingest(device_id: str, metrics: dict, now: float | None = None) -> dict:
    """Store one report from a kiosk agent and return the evaluated record."""
    now = now or time.time()
    clean = {k: metrics.get(k) for k in DIAGNOSTIC_KEYS if metrics.get(k) is not None}
    if clean.get("fps"):
        clean["frame_time_ms"] = round(1000.0 / clean["fps"], 2)
    with _lock:
        hist = _history.setdefault(device_id, deque(maxlen=HISTORY_POINTS))
        record = evaluate(device_id, clean, list(hist), now)
        hist.append({"ts": now, **clean})
        _latest[device_id] = {"ts": now, "metrics": clean}
    return record


def _zscores(current: dict, history: list[dict]) -> dict[str, float]:
    out = {}
    for m in NUMERIC_METRICS:
        series = [h[m] for h in history if isinstance(h.get(m), int | float)]
        if m in current and len(series) >= BASELINE_MIN:
            sd = statistics.pstdev(series)
            if sd > 1e-6:
                out[m] = round((current[m] - statistics.fmean(series)) / sd, 2)
    return out


def evaluate(device_id: str, d: dict, history: list[dict], now: float, reported_at: float | None = None) -> dict:
    cfg = _device_config(device_id)
    target_fps = d.get("target_fps") or cfg.get("target_fps", 60)
    reasons: list[str] = []
    critical = warning = False

    if reported_at is not None and now - reported_at > OFFLINE_AFTER_S:
        status = "OFFLINE"
        reasons.append(f"No telemetry for {int(now - reported_at)} s")
        z = {}
    else:
        if (d.get("gpu_temp_c") or 0) >= 88:
            critical = True
            reasons.append(f"CRITICAL: GPU at {d['gpu_temp_c']} °C (thermal throttling range)")
        if d.get("signal_lock") is False:
            critical = True
            reasons.append("CRITICAL: display video signal lost")
        if d.get("chassis_tamper") == "TRIPPED":
            critical = True
            reasons.append("SECURITY: enclosure tamper switch open")
        if 78 <= (d.get("gpu_temp_c") or 0) < 88:
            warning = True
            reasons.append(f"WARNING: GPU at {d['gpu_temp_c']} °C")
        if (d.get("touch_latency_ms") or 0) >= 35:
            warning = True
            reasons.append(f"WARNING: touch latency {d['touch_latency_ms']} ms")
        if d.get("fps") is not None and d["fps"] < 0.6 * target_fps:
            warning = True
            reasons.append(f"WARNING: rendering at {d['fps']} FPS (target {target_fps})")
        for key, label in (("cpu_pct", "CPU"), ("mem_pct", "memory")):
            if (d.get(key) or 0) >= 90:
                warning = True
                reasons.append(f"WARNING: {label} at {d[key]}%")

        z = _zscores(d, history)
        outliers = {m: v for m, v in z.items() if abs(v) >= 3}
        if outliers:
            warning = True
            reasons.append("ANOMALY: " + ", ".join(f"{m} z={v}" for m, v in outliers.items()))
        status = "CRITICAL" if critical else "WARNING" if warning else "HEALTHY"

    anomaly = min(100.0, round(max((abs(v) for v in z.values()), default=0.0) * 20, 2))
    if status == "CRITICAL":
        anomaly = 100.0

    return {
        **{k: cfg.get(k) for k in ("id", "name", "model", "location", "vehicle_model", "resolution", "gpu_model")},
        "id": device_id,
        "status": status,
        "anomaly_score": anomaly,
        "zscores": z,
        "timestamp": reported_at if reported_at is not None else now,
        "diagnostics": {**{k: None for k in DIAGNOSTIC_KEYS}, **d, "target_fps": target_fps},
        "fault_reasons": reasons,
    }


def _current(device_id: str, now: float) -> dict:
    latest = _latest.get(device_id)
    if latest is None:
        rec = evaluate(device_id, {}, [], now, reported_at=0.0)
        rec["fault_reasons"] = ["Never reported. Start agents/kiosk_agent.py on this display."]
        rec["timestamp"] = None
        return rec
    hist = list(_history.get(device_id, []))[:-1]
    return evaluate(device_id, latest["metrics"], hist, now, reported_at=latest["ts"])


def get_showroom_fleet_telemetry() -> dict:
    now = time.time()
    with _lock:
        ids = [d["id"] for d in SHOWROOM_DISPLAYS] + [i for i in _latest if i not in {d["id"] for d in SHOWROOM_DISPLAYS}]
        devices = [_current(i, now) for i in ids]

    counts = {s.lower(): sum(1 for d in devices if d["status"] == s) for s in ("HEALTHY", "WARNING", "CRITICAL", "OFFLINE")}
    reporting = [d for d in devices if d["status"] != "OFFLINE"]

    def avg(key):
        vals = [d["diagnostics"][key] for d in reporting if isinstance(d["diagnostics"].get(key), int | float)]
        return round(statistics.fmean(vals), 1) if vals else None

    health = 100.0 - 15.0 * counts["warning"] - 35.0 * counts["critical"] - 20.0 * counts["offline"]
    return {
        "timestamp": now,
        "total_displays": len(devices),
        "fleet_health_score": max(0.0, min(100.0, health)) if devices else None,
        "counts": counts,
        "averages": {"avg_fps": avg("fps"), "avg_gpu_temp_c": avg("gpu_temp_c"), "avg_touch_latency_ms": avg("touch_latency_ms")},
        "displays": devices,
    }


def get_display_detail(display_id: str) -> dict:
    now = time.time()
    with _lock:
        latest = _current(display_id, now)
        history = [
            {
                "time": time.strftime("%H:%M:%S", time.localtime(h["ts"])),
                "fps": h.get("fps"),
                "gpu_temp": h.get("gpu_temp_c"),
                "panel_temp": h.get("panel_temp_c"),
                "touch_latency": h.get("touch_latency_ms"),
                "cpu": h.get("cpu_pct"),
            }
            for h in list(_history.get(display_id, []))[-30:]
        ]
    return {"telemetry": latest, "history": history}


def reset() -> None:
    """Clear all stored telemetry (tests)."""
    with _lock:
        _latest.clear()
        _history.clear()
