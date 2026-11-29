"""Unit and live-execution smoke tests for Wave 12C:
- Native Perl runtime (`language: "perl"`) + built-in `Devel::TinkerTrace` (`DB::DB`) semantic tracer
- Multi-file `.pm` indexing (`code.load` modes: `imports`, `outline`, `symbol`, `range`, `file`)
- Stateful Host I/O (`Host::*`) with batched parallel commutative reads & causal prefix invariance
- CLI mode (`@ARGV`, `STDIN`, `STDOUT`, `STDERR`, `exitCode`) with 100% stdout/stderr purity under `DB::DB`
- Bridge wiring (`tools/tinker-execution-py.py`, `tinker_js.runner.Bridge`, `tinker_js.metrics.task_eval_bucket`)
- Wave 12C Perl builder specs and merger/auditor helpers
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import unittest

_REPO_ROOT = Path(__file__).resolve().parents[2]
_TRAINING_DIR = str(_REPO_ROOT / "training")
if _TRAINING_DIR not in sys.path:
    sys.path.insert(0, _TRAINING_DIR)

from tinker_js.metrics import EVAL_BUCKETS, task_eval_bucket  # noqa: E402
from tinker_js.runner import Bridge  # noqa: E402
from tinker_multilang import (  # noqa: E402
    MULTILANG_LANGUAGES,
    create_multilang_session,
    export_multilang_example,
    is_multilang_language,
    prepare_multilang_task,
)
from tinker_multilang.codebase import (  # noqa: E402
    build_multilang_imports,
    build_multilang_outline,
    serve_multilang_code_load,
)
from tinker_py.execution import _audit_causal_prefix_pair  # noqa: E402

BRIDGE_PY = _REPO_ROOT / "tools/tinker-execution-py.py"


def test_perl_registered_across_runtime_runner_and_metrics() -> None:
    assert "perl" in MULTILANG_LANGUAGES
    assert is_multilang_language("perl")
    assert "perl" in EVAL_BUCKETS
    assert task_eval_bucket({"language": "perl", "id": "perl-ctx-1"}) == "perl"
    assert task_eval_bucket({"task": {"language": "perl", "id": "x"}}) == "perl"
    assert Bridge._is_py_task({"language": "perl"})
    assert Bridge._is_py_task({"task": {"language": "perl"}})


def test_perl_function_context_regex_eval_and_db_trace_parity() -> None:
    task = {
        "id": "unit-perl-fn-1",
        "family": "unit-perl-fn",
        "language": "perl",
        "entry": "run",
        "args": [["alpha=12", "invalid", "beta=7"]],
        "source": """use strict;
use warnings;
sub ctx_probe {
    my ($v) = @_;
    return wantarray ? ("list", $v) : "scalar:$v";
}
sub run {
    my ($items) = @_;
    my @out;
    for my $item (@$items) {
        if ($item =~ /^([a-z]+)=(\\d+)$/) {
            push @out, "$1:" . ($2 * 2);
        } else {
            eval { die "bad:$item\\n" };
            if ($@) {
                my $e = $@;
                chomp $e;
                push @out, "err:$e";
            }
        }
    }
    push @$items, "TAIL";
    my @l = ctx_probe("k");
    my $s = ctx_probe("k");
    return { out => \\@out, list => \\@l, scalar => $s };
}
1;
""",
    }
    exported = export_multilang_example(task, trace_format="compact", reasoning_channel="thinking")
    assert exported["metadata"]["native2xVerified"] is True
    assert exported["metadata"]["traceParityVerified"] is True
    assert exported["metadata"]["traceRenderer"] == "native-perl-db-semantic-compact"
    eo = exported["task"]["expectedOutcome"]
    assert eo["kind"] == "return"
    assert eo["arguments"] == [["alpha=12", "invalid", "beta=7", "TAIL"]]
    assert eo["value"] == {
        "out": ["alpha:24", "err:bad:invalid", "beta:14"],
        "list": ["list", "k"],
        "scalar": "scalar:k",
    }

    # Verify DB::DB semantic checkpoints are present and free of internal tracer symbols
    asst = [m for m in exported["messages"] if m["role"] == "assistant"][-1]
    thinking = asst["content"][0]["thinking"]
    assert "call main::ctx_probe" in thinking
    assert "regex $1=alpha $2=12" in thinking
    assert "catch eval: bad:invalid" in thinking
    for forbidden in ("Devel::TinkerTrace", "TINKER_TRACE_FILE", "__tinker_perl_harness"):
        assert forbidden not in thinking


def test_perl_uncaught_die_and_dynamic_local_vs_my() -> None:
    throw_task = {
        "id": "unit-perl-throw",
        "family": "unit-perl-throw",
        "language": "perl",
        "entry": "run",
        "args": [0],
        "source": """use strict;
