#!/usr/bin/env python3
"""Wave 6 — Targeted Bottleneck Data Builder (Python).

Builds verified, deterministic, 2x live-session-replayed (PYTHONHASHSEED=101 & 202),
5-axis zero-leakage pre-exported Python tasks across two targeted bottleneck tracks:
  - Track A: Aliasing, Reference Identity & Deep/Shallow Mutation
             (>= 30 Python tasks, counterfactual alias-vs-clone, copy vs deepcopy,
              mutable default state, and partial-mutation-on-throw pairs)
  - Track C: Large >120-File Real-World Python OSS Repos Using code.list + code.search + code.load
             (>= 30 Python tasks across >= 10 distinct 130-450-file repos,
              including counterfactual/mutation & stateful I/O wrapper pairs)
"""

from __future__ import annotations

import argparse
import copy
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import warnings
from typing import Any

warnings.filterwarnings("ignore", category=SyntaxWarning)

try:
    import tiktoken as _tiktoken  # type: ignore[import-not-found]
    _TIKTOKEN_ENC = _tiktoken.get_encoding("cl100k_base")
except Exception:
    _TIKTOKEN_ENC = None

_REPO_ROOT = Path(__file__).resolve().parents[1]
_TRAINING_DIR = str(_REPO_ROOT / "training")
if _TRAINING_DIR not in sys.path:
    sys.path.insert(0, _TRAINING_DIR)

from tinker_py.codebase import (  # noqa: E402
    ADAPTIVE_MANIFEST_FILE_THRESHOLD,
    CODE_LIST_OPERATION,
    CODE_LOAD_OPERATION,
    CODE_SEARCH_OPERATION,
    index_file_symbols,
    resolve_enclosing_top_level_symbol,
)
from tinker_py.codec import encode_readable, realize_graph  # noqa: E402
from tinker_py.execution import (  # noqa: E402
    TINKER_PY_EXECUTION_SCHEMA,
    audit_python_conversation,
    create_python_session,
    prepare_python_task,
    readable_messages_from_python,
)

DEFAULT_OUTPUT_DIR = _REPO_ROOT / "runs" / "wave6-targeted-bottlenecks"
DEFAULT_REALEXEC_BM = Path("/home/werg/tracing-js-self/runs/realexecbench-v1/benchmark.jsonl")
DEFAULT_REALEXEC_MAN = Path("/home/werg/tracing-js-self/runs/realexecbench-v1/manifest.json")
DEFAULT_STAGE8_EVAL = Path("/home/werg/tracing-js-self/runs/messy-v6-stage8/eval-manifest-260.json")
DEFAULT_STAGE8_JSONL = Path("/home/werg/tracing-js-self/runs/messy-v6-stage8/stage8-exported.jsonl")
DEFAULT_WAVE4_AUDIT = Path("/home/werg/tracing-js-self/runs/wave4-nextgen-cli-stateful-search/audit.json")

OSS_CACHE_ROOTS = (Path("/tmp/oss-py-wave3-cache"), Path("/tmp/oss-py-scale-cache"))

MAX_INIT_PROMPT_TOKENS = 43_000
MAX_CONTEXT_TOKENS = 64_000
MAX_TURN_TOKENS = 19_000


