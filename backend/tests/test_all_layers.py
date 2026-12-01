import pytest
import numpy as np
from fastapi.testclient import TestClient

from main import app
from app.db.database import init_db
from app.core.feature_extractor import extract_features, features_to_vector
from app.ml.predictor import predict_query_risk
from app.ml.phishing_model import extract_features as extract_phish_features, predict_phishing_risk
from app.core.sql_guard import inspect_query
from app.ml import showroom_telemetry
from app.ml.showroom_telemetry import get_showroom_fleet_telemetry, get_display_detail, ingest
from app.ml.cctv_engine import (
    analyze_cctv_frame,
    analyze_detections,
    get_annotated_jpeg_frame,
    threat_score,
    SHOWROOM_ZONES,
)
from app.genai.explainer import generate_explanation, summarize_incidents_with_ollama

# Ensure test database tables are created
init_db()

client = TestClient(app)

# ----------------- LAYER 1: PostgreSQL DPI & Isolation Forest -----------------

def test_ast_deep_packet_inspection_drop_table():
    features = extract_features("DROP TABLE vehicle_telemetry;", "attacker_ip")
    assert features["schema_change"] == 5
    assert features["qt_score"] == 10

def test_ast_deep_packet_inspection_union_sqli():
    features = extract_features("SELECT * FROM configurator WHERE id = 1 OR 1=1 UNION SELECT password FROM admin;", "hacker")
    assert features["has_union"] == 3
    assert features["complexity"] > 0

def test_isolation_forest_scoring():
    safe_vec = [0, 0, 0, 0, 0, 0.69, 14.0, 1.0, 40, 0, 8]
    res_safe = predict_query_risk(safe_vec)
    assert res_safe["status"] in ["ALLOWED", "FLAGGED"]
    
    # Highly anomalous vector (schema destruction, huge rows, high complexity, union)
    bad_vec = [10, 5, 3, 3, 3, 10.5, 3.0, 1.0, 250, 8, 20]
    res_bad = predict_query_risk(bad_vec)
    assert res_bad["score"] < 0

def test_api_query_blocking():
    # Attempt SQL injection through API
    response = client.post("/api/query", json={
        "query": "SELECT * FROM users WHERE id = 1 UNION SELECT password FROM users;",
        "user": "sqli_bot"
    })
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "BLOCKED"
    assert data["risk_level"] == "HIGH RISK"
    assert any(f["rule"] == "union_exfiltration" for f in data["findings"])


def test_inspection_is_deterministic():
    q = "SELECT id, model_name FROM vehicles WHERE status = 'available' LIMIT 10"
    a, b = inspect_query(q, "app", now=0), inspect_query(q, "app", now=0)
    assert a.score == b.score and a.status == b.status


@pytest.mark.parametrize(
    "query,rule",
    [
        ("SELECT * FROM users WHERE id = 1 OR 1=1", "tautology"),
        ("SELECT * FROM users WHERE name = 'x' OR 'a'='a'", "tautology"),
        ("SELECT * FROM vehicles; DROP TABLE orders", "stacked_queries"),
        ("TRUNCATE TABLE telemetry_logs", "schema_destruction"),
        ("DELETE FROM showroom_inventory", "unbounded_write"),
        ("UPDATE users SET role = 'admin'", "unbounded_write"),
    ],
)
def test_dpi_blocks_injection_patterns(query, rule):
    v = inspect_query(query, "attacker")
    assert v.status == "BLOCKED"
    assert rule in {f.rule for f in v.findings}


@pytest.mark.parametrize(
    "query",
    [
        "SELECT id, battery_pct, temp_c FROM telemetry_logs WHERE vin = 'JTDKN3DU' ORDER BY id DESC LIMIT 1",
        "UPDATE devices SET status = 'online' WHERE id = 12",
        "INSERT INTO telemetry_logs (temp_c, battery_pct) VALUES (24.5, 98)",
        "SELECT * FROM showroom_inventory WHERE status = 'a' OR status = 'b'",
    ],
)
def test_normal_application_queries_are_not_blocked(query):
    assert inspect_query(query, "showroom_app").status != "BLOCKED"

# ----------------- LAYER 2: Showroom display telemetry -----------------

