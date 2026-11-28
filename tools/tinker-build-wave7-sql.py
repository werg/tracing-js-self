#!/usr/bin/env python3
"""Build, 2x live-bridge verify, audit, and pre-export Wave 7 SQL dataset.

Generates 252 verified pre-exported SQL tasks across 42 distinct real-world database schemas/domains:
  - Category 1 (Analytical):  72 tasks across 12 domains (36 counterfactual pairs)
  - Category 2 (Window/CTE):  60 tasks across 10 domains (30 counterfactual pairs)
  - Category 3 (Stateful):    60 tasks across 10 domains (30 counterfactual pairs)
  - Category 4 (On-Demand):   60 tasks across 10 large DBs (50-420 rows x 5 tables; 30 counterfactual pairs)
    Every On-Demand task emits batched parallel multi-tool calls (db.index_lookup / db.table_stats / db.scan_table).

Verification pipeline (RAM-safe concurrency <= 4):
  1. 2x live bridge replay through tools/tinker-execution-py.py with PYTHONHASHSEED=101 & 202
     (export byte-for-byte determinism + live start/step/grade replay of every assistant turn).
  2. Real cl100k_base token budget verification:
       initialPromptTokens <= 40,000, totalContextTokens <= 64,000, maxTurnTokens <= 18,000.
  3. Causal supervision & counterfactual pair divergence audit (audit_sql_supervision).
  4. 5-Axis Zero-Leakage Audit vs RealExecBench v1 & eval-manifest-260.json.
  5. Writes runs/wave7-sql/{tasks.jsonl,audit.json} and copies both to /home/werg/tracing-js-self/runs/wave7-sql/.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import json
import math
import os
from pathlib import Path
import queue
import random
import shutil
import sqlite3
import subprocess
import sys
import threading
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[1]
_TRAINING_DIR = str(_REPO_ROOT / "training")
if _TRAINING_DIR not in sys.path:
    sys.path.insert(0, _TRAINING_DIR)

# Prefer tiktoken from active env or .venv-tinker site-packages
_TIKTOKEN_ENC = None
try:
    import tiktoken as _tiktoken  # type: ignore[import-not-found]
    _TIKTOKEN_ENC = _tiktoken.get_encoding("cl100k_base")
except Exception:
    _venv_lib = Path("/home/werg/tracing-js-self/.venv-tinker/lib")
    for _sp in sorted(_venv_lib.glob("python*/site-packages")):
        if str(_sp) not in sys.path:
            sys.path.insert(0, str(_sp))
    try:
        import tiktoken as _tiktoken  # type: ignore[import-not-found]
        _TIKTOKEN_ENC = _tiktoken.get_encoding("cl100k_base")
    except Exception:
        _TIKTOKEN_ENC = None

from tinker_sql.execution import (  # noqa: E402
    SQL_ONDEMAND_TOOLS,
    TINKER_SQL_EXECUTION_SCHEMA,
    audit_sql_supervision,
    normalized_sql_source_hash,
)

DEFAULT_REALEXEC_BENCHMARK = Path("/home/werg/tracing-js-self/runs/realexecbench-v1/benchmark.jsonl")
DEFAULT_REALEXEC_MANIFEST = Path("/home/werg/tracing-js-self/runs/realexecbench-v1/manifest.json")
DEFAULT_EVAL_MANIFEST_260 = Path("/home/werg/tracing-js-self/runs/messy-v6-stage8/eval-manifest-260.json")
DEFAULT_OUTPUT_DIR = _REPO_ROOT / "runs/wave7-sql"
DEFAULT_MAIN_COPY_DIR = Path("/home/werg/tracing-js-self/runs/wave7-sql")

MAX_INITIAL_PROMPT_TOKENS = 40_000
MAX_TOTAL_CONTEXT_TOKENS = 64_000
MAX_TURN_TOKENS = 18_000


def _json_compact(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _count_tokens(text: str) -> int:
    if _TIKTOKEN_ENC is not None:
        return len(_TIKTOKEN_ENC.encode(text, disallowed_special=()))
    return int(math.ceil(len(text) / 3.5))


def _msg_text_for_tokens(msg: dict[str, Any]) -> str:
    parts: list[str] = []
    content = msg.get("content", "")
    if isinstance(content, str):
        parts.append(content)
    elif isinstance(content, list):
        for p in content:
            if isinstance(p, dict):
                parts.append(str(p.get("thinking") or p.get("text") or ""))
    if isinstance(msg.get("tool_calls"), list):
        parts.append(_json_compact(msg["tool_calls"]))
    return "\n".join(parts)


# ===========================================================================
# Category 1: Complex Analytical Queries (12 domains x 6 tasks = 72 tasks)
# ===========================================================================

def _mk_task(
    *,
    tid: str,
    family: str,
    schema: str,
    tables: dict[str, dict[str, Any]],
    query: str,
    bucket: str,
    pair_id: str,
    features: list[str],
    tier: int,
    sql_mode: str = "inline",
    world_mode: str = "readonly",
    ordered: bool | None = None,
    teacher_batches: list[list[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    task: dict[str, Any] = {
        "id": tid,
        "family": family,
        "language": "sql",
        "sqlMode": sql_mode,
        "worldMode": world_mode,
        "schema": schema,
        "initialTables": tables,
        "query": query,
        "features": sorted(set(["sql", bucket, *features])),
        "tier": tier,
        "metadata": {
            "bucket": bucket,
            "pairId": pair_id,
            "wave": "wave7-sql",
        },
    }
    if ordered is not None:
        task["ordered"] = ordered
    if teacher_batches is not None:
        task["teacherToolBatches"] = teacher_batches
    return task


def build_analytical_tasks() -> list[dict[str, Any]]:
    tasks: list[dict[str, Any]] = []

    # --- Domain 1: E-commerce Orders & Coupons ---
    s1 = (
        "CREATE TABLE customers (id INTEGER PRIMARY KEY, name TEXT NOT NULL, tier TEXT NOT NULL);\n"
        "CREATE TABLE orders (id INTEGER PRIMARY KEY, customer_id INTEGER NOT NULL REFERENCES customers(id), "
        "status TEXT NOT NULL, amount INTEGER NOT NULL, coupon_code TEXT);\n"
        "CREATE TABLE blocked_coupons (code TEXT);"
    )
    t1_base = {
        "customers": {"columns": ["id", "name", "tier"], "rows": [
            [1, "Maya", "gold"], [2, "Liam", "silver"], [3, "Nora", "gold"], [4, "Omar", "bronze"]
        ]},
        "orders": {"columns": ["id", "customer_id", "status", "amount", "coupon_code"], "rows": [
            [10, 1, "paid", 120, "SAVE10"], [11, 1, "paid", 80, "VIP20"],
            [12, 2, "cancelled", 200, "SAVE10"], [13, 2, "paid", 60, None],
            [14, 3, "paid", 150, "BAD5"], [15, 3, "refunded", 90, None],
        ]},
        "blocked_coupons": {"columns": ["code"], "rows": [["BAD5"]]},
    }
    t1_null_block = {
        **t1_base,
        "blocked_coupons": {"columns": ["code"], "rows": [["BAD5"], [None]]},
    }
    tasks.extend([
        # Pair 1a/1b: INNER vs LEFT JOIN customer revenue
        _mk_task(
            tid="sql-an-ecom-inner-join", family="sql-ecom-orders", schema=s1, tables=t1_base,
            query=(
                "SELECT c.name, COUNT(o.id) AS paid_cnt, COALESCE(SUM(o.amount), 0) AS revenue "
                "FROM customers c INNER JOIN orders o ON o.customer_id = c.id AND o.status = 'paid' "
                "GROUP BY c.id, c.name ORDER BY revenue DESC, c.id;"
            ),
            bucket="analytical", pair_id="an-ecom-join-type", features=["join", "group-by", "coalesce"], tier=2,
        ),
        _mk_task(
            tid="sql-an-ecom-left-join", family="sql-ecom-orders", schema=s1, tables=t1_base,
            query=(
                "SELECT c.name, COUNT(o.id) AS paid_cnt, COALESCE(SUM(o.amount), 0) AS revenue "
                "FROM customers c LEFT JOIN orders o ON o.customer_id = c.id AND o.status = 'paid' "
                "GROUP BY c.id, c.name ORDER BY revenue DESC, c.id;"
            ),
            bucket="analytical", pair_id="an-ecom-join-type", features=["left-join", "group-by", "coalesce"], tier=2,
        ),
        # Pair 1c/1d: NOT IN with vs without NULL trap
        _mk_task(
            tid="sql-an-ecom-notin-clean", family="sql-ecom-orders", schema=s1, tables=t1_base,
            query=(
                "SELECT id, coupon_code, amount FROM orders "
                "WHERE coupon_code NOT IN (SELECT code FROM blocked_coupons) ORDER BY id;"
            ),
            bucket="analytical", pair_id="an-ecom-notin-null", features=["null-3vl", "subquery"], tier=3,
        ),
        _mk_task(
            tid="sql-an-ecom-notin-null-trap", family="sql-ecom-orders", schema=s1, tables=t1_null_block,
            query=(
                "SELECT id, coupon_code, amount FROM orders "
                "WHERE coupon_code NOT IN (SELECT code FROM blocked_coupons) ORDER BY id;"
            ),
            bucket="analytical", pair_id="an-ecom-notin-null", features=["null-3vl", "subquery"], tier=3,
        ),
        # Pair 1e/1f: HAVING threshold on tier aggregate (unordered multiset vs stricter threshold)
        _mk_task(
            tid="sql-an-ecom-having-50", family="sql-ecom-orders", schema=s1, tables=t1_base,
            query=(
                "SELECT c.tier, COUNT(DISTINCT o.customer_id) AS buyers, SUM(o.amount) AS total_paid "
                "FROM customers c JOIN orders o ON o.customer_id = c.id "
                "WHERE o.status = 'paid' GROUP BY c.tier HAVING SUM(o.amount) >= 50;"
            ),
            bucket="analytical", pair_id="an-ecom-having", features=["join", "group-by", "having", "unordered"], tier=2,
        ),
        _mk_task(
            tid="sql-an-ecom-having-250", family="sql-ecom-orders", schema=s1, tables=t1_base,
            query=(
                "SELECT c.tier, COUNT(DISTINCT o.customer_id) AS buyers, SUM(o.amount) AS total_paid "
                "FROM customers c JOIN orders o ON o.customer_id = c.id "
                "WHERE o.status = 'paid' GROUP BY c.tier HAVING SUM(o.amount) >= 250;"
            ),
            bucket="analytical", pair_id="an-ecom-having", features=["join", "group-by", "having", "unordered"], tier=2,
        ),
    ])

    # --- Domain 2: SaaS Billing & Credits ---
    s2 = (
        "CREATE TABLE tenants (id INTEGER PRIMARY KEY, slug TEXT NOT NULL, plan TEXT NOT NULL);\n"
        "CREATE TABLE invoices (id INTEGER PRIMARY KEY, tenant_id INTEGER NOT NULL REFERENCES tenants(id), "
        "month TEXT NOT NULL, cents INTEGER NOT NULL, paid INTEGER NOT NULL);\n"
        "CREATE TABLE credits (id INTEGER PRIMARY KEY, tenant_id INTEGER NOT NULL REFERENCES tenants(id), cents INTEGER NOT NULL);"
    )
    t2 = {
        "tenants": {"columns": ["id", "slug", "plan"], "rows": [
            [1, "acme", "pro"], [2, "beta", "pro"], [3, "core", "starter"], [4, "delta", "enterprise"]
        ]},
        "invoices": {"columns": ["id", "tenant_id", "month", "cents", "paid"], "rows": [
            [1, 1, "2025-01", 5000, 1], [2, 1, "2025-02", 5000, 0],
            [3, 2, "2025-01", 5000, 1], [4, 3, "2025-01", 1000, 0],
            [5, 4, "2025-01", 20000, 1],
        ]},
        "credits": {"columns": ["id", "tenant_id", "cents"], "rows": [[1, 1, 1500], [2, 3, 500]]},
    }
    tasks.extend([
        # Pair 2a/2b: LEFT JOIN predicate in ON vs WHERE
        _mk_task(
            tid="sql-an-saas-on-filter", family="sql-saas-billing", schema=s2, tables=t2,
            query=(
                "SELECT t.slug, COUNT(i.id) AS paid_inv, COALESCE(SUM(i.cents), 0) AS paid_cents "
                "FROM tenants t LEFT JOIN invoices i ON i.tenant_id = t.id AND i.paid = 1 "
                "GROUP BY t.id, t.slug ORDER BY t.id;"
            ),
            bucket="analytical", pair_id="an-saas-on-vs-where", features=["left-join", "group-by", "null-3vl"], tier=3,
        ),
        _mk_task(
            tid="sql-an-saas-where-filter", family="sql-saas-billing", schema=s2, tables=t2,
            query=(
                "SELECT t.slug, COUNT(i.id) AS paid_inv, COALESCE(SUM(i.cents), 0) AS paid_cents "
                "FROM tenants t LEFT JOIN invoices i ON i.tenant_id = t.id "
                "WHERE i.paid = 1 GROUP BY t.id, t.slug ORDER BY t.id;"
            ),
            bucket="analytical", pair_id="an-saas-on-vs-where", features=["left-join", "group-by", "null-3vl"], tier=3,
        ),
        # Pair 2c/2d: EXISTS vs NOT EXISTS unpaid invoices
        _mk_task(
            tid="sql-an-saas-exists-unpaid", family="sql-saas-billing", schema=s2, tables=t2,
            query=(
                "SELECT t.slug, t.plan FROM tenants t "
                "WHERE EXISTS (SELECT 1 FROM invoices i WHERE i.tenant_id = t.id AND i.paid = 0) ORDER BY t.id;"
            ),
            bucket="analytical", pair_id="an-saas-exists", features=["correlated-subquery"], tier=2,
        ),
        _mk_task(
            tid="sql-an-saas-not-exists-unpaid", family="sql-saas-billing", schema=s2, tables=t2,
            query=(
                "SELECT t.slug, t.plan FROM tenants t "
                "WHERE NOT EXISTS (SELECT 1 FROM invoices i WHERE i.tenant_id = t.id AND i.paid = 0) ORDER BY t.id;"
            ),
            bucket="analytical", pair_id="an-saas-exists", features=["correlated-subquery"], tier=2,
        ),
        # Pair 2e/2f: Net balance CASE classification with vs without extra credit
        _mk_task(
            tid="sql-an-saas-net-case-base", family="sql-saas-billing", schema=s2, tables=t2,
            query=(
                "SELECT t.slug, "
                "COALESCE((SELECT SUM(i.cents) FROM invoices i WHERE i.tenant_id = t.id AND i.paid = 0), 0) - "
                "COALESCE((SELECT SUM(c.cents) FROM credits c WHERE c.tenant_id = t.id), 0) AS net_due, "
                "CASE WHEN COALESCE((SELECT SUM(i.cents) FROM invoices i WHERE i.tenant_id = t.id AND i.paid = 0), 0) > "
                "COALESCE((SELECT SUM(c.cents) FROM credits c WHERE c.tenant_id = t.id), 0) THEN 'owe' ELSE 'clear' END AS state "
                "FROM tenants t ORDER BY t.id;"
            ),
            bucket="analytical", pair_id="an-saas-credit-flip", features=["correlated-subquery", "case", "coalesce"], tier=3,
        ),
        _mk_task(
            tid="sql-an-saas-net-case-credited", family="sql-saas-billing", schema=s2, tables={
                **t2, "credits": {"columns": ["id", "tenant_id", "cents"], "rows": [[1, 1, 1500], [2, 3, 1200]]},
            },
            query=(
                "SELECT t.slug, "
                "COALESCE((SELECT SUM(i.cents) FROM invoices i WHERE i.tenant_id = t.id AND i.paid = 0), 0) - "
                "COALESCE((SELECT SUM(c.cents) FROM credits c WHERE c.tenant_id = t.id), 0) AS net_due, "
                "CASE WHEN COALESCE((SELECT SUM(i.cents) FROM invoices i WHERE i.tenant_id = t.id AND i.paid = 0), 0) > "
                "COALESCE((SELECT SUM(c.cents) FROM credits c WHERE c.tenant_id = t.id), 0) THEN 'owe' ELSE 'clear' END AS state "
                "FROM tenants t ORDER BY t.id;"
            ),
            bucket="analytical", pair_id="an-saas-credit-flip", features=["correlated-subquery", "case", "coalesce"], tier=3,
        ),
    ])

    # --- Domain 3: Clinic Triage & Lab Results ---
    s3 = (
        "CREATE TABLE patients (id INTEGER PRIMARY KEY, name TEXT NOT NULL, ward TEXT NOT NULL);\n"
        "CREATE TABLE labs (id INTEGER PRIMARY KEY, patient_id INTEGER NOT NULL REFERENCES patients(id), "
        "panel TEXT NOT NULL, score REAL);\n"
        "CREATE TABLE alerts (patient_id INTEGER NOT NULL, code TEXT NOT NULL);"
    )
    t3 = {
        "patients": {"columns": ["id", "name", "ward"], "rows": [
            [1, "Ana", "ICU"], [2, "Ben", "ICU"], [3, "Cyd", "GEN"], [4, "Dan", "GEN"]
        ]},
        "labs": {"columns": ["id", "patient_id", "panel", "score"], "rows": [
            [1, 1, "CBC", 4.5], [2, 1, "BMP", None], [3, 2, "CBC", 6.0],
            [4, 3, "CBC", None], [5, 3, "BMP", None], [6, 4, "CBC", 2.0],
        ]},
        "alerts": {"columns": ["patient_id", "code"], "rows": [[1, "HIGH"], [2, "HIGH"], [4, "LOW"]]},
    }
    tasks.extend([
        # Pair 3a/3b: COUNT(*) vs COUNT(score) with NULL lab readings
        _mk_task(
            tid="sql-an-clinic-count-star", family="sql-clinic-triage", schema=s3, tables=t3,
            query=(
                "SELECT p.ward, COUNT(*) AS lab_rows, ROUND(AVG(l.score), 2) AS avg_score "
                "FROM patients p JOIN labs l ON l.patient_id = p.id GROUP BY p.ward ORDER BY p.ward;"
            ),
            bucket="analytical", pair_id="an-clinic-count-null", features=["join", "group-by", "null-3vl"], tier=2,
        ),
        _mk_task(
            tid="sql-an-clinic-count-col", family="sql-clinic-triage", schema=s3, tables=t3,
            query=(
                "SELECT p.ward, COUNT(l.score) AS non_null_scores, ROUND(AVG(l.score), 2) AS avg_score "
                "FROM patients p JOIN labs l ON l.patient_id = p.id GROUP BY p.ward ORDER BY p.ward;"
            ),
            bucket="analytical", pair_id="an-clinic-count-null", features=["join", "group-by", "null-3vl"], tier=2,
        ),
        # Pair 3c/3d: INTERSECT vs EXCEPT patients with non-null labs & alerts
        _mk_task(
            tid="sql-an-clinic-intersect", family="sql-clinic-triage", schema=s3, tables=t3,
            query=(
                "SELECT patient_id FROM labs WHERE score IS NOT NULL "
                "INTERSECT SELECT patient_id FROM alerts ORDER BY patient_id;"
            ),
            bucket="analytical", pair_id="an-clinic-setop", features=["set-op", "null-3vl"], tier=2,
        ),
        _mk_task(
            tid="sql-an-clinic-except", family="sql-clinic-triage", schema=s3, tables=t3,
            query=(
                "SELECT id AS patient_id FROM patients "
                "EXCEPT SELECT patient_id FROM alerts ORDER BY patient_id;"
            ),
            bucket="analytical", pair_id="an-clinic-setop", features=["set-op"], tier=2,
        ),
        # Pair 3e/3f: SUM over all-NULL group returns NULL vs COALESCE(..., 0)
        _mk_task(
            tid="sql-an-clinic-sum-null", family="sql-clinic-triage", schema=s3, tables=t3,
            query=(
                "SELECT p.name, SUM(l.score) AS total_score FROM patients p "
                "LEFT JOIN labs l ON l.patient_id = p.id GROUP BY p.id, p.name ORDER BY p.id;"
            ),
            bucket="analytical", pair_id="an-clinic-sum-coalesce", features=["left-join", "group-by", "null-3vl"], tier=2,
        ),
        _mk_task(
            tid="sql-an-clinic-sum-coalesce", family="sql-clinic-triage", schema=s3, tables=t3,
            query=(
                "SELECT p.name, COALESCE(SUM(l.score), 0.0) AS total_score FROM patients p "
                "LEFT JOIN labs l ON l.patient_id = p.id GROUP BY p.id, p.name ORDER BY p.id;"
            ),
            bucket="analytical", pair_id="an-clinic-sum-coalesce", features=["left-join", "group-by", "coalesce"], tier=2,
        ),
    ])

    # --- Domain 4: Library Circulation ---
    s4 = (
        "CREATE TABLE members (id INTEGER PRIMARY KEY, name TEXT NOT NULL, branch TEXT NOT NULL);\n"
        "CREATE TABLE loans (id INTEGER PRIMARY KEY, member_id INTEGER, book TEXT NOT NULL, days_overdue INTEGER NOT NULL);\n"
        "CREATE TABLE waivers (member_id INTEGER);"
    )
    t4 = {
        "members": {"columns": ["id", "name", "branch"], "rows": [
            [1, "Eva", "north"], [2, "Fay", "north"], [3, "Gus", "south"], [4, "Hal", "south"]
        ]},
        "loans": {"columns": ["id", "member_id", "book", "days_overdue"], "rows": [
            [1, 1, "SQLite Internals", 5], [2, 1, "Compilers", 0], [3, 2, "Compilers", 3],
            [4, 3, "Algorithms", 7], [5, 3, "Databases", 2],
        ]},
        "waivers": {"columns": ["member_id"], "rows": [[2]]},
    }
    tasks.extend([
        # Pair 4a/4b: UNION vs UNION ALL member IDs across north branch and overdue loans
        _mk_task(
            tid="sql-an-lib-union", family="sql-library-circulation", schema=s4, tables=t4,
            query=(
                "SELECT id AS member_id FROM members WHERE branch = 'north' "
                "UNION SELECT member_id FROM loans WHERE days_overdue > 0 ORDER BY member_id;"
            ),
            bucket="analytical", pair_id="an-lib-union", features=["set-op"], tier=2,
        ),
        _mk_task(
            tid="sql-an-lib-union-all", family="sql-library-circulation", schema=s4, tables=t4,
            query=(
                "SELECT id AS member_id FROM members WHERE branch = 'north' "
                "UNION ALL SELECT member_id FROM loans WHERE days_overdue > 0 ORDER BY member_id;"
            ),
            bucket="analytical", pair_id="an-lib-union", features=["set-op"], tier=2,
        ),
        # Pair 4c/4d: NOT IN vs NOT EXISTS when waivers contains NULL
        _mk_task(
            tid="sql-an-lib-notin-null", family="sql-library-circulation", schema=s4,
            tables={**t4, "waivers": {"columns": ["member_id"], "rows": [[2], [None]]}},
            query=(
                "SELECT DISTINCT l.member_id FROM loans l "
                "WHERE l.days_overdue > 0 AND l.member_id NOT IN (SELECT member_id FROM waivers) ORDER BY l.member_id;"
            ),
            bucket="analytical", pair_id="an-lib-notin-vs-notexists", features=["null-3vl", "subquery"], tier=3,
        ),
        _mk_task(
            tid="sql-an-lib-notexists-null", family="sql-library-circulation", schema=s4,
            tables={**t4, "waivers": {"columns": ["member_id"], "rows": [[2], [None]]}},
            query=(
                "SELECT DISTINCT l.member_id FROM loans l "
                "WHERE l.days_overdue > 0 AND NOT EXISTS (SELECT 1 FROM waivers w WHERE w.member_id = l.member_id) "
                "ORDER BY l.member_id;"
            ),
            bucket="analytical", pair_id="an-lib-notin-vs-notexists", features=["null-3vl", "correlated-subquery"], tier=3,
        ),
        # Pair 4e/4f: Self-join pairs of members sharing a book vs branch summary
        _mk_task(
            tid="sql-an-lib-selfjoin-book", family="sql-library-circulation", schema=s4, tables=t4,
            query=(
                "SELECT l1.book, m1.name AS m1, m2.name AS m2 "
                "FROM loans l1 JOIN loans l2 ON l1.book = l2.book AND l1.member_id < l2.member_id "
                "JOIN members m1 ON m1.id = l1.member_id JOIN members m2 ON m2.id = l2.member_id ORDER BY l1.book;"
            ),
            bucket="analytical", pair_id="an-lib-selfjoin", features=["self-join", "join"], tier=3,
        ),
        _mk_task(
            tid="sql-an-lib-selfjoin-extra-loan", family="sql-library-circulation", schema=s4,
            tables={
                **t4,
                "loans": {
                    "columns": ["id", "member_id", "book", "days_overdue"],
                    "rows": [*t4["loans"]["rows"], [6, 4, "Algorithms", 1]],
                },
            },
            query=(
                "SELECT l1.book, m1.name AS m1, m2.name AS m2 "
                "FROM loans l1 JOIN loans l2 ON l1.book = l2.book AND l1.member_id < l2.member_id "
                "JOIN members m1 ON m1.id = l1.member_id JOIN members m2 ON m2.id = l2.member_id ORDER BY l1.book;"
            ),
            bucket="analytical", pair_id="an-lib-selfjoin", features=["self-join", "join"], tier=3,
        ),
    ])

    # --- Domain 5: HR Recruiting Pipeline ---
    s5 = (
        "CREATE TABLE jobs (id INTEGER PRIMARY KEY, title TEXT NOT NULL, dept TEXT NOT NULL);\n"
        "CREATE TABLE candidates (id INTEGER PRIMARY KEY, name TEXT NOT NULL, job_id INTEGER NOT NULL REFERENCES jobs(id));\n"
        "CREATE TABLE interviews (id INTEGER PRIMARY KEY, candidate_id INTEGER NOT NULL REFERENCES candidates(id), score INTEGER);"
    )
    t5 = {
        "jobs": {"columns": ["id", "title", "dept"], "rows": [[1, "Backend", "Eng"], [2, "ML", "Eng"], [3, "PM", "Prod"]]},
        "candidates": {"columns": ["id", "name", "job_id"], "rows": [
            [1, "Ivy", 1], [2, "Jay", 1], [3, "Kim", 2], [4, "Leo", 3], [5, "Mia", 3]
        ]},
        "interviews": {"columns": ["id", "candidate_id", "score"], "rows": [
            [1, 1, 90], [2, 1, 80], [3, 2, 70], [4, 3, 95], [5, 4, 60], [6, 4, None],
        ]},
    }
    tasks.extend([
        _mk_task(
            tid="sql-an-hr-above-dept-avg", family="sql-hr-recruiting", schema=s5, tables=t5,
            query=(
                "SELECT c.name, j.dept, AVG(i.score) AS cand_avg "
                "FROM candidates c JOIN jobs j ON j.id = c.job_id JOIN interviews i ON i.candidate_id = c.id "
                "GROUP BY c.id, c.name, j.dept "
                "HAVING AVG(i.score) > (SELECT AVG(i2.score) FROM interviews i2 JOIN candidates c2 ON c2.id = i2.candidate_id "
                "JOIN jobs j2 ON j2.id = c2.job_id WHERE j2.dept = j.dept) ORDER BY c.id;"
            ),
            bucket="analytical", pair_id="an-hr-corr-avg", features=["correlated-subquery", "group-by", "having"], tier=3,
        ),
        _mk_task(
            tid="sql-an-hr-gte-dept-avg", family="sql-hr-recruiting", schema=s5, tables=t5,
            query=(
                "SELECT c.name, j.dept, AVG(i.score) AS cand_avg "
                "FROM candidates c JOIN jobs j ON j.id = c.job_id JOIN interviews i ON i.candidate_id = c.id "
                "GROUP BY c.id, c.name, j.dept "
                "HAVING AVG(i.score) >= (SELECT AVG(i2.score) FROM interviews i2 JOIN candidates c2 ON c2.id = i2.candidate_id "
                "JOIN jobs j2 ON j2.id = c2.job_id WHERE j2.dept = j.dept) ORDER BY c.id;"
            ),
            bucket="analytical", pair_id="an-hr-corr-avg", features=["correlated-subquery", "group-by", "having"], tier=3,
        ),
        _mk_task(
            tid="sql-an-hr-no-interview", family="sql-hr-recruiting", schema=s5, tables=t5,
            query=(
                "SELECT c.name, j.title FROM candidates c JOIN jobs j ON j.id = c.job_id "
                "LEFT JOIN interviews i ON i.candidate_id = c.id WHERE i.id IS NULL ORDER BY c.id;"
            ),
            bucket="analytical", pair_id="an-hr-anti-join", features=["left-join", "null-3vl"], tier=2,
        ),
        _mk_task(
            tid="sql-an-hr-with-interview", family="sql-hr-recruiting", schema=s5, tables=t5,
            query=(
                "SELECT DISTINCT c.name, j.title FROM candidates c JOIN jobs j ON j.id = c.job_id "
                "LEFT JOIN interviews i ON i.candidate_id = c.id WHERE i.id IS NOT NULL ORDER BY c.id;"
            ),
            bucket="analytical", pair_id="an-hr-anti-join", features=["left-join", "distinct"], tier=2,
        ),
        _mk_task(
            tid="sql-an-hr-nullif-rate-base", family="sql-hr-recruiting", schema=s5, tables=t5,
            query=(
                "SELECT j.dept, COUNT(i.id) AS total_iv, COUNT(i.score) AS scored_iv, "
                "ROUND(100.0 * COUNT(i.score) / NULLIF(COUNT(i.id), 0), 1) AS scored_pct "
                "FROM jobs j LEFT JOIN candidates c ON c.job_id = j.id LEFT JOIN interviews i ON i.candidate_id = c.id "
                "GROUP BY j.dept ORDER BY j.dept;"
            ),
            bucket="analytical", pair_id="an-hr-nullif", features=["left-join", "group-by", "null-3vl"], tier=3,
        ),
        _mk_task(
            tid="sql-an-hr-nullif-rate-empty-dept", family="sql-hr-recruiting", schema=s5,
            tables={**t5, "jobs": {"columns": ["id", "title", "dept"], "rows": [*t5["jobs"]["rows"], [4, "Counsel", "Legal"]]}},
            query=(
                "SELECT j.dept, COUNT(i.id) AS total_iv, COUNT(i.score) AS scored_iv, "
                "ROUND(100.0 * COUNT(i.score) / NULLIF(COUNT(i.id), 0), 1) AS scored_pct "
                "FROM jobs j LEFT JOIN candidates c ON c.job_id = j.id LEFT JOIN interviews i ON i.candidate_id = c.id "
                "GROUP BY j.dept ORDER BY j.dept;"
            ),
            bucket="analytical", pair_id="an-hr-nullif", features=["left-join", "group-by", "null-3vl"], tier=3,
        ),
    ])

    # --- Domain 6: Supply Chain Procurement ---
    s6 = (
        "CREATE TABLE suppliers (id INTEGER PRIMARY KEY, name TEXT NOT NULL, country TEXT NOT NULL);\n"
        "CREATE TABLE parts (id INTEGER PRIMARY KEY, sku TEXT NOT NULL, critical INTEGER NOT NULL);\n"
        "CREATE TABLE shipments (id INTEGER PRIMARY KEY, supplier_id INTEGER NOT NULL, part_id INTEGER NOT NULL, qty INTEGER NOT NULL, defects INTEGER NOT NULL);"
    )
    t6 = {
        "suppliers": {"columns": ["id", "name", "country"], "rows": [
            [1, "Apex", "DE"], [2, "Bolt", "JP"], [3, "Crest", "US"], [4, "Dune", "DE"]
        ]},
        "parts": {"columns": ["id", "sku", "critical"], "rows": [[1, "P-10", 1], [2, "P-20", 1], [3, "P-30", 0]]},
        "shipments": {"columns": ["id", "supplier_id", "part_id", "qty", "defects"], "rows": [
            [1, 1, 1, 100, 2], [2, 1, 2, 50, 0], [3, 2, 1, 80, 5], [4, 2, 3, 200, 1], [5, 3, 3, 120, 0]
        ]},
    }
    tasks.extend([
        _mk_task(
            tid="sql-an-sup-all-critical", family="sql-supply-procurement", schema=s6, tables=t6,
            query=(
                "SELECT s.name FROM suppliers s JOIN shipments sh ON sh.supplier_id = s.id "
                "JOIN parts p ON p.id = sh.part_id WHERE p.critical = 1 "
                "GROUP BY s.id, s.name HAVING COUNT(DISTINCT p.id) = (SELECT COUNT(*) FROM parts WHERE critical = 1) ORDER BY s.id;"
            ),
            bucket="analytical", pair_id="an-sup-division", features=["join", "group-by", "having", "subquery"], tier=3,
        ),
        _mk_task(
            tid="sql-an-sup-any-critical", family="sql-supply-procurement", schema=s6, tables=t6,
            query=(
                "SELECT s.name FROM suppliers s JOIN shipments sh ON sh.supplier_id = s.id "
                "JOIN parts p ON p.id = sh.part_id WHERE p.critical = 1 "
                "GROUP BY s.id, s.name HAVING COUNT(DISTINCT p.id) >= 1 ORDER BY s.id;"
            ),
            bucket="analytical", pair_id="an-sup-division", features=["join", "group-by", "having"], tier=2,
        ),
        _mk_task(
            tid="sql-an-sup-defect-case-base", family="sql-supply-procurement", schema=s6, tables=t6,
            query=(
                "SELECT s.name, SUM(sh.defects) AS total_def, "
                "CASE WHEN SUM(sh.defects) = 0 THEN 'zero' WHEN SUM(sh.defects) <= 2 THEN 'low' ELSE 'high' END AS grade "
                "FROM suppliers s JOIN shipments sh ON sh.supplier_id = s.id GROUP BY s.id, s.name ORDER BY s.id;"
            ),
            bucket="analytical", pair_id="an-sup-grade", features=["join", "group-by", "case"], tier=2,
        ),
        _mk_task(
            tid="sql-an-sup-defect-case-left", family="sql-supply-procurement", schema=s6, tables=t6,
            query=(
                "SELECT s.name, COALESCE(SUM(sh.defects), 0) AS total_def, "
                "CASE WHEN COALESCE(SUM(sh.defects), 0) = 0 THEN 'zero' WHEN SUM(sh.defects) <= 2 THEN 'low' ELSE 'high' END AS grade "
                "FROM suppliers s LEFT JOIN shipments sh ON sh.supplier_id = s.id GROUP BY s.id, s.name ORDER BY s.id;"
            ),
            bucket="analytical", pair_id="an-sup-grade", features=["left-join", "group-by", "case", "coalesce"], tier=2,
        ),
        _mk_task(
            tid="sql-an-sup-de-except", family="sql-supply-procurement", schema=s6, tables=t6,
            query=(
                "SELECT id FROM suppliers WHERE country = 'DE' EXCEPT SELECT supplier_id FROM shipments;"
            ),
            bucket="analytical", pair_id="an-sup-setop", features=["set-op", "unordered"], tier=2,
        ),
        _mk_task(
            tid="sql-an-sup-de-intersect", family="sql-supply-procurement", schema=s6, tables=t6,
            query=(
                "SELECT id FROM suppliers WHERE country = 'DE' INTERSECT SELECT supplier_id FROM shipments;"
            ),
            bucket="analytical", pair_id="an-sup-setop", features=["set-op", "unordered"], tier=2,
        ),
    ])

    # --- Domain 7: Airline Operations ---
    s7 = (
        "CREATE TABLE flights (id INTEGER PRIMARY KEY, code TEXT NOT NULL, origin TEXT NOT NULL, dest TEXT NOT NULL, delay_min INTEGER);\n"
        "CREATE TABLE crew (id INTEGER PRIMARY KEY, name TEXT NOT NULL, role TEXT NOT NULL);\n"
        "CREATE TABLE assignments (flight_id INTEGER NOT NULL, crew_id INTEGER NOT NULL);"
    )
    t7 = {
        "flights": {"columns": ["id", "code", "origin", "dest", "delay_min"], "rows": [
            [1, "AA10", "SFO", "DEN", 15], [2, "AA20", "DEN", "JFK", 0],
            [3, "AA30", "SFO", "LAX", None], [4, "AA40", "LAX", "JFK", 40], [5, "AA50", "DEN", "ORD", 25]
        ]},
        "crew": {"columns": ["id", "name", "role"], "rows": [[1, "Pat", "pilot"], [2, "Quinn", "pilot"], [3, "Ray", "attendant"]]},
        "assignments": {"columns": ["flight_id", "crew_id"], "rows": [[1, 1], [2, 1], [3, 2], [4, 2], [1, 3], [5, 3]]},
    }
    tasks.extend([
        _mk_task(
            tid="sql-an-air-one-stop", family="sql-airline-ops", schema=s7, tables=t7,
            query=(
                "SELECT f1.code AS leg1, f1.dest AS hub, f2.code AS leg2, COALESCE(f1.delay_min, 0) + COALESCE(f2.delay_min, 0) AS total_delay "
                "FROM flights f1 JOIN flights f2 ON f1.dest = f2.origin WHERE f1.origin = 'SFO' AND f2.dest = 'JFK' ORDER BY f1.id;"
            ),
            bucket="analytical", pair_id="an-air-conn", features=["self-join", "coalesce"], tier=3,
        ),
        _mk_task(
            tid="sql-an-air-one-stop-strict-delay", family="sql-airline-ops", schema=s7, tables=t7,
            query=(
                "SELECT f1.code AS leg1, f1.dest AS hub, f2.code AS leg2, f1.delay_min + f2.delay_min AS total_delay "
                "FROM flights f1 JOIN flights f2 ON f1.dest = f2.origin WHERE f1.origin = 'SFO' AND f2.dest = 'JFK' ORDER BY f1.id;"
            ),
            bucket="analytical", pair_id="an-air-conn", features=["self-join", "null-3vl"], tier=3,
        ),
        _mk_task(
            tid="sql-an-air-pilot-delays", family="sql-airline-ops", schema=s7, tables=t7,
            query=(
                "SELECT c.name, COUNT(a.flight_id) AS flights, SUM(COALESCE(f.delay_min, 0)) AS sum_delay "
                "FROM crew c JOIN assignments a ON a.crew_id = c.id JOIN flights f ON f.id = a.flight_id "
                "WHERE c.role = 'pilot' GROUP BY c.id, c.name ORDER BY sum_delay DESC;"
            ),
            bucket="analytical", pair_id="an-air-role", features=["join", "group-by", "coalesce"], tier=2,
        ),
        _mk_task(
            tid="sql-an-air-all-crew-delays", family="sql-airline-ops", schema=s7, tables=t7,
            query=(
                "SELECT c.name, COUNT(a.flight_id) AS flights, SUM(COALESCE(f.delay_min, 0)) AS sum_delay "
                "FROM crew c JOIN assignments a ON a.crew_id = c.id JOIN flights f ON f.id = a.flight_id "
                "GROUP BY c.id, c.name ORDER BY sum_delay DESC, c.id;"
            ),
            bucket="analytical", pair_id="an-air-role", features=["join", "group-by", "coalesce"], tier=2,
        ),
        _mk_task(
            tid="sql-an-air-hub-count-base", family="sql-airline-ops", schema=s7, tables=t7,
            query=(
                "SELECT origin, COUNT(*) AS departures FROM flights GROUP BY origin HAVING COUNT(*) >= 2;"
            ),
            bucket="analytical", pair_id="an-air-hub", features=["group-by", "having", "unordered"], tier=2,
        ),
        _mk_task(
            tid="sql-an-air-hub-count-delayed", family="sql-airline-ops", schema=s7, tables=t7,
            query=(
                "SELECT origin, COUNT(*) AS departures FROM flights WHERE delay_min > 0 GROUP BY origin HAVING COUNT(*) >= 1 ORDER BY origin;"
            ),
            bucket="analytical", pair_id="an-air-hub", features=["group-by", "having", "null-3vl"], tier=2,
        ),
    ])

    # --- Domain 8: Bug Tracker Triage ---
    s8 = (
        "CREATE TABLE issues (id INTEGER PRIMARY KEY, title TEXT NOT NULL, state TEXT NOT NULL, priority INTEGER NOT NULL);\n"
        "CREATE TABLE issue_labels (issue_id INTEGER NOT NULL, label TEXT NOT NULL);\n"
        "CREATE TABLE comments (id INTEGER PRIMARY KEY, issue_id INTEGER NOT NULL, author TEXT NOT NULL);"
    )
    t8 = {
        "issues": {"columns": ["id", "title", "state", "priority"], "rows": [
            [1, "Crash on nil", "open", 1], [2, "Slow join", "open", 2],
            [3, "Typo in docs", "closed", 3], [4, "Memory leak", "open", 1]
        ]},
        "issue_labels": {"columns": ["issue_id", "label"], "rows": [
            [1, "bug"], [1, "p0"], [2, "perf"], [3, "docs"]
        ]},
        "comments": {"columns": ["id", "issue_id", "author"], "rows": [
            [1, 1, "alice"], [2, 1, "bob"], [3, 1, "alice"], [4, 2, "cara"]
        ]},
    }
    tasks.extend([
        _mk_task(
            tid="sql-an-bug-unlabeled", family="sql-bugtracker-triage", schema=s8, tables=t8,
            query=(
                "SELECT i.id, i.title FROM issues i "
                "WHERE NOT EXISTS (SELECT 1 FROM issue_labels l WHERE l.issue_id = i.id) ORDER BY i.id;"
            ),
            bucket="analytical", pair_id="an-bug-label-exists", features=["correlated-subquery"], tier=2,
        ),
        _mk_task(
            tid="sql-an-bug-labeled", family="sql-bugtracker-triage", schema=s8, tables=t8,
            query=(
                "SELECT i.id, i.title FROM issues i "
                "WHERE EXISTS (SELECT 1 FROM issue_labels l WHERE l.issue_id = i.id) ORDER BY i.id;"
            ),
            bucket="analytical", pair_id="an-bug-label-exists", features=["correlated-subquery"], tier=2,
        ),
        _mk_task(
            tid="sql-an-bug-comment-distinct", family="sql-bugtracker-triage", schema=s8, tables=t8,
            query=(
                "SELECT i.id, COUNT(c.id) AS total_comments, COUNT(DISTINCT c.author) AS unique_authors "
                "FROM issues i LEFT JOIN comments c ON c.issue_id = i.id GROUP BY i.id ORDER BY i.id;"
            ),
            bucket="analytical", pair_id="an-bug-join-fanout", features=["left-join", "group-by", "distinct"], tier=3,
        ),
        _mk_task(
            tid="sql-an-bug-comment-fanout-bug", family="sql-bugtracker-triage", schema=s8, tables=t8,
            query=(
                "SELECT i.id, COUNT(c.id) AS joined_rows, COUNT(DISTINCT c.id) AS distinct_comments "
                "FROM issues i LEFT JOIN issue_labels l ON l.issue_id = i.id "
                "LEFT JOIN comments c ON c.issue_id = i.id GROUP BY i.id ORDER BY i.id;"
            ),
            bucket="analytical", pair_id="an-bug-join-fanout", features=["left-join", "group-by", "distinct"], tier=3,
        ),
        _mk_task(
            tid="sql-an-bug-open-p1", family="sql-bugtracker-triage", schema=s8, tables=t8,
            query=(
                "SELECT state, COUNT(*) AS cnt, MIN(priority) AS top_prio FROM issues GROUP BY state ORDER BY state;"
            ),
            bucket="analytical", pair_id="an-bug-state-group", features=["group-by"], tier=1,
        ),
        _mk_task(
            tid="sql-an-bug-open-p1-filtered", family="sql-bugtracker-triage", schema=s8, tables=t8,
            query=(
                "SELECT state, COUNT(*) AS cnt, MIN(priority) AS top_prio FROM issues WHERE priority <= 2 GROUP BY state ORDER BY state;"
            ),
            bucket="analytical", pair_id="an-bug-state-group", features=["group-by"], tier=1,
        ),
    ])

    # --- Domain 9: Academic Registrar ---
    s9 = (
        "CREATE TABLE students (id INTEGER PRIMARY KEY, name TEXT NOT NULL, major TEXT NOT NULL);\n"
        "CREATE TABLE courses (code TEXT PRIMARY KEY, credits INTEGER NOT NULL);\n"
        "CREATE TABLE enrollments (student_id INTEGER NOT NULL, course_code TEXT NOT NULL, grade TEXT);"
    )
    t9 = {
        "students": {"columns": ["id", "name", "major"], "rows": [[1, "Sam", "CS"], [2, "Tia", "CS"], [3, "Uma", "Math"]]},
        "courses": {"columns": ["code", "credits"], "rows": [["CS101", 4], ["CS201", 4], ["M101", 3]]},
        "enrollments": {"columns": ["student_id", "course_code", "grade"], "rows": [
            [1, "CS101", "A"], [1, "CS201", "B"], [2, "CS101", "C"], [2, "M101", None], [3, "M101", "A"]
        ]},
    }
    tasks.extend([
        _mk_task(
            tid="sql-an-acad-gpa-graded", family="sql-academic-registrar", schema=s9, tables=t9,
            query=(
                "SELECT s.name, ROUND(SUM(c.credits * CASE e.grade WHEN 'A' THEN 4.0 WHEN 'B' THEN 3.0 WHEN 'C' THEN 2.0 ELSE 0.0 END) "
                "/ SUM(c.credits), 2) AS gpa "
                "FROM students s JOIN enrollments e ON e.student_id = s.id JOIN courses c ON c.code = e.course_code "
                "WHERE e.grade IS NOT NULL GROUP BY s.id, s.name ORDER BY s.id;"
            ),
            bucket="analytical", pair_id="an-acad-gpa-null", features=["join", "case", "group-by", "null-3vl"], tier=3,
        ),
        _mk_task(
            tid="sql-an-acad-gpa-include-null", family="sql-academic-registrar", schema=s9, tables=t9,
            query=(
                "SELECT s.name, ROUND(SUM(c.credits * CASE e.grade WHEN 'A' THEN 4.0 WHEN 'B' THEN 3.0 WHEN 'C' THEN 2.0 ELSE 0.0 END) "
                "/ SUM(c.credits), 2) AS gpa "
                "FROM students s JOIN enrollments e ON e.student_id = s.id JOIN courses c ON c.code = e.course_code "
                "GROUP BY s.id, s.name ORDER BY s.id;"
            ),
            bucket="analytical", pair_id="an-acad-gpa-null", features=["join", "case", "group-by", "null-3vl"], tier=3,
        ),
        _mk_task(
            tid="sql-an-acad-missing-cs", family="sql-academic-registrar", schema=s9, tables=t9,
            query=(
                "SELECT code FROM courses WHERE code LIKE 'CS%' EXCEPT SELECT course_code FROM enrollments WHERE student_id = 2 ORDER BY code;"
            ),
            bucket="analytical", pair_id="an-acad-except", features=["set-op"], tier=2,
        ),
        _mk_task(
            tid="sql-an-acad-missing-cs-s1", family="sql-academic-registrar", schema=s9, tables=t9,
            query=(
                "SELECT code FROM courses WHERE code LIKE 'CS%' EXCEPT SELECT course_code FROM enrollments WHERE student_id = 1 ORDER BY code;"
            ),
            bucket="analytical", pair_id="an-acad-except", features=["set-op"], tier=2,
        ),
        _mk_task(
            tid="sql-an-acad-major-credits", family="sql-academic-registrar", schema=s9, tables=t9,
            query=(
                "SELECT s.major, SUM(c.credits) AS total_cr FROM students s JOIN enrollments e ON e.student_id = s.id "
                "JOIN courses c ON c.code = e.course_code GROUP BY s.major;"
            ),
            bucket="analytical", pair_id="an-acad-major", features=["join", "group-by", "unordered"], tier=2,
        ),
        _mk_task(
            tid="sql-an-acad-major-credits-a-only", family="sql-academic-registrar", schema=s9, tables=t9,
            query=(
                "SELECT s.major, SUM(c.credits) AS total_cr FROM students s JOIN enrollments e ON e.student_id = s.id "
                "JOIN courses c ON c.code = e.course_code WHERE e.grade = 'A' GROUP BY s.major;"
            ),
            bucket="analytical", pair_id="an-acad-major", features=["join", "group-by", "unordered"], tier=2,
        ),
    ])

    # --- Domain 10: AdTech Funnel Attribution ---
    s10 = (
        "CREATE TABLE campaigns (id INTEGER PRIMARY KEY, channel TEXT NOT NULL, budget INTEGER NOT NULL);\n"
        "CREATE TABLE clicks (id INTEGER PRIMARY KEY, campaign_id INTEGER NOT NULL, cost INTEGER NOT NULL);\n"
        "CREATE TABLE conversions (id INTEGER PRIMARY KEY, click_id INTEGER NOT NULL, rev INTEGER NOT NULL);"
    )
    t10 = {
        "campaigns": {"columns": ["id", "channel", "budget"], "rows": [[1, "search", 500], [2, "social", 400], [3, "display", 300]]},
        "clicks": {"columns": ["id", "campaign_id", "cost"], "rows": [[10, 1, 50], [11, 1, 40], [12, 2, 60], [13, 2, 30]]},
        "conversions": {"columns": ["id", "click_id", "rev"], "rows": [[100, 10, 200], [101, 10, 100], [102, 12, 80]]},
    }
    tasks.extend([
        _mk_task(
            tid="sql-an-ad-roas-left", family="sql-adtech-attribution", schema=s10, tables=t10,
            query=(
                "SELECT ca.channel, COUNT(DISTINCT cl.id) AS clicks, COALESCE(SUM(cv.rev), 0) AS rev "
                "FROM campaigns ca LEFT JOIN clicks cl ON cl.campaign_id = ca.id "
                "LEFT JOIN conversions cv ON cv.click_id = cl.id GROUP BY ca.id, ca.channel ORDER BY ca.id;"
            ),
            bucket="analytical", pair_id="an-ad-join-type", features=["left-join", "group-by", "distinct", "coalesce"], tier=3,
        ),
        _mk_task(
            tid="sql-an-ad-roas-inner", family="sql-adtech-attribution", schema=s10, tables=t10,
            query=(
                "SELECT ca.channel, COUNT(DISTINCT cl.id) AS clicks, COALESCE(SUM(cv.rev), 0) AS rev "
                "FROM campaigns ca JOIN clicks cl ON cl.campaign_id = ca.id "
                "JOIN conversions cv ON cv.click_id = cl.id GROUP BY ca.id, ca.channel ORDER BY ca.id;"
            ),
            bucket="analytical", pair_id="an-ad-join-type", features=["join", "group-by", "distinct", "coalesce"], tier=3,
        ),
        _mk_task(
            tid="sql-an-ad-click-cost-dedup", family="sql-adtech-attribution", schema=s10, tables=t10,
            query=(
                "SELECT ca.channel, (SELECT COALESCE(SUM(cl.cost), 0) FROM clicks cl WHERE cl.campaign_id = ca.id) AS spend, "
                "(SELECT COALESCE(SUM(cv.rev), 0) FROM clicks cl JOIN conversions cv ON cv.click_id = cl.id WHERE cl.campaign_id = ca.id) AS rev "
                "FROM campaigns ca ORDER BY ca.id;"
            ),
            bucket="analytical", pair_id="an-ad-fanout", features=["correlated-subquery", "coalesce"], tier=3,
        ),
        _mk_task(
            tid="sql-an-ad-click-cost-fanout", family="sql-adtech-attribution", schema=s10, tables=t10,
            query=(
                "SELECT ca.channel, COALESCE(SUM(cl.cost), 0) AS raw_joined_cost, COALESCE(SUM(cv.rev), 0) AS rev "
                "FROM campaigns ca LEFT JOIN clicks cl ON cl.campaign_id = ca.id "
                "LEFT JOIN conversions cv ON cv.click_id = cl.id GROUP BY ca.id, ca.channel ORDER BY ca.id;"
            ),
            bucket="analytical", pair_id="an-ad-fanout", features=["left-join", "group-by", "coalesce"], tier=3,
        ),
        _mk_task(
            tid="sql-an-ad-profitable-channels", family="sql-adtech-attribution", schema=s10, tables=t10,
            query=(
                "SELECT ca.channel FROM campaigns ca "
                "WHERE (SELECT COALESCE(SUM(cv.rev), 0) FROM clicks cl JOIN conversions cv ON cv.click_id = cl.id WHERE cl.campaign_id = ca.id) "
                "> (SELECT COALESCE(SUM(cl.cost), 0) FROM clicks cl WHERE cl.campaign_id = ca.id) ORDER BY ca.id;"
            ),
            bucket="analytical", pair_id="an-ad-profit", features=["correlated-subquery"], tier=3,
        ),
        _mk_task(
            tid="sql-an-ad-unprofitable-channels", family="sql-adtech-attribution", schema=s10, tables=t10,
            query=(
                "SELECT ca.channel FROM campaigns ca "
                "WHERE (SELECT COALESCE(SUM(cv.rev), 0) FROM clicks cl JOIN conversions cv ON cv.click_id = cl.id WHERE cl.campaign_id = ca.id) "
                "<= (SELECT COALESCE(SUM(cl.cost), 0) FROM clicks cl WHERE cl.campaign_id = ca.id) ORDER BY ca.id;"
            ),
            bucket="analytical", pair_id="an-ad-profit", features=["correlated-subquery"], tier=3,
        ),
    ])

    # --- Domain 11: Real Estate Listings & Offers ---
    s11 = (
        "CREATE TABLE properties (id INTEGER PRIMARY KEY, city TEXT NOT NULL, ask_price INTEGER NOT NULL);\n"
        "CREATE TABLE offers (id INTEGER PRIMARY KEY, prop_id INTEGER NOT NULL, buyer TEXT NOT NULL, amount INTEGER NOT NULL, contingent INTEGER NOT NULL);\n"
        "CREATE TABLE excluded_buyers (buyer TEXT);"
    )
    t11 = {
        "properties": {"columns": ["id", "city", "ask_price"], "rows": [
            [1, "Austin", 500], [2, "Austin", 700], [3, "Denver", 600], [4, "Denver", 450]
        ]},
        "offers": {"columns": ["id", "prop_id", "buyer", "amount", "contingent"], "rows": [
            [1, 1, "B1", 510, 0], [2, 1, "B2", 525, 1], [3, 2, "B1", 680, 0], [4, 3, "B3", 610, 0], [5, 3, "B4", 605, 0]
        ]},
        "excluded_buyers": {"columns": ["buyer"], "rows": [["B2"]]},
    }
    tasks.extend([
        _mk_task(
            tid="sql-an-re-top-offer", family="sql-real-estate-listings", schema=s11, tables=t11,
            query=(
                "SELECT p.id, p.city, o.buyer, o.amount FROM properties p JOIN offers o ON o.prop_id = p.id "
                "WHERE o.amount = (SELECT MAX(o2.amount) FROM offers o2 WHERE o2.prop_id = p.id) ORDER BY p.id;"
            ),
            bucket="analytical", pair_id="an-re-max-offer", features=["correlated-subquery", "join"], tier=3,
        ),
        _mk_task(
            tid="sql-an-re-top-noncontingent", family="sql-real-estate-listings", schema=s11, tables=t11,
            query=(
                "SELECT p.id, p.city, o.buyer, o.amount FROM properties p JOIN offers o ON o.prop_id = p.id "
                "WHERE o.contingent = 0 AND o.amount = (SELECT MAX(o2.amount) FROM offers o2 WHERE o2.prop_id = p.id AND o2.contingent = 0) ORDER BY p.id;"
            ),
            bucket="analytical", pair_id="an-re-max-offer", features=["correlated-subquery", "join"], tier=3,
        ),
        _mk_task(
            tid="sql-an-re-multi-bid", family="sql-real-estate-listings", schema=s11, tables=t11,
            query=(
                "SELECT prop_id, COUNT(DISTINCT buyer) AS bidders, MAX(amount) AS high_bid "
                "FROM offers GROUP BY prop_id HAVING COUNT(DISTINCT buyer) >= 2 ORDER BY prop_id;"
            ),
            bucket="analytical", pair_id="an-re-having", features=["group-by", "having", "distinct"], tier=2,
        ),
        _mk_task(
            tid="sql-an-re-single-bid", family="sql-real-estate-listings", schema=s11, tables=t11,
            query=(
                "SELECT prop_id, COUNT(DISTINCT buyer) AS bidders, MAX(amount) AS high_bid "
                "FROM offers GROUP BY prop_id HAVING COUNT(DISTINCT buyer) = 1 ORDER BY prop_id;"
            ),
            bucket="analytical", pair_id="an-re-having", features=["group-by", "having", "distinct"], tier=2,
        ),
        _mk_task(
            tid="sql-an-re-excl-clean", family="sql-real-estate-listings", schema=s11, tables=t11,
            query=(
                "SELECT id, buyer, amount FROM offers WHERE buyer NOT IN (SELECT buyer FROM excluded_buyers) ORDER BY id;"
            ),
            bucket="analytical", pair_id="an-re-notin-null", features=["null-3vl", "subquery"], tier=3,
        ),
        _mk_task(
            tid="sql-an-re-excl-null", family="sql-real-estate-listings", schema=s11,
            tables={**t11, "excluded_buyers": {"columns": ["buyer"], "rows": [["B2"], [None]]}},
            query=(
                "SELECT id, buyer, amount FROM offers WHERE buyer NOT IN (SELECT buyer FROM excluded_buyers) ORDER BY id;"
            ),
            bucket="analytical", pair_id="an-re-notin-null", features=["null-3vl", "subquery"], tier=3,
        ),
    ])

    # --- Domain 12: Fleet Logistics & Maintenance ---
    s12 = (
        "CREATE TABLE vehicles (id INTEGER PRIMARY KEY, plate TEXT NOT NULL, depot TEXT NOT NULL);\n"
        "CREATE TABLE trips (id INTEGER PRIMARY KEY, vehicle_id INTEGER NOT NULL, miles INTEGER NOT NULL, fault_code TEXT);\n"
        "CREATE TABLE maintenance (id INTEGER PRIMARY KEY, vehicle_id INTEGER NOT NULL, cost INTEGER NOT NULL);"
    )
    t12 = {
        "vehicles": {"columns": ["id", "plate", "depot"], "rows": [
            [1, "TRK-1", "east"], [2, "TRK-2", "east"], [3, "TRK-3", "west"], [4, "TRK-4", "west"]
        ]},
        "trips": {"columns": ["id", "vehicle_id", "miles", "fault_code"], "rows": [
            [1, 1, 300, None], [2, 1, 250, "E12"], [3, 2, 100, None], [4, 3, 450, "E07"], [5, 3, 200, "E07"]
        ]},
        "maintenance": {"columns": ["id", "vehicle_id", "cost"], "rows": [[1, 1, 500], [2, 3, 900]]},
    }
    tasks.extend([
        _mk_task(
            tid="sql-an-flt-fault-counts", family="sql-fleet-logistics", schema=s12, tables=t12,
            query=(
                "SELECT v.plate, COUNT(t.id) AS trips, COUNT(t.fault_code) AS faults, COUNT(DISTINCT t.fault_code) AS uniq_faults "
                "FROM vehicles v LEFT JOIN trips t ON t.vehicle_id = v.id GROUP BY v.id, v.plate ORDER BY v.id;"
            ),
            bucket="analytical", pair_id="an-flt-faults", features=["left-join", "group-by", "distinct", "null-3vl"], tier=3,
        ),
        _mk_task(
            tid="sql-an-flt-fault-inner", family="sql-fleet-logistics", schema=s12, tables=t12,
            query=(
                "SELECT v.plate, COUNT(t.id) AS trips, COUNT(t.fault_code) AS faults, COUNT(DISTINCT t.fault_code) AS uniq_faults "
                "FROM vehicles v JOIN trips t ON t.vehicle_id = v.id WHERE t.fault_code IS NOT NULL GROUP BY v.id, v.plate ORDER BY v.id;"
            ),
            bucket="analytical", pair_id="an-flt-faults", features=["join", "group-by", "distinct", "null-3vl"], tier=3,
        ),
        _mk_task(
            tid="sql-an-flt-unserviced", family="sql-fleet-logistics", schema=s12, tables=t12,
            query=(
                "SELECT v.plate, v.depot FROM vehicles v LEFT JOIN maintenance m ON m.vehicle_id = v.id WHERE m.id IS NULL ORDER BY v.id;"
            ),
            bucket="analytical", pair_id="an-flt-maint", features=["left-join", "null-3vl"], tier=2,
        ),
        _mk_task(
            tid="sql-an-flt-serviced", family="sql-fleet-logistics", schema=s12, tables=t12,
            query=(
                "SELECT v.plate, v.depot, m.cost FROM vehicles v JOIN maintenance m ON m.vehicle_id = v.id ORDER BY v.id;"
            ),
            bucket="analytical", pair_id="an-flt-maint", features=["join"], tier=2,
        ),
        _mk_task(
            tid="sql-an-flt-util-band", family="sql-fleet-logistics", schema=s12, tables=t12,
            query=(
                "SELECT v.depot, SUM(COALESCE(t.miles, 0)) AS miles, "
                "CASE WHEN SUM(COALESCE(t.miles, 0)) >= 600 THEN 'heavy' ELSE 'normal' END AS band "
                "FROM vehicles v LEFT JOIN trips t ON t.vehicle_id = v.id GROUP BY v.depot ORDER BY v.depot;"
            ),
            bucket="analytical", pair_id="an-flt-band", features=["left-join", "group-by", "case", "coalesce"], tier=2,
        ),
        _mk_task(
            tid="sql-an-flt-util-band-extra", family="sql-fleet-logistics", schema=s12,
            tables={**t12, "trips": {"columns": ["id", "vehicle_id", "miles", "fault_code"], "rows": [*t12["trips"]["rows"], [6, 2, 150, None]]}},
            query=(
                "SELECT v.depot, SUM(COALESCE(t.miles, 0)) AS miles, "
                "CASE WHEN SUM(COALESCE(t.miles, 0)) >= 600 THEN 'heavy' ELSE 'normal' END AS band "
                "FROM vehicles v LEFT JOIN trips t ON t.vehicle_id = v.id GROUP BY v.depot ORDER BY v.depot;"
            ),
            bucket="analytical", pair_id="an-flt-band", features=["left-join", "group-by", "case", "coalesce"], tier=2,
        ),
    ])

    return tasks


# ===========================================================================
# Category 2: Window Functions & Recursive CTEs (10 domains x 6 = 60 tasks)
# ===========================================================================

def build_window_cte_tasks() -> list[dict[str, Any]]:
    tasks: list[dict[str, Any]] = []

    # --- Domain 13: Manufacturing BOM Recursive Explosion ---
    s13 = (
        "CREATE TABLE parts (id TEXT PRIMARY KEY, unit_cost INTEGER NOT NULL);\n"
        "CREATE TABLE bom (parent_id TEXT NOT NULL, child_id TEXT NOT NULL, qty INTEGER NOT NULL);"
    )
    t13 = {
        "parts": {"columns": ["id", "unit_cost"], "rows": [
            ["BIKE", 0], ["WHEEL", 10], ["FRAME", 50], ["SPOKE", 2], ["TIRE", 15], ["BOLT", 1]
        ]},
        "bom": {"columns": ["parent_id", "child_id", "qty"], "rows": [
            ["BIKE", "WHEEL", 2], ["BIKE", "FRAME", 1], ["WHEEL", "SPOKE", 8],
            ["WHEEL", "TIRE", 1], ["FRAME", "BOLT", 4], ["WHEEL", "BOLT", 2]
        ]},
    }
    t13_mod = {
        **t13,
        "bom": {"columns": ["parent_id", "child_id", "qty"], "rows": [
            ["BIKE", "WHEEL", 2], ["BIKE", "FRAME", 1], ["WHEEL", "SPOKE", 12],
            ["WHEEL", "TIRE", 1], ["FRAME", "BOLT", 4], ["WHEEL", "BOLT", 2]
        ]},
    }
    q13_bom = (
        "WITH RECURSIVE exp(part_id, total_qty, depth) AS (\n"
        "  SELECT 'BIKE', 1, 0\n"
        "  UNION ALL\n"
        "  SELECT b.child_id, e.total_qty * b.qty, e.depth + 1 FROM exp e JOIN bom b ON b.parent_id = e.part_id\n"
        ")\n"
        "SELECT e.part_id, SUM(e.total_qty) AS req_qty, SUM(e.total_qty) * p.unit_cost AS ext_cost "
        "FROM exp e JOIN parts p ON p.id = e.part_id WHERE e.depth > 0 GROUP BY e.part_id, p.unit_cost ORDER BY e.part_id;"
    )
    tasks.extend([
        _mk_task(
            tid="sql-wc-bom-explode-base", family="sql-bom-manufacturing", schema=s13, tables=t13,
            query=q13_bom, bucket="window-cte", pair_id="wc-bom-qty", features=["recursive-cte", "group-by"], tier=4,
        ),
        _mk_task(
            tid="sql-wc-bom-explode-more-spokes", family="sql-bom-manufacturing", schema=s13, tables=t13_mod,
            query=q13_bom, bucket="window-cte", pair_id="wc-bom-qty", features=["recursive-cte", "group-by"], tier=4,
        ),
        _mk_task(
            tid="sql-wc-bom-depth1-only", family="sql-bom-manufacturing", schema=s13, tables=t13,
            query=(
                "WITH RECURSIVE exp(part_id, total_qty, depth) AS (\n"
                "  SELECT 'BIKE', 1, 0\n"
                "  UNION ALL\n"
                "  SELECT b.child_id, e.total_qty * b.qty, e.depth + 1 FROM exp e JOIN bom b ON b.parent_id = e.part_id WHERE e.depth < 1\n"
                ")\n"
                "SELECT part_id, total_qty, depth FROM exp WHERE depth > 0 ORDER BY part_id;"
            ),
            bucket="window-cte", pair_id="wc-bom-depth", features=["recursive-cte"], tier=3,
        ),
        _mk_task(
            tid="sql-wc-bom-depth2", family="sql-bom-manufacturing", schema=s13, tables=t13,
            query=(
                "WITH RECURSIVE exp(part_id, total_qty, depth) AS (\n"
                "  SELECT 'BIKE', 1, 0\n"
                "  UNION ALL\n"
                "  SELECT b.child_id, e.total_qty * b.qty, e.depth + 1 FROM exp e JOIN bom b ON b.parent_id = e.part_id WHERE e.depth < 2\n"
                ")\n"
                "SELECT part_id, SUM(total_qty) AS qty, MAX(depth) AS max_d FROM exp WHERE depth > 0 GROUP BY part_id ORDER BY part_id;"
            ),
            bucket="window-cte", pair_id="wc-bom-depth", features=["recursive-cte", "group-by"], tier=4,
        ),
        _mk_task(
            tid="sql-wc-bom-cost-share-rows", family="sql-bom-manufacturing", schema=s13, tables=t13,
            query=(
                "WITH RECURSIVE exp(part_id, qty) AS ("
                "  SELECT 'BIKE', 1 UNION ALL SELECT b.child_id, e.qty * b.qty FROM exp e JOIN bom b ON b.parent_id = e.part_id"
                "), agg AS ("
                "  SELECT e.part_id, SUM(e.qty) * p.unit_cost AS cost FROM exp e JOIN parts p ON p.id = e.part_id "
                "  WHERE p.unit_cost > 0 GROUP BY e.part_id, p.unit_cost"
                ") SELECT part_id, cost, SUM(cost) OVER (ORDER BY cost DESC, part_id ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW) AS cum_cost "
                "FROM agg ORDER BY cost DESC, part_id;"
            ),
            bucket="window-cte", pair_id="wc-bom-share", features=["recursive-cte", "window"], tier=4,
        ),
        _mk_task(
            tid="sql-wc-bom-cost-share-range", family="sql-bom-manufacturing", schema=s13, tables=t13,
            query=(
                "WITH RECURSIVE exp(part_id, qty) AS ("
                "  SELECT 'BIKE', 1 UNION ALL SELECT b.child_id, e.qty * b.qty FROM exp e JOIN bom b ON b.parent_id = e.part_id"
                "), agg AS ("
                "  SELECT e.part_id, SUM(e.qty) * p.unit_cost AS cost FROM exp e JOIN parts p ON p.id = e.part_id "
                "  WHERE p.unit_cost > 0 GROUP BY e.part_id, p.unit_cost"
                ") SELECT part_id, cost, SUM(cost) OVER (ORDER BY cost DESC RANGE BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW) AS cum_cost "
                "FROM agg ORDER BY cost DESC, part_id;"
            ),
            bucket="window-cte", pair_id="wc-bom-share", features=["recursive-cte", "window"], tier=4,
        ),
    ])

    # --- Domain 14: Org Hierarchy & Salary Ranks ---
    s14 = "CREATE TABLE staff (id INTEGER PRIMARY KEY, name TEXT NOT NULL, mgr_id INTEGER, dept TEXT NOT NULL, salary INTEGER NOT NULL);"
    t14 = {
        "staff": {"columns": ["id", "name", "mgr_id", "dept", "salary"], "rows": [
            [1, "Ada", None, "Exec", 250], [2, "Bo", 1, "Eng", 180], [3, "Cy", 1, "Eng", 180],
            [4, "Di", 2, "Eng", 140], [5, "Ed", 2, "Eng", 120], [6, "Fe", 3, "Ops", 140]
        ]},
    }
    t14_reorg = {
        "staff": {"columns": ["id", "name", "mgr_id", "dept", "salary"], "rows": [
            [1, "Ada", None, "Exec", 250], [2, "Bo", 1, "Eng", 180], [3, "Cy", 1, "Eng", 180],
            [4, "Di", 2, "Eng", 140], [5, "Ed", 4, "Eng", 120], [6, "Fe", 3, "Ops", 140]
        ]},
    }
    tasks.extend([
        _mk_task(
            tid="sql-wc-org-tree-base", family="sql-org-hierarchy", schema=s14, tables=t14,
            query=(
                "WITH RECURSIVE org(id, name, depth, path) AS ("
                "  SELECT id, name, 0, name FROM staff WHERE mgr_id IS NULL "
                "  UNION ALL "
                "  SELECT s.id, s.name, o.depth + 1, o.path || '/' || s.name FROM staff s JOIN org o ON s.mgr_id = o.id"
                ") SELECT name, depth, path FROM org ORDER BY depth, id;"
            ),
            bucket="window-cte", pair_id="wc-org-reorg", features=["recursive-cte"], tier=3,
        ),
        _mk_task(
            tid="sql-wc-org-tree-reorg", family="sql-org-hierarchy", schema=s14, tables=t14_reorg,
            query=(
                "WITH RECURSIVE org(id, name, depth, path) AS ("
                "  SELECT id, name, 0, name FROM staff WHERE mgr_id IS NULL "
                "  UNION ALL "
                "  SELECT s.id, s.name, o.depth + 1, o.path || '/' || s.name FROM staff s JOIN org o ON s.mgr_id = o.id"
                ") SELECT name, depth, path FROM org ORDER BY depth, id;"
            ),
            bucket="window-cte", pair_id="wc-org-reorg", features=["recursive-cte"], tier=3,
        ),
        _mk_task(
            tid="sql-wc-org-rank", family="sql-org-hierarchy", schema=s14, tables=t14,
            query=(
                "SELECT name, salary, RANK() OVER (ORDER BY salary DESC) AS rnk FROM staff ORDER BY salary DESC, id;"
            ),
            bucket="window-cte", pair_id="wc-org-rank-dense", features=["window"], tier=2,
        ),
        _mk_task(
            tid="sql-wc-org-dense-rank", family="sql-org-hierarchy", schema=s14, tables=t14,
            query=(
                "SELECT name, salary, DENSE_RANK() OVER (ORDER BY salary DESC) AS rnk FROM staff ORDER BY salary DESC, id;"
            ),
            bucket="window-cte", pair_id="wc-org-rank-dense", features=["window"], tier=2,
        ),
        _mk_task(
            tid="sql-wc-org-subtree-base", family="sql-org-hierarchy", schema=s14, tables=t14,
            query=(
                "WITH RECURSIVE sub(root_id, emp_id) AS ("
                "  SELECT id, id FROM staff UNION ALL SELECT sub.root_id, s.id FROM sub JOIN staff s ON s.mgr_id = sub.emp_id"
                ") SELECT st.name, COUNT(sub.emp_id) - 1 AS reports FROM sub JOIN staff st ON st.id = sub.root_id "
                "GROUP BY st.id, st.name ORDER BY st.id;"
            ),
            bucket="window-cte", pair_id="wc-org-subtree", features=["recursive-cte", "group-by"], tier=4,
        ),
        _mk_task(
            tid="sql-wc-org-subtree-reorg", family="sql-org-hierarchy", schema=s14, tables=t14_reorg,
            query=(
                "WITH RECURSIVE sub(root_id, emp_id) AS ("
                "  SELECT id, id FROM staff UNION ALL SELECT sub.root_id, s.id FROM sub JOIN staff s ON s.mgr_id = sub.emp_id"
                ") SELECT st.name, COUNT(sub.emp_id) - 1 AS reports FROM sub JOIN staff st ON st.id = sub.root_id "
                "GROUP BY st.id, st.name ORDER BY st.id;"
            ),
            bucket="window-cte", pair_id="wc-org-subtree", features=["recursive-cte", "group-by"], tier=4,
        ),
    ])

    # --- Domain 15: Flight Network Graph ---
    s15 = "CREATE TABLE legs (src TEXT NOT NULL, dst TEXT NOT NULL, cost INTEGER NOT NULL);"
    t15 = {
        "legs": {"columns": ["src", "dst", "cost"], "rows": [
            ["SFO", "DEN", 120], ["DEN", "ORD", 100], ["ORD", "JFK", 110],
            ["SFO", "LAX", 80], ["LAX", "JFK", 290], ["DEN", "JFK", 180], ["ORD", "DEN", 95]
        ]},
    }
    t15_cut = {
        "legs": {"columns": ["src", "dst", "cost"], "rows": [
            ["SFO", "DEN", 120], ["DEN", "ORD", 100], ["ORD", "JFK", 110],
            ["SFO", "LAX", 80], ["LAX", "JFK", 290], ["ORD", "DEN", 95]
        ]},
    }
    q15_reach = (
        "WITH RECURSIVE routes(city, hops, cost, path) AS ("
        "  SELECT 'SFO', 0, 0, '|SFO|' "
        "  UNION ALL "
        "  SELECT l.dst, r.hops + 1, r.cost + l.cost, r.path || l.dst || '|' "
        "  FROM routes r JOIN legs l ON l.src = r.city "
        "  WHERE r.hops < 3 AND INSTR(r.path, '|' || l.dst || '|') = 0"
        ") SELECT city, MIN(hops) AS min_hops, MIN(cost) AS min_cost FROM routes WHERE hops > 0 GROUP BY city ORDER BY city;"
    )
    tasks.extend([
        _mk_task(
            tid="sql-wc-flight-reach-base", family="sql-flight-graph", schema=s15, tables=t15,
            query=q15_reach, bucket="window-cte", pair_id="wc-flight-cut", features=["recursive-cte", "group-by"], tier=4,
        ),
        _mk_task(
            tid="sql-wc-flight-reach-no-direct", family="sql-flight-graph", schema=s15, tables=t15_cut,
            query=q15_reach, bucket="window-cte", pair_id="wc-flight-cut", features=["recursive-cte", "group-by"], tier=4,
        ),
        _mk_task(
            tid="sql-wc-flight-cheapest-jfk-2hop", family="sql-flight-graph", schema=s15, tables=t15,
            query=(
                "WITH RECURSIVE routes(city, hops, cost, path) AS ("
                "  SELECT 'SFO', 0, 0, 'SFO' UNION ALL "
                "  SELECT l.dst, r.hops + 1, r.cost + l.cost, r.path || '->' || l.dst FROM routes r JOIN legs l ON l.src = r.city "
                "  WHERE r.hops < 2 AND INSTR(r.path, l.dst) = 0"
                ") SELECT path, hops, cost, ROW_NUMBER() OVER (ORDER BY cost ASC, path) AS rn "
                "FROM routes WHERE city = 'JFK' ORDER BY rn;"
            ),
            bucket="window-cte", pair_id="wc-flight-hop-cap", features=["recursive-cte", "window"], tier=4,
        ),
        _mk_task(
            tid="sql-wc-flight-cheapest-jfk-3hop", family="sql-flight-graph", schema=s15, tables=t15,
            query=(
                "WITH RECURSIVE routes(city, hops, cost, path) AS ("
                "  SELECT 'SFO', 0, 0, 'SFO' UNION ALL "
                "  SELECT l.dst, r.hops + 1, r.cost + l.cost, r.path || '->' || l.dst FROM routes r JOIN legs l ON l.src = r.city "
                "  WHERE r.hops < 3 AND INSTR(r.path, l.dst) = 0"
                ") SELECT path, hops, cost, ROW_NUMBER() OVER (ORDER BY cost ASC, path) AS rn "
                "FROM routes WHERE city = 'JFK' ORDER BY rn;"
            ),
            bucket="window-cte", pair_id="wc-flight-hop-cap", features=["recursive-cte", "window"], tier=4,
        ),
        _mk_task(
            tid="sql-wc-flight-leg-rank-src", family="sql-flight-graph", schema=s15, tables=t15,
            query=(
                "SELECT src, dst, cost, ROW_NUMBER() OVER (PARTITION BY src ORDER BY cost ASC, dst) AS rn "
                "FROM legs ORDER BY src, rn;"
            ),
            bucket="window-cte", pair_id="wc-flight-order", features=["window"], tier=2,
        ),
        _mk_task(
            tid="sql-wc-flight-leg-rank-dst", family="sql-flight-graph", schema=s15, tables=t15,
            query=(
                "SELECT src, dst, cost, ROW_NUMBER() OVER (PARTITION BY dst ORDER BY cost ASC, src) AS rn "
                "FROM legs ORDER BY dst, rn;"
            ),
            bucket="window-cte", pair_id="wc-flight-order", features=["window"], tier=2,
        ),
    ])

    # --- Domain 16: Package Dependency DAG ---
    s16 = (
        "CREATE TABLE deps (pkg TEXT NOT NULL, req TEXT NOT NULL);\n"
        "CREATE TABLE releases (pkg TEXT NOT NULL, ver INTEGER NOT NULL, size_kb INTEGER NOT NULL);"
    )
    t16 = {
        "deps": {"columns": ["pkg", "req"], "rows": [
            ["app", "http"], ["app", "auth"], ["http", "tls"], ["auth", "crypto"], ["tls", "crypto"], ["crypto", "libc"]
        ]},
        "releases": {"columns": ["pkg", "ver", "size_kb"], "rows": [
            ["app", 1, 100], ["app", 2, 125], ["app", 3, 120], ["http", 1, 40], ["http", 2, 55]
        ]},
    }
    t16_extra = {
        **t16,
        "deps": {"columns": ["pkg", "req"], "rows": [*t16["deps"]["rows"], ["http", "zlib"]]},
    }
    tasks.extend([
        _mk_task(
            tid="sql-wc-pkg-closure-base", family="sql-pkg-dag", schema=s16, tables=t16,
            query=(
                "WITH RECURSIVE tr(pkg, depth) AS ("
                "  SELECT req, 1 FROM deps WHERE pkg = 'app' "
                "  UNION ALL "
                "  SELECT d.req, tr.depth + 1 FROM tr JOIN deps d ON d.pkg = tr.pkg WHERE tr.depth < 6"
                ") SELECT pkg, MIN(depth) AS min_d, MAX(depth) AS max_d FROM tr GROUP BY pkg ORDER BY min_d, pkg;"
            ),
            bucket="window-cte", pair_id="wc-pkg-dep", features=["recursive-cte", "group-by"], tier=4,
        ),
        _mk_task(
            tid="sql-wc-pkg-closure-zlib", family="sql-pkg-dag", schema=s16, tables=t16_extra,
            query=(
                "WITH RECURSIVE tr(pkg, depth) AS ("
                "  SELECT req, 1 FROM deps WHERE pkg = 'app' "
                "  UNION ALL "
                "  SELECT d.req, tr.depth + 1 FROM tr JOIN deps d ON d.pkg = tr.pkg WHERE tr.depth < 6"
                ") SELECT pkg, MIN(depth) AS min_d, MAX(depth) AS max_d FROM tr GROUP BY pkg ORDER BY min_d, pkg;"
            ),
            bucket="window-cte", pair_id="wc-pkg-dep", features=["recursive-cte", "group-by"], tier=4,
        ),
        _mk_task(
            tid="sql-wc-pkg-lag-delta", family="sql-pkg-dag", schema=s16, tables=t16,
            query=(
                "SELECT pkg, ver, size_kb, size_kb - LAG(size_kb, 1, size_kb) OVER (PARTITION BY pkg ORDER BY ver) AS delta_kb "
                "FROM releases ORDER BY pkg, ver;"
            ),
            bucket="window-cte", pair_id="wc-pkg-lag-lead", features=["window"], tier=3,
        ),
        _mk_task(
            tid="sql-wc-pkg-lead-next", family="sql-pkg-dag", schema=s16, tables=t16,
            query=(
                "SELECT pkg, ver, size_kb, LEAD(size_kb) OVER (PARTITION BY pkg ORDER BY ver) AS next_kb "
                "FROM releases ORDER BY pkg, ver;"
            ),
            bucket="window-cte", pair_id="wc-pkg-lag-lead", features=["window"], tier=3,
        ),
        _mk_task(
            tid="sql-wc-pkg-revdeps-crypto", family="sql-pkg-dag", schema=s16, tables=t16,
            query=(
                "WITH RECURSIVE rev(pkg, depth) AS ("
                "  SELECT pkg, 1 FROM deps WHERE req = 'crypto' "
                "  UNION ALL "
                "  SELECT d.pkg, r.depth + 1 FROM rev r JOIN deps d ON d.req = r.pkg WHERE r.depth < 5"
                ") SELECT DISTINCT pkg FROM rev ORDER BY pkg;"
            ),
            bucket="window-cte", pair_id="wc-pkg-rev", features=["recursive-cte", "distinct"], tier=3,
        ),
        _mk_task(
            tid="sql-wc-pkg-revdeps-tls", family="sql-pkg-dag", schema=s16, tables=t16,
            query=(
                "WITH RECURSIVE rev(pkg, depth) AS ("
                "  SELECT pkg, 1 FROM deps WHERE req = 'tls' "
                "  UNION ALL "
                "  SELECT d.pkg, r.depth + 1 FROM rev r JOIN deps d ON d.req = r.pkg WHERE r.depth < 5"
                ") SELECT DISTINCT pkg FROM rev ORDER BY pkg;"
            ),
            bucket="window-cte", pair_id="wc-pkg-rev", features=["recursive-cte", "distinct"], tier=3,
        ),
    ])

    # --- Domain 17: Social Graph Reach & Influence ---
    s17 = (
        "CREATE TABLE profiles (id INTEGER PRIMARY KEY, handle TEXT NOT NULL, followers INTEGER NOT NULL);\n"
        "CREATE TABLE follows (src INTEGER NOT NULL, dst INTEGER NOT NULL);"
    )
    t17 = {
        "profiles": {"columns": ["id", "handle", "followers"], "rows": [
            [1, "amy", 500], [2, "ben", 500], [3, "cal", 300], [4, "dee", 200], [5, "eli", 200]
        ]},
        "follows": {"columns": ["src", "dst"], "rows": [[1, 2], [2, 3], [3, 4], [4, 5], [2, 1]]},
    }
    t17_block = {
        **t17,
        "follows": {"columns": ["src", "dst"], "rows": [[1, 2], [3, 4], [4, 5], [2, 1]]},
    }
    tasks.extend([
        _mk_task(
            tid="sql-wc-soc-reach-base", family="sql-social-graph", schema=s17, tables=t17,
            query=(
                "WITH RECURSIVE net(uid, hop, seen) AS ("
                "  SELECT 1, 0, '|1|' UNION ALL "
                "  SELECT f.dst, n.hop + 1, n.seen || f.dst || '|' FROM net n JOIN follows f ON f.src = n.uid "
                "  WHERE n.hop < 3 AND INSTR(n.seen, '|' || f.dst || '|') = 0"
                ") SELECT p.handle, MIN(n.hop) AS deg FROM net n JOIN profiles p ON p.id = n.uid WHERE n.hop > 0 "
                "GROUP BY p.id, p.handle ORDER BY deg, p.id;"
            ),
            bucket="window-cte", pair_id="wc-soc-bridge", features=["recursive-cte", "group-by"], tier=4,
        ),
        _mk_task(
            tid="sql-wc-soc-reach-cut", family="sql-social-graph", schema=s17, tables=t17_block,
            query=(
                "WITH RECURSIVE net(uid, hop, seen) AS ("
                "  SELECT 1, 0, '|1|' UNION ALL "
                "  SELECT f.dst, n.hop + 1, n.seen || f.dst || '|' FROM net n JOIN follows f ON f.src = n.uid "
                "  WHERE n.hop < 3 AND INSTR(n.seen, '|' || f.dst || '|') = 0"
                ") SELECT p.handle, MIN(n.hop) AS deg FROM net n JOIN profiles p ON p.id = n.uid WHERE n.hop > 0 "
                "GROUP BY p.id, p.handle ORDER BY deg, p.id;"
            ),
            bucket="window-cte", pair_id="wc-soc-bridge", features=["recursive-cte", "group-by"], tier=4,
        ),
        _mk_task(
            tid="sql-wc-soc-rank-ties", family="sql-social-graph", schema=s17, tables=t17,
            query="SELECT handle, followers, RANK() OVER (ORDER BY followers DESC) AS rk FROM profiles ORDER BY followers DESC, id;",
            bucket="window-cte", pair_id="wc-soc-rank", features=["window"], tier=2,
        ),
        _mk_task(
            tid="sql-wc-soc-rownum-ties", family="sql-social-graph", schema=s17, tables=t17,
            query="SELECT handle, followers, ROW_NUMBER() OVER (ORDER BY followers DESC, id ASC) AS rk FROM profiles ORDER BY followers DESC, id;",
            bucket="window-cte", pair_id="wc-soc-rank", features=["window"], tier=2,
        ),
        _mk_task(
            tid="sql-wc-soc-pct-rows", family="sql-social-graph", schema=s17, tables=t17,
            query=(
                "SELECT handle, followers, SUM(followers) OVER (ORDER BY followers DESC, id ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW) AS cum_f "
                "FROM profiles ORDER BY followers DESC, id;"
            ),
            bucket="window-cte", pair_id="wc-soc-frame", features=["window"], tier=3,
        ),
        _mk_task(
            tid="sql-wc-soc-pct-range", family="sql-social-graph", schema=s17, tables=t17,
            query=(
                "SELECT handle, followers, SUM(followers) OVER (ORDER BY followers DESC RANGE BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW) AS cum_f "
                "FROM profiles ORDER BY followers DESC, id;"
            ),
            bucket="window-cte", pair_id="wc-soc-frame", features=["window"], tier=3,
        ),
    ])

    # --- Domain 18: Category Taxonomy Tree ---
    s18 = (
        "CREATE TABLE categories (id INTEGER PRIMARY KEY, name TEXT NOT NULL, parent_id INTEGER);\n"
        "CREATE TABLE sku_sales (cat_id INTEGER NOT NULL, rev INTEGER NOT NULL);"
    )
    t18 = {
        "categories": {"columns": ["id", "name", "parent_id"], "rows": [
            [1, "Root", None], [2, "Tech", 1], [3, "Home", 1], [4, "Phones", 2], [5, "Audio", 2], [6, "Kitchen", 3]
        ]},
        "sku_sales": {"columns": ["cat_id", "rev"], "rows": [[4, 300], [5, 150], [6, 200], [2, 50]]},
    }
    t18_reparent = {
        **t18,
        "categories": {"columns": ["id", "name", "parent_id"], "rows": [
            [1, "Root", None], [2, "Tech", 1], [3, "Home", 1], [4, "Phones", 2], [5, "Audio", 3], [6, "Kitchen", 3]
        ]},
    }
    q18_rollup = (
        "WITH RECURSIVE anc(cat_id, anc_id) AS ("
        "  SELECT id, id FROM categories UNION ALL "
        "  SELECT a.cat_id, c.parent_id FROM anc a JOIN categories c ON c.id = a.anc_id WHERE c.parent_id IS NOT NULL"
        ") SELECT c.name, COALESCE(SUM(s.rev), 0) AS subtree_rev "
        "FROM categories c LEFT JOIN anc a ON a.anc_id = c.id LEFT JOIN sku_sales s ON s.cat_id = a.cat_id "
        "GROUP BY c.id, c.name ORDER BY c.id;"
    )
    tasks.extend([
        _mk_task(
            tid="sql-wc-cat-rollup-base", family="sql-category-taxonomy", schema=s18, tables=t18,
            query=q18_rollup, bucket="window-cte", pair_id="wc-cat-reparent", features=["recursive-cte", "left-join", "group-by"], tier=4,
        ),
        _mk_task(
            tid="sql-wc-cat-rollup-reparent", family="sql-category-taxonomy", schema=s18, tables=t18_reparent,
            query=q18_rollup, bucket="window-cte", pair_id="wc-cat-reparent", features=["recursive-cte", "left-join", "group-by"], tier=4,
        ),
        _mk_task(
            tid="sql-wc-cat-breadcrumb-base", family="sql-category-taxonomy", schema=s18, tables=t18,
            query=(
                "WITH RECURSIVE bc(id, path) AS ("
                "  SELECT id, name FROM categories WHERE parent_id IS NULL UNION ALL "
                "  SELECT c.id, bc.path || ' > ' || c.name FROM categories c JOIN bc ON c.parent_id = bc.id"
                ") SELECT id, path FROM bc ORDER BY id;"
            ),
            bucket="window-cte", pair_id="wc-cat-path", features=["recursive-cte"], tier=3,
        ),
        _mk_task(
            tid="sql-wc-cat-breadcrumb-reparent", family="sql-category-taxonomy", schema=s18, tables=t18_reparent,
            query=(
                "WITH RECURSIVE bc(id, path) AS ("
                "  SELECT id, name FROM categories WHERE parent_id IS NULL UNION ALL "
                "  SELECT c.id, bc.path || ' > ' || c.name FROM categories c JOIN bc ON c.parent_id = bc.id"
                ") SELECT id, path FROM bc ORDER BY id;"
            ),
            bucket="window-cte", pair_id="wc-cat-path", features=["recursive-cte"], tier=3,
        ),
        _mk_task(
            tid="sql-wc-cat-first-val", family="sql-category-taxonomy", schema=s18, tables=t18,
            query=(
                "SELECT c.name, s.rev, FIRST_VALUE(c.name) OVER (ORDER BY s.rev DESC) AS top_cat "
                "FROM sku_sales s JOIN categories c ON c.id = s.cat_id ORDER BY s.rev DESC;"
            ),
            bucket="window-cte", pair_id="wc-cat-first-last", features=["window", "join"], tier=3,
        ),
        _mk_task(
            tid="sql-wc-cat-last-val-unbounded", family="sql-category-taxonomy", schema=s18, tables=t18,
            query=(
                "SELECT c.name, s.rev, LAST_VALUE(c.name) OVER (ORDER BY s.rev DESC ROWS BETWEEN UNBOUNDED PRECEDING AND UNBOUNDED FOLLOWING) AS low_cat "
                "FROM sku_sales s JOIN categories c ON c.id = s.cat_id ORDER BY s.rev DESC;"
            ),
            bucket="window-cte", pair_id="wc-cat-first-last", features=["window", "join"], tier=3,
        ),
    ])

    # --- Domain 19: Time-Series Revenue Frames ---
    s19 = "CREATE TABLE rev_events (id INTEGER PRIMARY KEY, day TEXT NOT NULL, region TEXT NOT NULL, amt INTEGER NOT NULL);"
    t19 = {
        "rev_events": {"columns": ["id", "day", "region", "amt"], "rows": [
            [1, "2025-03-01", "US", 100], [2, "2025-03-01", "EU", 50],
            [3, "2025-03-02", "US", 80], [4, "2025-03-03", "US", 120],
            [5, "2025-03-03", "EU", 70], [6, "2025-03-04", "EU", 90]
        ]},
    }
    tasks.extend([
        _mk_task(
            tid="sql-wc-ts-rows-unbounded", family="sql-timeseries-revenue", schema=s19, tables=t19,
            query=(
                "SELECT id, day, amt, SUM(amt) OVER (ORDER BY day, id ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW) AS running "
                "FROM rev_events ORDER BY day, id;"
            ),
            bucket="window-cte", pair_id="wc-ts-rows-vs-range", features=["window"], tier=3,
        ),
        _mk_task(
            tid="sql-wc-ts-range-unbounded", family="sql-timeseries-revenue", schema=s19, tables=t19,
            query=(
                "SELECT id, day, amt, SUM(amt) OVER (ORDER BY day RANGE BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW) AS running "
                "FROM rev_events ORDER BY day, id;"
            ),
            bucket="window-cte", pair_id="wc-ts-rows-vs-range", features=["window"], tier=3,
        ),
        _mk_task(
            tid="sql-wc-ts-moving-2row", family="sql-timeseries-revenue", schema=s19, tables=t19,
            query=(
                "SELECT id, region, day, amt, ROUND(AVG(amt) OVER (PARTITION BY region ORDER BY day, id ROWS BETWEEN 1 PRECEDING AND CURRENT ROW), 1) AS ma2 "
                "FROM rev_events ORDER BY region, day, id;"
            ),
            bucket="window-cte", pair_id="wc-ts-ma-window", features=["window"], tier=3,
        ),
        _mk_task(
            tid="sql-wc-ts-moving-3row", family="sql-timeseries-revenue", schema=s19, tables=t19,
            query=(
                "SELECT id, region, day, amt, ROUND(AVG(amt) OVER (PARTITION BY region ORDER BY day, id ROWS BETWEEN 2 PRECEDING AND CURRENT ROW), 1) AS ma3 "
                "FROM rev_events ORDER BY region, day, id;"
            ),
            bucket="window-cte", pair_id="wc-ts-ma-window", features=["window"], tier=3,
        ),
        _mk_task(
            tid="sql-wc-ts-lag-region", family="sql-timeseries-revenue", schema=s19, tables=t19,
            query=(
                "SELECT id, region, day, amt, amt - LAG(amt) OVER (PARTITION BY region ORDER BY day, id) AS diff_prev "
                "FROM rev_events ORDER BY region, day, id;"
            ),
            bucket="window-cte", pair_id="wc-ts-partition", features=["window"], tier=3,
        ),
        _mk_task(
            tid="sql-wc-ts-lag-global", family="sql-timeseries-revenue", schema=s19, tables=t19,
            query=(
                "SELECT id, region, day, amt, amt - LAG(amt) OVER (ORDER BY day, id) AS diff_prev "
                "FROM rev_events ORDER BY day, id;"
            ),
            bucket="window-cte", pair_id="wc-ts-partition", features=["window"], tier=3,
        ),
    ])

    # --- Domain 20: IoT Sensor Gap-Filling & Spikes ---
    s20 = "CREATE TABLE readings (hr INTEGER PRIMARY KEY, temp REAL NOT NULL);"
    t20 = {"readings": {"columns": ["hr", "temp"], "rows": [[1, 20.0], [2, 22.0], [4, 31.0], [5, 29.0], [6, 25.0]]}}
    t20_spike = {"readings": {"columns": ["hr", "temp"], "rows": [[1, 20.0], [2, 22.0], [3, 24.0], [4, 35.0], [5, 29.0], [6, 25.0]]}}
    tasks.extend([
        _mk_task(
            tid="sql-wc-iot-gapfill-base", family="sql-iot-sensor-window", schema=s20, tables=t20,
            query=(
                "WITH RECURSIVE hrs(h) AS (SELECT 1 UNION ALL SELECT h + 1 FROM hrs WHERE h < 6) "
                "SELECT hrs.h, r.temp, COALESCE(r.temp, -1.0) AS filled FROM hrs LEFT JOIN readings r ON r.hr = hrs.h ORDER BY hrs.h;"
            ),
            bucket="window-cte", pair_id="wc-iot-gap", features=["recursive-cte", "left-join", "coalesce"], tier=3,
        ),
        _mk_task(
            tid="sql-wc-iot-gapfill-filled", family="sql-iot-sensor-window", schema=s20, tables=t20_spike,
            query=(
                "WITH RECURSIVE hrs(h) AS (SELECT 1 UNION ALL SELECT h + 1 FROM hrs WHERE h < 6) "
                "SELECT hrs.h, r.temp, COALESCE(r.temp, -1.0) AS filled FROM hrs LEFT JOIN readings r ON r.hr = hrs.h ORDER BY hrs.h;"
            ),
            bucket="window-cte", pair_id="wc-iot-gap", features=["recursive-cte", "left-join", "coalesce"], tier=3,
        ),
        _mk_task(
            tid="sql-wc-iot-spike-base", family="sql-iot-sensor-window", schema=s20, tables=t20,
            query=(
                "WITH d AS (SELECT hr, temp, temp - LAG(temp) OVER (ORDER BY hr) AS jump FROM readings) "
                "SELECT hr, temp, jump FROM d WHERE jump >= 5.0 ORDER BY hr;"
            ),
            bucket="window-cte", pair_id="wc-iot-spike", features=["cte", "window"], tier=3,
        ),
        _mk_task(
            tid="sql-wc-iot-spike-higher", family="sql-iot-sensor-window", schema=s20, tables=t20_spike,
            query=(
                "WITH d AS (SELECT hr, temp, temp - LAG(temp) OVER (ORDER BY hr) AS jump FROM readings) "
                "SELECT hr, temp, jump FROM d WHERE jump >= 5.0 ORDER BY hr;"
            ),
            bucket="window-cte", pair_id="wc-iot-spike", features=["cte", "window"], tier=3,
        ),
        _mk_task(
            tid="sql-wc-iot-rollmax-2", family="sql-iot-sensor-window", schema=s20, tables=t20,
            query=(
                "SELECT hr, temp, MAX(temp) OVER (ORDER BY hr ROWS BETWEEN 1 PRECEDING AND CURRENT ROW) AS rmax "
                "FROM readings ORDER BY hr;"
            ),
            bucket="window-cte", pair_id="wc-iot-rollmax", features=["window"], tier=2,
        ),
        _mk_task(
            tid="sql-wc-iot-rollmax-all", family="sql-iot-sensor-window", schema=s20, tables=t20,
            query=(
                "SELECT hr, temp, MAX(temp) OVER (ORDER BY hr ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW) AS rmax "
                "FROM readings ORDER BY hr;"
            ),
            bucket="window-cte", pair_id="wc-iot-rollmax", features=["window"], tier=2,
        ),
    ])

    # --- Domain 21: Trading Orderbook Drawdown & Top-N ---
    s21 = "CREATE TABLE ticks (id INTEGER PRIMARY KEY, sym TEXT NOT NULL, ts INTEGER NOT NULL, price INTEGER NOT NULL, vol INTEGER NOT NULL);"
    t21 = {
        "ticks": {"columns": ["id", "sym", "ts", "price", "vol"], "rows": [
            [1, "ACME", 1, 100, 10], [2, "ACME", 2, 120, 20], [3, "ACME", 2, 110, 15],
            [4, "ACME", 3, 95, 30], [5, "BETA", 1, 50, 40], [6, "BETA", 2, 65, 25]
        ]},
    }
    tasks.extend([
        _mk_task(
            tid="sql-wc-trd-drawdown", family="sql-trading-orderbook", schema=s21, tables=t21,
            query=(
                "SELECT id, sym, price, price - MAX(price) OVER (PARTITION BY sym ORDER BY ts, id ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW) AS dd "
                "FROM ticks ORDER BY sym, ts, id;"
            ),
            bucket="window-cte", pair_id="wc-trd-dd-vs-min", features=["window"], tier=3,
        ),
        _mk_task(
            tid="sql-wc-trd-gain-from-low", family="sql-trading-orderbook", schema=s21, tables=t21,
            query=(
                "SELECT id, sym, price, price - MIN(price) OVER (PARTITION BY sym ORDER BY ts, id ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW) AS gain "
                "FROM ticks ORDER BY sym, ts, id;"
            ),
            bucket="window-cte", pair_id="wc-trd-dd-vs-min", features=["window"], tier=3,
        ),
        _mk_task(
            tid="sql-wc-trd-vol-rows", family="sql-trading-orderbook", schema=s21, tables=t21,
            query=(
                "SELECT id, ts, vol, SUM(vol) OVER (PARTITION BY sym ORDER BY ts, id ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW) AS cum_v "
                "FROM ticks WHERE sym = 'ACME' ORDER BY ts, id;"
            ),
            bucket="window-cte", pair_id="wc-trd-rows-range", features=["window"], tier=3,
        ),
        _mk_task(
            tid="sql-wc-trd-vol-range", family="sql-trading-orderbook", schema=s21, tables=t21,
            query=(
                "SELECT id, ts, vol, SUM(vol) OVER (PARTITION BY sym ORDER BY ts RANGE BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW) AS cum_v "
                "FROM ticks WHERE sym = 'ACME' ORDER BY ts, id;"
            ),
            bucket="window-cte", pair_id="wc-trd-rows-range", features=["window"], tier=3,
        ),
        _mk_task(
            tid="sql-wc-trd-top1-per-sym", family="sql-trading-orderbook", schema=s21, tables=t21,
            query=(
                "WITH r AS (SELECT sym, id, vol, ROW_NUMBER() OVER (PARTITION BY sym ORDER BY vol DESC, id) AS rn FROM ticks) "
                "SELECT sym, id, vol FROM r WHERE rn <= 1 ORDER BY sym;"
            ),
            bucket="window-cte", pair_id="wc-trd-topn", features=["cte", "window"], tier=3,
        ),
        _mk_task(
            tid="sql-wc-trd-top2-per-sym", family="sql-trading-orderbook", schema=s21, tables=t21,
            query=(
                "WITH r AS (SELECT sym, id, vol, ROW_NUMBER() OVER (PARTITION BY sym ORDER BY vol DESC, id) AS rn FROM ticks) "
                "SELECT sym, id, vol FROM r WHERE rn <= 2 ORDER BY sym, rn;"
            ),
            bucket="window-cte", pair_id="wc-trd-topn", features=["cte", "window"], tier=3,
        ),
    ])

    # --- Domain 22: Sports Standings & Win Streaks ---
    s22 = "CREATE TABLE games (round INTEGER PRIMARY KEY, team TEXT NOT NULL, won INTEGER NOT NULL, pts INTEGER NOT NULL);"
    t22 = {
        "games": {"columns": ["round", "team", "won", "pts"], "rows": [
            [1, "Lions", 1, 3], [2, "Lions", 1, 3], [3, "Lions", 0, 0],
            [4, "Lions", 1, 3], [5, "Lions", 1, 3], [6, "Lions", 1, 3]
        ]},
    }
    t22_break = {
        "games": {"columns": ["round", "team", "won", "pts"], "rows": [
            [1, "Lions", 1, 3], [2, "Lions", 1, 3], [3, "Lions", 0, 0],
            [4, "Lions", 1, 3], [5, "Lions", 0, 0], [6, "Lions", 1, 3]
        ]},
    }
    q22_streaks = (
        "WITH g AS ("
        "  SELECT round, won, round - ROW_NUMBER() OVER (PARTITION BY won ORDER BY round) AS grp FROM games"
        ") SELECT MIN(round) AS start_r, MAX(round) AS end_r, COUNT(*) AS streak_len "
        "FROM g WHERE won = 1 GROUP BY grp ORDER BY start_r;"
    )
    tasks.extend([
        _mk_task(
            tid="sql-wc-spt-streaks-base", family="sql-sports-standings", schema=s22, tables=t22,
            query=q22_streaks, bucket="window-cte", pair_id="wc-spt-streak", features=["cte", "window", "group-by"], tier=4,
        ),
        _mk_task(
            tid="sql-wc-spt-streaks-broken", family="sql-sports-standings", schema=s22, tables=t22_break,
            query=q22_streaks, bucket="window-cte", pair_id="wc-spt-streak", features=["cte", "window", "group-by"], tier=4,
        ),
        _mk_task(
            tid="sql-wc-spt-cum-pts-base", family="sql-sports-standings", schema=s22, tables=t22,
            query="SELECT round, pts, SUM(pts) OVER (ORDER BY round ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW) AS total_pts FROM games ORDER BY round;",
            bucket="window-cte", pair_id="wc-spt-cum", features=["window"], tier=2,
        ),
        _mk_task(
            tid="sql-wc-spt-cum-pts-broken", family="sql-sports-standings", schema=s22, tables=t22_break,
            query="SELECT round, pts, SUM(pts) OVER (ORDER BY round ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW) AS total_pts FROM games ORDER BY round;",
            bucket="window-cte", pair_id="wc-spt-cum", features=["window"], tier=2,
        ),
        _mk_task(
            tid="sql-wc-spt-lead-next", family="sql-sports-standings", schema=s22, tables=t22,
            query="SELECT round, won, LEAD(won, 1, -1) OVER (ORDER BY round) AS next_won FROM games ORDER BY round;",
            bucket="window-cte", pair_id="wc-spt-lead", features=["window"], tier=2,
        ),
        _mk_task(
            tid="sql-wc-spt-lag-prev", family="sql-sports-standings", schema=s22, tables=t22,
            query="SELECT round, won, LAG(won, 1, -1) OVER (ORDER BY round) AS prev_won FROM games ORDER BY round;",
            bucket="window-cte", pair_id="wc-spt-lead", features=["window"], tier=2,
        ),
    ])

    return tasks


# ===========================================================================
# Category 3: Stateful DML, Transactions, Triggers & Constraints (60 tasks)
# ===========================================================================

def build_stateful_tasks() -> list[dict[str, Any]]:
    tasks: list[dict[str, Any]] = []

    # --- Domain 23: Double-Entry Accounting Ledger ---
    s23 = (
        "CREATE TABLE accounts (id INTEGER PRIMARY KEY, code TEXT UNIQUE NOT NULL, balance INTEGER NOT NULL CHECK (balance >= 0));\n"
        "CREATE TABLE journal (id INTEGER PRIMARY KEY AUTOINCREMENT, acct_id INTEGER NOT NULL REFERENCES accounts(id), delta INTEGER NOT NULL);\n"
        "CREATE TRIGGER trg_acct_journal AFTER UPDATE OF balance ON accounts\n"
        "BEGIN\n"
        "  INSERT INTO journal (acct_id, delta) VALUES (NEW.id, NEW.balance - OLD.balance);\n"
        "END;"
    )
    t23 = {
        "accounts": {"columns": ["id", "code", "balance"], "rows": [[1, "CASH", 500], [2, "ESCROW", 100]]},
        "journal": {"columns": ["id", "acct_id", "delta"], "rows": []},
    }
    tasks.extend([
        _mk_task(
            tid="sql-st-ledger-xfer-ok", family="sql-double-entry-ledger", schema=s23, tables=t23,
            query="BEGIN; UPDATE accounts SET balance = balance - 200 WHERE id = 1; UPDATE accounts SET balance = balance + 200 WHERE id = 2; COMMIT; SELECT code, balance FROM accounts ORDER BY id;",
            bucket="stateful", pair_id="st-ledger-check", features=["transaction", "trigger", "check-constraint"], tier=3, world_mode="stateful",
        ),
        _mk_task(
            tid="sql-st-ledger-xfer-overdraft", family="sql-double-entry-ledger", schema=s23, tables=t23,
            query="BEGIN; UPDATE accounts SET balance = balance + 700 WHERE id = 2; UPDATE accounts SET balance = balance - 700 WHERE id = 1; COMMIT; SELECT code, balance FROM accounts ORDER BY id;",
            bucket="stateful", pair_id="st-ledger-check", features=["transaction", "trigger", "check-constraint", "rollback"], tier=4, world_mode="stateful",
        ),
        _mk_task(
            tid="sql-st-ledger-sp-rollback", family="sql-double-entry-ledger", schema=s23, tables=t23,
            query=(
                "BEGIN; UPDATE accounts SET balance = balance - 50 WHERE id = 1; "
                "SAVEPOINT s1; UPDATE accounts SET balance = balance - 100 WHERE id = 1; ROLLBACK TO s1; RELEASE s1; "
                "UPDATE accounts SET balance = balance + 50 WHERE id = 2; COMMIT; SELECT code, balance FROM accounts ORDER BY id;"
            ),
            bucket="stateful", pair_id="st-ledger-sp", features=["transaction", "savepoint", "trigger"], tier=4, world_mode="stateful",
        ),
        _mk_task(
            tid="sql-st-ledger-sp-commit", family="sql-double-entry-ledger", schema=s23, tables=t23,
            query=(
                "BEGIN; UPDATE accounts SET balance = balance - 50 WHERE id = 1; "
                "SAVEPOINT s1; UPDATE accounts SET balance = balance - 100 WHERE id = 1; RELEASE s1; "
                "UPDATE accounts SET balance = balance + 150 WHERE id = 2; COMMIT; SELECT code, balance FROM accounts ORDER BY id;"
            ),
            bucket="stateful", pair_id="st-ledger-sp", features=["transaction", "savepoint", "trigger"], tier=4, world_mode="stateful",
        ),
        _mk_task(
            tid="sql-st-ledger-unique-ok", family="sql-double-entry-ledger", schema=s23, tables=t23,
            query="BEGIN; INSERT INTO accounts (id, code, balance) VALUES (3, 'FEES', 25); COMMIT; SELECT id, code, balance FROM accounts ORDER BY id;",
            bucket="stateful", pair_id="st-ledger-uniq", features=["transaction", "unique-constraint"], tier=2, world_mode="stateful",
        ),
        _mk_task(
            tid="sql-st-ledger-unique-err", family="sql-double-entry-ledger", schema=s23, tables=t23,
            query="BEGIN; INSERT INTO accounts (id, code, balance) VALUES (3, 'CASH', 25); COMMIT; SELECT id, code, balance FROM accounts ORDER BY id;",
            bucket="stateful", pair_id="st-ledger-uniq", features=["transaction", "unique-constraint", "rollback"], tier=3, world_mode="stateful",
        ),
    ])

    # --- Domain 24: Inventory & Reservations ---
    s24 = (
        "CREATE TABLE stock (sku TEXT PRIMARY KEY, on_hand INTEGER NOT NULL CHECK (on_hand >= 0), reserved INTEGER NOT NULL CHECK (reserved >= 0 AND reserved <= on_hand));\n"
        "CREATE TABLE reservations (id INTEGER PRIMARY KEY, sku TEXT NOT NULL REFERENCES stock(sku), qty INTEGER NOT NULL);\n"
        "CREATE TRIGGER trg_res_add AFTER INSERT ON reservations\n"
        "BEGIN\n"
        "  UPDATE stock SET reserved = reserved + NEW.qty WHERE sku = NEW.sku;\n"
        "END;"
    )
    t24 = {
        "stock": {"columns": ["sku", "on_hand", "reserved"], "rows": [["K1", 10, 2], ["K2", 5, 4]]},
        "reservations": {"columns": ["id", "sku", "qty"], "rows": [[1, "K1", 2], [2, "K2", 4]]},
    }
    tasks.extend([
        _mk_task(
            tid="sql-st-inv-reserve-ok", family="sql-inventory-warehouse", schema=s24, tables=t24,
            query="BEGIN; INSERT INTO reservations VALUES (3, 'K1', 5); COMMIT; SELECT sku, on_hand, reserved FROM stock ORDER BY sku;",
            bucket="stateful", pair_id="st-inv-res", features=["transaction", "trigger", "check-constraint"], tier=3, world_mode="stateful",
        ),
        _mk_task(
            tid="sql-st-inv-reserve-over", family="sql-inventory-warehouse", schema=s24, tables=t24,
            query="BEGIN; INSERT INTO reservations VALUES (3, 'K2', 3); COMMIT; SELECT sku, on_hand, reserved FROM stock ORDER BY sku;",
            bucket="stateful", pair_id="st-inv-res", features=["transaction", "trigger", "check-constraint", "rollback"], tier=4, world_mode="stateful",
        ),
        _mk_task(
            tid="sql-st-inv-upsert-update", family="sql-inventory-warehouse", schema=s24, tables=t24,
            query=(
                "INSERT INTO stock (sku, on_hand, reserved) VALUES ('K1', 6, 0), ('K3', 8, 0) "
                "ON CONFLICT(sku) DO UPDATE SET on_hand = stock.on_hand + excluded.on_hand; "
                "SELECT sku, on_hand, reserved FROM stock ORDER BY sku;"
            ),
            bucket="stateful", pair_id="st-inv-upsert", features=["upsert"], tier=3, world_mode="stateful",
        ),
        _mk_task(
            tid="sql-st-inv-upsert-nothing", family="sql-inventory-warehouse", schema=s24, tables=t24,
            query=(
                "INSERT INTO stock (sku, on_hand, reserved) VALUES ('K1', 6, 0), ('K3', 8, 0) "
                "ON CONFLICT(sku) DO NOTHING; "
                "SELECT sku, on_hand, reserved FROM stock ORDER BY sku;"
            ),
            bucket="stateful", pair_id="st-inv-upsert", features=["upsert"], tier=3, world_mode="stateful",
        ),
        _mk_task(
            tid="sql-st-inv-fk-missing", family="sql-inventory-warehouse", schema=s24, tables=t24,
            query="BEGIN; INSERT INTO reservations VALUES (3, 'MISSING', 1); COMMIT;",
            bucket="stateful", pair_id="st-inv-fk", features=["foreign-key", "rollback"], tier=3, world_mode="stateful",
        ),
        _mk_task(
            tid="sql-st-inv-returning", family="sql-inventory-warehouse", schema=s24, tables=t24,
            query="UPDATE stock SET on_hand = on_hand + 4 WHERE sku = 'K2' RETURNING sku, on_hand, reserved;",
            bucket="stateful", pair_id="st-inv-fk", features=["returning"], tier=2, world_mode="stateful",
        ),
    ])

    # --- Domain 25: RBAC Permissions & Guard Triggers ---
    s25_cas = (
        "CREATE TABLE users (id INTEGER PRIMARY KEY, email TEXT UNIQUE NOT NULL, is_admin INTEGER NOT NULL);\n"
        "CREATE TABLE grants (user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE, scope TEXT NOT NULL, PRIMARY KEY (user_id, scope));\n"
        "CREATE TRIGGER trg_keep_admin BEFORE DELETE ON users WHEN OLD.is_admin = 1 AND (SELECT COUNT(*) FROM users WHERE is_admin = 1) <= 1\n"
        "BEGIN\n"
        "  SELECT RAISE(ABORT, 'cannot delete last admin');\n"
        "END;"
    )
    s25_res = (
        "CREATE TABLE users (id INTEGER PRIMARY KEY, email TEXT UNIQUE NOT NULL, is_admin INTEGER NOT NULL);\n"
        "CREATE TABLE grants (user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE RESTRICT, scope TEXT NOT NULL, PRIMARY KEY (user_id, scope));"
    )
    t25 = {
        "users": {"columns": ["id", "email", "is_admin"], "rows": [[1, "root@x", 1], [2, "dev@x", 0]]},
        "grants": {"columns": ["user_id", "scope"], "rows": [[1, "all"], [2, "read"], [2, "write"]]},
    }
    tasks.extend([
        _mk_task(
            tid="sql-st-rbac-del-nonadmin-cascade", family="sql-rbac-permissions", schema=s25_cas, tables=t25,
            query="BEGIN; DELETE FROM users WHERE id = 2; COMMIT; SELECT user_id, scope FROM grants ORDER BY user_id, scope;",
            bucket="stateful", pair_id="st-rbac-fk-mode", features=["foreign-key", "cascade", "transaction"], tier=3, world_mode="stateful",
        ),
        _mk_task(
            tid="sql-st-rbac-del-nonadmin-restrict", family="sql-rbac-permissions", schema=s25_res, tables=t25,
            query="BEGIN; DELETE FROM users WHERE id = 2; COMMIT; SELECT user_id, scope FROM grants ORDER BY user_id, scope;",
            bucket="stateful", pair_id="st-rbac-fk-mode", features=["foreign-key", "rollback", "transaction"], tier=3, world_mode="stateful",
        ),
        _mk_task(
            tid="sql-st-rbac-del-last-admin-abort", family="sql-rbac-permissions", schema=s25_cas, tables=t25,
            query="BEGIN; DELETE FROM users WHERE id = 1; COMMIT;",
            bucket="stateful", pair_id="st-rbac-admin-guard", features=["trigger", "rollback"], tier=4, world_mode="stateful",
        ),
        _mk_task(
            tid="sql-st-rbac-promote-then-del-admin", family="sql-rbac-permissions", schema=s25_cas, tables=t25,
            query="BEGIN; UPDATE users SET is_admin = 1 WHERE id = 2; DELETE FROM users WHERE id = 1; COMMIT; SELECT id, email, is_admin FROM users ORDER BY id;",
            bucket="stateful", pair_id="st-rbac-admin-guard", features=["trigger", "cascade", "transaction"], tier=4, world_mode="stateful",
        ),
        _mk_task(
            tid="sql-st-rbac-grant-ignore-dup", family="sql-rbac-permissions", schema=s25_cas, tables=t25,
            query="INSERT INTO grants VALUES (2, 'read'), (2, 'deploy') ON CONFLICT DO NOTHING; SELECT user_id, scope FROM grants WHERE user_id = 2 ORDER BY scope;",
            bucket="stateful", pair_id="st-rbac-dup-grant", features=["upsert"], tier=2, world_mode="stateful",
        ),
        _mk_task(
            tid="sql-st-rbac-grant-dup-err", family="sql-rbac-permissions", schema=s25_cas, tables=t25,
            query="BEGIN; INSERT INTO grants VALUES (2, 'deploy'); INSERT INTO grants VALUES (2, 'read'); COMMIT;",
            bucket="stateful", pair_id="st-rbac-dup-grant", features=["unique-constraint", "rollback"], tier=3, world_mode="stateful",
        ),
    ])

    # --- Domain 26: Clinic Appointments & Waitlist ---
    s26 = (
        "CREATE TABLE appts (id INTEGER PRIMARY KEY, doc_id INTEGER NOT NULL, slot TEXT NOT NULL, patient TEXT NOT NULL, UNIQUE(doc_id, slot));\n"
        "CREATE TABLE waitlist (patient TEXT PRIMARY KEY, doc_id INTEGER NOT NULL);\n"
        "CREATE TRIGGER trg_clear_wait AFTER INSERT ON appts\n"
        "BEGIN\n"
        "  DELETE FROM waitlist WHERE patient = NEW.patient AND doc_id = NEW.doc_id;\n"
        "END;"
    )
    t26 = {
        "appts": {"columns": ["id", "doc_id", "slot", "patient"], "rows": [[1, 10, "09:00", "Ana"], [2, 10, "10:00", "Ben"]]},
        "waitlist": {"columns": ["patient", "doc_id"], "rows": [["Cara", 10], ["Dan", 10]]},
    }
    tasks.extend([
        _mk_task(
            tid="sql-st-appt-book-ok", family="sql-clinic-appointments", schema=s26, tables=t26,
            query="BEGIN; INSERT INTO appts VALUES (3, 10, '11:00', 'Cara'); COMMIT; SELECT id, slot, patient FROM appts ORDER BY id;",
            bucket="stateful", pair_id="st-appt-slot", features=["trigger", "unique-constraint", "transaction"], tier=3, world_mode="stateful",
        ),
        _mk_task(
            tid="sql-st-appt-book-conflict", family="sql-clinic-appointments", schema=s26, tables=t26,
            query="BEGIN; INSERT INTO appts VALUES (3, 10, '10:00', 'Cara'); COMMIT;",
            bucket="stateful", pair_id="st-appt-slot", features=["trigger", "unique-constraint", "rollback"], tier=3, world_mode="stateful",
        ),
        _mk_task(
            tid="sql-st-appt-resched-sp-undo", family="sql-clinic-appointments", schema=s26, tables=t26,
            query="BEGIN; UPDATE appts SET slot = '11:00' WHERE id = 2; SAVEPOINT s; DELETE FROM appts WHERE id = 1; ROLLBACK TO s; RELEASE s; COMMIT; SELECT id, slot FROM appts ORDER BY id;",
            bucket="stateful", pair_id="st-appt-sp", features=["savepoint", "transaction"], tier=3, world_mode="stateful",
        ),
        _mk_task(
            tid="sql-st-appt-resched-sp-keep", family="sql-clinic-appointments", schema=s26, tables=t26,
            query="BEGIN; UPDATE appts SET slot = '11:00' WHERE id = 2; SAVEPOINT s; DELETE FROM appts WHERE id = 1; RELEASE s; COMMIT; SELECT id, slot FROM appts ORDER BY id;",
            bucket="stateful", pair_id="st-appt-sp", features=["savepoint", "transaction"], tier=3, world_mode="stateful",
        ),
        _mk_task(
            tid="sql-st-appt-upsert-replace", family="sql-clinic-appointments", schema=s26, tables=t26,
            query="INSERT INTO appts (id, doc_id, slot, patient) VALUES (9, 10, '10:00', 'Dan') ON CONFLICT(doc_id, slot) DO UPDATE SET patient = excluded.patient; SELECT id, slot, patient FROM appts ORDER BY id;",
            bucket="stateful", pair_id="st-appt-upsert", features=["upsert"], tier=3, world_mode="stateful",
        ),
        _mk_task(
            tid="sql-st-appt-upsert-ignore", family="sql-clinic-appointments", schema=s26, tables=t26,
            query="INSERT INTO appts (id, doc_id, slot, patient) VALUES (9, 10, '10:00', 'Dan') ON CONFLICT(doc_id, slot) DO NOTHING; SELECT id, slot, patient FROM appts ORDER BY id;",
            bucket="stateful", pair_id="st-appt-upsert", features=["upsert"], tier=3, world_mode="stateful",
        ),
    ])

    # --- Domain 27: Order Fulfillment & SET NULL vs CASCADE ---
    s27_null = (
        "CREATE TABLE couriers (id INTEGER PRIMARY KEY, name TEXT NOT NULL);\n"
        "CREATE TABLE parcels (id INTEGER PRIMARY KEY, courier_id INTEGER REFERENCES couriers(id) ON DELETE SET NULL, addr TEXT NOT NULL, state TEXT NOT NULL);\n"
        "CREATE TABLE parcel_log (id INTEGER PRIMARY KEY AUTOINCREMENT, parcel_id INTEGER NOT NULL, old_s TEXT, new_s TEXT);\n"
        "CREATE TRIGGER trg_p_state AFTER UPDATE OF state ON parcels BEGIN INSERT INTO parcel_log (parcel_id, old_s, new_s) VALUES (NEW.id, OLD.state, NEW.state); END;"
    )
    s27_cas = s27_null.replace("ON DELETE SET NULL", "ON DELETE CASCADE")
    t27 = {
        "couriers": {"columns": ["id", "name"], "rows": [[1, "FastCo"], [2, "AirCo"]]},
        "parcels": {"columns": ["id", "courier_id", "addr", "state"], "rows": [[10, 1, "12 Oak", "packed"], [11, 2, "9 Elm", "packed"]]},
        "parcel_log": {"columns": ["id", "parcel_id", "old_s", "new_s"], "rows": []},
    }
    tasks.extend([
        _mk_task(
            tid="sql-st-fulf-del-setnull", family="sql-order-fulfillment", schema=s27_null, tables=t27,
            query="BEGIN; DELETE FROM couriers WHERE id = 1; COMMIT; SELECT id, courier_id, state FROM parcels ORDER BY id;",
            bucket="stateful", pair_id="st-fulf-fk", features=["foreign-key", "transaction"], tier=3, world_mode="stateful",
        ),
        _mk_task(
            tid="sql-st-fulf-del-cascade", family="sql-order-fulfillment", schema=s27_cas, tables=t27,
            query="BEGIN; DELETE FROM couriers WHERE id = 1; COMMIT; SELECT id, courier_id, state FROM parcels ORDER BY id;",
            bucket="stateful", pair_id="st-fulf-fk", features=["foreign-key", "cascade", "transaction"], tier=3, world_mode="stateful",
        ),
        _mk_task(
            tid="sql-st-fulf-ship-ok", family="sql-order-fulfillment", schema=s27_null, tables=t27,
            query="BEGIN; UPDATE parcels SET state = 'shipped' WHERE id = 10; INSERT INTO parcels VALUES (12, 2, '5 Pine', 'packed'); COMMIT; SELECT id, state FROM parcels ORDER BY id;",
            bucket="stateful", pair_id="st-fulf-notnull", features=["trigger", "transaction"], tier=3, world_mode="stateful",
        ),
        _mk_task(
            tid="sql-st-fulf-null-addr-err", family="sql-order-fulfillment", schema=s27_null, tables=t27,
            query="BEGIN; UPDATE parcels SET state = 'shipped' WHERE id = 10; INSERT INTO parcels VALUES (12, 2, NULL, 'packed'); COMMIT;",
            bucket="stateful", pair_id="st-fulf-notnull", features=["trigger", "not-null", "rollback"], tier=3, world_mode="stateful",
        ),
        _mk_task(
            tid="sql-st-fulf-two-step-log", family="sql-order-fulfillment", schema=s27_null, tables=t27,
            query="BEGIN; UPDATE parcels SET state = 'shipped' WHERE id = 10; UPDATE parcels SET state = 'delivered' WHERE id = 10; COMMIT; SELECT parcel_id, old_s, new_s FROM parcel_log ORDER BY id;",
            bucket="stateful", pair_id="st-fulf-trig", features=["trigger", "transaction"], tier=3, world_mode="stateful",
        ),
        _mk_task(
            tid="sql-st-fulf-one-step-log", family="sql-order-fulfillment", schema=s27_null, tables=t27,
            query="BEGIN; UPDATE parcels SET state = 'delivered' WHERE id = 10; COMMIT; SELECT parcel_id, old_s, new_s FROM parcel_log ORDER BY id;",
            bucket="stateful", pair_id="st-fulf-trig", features=["trigger", "transaction"], tier=3, world_mode="stateful",
        ),
    ])

    # --- Domain 28: Library Holds & Checkout ---
    s28 = (
        "CREATE TABLE catalog (isbn TEXT PRIMARY KEY, copies INTEGER NOT NULL CHECK (copies >= 0), checkouts INTEGER NOT NULL DEFAULT 0);\n"
        "CREATE TABLE holds (id INTEGER PRIMARY KEY, isbn TEXT NOT NULL REFERENCES catalog(isbn), patron TEXT NOT NULL);\n"
        "CREATE TRIGGER trg_checkout AFTER INSERT ON holds BEGIN UPDATE catalog SET copies = copies - 1, checkouts = checkouts + 1 WHERE isbn = NEW.isbn; END;"
    )
    t28 = {
        "catalog": {"columns": ["isbn", "copies", "checkouts"], "rows": [["B1", 1, 4], ["B2", 0, 7]]},
        "holds": {"columns": ["id", "isbn", "patron"], "rows": []},
    }
    tasks.extend([
        _mk_task(
            tid="sql-st-lib-checkout-ok", family="sql-library-holds", schema=s28, tables=t28,
            query="BEGIN; INSERT INTO holds VALUES (1, 'B1', 'Ada'); COMMIT; SELECT isbn, copies, checkouts FROM catalog ORDER BY isbn;",
            bucket="stateful", pair_id="st-lib-copies", features=["trigger", "check-constraint", "transaction"], tier=3, world_mode="stateful",
        ),
        _mk_task(
            tid="sql-st-lib-checkout-empty", family="sql-library-holds", schema=s28, tables=t28,
            query="BEGIN; INSERT INTO holds VALUES (1, 'B2', 'Ada'); COMMIT;",
            bucket="stateful", pair_id="st-lib-copies", features=["trigger", "check-constraint", "rollback"], tier=3, world_mode="stateful",
        ),
        _mk_task(
            tid="sql-st-lib-return-and-del", family="sql-library-holds", schema=s28,
            tables={"catalog": t28["catalog"], "holds": {"columns": ["id", "isbn", "patron"], "rows": [[1, "B2", "Ben"]]}},
            query="BEGIN; DELETE FROM holds WHERE id = 1 RETURNING id, isbn, patron; UPDATE catalog SET copies = copies + 1 WHERE isbn = 'B2'; COMMIT; SELECT isbn, copies FROM catalog ORDER BY isbn;",
            bucket="stateful", pair_id="st-lib-ret", features=["returning", "transaction"], tier=3, world_mode="stateful",
        ),
        _mk_task(
            tid="sql-st-lib-del-returning", family="sql-library-holds", schema=s28,
            tables={"catalog": t28["catalog"], "holds": {"columns": ["id", "isbn", "patron"], "rows": [[1, "B2", "Ben"]]}},
            query="DELETE FROM holds WHERE id = 1 RETURNING id, isbn, patron;",
            bucket="stateful", pair_id="st-lib-ret", features=["returning"], tier=2, world_mode="stateful",
        ),
        _mk_task(
            tid="sql-st-lib-double-checkout-err", family="sql-library-holds", schema=s28, tables=t28,
            query="BEGIN; INSERT INTO holds VALUES (1, 'B1', 'Ada'); INSERT INTO holds VALUES (2, 'B1', 'Ben'); COMMIT;",
            bucket="stateful", pair_id="st-lib-double", features=["trigger", "check-constraint", "rollback"], tier=4, world_mode="stateful",
        ),
        _mk_task(
            tid="sql-st-lib-restock-then-double-ok", family="sql-library-holds", schema=s28, tables=t28,
            query="BEGIN; UPDATE catalog SET copies = copies + 1 WHERE isbn = 'B1'; INSERT INTO holds VALUES (1, 'B1', 'Ada'); INSERT INTO holds VALUES (2, 'B1', 'Ben'); COMMIT; SELECT isbn, copies, checkouts FROM catalog ORDER BY isbn;",
            bucket="stateful", pair_id="st-lib-double", features=["trigger", "check-constraint", "transaction"], tier=4, world_mode="stateful",
        ),
    ])

    # --- Domain 29: Feature Flags & Audit Trail ---
    s29 = (
        "CREATE TABLE flags (k TEXT PRIMARY KEY, enabled INTEGER NOT NULL CHECK (enabled IN (0, 1)), ver INTEGER NOT NULL);\n"
        "CREATE TABLE flag_audit (id INTEGER PRIMARY KEY AUTOINCREMENT, k TEXT NOT NULL, old_e INTEGER, new_e INTEGER, ver INTEGER NOT NULL);\n"
        "CREATE TRIGGER trg_flag_upd AFTER UPDATE ON flags BEGIN INSERT INTO flag_audit (k, old_e, new_e, ver) VALUES (NEW.k, OLD.enabled, NEW.enabled, NEW.ver); END;"
    )
    t29 = {
        "flags": {"columns": ["k", "enabled", "ver"], "rows": [["dark_ui", 0, 1], ["beta_sql", 1, 2]]},
        "flag_audit": {"columns": ["id", "k", "old_e", "new_e", "ver"], "rows": []},
    }
    tasks.extend([
        _mk_task(
            tid="sql-st-flag-upsert-bump", family="sql-feature-flags", schema=s29, tables=t29,
            query=(
                "INSERT INTO flags VALUES ('dark_ui', 1, 1), ('fast_plan', 1, 1) "
                "ON CONFLICT(k) DO UPDATE SET enabled = excluded.enabled, ver = flags.ver + 1; "
                "SELECT k, enabled, ver FROM flags ORDER BY k;"
            ),
            bucket="stateful", pair_id="st-flag-upsert", features=["upsert", "trigger"], tier=3, world_mode="stateful",
        ),
        _mk_task(
            tid="sql-st-flag-upsert-ignore", family="sql-feature-flags", schema=s29, tables=t29,
            query=(
                "INSERT INTO flags VALUES ('dark_ui', 1, 1), ('fast_plan', 1, 1) "
                "ON CONFLICT(k) DO NOTHING; "
                "SELECT k, enabled, ver FROM flags ORDER BY k;"
            ),
            bucket="stateful", pair_id="st-flag-upsert", features=["upsert", "trigger"], tier=3, world_mode="stateful",
        ),
        _mk_task(
            tid="sql-st-flag-check-invalid", family="sql-feature-flags", schema=s29, tables=t29,
            query="BEGIN; UPDATE flags SET enabled = 2, ver = ver + 1 WHERE k = 'dark_ui'; COMMIT;",
            bucket="stateful", pair_id="st-flag-check", features=["check-constraint", "rollback"], tier=3, world_mode="stateful",
        ),
        _mk_task(
            tid="sql-st-flag-check-valid", family="sql-feature-flags", schema=s29, tables=t29,
            query="BEGIN; UPDATE flags SET enabled = 1, ver = ver + 1 WHERE k = 'dark_ui'; COMMIT; SELECT k, enabled, ver FROM flags ORDER BY k;",
            bucket="stateful", pair_id="st-flag-check", features=["check-constraint", "trigger", "transaction"], tier=3, world_mode="stateful",
        ),
        _mk_task(
            tid="sql-st-flag-sp-undo", family="sql-feature-flags", schema=s29, tables=t29,
            query="BEGIN; UPDATE flags SET enabled = 1, ver = ver + 1 WHERE k = 'dark_ui'; SAVEPOINT sp; UPDATE flags SET enabled = 0, ver = ver + 1 WHERE k = 'beta_sql'; ROLLBACK TO sp; RELEASE sp; COMMIT; SELECT k, enabled, ver FROM flags ORDER BY k;",
            bucket="stateful", pair_id="st-flag-sp", features=["savepoint", "trigger", "transaction"], tier=4, world_mode="stateful",
        ),
        _mk_task(
            tid="sql-st-flag-sp-keep", family="sql-feature-flags", schema=s29, tables=t29,
            query="BEGIN; UPDATE flags SET enabled = 1, ver = ver + 1 WHERE k = 'dark_ui'; SAVEPOINT sp; UPDATE flags SET enabled = 0, ver = ver + 1 WHERE k = 'beta_sql'; RELEASE sp; COMMIT; SELECT k, enabled, ver FROM flags ORDER BY k;",
            bucket="stateful", pair_id="st-flag-sp", features=["savepoint", "trigger", "transaction"], tier=4, world_mode="stateful",
        ),
    ])

    # --- Domain 30: Event Ticketing Seats ---
    s30 = (
        "CREATE TABLE events (id INTEGER PRIMARY KEY, name TEXT NOT NULL, revenue INTEGER NOT NULL DEFAULT 0);\n"
        "CREATE TABLE seats (id INTEGER PRIMARY KEY, event_id INTEGER NOT NULL REFERENCES events(id), seat_no TEXT NOT NULL, price INTEGER NOT NULL, status TEXT NOT NULL CHECK (status IN ('open','held','sold')), UNIQUE(event_id, seat_no));\n"
        "CREATE TRIGGER trg_seat_sold AFTER UPDATE OF status ON seats WHEN NEW.status = 'sold' AND OLD.status != 'sold' BEGIN UPDATE events SET revenue = revenue + NEW.price WHERE id = NEW.event_id; END;"
    )
    t30 = {
        "events": {"columns": ["id", "name", "revenue"], "rows": [[1, "Jazz", 100]]},
        "seats": {"columns": ["id", "event_id", "seat_no", "price", "status"], "rows": [
            [1, 1, "A1", 100, "sold"], [2, 1, "A2", 100, "open"], [3, 1, "A3", 80, "held"]
        ]},
    }
    tasks.extend([
        _mk_task(
            tid="sql-st-tix-sell-ok", family="sql-ticketing-seats", schema=s30, tables=t30,
            query="BEGIN; UPDATE seats SET status = 'sold' WHERE id IN (2, 3); COMMIT; SELECT name, revenue FROM events;",
            bucket="stateful", pair_id="st-tix-sell", features=["trigger", "transaction"], tier=3, world_mode="stateful",
        ),
        _mk_task(
            tid="sql-st-tix-sell-idempotent", family="sql-ticketing-seats", schema=s30, tables=t30,
            query="BEGIN; UPDATE seats SET status = 'sold' WHERE id IN (1, 2); COMMIT; SELECT name, revenue FROM events;",
            bucket="stateful", pair_id="st-tix-sell", features=["trigger", "transaction"], tier=3, world_mode="stateful",
        ),
        _mk_task(
            tid="sql-st-tix-bad-status", family="sql-ticketing-seats", schema=s30, tables=t30,
            query="BEGIN; UPDATE seats SET status = 'sold' WHERE id = 2; UPDATE seats SET status = 'void' WHERE id = 3; COMMIT;",
            bucket="stateful", pair_id="st-tix-check", features=["check-constraint", "rollback"], tier=3, world_mode="stateful",
        ),
        _mk_task(
            tid="sql-st-tix-valid-open", family="sql-ticketing-seats", schema=s30, tables=t30,
            query="BEGIN; UPDATE seats SET status = 'sold' WHERE id = 2; UPDATE seats SET status = 'open' WHERE id = 3; COMMIT; SELECT id, status FROM seats ORDER BY id;",
            bucket="stateful", pair_id="st-tix-check", features=["check-constraint", "trigger", "transaction"], tier=3, world_mode="stateful",
        ),
        _mk_task(
            tid="sql-st-tix-dup-seat-err", family="sql-ticketing-seats", schema=s30, tables=t30,
            query="BEGIN; INSERT INTO seats VALUES (4, 1, 'A2', 90, 'open'); COMMIT;",
            bucket="stateful", pair_id="st-tix-uniq", features=["unique-constraint", "rollback"], tier=2, world_mode="stateful",
        ),
        _mk_task(
            tid="sql-st-tix-new-seat-ok", family="sql-ticketing-seats", schema=s30, tables=t30,
            query="BEGIN; INSERT INTO seats VALUES (4, 1, 'A4', 90, 'open'); COMMIT; SELECT seat_no, price FROM seats ORDER BY id;",
            bucket="stateful", pair_id="st-tix-uniq", features=["unique-constraint", "transaction"], tier=2, world_mode="stateful",
        ),
    ])

    # --- Domain 31: Payroll & Deductions ---
    s31_res = (
        "CREATE TABLE employees (id INTEGER PRIMARY KEY, name TEXT NOT NULL, base_pay INTEGER NOT NULL);\n"
        "CREATE TABLE paystubs (id INTEGER PRIMARY KEY, emp_id INTEGER NOT NULL REFERENCES employees(id) ON DELETE RESTRICT, gross INTEGER NOT NULL, deduct INTEGER NOT NULL CHECK (deduct >= 0 AND deduct <= gross));"
    )
    s31_cas = s31_res.replace("ON DELETE RESTRICT", "ON DELETE CASCADE")
    t31 = {
        "employees": {"columns": ["id", "name", "base_pay"], "rows": [[1, "Lin", 5000], [2, "Max", 4000]]},
        "paystubs": {"columns": ["id", "emp_id", "gross", "deduct"], "rows": [[10, 1, 5000, 1200], [11, 2, 4000, 800]]},
    }
    tasks.extend([
        _mk_task(
            tid="sql-st-pay-del-restrict", family="sql-payroll-runs", schema=s31_res, tables=t31,
            query="BEGIN; DELETE FROM employees WHERE id = 2; COMMIT;",
            bucket="stateful", pair_id="st-pay-fk", features=["foreign-key", "rollback"], tier=3, world_mode="stateful",
        ),
        _mk_task(
            tid="sql-st-pay-del-cascade", family="sql-payroll-runs", schema=s31_cas, tables=t31,
            query="BEGIN; DELETE FROM employees WHERE id = 2; COMMIT; SELECT id, emp_id, gross - deduct AS net FROM paystubs ORDER BY id;",
            bucket="stateful", pair_id="st-pay-fk", features=["foreign-key", "cascade", "transaction"], tier=3, world_mode="stateful",
        ),
        _mk_task(
            tid="sql-st-pay-deduct-ok", family="sql-payroll-runs", schema=s31_res, tables=t31,
            query="BEGIN; UPDATE paystubs SET deduct = deduct + 500 WHERE emp_id = 1; COMMIT; SELECT id, gross - deduct AS net FROM paystubs ORDER BY id;",
            bucket="stateful", pair_id="st-pay-check", features=["check-constraint", "transaction"], tier=2, world_mode="stateful",
        ),
        _mk_task(
            tid="sql-st-pay-deduct-over", family="sql-payroll-runs", schema=s31_res, tables=t31,
            query="BEGIN; UPDATE paystubs SET deduct = deduct + 4000 WHERE emp_id = 1; COMMIT;",
            bucket="stateful", pair_id="st-pay-check", features=["check-constraint", "rollback"], tier=3, world_mode="stateful",
        ),
        _mk_task(
            tid="sql-st-pay-raise-batch", family="sql-payroll-runs", schema=s31_res, tables=t31,
            query="BEGIN; UPDATE employees SET base_pay = base_pay + 500; INSERT INTO paystubs VALUES (12, 1, 5500, 1300); COMMIT; SELECT name, base_pay FROM employees ORDER BY id;",
            bucket="stateful", pair_id="st-pay-batch", features=["transaction"], tier=2, world_mode="stateful",
        ),
        _mk_task(
            tid="sql-st-pay-raise-single", family="sql-payroll-runs", schema=s31_res, tables=t31,
            query="BEGIN; UPDATE employees SET base_pay = base_pay + 500 WHERE id = 1; INSERT INTO paystubs VALUES (12, 1, 5500, 1300); COMMIT; SELECT name, base_pay FROM employees ORDER BY id;",
            bucket="stateful", pair_id="st-pay-batch", features=["transaction"], tier=2, world_mode="stateful",
        ),
    ])

    # --- Domain 32: Subscription Dunning State Machine ---
    s32 = (
        "CREATE TABLE subs (id INTEGER PRIMARY KEY, tenant TEXT NOT NULL, state TEXT NOT NULL, retries INTEGER NOT NULL DEFAULT 0);\n"
        "CREATE TABLE bills (id INTEGER PRIMARY KEY, sub_id INTEGER NOT NULL REFERENCES subs(id), amount INTEGER NOT NULL, paid INTEGER NOT NULL);\n"
        "CREATE TRIGGER trg_sub_fsm BEFORE UPDATE OF state ON subs WHEN OLD.state = 'cancelled' AND NEW.state = 'active'\n"
        "BEGIN\n"
        "  SELECT RAISE(ABORT, 'invalid transition: cancelled -> active');\n"
        "END;"
    )
    t32 = {
        "subs": {"columns": ["id", "tenant", "state", "retries"], "rows": [[1, "t1", "trialing", 0], [2, "t2", "cancelled", 2]]},
        "bills": {"columns": ["id", "sub_id", "amount", "paid"], "rows": [[10, 1, 99, 0]]},
    }
    tasks.extend([
        _mk_task(
            tid="sql-st-sub-valid-activate", family="sql-subscription-dunning", schema=s32, tables=t32,
            query="BEGIN; UPDATE subs SET state = 'active' WHERE id = 1; UPDATE bills SET paid = 1 WHERE id = 10; COMMIT; SELECT id, state FROM subs ORDER BY id;",
            bucket="stateful", pair_id="st-sub-fsm", features=["trigger", "transaction"], tier=3, world_mode="stateful",
        ),
        _mk_task(
            tid="sql-st-sub-invalid-reactivate", family="sql-subscription-dunning", schema=s32, tables=t32,
            query="BEGIN; UPDATE bills SET paid = 1 WHERE id = 10; UPDATE subs SET state = 'active' WHERE id = 2; COMMIT;",
            bucket="stateful", pair_id="st-sub-fsm", features=["trigger", "rollback"], tier=4, world_mode="stateful",
        ),
        _mk_task(
            tid="sql-st-sub-upsert-bill-upd", family="sql-subscription-dunning", schema=s32, tables=t32,
            query="INSERT INTO bills VALUES (10, 1, 149, 1) ON CONFLICT(id) DO UPDATE SET amount = excluded.amount, paid = excluded.paid; SELECT id, amount, paid FROM bills ORDER BY id;",
            bucket="stateful", pair_id="st-sub-upsert", features=["upsert"], tier=3, world_mode="stateful",
        ),
        _mk_task(
            tid="sql-st-sub-upsert-bill-ign", family="sql-subscription-dunning", schema=s32, tables=t32,
            query="INSERT INTO bills VALUES (10, 1, 149, 1) ON CONFLICT(id) DO NOTHING; SELECT id, amount, paid FROM bills ORDER BY id;",
            bucket="stateful", pair_id="st-sub-upsert", features=["upsert"], tier=3, world_mode="stateful",
        ),
        _mk_task(
            tid="sql-st-sub-dunning-sp-rollback", family="sql-subscription-dunning", schema=s32, tables=t32,
            query="BEGIN; UPDATE subs SET retries = retries + 1 WHERE id = 1; SAVEPOINT d1; UPDATE subs SET state = 'past_due' WHERE id = 1; ROLLBACK TO d1; RELEASE d1; COMMIT; SELECT id, state, retries FROM subs ORDER BY id;",
            bucket="stateful", pair_id="st-sub-sp", features=["savepoint", "transaction"], tier=3, world_mode="stateful",
        ),
        _mk_task(
            tid="sql-st-sub-dunning-sp-commit", family="sql-subscription-dunning", schema=s32, tables=t32,
            query="BEGIN; UPDATE subs SET retries = retries + 1 WHERE id = 1; SAVEPOINT d1; UPDATE subs SET state = 'past_due' WHERE id = 1; RELEASE d1; COMMIT; SELECT id, state, retries FROM subs ORDER BY id;",
            bucket="stateful", pair_id="st-sub-sp", features=["savepoint", "transaction"], tier=3, world_mode="stateful",
        ),
    ])

    return tasks


# ===========================================================================
# Category 4: Large-DB On-Demand Multi-Tool-Call Tasks (10 domains x 6 = 60)
# Every DB has 50-420 rows across 5 tables; every teacher trace emits
# batched parallel multi-tool calls (>= 2 calls in one assistant turn!).
# ===========================================================================

def _gen_ondemand_domain(
    *,
    domain_idx: int,
    family: str,
    prefix: str,
    entities: tuple[str, str, str, str, str],
    schema: str,
    tables: dict[str, dict[str, Any]],
    specs: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for sp in specs:
        out.append(_mk_task(
            tid=f"sql-od-{prefix}-{sp['slug']}",
            family=family,
            schema=schema,
            tables=tables,
            query=sp["query"],
            bucket="ondemand",
            pair_id=f"od-{prefix}-{sp['pair']}",
            features=["ondemand-db", "batched-tool-calls", *sp.get("features", [])],
            tier=sp.get("tier", 4),
            sql_mode="ondemand",
            world_mode="readonly",
            teacher_batches=sp["batches"],
        ))
    return out


def build_ondemand_tasks() -> list[dict[str, Any]]:
    tasks: list[dict[str, Any]] = []

    # --- Domain 33: Large E-Commerce DB (5 tables, 940 rows) ---
    rng = random.Random(7001)
    s33 = (
        "CREATE TABLE customers (id INTEGER PRIMARY KEY, name TEXT NOT NULL, region TEXT NOT NULL, tier TEXT NOT NULL);\n"
        "CREATE INDEX idx_cust_region_tier ON customers(region, tier);\n"
        "CREATE TABLE products (id INTEGER PRIMARY KEY, title TEXT NOT NULL, category TEXT NOT NULL, price INTEGER NOT NULL);\n"
        "CREATE INDEX idx_prod_cat ON products(category);\n"
        "CREATE TABLE orders (id INTEGER PRIMARY KEY, customer_id INTEGER NOT NULL REFERENCES customers(id), "
        "product_id INTEGER NOT NULL REFERENCES products(id), status TEXT NOT NULL, qty INTEGER NOT NULL, day TEXT NOT NULL);\n"
        "CREATE INDEX idx_ord_status ON orders(status);\n"
        "CREATE INDEX idx_ord_cust ON orders(customer_id);\n"
        "CREATE TABLE shipments (id INTEGER PRIMARY KEY, order_id INTEGER NOT NULL REFERENCES orders(id), carrier TEXT NOT NULL, delayed INTEGER NOT NULL);\n"
        "CREATE INDEX idx_ship_order ON shipments(order_id);\n"
        "CREATE TABLE reviews (id INTEGER PRIMARY KEY, product_id INTEGER NOT NULL REFERENCES products(id), rating INTEGER NOT NULL);\n"
        "CREATE INDEX idx_rev_prod ON reviews(product_id);"
    )
    t33_cust = [[i, f"Cust{i:03d}", ["US", "EU", "APAC", "LATAM"][i % 4], "vip" if i % 15 == 0 else ("pro" if i % 4 == 0 else "std")] for i in range(1, 121)]
    t33_prod = [[i, f"Item{i:02d}", ["audio", "books", "home", "optics", "tools"][i % 5], 20 + (i * 7) % 180] for i in range(1, 81)]
    t33_ord = []
    for i in range(1, 361):
        cid = ((i * 11) % 120) + 1
        pid = ((i * 13) % 80) + 1
        st = "escalated" if i in (7, 41, 83, 129, 211, 299) else ("backorder" if i in (15, 72, 164, 250, 318) else ("paid" if i % 3 else "shipped"))
        t33_ord.append([i, cid, pid, st, (i % 4) + 1, f"2025-0{(i % 6) + 1}-{(i % 28) + 1:02d}"])
    t33_ship = [[i, i, ["UPS", "DHL", "FedEx"][i % 3], 1 if i in (7, 83, 299) else 0] for i in range(1, 241)]
    t33_rev = [[i, ((i * 5) % 80) + 1, (i % 5) + 1] for i in range(1, 141)]
    t33 = {
        "customers": {"columns": ["id", "name", "region", "tier"], "rows": t33_cust},
        "products": {"columns": ["id", "title", "category", "price"], "rows": t33_prod},
        "orders": {"columns": ["id", "customer_id", "product_id", "status", "qty", "day"], "rows": t33_ord},
        "shipments": {"columns": ["id", "order_id", "carrier", "delayed"], "rows": t33_ship},
        "reviews": {"columns": ["id", "product_id", "rating"], "rows": t33_rev},
    }
    tasks.extend(_gen_ondemand_domain(
        domain_idx=33, family="sql-od-ecommerce", prefix="ecom",
        entities=("customers", "products", "orders", "shipments", "reviews"), schema=s33, tables=t33,
        specs=[
            {
                "slug": "escalated-join", "pair": "status-flip", "features": ["join"],
                "query": (
                    "SELECT o.id, c.name, p.title, o.qty * p.price AS total "
                    "FROM orders o JOIN customers c ON c.id = o.customer_id JOIN products p ON p.id = o.product_id "
                    "WHERE o.status = 'escalated' ORDER BY o.id;"
                ),
                "batches": [
                    [
                        {"operation": "db.index_lookup", "arguments": ["orders", "idx_ord_status", {"status": "escalated"}]},
                        {"operation": "db.table_stats", "arguments": ["customers"]},
                        {"operation": "db.table_stats", "arguments": ["products"]},
                    ],
                    [
                        {"operation": "db.index_lookup", "arguments": ["customers", "PRIMARY", {"id": {"$from_prev_values": {"table": "orders", "column": "customer_id"}}}]},
                        {"operation": "db.index_lookup", "arguments": ["products", "PRIMARY", {"id": {"$from_prev_values": {"table": "orders", "column": "product_id"}}}]},
                    ],
                ],
            },
            {
                "slug": "backorder-join", "pair": "status-flip", "features": ["join"],
                "query": (
                    "SELECT o.id, c.name, p.title, o.qty * p.price AS total "
                    "FROM orders o JOIN customers c ON c.id = o.customer_id JOIN products p ON p.id = o.product_id "
                    "WHERE o.status = 'backorder' ORDER BY o.id;"
                ),
                "batches": [
                    [
                        {"operation": "db.index_lookup", "arguments": ["orders", "idx_ord_status", {"status": "backorder"}]},
                        {"operation": "db.table_stats", "arguments": ["customers"]},
                        {"operation": "db.table_stats", "arguments": ["products"]},
                    ],
                    [
                        {"operation": "db.index_lookup", "arguments": ["customers", "PRIMARY", {"id": {"$from_prev_values": {"table": "orders", "column": "customer_id"}}}]},
                        {"operation": "db.index_lookup", "arguments": ["products", "PRIMARY", {"id": {"$from_prev_values": {"table": "orders", "column": "product_id"}}}]},
                    ],
                ],
            },
            {
                "slug": "escalated-left-ship", "pair": "ship-join", "features": ["left-join"],
                "query": (
                    "SELECT o.id, c.region, s.carrier, COALESCE(s.delayed, -1) AS delayed_flag "
                    "FROM orders o JOIN customers c ON c.id = o.customer_id "
                    "LEFT JOIN shipments s ON s.order_id = o.id WHERE o.status = 'escalated' ORDER BY o.id;"
                ),
                "batches": [
                    [
                        {"operation": "db.index_lookup", "arguments": ["orders", "idx_ord_status", {"status": "escalated"}]},
                        {"operation": "db.table_stats", "arguments": ["shipments"]},
                    ],
                    [
                        {"operation": "db.index_lookup", "arguments": ["customers", "PRIMARY", {"id": {"$from_prev_values": {"table": "orders", "column": "customer_id"}}}]},
                        {"operation": "db.index_lookup", "arguments": ["shipments", "idx_ship_order", {"order_id": {"$from_prev_values": {"table": "orders", "column": "id"}}}]},
                    ],
                ],
            },
            {
                "slug": "escalated-inner-ship", "pair": "ship-join", "features": ["join"],
                "query": (
                    "SELECT o.id, c.region, s.carrier, s.delayed AS delayed_flag "
                    "FROM orders o JOIN customers c ON c.id = o.customer_id "
                    "JOIN shipments s ON s.order_id = o.id WHERE o.status = 'escalated' ORDER BY o.id;"
                ),
                "batches": [
                    [
                        {"operation": "db.index_lookup", "arguments": ["orders", "idx_ord_status", {"status": "escalated"}]},
                        {"operation": "db.table_stats", "arguments": ["shipments"]},
                    ],
                    [
                        {"operation": "db.index_lookup", "arguments": ["customers", "PRIMARY", {"id": {"$from_prev_values": {"table": "orders", "column": "customer_id"}}}]},
                        {"operation": "db.index_lookup", "arguments": ["shipments", "idx_ship_order", {"order_id": {"$from_prev_values": {"table": "orders", "column": "id"}}}]},
                    ],
                ],
            },
            {
                "slug": "eu-vip-orders", "pair": "region-vip", "features": ["join", "group-by"],
                "query": (
                    "SELECT c.name, COUNT(o.id) AS order_cnt, SUM(o.qty) AS units "
                    "FROM customers c LEFT JOIN orders o ON o.customer_id = c.id "
                    "WHERE c.region = 'EU' AND c.tier = 'vip' GROUP BY c.id, c.name ORDER BY c.id;"
                ),
                "batches": [
                    [
                        {"operation": "db.index_lookup", "arguments": ["customers", "idx_cust_region_tier", {"region": "EU", "tier": "vip"}]},
                        {"operation": "db.table_stats", "arguments": ["orders"]},
                    ],
                    [
                        {"operation": "db.index_lookup", "arguments": ["orders", "idx_ord_cust", {"customer_id": {"$from_prev_values": {"table": "customers", "column": "id"}}}]},
                    ],
                ],
            },
            {
                "slug": "us-vip-orders", "pair": "region-vip", "features": ["join", "group-by"],
                "query": (
                    "SELECT c.name, COUNT(o.id) AS order_cnt, SUM(o.qty) AS units "
                    "FROM customers c LEFT JOIN orders o ON o.customer_id = c.id "
                    "WHERE c.region = 'US' AND c.tier = 'vip' GROUP BY c.id, c.name ORDER BY c.id;"
                ),
                "batches": [
                    [
                        {"operation": "db.index_lookup", "arguments": ["customers", "idx_cust_region_tier", {"region": "US", "tier": "vip"}]},
                        {"operation": "db.table_stats", "arguments": ["orders"]},
                    ],
                    [
                        {"operation": "db.index_lookup", "arguments": ["orders", "idx_ord_cust", {"customer_id": {"$from_prev_values": {"table": "customers", "column": "id"}}}]},
                    ],
                ],
            },
        ],
    ))

    # --- Helper to build remaining 9 large-DB domains cleanly with rich distinct schemas ---
    # Domain 34: SaaS Telemetry & Invoices
    s34 = (
        "CREATE TABLE plans (id INTEGER PRIMARY KEY, code TEXT NOT NULL, monthly_usd INTEGER NOT NULL);\n"
        "CREATE TABLE tenants (id INTEGER PRIMARY KEY, slug TEXT NOT NULL, plan_id INTEGER NOT NULL REFERENCES plans(id), status TEXT NOT NULL);\n"
        "CREATE INDEX idx_ten_status ON tenants(status);\n"
        "CREATE TABLE invoices (id INTEGER PRIMARY KEY, tenant_id INTEGER NOT NULL REFERENCES tenants(id), state TEXT NOT NULL, usd INTEGER NOT NULL);\n"
        "CREATE INDEX idx_inv_state ON invoices(state);\n"
        "CREATE INDEX idx_inv_ten ON invoices(tenant_id);\n"
        "CREATE TABLE users (id INTEGER PRIMARY KEY, tenant_id INTEGER NOT NULL REFERENCES tenants(id), role TEXT NOT NULL);\n"
        "CREATE INDEX idx_usr_ten ON users(tenant_id);\n"
        "CREATE TABLE usage_events (id INTEGER PRIMARY KEY, tenant_id INTEGER NOT NULL REFERENCES tenants(id), metric TEXT NOT NULL, qty INTEGER NOT NULL);\n"
        "CREATE INDEX idx_usg_ten ON usage_events(tenant_id);"
    )
    t34 = {
        "plans": {"columns": ["id", "code", "monthly_usd"], "rows": [[1, "free", 0], [2, "starter", 49], [3, "pro", 199], [4, "ent", 999]]},
        "tenants": {"columns": ["id", "slug", "plan_id", "status"], "rows": [
            [i, f"ten-{i:03d}", (i % 4) + 1, "delinquent" if i in (5, 22, 47, 73) else ("trial" if i in (9, 31, 64, 88) else "active")]
            for i in range(1, 91)
        ]},
        "invoices": {"columns": ["id", "tenant_id", "state", "usd"], "rows": [
            [i, ((i * 7) % 90) + 1, "overdue" if i in (12, 55, 114, 189, 240) else ("disputed" if i in (19, 88, 177, 261) else "paid"), 49 + (i * 17) % 950]
            for i in range(1, 281)
        ]},
        "users": {"columns": ["id", "tenant_id", "role"], "rows": [[i, ((i * 3) % 90) + 1, "admin" if i % 6 == 0 else "member"] for i in range(1, 221)]},
        "usage_events": {"columns": ["id", "tenant_id", "metric", "qty"], "rows": [[i, ((i * 11) % 90) + 1, ["api", "gpu", "gb"][i % 3], (i % 25) + 1] for i in range(1, 321)]},
    }
    tasks.extend(_gen_ondemand_domain(
        domain_idx=34, family="sql-od-saas-telemetry", prefix="saas",
        entities=("plans", "tenants", "invoices", "users", "usage_events"), schema=s34, tables=t34,
        specs=[
            {
                "slug": "overdue-inv-join", "pair": "inv-state", "features": ["join"],
                "query": "SELECT i.id, t.slug, p.code, i.usd FROM invoices i JOIN tenants t ON t.id = i.tenant_id JOIN plans p ON p.id = t.plan_id WHERE i.state = 'overdue' ORDER BY i.id;",
                "batches": [
                    [{"operation": "db.index_lookup", "arguments": ["invoices", "idx_inv_state", {"state": "overdue"}]}, {"operation": "db.scan_table", "arguments": ["plans", 0, 20]}],
                    [{"operation": "db.index_lookup", "arguments": ["tenants", "PRIMARY", {"id": {"$from_prev_values": {"table": "invoices", "column": "tenant_id"}}}]}],
                ],
            },
            {
                "slug": "disputed-inv-join", "pair": "inv-state", "features": ["join"],
                "query": "SELECT i.id, t.slug, p.code, i.usd FROM invoices i JOIN tenants t ON t.id = i.tenant_id JOIN plans p ON p.id = t.plan_id WHERE i.state = 'disputed' ORDER BY i.id;",
                "batches": [
                    [{"operation": "db.index_lookup", "arguments": ["invoices", "idx_inv_state", {"state": "disputed"}]}, {"operation": "db.scan_table", "arguments": ["plans", 0, 20]}],
                    [{"operation": "db.index_lookup", "arguments": ["tenants", "PRIMARY", {"id": {"$from_prev_values": {"table": "invoices", "column": "tenant_id"}}}]}],
                ],
            },
            {
                "slug": "delinquent-usage", "pair": "ten-status", "features": ["join", "group-by"],
                "query": "SELECT t.slug, COUNT(u.id) AS events, COALESCE(SUM(u.qty), 0) AS total_qty FROM tenants t LEFT JOIN usage_events u ON u.tenant_id = t.id WHERE t.status = 'delinquent' GROUP BY t.id, t.slug ORDER BY t.id;",
                "batches": [
                    [{"operation": "db.index_lookup", "arguments": ["tenants", "idx_ten_status", {"status": "delinquent"}]}, {"operation": "db.table_stats", "arguments": ["usage_events"]}],
                    [{"operation": "db.index_lookup", "arguments": ["usage_events", "idx_usg_ten", {"tenant_id": {"$from_prev_values": {"table": "tenants", "column": "id"}}}]}],
                ],
            },
            {
                "slug": "trial-usage", "pair": "ten-status", "features": ["join", "group-by"],
                "query": "SELECT t.slug, COUNT(u.id) AS events, COALESCE(SUM(u.qty), 0) AS total_qty FROM tenants t LEFT JOIN usage_events u ON u.tenant_id = t.id WHERE t.status = 'trial' GROUP BY t.id, t.slug ORDER BY t.id;",
                "batches": [
                    [{"operation": "db.index_lookup", "arguments": ["tenants", "idx_ten_status", {"status": "trial"}]}, {"operation": "db.table_stats", "arguments": ["usage_events"]}],
                    [{"operation": "db.index_lookup", "arguments": ["usage_events", "idx_usg_ten", {"tenant_id": {"$from_prev_values": {"table": "tenants", "column": "id"}}}]}],
                ],
            },
            {
                "slug": "delinquent-admins", "pair": "ten-users", "features": ["join", "group-by"],
                "query": "SELECT t.slug, COUNT(u.id) AS total_users, SUM(CASE WHEN u.role = 'admin' THEN 1 ELSE 0 END) AS admins FROM tenants t LEFT JOIN users u ON u.tenant_id = t.id WHERE t.status = 'delinquent' GROUP BY t.id, t.slug ORDER BY t.id;",
                "batches": [
                    [{"operation": "db.index_lookup", "arguments": ["tenants", "idx_ten_status", {"status": "delinquent"}]}, {"operation": "db.table_stats", "arguments": ["users"]}],
                    [{"operation": "db.index_lookup", "arguments": ["users", "idx_usr_ten", {"tenant_id": {"$from_prev_values": {"table": "tenants", "column": "id"}}}]}],
                ],
            },
            {
                "slug": "trial-admins", "pair": "ten-users", "features": ["join", "group-by"],
                "query": "SELECT t.slug, COUNT(u.id) AS total_users, SUM(CASE WHEN u.role = 'admin' THEN 1 ELSE 0 END) AS admins FROM tenants t LEFT JOIN users u ON u.tenant_id = t.id WHERE t.status = 'trial' GROUP BY t.id, t.slug ORDER BY t.id;",
                "batches": [
                    [{"operation": "db.index_lookup", "arguments": ["tenants", "idx_ten_status", {"status": "trial"}]}, {"operation": "db.table_stats", "arguments": ["users"]}],
                    [{"operation": "db.index_lookup", "arguments": ["users", "idx_usr_ten", {"tenant_id": {"$from_prev_values": {"table": "tenants", "column": "id"}}}]}],
                ],
            },
        ],
    ))

    # Domain 35: Airline Booking DB
    s35 = (
        "CREATE TABLE airports (code TEXT PRIMARY KEY, city TEXT NOT NULL, tz TEXT NOT NULL);\n"
        "CREATE TABLE aircraft (id INTEGER PRIMARY KEY, model TEXT NOT NULL, seats INTEGER NOT NULL);\n"
        "CREATE TABLE flights (id INTEGER PRIMARY KEY, code TEXT NOT NULL, origin TEXT NOT NULL, dest TEXT NOT NULL, aircraft_id INTEGER NOT NULL, status TEXT NOT NULL);\n"
        "CREATE INDEX idx_flt_status ON flights(status);\n"
        "CREATE INDEX idx_flt_route ON flights(origin, dest);\n"
        "CREATE TABLE passengers (id INTEGER PRIMARY KEY, name TEXT NOT NULL, loyalty TEXT NOT NULL);\n"
        "CREATE TABLE bookings (id INTEGER PRIMARY KEY, flight_id INTEGER NOT NULL, passenger_id INTEGER NOT NULL, fare INTEGER NOT NULL, cabin TEXT NOT NULL);\n"
        "CREATE INDEX idx_bk_flight ON bookings(flight_id);"
    )
    ap_codes = ["SFO", "JFK", "LAX", "ORD", "DEN", "SEA", "MIA", "BOS", "ATL", "DFW", "PHX", "LAS"]
    t35 = {
        "airports": {"columns": ["code", "city", "tz"], "rows": [[c, f"City-{c}", "PT" if c in ("SFO", "LAX", "SEA", "LAS") else "ET"] for c in ap_codes]},
        "aircraft": {"columns": ["id", "model", "seats"], "rows": [[i, f"A3{(i % 5) + 1}0", 120 + (i % 4) * 30] for i in range(1, 26)]},
        "flights": {"columns": ["id", "code", "origin", "dest", "aircraft_id", "status"], "rows": [
            [i, f"FL{i:03d}", ap_codes[i % 12], ap_codes[(i * 5 + 1) % 12], (i % 25) + 1,
             "diverted" if i in (8, 53, 121, 198) else ("cancelled" if i in (14, 79, 144, 219) else "ontime")]
            for i in range(1, 241)
        ]},
        "passengers": {"columns": ["id", "name", "loyalty"], "rows": [[i, f"Pax{i:03d}", "plat" if i % 10 == 0 else "gold" if i % 4 == 0 else "base"] for i in range(1, 161)]},
        "bookings": {"columns": ["id", "flight_id", "passenger_id", "fare", "cabin"], "rows": [
            [i, ((i * 7) % 240) + 1, ((i * 11) % 160) + 1, 180 + (i * 23) % 600, "biz" if i % 5 == 0 else "econ"]
            for i in range(1, 361)
        ]},
    }
    tasks.extend(_gen_ondemand_domain(
        domain_idx=35, family="sql-od-airline-booking", prefix="air",
        entities=("airports", "aircraft", "flights", "passengers", "bookings"), schema=s35, tables=t35,
        specs=[
            {
                "slug": "diverted-bookings", "pair": "flt-status", "features": ["join", "group-by"],
                "query": "SELECT f.code, a.model, COUNT(b.id) AS pax_cnt, COALESCE(SUM(b.fare), 0) AS fare_sum FROM flights f JOIN aircraft a ON a.id = f.aircraft_id LEFT JOIN bookings b ON b.flight_id = f.id WHERE f.status = 'diverted' GROUP BY f.id, f.code, a.model ORDER BY f.id;",
                "batches": [
                    [{"operation": "db.index_lookup", "arguments": ["flights", "idx_flt_status", {"status": "diverted"}]}, {"operation": "db.table_stats", "arguments": ["bookings"]}],
                    [{"operation": "db.index_lookup", "arguments": ["aircraft", "PRIMARY", {"id": {"$from_prev_values": {"table": "flights", "column": "aircraft_id"}}}]}, {"operation": "db.index_lookup", "arguments": ["bookings", "idx_bk_flight", {"flight_id": {"$from_prev_values": {"table": "flights", "column": "id"}}}]}],
                ],
            },
            {
                "slug": "cancelled-bookings", "pair": "flt-status", "features": ["join", "group-by"],
                "query": "SELECT f.code, a.model, COUNT(b.id) AS pax_cnt, COALESCE(SUM(b.fare), 0) AS fare_sum FROM flights f JOIN aircraft a ON a.id = f.aircraft_id LEFT JOIN bookings b ON b.flight_id = f.id WHERE f.status = 'cancelled' GROUP BY f.id, f.code, a.model ORDER BY f.id;",
                "batches": [
                    [{"operation": "db.index_lookup", "arguments": ["flights", "idx_flt_status", {"status": "cancelled"}]}, {"operation": "db.table_stats", "arguments": ["bookings"]}],
                    [{"operation": "db.index_lookup", "arguments": ["aircraft", "PRIMARY", {"id": {"$from_prev_values": {"table": "flights", "column": "aircraft_id"}}}]}, {"operation": "db.index_lookup", "arguments": ["bookings", "idx_bk_flight", {"flight_id": {"$from_prev_values": {"table": "flights", "column": "id"}}}]}],
                ],
            },
            {
                "slug": "diverted-pax-detail", "pair": "pax-cabin", "features": ["join"],
                "query": "SELECT f.code, p.name, b.cabin, b.fare FROM flights f JOIN bookings b ON b.flight_id = f.id JOIN passengers p ON p.id = b.passenger_id WHERE f.status = 'diverted' ORDER BY b.id;",
                "batches": [
                    [{"operation": "db.index_lookup", "arguments": ["flights", "idx_flt_status", {"status": "diverted"}]}, {"operation": "db.table_stats", "arguments": ["passengers"]}],
                    [{"operation": "db.index_lookup", "arguments": ["bookings", "idx_bk_flight", {"flight_id": {"$from_prev_values": {"table": "flights", "column": "id"}}}]}],
                    [{"operation": "db.index_lookup", "arguments": ["passengers", "PRIMARY", {"id": {"$from_prev_values": {"table": "bookings", "column": "passenger_id"}}}]}],
                ],
            },
            {
                "slug": "diverted-biz-only", "pair": "pax-cabin", "features": ["join"],
                "query": "SELECT f.code, p.name, b.cabin, b.fare FROM flights f JOIN bookings b ON b.flight_id = f.id JOIN passengers p ON p.id = b.passenger_id WHERE f.status = 'diverted' AND b.cabin = 'biz' ORDER BY b.id;",
                "batches": [
                    [{"operation": "db.index_lookup", "arguments": ["flights", "idx_flt_status", {"status": "diverted"}]}, {"operation": "db.table_stats", "arguments": ["passengers"]}],
                    [{"operation": "db.index_lookup", "arguments": ["bookings", "idx_bk_flight", {"flight_id": {"$from_prev_values": {"table": "flights", "column": "id"}}}]}],
                    [{"operation": "db.index_lookup", "arguments": ["passengers", "PRIMARY", {"id": {"$from_prev_values": {"table": "bookings", "column": "passenger_id"}}}]}],
                ],
            },
            {
                "slug": "route-sfo-jfk", "pair": "route-pair", "features": ["join"],
                "query": "SELECT f.code, f.status, a.seats FROM flights f JOIN aircraft a ON a.id = f.aircraft_id WHERE f.origin = 'SFO' AND f.dest = 'JFK' ORDER BY f.id;",
                "batches": [
                    [{"operation": "db.index_lookup", "arguments": ["flights", "idx_flt_route", {"origin": "SFO", "dest": "JFK"}]}, {"operation": "db.scan_table", "arguments": ["aircraft", 0, 30]}],
                ],
            },
            {
                "slug": "route-jfk-mia", "pair": "route-pair", "features": ["join"],
                "query": "SELECT f.code, f.status, a.seats FROM flights f JOIN aircraft a ON a.id = f.aircraft_id WHERE f.origin = 'JFK' AND f.dest = 'MIA' ORDER BY f.id;",
                "batches": [
                    [{"operation": "db.index_lookup", "arguments": ["flights", "idx_flt_route", {"origin": "JFK", "dest": "MIA"}]}, {"operation": "db.scan_table", "arguments": ["aircraft", 0, 30]}],
                ],
            },
        ],
    ))

    # Domain 36: Hospital EHR DB
    s36 = (
        "CREATE TABLE departments (id INTEGER PRIMARY KEY, name TEXT NOT NULL);\n"
        "CREATE TABLE doctors (id INTEGER PRIMARY KEY, name TEXT NOT NULL, dept_id INTEGER NOT NULL, specialty TEXT NOT NULL);\n"
        "CREATE INDEX idx_doc_spec ON doctors(specialty);\n"
        "CREATE TABLE patients (id INTEGER PRIMARY KEY, name TEXT NOT NULL, risk TEXT NOT NULL);\n"
        "CREATE INDEX idx_pat_risk ON patients(risk);\n"
        "CREATE TABLE appointments (id INTEGER PRIMARY KEY, doctor_id INTEGER NOT NULL, patient_id INTEGER NOT NULL, urgency TEXT NOT NULL, fee INTEGER NOT NULL);\n"
        "CREATE INDEX idx_app_urg ON appointments(urgency);\n"
        "CREATE INDEX idx_app_pat ON appointments(patient_id);\n"
        "CREATE TABLE prescriptions (id INTEGER PRIMARY KEY, patient_id INTEGER NOT NULL, drug TEXT NOT NULL, mg INTEGER NOT NULL);\n"
        "CREATE INDEX idx_rx_pat ON prescriptions(patient_id);"
    )
    t36 = {
        "departments": {"columns": ["id", "name"], "rows": [[1, "Cardio"], [2, "Neuro"], [3, "Ortho"], [4, "Peds"], [5, "ER"]]},
        "doctors": {"columns": ["id", "name", "dept_id", "specialty"], "rows": [[i, f"Dr-{i:02d}", (i % 5) + 1, ["cardio", "neuro", "ortho", "peds", "er"][i % 5]] for i in range(1, 51)]},
        "patients": {"columns": ["id", "name", "risk"], "rows": [[i, f"Pat-{i:03d}", "critical" if i in (6, 44, 91, 138, 175) else ("elevated" if i in (12, 58, 103, 149) else "low")] for i in range(1, 181)]},
        "appointments": {"columns": ["id", "doctor_id", "patient_id", "urgency", "fee"], "rows": [
            [i, ((i * 3) % 50) + 1, ((i * 7) % 180) + 1, "stat" if i in (9, 67, 133, 212, 289) else ("urgent" if i in (18, 95, 174, 260) else "routine"), 100 + (i % 5) * 40]
            for i in range(1, 301)
        ]},
        "prescriptions": {"columns": ["id", "patient_id", "drug", "mg"], "rows": [[i, ((i * 5) % 180) + 1, ["MedA", "MedB", "MedC", "MedD"][i % 4], 25 * ((i % 4) + 1)] for i in range(1, 241)]},
    }
    tasks.extend(_gen_ondemand_domain(
        domain_idx=36, family="sql-od-hospital-ehr", prefix="ehr",
        entities=("departments", "doctors", "patients", "appointments", "prescriptions"), schema=s36, tables=t36,
        specs=[
            {
                "slug": "stat-appts", "pair": "urg-flip", "features": ["join"],
                "query": "SELECT a.id, d.name AS doc, p.name AS pat, a.fee FROM appointments a JOIN doctors d ON d.id = a.doctor_id JOIN patients p ON p.id = a.patient_id WHERE a.urgency = 'stat' ORDER BY a.id;",
                "batches": [
                    [{"operation": "db.index_lookup", "arguments": ["appointments", "idx_app_urg", {"urgency": "stat"}]}, {"operation": "db.table_stats", "arguments": ["doctors"]}, {"operation": "db.table_stats", "arguments": ["patients"]}],
                    [{"operation": "db.index_lookup", "arguments": ["doctors", "PRIMARY", {"id": {"$from_prev_values": {"table": "appointments", "column": "doctor_id"}}}]}, {"operation": "db.index_lookup", "arguments": ["patients", "PRIMARY", {"id": {"$from_prev_values": {"table": "appointments", "column": "patient_id"}}}]}],
                ],
            },
            {
                "slug": "urgent-appts", "pair": "urg-flip", "features": ["join"],
                "query": "SELECT a.id, d.name AS doc, p.name AS pat, a.fee FROM appointments a JOIN doctors d ON d.id = a.doctor_id JOIN patients p ON p.id = a.patient_id WHERE a.urgency = 'urgent' ORDER BY a.id;",
                "batches": [
                    [{"operation": "db.index_lookup", "arguments": ["appointments", "idx_app_urg", {"urgency": "urgent"}]}, {"operation": "db.table_stats", "arguments": ["doctors"]}, {"operation": "db.table_stats", "arguments": ["patients"]}],
                    [{"operation": "db.index_lookup", "arguments": ["doctors", "PRIMARY", {"id": {"$from_prev_values": {"table": "appointments", "column": "doctor_id"}}}]}, {"operation": "db.index_lookup", "arguments": ["patients", "PRIMARY", {"id": {"$from_prev_values": {"table": "appointments", "column": "patient_id"}}}]}],
                ],
            },
            {
                "slug": "critical-rx", "pair": "risk-rx", "features": ["left-join", "group-by"],
                "query": "SELECT p.name, COUNT(r.id) AS rx_cnt, COALESCE(SUM(r.mg), 0) AS total_mg FROM patients p LEFT JOIN prescriptions r ON r.patient_id = p.id WHERE p.risk = 'critical' GROUP BY p.id, p.name ORDER BY p.id;",
                "batches": [
                    [{"operation": "db.index_lookup", "arguments": ["patients", "idx_pat_risk", {"risk": "critical"}]}, {"operation": "db.table_stats", "arguments": ["prescriptions"]}],
                    [{"operation": "db.index_lookup", "arguments": ["prescriptions", "idx_rx_pat", {"patient_id": {"$from_prev_values": {"table": "patients", "column": "id"}}}]}],
                ],
            },
            {
                "slug": "elevated-rx", "pair": "risk-rx", "features": ["left-join", "group-by"],
                "query": "SELECT p.name, COUNT(r.id) AS rx_cnt, COALESCE(SUM(r.mg), 0) AS total_mg FROM patients p LEFT JOIN prescriptions r ON r.patient_id = p.id WHERE p.risk = 'elevated' GROUP BY p.id, p.name ORDER BY p.id;",
                "batches": [
                    [{"operation": "db.index_lookup", "arguments": ["patients", "idx_pat_risk", {"risk": "elevated"}]}, {"operation": "db.table_stats", "arguments": ["prescriptions"]}],
                    [{"operation": "db.index_lookup", "arguments": ["prescriptions", "idx_rx_pat", {"patient_id": {"$from_prev_values": {"table": "patients", "column": "id"}}}]}],
                ],
            },
            {
                "slug": "critical-appts-rx", "pair": "crit-multi", "features": ["left-join", "group-by"],
                "query": "SELECT p.name, COUNT(DISTINCT a.id) AS appts, COUNT(DISTINCT r.id) AS rxs FROM patients p LEFT JOIN appointments a ON a.patient_id = p.id LEFT JOIN prescriptions r ON r.patient_id = p.id WHERE p.risk = 'critical' GROUP BY p.id, p.name ORDER BY p.id;",
                "batches": [
                    [{"operation": "db.index_lookup", "arguments": ["patients", "idx_pat_risk", {"risk": "critical"}]}, {"operation": "db.table_stats", "arguments": ["appointments"]}, {"operation": "db.table_stats", "arguments": ["prescriptions"]}],
                    [{"operation": "db.index_lookup", "arguments": ["appointments", "idx_app_pat", {"patient_id": {"$from_prev_values": {"table": "patients", "column": "id"}}}]}, {"operation": "db.index_lookup", "arguments": ["prescriptions", "idx_rx_pat", {"patient_id": {"$from_prev_values": {"table": "patients", "column": "id"}}}]}],
                ],
            },
            {
                "slug": "elevated-appts-rx", "pair": "crit-multi", "features": ["left-join", "group-by"],
                "query": "SELECT p.name, COUNT(DISTINCT a.id) AS appts, COUNT(DISTINCT r.id) AS rxs FROM patients p LEFT JOIN appointments a ON a.patient_id = p.id LEFT JOIN prescriptions r ON r.patient_id = p.id WHERE p.risk = 'elevated' GROUP BY p.id, p.name ORDER BY p.id;",
                "batches": [
                    [{"operation": "db.index_lookup", "arguments": ["patients", "idx_pat_risk", {"risk": "elevated"}]}, {"operation": "db.table_stats", "arguments": ["appointments"]}, {"operation": "db.table_stats", "arguments": ["prescriptions"]}],
                    [{"operation": "db.index_lookup", "arguments": ["appointments", "idx_app_pat", {"patient_id": {"$from_prev_values": {"table": "patients", "column": "id"}}}]}, {"operation": "db.index_lookup", "arguments": ["prescriptions", "idx_rx_pat", {"patient_id": {"$from_prev_values": {"table": "patients", "column": "id"}}}]}],
                ],
            },
        ],
    ))

    # Domain 37: Warehouse WMS DB
    s37 = (
        "CREATE TABLE warehouses (id INTEGER PRIMARY KEY, code TEXT NOT NULL, zone TEXT NOT NULL);\n"
        "CREATE TABLE suppliers (id INTEGER PRIMARY KEY, name TEXT NOT NULL, lead_days INTEGER NOT NULL);\n"
        "CREATE TABLE skus (id INTEGER PRIMARY KEY, code TEXT NOT NULL, supplier_id INTEGER NOT NULL, class TEXT NOT NULL);\n"
        "CREATE INDEX idx_sku_class ON skus(class);\n"
        "CREATE TABLE bins (id INTEGER PRIMARY KEY, wh_id INTEGER NOT NULL, sku_id INTEGER NOT NULL, qty INTEGER NOT NULL);\n"
        "CREATE INDEX idx_bin_sku ON bins(sku_id);\n"
        "CREATE TABLE moves (id INTEGER PRIMARY KEY, sku_id INTEGER NOT NULL, wh_id INTEGER NOT NULL, kind TEXT NOT NULL, qty INTEGER NOT NULL);\n"
        "CREATE INDEX idx_mv_kind ON moves(kind);\n"
        "CREATE INDEX idx_mv_sku ON moves(sku_id);"
    )
    t37 = {
        "warehouses": {"columns": ["id", "code", "zone"], "rows": [[i, f"WH-{i}", ["W", "C", "E"][i % 3]] for i in range(1, 11)]},
        "suppliers": {"columns": ["id", "name", "lead_days"], "rows": [[i, f"Sup-{i:02d}", (i % 7) + 2] for i in range(1, 41)]},
        "skus": {"columns": ["id", "code", "supplier_id", "class"], "rows": [[i, f"SKU-{i:03d}", (i % 40) + 1, "hazmat" if i in (4, 29, 63, 97) else ("cold" if i in (11, 45, 82, 115) else "dry")] for i in range(1, 121)]},
        "bins": {"columns": ["id", "wh_id", "sku_id", "qty"], "rows": [[i, (i % 10) + 1, ((i * 7) % 120) + 1, 10 + (i % 40)] for i in range(1, 261)]},
        "moves": {"columns": ["id", "sku_id", "wh_id", "kind", "qty"], "rows": [
            [i, ((i * 11) % 120) + 1, (i % 10) + 1, "recall" if i in (13, 87, 165, 244, 309) else ("shrink" if i in (21, 99, 188, 275) else "pick"), (i % 9) + 1]
            for i in range(1, 341)
        ]},
    }
    tasks.extend(_gen_ondemand_domain(
        domain_idx=37, family="sql-od-warehouse-wms", prefix="wms",
        entities=("warehouses", "suppliers", "skus", "bins", "moves"), schema=s37, tables=t37,
        specs=[
            {
                "slug": "recall-moves", "pair": "mv-kind", "features": ["join"],
                "query": "SELECT m.id, s.code AS sku, w.code AS wh, sup.name AS supplier, m.qty FROM moves m JOIN skus s ON s.id = m.sku_id JOIN warehouses w ON w.id = m.wh_id JOIN suppliers sup ON sup.id = s.supplier_id WHERE m.kind = 'recall' ORDER BY m.id;",
                "batches": [
                    [{"operation": "db.index_lookup", "arguments": ["moves", "idx_mv_kind", {"kind": "recall"}]}, {"operation": "db.scan_table", "arguments": ["warehouses", 0, 20]}],
                    [{"operation": "db.index_lookup", "arguments": ["skus", "PRIMARY", {"id": {"$from_prev_values": {"table": "moves", "column": "sku_id"}}}]}],
                    [{"operation": "db.index_lookup", "arguments": ["suppliers", "PRIMARY", {"id": {"$from_prev_values": {"table": "skus", "column": "supplier_id"}}}]}],
                ],
            },
            {
                "slug": "shrink-moves", "pair": "mv-kind", "features": ["join"],
                "query": "SELECT m.id, s.code AS sku, w.code AS wh, sup.name AS supplier, m.qty FROM moves m JOIN skus s ON s.id = m.sku_id JOIN warehouses w ON w.id = m.wh_id JOIN suppliers sup ON sup.id = s.supplier_id WHERE m.kind = 'shrink' ORDER BY m.id;",
                "batches": [
                    [{"operation": "db.index_lookup", "arguments": ["moves", "idx_mv_kind", {"kind": "shrink"}]}, {"operation": "db.scan_table", "arguments": ["warehouses", 0, 20]}],
                    [{"operation": "db.index_lookup", "arguments": ["skus", "PRIMARY", {"id": {"$from_prev_values": {"table": "moves", "column": "sku_id"}}}]}],
                    [{"operation": "db.index_lookup", "arguments": ["suppliers", "PRIMARY", {"id": {"$from_prev_values": {"table": "skus", "column": "supplier_id"}}}]}],
                ],
            },
            {
                "slug": "hazmat-stock", "pair": "sku-cls", "features": ["left-join", "group-by"],
                "query": "SELECT s.code, sup.lead_days, COALESCE(SUM(b.qty), 0) AS total_qty FROM skus s JOIN suppliers sup ON sup.id = s.supplier_id LEFT JOIN bins b ON b.sku_id = s.id WHERE s.class = 'hazmat' GROUP BY s.id, s.code, sup.lead_days ORDER BY s.id;",
                "batches": [
                    [{"operation": "db.index_lookup", "arguments": ["skus", "idx_sku_class", {"class": "hazmat"}]}, {"operation": "db.table_stats", "arguments": ["bins"]}],
                    [{"operation": "db.index_lookup", "arguments": ["suppliers", "PRIMARY", {"id": {"$from_prev_values": {"table": "skus", "column": "supplier_id"}}}]}, {"operation": "db.index_lookup", "arguments": ["bins", "idx_bin_sku", {"sku_id": {"$from_prev_values": {"table": "skus", "column": "id"}}}]}],
                ],
            },
            {
                "slug": "cold-stock", "pair": "sku-cls", "features": ["left-join", "group-by"],
                "query": "SELECT s.code, sup.lead_days, COALESCE(SUM(b.qty), 0) AS total_qty FROM skus s JOIN suppliers sup ON sup.id = s.supplier_id LEFT JOIN bins b ON b.sku_id = s.id WHERE s.class = 'cold' GROUP BY s.id, s.code, sup.lead_days ORDER BY s.id;",
                "batches": [
                    [{"operation": "db.index_lookup", "arguments": ["skus", "idx_sku_class", {"class": "cold"}]}, {"operation": "db.table_stats", "arguments": ["bins"]}],
                    [{"operation": "db.index_lookup", "arguments": ["suppliers", "PRIMARY", {"id": {"$from_prev_values": {"table": "skus", "column": "supplier_id"}}}]}, {"operation": "db.index_lookup", "arguments": ["bins", "idx_bin_sku", {"sku_id": {"$from_prev_values": {"table": "skus", "column": "id"}}}]}],
                ],
            },
            {
                "slug": "hazmat-moves-sum", "pair": "cls-mv", "features": ["left-join", "group-by"],
                "query": "SELECT s.code, COUNT(m.id) AS mv_cnt, COALESCE(SUM(m.qty), 0) AS mv_qty FROM skus s LEFT JOIN moves m ON m.sku_id = s.id WHERE s.class = 'hazmat' GROUP BY s.id, s.code ORDER BY s.id;",
                "batches": [
                    [{"operation": "db.index_lookup", "arguments": ["skus", "idx_sku_class", {"class": "hazmat"}]}, {"operation": "db.table_stats", "arguments": ["moves"]}],
                    [{"operation": "db.index_lookup", "arguments": ["moves", "idx_mv_sku", {"sku_id": {"$from_prev_values": {"table": "skus", "column": "id"}}}]}],
                ],
            },
            {
                "slug": "cold-moves-sum", "pair": "cls-mv", "features": ["left-join", "group-by"],
                "query": "SELECT s.code, COUNT(m.id) AS mv_cnt, COALESCE(SUM(m.qty), 0) AS mv_qty FROM skus s LEFT JOIN moves m ON m.sku_id = s.id WHERE s.class = 'cold' GROUP BY s.id, s.code ORDER BY s.id;",
                "batches": [
                    [{"operation": "db.index_lookup", "arguments": ["skus", "idx_sku_class", {"class": "cold"}]}, {"operation": "db.table_stats", "arguments": ["moves"]}],
                    [{"operation": "db.index_lookup", "arguments": ["moves", "idx_mv_sku", {"sku_id": {"$from_prev_values": {"table": "skus", "column": "id"}}}]}],
                ],
            },
        ],
    ))

    # Domain 38: University SIS DB
    s38 = (
        "CREATE TABLE depts (id INTEGER PRIMARY KEY, code TEXT NOT NULL);\n"
        "CREATE TABLE instructors (id INTEGER PRIMARY KEY, name TEXT NOT NULL, dept_id INTEGER NOT NULL);\n"
        "CREATE TABLE courses (id INTEGER PRIMARY KEY, code TEXT NOT NULL, dept_id INTEGER NOT NULL, instructor_id INTEGER NOT NULL, level INTEGER NOT NULL);\n"
        "CREATE INDEX idx_crs_lvl ON courses(level);\n"
        "CREATE TABLE students (id INTEGER PRIMARY KEY, name TEXT NOT NULL, cohort TEXT NOT NULL);\n"
        "CREATE INDEX idx_stu_cohort ON students(cohort);\n"
        "CREATE TABLE enrollments (id INTEGER PRIMARY KEY, student_id INTEGER NOT NULL, course_id INTEGER NOT NULL, status TEXT NOT NULL, score INTEGER NOT NULL);\n"
        "CREATE INDEX idx_enr_status ON enrollments(status);\n"
        "CREATE INDEX idx_enr_crs ON enrollments(course_id);\n"
        "CREATE INDEX idx_enr_stu ON enrollments(student_id);"
    )
    t38 = {
        "depts": {"columns": ["id", "code"], "rows": [[1, "CS"], [2, "EE"], [3, "MATH"], [4, "PHYS"], [5, "BIO"], [6, "ECON"]]},
        "instructors": {"columns": ["id", "name", "dept_id"], "rows": [[i, f"Prof-{i:02d}", (i % 6) + 1] for i in range(1, 51)]},
        "courses": {"columns": ["id", "code", "dept_id", "instructor_id", "level"], "rows": [
            [i, f"C{i:03d}", (i % 6) + 1, (i % 50) + 1, 500 if i in (5, 27, 54, 83) else (400 if i in (12, 39, 68, 91) else 200)]
            for i in range(1, 101)
        ]},
        "students": {"columns": ["id", "name", "cohort"], "rows": [
            [i, f"Stu-{i:03d}", "honors" if i in (8, 41, 95, 144, 190) else ("exchange" if i in (14, 62, 118, 171) else "regular")]
            for i in range(1, 201)
        ]},
        "enrollments": {"columns": ["id", "student_id", "course_id", "status", "score"], "rows": [
            [i, ((i * 7) % 200) + 1, ((i * 13) % 100) + 1,
             "audit" if i in (10, 77, 155, 241, 330) else ("incomplete" if i in (22, 108, 204, 312) else "graded"),
             60 + (i * 11) % 41]
            for i in range(1, 381)
        ]},
    }
    tasks.extend(_gen_ondemand_domain(
        domain_idx=38, family="sql-od-university-sis", prefix="uni",
        entities=("depts", "instructors", "courses", "students", "enrollments"), schema=s38, tables=t38,
        specs=[
            {
                "slug": "audit-enr", "pair": "enr-st", "features": ["join"],
                "query": "SELECT e.id, s.name, c.code, e.score FROM enrollments e JOIN students s ON s.id = e.student_id JOIN courses c ON c.id = e.course_id WHERE e.status = 'audit' ORDER BY e.id;",
                "batches": [
                    [{"operation": "db.index_lookup", "arguments": ["enrollments", "idx_enr_status", {"status": "audit"}]}, {"operation": "db.table_stats", "arguments": ["students"]}, {"operation": "db.table_stats", "arguments": ["courses"]}],
                    [{"operation": "db.index_lookup", "arguments": ["students", "PRIMARY", {"id": {"$from_prev_values": {"table": "enrollments", "column": "student_id"}}}]}, {"operation": "db.index_lookup", "arguments": ["courses", "PRIMARY", {"id": {"$from_prev_values": {"table": "enrollments", "column": "course_id"}}}]}],
                ],
            },
            {
                "slug": "incomplete-enr", "pair": "enr-st", "features": ["join"],
                "query": "SELECT e.id, s.name, c.code, e.score FROM enrollments e JOIN students s ON s.id = e.student_id JOIN courses c ON c.id = e.course_id WHERE e.status = 'incomplete' ORDER BY e.id;",
                "batches": [
                    [{"operation": "db.index_lookup", "arguments": ["enrollments", "idx_enr_status", {"status": "incomplete"}]}, {"operation": "db.table_stats", "arguments": ["students"]}, {"operation": "db.table_stats", "arguments": ["courses"]}],
                    [{"operation": "db.index_lookup", "arguments": ["students", "PRIMARY", {"id": {"$from_prev_values": {"table": "enrollments", "column": "student_id"}}}]}, {"operation": "db.index_lookup", "arguments": ["courses", "PRIMARY", {"id": {"$from_prev_values": {"table": "enrollments", "column": "course_id"}}}]}],
                ],
            },
            {
                "slug": "level500-avg", "pair": "crs-lvl", "features": ["join", "group-by"],
                "query": "SELECT c.code, ins.name AS prof, COUNT(e.id) AS enr_cnt, ROUND(AVG(e.score), 1) AS avg_sc FROM courses c JOIN instructors ins ON ins.id = c.instructor_id LEFT JOIN enrollments e ON e.course_id = c.id WHERE c.level = 500 GROUP BY c.id, c.code, ins.name ORDER BY c.id;",
                "batches": [
                    [{"operation": "db.index_lookup", "arguments": ["courses", "idx_crs_lvl", {"level": 500}]}, {"operation": "db.table_stats", "arguments": ["enrollments"]}],
                    [{"operation": "db.index_lookup", "arguments": ["instructors", "PRIMARY", {"id": {"$from_prev_values": {"table": "courses", "column": "instructor_id"}}}]}, {"operation": "db.index_lookup", "arguments": ["enrollments", "idx_enr_crs", {"course_id": {"$from_prev_values": {"table": "courses", "column": "id"}}}]}],
                ],
            },
            {
                "slug": "level400-avg", "pair": "crs-lvl", "features": ["join", "group-by"],
                "query": "SELECT c.code, ins.name AS prof, COUNT(e.id) AS enr_cnt, ROUND(AVG(e.score), 1) AS avg_sc FROM courses c JOIN instructors ins ON ins.id = c.instructor_id LEFT JOIN enrollments e ON e.course_id = c.id WHERE c.level = 400 GROUP BY c.id, c.code, ins.name ORDER BY c.id;",
                "batches": [
                    [{"operation": "db.index_lookup", "arguments": ["courses", "idx_crs_lvl", {"level": 400}]}, {"operation": "db.table_stats", "arguments": ["enrollments"]}],
                    [{"operation": "db.index_lookup", "arguments": ["instructors", "PRIMARY", {"id": {"$from_prev_values": {"table": "courses", "column": "instructor_id"}}}]}, {"operation": "db.index_lookup", "arguments": ["enrollments", "idx_enr_crs", {"course_id": {"$from_prev_values": {"table": "courses", "column": "id"}}}]}],
                ],
            },
            {
                "slug": "honors-scores", "pair": "cohort", "features": ["left-join", "group-by"],
                "query": "SELECT s.name, COUNT(e.id) AS courses, COALESCE(MAX(e.score), 0) AS best_sc FROM students s LEFT JOIN enrollments e ON e.student_id = s.id WHERE s.cohort = 'honors' GROUP BY s.id, s.name ORDER BY s.id;",
                "batches": [
                    [{"operation": "db.index_lookup", "arguments": ["students", "idx_stu_cohort", {"cohort": "honors"}]}, {"operation": "db.table_stats", "arguments": ["enrollments"]}],
                    [{"operation": "db.index_lookup", "arguments": ["enrollments", "idx_enr_stu", {"student_id": {"$from_prev_values": {"table": "students", "column": "id"}}}]}],
                ],
            },
            {
                "slug": "exchange-scores", "pair": "cohort", "features": ["left-join", "group-by"],
                "query": "SELECT s.name, COUNT(e.id) AS courses, COALESCE(MAX(e.score), 0) AS best_sc FROM students s LEFT JOIN enrollments e ON e.student_id = s.id WHERE s.cohort = 'exchange' GROUP BY s.id, s.name ORDER BY s.id;",
                "batches": [
                    [{"operation": "db.index_lookup", "arguments": ["students", "idx_stu_cohort", {"cohort": "exchange"}]}, {"operation": "db.table_stats", "arguments": ["enrollments"]}],
                    [{"operation": "db.index_lookup", "arguments": ["enrollments", "idx_enr_stu", {"student_id": {"$from_prev_values": {"table": "students", "column": "id"}}}]}],
                ],
            },
        ],
    ))

    # Domain 39: Bug Tracker & CI DB
    s39 = (
        "CREATE TABLE repos (id INTEGER PRIMARY KEY, name TEXT NOT NULL, lang TEXT NOT NULL);\n"
        "CREATE TABLE devs (id INTEGER PRIMARY KEY, handle TEXT NOT NULL, team TEXT NOT NULL);\n"
        "CREATE TABLE milestones (id INTEGER PRIMARY KEY, repo_id INTEGER NOT NULL, title TEXT NOT NULL);\n"
        "CREATE TABLE issues (id INTEGER PRIMARY KEY, repo_id INTEGER NOT NULL, dev_id INTEGER NOT NULL, milestone_id INTEGER NOT NULL, severity TEXT NOT NULL, points INTEGER NOT NULL);\n"
        "CREATE INDEX idx_iss_sev ON issues(severity);\n"
        "CREATE INDEX idx_iss_repo ON issues(repo_id);\n"
        "CREATE TABLE ci_runs (id INTEGER PRIMARY KEY, repo_id INTEGER NOT NULL, status TEXT NOT NULL, dur_sec INTEGER NOT NULL);\n"
        "CREATE INDEX idx_ci_status ON ci_runs(status);\n"
        "CREATE INDEX idx_ci_repo ON ci_runs(repo_id);"
    )
    t39 = {
        "repos": {"columns": ["id", "name", "lang"], "rows": [[i, f"repo-{i:02d}", ["py", "ts", "rust", "go"][i % 4]] for i in range(1, 26)]},
        "devs": {"columns": ["id", "handle", "team"], "rows": [[i, f"dev{i:02d}", ["core", "infra", "ml", "ui"][i % 4]] for i in range(1, 61)]},
        "milestones": {"columns": ["id", "repo_id", "title"], "rows": [[i, (i % 25) + 1, f"v{(i % 5) + 1}.{i % 10}"] for i in range(1, 51)]},
        "issues": {"columns": ["id", "repo_id", "dev_id", "milestone_id", "severity", "points"], "rows": [
            [i, (i % 25) + 1, ((i * 3) % 60) + 1, (i % 50) + 1,
             "sev0" if i in (7, 68, 141, 222, 295) else ("sev1" if i in (19, 94, 178, 260) else "sev3"), (i % 8) + 1]
            for i in range(1, 321)
        ]},
        "ci_runs": {"columns": ["id", "repo_id", "status", "dur_sec"], "rows": [
            [i, (i % 25) + 1, "timeout" if i in (11, 88, 177, 250, 319) else ("flaky" if i in (25, 110, 205, 290) else "pass"), 30 + (i * 13) % 400]
            for i in range(1, 341)
        ]},
    }
    tasks.extend(_gen_ondemand_domain(
        domain_idx=39, family="sql-od-bugtracker-ci", prefix="ci",
        entities=("repos", "devs", "milestones", "issues", "ci_runs"), schema=s39, tables=t39,
        specs=[
            {
                "slug": "sev0-issues", "pair": "sev-flip", "features": ["join"],
                "query": "SELECT i.id, r.name AS repo, d.handle, m.title, i.points FROM issues i JOIN repos r ON r.id = i.repo_id JOIN devs d ON d.id = i.dev_id JOIN milestones m ON m.id = i.milestone_id WHERE i.severity = 'sev0' ORDER BY i.id;",
                "batches": [
                    [{"operation": "db.index_lookup", "arguments": ["issues", "idx_iss_sev", {"severity": "sev0"}]}, {"operation": "db.scan_table", "arguments": ["repos", 0, 30]}],
                    [{"operation": "db.index_lookup", "arguments": ["devs", "PRIMARY", {"id": {"$from_prev_values": {"table": "issues", "column": "dev_id"}}}]}, {"operation": "db.index_lookup", "arguments": ["milestones", "PRIMARY", {"id": {"$from_prev_values": {"table": "issues", "column": "milestone_id"}}}]}],
                ],
            },
            {
                "slug": "sev1-issues", "pair": "sev-flip", "features": ["join"],
                "query": "SELECT i.id, r.name AS repo, d.handle, m.title, i.points FROM issues i JOIN repos r ON r.id = i.repo_id JOIN devs d ON d.id = i.dev_id JOIN milestones m ON m.id = i.milestone_id WHERE i.severity = 'sev1' ORDER BY i.id;",
                "batches": [
                    [{"operation": "db.index_lookup", "arguments": ["issues", "idx_iss_sev", {"severity": "sev1"}]}, {"operation": "db.scan_table", "arguments": ["repos", 0, 30]}],
                    [{"operation": "db.index_lookup", "arguments": ["devs", "PRIMARY", {"id": {"$from_prev_values": {"table": "issues", "column": "dev_id"}}}]}, {"operation": "db.index_lookup", "arguments": ["milestones", "PRIMARY", {"id": {"$from_prev_values": {"table": "issues", "column": "milestone_id"}}}]}],
                ],
            },
            {
                "slug": "timeout-runs", "pair": "ci-st", "features": ["join"],
                "query": "SELECT c.id, r.name, r.lang, c.dur_sec FROM ci_runs c JOIN repos r ON r.id = c.repo_id WHERE c.status = 'timeout' ORDER BY c.id;",
                "batches": [
                    [{"operation": "db.index_lookup", "arguments": ["ci_runs", "idx_ci_status", {"status": "timeout"}]}, {"operation": "db.scan_table", "arguments": ["repos", 0, 30]}],
                ],
            },
            {
                "slug": "flaky-runs", "pair": "ci-st", "features": ["join"],
                "query": "SELECT c.id, r.name, r.lang, c.dur_sec FROM ci_runs c JOIN repos r ON r.id = c.repo_id WHERE c.status = 'flaky' ORDER BY c.id;",
                "batches": [
                    [{"operation": "db.index_lookup", "arguments": ["ci_runs", "idx_ci_status", {"status": "flaky"}]}, {"operation": "db.scan_table", "arguments": ["repos", 0, 30]}],
                ],
            },
            {
                "slug": "sev0-team-points", "pair": "sev-agg", "features": ["join", "group-by"],
                "query": "SELECT d.team, COUNT(i.id) AS cnt, SUM(i.points) AS pts FROM issues i JOIN devs d ON d.id = i.dev_id WHERE i.severity = 'sev0' GROUP BY d.team ORDER BY d.team;",
                "batches": [
                    [{"operation": "db.index_lookup", "arguments": ["issues", "idx_iss_sev", {"severity": "sev0"}]}, {"operation": "db.table_stats", "arguments": ["devs"]}],
                    [{"operation": "db.index_lookup", "arguments": ["devs", "PRIMARY", {"id": {"$from_prev_values": {"table": "issues", "column": "dev_id"}}}]}],
                ],
            },
            {
                "slug": "sev1-team-points", "pair": "sev-agg", "features": ["join", "group-by"],
                "query": "SELECT d.team, COUNT(i.id) AS cnt, SUM(i.points) AS pts FROM issues i JOIN devs d ON d.id = i.dev_id WHERE i.severity = 'sev1' GROUP BY d.team ORDER BY d.team;",
                "batches": [
                    [{"operation": "db.index_lookup", "arguments": ["issues", "idx_iss_sev", {"severity": "sev1"}]}, {"operation": "db.table_stats", "arguments": ["devs"]}],
                    [{"operation": "db.index_lookup", "arguments": ["devs", "PRIMARY", {"id": {"$from_prev_values": {"table": "issues", "column": "dev_id"}}}]}],
                ],
            },
        ],
    ))

    # Domain 40: IoT Energy Grid DB
    s40 = (
        "CREATE TABLE sites (id INTEGER PRIMARY KEY, name TEXT NOT NULL, grid TEXT NOT NULL);\n"
        "CREATE TABLE devices (id INTEGER PRIMARY KEY, site_id INTEGER NOT NULL, serial TEXT NOT NULL, fw TEXT NOT NULL);\n"
        "CREATE INDEX idx_dev_fw ON devices(fw);\n"
        "CREATE TABLE sensors (id INTEGER PRIMARY KEY, device_id INTEGER NOT NULL, kind TEXT NOT NULL);\n"
        "CREATE INDEX idx_sen_dev ON sensors(device_id);\n"
        "CREATE TABLE alerts (id INTEGER PRIMARY KEY, device_id INTEGER NOT NULL, level TEXT NOT NULL, code TEXT NOT NULL);\n"
        "CREATE INDEX idx_alt_lvl ON alerts(level);\n"
        "CREATE INDEX idx_alt_dev ON alerts(device_id);\n"
        "CREATE TABLE maint (id INTEGER PRIMARY KEY, device_id INTEGER NOT NULL, hours INTEGER NOT NULL);\n"
        "CREATE INDEX idx_mnt_dev ON maint(device_id);"
    )
    t40 = {
        "sites": {"columns": ["id", "name", "grid"], "rows": [[i, f"Site-{i:02d}", ["NW", "SW", "NE", "SE"][i % 4]] for i in range(1, 21)]},
        "devices": {"columns": ["id", "site_id", "serial", "fw"], "rows": [
            [i, (i % 20) + 1, f"DEV-{i:03d}", "v1.0-rc" if i in (5, 34, 71, 108) else ("v1.1-beta" if i in (14, 52, 89) else "v2.0")]
            for i in range(1, 121)
        ]},
        "sensors": {"columns": ["id", "device_id", "kind"], "rows": [[i, (i % 120) + 1, ["volt", "amp", "temp"][i % 3]] for i in range(1, 181)]},
        "alerts": {"columns": ["id", "device_id", "level", "code"], "rows": [
            [i, ((i * 7) % 120) + 1, "crit" if i in (8, 72, 149, 231, 299) else ("warn" if i in (17, 93, 184, 265) else "info"), f"E{(i % 9) + 1}"]
            for i in range(1, 311)
        ]},
        "maint": {"columns": ["id", "device_id", "hours"], "rows": [[i, ((i * 5) % 120) + 1, (i % 6) + 1] for i in range(1, 201)]},
    }
    tasks.extend(_gen_ondemand_domain(
        domain_idx=40, family="sql-od-iot-grid", prefix="iot",
        entities=("sites", "devices", "sensors", "alerts", "maint"), schema=s40, tables=t40,
        specs=[
            {
                "slug": "crit-alerts", "pair": "lvl-flip", "features": ["join"],
                "query": "SELECT a.id, d.serial, s.name AS site, a.code FROM alerts a JOIN devices d ON d.id = a.device_id JOIN sites s ON s.id = d.site_id WHERE a.level = 'crit' ORDER BY a.id;",
                "batches": [
                    [{"operation": "db.index_lookup", "arguments": ["alerts", "idx_alt_lvl", {"level": "crit"}]}, {"operation": "db.scan_table", "arguments": ["sites", 0, 30]}],
                    [{"operation": "db.index_lookup", "arguments": ["devices", "PRIMARY", {"id": {"$from_prev_values": {"table": "alerts", "column": "device_id"}}}]}],
                ],
            },
            {
                "slug": "warn-alerts", "pair": "lvl-flip", "features": ["join"],
                "query": "SELECT a.id, d.serial, s.name AS site, a.code FROM alerts a JOIN devices d ON d.id = a.device_id JOIN sites s ON s.id = d.site_id WHERE a.level = 'warn' ORDER BY a.id;",
                "batches": [
                    [{"operation": "db.index_lookup", "arguments": ["alerts", "idx_alt_lvl", {"level": "warn"}]}, {"operation": "db.scan_table", "arguments": ["sites", 0, 30]}],
                    [{"operation": "db.index_lookup", "arguments": ["devices", "PRIMARY", {"id": {"$from_prev_values": {"table": "alerts", "column": "device_id"}}}]}],
                ],
            },
            {
                "slug": "rc-fw-maint", "pair": "fw-flip", "features": ["left-join", "group-by"],
                "query": "SELECT d.serial, COUNT(s.id) AS sensor_cnt, COALESCE(SUM(m.hours), 0) AS maint_hrs FROM devices d LEFT JOIN sensors s ON s.device_id = d.id LEFT JOIN maint m ON m.device_id = d.id WHERE d.fw = 'v1.0-rc' GROUP BY d.id, d.serial ORDER BY d.id;",
                "batches": [
                    [{"operation": "db.index_lookup", "arguments": ["devices", "idx_dev_fw", {"fw": "v1.0-rc"}]}, {"operation": "db.table_stats", "arguments": ["sensors"]}, {"operation": "db.table_stats", "arguments": ["maint"]}],
                    [{"operation": "db.index_lookup", "arguments": ["sensors", "idx_sen_dev", {"device_id": {"$from_prev_values": {"table": "devices", "column": "id"}}}]}, {"operation": "db.index_lookup", "arguments": ["maint", "idx_mnt_dev", {"device_id": {"$from_prev_values": {"table": "devices", "column": "id"}}}]}],
                ],
            },
            {
                "slug": "beta-fw-maint", "pair": "fw-flip", "features": ["left-join", "group-by"],
                "query": "SELECT d.serial, COUNT(s.id) AS sensor_cnt, COALESCE(SUM(m.hours), 0) AS maint_hrs FROM devices d LEFT JOIN sensors s ON s.device_id = d.id LEFT JOIN maint m ON m.device_id = d.id WHERE d.fw = 'v1.1-beta' GROUP BY d.id, d.serial ORDER BY d.id;",
                "batches": [
                    [{"operation": "db.index_lookup", "arguments": ["devices", "idx_dev_fw", {"fw": "v1.1-beta"}]}, {"operation": "db.table_stats", "arguments": ["sensors"]}, {"operation": "db.table_stats", "arguments": ["maint"]}],
                    [{"operation": "db.index_lookup", "arguments": ["sensors", "idx_sen_dev", {"device_id": {"$from_prev_values": {"table": "devices", "column": "id"}}}]}, {"operation": "db.index_lookup", "arguments": ["maint", "idx_mnt_dev", {"device_id": {"$from_prev_values": {"table": "devices", "column": "id"}}}]}],
                ],
            },
            {
                "slug": "rc-fw-alerts", "pair": "fw-alt", "features": ["left-join", "group-by"],
                "query": "SELECT d.serial, COUNT(a.id) AS alert_cnt FROM devices d LEFT JOIN alerts a ON a.device_id = d.id WHERE d.fw = 'v1.0-rc' GROUP BY d.id, d.serial ORDER BY d.id;",
                "batches": [
                    [{"operation": "db.index_lookup", "arguments": ["devices", "idx_dev_fw", {"fw": "v1.0-rc"}]}, {"operation": "db.table_stats", "arguments": ["alerts"]}],
                    [{"operation": "db.index_lookup", "arguments": ["alerts", "idx_alt_dev", {"device_id": {"$from_prev_values": {"table": "devices", "column": "id"}}}]}],
                ],
            },
            {
                "slug": "beta-fw-alerts", "pair": "fw-alt", "features": ["left-join", "group-by"],
                "query": "SELECT d.serial, COUNT(a.id) AS alert_cnt FROM devices d LEFT JOIN alerts a ON a.device_id = d.id WHERE d.fw = 'v1.1-beta' GROUP BY d.id, d.serial ORDER BY d.id;",
                "batches": [
                    [{"operation": "db.index_lookup", "arguments": ["devices", "idx_dev_fw", {"fw": "v1.1-beta"}]}, {"operation": "db.table_stats", "arguments": ["alerts"]}],
                    [{"operation": "db.index_lookup", "arguments": ["alerts", "idx_alt_dev", {"device_id": {"$from_prev_values": {"table": "devices", "column": "id"}}}]}],
                ],
            },
        ],
    ))

    # Domain 41: FinTech Card Network DB
    s41 = (
        "CREATE TABLE merchants (id INTEGER PRIMARY KEY, name TEXT NOT NULL, mcc TEXT NOT NULL);\n"
        "CREATE TABLE accounts (id INTEGER PRIMARY KEY, holder TEXT NOT NULL, segment TEXT NOT NULL);\n"
        "CREATE TABLE cards (id INTEGER PRIMARY KEY, account_id INTEGER NOT NULL, network TEXT NOT NULL, status TEXT NOT NULL);\n"
        "CREATE INDEX idx_card_st ON cards(status);\n"
        "CREATE TABLE txns (id INTEGER PRIMARY KEY, card_id INTEGER NOT NULL, merchant_id INTEGER NOT NULL, cents INTEGER NOT NULL, flag TEXT NOT NULL);\n"
        "CREATE INDEX idx_txn_flag ON txns(flag);\n"
        "CREATE INDEX idx_txn_card ON txns(card_id);\n"
        "CREATE TABLE disputes (id INTEGER PRIMARY KEY, txn_id INTEGER NOT NULL, reason TEXT NOT NULL, open INTEGER NOT NULL);\n"
        "CREATE INDEX idx_disp_reason ON disputes(reason);\n"
        "CREATE INDEX idx_disp_txn ON disputes(txn_id);"
    )
    t41 = {
        "merchants": {"columns": ["id", "name", "mcc"], "rows": [[i, f"Merch-{i:02d}", ["5411", "5812", "5999", "4511"][i % 4]] for i in range(1, 81)]},
        "accounts": {"columns": ["id", "holder", "segment"], "rows": [[i, f"Acct-{i:03d}", ["smb", "corp", "retail"][i % 3]] for i in range(1, 131)]},
        "cards": {"columns": ["id", "account_id", "network", "status"], "rows": [
            [i, (i % 130) + 1, "visa" if i % 2 == 0 else "mc", "frozen" if i in (7, 48, 99, 145) else ("expired" if i in (15, 66, 120) else "active")]
            for i in range(1, 171)
        ]},
        "txns": {"columns": ["id", "card_id", "merchant_id", "cents", "flag"], "rows": [
            [i, ((i * 7) % 170) + 1, ((i * 5) % 80) + 1, 500 + (i * 37) % 9500,
             "fraud" if i in (14, 92, 181, 274, 355) else ("review" if i in (28, 119, 215, 310) else "ok")]
            for i in range(1, 381)
        ]},
        "disputes": {"columns": ["id", "txn_id", "reason", "open"], "rows": [
            [i, (i * 3) % 380 + 1, "unauth" if i in (5, 33, 67, 102) else ("dup" if i in (12, 49, 88) else "item"), 1 if i % 3 == 0 else 0]
            for i in range(1, 121)
        ]},
    }
    tasks.extend(_gen_ondemand_domain(
        domain_idx=41, family="sql-od-fintech-cards", prefix="fin",
        entities=("merchants", "accounts", "cards", "txns", "disputes"), schema=s41, tables=t41,
        specs=[
            {
                "slug": "fraud-txns", "pair": "flag-flip", "features": ["join"],
                "query": "SELECT t.id, m.name AS merchant, c.network, t.cents FROM txns t JOIN merchants m ON m.id = t.merchant_id JOIN cards c ON c.id = t.card_id WHERE t.flag = 'fraud' ORDER BY t.id;",
                "batches": [
                    [{"operation": "db.index_lookup", "arguments": ["txns", "idx_txn_flag", {"flag": "fraud"}]}, {"operation": "db.table_stats", "arguments": ["merchants"]}, {"operation": "db.table_stats", "arguments": ["cards"]}],
                    [{"operation": "db.index_lookup", "arguments": ["merchants", "PRIMARY", {"id": {"$from_prev_values": {"table": "txns", "column": "merchant_id"}}}]}, {"operation": "db.index_lookup", "arguments": ["cards", "PRIMARY", {"id": {"$from_prev_values": {"table": "txns", "column": "card_id"}}}]}],
                ],
            },
            {
                "slug": "review-txns", "pair": "flag-flip", "features": ["join"],
                "query": "SELECT t.id, m.name AS merchant, c.network, t.cents FROM txns t JOIN merchants m ON m.id = t.merchant_id JOIN cards c ON c.id = t.card_id WHERE t.flag = 'review' ORDER BY t.id;",
                "batches": [
                    [{"operation": "db.index_lookup", "arguments": ["txns", "idx_txn_flag", {"flag": "review"}]}, {"operation": "db.table_stats", "arguments": ["merchants"]}, {"operation": "db.table_stats", "arguments": ["cards"]}],
                    [{"operation": "db.index_lookup", "arguments": ["merchants", "PRIMARY", {"id": {"$from_prev_values": {"table": "txns", "column": "merchant_id"}}}]}, {"operation": "db.index_lookup", "arguments": ["cards", "PRIMARY", {"id": {"$from_prev_values": {"table": "txns", "column": "card_id"}}}]}],
                ],
            },
            {
                "slug": "frozen-cards-spend", "pair": "card-st", "features": ["left-join", "group-by"],
                "query": "SELECT c.id, a.holder, COUNT(t.id) AS txn_cnt, COALESCE(SUM(t.cents), 0) AS cents_sum FROM cards c JOIN accounts a ON a.id = c.account_id LEFT JOIN txns t ON t.card_id = c.id WHERE c.status = 'frozen' GROUP BY c.id, a.holder ORDER BY c.id;",
                "batches": [
                    [{"operation": "db.index_lookup", "arguments": ["cards", "idx_card_st", {"status": "frozen"}]}, {"operation": "db.table_stats", "arguments": ["txns"]}],
                    [{"operation": "db.index_lookup", "arguments": ["accounts", "PRIMARY", {"id": {"$from_prev_values": {"table": "cards", "column": "account_id"}}}]}, {"operation": "db.index_lookup", "arguments": ["txns", "idx_txn_card", {"card_id": {"$from_prev_values": {"table": "cards", "column": "id"}}}]}],
                ],
            },
            {
                "slug": "expired-cards-spend", "pair": "card-st", "features": ["left-join", "group-by"],
                "query": "SELECT c.id, a.holder, COUNT(t.id) AS txn_cnt, COALESCE(SUM(t.cents), 0) AS cents_sum FROM cards c JOIN accounts a ON a.id = c.account_id LEFT JOIN txns t ON t.card_id = c.id WHERE c.status = 'expired' GROUP BY c.id, a.holder ORDER BY c.id;",
                "batches": [
                    [{"operation": "db.index_lookup", "arguments": ["cards", "idx_card_st", {"status": "expired"}]}, {"operation": "db.table_stats", "arguments": ["txns"]}],
                    [{"operation": "db.index_lookup", "arguments": ["accounts", "PRIMARY", {"id": {"$from_prev_values": {"table": "cards", "column": "account_id"}}}]}, {"operation": "db.index_lookup", "arguments": ["txns", "idx_txn_card", {"card_id": {"$from_prev_values": {"table": "cards", "column": "id"}}}]}],
                ],
            },
            {
                "slug": "unauth-disputes", "pair": "disp-rsn", "features": ["join"],
                "query": "SELECT d.id, d.open, t.cents, m.mcc FROM disputes d JOIN txns t ON t.id = d.txn_id JOIN merchants m ON m.id = t.merchant_id WHERE d.reason = 'unauth' ORDER BY d.id;",
                "batches": [
                    [{"operation": "db.index_lookup", "arguments": ["disputes", "idx_disp_reason", {"reason": "unauth"}]}, {"operation": "db.table_stats", "arguments": ["txns"]}],
                    [{"operation": "db.index_lookup", "arguments": ["txns", "PRIMARY", {"id": {"$from_prev_values": {"table": "disputes", "column": "txn_id"}}}]}],
                    [{"operation": "db.index_lookup", "arguments": ["merchants", "PRIMARY", {"id": {"$from_prev_values": {"table": "txns", "column": "merchant_id"}}}]}],
                ],
            },
            {
                "slug": "dup-disputes", "pair": "disp-rsn", "features": ["join"],
                "query": "SELECT d.id, d.open, t.cents, m.mcc FROM disputes d JOIN txns t ON t.id = d.txn_id JOIN merchants m ON m.id = t.merchant_id WHERE d.reason = 'dup' ORDER BY d.id;",
                "batches": [
                    [{"operation": "db.index_lookup", "arguments": ["disputes", "idx_disp_reason", {"reason": "dup"}]}, {"operation": "db.table_stats", "arguments": ["txns"]}],
                    [{"operation": "db.index_lookup", "arguments": ["txns", "PRIMARY", {"id": {"$from_prev_values": {"table": "disputes", "column": "txn_id"}}}]}],
                    [{"operation": "db.index_lookup", "arguments": ["merchants", "PRIMARY", {"id": {"$from_prev_values": {"table": "txns", "column": "merchant_id"}}}]}],
                ],
            },
        ],
    ))

    # Domain 42: Streaming Media DB
    s42 = (
        "CREATE TABLE studios (id INTEGER PRIMARY KEY, name TEXT NOT NULL, country TEXT NOT NULL);\n"
        "CREATE TABLE shows (id INTEGER PRIMARY KEY, studio_id INTEGER NOT NULL, title TEXT NOT NULL, genre TEXT NOT NULL);\n"
        "CREATE INDEX idx_shw_genre ON shows(genre);\n"
        "CREATE TABLE viewers (id INTEGER PRIMARY KEY, handle TEXT NOT NULL, plan TEXT NOT NULL);\n"
        "CREATE INDEX idx_vw_plan ON viewers(plan);\n"
        "CREATE TABLE watch_events (id INTEGER PRIMARY KEY, viewer_id INTEGER NOT NULL, show_id INTEGER NOT NULL, mins INTEGER NOT NULL);\n"
        "CREATE INDEX idx_we_show ON watch_events(show_id);\n"
        "CREATE INDEX idx_we_vw ON watch_events(viewer_id);\n"
        "CREATE TABLE ratings (id INTEGER PRIMARY KEY, viewer_id INTEGER NOT NULL, show_id INTEGER NOT NULL, stars INTEGER NOT NULL);\n"
        "CREATE INDEX idx_rt_show ON ratings(show_id);"
    )
    t42 = {
        "studios": {"columns": ["id", "name", "country"], "rows": [[i, f"Studio-{i:02d}", ["US", "UK", "JP", "KR"][i % 4]] for i in range(1, 21)]},
        "shows": {"columns": ["id", "studio_id", "title", "genre"], "rows": [
            [i, (i % 20) + 1, f"Show-{i:03d}", "noir" if i in (4, 31, 62, 88) else ("western" if i in (11, 47, 79) else "drama")]
            for i in range(1, 101)
        ]},
        "viewers": {"columns": ["id", "handle", "plan"], "rows": [
            [i, f"usr{i:03d}", "ultra" if i in (9, 55, 112, 168) else ("family" if i in (17, 74, 139) else "basic")]
            for i in range(1, 181)
        ]},
        "watch_events": {"columns": ["id", "viewer_id", "show_id", "mins"], "rows": [
            [i, ((i * 7) % 180) + 1, ((i * 11) % 100) + 1, 15 + (i % 60)]
            for i in range(1, 361)
        ]},
        "ratings": {"columns": ["id", "viewer_id", "show_id", "stars"], "rows": [
            [i, ((i * 5) % 180) + 1, ((i * 9) % 100) + 1, (i % 5) + 1]
            for i in range(1, 261)
        ]},
    }
    tasks.extend(_gen_ondemand_domain(
        domain_idx=42, family="sql-od-streaming-media", prefix="str",
        entities=("studios", "shows", "viewers", "watch_events", "ratings"), schema=s42, tables=t42,
        specs=[
            {
                "slug": "noir-watch-stats", "pair": "genre-watch", "features": ["left-join", "group-by"],
                "query": "SELECT s.title, st.country, COUNT(w.id) AS plays, COALESCE(SUM(w.mins), 0) AS total_mins FROM shows s JOIN studios st ON st.id = s.studio_id LEFT JOIN watch_events w ON w.show_id = s.id WHERE s.genre = 'noir' GROUP BY s.id, s.title, st.country ORDER BY s.id;",
                "batches": [
                    [{"operation": "db.index_lookup", "arguments": ["shows", "idx_shw_genre", {"genre": "noir"}]}, {"operation": "db.scan_table", "arguments": ["studios", 0, 25]}],
                    [{"operation": "db.index_lookup", "arguments": ["watch_events", "idx_we_show", {"show_id": {"$from_prev_values": {"table": "shows", "column": "id"}}}]}],
                ],
            },
            {
                "slug": "western-watch-stats", "pair": "genre-watch", "features": ["left-join", "group-by"],
                "query": "SELECT s.title, st.country, COUNT(w.id) AS plays, COALESCE(SUM(w.mins), 0) AS total_mins FROM shows s JOIN studios st ON st.id = s.studio_id LEFT JOIN watch_events w ON w.show_id = s.id WHERE s.genre = 'western' GROUP BY s.id, s.title, st.country ORDER BY s.id;",
                "batches": [
                    [{"operation": "db.index_lookup", "arguments": ["shows", "idx_shw_genre", {"genre": "western"}]}, {"operation": "db.scan_table", "arguments": ["studios", 0, 25]}],
                    [{"operation": "db.index_lookup", "arguments": ["watch_events", "idx_we_show", {"show_id": {"$from_prev_values": {"table": "shows", "column": "id"}}}]}],
                ],
            },
            {
                "slug": "noir-ratings", "pair": "genre-rate", "features": ["left-join", "group-by"],
                "query": "SELECT s.title, COUNT(r.id) AS r_cnt, ROUND(AVG(r.stars), 2) AS avg_stars FROM shows s LEFT JOIN ratings r ON r.show_id = s.id WHERE s.genre = 'noir' GROUP BY s.id, s.title ORDER BY s.id;",
                "batches": [
                    [{"operation": "db.index_lookup", "arguments": ["shows", "idx_shw_genre", {"genre": "noir"}]}, {"operation": "db.table_stats", "arguments": ["ratings"]}],
                    [{"operation": "db.index_lookup", "arguments": ["ratings", "idx_rt_show", {"show_id": {"$from_prev_values": {"table": "shows", "column": "id"}}}]}],
                ],
            },
            {
                "slug": "western-ratings", "pair": "genre-rate", "features": ["left-join", "group-by"],
                "query": "SELECT s.title, COUNT(r.id) AS r_cnt, ROUND(AVG(r.stars), 2) AS avg_stars FROM shows s LEFT JOIN ratings r ON r.show_id = s.id WHERE s.genre = 'western' GROUP BY s.id, s.title ORDER BY s.id;",
                "batches": [
                    [{"operation": "db.index_lookup", "arguments": ["shows", "idx_shw_genre", {"genre": "western"}]}, {"operation": "db.table_stats", "arguments": ["ratings"]}],
                    [{"operation": "db.index_lookup", "arguments": ["ratings", "idx_rt_show", {"show_id": {"$from_prev_values": {"table": "shows", "column": "id"}}}]}],
                ],
            },
            {
                "slug": "ultra-viewer-mins", "pair": "plan-mins", "features": ["left-join", "group-by"],
                "query": "SELECT v.handle, COUNT(w.id) AS sessions, COALESCE(SUM(w.mins), 0) AS mins FROM viewers v LEFT JOIN watch_events w ON w.viewer_id = v.id WHERE v.plan = 'ultra' GROUP BY v.id, v.handle ORDER BY v.id;",
                "batches": [
                    [{"operation": "db.index_lookup", "arguments": ["viewers", "idx_vw_plan", {"plan": "ultra"}]}, {"operation": "db.table_stats", "arguments": ["watch_events"]}],
                    [{"operation": "db.index_lookup", "arguments": ["watch_events", "idx_we_vw", {"viewer_id": {"$from_prev_values": {"table": "viewers", "column": "id"}}}]}],
                ],
            },
            {
                "slug": "family-viewer-mins", "pair": "plan-mins", "features": ["left-join", "group-by"],
                "query": "SELECT v.handle, COUNT(w.id) AS sessions, COALESCE(SUM(w.mins), 0) AS mins FROM viewers v LEFT JOIN watch_events w ON w.viewer_id = v.id WHERE v.plan = 'family' GROUP BY v.id, v.handle ORDER BY v.id;",
                "batches": [
                    [{"operation": "db.index_lookup", "arguments": ["viewers", "idx_vw_plan", {"plan": "family"}]}, {"operation": "db.table_stats", "arguments": ["watch_events"]}],
                    [{"operation": "db.index_lookup", "arguments": ["watch_events", "idx_we_vw", {"viewer_id": {"$from_prev_values": {"table": "viewers", "column": "id"}}}]}],
                ],
            },
        ],
    ))

    # Keep RNG deterministic reference clean
    _ = rng
    return tasks


# ===========================================================================
# Live Bridge Client & 2x Verification Pipeline (PYTHONHASHSEED=101 & 202)
# ===========================================================================

class _BridgeWorkerClient:
    def __init__(self, hash_seed: int) -> None:
        env = dict(os.environ)
        env["PYTHONHASHSEED"] = str(hash_seed)
        self.hash_seed = hash_seed
        self._seq = 0
        self._proc = subprocess.Popen(
            [sys.executable, str(_REPO_ROOT / "tools/tinker-execution-py.py")],
            cwd=_REPO_ROOT,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )

    def request(self, op: str, **payload: Any) -> Any:
        self._seq += 1
        req = {"id": self._seq, "op": op, **payload}
        assert self._proc.stdin is not None and self._proc.stdout is not None
        self._proc.stdin.write(_json_compact(req) + "\n")
        self._proc.stdin.flush()
        line = self._proc.stdout.readline()
        if not line:
            err = self._proc.stderr.read() if self._proc.stderr else ""
            raise RuntimeError(f"Worker (seed={self.hash_seed}) exited during {op}: {err[-500:]}")
        resp = json.loads(line)
        if not resp.get("ok"):
            raise RuntimeError(f"Worker (seed={self.hash_seed}) {op} error: {resp.get('error')}")
        return resp["result"]

    def close(self) -> None:
        try:
            if self._proc.stdin:
                self._proc.stdin.close()
            self._proc.wait(timeout=3)
        except Exception:
            self._proc.kill()
            self._proc.wait()


def _replay_live_on_worker(worker: _BridgeWorkerClient, exported: dict[str, Any]) -> dict[str, Any]:
    started = worker.request("start", task=exported["task"])
    sid = started["sessionId"]
    init_msgs = started["messages"]
    msgs = exported["messages"]
    if msgs[: len(init_msgs)] != init_msgs:
        worker.request("close", sessionId=sid)
        raise AssertionError(f"{exported['id']}: initial prompt mismatch on live bridge replay")
    idx = len(init_msgs)
    last_grade: dict[str, Any] = {}
    try:
        while idx < len(msgs):
            asst = msgs[idx]
            idx += 1
            if asst.get("role") != "assistant":
                raise AssertionError(f"{exported['id']}: expected assistant message at index {idx - 1}")
            action = asst if asst.get("tool_calls") else _msg_visible_text(asst)
            res = worker.request("step", sessionId=sid, action=action, generatedTokens=0)
            for obs in res.get("messages", []):
                if idx >= len(msgs) or msgs[idx] != obs:
                    raise AssertionError(f"{exported['id']}: live tool observation mismatch at index {idx}")
                idx += 1
            if res.get("done"):
                last_grade = res.get("grade") or worker.request("grade", sessionId=sid, totalGeneratedTokens=0)
                if idx != len(msgs):
                    raise AssertionError(f"{exported['id']}: trailing messages after done")
                break
        if not last_grade.get("success"):
            raise AssertionError(f"{exported['id']}: live replay failed: {last_grade}")
        return last_grade
    finally:
        worker.request("close", sessionId=sid)


def _msg_visible_text(msg: dict[str, Any]) -> str:
    content = msg.get("content", "")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(str(p.get("text", "")) for p in content if isinstance(p, dict) and p.get("type") in ("text", "output_text"))
    return ""


def _load_5axis_forbidden(
    benchmark_path: Path,
    manifest_path: Path,
    eval_manifest_260_path: Path,
) -> dict[str, set[str]]:
    ids: set[str] = set()
    families: set[str] = set()
    source_hashes: set[str] = set()
    split_components: set[str] = set()
    prompt_hashes: set[str] = set()

    if benchmark_path.is_file():
        with benchmark_path.open(encoding="utf-8") as fh:
            for line in fh:
                if not line.strip():
                    continue
                row = json.loads(line)
                if isinstance(row.get("id"), str):
                    ids.add(row["id"])
                if isinstance(row.get("family"), str):
                    families.add(row["family"])
                if isinstance(row.get("sourceHash"), str):
                    source_hashes.add(row["sourceHash"])
                if isinstance(row.get("split_component"), str):
                    split_components.add(row["split_component"])
                msgs = row.get("messages")
                if isinstance(msgs, list):
                    for m in msgs:
                        if isinstance(m, dict) and m.get("role") == "user" and isinstance(m.get("content"), str):
                            prompt_hashes.add(_sha256(m["content"]))
                            break

    if manifest_path.is_file():
        man = json.loads(manifest_path.read_text(encoding="utf-8"))
        for key, target in (
            ("task_ids", ids), ("ids", ids),
            ("families", families),
            ("source_hashes", source_hashes), ("sourceHashes", source_hashes),
            ("split_components", split_components),
        ):
            vals = man.get(key)
            if isinstance(vals, list):
                target.update(str(v) for v in vals)

    if eval_manifest_260_path.is_file():
        em = json.loads(eval_manifest_260_path.read_text(encoding="utf-8"))
        splits = em.get("splits", em)
        if isinstance(splits, dict):
            for split_ids in splits.values():
                if isinstance(split_ids, list):
                    ids.update(str(v) for v in split_ids)

    return {
        "ids": ids,
        "families": families,
        "sourceHashes": source_hashes,
        "splitComponents": split_components,
        "promptHashes": prompt_hashes,
    }


def _verify_one_task(
    task: dict[str, Any],
    pool_101: queue.Queue[_BridgeWorkerClient],
    pool_202: queue.Queue[_BridgeWorkerClient],
    forbidden: dict[str, set[str]],
) -> dict[str, Any]:
    w1 = pool_101.get()
    w2 = pool_202.get()
    try:
        exp1 = w1.request("export", task=task, traceFormat="compact", reasoningChannel="thinking")
        exp2 = w2.request("export", task=task, traceFormat="compact", reasoningChannel="thinking")
        if _json_compact(exp1) != _json_compact(exp2):
            raise AssertionError(f"{task['id']}: nondeterministic export across PYTHONHASHSEED 101 vs 202")
        grade1 = _replay_live_on_worker(w1, exp1)
        grade2 = _replay_live_on_worker(w2, exp2)
        if not (grade1.get("success") and grade2.get("success")):
            raise AssertionError(f"{task['id']}: live bridge replay failed")
    finally:
        pool_101.put(w1)
        pool_202.put(w2)

    msgs = exp1["messages"]
    # Token budget verification (cl100k_base)
    init_msgs = [m for m in msgs if m.get("role") in ("system", "tool_declare")]
    first_user = next((m for m in msgs if m.get("role") == "user"), None)
    if first_user is not None:
        init_msgs.append(first_user)
    init_tokens = _count_tokens(_json_compact(init_msgs))
    total_tokens = _count_tokens(_json_compact(msgs))
    max_turn_tokens = 0
    for m in msgs:
        if m.get("role") == "assistant":
            t_toks = _count_tokens(_msg_text_for_tokens(m))
            if t_toks > max_turn_tokens:
                max_turn_tokens = t_toks

    if init_tokens > MAX_INITIAL_PROMPT_TOKENS:
        raise AssertionError(f"{task['id']}: initialPromptTokens={init_tokens} > {MAX_INITIAL_PROMPT_TOKENS}")
    if total_tokens > MAX_TOTAL_CONTEXT_TOKENS:
        raise AssertionError(f"{task['id']}: totalContextTokens={total_tokens} > {MAX_TOTAL_CONTEXT_TOKENS}")
    if max_turn_tokens > MAX_TURN_TOKENS:
        raise AssertionError(f"{task['id']}: maxTurnTokens={max_turn_tokens} > {MAX_TURN_TOKENS}")

    # On-demand integrity checks: batched multi-tool calls + no db.explain_hint
    if task.get("sqlMode") == "ondemand":
        ta = exp1["metadata"]["traceAudit"]
        if ta.get("batchedToolTurns", 0) < 1:
            raise AssertionError(f"{task['id']}: ondemand task must have >= 1 batched tool turn")
        if ta.get("dbToolCalls", 0) < 2:
            raise AssertionError(f"{task['id']}: ondemand task must have >= 2 db tool calls")
        tool_decl = json.loads(msgs[1]["content"])
        decl_names = [t["function"]["name"] for t in tool_decl]
        if decl_names != list(SQL_ONDEMAND_TOOLS) or "db.explain_hint" in decl_names:
            raise AssertionError(f"{task['id']}: invalid tool_declare {decl_names}")

    split_component = _sha256(f"{exp1['family']}:{exp1['sourceHash']}")
    user_prompt_hash = _sha256(first_user["content"]) if first_user else ""

    # 5-Axis Zero-Leakage Check
    if exp1["id"] in forbidden["ids"]:
        raise AssertionError(f"LEAKAGE axis1(id): {exp1['id']}")
    if exp1["family"] in forbidden["families"]:
        raise AssertionError(f"LEAKAGE axis2(family): {exp1['family']}")
    if exp1["sourceHash"] in forbidden["sourceHashes"]:
        raise AssertionError(f"LEAKAGE axis3(sourceHash): {exp1['sourceHash']}")
    if split_component in forbidden["splitComponents"]:
        raise AssertionError(f"LEAKAGE axis4(splitComponent): {split_component}")
    if user_prompt_hash in forbidden["promptHashes"]:
        raise AssertionError(f"LEAKAGE axis5(promptHash): {exp1['id']}")

    row = dict(exp1)
    row["split_component"] = split_component
    row["metadata"] = {
        **exp1["metadata"],
        "initialPromptTokens": init_tokens,
        "totalContextTokens": total_tokens,
        "maxTurnTokens": max_turn_tokens,
        "tokenizer": "cl100k_base" if _TIKTOKEN_ENC is not None else "heuristic",
        "promptHash": user_prompt_hash,
        "deterministic2xVerified": True,
        "liveBridgeReplay2xVerified": True,
        "hashSeedsVerified": [101, 202],
    }
    return row


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build & 2x live-bridge verify Wave 7 SQL dataset.")
    parser.add_argument("--output-dir", default=str(DEFAULT_OUTPUT_DIR))
    parser.add_argument("--copy-to-main-runs", default=str(DEFAULT_MAIN_COPY_DIR))
    parser.add_argument("--jobs", type=int, default=4, help="Worker concurrency (capped at 4 for RAM safety).")
    parser.add_argument("--realexec-benchmark", default=str(DEFAULT_REALEXEC_BENCHMARK))
    parser.add_argument("--realexec-manifest", default=str(DEFAULT_REALEXEC_MANIFEST))
    parser.add_argument("--eval-manifest-260", default=str(DEFAULT_EVAL_MANIFEST_260))
    args = parser.parse_args(argv)

    jobs = max(1, min(4, int(args.jobs)))
    forbidden = _load_5axis_forbidden(
        Path(args.realexec_benchmark),
        Path(args.realexec_manifest),
        Path(args.eval_manifest_260),
    )

    an_tasks = build_analytical_tasks()
    wc_tasks = build_window_cte_tasks()
    st_tasks = build_stateful_tasks()
    od_tasks = build_ondemand_tasks()
    all_candidates = [*an_tasks, *wc_tasks, *st_tasks, *od_tasks]

    print(
        f"Wave 7 SQL candidates: total={len(all_candidates)} "
        f"(analytical={len(an_tasks)}, window_cte={len(wc_tasks)}, stateful={len(st_tasks)}, ondemand={len(od_tasks)}) "
        f"across {len({t['family'] for t in all_candidates})} families; jobs={jobs}",
        file=sys.stderr,
        flush=True,
    )

    pool_101: queue.Queue[_BridgeWorkerClient] = queue.Queue()
    pool_202: queue.Queue[_BridgeWorkerClient] = queue.Queue()
    workers_101 = [_BridgeWorkerClient(101) for _ in range(jobs)]
    workers_202 = [_BridgeWorkerClient(202) for _ in range(jobs)]
    for w in (*workers_101, *workers_202):
        h = w.request("health", language="sql")
        assert h.get("schema") == TINKER_SQL_EXECUTION_SCHEMA, f"Bad SQL worker health: {h}"
    for w in workers_101:
        pool_101.put(w)
    for w in workers_202:
        pool_202.put(w)

    verified: list[dict[str, Any]] = []
    failures: list[dict[str, str]] = []
    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=jobs) as pool:
            futs = {pool.submit(_verify_one_task, t, pool_101, pool_202, forbidden): t for t in all_candidates}
            done = 0
            for fut in concurrent.futures.as_completed(futs):
                t = futs[fut]
                done += 1
                try:
                    verified.append(fut.result())
                except Exception as exc:
                    failures.append({"id": t["id"], "family": t["family"], "error": f"{type(exc).__name__}: {exc}"})
                    print(f"FAIL {t['id']}: {exc}", file=sys.stderr, flush=True)
                if done % 50 == 0 or done == len(all_candidates):
                    print(f"  2x live-bridge verified {done}/{len(all_candidates)} (ok={len(verified)}, fail={len(failures)})", file=sys.stderr, flush=True)
    finally:
        for w in (*workers_101, *workers_202):
            w.close()

    if failures:
        print(json.dumps({"failures": failures[:20], "totalFailures": len(failures)}, indent=2), file=sys.stderr)
        return 1

    # Deterministic ordering
    order = {t["id"]: i for i, t in enumerate(all_candidates)}
    verified.sort(key=lambda r: order[r["id"]])
    assert len({r["id"] for r in verified}) == len(verified), "Duplicate task IDs detected"

    # Full supervision & counterfactual divergence audit
    sup_audit = audit_sql_supervision(
        [r["task"] for r in verified],
        {"formats": ["compact", "actions-only"]},
    )
    if not (sup_audit["valid"] and sup_audit["allReplayed"]):
        bad_pairs = [p for p in sup_audit["causalPairs"] if not p["diverged"]]
        raise AssertionError(f"SQL supervision audit failed; non-diverged pairs={bad_pairs[:10]}")

    by_bucket: dict[str, dict[str, Any]] = {}
    for b in ("analytical", "window-cte", "stateful", "ondemand"):
        sub = [r for r in verified if r["metadata"].get("bucket") == b]
        itoks = sorted(r["metadata"]["initialPromptTokens"] for r in sub)
        ttoks = sorted(r["metadata"]["totalContextTokens"] for r in sub)
        mtoks = sorted(r["metadata"]["maxTurnTokens"] for r in sub)
        by_bucket[b] = {
            "count": len(sub),
            "families": len({r["family"] for r in sub}),
            "initialPromptTokens": {"min": itoks[0], "p50": itoks[len(itoks) // 2], "max": itoks[-1]},
            "totalContextTokens": {"min": ttoks[0], "p50": ttoks[len(ttoks) // 2], "max": ttoks[-1]},
            "maxTurnTokens": {"min": mtoks[0], "p50": mtoks[len(mtoks) // 2], "max": mtoks[-1]},
        }

    od_rows = [r for r in verified if r["metadata"].get("bucket") == "ondemand"]
    audit_report = {
        "schema": "wave7-sql-audit/1",
        "sqliteVersion": sqlite3.sqlite_version,
        "tokenizer": "cl100k_base" if _TIKTOKEN_ENC is not None else "heuristic",
        "totalTasks": len(verified),
        "uniqueFamilies": len({r["family"] for r in verified}),
        "buckets": by_bucket,
        "ondemandStats": {
            "tasks": len(od_rows),
            "tasksWithBatchedToolTurns": sum(1 for r in od_rows if r["metadata"].get("batchedToolTurns", 0) >= 1),
            "totalBatchedToolTurns": sum(r["metadata"].get("batchedToolTurns", 0) for r in od_rows),
            "totalDbToolCalls": sum(r["metadata"].get("dbToolCalls", 0) for r in od_rows),
            "totalRowsScanned": sum(r["metadata"].get("totalRowsScanned", 0) for r in od_rows),
        },
        "tokenBudgets": {
            "maxInitialPromptTokens": max(r["metadata"]["initialPromptTokens"] for r in verified),
            "limitInitialPromptTokens": MAX_INITIAL_PROMPT_TOKENS,
            "maxTotalContextTokens": max(r["metadata"]["totalContextTokens"] for r in verified),
            "limitTotalContextTokens": MAX_TOTAL_CONTEXT_TOKENS,
            "maxTurnTokens": max(r["metadata"]["maxTurnTokens"] for r in verified),
            "limitTurnTokens": MAX_TURN_TOKENS,
            "allWithinBudget": True,
        },
        "liveBridge2xReplay": {
            "hashSeeds": [101, 202],
            "verifiedCount": len(verified),
            "passRate": 1.0,
            "byteIdenticalAcrossSeeds": True,
        },
        "supervisionAudit": {
            "valid": sup_audit["valid"],
            "allReplayed": sup_audit["allReplayed"],
            "counterfactualPairsTotal": len(sup_audit["causalPairs"]),
            "counterfactualPairsDiverged": sum(1 for p in sup_audit["causalPairs"] if p["diverged"]),
        },
        "zeroLeakage5Axis": {
            "references": {
                "realexecbenchBenchmark": str(args.realexec_benchmark),
                "realexecbenchManifest": str(args.realexec_manifest),
                "evalManifest260": str(args.eval_manifest_260),
                "referenceCounts": {k: len(v) for k, v in forbidden.items()},
            },
            "overlaps": {
                "axis1_id": 0,
                "axis2_family": 0,
                "axis3_sourceHash": 0,
                "axis4_splitComponent": 0,
                "axis5_promptHash": 0,
            },
            "passed": True,
        },
    }

    out_dir = Path(args.output_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    tasks_path = out_dir / "tasks.jsonl"
    audit_path = out_dir / "audit.json"
    tasks_path.write_text("\n".join(_json_compact(r) for r in verified) + "\n", encoding="utf-8")
    audit_path.write_text(json.dumps(audit_report, indent=2) + "\n", encoding="utf-8")

    if args.copy_to_main_runs:
        copy_dir = Path(args.copy_to_main_runs).resolve()
        if copy_dir != out_dir:
            copy_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(tasks_path, copy_dir / "tasks.jsonl")
            shutil.copy2(audit_path, copy_dir / "audit.json")
            audit_report["copiedTo"] = str(copy_dir)

    print(json.dumps(audit_report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
