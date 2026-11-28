#!/usr/bin/env node
/**
 * Wave 5 Semantic JS/TS Dev-Server & Fullstack Integration Task Builder.
 *
 * Builds >= 90 verified multi-file JS & TypeScript dev-server and fullstack
 * Frontend (Browser/DOM) <-> Backend Router <-> Persistence integration tasks
 * across >= 25 distinct application families (>= 40 counterfactual causal pairs),
 * bundling REAL OSS libraries from `/tmp/oss-js-scale-cache` and
 * `/tmp/stateful-oss-cache/js`.
 *
 * Every admitted task is verified 2x independently through `exportTinkerExample`
 * and live `createTinkerSession` replay, audited for causal prefix non-leakage
 * (`auditCausalPrefixPair` + `auditTinkerSupervision`), checked for Turn-1/episode
 * token budgets, and audited for 0-leakage against `realexecbench-v1`.
 */
import {createHash} from 'node:crypto';
import {spawn} from 'node:child_process';
import {
  copyFileSync,
  existsSync,
  mkdirSync,
  mkdtempSync,
  readdirSync,
  readFileSync,
  rmSync,
  statSync,
  writeFileSync,
} from 'node:fs';
import http from 'node:http';
import {tmpdir} from 'node:os';
import {dirname, join, posix as pathPosix, relative, resolve} from 'node:path';
import {createInterface} from 'node:readline';
import {fileURLToPath} from 'node:url';
import {isDeepStrictEqual, parseArgs} from 'node:util';
import vm from 'node:vm';

import {
  assistantThinkingText,
  createTinkerSession,
  encodeReadable,
  exportTinkerExample,
  parseStudentAction,
  prepareTinkerTask,
} from '../src/training/tinker-execution.js';
import {auditTinkerSupervision} from '../src/training/tinker-supervision.js';
import {executeVirtualCodebaseInContext, normalizeRepoPath} from '../src/training/tinker-codebase.js';
import {createLiveNodeIoRecorder, VM_NODE_IO_RUNTIME_SCRIPT} from '../src/training/tinker-node-io.js';
import {createLiveFetchRecorder, normalizeFetchRequest, VM_FETCH_RUNTIME_SCRIPT} from '../src/training/tinker-http-fetch.js';
import {
  DEFAULT_BROWSER_HTML,
  DEFAULT_BROWSER_URL,
  VM_BROWSER_DOM_RUNTIME_SCRIPT,
} from '../src/training/tinker-browser-dom.js';

process.on('unhandledRejection', () => {});

const __dirname = dirname(fileURLToPath(import.meta.url));
const REPO_ROOT = resolve(__dirname, '..');
const DEFAULT_OSS_CACHE = '/tmp/oss-js-scale-cache';
const DEFAULT_STATEFUL_CACHE = '/tmp/stateful-oss-cache/js';
const DEFAULT_BENCHMARK_JSONL = '/home/werg/tracing-js-self/runs/realexecbench-v1/benchmark.jsonl';
const DEFAULT_BENCHMARK_MANIFEST = '/home/werg/tracing-js-self/runs/realexecbench-v1/manifest.json';
const DEFAULT_EVAL_MANIFEST_260 = '/home/werg/tracing-js-self/runs/messy-v6-stage8/eval-manifest-260.json';
const DEFAULT_OUTPUT_DIR = resolve(REPO_ROOT, 'runs/wave5-devserver-js');
const EXECUTION_WORKER_PATH = resolve(REPO_ROOT, 'tools/tinker-execution.mjs');

const MIN_REPO_FILES = 15;
const MAX_REPO_FILES = 120;
const MIN_REPO_TOKENS_EST = 8_000;
const MAX_REPO_TOKENS_EST = 52_000;
const SAFE_INITIAL_PROMPT_TOKENS = 44_000;
const SAFE_TOTAL_CONTEXT_TOKENS = 64_500;
const SAFE_MAX_TURN_TOKENS = 19_500;
const SAFE_EPISODE_CHARS = 220_000;
const MAX_TURN_CHARS = 66_000;

function sha256(text) {
  return createHash('sha256').update(String(text), 'utf8').digest('hex');
}

function isPreexportedRow(item) {
  return (
    Array.isArray(item?.messages) &&
    item.messages.length > 0 &&
    typeof item.sourceHash === 'string' &&
    item.sourceHash.length > 0 &&
    item.task &&
    typeof item.task === 'object'
  );
}

// ---------------------------------------------------------------------------
// Node built-in rewriter (matches tinker-harvest-stateful-oss-js.mjs)
// ---------------------------------------------------------------------------
const NODE_BUILTINS = new Set([
  'fs', 'node:fs', 'fs/promises', 'node:fs/promises',
  'path', 'node:path', 'url', 'node:url',
  'crypto', 'node:crypto', 'child_process', 'node:child_process',
  'buffer', 'node:buffer', 'process', 'node:process',
]);

