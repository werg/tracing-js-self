"""Smoke tests for Wave 12B — Large Real-World OSS Handover + Hard Multi-Table SQL Dataset."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import sys
import unittest

_REPO_ROOT = Path(__file__).resolve().parents[2]
_TRAINING_DIR = str(_REPO_ROOT / "training")
if _TRAINING_DIR not in sys.path:
    sys.path.insert(0, _TRAINING_DIR)

from tinker_js.runner import Bridge  # noqa: E402
from tinker_sql.execution import (  # noqa: E402
    SQL_ONDEMAND_TOOLS,
    audit_sql_supervision,
    export_sql_example,
)


def _load_tool_module(name: str, rel_path: str):
    path = _REPO_ROOT / rel_path
    spec = importlib.util.spec_from_file_location(name, str(path))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _find_wave12b_run_dir() -> Path | None:
    for cand in (
        _REPO_ROOT / "runs/wave12b-oss-handover-sql",
        Path("/home/werg/tracing-js-self/runs/wave12b-oss-handover-sql"),
    ):
        if (cand / "tasks.jsonl").is_file() and (cand / "audit.json").is_file():
            return cand
    return None


class TestWave12BSqlBuilder(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.sql_mod = _load_tool_module("wave12b_sql_test", "tools/tinker-build-wave12b-sql.py")
        cls.tasks = cls.sql_mod.build_all_wave12b_sql_tasks()

    def test_track_b_quotas_and_table_counts(self) -> None:
        self.assertGreaterEqual(len(self.tasks), 80)
        families = {t["family"] for t in self.tasks}
        self.assertGreaterEqual(len(families), 16)
        self.assertEqual(len({t["id"] for t in self.tasks}), len(self.tasks))

        buckets = {"window-edge": 0, "stateful-edge": 0, "ondemand-large": 0}
        for t in self.tasks:
            b = t["metadata"]["bucket"]
            buckets[b] += 1
            tables = t["initialTables"]
            self.assertGreaterEqual(len(tables), 6, f"{t['id']} has < 6 tables")
            self.assertLessEqual(len(tables), 10, f"{t['id']} has > 10 tables")
            if b == "ondemand-large":
                self.assertEqual(t["sqlMode"], "ondemand")
                self.assertEqual(t["worldMode"], "readonly")
                for tname, tdata in tables.items():
                    rc = len(tdata["rows"])
                    self.assertGreaterEqual(rc, 150, f"{t['id']}:{tname} has {rc} < 150 rows")
                    self.assertLessEqual(rc, 600, f"{t['id']}:{tname} has {rc} > 600 rows")
            elif b == "stateful-edge":
                self.assertEqual(t["worldMode"], "stateful")

        self.assertEqual(buckets["window-edge"], 36)
        self.assertEqual(buckets["stateful-edge"], 36)
        self.assertEqual(buckets["ondemand-large"], 30)

    def test_track_b_supervision_and_all_pairs_outcome_divergent(self) -> None:
        res = audit_sql_supervision(self.tasks, {"formats": ["compact"]})
        self.assertTrue(res["valid"])
        self.assertTrue(res["allReplayed"])
        self.assertGreaterEqual(len(res["causalPairs"]), 32)
        for pair in res["causalPairs"]:
            self.assertTrue(pair["outcomeDiverged"], f"Pair {pair['pairId']} did not diverge in outcome")

    def test_track_b_representative_semantics(self) -> None:
        by_id = {t["id"]: t for t in self.tasks}
        # 1. ROWS vs RANGE on ties diverge
        exp_rows = export_sql_example(by_id["w12b-sql-geo-rows-vs-range-a"])
        exp_range = export_sql_example(by_id["w12b-sql-geo-rows-vs-range-b"])
        self.assertNotEqual(exp_rows["messages"][-1], exp_range["messages"][-1])

        # 2. CHECK overflow rollback leaves mutatedTables empty on throw
        exp_chk = export_sql_example(by_id["w12b-sql-port-check-overflow"])
        chk_text = exp_chk["messages"][-1]["content"][1]["text"]
        self.assertIn('"kind":"throw"', chk_text)
        self.assertIn('"mutatedTables":{}', chk_text)

        # 3. SAVEPOINT partial rollback succeeds and commits pre-savepoint mutation
        exp_sp = export_sql_example(by_id["w12b-sql-escrow-savepoint-partial"])
        sp_text = exp_sp["messages"][-1]["content"][1]["text"]
        self.assertIn('"kind":"return"', sp_text)

        # 4. On-demand large DB emits batched parallel db.* tool calls and never db.explain_hint
        exp_od = export_sql_example(by_id["w12b-sql-od-agri-rejected"])
        self.assertGreaterEqual(exp_od["metadata"]["traceAudit"]["batchedToolTurns"], 1)
        decl = json.loads(exp_od["messages"][1]["content"])
        self.assertEqual([d["function"]["name"] for d in decl], list(SQL_ONDEMAND_TOOLS))


class TestWave12BOssHandoverBuilder(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.ho_mod = _load_tool_module("wave12b_ho_test", "tools/tinker-build-wave12b-oss-handover.py")

    def test_oss_specs_diversity_and_same_length_phase2_mutation(self) -> None:
        js_specs = self.ho_mod.JS_OSS_SPECS
        py_specs = self.ho_mod.PY_OSS_SPECS
        self.assertEqual(len(js_specs), 12)
        self.assertEqual(len(py_specs), 12)
        all_repos = [s["repo"] for s in (*js_specs, *py_specs)]
        all_fams = [s["family"] for s in (*js_specs, *py_specs)]
        self.assertEqual(len(set(all_repos)), 24)
        self.assertEqual(len(set(all_fams)), 24)

        # Verify 1-line Phase 2 mutation ('boost' vs 'clamp') preserves exact file byte length & line count
        for is_py, specs in ((False, js_specs[:3]), (True, py_specs[:3])):
            for sp in specs:
                f_boost, _, info = self.ho_mod._build_pipeline_files(sp, is_py=is_py, escalation_mode="boost")
                f_clamp, _, _ = self.ho_mod._build_pipeline_files(sp, is_py=is_py, escalation_mode="clamp")
                p2 = info["p2_file"]
                self.assertNotEqual(f_boost[p2], f_clamp[p2])
                self.assertEqual(len(f_boost[p2].encode("utf-8")), len(f_clamp[p2].encode("utf-8")))
                self.assertEqual(len(f_boost[p2].splitlines()), len(f_clamp[p2].splitlines()))


class TestWave12BExportedArtifactsAndLiveBridge(unittest.TestCase):
    def test_exported_dataset_audit_and_live_replay_smoke(self) -> None:
        run_dir = _find_wave12b_run_dir()
        if run_dir is None:
            self.skipTest("Wave 12B exported run directory not present")

        audit = json.loads((run_dir / "audit.json").read_text(encoding="utf-8"))
        self.assertTrue(audit["passed"])
        self.assertTrue(all(audit["quotas"].values()))
        self.assertTrue(audit["zeroLeakage5AxisAudit"]["passed"])
        self.assertTrue(audit["corpusDedupAudit"]["passed"])
        self.assertTrue(audit["tokenBudgetsCl100kBase"]["passed"])
        self.assertLessEqual(audit["tokenBudgetsCl100kBase"]["initialPromptTokens"]["max"], 40_000)
        self.assertLessEqual(audit["tokenBudgetsCl100kBase"]["totalContextTokens"]["max"], 62_000)
        self.assertLessEqual(audit["tokenBudgetsCl100kBase"]["maxTurnTokens"]["max"], 18_000)
        self.assertGreaterEqual(audit["totals"]["tasks"], 180)
        self.assertGreaterEqual(audit["totals"]["counterfactualCausalPairsTotal"], 72)

        rows = [json.loads(ln) for ln in (run_dir / "tasks.jsonl").read_text(encoding="utf-8").splitlines() if ln.strip()]
        self.assertEqual(len(rows), audit["totals"]["tasks"])

        # Pick 1 TS handover, 1 JS handover, 1 Python chained 2-hop handover, 1 SQL stateful, 1 SQL ondemand
        sample_ts = next(r for r in rows if r["language"] == "ts" and r["metadata"].get("handoverCount") == 1)
        sample_js = next(r for r in rows if r["language"] == "js" and r["metadata"].get("counterfactualPairKind") == "phase2-1line-source-mutation")
        sample_py_ch = next(r for r in rows if r["language"] == "py" and r["metadata"].get("handoverCount") == 2)
        sample_sql_st = next(r for r in rows if r["language"] == "sql" and r["metadata"].get("bucket") == "stateful-edge")
        sample_sql_od = next(r for r in rows if r["language"] == "sql" and r["metadata"].get("bucket") == "ondemand-large")

        # Live bridge replay through both JS and Python/SQL bridges!
        with Bridge(_REPO_ROOT, timeout=45) as bridge:
            for row in (sample_ts, sample_js, sample_py_ch, sample_sql_st, sample_sql_od):
                started = bridge.request("start", task=row["task"])
                sid = started["sessionId"]
                try:
                    gen = 0
                    compacted_hits = 0
                    grade = {}
                    for msg in row["messages"]:
                        if msg.get("role") != "assistant":
                            continue
                        gen += 10
                        resp = bridge.request("step", sessionId=sid, action=msg, generatedTokens=gen)
                        if resp.get("compacted"):
                            compacted_hits += 1
                            self.assertIsInstance(resp.get("compactedMessages"), list)
                        if resp.get("done"):
                            grade = resp["grade"]
                            break
                    self.assertTrue(grade.get("success"), f"Live replay failed for {row['id']}: {grade}")
                    if row["language"] != "sql":
                        self.assertEqual(compacted_hits, row["metadata"]["handoverCount"])
                finally:
                    bridge.request("close", sessionId=sid)


if __name__ == "__main__":
    unittest.main()
