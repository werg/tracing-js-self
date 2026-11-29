"""Unit & integration tests for Wave 11A: C++20 (g++ -std=c++20) and Bash/AWK/jq
native execution, semantic tracers, multi-file code.load (incl. outline/imports),
stateful world diffs, batched parallel reads, live bridge roundtrip, and runner/metrics.
"""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import unittest

REPO_ROOT = Path(__file__).resolve().parents[2]
TRAINING_DIR = str(REPO_ROOT / "training")
if TRAINING_DIR not in sys.path:
    sys.path.insert(0, TRAINING_DIR)

from tinker_js.metrics import EVAL_BUCKETS, task_eval_bucket
from tinker_js.runner import Bridge
from tinker_multilang.codebase import serve_multilang_code_load
from tinker_multilang.execution import (
    MULTILANG_LANGUAGES,
    TINKER_MULTILANG_EXECUTION_SCHEMA,
    audit_multilang_supervision,
    create_multilang_session,
    export_multilang_example,
    is_multilang_language,
    prepare_multilang_task,
)
from tinker_py.execution import _audit_causal_prefix_pair, assistant_thinking_text


class CppExecutionTests(unittest.TestCase):
    def test_cpp_raii_destructor_order_references_and_exceptions(self) -> None:
        task = {
            "id": "cpp-test-raii-0",
            "family": "cpp-test-raii",
            "language": "cpp",
            "entry": "run",
            "source": r"""#include <stdexcept>
#include <string>
#include <vector>

struct Guard {
    std::string tag;
    std::vector<std::string>& log;
    Guard(std::string t, std::vector<std::string>& l) : tag(std::move(t)), log(l) {
        log.push_back("+" + tag);
    }
    ~Guard() {
        log.push_back("-" + tag);
    }
};

std::string run(std::vector<std::string>& events, int trigger) {
    Guard outer("outer", events);
    try {
        Guard inner("inner", events);
        if (trigger > 0) {
            throw std::runtime_error("boom");
        }
        return "clean";
    } catch (const std::runtime_error& e) {
        events.push_back(std::string("caught:") + e.what());
        return "recovered";
    }
}
""",
            "args": [[], 1],
        }
        exp = export_multilang_example(task, trace_format="compact", reasoning_channel="thinking")
        self.assertEqual(exp["schema"], TINKER_MULTILANG_EXECUTION_SCHEMA)
        self.assertTrue(exp["metadata"]["native2xVerified"])
        self.assertTrue(exp["metadata"]["traceParityVerified"])
        self.assertEqual(exp["task"]["expectedOutcome"]["kind"], "return")
        self.assertEqual(exp["task"]["expectedOutcome"]["value"], "recovered")
        # inner destructor MUST run before catch block, outer destructor runs when run() exits!
        self.assertEqual(
            exp["task"]["expectedOutcome"]["arguments"][0],
            ["+outer", "+inner", "-inner", "caught:boom", "-outer"],
        )
        thinking = assistant_thinking_text(exp["messages"][-1])
        self.assertIn("call run", thinking)
        self.assertIn("dtor Guard::~Guard", thinking)
        self.assertIn("catch", thinking)
        self.assertNotIn("__tinker_rt", thinking)

    def test_cpp_uncaught_exception_preserves_ref_mutation(self) -> None:
        task = {
            "id": "cpp-test-throw-0",
            "family": "cpp-test-throw",
            "language": "cpp",
            "entry": "run",
            "source": r"""#include <stdexcept>
#include <vector>

int run(std::vector<int>& nums, int idx) {
    nums.push_back(99);
    if (idx < 0 || idx >= static_cast<int>(nums.size())) {
        throw std::out_of_range("index out of bounds");
    }
    return nums[static_cast<size_t>(idx)];
}
""",
            "args": [[10, 20], 9],
        }
        exp = export_multilang_example(task, trace_format="compact")
        self.assertEqual(exp["task"]["expectedOutcome"]["kind"], "throw")
        self.assertEqual(exp["task"]["expectedOutcome"]["arguments"][0], [10, 20, 99])
        self.assertEqual(exp["task"]["expectedOutcome"]["value"]["name"], "std::out_of_range")
        self.assertIn("index out of bounds", exp["task"]["expectedOutcome"]["value"]["message"])

    def test_cpp_variant_optional_templates_and_digit_separators(self) -> None:
        task = {
            "id": "cpp-test-variant-0",
            "family": "cpp-test-variant",
            "language": "cpp",
            "entry": "run",
            "source": r"""#include <concepts>
#include <optional>
#include <string>
#include <variant>
#include <vector>

template <std::integral T>
constexpr T clamp_big(T v) {
    return v > 1'000 ? 1'000 : v;
}

using Token = std::variant<int, std::string>;

std::optional<int> run(const std::vector<int>& xs, const std::string& mode) {
    if (xs.empty()) {
        return std::nullopt;
    }
    std::vector<Token> toks;
    for (int x : xs) {
        toks.emplace_back(clamp_big(x));
    }
    toks.emplace_back(mode);
    int acc = 0;
    for (const auto& t : toks) {
        if (std::holds_alternative<int>(t)) {
            acc += std::get<int>(t);
        } else {
            acc += static_cast<int>(std::get<std::string>(t).size());
        }
    }
    return acc;
}
""",
            "args": [[500, 1500, 20], "sum"],
        }
        exp = export_multilang_example(task, trace_format="compact")
        # 500 + 1000 + 20 + len("sum") = 1523
        self.assertEqual(exp["task"]["expectedOutcome"]["value"], 1523)

    def test_cpp_multifile_hpp_cpp_code_load_outline_imports_and_cli(self) -> None:
        files = {
            "include/pricing.hpp": r"""#ifndef PRICING_HPP
#define PRICING_HPP
#include <vector>

namespace billing {
struct LineItem {
    int qty;
    int cents;
};
int subtotal(const std::vector<LineItem>& items);
} // namespace billing
#endif
""",
            "src/pricing.cpp": r"""#include "include/pricing.hpp"

namespace billing {
int subtotal(const std::vector<LineItem>& items) {
    int total = 0;
    for (const auto& it : items) {
        total += it.qty * it.cents;
    }
    return total;
}
} // namespace billing
""",
            "src/main.cpp": r"""#include "include/pricing.hpp"
#include <iostream>
#include <sstream>
#include <string>
#include <vector>

int main(int argc, char** argv) {
    int discount = argc > 1 ? std::stoi(argv[1]) : 0;
    std::vector<billing::LineItem> items;
    std::string line;
    while (std::getline(std::cin, line)) {
        if (line.empty()) continue;
        std::istringstream iss(line);
        int q = 0, c = 0;
        if (iss >> q >> c) {
            items.push_back({q, c});
        }
    }
    int sub = billing::subtotal(items);
    int net = sub - discount;
    if (net < 0) net = 0;
    std::cout << "sub=" << sub << " net=" << net << "\n";
    return 0;
}
""",
        }
        # Test code.load modes: outline, imports, symbol, file
        out_res = serve_multilang_code_load(
            files,
            [
                {"path": "include/pricing.hpp", "mode": "outline"},
                {"path": "src/main.cpp", "mode": "imports"},
                {"path": "src/pricing.cpp", "symbol": "subtotal"},
            ],
            language="cpp",
        )
        self.assertEqual(len(out_res), 3)
        self.assertEqual(out_res[0]["mode"], "outline")
        self.assertTrue(any(e["name"] == "LineItem" for e in out_res[0]["entries"]))
        self.assertEqual(out_res[1]["mode"], "imports")
        self.assertTrue(any(imp.get("resolved_path") == "include/pricing.hpp" for imp in out_res[1]["imports"]))
        self.assertEqual(out_res[2]["mode"], "symbol")
        self.assertIn("total += it.qty * it.cents;", out_res[2]["content"])

        task = {
            "id": "cpp-test-mf-cli-0",
            "family": "cpp-test-mf-cli",
            "language": "cpp",
            "executionKind": "cli",
            "files": files,
            "entryFile": "src/main.cpp",
            "argv": ["50"],
            "stdin": "2 120\n3 40\n",
        }
        exp = export_multilang_example(task, trace_format="compact")
        self.assertTrue(exp["metadata"]["multifile"])
        self.assertTrue(exp["metadata"]["native2xVerified"])
        self.assertTrue(exp["metadata"]["traceParityVerified"])
        self.assertEqual(exp["task"]["expectedCli"], {"exitCode": 0, "stdout": "sub=360 net=310\n", "stderr": ""})

    def test_cpp_stateful_host_io_batched_reads_and_identical_prompt_pair(self) -> None:
        src = r"""#include "host.hpp"
#include <string>

std::string run(const std::string& service) {
    auto env_name = host::env_get("DEPLOY_ENV").value_or("dev");
    auto cfg = host::fs_read_text("/etc/" + service + ".cfg").value_or("mode=off");
    auto resp = host::http_get("https://api.internal/status/" + service);
    std::string out = env_name + "|" + cfg + "|" + std::to_string(resp.status) + "|" + resp.body;
    host::fs_write_text("/var/out/" + service + ".txt", out);
    host::kv_set("last:" + service, out);
    return out;
}
"""
        t_a = {
            "id": "cpp-stateful-pair-a",
            "family": "cpp-stateful-pair",
            "language": "cpp",
            "entry": "run",
            "source": src,
            "args": ["auth"],
            "worldMode": "stateful",
            "batchCommutativeReads": True,
            "initialWorld": {
                "env": {"DEPLOY_ENV": "prod"},
                "fs": {"/etc/auth.cfg": "mode=strict"},
                "kv": {},
            },
            "fixture": {
                "calls": [
                    {
                        "operation": "http.request",
                        "arguments": [{"method": "GET", "url": "https://api.internal/status/auth"}],
                        "status": "fulfilled",
                        "result": {"status": 200, "body": "healthy"},
                    }
                ]
            },
        }
        t_b = {
            **t_a,
            "id": "cpp-stateful-pair-b",
            "initialWorld": {
                "env": {"DEPLOY_ENV": "staging"},
                "fs": {"/etc/auth.cfg": "mode=permissive"},
                "kv": {},
            },
            "fixture": {
                "calls": [
                    {
                        "operation": "http.request",
                        "arguments": [{"method": "GET", "url": "https://api.internal/status/auth"}],
                        "status": "fulfilled",
                        "result": {"status": 503, "body": "degraded"},
                    }
                ]
            },
        }
        exp_a = export_multilang_example(t_a, trace_format="compact")
        exp_b = export_multilang_example(t_b, trace_format="compact")
        self.assertEqual(exp_a["task"]["expectedOutcome"]["value"], "prod|mode=strict|200|healthy")
        self.assertEqual(exp_b["task"]["expectedOutcome"]["value"], "staging|mode=permissive|503|degraded")
        # First assistant turn should batch all 3 commutative reads (env.get, fs.readText, http.request GET)
        first_asst = next(m for m in exp_a["messages"] if m.get("role") == "assistant")
        self.assertEqual(len(first_asst.get("tool_calls") or []), 3)
        # Strict causal prefix check on identical-prompt pair!
        causal = _audit_causal_prefix_pair(exp_a["messages"], exp_b["messages"])
        self.assertTrue(causal["passed"], f"Causal prefix check failed: {causal}")
        self.assertTrue(causal["testedDivergence"])


