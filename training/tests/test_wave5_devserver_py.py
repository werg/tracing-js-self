"""Fast smoke tests for tools/tinker-build-wave5-devserver-py.py."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import queue
import unittest

_REPO_ROOT = Path(__file__).resolve().parents[2]
_BUILDER_PATH = _REPO_ROOT / "tools" / "tinker-build-wave5-devserver-py.py"


def _load_builder():
    spec = importlib.util.spec_from_file_location("wave5_devserver_py_builder", _BUILDER_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class Wave5DevServerPySmokeTests(unittest.TestCase):
    def test_catalog_coverage_and_file_bounds(self) -> None:
        mod = _load_builder()
        srv = mod._DeterministicHttpServer()
        srv.start()
        try:
            scenarios = mod.build_all_scenarios(srv)
        finally:
            srv.stop()

        families = {s["slug"] for s in scenarios}
        self.assertGreaterEqual(len(families), 25)
        self.assertGreaterEqual(len(scenarios), 50)
        for scen in scenarios:
            self.assertEqual(len(scen["variants"]), 2)
            self.assertGreaterEqual(len(scen["files"]), mod.MIN_FILES)
            self.assertLessEqual(len(scen["files"]), mod.MAX_FILES)
            self.assertIn(scen["entry_file"], scen["files"])

    def test_2x_bridge_replay_and_causal_pair_smoke(self) -> None:
        mod = _load_builder()
        srv = mod._DeterministicHttpServer()
        srv.start()
        try:
            scenarios = mod.build_all_scenarios(srv)
            by_fw: dict[str, dict] = {}
            for scen in scenarios:
                if scen["framework"] not in by_fw:
                    by_fw[scen["framework"]] = scen
                if {"bottle", "starlette", "wsgi"}.issubset(by_fw):
                    break

            selected = [by_fw["bottle"], by_fw["starlette"], by_fw["wsgi"]]
            captured = []
            for scen in selected:
                pair_tasks = []
                for var in scen["variants"]:
                    srv.set_routes(var.get("http_routes") or {})
                    probe = mod._run_live_capture(
                        files=scen["files"],
                        entry_file=scen["entry_file"],
                        entry=scen["entry"],
                        args=scen["args"],
                        world_files=var.get("files") or {},
                        world_env=var.get("env") or {},
                    )
                    self.assertTrue(probe.get("ok"), f"Live capture failed for {scen['slug']}: {probe}")
                    recorded = probe.get("recordedCalls") or []
                    self.assertGreaterEqual(len(recorded), 1)
                    pair_tasks.append({
                        "id": f"smoke-{scen['slug']}-{var['label']}",
                        "family": f"wave5-devserver-py/{scen['slug']}",
                        "language": "py",
                        "files": scen["files"],
                        "entryFile": scen["entry_file"],
                        "entry": scen["entry"],
                        "initialLoadedFiles": [scen["entry_file"]],
                        "args": mod.encode_readable(scen["args"]),
                        "fixture": {"calls": recorded},
                        "randomSeed": 17,
                        "tier": 5,
                        "features": list(scen["features"]),
                        "metadata": {"pair_id": scen["pair_id"], "framework": scen["framework"]},
                    })
                captured.append((scen, pair_tasks))
        finally:
            srv.stop()

        w101 = mod._PyWorkerClient(hash_seed="101")
        w202 = mod._PyWorkerClient(hash_seed="202")
        p101: queue.Queue = queue.Queue()
        p202: queue.Queue = queue.Queue()
        p101.put(w101)
        p202.put(w202)
        try:
            for scen, (ta, tb) in captured:
                exa = exb = pair_audit = None
                for fmt in ("compact", "actions-only"):
                    try:
                        exa = mod._verify_task_2x(ta, p101, p202, trace_format=fmt)
                        exb = mod._verify_task_2x(tb, p101, p202, trace_format=fmt)
                        if exa["metadata"]["traceFormat"] != exb["metadata"]["traceFormat"]:
                            exa = mod._verify_task_2x(ta, p101, p202, trace_format="actions-only")
                            exb = mod._verify_task_2x(tb, p101, p202, trace_format="actions-only")
                        pair_audit = mod._audit_causal_prefix_pair(exa["messages"], exb["messages"])
                        break
                    except Exception:
                        if fmt == "actions-only":
                            raise
                assert exa is not None and exb is not None and pair_audit is not None
                self.assertTrue(mod._is_preexported_row(exa))
                self.assertTrue(mod._is_preexported_row(exb))
                self.assertTrue(exa["metadata"]["bridgeReplay2xVerified"])
                self.assertLessEqual(exa["metadata"]["turn1Tokens"], 44_000)
                self.assertLessEqual(exa["metadata"]["tiktokenTokens"], 64_500)
                self.assertLessEqual(exa["metadata"]["maxTurnTokens"], 19_500)
                self.assertTrue(pair_audit["passed"])
                self.assertTrue(pair_audit["testedDivergence"])
        finally:
            w101.close()
            w202.close()


if __name__ == "__main__":
    unittest.main()
