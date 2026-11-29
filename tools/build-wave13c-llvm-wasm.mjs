#!/usr/bin/env node
/**
 * Wave 13C — Move #2: Real LLVM-Compiled C -> wasm32-freestanding Dataset Builder
 *
 * Compiles 26 real C algorithm & mini-library kernels strictly sequentially via:
 *   /home/werg/.local/bin/zig cc -target wasm32-freestanding -Os -nostdlib -fno-builtin
 *     -Wl,--no-entry -Wl,--export=<fn> -Wl,-z,stack-size=4096 -Wl,--initial-memory=65536
 * -> /usr/bin/wasm2wat -> lossless `compact-ir` (~71%) & `flat-wat` (~29%)
 * -> Node V8 WebAssembly.Instance 2x parity + traced linear-memory diff verification.
 */

import {execFileSync} from 'node:child_process';
import {createHash} from 'node:crypto';
import {existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync} from 'node:fs';
import {tmpdir} from 'node:os';
import {dirname, join, resolve} from 'node:path';
import {fileURLToPath} from 'node:url';
import {
  compileAndVerifyWasmFormats,
  exportWasmExample,
} from '../src/training/tinker-wasm.js';

const __filename = fileURLToPath(import.meta.url);
const __dirname = dirname(__filename);
const REPO = resolve(__dirname, '..');
const DEFAULT_OUT_DIR = resolve(REPO, 'runs/wave13c-wasm-lua-jq');

const ZIG_BIN = existsSync('/home/werg/.local/bin/zig') ? '/home/werg/.local/bin/zig' : 'zig';
const WASM2WAT_BIN = existsSync('/usr/bin/wasm2wat') ? '/usr/bin/wasm2wat' : 'wasm2wat';

const sha256 = v => createHash('sha256').update(typeof v === 'string' ? v : JSON.stringify(v)).digest('hex');

function utf8Hex(str) {
  return Buffer.from(str, 'utf8').toString('hex');
}

function u8Hex(bytes) {
  return Buffer.from(bytes.map(b => b & 0xff)).toString('hex');
}

function i32Hex(nums) {
  const buf = Buffer.alloc(nums.length * 4);
  for (let i = 0; i < nums.length; i++) buf.writeInt32LE(nums[i] | 0, i * 4);
  return buf.toString('hex');
}

function u32Hex(nums) {
  const buf = Buffer.alloc(nums.length * 4);
  for (let i = 0; i < nums.length; i++) buf.writeUInt32LE(nums[i] >>> 0, i * 4);
  return buf.toString('hex');
}

function compileCToWat(cSource, exportNames) {
  const dir = mkdtempSync(join(tmpdir(), 'w13c-llvm-wasm-'));
  try {
    const cPath = join(dir, 'mod.c');
    const wasmPath = join(dir, 'mod.wasm');
    writeFileSync(cPath, cSource, 'utf8');
    const args = [
      'cc',
      '-target', 'wasm32-freestanding',
      '-Os',
      '-nostdlib',
      '-fno-builtin',
      '-Wl,--no-entry',
      '-Wl,-z,stack-size=4096',
      '-Wl,--initial-memory=65536',
    ];
    for (const fn of exportNames) {
      args.push(`-Wl,--export=${fn}`);
    }
    args.push('-o', wasmPath, cPath);
    execFileSync(ZIG_BIN, args, {stdio: ['ignore', 'pipe', 'pipe'], timeout: 30000});
    const wat = execFileSync(WASM2WAT_BIN, [wasmPath], {
      stdio: ['ignore', 'pipe', 'pipe'],
      timeout: 15000,
      maxBuffer: 16 * 1024 * 1024,
    }).toString('utf8').trim();
    const wasmBytes = new Uint8Array(readFileSync(wasmPath));
    return {wat, wasmBytes};
  } finally {
    rmSync(dir, {recursive: true, force: true});
  }
}

