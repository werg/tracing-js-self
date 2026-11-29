#!/usr/bin/env node
/**
 * Wave 12A — Track A: Hard Linear-Memory, Byte-Diff & `compact-ir` WebAssembly Builder
 *
 * Directly targets PolyglotExecBench v1 WASM bottlenecks (`memory-diff-mismatch`,
 * `compact-ir` execution, and multi-round loop state tracking):
 *   - >= 85 verified tasks (target ~104) across 26 brand-new families (`wave12a-wasm-*`)
 *   - >= 55% lossless `compact-ir`, ~40% `flat-wat` (including cross-format equivalence pairs)
 *   - >= 32 counterfactual causal pairs (semantic, memory-diff, round-count, world-flip, format-equiv)
 *   - Real compiled OSS C/Rust->WASM functions (undici llhttp.wasm + Mozilla source-map mappings.wasm)
 *   - Effectful WASI / host-import linear-memory tasks with batched commutative parallel reads
 *   - 100% 2x native V8 WebAssembly.Instance parity + 2x live JS bridge replay (concurrency <= 3)
 */
import {execFileSync, spawn} from 'node:child_process';
import {createHash} from 'node:crypto';
import {existsSync, mkdirSync, writeFileSync} from 'node:fs';
import {dirname, join, resolve} from 'node:path';
import {createInterface} from 'node:readline';
import {fileURLToPath} from 'node:url';
import {parseArgs} from 'node:util';
import {
  compileAndVerifyWasmFormats,
  exportWasmExample,
} from '../src/training/tinker-wasm.js';

const __filename = fileURLToPath(import.meta.url);
const __dirname = dirname(__filename);
const REPO = resolve(__dirname, '..');

const DEFAULT_OUTPUT_DIR = resolve(REPO, 'runs/wave12a-oss-polyglot-wasm');
const LLHTTP_WASM_PATH = '/usr/share/antigravity/resources/app/node_modules/@connectrpc/connect-node/node_modules/undici/lib/llhttp/llhttp.wasm';
const MAPPINGS_WASM_PATH = '/usr/local/lib/node_modules/tsdx/node_modules/v8-to-istanbul/node_modules/source-map/lib/mappings.wasm';

const sha256 = v => createHash('sha256').update(typeof v === 'string' ? v : JSON.stringify(v)).digest('hex');

function i32ArrayHex(nums) {
  const buf = Buffer.alloc(nums.length * 4);
  for (let i = 0; i < nums.length; i++) buf.writeInt32LE(nums[i] | 0, i * 4);
  return buf.toString('hex');
}

function u32ArrayHex(nums) {
  const buf = Buffer.alloc(nums.length * 4);
  for (let i = 0; i < nums.length; i++) buf.writeUInt32LE(nums[i] >>> 0, i * 4);
  return buf.toString('hex');
}

function u16ArrayHex(nums) {
  const buf = Buffer.alloc(nums.length * 2);
  for (let i = 0; i < nums.length; i++) buf.writeUInt16LE(nums[i] & 0xffff, i * 2);
  return buf.toString('hex');
}

function u8ArrayHex(bytes) {
  return Buffer.from(bytes.map(b => b & 0xff)).toString('hex');
}

function utf8Hex(str) {
  return Buffer.from(str, 'utf8').toString('hex');
}

