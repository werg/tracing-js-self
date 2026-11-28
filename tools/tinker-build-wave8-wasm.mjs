#!/usr/bin/env node
/**
 * Wave 8 — WebAssembly (WASM) Verified Pre-Exported Dataset Builder
 *
 * Generates >= 220 verified WASM tasks across >= 35 distinct module families:
 *   1. Numeric, Bitwise, Signed/Unsigned & Trap Semantics (>= 60 tasks)
 *   2. Linear Memory, Data Segments, Structs, Strings & Buffers (>= 70 tasks)
 *   3. Multi-Function, Globals, Tables (call_indirect / vtables) & Real-World
 *      Disassembled LLVM webp_codec.wasm Modules (>= 50 tasks)
 *   4. Effectful Host-Import / WASI-Style Stateful WASM Tasks with Batched
 *      Multi-Tool Calls & Commutative Read Grading (>= 40 tasks)
 *
 * Includes:
 *   - ~50% flat-wat / ~50% compact-ir + bijective round-trip verification &
 *     exact token compression audit (folded S-expr WAT vs flat-wat vs compact-ir)
 *   - >= 70 counterfactual causal pairs across all 4 categories + format pairs
 *   - 2x native V8 WebAssembly.Instance verification on 100% of tasks
 *   - 2x live bridge replay via tools/tinker-execution.mjs (<= 4 workers)
 *   - 5-axis zero-leakage audit vs RealExecBench v1 & eval-manifest-260.json
 */
import {execFileSync, spawn} from 'node:child_process';
import {createHash} from 'node:crypto';
import {copyFileSync, existsSync, mkdirSync, readFileSync, writeFileSync} from 'node:fs';
import {dirname, join, resolve} from 'node:path';
import {createInterface} from 'node:readline';
import {fileURLToPath} from 'node:url';
import {parseArgs} from 'node:util';
import {
  approxTokens,
  compileAndVerifyWasmFormats,
  encodeWasmScalar,
  exportWasmExample,
} from '../src/training/tinker-wasm.js';

const __filename = fileURLToPath(import.meta.url);
const __dirname = dirname(__filename);
const REPO = resolve(__dirname, '..');

const DEFAULT_OUTPUT_DIR = resolve(REPO, 'runs/wave8-wasm');
const DEFAULT_COPY_DIR = '/home/werg/tracing-js-self/runs/wave8-wasm';
const DEFAULT_REALEXEC_BM = '/home/werg/tracing-js-self/runs/realexecbench-v1/benchmark.jsonl';
const DEFAULT_REALEXEC_MAN = '/home/werg/tracing-js-self/runs/realexecbench-v1/manifest.json';
const DEFAULT_EVAL_MAN = '/home/werg/tracing-js-self/runs/messy-v6-stage8/eval-manifest-260.json';
const WEBP_WASM_PATH = '/home/werg/tracing-js-self/node_modules/playwright-core/lib/webp_codec.wasm';

const MAX_INITIAL_PROMPT_TOKENS = 40000;
const MAX_CONTEXT_TOKENS = 64000;
const MAX_TURN_TOKENS = 18000;

const sha256 = v => createHash('sha256').update(typeof v === 'string' ? v : JSON.stringify(v)).digest('hex');

function i32ArrayHex(nums) {
  const buf = Buffer.alloc(nums.length * 4);
  for (let i = 0; i < nums.length; i++) buf.writeInt32LE(nums[i] | 0, i * 4);
  return buf.toString('hex');
}

function u8ArrayHex(bytes) {
  return Buffer.from(bytes.map(b => b & 0xff)).toString('hex');
}

// ==================== Real-World LLVM Disassembled Functions (webp_codec.wasm) ====================

