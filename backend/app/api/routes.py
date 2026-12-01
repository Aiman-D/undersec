from fastapi import APIRouter, Depends, HTTPException, BackgroundTasks
from sqlalchemy.orm import Session
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel
from typing import Optional, List
import time
import requests

from app.db.database import get_db, SessionLocal
from app.db.models import QueryLog, Alert, SystemSettings
from app.core.sql_guard import DEFAULT_THRESHOLD, inspect_query
from app.genai.explainer import generate_explanation, summarize_incidents_with_ollama, OLLAMA_URL, MODEL_NAME
from app.ml.showroom_telemetry import get_showroom_fleet_telemetry
from app.ml.cctv_engine import analyze_cctv_frame
from app.api.phishing import RECENT_SCANS

router = APIRouter()

def get_setting(db: Session, key: str, default: float) -> float:
    setting = db.query(SystemSettings).filter(SystemSettings.setting_key == key).first()
    if not setting:
        setting = SystemSettings(setting_key=key, setting_value=default)
        db.add(setting)
        db.commit()
    return setting.setting_value

def set_setting(db: Session, key: str, value: float):
    setting = db.query(SystemSettings).filter(SystemSettings.setting_key == key).first()
    if not setting:
        setting = SystemSettings(setting_key=key, setting_value=value)
        db.add(setting)
    else:
        setting.setting_value = value
    db.commit()

class QueryRequest(BaseModel):
    query: str
    user: str = "app_user"

class ProxyLogRequest(BaseModel):
    query: str
    user: str
    verdict: dict

class IncidentSummarizeRequest(BaseModel):
    incidents: Optional[List[dict]] = None

# Background task for GenAI query explanation
def process_alert_background(query: str, verdict: dict, user: str, log_entry_id: int):
    db = SessionLocal()
    try:
        explanation = generate_explanation(query=query, score=verdict["score"], user=user, features=verdict["features"])
        if verdict.get("findings"):
            rules = "; ".join(f"{f['rule']} ({f['severity']}): {f['detail']}" for f in verdict["findings"])
            explanation = f"{explanation}\nDPI findings: {rules}"
        db.add(Alert(query_id=log_entry_id, risk_level=verdict["level"], explanation=explanation))
        db.commit()
    finally:
        db.close()


def save_query_log(db: Session, query: str, user: str, verdict: dict, source: str) -> int:
    log_entry = QueryLog(
        query_text=query,
        db_user=user,
        query_type=verdict["q_type"],
        anomaly_score=verdict["score"],
        status=verdict["status"],
        execution_time=verdict["inspection_ms"],
        decided_by=verdict["decided_by"],
        findings=",".join(f["rule"] for f in verdict.get("findings", [])),
        source=source,
    )
    db.add(log_entry)
    db.commit()
    db.refresh(log_entry)
    return log_entry.id


@router.post("/query")
async def process_query(req: QueryRequest, background_tasks: BackgroundTasks, db: Session = Depends(get_db)):
    """Inspect a SQL query with the same engine the TCP proxy uses (Isolation Forest + AST DPI)."""
    threshold = await run_in_threadpool(get_setting, db, "ml_block_threshold", DEFAULT_THRESHOLD)
    verdict = (await run_in_threadpool(inspect_query, req.query, req.user, threshold)).to_dict()
    log_id = await run_in_threadpool(save_query_log, db, req.query, req.user, verdict, "api")

    if verdict["status"] in ("BLOCKED", "FLAGGED"):
        background_tasks.add_task(process_alert_background, req.query, verdict, req.user, log_id)

    return {
        "id": log_id,
        "status": verdict["status"],
        "risk_level": verdict["level"],
        "score": verdict["score"],
        "ml_status": verdict["ml_status"],
        "decided_by": verdict["decided_by"],
        "findings": verdict["findings"],
        "execution_time_ms": verdict["inspection_ms"],
    }