def _json_compact(val: Any) -> str:
    s = json.dumps(val, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return s.replace("\u2028", "\\u2028").replace("\u2029", "\\u2029").replace("\x85", "\\u0085")


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _normalize_src(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


def _normalized_task_source_sha256(task: dict[str, Any]) -> str:
    files = task.get("files")
    if isinstance(files, dict):
        parts = [f"{p}\n{_normalize_src(files[p])}" for p in sorted(files.keys())]
        return _sha256("\n---\n".join(parts))
    return _sha256(_normalize_src(str(task.get("source") or "")))


def _count_tokens(text: str) -> int:
    if not text:
        return 0
    if _TIKTOKEN_ENC is not None:
        return len(_TIKTOKEN_ENC.encode(text, disallowed_special=()))
    return int(len(text) / 3.2) + 1


def _message_tokens(msg: dict[str, Any]) -> int:
    total = 4
    content = msg.get("content")
    if isinstance(content, str):
        total += _count_tokens(content)
    elif isinstance(content, list):
        for part in content:
            if isinstance(part, dict):
                total += _count_tokens(str(part.get("thinking") or part.get("text") or ""))
    if isinstance(msg.get("tool_calls"), list):
        total += _count_tokens(_json_compact(msg["tool_calls"]))
    return total


def _episode_token_stats(messages: list[dict[str, Any]]) -> tuple[int, int, int]:
    total = 0
    max_turn = 0
    init_prompt = 0
    in_init = True
    for m in messages:
        t = _message_tokens(m)
        total += t
        if m.get("role") == "assistant":
            in_init = False
            max_turn = max(max_turn, t)
        elif in_init:
            init_prompt += t
    return total, max_turn, init_prompt


def _is_preexported_row(row: dict[str, Any]) -> bool:
    return bool(
        isinstance(row, dict)
        and isinstance(row.get("messages"), list)
        and row["messages"]
        and isinstance(row.get("sourceHash"), str)
        and row["sourceHash"]
        and isinstance(row.get("task"), dict)
        and isinstance(row.get("id"), str)
        and isinstance(row.get("task_id"), str)
        and isinstance(row.get("family"), str)
        and isinstance(row.get("split_component"), str)
        and row.get("split") == "train"
    )


def load_forbidden_references() -> dict[str, set[str]]:
    ids: set[str] = set()
    families: set[str] = set()
    source_hashes: set[str] = set()
    split_components: set[str] = set()
    norm_hashes: set[str] = set()
    repos: set[str] = set()

    if DEFAULT_REALEXEC_BM.exists():
        for line in DEFAULT_REALEXEC_BM.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            r = json.loads(line)
            if r.get("id"):
                ids.add(str(r["id"]))
            if r.get("task_id"):
                ids.add(str(r["task_id"]))
            if r.get("family"):
                families.add(str(r["family"]))
            if r.get("sourceHash"):
                source_hashes.add(str(r["sourceHash"]))
            if r.get("split_component"):
                split_components.add(str(r["split_component"]))
            if isinstance(r.get("task"), dict):
                norm_hashes.add(_normalized_task_source_sha256(r["task"]))
            m = r.get("metadata") or {}
            for k in ("repo", "ossRepo", "github", "sourceRepo"):
                if m.get(k):
                    repos.add(str(m[k]).lower())

    if DEFAULT_REALEXEC_MAN.exists():
        man = json.loads(DEFAULT_REALEXEC_MAN.read_text(encoding="utf-8"))
        for arr in (man.get("task_ids_by_track") or {}).values():
            if isinstance(arr, list):
                ids.update(str(x) for x in arr)

    eval_ids: set[str] = set()
    if DEFAULT_STAGE8_EVAL.exists():
        ev = json.loads(DEFAULT_STAGE8_EVAL.read_text(encoding="utf-8"))
        for arr in (ev.get("splits") or {}).values():
            if isinstance(arr, list):
                for x in arr:
                    ids.add(str(x))
                    eval_ids.add(str(x))

    if eval_ids and DEFAULT_STAGE8_JSONL.exists():
        with DEFAULT_STAGE8_JSONL.open("r", encoding="utf-8") as fh:
            for line in fh:
                if not line.strip():
                    continue
                r = json.loads(line)
                rid = str(r.get("id") or r.get("task_id") or "")
                if rid not in eval_ids:
                    continue
                if r.get("family"):
                    families.add(str(r["family"]))
                if r.get("sourceHash"):
                    source_hashes.add(str(r["sourceHash"]))
                if r.get("split_component"):
                    split_components.add(str(r["split_component"]))
                if isinstance(r.get("task"), dict):
                    norm_hashes.add(_normalized_task_source_sha256(r["task"]))
                m = r.get("metadata") or {}
                for k in ("repo", "ossRepo", "github", "sourceRepo"):
                    if m.get(k):
                        repos.add(str(m[k]).lower())

    wave4_repos: set[str] = set()
    if DEFAULT_WAVE4_AUDIT.exists():
        w4 = json.loads(DEFAULT_WAVE4_AUDIT.read_text(encoding="utf-8"))
        for c in (w4.get("trackCStats") or {}).get("codebases") or []:
            wave4_repos.add(str(c).lower())

    return {
        "ids": ids,
        "families": families,
        "source_hashes": source_hashes,
        "split_components": split_components,
        "norm_hashes": norm_hashes,
        "repos": repos,
        "wave4_repos": wave4_repos,
    }


def _assert_row_safe(row: dict[str, Any], forbidden: dict[str, set[str]]) -> None:
    tid = str(row["id"])
    if tid in forbidden["ids"]:
        raise ValueError(f"Forbidden id overlap: {tid}")
    if row["family"] in forbidden["families"]:
        raise ValueError(f"Forbidden family overlap: {row['family']}")
    if row["sourceHash"] in forbidden["source_hashes"]:
        raise ValueError(f"Forbidden sourceHash overlap: {row['sourceHash']}")
    if row["split_component"] in forbidden["split_components"]:
        raise ValueError(f"Forbidden split_component overlap: {row['split_component']}")
    nh = _normalized_task_source_sha256(row["task"])
    if nh in forbidden["norm_hashes"]:
        raise ValueError(f"Forbidden normalized source SHA-256 overlap: {tid}")


def _replay_live_twice(task: dict[str, Any], messages: list[dict[str, Any]]) -> dict[str, Any]:
    grades: list[dict[str, Any]] = []
    for run_idx in range(2):
        prepared = prepare_python_task(task, trace_format="actions-only")
        sess = create_python_session(prepared)
        try:
            init_count = len(sess.messages)
            if messages[:init_count] != sess.messages:
                raise AssertionError(f"{task['id']}: initial prompt mismatch on replay #{run_idx + 1}")
            idx = init_count
            while idx < len(messages):
                asst = messages[idx]
                idx += 1
                if asst.get("role") != "assistant":
                    raise AssertionError(f"{task['id']}: expected assistant message at {idx - 1}")
                step_res = sess.step(asst, 16)
                for obs in step_res["messages"]:
                    if messages[idx] != obs:
                        raise AssertionError(f"{task['id']}: observation mismatch at {idx} on replay #{run_idx + 1}")
                    idx += 1
                if step_res["done"]:
                    grade = step_res["grade"]
                    if not (grade.get("success") and grade.get("complete")):
                        raise AssertionError(f"{task['id']}: replay #{run_idx + 1} grade failed: {grade}")
                    grades.append(grade)
                    break
            if idx != len(messages):
                raise AssertionError(f"{task['id']}: replay #{run_idx + 1} left unconsumed messages")
        finally:
            sess.close()
    if grades[0] != grades[1]:
        raise AssertionError(f"{task['id']}: 2x replay grades differ")
    return grades[0]


def _make_assistant_tool_call(name: str, args_list: list[Any], call_id: str, thinking: str) -> dict[str, Any]:
    return {
        "role": "assistant",
        "content": [{"type": "thinking", "thinking": thinking}, {"type": "text", "text": ""}],
        "tool_calls": [
            {
                "id": call_id,
                "type": "function",
                "function": {"name": name, "arguments": _json_compact({"arguments": args_list})},
            }
        ],
    }


def _make_assistant_completion(action_obj: dict[str, Any], thinking: str) -> dict[str, Any]:
    return {
        "role": "assistant",
        "content": [
            {"type": "thinking", "thinking": thinking},
            {"type": "text", "text": "```json\n" + _json_compact(action_obj) + "\n```"},
        ],
    }


def find_oss_repo_dir(repo_name: str) -> Path | None:
    for root in OSS_CACHE_ROOTS:
        cand = root / repo_name
        if cand.is_dir():
            return cand
    return None


def load_oss_py_files(
    repo_name: str,
    *,
    pkg_root: str | None = None,
    priority_subdirs: tuple[str, ...] = (),
    include_tests: bool = False,
    include_docs: bool = False,
    max_files: int = 360,
    max_file_bytes: int = 600_000,
) -> dict[str, str]:
    base = find_oss_repo_dir(repo_name)
    if base is None:
        raise FileNotFoundError(f"Cached Python OSS repo not found: {repo_name}")
    skip = {
        ".git", "__pycache__", "build", "dist", "node_modules", "fuzzing",
        "stubs", "artwork", "logo", ".tox", ".mypy_cache", ".pytest_cache",
        "vendor_licenses", "changelog.d",
    }
    if not include_docs:
        skip.update({"docs", "doc", "examples", "example", "benchmark", "benchmarks"})
    if not include_tests:
        skip.update({"tests", "test", "testing", "tests_functional"})

    sr = (base / pkg_root) if pkg_root else base
    files: dict[str, str] = {}

    def _walk(walk_root: Path, rel_base: Path) -> None:
        if not walk_root.exists() or len(files) >= max_files:
            return
        if walk_root.is_file():
            if walk_root.suffix == ".py" and walk_root.stat().st_size <= max_file_bytes:
                rel = walk_root.relative_to(rel_base).as_posix()
                if rel not in files:
                    try:
                        files[rel] = walk_root.read_text(encoding="utf-8")
                    except Exception:
                        pass
            return
        for r, dirs, fns in os.walk(walk_root):
            dirs[:] = sorted(d for d in dirs if d not in skip and not d.startswith("."))
            for fn in sorted(fns):
                if not fn.endswith(".py"):
                    continue
                fp = Path(r) / fn
                if fp.stat().st_size > max_file_bytes:
                    continue
                rel = fp.relative_to(rel_base).as_posix()
                if rel in files:
                    continue
                try:
                    files[rel] = fp.read_text(encoding="utf-8")
                except Exception:
                    continue
                if len(files) >= max_files:
                    return
            if len(files) >= max_files:
                return

    for psub in priority_subdirs:
        _walk(sr / psub, sr)
    _walk(sr, sr)
    if include_tests and pkg_root:
        for tname in ("tests", "test", "testing"):
            if (base / tname).exists() and len(files) < max_files:
                _walk(base / tname, base)
    return files


# ---------------------------------------------------------------------------
# TRACK A — Python Aliasing, Reference Identity & Deep/Shallow Mutation
# ---------------------------------------------------------------------------


def build_track_a_py_tasks(forbidden: dict[str, set[str]]) -> list[dict[str, Any]]:
    specs: list[dict[str, Any]] = []

    def add_pair(
        *,
        slug: str,
        entry_file: str,
        shared_files: dict[str, str],
        files_a: dict[str, str],
        files_b: dict[str, str],
        args_a: list[Any],
        args_b: list[Any],
        focus_tag: str,
        oss_repo: str | None = None,
    ) -> None:
        family = f"w6py-alias:{slug}"
        pair_id = f"w6-trackA-py:{slug}"
        for var, extra_files, call_args in (("a", files_a, args_a), ("b", files_b, args_b)):
            specs.append({
                "id": f"w6py-alias-{slug}-{var}",
                "family": family,
                "pair_id": pair_id,
                "variant": var,
                "entry_file": entry_file,
                "files": {**shared_files, **extra_files},
                "args": call_args,
                "focus_tag": focus_tag,
                "oss_repo": oss_repo,
            })

    # 1. Return exact aliased sub-dict from arguments[0] vs shallow dict.copy()
    add_pair(
        slug="subdict-alias-vs-copy",
        entry_file="app.py",
        shared_files={
            "resolver.py": '''import copy

def select_profile(account, shallow_copy):
    theme = account["settings"]["theme"]
    theme["rev"] += 1
    return theme.copy() if shallow_copy else theme
''',
        },
        files_a={"app.py": 'from resolver import select_profile\ndef run(account):\n    t = select_profile(account, False)\n    t["accent"] = "gold"\n    return t\n'},
        files_b={"app.py": 'from resolver import select_profile\ndef run(account):\n    t = select_profile(account, True)\n    t["accent"] = "gold"\n    return t\n'},
        args_a=[{"id": "acct-1", "settings": {"theme": {"mode": "dark", "accent": "blue", "rev": 2}}}],
        args_b=[{"id": "acct-1", "settings": {"theme": {"mode": "dark", "accent": "blue", "rev": 2}}}],
        focus_tag="return-subdict-alias",
    )

    # 2. Mutating shared nested list/dict across two arguments
    add_pair(
        slug="cross-arg-shared-dict",
        entry_file="sync.py",
        shared_files={
            "graph_ops.py": '''import copy

def update_quota(primary, secondary, detach):
    if detach:
        secondary["quota"] = copy.deepcopy(secondary["quota"])
    primary["quota"]["used"] += 12
    primary["quota"]["tags"].append("burst")
    return {
        "same_ref": primary["quota"] is secondary["quota"],
        "p_quota": primary["quota"],
        "s_quota": secondary["quota"],
    }
''',
        },
        files_a={"sync.py": 'from graph_ops import update_quota\ndef run(a, b):\n    b["quota"] = a["quota"]\n    return update_quota(a, b, False)\n'},
        files_b={"sync.py": 'from graph_ops import update_quota\ndef run(a, b):\n    b["quota"] = a["quota"]\n    return update_quota(a, b, True)\n'},
        args_a=[{"name": "alpha", "quota": {"used": 5, "tags": ["base"]}}, {"name": "beta", "quota": {"used": 0, "tags": []}}],
        args_b=[{"name": "alpha", "quota": {"used": 5, "tags": ["base"]}}, {"name": "beta", "quota": {"used": 0, "tags": []}}],
        focus_tag="cross-arg-shared-ref",
    )

    # 3. copy.copy vs copy.deepcopy shallow trap on nested dict/list
    add_pair(
        slug="copy-vs-deepcopy-trap",
        entry_file="main.py",
        shared_files={
            "cloner.py": '''import copy

def clone_policy(policy, deep):
    cloned = copy.deepcopy(policy) if deep else copy.copy(policy)
    cloned["name"] = policy["name"] + "-v2"
    cloned["rules"]["retries"] += 3
    cloned["rules"]["allow"].append("edge")
    return cloned
''',
        },
        files_a={"main.py": 'from cloner import clone_policy\ndef run(p):\n    return clone_policy(p, False)\n'},
        files_b={"main.py": 'from cloner import clone_policy\ndef run(p):\n    return clone_policy(p, True)\n'},
        args_a=[{"name": "std", "rules": {"retries": 1, "allow": ["core"]}}],
        args_b=[{"name": "std", "rules": {"retries": 1, "allow": ["core"]}}],
        focus_tag="copy-vs-deepcopy",
    )

    # 4. List slice xs[:] shallow copy preserving inner dict aliases vs deepcopy
    add_pair(
        slug="list-slice-inner-alias",
        entry_file="ranker.py",
        shared_files={
            "sort_ops.py": '''import copy

def rank_and_tag(items, deep):
    out = copy.deepcopy(items) if deep else items[:]
    out.sort(key=lambda r: r["score"], reverse=True)
    out[0]["labels"].append("leader")
    return out
''',
        },
        files_a={"ranker.py": 'from sort_ops import rank_and_tag\ndef run(items):\n    return rank_and_tag(items, False)\n'},
        files_b={"ranker.py": 'from sort_ops import rank_and_tag\ndef run(items):\n    return rank_and_tag(items, True)\n'},
        args_a=[[{"id": "a", "score": 10, "labels": ["x"]}, {"id": "b", "score": 40, "labels": ["y"]}]],
        args_b=[[{"id": "a", "score": 10, "labels": ["x"]}, {"id": "b", "score": 40, "labels": ["y"]}]],
        focus_tag="list-slice-alias",
    )

    # 5. In-place list.extend / pop / set.add mutation vs non-mutating copy
    add_pair(
        slug="inplace-list-set-mutation",
        entry_file="queue_mgr.py",
        shared_files={
            "ops.py": '''def flush_queue(queue, seen, in_place):
    q = queue if in_place else list(queue)
    s = seen if in_place else set(seen)
    head = q.pop(0)
    q.append(head + "_done")
    s.add(head)
    return {"queue": q, "seen": s}
''',
        },
        files_a={"queue_mgr.py": 'from ops import flush_queue\ndef run(q, s):\n    return flush_queue(q, s, True)\n'},
        files_b={"queue_mgr.py": 'from ops import flush_queue\ndef run(q, s):\n    return flush_queue(q, s, False)\n'},
        args_a=[["job1", "job2"], {"job0"}],
        args_b=[["job1", "job2"], {"job0"}],
        focus_tag="inplace-list-set",
    )

    # 6. Mutable default argument trap vs fresh list per call
    add_pair(
        slug="mutable-default-arg",
        entry_file="runner.py",
        shared_files={
            "registry.py": '''def register_step_buggy(step, bucket=[]):
    bucket.append(step)
    return bucket

def register_step_safe(step, bucket=None):
    if bucket is None:
        bucket = []
    bucket.append(step)
    return bucket
''',
        },
        files_a={"runner.py": 'from registry import register_step_buggy\ndef run(a, b):\n    r1 = register_step_buggy(a)\n    r2 = register_step_buggy(b)\n    return {"same": r1 is r2, "r1": r1, "r2": r2}\n'},
        files_b={"runner.py": 'from registry import register_step_safe\ndef run(a, b):\n    r1 = register_step_safe(a)\n    r2 = register_step_safe(b)\n    return {"same": r1 is r2, "r1": r1, "r2": r2}\n'},
        args_a=["init", "verify"],
        args_b=["init", "verify"],
        focus_tag="mutable-default-arg",
    )

    # 7. Exception thrown mid-mutation (partial state preserved on throw vs validate-first!)
    add_pair(
        slug="mid-mutation-raise-partial",
        entry_file="tx.py",
        shared_files={
            "ledger.py": '''def apply_ops(ledger, ops, validate_first):
    if validate_first:
        bal = ledger["balance"]
        for op in ops:
            bal += op["delta"]
            if bal < 0:
                raise ValueError("insufficient funds")
    for op in ops:
        if ledger["balance"] + op["delta"] < 0:
            raise ValueError("insufficient funds")
        ledger["balance"] += op["delta"]
        ledger["history"].append(op["id"])
    return ledger
''',
        },
        files_a={"tx.py": 'from ledger import apply_ops\ndef run(ledger, ops):\n    return apply_ops(ledger, ops, False)\n'},
        files_b={"tx.py": 'from ledger import apply_ops\ndef run(ledger, ops):\n    return apply_ops(ledger, ops, True)\n'},
        args_a=[{"balance": 40, "history": ["seed"]}, [{"id": "t1", "delta": 15}, {"id": "t2", "delta": -90}]],
        args_b=[{"balance": 40, "history": ["seed"]}, [{"id": "t1", "delta": 15}, {"id": "t2", "delta": -90}]],
        focus_tag="partial-mutation-on-raise",
    )

    # 8. Second throw mid-mutation: dict.setdefault & nested list update before KeyError
    add_pair(
        slug="dict-throw-partial-vs-snapshot",
        entry_file="patcher.py",
        shared_files={
            "updater.py": '''import copy

def apply_patches(doc, patches, rollback_on_err):
    snap = copy.deepcopy(doc) if rollback_on_err else None
    try:
        for k, v in patches:
            if k == "forbidden":
                raise KeyError("forbidden key")
            doc["meta"]["touched"].append(k)
            doc["fields"][k] = v
    except Exception:
        if snap is not None:
            doc["fields"] = snap["fields"]
            doc["meta"]["touched"] = snap["meta"]["touched"]
        raise
    return doc
''',
        },
        files_a={"patcher.py": 'from updater import apply_patches\ndef run(doc, patches):\n    return apply_patches(doc, patches, False)\n'},
        files_b={"patcher.py": 'from updater import apply_patches\ndef run(doc, patches):\n    return apply_patches(doc, patches, True)\n'},
        args_a=[{"fields": {"a": 1}, "meta": {"touched": []}}, [["b", 2], ["forbidden", 9]]],
        args_b=[{"fields": {"a": 1}, "meta": {"touched": []}}, [["b", 2], ["forbidden", 9]]],
        focus_tag="raise-partial-vs-rollback",
    )

    # 9. Module-level default config cache aliasing vs deepcopy
    add_pair(
        slug="module-cache-alias",
        entry_file="svc.py",
        shared_files={
            "cfg.py": '''import copy

DEFAULT_CFG = {"retries": 2, "flags": ["v1"], "limits": {"qps": 100}}

def build_cfg(tag, qps, isolate):
    c = copy.deepcopy(DEFAULT_CFG) if isolate else DEFAULT_CFG
    c["flags"].append(tag)
    c["limits"]["qps"] = qps
    return c
''',
        },
        files_a={"svc.py": 'from cfg import build_cfg\ndef run():\n    a = build_cfg("canary", 200, False)\n    b = build_cfg("prod", 500, False)\n    return {"same": a is b, "a": a, "b": b}\n'},
        files_b={"svc.py": 'from cfg import build_cfg\ndef run():\n    a = build_cfg("canary", 200, True)\n    b = build_cfg("prod", 500, True)\n    return {"same": a is b, "a": a, "b": b}\n'},
        args_a=[],
        args_b=[],
        focus_tag="module-default-state",
    )

    # 10. SimpleNamespace / object attribute reference aliasing vs deepcopy
    add_pair(
        slug="simplenamespace-attr-alias",
        entry_file="main.py",
        shared_files={
            "models.py": '''import copy
from types import SimpleNamespace

def attach_meta(node, detach):
    meta = copy.deepcopy(node.meta) if detach else node.meta
    meta["tags"].append("checked")
    return {"same_meta": meta is node.meta, "meta": meta}
''',
        },
        files_a={"main.py": 'from types import SimpleNamespace\nfrom models import attach_meta\ndef run(raw):\n    ns = SimpleNamespace(id=raw["id"], meta=raw["meta"])\n    return attach_meta(ns, False)\n'},
        files_b={"main.py": 'from types import SimpleNamespace\nfrom models import attach_meta\ndef run(raw):\n    ns = SimpleNamespace(id=raw["id"], meta=raw["meta"])\n    return attach_meta(ns, True)\n'},
        args_a=[{"id": "n1", "meta": {"tags": ["raw"]}}],
        args_b=[{"id": "n1", "meta": {"tags": ["raw"]}}],
        focus_tag="object-attr-alias",
    )

    # 11. Tuple holding aliased mutable dicts [x, x] vs [x, copy(x)]
    add_pair(
        slug="tuple-aliased-dicts",
        entry_file="pair.py",
        shared_files={
            "maker.py": '''import copy

def make_pair(seed, clone_second):
    first = seed["payload"]
    second = copy.deepcopy(first) if clone_second else first
    second["items"].append(99)
    return [first, second]
''',
        },
        files_a={"pair.py": 'from maker import make_pair\ndef run(seed):\n    return make_pair(seed, False)\n'},
        files_b={"pair.py": 'from maker import make_pair\ndef run(seed):\n    return make_pair(seed, True)\n'},
        args_a=[{"payload": {"tag": "p", "items": [1, 2]}}],
        args_b=[{"payload": {"tag": "p", "items": [1, 2]}}],
        focus_tag="tuple-aliased-dicts",
    )

    # 12. Matrix list multiplication [[0]*3]*3 shared row alias vs comprehension
    add_pair(
        slug="matrix-row-alias-trap",
        entry_file="grid.py",
        shared_files={
            "matrix.py": '''def build_grid(rows, cols, r, c, val, shared_rows):
    if shared_rows:
        g = [[0] * cols] * rows
    else:
        g = [[0] * cols for _ in range(rows)]
    g[r][c] = val
    return {"row0_is_row1": g[0] is g[1], "grid": g}
''',
        },
        files_a={"grid.py": 'from matrix import build_grid\ndef run(r, c, val):\n    return build_grid(3, 3, r, c, val, True)\n'},
        files_b={"grid.py": 'from matrix import build_grid\ndef run(r, c, val):\n    return build_grid(3, 3, r, c, val, False)\n'},
        args_a=[1, 2, 7],
        args_b=[1, 2, 7],
        focus_tag="matrix-row-alias",
    )

    # 13. dict.fromkeys(keys, []) shared list value trap vs dict comprehension
    add_pair(
        slug="dict-fromkeys-shared-list",
        entry_file="buckets.py",
        shared_files={
            "grouper.py": '''def init_buckets(keys, item, shared):
    b = dict.fromkeys(keys, []) if shared else {k: [] for k in keys}
    b[keys[0]].append(item)
    return {"same_val": b[keys[0]] is b[keys[1]], "buckets": b}
''',
        },
        files_a={"buckets.py": 'from grouper import init_buckets\ndef run(keys, item):\n    return init_buckets(keys, item, True)\n'},
        files_b={"buckets.py": 'from grouper import init_buckets\ndef run(keys, item):\n    return init_buckets(keys, item, False)\n'},
        args_a=[["err", "warn"], "timeout"],
        args_b=[["err", "warn"], "timeout"],
        focus_tag="dict-fromkeys-shared-list",
    )

    # 14. Shallow dict.update() sharing nested dict reference vs deep merge
    add_pair(
        slug="dict-update-shallow-alias",
        entry_file="merge.py",
        shared_files={
            "merger.py": '''import copy

def merge_profiles(base, overlay, deep):
    out = copy.deepcopy(base) if deep else base.copy()
    ov = copy.deepcopy(overlay) if deep else overlay
    out.update(ov)
    out["perms"].append("write")
    return {"out": out, "same_perms": out["perms"] is overlay["perms"]}
''',
        },
        files_a={"merge.py": 'from merger import merge_profiles\ndef run(base, overlay):\n    return merge_profiles(base, overlay, False)\n'},
        files_b={"merge.py": 'from merger import merge_profiles\ndef run(base, overlay):\n    return merge_profiles(base, overlay, True)\n'},
        args_a=[{"role": "guest", "perms": ["read"]}, {"perms": ["read"]}],
        args_b=[{"role": "guest", "perms": ["read"]}, {"perms": ["read"]}],
        focus_tag="dict-update-shallow",
    )

    # 15. Class index registry returning aliased record vs dataclass/copy
    add_pair(
        slug="class-index-alias-vs-copy",
        entry_file="service.py",
        shared_files={
            "store.py": '''import copy

class RecordIndex:
    def __init__(self, rows):
        self._by_id = {r["id"]: r for r in rows}

    def get_record(self, rid, clone):
        rec = self._by_id[rid]
        return copy.deepcopy(rec) if clone else rec
''',
        },
        files_a={"service.py": 'from store import RecordIndex\ndef run(rows, rid):\n    idx = RecordIndex(rows)\n    rec = idx.get_record(rid, False)\n    rec["tags"].append("hot")\n    return {"rec": rec, "same": rec is rows[1]}\n'},
        files_b={"service.py": 'from store import RecordIndex\ndef run(rows, rid):\n    idx = RecordIndex(rows)\n    rec = idx.get_record(rid, True)\n    rec["tags"].append("hot")\n    return {"rec": rec, "same": rec is rows[1]}\n'},
        args_a=[[{"id": "r0", "tags": []}, {"id": "r1", "tags": ["init"]}], "r1"],
        args_b=[[{"id": "r0", "tags": []}, {"id": "r1", "tags": ["init"]}], "r1"],
        focus_tag="class-index-alias",
    )

    # 16. Real OSS: pytoolz__toolz (assoc_in copy-on-write vs direct nested dict mutation)
    if find_oss_repo_dir("pytoolz__toolz") is not None:
        toolz_files = load_oss_py_files("pytoolz__toolz", priority_subdirs=("toolz",), max_files=60)
        if "toolz/dicttoolz.py" in toolz_files:
            add_pair(
                slug="oss-toolz-assoc-in-vs-mutate",
                entry_file="w6_entry.py",
                shared_files=toolz_files,
                files_a={"w6_entry.py": 'from toolz.dicttoolz import assoc_in\ndef run(d):\n    nxt = assoc_in(d, ["cfg", "retries"], 9)\n    return {"same_other": nxt["other"] is d["other"], "same_cfg": nxt["cfg"] is d["cfg"], "nxt": nxt}\n'},
                files_b={"w6_entry.py": 'def run(d):\n    d["cfg"]["retries"] = 9\n    return {"same_other": True, "same_cfg": True, "nxt": d}\n'},
                args_a=[{"cfg": {"retries": 1}, "other": {"tags": ["a"]}}],
                args_b=[{"cfg": {"retries": 1}, "other": {"tags": ["a"]}}],
                focus_tag="oss-toolz-cow",
                oss_repo="pytoolz__toolz",
            )

    # 17. Real OSS: mahmoud__boltons (dictutils.OrderedMultiDict vs copied dict)
    if find_oss_repo_dir("mahmoud__boltons") is not None:
        bolt_files = load_oss_py_files("mahmoud__boltons", priority_subdirs=("boltons",), max_files=70)
        if "boltons/dictutils.py" in bolt_files:
            add_pair(
                slug="oss-boltons-omd-vs-copy",
                entry_file="w6_entry.py",
                shared_files=bolt_files,
                files_a={"w6_entry.py": 'from boltons.dictutils import OrderedMultiDict\ndef run(item):\n    omd = OrderedMultiDict([("k", item)])\n    got = omd["k"]\n    got["tags"].append("mut")\n    return {"same": got is item, "got": got}\n'},
                files_b={"w6_entry.py": 'import copy\nfrom boltons.dictutils import OrderedMultiDict\ndef run(item):\n    omd = OrderedMultiDict([("k", copy.deepcopy(item))])\n    got = omd["k"]\n    got["tags"].append("mut")\n    return {"same": got is item, "got": got}\n'},
                args_a=[{"id": 7, "tags": ["orig"]}],
                args_b=[{"id": 7, "tags": ["orig"]}],
                focus_tag="oss-boltons-omd",
                oss_repo="mahmoud__boltons",
            )

    # 18. Real OSS: Suor__funcy (walk_values vs in-place dict value mutation)
    if find_oss_repo_dir("Suor__funcy") is not None:
        funcy_files = load_oss_py_files("Suor__funcy", priority_subdirs=("funcy",), max_files=60)
        if "funcy/colls.py" in funcy_files:
            add_pair(
                slug="oss-funcy-walk-vs-inplace",
                entry_file="w6_entry.py",
                shared_files=funcy_files,
                files_a={"w6_entry.py": 'from funcy.colls import walk_values\ndef run(m):\n    res = walk_values(lambda row: {**row, "count": row["count"] + 1}, m)\n    return {"same_a": res["a"] is m["a"], "res": res}\n'},
                files_b={"w6_entry.py": 'def run(m):\n    for row in m.values():\n        row["count"] += 1\n    return {"same_a": True, "res": m}\n'},
                args_a=[{"a": {"count": 1}, "b": {"count": 4}}],
                args_b=[{"a": {"count": 1}, "b": {"count": 4}}],
                focus_tag="oss-funcy-walk-values",
                oss_repo="Suor__funcy",
            )

    # 19. Real OSS: cdgriffith__Box (Box conversion_box vs plain reference alias)
    if find_oss_repo_dir("cdgriffith__Box") is not None:
        box_files = load_oss_py_files("cdgriffith__Box", priority_subdirs=("box",), max_files=50)
        if "box/box.py" in box_files:
            add_pair(
                slug="oss-box-to-dict-vs-ref",
                entry_file="w6_entry.py",
                shared_files=box_files,
                files_a={"w6_entry.py": 'from box import Box\ndef run(cfg):\n    b = Box(cfg, default_box=False)\n    d = b.to_dict()\n    d["nested"]["x"] = 99\n    return {"same_nested": d["nested"] is cfg["nested"], "d": d}\n'},
                files_b={"w6_entry.py": 'def run(cfg):\n    d = cfg\n    d["nested"]["x"] = 99\n    return {"same_nested": d["nested"] is cfg["nested"], "d": d}\n'},
                args_a=[{"nested": {"x": 1}, "name": "box"}],
                args_b=[{"nested": {"x": 1}, "name": "box"}],
                focus_tag="oss-box-to-dict",
                oss_repo="cdgriffith__Box",
            )

    # 20. Real OSS: jab__bidict (bidict wrapping shared mutable values vs copy)
    if find_oss_repo_dir("jab__bidict") is not None:
        bd_files = load_oss_py_files("jab__bidict", priority_subdirs=("bidict",), max_files=40)
        if "bidict/_bidict.py" in bd_files:
            add_pair(
                slug="oss-bidict-inverse-alias",
                entry_file="w6_entry.py",
                shared_files=bd_files,
                files_a={"w6_entry.py": 'from bidict import bidict\ndef run(xs):\n    bd = bidict({1: "a", 2: "b"})\n    inv = bd.inverse\n    bd[3] = "c"\n    return {"inv_has_c": "c" in inv, "inv": dict(inv), "xs": xs}\n'},
                files_b={"w6_entry.py": 'from bidict import bidict\ndef run(xs):\n    bd = bidict({1: "a", 2: "b"})\n    inv = dict(bd.inverse)\n    bd[3] = "c"\n    return {"inv_has_c": "c" in inv, "inv": inv, "xs": xs}\n'},
                args_a=[[1, 2]],
                args_b=[[1, 2]],
                focus_tag="oss-bidict-inverse-view",
                oss_repo="jab__bidict",
            )

    rows: list[dict[str, Any]] = []
    for sp in specs:
        tid = sp["id"]
        try:
            task = {
                "id": tid,
                "family": sp["family"],
                "language": "py",
                "files": sp["files"],
                "entryFile": sp["entry_file"],
                "entry": "run",
                "initialLoadedFiles": [sp["entry_file"]],
                "args": encode_readable(sp["args"]),
                "fixture": {"calls": []},
                "randomSeed": 17,
                "timeoutMs": 30_000,
                "tier": 4,
                "features": ["aliasing", "reference-identity", "mutation", *(["oss"] if sp["oss_repo"] else [])],
                "metadata": {
                    "wave": "wave6",
                    "track": "track_a_aliasing",
                    "focusTag": sp["focus_tag"],
                    **({"ossRepo": sp["oss_repo"]} if sp["oss_repo"] else {}),
                },
            }
            prepared = prepare_python_task(task, trace_format="compact")
            messages = readable_messages_from_python(prepared, trace_format="compact", reasoning_channel="thinking")
            trace_audit = audit_python_conversation(prepared, messages, trace_format="compact", reasoning_channel="thinking")
            if not trace_audit.get("replayVerified"):
                raise AssertionError(f"{tid}: traceAudit.replayVerified is false")

            _replay_live_twice(prepared["task"], messages)
            tot, max_t, init_p = _episode_token_stats(messages)
            if tot > MAX_CONTEXT_TOKENS or max_t > MAX_TURN_TOKENS or init_p > MAX_INIT_PROMPT_TOKENS:
                raise ValueError(f"{tid}: token budget exceeded (tot={tot}, init={init_p}, maxTurn={max_t})")

            row = {
                "schema": TINKER_PY_EXECUTION_SCHEMA,
                "id": prepared["id"],
                "task_id": prepared["id"],
                "family": prepared["family"],
                "sourceHash": prepared["sourceHash"],
                "split_component": f"w6py-alias:{sp['family']}",
                "split": "train",
                "pair_id": sp["pair_id"],
                "task": prepared["task"],
                "messages": messages,
                "metadata": {
                    "wave": "wave6",
                    "track": "track_a_aliasing",
                    "language": "py",
                    "variant": sp["variant"],
                    "focusTag": sp["focus_tag"],
                    **({"ossRepo": sp["oss_repo"]} if sp["oss_repo"] else {}),
                    "traceAudit": trace_audit,
                    "sourceVerified": True,
                    "replayVerified2x": True,
                    "initialPromptTokens": init_p,
                    "totalContextTokens": tot,
                    "maxTurnTokens": max_t,
                },
            }
            _assert_row_safe(row, forbidden)
            if not _is_preexported_row(row):
                raise AssertionError(f"{tid}: failed _is_preexported_row")
            rows.append(row)
            print(f"  [Track A PY OK] {tid} (totTok={tot}, focus={sp['focus_tag']})", flush=True)
        except Exception as exc:
            print(f"  [Track A PY SKIP] {tid}: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
    return rows


# ---------------------------------------------------------------------------
# TRACK C — >120-File Real-World Python OSS Repos (code.list + code.search + code.load)
# ---------------------------------------------------------------------------


_PY_RECORDER_SCRIPT = r"""
import builtins, io, json, random, sys, time
sys.path.insert(0, sys.argv[1])
from tinker_py.codebase import load_virtual_entry_module, normalize_codebase_files
from tinker_py.codec import decode_readable, encode_readable
from tinker_py.io_tools import install_replay_io_hooks

req = json.loads(sys.stdin.read())
env_map = dict(req.get("env") or {})
recorded = []

def invoke(op, call_args, exc_builder=None):
    enc_args = encode_readable(call_args)
    if op == "env.get":
        res = env_map.get(str(call_args[0])) if call_args else None
    elif op == "env.has":
        res = bool(call_args and str(call_args[0]) in env_map)
    elif op in ("platform.log", "platform.print"):
        res = None
    elif op == "platform.time":
        res = 1795800000.0
    elif op == "platform.secrets":
        kind = str(call_args[0]) if call_args else ""
        n = int(call_args[1]) if len(call_args) > 1 and isinstance(call_args[1], int) else 16
        if kind == "token_bytes":
            res = b"\x01" * n
        elif kind == "token_hex":
            res = "ab" * n
        else:
            res = "tok_wave6_" + ("0" * max(4, n))
    elif op in ("fs.exists", "fs.isFile", "fs.isDir"):
        res = False
    else:
        raise RuntimeError(f"Unscripted call {op}({enc_args!r})")
    recorded.append({
        "operation": op,
        "arguments": enc_args,
        "status": "fulfilled",
        "result": encode_readable(res, allow_exceptions=True),
    })
    return decode_readable(encode_readable(res))

io_depth = [0]
guest_builtins = dict(vars(builtins))
guest_builtins["print"] = lambda *a, **_kw: invoke("platform.print", list(a))
time.time = lambda: invoke("platform.time", [])
time.monotonic = lambda: invoke("platform.time", [])
random.seed(17)
flush_io = install_replay_io_hooks(invoke, io_depth=io_depth, guest_builtins=guest_builtins)
real_stdout = sys.stdout
sys.stdout = io.StringIO()
try:
    args = decode_readable(req["args"])
    files, entry_file, _ = normalize_codebase_files(req["files"], req["entryFile"])
    mod, _finder = load_virtual_entry_module(files, entry_file, guest_builtins, {})
    fn = getattr(mod, req["entry"])
    fn(*args)
    flush_io()
finally:
    sys.stdout = real_stdout
real_stdout.write(json.dumps({"ok": True, "calls": recorded}, ensure_ascii=False, separators=(",", ":")) + "\n")
"""


def _record_py_oss_fixture(
    files: dict[str, str],
    entry_file: str,
    entry: str,
    args: list[Any],
    env_map: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    payload = json.dumps({
        "files": files,
        "entryFile": entry_file,
        "entry": entry,
        "args": encode_readable(args),
        "env": env_map or {},
    }, ensure_ascii=False, separators=(",", ":"))
    proc = subprocess.run(
        [sys.executable, "-c", _PY_RECORDER_SCRIPT, _TRAINING_DIR],
        input=payload,
        text=True,
        capture_output=True,
        timeout=30,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"Fixture recorder failed: {proc.stderr[-300:]}")
    out = json.loads(proc.stdout.strip().splitlines()[-1])
    return list(out.get("calls") or [])


def _build_track_c_py_row(
    *,
    task_id: str,
    family: str,
    pair_id: str | None,
    repo_name: str,
    files: dict[str, str],
    entry_file: str,
    entry: str,
    args: list[Any],
    list_req: dict[str, Any],
    search_req: dict[str, Any],
    forbidden: dict[str, set[str]],
    stateful_env: dict[str, str] | None = None,
    record_fixture: bool = False,
) -> dict[str, Any]:
    if len(files) <= ADAPTIVE_MANIFEST_FILE_THRESHOLD:
        raise ValueError(f"{task_id}: expected >{ADAPTIVE_MANIFEST_FILE_THRESHOLD} files, got {len(files)}")

    recorded_calls: list[dict[str, Any]] = []
    if record_fixture or stateful_env is not None:
        recorded_calls = _record_py_oss_fixture(files, entry_file, entry, args, stateful_env or {})

    task: dict[str, Any] = {
        "id": task_id,
        "family": family,
        "language": "py",
        "files": files,
        "entryFile": entry_file,
        "entry": entry,
        "args": encode_readable(args),
        "fixture": {"calls": recorded_calls},
        "timeoutMs": 30_000,
    }
    prepared = prepare_python_task(task, trace_format="actions-only")

    traced_loads: list[dict[str, Any]] = []
    seen_loads: set[str] = set()
    ext_dispatches: list[tuple[str, list[Any]]] = []
    for eff in prepared["effects"]:
        if eff.get("kind") == "dispatch":
            op = eff.get("operation")
            cargs = realize_graph(eff["arguments"])
            if op == CODE_LOAD_OPERATION:
                for req in cargs:
                    key = _json_compact(req)
                    if key not in seen_loads:
                        seen_loads.add(key)
                        traced_loads.append(req)
            else:
                ext_dispatches.append((str(op), cargs))

    sess = create_python_session(prepared)
    try:
        messages = copy.deepcopy(sess.messages)
        sys_user = messages[-1]["content"]
        if "adaptive directory summary" not in sys_user:
            raise AssertionError(f"{task_id}: adaptive directory summary manifest not triggered")
        decl_names = {t["function"]["name"] for t in json.loads(messages[1]["content"])}
        if not ({CODE_LIST_OPERATION, CODE_SEARCH_OPERATION, CODE_LOAD_OPERATION} <= decl_names):
            raise AssertionError(f"{task_id}: missing code.list/code.search/code.load in tool_declare")

        call_num = 0

        # 1. code.list
        call_num += 1
        asst_list = _make_assistant_tool_call(
            CODE_LIST_OPERATION,
            [list_req],
            f"call_{call_num}",
            thinking=f"Repository has {len(files)} files (adaptive manifest). Browse `{list_req.get('prefix', '')}` with code.list.",
        )
        r_list = sess.step(asst_list, 16)
        if r_list["done"]:
            raise AssertionError(f"{task_id}: code.list ended session early")
        messages.append(asst_list)
        messages.extend(r_list["messages"])

        # 2. code.search
        call_num += 1
        asst_search = _make_assistant_tool_call(
            CODE_SEARCH_OPERATION,
            [search_req],
            f"call_{call_num}",
            thinking=f"Search repository for `{search_req['query']}` using code.search.",
        )
        r_search = sess.step(asst_search, 16)
        if r_search["done"]:
            raise AssertionError(f"{task_id}: code.search ended session early")
        messages.append(asst_search)
        messages.extend(r_search["messages"])

        # 3. code.load targeted files/symbols
        if not traced_loads and r_search.get("messages"):
            try:
                search_obs = json.loads(r_search["messages"][0]["content"]).get("value") or {}
                matches = search_obs.get("matches") or []
                if matches:
                    m0 = matches[0]
                    mp = m0.get("path")
                    ml = int(m0.get("line") or 1)
                    if mp in files:
                        idx = index_file_symbols(files[mp], mp)
                        sym = resolve_enclosing_top_level_symbol(idx, ml)
                        if sym:
                            traced_loads.append({"path": mp, "symbol": sym})
                        else:
                            traced_loads.append({"path": mp, "start_line": max(1, ml - 5), "end_line": ml + 45})
            except Exception:
                pass

        selected_loads: list[dict[str, Any]] = []
        used_est_bytes = 0
        for req in traced_loads:
            p = req.get("path", "")
            if p not in files:
                continue
            est = 2500 if "symbol" in req else len(files[p].encode("utf-8"))
            if selected_loads and used_est_bytes + est > 26_000:
                break
            selected_loads.append(req)
            used_est_bytes += est
            if len(selected_loads) >= 6:
                break

        for i in range(0, len(selected_loads), 3):
            batch = selected_loads[i : i + 3]
            call_num += 1
            desc = ", ".join(f"{r['path']}:{r['symbol']}" if "symbol" in r else r["path"] for r in batch)
            asst_load = _make_assistant_tool_call(
                CODE_LOAD_OPERATION,
                batch,
                f"call_{call_num}",
                thinking=f"Load targeted implementation via code.load: {desc}.",
            )
            r_load = sess.step(asst_load, 16)
            if r_load["done"]:
                raise AssertionError(f"{task_id}: code.load ended session early")
            messages.append(asst_load)
            messages.extend(r_load["messages"])

        # 3b. Replay any recorded external calls (e.g. env.get in stateful mode)
        for ext_op, ext_args in ext_dispatches:
            call_num += 1
            asst_ext = _make_assistant_tool_call(
                ext_op,
                encode_readable(ext_args),
                f"call_{call_num}",
                thinking=f"Execute external read `{ext_op}`.",
            )
            r_ext = sess.step(asst_ext, 16)
            if r_ext["done"]:
                raise AssertionError(f"{task_id}: external call {ext_op} ended session early")
            messages.append(asst_ext)
            messages.extend(r_ext["messages"])

        # 4. Final verified completion
        roots = realize_graph(prepared["outcome"]["graph"])
        val = roots.pop()
        encoded_comp = encode_readable({"arguments": roots, "value": val})
        comp_action = {
            "type": "complete",
            "kind": prepared["outcome"]["kind"],
            "arguments": encoded_comp["arguments"],
            "value": encoded_comp["value"],
        }
        final_asst = _make_assistant_completion(
            comp_action,
            thinking=f"Traced {entry} across {len(selected_loads)} loaded modules in {len(files)}-file repo {repo_name} -> {prepared['outcome']['kind']}.",
        )
        fin = sess.step(final_asst, 16)
        if not fin["done"] or not fin["grade"]["success"] or not fin["grade"]["complete"]:
            raise AssertionError(f"{task_id}: final completion failed: {fin['grade']}")
        messages.append(final_asst)
    finally:
        sess.close()

    tot, max_t, init_p = _episode_token_stats(messages)
    if tot > MAX_CONTEXT_TOKENS or max_t > MAX_TURN_TOKENS or init_p > MAX_INIT_PROMPT_TOKENS:
        raise ValueError(f"{task_id}: token budget exceeded (tot={tot}, init={init_p}, maxTurn={max_t})")

    grade = _replay_live_twice(prepared["task"], messages)

    row = {
        "schema": TINKER_PY_EXECUTION_SCHEMA,
        "id": prepared["id"],
        "task_id": prepared["id"],
        "family": prepared["family"],
        "sourceHash": prepared["sourceHash"],
        "split_component": f"w6py-oss-search:{repo_name}",
        "split": "train",
        **({"pair_id": pair_id} if pair_id else {}),
        "task": prepared["task"],
        "messages": messages,
        "metadata": {
            "wave": "wave6",
            "track": "track_c_code_search",
            "language": "py",
            "executionKind": "function",
            "worldMode": "scripted",
            "ossRepo": repo_name,
            "multifile": True,
            "adaptiveManifest": True,
            "fileCount": len(files),
            "codeLoadCalls": grade["codeLoadCalls"],
            "codeLoadBytes": grade["codeLoadBytes"],
            "sourceVerified": True,
            "replayVerified2x": True,
            "initialPromptTokens": init_p,
            "totalContextTokens": tot,
            "maxTurnTokens": max_t,
        },
    }
    _assert_row_safe(row, forbidden)
    if not _is_preexported_row(row):
        raise AssertionError(f"{task_id}: failed _is_preexported_row")
    return row


def build_track_c_py_tasks(forbidden: dict[str, set[str]]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []

    repo_specs: list[dict[str, Any]] = [
        {
            "repo": "savoirfairelinux__num2words",
            "pkg_root": None,
            "include_tests": True,
            "include_docs": False,
            "priority": ("num2words",),
            "max_files": 200,
            "tasks": [
                (
                    "en-cardinal-a",
                    "w6-trackC-py:num2words-lang",
                    "from num2words import num2words\n\ndef run(n):\n    return num2words(n, lang='en')\n",
                    [4215],
                    {"prefix": "num2words/", "glob": "*.py", "maxEntries": 35},
                    {"query": "def num2words", "pathPrefix": "num2words/", "maxResults": 10},
                ),
                (
                    "en-cardinal-b",
                    "w6-trackC-py:num2words-lang",
                    "from num2words import num2words\n\ndef run(n):\n    return num2words(n, lang='en', to='ordinal')\n",
                    [4215],
                    {"prefix": "num2words/", "glob": "*.py", "maxEntries": 35},
                    {"query": "to_ordinal", "pathPrefix": "num2words/", "maxResults": 10},
                ),
                (
                    "fr-cardinal",
                    None,
                    "from num2words import num2words\n\ndef run(n):\n    return num2words(n, lang='fr')\n",
                    [95],
                    {"prefix": "num2words/", "glob": "*.py", "maxEntries": 35},
                    {"query": "lang_FR", "pathPrefix": "num2words/", "maxResults": 10},
                ),
            ],
        },
        {
            "repo": "python-poetry__cleo",
            "pkg_root": "src",
            "include_tests": True,
            "include_docs": False,
            "priority": ("cleo",),
            "max_files": 200,
            "tasks": [
                (
                    "argv-parse-a",
                    "w6-trackC-py:cleo-argv",
                    "from cleo.io.inputs.argv_input import ArgvInput\nfrom cleo.io.inputs.definition import Definition\nfrom cleo.io.inputs.option import Option\nfrom cleo.io.inputs.argument import Argument\n\ndef run(argv):\n    defn = Definition([Argument('target'), Option('dry-run', 'd', flag=True)])\n    inp = ArgvInput(argv, defn)\n    return {'target': inp.argument('target'), 'dry_run': inp.option('dry-run')}\n",
                    [["cli", "deploy", "--dry-run"]],
                    {"prefix": "cleo/io/inputs/", "glob": "*.py", "maxEntries": 30},
                    {"query": "class ArgvInput", "pathPrefix": "cleo/", "maxResults": 10},
                ),
                (
                    "argv-parse-b",
                    "w6-trackC-py:cleo-argv",
                    "from cleo.io.inputs.argv_input import ArgvInput\nfrom cleo.io.inputs.definition import Definition\nfrom cleo.io.inputs.option import Option\nfrom cleo.io.inputs.argument import Argument\n\ndef run(argv):\n    defn = Definition([Argument('target'), Option('dry-run', 'd', flag=True)])\n    inp = ArgvInput(argv, defn)\n    return {'target': inp.argument('target'), 'dry_run': inp.option('dry-run')}\n",
                    [["cli", "deploy"]],
                    {"prefix": "cleo/io/inputs/", "glob": "*.py", "maxEntries": 30},
                    {"query": "class Definition", "pathPrefix": "cleo/", "maxResults": 10},
                ),
                (
                    "string-input",
                    None,
                    "from cleo.io.inputs.string_input import StringInput\n\ndef run(cmdline):\n    inp = StringInput(cmdline)\n    return inp.first_argument\n",
                    ["build --jobs=4 src/"],
                    {"prefix": "cleo/io/inputs/", "glob": "*.py", "maxEntries": 30},
                    {"query": "class StringInput", "pathPrefix": "cleo/", "maxResults": 10},
                ),
            ],
        },
        {
            "repo": "Fatal1ty__mashumaro",
            "pkg_root": None,
            "include_tests": True,
            "include_docs": True,
            "priority": ("mashumaro",),
            "max_files": 220,
            "tasks": [
                (
                    "dataclass-serde-a",
                    "w6-trackC-py:mashumaro-serde",
                    "from dataclasses import dataclass\nfrom mashumaro import DataClassDictMixin\n\n@dataclass\nclass Job(DataClassDictMixin):\n    id: int\n    tags: list[str]\n\ndef run(payload):\n    j = Job.from_dict(payload)\n    return j.to_dict()\n",
                    [{"id": 12, "tags": ["fast", "py"]}],
                    {"prefix": "mashumaro/", "glob": "*.py", "maxEntries": 35},
                    {"query": "class DataClassDictMixin", "pathPrefix": "mashumaro/", "maxResults": 10},
                ),
                (
                    "dataclass-serde-b",
                    "w6-trackC-py:mashumaro-serde",
                    "from dataclasses import dataclass\nfrom mashumaro.mixins.json import DataClassJSONMixin\n\n@dataclass\nclass Job(DataClassJSONMixin):\n    id: int\n    tags: list[str]\n\ndef run(payload_json):\n    j = Job.from_json(payload_json)\n    return {\"id\": j.id, \"json\": j.to_json()}\n",
                    ['{"id": 12, "tags": ["fast", "py"]}'],
                    {"prefix": "mashumaro/mixins/", "glob": "*.py", "maxEntries": 30},
                    {"query": "class DataClassJSONMixin", "pathPrefix": "mashumaro/", "maxResults": 10},
                ),
                (
                    "nested-dataclass",
                    None,
                    "from dataclasses import dataclass\nfrom mashumaro import DataClassDictMixin\n\n@dataclass\nclass Inner(DataClassDictMixin):\n    x: int\n\n@dataclass\nclass Outer(DataClassDictMixin):\n    name: str\n    inner: Inner\n\ndef run(raw):\n    o = Outer.from_dict(raw)\n    return o.to_dict()\n",
                    [{"name": "top", "inner": {"x": 42}}],
                    {"prefix": "mashumaro/core/", "glob": "*.py", "maxEntries": 30},
                    {"query": "CodeBuilder", "pathPrefix": "mashumaro/", "maxResults": 10},
                ),
            ],
        },
        {
            "repo": "pallets__werkzeug",
            "pkg_root": "src",
            "include_tests": True,
            "include_docs": True,
            "priority": ("werkzeug",),
            "max_files": 220,
            "tasks": [
                (
                    "routing-match-a",
                    "w6-trackC-py:werkzeug-route",
                    "from werkzeug.routing import Map, Rule\n\ndef run(path, method):\n    m = Map([Rule('/items/<int:item_id>', methods=['GET'], endpoint='get_item'), Rule('/items', methods=['POST'], endpoint='create_item')])\n    urls = m.bind('example.test')\n    return list(urls.match(path, method=method))\n",
                    ["/items/42", "GET"],
                    {"prefix": "werkzeug/routing/", "glob": "*.py", "maxEntries": 30},
                    {"query": "class Map", "pathPrefix": "werkzeug/routing/", "maxResults": 10},
                ),
                (
                    "routing-match-b",
                    "w6-trackC-py:werkzeug-route",
                    "from werkzeug.routing import Map, Rule\n\ndef run(path, method):\n    m = Map([Rule('/items/<int:item_id>', methods=['GET'], endpoint='get_item'), Rule('/items', methods=['POST'], endpoint='create_item')])\n    urls = m.bind('example.test')\n    return list(urls.match(path, method=method))\n",
                    ["/items", "POST"],
                    {"prefix": "werkzeug/routing/", "glob": "*.py", "maxEntries": 30},
                    {"query": "def match", "pathPrefix": "werkzeug/routing/", "maxResults": 10},
                ),
                (
                    "multidict-ops",
                    None,
                    "from werkzeug.datastructures import MultiDict\n\ndef run(pairs):\n    md = MultiDict(pairs)\n    return {'first_a': md.get('a'), 'all_a': md.getlist('a')}\n",
                    [[("a", "1"), ("b", "2"), ("a", "3")]],
                    {"prefix": "werkzeug/datastructures/", "glob": "*.py", "maxEntries": 30},
                    {"query": "class MultiDict", "pathPrefix": "werkzeug/", "maxResults": 10},
                ),
            ],
        },
        {
            "repo": "eliben__pyelftools",
            "pkg_root": None,
            "include_tests": True,
            "include_docs": True,
            "priority": ("elftools",),
            "max_files": 220,
            "tasks": [
                (
                    "uleb128-a",
                    "w6-trackC-py:pyelftools-leb",
                    "import io\nfrom elftools.common.construct_utils import ULEB128\n\ndef run(raw_hex):\n    return ULEB128.parse(bytes.fromhex(raw_hex))\n",
                    ["e58e26"],
                    {"prefix": "elftools/common/", "glob": "*.py", "maxEntries": 30},
                    {"query": "ULEB128", "pathPrefix": "elftools/", "maxResults": 10},
                ),
                (
                    "uleb128-b",
                    "w6-trackC-py:pyelftools-leb",
                    "from elftools.common.construct_utils import SLEB128\n\ndef run(raw_hex):\n    return SLEB128.parse(bytes.fromhex(raw_hex))\n",
                    ["9bf159"],
                    {"prefix": "elftools/common/", "glob": "*.py", "maxEntries": 30},
                    {"query": "SLEB128", "pathPrefix": "elftools/", "maxResults": 10},
                ),
                (
                    "cstring-stream",
                    None,
                    "import io\nfrom elftools.common.utils import parse_cstring_from_stream\n\ndef run(raw_hex):\n    s = io.BytesIO(bytes.fromhex(raw_hex))\n    return parse_cstring_from_stream(s).decode('ascii')\n",
                    ["68656c6c6f00776f726c64"],
                    {"prefix": "elftools/common/", "glob": "*.py", "maxEntries": 30},
                    {"query": "parse_cstring_from_stream", "pathPrefix": "elftools/", "maxResults": 10},
                ),
            ],
        },
        {
            "repo": "falconry__falcon",
            "pkg_root": None,
            "include_tests": True,
            "include_docs": False,
            "priority": ("falcon",),
            "max_files": 280,
            "stateful_env": {},
            "tasks": [
                (
                    "uri-template-a",
                    "w6-trackC-py:falcon-uri",
                    "from falcon.routing.compiled import CompiledRouter\n\ndef run(path):\n    r = CompiledRouter()\n    r.add_route('/v1/users/{uid}/orders', None, 'orders')\n    res = r.find(path)\n    return {'found': res is not None, 'params': res[2] if res else {}}\n",
                    ["/v1/users/u99/orders"],
                    {"prefix": "falcon/routing/", "glob": "*.py", "maxEntries": 30},
                    {"query": "class CompiledRouter", "pathPrefix": "falcon/", "maxResults": 10},
                ),
                (
                    "uri-template-b",
                    "w6-trackC-py:falcon-uri",
                    "from falcon.routing.compiled import CompiledRouter\n\ndef run(path):\n    r = CompiledRouter()\n    r.add_route('/v1/users/{uid}/orders', None, 'orders')\n    res = r.find(path)\n    return {'found': res is not None, 'params': res[2] if res else {}}\n",
                    ["/v1/users/u99/profile"],
                    {"prefix": "falcon/routing/", "glob": "*.py", "maxEntries": 30},
                    {"query": "def find", "pathPrefix": "falcon/routing/", "maxResults": 10},
                ),
                (
                    "parse-query-str",
                    None,
                    "from falcon.util.uri import parse_query_string\n\ndef run(qs):\n    return parse_query_string(qs)\n",
                    ["page=2&tag=py&tag=oss"],
                    {"prefix": "falcon/util/", "glob": "*.py", "maxEntries": 30},
                    {"query": "def parse_query_string", "pathPrefix": "falcon/", "maxResults": 10},
                ),
            ],
        },
        {
            "repo": "sdispater__pendulum",
            "pkg_root": "src",
            "include_tests": True,
            "include_docs": False,
            "priority": ("pendulum",),
            "max_files": 250,
            "stateful_env": {"TZ": "UTC"},
            "tasks": [
                (
                    "pendulum-add-a",
                    "w6-trackC-py:pendulum-dt",
                    "import pendulum\n\ndef run(iso_str, days):\n    dt = pendulum.parse(iso_str)\n    return dt.add(days=days).to_date_string()\n",
                    ["2025-02-26T10:00:00Z", 5],
                    {"prefix": "pendulum/", "glob": "*.py", "maxEntries": 35},
                    {"query": "def parse", "pathPrefix": "pendulum/", "maxResults": 10},
                ),
                (
                    "pendulum-add-b",
                    "w6-trackC-py:pendulum-dt",
                    "import pendulum\n\ndef run(iso_str, days):\n    dt = pendulum.parse(iso_str)\n    return dt.subtract(days=days).to_date_string()\n",
                    ["2025-02-26T10:00:00Z", 5],
                    {"prefix": "pendulum/", "glob": "*.py", "maxEntries": 35},
                    {"query": "def subtract", "pathPrefix": "pendulum/", "maxResults": 10},
                ),
                (
                    "pendulum-duration",
                    None,
                    "import pendulum\n\ndef run(secs):\n    d = pendulum.duration(seconds=secs)\n    return {'days': d.days, 'hours': d.hours, 'minutes': d.minutes}\n",
                    [93780],
                    {"prefix": "pendulum/", "glob": "*.py", "maxEntries": 35},
                    {"query": "class Duration", "pathPrefix": "pendulum/", "maxResults": 10},
                ),
            ],
        },
        {
            "repo": "pyparsing__pyparsing",
            "pkg_root": None,
            "include_tests": False,
            "include_docs": True,
            "priority": ("pyparsing",),
            "max_files": 220,
            "stateful_env": {},
            "tasks": [
                (
                    "kv-parse-a",
                    "w6-trackC-py:pyparsing-kv",
                    "import pyparsing as pp\n\ndef run(text):\n    pair = pp.Word(pp.alphas) + pp.Suppress('=') + pp.Word(pp.nums)\n    return pair.parse_string(text).as_list()\n",
                    ["port=8080"],
                    {"prefix": "pyparsing/", "glob": "*.py", "maxEntries": 30},
                    {"query": "def parse_string", "pathPrefix": "pyparsing/", "maxResults": 10},
                ),
                (
                    "kv-parse-b",
                    "w6-trackC-py:pyparsing-kv",
                    "import pyparsing as pp\n\ndef run(text):\n    pair = pp.Group(pp.Word(pp.alphas)('key') + pp.Suppress('=') + pp.pyparsing_common.integer('val'))\n    return pair.parse_string(text)[0].as_dict()\n",
                    ["port=8080"],
                    {"prefix": "pyparsing/", "glob": "*.py", "maxEntries": 30},
                    {"query": "class Group", "pathPrefix": "pyparsing/", "maxResults": 10},
                ),
                (
                    "delimited-list",
                    None,
                    "import pyparsing as pp\n\ndef run(text):\n    return pp.DelimitedList(pp.Word(pp.alphanums)).parse_string(text).as_list()\n",
                    ["alpha, beta, gamma"],
                    {"prefix": "pyparsing/", "glob": "*.py", "maxEntries": 30},
                    {"query": "DelimitedList", "pathPrefix": "pyparsing/", "maxResults": 10},
                ),
            ],
        },
        {
            "repo": "oauthlib__oauthlib",
            "pkg_root": None,
            "include_tests": True,
            "include_docs": False,
            "priority": ("oauthlib",),
            "max_files": 200,
            "stateful_env": {},
            "tasks": [
                (
                    "uri-params-a",
                    "w6-trackC-py:oauthlib-uri",
                    "from oauthlib.common import add_params_to_uri, urldecode\n\ndef run(uri, params):\n    u = add_params_to_uri(uri, params)\n    return {'uri': u, 'query': urldecode(u.split('?', 1)[1])}\n",
                    ["https://auth.example.test/authorize", [("response_type", "code"), ("scope", "read write")]],
                    {"prefix": "oauthlib/", "glob": "*.py", "maxEntries": 30},
                    {"query": "def add_params_to_uri", "pathPrefix": "oauthlib/", "maxResults": 10},
                ),
                (
                    "uri-params-b",
                    "w6-trackC-py:oauthlib-uri",
                    "from oauthlib.common import add_params_to_uri, add_params_to_qs\n\ndef run(uri, params):\n    u = add_params_to_uri(uri, params)\n    return {'uri': u, 'qs': add_params_to_qs('a=1', params)}\n",
                    ["https://auth.example.test/authorize?prompt=consent", [("response_type", "token")]],
                    {"prefix": "oauthlib/", "glob": "*.py", "maxEntries": 30},
                    {"query": "def add_params_to_qs", "pathPrefix": "oauthlib/", "maxResults": 10},
                ),
                (
                    "scope-to-list",
                    None,
                    "from oauthlib.oauth2.rfc6749.utils import scope_to_list, list_to_scope\n\ndef run(scope):\n    lst = scope_to_list(scope)\n    return {'list': lst, 'str': list_to_scope(lst)}\n",
                    ["openid profile email"],
                    {"prefix": "oauthlib/oauth2/rfc6749/", "glob": "*.py", "maxEntries": 30},
                    {"query": "def scope_to_list", "pathPrefix": "oauthlib/", "maxResults": 10},
                ),
            ],
        },
        {
            "repo": "pydoit__doit",
            "pkg_root": None,
            "include_tests": True,
            "include_docs": True,
            "priority": ("doit",),
            "max_files": 200,
            "tasks": [
                (
                    "doit-task-a",
                    "w6-trackC-py:doit-task",
                    "from doit.task import dict_to_task\n\ndef run(name, targets):\n    t = dict_to_task({'name': name, 'actions': [lambda: True], 'targets': targets})\n    return {'name': t.name, 'targets': list(t.targets)}\n",
                    ["build_pkg", ["dist/app.whl"]],
                    {"prefix": "doit/", "glob": "*.py", "maxEntries": 30},
                    {"query": "def dict_to_task", "pathPrefix": "doit/", "maxResults": 10},
                ),
                (
                    "doit-task-b",
                    "w6-trackC-py:doit-task",
                    "from doit.task import dict_to_task\n\ndef run(name, targets):\n    t = dict_to_task({'name': name, 'actions': None, 'task_dep': targets})\n    return {'name': t.name, 'deps': list(t.task_dep)}\n",
                    ["build_pkg", ["lint", "test"]],
                    {"prefix": "doit/", "glob": "*.py", "maxEntries": 30},
                    {"query": "class Task", "pathPrefix": "doit/", "maxResults": 10},
                ),
                (
                    "doit-cmdparse",
                    None,
                    "from doit.cmdparse import CmdOption\n\ndef run(name, short):\n    opt = CmdOption({'name': name, 'short': short, 'type': bool, 'default': False})\n    return {'name': opt.name, 'short': opt.short}\n",
                    ["verbose", "v"],
                    {"prefix": "doit/", "glob": "*.py", "maxEntries": 30},
                    {"query": "class CmdOption", "pathPrefix": "doit/", "maxResults": 10},
                ),
            ],
        },
        {
            "repo": "pyinvoke__invoke",
            "pkg_root": None,
            "include_tests": True,
            "include_docs": True,
            "priority": ("invoke",),
            "max_files": 200,
            "stateful_env": {},
            "tasks": [
                (
                    "invoke-config-a",
                    "w6-trackC-py:invoke-cfg",
                    "from invoke.config import Config\n\ndef run(ov):\n    c = Config(overrides=ov)\n    return {'pty': c.run.pty, 'warn': c.run.warn}\n",
                    [{"run": {"pty": True, "warn": False}}],
                    {"prefix": "invoke/", "glob": "*.py", "maxEntries": 30},
                    {"query": "class Config", "pathPrefix": "invoke/", "maxResults": 10},
                ),
                (
                    "invoke-config-b",
                    "w6-trackC-py:invoke-cfg",
                    "from invoke.config import Config\n\ndef run(ov):\n    c = Config(overrides=ov)\n    return {'pty': c.run.pty, 'warn': c.run.warn}\n",
                    [{"run": {"pty": False, "warn": True}}],
                    {"prefix": "invoke/", "glob": "*.py", "maxEntries": 30},
                    {"query": "class DataProxy", "pathPrefix": "invoke/", "maxResults": 10},
                ),
                (
                    "invoke-parser",
                    None,
                    "from invoke.parser import Argument, Context, Parser\n\ndef run(argv):\n    ctx = Context(name='deploy', args=[Argument('env'), Argument('dry', kind=bool)])\n    res = Parser([ctx]).parse_argv(argv)\n    return {k: v.value for k, v in res[0].args.items()}\n",
                    [["deploy", "--env", "staging", "--dry"]],
                    {"prefix": "invoke/parser/", "glob": "*.py", "maxEntries": 30},
                    {"query": "class Parser", "pathPrefix": "invoke/", "maxResults": 10},
                ),
            ],
        },
        {
            "repo": "PyCQA__bandit",
            "pkg_root": None,
            "include_tests": True,
            "include_docs": True,
            "priority": ("bandit",),
            "max_files": 220,
            "record_fixture": True,
            "tasks": [
                (
                    "bandit-issue-a",
                    "w6-trackC-py:bandit-issue",
                    "from bandit.core.issue import Issue\n\ndef run(sev, conf):\n    iss = Issue(severity=sev, confidence=conf, text='shell=True', ident='B602')\n    return iss.as_dict(with_code=False)\n",
                    ["HIGH", "MEDIUM"],
                    {"prefix": "bandit/core/", "glob": "*.py", "maxEntries": 30},
                    {"query": "class Issue", "pathPrefix": "bandit/", "maxResults": 10},
                ),
                (
                    "bandit-issue-b",
                    "w6-trackC-py:bandit-issue",
                    "from bandit.core.issue import Issue\n\ndef run(sev, conf):\n    iss = Issue(severity=sev, confidence=conf, text='shell=True', ident='B602')\n    return iss.as_dict(with_code=False)\n",
                    ["LOW", "HIGH"],
                    {"prefix": "bandit/core/", "glob": "*.py", "maxEntries": 30},
                    {"query": "def as_dict", "pathPrefix": "bandit/", "maxResults": 10},
                ),
                (
                    "bandit-filter",
                    None,
                    "from bandit.core.issue import Issue\n\ndef run(sev):\n    iss = Issue(severity=sev, confidence='HIGH', text='md5')\n    return iss.filter('MEDIUM', 'MEDIUM')\n",
                    ["LOW"],
                    {"prefix": "bandit/core/", "glob": "*.py", "maxEntries": 30},
                    {"query": "def filter", "pathPrefix": "bandit/core/", "maxResults": 10},
                ),
            ],
        },
        {
            "repo": "Delgan__loguru",
            "pkg_root": None,
            "include_tests": True,
            "include_docs": True,
            "priority": ("loguru",),
            "max_files": 200,
            "record_fixture": True,
            "tasks": [
                (
                    "loguru-colorizer-a",
                    "w6-trackC-py:loguru-color",
                    "from loguru._colorizer import Colorizer\n\ndef run(msg):\n    return Colorizer.prepare_format(msg).strip()\n",
                    ["<green>{level}</green>: {message}"],
                    {"prefix": "loguru/", "glob": "*.py", "maxEntries": 30},
                    {"query": "class Colorizer", "pathPrefix": "loguru/", "maxResults": 10},
                ),
                (
                    "loguru-colorizer-b",
                    "w6-trackC-py:loguru-color",
                    "from loguru._colorizer import Colorizer\n\ndef run(msg):\n    return Colorizer.ansify(Colorizer.prepare_format(msg).strip())\n",
                    ["<red>ERR</red>: fail"],
                    {"prefix": "loguru/", "glob": "*.py", "maxEntries": 30},
                    {"query": "def ansify", "pathPrefix": "loguru/", "maxResults": 10},
                ),
                (
                    "loguru-datetime",
                    None,
                    "from loguru._datetime import aware_now\n\ndef run(s):\n    return len(s) > 0\n",
                    ["ok"],
                    {"prefix": "loguru/", "glob": "*.py", "maxEntries": 30},
                    {"query": "aware_now", "pathPrefix": "loguru/", "maxResults": 10},
                ),
            ],
        },
        {
            "repo": "prompt-toolkit__python-prompt-toolkit",
            "pkg_root": "src",
            "include_tests": True,
            "include_docs": True,
            "priority": ("prompt_toolkit",),
            "max_files": 320,
            "record_fixture": True,
            "tasks": [
                (
                    "ptk-doc-a",
                    "w6-trackC-py:ptk-doc",
                    "from prompt_toolkit.document import Document\n\ndef run(txt, pos):\n    d = Document(txt, cursor_position=pos)\n    return {'line': d.cursor_position_row, 'col': d.cursor_position_col, 'word': d.get_word_before_cursor()}\n",
                    ["hello world\nsecond line", 18],
                    {"prefix": "prompt_toolkit/", "glob": "*.py", "maxEntries": 30},
                    {"query": "class Document", "pathPrefix": "prompt_toolkit/", "maxResults": 10},
                ),
                (
                    "ptk-doc-b",
                    "w6-trackC-py:ptk-doc",
                    "from prompt_toolkit.document import Document\n\ndef run(txt, pos):\n    d = Document(txt, cursor_position=pos)\n    return {'line': d.cursor_position_row, 'col': d.cursor_position_col, 'word': d.get_word_under_cursor()}\n",
                    ["hello world\nsecond line", 14],
                    {"prefix": "prompt_toolkit/", "glob": "*.py", "maxEntries": 30},
                    {"query": "get_word_under_cursor", "pathPrefix": "prompt_toolkit/", "maxResults": 10},
                ),
                (
                    "ptk-word-completer",
                    None,
                    "from prompt_toolkit.completion import WordCompleter\nfrom prompt_toolkit.document import Document\n\ndef run(words, prefix):\n    c = WordCompleter(words)\n    return [x.text for x in c.get_completions(Document(prefix), None)]\n",
                    [["deploy", "delete", "describe", "apply"], "de"],
                    {"prefix": "prompt_toolkit/completion/", "glob": "*.py", "maxEntries": 30},
                    {"query": "class WordCompleter", "pathPrefix": "prompt_toolkit/", "maxResults": 10},
                ),
            ],
        },
        {
            "repo": "benoitc__gunicorn",
            "pkg_root": None,
            "include_tests": True,
            "include_docs": False,
            "priority": ("gunicorn",),
            "max_files": 320,
            "record_fixture": True,
            "tasks": [
                (
                    "gunicorn-uri-a",
                    "w6-trackC-py:gunicorn-uri",
                    "from gunicorn.util import split_request_uri\n\ndef run(uri):\n    p = split_request_uri(uri)\n    return {'scheme': p.scheme, 'netloc': p.netloc, 'path': p.path, 'query': p.query}\n",
                    ["https://api.example.test:8443/v2/jobs?limit=25"],
                    {"prefix": "gunicorn/", "glob": "*.py", "maxEntries": 30},
                    {"query": "def split_request_uri", "pathPrefix": "gunicorn/", "maxResults": 10},
                ),
                (
                    "gunicorn-uri-b",
                    "w6-trackC-py:gunicorn-uri",
                    "from gunicorn.util import split_request_uri, bytes_to_str\n\ndef run(uri):\n    p = split_request_uri(uri)\n    return {'path': p.path, 'query': bytes_to_str(p.query.encode('utf-8'))}\n",
                    ["http://localhost:8000/items?q=tag&n=1"],
                    {"prefix": "gunicorn/", "glob": "*.py", "maxEntries": 30},
                    {"query": "def bytes_to_str", "pathPrefix": "gunicorn/", "maxResults": 10},
                ),
                (
                    "gunicorn-split-addr",
                    None,
                    "from gunicorn.util import parse_address\n\ndef run(addr):\n    return list(parse_address(addr))\n",
                    ["127.0.0.1:8080"],
                    {"prefix": "gunicorn/", "glob": "*.py", "maxEntries": 30},
                    {"query": "def parse_address", "pathPrefix": "gunicorn/", "maxResults": 10},
                ),
            ],
        },
        {
            "repo": "nedbat__coveragepy",
            "pkg_root": None,
            "include_tests": True,
            "include_docs": True,
            "priority": ("coverage",),
            "max_files": 220,
            "record_fixture": True,
            "tasks": [
                (
                    "cov-numbits-a",
                    "w6-trackC-py:coverage-numbits",
                    "from coverage.numbits import nums_to_numbits, numbits_to_nums, numbits_union\n\ndef run(a, b):\n    u = numbits_union(nums_to_numbits(a), nums_to_numbits(b))\n    return numbits_to_nums(u)\n",
                    [[1, 3, 5, 10], [3, 4, 10, 12]],
                    {"prefix": "coverage/", "glob": "*.py", "maxEntries": 30},
                    {"query": "def numbits_union", "pathPrefix": "coverage/", "maxResults": 10},
                ),
                (
                    "cov-numbits-b",
                    "w6-trackC-py:coverage-numbits",
                    "from coverage.numbits import nums_to_numbits, numbits_to_nums, numbits_intersection\n\ndef run(a, b):\n    inter = numbits_intersection(nums_to_numbits(a), nums_to_numbits(b))\n    return numbits_to_nums(inter)\n",
                    [[1, 3, 5, 10], [3, 4, 10, 12]],
                    {"prefix": "coverage/", "glob": "*.py", "maxEntries": 30},
                    {"query": "def numbits_intersection", "pathPrefix": "coverage/", "maxResults": 10},
                ),
                (
                    "cov-numbits-any",
                    None,
                    "from coverage.numbits import nums_to_numbits, numbits_any_intersection\n\ndef run(a, b):\n    return numbits_any_intersection(nums_to_numbits(a), nums_to_numbits(b))\n",
                    [[2, 8, 15], [7, 8, 20]],
                    {"prefix": "coverage/", "glob": "*.py", "maxEntries": 30},
                    {"query": "def numbits_any_intersection", "pathPrefix": "coverage/", "maxResults": 10},
                ),
            ],
        },
        {
            "repo": "pydicom__pydicom",
            "pkg_root": "src",
            "include_tests": True,
            "include_docs": True,
            "priority": ("pydicom",),
            "max_files": 240,
            "tasks": [
                (
                    "dicom-tag-a",
                    "w6-trackC-py:pydicom-tag",
                    "from pydicom.tag import Tag\n\ndef run(g, e):\n    t = Tag(g, e)\n    return {'group': t.group, 'elem': t.element, 'hex': f'{int(t):08x}'}\n",
                    [0x0010, 0x0020],
                    {"prefix": "pydicom/", "glob": "*.py", "maxEntries": 30},
                    {"query": "def Tag(", "pathPrefix": "pydicom/", "maxResults": 10},
                ),
                (
                    "dicom-tag-b",
                    "w6-trackC-py:pydicom-tag",
                    "from pydicom.tag import Tag\n\ndef run(g, e):\n    t = Tag((g, e))\n    return {'is_private': t.is_private, 'json_key': t.json_key}\n",
                    [0x0011, 0x1001],
                    {"prefix": "pydicom/", "glob": "*.py", "maxEntries": 30},
                    {"query": "def is_private", "pathPrefix": "pydicom/", "maxResults": 10},
                ),
                (
                    "dicom-uid",
                    None,
                    "from pydicom.uid import UID\n\ndef run(val):\n    u = UID(val)\n    return {'valid': u.is_valid, 'private': u.is_private}\n",
                    ["1.2.840.10008.1.2.1"],
                    {"prefix": "pydicom/", "glob": "*.py", "maxEntries": 30},
                    {"query": "class UID", "pathPrefix": "pydicom/", "maxResults": 10},
                ),
            ],
        },
        {
            "repo": "tobymao__sqlglot",
            "pkg_root": None,
            "include_tests": False,
            "include_docs": False,
            "priority": ("sqlglot/expressions.py", "sqlglot/parser.py", "sqlglot/tokens.py", "sqlglot/generator.py", "sqlglot/__init__.py", "sqlglot"),
            "max_files": 320,
            "record_fixture": True,
            "tasks": [
                (
                    "transpile-a",
                    "w6-trackC-py:sqlglot-transpile",
                    "import sqlglot\n\ndef run(sql):\n    return sqlglot.transpile(sql, read='postgres', write='sqlite')[0]\n",
                    ["SELECT CAST(x AS TEXT), COALESCE(a, 0) FROM t WHERE y ILIKE '%ok%'"],
                    {"prefix": "sqlglot/dialects/", "glob": "*.py", "maxEntries": 35},
                    {"query": "def transpile", "pathPrefix": "sqlglot/", "maxResults": 10},
                ),
                (
                    "transpile-b",
                    "w6-trackC-py:sqlglot-transpile",
                    "import sqlglot\n\ndef run(sql):\n    return sqlglot.transpile(sql, read='postgres', write='duckdb')[0]\n",
                    ["SELECT CAST(x AS TEXT), COALESCE(a, 0) FROM t WHERE y ILIKE '%ok%'"],
                    {"prefix": "sqlglot/dialects/", "glob": "*.py", "maxEntries": 35},
                    {"query": "class DuckDB", "pathPrefix": "sqlglot/", "maxResults": 10},
                ),
                (
                    "extract-tables",
                    None,
                    "import sqlglot\nfrom sqlglot import exp\n\ndef run(sql):\n    tree = sqlglot.parse_one(sql)\n    return sorted(t.name for t in tree.find_all(exp.Table))\n",
                    ["SELECT u.id FROM users u JOIN orders o ON u.id = o.user_id"],
                    {"prefix": "sqlglot/", "glob": "*.py", "maxEntries": 35},
                    {"query": "def parse_one", "pathPrefix": "sqlglot/", "maxResults": 10},
                ),
            ],
        },
    ]

    for rspec in repo_specs:
        repo_name = rspec["repo"]
        if repo_name.lower() in forbidden["repos"] or repo_name.lower() in forbidden["wave4_repos"]:
            print(f"[Track C PY SKIP REPO] {repo_name}: blocked by RealExecBench/eval/Wave4", file=sys.stderr)
            continue
        try:
            base_files = load_oss_py_files(
                repo_name,
                pkg_root=rspec.get("pkg_root"),
                priority_subdirs=rspec.get("priority", ()),
                include_tests=bool(rspec.get("include_tests")),
                include_docs=bool(rspec.get("include_docs")),
                max_files=int(rspec.get("max_files", 250)),
            )
        except Exception as exc:
            print(f"[Track C PY SKIP REPO] {repo_name}: {exc}", file=sys.stderr)
            continue
        if len(base_files) <= ADAPTIVE_MANIFEST_FILE_THRESHOLD:
            print(f"[Track C PY SKIP REPO] {repo_name}: only {len(base_files)} files", file=sys.stderr)
            continue

        slug = repo_name.lower().replace("__", "-").replace("_", "-")
        for suffix, pair_id, code, args, list_req, search_req in rspec["tasks"]:
            files = dict(base_files)
            files["wave6_entry.py"] = code
            tid = f"w6py-search-{slug}-{suffix}"
            fam = f"w6py-search:{repo_name}:{suffix}"
            try:
                row = _build_track_c_py_row(
                    task_id=tid,
                    family=fam,
                    pair_id=pair_id,
                    repo_name=repo_name,
                    files=files,
                    entry_file="wave6_entry.py",
                    entry="run",
                    args=args,
                    list_req=list_req,
                    search_req=search_req,
                    forbidden=forbidden,
                    stateful_env=rspec.get("stateful_env"),
                    record_fixture=bool(rspec.get("record_fixture")),
                )
                rows.append(row)
                print(f"  [Track C PY OK] {tid} files={len(files)} totTok={row['metadata']['totalContextTokens']}", flush=True)
            except Exception as exc:
                print(f"  [Track C PY SKIP] {tid}: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)

    return rows


def main() -> int:
    parser = argparse.ArgumentParser(description="Build Wave 6 Python Track A & Track C dataset")
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_OUTPUT_DIR)
    parser.add_argument("--tracks", type=str, default="A,C")
    args = parser.parse_args()

    args.out_dir.mkdir(parents=True, exist_ok=True)
    wanted = {t.strip().upper() for t in args.tracks.split(",") if t.strip()}
    forbidden = load_forbidden_references()

    track_a = build_track_a_py_tasks(forbidden) if "A" in wanted else []
    track_c = build_track_c_py_tasks(forbidden) if "C" in wanted else []

    seen: set[str] = set()
    unique_rows: list[dict[str, Any]] = []
    for r in track_a + track_c:
        if r["id"] in seen:
            continue
        seen.add(r["id"])
        unique_rows.append(r)

    out_jsonl = args.out_dir / "py-tasks.jsonl"
    with out_jsonl.open("w", encoding="utf-8") as fh:
        for r in unique_rows:
            fh.write(_json_compact(r) + "\n")

    summary = {
        "schema": "wave6-py-summary/1",
        "generatedAt": datetime.now(timezone.utc).isoformat(),
        "totalTasks": len(unique_rows),
        "byTrack": {
            "track_a_aliasing": len(track_a),
            "track_c_code_search": len(track_c),
        },
        "trackAFamilies": len({r["family"] for r in track_a}),
        "trackCRepos": len({r["metadata"]["ossRepo"] for r in track_c}),
        "outJsonl": str(out_jsonl),
    }
    (args.out_dir / "py-summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(summary, indent=2), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
