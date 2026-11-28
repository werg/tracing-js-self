#!/usr/bin/env python3
"""Wave 10 Dataset Builder — Mid-Episode `context.handover` & `code.load(outline|imports)`.

Generates >= 160 verified pre-exported multi-file execution tasks:
  - 90 JS/TS tasks across 18 distinct multi-file app families (mix of .ts and .js)
  - 90 Python tasks across 18 distinct multi-file app families
  - 36 distinct app families total (>= 30 required)
  - 72 counterfactual causal pairs (>= 50 required)

Every task exercises a genuine 3-phase execution episode:
  Phase 1: `code.list`/`code.search` + `code.load(mode="outline"|"imports")`
           -> selective `code.load(mode="range")` -> partial stateful/effectful execution
  Phase 2: Mid-episode `context.handover(state=..., load=[...], drop_previous_code=true)`
           carrying exact live variables, input mutations/aliases, completed effects,
           and next-phase code slices (preserving exact two-segment compacted conversation
           in both linear `messages` and `metadata.handoverSegments`)
  Phase 3: Fresh-window continuation from `compactedMessages` executing remaining external
           I/O (mutating stateful virtual world + scripted external calls) and returning
           the exact final completion with mutations & aliases.

Verification:
  1. 100% 2x live bridge replay via JS (`tools/tinker-execution.mjs`) and Python
     (`tools/tinker-execution-py.py`), asserting identical observations, identical
     `compactedMessages`, `grade.success == True`, and `grade.handoverCount >= 1`.
  2. Strict `cl100k_base` token budgets:
       initialPromptTokens <= 40,000
       totalContextTokens  <= 64,000
       maxTurnTokens       <= 18,000
  3. 100% causal prefix invariance verification across all 72 counterfactual pairs.
  4. 5-axis zero-leakage audit against RealExecBench v1 and Stage 8 eval-manifest-260.
"""

from __future__ import annotations

import argparse
import ast
import copy
import hashlib
import json
from pathlib import Path
import shutil
import sys
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[1]
_TRAINING_DIR = str(_REPO_ROOT / "training")
if _TRAINING_DIR not in sys.path:
    sys.path.insert(0, _TRAINING_DIR)

# Load tiktoken from .venv-tinker if not in current interpreter
_VENV_SITE = Path("/home/werg/tracing-js-self/.venv-tinker/lib")
if _VENV_SITE.exists():
    for _sp in sorted(_VENV_SITE.glob("python*/site-packages")):
        if str(_sp) not in sys.path:
            sys.path.append(str(_sp))

import tiktoken  # type: ignore[import-not-found]  # noqa: E402

from tinker_js.runner import Bridge  # noqa: E402
from tinker_py.codebase import (  # noqa: E402
    build_python_outline,
    normalized_multifile_source_hash,
)
from tinker_py.execution import (  # noqa: E402
    TINKER_PY_EXECUTION_SCHEMA,
    assistant_thinking_text,
    assistant_visible_text,
)

ENC = tiktoken.get_encoding("cl100k_base")

DEFAULT_OUT_DIR = _REPO_ROOT / "runs/wave10-handover"
DEFAULT_MAIN_COPY_DIR = Path("/home/werg/tracing-js-self/runs/wave10-handover")
DEFAULT_REALEXEC_BENCHMARK = Path("/home/werg/tracing-js-self/runs/realexecbench-v1/benchmark.jsonl")
DEFAULT_REALEXEC_MANIFEST = Path("/home/werg/tracing-js-self/runs/realexecbench-v1/manifest.json")
DEFAULT_STAGE8_MANIFEST = Path("/home/werg/tracing-js-self/runs/messy-v6-stage8/eval-manifest-260.json")

MAX_INITIAL_PROMPT_TOKENS = 40_000
MAX_TOTAL_CONTEXT_TOKENS = 64_000
MAX_TURN_TOKENS = 18_000


