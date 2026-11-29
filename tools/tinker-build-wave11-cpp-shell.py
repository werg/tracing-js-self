#!/usr/bin/env python3
"""Wave 11A Verified Dataset Builder: C++20 (g++ -std=c++20) + Bash/AWK/jq CLI Pipelines.

Generates >= 240 verified pre-exported tasks (132 C++ + 132 Bash/AWK/jq = 264 tasks)
across 44 distinct families (22 C++ + 22 Bash/AWK/jq) with 106 counterfactual causal pairs
(52 C++ + 54 Bash/AWK/jq), covering:
- C++20: value vs reference vs pointer aliasing, RAII destructor LIFO & stack unwinding,
  copy vs std::move, virtual dispatch & object slicing, std::variant/std::visit,
  std::optional, templates & C++20 concepts, smart pointers, operator overloading & <=>,
  STL algorithms & erase-remove, iterator invalidation & string_view, std::map operator[]
  insertion trap, exception hierarchy & rethrow, <bit> & unsigned arithmetic, lambda
  capture by value vs reference, multi-file .hpp/.cpp (`code.load`), CLI mode, and
  stateful virtual-world Host I/O with batched parallel commutative reads!
- Bash + AWK + jq: jq filters/select/fallback/group_by/reduce/update/joins, awk
  FS/OFS/associative arrays/state machines/two-pass NR==FNR joins, bash parameter
  expansion (:- vs -, # vs ##, % vs %%), quoting & IFS word-splitting, set -e / pipefail /
  PIPESTATUS, subshell variable scoping (pipe vs process substitution), associative arrays &
  namerefs, function local scoping, case/regex, redirection ordering (2>&1 >/dev/null vs
  >/dev/null 2>&1), multi-stage DevOps pipelines, multi-file sourced .sh/.awk/.jq repos
  (`code.load`), and stateful sandbox filesystem transformations (`initialWorld` ->
  `expectedFinalWorld` including `fs.unlink`) with identical-prompt causal pairs!

Every task is verified via:
1. 2x uninstrumented native execution (`g++ -std=c++20 -O0` or isolated `bash`/`awk`/`jq`)
2. 1x instrumented semantic tracer execution asserting 100% exact parity with uninstrumented runs
3. 2x live bridge replay through `tools/tinker-execution-py.py` (PYTHONHASHSEED=101 and 202)
4. Exact cl100k_base token budgets (initial <= 40k, total <= 64k, maxTurn <= 18k)
5. 5-axis zero-leakage audit vs RealExecBench v1 + eval-manifest-260.json
"""

from __future__ import annotations

import argparse
from collections import Counter
import concurrent.futures
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import statistics
import subprocess
import sys
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[1]
_TRAINING_DIR = str(_REPO_ROOT / "training")
if _TRAINING_DIR not in sys.path:
    sys.path.insert(0, _TRAINING_DIR)

from tinker_multilang.execution import (  # noqa: E402
    audit_multilang_supervision,
    export_multilang_example,
)
from tinker_py.execution import _audit_causal_prefix_pair  # noqa: E402

try:
    import tiktoken  # type: ignore[import-not-found]
except ImportError:
    tiktoken = None

DEFAULT_REB_BENCHMARK = Path("/home/werg/tracing-js-self/runs/realexecbench-v1/benchmark.jsonl")
DEFAULT_REB_MANIFEST = Path("/home/werg/tracing-js-self/runs/realexecbench-v1/manifest.json")
DEFAULT_EVAL_MANIFEST = Path("/home/werg/tracing-js-self/runs/messy-v6-stage8/eval-manifest-260.json")
DEFAULT_MAIN_OUT_DIR = Path("/home/werg/tracing-js-self/runs/wave11-cpp-shell")

HASH_SEED_1 = "101"
HASH_SEED_2 = "202"
MAX_INITIAL_PROMPT_TOKENS = 40_000
MAX_TOTAL_CONTEXT_TOKENS = 64_000
MAX_TURN_TOKENS = 18_000


