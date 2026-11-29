#!/usr/bin/env python3
"""Wave 13B Merge, Live-Bridge Replay, Exact Inkling Preflight & Streaming 0-Leakage Auditor."""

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

DEFAULT_DIR = _REPO_ROOT / "runs" / "wave13b-targeted-bottlenecks"
DEFAULT_REFS = [
    Path("/home/werg/tracing-js-self/runs/realexecbench-v1/benchmark.jsonl"),
    Path("/home/werg/tracing-js-self/runs/polyglot-bench-v1/benchmark.jsonl"),
    Path("/home/werg/tracing-js-self/runs/messy-v11-stage13/stage13-11lang-merged.jsonl"),
    Path("/home/werg/tracing-js-self/runs/wave13a-tcl-awk/wave13a-tcl-awk.jsonl"),
]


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
    with Bridge(_REPO_ROOT, timeout=60) as bridge:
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
                        raise RuntimeError(f"obs count mismatch at msg {pos}: expected {len(expected_obs)}, got {len(actual_obs)}")
                    for oi, (exp, act) in enumerate(zip(expected_obs, actual_obs)):
                        if exp.get("name") != act.get("name"):
                            raise RuntimeError(f"obs name mismatch at msg {pos} #{oi}: {exp.get('name')} vs {act.get('name')}")
                        if exp.get("content") != act.get("content"):
                            raise RuntimeError(f"obs content mismatch at msg {pos} #{oi} ({exp.get('name')})")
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
            if idx % 24 == 0 or idx == len(rows):
                print(f"[replay] {idx}/{len(rows)} passed={passed} failed={len(failures)}", file=sys.stderr, flush=True)
    return {"total": len(rows), "passed": passed, "failed": len(failures), "failures": failures[:10]}


def run_inkling_preflight(rows: list[dict[str, Any]], max_context: int = 65536) -> dict[str, Any]:
    adapter = TinkerAdapter({
        "model": "thinkingmachines/Inkling-2-Mini:peft:65536:free",
        "max_context_tokens": max_context,
        "max_tokens": 4096,
    })
    prompt_toks: list[int] = []
    total_toks: list[int] = []
    errors: list[dict[str, Any]] = []

    for idx, row in enumerate(rows, start=1):
        msgs = row["messages"]
        init_end = 0
        for i, m in enumerate(msgs):
            if m.get("role") == "user":
                init_end = i + 1
                break
        try:
            vp = adapter.validate_prompt(msgs[:init_end])
            pt = int(vp["prompt_tokens"])
            datums = adapter.render_sft(msgs)
            if not datums:
                raise RuntimeError("render_sft returned empty datums")
            tt = max(len(d.model_input.to_ints()) + 1 for d in datums)
            if tt > max_context:
                raise RuntimeError(f"Rendered total tokens {tt} > {max_context}")
            # Also validate each handoverSegment if present
            segs = (row.get("metadata") or {}).get("handoverSegments")
            if isinstance(segs, list):
                for seg_i, seg in enumerate(segs):
                    seg_datums = adapter.render_sft(seg)
                    if not seg_datums:
                        raise RuntimeError(f"handoverSegment[{seg_i}] render_sft empty")
            prompt_toks.append(pt)
            total_toks.append(tt)
            row.setdefault("metadata", {}).update({
                "inklingPromptTokens": pt,
                "inklingTotalTokens": tt,
            })
        except Exception as exc:
            errors.append({"id": row["id"], "error": str(exc)})
        if idx % 36 == 0 or idx == len(rows):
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
            per_ref[str(rp)] = {"exists": False, "rowsScanned": 0, "overlaps": {}}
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
    parser = argparse.ArgumentParser(description="Merge and audit Wave 13B dataset.")
    parser.add_argument("--dir", type=Path, default=DEFAULT_DIR)
    args = parser.parse_args()

    spa_path = args.dir / "spa-routers.jsonl"
    py_path = args.dir / "py-aliasing-io.jsonl"
    merged_path = args.dir / "wave13b-targeted-bottlenecks.jsonl"
    manifest_path = args.dir / "manifest.json"

    spa_rows = _load_jsonl(spa_path)
    py_rows = _load_jsonl(py_path)
    rows = spa_rows + py_rows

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

    # Write final merged JSONL (with Inkling token metadata attached)
    with merged_path.open("w", encoding="utf-8") as fh:
        for r in rows:
            fh.write(_json_compact(r) + "\n")

    track_counts = Counter((r.get("metadata") or {}).get("track", "unknown") for r in rows)
    lang_counts = Counter((r.get("task") or {}).get("language", "js") for r in rows)
    families = sorted({r["family"] for r in rows})
    pairs = sorted({(r.get("metadata") or {}).get("pairId") for r in rows if (r.get("metadata") or {}).get("pairId")})
    ref_rows = sum(
        1
        for r in rows
        if any(tok in _json_compact(r["messages"][-1]) for tok in ('"$ref"', '\\"$ref\\"', '"$py":"ref"', '\\"$py\\":\\"ref\\"'))
    )
    parallel_turns = sum(
        1
        for r in rows
        for m in r["messages"]
        if m.get("role") == "assistant" and isinstance(m.get("tool_calls"), list) and len(m["tool_calls"]) > 1
    )
    handover_rows = sum(1 for r in rows if (r.get("task") or {}).get("enableHandover"))

    manifest = {
        "name": "wave13b-targeted-bottlenecks",
        "createdAt": datetime.now(timezone.utc).isoformat(),
        "outputFile": str(merged_path),
        "sha256": hashlib.sha256(merged_path.read_bytes()).hexdigest(),
        "counts": {
            "totalTasks": len(rows),
            "spaRouterTasks": len(spa_rows),
            "pythonTasks": len(py_rows),
            "uniqueFamilies": len(families),
            "causalPairs": len(pairs),
            "tracks": dict(track_counts),
            "languages": dict(lang_counts),
            "refEncodedRows": ref_rows,
            "parallelBatchedToolTurns": parallel_turns,
            "handoverEnabledRows": handover_rows,
        },
        "families": families,
        "liveBridgeReplay": replay_report,
        "inklingPreflight": inkling_report,
        "zeroLeakageAudit": leakage_report,
    }
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({
        "merged": str(merged_path),
        "manifest": str(manifest_path),
        "counts": manifest["counts"],
        "liveBridgeReplay": {"passed": replay_report["passed"], "failed": replay_report["failed"]},
        "inklingPreflight": {
            "passed": inkling_report["passed"],
            "failed": inkling_report["failed"],
            "promptTokens": inkling_report["promptTokens"],
            "totalTokens": inkling_report["totalTokens"],
        },
        "zeroLeakageTotalLeaks": leakage_report["totalLeaks"],
    }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