@router.post("/log_proxy_query")
async def log_proxy_query(req: ProxyLogRequest, background_tasks: BackgroundTasks, db: Session = Depends(get_db)):
    """Called by the TCP proxy (fire-and-forget) after it has already allowed or dropped a query."""
    verdict = req.verdict
    log_id = await run_in_threadpool(save_query_log, db, req.query, req.user, verdict, "proxy")
    if verdict["status"] in ("BLOCKED", "FLAGGED"):
        background_tasks.add_task(process_alert_background, req.query, verdict, req.user, log_id)
    return {"status": "logged", "id": log_id}

@router.get("/activity")
async def get_activity(limit: int = 50, db: Session = Depends(get_db)):
    def fetch():
        return db.query(QueryLog).order_by(QueryLog.timestamp.desc()).limit(limit).all()
    return await run_in_threadpool(fetch)

@router.get("/alerts")
async def get_alerts(limit: int = 50, db: Session = Depends(get_db)):
    def fetch():
        return db.query(Alert).order_by(Alert.created_at.desc()).limit(limit).all()
    return await run_in_threadpool(fetch)

@router.get("/settings")
async def get_settings_route(db: Session = Depends(get_db)):
    def fetch():
        return {
            "ml_block_threshold": get_setting(db, "ml_block_threshold", -0.05),
            "medium_rule_score": get_setting(db, "medium_rule_score", -0.0450)
        }
    return await run_in_threadpool(fetch)

@router.put("/settings")
async def update_settings(new_settings: dict, db: Session = Depends(get_db)):
    def update():
        for k, v in new_settings.items():
            set_setting(db, k, v)
        return new_settings
    return await run_in_threadpool(update)

def collect_active_incidents(db: Session) -> list:
    """Collects multi-layer security incidents across all 4 UnderSec security layers."""
    incidents = []
    
    # 1. Layer 1: Recent Database DPI Alerts
    alerts = db.query(Alert).order_by(Alert.created_at.desc()).limit(5).all()
    for a in alerts:
        query_log = db.query(QueryLog).filter(QueryLog.id == a.query_id).first()
        incidents.append({
            "layer": "Layer 1 - Database Proxy",
            "type": "SQLi Injection Socket Drop",
            "severity": a.risk_level or "HIGH RISK",
            "timestamp": str(a.created_at),
            "detail": query_log.query_text if query_log else "Malicious SQL Payload",
            "explanation": a.explanation
        })
        
    # 2. Layer 2: Panasonic Showroom Hardware Diagnostics
    try:
        fleet = get_showroom_fleet_telemetry()
        for d in fleet.get("displays", []):
            if d.get("status") in ["WARNING", "CRITICAL"]:
                incidents.append({
                    "layer": "Layer 2 - Panasonic Showroom Telemetry",
                    "type": "Interactive Display Hardware Anomaly",
                    "severity": d["status"],
                    "timestamp": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(d.get("timestamp", time.time()))),
                    "detail": f"{d['name']} ({d['id']}) - {', '.join(d.get('fault_reasons', ['Anomaly detected']))}",
                    "diagnostics": d.get("diagnostics")
                })
    except Exception as e:
        print(f"Error collecting showroom incidents: {e}")
        
    # 3. Layer 3: YOLOv8 CCTV Zone Intrusions
    try:
        cctv = analyze_cctv_frame()
        if cctv.get("has_breach"):
            for intr in cctv.get("intrusions", []):
                incidents.append({
                    "layer": "Layer 3 - YOLOv8 CCTV Engine",
                    "type": "Perimeter Zone Intrusion",
                    "severity": intr.get("severity", "HIGH"),
                    "timestamp": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(cctv.get("timestamp", time.time()))),
                    "detail": f"Unauthorized entry into {intr.get('zone_name')} (Anomaly Score: {intr.get('threat_score')})"
                })
    except Exception as e:
        print(f"Error collecting CCTV incidents: {e}")
        
    # 4. Layer 4: Real-time XGBoost Chrome Phishing Extension Scans
    for p in RECENT_SCANS[:5]:
        if p.get("status") in ["BLOCKED", "FLAGGED"]:
            incidents.append({
                "layer": "Layer 4 - XGBoost Phishing Guard",
                "type": "Phishing Credential Harvester",
                "severity": p.get("level", "HIGH RISK"),
                "timestamp": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(p.get("timestamp", time.time()))),
                "detail": f"URL {p['url']} scored {p['score']}% threat probability by XGBoost 7-feature model.",
                "reasons": p.get("reasons")
            })
            
    return incidents