function rewriteNodeBuiltins(code) {
  let out = code;
  let needsRequireBinding = false;
  let needsOsShim = false;

  const osReqRe = /\brequire\s*\(\s*['"](?:node:)?os['"]\s*\)/g;
  if (osReqRe.test(out)) {
    out = out.replace(osReqRe, '__nodeOsShim');
    needsOsShim = true;
  }
  const osImportDefaultRe = /^\s*import\s+(\w+)\s+from\s+['"](?:node:)?os['"]\s*;?/gm;
  if (osImportDefaultRe.test(out)) {
    out = out.replace(osImportDefaultRe, 'const $1 = __nodeOsShim;');
    needsOsShim = true;
  }
  const osImportNamedRe = /^\s*import\s*\{([^}]+)\}\s*from\s+['"](?:node:)?os['"]\s*;?/gm;
  if (osImportNamedRe.test(out)) {
    out = out.replace(osImportNamedRe, 'const {$1} = __nodeOsShim;');
    needsOsShim = true;
  }

  out = out.replace(/\brequire\s*\(\s*(['"])([^'"]+)\1\s*\)/g, (full, q, mod) => {
    if (NODE_BUILTINS.has(mod)) {
      needsRequireBinding = true;
      return `__require(${q}${mod}${q})`;
    }
    return full;
  });

  out = out.replace(/^\s*import\s+\*\s+as\s+(\w+)\s+from\s+(['"])([^'"]+)\2\s*;?/gm, (full, name, q, mod) => {
    if (!NODE_BUILTINS.has(mod)) return full;
    needsRequireBinding = true;
    return `const ${name} = __require(${q}${mod}${q});`;
  });
  out = out.replace(/^\s*import\s+(\w+)\s+from\s+(['"])([^'"]+)\2\s*;?/gm, (full, name, q, mod) => {
    if (!NODE_BUILTINS.has(mod)) return full;
    needsRequireBinding = true;
    return `const ${name} = __require(${q}${mod}${q});`;
  });
  out = out.replace(/^\s*import\s*\{([^}]+)\}\s*from\s+(['"])([^'"]+)\2\s*;?/gm, (full, spec, q, mod) => {
    if (!NODE_BUILTINS.has(mod)) return full;
    needsRequireBinding = true;
    const binding = spec.replace(/\b(\w+)\s+as\s+(\w+)\b/g, '$1: $2');
    return `const {${binding}} = __require(${q}${mod}${q});`;
  });

  const prefix = [];
  if (needsRequireBinding && !/\bconst\s+__require\b/.test(out)) {
    prefix.push('const __require = globalThis.require;');
  }
  if (needsOsShim && !/\bconst\s+__nodeOsShim\b/.test(out)) {
    prefix.push('const __nodeOsShim = { homedir: () => "/home/user", platform: () => "linux", EOL: "\\n", tmpdir: () => "/tmp" };');
  }
  if (prefix.length) {
    const strictMatch = out.match(/^(\s*['"]use strict['"];?\s*\n)/);
    if (strictMatch) {
      out = strictMatch[1] + prefix.join('\n') + '\n' + out.slice(strictMatch[1].length);
    } else {
      out = prefix.join('\n') + '\n' + out;
    }
  }
  return out;
}

// ---------------------------------------------------------------------------
// Real OSS Library Cache Loader
// ---------------------------------------------------------------------------
const ossLibCache = new Map();

function resolveCacheRepo(ossCacheDir, statefulCacheDir, repoKey) {
  for (const base of [ossCacheDir, statefulCacheDir]) {
    const p = join(base, repoKey);
    if (existsSync(p)) return p;
    const h = join(base, repoKey.replaceAll('_', '-'));
    if (existsSync(h)) return h;
  }
  throw new Error(`Missing cached OSS repo: ${repoKey}`);
}

function collectFiles(repoDir, subpaths, {
  prefix = '',
  excludeRe = /(?:\.test\.|\.test-d\.|\.spec\.|\.d\.ts$|__tests__|benchmark|example|demo|docs|vitest)/i,
  transform = null,
} = {}) {
  const files = {};
  const addOne = (absPath, baseRoot) => {
    const rel = relative(baseRoot, absPath).replaceAll('\\', '/');
    if (excludeRe && excludeRe.test(rel)) return;
    if (!/\.(?:js|mjs|cjs|ts)$/i.test(rel)) return;
    const st = statSync(absPath);
    if (st.size === 0 || st.size > 200_000) return;
    let raw = readFileSync(absPath, 'utf8');
    if (raw.includes('\0')) return;
    raw = rewriteNodeBuiltins(raw);
    if (transform) raw = transform(rel, raw);
    const targetRel = normalizeRepoPath(prefix ? `${prefix}/${rel}` : rel);
    files[targetRel] = raw;
  };
  const walk = (dir, baseRoot) => {
    for (const ent of readdirSync(dir, {withFileTypes: true}).sort((a, b) => a.name.localeCompare(b.name))) {
      if (ent.name.startsWith('.')) continue;
      const full = join(dir, ent.name);
      if (ent.isDirectory()) {
        if (['node_modules', 'test', 'tests', '__tests__', 'dist', 'build', 'docs', 'examples', 'bench', 'benchmark'].includes(ent.name)) continue;
        walk(full, baseRoot);
      } else if (ent.isFile()) {
        addOne(full, baseRoot);
      }
    }
  };
  for (const sub of subpaths) {
    const abs = join(repoDir, sub);
    if (!existsSync(abs)) throw new Error(`Missing subpath ${abs}`);
    if (statSync(abs).isDirectory()) walk(abs, abs);
    else addOne(abs, dirname(abs));
  }
  return files;
}

function loadOssPackage(key, ossCacheDir, statefulCacheDir) {
  if (ossLibCache.has(key)) return ossLibCache.get(key);
  let loaded;
  switch (key) {
    case 'rou3':
    case 'radix3':
      {
        const repoKey = key === 'rou3' ? 'unjs__rou3' : 'unjs__radix3';
        const dir = resolveCacheRepo(ossCacheDir, statefulCacheDir, repoKey);
        const coreSubs = [
          'src/context.ts', 'src/object.ts', 'src/types.ts',
          'src/_group-delimiters.ts', 'src/_group-names.ts', 'src/_pattern.ts',
          'src/_segment-regexp.ts', 'src/_match.ts',
          'src/operations/add.ts', 'src/operations/find.ts',
          'src/operations/find-all.ts', 'src/operations/_suffix.ts',
        ];
        loaded = {};
        for (const sub of coreSubs) {
          const rel = sub.slice(4); // strip 'src/'
          loaded[`oss/${key}/${rel}`] = rewriteNodeBuiltins(readFileSync(join(dir, sub), 'utf8'));
        }
        loaded[`oss/${key}/index.ts`] = [
          `export { createRouter } from './context.ts';`,
          `export { addRoute } from './operations/add.ts';`,
          `export { findRoute } from './operations/find.ts';`,
          `export type { RouterContext, MatchedRoute } from './types.ts';`,
        ].join('\n') + '\n';
      }
      break;
    case 'path-to-regexp':
      {
        const dir = resolveCacheRepo(ossCacheDir, statefulCacheDir, 'pillarjs__path-to-regexp');
        loaded = {
          'oss/path-to-regexp/src.ts': rewriteNodeBuiltins(readFileSync(join(dir, 'src/index.ts'), 'utf8')),
          'oss/path-to-regexp/index.ts': [
            `import { match } from './src.ts';`,
            `export interface MatchedRoute<T = unknown> { data?: T; params?: Record<string, string>; }`,
            `export interface RouterContext<T = unknown> { routes: Array<{ method: string; matcher: ReturnType<typeof match>; data: T }>; }`,
            `export function createRouter<T = unknown>(): RouterContext<T> { return { routes: [] }; }`,
            `export function addRoute<T = unknown>(ctx: RouterContext<T>, method: string, path: string, data: T): void {`,
            `  ctx.routes.push({ method: method.toUpperCase(), matcher: match(path, { decode: decodeURIComponent }), data });`,
            `}`,
            `export function findRoute<T = unknown>(ctx: RouterContext<T>, method: string, path: string): MatchedRoute<T> | undefined {`,
            `  const m = method.toUpperCase();`,
            `  for (const r of ctx.routes) {`,
            `    if (r.method && r.method !== m) continue;`,
            `    const hit = r.matcher(path);`,
            `    if (hit) return { data: r.data, params: hit.params as Record<string, string> };`,
            `  }`,
            `  return undefined;`,
            `}`,
          ].join('\n') + '\n',
        };
      }
      break;
    case 'cookie-es':
      {
        const dir = resolveCacheRepo(ossCacheDir, statefulCacheDir, 'unjs__cookie-es');
        loaded = {};
        for (const sub of ['src/_utils.ts', 'src/cookie/types.ts', 'src/cookie/parse.ts', 'src/cookie/serialize.ts']) {
          loaded[`oss/cookie-es/${sub.slice(4)}`] = rewriteNodeBuiltins(readFileSync(join(dir, sub), 'utf8'));
        }
        loaded['oss/cookie-es/index.ts'] = [
          `export { parse, parse as parseCookie } from './cookie/parse.ts';`,
          `export { serialize, serialize as serializeCookie } from './cookie/serialize.ts';`,
          `export type { CookieParseOptions, CookieSerializeOptions, Cookies } from './cookie/types.ts';`,
        ].join('\n') + '\n';
      }
      break;
    case 'valita':
      loaded = collectFiles(resolveCacheRepo(ossCacheDir, statefulCacheDir, 'badrap__valita'), ['src/index.ts'], {
        prefix: 'oss/valita',
      });
      break;
    case 'schema-typed':
      {
        const dir = resolveCacheRepo(ossCacheDir, statefulCacheDir, 'rsuite__schema-typed');
        loaded = collectFiles(dir, ['src'], {
          prefix: 'oss/schema-typed',
          transform: (rel, raw) => rel === 'utils/index.ts'
            ? raw
                .replace(/export \{ default as get \} from .*\n/, 'export function get(obj: any, pathStr: string) { return String(pathStr).split(".").reduce((acc, k) => (acc == null ? undefined : acc[k]), obj); }\n')
                .replace(/export \{ default as set \} from .*\n/, 'export function set(obj: any, pathStr: string, val: any) { const parts = String(pathStr).split("."); let cur = obj; for (let i = 0; i < parts.length - 1; i++) { if (cur[parts[i]] == null || typeof cur[parts[i]] !== "object") cur[parts[i]] = {}; cur = cur[parts[i]]; } cur[parts[parts.length - 1]] = val; return obj; }\n')
            : raw,
        });
      }
      break;
    case 'superstruct':
      loaded = collectFiles(resolveCacheRepo(ossCacheDir, statefulCacheDir, 'ianstormtaylor__superstruct'), ['src'], {
        prefix: 'oss/superstruct',
        excludeRe: /(?:\.test\.|\.spec\.|\.d\.ts$|coercions\.ts$)/i,
        transform: (rel, raw) => rel === 'index.ts'
          ? raw.replace(/export \* from '\.\/structs\/coercions\.js'\s*\n?/, '')
          : raw,
      });
      break;
    case 'jsonschema':
      loaded = collectFiles(resolveCacheRepo(ossCacheDir, statefulCacheDir, 'tdegrunt__jsonschema'), ['lib'], {
        prefix: 'oss/jsonschema',
      });
      break;
    case 'lowdb':
      {
        const fixed = {};
        const dir = resolveCacheRepo(ossCacheDir, statefulCacheDir, 'typicode__lowdb');
        Object.assign(fixed, collectFiles(dir, ['src/core'], {prefix: 'oss/lowdb/core'}));
        Object.assign(fixed, collectFiles(dir, ['src/adapters/Memory.ts'], {prefix: 'oss/lowdb/adapters'}));
        loaded = fixed;
      }
      break;
    case 'nanostores':
      {
        const dir = resolveCacheRepo(ossCacheDir, statefulCacheDir, 'nanostores__nanostores');
        const out = {};
        for (const sub of ['atom', 'clean-stores', 'map', 'task']) {
          Object.assign(out, collectFiles(dir, [sub], {prefix: `oss/nanostores/${sub}`}));
        }
        out['oss/nanostores/index.js'] = [
          `export { atom, batch, readonlyType } from './atom/index.js';`,
          `export { map } from './map/index.js';`,
        ].join('\n') + '\n';
        loaded = out;
      }
      break;
    case 'tanstack-store':
      loaded = collectFiles(resolveCacheRepo(ossCacheDir, statefulCacheDir, 'TanStack__store'), ['packages/store/src'], {
        prefix: 'oss/tanstack-store',
      });
      break;
    case 'preact':
      {
        const dir = resolveCacheRepo(ossCacheDir, statefulCacheDir, 'preactjs__preact');
        loaded = collectFiles(dir, ['src'], {prefix: 'oss/preact/src'});
      }
      break;
    case 'signals':
      loaded = collectFiles(resolveCacheRepo(ossCacheDir, statefulCacheDir, 'preactjs__signals'), ['packages/core/src'], {
        prefix: 'oss/signals',
      });
      break;
    case 'dayjs':
      {
        const dir = resolveCacheRepo(ossCacheDir, statefulCacheDir, 'iamkun__dayjs');
        loaded = {
          ...collectFiles(dir, ['src/index.js', 'src/constant.js', 'src/utils.js'], {prefix: 'oss/dayjs'}),
          ...collectFiles(dir, ['src/locale/en.js'], {prefix: 'oss/dayjs/locale'}),
        };
      }
      break;
    case 'jsondiffpatch':
      loaded = collectFiles(resolveCacheRepo(ossCacheDir, statefulCacheDir, 'benjamine__jsondiffpatch'), ['packages/jsondiffpatch/src'], {
        prefix: 'oss/jsondiffpatch',
        excludeRe: /(?:\.test\.|\.spec\.|\.d\.ts$|with-text-diffs\.ts$|formatters)/i,
      });
      break;
    case 'neverthrow':
      loaded = collectFiles(resolveCacheRepo(ossCacheDir, statefulCacheDir, 'supermacro__neverthrow'), ['src'], {
        prefix: 'oss/neverthrow',
        transform: (_rel, raw) => raw.replaceAll("from './'", "from './index.ts'"),
      });
      break;
    case 'smol-toml':
      loaded = collectFiles(resolveCacheRepo(ossCacheDir, statefulCacheDir, 'squirrelchat__smol-toml'), ['src'], {
        prefix: 'oss/smol-toml',
      });
      break;
    case 'dotenv':
      loaded = collectFiles(resolveCacheRepo(ossCacheDir, statefulCacheDir, 'motdotla__dotenv'), ['lib/main.js', 'lib/config-options.js'], {
        prefix: 'oss/dotenv',
      });
      break;
    case 'ini':
      loaded = collectFiles(resolveCacheRepo(ossCacheDir, statefulCacheDir, 'npm__ini'), ['lib/ini.js'], {
        prefix: 'oss/ini',
      });
      break;
    case 'devalue':
      loaded = collectFiles(resolveCacheRepo(ossCacheDir, statefulCacheDir, 'Rich-Harris__devalue'), ['src'], {
        prefix: 'oss/devalue',
      });
      break;
    case 'd3-array':
      {
        const dir = resolveCacheRepo(ossCacheDir, statefulCacheDir, 'd3__d3-array');
        const subs = ['sum.js', 'mean.js', 'quantile.js', 'max.js', 'maxIndex.js', 'min.js', 'minIndex.js', 'quickselect.js', 'number.js', 'sort.js', 'greatest.js', 'ascending.js', 'permute.js'];
        loaded = {};
        for (const s of subs) {
          loaded[`oss/d3-array/${s}`] = rewriteNodeBuiltins(readFileSync(join(dir, 'src', s), 'utf8'));
        }
        loaded['oss/d3-array/index.js'] = `export { default as sum } from './sum.js';\nexport { default as mean } from './mean.js';\nexport { default as quantile } from './quantile.js';\n`;
      }
      break;
    case 'node-ignore':
      loaded = collectFiles(resolveCacheRepo(ossCacheDir, statefulCacheDir, 'kaelzhang__node-ignore'), ['index.js'], {
        prefix: 'oss/node-ignore',
      });
      break;
    case 'dot-prop':
      loaded = collectFiles(resolveCacheRepo(ossCacheDir, statefulCacheDir, 'sindresorhus__dot-prop'), ['index.js'], {
        prefix: 'oss/dot-prop',
      });
      break;
    default:
      throw new Error(`Unknown OSS package key: ${key}`);
  }
  ossLibCache.set(key, loaded);
  return loaded;
}

// ---------------------------------------------------------------------------
// Realistic Domain-Aware Distractor Modules (15-120 files, 8K-52K tokens)
// ---------------------------------------------------------------------------
const DISTRACTOR_TEMPLATES = [
  ['server/middleware/cors', 'CorsPolicy', ['buildCorsHeaders', 'isOriginAllowed', 'handlePreflight']],
  ['server/middleware/rateLimit', 'SlidingWindowLimiter', ['checkQuota', 'computeRetryAfter', 'pruneBuckets']],
  ['server/middleware/requestId', 'RequestTracer', ['extractCorrelationId', 'formatTraceHeader', 'attachSpanMeta']],
  ['server/middleware/etag', 'EtagCache', ['computeWeakEtag', 'matchesIfNoneMatch', 'buildCacheControl']],
  ['server/middleware/compression', 'ResponseNegotiator', ['selectEncoding', 'shouldCompressMime', 'estimateSavings']],
  ['server/jobs/compactor', 'WalCompactorJob', ['scanStaleSegments', 'mergeCompactedRows', 'buildCompactionSummary']],
  ['server/jobs/sessionPruner', 'SessionPrunerJob', ['findExpiredSessions', 'summarizePrunedCount', 'scheduleNextWindow']],
  ['server/metrics/prometheus', 'MetricsRegistry', ['incCounter', 'observeLatencyBucket', 'renderPromText']],
  ['server/utils/pagination', 'CursorPaginator', ['encodeCursorToken', 'decodeCursorToken', 'sliceCursorPage']],
  ['server/utils/healthcheck', 'HealthProbe', ['evaluateReadiness', 'formatHealthPayload', 'classifyDependency']],
  ['server/utils/auditFormatter', 'AuditFormatter', ['redactSensitiveFields', 'formatActorLabel', 'summarizeDiffKeys']],
  ['server/utils/webhookSigner', 'WebhookSigner', ['buildSignatureHeader', 'parseToleranceWindow', 'verifyReplayWindow']],
  ['client/components/ToastBanner', 'ToastBannerModel', ['enqueueToast', 'dismissToastById', 'formatToastAria']],
  ['client/components/ConfirmModal', 'ConfirmModalState', ['openConfirmDialog', 'resolveConfirmChoice', 'buildDialogCopy']],
  ['client/components/SidebarNav', 'SidebarNavModel', ['buildNavSections', 'markActiveRoute', 'countSectionBadges']],
  ['client/components/FilterChips', 'FilterChipsBar', ['toggleChipSelection', 'serializeFilterQuery', 'clearAllChips']],
  ['client/utils/a11y', 'A11yAnnouncer', ['buildLiveRegionText', 'computeFocusTrapOrder', 'resolveAriaExpanded']],
  ['client/utils/formatters', 'DisplayFormatters', ['formatCurrencyCents', 'truncateEllipsis', 'formatRelativeBadge']],
  ['client/utils/debounce', 'InputDebouncer', ['createPendingWindow', 'flushPendingArgs', 'cancelScheduledRun']],
  ['client/services/offlineSync', 'OfflineSyncQueue', ['enqueueOfflinePatch', 'dedupeByEntityKey', 'summarizeQueueLag']],
  ['shared/featureMatrix', 'FeatureMatrix', ['evaluateTenantFlag', 'listEnabledCapabilities', 'mergeOverrides']],
  ['shared/errorCodes', 'ProblemDetails', ['buildProblemJson', 'mapStatusToTitle', 'formatFieldViolations']],
  ['shared/sortKeys', 'StableSorter', ['buildMultiKeyComparator', 'normalizeSortDirection', 'rankPriorityWeight']],
  ['shared/searchTokenizer', 'SearchTokenizer', ['tokenizeSearchTerms', 'scorePrefixMatch', 'highlightMatchedTokens']],
];

function padRepoToScale(baseFiles, domain, {isTs = true, isFullstack = false} = {}) {
  const files = {...baseFiles};
  const ext = isTs ? 'ts' : 'js';
  const countChars = () => Object.values(files).reduce((s, v) => s + v.length, 0);

  let idx = 0;
  // Filter templates relevant to server vs fullstack
  const pool = isFullstack
    ? DISTRACTOR_TEMPLATES
    : DISTRACTOR_TEMPLATES.filter(([p]) => !p.startsWith('client/'));

  let addedDistractors = 0;
  while (
    (Object.keys(files).length < 22 || countChars() < 36_000 || (addedDistractors < 2 && countChars() < 168_000)) &&
    Object.keys(files).length < 110 &&
    countChars() < 168_000 &&
    idx < 80
  ) {
    addedDistractors++;
    const base = pool[idx % pool.length];
    const wave = Math.floor(idx / pool.length);
    const relBase = wave === 0 ? base[0] : `${base[0]}V${wave + 1}`;
    const cls = wave === 0 ? base[1] : `${base[1]}V${wave + 1}`;
    const fns = wave === 0 ? base[2] : base[2].map(f => `${f}V${wave + 1}`);
    const relPath = `${relBase}.${ext}`;
    idx++;
    if (files[relPath]) continue;

    const iface = isTs
      ? `export interface ${cls}Options {\n  domain: string;\n  enabled: boolean;\n  maxItems: number;\n  tags: string[];\n}\n\n`
      : '';
    const padBlock = countChars() < 36_000
      ? `\nexport const ${cls.toUpperCase()}_PRESETS${isTs ? `: Record<string, ${cls}Options>` : ''} = {\n` +
        `  default: { domain: ${JSON.stringify(domain)}, enabled: true, maxItems: ${25 + idx}, tags: [${JSON.stringify(domain)}, 'stable'] },\n` +
        `  strict: { domain: ${JSON.stringify(domain)}, enabled: true, maxItems: ${10 + idx}, tags: [${JSON.stringify(domain)}, 'strict', 'audit'] },\n` +
        `};\n`
      : '';

    const fnBlocks = fns.map((fn, fi) => {
      const sig = isTs ? `(input: Record<string, unknown>, limit: number = ${16 + fi * 4}): Record<string, unknown>` : `(input, limit = ${16 + fi * 4})`;
      return [
        `export function ${fn}${sig} {`,
        `  const keys = Object.keys(input || {}).sort();`,
        `  const sliced = keys.slice(0, Math.max(0, limit));`,
        `  return {`,
        `    module: ${JSON.stringify(cls)},`,
        `    operation: ${JSON.stringify(fn)},`,
        `    domain: ${JSON.stringify(domain)},`,
        `    keyCount: sliced.length,`,
        `    keys: sliced,`,
        `  };`,
        `}`,
      ].join('\n');
    }).join('\n\n');

    files[relPath] = `${iface}${padBlock}\n${fnBlocks}\n`;
  }

  for (const k of Object.keys(files)) {
    if (/\.(?:js|ts|mjs|cjs)$/i.test(k)) {
      files[k] = rewriteNodeBuiltins(files[k]);
    }
  }
  // Ensure file count and size fit target bounds cleanly
  const finalChars = countChars();
  const estTokens = Math.ceil(finalChars / 3.5);
  if (Object.keys(files).length < MIN_REPO_FILES || Object.keys(files).length > MAX_REPO_FILES) {
    throw new Error(`Repo ${domain} fileCount ${Object.keys(files).length} outside [${MIN_REPO_FILES}, ${MAX_REPO_FILES}]`);
  }
  if (estTokens < MIN_REPO_TOKENS_EST || estTokens > MAX_REPO_TOKENS_EST) {
    throw new Error(`Repo ${domain} estTokens ${estTokens} outside [${MIN_REPO_TOKENS_EST}, ${MAX_REPO_TOKENS_EST}]`);
  }
  return files;
}

// ---------------------------------------------------------------------------
// Deterministic Local HTTP Server & Live Capture Recorders
// ---------------------------------------------------------------------------
function createDeterministicHttpServer() {
  let handler = null;
  const server = http.createServer((req, res) => {
    const chunks = [];
    req.on('data', c => chunks.push(c));
    req.on('end', () => {
      const bodyStr = Buffer.concat(chunks).toString('utf8');
      const result = typeof handler === 'function'
        ? handler({method: req.method, url: req.url, headers: req.headers, body: bodyStr})
        : {status: 404, body: JSON.stringify({error: 'not_found'})};
      const {status = 200, headers = {'content-type': 'application/json'}, body = '{}'} = result ?? {};
      const buf = Buffer.isBuffer(body) ? body : Buffer.from(typeof body === 'string' ? body : JSON.stringify(body), 'utf8');
      res.writeHead(status, {...headers, 'content-length': buf.length});
      res.end(buf);
    });
  });
  return {
    async start() {
      await new Promise(r => server.listen(0, '127.0.0.1', r));
      return server.address().port;
    },
    setHandler(fn) {
      handler = fn;
    },
    async stop() {
      await new Promise(r => server.close(r));
    },
  };
}

function seedWorkDir(workDir, worldFiles) {
  for (const [rel, content] of Object.entries(worldFiles ?? {})) {
    const abs = join(workDir, rel);
    mkdirSync(dirname(abs), {recursive: true});
    writeFileSync(abs, typeof content === 'string' ? content : JSON.stringify(content, null, 2), 'utf8');
  }
}

async function runLiveCapture({
  mode, // 'devserver' | 'fullstack'
  files,
  entryFile,
  entry = 'run',
  args = [],
  worldFiles = {},
  worldEnv = {},
  initialHtml = DEFAULT_BROWSER_HTML,
  initialUrl = DEFAULT_BROWSER_URL,
  storage = {},
  dialogs = {},
  httpHandler = null,
  httpServer = null,
  port = 0,
}) {
  const workDir = mkdtempSync(join(tmpdir(), 'wave5-js-'));
  try {
    seedWorkDir(workDir, worldFiles);
    const recordedCalls = [];
    let clockMs = 1740000000000;
    let uuidSeq = 0;

    const liveIo = createLiveNodeIoRecorder(recordedCalls, {
      workDir,
      env: {...worldEnv},
      timeoutMs: 4000,
      maxCalls: 128,
      encodeReadable,
    });
    liveIo.uuid = () => {
      const hex = String(++uuidSeq).padStart(12, '0');
      const u = `55551111-2222-4333-8444-${hex}`;
      recordedCalls.push({operation: 'platform.uuid', arguments: [], status: 'fulfilled', result: u});
      return u;
    };

    let fetchFn;
    if (mode === 'devserver' && httpServer) {
      httpServer.setHandler(httpHandler);
      const {liveFetch} = createLiveFetchRecorder(recordedCalls, {timeoutMs: 4000, encodeReadable});
      fetchFn = liveFetch;
    } else {
      let httpIdx = 0;
      fetchFn = async (reqInput, reqInit) => {
        const norm = normalizeFetchRequest(reqInput, reqInit);
        const [url, method, headers, body] = norm;
        const outcome = typeof httpHandler === 'function'
          ? await httpHandler({url, method, headers, body, index: httpIdx++})
          : {status: 200, statusText: 'OK', url, headers: {'content-type': 'application/json'}, body: '{}'};
        if (outcome?.reject) {
          const errObj = {name: outcome.name ?? 'TypeError', message: outcome.message ?? 'Network request failed'};
          recordedCalls.push({operation: 'http.request', arguments: encodeReadable(norm), status: 'rejected', result: encodeReadable(errObj)});
          throw errObj;
        }
        const payload = {
          status: outcome.status ?? 200,
          statusText: outcome.statusText ?? 'OK',
          url: outcome.url ?? url,
          headers: outcome.headers ?? {'content-type': 'application/json'},
          body: typeof outcome.body === 'string' ? outcome.body : JSON.stringify(outcome.body ?? {}),
        };
        recordedCalls.push({operation: 'http.request', arguments: encodeReadable(norm), status: 'fulfilled', result: encodeReadable(payload)});
        return payload;
      };
    }

    const localMap = new Map(Object.entries(storage.local ?? {}));
    const sessionMap = new Map(Object.entries(storage.session ?? {}));
    const confirms = Array.isArray(dialogs.confirm) ? [...dialogs.confirm] : [];
    const prompts = Array.isArray(dialogs.prompt) ? [...dialogs.prompt] : [];
    let confirmIdx = 0;
    let promptIdx = 0;
    const getMap = area => (area === 'session' ? sessionMap : localMap);

    const browserInvoke = (op, rawArgs) => {
      const opArgs = Array.from(rawArgs ?? []);
      let result = null;
      if (op === 'browser.storageGet') result = getMap(opArgs[0]).has(opArgs[1]) ? getMap(opArgs[0]).get(opArgs[1]) : null;
      else if (op === 'browser.storageSet') { getMap(opArgs[0]).set(opArgs[1], String(opArgs[2])); result = null; }
      else if (op === 'browser.storageRemove') { getMap(opArgs[0]).delete(opArgs[1]); result = null; }
      else if (op === 'browser.storageClear') { getMap(opArgs[0]).clear(); result = null; }
      else if (op === 'browser.alert') result = null;
      else if (op === 'browser.confirm') result = confirmIdx < confirms.length ? Boolean(confirms[confirmIdx++]) : true;
      else if (op === 'browser.prompt') result = promptIdx < prompts.length ? prompts[promptIdx++] : (opArgs[1] ?? '');
      recordedCalls.push({operation: op, arguments: encodeReadable(opArgs), status: 'fulfilled', result: encodeReadable(result)});
      return result;
    };

    const context = vm.createContext({
      URL, URLSearchParams, TextEncoder, TextDecoder, atob, btoa, structuredClone, Buffer,
      __platformNodeIo: liveIo,
      __platformFetch: fetchFn,
      ...(mode === 'fullstack' ? {
        __browserInvoke: browserInvoke,
        __browserInitialHtml: initialHtml,
        __browserInitialUrl: initialUrl,
      } : {}),
      queueMicrotask: cb => queueMicrotask(cb),
      console: Object.fromEntries(['log', 'info', 'warn', 'error'].map(level => [level, (...xs) => {
        recordedCalls.push({
          operation: 'platform.console.' + level,
          arguments: encodeReadable(xs),
          status: 'fulfilled',
          result: {$js: 'undefined'},
        });
      }])),
    }, {codeGeneration: {strings: false, wasm: false}});

    new vm.Script(VM_FETCH_RUNTIME_SCRIPT).runInContext(context, {timeout: 4000});
    new vm.Script(VM_NODE_IO_RUNTIME_SCRIPT).runInContext(context, {timeout: 4000});
    context.__recDateNow = () => {
      const v = clockMs;
      clockMs += 1000;
      recordedCalls.push({operation: 'platform.dateNow', arguments: [], status: 'fulfilled', result: v});
      return v;
    };
    new vm.Script('Date.now = __recDateNow;').runInContext(context, {timeout: 1000});
    new vm.Script('(function(){let s=17>>>0;Math.random=function(){s=(Math.imul(s,1664525)+1013904223)>>>0;return s/4294967296;};})()').runInContext(context, {timeout: 1000});
    if (mode === 'fullstack') {
      new vm.Script(VM_BROWSER_DOM_RUNTIME_SCRIPT).runInContext(context, {timeout: 4000});
    }

    const res = await executeVirtualCodebaseInContext({
      context,
      files,
      entryFile,
      entry,
      initialLoadedFiles: [entryFile],
      args: structuredClone(args),
      timeoutMs: 8000,
      traceMode: false,
      onCodeLoadEvent() {},
      setTraceActive() {},
    });
    if (res.kind === 'throw') {
      throw new Error(`Guest threw: ${res.value?.name ?? 'Error'}: ${res.value?.message ?? String(res.value)}`);
    }
    return {calls: recordedCalls, value: res.value};
  } finally {
    rmSync(workDir, {recursive: true, force: true});
  }
}

// ---------------------------------------------------------------------------
// App Template Generators (16 Part A Dev-Server + 12 Part B Fullstack)
// ---------------------------------------------------------------------------
// Each app is a distinct multi-file architecture combining real OSS libraries
// (rou3/radix3, cookie-es, valita/jsonschema, lowdb, nanostores/tanstack-store/
// preact/signals, dayjs/jsondiffpatch/neverthrow/marked/js-yaml/smol-toml/
// dotenv/ini/node-ignore/d3-array/devalue/dot-prop) with realistic layered
// server/middleware/routes/db and client/store/api/view files.

function makeValidatorSnippet(validatorLib, isTs, schemaConfig) {
  if (validatorLib === 'valita') {
    const props = Object.entries(schemaConfig.fields).map(([k, spec]) => {
      let rule = spec.type === 'number'
        ? `v.number()`
        : spec.type === 'boolean'
          ? `v.boolean()`
          : spec.type === 'enum'
            ? `v.union(${spec.values.map(x => `v.literal(${JSON.stringify(x)})`).join(', ')})`
            : spec.type === 'array'
              ? `v.array(v.string())`
              : `v.string()`;
      if (spec.min !== undefined && spec.type === 'string') {
        rule += `.chain(s => s.trim().length >= ${spec.min} ? v.ok(s.trim()) : v.err('must be at least ${spec.min} chars'))`;
      } else if (spec.min !== undefined && spec.type === 'number') {
        rule += `.chain(n => n >= ${spec.min} ? v.ok(n) : v.err('must be >= ${spec.min}'))`;
      }
      if (spec.max !== undefined && spec.type === 'number') {
        rule += `.chain(n => n <= ${spec.max} ? v.ok(n) : v.err('must be <= ${spec.max}'))`;
      }
      if (spec.email) {
        rule += `.chain(s => s.includes('@') && s.includes('.') ? v.ok(s) : v.err('invalid email'))`;
      }
      if (spec.optional) rule += `.optional()`;
      return `  ${k}: ${rule},`;
    }).join('\n');
    return `import * as v from '../oss/valita/index.ts';

export const createSchema = v.object({
${props}
});

export function validateCreatePayload(raw${isTs ? ': unknown' : ''}) {
  const res = createSchema.try(raw);
  if (!res.ok) {
    return { ok: false${isTs ? ' as const' : ''}, error: res.message };
  }
  return { ok: true${isTs ? ' as const' : ''}, data: res.value };
}

export function validatePatchPayload(raw${isTs ? ': unknown' : ''}) {
  const patchSchema = createSchema.partial();
  const res = patchSchema.try(raw);
  if (!res.ok) {
    return { ok: false${isTs ? ' as const' : ''}, error: res.message };
  }
  return { ok: true${isTs ? ' as const' : ''}, data: res.value };
}
`;
  }

  if (validatorLib === 'schema-typed') {
    const buildRules = (requireFields) => Object.entries(schemaConfig.fields).map(([k, spec]) => {
      let rule = spec.type === 'number'
        ? `NumberType()`
        : spec.type === 'boolean'
          ? `BooleanType()`
          : spec.type === 'array'
            ? `ArrayType()`
            : `StringType()`;
      if (requireFields && !spec.optional) rule += `.isRequired()`;
      if (spec.min !== undefined && spec.type === 'string') rule += `.minLength(${spec.min})`;
      if (spec.min !== undefined && spec.type === 'number') rule += `.min(${spec.min})`;
      if (spec.max !== undefined && spec.type === 'number') rule += `.max(${spec.max})`;
      if (spec.type === 'enum') rule += `.isOneOf(${JSON.stringify(spec.values)})`;
      if (spec.email) rule += `.isEmail()`;
      return `  ${k}: ${rule},`;
    }).join('\n');
    return `import { SchemaModel, StringType, NumberType, BooleanType, ArrayType } from '../oss/schema-typed/index.ts';

const createModel = SchemaModel({
${buildRules(true)}
});
const patchModel = SchemaModel({
${buildRules(false)}
});

export function validateCreatePayload(raw: unknown) {
  const obj = (raw && typeof raw === 'object' ? raw : {}) as Record<string, unknown>;
  const check = createModel.check(obj) as Record<string, { hasError: boolean; errorMessage?: string }>;
  const errs = Object.entries(check).filter(([, r]) => r.hasError).map(([k, r]) => k + ': ' + (r.errorMessage || 'invalid'));
  if (errs.length) return { ok: false as const, error: errs.join('; ') };
  return { ok: true as const, data: obj };
}

export function validatePatchPayload(raw: unknown) {
  const obj = (raw && typeof raw === 'object' ? raw : {}) as Record<string, unknown>;
  const check = patchModel.check(obj) as Record<string, { hasError: boolean; errorMessage?: string }>;
  const errs = Object.entries(check).filter(([k, r]) => Object.prototype.hasOwnProperty.call(obj, k) && r.hasError).map(([k, r]) => k + ': ' + (r.errorMessage || 'invalid'));
  if (errs.length) return { ok: false as const, error: errs.join('; ') };
  return { ok: true as const, data: obj };
}
`;
  }

  if (validatorLib === 'superstruct') {
    const buildRules = (requireFields) => Object.entries(schemaConfig.fields).map(([k, spec]) => {
      let rule = spec.type === 'number'
        ? `number()`
        : spec.type === 'boolean'
          ? `boolean()`
          : spec.type === 'array'
            ? `array(string())`
            : spec.type === 'enum'
              ? `enums(${JSON.stringify(spec.values)})`
              : `string()`;
      if (spec.min !== undefined && spec.type === 'string') rule = `size(${rule}, ${spec.min}, 256)`;
      if (spec.min !== undefined && spec.type === 'number') rule = `min(${rule}, ${spec.min})`;
      if (spec.max !== undefined && spec.type === 'number') rule = `max(${rule}, ${spec.max})`;
      if (!requireFields || spec.optional) rule = `optional(${rule})`;
      return `  ${k}: ${rule},`;
    }).join('\n');
    return isTs
      ? `import { type, string, number, boolean, array, enums, optional, size, min, max, validate } from '../oss/superstruct/index.ts';

const createStruct = type({
${buildRules(true)}
});
const patchStruct = type({
${buildRules(false)}
});

export function validateCreatePayload(raw: unknown) {
  const [err, val] = validate(raw || {}, createStruct);
  if (err) return { ok: false as const, error: err.message };
  return { ok: true as const, data: val as Record<string, unknown> };
}

export function validatePatchPayload(raw: unknown) {
  const [err, val] = validate(raw || {}, patchStruct);
  if (err) return { ok: false as const, error: err.message };
  return { ok: true as const, data: val as Record<string, unknown> };
}
`
      : `const { type, string, number, boolean, array, enums, optional, size, min, max, validate } = require('../oss/superstruct/index.ts');

const createStruct = type({
${buildRules(true)}
});
const patchStruct = type({
${buildRules(false)}
});

function validateCreatePayload(raw) {
  const [err, val] = validate(raw || {}, createStruct);
  if (err) return { ok: false, error: err.message };
  return { ok: true, data: val };
}

function validatePatchPayload(raw) {
  const [err, val] = validate(raw || {}, patchStruct);
  if (err) return { ok: false, error: err.message };
  return { ok: true, data: val };
}

module.exports = { validateCreatePayload, validatePatchPayload };
`;
  }

  // jsonschema (JS)
  const props = {};
  const required = [];
  for (const [k, spec] of Object.entries(schemaConfig.fields)) {
    if (!spec.optional) required.push(k);
    if (spec.type === 'number') props[k] = {type: 'number', ...(spec.min !== undefined ? {minimum: spec.min} : {}), ...(spec.max !== undefined ? {maximum: spec.max} : {})};
    else if (spec.type === 'boolean') props[k] = {type: 'boolean'};
    else if (spec.type === 'enum') props[k] = {type: 'string', enum: spec.values};
    else if (spec.type === 'array') props[k] = {type: 'array', items: {type: 'string'}};
    else props[k] = {type: 'string', ...(spec.min !== undefined ? {minLength: spec.min} : {}), ...(spec.email ? {pattern: '^[^@]+@[^@]+\\.[^@]+$'} : {})};
  }
  const createJson = JSON.stringify({type: 'object', properties: props, required, additionalProperties: true}, null, 2);
  const patchJson = JSON.stringify({type: 'object', properties: props, additionalProperties: true}, null, 2);
  return `const { Validator } = require('../oss/jsonschema/index.js');
const validator = new Validator();
const createSchema = ${createJson};
const patchSchema = ${patchJson};

function validateCreatePayload(raw) {
  const res = validator.validate(raw || {}, createSchema);
  if (!res.valid) {
    return { ok: false, error: res.errors.map(e => e.stack).join('; ') };
  }
  return { ok: true, data: raw };
}

function validatePatchPayload(raw) {
  const res = validator.validate(raw || {}, patchSchema);
  if (!res.valid) {
    return { ok: false, error: res.errors.map(e => e.stack).join('; ') };
  }
  return { ok: true, data: raw };
}

module.exports = { validateCreatePayload, validatePatchPayload };
`;
}

function buildServerCoreFiles(spec, ossCacheDir, statefulCacheDir, {isFullstack = false} = {}) {
  const isTs = spec.isTs;
  const ext = isTs ? 'ts' : 'js';
  const files = {};

  // Bundle real OSS packages
  Object.assign(files, loadOssPackage(spec.routerLib, ossCacheDir, statefulCacheDir));
  Object.assign(files, loadOssPackage('cookie-es', ossCacheDir, statefulCacheDir));
  Object.assign(files, loadOssPackage(spec.validatorLib, ossCacheDir, statefulCacheDir));
  Object.assign(files, loadOssPackage('lowdb', ossCacheDir, statefulCacheDir));
  if (spec.stateLib) {
    Object.assign(files, loadOssPackage(spec.stateLib, ossCacheDir, statefulCacheDir));
  }
  if (spec.usePreact) {
    Object.assign(files, loadOssPackage('preact', ossCacheDir, statefulCacheDir));
  }
  for (const extraLib of spec.extraOssLibs) {
    Object.assign(files, loadOssPackage(extraLib, ossCacheDir, statefulCacheDir));
  }

  // server/types
  if (isTs) {
    files['server/types.ts'] = `export interface SessionUser {
  id: string;
  username: string;
  role: 'admin' | 'editor' | 'viewer';
  token: string;
}

export interface DomainItem {
  id: string;
  createdAt: number;
  updatedAt: number;
  status: string;
  [key: string]: unknown;
}

export interface DbSchema {
  users: SessionUser[];
  sessions: Record<string, { userId: string; role: 'admin' | 'editor' | 'viewer'; issuedAt: number }>;
  items: DomainItem[];
  audit: Array<{ at: number; action: string; targetId: string; diff?: unknown }>;
}

export interface HttpReq {
  method: string;
  url: string;
  headers?: Record<string, string>;
  body?: unknown;
}

export interface HttpRes {
  status: number;
  headers: Record<string, string>;
  body: Record<string, unknown>;
}
`;
  }

  // server/config
  files[`server/config.${ext}`] = isTs
    ? `import * as fs from 'node:fs';
${spec.configParser === 'dotenv' ? "import * as dotenv from '../oss/dotenv/main.js';" : ''}
${spec.configParser === 'yaml' ? "import { load as loadYaml } from '../oss/js-yaml/index.js';" : ''}
${spec.configParser === 'toml' ? "import { parse as parseToml } from '../oss/smol-toml/index.ts';" : ''}
${spec.configParser === 'ini' ? "import * as ini from '../oss/ini/ini.js';" : ''}

export interface AppConfig {
  authStrict: boolean;
  sessionSecret: string;
  webhookUrl: string;
  defaultStatus: string;
  extra: Record<string, unknown>;
}

export function loadAppConfig(webhookUrl: string): AppConfig {
  const authStrict = process.env.AUTH_STRICT !== '0';
  const sessionSecret = process.env.SESSION_SECRET || 'dev-secret-${spec.slug}';
  const defaultStatus = process.env.DEFAULT_STATUS || ${JSON.stringify(spec.defaultStatus)};
  let extra: Record<string, unknown> = {};
  ${spec.configFile ? `if (fs.existsSync(${JSON.stringify(spec.configFile)})) {
    const raw = fs.readFileSync(${JSON.stringify(spec.configFile)}, 'utf8');
    ${spec.configParser === 'dotenv' ? 'extra = dotenv.parse(raw);' : ''}
    ${spec.configParser === 'yaml' ? 'extra = (loadYaml(raw) as Record<string, unknown>) || {};' : ''}
    ${spec.configParser === 'toml' ? 'extra = (parseToml(raw) as Record<string, unknown>) || {};' : ''}
    ${spec.configParser === 'ini' ? 'extra = (ini.parse(raw) as Record<string, unknown>) || {};' : ''}
  }` : ''}
  return { authStrict, sessionSecret, webhookUrl, defaultStatus, extra };
}
`
    : `const fs = require('fs');
${spec.configParser === 'dotenv' ? "const dotenv = require('../oss/dotenv/main.js');" : ''}
${spec.configParser === 'yaml' ? "const { load: loadYaml } = require('../oss/js-yaml/index.js');" : ''}
${spec.configParser === 'toml' ? "const { parse: parseToml } = require('../oss/smol-toml/index.ts');" : ''}
${spec.configParser === 'ini' ? "const ini = require('../oss/ini/ini.js');" : ''}

function loadAppConfig(webhookUrl) {
  const authStrict = process.env.AUTH_STRICT !== '0';
  const sessionSecret = process.env.SESSION_SECRET || 'dev-secret-${spec.slug}';
  const defaultStatus = process.env.DEFAULT_STATUS || ${JSON.stringify(spec.defaultStatus)};
  let extra = {};
  ${spec.configFile ? `if (fs.existsSync(${JSON.stringify(spec.configFile)})) {
    const raw = fs.readFileSync(${JSON.stringify(spec.configFile)}, 'utf8');
    ${spec.configParser === 'dotenv' ? 'extra = dotenv.parse(raw);' : ''}
    ${spec.configParser === 'yaml' ? 'extra = loadYaml(raw) || {};' : ''}
    ${spec.configParser === 'toml' ? 'extra = parseToml(raw) || {};' : ''}
    ${spec.configParser === 'ini' ? 'extra = ini.parse(raw) || {};' : ''}
  }` : ''}
  return { authStrict, sessionSecret, webhookUrl, defaultStatus, extra };
}

module.exports = { loadAppConfig };
`;

  // server/db (uses real lowdb LowSync + MemorySync + fs persistence + optional jsondiffpatch)
  const hasDiff = spec.extraOssLibs.includes('jsondiffpatch');
  files[`server/db.${ext}`] = isTs
    ? `import * as fs from 'node:fs';
import { LowSync } from '../oss/lowdb/core/Low.ts';
import { MemorySync } from '../oss/lowdb/adapters/Memory.ts';
${hasDiff ? "import { diff as jsonDiff } from '../oss/jsondiffpatch/index.ts';" : ''}
import type { DbSchema, DomainItem } from './types.ts';

export class PersistedStore {
  public db: LowSync<DbSchema>;
  private filePath: string;

  constructor(filePath: string) {
    this.filePath = filePath;
    this.db = new LowSync<DbSchema>(new MemorySync<DbSchema>(), {
      users: [],
      sessions: {},
      items: [],
      audit: [],
    });
    if (fs.existsSync(this.filePath)) {
      const parsed = JSON.parse(fs.readFileSync(this.filePath, 'utf8')) as Partial<DbSchema>;
      this.db.data = {
        users: parsed.users ?? [],
        sessions: parsed.sessions ?? {},
        items: parsed.items ?? [],
        audit: parsed.audit ?? [],
      };
    }
  }

  public flush(): void {
    fs.writeFileSync(this.filePath, JSON.stringify(this.db.data, null, 2), 'utf8');
  }

  public recordAudit(action: string, targetId: string, before?: DomainItem, after?: DomainItem): void {
    const entry: { at: number; action: string; targetId: string; diff?: unknown } = {
      at: Date.now(),
      action,
      targetId,
    };
    ${hasDiff ? 'if (before && after) entry.diff = jsonDiff(before, after);' : 'if (before && after) entry.diff = { beforeStatus: before.status, afterStatus: after.status };'}
    this.db.data.audit.push(entry);
  }
}
`
    : `const fs = require('fs');
const { LowSync } = require('../oss/lowdb/core/Low.ts');
const { MemorySync } = require('../oss/lowdb/adapters/Memory.ts');
${hasDiff ? "const { diff: jsonDiff } = require('../oss/jsondiffpatch/index.ts');" : ''}

class PersistedStore {
  constructor(filePath) {
    this.filePath = filePath;
    this.db = new LowSync(new MemorySync(), {
      users: [],
      sessions: {},
      items: [],
      audit: [],
    });
    if (fs.existsSync(this.filePath)) {
      const parsed = JSON.parse(fs.readFileSync(this.filePath, 'utf8'));
      this.db.data = {
        users: parsed.users || [],
        sessions: parsed.sessions || {},
        items: parsed.items || [],
        audit: parsed.audit || [],
      };
    }
  }

  flush() {
    fs.writeFileSync(this.filePath, JSON.stringify(this.db.data, null, 2), 'utf8');
  }

  recordAudit(action, targetId, before, after) {
    const entry = { at: Date.now(), action, targetId };
    ${hasDiff ? 'if (before && after) entry.diff = jsonDiff(before, after);' : 'if (before && after) entry.diff = { beforeStatus: before.status, afterStatus: after.status };'}
    this.db.data.audit.push(entry);
  }
}

module.exports = { PersistedStore };
`;

  // server/validators
  files[`server/validators.${ext}`] = makeValidatorSnippet(spec.validatorLib, isTs, spec.schema);

  // server/middleware/auth (uses real cookie-es + optional neverthrow)
  const hasNeverthrow = spec.extraOssLibs.includes('neverthrow');
  files[`server/middleware/auth.${ext}`] = isTs
    ? `import { parseCookie, serializeCookie } from '../../oss/cookie-es/index.ts';
${hasNeverthrow ? "import { ok, err, type Result } from '../../oss/neverthrow/index.ts';" : ''}
import type { PersistedStore } from '../db.ts';
import type { SessionUser } from '../types.ts';

export function issueSessionCookie(store: PersistedStore, user: SessionUser): string {
  const sid = 'sid_' + user.id + '_' + user.token;
  store.db.data.sessions[sid] = { userId: user.id, role: user.role, issuedAt: Date.now() };
  return serializeCookie('sid', sid, { httpOnly: true, path: '/', sameSite: 'lax' });
}

export function authenticateRequest(
  store: PersistedStore,
  headers: Record<string, string> | undefined,
  requiredRole: 'viewer' | 'editor' | 'admin' = 'editor',
)${hasNeverthrow ? ": Result<{ userId: string; role: string }, { status: number; code: string }>" : ''} {
  const rawCookie = headers?.cookie || headers?.Cookie || '';
  const parsed = parseCookie(rawCookie);
  const sid = parsed.sid;
  const session = sid ? store.db.data.sessions[sid] : undefined;
  if (!session) {
    return ${hasNeverthrow ? "err({ status: 401, code: 'unauthorized' })" : "{ ok: false as const, status: 401, code: 'unauthorized' }"};
  }
  const rank = { viewer: 1, editor: 2, admin: 3 };
  if (rank[session.role] < rank[requiredRole]) {
    return ${hasNeverthrow ? "err({ status: 403, code: 'forbidden' })" : "{ ok: false as const, status: 403, code: 'forbidden' }"};
  }
  return ${hasNeverthrow ? 'ok({ userId: session.userId, role: session.role })' : '{ ok: true as const, userId: session.userId, role: session.role }'};
}
`
    : `const { parseCookie, serializeCookie } = require('../../oss/cookie-es/index.ts');

function issueSessionCookie(store, user) {
  const sid = 'sid_' + user.id + '_' + user.token;
  store.db.data.sessions[sid] = { userId: user.id, role: user.role, issuedAt: Date.now() };
  return serializeCookie('sid', sid, { httpOnly: true, path: '/', sameSite: 'lax' });
}

function authenticateRequest(store, headers, requiredRole = 'editor') {
  const rawCookie = (headers && (headers.cookie || headers.Cookie)) || '';
  const parsed = parseCookie(rawCookie);
  const sid = parsed.sid;
  const session = sid ? store.db.data.sessions[sid] : undefined;
  if (!session) {
    return { ok: false, status: 401, code: 'unauthorized' };
  }
  const rank = { viewer: 1, editor: 2, admin: 3 };
  if (rank[session.role] < rank[requiredRole]) {
    return { ok: false, status: 403, code: 'forbidden' };
  }
  return { ok: true, userId: session.userId, role: session.role };
}

module.exports = { issueSessionCookie, authenticateRequest };
`;

  // server/services/domainHelper (exercises domain-specific OSS lib!)
  files[`server/services/domainHelper.${ext}`] = spec.domainHelperCode(isTs);

  // server/router (uses real rou3, radix3, or path-to-regexp + auth + validators + db + domainHelper + webhook fetch!)
  const routerImport = spec.routerLib === 'rou3'
    ? '../oss/rou3/index.ts'
    : spec.routerLib === 'radix3'
      ? '../oss/radix3/index.ts'
      : '../oss/path-to-regexp/index.ts';
  const authResultCheck = hasNeverthrow
    ? `const auth = authenticateRequest(store, req.headers, requiredRole);\n  if (auth.isErr()) return { status: auth.error.status, headers: { 'content-type': 'application/json' }, body: { error: auth.error.code } };`
    : `const auth = authenticateRequest(store, req.headers, requiredRole);\n  if (!auth.ok) return { status: auth.status, headers: { 'content-type': 'application/json' }, body: { error: auth.code } };`;

  files[`server/router.${ext}`] = isTs
    ? `import * as crypto from 'node:crypto';
import { createRouter, addRoute, findRoute } from '${routerImport}';
import type { AppConfig } from './config.ts';
import type { PersistedStore } from './db.ts';
import { authenticateRequest, issueSessionCookie } from './middleware/auth.ts';
import { validateCreatePayload, validatePatchPayload } from './validators.ts';
import { enrichRecord, summarizeCollection } from './services/domainHelper.ts';
import type { DomainItem, HttpReq, HttpRes } from './types.ts';

type RouteHandler = (req: HttpReq, params: Record<string, string>, query: URLSearchParams) => Promise<HttpRes>;

export function createAppRouter(store: PersistedStore, config: AppConfig) {
  const router = createRouter<RouteHandler>();

  const requireAuth = (req: HttpReq, requiredRole: 'viewer' | 'editor' | 'admin' = 'editor'): HttpRes | null => {
    if (!config.authStrict) return null;
    ${authResultCheck}
    return null;
  };

  addRoute(router, 'POST', '/api/register', async (req) => {
    const body = (req.body || {}) as Record<string, unknown>;
    const username = String(body.username || '').trim();
    const role = (body.role === 'admin' || body.role === 'viewer' ? body.role : 'editor') as 'admin' | 'editor' | 'viewer';
    if (!username) {
      return { status: 422, headers: { 'content-type': 'application/json' }, body: { error: 'username required' } };
    }
    if (store.db.data.users.some(u => u.username === username)) {
      return { status: 409, headers: { 'content-type': 'application/json' }, body: { error: 'user_exists' } };
    }
    const id = 'u_' + crypto.randomUUID().slice(0, 8);
    const user = { id, username, role, token: String(body.token || 'tok_' + username) };
    store.db.data.users.push(user);
    store.flush();
    return { status: 201, headers: { 'content-type': 'application/json' }, body: { user: { id, username, role } } };
  });

  addRoute(router, 'POST', '/api/login', async (req) => {
    const body = (req.body || {}) as Record<string, unknown>;
    const username = String(body.username || '');
    const user = store.db.data.users.find(u => u.username === username);
    if (!user || (body.token && body.token !== user.token)) {
      console.warn('login failed for', username);
      return { status: 401, headers: { 'content-type': 'application/json' }, body: { error: 'invalid_credentials' } };
    }
    const cookie = issueSessionCookie(store, user);
    store.flush();
    return { status: 200, headers: { 'content-type': 'application/json', 'set-cookie': cookie }, body: { authenticated: true, role: user.role } };
  });

  addRoute(router, 'POST', '/api/${spec.resource}', async (req) => {
    const denied = requireAuth(req, 'editor');
    if (denied) return denied;
    const valid = validateCreatePayload(req.body);
    if (!valid.ok) {
      console.warn('validation failed:', valid.error);
      return { status: 422, headers: { 'content-type': 'application/json' }, body: { error: 'validation_error', detail: valid.error } };
    }
    const now = Date.now();
    const id = String(store.db.data.items.length + 1);
    const baseItem: DomainItem = {
      id,
      ...(valid.data as Record<string, unknown>),
      status: String((valid.data as Record<string, unknown>).status || config.defaultStatus),
      createdAt: now,
      updatedAt: now,
    };
    const item = enrichRecord(baseItem, config.extra);
    if (config.webhookUrl) {
      const resp = await fetch(config.webhookUrl, {
        method: 'POST',
        headers: { 'content-type': 'application/json' },
        body: JSON.stringify({ event: '${spec.resource}.created', id: item.id, status: item.status }),
      });
      if (!resp.ok) {
        console.error('webhook rejected creation:', resp.status);
        return { status: 500, headers: { 'content-type': 'application/json' }, body: { error: 'upstream_webhook_failed', upstreamStatus: resp.status } };
      }
    }
    store.db.data.items.push(item);
    store.recordAudit('create', item.id);
    store.flush();
    return { status: 201, headers: { 'content-type': 'application/json' }, body: { item } };
  });

  addRoute(router, 'GET', '/api/${spec.resource}', async (req, _params, query) => {
    const statusFilter = query.get('status');
    const all = store.db.data.items;
    const filtered = statusFilter ? all.filter(it => it.status === statusFilter) : all;
    const summary = summarizeCollection(filtered);
    return { status: 200, headers: { 'content-type': 'application/json' }, body: { items: filtered, count: filtered.length, summary } };
  });

  addRoute(router, 'GET', '/api/${spec.resource}/:id', async (_req, params) => {
    const item = store.db.data.items.find(it => it.id === params.id);
    if (!item) return { status: 404, headers: { 'content-type': 'application/json' }, body: { error: 'not_found' } };
    return { status: 200, headers: { 'content-type': 'application/json' }, body: { item } };
  });

  addRoute(router, 'PATCH', '/api/${spec.resource}/:id', async (req, params) => {
    const denied = requireAuth(req, 'editor');
    if (denied) return denied;
    const idx = store.db.data.items.findIndex(it => it.id === params.id);
    if (idx < 0) return { status: 404, headers: { 'content-type': 'application/json' }, body: { error: 'not_found' } };
    const valid = validatePatchPayload(req.body);
    if (!valid.ok) {
      return { status: 422, headers: { 'content-type': 'application/json' }, body: { error: 'validation_error', detail: valid.error } };
    }
    const before = { ...store.db.data.items[idx] };
    const updated: DomainItem = { ...before, ...(valid.data as Record<string, unknown>), id: before.id, updatedAt: Date.now() };
    store.db.data.items[idx] = updated;
    store.recordAudit('patch', before.id, before, updated);
    store.flush();
    return { status: 200, headers: { 'content-type': 'application/json' }, body: { item: updated } };
  });

  addRoute(router, 'DELETE', '/api/${spec.resource}/:id', async (req, params) => {
    const denied = requireAuth(req, '${spec.deleteRole ?? 'editor'}');
    if (denied) return denied;
    const idx = store.db.data.items.findIndex(it => it.id === params.id);
    if (idx < 0) return { status: 404, headers: { 'content-type': 'application/json' }, body: { error: 'not_found' } };
    const [removed] = store.db.data.items.splice(idx, 1);
    store.recordAudit('delete', removed.id);
    store.flush();
    return { status: 200, headers: { 'content-type': 'application/json' }, body: { deletedId: removed.id } };
  });

  return async function handleRequest(req: HttpReq): Promise<HttpRes> {
    const parsedUrl = new URL(req.url, 'http://localhost');
    const matched = findRoute(router, req.method.toUpperCase(), parsedUrl.pathname);
    if (!matched || !matched.data) {
      return { status: 404, headers: { 'content-type': 'application/json' }, body: { error: 'route_not_found', path: parsedUrl.pathname } };
    }
    return matched.data(req, (matched.params || {}) as Record<string, string>, parsedUrl.searchParams);
  };
}
`
    : `const crypto = require('crypto');
const { createRouter, addRoute, findRoute } = require('${routerImport}');
const { authenticateRequest, issueSessionCookie } = require('./middleware/auth.js');
const { validateCreatePayload, validatePatchPayload } = require('./validators.js');
const { enrichRecord, summarizeCollection } = require('./services/domainHelper.js');

function createAppRouter(store, config) {
  const router = createRouter();

  const requireAuth = (req, requiredRole = 'editor') => {
    if (!config.authStrict) return null;
    const auth = authenticateRequest(store, req.headers, requiredRole);
    if (!auth.ok) {
      return { status: auth.status, headers: { 'content-type': 'application/json' }, body: { error: auth.code } };
    }
    return null;
  };

  addRoute(router, 'POST', '/api/register', async (req) => {
    const body = req.body || {};
    const username = String(body.username || '').trim();
    const role = body.role === 'admin' || body.role === 'viewer' ? body.role : 'editor';
    if (!username) return { status: 422, headers: { 'content-type': 'application/json' }, body: { error: 'username required' } };
    if (store.db.data.users.some(u => u.username === username)) {
      return { status: 409, headers: { 'content-type': 'application/json' }, body: { error: 'user_exists' } };
    }
    const id = 'u_' + crypto.randomUUID().slice(0, 8);
    const user = { id, username, role, token: String(body.token || 'tok_' + username) };
    store.db.data.users.push(user);
    store.flush();
    return { status: 201, headers: { 'content-type': 'application/json' }, body: { user: { id, username, role } } };
  });

  addRoute(router, 'POST', '/api/login', async (req) => {
    const body = req.body || {};
    const username = String(body.username || '');
    const user = store.db.data.users.find(u => u.username === username);
    if (!user || (body.token && body.token !== user.token)) {
      console.warn('login failed for', username);
      return { status: 401, headers: { 'content-type': 'application/json' }, body: { error: 'invalid_credentials' } };
    }
    const cookie = issueSessionCookie(store, user);
    store.flush();
    return { status: 200, headers: { 'content-type': 'application/json', 'set-cookie': cookie }, body: { authenticated: true, role: user.role } };
  });

  addRoute(router, 'POST', '/api/${spec.resource}', async (req) => {
    const denied = requireAuth(req, 'editor');
    if (denied) return denied;
    const valid = validateCreatePayload(req.body);
    if (!valid.ok) {
      console.warn('validation failed:', valid.error);
      return { status: 422, headers: { 'content-type': 'application/json' }, body: { error: 'validation_error', detail: valid.error } };
    }
    const now = Date.now();
    const id = String(store.db.data.items.length + 1);
    const item = enrichRecord({ id, ...valid.data, status: valid.data.status || config.defaultStatus, createdAt: now, updatedAt: now }, config.extra);
    if (config.webhookUrl) {
      const resp = await fetch(config.webhookUrl, {
        method: 'POST',
        headers: { 'content-type': 'application/json' },
        body: JSON.stringify({ event: '${spec.resource}.created', id: item.id, status: item.status }),
      });
      if (!resp.ok) {
        console.error('webhook rejected creation:', resp.status);
        return { status: 500, headers: { 'content-type': 'application/json' }, body: { error: 'upstream_webhook_failed', upstreamStatus: resp.status } };
      }
    }
    store.db.data.items.push(item);
    store.recordAudit('create', item.id);
    store.flush();
    return { status: 201, headers: { 'content-type': 'application/json' }, body: { item } };
  });

  addRoute(router, 'GET', '/api/${spec.resource}', async (_req, _params, query) => {
    const statusFilter = query.get('status');
    const all = store.db.data.items;
    const filtered = statusFilter ? all.filter(it => it.status === statusFilter) : all;
    return { status: 200, headers: { 'content-type': 'application/json' }, body: { items: filtered, count: filtered.length, summary: summarizeCollection(filtered) } };
  });

  addRoute(router, 'GET', '/api/${spec.resource}/:id', async (_req, params) => {
    const item = store.db.data.items.find(it => it.id === params.id);
    if (!item) return { status: 404, headers: { 'content-type': 'application/json' }, body: { error: 'not_found' } };
    return { status: 200, headers: { 'content-type': 'application/json' }, body: { item } };
  });

  addRoute(router, 'PATCH', '/api/${spec.resource}/:id', async (req, params) => {
    const denied = requireAuth(req, 'editor');
    if (denied) return denied;
    const idx = store.db.data.items.findIndex(it => it.id === params.id);
    if (idx < 0) return { status: 404, headers: { 'content-type': 'application/json' }, body: { error: 'not_found' } };
    const valid = validatePatchPayload(req.body);
    if (!valid.ok) return { status: 422, headers: { 'content-type': 'application/json' }, body: { error: 'validation_error', detail: valid.error } };
    const before = { ...store.db.data.items[idx] };
    const updated = { ...before, ...valid.data, id: before.id, updatedAt: Date.now() };
    store.db.data.items[idx] = updated;
    store.recordAudit('patch', before.id, before, updated);
    store.flush();
    return { status: 200, headers: { 'content-type': 'application/json' }, body: { item: updated } };
  });

  addRoute(router, 'DELETE', '/api/${spec.resource}/:id', async (req, params) => {
    const denied = requireAuth(req, '${spec.deleteRole ?? 'editor'}');
    if (denied) return denied;
    const idx = store.db.data.items.findIndex(it => it.id === params.id);
    if (idx < 0) return { status: 404, headers: { 'content-type': 'application/json' }, body: { error: 'not_found' } };
    const [removed] = store.db.data.items.splice(idx, 1);
    store.recordAudit('delete', removed.id);
    store.flush();
    return { status: 200, headers: { 'content-type': 'application/json' }, body: { deletedId: removed.id } };
  });

  return async function handleRequest(req) {
    const parsedUrl = new URL(req.url, 'http://localhost');
    const matched = findRoute(router, req.method.toUpperCase(), parsedUrl.pathname);
    if (!matched || !matched.data) {
      return { status: 404, headers: { 'content-type': 'application/json' }, body: { error: 'route_not_found', path: parsedUrl.pathname } };
    }
    return matched.data(req, matched.params || {}, parsedUrl.searchParams);
  };
}

module.exports = { createAppRouter };
`;

  if (!isFullstack) {
    files[`server/app.${ext}`] = isTs
      ? `import * as fs from 'node:fs';
import { loadAppConfig } from './config.ts';
import { PersistedStore } from './db.ts';
import { createAppRouter } from './router.ts';
import type { HttpReq } from './types.ts';

export async function run(requestsPath: string, dbPath: string) {
  const payload = JSON.parse(fs.readFileSync(requestsPath, 'utf8')) as {
    webhookUrl?: string;
    requests: HttpReq[];
  };
  const config = loadAppConfig(payload.webhookUrl || '');
  const store = new PersistedStore(dbPath);
  const handle = createAppRouter(store, config);

  let activeCookie = '';
  const results: Array<{ method: string; url: string; status: number; body: Record<string, unknown> }> = [];
  for (const step of payload.requests) {
    const headers = { ...(step.headers || {}) };
    if (activeCookie && step.useSessionCookie !== false && !headers.cookie) {
      headers.cookie = activeCookie;
    }
    const res = await handle({ method: step.method, url: step.url, headers, body: step.body });
    if (res.headers['set-cookie']) {
      activeCookie = res.headers['set-cookie'].split(';')[0];
    }
    results.push({ method: step.method, url: step.url, status: res.status, body: res.body });
  }
  console.info('devserver batch complete:', results.length);
  return {
    statuses: results.map(r => r.status),
    lastBody: results.at(-1)?.body ?? null,
    persistedItems: store.db.data.items.length,
    auditCount: store.db.data.audit.length,
    cookieIssued: Boolean(activeCookie),
  };
}
`
      : `const fs = require('fs');
const { loadAppConfig } = require('./config.js');
const { PersistedStore } = require('./db.js');
const { createAppRouter } = require('./router.js');

async function run(requestsPath, dbPath) {
  const payload = JSON.parse(fs.readFileSync(requestsPath, 'utf8'));
  const config = loadAppConfig(payload.webhookUrl || '');
  const store = new PersistedStore(dbPath);
  const handle = createAppRouter(store, config);

  let activeCookie = '';
  const results = [];
  for (const step of payload.requests) {
    const headers = { ...(step.headers || {}) };
    if (activeCookie && step.useSessionCookie !== false && !headers.cookie) {
      headers.cookie = activeCookie;
    }
    const res = await handle({ method: step.method, url: step.url, headers, body: step.body });
    if (res.headers['set-cookie']) {
      activeCookie = res.headers['set-cookie'].split(';')[0];
    }
    results.push({ method: step.method, url: step.url, status: res.status, body: res.body });
  }
  console.info('devserver batch complete:', results.length);
  return {
    statuses: results.map(r => r.status),
    lastBody: results.length ? results[results.length - 1].body : null,
    persistedItems: store.db.data.items.length,
    auditCount: store.db.data.audit.length,
    cookieIssued: Boolean(activeCookie),
  };
}

module.exports = { run };
`;
  }

  return files;
}

// ---------------------------------------------------------------------------
// Domain Helper Builders (Real OSS usage in every app!)
// ---------------------------------------------------------------------------
const HELPERS = {
  dayjs: (isTs) => isTs
    ? `import dayjs from '../../oss/dayjs/index.js';
export function enrichRecord(item: Record<string, unknown>, extra: Record<string, unknown>) {
  const due = dayjs(Number(item.createdAt || Date.now())).add(2, 'day').format('YYYY-MM-DD');
  return { ...item, dueDate: due, envHint: extra.ENV_TAG || 'std' };
}
export function summarizeCollection(items: Array<Record<string, unknown>>) {
  return { count: items.length, dueDates: items.map(i => i.dueDate) };
}
`
    : `const _dayjs = require('../../oss/dayjs/index.js');
const dayjs = _dayjs.default || _dayjs;
function enrichRecord(item, extra) {
  const due = dayjs(Number(item.createdAt || Date.now())).add(2, 'day').format('YYYY-MM-DD');
  return { ...item, dueDate: due, envHint: (extra && extra.ENV_TAG) || 'std' };
}
function summarizeCollection(items) {
  return { count: items.length, dueDates: items.map(i => i.dueDate) };
}
module.exports = { enrichRecord, summarizeCollection };
`,
  marked: (isTs) => isTs
    ? `import { marked } from '../../oss/marked/marked.ts';
export function enrichRecord(item: Record<string, unknown>, extra: Record<string, unknown>) {
  const md = String(item.markdown || item.title || '');
  const html = marked.parse(md, { async: false }) as string;
  return { ...item, renderedHtml: html.trim(), channel: extra.CHANNEL || 'web' };
}
export function summarizeCollection(items: Array<Record<string, unknown>>) {
  return { count: items.length, withHtml: items.filter(i => Boolean(i.renderedHtml)).length };
}
`
    : `const { marked } = require('../../oss/marked/marked.ts');
function enrichRecord(item, extra) {
  const md = String(item.markdown || item.title || '');
  const html = marked.parse(md, { async: false });
  return { ...item, renderedHtml: html.trim(), channel: (extra && extra.CHANNEL) || 'web' };
}
function summarizeCollection(items) {
  return { count: items.length, withHtml: items.filter(i => Boolean(i.renderedHtml)).length };
}
module.exports = { enrichRecord, summarizeCollection };
`,
  d3Array: (isTs) => isTs
    ? `import { sum, mean } from '../../oss/d3-array/index.js';
export function enrichRecord(item: Record<string, unknown>, _extra: Record<string, unknown>) {
  return { ...item, totalValue: Number(item.qty || 0) * Number(item.unitPrice || 0) };
}
export function summarizeCollection(items: Array<Record<string, unknown>>) {
  const vals = items.map(i => Number(i.totalValue || 0));
  return { count: items.length, totalValuation: sum(vals), avgValuation: vals.length ? Math.round(mean(vals) || 0) : 0 };
}
`
    : `const { sum, mean } = require('../../oss/d3-array/index.js');
function enrichRecord(item) {
  return { ...item, totalValue: Number(item.qty || 0) * Number(item.unitPrice || 0) };
}
function summarizeCollection(items) {
  const vals = items.map(i => Number(i.totalValue || 0));
  return { count: items.length, totalValuation: sum(vals), avgValuation: vals.length ? Math.round(mean(vals) || 0) : 0 };
}
module.exports = { enrichRecord, summarizeCollection };
`,
  devalue: (isTs) => isTs
    ? `import { stringify } from '../../oss/devalue/index.js';
export function enrichRecord(item: Record<string, unknown>, extra: Record<string, unknown>) {
  const snapshot = stringify({ id: item.id, status: item.status, title: item.title });
  return { ...item, devalueLen: snapshot.length, templateMode: extra.MODE || 'invoice' };
}
export function summarizeCollection(items: Array<Record<string, unknown>>) {
  return { count: items.length, totalBytes: items.reduce((a, b) => a + Number(b.devalueLen || 0), 0) };
}
`
    : `const { stringify } = require('../../oss/devalue/index.js');
function enrichRecord(item, extra) {
  const snapshot = stringify({ id: item.id, status: item.status, title: item.title });
  return { ...item, devalueLen: snapshot.length, templateMode: (extra && extra.MODE) || 'invoice' };
}
function summarizeCollection(items) {
  return { count: items.length, totalBytes: items.reduce((a, b) => a + Number(b.devalueLen || 0), 0) };
}
module.exports = { enrichRecord, summarizeCollection };
`,
  nodeIgnore: (isTs) => isTs
    ? `import ignore from '../../oss/node-ignore/index.js';
export function enrichRecord(item: Record<string, unknown>, _extra: Record<string, unknown>) {
  const ig = ignore().add(['*.map', 'coverage/']);
  const files = Array.isArray(item.files) ? (item.files as string[]) : [];
  return { ...item, releaseFiles: ig.filter(files) };
}
export function summarizeCollection(items: Array<Record<string, unknown>>) {
  return { count: items.length, tags: items.map(i => i.title) };
}
`
    : `const ignore = require('../../oss/node-ignore/index.js');
function enrichRecord(item) {
  const ig = ignore().add(['*.map', 'coverage/']);
  const files = Array.isArray(item.files) ? item.files : [];
  return { ...item, releaseFiles: ig.filter(files) };
}
function summarizeCollection(items) {
  return { count: items.length, tags: items.map(i => i.title) };
}
module.exports = { enrichRecord, summarizeCollection };
`,
  dotProp: (isTs) => isTs
    ? `import { getProperty, setProperty } from '../../oss/dot-prop/index.js';
export function enrichRecord(item: Record<string, unknown>, extra: Record<string, unknown>) {
  const copy = { ...item };
  const region = getProperty(extra, 'routing.region') || 'us-east';
  setProperty(copy, 'meta.region', region);
  return copy;
}
export function summarizeCollection(items: Array<Record<string, unknown>>) {
  return { count: items.length, regions: items.map(i => getProperty(i, 'meta.region')) };
}
`
    : `const { getProperty, setProperty } = require('../../oss/dot-prop/index.js');
function enrichRecord(item, extra) {
  const copy = { ...item };
  const region = getProperty(extra || {}, 'routing.region') || 'us-east';
  setProperty(copy, 'meta.region', region);
  return copy;
}
function summarizeCollection(items) {
  return { count: items.length, regions: items.map(i => getProperty(i, 'meta.region')) };
}
module.exports = { enrichRecord, summarizeCollection };
`,
  standard: (isTs) => isTs
    ? `export function enrichRecord(item: Record<string, unknown>, extra: Record<string, unknown>) {
  return { ...item, envHint: extra.ENV_TAG || 'prod', normalized: true };
}
export function summarizeCollection(items: Array<Record<string, unknown>>) {
  return { count: items.length, statuses: items.map(i => i.status) };
}
`
    : `function enrichRecord(item, extra) {
  return { ...item, envHint: (extra && extra.ENV_TAG) || 'prod', normalized: true };
}
function summarizeCollection(items) {
  return { count: items.length, statuses: items.map(i => i.status) };
}
module.exports = { enrichRecord, summarizeCollection };
`,
};

// ---------------------------------------------------------------------------
// 16 Part A Dev-Server App Specs
// ---------------------------------------------------------------------------
function getPartASpecs(port) {
  const hookUrl = `http://127.0.0.1:${port}/webhook`;
  return [
    {
      slug: 'ticketing-helpdesk',
      isTs: true,
      routerLib: 'rou3',
      validatorLib: 'schema-typed',
      extraOssLibs: [],
      resource: 'tickets',
      defaultStatus: 'open',
      schema: {fields: {title: {type: 'string', min: 3}, priority: {type: 'enum', values: ['low', 'medium', 'high']}, status: {type: 'string', optional: true}}},
      domainHelperCode: HELPERS.standard,
      variants: [
        {suffix: 'happy_crud', webhookStatus: 200, role: 'editor', createBody: {title: 'Checkout 502 error', priority: 'high'}, patchBody: {status: 'resolved'}, deleteStep: true},
        {suffix: 'auth_401_missing_cookie', webhookStatus: 200, role: 'editor', createBody: {title: 'SSO redirect loop', priority: 'medium'}, patchBody: {status: 'resolved'}, omitCookieOnCreate: true},
        {suffix: 'validation_422_bad_priority', webhookStatus: 200, role: 'editor', createBody: {title: 'Bad prio', priority: 'urgent'}, patchBody: {status: 'resolved'}},
        {suffix: 'webhook_500_rollback', webhookStatus: 500, role: 'editor', createBody: {title: 'Pager down', priority: 'high'}, patchBody: {status: 'resolved'}},
      ],
      hookUrl,
    },
    {
      slug: 'saas-billing-subscriptions',
      isTs: true,
      routerLib: 'path-to-regexp',
      validatorLib: 'valita',
      extraOssLibs: ['neverthrow', 'dayjs'],
      resource: 'subscriptions',
      defaultStatus: 'active',
      schema: {fields: {plan: {type: 'enum', values: ['starter', 'pro', 'enterprise']}, seats: {type: 'number', min: 1, max: 500}, status: {type: 'string', optional: true}}},
      domainHelperCode: HELPERS.dayjs,
      variants: [
        {suffix: 'happy_lifecycle', webhookStatus: 200, role: 'admin', createBody: {plan: 'pro', seats: 12}, patchBody: {status: 'canceled', seats: 10}, deleteStep: true},
        {suffix: 'role_403_viewer_blocked', webhookStatus: 200, role: 'viewer', createBody: {plan: 'pro', seats: 5}, patchBody: {status: 'canceled'}},
        {suffix: 'validation_422_negative_seats', webhookStatus: 200, role: 'admin', createBody: {plan: 'pro', seats: 0}, patchBody: {status: 'canceled'}},
        {suffix: 'payment_gateway_500', webhookStatus: 500, role: 'admin', createBody: {plan: 'enterprise', seats: 40}, patchBody: {status: 'canceled'}},
      ],
      hookUrl,
    },
    {
      slug: 'feature-flags-rollout',
      isTs: true,
      routerLib: 'path-to-regexp',
      validatorLib: 'schema-typed',
      extraOssLibs: ['jsondiffpatch', 'dot-prop'],
      resource: 'flags',
      defaultStatus: 'enabled',
      schema: {fields: {key: {type: 'string', min: 2}, rolloutPct: {type: 'number', min: 0, max: 100}, status: {type: 'string', optional: true}}},
      domainHelperCode: HELPERS.dotProp,
      variants: [
        {suffix: 'happy_rollout_diff', webhookStatus: 200, role: 'editor', createBody: {key: 'new_checkout_v2', rolloutPct: 25}, patchBody: {rolloutPct: 100, status: 'ga'}, deleteStep: true},
        {suffix: 'auth_401_bad_token', webhookStatus: 200, role: 'editor', createBody: {key: 'dark_mode', rolloutPct: 10}, patchBody: {rolloutPct: 50}, badLoginToken: true},
        {suffix: 'validation_422_invalid_pct', webhookStatus: 200, role: 'editor', createBody: {key: 'beta_search', rolloutPct: 150}, patchBody: {rolloutPct: 50}},
        {suffix: 'audit_webhook_500', webhookStatus: 500, role: 'editor', createBody: {key: 'fast_cache', rolloutPct: 15}, patchBody: {rolloutPct: 80}},
      ],
      hookUrl,
    },
    {
      slug: 'ecommerce-cart-checkout',
      isTs: true,
      routerLib: 'radix3',
      validatorLib: 'schema-typed',
      extraOssLibs: [],
      resource: 'orders',
      defaultStatus: 'pending',
      schema: {fields: {sku: {type: 'string', min: 2}, qty: {type: 'number', min: 1}, unitPrice: {type: 'number', min: 1}, status: {type: 'string', optional: true}}},
      domainHelperCode: HELPERS.standard,
      variants: [
        {suffix: 'happy_checkout', webhookStatus: 200, role: 'editor', createBody: {sku: 'SKU-401', qty: 3, unitPrice: 45}, patchBody: {status: 'shipped'}, deleteStep: true},
        {suffix: 'auth_401_anonymous', webhookStatus: 200, role: 'editor', createBody: {sku: 'SKU-402', qty: 1, unitPrice: 99}, patchBody: {status: 'shipped'}, omitCookieOnCreate: true},
        {suffix: 'validation_422_qty_zero', webhookStatus: 200, role: 'editor', createBody: {sku: 'SKU-403', qty: 0, unitPrice: 25}, patchBody: {status: 'shipped'}},
        {suffix: 'payment_500_cart_preserved', webhookStatus: 500, role: 'editor', createBody: {sku: 'SKU-404', qty: 2, unitPrice: 120}, patchBody: {status: 'shipped'}},
      ],
      hookUrl,
    },
    {
      slug: 'cms-content-publishing',
      isTs: true,
      routerLib: 'path-to-regexp',
      validatorLib: 'schema-typed',
      extraOssLibs: ['devalue'],
      deleteRole: 'admin',
      resource: 'articles',
      defaultStatus: 'draft',
      schema: {fields: {title: {type: 'string', min: 4}, bodyText: {type: 'string', min: 8}, status: {type: 'string', optional: true}}},
      domainHelperCode: HELPERS.devalue,
      variants: [
        {suffix: 'happy_publish', webhookStatus: 200, role: 'admin', createBody: {title: 'Release v2.4 Notes', bodyText: 'Faster router pipeline.'}, patchBody: {status: 'published'}, deleteStep: true},
        {suffix: 'auth_403_editor_cannot_delete', webhookStatus: 200, role: 'editor', createBody: {title: 'Draft Guide', bodyText: 'Welcome docs guide.'}, patchBody: {status: 'published'}, deleteStep: true},
        {suffix: 'validation_422_short_body', webhookStatus: 200, role: 'admin', createBody: {title: 'Tiny', bodyText: 'hi'}, patchBody: {status: 'published'}},
        {suffix: 'cdn_purge_500', webhookStatus: 500, role: 'admin', createBody: {title: 'CDN Purge Post', bodyText: 'Testing CDN purge hook.'}, patchBody: {status: 'published'}},
      ],
      hookUrl,
    },
    {
      slug: 'ci-pipeline-webhooks',
      isTs: true,
      routerLib: 'path-to-regexp',
      validatorLib: 'schema-typed',
      extraOssLibs: ['smol-toml', 'dayjs'],
      configParser: 'toml',
      configFile: '/workspace/pipeline.toml',
      resource: 'pipelines',
      defaultStatus: 'queued',
      schema: {fields: {repo: {type: 'string', min: 3}, stage: {type: 'enum', values: ['build', 'test', 'deploy']}, status: {type: 'string', optional: true}}},
      domainHelperCode: HELPERS.dayjs,
      worldFiles: {'pipeline.toml': 'ENV_TAG = "ci-runner"\n[runner]\ntimeout = 120\n'},
      variants: [
        {suffix: 'happy_ci_run', webhookStatus: 200, role: 'editor', createBody: {repo: 'acme/web', stage: 'deploy'}, patchBody: {status: 'passed'}, deleteStep: true},
        {suffix: 'auth_401_expired_cookie', webhookStatus: 200, role: 'editor', createBody: {repo: 'acme/web', stage: 'build'}, patchBody: {status: 'passed'}, omitCookieOnCreate: true},
        {suffix: 'validation_422_bad_stage', webhookStatus: 200, role: 'editor', createBody: {repo: 'acme/web', stage: 'unknown'}, patchBody: {status: 'passed'}},
        {suffix: 'runner_500_marked_failed', webhookStatus: 500, role: 'editor', createBody: {repo: 'acme/api', stage: 'test'}, patchBody: {status: 'passed'}},
      ],
      hookUrl,
    },
    {
      slug: 'inventory-warehouse-ledger',
      isTs: false,
      routerLib: 'path-to-regexp',
      validatorLib: 'jsonschema',
      extraOssLibs: ['d3-array'],
      resource: 'skus',
      defaultStatus: 'stocked',
      schema: {fields: {code: {type: 'string', min: 3}, qty: {type: 'number', min: 0}, unitPrice: {type: 'number', min: 1}, status: {type: 'string', optional: true}}},
      domainHelperCode: HELPERS.d3Array,
      variants: [
        {suffix: 'happy_ledger', webhookStatus: 200, role: 'editor', createBody: {code: 'WH-EU-10', qty: 20, unitPrice: 15}, patchBody: {qty: 18, status: 'allocated'}, deleteStep: true},
        {suffix: 'auth_401_no_session', webhookStatus: 200, role: 'editor', createBody: {code: 'WH-US-11', qty: 10, unitPrice: 20}, patchBody: {qty: 9}, omitCookieOnCreate: true},
        {suffix: 'validation_422_negative_stock', webhookStatus: 200, role: 'editor', createBody: {code: 'WH-EU-12', qty: -5, unitPrice: 15}, patchBody: {qty: 1}},
        {suffix: 'erp_sync_500', webhookStatus: 500, role: 'editor', createBody: {code: 'WH-AP-13', qty: 8, unitPrice: 30}, patchBody: {qty: 7}},
      ],
      hookUrl,
    },
    {
      slug: 'rbac-iam-directory',
      isTs: true,
      routerLib: 'path-to-regexp',
      validatorLib: 'schema-typed',
      extraOssLibs: ['neverthrow', 'dot-prop'],
      deleteRole: 'admin',
      resource: 'grants',
      defaultStatus: 'active',
      schema: {fields: {title: {type: 'string', min: 3}, scope: {type: 'enum', values: ['read', 'write', 'admin']}, status: {type: 'string', optional: true}}},
      domainHelperCode: HELPERS.dotProp,
      variants: [
        {suffix: 'happy_iam_grant', webhookStatus: 200, role: 'admin', createBody: {title: 'deploy-prod-grant', scope: 'write'}, patchBody: {status: 'revoked'}, deleteStep: true},
        {suffix: 'auth_403_non_admin', webhookStatus: 200, role: 'editor', createBody: {title: 'db-grant', scope: 'read'}, patchBody: {status: 'revoked'}, deleteStep: true},
        {suffix: 'validation_422_unknown_scope', webhookStatus: 200, role: 'admin', createBody: {title: 'bad-grant', scope: 'root'}, patchBody: {status: 'revoked'}},
        {suffix: 'idp_sync_500', webhookStatus: 500, role: 'admin', createBody: {title: 'sso-grant', scope: 'admin'}, patchBody: {status: 'revoked'}},
      ],
      hookUrl,
    },
    {
      slug: 'incident-oncall-pager',
      isTs: true,
      routerLib: 'path-to-regexp',
      validatorLib: 'valita',
      extraOssLibs: ['dayjs', 'neverthrow'],
      resource: 'incidents',
      defaultStatus: 'triggered',
      schema: {fields: {title: {type: 'string', min: 4}, severity: {type: 'enum', values: ['sev1', 'sev2', 'sev3']}, status: {type: 'string', optional: true}}},
      domainHelperCode: HELPERS.dayjs,
      variants: [
        {suffix: 'happy_ack_resolve', webhookStatus: 200, role: 'editor', createBody: {title: 'Redis latency spike', severity: 'sev1'}, patchBody: {status: 'resolved'}, deleteStep: true},
        {suffix: 'auth_401_invalid_cookie', webhookStatus: 200, role: 'editor', createBody: {title: 'DB failover', severity: 'sev2'}, patchBody: {status: 'acked'}, omitCookieOnCreate: true},
        {suffix: 'pager_500_escalates_retry', webhookStatus: 500, role: 'editor', createBody: {title: 'Gateway 503', severity: 'sev1'}, patchBody: {status: 'acked'}},
      ],
      hookUrl,
    },
    {
      slug: 'toml-policy-gateway',
      isTs: true,
      routerLib: 'path-to-regexp',
      validatorLib: 'schema-typed',
      extraOssLibs: ['smol-toml', 'dot-prop'],
      configParser: 'toml',
      configFile: '/workspace/policy.toml',
      resource: 'policies',
      defaultStatus: 'enforced',
      schema: {fields: {namespace: {type: 'string', min: 2}, cidr: {type: 'string', min: 7}, status: {type: 'string', optional: true}}},
      domainHelperCode: HELPERS.dotProp,
      worldFiles: {'policy.toml': 'mode = "enforce"\n[routing]\nregion = "eu-central"\n'},
      variants: [
        {suffix: 'happy_policy_eval', webhookStatus: 200, role: 'admin', createBody: {namespace: 'payments', cidr: '10.0.0.0/8'}, patchBody: {status: 'audit'}, deleteStep: true},
        {suffix: 'auth_403_readonly', webhookStatus: 200, role: 'viewer', createBody: {namespace: 'billing', cidr: '10.1.0.0/16'}, patchBody: {status: 'audit'}},
        {suffix: 'validation_422_bad_cidr', webhookStatus: 200, role: 'admin', createBody: {namespace: 'billing', cidr: 'bad'}, patchBody: {status: 'audit'}},
      ],
      hookUrl,
    },
    {
      slug: 'dotenv-secrets-vault',
      isTs: false,
      routerLib: 'path-to-regexp',
      validatorLib: 'jsonschema',
      extraOssLibs: ['dotenv', 'dot-prop'],
      configParser: 'dotenv',
      configFile: '/workspace/.env',
      resource: 'secrets',
      defaultStatus: 'active',
      schema: {fields: {title: {type: 'string', min: 3}, env: {type: 'enum', values: ['dev', 'staging', 'prod']}, status: {type: 'string', optional: true}}},
      domainHelperCode: HELPERS.dotProp,
      worldFiles: {'.env': 'MODE=kms-vault\nVAULT_TIER=fips\n'},
      variants: [
        {suffix: 'happy_vault_crud', webhookStatus: 200, role: 'admin', createBody: {title: 'STRIPE_KEY', env: 'prod'}, patchBody: {status: 'rotated'}, deleteStep: true},
        {suffix: 'auth_401_bad_hmac', webhookStatus: 200, role: 'admin', createBody: {title: 'JWT_SIGNING', env: 'prod'}, patchBody: {status: 'rotated'}, badLoginToken: true},
        {suffix: 'kms_500_aborts_rotation', webhookStatus: 500, role: 'admin', createBody: {title: 'DB_PASS', env: 'staging'}, patchBody: {status: 'rotated'}},
      ],
      hookUrl,
    },
    {
      slug: 'invoice-serialization-mailer',
      isTs: true,
      routerLib: 'path-to-regexp',
      validatorLib: 'schema-typed',
      extraOssLibs: ['devalue'],
      resource: 'invoices',
      defaultStatus: 'draft',
      schema: {fields: {title: {type: 'string', min: 3}, currency: {type: 'enum', values: ['USD', 'EUR', 'GBP']}, amountCents: {type: 'number', min: 100}, status: {type: 'string', optional: true}}},
      domainHelperCode: HELPERS.devalue,
      variants: [
        {suffix: 'happy_invoice_paid', webhookStatus: 200, role: 'editor', createBody: {title: 'INV-2026-01', currency: 'USD', amountCents: 4900}, patchBody: {status: 'paid'}, deleteStep: true},
        {suffix: 'validation_422_bad_currency', webhookStatus: 200, role: 'editor', createBody: {title: 'INV-2026-02', currency: 'XYZ', amountCents: 4900}, patchBody: {status: 'paid'}},
        {suffix: 'mailer_500_stays_draft', webhookStatus: 500, role: 'editor', createBody: {title: 'INV-2026-03', currency: 'EUR', amountCents: 9900}, patchBody: {status: 'paid'}},
      ],
      hookUrl,
    },
    {
      slug: 'schema-migration-registry',
      isTs: true,
      routerLib: 'path-to-regexp',
      validatorLib: 'schema-typed',
      extraOssLibs: ['jsondiffpatch', 'dayjs'],
      resource: 'schemas',
      defaultStatus: 'draft',
      schema: {fields: {name: {type: 'string', min: 3}, version: {type: 'number', min: 1}, description: {type: 'string', min: 5}, status: {type: 'string', optional: true}}},
      domainHelperCode: HELPERS.dayjs,
      variants: [
        {suffix: 'happy_schema_evolve', webhookStatus: 200, role: 'editor', createBody: {name: 'user_profile', version: 1, description: 'Initial user schema'}, patchBody: {version: 2, status: 'published'}, deleteStep: true},
        {suffix: 'validation_422_empty_fields', webhookStatus: 200, role: 'editor', createBody: {name: 'x', version: 0, description: 'ok'}, patchBody: {version: 2}},
        {suffix: 'registry_500_webhook', webhookStatus: 500, role: 'editor', createBody: {name: 'order_event', version: 1, description: 'Order event schema'}, patchBody: {version: 2}},
      ],
      hookUrl,
    },
    {
      slug: 'ini-tenant-provisioning',
      isTs: false,
      routerLib: 'path-to-regexp',
      validatorLib: 'jsonschema',
      extraOssLibs: ['ini', 'dayjs'],
      configParser: 'ini',
      configFile: '/workspace/tenants.ini',
      resource: 'tenants',
      defaultStatus: 'active',
      schema: {fields: {slug: {type: 'string', min: 3}, quota: {type: 'number', min: 10}, status: {type: 'string', optional: true}}},
      domainHelperCode: HELPERS.dayjs,
      worldFiles: {'tenants.ini': 'ENV_TAG=multi-tenant\n[defaults]\nquota=100\n'},
      variants: [
        {suffix: 'happy_provision', webhookStatus: 200, role: 'admin', createBody: {slug: 'acme-corp', quota: 250}, patchBody: {quota: 500, status: 'upgraded'}, deleteStep: true},
        {suffix: 'auth_401_missing_sid', webhookStatus: 200, role: 'admin', createBody: {slug: 'beta-llc', quota: 100}, patchBody: {quota: 200}, omitCookieOnCreate: true},
        {suffix: 'validation_422_bad_quota', webhookStatus: 200, role: 'admin', createBody: {slug: 'tiny-co', quota: 2}, patchBody: {quota: 50}},
      ],
      hookUrl,
    },
    {
      slug: 'webhook-relay-dlq',
      isTs: true,
      routerLib: 'path-to-regexp',
      validatorLib: 'valita',
      extraOssLibs: ['neverthrow', 'dot-prop'],
      resource: 'endpoints',
      defaultStatus: 'active',
      schema: {fields: {target: {type: 'string', min: 8}, topic: {type: 'enum', values: ['orders', 'invoices', 'alerts']}, status: {type: 'string', optional: true}}},
      domainHelperCode: HELPERS.dotProp,
      variants: [
        {suffix: 'happy_delivered', webhookStatus: 200, role: 'editor', createBody: {target: 'https://hooks.example.test/orders', topic: 'orders'}, patchBody: {status: 'paused'}, deleteStep: true},
        {suffix: 'endpoint_500_moves_to_dlq', webhookStatus: 500, role: 'editor', createBody: {target: 'https://hooks.example.test/fail', topic: 'alerts'}, patchBody: {status: 'dlq'}},
        {suffix: 'validation_422_bad_url', webhookStatus: 200, role: 'editor', createBody: {target: 'http', topic: 'orders'}, patchBody: {status: 'paused'}},
      ],
      hookUrl,
    },
    {
      slug: 'git-release-changelog-api',
      isTs: false,
      routerLib: 'path-to-regexp',
      validatorLib: 'jsonschema',
      extraOssLibs: ['node-ignore', 'dayjs'],
      deleteRole: 'admin',
      resource: 'releases',
      defaultStatus: 'candidate',
      schema: {fields: {title: {type: 'string', min: 3}, channel: {type: 'enum', values: ['canary', 'stable']}, files: {type: 'array'}, status: {type: 'string', optional: true}}},
      domainHelperCode: HELPERS.nodeIgnore,
      variants: [
        {suffix: 'happy_release', webhookStatus: 200, role: 'admin', createBody: {title: 'v3.1.0', channel: 'stable', files: ['dist/app.js', 'dist/app.js.map', 'README.md']}, patchBody: {status: 'released'}, deleteStep: true},
        {suffix: 'auth_403_maintainer_only', webhookStatus: 200, role: 'editor', createBody: {title: 'v3.2.0', channel: 'canary', files: ['index.js']}, patchBody: {status: 'released'}, deleteStep: true},
        {suffix: 'validation_422_bad_channel', webhookStatus: 200, role: 'admin', createBody: {title: 'v3.3.0', channel: 'nightly', files: ['index.js']}, patchBody: {status: 'released'}},
      ],
      hookUrl,
    },
  ];
}

function buildPartAScenarios(ossCacheDir, statefulCacheDir, port) {
  const scenarios = [];
  for (const spec of getPartASpecs(port)) {
    const baseFiles = buildServerCoreFiles(spec, ossCacheDir, statefulCacheDir, {isFullstack: false});
    const files = padRepoToScale(baseFiles, spec.slug, {isTs: spec.isTs, isFullstack: false});
    const ext = spec.isTs ? 'ts' : 'js';
    const entryFile = `server/app.${ext}`;

    const variants = spec.variants.map(v => {
      const requests = [
        {method: 'POST', url: '/api/register', body: {username: 'alice', role: v.role, token: 'secret-alice'}},
        {method: 'POST', url: '/api/login', body: {username: 'alice', token: v.badLoginToken ? 'wrong-token' : 'secret-alice'}},
        {method: 'POST', url: `/api/${spec.resource}`, body: v.createBody, ...(v.omitCookieOnCreate ? {useSessionCookie: false} : {})},
        {method: 'GET', url: `/api/${spec.resource}?status=${encodeURIComponent(spec.defaultStatus)}`},
        {method: 'PATCH', url: `/api/${spec.resource}/1`, body: v.patchBody, ...(v.omitCookieOnCreate ? {useSessionCookie: false} : {})},
      ];
      if (v.deleteStep) {
        requests.push({method: 'DELETE', url: `/api/${spec.resource}/1`});
      }
      return {
        suffix: v.suffix,
        worldFiles: {
          ...(spec.worldFiles || {}),
          'requests.json': JSON.stringify({webhookUrl: spec.hookUrl, requests}, null, 2),
        },
        worldEnv: {AUTH_STRICT: '1', SESSION_SECRET: 'wave5-prod-secret'},
        httpHandler: () => ({
          status: v.webhookStatus,
          headers: {'content-type': 'application/json'},
          body: JSON.stringify({accepted: v.webhookStatus < 400, code: v.webhookStatus}),
        }),
      };
    });

    scenarios.push({
      part: 'devserver',
      repoSlug: spec.slug,
      family: `wave5-devserver/${spec.slug}`,
      language: spec.isTs ? 'ts' : 'js',
      environment: null,
      files,
      entryFile,
      entry: 'run',
      args: ['/workspace/requests.json', '/workspace/db.json'],
      variants,
      ossLibs: [spec.routerLib, 'cookie-es', spec.validatorLib, 'lowdb', ...spec.extraOssLibs],
      features: ['devserver-http', 'multi-request', 'multi-file', 'code-load', 'causal-pair', ...(spec.isTs ? ['typescript'] : [])],
    });
  }
  return scenarios;
}

// ---------------------------------------------------------------------------
// 12 Part B Fullstack Frontend (Browser/DOM) <-> Backend <-> Persistence Specs
// ---------------------------------------------------------------------------
function getPartBSpecs() {
  return [
    {slug: 'fullstack-kanban-board', isTs: true, routerLib: 'path-to-regexp', validatorLib: 'superstruct', stateLib: 'nanostores', usePreact: true, extraOssLibs: [], resource: 'cards', defaultStatus: 'todo', domainHelperCode: HELPERS.standard, validItem: {title: 'Ship Wave 5', priority: 'high'}, invalidItem: {title: 'x', priority: 'high'}},
    {slug: 'fullstack-support-triage', isTs: true, routerLib: 'path-to-regexp', validatorLib: 'valita', stateLib: 'tanstack-store', usePreact: false, extraOssLibs: ['dayjs'], resource: 'tickets', defaultStatus: 'open', domainHelperCode: HELPERS.dayjs, validItem: {title: 'Reset MFA token', priority: 'high'}, invalidItem: {title: '', priority: 'low'}},
    {slug: 'fullstack-cart-storefront', isTs: true, routerLib: 'path-to-regexp', validatorLib: 'schema-typed', stateLib: 'signals', usePreact: false, extraOssLibs: ['d3-array'], resource: 'cart', defaultStatus: 'active', domainHelperCode: HELPERS.d3Array, validItem: {title: 'Mechanical Keyboard', qty: 2, unitPrice: 129}, invalidItem: {title: 'K', qty: 0, unitPrice: 129}},
    {slug: 'fullstack-feature-flag-console', isTs: true, routerLib: 'path-to-regexp', validatorLib: 'schema-typed', stateLib: 'nanostores', usePreact: false, extraOssLibs: ['jsondiffpatch'], resource: 'flags', defaultStatus: 'enabled', domainHelperCode: HELPERS.standard, validItem: {title: 'enable_edge_cache', priority: 'medium'}, invalidItem: {title: 'a', priority: 'medium'}},
    {slug: 'fullstack-notes-workspace', isTs: true, routerLib: 'path-to-regexp', validatorLib: 'superstruct', stateLib: 'nanostores', usePreact: true, extraOssLibs: [], resource: 'notes', defaultStatus: 'saved', domainHelperCode: HELPERS.standard, validItem: {title: 'Architecture Spec', priority: 'high'}, invalidItem: {title: 'No', priority: 'low'}},
    {slug: 'fullstack-expense-approvals', isTs: true, routerLib: 'path-to-regexp', validatorLib: 'superstruct', stateLib: 'tanstack-store', usePreact: false, extraOssLibs: ['neverthrow'], resource: 'expenses', defaultStatus: 'pending', domainHelperCode: HELPERS.standard, validItem: {title: 'Cloud GPU Credit', priority: 'high'}, invalidItem: {title: 'x', priority: 'low'}},
    {slug: 'fullstack-user-admin-portal', isTs: false, routerLib: 'path-to-regexp', validatorLib: 'jsonschema', stateLib: 'nanostores', usePreact: false, extraOssLibs: ['dayjs'], resource: 'members', defaultStatus: 'active', domainHelperCode: HELPERS.dayjs, validItem: {title: 'dana@acme.test', priority: 'high'}, invalidItem: {title: 'x', priority: 'low'}},
    {slug: 'fullstack-deployment-dashboard', isTs: true, routerLib: 'path-to-regexp', validatorLib: 'superstruct', stateLib: 'nanostores', usePreact: true, extraOssLibs: [], resource: 'deploys', defaultStatus: 'canary', domainHelperCode: HELPERS.standard, validItem: {title: 'api-gateway-v42', priority: 'high'}, invalidItem: {title: 'v', priority: 'low'}},
    {slug: 'fullstack-config-ini-studio', isTs: true, routerLib: 'path-to-regexp', validatorLib: 'schema-typed', stateLib: 'nanostores', usePreact: false, extraOssLibs: ['ini', 'dot-prop'], configParser: 'ini', configFile: '/workspace/studio.ini', resource: 'configs', defaultStatus: 'draft', domainHelperCode: HELPERS.dotProp, validItem: {title: 'ingress-prod', priority: 'medium'}, invalidItem: {title: 'x', priority: 'medium'}},
    {slug: 'fullstack-webhook-inspector', isTs: false, routerLib: 'path-to-regexp', validatorLib: 'superstruct', stateLib: 'nanostores', usePreact: true, extraOssLibs: [], resource: 'hooks', defaultStatus: 'active', domainHelperCode: HELPERS.standard, validItem: {title: 'billing.invoice.paid', priority: 'high'}, invalidItem: {title: 'a', priority: 'high'}},
    {slug: 'fullstack-booking-scheduler', isTs: true, routerLib: 'path-to-regexp', validatorLib: 'valita', stateLib: 'tanstack-store', usePreact: false, extraOssLibs: ['dayjs'], resource: 'bookings', defaultStatus: 'confirmed', domainHelperCode: HELPERS.dayjs, validItem: {title: 'Boardroom Alpha 14:00', priority: 'medium'}, invalidItem: {title: 'A', priority: 'medium'}},
    {slug: 'fullstack-toml-env-manager', isTs: false, routerLib: 'path-to-regexp', validatorLib: 'superstruct', stateLib: 'nanostores', usePreact: false, extraOssLibs: ['smol-toml'], configParser: 'toml', configFile: '/workspace/env.toml', resource: 'envvars', defaultStatus: 'active', domainHelperCode: HELPERS.standard, validItem: {title: 'OAUTH_CLIENT_SECRET', priority: 'high'}, invalidItem: {title: 'x', priority: 'high'}},
  ];
}

function buildFullstackClientFiles(spec) {
  const isTs = spec.isTs;
  const ext = isTs ? 'ts' : 'js';
  const files = {};
  const prefix = `w5:${spec.slug}`;

  // client/store
  if (spec.stateLib === 'nanostores') {
    files[`client/store.${ext}`] = isTs
      ? `import { atom, map } from '../oss/nanostores/index.js';
export interface ClientItem { id: string; title: string; status: string; }
export const $items = atom<ClientItem[]>([]);
export const $ui = map<{ banner: string; filter: string; error: string | null }>({
  banner: 'ready',
  filter: 'all',
  error: null,
});
export const $visibleCount = {
  get: () => {
    const items = $items.get();
    const f = $ui.get().filter;
    return f === 'all' ? items.length : items.filter(i => i.status === f).length;
  },
};
`
      : `const { atom, map } = require('../oss/nanostores/index.js');
const $items = atom([]);
const $ui = map({ banner: 'ready', filter: 'all', error: null });
const $visibleCount = {
  get: () => {
    const items = $items.get();
    const f = $ui.get().filter;
    return f === 'all' ? items.length : items.filter(i => i.status === f).length;
  },
};
module.exports = { $items, $ui, $visibleCount };
`;
  } else if (spec.stateLib === 'tanstack-store') {
    files[`client/store.${ext}`] = isTs
      ? `import { Store } from '../oss/tanstack-store/index.ts';
export interface ClientItem { id: string; title: string; status: string; }
export interface UiState { items: ClientItem[]; banner: string; filter: string; error: string | null; }
export const appStore = new Store<UiState>({
  items: [],
  banner: 'ready',
  filter: 'all',
  error: null,
});
`
      : `const { Store } = require('../oss/tanstack-store/index.ts');
const appStore = new Store({ items: [], banner: 'ready', filter: 'all', error: null });
module.exports = { appStore };
`;
  } else {
    // signals
    files[`client/store.${ext}`] = `import { signal, computed } from '../oss/signals/index.ts';
export interface ClientItem { id: string; title: string; status: string; }
export const itemsSig = signal<ClientItem[]>([]);
export const bannerSig = signal<string>('ready');
export const errorSig = signal<string | null>(null);
export const countSig = computed(() => itemsSig.value.length);
`;
  }

  const readStoreCode = spec.stateLib === 'nanostores'
    ? (isTs
      ? `const getItems = () => $items.get();\nconst setItems = (xs: ClientItem[]) => $items.set(xs);\nconst setBanner = (b: string, err: string | null = null) => { $ui.setKey('banner', b); $ui.setKey('error', err); };\nconst getStateSnapshot = () => ({ items: $items.get(), ...$ui.get(), visible: $visibleCount.get() });`
      : `const getItems = () => $items.get();\nconst setItems = (xs) => $items.set(xs);\nconst setBanner = (b, err = null) => { $ui.setKey('banner', b); $ui.setKey('error', err); };\nconst getStateSnapshot = () => ({ items: $items.get(), ...$ui.get(), visible: $visibleCount.get() });`)
    : spec.stateLib === 'tanstack-store'
      ? (isTs
        ? `const getItems = () => appStore.get().items;\nconst setItems = (xs: ClientItem[]) => appStore.setState(s => ({ ...s, items: xs }));\nconst setBanner = (b: string, err: string | null = null) => appStore.setState(s => ({ ...s, banner: b, error: err }));\nconst getStateSnapshot = () => ({ ...appStore.get(), visible: appStore.get().items.length });`
        : `const getItems = () => appStore.get().items;\nconst setItems = (xs) => appStore.setState(s => ({ ...s, items: xs }));\nconst setBanner = (b, err = null) => appStore.setState(s => ({ ...s, banner: b, error: err }));\nconst getStateSnapshot = () => ({ ...appStore.get(), visible: appStore.get().items.length });`)
      : `const getItems = () => itemsSig.value;\nconst setItems = (xs: ClientItem[]) => { itemsSig.value = xs; };\nconst setBanner = (b: string, err: string | null = null) => { bannerSig.value = b; errorSig.value = err; };\nconst getStateSnapshot = () => ({ items: itemsSig.value, banner: bannerSig.value, error: errorSig.value, visible: countSig.value });`;

  const storeImport = spec.stateLib === 'nanostores'
    ? (isTs ? "import { $items, $ui, $visibleCount, type ClientItem } from './store.ts';" : "const { $items, $ui, $visibleCount } = require('./store.js');")
    : spec.stateLib === 'tanstack-store'
      ? (isTs ? "import { appStore, type ClientItem } from './store.ts';" : "const { appStore } = require('./store.js');")
      : "import { itemsSig, bannerSig, errorSig, countSig, type ClientItem } from './store.ts';";

  // client/api (bridges DOM -> server/router -> telemetry fetch -> localStorage/sessionStorage!)
  files[`client/api.${ext}`] = isTs
    ? `import type { HttpReq, HttpRes } from '../server/types.ts';
${storeImport}

${readStoreCode}

export { getItems, setItems, setBanner, getStateSnapshot };

export function readAuthCookieFromSession(): string {
  const sid = sessionStorage.getItem('${prefix}:sid') || '';
  return sid ? 'sid=' + sid : '';
}

export function saveClientCache(): void {
  localStorage.setItem('${prefix}:items', JSON.stringify(getItems()));
}

export async function dispatchBackend(
  handle: (req: HttpReq) => Promise<HttpRes>,
  method: string,
  url: string,
  body?: unknown,
): Promise<HttpRes> {
  const cookie = readAuthCookieFromSession();
  const res = await handle({
    method,
    url,
    headers: cookie ? { cookie } : {},
    body,
  });
  if (res.headers['set-cookie']) {
    const sid = res.headers['set-cookie'].split(';')[0].replace(/^sid=/, '');
    sessionStorage.setItem('${prefix}:sid', sid);
  }
  return res;
}

export async function submitCreateWithOptimisticRollback(
  handle: (req: HttpReq) => Promise<HttpRes>,
  payload: Record<string, unknown>,
  telemetryUrl: string,
) {
  const prev = [...getItems()];
  const optimistic = { id: 'tmp', title: String(payload.title || ''), status: 'pending' };
  setItems([...prev, optimistic]);
  const res = await dispatchBackend(handle, 'POST', '/api/${spec.resource}', payload);
  if (res.status >= 400) {
    setItems(prev);
    setBanner('error:' + String(res.body.error || res.status), String(res.body.detail || res.body.error || 'failed'));
    return { ok: false, status: res.status };
  }
  const tel = await fetch(telemetryUrl, {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify({ action: 'created', id: (res.body.item as Record<string, unknown>).id }),
  });
  if (!tel.ok) {
    setItems(prev);
    setBanner('rollback:telemetry_' + tel.status, 'Telemetry sync failed; rolled back UI');
    return { ok: false, status: tel.status };
  }
  const created = res.body.item as ClientItem;
  setItems([...prev, { id: String(created.id), title: String(created.title || ''), status: String(created.status) }]);
  setBanner('created:' + created.id, null);
  saveClientCache();
  return { ok: true, status: res.status, item: created };
}
`
    : `const { $items, $ui, $visibleCount } = require('./store.js');
${readStoreCode}

function readAuthCookieFromSession() {
  const sid = sessionStorage.getItem('${prefix}:sid') || '';
  return sid ? 'sid=' + sid : '';
}

function saveClientCache() {
  localStorage.setItem('${prefix}:items', JSON.stringify(getItems()));
}

async function dispatchBackend(handle, method, url, body) {
  const cookie = readAuthCookieFromSession();
  const res = await handle({ method, url, headers: cookie ? { cookie } : {}, body });
  if (res.headers['set-cookie']) {
    const sid = res.headers['set-cookie'].split(';')[0].replace(/^sid=/, '');
    sessionStorage.setItem('${prefix}:sid', sid);
  }
  return res;
}

async function submitCreateWithOptimisticRollback(handle, payload, telemetryUrl) {
  const prev = [...getItems()];
  setItems([...prev, { id: 'tmp', title: String(payload.title || ''), status: 'pending' }]);
  const res = await dispatchBackend(handle, 'POST', '/api/${spec.resource}', payload);
  if (res.status >= 400) {
    setItems(prev);
    setBanner('error:' + String(res.body.error || res.status), String(res.body.detail || res.body.error || 'failed'));
    return { ok: false, status: res.status };
  }
  const tel = await fetch(telemetryUrl, {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify({ action: 'created', id: res.body.item.id }),
  });
  if (!tel.ok) {
    setItems(prev);
    setBanner('rollback:telemetry_' + tel.status, 'Telemetry sync failed; rolled back UI');
    return { ok: false, status: tel.status };
  }
  const created = res.body.item;
  setItems([...prev, { id: String(created.id), title: String(created.title || ''), status: String(created.status) }]);
  setBanner('created:' + created.id, null);
  saveClientCache();
  return { ok: true, status: res.status, item: created };
}

module.exports = { getItems, setItems, setBanner, getStateSnapshot, readAuthCookieFromSession, saveClientCache, dispatchBackend, submitCreateWithOptimisticRollback };
`;

  // client/view (uses Preact or direct DOM manipulation + click/submit/confirm/prompt)
  files[`client/view.${ext}`] = spec.usePreact
    ? (isTs
      ? `import { h, render } from '../oss/preact/src/index.js';
import { getStateSnapshot } from './api.ts';

export function renderWorkspaceDom(
  root: HTMLElement,
  handlers: { onCreate: () => void; onPatch: () => void; onDelete: () => void },
): void {
  const snap = getStateSnapshot();
  render(
    h('section', { class: 'workspace', 'data-banner': snap.banner },
      h('div', { id: 'banner', class: snap.error ? 'error-banner' : 'ok-banner' }, snap.error || snap.banner),
      h('ul', { id: 'item-list' },
        ...snap.items.map(it => h('li', { key: it.id, 'data-id': it.id }, it.title + ' [' + it.status + ']')),
      ),
      h('button', { id: 'btn-create', onClick: handlers.onCreate }, 'Create'),
      h('button', { id: 'btn-patch', onClick: handlers.onPatch }, 'Update'),
      h('button', { id: 'btn-delete', onClick: handlers.onDelete }, 'Delete'),
    ),
    root,
  );
}
`
      : `const { h, render } = require('../oss/preact/src/index.js');
const { getStateSnapshot } = require('./api.js');

function renderWorkspaceDom(root, handlers) {
  const snap = getStateSnapshot();
  render(
    h('section', { class: 'workspace', 'data-banner': snap.banner },
      h('div', { id: 'banner', class: snap.error ? 'error-banner' : 'ok-banner' }, snap.error || snap.banner),
      h('ul', { id: 'item-list' },
        ...snap.items.map(it => h('li', { key: it.id, 'data-id': it.id }, it.title + ' [' + it.status + ']')),
      ),
      h('button', { id: 'btn-create', onClick: handlers.onCreate }, 'Create'),
      h('button', { id: 'btn-patch', onClick: handlers.onPatch }, 'Update'),
      h('button', { id: 'btn-delete', onClick: handlers.onDelete }, 'Delete'),
    ),
    root,
  );
}

module.exports = { renderWorkspaceDom };
`)
    : (isTs
      ? `import { getStateSnapshot } from './api.ts';

export function renderWorkspaceDom(
  root: HTMLElement,
  handlers: { onCreate: () => void; onPatch: () => void; onDelete: () => void },
): void {
  const snap = getStateSnapshot();
  root.innerHTML = '';
  const sec = document.createElement('section');
  sec.setAttribute('class', 'workspace');
  sec.setAttribute('data-banner', snap.banner);

  const banner = document.createElement('div');
  banner.setAttribute('id', 'banner');
  banner.setAttribute('class', snap.error ? 'error-banner' : 'ok-banner');
  banner.textContent = snap.error || snap.banner;
  sec.appendChild(banner);

  const ul = document.createElement('ul');
  ul.setAttribute('id', 'item-list');
  for (const it of snap.items) {
    const li = document.createElement('li');
    li.setAttribute('data-id', it.id);
    li.textContent = it.title + ' [' + it.status + ']';
    ul.appendChild(li);
  }
  sec.appendChild(ul);

  const mkBtn = (id: string, label: string, fn: () => void) => {
    const b = document.createElement('button');
    b.setAttribute('id', id);
    b.textContent = label;
    b.addEventListener('click', fn);
    sec.appendChild(b);
  };
  mkBtn('btn-create', 'Create', handlers.onCreate);
  mkBtn('btn-patch', 'Update', handlers.onPatch);
  mkBtn('btn-delete', 'Delete', handlers.onDelete);
  root.appendChild(sec);
}
`
      : `const { getStateSnapshot } = require('./api.js');

function renderWorkspaceDom(root, handlers) {
  const snap = getStateSnapshot();
  root.innerHTML = '';
  const sec = document.createElement('section');
  sec.setAttribute('class', 'workspace');
  sec.setAttribute('data-banner', snap.banner);

  const banner = document.createElement('div');
  banner.setAttribute('id', 'banner');
  banner.setAttribute('class', snap.error ? 'error-banner' : 'ok-banner');
  banner.textContent = snap.error || snap.banner;
  sec.appendChild(banner);

  const ul = document.createElement('ul');
  ul.setAttribute('id', 'item-list');
  for (const it of snap.items) {
    const li = document.createElement('li');
    li.setAttribute('data-id', it.id);
    li.textContent = it.title + ' [' + it.status + ']';
    ul.appendChild(li);
  }
  sec.appendChild(ul);

  const mkBtn = (id, label, fn) => {
    const b = document.createElement('button');
    b.setAttribute('id', id);
    b.textContent = label;
    b.addEventListener('click', fn);
    sec.appendChild(b);
  };
  mkBtn('btn-create', 'Create', handlers.onCreate);
  mkBtn('btn-patch', 'Update', handlers.onPatch);
  mkBtn('btn-delete', 'Delete', handlers.onDelete);
  root.appendChild(sec);
}

module.exports = { renderWorkspaceDom };
`);

  // client/app (entryFile!)
  files[`client/app.${ext}`] = isTs
    ? `import * as fs from 'node:fs';
import { loadAppConfig } from '../server/config.ts';
import { PersistedStore } from '../server/db.ts';
import { createAppRouter } from '../server/router.ts';
import {
  dispatchBackend,
  getItems,
  getStateSnapshot,
  saveClientCache,
  setBanner,
  setItems,
  submitCreateWithOptimisticRollback,
} from './api.ts';
import { renderWorkspaceDom } from './view.ts';

export async function run(dbPath: string, payloadPath: string) {
  const scenario = JSON.parse(fs.readFileSync(payloadPath, 'utf8')) as {
    telemetryUrl: string;
    webhookUrl: string;
    itemPayload: Record<string, unknown>;
    patchStatus: string;
  };
  const config = loadAppConfig(scenario.webhookUrl);
  const store = new PersistedStore(dbPath);
  const handle = createAppRouter(store, config);

  const cached = localStorage.getItem('${prefix}:items');
  if (cached) {
    setItems(JSON.parse(cached));
  }

  const root = document.getElementById('app')!;
  const pending: Array<Promise<void>> = [];

  const rerender = () => renderWorkspaceDom(root, {
    onCreate: () => {
      pending.push((async () => {
        await submitCreateWithOptimisticRollback(handle, scenario.itemPayload, scenario.telemetryUrl);
      })());
    },
    onPatch: () => {
      pending.push((async () => {
        const list = getItems();
        if (!list.length) return;
        const note = prompt('Status note:', scenario.patchStatus) || scenario.patchStatus;
        const res = await dispatchBackend(handle, 'PATCH', '/api/${spec.resource}/' + list[0].id, { status: note });
        if (res.status === 200) {
          setItems(list.map((it, i) => (i === 0 ? { ...it, status: note } : it)));
          setBanner('updated:' + list[0].id, null);
          saveClientCache();
        } else {
          setBanner('patch_error:' + res.status, String(res.body.error || res.status));
        }
      })());
    },
    onDelete: () => {
      pending.push((async () => {
        const list = getItems();
        if (!list.length) return;
        if (!confirm('Delete item ' + list[0].id + '?')) {
          setBanner('delete_cancelled', null);
          return;
        }
        const res = await dispatchBackend(handle, 'DELETE', '/api/${spec.resource}/' + list[0].id);
        if (res.status === 200) {
          setItems(list.slice(1));
          setBanner('deleted:' + list[0].id, null);
          saveClientCache();
        } else {
          setBanner('delete_error:' + res.status, String(res.body.error || res.status));
        }
      })());
    },
  });

  rerender();
  document.getElementById('btn-create')!.click();
  await Promise.all(pending.splice(0));
  rerender();

  if (getItems().length > 0) {
    document.getElementById('btn-patch')!.click();
    await Promise.all(pending.splice(0));
    rerender();

    document.getElementById('btn-delete')!.click();
    await Promise.all(pending.splice(0));
    rerender();
  }

  console.info('fullstack flow complete:', getStateSnapshot().banner);
  return {
    banner: getStateSnapshot().banner,
    error: getStateSnapshot().error,
    domHtml: root.innerHTML,
    clientItems: getItems().length,
    serverItems: store.db.data.items.length,
    auditCount: store.db.data.audit.length,
  };
}
`
    : `const fs = require('fs');
const { loadAppConfig } = require('../server/config.js');
const { PersistedStore } = require('../server/db.js');
const { createAppRouter } = require('../server/router.js');
const {
  dispatchBackend,
  getItems,
  getStateSnapshot,
  saveClientCache,
  setBanner,
  setItems,
  submitCreateWithOptimisticRollback,
} = require('./api.js');
const { renderWorkspaceDom } = require('./view.js');

async function run(dbPath, payloadPath) {
  const scenario = JSON.parse(fs.readFileSync(payloadPath, 'utf8'));
  const config = loadAppConfig(scenario.webhookUrl);
  const store = new PersistedStore(dbPath);
  const handle = createAppRouter(store, config);

  const cached = localStorage.getItem('${prefix}:items');
  if (cached) {
    setItems(JSON.parse(cached));
  }

  const root = document.getElementById('app');
  const pending = [];

  const rerender = () => renderWorkspaceDom(root, {
    onCreate: () => {
      pending.push((async () => {
        await submitCreateWithOptimisticRollback(handle, scenario.itemPayload, scenario.telemetryUrl);
      })());
    },
    onPatch: () => {
      pending.push((async () => {
        const list = getItems();
        if (!list.length) return;
        const note = prompt('Status note:', scenario.patchStatus) || scenario.patchStatus;
        const res = await dispatchBackend(handle, 'PATCH', '/api/${spec.resource}/' + list[0].id, { status: note });
        if (res.status === 200) {
          setItems(list.map((it, i) => (i === 0 ? { ...it, status: note } : it)));
          setBanner('updated:' + list[0].id, null);
          saveClientCache();
        } else {
          setBanner('patch_error:' + res.status, String(res.body.error || res.status));
        }
      })());
    },
    onDelete: () => {
      pending.push((async () => {
        const list = getItems();
        if (!list.length) return;
        if (!confirm('Delete item ' + list[0].id + '?')) {
          setBanner('delete_cancelled', null);
          return;
        }
        const res = await dispatchBackend(handle, 'DELETE', '/api/${spec.resource}/' + list[0].id);
        if (res.status === 200) {
          setItems(list.slice(1));
          setBanner('deleted:' + list[0].id, null);
          saveClientCache();
        } else {
          setBanner('delete_error:' + res.status, String(res.body.error || res.status));
        }
      })());
    },
  });

  rerender();
  document.getElementById('btn-create').click();
  await Promise.all(pending.splice(0));
  rerender();

  if (getItems().length > 0) {
    document.getElementById('btn-patch').click();
    await Promise.all(pending.splice(0));
    rerender();

    document.getElementById('btn-delete').click();
    await Promise.all(pending.splice(0));
    rerender();
  }

  console.info('fullstack flow complete:', getStateSnapshot().banner);
  return {
    banner: getStateSnapshot().banner,
    error: getStateSnapshot().error,
    domHtml: root.innerHTML,
    clientItems: getItems().length,
    serverItems: store.db.data.items.length,
    auditCount: store.db.data.audit.length,
  };
}

module.exports = { run };
`;

  return files;
}

function buildPartBScenarios(ossCacheDir, statefulCacheDir) {
  const scenarios = [];
  const specs = getPartBSpecs();

  for (let idx = 0; idx < specs.length; idx++) {
    const spec = specs[idx];
    const fullSpec = {
      ...spec,
      schema: {
        fields: {
          title: {type: 'string', min: 3},
          priority: {type: 'enum', values: ['low', 'medium', 'high'], optional: true},
          qty: {type: 'number', min: 1, optional: true},
          unitPrice: {type: 'number', min: 1, optional: true},
          markdown: {type: 'string', min: 5, optional: true},
          status: {type: 'string', optional: true},
        },
      },
    };
    const serverFiles = buildServerCoreFiles(fullSpec, ossCacheDir, statefulCacheDir, {isFullstack: true});
    const clientFiles = buildFullstackClientFiles(fullSpec);
    const files = padRepoToScale({...serverFiles, ...clientFiles}, spec.slug, {isTs: spec.isTs, isFullstack: true});
    const ext = spec.isTs ? 'ts' : 'js';
    const entryFile = `client/app.${ext}`;
    const prefix = `w5:${spec.slug}`;
    const validSid = 'sid_u1_tok_admin';
    const seededDb = (role = 'admin') => ({
      users: [{id: 'u1', username: 'admin', role, token: 'tok_admin'}],
      sessions: {[validSid]: {userId: 'u1', role, issuedAt: 1740000000000}},
      items: [],
      audit: [],
    });

    const extraConfigFiles = spec.configParser === 'ini'
      ? {'studio.ini': 'mode=studio\n[routing]\nregion=us-west\n'}
      : spec.configParser === 'toml'
        ? {'env.toml': 'ENV_TAG = "vault-ui"\n'}
        : {};

    const makeVariant = (suffix, {
      sid = validSid,
      role = 'admin',
      itemPayload = spec.validItem,
      confirmVal = true,
      telemetryStatus = 200,
      webhookStatus = 200,
    }) => ({
      suffix,
      worldFiles: {
        ...extraConfigFiles,
        'db.json': JSON.stringify(seededDb(role), null, 2),
        'payload.json': JSON.stringify({
          telemetryUrl: `https://telemetry.example.test/${spec.slug}`,
          webhookUrl: `https://hook.example.test/${spec.slug}`,
          itemPayload,
          patchStatus: 'verified',
        }, null, 2),
      },
      worldEnv: {AUTH_STRICT: '1', SESSION_SECRET: 'wave5-fullstack-secret'},
      storage: {
        local: {[`${prefix}:items`]: '[]'},
        session: sid ? {[`${prefix}:sid`]: sid} : {},
      },
      dialogs: {confirm: [confirmVal], prompt: ['verified']},
      httpHandler: ({url}) => ({
        status: url.includes('telemetry') ? telemetryStatus : webhookStatus,
        body: {ok: (url.includes('telemetry') ? telemetryStatus : webhookStatus) < 400},
      }),
    });

    const variants = [
      makeVariant('happy_sync', {}),
      makeVariant('confirm_cancel_abort', {confirmVal: false}),
      makeVariant('server_500_optimistic_rollback', {telemetryStatus: 500}),
    ];
    if (idx < 8) {
      variants.push(
        idx % 2 === 0
          ? makeVariant('validation_422_inline_error', {itemPayload: spec.invalidItem})
          : makeVariant('auth_401_expired_session', {sid: 'expired_sid'}),
      );
    }

    scenarios.push({
      part: 'fullstack',
      repoSlug: spec.slug,
      family: `wave5-fullstack/${spec.slug}`,
      language: spec.isTs ? 'ts' : 'js',
      environment: 'browser',
      initialUrl: `https://app.example.test/${spec.slug}`,
      initialHtml: `<!DOCTYPE html><html><head><title>${spec.slug}</title></head><body><main id="app"></main></body></html>`,
      files,
      entryFile,
      entry: 'run',
      args: ['/workspace/db.json', '/workspace/payload.json'],
      variants,
      ossLibs: [spec.routerLib, 'cookie-es', spec.validatorLib, 'lowdb', spec.stateLib, ...(spec.usePreact ? ['preact'] : []), ...spec.extraOssLibs],
      features: ['fullstack', 'browser-dom', 'devserver-http', 'multi-file', 'code-load', 'causal-pair', ...(spec.isTs ? ['typescript'] : [])],
    });
  }
  return scenarios;
}

// ---------------------------------------------------------------------------
// Auditing, 5-Axis Zero-Leakage & Live JSONL Bridge Replay Worker
// ---------------------------------------------------------------------------
function stripJsComments(code) {
  return String(code)
    .replace(/\/\*[\s\S]*?\*\//g, ' ')
    .replace(/(^|[^:\\])\/\/[^\n]*/g, '$1 ');
}

function normalizeWs(text) {
  return String(text).replace(/\s+/g, ' ').trim();
}

export function computeNormalizedSourceHash(task) {
  const files = task?.files;
  if (files && typeof files === 'object') {
    const normEntries = Object.keys(files)
      .sort()
      .filter(rel => typeof files[rel] === 'string')
      .map(rel => [rel, normalizeWs(stripJsComments(files[rel]))]);
    return 'mf:' + sha256(JSON.stringify({entryFile: task.entryFile ?? null, files: normEntries}));
  }
  const source = task?.source;
  if (typeof source === 'string' && source.trim()) {
    return 'js:' + sha256(normalizeWs(stripJsComments(source)));
  }
  return null;
}

export function loadForbiddenIdentities(
  benchmarkJsonl = DEFAULT_BENCHMARK_JSONL,
  benchmarkManifest = DEFAULT_BENCHMARK_MANIFEST,
  evalManifest260 = DEFAULT_EVAL_MANIFEST_260,
) {
  const forbidden = {
    ids: new Set(),
    families: new Set(),
    sourceHashes: new Set(),
    splitComponents: new Set(),
    normSourceHashes: new Set(),
    repos: new Set(),
  };
  if (existsSync(benchmarkJsonl)) {
    for (const line of readFileSync(benchmarkJsonl, 'utf8').split('\n')) {
      if (!line.trim()) continue;
      const row = JSON.parse(line);
      if (row.id) forbidden.ids.add(String(row.id));
      if (row.family) forbidden.families.add(String(row.family));
      if (row.sourceHash) forbidden.sourceHashes.add(String(row.sourceHash));
      if (row.split_component) forbidden.splitComponents.add(String(row.split_component));
      const nsh = computeNormalizedSourceHash(row.task ?? row);
      if (nsh) forbidden.normSourceHashes.add(nsh);
      const repo = row.metadata?.repo;
      if (typeof repo === 'string' && repo) {
        forbidden.repos.add(repo.toLowerCase());
        if (repo.includes('__')) forbidden.repos.add(repo.split('__')[1].toLowerCase());
      }
    }
  }
  if (existsSync(benchmarkManifest)) {
    const man = JSON.parse(readFileSync(benchmarkManifest, 'utf8'));
    for (const ids of Object.values(man.task_ids_by_track ?? {})) {
      for (const tid of ids) if (typeof tid === 'string') forbidden.ids.add(tid);
    }
  }
  if (existsSync(evalManifest260)) {
    const man260 = JSON.parse(readFileSync(evalManifest260, 'utf8'));
    for (const list of Object.values(man260.splits ?? {})) {
      if (Array.isArray(list)) {
        for (const tid of list) if (typeof tid === 'string') forbidden.ids.add(tid);
      }
    }
  }
  return forbidden;
}

export function auditZeroLeakage5Axis(rows, forbidden) {
  const overlaps = {
    task_id: [],
    family: [],
    source_hash: [],
    split_component: [],
    normalized_source_sha256: [],
  };
  for (const row of rows) {
    if (forbidden.ids.has(row.id)) overlaps.task_id.push(row.id);
    if (forbidden.families.has(row.family)) overlaps.family.push(row.id);
    if (forbidden.sourceHashes.has(row.sourceHash)) overlaps.source_hash.push(row.id);
    if (forbidden.splitComponents.has(row.split_component)) overlaps.split_component.push(row.id);
    const nsh = computeNormalizedSourceHash(row.task ?? row);
    if (nsh && forbidden.normSourceHashes.has(nsh)) overlaps.normalized_source_sha256.push(row.id);
  }
  const overlapCounts = Object.fromEntries(Object.entries(overlaps).map(([k, v]) => [k, v.length]));
  return {
    passed: Object.values(overlapCounts).every(c => c === 0),
    checkedRows: rows.length,
    benchmarkForbiddenCounts: {
      task_id: forbidden.ids.size,
      family: forbidden.families.size,
      source_hash: forbidden.sourceHashes.size,
      split_component: forbidden.splitComponents.size,
      normalized_source_sha256: forbidden.normSourceHashes.size,
    },
    overlapCounts,
    overlaps,
  };
}

function createBridgeWorker() {
  const child = spawn(process.execPath, [EXECUTION_WORKER_PATH], {
    cwd: REPO_ROOT,
    stdio: ['pipe', 'pipe', 'pipe'],
  });
  const rl = createInterface({input: child.stdout, crlfDelay: Infinity});
  const pending = new Map();
  let nextReqId = 1;
  let stderr = '';

  child.stderr.on('data', chunk => {
    stderr = (stderr + chunk.toString('utf8')).slice(-4096);
  });
  rl.on('line', line => {
    if (!line.trim()) return;
    let msg;
    try { msg = JSON.parse(line); } catch { return; }
    const waiter = pending.get(msg.id);
    if (!waiter) return;
    pending.delete(msg.id);
    if (msg.ok) waiter.resolve(msg.result);
    else waiter.reject(new Error(`${msg.error?.name ?? 'Error'}: ${msg.error?.message ?? 'bridge error'}`));
  });
  child.on('exit', code => {
    for (const waiter of pending.values()) {
      waiter.reject(new Error(`Bridge worker exited (${code}): ${stderr}`));
    }
    pending.clear();
  });

  const call = (payload) => new Promise((resolve, reject) => {
    const id = nextReqId++;
    pending.set(id, {resolve, reject});
    child.stdin.write(JSON.stringify({id, ...payload}) + '\n');
  });

  return {
    call,
    async close() {
      rl.close();
      child.stdin.end();
      await new Promise(res => {
        if (child.exitCode !== null) return res();
        child.once('exit', res);
        setTimeout(() => { try { child.kill('SIGKILL'); } catch {} res(); }, 1500);
      });
    },
  };
}

function extractDeclaredAndUsedTools(messages) {
  const declared = new Set();
  const used = [];
  for (const msg of messages) {
    if (msg.role === 'tool_declare') {
      for (const item of JSON.parse(msg.content)) {
        if (item?.function?.name) declared.add(item.function.name);
      }
    } else if (msg.role === 'assistant' && Array.isArray(msg.tool_calls)) {
      for (const tc of msg.tool_calls) {
        if (tc?.function?.name) used.push(tc.function.name);
      }
    }
  }
  return {declared, used};
}

export function auditCausalPrefixPair(left, right) {
  const prefixLen = left.findIndex(m => m.role === 'user') + 1;
  const rightPrefixLen = right.findIndex(m => m.role === 'user') + 1;
  if (prefixLen <= 0 || prefixLen !== rightPrefixLen || !isDeepStrictEqual(left.slice(0, prefixLen), right.slice(0, rightPrefixLen))) {
    throw new Error('Causal pair public prompts differ');
  }
  const obsOf = msgs => msgs.map((m, i) => [i, m]).filter(([i, m]) => i >= prefixLen && (m.role === 'tool' || m.role === 'user'));
  const ao = obsOf(left);
  const bo = obsOf(right);
  let div = -1;
  for (let i = 0; i < ao.length; i++) {
    if (i >= bo.length || !isDeepStrictEqual(ao[i][1], bo[i][1])) {
      div = i;
      break;
    }
  }
  if (div < 0 || div >= bo.length) {
    throw new Error('Counterfactual pair observations did not diverge cleanly');
  }
  const ai = ao[div][0];
  const bi = bo[div][0];
  if (ai !== bi || !isDeepStrictEqual(left.slice(0, ai), right.slice(0, bi))) {
    throw new Error('Future observation altered earlier model-visible prefix');
  }
  return {passed: true, divergenceObservation: div, identicalPrefixMessages: ai};
}

async function verifyTask2x(task, bridgeWorker) {
  // Pass 1: In-process export + live createTinkerSession replay
  let fmt = 'compact';
  let ex1 = await exportTinkerExample(task, {traceFormat: fmt, reasoningChannel: 'thinking'});
  if (!isPreexportedRow(ex1)) {
    throw new Error('Failed _is_preexported_row schema check');
  }

  let msgJson = JSON.stringify(ex1.messages);
  let maxTurnChars = Math.max(...ex1.messages.map(m => JSON.stringify(m).length));
  if (msgJson.length > SAFE_EPISODE_CHARS || maxTurnChars > MAX_TURN_CHARS) {
    fmt = 'actions-only';
    ex1 = await exportTinkerExample(task, {traceFormat: fmt, reasoningChannel: 'thinking'});
    msgJson = JSON.stringify(ex1.messages);
    maxTurnChars = Math.max(...ex1.messages.map(m => JSON.stringify(m).length));
  }

  const promptEnd = ex1.messages.findIndex(m => m.role === 'user') + 1;
  const promptChars = JSON.stringify(ex1.messages.slice(0, promptEnd)).length;
  const estPromptTokens = Math.ceil(promptChars / 3.5);
  const estEpisodeTokens = Math.ceil(msgJson.length / 3.5);
  const estMaxTurnTokens = Math.ceil(maxTurnChars / 3.5);
  if (estPromptTokens > SAFE_INITIAL_PROMPT_TOKENS) {
    throw new Error(`Turn-1 prompt too large: estPromptTokens=${estPromptTokens} > ${SAFE_INITIAL_PROMPT_TOKENS}`);
  }
  if (estEpisodeTokens > SAFE_TOTAL_CONTEXT_TOKENS) {
    throw new Error(`Total context too large: estEpisodeTokens=${estEpisodeTokens}`);
  }
  if (estMaxTurnTokens > SAFE_MAX_TURN_TOKENS) {
    throw new Error(`Max turn too large: estMaxTurnTokens=${estMaxTurnTokens}`);
  }

  const {declared, used} = extractDeclaredAndUsedTools(ex1.messages);
  const undeclared = used.filter(op => !declared.has(op));
  if (undeclared.length > 0) {
    throw new Error(`Undeclared tools used: ${[...new Set(undeclared)].join(', ')}`);
  }

  const extCalls = Number(ex1.metadata?.externalCalls ?? 0);
  const codeLoadCalls = Number(ex1.metadata?.codeLoadCalls ?? 0);
  if (extCalls < 1 || codeLoadCalls < 2) {
    throw new Error(`Insufficient calls: ext=${extCalls}, codeLoad=${codeLoadCalls}`);
  }

  const prepared = await prepareTinkerTask(task, {traceFormat: fmt});
  const session = createTinkerSession(prepared);
  try {
    for (const msg of ex1.messages) {
      if (msg.role === 'assistant') {
        const step = await session.step(msg, 0);
        if (step.done && !step.grade.success) {
          throw new Error(`In-process live session replay failed: ${JSON.stringify(step.grade)}`);
        }
      }
    }
    const grade = session.grade();
    if (!grade.success || grade.externalCalls !== extCalls) {
      throw new Error(`In-process live session grade mismatch: ${JSON.stringify(grade)}`);
    }
  } finally {
    session.close();
  }

  // Pass 2: Independent live-bridge-replay via tools/tinker-execution.mjs JSONL worker
  const ex2 = await bridgeWorker.call({
    op: 'export',
    task,
    traceFormat: fmt,
    reasoningChannel: 'thinking',
  });
  if (!isDeepStrictEqual(ex1.messages, ex2.messages)) {
    throw new Error('Pass 2 bridge export messages differ from Pass 1');
  }
  if (ex1.sourceHash !== ex2.sourceHash) {
    throw new Error('Pass 2 bridge sourceHash differs from Pass 1');
  }
  const started = await bridgeWorker.call({op: 'start', task: ex2.task});
  if (!isDeepStrictEqual(started.messages, ex1.messages.slice(0, started.messages.length))) {
    throw new Error('Bridge start initial messages differ from Pass 1');
  }
  try {
    for (const msg of ex2.messages.slice(started.messages.length)) {
      if (msg.role === 'assistant') {
        const step = await bridgeWorker.call({
          op: 'step',
          sessionId: started.sessionId,
          action: msg,
          generatedTokens: 0,
        });
        if (step.done && !step.grade.success) {
          throw new Error(`Bridge replay failed: ${JSON.stringify(step.grade)}`);
        }
      }
    }
    const bridgeGrade = await bridgeWorker.call({op: 'grade', sessionId: started.sessionId, totalGeneratedTokens: 0});
    if (!bridgeGrade.success || bridgeGrade.externalCalls !== extCalls) {
      throw new Error(`Bridge replay grade mismatch: ${JSON.stringify(bridgeGrade)}`);
    }
  } finally {
    await bridgeWorker.call({op: 'close', sessionId: started.sessionId});
  }

  const repoChars = Object.values(task.files).reduce((s, c) => s + c.length, 0);
  ex1.metadata.verified2x = true;
  ex1.metadata.verifiedBridgeReplay = true;
  ex1.metadata.promptChars = promptChars;
  ex1.metadata.episodeChars = msgJson.length;
  ex1.metadata.maxTurnChars = maxTurnChars;
  ex1.metadata.repoFiles = Object.keys(task.files).length;
  ex1.metadata.repoChars = repoChars;
  ex1.metadata.estRepoTokens = Math.ceil(repoChars / 3.5);
  ex1.metadata.initialPromptTokens = estPromptTokens;
  ex1.metadata.totalContextTokens = estEpisodeTokens;
  ex1.metadata.maxTurnTokens = estMaxTurnTokens;
  ex1.metadata.externalOps = [...new Set(used.filter(op => op !== 'code.load'))].sort();
  return ex1;
}

// ---------------------------------------------------------------------------
// Main Pipeline
// ---------------------------------------------------------------------------
async function main() {
  const {values} = parseArgs({
    options: {
      'oss-cache': {type: 'string', default: DEFAULT_OSS_CACHE},
      'stateful-cache': {type: 'string', default: DEFAULT_STATEFUL_CACHE},
      'output-dir': {type: 'string', default: DEFAULT_OUTPUT_DIR},
      'benchmark-jsonl': {type: 'string', default: DEFAULT_BENCHMARK_JSONL},
      'benchmark-manifest': {type: 'string', default: DEFAULT_BENCHMARK_MANIFEST},
      'eval-manifest-260': {type: 'string', default: DEFAULT_EVAL_MANIFEST_260},
      'copy-to': {type: 'string', default: ''},
      jobs: {type: 'string', default: '3'},
      limit: {type: 'string'},
      filter: {type: 'string', default: ''},
      resume: {type: 'boolean', default: false},
    },
  });

  const jobs = Math.max(1, Math.min(4, Number(values.jobs) || 3));
  const forbidden = loadForbiddenIdentities(
    values['benchmark-jsonl'],
    values['benchmark-manifest'],
    values['eval-manifest-260'],
  );
  const outDir = resolve(values['output-dir']);
  mkdirSync(outDir, {recursive: true});
  const tasksPath = join(outDir, 'tasks.jsonl');
  const auditPath = join(outDir, 'audit.json');

  const existingById = new Map();
  if (values.resume && existsSync(tasksPath)) {
    for (const line of readFileSync(tasksPath, 'utf8').split('\n')) {
      if (!line.trim()) continue;
      try {
        const row = JSON.parse(line);
        if (row?.id && isPreexportedRow(row)) existingById.set(row.id, row);
      } catch {}
    }
  }

  const httpServer = createDeterministicHttpServer();
  let port = 0;
  const capturedScenarios = [];
  const errors = [];
  try {
    port = await httpServer.start();
    const scenariosAll = [
      ...buildPartAScenarios(values['oss-cache'], values['stateful-cache'], port),
      ...buildPartBScenarios(values['oss-cache'], values['stateful-cache']),
    ];
    let scenarios = values.filter
      ? scenariosAll.filter(s => s.repoSlug.includes(values.filter) || s.part.includes(values.filter))
      : scenariosAll;
    if (values.limit) {
      scenarios = scenarios.slice(0, Math.max(1, Number(values.limit)));
    }

    for (const scen of scenarios) {
      const splitComponent = sha256(`wave5-devserver-js:${scen.part}:${scen.repoSlug}`);
      if (forbidden.families.has(scen.family) || forbidden.splitComponents.has(splitComponent)) {
        errors.push({family: scen.family, error: 'family/split_component collision with benchmark'});
        continue;
      }
      const rawTasks = [];
      let scenFailed = false;
      for (const variant of scen.variants) {
        const taskId = `wave5-${scen.part === 'devserver' ? 'ds' : 'fs'}-${scen.repoSlug}-${variant.suffix}`;
        if (forbidden.ids.has(taskId)) {
          errors.push({taskId, error: 'id collision with benchmark'});
          scenFailed = true;
          break;
        }
        try {
          const capture = await runLiveCapture({
            mode: scen.part === 'devserver' ? 'devserver' : 'fullstack',
            files: scen.files,
            entryFile: scen.entryFile,
            entry: scen.entry,
            args: scen.args,
            worldFiles: variant.worldFiles,
            worldEnv: variant.worldEnv,
            initialHtml: scen.initialHtml,
            initialUrl: scen.initialUrl,
            storage: variant.storage,
            dialogs: variant.dialogs,
            httpHandler: variant.httpHandler,
            httpServer: scen.part === 'devserver' ? httpServer : null,
            port,
          });
          rawTasks.push({
            id: taskId,
            family: scen.family,
            language: scen.language,
            executionMode: 'native',
            ...(scen.environment ? {
              environment: scen.environment,
              initialHtml: scen.initialHtml,
              initialUrl: scen.initialUrl,
            } : {}),
            files: scen.files,
            entryFile: scen.entryFile,
            entry: scen.entry,
            initialLoadedFiles: [scen.entryFile],
            args: encodeReadable(scen.args),
            fixture: {calls: capture.calls},
            randomSeed: 17,
            timeoutMs: 60000,
            tier: 5,
            features: scen.features,
            metadata: {
              part: scen.part,
              repoSlug: scen.repoSlug,
              variant: variant.suffix,
              ossLibs: scen.ossLibs,
              wave: 'wave5-devserver-js',
            },
          });
        } catch (err) {
          errors.push({taskId, family: scen.family, error: String(err?.message ?? err)});
          scenFailed = true;
          break;
        }
      }
      if (!scenFailed && rawTasks.length >= 2) {
        capturedScenarios.push({scen, splitComponent, rawTasks});
      }
    }
  } finally {
    await httpServer.stop();
  }

  // Verify 2x (in-process + live JSONL bridge worker) with bounded concurrency (<= 4)
  const workers = Array.from({length: jobs}, () => createBridgeWorker());
  const verifiedByScenario = new Array(capturedScenarios.length);
  let cursor = 0;

  try {
    await Promise.all(workers.map(async worker => {
      while (true) {
        const idx = cursor++;
        if (idx >= capturedScenarios.length) break;
        const {scen, splitComponent, rawTasks} = capturedScenarios[idx];
        const exportedVariants = [];
        let failed = false;
        for (const task of rawTasks) {
          try {
            if (existingById.has(task.id)) {
              exportedVariants.push(existingById.get(task.id));
              continue;
            }
            const exported = await verifyTask2x(task, worker);
            exported.split_component = splitComponent;
            exportedVariants.push(exported);
          } catch (err) {
            errors.push({taskId: task.id, family: scen.family, error: String(err?.message ?? err)});
            failed = true;
            break;
          }
        }
        if (!failed && exportedVariants.length >= 2) {
          verifiedByScenario[idx] = {scen, exportedVariants};
        }
      }
    }));
  } finally {
    await Promise.all(workers.map(w => w.close()));
  }

  const admitted = [];
  const causalPairs = [];
  for (const item of verifiedByScenario) {
    if (!item) continue;
    const {scen, exportedVariants} = item;
    const formats = new Set(exportedVariants.map(r => r.metadata.traceFormat));
    if (formats.size > 1) {
      for (let i = 0; i < exportedVariants.length; i++) {
        if (exportedVariants[i].metadata.traceFormat !== 'actions-only') {
          const aligned = await exportTinkerExample(exportedVariants[i].task, {
            traceFormat: 'actions-only',
            reasoningChannel: 'thinking',
          });
          aligned.split_component = exportedVariants[i].split_component;
          const msgJson = JSON.stringify(aligned.messages);
          const promptEnd = aligned.messages.findIndex(m => m.role === 'user') + 1;
          const promptChars = JSON.stringify(aligned.messages.slice(0, promptEnd)).length;
          const maxTurnChars = Math.max(...aligned.messages.map(m => JSON.stringify(m).length));
          aligned.metadata = {
            ...exportedVariants[i].metadata,
            ...aligned.metadata,
            traceFormat: 'actions-only',
            promptChars,
            episodeChars: msgJson.length,
            maxTurnChars,
            initialPromptTokens: Math.ceil(promptChars / 3.5),
            totalContextTokens: Math.ceil(msgJson.length / 3.5),
            maxTurnTokens: Math.ceil(maxTurnChars / 3.5),
          };
          exportedVariants[i] = aligned;
        }
      }
    }
    const baseRow = exportedVariants[0];
    for (let i = 1; i < exportedVariants.length; i++) {
      const altRow = exportedVariants[i];
      const pairId = `wave5-pair:${scen.part}:${scen.repoSlug}:${i}`;
      try {
        const audit = auditCausalPrefixPair(baseRow.messages, altRow.messages);
        causalPairs.push({pairId, family: scen.family, leftId: baseRow.id, rightId: altRow.id, ...audit});
        if (!altRow.pair_id) altRow.pair_id = pairId;
        if (!baseRow.pair_id) baseRow.pair_id = `wave5-pair:${scen.part}:${scen.repoSlug}:1`;
      } catch (err) {
        errors.push({pairId, error: String(err?.message ?? err)});
      }
    }
    for (const row of exportedVariants) admitted.push(row);
  }

  // Write tasks.jsonl immediately so verified rows are never lost before supervision audit
  writeFileSync(tasksPath, admitted.map(r => JSON.stringify(r)).join('\n') + (admitted.length ? '\n' : ''));

  // Full supervision replay & causal audit (grouped by each row's own traceFormat)
  let supAudit;
  if (admitted.length > 0) {
    try {
      const compactRows = admitted.filter(r => (r.metadata?.traceFormat ?? 'compact') !== 'actions-only');
      const actionsRows = admitted.filter(r => r.metadata?.traceFormat === 'actions-only');
      const compactAudit = compactRows.length
        ? await auditTinkerSupervision(compactRows, {formats: ['compact'], samplePerFeature: 1000, seed: 17})
        : {valid: true, success: true, allReplayed: true, causalPairs: [], causalDivergencesChecked: 0, failures: []};
      const actionsAudit = actionsRows.length
        ? await auditTinkerSupervision(actionsRows, {formats: ['actions-only'], samplePerFeature: 1000, seed: 17})
        : {valid: true, success: true, allReplayed: true, causalPairs: [], causalDivergencesChecked: 0, failures: []};
      supAudit = {
        valid: compactAudit.valid && actionsAudit.valid,
        success: compactAudit.success && actionsAudit.success,
        allReplayed: compactAudit.allReplayed && actionsAudit.allReplayed,
        causalPairs: [...(compactAudit.causalPairs ?? []), ...(actionsAudit.causalPairs ?? [])],
        causalDivergencesChecked: (compactAudit.causalDivergencesChecked ?? 0) + (actionsAudit.causalDivergencesChecked ?? 0),
        failures: [...(compactAudit.failures ?? []), ...(actionsAudit.failures ?? [])],
      };
    } catch (err) {
      let offender = null;
      for (const row of admitted) {
        try {
          await auditTinkerSupervision([row], {formats: ['compact', 'actions-only'], samplePerFeature: 1000, seed: 17});
        } catch (inner) {
          offender = {id: row.id, traceFormat: row.metadata?.traceFormat, error: String(inner?.message ?? inner)};
          break;
        }
      }
      errors.push({stage: 'supervisionAudit', offender, error: String(err?.message ?? err)});
      supAudit = {valid: false, success: false, allReplayed: false, failures: [offender || String(err?.message ?? err)]};
    }
  } else {
    supAudit = {valid: false, success: false, allReplayed: false, failures: ['no_admitted_tasks']};
  }

  // 5-axis zero-leakage audit
  const zeroLeakageAudit = auditZeroLeakage5Axis(admitted, forbidden);

  const summarize = arr => {
    const s = [...arr].sort((a, b) => a - b);
    const pct = p => s[Math.min(s.length - 1, Math.floor(s.length * p))];
    return s.length ? {min: s[0], p50: pct(0.5), p90: pct(0.9), max: s.at(-1)} : null;
  };

  const audit = {
    schema: 'wave5-devserver-audit/2',
    totalTasks: admitted.length,
    uniqueAppFamilies: new Set(admitted.map(r => r.family)).size,
    partBreakdown: {
      devserver: admitted.filter(r => r.metadata?.part === 'devserver').length,
      fullstack: admitted.filter(r => r.metadata?.part === 'fullstack').length,
    },
    languageBreakdown: {
      ts: admitted.filter(r => r.task?.language === 'ts').length,
      js: admitted.filter(r => r.task?.language === 'js').length,
    },
    tsSharePct: admitted.length ? Math.round((admitted.filter(r => r.task?.language === 'ts').length / admitted.length) * 1000) / 10 : 0,
    causalPairGroups: causalPairs.length,
    allPreexportedValid: admitted.every(isPreexportedRow),
    allBridgeVerified: admitted.every(r => Boolean(r.metadata?.verifiedBridgeReplay)),
    supervisionAudit: {
      valid: supAudit.valid,
      success: supAudit.success,
      allReplayed: supAudit.allReplayed,
      causalPairsChecked: supAudit.causalPairs?.length ?? 0,
      causalDivergencesChecked: supAudit.causalDivergencesChecked ?? 0,
      failureCount: supAudit.failures?.length ?? 0,
    },
    zeroLeakageAudit,
    distributions: {
      repoFiles: summarize(admitted.map(r => r.metadata.repoFiles)),
      estRepoTokens: summarize(admitted.map(r => r.metadata.estRepoTokens)),
      initialPromptTokens: summarize(admitted.map(r => r.metadata.initialPromptTokens)),
      totalContextTokens: summarize(admitted.map(r => r.metadata.totalContextTokens)),
      maxTurnTokens: summarize(admitted.map(r => r.metadata.maxTurnTokens)),
      externalCalls: summarize(admitted.map(r => r.metadata.externalCalls)),
      codeLoadCalls: summarize(admitted.map(r => r.metadata.codeLoadCalls)),
    },
    errorsCount: errors.length,
    errors,
    tasksPath,
    auditPath,
  };

  writeFileSync(auditPath, JSON.stringify(audit, null, 2) + '\n');

  if (values['copy-to']) {
    const destDir = resolve(values['copy-to']);
    mkdirSync(destDir, {recursive: true});
    copyFileSync(tasksPath, join(destDir, 'tasks.jsonl'));
    copyFileSync(auditPath, join(destDir, 'audit.json'));
  }

  console.log(JSON.stringify(audit, null, 2));

  if (errors.length > 0 || !zeroLeakageAudit.passed || !supAudit.valid || !supAudit.allReplayed) {
    process.exitCode = 1;
  }
}

export {buildPartAScenarios, buildPartBScenarios};

if (process.argv[1] && resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  main().catch(err => {
    console.error(err);
    process.exitCode = 1;
  });
}