function loadOssWasmFunction(wasmPath, funcId, exportName) {
  if (!existsSync(wasmPath)) return null;
  try {
    const wat = execFileSync('wasm2wat', [wasmPath], {maxBuffer: 32 * 1024 * 1024}).toString('utf8');
    const lines = wat.split(/\r?\n/);
    const start = lines.findIndex(l => l.startsWith(`  (func (;${funcId};)`));
    if (start < 0) return null;
    let end = start + 1;
    while (end < lines.length && !/^  \((func|table|memory|global|export|elem|data|type|import)/.test(lines[end]) && lines[end] !== ')') {
      end++;
    }
    const raw = lines.slice(start, end).join('\n');
    const patched = raw.replace(/\(func \(;\d+;\) \(type \d+\)/, `(func (export "${exportName}")`);
    return `(module\n  (memory (export "memory") 1)\n${patched}\n)`;
  } catch {
    return null;
  }
}

export function buildWave12aWasmCatalog() {
  const specs = [];
  let seq = 0;
  let pairSeq = 0;

  const add = (spec) => {
    specs.push({
      ...spec,
      id: spec.id ?? `wave12a-wasm-${spec.family.replace(/^wave12a-wasm-/, '')}-${String(++seq).padStart(3, '0')}`,
    });
  };

  const addPair = (pairKind, a, b) => {
    const pairId = `wave12a-wasm-pair:${pairKind}:${String(++pairSeq).padStart(3, '0')}`;
    add({...a, pair_id: pairId, pair_role: 'base', pair_kind: pairKind});
    add({...b, pair_id: pairId, pair_role: 'counterfactual', pair_kind: pairKind});
  };

  // =========================================================================
  // 1. Little-endian packed struct writes (i32.store / i32.store16 / i32.store8)
  // =========================================================================
  const watPackedStruct = `(module
    (memory (export "memory") 1)
    (func (export "pack_header") (param $base i32) (param $magic i32) (param $flags i32) (param $ver i32) (param $len i32) (result i32)
      (i32.store (local.get $base) (local.get $magic))
      (i32.store16 offset=4 (local.get $base) (local.get $flags))
      (i32.store8 offset=6 (local.get $base) (local.get $ver))
      (i32.store8 offset=7 (local.get $base) (i32.xor (local.get $ver) (i32.and (local.get $flags) (i32.const 255))))
      (i32.store offset=8 (local.get $base) (local.get $len))
      (i32.load offset=4 (local.get $base))))`;
  const watPackedStructShift = `(module
    (memory (export "memory") 1)
    (func (export "pack_header") (param $base i32) (param $magic i32) (param $flags i32) (param $ver i32) (param $len i32) (result i32)
      (i32.store (local.get $base) (local.get $magic))
      (i32.store16 offset=4 (local.get $base) (local.get $flags))
      (i32.store8 offset=5 (local.get $base) (local.get $ver))
      (i32.store8 offset=7 (local.get $base) (i32.xor (local.get $ver) (i32.and (local.get $flags) (i32.const 255))))
      (i32.store offset=8 (local.get $base) (local.get $len))
      (i32.load offset=4 (local.get $base))))`;
  addPair('struct-offset-overlap',
    {category: 'linear_memory_stores', family: 'wave12a-wasm-le-packed-struct', wat: watPackedStruct, entry: 'pack_header', args: [32, 0x12345678, 0xabcd, 7, 1025], format: 'compact-ir'},
    {category: 'linear_memory_stores', family: 'wave12a-wasm-le-packed-struct', wat: watPackedStructShift, entry: 'pack_header', args: [32, 0x12345678, 0xabcd, 7, 1025], format: 'compact-ir'});
  addPair('format-equivalence',
    {category: 'linear_memory_stores', family: 'wave12a-wasm-le-packed-struct', wat: watPackedStruct, entry: 'pack_header', args: [64, 0x0badf00d, 0x35f1, 19, 4096], format: 'flat-wat',
      initialMemory: [{offset: 64, hex: 'ff'.repeat(16)}]},
    {category: 'linear_memory_stores', family: 'wave12a-wasm-le-packed-struct', wat: watPackedStruct, entry: 'pack_header', args: [64, 0x0badf00d, 0x35f1, 19, 4096], format: 'compact-ir',
      initialMemory: [{offset: 64, hex: 'ff'.repeat(16)}]});

  // =========================================================================
  // 2. 64-bit i64.load / i64.store endian swap & half-word patch
  // =========================================================================
  const watI64Endian = `(module
    (memory (export "memory") 1)
    (func (export "bswap64_inplace") (param $ptr i32) (param $xorByte i32) (result i64)
      (local $v i64) (local $out i64) (local $i i32)
      (local.set $v (i64.load (local.get $ptr)))
      (local.set $out (i64.const 0))
      (local.set $i (i32.const 0))
      (loop $L
        (local.set $out
          (i64.or
            (i64.shl (local.get $out) (i64.const 8))
            (i64.and (local.get $v) (i64.const 255))))
        (local.set $v (i64.shr_u (local.get $v) (i64.const 8)))
        (local.set $i (i32.add (local.get $i) (i32.const 1)))
        (br_if $L (i32.lt_u (local.get $i) (i32.const 8))))
      (i64.store (local.get $ptr) (local.get $out))
      (i32.store8 offset=7 (local.get $ptr) (i32.xor (i32.load8_u offset=7 (local.get $ptr)) (local.get $xorByte)))
      (i64.load (local.get $ptr))))`;
  addPair('i64-endian-xor-patch',
    {category: 'linear_memory_stores', family: 'wave12a-wasm-i64-endian-swap', wat: watI64Endian, entry: 'bswap64_inplace', args: [16, 0x00], format: 'flat-wat',
      initialMemory: [{offset: 16, hex: '0123456789abcdef'}]},
    {category: 'linear_memory_stores', family: 'wave12a-wasm-i64-endian-swap', wat: watI64Endian, entry: 'bswap64_inplace', args: [16, 0x5a], format: 'flat-wat',
      initialMemory: [{offset: 16, hex: '0123456789abcdef'}]});
  add({category: 'linear_memory_stores', family: 'wave12a-wasm-i64-endian-swap', wat: watI64Endian, entry: 'bswap64_inplace', args: [48, 0xff], format: 'compact-ir',
    initialMemory: [{offset: 48, hex: 'deadbeefcafe1122'}]});

  // =========================================================================
  // 3. Overlapping memory.copy (memmove forward vs backward) + memory.fill
  // =========================================================================
  const watMemCopyOverlap = `(module
    (memory (export "memory") 1)
    (func (export "shift_and_pad") (param $dst i32) (param $src i32) (param $len i32) (param $padPtr i32) (param $padLen i32) (param $fill i32) (result i32)
      (memory.copy (local.get $dst) (local.get $src) (local.get $len))
      (memory.fill (local.get $padPtr) (local.get $fill) (local.get $padLen))
      (i32.add (i32.load8_u (local.get $dst)) (i32.load8_u (i32.add (local.get $dst) (i32.sub (local.get $len) (i32.const 1)))))))`;
  addPair('memcopy-overlap-direction',
    {category: 'bulk_memory_ops', family: 'wave12a-wasm-memcopy-overlap', wat: watMemCopyOverlap, entry: 'shift_and_pad', args: [18, 16, 6, 16, 2, 0xaa], format: 'compact-ir',
      initialMemory: [{offset: 16, hex: '1020304050607080'}]},
    {category: 'bulk_memory_ops', family: 'wave12a-wasm-memcopy-overlap', wat: watMemCopyOverlap, entry: 'shift_and_pad', args: [14, 16, 6, 20, 2, 0xaa], format: 'compact-ir',
      initialMemory: [{offset: 16, hex: '1020304050607080'}]});
  addPair('format-equivalence',
    {category: 'bulk_memory_ops', family: 'wave12a-wasm-memcopy-overlap', wat: watMemCopyOverlap, entry: 'shift_and_pad', args: [35, 32, 5, 32, 3, 0x55], format: 'flat-wat',
      initialMemory: [{offset: 32, hex: '0102030405060708'}]},
    {category: 'bulk_memory_ops', family: 'wave12a-wasm-memcopy-overlap', wat: watMemCopyOverlap, entry: 'shift_and_pad', args: [35, 32, 5, 32, 3, 0x55], format: 'compact-ir',
      initialMemory: [{offset: 32, hex: '0102030405060708'}]});

  // =========================================================================
  // 4. Multi-region memory.fill + i32.store16 coalesced vs split memoryDiffs
  // =========================================================================
  const watMemFillStripe = `(module
    (memory (export "memory") 1)
    (func (export "paint_stripes") (param $base i32) (param $gap i32) (param $tag i32) (result i32)
      (memory.fill (local.get $base) (i32.const 0x33) (i32.const 4))
      (memory.fill (i32.add (local.get $base) (i32.add (i32.const 4) (local.get $gap))) (i32.const 0x77) (i32.const 4))
      (i32.store16 (i32.add (local.get $base) (i32.const 2)) (local.get $tag))
      (i32.load (local.get $base))))`;
  addPair('diff-coalesce-vs-gap',
    {category: 'bulk_memory_ops', family: 'wave12a-wasm-memfill-stripe', wat: watMemFillStripe, entry: 'paint_stripes', args: [128, 0, 0x9988], format: 'compact-ir'},
    {category: 'bulk_memory_ops', family: 'wave12a-wasm-memfill-stripe', wat: watMemFillStripe, entry: 'paint_stripes', args: [128, 2, 0x9988], format: 'compact-ir'});
  add({category: 'bulk_memory_ops', family: 'wave12a-wasm-memfill-stripe', wat: watMemFillStripe, entry: 'paint_stripes', args: [160, 1, 0x4211], format: 'flat-wat',
    initialMemory: [{offset: 160, hex: '00000000aa00000000'}]});

  // =========================================================================
  // 5. UTF-8 Codepoint Encoder (1-byte / 2-byte / 3-byte linear-memory writer)
  // =========================================================================
  const watUtf8Encode = `(module
    (memory (export "memory") 1)
    (func (export "encode_utf8_pair") (param $out i32) (param $cp1 i32) (param $cp2 i32) (result i32)
      (local $p i32) (local $k i32) (local $cp i32)
      (local.set $p (local.get $out))
      (local.set $k (i32.const 0))
      (loop $L
        (local.set $cp (select (local.get $cp1) (local.get $cp2) (i32.eqz (local.get $k))))
        (if (i32.le_u (local.get $cp) (i32.const 0x7f))
          (then
            (i32.store8 (local.get $p) (local.get $cp))
            (local.set $p (i32.add (local.get $p) (i32.const 1))))
          (else
            (if (i32.le_u (local.get $cp) (i32.const 0x7ff))
              (then
                (i32.store8 (local.get $p) (i32.or (i32.const 0xc0) (i32.shr_u (local.get $cp) (i32.const 6))))
                (i32.store8 offset=1 (local.get $p) (i32.or (i32.const 0x80) (i32.and (local.get $cp) (i32.const 0x3f))))
                (local.set $p (i32.add (local.get $p) (i32.const 2))))
              (else
                (i32.store8 (local.get $p) (i32.or (i32.const 0xe0) (i32.shr_u (local.get $cp) (i32.const 12))))
                (i32.store8 offset=1 (local.get $p) (i32.or (i32.const 0x80) (i32.and (i32.shr_u (local.get $cp) (i32.const 6)) (i32.const 0x3f))))
                (i32.store8 offset=2 (local.get $p) (i32.or (i32.const 0x80) (i32.and (local.get $cp) (i32.const 0x3f))))
                (local.set $p (i32.add (local.get $p) (i32.const 3)))))))
        (local.set $k (i32.add (local.get $k) (i32.const 1)))
        (br_if $L (i32.lt_u (local.get $k) (i32.const 2))))
      (i32.sub (local.get $p) (local.get $out))))`;
  addPair('utf8-2byte-vs-3byte-boundary',
    {category: 'codecs_wire_protocols', family: 'wave12a-wasm-utf8-codec', wat: watUtf8Encode, entry: 'encode_utf8_pair', args: [64, 0x00e9, 0x07ff], format: 'compact-ir'},
    {category: 'codecs_wire_protocols', family: 'wave12a-wasm-utf8-codec', wat: watUtf8Encode, entry: 'encode_utf8_pair', args: [64, 0x00e9, 0x0800], format: 'compact-ir'});
  addPair('format-equivalence',
    {category: 'codecs_wire_protocols', family: 'wave12a-wasm-utf8-codec', wat: watUtf8Encode, entry: 'encode_utf8_pair', args: [96, 0x41, 0x20ac], format: 'flat-wat'},
    {category: 'codecs_wire_protocols', family: 'wave12a-wasm-utf8-codec', wat: watUtf8Encode, entry: 'encode_utf8_pair', args: [96, 0x41, 0x20ac], format: 'compact-ir'});

  // =========================================================================
  // 6. Base64 Encoder with '=' padding from data-segment lookup table
  // =========================================================================
  const watBase64 = `(module
    (memory (export "memory") 1)
    (data (i32.const 0) "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/")
    (func (export "b64_encode") (param $in i32) (param $len i32) (param $out i32) (result i32)
      (local $i i32) (local $o i32) (local $b0 i32) (local $b1 i32) (local $b2 i32) (local $rem i32)
      (local.set $i (i32.const 0))
      (local.set $o (local.get $out))
      (block $done
        (loop $L
          (br_if $done (i32.ge_u (local.get $i) (local.get $len)))
          (local.set $rem (i32.sub (local.get $len) (local.get $i)))
          (local.set $b0 (i32.load8_u (i32.add (local.get $in) (local.get $i))))
          (local.set $b1 (if (result i32) (i32.gt_u (local.get $rem) (i32.const 1))
            (then (i32.load8_u (i32.add (local.get $in) (i32.add (local.get $i) (i32.const 1)))))
            (else (i32.const 0))))
          (local.set $b2 (if (result i32) (i32.gt_u (local.get $rem) (i32.const 2))
            (then (i32.load8_u (i32.add (local.get $in) (i32.add (local.get $i) (i32.const 2)))))
            (else (i32.const 0))))
          (i32.store8 (local.get $o) (i32.load8_u (i32.shr_u (local.get $b0) (i32.const 2))))
          (i32.store8 offset=1 (local.get $o)
            (i32.load8_u (i32.or (i32.shl (i32.and (local.get $b0) (i32.const 3)) (i32.const 4)) (i32.shr_u (local.get $b1) (i32.const 4)))))
          (i32.store8 offset=2 (local.get $o)
            (if (result i32) (i32.gt_u (local.get $rem) (i32.const 1))
              (then (i32.load8_u (i32.or (i32.shl (i32.and (local.get $b1) (i32.const 15)) (i32.const 2)) (i32.shr_u (local.get $b2) (i32.const 6)))))
              (else (i32.const 61))))
          (i32.store8 offset=3 (local.get $o)
            (if (result i32) (i32.gt_u (local.get $rem) (i32.const 2))
              (then (i32.load8_u (i32.and (local.get $b2) (i32.const 63))))
              (else (i32.const 61))))
          (local.set $i (i32.add (local.get $i) (i32.const 3)))
          (local.set $o (i32.add (local.get $o) (i32.const 4)))
          (br $L)))
      (i32.sub (local.get $o) (local.get $out))))`;
  addPair('b64-padding-1-vs-2',
    {category: 'codecs_wire_protocols', family: 'wave12a-wasm-base64-encode', wat: watBase64, entry: 'b64_encode', args: [128, 4, 160], format: 'compact-ir',
      initialMemory: [{offset: 128, hex: utf8Hex('WASM!')}]},
    {category: 'codecs_wire_protocols', family: 'wave12a-wasm-base64-encode', wat: watBase64, entry: 'b64_encode', args: [128, 5, 160], format: 'compact-ir',
      initialMemory: [{offset: 128, hex: utf8Hex('WASM!')}]});
  add({category: 'codecs_wire_protocols', family: 'wave12a-wasm-base64-encode', wat: watBase64, entry: 'b64_encode', args: [128, 3, 160], format: 'flat-wat',
    initialMemory: [{offset: 128, hex: 'ff00aa'}]});

  // =========================================================================
  // 7. Hex Nibble Encoder (uppercase vs lowercase table) + checksum byte
  // =========================================================================
  const watHexCodec = `(module
    (memory (export "memory") 1)
    (data (i32.const 0) "0123456789abcdef0123456789ABCDEF")
    (func (export "hex_encode") (param $in i32) (param $len i32) (param $out i32) (param $upper i32) (result i32)
      (local $i i32) (local $tbl i32) (local $b i32) (local $xsum i32)
      (local.set $tbl (select (i32.const 16) (i32.const 0) (local.get $upper)))
      (local.set $i (i32.const 0))
      (local.set $xsum (i32.const 0))
      (block $done
        (loop $L
          (br_if $done (i32.ge_u (local.get $i) (local.get $len)))
          (local.set $b (i32.load8_u (i32.add (local.get $in) (local.get $i))))
          (local.set $xsum (i32.xor (local.get $xsum) (local.get $b)))
          (i32.store8 (i32.add (local.get $out) (i32.shl (local.get $i) (i32.const 1)))
            (i32.load8_u (i32.add (local.get $tbl) (i32.shr_u (local.get $b) (i32.const 4)))))
          (i32.store8 (i32.add (local.get $out) (i32.add (i32.shl (local.get $i) (i32.const 1)) (i32.const 1)))
            (i32.load8_u (i32.add (local.get $tbl) (i32.and (local.get $b) (i32.const 15)))))
          (local.set $i (i32.add (local.get $i) (i32.const 1)))
          (br $L)))
      (i32.store8 (i32.add (local.get $out) (i32.shl (local.get $len) (i32.const 1))) (local.get $xsum))
      (local.get $xsum)))`;
  addPair('hex-case-flip',
    {category: 'codecs_wire_protocols', family: 'wave12a-wasm-hex-encode-decode', wat: watHexCodec, entry: 'hex_encode', args: [64, 4, 96, 0], format: 'flat-wat',
      initialMemory: [{offset: 64, hex: 'de09af4c'}]},
    {category: 'codecs_wire_protocols', family: 'wave12a-wasm-hex-encode-decode', wat: watHexCodec, entry: 'hex_encode', args: [64, 4, 96, 1], format: 'flat-wat',
      initialMemory: [{offset: 64, hex: 'de09af4c'}]});
  add({category: 'codecs_wire_protocols', family: 'wave12a-wasm-hex-encode-decode', wat: watHexCodec, entry: 'hex_encode', args: [64, 5, 96, 1], format: 'compact-ir',
    initialMemory: [{offset: 64, hex: '1b2c3d4e5f'}]});

  // =========================================================================
  // 8. Run-Length Encoding (RLE) Compressor writing (count, byte) pairs
  // =========================================================================
  const watRleCompress = `(module
    (memory (export "memory") 1)
    (func (export "rle_pack") (param $in i32) (param $len i32) (param $out i32) (param $maxRun i32) (result i32)
      (local $i i32) (local $o i32) (local $b i32) (local $run i32)
      (local.set $i (i32.const 0))
      (local.set $o (local.get $out))
      (block $done
        (loop $outer
          (br_if $done (i32.ge_u (local.get $i) (local.get $len)))
          (local.set $b (i32.load8_u (i32.add (local.get $in) (local.get $i))))
          (local.set $run (i32.const 1))
          (local.set $i (i32.add (local.get $i) (i32.const 1)))
          (block $endrun
            (loop $inner
              (br_if $endrun (i32.ge_u (local.get $i) (local.get $len)))
              (br_if $endrun (i32.ge_u (local.get $run) (local.get $maxRun)))
              (br_if $endrun (i32.ne (i32.load8_u (i32.add (local.get $in) (local.get $i))) (local.get $b)))
              (local.set $run (i32.add (local.get $run) (i32.const 1)))
              (local.set $i (i32.add (local.get $i) (i32.const 1)))
              (br $inner)))
          (i32.store8 (local.get $o) (local.get $run))
          (i32.store8 offset=1 (local.get $o) (local.get $b))
          (local.set $o (i32.add (local.get $o) (i32.const 2)))
          (br $outer)))
      (i32.sub (local.get $o) (local.get $out))))`;
  addPair('rle-maxrun-split',
    {category: 'codecs_wire_protocols', family: 'wave12a-wasm-rle-compress', wat: watRleCompress, entry: 'rle_pack', args: [32, 9, 64, 4], format: 'compact-ir',
      initialMemory: [{offset: 32, hex: 'aaaaaaaabbcccc0101'}]},
    {category: 'codecs_wire_protocols', family: 'wave12a-wasm-rle-compress', wat: watRleCompress, entry: 'rle_pack', args: [32, 9, 64, 2], format: 'compact-ir',
      initialMemory: [{offset: 32, hex: 'aaaaaaaabbcccc0101'}]});
  addPair('format-equivalence',
    {category: 'codecs_wire_protocols', family: 'wave12a-wasm-rle-compress', wat: watRleCompress, entry: 'rle_pack', args: [32, 8, 80, 5], format: 'flat-wat',
      initialMemory: [{offset: 32, hex: '1111112233333333'}]},
    {category: 'codecs_wire_protocols', family: 'wave12a-wasm-rle-compress', wat: watRleCompress, entry: 'rle_pack', args: [32, 8, 80, 5], format: 'compact-ir',
      initialMemory: [{offset: 32, hex: '1111112233333333'}]});

  // =========================================================================
  // 9. Mini LZ77 Overlapping Back-Reference Decoder (dist < len repeat!)
  // =========================================================================
  const watLzBackref = `(module
    (memory (export "memory") 1)
    ;; Tokens at $in: tag=0 => (0, len, lit bytes...); tag=1 => (1, dist, matchLen); tag=0xff => end
    (func (export "lz_decode") (param $in i32) (param $out i32) (result i32)
      (local $p i32) (local $o i32) (local $tag i32) (local $a i32) (local $b i32) (local $k i32)
      (local.set $p (local.get $in))
      (local.set $o (local.get $out))
      (block $done
        (loop $L
          (local.set $tag (i32.load8_u (local.get $p)))
          (local.set $p (i32.add (local.get $p) (i32.const 1)))
          (br_if $done (i32.eq (local.get $tag) (i32.const 255)))
          (if (i32.eqz (local.get $tag))
            (then
              (local.set $a (i32.load8_u (local.get $p)))
              (local.set $p (i32.add (local.get $p) (i32.const 1)))
              (memory.copy (local.get $o) (local.get $p) (local.get $a))
              (local.set $p (i32.add (local.get $p) (local.get $a)))
              (local.set $o (i32.add (local.get $o) (local.get $a))))
            (else
              (local.set $a (i32.load8_u (local.get $p)))
              (local.set $b (i32.load8_u offset=1 (local.get $p)))
              (local.set $p (i32.add (local.get $p) (i32.const 2)))
              (local.set $k (i32.const 0))
              (block $mdone
                (loop $M
                  (br_if $mdone (i32.ge_u (local.get $k) (local.get $b)))
                  (i32.store8 (local.get $o) (i32.load8_u (i32.sub (local.get $o) (local.get $a))))
                  (local.set $o (i32.add (local.get $o) (i32.const 1)))
                  (local.set $k (i32.add (local.get $k) (i32.const 1)))
                  (br $M)))))
          (br $L)))
      (i32.sub (local.get $o) (local.get $out))))`;
  addPair('lz-overlap-dist-vs-nonoverlap',
    // Literal "AB" (0,2,0x41,0x42), then backref dist=2 len=5 -> "ABABABA", then end 0xff
    {category: 'codecs_wire_protocols', family: 'wave12a-wasm-lz-backref', wat: watLzBackref, entry: 'lz_decode', args: [16, 64], format: 'compact-ir',
      initialMemory: [{offset: 16, hex: u8ArrayHex([0, 2, 0x41, 0x42, 1, 2, 5, 255])}]},
    // Literal "AB", then backref dist=1 len=5 -> "ABBBBBB", then end 0xff
    {category: 'codecs_wire_protocols', family: 'wave12a-wasm-lz-backref', wat: watLzBackref, entry: 'lz_decode', args: [16, 64], format: 'compact-ir',
      initialMemory: [{offset: 16, hex: u8ArrayHex([0, 2, 0x41, 0x42, 1, 1, 5, 255])}]});
  add({category: 'codecs_wire_protocols', family: 'wave12a-wasm-lz-backref', wat: watLzBackref, entry: 'lz_decode', args: [16, 96], format: 'flat-wat',
    initialMemory: [{offset: 16, hex: u8ArrayHex([0, 3, 0x58, 0x59, 0x5a, 1, 3, 4, 0, 1, 0x21, 255])}]});

  // =========================================================================
  // 10. LEB128 Unsigned + ZigZag Signed Varint Encoder into linear memory
  // =========================================================================
  const watLeb128 = `(module
    (memory (export "memory") 1)
    (func $write_uleb (param $p i32) (param $v i32) (result i32)
      (local $b i32)
      (loop $L
        (local.set $b (i32.and (local.get $v) (i32.const 0x7f)))
        (local.set $v (i32.shr_u (local.get $v) (i32.const 7)))
        (if (i32.ne (local.get $v) (i32.const 0))
          (then (local.set $b (i32.or (local.get $b) (i32.const 0x80)))))
        (i32.store8 (local.get $p) (local.get $b))
        (local.set $p (i32.add (local.get $p) (i32.const 1)))
        (br_if $L (i32.ne (local.get $v) (i32.const 0))))
      (local.get $p))
    (func (export "encode_varints") (param $out i32) (param $u i32) (param $s i32) (result i32)
      (local $p i32) (local $zz i32)
      (local.set $p (call $write_uleb (local.get $out) (local.get $u)))
      (local.set $zz (i32.xor (i32.shl (local.get $s) (i32.const 1)) (i32.shr_s (local.get $s) (i32.const 31))))
      (local.set $p (call $write_uleb (local.get $p) (local.get $zz)))
      (i32.sub (local.get $p) (local.get $out))))`;
  addPair('leb128-continuation-boundary',
    {category: 'codecs_wire_protocols', family: 'wave12a-wasm-leb128-varint', wat: watLeb128, entry: 'encode_varints', args: [32, 127, -64], format: 'compact-ir'},
    {category: 'codecs_wire_protocols', family: 'wave12a-wasm-leb128-varint', wat: watLeb128, entry: 'encode_varints', args: [32, 128, -65], format: 'compact-ir'});
  add({category: 'codecs_wire_protocols', family: 'wave12a-wasm-leb128-varint', wat: watLeb128, entry: 'encode_varints', args: [48, 16384, -300], format: 'flat-wat'});

  // =========================================================================
  // 11. Protobuf Wire-Format Field Framer (tag + varint + length-delimited)
  // =========================================================================
  const watProtoWire = `(module
    (memory (export "memory") 1)
    (func (export "frame_proto") (param $out i32) (param $field1 i32) (param $val1 i32) (param $field2 i32) (param $strPtr i32) (param $strLen i32) (result i32)
      (local $p i32) (local $v i32) (local $b i32)
      (local.set $p (local.get $out))
      ;; Field 1: wire type 0 (varint)
      (i32.store8 (local.get $p) (i32.shl (local.get $field1) (i32.const 3)))
      (local.set $p (i32.add (local.get $p) (i32.const 1)))
      (local.set $v (local.get $val1))
      (loop $V
        (local.set $b (i32.and (local.get $v) (i32.const 0x7f)))
        (local.set $v (i32.shr_u (local.get $v) (i32.const 7)))
        (if (local.get $v) (then (local.set $b (i32.or (local.get $b) (i32.const 0x80)))))
        (i32.store8 (local.get $p) (local.get $b))
        (local.set $p (i32.add (local.get $p) (i32.const 1)))
        (br_if $V (local.get $v)))
      ;; Field 2: wire type 2 (length-delimited)
      (i32.store8 (local.get $p) (i32.or (i32.shl (local.get $field2) (i32.const 3)) (i32.const 2)))
      (i32.store8 offset=1 (local.get $p) (local.get $strLen))
      (local.set $p (i32.add (local.get $p) (i32.const 2)))
      (memory.copy (local.get $p) (local.get $strPtr) (local.get $strLen))
      (local.set $p (i32.add (local.get $p) (local.get $strLen)))
      (i32.sub (local.get $p) (local.get $out))))`;
  addPair('protobuf-field-number-varint',
    {category: 'codecs_wire_protocols', family: 'wave12a-wasm-protobuf-wire', wat: watProtoWire, entry: 'frame_proto', args: [64, 1, 150, 2, 16, 4], format: 'compact-ir',
      initialMemory: [{offset: 16, hex: utf8Hex('ping')}]},
    {category: 'codecs_wire_protocols', family: 'wave12a-wasm-protobuf-wire', wat: watProtoWire, entry: 'frame_proto', args: [64, 3, 150, 2, 16, 4], format: 'compact-ir',
      initialMemory: [{offset: 16, hex: utf8Hex('ping')}]});
  add({category: 'codecs_wire_protocols', family: 'wave12a-wasm-protobuf-wire', wat: watProtoWire, entry: 'frame_proto', args: [80, 2, 300, 4, 16, 3], format: 'flat-wat',
    initialMemory: [{offset: 16, hex: utf8Hex('ack')}]});

  // =========================================================================
  // 12. TLV Binary Packet Scanner & In-Place Value Patcher
  // =========================================================================
  const watTlvMut = `(module
    (memory (export "memory") 1)
    ;; Records: [tag:u8, len:u8, payload:len bytes] ... ending with tag=0
    (func (export "patch_tlv") (param $ptr i32) (param $targetTag i32) (param $xorMask i32) (result i32)
      (local $p i32) (local $tag i32) (local $len i32) (local $k i32) (local $patched i32)
      (local.set $p (local.get $ptr))
      (local.set $patched (i32.const 0))
      (block $done
        (loop $L
          (local.set $tag (i32.load8_u (local.get $p)))
          (br_if $done (i32.eqz (local.get $tag)))
          (local.set $len (i32.load8_u offset=1 (local.get $p)))
          (local.set $p (i32.add (local.get $p) (i32.const 2)))
          (if (i32.eq (local.get $tag) (local.get $targetTag))
            (then
              (local.set $k (i32.const 0))
              (block $pdone
                (loop $P
                  (br_if $pdone (i32.ge_u (local.get $k) (local.get $len)))
                  (i32.store8 (i32.add (local.get $p) (local.get $k))
                    (i32.xor (i32.load8_u (i32.add (local.get $p) (local.get $k))) (local.get $xorMask)))
                  (local.set $k (i32.add (local.get $k) (i32.const 1)))
                  (local.set $patched (i32.add (local.get $patched) (i32.const 1)))
                  (br $P)))))
          (local.set $p (i32.add (local.get $p) (local.get $len)))
          (br $L)))
      (local.get $patched)))`;
  const tlvMem = u8ArrayHex([1, 2, 0x10, 0x20, 2, 3, 0xaa, 0xbb, 0xcc, 1, 1, 0x55, 0]);
  addPair('tlv-tag-match-flip',
    {category: 'codecs_wire_protocols', family: 'wave12a-wasm-tlv-packet-mut', wat: watTlvMut, entry: 'patch_tlv', args: [32, 1, 0xff], format: 'flat-wat',
      initialMemory: [{offset: 32, hex: tlvMem}]},
    {category: 'codecs_wire_protocols', family: 'wave12a-wasm-tlv-packet-mut', wat: watTlvMut, entry: 'patch_tlv', args: [32, 2, 0xff], format: 'flat-wat',
      initialMemory: [{offset: 32, hex: tlvMem}]});
  add({category: 'codecs_wire_protocols', family: 'wave12a-wasm-tlv-packet-mut', wat: watTlvMut, entry: 'patch_tlv', args: [32, 3, 0x0f], format: 'compact-ir',
    initialMemory: [{offset: 32, hex: tlvMem}]});

  // =========================================================================
  // 13. In-Place i32 Array Insertion Sort (little-endian memory diffs!)
  // =========================================================================
  const makeInsertSort = (cmpOp) => `(module
    (memory (export "memory") 1)
    (func (export "insertion_sort") (param $base i32) (param $n i32) (result i32)
      (local $i i32) (local $j i32) (local $key i32) (local $swaps i32)
      (local.set $i (i32.const 1))
      (local.set $swaps (i32.const 0))
      (block $done
        (loop $outer
          (br_if $done (i32.ge_s (local.get $i) (local.get $n)))
          (local.set $key (i32.load (i32.add (local.get $base) (i32.shl (local.get $i) (i32.const 2)))))
          (local.set $j (i32.sub (local.get $i) (i32.const 1)))
          (block $id
            (loop $inner
              (br_if $id (i32.lt_s (local.get $j) (i32.const 0)))
              (br_if $id (i32.eqz (${cmpOp} (i32.load (i32.add (local.get $base) (i32.shl (local.get $j) (i32.const 2)))) (local.get $key))))
              (i32.store
                (i32.add (local.get $base) (i32.shl (i32.add (local.get $j) (i32.const 1)) (i32.const 2)))
                (i32.load (i32.add (local.get $base) (i32.shl (local.get $j) (i32.const 2)))))
              (local.set $j (i32.sub (local.get $j) (i32.const 1)))
              (local.set $swaps (i32.add (local.get $swaps) (i32.const 1)))
              (br $inner)))
          (i32.store (i32.add (local.get $base) (i32.shl (i32.add (local.get $j) (i32.const 1)) (i32.const 2))) (local.get $key))
          (local.set $i (i32.add (local.get $i) (i32.const 1)))
          (br $outer)))
      (local.get $swaps)))`;
  const watSortAsc = makeInsertSort('i32.gt_s');
  const watSortDesc = makeInsertSort('i32.lt_s');
  addPair('sort-asc-vs-desc',
    {category: 'inplace_data_structures', family: 'wave12a-wasm-inplace-insertion-sort', wat: watSortAsc, entry: 'insertion_sort', args: [64, 5], format: 'compact-ir',
      initialMemory: [{offset: 64, hex: i32ArrayHex([40, -5, 12, 3, -1])}]},
    {category: 'inplace_data_structures', family: 'wave12a-wasm-inplace-insertion-sort', wat: watSortDesc, entry: 'insertion_sort', args: [64, 5], format: 'compact-ir',
      initialMemory: [{offset: 64, hex: i32ArrayHex([40, -5, 12, 3, -1])}]});
  addPair('format-equivalence',
    {category: 'inplace_data_structures', family: 'wave12a-wasm-inplace-insertion-sort', wat: watSortAsc, entry: 'insertion_sort', args: [32, 4], format: 'flat-wat',
      initialMemory: [{offset: 32, hex: i32ArrayHex([300, 10, 260, -2])}]},
    {category: 'inplace_data_structures', family: 'wave12a-wasm-inplace-insertion-sort', wat: watSortAsc, entry: 'insertion_sort', args: [32, 4], format: 'compact-ir',
      initialMemory: [{offset: 32, hex: i32ArrayHex([300, 10, 260, -2])}]});

  // =========================================================================
  // 14. In-Place 3-Way Dutch National Flag Partition (< pivot, == pivot, > pivot)
  // =========================================================================
  const watDutch = `(module
    (memory (export "memory") 1)
    (func (export "dutch_partition") (param $base i32) (param $n i32) (param $pivot i32) (result i32)
      (local $lo i32) (local $mid i32) (local $hi i32) (local $v i32) (local $tmp i32)
      (local.set $lo (i32.const 0))
      (local.set $mid (i32.const 0))
      (local.set $hi (i32.sub (local.get $n) (i32.const 1)))
      (block $done
        (loop $L
          (br_if $done (i32.gt_s (local.get $mid) (local.get $hi)))
          (local.set $v (i32.load (i32.add (local.get $base) (i32.shl (local.get $mid) (i32.const 2)))))
          (if (i32.lt_s (local.get $v) (local.get $pivot))
            (then
              (local.set $tmp (i32.load (i32.add (local.get $base) (i32.shl (local.get $lo) (i32.const 2)))))
              (i32.store (i32.add (local.get $base) (i32.shl (local.get $lo) (i32.const 2))) (local.get $v))
              (i32.store (i32.add (local.get $base) (i32.shl (local.get $mid) (i32.const 2))) (local.get $tmp))
              (local.set $lo (i32.add (local.get $lo) (i32.const 1)))
              (local.set $mid (i32.add (local.get $mid) (i32.const 1))))
            (else
              (if (i32.gt_s (local.get $v) (local.get $pivot))
                (then
                  (local.set $tmp (i32.load (i32.add (local.get $base) (i32.shl (local.get $hi) (i32.const 2)))))
                  (i32.store (i32.add (local.get $base) (i32.shl (local.get $hi) (i32.const 2))) (local.get $v))
                  (i32.store (i32.add (local.get $base) (i32.shl (local.get $mid) (i32.const 2))) (local.get $tmp))
                  (local.set $hi (i32.sub (local.get $hi) (i32.const 1))))
                (else
                  (local.set $mid (i32.add (local.get $mid) (i32.const 1)))))))
          (br $L)))
      (i32.or (i32.shl (local.get $lo) (i32.const 8)) (local.get $hi))))`;
  addPair('dutch-pivot-shift',
    {category: 'inplace_data_structures', family: 'wave12a-wasm-dutch-partition', wat: watDutch, entry: 'dutch_partition', args: [64, 6, 5], format: 'compact-ir',
      initialMemory: [{offset: 64, hex: i32ArrayHex([8, 5, 2, 9, 5, 1])}]},
    {category: 'inplace_data_structures', family: 'wave12a-wasm-dutch-partition', wat: watDutch, entry: 'dutch_partition', args: [64, 6, 6], format: 'compact-ir',
      initialMemory: [{offset: 64, hex: i32ArrayHex([8, 5, 2, 9, 5, 1])}]});
  add({category: 'inplace_data_structures', family: 'wave12a-wasm-dutch-partition', wat: watDutch, entry: 'dutch_partition', args: [32, 5, 0], format: 'flat-wat',
    initialMemory: [{offset: 32, hex: i32ArrayHex([3, 0, -4, 0, -1])}]});

  // =========================================================================
  // 15. Circular Ring Buffer Push/Pop with Wrap-Around Header in Memory
  // =========================================================================
  const watRingBuf = `(module
    (memory (export "memory") 1)
    ;; Header at $base: [head:i32, tail:i32, cap:i32, count:i32], data bytes at $base+16
    (func (export "ring_push_pop") (param $base i32) (param $inPtr i32) (param $inLen i32) (param $popN i32) (result i32)
      (local $head i32) (local $tail i32) (local $cap i32) (local $cnt i32) (local $i i32) (local $sum i32)
      (local.set $head (i32.load (local.get $base)))
      (local.set $tail (i32.load offset=4 (local.get $base)))
      (local.set $cap (i32.load offset=8 (local.get $base)))
      (local.set $cnt (i32.load offset=12 (local.get $base)))
      (local.set $i (i32.const 0))
      (block $pd
        (loop $P
          (br_if $pd (i32.ge_u (local.get $i) (local.get $inLen)))
          (i32.store8 (i32.add (i32.add (local.get $base) (i32.const 16)) (local.get $tail))
            (i32.load8_u (i32.add (local.get $inPtr) (local.get $i))))
          (local.set $tail (i32.rem_u (i32.add (local.get $tail) (i32.const 1)) (local.get $cap)))
          (if (i32.lt_u (local.get $cnt) (local.get $cap))
            (then (local.set $cnt (i32.add (local.get $cnt) (i32.const 1))))
            (else (local.set $head (local.get $tail))))
          (local.set $i (i32.add (local.get $i) (i32.const 1)))
          (br $P)))
      (local.set $sum (i32.const 0))
      (local.set $i (i32.const 0))
      (block $qd
        (loop $Q
          (br_if $qd (i32.ge_u (local.get $i) (local.get $popN)))
          (br_if $qd (i32.eqz (local.get $cnt)))
          (local.set $sum (i32.add (local.get $sum) (i32.load8_u (i32.add (i32.add (local.get $base) (i32.const 16)) (local.get $head)))))
          (local.set $head (i32.rem_u (i32.add (local.get $head) (i32.const 1)) (local.get $cap)))
          (local.set $cnt (i32.sub (local.get $cnt) (i32.const 1)))
          (local.set $i (i32.add (local.get $i) (i32.const 1)))
          (br $Q)))
      (i32.store (local.get $base) (local.get $head))
      (i32.store offset=4 (local.get $base) (local.get $tail))
      (i32.store offset=12 (local.get $base) (local.get $cnt))
      (local.get $sum)))`;
  addPair('ringbuf-wrap-overwrite-vs-linear',
    {category: 'inplace_data_structures', family: 'wave12a-wasm-ring-buffer', wat: watRingBuf, entry: 'ring_push_pop', args: [64, 16, 4, 2], format: 'compact-ir',
      initialMemory: [
        {offset: 16, hex: u8ArrayHex([10, 20, 30, 40])},
        {offset: 64, hex: i32ArrayHex([0, 2, 6, 2]) + u8ArrayHex([5, 6, 0, 0, 0, 0])},
      ]},
    {category: 'inplace_data_structures', family: 'wave12a-wasm-ring-buffer', wat: watRingBuf, entry: 'ring_push_pop', args: [64, 16, 4, 2], format: 'compact-ir',
      initialMemory: [
        {offset: 16, hex: u8ArrayHex([10, 20, 30, 40])},
        {offset: 64, hex: i32ArrayHex([1, 3, 4, 2]) + u8ArrayHex([0, 5, 6, 0])},
      ]});
  add({category: 'inplace_data_structures', family: 'wave12a-wasm-ring-buffer', wat: watRingBuf, entry: 'ring_push_pop', args: [64, 16, 5, 1], format: 'flat-wat',
    initialMemory: [
      {offset: 16, hex: u8ArrayHex([1, 2, 3, 4, 5])},
      {offset: 64, hex: i32ArrayHex([0, 0, 4, 0]) + '00000000'},
    ]});

  // =========================================================================
  // 16. 256-Bit Linear-Memory Bitmap/Bitset (set/toggle/popcnt/ctz)
  // =========================================================================
  const watBitmap = `(module
    (memory (export "memory") 1)
    (func (export "bitset_ops") (param $base i32) (param $b1 i32) (param $b2 i32) (param $toggleMode i32) (result i32)
      (local $addr1 i32) (local $addr2 i32) (local $mask1 i32) (local $mask2 i32) (local $w i32) (local $pop i32) (local $i i32)
      (local.set $addr1 (i32.add (local.get $base) (i32.shl (i32.shr_u (local.get $b1) (i32.const 5)) (i32.const 2))))
      (local.set $mask1 (i32.shl (i32.const 1) (i32.and (local.get $b1) (i32.const 31))))
      (local.set $w (i32.load (local.get $addr1)))
      (i32.store (local.get $addr1)
        (if (result i32) (local.get $toggleMode)
          (then (i32.xor (local.get $w) (local.get $mask1)))
          (else (i32.or (local.get $w) (local.get $mask1)))))
      (local.set $addr2 (i32.add (local.get $base) (i32.shl (i32.shr_u (local.get $b2) (i32.const 5)) (i32.const 2))))
      (local.set $mask2 (i32.shl (i32.const 1) (i32.and (local.get $b2) (i32.const 31))))
      (i32.store (local.get $addr2) (i32.xor (i32.load (local.get $addr2)) (local.get $mask2)))
      (local.set $pop (i32.const 0))
      (local.set $i (i32.const 0))
      (loop $L
        (local.set $pop (i32.add (local.get $pop) (i32.popcnt (i32.load (i32.add (local.get $base) (i32.shl (local.get $i) (i32.const 2)))))))
        (local.set $i (i32.add (local.get $i) (i32.const 1)))
        (br_if $L (i32.lt_u (local.get $i) (i32.const 4))))
      (i32.add (i32.shl (local.get $pop) (i32.const 8)) (i32.ctz (i32.xor (i32.load (local.get $base)) (i32.const -1))))))`;
  addPair('bitmap-set-vs-toggle',
    {category: 'inplace_data_structures', family: 'wave12a-wasm-bitmap-bitset', wat: watBitmap, entry: 'bitset_ops', args: [64, 3, 35, 0], format: 'flat-wat',
      initialMemory: [{offset: 64, hex: u32ArrayHex([0x0000000f, 0x00000008, 0, 0])}]},
    {category: 'inplace_data_structures', family: 'wave12a-wasm-bitmap-bitset', wat: watBitmap, entry: 'bitset_ops', args: [64, 3, 35, 1], format: 'flat-wat',
      initialMemory: [{offset: 64, hex: u32ArrayHex([0x0000000f, 0x00000008, 0, 0])}]});
  add({category: 'inplace_data_structures', family: 'wave12a-wasm-bitmap-bitset', wat: watBitmap, entry: 'bitset_ops', args: [64, 0, 65, 1], format: 'compact-ir',
    initialMemory: [{offset: 64, hex: u32ArrayHex([0x00000007, 0, 0x00000002, 0])}]});

  // =========================================================================
  // 17. Linear-Memory Bloom Filter (dual hash insert + probe)
  // =========================================================================
  const watBloom = `(module
    (memory (export "memory") 1)
    ;; 64-bit Bloom filter stored at $base (8 bytes)
    (func $set_bit (param $base i32) (param $bit i32)
      (local $idx i32) (local $mask i32)
      (local.set $idx (i32.and (i32.shr_u (local.get $bit) (i32.const 3)) (i32.const 7)))
      (local.set $mask (i32.shl (i32.const 1) (i32.and (local.get $bit) (i32.const 7))))
      (i32.store8 (i32.add (local.get $base) (local.get $idx))
        (i32.or (i32.load8_u (i32.add (local.get $base) (local.get $idx))) (local.get $mask))))
    (func $get_bit (param $base i32) (param $bit i32) (result i32)
      (local $idx i32) (local $mask i32)
      (local.set $idx (i32.and (i32.shr_u (local.get $bit) (i32.const 3)) (i32.const 7)))
      (local.set $mask (i32.shl (i32.const 1) (i32.and (local.get $bit) (i32.const 7))))
      (i32.ne (i32.and (i32.load8_u (i32.add (local.get $base) (local.get $idx))) (local.get $mask)) (i32.const 0)))
    (func (export "bloom_insert_probe") (param $base i32) (param $k1 i32) (param $k2 i32) (param $query i32) (result i32)
      (call $set_bit (local.get $base) (i32.and (i32.mul (local.get $k1) (i32.const 17)) (i32.const 63)))
      (call $set_bit (local.get $base) (i32.and (i32.xor (i32.mul (local.get $k1) (i32.const 31)) (i32.const 7)) (i32.const 63)))
      (call $set_bit (local.get $base) (i32.and (i32.mul (local.get $k2) (i32.const 17)) (i32.const 63)))
      (call $set_bit (local.get $base) (i32.and (i32.xor (i32.mul (local.get $k2) (i32.const 31)) (i32.const 7)) (i32.const 63)))
      (i32.and
        (call $get_bit (local.get $base) (i32.and (i32.mul (local.get $query) (i32.const 17)) (i32.const 63)))
        (call $get_bit (local.get $base) (i32.and (i32.xor (i32.mul (local.get $query) (i32.const 31)) (i32.const 7)) (i32.const 63))))))`;
  addPair('bloom-hit-vs-miss',
    {category: 'inplace_data_structures', family: 'wave12a-wasm-bloom-filter', wat: watBloom, entry: 'bloom_insert_probe', args: [32, 5, 19, 19], format: 'compact-ir'},
    {category: 'inplace_data_structures', family: 'wave12a-wasm-bloom-filter', wat: watBloom, entry: 'bloom_insert_probe', args: [32, 5, 19, 23], format: 'compact-ir'});
  add({category: 'inplace_data_structures', family: 'wave12a-wasm-bloom-filter', wat: watBloom, entry: 'bloom_insert_probe', args: [48, 3, 11, 3], format: 'flat-wat',
    initialMemory: [{offset: 48, hex: '0100000000000080'}]});

  // =========================================================================
  // 18. Multi-Round TEA Block Cipher writing 8-byte ciphertext into memory
  // =========================================================================
  const watTea = `(module
    (memory (export "memory") 1)
    (func (export "tea_encrypt") (param $blk i32) (param $key i32) (param $rounds i32) (result i32)
      (local $v0 i32) (local $v1 i32) (local $sum i32) (local $i i32)
      (local $k0 i32) (local $k1 i32) (local $k2 i32) (local $k3 i32)
      (local.set $v0 (i32.load (local.get $blk)))
      (local.set $v1 (i32.load offset=4 (local.get $blk)))
      (local.set $k0 (i32.load (local.get $key)))
      (local.set $k1 (i32.load offset=4 (local.get $key)))
      (local.set $k2 (i32.load offset=8 (local.get $key)))
      (local.set $k3 (i32.load offset=12 (local.get $key)))
      (local.set $sum (i32.const 0))
      (local.set $i (i32.const 0))
      (block $done
        (loop $L
          (br_if $done (i32.ge_u (local.get $i) (local.get $rounds)))
          (local.set $sum (i32.add (local.get $sum) (i32.const 0x9e3779b9)))
          (local.set $v0 (i32.add (local.get $v0)
            (i32.xor
              (i32.xor (i32.add (i32.shl (local.get $v1) (i32.const 4)) (local.get $k0))
                       (i32.add (local.get $v1) (local.get $sum)))
              (i32.add (i32.shr_u (local.get $v1) (i32.const 5)) (local.get $k1)))))
          (local.set $v1 (i32.add (local.get $v1)
            (i32.xor
              (i32.xor (i32.add (i32.shl (local.get $v0) (i32.const 4)) (local.get $k2))
                       (i32.add (local.get $v0) (local.get $sum)))
              (i32.add (i32.shr_u (local.get $v0) (i32.const 5)) (local.get $k3)))))
          (local.set $i (i32.add (local.get $i) (i32.const 1)))
          (br $L)))
      (i32.store (local.get $blk) (local.get $v0))
      (i32.store offset=4 (local.get $blk) (local.get $v1))
      (i32.xor (local.get $v0) (local.get $v1))))`;
  const teaMem = [
    {offset: 16, hex: u32ArrayHex([0x01234567, 0x89abcdef])},
    {offset: 32, hex: u32ArrayHex([0x00112233, 0x44556677, 0x8899aabb, 0xccddeeff])},
  ];
  addPair('tea-round-count-4-vs-5',
    {category: 'crypto_hash_loops', family: 'wave12a-wasm-tea-cipher', wat: watTea, entry: 'tea_encrypt', args: [16, 32, 4], format: 'compact-ir', initialMemory: teaMem},
    {category: 'crypto_hash_loops', family: 'wave12a-wasm-tea-cipher', wat: watTea, entry: 'tea_encrypt', args: [16, 32, 5], format: 'compact-ir', initialMemory: teaMem});
  addPair('format-equivalence',
    {category: 'crypto_hash_loops', family: 'wave12a-wasm-tea-cipher', wat: watTea, entry: 'tea_encrypt', args: [16, 32, 3], format: 'flat-wat', initialMemory: teaMem},
    {category: 'crypto_hash_loops', family: 'wave12a-wasm-tea-cipher', wat: watTea, entry: 'tea_encrypt', args: [16, 32, 3], format: 'compact-ir', initialMemory: teaMem});

  // =========================================================================
  // 19. Multi-Round XTEA Feistel Block Cipher in Linear Memory
  // =========================================================================
  const watXtea = `(module
    (memory (export "memory") 1)
    (func (export "xtea_rounds") (param $blk i32) (param $key i32) (param $rounds i32) (result i32)
      (local $v0 i32) (local $v1 i32) (local $sum i32) (local $i i32) (local $k i32)
      (local.set $v0 (i32.load (local.get $blk)))
      (local.set $v1 (i32.load offset=4 (local.get $blk)))
      (local.set $sum (i32.const 0))
      (local.set $i (i32.const 0))
      (block $done
        (loop $L
          (br_if $done (i32.ge_u (local.get $i) (local.get $rounds)))
          (local.set $k (i32.load (i32.add (local.get $key) (i32.shl (i32.and (local.get $sum) (i32.const 3)) (i32.const 2)))))
          (local.set $v0 (i32.add (local.get $v0)
            (i32.xor (i32.add (i32.xor (i32.shl (local.get $v1) (i32.const 4)) (i32.shr_u (local.get $v1) (i32.const 5))) (local.get $v1))
                     (i32.add (local.get $sum) (local.get $k)))))
          (local.set $sum (i32.add (local.get $sum) (i32.const 0x9e3779b9)))
          (local.set $k (i32.load (i32.add (local.get $key) (i32.shl (i32.and (i32.shr_u (local.get $sum) (i32.const 11)) (i32.const 3)) (i32.const 2)))))
          (local.set $v1 (i32.add (local.get $v1)
            (i32.xor (i32.add (i32.xor (i32.shl (local.get $v0) (i32.const 4)) (i32.shr_u (local.get $v0) (i32.const 5))) (local.get $v0))
                     (i32.add (local.get $sum) (local.get $k)))))
          (local.set $i (i32.add (local.get $i) (i32.const 1)))
          (br $L)))
      (i32.store (local.get $blk) (local.get $v0))
      (i32.store offset=4 (local.get $blk) (local.get $v1))
      (local.get $v0)))`;
  const xteaMem = [
    {offset: 64, hex: u32ArrayHex([0x13579bdf, 0x2468ace0])},
    {offset: 80, hex: u32ArrayHex([0x10203040, 0x50607080, 0x90a0b0c0, 0xd0e0f001])},
  ];
  addPair('xtea-rounds-3-vs-4',
    {category: 'crypto_hash_loops', family: 'wave12a-wasm-xtea-feistel', wat: watXtea, entry: 'xtea_rounds', args: [64, 80, 3], format: 'flat-wat', initialMemory: xteaMem},
    {category: 'crypto_hash_loops', family: 'wave12a-wasm-xtea-feistel', wat: watXtea, entry: 'xtea_rounds', args: [64, 80, 4], format: 'flat-wat', initialMemory: xteaMem});
  add({category: 'crypto_hash_loops', family: 'wave12a-wasm-xtea-feistel', wat: watXtea, entry: 'xtea_rounds', args: [64, 80, 2], format: 'compact-ir', initialMemory: xteaMem});

  // =========================================================================
  // 20. RC4-Mini (16-byte S-Box KSA + PRGA) Mutating S-Box & Plaintext in Memory
  // =========================================================================
  const watRc4Mini = `(module
    (memory (export "memory") 1)
    ;; S-box (16 bytes) at $sbox, key at $key ($klen bytes), buf at $buf ($blen bytes)
    (func (export "rc4_mini_xor") (param $sbox i32) (param $key i32) (param $klen i32) (param $buf i32) (param $blen i32) (result i32)
      (local $i i32) (local $j i32) (local $t i32) (local $k i32) (local $si i32) (local $sj i32) (local $acc i32)
      (local.set $i (i32.const 0))
      (loop $init
        (i32.store8 (i32.add (local.get $sbox) (local.get $i)) (local.get $i))
        (local.set $i (i32.add (local.get $i) (i32.const 1)))
        (br_if $init (i32.lt_u (local.get $i) (i32.const 16))))
      (local.set $i (i32.const 0))
      (local.set $j (i32.const 0))
      (loop $ksa
        (local.set $si (i32.load8_u (i32.add (local.get $sbox) (local.get $i))))
        (local.set $j (i32.and (i32.add (i32.add (local.get $j) (local.get $si))
          (i32.load8_u (i32.add (local.get $key) (i32.rem_u (local.get $i) (local.get $klen))))) (i32.const 15)))
        (local.set $sj (i32.load8_u (i32.add (local.get $sbox) (local.get $j))))
        (i32.store8 (i32.add (local.get $sbox) (local.get $i)) (local.get $sj))
        (i32.store8 (i32.add (local.get $sbox) (local.get $j)) (local.get $si))
        (local.set $i (i32.add (local.get $i) (i32.const 1)))
        (br_if $ksa (i32.lt_u (local.get $i) (i32.const 16))))
      (local.set $i (i32.const 0))
      (local.set $j (i32.const 0))
      (local.set $k (i32.const 0))
      (local.set $acc (i32.const 0))
      (block $done
        (loop $prga
          (br_if $done (i32.ge_u (local.get $k) (local.get $blen)))
          (local.set $i (i32.and (i32.add (local.get $i) (i32.const 1)) (i32.const 15)))
          (local.set $si (i32.load8_u (i32.add (local.get $sbox) (local.get $i))))
          (local.set $j (i32.and (i32.add (local.get $j) (local.get $si)) (i32.const 15)))
          (local.set $sj (i32.load8_u (i32.add (local.get $sbox) (local.get $j))))
          (i32.store8 (i32.add (local.get $sbox) (local.get $i)) (local.get $sj))
          (i32.store8 (i32.add (local.get $sbox) (local.get $j)) (local.get $si))
          (local.set $t (i32.load8_u (i32.add (local.get $sbox) (i32.and (i32.add (local.get $si) (local.get $sj)) (i32.const 15)))))
          (local.set $t (i32.xor (i32.load8_u (i32.add (local.get $buf) (local.get $k))) (local.get $t)))
          (i32.store8 (i32.add (local.get $buf) (local.get $k)) (local.get $t))
          (local.set $acc (i32.add (local.get $acc) (local.get $t)))
          (local.set $k (i32.add (local.get $k) (i32.const 1)))
          (br $prga)))
      (local.get $acc)))`;
  addPair('rc4-key-byte-flip',
    {category: 'crypto_hash_loops', family: 'wave12a-wasm-rc4-keystream', wat: watRc4Mini, entry: 'rc4_mini_xor', args: [64, 16, 3, 32, 4], format: 'compact-ir',
      initialMemory: [{offset: 16, hex: '03070b'}, {offset: 32, hex: '41424344'}]},
    {category: 'crypto_hash_loops', family: 'wave12a-wasm-rc4-keystream', wat: watRc4Mini, entry: 'rc4_mini_xor', args: [64, 16, 3, 32, 4], format: 'compact-ir',
      initialMemory: [{offset: 16, hex: '03070c'}, {offset: 32, hex: '41424344'}]});
  add({category: 'crypto_hash_loops', family: 'wave12a-wasm-rc4-keystream', wat: watRc4Mini, entry: 'rc4_mini_xor', args: [64, 16, 2, 32, 4], format: 'flat-wat',
    initialMemory: [{offset: 16, hex: '0509'}, {offset: 32, hex: 'deadbeef'}]});

  // =========================================================================
  // 21. IEEE CRC-32 Bitwise Loop Writing Both LE & BE Trailers into Memory
  // =========================================================================
  const watCrc32 = `(module
    (memory (export "memory") 1)
    (func (export "crc32_append") (param $ptr i32) (param $len i32) (result i32)
      (local $crc i32) (local $i i32) (local $b i32) (local $bit i32) (local $end i32)
      (local.set $crc (i32.const -1))
      (local.set $i (i32.const 0))
      (block $done
        (loop $outer
          (br_if $done (i32.ge_u (local.get $i) (local.get $len)))
          (local.set $crc (i32.xor (local.get $crc) (i32.load8_u (i32.add (local.get $ptr) (local.get $i)))))
          (local.set $bit (i32.const 0))
          (loop $inner
            (if (i32.and (local.get $crc) (i32.const 1))
              (then (local.set $crc (i32.xor (i32.shr_u (local.get $crc) (i32.const 1)) (i32.const 0xedb88320))))
              (else (local.set $crc (i32.shr_u (local.get $crc) (i32.const 1)))))
            (local.set $bit (i32.add (local.get $bit) (i32.const 1)))
            (br_if $inner (i32.lt_u (local.get $bit) (i32.const 8))))
          (local.set $i (i32.add (local.get $i) (i32.const 1)))
          (br $outer)))
      (local.set $crc (i32.xor (local.get $crc) (i32.const -1)))
      (local.set $end (i32.add (local.get $ptr) (local.get $len)))
      (i32.store (local.get $end) (local.get $crc))
      ;; Also store big-endian copy at +4
      (i32.store8 offset=4 (local.get $end) (i32.shr_u (local.get $crc) (i32.const 24)))
      (i32.store8 offset=5 (local.get $end) (i32.shr_u (local.get $crc) (i32.const 16)))
      (i32.store8 offset=6 (local.get $end) (i32.shr_u (local.get $crc) (i32.const 8)))
      (i32.store8 offset=7 (local.get $end) (local.get $crc))
      (local.get $crc)))`;
  addPair('crc32-1bit-avalanche',
    {category: 'crypto_hash_loops', family: 'wave12a-wasm-crc32-bitwise', wat: watCrc32, entry: 'crc32_append', args: [32, 3], format: 'compact-ir',
      initialMemory: [{offset: 32, hex: utf8Hex('abc')}]},
    {category: 'crypto_hash_loops', family: 'wave12a-wasm-crc32-bitwise', wat: watCrc32, entry: 'crc32_append', args: [32, 3], format: 'compact-ir',
      initialMemory: [{offset: 32, hex: utf8Hex('abd')}]});
  addPair('format-equivalence',
    {category: 'crypto_hash_loops', family: 'wave12a-wasm-crc32-bitwise', wat: watCrc32, entry: 'crc32_append', args: [64, 2], format: 'flat-wat',
      initialMemory: [{offset: 64, hex: 'cafe'}]},
    {category: 'crypto_hash_loops', family: 'wave12a-wasm-crc32-bitwise', wat: watCrc32, entry: 'crc32_append', args: [64, 2], format: 'compact-ir',
      initialMemory: [{offset: 64, hex: 'cafe'}]});

  // =========================================================================
  // 22. FNV-1a + Murmur3 Finalizer Writing Digest + Tag Frame to Memory
  // =========================================================================
  const watFnvMurmur = `(module
    (memory (export "memory") 1)
    (func (export "hash_frame") (param $in i32) (param $len i32) (param $seed i32) (param $out i32) (result i32)
      (local $h i32) (local $i i32)
      (local.set $h (i32.xor (i32.const 0x811c9dc5) (local.get $seed)))
      (local.set $i (i32.const 0))
      (block $done
        (loop $L
          (br_if $done (i32.ge_u (local.get $i) (local.get $len)))
          (local.set $h (i32.xor (local.get $h) (i32.load8_u (i32.add (local.get $in) (local.get $i)))))
          (local.set $h (i32.mul (local.get $h) (i32.const 0x01000193)))
          (local.set $i (i32.add (local.get $i) (i32.const 1)))
          (br $L)))
      ;; Murmur3 fmix32 avalanche
      (local.set $h (i32.xor (local.get $h) (i32.shr_u (local.get $h) (i32.const 16))))
      (local.set $h (i32.mul (local.get $h) (i32.const 0x85ebca6b)))
      (local.set $h (i32.xor (local.get $h) (i32.shr_u (local.get $h) (i32.const 13))))
      (local.set $h (i32.mul (local.get $h) (i32.const 0xc2b2ae35)))
      (local.set $h (i32.xor (local.get $h) (i32.shr_u (local.get $h) (i32.const 16))))
      (i32.store16 (local.get $out) (local.get $len))
      (i32.store offset=2 (local.get $out) (local.get $h))
      (i32.store offset=6 (local.get $out) (i32.rotl (local.get $h) (i32.const 11)))
      (local.get $h)))`;
  addPair('fnv-murmur-seed-flip',
    {category: 'crypto_hash_loops', family: 'wave12a-wasm-fnv1a-murmur3', wat: watFnvMurmur, entry: 'hash_frame', args: [16, 4, 0, 64], format: 'compact-ir',
      initialMemory: [{offset: 16, hex: utf8Hex('wasm')}]},
    {category: 'crypto_hash_loops', family: 'wave12a-wasm-fnv1a-murmur3', wat: watFnvMurmur, entry: 'hash_frame', args: [16, 4, 1, 64], format: 'compact-ir',
      initialMemory: [{offset: 16, hex: utf8Hex('wasm')}]});
  add({category: 'crypto_hash_loops', family: 'wave12a-wasm-fnv1a-murmur3', wat: watFnvMurmur, entry: 'hash_frame', args: [16, 5, 42, 80], format: 'flat-wat',
    initialMemory: [{offset: 16, hex: utf8Hex('delta')}]});

  // =========================================================================
  // 23. Unaligned Mixed-Width Buffer Overlay (i32.store + i16 + i8 + i64)
  // =========================================================================
  const watMixedOverlay = `(module
    (memory (export "memory") 1)
    (func (export "overlay_patch") (param $base i32) (param $a i32) (param $b i64) (param $hi i32) (result i32)
      (i64.store (local.get $base) (local.get $b))
      (i32.store offset=2 (local.get $base) (local.get $a))
      (i32.store16 offset=5 (local.get $base) (local.get $hi))
      (i32.store8 offset=1 (local.get $base) (i32.add (i32.load8_u offset=1 (local.get $base)) (i32.const 1)))
      (i32.add (i32.load (local.get $base)) (i32.load offset=4 (local.get $base)))))`;
  addPair('overlay-unaligned-store-flip',
    {category: 'linear_memory_stores', family: 'wave12a-wasm-unaligned-overlay', wat: watMixedOverlay, entry: 'overlay_patch', args: [32, 0x11223344, {$js: 'bigint', value: '123456789012345678'}, 0x9abc], format: 'compact-ir'},
    {category: 'linear_memory_stores', family: 'wave12a-wasm-unaligned-overlay', wat: watMixedOverlay, entry: 'overlay_patch', args: [32, 0x11223344, {$js: 'bigint', value: '123456789012345678'}, 0x9abd], format: 'compact-ir'});
  add({category: 'linear_memory_stores', family: 'wave12a-wasm-unaligned-overlay', wat: watMixedOverlay, entry: 'overlay_patch', args: [48, 0xaabbccdd, {$js: 'bigint', value: '-1'}, 0x1234], format: 'flat-wat'});

  // =========================================================================
  // 24. Real OSS Compiled C->WASM (Node.js undici llhttp.wasm #61 & #66)
  // =========================================================================
  const watLlhttp61 = loadOssWasmFunction(LLHTTP_WASM_PATH, 61, 'llhttp_upgrade_flag');
  if (watLlhttp61) {
    // Reads offset 48 (u16 flags & 20 == 20), offset 40 (u8 == 1), offset 50 (u16 == 101), offset 41 (u8 == 5); writes offset 46!
    const mkLlhttpMem = (flags48, f40, status50, f41) => {
      const buf = Buffer.alloc(64, 0);
      buf.writeUInt8(f40, 40);
      buf.writeUInt8(f41, 41);
      buf.writeUInt8(0xee, 46);
      buf.writeUInt16LE(flags48, 48);
      buf.writeUInt16LE(status50, 50);
      return [{offset: 64, hex: buf.toString('hex')}];
    };
    addPair('llhttp-upgrade-branch',
      {category: 'real_oss_compiled_wasm', family: 'wave12a-wasm-oss-llhttp-flags', wat: watLlhttp61, entry: 'llhttp_upgrade_flag', args: [64, 0, 0], format: 'compact-ir', origin: 'nodejs/llhttp (undici/llhttp.wasm#61)',
        initialMemory: mkLlhttpMem(20, 0, 101, 0)},
      {category: 'real_oss_compiled_wasm', family: 'wave12a-wasm-oss-llhttp-flags', wat: watLlhttp61, entry: 'llhttp_upgrade_flag', args: [64, 0, 0], format: 'compact-ir', origin: 'nodejs/llhttp (undici/llhttp.wasm#61)',
        initialMemory: mkLlhttpMem(20, 0, 200, 0)});
    addPair('format-equivalence',
      {category: 'real_oss_compiled_wasm', family: 'wave12a-wasm-oss-llhttp-flags', wat: watLlhttp61, entry: 'llhttp_upgrade_flag', args: [64, 0, 0], format: 'flat-wat', origin: 'nodejs/llhttp (undici/llhttp.wasm#61)',
        initialMemory: mkLlhttpMem(4, 0, 200, 5)},
      {category: 'real_oss_compiled_wasm', family: 'wave12a-wasm-oss-llhttp-flags', wat: watLlhttp61, entry: 'llhttp_upgrade_flag', args: [64, 0, 0], format: 'compact-ir', origin: 'nodejs/llhttp (undici/llhttp.wasm#61)',
        initialMemory: mkLlhttpMem(4, 0, 200, 5)});
  }

  const watLlhttp66 = loadOssWasmFunction(LLHTTP_WASM_PATH, 66, 'llhttp_reset_struct');
  if (watLlhttp66) {
    addPair('llhttp-init-dirty-vs-clean',
      {category: 'real_oss_compiled_wasm', family: 'wave12a-wasm-oss-llhttp-init', wat: watLlhttp66, entry: 'llhttp_reset_struct', args: [128], format: 'compact-ir', origin: 'nodejs/llhttp (undici/llhttp.wasm#66)',
        initialMemory: [{offset: 128, hex: '00'.repeat(24) + '1122334455667788' + '00'.repeat(32)}]},
      {category: 'real_oss_compiled_wasm', family: 'wave12a-wasm-oss-llhttp-init', wat: watLlhttp66, entry: 'llhttp_reset_struct', args: [128], format: 'compact-ir', origin: 'nodejs/llhttp (undici/llhttp.wasm#66)',
        initialMemory: [{offset: 128, hex: '00'.repeat(64)}]});
    add({category: 'real_oss_compiled_wasm', family: 'wave12a-wasm-oss-llhttp-init', wat: watLlhttp66, entry: 'llhttp_reset_struct', args: [64], format: 'flat-wat', origin: 'nodejs/llhttp (undici/llhttp.wasm#66)',
      initialMemory: [{offset: 64, hex: 'ff'.repeat(8) + '00'.repeat(56)}]});
  }

  // =========================================================================
  // 25. Real OSS Compiled Rust->WASM (Mozilla source-map mappings.wasm #15 memmove)
  // =========================================================================
  const watMappings15 = loadOssWasmFunction(MAPPINGS_WASM_PATH, 15, 'rust_memmove');
  if (watMappings15) {
    addPair('rust-memmove-overlap-branch',
      {category: 'real_oss_compiled_wasm', family: 'wave12a-wasm-oss-sourcemap-memmove', wat: watMappings15, entry: 'rust_memmove', args: [34, 32, 6], format: 'compact-ir', origin: 'mozilla/source-map (mappings.wasm#15)',
        initialMemory: [{offset: 32, hex: 'a1b2c3d4e5f60000'}]},
      {category: 'real_oss_compiled_wasm', family: 'wave12a-wasm-oss-sourcemap-memmove', wat: watMappings15, entry: 'rust_memmove', args: [30, 32, 6], format: 'compact-ir', origin: 'mozilla/source-map (mappings.wasm#15)',
        initialMemory: [{offset: 32, hex: 'a1b2c3d4e5f60000'}]});
    addPair('format-equivalence',
      {category: 'real_oss_compiled_wasm', family: 'wave12a-wasm-oss-sourcemap-memmove', wat: watMappings15, entry: 'rust_memmove', args: [66, 64, 5], format: 'flat-wat', origin: 'mozilla/source-map (mappings.wasm#15)',
        initialMemory: [{offset: 64, hex: '1122334455667788'}]},
      {category: 'real_oss_compiled_wasm', family: 'wave12a-wasm-oss-sourcemap-memmove', wat: watMappings15, entry: 'rust_memmove', args: [66, 64, 5], format: 'compact-ir', origin: 'mozilla/source-map (mappings.wasm#15)',
        initialMemory: [{offset: 64, hex: '1122334455667788'}]});
  }

  // =========================================================================
  // 26. Effectful Host-Import: Batched env.get + kv.get -> Linear Memory XOR + Header -> kv.set
  // =========================================================================
  const watHostKvBuf = `(module
    (import "env" "env_get" (func $env_get (param i32 i32 i32 i32) (result i32)))
    (import "env" "kv_get" (func $kv_get (param i32 i32 i32 i32) (result i32)))
    (import "env" "kv_set" (func $kv_set (param i32 i32 i32 i32) (result i32)))
    (memory (export "memory") 1)
    (data (i32.const 0) "MODE")
    (data (i32.const 8) "payload")
    (data (i32.const 16) "digest")
    (func (export "sync_kv_buffer") (param $salt i32) (result i32)
      (local $mlen i32) (local $plen i32) (local $i i32) (local $mask i32) (local $b i32)
      ;; Two independent commutative reads in same epoch -> batched parallel tool_calls!
      (local.set $mlen (call $env_get (i32.const 0) (i32.const 4) (i32.const 64) (i32.const 16)))
      (local.set $plen (call $kv_get (i32.const 8) (i32.const 7) (i32.const 96) (i32.const 32)))
      (local.set $mask (select (i32.const 0x20) (local.get $salt) (i32.eq (i32.load8_u (i32.const 64)) (i32.const 85))))
      (local.set $i (i32.const 0))
      (block $done
        (loop $L
          (br_if $done (i32.ge_s (local.get $i) (local.get $plen)))
          (local.set $b (i32.xor (i32.load8_u (i32.add (i32.const 96) (local.get $i))) (local.get $mask)))
          (i32.store8 (i32.add (i32.const 128) (local.get $i)) (local.get $b))
          (local.set $i (i32.add (local.get $i) (i32.const 1)))
          (br $L)))
      (i32.store16 (i32.const 160) (local.get $plen))
      (i32.store8 offset=2 (i32.const 160) (local.get $mask))
      (drop (call $kv_set (i32.const 16) (i32.const 6) (i32.const 128) (local.get $plen)))
      (i32.add (i32.shl (local.get $mlen) (i32.const 8)) (local.get $plen))))`;
  addPair('host-kv-world-flip',
    {category: 'effectful_host_wasi_memory', family: 'wave12a-wasm-host-kv-buffer-sync', wat: watHostKvBuf, entry: 'sync_kv_buffer', args: [0x01], format: 'compact-ir',
      initialWorld: {env: {MODE: 'UPPER'}, kv: {payload: 'abc'}}},
    {category: 'effectful_host_wasi_memory', family: 'wave12a-wasm-host-kv-buffer-sync', wat: watHostKvBuf, entry: 'sync_kv_buffer', args: [0x01], format: 'compact-ir',
      initialWorld: {env: {MODE: 'XOR'}, kv: {payload: 'abc'}}});
  addPair('format-equivalence',
    {category: 'effectful_host_wasi_memory', family: 'wave12a-wasm-host-kv-buffer-sync', wat: watHostKvBuf, entry: 'sync_kv_buffer', args: [0x03], format: 'flat-wat',
      initialWorld: {env: {MODE: 'RAW'}, kv: {payload: 'ok'}}},
    {category: 'effectful_host_wasi_memory', family: 'wave12a-wasm-host-kv-buffer-sync', wat: watHostKvBuf, entry: 'sync_kv_buffer', args: [0x03], format: 'compact-ir',
      initialWorld: {env: {MODE: 'RAW'}, kv: {payload: 'ok'}}});

  // =========================================================================
  // 27. Effectful WASI iovec Framing (clock_time_get + host_read + fd_write + memoryDiffs)
  // =========================================================================
  const watWasiIovec = `(module
    (import "wasi_snapshot_preview1" "clock_time_get" (func $clock (param i32 i64 i32) (result i32)))
    (import "env" "host_read" (func $hread (param i32 i32 i32 i32) (result i32)))
    (import "wasi_snapshot_preview1" "fd_write" (func $fd_write (param i32 i32 i32 i32) (result i32)))
    (memory (export "memory") 1)
    (data (i32.const 0) "TS=")
    (func (export "emit_wasi_frame") (param $ch i32) (param $fd i32) (result i32)
      (local $n i32) (local $tsLow i32)
      ;; Two independent commutative reads in same epoch
      (drop (call $clock (i32.const 0) (i64.const 1000) (i32.const 32)))
      (local.set $n (call $hread (local.get $ch) (i32.const 0) (i32.const 16) (i32.const 64)))
      (local.set $tsLow (i32.load (i32.const 32)))
      ;; Store low 16 bits of timestamp at offset 48 and build 2-entry iovec at offset 96
      (i32.store16 (i32.const 48) (local.get $tsLow))
      (i32.store (i32.const 96) (i32.const 0))
      (i32.store offset=4 (i32.const 96) (i32.const 3))
      (i32.store offset=8 (i32.const 96) (i32.const 64))
      (i32.store offset=12 (i32.const 96) (local.get $n))
      (drop (call $fd_write (local.get $fd) (i32.const 96) (i32.const 2) (i32.const 128)))
      (i32.load (i32.const 128))))`;
  addPair('wasi-iovec-payload-flip',
    {category: 'effectful_host_wasi_memory', family: 'wave12a-wasm-wasi-iovec-frame', wat: watWasiIovec, entry: 'emit_wasi_frame', args: [1, 1], format: 'compact-ir',
      initialWorld: {clockNs: '1700000000123456', buffers: {'1': 'READY'}}},
    {category: 'effectful_host_wasi_memory', family: 'wave12a-wasm-wasi-iovec-frame', wat: watWasiIovec, entry: 'emit_wasi_frame', args: [1, 1], format: 'compact-ir',
      initialWorld: {clockNs: '1700000000999999', buffers: {'1': 'HALT!!'}}});
  add({category: 'effectful_host_wasi_memory', family: 'wave12a-wasm-wasi-iovec-frame', wat: watWasiIovec, entry: 'emit_wasi_frame', args: [2, 2], format: 'flat-wat',
    initialWorld: {clockNs: '4200000000000001', buffers: {'2': 'WARN'}}});

  // =========================================================================
  // 28. Additional Hard Memory-Diff & Compact-IR Families for Depth (4 more families!)
  // =========================================================================

  // 28. Prefix-Sum + In-Place Delta Encoding of i16 Samples
  const watDelta16 = `(module
    (memory (export "memory") 1)
    (func (export "delta_encode_i16") (param $base i32) (param $n i32) (param $scale i32) (result i32)
      (local $i i32) (local $prev i32) (local $cur i32) (local $d i32) (local $acc i32)
      (local.set $prev (i32.const 0))
      (local.set $acc (i32.const 0))
      (local.set $i (i32.const 0))
      (block $done
        (loop $L
          (br_if $done (i32.ge_u (local.get $i) (local.get $n)))
          (local.set $cur (i32.load16_s (i32.add (local.get $base) (i32.shl (local.get $i) (i32.const 1)))))
          (local.set $d (i32.mul (i32.sub (local.get $cur) (local.get $prev)) (local.get $scale)))
          (i32.store16 (i32.add (local.get $base) (i32.shl (local.get $i) (i32.const 1))) (local.get $d))
          (local.set $prev (local.get $cur))
          (local.set $acc (i32.add (local.get $acc) (local.get $d)))
          (local.set $i (i32.add (local.get $i) (i32.const 1)))
          (br $L)))
      (local.get $acc)))`;
  addPair('delta16-scale-flip',
    {category: 'linear_memory_stores', family: 'wave12a-wasm-i16-delta-codec', wat: watDelta16, entry: 'delta_encode_i16', args: [32, 5, 1], format: 'compact-ir',
      initialMemory: [{offset: 32, hex: u16ArrayHex([100, 120, 115, 200, 190])}]},
    {category: 'linear_memory_stores', family: 'wave12a-wasm-i16-delta-codec', wat: watDelta16, entry: 'delta_encode_i16', args: [32, 5, 2], format: 'compact-ir',
      initialMemory: [{offset: 32, hex: u16ArrayHex([100, 120, 115, 200, 190])}]});
  add({category: 'linear_memory_stores', family: 'wave12a-wasm-i16-delta-codec', wat: watDelta16, entry: 'delta_encode_i16', args: [64, 4, 1], format: 'flat-wat',
    initialMemory: [{offset: 64, hex: u16ArrayHex([0xfffe, 5, 3, 0xfff0])}]});

  // 29. In-Place 2x2 Matrix Transpose & Diagonal Patch (i32 linear memory)
  const watMatTranspose = `(module
    (memory (export "memory") 1)
    ;; 3x3 i32 matrix at $base (36 bytes): transpose in-place and add $bias to diagonal
    (func (export "transpose_3x3") (param $base i32) (param $bias i32) (result i32)
      (local $r i32) (local $c i32) (local $a i32) (local $b i32) (local $t i32) (local $trace i32)
      (local.set $r (i32.const 0))
      (loop $R
        (local.set $c (i32.add (local.get $r) (i32.const 1)))
        (block $cdone
          (loop $C
            (br_if $cdone (i32.ge_u (local.get $c) (i32.const 3)))
            (local.set $a (i32.add (local.get $base) (i32.shl (i32.add (i32.mul (local.get $r) (i32.const 3)) (local.get $c)) (i32.const 2))))
            (local.set $b (i32.add (local.get $base) (i32.shl (i32.add (i32.mul (local.get $c) (i32.const 3)) (local.get $r)) (i32.const 2))))
            (local.set $t (i32.load (local.get $a)))
            (i32.store (local.get $a) (i32.load (local.get $b)))
            (i32.store (local.get $b) (local.get $t))
            (local.set $c (i32.add (local.get $c) (i32.const 1)))
            (br $C)))
        (local.set $a (i32.add (local.get $base) (i32.shl (i32.mul (local.get $r) (i32.const 4)) (i32.const 2))))
        (local.set $t (i32.add (i32.load (local.get $a)) (local.get $bias)))
        (i32.store (local.get $a) (local.get $t))
        (local.set $trace (i32.add (local.get $trace) (local.get $t)))
        (local.set $r (i32.add (local.get $r) (i32.const 1)))
        (br_if $R (i32.lt_u (local.get $r) (i32.const 3))))
      (local.get $trace)))`;
  addPair('matrix-transpose-bias-flip',
    {category: 'inplace_data_structures', family: 'wave12a-wasm-matrix-transpose', wat: watMatTranspose, entry: 'transpose_3x3', args: [64, 0], format: 'compact-ir',
      initialMemory: [{offset: 64, hex: i32ArrayHex([1, 2, 3, 4, 5, 6, 7, 8, 9])}]},
    {category: 'inplace_data_structures', family: 'wave12a-wasm-matrix-transpose', wat: watMatTranspose, entry: 'transpose_3x3', args: [64, 10], format: 'compact-ir',
      initialMemory: [{offset: 64, hex: i32ArrayHex([1, 2, 3, 4, 5, 6, 7, 8, 9])}]});
  add({category: 'inplace_data_structures', family: 'wave12a-wasm-matrix-transpose', wat: watMatTranspose, entry: 'transpose_3x3', args: [32, -2], format: 'flat-wat',
    initialMemory: [{offset: 32, hex: i32ArrayHex([2, 0, -1, 5, 3, 4, 7, 1, 6])}]});

  // 30. Byte-Level Bit-Reversal & Nibble Swap Buffer Transform
  const watBitRev = `(module
    (memory (export "memory") 1)
    (func (export "bitrev_buf") (param $ptr i32) (param $len i32) (param $mode i32) (result i32)
      (local $i i32) (local $b i32) (local $r i32) (local $k i32) (local $crc i32)
      (local.set $i (i32.const 0))
      (local.set $crc (i32.const 0))
      (block $done
        (loop $L
          (br_if $done (i32.ge_u (local.get $i) (local.get $len)))
          (local.set $b (i32.load8_u (i32.add (local.get $ptr) (local.get $i))))
          (if (local.get $mode)
            (then
              ;; Full 8-bit reversal
              (local.set $r (i32.const 0))
              (local.set $k (i32.const 0))
              (loop $B
                (local.set $r (i32.or (i32.shl (local.get $r) (i32.const 1)) (i32.and (local.get $b) (i32.const 1))))
                (local.set $b (i32.shr_u (local.get $b) (i32.const 1)))
                (local.set $k (i32.add (local.get $k) (i32.const 1)))
                (br_if $B (i32.lt_u (local.get $k) (i32.const 8)))))
            (else
              ;; Nibble swap
              (local.set $r (i32.or (i32.shl (i32.and (local.get $b) (i32.const 15)) (i32.const 4)) (i32.shr_u (local.get $b) (i32.const 4))))))
          (i32.store8 (i32.add (local.get $ptr) (local.get $i)) (local.get $r))
          (local.set $crc (i32.xor (local.get $crc) (local.get $r)))
          (local.set $i (i32.add (local.get $i) (i32.const 1)))
          (br $L)))
      (local.get $crc)))`;
  addPair('bitrev-vs-nibbleswap',
    {category: 'linear_memory_stores', family: 'wave12a-wasm-bitrev-buffer', wat: watBitRev, entry: 'bitrev_buf', args: [32, 4, 0], format: 'compact-ir',
      initialMemory: [{offset: 32, hex: '12a5800f'}]},
    {category: 'linear_memory_stores', family: 'wave12a-wasm-bitrev-buffer', wat: watBitRev, entry: 'bitrev_buf', args: [32, 4, 1], format: 'compact-ir',
      initialMemory: [{offset: 32, hex: '12a5800f'}]});
  addPair('format-equivalence',
    {category: 'linear_memory_stores', family: 'wave12a-wasm-bitrev-buffer', wat: watBitRev, entry: 'bitrev_buf', args: [48, 3, 1], format: 'flat-wat',
      initialMemory: [{offset: 48, hex: 'c35a01'}]},
    {category: 'linear_memory_stores', family: 'wave12a-wasm-bitrev-buffer', wat: watBitRev, entry: 'bitrev_buf', args: [48, 3, 1], format: 'compact-ir',
      initialMemory: [{offset: 48, hex: 'c35a01'}]});

  // 31. Effectful Host HTTP + KV Linear-Memory Checksum Aggregator
  const watHostHttpMem = `(module
    (import "env" "http_get" (func $http_get (param i32 i32 i32 i32) (result i32)))
    (import "env" "kv_has" (func $kv_has (param i32 i32) (result i32)))
    (import "env" "kv_set" (func $kv_set (param i32 i32 i32 i32) (result i32)))
    (memory (export "memory") 1)
    (data (i32.const 0) "https://api.local/v1")
    (data (i32.const 32) "cached")
    (data (i32.const 48) "out")
    (func (export "fetch_and_stamp") (param $tag i32) (result i32)
      (local $n i32) (local $has i32) (local $i i32) (local $sum i32)
      ;; Batched parallel reads: http_get + kv_has
      (local.set $n (call $http_get (i32.const 0) (i32.const 20) (i32.const 64) (i32.const 32)))
      (local.set $has (call $kv_has (i32.const 32) (i32.const 6)))
      (local.set $sum (select (i32.const 100) (i32.const 0) (local.get $has)))
      (local.set $i (i32.const 0))
      (block $done
        (loop $L
          (br_if $done (i32.ge_s (local.get $i) (local.get $n)))
          (local.set $sum (i32.add (local.get $sum) (i32.load8_u (i32.add (i32.const 64) (local.get $i)))))
          (local.set $i (i32.add (local.get $i) (i32.const 1)))
          (br $L)))
      (i32.store (i32.const 112) (local.get $sum))
      (i32.store16 offset=4 (i32.const 112) (local.get $tag))
      (drop (call $kv_set (i32.const 48) (i32.const 3) (i32.const 64) (local.get $n)))
      (local.get $sum)))`;
  addPair('host-http-kv-world-flip',
    {category: 'effectful_host_wasi_memory', family: 'wave12a-wasm-host-http-stamp', wat: watHostHttpMem, entry: 'fetch_and_stamp', args: [0x2a01], format: 'compact-ir',
      initialWorld: {http: {'https://api.local/v1': 'OK42'}, kv: {cached: '1'}}},
    {category: 'effectful_host_wasi_memory', family: 'wave12a-wasm-host-http-stamp', wat: watHostHttpMem, entry: 'fetch_and_stamp', args: [0x2a01], format: 'compact-ir',
      initialWorld: {http: {'https://api.local/v1': 'OK42'}, kv: {}}});
  add({category: 'effectful_host_wasi_memory', family: 'wave12a-wasm-host-http-stamp', wat: watHostHttpMem, entry: 'fetch_and_stamp', args: [0x1234], format: 'flat-wat',
    initialWorld: {http: {'https://api.local/v1': 'V2'}, kv: {cached: 'yes'}}});

  // 32. Little-Endian Fixed-Point Q16.16 FIR Filter Buffer Mutation
  const watFirQ16 = `(module
    (memory (export "memory") 1)
    ;; Samples at $in (i32[n]), weights [w0, w1, w2] at $wt (i32[3]), output at $out (i32[n-2])
    (func (export "fir3_q8") (param $in i32) (param $n i32) (param $wt i32) (param $out i32) (result i32)
      (local $i i32) (local $acc i32) (local $w0 i32) (local $w1 i32) (local $w2 i32) (local $total i32)
      (local.set $w0 (i32.load (local.get $wt)))
      (local.set $w1 (i32.load offset=4 (local.get $wt)))
      (local.set $w2 (i32.load offset=8 (local.get $wt)))
      (local.set $i (i32.const 0))
      (local.set $total (i32.const 0))
      (block $done
        (loop $L
          (br_if $done (i32.ge_u (i32.add (local.get $i) (i32.const 2)) (local.get $n)))
          (local.set $acc
            (i32.shr_s
              (i32.add
                (i32.add
                  (i32.mul (i32.load (i32.add (local.get $in) (i32.shl (local.get $i) (i32.const 2)))) (local.get $w0))
                  (i32.mul (i32.load (i32.add (local.get $in) (i32.shl (i32.add (local.get $i) (i32.const 1)) (i32.const 2)))) (local.get $w1)))
                (i32.mul (i32.load (i32.add (local.get $in) (i32.shl (i32.add (local.get $i) (i32.const 2)) (i32.const 2)))) (local.get $w2)))
              (i32.const 4)))
          (i32.store (i32.add (local.get $out) (i32.shl (local.get $i) (i32.const 2))) (local.get $acc))
          (local.set $total (i32.add (local.get $total) (local.get $acc)))
          (local.set $i (i32.add (local.get $i) (i32.const 1)))
          (br $L)))
      (local.get $total)))`;
  addPair('fir-weight-sign-flip',
    {category: 'linear_memory_stores', family: 'wave12a-wasm-fir-fixedpoint', wat: watFirQ16, entry: 'fir3_q8', args: [16, 5, 48, 80], format: 'flat-wat',
      initialMemory: [
        {offset: 16, hex: i32ArrayHex([16, 32, 48, 16, -16])},
        {offset: 48, hex: i32ArrayHex([4, 8, 4])},
      ]},
    {category: 'linear_memory_stores', family: 'wave12a-wasm-fir-fixedpoint', wat: watFirQ16, entry: 'fir3_q8', args: [16, 5, 48, 80], format: 'flat-wat',
      initialMemory: [
        {offset: 16, hex: i32ArrayHex([16, 32, 48, 16, -16])},
        {offset: 48, hex: i32ArrayHex([4, 8, -4])},
      ]});
  add({category: 'linear_memory_stores', family: 'wave12a-wasm-fir-fixedpoint', wat: watFirQ16, entry: 'fir3_q8', args: [16, 4, 48, 80], format: 'compact-ir',
    initialMemory: [
      {offset: 16, hex: i32ArrayHex([-32, 64, -16, 48])},
      {offset: 48, hex: i32ArrayHex([2, 12, 2])},
    ]});

  // 33. Memory Bounds Trap vs In-Bounds Store Counterfactual (memoryDiffs on trap vs return!)
  const watMemTrapCheck = `(module
    (memory (export "memory") 1 1)
    (func (export "write_checked") (param $off i32) (param $val i32) (result i32)
      (i32.store (i32.const 16) (local.get $val))
      (i32.store (local.get $off) (i32.xor (local.get $val) (i32.const 0x55aa)))
      (i32.load (local.get $off))))`;
  addPair('memory-oob-trap-boundary',
    {category: 'linear_memory_stores', family: 'wave12a-wasm-mem-oob-boundary', wat: watMemTrapCheck, entry: 'write_checked', args: [65532, 0x11223344], format: 'compact-ir'},
    {category: 'linear_memory_stores', family: 'wave12a-wasm-mem-oob-boundary', wat: watMemTrapCheck, entry: 'write_checked', args: [65533, 0x11223344], format: 'compact-ir'});
  add({category: 'linear_memory_stores', family: 'wave12a-wasm-mem-oob-boundary', wat: watMemTrapCheck, entry: 'write_checked', args: [65530, 0x01020304], format: 'flat-wat'});

  return specs;
}

// ==================== Live JS Bridge 2x Verification ====================

function runBridgeWorker(rowsSubset, passIdx) {
  return new Promise((resolvePromise, rejectPromise) => {
    const child = spawn(process.execPath, [resolve(REPO, 'tools/tinker-execution.mjs')], {
      stdio: ['pipe', 'pipe', 'pipe'],
    });
    const rl = createInterface({input: child.stdout});
    const pending = new Map();
    let nextId = 1;
    let stderr = '';

    child.stderr.on('data', chunk => { stderr += chunk.toString('utf8'); });
    rl.on('line', line => {
      if (!line.trim()) return;
      const resp = JSON.parse(line);
      const entry = pending.get(resp.id);
      if (entry) {
        pending.delete(resp.id);
        if (resp.ok) entry.resolve(resp.result);
        else entry.reject(new Error(`Bridge error (${resp.id}): ${resp.error}`));
      }
    });
    child.on('error', rejectPromise);

    const call = (op, payload) => new Promise((res, rej) => {
      const id = nextId++;
      pending.set(id, {resolve: res, reject: rej});
      child.stdin.write(JSON.stringify({id, op, ...payload}) + '\n');
    });

    (async () => {
      const digests = new Map();
      for (const row of rowsSubset) {
        const started = await call('start', {task: row.task});
        const sid = started.sessionId;
        const initCount = started.messages.length;
        if (JSON.stringify(row.messages.slice(0, initCount)) !== JSON.stringify(started.messages)) {
          throw new Error(`Pass ${passIdx} initial messages mismatch on ${row.id}`);
        }
        let idx = initCount;
        const obsAcc = [];
        let lastGrade = null;
        while (idx < row.messages.length) {
          const msg = row.messages[idx++];
          if (msg.role !== 'assistant') throw new Error(`Pass ${passIdx} expected assistant msg on ${row.id}`);
          const stepRes = await call('step', {sessionId: sid, action: msg, totalTokens: 0});
          for (const obs of stepRes.messages ?? []) {
            if (JSON.stringify(row.messages[idx++]) !== JSON.stringify(obs)) {
              throw new Error(`Pass ${passIdx} observation mismatch on ${row.id}`);
            }
            obsAcc.push(obs);
          }
          if (stepRes.done) {
            lastGrade = stepRes.grade;
            if (!lastGrade?.success) {
              throw new Error(`Pass ${passIdx} replay grade failed on ${row.id}: ${JSON.stringify(lastGrade)}`);
            }
            break;
          }
        }
        if (idx !== row.messages.length || !lastGrade?.success) {
          throw new Error(`Pass ${passIdx} incomplete replay on ${row.id}`);
        }
        await call('close', {sessionId: sid});
        digests.set(row.id, sha256({sourceHash: row.sourceHash, init: started.messages, obs: obsAcc, grade: lastGrade}));
      }
      child.stdin.end();
      await new Promise(res => child.on('close', res));
      resolvePromise(digests);
    })().catch(err => {
      child.kill();
      rejectPromise(new Error(`${err.message}${stderr ? `\nBridge stderr: ${stderr}` : ''}`));
    });
  });
}

async function verifyAllRowsViaBridge2x(rows, concurrency = 3) {
  const workers = Math.max(1, Math.min(3, concurrency));
  const chunks = Array.from({length: workers}, () => []);
  rows.forEach((r, i) => chunks[i % workers].push(r));
  const nonEmpty = chunks.filter(c => c.length > 0);

  const [pass1Maps, pass2Maps] = await Promise.all([
    Promise.all(nonEmpty.map(c => runBridgeWorker(c, 1))),
    Promise.all(nonEmpty.map(c => runBridgeWorker(c, 2))),
  ]);

  const d1 = new Map(), d2 = new Map();
  for (const m of pass1Maps) for (const [k, v] of m) d1.set(k, v);
  for (const m of pass2Maps) for (const [k, v] of m) d2.set(k, v);

  for (const row of rows) {
    const h1 = d1.get(row.id);
    const h2 = d2.get(row.id);
    if (!h1 || !h2 || h1 !== h2) {
      throw new Error(`2x live bridge replay determinism failed for ${row.id}`);
    }
    row.metadata.liveBridge2xVerified = true;
    row.metadata.liveBridgeReplayDigest = h1;
  }
}

export async function buildWave12aWasm({outputDir = DEFAULT_OUTPUT_DIR, concurrency = 3} = {}) {
  mkdirSync(outputDir, {recursive: true});
  const catalog = buildWave12aWasmCatalog();
  console.error(`[wave12a-wasm] Built catalog of ${catalog.length} WASM task specs`);

  const compiledCache = new Map();
  const rows = [];
  const errors = [];

  for (const spec of catalog) {
    try {
      const watKey = sha256(spec.wat);
      let built = compiledCache.get(watKey);
      if (!built) {
        built = compileAndVerifyWasmFormats(spec.wat, {
          entry: spec.entry,
          args: spec.args.map(a => (a && typeof a === 'object' && a.$js === 'bigint') ? BigInt(a.value) : a),
          initialMemory: spec.initialMemory ?? [],
          worldSpec: spec.initialWorld ?? null,
        });
        compiledCache.set(watKey, built);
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
          wave: 'wave12a-oss-polyglot-wasm',
          track: 'track-a-wasm-memdiff-compact-ir',
          category: spec.category,
          ...(spec.origin ? {origin: spec.origin} : {}),
          ...(spec.pair_id ? {pairId: spec.pair_id, pairKind: spec.pair_kind, pairRole: spec.pair_role} : {}),
          tokenComparison: built.tokenStats,
        },
      });

      const hasBatchedMultiToolTurn = exported.messages.some(
        m => m.role === 'assistant' && Array.isArray(m.tool_calls) && m.tool_calls.length >= 2,
      );
      const row = {
        schema: exported.schema,
        id: exported.id,
        family: exported.family,
        sourceHash: exported.sourceHash,
        split_component: sha256(`wave12a:${spec.family}`),
        ...(spec.pair_id ? {pair_id: spec.pair_id} : {}),
        task: exported.task,
        messages: exported.messages,
        metadata: {
          ...exported.metadata,
          hasBatchedMultiToolTurn,
        },
      };
      rows.push(row);
    } catch (err) {
      errors.push({id: spec.id, family: spec.family, error: String(err?.message ?? err)});
      console.error(`[wave12a-wasm] ERROR on ${spec.id}: ${err?.message ?? err}`);
    }
  }

  // Verify counterfactual pairs: semantic pairs MUST diverge; format-equivalence pairs MUST match!
  const byPair = new Map();
  for (const r of rows) {
    if (r.pair_id) {
      if (!byPair.has(r.pair_id)) byPair.set(r.pair_id, []);
      byPair.get(r.pair_id).push(r);
    }
  }
  let verifiedPairs = 0;
  let formatEquivPairs = 0;
  let divergingPairs = 0;
  for (const [pid, members] of byPair.entries()) {
    if (members.length !== 2) throw new Error(`Pair ${pid} has ${members.length} members`);
    const [a, b] = members;
    const aLast = a.messages[a.messages.length - 1];
    const bLast = b.messages[b.messages.length - 1];
    const aFinal = typeof aLast.content === 'string' ? aLast.content : (aLast.content.find(p => p.type === 'text')?.text ?? '');
    const bFinal = typeof bLast.content === 'string' ? bLast.content : (bLast.content.find(p => p.type === 'text')?.text ?? '');
    if (a.metadata.pairKind === 'format-equivalence') {
      if (aFinal !== bFinal) throw new Error(`Format-equivalence pair ${pid} diverged!`);
      formatEquivPairs++;
    } else {
      if (aFinal === bFinal) throw new Error(`Semantic counterfactual pair ${pid} failed to diverge!`);
      divergingPairs++;
    }
    verifiedPairs++;
  }

  console.error(`[wave12a-wasm] Exported ${rows.length}/${catalog.length} tasks (${errors.length} errors, ${verifiedPairs} pairs). Running 2x live JS bridge replay (concurrency=${concurrency})...`);
  await verifyAllRowsViaBridge2x(rows, concurrency);

  const byFormat = {'compact-ir': 0, 'flat-wat': 0};
  const byCategory = {};
  const families = new Set();
  let withMemDiffs = 0;
  for (const r of rows) {
    byFormat[r.task.format] = (byFormat[r.task.format] ?? 0) + 1;
    byCategory[r.metadata.category] = (byCategory[r.metadata.category] ?? 0) + 1;
    families.add(r.family);
    if ((r.metadata.memoryDiffBytes ?? 0) > 0) withMemDiffs++;
  }

  const outPath = join(outputDir, 'track_a_wasm.jsonl');
  writeFileSync(outPath, rows.map(r => JSON.stringify(r)).join('\n') + '\n', 'utf8');

  const summary = {
    tasks: rows.length,
    errors: errors.length,
    distinct_families: families.size,
    by_format: byFormat,
    compact_ir_ratio: rows.length ? Math.round((byFormat['compact-ir'] / rows.length) * 1000) / 1000 : 0,
    by_category: byCategory,
    tasks_with_memory_diffs: withMemDiffs,
    verified_pairs: verifiedPairs,
    diverging_pairs: divergingPairs,
    format_equivalence_pairs: formatEquivPairs,
    v8_2x_all_passed: rows.every(r => r.metadata.v8Verified2x && r.metadata.traceAudit?.replayVerified),
    live_bridge_2x_all_passed: rows.every(r => r.metadata.liveBridge2xVerified),
    output_path: outPath,
  };
  writeFileSync(join(outputDir, 'track_a_wasm_summary.json'), JSON.stringify(summary, null, 2) + '\n', 'utf8');
  console.log(JSON.stringify(summary, null, 2));

  if (errors.length > 0 || rows.length < 85 || families.size < 20 || verifiedPairs < 32 || summary.compact_ir_ratio < 0.55) {
    throw new Error(`Wave 12A Track A failed target quotas: ${JSON.stringify(summary)}`);
  }
  return summary;
}

if (process.argv[1] && resolve(process.argv[1]) === __filename) {
  const {values} = parseArgs({
    options: {
      'output-dir': {type: 'string', default: DEFAULT_OUTPUT_DIR},
      concurrency: {type: 'string', default: '3'},
    },
  });
  buildWave12aWasm({
    outputDir: resolve(values['output-dir']),
    concurrency: Number(values.concurrency),
  }).catch(err => {
    console.error(err);
    process.exitCode = 1;
  });
}