class BashAwkJqExecutionTests(unittest.TestCase):
    def test_bash_awk_jq_pipeline_and_trace_parity(self) -> None:
        task = {
            "id": "bash-test-pipe-0",
            "family": "bash-test-pipe",
            "language": "bash",
            "executionKind": "cli",
            "source": r"""#!/usr/bin/env bash
set -euo pipefail
min_amt="${1:-0}"
jq -r --argjson m "$min_amt" '.[] | select(.amount >= $m) | "\(.dept)\t\(.amount)"' \
  | awk -F'\t' '{sum[$1]+=$2; cnt[$1]++} END {for (d in sum) printf "%s:%d:%d\n", d, cnt[d], sum[d]}' \
  | sort
""",
            "argv": ["50"],
            "stdin": '[{"dept":"eng","amount":120},{"dept":"ops","amount":30},{"dept":"eng","amount":80},{"dept":"ops","amount":95}]\n',
        }
        exp = export_multilang_example(task, trace_format="compact", reasoning_channel="thinking")
        self.assertTrue(exp["metadata"]["native2xVerified"])
        self.assertTrue(exp["metadata"]["traceParityVerified"])
        self.assertEqual(
            exp["task"]["expectedCli"],
            {"exitCode": 0, "stdout": "eng:2:200\nops:1:95\n", "stderr": ""},
        )
        thinking = assistant_thinking_text(exp["messages"][-1])
        self.assertTrue(len(thinking) > 0)
        self.assertNotIn("__tinker_tr_", thinking)
        self.assertNotIn("TINKER_TRACE_FD", thinking)

    def test_bash_pipefail_and_pipestatus_preserved_under_tracer(self) -> None:
        src = r"""#!/usr/bin/env bash
false | true | (exit 7) | true
echo "ps=${PIPESTATUS[*]}"
set -o pipefail
if false | true; then
  echo "branch=ok"
else
  echo "branch=fail rc=$?"
fi
"""
        exp = export_multilang_example(
            {"id": "bash-test-ps-0", "family": "bash-test-ps", "language": "bash", "source": src},
            trace_format="compact",
        )
        self.assertEqual(exp["task"]["expectedCli"]["exitCode"], 0)
        self.assertEqual(exp["task"]["expectedCli"]["stdout"], "ps=1 0 7 0\nbranch=fail rc=1\n")

    def test_bash_multifile_source_and_code_load_outline_imports(self) -> None:
        files = {
            "lib/calc.sh": r"""#!/usr/bin/env bash
TAX_RATE=10

calc_total() {
  local base="$1"
  echo $(( base + (base * TAX_RATE) / 100 ))
}
""",
            "main.sh": r"""#!/usr/bin/env bash
set -euo pipefail
source "$(dirname "$0")/lib/calc.sh"
for n in "$@"; do
  echo "${n}=>$(calc_total "$n")"
done
""",
        }
        cl = serve_multilang_code_load(
            files,
            [
                {"path": "lib/calc.sh", "mode": "outline"},
                {"path": "main.sh", "mode": "imports"},
                {"path": "lib/calc.sh", "symbol": "calc_total"},
            ],
            language="bash",
        )
        self.assertEqual(cl[0]["mode"], "outline")
        self.assertTrue(any(e["name"] == "calc_total" for e in cl[0]["entries"]))
        self.assertEqual(cl[1]["mode"], "imports")
        self.assertTrue(any(i.get("resolved_path") == "lib/calc.sh" for i in cl[1]["imports"]))
        self.assertEqual(cl[2]["mode"], "symbol")
        self.assertIn("calc_total()", cl[2]["content"])

        exp = export_multilang_example(
            {
                "id": "bash-test-mf-0",
                "family": "bash-test-mf",
                "language": "bash",
                "files": files,
                "entryFile": "main.sh",
                "argv": ["100", "250"],
            },
            trace_format="compact",
        )
        self.assertTrue(exp["metadata"]["multifile"])
        self.assertEqual(exp["task"]["expectedCli"]["stdout"], "100=>110\n250=>275\n")

    def test_bash_stateful_world_diff_unlink_and_identical_prompt_pair(self) -> None:
        src = r"""#!/usr/bin/env bash
set -euo pipefail
mkdir -p out
jq --arg tag "$RELEASE_TAG" '{tag: $tag, active: [.items[] | select(.enabled) | .name]}' data/config.json > out/active.json
rm -f data/stale.tmp
jq -r '.active | join(",")' out/active.json
"""
        t_a = {
            "id": "bash-stateful-pair-a",
            "family": "bash-stateful-pair",
            "language": "bash",
            "worldMode": "stateful",
            "batchCommutativeReads": True,
            "source": src,
            "initialWorld": {
                "env": {"RELEASE_TAG": "v1.0"},
                "fs": {
                    "data/config.json": '{"items":[{"name":"alpha","enabled":true},{"name":"beta","enabled":false}]}',
                    "data/stale.tmp": "old",
                },
            },
        }
        t_b = {
            **t_a,
            "id": "bash-stateful-pair-b",
            "initialWorld": {
                "env": {"RELEASE_TAG": "v2.1"},
                "fs": {
                    "data/config.json": '{"items":[{"name":"alpha","enabled":false},{"name":"gamma","enabled":true}]}',
                    "data/stale.tmp": "old2",
                },
            },
        }
        exp_a = export_multilang_example(t_a, trace_format="compact")
        exp_b = export_multilang_example(t_b, trace_format="compact")
        self.assertEqual(exp_a["task"]["expectedCli"]["stdout"], "alpha\n")
        self.assertEqual(exp_b["task"]["expectedCli"]["stdout"], "gamma\n")
        self.assertIn("out/active.json", exp_a["task"]["expectedFinalWorld"]["fs"])
        self.assertNotIn("data/stale.tmp", exp_a["task"]["expectedFinalWorld"]["fs"])
        # Identical-prompt causal check!
        causal = _audit_causal_prefix_pair(exp_a["messages"], exp_b["messages"])
        self.assertTrue(causal["passed"], f"Bash stateful causal prefix failed: {causal}")
        self.assertTrue(causal["testedDivergence"])

        # Verify session rejects missing fs.unlink or wrong file content
        prepared_a = prepare_multilang_task(exp_a["task"], trace_format="actions-only", verify_native=False)
        sess = create_multilang_session(prepared_a)
        res = sess.step('```json\n{"kind":"cli","exitCode":0,"stdout":"alpha\\n","stderr":""}\n```')
        self.assertTrue(res["done"])
        self.assertFalse(res["grade"]["success"])
        self.assertEqual(res["grade"]["failureCategory"], "world-state-mismatch")
        sess.close()