@router.get("/incidents/summary")
async def get_incident_summary(db: Session = Depends(get_db)):
    """Returns an executive AI incident briefing correlating all 4 UnderSec security layers via Ollama LLM."""
    incidents = await run_in_threadpool(collect_active_incidents, db)
    summary = await run_in_threadpool(summarize_incidents_with_ollama, incidents)
    return {
        "summary": summary,
        "raw_incidents": incidents
    }

@router.post("/incidents/summarize")
async def summarize_custom_incidents(req: IncidentSummarizeRequest, db: Session = Depends(get_db)):
    """Summarizes specified or current security incidents using Ollama LLM."""
    if req.incidents is not None:
        incidents = req.incidents
    else:
        incidents = await run_in_threadpool(collect_active_incidents, db)
    summary = await run_in_threadpool(summarize_incidents_with_ollama, incidents)
    return {
        "summary": summary,
        "raw_incidents": incidents
    }

@router.get("/overview/status")
async def get_overview_status(db: Session = Depends(get_db)):
    """Unified status check across all 4 UnderSec layers and Ollama LLM."""
    def get_db_stats():
        total = db.query(QueryLog).count()
        blocked = db.query(QueryLog).filter(QueryLog.status == "BLOCKED").count()
        flagged = db.query(QueryLog).filter(QueryLog.status == "FLAGGED").count()
        alerts_count = db.query(Alert).count()
        return total, blocked, flagged, alerts_count
        
    total_q, blocked_q, flagged_q, alerts_count = await run_in_threadpool(get_db_stats)
    showroom = await run_in_threadpool(get_showroom_fleet_telemetry)
    cctv = await run_in_threadpool(analyze_cctv_frame)
    
    # Check Ollama status
    ollama_online = False
    try:
        r = requests.get(OLLAMA_URL.replace("/api/generate", "/api/tags"), timeout=1.0)
        ollama_online = (r.status_code == 200)
    except Exception:
        ollama_online = False
        
    phish_blocked = sum(1 for s in RECENT_SCANS if s["status"] == "BLOCKED")
    
    return {
        "timestamp": time.time(),
        "layers": {
            "layer1_db_proxy": {
                "name": "PostgreSQL v3 Wire Protocol TCP Proxy",
                "engine": "asyncio + sqlparse AST + Isolation Forest",
                "status": "ACTIVE",
                "port": 5432,
                "total_queries": total_q,
                "blocked_sockets": blocked_q,
                "flagged_queries": flagged_q,
                "alerts": alerts_count
            },
            "layer2_showroom_telemetry": {
                "name": "Panasonic Showroom Hardware Telemetry",
                "target": "Interactive Vehicle-Configurator Displays",
                "status": "MONITORING",
                "total_displays": showroom["total_displays"],
                "fleet_health_score": showroom["fleet_health_score"],
                "counts": showroom["counts"],
                "averages": showroom["averages"]
            },
            "layer3_cctv_engine": {
                "name": "YOLOv8 CCTV Zone-Intrusion Engine",
                "model": "Ultralytics YOLOv8n",
                "status": cctv["status"],
                "has_breach": cctv["has_breach"],
                "anomaly_score": cctv["anomaly_score"],
                "active_camera": cctv["camera_id"]
            },
            "layer4_phishing_guard": {
                "name": "XGBoost Chrome Phishing Extension",
                "model": "XGBoost Classifier (7 URL Features)",
                "status": "ONLINE",
                "features_tracked": 7,
                "scans_conducted": len(RECENT_SCANS),
                "phishing_blocked": phish_blocked
            }
        },
        "genai": {
            "engine": "Ollama LLM Incident Summarization",
            "model": MODEL_NAME,
            "ollama_online": ollama_online,
            "fallback_active": not ollama_online
        }
    }