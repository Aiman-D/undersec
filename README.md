<div align="center">
  <img src="https://img.icons8.com/color/96/000000/shield.png" alt="UnderSec Logo" />
  <h1>UnderSec – 4-Layer Enterprise & Showroom Security Suite</h1>
  <p><b>Track Winner Apr 2026 · Multi-Modal Cyber-Physical Defense Infrastructure</b></p>
  
  <p>
    <img src="https://img.shields.io/badge/Python-3.12-blue?style=for-the-badge&logo=python" alt="Python 3.12">
    <img src="https://img.shields.io/badge/FastAPI-0.104.1-00a393?style=for-the-badge&logo=fastapi" alt="FastAPI">
    <img src="https://img.shields.io/badge/YOLOv8-Computer_Vision-FF9900?style=for-the-badge&logo=opencv" alt="YOLOv8">
    <img src="https://img.shields.io/badge/XGBoost-Machine_Learning-FF5A5F?style=for-the-badge&logo=xgboost" alt="XGBoost">
    <img src="https://img.shields.io/badge/Isolation_Forest-Scikit_Learn-orange?style=for-the-badge" alt="Isolation Forest">
    <img src="https://img.shields.io/badge/React-19-61DAFB?style=for-the-badge&logo=react" alt="React">
    <img src="https://img.shields.io/badge/Ollama-Local_LLM-purple?style=for-the-badge" alt="Ollama">
  </p>
</div>

<br/>

## 🎯 Executive Overview

Modern enterprise and showroom environments face hybrid cyber-physical attack surfaces. Traditional firewalls operate only at network layers (L3/L4) or rely on rigid Web Application Firewall (WAF) regex rules, completely missing obfuscated database exfiltration, physical perimeter tampering, interactive kiosk degradation, and spear-phishing.

**UnderSec** is an end-to-end, 4-layer defense system purpose-built to safeguard enterprise infrastructure and interactive Panasonic vehicle-configurator showroom exhibits through inline AI inference, deep packet inspection, computer vision, and GenAI incident intelligence.

---

## 🛡️ The 4 Defense Layers

```
                                      ┌───────────────────────────────────────────────────────────────┐
                                      │             UnderSec Unified Security Suite                   │
                                      └───────────────────────────────┬───────────────────────────────┘
                                                                      │
            ┌──────────────────────────┬──────────────────────────────┴──────────────────────────────┬──────────────────────────┐
            ▼                          ▼                                                             ▼                          ▼
 ┌──────────────────────┐   ┌──────────────────────┐                                      ┌──────────────────────┐   ┌──────────────────────┐
 │       Layer 1        │   │       Layer 2        │                                      │       Layer 3        │   │       Layer 4        │
 │ PostgreSQL v3 Proxy  │   │  Panasonic Showroom  │                                      │     YOLOv8 CCTV      │   │  XGBoost Extension   │
 │   Wire DPI & AST     │   │  Hardware Telemetry  │                                      │    Zone-Intrusion    │   │  7 URL Heuristics    │
 └──────────┬───────────┘   └──────────┬───────────┘                                      └──────────┬───────────┘   └──────────┬───────────┘
            │                          │                                                             │                          │
            │ Drops SQLi Sockets       │ Monitors 3D FPS, GPU, Touch                                 │ Spatial Perimeter Bounds │ Real-Time Browser Guard
            │                          │                                                             │                          │
            └──────────────────────────┴──────────────────────────────┬──────────────────────────────┴──────────────────────────┘
                                                                      │
                                                                      ▼
                                                    ┌───────────────────────────────────┐
                                                    │   Unified FastAPI + React Hub     │
                                                    │  + Ollama LLM Incident Summarizer │
                                                    └───────────────────────────────────┘
```

### 1. PostgreSQL v3 Wire Protocol TCP Proxy (asyncio)
- **Transparent proxy**: sits between the application and a real PostgreSQL server (`app → :6432 → UPSTREAM_HOST:5432`). Startup, authentication (md5/SCRAM), result sets and errors are relayed byte-for-byte.
- **Inline inspection**: every simple-protocol `Query ('Q')` and extended-protocol `Parse ('P')` message is inspected *before* it is forwarded.
- **Two independent signals** (`backend/app/core/sql_guard.py`, shared with the REST API):
  - **Isolation Forest** (unsupervised) scores an 11-feature vector extracted from the `sqlparse` AST against a baseline of normal application traffic.
  - **AST deep packet inspection** flags stacked statements, DDL/TRUNCATE, `UNION` exfiltration, tautologies (`OR 1=1`, `OR 'a'='a'`), `UPDATE`/`DELETE` without `WHERE`, and inline comments.
  - The stricter verdict wins, and every log records which signal decided (`isolation_forest`, `dpi`, or `both`). Scoring is fully deterministic.
- **Socket drop**: a BLOCKED query never reaches the database. The proxy sends a `FATAL` ErrorResponse (`'E'`) and closes both sockets.

### 2. Showroom Display Hardware Telemetry
- **Kiosk agent** (`agents/kiosk_agent.py`) runs on each display PC and reports real metrics every few seconds: CPU/memory/disk/CPU temperature (psutil), GPU temperature/utilisation/VRAM (`nvidia-smi`), plus FPS, touch latency, video-signal lock and chassis tamper state if the configurator app writes them to a small JSON file.
- **Health rules**: CRITICAL for GPU ≥ 88 °C, lost video signal or an open tamper switch; WARNING for GPU ≥ 78 °C, touch latency ≥ 35 ms, FPS < 60 % of target, or CPU/memory ≥ 90 %; OFFLINE after 30 s of silence.
- **Per-device anomaly detection**: each metric is compared against that display's own rolling baseline; |z| ≥ 3 raises a WARNING even when no fixed limit is crossed.
- Displays are registered in `backend/showroom_devices.json`.

