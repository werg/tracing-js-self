#!/usr/bin/env python3
"""Wave 13C — Language #14 (Native Lua 5.4.7) & Language #15 (Native Standalone jq 1.8.1) Builder.

Strictly sequential (`workers=1`, low RAM). Exports every task through
`tinker_multilang.execution.export_multilang_example`, enforcing:
  - 100% 2x native deterministic parity
  - 100% untraced-vs-traced semantic parity (`debug.sethook` for Lua, pipeline-stage stderr channel for jq)
  - 100% live teacher conversation replay verification
  - 100% counterfactual pair behavioral divergence
"""

from __future__ import annotations

import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path
import sys
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[1]
_TRAINING_DIR = str(_REPO_ROOT / "training")
if _TRAINING_DIR not in sys.path:
    sys.path.insert(0, _TRAINING_DIR)

from tinker_multilang.execution import export_multilang_example  # noqa: E402

DEFAULT_OUT_DIR = _REPO_ROOT / "runs" / "wave13c-wasm-lua-jq"


def _json_compact(val: Any) -> str:
    return json.dumps(val, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _sha256(val: Any) -> str:
    s = val if isinstance(val, str) else _json_compact(val)
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


# ===========================================================================
# LANGUAGE #14: NATIVE LUA 5.4.7 CATALOG (26 families, 124 tasks, 62 pairs)
# ===========================================================================

def build_lua_specs() -> list[dict[str, Any]]:
    specs: list[dict[str, Any]] = []
    seq = 0
    pair_seq = 0

    def add_pair(
        family: str,
        pair_kind: str,
        a: dict[str, Any],
        b: dict[str, Any],
        *,
        tier: int = 3,
        features: list[str] | None = None,
    ) -> None:
        nonlocal seq, pair_seq
        pair_seq += 1
        pid = f"wave13c-lua-pair:{pair_kind}:{pair_seq:03d}"
        base_feats = sorted(set(["lua", "wave13c", *(features or [])]))
        for role, item in (("base", a), ("counterfactual", b)):
            seq += 1
            slug = family.replace("wave13c-lua-", "")
            tid = item.get("id") or f"lua-w13c-{slug}-{seq:03d}"
            meta = dict(item.get("metadata") or {})
            meta.update({
                "track": "wave13c-lua",
                "language": "lua",
                "pairId": pid,
                "pairRole": role,
                "pairKind": pair_kind,
                "features": sorted(set(base_feats + list(meta.get("features") or []))),
                "tier": int(item.get("tier", tier)),
            })
            row = {
                **item,
                "id": tid,
                "family": family,
                "language": "lua",
                "tier": meta["tier"],
                "features": meta["features"],
                "metadata": meta,
            }
            specs.append(row)

    # -----------------------------------------------------------------------
    # 1. 1-based arrays, sparse tables (`#t` border), table.move & select
    # -----------------------------------------------------------------------
    src_arr_border = r"""
function compact_and_slice(arr, hole_idx, start_i, end_i)
  local before_len = #arr
  if hole_idx >= 1 and hole_idx <= #arr then
    arr[hole_idx] = nil
  end
  local dense = {}
  local max_k = 0
  for k, _ in pairs(arr) do
    if type(k) == "number" and k > max_k then max_k = k end
  end
  for i = 1, max_k do
    if arr[i] ~= nil then
      dense[#dense + 1] = arr[i]
    end
  end
  local out = {}
  local lo = math.max(1, start_i)
  local hi = math.min(#dense, end_i)
  if lo <= hi then
    table.move(dense, lo, hi, 1, out)
  end
  return { before = before_len, dense_len = #dense, slice = out }
end
""".strip()
    add_pair(
        "wave13c-lua-array-border", "hole-vs-no-hole",
        {"entry": "compact_and_slice", "args": [[10, 20, 30, 40, 50], 2, 2, 4], "source": src_arr_border},
        {"entry": "compact_and_slice", "args": [[10, 20, 30, 40, 50], 0, 2, 4], "source": src_arr_border},
        tier=3, features=["lua-tables", "in-place-mutation"],
    )
    src_vararg_pack = r"""
local function mix(...)
  local n = select("#", ...)
  local packed = table.pack(...)
  local sum, nils = 0, 0
  for i = 1, packed.n do
    local v = packed[i]
    if v == nil then
      nils = nils + 1
    else
      sum = sum + v * i
    end
  end
  return { count = n, nils = nils, weighted = sum }
end

function run_varargs(a, b, c, d)
  return mix(a, b, c, d)
end
""".strip()
    add_pair(
        "wave13c-lua-array-border", "nil-hole-in-varargs",
        {"entry": "run_varargs", "args": [3, None, 7, 2], "source": src_vararg_pack},
        {"entry": "run_varargs", "args": [3, 5, 7, 2], "source": src_vararg_pack},
        tier=3, features=["lua-varargs", "lua-tables"],
    )

    # -----------------------------------------------------------------------
    # 2. Metatable `__index` prototype inheritance & `rawget`/`rawset`
    # -----------------------------------------------------------------------
    src_proto = r"""
local Animal = { kind = "animal", legs = 4, speed = 5 }
Animal.__index = Animal
function Animal:score()
  return self.legs * 10 + self.speed
end

local Bird = setmetatable({ kind = "bird", legs = 2, can_fly = true }, Animal)
Bird.__index = Bird
function Bird:score()
  local base = Animal.score(self)
  return self.can_fly and (base + 50) or base
end

function eval_entity(kind, overrides)
  local proto = (kind == "bird") and Bird or Animal
  local inst = setmetatable({}, proto)
  for k, v in pairs(overrides) do
    rawset(inst, k, v)
  end
  return {
    kind = inst.kind,
    own_legs = rawget(inst, "legs") ~= nil,
    legs = inst.legs,
    score = inst:score(),
  }
end
""".strip()
    add_pair(
        "wave13c-lua-meta-proto", "proto-bird-vs-animal",
        {"entry": "eval_entity", "args": ["bird", {"speed": 12}], "source": src_proto},
        {"entry": "eval_entity", "args": ["animal", {"speed": 12}], "source": src_proto},
        tier=4, features=["lua-metatables", "oop-prototype"],
    )
    add_pair(
        "wave13c-lua-meta-proto", "override-can-fly-false",
        {"entry": "eval_entity", "args": ["bird", {"can_fly": False, "speed": 8}], "source": src_proto},
        {"entry": "eval_entity", "args": ["bird", {"can_fly": True, "speed": 8}], "source": src_proto},
        tier=4, features=["lua-metatables", "oop-prototype"],
    )
    add_pair(
        "wave13c-lua-meta-proto", "own-legs-shadowing",
        {"entry": "eval_entity", "args": ["animal", {"legs": 6, "speed": 3}], "source": src_proto},
        {"entry": "eval_entity", "args": ["animal", {"speed": 3}], "source": src_proto},
        tier=4, features=["lua-metatables", "oop-prototype"],
    )

    # -----------------------------------------------------------------------
    # 3. `__newindex` write-barrier proxy + mutation audit log
    # -----------------------------------------------------------------------
    src_newindex = r"""
function run_proxy(ops, allow_new)
  local backing = { count = 0, limit = 10 }
  local log = {}
  local proxy = setmetatable({}, {
    __index = function(_, k)
      return backing[k]
    end,
    __newindex = function(_, k, v)
      if backing[k] == nil and not allow_new then
        log[#log + 1] = "DENY:" .. k
        return
      end
      local prev = backing[k]
      backing[k] = v
      log[#log + 1] = k .. ":" .. tostring(prev) .. "->" .. tostring(v)
    end,
  })
  for i = 1, #ops do
    local op = ops[i]
    if op.kind == "set" then
      proxy[op.key] = op.val
    elseif op.kind == "inc" then
      proxy[op.key] = (proxy[op.key] or 0) + op.val
    end
  end
  return { count = proxy.count, limit = proxy.limit, extra = proxy.extra, log = log }
end
""".strip()
    ops_proxy = [
        {"kind": "inc", "key": "count", "val": 3},
        {"kind": "set", "key": "extra", "val": 99},
        {"kind": "inc", "key": "count", "val": 4},
    ]
    add_pair(
        "wave13c-lua-meta-newindex", "allow-new-vs-deny",
        {"entry": "run_proxy", "args": [ops_proxy, False], "source": src_newindex},
        {"entry": "run_proxy", "args": [ops_proxy, True], "source": src_newindex},
        tier=4, features=["lua-metatables", "proxy"],
    )
    add_pair(
        "wave13c-lua-meta-newindex", "update-existing-key",
        {"entry": "run_proxy", "args": [[{"kind": "set", "key": "limit", "val": 25}, {"kind": "inc", "key": "count", "val": 7}], False], "source": src_newindex},
        {"entry": "run_proxy", "args": [[{"kind": "set", "key": "limit", "val": 25}, {"kind": "set", "key": "tag", "val": "x"}], False], "source": src_newindex},
        tier=4, features=["lua-metatables", "proxy"],
    )

    # -----------------------------------------------------------------------
    # 4. Operator overloading (`__add`, `__mul`, `__eq`, `__lt`, `__tostring`)
    # -----------------------------------------------------------------------
    src_rat = r"""
local function gcd(a, b)
  a, b = math.abs(a), math.abs(b)
  while b ~= 0 do a, b = b, a % b end
  return a == 0 and 1 or a
end

local Rat = {}
Rat.__index = Rat
function Rat.new(n, d)
  if d == 0 then error("zero denominator", 0) end
  if d < 0 then n, d = -n, -d end
  local g = gcd(n, d)
  return setmetatable({ n = n // g, d = d // g }, Rat)
end
function Rat.__add(a, b) return Rat.new(a.n * b.d + b.n * a.d, a.d * b.d) end
function Rat.__sub(a, b) return Rat.new(a.n * b.d - b.n * a.d, a.d * b.d) end
function Rat.__mul(a, b) return Rat.new(a.n * b.n, a.d * b.d) end
function Rat.__eq(a, b) return a.n == b.n and a.d == b.d end
function Rat.__lt(a, b) return a.n * b.d < b.n * a.d end
function Rat.__tostring(a) return tostring(a.n) .. "/" .. tostring(a.d) end

function calc_rats(a, b, c)
  local ra = Rat.new(a[1], a[2])
  local rb = Rat.new(b[1], b[2])
  local rc = Rat.new(c[1], c[2])
  local sum = ra + rb
  local prod = sum * rc
  return {
    sum = tostring(sum),
    prod = tostring(prod),
    lt = ra < rb,
    eq_half = prod == Rat.new(1, 2),
  }
end
""".strip()
    add_pair(
        "wave13c-lua-meta-arith", "rat-eq-half-true-vs-false",
        {"entry": "calc_rats", "args": [[1, 3], [1, 6], [1, 1]], "source": src_rat},
        {"entry": "calc_rats", "args": [[1, 3], [1, 4], [1, 1]], "source": src_rat},
        tier=4, features=["lua-metatables", "operator-overloading"],
    )
    add_pair(
        "wave13c-lua-meta-arith", "rat-negative-denom-reduce",
        {"entry": "calc_rats", "args": [[2, -4], [3, 4], [2, 1]], "source": src_rat},
        {"entry": "calc_rats", "args": [[2, 4], [3, 4], [2, 1]], "source": src_rat},
        tier=4, features=["lua-metatables", "operator-overloading"],
    )
    add_pair(
        "wave13c-lua-meta-arith", "rat-zero-denom-throw",
        {"entry": "calc_rats", "args": [[1, 2], [1, 0], [1, 1]], "source": src_rat},
        {"entry": "calc_rats", "args": [[1, 2], [1, 2], [1, 1]], "source": src_rat},
        tier=4, features=["lua-metatables", "error-throw"],
    )

    # -----------------------------------------------------------------------
    # 5. Callable tables (`__call`) memoizer & pipeline combinator
    # -----------------------------------------------------------------------
    src_callable = r"""
local function make_memo(fn)
  local cache = {}
  local stats = { hits = 0, misses = 0 }
  return setmetatable({ stats = stats }, {
    __call = function(_, x)
      if cache[x] ~= nil then
        stats.hits = stats.hits + 1
        return cache[x]
      end
      stats.misses = stats.misses + 1
      local v = fn(x)
      cache[x] = v
      return v
    end,
  })
end

function run_memo(inputs, mode)
  local f
  f = make_memo(function(n)
    if mode == "tri" then
      if n <= 1 then return n end
      return n + f(n - 1)
    else
      if n <= 1 then return 1 end
      return f(n - 1) + f(n - 2)
    end
  end)
  local outs = {}
  for i = 1, #inputs do
    outs[i] = f(inputs[i])
  end
  return { outputs = outs, hits = f.stats.hits, misses = f.stats.misses }
end
""".strip()
    add_pair(
        "wave13c-lua-meta-call", "memo-fib-vs-tri",
        {"entry": "run_memo", "args": [[5, 3, 6], "fib"], "source": src_callable},
        {"entry": "run_memo", "args": [[5, 3, 6], "tri"], "source": src_callable},
        tier=4, features=["lua-metatables", "closures", "recursion"],
    )
    add_pair(
        "wave13c-lua-meta-call", "memo-repeat-cache-hits",
        {"entry": "run_memo", "args": [[4, 4, 4], "fib"], "source": src_callable},
        {"entry": "run_memo", "args": [[2, 4, 6], "fib"], "source": src_callable},
        tier=4, features=["lua-metatables", "closures"],
    )

    # -----------------------------------------------------------------------
    # 6. Lexical closures sharing mutable upvalues
    # -----------------------------------------------------------------------
    src_upval = r"""
local function make_ledger(initial, overdraft_limit)
  local bal = initial
  local tx = 0
  local rejected = 0
  local function deposit(amt)
    bal = bal + amt
    tx = tx + 1
    return true
  end
  local function withdraw(amt)
    if bal - amt < -overdraft_limit then
      rejected = rejected + 1
      return false
    end
    bal = bal - amt
    tx = tx + 1
    return true
  end
  local function snapshot()
    return { balance = bal, tx = tx, rejected = rejected }
  end
  return deposit, withdraw, snapshot
end

function replay_ledger(initial, limit, events)
  local dep, wdr, snap = make_ledger(initial, limit)
  local results = {}
  for i = 1, #events do
    local e = events[i]
    if e.op == "dep" then
      results[i] = dep(e.amt)
    elseif e.op == "wdr" then
      results[i] = wdr(e.amt)
    end
  end
  local s = snap()
  s.results = results
  return s
end
""".strip()
    ev_ledger = [
        {"op": "dep", "amt": 40},
        {"op": "wdr", "amt": 70},
        {"op": "wdr", "amt": 50},
        {"op": "dep", "amt": 25},
    ]
    add_pair(
        "wave13c-lua-closures-upval", "overdraft-limit-flip",
        {"entry": "replay_ledger", "args": [50, 20, ev_ledger], "source": src_upval},
        {"entry": "replay_ledger", "args": [50, 50, ev_ledger], "source": src_upval},
        tier=4, features=["lua-closures", "upvalues"],
    )
    add_pair(
        "wave13c-lua-closures-upval", "initial-balance-flip",
        {"entry": "replay_ledger", "args": [10, 0, ev_ledger], "source": src_upval},
        {"entry": "replay_ledger", "args": [80, 0, ev_ledger], "source": src_upval},
        tier=4, features=["lua-closures", "upvalues"],
    )
    src_closure_loop = r"""
function build_adders(deltas, x)
  local fns = {}
  local shared = 0
  for i = 1, #deltas do
    local d = deltas[i]
    fns[i] = function(v)
      shared = shared + d
      return v + d + shared
    end
  end
  local out = {}
  for i = 1, #fns do
    out[i] = fns[i](x)
  end
  return { out = out, shared = shared }
end
""".strip()
    add_pair(
        "wave13c-lua-closures-upval", "shared-upvalue-order",
        {"entry": "build_adders", "args": [[2, 5, 10], 1], "source": src_closure_loop},
        {"entry": "build_adders", "args": [[10, 5, 2], 1], "source": src_closure_loop},
        tier=4, features=["lua-closures", "upvalues"],
    )

    # -----------------------------------------------------------------------
    # 7. Coroutine generators (`coroutine.create`/`yield`/`resume`)
    # -----------------------------------------------------------------------
    src_coro_gen = r"""
local function make_range_gen(start_v, step_v, filter_mod)
  return coroutine.create(function()
    local cur = start_v
    while true do
      if filter_mod == 0 or (cur % filter_mod ~= 0) then
        local mult = coroutine.yield(cur)
        if mult then cur = cur + mult end
      end
      cur = cur + step_v
    end
  end)
end

function sample_gen(start_v, step_v, filter_mod, count, boost_at)
  local co = make_range_gen(start_v, step_v, filter_mod)
  local out = {}
  local send = nil
  for i = 1, count do
    local ok, val = coroutine.resume(co, send)
    if not ok then error(val, 0) end
    out[i] = val
    send = (i == boost_at) and 10 or nil
  end
  return { values = out, status = coroutine.status(co) }
end
""".strip()
    add_pair(
        "wave13c-lua-coro-gen", "filter-mod-vs-none",
        {"entry": "sample_gen", "args": [1, 2, 3, 5, 0], "source": src_coro_gen},
        {"entry": "sample_gen", "args": [1, 2, 0, 5, 0], "source": src_coro_gen},
        tier=5, features=["lua-coroutines", "generators"],
    )
    add_pair(
        "wave13c-lua-coro-gen", "resume-send-boost",
        {"entry": "sample_gen", "args": [2, 3, 0, 5, 2], "source": src_coro_gen},
        {"entry": "sample_gen", "args": [2, 3, 0, 5, 0], "source": src_coro_gen},
        tier=5, features=["lua-coroutines", "generators"],
    )
    src_coro_tree = r"""
local function walk_node(node)
  if type(node) == "number" then
    coroutine.yield(node)
  elseif type(node) == "table" then
    for i = 1, #node do
      walk_node(node[i])
    end
  end
end

function collect_leaves(tree, limit)
  local co = coroutine.create(function() walk_node(tree) end)
  local leaves = {}
  while coroutine.status(co) ~= "dead" and #leaves < limit do
    local ok, v = coroutine.resume(co)
    if not ok then error(v, 0) end
    if v ~= nil then
      leaves[#leaves + 1] = v
    end
  end
  return { leaves = leaves, finished = coroutine.status(co) == "dead" }
end
""".strip()
    add_pair(
        "wave13c-lua-coro-gen", "tree-walk-limit-vs-full",
        {"entry": "collect_leaves", "args": [[1, [2, [3, 4]], [5, 6]], 3], "source": src_coro_tree},
        {"entry": "collect_leaves", "args": [[1, [2, [3, 4]], [5, 6]], 10], "source": src_coro_tree},
        tier=5, features=["lua-coroutines", "recursion"],
    )

    # -----------------------------------------------------------------------
    # 8. Multi-stage coroutine producer -> filter -> aggregator pipeline
    # -----------------------------------------------------------------------
    src_coro_pipe = r"""
local function producer(items)
  return coroutine.create(function()
    for i = 1, #items do
      coroutine.yield(items[i])
    end
  end)
end

local function filter_stage(upstream, min_val, scale)
  return coroutine.create(function()
    while true do
      local ok, v = coroutine.resume(upstream)
      if not ok then error(v, 0) end
      if v == nil then return end
      if v >= min_val then
        coroutine.yield(v * scale)
      end
    end
  end)
end

function run_pipeline(items, min_val, scale, max_out)
  local p = producer(items)
  local f = filter_stage(p, min_val, scale)
  local out, total = {}, 0
  while #out < max_out do
    local ok, v = coroutine.resume(f)
    if not ok then error(v, 0) end
    if v == nil then break end
    out[#out + 1] = v
    total = total + v
  end
  return { out = out, total = total, truncated = coroutine.status(f) ~= "dead" }
end
""".strip()
    add_pair(
        "wave13c-lua-coro-pipe", "pipe-threshold-flip",
        {"entry": "run_pipeline", "args": [[2, 7, 4, 9, 1, 8], 5, 3, 10], "source": src_coro_pipe},
        {"entry": "run_pipeline", "args": [[2, 7, 4, 9, 1, 8], 8, 3, 10], "source": src_coro_pipe},
        tier=5, features=["lua-coroutines", "pipeline"],
    )
    add_pair(
        "wave13c-lua-coro-pipe", "pipe-backpressure-truncate",
        {"entry": "run_pipeline", "args": [[5, 6, 7, 8, 9], 5, 2, 2], "source": src_coro_pipe},
        {"entry": "run_pipeline", "args": [[5, 6, 7, 8, 9], 5, 2, 6], "source": src_coro_pipe},
        tier=5, features=["lua-coroutines", "pipeline"],
    )

    # -----------------------------------------------------------------------
    # 9. `pcall` / `xpcall` structured error recovery & uncaught `error(...)`
    # -----------------------------------------------------------------------
    src_pcall = r"""
local function parse_and_div(expr, strict)
  local a, b = expr:match("^(%-?%d+)/(%-?%d+)$")
  if not a then
    error({ code = "SYNTAX", detail = expr }, 0)
  end
  local na, nb = tonumber(a), tonumber(b)
  if nb == 0 then
    error({ code = "DIV0", detail = expr }, 0)
  end
  if strict and (na % nb ~= 0) then
    error({ code = "NON_EXACT", detail = expr }, 0)
  end
  return na // nb
end

function batch_eval(exprs, strict, abort_on_err)
  local results, errors = {}, {}
  for i = 1, #exprs do
    local ok, res = xpcall(function()
      return parse_and_div(exprs[i], strict)
    end, function(err)
      if type(err) == "table" then
        return err.code .. ":" .. err.detail
      end
      return tostring(err)
    end)
    if ok then
      results[#results + 1] = res
    else
      if abort_on_err then
        error("aborted@" .. tostring(i) .. ":" .. res, 0)
      end
      errors[#errors + 1] = res
    end
  end
  return { results = results, errors = errors }
end
""".strip()
    add_pair(
        "wave13c-lua-pcall-xpcall", "strict-vs-lenient",
        {"entry": "batch_eval", "args": [["10/2", "7/3", "8/0", "bad"], False, False], "source": src_pcall},
        {"entry": "batch_eval", "args": [["10/2", "7/3", "8/0", "bad"], True, False], "source": src_pcall},
        tier=4, features=["lua-pcall", "error-handling"],
    )
    add_pair(
        "wave13c-lua-pcall-xpcall", "abort-throw-vs-collect",
        {"entry": "batch_eval", "args": [["12/4", "5/0", "9/3"], False, True], "source": src_pcall},
        {"entry": "batch_eval", "args": [["12/4", "5/0", "9/3"], False, False], "source": src_pcall},
        tier=4, features=["lua-pcall", "error-throw"],
    )
    add_pair(
        "wave13c-lua-pcall-xpcall", "all-valid-vs-one-syntax",
        {"entry": "batch_eval", "args": [["20/5", "-15/3", "18/6"], True, True], "source": src_pcall},
        {"entry": "batch_eval", "args": [["20/5", "15x3", "18/6"], True, True], "source": src_pcall},
        tier=4, features=["lua-pcall", "error-throw"],
    )

    # -----------------------------------------------------------------------
    # 10. Lua string patterns: `gmatch`, balanced `%b()`, position `()` captures
    # -----------------------------------------------------------------------
    src_pat_bal = r"""
function extract_calls(text)
  local calls = {}
  for pos, name, body in text:gmatch("()([%a_][%w_]*)%s*(%b())") do
    local inner = body:sub(2, -2)
    local arg_count = 0
    if inner:match("%S") then
      arg_count = 1
      local depth = 0
      for i = 1, #inner do
        local c = inner:sub(i, i)
        if c == "(" then depth = depth + 1
        elseif c == ")" then depth = depth - 1
        elseif c == "," and depth == 0 then arg_count = arg_count + 1 end
      end
    end
    calls[#calls + 1] = { name = name, pos = pos, args = arg_count, body = inner }
  end
  return calls
end
""".strip()
    add_pair(
        "wave13c-lua-pat-captures", "balanced-nested-vs-flat",
        {"entry": "extract_calls", "args": ["foo(1, bar(2, 3)) + baz()"], "source": src_pat_bal},
        {"entry": "extract_calls", "args": ["foo(1, 2, 3) + baz(9)"], "source": src_pat_bal},
        tier=4, features=["lua-patterns", "string-parsing"],
    )
    add_pair(
        "wave13c-lua-pat-captures", "spaces-before-paren",
        {"entry": "extract_calls", "args": ["sum (a, b) * avg(c)"], "source": src_pat_bal},
        {"entry": "extract_calls", "args": ["sum (a, (b, c)) * avg()"], "source": src_pat_bal},
        tier=4, features=["lua-patterns", "string-parsing"],
    )
    src_pat_kv = r"""
function parse_tags(line)
  local out = {}
  local order = {}
  for k, v in line:gmatch("([%a_][%w_%-]*)=(%b\"\")") do
    out[k] = v:sub(2, -2)
    order[#order + 1] = k
  end
  for k, v in line:gmatch("([%a_][%w_%-]*)=([^%s\"]+)") do
    if out[k] == nil then
      out[k] = v
      order[#order + 1] = k
    end
  end
  return { tags = out, order = order }
end
""".strip()
    add_pair(
        "wave13c-lua-pat-captures", "quoted-vs-unquoted-tags",
        {"entry": "parse_tags", "args": ['env=prod msg="ok now" retries=3'], "source": src_pat_kv},
        {"entry": "parse_tags", "args": ['env="staging" msg=fast retries=0'], "source": src_pat_kv},
        tier=4, features=["lua-patterns", "string-parsing"],
    )

    # -----------------------------------------------------------------------
    # 11. `string.gsub` function/table replacements & frontier `%f[%w]`
    # -----------------------------------------------------------------------
    src_gsub = r"""
function rewrite_template(text, vars, upper_words)
  local replaced = 0
  local step1 = text:gsub("%${([%w_]+)}", function(key)
    if vars[key] ~= nil then
      replaced = replaced + 1
      return tostring(vars[key])
    end
    return "<MISSING:" .. key .. ">"
  end)
  local up_set = {}
  for i = 1, #upper_words do up_set[upper_words[i]] = true end
  local step2, word_hits = step1:gsub("%f[%w](%w+)%f[%W]", function(w)
    if up_set[w] then return w:upper() end
    return nil
  end)
  return { text = step2, vars_replaced = replaced, words_scanned = word_hits }
end
""".strip()
    add_pair(
        "wave13c-lua-pat-gsub-frontier", "missing-var-vs-present",
        {"entry": "rewrite_template", "args": ["deploy ${svc} to ${env} now", {"svc": "api", "env": "prod"}, ["deploy", "prod"]], "source": src_gsub},
        {"entry": "rewrite_template", "args": ["deploy ${svc} to ${env} now", {"svc": "api"}, ["deploy", "prod"]], "source": src_gsub},
        tier=4, features=["lua-patterns", "frontier-pattern"],
    )
    add_pair(
        "wave13c-lua-pat-gsub-frontier", "frontier-substring-no-match",
        {"entry": "rewrite_template", "args": ["cat catalog scatter cat!", {}, ["cat"]], "source": src_gsub},
        {"entry": "rewrite_template", "args": ["cat catalog scatter cat!", {}, ["cat", "catalog"]], "source": src_gsub},
        tier=4, features=["lua-patterns", "frontier-pattern"],
    )
    add_pair(
        "wave13c-lua-pat-gsub-frontier", "numeric-var-substitution",
        {"entry": "rewrite_template", "args": ["v${maj}.${min} ok", {"maj": 2, "min": 5}, ["ok"]], "source": src_gsub},
        {"entry": "rewrite_template", "args": ["v${maj}.${min} ok", {"maj": 3, "min": 0}, []], "source": src_gsub},
        tier=3, features=["lua-patterns", "frontier-pattern"],
    )

    # -----------------------------------------------------------------------
    # 12. Lua 5.4 integer division `//`, bitwise ops `& | ~ << >>`, `math.type`
    # -----------------------------------------------------------------------
    src_bit54 = r"""
function bit_mix(nums, mask)
  local acc = 0
  local neg_divs = {}
  for i = 1, #nums do
    local x = nums[i]
    local shifted = ((x << 3) | (x >> 2)) & mask
    acc = (acc ~ shifted) & 0xFFFF
    neg_divs[i] = x // -3
  end
  return { acc = acc, neg_divs = neg_divs, is_int = math.type(acc) == "integer" }
end
""".strip()
    add_pair(
        "wave13c-lua-bit54-int", "mask-flip-bitwise",
        {"entry": "bit_mix", "args": [[7, 13, -5, 22], 255], "source": src_bit54},
        {"entry": "bit_mix", "args": [[7, 13, -5, 22], 1023], "source": src_bit54},
        tier=4, features=["lua-bitwise", "lua-54-integers"],
    )
    add_pair(
        "wave13c-lua-bit54-int", "floor-div-negative-sign",
        {"entry": "bit_mix", "args": [[10, -10, 9, -9], 511], "source": src_bit54},
        {"entry": "bit_mix", "args": [[11, -11, 8, -8], 511], "source": src_bit54},
        tier=4, features=["lua-bitwise", "lua-54-integers"],
    )

    # -----------------------------------------------------------------------
    # 13. Table-driven Finite State Machine & CSV/INI tokenizer
    # -----------------------------------------------------------------------
    src_fsm = r"""
function tokenize_csv_line(line)
  local state = "START"
  local fields = {}
  local buf = {}
  local i = 1
  local n = #line
  while i <= n do
    local ch = line:sub(i, i)
    if state == "START" then
      if ch == '"' then
        state = "QUOTED"
      elseif ch == "," then
        fields[#fields + 1] = ""
      else
        buf[#buf + 1] = ch
        state = "PLAIN"
      end
    elseif state == "PLAIN" then
      if ch == "," then
        fields[#fields + 1] = table.concat(buf)
        buf = {}
        state = "START"
      else
        buf[#buf + 1] = ch
      end
    elseif state == "QUOTED" then
      if ch == '"' then
        if i < n and line:sub(i + 1, i + 1) == '"' then
          buf[#buf + 1] = '"'
          i = i + 1
        else
          state = "AFTER_QUOTE"
        end
      else
        buf[#buf + 1] = ch
      end
    elseif state == "AFTER_QUOTE" then
      if ch == "," then
        fields[#fields + 1] = table.concat(buf)
        buf = {}
        state = "START"
      end
    end
    i = i + 1
  end
  if state == "QUOTED" then
    error("unterminated quote", 0)
  end
  fields[#fields + 1] = table.concat(buf)
  return fields
end
""".strip()
    add_pair(
        "wave13c-lua-fsm-lexer", "escaped-quote-vs-plain",
        {"entry": "tokenize_csv_line", "args": ['a,"b, ""c""",d,'], "source": src_fsm},
        {"entry": "tokenize_csv_line", "args": ['a,"b, c",d'], "source": src_fsm},
        tier=4, features=["state-machine", "string-parsing"],
    )
    add_pair(
        "wave13c-lua-fsm-lexer", "unterminated-quote-throw",
        {"entry": "tokenize_csv_line", "args": ['x,"unclosed,y'], "source": src_fsm},
        {"entry": "tokenize_csv_line", "args": ['x,"closed",y'], "source": src_fsm},
        tier=4, features=["state-machine", "error-throw"],
    )

    # -----------------------------------------------------------------------
    # 14. LRU Cache with in-place table mutation
    # -----------------------------------------------------------------------
    src_lru = r"""
function run_lru(cap, ops)
  local order = {}
  local store = {}
  local evictions = {}
  local hits = 0
  local function touch(k)
    for i = 1, #order do
      if order[i] == k then
        table.remove(order, i)
        break
      end
    end
    order[#order + 1] = k
  end
  local out = {}
  for i = 1, #ops do
    local op = ops[i]
    if op.op == "put" then
      if store[op.k] == nil and #order >= cap then
        local victim = table.remove(order, 1)
        store[victim] = nil
        evictions[#evictions + 1] = victim
      end
      store[op.k] = op.v
      touch(op.k)
    elseif op.op == "get" then
      if store[op.k] ~= nil then
        hits = hits + 1
        touch(op.k)
        out[#out + 1] = store[op.k]
      else
        out[#out + 1] = -1
      end
    end
  end
  return { order = order, evictions = evictions, hits = hits, gets = out }
end
""".strip()
    lru_ops = [
        {"op": "put", "k": "a", "v": 1},
        {"op": "put", "k": "b", "v": 2},
        {"op": "get", "k": "a"},
        {"op": "put", "k": "c", "v": 3},
        {"op": "get", "k": "b"},
        {"op": "get", "k": "a"},
    ]
    add_pair(
        "wave13c-lua-lru-cache", "cap-2-vs-cap-3",
        {"entry": "run_lru", "args": [2, lru_ops], "source": src_lru},
        {"entry": "run_lru", "args": [3, lru_ops], "source": src_lru},
        tier=4, features=["data-structures", "lru-cache"],
    )
    add_pair(
        "wave13c-lua-lru-cache", "update-existing-no-evict",
        {"entry": "run_lru", "args": [2, [{"op": "put", "k": "x", "v": 10}, {"op": "put", "k": "y", "v": 20}, {"op": "put", "k": "x", "v": 15}, {"op": "put", "k": "z", "v": 30}, {"op": "get", "k": "y"}]], "source": src_lru},
        {"entry": "run_lru", "args": [2, [{"op": "put", "k": "x", "v": 10}, {"op": "put", "k": "y", "v": 20}, {"op": "put", "k": "z", "v": 30}, {"op": "get", "k": "y"}]], "source": src_lru},
        tier=4, features=["data-structures", "lru-cache"],
    )

    # -----------------------------------------------------------------------
    # 15. Recursive-descent arithmetic expression evaluator
    # -----------------------------------------------------------------------
    src_expr = r"""
function eval_expr(input, env)
  local toks = {}
  local i = 1
  while i <= #input do
    local c = input:sub(i, i)
    if c:match("%s") then
      i = i + 1
    elseif c:match("%d") then
      local s, e = input:find("^%d+", i)
      toks[#toks + 1] = { t = "NUM", v = tonumber(input:sub(s, e)) }
      i = e + 1
    elseif c:match("[%a_]") then
      local s, e = input:find("^[%a_][%w_]*", i)
      toks[#toks + 1] = { t = "ID", v = input:sub(s, e) }
      i = e + 1
    else
      toks[#toks + 1] = { t = c, v = c }
      i = i + 1
    end
  end
  local pos = 1
  local parse_expr
  local function parse_atom()
    local tok = toks[pos]
    if not tok then error("unexpected eof", 0) end
    if tok.t == "NUM" then pos = pos + 1; return tok.v end
    if tok.t == "ID" then
      pos = pos + 1
      if env[tok.v] == nil then error("undef:" .. tok.v, 0) end
      return env[tok.v]
    end
    if tok.t == "(" then
      pos = pos + 1
      local v = parse_expr()
      if not toks[pos] or toks[pos].t ~= ")" then error("expected )", 0) end
      pos = pos + 1
      return v
    end
    if tok.t == "-" then pos = pos + 1; return -parse_atom() end
    error("bad token:" .. tok.t, 0)
  end
  local function parse_term()
    local v = parse_atom()
    while toks[pos] and (toks[pos].t == "*" or toks[pos].t == "/") do
      local op = toks[pos].t; pos = pos + 1
      local r = parse_atom()
      if op == "*" then v = v * r else v = v // r end
    end
    return v
  end
  parse_expr = function()
    local v = parse_term()
    while toks[pos] and (toks[pos].t == "+" or toks[pos].t == "-") do
      local op = toks[pos].t; pos = pos + 1
      local r = parse_term()
      if op == "+" then v = v + r else v = v - r end
    end
    return v
  end
  return parse_expr()
end
""".strip()
    add_pair(
        "wave13c-lua-expr-eval", "precedence-parens",
        {"entry": "eval_expr", "args": ["(x + 3) * (y - 2) + -z", {"x": 4, "y": 9, "z": 5}], "source": src_expr},
        {"entry": "eval_expr", "args": ["x + 3 * y - 2 + -z", {"x": 4, "y": 9, "z": 5}], "source": src_expr},
        tier=5, features=["parser", "recursion"],
    )
    add_pair(
        "wave13c-lua-expr-eval", "undef-var-throw",
        {"entry": "eval_expr", "args": ["a * b + c", {"a": 3, "b": 4}], "source": src_expr},
        {"entry": "eval_expr", "args": ["a * b + c", {"a": 3, "b": 4, "c": 7}], "source": src_expr},
        tier=5, features=["parser", "error-throw"],
    )

    # -----------------------------------------------------------------------
    # 16. Kahn topological sort & cycle detection
    # -----------------------------------------------------------------------
    src_topo = r"""
function topo_sort(nodes, edges)
  local indeg = {}
  local adj = {}
  for i = 1, #nodes do
    indeg[nodes[i]] = 0
    adj[nodes[i]] = {}
  end
  for i = 1, #edges do
    local u, v = edges[i][1], edges[i][2]
    adj[u][#adj[u] + 1] = v
    indeg[v] = (indeg[v] or 0) + 1
  end
  local ready = {}
  for i = 1, #nodes do
    if indeg[nodes[i]] == 0 then ready[#ready + 1] = nodes[i] end
  end
  table.sort(ready)
  local order = {}
  while #ready > 0 do
    local cur = table.remove(ready, 1)
    order[#order + 1] = cur
    local nbrs = adj[cur]
    for i = 1, #nbrs do
      local nxt = nbrs[i]
      indeg[nxt] = indeg[nxt] - 1
      if indeg[nxt] == 0 then
        ready[#ready + 1] = nxt
        table.sort(ready)
      end
    end
  end
  return { order = order, has_cycle = #order < #nodes }
end
""".strip()
    add_pair(
        "wave13c-lua-graph-topo", "dag-vs-cycle",
        {"entry": "topo_sort", "args": [["a", "b", "c", "d"], [["a", "b"], ["a", "c"], ["b", "d"], ["c", "d"]]], "source": src_topo},
        {"entry": "topo_sort", "args": [["a", "b", "c", "d"], [["a", "b"], ["b", "c"], ["c", "b"], ["c", "d"]]], "source": src_topo},
        tier=4, features=["graphs", "topological-sort"],
    )
    add_pair(
        "wave13c-lua-graph-topo", "edge-direction-flip",
        {"entry": "topo_sort", "args": [["db", "api", "ui"], [["db", "api"], ["api", "ui"]]], "source": src_topo},
        {"entry": "topo_sort", "args": [["db", "api", "ui"], [["ui", "api"], ["api", "db"]]], "source": src_topo},
        tier=4, features=["graphs", "topological-sort"],
    )

    # -----------------------------------------------------------------------
    # 17. SemVer parser, comparator & `table.sort` constraint resolver
    # -----------------------------------------------------------------------
    src_semver = r"""
local function parse_sv(s)
  local maj, min, pat, pre = s:match("^(%d+)%.(%d+)%.(%d+)%-?(.*)$")
  return { maj = tonumber(maj), min = tonumber(min), pat = tonumber(pat), pre = pre or "", raw = s }
end

local function cmp_sv(a, b)
  if a.maj ~= b.maj then return a.maj < b.maj end
  if a.min ~= b.min then return a.min < b.min end
  if a.pat ~= b.pat then return a.pat < b.pat end
  if a.pre == b.pre then return false end
  if a.pre == "" then return false end
  if b.pre == "" then return true end
  return a.pre < b.pre
end

function resolve_semver(versions, min_major, allow_pre)
  local parsed = {}
  for i = 1, #versions do
    local p = parse_sv(versions[i])
    if p.maj >= min_major and (allow_pre or p.pre == "") then
      parsed[#parsed + 1] = p
    end
  end
  table.sort(parsed, cmp_sv)
  local out = {}
  for i = 1, #parsed do out[i] = parsed[i].raw end
  return { sorted = out, latest = out[#out] or "none" }
end
""".strip()
    svs = ["1.10.0", "1.2.0", "2.0.0-alpha.1", "2.0.0", "2.1.0-rc.1"]
    add_pair(
        "wave13c-lua-semver-sort", "allow-pre-vs-stable",
        {"entry": "resolve_semver", "args": [svs, 1, False], "source": src_semver},
        {"entry": "resolve_semver", "args": [svs, 1, True], "source": src_semver},
        tier=4, features=["lua-patterns", "sorting"],
    )
    add_pair(
        "wave13c-lua-semver-sort", "min-major-filter",
        {"entry": "resolve_semver", "args": [svs, 2, True], "source": src_semver},
        {"entry": "resolve_semver", "args": [svs, 3, True], "source": src_semver},
        tier=4, features=["lua-patterns", "sorting"],
    )

    # -----------------------------------------------------------------------
    # 18. Deep table merge & patch applier with in-place input mutation
    # -----------------------------------------------------------------------
    src_patch = r"""
local function deep_merge(dst, src)
  local changed = 0
  local keys = {}
  for k in pairs(src) do keys[#keys + 1] = k end
  table.sort(keys)
  for i = 1, #keys do
    local k = keys[i]
    local v = src[k]
    if v == "__DEL__" then
      if dst[k] ~= nil then
        dst[k] = nil
        changed = changed + 1
      end
    elseif type(v) == "table" and type(dst[k]) == "table" then
      changed = changed + deep_merge(dst[k], v)
    else
      if dst[k] ~= v then
        dst[k] = v
        changed = changed + 1
      end
    end
  end
  return changed
end

function apply_config_patch(base, patch)
  local c = deep_merge(base, patch)
  return { changed = c }
end
""".strip()
    add_pair(
        "wave13c-lua-diff-patch", "nested-merge-and-delete",
        {"entry": "apply_config_patch", "args": [{"db": {"host": "a", "port": 5432}, "debug": True}, {"db": {"port": 5433, "ssl": True}, "debug": "__DEL__"}], "source": src_patch},
        {"entry": "apply_config_patch", "args": [{"db": {"host": "a", "port": 5432}, "debug": True}, {"db": {"port": 5432}, "debug": True}], "source": src_patch},
        tier=4, features=["in-place-mutation", "recursion"],
    )
    add_pair(
        "wave13c-lua-diff-patch", "replace-table-with-scalar",
        {"entry": "apply_config_patch", "args": [{"net": {"retries": 3}, "mode": "fast"}, {"net": "disabled", "mode": "safe"}], "source": src_patch},
        {"entry": "apply_config_patch", "args": [{"net": {"retries": 3}, "mode": "fast"}, {"net": {"retries": 5}}], "source": src_patch},
        tier=4, features=["in-place-mutation", "recursion"],
    )

    # -----------------------------------------------------------------------
    # 19. CLI mode (`arg`, `io.read`, `print`, `os.exit`) CSV filter & rollup
    # -----------------------------------------------------------------------
    src_cli_csv = r"""
local min_amt = tonumber(arg[1]) or 0
local target_dept = arg[2] or "ALL"
local total = 0
local count = 0
local header_seen = false
for line in io.lines() do
  if not header_seen then
    header_seen = true
  elseif line:match("%S") then
    local name, dept, amt_s = line:match("^([^,]+),([^,]+),(-?%d+)$")
    local amt = tonumber(amt_s)
    if name and amt then
      if (target_dept == "ALL" or dept == target_dept) and amt >= min_amt then
        total = total + amt
        count = count + 1
        print(dept .. ":" .. name .. "=" .. tostring(amt))
      end
    end
  end
end
if count == 0 then
  io.stderr:write("no matching rows\n")
  os.exit(2)
end
print("SUMMARY count=" .. tostring(count) .. " total=" .. tostring(total))
""".strip()
    csv_in = "name,dept,amt\nalice,eng,120\nbob,ops,85\ncara,eng,45\ndave,ops,210\n"
    add_pair(
        "wave13c-lua-cli-csv", "dept-filter-vs-all",
        {"executionKind": "cli", "argv": ["50", "eng"], "stdin": csv_in, "source": src_cli_csv},
        {"executionKind": "cli", "argv": ["50", "ALL"], "stdin": csv_in, "source": src_cli_csv},
        tier=4, features=["cli", "lua-io"],
    )
    add_pair(
        "wave13c-lua-cli-csv", "exit-code-2-no-match",
        {"executionKind": "cli", "argv": ["500", "ALL"], "stdin": csv_in, "source": src_cli_csv},
        {"executionKind": "cli", "argv": ["100", "ops"], "stdin": csv_in, "source": src_cli_csv},
        tier=4, features=["cli", "exit-code"],
    )

    # -----------------------------------------------------------------------
    # 20. CLI mode structured log parser & alert threshold reporter
    # -----------------------------------------------------------------------
    src_cli_log = r"""
local limit = tonumber(arg[1]) or 2
local counts = {}
local err_count = 0
for line in io.lines() do
  local lvl, svc = line:match("^%[([A-Z]+)%]%s+([%w_%-]+):")
  if lvl and svc then
    counts[svc] = (counts[svc] or 0) + 1
    if lvl == "ERROR" then err_count = err_count + 1 end
  end
end
local svcs = {}
for k in pairs(counts) do svcs[#svcs + 1] = k end
table.sort(svcs)
for i = 1, #svcs do
  print(svcs[i] .. "=" .. tostring(counts[svcs[i]]))
end
if err_count >= limit then
  io.stderr:write("ALERT errors=" .. tostring(err_count) .. "\n")
  os.exit(1)
end
print("OK errors=" .. tostring(err_count))
""".strip()
    log_in = "[INFO] auth: login\n[ERROR] pay: timeout\n[WARN] auth: retry\n[ERROR] pay: decl\n[INFO] web: 200\n"
    add_pair(
        "wave13c-lua-cli-log", "alert-threshold-flip",
        {"executionKind": "cli", "argv": ["2"], "stdin": log_in, "source": src_cli_log},
        {"executionKind": "cli", "argv": ["3"], "stdin": log_in, "source": src_cli_log},
        tier=4, features=["cli", "exit-code"],
    )
    add_pair(
        "wave13c-lua-cli-log", "clean-logs-vs-errors",
        {"executionKind": "cli", "argv": ["1"], "stdin": "[INFO] web: ok\n[INFO] api: ok\n", "source": src_cli_log},
        {"executionKind": "cli", "argv": ["1"], "stdin": "[INFO] web: ok\n[ERROR] api: 500\n", "source": src_cli_log},
        tier=4, features=["cli", "exit-code"],
    )

    # -----------------------------------------------------------------------
    # 21. Multi-file `require` order pricing engine (parallel batched code.load!)
    # -----------------------------------------------------------------------
    mf_order_files = {
        "main.lua": """
local pricing = require("lib.pricing")
local tax = require("lib.tax")

function quote_order(items, region, coupon)
  local sub = pricing.subtotal(items)
  local disc = pricing.discount(sub, coupon)
  local taxed = tax.compute(sub - disc, region)
  return {
    subtotal = sub,
    discount = disc,
    tax = taxed,
    total = sub - disc + taxed,
  }
end
""".strip(),
        "lib/pricing.lua": """
local M = {}

function M.subtotal(items)
  local s = 0
  for i = 1, #items do
    s = s + items[i].qty * items[i].price
  end
  return s
end

function M.discount(sub, coupon)
  if coupon == "SAVE10" then
    return sub // 10
  elseif coupon == "FLAT25" then
    return math.min(sub, 25)
  end
  return 0
end

return M
""".strip(),
        "lib/tax.lua": """
local M = {}
local RATES = { US = 8, EU = 20, OR = 0 }

function M.compute(amount, region)
  local rate = RATES[region]
  if rate == nil then
    error("unknown region:" .. tostring(region), 0)
  end
  return (amount * rate) // 100
end

return M
""".strip(),
    }
    order_items = [{"qty": 2, "price": 60}, {"qty": 3, "price": 20}]
    add_pair(
        "wave13c-lua-multifile-order", "coupon-save10-vs-flat25",
        {"entry": "quote_order", "entryFile": "main.lua", "files": mf_order_files, "args": [order_items, "US", "SAVE10"]},
        {"entry": "quote_order", "entryFile": "main.lua", "files": mf_order_files, "args": [order_items, "US", "FLAT25"]},
        tier=5, features=["multifile", "code-load", "lua-require"],
    )
    add_pair(
        "wave13c-lua-multifile-order", "region-eu-vs-or",
        {"entry": "quote_order", "entryFile": "main.lua", "files": mf_order_files, "args": [order_items, "EU", "NONE"]},
        {"entry": "quote_order", "entryFile": "main.lua", "files": mf_order_files, "args": [order_items, "OR", "NONE"]},
        tier=5, features=["multifile", "code-load", "lua-require"],
    )
    add_pair(
        "wave13c-lua-multifile-order", "unknown-region-throw",
        {"entry": "quote_order", "entryFile": "main.lua", "files": mf_order_files, "args": [order_items, "JP", "NONE"]},
        {"entry": "quote_order", "entryFile": "main.lua", "files": mf_order_files, "args": [order_items, "US", "NONE"]},
        tier=5, features=["multifile", "code-load", "error-throw"],
    )

    # -----------------------------------------------------------------------
    # 22. Multi-file `require` HTTP route matcher + middleware (with outline!)
    # -----------------------------------------------------------------------
    mf_router_files = {
        "app.lua": """
local matcher = require("lib.matcher")
local mw = require("lib.middleware")

function dispatch(routes, req)
  local m = matcher.find(routes, req.method, req.path)
  if not m then
    return { status = 404, body = "not_found" }
  end
  local auth_err = mw.check_auth(m.route, req.headers or {})
  if auth_err then
    return { status = 403, body = auth_err }
  end
  return { status = 200, handler = m.route.handler, params = m.params }
end
""".strip(),
        "lib/matcher.lua": """
local M = {}

local function split_segs(path)
  local out = {}
  for seg in path:gmatch("[^/]+") do
    out[#out + 1] = seg
  end
  return out
end

function M.find(routes, method, path)
  local p_segs = split_segs(path)
  for i = 1, #routes do
    local r = routes[i]
    if r.method == method then
      local r_segs = split_segs(r.pattern)
      if #r_segs == #p_segs then
        local params = {}
        local ok = true
        for j = 1, #r_segs do
          if r_segs[j]:sub(1, 1) == ":" then
            params[r_segs[j]:sub(2)] = p_segs[j]
          elseif r_segs[j] ~= p_segs[j] then
            ok = false
            break
          end
        end
        if ok then
          return { route = r, params = params }
        end
      end
    end
  end
  return nil
end

return M
""".strip(),
        "lib/middleware.lua": """
local M = {}

function M.check_auth(route, headers)
  if not route.role then return nil end
  local got = headers.role or "guest"
  if got ~= route.role then
    return "need:" .. route.role .. ":got:" .. got
  end
  return nil
end

return M
""".strip(),
    }
    routes_sample = [
        {"method": "GET", "pattern": "/users/:id", "handler": "get_user"},
        {"method": "DELETE", "pattern": "/users/:id", "handler": "del_user", "role": "admin"},
    ]
    add_pair(
        "wave13c-lua-multifile-router", "auth-admin-vs-guest",
        {"entry": "dispatch", "entryFile": "app.lua", "files": mf_router_files, "args": [routes_sample, {"method": "DELETE", "path": "/users/42", "headers": {"role": "admin"}}]},
        {"entry": "dispatch", "entryFile": "app.lua", "files": mf_router_files, "args": [routes_sample, {"method": "DELETE", "path": "/users/42", "headers": {"role": "user"}}]},
        tier=5, features=["multifile", "code-load", "lua-require"],
    )
    add_pair(
        "wave13c-lua-multifile-router", "method-match-vs-404",
        {"entry": "dispatch", "entryFile": "app.lua", "files": mf_router_files, "args": [routes_sample, {"method": "GET", "path": "/users/99", "headers": {}}]},
        {"entry": "dispatch", "entryFile": "app.lua", "files": mf_router_files, "args": [routes_sample, {"method": "POST", "path": "/users/99", "headers": {}}]},
        tier=5, features=["multifile", "code-load", "lua-require"],
    )
    add_pair(
        "wave13c-lua-multifile-router", "outline-plan-segment-mismatch",
        {
            "entry": "dispatch", "entryFile": "app.lua", "files": mf_router_files,
            "codeLoadPlan": [{"path": "lib/matcher.lua", "mode": "outline"}, {"path": "lib/matcher.lua"}, {"path": "lib/middleware.lua"}],
            "args": [routes_sample, {"method": "GET", "path": "/users/7/extra", "headers": {}}],
        },
        {
            "entry": "dispatch", "entryFile": "app.lua", "files": mf_router_files,
            "codeLoadPlan": [{"path": "lib/matcher.lua", "mode": "outline"}, {"path": "lib/matcher.lua"}, {"path": "lib/middleware.lua"}],
            "args": [routes_sample, {"method": "GET", "path": "/users/7", "headers": {}}],
        },
        tier=5, features=["multifile", "code-load", "code-outline"],
    )

    # -----------------------------------------------------------------------
    # 23. Multi-file CLI report generator (`require` + `code.load` + stdin)
    # -----------------------------------------------------------------------
    mf_cli_files = {
        "cli.lua": """
local agg = require("lib.agg")
local fmt = require("lib.fmt")

local mode = arg[1] or "sum"
local nums = {}
for line in io.lines() do
  local v = tonumber(line)
  if v then nums[#nums + 1] = v end
end
if #nums == 0 then
  io.stderr:write("empty input\\n")
  os.exit(1)
end
local res = agg.compute(nums, mode)
print(fmt.line(mode, res, #nums))
""".strip(),
        "lib/agg.lua": """
local M = {}

function M.compute(nums, mode)
  local s = 0
  local hi = nums[1]
  for i = 1, #nums do
    s = s + nums[i]
    if nums[i] > hi then hi = nums[i] end
  end
  if mode == "max" then return hi end
  if mode == "avg" then return s // #nums end
  return s
end

return M
""".strip(),
        "lib/fmt.lua": """
local M = {}

function M.line(mode, val, n)
  return string.format("metric=%s n=%d value=%d", mode, n, val)
end

return M
""".strip(),
    }
    add_pair(
        "wave13c-lua-multifile-cli", "mode-sum-vs-max",
        {"executionKind": "cli", "entryFile": "cli.lua", "files": mf_cli_files, "argv": ["sum"], "stdin": "12\n35\n8\n25\n"},
        {"executionKind": "cli", "entryFile": "cli.lua", "files": mf_cli_files, "argv": ["max"], "stdin": "12\n35\n8\n25\n"},
        tier=5, features=["multifile", "cli", "code-load"],
    )
    add_pair(
        "wave13c-lua-multifile-cli", "mode-avg-vs-empty",
        {"executionKind": "cli", "entryFile": "cli.lua", "files": mf_cli_files, "argv": ["avg"], "stdin": "10\n20\n30\n"},
        {"executionKind": "cli", "entryFile": "cli.lua", "files": mf_cli_files, "argv": ["avg"], "stdin": "\n"},
        tier=5, features=["multifile", "cli", "code-load", "exit-code"],
    )

    # -----------------------------------------------------------------------
    # 24. Stateful virtual host world (`host.env_get`, `fs_*`, `kv_*`)
    # -----------------------------------------------------------------------
    src_host_cfg = r"""
function reconcile_config(cfg_path, out_path)
  local env_name = host.env_get("APP_ENV")
  local ver = host.kv_get("schema_ver")
  local exists = host.fs_exists(cfg_path)
  local raw = exists and host.fs_read_text(cfg_path) or "default=1"
  local next_ver = (ver or 0) + 1
  local rendered = "env=" .. env_name .. ";ver=" .. tostring(next_ver) .. ";" .. raw
  host.fs_write_text(out_path, rendered)
  host.kv_set("schema_ver", next_ver)
  return { env = env_name, ver = next_ver, existed = exists, bytes = #rendered }
end
""".strip()
    add_pair(
        "wave13c-lua-host-config", "fs-exists-true-vs-false",
        {
            "entry": "reconcile_config", "args": ["app.conf", "out.conf"], "source": src_host_cfg,
            "worldMode": "stateful", "batchCommutativeReads": True,
            "initialWorld": {"env": {"APP_ENV": "prod"}, "fs": {"app.conf": "pool=8"}, "kv": {"schema_ver": 4}},
        },
        {
            "entry": "reconcile_config", "args": ["app.conf", "out.conf"], "source": src_host_cfg,
            "worldMode": "stateful", "batchCommutativeReads": True,
            "initialWorld": {"env": {"APP_ENV": "prod"}, "fs": {}, "kv": {"schema_ver": 4}},
        },
        tier=5, features=["stateful-world", "host-io", "batched-reads"],
    )
    add_pair(
        "wave13c-lua-host-config", "env-prod-vs-staging",
        {
            "entry": "reconcile_config", "args": ["svc.conf", "gen.conf"], "source": src_host_cfg,
            "worldMode": "stateful", "batchCommutativeReads": True,
            "initialWorld": {"env": {"APP_ENV": "staging"}, "fs": {"svc.conf": "debug=1"}, "kv": {"schema_ver": 1}},
        },
        {
            "entry": "reconcile_config", "args": ["svc.conf", "gen.conf"], "source": src_host_cfg,
            "worldMode": "stateful", "batchCommutativeReads": True,
            "initialWorld": {"env": {"APP_ENV": "canary"}, "fs": {"svc.conf": "debug=1"}, "kv": {"schema_ver": 1}},
        },
        tier=5, features=["stateful-world", "host-io", "batched-reads"],
    )
    src_host_counter = r"""
function bump_and_log(key, delta)
  local cur = host.kv_get(key) or 0
  local nxt = cur + delta
  host.kv_set(key, nxt)
  local prev_log = host.fs_exists("audit.log") and host.fs_read_text("audit.log") or ""
  local line = key .. ":" .. tostring(cur) .. "->" .. tostring(nxt)
  host.fs_write_text("audit.log", prev_log == "" and line or (prev_log .. "\n" .. line))
  return nxt
end
""".strip()
    add_pair(
        "wave13c-lua-host-config", "audit-append-vs-fresh",
        {
            "entry": "bump_and_log", "args": ["jobs", 5], "source": src_host_counter,
            "worldMode": "stateful",
            "initialWorld": {"fs": {"audit.log": "jobs:0->2"}, "kv": {"jobs": 2}},
        },
        {
            "entry": "bump_and_log", "args": ["jobs", 5], "source": src_host_counter,
            "worldMode": "stateful",
            "initialWorld": {"fs": {}, "kv": {"jobs": 2}},
        },
        tier=5, features=["stateful-world", "host-io"],
    )

    # -----------------------------------------------------------------------
    # 25. Effectful host world with `host.http_request` + kv/fs updates
    # -----------------------------------------------------------------------
    src_host_http = r"""
function sync_flag(flag_name)
  local base_url = host.env_get("API_BASE")
  local cached = host.kv_get("flag:" .. flag_name)
  local resp = host.http_request("GET", base_url .. "/flags/" .. flag_name)
  if resp.status == 200 then
    host.kv_set("flag:" .. flag_name, resp.body)
    host.fs_write_text("last_sync.txt", flag_name .. "=" .. resp.body)
    return { source = "remote", value = resp.body, changed = resp.body ~= cached }
  end
  return { source = "cache", value = cached or "off", changed = false }
end
""".strip()
    add_pair(
        "wave13c-lua-host-http-sync", "http-200-vs-503-fallback",
        {
            "entry": "sync_flag", "args": ["dark_mode"], "source": src_host_http,
            "worldMode": "stateful", "batchCommutativeReads": True,
            "initialWorld": {"env": {"API_BASE": "https://cfg.local"}, "fs": {}, "kv": {"flag:dark_mode": "off"}},
            "fixture": {"calls": [
                {"operation": "http.request", "arguments": [{"method": "GET", "url": "https://cfg.local/flags/dark_mode"}], "status": "fulfilled", "result": {"status": 200, "body": "on"}},
            ]},
        },
        {
            "entry": "sync_flag", "args": ["dark_mode"], "source": src_host_http,
            "worldMode": "stateful", "batchCommutativeReads": True,
            "initialWorld": {"env": {"API_BASE": "https://cfg.local"}, "fs": {}, "kv": {"flag:dark_mode": "off"}},
            "fixture": {"calls": [
                {"operation": "http.request", "arguments": [{"method": "GET", "url": "https://cfg.local/flags/dark_mode"}], "status": "fulfilled", "result": {"status": 503, "body": "unavailable"}},
            ]},
        },
        tier=5, features=["stateful-world", "host-io", "http-request"],
    )
    add_pair(
        "wave13c-lua-host-http-sync", "remote-unchanged-vs-changed",
        {
            "entry": "sync_flag", "args": ["beta"], "source": src_host_http,
            "worldMode": "stateful", "batchCommutativeReads": True,
            "initialWorld": {"env": {"API_BASE": "https://cfg.local"}, "fs": {}, "kv": {"flag:beta": "v1"}},
            "fixture": {"calls": [
                {"operation": "http.request", "arguments": [{"method": "GET", "url": "https://cfg.local/flags/beta"}], "status": "fulfilled", "result": {"status": 200, "body": "v1"}},
            ]},
        },
        {
            "entry": "sync_flag", "args": ["beta"], "source": src_host_http,
            "worldMode": "stateful", "batchCommutativeReads": True,
            "initialWorld": {"env": {"API_BASE": "https://cfg.local"}, "fs": {}, "kv": {"flag:beta": "v1"}},
            "fixture": {"calls": [
                {"operation": "http.request", "arguments": [{"method": "GET", "url": "https://cfg.local/flags/beta"}], "status": "fulfilled", "result": {"status": 200, "body": "v2"}},
            ]},
        },
        tier=5, features=["stateful-world", "host-io", "http-request"],
    )

    # -----------------------------------------------------------------------
    # 26. Multi-file + Stateful Virtual Host World (`require` + `code.load` + `host.*`)
    # -----------------------------------------------------------------------
    mf_host_files = {
        "runner.lua": """
local plan = require("lib.plan")

function migrate(target_ver)
  local cur_ver = host.kv_get("db_ver") or 0
  local env = host.env_get("ENV")
  local steps = plan.steps_between(cur_ver, target_ver)
  if #steps == 0 then
    return { env = env, applied = {}, version = cur_ver }
  end
  local report = table.concat(steps, ",")
  host.fs_write_text("migrations.log", env .. ":" .. report)
  host.kv_set("db_ver", target_ver)
  return { env = env, applied = steps, version = target_ver }
end
""".strip(),
        "lib/plan.lua": """
local M = {}
local NAMES = { [1] = "init_users", [2] = "add_index", [3] = "add_audit", [4] = "add_tags" }

function M.steps_between(cur_ver, target_ver)
  local out = {}
  for v = cur_ver + 1, target_ver do
    out[#out + 1] = NAMES[v] or ("step_" .. tostring(v))
  end
  return out
end

return M
""".strip(),
    }
    add_pair(
        "wave13c-lua-multifile-host", "migrate-apply-vs-noop",
        {
            "entry": "migrate", "entryFile": "runner.lua", "files": mf_host_files, "args": [3],
            "worldMode": "stateful", "batchCommutativeReads": True,
            "initialWorld": {"env": {"ENV": "prod"}, "fs": {}, "kv": {"db_ver": 1}},
        },
        {
            "entry": "migrate", "entryFile": "runner.lua", "files": mf_host_files, "args": [3],
            "worldMode": "stateful", "batchCommutativeReads": True,
            "initialWorld": {"env": {"ENV": "prod"}, "fs": {}, "kv": {"db_ver": 3}},
        },
        tier=5, features=["multifile", "stateful-world", "code-load", "host-io"],
    )
    add_pair(
        "wave13c-lua-multifile-host", "migrate-fallback-step-name",
        {
            "entry": "migrate", "entryFile": "runner.lua", "files": mf_host_files, "args": [5],
            "worldMode": "stateful", "batchCommutativeReads": True,
            "initialWorld": {"env": {"ENV": "dev"}, "fs": {}, "kv": {"db_ver": 3}},
        },
        {
            "entry": "migrate", "entryFile": "runner.lua", "files": mf_host_files, "args": [4],
            "worldMode": "stateful", "batchCommutativeReads": True,
            "initialWorld": {"env": {"ENV": "dev"}, "fs": {}, "kv": {"db_ver": 3}},
        },
        tier=5, features=["multifile", "stateful-world", "code-load", "host-io"],
    )

    return specs


# ===========================================================================
# LANGUAGE #15: NATIVE STANDALONE JQ 1.8.1 CATALOG (24 families, 114 tasks, 57 pairs)
# ===========================================================================

def build_jq_specs() -> list[dict[str, Any]]:
    specs: list[dict[str, Any]] = []
    seq = 0
    pair_seq = 0

    def add_pair(
        family: str,
        pair_kind: str,
        a: dict[str, Any],
        b: dict[str, Any],
        *,
        tier: int = 3,
        features: list[str] | None = None,
    ) -> None:
        nonlocal seq, pair_seq
        pair_seq += 1
        pid = f"wave13c-jq-pair:{pair_kind}:{pair_seq:03d}"
        base_feats = sorted(set(["jq", "cli", "wave13c", *(features or [])]))
        for role, item in (("base", a), ("counterfactual", b)):
            seq += 1
            slug = family.replace("wave13c-jq-", "")
            tid = item.get("id") or f"jq-w13c-{slug}-{seq:03d}"
            meta = dict(item.get("metadata") or {})
            meta.update({
                "track": "wave13c-jq",
                "language": "jq",
                "pairId": pid,
                "pairRole": role,
                "pairKind": pair_kind,
                "features": sorted(set(base_feats + list(meta.get("features") or []))),
                "tier": int(item.get("tier", tier)),
            })
            row = {
                **item,
                "id": tid,
                "family": family,
                "language": "jq",
                "executionKind": "cli",
                "tier": meta["tier"],
                "features": meta["features"],
                "metadata": meta,
            }
            specs.append(row)

    # -----------------------------------------------------------------------
    # 1. Pipes `|`, `select`, `map`, `--arg` / `--argjson` filtering & sorting
    # -----------------------------------------------------------------------
    src_pipe_sel = r"""
map(select(.env == $target and .latency_ms >= $min_ms))
| sort_by(-.latency_ms, .id)
| {
    env: $target,
    count: length,
    ids: map(.id),
    max_ms: (if length > 0 then .[0].latency_ms else null end)
  }
""".strip()
    in_reqs = _json_compact([
        {"id": "r1", "env": "prod", "latency_ms": 120},
        {"id": "r2", "env": "stage", "latency_ms": 240},
        {"id": "r3", "env": "prod", "latency_ms": 310},
        {"id": "r4", "env": "prod", "latency_ms": 85},
    ]) + "\n"
    add_pair(
        "wave13c-jq-pipe-select", "arg-env-flip",
        {"argv": ["-c", "--arg", "target", "prod", "--argjson", "min_ms", "100"], "stdin": in_reqs, "source": src_pipe_sel},
        {"argv": ["-c", "--arg", "target", "stage", "--argjson", "min_ms", "100"], "stdin": in_reqs, "source": src_pipe_sel},
        tier=3, features=["jq-pipes", "jq-args"],
    )
    add_pair(
        "wave13c-jq-pipe-select", "argjson-threshold-empty",
        {"argv": ["-c", "--arg", "target", "prod", "--argjson", "min_ms", "200"], "stdin": in_reqs, "source": src_pipe_sel},
        {"argv": ["-c", "--arg", "target", "prod", "--argjson", "min_ms", "400"], "stdin": in_reqs, "source": src_pipe_sel},
        tier=3, features=["jq-pipes", "jq-args"],
    )

    # -----------------------------------------------------------------------
    # 2. Comma generators `,`, `.[]` unpacking & Cartesian combinations
    # -----------------------------------------------------------------------
    src_comma = r"""
def expand_pair:
  . as $root
  | [
      $root.users[] as $u
      | $root.roles[] as $r
      | select(($u.level >= $r.min_level) and ($include_archived or ($r.archived | not)))
      | "\($u.name):\($r.name)"
    ];
expand_pair | { count: length, grants: . }
""".strip()
    in_grants = _json_compact({
        "users": [{"name": "ada", "level": 3}, {"name": "bob", "level": 1}],
        "roles": [
            {"name": "read", "min_level": 1, "archived": False},
            {"name": "admin", "min_level": 3, "archived": False},
            {"name": "legacy", "min_level": 1, "archived": True},
        ],
    }) + "\n"
    add_pair(
        "wave13c-jq-comma-gen", "archived-toggle",
        {"argv": ["-c", "--argjson", "include_archived", "false"], "stdin": in_grants, "source": src_comma},
        {"argv": ["-c", "--argjson", "include_archived", "true"], "stdin": in_grants, "source": src_comma},
        tier=4, features=["jq-generators", "jq-args"],
    )
    src_multi_emit = r"""
.items[] | (.id, (.tags[] | "\(.):tag"))
""".strip()
    add_pair(
        "wave13c-jq-comma-gen", "multi-output-stream",
        {"argv": ["-c"], "stdin": '{"items":[{"id":"x","tags":["a","b"]},{"id":"y","tags":[]}]}\n', "source": src_multi_emit},
        {"argv": ["-c"], "stdin": '{"items":[{"id":"x","tags":["a"]},{"id":"y","tags":["c"]}]}\n', "source": src_multi_emit},
        tier=3, features=["jq-generators"],
    )

    # -----------------------------------------------------------------------
    # 3. `reduce` stateful ledger & overdraft/fee engine
    # -----------------------------------------------------------------------
    src_reduce_ledger = r"""
reduce .[] as $tx (
  { bal: $start, fees: 0, rejected: 0, log: [] };
  if $tx.kind == "dep" then
    .bal += $tx.amt | .log += ["+\($tx.amt)=\(.bal)"]
  elif (.bal - $tx.amt) >= (-$limit) then
    .bal -= $tx.amt
    | (if .bal < 0 then .fees += 5 | .bal -= 5 else . end)
    | .log += ["-\($tx.amt)=\(.bal)"]
  else
    .rejected += 1 | .log += ["REJ(\($tx.amt))"]
  end
)
""".strip()
    in_txs = _json_compact([
        {"kind": "dep", "amt": 30},
        {"kind": "wdr", "amt": 90},
        {"kind": "wdr", "amt": 40},
        {"kind": "dep", "amt": 50},
    ]) + "\n"
    add_pair(
        "wave13c-jq-reduce-ledger", "overdraft-limit-flip",
        {"argv": ["-c", "--argjson", "start", "50", "--argjson", "limit", "20"], "stdin": in_txs, "source": src_reduce_ledger},
        {"argv": ["-c", "--argjson", "start", "50", "--argjson", "limit", "0"], "stdin": in_txs, "source": src_reduce_ledger},
        tier=4, features=["jq-reduce", "stateful-fold"],
    )
    add_pair(
        "wave13c-jq-reduce-ledger", "start-balance-flip",
        {"argv": ["-c", "--argjson", "start", "100", "--argjson", "limit", "10"], "stdin": in_txs, "source": src_reduce_ledger},
        {"argv": ["-c", "--argjson", "start", "20", "--argjson", "limit", "10"], "stdin": in_txs, "source": src_reduce_ledger},
        tier=4, features=["jq-reduce", "stateful-fold"],
    )
    src_reduce_hist = r"""
reduce .[] as $w ({}; .[$w] = ((.[$w] // 0) + 1))
| to_entries | map(select(.value >= $min)) | sort_by(-.value, .key)
""".strip()
    add_pair(
        "wave13c-jq-reduce-ledger", "word-freq-min-flip",
        {"argv": ["-c", "--argjson", "min", "2"], "stdin": '["go","lua","jq","lua","jq","jq","c"]\n', "source": src_reduce_hist},
        {"argv": ["-c", "--argjson", "min", "3"], "stdin": '["go","lua","jq","lua","jq","jq","c"]\n', "source": src_reduce_hist},
        tier=3, features=["jq-reduce"],
    )

    # -----------------------------------------------------------------------
    # 4. `foreach` sliding window & running-streak stream transformer
    # -----------------------------------------------------------------------
    src_foreach_win = r"""
[
  foreach .[] as $x (
    { win: [], idx: 0 };
    .idx += 1 | .win = ((.win + [$x]) | if length > $k then .[1:] else . end);
    if (.win | length) == $k then
      { idx: .idx, sum: (.win | add), min: (.win | min), max: (.win | max) }
    else
      empty
    end
  )
]
""".strip()
    add_pair(
        "wave13c-jq-foreach-window", "window-size-2-vs-3",
        {"argv": ["-c", "--argjson", "k", "2"], "stdin": "[4,9,2,7,5]\n", "source": src_foreach_win},
        {"argv": ["-c", "--argjson", "k", "3"], "stdin": "[4,9,2,7,5]\n", "source": src_foreach_win},
        tier=4, features=["jq-foreach", "sliding-window"],
    )
    add_pair(
        "wave13c-jq-foreach-window", "window-size-too-large",
        {"argv": ["-c", "--argjson", "k", "4"], "stdin": "[10,-3,8,1,6]\n", "source": src_foreach_win},
        {"argv": ["-c", "--argjson", "k", "6"], "stdin": "[10,-3,8,1,6]\n", "source": src_foreach_win},
        tier=4, features=["jq-foreach", "sliding-window"],
    )
    src_foreach_streak = r"""
[
  foreach .[] as $ok (
    { cur: 0, best: 0 };
    if $ok then .cur += 1 | (if .cur > .best then .best = .cur else . end)
    else .cur = 0 end;
    .
  )
] | last
""".strip()
    add_pair(
        "wave13c-jq-foreach-window", "streak-break-vs-cont",
        {"argv": ["-c"], "stdin": "[true,true,false,true,true,true,false,true]\n", "source": src_foreach_streak},
        {"argv": ["-c"], "stdin": "[true,true,true,true,false,true,true,true]\n", "source": src_foreach_streak},
        tier=4, features=["jq-foreach"],
    )

    # -----------------------------------------------------------------------
    # 5. `group_by`, `sort_by`, `unique_by`, `min_by` / `max_by` multi-metric rollup
    # -----------------------------------------------------------------------
    src_groupby = r"""
group_by(.team)
| map({
    team: .[0].team,
    members: (map(.user) | unique | sort),
    total: (map(.pts) | add),
    top: (max_by(.pts) | .user)
  })
| map(select(.total >= $min_total))
| sort_by(-.total, .team)
""".strip()
    in_scores = _json_compact([
        {"team": "alpha", "user": "u1", "pts": 15},
        {"team": "beta", "user": "u2", "pts": 40},
        {"team": "alpha", "user": "u3", "pts": 30},
        {"team": "alpha", "user": "u1", "pts": 10},
        {"team": "gamma", "user": "u4", "pts": 12},
    ]) + "\n"
    add_pair(
        "wave13c-jq-groupby-agg", "min-total-filter",
        {"argv": ["-c", "--argjson", "min_total", "20"], "stdin": in_scores, "source": src_groupby},
        {"argv": ["-c", "--argjson", "min_total", "50"], "stdin": in_scores, "source": src_groupby},
        tier=4, features=["jq-groupby", "aggregation"],
    )
    add_pair(
        "wave13c-jq-groupby-agg", "all-teams-vs-none",
        {"argv": ["-c", "--argjson", "min_total", "0"], "stdin": in_scores, "source": src_groupby},
        {"argv": ["-c", "--argjson", "min_total", "100"], "stdin": in_scores, "source": src_groupby},
        tier=4, features=["jq-groupby", "aggregation"],
    )
    src_uniq_by = r"""
sort_by(.ts) | (if $keep == "last" then reverse else . end) | unique_by(.key) | sort_by(.key)
""".strip()
    in_events = _json_compact([
        {"key": "a", "ts": 1, "val": "old"},
        {"key": "b", "ts": 2, "val": "only"},
        {"key": "a", "ts": 5, "val": "new"},
    ]) + "\n"
    add_pair(
        "wave13c-jq-groupby-agg", "unique-by-first-vs-last",
        {"argv": ["-c", "--arg", "keep", "first"], "stdin": in_events, "source": src_uniq_by},
        {"argv": ["-c", "--arg", "keep", "last"], "stdin": in_events, "source": src_uniq_by},
        tier=4, features=["jq-groupby", "dedup"],
    )

    # -----------------------------------------------------------------------
    # 6. `to_entries` / `from_entries` / `with_entries` key transform & pivot
    # -----------------------------------------------------------------------
    src_entries = r"""
with_entries(
  select(.value != null and (.key | startswith("_") | not))
  | .key = ($prefix + (.key | ascii_upcase))
  | .value = (if (.value | type) == "number" then .value * $scale else .value end)
)
""".strip()
    in_obj = '{"_secret":99,"cpu":4,"mem":null,"host":"n1"}\n'
    add_pair(
        "wave13c-jq-entries-transform", "prefix-and-scale",
        {"argv": ["-c", "--arg", "prefix", "APP_", "--argjson", "scale", "2"], "stdin": in_obj, "source": src_entries},
        {"argv": ["-c", "--arg", "prefix", "SRV_", "--argjson", "scale", "10"], "stdin": in_obj, "source": src_entries},
        tier=3, features=["jq-entries"],
    )
    src_pivot = r"""
to_entries
| map(.key as $k | .value | to_entries | map({row: $k, col: .key, val: .value}))
| add
| group_by(.col)
| map({ key: .[0].col, value: (map({key: .row, value: .val}) | from_entries) })
| from_entries
""".strip()
    add_pair(
        "wave13c-jq-entries-transform", "matrix-transpose",
        {"argv": ["-c"], "stdin": '{"r1":{"a":1,"b":2},"r2":{"a":3,"b":4}}\n', "source": src_pivot},
        {"argv": ["-c"], "stdin": '{"r1":{"a":1,"c":9},"r2":{"a":3,"c":7}}\n', "source": src_pivot},
        tier=4, features=["jq-entries", "pivot"],
    )

    # -----------------------------------------------------------------------
    # 7. Update assignment `|=`, `+=`, `del(...)` selective nested patching
    # -----------------------------------------------------------------------
    src_update = r"""
(.items[] | select(.active)) |= (.qty += $bonus | .tag = "boosted")
| del(.items[] | select(.qty <= 0))
| .total_qty = ([.items[].qty] | add // 0)
""".strip()
    in_inv = _json_compact({
        "items": [
            {"id": 1, "active": True, "qty": 3},
            {"id": 2, "active": False, "qty": 0},
            {"id": 3, "active": True, "qty": -1},
        ]
    }) + "\n"
    add_pair(
        "wave13c-jq-update-del", "bonus-rescues-negative-qty",
        {"argv": ["-c", "--argjson", "bonus", "2"], "stdin": in_inv, "source": src_update},
        {"argv": ["-c", "--argjson", "bonus", "1"], "stdin": in_inv, "source": src_update},
        tier=4, features=["jq-update-assign", "jq-del"],
    )
    add_pair(
        "wave13c-jq-update-del", "zero-bonus-vs-large",
        {"argv": ["-c", "--argjson", "bonus", "0"], "stdin": in_inv, "source": src_update},
        {"argv": ["-c", "--argjson", "bonus", "5"], "stdin": in_inv, "source": src_update},
        tier=4, features=["jq-update-assign", "jq-del"],
    )
    src_del_keys = r"""
del(.. | objects | .debug?, .tmp?)
| (.config.retries //= 3)
| (.config.timeout |= if . > $max_t then $max_t else . end)
""".strip()
    in_cfg = '{"config":{"timeout":90},"meta":{"debug":true,"ok":1},"tmp":42}\n'
    add_pair(
        "wave13c-jq-update-del", "clamp-timeout-and-default-retries",
        {"argv": ["-c", "--argjson", "max_t", "30"], "stdin": in_cfg, "source": src_del_keys},
        {"argv": ["-c", "--argjson", "max_t", "120"], "stdin": in_cfg, "source": src_del_keys},
        tier=4, features=["jq-update-assign", "jq-del"],
    )

    # -----------------------------------------------------------------------
    # 8. `walk(...)` recursive PII redaction, null pruning & normalization
    # -----------------------------------------------------------------------
    src_walk_redact = r"""
walk(
  if type == "object" then
    with_entries(
      if (.key | test("token|secret|password"; "i")) then
        .value = (if $mask == "drop" then empty else $mask end)
      elif $drop_nulls and .value == null then
        empty
      else
        .
      end
    )
  else
    .
  end
)
""".strip()
    in_pii = _json_compact({
        "user": "alice",
        "apiToken": "tok_123",
        "note": None,
        "nested": {"password": "pw", "keep": 7, "empty": None},
    }) + "\n"
    add_pair(
        "wave13c-jq-walk-redact", "redact-vs-drop-secrets",
        {"argv": ["-c", "--arg", "mask", "***", "--argjson", "drop_nulls", "true"], "stdin": in_pii, "source": src_walk_redact},
        {"argv": ["-c", "--arg", "mask", "drop", "--argjson", "drop_nulls", "true"], "stdin": in_pii, "source": src_walk_redact},
        tier=5, features=["jq-walk", "recursion"],
    )
    add_pair(
        "wave13c-jq-walk-redact", "drop-nulls-vs-keep-nulls",
        {"argv": ["-c", "--arg", "mask", "REDACTED", "--argjson", "drop_nulls", "false"], "stdin": in_pii, "source": src_walk_redact},
        {"argv": ["-c", "--arg", "mask", "REDACTED", "--argjson", "drop_nulls", "true"], "stdin": in_pii, "source": src_walk_redact},
        tier=5, features=["jq-walk", "recursion"],
    )
    src_walk_norm = r"""
walk(
  if type == "array" then sort_by(tostring)
  elif type == "string" then ascii_downcase
  else . end
)
""".strip()
    add_pair(
        "wave13c-jq-walk-redact", "walk-normalize-nested",
        {"argv": ["-c"], "stdin": '{"Tags":["Beta","Alpha"],"Meta":{"Env":"PROD","Ids":[3,1,2]}}\n', "source": src_walk_norm},
        {"argv": ["-c"], "stdin": '{"Tags":["Gamma","Alpha"],"Meta":{"Env":"DEV","Ids":[9,4]}}\n', "source": src_walk_norm},
        tier=4, features=["jq-walk", "recursion"],
    )

    # -----------------------------------------------------------------------
    # 9. Recursive descent `..` & `paths(scalars)` flattening
    # -----------------------------------------------------------------------
    src_flatten = r"""
. as $root
| [paths(scalars) as $p | { key: ($p | map(tostring) | join(".")), value: ($root | getpath($p)) }]
| from_entries
""".strip()
    add_pair(
        "wave13c-jq-recurse-descent", "flatten-paths-nested",
        {"argv": ["-c"], "stdin": '{"a":{"b":[10,20],"c":true},"d":"x"}\n', "source": src_flatten},
        {"argv": ["-c"], "stdin": '{"a":{"b":[10],"c":false},"e":{"f":99}}\n', "source": src_flatten},
        tier=4, features=["jq-paths", "recursive-descent"],
    )
    src_desc_sum = r"""
{
  numbers: [.. | numbers],
  sum: ([.. | numbers] | add // 0),
  strings: ([.. | strings] | sort)
}
""".strip()
    add_pair(
        "wave13c-jq-recurse-descent", "collect-all-scalars",
        {"argv": ["-c"], "stdin": '{"x":[1,{"y":"hi","z":4}],"k":"ok"}\n', "source": src_desc_sum},
        {"argv": ["-c"], "stdin": '{"x":[{"y":"ab"}],"k":"cd"}\n', "source": src_desc_sum},
        tier=4, features=["recursive-descent"],
    )

    # -----------------------------------------------------------------------
    # 10. `try ... catch ...`, alternative `//`, & `halt_error` counterfactuals
    # -----------------------------------------------------------------------
    src_try_alt = r"""
def safe_div($a; $b):
  try (if $b == 0 then error("div_by_zero") else ($a / $b) end)
  catch ("ERR:" + .);

map({
  id: .id,
  val: (if .a != null and .b != null then safe_div(.a; .b) else (.fallback // "MISSING") end)
})
""".strip()
    in_divs = _json_compact([
        {"id": 1, "a": 20, "b": 4},
        {"id": 2, "a": 9, "b": 0},
        {"id": 3, "fallback": "N/A"},
        {"id": 4},
    ]) + "\n"
    add_pair(
        "wave13c-jq-try-alt", "div0-catch-vs-clean",
        {"argv": ["-c"], "stdin": in_divs, "source": src_try_alt},
        {"argv": ["-c"], "stdin": '[{"id":1,"a":20,"b":5},{"id":2,"a":9,"b":3},{"id":3,"fallback":false}]\n', "source": src_try_alt},
        tier=4, features=["jq-try-catch", "jq-alt-operator"],
    )
    src_halt = r"""
if (.version // 0) < $min_ver then
  "unsupported version \(.version // "none")\n" | halt_error(3)
else
  { ok: true, version: .version, name: (.name // "anon") }
end
""".strip()
    add_pair(
        "wave13c-jq-try-alt", "halt-error-3-vs-ok",
        {"argv": ["-c", "--argjson", "min_ver", "2"], "stdin": '{"version":1,"name":"svc"}\n', "source": src_halt},
        {"argv": ["-c", "--argjson", "min_ver", "2"], "stdin": '{"version":2,"name":"svc"}\n', "source": src_halt},
        tier=4, features=["jq-try-catch", "exit-code"],
    )
    src_try_json = r"""
map(. as $raw | try fromjson catch { parse_error: ., raw: $raw })
""".strip()
    add_pair(
        "wave13c-jq-try-alt", "fromjson-recovery",
        {"argv": ["-c"], "stdin": '["{\\"a\\":1}","bad{json","[2,3]"]\n', "source": src_try_json},
        {"argv": ["-c"], "stdin": '["{\\"a\\":1}","\\"hi\\"","[2,3]"]\n', "source": src_try_json},
        tier=4, features=["jq-try-catch"],
    )

    # -----------------------------------------------------------------------
    # 11. Custom recursive `def eval` AST evaluator with env bindings
    # -----------------------------------------------------------------------
    src_ast = r"""
def eval_node($env):
  if .op == "lit" then .val
  elif .op == "var" then ($env[.name] // error("unbound:" + .name))
  elif .op == "add" then (.l | eval_node($env)) + (.r | eval_node($env))
  elif .op == "mul" then (.l | eval_node($env)) * (.r | eval_node($env))
  elif .op == "sub" then (.l | eval_node($env)) - (.r | eval_node($env))
  elif .op == "if" then
    if (.cond | eval_node($env)) != 0 then (.t | eval_node($env)) else (.f | eval_node($env)) end
  else error("bad_op:" + .op) end;

.env as $e | try { ok: true, result: (.ast | eval_node($e)) } catch { ok: false, error: . }
""".strip()
    ast_a = {
        "env": {"x": 5, "y": 3},
        "ast": {"op": "mul", "l": {"op": "add", "l": {"op": "var", "name": "x"}, "r": {"op": "lit", "val": 2}}, "r": {"op": "var", "name": "y"}},
    }
    ast_b = {
        "env": {"x": 5},
        "ast": ast_a["ast"],
    }
    add_pair(
        "wave13c-jq-ast-eval", "bound-vs-unbound-var",
        {"argv": ["-c"], "stdin": _json_compact(ast_a) + "\n", "source": src_ast},
        {"argv": ["-c"], "stdin": _json_compact(ast_b) + "\n", "source": src_ast},
        tier=5, features=["jq-recursive-def", "ast-eval"],
    )
    ast_if_t = {
        "env": {"flag": 1, "a": 10, "b": 4},
        "ast": {"op": "if", "cond": {"op": "var", "name": "flag"}, "t": {"op": "sub", "l": {"op": "var", "name": "a"}, "r": {"op": "var", "name": "b"}}, "f": {"op": "lit", "val": -1}},
    }
    ast_if_f = {**ast_if_t, "env": {"flag": 0, "a": 10, "b": 4}}
    add_pair(
        "wave13c-jq-ast-eval", "if-branch-true-vs-false",
        {"argv": ["-c"], "stdin": _json_compact(ast_if_t) + "\n", "source": src_ast},
        {"argv": ["-c"], "stdin": _json_compact(ast_if_f) + "\n", "source": src_ast},
        tier=5, features=["jq-recursive-def", "ast-eval"],
    )
    ast_bad = {"env": {}, "ast": {"op": "pow", "l": {"op": "lit", "val": 2}, "r": {"op": "lit", "val": 3}}}
    ast_ok = {"env": {}, "ast": {"op": "mul", "l": {"op": "lit", "val": 2}, "r": {"op": "lit", "val": 3}}}
    add_pair(
        "wave13c-jq-ast-eval", "unknown-op-catch",
        {"argv": ["-c"], "stdin": _json_compact(ast_bad) + "\n", "source": src_ast},
        {"argv": ["-c"], "stdin": _json_compact(ast_ok) + "\n", "source": src_ast},
        tier=5, features=["jq-recursive-def", "ast-eval"],
    )

    # -----------------------------------------------------------------------
    # 12. Recursive `def` tree size rollup & depth tagging
    # -----------------------------------------------------------------------
    src_tree = r"""
def rollup($depth):
  if .children then
    (.children | map(rollup($depth + 1))) as $kids
    | {
        name: .name,
        depth: $depth,
        total_size: (($kids | map(.total_size) | add) // 0),
        files: (($kids | map(.files) | add) // 0),
        children: $kids
      }
  else
    { name: .name, depth: $depth, total_size: .size, files: 1 }
  end;
rollup(0)
""".strip()
    tree_a = {"name": "root", "children": [{"name": "a.txt", "size": 10}, {"name": "sub", "children": [{"name": "b.txt", "size": 25}, {"name": "c.txt", "size": 15}]}]}
    tree_b = {"name": "root", "children": [{"name": "a.txt", "size": 10}, {"name": "empty", "children": []}]}
    add_pair(
        "wave13c-jq-tree-rollup", "nested-vs-empty-dir",
        {"argv": ["-c"], "stdin": _json_compact(tree_a) + "\n", "source": src_tree},
        {"argv": ["-c"], "stdin": _json_compact(tree_b) + "\n", "source": src_tree},
        tier=5, features=["jq-recursive-def", "trees"],
    )
    src_tree_prune = r"""
def prune($min):
  if .children then
    .children |= (map(prune($min)) | map(select(. != null)))
    | if (.children | length) == 0 then null else . end
  else
    if .size >= $min then . else null end
  end;
prune($min)
""".strip()
    add_pair(
        "wave13c-jq-tree-rollup", "prune-threshold-flip",
        {"argv": ["-c", "--argjson", "min", "15"], "stdin": _json_compact(tree_a) + "\n", "source": src_tree_prune},
        {"argv": ["-c", "--argjson", "min", "30"], "stdin": _json_compact(tree_a) + "\n", "source": src_tree_prune},
        tier=5, features=["jq-recursive-def", "trees"],
    )

    # -----------------------------------------------------------------------
    # 13. Custom recursive `def` BFS shortest-hop distance on adjacency map
    # -----------------------------------------------------------------------
    src_bfs = r"""
def bfs($adj; $queue; $dist):
  if ($queue | length) == 0 then
    $dist
  else
    $queue[0] as $cur
    | ($dist[$cur] + 1) as $nd
    | ($adj[$cur] // [] | map(select($dist[.] == null))) as $new_nodes
    | (reduce $new_nodes[] as $n ($dist; .[$n] = $nd)) as $dist2
    | bfs($adj; ($queue[1:] + $new_nodes); $dist2)
  end;

. as $g | bfs($g.adj; [$g.start]; { ($g.start): 0 })
""".strip()
    g1 = {"start": "A", "adj": {"A": ["B", "C"], "B": ["D"], "C": ["D", "E"], "D": ["F"], "E": [], "F": []}}
    g2 = {"start": "A", "adj": {"A": ["B"], "B": ["C"], "C": ["A"], "D": ["E"]}}
    add_pair(
        "wave13c-jq-graph-bfs", "diamond-dag-vs-disconnected-cycle",
        {"argv": ["-c"], "stdin": _json_compact(g1) + "\n", "source": src_bfs},
        {"argv": ["-c"], "stdin": _json_compact(g2) + "\n", "source": src_bfs},
        tier=5, features=["jq-recursive-def", "graphs"],
    )
    add_pair(
        "wave13c-jq-graph-bfs", "different-start-node",
        {"argv": ["-c"], "stdin": _json_compact({**g1, "start": "B"}) + "\n", "source": src_bfs},
        {"argv": ["-c"], "stdin": _json_compact({**g1, "start": "C"}) + "\n", "source": src_bfs},
        tier=5, features=["jq-recursive-def", "graphs"],
    )

    # -----------------------------------------------------------------------
    # 14. Topological dependency resolver & cycle detector via recursive `def`
    # -----------------------------------------------------------------------
    src_dep = r"""
def resolve($deps; $done):
  ($deps | keys | map(select(($done | index(.)) == null))) as $rem
  | if ($rem | length) == 0 then
      { ok: true, order: $done }
    else
      ($rem | map(select(($deps[.] // [] | all(. as $d | ($done | index($d)) != null)))) | sort) as $ready
      | if ($ready | length) == 0 then
          { ok: false, stuck: ($rem | sort), partial: $done }
        else
          resolve($deps; $done + $ready)
        end
    end;
resolve(.; [])
""".strip()
    add_pair(
        "wave13c-jq-dep-order", "acyclic-vs-cyclic-deps",
        {"argv": ["-c"], "stdin": '{"app":["api","ui"],"api":["db"],"ui":["api"],"db":[]}\n', "source": src_dep},
        {"argv": ["-c"], "stdin": '{"app":["api"],"api":["db"],"db":["app"]}\n', "source": src_dep},
        tier=5, features=["jq-recursive-def", "graphs"],
    )
    add_pair(
        "wave13c-jq-dep-order", "independent-roots",
        {"argv": ["-c"], "stdin": '{"a":[],"b":[],"c":["a","b"]}\n', "source": src_dep},
        {"argv": ["-c"], "stdin": '{"a":["b"],"b":[],"c":["a"]}\n', "source": src_dep},
        tier=5, features=["jq-recursive-def", "graphs"],
    )

    # -----------------------------------------------------------------------
    # 15. `-s` (slurp) JSONL event stream sessionizer & funnel analytics
    # -----------------------------------------------------------------------
    src_slurp = r"""
group_by(.uid)
| map({
    uid: .[0].uid,
    steps: (sort_by(.ts) | map(.ev)),
    converted: (any(.ev == "buy")),
    spend: ([.[] | select(.ev == "buy") | .amt] | add // 0)
  })
| {
    users: length,
    buyers: ([.[] | select(.converted)] | length),
    revenue: ([.[].spend] | add // 0),
    details: sort_by(.uid)
  }
""".strip()
    jsonl_a = (
        '{"uid":"u2","ts":10,"ev":"view"}\n'
        '{"uid":"u1","ts":5,"ev":"view"}\n'
        '{"uid":"u1","ts":12,"ev":"buy","amt":45}\n'
        '{"uid":"u2","ts":20,"ev":"cart"}\n'
        '{"uid":"u1","ts":25,"ev":"buy","amt":30}\n'
    )
    jsonl_b = (
        '{"uid":"u2","ts":10,"ev":"view"}\n'
        '{"uid":"u1","ts":5,"ev":"view"}\n'
        '{"uid":"u2","ts":20,"ev":"buy","amt":19}\n'
    )
    add_pair(
        "wave13c-jq-jsonl-slurp", "slurp-buyers-funnel",
        {"argv": ["-c", "-s"], "stdin": jsonl_a, "source": src_slurp},
        {"argv": ["-c", "-s"], "stdin": jsonl_b, "source": src_slurp},
        tier=4, features=["jq-slurp", "jsonl-analytics"],
    )
    src_slurp_err = r"""
{
  total: length,
  by_status: (group_by(.code) | map({ key: (.[0].code | tostring), value: length }) | from_entries),
  err_rate_pct: (if length == 0 then 0 else (([.[] | select(.code >= 500)] | length) * 100 / length | floor) end)
}
""".strip()
    add_pair(
        "wave13c-jq-jsonl-slurp", "http-status-jsonl",
        {"argv": ["-c", "-s"], "stdin": '{"code":200}\n{"code":500}\n{"code":200}\n{"code":503}\n', "source": src_slurp_err},
        {"argv": ["-c", "-s"], "stdin": '{"code":200}\n{"code":200}\n{"code":404}\n{"code":200}\n', "source": src_slurp_err},
        tier=4, features=["jq-slurp", "jsonl-analytics"],
    )

    # -----------------------------------------------------------------------
    # 16. `-n` (`--null-input`) procedural generator with `--argjson`
    # -----------------------------------------------------------------------
    src_null_gen = r"""
[range(1; $n + 1) | . as $r | [range(1; $m + 1) | . * $r]]
| { rows: length, cols: (.[0] | length), diag: [range(0; ([$n, $m] | min)) as $i | .[$i][$i]], grid: . }
""".strip()
    add_pair(
        "wave13c-jq-null-input-gen", "grid-3x3-vs-2x4",
        {"argv": ["-c", "-n", "--argjson", "n", "3", "--argjson", "m", "3"], "stdin": "", "source": src_null_gen},
        {"argv": ["-c", "-n", "--argjson", "n", "2", "--argjson", "m", "4"], "stdin": "", "source": src_null_gen},
        tier=4, features=["jq-null-input", "jq-args"],
    )
    src_fizz = r"""
[range(1; $n + 1) |
  if (. % 15) == 0 then "FB"
  elif (. % 3) == 0 then "F"
  elif (. % 5) == 0 then "B"
  else tostring end
]
""".strip()
    add_pair(
        "wave13c-jq-null-input-gen", "fizzbuzz-range-flip",
        {"argv": ["-c", "-n", "--argjson", "n", "15"], "stdin": "", "source": src_fizz},
        {"argv": ["-c", "-n", "--argjson", "n", "10"], "stdin": "", "source": src_fizz},
        tier=3, features=["jq-null-input", "jq-args"],
    )

    # -----------------------------------------------------------------------
    # 17. `-R -s` raw CSV/TSV parser to typed JSON records & summary stats
    # -----------------------------------------------------------------------
    src_csv = r"""
split("\n")
| map(select(length > 0))
| (.[0] | split(",")) as $hdr
| .[1:]
| map(split(",") | { ($hdr[0]): .[0], ($hdr[1]): (.[1] | tonumber), ($hdr[2]): .[2] })
| {
    rows: length,
    active_sum: ([.[] | select(.[$hdr[2]] == "on") | .[$hdr[1]]] | add // 0),
    items: .
  }
""".strip()
    add_pair(
        "wave13c-jq-csv-raw", "csv-active-sum",
        {"argv": ["-c", "-R", "-s"], "stdin": "name,val,state\na,10,on\nb,25,off\nc,15,on\n", "source": src_csv},
        {"argv": ["-c", "-R", "-s"], "stdin": "name,val,state\na,10,off\nb,25,off\nc,15,on\n", "source": src_csv},
        tier=4, features=["jq-raw-input", "csv-parsing"],
    )
    src_kv_raw = r"""
split("\n")
| map(select(length > 0 and (startswith("#") | not)))
| map(capture("^(?<k>[A-Za-z0-9_]+)=(?<v>.*)$"))
| map(.v as $v | { key: .k, value: (try ($v | tonumber) catch $v) })
| from_entries
""".strip()
    add_pair(
        "wave13c-jq-csv-raw", "env-file-parse-typed",
        {"argv": ["-c", "-R", "-s"], "stdin": "# comment\nPORT=8080\nHOST=localhost\nRETRIES=3\n", "source": src_kv_raw},
        {"argv": ["-c", "-R", "-s"], "stdin": "# comment\nPORT=9090\nMODE=tls\n", "source": src_kv_raw},
        tier=4, features=["jq-raw-input", "jq-regex"],
    )

    # -----------------------------------------------------------------------
    # 18. Structural JSON diff & RFC-6902-style patch applier
    # -----------------------------------------------------------------------
    src_patch = r"""
reduce .ops[] as $op (
  .doc;
  if $op.op == "add" or $op.op == "replace" then
    setpath($op.path; $op.value)
  elif $op.op == "remove" then
    delpaths([$op.path])
  else
    .
  end
)
""".strip()
    patch_a = {
        "doc": {"user": {"name": "ada", "roles": ["viewer"]}, "debug": True},
        "ops": [
            {"op": "replace", "path": ["user", "name"], "value": "grace"},
            {"op": "add", "path": ["user", "roles", 1], "value": "admin"},
            {"op": "remove", "path": ["debug"]},
        ],
    }
    patch_b = {
        "doc": patch_a["doc"],
        "ops": [
            {"op": "add", "path": ["user", "active"], "value": True},
            {"op": "remove", "path": ["user", "roles", 0]},
        ],
    }
    add_pair(
        "wave13c-jq-diff-patch", "rfc6902-patch-ops",
        {"argv": ["-c"], "stdin": _json_compact(patch_a) + "\n", "source": src_patch},
        {"argv": ["-c"], "stdin": _json_compact(patch_b) + "\n", "source": src_patch},
        tier=4, features=["jq-paths", "jq-reduce"],
    )
    src_obj_diff = r"""
.a as $a | .b as $b
| (($a | keys) + ($b | keys) | unique) as $ks
| {
    added: [$ks[] as $k | select(($a | has($k) | not) and ($b | has($k))) | $k],
    removed: [$ks[] as $k | select(($a | has($k)) and ($b | has($k) | not)) | $k],
    changed: [$ks[] as $k | select(($a | has($k)) and ($b | has($k)) and ($a[$k] != $b[$k])) | $k]
  }
""".strip()
    add_pair(
        "wave13c-jq-diff-patch", "object-keys-diff",
        {"argv": ["-c"], "stdin": '{"a":{"x":1,"y":2},"b":{"y":3,"z":4}}\n', "source": src_obj_diff},
        {"argv": ["-c"], "stdin": '{"a":{"x":1,"y":2},"b":{"x":1,"y":2}}\n', "source": src_obj_diff},
        tier=4, features=["jq-diff"],
    )

    # -----------------------------------------------------------------------
    # 19. `indices`, `scan` / `capture` / `gsub` regex log extractor
    # -----------------------------------------------------------------------
    src_regex = r"""
map(
  capture("^(?<lvl>INFO|WARN|ERROR) (?<svc>[a-z]+) ms=(?<ms>[0-9]+)")
  | .ms |= tonumber
)
| {
    slow: [ .[] | select(.ms >= $slow_ms) | .svc ] | unique | sort,
    errors: [ .[] | select(.lvl == "ERROR") ] | length,
    avg_ms: ((map(.ms) | add) / length | floor)
  }
""".strip()
    logs_a = '["INFO api ms=40","WARN db ms=210","ERROR api ms=350","INFO web ms=15"]\n'
    add_pair(
        "wave13c-jq-indices-pattern", "slow-threshold-flip",
        {"argv": ["-c", "--argjson", "slow_ms", "200"], "stdin": logs_a, "source": src_regex},
        {"argv": ["-c", "--argjson", "slow_ms", "300"], "stdin": logs_a, "source": src_regex},
        tier=4, features=["jq-regex", "jq-args"],
    )
    src_indices = r"""
{
  positions: indices($needle),
  count: (indices($needle) | length),
  cleaned: gsub("[^a-z0-9]+"; "-")
}
""".strip()
    add_pair(
        "wave13c-jq-indices-pattern", "needle-indices-and-gsub",
        {"argv": ["-c", "--arg", "needle", "ab"], "stdin": '"ab_cd!!ab--ab"\n', "source": src_indices},
        {"argv": ["-c", "--arg", "needle", "zz"], "stdin": '"ab_cd!!ab--ab"\n', "source": src_indices},
        tier=3, features=["jq-regex", "jq-indices"],
    )

    # -----------------------------------------------------------------------
    # 20. Pure-`jq` hash inner/left join across two JSON collections
    # -----------------------------------------------------------------------
    src_join = r"""
(reduce .customers[] as $c ({}; .[$c.id] = $c)) as $cmap
| [
    .orders[] as $o
    | ($cmap[$o.cid]) as $c
    | if $join_type == "inner" and $c == null then empty
      else { order_id: $o.id, amt: $o.amt, customer: ($c.name // "UNKNOWN") }
      end
  ]
| sort_by(.order_id)
""".strip()
    in_join = _json_compact({
        "customers": [{"id": "c1", "name": "Ada"}, {"id": "c2", "name": "Lin"}],
        "orders": [{"id": 102, "cid": "c9", "amt": 50}, {"id": 101, "cid": "c1", "amt": 80}, {"id": 103, "cid": "c2", "amt": 20}],
    }) + "\n"
    add_pair(
        "wave13c-jq-sql-join", "inner-vs-left-join",
        {"argv": ["-c", "--arg", "join_type", "inner"], "stdin": in_join, "source": src_join},
        {"argv": ["-c", "--arg", "join_type", "left"], "stdin": in_join, "source": src_join},
        tier=4, features=["jq-reduce", "relational-join"],
    )
    add_pair(
        "wave13c-jq-sql-join", "all-matched-orders",
        {"argv": ["-c", "--arg", "join_type", "inner"], "stdin": _json_compact({**json.loads(in_join), "customers": [{"id": "c1", "name": "Ada"}, {"id": "c2", "name": "Lin"}, {"id": "c9", "name": "Max"}]}) + "\n", "source": src_join},
        {"argv": ["-c", "--arg", "join_type", "inner"], "stdin": _json_compact({**json.loads(in_join), "customers": [{"id": "c1", "name": "Ada"}]}) + "\n", "source": src_join},
        tier=4, features=["jq-reduce", "relational-join"],
    )

    # -----------------------------------------------------------------------
    # 21. Multi-file `-L` `include` invoice pipeline (parallel batched code.load!)
    # -----------------------------------------------------------------------
    mf_jq_inc = {
        "main.jq": """
include "pricing";
include "format";

. as $inv
| ($inv.lines | map(line_total) | add // 0) as $sub
| apply_discount($sub; $inv.tier) as $net
| {
    id: $inv.id,
    subtotal: $sub,
    net: $net,
    label: fmt_badge($inv.tier; $net)
  }
""".strip(),
        "lib/pricing.jq": """
def line_total:
  .qty * .unit_price;

def apply_discount($sub; $tier):
  if $tier == "gold" then ($sub * 80 / 100 | floor)
  elif $tier == "silver" then ($sub * 90 / 100 | floor)
  else $sub end;
""".strip(),
        "lib/format.jq": r"""
def fmt_badge($tier; $net):
  "[\($tier | ascii_upcase)] $\($net)";
""".strip(),
    }
    inv_a = {"id": "INV-1", "tier": "gold", "lines": [{"qty": 2, "unit_price": 50}, {"qty": 1, "unit_price": 40}]}
    inv_b = {**inv_a, "tier": "silver"}
    inv_c = {**inv_a, "tier": "basic"}
    add_pair(
        "wave13c-jq-multifile-include", "tier-gold-vs-silver",
        {"entryFile": "main.jq", "files": mf_jq_inc, "argv": ["-c"], "stdin": _json_compact(inv_a) + "\n"},
        {"entryFile": "main.jq", "files": mf_jq_inc, "argv": ["-c"], "stdin": _json_compact(inv_b) + "\n"},
        tier=5, features=["multifile", "code-load", "jq-include"],
    )
    add_pair(
        "wave13c-jq-multifile-include", "tier-basic-vs-empty-lines",
        {"entryFile": "main.jq", "files": mf_jq_inc, "argv": ["-c"], "stdin": _json_compact(inv_c) + "\n"},
        {"entryFile": "main.jq", "files": mf_jq_inc, "argv": ["-c"], "stdin": _json_compact({**inv_c, "lines": []}) + "\n"},
        tier=5, features=["multifile", "code-load", "jq-include"],
    )
    add_pair(
        "wave13c-jq-multifile-include", "outline-plan-gold-vs-basic",
        {
            "entryFile": "main.jq", "files": mf_jq_inc, "argv": ["-c"], "stdin": _json_compact(inv_a) + "\n",
            "codeLoadPlan": [{"path": "lib/pricing.jq", "mode": "outline"}, {"path": "lib/pricing.jq"}, {"path": "lib/format.jq"}],
        },
        {
            "entryFile": "main.jq", "files": mf_jq_inc, "argv": ["-c"], "stdin": _json_compact(inv_c) + "\n",
            "codeLoadPlan": [{"path": "lib/pricing.jq", "mode": "outline"}, {"path": "lib/pricing.jq"}, {"path": "lib/format.jq"}],
        },
        tier=5, features=["multifile", "code-load", "code-outline", "jq-include"],
    )

    # -----------------------------------------------------------------------
    # 22. Multi-file `-L` `import ... as ...` namespaced policy engine
    # -----------------------------------------------------------------------
    mf_jq_imp = {
        "entry.jq": """
import "validate" as V;
import "score" as S;

map(
  . as $u
  | (V::check($u)) as $errs
  | if ($errs | length) > 0 then
      { id: $u.id, status: "invalid", errors: $errs }
    else
      { id: $u.id, status: "ok", score: S::calc($u; $bonus) }
    end
)
""".strip(),
        "lib/validate.jq": """
def check($u):
  [
    (if ($u.age // 0) < 18 then "underage" else empty end),
    (if (($u.email // "") | contains("@") | not) then "bad_email" else empty end)
  ];
""".strip(),
        "lib/score.jq": """
def calc($u; $bonus):
  ($u.age * 2) + (($u.posts // 0) * 5) + $bonus;
""".strip(),
    }
    users_pol = [
        {"id": 1, "age": 22, "email": "a@b.io", "posts": 3},
        {"id": 2, "age": 16, "email": "nope", "posts": 10},
        {"id": 3, "age": 30, "email": "c@d.io", "posts": 0},
    ]
    add_pair(
        "wave13c-jq-multifile-import", "bonus-arg-flip",
        {"entryFile": "entry.jq", "files": mf_jq_imp, "argv": ["-c", "--argjson", "bonus", "10"], "stdin": _json_compact(users_pol) + "\n"},
        {"argv": ["-c", "--argjson", "bonus", "0"], "entryFile": "entry.jq", "files": mf_jq_imp, "stdin": _json_compact(users_pol) + "\n"},
        tier=5, features=["multifile", "code-load", "jq-import"],
    )
    add_pair(
        "wave13c-jq-multifile-import", "fix-validation-errors",
        {"entryFile": "entry.jq", "files": mf_jq_imp, "argv": ["-c", "--argjson", "bonus", "5"], "stdin": _json_compact([{"id": 2, "age": 17, "email": "x@y.io", "posts": 4}]) + "\n"},
        {"entryFile": "entry.jq", "files": mf_jq_imp, "argv": ["-c", "--argjson", "bonus", "5"], "stdin": _json_compact([{"id": 2, "age": 18, "email": "x@y.io", "posts": 4}]) + "\n"},
        tier=5, features=["multifile", "code-load", "jq-import"],
    )
    add_pair(
        "wave13c-jq-multifile-import", "symbol-load-score",
        {
            "entryFile": "entry.jq", "files": mf_jq_imp, "argv": ["-c", "--argjson", "bonus", "1"],
            "codeLoadPlan": [{"path": "lib/validate.jq", "symbol": "check"}, {"path": "lib/score.jq", "symbol": "calc"}],
            "stdin": _json_compact([{"id": 9, "age": 20, "email": "bad", "posts": 2}]) + "\n",
        },
        {
            "entryFile": "entry.jq", "files": mf_jq_imp, "argv": ["-c", "--argjson", "bonus", "1"],
            "codeLoadPlan": [{"path": "lib/validate.jq", "symbol": "check"}, {"path": "lib/score.jq", "symbol": "calc"}],
            "stdin": _json_compact([{"id": 9, "age": 20, "email": "ok@z.co", "posts": 2}]) + "\n",
        },
        tier=5, features=["multifile", "code-load", "jq-import"],
    )

    # -----------------------------------------------------------------------
    # 23. Multi-file `-L` rule-engine normalizer + evaluator
    # -----------------------------------------------------------------------
    mf_jq_rules = {
        "run.jq": """
include "norm";
include "eval";

. as $req
| ($req.facts | normalize_facts) as $f
| {
    facts: $f,
    matched: [$req.rules[] | select(matches($f)) | .name] | sort
  }
""".strip(),
        "lib/norm.jq": """
def normalize_facts:
  with_entries(.key |= ascii_downcase | .value |= (if type == "string" then ascii_downcase else . end));
""".strip(),
        "lib/eval.jq": """
def matches($f):
  .conds | all(
    . as $c
    | ($f[$c.field]) as $v
    | if $c.op == "eq" then $v == $c.val
      elif $c.op == "gte" then ($v != null and $v >= $c.val)
      else false end
  );
""".strip(),
    }
    rules_in = {
        "facts": {"Country": "US", "Score": 75},
        "rules": [
            {"name": "us_high", "conds": [{"field": "country", "op": "eq", "val": "us"}, {"field": "score", "op": "gte", "val": 70}]},
            {"name": "vip", "conds": [{"field": "score", "op": "gte", "val": 90}]},
        ],
    }
    add_pair(
        "wave13c-jq-multifile-ast", "score-75-vs-95",
        {"entryFile": "run.jq", "files": mf_jq_rules, "argv": ["-c"], "stdin": _json_compact(rules_in) + "\n"},
        {"entryFile": "run.jq", "files": mf_jq_rules, "argv": ["-c"], "stdin": _json_compact({**rules_in, "facts": {"Country": "US", "Score": 95}}) + "\n"},
        tier=5, features=["multifile", "code-load", "jq-include"],
    )
    add_pair(
        "wave13c-jq-multifile-ast", "country-us-vs-ca",
        {"entryFile": "run.jq", "files": mf_jq_rules, "argv": ["-c"], "stdin": _json_compact({**rules_in, "facts": {"Country": "CA", "Score": 92}}) + "\n"},
        {"entryFile": "run.jq", "files": mf_jq_rules, "argv": ["-c"], "stdin": _json_compact({**rules_in, "facts": {"Country": "CA", "Score": 60}}) + "\n"},
        tier=5, features=["multifile", "code-load", "jq-include"],
    )

    # -----------------------------------------------------------------------
    # 24. `$ENV` + sandbox JSON file (`--slurpfile` / file arg) config merger
    # -----------------------------------------------------------------------
    src_env_cfg = r"""
($defaults[0] * .)
| .env = ($ENV.DEPLOY_ENV // "dev")
| .replicas = (if .env == "prod" then ([.replicas, 3] | max) else .replicas end)
""".strip()
    def_fs = {"defaults.json": '{"replicas":1,"timeout":30,"tls":true}\n'}
    add_pair(
        "wave13c-jq-env-sandbox", "env-prod-vs-dev-replicas",
        {
            "argv": ["-c", "--slurpfile", "defaults", "defaults.json"],
            "stdin": '{"replicas":2,"timeout":60}\n',
            "initialWorld": {"env": {"DEPLOY_ENV": "prod"}, "fs": def_fs},
            "source": src_env_cfg,
        },
        {
            "argv": ["-c", "--slurpfile", "defaults", "defaults.json"],
            "stdin": '{"replicas":2,"timeout":60}\n',
            "initialWorld": {"env": {"DEPLOY_ENV": "dev"}, "fs": def_fs},
            "source": src_env_cfg,
        },
        tier=4, features=["jq-env", "jq-slurpfile", "sandbox-files"],
    )
    src_file_arg = r"""
{ total_items: length, sum_v: ([.[].v] | add // 0), env: ($ENV.TAG // "none") }
""".strip()
    add_pair(
        "wave13c-jq-env-sandbox", "file-arg-vs-alternate-file",
        {
            "argv": ["-c", "data.json"],
            "stdin": "",
            "initialWorld": {"env": {"TAG": "blue"}, "fs": {"data.json": '[{"v":4},{"v":6},{"v":10}]\n'}},
            "source": src_file_arg,
        },
        {
            "argv": ["-c", "data.json"],
            "stdin": "",
            "initialWorld": {"env": {"TAG": "green"}, "fs": {"data.json": '[{"v":1},{"v":2}]\n'}},
            "source": src_file_arg,
        },
        tier=4, features=["jq-env", "sandbox-files"],
    )

    return specs


def _export_catalog(specs: list[dict[str, Any]], out_path: Path, label: str) -> dict[str, Any]:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    pair_outcomes: dict[str, list[tuple[str, str]]] = {}
    exported_count = 0
    families: set[str] = set()

    with out_path.open("w", encoding="utf-8") as fh:
        for idx, spec in enumerate(specs, 1):
            row = export_multilang_example(spec, trace_format="compact", reasoning_channel="thinking")
            row["split_component"] = f"{spec['family']}::{spec['metadata']['pairId']}"
            row["taskHash"] = _sha256(row["task"])
            fh.write(_json_compact(row) + "\n")
            exported_count += 1
            families.add(row["family"])

            pid = spec["metadata"]["pairId"]
            final_sig = _json_compact({
                "last": row["messages"][-1]["content"][-1] if isinstance(row["messages"][-1]["content"], list) else row["messages"][-1]["content"],
                "world": row["task"].get("expectedFinalWorld"),
            })
            pair_outcomes.setdefault(pid, []).append((row["id"], final_sig))

            if idx % 20 == 0 or idx == len(specs):
                print(f"[{label}] exported {idx}/{len(specs)}", file=sys.stderr, flush=True)

    # Verify 100% counterfactual pair behavioral divergence
    non_divergent: list[str] = []
    for pid, entries in sorted(pair_outcomes.items()):
        if len(entries) != 2:
            raise RuntimeError(f"Pair {pid} has {len(entries)} entries (expected 2)")
        if entries[0][1] == entries[1][1]:
            non_divergent.append(f"{pid} ({entries[0][0]} vs {entries[1][0]})")
    if non_divergent:
        raise RuntimeError(f"Non-divergent counterfactual pairs in {label}: {non_divergent[:10]}")

    return {
        "label": label,
        "output": str(out_path),
        "tasks": exported_count,
        "families": len(families),
        "pairs": len(pair_outcomes),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Build Wave 13C verified Lua 5.4.7 & jq 1.8.1 datasets (sequential).")
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR)
    args = parser.parse_args()

    lua_specs = build_lua_specs()
    jq_specs = build_jq_specs()
    print(f"Prepared specs: lua={len(lua_specs)}, jq={len(jq_specs)}", file=sys.stderr, flush=True)

    lua_stats = _export_catalog(lua_specs, args.out_dir / "lua.jsonl", "lua")
    jq_stats = _export_catalog(jq_specs, args.out_dir / "jq.jsonl", "jq")

    print(json.dumps({"lua": lua_stats, "jq": jq_stats}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