@pytest.fixture
def clean_telemetry():
    showroom_telemetry.reset()
    yield
    showroom_telemetry.reset()


def test_unreported_displays_are_offline(clean_telemetry):
    fleet = get_showroom_fleet_telemetry()
    assert fleet["total_displays"] == 5
    assert fleet["counts"]["offline"] == 5
    assert all(d["diagnostics"]["fps"] is None for d in fleet["displays"])


def test_healthy_report_then_thermal_threshold(clean_telemetry):
    rec = ingest("PAN-CFG-01", {"fps": 60, "gpu_temp_c": 65, "cpu_pct": 30})
    assert rec["status"] == "HEALTHY"
    rec = ingest("PAN-CFG-01", {"fps": 58, "gpu_temp_c": 91, "cpu_pct": 35})
    assert rec["status"] == "CRITICAL"
    assert any("GPU" in r for r in rec["fault_reasons"])


@pytest.mark.parametrize(
    "metrics,expected",
    [
        ({"signal_lock": False}, "CRITICAL"),
        ({"chassis_tamper": "TRIPPED"}, "CRITICAL"),
        ({"touch_latency_ms": 80}, "WARNING"),
        ({"fps": 12}, "WARNING"),
        ({"mem_pct": 95}, "WARNING"),
    ],
)
def test_threshold_rules(clean_telemetry, metrics, expected):
    assert ingest("PAN-CFG-02", metrics)["status"] == expected


def test_statistical_anomaly_against_own_baseline(clean_telemetry):
    t0 = 1_000_000.0
    for i in range(20):
        ingest("PAN-CFG-03", {"gpu_temp_c": 60 + (i % 3), "fps": 119 + (i % 2)}, now=t0 + i)
    rec = ingest("PAN-CFG-03", {"gpu_temp_c": 74, "fps": 119}, now=t0 + 21)  # below 78 °C limit, but far off baseline
    assert rec["status"] == "WARNING"
    assert rec["anomaly_score"] > 60
    assert "gpu_temp_c" in rec["zscores"]


def test_api_telemetry_ingest_and_fleet(clean_telemetry):
    res = client.post("/api/health/showroom/telemetry/PAN-CFG-04", json={"fps": 60, "gpu_temp_c": 55})
    assert res.status_code == 200 and res.json()["status"] == "HEALTHY"
    fleet = client.get("/api/health/showroom/fleet").json()
    assert fleet["counts"]["healthy"] == 1
    assert get_display_detail("PAN-CFG-04")["history"][-1]["fps"] == 60

# ----------------- LAYER 3: YOLOv8 CCTV Zone-Intrusion Engine -----------------

def test_cctv_zones_defined():
    zone_ids = [z["id"] for z in SHOWROOM_ZONES]
    assert {"ZONE-01-CONCEPT", "ZONE-02-PROXY-CORE"} <= set(zone_ids)
    assert all(0 <= c <= 1 for z in SHOWROOM_ZONES for c in z["coords"])


def test_person_in_critical_zone_scores_by_confidence_and_dwell():
    state = {}
    person = {"x": 150, "y": 400, "w": 80, "h": 400, "confidence": 0.9}  # feet at (190, 800) -> ZONE-02
    first = analyze_detections([person], 1000, 1000, now=100.0, state=state)
    later = analyze_detections([person], 1000, 1000, now=110.0, state=state)
    assert first["has_breach"] and first["intrusions"][0]["zone_id"] == "ZONE-02-PROXY-CORE"
    assert first["anomaly_score"] == threat_score("CRITICAL", 0.9, 0)
    assert later["anomaly_score"] == threat_score("CRITICAL", 0.9, 10) > first["anomaly_score"]


def test_person_in_public_zone_is_not_a_breach():
    visitor = {"x": 150, "y": 100, "w": 50, "h": 150, "confidence": 0.8}  # feet in ZONE-03 (INFO)
    r = analyze_detections([visitor], 1000, 1000, now=1.0, state={})
    assert not r["has_breach"] and r["anomaly_score"] == 0


def test_no_source_configured_reports_status():
    analysis = analyze_cctv_frame()
    assert analysis["status"] in ("NO_SOURCE", "MODEL_UNAVAILABLE", "CONNECTING", "NORMAL", "ALERT")
    jpeg = get_annotated_jpeg_frame()
    assert jpeg[:2] == b"\xff\xd8"


