"""Fast unit & smoke tests for Wave 6 Targeted Bottleneck Data builders & audit."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

_REPO_ROOT = Path(__file__).resolve().parents[2]
_TOOLS_DIR = _REPO_ROOT / "tools"
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))


class Wave6TargetedBuilderTests(unittest.TestCase):
    def test_builders_and_audit_scripts_exist_and_compile(self) -> None:
        js_builder = _TOOLS_DIR / "tinker-build-wave6-targeted-js.mjs"
        py_builder = _TOOLS_DIR / "tinker-build-wave6-targeted-py.py"
        merger = _TOOLS_DIR / "tinker-merge-audit-wave6.py"
        self.assertTrue(js_builder.is_file(), f"Missing {js_builder}")
        self.assertTrue(py_builder.is_file(), f"Missing {py_builder}")
        self.assertTrue(merger.is_file(), f"Missing {merger}")

        # Syntax check JS & Python builders
        js_chk = subprocess.run(["node", "--check", str(js_builder)], capture_output=True, text=True)
        self.assertEqual(js_chk.returncode, 0, js_chk.stderr)

        for py_path in (py_builder, merger):
            py_chk = subprocess.run(
                [sys.executable, "-m", "py_compile", str(py_path)],
                capture_output=True,
                text=True,
            )
            self.assertEqual(py_chk.returncode, 0, py_chk.stderr)

    def test_track_a_py_and_js_fast_smoke(self) -> None:
        with tempfile.TemporaryDirectory(prefix="w6-smoke-") as tmp:
            tmp_dir = Path(tmp)
            js_res = subprocess.run(
                ["node", str(_TOOLS_DIR / "tinker-build-wave6-targeted-js.mjs"), "--tracks", "B", "--limit-spa", "1", "--out-dir", str(tmp_dir)],
                cwd=str(_REPO_ROOT),
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertEqual(js_res.returncode, 0, js_res.stderr + js_res.stdout)
            js_rows = [json.loads(l) for l in (tmp_dir / "js-tasks.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
            self.assertEqual(len(js_rows), 4)
            for r in js_rows:
                self.assertEqual(r["split"], "train")
                self.assertEqual(r["task"]["environment"], "browser")
                self.assertTrue(r["metadata"]["replayVerified2x"])
                self.assertIn("FormData", r["task"]["files"]["src/formController.js"])
                self.assertIn("MutationObserver", r["task"]["files"]["src/domInspector.js"])
                self.assertIn("DOMParser", r["task"]["files"]["src/storageSync.js"])

            py_res = subprocess.run(
                [sys.executable, str(_TOOLS_DIR / "tinker-build-wave6-targeted-py.py"), "--tracks", "A", "--out-dir", str(tmp_dir)],
                cwd=str(_REPO_ROOT),
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertEqual(py_res.returncode, 0, py_res.stderr + py_res.stdout)
            py_rows = [json.loads(l) for l in (tmp_dir / "py-tasks.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
            self.assertGreaterEqual(len(py_rows), 30)
            for r in py_rows:
                self.assertEqual(r["split"], "train")
                self.assertTrue(r["metadata"]["replayVerified2x"])


if __name__ == "__main__":
    unittest.main()
