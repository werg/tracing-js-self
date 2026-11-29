#!/usr/bin/env python3
"""Low-memory (<150 MB RAM) streaming 16-language Stage 13 corpus builder & 5-axis 0-leakage auditor.

Streams all input shards line-by-line (never materializes the 1 GB corpus in RAM):
  1. runs/messy-v11-stage13/stage13-11lang-merged.jsonl       (10,191 rows; preserves exact 260 val rows)
  2. runs/wave13a-tcl-awk/wave13a-tcl-awk.jsonl               (244 rows)
  3. runs/wave13b-targeted-bottlenecks/wave13b-targeted-bottlenecks.jsonl (144 rows)
  4. runs/wave13c-wasm-lua-jq/wave13c-wasm-lua-jq.jsonl       (362 rows)
  5. runs/wave14-zig-osswasm/wave14-zig-osswasm.jsonl         (206 rows)
  6. runs/wave15-deep-oss-fullstack/wave15-deep-oss-fullstack.jsonl (192 rows)

Audits strict 5-axis zero-leakage against ALL 3 frozen held-out benchmarks:
  - runs/realexecbench-v1/benchmark.jsonl
  - runs/polyglot-bench-v1/benchmark.jsonl
  - runs/polyglot-bench-v1-ext/benchmark.jsonl

Also checks 0 duplicate task IDs and 0 duplicate taskHashes across the entire ~11,339-row corpus.
Use `--audit-only` to run the full streaming audit without writing the ~1 GB merged output file.
"""

from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sys
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[1]
_TRAINING_DIR = str(_REPO_ROOT / "training")
if _TRAINING_DIR not in sys.path:
    sys.path.insert(0, _TRAINING_DIR)

from tinker_js.metrics import task_eval_bucket  # noqa: E402
from tinker_js.polyglot_bench import (  # noqa: E402
    _extract_row_five_axes,
    collect_five_axis_forbidden,
    normalized_source_hashes,
)

MAIN_RUNS_ROOT = Path("/home/werg/tracing-js-self/runs")


def _resolve_existing(rel_path: str) -> Path:
    local = _REPO_ROOT / "runs" / rel_path
    if local.is_file():
        return local
    return MAIN_RUNS_ROOT / rel_path


def default_input_shards() -> list[tuple[str, Path]]:
    return [
        ("stage13-11lang-base", _resolve_existing("messy-v11-stage13/stage13-11lang-merged.jsonl")),
        ("wave13a-tcl-awk", _resolve_existing("wave13a-tcl-awk/wave13a-tcl-awk.jsonl")),
        ("wave13b-targeted-bottlenecks", _resolve_existing("wave13b-targeted-bottlenecks/wave13b-targeted-bottlenecks.jsonl")),
        ("wave13c-wasm-lua-jq", _resolve_existing("wave13c-wasm-lua-jq/wave13c-wasm-lua-jq.jsonl")),
        ("wave14-zig-osswasm", _resolve_existing("wave14-zig-osswasm/wave14-zig-osswasm.jsonl")),
        ("wave15-deep-oss-fullstack", _resolve_existing("wave15-deep-oss-fullstack/wave15-deep-oss-fullstack.jsonl")),
    ]


def default_frozen_benchmarks() -> list[Path]:
    return [
        _resolve_existing("realexecbench-v1/benchmark.jsonl"),
        _resolve_existing("polyglot-bench-v1/benchmark.jsonl"),
        _resolve_existing("polyglot-bench-v1-ext/benchmark.jsonl"),
    ]


