#!/usr/bin/env python3
"""Wave 13C Merge, 100% Live-Bridge Replay, Exact Inkling Preflight & Streaming 5-Axis 0-Leakage Auditor.

Strictly sequential (`workers=1`, low RAM). Streams all reference files line-by-line
so auditing against 1 GB `stage13-11lang-merged.jsonl` uses < 50 MB RAM.
"""

from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import statistics
import sys
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[1]
_TRAINING_DIR = str(_REPO_ROOT / "training")
if _TRAINING_DIR not in sys.path:
    sys.path.insert(0, _TRAINING_DIR)

from tinker_js.adapter import TinkerAdapter  # noqa: E402
from tinker_js.runner import Bridge, _step_action  # noqa: E402

DEFAULT_DIR = _REPO_ROOT / "runs" / "wave13c-wasm-lua-jq"
DEFAULT_REFS = [
    Path("/home/werg/tracing-js-self/runs/realexecbench-v1/benchmark.jsonl"),
    Path("/home/werg/tracing-js-self/runs/polyglot-bench-v1/benchmark.jsonl"),
    Path("/home/werg/tracing-js-self/runs/messy-v11-stage13/stage13-11lang-merged.jsonl"),
    Path("/home/werg/tracing-js-self/runs/wave13a-tcl-awk/wave13a-tcl-awk.jsonl"),
    Path("/home/werg/tracing-js-self/runs/wave13b-targeted-bottlenecks/wave13b-targeted-bottlenecks.jsonl"),
]

