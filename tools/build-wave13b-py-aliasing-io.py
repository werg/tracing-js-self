#!/usr/bin/env python3
"""Wave 13B — Move #1B + #4: Multi-File Python code.load + Stateful External I/O + $ref Aliasing Counterfactuals.

Generates 80 verified Python tasks across 20 brand-new families (40 causal pairs):
  - Part A (40 tasks, 10 families, 20 pairs):
    Multi-file Python codebases (14-26 files, ~15K-35K chars) exercising `code.load`
    (with parallel batched `code.load` turns!), `code.search`/`code.list`, and strict
    canonical external I/O (`http.request`, `shell.exec`, `env.get`, `fs.readText`,
    `fs.writeText`, `kv_get`, `kv_set`) including exact `json.dumps` serialization
    counterfactuals (default `", "`/`": "` spacing vs `separators=(",",":")` + `sort_keys=True`).
  - Part B (40 tasks, 10 families, 20 pairs):
    Deep Python `$ref` aliasing & mutation counterfactuals:
      * 6 single-file families (24 tasks, 12 pairs): direct alias vs copy, in-place
        slice assignment & sort vs rebind, shallow copy vs deepcopy, shared DAG nodes,
        default-mutable shared accumulator, list-multiply & dict.fromkeys aliasing.
      * 3 multi-file + I/O aliasing families (12 tasks, 6 pairs): cross-module mutation
        returning `$ref` alias vs copy alongside `http.request`/`fs.readText`/`kv_set`/`env.get`.
      * 1 multi-file stateful-world + `context.handover` post-handover alias-preservation
        family (4 tasks, 2 pairs, `enableHandover=True`, live `create_python_session` verified!).

Every task is live-verified via `export_python_example()` (or `create_python_session` for
stateful-world handover tasks) with full replay verification.
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
from pathlib import Path
import sys
import urllib.request
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[1]
_TRAINING_DIR = str(_REPO_ROOT / "training")
if _TRAINING_DIR not in sys.path:
    sys.path.insert(0, _TRAINING_DIR)

from tinker_py.codec import encode_readable  # noqa: E402
from tinker_py.execution import (  # noqa: E402
    TINKER_PY_EXECUTION_SCHEMA,
    create_python_session,
    export_python_example,
    initial_messages,
    prepare_python_task,
)

DEFAULT_OUT = _REPO_ROOT / "runs" / "wave13b-targeted-bottlenecks" / "py-aliasing-io.jsonl"


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _json_compact(val: Any) -> str:
    return json.dumps(val, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _urllib_headers(headers: dict[str, str]) -> dict[str, str]:
    """Match urllib.request.Request.header_items() capitalization."""
    req = urllib.request.Request("https://example.invalid", headers=headers)
    return {str(k): str(v) for k, v in req.header_items()}


def _make_py_padding_modules(pkg: str, count: int, domain_words: list[str], extra_lines: int = 18) -> dict[str, str]:
    """Generate realistic domain helper modules to reach 15K-35K chars across 14-26 files."""
    files: dict[str, str] = {}
    for i in range(1, count + 1):
        word = domain_words[(i - 1) % len(domain_words)]
        mod_path = f"{pkg}/adapters/{word}_{i}.py"
        lines = [
            f'"""Domain adapter module {word}_{i} for {pkg}."""',
            "",
            f"DEFAULT_{word.upper()}_{i} = {{",
            f'    "module": "{word}_{i}",',
            f'    "weight": {i * 7},',
            f'    "retries": {(i % 3) + 1},',
            f'    "tags": ["{word}", "v{i}", "stable"],',
            "}",
            "",
            f"def normalize_{word}_{i}(record: dict) -> dict:",
            f'    """Normalize fields for {word}_{i} pipeline records."""',
            f'    out = dict(record)',
            f'    out["adapter"] = "{word}_{i}"',
            f'    out["weight"] = DEFAULT_{word.upper()}_{i}["weight"]',
            f'    return out',
            "",
            f"def summarize_{word}_{i}(items: list) -> str:",
            f'    """Produce deterministic summary string for diagnostics."""',
            f'    return f"{word}_{i}:count={{len(items)}}:w={{DEFAULT_{word.upper()}_{i}[\'weight\']}}"',
        ]
        for k in range(extra_lines):
            lines.append(f'SCHEMA_FIELD_{i}_{k} = ("{word}_col_{k}", "str", {k * 3 + i})')
        files[mod_path] = "\n".join(lines) + "\n"
    return files


# ============================================================================
# PART A: 10 MULTI-FILE PYTHON CODE.LOAD + STATEFUL EXTERNAL I/O + JSON.DUMPS
# (4 tasks = 2 causal pairs per family => 40 tasks, 10 families, 20 pairs)
# ============================================================================

def build_part_a_multifile_io_tasks() -> list[dict[str, Any]]:
    tasks: list[dict[str, Any]] = []

    domains = [
        {
            "fam": "wave13b-py-io/webhook-dispatcher",
            "id_prefix": "wave13b-pyio-webhook",
            "pkg": "wh_dispatch",
            "env_key": "WH_SIGNING_SECRET",
            "env_val": "sec-wh-99",
            "fs_in": "/etc/webhook/template.json",
            "fs_out": "/var/out/webhook_receipt.json",
            "kv_key": "webhook:last_seq",
            "http_url": "https://hooks.acme.test/v2/deliver",
            "shell_cmd": ["wh-verify", "--strict"],
            "pad_count": 10,
            "pad_words": ["signer", "retry", "backoff", "queue", "filter", "metric", "schema", "router", "codec", "header"],
            "domain_tag": "webhook",
        },
        {
            "fam": "wave13b-py-io/release-packager",
            "id_prefix": "wave13b-pyio-release",
            "pkg": "rel_pack",
            "env_key": "RELEASE_CHANNEL",
            "env_val": "stable",
            "fs_in": "/workspace/release/spec.json",
            "fs_out": "/dist/release_manifest.json",
            "kv_key": "release:latest_rev",
            "http_url": "https://registry.acme.test/v1/releases",
            "shell_cmd": ["pkg-check", "--verify-wheel"],
            "pad_count": 12,
            "pad_words": ["tarball", "wheel", "checksum", "changelog", "semver", "signer", "mirror", "index", "sbom", "tagger", "notes", "verify"],
            "domain_tag": "release",
        },
        {
            "fam": "wave13b-py-io/telemetry-shipper",
            "id_prefix": "wave13b-pyio-telemetry",
            "pkg": "tel_ship",
            "env_key": "TELEMETRY_CLUSTER",
            "env_val": "eu-west-2",
            "fs_in": "/var/spool/metrics_batch.json",
            "fs_out": "/var/spool/ship_report.json",
            "kv_key": "telemetry:cursor",
            "http_url": "https://ingest.metrics.test/v3/batch",
            "shell_cmd": ["zstd-check", "--fast"],
            "pad_count": 13,
            "pad_words": ["span", "counter", "gauge", "histogram", "sampler", "batcher", "buffer", "flush", "exporter", "clock", "label", "shard", "sink"],
            "domain_tag": "telemetry",
        },
        {
            "fam": "wave13b-py-io/secret-rotator",
            "id_prefix": "wave13b-pyio-secret",
            "pkg": "sec_rot",
            "env_key": "VAULT_NAMESPACE",
            "env_val": "prod-core",
            "fs_in": "/etc/vault/policy.json",
            "fs_out": "/var/vault/rotation_receipt.json",
            "kv_key": "vault:key_epoch",
            "http_url": "https://vault.acme.test/v1/keys/rotate",
            "shell_cmd": ["kms-probe", "--key-health"],
            "pad_count": 10,
            "pad_words": ["cipher", "lease", "keyring", "audit", "seal", "policy", "token", "enclave", "revoke", "grant"],
            "domain_tag": "secret",
        },
        {
            "fam": "wave13b-py-io/billing-reconciler",
            "id_prefix": "wave13b-pyio-billing",
            "pkg": "bill_rec",
            "env_key": "BILLING_CURRENCY",
            "env_val": "EUR",
            "fs_in": "/data/ledger/daily.json",
            "fs_out": "/data/ledger/reconciled.json",
            "kv_key": "billing:last_batch",
            "http_url": "https://gateway.pay.test/v2/reconcile",
            "shell_cmd": ["ledger-sum", "--check"],
            "pad_count": 14,
            "pad_words": ["invoice", "payout", "refund", "tax", "fx", "dispute", "settlement", "fee", "credit", "debit", "journal", "export", "aging", "balance"],
            "domain_tag": "billing",
        },
        {
            "fam": "wave13b-py-io/ci-artifact-gate",
            "id_prefix": "wave13b-pyio-cigate",
            "pkg": "ci_gate",
            "env_key": "CI_BRANCH_POLICY",
            "env_val": "protected",
            "fs_in": "/ci/config/gates.json",
            "fs_out": "/ci/out/gate_status.json",
            "kv_key": "ci:build_num",
            "http_url": "https://ci.acme.test/v1/statuses",
            "shell_cmd": ["ruff-gate", "--check-all"],
            "pad_count": 12,
            "pad_words": ["lint", "coverage", "junit", "matrix", "cache", "runner", "artifact", "badge", "flaky", "diff", "owner", "rule"],
            "domain_tag": "cigate",
        },
        {
            "fam": "wave13b-py-io/feature-flag-sync",
            "id_prefix": "wave13b-pyio-flags",
            "pkg": "flag_sync",
            "env_key": "FLAG_ENV_TIER",
            "env_val": "canary",
            "fs_in": "/etc/flags/overrides.json",
            "fs_out": "/var/flags/snapshot.json",
            "kv_key": "flags:etag_rev",
            "http_url": "https://flags.acme.test/v2/sync",
            "shell_cmd": ["flag-validate", "--schema"],
            "pad_count": 16,
            "pad_words": ["cohort", "segment", "rollout", "killswitch", "variant", "bucketing", "sticky", "rule", "targeting", "audit", "sdk", "stream", "poll", "cache", "diff", "guard"],
            "domain_tag": "flags",
        },
        {
            "fam": "wave13b-py-io/schema-migrator",
            "id_prefix": "wave13b-pyio-migrate",
            "pkg": "db_mig",
            "env_key": "MIGRATION_TARGET",
            "env_val": "staging-pg",
            "fs_in": "/db/migrations/plan.json",
            "fs_out": "/db/migrations/applied.json",
            "kv_key": "db:schema_rev",
            "http_url": "https://ops.acme.test/v1/migrations/audit",
            "shell_cmd": ["pg-migrate", "--apply"],
            "pad_count": 13,
            "pad_words": ["ddl", "lock", "index", "column", "trigger", "view", "seed", "rollback", "checksum", "planner", "graph", "runner", "guard"],
            "domain_tag": "migrate",
        },
        {
            "fam": "wave13b-py-io/incident-escalator",
            "id_prefix": "wave13b-pyio-incident",
            "pkg": "inc_esc",
            "env_key": "PAGER_MIN_SEV",
            "env_val": "sev2",
            "fs_in": "/etc/oncall/roster.json",
            "fs_out": "/var/oncall/escalation.json",
            "kv_key": "oncall:incident_seq",
            "http_url": "https://pager.acme.test/v1/escalate",
            "shell_cmd": ["sms-fallback", "--send"],
            "pad_count": 11,
            "pad_words": ["roster", "shift", "policy", "severity", "ack", "resolve", "timeline", "postmortem", "channel", "bridge", "sla"],
            "domain_tag": "incident",
        },
        {
            "fam": "wave13b-py-io/cache-warmer-cli",
            "id_prefix": "wave13b-pyio-warmer",
            "pkg": "edge_warm",
            "env_key": "EDGE_POP_REGION",
            "env_val": "fra-01",
            "fs_in": "/etc/edge/seeds.json",
            "fs_out": "/var/edge/warm_summary.json",
            "kv_key": "edge:warm_epoch",
            "http_url": "https://origin.acme.test/v1/warm",
            "shell_cmd": ["cdn-purge-check", "--dry-run"],
            "pad_count": 17,
            "pad_words": ["pop", "ttl", "etag", "vary", "origin", "shield", "gzip", "brotli", "prefetch", "stale", "revalidate", "purge", "quota", "probe", "route", "header", "stat"],
            "domain_tag": "warmer",
        },
    ]

    for dom in domains:
        pkg = dom["pkg"]
        files: dict[str, str] = {
            f"{pkg}/__init__.py": f'"""Package {pkg}."""\n',
            f"{pkg}/adapters/__init__.py": '"""Adapter subpackage."""\n',
            f"{pkg}/config.py": (
                f'ENV_KEY = "{dom["env_key"]}"\n'
                f'FS_IN_PATH = "{dom["fs_in"]}"\n'
                f'FS_OUT_PATH = "{dom["fs_out"]}"\n'
                f'KV_SEQ_KEY = "{dom["kv_key"]}"\n'
                f'ENDPOINT_URL = "{dom["http_url"]}"\n'
                f'SHELL_CMD = {json.dumps(dom["shell_cmd"])}\n'
                f'DOMAIN_TAG = "{dom["domain_tag"]}"\n'
            ),
            f"{pkg}/codec.py": (
                "import json\n\n"
                "def serialize_payload(data: dict, compact_sorted: bool) -> str:\n"
                "    if compact_sorted:\n"
                '        return json.dumps(data, separators=(",", ":"), sort_keys=True)\n'
                "    return json.dumps(data)\n"
            ),
            f"{pkg}/io_client.py": (
                "import json\n"
                "import subprocess\n"
                "import urllib.error\n"
                "import urllib.request\n"
                f"from {pkg}.config import ENDPOINT_URL, SHELL_CMD\n"
                f"from {pkg}.codec import serialize_payload\n\n"
                "def run_check_command(extra_flag: str) -> dict:\n"
                "    cmd = list(SHELL_CMD) + [extra_flag]\n"
                "    proc = subprocess.run(cmd, capture_output=True, text=True)\n"
                '    return {"rc": proc.returncode, "stdout": proc.stdout.strip(), "stderr": proc.stderr.strip()}\n\n'
                "def post_payload(data: dict, compact_sorted: bool, token: str) -> dict:\n"
                "    body_str = serialize_payload(data, compact_sorted)\n"
                "    req = urllib.request.Request(\n"
                "        ENDPOINT_URL,\n"
                '        data=body_str.encode("utf-8"),\n'
                '        headers={"Content-Type": "application/json", "X-Env-Token": token},\n'
                '        method="POST",\n'
                "    )\n"
                "    try:\n"
                "        with urllib.request.urlopen(req) as resp:\n"
                '            raw = resp.read().decode("utf-8")\n'
                '            return {"ok": True, "status": resp.getcode(), "body": json.loads(raw), "wireLen": len(body_str)}\n'
                "    except urllib.error.HTTPError as err:\n"
                '        return {"ok": False, "status": err.code, "body": {"error": str(err.reason)}, "wireLen": len(body_str)}\n'
            ),
            f"{pkg}/state_store.py": (
                "import json\n"
                f"from {pkg}.config import FS_IN_PATH, FS_OUT_PATH, KV_SEQ_KEY\n"
                f"from {pkg}.codec import serialize_payload\n\n"
                "def load_inputs(host_api) -> tuple:\n"
                "    raw_cfg = host_api.fs_read_text(FS_IN_PATH)\n"
                "    prev_seq = host_api.kv_get(KV_SEQ_KEY) or 0\n"
                "    return json.loads(raw_cfg), int(prev_seq)\n\n"
                "def save_receipt(host_api, receipt: dict, compact_sorted: bool, next_seq: int) -> str:\n"
                "    text = serialize_payload(receipt, compact_sorted)\n"
                "    host_api.fs_write_text(FS_OUT_PATH, text)\n"
                "    host_api.kv_set(KV_SEQ_KEY, next_seq)\n"
                "    return text\n"
            ),
            f"{pkg}/entry.py": (
                "import os\n"
                f"from {pkg}.config import DOMAIN_TAG, ENV_KEY\n"
                f"from {pkg}.io_client import post_payload, run_check_command\n"
                f"from {pkg}.state_store import load_inputs, save_receipt\n\n"
                "def run(job: dict) -> dict:\n"
                '    env_val = os.environ.get(ENV_KEY) or "fallback"\n'
                "    cfg, prev_seq = load_inputs(host)\n"
                "    next_seq = prev_seq + 1\n"
                '    compact_sorted = bool(job.get("compact_sorted", False))\n'
                '    check = run_check_command("--seq=" + str(next_seq))\n'
                '    if check["rc"] != 0:\n'
                "        fail_receipt = {\n"
                '            "z_domain": DOMAIN_TAG,\n'
                '            "a_status": "check_failed",\n'
                '            "seq": next_seq,\n'
                '            "rc": check["rc"],\n'
                '            "env": env_val,\n'
                "        }\n"
                "        saved = save_receipt(host, fail_receipt, compact_sorted, prev_seq)\n"
                '        return {"ok": False, "stage": "shell", "rc": check["rc"], "savedLen": len(saved), "seq": prev_seq}\n'
                "    wire_obj = {\n"
                '        "z_domain": DOMAIN_TAG,\n'
                '        "m_seq": next_seq,\n'
                '        "a_target": job["target"],\n'
                '        "env": env_val,\n'
                '        "limit": cfg["limit"],\n'
                "    }\n"
                "    http_res = post_payload(wire_obj, compact_sorted, env_val)\n"
                "    receipt = {\n"
                '        "z_domain": DOMAIN_TAG,\n'
                '        "a_status": "committed" if http_res["ok"] else "http_failed",\n'
                '        "seq": next_seq if http_res["ok"] else prev_seq,\n'
                '        "httpStatus": http_res["status"],\n'
                '        "wireLen": http_res["wireLen"],\n'
                "    }\n"
                '    final_seq = next_seq if http_res["ok"] else prev_seq\n'
                "    saved = save_receipt(host, receipt, compact_sorted, final_seq)\n"
                "    return {\n"
                '        "ok": http_res["ok"],\n'
                '        "httpStatus": http_res["status"],\n'
                '        "wireLen": http_res["wireLen"],\n'
                '        "savedLen": len(saved),\n'
                '        "seq": final_seq,\n'
                '        "env": env_val,\n'
                "    }\n"
            ),
        }
        files.update(_make_py_padding_modules(pkg, dom["pad_count"], dom["pad_words"]))

        req_headers = _urllib_headers({"Content-Type": "application/json", "X-Env-Token": dom["env_val"]})

        def _build_case(
            suffix: str,
            pair: str,
            variant: str,
            *,
            compact_sorted: bool,
            shell_rc: int,
            http_status: int,
            prev_seq: int,
            target: str,
            limit: int,
        ) -> dict[str, Any]:
            next_seq = prev_seq + 1
            cfg_json = json.dumps({"limit": limit})
            calls: list[dict[str, Any]] = [
                {"operation": "env.get", "arguments": [dom["env_key"]], "status": "fulfilled", "result": dom["env_val"]},
                {"operation": "fs.readText", "arguments": [dom["fs_in"]], "status": "fulfilled", "result": cfg_json},
                {"operation": "kv_get", "arguments": [dom["kv_key"]], "status": "fulfilled", "result": prev_seq},
                {
                    "operation": "shell.exec",
                    "arguments": [{"args": list(dom["shell_cmd"]) + [f"--seq={next_seq}"], "shell": False}],
                    "status": "fulfilled",
                    "result": {"returncode": shell_rc, "stdout": "ok\n" if shell_rc == 0 else "", "stderr": "" if shell_rc == 0 else "failed\n"},
                },
            ]
            ser = (
                (lambda o: json.dumps(o, separators=(",", ":"), sort_keys=True))
                if compact_sorted
                else (lambda o: json.dumps(o))
            )
            if shell_rc != 0:
                fail_receipt = {
                    "z_domain": dom["domain_tag"],
                    "a_status": "check_failed",
                    "seq": next_seq,
                    "rc": shell_rc,
                    "env": dom["env_val"],
                }
                calls.append({"operation": "fs.writeText", "arguments": [dom["fs_out"], ser(fail_receipt)], "status": "fulfilled", "result": None})
                calls.append({"operation": "kv_set", "arguments": [dom["kv_key"], prev_seq], "status": "fulfilled", "result": None})
            else:
                wire_obj = {
                    "z_domain": dom["domain_tag"],
                    "m_seq": next_seq,
                    "a_target": target,
                    "env": dom["env_val"],
                    "limit": limit,
                }
                wire_body = ser(wire_obj)
                calls.append({
                    "operation": "http.request",
                    "arguments": [{
                        "method": "POST",
                        "url": dom["http_url"],
                        "headers": req_headers,
                        "body": wire_body,
                    }],
                    "status": "fulfilled",
                    "result": {
                        "status": http_status,
                        "url": dom["http_url"],
                        "headers": {"Content-Type": "application/json"},
                        "body": json.dumps({"accepted": http_status < 400}),
                    },
                })
                ok_http = http_status < 400
                final_seq = next_seq if ok_http else prev_seq
                receipt = {
                    "z_domain": dom["domain_tag"],
                    "a_status": "committed" if ok_http else "http_failed",
                    "seq": final_seq,
                    "httpStatus": http_status,
                    "wireLen": len(wire_body),
                }
                calls.append({"operation": "fs.writeText", "arguments": [dom["fs_out"], ser(receipt)], "status": "fulfilled", "result": None})
                calls.append({"operation": "kv_set", "arguments": [dom["kv_key"], final_seq], "status": "fulfilled", "result": None})

            return {
                "id": f"{dom['id_prefix']}-{suffix}",
                "family": dom["fam"],
                "language": "py",
                "files": files,
                "entryFile": f"{pkg}/entry.py",
                "initialLoadedFiles": [f"{pkg}/entry.py"],
                "entry": "run",
                "args": [{"target": target, "compact_sorted": compact_sorted}],
                "enableCodeSearch": True,
                "fixture": {"calls": calls},
                "features": [
                    "python",
                    "multifile-code-load",
                    "parallel-code-load",
                    "stateful-io",
                    "json-dumps-counterfactual",
                    "causal-pair",
                ],
                "tier": 4,
                "metadata": {
                    "wave": "wave13b",
                    "track": "py-multifile-io",
                    "pairId": f"{dom['fam']}:{pair}",
                    "variant": variant,
                    "fileCount": len(files),
                    "codebaseChars": sum(len(v) for v in files.values()),
                },
            }

        # Pair 1: exact json.dumps default (", " / ": ") vs compact+sorted separators=(",",":") + sort_keys=True!
        tasks.append(_build_case(
            "p1-json-default", "p1", "json-default-spacing",
            compact_sorted=False, shell_rc=0, http_status=200, prev_seq=4, target="alpha-node", limit=50,
        ))
        tasks.append(_build_case(
            "p1-json-compact-sorted", "p1", "json-compact-sorted",
            compact_sorted=True, shell_rc=0, http_status=200, prev_seq=4, target="alpha-node", limit=50,
        ))
        # Pair 2: shell.exec failure vs http.request 502 error rollback!
        tasks.append(_build_case(
            "p2-shell-fail", "p2", "shell-rc2-abort",
            compact_sorted=True, shell_rc=2, http_status=200, prev_seq=7, target="beta-node", limit=25,
        ))
        tasks.append(_build_case(
            "p2-http-502-fail", "p2", "http-502-rollback",
            compact_sorted=True, shell_rc=0, http_status=502, prev_seq=7, target="beta-node", limit=25,
        ))

    return tasks


# ============================================================================
# PART B: 10 DEEP PYTHON $REF ALIASING & MUTATION COUNTERFACTUAL FAMILIES
# (4 tasks = 2 causal pairs per family => 40 tasks, 10 families, 20 pairs)
# ============================================================================

def build_part_b_single_and_multifile_aliasing_tasks() -> list[dict[str, Any]]:
    tasks: list[dict[str, Any]] = []

    # ---- Family 11: wave13b-py-alias:audit-trail-ref-vs-copy ----
    src_11 = '''
def run(payload, mode):
    payload["auditTrail"].append("validated:" + payload["id"])
    payload["meta"]["tags"].append("processed")
    if mode == "alias_audit":
        return {
            "id": payload["id"],
            "auditRef": payload["auditTrail"],
            "tagsCopy": list(payload["meta"]["tags"]),
        }
    if mode == "copy_audit":
        return {
            "id": payload["id"],
            "auditRef": list(payload["auditTrail"]),
            "tagsCopy": list(payload["meta"]["tags"]),
        }
    if mode == "alias_both_mirrors":
        t = payload["meta"]["tags"]
        return {
            "primary": t,
            "mirror": t,
            "audit": payload["auditTrail"],
        }
    return {
        "primary": list(payload["meta"]["tags"]),
        "mirror": list(payload["meta"]["tags"]),
        "audit": list(payload["auditTrail"]),
    }
'''.strip()
    fam = "wave13b-py-alias:audit-trail-ref-vs-copy"
    for suffix, pair, mode in [
        ("p1-alias-audit", "p1", "alias_audit"),
        ("p1-copy-audit", "p1", "copy_audit"),
        ("p2-alias-mirrors", "p2", "alias_both_mirrors"),
        ("p2-copy-mirrors", "p2", "copy_both_mirrors"),
    ]:
        tasks.append({
            "id": f"wave13b-pyalias-audit-{suffix}",
            "family": fam,
            "language": "py",
            "source": src_11,
            "entry": "run",
            "args": [{"id": "ord-77", "auditTrail": ["created"], "meta": {"tags": ["vip"]}}, mode],
            "features": ["python", "ref-aliasing", "mutation-counterfactual", "causal-pair"],
            "tier": 3,
            "metadata": {"wave": "wave13b", "track": "py-aliasing", "pairId": f"{fam}:{pair}", "variant": mode},
        })

    # ---- Family 12: wave13b-py-alias:slice-assign-inplace-vs-rebind ----
    src_12 = '''
def run(buf, mode):
    saved_ref = buf["items"]
    if mode == "slice_inplace":
        buf["items"][:] = sorted(buf["items"], reverse=True)
        return {"alias": saved_ref, "current": buf["items"], "same": saved_ref is buf["items"]}
    if mode == "rebind_new_list":
        buf["items"] = sorted(buf["items"], reverse=True)
        return {"alias": saved_ref, "current": buf["items"], "same": saved_ref is buf["items"]}
    if mode == "sort_inplace":
        buf["scores"].sort()
        return {"topRef": buf["scores"], "count": len(buf["scores"])}
    new_scores = sorted(buf["scores"])
    return {"topRef": new_scores, "count": len(new_scores)}
'''.strip()
    fam = "wave13b-py-alias:slice-assign-inplace-vs-rebind"
    for suffix, pair, mode in [
        ("p1-slice-inplace", "p1", "slice_inplace"),
        ("p1-rebind-new", "p1", "rebind_new_list"),
        ("p2-sort-inplace", "p2", "sort_inplace"),
        ("p2-sorted-copy", "p2", "sorted_copy"),
    ]:
        tasks.append({
            "id": f"wave13b-pyalias-slice-{suffix}",
            "family": fam,
            "language": "py",
            "source": src_12,
            "entry": "run",
            "args": [{"items": [3, 1, 4, 2], "scores": [90, 40, 75]}, mode],
            "features": ["python", "ref-aliasing", "inplace-slice-sort", "causal-pair"],
            "tier": 3,
            "metadata": {"wave": "wave13b", "track": "py-aliasing", "pairId": f"{fam}:{pair}", "variant": mode},
        })

    # ---- Family 13: wave13b-py-alias:shallow-vs-deepcopy-nested ----
    src_13 = '''
import copy

def run(state, mode):
    if mode == "shallow_copy":
        snap = copy.copy(state)
        snap["rows"].append({"k": "new", "v": 9})
        snap["flags"]["active"] = True
        return {"snap": snap, "originRows": state["rows"]}
    if mode == "deep_copy":
        snap = copy.deepcopy(state)
        snap["rows"].append({"k": "new", "v": 9})
        snap["flags"]["active"] = True
        return {"snap": snap, "originRows": state["rows"]}
    if mode == "dict_comp_shallow":
        cloned = {k: v for k, v in state.items()}
        cloned["flags"]["revision"] = 2
        return {"cloned": cloned}
    cloned = copy.deepcopy(state)
    cloned["flags"]["revision"] = 2
    return {"cloned": cloned}
'''.strip()
    fam = "wave13b-py-alias:shallow-vs-deepcopy-nested"
    for suffix, pair, mode in [
        ("p1-shallow-copy", "p1", "shallow_copy"),
        ("p1-deep-copy", "p1", "deep_copy"),
        ("p2-dict-comp-shallow", "p2", "dict_comp_shallow"),
        ("p2-dict-deep-copy", "p2", "dict_deep_copy"),
    ]:
        tasks.append({
            "id": f"wave13b-pyalias-copy-{suffix}",
            "family": fam,
            "language": "py",
            "source": src_13,
            "entry": "run",
            "args": [{"rows": [{"k": "init", "v": 1}], "flags": {"active": False, "revision": 1}}, mode],
            "features": ["python", "ref-aliasing", "shallow-vs-deepcopy", "causal-pair"],
            "tier": 3,
            "metadata": {"wave": "wave13b", "track": "py-aliasing", "pairId": f"{fam}:{pair}", "variant": mode},
        })

    # ---- Family 14: wave13b-py-alias:shared-graph-dag-nodes ----
    src_14 = '''
def run(root, mode):
    shared = root["pool"][0]
    root["left"]["node"] = shared
    root["right"]["node"] = shared if mode in ("dag_alias", "child_alias") else dict(shared)
    shared["hits"] += 3
    if mode == "dag_alias":
        return {"left": root["left"]["node"], "right": root["right"]["node"], "hits": root["right"]["node"]["hits"]}
    if mode == "dag_clone":
        return {"left": root["left"]["node"], "right": root["right"]["node"], "hits": root["right"]["node"]["hits"]}
    if mode == "child_alias":
        return {"latest": root["left"], "sharedNode": shared}
    return {"latest": {"node": dict(shared)}, "sharedNode": dict(shared)}
'''.strip()
    fam = "wave13b-py-alias:shared-graph-dag-nodes"
    for suffix, pair, mode in [
        ("p1-dag-alias", "p1", "dag_alias"),
        ("p1-dag-clone", "p1", "dag_clone"),
        ("p2-child-alias", "p2", "child_alias"),
        ("p2-child-clone", "p2", "child_clone"),
    ]:
        tasks.append({
            "id": f"wave13b-pyalias-dag-{suffix}",
            "family": fam,
            "language": "py",
            "source": src_14,
            "entry": "run",
            "args": [{"pool": [{"name": "hub", "hits": 1}], "left": {}, "right": {}}, mode],
            "features": ["python", "ref-aliasing", "shared-dag-graph", "causal-pair"],
            "tier": 3,
            "metadata": {"wave": "wave13b", "track": "py-aliasing", "pairId": f"{fam}:{pair}", "variant": mode},
        })

    # ---- Family 15: wave13b-py-alias:default-mutable-accumulator ----
    src_15 = '''
def run(events, mode):
    def push_list(val, bucket=[]):
        bucket.append(val)
        return bucket

    def push_dict(k, v, cache={}):
        cache[k] = v
        return cache

    if mode == "default_list_shared":
        first = push_list(events[0])
        second = push_list(events[1])
        return {"first": first, "second": second, "aliased": first is second}
    if mode == "explicit_list_fresh":
        first = push_list(events[0], [])
        second = push_list(events[1], [])
        return {"first": first, "second": second, "aliased": first is second}
    if mode == "default_dict_shared":
        a = push_dict("k1", events[0])
        b = push_dict("k2", events[1])
        return {"a": a, "b": b, "aliased": a is b}
    a = push_dict("k1", events[0], {})
    b = push_dict("k2", events[1], {})
    return {"a": a, "b": b, "aliased": a is b}
'''.strip()
    fam = "wave13b-py-alias:default-mutable-accumulator"
    for suffix, pair, mode in [
        ("p1-default-list-shared", "p1", "default_list_shared"),
        ("p1-explicit-list-fresh", "p1", "explicit_list_fresh"),
        ("p2-default-dict-shared", "p2", "default_dict_shared"),
        ("p2-explicit-dict-fresh", "p2", "explicit_dict_fresh"),
    ]:
        tasks.append({
            "id": f"wave13b-pyalias-defmut-{suffix}",
            "family": fam,
            "language": "py",
            "source": src_15,
            "entry": "run",
            "args": [["ev_alpha", "ev_beta"], mode],
            "features": ["python", "ref-aliasing", "default-mutable", "causal-pair"],
            "tier": 3,
            "metadata": {"wave": "wave13b", "track": "py-aliasing", "pairId": f"{fam}:{pair}", "variant": mode},
        })

    # ---- Family 16: wave13b-py-alias:list-multiply-row-aliasing ----
    src_16 = '''
def run(seed_val, mode):
    if mode == "list_mul_shared":
        grid = [[0, 0]] * 3
        grid[0][1] = seed_val
        return {"grid": grid, "sameRow": grid[0] is grid[1]}
    if mode == "list_comp_fresh":
        grid = [[0, 0] for _ in range(3)]
        grid[0][1] = seed_val
        return {"grid": grid, "sameRow": grid[0] is grid[1]}
    if mode == "fromkeys_shared":
        buckets = dict.fromkeys(["a", "b", "c"], [])
        buckets["a"].append(seed_val)
        return {"buckets": buckets, "sameBucket": buckets["a"] is buckets["b"]}
    buckets = {k: [] for k in ["a", "b", "c"]}
    buckets["a"].append(seed_val)
    return {"buckets": buckets, "sameBucket": buckets["a"] is buckets["b"]}
'''.strip()
    fam = "wave13b-py-alias:list-multiply-row-aliasing"
    for suffix, pair, mode in [
        ("p1-list-mul-shared", "p1", "list_mul_shared"),
        ("p1-list-comp-fresh", "p1", "list_comp_fresh"),
        ("p2-fromkeys-shared", "p2", "fromkeys_shared"),
        ("p2-dictcomp-fresh", "p2", "dictcomp_fresh"),
    ]:
        tasks.append({
            "id": f"wave13b-pyalias-mul-{suffix}",
            "family": fam,
            "language": "py",
            "source": src_16,
            "entry": "run",
            "args": [42, mode],
            "features": ["python", "ref-aliasing", "list-multiply-fromkeys", "causal-pair"],
            "tier": 3,
            "metadata": {"wave": "wave13b", "track": "py-aliasing", "pairId": f"{fam}:{pair}", "variant": mode},
        })

    # ---- Family 17: wave13b-py-alias/mf-pipeline-ledger (10 files, code.load + http.request + $ref alias vs copy) ----
    pkg17 = "ledg_alias"
    files17: dict[str, str] = {
        f"{pkg17}/__init__.py": '"""Multi-file ledger aliasing pipeline."""\n',
        f"{pkg17}/adapters/__init__.py": '"""Adapters."""\n',
        f"{pkg17}/rates.py": (
            "import json\n"
            "import urllib.request\n\n"
            "def fetch_fx_rate(pair: str) -> int:\n"
            '    req = urllib.request.Request("https://fx.acme.test/rate?pair=" + pair, method="GET")\n'
            "    with urllib.request.urlopen(req) as resp:\n"
            '        return int(json.loads(resp.read().decode("utf-8"))["bps"])\n'
        ),
        f"{pkg17}/ledger.py": (
            "def apply_rate_inplace(request: dict, bps: int) -> None:\n"
            '    for entry in request["entries"]:\n'
            '        entry["scaled"] = (entry["amount"] * bps) // 100\n'
            '    request["ledger"]["buckets"].append(bps)\n'
        ),
        f"{pkg17}/report.py": (
            "import copy\n\n"
            "def build_report(request: dict, mode: str) -> dict:\n"
            '    if mode == "alias_entries":\n'
            '        return {"entriesRef": request["entries"], "total": sum(e["scaled"] for e in request["entries"])}\n'
            '    if mode == "deepcopy_entries":\n'
            '        return {"entriesRef": copy.deepcopy(request["entries"]), "total": sum(e["scaled"] for e in request["entries"])}\n'
            '    if mode == "alias_ledger":\n'
            '        return {"ledgerView": request["ledger"], "bucketsCount": len(request["ledger"]["buckets"])}\n'
            '    return {"ledgerView": dict(request["ledger"]), "bucketsCount": len(request["ledger"]["buckets"])}\n'
        ),
        f"{pkg17}/entry.py": (
            f"from {pkg17}.rates import fetch_fx_rate\n"
            f"from {pkg17}.ledger import apply_rate_inplace\n"
            f"from {pkg17}.report import build_report\n\n"
            "def run(request: dict, mode: str) -> dict:\n"
            '    bps = fetch_fx_rate(request["pair"])\n'
            "    apply_rate_inplace(request, bps)\n"
            "    return build_report(request, mode)\n"
        ),
    }
    files17.update(_make_py_padding_modules(pkg17, 5, ["fx", "tax", "journal", "recon", "audit"], extra_lines=8))
    fam17 = "wave13b-py-alias/mf-pipeline-ledger"
    for suffix, pair, mode in [
        ("p1-alias-entries", "p1", "alias_entries"),
        ("p1-deepcopy-entries", "p1", "deepcopy_entries"),
        ("p2-alias-ledger", "p2", "alias_ledger"),
        ("p2-shallow-ledger", "p2", "shallow_ledger"),
    ]:
        tasks.append({
            "id": f"wave13b-pyalias-mfledger-{suffix}",
            "family": fam17,
            "language": "py",
            "files": files17,
            "entryFile": f"{pkg17}/entry.py",
            "initialLoadedFiles": [f"{pkg17}/entry.py"],
            "entry": "run",
            "args": [{"pair": "EURUSD", "entries": [{"id": "e1", "amount": 200}, {"id": "e2", "amount": 350}], "ledger": {"buckets": [100]}}, mode],
            "fixture": {
                "calls": [{
                    "operation": "http.request",
                    "arguments": [{"method": "GET", "url": "https://fx.acme.test/rate?pair=EURUSD"}],
                    "status": "fulfilled",
                    "result": {"status": 200, "url": "https://fx.acme.test/rate?pair=EURUSD", "headers": {"Content-Type": "application/json"}, "body": '{"bps": 110}'},
                }]
            },
            "features": ["python", "multifile-code-load", "parallel-code-load", "ref-aliasing", "http-request", "causal-pair"],
            "tier": 4,
            "metadata": {"wave": "wave13b", "track": "py-aliasing-multifile", "pairId": f"{fam17}:{pair}", "variant": mode, "fileCount": len(files17)},
        })

    # ---- Family 18: wave13b-py-alias/mf-workflow-registry (12 files, code.load + fs.readText + kv_set + slice alias vs copy) ----
    pkg18 = "wf_reg"
    files18: dict[str, str] = {
        f"{pkg18}/__init__.py": '"""Workflow registry aliasing package."""\n',
        f"{pkg18}/adapters/__init__.py": '"""Adapters."""\n',
        f"{pkg18}/loader.py": (
            "import json\n\n"
            "def read_policy(host_api, path: str) -> dict:\n"
            "    return json.loads(host_api.fs_read_text(path))\n"
        ),
        f"{pkg18}/mutator.py": (
            "def rewrite_steps(job: dict, extra: str, inplace: bool) -> list:\n"
            '    new_steps = [s.upper() for s in job["steps"]] + [extra.upper()]\n'
            "    if inplace:\n"
            '        job["steps"][:] = new_steps\n'
            '        return job["steps"]\n'
            '    job["steps"] = new_steps\n'
            '    return job["steps"]\n'
        ),
        f"{pkg18}/checkpoint.py": (
            "def commit_step_count(host_api, job_id: str, count: int) -> None:\n"
            '    host_api.kv_set("wf:" + job_id + ":steps", count)\n'
        ),
        f"{pkg18}/entry.py": (
            f"from {pkg18}.loader import read_policy\n"
            f"from {pkg18}.mutator import rewrite_steps\n"
            f"from {pkg18}.checkpoint import commit_step_count\n\n"
            "def run(job: dict, mode: str) -> dict:\n"
            '    orig_ref = job["steps"]\n'
            '    pol = read_policy(host, "/etc/wf/policy.json")\n'
            '    inplace = mode in ("inplace_alias", "inplace_copy")\n'
            '    cur = rewrite_steps(job, pol["append"], inplace)\n'
            '    commit_step_count(host, job["id"], len(cur))\n'
            '    if mode == "inplace_alias":\n'
            '        return {"origRef": orig_ref, "stepsRef": cur, "same": orig_ref is cur}\n'
            '    if mode == "inplace_copy":\n'
            '        return {"origRef": list(orig_ref), "stepsRef": list(cur), "same": orig_ref is cur}\n'
            '    if mode == "rebind_alias":\n'
            '        return {"origRef": orig_ref, "stepsRef": cur, "same": orig_ref is cur}\n'
            '    return {"origRef": list(orig_ref), "stepsRef": list(cur), "same": orig_ref is cur}\n'
        ),
    }
    files18.update(_make_py_padding_modules(pkg18, 7, ["dag", "worker", "queue", "retry", "hook", "trace", "lock"], extra_lines=8))
    fam18 = "wave13b-py-alias/mf-workflow-registry"
    for suffix, pair, mode in [
        ("p1-inplace-alias", "p1", "inplace_alias"),
        ("p1-inplace-copy", "p1", "inplace_copy"),
        ("p2-rebind-alias", "p2", "rebind_alias"),
        ("p2-rebind-copy", "p2", "rebind_copy"),
    ]:
        tasks.append({
            "id": f"wave13b-pyalias-mfwf-{suffix}",
            "family": fam18,
            "language": "py",
            "files": files18,
            "entryFile": f"{pkg18}/entry.py",
            "initialLoadedFiles": [f"{pkg18}/entry.py"],
            "entry": "run",
            "args": [{"id": "job-9", "steps": ["init", "build"]}, mode],
            "fixture": {
                "calls": [
                    {"operation": "fs.readText", "arguments": ["/etc/wf/policy.json"], "status": "fulfilled", "result": '{"append": "publish"}'},
                    {"operation": "kv_set", "arguments": ["wf:job-9:steps", 3], "status": "fulfilled", "result": None},
                ]
            },
            "features": ["python", "multifile-code-load", "parallel-code-load", "ref-aliasing", "inplace-slice-sort", "causal-pair"],
            "tier": 4,
            "metadata": {"wave": "wave13b", "track": "py-aliasing-multifile", "pairId": f"{fam18}:{pair}", "variant": mode, "fileCount": len(files18)},
        })

    # ---- Family 19: wave13b-py-alias/mf-cache-interning (10 files, code.load + env.get + http.request + interned dict $ref vs clone) ----
    pkg19 = "rec_intern"
    files19: dict[str, str] = {
        f"{pkg19}/__init__.py": '"""Record interning cache."""\n',
        f"{pkg19}/adapters/__init__.py": '"""Adapters."""\n',
        f"{pkg19}/env_cfg.py": (
            "import os\n\n"
            "def read_tenant() -> str:\n"
            '    return os.environ.get("INTERN_TENANT") or "default"\n'
        ),
        f"{pkg19}/remote.py": (
            "import json\n"
            "import urllib.request\n\n"
            "def fetch_score(tenant: str, key: str) -> int:\n"
            '    url = f"https://score.acme.test/{tenant}/{key}"\n'
            '    with urllib.request.urlopen(urllib.request.Request(url, method="GET")) as r:\n'
            '        return int(json.loads(r.read().decode("utf-8"))["score"])\n'
        ),
        f"{pkg19}/intern.py": (
            "def get_record(ctx: dict, key: str, score: int, clone_out: bool) -> dict:\n"
            '    rec = ctx["cache"].setdefault(key, {"key": key, "score": 0, "refs": 0})\n'
            '    rec["score"] = score\n'
            '    rec["refs"] += 1\n'
            "    return dict(rec) if clone_out else rec\n"
        ),
        f"{pkg19}/entry.py": (
            f"from {pkg19}.env_cfg import read_tenant\n"
            f"from {pkg19}.remote import fetch_score\n"
            f"from {pkg19}.intern import get_record\n\n"
            "def run(ctx: dict, keys: list, clone_out: bool) -> dict:\n"
            "    tenant = read_tenant()\n"
            "    out = []\n"
            "    for k in keys:\n"
            "        sc = fetch_score(tenant, k)\n"
            "        out.append(get_record(ctx, k, sc, clone_out))\n"
            '    return {"tenant": tenant, "records": out, "cacheKeys": sorted(ctx["cache"].keys())}\n'
        ),
    }
    files19.update(_make_py_padding_modules(pkg19, 5, ["hash", "lru", "evict", "bloom", "stats"], extra_lines=8))
    fam19 = "wave13b-py-alias/mf-cache-interning"
    for suffix, pair, keys, clone_out in [
        ("p1-intern-shared", "p1", ["u1", "u1"], False),
        ("p1-intern-cloned", "p1", ["u1", "u1"], True),
        ("p2-multi-key-shared", "p2", ["u1", "u2"], False),
        ("p2-multi-key-cloned", "p2", ["u1", "u2"], True),
    ]:
        http_calls = [
            {"operation": "env.get", "arguments": ["INTERN_TENANT"], "status": "fulfilled", "result": "acme"},
        ]
        for idx, k in enumerate(keys):
            http_calls.append({
                "operation": "http.request",
                "arguments": [{"method": "GET", "url": f"https://score.acme.test/acme/{k}"}],
                "status": "fulfilled",
                "result": {
                    "status": 200,
                    "url": f"https://score.acme.test/acme/{k}",
                    "headers": {"Content-Type": "application/json"},
                    "body": json.dumps({"score": 70 + idx * 15}),
                },
            })
        tasks.append({
            "id": f"wave13b-pyalias-mfintern-{suffix}",
            "family": fam19,
            "language": "py",
            "files": files19,
            "entryFile": f"{pkg19}/entry.py",
            "initialLoadedFiles": [f"{pkg19}/entry.py"],
            "entry": "run",
            "args": [{"cache": {"u1": {"key": "u1", "score": 10, "refs": 1}}}, keys, clone_out],
            "fixture": {"calls": http_calls},
            "features": ["python", "multifile-code-load", "parallel-code-load", "ref-aliasing", "cache-interning", "causal-pair"],
            "tier": 4,
            "metadata": {"wave": "wave13b", "track": "py-aliasing-multifile", "pairId": f"{fam19}:{pair}", "variant": f"clone={clone_out}", "fileCount": len(files19)},
        })

    return tasks


# ============================================================================
# FAMILY 20: POST-HANDOVER $REF ALIAS PRESERVATION (4 tasks, 2 causal pairs)
# Multi-file Python stateful-world + enableHandover=True + live create_python_session!
# ============================================================================

def _make_tc_msg(tc_id: str, name: str, args_obj: dict[str, Any], thinking: str) -> dict[str, Any]:
    return {
        "role": "assistant",
        "content": [{"type": "thinking", "thinking": thinking}],
        "tool_calls": [{
            "id": tc_id,
            "type": "function",
            "function": {"name": name, "arguments": _json_compact(args_obj)},
        }],
    }


def build_family20_handover_alias_rows() -> list[dict[str, Any]]:
    fam = "wave13b-py-alias/mf-handover-alias-preserve"
    pkg = "ho_alias"

    files: dict[str, str] = {
        f"{pkg}/__init__.py": '"""Post-handover alias preservation workflow."""\n',
        f"{pkg}/adapters/__init__.py": '"""Adapters."""\n',
        f"{pkg}/phase1.py": (
            "import json\n\n"
            "def run_phase1(payload: dict) -> dict:\n"
            '    region = env_get("DEPLOY_REGION") or "us"\n'
            '    cfg = json.loads(fs_read_text("/etc/ho/rules.json"))\n'
            '    payload["auditTrail"].append("p1:" + region)\n'
            '    payload["metrics"]["base"] = payload["metrics"]["base"] + cfg["delta"]\n'
            '    kv_set("ho:ckpt:" + payload["id"], {"region": region, "base": payload["metrics"]["base"]})\n'
            '    return {"region": region, "bonus": cfg["bonus"]}\n'
        ),
        f"{pkg}/phase2.py": (
            "def run_phase2(payload: dict, st: dict, alias_mode: str) -> dict:\n"
            '    ckpt = kv_get("ho:ckpt:" + payload["id"])\n'
            '    final_val = ckpt["base"] + st["bonus"]\n'
            '    payload["auditTrail"].append("p2:done:" + str(final_val))\n'
            '    payload["metrics"]["final"] = final_val\n'
            '    fs_write_text("/out/" + payload["id"] + ".txt", f"{payload[\'id\']}:{final_val}")\n'
            '    if alias_mode == "alias_audit":\n'
            '        return {"final": final_val, "auditRef": payload["auditTrail"], "metricsCopy": dict(payload["metrics"])}\n'
            '    if alias_mode == "copy_audit":\n'
            '        return {"final": final_val, "auditRef": list(payload["auditTrail"]), "metricsCopy": dict(payload["metrics"])}\n'
            '    if alias_mode == "alias_metrics":\n'
            '        return {"final": final_val, "auditCopy": list(payload["auditTrail"]), "metricsRef": payload["metrics"]}\n'
            '    return {"final": final_val, "auditCopy": list(payload["auditTrail"]), "metricsRef": dict(payload["metrics"])}\n'
        ),
        f"{pkg}/entry.py": (
            f"from {pkg}.phase1 import run_phase1\n"
            f"from {pkg}.phase2 import run_phase2\n\n"
            "def run(payload: dict, alias_mode: str) -> dict:\n"
            "    st = run_phase1(payload)\n"
            "    return run_phase2(payload, st, alias_mode)\n"
        ),
    }
    files.update(_make_py_padding_modules(pkg, 7, ["ledger", "signer", "mirror", "policy", "quota", "vault", "metric"], extra_lines=10))

    cases = [
        ("p1-alias-audit", "p1", "alias_audit", "ho-101", "eu-central", 10, 5, 20),
        ("p1-copy-audit", "p1", "copy_audit", "ho-101", "eu-central", 10, 5, 20),
        ("p2-alias-metrics", "p2", "alias_metrics", "ho-202", "ap-south", 30, 7, 15),
        ("p2-copy-metrics", "p2", "copy_metrics", "ho-202", "ap-south", 30, 7, 15),
    ]

    rows: list[dict[str, Any]] = []
    for suffix, pair, alias_mode, pid, region, base0, delta, bonus in cases:
        base1 = base0 + delta
        final_val = base1 + bonus
        initial_payload = {"id": pid, "auditTrail": ["init"], "metrics": {"base": base0}}
        final_payload = {
            "id": pid,
            "auditTrail": ["init", f"p1:{region}", f"p2:done:{final_val}"],
            "metrics": {"base": base1, "final": final_val},
        }
        # Build Python object graph with EXACT live alias or detached copy for expectedOutcome!
        p_obj = copy.deepcopy(final_payload)
        if alias_mode == "alias_audit":
            ret_val = {"final": final_val, "auditRef": p_obj["auditTrail"], "metricsCopy": dict(p_obj["metrics"])}
        elif alias_mode == "copy_audit":
            ret_val = {"final": final_val, "auditRef": list(p_obj["auditTrail"]), "metricsCopy": dict(p_obj["metrics"])}
        elif alias_mode == "alias_metrics":
            ret_val = {"final": final_val, "auditCopy": list(p_obj["auditTrail"]), "metricsRef": p_obj["metrics"]}
        else:
            ret_val = {"final": final_val, "auditCopy": list(p_obj["auditTrail"]), "metricsRef": dict(p_obj["metrics"])}

        # Encode [arguments, value] together so $py:ref alias pointers across /arguments/0/... -> /value/... are EXACT!
        encoded_complete = encode_readable({"type": "complete", "kind": "return", "arguments": [p_obj, alias_mode], "value": ret_val})
        encoded_str = _json_compact(encoded_complete)
        has_ref_alias = ('"$ref"' in encoded_str) or ('"$py":"ref"' in encoded_str)
        if alias_mode in ("alias_audit", "alias_metrics"):
            assert has_ref_alias, f"Expected alias ref in {alias_mode}: {encoded_complete}"
        else:
            assert not has_ref_alias, f"Unexpected alias ref in copy mode {alias_mode}: {encoded_complete}"

        rules_json = json.dumps({"delta": delta, "bonus": bonus})
        initial_world = {
            "env": {"DEPLOY_REGION": region},
            "fs": {"/etc/ho/rules.json": rules_json},
            "kv": {},
        }
        expected_final_world = {
            "env": {"DEPLOY_REGION": region},
            "fs": {"/etc/ho/rules.json": rules_json, f"/out/{pid}.txt": f"{pid}:{final_val}"},
            "kv": {f"ho:ckpt:{pid}": {"region": region, "base": base1}},
        }

        task_dict: dict[str, Any] = {
            "id": f"wave13b-pyalias-ho-{suffix}",
            "family": fam,
            "language": "py",
            "files": files,
            "entryFile": f"{pkg}/entry.py",
            "initialLoadedFiles": [f"{pkg}/entry.py"],
            "entry": "run",
            "args": [initial_payload, alias_mode],
            "enableHandover": True,
            "handoverPressureTokens": 6144,
            "worldMode": "stateful",
            "initialWorld": initial_world,
            "expectedFinalWorld": expected_final_world,
            "expectedOutcome": {
                "kind": "return",
                "arguments": encoded_complete["arguments"],
                "value": encoded_complete["value"],
            },
            "fixture": {"calls": []},
        }

        prepared = prepare_python_task(task_dict)
        session = create_python_session(prepared)
        init_msgs = initial_messages(prepared)

        # Scripted causal execution across Phase 1 -> context.handover -> Phase 2 -> final completion
        alias_note = (
            "Preserve live $ref alias /arguments/0/auditTrail in auditRef."
            if alias_mode == "alias_audit"
            else "Preserve live $ref alias /arguments/0/metrics in metricsRef."
            if alias_mode == "alias_metrics"
            else "Return detached copy (no $ref alias) in final output."
        )
        ho_state = (
            f"Phase 1 done: region={region!r}, delta={delta}, bonus={bonus}, base={base1}. "
            f"Mutated args[0] in place: auditTrail=['init', 'p1:{region}'], metrics={{'base': {base1}}}. "
            f"Persisted kv ho:ckpt:{pid}. Next: load {pkg}/phase2.py, run_phase2(payload, st, {alias_mode!r}). {alias_note}"
        )

        actions = [
            _make_tc_msg(
                "c1_load_p1", "code.load",
                {"arguments": [{"path": f"{pkg}/phase1.py", "mode": "file"}]},
                f"Load {pkg}/phase1.py to execute Phase 1.",
            ),
            _make_tc_msg(
                "c2_env", "env.get",
                {"arguments": ["DEPLOY_REGION"]},
                "Read DEPLOY_REGION from virtual environment.",
            ),
            _make_tc_msg(
                "c3_fs_read", "fs.readText",
                {"arguments": ["/etc/ho/rules.json"]},
                "Read /etc/ho/rules.json to obtain delta and bonus.",
            ),
            _make_tc_msg(
                "c4_kv_set", "kv.set",
                {"arguments": [f"ho:ckpt:{pid}", {"region": region, "base": base1}]},
                f"Mutated payload['auditTrail'] and payload['metrics']['base']={base1}; persist KV checkpoint.",
            ),
            _make_tc_msg(
                "c5_handover", "context.handover",
                {"state": ho_state, "load": [{"path": f"{pkg}/phase2.py", "mode": "file"}], "drop_previous_code": True},
                f"Phase 1 complete. Compact context via context.handover while preserving mutated args[0] identity and preload {pkg}/phase2.py.",
            ),
            _make_tc_msg(
                "c6_kv_get", "kv.get",
                {"arguments": [f"ho:ckpt:{pid}"]},
                f"In Phase 2, read persisted checkpoint ho:ckpt:{pid}.",
            ),
            _make_tc_msg(
                "c7_fs_write", "fs.writeText",
                {"arguments": [f"/out/{pid}.txt", f"{pid}:{final_val}"]},
                f"Computed final_val={final_val}, updated payload in place, write receipt /out/{pid}.txt.",
            ),
            {
                "role": "assistant",
                "content": [
                    {"type": "thinking", "thinking": f"Phase 2 complete with alias_mode={alias_mode!r}. {alias_note}"},
                    {"type": "text", "text": "```json\n" + _json_compact(encoded_complete) + "\n```"},
                ],
            },
        ]

        segments: list[list[dict[str, Any]]] = []
        current_seg: list[dict[str, Any]] = copy.deepcopy(init_msgs)
        grade: dict[str, Any] = {}
        for act in actions:
            current_seg.append(act)
            step_res = session.step(act, 100)
            if step_res.get("compacted"):
                current_seg.extend(step_res.get("messages") or [])
                segments.append(current_seg)
                current_seg = copy.deepcopy(step_res["compactedMessages"])
            else:
                current_seg.extend(step_res.get("messages") or [])
            if step_res.get("done"):
                grade = step_res["grade"]
                break
        segments.append(current_seg)
        assert grade.get("success") is True, f"Handover alias task {task_dict['id']} failed grade: {grade}"
        assert grade.get("handoverCount") == 1, f"Expected handoverCount=1 on {task_dict['id']}"

        # Flatten messages? Wait — check how Wave 10 stores messages vs handoverSegments!
        # Full linear messages (pre-handover + tool obs + post-handover) for live replay,
        # AND handoverSegments in metadata (exact Wave 10 format!).
        linear_msgs: list[dict[str, Any]] = copy.deepcopy(init_msgs)
        # Re-run on a fresh session to record exact linear trajectory + verify replay!
        verify_sess = create_python_session(prepared)
        for act in actions:
            linear_msgs.append(act)
            vr = verify_sess.step(act, 100)
            linear_msgs.extend(vr.get("messages") or [])
            if vr.get("done"):
                assert vr["grade"].get("success") is True
                break

        row = {
            "schema": TINKER_PY_EXECUTION_SCHEMA,
            "id": prepared["id"],
            "family": prepared["family"],
            "sourceHash": prepared["sourceHash"],
            "taskHash": _sha256(_json_compact(prepared["task"])),
            "split": "train",
            "split_component": _sha256(prepared["family"]),
            "task": prepared["task"],
            "messages": linear_msgs,
            "metadata": {
                "wave": "wave13b",
                "track": "py-aliasing-handover",
                "pairId": f"{fam}:{pair}",
                "variant": alias_mode,
                "fileCount": len(files),
                "features": ["python", "multifile-code-load", "stateful-world", "context-handover", "ref-aliasing", "causal-pair"],
                "tier": 5,
                "sourceVerified": True,
                "traceFormat": "compact",
                "reasoningChannel": "thinking",
                "handoverCount": 1,
                "handoverSegments": segments,
                "traceAudit": {"replayVerified": True, "handoverCount": 1},
            },
        }
        rows.append(row)

    return rows


def main() -> int:
    parser = argparse.ArgumentParser(description="Build Wave 13B Python multi-file I/O + $ref aliasing dataset.")
    parser.add_argument("--output", type=Path, default=DEFAULT_OUT)
    args = parser.parse_args()
    args.output.parent.mkdir(parents=True, exist_ok=True)

    part_a_specs = build_part_a_multifile_io_tasks()
    part_b_specs = build_part_b_single_and_multifile_aliasing_tasks()
    all_specs = part_a_specs + part_b_specs

    rows: list[dict[str, Any]] = []
    ref_encoded_count = 0
    parallel_batched_turns = 0

    for idx, spec in enumerate(all_specs, start=1):
        is_multi = isinstance(spec.get("files"), dict)
        exported = export_python_example(
            spec,
            trace_format="compact",
            reasoning_channel="thinking",
            batch_parallel_reads=is_multi,
            max_batch_size=6,
        )
        if not exported.get("metadata", {}).get("traceAudit", {}).get("replayVerified"):
            raise RuntimeError(f"Replay audit failed for {spec['id']}")

        # Check $ref / $py:ref presence in final assistant turn for telemetry
        last_msg_s = _json_compact(exported["messages"][-1])
        if ('"$ref"' in last_msg_s) or ('\\"$py\\":\\"ref\\"' in last_msg_s) or ('"$py":"ref"' in last_msg_s):
            ref_encoded_count += 1
        for msg in exported["messages"]:
            if msg.get("role") == "assistant" and isinstance(msg.get("tool_calls"), list) and len(msg["tool_calls"]) > 1:
                parallel_batched_turns += 1

        row = {
            "schema": exported["schema"],
            "id": exported["id"],
            "family": exported["family"],
            "sourceHash": exported["sourceHash"],
            "taskHash": _sha256(_json_compact(exported["task"])),
            "split": "train",
            "split_component": _sha256(exported["family"]),
            "task": exported["task"],
            "messages": exported["messages"],
            "metadata": exported["metadata"],
        }
        rows.append(row)
        if idx % 10 == 0 or idx == len(all_specs):
            print(f"[wave13b-py] verified {idx}/{len(all_specs)} (last={spec['id']}, msgs={len(row['messages'])})", file=sys.stderr, flush=True)

    # Family 20: 4 stateful-world + context.handover alias-preservation tasks
    ho_rows = build_family20_handover_alias_rows()
    for r in ho_rows:
        lm = _json_compact(r["messages"][-1])
        if ('"$ref"' in lm) or ('\\"$py\\":\\"ref\\"' in lm) or ('"$py":"ref"' in lm):
            ref_encoded_count += 1
    rows.extend(ho_rows)
    print(f"[wave13b-py] verified +{len(ho_rows)} handover-alias tasks (total={len(rows)})", file=sys.stderr, flush=True)

    with args.output.open("w", encoding="utf-8") as fh:
        for r in rows:
            fh.write(_json_compact(r) + "\n")

    families = {r["family"] for r in rows}
    pairs = {r["metadata"]["pairId"] for r in rows}
    print(json.dumps({
        "output": str(args.output),
        "totalTasks": len(rows),
        "partATasks": len(part_a_specs),
        "partBTasks": len(part_b_specs) + len(ho_rows),
        "families": len(families),
        "causalPairs": len(pairs),
        "refEncodedRows": ref_encoded_count,
        "parallelBatchedTurns": parallel_batched_turns,
    }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
