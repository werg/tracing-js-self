#!/usr/bin/env python3
"""Wave 12C Unified Merger & 5-Axis Zero-Leakage Auditor.

Merges:
  - Track A: Native Perl (`perl` + Built-In `DB::DB` Semantic Tracer)
  - Track B (JS/TS): Hard Real-World OSS `hairy-semantics` & Multi-File JS/TS Counterfactuals
  - Track B (Python): Hard Real-World OSS `hairy-semantics` & Multi-File Python Counterfactuals
into:
  runs/wave12c-perl-hairy-oss/{tasks.jsonl,audit.json}
and mirrors both artifacts to:
  /home/werg/tracing-js-self/runs/wave12c-perl-hairy-oss/{tasks.jsonl,audit.json}

Enforces:
  1. Exact cl100k_base token budgets on 100% of rows:
       initialPromptTokens <= 40,000
       totalContextTokens  <= 62,000
       maxTurnTokens       <= 18,000
  2. 5-Axis Zero-Leakage Audit (task_id, family, sourceHash, split_component,
     normalized_source_sha256, plus pair_id & repo) against ALL held-out references:
       - /home/werg/tracing-js-self/runs/realexecbench-v1/{benchmark.jsonl,manifest.json}
       - /home/werg/tracing-js-self/runs/polyglot-bench-v1/benchmark.jsonl
       - /home/werg/tracing-js-self/runs/messy-v6-stage8/eval-manifest-260.json
  3. Zero duplicate task_id / sourceHash vs existing active corpora:
       - /home/werg/tracing-js-self/runs/messy-v10-stage12/stage12-polyglot-merged.jsonl
       - /home/werg/tracing-js-self/runs/wave11-cpp-shell/tasks.jsonl
       - /home/werg/tracing-js-self/runs/wave12a-oss-polyglot-wasm/tasks.jsonl
       - /home/werg/tracing-js-self/runs/wave12b-oss-handover-sql/tasks.jsonl
  4. All Wave 12C quotas:
       - >= 200 total verified tasks
       - Track A Perl: >= 95 tasks, >= 18 families, >= 38 causal pairs
       - Track B OSS: >= 105 tasks (>= 55 JS/TS, >= 50 Python), >= 20 real OSS repos, >= 42 causal pairs
"""

from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import shutil
import statistics
import sys
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[1]
_VENV_SITE = Path("/home/werg/tracing-js-self/.venv-tinker/lib")
if _VENV_SITE.exists():
    for _sp in sorted(_VENV_SITE.glob("python*/site-packages")):
        if str(_sp) not in sys.path:
            sys.path.append(str(_sp))

import tiktoken  # type: ignore[import-not-found]  # noqa: E402

DEFAULT_WORK_DIR = _REPO_ROOT / "runs/wave12c-perl-hairy-oss"
DEFAULT_COPY_DIR = Path("/home/werg/tracing-js-self/runs/wave12c-perl-hairy-oss")

REF_REB_BENCHMARK = Path("/home/werg/tracing-js-self/runs/realexecbench-v1/benchmark.jsonl")
REF_REB_MANIFEST = Path("/home/werg/tracing-js-self/runs/realexecbench-v1/manifest.json")
REF_POLYGLOT_BENCHMARK = Path("/home/werg/tracing-js-self/runs/polyglot-bench-v1/benchmark.jsonl")
REF_EVAL_MANIFEST = Path("/home/werg/tracing-js-self/runs/messy-v6-stage8/eval-manifest-260.json")

REF_STAGE12_MERGED = Path("/home/werg/tracing-js-self/runs/messy-v10-stage12/stage12-polyglot-merged.jsonl")
REF_WAVE11_TASKS = Path("/home/werg/tracing-js-self/runs/wave11-cpp-shell/tasks.jsonl")
REF_WAVE12A_TASKS = Path("/home/werg/tracing-js-self/runs/wave12a-oss-polyglot-wasm/tasks.jsonl")
REF_WAVE12B_TASKS = Path("/home/werg/tracing-js-self/runs/wave12b-oss-handover-sql/tasks.jsonl")