def _json_compact(val: Any) -> str:
    return json.dumps(val, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _detect_language(row: dict[str, Any]) -> str:
    task = row.get("task") if isinstance(row.get("task"), dict) else {}
    meta = row.get("metadata") if isinstance(row.get("metadata"), dict) else {}
    lang = task.get("language") or row.get("language") or meta.get("language")
    if isinstance(lang, str) and lang:
        return lang.lower()
    feats = set(meta.get("features") or []) | set(row.get("features") or [])
    if "typescript" in feats:
        return "ts"
    return "js"


def build_or_audit_stage13_16lang(
    *,
    shards: list[tuple[str, Path]],
    benchmarks: list[Path],
    output_path: Path | None,
    manifest_path: Path | None,
    audit_only: bool = False,
) -> dict[str, Any]:
    missing_shards = [str(p) for _, p in shards if not p.is_file()]
    if missing_shards:
        raise FileNotFoundError(f"Missing required input shard(s): {missing_shards}")
    missing_benches = [str(p) for p in benchmarks if not p.is_file()]
    if missing_benches:
        raise FileNotFoundError(f"Missing required frozen benchmark(s): {missing_benches}")

    # Step 1: Stream-collect 5-axis forbidden fingerprints from ALL 3 frozen benchmarks (tiny RAM)
    forbidden, bench_stats = collect_five_axis_forbidden(benchmarks)
    # Also collect exact multi-file keysets from the frozen benchmarks so scanning 1 GB of
    # multi-file training repos skips regex-stripping files whose filename set cannot match `mf:`.
    bench_mf_keysets: set[frozenset[str]] = set()
    for bp in benchmarks:
        with bp.open("r", encoding="utf-8") as bfh:
            for bline in bfh:
                bs = bline.strip()
                if not bs:
                    continue
                bobj = json.loads(bs)
                btask = bobj.get("task") if isinstance(bobj.get("task"), dict) else bobj
                bfiles = btask.get("files")
                if isinstance(bfiles, dict) and bfiles:
                    bench_mf_keysets.add(frozenset(bfiles.keys()))

    # Step 2: Stream all input shards line-by-line, checking duplicates & 5-axis leakage
    seen_ids: set[str] = set()
    seen_task_hashes: set[str] = set()
    dup_ids: list[str] = []
    dup_task_hashes: list[dict[str, str]] = []
    leak_hits: dict[str, list[dict[str, str]]] = {
        "task_id": [],
        "family": [],
        "sourceHash": [],
        "split_component": [],
        "normalized_source_sha256": [],
    }

    split_counts: Counter[str] = Counter()
    lang_counts: Counter[str] = Counter()
    bucket_counts: Counter[str] = Counter()
    shard_counts: dict[str, int] = {}
    val_ids_preserved: int = 0
    total_rows = 0

    out_fh = None
    tmp_out: Path | None = None
    out_hasher = hashlib.sha256()
    bytes_written = 0

    if not audit_only:
        if output_path is None:
            raise ValueError("output_path is required when audit_only=False")
        output_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_out = output_path.with_name(output_path.name + ".tmp")
        out_fh = tmp_out.open("w", encoding="utf-8")

    try:
        for shard_name, shard_path in shards:
            s_count = 0
            with shard_path.open("r", encoding="utf-8") as fh:
                for line in fh:
                    raw = line.strip()
                    if not raw:
                        continue
                    row = json.loads(raw)
                    s_count += 1
                    total_rows += 1

                    rid = str(row.get("id") or "")
                    if not rid:
                        raise RuntimeError(f"Row without id in {shard_name}")
                    if rid in seen_ids:
                        dup_ids.append(rid)
                    else:
                        seen_ids.add(rid)

                    task = row.get("task") if isinstance(row.get("task"), dict) else {}
                    th = row.get("taskHash")
                    if not isinstance(th, str) or not th:
                        th = _sha256_text(_json_compact(task))
                    if th in seen_task_hashes:
                        if len(dup_task_hashes) < 20:
                            dup_task_hashes.append({"id": rid, "shard": shard_name, "taskHash": th})
                    else:
                        seen_task_hashes.add(th)

                    # 5-axis leakage check vs all 3 frozen benchmarks (mathematically exact, fast streaming)
                    for axis, cands in (
                        ("task_id", (row.get("id"), task.get("id"))),
                        ("family", (row.get("family"), task.get("family"))),
                        ("sourceHash", (row.get("sourceHash"), row.get("source_hash"), task.get("sourceHash"))),
                        ("split_component", (row.get("split_component"), task.get("split_component"))),
                    ):
                        for cv in cands:
                            if isinstance(cv, str) and cv in forbidden[axis]:
                                if len(leak_hits[axis]) < 20:
                                    leak_hits[axis].append({"id": rid, "shard": shard_name, "overlap": cv})
                    t_files = task.get("files")
                    need_norm = True
                    if isinstance(t_files, dict) and t_files:
                        need_norm = frozenset(t_files.keys()) in bench_mf_keysets
                    if need_norm:
                        nh = normalized_source_hashes(row)
                        overlap = nh & forbidden["normalized_source_sha256"]
                        if overlap and len(leak_hits["normalized_source_sha256"]) < 20:
                            leak_hits["normalized_source_sha256"].append({
                                "id": rid,
                                "shard": shard_name,
                                "overlap": sorted(overlap)[0],
                            })

                    # Preserve exact split on base Stage 13 shard (keeping exact 260 val rows!),
                    # and ensure appended Wave 13A/13B/13C/14 rows are strictly split="train".
                    if shard_name == "stage13-11lang-base":
                        split = str(row.get("split") or "train")
                        if split in ("val", "validation"):
                            val_ids_preserved += 1
                    else:
                        split = "train"
                        row["split"] = "train"

                    split_counts[split] += 1
                    lang_counts[_detect_language(row)] += 1
                    bucket_counts[task_eval_bucket(row)] += 1

                    if out_fh is not None:
                        encoded_line = _json_compact(row) + "\n"
                        out_fh.write(encoded_line)
                        b = encoded_line.encode("utf-8")
                        out_hasher.update(b)
                        bytes_written += len(b)

            shard_counts[shard_name] = s_count
            print(f"[stage13-16lang] streamed {shard_name}: {s_count} rows (running total={total_rows})", file=sys.stderr, flush=True)

        if out_fh is not None:
            out_fh.flush()
            out_fh.close()
            out_fh = None
            assert tmp_out is not None and output_path is not None
            tmp_out.replace(output_path)
    except Exception:
        if out_fh is not None:
            out_fh.close()
        if tmp_out is not None and tmp_out.exists():
            tmp_out.unlink(missing_ok=True)
        raise

    total_leaks = sum(len(v) for v in leak_hits.values())
    report: dict[str, Any] = {
        "name": "stage13-16lang-merged",
        "createdAt": datetime.now(timezone.utc).isoformat(),
        "auditOnly": audit_only,
        "outputFile": None if audit_only else str(output_path),
        "sizeBytes": 0 if audit_only else bytes_written,
        "sha256": None if audit_only else out_hasher.hexdigest(),
        "totalRows": total_rows,
        "valRowsPreserved": val_ids_preserved,
        "countsBySplit": dict(sorted(split_counts.items())),
        "countsByShard": shard_counts,
        "countsByLanguage": dict(sorted(lang_counts.items())),
        "languageCount": len(lang_counts),
        "countsByBucket": dict(sorted(bucket_counts.items())),
        "duplicateIds": len(dup_ids),
        "duplicateIdsSample": dup_ids[:10],
        "duplicateTaskHashes": len(dup_task_hashes),
        "duplicateTaskHashesSample": dup_task_hashes[:10],
        "frozenBenchmarksAudited": [str(p) for p in benchmarks],
        "frozenBenchmarkStats": bench_stats,
        "zeroLeakage": total_leaks == 0,
        "totalLeaks": total_leaks,
        "leakageByAxis": {k: len(v) for k, v in leak_hits.items()},
        "leakageSamples": {k: v for k, v in leak_hits.items() if v},
    }

    if not audit_only and manifest_path is not None:
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        manifest_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")

    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output",
        type=Path,
        default=MAIN_RUNS_ROOT / "messy-v11-stage13" / "stage13-16lang-merged.jsonl",
        help="Destination JSONL path (ignored when --audit-only is set)",
    )
    parser.add_argument(
        "--manifest",
        type=Path,
        default=None,
        help="Optional manifest JSON output path (default: <output_dir>/stage13-16lang-manifest.json)",
    )
    parser.add_argument(
        "--audit-only",
        action="store_true",
        help="Stream-audit all shards vs all 3 frozen benchmarks without writing the merged 1 GB file",
    )
    args = parser.parse_args(argv)

    manifest_path = args.manifest or (args.output.parent / "stage13-16lang-manifest.json")
    report = build_or_audit_stage13_16lang(
        shards=default_input_shards(),
        benchmarks=default_frozen_benchmarks(),
        output_path=args.output,
        manifest_path=manifest_path,
        audit_only=args.audit_only,
    )
    print(json.dumps(report, indent=2))
    if report["duplicateIds"] != 0 or report["duplicateTaskHashes"] != 0 or not report["zeroLeakage"]:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