use warnings;
sub run {
    my ($d) = @_;
    die "zero_divisor" if $d == 0;
    return int(100 / $d);
}
1;
""",
    }
    ex_throw = export_multilang_example(throw_task)
    assert ex_throw["task"]["expectedOutcome"]["kind"] == "throw"
    assert ex_throw["task"]["expectedOutcome"]["value"]["name"] == "PerlError"
    assert "zero_divisor" in ex_throw["task"]["expectedOutcome"]["value"]["message"]

    src_tmpl = """use strict;
use warnings;
our $RATE = 10;
sub fee { my ($x) = @_; return int(($x * $RATE) / 100); }
sub run {
    my ($x) = @_;
    my $inside;
    {
        __KW__ $RATE = 30;
        $inside = fee($x);
    }
    return { inside => $inside, after => fee($x) };
}
1;
"""
    ex_local = export_multilang_example({
        "id": "unit-perl-local",
        "family": "unit-perl-scope",
        "language": "perl",
        "entry": "run",
        "args": [200],
        "source": src_tmpl.replace("__KW__", "local"),
    })
    ex_my = export_multilang_example({
        "id": "unit-perl-my",
        "family": "unit-perl-scope",
        "language": "perl",
        "entry": "run",
        "args": [200],
        "source": src_tmpl.replace("__KW__", "my"),
    })
    assert ex_local["task"]["expectedOutcome"]["value"] == {"inside": 60, "after": 20}
    assert ex_my["task"]["expectedOutcome"]["value"] == {"inside": 20, "after": 20}


def test_perl_multifile_pm_code_load_and_stateful_batched_io_pair() -> None:
    files = {
        "main.pl": """use strict;
use warnings;
use Pricing::Rules;

sub run {
    my ($base) = @_;
    my $mode = Host::env_get("PRICE_MODE") // "std";
    my $cfg = Host::fs_read_text("rates.ini");
    my $bonus = Host::kv_get("bonus") // 0;
    my $resp = Host::http_get("https://pricing.internal/rate");
    my $remote = ($resp->{body} =~ /add=(\\d+)/) ? ($1 + 0) : 0;
    my $total = Pricing::Rules::calc($base, $mode, $cfg, $bonus + $remote);
    Host::fs_write_text("receipt.txt", "total=$total\\n");
    Host::kv_set("last_total", $total);
    return { mode => $mode, total => $total };
}
1;
""",
        "lib/Pricing/Rules.pm": """package Pricing::Rules;
use strict;
use warnings;

sub calc {
    my ($base, $mode, $cfg, $extra) = @_;
    my ($mult) = ($cfg =~ /mult=(\\d+)/);
    $mult ||= 1;
    return ($mode eq "vip" ? $base * $mult : $base) + $extra;
}
1;
""",
    }
    # Check codebase indexer modes directly
    imp = build_multilang_imports(files, files["main.pl"], "main.pl", language="perl")
    assert any(i.get("resolved_path") == "lib/Pricing/Rules.pm" for i in imp["imports"])
    outl = build_multilang_outline(files["lib/Pricing/Rules.pm"], "lib/Pricing/Rules.pm", language="perl")
    assert any(e["name"] == "calc" and e["kind"] == "sub" for e in outl["entries"])
    sym_res = serve_multilang_code_load(files, [{"path": "lib/Pricing/Rules.pm", "symbol": "calc"}], language="perl")
    assert sym_res[0]["mode"] == "symbol" and "sub calc" in sym_res[0]["content"]

    def make_io(mode_val: str, tid: str) -> dict:
        return {
            "id": tid,
            "family": "unit-perl-io-pair",
            "language": "perl",
            "entryFile": "main.pl",
            "entry": "run",
            "files": files,
            "codeLoadPlan": [
                {"path": "main.pl", "mode": "imports"},
                {"path": "lib/Pricing/Rules.pm", "mode": "outline"},
                {"path": "lib/Pricing/Rules.pm"},
            ],
            "args": [10],
            "worldMode": "stateful",
            "batchCommutativeReads": True,
            "initialWorld": {
                "env": {"PRICE_MODE": mode_val},
                "fs": {"rates.ini": "mult=3\n"},
                "kv": {"bonus": 5},
            },
            "fixture": {
                "calls": [
                    {
                        "operation": "http.request",
                        "arguments": [{"method": "GET", "url": "https://pricing.internal/rate"}],
                        "status": "fulfilled",
                        "result": {"status": 200, "body": "add=2"},
                    }
                ]
            },
        }

    ex_a = export_multilang_example(make_io("vip", "unit-perl-io-a"))
    ex_b = export_multilang_example(make_io("std", "unit-perl-io-b"))
    assert ex_a["task"]["expectedOutcome"]["value"] == {"mode": "vip", "total": 37}
    assert ex_b["task"]["expectedOutcome"]["value"] == {"mode": "std", "total": 17}
    assert ex_a["task"]["expectedFinalWorld"]["kv"]["last_total"] == 37
    assert ex_b["task"]["expectedFinalWorld"]["kv"]["last_total"] == 17

    # Verify batched parallel reads (4 commutative reads in one turn: env.get, fs.readText, kv.get, http.request)
    tool_turns = [len(m["tool_calls"]) for m in ex_a["messages"] if m["role"] == "assistant" and m.get("tool_calls")]
    assert 4 in tool_turns

    # Identical initial prompt + zero future leakage causal prefix audit
    assert ex_a["messages"][:3] == ex_b["messages"][:3]
    ca = _audit_causal_prefix_pair(ex_a["messages"], ex_b["messages"])
    assert ca["testedDivergence"] is True


def test_perl_cli_mode_and_live_bridge_replay() -> None:
    task = {
        "id": "unit-perl-cli",
        "family": "unit-perl-cli",
        "language": "perl",
        "executionKind": "cli",
        "argv": ["--sum"],
        "stdin": "a:10\nb:25\nbad\n",
        "source": """use strict;