MAX_INITIAL_PROMPT_TOKENS = 40_000
MAX_TOTAL_CONTEXT_TOKENS = 62_000
MAX_TURN_TOKENS = 18_000

_ENC = tiktoken.get_encoding("cl100k_base")


def _json_compact(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _normalize_source_text(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def _row_normalized_source_hashes(row: dict[str, Any]) -> set[str]:
    hashes: set[str] = set()
    task = row.get("task") or {}
    if isinstance(task.get("source"), str) and task["source"].strip():
        hashes.add(_sha256(_normalize_source_text(task["source"])))
    if isinstance(task.get("files"), dict) and task["files"]:
        entry = task.get("entryFile")
        if isinstance(entry, str) and isinstance(task["files"].get(entry), str):
            hashes.add(_sha256(_normalize_source_text(task["files"][entry])))
        joined = "\n".join(
            f"FILE:{k}\n{_normalize_source_text(str(v))}"
            for k, v in sorted(task["files"].items())
        )
        hashes.add(_sha256(joined))
    return hashes


def _msg_tokens(msg: dict[str, Any]) -> int:
    parts: list[str] = [str(msg.get("role", ""))]
    content = msg.get("content")
    if isinstance(content, str):
        parts.append(content)
    elif isinstance(content, list):
        for p in content:
            if isinstance(p, dict):
                parts.append(str(p.get("thinking") or p.get("text") or ""))
    if msg.get("tool_calls"):
        parts.append(_json_compact(msg["tool_calls"]))
    return len(_ENC.encode("\n".join(parts), disallowed_special=()))


def _measure_tokens(messages: list[dict[str, Any]]) -> dict[str, int]:
    init_end = 0
    for i, m in enumerate(messages):
        if m.get("role") == "user":
            init_end = i + 1
            break
    init_t = sum(_msg_tokens(m) for m in messages[:init_end])
    turn_t = [_msg_tokens(m) for m in messages[init_end:]]
    return {
        "initialPromptTokens": init_t,
        "totalContextTokens": init_t + sum(turn_t),
        "maxTurnTokens": max(turn_t) if turn_t else 0,
    }


def _stats(vals: list[int]) -> dict[str, Any]:
    if not vals:
        return {"count": 0, "min": 0, "p50": 0, "p95": 0, "max": 0, "mean": 0.0}
    s = sorted(vals)
    n = len(s)
    return {
        "count": n,
        "min": s[0],
        "p50": s[n // 2],
        "p95": s[min(n - 1, int(round(0.95 * (n - 1))))],
        "max": s[-1],
        "mean": round(statistics.fmean(s), 2),
    }


def _load_jsonl(path: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as fh:
        for line in fh:
            if line.strip():
                rows.append(json.loads(line))
    return rows


def _collect_heldout_sets(
    reb_bm: Path,
    reb_man: Path,
    peb_bm: Path,
    eval_man: Path,
) -> dict[str, set[str]]:
    ids: set[str] = set()
    families: set[str] = set()
    source_hashes: set[str] = set()
    split_components: set[str] = set()
    norm_source_hashes: set[str] = set()
    pair_ids: set[str] = set()
    repos: set[str] = set()

    for bm_path in (reb_bm, peb_bm):
        if not bm_path.exists():
            continue
        with bm_path.open("r", encoding="utf-8") as fh:
            for line in fh:
                if not line.strip():
                    continue
                r = json.loads(line)
                if r.get("id"):
                    ids.add(str(r["id"]))
                if r.get("family"):
                    families.add(str(r["family"]))
                if r.get("sourceHash"):
                    source_hashes.add(str(r["sourceHash"]))
                if r.get("split_component"):
                    split_components.add(str(r["split_component"]))
                if r.get("pair_id"):
                    pair_ids.add(str(r["pair_id"]))
                m = r.get("metadata") or {}
                if m.get("pairId"):
                    pair_ids.add(str(m["pairId"]))
                for k in ("repo", "origin", "originRepo", "sourceRepo", "repoSlug", "upstreamRepo"):
                    if m.get(k):
                        s = str(m[k]).lower().replace("__", "/")
                        repos.add(s)
                norm_source_hashes.update(_row_normalized_source_hashes(r))

    if reb_man.exists():
        mf = json.loads(reb_man.read_text(encoding="utf-8"))
        for track in (mf.get("tracks") or {}).values():
            for pid in track.get("pair_ids") or []:
                pair_ids.add(str(pid))

    if eval_man.exists():
        em = json.loads(eval_man.read_text(encoding="utf-8"))
        for split_ids in (em.get("splits") or {}).values():
            if isinstance(split_ids, list):
                ids.update(str(x) for x in split_ids)

    return {
        "task_id": ids,
        "family": families,
        "sourceHash": source_hashes,
        "split_component": split_components,
        "normalized_source_sha256": norm_source_hashes,
        "pair_id": pair_ids,
        "repo": repos,
    }


def _collect_existing_corpus_keys(paths: list[Path]) -> tuple[set[str], set[str], set[str], dict[str, int]]:
    ids: set[str] = set()
    hashes: set[str] = set()
    repos: set[str] = set()
    counts: dict[str, int] = {}
    id_re = re.compile(r'"id":"([^"]+)"')
    sh_re = re.compile(r'"sourceHash":"([^"]+)"')
    repo_re = re.compile(r'"(?:repo|origin|originRepo|sourceRepo|repoSlug|upstreamRepo)":"([^"]+)"')
    for p in paths:
        if not p.exists():
            counts[str(p)] = 0
            continue
        n = 0
        with p.open("r", encoding="utf-8") as fh:
            for line in fh:
                if not line.strip():
                    continue
                n += 1
                m_id = id_re.search(line)
                if m_id:
                    ids.add(m_id.group(1))
                m_sh = sh_re.search(line)
                if m_sh:
                    hashes.add(m_sh.group(1))
                for m_r in repo_re.finditer(line):
                    repos.add(m_r.group(1).lower().replace("__", "/"))
        counts[str(p)] = n
    return ids, hashes, repos, counts


def merge_and_audit(work_dir: Path, copy_dir: Path | None) -> dict[str, Any]:
    track_a_path = work_dir / "track_a_perl.jsonl"
    track_b_js_path = work_dir / "track_b_oss_js.jsonl"
    track_b_py_path = work_dir / "track_b_oss_py.jsonl"
    for p in (track_a_path, track_b_js_path, track_b_py_path):
        if not p.exists():
            raise FileNotFoundError(f"Missing track dataset: {p}")

    rows_a = _load_jsonl(track_a_path)
    rows_b_js = _load_jsonl(track_b_js_path)
    rows_b_py = _load_jsonl(track_b_py_path)
    rows = rows_a + rows_b_js + rows_b_py

    seen_ids: set[str] = set()
    dup_ids_internal: list[str] = []
    for r in rows:
        if r["id"] in seen_ids:
            dup_ids_internal.append(r["id"])
        seen_ids.add(r["id"])
        toks = _measure_tokens(r["messages"])
        r.setdefault("metadata", {}).update(toks)
        if not r.get("split_component"):
            r["split_component"] = _sha256(f"wave12c:{r['family']}")
        # Exact cl100k_base repoTokens for multifile rows
        t_files = (r.get("task") or {}).get("files")
        if isinstance(t_files, dict) and t_files and "repoTokens" not in r["metadata"]:
            r["metadata"]["repoTokens"] = sum(
                len(_ENC.encode(str(v), disallowed_special=())) for v in t_files.values()
            )

    # 5-Axis Zero-Leakage Audit against ALL held-out benchmarks & eval manifest
    heldout = _collect_heldout_sets(REF_REB_BENCHMARK, REF_REB_MANIFEST, REF_POLYGLOT_BENCHMARK, REF_EVAL_MANIFEST)
    overlaps_heldout: dict[str, list[str]] = {
        "task_id": [],
        "family": [],
        "sourceHash": [],
        "split_component": [],
        "normalized_source_sha256": [],
        "pair_or_repo": [],
    }
    for r in rows:
        if r["id"] in heldout["task_id"]:
            overlaps_heldout["task_id"].append(r["id"])
        if r["family"] in heldout["family"]:
            overlaps_heldout["family"].append(r["family"])
        if r["sourceHash"] in heldout["sourceHash"]:
            overlaps_heldout["sourceHash"].append(r["sourceHash"])
        if r["split_component"] in heldout["split_component"]:
            overlaps_heldout["split_component"].append(r["split_component"])
        if _row_normalized_source_hashes(r) & heldout["normalized_source_sha256"]:
            overlaps_heldout["normalized_source_sha256"].append(r["id"])
        m = r.get("metadata") or {}
        pid = str(r.get("pair_id") or m.get("pairId") or "")
        repo = str(m.get("repo") or "").lower().replace("__", "/")
        if (pid and pid in heldout["pair_id"]) or (repo and repo in heldout["repo"]):
            overlaps_heldout["pair_or_repo"].append(r["id"])

    # Dedup check vs Stage 12, Wave 11A, Wave 12A, Wave 12B
    existing_ids, existing_hashes, existing_repos, existing_counts = _collect_existing_corpus_keys([
        REF_STAGE12_MERGED,
        REF_WAVE11_TASKS,
        REF_WAVE12A_TASKS,
        REF_WAVE12B_TASKS,
    ])
    dup_vs_existing = {
        "task_id": [r["id"] for r in rows if r["id"] in existing_ids],
        "sourceHash": [r["id"] for r in rows if r["sourceHash"] in existing_hashes],
        "repo": sorted({
            str((r.get("metadata") or {}).get("repo", "")).lower().replace("__", "/")
            for r in rows
            if (r.get("metadata") or {}).get("repo")
            and str((r.get("metadata") or {}).get("repo", "")).lower().replace("__", "/") in existing_repos
        }),
    }

    # Breakdown metrics
    by_lang = dict(sorted(Counter(r["task"]["language"] for r in rows).items()))
    by_track = dict(sorted(Counter((r.get("metadata") or {}).get("track", "unknown") for r in rows).items()))

    perl_rows = [r for r in rows if r["task"]["language"] == "perl"]
    js_ts_rows = [r for r in rows if r["task"]["language"] in ("js", "ts")]
    py_rows = [r for r in rows if r["task"]["language"] == "py"]
    oss_rows = js_ts_rows + py_rows

    perl_families = sorted({r["family"] for r in perl_rows})
    oss_repos = sorted({str((r.get("metadata") or {}).get("repo", "")) for r in oss_rows if (r.get("metadata") or {}).get("repo")})
    oss_repos_js = sorted({str((r.get("metadata") or {}).get("repo", "")) for r in js_ts_rows if (r.get("metadata") or {}).get("repo")})
    oss_repos_py = sorted({str((r.get("metadata") or {}).get("repo", "")) for r in py_rows if (r.get("metadata") or {}).get("repo")})

    # Causal pairs verification
    pair_groups: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        pid = r.get("pair_id") or (r.get("metadata") or {}).get("pairId")
        if pid:
            pair_groups.setdefault(str(pid), []).append(r)

    complete_pairs_total = 0
    complete_pairs_perl = 0
    complete_pairs_oss = 0
    complete_pairs_js = 0
    complete_pairs_py = 0
    non_diverging_pairs: list[str] = []

    for pid, grp in sorted(pair_groups.items()):
        if len(grp) != 2:
            continue
        a, b = grp
        ta, tb = a["task"], b["task"]
        if ta.get("executionKind") == "cli":
            div = ta.get("expectedCli") != tb.get("expectedCli") or ta.get("expectedFinalWorld") != tb.get("expectedFinalWorld")
        else:
            div = ta.get("expectedOutcome") != tb.get("expectedOutcome") or ta.get("expectedFinalWorld") != tb.get("expectedFinalWorld")
        if not div:
            non_diverging_pairs.append(pid)
        complete_pairs_total += 1
        lang = ta["language"]
        if lang == "perl":
            complete_pairs_perl += 1
        else:
            complete_pairs_oss += 1
            if lang in ("js", "ts"):
                complete_pairs_js += 1
            else:
                complete_pairs_py += 1

    # Token budgets
    init_toks = [r["metadata"]["initialPromptTokens"] for r in rows]
    ctx_toks = [r["metadata"]["totalContextTokens"] for r in rows]
    turn_toks = [r["metadata"]["maxTurnTokens"] for r in rows]
    oss_repo_toks = [r["metadata"]["repoTokens"] for r in oss_rows if "repoTokens" in r["metadata"]]

    within_budgets = (
        all(x <= MAX_INITIAL_PROMPT_TOKENS for x in init_toks)
        and all(x <= MAX_TOTAL_CONTEXT_TOKENS for x in ctx_toks)
        and all(x <= MAX_TURN_TOKENS for x in turn_toks)
    )

    # Verification flags
    perl_ok = all(
        bool((r.get("metadata") or {}).get("native2xVerified"))
        and bool((r.get("metadata") or {}).get("traceParityVerified"))
        and bool((r.get("metadata") or {}).get("liveBridge2xVerified"))
        for r in perl_rows
    )
    oss_ok = all(
        bool((r.get("metadata") or {}).get("native2xVerified"))
        and bool((r.get("metadata") or {}).get("liveBridge2xVerified"))
        for r in oss_rows
    )
    preexported_ok = all(
        isinstance(r.get("messages"), list)
        and bool(r["messages"])
        and isinstance(r.get("sourceHash"), str)
        and bool(r["sourceHash"])
        and isinstance(r.get("task"), dict)
        for r in rows
    )

    zero_leakage_ok = all(len(v) == 0 for v in overlaps_heldout.values())
    zero_dup_existing_ok = all(len(v) == 0 for v in dup_vs_existing.values())

    quotas = {
        "totalTasks>=200": len(rows) >= 200,
        "trackAPerlTasks>=95": len(perl_rows) >= 95,
        "trackAPerlFamilies>=18": len(perl_families) >= 18,
        "trackAPerlPairs>=38": complete_pairs_perl >= 38,
        "trackBOssTasks>=105": len(oss_rows) >= 105,
        "trackBJsTsTasks>=55": len(js_ts_rows) >= 55,
        "trackBPyTasks>=50": len(py_rows) >= 50,
        "trackBOssRepos>=20": len(oss_repos) >= 20,
        "trackBOssPairs>=42": complete_pairs_oss >= 42,
        "allPairsDiverge": len(non_diverging_pairs) == 0,
        "zeroInternalDupIds": len(dup_ids_internal) == 0,
        "withinTokenBudgets": within_budgets,
        "zeroLeakageHeldout5Axis": zero_leakage_ok,
        "zeroDupVsExistingCorpora": zero_dup_existing_ok,
        "perl2xNativeAndDbTraceParity": perl_ok,
        "oss2xNativeAndLiveBridge": oss_ok,
        "preExportedSchemaValid": preexported_ok,
    }
    all_passed = all(quotas.values())

    audit: dict[str, Any] = {
        "schema": "wave12c-audit/1",
        "wave": "wave12c-perl-hairy-oss",
        "generatedAt": datetime.now(timezone.utc).isoformat(),
        "passed": all_passed,
        "quotas": quotas,
        "counts": {
            "totalTasks": len(rows),
            "byTrack": by_track,
            "byLanguage": by_lang,
            "trackAPerl": {
                "tasks": len(perl_rows),
                "families": len(perl_families),
                "completePairs": complete_pairs_perl,
                "familyList": perl_families,
            },
            "trackBOss": {
                "tasks": len(oss_rows),
                "jsTsTasks": len(js_ts_rows),
                "pyTasks": len(py_rows),
                "totalRepos": len(oss_repos),
                "jsTsRepos": oss_repos_js,
                "pyRepos": oss_repos_py,
                "completePairs": complete_pairs_oss,
                "jsTsPairs": complete_pairs_js,
                "pyPairs": complete_pairs_py,
                "repoTokens": _stats(oss_repo_toks),
            },
            "totalCompleteCausalPairs": complete_pairs_total,
            "nonDivergingPairs": non_diverging_pairs,
        },
        "tokenBudgets": {
            "encoding": "cl100k_base",
            "limits": {
                "initialPromptTokens": MAX_INITIAL_PROMPT_TOKENS,
                "totalContextTokens": MAX_TOTAL_CONTEXT_TOKENS,
                "maxTurnTokens": MAX_TURN_TOKENS,
            },
            "withinBudgets": within_budgets,
            "initialPromptTokens": _stats(init_toks),
            "totalContextTokens": _stats(ctx_toks),
            "maxTurnTokens": _stats(turn_toks),
        },
        "zeroLeakage5Axis": {
            "passed": zero_leakage_ok,
            "referencesChecked": [
                str(REF_REB_BENCHMARK),
                str(REF_REB_MANIFEST),
                str(REF_POLYGLOT_BENCHMARK),
                str(REF_EVAL_MANIFEST),
            ],
            "overlaps": overlaps_heldout,
        },
        "dedupVsExistingCorpora": {
            "passed": zero_dup_existing_ok,
            "corpusRowCounts": existing_counts,
            "duplicates": dup_vs_existing,
        },
    }

    work_dir.mkdir(parents=True, exist_ok=True)
    tasks_out = work_dir / "tasks.jsonl"
    audit_out = work_dir / "audit.json"
    with tasks_out.open("w", encoding="utf-8") as fh:
        for r in rows:
            fh.write(_json_compact(r) + "\n")
    audit_out.write_text(json.dumps(audit, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    if copy_dir is not None and copy_dir.resolve() != work_dir.resolve():
        copy_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(tasks_out, copy_dir / "tasks.jsonl")
        shutil.copy2(audit_out, copy_dir / "audit.json")

    return audit


def main() -> int:
    parser = argparse.ArgumentParser(description="Merge & 5-axis audit Wave 12C dataset.")
    parser.add_argument("--work-dir", type=Path, default=DEFAULT_WORK_DIR)
    parser.add_argument("--copy-dir", type=Path, default=DEFAULT_COPY_DIR)
    parser.add_argument("--no-copy", action="store_true")
    args = parser.parse_args()

    audit = merge_and_audit(args.work_dir, None if args.no_copy else args.copy_dir)
    print(json.dumps({
        "passed": audit["passed"],
        "quotas": audit["quotas"],
        "counts": {
            "totalTasks": audit["counts"]["totalTasks"],
            "byLanguage": audit["counts"]["byLanguage"],
            "perlFamilies": audit["counts"]["trackAPerl"]["families"],
            "perlPairs": audit["counts"]["trackAPerl"]["completePairs"],
            "ossRepos": audit["counts"]["trackBOss"]["totalRepos"],
            "ossPairs": audit["counts"]["trackBOss"]["completePairs"],
            "totalPairs": audit["counts"]["totalCompleteCausalPairs"],
        },
        "tokenBudgets": {
            "withinBudgets": audit["tokenBudgets"]["withinBudgets"],
            "initMax": audit["tokenBudgets"]["initialPromptTokens"]["max"],
            "ctxMax": audit["tokenBudgets"]["totalContextTokens"]["max"],
            "turnMax": audit["tokenBudgets"]["maxTurnTokens"]["max"],
        },
        "zeroLeakage": audit["zeroLeakage5Axis"]["passed"],
        "zeroDupExisting": audit["dedupVsExistingCorpora"]["passed"],
    }, indent=2))
    return 0 if audit["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
