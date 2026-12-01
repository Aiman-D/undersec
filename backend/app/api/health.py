import os
import time
from typing import Optional

import psutil
from fastapi import APIRouter, Header, HTTPException
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel

from app.ml.showroom_telemetry import get_display_detail, get_showroom_fleet_telemetry, ingest

router = APIRouter()


class TelemetryReport(BaseModel):
    """Metrics posted by agents/kiosk_agent.py. Every field is optional; send what the kiosk can measure."""

    fps: Optional[float] = None
    target_fps: Optional[float] = None
    gpu_temp_c: Optional[float] = None
    gpu_util_pct: Optional[float] = None
    vram_usage_pct: Optional[float] = None
    cpu_pct: Optional[float] = None
    mem_pct: Optional[float] = None
    disk_pct: Optional[float] = None
    cpu_temp_c: Optional[float] = None
    panel_temp_c: Optional[float] = None
    touch_latency_ms: Optional[float] = None
    touch_points_active: Optional[int] = None
    signal_lock: Optional[bool] = None
    chassis_tamper: Optional[str] = None  # CLOSED | TRIPPED
    uptime_s: Optional[float] = None


@router.post("/showroom/telemetry/{device_id}")
async def report_telemetry(device_id: str, report: TelemetryReport, x_agent_token: Optional[str] = Header(default=None)):
    """Ingest one telemetry sample from a showroom kiosk agent."""
    expected = os.getenv("TELEMETRY_TOKEN")
    if expected and x_agent_token != expected:
        raise HTTPException(status_code=401, detail="Invalid agent token")
    return await run_in_threadpool(ingest, device_id, report.model_dump(exclude_none=True))


@router.get("/showroom/fleet")
async def get_showroom_fleet():
    """Latest health for every registered showroom display."""
    return await run_in_threadpool(get_showroom_fleet_telemetry)


@router.get("/showroom/display/{display_id}")
async def get_display(display_id: str):
    """Latest diagnostics and recent history for one display."""
    return await run_in_threadpool(get_display_detail, display_id)


@router.get("/metrics")
def get_system_metrics():
    """Host system compute resource metrics."""
    cpu = psutil.cpu_percent(interval=0.05)
    memory = psutil.virtual_memory()
    disk = psutil.disk_usage('/')
    net = psutil.net_io_counters()

    anomaly_score = max(0.0, (cpu - 50) * 1.5) if cpu > 50 else (cpu * 0.5)
    
    return {
        "cpu_usage": cpu,
        "memory_usage": memory.percent,
        "disk_usage": disk.percent,
        "bytes_sent": net.bytes_sent,
        "bytes_recv": net.bytes_recv,
        "anomaly_score": round(anomaly_score, 2),
        "status": "WARNING" if cpu > 85 or memory.percent > 90 else "HEALTHY",
        "timestamp": time.time()
    }
