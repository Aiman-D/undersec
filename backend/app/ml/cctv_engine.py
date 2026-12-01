"""YOLOv8 CCTV zone-intrusion engine on a real video source.

Frames come from ``CCTV_SOURCE``: a webcam index (``0``), a video file (looped), or an
RTSP/HTTP stream URL. A background thread keeps the latest frame; each analysis runs
YOLOv8 person detection on it, maps every person's ground-contact point (bottom-centre
of the box) into the configured zones, and tracks how long each restricted zone has
been occupied.

Threat score for an occupied zone (0-100) is deterministic:

    score = 100 × severity_weight × detection_confidence × dwell_factor
    dwell_factor = min(1, 0.5 + dwell_seconds / 10)

so a brief, low-confidence detection scores lower than someone standing in a critical
zone for ten seconds. Zones use normalised [0, 1] coordinates so they work at any
resolution, and can be overridden with a JSON file via ``CCTV_ZONES_FILE``.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from dataclasses import dataclass

import cv2
import numpy as np

log = logging.getLogger("undersec.cctv")

CCTV_SOURCE = os.getenv("CCTV_SOURCE", "").strip()
CAMERA_ID = os.getenv("CCTV_CAMERA_ID", "CAM-01")
CONF_THRESHOLD = float(os.getenv("CCTV_CONF", "0.40"))
YOLO_WEIGHTS = os.getenv("YOLO_WEIGHTS", "yolov8n.pt")  # downloaded by ultralytics on first use
ZONES_FILE = os.getenv("CCTV_ZONES_FILE", "")
EMPTY_GRACE_S = 2.0  # zone counts as still occupied through short detection gaps
RESULT_TTL_S = 0.5  # reuse an analysis for this long to bound inference load

SEVERITY_WEIGHT = {"CRITICAL": 1.0, "HIGH": 0.85, "MEDIUM": 0.6, "INFO": 0.0}

DEFAULT_ZONES = [
    {
        "id": "ZONE-01-CONCEPT",
        "name": "Restricted Vehicle Display (Prototype Concept Car)",
        "type": "RESTRICTED",
        "severity": "HIGH",
        "color": (0, 0, 220),
        "coords": [0.48, 0.23, 0.92, 0.88],
        "description": "Cordoned concept vehicle stage.",
    },
    {
        "id": "ZONE-02-PROXY-CORE",
        "name": "UnderSec Gateway & DB Proxy Cabinet",
        "type": "CRITICAL",
        "severity": "CRITICAL",
        "color": (0, 140, 255),
        "coords": [0.06, 0.40, 0.36, 0.94],
        "description": "On-premise database proxy and telemetry aggregator. Tamper-sensitive.",
    },
    {
        "id": "ZONE-03-CONFIGURATOR",
        "name": "Vehicle Configurator Pods",
        "type": "PUBLIC",
        "severity": "INFO",
        "color": (200, 180, 0),
        "coords": [0.08, 0.06, 0.41, 0.33],
        "description": "Public interactive displays.",
    },
]


def load_zones() -> list[dict]:
    if ZONES_FILE and os.path.exists(ZONES_FILE):
        with open(ZONES_FILE) as f:
            return json.load(f)
    return DEFAULT_ZONES


SHOWROOM_ZONES = load_zones()


# ------------------------------------------------------------------ model


def _load_model():
    try:
        from ultralytics import YOLO

        return YOLO(YOLO_WEIGHTS)
    except Exception as e:  # ultralytics/torch missing or weights unavailable
        log.warning("YOLOv8 unavailable: %s", e)
        return None


_model = None
_model_lock = threading.Lock()


def get_model():
    global _model
    with _model_lock:
        if _model is None:
            _model = _load_model()
    return _model


def detect_people(frame: np.ndarray) -> list[dict]:
    """Run YOLOv8 and return person boxes (COCO class 0) above the confidence threshold."""
    model = get_model()
    if model is None:
        return []
    result = model(frame, classes=[0], conf=CONF_THRESHOLD, verbose=False)[0]
    boxes = []
    for b in result.boxes:
        x1, y1, x2, y2 = (int(v) for v in b.xyxy[0].tolist())
        boxes.append({"x": x1, "y": y1, "w": x2 - x1, "h": y2 - y1, "confidence": round(float(b.conf[0]), 3)})
    return boxes


# ---------------------------------------------------------------- capture


class FrameSource:
    """Background reader that always holds the most recent frame from CCTV_SOURCE."""

    def __init__(self, source: str):
        self.source = source
        self.frame: np.ndarray | None = None
        self.frame_ts = 0.0
        self.lock = threading.Lock()
        self.thread: threading.Thread | None = None
        self.error: str | None = None

    def _open(self):
        src = int(self.source) if self.source.isdigit() else self.source
        return cv2.VideoCapture(src)

    def _run(self):
        cap = self._open()
        is_file = os.path.isfile(self.source)
        fps = cap.get(cv2.CAP_PROP_FPS) or 25.0
        while True:
            ok, frame = cap.read()
            if not ok:
                if is_file:  # loop recorded footage
                    cap.set(cv2.CAP_PROP_POS_FRAMES, 0)
                    continue
                self.error = "stream read failed; reconnecting"
                time.sleep(2)
                cap.release()
                cap = self._open()
                continue
            with self.lock:
                self.frame, self.frame_ts, self.error = frame, time.time(), None
            if is_file:
                time.sleep(1.0 / fps)  # play files at real speed

    def start(self):
        if self.thread is None:
            self.thread = threading.Thread(target=self._run, daemon=True, name="cctv-capture")
            self.thread.start()

    def latest(self) -> tuple[np.ndarray | None, float]:
        with self.lock:
            return (None if self.frame is None else self.frame.copy()), self.frame_ts


_source: FrameSource | None = FrameSource(CCTV_SOURCE) if CCTV_SOURCE else None


# ---------------------------------------------------------------- analysis


@dataclass
class ZoneState:
    occupied_since: float | None = None
    last_seen: float = 0.0


_zone_state: dict[str, ZoneState] = {}
_last_result: dict | None = None
_last_frame: np.ndarray | None = None


def zone_px(zone: dict, w: int, h: int) -> tuple[int, int, int, int]:
    x1, y1, x2, y2 = zone["coords"]
    return int(x1 * w), int(y1 * h), int(x2 * w), int(y2 * h)


def point_in_rect(px: float, py: float, rect) -> bool:
    x1, y1, x2, y2 = rect
    return x1 <= px <= x2 and y1 <= py <= y2


def threat_score(severity: str, confidence: float, dwell_s: float) -> float:
    dwell_factor = min(1.0, 0.5 + dwell_s / 10.0)
    return round(100.0 * SEVERITY_WEIGHT.get(severity, 0.0) * confidence * dwell_factor, 2)


def analyze_detections(boxes: list[dict], width: int, height: int, now: float, zones: list[dict] | None = None, state: dict | None = None) -> dict:
    """Pure zone logic: map detections into zones, update dwell timers and score threats."""
    zones = zones if zones is not None else SHOWROOM_ZONES
    state = state if state is not None else _zone_state

    occupants: dict[str, list[dict]] = {z["id"]: [] for z in zones}
    detections = []
    for box in boxes:
        foot = (box["x"] + box["w"] / 2, box["y"] + box["h"])
        zone = next((z for z in zones if point_in_rect(*foot, zone_px(z, width, height))), None)
        restricted = bool(zone) and SEVERITY_WEIGHT.get(zone["severity"], 0) > 0
        if zone:
            occupants[zone["id"]].append(box)
        detections.append(
            {
                **box,
                "zone_id": zone["id"] if zone else None,
                "is_unauthorized": restricted,
                "status": "INTRUSION_DETECTED" if restricted else "NORMAL",
                "label": f"UNAUTHORIZED PERSON [{zone['id']}]" if restricted else f"PERSON [{zone['id'] if zone else 'OPEN'}]",
                "foot_position": [int(foot[0]), int(foot[1])],
            }
        )

    intrusions = []
    for z in zones:
        st = state.setdefault(z["id"], ZoneState())
        people = occupants[z["id"]]
        if people:
            if st.occupied_since is None:
                st.occupied_since = now
            st.last_seen = now
        elif st.occupied_since is not None and now - st.last_seen > EMPTY_GRACE_S:
            st.occupied_since = None

        if people and SEVERITY_WEIGHT.get(z["severity"], 0) > 0:
            dwell = now - (st.occupied_since or now)
            conf = max(p["confidence"] for p in people)
            intrusions.append(
                {
                    "zone_id": z["id"],
                    "zone_name": z["name"],
                    "severity": z["severity"],
                    "people": len(people),
                    "dwell_seconds": round(dwell, 1),
                    "threat_score": threat_score(z["severity"], conf, dwell),
                    "description": z.get("description", ""),
                }
            )

    return {
        "has_breach": bool(intrusions),
        "anomaly_score": max((i["threat_score"] for i in intrusions), default=0.0),
        "intrusions": sorted(intrusions, key=lambda i: -i["threat_score"]),
        "detections": detections,
    }


def _base_result(status: str, now: float, **extra) -> dict:
    return {
        "timestamp": now,
        "camera_id": CAMERA_ID,
        "source": CCTV_SOURCE or None,
        "model": f"Ultralytics YOLOv8 ({os.path.basename(YOLO_WEIGHTS)})",
        "status": status,
        "anomaly_score": 0.0,
        "has_breach": False,
        "intrusions": [],
        "detections": [],
        "active_zones": SHOWROOM_ZONES,
        **extra,
    }


def analyze_frame(frame: np.ndarray, now: float | None = None, state: dict | None = None) -> dict:
    now = now or time.time()
    h, w = frame.shape[:2]
    analysis = analyze_detections(detect_people(frame), w, h, now, state=state)
    return {**_base_result("ALERT" if analysis["has_breach"] else "NORMAL", now, resolution=[w, h]), **analysis}


def analyze_cctv_frame(frame_path: str | None = None) -> dict:
    """Analyse the latest live frame (or a still image at ``frame_path``)."""
    global _last_result, _last_frame
    now = time.time()

    if frame_path:
        frame = cv2.imread(frame_path)
        if frame is None:
            return _base_result("ERROR", now, error=f"could not read {frame_path}")
        return analyze_frame(frame, now, state={})  # stills don't affect live dwell timers

    if _source is None:
        return _base_result("NO_SOURCE", now, error="Set CCTV_SOURCE to a webcam index, video file or RTSP URL.")
    if get_model() is None:
        return _base_result("MODEL_UNAVAILABLE", now, error="Install ultralytics to enable detection.")

    _source.start()
    if _last_result and now - _last_result["timestamp"] < RESULT_TTL_S:
        return _last_result
    frame, ts = _source.latest()
    if frame is None:
        return _base_result("CONNECTING", now, error=_source.error)

    _last_result, _last_frame = analyze_frame(frame, now), frame
    _last_result["frame_age_s"] = round(now - ts, 2)
    return _last_result


# ------------------------------------------------------------------ render


def annotate(frame: np.ndarray, analysis: dict) -> np.ndarray:
    out = frame.copy()
    h, w = out.shape[:2]
    for z in SHOWROOM_ZONES:
        x1, y1, x2, y2 = zone_px(z, w, h)
        cv2.rectangle(out, (x1, y1), (x2, y2), tuple(z.get("color", (200, 200, 200))), 2)
        cv2.putText(out, z["id"], (x1 + 4, y1 + 16), cv2.FONT_HERSHEY_SIMPLEX, 0.45, tuple(z.get("color", (200, 200, 200))), 1)
    for d in analysis["detections"]:
        color = (0, 0, 240) if d["is_unauthorized"] else (0, 220, 80)
        x, y, bw, bh = d["x"], d["y"], d["w"], d["h"]
        cv2.rectangle(out, (x, y), (x + bw, y + bh), color, 2)
        cv2.putText(out, f"{d['label']} {int(d['confidence'] * 100)}%", (x, max(12, y - 6)), cv2.FONT_HERSHEY_SIMPLEX, 0.42, color, 1)
    banner = f"{CAMERA_ID} | {'BREACH' if analysis['has_breach'] else 'SECURE'} | threat {analysis['anomaly_score']}"
    cv2.rectangle(out, (0, 0), (w, 24), (12, 16, 22), -1)
    cv2.putText(out, banner + time.strftime("  %Y-%m-%d %H:%M:%S"), (8, 17), cv2.FONT_HERSHEY_SIMPLEX, 0.5, (0, 0, 255) if analysis["has_breach"] else (0, 220, 80), 1)
    return out


def placeholder_frame(message: str, width: int = 640, height: int = 360) -> np.ndarray:
    frame = np.full((height, width, 3), 18, dtype=np.uint8)
    cv2.putText(frame, message, (20, height // 2), cv2.FONT_HERSHEY_SIMPLEX, 0.6, (160, 180, 200), 1)
    return frame


def get_annotated_jpeg_frame() -> bytes:
    analysis = analyze_cctv_frame()
    if _last_frame is not None and analysis.get("status") in ("ALERT", "NORMAL"):
        frame = annotate(_last_frame, analysis)
    else:
        frame = placeholder_frame(analysis.get("error") or analysis["status"])
    ok, buf = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 85])
    return buf.tobytes() if ok else b""