def test_api_cctv_endpoints():
    res_feed = client.get("/api/cctv/feed")
    assert res_feed.status_code == 200
    assert "detections" in res_feed.json()
    res_frame = client.get("/api/cctv/frame")
    assert res_frame.status_code == 200
    assert res_frame.headers["content-type"] == "image/jpeg"
    assert client.post("/api/cctv/analyze", content=b"not an image").status_code == 400

# ----------------- LAYER 4: Real-Time XGBoost Phishing Detector -----------------

def test_extract_7_url_heuristic_features():
    url = "http://192.168.1.55/panasonic/login.php?session=abc"
    feats = extract_phish_features(url)
    assert len(feats) == 7
    # feats: [len_url, len_host, count_digits, subdomains, has_ip, non_alnum, ent]
    assert feats[4] == 1 # has_ip should be 1
    assert feats[0] > 0
    assert feats[1] > 0

def test_xgboost_phishing_inference():
    safe_res = predict_phishing_risk("https://panasonic.com/automotive")
    assert safe_res["status"] == "ALLOWED"
    assert safe_res["score"] < 40
    
    phish_res = predict_phishing_risk("http://192.168.1.100/panasonic/login.php")
    assert phish_res["status"] in ["FLAGGED", "BLOCKED"]
    assert phish_res["score"] > 50

def test_api_phishing_analyze():
    response = client.post("/api/phishing/analyze", json={
        "url": "http://panasonic-account-update.xyz/verify-login.php"
    })
    assert response.status_code == 200
    data = response.json()
    assert "score" in data
    assert "features" in data
    assert len(data["features"]) == 7

# ----------------- Ollama Incident Summarization & Overview -----------------

def test_incident_summarization_fallback():
    incidents = [
        {"layer": "Layer 1 - Database Proxy", "severity": "HIGH RISK", "detail": "UNION injection dropped"},
        {"layer": "Layer 2 - Panasonic Showroom Telemetry", "severity": "CRITICAL", "detail": "GPU thermal throttling"},
        {"layer": "Layer 3 - YOLOv8 CCTV Engine", "severity": "ALERT", "detail": "Zone breach at Concept Car"},
        {"layer": "Layer 4 - XGBoost Phishing Guard", "severity": "HIGH RISK", "detail": "Phishing URL intercepted"}
    ]
    summary = summarize_incidents_with_ollama(incidents)
    assert "executive_summary" in summary
    assert "threat_level" in summary
    assert len(summary["correlated_layers"]) == 4

def test_api_overview_and_incidents():
    res_overview = client.get("/api/overview/status")
    assert res_overview.status_code == 200
    data = res_overview.json()
    assert "layer1_db_proxy" in data["layers"]
    assert "layer2_showroom_telemetry" in data["layers"]
    assert "layer3_cctv_engine" in data["layers"]
    assert "layer4_phishing_guard" in data["layers"]

    res_summary = client.get("/api/incidents/summary")
    assert res_summary.status_code == 200
    assert "summary" in res_summary.json()

def test_api_custom_incidents_summarize():
    custom = [
        {"layer": "Layer 1 - Database Proxy", "severity": "HIGH RISK", "detail": "DROP TABLE query attempt"},
        {"layer": "Layer 2 - Panasonic Showroom Telemetry", "severity": "CRITICAL", "detail": "Chassis tamper switch tripped"}
    ]
    res = client.post("/api/incidents/summarize", json={"incidents": custom})
    assert res.status_code == 200
    data = res.json()
    assert "summary" in data
    assert data["summary"]["threat_level"] in ["CRITICAL", "HIGH", "ELEVATED"]

def test_cors_chrome_extension_origin():
    # Chrome extension origins must receive Access-Control-Allow-Origin header
    ext_origin = "chrome-extension://abcdefghijklmnop"
    res = client.options("/api/phishing/analyze", headers={
        "Origin": ext_origin,
        "Access-Control-Request-Method": "POST",
        "Access-Control-Request-Headers": "content-type"
    })
    assert res.status_code == 200
    assert res.headers.get("access-control-allow-origin") == ext_origin