function loadWebpStandaloneFunctions() {
  if (!existsSync(WEBP_WASM_PATH)) return new Map();
  const wat = execFileSync('wasm2wat', [WEBP_WASM_PATH], {maxBuffer: 32 * 1024 * 1024}).toString('utf8');
  const lines = wat.split(/\r?\n/);
  const funcs = new Map();
  for (let i = 0; i < lines.length; i++) {
    const m = lines[i].match(/^  \(func \(;(\d+);\)/);
    if (!m) continue;
    let end = i + 1;
    while (end < lines.length && !/^  \((func|table|memory|global|export|elem|data|type|import)/.test(lines[end]) && lines[end] !== ')') end++;
    funcs.set(Number(m[1]), lines.slice(i, end).join('\n'));
  }
  return funcs;
}

function wrapWebpFunction(funcsMap, funcId, exportName, withMemory = false) {
  const raw = funcsMap.get(funcId);
  if (!raw) return null;
  const patched = raw.replace(/\(func \(;\d+;\) \(type \d+\)/, `(func (export "${exportName}")`);
  return `(module\n${withMemory ? '  (memory (export "memory") 1)\n' : ''}${patched}\n)`;
}

// ==================== Module Definitions Across 44 Families ====================

function buildCatalog() {
  const webpFuncs = loadWebpStandaloneFunctions();
  const specs = [];
  let seq = 0;

  // Helper to push a task spec
  const add = (spec) => {
    specs.push({
      ...spec,
      id: spec.id ?? `wave8-wasm-${spec.family}-${String(++seq).padStart(3, '0')}`,
    });
  };

  // Helper to push a counterfactual pair (automatically links pair_id)
  let pairSeq = 0;
  const addPair = (pairKind, a, b) => {
    const pairId = `wave8-wasm-pair:${pairKind}:${String(++pairSeq).padStart(3, '0')}`;
    add({...a, pair_id: pairId, pair_role: 'base', pair_kind: pairKind});
    add({...b, pair_id: pairId, pair_role: 'counterfactual', pair_kind: pairKind});
  };

  // =========================================================================
  // CATEGORY 1: Numeric, Bitwise, Signed/Unsigned & Trap Semantics (12 families)
  // =========================================================================

  // 1. wasm-i32-wrap-arith
  const watWrapArith = `(module
    (func (export "add_wrap") (param $a i32) (param $b i32) (result i32)
      (i32.add (local.get $a) (local.get $b)))
    (func (export "mul_sub_wrap") (param $a i32) (param $b i32) (param $c i32) (result i32)
      (i32.sub (i32.mul (local.get $a) (local.get $b)) (local.get $c)))
    (func (export "neg_abs") (param $x i32) (result i32)
      (if (result i32) (i32.lt_s (local.get $x) (i32.const 0))
        (then (i32.sub (i32.const 0) (local.get $x)))
        (else (local.get $x)))))`;
  addPair('wrap-vs-nowrap',
    {category: 'numeric_bitwise_trap', family: 'wasm-i32-wrap-arith', wat: watWrapArith, entry: 'add_wrap', args: [2147483640, 5], format: 'flat-wat'},
    {category: 'numeric_bitwise_trap', family: 'wasm-i32-wrap-arith', wat: watWrapArith, entry: 'add_wrap', args: [2147483640, 20], format: 'flat-wat'});
  addPair('wrap-vs-nowrap',
    {category: 'numeric_bitwise_trap', family: 'wasm-i32-wrap-arith', wat: watWrapArith, entry: 'mul_sub_wrap', args: [50000, 50000, 100], format: 'compact-ir'},
    {category: 'numeric_bitwise_trap', family: 'wasm-i32-wrap-arith', wat: watWrapArith, entry: 'mul_sub_wrap', args: [5000, 5000, 100], format: 'compact-ir'});
  addPair('int32min-neg',
    {category: 'numeric_bitwise_trap', family: 'wasm-i32-wrap-arith', wat: watWrapArith, entry: 'neg_abs', args: [-2147483648], format: 'compact-ir'},
    {category: 'numeric_bitwise_trap', family: 'wasm-i32-wrap-arith', wat: watWrapArith, entry: 'neg_abs', args: [-2147483647], format: 'compact-ir'});

  // 2. wasm-shift-signedness
  const watShrS = `(module
    (func (export "shift_mix") (param $x i32) (param $s i32) (result i32)
      (i32.add (i32.shr_s (local.get $x) (local.get $s)) (i32.shl (local.get $x) (local.get $s)))))`;
  const watShrU = `(module
    (func (export "shift_mix") (param $x i32) (param $s i32) (result i32)
      (i32.add (i32.shr_u (local.get $x) (local.get $s)) (i32.shl (local.get $x) (local.get $s)))))`;
  addPair('shr-s-vs-u',
    {category: 'numeric_bitwise_trap', family: 'wasm-shift-signedness', wat: watShrS, entry: 'shift_mix', args: [-64, 2], format: 'flat-wat'},
    {category: 'numeric_bitwise_trap', family: 'wasm-shift-signedness', wat: watShrU, entry: 'shift_mix', args: [-64, 2], format: 'flat-wat'});
  addPair('shr-s-vs-u',
    {category: 'numeric_bitwise_trap', family: 'wasm-shift-signedness', wat: watShrS, entry: 'shift_mix', args: [-2147483648, 35], format: 'compact-ir'},
    {category: 'numeric_bitwise_trap', family: 'wasm-shift-signedness', wat: watShrU, entry: 'shift_mix', args: [-2147483648, 35], format: 'compact-ir'});
  addPair('format-equivalence',
    {category: 'numeric_bitwise_trap', family: 'wasm-shift-signedness', wat: watShrU, entry: 'shift_mix', args: [-1, 28], format: 'flat-wat'},
    {category: 'numeric_bitwise_trap', family: 'wasm-shift-signedness', wat: watShrU, entry: 'shift_mix', args: [-1, 28], format: 'compact-ir'});

  // 3. wasm-div-rem-traps
  const watDivS = `(module
    (func (export "div_rem") (param $a i32) (param $b i32) (result i32)
      (i32.add (i32.mul (i32.div_s (local.get $a) (local.get $b)) (i32.const 100))
               (i32.rem_s (local.get $a) (local.get $b)))))`;
  const watDivU = `(module
    (func (export "div_rem") (param $a i32) (param $b i32) (result i32)
      (i32.add (i32.mul (i32.div_u (local.get $a) (local.get $b)) (i32.const 100))
               (i32.rem_u (local.get $a) (local.get $b)))))`;
  addPair('div-s-vs-u',
    {category: 'numeric_bitwise_trap', family: 'wasm-div-rem-traps', wat: watDivS, entry: 'div_rem', args: [-17, 5], format: 'flat-wat'},
    {category: 'numeric_bitwise_trap', family: 'wasm-div-rem-traps', wat: watDivU, entry: 'div_rem', args: [-17, 5], format: 'flat-wat'});
  addPair('trap-div-zero',
    {category: 'numeric_bitwise_trap', family: 'wasm-div-rem-traps', wat: watDivS, entry: 'div_rem', args: [42, 7], format: 'compact-ir'},
    {category: 'numeric_bitwise_trap', family: 'wasm-div-rem-traps', wat: watDivS, entry: 'div_rem', args: [42, 0], format: 'compact-ir'});
  addPair('trap-int32-overflow',
    {category: 'numeric_bitwise_trap', family: 'wasm-div-rem-traps', wat: watDivS, entry: 'div_rem', args: [-2147483648, -1], format: 'flat-wat'},
    {category: 'numeric_bitwise_trap', family: 'wasm-div-rem-traps', wat: watDivS, entry: 'div_rem', args: [-2147483648, 2], format: 'flat-wat'});
  addPair('trap-div-u-zero',
    {category: 'numeric_bitwise_trap', family: 'wasm-div-rem-traps', wat: watDivU, entry: 'div_rem', args: [-1, 16], format: 'compact-ir'},
    {category: 'numeric_bitwise_trap', family: 'wasm-div-rem-traps', wat: watDivU, entry: 'div_rem', args: [-1, 0], format: 'compact-ir'});

  // 4. wasm-bitops-rotate
  const watBitops = `(module
    (func (export "bit_profile") (param $x i32) (param $r i32) (result i32)
      (local $a i32)
      (local $b i32)
      (local.set $a (i32.add (i32.shl (i32.clz (local.get $x)) (i32.const 16))
                             (i32.shl (i32.ctz (local.get $x)) (i32.const 8))))
      (local.set $b (i32.or (local.get $a) (i32.popcnt (local.get $x))))
      (i32.xor (local.get $b) (i32.rotl (local.get $x) (local.get $r))))
    (func (export "next_pow2") (param $n i32) (result i32)
      (if (result i32) (i32.le_u (local.get $n) (i32.const 1))
        (then (i32.const 1))
        (else (i32.shl (i32.const 1) (i32.sub (i32.const 32) (i32.clz (i32.sub (local.get $n) (i32.const 1)))))))))`;
  add({category: 'numeric_bitwise_trap', family: 'wasm-bitops-rotate', wat: watBitops, entry: 'bit_profile', args: [0x00f00008, 7], format: 'flat-wat'});
  add({category: 'numeric_bitwise_trap', family: 'wasm-bitops-rotate', wat: watBitops, entry: 'bit_profile', args: [0, 13], format: 'compact-ir'});
  addPair('bit-rotate-dir',
    {category: 'numeric_bitwise_trap', family: 'wasm-bitops-rotate', wat: watBitops, entry: 'next_pow2', args: [33], format: 'flat-wat'},
    {category: 'numeric_bitwise_trap', family: 'wasm-bitops-rotate', wat: watBitops, entry: 'next_pow2', args: [32], format: 'flat-wat'});
  addPair('format-equivalence',
    {category: 'numeric_bitwise_trap', family: 'wasm-bitops-rotate', wat: watBitops, entry: 'bit_profile', args: [-256, 3], format: 'flat-wat'},
    {category: 'numeric_bitwise_trap', family: 'wasm-bitops-rotate', wat: watBitops, entry: 'bit_profile', args: [-256, 3], format: 'compact-ir'});

  // 5. wasm-i64-mul-shift (SplitMix64 + signed/unsigned extend)
  const watI64Mix = `(module
    (func (export "splitmix64") (param $x i64) (result i64)
      (local $z i64)
      (local.set $z (i64.add (local.get $x) (i64.const -7046029254386353131)))
      (local.set $z (i64.mul (i64.xor (local.get $z) (i64.shr_u (local.get $z) (i64.const 30))) (i64.const -4658895280553007687)))
      (local.set $z (i64.mul (i64.xor (local.get $z) (i64.shr_u (local.get $z) (i64.const 27))) (i64.const -7723592293110705685)))
      (i64.xor (local.get $z) (i64.shr_u (local.get $z) (i64.const 31))))
    (func (export "extend_diff") (param $x i32) (result i64)
      (i64.sub (i64.extend_i32_u (local.get $x)) (i64.extend_i32_s (local.get $x)))))`;
  add({category: 'numeric_bitwise_trap', family: 'wasm-i64-mul-shift', wat: watI64Mix, entry: 'splitmix64', args: [encodeWasmScalar(1n)], format: 'compact-ir'});
  add({category: 'numeric_bitwise_trap', family: 'wasm-i64-mul-shift', wat: watI64Mix, entry: 'splitmix64', args: [encodeWasmScalar(-1n)], format: 'flat-wat'});
  addPair('extend-s-vs-u',
    {category: 'numeric_bitwise_trap', family: 'wasm-i64-mul-shift', wat: watI64Mix, entry: 'extend_diff', args: [-5], format: 'flat-wat'},
    {category: 'numeric_bitwise_trap', family: 'wasm-i64-mul-shift', wat: watI64Mix, entry: 'extend_diff', args: [5], format: 'flat-wat'});
  addPair('format-equivalence',
    {category: 'numeric_bitwise_trap', family: 'wasm-i64-mul-shift', wat: watI64Mix, entry: 'splitmix64', args: [encodeWasmScalar(42n)], format: 'flat-wat'},
    {category: 'numeric_bitwise_trap', family: 'wasm-i64-mul-shift', wat: watI64Mix, entry: 'splitmix64', args: [encodeWasmScalar(42n)], format: 'compact-ir'});

  // 6. wasm-i64-div-traps
  const watI64Div = `(module
    (func (export "i64_div_s") (param $a i64) (param $b i64) (result i64)
      (i64.add (i64.div_s (local.get $a) (local.get $b)) (i64.rem_s (local.get $a) (local.get $b))))
    (func (export "i64_div_u") (param $a i64) (param $b i64) (result i64)
      (i64.add (i64.div_u (local.get $a) (local.get $b)) (i64.popcnt (local.get $a)))))`;
  addPair('i64-trap-div0',
    {category: 'numeric_bitwise_trap', family: 'wasm-i64-div-traps', wat: watI64Div, entry: 'i64_div_s', args: [encodeWasmScalar(-1000000000000n), encodeWasmScalar(7n)], format: 'compact-ir'},
    {category: 'numeric_bitwise_trap', family: 'wasm-i64-div-traps', wat: watI64Div, entry: 'i64_div_s', args: [encodeWasmScalar(-1000000000000n), encodeWasmScalar(0n)], format: 'compact-ir'});
  addPair('i64-trap-overflow',
    {category: 'numeric_bitwise_trap', family: 'wasm-i64-div-traps', wat: watI64Div, entry: 'i64_div_s', args: [encodeWasmScalar(-9223372036854775808n), encodeWasmScalar(-1n)], format: 'flat-wat'},
    {category: 'numeric_bitwise_trap', family: 'wasm-i64-div-traps', wat: watI64Div, entry: 'i64_div_s', args: [encodeWasmScalar(-9223372036854775808n), encodeWasmScalar(2n)], format: 'flat-wat'});
  add({category: 'numeric_bitwise_trap', family: 'wasm-i64-div-traps', wat: watI64Div, entry: 'i64_div_u', args: [encodeWasmScalar(-1n), encodeWasmScalar(16n)], format: 'compact-ir'});
  add({category: 'numeric_bitwise_trap', family: 'wasm-i64-div-traps', wat: watI64Div, entry: 'i64_div_u', args: [encodeWasmScalar(123456789012345n), encodeWasmScalar(997n)], format: 'flat-wat'});

  // 7. wasm-f64-ieee754
  const watF64 = `(module
    (func (export "round_tie_even") (param $x f64) (param $y f64) (result f64)
      (f64.add (f64.nearest (local.get $x)) (f64.copysign (f64.abs (local.get $y)) (local.get $x))))
    (func (export "trunc_trap") (param $x f64) (result i32)
      (i32.trunc_f64_s (local.get $x)))
    (func (export "trunc_sat") (param $x f64) (result i32)
      (i32.trunc_sat_f64_s (local.get $x)))
    (func (export "min_neg_zero") (param $a f64) (param $b f64) (result f64)
      (f64.min (local.get $a) (local.get $b))))`;
  addPair('f64-tie-even',
    {category: 'numeric_bitwise_trap', family: 'wasm-f64-ieee754', wat: watF64, entry: 'round_tie_even', args: [2.5, 0.25], format: 'flat-wat'},
    {category: 'numeric_bitwise_trap', family: 'wasm-f64-ieee754', wat: watF64, entry: 'round_tie_even', args: [3.5, 0.25], format: 'flat-wat'});
  addPair('trunc-trap-vs-sat',
    {category: 'numeric_bitwise_trap', family: 'wasm-f64-ieee754', wat: watF64, entry: 'trunc_trap', args: [1e15], format: 'compact-ir'},
    {category: 'numeric_bitwise_trap', family: 'wasm-f64-ieee754', wat: watF64, entry: 'trunc_sat', args: [1e15], format: 'compact-ir'});
  addPair('trunc-nan-vs-sat',
    {category: 'numeric_bitwise_trap', family: 'wasm-f64-ieee754', wat: watF64, entry: 'trunc_trap', args: [encodeWasmScalar(NaN)], format: 'flat-wat'},
    {category: 'numeric_bitwise_trap', family: 'wasm-f64-ieee754', wat: watF64, entry: 'trunc_sat', args: [encodeWasmScalar(NaN)], format: 'flat-wat'});
  add({category: 'numeric_bitwise_trap', family: 'wasm-f64-ieee754', wat: watF64, entry: 'min_neg_zero', args: [0, encodeWasmScalar(-0)], format: 'compact-ir'});

  // 8. wasm-f32-precision-reinterpret
  const watF32 = `(module
    (func (export "f32_bits") (param $x f32) (result i32)
      (i32.reinterpret_f32 (local.get $x)))
    (func (export "f32_exp") (param $x f32) (result i32)
      (i32.sub (i32.and (i32.shr_u (i32.reinterpret_f32 (local.get $x)) (i32.const 23)) (i32.const 255)) (i32.const 127)))
    (func (export "f32_sum_loss") (param $a f32) (param $b f32) (result f32)
      (f32.sub (f32.add (local.get $a) (local.get $b)) (local.get $a))))`;
  add({category: 'numeric_bitwise_trap', family: 'wasm-f32-precision-reinterpret', wat: watF32, entry: 'f32_bits', args: [-1.5], format: 'flat-wat'});
  add({category: 'numeric_bitwise_trap', family: 'wasm-f32-precision-reinterpret', wat: watF32, entry: 'f32_exp', args: [10.25], format: 'compact-ir'});
  addPair('f32-precision-loss',
    {category: 'numeric_bitwise_trap', family: 'wasm-f32-precision-reinterpret', wat: watF32, entry: 'f32_sum_loss', args: [16777216, 1], format: 'compact-ir'},
    {category: 'numeric_bitwise_trap', family: 'wasm-f32-precision-reinterpret', wat: watF32, entry: 'f32_sum_loss', args: [16777216, 2], format: 'compact-ir'});
  add({category: 'numeric_bitwise_trap', family: 'wasm-f32-precision-reinterpret', wat: watF32, entry: 'f32_bits', args: [encodeWasmScalar(-0)], format: 'flat-wat'});

  // 9. wasm-sign-ext-pack (zigzag + sign-extension)
  const watSignExt = `(module
    (func (export "zigzag_enc") (param $n i32) (result i32)
      (i32.xor (i32.shl (local.get $n) (i32.const 1)) (i32.shr_s (local.get $n) (i32.const 31))))
    (func (export "zigzag_dec") (param $z i32) (result i32)
      (i32.xor (i32.shr_u (local.get $z) (i32.const 1)) (i32.sub (i32.const 0) (i32.and (local.get $z) (i32.const 1)))))
    (func (export "sext_pack") (param $x i32) (result i32)
      (i32.add (i32.extend8_s (local.get $x)) (i32.extend16_s (i32.shr_u (local.get $x) (i32.const 8))))))`;
  addPair('zigzag-sign',
    {category: 'numeric_bitwise_trap', family: 'wasm-sign-ext-pack', wat: watSignExt, entry: 'zigzag_enc', args: [-75], format: 'flat-wat'},
    {category: 'numeric_bitwise_trap', family: 'wasm-sign-ext-pack', wat: watSignExt, entry: 'zigzag_enc', args: [75], format: 'flat-wat'});
  add({category: 'numeric_bitwise_trap', family: 'wasm-sign-ext-pack', wat: watSignExt, entry: 'zigzag_dec', args: [149], format: 'compact-ir'});
  addPair('sign-ext-boundary',
    {category: 'numeric_bitwise_trap', family: 'wasm-sign-ext-pack', wat: watSignExt, entry: 'sext_pack', args: [0x0080ff], format: 'compact-ir'},
    {category: 'numeric_bitwise_trap', family: 'wasm-sign-ext-pack', wat: watSignExt, entry: 'sext_pack', args: [0x007f7f], format: 'compact-ir'});

  // 10. wasm-gcd-modexp
  const watGcdModexp = `(module
    (func (export "gcd") (param $a i32) (param $b i32) (result i32)
      (local $t i32)
      (block $done
        (loop $lp
          (br_if $done (i32.eqz (local.get $b)))
          (local.set $t (i32.rem_u (local.get $a) (local.get $b)))
          (local.set $a (local.get $b))
          (local.set $b (local.get $t))
          (br $lp)))
      (local.get $a))
    (func (export "modexp") (param $base i32) (param $exp i32) (param $mod i32) (result i32)
      (local $res i64)
      (local $b i64)
      (local $m i64)
      (local.set $res (i64.const 1))
      (local.set $m (i64.extend_i32_u (local.get $mod)))
      (local.set $b (i64.rem_u (i64.extend_i32_u (local.get $base)) (local.get $m)))
      (block $done
        (loop $lp
          (br_if $done (i32.eqz (local.get $exp)))
          (if (i32.and (local.get $exp) (i32.const 1))
            (then (local.set $res (i64.rem_u (i64.mul (local.get $res) (local.get $b)) (local.get $m)))))
          (local.set $b (i64.rem_u (i64.mul (local.get $b) (local.get $b)) (local.get $m)))
          (local.set $exp (i32.shr_u (local.get $exp) (i32.const 1)))
          (br $lp)))
      (i32.wrap_i64 (local.get $res))))`;
  add({category: 'numeric_bitwise_trap', family: 'wasm-gcd-modexp', wat: watGcdModexp, entry: 'gcd', args: [1071, 462], format: 'flat-wat'});
  add({category: 'numeric_bitwise_trap', family: 'wasm-gcd-modexp', wat: watGcdModexp, entry: 'modexp', args: [7, 13, 1000003], format: 'compact-ir'});
  addPair('modexp-trap-mod0',
    {category: 'numeric_bitwise_trap', family: 'wasm-gcd-modexp', wat: watGcdModexp, entry: 'modexp', args: [5, 11, 97], format: 'flat-wat'},
    {category: 'numeric_bitwise_trap', family: 'wasm-gcd-modexp', wat: watGcdModexp, entry: 'modexp', args: [5, 11, 0], format: 'flat-wat'});
  addPair('format-equivalence',
    {category: 'numeric_bitwise_trap', family: 'wasm-gcd-modexp', wat: watGcdModexp, entry: 'gcd', args: [252, 105], format: 'flat-wat'},
    {category: 'numeric_bitwise_trap', family: 'wasm-gcd-modexp', wat: watGcdModexp, entry: 'gcd', args: [252, 105], format: 'compact-ir'});

  // 11. wasm-select-branchless
  const watSelect = `(module
    (func (export "clamp") (param $x i32) (param $lo i32) (param $hi i32) (result i32)
      (local $t i32)
      (local.set $t (select (local.get $lo) (local.get $x) (i32.lt_s (local.get $x) (local.get $lo))))
      (select (local.get $hi) (local.get $t) (i32.gt_s (local.get $t) (local.get $hi))))
    (func (export "sat_add_u8") (param $a i32) (param $b i32) (result i32)
      (local $s i32)
      (local.set $s (i32.add (i32.and (local.get $a) (i32.const 255)) (i32.and (local.get $b) (i32.const 255))))
      (select (i32.const 255) (local.get $s) (i32.gt_u (local.get $s) (i32.const 255)))))`;
  addPair('clamp-bounds',
    {category: 'numeric_bitwise_trap', family: 'wasm-select-branchless', wat: watSelect, entry: 'clamp', args: [-25, -10, 50], format: 'compact-ir'},
    {category: 'numeric_bitwise_trap', family: 'wasm-select-branchless', wat: watSelect, entry: 'clamp', args: [99, -10, 50], format: 'compact-ir'});
  addPair('sat-add-u8',
    {category: 'numeric_bitwise_trap', family: 'wasm-select-branchless', wat: watSelect, entry: 'sat_add_u8', args: [200, 80], format: 'flat-wat'},
    {category: 'numeric_bitwise_trap', family: 'wasm-select-branchless', wat: watSelect, entry: 'sat_add_u8', args: [200, 40], format: 'flat-wat'});

  // 12. wasm-unreachable-guard
  const watGuard = `(module
    (func (export "checked_index") (param $idx i32) (param $len i32) (result i32)
      (if (i32.ge_u (local.get $idx) (local.get $len))
        (then unreachable))
      (i32.add (i32.mul (local.get $idx) (i32.const 4)) (i32.const 16)))
    (func (export "checked_range") (param $x i32) (result i32)
      (if (i32.or (i32.lt_s (local.get $x) (i32.const -100)) (i32.gt_s (local.get $x) (i32.const 100)))
        (then unreachable))
      (i32.mul (local.get $x) (local.get $x))))`;
  addPair('trap-unreachable-neg-u32',
    {category: 'numeric_bitwise_trap', family: 'wasm-unreachable-guard', wat: watGuard, entry: 'checked_index', args: [3, 8], format: 'flat-wat'},
    {category: 'numeric_bitwise_trap', family: 'wasm-unreachable-guard', wat: watGuard, entry: 'checked_index', args: [-1, 8], format: 'flat-wat'});
  addPair('trap-unreachable-range',
    {category: 'numeric_bitwise_trap', family: 'wasm-unreachable-guard', wat: watGuard, entry: 'checked_range', args: [100], format: 'compact-ir'},
    {category: 'numeric_bitwise_trap', family: 'wasm-unreachable-guard', wat: watGuard, entry: 'checked_range', args: [101], format: 'compact-ir'});

  // Extra numeric tasks for >= 60 numeric coverage (we already have ~62, let's add Morton interleave + popcnt parity)
  const watMorton = `(module
    (func $part1by1 (param $n i32) (result i32)
      (local.set $n (i32.and (local.get $n) (i32.const 0x0000ffff)))
      (local.set $n (i32.and (i32.or (local.get $n) (i32.shl (local.get $n) (i32.const 8))) (i32.const 0x00ff00ff)))
      (local.set $n (i32.and (i32.or (local.get $n) (i32.shl (local.get $n) (i32.const 4))) (i32.const 0x0f0f0f0f)))
      (local.set $n (i32.and (i32.or (local.get $n) (i32.shl (local.get $n) (i32.const 2))) (i32.const 0x33333333)))
      (i32.and (i32.or (local.get $n) (i32.shl (local.get $n) (i32.const 1))) (i32.const 0x55555555)))
    (func (export "morton2d") (param $x i32) (param $y i32) (result i32)
      (i32.or (call $part1by1 (local.get $x)) (i32.shl (call $part1by1 (local.get $y)) (i32.const 1)))))`;
  addPair('morton-xy-swap',
    {category: 'numeric_bitwise_trap', family: 'wasm-morton-zorder', wat: watMorton, entry: 'morton2d', args: [5, 10], format: 'flat-wat'},
    {category: 'numeric_bitwise_trap', family: 'wasm-morton-zorder', wat: watMorton, entry: 'morton2d', args: [10, 5], format: 'flat-wat'});
  addPair('format-equivalence',
    {category: 'numeric_bitwise_trap', family: 'wasm-morton-zorder', wat: watMorton, entry: 'morton2d', args: [13, 6], format: 'flat-wat'},
    {category: 'numeric_bitwise_trap', family: 'wasm-morton-zorder', wat: watMorton, entry: 'morton2d', args: [13, 6], format: 'compact-ir'});

  // =========================================================================
  // CATEGORY 2: Linear Memory, Data Segments, Structs, Strings & Buffers (14 families)
  // =========================================================================

  // 13. wasm-mem-crc32
  const watCrc32 = `(module
    (memory (export "memory") 1)
    (func (export "crc32") (param $ptr i32) (param $len i32) (param $out i32) (result i32)
      (local $crc i32)
      (local $i i32)
      (local $j i32)
      (local $mask i32)
      (local.set $crc (i32.const -1))
      (block $outer_done
        (loop $outer
          (br_if $outer_done (i32.ge_u (local.get $i) (local.get $len)))
          (local.set $crc (i32.xor (local.get $crc) (i32.load8_u (i32.add (local.get $ptr) (local.get $i)))))
          (local.set $j (i32.const 0))
          (block $inner_done
            (loop $inner
              (br_if $inner_done (i32.ge_u (local.get $j) (i32.const 8)))
              (local.set $mask (i32.sub (i32.const 0) (i32.and (local.get $crc) (i32.const 1))))
              (local.set $crc (i32.xor (i32.shr_u (local.get $crc) (i32.const 1)) (i32.and (i32.const 0xedb88320) (local.get $mask))))
              (local.set $j (i32.add (local.get $j) (i32.const 1)))
              (br $inner)))
          (local.set $i (i32.add (local.get $i) (i32.const 1)))
          (br $outer)))
      (local.set $crc (i32.xor (local.get $crc) (i32.const -1)))
      (i32.store (local.get $out) (local.get $crc))
      (local.get $crc)))`;
  addPair('mem-crc-byte-flip',
    {category: 'linear_memory_buffers', family: 'wasm-mem-crc32', wat: watCrc32, entry: 'crc32', args: [256, 4, 512], initialMemory: [{offset: 256, utf8: 'WASM'}], format: 'flat-wat'},
    {category: 'linear_memory_buffers', family: 'wasm-mem-crc32', wat: watCrc32, entry: 'crc32', args: [256, 4, 512], initialMemory: [{offset: 256, utf8: 'WASm'}], format: 'flat-wat'});
  addPair('format-equivalence',
    {category: 'linear_memory_buffers', family: 'wasm-mem-crc32', wat: watCrc32, entry: 'crc32', args: [256, 5, 512], initialMemory: [{offset: 256, utf8: '12345'}], format: 'flat-wat'},
    {category: 'linear_memory_buffers', family: 'wasm-mem-crc32', wat: watCrc32, entry: 'crc32', args: [256, 5, 512], initialMemory: [{offset: 256, utf8: '12345'}], format: 'compact-ir'});
  add({category: 'linear_memory_buffers', family: 'wasm-mem-crc32', wat: watCrc32, entry: 'crc32', args: [256, 0, 512], initialMemory: [], format: 'compact-ir'});

  // 14. wasm-mem-fnv1a-adler32
  const watHashes = `(module
    (memory (export "memory") 1)
    (func (export "fnv1a") (param $ptr i32) (param $len i32) (result i32)
      (local $h i32)
      (local $i i32)
      (local.set $h (i32.const -2128831035))
      (block $done
        (loop $lp
          (br_if $done (i32.ge_u (local.get $i) (local.get $len)))
          (local.set $h (i32.mul (i32.xor (local.get $h) (i32.load8_u (i32.add (local.get $ptr) (local.get $i)))) (i32.const 16777619)))
          (local.set $i (i32.add (local.get $i) (i32.const 1)))
          (br $lp)))
      (local.get $h))
    (func (export "adler32") (param $ptr i32) (param $len i32) (result i32)
      (local $a i32)
      (local $b i32)
      (local $i i32)
      (local.set $a (i32.const 1))
      (block $done
        (loop $lp
          (br_if $done (i32.ge_u (local.get $i) (local.get $len)))
          (local.set $a (i32.rem_u (i32.add (local.get $a) (i32.load8_u (i32.add (local.get $ptr) (local.get $i)))) (i32.const 65521)))
          (local.set $b (i32.rem_u (i32.add (local.get $b) (local.get $a)) (i32.const 65521)))
          (local.set $i (i32.add (local.get $i) (i32.const 1)))
          (br $lp)))
      (i32.or (i32.shl (local.get $b) (i32.const 16)) (local.get $a))))`;
  addPair('hash-input-perturbation',
    {category: 'linear_memory_buffers', family: 'wasm-mem-fnv1a-adler32', wat: watHashes, entry: 'fnv1a', args: [128, 6], initialMemory: [{offset: 128, utf8: 'foobar'}], format: 'compact-ir'},
    {category: 'linear_memory_buffers', family: 'wasm-mem-fnv1a-adler32', wat: watHashes, entry: 'fnv1a', args: [128, 6], initialMemory: [{offset: 128, utf8: 'foobaz'}], format: 'compact-ir'});
  addPair('adler-order-sensitivity',
    {category: 'linear_memory_buffers', family: 'wasm-mem-fnv1a-adler32', wat: watHashes, entry: 'adler32', args: [128, 4], initialMemory: [{offset: 128, utf8: 'abcd'}], format: 'flat-wat'},
    {category: 'linear_memory_buffers', family: 'wasm-mem-fnv1a-adler32', wat: watHashes, entry: 'adler32', args: [128, 4], initialMemory: [{offset: 128, utf8: 'abdc'}], format: 'flat-wat'});
  add({category: 'linear_memory_buffers', family: 'wasm-mem-fnv1a-adler32', wat: watHashes, entry: 'adler32', args: [128, 9], initialMemory: [{offset: 128, utf8: 'Wikipedia'}], format: 'compact-ir'});

  // 15. wasm-mem-xxhash32-mix
  const watXxh = `(module
    (memory (export "memory") 1)
    (func (export "xxh32_lite") (param $ptr i32) (param $words i32) (param $seed i32) (result i32)
      (local $h i32)
      (local $i i32)
      (local.set $h (i32.add (local.get $seed) (i32.const 374761393)))
      (block $done
        (loop $lp
          (br_if $done (i32.ge_u (local.get $i) (local.get $words)))
          (local.set $h (i32.add (local.get $h) (i32.mul (i32.load (i32.add (local.get $ptr) (i32.shl (local.get $i) (i32.const 2)))) (i32.const -1028477379))))
          (local.set $h (i32.mul (i32.rotl (local.get $h) (i32.const 17)) (i32.const 668265263)))
          (local.set $i (i32.add (local.get $i) (i32.const 1)))
          (br $lp)))
      (local.set $h (i32.mul (i32.xor (local.get $h) (i32.shr_u (local.get $h) (i32.const 15))) (i32.const -2048144777)))
      (local.set $h (i32.mul (i32.xor (local.get $h) (i32.shr_u (local.get $h) (i32.const 13))) (i32.const -1028477379)))
      (i32.xor (local.get $h) (i32.shr_u (local.get $h) (i32.const 16)))))`;
  addPair('xxh-seed-diff',
    {category: 'linear_memory_buffers', family: 'wasm-mem-xxhash32-mix', wat: watXxh, entry: 'xxh32_lite', args: [256, 3, 0], initialMemory: [{offset: 256, hex: i32ArrayHex([11, 22, 33])}], format: 'flat-wat'},
    {category: 'linear_memory_buffers', family: 'wasm-mem-xxhash32-mix', wat: watXxh, entry: 'xxh32_lite', args: [256, 3, 42], initialMemory: [{offset: 256, hex: i32ArrayHex([11, 22, 33])}], format: 'flat-wat'});
  add({category: 'linear_memory_buffers', family: 'wasm-mem-xxhash32-mix', wat: watXxh, entry: 'xxh32_lite', args: [256, 4, 7], initialMemory: [{offset: 256, hex: i32ArrayHex([-1, 0, 1, 255])}], format: 'compact-ir'});
  add({category: 'linear_memory_buffers', family: 'wasm-mem-xxhash32-mix', wat: watXxh, entry: 'xxh32_lite', args: [256, 2, 1337], initialMemory: [{offset: 256, hex: i32ArrayHex([0x1234, 0x5678])}], format: 'compact-ir'});

  // 16. wasm-mem-utf8-ascii
  const watUtf8 = `(module
    (memory (export "memory") 1)
    (func (export "utf8_codepoints") (param $ptr i32) (param $len i32) (result i32)
      (local $i i32)
      (local $cnt i32)
      (block $done
        (loop $lp
          (br_if $done (i32.ge_u (local.get $i) (local.get $len)))
          ;; Count non-continuation bytes: (b & 0xc0) != 0x80
          (if (i32.ne (i32.and (i32.load8_u (i32.add (local.get $ptr) (local.get $i))) (i32.const 192)) (i32.const 128))
            (then (local.set $cnt (i32.add (local.get $cnt) (i32.const 1)))))
          (local.set $i (i32.add (local.get $i) (i32.const 1)))
          (br $lp)))
      (local.get $cnt))
    (func (export "ascii_toggle_case") (param $ptr i32) (param $len i32) (result i32)
      (local $i i32)
      (local $b i32)
      (local $changed i32)
      (block $done
        (loop $lp
          (br_if $done (i32.ge_u (local.get $i) (local.get $len)))
          (local.set $b (i32.load8_u (i32.add (local.get $ptr) (local.get $i))))
          (if (i32.and (i32.ge_u (local.get $b) (i32.const 65)) (i32.le_u (local.get $b) (i32.const 90)))
            (then
              (i32.store8 (i32.add (local.get $ptr) (local.get $i)) (i32.add (local.get $b) (i32.const 32)))
              (local.set $changed (i32.add (local.get $changed) (i32.const 1))))
            (else
              (if (i32.and (i32.ge_u (local.get $b) (i32.const 97)) (i32.le_u (local.get $b) (i32.const 122)))
                (then
                  (i32.store8 (i32.add (local.get $ptr) (local.get $i)) (i32.sub (local.get $b) (i32.const 32)))
                  (local.set $changed (i32.add (local.get $changed) (i32.const 1)))))))
          (local.set $i (i32.add (local.get $i) (i32.const 1)))
          (br $lp)))
      (local.get $changed)))`;
  addPair('utf8-multibyte',
    {category: 'linear_memory_buffers', family: 'wasm-mem-utf8-ascii', wat: watUtf8, entry: 'utf8_codepoints', args: [256, 7], initialMemory: [{offset: 256, utf8: 'café!'}], format: 'flat-wat'},
    {category: 'linear_memory_buffers', family: 'wasm-mem-utf8-ascii', wat: watUtf8, entry: 'utf8_codepoints', args: [256, 5], initialMemory: [{offset: 256, utf8: 'cafe!'}], format: 'flat-wat'});
  addPair('ascii-case-mutate',
    {category: 'linear_memory_buffers', family: 'wasm-mem-utf8-ascii', wat: watUtf8, entry: 'ascii_toggle_case', args: [256, 8], initialMemory: [{offset: 256, utf8: 'AbC-12xZ'}], format: 'compact-ir'},
    {category: 'linear_memory_buffers', family: 'wasm-mem-utf8-ascii', wat: watUtf8, entry: 'ascii_toggle_case', args: [256, 8], initialMemory: [{offset: 256, utf8: '12345678'}], format: 'compact-ir'});
  add({category: 'linear_memory_buffers', family: 'wasm-mem-utf8-ascii', wat: watUtf8, entry: 'utf8_codepoints', args: [256, 10], initialMemory: [{offset: 256, hex: '6869e282acf09f9880'}], format: 'compact-ir'});

  // 17. wasm-mem-leb128-codec
  const watLeb128 = `(module
    (memory (export "memory") 1)
    (func (export "encode_uleb128") (param $val i32) (param $out i32) (result i32)
      (local $n i32)
      (local $byte i32)
      (block $done
        (loop $lp
          (local.set $byte (i32.and (local.get $val) (i32.const 127)))
          (local.set $val (i32.shr_u (local.get $val) (i32.const 7)))
          (if (i32.ne (local.get $val) (i32.const 0))
            (then (local.set $byte (i32.or (local.get $byte) (i32.const 128)))))
          (i32.store8 (i32.add (local.get $out) (local.get $n)) (local.get $byte))
          (local.set $n (i32.add (local.get $n) (i32.const 1)))
          (br_if $lp (i32.ne (local.get $val) (i32.const 0)))))
      (local.get $n))
    (func (export "decode_uleb128") (param $ptr i32) (result i32)
      (local $res i32)
      (local $shift i32)
      (local $b i32)
      (block $done
        (loop $lp
          (local.set $b (i32.load8_u (local.get $ptr)))
          (local.set $ptr (i32.add (local.get $ptr) (i32.const 1)))
          (local.set $res (i32.or (local.get $res) (i32.shl (i32.and (local.get $b) (i32.const 127)) (local.get $shift))))
          (br_if $done (i32.eqz (i32.and (local.get $b) (i32.const 128))))
          (local.set $shift (i32.add (local.get $shift) (i32.const 7)))
          (br $lp)))
      (local.get $res)))`;
  addPair('leb128-boundary',
    {category: 'linear_memory_buffers', family: 'wasm-mem-leb128-codec', wat: watLeb128, entry: 'encode_uleb128', args: [127, 256], format: 'flat-wat'},
    {category: 'linear_memory_buffers', family: 'wasm-mem-leb128-codec', wat: watLeb128, entry: 'encode_uleb128', args: [128, 256], format: 'flat-wat'});
  add({category: 'linear_memory_buffers', family: 'wasm-mem-leb128-codec', wat: watLeb128, entry: 'encode_uleb128', args: [624485, 256], format: 'compact-ir'});
  addPair('leb128-decode',
    {category: 'linear_memory_buffers', family: 'wasm-mem-leb128-codec', wat: watLeb128, entry: 'decode_uleb128', args: [256], initialMemory: [{offset: 256, hex: 'e58e26'}], format: 'compact-ir'},
    {category: 'linear_memory_buffers', family: 'wasm-mem-leb128-codec', wat: watLeb128, entry: 'decode_uleb128', args: [256], initialMemory: [{offset: 256, hex: '808001'}], format: 'compact-ir'});

  // 18. wasm-mem-rle-codec
  const watRle = `(module
    (memory (export "memory") 1)
    (func (export "rle_encode") (param $in i32) (param $len i32) (param $out i32) (result i32)
      (local $i i32)
      (local $o i32)
      (local $ch i32)
      (local $run i32)
      (block $done
        (loop $lp
          (br_if $done (i32.ge_u (local.get $i) (local.get $len)))
          (local.set $ch (i32.load8_u (i32.add (local.get $in) (local.get $i))))
          (local.set $run (i32.const 1))
          (local.set $i (i32.add (local.get $i) (i32.const 1)))
          (block $run_done
            (loop $run_lp
              (br_if $run_done (i32.ge_u (local.get $i) (local.get $len)))
              (br_if $run_done (i32.ne (i32.load8_u (i32.add (local.get $in) (local.get $i))) (local.get $ch)))
              (local.set $run (i32.add (local.get $run) (i32.const 1)))
              (local.set $i (i32.add (local.get $i) (i32.const 1)))
              (br $run_lp)))
          (i32.store8 (i32.add (local.get $out) (local.get $o)) (local.get $run))
          (i32.store8 (i32.add (local.get $out) (i32.add (local.get $o) (i32.const 1))) (local.get $ch))
          (local.set $o (i32.add (local.get $o) (i32.const 2)))
          (br $lp)))
      (local.get $o))
    (func (export "rle_decode") (param $in i32) (param $pairs i32) (param $out i32) (result i32)
      (local $p i32)
      (local $o i32)
      (local $cnt i32)
      (local $ch i32)
      (block $done
        (loop $lp
          (br_if $done (i32.ge_u (local.get $p) (local.get $pairs)))
          (local.set $cnt (i32.load8_u (i32.add (local.get $in) (i32.shl (local.get $p) (i32.const 1)))))
          (local.set $ch (i32.load8_u (i32.add (local.get $in) (i32.add (i32.shl (local.get $p) (i32.const 1)) (i32.const 1)))))
          (memory.fill (i32.add (local.get $out) (local.get $o)) (local.get $ch) (local.get $cnt))
          (local.set $o (i32.add (local.get $o) (local.get $cnt)))
          (local.set $p (i32.add (local.get $p) (i32.const 1)))
          (br $lp)))
      (local.get $o)))`;
  addPair('rle-compress-ratio',
    {category: 'linear_memory_buffers', family: 'wasm-mem-rle-codec', wat: watRle, entry: 'rle_encode', args: [256, 9, 512], initialMemory: [{offset: 256, utf8: 'AAAABBBCC'}], format: 'flat-wat'},
    {category: 'linear_memory_buffers', family: 'wasm-mem-rle-codec', wat: watRle, entry: 'rle_encode', args: [256, 9, 512], initialMemory: [{offset: 256, utf8: 'ABABABABA'}], format: 'flat-wat'});
  add({category: 'linear_memory_buffers', family: 'wasm-mem-rle-codec', wat: watRle, entry: 'rle_decode', args: [256, 3, 512], initialMemory: [{offset: 256, hex: '034102420443'}], format: 'compact-ir'});
  addPair('format-equivalence',
    {category: 'linear_memory_buffers', family: 'wasm-mem-rle-codec', wat: watRle, entry: 'rle_encode', args: [256, 6, 512], initialMemory: [{offset: 256, utf8: 'XXYYZZ'}], format: 'flat-wat'},
    {category: 'linear_memory_buffers', family: 'wasm-mem-rle-codec', wat: watRle, entry: 'rle_encode', args: [256, 6, 512], initialMemory: [{offset: 256, utf8: 'XXYYZZ'}], format: 'compact-ir'});

  // 19. wasm-mem-base64-codec
  const watB64 = `(module
    (memory (export "memory") 1)
    (data (i32.const 0) "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/")
    (func (export "b64_encode") (param $in i32) (param $len i32) (param $out i32) (result i32)
      (local $i i32)
      (local $o i32)
      (local $b0 i32)
      (local $b1 i32)
      (local $b2 i32)
      (local $rem i32)
      (block $done
        (loop $lp
          (br_if $done (i32.ge_u (local.get $i) (local.get $len)))
          (local.set $rem (i32.sub (local.get $len) (local.get $i)))
          (local.set $b0 (i32.load8_u (i32.add (local.get $in) (local.get $i))))
          (local.set $b1 (if (result i32) (i32.gt_u (local.get $rem) (i32.const 1))
            (then (i32.load8_u (i32.add (local.get $in) (i32.add (local.get $i) (i32.const 1)))))
            (else (i32.const 0))))
          (local.set $b2 (if (result i32) (i32.gt_u (local.get $rem) (i32.const 2))
            (then (i32.load8_u (i32.add (local.get $in) (i32.add (local.get $i) (i32.const 2)))))
            (else (i32.const 0))))
          (i32.store8 (i32.add (local.get $out) (local.get $o)) (i32.load8_u (i32.shr_u (local.get $b0) (i32.const 2))))
          (i32.store8 (i32.add (local.get $out) (i32.add (local.get $o) (i32.const 1)))
            (i32.load8_u (i32.or (i32.shl (i32.and (local.get $b0) (i32.const 3)) (i32.const 4)) (i32.shr_u (local.get $b1) (i32.const 4)))))
          (i32.store8 (i32.add (local.get $out) (i32.add (local.get $o) (i32.const 2)))
            (if (result i32) (i32.gt_u (local.get $rem) (i32.const 1))
              (then (i32.load8_u (i32.or (i32.shl (i32.and (local.get $b1) (i32.const 15)) (i32.const 2)) (i32.shr_u (local.get $b2) (i32.const 6)))))
              (else (i32.const 61))))
          (i32.store8 (i32.add (local.get $out) (i32.add (local.get $o) (i32.const 3)))
            (if (result i32) (i32.gt_u (local.get $rem) (i32.const 2))
              (then (i32.load8_u (i32.and (local.get $b2) (i32.const 63))))
              (else (i32.const 61))))
          (local.set $i (i32.add (local.get $i) (i32.const 3)))
          (local.set $o (i32.add (local.get $o) (i32.const 4)))
          (br $lp)))
      (local.get $o)))`;
  addPair('b64-padding',
    {category: 'linear_memory_buffers', family: 'wasm-mem-base64-codec', wat: watB64, entry: 'b64_encode', args: [256, 3, 512], initialMemory: [{offset: 256, utf8: 'Man'}], format: 'compact-ir'},
    {category: 'linear_memory_buffers', family: 'wasm-mem-base64-codec', wat: watB64, entry: 'b64_encode', args: [256, 2, 512], initialMemory: [{offset: 256, utf8: 'Ma'}], format: 'compact-ir'});
  addPair('b64-single-vs-four',
    {category: 'linear_memory_buffers', family: 'wasm-mem-base64-codec', wat: watB64, entry: 'b64_encode', args: [256, 1, 512], initialMemory: [{offset: 256, utf8: 'M'}], format: 'flat-wat'},
    {category: 'linear_memory_buffers', family: 'wasm-mem-base64-codec', wat: watB64, entry: 'b64_encode', args: [256, 4, 512], initialMemory: [{offset: 256, utf8: 'Wasm'}], format: 'flat-wat'});
  add({category: 'linear_memory_buffers', family: 'wasm-mem-base64-codec', wat: watB64, entry: 'b64_encode', args: [256, 5, 512], initialMemory: [{offset: 256, utf8: 'hello'}], format: 'compact-ir'});

  // 20. wasm-mem-ring-buffer
  const watRing = `(module
    (memory (export "memory") 1)
    ;; Struct at base: [0]=head, [4]=tail, [8]=cap, [12]=len, [16..]=i32 data
    (func $push (param $rb i32) (param $val i32) (result i32)
      (local $len i32)
      (local $cap i32)
      (local $tail i32)
      (local.set $len (i32.load offset=12 (local.get $rb)))
      (local.set $cap (i32.load offset=8 (local.get $rb)))
      (if (i32.ge_u (local.get $len) (local.get $cap)) (then (return (i32.const 0))))
      (local.set $tail (i32.load offset=4 (local.get $rb)))
      (i32.store (i32.add (i32.add (local.get $rb) (i32.const 16)) (i32.shl (local.get $tail) (i32.const 2))) (local.get $val))
      (i32.store offset=4 (local.get $rb) (i32.rem_u (i32.add (local.get $tail) (i32.const 1)) (local.get $cap)))
      (i32.store offset=12 (local.get $rb) (i32.add (local.get $len) (i32.const 1)))
      (i32.const 1))
    (func $pop (param $rb i32) (result i32)
      (local $len i32)
      (local $head i32)
      (local $cap i32)
      (local $val i32)
      (local.set $len (i32.load offset=12 (local.get $rb)))
      (if (i32.eqz (local.get $len)) (then (return (i32.const -1))))
      (local.set $head (i32.load (local.get $rb)))
      (local.set $cap (i32.load offset=8 (local.get $rb)))
      (local.set $val (i32.load (i32.add (i32.add (local.get $rb) (i32.const 16)) (i32.shl (local.get $head) (i32.const 2)))))
      (i32.store (local.get $rb) (i32.rem_u (i32.add (local.get $head) (i32.const 1)) (local.get $cap)))
      (i32.store offset=12 (local.get $rb) (i32.sub (local.get $len) (i32.const 1)))
      (local.get $val))
    (func (export "ring_sim") (param $rb i32) (param $a i32) (param $b i32) (param $c i32) (result i32)
      (local $ok i32)
      (local.set $ok (call $push (local.get $rb) (local.get $a)))
      (local.set $ok (i32.add (local.get $ok) (call $push (local.get $rb) (local.get $b))))
      (local.set $ok (i32.add (local.get $ok) (i32.mul (call $pop (local.get $rb)) (i32.const 10))))
      (local.set $ok (i32.add (local.get $ok) (call $push (local.get $rb) (local.get $c))))
      (local.get $ok)))`;
  addPair('ring-wrap-vs-full',
    {category: 'linear_memory_buffers', family: 'wasm-mem-ring-buffer', wat: watRing, entry: 'ring_sim', args: [256, 11, 22, 33], initialMemory: [{offset: 256, hex: i32ArrayHex([2, 3, 4, 1, 0, 0, 7, 0])}], format: 'flat-wat'},
    {category: 'linear_memory_buffers', family: 'wasm-mem-ring-buffer', wat: watRing, entry: 'ring_sim', args: [256, 11, 22, 33], initialMemory: [{offset: 256, hex: i32ArrayHex([0, 3, 3, 3, 5, 6, 7])}], format: 'flat-wat'});
  add({category: 'linear_memory_buffers', family: 'wasm-mem-ring-buffer', wat: watRing, entry: 'ring_sim', args: [256, 100, 200, 300], initialMemory: [{offset: 256, hex: i32ArrayHex([0, 0, 3, 0, 0, 0, 0])}], format: 'compact-ir'});
  addPair('format-equivalence',
    {category: 'linear_memory_buffers', family: 'wasm-mem-ring-buffer', wat: watRing, entry: 'ring_sim', args: [256, 4, 8, 12], initialMemory: [{offset: 256, hex: i32ArrayHex([1, 2, 3, 1, 0, 9, 0])}], format: 'flat-wat'},
    {category: 'linear_memory_buffers', family: 'wasm-mem-ring-buffer', wat: watRing, entry: 'ring_sim', args: [256, 4, 8, 12], initialMemory: [{offset: 256, hex: i32ArrayHex([1, 2, 3, 1, 0, 9, 0])}], format: 'compact-ir'});

  // 21. wasm-mem-bump-allocator
  const watBump = `(module
    (memory (export "memory") 1)
    ;; Arena header at 0: [0]=cursor, [4]=limit, [8]=alloc_count
    (func $alloc (param $size i32) (param $align i32) (result i32)
      (local $cur i32)
      (local $aligned i32)
      (local $next i32)
      (local.set $cur (i32.load (i32.const 0)))
      (local.set $aligned (i32.and (i32.add (local.get $cur) (i32.sub (local.get $align) (i32.const 1))) (i32.sub (i32.const 0) (local.get $align))))
      (local.set $next (i32.add (local.get $aligned) (local.get $size)))
      (if (i32.gt_u (local.get $next) (i32.load (i32.const 4)))
        (then (return (i32.const 0))))
      (i32.store (i32.const 0) (local.get $next))
      (i32.store (i32.const 8) (i32.add (i32.load (i32.const 8)) (i32.const 1)))
      (local.get $aligned))
    (func (export "alloc_pair") (param $s1 i32) (param $a1 i32) (param $s2 i32) (param $a2 i32) (result i32)
      (local $p1 i32)
      (local $p2 i32)
      (local.set $p1 (call $alloc (local.get $s1) (local.get $a1)))
      (local.set $p2 (call $alloc (local.get $s2) (local.get $a2)))
      (i32.or (i32.shl (local.get $p1) (i32.const 16)) (i32.and (local.get $p2) (i32.const 0xffff)))))`;
  addPair('arena-fit-vs-oom',
    {category: 'linear_memory_buffers', family: 'wasm-mem-bump-allocator', wat: watBump, entry: 'alloc_pair', args: [13, 8, 24, 16], initialMemory: [{offset: 0, hex: i32ArrayHex([65, 160, 0])}], format: 'compact-ir'},
    {category: 'linear_memory_buffers', family: 'wasm-mem-bump-allocator', wat: watBump, entry: 'alloc_pair', args: [13, 8, 24, 16], initialMemory: [{offset: 0, hex: i32ArrayHex([65, 110, 0])}], format: 'compact-ir'});
  addPair('arena-align-diff',
    {category: 'linear_memory_buffers', family: 'wasm-mem-bump-allocator', wat: watBump, entry: 'alloc_pair', args: [5, 4, 12, 8], initialMemory: [{offset: 0, hex: i32ArrayHex([33, 512, 0])}], format: 'flat-wat'},
    {category: 'linear_memory_buffers', family: 'wasm-mem-bump-allocator', wat: watBump, entry: 'alloc_pair', args: [5, 16, 12, 8], initialMemory: [{offset: 0, hex: i32ArrayHex([33, 512, 0])}], format: 'flat-wat'});
  add({category: 'linear_memory_buffers', family: 'wasm-mem-bump-allocator', wat: watBump, entry: 'alloc_pair', args: [100, 16, 100, 16], initialMemory: [{offset: 0, hex: i32ArrayHex([128, 256, 2])}], format: 'compact-ir'});

  // 22. wasm-mem-sort-in-place (insertion sort + binary search)
  const watSortSearch = `(module
    (memory (export "memory") 1)
    (func (export "isort_and_bsearch") (param $ptr i32) (param $n i32) (param $target i32) (result i32)
      (local $i i32)
      (local $j i32)
      (local $key i32)
      (local $lo i32)
      (local $hi i32)
      (local $mid i32)
      (local $v i32)
      (local.set $i (i32.const 1))
      (block $sort_done
        (loop $sort_lp
          (br_if $sort_done (i32.ge_u (local.get $i) (local.get $n)))
          (local.set $key (i32.load (i32.add (local.get $ptr) (i32.shl (local.get $i) (i32.const 2)))))
          (local.set $j (i32.sub (local.get $i) (i32.const 1)))
          (block $shift_done
            (loop $shift_lp
              (br_if $shift_done (i32.lt_s (local.get $j) (i32.const 0)))
              (local.set $v (i32.load (i32.add (local.get $ptr) (i32.shl (local.get $j) (i32.const 2)))))
              (br_if $shift_done (i32.le_s (local.get $v) (local.get $key)))
              (i32.store (i32.add (local.get $ptr) (i32.shl (i32.add (local.get $j) (i32.const 1)) (i32.const 2))) (local.get $v))
              (local.set $j (i32.sub (local.get $j) (i32.const 1)))
              (br $shift_lp)))
          (i32.store (i32.add (local.get $ptr) (i32.shl (i32.add (local.get $j) (i32.const 1)) (i32.const 2))) (local.get $key))
          (local.set $i (i32.add (local.get $i) (i32.const 1)))
          (br $sort_lp)))
      (local.set $lo (i32.const 0))
      (local.set $hi (i32.sub (local.get $n) (i32.const 1)))
      (block $bs_done
        (loop $bs_lp
          (br_if $bs_done (i32.gt_s (local.get $lo) (local.get $hi)))
          (local.set $mid (i32.shr_s (i32.add (local.get $lo) (local.get $hi)) (i32.const 1)))
          (local.set $v (i32.load (i32.add (local.get $ptr) (i32.shl (local.get $mid) (i32.const 2)))))
          (if (i32.eq (local.get $v) (local.get $target)) (then (return (local.get $mid))))
          (if (i32.lt_s (local.get $v) (local.get $target))
            (then (local.set $lo (i32.add (local.get $mid) (i32.const 1))))
            (else (local.set $hi (i32.sub (local.get $mid) (i32.const 1)))))
          (br $bs_lp)))
      (i32.const -1)))`;
  addPair('sort-bsearch-hit-miss',
    {category: 'linear_memory_buffers', family: 'wasm-mem-sort-in-place', wat: watSortSearch, entry: 'isort_and_bsearch', args: [256, 6, 7], initialMemory: [{offset: 256, hex: i32ArrayHex([12, -3, 7, 1, 9, 4])}], format: 'flat-wat'},
    {category: 'linear_memory_buffers', family: 'wasm-mem-sort-in-place', wat: watSortSearch, entry: 'isort_and_bsearch', args: [256, 6, 8], initialMemory: [{offset: 256, hex: i32ArrayHex([12, -3, 7, 1, 9, 4])}], format: 'flat-wat'});
  add({category: 'linear_memory_buffers', family: 'wasm-mem-sort-in-place', wat: watSortSearch, entry: 'isort_and_bsearch', args: [256, 5, -10], initialMemory: [{offset: 256, hex: i32ArrayHex([5, 0, -10, 20, -1])}], format: 'compact-ir'});
  addPair('format-equivalence',
    {category: 'linear_memory_buffers', family: 'wasm-mem-sort-in-place', wat: watSortSearch, entry: 'isort_and_bsearch', args: [256, 4, 30], initialMemory: [{offset: 256, hex: i32ArrayHex([40, 10, 30, 20])}], format: 'flat-wat'},
    {category: 'linear_memory_buffers', family: 'wasm-mem-sort-in-place', wat: watSortSearch, entry: 'isort_and_bsearch', args: [256, 4, 30], initialMemory: [{offset: 256, hex: i32ArrayHex([40, 10, 30, 20])}], format: 'compact-ir'});

  // 23. wasm-mem-prefix-sum
  const watPrefix = `(module
    (memory (export "memory") 1)
    (func (export "prefix_and_range") (param $ptr i32) (param $n i32) (param $l i32) (param $r i32) (result i32)
      (local $i i32)
      (local $acc i32)
      (block $done
        (loop $lp
          (br_if $done (i32.ge_u (local.get $i) (local.get $n)))
          (local.set $acc (i32.add (local.get $acc) (i32.load (i32.add (local.get $ptr) (i32.shl (local.get $i) (i32.const 2))))))
          (i32.store (i32.add (local.get $ptr) (i32.shl (local.get $i) (i32.const 2))) (local.get $acc))
          (local.set $i (i32.add (local.get $i) (i32.const 1)))
          (br $lp)))
      (if (result i32) (i32.eqz (local.get $l))
        (then (i32.load (i32.add (local.get $ptr) (i32.shl (local.get $r) (i32.const 2)))))
        (else (i32.sub
          (i32.load (i32.add (local.get $ptr) (i32.shl (local.get $r) (i32.const 2))))
          (i32.load (i32.add (local.get $ptr) (i32.shl (i32.sub (local.get $l) (i32.const 1)) (i32.const 2)))))))))`;
  addPair('prefix-range-slice',
    {category: 'linear_memory_buffers', family: 'wasm-mem-prefix-sum', wat: watPrefix, entry: 'prefix_and_range', args: [256, 6, 1, 4], initialMemory: [{offset: 256, hex: i32ArrayHex([3, -2, 5, 7, -1, 4])}], format: 'compact-ir'},
    {category: 'linear_memory_buffers', family: 'wasm-mem-prefix-sum', wat: watPrefix, entry: 'prefix_and_range', args: [256, 6, 0, 4], initialMemory: [{offset: 256, hex: i32ArrayHex([3, -2, 5, 7, -1, 4])}], format: 'compact-ir'});
  add({category: 'linear_memory_buffers', family: 'wasm-mem-prefix-sum', wat: watPrefix, entry: 'prefix_and_range', args: [256, 5, 2, 4], initialMemory: [{offset: 256, hex: i32ArrayHex([10, 20, 30, 40, 50])}], format: 'flat-wat'});
  add({category: 'linear_memory_buffers', family: 'wasm-mem-prefix-sum', wat: watPrefix, entry: 'prefix_and_range', args: [256, 4, 1, 2], initialMemory: [{offset: 256, hex: i32ArrayHex([-5, -10, 15, 25])}], format: 'flat-wat'});

  // 24. wasm-mem-matmul (NxN i32 matmul)
  const watMatmul = `(module
    (memory (export "memory") 1)
    (func (export "matmul") (param $a i32) (param $b i32) (param $c i32) (param $n i32) (result i32)
      (local $i i32)
      (local $j i32)
      (local $k i32)
      (local $sum i32)
      (local $trace i32)
      (block $di
        (loop $li
          (br_if $di (i32.ge_u (local.get $i) (local.get $n)))
          (local.set $j (i32.const 0))
          (block $dj
            (loop $lj
              (br_if $dj (i32.ge_u (local.get $j) (local.get $n)))
              (local.set $sum (i32.const 0))
              (local.set $k (i32.const 0))
              (block $dk
                (loop $lk
                  (br_if $dk (i32.ge_u (local.get $k) (local.get $n)))
                  (local.set $sum (i32.add (local.get $sum)
                    (i32.mul
                      (i32.load (i32.add (local.get $a) (i32.shl (i32.add (i32.mul (local.get $i) (local.get $n)) (local.get $k)) (i32.const 2))))
                      (i32.load (i32.add (local.get $b) (i32.shl (i32.add (i32.mul (local.get $k) (local.get $n)) (local.get $j)) (i32.const 2)))))))
                  (local.set $k (i32.add (local.get $k) (i32.const 1)))
                  (br $lk)))
              (i32.store (i32.add (local.get $c) (i32.shl (i32.add (i32.mul (local.get $i) (local.get $n)) (local.get $j)) (i32.const 2))) (local.get $sum))
              (if (i32.eq (local.get $i) (local.get $j))
                (then (local.set $trace (i32.add (local.get $trace) (local.get $sum)))))
              (local.set $j (i32.add (local.get $j) (i32.const 1)))
              (br $lj)))
          (local.set $i (i32.add (local.get $i) (i32.const 1)))
          (br $li)))
      (local.get $trace)))`;
  addPair('matmul-noncommute',
    {category: 'linear_memory_buffers', family: 'wasm-mem-matmul', wat: watMatmul, entry: 'matmul', args: [256, 320, 384, 2],
      initialMemory: [{offset: 256, hex: i32ArrayHex([1, 2, 3, 4])}, {offset: 320, hex: i32ArrayHex([5, 6, 7, 8])}], format: 'flat-wat'},
    {category: 'linear_memory_buffers', family: 'wasm-mem-matmul', wat: watMatmul, entry: 'matmul', args: [320, 256, 384, 2],
      initialMemory: [{offset: 256, hex: i32ArrayHex([1, 2, 3, 4])}, {offset: 320, hex: i32ArrayHex([5, 6, 7, 8])}], format: 'flat-wat'});
  add({category: 'linear_memory_buffers', family: 'wasm-mem-matmul', wat: watMatmul, entry: 'matmul', args: [256, 320, 384, 3],
    initialMemory: [{offset: 256, hex: i32ArrayHex([1, 0, 2, -1, 3, 1, 2, 1, 0])}, {offset: 320, hex: i32ArrayHex([2, 1, 0, 1, -1, 3, 0, 2, 1])}], format: 'compact-ir'});
  addPair('format-equivalence',
    {category: 'linear_memory_buffers', family: 'wasm-mem-matmul', wat: watMatmul, entry: 'matmul', args: [256, 320, 384, 2],
      initialMemory: [{offset: 256, hex: i32ArrayHex([2, -1, 4, 3])}, {offset: 320, hex: i32ArrayHex([1, 5, -2, 0])}], format: 'flat-wat'},
    {category: 'linear_memory_buffers', family: 'wasm-mem-matmul', wat: watMatmul, entry: 'matmul', args: [256, 320, 384, 2],
      initialMemory: [{offset: 256, hex: i32ArrayHex([2, -1, 4, 3])}, {offset: 320, hex: i32ArrayHex([1, 5, -2, 0])}], format: 'compact-ir'});

  // 25. wasm-mem-csv-scanner
  const watCsv = `(module
    (memory (export "memory") 1)
    (func (export "csv_sum_ints") (param $ptr i32) (param $len i32) (param $out i32) (result i32)
      (local $i i32)
      (local $ch i32)
      (local $cur i32)
      (local $neg i32)
      (local $cnt i32)
      (local $total i32)
      (block $done
        (loop $lp
          (if (i32.ge_u (local.get $i) (local.get $len))
            (then (local.set $ch (i32.const 44)))
            (else (local.set $ch (i32.load8_u (i32.add (local.get $ptr) (local.get $i))))))
          (if (i32.eq (local.get $ch) (i32.const 45))
            (then (local.set $neg (i32.const 1)))
            (else
              (if (i32.and (i32.ge_u (local.get $ch) (i32.const 48)) (i32.le_u (local.get $ch) (i32.const 57)))
                (then (local.set $cur (i32.add (i32.mul (local.get $cur) (i32.const 10)) (i32.sub (local.get $ch) (i32.const 48)))))
                (else
                  (if (i32.eq (local.get $ch) (i32.const 44))
                    (then
                      (if (local.get $neg) (then (local.set $cur (i32.sub (i32.const 0) (local.get $cur)))))
                      (i32.store (i32.add (local.get $out) (i32.shl (local.get $cnt) (i32.const 2))) (local.get $cur))
                      (local.set $total (i32.add (local.get $total) (local.get $cur)))
                      (local.set $cnt (i32.add (local.get $cnt) (i32.const 1)))
                      (local.set $cur (i32.const 0))
                      (local.set $neg (i32.const 0))))))))
          (br_if $done (i32.ge_u (local.get $i) (local.get $len)))
          (local.set $i (i32.add (local.get $i) (i32.const 1)))
          (br $lp)))
      (local.get $total)))`;
  addPair('csv-neg-field',
    {category: 'linear_memory_buffers', family: 'wasm-mem-csv-scanner', wat: watCsv, entry: 'csv_sum_ints', args: [256, 13, 512], initialMemory: [{offset: 256, utf8: '12,-5,100,-27'}], format: 'flat-wat'},
    {category: 'linear_memory_buffers', family: 'wasm-mem-csv-scanner', wat: watCsv, entry: 'csv_sum_ints', args: [256, 12, 512], initialMemory: [{offset: 256, utf8: '12,5,100,-27'}], format: 'flat-wat'});
  add({category: 'linear_memory_buffers', family: 'wasm-mem-csv-scanner', wat: watCsv, entry: 'csv_sum_ints', args: [256, 11, 512], initialMemory: [{offset: 256, utf8: '0,42,-42,99'}], format: 'compact-ir'});
  add({category: 'linear_memory_buffers', family: 'wasm-mem-csv-scanner', wat: watCsv, entry: 'csv_sum_ints', args: [256, 9, 512], initialMemory: [{offset: 256, utf8: '-1,-2,-30'}], format: 'compact-ir'});

  // 26. wasm-mem-json-scanner (+ bulk memory.copy / OOB trap counterfactual)
  const watJsonScan = `(module
    (memory (export "memory") 1)
    ;; Extract integer value after ':' inside flat JSON like {"a":42,"b":9}
    (func (export "json_extract_nth_num") (param $ptr i32) (param $len i32) (param $nth i32) (result i32)
      (local $i i32)
      (local $seen i32)
      (local $ch i32)
      (local $val i32)
      (block $done
        (loop $lp
          (br_if $done (i32.ge_u (local.get $i) (local.get $len)))
          (local.set $ch (i32.load8_u (i32.add (local.get $ptr) (local.get $i))))
          (if (i32.eq (local.get $ch) (i32.const 58))
            (then
              (if (i32.eq (local.get $seen) (local.get $nth))
                (then
                  (local.set $i (i32.add (local.get $i) (i32.const 1)))
                  (block $num_done
                    (loop $num_lp
                      (br_if $num_done (i32.ge_u (local.get $i) (local.get $len)))
                      (local.set $ch (i32.load8_u (i32.add (local.get $ptr) (local.get $i))))
                      (br_if $num_done (i32.or (i32.lt_u (local.get $ch) (i32.const 48)) (i32.gt_u (local.get $ch) (i32.const 57))))
                      (local.set $val (i32.add (i32.mul (local.get $val) (i32.const 10)) (i32.sub (local.get $ch) (i32.const 48))))
                      (local.set $i (i32.add (local.get $i) (i32.const 1)))
                      (br $num_lp)))
                  (return (local.get $val))))
              (local.set $seen (i32.add (local.get $seen) (i32.const 1)))))
          (local.set $i (i32.add (local.get $i) (i32.const 1)))
          (br $lp)))
      (i32.const -1))
    (func (export "copy_slice") (param $dst i32) (param $src i32) (param $n i32) (result i32)
      (memory.copy (local.get $dst) (local.get $src) (local.get $n))
      (i32.load8_u (local.get $dst))))`;
  addPair('json-field-index',
    {category: 'linear_memory_buffers', family: 'wasm-mem-json-scanner', wat: watJsonScan, entry: 'json_extract_nth_num', args: [256, 20, 0], initialMemory: [{offset: 256, utf8: '{"x":123,"y":456}   '}], format: 'flat-wat'},
    {category: 'linear_memory_buffers', family: 'wasm-mem-json-scanner', wat: watJsonScan, entry: 'json_extract_nth_num', args: [256, 20, 1], initialMemory: [{offset: 256, utf8: '{"x":123,"y":456}   '}], format: 'flat-wat'});
  addPair('trap-mem-oob-copy',
    {category: 'linear_memory_buffers', family: 'wasm-mem-json-scanner', wat: watJsonScan, entry: 'copy_slice', args: [65528, 256, 8], initialMemory: [{offset: 256, utf8: 'ABCDEFGH'}], format: 'compact-ir'},
    {category: 'linear_memory_buffers', family: 'wasm-mem-json-scanner', wat: watJsonScan, entry: 'copy_slice', args: [65530, 256, 8], initialMemory: [{offset: 256, utf8: 'ABCDEFGH'}], format: 'compact-ir'});
  add({category: 'linear_memory_buffers', family: 'wasm-mem-json-scanner', wat: watJsonScan, entry: 'json_extract_nth_num', args: [256, 17, 2], initialMemory: [{offset: 256, utf8: '{"a":7,"b":88}   '}], format: 'compact-ir'});

  // 27. Extra linear-memory family: wasm-mem-hex-codec (hex encode/decode + endian swap)
  const watHex = `(module
    (memory (export "memory") 1)
    (data (i32.const 0) "0123456789abcdef")
    (func (export "to_hex") (param $in i32) (param $len i32) (param $out i32) (result i32)
      (local $i i32)
      (local $b i32)
      (block $done
        (loop $lp
          (br_if $done (i32.ge_u (local.get $i) (local.get $len)))
          (local.set $b (i32.load8_u (i32.add (local.get $in) (local.get $i))))
          (i32.store8 (i32.add (local.get $out) (i32.shl (local.get $i) (i32.const 1))) (i32.load8_u (i32.shr_u (local.get $b) (i32.const 4))))
          (i32.store8 (i32.add (local.get $out) (i32.add (i32.shl (local.get $i) (i32.const 1)) (i32.const 1))) (i32.load8_u (i32.and (local.get $b) (i32.const 15))))
          (local.set $i (i32.add (local.get $i) (i32.const 1)))
          (br $lp)))
      (i32.shl (local.get $len) (i32.const 1)))
    (func (export "bswap32_mem") (param $ptr i32) (result i32)
      (local $v i32)
      (local.set $v (i32.load (local.get $ptr)))
      (local.set $v (i32.or
        (i32.or (i32.shl (i32.and (local.get $v) (i32.const 255)) (i32.const 24))
                (i32.shl (i32.and (local.get $v) (i32.const 0xff00)) (i32.const 8)))
        (i32.or (i32.shr_u (i32.and (local.get $v) (i32.const 0xff0000)) (i32.const 8))
                (i32.shr_u (local.get $v) (i32.const 24)))))
      (i32.store (local.get $ptr) (local.get $v))
      (local.get $v)))`;
  addPair('hex-encode-diff',
    {category: 'linear_memory_buffers', family: 'wasm-mem-hex-codec', wat: watHex, entry: 'to_hex', args: [256, 4, 512], initialMemory: [{offset: 256, hex: 'deadbeef'}], format: 'flat-wat'},
    {category: 'linear_memory_buffers', family: 'wasm-mem-hex-codec', wat: watHex, entry: 'to_hex', args: [256, 4, 512], initialMemory: [{offset: 256, hex: 'cafebabe'}], format: 'flat-wat'});
  addPair('endian-swap',
    {category: 'linear_memory_buffers', family: 'wasm-mem-hex-codec', wat: watHex, entry: 'bswap32_mem', args: [256], initialMemory: [{offset: 256, hex: '12345678'}], format: 'compact-ir'},
    {category: 'linear_memory_buffers', family: 'wasm-mem-hex-codec', wat: watHex, entry: 'bswap32_mem', args: [256], initialMemory: [{offset: 256, hex: '78563412'}], format: 'compact-ir'});

  // 28. Extra linear-memory family: wasm-mem-heapsort-sift (binary heap sift-down + extract max)
  const watHeap = `(module
    (memory (export "memory") 1)
    (func (export "heap_extract_max") (param $ptr i32) (param $n i32) (result i32)
      (local $max i32)
      (local $last i32)
      (local $i i32)
      (local $l i32)
      (local $r i32)
      (local $best i32)
      (local $tmp i32)
      (local.set $max (i32.load (local.get $ptr)))
      (local.set $n (i32.sub (local.get $n) (i32.const 1)))
      (local.set $last (i32.load (i32.add (local.get $ptr) (i32.shl (local.get $n) (i32.const 2)))))
      (i32.store (local.get $ptr) (local.get $last))
      (block $done
        (loop $lp
          (local.set $l (i32.add (i32.shl (local.get $i) (i32.const 1)) (i32.const 1)))
          (br_if $done (i32.ge_u (local.get $l) (local.get $n)))
          (local.set $r (i32.add (local.get $l) (i32.const 1)))
          (local.set $best (local.get $l))
          (if (i32.lt_u (local.get $r) (local.get $n))
            (then
              (if (i32.gt_s
                    (i32.load (i32.add (local.get $ptr) (i32.shl (local.get $r) (i32.const 2))))
                    (i32.load (i32.add (local.get $ptr) (i32.shl (local.get $l) (i32.const 2)))))
                (then (local.set $best (local.get $r))))))
          (br_if $done (i32.ge_s
            (i32.load (i32.add (local.get $ptr) (i32.shl (local.get $i) (i32.const 2))))
            (i32.load (i32.add (local.get $ptr) (i32.shl (local.get $best) (i32.const 2))))))
          (local.set $tmp (i32.load (i32.add (local.get $ptr) (i32.shl (local.get $i) (i32.const 2)))))
          (i32.store (i32.add (local.get $ptr) (i32.shl (local.get $i) (i32.const 2)))
            (i32.load (i32.add (local.get $ptr) (i32.shl (local.get $best) (i32.const 2)))))
          (i32.store (i32.add (local.get $ptr) (i32.shl (local.get $best) (i32.const 2))) (local.get $tmp))
          (local.set $i (local.get $best))
          (br $lp)))
      (local.get $max)))`;
  addPair('heap-sift-branch',
    {category: 'linear_memory_buffers', family: 'wasm-mem-heapsort-sift', wat: watHeap, entry: 'heap_extract_max', args: [256, 6], initialMemory: [{offset: 256, hex: i32ArrayHex([50, 30, 40, 10, 20, 15])}], format: 'compact-ir'},
    {category: 'linear_memory_buffers', family: 'wasm-mem-heapsort-sift', wat: watHeap, entry: 'heap_extract_max', args: [256, 6], initialMemory: [{offset: 256, hex: i32ArrayHex([50, 45, 40, 10, 20, 15])}], format: 'compact-ir'});
  add({category: 'linear_memory_buffers', family: 'wasm-mem-heapsort-sift', wat: watHeap, entry: 'heap_extract_max', args: [256, 5], initialMemory: [{offset: 256, hex: i32ArrayHex([100, 80, 90, 20, 5])}], format: 'flat-wat'});

  // 29. Extra linear-memory family: wasm-mem-xor-cipher (stream cipher + 16-bit load/store checksum)
  const watXorStream = `(module
    (memory (export "memory") 1)
    (func (export "xor_stream") (param $ptr i32) (param $len i32) (param $key i32) (result i32)
      (local $i i32)
      (local $k i32)
      (local $b i32)
      (local $chk i32)
      (local.set $k (local.get $key))
      (block $done
        (loop $lp
          (br_if $done (i32.ge_u (local.get $i) (local.get $len)))
          (local.set $k (i32.and (i32.add (i32.mul (local.get $k) (i32.const 1103515245)) (i32.const 12345)) (i32.const 0x7fffffff)))
          (local.set $b (i32.xor (i32.load8_u (i32.add (local.get $ptr) (local.get $i))) (i32.and (i32.shr_u (local.get $k) (i32.const 16)) (i32.const 255))))
          (i32.store8 (i32.add (local.get $ptr) (local.get $i)) (local.get $b))
          (local.set $chk (i32.add (local.get $chk) (local.get $b)))
          (local.set $i (i32.add (local.get $i) (i32.const 1)))
          (br $lp)))
      (local.get $chk)))`;
  addPair('xor-key-sensitivity',
    {category: 'linear_memory_buffers', family: 'wasm-mem-xor-cipher', wat: watXorStream, entry: 'xor_stream', args: [256, 6, 42], initialMemory: [{offset: 256, utf8: 'secret'}], format: 'flat-wat'},
    {category: 'linear_memory_buffers', family: 'wasm-mem-xor-cipher', wat: watXorStream, entry: 'xor_stream', args: [256, 6, 43], initialMemory: [{offset: 256, utf8: 'secret'}], format: 'flat-wat'});
  addPair('format-equivalence',
    {category: 'linear_memory_buffers', family: 'wasm-mem-xor-cipher', wat: watXorStream, entry: 'xor_stream', args: [256, 4, 99], initialMemory: [{offset: 256, utf8: 'test'}], format: 'flat-wat'},
    {category: 'linear_memory_buffers', family: 'wasm-mem-xor-cipher', wat: watXorStream, entry: 'xor_stream', args: [256, 4, 99], initialMemory: [{offset: 256, utf8: 'test'}], format: 'compact-ir'});

  // =========================================================================
  // CATEGORY 3: Multi-Function, Globals, Tables (call_indirect / vtables) &
  //             Real-World Disassembled LLVM webp_codec.wasm Modules (10 families)
  // =========================================================================

  // 30. wasm-vtable-dispatch (call_indirect + slot swap + signature/OOB traps)
  const watVtableA = `(module
    (type $op (func (param i32 i32) (result i32)))
    (type $unary (func (param i32) (result i32)))
    (table 5 funcref)
    (elem (i32.const 0) func $add $sub $mul $xor)
    (func $add (param i32 i32) (result i32) (i32.add (local.get 0) (local.get 1)))
    (func $sub (param i32 i32) (result i32) (i32.sub (local.get 0) (local.get 1)))
    (func $mul (param i32 i32) (result i32) (i32.mul (local.get 0) (local.get 1)))
    (func $xor (param i32 i32) (result i32) (i32.xor (local.get 0) (local.get 1)))
    (func (export "eval_op") (param $slot i32) (param $a i32) (param $b i32) (result i32)
      (call_indirect (type $op) (local.get $a) (local.get $b) (local.get $slot)))
    (func (export "bad_arity") (param $slot i32) (param $a i32) (result i32)
      (call_indirect (type $unary) (local.get $a) (local.get $slot))))`;
  const watVtableSwapped = watVtableA.replace('func $add $sub $mul $xor', 'func $add $mul $sub $xor');
  addPair('vtable-slot-swap',
    {category: 'multifunc_tables_realworld', family: 'wasm-vtable-dispatch', wat: watVtableA, entry: 'eval_op', args: [1, 10, 4], format: 'flat-wat'},
    {category: 'multifunc_tables_realworld', family: 'wasm-vtable-dispatch', wat: watVtableSwapped, entry: 'eval_op', args: [1, 10, 4], format: 'flat-wat'});
  addPair('trap-call-indirect-null',
    {category: 'multifunc_tables_realworld', family: 'wasm-vtable-dispatch', wat: watVtableA, entry: 'eval_op', args: [3, 15, 6], format: 'compact-ir'},
    {category: 'multifunc_tables_realworld', family: 'wasm-vtable-dispatch', wat: watVtableA, entry: 'eval_op', args: [4, 15, 6], format: 'compact-ir'});
  addPair('trap-call-indirect-oob-vs-sig',
    {category: 'multifunc_tables_realworld', family: 'wasm-vtable-dispatch', wat: watVtableA, entry: 'eval_op', args: [9, 3, 4], format: 'flat-wat'},
    {category: 'multifunc_tables_realworld', family: 'wasm-vtable-dispatch', wat: watVtableA, entry: 'bad_arity', args: [0, 3], format: 'flat-wat'});

  // 31. wasm-bytecode-vm (tiny stack VM inside WASM reading opcodes from linear memory!)
  const watBytecodeVm = `(module
    (memory (export "memory") 1)
    (global $sp (mut i32) (i32.const 0))
    ;; Stack at 0x200 (512), i32 slots
    (func $push (param $v i32)
      (i32.store (i32.add (i32.const 512) (i32.shl (global.get $sp) (i32.const 2))) (local.get $v))
      (global.set $sp (i32.add (global.get $sp) (i32.const 1))))
    (func $pop (result i32)
      (global.set $sp (i32.sub (global.get $sp) (i32.const 1)))
      (i32.load (i32.add (i32.const 512) (i32.shl (global.get $sp) (i32.const 2)))))
    ;; Opcodes: 1 imm=PUSH, 2=ADD, 3=SUB, 4=MUL, 5=DUP, 0=HALT
    (func (export "run_vm") (param $code i32) (result i32)
      (local $pc i32)
      (local $op i32)
      (local $a i32)
      (local $b i32)
      (local.set $pc (local.get $code))
      (block $halt
        (loop $step
          (local.set $op (i32.load8_u (local.get $pc)))
          (local.set $pc (i32.add (local.get $pc) (i32.const 1)))
          (br_if $halt (i32.eqz (local.get $op)))
          (if (i32.eq (local.get $op) (i32.const 1))
            (then
              (call $push (i32.load8_s (local.get $pc)))
              (local.set $pc (i32.add (local.get $pc) (i32.const 1))))
            (else
              (if (i32.eq (local.get $op) (i32.const 5))
                (then
                  (local.set $a (call $pop))
                  (call $push (local.get $a))
                  (call $push (local.get $a)))
                (else
                  (local.set $b (call $pop))
                  (local.set $a (call $pop))
                  (if (i32.eq (local.get $op) (i32.const 2)) (then (call $push (i32.add (local.get $a) (local.get $b)))))
                  (if (i32.eq (local.get $op) (i32.const 3)) (then (call $push (i32.sub (local.get $a) (local.get $b)))))
                  (if (i32.eq (local.get $op) (i32.const 4)) (then (call $push (i32.mul (local.get $a) (local.get $b)))))))))
          (br $step)))
      (call $pop)))`;
  // Program 1: PUSH 6, DUP, MUL, PUSH 10, SUB, HALT => (6*6)-10 = 26
  // Program 2: PUSH 6, DUP, ADD, PUSH 10, SUB, HALT => (6+6)-10 = 2
  addPair('vm-opcode-swap',
    {category: 'multifunc_tables_realworld', family: 'wasm-bytecode-vm', wat: watBytecodeVm, entry: 'run_vm', args: [256], initialMemory: [{offset: 256, hex: u8ArrayHex([1, 6, 5, 4, 1, 10, 3, 0])}], format: 'compact-ir'},
    {category: 'multifunc_tables_realworld', family: 'wasm-bytecode-vm', wat: watBytecodeVm, entry: 'run_vm', args: [256], initialMemory: [{offset: 256, hex: u8ArrayHex([1, 6, 5, 2, 1, 10, 3, 0])}], format: 'compact-ir'});
  add({category: 'multifunc_tables_realworld', family: 'wasm-bytecode-vm', wat: watBytecodeVm, entry: 'run_vm', args: [256], initialMemory: [{offset: 256, hex: u8ArrayHex([1, 250, 1, 4, 4, 1, 30, 2, 0])}], format: 'flat-wat'}); // -6 * 4 + 30 = 6
  addPair('format-equivalence',
    {category: 'multifunc_tables_realworld', family: 'wasm-bytecode-vm', wat: watBytecodeVm, entry: 'run_vm', args: [256], initialMemory: [{offset: 256, hex: u8ArrayHex([1, 7, 1, 3, 3, 1, 5, 4, 0])}], format: 'flat-wat'},
    {category: 'multifunc_tables_realworld', family: 'wasm-bytecode-vm', wat: watBytecodeVm, entry: 'run_vm', args: [256], initialMemory: [{offset: 256, hex: u8ArrayHex([1, 7, 1, 3, 3, 1, 5, 4, 0])}], format: 'compact-ir'});

  // 32. wasm-fsm-lexer (br_table finite state machine!)
  const watFsm = `(module
    (memory (export "memory") 1)
    (global $transitions (mut i32) (i32.const 0))
    ;; State 0: idle, 1: in_word, 2: in_num, 3: error
    (func (export "fsm_scan") (param $ptr i32) (param $len i32) (result i32)
      (local $i i32)
      (local $st i32)
      (local $ch i32)
      (local $tokens i32)
      (block $done
        (loop $lp
          (br_if $done (i32.ge_u (local.get $i) (local.get $len)))
          (local.set $ch (i32.load8_u (i32.add (local.get $ptr) (local.get $i))))
          (block $next
            (block $s2
              (block $s1
                (block $s0
                  (br_table $s0 $s1 $s2 $next (local.get $st)))
                ;; state 0: idle
                (if (i32.and (i32.ge_u (local.get $ch) (i32.const 97)) (i32.le_u (local.get $ch) (i32.const 122)))
                  (then (local.set $st (i32.const 1)) (local.set $tokens (i32.add (local.get $tokens) (i32.const 1))) (global.set $transitions (i32.add (global.get $transitions) (i32.const 1))))
                  (else (if (i32.and (i32.ge_u (local.get $ch) (i32.const 48)) (i32.le_u (local.get $ch) (i32.const 57)))
                    (then (local.set $st (i32.const 2)) (local.set $tokens (i32.add (local.get $tokens) (i32.const 10))) (global.set $transitions (i32.add (global.get $transitions) (i32.const 1)))))))
                (br $next))
              ;; state 1: in_word
              (if (i32.eq (local.get $ch) (i32.const 32))
                (then (local.set $st (i32.const 0)) (global.set $transitions (i32.add (global.get $transitions) (i32.const 1)))))
              (br $next))
            ;; state 2: in_num
            (if (i32.eq (local.get $ch) (i32.const 32))
              (then (local.set $st (i32.const 0)) (global.set $transitions (i32.add (global.get $transitions) (i32.const 1))))))
          (local.set $i (i32.add (local.get $i) (i32.const 1)))
          (br $lp)))
      (i32.add (i32.mul (local.get $tokens) (i32.const 100)) (global.get $transitions))))`;
  addPair('fsm-token-mix',
    {category: 'multifunc_tables_realworld', family: 'wasm-fsm-lexer', wat: watFsm, entry: 'fsm_scan', args: [256, 11], initialMemory: [{offset: 256, utf8: 'foo 123 bar'}], format: 'flat-wat'},
    {category: 'multifunc_tables_realworld', family: 'wasm-fsm-lexer', wat: watFsm, entry: 'fsm_scan', args: [256, 11], initialMemory: [{offset: 256, utf8: '123 456 bar'}], format: 'flat-wat'});
  add({category: 'multifunc_tables_realworld', family: 'wasm-fsm-lexer', wat: watFsm, entry: 'fsm_scan', args: [256, 9], initialMemory: [{offset: 256, utf8: 'a 1 b 2 c'}], format: 'compact-ir'});
  add({category: 'multifunc_tables_realworld', family: 'wasm-fsm-lexer', wat: watFsm, entry: 'fsm_scan', args: [256, 7], initialMemory: [{offset: 256, utf8: '   42  '}], format: 'compact-ir'});

  // 33. wasm-parser-combinator (recursive-descent expr parser over ASCII linear memory)
  const watExprParser = `(module
    (memory (export "memory") 1)
    (global $pos (mut i32) (i32.const 0))
    (global $end (mut i32) (i32.const 0))
    (func $peek (result i32)
      (if (result i32) (i32.ge_u (global.get $pos) (global.get $end))
        (then (i32.const 0))
        (else (i32.load8_u (global.get $pos)))))
    (func $parse_num (result i32)
      (local $v i32)
      (local $c i32)
      (block $done
        (loop $lp
          (local.set $c (call $peek))
          (br_if $done (i32.or (i32.lt_u (local.get $c) (i32.const 48)) (i32.gt_u (local.get $c) (i32.const 57))))
          (local.set $v (i32.add (i32.mul (local.get $v) (i32.const 10)) (i32.sub (local.get $c) (i32.const 48))))
          (global.set $pos (i32.add (global.get $pos) (i32.const 1)))
          (br $lp)))
      (local.get $v))
    (func $parse_factor (result i32)
      (local $v i32)
      (if (i32.eq (call $peek) (i32.const 40))
        (then
          (global.set $pos (i32.add (global.get $pos) (i32.const 1)))
          (local.set $v (call $parse_expr))
          (global.set $pos (i32.add (global.get $pos) (i32.const 1)))
          (return (local.get $v))))
      (call $parse_num))
    (func $parse_term (result i32)
      (local $lhs i32)
      (local.set $lhs (call $parse_factor))
      (block $done
        (loop $lp
          (br_if $done (i32.ne (call $peek) (i32.const 42)))
          (global.set $pos (i32.add (global.get $pos) (i32.const 1)))
          (local.set $lhs (i32.mul (local.get $lhs) (call $parse_factor)))
          (br $lp)))
      (local.get $lhs))
    (func $parse_expr (result i32)
      (local $lhs i32)
      (local $op i32)
      (local.set $lhs (call $parse_term))
      (block $done
        (loop $lp
          (local.set $op (call $peek))
          (br_if $done (i32.and (i32.ne (local.get $op) (i32.const 43)) (i32.ne (local.get $op) (i32.const 45))))
          (global.set $pos (i32.add (global.get $pos) (i32.const 1)))
          (if (i32.eq (local.get $op) (i32.const 43))
            (then (local.set $lhs (i32.add (local.get $lhs) (call $parse_term))))
            (else (local.set $lhs (i32.sub (local.get $lhs) (call $parse_term)))))
          (br $lp)))
      (local.get $lhs))
    (func (export "eval_expr") (param $ptr i32) (param $len i32) (result i32)
      (global.set $pos (local.get $ptr))
      (global.set $end (i32.add (local.get $ptr) (local.get $len)))
      (call $parse_expr)))`;
  addPair('parser-precedence-parens',
    {category: 'multifunc_tables_realworld', family: 'wasm-parser-combinator', wat: watExprParser, entry: 'eval_expr', args: [256, 7], initialMemory: [{offset: 256, utf8: '2+3*4-1'}], format: 'compact-ir'},
    {category: 'multifunc_tables_realworld', family: 'wasm-parser-combinator', wat: watExprParser, entry: 'eval_expr', args: [256, 9], initialMemory: [{offset: 256, utf8: '(2+3)*4-1'}], format: 'compact-ir'});
  add({category: 'multifunc_tables_realworld', family: 'wasm-parser-combinator', wat: watExprParser, entry: 'eval_expr', args: [256, 11], initialMemory: [{offset: 256, utf8: '(10-3)*(2+4)'}], format: 'flat-wat'});
  addPair('format-equivalence',
    {category: 'multifunc_tables_realworld', family: 'wasm-parser-combinator', wat: watExprParser, entry: 'eval_expr', args: [256, 9], initialMemory: [{offset: 256, utf8: '3*(4+5)-7'}], format: 'flat-wat'},
    {category: 'multifunc_tables_realworld', family: 'wasm-parser-combinator', wat: watExprParser, entry: 'eval_expr', args: [256, 9], initialMemory: [{offset: 256, utf8: '3*(4+5)-7'}], format: 'compact-ir'});

  // 34. wasm-global-prng-bloom (xorshift32 global state + 256-bit bloom filter in memory)
  const watBloom = `(module
    (memory (export "memory") 1)
    (global $rng (mut i32) (i32.const 2463534242))
    (func $next_rng (result i32)
      (local $x i32)
      (local.set $x (global.get $rng))
      (local.set $x (i32.xor (local.get $x) (i32.shl (local.get $x) (i32.const 13))))
      (local.set $x (i32.xor (local.get $x) (i32.shr_u (local.get $x) (i32.const 17))))
      (local.set $x (i32.xor (local.get $x) (i32.shl (local.get $x) (i32.const 5))))
      (global.set $rng (local.get $x))
      (local.get $x))
    (func $set_bit (param $bit i32)
      (local $byte i32)
      (local $mask i32)
      (local.set $byte (i32.shr_u (i32.and (local.get $bit) (i32.const 255)) (i32.const 3)))
      (local.set $mask (i32.shl (i32.const 1) (i32.and (local.get $bit) (i32.const 7))))
      (i32.store8 (i32.add (i32.const 256) (local.get $byte))
        (i32.or (i32.load8_u (i32.add (i32.const 256) (local.get $byte))) (local.get $mask))))
    (func $get_bit (param $bit i32) (result i32)
      (local $byte i32)
      (local.set $byte (i32.shr_u (i32.and (local.get $bit) (i32.const 255)) (i32.const 3)))
      (i32.and (i32.shr_u (i32.load8_u (i32.add (i32.const 256) (local.get $byte))) (i32.and (local.get $bit) (i32.const 7))) (i32.const 1)))
    (func (export "bloom_sim") (param $seed i32) (param $n i32) (param $probe i32) (result i32)
      (local $i i32)
      (local $h i32)
      (global.set $rng (local.get $seed))
      (block $done
        (loop $lp
          (br_if $done (i32.ge_u (local.get $i) (local.get $n)))
          (local.set $h (call $next_rng))
          (call $set_bit (local.get $h))
          (call $set_bit (i32.shr_u (local.get $h) (i32.const 8)))
          (local.set $i (i32.add (local.get $i) (i32.const 1)))
          (br $lp)))
      (i32.and (call $get_bit (local.get $probe)) (call $get_bit (i32.shr_u (local.get $probe) (i32.const 8))))))`;
  addPair('bloom-seed-diff',
    {category: 'multifunc_tables_realworld', family: 'wasm-global-prng-bloom', wat: watBloom, entry: 'bloom_sim', args: [12345, 5, 0x0311], format: 'flat-wat'},
    {category: 'multifunc_tables_realworld', family: 'wasm-global-prng-bloom', wat: watBloom, entry: 'bloom_sim', args: [54321, 5, 0x0311], format: 'flat-wat'});
  add({category: 'multifunc_tables_realworld', family: 'wasm-global-prng-bloom', wat: watBloom, entry: 'bloom_sim', args: [77, 8, 0x2010], format: 'compact-ir'});
  add({category: 'multifunc_tables_realworld', family: 'wasm-global-prng-bloom', wat: watBloom, entry: 'bloom_sim', args: [999, 3, 0x0001], format: 'compact-ir'});

  // 35. wasm-multi-value-divmod (WebAssembly multi-value return!)
  const watMultiVal = `(module
    (func $divmod_u (param $a i32) (param $b i32) (result i32 i32)
      (i32.div_u (local.get $a) (local.get $b))
      (i32.rem_u (local.get $a) (local.get $b)))
    (func (export "divmod_pair") (param $a i32) (param $b i32) (result i32 i32)
      (call $divmod_u (local.get $a) (local.get $b)))
    (func (export "minmax3") (param $a i32) (param $b i32) (param $c i32) (result i32 i32)
      (local $lo i32)
      (local $hi i32)
      (local.set $lo (select (local.get $a) (local.get $b) (i32.lt_s (local.get $a) (local.get $b))))
      (local.set $lo (select (local.get $lo) (local.get $c) (i32.lt_s (local.get $lo) (local.get $c))))
      (local.set $hi (select (local.get $a) (local.get $b) (i32.gt_s (local.get $a) (local.get $b))))
      (local.set $hi (select (local.get $hi) (local.get $c) (i32.gt_s (local.get $hi) (local.get $c))))
      (local.get $lo)
      (local.get $hi)))`;
  addPair('multival-divmod-trap',
    {category: 'multifunc_tables_realworld', family: 'wasm-multi-value-divmod', wat: watMultiVal, entry: 'divmod_pair', args: [100, 7], format: 'flat-wat'},
    {category: 'multifunc_tables_realworld', family: 'wasm-multi-value-divmod', wat: watMultiVal, entry: 'divmod_pair', args: [100, 0], format: 'flat-wat'});
  addPair('multival-minmax',
    {category: 'multifunc_tables_realworld', family: 'wasm-multi-value-divmod', wat: watMultiVal, entry: 'minmax3', args: [-12, 5, 19], format: 'compact-ir'},
    {category: 'multifunc_tables_realworld', family: 'wasm-multi-value-divmod', wat: watMultiVal, entry: 'minmax3', args: [19, 5, -100], format: 'compact-ir'});
  add({category: 'multifunc_tables_realworld', family: 'wasm-multi-value-divmod', wat: watMultiVal, entry: 'divmod_pair', args: [-1, 10], format: 'compact-ir'});

  // 36. wasm-recursive-memo-dp (memoized Fibonacci + coin-change DP in linear memory)
  const watMemoDp = `(module
    (memory (export "memory") 1)
    (func $fib_memo (param $n i32) (result i32)
      (local $cached i32)
      (local $v i32)
      (if (i32.le_s (local.get $n) (i32.const 1)) (then (return (local.get $n))))
      (local.set $cached (i32.load (i32.add (i32.const 256) (i32.shl (local.get $n) (i32.const 2)))))
      (if (i32.ne (local.get $cached) (i32.const 0)) (then (return (local.get $cached))))
      (local.set $v (i32.add (call $fib_memo (i32.sub (local.get $n) (i32.const 1))) (call $fib_memo (i32.sub (local.get $n) (i32.const 2)))))
      (i32.store (i32.add (i32.const 256) (i32.shl (local.get $n) (i32.const 2))) (local.get $v))
      (local.get $v))
    (func (export "fib") (param $n i32) (result i32)
      (call $fib_memo (local.get $n))))`;
  addPair('memo-dp-step',
    {category: 'multifunc_tables_realworld', family: 'wasm-recursive-memo-dp', wat: watMemoDp, entry: 'fib', args: [10], format: 'flat-wat'},
    {category: 'multifunc_tables_realworld', family: 'wasm-recursive-memo-dp', wat: watMemoDp, entry: 'fib', args: [12], format: 'flat-wat'});
  addPair('format-equivalence',
    {category: 'multifunc_tables_realworld', family: 'wasm-recursive-memo-dp', wat: watMemoDp, entry: 'fib', args: [8], format: 'flat-wat'},
    {category: 'multifunc_tables_realworld', family: 'wasm-recursive-memo-dp', wat: watMemoDp, entry: 'fib', args: [8], format: 'compact-ir'});
  add({category: 'multifunc_tables_realworld', family: 'wasm-recursive-memo-dp', wat: watMemoDp, entry: 'fib', args: [14], format: 'compact-ir'});

  // 37. wasm-vtable-codec-pipeline (chained call_indirect byte transforms over linear memory)
  const watVtablePipe = `(module
    (memory (export "memory") 1)
    (type $xform (func (param i32) (result i32)))
    (table 4 funcref)
    (elem (i32.const 0) func $rot13 $xor5a $inc1 $inv)
    (func $rot13 (param $b i32) (result i32)
      (if (result i32) (i32.and (i32.ge_u (local.get $b) (i32.const 97)) (i32.le_u (local.get $b) (i32.const 122)))
        (then (i32.add (i32.const 97) (i32.rem_u (i32.add (i32.sub (local.get $b) (i32.const 97)) (i32.const 13)) (i32.const 26))))
        (else (local.get $b))))
    (func $xor5a (param $b i32) (result i32) (i32.xor (local.get $b) (i32.const 90)))
    (func $inc1 (param $b i32) (result i32) (i32.and (i32.add (local.get $b) (i32.const 1)) (i32.const 255)))
    (func $inv (param $b i32) (result i32) (i32.xor (local.get $b) (i32.const 255)))
    (func (export "run_pipeline") (param $ptr i32) (param $len i32) (param $op1 i32) (param $op2 i32) (result i32)
      (local $i i32)
      (local $b i32)
      (local $acc i32)
      (block $done
        (loop $lp
          (br_if $done (i32.ge_u (local.get $i) (local.get $len)))
          (local.set $b (i32.load8_u (i32.add (local.get $ptr) (local.get $i))))
          (local.set $b (call_indirect (type $xform) (local.get $b) (local.get $op1)))
          (local.set $b (call_indirect (type $xform) (local.get $b) (local.get $op2)))
          (i32.store8 (i32.add (local.get $ptr) (local.get $i)) (local.get $b))
          (local.set $acc (i32.add (local.get $acc) (local.get $b)))
          (local.set $i (i32.add (local.get $i) (i32.const 1)))
          (br $lp)))
      (local.get $acc)))`;
  addPair('vtable-pipeline-order',
    {category: 'multifunc_tables_realworld', family: 'wasm-vtable-codec-pipeline', wat: watVtablePipe, entry: 'run_pipeline', args: [256, 5, 0, 2], initialMemory: [{offset: 256, utf8: 'hello'}], format: 'compact-ir'},
    {category: 'multifunc_tables_realworld', family: 'wasm-vtable-codec-pipeline', wat: watVtablePipe, entry: 'run_pipeline', args: [256, 5, 2, 0], initialMemory: [{offset: 256, utf8: 'hello'}], format: 'compact-ir'});
  addPair('vtable-pipeline-trap',
    {category: 'multifunc_tables_realworld', family: 'wasm-vtable-codec-pipeline', wat: watVtablePipe, entry: 'run_pipeline', args: [256, 4, 1, 3], initialMemory: [{offset: 256, utf8: 'wasm'}], format: 'flat-wat'},
    {category: 'multifunc_tables_realworld', family: 'wasm-vtable-codec-pipeline', wat: watVtablePipe, entry: 'run_pipeline', args: [256, 4, 1, 5], initialMemory: [{offset: 256, utf8: 'wasm'}], format: 'flat-wat'});

  // 38–40. REAL-WORLD DISASSEMBLED LLVM webp_codec.wasm FUNCTIONS!
  const webpCtz64 = wrapWebpFunction(webpFuncs, 144, 'webp_ctz64', false);
  const webpF64Parity = wrapWebpFunction(webpFuncs, 147, 'webp_f64_int_parity', false);
  const webpMem39 = wrapWebpFunction(webpFuncs, 39, 'webp_mem_filter39', true);
  const webpMem88 = wrapWebpFunction(webpFuncs, 88, 'webp_mem_filter88', true);
  const webpMem74 = wrapWebpFunction(webpFuncs, 74, 'webp_mem_filter74', true);
  const webpMem28 = wrapWebpFunction(webpFuncs, 28, 'webp_mem_block28', true);

  if (webpCtz64) {
    addPair('real-webp-ctz64',
      {category: 'multifunc_tables_realworld', family: 'wasm-real-webp-ctz64', wat: webpCtz64, entry: 'webp_ctz64', args: [0, 8], format: 'flat-wat', origin: 'playwright-core/lib/webp_codec.wasm#func144'},
      {category: 'multifunc_tables_realworld', family: 'wasm-real-webp-ctz64', wat: webpCtz64, entry: 'webp_ctz64', args: [17, 8], format: 'flat-wat', origin: 'playwright-core/lib/webp_codec.wasm#func144'});
    addPair('format-equivalence',
      {category: 'multifunc_tables_realworld', family: 'wasm-real-webp-ctz64', wat: webpCtz64, entry: 'webp_ctz64', args: [1, 16], format: 'flat-wat', origin: 'playwright-core/lib/webp_codec.wasm#func144'},
      {category: 'multifunc_tables_realworld', family: 'wasm-real-webp-ctz64', wat: webpCtz64, entry: 'webp_ctz64', args: [1, 16], format: 'compact-ir', origin: 'playwright-core/lib/webp_codec.wasm#func144'});
    add({category: 'multifunc_tables_realworld', family: 'wasm-real-webp-ctz64', wat: webpCtz64, entry: 'webp_ctz64', args: [0, 0], format: 'compact-ir', origin: 'playwright-core/lib/webp_codec.wasm#func144'});
  }
  if (webpF64Parity) {
    // 4.0 => 0x4010000000000000 (even int -> 2), 5.0 => 0x4014000000000000 (odd int -> 1), 4.5 => 0x4012000000000000 (non-int -> 0)
    addPair('real-webp-f64-parity',
      {category: 'multifunc_tables_realworld', family: 'wasm-real-webp-f64-parity', wat: webpF64Parity, entry: 'webp_f64_int_parity', args: [encodeWasmScalar(0x4010000000000000n)], format: 'compact-ir', origin: 'playwright-core/lib/webp_codec.wasm#func147'},
      {category: 'multifunc_tables_realworld', family: 'wasm-real-webp-f64-parity', wat: webpF64Parity, entry: 'webp_f64_int_parity', args: [encodeWasmScalar(0x4014000000000000n)], format: 'compact-ir', origin: 'playwright-core/lib/webp_codec.wasm#func147'});
    addPair('real-webp-f64-frac',
      {category: 'multifunc_tables_realworld', family: 'wasm-real-webp-f64-parity', wat: webpF64Parity, entry: 'webp_f64_int_parity', args: [encodeWasmScalar(0x4012000000000000n)], format: 'flat-wat', origin: 'playwright-core/lib/webp_codec.wasm#func147'},
      {category: 'multifunc_tables_realworld', family: 'wasm-real-webp-f64-parity', wat: webpF64Parity, entry: 'webp_f64_int_parity', args: [encodeWasmScalar(0x3fe0000000000000n)], format: 'flat-wat', origin: 'playwright-core/lib/webp_codec.wasm#func147'});
    addPair('format-equivalence',
      {category: 'multifunc_tables_realworld', family: 'wasm-real-webp-f64-parity', wat: webpF64Parity, entry: 'webp_f64_int_parity', args: [encodeWasmScalar(0x4340000000000000n)], format: 'flat-wat', origin: 'playwright-core/lib/webp_codec.wasm#func147'},
      {category: 'multifunc_tables_realworld', family: 'wasm-real-webp-f64-parity', wat: webpF64Parity, entry: 'webp_f64_int_parity', args: [encodeWasmScalar(0x4340000000000000n)], format: 'compact-ir', origin: 'playwright-core/lib/webp_codec.wasm#func147'});
  }
  if (webpMem39) {
    const patch39a = [
      {offset: 256, hex: '102030405060708090a0b0c0d0e0f000112233445566778899aabbccddeeff00'},
      {offset: 512, hex: '0102030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f20'},
    ];
    const patch39b = [
      {offset: 256, hex: 'ffeeddccbbaa998877665544332211000102030405060708090a0b0c0d0e0f10'},
      {offset: 512, hex: '050505050a0a0a0a0f0f0f0f14141414191919191e1e1e1e2323232328282828'},
    ];
    addPair('real-webp-mem-mutate',
      {category: 'multifunc_tables_realworld', family: 'wasm-real-webp-mem39', wat: webpMem39, entry: 'webp_mem_filter39', args: [256, 512], initialMemory: patch39a, format: 'flat-wat', origin: 'playwright-core/lib/webp_codec.wasm#func39'},
      {category: 'multifunc_tables_realworld', family: 'wasm-real-webp-mem39', wat: webpMem39, entry: 'webp_mem_filter39', args: [256, 512], initialMemory: patch39b, format: 'flat-wat', origin: 'playwright-core/lib/webp_codec.wasm#func39'});
    addPair('format-equivalence',
      {category: 'multifunc_tables_realworld', family: 'wasm-real-webp-mem39', wat: webpMem39, entry: 'webp_mem_filter39', args: [256, 512], initialMemory: patch39a, format: 'flat-wat', origin: 'playwright-core/lib/webp_codec.wasm#func39'},
      {category: 'multifunc_tables_realworld', family: 'wasm-real-webp-mem39', wat: webpMem39, entry: 'webp_mem_filter39', args: [256, 512], initialMemory: patch39a, format: 'compact-ir', origin: 'playwright-core/lib/webp_codec.wasm#func39'});
  }
  if (webpMem88) {
    addPair('real-webp-mem88-oob',
      {category: 'multifunc_tables_realworld', family: 'wasm-real-webp-mem88', wat: webpMem88, entry: 'webp_mem_filter88', args: [256, 512], initialMemory: [{offset: 256, hex: i32ArrayHex([1024, 1088, 1152, 1216])}, {offset: 512, hex: i32ArrayHex([1, 2, 3, 4])}], format: 'compact-ir', origin: 'playwright-core/lib/webp_codec.wasm#func88'},
      {category: 'multifunc_tables_realworld', family: 'wasm-real-webp-mem88', wat: webpMem88, entry: 'webp_mem_filter88', args: [256, 512], initialMemory: [{offset: 256, hex: i32ArrayHex([65536, 0, 0, 0])}, {offset: 512, hex: i32ArrayHex([1, 2, 3, 4])}], format: 'compact-ir', origin: 'playwright-core/lib/webp_codec.wasm#func88'});
  }

  // 41. wasm-real-bitreader (VP8/zlib-style bit-stream reader over linear memory with globals)
  const watBitReader = `(module
    (memory (export "memory") 1)
    (global $bitpos (mut i32) (i32.const 0))
    (func $read_bits (param $base i32) (param $n i32) (result i32)
      (local $out i32)
      (local $i i32)
      (local $bp i32)
      (local $byte i32)
      (local $bit i32)
      (block $done
        (loop $lp
          (br_if $done (i32.ge_u (local.get $i) (local.get $n)))
          (local.set $bp (global.get $bitpos))
          (local.set $byte (i32.load8_u (i32.add (local.get $base) (i32.shr_u (local.get $bp) (i32.const 3)))))
          (local.set $bit (i32.and (i32.shr_u (local.get $byte) (i32.and (local.get $bp) (i32.const 7))) (i32.const 1)))
          (local.set $out (i32.or (local.get $out) (i32.shl (local.get $bit) (local.get $i))))
          (global.set $bitpos (i32.add (local.get $bp) (i32.const 1)))
          (local.set $i (i32.add (local.get $i) (i32.const 1)))
          (br $lp)))
      (local.get $out))
    (func (export "decode_header") (param $base i32) (param $skip i32) (result i32)
      (local $a i32)
      (local $b i32)
      (local $c i32)
      (global.set $bitpos (local.get $skip))
      (local.set $a (call $read_bits (local.get $base) (i32.const 3)))
      (local.set $b (call $read_bits (local.get $base) (i32.const 5)))
      (local.set $c (call $read_bits (local.get $base) (i32.const 4)))
      (i32.add (i32.mul (local.get $a) (i32.const 1000)) (i32.add (i32.mul (local.get $b) (i32.const 20)) (local.get $c)))))`;
  addPair('bitreader-offset',
    {category: 'multifunc_tables_realworld', family: 'wasm-real-bitreader', wat: watBitReader, entry: 'decode_header', args: [256, 0], initialMemory: [{offset: 256, hex: 'd5a37c'}], format: 'flat-wat'},
    {category: 'multifunc_tables_realworld', family: 'wasm-real-bitreader', wat: watBitReader, entry: 'decode_header', args: [256, 3], initialMemory: [{offset: 256, hex: 'd5a37c'}], format: 'flat-wat'});
  add({category: 'multifunc_tables_realworld', family: 'wasm-real-bitreader', wat: watBitReader, entry: 'decode_header', args: [256, 1], initialMemory: [{offset: 256, hex: 'ff01aa'}], format: 'compact-ir'});
  add({category: 'multifunc_tables_realworld', family: 'wasm-real-bitreader', wat: watBitReader, entry: 'decode_header', args: [256, 4], initialMemory: [{offset: 256, hex: '3c965a'}], format: 'compact-ir'});

  // 42. wasm-fixedpoint-pid (multi-function fixed-point Q16.16 PID controller with globals)
  const watPid = `(module
    (global $integral (mut i32) (i32.const 0))
    (global $prev_err (mut i32) (i32.const 0))
    (func $step (param $target i32) (param $meas i32) (param $kp i32) (param $ki i32) (param $kd i32) (result i32)
      (local $err i32)
      (local $deriv i32)
      (local $out i32)
      (local.set $err (i32.sub (local.get $target) (local.get $meas)))
      (global.set $integral (i32.add (global.get $integral) (local.get $err)))
      (local.set $deriv (i32.sub (local.get $err) (global.get $prev_err)))
      (global.set $prev_err (local.get $err))
      (local.set $out (i32.add
        (i32.add (i32.mul (local.get $kp) (local.get $err)) (i32.mul (local.get $ki) (global.get $integral)))
        (i32.mul (local.get $kd) (local.get $deriv))))
      (i32.shr_s (local.get $out) (i32.const 4)))
    (func (export "pid_run3") (param $target i32) (param $m0 i32) (param $m1 i32) (param $m2 i32) (result i32)
      (local $u i32)
      (local.set $u (call $step (local.get $target) (local.get $m0) (i32.const 8) (i32.const 2) (i32.const 4)))
      (local.set $u (i32.add (local.get $u) (call $step (local.get $target) (local.get $m1) (i32.const 8) (i32.const 2) (i32.const 4))))
      (i32.add (local.get $u) (call $step (local.get $target) (local.get $m2) (i32.const 8) (i32.const 2) (i32.const 4)))))`;
  addPair('pid-overshoot',
    {category: 'multifunc_tables_realworld', family: 'wasm-fixedpoint-pid', wat: watPid, entry: 'pid_run3', args: [100, 60, 80, 95], format: 'compact-ir'},
    {category: 'multifunc_tables_realworld', family: 'wasm-fixedpoint-pid', wat: watPid, entry: 'pid_run3', args: [100, 60, 115, 95], format: 'compact-ir'});
  add({category: 'multifunc_tables_realworld', family: 'wasm-fixedpoint-pid', wat: watPid, entry: 'pid_run3', args: [0, 40, 20, -10], format: 'flat-wat'});
  add({category: 'multifunc_tables_realworld', family: 'wasm-fixedpoint-pid', wat: watPid, entry: 'pid_run3', args: [50, 50, 50, 50], format: 'flat-wat'});

  // =========================================================================
  // CATEGORY 4: Effectful Host-Import / WASI-Style Stateful WASM Tasks (8 families)
  //             (Batched multi-tool calls + commutative read grading + barriers!)
  // =========================================================================

  // 43. wasm-host-u32-aggregator (batched env.read_u32 + compute + env.write_u32)
  const watHostU32 = `(module
    (import "env" "read_u32" (func $read_u32 (param i32) (result i32)))
    (import "env" "write_u32" (func $write_u32 (param i32 i32) (result i32)))
    (func (export "aggregate") (param $k0 i32) (param $k1 i32) (param $k2 i32) (param $outKey i32) (result i32)
      (local $a i32)
      (local $b i32)
      (local $c i32)
      (local $res i32)
      ;; 3 independent commutative reads (batched in 1 turn!)
      (local.set $a (call $read_u32 (local.get $k0)))
      (local.set $b (call $read_u32 (local.get $k1)))
      (local.set $c (call $read_u32 (local.get $k2)))
      (local.set $res (i32.add (i32.mul (local.get $a) (local.get $b)) (local.get $c)))
      (drop (call $write_u32 (local.get $outKey) (local.get $res)))
      (local.get $res)))`;
  addPair('host-u32-counterfactual',
    {category: 'effectful_host_wasi', family: 'wasm-host-u32-aggregator', wat: watHostU32, entry: 'aggregate', args: [1, 2, 3, 10], initialWorld: {u32: {1: 7, 2: 6, 3: 5}}, format: 'flat-wat'},
    {category: 'effectful_host_wasi', family: 'wasm-host-u32-aggregator', wat: watHostU32, entry: 'aggregate', args: [1, 2, 3, 10], initialWorld: {u32: {1: 7, 2: -6, 3: 5}}, format: 'flat-wat'});
  addPair('format-equivalence',
    {category: 'effectful_host_wasi', family: 'wasm-host-u32-aggregator', wat: watHostU32, entry: 'aggregate', args: [0, 1, 2, 9], initialWorld: {u32: {0: 12, 1: 4, 2: -3}}, format: 'flat-wat'},
    {category: 'effectful_host_wasi', family: 'wasm-host-u32-aggregator', wat: watHostU32, entry: 'aggregate', args: [0, 1, 2, 9], initialWorld: {u32: {0: 12, 1: 4, 2: -3}}, format: 'compact-ir'});
  add({category: 'effectful_host_wasi', family: 'wasm-host-u32-aggregator', wat: watHostU32, entry: 'aggregate', args: [4, 5, 6, 20], initialWorld: {u32: {4: 100, 5: 25, 6: 1}}, format: 'compact-ir'});

  // 44. wasm-host-kv-config-calc (batched kv.get into disjoint buffers -> parse ASCII int -> kv.set)
  const watKvCalc = `(module
    (import "env" "kv_get" (func $kv_get (param i32 i32 i32 i32) (result i32)))
    (import "env" "kv_set" (func $kv_set (param i32 i32 i32 i32) (result i32)))
    (memory (export "memory") 1)
    (data (i32.const 0) "price")
    (data (i32.const 16) "tax")
    (data (i32.const 32) "total")
    (func $parse_u32 (param $ptr i32) (param $len i32) (result i32)
      (local $i i32)
      (local $v i32)
      (block $done
        (loop $lp
          (br_if $done (i32.ge_u (local.get $i) (local.get $len)))
          (local.set $v (i32.add (i32.mul (local.get $v) (i32.const 10)) (i32.sub (i32.load8_u (i32.add (local.get $ptr) (local.get $i))) (i32.const 48))))
          (local.set $i (i32.add (local.get $i) (i32.const 1)))
          (br $lp)))
      (local.get $v))
    (func $fmt_u32 (param $val i32) (param $out i32) (result i32)
      (local $n i32)
      (local $tmp i32)
      (local $i i32)
      (local $j i32)
      (if (i32.eqz (local.get $val))
        (then (i32.store8 (local.get $out) (i32.const 48)) (return (i32.const 1))))
      (block $done
        (loop $lp
          (br_if $done (i32.eqz (local.get $val)))
          (i32.store8 (i32.add (local.get $out) (local.get $n)) (i32.add (i32.const 48) (i32.rem_u (local.get $val) (i32.const 10))))
          (local.set $val (i32.div_u (local.get $val) (i32.const 10)))
          (local.set $n (i32.add (local.get $n) (i32.const 1)))
          (br $lp)))
      (local.set $j (i32.sub (local.get $n) (i32.const 1)))
      (block $rev_done
        (loop $rev
          (br_if $rev_done (i32.ge_s (local.get $i) (local.get $j)))
          (local.set $tmp (i32.load8_u (i32.add (local.get $out) (local.get $i))))
          (i32.store8 (i32.add (local.get $out) (local.get $i)) (i32.load8_u (i32.add (local.get $out) (local.get $j))))
          (i32.store8 (i32.add (local.get $out) (local.get $j)) (local.get $tmp))
          (local.set $i (i32.add (local.get $i) (i32.const 1)))
          (local.set $j (i32.sub (local.get $j) (i32.const 1)))
          (br $rev)))
      (local.get $n))
    (func (export "compute_total") (result i32)
      (local $lp i32)
      (local $lt i32)
      (local $p i32)
      (local $t i32)
      (local $tot i32)
      (local $olen i32)
      ;; Disjoint output buffers 0x100 and 0x140 => batched commutative reads!
      (local.set $lp (call $kv_get (i32.const 0) (i32.const 5) (i32.const 256) (i32.const 32)))
      (local.set $lt (call $kv_get (i32.const 16) (i32.const 3) (i32.const 320) (i32.const 32)))
      (if (i32.or (i32.lt_s (local.get $lp) (i32.const 0)) (i32.lt_s (local.get $lt) (i32.const 0)))
        (then (return (i32.const -1))))
      (local.set $p (call $parse_u32 (i32.const 256) (local.get $lp)))
      (local.set $t (call $parse_u32 (i32.const 320) (local.get $lt)))
      (local.set $tot (i32.add (local.get $p) (i32.div_u (i32.mul (local.get $p) (local.get $t)) (i32.const 100))))
      (local.set $olen (call $fmt_u32 (local.get $tot) (i32.const 384)))
      (drop (call $kv_set (i32.const 32) (i32.const 5) (i32.const 384) (local.get $olen)))
      (local.get $tot)))`;
  addPair('kv-hit-vs-miss',
    {category: 'effectful_host_wasi', family: 'wasm-host-kv-config-calc', wat: watKvCalc, entry: 'compute_total', args: [], initialWorld: {kv: {price: '200', tax: '15'}}, format: 'compact-ir'},
    {category: 'effectful_host_wasi', family: 'wasm-host-kv-config-calc', wat: watKvCalc, entry: 'compute_total', args: [], initialWorld: {kv: {price: '200'}}, format: 'compact-ir'});
  addPair('kv-tax-rate-diff',
    {category: 'effectful_host_wasi', family: 'wasm-host-kv-config-calc', wat: watKvCalc, entry: 'compute_total', args: [], initialWorld: {kv: {price: '450', tax: '10'}}, format: 'flat-wat'},
    {category: 'effectful_host_wasi', family: 'wasm-host-kv-config-calc', wat: watKvCalc, entry: 'compute_total', args: [], initialWorld: {kv: {price: '450', tax: '20'}}, format: 'flat-wat'});
  add({category: 'effectful_host_wasi', family: 'wasm-host-kv-config-calc', wat: watKvCalc, entry: 'compute_total', args: [], initialWorld: {kv: {price: '99', tax: '8'}}, format: 'compact-ir'});

  // 45. wasm-host-env-wasi-log (batched env.get + linear memory concat + WASI fd_write iovec!)
  const watEnvWasi = `(module
    (import "env" "env_get" (func $env_get (param i32 i32 i32 i32) (result i32)))
    (import "wasi_snapshot_preview1" "fd_write" (func $fd_write (param i32 i32 i32 i32) (result i32)))
    (memory (export "memory") 1)
    (data (i32.const 0) "APP")
    (data (i32.const 16) "ENV")
    (data (i32.const 32) ":")
    (data (i32.const 40) "\\0a")
    (func (export "log_banner") (param $fd i32) (result i32)
      (local $la i32)
      (local $le i32)
      (local.set $la (call $env_get (i32.const 0) (i32.const 3) (i32.const 256) (i32.const 32)))
      (local.set $le (call $env_get (i32.const 16) (i32.const 3) (i32.const 320) (i32.const 32)))
      (if (i32.lt_s (local.get $la) (i32.const 0)) (then (local.set $la (i32.const 0))))
      (if (i32.lt_s (local.get $le) (i32.const 0)) (then (local.set $le (i32.const 0))))
      ;; Build 4-entry iovec at 0x200 (512): [APP, ":", ENV, LF]
      (i32.store (i32.const 512) (i32.const 256))
      (i32.store (i32.const 516) (local.get $la))
      (i32.store (i32.const 520) (i32.const 32))
      (i32.store (i32.const 524) (i32.const 1))
      (i32.store (i32.const 528) (i32.const 320))
      (i32.store (i32.const 532) (local.get $le))
      (i32.store (i32.const 536) (i32.const 40))
      (i32.store (i32.const 540) (i32.const 1))
      (drop (call $fd_write (local.get $fd) (i32.const 512) (i32.const 4) (i32.const 560)))
      (i32.load (i32.const 560))))`;
  addPair('env-wasi-prod-vs-dev',
    {category: 'effectful_host_wasi', family: 'wasm-host-env-wasi-log', wat: watEnvWasi, entry: 'log_banner', args: [1], initialWorld: {env: {APP: 'edge', ENV: 'prod'}}, format: 'flat-wat'},
    {category: 'effectful_host_wasi', family: 'wasm-host-env-wasi-log', wat: watEnvWasi, entry: 'log_banner', args: [2], initialWorld: {env: {APP: 'edge', ENV: 'staging'}}, format: 'flat-wat'});
  addPair('format-equivalence',
    {category: 'effectful_host_wasi', family: 'wasm-host-env-wasi-log', wat: watEnvWasi, entry: 'log_banner', args: [1], initialWorld: {env: {APP: 'worker', ENV: 'ci'}}, format: 'flat-wat'},
    {category: 'effectful_host_wasi', family: 'wasm-host-env-wasi-log', wat: watEnvWasi, entry: 'log_banner', args: [1], initialWorld: {env: {APP: 'worker', ENV: 'ci'}}, format: 'compact-ir'});
  add({category: 'effectful_host_wasi', family: 'wasm-host-env-wasi-log', wat: watEnvWasi, entry: 'log_banner', args: [1], initialWorld: {env: {APP: 'api'}}, format: 'compact-ir'});

  // 46. wasm-host-kv-cache-fallback (kv_has -> conditional kv_get vs http_get -> kv_set!)
  const watCacheFallback = `(module
    (import "env" "kv_has" (func $kv_has (param i32 i32) (result i32)))
    (import "env" "kv_get" (func $kv_get (param i32 i32 i32 i32) (result i32)))
    (import "env" "http_get" (func $http_get (param i32 i32 i32 i32) (result i32)))
    (import "env" "kv_set" (func $kv_set (param i32 i32 i32 i32) (result i32)))
    (memory (export "memory") 1)
    (data (i32.const 0) "user:42")
    (data (i32.const 32) "https://api.local/user/42")
    (func (export "fetch_cached") (result i32)
      (local $n i32)
      (if (call $kv_has (i32.const 0) (i32.const 7))
        (then
          (local.set $n (call $kv_get (i32.const 0) (i32.const 7) (i32.const 256) (i32.const 64)))
          (return (local.get $n))))
      (local.set $n (call $http_get (i32.const 32) (i32.const 25) (i32.const 256) (i32.const 64)))
      (if (i32.gt_s (local.get $n) (i32.const 0))
        (then (drop (call $kv_set (i32.const 0) (i32.const 7) (i32.const 256) (local.get $n)))))
      (local.get $n)))`;
  addPair('cache-hit-vs-http-fallback',
    {category: 'effectful_host_wasi', family: 'wasm-host-kv-cache-fallback', wat: watCacheFallback, entry: 'fetch_cached', args: [],
      initialWorld: {kv: {'user:42': 'alice'}, http: {'https://api.local/user/42': 'alice-fresh'}}, format: 'compact-ir'},
    {category: 'effectful_host_wasi', family: 'wasm-host-kv-cache-fallback', wat: watCacheFallback, entry: 'fetch_cached', args: [],
      initialWorld: {kv: {}, http: {'https://api.local/user/42': 'alice-fresh'}}, format: 'compact-ir'});
  addPair('http-ok-vs-error',
    {category: 'effectful_host_wasi', family: 'wasm-host-kv-cache-fallback', wat: watCacheFallback, entry: 'fetch_cached', args: [],
      initialWorld: {kv: {}, http: {'https://api.local/user/42': 'bob'}}, format: 'flat-wat'},
    {category: 'effectful_host_wasi', family: 'wasm-host-kv-cache-fallback', wat: watCacheFallback, entry: 'fetch_cached', args: [],
      initialWorld: {kv: {}, http: {'https://api.local/user/42': null}}, format: 'flat-wat'});

  // 47. wasm-host-wasi-clock-metrics (clock_time_get x2 + delta + fd_write!)
  const watClock = `(module
    (import "wasi_snapshot_preview1" "clock_time_get" (func $clock (param i32 i64 i32) (result i32)))
    (import "env" "read_u32" (func $read_u32 (param i32) (result i32)))
    (import "wasi_snapshot_preview1" "fd_write" (func $fd_write (param i32 i32 i32 i32) (result i32)))
    (memory (export "memory") 1)
    (data (i32.const 64) "OK")
    (data (i32.const 72) "SLOW")
    (func (export "measure") (param $threshMs i32) (result i64)
      (local $t0 i64)
      (local $t1 i64)
      (local $delta i64)
      (local $extra i32)
      (drop (call $clock (i32.const 1) (i64.const 1000) (i32.const 256)))
      (local.set $extra (call $read_u32 (i32.const 0)))
      (drop (call $clock (i32.const 1) (i64.const 1000) (i32.const 264)))
      (local.set $t0 (i64.load (i32.const 256)))
      (local.set $t1 (i64.load (i32.const 264)))
      (local.set $delta (i64.add (i64.div_u (i64.sub (local.get $t1) (local.get $t0)) (i64.const 1000000)) (i64.extend_i32_u (local.get $extra))))
      (if (i64.gt_u (local.get $delta) (i64.extend_i32_u (local.get $threshMs)))
        (then
          (i32.store (i32.const 512) (i32.const 72))
          (i32.store (i32.const 516) (i32.const 4)))
        (else
          (i32.store (i32.const 512) (i32.const 64))
          (i32.store (i32.const 516) (i32.const 2))))
      (drop (call $fd_write (i32.const 1) (i32.const 512) (i32.const 1) (i32.const 528)))
      (local.get $delta)))`;
  addPair('wasi-clock-threshold',
    {category: 'effectful_host_wasi', family: 'wasm-host-wasi-clock-metrics', wat: watClock, entry: 'measure', args: [5], initialWorld: {u32: {0: 2}, clockNs: 1000000000}, format: 'flat-wat'},
    {category: 'effectful_host_wasi', family: 'wasm-host-wasi-clock-metrics', wat: watClock, entry: 'measure', args: [5], initialWorld: {u32: {0: 10}, clockNs: 1000000000}, format: 'flat-wat'});
  add({category: 'effectful_host_wasi', family: 'wasm-host-wasi-clock-metrics', wat: watClock, entry: 'measure', args: [1], initialWorld: {u32: {0: 0}, clockNs: 5000000000}, format: 'compact-ir'});
  add({category: 'effectful_host_wasi', family: 'wasm-host-wasi-clock-metrics', wat: watClock, entry: 'measure', args: [3], initialWorld: {u32: {0: 3}, clockNs: 2000000000}, format: 'compact-ir'});

  // 48. wasm-host-http-kv-sync (batched http.get from 2 URLs -> checksum -> kv.set + host.write)
  const watHttpSync = `(module
    (import "env" "http_get" (func $http_get (param i32 i32 i32 i32) (result i32)))
    (import "env" "kv_set" (func $kv_set (param i32 i32 i32 i32) (result i32)))
    (import "env" "write_u32" (func $write_u32 (param i32 i32) (result i32)))
    (memory (export "memory") 1)
    (data (i32.const 0) "https://s/a")
    (data (i32.const 32) "https://s/b")
    (data (i32.const 64) "joined")
    (func $sum_bytes (param $ptr i32) (param $len i32) (result i32)
      (local $i i32)
      (local $s i32)
      (block $done
        (loop $lp
          (br_if $done (i32.ge_u (local.get $i) (local.get $len)))
          (local.set $s (i32.add (local.get $s) (i32.load8_u (i32.add (local.get $ptr) (local.get $i)))))
          (local.set $i (i32.add (local.get $i) (i32.const 1)))
          (br $lp)))
      (local.get $s))
    (func (export "sync_two") (result i32)
      (local $la i32)
      (local $lb i32)
      (local $chk i32)
      ;; Batched independent http.get into disjoint 0x100 and 0x180
      (local.set $la (call $http_get (i32.const 0) (i32.const 11) (i32.const 256) (i32.const 64)))
      (local.set $lb (call $http_get (i32.const 32) (i32.const 11) (i32.const 384) (i32.const 64)))
      (if (i32.or (i32.lt_s (local.get $la) (i32.const 0)) (i32.lt_s (local.get $lb) (i32.const 0)))
        (then (return (i32.const -1))))
      ;; Copy B right after A at 256 + la
      (memory.copy (i32.add (i32.const 256) (local.get $la)) (i32.const 384) (local.get $lb))
      (drop (call $kv_set (i32.const 64) (i32.const 6) (i32.const 256) (i32.add (local.get $la) (local.get $lb))))
      (local.set $chk (call $sum_bytes (i32.const 256) (i32.add (local.get $la) (local.get $lb))))
      (drop (call $write_u32 (i32.const 99) (local.get $chk)))
      (local.get $chk)))`;
  addPair('http-batch-sync-ok-fail',
    {category: 'effectful_host_wasi', family: 'wasm-host-http-kv-sync', wat: watHttpSync, entry: 'sync_two', args: [],
      initialWorld: {http: {'https://s/a': 'AB', 'https://s/b': 'CD'}}, format: 'compact-ir'},
    {category: 'effectful_host_wasi', family: 'wasm-host-http-kv-sync', wat: watHttpSync, entry: 'sync_two', args: [],
      initialWorld: {http: {'https://s/a': 'AB', 'https://s/b': null}}, format: 'compact-ir'});
  addPair('format-equivalence',
    {category: 'effectful_host_wasi', family: 'wasm-host-http-kv-sync', wat: watHttpSync, entry: 'sync_two', args: [],
      initialWorld: {http: {'https://s/a': 'hi', 'https://s/b': '!'}}, format: 'flat-wat'},
    {category: 'effectful_host_wasi', family: 'wasm-host-http-kv-sync', wat: watHttpSync, entry: 'sync_two', args: [],
      initialWorld: {http: {'https://s/a': 'hi', 'https://s/b': '!'}}, format: 'compact-ir'});

  // 49. wasm-host-buf-transform (batched host_read -> uppercase in linear memory -> host_write + fd_write)
  const watHostBuf = `(module
    (import "env" "host_read" (func $host_read (param i32 i32 i32 i32) (result i32)))
    (import "env" "host_write" (func $host_write (param i32 i32 i32) (result i32)))
    (memory (export "memory") 1)
    (func $upper_buf (param $ptr i32) (param $len i32)
      (local $i i32)
      (local $b i32)
      (block $done
        (loop $lp
          (br_if $done (i32.ge_u (local.get $i) (local.get $len)))
          (local.set $b (i32.load8_u (i32.add (local.get $ptr) (local.get $i))))
          (if (i32.and (i32.ge_u (local.get $b) (i32.const 97)) (i32.le_u (local.get $b) (i32.const 122)))
            (then (i32.store8 (i32.add (local.get $ptr) (local.get $i)) (i32.sub (local.get $b) (i32.const 32)))))
          (local.set $i (i32.add (local.get $i) (i32.const 1)))
          (br $lp))))
    (func (export "merge_upper") (param $n1 i32) (param $n2 i32) (result i32)
      (local $l1 i32)
      (local $l2 i32)
      ;; Batched commutative host_read from channels 1 & 2 into disjoint 0x100 & 0x140
      (local.set $l1 (call $host_read (i32.const 1) (i32.const 0) (local.get $n1) (i32.const 256)))
      (local.set $l2 (call $host_read (i32.const 2) (i32.const 0) (local.get $n2) (i32.const 320)))
      (call $upper_buf (i32.const 256) (local.get $l1))
      (call $upper_buf (i32.const 320) (local.get $l2))
      (memory.copy (i32.add (i32.const 256) (local.get $l1)) (i32.const 320) (local.get $l2))
      (drop (call $host_write (i32.const 3) (i32.const 256) (i32.add (local.get $l1) (local.get $l2))))
      (i32.add (local.get $l1) (local.get $l2))))`;
  addPair('host-buf-diff',
    {category: 'effectful_host_wasi', family: 'wasm-host-buf-transform', wat: watHostBuf, entry: 'merge_upper', args: [4, 3],
      initialWorld: {buffers: {1: 'wasm!', 2: 'io!'}}, format: 'flat-wat'},
    {category: 'effectful_host_wasi', family: 'wasm-host-buf-transform', wat: watHostBuf, entry: 'merge_upper', args: [3, 4],
      initialWorld: {buffers: {1: 'wasm!', 2: 'io!'}}, format: 'flat-wat'});
  add({category: 'effectful_host_wasi', family: 'wasm-host-buf-transform', wat: watHostBuf, entry: 'merge_upper', args: [5, 2],
    initialWorld: {buffers: {1: 'hello', 2: '42'}}, format: 'compact-ir'});
  add({category: 'effectful_host_wasi', family: 'wasm-host-buf-transform', wat: watHostBuf, entry: 'merge_upper', args: [2, 5],
    initialWorld: {buffers: {1: 'ok', 2: 'world'}}, format: 'compact-ir'});

  // 50. wasm-host-kv-state-machine (causal multi-turn pointer indirection: kv_get("active") -> kv_get(<val>) -> kv_set + kv_delete!)
  const watKvChain = `(module
    (import "env" "kv_get" (func $kv_get (param i32 i32 i32 i32) (result i32)))
    (import "env" "kv_set" (func $kv_set (param i32 i32 i32 i32) (result i32)))
    (import "env" "kv_delete" (func $kv_delete (param i32 i32) (result i32)))
    (memory (export "memory") 1)
    (data (i32.const 0) "active")
    (data (i32.const 16) "archive")
    (func (export "rotate_key") (result i32)
      (local $klen i32)
      (local $vlen i32)
      ;; Step 1: read active key name into 0x100
      (local.set $klen (call $kv_get (i32.const 0) (i32.const 6) (i32.const 256) (i32.const 32)))
      (if (i32.le_s (local.get $klen) (i32.const 0)) (then (return (i32.const -1))))
      ;; Step 2 (CAUSALLY DEPENDENT on step 1!): read value of that key into 0x140
      (local.set $vlen (call $kv_get (i32.const 256) (local.get $klen) (i32.const 320) (i32.const 64)))
      (if (i32.lt_s (local.get $vlen) (i32.const 0)) (then (return (i32.const -2))))
      ;; Step 3: archive it and delete old key
      (drop (call $kv_set (i32.const 16) (i32.const 7) (i32.const 320) (local.get $vlen)))
      (drop (call $kv_delete (i32.const 256) (local.get $klen)))
      (local.get $vlen)))`;
  addPair('kv-causal-indirection',
    {category: 'effectful_host_wasi', family: 'wasm-host-kv-state-machine', wat: watKvChain, entry: 'rotate_key', args: [],
      initialWorld: {kv: {active: 'k1', k1: 'payload1', k2: 'payload22'}}, format: 'compact-ir'},
    {category: 'effectful_host_wasi', family: 'wasm-host-kv-state-machine', wat: watKvChain, entry: 'rotate_key', args: [],
      initialWorld: {kv: {active: 'k2', k1: 'payload1', k2: 'payload22'}}, format: 'compact-ir'});
  addPair('kv-causal-missing-target',
    {category: 'effectful_host_wasi', family: 'wasm-host-kv-state-machine', wat: watKvChain, entry: 'rotate_key', args: [],
      initialWorld: {kv: {active: 'ghost'}}, format: 'flat-wat'},
    {category: 'effectful_host_wasi', family: 'wasm-host-kv-state-machine', wat: watKvChain, entry: 'rotate_key', args: [],
      initialWorld: {kv: {}}, format: 'flat-wat'});

  // =========================================================================
  // ADDITIONAL DIVERSE VARIATIONS & COUNTERFACTUAL PAIRS TO EXCEED ALL QUOTAS
  // (Target: >= 240 tasks, >= 70 numeric, >= 80 memory, >= 55 multifunc/real, >= 45 host/WASI, >= 85 pairs)
  // =========================================================================

  // Extra Numeric/Bitwise/Trap tasks (+20 tasks -> ~72 numeric)
  const watBitRev = `(module
    (func (export "bitrev8") (param $x i32) (result i32)
      (local $i i32)
      (local $r i32)
      (block $done
        (loop $lp
          (br_if $done (i32.ge_u (local.get $i) (i32.const 8)))
          (local.set $r (i32.or (i32.shl (local.get $r) (i32.const 1)) (i32.and (i32.shr_u (local.get $x) (local.get $i)) (i32.const 1))))
          (local.set $i (i32.add (local.get $i) (i32.const 1)))
          (br $lp)))
      (local.get $r))
    (func (export "gray_enc") (param $n i32) (result i32)
      (i32.xor (local.get $n) (i32.shr_u (local.get $n) (i32.const 1))))
    (func (export "gray_dec") (param $g i32) (result i32)
      (local $n i32)
      (local.set $n (local.get $g))
      (local.set $n (i32.xor (local.get $n) (i32.shr_u (local.get $n) (i32.const 16))))
      (local.set $n (i32.xor (local.get $n) (i32.shr_u (local.get $n) (i32.const 8))))
      (local.set $n (i32.xor (local.get $n) (i32.shr_u (local.get $n) (i32.const 4))))
      (local.set $n (i32.xor (local.get $n) (i32.shr_u (local.get $n) (i32.const 2))))
      (i32.xor (local.get $n) (i32.shr_u (local.get $n) (i32.const 1)))))`;
  addPair('bitrev-palindrome',
    {category: 'numeric_bitwise_trap', family: 'wasm-gray-bitrev', wat: watBitRev, entry: 'bitrev8', args: [0b10110010], format: 'flat-wat'},
    {category: 'numeric_bitwise_trap', family: 'wasm-gray-bitrev', wat: watBitRev, entry: 'bitrev8', args: [0b10011001], format: 'flat-wat'});
  addPair('gray-roundtrip',
    {category: 'numeric_bitwise_trap', family: 'wasm-gray-bitrev', wat: watBitRev, entry: 'gray_enc', args: [27], format: 'compact-ir'},
    {category: 'numeric_bitwise_trap', family: 'wasm-gray-bitrev', wat: watBitRev, entry: 'gray_dec', args: [22], format: 'compact-ir'});
  add({category: 'numeric_bitwise_trap', family: 'wasm-gray-bitrev', wat: watBitRev, entry: 'gray_dec', args: [13], format: 'flat-wat'});

  const watF64Poly = `(module
    (func (export "horner") (param $x f64) (param $a f64) (param $b f64) (param $c f64) (result f64)
      (f64.add (f64.mul (f64.add (f64.mul (local.get $a) (local.get $x)) (local.get $b)) (local.get $x)) (local.get $c)))
    (func (export "hypot_sqrt") (param $x f64) (param $y f64) (result f64)
      (f64.sqrt (f64.add (f64.mul (local.get $x) (local.get $x)) (f64.mul (local.get $y) (local.get $y))))))`;
  addPair('f64-sqrt-neg-vs-pos',
    {category: 'numeric_bitwise_trap', family: 'wasm-f64-poly-sqrt', wat: watF64Poly, entry: 'hypot_sqrt', args: [3, 4], format: 'compact-ir'},
    {category: 'numeric_bitwise_trap', family: 'wasm-f64-poly-sqrt', wat: watF64Poly, entry: 'hypot_sqrt', args: [encodeWasmScalar(Infinity), 4], format: 'compact-ir'});
  addPair('f64-horner-sign',
    {category: 'numeric_bitwise_trap', family: 'wasm-f64-poly-sqrt', wat: watF64Poly, entry: 'horner', args: [2.5, 1, -3, 4], format: 'flat-wat'},
    {category: 'numeric_bitwise_trap', family: 'wasm-f64-poly-sqrt', wat: watF64Poly, entry: 'horner', args: [-2.5, 1, -3, 4], format: 'flat-wat'});

  const watI64ShiftSign = `(module
    (func (export "i64_shr_s") (param $x i64) (param $s i64) (result i64) (i64.shr_s (local.get $x) (local.get $s)))
    (func (export "i64_shr_u") (param $x i64) (param $s i64) (result i64) (i64.shr_u (local.get $x) (local.get $s)))
    (func (export "i64_rot") (param $x i64) (param $s i64) (result i64) (i64.xor (i64.rotl (local.get $x) (local.get $s)) (i64.rotr (local.get $x) (local.get $s)))))`;
  addPair('i64-shr-s-vs-u',
    {category: 'numeric_bitwise_trap', family: 'wasm-i64-shift-rot', wat: watI64ShiftSign, entry: 'i64_shr_s', args: [encodeWasmScalar(-256n), encodeWasmScalar(4n)], format: 'flat-wat'},
    {category: 'numeric_bitwise_trap', family: 'wasm-i64-shift-rot', wat: watI64ShiftSign, entry: 'i64_shr_u', args: [encodeWasmScalar(-256n), encodeWasmScalar(4n)], format: 'flat-wat'});
  addPair('i64-shr-mask64',
    {category: 'numeric_bitwise_trap', family: 'wasm-i64-shift-rot', wat: watI64ShiftSign, entry: 'i64_shr_u', args: [encodeWasmScalar(-1n), encodeWasmScalar(65n)], format: 'compact-ir'},
    {category: 'numeric_bitwise_trap', family: 'wasm-i64-shift-rot', wat: watI64ShiftSign, entry: 'i64_shr_s', args: [encodeWasmScalar(-1n), encodeWasmScalar(65n)], format: 'compact-ir'});
  add({category: 'numeric_bitwise_trap', family: 'wasm-i64-shift-rot', wat: watI64ShiftSign, entry: 'i64_rot', args: [encodeWasmScalar(0x0123456789abcdefn), encodeWasmScalar(12n)], format: 'flat-wat'});

  const watCmpSign = `(module
    (func (export "lt_s") (param $a i32) (param $b i32) (result i32) (i32.lt_s (local.get $a) (local.get $b)))
    (func (export "lt_u") (param $a i32) (param $b i32) (result i32) (i32.lt_u (local.get $a) (local.get $b)))
    (func (export "ge_u") (param $a i32) (param $b i32) (result i32) (i32.ge_u (local.get $a) (local.get $b))))`;
  addPair('cmp-s-vs-u',
    {category: 'numeric_bitwise_trap', family: 'wasm-cmp-signedness', wat: watCmpSign, entry: 'lt_s', args: [-1, 1], format: 'flat-wat'},
    {category: 'numeric_bitwise_trap', family: 'wasm-cmp-signedness', wat: watCmpSign, entry: 'lt_u', args: [-1, 1], format: 'flat-wat'});
  addPair('cmp-s-vs-u',
    {category: 'numeric_bitwise_trap', family: 'wasm-cmp-signedness', wat: watCmpSign, entry: 'lt_s', args: [-2147483648, 2147483647], format: 'compact-ir'},
    {category: 'numeric_bitwise_trap', family: 'wasm-cmp-signedness', wat: watCmpSign, entry: 'lt_u', args: [-2147483648, 2147483647], format: 'compact-ir'});
  add({category: 'numeric_bitwise_trap', family: 'wasm-cmp-signedness', wat: watCmpSign, entry: 'ge_u', args: [-5, 100], format: 'compact-ir'});

  // Extra Linear Memory tasks (+18 tasks -> ~82 memory tasks)
  const watMemGrow = `(module
    (memory (export "memory") 1 2)
    (func (export "grow_and_write") (param $delta i32) (param $val i32) (result i32)
      (local $prev i32)
      (local.set $prev (memory.grow (local.get $delta)))
      (if (i32.lt_s (local.get $prev) (i32.const 0)) (then (return (i32.const -1))))
      (i32.store (i32.mul (local.get $prev) (i32.const 65536)) (local.get $val))
      (memory.size)))`;
  addPair('mem-grow-ok-vs-fail',
    {category: 'linear_memory_buffers', family: 'wasm-mem-grow-pages', wat: watMemGrow, entry: 'grow_and_write', args: [1, 0x12345678], format: 'flat-wat'},
    {category: 'linear_memory_buffers', family: 'wasm-mem-grow-pages', wat: watMemGrow, entry: 'grow_and_write', args: [2, 0x12345678], format: 'flat-wat'});
  add({category: 'linear_memory_buffers', family: 'wasm-mem-grow-pages', wat: watMemGrow, entry: 'grow_and_write', args: [0, 42], format: 'compact-ir'});

  const watMemEndianLoads = `(module
    (memory (export "memory") 1)
    (func (export "load_signed_vs_unsigned") (param $ptr i32) (result i32)
      (i32.add
        (i32.sub (i32.load8_u (local.get $ptr)) (i32.load8_s (local.get $ptr)))
        (i32.sub (i32.load16_u offset=2 (local.get $ptr)) (i32.load16_s offset=2 (local.get $ptr))))))`;
  addPair('load-s-vs-u-mem',
    {category: 'linear_memory_buffers', family: 'wasm-mem-load-signedness', wat: watMemEndianLoads, entry: 'load_signed_vs_unsigned', args: [256], initialMemory: [{offset: 256, hex: 'ff0080ff'}], format: 'compact-ir'},
    {category: 'linear_memory_buffers', family: 'wasm-mem-load-signedness', wat: watMemEndianLoads, entry: 'load_signed_vs_unsigned', args: [256], initialMemory: [{offset: 256, hex: '7f007f7f'}], format: 'compact-ir'});
  addPair('trap-mem-oob-offset',
    {category: 'linear_memory_buffers', family: 'wasm-mem-load-signedness', wat: watMemEndianLoads, entry: 'load_signed_vs_unsigned', args: [65532], initialMemory: [{offset: 65532, hex: '80008080'}], format: 'flat-wat'},
    {category: 'linear_memory_buffers', family: 'wasm-mem-load-signedness', wat: watMemEndianLoads, entry: 'load_signed_vs_unsigned', args: [65533], initialMemory: [{offset: 65532, hex: '80008080'}], format: 'flat-wat'});

  const watSlidingMax = `(module
    (memory (export "memory") 1)
    (func (export "window_max") (param $in i32) (param $n i32) (param $k i32) (param $out i32) (result i32)
      (local $i i32)
      (local $j i32)
      (local $mx i32)
      (local $v i32)
      (local $cnt i32)
      (block $done
        (loop $lp
          (br_if $done (i32.gt_u (i32.add (local.get $i) (local.get $k)) (local.get $n)))
          (local.set $mx (i32.load (i32.add (local.get $in) (i32.shl (local.get $i) (i32.const 2)))))
          (local.set $j (i32.const 1))
          (block $in_done
            (loop $in_lp
              (br_if $in_done (i32.ge_u (local.get $j) (local.get $k)))
              (local.set $v (i32.load (i32.add (local.get $in) (i32.shl (i32.add (local.get $i) (local.get $j)) (i32.const 2)))))
              (if (i32.gt_s (local.get $v) (local.get $mx)) (then (local.set $mx (local.get $v))))
              (local.set $j (i32.add (local.get $j) (i32.const 1)))
              (br $in_lp)))
          (i32.store (i32.add (local.get $out) (i32.shl (local.get $cnt) (i32.const 2))) (local.get $mx))
          (local.set $cnt (i32.add (local.get $cnt) (i32.const 1)))
          (local.set $i (i32.add (local.get $i) (i32.const 1)))
          (br $lp)))
      (local.get $cnt)))`;
  addPair('window-k-diff',
    {category: 'linear_memory_buffers', family: 'wasm-mem-sliding-window', wat: watSlidingMax, entry: 'window_max', args: [256, 6, 3, 512], initialMemory: [{offset: 256, hex: i32ArrayHex([1, 3, -1, -3, 5, 3])}], format: 'flat-wat'},
    {category: 'linear_memory_buffers', family: 'wasm-mem-sliding-window', wat: watSlidingMax, entry: 'window_max', args: [256, 6, 2, 512], initialMemory: [{offset: 256, hex: i32ArrayHex([1, 3, -1, -3, 5, 3])}], format: 'flat-wat'});
  add({category: 'linear_memory_buffers', family: 'wasm-mem-sliding-window', wat: watSlidingMax, entry: 'window_max', args: [256, 5, 3, 512], initialMemory: [{offset: 256, hex: i32ArrayHex([-5, -2, -8, -1, -4])}], format: 'compact-ir'});

  const watMemReverse = `(module
    (memory (export "memory") 1)
    (func (export "reverse_bytes") (param $ptr i32) (param $len i32) (result i32)
      (local $l i32)
      (local $r i32)
      (local $tmp i32)
      (local $swaps i32)
      (if (i32.le_u (local.get $len) (i32.const 1)) (then (return (i32.const 0))))
      (local.set $r (i32.sub (local.get $len) (i32.const 1)))
      (block $done
        (loop $lp
          (br_if $done (i32.ge_u (local.get $l) (local.get $r)))
          (local.set $tmp (i32.load8_u (i32.add (local.get $ptr) (local.get $l))))
          (i32.store8 (i32.add (local.get $ptr) (local.get $l)) (i32.load8_u (i32.add (local.get $ptr) (local.get $r))))
          (i32.store8 (i32.add (local.get $ptr) (local.get $r)) (local.get $tmp))
          (local.set $l (i32.add (local.get $l) (i32.const 1)))
          (local.set $r (i32.sub (local.get $r) (i32.const 1)))
          (local.set $swaps (i32.add (local.get $swaps) (i32.const 1)))
          (br $lp)))
      (local.get $swaps)))`;
  addPair('reverse-odd-even',
    {category: 'linear_memory_buffers', family: 'wasm-mem-reverse-bytes', wat: watMemReverse, entry: 'reverse_bytes', args: [256, 7], initialMemory: [{offset: 256, utf8: 'abcdefg'}], format: 'compact-ir'},
    {category: 'linear_memory_buffers', family: 'wasm-mem-reverse-bytes', wat: watMemReverse, entry: 'reverse_bytes', args: [256, 6], initialMemory: [{offset: 256, utf8: 'abcdef'}], format: 'compact-ir'});
  addPair('format-equivalence',
    {category: 'linear_memory_buffers', family: 'wasm-mem-reverse-bytes', wat: watMemReverse, entry: 'reverse_bytes', args: [256, 5], initialMemory: [{offset: 256, utf8: 'hello'}], format: 'flat-wat'},
    {category: 'linear_memory_buffers', family: 'wasm-mem-reverse-bytes', wat: watMemReverse, entry: 'reverse_bytes', args: [256, 5], initialMemory: [{offset: 256, utf8: 'hello'}], format: 'compact-ir'});

  const watHist = `(module
    (memory (export "memory") 1)
    ;; Compute 16-bin nibble histogram at out[0..15] (i32 counts), return argmax bin
    (func (export "nibble_hist") (param $ptr i32) (param $len i32) (param $out i32) (result i32)
      (local $i i32)
      (local $b i32)
      (local $hi i32)
      (local $lo i32)
      (local $bestBin i32)
      (local $bestCnt i32)
      (local $c i32)
      (memory.fill (local.get $out) (i32.const 0) (i32.const 64))
      (block $d1
        (loop $l1
          (br_if $d1 (i32.ge_u (local.get $i) (local.get $len)))
          (local.set $b (i32.load8_u (i32.add (local.get $ptr) (local.get $i))))
          (local.set $hi (i32.shr_u (local.get $b) (i32.const 4)))
          (local.set $lo (i32.and (local.get $b) (i32.const 15)))
          (i32.store (i32.add (local.get $out) (i32.shl (local.get $hi) (i32.const 2)))
            (i32.add (i32.load (i32.add (local.get $out) (i32.shl (local.get $hi) (i32.const 2)))) (i32.const 1)))
          (i32.store (i32.add (local.get $out) (i32.shl (local.get $lo) (i32.const 2)))
            (i32.add (i32.load (i32.add (local.get $out) (i32.shl (local.get $lo) (i32.const 2)))) (i32.const 1)))
          (local.set $i (i32.add (local.get $i) (i32.const 1)))
          (br $l1)))
      (local.set $i (i32.const 0))
      (block $d2
        (loop $l2
          (br_if $d2 (i32.ge_u (local.get $i) (i32.const 16)))
          (local.set $c (i32.load (i32.add (local.get $out) (i32.shl (local.get $i) (i32.const 2)))))
          (if (i32.gt_u (local.get $c) (local.get $bestCnt))
            (then (local.set $bestCnt (local.get $c)) (local.set $bestBin (local.get $i))))
          (local.set $i (i32.add (local.get $i) (i32.const 1)))
          (br $l2)))
      (local.get $bestBin)))`;
  addPair('hist-argmax-shift',
    {category: 'linear_memory_buffers', family: 'wasm-mem-nibble-hist', wat: watHist, entry: 'nibble_hist', args: [256, 4, 512], initialMemory: [{offset: 256, hex: 'a1a2a3b4'}], format: 'flat-wat'},
    {category: 'linear_memory_buffers', family: 'wasm-mem-nibble-hist', wat: watHist, entry: 'nibble_hist', args: [256, 4, 512], initialMemory: [{offset: 256, hex: 'b1b2b3b4'}], format: 'flat-wat'});
  add({category: 'linear_memory_buffers', family: 'wasm-mem-nibble-hist', wat: watHist, entry: 'nibble_hist', args: [256, 3, 512], initialMemory: [{offset: 256, hex: '0f0f5f'}], format: 'compact-ir'});

  // Extra Multi-Function / Real-World tasks (+12 tasks -> ~60 multifunc/real tasks)
  if (webpMem74) {
    addPair('real-webp-mem74',
      {category: 'multifunc_tables_realworld', family: 'wasm-real-webp-mem74', wat: webpMem74, entry: 'webp_mem_filter74', args: [256, 512],
        initialMemory: [{offset: 256, hex: '1020304050607080112233445566778899aabbccddeeff000102030405060708'}, {offset: 512, hex: '04080c1014181c2024282c3034383c4044484c5054585c6064686c7074787c80'}], format: 'flat-wat', origin: 'playwright-core/lib/webp_codec.wasm#func74'},
      {category: 'multifunc_tables_realworld', family: 'wasm-real-webp-mem74', wat: webpMem74, entry: 'webp_mem_filter74', args: [256, 512],
        initialMemory: [{offset: 256, hex: '1020304050607080112233445566778899aabbccddeeff000102030405060708'}, {offset: 512, hex: '04080c1014181c2024282c3034383c4044484c5054585c6064686c7074787c80'}], format: 'compact-ir', origin: 'playwright-core/lib/webp_codec.wasm#func74'});
  }
  if (webpMem28) {
    addPair('real-webp-mem28',
      {category: 'multifunc_tables_realworld', family: 'wasm-real-webp-mem28', wat: webpMem28, entry: 'webp_mem_block28', args: [256, 512, 16, 4],
        initialMemory: [{offset: 256, hex: '102030405060708090a0b0c0d0e0f000112233445566778899aabbccddeeff00'}, {offset: 512, hex: '020406080a0c0e10121416181a1c1e20222426282a2c2e30323436383a3c3e40'}], format: 'compact-ir', origin: 'playwright-core/lib/webp_codec.wasm#func28'},
      {category: 'multifunc_tables_realworld', family: 'wasm-real-webp-mem28', wat: webpMem28, entry: 'webp_mem_block28', args: [256, 512, 16, 2],
        initialMemory: [{offset: 256, hex: '102030405060708090a0b0c0d0e0f000112233445566778899aabbccddeeff00'}, {offset: 512, hex: '020406080a0c0e10121416181a1c1e20222426282a2c2e30323436383a3c3e40'}], format: 'compact-ir', origin: 'playwright-core/lib/webp_codec.wasm#func28'});
  }

  // Mutual recursion parity + Ackermann bounded
  const watMutualRec = `(module
    (func $is_even (param $n i32) (result i32)
      (if (result i32) (i32.eqz (local.get $n))
        (then (i32.const 1))
        (else (call $is_odd (i32.sub (local.get $n) (i32.const 1))))))
    (func $is_odd (param $n i32) (result i32)
      (if (result i32) (i32.eqz (local.get $n))
        (then (i32.const 0))
        (else (call $is_even (i32.sub (local.get $n) (i32.const 1))))))
    (func (export "ack") (param $m i32) (param $n i32) (result i32)
      (if (result i32) (i32.eqz (local.get $m))
        (then (i32.add (local.get $n) (i32.const 1)))
        (else
          (if (result i32) (i32.eqz (local.get $n))
            (then (call 2 (i32.sub (local.get $m) (i32.const 1)) (i32.const 1)))
            (else (call 2 (i32.sub (local.get $m) (i32.const 1)) (call 2 (local.get $m) (i32.sub (local.get $n) (i32.const 1)))))))))
    (func (export "parity_check") (param $n i32) (result i32)
      (call $is_even (local.get $n))))`;
  addPair('mutual-rec-parity',
    {category: 'multifunc_tables_realworld', family: 'wasm-mutual-recursion', wat: watMutualRec, entry: 'parity_check', args: [12], format: 'flat-wat'},
    {category: 'multifunc_tables_realworld', family: 'wasm-mutual-recursion', wat: watMutualRec, entry: 'parity_check', args: [13], format: 'flat-wat'});
  addPair('ackermann-step',
    {category: 'multifunc_tables_realworld', family: 'wasm-mutual-recursion', wat: watMutualRec, entry: 'ack', args: [2, 3], format: 'compact-ir'},
    {category: 'multifunc_tables_realworld', family: 'wasm-mutual-recursion', wat: watMutualRec, entry: 'ack', args: [3, 1], format: 'compact-ir'});

  // Global counter + start section module!
  const watStartSec = `(module
    (global $init_flag (mut i32) (i32.const 0))
    (global $acc (mut i32) (i32.const 10))
    (func $boot
      (global.set $init_flag (i32.const 7))
      (global.set $acc (i32.mul (global.get $acc) (i32.const 3))))
    (start $boot)
    (func (export "step_acc") (param $x i32) (result i32)
      (global.set $acc (i32.add (global.get $acc) (i32.mul (local.get $x) (global.get $init_flag))))
      (global.get $acc)))`;
  addPair('start-section-init',
    {category: 'multifunc_tables_realworld', family: 'wasm-start-section-globals', wat: watStartSec, entry: 'step_acc', args: [4], format: 'flat-wat'},
    {category: 'multifunc_tables_realworld', family: 'wasm-start-section-globals', wat: watStartSec, entry: 'step_acc', args: [-4], format: 'flat-wat'});
  addPair('format-equivalence',
    {category: 'multifunc_tables_realworld', family: 'wasm-start-section-globals', wat: watStartSec, entry: 'step_acc', args: [5], format: 'flat-wat'},
    {category: 'multifunc_tables_realworld', family: 'wasm-start-section-globals', wat: watStartSec, entry: 'step_acc', args: [5], format: 'compact-ir'});

  // Extra Effectful Host/WASI tasks (+20 tasks -> ~54 effectful tasks)
  // 51. wasm-host-feature-flags (batched env.get + kv.get -> conditional feature branch + wasi.fd_write)
  const watFeatureFlags = `(module
    (import "env" "env_get" (func $env_get (param i32 i32 i32 i32) (result i32)))
    (import "env" "kv_get" (func $kv_get (param i32 i32 i32 i32) (result i32)))
    (import "env" "write_u32" (func $write_u32 (param i32 i32) (result i32)))
    (import "wasi_snapshot_preview1" "fd_write" (func $fd_write (param i32 i32 i32 i32) (result i32)))
    (memory (export "memory") 1)
    (data (i32.const 0) "MODE")
    (data (i32.const 16) "flag:beta")
    (data (i32.const 32) "ENABLED\\0a")
    (data (i32.const 48) "DISABLED\\0a")
    (func (export "eval_flag") (result i32)
      (local $lm i32)
      (local $lf i32)
      (local $on i32)
      ;; Batched commutative reads across env.get & kv.get into disjoint 0x100 & 0x140
      (local.set $lm (call $env_get (i32.const 0) (i32.const 4) (i32.const 256) (i32.const 16)))
      (local.set $lf (call $kv_get (i32.const 16) (i32.const 9) (i32.const 320) (i32.const 16)))
      (if (i32.and (i32.gt_s (local.get $lm) (i32.const 0)) (i32.gt_s (local.get $lf) (i32.const 0)))
        (then
          (if (i32.and (i32.eq (i32.load8_u (i32.const 256)) (i32.const 112)) (i32.eq (i32.load8_u (i32.const 320)) (i32.const 49)))
            (then (local.set $on (i32.const 1))))))
      (drop (call $write_u32 (i32.const 7) (local.get $on)))
      (if (local.get $on)
        (then (i32.store (i32.const 512) (i32.const 32)) (i32.store (i32.const 516) (i32.const 8)))
        (else (i32.store (i32.const 512) (i32.const 48)) (i32.store (i32.const 516) (i32.const 9))))
      (drop (call $fd_write (i32.const 1) (i32.const 512) (i32.const 1) (i32.const 528)))
      (local.get $on)))`;
  addPair('flag-enabled-vs-disabled',
    {category: 'effectful_host_wasi', family: 'wasm-host-feature-flags', wat: watFeatureFlags, entry: 'eval_flag', args: [],
      initialWorld: {env: {MODE: 'prod'}, kv: {'flag:beta': '1'}}, format: 'flat-wat'},
    {category: 'effectful_host_wasi', family: 'wasm-host-feature-flags', wat: watFeatureFlags, entry: 'eval_flag', args: [],
      initialWorld: {env: {MODE: 'prod'}, kv: {'flag:beta': '0'}}, format: 'flat-wat'});
  addPair('flag-env-switch',
    {category: 'effectful_host_wasi', family: 'wasm-host-feature-flags', wat: watFeatureFlags, entry: 'eval_flag', args: [],
      initialWorld: {env: {MODE: 'dev'}, kv: {'flag:beta': '1'}}, format: 'compact-ir'},
    {category: 'effectful_host_wasi', family: 'wasm-host-feature-flags', wat: watFeatureFlags, entry: 'eval_flag', args: [],
      initialWorld: {env: {MODE: 'prod'}, kv: {'flag:beta': '1'}}, format: 'compact-ir'});

  // 52. wasm-host-batch-kv-sum (4 batched commutative kv.get reads + CRC/sum + kv.set)
  const watBatch4Kv = `(module
    (import "env" "kv_get" (func $kv_get (param i32 i32 i32 i32) (result i32)))
    (import "env" "kv_set" (func $kv_set (param i32 i32 i32 i32) (result i32)))
    (memory (export "memory") 1)
    (data (i32.const 0) "k0")
    (data (i32.const 8) "k1")
    (data (i32.const 16) "k2")
    (data (i32.const 24) "k3")
    (data (i32.const 32) "digest")
    (func (export "batch4_lens") (result i32)
      (local $s i32)
      (local $n0 i32)
      (local $n1 i32)
      (local $n2 i32)
      (local $n3 i32)
      (local.set $n0 (call $kv_get (i32.const 0) (i32.const 2) (i32.const 256) (i32.const 16)))
      (local.set $n1 (call $kv_get (i32.const 8) (i32.const 2) (i32.const 288) (i32.const 16)))
      (local.set $n2 (call $kv_get (i32.const 16) (i32.const 2) (i32.const 320) (i32.const 16)))
      (local.set $n3 (call $kv_get (i32.const 24) (i32.const 2) (i32.const 352) (i32.const 16)))
      (if (i32.gt_s (local.get $n0) (i32.const 0)) (then (local.set $s (i32.add (local.get $s) (local.get $n0)))))
      (if (i32.gt_s (local.get $n1) (i32.const 0)) (then (local.set $s (i32.add (local.get $s) (local.get $n1)))))
      (if (i32.gt_s (local.get $n2) (i32.const 0)) (then (local.set $s (i32.add (local.get $s) (local.get $n2)))))
      (if (i32.gt_s (local.get $n3) (i32.const 0)) (then (local.set $s (i32.add (local.get $s) (local.get $n3)))))
      (i32.store8 (i32.const 400) (i32.add (i32.const 65) (i32.rem_u (local.get $s) (i32.const 26))))
      (drop (call $kv_set (i32.const 32) (i32.const 6) (i32.const 400) (i32.const 1)))
      (local.get $s)))`;
  addPair('batch4-kv-partial-miss',
    {category: 'effectful_host_wasi', family: 'wasm-host-batch-kv-sum', wat: watBatch4Kv, entry: 'batch4_lens', args: [],
      initialWorld: {kv: {k0: 'ab', k1: 'cde', k2: 'f', k3: 'ghij'}}, format: 'compact-ir'},
    {category: 'effectful_host_wasi', family: 'wasm-host-batch-kv-sum', wat: watBatch4Kv, entry: 'batch4_lens', args: [],
      initialWorld: {kv: {k0: 'ab', k2: 'f', k3: 'ghij'}}, format: 'compact-ir'});
  addPair('format-equivalence',
    {category: 'effectful_host_wasi', family: 'wasm-host-batch-kv-sum', wat: watBatch4Kv, entry: 'batch4_lens', args: [],
      initialWorld: {kv: {k0: 'hello', k1: 'wasm', k2: 'ir', k3: '!'}}, format: 'flat-wat'},
    {category: 'effectful_host_wasi', family: 'wasm-host-batch-kv-sum', wat: watBatch4Kv, entry: 'batch4_lens', args: [],
      initialWorld: {kv: {k0: 'hello', k1: 'wasm', k2: 'ir', k3: '!'}}, format: 'compact-ir'});

  // 53. wasm-host-kv-write-read-barrier (kv.get -> kv.set -> kv.get same key! Tests strict barrier!)
  const watKvBarrier = `(module
    (import "env" "kv_get" (func $kv_get (param i32 i32 i32 i32) (result i32)))
    (import "env" "kv_set" (func $kv_set (param i32 i32 i32 i32) (result i32)))
    (memory (export "memory") 1)
    (data (i32.const 0) "ver")
    (data (i32.const 16) "v2")
    (func (export "upgrade_and_reread") (result i32)
      (local $l1 i32)
      (local $l2 i32)
      (local.set $l1 (call $kv_get (i32.const 0) (i32.const 3) (i32.const 256) (i32.const 16)))
      (drop (call $kv_set (i32.const 0) (i32.const 3) (i32.const 16) (i32.const 2)))
      ;; Second read MUST observe mutated "v2" after kv_set barrier!
      (local.set $l2 (call $kv_get (i32.const 0) (i32.const 3) (i32.const 320) (i32.const 16)))
      (i32.add (i32.mul (local.get $l1) (i32.const 10)) (i32.add (local.get $l2) (i32.load8_u (i32.const 321))))))`;
  addPair('kv-barrier-before-after',
    {category: 'effectful_host_wasi', family: 'wasm-host-kv-write-read-barrier', wat: watKvBarrier, entry: 'upgrade_and_reread', args: [],
      initialWorld: {kv: {ver: 'v1'}}, format: 'flat-wat'},
    {category: 'effectful_host_wasi', family: 'wasm-host-kv-write-read-barrier', wat: watKvBarrier, entry: 'upgrade_and_reread', args: [],
      initialWorld: {kv: {ver: 'v100'}}, format: 'flat-wat'});
  add({category: 'effectful_host_wasi', family: 'wasm-host-kv-write-read-barrier', wat: watKvBarrier, entry: 'upgrade_and_reread', args: [],
    initialWorld: {kv: {}}, format: 'compact-ir'});

  // 54. wasm-host-http-retry-wasi (http.get primary -> if fail, http.get backup -> fd_write result!)
  const watHttpRetry = `(module
    (import "env" "http_get" (func $http_get (param i32 i32 i32 i32) (result i32)))
    (import "wasi_snapshot_preview1" "fd_write" (func $fd_write (param i32 i32 i32 i32) (result i32)))
    (memory (export "memory") 1)
    (data (i32.const 0) "https://p1/cfg")
    (data (i32.const 32) "https://p2/cfg")
    (func (export "fetch_with_failover") (result i32)
      (local $n i32)
      (local.set $n (call $http_get (i32.const 0) (i32.const 14) (i32.const 256) (i32.const 64)))
      (if (i32.lt_s (local.get $n) (i32.const 0))
        (then (local.set $n (call $http_get (i32.const 32) (i32.const 14) (i32.const 256) (i32.const 64)))))
      (if (i32.lt_s (local.get $n) (i32.const 0)) (then (return (i32.const -1))))
      (i32.store (i32.const 512) (i32.const 256))
      (i32.store (i32.const 516) (local.get $n))
      (drop (call $fd_write (i32.const 1) (i32.const 512) (i32.const 1) (i32.const 528)))
      (local.get $n)))`;
  addPair('http-primary-vs-failover',
    {category: 'effectful_host_wasi', family: 'wasm-host-http-retry-wasi', wat: watHttpRetry, entry: 'fetch_with_failover', args: [],
      initialWorld: {http: {'https://p1/cfg': 'primary-ok', 'https://p2/cfg': 'backup-ok'}}, format: 'compact-ir'},
    {category: 'effectful_host_wasi', family: 'wasm-host-http-retry-wasi', wat: watHttpRetry, entry: 'fetch_with_failover', args: [],
      initialWorld: {http: {'https://p1/cfg': null, 'https://p2/cfg': 'backup-ok'}}, format: 'compact-ir'});
  add({category: 'effectful_host_wasi', family: 'wasm-host-http-retry-wasi', wat: watHttpRetry, entry: 'fetch_with_failover', args: [],
    initialWorld: {http: {'https://p1/cfg': null, 'https://p2/cfg': null}}, format: 'flat-wat'});

  // Additional rich cross-format & input counterfactual pairs to ensure comfortable margin on every single category:
  // (+10 numeric, +14 memory, +10 multifunc, +8 effectful)
  addPair('numeric-popcnt-edge',
    {category: 'numeric_bitwise_trap', family: 'wasm-bitops-rotate', wat: watBitops, entry: 'bit_profile', args: [-1, 1], format: 'flat-wat'},
    {category: 'numeric_bitwise_trap', family: 'wasm-bitops-rotate', wat: watBitops, entry: 'bit_profile', args: [0x55555555, 1], format: 'flat-wat'});
  addPair('numeric-f64-negzero-min',
    {category: 'numeric_bitwise_trap', family: 'wasm-f64-ieee754', wat: watF64, entry: 'min_neg_zero', args: [encodeWasmScalar(-0), 0], format: 'flat-wat'},
    {category: 'numeric_bitwise_trap', family: 'wasm-f64-ieee754', wat: watF64, entry: 'min_neg_zero', args: [encodeWasmScalar(NaN), 0], format: 'flat-wat'});
  addPair('numeric-gcd-coprime',
    {category: 'numeric_bitwise_trap', family: 'wasm-gcd-modexp', wat: watGcdModexp, entry: 'gcd', args: [97, 89], format: 'compact-ir'},
    {category: 'numeric_bitwise_trap', family: 'wasm-gcd-modexp', wat: watGcdModexp, entry: 'gcd', args: [96, 88], format: 'compact-ir'});
  addPair('numeric-zigzag-int32min',
    {category: 'numeric_bitwise_trap', family: 'wasm-sign-ext-pack', wat: watSignExt, entry: 'zigzag_enc', args: [-2147483648], format: 'flat-wat'},
    {category: 'numeric_bitwise_trap', family: 'wasm-sign-ext-pack', wat: watSignExt, entry: 'zigzag_enc', args: [2147483647], format: 'flat-wat'});
  addPair('numeric-clamp-middle',
    {category: 'numeric_bitwise_trap', family: 'wasm-select-branchless', wat: watSelect, entry: 'clamp', args: [12, -10, 50], format: 'flat-wat'},
    {category: 'numeric_bitwise_trap', family: 'wasm-select-branchless', wat: watSelect, entry: 'clamp', args: [-10, -10, 50], format: 'flat-wat'});

  addPair('mem-crc-empty-vs-one',
    {category: 'linear_memory_buffers', family: 'wasm-mem-crc32', wat: watCrc32, entry: 'crc32', args: [256, 1, 512], initialMemory: [{offset: 256, utf8: 'a'}], format: 'compact-ir'},
    {category: 'linear_memory_buffers', family: 'wasm-mem-crc32', wat: watCrc32, entry: 'crc32', args: [256, 1, 512], initialMemory: [{offset: 256, utf8: 'A'}], format: 'compact-ir'});
  addPair('mem-leb128-3byte',
    {category: 'linear_memory_buffers', family: 'wasm-mem-leb128-codec', wat: watLeb128, entry: 'encode_uleb128', args: [16383, 256], format: 'compact-ir'},
    {category: 'linear_memory_buffers', family: 'wasm-mem-leb128-codec', wat: watLeb128, entry: 'encode_uleb128', args: [16384, 256], format: 'compact-ir'});
  addPair('mem-rle-decode-diff',
    {category: 'linear_memory_buffers', family: 'wasm-mem-rle-codec', wat: watRle, entry: 'rle_decode', args: [256, 2, 512], initialMemory: [{offset: 256, hex: '05780279'}], format: 'flat-wat'},
    {category: 'linear_memory_buffers', family: 'wasm-mem-rle-codec', wat: watRle, entry: 'rle_decode', args: [256, 2, 512], initialMemory: [{offset: 256, hex: '02780579'}], format: 'flat-wat'});
  addPair('mem-sort-already-vs-rev',
    {category: 'linear_memory_buffers', family: 'wasm-mem-sort-in-place', wat: watSortSearch, entry: 'isort_and_bsearch', args: [256, 5, 3], initialMemory: [{offset: 256, hex: i32ArrayHex([1, 2, 3, 4, 5])}], format: 'compact-ir'},
    {category: 'linear_memory_buffers', family: 'wasm-mem-sort-in-place', wat: watSortSearch, entry: 'isort_and_bsearch', args: [256, 5, 3], initialMemory: [{offset: 256, hex: i32ArrayHex([5, 4, 3, 2, 1])}], format: 'compact-ir'});
  addPair('mem-csv-single-vs-multi',
    {category: 'linear_memory_buffers', family: 'wasm-mem-csv-scanner', wat: watCsv, entry: 'csv_sum_ints', args: [256, 4, 512], initialMemory: [{offset: 256, utf8: '1024'}], format: 'flat-wat'},
    {category: 'linear_memory_buffers', family: 'wasm-mem-csv-scanner', wat: watCsv, entry: 'csv_sum_ints', args: [256, 7, 512], initialMemory: [{offset: 256, utf8: '100,24,'}], format: 'flat-wat'});
  addPair('mem-utf8-ascii-vs-emoji',
    {category: 'linear_memory_buffers', family: 'wasm-mem-utf8-ascii', wat: watUtf8, entry: 'utf8_codepoints', args: [256, 6], initialMemory: [{offset: 256, hex: '616263646566'}], format: 'compact-ir'},
    {category: 'linear_memory_buffers', family: 'wasm-mem-utf8-ascii', wat: watUtf8, entry: 'utf8_codepoints', args: [256, 6], initialMemory: [{offset: 256, hex: 'e282ace282ac'}], format: 'compact-ir'});
  addPair('mem-prefix-neg',
    {category: 'linear_memory_buffers', family: 'wasm-mem-prefix-sum', wat: watPrefix, entry: 'prefix_and_range', args: [256, 4, 0, 3], initialMemory: [{offset: 256, hex: i32ArrayHex([10, -20, 30, -40])}], format: 'compact-ir'},
    {category: 'linear_memory_buffers', family: 'wasm-mem-prefix-sum', wat: watPrefix, entry: 'prefix_and_range', args: [256, 4, 2, 3], initialMemory: [{offset: 256, hex: i32ArrayHex([10, -20, 30, -40])}], format: 'compact-ir'});

  addPair('multifunc-vtable-xor-vs-sub',
    {category: 'multifunc_tables_realworld', family: 'wasm-vtable-dispatch', wat: watVtableA, entry: 'eval_op', args: [3, 25, 10], format: 'compact-ir'},
    {category: 'multifunc_tables_realworld', family: 'wasm-vtable-dispatch', wat: watVtableA, entry: 'eval_op', args: [1, 25, 10], format: 'compact-ir'});
  addPair('multifunc-vm-neg-imm',
    {category: 'multifunc_tables_realworld', family: 'wasm-bytecode-vm', wat: watBytecodeVm, entry: 'run_vm', args: [256], initialMemory: [{offset: 256, hex: u8ArrayHex([1, 253, 1, 5, 2, 0])}], format: 'flat-wat'},
    {category: 'multifunc_tables_realworld', family: 'wasm-bytecode-vm', wat: watBytecodeVm, entry: 'run_vm', args: [256], initialMemory: [{offset: 256, hex: u8ArrayHex([1, 253, 1, 5, 3, 0])}], format: 'flat-wat'});
  addPair('multifunc-parser-nested',
    {category: 'multifunc_tables_realworld', family: 'wasm-parser-combinator', wat: watExprParser, entry: 'eval_expr', args: [256, 11], initialMemory: [{offset: 256, utf8: '((2+3)*2)+1'}], format: 'flat-wat'},
    {category: 'multifunc_tables_realworld', family: 'wasm-parser-combinator', wat: watExprParser, entry: 'eval_expr', args: [256, 11], initialMemory: [{offset: 256, utf8: '((2+3)*2)-1'}], format: 'flat-wat'});
  addPair('multifunc-fsm-spaces',
    {category: 'multifunc_tables_realworld', family: 'wasm-fsm-lexer', wat: watFsm, entry: 'fsm_scan', args: [256, 8], initialMemory: [{offset: 256, utf8: 'ab 99 cd'}], format: 'compact-ir'},
    {category: 'multifunc_tables_realworld', family: 'wasm-fsm-lexer', wat: watFsm, entry: 'fsm_scan', args: [256, 8], initialMemory: [{offset: 256, utf8: 'ab99cd  '}], format: 'compact-ir'});
  addPair('multifunc-bloom-rounds',
    {category: 'multifunc_tables_realworld', family: 'wasm-global-prng-bloom', wat: watBloom, entry: 'bloom_sim', args: [42, 4, 0x1234], format: 'flat-wat'},
    {category: 'multifunc_tables_realworld', family: 'wasm-global-prng-bloom', wat: watBloom, entry: 'bloom_sim', args: [42, 12, 0x1234], format: 'flat-wat'});

  addPair('host-u32-zero-vs-neg',
    {category: 'effectful_host_wasi', family: 'wasm-host-u32-aggregator', wat: watHostU32, entry: 'aggregate', args: [2, 3, 4, 8], initialWorld: {u32: {2: 0, 3: 99, 4: 7}}, format: 'compact-ir'},
    {category: 'effectful_host_wasi', family: 'wasm-host-u32-aggregator', wat: watHostU32, entry: 'aggregate', args: [2, 3, 4, 8], initialWorld: {u32: {2: -3, 3: 9, 4: 7}}, format: 'compact-ir'});
  addPair('host-kv-zero-tax',
    {category: 'effectful_host_wasi', family: 'wasm-host-kv-config-calc', wat: watKvCalc, entry: 'compute_total', args: [], initialWorld: {kv: {price: '1000', tax: '0'}}, format: 'flat-wat'},
    {category: 'effectful_host_wasi', family: 'wasm-host-kv-config-calc', wat: watKvCalc, entry: 'compute_total', args: [], initialWorld: {kv: {price: '1000', tax: '7'}}, format: 'flat-wat'});
  addPair('host-env-missing-both',
    {category: 'effectful_host_wasi', family: 'wasm-host-env-wasi-log', wat: watEnvWasi, entry: 'log_banner', args: [1], initialWorld: {env: {APP: 'svc', ENV: 'qa'}}, format: 'compact-ir'},
    {category: 'effectful_host_wasi', family: 'wasm-host-env-wasi-log', wat: watEnvWasi, entry: 'log_banner', args: [1], initialWorld: {env: {}}, format: 'compact-ir'});
  addPair('host-http-sync-swap',
    {category: 'effectful_host_wasi', family: 'wasm-host-http-kv-sync', wat: watHttpSync, entry: 'sync_two', args: [],
      initialWorld: {http: {'https://s/a': '123', 'https://s/b': '45'}}, format: 'flat-wat'},
    {category: 'effectful_host_wasi', family: 'wasm-host-http-kv-sync', wat: watHttpSync, entry: 'sync_two', args: [],
      initialWorld: {http: {'https://s/a': '45', 'https://s/b': '123'}}, format: 'flat-wat'});

  return specs;
}

// ==================== 5-Axis Zero-Leakage Reference Loader ====================

function loadLeakageReferences({realExecBmPath, realExecManPath, evalManPath}) {
  const realExec = {
    ids: new Set(),
    families: new Set(),
    sourceHashes: new Set(),
    splitComponents: new Set(),
    origins: new Set(),
  };
  if (existsSync(realExecBmPath)) {
    for (const line of readFileSync(realExecBmPath, 'utf8').split('\n')) {
      if (!line.trim()) continue;
      try {
        const r = JSON.parse(line);
        if (r.id) realExec.ids.add(String(r.id));
        if (r.family) realExec.families.add(String(r.family));
        if (r.sourceHash) realExec.sourceHashes.add(String(r.sourceHash));
        if (r.split_component) realExec.splitComponents.add(String(r.split_component));
        const repo = r.metadata?.repo ?? r.task?.metadata?.repo;
        if (repo) realExec.origins.add(String(repo).toLowerCase());
      } catch {}
    }
  }
  if (existsSync(realExecManPath)) {
    try {
      const m = JSON.parse(readFileSync(realExecManPath, 'utf8'));
      for (const id of m.task_ids ?? []) realExec.ids.add(String(id));
      for (const fam of m.families ?? []) realExec.families.add(String(fam));
      for (const sh of m.source_hashes ?? []) realExec.sourceHashes.add(String(sh));
      for (const sc of m.split_components ?? []) realExec.splitComponents.add(String(sc));
    } catch {}
  }

  const eval260 = {ids: new Set()};
  if (existsSync(evalManPath)) {
    try {
      const em = JSON.parse(readFileSync(evalManPath, 'utf8'));
      for (const arr of Object.values(em.splits ?? {})) {
        if (Array.isArray(arr)) for (const id of arr) eval260.ids.add(String(id));
      }
    } catch {}
  }
  return {realExec, eval260};
}

// ==================== Persistent Live Bridge Worker Pool (<= 4 workers) ====================

function createBridgeWorker() {
  const child = spawn(process.execPath, [resolve(REPO, 'tools/tinker-execution.mjs')], {
    cwd: REPO,
    stdio: ['pipe', 'pipe', 'pipe'],
  });
  const rl = createInterface({input: child.stdout});
  const pending = new Map();
  let seq = 1;
  rl.on('line', line => {
    if (!line.trim()) return;
    let msg;
    try { msg = JSON.parse(line); } catch { return; }
    const entry = pending.get(msg.id);
    if (entry) {
      pending.delete(msg.id);
      if (msg.ok) entry.resolve(msg.result);
      else entry.reject(new Error(`${msg.error?.name ?? 'Error'}: ${msg.error?.message ?? 'bridge error'}`));
    }
  });
  return {
    request(op, payload = {}) {
      const id = seq++;
      return new Promise((res, rej) => {
        pending.set(id, {resolve: res, reject: rej});
        child.stdin.write(JSON.stringify({id, op, ...payload}) + '\n');
      });
    },
    close() {
      try { child.stdin.end(); } catch {}
      try { child.kill(); } catch {}
    },
  };
}

async function replayRowViaBridge(worker, row) {
  const started = await worker.request('start', {task: row.task});
  const sessionId = started.sessionId;
  try {
    const initLen = started.messages.length;
    if (JSON.stringify(started.messages) !== JSON.stringify(row.messages.slice(0, initLen))) {
      throw new Error(`Initial prompt mismatch on ${row.id}`);
    }
    let idx = initLen;
    let lastRes = null;
    while (idx < row.messages.length) {
      const msg = row.messages[idx++];
      if (msg.role !== 'assistant') throw new Error(`Expected assistant turn at msg ${idx - 1} for ${row.id}`);
      lastRes = await worker.request('step', {sessionId, action: msg, generatedTokens: idx * 10});
      for (const obs of lastRes.messages ?? []) {
        const expectedObs = row.messages[idx++];
        if (JSON.stringify(obs) !== JSON.stringify(expectedObs)) {
          throw new Error(`Observation mismatch on ${row.id} at msg ${idx - 1}`);
        }
      }
      if (lastRes.done) break;
    }
    if (!lastRes?.done || !lastRes?.grade?.success || idx !== row.messages.length) {
      throw new Error(`Live replay failed on ${row.id}: ${JSON.stringify(lastRes?.grade)}`);
    }
    return lastRes.grade;
  } finally {
    await worker.request('close', {sessionId});
  }
}

async function verifyAllRowsViaBridge2x(rows, concurrency = 4) {
  const workerCount = Math.min(4, Math.max(1, concurrency));
  const workers = Array.from({length: workerCount}, () => createBridgeWorker());
  try {
    for (let pass = 1; pass <= 2; pass++) {
      let cursor = 0;
      const runWorker = async (w) => {
        while (cursor < rows.length) {
          const i = cursor++;
          const row = rows[i];
          const grade = await replayRowViaBridge(w, row);
          if (pass === 1) row.metadata.liveBridgeReplay1 = {success: grade.success, matchedExternalCalls: grade.matchedExternalCalls};
          else row.metadata.liveBridgeReplay2 = {success: grade.success, matchedExternalCalls: grade.matchedExternalCalls};
        }
      };
      await Promise.all(workers.map(runWorker));
    }
  } finally {
    for (const w of workers) w.close();
  }
}

// ==================== Main Build & Strict Audit ====================

function estimateMessageTokens(msg) {
  let chars = 0;
  if (typeof msg.content === 'string') chars += msg.content.length;
  else if (Array.isArray(msg.content)) {
    for (const p of msg.content) chars += (p.text?.length ?? 0) + (p.thinking?.length ?? 0);
  }
  if (Array.isArray(msg.tool_calls)) chars += JSON.stringify(msg.tool_calls).length;
  return Math.ceil(chars / 3.5);
}

function statsOf(arr) {
  if (!arr.length) return {min: 0, p50: 0, p90: 0, max: 0, mean: 0};
  const s = [...arr].sort((a, b) => a - b);
  const pct = q => s[Math.min(s.length - 1, Math.floor(s.length * q))];
  return {
    min: s[0],
    p50: pct(0.5),
    p90: pct(0.9),
    max: s[s.length - 1],
    mean: Math.round((arr.reduce((a, b) => a + b, 0) / arr.length) * 10) / 10,
  };
}

async function main() {
  const {values} = parseArgs({
    options: {
      'output-dir': {type: 'string', default: DEFAULT_OUTPUT_DIR},
      'copy-dir': {type: 'string', default: DEFAULT_COPY_DIR},
      'concurrency': {type: 'string', default: '4'},
      'no-copy': {type: 'boolean', default: false},
    },
  });

  const outputDir = resolve(values['output-dir']);
  const copyDir = values['no-copy'] ? null : resolve(values['copy-dir']);
  const concurrency = Math.min(4, Math.max(1, Number(values['concurrency']) || 4));
  mkdirSync(outputDir, {recursive: true});

  const catalog = buildCatalog();
  console.error(`[wave8-wasm] Built catalog of ${catalog.length} WASM task specs`);

  // Deduplicate WAT compilations via cache so each unique module is bijectively verified once + per-task probe verified
  const compiledCache = new Map();
  const rows = [];
  const errors = [];
  const moduleTokenStats = [];

  for (const spec of catalog) {
    try {
      const watKey = sha256(spec.wat);
      let built = compiledCache.get(watKey);
      if (!built) {
        built = compileAndVerifyWasmFormats(spec.wat, {
          entry: spec.entry,
          args: spec.args.map(a => (a && typeof a === 'object' && a.$js === 'bigint') ? BigInt(a.value) : (a && typeof a === 'object' && a.$js === 'NaN') ? NaN : (a && typeof a === 'object' && a.$js === '-0') ? -0 : (a && typeof a === 'object' && a.$js === 'Infinity') ? Infinity : (a && typeof a === 'object' && a.$js === '-Infinity') ? -Infinity : a),
          initialMemory: spec.initialMemory ?? [],
          worldSpec: spec.initialWorld ?? null,
        });
        compiledCache.set(watKey, built);
        moduleTokenStats.push({
          family: spec.family,
          watHash: watKey.slice(0, 12),
          ...built.tokenStats,
        });
      }

      const source = spec.format === 'compact-ir' ? built.compactIr : built.flatWat;
      const exported = await exportWasmExample({
        id: spec.id,
        family: spec.family,
        language: 'wasm',
        format: spec.format,
        wasmBase64: built.wasmBase64,
        source,
        entry: spec.entry,
        args: spec.args,
        ...(spec.initialMemory?.length ? {initialMemory: spec.initialMemory} : {}),
        ...(spec.initialWorld ? {initialWorld: spec.initialWorld} : {}),
        metadata: {
          wave: 'wave8-wasm',
          category: spec.category,
          ...(spec.origin ? {origin: spec.origin} : {}),
          ...(spec.pair_kind ? {pairKind: spec.pair_kind, pairRole: spec.pair_role} : {}),
          tokenComparison: built.tokenStats,
        },
      });

      const initMsgs = exported.messages.filter(m => m.role !== 'assistant' && m.role !== 'tool');
      const initialPromptTokens = initMsgs.reduce((s, m) => s + estimateMessageTokens(m), 0);
      const totalContextTokens = exported.messages.reduce((s, m) => s + estimateMessageTokens(m), 0);
      const assistantTurnTokens = exported.messages.filter(m => m.role === 'assistant').map(estimateMessageTokens);
      const maxTurnTokens = Math.max(0, ...assistantTurnTokens);
      const hasBatchedMultiToolTurn = exported.messages.some(m => m.role === 'assistant' && Array.isArray(m.tool_calls) && m.tool_calls.length >= 2);

      const splitComponent = sha256(`wave8-wasm:${spec.family}`);
      const row = {
        schema: exported.schema,
        id: exported.id,
        family: exported.family,
        sourceHash: exported.sourceHash,
        split_component: splitComponent,
        ...(spec.pair_id ? {pair_id: spec.pair_id} : {}),
        task: exported.task,
        messages: exported.messages,
        metadata: {
          ...exported.metadata,
          initialPromptTokens,
          totalContextTokens,
          maxTurnTokens,
          hasBatchedMultiToolTurn,
        },
      };
      rows.push(row);
    } catch (err) {
      errors.push({id: spec.id, family: spec.family, error: String(err?.message ?? err)});
      console.error(`[wave8-wasm] ERROR on ${spec.id}: ${err?.message ?? err}`);
    }
  }

  console.error(`[wave8-wasm] Exported ${rows.length}/${catalog.length} tasks (${errors.length} errors). Running 2x live bridge replay (concurrency=${concurrency})...`);
  await verifyAllRowsViaBridge2x(rows, concurrency);
  console.error(`[wave8-wasm] 2x live bridge replay passed for all ${rows.length} tasks!`);

  // 5-Axis Zero-Leakage Audit vs RealExecBench v1 & eval-manifest-260.json
  const {realExec, eval260} = loadLeakageReferences({
    realExecBmPath: DEFAULT_REALEXEC_BM,
    realExecManPath: DEFAULT_REALEXEC_MAN,
    evalManPath: DEFAULT_EVAL_MAN,
  });

  const overlapsRealExec = {task_id: [], family: [], sourceHash: [], split_component: [], origin_repo: []};
  const overlapsEval260 = {task_id: []};
  const seenIds = new Set();
  const duplicateIds = [];

  const byCategory = {numeric_bitwise_trap: 0, linear_memory_buffers: 0, multifunc_tables_realworld: 0, effectful_host_wasi: 0};
  const byFormat = {'flat-wat': 0, 'compact-ir': 0};
  const byOutcome = {return: 0, trap: 0};
  const families = new Set();
  const pairGroups = new Map();
  const pairKinds = {};

  let withinPromptBudget = 0, withinContextBudget = 0, withinTurnBudget = 0;
  let validPreexported = 0, v8Verified2xCount = 0, liveBridge2xCount = 0, batchedMultiToolCount = 0;
  let realWorldWebpCount = 0;
  let sumFoldedTokens = 0, sumFlatTokens = 0, sumCompactIrTokens = 0;
  let sumFoldedChars = 0, sumFlatChars = 0, sumCompactIrChars = 0;

  const initTokArr = [], ctxTokArr = [], maxTurnTokArr = [];

  for (const row of rows) {
    if (seenIds.has(row.id)) duplicateIds.push(row.id);
    seenIds.add(row.id);
    families.add(row.family);

    if (realExec.ids.has(row.id)) overlapsRealExec.task_id.push(row.id);
    if (realExec.families.has(row.family)) overlapsRealExec.family.push(row.family);
    if (realExec.sourceHashes.has(row.sourceHash)) overlapsRealExec.sourceHash.push(row.sourceHash);
    if (realExec.splitComponents.has(row.split_component)) overlapsRealExec.split_component.push(row.split_component);
    const orig = String(row.metadata?.origin ?? '').toLowerCase();
    if (orig && realExec.origins.has(orig)) overlapsRealExec.origin_repo.push(orig);
    if (eval260.ids.has(row.id)) overlapsEval260.task_id.push(row.id);

    const cat = row.metadata?.category;
    if (Object.hasOwn(byCategory, cat)) byCategory[cat]++;
    const fmt = row.task?.format;
    if (Object.hasOwn(byFormat, fmt)) byFormat[fmt]++;
    const okind = row.metadata?.outcomeKind;
    if (Object.hasOwn(byOutcome, okind)) byOutcome[okind]++;
    if (row.metadata?.origin?.includes('webp_codec.wasm')) realWorldWebpCount++;
    if (row.metadata?.hasBatchedMultiToolTurn) batchedMultiToolCount++;

    if (row.pair_id) {
      if (!pairGroups.has(row.pair_id)) pairGroups.set(row.pair_id, []);
      pairGroups.get(row.pair_id).push(row.id);
    }

    const isPre = Array.isArray(row.messages) && row.messages.length > 0 && typeof row.sourceHash === 'string' && row.task && typeof row.task === 'object';
    if (isPre) validPreexported++;
    if (row.metadata?.v8Verified2x && row.metadata?.traceAudit?.replayVerified) v8Verified2xCount++;
    if (row.metadata?.liveBridgeReplay1?.success && row.metadata?.liveBridgeReplay2?.success) liveBridge2xCount++;

    const it = row.metadata.initialPromptTokens;
    const ct = row.metadata.totalContextTokens;
    const mt = row.metadata.maxTurnTokens;
    initTokArr.push(it);
    ctxTokArr.push(ct);
    maxTurnTokArr.push(mt);
    if (it <= MAX_INITIAL_PROMPT_TOKENS) withinPromptBudget++;
    if (ct <= MAX_CONTEXT_TOKENS) withinContextBudget++;
    if (mt <= MAX_TURN_TOKENS) withinTurnBudget++;

    const tc = row.metadata.tokenComparison;
    sumFoldedTokens += tc.foldedTokens;
    sumFlatTokens += tc.flatTokens;
    sumCompactIrTokens += tc.compactIrTokens;
    sumFoldedChars += tc.foldedChars;
    sumFlatChars += tc.flatChars;
    sumCompactIrChars += tc.compactIrChars;
  }

  let completePairs = 0;
  for (const [pid, ids] of pairGroups.entries()) {
    if (ids.length === 2) {
      completePairs++;
      const kind = pid.split(':')[1] ?? 'unknown';
      pairKinds[kind] = (pairKinds[kind] ?? 0) + 1;
    }
  }

  const uniqueFolded = moduleTokenStats.reduce((s, m) => s + m.foldedTokens, 0);
  const uniqueFlat = moduleTokenStats.reduce((s, m) => s + m.flatTokens, 0);
  const uniqueCompactIr = moduleTokenStats.reduce((s, m) => s + m.compactIrTokens, 0);

  const zeroLeakagePassed =
    overlapsRealExec.task_id.length === 0 &&
    overlapsRealExec.family.length === 0 &&
    overlapsRealExec.sourceHash.length === 0 &&
    overlapsRealExec.split_component.length === 0 &&
    overlapsRealExec.origin_repo.length === 0 &&
    overlapsEval260.task_id.length === 0;

  const audit = {
    schema: 'wave8-wasm-audit/1',
    generated_at: new Date().toISOString(),
    totals: {
      tasks: rows.length,
      errors: errors.length,
      duplicate_ids: duplicateIds.length,
      distinct_families: families.size,
      distinct_wasm_modules: moduleTokenStats.length,
      by_category: byCategory,
      by_format: byFormat,
      format_ratio: {
        flat_wat: rows.length ? Math.round((byFormat['flat-wat'] / rows.length) * 1000) / 1000 : 0,
        compact_ir: rows.length ? Math.round((byFormat['compact-ir'] / rows.length) * 1000) / 1000 : 0,
      },
      by_outcome: byOutcome,
      real_world_webp_tasks: realWorldWebpCount,
      batched_multi_tool_tasks: batchedMultiToolCount,
      counterfactual_pairs_complete: completePairs,
      counterfactual_pair_tasks: rows.filter(r => Boolean(r.pair_id)).length,
      counterfactual_pair_kinds: Object.fromEntries(Object.entries(pairKinds).sort((a, b) => b[1] - a[1])),
    },
    token_compression: {
      unique_modules: {
        count: moduleTokenStats.length,
        folded_wat_tokens: uniqueFolded,
        flat_wat_tokens: uniqueFlat,
        compact_ir_tokens: uniqueCompactIr,
        flat_savings_vs_folded: uniqueFolded ? Math.round((1 - uniqueFlat / uniqueFolded) * 1000) / 1000 : 0,
        compact_ir_savings_vs_folded: uniqueFolded ? Math.round((1 - uniqueCompactIr / uniqueFolded) * 1000) / 1000 : 0,
        compact_ir_savings_vs_flat: uniqueFlat ? Math.round((1 - uniqueCompactIr / uniqueFlat) * 1000) / 1000 : 0,
      },
      dataset_weighted: {
        folded_wat_tokens: sumFoldedTokens,
        flat_wat_tokens: sumFlatTokens,
        compact_ir_tokens: sumCompactIrTokens,
        folded_wat_chars: sumFoldedChars,
        flat_wat_chars: sumFlatChars,
        compact_ir_chars: sumCompactIrChars,
        flat_savings_vs_folded: sumFoldedTokens ? Math.round((1 - sumFlatTokens / sumFoldedTokens) * 1000) / 1000 : 0,
        compact_ir_savings_vs_folded: sumFoldedTokens ? Math.round((1 - sumCompactIrTokens / sumFoldedTokens) * 1000) / 1000 : 0,
        compact_ir_savings_vs_flat: sumFlatTokens ? Math.round((1 - sumCompactIrTokens / sumFlatTokens) * 1000) / 1000 : 0,
      },
      per_module: moduleTokenStats,
    },
    distributions: {
      initial_prompt_tokens: statsOf(initTokArr),
      total_context_tokens: statsOf(ctxTokArr),
      max_turn_tokens: statsOf(maxTurnTokArr),
    },
    checks: {
      quotas: {
        passed:
          rows.length >= 220 &&
          families.size >= 35 &&
          byCategory.numeric_bitwise_trap >= 60 &&
          byCategory.linear_memory_buffers >= 70 &&
          byCategory.multifunc_tables_realworld >= 50 &&
          byCategory.effectful_host_wasi >= 40 &&
          completePairs >= 70 &&
          errors.length === 0,
        targets: {
          tasks: 220,
          distinct_families: 35,
          numeric_bitwise_trap: 60,
          linear_memory_buffers: 70,
          multifunc_tables_realworld: 50,
          effectful_host_wasi: 40,
          counterfactual_pairs_complete: 70,
        },
      },
      zero_leakage_5axis: {
        passed: zeroLeakagePassed,
        reference_sizes: {
          realexecbench_ids: realExec.ids.size,
          realexecbench_families: realExec.families.size,
          realexecbench_sourceHashes: realExec.sourceHashes.size,
          realexecbench_splitComponents: realExec.splitComponents.size,
          realexecbench_origins: realExec.origins.size,
          eval_manifest_260_ids: eval260.ids.size,
        },
        overlap_counts: {
          realexec_task_id: overlapsRealExec.task_id.length,
          realexec_family: overlapsRealExec.family.length,
          realexec_sourceHash: overlapsRealExec.sourceHash.length,
          realexec_split_component: overlapsRealExec.split_component.length,
          realexec_origin_repo: overlapsRealExec.origin_repo.length,
          eval260_task_id: overlapsEval260.task_id.length,
        },
      },
      preexported_schema: {
        passed: validPreexported === rows.length && duplicateIds.length === 0,
        valid_rows: validPreexported,
        total_rows: rows.length,
      },
      v8_2x_and_live_bridge_2x: {
        passed: v8Verified2xCount === rows.length && liveBridge2xCount === rows.length,
        v8_verified_2x_rows: v8Verified2xCount,
        live_bridge_2x_rows: liveBridge2xCount,
        total_rows: rows.length,
      },
      token_bounds: {
        passed: withinPromptBudget === rows.length && withinContextBudget === rows.length && withinTurnBudget === rows.length,
        limits: {
          initialPromptTokens: MAX_INITIAL_PROMPT_TOKENS,
          totalContextTokens: MAX_CONTEXT_TOKENS,
          maxTurnTokens: MAX_TURN_TOKENS,
        },
        within_prompt_budget: withinPromptBudget,
        within_context_budget: withinContextBudget,
        within_turn_budget: withinTurnBudget,
      },
    },
    families: [...families].sort(),
  };

  const tasksPath = join(outputDir, 'tasks.jsonl');
  const auditPath = join(outputDir, 'audit.json');
  writeFileSync(tasksPath, rows.map(r => JSON.stringify(r)).join('\n') + '\n', 'utf8');
  writeFileSync(auditPath, JSON.stringify(audit, null, 2) + '\n', 'utf8');
  if (errors.length) {
    writeFileSync(join(outputDir, 'errors.jsonl'), errors.map(e => JSON.stringify(e)).join('\n') + '\n', 'utf8');
  }

  if (copyDir && copyDir !== outputDir) {
    mkdirSync(copyDir, {recursive: true});
    copyFileSync(tasksPath, join(copyDir, 'tasks.jsonl'));
    copyFileSync(auditPath, join(copyDir, 'audit.json'));
  }

  console.log(JSON.stringify({
    tasksPath,
    auditPath,
    copiedTo: copyDir && copyDir !== outputDir ? copyDir : null,
    totals: audit.totals,
    token_compression: {
      unique_modules: audit.token_compression.unique_modules,
      dataset_weighted: audit.token_compression.dataset_weighted,
    },
    distributions: audit.distributions,
    checks: audit.checks,
  }, null, 2));

  const allPassed = Object.values(audit.checks).every(c => c.passed);
  if (!allPassed) {
    console.error('[wave8-wasm] AUDIT FAILED: one or more checks failed!');
    process.exitCode = 1;
  }
}

if (process.argv[1] && resolve(process.argv[1]) === __filename) {
  main().catch(err => {
    console.error(err);
    process.exitCode = 1;
  });
}