def _json_compact(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _sha256(value: Any) -> str:
    text = value if isinstance(value, str) else _json_compact(value)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _is_preexported_row(item: dict[str, Any]) -> bool:
    return (
        isinstance(item.get("messages"), list)
        and bool(item["messages"])
        and isinstance(item.get("sourceHash"), str)
        and bool(item["sourceHash"])
        and isinstance(item.get("task"), dict)
    )


def _count_tokens_cl100k(text: str) -> int:
    if tiktoken is None:
        raise RuntimeError("tiktoken is required for exact cl100k_base token budgets (use .venv-tinker/bin/python)")
    enc = tiktoken.get_encoding("cl100k_base")
    return len(enc.encode(text, disallowed_special=()))


def _msg_token_count(msg: dict[str, Any]) -> int:
    parts: list[str] = [str(msg.get("role", ""))]
    content = msg.get("content")
    if isinstance(content, str):
        parts.append(content)
    elif isinstance(content, list):
        for p in content:
            if isinstance(p, dict):
                parts.append(str(p.get("thinking") or p.get("text") or ""))
    if msg.get("tool_calls"):
        parts.append(_json_compact(msg["tool_calls"]))
    return _count_tokens_cl100k("\n".join(parts))


def _measure_row_tokens(messages: list[dict[str, Any]]) -> dict[str, int]:
    init_end = 0
    for i, m in enumerate(messages):
        if m.get("role") == "user":
            init_end = i + 1
            break
    init_toks = sum(_msg_token_count(m) for m in messages[:init_end])
    turn_toks = [_msg_token_count(m) for m in messages[init_end:]]
    total_toks = init_toks + sum(turn_toks)
    return {
        "initialPromptTokens": init_toks,
        "totalContextTokens": total_toks,
        "maxTurnTokens": max(turn_toks) if turn_toks else 0,
    }


def _stats(vals: list[int]) -> dict[str, Any]:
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


def _task(
    tid: str,
    family: str,
    language: str,
    *,
    source: str | None = None,
    files: dict[str, str] | None = None,
    entry_file: str | None = None,
    entry: str | None = None,
    args: list[Any] | None = None,
    execution_kind: str | None = None,
    argv: list[str] | None = None,
    stdin: str = "",
    world_mode: str = "scripted",
    initial_world: dict[str, Any] | None = None,
    fixture_calls: list[dict[str, Any]] | None = None,
    batch_reads: bool = False,
    code_load_plan: list[dict[str, Any]] | None = None,
    features: list[str] | None = None,
    tier: int = 3,
    pair_id: str | None = None,
    pair_side: str | None = None,
    pair_kind: str | None = None,
    category: str = "pure",
) -> dict[str, Any]:
    ek = execution_kind if execution_kind is not None else ("cli" if language == "bash" else "function")
    feats = sorted(set([language, f"wave11a-{language}", category, *(features or [])]))
    meta: dict[str, Any] = {
        "language": language,
        "category": category,
        "sourceOrigin": "wave11a-cpp-shell-native",
        "features": feats,
        "tier": tier,
    }
    if pair_id:
        meta["pairId"] = pair_id
        meta["pairSide"] = pair_side or "a"
        meta["pairKind"] = pair_kind or "semantic-flip"
    t: dict[str, Any] = {
        "id": tid,
        "family": family,
        "language": language,
        "executionKind": ek,
        "worldMode": world_mode,
        "args": args if args is not None else [],
        "fixture": {"calls": fixture_calls or []},
        "features": feats,
        "tier": tier,
        "metadata": meta,
    }
    if entry is not None:
        t["entry"] = entry
    if files is not None and entry_file is not None:
        t["files"] = files
        t["entryFile"] = entry_file
    else:
        assert source is not None
        t["source"] = source
    if ek == "cli":
        t["argv"] = argv or []
        t["stdin"] = stdin
    if initial_world is not None:
        t["initialWorld"] = initial_world
    if batch_reads:
        t["batchCommutativeReads"] = True
    if code_load_plan is not None:
        t["codeLoadPlan"] = code_load_plan
    return t


# ===========================================================================
# C++20 TASK GENERATORS (22 families, 132 tasks, 52 counterfactual pairs)
# ===========================================================================

def build_cpp_tasks() -> list[dict[str, Any]]:
    tasks: list[dict[str, Any]] = []

    # 1. cpp-value-vs-ref-aliasing (6 tasks, 3 CF pairs)
    for pi, (arr, delta) in enumerate([
        ([2, 5, 8], 3),
        ([10, -4, 7, 1], 5),
        ([1, 2, 3, 4], -2),
    ]):
        pid = f"w11a-cpp-val-ref-{pi}"
        for side, by_ref in (("a", True), ("b", False)):
            param = "std::vector<int>& xs" if by_ref else "std::vector<int> xs"
            src = f"""#include <vector>

void bump({param}, int delta) {{
    for (int& v : xs) {{
        v += delta;
    }}
}}

int run(std::vector<int>& nums, int delta) {{
    bump(nums, delta);
    int total = 0;
    for (int v : nums) {{
        total += v;
    }}
    return total;
}}
"""
            tasks.append(_task(
                f"cpp-val-ref-p{pi}-{side}", "cpp-value-vs-ref-aliasing", "cpp",
                source=src, args=[list(arr), delta],
                features=["references", "aliasing", "counterfactual"],
                pair_id=pid, pair_side=side, pair_kind="ref-vs-value-param", category="semantics",
            ))

    # 2. cpp-raii-destructor-order (6 tasks, 2 CF pairs + 2 variants)
    for pi, (should_throw_a, limit) in enumerate([(True, 2), (True, 3)]):
        pid = f"w11a-cpp-raii-order-{pi}"
        for side, do_throw in (("a", True), ("b", False)):
            throw_line = 'if (step == limit) { throw std::runtime_error("abort"); }' if do_throw else 'if (step == limit + 99) { throw std::runtime_error("never"); }'
            src = f"""#include <stdexcept>
#include <string>
#include <vector>

struct Scope {{
    std::string name;
    std::vector<std::string>& log;
    Scope(std::string n, std::vector<std::string>& l) : name(std::move(n)), log(l) {{
        log.push_back("+" + name);
    }}
    ~Scope() {{
        log.push_back("-" + name);
    }}
}};

std::string run(std::vector<std::string>& log, int limit) {{
    Scope top("top", log);
    try {{
        for (int step = 1; step <= limit; ++step) {{
            Scope iter("s" + std::to_string(step), log);
            {throw_line}
        }}
        return "done";
    }} catch (const std::runtime_error& e) {{
        log.push_back(std::string("catch:") + e.what());
        return "unwound";
    }}
}}
"""
            tasks.append(_task(
                f"cpp-raii-p{pi}-{side}", "cpp-raii-destructor-order", "cpp",
                source=src, args=[[], limit],
                features=["raii", "destructors", "exceptions", "counterfactual"],
                pair_id=pid, pair_side=side, pair_kind="stack-unwind-vs-normal", category="raii",
            ))
    for vi, early in enumerate([True, False]):
        src = f"""#include <string>
#include <vector>

struct TraceGuard {{
    std::string tag;
    std::vector<std::string>& out;
    TraceGuard(std::string t, std::vector<std::string>& o) : tag(std::move(t)), out(o) {{ out.push_back("enter:" + tag); }}
    ~TraceGuard() {{ out.push_back("exit:" + tag); }}
}};

int run(std::vector<std::string>& out, int x) {{
    TraceGuard a("A", out);
    {{
        TraceGuard b("B", out);
        if (x > 0 && {'true' if early else 'false'}) {{
            return x * 2;
        }}
    }}
    TraceGuard c("C", out);
    return x + 10;
}}
"""
        tasks.append(_task(
            f"cpp-raii-v{vi}", "cpp-raii-destructor-order", "cpp",
            source=src, args=[[], 7 + vi], features=["raii", "destructors"], category="raii",
        ))

    # 3. cpp-copy-vs-move-semantics (6 tasks, 3 CF pairs)
    for pi, (s1, s2) in enumerate([
        ("alpha", "beta"),
        ("kernel", "module"),
        ("trace", "event"),
    ]):
        pid = f"w11a-cpp-copy-move-{pi}"
        for side, use_move in (("a", True), ("b", False)):
            transfer = "std::move(src)" if use_move else "src"
            src = f"""#include <string>
#include <utility>
#include <vector>

struct Packet {{
    std::string payload;
    int copies = 0;
    int moves = 0;
    explicit Packet(std::string p) : payload(std::move(p)) {{}}
    Packet(const Packet& other) : payload(other.payload), copies(other.copies + 1), moves(other.moves) {{}}
    Packet(Packet&& other) noexcept : payload(std::move(other.payload)), copies(other.copies), moves(other.moves + 1) {{
        other.payload = "<moved>";
    }}
}};

std::string run(const std::string& first, const std::string& second) {{
    Packet src(first + ":" + second);
    Packet dst({transfer});
    return "src=" + src.payload + "|dst=" + dst.payload + "|c=" + std::to_string(dst.copies) + "|m=" + std::to_string(dst.moves);
}}
"""
            tasks.append(_task(
                f"cpp-move-p{pi}-{side}", "cpp-copy-vs-move-semantics", "cpp",
                source=src, args=[s1, s2],
                features=["move-semantics", "raii", "counterfactual"],
                pair_id=pid, pair_side=side, pair_kind="move-vs-copy", category="semantics",
            ))

    # 4. cpp-virtual-dispatch-slicing (6 tasks, 3 CF pairs)
    for pi, (base_v, bonus, test_slicing) in enumerate([
        (10, 7, False),
        (15, 4, True),
        (8, 12, True),
    ]):
        pid = f"w11a-cpp-virtual-{pi}"
        for side, dynamic_ok in (("a", True), ("b", False)):
            if not test_slicing:
                virt = "virtual " if dynamic_ok else ""
                ov = " override" if dynamic_ok else ""
                src = f"""struct Base {{
    int base;
    explicit Base(int b) : base(b) {{}}
    {virt}int score(int x) const {{ return base + x; }}
    virtual ~Base() = default;
}};

struct Derived : Base {{
    int bonus;
    Derived(int b, int bn) : Base(b), bonus(bn) {{}}
    int score(int x) const{ov} {{ return base + x * 2 + bonus; }}
}};

int eval_ref(const Base& obj, int x) {{
    return obj.score(x);
}}

int run(int base, int bonus, int x) {{
    Derived d(base, bonus);
    return eval_ref(d, x);
}}
"""
                pk = "virtual-vs-nonvirtual"
            else:
                param = "const Base& obj" if dynamic_ok else "Base obj"
                src = f"""struct Base {{
    int base;
    explicit Base(int b) : base(b) {{}}
    virtual int score(int x) const {{ return base + x; }}
    virtual ~Base() = default;
}};

struct Derived : Base {{
    int bonus;
    Derived(int b, int bn) : Base(b), bonus(bn) {{}}
    int score(int x) const override {{ return base + x * 3 + bonus; }}
}};

int compute({param}, int x) {{
    return obj.score(x);
}}

int run(int base, int bonus, int x) {{
    Derived d(base, bonus);
    return compute(d, x);
}}
"""
                pk = "ref-vs-object-slicing"
            tasks.append(_task(
                f"cpp-virt-p{pi}-{side}", "cpp-virtual-dispatch-slicing", "cpp",
                source=src, args=[base_v, bonus, 5 + pi],
                features=["oop", "virtual-dispatch", "slicing", "counterfactual"],
                pair_id=pid, pair_side=side, pair_kind=pk, category="oop",
            ))

    # 5. cpp-pointer-arithmetic-aliasing (6 tasks, 2 CF pairs + 2 variants)
    for pi, (arr,) in enumerate([([4, 9, 2, 7],), ([11, 3, 6, 8, 1],)]):
        pid = f"w11a-cpp-ptr-alias-{pi}"
        for side, pre_inc in (("a", True), ("b", False)):
            expr = "(*p)++" if pre_inc else "*p++"
            src = f"""#include <vector>

int run(std::vector<int>& xs) {{
    int* p = xs.data();
    int acc = 0;
    for (size_t i = 0; i + 1 < xs.size(); ++i) {{
        acc += {expr};
    }}
    return acc;
}}
"""
            tasks.append(_task(
                f"cpp-ptr-p{pi}-{side}", "cpp-pointer-arithmetic-aliasing", "cpp",
                source=src, args=[list(arr)],
                features=["pointers", "aliasing", "counterfactual"],
                pair_id=pid, pair_side=side, pair_kind="deref-inc-vs-ptr-inc", category="semantics",
            ))
    for vi, (a, b) in enumerate([(6, 4), (12, 9)]):
        src = """int run(int* a, int* b) {
    *a += *b;
    *b = *a - *b;
    *a -= *b;
    return (*a) * 10 + (*b);
}
"""
        tasks.append(_task(
            f"cpp-ptr-v{vi}", "cpp-pointer-arithmetic-aliasing", "cpp",
            source=src, args=[a, b], features=["pointers"], category="semantics",
        ))

    # 6. cpp-std-variant-visit (6 tasks, 2 CF pairs + 2 variants)
    for pi, (kind_code, num, text) in enumerate([(0, 14, "hello"), (1, 9, "world")]):
        pid = f"w11a-cpp-variant-{pi}"
        for side, safe_visit in (("a", True), ("b", False)):
            if safe_visit:
                body = """return std::visit([](const auto& v) -> int {
        using T = std::decay_t<decltype(v)>;
        if constexpr (std::is_same_v<T, int>) return v * 3;
        else return static_cast<int>(v.size()) * 10;
    }, val);"""
            else:
                # Forces std::bad_variant_access when alternative mismatches!
                wrong_alt = "std::string" if kind_code == 0 else "int"
                body = f"""if constexpr (std::is_same_v<{wrong_alt}, int>) {{
        return std::get<int>(val) * 3;
    }} else {{
        return static_cast<int>(std::get<std::string>(val).size()) * 10;
    }}"""
            src = f"""#include <string>
#include <type_traits>
#include <variant>

using Cell = std::variant<int, std::string>;

int run(int kind, int num, const std::string& text) {{
    Cell val = (kind == 0) ? Cell(num) : Cell(text);
    {body}
}}
"""
            tasks.append(_task(
                f"cpp-var-p{pi}-{side}", "cpp-std-variant-visit", "cpp",
                source=src, args=[kind_code, num, text],
                features=["variant", "visit", "exceptions", "counterfactual"],
                pair_id=pid, pair_side=side, pair_kind="visit-vs-bad-variant-access", category="stl",
            ))
    for vi, ops in enumerate([["+5", "*3", "-4"], ["+10", "/2", "+7"]]):
        src = r"""#include <string>
#include <variant>
#include <vector>

struct Add { int v; };
struct Mul { int v; };
struct Sub { int v; };
struct Div { int v; };
using Op = std::variant<Add, Mul, Sub, Div>;

int run(const std::vector<std::string>& cmds, int init) {
    int acc = init;
    for (const auto& s : cmds) {
        int n = std::stoi(s.substr(1));
        Op op = Add{0};
        if (s[0] == '+') op = Add{n};
        else if (s[0] == '*') op = Mul{n};
        else if (s[0] == '-') op = Sub{n};
        else op = Div{n};
        acc = std::visit([&](const auto& o) -> int {
            using T = std::decay_t<decltype(o)>;
            if constexpr (std::is_same_v<T, Add>) return acc + o.v;
            else if constexpr (std::is_same_v<T, Mul>) return acc * o.v;
            else if constexpr (std::is_same_v<T, Sub>) return acc - o.v;
            else return acc / o.v;
        }, op);
    }
    return acc;
}
"""
        tasks.append(_task(
            f"cpp-var-v{vi}", "cpp-std-variant-visit", "cpp",
            source=src, args=[ops, 2 + vi * 4], features=["variant", "visit"], category="stl",
        ))

    # 7. cpp-std-optional-chaining (6 tasks, 2 CF pairs + 2 variants)
    for pi, (xs, target) in enumerate([([3, 7, 11], 99), ([2, 4, 6], 5)]):
        pid = f"w11a-cpp-opt-{pi}"
        for side, use_value_or in (("a", True), ("b", False)):
            tail = "return found.value_or(-1);" if use_value_or else "return found.value();"
            src = f"""#include <optional>
#include <vector>

std::optional<int> find_index(const std::vector<int>& xs, int target) {{
    for (size_t i = 0; i < xs.size(); ++i) {{
        if (xs[i] == target) return static_cast<int>(i);
    }}
    return std::nullopt;
}}

int run(const std::vector<int>& xs, int target) {{
    auto found = find_index(xs, target);
    {tail}
}}
"""
            tasks.append(_task(
                f"cpp-opt-p{pi}-{side}", "cpp-std-optional-chaining", "cpp",
                source=src, args=[xs, target],
                features=["optional", "exceptions", "counterfactual"],
                pair_id=pid, pair_side=side, pair_kind="value-or-vs-bad-optional-access", category="stl",
            ))
    for vi, (a, b) in enumerate([(20, 4), (20, 0)]):
        src = """#include <optional>

std::optional<int> safe_div(int a, int b) {
    if (b == 0) return std::nullopt;
    return a / b;
}

std::optional<int> run(int a, int b) {
    auto q = safe_div(a, b);
    if (!q.has_value()) return std::nullopt;
    return (*q) * 3 + 1;
}
"""
        tasks.append(_task(
            f"cpp-opt-v{vi}", "cpp-std-optional-chaining", "cpp",
            source=src, args=[a, b], features=["optional"], category="stl",
        ))

    # 8. cpp-templates-concepts-overload (6 tasks, 2 CF pairs + 2 variants)
    for pi, (ival, dval) in enumerate([(5, 2.5), (9, 1.5)]):
        pid = f"w11a-cpp-concepts-{pi}"
        for side, use_double in (("a", False), ("b", True)):
            arg_call = "static_cast<double>(x) + d" if use_double else "x"
            src = f"""#include <concepts>
#include <string>

template <std::integral T>
std::string classify(T v) {{
    return "int:" + std::to_string(v * 2);
}}

template <std::floating_point T>
std::string classify(T v) {{
    return "fp:" + std::to_string(static_cast<int>(v * 10));
}}

std::string run(int x, double d) {{
    return classify({arg_call});
}}
"""
            tasks.append(_task(
                f"cpp-concepts-p{pi}-{side}", "cpp-templates-concepts-overload", "cpp",
                source=src, args=[ival, dval],
                features=["templates", "concepts", "counterfactual"],
                pair_id=pid, pair_side=side, pair_kind="concept-overload-resolution", category="templates",
            ))
    for vi, xs in enumerate([[3, 1, 4, 1, 5], [-2, 8, 3, -5]]):
        src = """#include <concepts>
#include <vector>

template <typename T>
concept Addable = requires(T a, T b) { a + b; };

template <Addable T>
T fold_sum(const std::vector<T>& xs, T init) {
    T acc = init;
    for (const auto& v : xs) {
        acc = acc + v;
    }
    return acc;
}

int run(const std::vector<int>& xs) {
    return fold_sum(xs, 100);
}
"""
        tasks.append(_task(
            f"cpp-concepts-v{vi}", "cpp-templates-concepts-overload", "cpp",
            source=src, args=[xs], features=["templates", "concepts"], category="templates",
        ))

    # 9. cpp-smart-pointers-ownership (6 tasks, 2 CF pairs + 2 variants)
    for pi, (val,) in enumerate([(42,), (17,)]):
        pid = f"w11a-cpp-smartptr-{pi}"
        for side, reset_owner in (("a", True), ("b", False)):
            reset_line = "owner.reset();" if reset_owner else "// keep owner alive"
            src = f"""#include <memory>
#include <string>
#include <vector>

struct Node {{
    int val;
    std::vector<std::string>& log;
    Node(int v, std::vector<std::string>& l) : val(v), log(l) {{ log.push_back("new:" + std::to_string(val)); }}
    ~Node() {{ log.push_back("del:" + std::to_string(val)); }}
}};

int run(std::vector<std::string>& log, int val) {{
    auto owner = std::make_shared<Node>(val, log);
    std::weak_ptr<Node> weak = owner;
    {reset_line}
    if (auto locked = weak.lock()) {{
        log.push_back("alive:" + std::to_string(locked->val));
        return locked->val;
    }}
    log.push_back("expired");
    return -1;
}}
"""
            tasks.append(_task(
                f"cpp-smartptr-p{pi}-{side}", "cpp-smart-pointers-ownership", "cpp",
                source=src, args=[[], val],
                features=["smart-pointers", "raii", "counterfactual"],
                pair_id=pid, pair_side=side, pair_kind="weak-ptr-expired-vs-alive", category="raii",
            ))
    for vi, xs in enumerate([[5, 10, 15], [3, 9]]):
        src = """#include <memory>
#include <vector>

int run(const std::vector<int>& xs) {
    std::unique_ptr<std::vector<int>> ptr = std::make_unique<std::vector<int>>(xs);
    auto moved = std::move(ptr);
    int sum = ptr ? 1000 : 0;
    for (int v : *moved) {
        sum += v;
    }
    return sum;
}
"""
        tasks.append(_task(
            f"cpp-smartptr-v{vi}", "cpp-smart-pointers-ownership", "cpp",
            source=src, args=[xs], features=["smart-pointers"], category="raii",
        ))

    # 10. cpp-operator-overloading (6 tasks, 2 CF pairs + 2 variants)
    for pi, (x0,) in enumerate([(5,), (12,)]):
        pid = f"w11a-cpp-op-overload-{pi}"
        for side, prefix in (("a", True), ("b", False)):
            inc = "++c" if prefix else "c++"
            src = f"""struct Counter {{
    int n;
    explicit Counter(int v) : n(v) {{}}
    Counter& operator++() {{ n += 2; return *this; }}
    Counter operator++(int) {{ Counter old = *this; n += 2; return old; }}
}};

int run(int start) {{
    Counter c(start);
    Counter res = {inc};
    return res.n * 100 + c.n;
}}
"""
            tasks.append(_task(
                f"cpp-op-p{pi}-{side}", "cpp-operator-overloading", "cpp",
                source=src, args=[x0],
                features=["operator-overloading", "counterfactual"],
                pair_id=pid, pair_side=side, pair_kind="prefix-vs-postfix-op", category="oop",
            ))
    for vi, (a, b, c, d) in enumerate([(2, 5, 2, 9), (4, 1, 3, 8)]):
        src = """#include <compare>
#include <string>

struct Version {
    int major;
    int minor;
    auto operator<=>(const Version&) const = default;
};

std::string run(int a, int b, int c, int d) {
    Version v1{a, b};
    Version v2{c, d};
    auto cmp = v1 <=> v2;
    if (cmp < 0) return "lt";
    if (cmp > 0) return "gt";
    return "eq";
}
"""
        tasks.append(_task(
            f"cpp-op-v{vi}", "cpp-operator-overloading", "cpp",
            source=src, args=[a, b, c, d], features=["operator-overloading", "spaceship"], category="oop",
        ))

    # 11. cpp-stl-algorithms-erase-remove (6 tasks, 2 CF pairs + 2 variants)
    for pi, (xs,) in enumerate([([3, 1, 3, 2, 1, 2],), ([5, 2, 5, 5, 2, 1],)]):
        pid = f"w11a-cpp-stl-unique-{pi}"
        for side, do_sort in (("a", True), ("b", False)):
            sort_line = "std::sort(xs.begin(), xs.end());" if do_sort else "// intentionally unsorted"
            src = f"""#include <algorithm>
#include <vector>

int run(std::vector<int>& xs) {{
    {sort_line}
    auto it = std::unique(xs.begin(), xs.end());
    xs.erase(it, xs.end());
    return static_cast<int>(xs.size());
}}
"""
            tasks.append(_task(
                f"cpp-stl-p{pi}-{side}", "cpp-stl-algorithms-erase-remove", "cpp",
                source=src, args=[list(xs)],
                features=["stl-algorithms", "counterfactual"],
                pair_id=pid, pair_side=side, pair_kind="sorted-vs-unsorted-unique", category="stl",
            ))
    for vi, (xs, thresh) in enumerate([([1, 8, 3, 9, 2, 7], 5), ([10, 2, 6, 4, 12], 6)]):
        src = """#include <algorithm>
#include <vector>

int run(std::vector<int>& xs, int thresh) {
    auto part = std::stable_partition(xs.begin(), xs.end(), [&](int v) { return v >= thresh; });
    return static_cast<int>(part - xs.begin());
}
"""
        tasks.append(_task(
            f"cpp-stl-v{vi}", "cpp-stl-algorithms-erase-remove", "cpp",
            source=src, args=[list(xs), thresh], features=["stl-algorithms"], category="stl",
        ))

    # 12. cpp-iterator-invalidation-and-views (6 tasks, 2 CF pairs + 2 variants)
    for pi, (xs,) in enumerate([([2, 4, 5, 6, 7],), ([1, 2, 2, 3, 4],)]):
        pid = f"w11a-cpp-iter-erase-{pi}"
        for side, erase_even in (("a", True), ("b", False)):
            pred = "(*it % 2 == 0)" if erase_even else "(*it % 2 != 0)"
            src = f"""#include <vector>

int run(std::vector<int>& xs) {{
    int removed = 0;
    for (auto it = xs.begin(); it != xs.end(); ) {{
        if {pred} {{
            it = xs.erase(it);
            ++removed;
        }} else {{
            ++it;
        }}
    }}
    return removed;
}}
"""
            tasks.append(_task(
                f"cpp-iter-p{pi}-{side}", "cpp-iterator-invalidation-and-views", "cpp",
                source=src, args=[list(xs)],
                features=["iterators", "counterfactual"],
                pair_id=pid, pair_side=side, pair_kind="predicate-flip", category="stl",
            ))
    for vi, (text,) in enumerate([("  alpha:beta:gamma  ",), ("///usr/local/bin///",)]):
        src = """#include <string>
#include <string_view>

std::string run(std::string_view sv) {
    while (!sv.empty() && (sv.front() == ' ' || sv.front() == '/')) sv.remove_prefix(1);
    while (!sv.empty() && (sv.back() == ' ' || sv.back() == '/')) sv.remove_suffix(1);
    auto pos = sv.find(':');
    if (pos != std::string_view::npos) {
        sv = sv.substr(pos + 1);
    }
    return std::string(sv);
}
"""
        tasks.append(_task(
            f"cpp-iter-v{vi}", "cpp-iterator-invalidation-and-views", "cpp",
            source=src, args=[text], features=["string-view"], category="stl",
        ))

    # 13. cpp-map-vs-unordered-lookup (6 tasks, 2 CF pairs + 2 variants)
    for pi, (m, probe) in enumerate([({"a": 3, "b": 7}, "missing"), ({"x": 10}, "ghost")]):
        pid = f"w11a-cpp-map-insert-{pi}"
        for side, use_bracket in (("a", True), ("b", False)):
            probe_code = "int v = m[probe];" if use_bracket else "int v = m.contains(probe) ? m.at(probe) : 0;"
            src = f"""#include <map>
#include <string>

int run(std::map<std::string, int>& m, const std::string& probe) {{
    {probe_code}
    return v + static_cast<int>(m.size()) * 10;
}}
"""
            tasks.append(_task(
                f"cpp-map-p{pi}-{side}", "cpp-map-vs-unordered-lookup", "cpp",
                source=src, args=[dict(m), probe],
                features=["map", "stl", "counterfactual"],
                pair_id=pid, pair_side=side, pair_kind="operator-bracket-vs-contains", category="stl",
            ))
    for vi, words in enumerate([["go", "cpp", "go", "rust", "cpp", "go"], ["a", "b", "a", "c"]]):
        src = """#include <map>
#include <string>
#include <vector>

std::map<std::string, int> run(const std::vector<std::string>& words) {
    std::map<std::string, int> counts;
    for (const auto& w : words) {
        counts[w] += 1;
    }
    return counts;
}
"""
        tasks.append(_task(
            f"cpp-map-v{vi}", "cpp-map-vs-unordered-lookup", "cpp",
            source=src, args=[words], features=["map", "stl"], category="stl",
        ))

    # 14. cpp-exception-safety-unwind (6 tasks, 2 CF pairs + 2 variants)
    for pi, (mode_val,) in enumerate([(1,), (2,)]):
        pid = f"w11a-cpp-exc-hier-{pi}"
        for side, catch_specific_first in (("a", True), ("b", False)):
            if catch_specific_first:
                catches = """catch (const std::out_of_range& e) {
        return std::string("oor:") + e.what();
    } catch (const std::logic_error& e) {
        return std::string("logic:") + e.what();
    }"""
            else:
                catches = """catch (const std::logic_error& e) {
        return std::string("logic:") + e.what();
    }"""
            src = f"""#include <stdexcept>
#include <string>

std::string run(int mode) {{
    try {{
        if (mode == 1) throw std::out_of_range("oob");
        if (mode == 2) throw std::out_of_range("bad_idx");
        return "ok";
    }} {catches}
}}
"""
            tasks.append(_task(
                f"cpp-exc-p{pi}-{side}", "cpp-exception-safety-unwind", "cpp",
                source=src, args=[mode_val],
                features=["exceptions", "counterfactual"],
                pair_id=pid, pair_side=side, pair_kind="catch-hierarchy-order", category="exceptions",
            ))
    for vi, (xs, idx) in enumerate([([10, 20, 30], 5), ([10, 20, 30], 1)]):
        src = """#include <stdexcept>
#include <vector>

int run(std::vector<int>& xs, int idx) {
    xs.push_back(idx);
    try {
        return xs.at(static_cast<size_t>(idx));
    } catch (const std::out_of_range&) {
        xs.push_back(-1);
        throw;
    }
}
"""
        tasks.append(_task(
            f"cpp-exc-v{vi}", "cpp-exception-safety-unwind", "cpp",
            source=src, args=[list(xs), idx], features=["exceptions", "rethrow"], category="exceptions",
        ))

    # 15. cpp-bitwise-signed-overflow-safe (6 tasks, 2 CF pairs + 2 variants)
    for pi, (val, shift) in enumerate([(0x80000010, 4), (0xF0000008, 3)]):
        pid = f"w11a-cpp-bit-sign-{pi}"
        for side, unsigned_shift in (("a", True), ("b", False)):
            expr = "static_cast<uint32_t>(v) >> s" if unsigned_shift else "static_cast<uint32_t>(static_cast<int32_t>(v) >> s)"
            src = f"""#include <cstdint>

uint32_t run(uint32_t v, int s) {{
    return {expr};
}}
"""
            tasks.append(_task(
                f"cpp-bit-p{pi}-{side}", "cpp-bitwise-signed-overflow-safe", "cpp",
                source=src, args=[val, shift],
                features=["bitwise", "signed-unsigned", "counterfactual"],
                pair_id=pid, pair_side=side, pair_kind="logical-vs-arithmetic-rshift", category="bitwise",
            ))
    for vi, (v, r) in enumerate([(0x12345678, 8), (0xA5A500FF, 4)]):
        src = """#include <bit>
#include <cstdint>

uint32_t run(uint32_t v, int r) {
    uint32_t rot = std::rotl(v, r);
    uint32_t bits = static_cast<uint32_t>(std::popcount(rot));
    return (rot & 0xFFFFU) + bits;
}
"""
        tasks.append(_task(
            f"cpp-bit-v{vi}", "cpp-bitwise-signed-overflow-safe", "cpp",
            source=src, args=[v, r], features=["bitwise", "cpp20-bit"], category="bitwise",
        ))

    # 16. cpp-lambda-capture-val-vs-ref (6 tasks, 3 CF pairs)
    for pi, (init, step) in enumerate([(10, 5), (3, 7), (20, -4)]):
        pid = f"w11a-cpp-lambda-{pi}"
        for side, by_ref in (("a", True), ("b", False)):
            cap = "[&base]" if by_ref else "[base]"
            src = f"""int run(int base, int step) {{
    auto fn = {cap}(int x) {{ return base + x; }};
    base += step;
    int first = fn(1);
    base += step;
    int second = fn(2);
    return first * 100 + second;
}}
"""
            tasks.append(_task(
                f"cpp-lambda-p{pi}-{side}", "cpp-lambda-capture-val-vs-ref", "cpp",
                source=src, args=[init, step],
                features=["lambdas", "captures", "counterfactual"],
                pair_id=pid, pair_side=side, pair_kind="capture-ref-vs-value", category="semantics",
            ))

    # 17. cpp-multifile-order-engine (6 tasks, 2 CF pairs + 2 variants)
    for pi, (qtys, prices) in enumerate([([2, 3], [150, 200]), ([4, 1, 2], [90, 350, 120])]):
        pid = f"w11a-cpp-mf-order-{pi}"
        for side, apply_tax in (("a", True), ("b", False)):
            tax_pct = 10 if apply_tax else 0
            files = {
                "include/pricing.hpp": """#ifndef PRICING_HPP
#define PRICING_HPP
#include <vector>

namespace shop {
int compute_total(const std::vector<int>& qtys, const std::vector<int>& prices, int tax_pct);
} // namespace shop
#endif
""",
                "src/pricing.cpp": """#include "include/pricing.hpp"

namespace shop {
int compute_total(const std::vector<int>& qtys, const std::vector<int>& prices, int tax_pct) {
    int sub = 0;
    for (size_t i = 0; i < qtys.size() && i < prices.size(); ++i) {
        sub += qtys[i] * prices[i];
    }
    return sub + (sub * tax_pct) / 100;
}
} // namespace shop
""",
                "src/entry.cpp": f"""#include "include/pricing.hpp"
#include <vector>

int run(const std::vector<int>& qtys, const std::vector<int>& prices) {{
    return shop::compute_total(qtys, prices, {tax_pct});
}}
""",
            }
            tasks.append(_task(
                f"cpp-mf-order-p{pi}-{side}", "cpp-multifile-order-engine", "cpp",
                files=files, entry_file="src/entry.cpp", entry="run",
                args=[qtys, prices],
                features=["multifile", "code-load", "counterfactual"],
                pair_id=pid, pair_side=side, pair_kind="tax-rate-flip", category="multifile",
            ))
    for vi, (qtys, prices, disc) in enumerate([([3, 2], [100, 250], 75), ([5, 1], [60, 400], 50)]):
        files = {
            "include/discount.hpp": """#ifndef DISCOUNT_HPP
#define DISCOUNT_HPP
int apply_discount(int sub, int disc);
#endif
""",
            "src/discount.cpp": """#include "include/discount.hpp"

int apply_discount(int sub, int disc) {
    if (sub <= disc) return 0;
    return sub - disc;
}
""",
            "src/entry.cpp": """#include "include/discount.hpp"
#include <vector>

int run(const std::vector<int>& qtys, const std::vector<int>& prices, int disc) {
    int sub = 0;
    for (size_t i = 0; i < qtys.size(); ++i) sub += qtys[i] * prices[i];
    return apply_discount(sub, disc);
}
""",
        }
        tasks.append(_task(
            f"cpp-mf-order-v{vi}", "cpp-multifile-order-engine", "cpp",
            files=files, entry_file="src/entry.cpp", entry="run",
            args=[qtys, prices, disc],
            code_load_plan=[
                {"path": "include/discount.hpp", "mode": "outline"},
                {"path": "src/discount.cpp"},
            ],
            features=["multifile", "code-load", "code-load-outline"], category="multifile",
        ))

    # 18. cpp-multifile-graph-dijkstra (6 tasks, 2 CF pairs + 2 variants)
    for pi, (edges, src_node, dst_node) in enumerate([
        ([[0, 1, 4], [0, 2, 2], [2, 1, 1], [1, 3, 5], [2, 3, 8]], 0, 3),
        ([[0, 1, 10], [0, 2, 3], [2, 1, 4], [1, 3, 2], [2, 3, 9]], 0, 3),
    ]):
        pid = f"w11a-cpp-mf-graph-{pi}"
        for side, directed in (("a", True), ("b", False)):
            rev_edge = "" if directed else "adj[v].push_back({u, w});"
            files = {
                "include/graph.hpp": """#ifndef GRAPH_HPP
#define GRAPH_HPP
#include <vector>

int shortest_path(int n, const std::vector<std::vector<int>>& edges, int src, int dst);
#endif
""",
                "src/graph.cpp": f"""#include "include/graph.hpp"
#include <limits>
#include <queue>
#include <utility>

int shortest_path(int n, const std::vector<std::vector<int>>& edges, int src, int dst) {{
    std::vector<std::vector<std::pair<int, int>>> adj(n);
    for (const auto& e : edges) {{
        int u = e[0], v = e[1], w = e[2];
        adj[u].push_back({{v, w}});
        {rev_edge}
    }}
    const int INF = std::numeric_limits<int>::max() / 4;
    std::vector<int> dist(n, INF);
    using P = std::pair<int, int>;
    std::priority_queue<P, std::vector<P>, std::greater<P>> pq;
    dist[src] = 0;
    pq.push({{0, src}});
    while (!pq.empty()) {{
        auto [d, u] = pq.top();
        pq.pop();
        if (d > dist[u]) continue;
        for (auto [v, w] : adj[u]) {{
            if (d + w < dist[v]) {{
                dist[v] = d + w;
                pq.push({{dist[v], v}});
            }}
        }}
    }}
    return dist[dst] >= INF ? -1 : dist[dst];
}}
""",
                "src/main.cpp": """#include "include/graph.hpp"
#include <vector>

int run(const std::vector<std::vector<int>>& edges, int src, int dst) {
    return shortest_path(4, edges, src, dst);
}
""",
            }
            # Query reversed direction dst->src to make directed vs undirected diverge!
            tasks.append(_task(
                f"cpp-mf-graph-p{pi}-{side}", "cpp-multifile-graph-dijkstra", "cpp",
                files=files, entry_file="src/main.cpp", entry="run",
                args=[edges, dst_node, src_node],
                features=["multifile", "code-load", "graph", "counterfactual"],
                pair_id=pid, pair_side=side, pair_kind="directed-vs-undirected", category="multifile",
            ))
    for vi, (edges, s, t) in enumerate([
        ([[0, 1, 2], [1, 2, 3], [0, 2, 7], [2, 3, 1]], 0, 3),
        ([[0, 1, 5], [0, 2, 2], [2, 3, 6], [1, 3, 1]], 0, 3),
    ]):
        files = {
            "include/bfs.hpp": "#ifndef BFS_HPP\n#define BFS_HPP\n#include <vector>\nint min_hops(int n, const std::vector<std::vector<int>>& edges, int s, int t);\n#endif\n",
            "src/bfs.cpp": """#include "include/bfs.hpp"
#include <queue>

int min_hops(int n, const std::vector<std::vector<int>>& edges, int s, int t) {
    std::vector<std::vector<int>> adj(n);
    for (const auto& e : edges) adj[e[0]].push_back(e[1]);
    std::vector<int> dist(n, -1);
    std::queue<int> q;
    dist[s] = 0;
    q.push(s);
    while (!q.empty()) {
        int u = q.front(); q.pop();
        for (int v : adj[u]) {
            if (dist[v] == -1) { dist[v] = dist[u] + 1; q.push(v); }
        }
    }
    return dist[t];
}
""",
            "src/entry.cpp": """#include "include/bfs.hpp"
#include <vector>

int run(const std::vector<std::vector<int>>& edges, int s, int t) {
    return min_hops(4, edges, s, t);
}
""",
        }
        tasks.append(_task(
            f"cpp-mf-graph-v{vi}", "cpp-multifile-graph-dijkstra", "cpp",
            files=files, entry_file="src/entry.cpp", entry="run",
            args=[edges, s, t], features=["multifile", "code-load", "graph"], category="multifile",
        ))

    # 19. cpp-cli-log-aggregator (6 tasks, 2 CF pairs + 2 variants)
    for pi, (stdin_logs, min_sev) in enumerate([
        ("INFO ok 10\nWARN slow 45\nERROR timeout 120\nERROR oom 80\n", "WARN"),
        ("INFO boot 5\nWARN retry 30\nINFO ping 2\nERROR crash 200\n", "ERROR"),
    ]):
        pid = f"w11a-cpp-cli-log-{pi}"
        for side, strict_fail in (("a", True), ("b", False)):
            exit_code_expr = "(err_cnt > 0 ? 2 : 0)" if strict_fail else "0"
            src = f"""#include <iostream>
#include <sstream>
#include <string>

int sev_rank(const std::string& s) {{
    if (s == "ERROR") return 3;
    if (s == "WARN") return 2;
    return 1;
}}

int main(int argc, char** argv) {{
    int min_r = argc > 1 ? sev_rank(argv[1]) : 1;
    std::string line;
    int matched = 0, total_ms = 0, err_cnt = 0;
    while (std::getline(std::cin, line)) {{
        if (line.empty()) continue;
        std::istringstream iss(line);
        std::string sev, tag;
        int ms = 0;
        if (iss >> sev >> tag >> ms) {{
            if (sev == "ERROR") ++err_cnt;
            if (sev_rank(sev) >= min_r) {{
                ++matched;
                total_ms += ms;
                std::cout << sev << ":" << tag << "=" << ms << "\\n";
            }}
        }}
    }}
    std::cerr << "matched=" << matched << " sum=" << total_ms << "\\n";
    return {exit_code_expr};
}}
"""
            tasks.append(_task(
                f"cpp-cli-log-p{pi}-{side}", "cpp-cli-log-aggregator", "cpp",
                source=src, execution_kind="cli", argv=[min_sev], stdin=stdin_logs,
                features=["cli", "stderr", "counterfactual"],
                pair_id=pid, pair_side=side, pair_kind="exit-code-on-error", category="cli",
            ))
    for vi, (stdin_logs, min_sev) in enumerate([
        ("INFO a 12\nWARN b 34\n", "INFO"),
        ("INFO a 12\nERROR z 99\n", "WARN"),
    ]):
        src = """#include <iostream>
#include <sstream>
#include <string>

int main(int argc, char** argv) {
    std::string want = argc > 1 ? argv[1] : "INFO";
    std::string line;
    int sum = 0;
    while (std::getline(std::cin, line)) {
        std::istringstream iss(line);
        std::string sev, key;
        int val = 0;
        if (iss >> sev >> key >> val) {
            if (want == "INFO" || sev == want || sev == "ERROR") {
                sum += val;
            }
        }
    }
    std::cout << "TOTAL=" << sum << "\\n";
    return 0;
}
"""
        tasks.append(_task(
            f"cpp-cli-log-v{vi}", "cpp-cli-log-aggregator", "cpp",
            source=src, execution_kind="cli", argv=[min_sev], stdin=stdin_logs,
            features=["cli"], category="cli",
        ))

    # 20. cpp-cli-rpn-calculator (6 tasks, 2 CF pairs + 2 variants)
    for pi, (expr_ok, expr_err) in enumerate([
        ("3 4 + 2 *\n", "5 0 /\n"),
        ("10 2 - 3 *\n", "4 +\n"),
    ]):
        pid = f"w11a-cpp-cli-rpn-{pi}"
        src = r"""#include <iostream>
#include <sstream>
#include <string>
#include <vector>

int main() {
    std::vector<int> st;
    std::string tok;
    while (std::cin >> tok) {
        if (tok == "+" || tok == "-" || tok == "*" || tok == "/") {
            if (st.size() < 2) {
                std::cerr << "underflow\n";
                return 1;
            }
            int b = st.back(); st.pop_back();
            int a = st.back(); st.pop_back();
            if (tok == "/" && b == 0) {
                std::cerr << "div_by_zero\n";
                return 2;
            }
            if (tok == "+") st.push_back(a + b);
            else if (tok == "-") st.push_back(a - b);
            else if (tok == "*") st.push_back(a * b);
            else st.push_back(a / b);
        } else {
            st.push_back(std::stoi(tok));
        }
    }
    if (st.size() != 1) {
        std::cerr << "bad_stack\n";
        return 3;
    }
    std::cout << st.back() << "\n";
    return 0;
}
"""
        for side, stdin_val in (("a", expr_ok), ("b", expr_err)):
            tasks.append(_task(
                f"cpp-cli-rpn-p{pi}-{side}", "cpp-cli-rpn-calculator", "cpp",
                source=src, execution_kind="cli", argv=[], stdin=stdin_val,
                features=["cli", "stderr", "counterfactual"],
                pair_id=pid, pair_side=side, pair_kind="valid-vs-error-stdin", category="cli",
            ))
    for vi, expr in enumerate(["7 2 * 5 -\n", "20 4 / 6 +\n"]):
        src = r"""#include <iostream>
#include <string>
#include <vector>

int main() {
    std::vector<int> st;
    std::string tok;
    while (std::cin >> tok) {
        if (tok == "+" || tok == "-" || tok == "*" || tok == "/") {
            int b = st.back(); st.pop_back();
            int a = st.back(); st.pop_back();
            st.push_back(tok == "+" ? a + b : tok == "-" ? a - b : tok == "*" ? a * b : a / b);
        } else {
            st.push_back(std::stoi(tok));
        }
    }
    std::cout << "ans=" << st.back() << "\n";
    return 0;
}
"""
        tasks.append(_task(
            f"cpp-cli-rpn-v{vi}", "cpp-cli-rpn-calculator", "cpp",
            source=src, execution_kind="cli", argv=[], stdin=expr,
            features=["cli"], category="cli",
        ))

    # 21. cpp-stateful-config-reconciler (6 tasks, 3 identical-prompt causal pairs, batched parallel reads!)
    reconciler_src = r"""#include "host.hpp"
#include <string>

std::string run(const std::string& svc) {
    auto env_name = host::env_get("APP_ENV").value_or("dev");
    auto base_cfg = host::fs_read_text("/etc/" + svc + ".conf").value_or("replicas=1");
    auto prev_ver = host::kv_get("ver:" + svc).value_or("0");
    int next_ver = std::stoi(prev_ver) + 1;
    std::string rendered = env_name + ";" + base_cfg + ";v=" + std::to_string(next_ver);
    host::fs_write_text("/var/run/" + svc + ".effective", rendered);
    host::kv_set("ver:" + svc, std::to_string(next_ver));
    return rendered;
}
"""
    for pi, (svc, world_a, world_b) in enumerate([
        (
            "gateway",
            {"env": {"APP_ENV": "prod"}, "fs": {"/etc/gateway.conf": "replicas=4"}, "kv": {"ver:gateway": "2"}},
            {"env": {"APP_ENV": "canary"}, "fs": {"/etc/gateway.conf": "replicas=2"}, "kv": {"ver:gateway": "9"}},
        ),
        (
            "worker",
            {"env": {"APP_ENV": "prod"}, "fs": {"/etc/worker.conf": "threads=8"}, "kv": {"ver:worker": "5"}},
            {"env": {"APP_ENV": "staging"}, "fs": {"/etc/worker.conf": "threads=2"}, "kv": {"ver:worker": "1"}},
        ),
        (
            "indexer",
            {"env": {"APP_ENV": "eu-west"}, "fs": {"/etc/indexer.conf": "batch=64"}, "kv": {"ver:indexer": "3"}},
            {"env": {"APP_ENV": "us-east"}, "fs": {"/etc/indexer.conf": "batch=16"}, "kv": {"ver:indexer": "7"}},
        ),
    ]):
        pid = f"w11a-cpp-stateful-cfg-{pi}"
        for side, iw in (("a", world_a), ("b", world_b)):
            tasks.append(_task(
                f"cpp-stateful-cfg-p{pi}-{side}", "cpp-stateful-config-reconciler", "cpp",
                source=reconciler_src, args=[svc],
                world_mode="stateful", initial_world=iw, batch_reads=True,
                features=["stateful-world", "batched-reads", "identical-prompt-pair", "counterfactual"],
                pair_id=pid, pair_side=side, pair_kind="identical-prompt-world-flip", category="stateful-io",
            ))

    # 22. cpp-stateful-http-feature-gate (6 tasks, 3 identical-prompt causal pairs, batched reads + HTTP!)
    gate_src = r"""#include "host.hpp"
#include <string>

std::string run(const std::string& feature) {
    auto region = host::env_get("REGION").value_or("us");
    auto policy = host::fs_read_text("/etc/flags/" + feature + ".flag").value_or("deny");
    auto check = host::http_get("https://flags.internal/v1/" + feature);
    bool allowed = (policy == "allow") && (check.status == 200) && (check.body == "on");
    std::string verdict = allowed ? ("ENABLED:" + region) : ("BLOCKED:" + region);
    host::kv_set("gate:" + feature, verdict);
    host::fs_write_text("/var/log/" + feature + ".decision", verdict);
    return verdict;
}
"""
    for pi, (feat, wa, ha, wb, hb) in enumerate([
        (
            "dark_mode",
            {"env": {"REGION": "us-west"}, "fs": {"/etc/flags/dark_mode.flag": "allow"}, "kv": {}},
            {"status": 200, "body": "on"},
            {"env": {"REGION": "us-west"}, "fs": {"/etc/flags/dark_mode.flag": "deny"}, "kv": {}},
            {"status": 200, "body": "off"},
        ),
        (
            "fast_checkout",
            {"env": {"REGION": "eu-central"}, "fs": {"/etc/flags/fast_checkout.flag": "allow"}, "kv": {}},
            {"status": 200, "body": "on"},
            {"env": {"REGION": "eu-central"}, "fs": {"/etc/flags/fast_checkout.flag": "allow"}, "kv": {}},
            {"status": 503, "body": "err"},
        ),
        (
            "smart_cache",
            {"env": {"REGION": "ap-south"}, "fs": {"/etc/flags/smart_cache.flag": "allow"}, "kv": {}},
            {"status": 200, "body": "on"},
            {"env": {"REGION": "ap-south"}, "fs": {"/etc/flags/smart_cache.flag": "deny"}, "kv": {}},
            {"status": 200, "body": "on"},
        ),
    ]):
        pid = f"w11a-cpp-stateful-http-{pi}"
        for side, iw, hresp in (("a", wa, ha), ("b", wb, hb)):
            tasks.append(_task(
                f"cpp-stateful-http-p{pi}-{side}", "cpp-stateful-http-feature-gate", "cpp",
                source=gate_src, args=[feat],
                world_mode="stateful", initial_world=iw, batch_reads=True,
                fixture_calls=[{
                    "operation": "http.request",
                    "arguments": [{"method": "GET", "url": f"https://flags.internal/v1/{feat}"}],
                    "status": "fulfilled",
                    "result": hresp,
                }],
                features=["stateful-world", "http", "batched-reads", "identical-prompt-pair", "counterfactual"],
                pair_id=pid, pair_side=side, pair_kind="identical-prompt-http-world-flip", category="stateful-io",
            ))

    return tasks


# ===========================================================================
# BASH + AWK + JQ TASK GENERATORS (22 families, 132 tasks, 54 counterfactual pairs)
# ===========================================================================

def build_bash_tasks() -> list[dict[str, Any]]:
    tasks: list[dict[str, Any]] = []

    # 1. bash-jq-select-and-fallback (6 tasks, 3 CF pairs: `//` vs null-check on false!)
    for pi, (payload,) in enumerate([
        ('[{"k":"a","v":false},{"k":"b","v":null},{"k":"c","v":"ok"}]\n',),
        ('[{"k":"x","v":0},{"k":"y","v":false},{"k":"z","v":null}]\n',),
        ('[{"k":"flag","v":false},{"k":"name","v":""}]\n',),
    ]):
        pid = f"w11a-bash-jq-alt-{pi}"
        for side, use_alt in (("a", True), ("b", False)):
            expr = '.[] | "\\(.k)=\\(.v // "DEF")"' if use_alt else '.[] | "\\(.k)=\\(if .v == null then "DEF" else .v end)"'
            src = f"""#!/usr/bin/env bash
set -euo pipefail
jq -r '{expr}'
"""
            tasks.append(_task(
                f"bash-jq-alt-p{pi}-{side}", "bash-jq-select-and-fallback", "bash",
                source=src, stdin=payload,
                features=["jq", "null-handling", "counterfactual"],
                pair_id=pid, pair_side=side, pair_kind="jq-alt-vs-null-check", category="jq",
            ))

    # 2. bash-jq-group-by-reduce (6 tasks, 2 CF pairs + 2 variants)
    for pi, (payload,) in enumerate([
        ('[{"team":"api","pts":12},{"team":"web","pts":7},{"team":"api","pts":18},{"team":"web","pts":9}]\n',),
        ('[{"team":"ml","pts":25},{"team":"db","pts":10},{"team":"ml","pts":20},{"team":"db","pts":14}]\n',),
    ]):
        pid = f"w11a-bash-jq-group-{pi}"
        for side, sort_desc in (("a", True), ("b", False)):
            order = "sort_by(-.total)" if sort_desc else "sort_by(.total)"
            src = f"""#!/usr/bin/env bash
set -euo pipefail
jq -c 'group_by(.team) | map({{team: .[0].team, count: length, total: (map(.pts) | add)}}) | {order}'
"""
            tasks.append(_task(
                f"bash-jq-grp-p{pi}-{side}", "bash-jq-group-by-reduce", "bash",
                source=src, stdin=payload,
                features=["jq", "group-by", "counterfactual"],
                pair_id=pid, pair_side=side, pair_kind="sort-order-flip", category="jq",
            ))
    for vi, payload in enumerate([
        '[3, 1, 4, 1, 5, 9]\n',
        '[10, -2, 7, 5]\n',
    ]):
        src = """#!/usr/bin/env bash
set -euo pipefail
jq -c 'reduce .[] as $x ({sum:0, max:null}; .sum += $x | .max = (if .max == null or $x > .max then $x else .max end))'
"""
        tasks.append(_task(
            f"bash-jq-grp-v{vi}", "bash-jq-group-by-reduce", "bash",
            source=src, stdin=payload, features=["jq", "reduce"], category="jq",
        ))

    # 3. bash-jq-update-walk-paths (6 tasks, 2 CF pairs + 2 variants)
    for pi, (payload,) in enumerate([
        ('{"svc":"auth","ports":[80,443],"debug":true,"meta":{"ver":1,"tmp":"drop"}}\n',),
        ('{"svc":"edge","ports":[8080,8443],"debug":false,"meta":{"ver":2,"tmp":"old"}}\n',),
    ]):
        pid = f"w11a-bash-jq-upd-{pi}"
        for side, del_tmp in (("a", True), ("b", False)):
            extra = " | del(.meta.tmp)" if del_tmp else " | .meta.ver += 10"
            src = f"""#!/usr/bin/env bash
set -euo pipefail
jq -c '.ports |= map(. + 1000){extra}'
"""
            tasks.append(_task(
                f"bash-jq-upd-p{pi}-{side}", "bash-jq-update-walk-paths", "bash",
                source=src, stdin=payload,
                features=["jq", "update", "counterfactual"],
                pair_id=pid, pair_side=side, pair_kind="jq-del-vs-patch", category="jq",
            ))
    for vi, payload in enumerate([
        '{"b_key":2,"a_key":1,"c_key":3}\n',
        '{"x":10,"y":20,"z":5}\n',
    ]):
        src = """#!/usr/bin/env bash
set -euo pipefail
jq -c 'with_entries(select(.value >= 2) | .value *= 3)'
"""
        tasks.append(_task(
            f"bash-jq-upd-v{vi}", "bash-jq-update-walk-paths", "bash",
            source=src, stdin=payload, features=["jq", "with-entries"], category="jq",
        ))

    # 4. bash-jq-tsv-csv-join (6 tasks, 2 CF pairs + 2 variants)
    for pi, (payload, min_price) in enumerate([
        ('{"rates":{"US":1,"EU":2},"orders":[{"id":1,"reg":"US","amt":50},{"id":2,"reg":"EU","amt":30}]}\n', "55"),
        ('{"rates":{"AP":3,"US":1},"orders":[{"id":7,"reg":"AP","amt":20},{"id":8,"reg":"US","amt":45}]}\n', "50"),
    ]):
        pid = f"w11a-bash-jq-join-{pi}"
        for side, apply_filter in (("a", True), ("b", False)):
            filt = " | select(.adj >= $min)" if apply_filter else ""
            src = f"""#!/usr/bin/env bash
set -euo pipefail
min_v="$1"
jq -r --argjson min "$min_v" '.rates as $r | .orders[] | . + {{adj: (.amt * ($r[.reg] // 1))}}{filt} | [.id, .reg, .adj] | @csv'
"""
            tasks.append(_task(
                f"bash-jq-join-p{pi}-{side}", "bash-jq-tsv-csv-join", "bash",
                source=src, argv=[min_price], stdin=payload,
                features=["jq", "csv", "join", "counterfactual"],
                pair_id=pid, pair_side=side, pair_kind="filter-on-vs-off", category="jq",
            ))
    for vi, payload in enumerate([
        '{"id":1,"name":"alpha"}\n{"id":2,"name":"beta"}\n',
        '{"id":9,"name":"delta"}\n{"id":4,"name":"gamma"}\n',
    ]):
        src = """#!/usr/bin/env bash
set -euo pipefail
jq -s -r 'sort_by(.id)[] | [.id, .name] | @tsv'
"""
        tasks.append(_task(
            f"bash-jq-join-v{vi}", "bash-jq-tsv-csv-join", "bash",
            source=src, stdin=payload, features=["jq", "slurp", "tsv"], category="jq",
        ))

    # 5. bash-awk-field-sep-ofs (6 tasks, 2 CF pairs + 2 variants)
    for pi, (data,) in enumerate([
        ("alice,10,eng\nbob,25,ops\n",),
        ("carol,40,sec\ndave,15,eng\n",),
    ]):
        pid = f"w11a-bash-awk-ofs-{pi}"
        for side, rebuild in (("a", True), ("b", False)):
            body = '{$1=$1; print}' if rebuild else '{print}'
            src = f"""#!/usr/bin/env bash
set -euo pipefail
awk -F, -v OFS='|' '{body}'
"""
            tasks.append(_task(
                f"bash-awk-ofs-p{pi}-{side}", "bash-awk-field-sep-ofs", "bash",
                source=src, stdin=data,
                features=["awk", "ofs", "counterfactual"],
                pair_id=pid, pair_side=side, pair_kind="awk-rebuild-record-vs-raw", category="awk",
            ))
    for vi, data in enumerate([
        "k1:10:20\nk2:5:15\n",
        "m1:3:9\nm2:8:4\n",
    ]):
        src = """#!/usr/bin/env bash
set -euo pipefail
awk -F: 'BEGIN {OFS=","} {$2 = $2 + $3; print $1, $2}'
"""
        tasks.append(_task(
            f"bash-awk-ofs-v{vi}", "bash-awk-field-sep-ofs", "bash",
            source=src, stdin=data, features=["awk", "ofs"], category="awk",
        ))

    # 6. bash-awk-assoc-aggregate (6 tasks, 2 CF pairs + 2 variants)
    for pi, (csv_in,) in enumerate([
        ("dept,sal\neng,100\nops,80\neng,140\nops,120\n",),
        ("dept,sal\nqa,70\ndev,150\nqa,90\ndev,110\n",),
    ]):
        pid = f"w11a-bash-awk-agg-{pi}"
        for side, skip_hdr in (("a", True), ("b", False)):
            cond = "NR>1" if skip_hdr else "NR>=1"
            src = f"""#!/usr/bin/env bash
set -euo pipefail
awk -F, '{cond} {{sum[$1]+=$2; cnt[$1]++}} END {{for (k in sum) printf "%s:%d:%d\\n", k, cnt[k], sum[k]}}' | sort
"""
            tasks.append(_task(
                f"bash-awk-agg-p{pi}-{side}", "bash-awk-assoc-aggregate", "bash",
                source=src, stdin=csv_in,
                features=["awk", "aggregation", "counterfactual"],
                pair_id=pid, pair_side=side, pair_kind="skip-header-vs-include", category="awk",
            ))
    for vi, data in enumerate([
        "a 10\nb 25\na 30\nb 5\n",
        "x 4\ny 9\nx 12\ny 3\n",
    ]):
        src = """#!/usr/bin/env bash
set -euo pipefail
awk '{if (!($1 in mx) || $2 > mx[$1]) mx[$1]=$2; tot[$1]+=$2} END {for (k in tot) printf "%s max=%d tot=%d\n", k, mx[k], tot[k]}' | sort
"""
        tasks.append(_task(
            f"bash-awk-agg-v{vi}", "bash-awk-assoc-aggregate", "bash",
            source=src, stdin=data, features=["awk", "aggregation"], category="awk",
        ))

    # 7. bash-awk-state-machine-blocks (6 tasks, 2 CF pairs + 2 variants)
    for pi, (ini_in,) in enumerate([
        ("[db]\nhost=pg1\nport=5432\n[cache]\nhost=redis1\nport=6379\n",),
        ("[api]\nworkers=4\nport=8080\n[worker]\nworkers=8\nport=9090\n",),
    ]):
        pid = f"w11a-bash-awk-fsm-{pi}"
        for side, target_sec in (("a", "db" if pi == 0 else "api"), ("b", "cache" if pi == 0 else "worker")):
            src = f"""#!/usr/bin/env bash
set -euo pipefail
awk -v want="[{target_sec}]" '
  /^\\[/ {{ active = ($0 == want); next }}
  active && /=/ {{ print $0 }}
'
"""
            tasks.append(_task(
                f"bash-awk-fsm-p{pi}-{side}", "bash-awk-state-machine-blocks", "bash",
                source=src, stdin=ini_in,
                features=["awk", "state-machine", "counterfactual"],
                pair_id=pid, pair_side=side, pair_kind="section-filter-flip", category="awk",
            ))
    for vi, log_in in enumerate([
        "START job1\nSTEP a\nSTEP b\nEND\nSKIP x\nSTART job2\nSTEP c\nEND\n",
        "NOISE\nSTART runA\nSTEP 1\nEND\n",
    ]):
        src = """#!/usr/bin/env bash
set -euo pipefail
awk '/^START / {job=$2; inb=1; next} /^END$/ {inb=0; next} inb {print job ":" $2}'
"""
        tasks.append(_task(
            f"bash-awk-fsm-v{vi}", "bash-awk-state-machine-blocks", "bash",
            source=src, stdin=log_in, features=["awk", "state-machine"], category="awk",
        ))

    # 8. bash-awk-two-pass-join (6 tasks, 2 CF pairs + 2 variants)
    for pi, (rates, txns) in enumerate([
        ("USD,1\nEUR,2\n", "t1,USD,50\nt2,EUR,30\nt3,GBP,10\n"),
        ("A,10\nB,5\n", "x1,A,4\nx2,B,6\nx3,C,7\n"),
    ]):
        pid = f"w11a-bash-awk-join-{pi}"
        for side, inner_join in (("a", True), ("b", False)):
            body = 'if ($2 in r) printf "%s=%d\\n", $1, $3 * r[$2]' if inner_join else 'mult = ($2 in r) ? r[$2] : 1; printf "%s=%d\\n", $1, $3 * mult'
            src = f"""#!/usr/bin/env bash
set -euo pipefail
awk -F, 'NR==FNR {{r[$1]=$2; next}} {{ {body} }}' data/rates.csv data/txns.csv
"""
            tasks.append(_task(
                f"bash-awk-join-p{pi}-{side}", "bash-awk-two-pass-join", "bash",
                source=src, world_mode="scripted",
                initial_world={"fs": {"data/rates.csv": rates, "data/txns.csv": txns}},
                features=["awk", "two-pass-join", "counterfactual"],
                pair_id=pid, pair_side=side, pair_kind="inner-vs-left-join", category="awk",
            ))
    for vi, (m1, m2) in enumerate([
        ("u1:alice\nu2:bob\n", "u2:login\nu1:logout\n"),
        ("k1:red\nk2:blue\n", "k1:flag\nk2:pin\n"),
    ]):
        src = """#!/usr/bin/env bash
set -euo pipefail
awk -F: 'NR==FNR {name[$1]=$2; next} {print name[$1] "->" $2}' data/users.txt data/events.txt
"""
        tasks.append(_task(
            f"bash-awk-join-v{vi}", "bash-awk-two-pass-join", "bash",
            source=src, world_mode="scripted",
            initial_world={"fs": {"data/users.txt": m1, "data/events.txt": m2}},
            features=["awk", "two-pass-join"], category="awk",
        ))

    # 9. bash-param-expansion-defaults (6 tasks, 3 CF pairs: :- vs -, # vs ##, % vs %%)
    # Pair 0: :- vs - on empty string!
    for side, colon in (("a", True), ("b", False)):
        op = ":-" if colon else "-"
        src = f"""#!/usr/bin/env bash
x=""
echo "empty=[${{x{op}FALLBACK}}]"
unset y
echo "unset=[${{y{op}FALLBACK}}]"
"""
        tasks.append(_task(
            f"bash-pexp-p0-{side}", "bash-param-expansion-defaults", "bash",
            source=src, features=["param-expansion", "counterfactual"],
            pair_id="w11a-bash-pexp-0", pair_side=side, pair_kind="colon-dash-vs-dash", category="bash-semantics",
        ))
    # Pair 1: # vs ## (shortest vs longest prefix strip)
    for side, greedy in (("a", True), ("b", False)):
        op = "##" if greedy else "#"
        src = f"""#!/usr/bin/env bash
p="/var/log/app/service.tar.gz"
echo "${{p{op}*/}}"
"""
        tasks.append(_task(
            f"bash-pexp-p1-{side}", "bash-param-expansion-defaults", "bash",
            source=src, features=["param-expansion", "counterfactual"],
            pair_id="w11a-bash-pexp-1", pair_side=side, pair_kind="longest-vs-shortest-prefix", category="bash-semantics",
        ))
    # Pair 2: % vs %% (shortest vs longest suffix strip)
    for side, greedy in (("a", True), ("b", False)):
        op = "%%" if greedy else "%"
        src = f"""#!/usr/bin/env bash
f="archive.2026.tar.gz"
echo "${{f{op}.*}}"
"""
        tasks.append(_task(
            f"bash-pexp-p2-{side}", "bash-param-expansion-defaults", "bash",
            source=src, features=["param-expansion", "counterfactual"],
            pair_id="w11a-bash-pexp-2", pair_side=side, pair_kind="longest-vs-shortest-suffix", category="bash-semantics",
        ))

    # 10. bash-quoting-ifs-wordsplit (6 tasks, 3 CF pairs: quoted vs unquoted & @ vs *)
    for pi, (arg_str,) in enumerate([("one   two  three",), ("alpha beta  gamma delta",)]):
        pid = f"w11a-bash-quote-{pi}"
        for side, quoted in (("a", True), ("b", False)):
            call = 'count_args "$msg"' if quoted else "count_args $msg"
            src = f"""#!/usr/bin/env bash
set -euo pipefail
count_args() {{ echo "argc=$# first=$1"; }}
msg="$1"
{call}
"""
            tasks.append(_task(
                f"bash-quote-p{pi}-{side}", "bash-quoting-ifs-wordsplit", "bash",
                source=src, argv=[arg_str],
                features=["quoting", "word-splitting", "counterfactual"],
                pair_id=pid, pair_side=side, pair_kind="quoted-vs-unquoted-expansion", category="bash-semantics",
            ))
    for side, use_at in (("a", True), ("b", False)):
        exp_arr = '"${items[@]}"' if use_at else '"${items[*]}"'
        src = f"""#!/usr/bin/env bash
set -euo pipefail
IFS=,
items=("red blue" "green" "yellow orange")
n=0
for x in {exp_arr}; do
  n=$((n + 1))
  echo "$n:$x"
done
"""
        tasks.append(_task(
            f"bash-quote-p2-{side}", "bash-quoting-ifs-wordsplit", "bash",
            source=src, features=["quoting", "ifs", "arrays", "counterfactual"],
            pair_id="w11a-bash-quote-2", pair_side=side, pair_kind="array-at-vs-star", category="bash-semantics",
        ))

    # 11. bash-pipefail-errexit-traps (6 tasks, 3 CF pairs: pipefail on vs off, set -e with ||)
    for pi, (fail_rc,) in enumerate([(1,), (3,)]):
        pid = f"w11a-bash-pipefail-{pi}"
        for side, pipefail_on in (("a", True), ("b", False)):
            pf = "set -o pipefail" if pipefail_on else "set +o pipefail"
            src = f"""#!/usr/bin/env bash
{pf}
(echo "ok"; exit {fail_rc}) | tr 'a-z' 'A-Z'
rc=$?
echo "rc=$rc ps=${{PIPESTATUS[*]}}"
exit $rc
"""
            tasks.append(_task(
                f"bash-pf-p{pi}-{side}", "bash-pipefail-errexit-traps", "bash",
                source=src, features=["pipefail", "pipestatus", "counterfactual"],
                pair_id=pid, pair_side=side, pair_kind="pipefail-on-vs-off", category="bash-semantics",
            ))
    for side, guarded in (("a", True), ("b", False)):
        cmd = 'false || echo "recovered"' if guarded else 'false\necho "unreachable"'
        src = f"""#!/usr/bin/env bash
set -e
echo "start"
{cmd}
echo "end"
"""
        tasks.append(_task(
            f"bash-pf-p2-{side}", "bash-pipefail-errexit-traps", "bash",
            source=src, features=["errexit", "counterfactual"],
            pair_id="w11a-bash-pipefail-2", pair_side=side, pair_kind="errexit-guarded-vs-abort", category="bash-semantics",
        ))

    # 12. bash-subshell-scope-mutation (6 tasks, 3 CF pairs: pipe subshell vs process substitution / here-string!)
    for pi, (lines_in,) in enumerate([
        ("10\n20\n30\n",),
        ("5\n15\n25\n35\n",),
        ("7\n8\n9\n",),
    ]):
        pid = f"w11a-bash-subshell-{pi}"
        for side, in_current_shell in (("a", True), ("b", False)):
            if in_current_shell:
                loop = """while IFS= read -r n; do
  sum=$((sum + n))
  cnt=$((cnt + 1))
done < <(cat)"""
            else:
                loop = """cat | while IFS= read -r n; do
  sum=$((sum + n))
  cnt=$((cnt + 1))
done"""
            src = f"""#!/usr/bin/env bash
set -euo pipefail
sum=0
cnt=0
{loop}
echo "cnt=$cnt sum=$sum"
"""
            tasks.append(_task(
                f"bash-sub-p{pi}-{side}", "bash-subshell-scope-mutation", "bash",
                source=src, stdin=lines_in,
                features=["subshell", "process-substitution", "counterfactual"],
                pair_id=pid, pair_side=side, pair_kind="current-shell-vs-pipe-subshell", category="bash-semantics",
            ))

    # 13. bash-assoc-arrays-and-nameref (6 tasks, 2 CF pairs + 2 variants)
    for pi, (words,) in enumerate([
        (["go", "py", "go", "sh", "py", "go"],),
        (["a", "b", "c", "a", "b"],),
    ]):
        pid = f"w11a-bash-assoc-{pi}"
        for side, min_cnt in (("a", 2), ("b", 1)):
            src = f"""#!/usr/bin/env bash
set -euo pipefail
declare -A freq=()
for w in "$@"; do
  freq["$w"]=$(( ${{freq["$w"]:-0}} + 1 ))
done
for k in $(printf '%s\\n' "${{!freq[@]}}" | sort); do
  if (( freq["$k"] >= {min_cnt} )); then
    echo "$k=${{freq[$k]}}"
  fi
done
"""
            tasks.append(_task(
                f"bash-assoc-p{pi}-{side}", "bash-assoc-arrays-and-nameref", "bash",
                source=src, argv=words,
                features=["assoc-arrays", "counterfactual"],
                pair_id=pid, pair_side=side, pair_kind="threshold-flip", category="bash-semantics",
            ))
    for vi, (a, b) in enumerate([("12", "30"), ("7", "19")]):
        src = """#!/usr/bin/env bash
set -euo pipefail
bump_ref() {
  local -n target="$1"
  local delta="$2"
  target=$((target + delta))
}
x="$1"
bump_ref x "$2"
echo "x=$x"
"""
        tasks.append(_task(
            f"bash-assoc-v{vi}", "bash-assoc-arrays-and-nameref", "bash",
            source=src, argv=[a, b], features=["nameref"], category="bash-semantics",
        ))

    # 14. bash-functions-local-return (6 tasks, 2 CF pairs + 2 variants)
    for pi, (init_v,) in enumerate([(10,), (25,)]):
        pid = f"w11a-bash-local-{pi}"
        for side, use_local in (("a", True), ("b", False)):
            decl = "local x=$((x + 5))" if use_local else "x=$((x + 5))"
            src = f"""#!/usr/bin/env bash
set -euo pipefail
x={init_v}
mutate() {{
  {decl}
  echo "inside=$x"
}}
mutate
echo "outside=$x"
"""
            tasks.append(_task(
                f"bash-local-p{pi}-{side}", "bash-functions-local-return", "bash",
                source=src, features=["functions", "scoping", "counterfactual"],
                pair_id=pid, pair_side=side, pair_kind="local-vs-global-mutation", category="bash-semantics",
            ))
    for vi, n in enumerate(["5", "6"]):
        src = """#!/usr/bin/env bash
set -euo pipefail
fact() {
  local k="$1"
  if (( k <= 1 )); then echo 1; return 0; fi
  local sub
  sub=$(fact $((k - 1)))
  echo $((k * sub))
}
fact "$1"
"""
        tasks.append(_task(
            f"bash-local-v{vi}", "bash-functions-local-return", "bash",
            source=src, argv=[n], features=["functions", "recursion"], category="bash-semantics",
        ))

    # 15. bash-case-glob-extglob (6 tasks, 2 CF pairs + 2 variants)
    for pi, (items,) in enumerate([
        (["app.cpp", "util.hpp", "run.sh", "notes.txt"],),
        (["main.sh", "filter.awk", "types.hpp", "core.cpp"],),
    ]):
        pid = f"w11a-bash-case-{pi}"
        for side, match_headers in (("a", True), ("b", False)):
            cpp_pat = "*.cpp|*.hpp" if match_headers else "*.cpp"
            src = f"""#!/usr/bin/env bash
set -euo pipefail
for f in "$@"; do
  case "$f" in
    {cpp_pat}) echo "$f:cpp" ;;
    *.sh|*.awk) echo "$f:shell" ;;
    *) echo "$f:other" ;;
  esac
done
"""
            tasks.append(_task(
                f"bash-case-p{pi}-{side}", "bash-case-glob-extglob", "bash",
                source=src, argv=items,
                features=["case", "glob", "counterfactual"],
                pair_id=pid, pair_side=side, pair_kind="case-pattern-flip", category="bash-semantics",
            ))
    for vi, line in enumerate(["v2.14.3-rc1", "v10.0.8-stable"]):
        src = """#!/usr/bin/env bash
set -euo pipefail
s="$1"
if [[ "$s" =~ ^v([0-9]+)\\.([0-9]+)\\.([0-9]+)-([a-z0-9]+)$ ]]; then
  echo "maj=${BASH_REMATCH[1]} min=${BASH_REMATCH[2]} pat=${BASH_REMATCH[3]} tag=${BASH_REMATCH[4]}"
else
  echo "nomatch"
  exit 1
fi
"""
        tasks.append(_task(
            f"bash-case-v{vi}", "bash-case-glob-extglob", "bash",
            source=src, argv=[line], features=["regex", "bash-rematch"], category="bash-semantics",
        ))

    # 16. bash-fd-redirection-order (6 tasks, 3 CF pairs: 2>&1 >/dev/null vs >/dev/null 2>&1!)
    for pi, (out_msg, err_msg) in enumerate([
        ("hello-out", "hello-err"),
        ("data-ok", "warn-slow"),
        ("line1", "diag-fatal"),
    ]):
        pid = f"w11a-bash-redir-{pi}"
        for side, keep_err_on_stdout in (("a", True), ("b", False)):
            redir = "2>&1 >/dev/null" if keep_err_on_stdout else ">/dev/null 2>&1"
            src = f"""#!/usr/bin/env bash
emit() {{
  echo "{out_msg}"
  echo "{err_msg}" >&2
}}
emit {redir}
"""
            tasks.append(_task(
                f"bash-redir-p{pi}-{side}", "bash-fd-redirection-order", "bash",
                source=src, features=["redirections", "stderr", "counterfactual"],
                pair_id=pid, pair_side=side, pair_kind="redir-order-flip", category="bash-semantics",
            ))

    # 17. bash-pipeline-jq-awk-devops (6 tasks, 2 CF pairs + 2 variants)
    for pi, (jsonl_in, top_n) in enumerate([
        ('{"svc":"api","ms":120,"ok":true}\n{"svc":"api","ms":300,"ok":false}\n{"svc":"db","ms":80,"ok":true}\n{"svc":"db","ms":90,"ok":true}\n{"svc":"web","ms":210,"ok":true}\n', "2"),
        ('{"svc":"auth","ms":50,"ok":true}\n{"svc":"pay","ms":400,"ok":true}\n{"svc":"pay","ms":100,"ok":false}\n{"svc":"search","ms":180,"ok":true}\n', "2"),
    ]):
        pid = f"w11a-bash-devops-{pi}"
        for side, only_ok in (("a", True), ("b", False)):
            sel = "select(.ok) | " if only_ok else ""
            src = f"""#!/usr/bin/env bash
set -euo pipefail
top_n="$1"
jq -r '{sel}"\\(.svc),\\(.ms)"' \\
  | awk -F, '{{s[$1]+=$2; c[$1]++}} END {{for (k in s) printf "%s,%d,%d\\n", k, c[k], s[k]}}' \\
  | sort -t, -k3,3nr -k1,1 \\
  | head -n "$top_n"
"""
            tasks.append(_task(
                f"bash-devops-p{pi}-{side}", "bash-pipeline-jq-awk-devops", "bash",
                source=src, argv=[top_n], stdin=jsonl_in,
                features=["jq", "awk", "pipeline", "counterfactual"],
                pair_id=pid, pair_side=side, pair_kind="jq-select-ok-vs-all", category="pipeline",
            ))
    for vi, jsonl_in in enumerate([
        '{"host":"h1","cpu":40}\n{"host":"h2","cpu":85}\n{"host":"h3","cpu":65}\n',
        '{"host":"n1","cpu":92}\n{"host":"n2","cpu":30}\n{"host":"n3","cpu":77}\n',
    ]):
        src = """#!/usr/bin/env bash
set -euo pipefail
jq -r 'select(.cpu >= 60) | "\\(.host):\\(.cpu)"' | sort | jq -R -s -c 'split("\n") | map(select(length > 0))'
"""
        tasks.append(_task(
            f"bash-devops-v{vi}", "bash-pipeline-jq-awk-devops", "bash",
            source=src, stdin=jsonl_in, features=["jq", "pipeline"], category="pipeline",
        ))

    # 18. bash-multifile-sourced-lib (6 tasks, 2 CF pairs + 2 variants)
    for pi, (vals,) in enumerate([(["10", "25", "40"],), (["5", "12", "18"],)]):
        pid = f"w11a-bash-mf-lib-{pi}"
        for side, double_bonus in (("a", True), ("b", False)):
            mult = "2" if double_bonus else "1"
            files = {
                "lib/math.sh": f"""#!/usr/bin/env bash
SCALE={mult}

scale_val() {{
  local v="$1"
  echo $(( v * SCALE + 3 ))
}}
""",
                "lib/fmt.sh": """#!/usr/bin/env bash
fmt_pair() {
  printf "%s->%s\\n" "$1" "$2"
}
""",
                "main.sh": """#!/usr/bin/env bash
set -euo pipefail
source "$(dirname "$0")/lib/math.sh"
source "$(dirname "$0")/lib/fmt.sh"
sum=0
for n in "$@"; do
  out=$(scale_val "$n")
  fmt_pair "$n" "$out"
  sum=$((sum + out))
done
echo "SUM=$sum"
""",
            }
            tasks.append(_task(
                f"bash-mf-lib-p{pi}-{side}", "bash-multifile-sourced-lib", "bash",
                files=files, entry_file="main.sh", argv=vals,
                features=["multifile", "code-load", "source", "counterfactual"],
                pair_id=pid, pair_side=side, pair_kind="lib-scale-flip", category="multifile",
            ))
    for vi, argv_in in enumerate([["alpha", "beta"], ["foo", "bar", "baz"]]):
        files = {
            "lib/str.sh": """#!/usr/bin/env bash
upper_len() {
  local s="$1"
  local up="${s^^}"
  echo "${up}:${#s}"
}
""",
            "run.sh": """#!/usr/bin/env bash
set -euo pipefail
source "$(dirname "$0")/lib/str.sh"
for w in "$@"; do
  upper_len "$w"
done
""",
        }
        tasks.append(_task(
            f"bash-mf-lib-v{vi}", "bash-multifile-sourced-lib", "bash",
            files=files, entry_file="run.sh", argv=argv_in,
            code_load_plan=[
                {"path": "lib/str.sh", "mode": "outline"},
                {"path": "lib/str.sh"},
            ],
            features=["multifile", "code-load", "code-load-outline"], category="multifile",
        ))

    # 19. bash-multifile-awk-jq-modules (6 tasks, 2 CF pairs + 2 variants)
    for pi, (json_in,) in enumerate([
        ('[{"env":"prod","cost":40},{"env":"dev","cost":15},{"env":"prod","cost":60}]\n',),
        ('[{"env":"prod","cost":25},{"env":"staging","cost":35},{"env":"prod","cost":75}]\n',),
    ]):
        pid = f"w11a-bash-mf-awkjq-{pi}"
        for side, prod_only in (("a", True), ("b", False)):
            jq_filter = '.[] | select(.env == "prod") | "\\(.env),\\(.cost)"\n' if prod_only else '.[] | "\\(.env),\\(.cost)"\n'
            files = {
                "filters/extract.jq": jq_filter,
                "filters/rollup.awk": 'BEGIN {FS=","} {sum[$1]+=$2; n[$1]++} END {for (k in sum) printf "%s:%d:%d\\n", k, n[k], sum[k]}\n',
                "run.sh": """#!/usr/bin/env bash
set -euo pipefail
jq -r -f filters/extract.jq | awk -f filters/rollup.awk | sort
""",
            }
            tasks.append(_task(
                f"bash-mf-awkjq-p{pi}-{side}", "bash-multifile-awk-jq-modules", "bash",
                files=files, entry_file="run.sh", stdin=json_in,
                features=["multifile", "code-load", "jq", "awk", "counterfactual"],
                pair_id=pid, pair_side=side, pair_kind="jq-filter-file-flip", category="multifile",
            ))
    for vi, csv_in in enumerate([
        "eng,120\nops,80\neng,30\n",
        "sec,55\nweb,45\nsec,95\n",
    ]):
        files = {
            "filters/sum.awk": 'BEGIN {FS=","} {t[$1]+=$2} END {for (k in t) print k "=" t[k]}\n',
            "run.sh": """#!/usr/bin/env bash
set -euo pipefail
awk -f filters/sum.awk | sort
""",
        }
        tasks.append(_task(
            f"bash-mf-awkjq-v{vi}", "bash-multifile-awk-jq-modules", "bash",
            files=files, entry_file="run.sh", stdin=csv_in,
            features=["multifile", "code-load", "awk"], category="multifile",
        ))

    # 20. bash-stateful-fs-log-rotate (6 tasks, 3 identical-prompt causal pairs + fs.unlink!)
    log_rotate_src = """#!/usr/bin/env bash
set -euo pipefail
mkdir -p out
awk -v lvl="$MIN_LEVEL" '
  BEGIN { rank["INFO"]=1; rank["WARN"]=2; rank["ERROR"]=3 }
  rank[$1] >= rank[lvl] { print $0 }
' data/app.log > out/filtered.log
rm -f data/stale.tmp
wc -l < out/filtered.log | tr -d ' '
"""
    for pi, (wa, wb) in enumerate([
        (
            {"env": {"MIN_LEVEL": "WARN"}, "fs": {"data/app.log": "INFO ok\nWARN slow\nERROR fail\n", "data/stale.tmp": "old"}},
            {"env": {"MIN_LEVEL": "ERROR"}, "fs": {"data/app.log": "INFO ok\nWARN slow\nERROR fail\n", "data/stale.tmp": "old"}},
        ),
        (
            {"env": {"MIN_LEVEL": "INFO"}, "fs": {"data/app.log": "INFO a\nWARN b\n", "data/stale.tmp": "x"}},
            {"env": {"MIN_LEVEL": "WARN"}, "fs": {"data/app.log": "INFO a\nWARN b\nERROR c\n", "data/stale.tmp": "x"}},
        ),
        (
            {"env": {"MIN_LEVEL": "WARN"}, "fs": {"data/app.log": "INFO init\nINFO ready\n", "data/stale.tmp": "t1"}},
            {"env": {"MIN_LEVEL": "WARN"}, "fs": {"data/app.log": "WARN disk\nERROR full\n", "data/stale.tmp": "t2"}},
        ),
    ]):
        pid = f"w11a-bash-stateful-log-{pi}"
        for side, iw in (("a", wa), ("b", wb)):
            tasks.append(_task(
                f"bash-stateful-log-p{pi}-{side}", "bash-stateful-fs-log-rotate", "bash",
                source=log_rotate_src, world_mode="stateful", initial_world=iw, batch_reads=True,
                features=["stateful-world", "awk", "fs-unlink", "batched-reads", "identical-prompt-pair", "counterfactual"],
                pair_id=pid, pair_side=side, pair_kind="identical-prompt-world-flip", category="stateful-io",
            ))

    # 21. bash-stateful-json-config-patch (6 tasks, 3 identical-prompt causal pairs!)
    json_patch_src = """#!/usr/bin/env bash
set -euo pipefail
mkdir -p out
jq -s -c --arg env "$DEPLOY_ENV" '(.[0] * .[1]) + {env: $env}' data/base.json data/override.json > out/effective.json
jq -r '"\\(.env):\\(.replicas):\\(.feature)"' out/effective.json
"""
    for pi, (wa, wb) in enumerate([
        (
            {
                "env": {"DEPLOY_ENV": "prod"},
                "fs": {"data/base.json": '{"replicas":2,"feature":"v1"}', "data/override.json": '{"replicas":6}'},
            },
            {
                "env": {"DEPLOY_ENV": "staging"},
                "fs": {"data/base.json": '{"replicas":2,"feature":"v1"}', "data/override.json": '{"feature":"v2"}'},
            },
        ),
        (
            {
                "env": {"DEPLOY_ENV": "eu"},
                "fs": {"data/base.json": '{"replicas":3,"feature":"alpha"}', "data/override.json": '{"replicas":5,"feature":"beta"}'},
            },
            {
                "env": {"DEPLOY_ENV": "us"},
                "fs": {"data/base.json": '{"replicas":3,"feature":"alpha"}', "data/override.json": '{}'},
            },
        ),
        (
            {
                "env": {"DEPLOY_ENV": "canary"},
                "fs": {"data/base.json": '{"replicas":1,"feature":"on"}', "data/override.json": '{"replicas":4}'},
            },
            {
                "env": {"DEPLOY_ENV": "canary"},
                "fs": {"data/base.json": '{"replicas":1,"feature":"off"}', "data/override.json": '{"replicas":2}'},
            },
        ),
    ]):
        pid = f"w11a-bash-stateful-json-{pi}"
        for side, iw in (("a", wa), ("b", wb)):
            tasks.append(_task(
                f"bash-stateful-json-p{pi}-{side}", "bash-stateful-json-config-patch", "bash",
                source=json_patch_src, world_mode="stateful", initial_world=iw, batch_reads=True,
                features=["stateful-world", "jq", "batched-reads", "identical-prompt-pair", "counterfactual"],
                pair_id=pid, pair_side=side, pair_kind="identical-prompt-world-flip", category="stateful-io",
            ))

    # 22. bash-stateful-csv-etl-pipeline (6 tasks, 3 identical-prompt causal pairs + awk + jq + unlink!)
    etl_src = """#!/usr/bin/env bash
set -euo pipefail
mkdir -p out
awk -F, -v min="$MIN_TOTAL" '
  NR==FNR { mult[$1]=$2; next }
  { sum[$1] += $2 * (mult[$1] ? mult[$1] : 1) }
  END { for (k in sum) if (sum[k] >= min) printf "%s\\t%d\\n", k, sum[k] }
' data/rates.csv data/orders.csv \
  | sort \
  | jq -R -s -c 'split("\n") | map(select(length > 0) | split("\t") | {item: .[0], total: (.[1] | tonumber)})' \
  > out/report.json
rm -f data/lock.tmp
cat out/report.json
"""
    for pi, (wa, wb) in enumerate([
        (
            {
                "env": {"MIN_TOTAL": "100"},
                "fs": {"data/rates.csv": "cpu,20\nram,10\n", "data/orders.csv": "cpu,4\ncpu,3\nram,5\n", "data/lock.tmp": "1"},
            },
            {
                "env": {"MIN_TOTAL": "40"},
                "fs": {"data/rates.csv": "cpu,20\nram,10\n", "data/orders.csv": "cpu,1\nram,5\n", "data/lock.tmp": "1"},
            },
        ),
        (
            {
                "env": {"MIN_TOTAL": "50"},
                "fs": {"data/rates.csv": "ssd,15\nhdd,5\n", "data/orders.csv": "ssd,4\nhdd,8\n", "data/lock.tmp": "2"},
            },
            {
                "env": {"MIN_TOTAL": "30"},
                "fs": {"data/rates.csv": "ssd,15\nhdd,5\n", "data/orders.csv": "ssd,4\nhdd,8\n", "data/lock.tmp": "2"},
            },
        ),
        (
            {
                "env": {"MIN_TOTAL": "80"},
                "fs": {"data/rates.csv": "gpu,50\nnic,20\n", "data/orders.csv": "gpu,2\nnic,3\n", "data/lock.tmp": "3"},
            },
            {
                "env": {"MIN_TOTAL": "50"},
                "fs": {"data/rates.csv": "gpu,50\nnic,20\n", "data/orders.csv": "gpu,1\nnic,4\n", "data/lock.tmp": "3"},
            },
        ),
    ]):
        pid = f"w11a-bash-stateful-etl-{pi}"
        for side, iw in (("a", wa), ("b", wb)):
            tasks.append(_task(
                f"bash-stateful-etl-p{pi}-{side}", "bash-stateful-csv-etl-pipeline", "bash",
                source=etl_src, world_mode="stateful", initial_world=iw, batch_reads=True,
                features=["stateful-world", "awk", "jq", "fs-unlink", "batched-reads", "identical-prompt-pair", "counterfactual"],
                pair_id=pid, pair_side=side, pair_kind="identical-prompt-world-flip", category="stateful-io",
            ))

    return tasks


# ===========================================================================
# Verification, 2x Live Bridge Replay, and 5-Axis Zero-Leakage Audit
# ===========================================================================

def _export_one_task(task: dict[str, Any]) -> dict[str, Any]:
    exported = export_multilang_example(task, trace_format="compact", reasoning_channel="thinking")
    toks = _measure_row_tokens(exported["messages"])
    exported["metadata"].update(toks)
    exported["split_component"] = exported["family"]
    return exported


def _verify_rows_via_live_bridge(rows: list[dict[str, Any]], hash_seed: str) -> dict[str, str]:
    env = {**os.environ, "PYTHONHASHSEED": hash_seed}
    proc = subprocess.Popen(
        [sys.executable, str(_REPO_ROOT / "tools" / "tinker-execution-py.py")],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    assert proc.stdin is not None and proc.stdout is not None
    seq = 0

    def req(op: str, **payload: Any) -> dict[str, Any]:
        nonlocal seq
        seq += 1
        proc.stdin.write(_json_compact({"id": seq, "op": op, **payload}) + "\n")
        proc.stdin.flush()
        raw = proc.stdout.readline()
        if not raw:
            err = proc.stderr.read() if proc.stderr else ""
            raise RuntimeError(f"Bridge closed unexpectedly during {op}: {err}")
        resp = json.loads(raw)
        if not resp.get("ok"):
            raise RuntimeError(f"Bridge op {op} failed: {resp}")
        return resp["result"]

    digests: dict[str, str] = {}
    try:
        for row in rows:
            st = req("start", task=row["task"])
            sid = st["sessionId"]
            init_msgs = st["messages"]
            if row["messages"][: len(init_msgs)] != init_msgs:
                raise RuntimeError(f"Initial messages mismatch on {row['id']} (seed={hash_seed})")
            idx = len(init_msgs)
            obs_acc: list[dict[str, Any]] = []
            while idx < len(row["messages"]):
                msg = row["messages"][idx]
                idx += 1
                if msg.get("role") != "assistant":
                    raise RuntimeError(f"Expected assistant message at {idx - 1} in {row['id']}")
                step_res = req("step", sessionId=sid, action=msg)
                for obs in step_res.get("messages") or []:
                    if idx >= len(row["messages"]) or row["messages"][idx] != obs:
                        raise RuntimeError(f"Observation mismatch on {row['id']} (seed={hash_seed})")
                    obs_acc.append(obs)
                    idx += 1
                if step_res.get("done"):
                    if not step_res["grade"]["success"]:
                        raise RuntimeError(f"Replay grade failed on {row['id']}: {step_res['grade']}")
                    break
            gr = req("grade", sessionId=sid)
            if not gr.get("success"):
                raise RuntimeError(f"Final grade failed on {row['id']}: {gr}")
            req("close", sessionId=sid)
            digests[row["id"]] = _sha256([row["sourceHash"], init_msgs, obs_acc, gr["success"]])
    finally:
        if proc.stdin:
            proc.stdin.close()
        if proc.stdout:
            proc.stdout.close()
        if proc.stderr:
            proc.stderr.close()
        proc.wait(timeout=10)

    return digests


def _load_forbidden_audit_sets(
    reb_benchmark_path: Path,
    reb_manifest_path: Path,
    eval_manifest_path: Path,
) -> dict[str, set[str]]:
    reb_ids: set[str] = set()
    reb_families: set[str] = set()
    reb_hashes: set[str] = set()
    reb_splits: set[str] = set()
    reb_pairs: set[str] = set()
    reb_repos: set[str] = set()

    if reb_benchmark_path.exists():
        with reb_benchmark_path.open("r", encoding="utf-8") as fh:
            for line in fh:
                if not line.strip():
                    continue
                r = json.loads(line)
                if r.get("id"):
                    reb_ids.add(str(r["id"]))
                if r.get("family"):
                    reb_families.add(str(r["family"]))
                if r.get("sourceHash"):
                    reb_hashes.add(str(r["sourceHash"]))
                if r.get("split_component"):
                    reb_splits.add(str(r["split_component"]))
                if r.get("pair_id"):
                    reb_pairs.add(str(r["pair_id"]))
                m = r.get("metadata") or {}
                if m.get("pairId"):
                    reb_pairs.add(str(m["pairId"]))
                if m.get("repo"):
                    reb_repos.add(str(m["repo"]).lower())

    if reb_manifest_path.exists():
        mf = json.loads(reb_manifest_path.read_text(encoding="utf-8"))
        for track in (mf.get("tracks") or {}).values():
            for pid in track.get("pair_ids") or []:
                reb_pairs.add(str(pid))

    eval_ids: set[str] = set()
    if eval_manifest_path.exists():
        em = json.loads(eval_manifest_path.read_text(encoding="utf-8"))
        for split_ids in (em.get("splits") or {}).values():
            if isinstance(split_ids, list):
                eval_ids.update(str(x) for x in split_ids)

    return {
        "reb_ids": reb_ids,
        "reb_families": reb_families,
        "reb_hashes": reb_hashes,
        "reb_splits": reb_splits,
        "reb_pairs": reb_pairs,
        "reb_repos": reb_repos,
        "eval_manifest_ids": eval_ids,
    }


def _verify_counterfactual_pairs(rows: list[dict[str, Any]]) -> dict[str, Any]:
    by_pair: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        pid = (r.get("metadata") or {}).get("pairId")
        if pid:
            by_pair.setdefault(pid, []).append(r)

    verified_pairs = 0
    identical_prompt_pairs = 0
    by_lang: Counter[str] = Counter()
    non_diverging: list[str] = []

    for pid, members in sorted(by_pair.items()):
        if len(members) != 2:
            raise RuntimeError(f"Counterfactual pair {pid} has {len(members)} members (expected 2)")
        members.sort(key=lambda x: str((x.get("metadata") or {}).get("pairSide", "")))
        a, b = members[0], members[1]
        a_out = a["task"].get("expectedOutcome") or a["task"].get("expectedCli")
        b_out = b["task"].get("expectedOutcome") or b["task"].get("expectedCli")
        a_world = a["task"].get("expectedFinalWorld")
        b_world = b["task"].get("expectedFinalWorld")
        if a_out == b_out and a_world == b_world:
            non_diverging.append(f"{pid} ({a['id']} vs {b['id']})")
            continue
        verified_pairs += 1
        by_lang[a["task"]["language"]] += 1

        if "identical-prompt-pair" in (a.get("metadata") or {}).get("features", []):
            res = _audit_causal_prefix_pair(a["messages"], b["messages"])
            if not res.get("passed") or not res.get("testedDivergence"):
                raise RuntimeError(f"Identical-prompt causal prefix check failed for {pid}: {res}")
            identical_prompt_pairs += 1

    if non_diverging:
        raise RuntimeError(f"{len(non_diverging)} counterfactual pair(s) failed to diverge: {non_diverging}")

    return {
        "totalPairs": verified_pairs,
        "byLanguage": dict(sorted(by_lang.items())),
        "identicalPromptCausalPairs": identical_prompt_pairs,
        "allDiverged": True,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Build & verify Wave 11A C++20 + Bash/AWK/jq dataset")
    parser.add_argument("--output-dir", type=Path, default=_REPO_ROOT / "runs/wave11-cpp-shell")
    parser.add_argument("--copy-to", type=Path, default=DEFAULT_MAIN_OUT_DIR)
    parser.add_argument("--workers", type=int, default=3, help="Max compilation/exec workers (<= 3 for RAM safety)")
    args = parser.parse_args()

    workers = max(1, min(3, int(args.workers)))
    started = datetime.now(timezone.utc).isoformat()

    all_tasks = build_cpp_tasks() + build_bash_tasks()
    print(f"[wave11a] Built {len(all_tasks)} candidate specs; compiling & verifying with workers={workers}...", flush=True)

    rows: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []

    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        future_map = {pool.submit(_export_one_task, t): t for t in all_tasks}
        for idx, fut in enumerate(concurrent.futures.as_completed(future_map), 1):
            t = future_map[fut]
            try:
                row = fut.result()
                rows.append(row)
            except Exception as exc:
                errors.append({"id": t["id"], "language": t["language"], "error": str(exc)})
                print(f"[wave11a] ERROR {t['id']}: {exc}", file=sys.stderr, flush=True)
            if idx % 30 == 0 or idx == len(all_tasks):
                print(f"[wave11a] Progress: {idx}/{len(all_tasks)} ({len(rows)} ok, {len(errors)} err)", flush=True)

    if errors:
        raise RuntimeError(f"Wave 11A had {len(errors)} build failures (first 5): {errors[:5]}")

    rows.sort(key=lambda r: r["id"])

    # Enforce token budgets & pre-exported schema validity
    for r in rows:
        assert _is_preexported_row(r), f"Invalid pre-exported row: {r['id']}"
        m = r["metadata"]
        assert m["initialPromptTokens"] <= MAX_INITIAL_PROMPT_TOKENS, f"{r['id']} initialPromptTokens exceeded"
        assert m["totalContextTokens"] <= MAX_TOTAL_CONTEXT_TOKENS, f"{r['id']} totalContextTokens exceeded"
        assert m["maxTurnTokens"] <= MAX_TURN_TOKENS, f"{r['id']} maxTurnTokens exceeded"

    # 2x Live Bridge Replay under PYTHONHASHSEED=101 and PYTHONHASHSEED=202
    print("[wave11a] Running 2x live bridge replay (PYTHONHASHSEED=101 and 202)...", flush=True)
    d1 = _verify_rows_via_live_bridge(rows, HASH_SEED_1)
    d2 = _verify_rows_via_live_bridge(rows, HASH_SEED_2)
    assert d1 == d2, "Live bridge 2x replay digest mismatch across PYTHONHASHSEED=101 vs 202!"
    for r in rows:
        r["metadata"]["liveBridge2xVerified"] = True

    # Verify counterfactual causal pairs
    pair_summary = _verify_counterfactual_pairs(rows)

    # Stratified supervision audit across both C++ and Bash
    sup_audit = audit_multilang_supervision(rows, {"formats": ["compact", "actions-only"], "samplePerFeature": 1, "seed": 17})
    assert sup_audit["valid"] and sup_audit["allReplayed"], "Supervision audit failed"

    # 5-Axis Zero-Leakage Audit vs RealExecBench v1 + eval-manifest-260.json
    forbidden = _load_forbidden_audit_sets(DEFAULT_REB_BENCHMARK, DEFAULT_REB_MANIFEST, DEFAULT_EVAL_MANIFEST)
    overlap_5axis = {
        "id": sum(1 for r in rows if r["id"] in forbidden["reb_ids"] or r["id"] in forbidden["eval_manifest_ids"]),
        "family": sum(1 for r in rows if r["family"] in forbidden["reb_families"]),
        "sourceHash": sum(1 for r in rows if r["sourceHash"] in forbidden["reb_hashes"]),
        "split_component": sum(1 for r in rows if r["split_component"] in forbidden["reb_splits"]),
        "pair_or_repo": sum(
            1 for r in rows
            if str((r.get("metadata") or {}).get("pairId") or "") in forbidden["reb_pairs"]
            or str((r.get("metadata") or {}).get("repo") or "").lower() in forbidden["reb_repos"]
        ),
    }
    assert all(v == 0 for v in overlap_5axis.values()), f"5-axis zero-leakage violation: {overlap_5axis}"

    # Aggregate statistics
    by_lang = dict(sorted(Counter(r["task"]["language"] for r in rows).items()))
    by_cat = dict(sorted(Counter(r["metadata"]["category"] for r in rows).items()))
    fams_by_lang: dict[str, set[str]] = {}
    for r in rows:
        fams_by_lang.setdefault(r["task"]["language"], set()).add(r["family"])
    fam_counts_by_lang = {k: len(v) for k, v in sorted(fams_by_lang.items())}

    # Assert minimum Wave 11A targets
    assert len(rows) >= 240, f"Expected >= 240 tasks, got {len(rows)}"
    assert by_lang.get("cpp", 0) >= 120, f"Expected >= 120 cpp tasks, got {by_lang.get('cpp', 0)}"
    assert by_lang.get("bash", 0) >= 120, f"Expected >= 120 bash tasks, got {by_lang.get('bash', 0)}"
    assert fam_counts_by_lang.get("cpp", 0) >= 22, f"Expected >= 22 cpp families, got {fam_counts_by_lang.get('cpp', 0)}"
    assert fam_counts_by_lang.get("bash", 0) >= 20, f"Expected >= 20 bash families, got {fam_counts_by_lang.get('bash', 0)}"
    assert sum(fam_counts_by_lang.values()) >= 42
    assert pair_summary["byLanguage"].get("cpp", 0) >= 45
    assert pair_summary["byLanguage"].get("bash", 0) >= 45
    assert pair_summary["totalPairs"] >= 90

    out_dir: Path = args.output_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    tasks_path = out_dir / "tasks.jsonl"
    audit_path = out_dir / "audit.json"

    with tasks_path.open("w", encoding="utf-8") as fh:
        for r in rows:
            fh.write(_json_compact(r) + "\n")

    audit = {
        "schema": "wave11-cpp-shell-audit/1",
        "started": started,
        "finished": datetime.now(timezone.utc).isoformat(),
        "totalTasks": len(rows),
        "byLanguage": by_lang,
        "byCategory": by_cat,
        "distinctFamiliesTotal": len({r["family"] for r in rows}),
        "distinctFamiliesByLanguage": fam_counts_by_lang,
        "uniqueSourceHashes": len({r["sourceHash"] for r in rows}),
        "counterfactualPairs": pair_summary,
        "distributions": {
            "initialPromptTokensCl100k": _stats([r["metadata"]["initialPromptTokens"] for r in rows]),
            "totalContextTokensCl100k": _stats([r["metadata"]["totalContextTokens"] for r in rows]),
            "maxTurnTokensCl100k": _stats([r["metadata"]["maxTurnTokens"] for r in rows]),
            "narrationLines": _stats([r["metadata"]["traceAudit"]["narrationLines"] for r in rows]),
        },
        "tokenBudgets": {
            "maxInitialPromptTokens": MAX_INITIAL_PROMPT_TOKENS,
            "maxTotalContextTokens": MAX_TOTAL_CONTEXT_TOKENS,
            "maxTurnTokens": MAX_TURN_TOKENS,
            "allWithinBudget": True,
        },
        "verification": {
            "native2xAllPassed": all(r["metadata"]["native2xVerified"] for r in rows),
            "traceParityAllPassed": all(r["metadata"]["traceParityVerified"] for r in rows),
            "liveBridge2xAllPassed": all(r["metadata"]["liveBridge2xVerified"] for r in rows),
            "preexportedSchemaAllPassed": all(_is_preexported_row(r) for r in rows),
            "pythonHashSeeds": [HASH_SEED_1, HASH_SEED_2],
            "supervisionAuditValid": bool(sup_audit["valid"] and sup_audit["allReplayed"]),
            "supervisionAuditSampleTasks": sup_audit["sampleTasks"],
        },
        "zeroLeakage5AxisAudit": {
            "passed": True,
            "checkedAgainst": [
                str(DEFAULT_REB_BENCHMARK),
                str(DEFAULT_REB_MANIFEST),
                str(DEFAULT_EVAL_MANIFEST),
            ],
            "overlaps": overlap_5axis,
        },
        "tasksPath": str(tasks_path),
    }
    audit_path.write_text(json.dumps(audit, indent=2) + "\n", encoding="utf-8")

    # Copy both files to main workspace runs/wave11-cpp-shell/ if requested
    if args.copy_to and args.copy_to.resolve() != out_dir.resolve():
        args.copy_to.mkdir(parents=True, exist_ok=True)
        shutil.copy2(tasks_path, args.copy_to / "tasks.jsonl")
        shutil.copy2(audit_path, args.copy_to / "audit.json")

    print(json.dumps(audit, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