def _json_compact(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _js_codebase_source_hash(files: dict[str, str], entry_file: str, entry: str) -> str:
    ordered = [[p, files[p]] for p in sorted(files.keys())]
    payload = _json_compact({"entryFile": entry_file, "entry": entry, "files": ordered})
    return _sha256_text(payload)


def _count_tokens(text: str) -> int:
    return len(ENC.encode(text, disallowed_special=()))


def _message_text_for_tokens(msg: dict[str, Any]) -> str:
    parts: list[str] = []
    if msg.get("role") == "assistant":
        think = assistant_thinking_text(msg)
        vis = assistant_visible_text(msg)
        if think:
            parts.append(think)
        if vis:
            parts.append(vis)
        if msg.get("tool_calls"):
            parts.append(_json_compact(msg["tool_calls"]))
    else:
        content = msg.get("content", "")
        parts.append(content if isinstance(content, str) else _json_compact(content))
    return "\n".join(parts)


# ---------------------------------------------------------------------------
# 36 Distinct Multi-File Application Domain Blueprints (18 JS/TS + 18 Python)
# ---------------------------------------------------------------------------

JS_FAMILIES: list[dict[str, Any]] = [
    {"family": "wave10-ts-invoice-ledger", "lang": "ts", "dir": "src/invoice", "entity": "invoice", "env_key": "LEDGER_REGION", "kv_prefix": "inv", "fs_dir": "/ledger", "http_host": "https://ledger.internal/v1", "base_mult": 107, "div": 100, "threshold": 500, "alt_bonus": 45, "entry": "settleInvoice"},
    {"family": "wave10-ts-feature-rollout", "lang": "ts", "dir": "src/rollout", "entity": "rollout", "env_key": "ROLLOUT_RING", "kv_prefix": "flg", "fs_dir": "/flags", "http_host": "https://flags.internal/v2", "base_mult": 115, "div": 100, "threshold": 420, "alt_bonus": 60, "entry": "evaluateRollout"},
    {"family": "wave10-ts-order-fulfillment", "lang": "ts", "dir": "src/fulfill", "entity": "shipment", "env_key": "DEPOT_ZONE", "kv_prefix": "shp", "fs_dir": "/depot", "http_host": "https://depot.internal/v1", "base_mult": 112, "div": 100, "threshold": 610, "alt_bonus": 35, "entry": "planShipment"},
    {"family": "wave10-js-webhook-dispatcher", "lang": "js", "dir": "src/webhook", "entity": "delivery", "env_key": "HOOK_STAGE", "kv_prefix": "whk", "fs_dir": "/hooks", "http_host": "https://hooks.internal/v1", "base_mult": 105, "div": 100, "threshold": 380, "alt_bonus": 55, "entry": "dispatchWebhook"},
    {"family": "wave10-ts-access-policy", "lang": "ts", "dir": "src/rbac", "entity": "grant", "env_key": "POLICY_TIER", "kv_prefix": "acl", "fs_dir": "/policy", "http_host": "https://authz.internal/v2", "base_mult": 120, "div": 100, "threshold": 450, "alt_bonus": 70, "entry": "adjudicateAccess"},
    {"family": "wave10-js-schema-migrator", "lang": "js", "dir": "src/migrate", "entity": "migration", "env_key": "SCHEMA_TRACK", "kv_prefix": "mig", "fs_dir": "/schema", "http_host": "https://catalog.internal/v1", "base_mult": 108, "div": 100, "threshold": 540, "alt_bonus": 40, "entry": "applyMigration"},
    {"family": "wave10-ts-telemetry-rollup", "lang": "ts", "dir": "src/metrics", "entity": "rollup", "env_key": "METRIC_CLUSTER", "kv_prefix": "met", "fs_dir": "/metrics", "http_host": "https://ingest.internal/v3", "base_mult": 118, "div": 100, "threshold": 480, "alt_bonus": 85, "entry": "rollupWindow"},
    {"family": "wave10-js-cache-reconciler", "lang": "js", "dir": "src/cache", "entity": "segment", "env_key": "CACHE_SHARD", "kv_prefix": "cch", "fs_dir": "/cache", "http_host": "https://edge.internal/v1", "base_mult": 109, "div": 100, "threshold": 360, "alt_bonus": 50, "entry": "reconcileCache"},
    {"family": "wave10-ts-job-orchestrator", "lang": "ts", "dir": "src/dag", "entity": "workflow", "env_key": "RUNNER_POOL", "kv_prefix": "dag", "fs_dir": "/jobs", "http_host": "https://sched.internal/v2", "base_mult": 114, "div": 100, "threshold": 520, "alt_bonus": 65, "entry": "advanceWorkflow"},
    {"family": "wave10-js-rate-governor", "lang": "js", "dir": "src/throttle", "entity": "bucket", "env_key": "LIMIT_PROFILE", "kv_prefix": "rlm", "fs_dir": "/limits", "http_host": "https://gateway.internal/v1", "base_mult": 104, "div": 100, "threshold": 330, "alt_bonus": 30, "entry": "governTraffic"},
    {"family": "wave10-ts-billing-prorator", "lang": "ts", "dir": "src/prorate", "entity": "cycle", "env_key": "BILLING_MODE", "kv_prefix": "pro", "fs_dir": "/billing", "http_host": "https://billing.internal/v2", "base_mult": 116, "div": 100, "threshold": 590, "alt_bonus": 75, "entry": "proratePlan"},
    {"family": "wave10-js-config-overlay", "lang": "js", "dir": "src/overlay", "entity": "bundle", "env_key": "CONFIG_ENV", "kv_prefix": "cfg", "fs_dir": "/configs", "http_host": "https://vault.internal/v1", "base_mult": 111, "div": 100, "threshold": 410, "alt_bonus": 48, "entry": "mergeOverlay"},
    {"family": "wave10-ts-incident-triage", "lang": "ts", "dir": "src/triage", "entity": "incident", "env_key": "PAGER_QUEUE", "kv_prefix": "inc", "fs_dir": "/triage", "http_host": "https://pager.internal/v1", "base_mult": 122, "div": 100, "threshold": 470, "alt_bonus": 90, "entry": "triageIncident"},
    {"family": "wave10-js-release-promoter", "lang": "js", "dir": "src/release", "entity": "artifact", "env_key": "PROMOTE_CHANNEL", "kv_prefix": "rel", "fs_dir": "/releases", "http_host": "https://registry.internal/v2", "base_mult": 106, "div": 100, "threshold": 530, "alt_bonus": 42, "entry": "promoteRelease"},
    {"family": "wave10-ts-session-reaper", "lang": "ts", "dir": "src/session", "entity": "lease", "env_key": "SESSION_DOMAIN", "kv_prefix": "ses", "fs_dir": "/sessions", "http_host": "https://idp.internal/v1", "base_mult": 113, "div": 100, "threshold": 395, "alt_bonus": 58, "entry": "reapSessions"},
    {"family": "wave10-js-feed-ranker", "lang": "js", "dir": "src/ranking", "entity": "timeline", "env_key": "FEED_COHORT", "kv_prefix": "fed", "fs_dir": "/feeds", "http_host": "https://ranker.internal/v2", "base_mult": 117, "div": 100, "threshold": 445, "alt_bonus": 62, "entry": "rankTimeline"},
    {"family": "wave10-ts-ledger-reconciler", "lang": "ts", "dir": "src/reconcile", "entity": "statement", "env_key": "CLEAR_HOUSE", "kv_prefix": "rec", "fs_dir": "/clear", "http_host": "https://clearing.internal/v1", "base_mult": 110, "div": 100, "threshold": 620, "alt_bonus": 52, "entry": "reconcileBank"},
    {"family": "wave10-js-sync-checkpoint", "lang": "js", "dir": "src/replica", "entity": "stream", "env_key": "REPLICA_SITE", "kv_prefix": "syn", "fs_dir": "/replica", "http_host": "https://sync.internal/v1", "base_mult": 119, "div": 100, "threshold": 505, "alt_bonus": 68, "entry": "checkpointReplica"},
]

PY_FAMILIES: list[dict[str, Any]] = [
    {"family": "wave10-py-claim-adjudicator", "pkg": "claims_app", "entity": "claim", "env_key": "CLAIM_DESK", "kv_prefix": "clm", "fs_dir": "/claims", "http_host": "https://claims.internal/v1", "base_mult": 108, "div": 100, "threshold": 510, "alt_bonus": 44, "entry": "adjudicate_claim"},
    {"family": "wave10-py-inventory-allocator", "pkg": "alloc_app", "entity": "allocation", "env_key": "WAREHOUSE_HUB", "kv_prefix": "inv", "fs_dir": "/inventory", "http_host": "https://stock.internal/v2", "base_mult": 114, "div": 100, "threshold": 460, "alt_bonus": 56, "entry": "allocate_stock"},
    {"family": "wave10-py-etl-checkpoint", "pkg": "etl_app", "entity": "batch", "env_key": "ETL_PIPELINE", "kv_prefix": "etl", "fs_dir": "/etl", "http_host": "https://lake.internal/v1", "base_mult": 106, "div": 100, "threshold": 580, "alt_bonus": 38, "entry": "checkpoint_batch"},
    {"family": "wave10-py-policy-compiler", "pkg": "acl_app", "entity": "ruleset", "env_key": "ACL_PROFILE", "kv_prefix": "pol", "fs_dir": "/acl", "http_host": "https://firewall.internal/v1", "base_mult": 119, "div": 100, "threshold": 430, "alt_bonus": 64, "entry": "compile_ruleset"},
    {"family": "wave10-py-quota-arbiter", "pkg": "quota_app", "entity": "tenant", "env_key": "QUOTA_CELL", "kv_prefix": "qta", "fs_dir": "/quotas", "http_host": "https://arbiter.internal/v2", "base_mult": 112, "div": 100, "threshold": 495, "alt_bonus": 52, "entry": "arbitrate_quota"},
    {"family": "wave10-py-audit-archiver", "pkg": "archive_app", "entity": "archive", "env_key": "VAULT_REGION", "kv_prefix": "arc", "fs_dir": "/archive", "http_host": "https://compliance.internal/v1", "base_mult": 105, "div": 100, "threshold": 550, "alt_bonus": 41, "entry": "seal_archive"},
    {"family": "wave10-py-schedule-optimizer", "pkg": "roster_app", "entity": "roster", "env_key": "SHIFT_SITE", "kv_prefix": "rst", "fs_dir": "/rosters", "http_host": "https://workforce.internal/v1", "base_mult": 117, "div": 100, "threshold": 410, "alt_bonus": 67, "entry": "assign_shifts"},
    {"family": "wave10-py-contract-renewer", "pkg": "renewal_app", "entity": "contract", "env_key": "RENEWAL_BOOK", "kv_prefix": "rnw", "fs_dir": "/contracts", "http_host": "https://crm.internal/v2", "base_mult": 111, "div": 100, "threshold": 605, "alt_bonus": 73, "entry": "renew_contract"},
    {"family": "wave10-py-feature-store", "pkg": "fstore_app", "entity": "vector", "env_key": "FEATURE_ENV", "kv_prefix": "fst", "fs_dir": "/features", "http_host": "https://mlstore.internal/v1", "base_mult": 116, "div": 100, "threshold": 440, "alt_bonus": 59, "entry": "materialize_features"},
    {"family": "wave10-py-alert-correlator", "pkg": "correlate_app", "entity": "cluster", "env_key": "NOC_POD", "kv_prefix": "alt", "fs_dir": "/alerts", "http_host": "https://noc.internal/v2", "base_mult": 121, "div": 100, "threshold": 475, "alt_bonus": 82, "entry": "correlate_alerts"},
    {"family": "wave10-py-deployment-canary", "pkg": "canary_app", "entity": "deploy", "env_key": "CANARY_CELL", "kv_prefix": "cnr", "fs_dir": "/deploy", "http_host": "https://cd.internal/v1", "base_mult": 109, "div": 100, "threshold": 525, "alt_bonus": 47, "entry": "evaluate_canary"},
    {"family": "wave10-py-budget-enforcer", "pkg": "budget_app", "entity": "spend", "env_key": "COST_CENTER", "kv_prefix": "bdg", "fs_dir": "/budgets", "http_host": "https://finops.internal/v1", "base_mult": 113, "div": 100, "threshold": 640, "alt_bonus": 78, "entry": "enforce_budget"},
    {"family": "wave10-py-document-signer", "pkg": "signer_app", "entity": "packet", "env_key": "SIGN_REALM", "kv_prefix": "sgn", "fs_dir": "/signing", "http_host": "https://pki.internal/v2", "base_mult": 107, "div": 100, "threshold": 390, "alt_bonus": 49, "entry": "sign_packet"},
    {"family": "wave10-py-route-dispatcher", "pkg": "route_app", "entity": "manifest", "env_key": "FLEET_SECTOR", "kv_prefix": "rte", "fs_dir": "/routes", "http_host": "https://dispatch.internal/v1", "base_mult": 115, "div": 100, "threshold": 565, "alt_bonus": 63, "entry": "dispatch_routes"},
    {"family": "wave10-py-catalog-indexer", "pkg": "catalog_app", "entity": "delta", "env_key": "INDEX_SHARD", "kv_prefix": "cat", "fs_dir": "/catalog", "http_host": "https://search.internal/v2", "base_mult": 110, "div": 100, "threshold": 485, "alt_bonus": 54, "entry": "index_catalog"},
    {"family": "wave10-py-fraud-scorer", "pkg": "fraud_app", "entity": "txn", "env_key": "RISK_ENGINE", "kv_prefix": "frd", "fs_dir": "/risk", "http_host": "https://risk.internal/v1", "base_mult": 123, "div": 100, "threshold": 455, "alt_bonus": 88, "entry": "score_transaction"},
    {"family": "wave10-py-backup-verifier", "pkg": "backup_app", "entity": "snapshot", "env_key": "BACKUP_VAULT", "kv_prefix": "bkp", "fs_dir": "/backups", "http_host": "https://storage.internal/v1", "base_mult": 104, "div": 100, "threshold": 535, "alt_bonus": 36, "entry": "verify_backup"},
    {"family": "wave10-py-migration-auditor", "pkg": "audit_app", "entity": "backfill", "env_key": "MIG_CLUSTER", "kv_prefix": "aud", "fs_dir": "/backfill", "http_host": "https://verify.internal/v2", "base_mult": 118, "div": 100, "threshold": 595, "alt_bonus": 71, "entry": "audit_backfill"},
]


# ---------------------------------------------------------------------------
# Multi-file Repo Generators (Real JS/TS and Python code with exact line maps)
# ---------------------------------------------------------------------------

def _find_line_range(source: str, start_marker: str, end_marker: str) -> tuple[int, int]:
    lines = source.splitlines()
    s_idx = next(i for i, ln in enumerate(lines, 1) if start_marker in ln)
    e_idx = next(i for i, ln in enumerate(lines, 1) if i >= s_idx and end_marker in ln)
    return s_idx, e_idx


def _build_js_family_repo(spec: dict[str, Any]) -> tuple[dict[str, str], str, dict[str, Any]]:
    ext = spec["lang"]
    d = spec["dir"]
    ent = spec["entity"]
    env_key = spec["env_key"]
    kv_p = spec["kv_prefix"]
    fs_d = spec["fs_dir"]
    host_url = spec["http_host"]
    mult = spec["base_mult"]
    div = spec["div"]
    thresh = spec["threshold"]
    alt_bonus = spec["alt_bonus"]
    entry = spec["entry"]
    imp_ext = ".js" if ext == "ts" else ".js"

    ts_types = ext == "ts"
    t_any = ": any" if ts_types else ""
    t_num = ": number" if ts_types else ""
    t_str = ": string" if ts_types else ""
    t_rec = ": Record<string, any>" if ts_types else ""

    entry_file = f"{d}/orchestrator.{ext}"
    intake_file = f"{d}/intake.{ext}"
    finalize_file = f"{d}/finalize.{ext}"
    math_file = f"{d}/scoring.{ext}"
    audit_file = f"{d}/audit_fmt.{ext}"
    distractor_a = f"{d}/legacy_adapter.{ext}"
    distractor_b = f"{d}/diagnostics.{ext}"

    if ts_types:
        entry_src = "\n".join([
            f"import {{runPhaseOneIntake}} from './intake{imp_ext}';",
            f"import {{runPhaseThreeFinalize}} from './finalize{imp_ext}';",
            "",
            f"export const FAMILY_TAG = '{spec['family']}';",
            "",
            f"export async function {entry}(payload: any, opts: any): Promise<any> {{",
            "  const phase1State = await runPhaseOneIntake(payload, opts);",
            "  // Phase 2 compaction boundary: handover live mutated payload, phase1State, and completed effects.",
            "  return await runPhaseThreeFinalize(payload, opts, phase1State);",
            "}",
        ]) + "\n"
    else:
        entry_src = "\n".join([
            "const {runPhaseOneIntake} = require('./intake.js');",
            "const {runPhaseThreeFinalize} = require('./finalize.js');",
            "",
            f"const FAMILY_TAG = '{spec['family']}';",
            "",
            f"async function {entry}(payload, opts) {{",
            "  const phase1State = await runPhaseOneIntake(payload, opts);",
            "  // Phase 2 compaction boundary: handover live mutated payload, phase1State, and completed effects.",
            "  return await runPhaseThreeFinalize(payload, opts, phase1State);",
            "}",
            "",
            f"module.exports = {{{entry}, FAMILY_TAG}};",
        ]) + "\n"

    # Large realistic intake module (>3KB so outline + selective range genuinely saves tokens)
    intake_pad = [
        f"  // [{spec['family']}] intake invariant check #{i}: verify tenant isolation & monotonic sequence."
        for i in range(1, 24)
    ]
    intake_lines = [
        (f"import {{computeWeightedBase, normalizeTag}} from './scoring{imp_ext}';" if ts_types
         else "const {computeWeightedBase, normalizeTag} = require('./scoring.js');"),
        "",
        f"export const INTAKE_ENV_KEY = '{env_key}';" if ts_types else f"const INTAKE_ENV_KEY = '{env_key}';",
        f"export const INTAKE_KV_PREFIX = '{kv_p}';" if ts_types else f"const INTAKE_KV_PREFIX = '{kv_p}';",
        f"export const INTAKE_FS_DIR = '{fs_d}';" if ts_types else f"const INTAKE_FS_DIR = '{fs_d}';",
        f"export const INTAKE_ENDPOINT = '{host_url}/evaluate';" if ts_types else f"const INTAKE_ENDPOINT = '{host_url}/evaluate';",
        "",
        f"{'export ' if ts_types else ''}function validateHeaderEnvelope(payload{t_any}){t_str} {{",
        "  // Unused archival header checker kept for backward schema probes",
        *intake_pad[:12],
        "  return normalizeTag(String(payload?.id ?? 'unknown'));",
        "}",
        "",
        f"{'export ' if ts_types else ''}function estimateDryRunCost(units{t_num}){t_num} {{",
        *intake_pad[12:],
        f"  return Math.floor((units * {mult}) / {div});",
        "}",
        "",
        f"{'export ' if ts_types else ''}async function runPhaseOneIntake(payload{t_any}, opts{t_any}){': Promise<any>' if ts_types else ''} {{",
        "  const envRegion = await envGet(INTAKE_ENV_KEY) || 'default';",
        f"  const rawPolicy = await fsReadText(INTAKE_FS_DIR + '/{ent}_policy.json');",
        "  const policy = JSON.parse(rawPolicy);",
        "  const prevSeq = (await kvGet(INTAKE_KV_PREFIX + ':seq:' + payload.id)) || 0;",
        "  const nextSeq = prevSeq + 1;",
        "  const baseScore = computeWeightedBase(payload.items, policy.weight || 1);",
        "  const resp = await fetch(INTAKE_ENDPOINT, {",
        "    method: 'POST',",
        "    headers: {'content-type': 'application/json', 'x-region': envRegion},",
        "    body: JSON.stringify({id: payload.id, seq: nextSeq, baseScore}),",
        "  });",
        "  const remote = await resp.json();",
        "  const adjusted = baseScore + (remote.delta || 0);",
        "  const routeMode = remote.mode === 'escalate' ? 'escalated' : 'standard';",
        "  payload.auditTrail.push(`p1:${envRegion}:seq=${nextSeq}:mode=${routeMode}`);",
        "  payload.lastScore = adjusted;",
        "  await kvSet(INTAKE_KV_PREFIX + ':seq:' + payload.id, nextSeq);",
        "  await kvSet(INTAKE_KV_PREFIX + ':checkpoint:' + payload.id, {adjusted, routeMode, envRegion});",
        "  return {envRegion, nextSeq, baseScore, adjusted, routeMode, policyCap: policy.cap};",
        "} // END_PHASE1_INTAKE",
    ]
    if not ts_types:
        intake_lines.append("module.exports = {runPhaseOneIntake, validateHeaderEnvelope, estimateDryRunCost, INTAKE_ENV_KEY, INTAKE_KV_PREFIX, INTAKE_FS_DIR, INTAKE_ENDPOINT};")
    intake_src = "\n".join(intake_lines) + "\n"

    finalize_pad = [
        f"  // [{spec['family']}] finalize ledger guardrail #{i}: verify checksum & idempotency token."
        for i in range(1, 24)
    ]
    finalize_lines = [
        (f"import {{formatReceiptLine}} from './audit_fmt{imp_ext}';" if ts_types
         else "const {formatReceiptLine} = require('./audit_fmt.js');"),
        "",
        f"{'export ' if ts_types else ''}const FINALIZE_THRESHOLD = {thresh};",
        f"{'export ' if ts_types else ''}const ESCALATION_BONUS = {alt_bonus};",
        f"{'export ' if ts_types else ''}const COMMIT_ENDPOINT = '{host_url}/commit';",
        "",
        f"{'export ' if ts_types else ''}function buildDebugMatrix(items{t_any}){t_str} {{",
        *finalize_pad[:12],
        "  return JSON.stringify(items ?? []);",
        "}",
        "",
        f"{'export ' if ts_types else ''}function computeFallbackPenalty(score{t_num}){t_num} {{",
        *finalize_pad[12:],
        "  return score > FINALIZE_THRESHOLD ? ESCALATION_BONUS : 0;",
        "}",
        "",
        f"{'export ' if ts_types else ''}async function runPhaseThreeFinalize(payload{t_any}, opts{t_any}, st{t_any}){': Promise<any>' if ts_types else ''} {{",
        f"  const ckpt = await kvGet('{kv_p}:checkpoint:' + payload.id);",
        "  const bonus = st.routeMode === 'escalated' ? ESCALATION_BONUS : 0;",
        "  const capped = Math.min(st.policyCap, ckpt.adjusted + bonus);",
        "  const verdict = capped >= FINALIZE_THRESHOLD ? 'approved' : 'queued';",
        "  const receipt = formatReceiptLine(payload.id, st.envRegion, st.nextSeq, capped, verdict);",
        f"  const outPath = '{fs_d}/out_' + payload.id + '.txt';",
        "  await fsWriteText(outPath, receipt);",
        f"  await kvSet('{kv_p}:verdict:' + payload.id, verdict);",
        "  console.log('commit', payload.id, verdict, capped);",
        "  payload.auditTrail.push(`p3:${verdict}:final=${capped}`);",
        "  payload.status = verdict;",
        "  return {",
        "    id: payload.id,",
        "    verdict,",
        "    finalScore: capped,",
        "    seq: st.nextSeq,",
        "    region: st.envRegion,",
        "    routeMode: st.routeMode,",
        "    auditRef: payload.auditTrail,",
        "    outPath,",
        "  };",
        "} // END_PHASE3_FINALIZE",
    ]
    if not ts_types:
        finalize_lines.append("module.exports = {runPhaseThreeFinalize, buildDebugMatrix, computeFallbackPenalty, FINALIZE_THRESHOLD, ESCALATION_BONUS, COMMIT_ENDPOINT};")
    finalize_src = "\n".join(finalize_lines) + "\n"

    scoring_lines = [
        f"{'export ' if ts_types else ''}const BASE_MULT = {mult};",
        f"{'export ' if ts_types else ''}const BASE_DIV = {div};",
        f"{'export ' if ts_types else ''}function computeWeightedBase(items{t_any}, weight{t_num}){t_num} {{",
        "  let acc = 0;",
        "  for (const x of items) acc += Math.floor((x * weight * BASE_MULT) / BASE_DIV);",
        "  return acc;",
        "}",
        f"{'export ' if ts_types else ''}function normalizeTag(raw{t_str}){t_str} {{",
        "  return raw.trim().toLowerCase().replace(/[^a-z0-9_-]/g, '_');",
        "}",
    ]
    if not ts_types:
        scoring_lines.append("module.exports = {computeWeightedBase, normalizeTag, BASE_MULT, BASE_DIV};")
    scoring_src = "\n".join(scoring_lines) + "\n"

    audit_lines = [
        f"{'export ' if ts_types else ''}function formatReceiptLine(id{t_str}, region{t_str}, seq{t_num}, score{t_num}, verdict{t_str}){t_str} {{",
        f"  return `{ent}|${{id}}|${{region}}|seq=${{seq}}|score=${{score}}|verdict=${{verdict}}`;",
        "}",
    ]
    if not ts_types:
        audit_lines.append("module.exports = {formatReceiptLine};")
    audit_src = "\n".join(audit_lines) + "\n"

    distractor_a_src = "\n".join([
        f"// Legacy v0 adapter for {spec['family']} (not invoked by orchestrator)",
        f"{'export ' if ts_types else ''}function legacyConvert(raw{t_any}){t_rec} {{",
        *[f"  // legacy migration note {i}" for i in range(1, 20)],
        "  return {legacy: true, raw};",
        "}",
        *([] if ts_types else ["module.exports = {legacyConvert};"]),
    ]) + "\n"

    distractor_b_src = "\n".join([
        f"// Offline diagnostics helpers for {spec['family']}",
        f"{'export ' if ts_types else ''}function dumpStats(rows{t_any}){t_str} {{",
        *[f"  // diagnostic metric description {i}" for i in range(1, 20)],
        "  return String((rows || []).length);",
        "}",
        *([] if ts_types else ["module.exports = {dumpStats};"]),
    ]) + "\n"

    files = {
        entry_file: entry_src,
        intake_file: intake_src,
        finalize_file: finalize_src,
        math_file: scoring_src,
        audit_file: audit_src,
        distractor_a: distractor_a_src,
        distractor_b: distractor_b_src,
    }

    p1_start, p1_end = _find_line_range(intake_src, "async function runPhaseOneIntake", "END_PHASE1_INTAKE")
    p3_start, p3_end = _find_line_range(finalize_src, "async function runPhaseThreeFinalize", "END_PHASE3_FINALIZE")
    line_info = {
        "intake_file": intake_file,
        "finalize_file": finalize_file,
        "math_file": math_file,
        "audit_file": audit_file,
        "p1_range": (p1_start, p1_end),
        "p3_range": (p3_start, p3_end),
    }
    return files, entry_file, line_info


def _build_py_family_repo(spec: dict[str, Any]) -> tuple[dict[str, str], str, dict[str, Any]]:
    pkg = spec["pkg"]
    ent = spec["entity"]
    env_key = spec["env_key"]
    kv_p = spec["kv_prefix"]
    fs_d = spec["fs_dir"]
    host_url = spec["http_host"]
    mult = spec["base_mult"]
    div = spec["div"]
    thresh = spec["threshold"]
    alt_bonus = spec["alt_bonus"]
    entry = spec["entry"]

    init_file = f"{pkg}/__init__.py"
    entry_file = f"{pkg}/orchestrator.py"
    intake_file = f"{pkg}/intake.py"
    finalize_file = f"{pkg}/finalize.py"
    math_file = f"{pkg}/scoring.py"
    audit_file = f"{pkg}/audit_fmt.py"
    distractor_a = f"{pkg}/legacy_adapter.py"
    distractor_b = f"{pkg}/diagnostics.py"

    entry_src = "\n".join([
        "from __future__ import annotations",
        "from .intake import run_phase_one_intake",
        "from .finalize import run_phase_three_finalize",
        "",
        f"FAMILY_TAG = {spec['family']!r}",
        "",
        f"def {entry}(payload: dict, opts: dict) -> dict:",
        "    phase1_state = run_phase_one_intake(payload, opts)",
        "    # Phase 2 compaction boundary: handover live mutated payload, phase1_state, and completed effects.",
        "    return run_phase_three_finalize(payload, opts, phase1_state)",
    ]) + "\n"

    intake_pad = [
        f"    # [{spec['family']}] intake invariant check #{i}: verify tenant isolation & monotonic sequence."
        for i in range(1, 24)
    ]
    intake_src = "\n".join([
        "from __future__ import annotations",
        "import json",
        "from .scoring import compute_weighted_base, normalize_tag",
        "",
        f"INTAKE_ENV_KEY = {env_key!r}",
        f"INTAKE_KV_PREFIX = {kv_p!r}",
        f"INTAKE_FS_DIR = {fs_d!r}",
        f"INTAKE_ENDPOINT = {host_url + '/evaluate'!r}",
        "",
        "def validate_header_envelope(payload: dict) -> str:",
        *intake_pad[:12],
        "    return normalize_tag(str(payload.get('id', 'unknown')))",
        "",
        "def estimate_dry_run_cost(units: int) -> int:",
        *intake_pad[12:],
        f"    return (units * {mult}) // {div}",
        "",
        "def run_phase_one_intake(payload: dict, opts: dict) -> dict:",
        "    env_region = env_get(INTAKE_ENV_KEY) or 'default'",
        f"    raw_policy = fs_read_text(INTAKE_FS_DIR + '/{ent}_policy.json')",
        "    policy = json.loads(raw_policy)",
        "    prev_seq = kv_get(INTAKE_KV_PREFIX + ':seq:' + payload['id']) or 0",
        "    next_seq = prev_seq + 1",
        "    base_score = compute_weighted_base(payload['items'], policy.get('weight', 1))",
        "    resp = http_request({",
        "        'method': 'POST',",
        "        'url': INTAKE_ENDPOINT,",
        "        'headers': {'content-type': 'application/json', 'x-region': env_region},",
        "        'body': json.dumps({'id': payload['id'], 'seq': next_seq, 'baseScore': base_score}),",
        "    })",
        "    remote = json.loads(resp['body'])",
        "    adjusted = base_score + int(remote.get('delta', 0))",
        "    route_mode = 'escalated' if remote.get('mode') == 'escalate' else 'standard'",
        "    payload['auditTrail'].append(f'p1:{env_region}:seq={next_seq}:mode={route_mode}')",
        "    payload['lastScore'] = adjusted",
        "    kv_set(INTAKE_KV_PREFIX + ':seq:' + payload['id'], next_seq)",
        "    kv_set(INTAKE_KV_PREFIX + ':checkpoint:' + payload['id'], {'adjusted': adjusted, 'routeMode': route_mode, 'envRegion': env_region})",
        "    return {'envRegion': env_region, 'nextSeq': next_seq, 'baseScore': base_score, 'adjusted': adjusted, 'routeMode': route_mode, 'policyCap': policy['cap']}  # END_PHASE1_INTAKE",
    ]) + "\n"

    finalize_pad = [
        f"    # [{spec['family']}] finalize ledger guardrail #{i}: verify checksum & idempotency token."
        for i in range(1, 24)
    ]
    finalize_src = "\n".join([
        "from __future__ import annotations",
        "import json",
        "from .audit_fmt import format_receipt_line",
        "",
        f"FINALIZE_THRESHOLD = {thresh}",
        f"ESCALATION_BONUS = {alt_bonus}",
        f"COMMIT_ENDPOINT = {host_url + '/commit'!r}",
        "",
        "def build_debug_matrix(items: list) -> str:",
        *finalize_pad[:12],
        "    return json.dumps(items or [])",
        "",
        "def compute_fallback_penalty(score: int) -> int:",
        *finalize_pad[12:],
        "    return ESCALATION_BONUS if score > FINALIZE_THRESHOLD else 0",
        "",
        "def run_phase_three_finalize(payload: dict, opts: dict, st: dict) -> dict:",
        f"    ckpt = kv_get('{kv_p}:checkpoint:' + payload['id'])",
        "    bonus = ESCALATION_BONUS if st['routeMode'] == 'escalated' else 0",
        "    capped = min(st['policyCap'], ckpt['adjusted'] + bonus)",
        "    verdict = 'approved' if capped >= FINALIZE_THRESHOLD else 'queued'",
        "    receipt = format_receipt_line(payload['id'], st['envRegion'], st['nextSeq'], capped, verdict)",
        f"    out_path = '{fs_d}/out_' + payload['id'] + '.txt'",
        "    fs_write_text(out_path, receipt)",
        f"    kv_set('{kv_p}:verdict:' + payload['id'], verdict)",
        "    platform_log('INFO', f'commit {payload[\"id\"]} {verdict} {capped}')",
        "    payload['auditTrail'].append(f'p3:{verdict}:final={capped}')",
        "    payload['status'] = verdict",
        "    return {",
        "        'id': payload['id'],",
        "        'verdict': verdict,",
        "        'finalScore': capped,",
        "        'seq': st['nextSeq'],",
        "        'region': st['envRegion'],",
        "        'routeMode': st['routeMode'],",
        "        'auditRef': payload['auditTrail'],",
        "        'outPath': out_path,",
        "    }  # END_PHASE3_FINALIZE",
    ]) + "\n"

    scoring_src = "\n".join([
        f"BASE_MULT = {mult}",
        f"BASE_DIV = {div}",
        "",
        "def compute_weighted_base(items: list[int], weight: int) -> int:",
        "    acc = 0",
        "    for x in items:",
        "        acc += (x * weight * BASE_MULT) // BASE_DIV",
        "    return acc",
        "",
        "def normalize_tag(raw: str) -> str:",
        "    return raw.strip().lower().replace(' ', '_')",
    ]) + "\n"

    audit_src = "\n".join([
        "def format_receipt_line(item_id: str, region: str, seq: int, score: int, verdict: str) -> str:",
        f"    return f'{ent}|{{item_id}}|{{region}}|seq={{seq}}|score={{score}}|verdict={{verdict}}'",
    ]) + "\n"

    distractor_a_src = "\n".join([
        f"# Legacy v0 adapter for {spec['family']} (not invoked by orchestrator)",
        "def legacy_convert(raw: dict) -> dict:",
        *[f"    # legacy migration note {i}" for i in range(1, 20)],
        "    return {'legacy': True, 'raw': raw}",
    ]) + "\n"

    distractor_b_src = "\n".join([
        f"# Offline diagnostics helpers for {spec['family']}",
        "def dump_stats(rows: list) -> str:",
        *[f"    # diagnostic metric description {i}" for i in range(1, 20)],
        "    return str(len(rows or []))",
    ]) + "\n"

    files = {
        init_file: f'"""Package for {spec["family"]}."""\n',
        entry_file: entry_src,
        intake_file: intake_src,
        finalize_file: finalize_src,
        math_file: scoring_src,
        audit_file: audit_src,
        distractor_a: distractor_a_src,
        distractor_b: distractor_b_src,
    }
    # Verify every generated Python file parses cleanly with ast.parse
    for fp, src in files.items():
        ast.parse(src, filename=fp)

    out_p1 = build_python_outline(intake_src, intake_file)
    p1_entry = next(e for e in out_p1["entries"] if e["name"] == "run_phase_one_intake")
    out_p3 = build_python_outline(finalize_src, finalize_file)
    p3_entry = next(e for e in out_p3["entries"] if e["name"] == "run_phase_three_finalize")
    line_info = {
        "intake_file": intake_file,
        "finalize_file": finalize_file,
        "math_file": math_file,
        "audit_file": audit_file,
        "p1_range": (p1_entry["startLine"], p1_entry["endLine"]),
        "p3_range": (p3_entry["startLine"], p3_entry["endLine"]),
    }
    return files, entry_file, line_info


# ---------------------------------------------------------------------------
# Case Construction + Deterministic Ground-Truth Semantics + Live Replay Export
# ---------------------------------------------------------------------------

def _make_tool_call_msg(call_id: str, op: str, args_payload: Any, thinking: str) -> dict[str, Any]:
    return {
        "role": "assistant",
        "content": [{"type": "thinking", "thinking": thinking}],
        "tool_calls": [
            {
                "id": call_id,
                "type": "function",
                "function": {"name": op, "arguments": _json_compact(args_payload)},
            }
        ],
    }


def _build_case_specs_for_family(fam_idx: int, spec: dict[str, Any]) -> list[dict[str, Any]]:
    """Produce 5 cases per family: Pair 1 (0a, 0b), Pair 2 (1a, 1b), and Chained-Handover case 2."""
    ent = spec["entity"]
    thresh = spec["threshold"]
    # Choose items & weights so Pair 1 diverges on HTTP remote delta/mode across threshold,
    # Pair 2 diverges on private initialWorld policy cap / env region + HTTP response,
    # and Case 2 exercises chained 2-hop handover with alias preservation!
    pair1_id = f"{ent}-{fam_idx:02d}-a"
    pair2_id = f"{ent}-{fam_idx:02d}-b"
    chain_id = f"{ent}-{fam_idx:02d}-c"
    w1 = 2 + (fam_idx % 2)
    w2 = 1 + ((fam_idx + 1) % 3)

    # Calculate exact base scores so every counterfactual pair is guaranteed to cross
    # the decision threshold across its observation divergence!
    items_p1 = [80 + fam_idx * 2, 95 + fam_idx, 60 + (fam_idx % 5) * 7]
    items_p2 = [70 + fam_idx * 3, 110 + fam_idx, 50 + (fam_idx % 4) * 9]
    items_c2 = [90 + fam_idx * 2, 85 + fam_idx * 2, 75 + (fam_idx % 3) * 11]

    mult = spec["base_mult"]
    div = spec["div"]
    base_p1 = sum((x * w1 * mult) // div for x in items_p1)
    base_p2 = sum((x * w2 * mult) // div for x in items_p2)
    delta_p1_low = (thresh - 65) - base_p1
    delta_p1_high = (thresh + 55) - base_p1
    delta_p2_high = (thresh + 75) - base_p2

    pair1_group = f"w10-pair:{spec['family']}:p1"
    pair2_group = f"w10-pair:{spec['family']}:p2"

    return [
        # Pair 1A: standard mode, low delta -> queued
        {
            "suffix": "pair1-a",
            "pair_id": pair1_group,
            "pair_variant": "a",
            "payload_id": pair1_id,
            "items": items_p1,
            "env_region": "us-east",
            "policy_weight": w1,
            "policy_cap": thresh + 250,
            "prev_seq": 3 + (fam_idx % 4),
            "remote_delta": delta_p1_low,
            "remote_mode": "standard",
            "use_search": (fam_idx % 2 == 0),
            "object_style_handover": True,
            "chained_handover": False,
        },
        # Pair 1B: IDENTICAL public prompt & pre-HTTP prefix; HTTP returns escalate + positive delta -> approved!
        {
            "suffix": "pair1-b",
            "pair_id": pair1_group,
            "pair_variant": "b",
            "payload_id": pair1_id,
            "items": items_p1,
            "env_region": "us-east",
            "policy_weight": w1,
            "policy_cap": thresh + 250,
            "prev_seq": 3 + (fam_idx % 4),
            "remote_delta": delta_p1_high,
            "remote_mode": "escalate",
            "use_search": (fam_idx % 2 == 0),
            "object_style_handover": True,
            "chained_handover": False,
        },
        # Pair 2A: private initialWorld env_region='eu-west', high cap, escalate -> approved
        {
            "suffix": "pair2-a",
            "pair_id": pair2_group,
            "pair_variant": "a",
            "payload_id": pair2_id,
            "items": items_p2,
            "env_region": "eu-west",
            "policy_weight": w2,
            "policy_cap": thresh + 300,
            "prev_seq": 10 + fam_idx,
            "remote_delta": delta_p2_high,
            "remote_mode": "escalate",
            "use_search": (fam_idx % 2 == 1),
            "object_style_handover": False,
            "chained_handover": False,
        },
        # Pair 2B: IDENTICAL public prompt; private initialWorld policy_cap caps finalScore below threshold -> queued!
        {
            "suffix": "pair2-b",
            "pair_id": pair2_group,
            "pair_variant": "b",
            "payload_id": pair2_id,
            "items": items_p2,
            "env_region": "eu-west",
            "policy_weight": w2,
            "policy_cap": thresh - 35,
            "prev_seq": 10 + fam_idx,
            "remote_delta": delta_p2_high,
            "remote_mode": "escalate",
            "use_search": (fam_idx % 2 == 1),
            "object_style_handover": False,
            "chained_handover": False,
        },
        # Case 2: Chained 2-hop handover (Phase 1 -> Handover #1 -> verify KV -> Handover #2 -> Phase 3 commit)
        {
            "suffix": "chained",
            "pair_id": None,
            "pair_variant": None,
            "payload_id": chain_id,
            "items": items_c2,
            "env_region": "ap-south",
            "policy_weight": 2,
            "policy_cap": thresh + 400,
            "prev_seq": 20 + fam_idx,
            "remote_delta": 95,
            "remote_mode": "escalate",
            "use_search": True,
            "object_style_handover": True,
            "chained_handover": True,
        },
    ]


def _build_and_replay_task(
    bridge: Bridge,
    *,
    is_py: bool,
    spec: dict[str, Any],
    files: dict[str, str],
    entry_file: str,
    line_info: dict[str, Any],
    case: dict[str, Any],
) -> dict[str, Any]:
    lang = "py" if is_py else spec["lang"]
    fam = spec["family"]
    ent = spec["entity"]
    env_key = spec["env_key"]
    kv_p = spec["kv_prefix"]
    fs_d = spec["fs_dir"]
    host_url = spec["http_host"]
    mult = spec["base_mult"]
    div = spec["div"]
    thresh = spec["threshold"]
    alt_bonus = spec["alt_bonus"]
    entry = spec["entry"]

    task_id = f"{fam}-{case['suffix']}"
    pid = case["payload_id"]
    items = list(case["items"])
    env_region = case["env_region"]
    weight = case["policy_weight"]
    policy_cap = case["policy_cap"]
    prev_seq = case["prev_seq"]
    next_seq = prev_seq + 1
    remote_delta = case["remote_delta"]
    remote_mode = case["remote_mode"]

    base_score = sum((x * weight * mult) // div for x in items)
    adjusted = base_score + remote_delta
    route_mode = "escalated" if remote_mode == "escalate" else "standard"
    bonus = alt_bonus if route_mode == "escalated" else 0
    final_score = min(policy_cap, adjusted + bonus)
    verdict = "approved" if final_score >= thresh else "queued"
    receipt = f"{ent}|{pid}|{env_region}|seq={next_seq}|score={final_score}|verdict={verdict}"
    out_path = f"{fs_d}/out_{pid}.txt"
    policy_path = f"{fs_d}/{ent}_policy.json"
    policy_json = _json_compact({"weight": weight, "cap": policy_cap})

    audit_p1 = f"p1:{env_region}:seq={next_seq}:mode={route_mode}"
    audit_p3 = f"p3:{verdict}:final={final_score}"

    initial_args = [{"id": pid, "items": items, "auditTrail": [], "lastScore": 0, "status": "pending"}, {"strict": True}]
    final_payload = {"id": pid, "items": items, "auditTrail": [audit_p1, audit_p3], "lastScore": adjusted, "status": verdict}
    alias_tag = {"$py": "ref", "path": "/arguments/0/auditTrail"} if is_py else {"$js": "ref", "path": "/arguments/0/auditTrail"}
    final_value = {
        "id": pid,
        "verdict": verdict,
        "finalScore": final_score,
        "seq": next_seq,
        "region": env_region,
        "routeMode": route_mode,
        "auditRef": alias_tag,
        "outPath": out_path,
    }

    http_req_body = _json_compact({"id": pid, "seq": next_seq, "baseScore": base_score})
    http_resp_body = _json_compact({"delta": remote_delta, "mode": remote_mode})

    if is_py:
        http_call_args = [
            {
                "method": "POST",
                "url": f"{host_url}/evaluate",
                "headers": {"content-type": "application/json", "x-region": env_region},
                "body": http_req_body,
            }
        ]
        http_call_res = {"status": 200, "url": f"{host_url}/evaluate", "headers": {"content-type": "application/json"}, "body": http_resp_body}
        log_op = "platform.log"
        log_args = ["INFO", f"commit {pid} {verdict} {final_score}"]
        log_res: Any = None
    else:
        http_call_args = [
            f"{host_url}/evaluate",
            "POST",
            {"content-type": "application/json", "x-region": env_region},
            http_req_body,
        ]
        http_call_res = {"status": 200, "url": f"{host_url}/evaluate", "headers": {"content-type": "application/json"}, "body": http_resp_body}
        log_op = "platform.console.log"
        log_args = ["commit", pid, verdict, final_score]
        log_res = {"$js": "undefined"}

    initial_world = {
        "fs": {policy_path: policy_json},
        "kv": {f"{kv_p}:seq:{pid}": prev_seq},
        "env": {env_key: env_region},
    }
    expected_final_world = {
        "fs": {policy_path: policy_json, out_path: receipt},
        "kv": {
            f"{kv_p}:seq:{pid}": next_seq,
            f"{kv_p}:checkpoint:{pid}": {"adjusted": adjusted, "routeMode": route_mode, "envRegion": env_region},
            f"{kv_p}:verdict:{pid}": verdict,
        },
    }

    task_obj: dict[str, Any] = {
        "id": task_id,
        "family": fam,
        "language": lang,
        "files": files,
        "entryFile": entry_file,
        "entry": entry,
        "args": initial_args,
        "enableHandover": True,
        "enableCodeSearch": True,
        "worldMode": "stateful",
        "initialWorld": initial_world,
        "expectedFinalWorld": expected_final_world,
        "declaredTools": ["http.request", log_op],
        "expectedOutcome": {
            "kind": "return",
            "arguments": [final_payload, {"strict": True}],
            "value": final_value,
        },
        "fixture": {
            "calls": [
                {"operation": "http.request", "arguments": http_call_args, "status": "fulfilled", "result": http_call_res},
                {"operation": log_op, "arguments": log_args, "status": "fulfilled", "result": log_res},
            ]
        },
    }

    intake_file = line_info["intake_file"]
    finalize_file = line_info["finalize_file"]
    math_file = line_info["math_file"]
    audit_file = line_info["audit_file"]
    p1_s, p1_e = line_info["p1_range"]
    p3_s, p3_e = line_info["p3_range"]

    # Build deterministic 3-phase assistant action script (purely causal: NO future observation referenced before observed!)
    phase1_actions: list[dict[str, Any]] = []
    if case["use_search"]:
        phase1_actions.append(
            _make_tool_call_msg(
                "call_nav_1",
                "code.search",
                {"arguments": [{"query": "run_phase_one_intake" if is_py else "runPhaseOneIntake"}]},
                f"Locate Phase 1 intake entry across {fam} before loading code.",
            )
        )
    else:
        phase1_actions.append(
            _make_tool_call_msg(
                "call_nav_1",
                "code.list",
                {"arguments": [{"prefix": spec["pkg"] if is_py else spec["dir"], "includeSymbols": True}]},
                f"List repository modules in {fam} to plan minimal outline/import loads.",
            )
        )

    phase1_actions.append(
        _make_tool_call_msg(
            "call_outline_1",
            "code.load",
            {
                "arguments": [
                    {"path": intake_file, "mode": "imports"},
                    {"path": intake_file, "mode": "outline"},
                ]
            },
            f"Inspect imports and compact structural outline of {intake_file} to get exact line bounds without loading unused helpers.",
        )
    )
    phase1_actions.append(
        _make_tool_call_msg(
            "call_range_1",
            "code.load",
            {
                "arguments": [
                    {"path": intake_file, "mode": "range", "startLine": p1_s, "endLine": p1_e},
                    {"path": math_file, "mode": "file"},
                ]
            },
            f"Load only Phase 1 body ({intake_file} L{p1_s}-L{p1_e}) and small scoring helper {math_file}.",
        )
    )
    phase1_actions.append(
        _make_tool_call_msg(
            "call_env_1",
            "env.get",
            {"arguments": [env_key]},
            f"Read environment variable {env_key} for Phase 1 intake.",
        )
    )
    phase1_actions.append(
        _make_tool_call_msg(
            "call_fs_1",
            "fs.readText",
            {"arguments": [policy_path]},
            f"env_region={env_region!r}; read policy JSON from {policy_path}.",
        )
    )
    phase1_actions.append(
        _make_tool_call_msg(
            "call_kv_1",
            "kv.get",
            {"arguments": [f"{kv_p}:seq:{pid}"]},
            f"Policy weight={weight}, cap={policy_cap}; read previous sequence counter {kv_p}:seq:{pid}.",
        )
    )
    phase1_actions.append(
        _make_tool_call_msg(
            "call_http_1",
            "http.request",
            {"arguments": http_call_args},
            f"prev_seq={prev_seq} -> next_seq={next_seq}; baseScore={base_score}; POST evaluation payload to {host_url}/evaluate.",
        )
    )
    phase1_actions.append(
        _make_tool_call_msg(
            "call_kv_2",
            "kv.set",
            {"arguments": [f"{kv_p}:seq:{pid}", next_seq]},
            f"HTTP returned delta={remote_delta}, mode={remote_mode!r} -> adjusted={adjusted}, routeMode={route_mode!r}. Mutate payload.auditTrail and persist seq={next_seq}.",
        )
    )
    phase1_actions.append(
        _make_tool_call_msg(
            "call_kv_3",
            "kv.set",
            {"arguments": [f"{kv_p}:checkpoint:{pid}", {"adjusted": adjusted, "routeMode": route_mode, "envRegion": env_region}]},
            f"Persist Phase 1 checkpoint under {kv_p}:checkpoint:{pid} before compacting context.",
        )
    )

    # Phase 2: Mid-episode context.handover carrying full live state & preloading Phase 3 slices
    handover_state_1 = "\n".join([
        f"- Active call stack: {entry}({pid}) -> finished Phase 1 intake, entering Phase 3 finalize.",
        f"- Live mutated input args[0] (payload): id={pid!r}, items={items}, auditTrail=[{audit_p1!r}], lastScore={adjusted}, status='pending'.",
        "- Live input args[1] (opts): {'strict': True}.",
        f"- Live phase1State: envRegion={env_region!r}, nextSeq={next_seq}, baseScore={base_score}, adjusted={adjusted}, routeMode={route_mode!r}, policyCap={policy_cap}.",
        f"- Completed external effects (DO NOT REPEAT): env.get({env_key!r}), fs.readText({policy_path!r}), kv.get('{kv_p}:seq:{pid}'), http.request POST {host_url}/evaluate (returned delta={remote_delta}, mode={remote_mode!r}), kv.set('{kv_p}:seq:{pid}', {next_seq}), kv.set('{kv_p}:checkpoint:{pid}', ...).",
        f"- Exact next step: read {kv_p}:checkpoint:{pid}, compute bonus & capped score against threshold, write receipt to {out_path}, set {kv_p}:verdict:{pid}, emit {log_op}, mutate payload.auditTrail & payload.status, and return final completion with auditRef aliased to /arguments/0/auditTrail.",
    ])
    handover_load_1 = [
        {"path": finalize_file, "mode": "outline"},
        {"path": finalize_file, "mode": "range", "startLine": p3_s, "endLine": p3_e},
        {"path": audit_file, "mode": "file"},
    ]
    ho_payload_1 = {"state": handover_state_1, "load": handover_load_1, "drop_previous_code": True}
    ho_args_1 = ho_payload_1 if case["object_style_handover"] else {"arguments": [ho_payload_1]}
    handover_msg_1 = _make_tool_call_msg(
        "call_handover_1",
        "context.handover",
        ho_args_1,
        f"Phase 1 intake and KV checkpoint are complete. Compact context via context.handover and preload {finalize_file} L{p3_s}-L{p3_e} + {audit_file}.",
    )

    # Phase 3 actions (fresh window continuation!)
    phase3_actions: list[dict[str, Any]] = [
        _make_tool_call_msg(
            "call_p3_kv_get",
            "kv.get",
            {"arguments": [f"{kv_p}:checkpoint:{pid}"]},
            f"Resume Phase 3 from handover checkpoint: verify persisted KV checkpoint {kv_p}:checkpoint:{pid}.",
        )
    ]

    if case["chained_handover"]:
        ho_state_2 = "\n".join([
            f"- Chained Handover #2: verified KV checkpoint adjusted={adjusted}, routeMode={route_mode!r}, envRegion={env_region!r}.",
            f"- Computed bonus={bonus}, finalScore=min({policy_cap}, {adjusted}+{bonus})={final_score}, verdict={verdict!r}.",
            f"- Live mutated payload: id={pid!r}, items={items}, auditTrail=[{audit_p1!r}], lastScore={adjusted}, status='pending'.",
            f"- Next step: write receipt {receipt!r} to {out_path}, kv.set('{kv_p}:verdict:{pid}', {verdict!r}), log commit via {log_op}, append {audit_p3!r} to payload.auditTrail, set status={verdict!r}, and complete with auditRef aliased to /arguments/0/auditTrail.",
        ])
        phase3_actions.append(
            _make_tool_call_msg(
                "call_handover_2",
                "context.handover",
                {"state": ho_state_2, "load": [{"path": audit_file, "mode": "file"}], "drop_previous_code": True},
                "Checkpoint verified; perform second chained handover before committing final writes.",
            )
        )

    phase3_actions.extend([
        _make_tool_call_msg(
            "call_p3_fs_write",
            "fs.writeText",
            {"arguments": [out_path, receipt]},
            f"Checkpoint adjusted={adjusted}, bonus={bonus}, capped={final_score} vs threshold={thresh} -> verdict={verdict!r}. Write receipt to {out_path}.",
        ),
        _make_tool_call_msg(
            "call_p3_kv_verdict",
            "kv.set",
            {"arguments": [f"{kv_p}:verdict:{pid}", verdict]},
            f"Persist final verdict {verdict!r} under {kv_p}:verdict:{pid}.",
        ),
        _make_tool_call_msg(
            "call_p3_log",
            log_op,
            {"arguments": log_args},
            f"Emit final commit log via {log_op} for {pid} ({verdict}, {final_score}).",
        ),
        {
            "role": "assistant",
            "content": [
                {
                    "type": "thinking",
                    "thinking": (
                        f"All external effects and stateful world mutations complete. "
                        f"payload.auditTrail=[{audit_p1!r}, {audit_p3!r}], payload.status={verdict!r}, "
                        f"auditRef aliases /arguments/0/auditTrail."
                    ),
                },
                {
                    "type": "text",
                    "text": "```json\n"
                    + _json_compact({
                        "type": "complete",
                        "kind": "return",
                        "arguments": [final_payload, {"strict": True}],
                        "value": final_value,
                    })
                    + "\n```",
                },
            ],
        },
    ])

    all_actions = [*phase1_actions, handover_msg_1, *phase3_actions]

    def _run_once() -> tuple[list[dict[str, Any]], list[list[dict[str, Any]]], dict[str, Any], list[dict[str, Any]]]:
        started = bridge.request("start", task=task_obj)
        sid = started["sessionId"]
        initial_msgs = copy.deepcopy(started["messages"])
        linear_msgs = copy.deepcopy(initial_msgs)
        segments: list[list[dict[str, Any]]] = []
        active_seg = copy.deepcopy(initial_msgs)
        compacted_snapshots: list[dict[str, Any]] = []
        grade: dict[str, Any] = {}
        try:
            gen_tok = 0
            for act in all_actions:
                gen_tok += 10
                linear_msgs.append(copy.deepcopy(act))
                active_seg.append(copy.deepcopy(act))
                resp = bridge.request("step", sessionId=sid, action=act, generatedTokens=gen_tok)
                obs_list = resp.get("messages") or []
                linear_msgs.extend(copy.deepcopy(obs_list))
                if resp.get("compacted"):
                    segments.append(active_seg)
                    compacted_msgs = copy.deepcopy(resp["compactedMessages"])
                    compacted_snapshots.append({
                        "handoverCount": resp.get("handoverCount"),
                        "compactedMessages": compacted_msgs,
                    })
                    # Also append handover continuation user message to linear transcript for clean reading
                    linear_msgs.append(copy.deepcopy(compacted_msgs[-1]))
                    active_seg = compacted_msgs
                else:
                    active_seg.extend(copy.deepcopy(obs_list))
                if resp.get("done"):
                    grade = resp["grade"]
                    break
            segments.append(active_seg)
            if not grade:
                grade = bridge.request("grade", sessionId=sid, totalGeneratedTokens=gen_tok)
            return linear_msgs, segments, grade, compacted_snapshots
        finally:
            bridge.request("close", sessionId=sid)

    # 2x independent live bridge replay verification!
    linear_1, segments_1, grade_1, snaps_1 = _run_once()
    linear_2, segments_2, grade_2, snaps_2 = _run_once()

    if not (grade_1.get("success") and grade_2.get("success")):
        raise AssertionError(f"{task_id}: live bridge replay failed: g1={grade_1}, g2={grade_2}")
    if linear_1 != linear_2 or segments_1 != segments_2 or snaps_1 != snaps_2:
        raise AssertionError(f"{task_id}: non-deterministic 2x live bridge replay")
    expected_ho = 2 if case["chained_handover"] else 1
    if grade_1.get("handoverCount") != expected_ho:
        raise AssertionError(f"{task_id}: expected handoverCount={expected_ho}, got {grade_1.get('handoverCount')}")

    # Compute exact sourceHash matching JS / Python conventions
    if is_py:
        source_hash = normalized_multifile_source_hash(files, entry_file)
        schema = TINKER_PY_EXECUTION_SCHEMA
    else:
        source_hash = _js_codebase_source_hash(files, entry_file, entry)
        schema = "readable-js-execution/1"

    # Compute cl100k_base token stats
    initial_prefix: list[dict[str, Any]] = []
    for m in linear_1:
        if m.get("role") == "assistant":
            break
        initial_prefix.append(m)
    initial_prompt_tokens = _count_tokens(_json_compact(initial_prefix))
    linear_context_tokens = _count_tokens(_json_compact(linear_1))
    seg_tokens = [_count_tokens(_json_compact(seg)) for seg in segments_1]
    total_context_tokens = max(linear_context_tokens, max(seg_tokens))
    max_turn_tokens = max(
        (_count_tokens(_message_text_for_tokens(m)) for m in linear_1 if m.get("role") == "assistant"),
        default=0,
    )

    if initial_prompt_tokens > MAX_INITIAL_PROMPT_TOKENS:
        raise AssertionError(f"{task_id}: initialPromptTokens {initial_prompt_tokens} > {MAX_INITIAL_PROMPT_TOKENS}")
    if total_context_tokens > MAX_TOTAL_CONTEXT_TOKENS:
        raise AssertionError(f"{task_id}: totalContextTokens {total_context_tokens} > {MAX_TOTAL_CONTEXT_TOKENS}")
    if max_turn_tokens > MAX_TURN_TOKENS:
        raise AssertionError(f"{task_id}: maxTurnTokens {max_turn_tokens} > {MAX_TURN_TOKENS}")

    split_component = _sha256_text(f"wave10-handover-component:{fam}")[:32]
    handover_segments_meta: dict[str, Any] = {
        f"segment{idx}": seg for idx, seg in enumerate(segments_1)
    }
    features = [
        "multifile-codebase",
        "code-outline-load",
        "code-imports-load",
        "context-handover-compaction",
        "stateful-virtual-world",
        "alias-preservation",
        "effectful-http-io",
    ]
    if case["chained_handover"]:
        features.append("chained-handover")
    if case["pair_id"]:
        features.append("counterfactual-causal-pair")

    return {
        "schema": schema,
        "id": task_id,
        "family": fam,
        "sourceHash": source_hash,
        "split_component": split_component,
        "language": lang,
        "task": task_obj,
        "messages": linear_1,
        "metadata": {
            "wave": "wave10-handover",
            "tier": 5 if case["chained_handover"] else 4,
            "features": sorted(set(features)),
            "multifile": True,
            "fileCount": len(files),
            "entryFile": entry_file,
            "enableHandover": True,
            "handoverCount": expected_ho,
            "handoverStyle": "object" if case["object_style_handover"] else "wrapped-array",
            "counterfactualPairId": case["pair_id"],
            "counterfactualVariant": case["pair_variant"],
            "externalCalls": int(grade_1.get("externalCalls", 0)),
            "worldCalls": int(grade_1.get("worldCalls", 0)),
            "codeLoadCalls": int(grade_1.get("codeLoadCalls", 0)),
            "codeLoadBytes": int(grade_1.get("codeLoadBytes", 0)),
            "initialPromptTokens": initial_prompt_tokens,
            "totalContextTokens": total_context_tokens,
            "linearContextTokens": linear_context_tokens,
            "segmentContextTokens": seg_tokens,
            "maxTurnTokens": max_turn_tokens,
            "tokenizer": "cl100k_base",
            "liveBridge2xVerified": True,
            "handoverSegments": handover_segments_meta,
        },
    }


# ---------------------------------------------------------------------------
# Causal Pair & 5-Axis Zero-Leakage Audits
# ---------------------------------------------------------------------------

def _verify_causal_pairs(rows: list[dict[str, Any]]) -> dict[str, Any]:
    by_pair: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        pid = row["metadata"].get("counterfactualPairId")
        if pid:
            by_pair.setdefault(pid, []).append(row)

    checked_pairs = 0
    for pid, members in sorted(by_pair.items()):
        if len(members) != 2:
            raise AssertionError(f"Pair {pid} expected 2 tasks, found {len(members)}")
        left, right = sorted(members, key=lambda r: r["id"])
        l_msgs, r_msgs = left["messages"], right["messages"]
        l_pref = next(i for i, m in enumerate(l_msgs) if m.get("role") == "assistant")
        r_pref = next(i for i, m in enumerate(r_msgs) if m.get("role") == "assistant")
        if l_pref != r_pref or l_msgs[:l_pref] != r_msgs[:r_pref]:
            raise AssertionError(f"Causal pair {pid} public initial prompts differ!")

        # Locate first differing observation
        div_idx = None
        for idx in range(l_pref, min(len(l_msgs), len(r_msgs))):
            if l_msgs[idx] != r_msgs[idx]:
                div_idx = idx
                break
        if div_idx is None:
            raise AssertionError(f"Causal pair {pid} never diverged!")
        if l_msgs[div_idx].get("role") != "tool" or r_msgs[div_idx].get("role") != "tool":
            raise AssertionError(
                f"Causal pair {pid} diverged at non-observation index {div_idx} "
                f"(roles: {l_msgs[div_idx].get('role')}, {r_msgs[div_idx].get('role')})!"
            )
        if l_msgs[-1] == r_msgs[-1]:
            raise AssertionError(f"Causal pair {pid} ended with identical final completions!")
        checked_pairs += 1

    return {"totalPairs": checked_pairs, "allCausalPrefixInvariant": True}


def _collect_forbidden_sets(
    realexec_benchmark: Path,
    realexec_manifest: Path,
    stage8_manifest: Path,
) -> dict[str, set[str]]:
    forbidden: dict[str, set[str]] = {
        "ids": set(),
        "families": set(),
        "sourceHashes": set(),
        "split_components": set(),
        "fileContentSha256": set(),
    }
    if realexec_benchmark.exists():
        with realexec_benchmark.open("r", encoding="utf-8") as fh:
            for line in fh:
                if not line.strip():
                    continue
                row = json.loads(line)
                if isinstance(row.get("id"), str):
                    forbidden["ids"].add(row["id"])
                if isinstance(row.get("family"), str):
                    forbidden["families"].add(row["family"])
                if isinstance(row.get("sourceHash"), str):
                    forbidden["sourceHashes"].add(row["sourceHash"])
                if isinstance(row.get("split_component"), str):
                    forbidden["split_components"].add(row["split_component"])
                t = row.get("task") or {}
                if isinstance(t.get("source"), str):
                    forbidden["fileContentSha256"].add(_sha256_text(t["source"]))
                if isinstance(t.get("files"), dict):
                    for content in t["files"].values():
                        if isinstance(content, str):
                            forbidden["fileContentSha256"].add(_sha256_text(content))

    if realexec_manifest.exists():
        m = json.loads(realexec_manifest.read_text(encoding="utf-8"))
        for tr in (m.get("tracks") or {}).values():
            for pid in tr.get("pair_ids") or []:
                if isinstance(pid, str):
                    forbidden["families"].add(pid)
        for key in ("task_ids", "ids"):
            for tid in m.get(key) or []:
                if isinstance(tid, str):
                    forbidden["ids"].add(tid)

    if stage8_manifest.exists():
        s8 = json.loads(stage8_manifest.read_text(encoding="utf-8"))
        splits = s8.get("splits", s8)
        if isinstance(splits, dict):
            for split_ids in splits.values():
                if isinstance(split_ids, list):
                    for tid in split_ids:
                        if isinstance(tid, str):
                            forbidden["ids"].add(tid)
    return forbidden


def _run_five_axis_leakage_audit(rows: list[dict[str, Any]], forbidden: dict[str, set[str]]) -> dict[str, Any]:
    overlaps: dict[str, list[str]] = {
        "id": [],
        "family": [],
        "sourceHash": [],
        "split_component": [],
        "fileContentSha256": [],
    }
    for row in rows:
        if row["id"] in forbidden["ids"]:
            overlaps["id"].append(row["id"])
        if row["family"] in forbidden["families"]:
            overlaps["family"].append(row["family"])
        if row["sourceHash"] in forbidden["sourceHashes"]:
            overlaps["sourceHash"].append(row["sourceHash"])
        if row["split_component"] in forbidden["split_components"]:
            overlaps["split_component"].append(row["split_component"])
        files = (row.get("task") or {}).get("files") or {}
        for fp, content in files.items():
            h = _sha256_text(content)
            if h in forbidden["fileContentSha256"]:
                overlaps["fileContentSha256"].append(f"{row['id']}:{fp}")

    zero_leakage = all(len(v) == 0 for v in overlaps.values())
    if not zero_leakage:
        raise AssertionError(f"5-axis leakage audit FAILED: {overlaps}")
    return {
        "zeroLeakage": True,
        "axes": {k: {"overlapCount": len(v)} for k, v in overlaps.items()},
        "referenceCounts": {k: len(v) for k, v in forbidden.items()},
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR)
    parser.add_argument("--copy-to", type=Path, default=DEFAULT_MAIN_COPY_DIR)
    parser.add_argument("--skip-copy", action="store_true")
    args = parser.parse_args(argv)

    forbidden = _collect_forbidden_sets(
        DEFAULT_REALEXEC_BENCHMARK,
        DEFAULT_REALEXEC_MANIFEST,
        DEFAULT_STAGE8_MANIFEST,
    )

    rows: list[dict[str, Any]] = []
    with Bridge(_REPO_ROOT, timeout=45) as bridge:
        # Build & 2x live-verify 90 JS/TS tasks across 18 families
        for fam_idx, spec in enumerate(JS_FAMILIES):
            files, entry_file, line_info = _build_js_family_repo(spec)
            for case in _build_case_specs_for_family(fam_idx, spec):
                row = _build_and_replay_task(
                    bridge,
                    is_py=False,
                    spec=spec,
                    files=files,
                    entry_file=entry_file,
                    line_info=line_info,
                    case=case,
                )
                rows.append(row)

        # Build & 2x live-verify 90 Python tasks across 18 families
        for fam_idx, spec in enumerate(PY_FAMILIES):
            files, entry_file, line_info = _build_py_family_repo(spec)
            for case in _build_case_specs_for_family(fam_idx, spec):
                row = _build_and_replay_task(
                    bridge,
                    is_py=True,
                    spec=spec,
                    files=files,
                    entry_file=entry_file,
                    line_info=line_info,
                    case=case,
                )
                rows.append(row)

    causal_audit = _verify_causal_pairs(rows)
    leakage_audit = _run_five_axis_leakage_audit(rows, forbidden)

    js_rows = [r for r in rows if r["language"] in ("js", "ts")]
    ts_rows = [r for r in rows if r["language"] == "ts"]
    js_only_rows = [r for r in rows if r["language"] == "js"]
    py_rows = [r for r in rows if r["language"] == "py"]
    chained_rows = [r for r in rows if r["metadata"]["handoverCount"] >= 2]

    init_toks = sorted(r["metadata"]["initialPromptTokens"] for r in rows)
    ctx_toks = sorted(r["metadata"]["totalContextTokens"] for r in rows)
    turn_toks = sorted(r["metadata"]["maxTurnTokens"] for r in rows)

    audit = {
        "schema": "wave10-handover-audit/1",
        "totalTasks": len(rows),
        "uniqueIds": len({r["id"] for r in rows}),
        "uniqueFamilies": len({r["family"] for r in rows}),
        "uniqueSourceHashes": len({r["sourceHash"] for r in rows}),
        "languageBreakdown": {
            "js_ts_total": len(js_rows),
            "ts": len(ts_rows),
            "js": len(js_only_rows),
            "py": len(py_rows),
        },
        "familiesByLanguage": {
            "js_ts": len({r["family"] for r in js_rows}),
            "py": len({r["family"] for r in py_rows}),
        },
        "handoverBreakdown": {
            "singleHandoverTasks": len(rows) - len(chained_rows),
            "chainedHandoverTasks": len(chained_rows),
            "objectStyleTasks": sum(1 for r in rows if r["metadata"]["handoverStyle"] == "object"),
            "wrappedArrayStyleTasks": sum(1 for r in rows if r["metadata"]["handoverStyle"] == "wrapped-array"),
        },
        "counterfactualCausalPairs": causal_audit,
        "liveBridge2xReplay": {
            "verifiedTasks": len(rows),
            "totalTasks": len(rows),
            "passRate": 1.0,
        },
        "tokenBudgetsCl100kBase": {
            "limits": {
                "initialPromptTokens": MAX_INITIAL_PROMPT_TOKENS,
                "totalContextTokens": MAX_TOTAL_CONTEXT_TOKENS,
                "maxTurnTokens": MAX_TURN_TOKENS,
            },
            "initialPromptTokens": {"min": init_toks[0], "p50": init_toks[len(init_toks) // 2], "max": init_toks[-1]},
            "totalContextTokens": {"min": ctx_toks[0], "p50": ctx_toks[len(ctx_toks) // 2], "max": ctx_toks[-1]},
            "maxTurnTokens": {"min": turn_toks[0], "p50": turn_toks[len(turn_toks) // 2], "max": turn_toks[-1]},
            "allWithinBudget": True,
        },
        "fiveAxisLeakageAudit": leakage_audit,
    }

    out_dir = args.out_dir.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    tasks_path = out_dir / "tasks.jsonl"
    audit_path = out_dir / "audit.json"
    tasks_path.write_text("\n".join(_json_compact(r) for r in rows) + "\n", encoding="utf-8")
    audit_path.write_text(json.dumps(audit, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    if not args.skip_copy and args.copy_to is not None:
        dst_dir = args.copy_to.resolve()
        if dst_dir != out_dir:
            dst_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(tasks_path, dst_dir / "tasks.jsonl")
            shutil.copy2(audit_path, dst_dir / "audit.json")

    print(json.dumps(audit, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