### 3. YOLOv8 CCTV Zone-Intrusion Engine
- **Real video input** from `CCTV_SOURCE`: a webcam index, a video file (looped), or an RTSP/HTTP camera stream.
- **Person detection** with Ultralytics YOLOv8 (COCO class 0, confidence ≥ 0.40).
- **Footprint logic**: each person's ground-contact point (bottom-centre of the box) is tested against zones defined in normalised coordinates, so they work at any resolution (override with `CCTV_ZONES_FILE`).
- **Dwell-aware threat score**: `100 × severity_weight × confidence × min(1, 0.5 + dwell_s/10)`, so a brief, low-confidence detection scores lower than someone standing in a critical zone for 10 seconds.
- `POST /api/cctv/analyze` runs the same engine on an uploaded still image.

### 4. Real-Time XGBoost Chrome Phishing Extension (7 URL Heuristic Features)
- **Trained Machine Learning Model**: Gradient boosted decision tree (`XGBClassifier`) evaluating **7 structural heuristic features**. Retrain on any public labelled URL set (e.g. Kaggle *Malicious URLs*) with `python train_phishing_model.py --dataset urls.csv`, which prints held-out precision/recall and ROC-AUC:
  1. `len_url`: Total URL length
  2. `len_host`: Hostname length
  3. `count_digits`: Total digits in URL
  4. `subdomains`: Subdomain count & depth
  5. `has_ip`: IP address host indicator (`1.0` or `0.0`)
  6. `non_alnum`: Ratio of non-alphanumeric special characters
  7. `path_entropy`: Shannon entropy of the URL path and query parameters
- **Manifest v3 Chrome Extension**: Background service worker inspecting active tabs in real-time, dynamically updating extension badges (`OK`, `WARN`, `DROP`) and providing a companion popup with visual feature breakdowns and sandbox scanning.

### 🤖 GenAI Incident Intelligence (Ollama LLM)
- Cross-correlates multi-layer incident telemetry across database socket drops, showroom hardware degradation, perimeter breaches, and phishing attacks.
- Synthesizes automated executive security briefings and immediate containment recommendations using local LLMs (Ollama `llama3`/`mistral`) with deterministic hybrid fallback.

---

## 🛠️ Tech Stack

| Domain | Technologies |
|---|---|
| **L1 Wire Proxy** | Python 3.12, `asyncio`, `struct`, `sqlparse`, `scikit-learn` (Isolation Forest) |
| **L2 Showroom Telemetry** | Python kiosk agent (psutil, nvidia-smi), FastAPI ingestion, rolling z-score anomaly detection |
| **L3 Vision Engine** | `ultralytics` (YOLOv8), `opencv-python-headless`, PyTorch 2.6 |
| **L4 Client Security** | `xgboost`, Chrome Extension (Manifest v3, Service Worker) |
| **GenAI Intelligence** | Ollama local LLM (`llama3`), background task correlation |
| **Backend API** | FastAPI, SQLAlchemy, SQLite, Pydantic, HTTPX |
| **Frontend** | React 19, Recharts, Lucide Icons, Modern Cyber-Dark CSS |

---

## 🏃 Getting Started

### 1. Backend & Proxy Setup

```bash
cd backend

# Install dependencies
pip install -r requirements.txt

# Start the FastAPI Central Security Gateway
uvicorn main:app --reload --port 8000
```

In a separate terminal, start the proxy in front of your PostgreSQL server:
```bash
cd backend
UPSTREAM_HOST=localhost UPSTREAM_PORT=5432 PROXY_PORT=6432 python tcp_proxy.py
# then point the app (or psql) at the proxy:
psql "host=localhost port=6432 user=app dbname=app sslmode=disable"
```

Optional: real inputs for layers 2 and 3:
```bash
# CCTV: webcam 0, a recorded clip, or an IP camera
export CCTV_SOURCE=0            # or /path/to/showroom.mp4 or rtsp://user:pass@camera/stream

# On each display PC
UNDERSEC_API=http://<gateway>:8000 DEVICE_ID=PAN-CFG-01 python agents/kiosk_agent.py
```

### 2. Frontend React Dashboard

```bash
cd frontend
npm install
npm start
```
*The dashboard opens at `http://localhost:3000`.*

### 3. Chrome Extension Installation

1. Open Google Chrome and navigate to `chrome://extensions/`.
2. Enable **Developer mode** (toggle in top-right corner).
3. Click **Load unpacked** and select the `/extension` directory in this repository.
4. The **UnderSec Phishing Guard** icon will appear in your extensions bar, automatically inspecting active tabs via your local FastAPI engine.

---

## 🧪 Tests & Evaluation

```bash
pytest -q                                   # from the repo root (see pytest.ini)
cd backend && python evaluate_sql_guard.py  # precision/recall of Isolation Forest vs DPI vs combined
```

- **Wire protocol**: the proxy is tested against a fake upstream PostgreSQL. Allowed queries are forwarded and answered by the upstream; blocked queries (simple and extended protocol) never reach it, and the client socket is dropped.
- **SQL guard**: injection patterns are blocked, normal application queries are not, and scoring is deterministic.
- **Telemetry**: offline detection, threshold rules, and z-score anomalies against a device's own baseline.
- **CCTV**: zone mapping, dwell timers and threat scoring on detections; endpoint behaviour with no camera configured.
- **Phishing**: 7-feature extraction and XGBoost inference.

---

## 🛡️ License
MIT License · Built with rigor for the modern enterprise.