function buildModuleCatalog() {
  return [
    // =========================================================================
    // GROUP A: CHECKSUMS & HASHES (7 families, 34 tasks, 17 pairs)
    // =========================================================================
    {
      family: 'wave13c-llvm-crc32',
      category: 'checksum_hash',
      exports: ['crc32_calc'],
      cSource: `
#include <stdint.h>
uint32_t crc32_calc(const uint8_t *buf, uint32_t len) {
    uint32_t crc = 0xFFFFFFFFu;
    for (uint32_t i = 0; i < len; i++) {
        crc ^= buf[i];
        for (int j = 0; j < 8; j++) {
            crc = (crc >> 1) ^ (0xEDB88320u & (uint32_t)(-(int32_t)(crc & 1u)));
        }
    }
    return ~crc;
}
`,
      pairs: [
        {
          kind: 'byte-flip',
          a: {entry: 'crc32_calc', args: [4096, 4], initialMemory: [{offset: 4096, hex: utf8Hex('test')}], format: 'compact-ir'},
          b: {entry: 'crc32_calc', args: [4096, 4], initialMemory: [{offset: 4096, hex: utf8Hex('tesu')}], format: 'compact-ir'},
        },
        {
          kind: 'empty-vs-nonempty',
          a: {entry: 'crc32_calc', args: [4096, 0], initialMemory: [{offset: 4096, hex: utf8Hex('abc')}], format: 'compact-ir'},
          b: {entry: 'crc32_calc', args: [4096, 3], initialMemory: [{offset: 4096, hex: utf8Hex('abc')}], format: 'compact-ir'},
        },
        {
          kind: 'format-split',
          a: {entry: 'crc32_calc', args: [4128, 5], initialMemory: [{offset: 4128, hex: utf8Hex('hello')}], format: 'flat-wat'},
          b: {entry: 'crc32_calc', args: [4128, 5], initialMemory: [{offset: 4128, hex: utf8Hex('world')}], format: 'flat-wat'},
        },
      ],
    },
    {
      family: 'wave13c-llvm-fnv1a',
      category: 'checksum_hash',
      exports: ['fnv1a_32', 'fnv1a_64'],
      cSource: `
#include <stdint.h>
uint32_t fnv1a_32(const uint8_t *buf, uint32_t len) {
    uint32_t h = 2166136261u;
    for (uint32_t i = 0; i < len; i++) {
        h ^= buf[i];
        h *= 16777619u;
    }
    return h;
}
uint64_t fnv1a_64(const uint8_t *buf, uint32_t len) {
    uint64_t h = 14695981039346656037ULL;
    for (uint32_t i = 0; i < len; i++) {
        h ^= (uint64_t)buf[i];
        h *= 1099511628211ULL;
    }
    return h;
}
`,
      pairs: [
        {
          kind: 'fnv32-case-flip',
          a: {entry: 'fnv1a_32', args: [4096, 4], initialMemory: [{offset: 4096, hex: utf8Hex('wasm')}], format: 'compact-ir'},
          b: {entry: 'fnv1a_32', args: [4096, 4], initialMemory: [{offset: 4096, hex: utf8Hex('WASM')}], format: 'compact-ir'},
        },
        {
          kind: 'fnv64-byte-flip',
          a: {entry: 'fnv1a_64', args: [4096, 5], initialMemory: [{offset: 4096, hex: utf8Hex('alpha')}], format: 'compact-ir'},
          b: {entry: 'fnv1a_64', args: [4096, 5], initialMemory: [{offset: 4096, hex: utf8Hex('alphb')}], format: 'compact-ir'},
        },
        {
          kind: 'fnv32-flat-wat',
          a: {entry: 'fnv1a_32', args: [4200, 3], initialMemory: [{offset: 4200, hex: utf8Hex('foo')}], format: 'flat-wat'},
          b: {entry: 'fnv1a_32', args: [4200, 3], initialMemory: [{offset: 4200, hex: utf8Hex('bar')}], format: 'flat-wat'},
        },
      ],
    },
    {
      family: 'wave13c-llvm-djb2',
      category: 'checksum_hash',
      exports: ['djb2_hash'],
      cSource: `
#include <stdint.h>
uint32_t djb2_hash(const uint8_t *buf, uint32_t len, uint32_t xor_mode) {
    uint32_t h = 5381u;
    for (uint32_t i = 0; i < len; i++) {
        if (xor_mode) {
            h = ((h << 5) + h) ^ buf[i];
        } else {
            h = ((h << 5) + h) + buf[i];
        }
    }
    return h;
}
`,
      pairs: [
        {
          kind: 'add-vs-xor-mode',
          a: {entry: 'djb2_hash', args: [4096, 4, 0], initialMemory: [{offset: 4096, hex: utf8Hex('llvm')}], format: 'compact-ir'},
          b: {entry: 'djb2_hash', args: [4096, 4, 1], initialMemory: [{offset: 4096, hex: utf8Hex('llvm')}], format: 'compact-ir'},
        },
        {
          kind: 'compact-ir-len-flip',
          a: {entry: 'djb2_hash', args: [4096, 3, 0], initialMemory: [{offset: 4096, hex: utf8Hex('key9')}], format: 'compact-ir'},
          b: {entry: 'djb2_hash', args: [4096, 4, 0], initialMemory: [{offset: 4096, hex: utf8Hex('key9')}], format: 'compact-ir'},
        },
      ],
    },
    {
      family: 'wave13c-llvm-adler32',
      category: 'checksum_hash',
      exports: ['adler32_calc'],
      cSource: `
#include <stdint.h>
uint32_t adler32_calc(const uint8_t *buf, uint32_t len) {
    uint32_t a = 1u, b = 0u;
    for (uint32_t i = 0; i < len; i++) {
        a = (a + buf[i]) % 65521u;
        b = (b + a) % 65521u;
    }
    return (b << 16) | a;
}
`,
      pairs: [
        {
          kind: 'order-sensitivity',
          a: {entry: 'adler32_calc', args: [4096, 4], initialMemory: [{offset: 4096, hex: utf8Hex('abcd')}], format: 'compact-ir'},
          b: {entry: 'adler32_calc', args: [4096, 4], initialMemory: [{offset: 4096, hex: utf8Hex('dcba')}], format: 'compact-ir'},
        },
        {
          kind: 'flat-wat-zero-vs-ff',
          a: {entry: 'adler32_calc', args: [4096, 4], initialMemory: [{offset: 4096, hex: u8Hex([0, 0, 0, 0])}], format: 'flat-wat'},
          b: {entry: 'adler32_calc', args: [4096, 4], initialMemory: [{offset: 4096, hex: u8Hex([255, 255, 255, 255])}], format: 'flat-wat'},
        },
      ],
    },
    {
      family: 'wave13c-llvm-murmur3',
      category: 'checksum_hash',
      exports: ['murmur3_32'],
      cSource: `
#include <stdint.h>
static inline uint32_t rotl32(uint32_t x, uint32_t r) {
    return (x << r) | (x >> (32u - r));
}
uint32_t murmur3_32(const uint8_t *data, uint32_t len, uint32_t seed) {
    uint32_t h = seed;
    uint32_t nblocks = len >> 2;
    for (uint32_t i = 0; i < nblocks; i++) {
        uint32_t o = i << 2;
        uint32_t k = (uint32_t)data[o] | ((uint32_t)data[o + 1] << 8)
                   | ((uint32_t)data[o + 2] << 16) | ((uint32_t)data[o + 3] << 24);
        k *= 0xcc9e2d51u;
        k = rotl32(k, 15u);
        k *= 0x1b873593u;
        h ^= k;
        h = rotl32(h, 13u);
        h = h * 5u + 0xe6546b64u;
    }
    uint32_t tail = nblocks << 2;
    uint32_t k1 = 0u;
    uint32_t rem = len & 3u;
    if (rem >= 3u) k1 ^= (uint32_t)data[tail + 2] << 16;
    if (rem >= 2u) k1 ^= (uint32_t)data[tail + 1] << 8;
    if (rem >= 1u) {
        k1 ^= (uint32_t)data[tail];
        k1 *= 0xcc9e2d51u;
        k1 = rotl32(k1, 15u);
        k1 *= 0x1b873593u;
        h ^= k1;
    }
    h ^= len;
    h ^= h >> 16;
    h *= 0x85ebca6bu;
    h ^= h >> 13;
    h *= 0xc2b2ae35u;
    h ^= h >> 16;
    return h;
}
`,
      pairs: [
        {
          kind: 'seed-flip',
          a: {entry: 'murmur3_32', args: [4096, 4, 0], initialMemory: [{offset: 4096, hex: utf8Hex('abcd')}], format: 'compact-ir'},
          b: {entry: 'murmur3_32', args: [4096, 4, 42], initialMemory: [{offset: 4096, hex: utf8Hex('abcd')}], format: 'compact-ir'},
        },
        {
          kind: 'tail-1-vs-3-bytes',
          a: {entry: 'murmur3_32', args: [4096, 5, 1], initialMemory: [{offset: 4096, hex: utf8Hex('abcdefg')}], format: 'compact-ir'},
          b: {entry: 'murmur3_32', args: [4096, 7, 1], initialMemory: [{offset: 4096, hex: utf8Hex('abcdefg')}], format: 'compact-ir'},
        },
        {
          kind: 'flat-wat-tail-2',
          a: {entry: 'murmur3_32', args: [4096, 6, 7], initialMemory: [{offset: 4096, hex: utf8Hex('hi_mom')}], format: 'flat-wat'},
          b: {entry: 'murmur3_32', args: [4096, 6, 7], initialMemory: [{offset: 4096, hex: utf8Hex('hi_dad')}], format: 'flat-wat'},
        },
      ],
    },
    {
      family: 'wave13c-llvm-xxhash32',
      category: 'checksum_hash',
      exports: ['xxh32_small'],
      cSource: `
#include <stdint.h>
static inline uint32_t rotl32(uint32_t x, uint32_t r) {
    return (x << r) | (x >> (32u - r));
}
uint32_t xxh32_small(const uint8_t *buf, uint32_t len, uint32_t seed) {
    uint32_t h = seed + 374761393u + len;
    uint32_t i = 0;
    while (i + 4u <= len) {
        uint32_t lane = (uint32_t)buf[i] | ((uint32_t)buf[i + 1] << 8)
                      | ((uint32_t)buf[i + 2] << 16) | ((uint32_t)buf[i + 3] << 24);
        h += lane * 3266489917u;
        h = rotl32(h, 17u) * 668265263u;
        i += 4u;
    }
    while (i < len) {
        h += (uint32_t)buf[i] * 374761393u;
        h = rotl32(h, 11u) * 2654435761u;
        i++;
    }
    h ^= h >> 15;
    h *= 2246822519u;
    h ^= h >> 13;
    h *= 3266489917u;
    h ^= h >> 16;
    return h;
}
`,
      pairs: [
        {
          kind: 'lane-plus-tail',
          a: {entry: 'xxh32_small', args: [4096, 5, 0], initialMemory: [{offset: 4096, hex: utf8Hex('hello')}], format: 'compact-ir'},
          b: {entry: 'xxh32_small', args: [4096, 5, 99], initialMemory: [{offset: 4096, hex: utf8Hex('hello')}], format: 'compact-ir'},
        },
        {
          kind: 'sub-lane-bytes',
          a: {entry: 'xxh32_small', args: [4096, 3, 7], initialMemory: [{offset: 4096, hex: utf8Hex('xyz')}], format: 'compact-ir'},
          b: {entry: 'xxh32_small', args: [4096, 2, 7], initialMemory: [{offset: 4096, hex: utf8Hex('xyz')}], format: 'compact-ir'},
        },
      ],
    },
    {
      family: 'wave13c-llvm-sha256-step',
      category: 'checksum_hash',
      exports: ['sha256_round'],
      cSource: `
#include <stdint.h>
static inline uint32_t rotr32(uint32_t x, uint32_t n) {
    return (x >> n) | (x << (32u - n));
}
uint32_t sha256_round(uint32_t *st, uint32_t k, uint32_t w) {
    uint32_t a = st[0], b = st[1], c = st[2], d = st[3];
    uint32_t e = st[4], f = st[5], g = st[6], h = st[7];
    uint32_t s1 = rotr32(e, 6u) ^ rotr32(e, 11u) ^ rotr32(e, 25u);
    uint32_t ch = (e & f) ^ ((~e) & g);
    uint32_t t1 = h + s1 + ch + k + w;
    uint32_t s0 = rotr32(a, 2u) ^ rotr32(a, 13u) ^ rotr32(a, 22u);
    uint32_t maj = (a & b) ^ (a & c) ^ (b & c);
    uint32_t t2 = s0 + maj;
    st[7] = g; st[6] = f; st[5] = e; st[4] = d + t1;
    st[3] = c; st[2] = b; st[1] = a; st[0] = t1 + t2;
    return st[0];
}
`,
      pairs: [
        {
          kind: 'word-flip-state-diff',
          a: {
            entry: 'sha256_round',
            args: [4096, 0x428a2f98, 0x61626380],
            initialMemory: [{offset: 4096, hex: u32Hex([0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a, 0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19])}],
            format: 'compact-ir',
          },
          b: {
            entry: 'sha256_round',
            args: [4096, 0x428a2f98, 0x61626381],
            initialMemory: [{offset: 4096, hex: u32Hex([0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a, 0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19])}],
            format: 'compact-ir',
          },
        },
        {
          kind: 'flat-wat-const-flip',
          a: {
            entry: 'sha256_round',
            args: [4224, 0x71374491, 0x00000001],
            initialMemory: [{offset: 4224, hex: u32Hex([1, 2, 3, 4, 5, 6, 7, 8])}],
            format: 'flat-wat',
          },
          b: {
            entry: 'sha256_round',
            args: [4224, 0xb5c0fbcf, 0x00000001],
            initialMemory: [{offset: 4224, hex: u32Hex([1, 2, 3, 4, 5, 6, 7, 8])}],
            format: 'flat-wat',
          },
        },
      ],
    },

    // =========================================================================
    // GROUP B: ENCODERS / DECODERS & LINEAR MEMORY (7 families, 34 tasks, 17 pairs)
    // =========================================================================
    {
      family: 'wave13c-llvm-base64',
      category: 'codec_memory',
      exports: ['b64_encode', 'b64_decode'],
      cSource: `
#include <stdint.h>
static uint8_t b64_ch(uint32_t v) {
    if (v < 26u) return (uint8_t)('A' + v);
    if (v < 52u) return (uint8_t)('a' + (v - 26u));
    if (v < 62u) return (uint8_t)('0' + (v - 52u));
    return v == 62u ? '+' : '/';
}
static int32_t b64_val(uint8_t c) {
    if (c >= 'A' && c <= 'Z') return c - 'A';
    if (c >= 'a' && c <= 'z') return c - 'a' + 26;
    if (c >= '0' && c <= '9') return c - '0' + 52;
    if (c == '+') return 62;
    if (c == '/') return 63;
    return -1;
}
uint32_t b64_encode(const uint8_t *in, uint32_t len, uint8_t *out) {
    uint32_t i = 0, o = 0;
    while (i < len) {
        uint32_t a = in[i++];
        uint32_t has_b = i < len;
        uint32_t b = has_b ? in[i++] : 0u;
        uint32_t has_c = i < len;
        uint32_t c = has_c ? in[i++] : 0u;
        uint32_t t = (a << 16) | (b << 8) | c;
        out[o++] = b64_ch((t >> 18) & 63u);
        out[o++] = b64_ch((t >> 12) & 63u);
        out[o++] = has_b ? b64_ch((t >> 6) & 63u) : '=';
        out[o++] = has_c ? b64_ch(t & 63u) : '=';
    }
    return o;
}
int32_t b64_decode(const uint8_t *in, uint32_t len, uint8_t *out) {
    if ((len & 3u) != 0u) return -1;
    uint32_t o = 0;
    for (uint32_t i = 0; i < len; i += 4u) {
        int32_t v0 = b64_val(in[i]);
        int32_t v1 = b64_val(in[i + 1]);
        int32_t p2 = in[i + 2] == '=';
        int32_t p3 = in[i + 3] == '=';
        int32_t v2 = p2 ? 0 : b64_val(in[i + 2]);
        int32_t v3 = p3 ? 0 : b64_val(in[i + 3]);
        if (v0 < 0 || v1 < 0 || v2 < 0 || v3 < 0) return -1;
        uint32_t t = ((uint32_t)v0 << 18) | ((uint32_t)v1 << 12) | ((uint32_t)v2 << 6) | (uint32_t)v3;
        out[o++] = (uint8_t)((t >> 16) & 0xFFu);
        if (!p2) out[o++] = (uint8_t)((t >> 8) & 0xFFu);
        if (!p3) out[o++] = (uint8_t)(t & 0xFFu);
    }
    return (int32_t)o;
}
`,
      pairs: [
        {
          kind: 'padding-2-vs-1',
          a: {entry: 'b64_encode', args: [4096, 1, 4224], initialMemory: [{offset: 4096, hex: utf8Hex('M')}], format: 'compact-ir'},
          b: {entry: 'b64_encode', args: [4096, 2, 4224], initialMemory: [{offset: 4096, hex: utf8Hex('Ma')}], format: 'compact-ir'},
        },
        {
          kind: 'decode-valid-vs-invalid',
          a: {entry: 'b64_decode', args: [4096, 4, 4224], initialMemory: [{offset: 4096, hex: utf8Hex('TWFu')}], format: 'compact-ir'},
          b: {entry: 'b64_decode', args: [4096, 4, 4224], initialMemory: [{offset: 4096, hex: utf8Hex('TW!u')}], format: 'compact-ir'},
        },
        {
          kind: 'flat-wat-encode-3-vs-4',
          a: {entry: 'b64_encode', args: [4096, 3, 4224], initialMemory: [{offset: 4096, hex: utf8Hex('Man!')}], format: 'flat-wat'},
          b: {entry: 'b64_encode', args: [4096, 4, 4224], initialMemory: [{offset: 4096, hex: utf8Hex('Man!')}], format: 'flat-wat'},
        },
      ],
    },
    {
      family: 'wave13c-llvm-hex',
      category: 'codec_memory',
      exports: ['hex_encode', 'hex_decode'],
      cSource: `
#include <stdint.h>
static uint8_t nib_to_hex(uint8_t n, uint32_t upper) {
    return n < 10 ? (uint8_t)('0' + n) : (uint8_t)((upper ? 'A' : 'a') + (n - 10));
}
static int32_t hex_to_nib(uint8_t c) {
    if (c >= '0' && c <= '9') return c - '0';
    if (c >= 'a' && c <= 'f') return c - 'a' + 10;
    if (c >= 'A' && c <= 'F') return c - 'A' + 10;
    return -1;
}
uint32_t hex_encode(const uint8_t *in, uint32_t len, uint8_t *out, uint32_t upper) {
    for (uint32_t i = 0; i < len; i++) {
        out[i * 2] = nib_to_hex(in[i] >> 4, upper);
        out[i * 2 + 1] = nib_to_hex(in[i] & 0x0Fu, upper);
    }
    return len * 2u;
}
int32_t hex_decode(const uint8_t *in, uint32_t len, uint8_t *out) {
    if ((len & 1u) != 0u) return -1;
    for (uint32_t i = 0; i < len; i += 2u) {
        int32_t hi = hex_to_nib(in[i]);
        int32_t lo = hex_to_nib(in[i + 1]);
        if (hi < 0 || lo < 0) return -2;
        out[i >> 1] = (uint8_t)((hi << 4) | lo);
    }
    return (int32_t)(len >> 1);
}
`,
      pairs: [
        {
          kind: 'upper-vs-lower-case',
          a: {entry: 'hex_encode', args: [4096, 3, 4224, 0], initialMemory: [{offset: 4096, hex: '0afe42'}], format: 'compact-ir'},
          b: {entry: 'hex_encode', args: [4096, 3, 4224, 1], initialMemory: [{offset: 4096, hex: '0afe42'}], format: 'compact-ir'},
        },
        {
          kind: 'decode-mixed-vs-bad-char',
          a: {entry: 'hex_decode', args: [4096, 6, 4224], initialMemory: [{offset: 4096, hex: utf8Hex('deAD05')}], format: 'flat-wat'},
          b: {entry: 'hex_decode', args: [4096, 6, 4224], initialMemory: [{offset: 4096, hex: utf8Hex('deGZ05')}], format: 'flat-wat'},
        },
      ],
    },
    {
      family: 'wave13c-llvm-utf8',
      category: 'codec_memory',
      exports: ['utf8_decode'],
      cSource: `
#include <stdint.h>
int32_t utf8_decode(const uint8_t *buf, uint32_t len, uint32_t *out_cps) {
    uint32_t i = 0, n = 0;
    while (i < len) {
        uint8_t b0 = buf[i];
        if (b0 < 0x80u) {
            out_cps[n++] = b0;
            i += 1u;
        } else if ((b0 & 0xE0u) == 0xC0u) {
            if (i + 1u >= len) return -1;
            uint8_t b1 = buf[i + 1];
            if ((b1 & 0xC0u) != 0x80u) return -2;
            uint32_t cp = ((uint32_t)(b0 & 0x1Fu) << 6) | (uint32_t)(b1 & 0x3Fu);
            if (cp < 0x80u) return -3;
            out_cps[n++] = cp;
            i += 2u;
        } else if ((b0 & 0xF0u) == 0xE0u) {
            if (i + 2u >= len) return -1;
            uint8_t b1 = buf[i + 1], b2 = buf[i + 2];
            if ((b1 & 0xC0u) != 0x80u || (b2 & 0xC0u) != 0x80u) return -2;
            uint32_t cp = ((uint32_t)(b0 & 0x0Fu) << 12) | ((uint32_t)(b1 & 0x3Fu) << 6) | (uint32_t)(b2 & 0x3Fu);
            if (cp < 0x800u || (cp >= 0xD800u && cp <= 0xDFFFu)) return -3;
            out_cps[n++] = cp;
            i += 3u;
        } else {
            return -4;
        }
    }
    return (int32_t)n;
}
`,
      pairs: [
        {
          kind: 'multibyte-valid-vs-overlong',
          a: {entry: 'utf8_decode', args: [4096, 6, 4224], initialMemory: [{offset: 4096, hex: u8Hex([0x41, 0xC3, 0xA9, 0xE2, 0x82, 0xAC])}], format: 'compact-ir'},
          b: {entry: 'utf8_decode', args: [4096, 3, 4224], initialMemory: [{offset: 4096, hex: u8Hex([0x41, 0xC0, 0xAF])}], format: 'compact-ir'},
        },
        {
          kind: 'bad-continuation-vs-truncated',
          a: {entry: 'utf8_decode', args: [4096, 3, 4224], initialMemory: [{offset: 4096, hex: u8Hex([0x41, 0xC3, 0x20])}], format: 'compact-ir'},
          b: {entry: 'utf8_decode', args: [4096, 2, 4224], initialMemory: [{offset: 4096, hex: u8Hex([0x41, 0xC3])}], format: 'compact-ir'},
        },
        {
          kind: 'flat-wat-ascii-vs-2byte',
          a: {entry: 'utf8_decode', args: [4096, 3, 4224], initialMemory: [{offset: 4096, hex: utf8Hex('hi!')}], format: 'flat-wat'},
          b: {entry: 'utf8_decode', args: [4096, 3, 4224], initialMemory: [{offset: 4096, hex: u8Hex([0xC2, 0xA2, 0x21])}], format: 'flat-wat'},
        },
      ],
    },
    {
      family: 'wave13c-llvm-varint',
      category: 'codec_memory',
      exports: ['uleb_encode', 'zigzag_decode_vec'],
      cSource: `
#include <stdint.h>
uint32_t uleb_encode(uint32_t val, uint8_t *out) {
    uint32_t n = 0;
    do {
        uint8_t b = (uint8_t)(val & 0x7Fu);
        val >>= 7;
        if (val != 0u) b |= 0x80u;
        out[n++] = b;
    } while (val != 0u);
    return n;
}
int32_t zigzag_decode_vec(const uint8_t *in, uint32_t len, int32_t *out) {
    uint32_t i = 0, count = 0;
    while (i < len) {
        uint32_t u = 0, shift = 0;
        while (i < len) {
            uint8_t b = in[i++];
            u |= (uint32_t)(b & 0x7Fu) << shift;
            if ((b & 0x80u) == 0u) break;
            shift += 7u;
            if (shift >= 35u) return -1;
        }
        out[count++] = (int32_t)((u >> 1) ^ (uint32_t)(-(int32_t)(u & 1u)));
    }
    return (int32_t)count;
}
`,
      pairs: [
        {
          kind: 'leb-boundary-127-vs-128',
          a: {entry: 'uleb_encode', args: [127, 4096], format: 'compact-ir'},
          b: {entry: 'uleb_encode', args: [128, 4096], format: 'compact-ir'},
        },
        {
          kind: 'zigzag-signed-stream',
          a: {entry: 'zigzag_decode_vec', args: [4096, 4, 4224], initialMemory: [{offset: 4096, hex: u8Hex([0, 1, 2, 3])}], format: 'compact-ir'},
          b: {entry: 'zigzag_decode_vec', args: [4096, 4, 4224], initialMemory: [{offset: 4096, hex: u8Hex([0x7F, 0x80, 0x01, 0x05])}], format: 'compact-ir'},
        },
        {
          kind: 'flat-wat-large-uleb',
          a: {entry: 'uleb_encode', args: [16383, 4096], format: 'flat-wat'},
          b: {entry: 'uleb_encode', args: [16384, 4096], format: 'flat-wat'},
        },
      ],
    },
    {
      family: 'wave13c-llvm-rle',
      category: 'codec_memory',
      exports: ['rle_encode', 'rle_decode'],
      cSource: `
#include <stdint.h>
uint32_t rle_encode(const uint8_t *in, uint32_t len, uint8_t *out) {
    uint32_t i = 0, o = 0;
    while (i < len) {
        uint8_t cur = in[i];
        uint32_t run = 1;
        while (i + run < len && in[i + run] == cur && run < 255u) run++;
        out[o++] = (uint8_t)run;
        out[o++] = cur;
        i += run;
    }
    return o;
}
int32_t rle_decode(const uint8_t *in, uint32_t len, uint8_t *out, uint32_t max_out) {
    if ((len & 1u) != 0u) return -1;
    uint32_t o = 0;
    for (uint32_t i = 0; i < len; i += 2u) {
        uint32_t cnt = in[i];
        uint8_t val = in[i + 1];
        if (o + cnt > max_out) return -2;
        for (uint32_t k = 0; k < cnt; k++) out[o++] = val;
    }
    return (int32_t)o;
}
`,
      pairs: [
        {
          kind: 'runs-vs-alternating',
          a: {entry: 'rle_encode', args: [4096, 6, 4224], initialMemory: [{offset: 4096, hex: utf8Hex('AAABBC')}], format: 'compact-ir'},
          b: {entry: 'rle_encode', args: [4096, 6, 4224], initialMemory: [{offset: 4096, hex: utf8Hex('ABABAB')}], format: 'compact-ir'},
        },
        {
          kind: 'decode-ok-vs-overflow',
          a: {entry: 'rle_decode', args: [4096, 4, 4224, 10], initialMemory: [{offset: 4096, hex: u8Hex([3, 0x41, 2, 0x42])}], format: 'compact-ir'},
          b: {entry: 'rle_decode', args: [4096, 4, 4224, 4], initialMemory: [{offset: 4096, hex: u8Hex([3, 0x41, 2, 0x42])}], format: 'compact-ir'},
        },
      ],
    },
    {
      family: 'wave13c-llvm-lz77-mini',
      category: 'codec_memory',
      exports: ['lz_decompress'],
      cSource: `
#include <stdint.h>
// Format: byte tag. If tag < 128: literal run of (tag + 1) bytes follows.
// If tag >= 128: back-reference len = (tag - 128) + 2, next byte = distance (1..255).
int32_t lz_decompress(const uint8_t *in, uint32_t len, uint8_t *out) {
    uint32_t i = 0, o = 0;
    while (i < len) {
        uint8_t tag = in[i++];
        if (tag < 128u) {
            uint32_t lit = (uint32_t)tag + 1u;
            if (i + lit > len) return -1;
            for (uint32_t k = 0; k < lit; k++) out[o++] = in[i++];
        } else {
            if (i >= len) return -2;
            uint32_t mlen = (uint32_t)(tag - 128u) + 2u;
            uint32_t dist = in[i++];
            if (dist == 0u || dist > o) return -3;
            for (uint32_t k = 0; k < mlen; k++) {
                out[o] = out[o - dist];
                o++;
            }
        }
    }
    return (int32_t)o;
}
`,
      pairs: [
        {
          kind: 'overlap-repeat-vs-non-overlap',
          a: {entry: 'lz_decompress', args: [4096, 5, 4224], initialMemory: [{offset: 4096, hex: u8Hex([1, 0x61, 0x62, 130, 2])}], format: 'compact-ir'},
          b: {entry: 'lz_decompress', args: [4096, 5, 4224], initialMemory: [{offset: 4096, hex: u8Hex([1, 0x61, 0x62, 130, 1])}], format: 'compact-ir'},
        },
        {
          kind: 'bad-distance-error',
          a: {entry: 'lz_decompress', args: [4096, 4, 4224], initialMemory: [{offset: 4096, hex: u8Hex([0, 0x7A, 128, 5])}], format: 'compact-ir'},
          b: {entry: 'lz_decompress', args: [4096, 4, 4224], initialMemory: [{offset: 4096, hex: u8Hex([0, 0x7A, 128, 1])}], format: 'compact-ir'},
        },
      ],
    },
    {
      family: 'wave13c-llvm-endian-pack',
      category: 'codec_memory',
      exports: ['pack_frame'],
      cSource: `
#include <stdint.h>
uint32_t pack_frame(uint8_t *out, uint16_t magic, uint32_t seq, uint16_t flags, uint32_t big_endian) {
    if (big_endian) {
        out[0] = (uint8_t)(magic >> 8);
        out[1] = (uint8_t)(magic & 0xFFu);
        out[2] = (uint8_t)(seq >> 24);
        out[3] = (uint8_t)((seq >> 16) & 0xFFu);
        out[4] = (uint8_t)((seq >> 8) & 0xFFu);
        out[5] = (uint8_t)(seq & 0xFFu);
        out[6] = (uint8_t)(flags >> 8);
        out[7] = (uint8_t)(flags & 0xFFu);
    } else {
        out[0] = (uint8_t)(magic & 0xFFu);
        out[1] = (uint8_t)(magic >> 8);
        out[2] = (uint8_t)(seq & 0xFFu);
        out[3] = (uint8_t)((seq >> 8) & 0xFFu);
        out[4] = (uint8_t)((seq >> 16) & 0xFFu);
        out[5] = (uint8_t)(seq >> 24);
        out[6] = (uint8_t)(flags & 0xFFu);
        out[7] = (uint8_t)(flags >> 8);
    }
    uint8_t cks = 0;
    for (int i = 0; i < 8; i++) cks ^= out[i];
    out[8] = cks;
    return cks;
}
`,
      pairs: [
        {
          kind: 'le-vs-be-memory-diff',
          a: {entry: 'pack_frame', args: [4096, 0xCAFE, 0x01020304, 0x00A5, 0], format: 'compact-ir'},
          b: {entry: 'pack_frame', args: [4096, 0xCAFE, 0x01020304, 0x00A5, 1], format: 'compact-ir'},
        },
        {
          kind: 'flat-wat-flags-flip',
          a: {entry: 'pack_frame', args: [4224, 0x1234, 0x11223344, 0x0001, 1], format: 'flat-wat'},
          b: {entry: 'pack_frame', args: [4224, 0x1234, 0x11223344, 0x8001, 1], format: 'flat-wat'},
        },
      ],
    },

    // =========================================================================
    // GROUP C: PARSERS & SCANNERS (6 families, 28 tasks, 14 pairs)
    // =========================================================================
    {
      family: 'wave13c-llvm-json-scan',
      category: 'parser_scanner',
      exports: ['json_scan_tokens'],
      cSource: String.raw`
#include <stdint.h>
// Emits (kind, start, len) triples into out_toks:
// 1=OBJ_START, 2=OBJ_END, 3=STRING, 4=NUMBER, 5=PRIM (true/false/null)
int32_t json_scan_tokens(const uint8_t *s, uint32_t len, int32_t *out) {
    uint32_t i = 0, count = 0;
    while (i < len) {
        uint8_t c = s[i];
        if (c == ' ' || c == '\t' || c == '\n' || c == ':' || c == ',') {
            i++;
        } else if (c == '{') {
            out[count * 3] = 1; out[count * 3 + 1] = (int32_t)i; out[count * 3 + 2] = 1;
            count++; i++;
        } else if (c == '}') {
            out[count * 3] = 2; out[count * 3 + 1] = (int32_t)i; out[count * 3 + 2] = 1;
            count++; i++;
        } else if (c == '"') {
            uint32_t start = ++i;
            while (i < len && s[i] != '"') {
                if (s[i] == '\\' && i + 1 < len) i += 2;
                else i++;
            }
            if (i >= len) return -1;
            out[count * 3] = 3; out[count * 3 + 1] = (int32_t)start; out[count * 3 + 2] = (int32_t)(i - start);
            count++; i++;
        } else if (c == '-' || (c >= '0' && c <= '9')) {
            uint32_t start = i++;
            while (i < len && s[i] >= '0' && s[i] <= '9') i++;
            out[count * 3] = 4; out[count * 3 + 1] = (int32_t)start; out[count * 3 + 2] = (int32_t)(i - start);
            count++;
        } else if (c == 't' || c == 'f' || c == 'n') {
            uint32_t start = i++;
            while (i < len && s[i] >= 'a' && s[i] <= 'z') i++;
            out[count * 3] = 5; out[count * 3 + 1] = (int32_t)start; out[count * 3 + 2] = (int32_t)(i - start);
            count++;
        } else {
            return -2;
        }
    }
    return (int32_t)count;
}
`,
      pairs: [
        {
          kind: 'valid-vs-unterminated-str',
          a: {entry: 'json_scan_tokens', args: [4096, 13, 4224], initialMemory: [{offset: 4096, hex: utf8Hex('{"a":42,"b":1}')}], format: 'compact-ir'},
          b: {entry: 'json_scan_tokens', args: [4096, 9, 4224], initialMemory: [{offset: 4096, hex: utf8Hex('{"a":"xyz')}], format: 'compact-ir'},
        },
        {
          kind: 'escaped-quote-vs-prim',
          a: {entry: 'json_scan_tokens', args: [4096, 12, 4224], initialMemory: [{offset: 4096, hex: utf8Hex('{"k":"a\\"b"}')}], format: 'compact-ir'},
          b: {entry: 'json_scan_tokens', args: [4096, 10, 4224], initialMemory: [{offset: 4096, hex: utf8Hex('{"k":true}')}], format: 'compact-ir'},
        },
        {
          kind: 'flat-wat-bad-char',
          a: {entry: 'json_scan_tokens', args: [4096, 8, 4224], initialMemory: [{offset: 4096, hex: utf8Hex('{"x":-7}')}], format: 'flat-wat'},
          b: {entry: 'json_scan_tokens', args: [4096, 8, 4224], initialMemory: [{offset: 4096, hex: utf8Hex('{"x":@7}')}], format: 'flat-wat'},
        },
      ],
    },
    {
      family: 'wave13c-llvm-csv-parse',
      category: 'parser_scanner',
      exports: ['csv_split_spans'],
      cSource: `
#include <stdint.h>
// Writes (offset, length) pairs for each CSV field into out_spans.
int32_t csv_split_spans(const uint8_t *s, uint32_t len, int32_t *out) {
    uint32_t i = 0, fields = 0;
    while (i <= len) {
        if (i < len && s[i] == '"') {
            uint32_t start = ++i;
            while (i < len && s[i] != '"') i++;
            if (i >= len) return -1;
            out[fields * 2] = (int32_t)start;
            out[fields * 2 + 1] = (int32_t)(i - start);
            fields++;
            i++; // skip closing quote
            if (i < len && s[i] == ',') i++;
            else break;
        } else {
            uint32_t start = i;
            while (i < len && s[i] != ',') i++;
            out[fields * 2] = (int32_t)start;
            out[fields * 2 + 1] = (int32_t)(i - start);
            fields++;
            if (i < len && s[i] == ',') i++;
            else break;
        }
    }
    return (int32_t)fields;
}
`,
      pairs: [
        {
          kind: 'quoted-comma-vs-unquoted',
          a: {entry: 'csv_split_spans', args: [4096, 11, 4224], initialMemory: [{offset: 4096, hex: utf8Hex('a,"b,c",def')}], format: 'compact-ir'},
          b: {entry: 'csv_split_spans', args: [4096, 9, 4224], initialMemory: [{offset: 4096, hex: utf8Hex('a,b,c,def')}], format: 'compact-ir'},
        },
        {
          kind: 'unterminated-quote-vs-empty-tail',
          a: {entry: 'csv_split_spans', args: [4096, 7, 4224], initialMemory: [{offset: 4096, hex: utf8Hex('x,"open')}], format: 'flat-wat'},
          b: {entry: 'csv_split_spans', args: [4096, 5, 4224], initialMemory: [{offset: 4096, hex: utf8Hex('x,y,z')}], format: 'flat-wat'},
        },
      ],
    },
    {
      family: 'wave13c-llvm-http-line',
      category: 'parser_scanner',
      exports: ['http_parse_status'],
      cSource: String.raw`
#include <stdint.h>
// Parses "HTTP/1.1 200 OK\r\nKey: Val" -> returns status code (or <0),
// writes lowercased first header key into key_out and stores its len at key_out[31].
int32_t http_parse_status(const uint8_t *buf, uint32_t len, uint8_t *key_out) {
    if (len < 12u || buf[0] != 'H' || buf[4] != '/') return -1;
    uint32_t i = 0;
    while (i < len && buf[i] != ' ') i++;
    if (i + 4u > len) return -2;
    i++;
    int32_t code = 0;
    for (int d = 0; d < 3; d++) {
        uint8_t c = buf[i + d];
        if (c < '0' || c > '9') return -3;
        code = code * 10 + (c - '0');
    }
    while (i < len && buf[i] != '\n') i++;
    if (i < len) i++;
    uint32_t klen = 0;
    while (i < len && buf[i] != ':' && buf[i] != '\r' && buf[i] != '\n' && klen < 30u) {
        uint8_t c = buf[i++];
        if (c >= 'A' && c <= 'Z') c = (uint8_t)(c + 32u);
        key_out[klen++] = c;
    }
    key_out[31] = (uint8_t)klen;
    return code;
}
`,
      pairs: [
        {
          kind: 'status-200-vs-404-header',
          a: {entry: 'http_parse_status', args: [4096, 28, 4224], initialMemory: [{offset: 4096, hex: utf8Hex('HTTP/1.1 200 OK\r\nX-Req: 1234')}], format: 'compact-ir'},
          b: {entry: 'http_parse_status', args: [4096, 33, 4224], initialMemory: [{offset: 4096, hex: utf8Hex('HTTP/1.1 404 NF\r\nContent-Type: js')}], format: 'compact-ir'},
        },
        {
          kind: 'bad-prefix-vs-bad-digits',
          a: {entry: 'http_parse_status', args: [4096, 15, 4224], initialMemory: [{offset: 4096, hex: utf8Hex('FTP /1.1 200 OK')}], format: 'compact-ir'},
          b: {entry: 'http_parse_status', args: [4096, 15, 4224], initialMemory: [{offset: 4096, hex: utf8Hex('HTTP/1.1 2X0 OK')}], format: 'compact-ir'},
        },
      ],
    },
    {
      family: 'wave13c-llvm-ipv4-cidr',
      category: 'parser_scanner',
      exports: ['parse_ipv4_cidr'],
      cSource: `
#include <stdint.h>
// Parses "A.B.C.D/P" -> writes [ip, mask, network] into out_u32, returns prefix or <0.
int32_t parse_ipv4_cidr(const uint8_t *s, uint32_t len, uint32_t *out) {
    uint32_t i = 0, ip = 0;
    for (int oct = 0; oct < 4; oct++) {
        if (i >= len || s[i] < '0' || s[i] > '9') return -1;
        uint32_t v = 0;
        while (i < len && s[i] >= '0' && s[i] <= '9') {
            v = v * 10u + (uint32_t)(s[i++] - '0');
            if (v > 255u) return -2;
        }
        ip = (ip << 8) | v;
        if (oct < 3) {
            if (i >= len || s[i] != '.') return -3;
            i++;
        }
    }
    uint32_t prefix = 32u;
    if (i < len) {
        if (s[i] != '/') return -4;
        i++;
        if (i >= len || s[i] < '0' || s[i] > '9') return -5;
        prefix = 0u;
        while (i < len && s[i] >= '0' && s[i] <= '9') {
            prefix = prefix * 10u + (uint32_t)(s[i++] - '0');
            if (prefix > 32u) return -6;
        }
    }
    if (i != len) return -7;
    uint32_t mask = prefix == 0u ? 0u : (~0u << (32u - prefix));
    out[0] = ip;
    out[1] = mask;
    out[2] = ip & mask;
    return (int32_t)prefix;
}
`,
      pairs: [
        {
          kind: 'cidr-24-vs-16',
          a: {entry: 'parse_ipv4_cidr', args: [4096, 13, 4224], initialMemory: [{offset: 4096, hex: utf8Hex('192.168.1.5/24')}], format: 'compact-ir'},
          b: {entry: 'parse_ipv4_cidr', args: [4096, 13, 4224], initialMemory: [{offset: 4096, hex: utf8Hex('192.168.1.5/16')}], format: 'compact-ir'},
        },
        {
          kind: 'octet-overflow-vs-valid',
          a: {entry: 'parse_ipv4_cidr', args: [4096, 11, 4224], initialMemory: [{offset: 4096, hex: utf8Hex('10.300.0.1')}], format: 'compact-ir'},
          b: {entry: 'parse_ipv4_cidr', args: [4096, 9, 4224], initialMemory: [{offset: 4096, hex: utf8Hex('10.20.0.1')}], format: 'compact-ir'},
        },
        {
          kind: 'flat-wat-prefix-0-vs-33',
          a: {entry: 'parse_ipv4_cidr', args: [4096, 9, 4224], initialMemory: [{offset: 4096, hex: utf8Hex('1.2.3.4/0')}], format: 'flat-wat'},
          b: {entry: 'parse_ipv4_cidr', args: [4096, 10, 4224], initialMemory: [{offset: 4096, hex: utf8Hex('1.2.3.4/33')}], format: 'flat-wat'},
        },
      ],
    },
    {
      family: 'wave13c-llvm-expr-tok',
      category: 'parser_scanner',
      exports: ['lex_expr'],
      cSource: String.raw`
#include <stdint.h>
// Emits (kind, val) i32 pairs: 1=INT, 2=PLUS, 3=MINUS, 4=MUL, 5=LPAREN, 6=RPAREN
int32_t lex_expr(const uint8_t *s, uint32_t len, int32_t *out) {
    uint32_t i = 0, n = 0;
    while (i < len) {
        uint8_t c = s[i];
        if (c == ' ' || c == '\t') { i++; continue; }
        if (c >= '0' && c <= '9') {
            int32_t v = 0;
            while (i < len && s[i] >= '0' && s[i] <= '9') {
                v = v * 10 + (s[i++] - '0');
            }
            out[n * 2] = 1; out[n * 2 + 1] = v; n++;
        } else if (c == '+') { out[n * 2] = 2; out[n * 2 + 1] = 0; n++; i++; }
        else if (c == '-') { out[n * 2] = 3; out[n * 2 + 1] = 0; n++; i++; }
        else if (c == '*') { out[n * 2] = 4; out[n * 2 + 1] = 0; n++; i++; }
        else if (c == '(') { out[n * 2] = 5; out[n * 2 + 1] = 0; n++; i++; }
        else if (c == ')') { out[n * 2] = 6; out[n * 2 + 1] = 0; n++; i++; }
        else return -1;
    }
    return (int32_t)n;
}
`,
      pairs: [
        {
          kind: 'parens-arith-vs-unknown',
          a: {entry: 'lex_expr', args: [4096, 11, 4224], initialMemory: [{offset: 4096, hex: utf8Hex('(12 + 3)*4 ')}], format: 'compact-ir'},
          b: {entry: 'lex_expr', args: [4096, 7, 4224], initialMemory: [{offset: 4096, hex: utf8Hex('12 / 3 ')}], format: 'compact-ir'},
        },
        {
          kind: 'flat-wat-multi-digit',
          a: {entry: 'lex_expr', args: [4096, 7, 4224], initialMemory: [{offset: 4096, hex: utf8Hex('105-27 ')}], format: 'flat-wat'},
          b: {entry: 'lex_expr', args: [4096, 7, 4224], initialMemory: [{offset: 4096, hex: utf8Hex('105+27 ')}], format: 'flat-wat'},
        },
      ],
    },
    {
      family: 'wave13c-llvm-uri-pct',
      category: 'parser_scanner',
      exports: ['uri_decode_inplace'],
      cSource: `
#include <stdint.h>
static int32_t hv(uint8_t c) {
    if (c >= '0' && c <= '9') return c - '0';
    if (c >= 'a' && c <= 'f') return c - 'a' + 10;
    if (c >= 'A' && c <= 'F') return c - 'A' + 10;
    return -1;
}
int32_t uri_decode_inplace(uint8_t *buf, uint32_t len, uint32_t plus_to_space) {
    uint32_t r = 0, w = 0;
    while (r < len) {
        uint8_t c = buf[r++];
        if (c == '%' && r + 1u < len) {
            int32_t hi = hv(buf[r]);
            int32_t lo = hv(buf[r + 1]);
            if (hi < 0 || lo < 0) return -1;
            buf[w++] = (uint8_t)((hi << 4) | lo);
            r += 2u;
        } else if (c == '%') {
            return -2;
        } else if (c == '+' && plus_to_space) {
            buf[w++] = ' ';
        } else {
            buf[w++] = c;
        }
    }
    return (int32_t)w;
}
`,
      pairs: [
        {
          kind: 'plus-space-toggle',
          a: {entry: 'uri_decode_inplace', args: [4096, 9, 1], initialMemory: [{offset: 4096, hex: utf8Hex('a+b%2F%30')}], format: 'compact-ir'},
          b: {entry: 'uri_decode_inplace', args: [4096, 9, 0], initialMemory: [{offset: 4096, hex: utf8Hex('a+b%2F%30')}], format: 'compact-ir'},
        },
        {
          kind: 'truncated-pct-vs-bad-hex',
          a: {entry: 'uri_decode_inplace', args: [4096, 4, 0], initialMemory: [{offset: 4096, hex: utf8Hex('ok%2')}], format: 'compact-ir'},
          b: {entry: 'uri_decode_inplace', args: [4096, 5, 0], initialMemory: [{offset: 4096, hex: utf8Hex('ok%2Z')}], format: 'compact-ir'},
        },
      ],
    },

    // =========================================================================
    // GROUP D: DATA STRUCTURES & NUMERIC KERNELS (6 families, 28 tasks, 14 pairs)
    // =========================================================================
    {
      family: 'wave13c-llvm-bsearch',
      category: 'ds_numeric',
      exports: ['lower_bound_i32'],
      cSource: `
#include <stdint.h>
int32_t lower_bound_i32(const int32_t *arr, uint32_t len, int32_t target) {
    uint32_t lo = 0, hi = len;
    while (lo < hi) {
        uint32_t mid = lo + ((hi - lo) >> 1);
        if (arr[mid] < target) lo = mid + 1u;
        else hi = mid;
    }
    return (int32_t)lo;
}
`,
      pairs: [
        {
          kind: 'present-dup-vs-absent',
          a: {entry: 'lower_bound_i32', args: [4096, 6, 10], initialMemory: [{offset: 4096, hex: i32Hex([-5, 2, 10, 10, 18, 40])}], format: 'compact-ir'},
          b: {entry: 'lower_bound_i32', args: [4096, 6, 11], initialMemory: [{offset: 4096, hex: i32Hex([-5, 2, 10, 10, 18, 40])}], format: 'compact-ir'},
        },
        {
          kind: 'flat-wat-below-vs-above-all',
          a: {entry: 'lower_bound_i32', args: [4096, 5, -99], initialMemory: [{offset: 4096, hex: i32Hex([-10, 0, 5, 20, 30])}], format: 'flat-wat'},
          b: {entry: 'lower_bound_i32', args: [4096, 5, 99], initialMemory: [{offset: 4096, hex: i32Hex([-10, 0, 5, 20, 30])}], format: 'flat-wat'},
        },
      ],
    },
    {
      family: 'wave13c-llvm-isort',
      category: 'ds_numeric',
      exports: ['insertion_sort_i32'],
      cSource: `
#include <stdint.h>
uint32_t insertion_sort_i32(int32_t *arr, uint32_t len) {
    uint32_t shifts = 0;
    for (uint32_t i = 1; i < len; i++) {
        int32_t key = arr[i];
        int32_t j = (int32_t)i - 1;
        while (j >= 0 && arr[j] > key) {
            arr[j + 1] = arr[j];
            shifts++;
            j--;
        }
        arr[j + 1] = key;
    }
    return shifts;
}
`,
      pairs: [
        {
          kind: 'reversed-vs-sorted',
          a: {entry: 'insertion_sort_i32', args: [4096, 5], initialMemory: [{offset: 4096, hex: i32Hex([5, 4, 3, 2, 1])}], format: 'compact-ir'},
          b: {entry: 'insertion_sort_i32', args: [4096, 5], initialMemory: [{offset: 4096, hex: i32Hex([1, 2, 3, 4, 5])}], format: 'compact-ir'},
        },
        {
          kind: 'negatives-and-dups',
          a: {entry: 'insertion_sort_i32', args: [4096, 5], initialMemory: [{offset: 4096, hex: i32Hex([3, -2, 3, -5, 0])}], format: 'compact-ir'},
          b: {entry: 'insertion_sort_i32', args: [4096, 5], initialMemory: [{offset: 4096, hex: i32Hex([3, -2, 1, 5, 0])}], format: 'compact-ir'},
        },
        {
          kind: 'flat-wat-4-elems',
          a: {entry: 'insertion_sort_i32', args: [4224, 4], initialMemory: [{offset: 4224, hex: i32Hex([9, 1, 7, 2])}], format: 'flat-wat'},
          b: {entry: 'insertion_sort_i32', args: [4224, 4], initialMemory: [{offset: 4224, hex: i32Hex([1, 9, 2, 7])}], format: 'flat-wat'},
        },
      ],
    },
    {
      family: 'wave13c-llvm-heapsort',
      category: 'ds_numeric',
      exports: ['heapsort_i32'],
      cSource: `
#include <stdint.h>
static void sift_down(int32_t *a, uint32_t start, uint32_t end, uint32_t *swaps) {
    uint32_t root = start;
    while (root * 2u + 1u <= end) {
        uint32_t child = root * 2u + 1u;
        uint32_t sw = root;
        if (a[sw] < a[child]) sw = child;
        if (child + 1u <= end && a[sw] < a[child + 1u]) sw = child + 1u;
        if (sw == root) return;
        int32_t tmp = a[root]; a[root] = a[sw]; a[sw] = tmp;
        (*swaps)++;
        root = sw;
    }
}
uint32_t heapsort_i32(int32_t *a, uint32_t n) {
    if (n < 2u) return 0u;
    uint32_t swaps = 0u;
    for (int32_t start = (int32_t)((n - 2u) / 2u); start >= 0; start--) {
        sift_down(a, (uint32_t)start, n - 1u, &swaps);
    }
    for (uint32_t end = n - 1u; end > 0u; end--) {
        int32_t tmp = a[end]; a[end] = a[0]; a[0] = tmp;
        swaps++;
        sift_down(a, 0u, end - 1u, &swaps);
    }
    return swaps;
}
`,
      pairs: [
        {
          kind: 'unsorted-vs-already-sorted',
          a: {entry: 'heapsort_i32', args: [4096, 6], initialMemory: [{offset: 4096, hex: i32Hex([8, 3, 9, -1, 5, 2])}], format: 'compact-ir'},
          b: {entry: 'heapsort_i32', args: [4096, 6], initialMemory: [{offset: 4096, hex: i32Hex([-1, 2, 3, 5, 8, 9])}], format: 'compact-ir'},
        },
        {
          kind: 'compact-ir-5-elems',
          a: {entry: 'heapsort_i32', args: [4096, 5], initialMemory: [{offset: 4096, hex: i32Hex([10, 4, 7, 1, 4])}], format: 'compact-ir'},
          b: {entry: 'heapsort_i32', args: [4096, 5], initialMemory: [{offset: 4096, hex: i32Hex([10, 1, 7, 4, 9])}], format: 'compact-ir'},
        },
      ],
    },
    {
      family: 'wave13c-llvm-ringbuf',
      category: 'ds_numeric',
      exports: ['ringbuf_run'],
      cSource: `
#include <stdint.h>
// State at rb: [head, tail, count, cap, slots[0..cap-1]] (all i32).
// Ops: pairs (op, val): op=1 push val (drop if full), op=2 pop (add to sum, or -1 if empty).
int32_t ringbuf_run(int32_t *rb, const int32_t *ops, uint32_t nops) {
    int32_t head = rb[0], tail = rb[1], count = rb[2], cap = rb[3];
    int32_t *slots = rb + 4;
    int32_t acc = 0;
    for (uint32_t i = 0; i < nops; i++) {
        int32_t op = ops[i * 2];
        int32_t val = ops[i * 2 + 1];
        if (op == 1) {
            if (count < cap) {
                slots[tail] = val;
                tail = (tail + 1) % cap;
                count++;
            } else {
                acc -= 100;
            }
        } else if (op == 2) {
            if (count > 0) {
                acc += slots[head];
                head = (head + 1) % cap;
                count--;
            } else {
                acc -= 1;
            }
        }
    }
    rb[0] = head; rb[1] = tail; rb[2] = count;
    return acc;
}
`,
      pairs: [
        {
          kind: 'wrap-around-vs-overflow-drop',
          a: {
            entry: 'ringbuf_run', args: [4096, 4224, 5],
            initialMemory: [
              {offset: 4096, hex: i32Hex([0, 0, 0, 3, 0, 0, 0])},
              {offset: 4224, hex: i32Hex([1, 10, 1, 20, 2, 0, 1, 30, 1, 40])},
            ],
            format: 'compact-ir',
          },
          b: {
            entry: 'ringbuf_run', args: [4096, 4224, 5],
            initialMemory: [
              {offset: 4096, hex: i32Hex([0, 0, 0, 2, 0, 0])},
              {offset: 4224, hex: i32Hex([1, 10, 1, 20, 2, 0, 1, 30, 1, 40])},
            ],
            format: 'compact-ir',
          },
        },
        {
          kind: 'empty-pop-penalty',
          a: {
            entry: 'ringbuf_run', args: [4096, 4224, 4],
            initialMemory: [
              {offset: 4096, hex: i32Hex([0, 0, 0, 3, 0, 0, 0])},
              {offset: 4224, hex: i32Hex([1, 7, 2, 0, 2, 0, 1, 9])},
            ],
            format: 'compact-ir',
          },
          b: {
            entry: 'ringbuf_run', args: [4096, 4224, 4],
            initialMemory: [
              {offset: 4096, hex: i32Hex([0, 0, 0, 3, 0, 0, 0])},
              {offset: 4224, hex: i32Hex([1, 7, 1, 8, 2, 0, 2, 0])},
            ],
            format: 'compact-ir',
          },
        },
        {
          kind: 'flat-wat-full-ring-order',
          a: {
            entry: 'ringbuf_run', args: [4096, 4224, 3],
            initialMemory: [
              {offset: 4096, hex: i32Hex([2, 2, 3, 3, 55, 99, 33])},
              {offset: 4224, hex: i32Hex([2, 0, 1, 77, 2, 0])},
            ],
            format: 'flat-wat',
          },
          b: {
            entry: 'ringbuf_run', args: [4096, 4224, 3],
            initialMemory: [
              {offset: 4096, hex: i32Hex([2, 2, 3, 3, 55, 99, 33])},
              {offset: 4224, hex: i32Hex([1, 77, 2, 0, 2, 0])},
            ],
            format: 'flat-wat',
          },
        },
      ],
    },
    {
      family: 'wave13c-llvm-bitset',
      category: 'ds_numeric',
      exports: ['bloom_ops'],
      cSource: `
#include <stdint.h>
// 128-bit mini bloom filter in bits[0..3] (u32[4]).
// Inserts ins[0..n_ins-1] using two hashes (x*37 & 127, (x*73 + 19) & 127),
// then counts how many of qry[0..n_qry-1] test positive.
static inline void set_bit(uint32_t *b, uint32_t idx) {
    b[idx >> 5] |= (1u << (idx & 31u));
}
static inline uint32_t get_bit(const uint32_t *b, uint32_t idx) {
    return (b[idx >> 5] >> (idx & 31u)) & 1u;
}
uint32_t bloom_ops(uint32_t *bits, const uint32_t *ins, uint32_t n_ins, const uint32_t *qry, uint32_t n_qry) {
    for (uint32_t i = 0; i < n_ins; i++) {
        uint32_t x = ins[i];
        set_bit(bits, (x * 37u) & 127u);
        set_bit(bits, (x * 73u + 19u) & 127u);
    }
    uint32_t hits = 0;
    for (uint32_t i = 0; i < n_qry; i++) {
        uint32_t x = qry[i];
        if (get_bit(bits, (x * 37u) & 127u) && get_bit(bits, (x * 73u + 19u) & 127u)) {
            hits++;
        }
    }
    return hits;
}
`,
      pairs: [
        {
          kind: 'bloom-hit-vs-miss',
          a: {
            entry: 'bloom_ops', args: [4096, 4128, 3, 4160, 3],
            initialMemory: [
              {offset: 4128, hex: u32Hex([5, 12, 29])},
              {offset: 4160, hex: u32Hex([5, 99, 29])},
            ],
            format: 'compact-ir',
          },
          b: {
            entry: 'bloom_ops', args: [4096, 4128, 3, 4160, 3],
            initialMemory: [
              {offset: 4128, hex: u32Hex([5, 12, 29])},
              {offset: 4160, hex: u32Hex([1, 2, 3])},
            ],
            format: 'compact-ir',
          },
        },
        {
          kind: 'flat-wat-prepopulated-bits',
          a: {
            entry: 'bloom_ops', args: [4096, 4128, 2, 4160, 2],
            initialMemory: [
              {offset: 4096, hex: u32Hex([0, 0, 0, 0])},
              {offset: 4128, hex: u32Hex([7, 14])},
              {offset: 4160, hex: u32Hex([7, 21])},
            ],
            format: 'flat-wat',
          },
          b: {
            entry: 'bloom_ops', args: [4096, 4128, 2, 4160, 2],
            initialMemory: [
              {offset: 4096, hex: u32Hex([0xFFFFFFFF, 0xFFFFFFFF, 0xFFFFFFFF, 0xFFFFFFFF])},
              {offset: 4128, hex: u32Hex([7, 14])},
              {offset: 4160, hex: u32Hex([7, 21])},
            ],
            format: 'flat-wat',
          },
        },
      ],
    },
    {
      family: 'wave13c-llvm-q16-fir',
      category: 'ds_numeric',
      exports: ['fir_q16'],
      cSource: `
#include <stdint.h>
// Fixed-point Q16.16 FIR filter: out[i] = sum_{k=0..ntaps-1} (taps[k] * x[i+k]) >> 16
// Returns sum of all output samples.
int32_t fir_q16(const int32_t *x, const int32_t *taps, uint32_t ntaps, int32_t *out, uint32_t nout) {
    int32_t total = 0;
    for (uint32_t i = 0; i < nout; i++) {
        int64_t acc = 0;
        for (uint32_t k = 0; k < ntaps; k++) {
            acc += (int64_t)x[i + k] * (int64_t)taps[k];
        }
        int32_t y = (int32_t)(acc >> 16);
        out[i] = y;
        total += y;
    }
    return total;
}
`,
      pairs: [
        {
          kind: 'lowpass-vs-highpass-taps',
          a: {
            entry: 'fir_q16', args: [4096, 4160, 3, 4224, 3],
            initialMemory: [
              {offset: 4096, hex: i32Hex([65536, 131072, 196608, 131072, 65536])},
              {offset: 4160, hex: i32Hex([16384, 32768, 16384])}, // [0.25, 0.5, 0.25]
            ],
            format: 'compact-ir',
          },
          b: {
            entry: 'fir_q16', args: [4096, 4160, 3, 4224, 3],
            initialMemory: [
              {offset: 4096, hex: i32Hex([65536, 131072, 196608, 131072, 65536])},
              {offset: 4160, hex: i32Hex([-16384, 32768, -16384])}, // [-0.25, 0.5, -0.25]
            ],
            format: 'compact-ir',
          },
        },
        {
          kind: 'flat-wat-negative-signal',
          a: {
            entry: 'fir_q16', args: [4096, 4160, 2, 4224, 3],
            initialMemory: [
              {offset: 4096, hex: i32Hex([-65536, 65536, -65536, 65536])},
              {offset: 4160, hex: i32Hex([32768, 32768])},
            ],
            format: 'flat-wat',
          },
          b: {
            entry: 'fir_q16', args: [4096, 4160, 2, 4224, 3],
            initialMemory: [
              {offset: 4096, hex: i32Hex([-65536, 65536, -65536, 65536])},
              {offset: 4160, hex: i32Hex([32768, -32768])},
            ],
            format: 'flat-wat',
          },
        },
      ],
    },
  ];
}

