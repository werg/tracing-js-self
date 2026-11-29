#!/usr/bin/env python3
"""Wave 12B Unified Dataset Builder, 2x Live Bridge Verifier & 5-Axis Zero-Leakage Auditor.

Combines:
  - Track A (tools/tinker-build-wave12b-oss-handover.py):
      120 large real-world OSS multi-file JS/TS & Python `context.handover` tasks
      (60 JS/TS + 60 Python across 24 distinct real-world OSS repos, 15-65 files, 18K-50K repo tokens,
      48 counterfactual causal pairs, 24 chained 2-hop handovers, batched parallel commutative reads).
  - Track B (tools/tinker-build-wave12b-sql.py):
      102 hard multi-table SQL edge-case & large on-demand DB planning tasks
      across 17 brand-new 6-10-table schemas (51 outcome-divergent counterfactual pairs).

Grand Total: 222 verified pre-exported tasks (>= 180 target), 99 counterfactual causal pairs (>= 72 target).

Verification (RAM-safe concurrency <= 3):
  1. 100% 2x live bridge replay through `tools/tinker-execution.mjs` (JS/TS) and
     `tools/tinker-execution-py.py` with PYTHONHASHSEED=101 & 202 (Python & SQL),
     including full `compacted: true` fresh-window continuation replay for Track A and
     `worldMode: "stateful"` / batched `db.*` replay for Track B.
  2. Strict exact `cl100k_base` token budgets:
       initialPromptTokens <= 40,000
       totalContextTokens  <= 62,000
       maxTurnTokens       <= 18,000
  3. 100% counterfactual causal pair verification (48 Track A prefix-invariant + 51 Track B outcome-divergent).
  4. 5-Axis Zero-Leakage Audit against:
       - /home/werg/tracing-js-self/runs/realexecbench-v1/{benchmark.jsonl,manifest.json}
       - /home/werg/tracing-js-self/runs/polyglot-bench-v1/benchmark.jsonl
       - /home/werg/tracing-js-self/runs/messy-v6-stage8/eval-manifest-260.json
     Plus zero duplicate task_id / sourceHash vs:
       - /home/werg/tracing-js-self/runs/messy-v10-stage12/stage12-polyglot-merged.jsonl
       - /home/werg/tracing-js-self/runs/wave10-handover/tasks.jsonl
       - /home/werg/tracing-js-self/runs/wave12a-oss-polyglot-wasm/tasks.jsonl
  5. Writes runs/wave12b-oss-handover-sql/{tasks.jsonl,audit.json} and copies both to
     /home/werg/tracing-js-self/runs/wave12b-oss-handover-sql/.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import copy
from datetime import datetime, timezone
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import queue
import shutil
import sqlite3
import subprocess
import sys
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[1]
_TRAINING_DIR = str(_REPO_ROOT / "training")
if _TRAINING_DIR not in sys.path:
    sys.path.insert(0, _TRAINING_DIR)

_VENV_SITE = Path("/home/werg/tracing-js-self/.venv-tinker/lib")
if _VENV_SITE.exists():
    for _sp in sorted(_VENV_SITE.glob("python*/site-packages")):
        if str(_sp) not in sys.path:
            sys.path.append(str(_sp))

import tiktoken  # type: ignore[import-not-found]  # noqa: E402

from tinker_py.execution import assistant_thinking_text, assistant_visible_text  # noqa: E402
from tinker_sql.execution import (  # noqa: E402
    SQL_ONDEMAND_TOOLS,
    TINKER_SQL_EXECUTION_SCHEMA,
    audit_sql_supervision,
)

ENC = tiktoken.get_encoding("cl100k_base")

DEFAULT_OUT_DIR = _REPO_ROOT / "runs/wave12b-oss-handover-sql"
DEFAULT_MAIN_COPY_DIR = Path("/home/werg/tracing-js-self/runs/wave12b-oss-handover-sql")
DEFAULT_CLONE_ROOT = Path("/tmp/wave12b-repos")

DEFAULT_REALEXEC_BENCHMARK = Path("/home/werg/tracing-js-self/runs/realexecbench-v1/benchmark.jsonl")
DEFAULT_REALEXEC_MANIFEST = Path("/home/werg/tracing-js-self/runs/realexecbench-v1/manifest.json")
DEFAULT_POLYGLOT_BENCHMARK = Path("/home/werg/tracing-js-self/runs/polyglot-bench-v1/benchmark.jsonl")
DEFAULT_STAGE8_MANIFEST = Path("/home/werg/tracing-js-self/runs/messy-v6-stage8/eval-manifest-260.json")
DEFAULT_STAGE12_CORPUS = Path("/home/werg/tracing-js-self/runs/messy-v10-stage12/stage12-polyglot-merged.jsonl")
DEFAULT_WAVE10_CORPUS = Path("/home/werg/tracing-js-self/runs/wave10-handover/tasks.jsonl")
DEFAULT_WAVE12A_CORPUS = Path("/home/werg/tracing-js-self/runs/wave12a-oss-polyglot-wasm/tasks.jsonl")

MAX_INITIAL_PROMPT_TOKENS = 40_000
MAX_TOTAL_CONTEXT_TOKENS = 62_000
MAX_TURN_TOKENS = 18_000


def _json_compact(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _count_tokens(text: str) -> int:
    return len(ENC.encode(text, disallowed_special=()))


def _msg_text_for_tokens(msg: dict[str, Any]) -> str:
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


def _msg_visible_text(msg: dict[str, Any]) -> str:
    content = msg.get("content", "")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(
            str(p.get("text", ""))
            for p in content
            if isinstance(p, dict) and p.get("type") in ("text", "output_text")
        )
    return ""


def _load_module(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, str(path))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ---------------------------------------------------------------------------
# Persistent Live Bridge Worker Clients (JS & Python/SQL with PYTHONHASHSEED)
# ---------------------------------------------------------------------------

class _LineWorkerClient:
    def __init__(self, cmd: list[str], *, env: dict[str, str] | None = None, label: str = "worker") -> None:
        self.label = label
        self._seq = 0
        self._proc = subprocess.Popen(
            cmd,
            cwd=str(_REPO_ROOT),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            bufsize=1,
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
            raise RuntimeError(f"Worker {self.label} exited during {op}: {err[-600:]}")
        resp = json.loads(line)
        if not resp.get("ok"):
            raise RuntimeError(f"Worker {self.label} {op} failed: {resp.get('error')}")
        return resp["result"]

    def close(self) -> None:
        try:
            if self._proc.stdin:
                self._proc.stdin.close()
            self._proc.wait(timeout=3)
        except Exception:
            self._proc.kill()
            self._proc.wait()


def _spawn_js_worker(label: str) -> _LineWorkerClient:
    w = _LineWorkerClient(["node", str(_REPO_ROOT / "tools/tinker-execution.mjs")], label=label)
    h = w.request("health")
    assert h.get("schema") == "readable-js-execution/1", f"Unexpected JS bridge health: {h}"
    return w


def _spawn_py_worker(hash_seed: int, label: str) -> _LineWorkerClient:
    env = dict(os.environ)
    env["PYTHONHASHSEED"] = str(hash_seed)
    w = _LineWorkerClient([sys.executable, str(_REPO_ROOT / "tools/tinker-execution-py.py")], env=env, label=label)
    h = w.request("health", language="sql")
    assert h.get("schema") == TINKER_SQL_EXECUTION_SCHEMA, f"Unexpected Py/SQL bridge health: {h}"
    return w


# ---------------------------------------------------------------------------
# Track A 2x Live Bridge Replay & Verification
# ---------------------------------------------------------------------------

def _replay_track_a_once(
    worker: _LineWorkerClient,
    task_obj: dict[str, Any],
    actions: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[list[dict[str, Any]]], dict[str, Any], list[dict[str, Any]]]:
    started = worker.request("start", task=task_obj)
    sid = started["sessionId"]
    init_msgs = copy.deepcopy(started["messages"])
    linear_msgs = copy.deepcopy(init_msgs)
    segments: list[list[dict[str, Any]]] = []
    active_seg = copy.deepcopy(init_msgs)
    compacted_snaps: list[dict[str, Any]] = []
    grade: dict[str, Any] = {}
    try:
        gen_tok = 0
        for act in actions:
            gen_tok += 10
            linear_msgs.append(copy.deepcopy(act))
            active_seg.append(copy.deepcopy(act))
            resp = worker.request("step", sessionId=sid, action=act, generatedTokens=gen_tok)
            obs_list = resp.get("messages") or []
            linear_msgs.extend(copy.deepcopy(obs_list))
            if resp.get("compacted"):
                segments.append(active_seg)
                compacted_msgs = copy.deepcopy(resp["compactedMessages"])
                compacted_snaps.append({
                    "handoverCount": resp.get("handoverCount"),
                    "compactedMessages": compacted_msgs,
                })
                linear_msgs.append(copy.deepcopy(compacted_msgs[-1]))
                active_seg = compacted_msgs
            else:
                active_seg.extend(copy.deepcopy(obs_list))
            if resp.get("done"):
                grade = resp["grade"]
                break
        segments.append(active_seg)
        if not grade:
            grade = worker.request("grade", sessionId=sid, totalGeneratedTokens=gen_tok)
        return linear_msgs, segments, grade, compacted_snaps
    finally:
        worker.request("close", sessionId=sid)


def _verify_track_a_candidate(
    cand: dict[str, Any],
    js_pool_a: queue.Queue[_LineWorkerClient],
    js_pool_b: queue.Queue[_LineWorkerClient],
    py_pool_101: queue.Queue[_LineWorkerClient],
    py_pool_202: queue.Queue[_LineWorkerClient],
) -> dict[str, Any]:
    is_py = cand["is_py"]
    task_id = cand["id"]
    task_obj = cand["task_obj"]
    actions = cand["actions"]
    case = cand["case"]

    if is_py:
        w1 = py_pool_101.get()
        w2 = py_pool_202.get()
    else:
        w1 = js_pool_a.get()
        w2 = js_pool_b.get()
    try:
        lin1, seg1, g1, snap1 = _replay_track_a_once(w1, task_obj, actions)
        lin2, seg2, g2, snap2 = _replay_track_a_once(w2, task_obj, actions)
    finally:
        if is_py:
            py_pool_101.put(w1)
            py_pool_202.put(w2)
        else:
            js_pool_a.put(w1)
            js_pool_b.put(w2)

    if not (g1.get("success") and g2.get("success")):
        raise AssertionError(f"{task_id}: Track A live bridge replay failed: g1={g1}, g2={g2}")
    if lin1 != lin2 or seg1 != seg2 or snap1 != snap2:
        raise AssertionError(f"{task_id}: Track A 2x live replay non-deterministic")

    expected_ho = 2 if case["chained_handover"] else 1
    if g1.get("handoverCount") != expected_ho or len(snap1) != expected_ho:
        raise AssertionError(f"{task_id}: expected handoverCount={expected_ho}, got {g1.get('handoverCount')}")

    parallel_turns = sum(
        1 for m in lin1 if m.get("role") == "assistant" and isinstance(m.get("tool_calls"), list) and len(m["tool_calls"]) >= 2
    )
    if parallel_turns < 1:
        raise AssertionError(f"{task_id}: expected >= 1 batched parallel tool turn")

    # Token budgets (cl100k_base)
    init_prefix: list[dict[str, Any]] = []
    for m in lin1:
        if m.get("role") == "assistant":
            break
        init_prefix.append(m)
    init_toks = _count_tokens(_json_compact(init_prefix))
    lin_toks = _count_tokens(_json_compact(lin1))
    seg_toks = [_count_tokens(_json_compact(seg)) for seg in seg1]
    total_toks = max(lin_toks, max(seg_toks))
    max_turn_toks = max((_count_tokens(_msg_text_for_tokens(m)) for m in lin1 if m.get("role") == "assistant"), default=0)

    if init_toks > MAX_INITIAL_PROMPT_TOKENS:
        raise AssertionError(f"{task_id}: initialPromptTokens={init_toks} > {MAX_INITIAL_PROMPT_TOKENS}")
    if total_toks > MAX_TOTAL_CONTEXT_TOKENS:
        raise AssertionError(f"{task_id}: totalContextTokens={total_toks} > {MAX_TOTAL_CONTEXT_TOKENS}")
    if max_turn_toks > MAX_TURN_TOKENS:
        raise AssertionError(f"{task_id}: maxTurnTokens={max_turn_toks} > {MAX_TURN_TOKENS}")

    first_user = next((m for m in init_prefix if m.get("role") == "user"), None)
    prompt_hash = _sha256(first_user["content"]) if first_user and isinstance(first_user.get("content"), str) else ""
    split_component = _sha256(f"wave12b-oss-handover:{cand['family']}:{cand['repo']}")[:32]

    features = [
        "wave12b",
        "real-oss-multifile",
        "large-repo-18k-50k",
        "code-outline-load",
        "code-imports-load",
        "batched-parallel-reads",
        "context-handover-compaction",
        "stateful-virtual-world",
        "alias-preservation",
        "effectful-http-io",
    ]
    if case["chained_handover"]:
        features.append("chained-handover")
    if case["pair_id"]:
        features.append("counterfactual-causal-pair")
    if case["pair_kind"] == "phase2-1line-source-mutation":
        features.append("phase2-source-mutation-pair")

    return {
        "schema": cand["schema"],
        "id": task_id,
        "family": cand["family"],
        "sourceHash": cand["source_hash"],
        "split_component": split_component,
        "language": cand["language"],
        "task": task_obj,
        "messages": lin1,
        "metadata": {
            "wave": "wave12b-oss-handover-sql",
            "track": "track-a-oss-handover",
            "ossRepo": cand["repo"],
            "tier": 5 if (case["chained_handover"] or case["pair_kind"] == "phase2-1line-source-mutation") else 4,
            "features": sorted(set(features)),
            "multifile": True,
            "fileCount": cand["file_count"],
            "repoTokensCl100k": cand["repo_tokens"],
            "entryFile": cand["entry_file"],
            "enableHandover": True,
            "handoverCount": expected_ho,
            "handoverStyle": "object" if case["object_style_handover"] else "wrapped-array",
            "parallelBatchedToolTurns": parallel_turns,
            "counterfactualPairId": case["pair_id"],
            "counterfactualPairKind": case["pair_kind"],
            "counterfactualVariant": case["pair_variant"],
            "externalCalls": int(g1.get("externalCalls", 0)),
            "worldCalls": int(g1.get("worldCalls", 0)),
            "codeLoadCalls": int(g1.get("codeLoadCalls", 0)),
            "codeLoadBytes": int(g1.get("codeLoadBytes", 0)),
            "initialPromptTokens": init_toks,
            "totalContextTokens": total_toks,
            "linearContextTokens": lin_toks,
            "segmentContextTokens": seg_toks,
            "maxTurnTokens": max_turn_toks,
            "tokenizer": "cl100k_base",
            "promptHash": prompt_hash,
            "liveBridge2xVerified": True,
            "hashSeedsVerified": [101, 202] if is_py else ["node-1", "node-2"],
            "handoverSegments": {f"segment{idx}": seg for idx, seg in enumerate(seg1)},
        },
    }


# ---------------------------------------------------------------------------
# Track B 2x Live Bridge Replay & Verification
# ---------------------------------------------------------------------------

def _replay_sql_live(worker: _LineWorkerClient, exported: dict[str, Any]) -> dict[str, Any]:
    started = worker.request("start", task=exported["task"])
    sid = started["sessionId"]
    init_msgs = started["messages"]
    msgs = exported["messages"]
    if msgs[: len(init_msgs)] != init_msgs:
        worker.request("close", sessionId=sid)
        raise AssertionError(f"{exported['id']}: SQL initial prompt mismatch on live bridge replay")
    idx = len(init_msgs)
    last_grade: dict[str, Any] = {}
    try:
        while idx < len(msgs):
            asst = msgs[idx]
            idx += 1
            if asst.get("role") != "assistant":
                raise AssertionError(f"{exported['id']}: expected assistant message at {idx - 1}")
            action = asst if asst.get("tool_calls") else _msg_visible_text(asst)
            res = worker.request("step", sessionId=sid, action=action, generatedTokens=0)
            for obs in res.get("messages", []):
                if idx >= len(msgs) or msgs[idx] != obs:
                    raise AssertionError(f"{exported['id']}: SQL tool observation mismatch at {idx}")
                idx += 1
            if res.get("done"):
                last_grade = res.get("grade") or worker.request("grade", sessionId=sid, totalGeneratedTokens=0)
                if idx != len(msgs):
                    raise AssertionError(f"{exported['id']}: trailing messages after done")
                break
        if not last_grade.get("success"):
            raise AssertionError(f"{exported['id']}: SQL live replay failed: {last_grade}")
        return last_grade
    finally:
        worker.request("close", sessionId=sid)


def _verify_track_b_task(
    task: dict[str, Any],
    py_pool_101: queue.Queue[_LineWorkerClient],
    py_pool_202: queue.Queue[_LineWorkerClient],
) -> dict[str, Any]:
    w1 = py_pool_101.get()
    w2 = py_pool_202.get()
    try:
        exp1 = w1.request("export", task=task, traceFormat="compact", reasoningChannel="thinking")
        exp2 = w2.request("export", task=task, traceFormat="compact", reasoningChannel="thinking")
        if _json_compact(exp1) != _json_compact(exp2):
            raise AssertionError(f"{task['id']}: non-deterministic SQL export across PYTHONHASHSEED 101 vs 202")
        g1 = _replay_sql_live(w1, exp1)
        g2 = _replay_sql_live(w2, exp2)
        if not (g1.get("success") and g2.get("success")):
            raise AssertionError(f"{task['id']}: SQL 2x live replay failed")
    finally:
        py_pool_101.put(w1)
        py_pool_202.put(w2)

    msgs = exp1["messages"]
    init_msgs = [m for m in msgs if m.get("role") in ("system", "tool_declare")]
    first_user = next((m for m in msgs if m.get("role") == "user"), None)
    if first_user is not None:
        init_msgs.append(first_user)
    init_toks = _count_tokens(_json_compact(init_msgs))
    total_toks = _count_tokens(_json_compact(msgs))
    max_turn_toks = max((_count_tokens(_msg_text_for_tokens(m)) for m in msgs if m.get("role") == "assistant"), default=0)

    if init_toks > MAX_INITIAL_PROMPT_TOKENS:
        raise AssertionError(f"{task['id']}: initialPromptTokens={init_toks} > {MAX_INITIAL_PROMPT_TOKENS}")
    if total_toks > MAX_TOTAL_CONTEXT_TOKENS:
        raise AssertionError(f"{task['id']}: totalContextTokens={total_toks} > {MAX_TOTAL_CONTEXT_TOKENS}")
    if max_turn_toks > MAX_TURN_TOKENS:
        raise AssertionError(f"{task['id']}: maxTurnTokens={max_turn_toks} > {MAX_TURN_TOKENS}")

    if task.get("sqlMode") == "ondemand":
        ta = exp1["metadata"]["traceAudit"]
        if ta.get("batchedToolTurns", 0) < 1:
            raise AssertionError(f"{task['id']}: ondemand SQL task must have >= 1 batched tool turn")
        if ta.get("dbToolCalls", 0) < 2:
            raise AssertionError(f"{task['id']}: ondemand SQL task must have >= 2 db tool calls")
        tool_decl = json.loads(msgs[1]["content"])
        decl_names = [t["function"]["name"] for t in tool_decl]
        if decl_names != list(SQL_ONDEMAND_TOOLS) or "db.explain_hint" in decl_names:
            raise AssertionError(f"{task['id']}: invalid SQL tool_declare: {decl_names}")

    split_component = _sha256(f"wave12b-sql:{exp1['family']}:{exp1['sourceHash']}")[:32]
    prompt_hash = _sha256(first_user["content"]) if first_user and isinstance(first_user.get("content"), str) else ""

    row = dict(exp1)
    row["split_component"] = split_component
    row["metadata"] = {
        **exp1["metadata"],
        "wave": "wave12b-oss-handover-sql",
        "track": "track-b-hard-sql",
        "initialPromptTokens": init_toks,
        "totalContextTokens": total_toks,
        "maxTurnTokens": max_turn_toks,
        "tokenizer": "cl100k_base",
        "promptHash": prompt_hash,
        "liveBridge2xVerified": True,
        "hashSeedsVerified": [101, 202],
    }
    return row


# ---------------------------------------------------------------------------
# Track A Causal Pair Invariance Audit & 5-Axis Zero-Leakage + Corpus Dedup
# ---------------------------------------------------------------------------

def _verify_track_a_causal_pairs(track_a_rows: list[dict[str, Any]]) -> dict[str, Any]:
    by_pair: dict[str, list[dict[str, Any]]] = {}
    for row in track_a_rows:
        pid = row["metadata"].get("counterfactualPairId")
        if pid:
            by_pair.setdefault(pid, []).append(row)

    http_pairs = 0
    mut_pairs = 0
    for pid, members in sorted(by_pair.items()):
        if len(members) != 2:
            raise AssertionError(f"Track A pair {pid} expected 2 tasks, found {len(members)}")
        left, right = sorted(members, key=lambda r: r["id"])
        l_msgs, r_msgs = left["messages"], right["messages"]
        l_pref = next(i for i, m in enumerate(l_msgs) if m.get("role") == "assistant")
        r_pref = next(i for i, m in enumerate(r_msgs) if m.get("role") == "assistant")
        if l_pref != r_pref or l_msgs[:l_pref] != r_msgs[:l_pref]:
            raise AssertionError(f"Track A causal pair {pid} initial public prompts differ!")

        div_idx = None
        for idx in range(l_pref, min(len(l_msgs), len(r_msgs))):
            if l_msgs[idx] != r_msgs[idx]:
                div_idx = idx
                break
        if div_idx is None:
            raise AssertionError(f"Track A causal pair {pid} never diverged!")

        pair_kind = left["metadata"].get("counterfactualPairKind")
        l_role, r_role = l_msgs[div_idx].get("role"), r_msgs[div_idx].get("role")
        if pair_kind == "http-world-flip":
            if l_role != "tool" or r_role != "tool":
                raise AssertionError(f"HTTP pair {pid} diverged at non-tool index {div_idx} ({l_role}, {r_role})")
            http_pairs += 1
        elif pair_kind == "phase2-1line-source-mutation":
            # Divergence occurs ONLY at bridge-generated handover continuation observation (non-assistant!)
            if l_role not in ("tool", "user") or r_role not in ("tool", "user"):
                raise AssertionError(f"Mutation pair {pid} diverged at assistant index {div_idx} ({l_role}, {r_role})")
            if left["sourceHash"] == right["sourceHash"]:
                raise AssertionError(f"Mutation pair {pid} failed to produce distinct sourceHash!")
            mut_pairs += 1
        else:
            raise AssertionError(f"Unknown pair_kind {pair_kind} for {pid}")

        if l_msgs[-1] == r_msgs[-1]:
            raise AssertionError(f"Track A causal pair {pid} ended with identical final completions!")

    return {
        "totalPairs": http_pairs + mut_pairs,
        "httpWorldFlipPairs": http_pairs,
        "phase2SourceMutationPairs": mut_pairs,
        "allCausalPrefixInvariant": True,
    }


def _norm_repo(val: str) -> str:
    return val.lower().replace("https://github.com/", "").replace(".git", "").replace("__", "/").strip("/")


def _collect_forbidden_references(paths: list[Path]) -> dict[str, set[str]]:
    forbidden: dict[str, set[str]] = {
        "task_id": set(),
        "family": set(),
        "sourceHash": set(),
        "split_component": set(),
        "fileOrPromptSha256": set(),
        "ossRepo": set(),
    }
    for p in paths:
        if not p.exists():
            continue
        if p.suffix == ".jsonl":
            with p.open("r", encoding="utf-8") as fh:
                for line in fh:
                    if not line.strip():
                        continue
                    row = json.loads(line)
                    if isinstance(row.get("id"), str):
                        forbidden["task_id"].add(row["id"])
                    if isinstance(row.get("family"), str):
                        forbidden["family"].add(row["family"])
                    if isinstance(row.get("sourceHash"), str):
                        forbidden["sourceHash"].add(row["sourceHash"])
                    if isinstance(row.get("split_component"), str):
                        forbidden["split_component"].add(row["split_component"])
                    t = row.get("task") or {}
                    if isinstance(t.get("source"), str):
                        forbidden["fileOrPromptSha256"].add(_sha256(t["source"]))
                    if isinstance(t.get("files"), dict):
                        for content in t["files"].values():
                            if isinstance(content, str):
                                forbidden["fileOrPromptSha256"].add(_sha256(content))
                    msgs = row.get("messages")
                    if isinstance(msgs, list):
                        for m in msgs:
                            if isinstance(m, dict) and m.get("role") == "user" and isinstance(m.get("content"), str):
                                forbidden["fileOrPromptSha256"].add(_sha256(m["content"]))
                                break
                    md = row.get("metadata") or {}
                    for k, v in md.items():
                        if "repo" in k.lower() and isinstance(v, str) and v.strip():
                            forbidden["ossRepo"].add(_norm_repo(v))
        elif p.suffix == ".json":
            obj = json.loads(p.read_text(encoding="utf-8"))
            for key, target in (
                ("task_ids", "task_id"), ("ids", "task_id"),
                ("families", "family"),
                ("source_hashes", "sourceHash"), ("sourceHashes", "sourceHash"),
                ("split_components", "split_component"),
            ):
                vals = obj.get(key)
                if isinstance(vals, list):
                    forbidden[target].update(str(v) for v in vals)
            for tr in (obj.get("tracks") or {}).values():
                if isinstance(tr, dict):
                    for pid in tr.get("pair_ids") or []:
                        if isinstance(pid, str):
                            forbidden["family"].add(pid)
            splits = obj.get("splits", obj)
            if isinstance(splits, dict):
                for split_ids in splits.values():
                    if isinstance(split_ids, list):
                        for tid in split_ids:
                            if isinstance(tid, str):
                                forbidden["task_id"].add(tid)
    return forbidden


def _run_5axis_leakage_audit(rows: list[dict[str, Any]], ref_paths: list[Path]) -> dict[str, Any]:
    forbidden = _collect_forbidden_references(ref_paths)
    overlaps: dict[str, list[str]] = {
        "task_id": [],
        "family": [],
        "sourceHash": [],
        "split_component": [],
        "fileOrPromptSha256": [],
        "ossRepo": [],
    }
    for row in rows:
        if row["id"] in forbidden["task_id"]:
            overlaps["task_id"].append(row["id"])
        if row["family"] in forbidden["family"]:
            overlaps["family"].append(row["family"])
        if row["sourceHash"] in forbidden["sourceHash"]:
            overlaps["sourceHash"].append(row["sourceHash"])
        if row["split_component"] in forbidden["split_component"]:
            overlaps["split_component"].append(row["split_component"])
        ph = (row.get("metadata") or {}).get("promptHash")
        if isinstance(ph, str) and ph and ph in forbidden["fileOrPromptSha256"]:
            overlaps["fileOrPromptSha256"].append(f"prompt:{row['id']}")
        files = (row.get("task") or {}).get("files") or {}
        for fp, content in files.items():
            if _sha256(content) in forbidden["fileOrPromptSha256"]:
                overlaps["fileOrPromptSha256"].append(f"{row['id']}:{fp}")
        repo = (row.get("metadata") or {}).get("ossRepo")
        if isinstance(repo, str) and _norm_repo(repo) in forbidden["ossRepo"]:
            overlaps["ossRepo"].append(f"{row['id']}:{repo}")

    passed = all(len(v) == 0 for v in overlaps.values())
    if not passed:
        raise AssertionError(f"5-axis leakage audit FAILED: { {k: v[:5] for k, v in overlaps.items() if v} }")
    return {
        "passed": True,
        "checkedReferences": [str(p) for p in ref_paths if p.exists()],
        "referenceCounts": {k: len(v) for k, v in forbidden.items()},
        "overlapCounts": {k: len(v) for k, v in overlaps.items()},
    }


def _run_corpus_dedup_audit(rows: list[dict[str, Any]], corpus_paths: list[Path]) -> dict[str, Any]:
    existing_ids: set[str] = set()
    existing_hashes: set[str] = set()
    checked: dict[str, int] = {}
    for p in corpus_paths:
        if not p.exists():
            continue
        cnt = 0
        with p.open("r", encoding="utf-8") as fh:
            for line in fh:
                if not line.strip():
                    continue
                cnt += 1
                r = json.loads(line)
                if isinstance(r.get("id"), str):
                    existing_ids.add(r["id"])
                if isinstance(r.get("sourceHash"), str):
                    existing_hashes.add(r["sourceHash"])
        checked[str(p)] = cnt

    seen_internal: set[str] = set()
    internal_dups = 0
    dup_ids: list[str] = []
    dup_hashes: list[str] = []
    for row in rows:
        if row["id"] in seen_internal:
            internal_dups += 1
        seen_internal.add(row["id"])
        if row["id"] in existing_ids:
            dup_ids.append(row["id"])
        if row["sourceHash"] in existing_hashes:
            dup_hashes.append(f"{row['id']}:{row['sourceHash'][:12]}")

    passed = internal_dups == 0 and not dup_ids and not dup_hashes
    if not passed:
        raise AssertionError(f"Corpus dedup audit FAILED: internal={internal_dups}, dup_ids={dup_ids[:5]}, dup_hashes={dup_hashes[:5]}")
    return {
        "passed": True,
        "checkedCorpora": checked,
        "internalDuplicateIds": internal_dups,
        "duplicateTaskIdVsExisting": len(dup_ids),
        "duplicateSourceHashVsExisting": len(dup_hashes),
    }


def _token_stats(vals: list[int]) -> dict[str, Any]:
    s = sorted(vals)
    return {
        "count": len(s),
        "min": s[0],
        "p50": s[len(s) // 2],
        "p95": s[int(len(s) * 0.95)],
        "max": s[-1],
        "mean": round(sum(s) / len(s), 2),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR)
    parser.add_argument("--copy-to", type=Path, default=DEFAULT_MAIN_COPY_DIR)
    parser.add_argument("--clone-root", type=Path, default=DEFAULT_CLONE_ROOT)
    parser.add_argument("--jobs", type=int, default=3, help="Worker concurrency (hard-capped at <= 3 for RAM safety).")
    parser.add_argument("--skip-copy", action="store_true")
    args = parser.parse_args(argv)

    jobs = max(1, min(3, int(args.jobs)))

    mod_a = _load_module("wave12b_oss_handover", _REPO_ROOT / "tools/tinker-build-wave12b-oss-handover.py")
    mod_b = _load_module("wave12b_sql", _REPO_ROOT / "tools/tinker-build-wave12b-sql.py")

    print("[Wave 12B] Building Track A (real-world OSS handover) & Track B (hard SQL) candidates...", file=sys.stderr, flush=True)
    track_a_cands = mod_a.build_track_a_candidates(args.clone_root)
    track_b_tasks = mod_b.build_all_wave12b_sql_tasks()
    print(
        f"[Wave 12B] Candidates ready: Track A={len(track_a_cands)} (24 OSS repos), "
        f"Track B={len(track_b_tasks)} (17 SQL schemas), total={len(track_a_cands) + len(track_b_tasks)}, jobs={jobs}",
        file=sys.stderr,
        flush=True,
    )

    # Spawn bounded worker pools (<= 3 per pool for RAM safety)
    js_workers_a = [_spawn_js_worker(f"js-a-{i}") for i in range(jobs)]
    js_workers_b = [_spawn_js_worker(f"js-b-{i}") for i in range(jobs)]
    py_workers_101 = [_spawn_py_worker(101, f"py-101-{i}") for i in range(jobs)]
    py_workers_202 = [_spawn_py_worker(202, f"py-202-{i}") for i in range(jobs)]

    js_pool_a: queue.Queue[_LineWorkerClient] = queue.Queue()
    js_pool_b: queue.Queue[_LineWorkerClient] = queue.Queue()
    py_pool_101: queue.Queue[_LineWorkerClient] = queue.Queue()
    py_pool_202: queue.Queue[_LineWorkerClient] = queue.Queue()
    for w in js_workers_a:
        js_pool_a.put(w)
    for w in js_workers_b:
        js_pool_b.put(w)
    for w in py_workers_101:
        py_pool_101.put(w)
    for w in py_workers_202:
        py_pool_202.put(w)

    track_a_rows: list[dict[str, Any]] = []
    track_b_rows: list[dict[str, Any]] = []
    failures: list[dict[str, str]] = []

    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=jobs) as ex:
            futs_a = {
                ex.submit(_verify_track_a_candidate, c, js_pool_a, js_pool_b, py_pool_101, py_pool_202): c
                for c in track_a_cands
            }
            done_a = 0
            for fut in concurrent.futures.as_completed(futs_a):
                c = futs_a[fut]
                done_a += 1
                try:
                    track_a_rows.append(fut.result())
                except Exception as exc:
                    failures.append({"track": "A", "id": c["id"], "error": f"{type(exc).__name__}: {exc}"})
                    print(f"  [FAIL A] {c['id']}: {exc}", file=sys.stderr, flush=True)
                if done_a % 30 == 0 or done_a == len(track_a_cands):
                    print(f"  [Track A] 2x live-replayed {done_a}/{len(track_a_cands)} (ok={len(track_a_rows)}, fail={len(failures)})", file=sys.stderr, flush=True)

            futs_b = {
                ex.submit(_verify_track_b_task, t, py_pool_101, py_pool_202): t
                for t in track_b_tasks
            }
            done_b = 0
            for fut in concurrent.futures.as_completed(futs_b):
                t = futs_b[fut]
                done_b += 1
                try:
                    track_b_rows.append(fut.result())
                except Exception as exc:
                    failures.append({"track": "B", "id": t["id"], "error": f"{type(exc).__name__}: {exc}"})
                    print(f"  [FAIL B] {t['id']}: {exc}", file=sys.stderr, flush=True)
                if done_b % 30 == 0 or done_b == len(track_b_tasks):
                    print(f"  [Track B] 2x live-replayed {done_b}/{len(track_b_tasks)} (ok={len(track_b_rows)}, fail={len(failures)})", file=sys.stderr, flush=True)
    finally:
        for w in (*js_workers_a, *js_workers_b, *py_workers_101, *py_workers_202):
            w.close()

    if failures:
        print(json.dumps({"failures": failures[:20], "totalFailures": len(failures)}, indent=2), file=sys.stderr)
        return 1

    # Deterministic ordering
    order_a = {c["id"]: i for i, c in enumerate(track_a_cands)}
    order_b = {t["id"]: i for i, t in enumerate(track_b_tasks)}
    track_a_rows.sort(key=lambda r: order_a[r["id"]])
    track_b_rows.sort(key=lambda r: order_b[r["id"]])
    all_rows = [*track_a_rows, *track_b_rows]

    # Audits: Causal pairs (Track A + Track B), 5-Axis Zero-Leakage, Corpus Dedup
    track_a_causal = _verify_track_a_causal_pairs(track_a_rows)
    sql_sup_audit = audit_sql_supervision([r["task"] for r in track_b_rows], {"formats": ["compact", "actions-only"]})
    sql_non_outcome_div = [p for p in sql_sup_audit["causalPairs"] if not p["outcomeDiverged"]]
    if not (sql_sup_audit["valid"] and sql_sup_audit["allReplayed"]) or sql_non_outcome_div:
        raise AssertionError(f"Track B SQL supervision audit failed: nonOutcomeDiverged={sql_non_outcome_div[:5]}")

    leakage_audit = _run_5axis_leakage_audit(
        all_rows,
        [
            DEFAULT_REALEXEC_BENCHMARK,
            DEFAULT_REALEXEC_MANIFEST,
            DEFAULT_POLYGLOT_BENCHMARK,
            DEFAULT_STAGE8_MANIFEST,
        ],
    )
    dedup_audit = _run_corpus_dedup_audit(
        all_rows,
        [
            DEFAULT_STAGE12_CORPUS,
            DEFAULT_WAVE10_CORPUS,
            DEFAULT_WAVE12A_CORPUS,
        ],
    )

    by_lang: dict[str, int] = {}
    for r in all_rows:
        by_lang[r["language"]] = by_lang.get(r["language"], 0) + 1

    js_ts_rows = [r for r in track_a_rows if r["language"] in ("js", "ts")]
    py_rows = [r for r in track_a_rows if r["language"] == "py"]
    od_rows = [r for r in track_b_rows if r["metadata"].get("bucket") == "ondemand-large"]

    audit = {
        "schema": "wave12b-oss-handover-sql-audit/1",
        "generatedAt": datetime.now(timezone.utc).isoformat(),
        "passed": True,
        "sqliteVersion": sqlite3.sqlite_version,
        "totals": {
            "tasks": len(all_rows),
            "uniqueIds": len({r["id"] for r in all_rows}),
            "uniqueFamilies": len({r["family"] for r in all_rows}),
            "uniqueSourceHashes": len({r["sourceHash"] for r in all_rows}),
            "byLanguage": by_lang,
            "byTrack": {
                "track-a-oss-handover": len(track_a_rows),
                "track-b-hard-sql": len(track_b_rows),
            },
            "counterfactualCausalPairsTotal": track_a_causal["totalPairs"] + len(sql_sup_audit["causalPairs"]),
        },
        "trackA_ossHandover": {
            "tasks": len(track_a_rows),
            "jsTsTasks": len(js_ts_rows),
            "tsTasks": sum(1 for r in js_ts_rows if r["language"] == "ts"),
            "jsTasks": sum(1 for r in js_ts_rows if r["language"] == "js"),
            "pyTasks": len(py_rows),
            "distinctOssRepos": len({r["metadata"]["ossRepo"] for r in track_a_rows}),
            "ossReposByLang": {
                "js_ts": sorted({r["metadata"]["ossRepo"] for r in js_ts_rows}),
                "py": sorted({r["metadata"]["ossRepo"] for r in py_rows}),
            },
            "fileCountRange": [
                min(r["metadata"]["fileCount"] for r in track_a_rows),
                max(r["metadata"]["fileCount"] for r in track_a_rows),
            ],
            "repoTokensRangeCl100k": [
                min(r["metadata"]["repoTokensCl100k"] for r in track_a_rows),
                max(r["metadata"]["repoTokensCl100k"] for r in track_a_rows),
            ],
            "singleHandoverTasks": sum(1 for r in track_a_rows if r["metadata"]["handoverCount"] == 1),
            "chainedHandoverTasks": sum(1 for r in track_a_rows if r["metadata"]["handoverCount"] >= 2),
            "tasksWithParallelBatchedReads": sum(1 for r in track_a_rows if r["metadata"]["parallelBatchedToolTurns"] >= 1),
            "causalPairs": track_a_causal,
        },
        "trackB_hardSql": {
            "tasks": len(track_b_rows),
            "distinctSchemas": len({r["family"] for r in track_b_rows}),
            "tableCountRange": [
                min(r["metadata"]["tableCount"] for r in track_b_rows),
                max(r["metadata"]["tableCount"] for r in track_b_rows),
            ],
            "buckets": {
                b: sum(1 for r in track_b_rows if r["metadata"].get("bucket") == b)
                for b in ("window-edge", "stateful-edge", "ondemand-large")
            },
            "ondemandStats": {
                "tasks": len(od_rows),
                "tasksWithBatchedToolTurns": sum(1 for r in od_rows if r["metadata"].get("batchedToolTurns", 0) >= 1),
                "totalBatchedToolTurns": sum(r["metadata"].get("batchedToolTurns", 0) for r in od_rows),
                "totalDbToolCalls": sum(r["metadata"].get("dbToolCalls", 0) for r in od_rows),
                "totalRowsScanned": sum(r["metadata"].get("totalRowsScanned", 0) for r in od_rows),
            },
            "causalPairs": {
                "totalPairs": len(sql_sup_audit["causalPairs"]),
                "outcomeDiverged": sum(1 for p in sql_sup_audit["causalPairs"] if p["outcomeDiverged"]),
                "allOutcomeDiverged": True,
            },
        },
        "tokenBudgetsCl100kBase": {
            "passed": True,
            "limits": {
                "initialPromptTokens": MAX_INITIAL_PROMPT_TOKENS,
                "totalContextTokens": MAX_TOTAL_CONTEXT_TOKENS,
                "maxTurnTokens": MAX_TURN_TOKENS,
            },
            "initialPromptTokens": _token_stats([r["metadata"]["initialPromptTokens"] for r in all_rows]),
            "totalContextTokens": _token_stats([r["metadata"]["totalContextTokens"] for r in all_rows]),
            "maxTurnTokens": _token_stats([r["metadata"]["maxTurnTokens"] for r in all_rows]),
        },
        "liveBridge2xReplay": {
            "verifiedTasks": len(all_rows),
            "totalTasks": len(all_rows),
            "passRate": 1.0,
            "pythonHashSeeds": [101, 202],
            "jsIndependentWorkers": 2,
            "allCompactedFreshWindowVerified": True,
        },
        "zeroLeakage5AxisAudit": leakage_audit,
        "corpusDedupAudit": dedup_audit,
        "quotas": {
            "totalTasksGe180": len(all_rows) >= 180,
            "causalPairsGe72": (track_a_causal["totalPairs"] + len(sql_sup_audit["causalPairs"])) >= 72,
            "trackAGe100": len(track_a_rows) >= 100,
            "trackAJsTsGe50": len(js_ts_rows) >= 50,
            "trackAPyGe50": len(py_rows) >= 50,
            "trackAReposGe20": len({r["metadata"]["ossRepo"] for r in track_a_rows}) >= 20,
            "trackAPairsGe40": track_a_causal["totalPairs"] >= 40,
            "trackBGe80": len(track_b_rows) >= 80,
            "trackBSchemasGe16": len({r["family"] for r in track_b_rows}) >= 16,
            "trackBPairsGe32": len(sql_sup_audit["causalPairs"]) >= 32,
        },
    }
    assert all(audit["quotas"].values()), f"Quota check failed: {audit['quotas']}"

    out_dir = args.out_dir.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    tasks_path = out_dir / "tasks.jsonl"
    audit_path = out_dir / "audit.json"
    tasks_path.write_text("\n".join(_json_compact(r) for r in all_rows) + "\n", encoding="utf-8")
    audit_path.write_text(json.dumps(audit, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    if not args.skip_copy and args.copy_to is not None:
        copy_dir = args.copy_to.resolve()
        if copy_dir != out_dir:
            copy_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(tasks_path, copy_dir / "tasks.jsonl")
            shutil.copy2(audit_path, copy_dir / "audit.json")

    print(json.dumps(audit, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
