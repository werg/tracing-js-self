"""Smoke & contract tests for the Wave 4 CLI / Stateful-World / >120f Code-Search builders."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import subprocess
import unittest

_REPO_ROOT = Path(__file__).resolve().parents[2]
_PY_BUILDER_PATH = _REPO_ROOT / "tools" / "tinker-build-wave4-cli-stateful-py.py"
_JS_BUILDER_PATH = _REPO_ROOT / "tools" / "tinker-build-wave4-cli-stateful-js.mjs"


def _load_py_builder():
    spec = importlib.util.spec_from_file_location("wave4_py_builder", _PY_BUILDER_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class Wave4BuildersContractTests(unittest.TestCase):
    def test_js_builder_syntax_valid(self) -> None:
        proc = subprocess.run(
            ["node", "--check", str(_JS_BUILDER_PATH)],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_py_builder_live_cli_and_stateful_and_zero_leakage(self) -> None:
        mod = _load_py_builder()

        # 1. Verify Track A CLI live row generation + 2x session replay
        cli_row = mod._build_verified_live_row(
            task_id="test-w4py-cli-smoke",
            family="test-w4py-cli-smoke",
            track="track_a_cli",
            split_component="test-w4py-cli-smoke",
            source=(
                "import sys\n"
                "def main(argv):\n"
                "    val = fs.read_text('/in.txt').strip()\n"
                "    out = f'{argv[0]}:{val}:{sys.stdin.read().strip()}\\n'\n"
                "    fs.write_text('/out.txt', out)\n"
                "    sys.stdout.write(out)\n"
                "    return 0\n"
            ),
            entry="main",
            execution_kind="cli",
            argv=["tool", "--tag"],
            stdin_text="hello\n",
            world_mode="stateful",
            initial_world={"fs": {"/in.txt": "world\n"}},
        )
        self.assertTrue(mod._is_preexported_row(cli_row))
        self.assertEqual(cli_row["task"]["executionKind"], "cli")
        self.assertEqual(cli_row["task"]["expectedCli"]["exitCode"], 0)
        self.assertEqual(cli_row["task"]["expectedCli"]["stdout"], "--tag:world:hello\n")
        self.assertEqual(cli_row["task"]["expectedFinalWorld"]["fs"]["/out.txt"], "--tag:world:hello\n")
        self.assertLessEqual(cli_row["metadata"]["initialPromptTokens"], mod.MAX_INITIAL_PROMPT_TOKENS)

        # 2. Verify Track B Stateful Virtual World live row + hybrid http.request
        sw_row = mod._build_verified_live_row(
            task_id="test-w4py-sw-smoke",
            family="test-w4py-sw-smoke",
            track="track_b_stateful_world",
            split_component="test-w4py-sw-smoke",
            source=(
                "def run():\n"
                "    url = env.get('API')\n"
                "    resp = http.request('POST', url, {'X-K': '1'}, fs.read_text('/a.txt'))\n"
                "    fs.rename('/a.txt', '/done/a.txt')\n"
                "    kv.set('status', resp['status'])\n"
                "    return {'code': resp['status']}\n"
            ),
            entry="run",
            args=[],
            world_mode="stateful",
            initial_world={"fs": {"/a.txt": "payload"}, "kv": {}, "env": {"API": "https://api.test/x"}},
            http_handlers=[{"status": "fulfilled", "result": {"status": 200, "url": "https://api.test/x", "headers": {}, "body": "ok"}}],
        )
        self.assertTrue(mod._is_preexported_row(sw_row))
        self.assertEqual(sw_row["task"]["worldMode"], "stateful")
        self.assertEqual(sw_row["task"]["expectedFinalWorld"]["fs"], {"/done/a.txt": "payload"})
        self.assertEqual(sw_row["task"]["expectedFinalWorld"]["kv"], {"status": 200})

        # 3. Verify Track C >120-file repo triggers adaptive manifest + code.list + code.search + code.load
        big_files = {
            "pkg/__init__.py": "",
            "pkg/core/calc.py": "def double_plus_one(x):\n    return x * 2 + 1\n",
            "wave4_entry.py": "from pkg.core.calc import double_plus_one\n\ndef run(x):\n    return double_plus_one(x)\n",
        }
        for i in range(130):
            big_files[f"pkg/sub_{i % 10:02d}/m_{i:03d}.py"] = f"VAL_{i} = {i}\n"
        c_row = mod._build_track_c_py_row(
            task_id="test-w4py-search-smoke",
            family="test-w4py-search-smoke",
            repo_name="synthetic-test-repo",
            files=big_files,
            entry_file="wave4_entry.py",
            entry="run",
            args=[20],
            list_req={"prefix": "pkg/core/", "glob": "*.py", "includeSymbols": True},
            search_req={"query": "def double_plus_one", "pathPrefix": "pkg/", "maxResults": 5},
        )
        self.assertTrue(mod._is_preexported_row(c_row))
        self.assertGreater(c_row["metadata"]["fileCount"], 120)
        self.assertTrue(c_row["metadata"]["adaptiveManifest"])
        used_tools = {
            tc["function"]["name"]
            for m in c_row["messages"]
            if m.get("role") == "assistant" and isinstance(m.get("tool_calls"), list)
            for tc in m["tool_calls"]
        }
        self.assertTrue({"code.list", "code.search", "code.load"} <= used_tools)

        # 4. Verify zero-leakage detector flags overlaps and passes clean rows
        forbidden = {
            "id": {"forbidden-id"},
            "family": {"forbidden-fam"},
            "sourceHash": set(),
            "split_component": set(),
            "repo": {"forbidden-repo"},
        }
        self.assertTrue(mod.run_zero_leakage_check([cli_row, sw_row, c_row], forbidden)["passed"])
        leaked = {**cli_row, "id": "forbidden-id"}
        self.assertFalse(mod.run_zero_leakage_check([leaked], forbidden)["passed"])


if __name__ == "__main__":
    unittest.main()