class Wave11BridgeRunnerMetricsTests(unittest.TestCase):
    def test_bridge_roundtrip_runner_routing_and_metrics_buckets(self) -> None:
        self.assertIn("cpp", MULTILANG_LANGUAGES)
        self.assertIn("bash", MULTILANG_LANGUAGES)
        self.assertTrue(is_multilang_language("cpp"))
        self.assertTrue(is_multilang_language("bash"))
        self.assertIn("cpp", EVAL_BUCKETS)
        self.assertIn("bash", EVAL_BUCKETS)
        self.assertEqual(task_eval_bucket({"id": "cpp-foo-0", "language": "cpp"}), "cpp")
        self.assertEqual(task_eval_bucket({"id": "bash-foo-0", "language": "bash"}), "bash")
        self.assertEqual(
            task_eval_bucket({"id": "py-shell-exec-0", "language": "py", "features": ["shell"]}),
            "python",
        )
        self.assertTrue(Bridge._is_py_task({"language": "cpp"}))
        self.assertTrue(Bridge._is_py_task({"language": "bash"}))

        proc = subprocess.Popen(
            [sys.executable, str(REPO_ROOT / "tools" / "tinker-execution-py.py")],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        assert proc.stdin is not None and proc.stdout is not None
        seq = 0

        def call_bridge(op: str, **payload: object) -> dict:
            nonlocal seq
            seq += 1
            proc.stdin.write(json.dumps({"id": seq, "op": op, **payload}) + "\n")
            proc.stdin.flush()
            resp = json.loads(proc.stdout.readline())
            self.assertTrue(resp["ok"], f"Bridge op {op} failed: {resp}")
            return resp["result"]

        try:
            h_cpp = call_bridge("health", language="cpp")
            self.assertEqual(h_cpp["schema"], TINKER_MULTILANG_EXECUTION_SCHEMA)
            self.assertIn("cpp", h_cpp["languages"])
            self.assertIn("bash", h_cpp["languages"])

            cpp_task = {
                "id": "cpp-bridge-0",
                "family": "cpp-bridge",
                "language": "cpp",
                "entry": "run",
                "source": "#include <vector>\nint run(std::vector<int>& xs) { int s=0; for (int& x : xs) { x*=2; s+=x; } return s; }\n",
                "args": [[3, 5, 7]],
            }
            bash_task = {
                "id": "bash-bridge-0",
                "family": "bash-bridge",
                "language": "bash",
                "source": "#!/usr/bin/env bash\nset -euo pipefail\nawk '{s+=$1} END {print s}'\n",
                "stdin": "10\n25\n7\n",
            }
            exported = []
            for t in (cpp_task, bash_task):
                exp = call_bridge("export", task=t, traceFormat="compact", reasoningChannel="thinking")
                exported.append(exp)
                st = call_bridge("start", task=exp["task"])
                sid = st["sessionId"]
                init_len = len(st["messages"])
                for msg in exp["messages"][init_len:]:
                    if msg.get("role") == "assistant":
                        step_res = call_bridge("step", sessionId=sid, action=msg)
                        if step_res["done"]:
                            self.assertTrue(step_res["grade"]["success"])
                gr = call_bridge("grade", sessionId=sid)
                self.assertTrue(gr["success"])
                call_bridge("close", sessionId=sid)

            aud = audit_multilang_supervision(exported, {"formats": ["compact", "actions-only"], "samplePerFeature": 2})
            self.assertTrue(aud["valid"])
            self.assertTrue(aud["allReplayed"])
        finally:
            proc.stdin.close()
            proc.stdout.close()
            if proc.stderr:
                proc.stderr.close()
            proc.wait(timeout=10)


if __name__ == "__main__":
    unittest.main()
