#!/usr/bin/env python3
"""Merge, 2x Live-Bridge Replay, Exact cl100k_base Token Check, and 5-Axis Zero-Leakage Audit
for Wave 6 — Targeted Bottleneck Data.

Outputs:
  - <out-dir>/tasks.jsonl
  - <out-dir>/audit.json
  - Copies both files to /home/werg/tracing-js-self/runs/wave6-targeted-bottlenecks/
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from typing import Any

import tiktoken  # type: ignore[import-not-found]

_ENC = tiktoken.get_encoding("cl100k_base")

_REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_WORK_DIR = _REPO_ROOT / "runs" / "wave6-targeted-bottlenecks"
MAIN_OUT_DIR = Path("/home/werg/tracing-js-self/runs/wave6-targeted-bottlenecks")

DEFAULT_REALEXEC_BM = Path("/home/werg/tracing-js-self/runs/realexecbench-v1/benchmark.jsonl")
DEFAULT_REALEXEC_MAN = Path("/home/werg/tracing-js-self/runs/realexecbench-v1/manifest.json")
DEFAULT_STAGE8_EVAL = Path("/home/werg/tracing-js-self/runs/messy-v6-stage8/eval-manifest-260.json")
DEFAULT_STAGE8_JSONL = Path("/home/werg/tracing-js-self/runs/messy-v6-stage8/stage8-exported.jsonl")
DEFAULT_WAVE4_AUDIT = Path("/home/werg/tracing-js-self/runs/wave4-nextgen-cli-stateful-search/audit.json")

MAX_INIT_PROMPT_TOKENS = 43_000
MAX_CONTEXT_TOKENS = 64_000
MAX_TURN_TOKENS = 19_000


def _json_compact(val: Any) -> str:
    return json.dumps(val, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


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
    return len(_ENC.encode(text, disallowed_special=()))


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


def exact_episode_tokens(messages: list[dict[str, Any]]) -> dict[str, int]:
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
    return {
        "initialPromptTokens": init_prompt,
        "totalContextTokens": total,
        "maxTurnTokens": max_turn,
    }


def _is_preexported_row(item: dict[str, Any]) -> bool:
    return bool(
        isinstance(item, dict)
        and isinstance(item.get("messages"), list)
        and bool(item["messages"])
        and isinstance(item.get("sourceHash"), str)
        and bool(item["sourceHash"])
        and isinstance(item.get("task"), dict)
        and isinstance(item.get("id"), str)
        and isinstance(item.get("task_id"), str)
        and isinstance(item.get("family"), str)
        and isinstance(item.get("split_component"), str)
        and item.get("split") == "train"
    )


def _pct(vals: list[int], q: float) -> int:
    if not vals:
        return 0
    s = sorted(vals)
    return s[min(len(s) - 1, int(len(s) * q))]


def _dist(vals: list[int]) -> dict[str, Any]:
    if not vals:
        return {"min": 0, "p50": 0, "p90": 0, "max": 0, "mean": 0.0}
    return {
        "min": min(vals),
        "p50": _pct(vals, 0.50),
        "p90": _pct(vals, 0.90),
        "max": max(vals),
        "mean": round(sum(vals) / len(vals), 1),
    }


class BridgeClient:
    def __init__(self, cmd: list[str], env: dict[str, str] | None = None) -> None:
        self._proc = subprocess.Popen(
            cmd,
            cwd=str(_REPO_ROOT),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
            env=env,
        )
        self._seq = 0

    def request(self, op: str, **kwargs: Any) -> Any:
        assert self._proc.stdin is not None and self._proc.stdout is not None
        self._seq += 1
        req_id = f"w6-{self._seq}"
        payload = {"id": req_id, "op": op, **kwargs}
        self._proc.stdin.write(_json_compact(payload) + "\n")
        self._proc.stdin.flush()
        line = self._proc.stdout.readline()
        if not line:
            err_tail = self._proc.stderr.read() if self._proc.stderr else ""
            raise RuntimeError(f"Bridge EOF during op={op}: {err_tail[-400:]}")
        resp = json.loads(line)
        if not resp.get("ok"):
            err = resp.get("error") or {}
            raise RuntimeError(f"Bridge error on {op}: {err.get('name')}: {err.get('message')}")
        return resp["result"]

    def close(self) -> None:
        try:
            if self._proc.stdin:
                self._proc.stdin.close()
        except Exception:
            pass
        try:
            self._proc.wait(timeout=5)
        except Exception:
            self._proc.kill()


def _replay_rows_on_bridge(
    rows: list[dict[str, Any]],
    cmd: list[str],
    env_override: dict[str, str] | None = None,
) -> list[tuple[str, bool, dict[str, Any] | None, str | None]]:
    env = os.environ.copy()
    if env_override:
        env.update(env_override)
    client = BridgeClient(cmd, env=env)
    results: list[tuple[str, bool, dict[str, Any] | None, str | None]] = []
    try:
        health = client.request("health")
        if not health or not health.get("schema"):
            raise RuntimeError(f"Unexpected bridge health: {health}")
        for row in rows:
            tid = str(row["id"])
            sid = None
            try:
                started = client.request("start", task=row["task"])
                sid = started["sessionId"]
                init_msgs = started["messages"]
                msgs = row["messages"]
                if msgs[: len(init_msgs)] != init_msgs:
                    raise AssertionError(f"Initial prompt mismatch on {tid}")
                idx = len(init_msgs)
                final_grade = None
                while idx < len(msgs):
                    asst = msgs[idx]
                    idx += 1
                    if asst.get("role") != "assistant":
                        raise AssertionError(f"Expected assistant message at {idx - 1}")
                    step_res = client.request("step", sessionId=sid, action=asst, generatedTokens=16)
                    for obs in step_res["messages"]:
                        if msgs[idx] != obs:
                            raise AssertionError(f"Observation mismatch at {idx}")
                        idx += 1
                    if step_res["done"]:
                        final_grade = step_res["grade"]
                        break
                if idx != len(msgs):
                    raise AssertionError(f"Unconsumed messages ({idx}/{len(msgs)})")
                if not final_grade:
                    final_grade = client.request("grade", sessionId=sid, totalGeneratedTokens=len(msgs) * 16)
                if not (final_grade.get("success") and final_grade.get("complete")):
                    raise AssertionError(f"Grade failed: {final_grade}")
                results.append((tid, True, final_grade, None))
            except Exception as exc:
                results.append((tid, False, None, f"{type(exc).__name__}: {exc}"))
            finally:
                if sid is not None:
                    try:
                        client.request("close", sessionId=sid)
                    except Exception:
                        pass
    finally:
        client.close()
    return results


def verify_2x_bridge_replay(
    js_rows: list[dict[str, Any]],
    py_rows: list[dict[str, Any]],
    workers: int = 2,
) -> dict[str, Any]:
    node_cmd = ["node", str(_REPO_ROOT / "tools" / "tinker-execution.mjs")]
    py_cmd = [sys.executable, str(_REPO_ROOT / "tools" / "tinker-execution-py.py")]

    def _run_2x(rows: list[dict[str, Any]], cmd: list[str], env_a: dict[str, str] | None, env_b: dict[str, str] | None) -> tuple[set[str], list[dict[str, str]]]:
        if not rows:
            return set(), []
        chunk_size = max(1, (len(rows) + workers - 1) // workers)
        chunks = [rows[i : i + chunk_size] for i in range(0, len(rows), chunk_size)]
        pass_a: dict[str, dict[str, Any]] = {}
        pass_b: dict[str, dict[str, Any]] = {}
        failures: list[dict[str, str]] = []

        with ThreadPoolExecutor(max_workers=min(4, max(1, workers))) as pool:
            futs_a = [pool.submit(_replay_rows_on_bridge, ch, cmd, env_a) for ch in chunks]
            for fut in as_completed(futs_a):
                for tid, ok, grade, err in fut.result():
                    if ok and grade is not None:
                        pass_a[tid] = grade
                    else:
                        failures.append({"id": tid, "run": "run1", "error": str(err)})

            futs_b = [pool.submit(_replay_rows_on_bridge, ch, cmd, env_b) for ch in chunks]
            for fut in as_completed(futs_b):
                for tid, ok, grade, err in fut.result():
                    if ok and grade is not None:
                        pass_b[tid] = grade
                    else:
                        failures.append({"id": tid, "run": "run2", "error": str(err)})

        verified_ids: set[str] = set()
        for r in rows:
            tid = str(r["id"])
            ga = pass_a.get(tid)
            gb = pass_b.get(tid)
            if ga is not None and gb is not None:
                if ga == gb:
                    verified_ids.add(tid)
                else:
                    failures.append({"id": tid, "run": "compare", "error": "2x grades differ"})
        return verified_ids, failures

    js_ok_ids, js_fails = _run_2x(js_rows, node_cmd, None, None)
    py_ok_ids, py_fails = _run_2x(py_rows, py_cmd, {"PYTHONHASHSEED": "101"}, {"PYTHONHASHSEED": "202"})

    return {
        "javascript": {
            "total": len(js_rows),
            "verified": len(js_ok_ids),
            "passes": 2,
            "allIdentical": len(js_ok_ids) == len(js_rows) and not js_fails,
            "failures": js_fails[:20],
        },
        "python": {
            "total": len(py_rows),
            "verified": len(py_ok_ids),
            "passes": 2,
            "hashSeeds": [101, 202],
            "allIdentical": len(py_ok_ids) == len(py_rows) and not py_fails,
            "failures": py_fails[:20],
        },
        "verifiedIds": js_ok_ids | py_ok_ids,
    }


def load_forbidden_5axis() -> tuple[dict[str, set[str]], set[str], int]:
    ids: set[str] = set()
    families: set[str] = set()
    source_hashes: set[str] = set()
    split_components: set[str] = set()
    norm_source_hashes: set[str] = set()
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
                norm_source_hashes.add(_normalized_task_source_sha256(r["task"]))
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
                    norm_source_hashes.add(_normalized_task_source_sha256(r["task"]))
                m = r.get("metadata") or {}
                for k in ("repo", "ossRepo", "github", "sourceRepo"):
                    if m.get(k):
                        repos.add(str(m[k]).lower())

    wave4_repos: set[str] = set()
    if DEFAULT_WAVE4_AUDIT.exists():
        w4 = json.loads(DEFAULT_WAVE4_AUDIT.read_text(encoding="utf-8"))
        for c in (w4.get("trackCStats") or {}).get("codebases") or []:
            wave4_repos.add(str(c).lower())

    return (
        {
            "task_id": ids,
            "family": families,
            "sourceHash": source_hashes,
            "split_component": split_components,
            "normalizedSourceSha256": norm_source_hashes,
            "repo": repos,
        },
        wave4_repos,
        len(eval_ids),
    )


def run_5axis_zero_leakage(
    rows: list[dict[str, Any]],
    forbidden: dict[str, set[str]],
    wave4_repos: set[str],
    eval_id_count: int,
) -> dict[str, Any]:
    overlaps: dict[str, list[str]] = {
        "task_id": [],
        "family": [],
        "sourceHash": [],
        "split_component": [],
        "normalizedSourceSha256": [],
        "repo": [],
        "wave4TrackCRepo": [],
    }
    for r in rows:
        tid = str(r.get("id") or r.get("task_id") or "")
        if tid in forbidden["task_id"]:
            overlaps["task_id"].append(tid)
        fam = str(r.get("family") or "")
        if fam in forbidden["family"]:
            overlaps["family"].append(fam)
        sh = str(r.get("sourceHash") or "")
        if sh in forbidden["sourceHash"]:
            overlaps["sourceHash"].append(sh)
        sc = str(r.get("split_component") or "")
        if sc in forbidden["split_component"]:
            overlaps["split_component"].append(sc)
        nh = _normalized_task_source_sha256(r.get("task") or {})
        if nh in forbidden["normalizedSourceSha256"]:
            overlaps["normalizedSourceSha256"].append(tid)
        meta = r.get("metadata") or {}
        repo = str(meta.get("ossRepo") or "").lower()
        if repo:
            if repo in forbidden["repo"]:
                overlaps["repo"].append(repo)
            if meta.get("track") == "track_c_code_search" and repo in wave4_repos:
                overlaps["wave4TrackCRepo"].append(repo)

    counts = {k: len(set(v)) for k, v in overlaps.items()}
    return {
        "passed": all(c == 0 for c in counts.values()),
        "checkedAgainst": [
            str(DEFAULT_REALEXEC_BM),
            str(DEFAULT_REALEXEC_MAN),
            str(DEFAULT_STAGE8_EVAL),
            str(DEFAULT_WAVE4_AUDIT),
        ],
        "forbiddenCounts": {k: len(v) for k, v in forbidden.items()},
        "stage8EvalManifestIds": eval_id_count,
        "overlapCounts": counts,
        "overlaps": {k: sorted(set(v))[:10] for k, v in overlaps.items()},
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Merge and strictly verify Wave 6 dataset")
    parser.add_argument("--work-dir", type=Path, default=DEFAULT_WORK_DIR)
    parser.add_argument("--workers", type=int, default=2)
    parser.add_argument("--no-copy-main", action="store_true")
    parser.add_argument("--skip-targets-check", action="store_true")
    args = parser.parse_args()

    js_path = args.work_dir / "js-tasks.jsonl"
    py_path = args.work_dir / "py-tasks.jsonl"

    raw_rows: list[dict[str, Any]] = []
    for p in (js_path, py_path):
        if p.exists():
            for line in p.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    raw_rows.append(json.loads(line))

    # Deduplicate by id & verify _is_preexported_row + exact cl100k_base token budgets
    seen_ids: set[str] = set()
    kept_rows: list[dict[str, Any]] = []
    skipped_rows: list[dict[str, str]] = []

    for row in raw_rows:
        tid = str(row.get("id") or row.get("task_id") or "")
        if not tid or tid in seen_ids:
            continue
        seen_ids.add(tid)
        row["id"] = tid
        row["task_id"] = tid
        row["split"] = "train"

        if not _is_preexported_row(row):
            skipped_rows.append({"id": tid, "reason": "failed _is_preexported_row"})
            continue

        toks = exact_episode_tokens(row["messages"])
        if (
            toks["initialPromptTokens"] > MAX_INIT_PROMPT_TOKENS
            or toks["totalContextTokens"] > MAX_CONTEXT_TOKENS
            or toks["maxTurnTokens"] > MAX_TURN_TOKENS
        ):
            skipped_rows.append({
                "id": tid,
                "reason": f"token budget exceeded: {toks}",
            })
            continue

        meta = row.setdefault("metadata", {})
        meta["initialPromptTokens"] = toks["initialPromptTokens"]
        meta["totalContextTokens"] = toks["totalContextTokens"]
        meta["maxTurnTokens"] = toks["maxTurnTokens"]
        meta["tiktokenTokens"] = toks["totalContextTokens"]
        kept_rows.append(row)

    js_rows = [r for r in kept_rows if (r.get("task") or {}).get("language") in ("js", "ts")]
    py_rows = [r for r in kept_rows if (r.get("task") or {}).get("language") == "py"]

    print(f"Replaying 2x live bridges: JS/TS={len(js_rows)}, Python={len(py_rows)} (workers={args.workers})...", flush=True)
    replay_res = verify_2x_bridge_replay(js_rows, py_rows, workers=min(4, max(1, args.workers)))
    verified_ids = replay_res["verifiedIds"]

    final_rows = [r for r in kept_rows if r["id"] in verified_ids]
    for r in kept_rows:
        if r["id"] not in verified_ids:
            skipped_rows.append({"id": r["id"], "reason": "failed 2x bridge replay"})

    # Audit distributions & tracks
    by_track: dict[str, int] = {}
    by_lang: dict[str, int] = {}
    pair_groups: dict[str, list[str]] = {}
    track_b_families: set[str] = set()
    track_c_repos: set[str] = set()
    track_c_file_counts: list[int] = []
    track_a_by_lang: dict[str, int] = {}
    track_c_by_lang: dict[str, int] = {}
    pair_groups_by_track: dict[str, set[str]] = {}

    init_toks: list[int] = []
    tot_toks: list[int] = []
    turn_toks: list[int] = []

    for r in final_rows:
        meta = r["metadata"]
        tr = str(meta.get("track") or "unknown")
        lg = str((r.get("task") or {}).get("language") or meta.get("language") or "unknown")
        by_track[tr] = by_track.get(tr, 0) + 1
        by_lang[lg] = by_lang.get(lg, 0) + 1
        if tr == "track_a_aliasing":
            track_a_by_lang[lg] = track_a_by_lang.get(lg, 0) + 1
        elif tr == "track_b_browser_dom":
            track_b_families.add(r["family"])
        elif tr == "track_c_code_search":
            track_c_by_lang[lg] = track_c_by_lang.get(lg, 0) + 1
            if meta.get("ossRepo"):
                track_c_repos.add(str(meta["ossRepo"]))
            fc = int(meta.get("fileCount") or len((r.get("task") or {}).get("files") or {}))
            track_c_file_counts.append(fc)

        pid = r.get("pair_id")
        if pid:
            pair_groups.setdefault(str(pid), []).append(r["id"])
            pair_groups_by_track.setdefault(tr, set()).add(str(pid))

        init_toks.append(int(meta["initialPromptTokens"]))
        tot_toks.append(int(meta["totalContextTokens"]))
        turn_toks.append(int(meta["maxTurnTokens"]))

    complete_pairs_by_track = {
        tr: sum(1 for pid in pids if len(pair_groups.get(pid, [])) >= 2)
        for tr, pids in pair_groups_by_track.items()
    }
    complete_pairs_total = sum(1 for g in pair_groups.values() if len(g) >= 2)

    forbidden, wave4_repos, eval_id_count = load_forbidden_5axis()
    leak = run_5axis_zero_leakage(final_rows, forbidden, wave4_repos, eval_id_count)

    # Write final merged tasks.jsonl
    args.work_dir.mkdir(parents=True, exist_ok=True)
    out_tasks = args.work_dir / "tasks.jsonl"
    with out_tasks.open("w", encoding="utf-8") as fh:
        for r in final_rows:
            fh.write(_json_compact(r) + "\n")

    dataset_sha = _sha256(out_tasks.read_text(encoding="utf-8"))

    target_checks = {
        "totalTasksGe180": len(final_rows) >= 180,
        "trackAGe60": by_track.get("track_a_aliasing", 0) >= 60,
        "trackAJsTsGe30": (track_a_by_lang.get("js", 0) + track_a_by_lang.get("ts", 0)) >= 30,
        "trackAPyGe30": track_a_by_lang.get("py", 0) >= 30,
        "trackACausalPairsGe20": complete_pairs_by_track.get("track_a_aliasing", 0) >= 20,
        "trackBGe60": by_track.get("track_b_browser_dom", 0) >= 60,
        "trackBFamiliesGe15": len(track_b_families) >= 15,
        "trackBCausalPairsGe24": complete_pairs_by_track.get("track_b_browser_dom", 0) >= 24,
        "trackCGe60": by_track.get("track_c_code_search", 0) >= 60,
        "trackCJsTsGe30": (track_c_by_lang.get("js", 0) + track_c_by_lang.get("ts", 0)) >= 30,
        "trackCPyGe30": track_c_by_lang.get("py", 0) >= 30,
        "trackCReposGe15": len(track_c_repos) >= 15,
        "trackCAllGt120Files": bool(track_c_file_counts) and min(track_c_file_counts) > 120,
        "trackCCausalPairsGe20": complete_pairs_by_track.get("track_c_code_search", 0) >= 20,
        "bridgeReplay2xAllPassed": replay_res["javascript"]["allIdentical"] and replay_res["python"]["allIdentical"],
        "zeroLeakage5AxisPassed": leak["passed"],
        "tokenBudgetsAllPassed": (
            max(init_toks, default=0) <= MAX_INIT_PROMPT_TOKENS
            and max(tot_toks, default=0) <= MAX_CONTEXT_TOKENS
            and max(turn_toks, default=0) <= MAX_TURN_TOKENS
        ),
    }

    audit = {
        "schema": "wave6-targeted-bottlenecks-audit/1",
        "generatedAt": datetime.now(timezone.utc).isoformat(),
        "datasetPath": str(out_tasks),
        "datasetSha256": dataset_sha,
        "totalTasks": len(final_rows),
        "skippedCount": len(skipped_rows),
        "skippedSamples": skipped_rows[:20],
        "preexportedSchemaAllPassed": all(_is_preexported_row(r) for r in final_rows),
        "byTrack": by_track,
        "byLanguage": by_lang,
        "trackABreakdown": {
            "total": by_track.get("track_a_aliasing", 0),
            "byLanguage": track_a_by_lang,
            "causalPairs": complete_pairs_by_track.get("track_a_aliasing", 0),
        },
        "trackBBreakdown": {
            "total": by_track.get("track_b_browser_dom", 0),
            "uniqueSpaFamilies": len(track_b_families),
            "causalPairs": complete_pairs_by_track.get("track_b_browser_dom", 0),
            "totalContextTokens": _dist([
                int(r["metadata"]["totalContextTokens"])
                for r in final_rows
                if r["metadata"].get("track") == "track_b_browser_dom"
            ]),
        },
        "trackCBreakdown": {
            "total": by_track.get("track_c_code_search", 0),
            "byLanguage": track_c_by_lang,
            "uniqueRepos": len(track_c_repos),
            "repos": sorted(track_c_repos),
            "causalPairs": complete_pairs_by_track.get("track_c_code_search", 0),
            "fileCountDistribution": _dist(track_c_file_counts),
        },
        "causalPairGroupsTotal": complete_pairs_total,
        "causalPairsByTrack": complete_pairs_by_track,
        "tokenDistributionCl100k": {
            "initialPromptTokens": {**_dist(init_toks), "budgetLimit": MAX_INIT_PROMPT_TOKENS, "allWithinBudget": max(init_toks, default=0) <= MAX_INIT_PROMPT_TOKENS},
            "totalContextTokens": {**_dist(tot_toks), "budgetLimit": MAX_CONTEXT_TOKENS, "allWithinBudget": max(tot_toks, default=0) <= MAX_CONTEXT_TOKENS},
            "maxTurnTokens": {**_dist(turn_toks), "budgetLimit": MAX_TURN_TOKENS, "allWithinBudget": max(turn_toks, default=0) <= MAX_TURN_TOKENS},
        },
        "bridgeReplay2x": {
            "javascript": replay_res["javascript"],
            "python": replay_res["python"],
        },
        "zeroLeakageAudit": leak,
        "targetChecks": target_checks,
    }

    out_audit = args.work_dir / "audit.json"
    out_audit.write_text(json.dumps(audit, indent=2) + "\n", encoding="utf-8")

    if not args.no_copy_main and MAIN_OUT_DIR.resolve() != args.work_dir.resolve():
        MAIN_OUT_DIR.mkdir(parents=True, exist_ok=True)
        shutil.copy2(out_tasks, MAIN_OUT_DIR / "tasks.jsonl")
        shutil.copy2(out_audit, MAIN_OUT_DIR / "audit.json")

    print(json.dumps({
        "totalTasks": audit["totalTasks"],
        "byTrack": audit["byTrack"],
        "byLanguage": audit["byLanguage"],
        "causalPairsByTrack": audit["causalPairsByTrack"],
        "tokenDistributionCl100k": audit["tokenDistributionCl100k"],
        "zeroLeakagePassed": leak["passed"],
        "targetChecks": target_checks,
    }, indent=2), flush=True)

    if not leak["passed"]:
        raise SystemExit("Zero-leakage audit FAILED!")
    if not args.skip_targets_check and not all(target_checks.values()):
        failed = [k for k, v in target_checks.items() if not v]
        raise SystemExit(f"Target checks FAILED: {failed}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