async function main() {
  const outDir = process.argv[2] ? resolve(process.argv[2]) : DEFAULT_OUT_DIR;
  mkdirSync(outDir, {recursive: true});
  const outPath = join(outDir, 'llvm-wasm.jsonl');

  const modules = buildModuleCatalog();
  const rows = [];
  const formatCounts = {'compact-ir': 0, 'flat-wat': 0};
  const categoryCounts = {};
  const familySet = new Set();
  let seq = 0;
  let pairSeq = 0;

  // Compile and export strictly sequentially (`workers=1`, low RAM)
  for (let mi = 0; mi < modules.length; mi++) {
    const mod = modules[mi];
    const {wat} = compileCToWat(mod.cSource, mod.exports);

    // Pre-verify module compiles cleanly with bijective compact-ir <-> flat-wat roundtrip
    const firstSpec = mod.pairs[0].a;
    const verified = compileAndVerifyWasmFormats(wat, {
      entry: firstSpec.entry,
      args: firstSpec.args,
      initialMemory: firstSpec.initialMemory ?? [],
    });

    for (const pair of mod.pairs) {
      pairSeq++;
      const pairId = `wave13c-llvm-wasm-pair:${pair.kind}:${String(pairSeq).padStart(3, '0')}`;
      const pairSigs = [];

      for (const [role, spec] of [['base', pair.a], ['counterfactual', pair.b]]) {
        seq++;
        const slug = mod.family.replace(/^wave13c-llvm-/, '');
        const id = `wasm-w13c-${slug}-${String(seq).padStart(3, '0')}`;
        const fmt = spec.format ?? 'compact-ir';
        const feats = Array.from(new Set([
          'wasm',
          'llvm-compiled-wasm',
          'wave13c',
          fmt,
          mod.category,
          ...(spec.initialMemory ? ['linear-memory'] : []),
        ])).sort();

        const taskInput = {
          id,
          family: mod.family,
          language: 'wasm',
          format: fmt,
          wasmBase64: verified.wasmBase64,
          entry: spec.entry,
          args: spec.args,
          ...(spec.initialMemory ? {initialMemory: spec.initialMemory} : {}),
          tier: 4,
          features: feats,
          metadata: {
            track: 'wave13c-llvm-wasm',
            language: 'wasm',
            compiler: 'zig-cc-llvm-wasm32-freestanding-Os',
            category: mod.category,
            format: fmt,
            pairId,
            pairRole: role,
            pairKind: pair.kind,
            tier: 4,
            features: feats,
            compactIrSavingsVsFolded: verified.tokenStats.compactIrSavingsVsFolded,
          },
        };

        const exported = await exportWasmExample(taskInput, {
          traceFormat: 'compact',
          reasoningChannel: 'thinking',
        });
        if (!exported.metadata?.v8Verified2x) {
          throw new Error(`V8 2x verification flag missing on ${id}`);
        }
        if (!exported.metadata?.traceAudit?.replayVerified) {
          throw new Error(`Trace replay failed on ${id}`);
        }
        exported.split_component = `${mod.family}::${pairId}`;
        exported.taskHash = sha256(exported.task);

        const lastMsg = exported.messages[exported.messages.length - 1];
        const lastVisible = Array.isArray(lastMsg.content)
          ? lastMsg.content.find(p => p.type === 'text')?.text ?? ''
          : String(lastMsg.content ?? '');
        pairSigs.push({id, sig: lastVisible});

        rows.push(exported);
        formatCounts[fmt] = (formatCounts[fmt] || 0) + 1;
        categoryCounts[mod.category] = (categoryCounts[mod.category] || 0) + 1;
        familySet.add(mod.family);
      }

      if (pairSigs[0].sig === pairSigs[1].sig) {
        throw new Error(`Non-divergent LLVM WASM counterfactual pair ${pairId} (${pairSigs[0].id} vs ${pairSigs[1].id})`);
      }
    }

    process.stderr.write(`[llvm-wasm] module ${mi + 1}/${modules.length} (${mod.family}) -> total rows=${rows.length}\n`);
  }

  writeFileSync(outPath, rows.map(r => JSON.stringify(r)).join('\n') + '\n', 'utf8');
  console.log(JSON.stringify({
    output: outPath,
    tasks: rows.length,
    families: familySet.size,
    pairs: pairSeq,
    formats: formatCounts,
    categories: categoryCounts,
  }, null, 2));
}

main().catch(err => {
  console.error(err);
  process.exit(1);
});
