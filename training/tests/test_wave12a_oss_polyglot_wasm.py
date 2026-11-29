"""Smoke & integrity tests for Wave 12A Real-World OSS Multi-File Polyglot & Hard WASM builders,
tracer robustness fixes, and exported dataset/audit invariants."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import unittest

_REPO_ROOT = Path(__file__).resolve().parents[2]
_TRAINING_DIR = str(_REPO_ROOT / "training")
if _TRAINING_DIR not in sys.path:
    sys.path.insert(0, _TRAINING_DIR)

from tinker_multilang.execution import export_multilang_example  # noqa: E402
from tinker_multilang.tracers import (  # noqa: E402
    instrument_c_source,
    instrument_cpp_source,
    instrument_rust_source,
)


class Wave12aTracerAndBuilderTests(unittest.TestCase):
    def test_c_tracer_ignores_preprocessor_else_in_struct_initializer(self) -> None:
        src = (
            "typedef struct { const char *name; int v; } Entry;\n"
            "static const Entry tbl[] = {\n"
            "#ifdef USE_ALT\n"
            '  {"alt", 1},\n'
            "#else\n"
            '  {"std", 2},\n'
            "#endif\n"
            "};\n"
            "int pick(int x) { if (x > 0) { return tbl[0].v; } else { return 0; } }\n"
        )
        inst = instrument_c_source(src)
        self.assertIn('{"std", 2}', inst)
        self.assertNotIn('{ __tinker_trace_ev("branch", "else");"std"', inst)
        self.assertIn('__tinker_trace_ev("branch", "else")', inst)

    def test_cpp_tracer_skips_brace_init_in_parens_and_constexpr_macros(self) -> None:
        src = (
            "#define MY_CONSTEXPR constexpr\n"
            "struct S {\n"
            "  int x;\n"
            "  explicit MY_CONSTEXPR S(int v) : x{v} {}\n"
            "  S(int a, int b) : S(a + int{b}) {}\n"
            "  int run(int n) { if (n > 0) { return x + n; } return x; }\n"
            "};\n"
        )
        inst = instrument_cpp_source(src)
        self.assertIn(": x{v} {}", inst)
        self.assertIn("int{b}", inst)
        self.assertIn('__tinker_rt::ev("enter", "S::run")', inst)

    def test_rust_tracer_ignores_match_inside_if_condition(self) -> None:
        src = (
            "fn check(v: Option<i32>) -> i32 {\n"
            "    if !match v { Some(x) if x > 0 => true, _ => false } {\n"
            "        return 0;\n"
            "    }\n"
            "    1\n"
            "}\n"
        )
        inst = instrument_rust_source(src)
        self.assertIn("if !match v { Some(x)", inst)
        self.assertIn('crate::__tinker_trace::enter("check")', inst)

    def test_multifile_code_load_imports_and_outline_roundtrip(self) -> None:
        files = {
            "calc.h": "int add_scaled(int a, int b, int k);\n",
            "calc.c": "int add_scaled(int a, int b, int k) { if (k > 0) { return (a + b) * k; } return a + b; }\n",
            "main.c": (
                '#include <stdio.h>\n#include "calc.h"\n'
                'int main(void) { printf("%d\\n", add_scaled(3, 4, 2)); return 0; }\n'
            ),
        }
        row = export_multilang_example(
            {
                "id": "w12a-smoke-c-outline-imports",
                "family": "w12a-smoke-c",
                "language": "c",
                "files": files,
                "entryFile": "main.c",
                "executionKind": "cli",
                "codeLoadPlan": [
                    {"path": "main.c", "mode": "imports"},
                    {"path": "calc.c", "mode": "outline"},
                    {"path": "calc.c"},
                ],
            },
            trace_format="compact",
            reasoning_channel="thinking",
        )
        self.assertTrue(row["metadata"]["native2xVerified"])
        self.assertTrue(row["metadata"]["traceParityVerified"])
        self.assertEqual(row["task"]["expectedCli"]["stdout"], "14\n")
        # Verify code.load tool observation actually contains both imports & outline entries
        tool_msgs = [m for m in row["messages"] if m.get("role") == "tool" and m.get("name") == "code.load"]
        self.assertEqual(len(tool_msgs), 1)
        payload = json.loads(tool_msgs[0]["content"])
        modes = [item.get("mode") for item in payload["value"]]
        self.assertIn("imports", modes)
        self.assertIn("outline", modes)
        self.assertIn("file", modes)

    def test_wave12a_wasm_catalog_builder_exposes_targets(self) -> None:
        # Run a quick Node dry inspection of buildWave12aWasmCatalog()
        script = (
            "import {buildWave12aWasmCatalog} from './tools/tinker-build-wave12a-wasm.mjs';\n"
            "const cat = buildWave12aWasmCatalog();\n"
            "const fams = new Set(cat.map(s => s.family));\n"
            "const compact = cat.filter(s => s.format === 'compact-ir').length;\n"
            "const pairs = new Set(cat.map(s => s.pair_id).filter(Boolean));\n"
            "console.log(JSON.stringify({tasks: cat.length, families: fams.size, compactRatio: compact / cat.length, pairs: pairs.size}));\n"
        )
        env = dict(os.environ)
        node_mods = _REPO_ROOT / "node_modules"
        if not node_mods.exists() and Path("/home/werg/tracing-js-self/node_modules").exists():
            # Allow test to run even without worktree node_modules symlink
            env["NODE_PATH"] = "/home/werg/tracing-js-self/node_modules"
        if not node_mods.exists():
            self.skipTest("node_modules not present in this worktree for ESM import check")
        res = subprocess.run(
            ["node", "--input-type=module", "-e", script],
            cwd=str(_REPO_ROOT),
            capture_output=True,
            text=True,
            timeout=20,
            check=True,
            env=env,
        )
        info = json.loads(res.stdout.strip().splitlines()[-1])
        self.assertGreaterEqual(info["tasks"], 85)
        self.assertGreaterEqual(info["families"], 20)
        self.assertGreaterEqual(info["compactRatio"], 0.55)
        self.assertGreaterEqual(info["pairs"], 32)

    def test_wave12a_exported_artifacts_pass_all_audits_when_present(self) -> None:
        audit_candidates = [
            _REPO_ROOT / "runs/wave12a-oss-polyglot-wasm/audit.json",
            Path("/home/werg/tracing-js-self/runs/wave12a-oss-polyglot-wasm/audit.json"),
        ]
        audit_path = next((p for p in audit_candidates if p.exists()), None)
        if audit_path is None:
            self.skipTest("Wave 12A exported audit.json not present in runs/")
        audit = json.loads(audit_path.read_text(encoding="utf-8"))
        self.assertTrue(audit["passed"])
        self.assertTrue(audit["quotas_passed"])
        self.assertGreaterEqual(audit["totals"]["tasks"], 220)
        self.assertGreaterEqual(audit["totals"]["causal_pairs_total"], 80)
        self.assertGreaterEqual(audit["track_a_wasm"]["tasks"], 85)
        self.assertGreaterEqual(audit["track_a_wasm"]["distinct_families"], 20)
        self.assertGreaterEqual(audit["track_a_wasm"]["compact_ir_ratio"], 0.55)
        self.assertGreaterEqual(audit["track_a_wasm"]["causal_pairs"], 32)
        self.assertGreaterEqual(audit["track_b_oss_polyglot"]["tasks"], 135)
        self.assertGreaterEqual(audit["track_b_oss_polyglot"]["distinct_oss_repos"], 25)
        self.assertGreaterEqual(audit["track_b_oss_polyglot"]["causal_pairs"], 48)
        for lang, minimum in (("java", 35), ("rust", 35), ("c", 35), ("cpp", 30)):
            self.assertGreaterEqual(audit["track_b_oss_polyglot"]["by_language"][lang], minimum)
        self.assertTrue(audit["token_budgets_cl100k"]["passed"])
        self.assertTrue(audit["zero_leakage_5axis_audit"]["passed"])
        self.assertTrue(audit["corpus_dedup_audit"]["passed"])
        self.assertTrue(all(audit["verification"].values()))
        self.assertTrue(all(v == 0 for v in audit["zero_leakage_5axis_audit"]["overlap_counts"].values()))


if __name__ == "__main__":
    unittest.main()
