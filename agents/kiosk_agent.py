"""UnderSec kiosk telemetry agent. Run one on every showroom display PC.

Collects real metrics every few seconds and POSTs them to the UnderSec API:

* CPU / memory / disk / uptime and CPU temperature  – psutil
* GPU temperature, utilisation and VRAM               – ``nvidia-smi`` (skipped if absent)
* FPS, touch latency, touch points, video signal,
  chassis tamper switch                               – read from APP_METRICS_FILE, a small JSON
                                                         file the configurator app (or a GPIO
                                                         helper) keeps up to date. Optional.

    UNDERSEC_API=http://gateway:8000 DEVICE_ID=PAN-CFG-01 \
    APP_METRICS_FILE=/var/run/configurator/metrics.json python kiosk_agent.py
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time

import psutil
import requests

API = os.getenv("UNDERSEC_API", "http://localhost:8000").rstrip("/")
DEVICE_ID = os.getenv("DEVICE_ID", os.uname().nodename if hasattr(os, "uname") else "kiosk")
INTERVAL_S = float(os.getenv("INTERVAL_S", "5"))
APP_METRICS_FILE = os.getenv("APP_METRICS_FILE", "")
TOKEN = os.getenv("TELEMETRY_TOKEN", "")
APP_KEYS = ("fps", "target_fps", "touch_latency_ms", "touch_points_active", "signal_lock", "chassis_tamper", "panel_temp_c")


def cpu_temperature() -> float | None:
    try:
        temps = psutil.sensors_temperatures()
    except (AttributeError, OSError):
        return None
    for key in ("coretemp", "k10temp", "cpu_thermal", "acpitz"):
        if temps.get(key):
            return round(max(t.current for t in temps[key]), 1)
    return None


def gpu_metrics() -> dict:
    if not shutil.which("nvidia-smi"):
        return {}
    try:
        out = subprocess.run(
            ["nvidia-smi", "--query-gpu=temperature.gpu,utilization.gpu,memory.used,memory.total", "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=3, check=True,
        ).stdout.strip().splitlines()[0]
        temp, util, used, total = (float(x) for x in out.split(","))
        return {"gpu_temp_c": temp, "gpu_util_pct": util, "vram_usage_pct": round(100 * used / total, 1)}
    except (subprocess.SubprocessError, ValueError, IndexError, ZeroDivisionError):
        return {}


def app_metrics() -> dict:
    if not APP_METRICS_FILE:
        return {}
    try:
        with open(APP_METRICS_FILE) as f:
            data = json.load(f)
        return {k: data[k] for k in APP_KEYS if k in data}
    except (OSError, json.JSONDecodeError):
        return {}


def sample() -> dict:
    m = {
        "cpu_pct": psutil.cpu_percent(interval=0.5),
        "mem_pct": psutil.virtual_memory().percent,
        "disk_pct": psutil.disk_usage("/").percent,
        "uptime_s": round(time.time() - psutil.boot_time()),
        "cpu_temp_c": cpu_temperature(),
        **gpu_metrics(),
        **app_metrics(),
    }
    return {k: v for k, v in m.items() if v is not None}


def main() -> None:
    url = f"{API}/api/health/showroom/telemetry/{DEVICE_ID}"
    headers = {"X-Agent-Token": TOKEN} if TOKEN else {}
    print(f"[kiosk-agent] {DEVICE_ID} -> {url} every {INTERVAL_S}s")
    while True:
        payload = sample()
        try:
            r = requests.post(url, json=payload, headers=headers, timeout=5)
            r.raise_for_status()
            rec = r.json()
            if rec.get("status") != "HEALTHY":
                print(f"[kiosk-agent] {rec['status']}: {'; '.join(rec.get('fault_reasons', []))}")
        except requests.RequestException as e:
            print(f"[kiosk-agent] report failed: {e}")
        time.sleep(INTERVAL_S)


if __name__ == "__main__":
    main()