use warnings;
my $total = 0;
my $bad = 0;
while (my $line = <STDIN>) {
    chomp $line;
    if ($line =~ /^([a-z]+):(\\d+)$/) {
        $total += $2;
    } else {
        $bad++;
        warn "skip:$line\\n";
    }
}
print "TOTAL=$total\\n";
exit($bad > 0 ? 1 : 0);
""",
    }
    exported = export_multilang_example(task)
    ec = exported["task"]["expectedCli"]
    assert ec == {"exitCode": 1, "stdout": "TOTAL=35\n", "stderr": "skip:bad\n"}
    assert exported["metadata"]["traceParityVerified"] is True

    # Live bridge health + start/step/grade replay
    reqs = [
        {"id": 1, "op": "health", "language": "perl"},
        {"id": 2, "op": "start", "task": exported["task"]},
    ]
    proc = subprocess.Popen(
        [sys.executable, str(BRIDGE_PY)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    assert proc.stdin is not None and proc.stdout is not None
    try:
        def rpc(obj: dict) -> dict:
            proc.stdin.write(json.dumps(obj) + "\n")
            proc.stdin.flush()
            resp = json.loads(proc.stdout.readline())
            assert resp["ok"], f"Bridge error: {resp}"
            return resp["result"]

        health = rpc(reqs[0])
        assert "perl" in health["languages"]
        start = rpc(reqs[1])
        sid = start["sessionId"]
        asst_msgs = [m for m in exported["messages"] if m["role"] == "assistant"]
        step = rpc({"op": "step", "sessionId": sid, "action": asst_msgs[0], "generatedTokens": 20})
        assert step["done"] is True
        assert step["grade"]["success"] is True
        rpc({"op": "close", "sessionId": sid})
    finally:
        proc.stdin.close()
        proc.wait(timeout=10)


def test_wave12c_perl_builder_quotas() -> None:
    builder_path = _REPO_ROOT / "tools/tinker-build-wave12c-perl.py"
    spec = importlib.util.spec_from_file_location("w12c_perl_builder", builder_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    tasks = mod.build_perl_task_specs()
    assert len(tasks) >= 95
    fams = {t["family"] for t in tasks}
    assert len(fams) >= 18
    pairs: dict[str, int] = {}
    for t in tasks:
        pid = (t.get("metadata") or {}).get("pairId")
        if pid:
            pairs[pid] = pairs.get(pid, 0) + 1
    complete_pairs = sum(1 for c in pairs.values() if c == 2)
    assert complete_pairs >= 38


class Wave12CPerlAndOssTests(unittest.TestCase):
    def test_perl_registered_across_runtime_runner_and_metrics(self) -> None:
        test_perl_registered_across_runtime_runner_and_metrics()

    def test_perl_function_context_regex_eval_and_db_trace_parity(self) -> None:
        test_perl_function_context_regex_eval_and_db_trace_parity()

    def test_perl_uncaught_die_and_dynamic_local_vs_my(self) -> None:
        test_perl_uncaught_die_and_dynamic_local_vs_my()

    def test_perl_multifile_pm_code_load_and_stateful_batched_io_pair(self) -> None:
        test_perl_multifile_pm_code_load_and_stateful_batched_io_pair()

    def test_perl_cli_mode_and_live_bridge_replay(self) -> None:
        test_perl_cli_mode_and_live_bridge_replay()

    def test_wave12c_perl_builder_quotas(self) -> None:
        test_wave12c_perl_builder_quotas()


if __name__ == "__main__":
    unittest.main()
