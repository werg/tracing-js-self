#!/usr/bin/env python3
"""Wave 12A Unified Merger & 5-Axis Zero-Leakage Auditor.

Merges Track A (Hard Linear-Memory & compact-ir WebAssembly) and Track B
(Real-World GitHub OSS Multi-File Java, Rust, C & C++) into:
  runs/wave12a-oss-polyglot-wasm/{tasks.jsonl,audit.json}
and mirrors both artifacts to:
  /home/werg/tracing-js-self/runs/wave12a-oss-polyglot-wasm/{tasks.jsonl,audit.json}

Enforces:
  1. Exact cl100k_base token budgets on 100% of rows (Track A + Track B):
       initialPromptTokens <= 40,000
       totalContextTokens  <= 64,000
       maxTurnTokens       <= 18,000
  2. 5-Axis Zero-Leakage Audit (task_id, family, sourceHash, split_component,
     normalized_source_sha256, plus origin_repo/pair_id) against ALL THREE
     held-out references:
       - /home/werg/tracing-js-self/runs/realexecbench-v1/{benchmark.jsonl,manifest.json}
       - /home/werg/tracing-js-self/runs/polyglot-bench-v1/benchmark.jsonl
       - /home/werg/tracing-js-self/runs/messy-v6-stage8/eval-manifest-260.json
  3. Zero duplicate task_id / sourceHash vs existing Stage 12 & Wave 11A corpora:
       - /home/werg/tracing-js-self/runs/messy-v10-stage12/stage12-polyglot-merged.jsonl
       - /home/werg/tracing-js-self/runs/wave11-cpp-shell/tasks.jsonl
  4. All Wave 12A quotas (>= 220 total tasks, >= 80 causal pairs, >= 85 WASM across
     >= 20 families & >= 32 pairs & >= 55% compact-ir, >= 135 OSS polyglot with
     >= 35 Java, >= 35 Rust, >= 35 C, >= 30 C++ across >= 25 real OSS repos & >= 48 pairs).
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

import tiktoken  # type: ignore[import-not-found]

_REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_WORK_DIR = _REPO_ROOT / "runs/wave12a-oss-polyglot-wasm"
DEFAULT_COPY_DIR = Path("/home/werg/tracing-js-self/runs/wave12a-oss-polyglot-wasm")

REF_REB_BENCHMARK = Path("/home/werg/tracing-js-self/runs/realexecbench-v1/benchmark.jsonl")
REF_REB_MANIFEST = Path("/home/werg/tracing-js-self/runs/realexecbench-v1/manifest.json")
REF_POLYGLOT_BENCHMARK = Path("/home/werg/tracing-js-self/runs/polyglot-bench-v1/benchmark.jsonl")
REF_EVAL_MANIFEST = Path("/home/werg/tracing-js-self/runs/messy-v6-stage8/eval-manifest-260.json")
REF_STAGE12_MERGED = Path("/home/werg/tracing-js-self/runs/messy-v10-stage12/stage12-polyglot-merged.jsonl")
REF_WAVE11_TASKS = Path("/home/werg/tracing-js-self/runs/wave11-cpp-shell/tasks.jsonl")

MAX_INITIAL_PROMPT_TOKENS = 40_000
MAX_TOTAL_CONTEXT_TOKENS = 64_000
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
                for k in ("repo", "origin", "originRepo"):
                    if m.get(k):
                        repos.add(str(m[k]).lower())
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


def _collect_existing_corpus_keys(paths: list[Path]) -> tuple[set[str], set[str], dict[str, int]]:
    ids: set[str] = set()
    hashes: set[str] = set()
    counts: dict[str, int] = {}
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
                # Fast JSON extraction
                r = json.loads(line)
                if r.get("id"):
                    ids.add(str(r["id"]))
                if r.get("sourceHash"):
                    hashes.add(str(r["sourceHash"]))
        counts[str(p)] = n
    return ids, hashes, counts


def merge_and_audit(work_dir: Path, copy_dir: Path | None) -> dict[str, Any]:
    track_a_path = work_dir / "track_a_wasm.jsonl"
    track_b_path = work_dir / "track_b_oss_polyglot.jsonl"
    if not track_a_path.exists():
        raise FileNotFoundError(f"Missing Track A dataset: {track_a_path}")
    if not track_b_path.exists():
        raise FileNotFoundError(f"Missing Track B dataset: {track_b_path}")

    rows_a = _load_jsonl(track_a_path)
    rows_b = _load_jsonl(track_b_path)
    rows = rows_a + rows_b

    # Measure exact cl100k_base tokens on 100% of merged rows
    seen_ids: set[str] = set()
    dup_ids_internal: list[str] = []
    for r in rows:
        if r["id"] in seen_ids:
            dup_ids_internal.append(r["id"])
        seen_ids.add(r["id"])
        toks = _measure_tokens(r["messages"])
        r.setdefault("metadata", {}).update(toks)
        if not r.get("split_component"):
            r["split_component"] = _sha256(f"wave12a:{r['family']}")

    # 5-Axis Zero-Leakage Audit against ALL THREE held-out references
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
        repo = str(m.get("repo") or m.get("origin") or "").lower()
        if (pid and pid in heldout["pair_id"]) or (repo and repo in heldout["repo"]):
            overlaps_heldout["pair_or_repo"].append(r["id"])

    # Dedup check vs Stage 12 merged corpus & Wave 11A corpus
    existing_ids, existing_hashes, existing_counts = _collect_existing_corpus_keys([
        REF_STAGE12_MERGED,
        REF_WAVE11_TASKS,
    ])
    dup_vs_existing = {
        "task_id": [r["id"] for r in rows if r["id"] in existing_ids],
        "sourceHash": [r["id"] for r in rows if r["sourceHash"] in existing_hashes],
    }

    # Breakdown metrics
    by_lang = dict(sorted(Counter(r["task"]["language"] for r in rows).items()))
    by_track = dict(sorted(Counter((r.get("metadata") or {}).get("track", "unknown") for r in rows).items()))
    wasm_rows = [r for r in rows if r["task"]["language"] == "wasm"]
    oss_rows = [r for r in rows if r["task"]["language"] != "wasm"]

    wasm_formats = dict(sorted(Counter(r["task"].get("format") for r in wasm_rows).items()))
    wasm_compact_ratio = round(wasm_formats.get("compact-ir", 0) / max(1, len(wasm_rows)), 4)
    wasm_families = sorted({r["family"] for r in wasm_rows})
    wasm_memdiff_tasks = sum(1 for r in wasm_rows if (r.get("metadata") or {}).get("memoryDiffBytes", 0) > 0)

    oss_repos = sorted({str((r.get("metadata") or {}).get("repo", "")) for r in oss_rows if (r.get("metadata") or {}).get("repo")})
    oss_repos_by_lang = {
        lang: sorted({str((r.get("metadata") or {}).get("repo", "")) for r in oss_rows if r["task"]["language"] == lang})
        for lang in ("c", "cpp", "java", "rust")
    }

    # Count complete causal pairs across both tracks
    pair_groups: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        pid = r.get("pair_id") or (r.get("metadata") or {}).get("pairId")
        if pid:
            pair_groups.setdefault(str(pid), []).append(r)
    complete_pairs_total = sum(1 for v in pair_groups.values() if len(v) == 2)
    complete_pairs_wasm = sum(1 for v in pair_groups.values() if len(v) == 2 and v[0]["task"]["language"] == "wasm")
    complete_pairs_oss = sum(1 for v in pair_groups.values() if len(v) == 2 and v[0]["task"]["language"] != "wasm")
    pairs_by_lang = dict(sorted(Counter(
        v[0]["task"]["language"] for v in pair_groups.values() if len(v) == 2
    ).items()))

    # Token budget verification
    init_toks = [r["metadata"]["initialPromptTokens"] for r in rows]
    ctx_toks = [r["metadata"]["totalContextTokens"] for r in rows]
    turn_toks = [r["metadata"]["maxTurnTokens"] for r in rows]
    within_budgets = (
        all(x <= MAX_INITIAL_PROMPT_TOKENS for x in init_toks)
        and all(x <= MAX_TOTAL_CONTEXT_TOKENS for x in ctx_toks)
        and all(x <= MAX_TURN_TOKENS for x in turn_toks)
    )

    # Verification flags
    wasm_v8_ok = all(bool((r.get("metadata") or {}).get("v8Verified2x")) for r in wasm_rows)
    oss_native_ok = all(
        bool((r.get("metadata") or {}).get("native2xVerified"))
        and bool((r.get("metadata") or {}).get("traceParityVerified"))
        for r in oss_rows
    )
    bridge_2x_ok = all(bool((r.get("metadata") or {}).get("liveBridge2xVerified")) for r in rows)
    preexported_ok = all(
        isinstance(r.get("messages"), list)
        and bool(r["messages"])
        and isinstance(r.get("sourceHash"), str)
        and bool(r["sourceHash"])
        and isinstance(r.get("task"), dict)
        for r in rows
    )

    zero_leakage_ok = all(len(v) == 0 for v in overlaps_heldout.values())
    zero_dup_existing_ok = len(dup_ids_internal) == 0 and len(dup_vs_existing["task_id"]) == 0 and len(dup_vs_existing["sourceHash"]) == 0

    quotas_ok = (
        len(rows) >= 220
        and complete_pairs_total >= 80
        and len(wasm_rows) >= 85
        and len(wasm_families) >= 20
        and complete_pairs_wasm >= 32
        and wasm_compact_ratio >= 0.55
        and len(oss_rows) >= 135
        and by_lang.get("java", 0) >= 35
        and by_lang.get("rust", 0) >= 35
        and by_lang.get("c", 0) >= 35
        and by_lang.get("cpp", 0) >= 30
        and len(oss_repos) >= 25
        and complete_pairs_oss >= 48
    )

    all_passed = (
        quotas_ok
        and within_budgets
        and wasm_v8_ok
        and oss_native_ok
        and bridge_2x_ok
        and preexported_ok
        and zero_leakage_ok
        and zero_dup_existing_ok
    )

    # Write merged JSONL + audit JSON
    work_dir.mkdir(parents=True, exist_ok=True)
    tasks_path = work_dir / "tasks.jsonl"
    audit_path = work_dir / "audit.json"
    with tasks_path.open("w", encoding="utf-8") as fh:
        for r in rows:
            fh.write(_json_compact(r) + "\n")

    audit = {
        "schema": "wave12a-oss-polyglot-wasm-audit/1",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "passed": all_passed,
        "totals": {
            "tasks": len(rows),
            "by_language": by_lang,
            "by_track": by_track,
            "distinct_families": len({r["family"] for r in rows}),
            "unique_source_hashes": len({r["sourceHash"] for r in rows}),
            "causal_pairs_total": complete_pairs_total,
            "causal_pairs_by_language": pairs_by_lang,
        },
        "track_a_wasm": {
            "tasks": len(wasm_rows),
            "distinct_families": len(wasm_families),
            "by_format": wasm_formats,
            "compact_ir_ratio": wasm_compact_ratio,
            "tasks_with_memory_diffs": wasm_memdiff_tasks,
            "causal_pairs": complete_pairs_wasm,
            "families": wasm_families,
        },
        "track_b_oss_polyglot": {
            "tasks": len(oss_rows),
            "by_language": {k: by_lang.get(k, 0) for k in ("c", "cpp", "java", "rust")},
            "distinct_oss_repos": len(oss_repos),
            "oss_repos_by_language": {k: len(v) for k, v in oss_repos_by_lang.items()},
            "oss_repo_list": oss_repos,
            "causal_pairs": complete_pairs_oss,
        },
        "token_budgets_cl100k": {
            "passed": within_budgets,
            "limits": {
                "initialPromptTokens": MAX_INITIAL_PROMPT_TOKENS,
                "totalContextTokens": MAX_TOTAL_CONTEXT_TOKENS,
                "maxTurnTokens": MAX_TURN_TOKENS,
            },
            "initialPromptTokens": _stats(init_toks),
            "totalContextTokens": _stats(ctx_toks),
            "maxTurnTokens": _stats(turn_toks),
        },
        "verification": {
            "preexported_schema_all_passed": preexported_ok,
            "wasm_v8_2x_all_passed": wasm_v8_ok,
            "oss_native_2x_and_tracer_parity_all_passed": oss_native_ok,
            "live_bridge_2x_all_passed": bridge_2x_ok,
        },
        "zero_leakage_5axis_audit": {
            "passed": zero_leakage_ok,
            "checked_references": [
                str(REF_REB_BENCHMARK),
                str(REF_REB_MANIFEST),
                str(REF_POLYGLOT_BENCHMARK),
                str(REF_EVAL_MANIFEST),
            ],
            "reference_counts": {k: len(v) for k, v in heldout.items()},
            "overlap_counts": {k: len(v) for k, v in overlaps_heldout.items()},
            "sample_overlaps": {k: v[:5] for k, v in overlaps_heldout.items() if v},
        },
        "corpus_dedup_audit": {
            "passed": zero_dup_existing_ok,
            "checked_corpora": existing_counts,
            "internal_duplicate_ids": len(dup_ids_internal),
            "duplicate_task_id_vs_existing": len(dup_vs_existing["task_id"]),
            "duplicate_sourceHash_vs_existing": len(dup_vs_existing["sourceHash"]),
            "sample_duplicates": {k: v[:5] for k, v in dup_vs_existing.items() if v},
        },
        "quotas_passed": quotas_ok,
        "tasks_path": str(tasks_path),
    }
    audit_path.write_text(json.dumps(audit, indent=2) + "\n", encoding="utf-8")

    if copy_dir is not None and copy_dir.resolve() != work_dir.resolve():
        copy_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(tasks_path, copy_dir / "tasks.jsonl")
        shutil.copy2(audit_path, copy_dir / "audit.json")

    print(json.dumps(audit, indent=2))
    if not all_passed:
        raise RuntimeError("Wave 12A unified audit FAILED! Inspect audit.json for details.")
    return audit


def main() -> int:
    parser = argparse.ArgumentParser(description="Merge & audit Wave 12A Track A + Track B")
    parser.add_argument("--work-dir", type=Path, default=DEFAULT_WORK_DIR)
    parser.add_argument("--copy-to", type=Path, default=DEFAULT_COPY_DIR)
    args = parser.parse_args()
    merge_and_audit(args.work_dir, args.copy_to)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
