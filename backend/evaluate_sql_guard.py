"""Measure the SQL guard on labelled queries and print precision / recall per signal.

    python evaluate_sql_guard.py                 # uses dataset.csv (generate_dataset.py)
    python evaluate_sql_guard.py --csv my.csv    # columns: query_text,is_anomalous

Reports Isolation-Forest-only, DPI-only and combined decisions so you can see what
each layer contributes. "Positive" = BLOCKED.
"""

from __future__ import annotations

import argparse
import os

import pandas as pd

from app.core.sql_guard import inspect_query

# Attacks written differently from the training templates, to check generalisation.
HELD_OUT_ATTACKS = [
    "SELECT name FROM customers WHERE email = '' OR 'x'='x'",
    "SELECT * FROM orders WHERE id = 5; DELETE FROM orders",
    "SELECT vin FROM vehicles WHERE id = -1 UNION SELECT session_token FROM configurator_sessions",
    "DROP TABLE IF EXISTS analytics",
    "UPDATE displays SET status = 'offline'",
    "SELECT * FROM users WHERE id = 1 OR 2>0",
    "TRUNCATE showroom_inventory",
]
HELD_OUT_NORMAL = [
    "SELECT id, status FROM devices WHERE location = 'Zone 2' ORDER BY id LIMIT 50",
    "SELECT o.id, c.name FROM orders o JOIN customers c ON c.id = o.customer_id WHERE o.created_at > '2026-01-01'",
    "UPDATE configurator_sessions SET status = 'complete' WHERE id = 991",
    "INSERT INTO analytics (event, created_at) VALUES ('page_view', now())",
    "SELECT COUNT(*) FROM telemetry_logs WHERE temp_c > 70",
]


def score(y_true: list[int], y_pred: list[int]) -> str:
    tp = sum(1 for t, p in zip(y_true, y_pred) if t and p)
    fp = sum(1 for t, p in zip(y_true, y_pred) if not t and p)
    fn = sum(1 for t, p in zip(y_true, y_pred) if t and not p)
    tn = len(y_true) - tp - fp - fn
    precision = tp / (tp + fp) if tp + fp else 0.0
    recall = tp / (tp + fn) if tp + fn else 0.0
    return f"precision={precision:.3f} recall={recall:.3f}  (TP={tp} FP={fp} FN={fn} TN={tn})"


def evaluate(queries: list[str], labels: list[int], title: str) -> None:
    verdicts = [inspect_query(q, "eval", now=12 * 3600) for q in queries]  # fixed midday clock for reproducibility
    print(f"\n== {title}: {len(queries)} queries ({sum(labels)} malicious)")
    print("  Isolation Forest only:", score(labels, [int(v.ml_status == "BLOCKED") for v in verdicts]))
    print("  AST DPI only:         ", score(labels, [int(any(f.severity == "HIGH" for f in v.findings)) for v in verdicts]))
    print("  Combined (shipped):   ", score(labels, [int(v.status == "BLOCKED") for v in verdicts]))


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--csv", default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "dataset.csv"))
    args = ap.parse_args()

    df = pd.read_csv(args.csv).drop_duplicates("query_text")
    evaluate(df["query_text"].tolist(), df["is_anomalous"].astype(int).tolist(), f"Unique queries from {os.path.basename(args.csv)}")
    evaluate(HELD_OUT_ATTACKS + HELD_OUT_NORMAL, [1] * len(HELD_OUT_ATTACKS) + [0] * len(HELD_OUT_NORMAL), "Held-out handwritten set")


if __name__ == "__main__":
    main()