ALL_15_LANGUAGES = (
    "js", "ts", "wasm", "py", "sql", "java", "rust", "c", "cpp", "bash", "perl", "tcl", "awk", "lua", "jq"
)


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _json_compact(val: Any) -> str:
    return json.dumps(val, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _load_jsonl(path: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as fh:
        for line in fh:
            s = line.strip()
            if s:
                rows.append(json.loads(s))
    return rows


def run_live_bridge_replay(rows: list[dict[str, Any]]) -> dict[str, Any]:
    passed = 0
    failures: list[dict[str, Any]] = []
    health_ok: list[str] = []
    with Bridge(_REPO_ROOT, timeout=60) as bridge:
        for lang in ALL_15_LANGUAGES:
            h = bridge.request("health", language=lang)
            if not isinstance(h, dict) or not h.get("schema"):
                raise RuntimeError(f"Unhealthy bridge for language {lang}: {h}")
            health_ok.append(lang)

        for idx, row in enumerate(rows, start=1):
            task = row["task"]
            messages = row["messages"]
            session_id: str | None = None
            try:
                started = bridge.request("start", task=task)
                session_id = started["sessionId"]
                done = False
                grade: dict[str, Any] = {}
                pos = 0
                while pos < len(messages):
                    msg = messages[pos]
                    if not isinstance(msg, dict) or msg.get("role") != "assistant":
                        pos += 1
                        continue
                    expected_obs: list[dict[str, Any]] = []
                    look = pos + 1
                    while look < len(messages) and isinstance(messages[look], dict) and messages[look].get("role") == "tool":
                        expected_obs.append(messages[look])
                        look += 1
                    resp = bridge.request("step", sessionId=session_id, action=_step_action(msg), generatedTokens=0)
                    actual_obs = resp.get("messages") or []
                    if len(actual_obs) != len(expected_obs):
                        raise RuntimeError(
                            f"obs count mismatch at msg {pos}: expected {len(expected_obs)}, got {len(actual_obs)}"
                        )
                    for oi, (exp, act) in enumerate(zip(expected_obs, actual_obs)):
                        if exp.get("name") != act.get("name"):
                            raise RuntimeError(
                                f"obs name mismatch at msg {pos} #{oi}: {exp.get('name')} vs {act.get('name')}"
                            )
                        if exp.get("content") != act.get("content"):
                            raise RuntimeError(
                                f"obs content mismatch at msg {pos} #{oi} ({exp.get('name')})"
                            )
                    if resp.get("done"):
                        done = True
                        grade = resp.get("grade") or bridge.request("grade", sessionId=session_id, totalGeneratedTokens=0)
                        if look != len(messages):
                            raise RuntimeError(f"extra messages after done at msg {pos}")
                        break
                    pos = look
                if not done:
                    raise RuntimeError("conversation ended without done=True")
                if not grade.get("success"):
                    raise RuntimeError(f"grade.success is False: {grade}")
                passed += 1
            except Exception as exc:
                failures.append({"id": row["id"], "error": str(exc)})
            finally:
                if session_id is not None:
                    try:
                        bridge.request("close", sessionId=session_id)
                    except Exception:
                        pass
            if idx % 40 == 0 or idx == len(rows):
                print(f"[replay] {idx}/{len(rows)} passed={passed} failed={len(failures)}", file=sys.stderr, flush=True)
    return {
        "bridgeHealth15of15": len(health_ok) == 15,
        "healthyLanguages": health_ok,
        "total": len(rows),
        "passed": passed,
        "failed": len(failures),
        "failures": failures[:10],
    }


def run_inkling_preflight(rows: list[dict[str, Any]], max_context: int = 65536, max_wasm_prompt: int = 12288) -> dict[str, Any]:
    adapter = TinkerAdapter({
        "model": "thinkingmachines/Inkling-2-Mini:peft:65536:free",
        "max_context_tokens": max_context,
        "max_tokens": 4096,
    })
    prompt_toks: list[int] = []
    total_toks: list[int] = []
    by_lang_prompt: dict[str, list[int]] = {}
    errors: list[dict[str, Any]] = []

    for idx, row in enumerate(rows, start=1):
        msgs = row["messages"]
        lang = str((row.get("task") or {}).get("language") or "unknown")
        init_end = 0
        for i, m in enumerate(msgs):
            if m.get("role") == "user":
                init_end = i + 1
                break
        try:
            vp = adapter.validate_prompt(msgs[:init_end])
            pt = int(vp["prompt_tokens"])
            if lang == "wasm" and pt > max_wasm_prompt:
                raise RuntimeError(f"WASM prompt tokens {pt} > {max_wasm_prompt}")
            datums = adapter.render_sft(msgs)
            if not datums:
                raise RuntimeError("render_sft returned empty datums")
            tt = max(len(d.model_input.to_ints()) + 1 for d in datums)
            if tt > max_context:
                raise RuntimeError(f"Rendered total tokens {tt} > {max_context}")
            prompt_toks.append(pt)
            total_toks.append(tt)
            by_lang_prompt.setdefault(lang, []).append(pt)
            row.setdefault("metadata", {}).update({
                "inklingPromptTokens": pt,
                "inklingTotalTokens": tt,
            })
        except Exception as exc:
            errors.append({"id": row["id"], "error": str(exc)})
        if idx % 60 == 0 or idx == len(rows):
            print(f"[inkling] {idx}/{len(rows)} failed={len(errors)}", file=sys.stderr, flush=True)

    def _summary(vals: list[int]) -> dict[str, Any]:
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

    return {
        "model": "thinkingmachines/Inkling-2-Mini:peft:65536:free",
        "maxContextTokens": max_context,
        "checked": len(rows),
        "passed": len(rows) - len(errors),
        "failed": len(errors),
        "errors": errors[:10],
        "promptTokens": _summary(prompt_toks),
        "totalTokens": _summary(total_toks),
        "promptTokensByLanguage": {k: _summary(v) for k, v in sorted(by_lang_prompt.items())},
    }


def run_streaming_zero_leakage_audit(rows: list[dict[str, Any]], ref_paths: list[Path]) -> dict[str, Any]:
    my_ids = {str(r["id"]) for r in rows}
    my_fams = {str(r["family"]) for r in rows}
    my_sh = {str(r["sourceHash"]) for r in rows if r.get("sourceHash")}
    my_th = {str(r.get("taskHash") or _sha256(_json_compact(r["task"]))) for r in rows}
    my_sc = {str(r["split_component"]) for r in rows if r.get("split_component")}

    per_ref: dict[str, Any] = {}
    total_leaks = 0
    for rp in ref_paths:
        if not rp.exists():
            per_ref[str(rp)] = {"exists": False, "rowsScanned": 0, "leaks": 0, "overlaps": {}}
            continue
        ov_id: set[str] = set()
        ov_fam: set[str] = set()
        ov_sh: set[str] = set()
        ov_th: set[str] = set()
        ov_sc: set[str] = set()
        scanned = 0
        with rp.open("r", encoding="utf-8") as fh:
            for line in fh:
                s = line.strip()
                if not s:
                    continue
                scanned += 1
                obj = json.loads(s)
                rid = str(obj.get("id") or "")
                rfam = str(obj.get("family") or "")
                rsh = str(obj.get("sourceHash") or "")
                rsc = str(obj.get("split_component") or "")
                if rid in my_ids:
                    ov_id.add(rid)
                if rfam in my_fams:
                    ov_fam.add(rfam)
                if rsh and rsh in my_sh:
                    ov_sh.add(rsh)
                if rsc and rsc in my_sc:
                    ov_sc.add(rsc)
                rth = obj.get("taskHash")
                if isinstance(rth, str) and rth in my_th:
                    ov_th.add(rth)
        leaks = len(ov_id) + len(ov_fam) + len(ov_sh) + len(ov_th) + len(ov_sc)
        total_leaks += leaks
        per_ref[str(rp)] = {
            "exists": True,
            "rowsScanned": scanned,
            "leaks": leaks,
            "overlaps": {
                "id": sorted(ov_id)[:5],
                "family": sorted(ov_fam)[:5],
                "sourceHash": sorted(ov_sh)[:5],
                "taskHash": sorted(ov_th)[:5],
                "split_component": sorted(ov_sc)[:5],
            },
        }
        print(f"[leakage] scanned {scanned} rows in {rp.name}: leaks={leaks}", file=sys.stderr, flush=True)

    return {"totalLeaks": total_leaks, "references": per_ref}


def main() -> int:
    parser = argparse.ArgumentParser(description="Merge and audit Wave 13C dataset (sequential, low RAM).")
    parser.add_argument("--dir", type=Path, default=DEFAULT_DIR)
    args = parser.parse_args()

    lua_rows = _load_jsonl(args.dir / "lua.jsonl")
    jq_rows = _load_jsonl(args.dir / "jq.jsonl")
    wasm_rows = _load_jsonl(args.dir / "llvm-wasm.jsonl")
    rows = lua_rows + jq_rows + wasm_rows

    seen_ids: set[str] = set()
    for r in rows:
        rid = r["id"]
        if rid in seen_ids:
            raise RuntimeError(f"Duplicate task id: {rid}")
        seen_ids.add(rid)

    replay_report = run_live_bridge_replay(rows)
    if replay_report["failed"] != 0:
        raise RuntimeError(f"Live bridge replay failed on {replay_report['failed']} rows: {replay_report['failures']}")

    inkling_report = run_inkling_preflight(rows)
    if inkling_report["failed"] != 0:
        raise RuntimeError(f"Inkling preflight failed on {inkling_report['failed']} rows: {inkling_report['errors']}")

    leakage_report = run_streaming_zero_leakage_audit(rows, DEFAULT_REFS)
    if leakage_report["totalLeaks"] != 0:
        raise RuntimeError(f"Zero-leakage audit failed: {leakage_report}")

    merged_path = args.dir / "wave13c-wasm-lua-jq.jsonl"
    manifest_path = args.dir / "manifest.json"
    with merged_path.open("w", encoding="utf-8") as fh:
        for r in rows:
            fh.write(_json_compact(r) + "\n")

    lang_counts = Counter((r.get("task") or {}).get("language", "unknown") for r in rows)
    wasm_formats = Counter((r.get("task") or {}).get("format", "unknown") for r in wasm_rows)
    by_lang_families = {
        "lua": len({r["family"] for r in lua_rows}),
        "jq": len({r["family"] for r in jq_rows}),
        "wasm": len({r["family"] for r in wasm_rows}),
    }
    by_lang_pairs = {
        "lua": len({(r.get("metadata") or {}).get("pairId") for r in lua_rows if (r.get("metadata") or {}).get("pairId")}),
        "jq": len({(r.get("metadata") or {}).get("pairId") for r in jq_rows if (r.get("metadata") or {}).get("pairId")}),
        "wasm": len({(r.get("metadata") or {}).get("pairId") for r in wasm_rows if (r.get("metadata") or {}).get("pairId")}),
    }
    parallel_turns = sum(
        1
        for r in rows
        for m in r["messages"]
        if m.get("role") == "assistant" and isinstance(m.get("tool_calls"), list) and len(m["tool_calls"]) > 1
    )

    manifest = {
        "name": "wave13c-wasm-lua-jq",
        "createdAt": datetime.now(timezone.utc).isoformat(),
        "outputFile": str(merged_path),
        "sizeBytes": merged_path.stat().st_size,
        "sha256": hashlib.sha256(merged_path.read_bytes()).hexdigest(),
        "counts": {
            "totalTasks": len(rows),
            "uniqueFamilies": sum(by_lang_families.values()),
            "causalPairs": sum(by_lang_pairs.values()),
            "languages": dict(lang_counts),
            "familiesByLanguage": by_lang_families,
            "pairsByLanguage": by_lang_pairs,
            "wasmFormats": dict(wasm_formats),
            "parallelBatchedToolTurns": parallel_turns,
        },
        "liveBridgeReplay": replay_report,
        "inklingPreflight": inkling_report,
        "zeroLeakageAudit": leakage_report,
    }
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({
        "merged": str(merged_path),
        "sizeMB": round(merged_path.stat().st_size / (1024 * 1024), 2),
        "manifest": str(manifest_path),
        "counts": manifest["counts"],
        "liveBridgeReplay": {
            "bridgeHealth15of15": replay_report["bridgeHealth15of15"],
            "passed": replay_report["passed"],
            "failed": replay_report["failed"],
        },
        "inklingPreflight": {
            "passed": inkling_report["passed"],
            "failed": inkling_report["failed"],
            "promptTokens": inkling_report["promptTokens"],
            "totalTokens": inkling_report["totalTokens"],
            "promptTokensByLanguage": inkling_report["promptTokensByLanguage"],
        },
        "zeroLeakageTotalLeaks": leakage_report["totalLeaks"],
    }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
