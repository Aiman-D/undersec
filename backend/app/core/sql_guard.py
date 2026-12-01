"""Single source of truth for SQL inspection, shared by the TCP proxy and the REST API.

A query is judged by two independent signals:

1. **Isolation Forest** (unsupervised) scores the 11-dimensional AST feature vector
   against a baseline of normal application traffic.
2. **AST deep packet inspection** looks for concrete injection patterns in the
   sqlparse token tree (stacked statements, schema destruction, UNION exfiltration,
   tautologies, unbounded writes, inline comments).

The stricter of the two wins. Nothing here is random: the same query always gets the
same score and decision.
"""

from __future__ import annotations

import re
import time
from dataclasses import asdict, dataclass, field

import sqlparse
from sqlparse.sql import Where

from app.core.feature_extractor import extract_features, features_to_vector
from app.ml.predictor import predict_query_risk

DEFAULT_THRESHOLD = -0.05

# a OR 1=1 / OR 'a'='a' / OR "x"="x" / OR 2>1
_TAUTOLOGY = re.compile(r"\bOR\s+('?\"?)(\w+)\1\s*(=|>=|<=)\s*\1\2\1(?!\w)|\bOR\s+\d+\s*>\s*0\b|\bOR\s+TRUE\b", re.I)

SEVERITY_ORDER = {"LOW": 1, "MEDIUM": 2, "HIGH": 3}


@dataclass
class Finding:
    rule: str
    severity: str  # LOW | MEDIUM | HIGH
    detail: str


@dataclass
class Verdict:
    status: str  # ALLOWED | FLAGGED | BLOCKED
    level: str  # SAFE | LOW RISK | MEDIUM RISK | HIGH RISK
    score: float  # Isolation Forest decision_function (lower = more anomalous)
    ml_status: str
    decided_by: str  # isolation_forest | dpi | both | none
    findings: list[Finding] = field(default_factory=list)
    features: dict = field(default_factory=dict)
    q_type: str = "UNKNOWN"
    inspection_ms: float = 0.0

    def to_dict(self) -> dict:
        d = asdict(self)
        d["features"] = {k: float(v) for k, v in self.features.items()}
        return d


def _has_where(stmt) -> bool:
    return any(isinstance(t, Where) for t in stmt.tokens)


def estimate_rows(statements) -> int:
    """Rough blast radius before execution: writes without WHERE and DDL touch 'everything'."""
    worst = 1
    for stmt in statements:
        kind = stmt.get_type()
        if kind in ("DROP", "ALTER") or stmt.normalized.upper().lstrip().startswith("TRUNCATE"):
            worst = max(worst, 10_000)
        elif kind in ("DELETE", "UPDATE") and not _has_where(stmt):
            worst = max(worst, 10_000)
        elif kind in ("DELETE", "UPDATE"):
            worst = max(worst, 25)
    return worst


def dpi_findings(query: str, features: dict, statements) -> list[Finding]:
    findings: list[Finding] = []
    if features["has_multi_statement"]:
        findings.append(Finding("stacked_queries", "HIGH", f"{len(statements)} statements in one packet (piggybacking)"))
    if features["schema_change"] or any(s.normalized.upper().lstrip().startswith("TRUNCATE") for s in statements):
        findings.append(Finding("schema_destruction", "HIGH", "DDL / TRUNCATE issued over the application channel"))
    if features["has_union"]:
        findings.append(Finding("union_exfiltration", "HIGH", "UNION SELECT can append rows from other tables"))
    if _TAUTOLOGY.search(query):
        findings.append(Finding("tautology", "HIGH", "Always-true predicate (e.g. OR 1=1) bypasses the WHERE clause"))
    for stmt in statements:
        if stmt.get_type() in ("DELETE", "UPDATE") and not _has_where(stmt):
            findings.append(Finding("unbounded_write", "HIGH", f"{stmt.get_type()} without a WHERE clause"))
            break
    if features["has_comment"]:
        findings.append(Finding("inline_comment", "MEDIUM", "SQL comment can truncate the rest of a query"))
    return findings


def inspect_query(query: str, user: str = "unknown", threshold: float = DEFAULT_THRESHOLD, now: float | None = None) -> Verdict:
    start = time.perf_counter()
    statements = [s for s in sqlparse.parse(query) if s.tokens and str(s).strip()]
    hour = time.localtime(now if now is not None else time.time()).tm_hour

    features = extract_features(query, user, time_of_day=hour, rows_affected=estimate_rows(statements))
    ml = predict_query_risk(features_to_vector(features), threshold)
    findings = dpi_findings(query, features, statements)

    worst = max((SEVERITY_ORDER[f.severity] for f in findings), default=0)
    dpi_status = "BLOCKED" if worst >= 3 else "FLAGGED" if worst == 2 else "ALLOWED"

    rank = {"ALLOWED": 0, "FLAGGED": 1, "BLOCKED": 2, "ERROR": 0}
    ml_rank, dpi_rank = rank.get(ml["status"], 0), rank[dpi_status]
    final_rank = max(ml_rank, dpi_rank)
    status = ["ALLOWED", "FLAGGED", "BLOCKED"][final_rank]

    if final_rank == 0:
        decided_by = "none"
    elif ml_rank == dpi_rank:
        decided_by = "both"
    else:
        decided_by = "isolation_forest" if ml_rank > dpi_rank else "dpi"

    level = {"BLOCKED": "HIGH RISK", "FLAGGED": "MEDIUM RISK"}.get(status) or (ml["level"] if ml["status"] != "ERROR" else "SAFE")
    q_type = statements[0].get_type() if statements else "UNKNOWN"
    if q_type == "UNKNOWN" and query.strip():
        q_type = query.strip().split()[0].upper()

    return Verdict(
        status=status,
        level=level,
        score=ml["score"],
        ml_status=ml["status"],
        decided_by=decided_by,
        findings=findings,
        features=features,
        q_type=q_type,
        inspection_ms=round((time.perf_counter() - start) * 1000, 2),
    )
