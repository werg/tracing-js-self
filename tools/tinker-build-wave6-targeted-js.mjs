#!/usr/bin/env node
/**
 * Wave 6 — Targeted Bottleneck Data Builder (JS / TS).
 *
 * Builds verified, deterministic, 2x live-session-replayed, 5-axis zero-leakage
 * pre-exported JS/TS tasks across three targeted bottleneck tracks:
 *   - Track A: Aliasing, Reference Identity & Deep/Shallow Mutation
 *              (>= 30 JS/TS tasks, counterfactual alias-vs-clone & partial-throw pairs)
 *   - Track B: Expanded Browser/DOM Multi-File 24K-52K SPAs
 *              (16 distinct SPA families x 4 variants = 64 tasks, >= 24 causal pairs,
 *               using FormData, MutationObserver, DOMParser, getBoundingClientRect,
 *               getComputedStyle, requestAnimationFrame, queueMicrotask,
 *               storageGet/storageSet, confirm/prompt, dateNow, fetch, console;
 *               critical components 100-250 lines with external calls AFTER line 60)
 *   - Track C: Large >120-File Real-World OSS Repos Using code.list + code.search + code.load
 *              (>= 30 JS/TS tasks across >= 10 distinct 130-450-file repos,
 *               with counterfactual/mutation & stateful I/O pairs)
 */

import crypto from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';
import vm from 'node:vm';
import {isDeepStrictEqual} from 'node:util';
import {fileURLToPath} from 'node:url';
import {parseArgs} from 'node:util';

import {
  ADAPTIVE_MANIFEST_FILE_THRESHOLD,
  CODE_LIST_OPERATION,
  CODE_LOAD_OPERATION,
  CODE_SEARCH_OPERATION,
  executeVirtualCodebaseInContext,
} from '../src/training/tinker-codebase.js';
import {
  TINKER_EXECUTION_SCHEMA,
  assistantThinkingText,
  createStatefulWorld,
  createTinkerSession,
  encodeReadable,
  exportTinkerExample,
  prepareTinkerTask,
} from '../src/training/tinker-execution.js';
import {realizeGraph} from '../src/training/graph.js';
import {
  DEFAULT_BROWSER_HTML,
  DEFAULT_BROWSER_URL,
  VM_BROWSER_DOM_RUNTIME_SCRIPT,
} from '../src/training/tinker-browser-dom.js';
import {normalizeFetchRequest, VM_FETCH_RUNTIME_SCRIPT} from '../src/training/tinker-http-fetch.js';

process.on('unhandledRejection', () => {});

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);
const REPO_ROOT = path.resolve(__dirname, '..');

const DEFAULT_OUTPUT_DIR = path.join(REPO_ROOT, 'runs', 'wave6-targeted-bottlenecks');
const DEFAULT_REALEXEC_BM = '/home/werg/tracing-js-self/runs/realexecbench-v1/benchmark.jsonl';
const DEFAULT_REALEXEC_MAN = '/home/werg/tracing-js-self/runs/realexecbench-v1/manifest.json';
const DEFAULT_STAGE8_EVAL = '/home/werg/tracing-js-self/runs/messy-v6-stage8/eval-manifest-260.json';
const DEFAULT_STAGE8_JSONL = '/home/werg/tracing-js-self/runs/messy-v6-stage8/stage8-exported.jsonl';
const DEFAULT_WAVE4_AUDIT = '/home/werg/tracing-js-self/runs/wave4-nextgen-cli-stateful-search/audit.json';

const OSS_CACHE_ROOTS = ['/tmp/oss-js-wave3-cache', '/tmp/oss-js-scale-cache'];

// Strict Wave 6 token ceilings (char/3.2 conservative pre-check; exact cl100k_base in merge/audit)
const MAX_INIT_PROMPT_TOKENS_EST = 43_000;
const MAX_CONTEXT_TOKENS_EST = 64_000;
const MAX_TURN_TOKENS_EST = 19_000;

// ---------------------------------------------------------------------------
// Shared helpers: hashing, token estimation, zero-leakage, replay
// ---------------------------------------------------------------------------

function sha256(text) {
  return crypto.createHash('sha256').update(String(text ?? ''), 'utf8').digest('hex');
}

function normalizeSourceText(src) {
  return String(src ?? '').replace(/\s+/g, ' ').trim();
}

function normalizedTaskSourceSha256(task) {
  if (task?.files && typeof task.files === 'object') {
    const parts = Object.keys(task.files)
      .sort()
      .map(p => `${p}\n${normalizeSourceText(task.files[p])}`);
    return sha256(parts.join('\n---\n'));
  }
  return sha256(normalizeSourceText(task?.source ?? ''));
}

function estimateTokens(text) {
  if (!text) return 0;
  return Math.ceil(Buffer.byteLength(String(text), 'utf8') / 3.2) + 1;
}

function messageTokens(msg) {
  let total = 4;
  if (typeof msg.content === 'string') {
    total += estimateTokens(msg.content);
  } else if (Array.isArray(msg.content)) {
    for (const part of msg.content) {
      if (part && typeof part === 'object') {
        total += estimateTokens(part.thinking ?? part.text ?? '');
      }
    }
  }
  if (Array.isArray(msg.tool_calls)) {
    total += estimateTokens(JSON.stringify(msg.tool_calls));
  }
  return total;
}

function episodeTokenStats(messages) {
  let total = 0;
  let maxTurn = 0;
  let initPrompt = 0;
  let inInit = true;
  for (const m of messages) {
    const t = messageTokens(m);
    total += t;
    if (m.role === 'assistant') {
      inInit = false;
      maxTurn = Math.max(maxTurn, t);
    } else if (inInit) {
      initPrompt += t;
    }
  }
  return {total, maxTurn, initPrompt};
}

function isPreexportedRow(row) {
  return Boolean(
    row &&
      typeof row === 'object' &&
      Array.isArray(row.messages) &&
      row.messages.length > 0 &&
      typeof row.sourceHash === 'string' &&
      row.sourceHash.length > 0 &&
      row.task &&
      typeof row.task === 'object' &&
      typeof row.id === 'string' &&
      typeof row.task_id === 'string' &&
      typeof row.family === 'string' &&
      typeof row.split_component === 'string' &&
      row.split === 'train',
  );
}

function loadForbiddenReferences() {
  const ids = new Set();
  const families = new Set();
  const sourceHashes = new Set();
  const splitComponents = new Set();
  const normSourceHashes = new Set();
  const repos = new Set();

  if (fs.existsSync(DEFAULT_REALEXEC_BM)) {
    for (const line of fs.readFileSync(DEFAULT_REALEXEC_BM, 'utf8').split('\n')) {
      if (!line.trim()) continue;
      const r = JSON.parse(line);
      if (r.id) ids.add(String(r.id));
      if (r.task_id) ids.add(String(r.task_id));
      if (r.family) families.add(String(r.family));
      if (r.sourceHash) sourceHashes.add(String(r.sourceHash));
      if (r.split_component) splitComponents.add(String(r.split_component));
      if (r.task) normSourceHashes.add(normalizedTaskSourceSha256(r.task));
      const m = r.metadata ?? {};
      for (const k of ['repo', 'ossRepo', 'github', 'sourceRepo']) {
        if (m[k]) repos.add(String(m[k]).toLowerCase());
      }
    }
  }
  if (fs.existsSync(DEFAULT_REALEXEC_MAN)) {
    const man = JSON.parse(fs.readFileSync(DEFAULT_REALEXEC_MAN, 'utf8'));
    for (const arr of Object.values(man.task_ids_by_track ?? {})) {
      if (Array.isArray(arr)) for (const id of arr) ids.add(String(id));
    }
  }
  const evalIds = new Set();
  if (fs.existsSync(DEFAULT_STAGE8_EVAL)) {
    const ev = JSON.parse(fs.readFileSync(DEFAULT_STAGE8_EVAL, 'utf8'));
    for (const arr of Object.values(ev.splits ?? {})) {
      if (Array.isArray(arr)) {
        for (const id of arr) {
          ids.add(String(id));
          evalIds.add(String(id));
        }
      }
    }
  }
  if (evalIds.size > 0 && fs.existsSync(DEFAULT_STAGE8_JSONL)) {
    for (const line of fs.readFileSync(DEFAULT_STAGE8_JSONL, 'utf8').split('\n')) {
      if (!line.trim()) continue;
      const r = JSON.parse(line);
      const rid = String(r.id ?? r.task_id ?? '');
      if (!evalIds.has(rid)) continue;
      if (r.family) families.add(String(r.family));
      if (r.sourceHash) sourceHashes.add(String(r.sourceHash));
      if (r.split_component) splitComponents.add(String(r.split_component));
      if (r.task) normSourceHashes.add(normalizedTaskSourceSha256(r.task));
      const m = r.metadata ?? {};
      for (const k of ['repo', 'ossRepo', 'github', 'sourceRepo']) {
        if (m[k]) repos.add(String(m[k]).toLowerCase());
      }
    }
  }
  const wave4Repos = new Set();
  if (fs.existsSync(DEFAULT_WAVE4_AUDIT)) {
    const w4 = JSON.parse(fs.readFileSync(DEFAULT_WAVE4_AUDIT, 'utf8'));
    for (const c of w4.trackCStats?.codebases ?? []) {
      wave4Repos.add(String(c).toLowerCase());
    }
  }
  return {ids, families, sourceHashes, splitComponents, normSourceHashes, repos, wave4Repos};
}

function assertRowSafe(row, forbidden) {
  const tid = String(row.id);
  if (forbidden.ids.has(tid)) throw new Error(`Forbidden id overlap: ${tid}`);
  if (forbidden.families.has(row.family)) throw new Error(`Forbidden family overlap: ${row.family}`);
  if (forbidden.sourceHashes.has(row.sourceHash)) throw new Error(`Forbidden sourceHash overlap: ${row.sourceHash}`);
  if (forbidden.splitComponents.has(row.split_component)) throw new Error(`Forbidden split_component overlap: ${row.split_component}`);
  const normSha = normalizedTaskSourceSha256(row.task);
  if (forbidden.normSourceHashes.has(normSha)) throw new Error(`Forbidden normalized source SHA-256 overlap: ${tid}`);
}

async function replayLiveSessionTwice(task, messages) {
  const grades = [];
  for (let runIdx = 0; runIdx < 2; runIdx++) {
    const prepared = await prepareTinkerTask(task, {traceFormat: 'actions-only'});
    const sess = createTinkerSession(prepared);
    try {
      const initCount = sess.messages.length;
      if (!isDeepStrictEqual(messages.slice(0, initCount), sess.messages)) {
        throw new Error(`${task.id}: initial prompt mismatch on replay #${runIdx + 1}`);
      }
      let idx = initCount;
      while (idx < messages.length) {
        const asst = messages[idx++];
        if (asst.role !== 'assistant') throw new Error(`${task.id}: expected assistant message at ${idx - 1}`);
        const stepRes = await sess.step(asst, 16);
        for (const obs of stepRes.messages) {
          if (!isDeepStrictEqual(messages[idx], obs)) {
            throw new Error(`${task.id}: observation mismatch at ${idx} on replay #${runIdx + 1}`);
          }
          idx++;
        }
        if (stepRes.done) {
          if (!stepRes.grade.success || !stepRes.grade.complete) {
            throw new Error(`${task.id}: replay #${runIdx + 1} grade failed: ${JSON.stringify(stepRes.grade)}`);
          }
          grades.push(stepRes.grade);
          break;
        }
      }
      if (idx !== messages.length) {
        throw new Error(`${task.id}: replay #${runIdx + 1} did not consume all messages (${idx}/${messages.length})`);
      }
    } finally {
      sess.close();
    }
  }
  if (!isDeepStrictEqual(grades[0], grades[1])) {
    throw new Error(`${task.id}: 2x replay grades differ`);
  }
  return grades[0];
}

function makeAssistantToolCall(name, argsArray, callId, thinking) {
  return {
    role: 'assistant',
    content: thinking ? [{type: 'thinking', thinking}, {type: 'text', text: ''}] : '',
    tool_calls: [
      {
        id: callId,
        type: 'function',
        function: {
          name,
          arguments: JSON.stringify({arguments: argsArray}),
        },
      },
    ],
  };
}

function makeAssistantCompletion(actionObj, thinking) {
  return {
    role: 'assistant',
    content: [
      ...(thinking ? [{type: 'thinking', thinking}] : []),
      {type: 'text', text: '```json\n' + JSON.stringify(actionObj) + '\n```'},
    ],
  };
}

function findOssRepoDir(repoName) {
  for (const root of OSS_CACHE_ROOTS) {
    const cand = path.join(root, repoName);
    if (fs.existsSync(cand) && fs.statSync(cand).isDirectory()) return cand;
  }
  return null;
}

function loadOssJsFiles(repoName, {
  subdirs = null,
  priorityPaths = [],
  includeTests = false,
  includeDocs = false,
  includeBenchmarks = false,
  maxFiles = 320,
  maxFileBytes = 280_000,
} = {}) {
  const base = findOssRepoDir(repoName);
  if (!base) throw new Error(`Cached JS OSS repo not found: ${repoName}`);

  const skipDirs = new Set([
    '.git', 'node_modules', 'dist', 'build', 'coverage', '.nyc_output',
    '.github', '.vscode', 'website',
  ]);
  if (!includeDocs) {
    skipDirs.add('docs');
    skipDirs.add('doc');
    skipDirs.add('examples');
    skipDirs.add('example');
  }
  if (!includeBenchmarks) {
    skipDirs.add('benchmark');
    skipDirs.add('benchmarks');
  }
  if (!includeTests) {
    skipDirs.add('test');
    skipDirs.add('tests');
    skipDirs.add('__tests__');
    skipDirs.add('test262');
    skipDirs.add('test-treeshake');
    skipDirs.add('testbundles');
  }

  const files = {};
  const exts = new Set(['.js', '.mjs', '.cjs', '.ts', '.json']);

  function addFile(fullPath) {
    if (Object.keys(files).length >= maxFiles) return;
    let st;
    try { st = fs.statSync(fullPath); } catch { return; }
    if (!st.isFile() || st.size > maxFileBytes) return;
    const ext = path.extname(fullPath).toLowerCase();
    if (!exts.has(ext)) return;
    if (ext === '.d.ts' || fullPath.endsWith('.d.ts') || fullPath.endsWith('.min.js') || fullPath.endsWith('.min.mjs')) return;
    const rel = path.relative(base, fullPath).split(path.sep).join('/');
    if (rel in files) return;
    try {
      files[rel] = fs.readFileSync(fullPath, 'utf8');
    } catch { /* ignore */ }
  }

  function walk(dirPath) {
    if (Object.keys(files).length >= maxFiles || !fs.existsSync(dirPath)) return;
    const st = fs.statSync(dirPath);
    if (st.isFile()) {
      addFile(dirPath);
      return;
    }
    let entries;
    try { entries = fs.readdirSync(dirPath, {withFileTypes: true}).sort((a, b) => a.name.localeCompare(b.name)); } catch { return; }
    for (const ent of entries) {
      if (Object.keys(files).length >= maxFiles) break;
      if (ent.name.startsWith('.')) continue;
      if (ent.isDirectory()) {
        if (!skipDirs.has(ent.name)) walk(path.join(dirPath, ent.name));
      } else if (ent.isFile()) {
        addFile(path.join(dirPath, ent.name));
      }
    }
  }

  // Always include root package.json if present (for relative imports / package metadata)
  const rootPkg = path.join(base, 'package.json');
  if (fs.existsSync(rootPkg)) addFile(rootPkg);

  for (const pp of priorityPaths) walk(path.join(base, pp));
  if (Array.isArray(subdirs) && subdirs.length) {
    for (const sd of subdirs) walk(path.join(base, sd));
  } else {
    walk(base);
  }
  return files;
}

// ---------------------------------------------------------------------------
// TRACK A — JS/TS Aliasing, Reference Identity & Deep/Shallow Mutation
// ---------------------------------------------------------------------------

async function buildTrackAJsTasks(forbidden) {
  const specs = [];

  const addPair = ({
    slug,
    language = 'js',
    entryFile,
    entry = 'run',
    sharedFiles = {},
    filesA,
    filesB,
    argsA,
    argsB,
    isOss = false,
    ossRepo = null,
    focusTag,
  }) => {
    const family = `w6js-alias:${slug}`;
    const pairId = `w6-trackA-js:${slug}`;
    specs.push({
      id: `w6js-alias-${slug}-a`,
      family,
      pairId,
      variant: 'a',
      language,
      entryFile,
      entry,
      files: {...sharedFiles, ...filesA},
      args: argsA,
      isOss,
      ossRepo,
      focusTag,
    });
    specs.push({
      id: `w6js-alias-${slug}-b`,
      family,
      pairId,
      variant: 'b',
      language,
      entryFile,
      entry,
      files: {...sharedFiles, ...filesB},
      args: argsB,
      isOss,
      ossRepo,
      focusTag,
    });
  };

  // 1. Return aliased sub-object from arguments[0] vs shallow clone
  addPair({
    slug: 'subobj-alias-vs-clone',
    entryFile: 'src/index.js',
    sharedFiles: {
      'src/resolve.js': `export function pickProfile(account, cloneIt) {
  const target = account.settings.theme;
  target.revision += 1;
  return cloneIt ? { ...target } : target;
}
`,
    },
    filesA: {
      'src/index.js': `import { pickProfile } from './resolve.js';
export function run(account) {
  const theme = pickProfile(account, false);
  theme.accent = 'amber';
  return theme;
}
`,
    },
    filesB: {
      'src/index.js': `import { pickProfile } from './resolve.js';
export function run(account) {
  const theme = pickProfile(account, true);
  theme.accent = 'amber';
  return theme;
}
`,
    },
    argsA: [{id: 'acct-1', settings: {theme: {mode: 'dark', accent: 'blue', revision: 3}}}],
    argsB: [{id: 'acct-1', settings: {theme: {mode: 'dark', accent: 'blue', revision: 3}}}],
    focusTag: 'return-subobject-alias',
  });

  // 2. Shared nested reference across two arguments (arguments[0] & arguments[1])
  addPair({
    slug: 'cross-arg-shared-ref',
    entryFile: 'src/sync.js',
    sharedFiles: {
      'src/graph_ops.js': `export function linkQuota(primary, secondary, detach) {
  if (detach) {
    secondary.quota = structuredClone(secondary.quota);
  }
  primary.quota.used += 15;
  primary.quota.tags.push('burst');
  return {
    sameQuotaObj: primary.quota === secondary.quota,
    primaryQuota: primary.quota,
    secondaryQuota: secondary.quota,
  };
}
`,
    },
    filesA: {
      'src/sync.js': `import { linkQuota } from './graph_ops.js';
export function run(a, b) {
  b.quota = a.quota;
  return linkQuota(a, b, false);
}
`,
    },
    filesB: {
      'src/sync.js': `import { linkQuota } from './graph_ops.js';
export function run(a, b) {
  b.quota = a.quota;
  return linkQuota(a, b, true);
}
`,
    },
    argsA: [{name: 'alpha', quota: {used: 10, limit: 100, tags: ['base']}}, {name: 'beta', quota: {used: 0, limit: 50, tags: []}}],
    argsB: [{name: 'alpha', quota: {used: 10, limit: 100, tags: ['base']}}, {name: 'beta', quota: {used: 0, limit: 50, tags: []}}],
    focusTag: 'cross-arg-shared-ref',
  });

  // 3. Shallow spread {...obj} / Object.assign vs structuredClone nested leak
  addPair({
    slug: 'shallow-spread-vs-structured-clone',
    entryFile: 'src/clone_trap.js',
    sharedFiles: {
      'src/copy_util.js': `export function duplicatePolicy(policy, deep) {
  const copy = deep ? structuredClone(policy) : Object.assign({}, policy);
  copy.name = policy.name + '-v2';
  copy.rules.retries += 2;
  copy.rules.headers['x-trace'] = 'on';
  return copy;
}
`,
    },
    filesA: {
      'src/clone_trap.js': `import { duplicatePolicy } from './copy_util.js';
export function run(policy) {
  return duplicatePolicy(policy, false);
}
`,
    },
    filesB: {
      'src/clone_trap.js': `import { duplicatePolicy } from './copy_util.js';
export function run(policy) {
  return duplicatePolicy(policy, true);
}
`,
    },
    argsA: [{name: 'edge', rules: {retries: 1, headers: {accept: 'json'}}}],
    argsB: [{name: 'edge', rules: {retries: 1, headers: {accept: 'json'}}}],
    focusTag: 'shallow-vs-structuredClone',
  });

  // 4. Array spread [...arr] keeping inner object aliases vs deep mapping
  addPair({
    slug: 'array-spread-element-alias',
    entryFile: 'src/main.js',
    sharedFiles: {
      'src/list_ops.js': `export function reorderAndTag(items, deepCopy) {
  const out = deepCopy ? items.map(it => ({ ...it, labels: [...it.labels] })) : [...items];
  out.sort((a, b) => b.score - a.score);
  out[0].labels.push('top');
  return out;
}
`,
    },
    filesA: {
      'src/main.js': `import { reorderAndTag } from './list_ops.js';
export function run(items) {
  return reorderAndTag(items, false);
}
`,
    },
    filesB: {
      'src/main.js': `import { reorderAndTag } from './list_ops.js';
export function run(items) {
  return reorderAndTag(items, true);
}
`,
    },
    argsA: [[{id: 'x1', score: 20, labels: ['a']}, {id: 'x2', score: 50, labels: ['b']}]],
    argsB: [[{id: 'x1', score: 20, labels: ['a']}, {id: 'x2', score: 50, labels: ['b']}]],
    focusTag: 'array-spread-element-alias',
  });

  // 5. In-place Array.splice + push aliasing vs non-mutating slice
  addPair({
    slug: 'inplace-splice-vs-slice',
    entryFile: 'src/queue.js',
    sharedFiles: {
      'src/splice_helper.js': `export function drainWindow(buf, mutateInPlace) {
  const target = mutateInPlace ? buf : buf.slice();
  const dropped = target.splice(0, 2);
  target.push(dropped[0] + dropped[1]);
  return { remaining: target, dropped };
}
`,
    },
    filesA: {
      'src/queue.js': `import { drainWindow } from './splice_helper.js';
export function run(buf) { return drainWindow(buf, true); }
`,
    },
    filesB: {
      'src/queue.js': `import { drainWindow } from './splice_helper.js';
export function run(buf) { return drainWindow(buf, false); }
`,
    },
    argsA: [[4, 9, 15, 22]],
    argsB: [[4, 9, 15, 22]],
    focusTag: 'inplace-array-splice',
  });

  // 6. Map & Set shared value references mutated in-place vs cloned
  addPair({
    slug: 'map-set-alias-mutation',
    entryFile: 'src/registry.js',
    sharedFiles: {
      'src/buckets.js': `export function promoteBucket(mapArg, setArg, cloneEntry) {
  const bucket = mapArg.get('core');
  const out = cloneEntry ? structuredClone(bucket) : bucket;
  out.count += 1;
  out.members.add('admin');
  setArg.add(out);
  return out;
}
`,
    },
    filesA: {
      'src/registry.js': `import { promoteBucket } from './buckets.js';
export function run(registry, activeSet) {
  return promoteBucket(registry, activeSet, false);
}
`,
    },
    filesB: {
      'src/registry.js': `import { promoteBucket } from './buckets.js';
export function run(registry, activeSet) {
  return promoteBucket(registry, activeSet, true);
}
`,
    },
    argsA: [new Map([['core', {count: 2, members: new Set(['ops'])}]]), new Set()],
    argsB: [new Map([['core', {count: 2, members: new Set(['ops'])}]]), new Set()],
    focusTag: 'map-set-alias',
  });

  // 7. Exception thrown mid-mutation (partial state mutation preserved on throw vs validate-first!)
  addPair({
    slug: 'mid-mutation-throw-vs-atomic',
    entryFile: 'src/tx.js',
    sharedFiles: {
      'src/ledger.js': `export function applyBatch(ledger, ops, validateFirst) {
  if (validateFirst) {
    for (const op of ops) {
      if (op.delta < -ledger.balance) throw new RangeError('Insufficient balance');
    }
  }
  for (const op of ops) {
    if (ledger.balance + op.delta < 0) {
      throw new RangeError('Insufficient balance');
    }
    ledger.balance += op.delta;
    ledger.history.push(op.id);
  }
  return ledger;
}
`,
    },
    filesA: {
      'src/tx.js': `import { applyBatch } from './ledger.js';
export function run(ledger, ops) {
  return applyBatch(ledger, ops, false);
}
`,
    },
    filesB: {
      'src/tx.js': `import { applyBatch } from './ledger.js';
export function run(ledger, ops) {
  return applyBatch(ledger, ops, true);
}
`,
    },
    argsA: [{balance: 50, history: ['init']}, [{id: 'op1', delta: 20}, {id: 'op2', delta: -90}]],
    argsB: [{balance: 50, history: ['init']}, [{id: 'op1', delta: 20}, {id: 'op2', delta: -90}]],
    focusTag: 'partial-mutation-on-throw',
  });

  // 8. Second throw mid-mutation: partial nested dict update before TypeError
  addPair({
    slug: 'nested-throw-partial-state',
    entryFile: 'src/patcher.js',
    sharedFiles: {
      'src/validator.js': `export function patchFields(doc, updates, rollbackOnErr) {
  const snap = rollbackOnErr ? structuredClone(doc) : null;
  try {
    for (const [k, v] of Object.entries(updates)) {
      if (k === '__proto__' || typeof v === 'number' && !Number.isFinite(v)) {
        throw new TypeError('Invalid field value for ' + k);
      }
      doc.meta.touched.push(k);
      doc.fields[k] = v;
    }
  } catch (err) {
    if (snap) {
      doc.fields = snap.fields;
      doc.meta.touched = snap.meta.touched;
    }
    throw err;
  }
  return doc;
}
`,
    },
    filesA: {
      'src/patcher.js': `import { patchFields } from './validator.js';
export function run(doc, updates) {
  return patchFields(doc, updates, false);
}
`,
    },
    filesB: {
      'src/patcher.js': `import { patchFields } from './validator.js';
export function run(doc, updates) {
  return patchFields(doc, updates, true);
}
`,
    },
    argsA: [{fields: {a: 1}, meta: {touched: []}}, {b: 2, c: NaN}],
    argsB: [{fields: {a: 1}, meta: {touched: []}}, {b: 2, c: NaN}],
    focusTag: 'throw-partial-vs-rollback',
  });

  // 9. Default mutable module state / shared default object vs fresh factory
  addPair({
    slug: 'default-mutable-config-state',
    entryFile: 'src/app.js',
    sharedFiles: {
      'src/defaults.js': `const SHARED_DEFAULTS = { retries: 2, tags: ['std'], meta: { env: 'dev' } };
export function buildSessionConfig(overrides, isolated) {
  const cfg = isolated ? structuredClone(SHARED_DEFAULTS) : SHARED_DEFAULTS;
  if (overrides.tag) cfg.tags.push(overrides.tag);
  if (overrides.env) cfg.meta.env = overrides.env;
  return cfg;
}
`,
    },
    filesA: {
      'src/app.js': `import { buildSessionConfig } from './defaults.js';
export function run(o1, o2) {
  const first = buildSessionConfig(o1, false);
  const second = buildSessionConfig(o2, false);
  return { sameRef: first === second, first, second };
}
`,
    },
    filesB: {
      'src/app.js': `import { buildSessionConfig } from './defaults.js';
export function run(o1, o2) {
  const first = buildSessionConfig(o1, true);
  const second = buildSessionConfig(o2, true);
  return { sameRef: first === second, first, second };
}
`,
    },
    argsA: [{tag: 'fast', env: 'prod'}, {tag: 'canary'}],
    argsB: [{tag: 'fast', env: 'prod'}, {tag: 'canary'}],
    focusTag: 'default-mutable-state',
  });

  // 10. TypeScript multi-file class/Map index cache alias vs DTO clone
  addPair({
    slug: 'ts-cache-alias-vs-dto',
    language: 'ts',
    entryFile: 'src/service.ts',
    sharedFiles: {
      'src/types.ts': `export interface NodeRecord {
  id: string;
  weight: number;
  neighbors: string[];
}
`,
      'src/store.ts': `import type { NodeRecord } from './types';
export class GraphIndex {
  private byId = new Map<string, NodeRecord>();
  constructor(initial: NodeRecord[]) {
    for (const r of initial) this.byId.set(r.id, r);
  }
  getNode(id: string, copy: boolean): NodeRecord | null {
    const found = this.byId.get(id);
    if (!found) return null;
    return copy ? { ...found, neighbors: [...found.neighbors] } : found;
  }
}
`,
    },
    filesA: {
      'src/service.ts': `import type { NodeRecord } from './types';
import { GraphIndex } from './store';
export function run(nodes: NodeRecord[], targetId: string) {
  const idx = new GraphIndex(nodes);
  const rec = idx.getNode(targetId, false)!;
  rec.weight += 100;
  rec.neighbors.push('z9');
  return { returned: rec, originalSame: rec === nodes[1] };
}
`,
    },
    filesB: {
      'src/service.ts': `import type { NodeRecord } from './types';
import { GraphIndex } from './store';
export function run(nodes: NodeRecord[], targetId: string) {
  const idx = new GraphIndex(nodes);
  const rec = idx.getNode(targetId, true)!;
  rec.weight += 100;
  rec.neighbors.push('z9');
  return { returned: rec, originalSame: rec === nodes[1] };
}
`,
    },
    argsA: [[{id: 'n0', weight: 1, neighbors: ['n1']}, {id: 'n1', weight: 5, neighbors: ['n0']}], 'n1'],
    argsB: [[{id: 'n0', weight: 1, neighbors: ['n1']}, {id: 'n1', weight: 5, neighbors: ['n0']}], 'n1'],
    focusTag: 'ts-cache-alias',
  });

  // 11. TypeScript circular/self-referential parent-child graph aliasing vs detached snapshot
  addPair({
    slug: 'ts-cyclic-ref-aliasing',
    language: 'ts',
    entryFile: 'src/tree.ts',
    sharedFiles: {
      'src/nodes.ts': `export interface TreeNode {
  label: string;
  children: TreeNode[];
  meta: { flags: string[] };
}
export function attachAlias(root: TreeNode, detach: boolean) {
  const child = root.children[0];
  const ref = detach ? structuredClone(child) : child;
  ref.meta.flags.push('visited');
  return ref;
}
`,
    },
    filesA: {
      'src/tree.ts': `import { attachAlias, type TreeNode } from './nodes';
export function run(root: TreeNode) {
  return attachAlias(root, false);
}
`,
    },
    filesB: {
      'src/tree.ts': `import { attachAlias, type TreeNode } from './nodes';
export function run(root: TreeNode) {
  return attachAlias(root, true);
}
`,
    },
    argsA: [{label: 'root', meta: {flags: []}, children: [{label: 'leaf', meta: {flags: ['init']}, children: []}]}],
    argsB: [{label: 'root', meta: {flags: []}, children: [{label: 'leaf', meta: {flags: ['init']}, children: []}]}],
    focusTag: 'ts-nested-alias',
  });

  // 12. TypeScript shallow merge trap (nested array inside Map value)
  addPair({
    slug: 'ts-shallow-merge-map',
    language: 'ts',
    entryFile: 'src/merge.ts',
    sharedFiles: {
      'src/codec.ts': `export function mergeOverlay(
  base: Record<string, { items: number[]; flag: boolean }>,
  overlay: Record<string, { items: number[]; flag: boolean }>,
  deep: boolean,
) {
  const result: Record<string, { items: number[]; flag: boolean }> = {};
  for (const k of Object.keys(base)) {
    result[k] = deep ? structuredClone(base[k]) : { ...base[k] };
  }
  for (const k of Object.keys(overlay)) {
    if (result[k]) {
      result[k].items.push(...overlay[k].items);
      result[k].flag = overlay[k].flag;
    } else {
      result[k] = deep ? structuredClone(overlay[k]) : overlay[k];
    }
  }
  return result;
}
`,
    },
    filesA: {
      'src/merge.ts': `import { mergeOverlay } from './codec';
export function run(base: any, overlay: any) { return mergeOverlay(base, overlay, false); }
`,
    },
    filesB: {
      'src/merge.ts': `import { mergeOverlay } from './codec';
export function run(base: any, overlay: any) { return mergeOverlay(base, overlay, true); }
`,
    },
    argsA: [{a: {items: [1, 2], flag: false}}, {a: {items: [3], flag: true}, b: {items: [9], flag: true}}],
    argsB: [{a: {items: [1, 2], flag: false}}, {a: {items: [3], flag: true}, b: {items: [9], flag: true}}],
    focusTag: 'ts-shallow-merge-alias',
  });

  // 13. Double-alias in returned array [x, x] vs [x, clone(x)]
  addPair({
    slug: 'tuple-aliased-elements',
    entryFile: 'src/pair.js',
    sharedFiles: {
      'src/dup.js': `export function makePair(seed, cloneSecond) {
  const first = seed.payload;
  const second = cloneSecond ? { ...first, nested: [...first.nested] } : first;
  second.nested.push(99);
  return [first, second];
}
`,
    },
    filesA: {
      'src/pair.js': `import { makePair } from './dup.js';
export function run(seed) { return makePair(seed, false); }
`,
    },
    filesB: {
      'src/pair.js': `import { makePair } from './dup.js';
export function run(seed) { return makePair(seed, true); }
`,
    },
    argsA: [{payload: {tag: 'p', nested: [1, 2]}}],
    argsB: [{payload: {tag: 'p', nested: [1, 2]}}],
    focusTag: 'tuple-alias',
  });

  // 14. In-place nested sort vs copied sort returning aliased items
  addPair({
    slug: 'sort-alias-vs-copy',
    entryFile: 'src/rank.js',
    sharedFiles: {
      'src/sorter.js': `export function topItem(board, sortInPlace) {
  const arr = sortInPlace ? board.entries : board.entries.slice();
  arr.sort((a, b) => b.pts - a.pts);
  arr[0].rank = 1;
  return { winner: arr[0], entriesLen: arr.length };
}
`,
    },
    filesA: {
      'src/rank.js': `import { topItem } from './sorter.js';
export function run(board) { return topItem(board, true); }
`,
    },
    filesB: {
      'src/rank.js': `import { topItem } from './sorter.js';
export function run(board) { return topItem(board, false); }
`,
    },
    argsA: [{entries: [{name: 'a', pts: 10, rank: 0}, {name: 'b', pts: 30, rank: 0}]}],
    argsB: [{entries: [{name: 'a', pts: 10, rank: 0}, {name: 'b', pts: 30, rank: 0}]}],
    focusTag: 'inplace-sort-alias',
  });

  // 15. TypeScript throw mid-Map mutation vs staged Map commit
  addPair({
    slug: 'ts-map-throw-partial',
    language: 'ts',
    entryFile: 'src/apply.ts',
    sharedFiles: {
      'src/staging.ts': `export function applyCounters(store: Map<string, { v: number }>, deltas: Array<[string, number]>, staged: boolean) {
  if (staged) {
    for (const [k] of deltas) {
      if (!store.has(k)) throw new Error('Missing key: ' + k);
    }
  }
  for (const [k, d] of deltas) {
    const cell = store.get(k);
    if (!cell) throw new Error('Missing key: ' + k);
    cell.v += d;
  }
  return store;
}
`,
    },
    filesA: {
      'src/apply.ts': `import { applyCounters } from './staging';
export function run(store: Map<string, { v: number }>, deltas: Array<[string, number]>) {
  return applyCounters(store, deltas, false);
}
`,
    },
    filesB: {
      'src/apply.ts': `import { applyCounters } from './staging';
export function run(store: Map<string, { v: number }>, deltas: Array<[string, number]>) {
  return applyCounters(store, deltas, true);
}
`,
    },
    argsA: [new Map([['hits', {v: 5}]]), [['hits', 3], ['missing', 1]]],
    argsB: [new Map([['hits', {v: 5}]]), [['hits', 3], ['missing', 1]]],
    focusTag: 'ts-map-partial-throw',
  });

  // 16. Real OSS: lukeed__klona (deep clone vs reference return)
  const klonaDir = findOssRepoDir('lukeed__klona');
  if (klonaDir) {
    const klonaSrc = loadOssJsFiles('lukeed__klona', {subdirs: ['src'], maxFiles: 30});
    if (klonaSrc['src/index.js']) {
      addPair({
        slug: 'oss-klona-deep-vs-shallow',
        entryFile: 'w6_entry.js',
        sharedFiles: klonaSrc,
        filesA: {
          'w6_entry.js': `import { klona } from './src/index.js';
export function run(state) {
  const snap = klona(state);
  snap.nested.items.push('cloned');
  return { sameNested: snap.nested === state.nested, snapNested: snap.nested };
}
`,
        },
        filesB: {
          'w6_entry.js': `export function run(state) {
  const snap = { ...state };
  snap.nested.items.push('shallow');
  return { sameNested: snap.nested === state.nested, snapNested: snap.nested };
}
`,
        },
        argsA: [{id: 1, nested: {items: ['orig'], meta: {v: 1}}}],
        argsB: [{id: 1, nested: {items: ['orig'], meta: {v: 1}}}],
        isOss: true,
        ossRepo: 'lukeed__klona',
        focusTag: 'oss-klona-vs-spread',
      });
    }
  }

  // 17. Real OSS: lukeed__dset (in-place deep nested mutation vs cloned)
  const dsetDir = findOssRepoDir('lukeed__dset');
  if (dsetDir) {
    const dsetSrc = loadOssJsFiles('lukeed__dset', {subdirs: ['src'], maxFiles: 30});
    if (dsetSrc['src/index.js']) {
      addPair({
        slug: 'oss-dset-inplace-vs-clone',
        entryFile: 'w6_entry.js',
        sharedFiles: dsetSrc,
        filesA: {
          'w6_entry.js': `import { dset } from './src/index.js';
export function run(obj, val) {
  const sub = obj.cfg;
  dset(obj, 'cfg.limits.max', val);
  return sub;
}
`,
        },
        filesB: {
          'w6_entry.js': `import { dset } from './src/index.js';
export function run(obj, val) {
  const copy = structuredClone(obj);
  dset(copy, 'cfg.limits.max', val);
  return copy.cfg;
}
`,
        },
        argsA: [{cfg: {limits: {max: 10}, mode: 'strict'}} , 99],
        argsB: [{cfg: {limits: {max: 10}, mode: 'strict'}} , 99],
        isOss: true,
        ossRepo: 'lukeed__dset',
        focusTag: 'oss-dset-alias',
      });
    }
  }

  // 18. Real OSS: Starcounter-Jack__JSON-Patch (in-place patch vs non-mutating)
  const jpDir = findOssRepoDir('Starcounter-Jack__JSON-Patch');
  if (jpDir) {
    const jpFiles = loadOssJsFiles('Starcounter-Jack__JSON-Patch', {subdirs: ['src'], maxFiles: 40});
    if (jpFiles['src/core.ts']) {
      addPair({
        slug: 'oss-json-patch-mutate-flag',
        language: 'ts',
        entryFile: 'w6_entry.ts',
        sharedFiles: jpFiles,
        filesA: {
          'w6_entry.ts': `import { applyPatch } from './src/core';
export function run(doc: any, ops: any[]) {
  const res = applyPatch(doc, ops, false, true);
  return { docRef: res.newDocument, same: res.newDocument === doc };
}
`,
        },
        filesB: {
          'w6_entry.ts': `import { applyPatch } from './src/core';
export function run(doc: any, ops: any[]) {
  const res = applyPatch(doc, ops, false, false);
  return { docRef: res.newDocument, same: res.newDocument === doc };
}
`,
        },
        argsA: [{user: {name: 'Ada', roles: ['dev']}}, [{op: 'add', path: '/user/roles/-', value: 'admin'}]],
        argsB: [{user: {name: 'Ada', roles: ['dev']}}, [{op: 'add', path: '/user/roles/-', value: 'admin'}]],
        isOss: true,
        ossRepo: 'Starcounter-Jack__JSON-Patch',
        focusTag: 'oss-json-patch-mutate-document',
      });
    }
  }

  // 19. Real OSS: AsyncBanana__microdiff (diffing shared vs mutated object references)
  const mdDir = findOssRepoDir('AsyncBanana__microdiff');
  if (mdDir) {
    const mdFiles = loadOssJsFiles('AsyncBanana__microdiff', {maxFiles: 25});
    const entryMod = mdFiles['index.ts'] ? './index' : null;
    if (entryMod) {
      addPair({
        slug: 'oss-microdiff-aliased-vs-cloned',
        language: 'ts',
        entryFile: 'w6_entry.ts',
        sharedFiles: mdFiles,
        filesA: {
          'w6_entry.ts': `import diff from '${entryMod}';
export function run(a: any) {
  const b = a;
  b.nested.count += 1;
  return { changes: diff(a, b), same: a.nested === b.nested };
}
`,
        },
        filesB: {
          'w6_entry.ts': `import diff from '${entryMod}';
export function run(a: any) {
  const b = structuredClone(a);
  b.nested.count += 1;
  return { changes: diff(a, b), same: a.nested === b.nested };
}
`,
        },
        argsA: [{nested: {count: 4, tags: ['v1']}}],
        argsB: [{nested: {count: 4, tags: ['v1']}}],
        isOss: true,
        ossRepo: 'AsyncBanana__microdiff',
        focusTag: 'oss-microdiff-alias',
      });
    }
  }

  // 20. Real OSS: tnfe__limu (structural sharing copy-on-write vs direct mutate)
  const limuDir = findOssRepoDir('tnfe__limu');
  if (limuDir) {
    const limuFiles = loadOssJsFiles('tnfe__limu', {subdirs: ['src'], maxFiles: 60});
    if (limuFiles['src/index.ts']) {
      addPair({
        slug: 'oss-limu-cow-vs-mutate',
        language: 'ts',
        entryFile: 'w6_entry.ts',
        sharedFiles: limuFiles,
        filesA: {
          'w6_entry.ts': `import { produce } from './src/index';
export function run(base: any) {
  const next = produce(base, (draft: any) => {
    draft.a.x = 99;
  });
  return { sameA: next.a === base.a, sameB: next.b === base.b, nextB: next.b };
}
`,
        },
        filesB: {
          'w6_entry.ts': `export function run(base: any) {
  base.a.x = 99;
  return { sameA: true, sameB: true, nextB: base.b };
}
`,
        },
        argsA: [{a: {x: 1}, b: {y: 2}}],
        argsB: [{a: {x: 1}, b: {y: 2}}],
        isOss: true,
        ossRepo: 'tnfe__limu',
        focusTag: 'oss-limu-structural-sharing',
      });
    }
  }

  const rows = [];
  for (const sp of specs) {
    try {
      const task = {
        id: sp.id,
        family: sp.family,
        language: sp.language,
        files: sp.files,
        entryFile: sp.entryFile,
        entry: sp.entry,
        initialLoadedFiles: [sp.entryFile],
        args: encodeReadable(sp.args),
        executionMode: 'native',
        fixture: {calls: []},
        randomSeed: 17,
        timeoutMs: 30_000,
        tier: 4,
        features: ['aliasing', 'reference-identity', 'mutation', ...(sp.language === 'ts' ? ['typescript'] : []), ...(sp.isOss ? ['oss'] : [])],
        metadata: {
          wave: 'wave6',
          track: 'track_a_aliasing',
          focusTag: sp.focusTag,
          ...(sp.ossRepo ? {ossRepo: sp.ossRepo} : {}),
        },
      };
      const exported = await exportTinkerExample(task, {
        traceFormat: 'compact',
        reasoningChannel: 'thinking',
      });
      if (!exported.metadata?.traceAudit?.replayVerified) {
        throw new Error(`${sp.id}: traceAudit.replayVerified is false`);
      }
      await replayLiveSessionTwice(exported.task, exported.messages);
      const {total, maxTurn, initPrompt} = episodeTokenStats(exported.messages);
      if (total > MAX_CONTEXT_TOKENS_EST || maxTurn > MAX_TURN_TOKENS_EST || initPrompt > MAX_INIT_PROMPT_TOKENS_EST) {
        throw new Error(`${sp.id}: token budget exceeded (tot=${total}, init=${initPrompt}, maxTurn=${maxTurn})`);
      }
      const row = {
        schema: TINKER_EXECUTION_SCHEMA,
        id: exported.id,
        task_id: exported.id,
        family: exported.family,
        sourceHash: exported.sourceHash,
        split_component: `w6js-alias:${sp.family}`,
        split: 'train',
        pair_id: sp.pairId,
        task: exported.task,
        messages: exported.messages,
        metadata: {
          ...exported.metadata,
          wave: 'wave6',
          track: 'track_a_aliasing',
          language: sp.language,
          variant: sp.variant,
          focusTag: sp.focusTag,
          ...(sp.ossRepo ? {ossRepo: sp.ossRepo} : {}),
          replayVerified2x: true,
          initialPromptTokensEst: initPrompt,
          totalContextTokensEst: total,
          maxTurnTokensEst: maxTurn,
        },
      };
      assertRowSafe(row, forbidden);
      if (!isPreexportedRow(row)) throw new Error(`${sp.id}: failed isPreexportedRow`);
      rows.push(row);
      console.log(`  [Track A JS OK] ${row.id} (${sp.language}, totEst=${total}, focus=${sp.focusTag})`);
    } catch (err) {
      console.error(`  [Track A JS SKIP] ${sp.id}: ${err.message}`);
    }
  }
  return rows;
}

// ---------------------------------------------------------------------------
// TRACK B — Expanded Browser/DOM Multi-File 24K-52K SPAs
// ---------------------------------------------------------------------------

async function recordMultiFileBrowserFixture({
  files,
  entryFile,
  entry = 'run',
  initialLoadedFiles = [entryFile],
  args = [],
  initialHtml = DEFAULT_BROWSER_HTML,
  initialUrl = DEFAULT_BROWSER_URL,
  storage = {},
  dialogs = {},
  http = null,
  now = [],
}) {
  const localMap = new Map(Object.entries(storage.local ?? {}));
  const sessionMap = new Map(Object.entries(storage.session ?? {}));
  const confirms = Array.isArray(dialogs.confirm) ? [...dialogs.confirm] : [];
  const prompts = Array.isArray(dialogs.prompt) ? [...dialogs.prompt] : [];
  const timestamps = Array.isArray(now) ? [...now] : [];
  let nowIdx = 0;
  let confirmIdx = 0;
  let promptIdx = 0;
  let httpIdx = 0;
  const calls = [];
  const getMap = area => (area === 'session' ? sessionMap : localMap);

  const browserInvoke = (op, rawArgs) => {
    const opArgs = Array.from(rawArgs ?? []);
    let result = null;
    if (op === 'browser.storageGet') {
      const [area, key] = opArgs;
      result = getMap(area).has(key) ? getMap(area).get(key) : null;
    } else if (op === 'browser.storageSet') {
      const [area, key, val] = opArgs;
      getMap(area).set(key, String(val));
      result = null;
    } else if (op === 'browser.storageRemove') {
      const [area, key] = opArgs;
      getMap(area).delete(key);
      result = null;
    } else if (op === 'browser.storageClear') {
      const [area] = opArgs;
      getMap(area).clear();
      result = null;
    } else if (op === 'browser.alert') {
      result = null;
    } else if (op === 'browser.confirm') {
      result = confirmIdx < confirms.length ? Boolean(confirms[confirmIdx++]) : true;
    } else if (op === 'browser.prompt') {
      const def = opArgs[1] ?? '';
      result = promptIdx < prompts.length ? prompts[promptIdx++] : def;
    }
    calls.push({
      operation: op,
      arguments: encodeReadable(opArgs),
      status: 'fulfilled',
      result: encodeReadable(result),
    });
    return result;
  };

  const platformFetch = async (reqInput, reqInit) => {
    const norm = normalizeFetchRequest(reqInput, reqInit);
    const [url, method, headers, body] = norm;
    let outcome;
    if (typeof http === 'function') {
      outcome = await http({url, method, headers, body, index: httpIdx++});
    } else if (Array.isArray(http)) {
      outcome = http[httpIdx++] ?? {status: 200, statusText: 'OK', url, headers: {'content-type': 'application/json'}, body: '{}'};
    } else {
      outcome = {status: 200, statusText: 'OK', url, headers: {'content-type': 'application/json'}, body: '{}'};
    }
    if (outcome?.reject) {
      const errObj = {name: outcome.name ?? 'TypeError', message: outcome.message ?? 'Network request failed'};
      calls.push({
        operation: 'http.request',
        arguments: encodeReadable(norm),
        status: 'rejected',
        result: encodeReadable(errObj),
      });
      throw errObj;
    }
    const payload = {
      status: outcome.status ?? 200,
      statusText: outcome.statusText ?? 'OK',
      url: outcome.url ?? url,
      headers: outcome.headers ?? {'content-type': 'application/json'},
      body: typeof outcome.body === 'string' ? outcome.body : JSON.stringify(outcome.body ?? {}),
    };
    calls.push({
      operation: 'http.request',
      arguments: encodeReadable(norm),
      status: 'fulfilled',
      result: encodeReadable(payload),
    });
    return payload;
  };

  const consoleObj = Object.fromEntries(['log', 'info', 'warn', 'error'].map(level => [
    level,
    (...cArgs) => {
      calls.push({
        operation: 'platform.console.' + level,
        arguments: encodeReadable(cArgs),
        status: 'fulfilled',
        result: encodeReadable(null),
      });
    },
  ]));

  const context = vm.createContext({
    URL, URLSearchParams, TextEncoder, TextDecoder, atob, btoa, structuredClone, Buffer,
    __platformFetch: platformFetch,
    __browserInvoke: browserInvoke,
    __browserInitialHtml: initialHtml,
    __browserInitialUrl: initialUrl,
    __recDateNow: () => {
      const val = nowIdx < timestamps.length ? timestamps[nowIdx++] : 1735000000000 + nowIdx * 1000;
      calls.push({
        operation: 'platform.dateNow',
        arguments: [],
        status: 'fulfilled',
        result: encodeReadable(val),
      });
      return val;
    },
    console: consoleObj,
    queueMicrotask: cb => queueMicrotask(cb),
  }, {codeGeneration: {strings: false, wasm: false}});

  new vm.Script(VM_FETCH_RUNTIME_SCRIPT).runInContext(context, {timeout: 5000});
  new vm.Script('Date.now = __recDateNow;').runInContext(context, {timeout: 1000});
  new vm.Script(`(function(){let state=17>>>0;
    Math.random=function(){state=(Math.imul(state,1664525)+1013904223)>>>0;return state/4294967296;};})()`)
    .runInContext(context, {timeout: 1000});
  new vm.Script(VM_BROWSER_DOM_RUNTIME_SCRIPT).runInContext(context, {timeout: 5000});

  const res = await executeVirtualCodebaseInContext({
    context,
    files,
    entryFile,
    entry,
    initialLoadedFiles,
    args: structuredClone(args),
    timeoutMs: 12000,
    traceMode: false,
    onCodeLoadEvent() {},
    setTraceActive() {},
  });
  if (res.kind === 'throw') {
    throw new Error(`Browser fixture guest threw: ${res.value?.message ?? String(res.value)}`);
  }
  return {calls, value: res.value};
}

const W6_DISTRACTOR_MODULES = [
  ['ui/telemetryBanner', 'TelemetryBanner', ['formatEventBadge', 'computeLatencyBucket', 'renderTelemetryStrip']],
  ['ui/hotkeyLegend', 'HotkeyLegend', ['parseShortcutSpec', 'groupBindingsByPane', 'renderShortcutDialog']],
  ['ui/filterDrawer', 'FilterDrawer', ['normalizeFilterChips', 'serializeQueryPreset', 'renderFilterControls']],
  ['ui/exportPanel', 'ExportPanel', ['buildExportManifest', 'encodeTsvRows', 'estimatePayloadKilobytes']],
  ['ui/auditSidebar', 'AuditSidebar', ['formatActorBadge', 'sortTimelineDesc', 'renderTimelineItems']],
  ['ui/pagerBar', 'PagerBar', ['computeWindowSlice', 'clampPageNumber', 'renderPageSummary']],
  ['ui/toastStack', 'ToastStack', ['enqueueToastNotice', 'dedupeToastKeys', 'renderToastQueue']],
  ['ui/columnChooser', 'ColumnChooser', ['toggleColumnVisibility', 'computeColumnOrder', 'renderColumnList']],
  ['ui/emptyCard', 'EmptyCard', ['pickPlaceholderCopy', 'buildResetAction', 'renderEmptySurface']],
  ['ui/diffPreview', 'DiffPreview', ['computeFieldDelta', 'summarizePatchKeys', 'renderDeltaRows']],
  ['services/backoff', 'BackoffPolicy', ['nextRetryDelayMs', 'shouldRetryStatus', 'summarizeBudget']],
  ['services/rbac', 'RbacGuard', ['expandCapabilitySet', 'checkScopeAccess', 'describeDenyCause']],
  ['services/csvExport', 'CsvExporter', ['escapeCsvField', 'formatCsvHeader', 'serializeCsvDocument']],
  ['services/metrics', 'MetricsCollector', ['recordHistogramSample', 'computePercentile95', 'flushBatchPayload']],
  ['services/searcher', 'LocalSearch', ['tokenizeQueryText', 'scoreTitleMatch', 'highlightMatchedTerms']],
  ['services/schemaCheck', 'SchemaChecker', ['validateFieldShapes', 'collectTypeMismatches', 'buildErrorSummary']],
  ['utils/dateFmt', 'DateFormatter', ['formatIsoDate', 'computeAgeMinutes', 'formatDurationLabel']],
  ['utils/colorTokens', 'ColorTokens', ['resolveStatusTone', 'pickContrastText', 'buildBadgeClasses']],
  ['utils/a11yFocus', 'A11yFocus', ['buildAriaAnnouncement', 'computeTabIndexOrder', 'describeRegionRole']],
  ['utils/domSanitize', 'DomSanitize', ['stripUnsafeTags', 'normalizeWhitespace', 'escapeHtmlEntities']],
];

function buildW6Distractors(domainSlug, count, ext = 'js') {
  const isTs = ext === 'ts';
  const files = {};
  for (let i = 0; i < count; i++) {
    const [basePath, cls, fns] = W6_DISTRACTOR_MODULES[i % W6_DISTRACTOR_MODULES.length];
    const wave = Math.floor(i / W6_DISTRACTOR_MODULES.length);
    const relPath = wave === 0 ? `src/${basePath}.${ext}` : `src/${basePath}V${wave + 1}.${ext}`;
    const suffix = wave === 0 ? '' : `V${wave + 1}`;
    const lines = [
      `// Distractor module for ${domainSlug} (${relPath})`,
      `export const ${cls.toUpperCase()}${suffix}_META = {`,
      `  domain: ${JSON.stringify(domainSlug)},`,
      `  slot: ${i},`,
      `  version: ${wave + 1},`,
      `  capabilities: ['read', 'filter', 'sort', 'export'],`,
      `  thresholds: { warnMs: ${200 + i * 15}, critMs: ${800 + i * 30}, maxRows: ${50 + i * 5} },`,
      `};`,
      '',
    ];
    for (const fn of fns) {
      lines.push(
        `export function ${fn}${suffix}(payload${isTs ? ': Record<string, unknown>' : ''}, opts${isTs ? ': Record<string, unknown>' : ''} = {}) {`,
        `  const src = payload && typeof payload === 'object' ? payload : { raw: payload };`,
        `  const keys = Object.keys(src).sort();`,
        `  const rows = [];`,
        `  for (let idx = 0; idx < keys.length; idx++) {`,
        `    const k = keys[idx];`,
        `    rows.push({ idx, key: k, text: String(src[k]), len: String(src[k]).length });`,
        `  }`,
        `  const digest = rows.map(r => r.key + ':' + r.text).join(';');`,
        `  return { domain: ${JSON.stringify(domainSlug)}, op: ${JSON.stringify(fn + suffix)}, count: keys.length, digest, rows, flags: Object.keys(opts) };`,
        `}`,
        '',
      );
    }
    files[relPath] = lines.join('\n');
  }
  return files;
}

function buildW6BrowserSpa({
  slug,
  title,
  entityName,
  apiBase,
  storagePrefix,
  statuses,
  priorities,
  categories,
  confirmPrompt,
  useTypeScript = false,
  distractorCount = 30,
  largeComponents = true,
  padExtra = 0,
}) {
  const ext = useTypeScript ? 'ts' : 'js';
  const T = ann => (useTypeScript ? ann : '');
  const files = buildW6Distractors(slug, distractorCount, ext);

  if (useTypeScript) {
    files['src/types.ts'] = `export interface ${entityName}Item {
  id: string;
  label: string;
  status: string;
  priority: string;
  category: string;
  score: number;
}

export interface SubmissionInput {
  operator: string;
  filterStatus: string;
  draftHtml: string;
  overridePriority?: string;
  notes?: string;
  expectedRevision: number;
}
`;
  }

  files[`src/config.${ext}`] = `export const APP_SLUG = ${JSON.stringify(slug)};
export const API_BASE = ${JSON.stringify(apiBase)};
export const STORAGE_PREFIX = ${JSON.stringify(storagePrefix)};
export const STATUSES = ${JSON.stringify(statuses)};
export const PRIORITIES = ${JSON.stringify(priorities)};
export const CATEGORIES = ${JSON.stringify(categories)};
export const CONFIRM_PROMPT = ${JSON.stringify(confirmPrompt)};
export const LIMITS = { minLabelLen: 4, maxLabelLen: 64, minScore: 10, maxScore: 1000 };
`;

  // Long component 1 (~210-248 lines): FormData + disabled fieldset + validation + confirm AFTER line 60!
  const padCount = largeComponents ? 155 + padExtra : 6;
  const padComments1 = Array.from({length: padCount}, (_, i) =>
    `  // form-policy-rule-${i + 1}: enforce deterministic field normalization and schema invariants for ${slug}`
  ).join('\n');
  files[`src/formController.${ext}`] = `import { LIMITS, PRIORITIES, STATUSES, CONFIRM_PROMPT } from './config.${ext}';

export function extractFormPayload(formEl${T(': any')}) {
  const fd = new FormData(formEl);
  const title = String(fd.get('title') ?? '').trim();
  const category = String(fd.get('category') ?? '').trim();
  const priority = String(fd.get('priority') ?? PRIORITIES[1]).trim();
  const tags = fd.getAll('tags').map(v => String(v));
  const expedite = fd.has('expedite');
  const scoreRaw = Number(fd.get('score') ?? 0);
  const secretDisabled = fd.get('lockedToken');
  return {
    title,
    category,
    priority,
    tags,
    expedite,
    score: Number.isFinite(scoreRaw) ? scoreRaw : 0,
    lockedFieldSkipped: secretDisabled === null,
    entryCount: Array.from(fd.entries()).length,
  };
}

export function normalizeSubmissionNotes(raw${T(': string')}) {
  const cleaned = String(raw ?? '').replace(/\\s+/g, ' ').trim();
  return cleaned.slice(0, 120);
}

export function scorePriorityWeight(priority${T(': string')}, expedite${T(': boolean')}) {
  const idx = PRIORITIES.indexOf(priority);
  const base = idx >= 0 ? (PRIORITIES.length - idx) * 25 : 25;
  return expedite ? base + 40 : base;
}

export function validateAndConfirmSubmission(formEl${T(': any')}, overridePriority${T(': string | undefined')}, notes${T(': string | undefined')}) {
  const parsed = extractFormPayload(formEl);
  if (overridePriority && PRIORITIES.includes(overridePriority)) {
    parsed.priority = overridePriority;
  }
  const errors${T(': string[]')} = [];
  if (parsed.title.length < LIMITS.minLabelLen || parsed.title.length > LIMITS.maxLabelLen) {
    errors.push('invalid-title-length');
  }
  if (parsed.score < LIMITS.minScore || parsed.score > LIMITS.maxScore) {
    errors.push('score-out-of-range');
  }
  if (!parsed.category) {
    errors.push('missing-category');
  }
${padComments1}
  // Critical lines AFTER line 60: log validation outcome, compute weight, and ask confirm()!
  const weight = scorePriorityWeight(parsed.priority, parsed.expedite);
  const noteSummary = normalizeSubmissionNotes(notes ?? '');
  if (errors.length > 0) {
    console.warn('form-validation-failed', errors.join(','));
    return { valid: false, confirmed: false, errors, payload: parsed, weight, noteSummary, status: STATUSES[0] };
  }
  const approved = confirm(CONFIRM_PROMPT + ' [' + parsed.title + ']');
  if (!approved) {
    console.warn('operator-declined-submit', parsed.title);
    return { valid: true, confirmed: false, errors: [], payload: parsed, weight, noteSummary, status: STATUSES[0] };
  }
  console.info('operator-confirmed-submit', parsed.title, weight);
  return { valid: true, confirmed: true, errors: [], payload: parsed, weight, noteSummary, status: STATUSES[1] ?? STATUSES[0] };
}
`;

  // Long component 2 (~185-235 lines): Storage sync + DOMParser + Date.now() AFTER line 60!
  const padComments2 = Array.from({length: padCount}, (_, i) =>
    `  // storage-sync-invariant-${i + 1}: preserve causal storageGet/Date.now/storageSet order for ${slug}`
  ).join('\n');
  files[`src/storageSync.${ext}`] = `import { STORAGE_PREFIX } from './config.${ext}';

export function parseRemoteSnippet(htmlSnippet${T(': string')}) {
  const parser = new DOMParser();
  const parsedDoc = parser.parseFromString(htmlSnippet, 'text/html');
  const rows = parsedDoc.querySelectorAll('[data-remote-id]');
  const items${T(': Array<{ id: string; badge: string; score: number }>')} = [];
  for (const row of rows) {
    items.push({
      id: row.getAttribute('data-remote-id') || '',
      badge: (row.getAttribute('data-badge') || 'sync').trim(),
      score: Number(row.getAttribute('data-score') || '0'),
    });
  }
  const headline = parsedDoc.querySelector('h3')?.textContent?.trim() || 'none';
  return { headline, count: items.length, items };
}

export function buildStorageEnvelope(operator${T(': string')}, filterStatus${T(': string')}, itemCount${T(': number')}, timestampMs${T(': number')}) {
  return {
    operator,
    filterStatus,
    itemCount,
    syncedAt: timestampMs,
    schema: 'w6-cache/1',
  };
}

export function mergeWithCachedView(cachedRaw${T(': string | null')}, fallbackFilter${T(': string')}) {
  if (!cachedRaw) {
    return { cacheHit: false, activeFilter: fallbackFilter, previousSyncAt: 0 };
  }
  try {
    const parsed = JSON.parse(cachedRaw);
    return {
      cacheHit: true,
      activeFilter: typeof parsed.filterStatus === 'string' ? parsed.filterStatus : fallbackFilter,
      previousSyncAt: Number(parsed.syncedAt || 0),
    };
  } catch {
    return { cacheHit: false, activeFilter: fallbackFilter, previousSyncAt: 0 };
  }
}

export function loadAndPersistSessionPrefs(operator${T(': string')}, fallbackFilter${T(': string')}, htmlSnippet${T(': string')}) {
  const parsedRemote = parseRemoteSnippet(htmlSnippet);
  const role = sessionStorage.getItem(STORAGE_PREFIX + ':role') || 'reviewer';
${padComments2}
  // Critical external calls AFTER line 60: localStorage.getItem, Date.now(), localStorage.setItem!
  const cachedRaw = localStorage.getItem(STORAGE_PREFIX + ':viewCache');
  const merged = mergeWithCachedView(cachedRaw, fallbackFilter);
  const nowMs = Date.now();
  const envelope = buildStorageEnvelope(operator, merged.activeFilter, parsedRemote.count, nowMs);
  localStorage.setItem(STORAGE_PREFIX + ':lastEnvelope', JSON.stringify(envelope));
  return {
    role,
    cacheHit: merged.cacheHit,
    activeFilter: merged.activeFilter,
    previousSyncAt: merged.previousSyncAt,
    nowMs,
    parsedRemote,
  };
}
`;

  // Long component 3 (~185-235 lines): DOM inspection with getBoundingClientRect, getComputedStyle, MutationObserver, rAF, queueMicrotask!
  const padComments3 = Array.from({length: padCount}, (_, i) =>
    `  // layout-observer-step-${i + 1}: track DOM mutation records and computed visibility for ${slug}`
  ).join('\n');
  files[`src/domInspector.${ext}`] = `export function measurePanelGeometry(panelEl${T(': any')}) {
  if (!panelEl) return { visible: false, display: 'none', width: 0, height: 0 };
  const style = getComputedStyle(panelEl);
  const rect = panelEl.getBoundingClientRect();
  const visible = style.display !== 'none' && !panelEl.hidden;
  return {
    visible,
    display: style.display,
    visibility: style.visibility,
    width: rect.width,
    height: rect.height,
  };
}

export function renderStatusBadge(containerEl${T(': any')}, label${T(': string')}, statusText${T(': string')}) {
  const card = document.createElement('div');
  card.className = 'w6-entry-card';
  card.setAttribute('data-status', statusText);
  card.textContent = label;
  containerEl.appendChild(card);
  containerEl.setAttribute('data-last-action', statusText);
  return card;
}

export async function observeAndMeasureMount(containerEl${T(': any')}, bannerEl${T(': any')}, label${T(': string')}, statusText${T(': string')}) {
  const events${T(': Array<{ type: string; attr: string | null; oldVal: string | null; added: number }>')} = [];
  const observer = new MutationObserver(records => {
    for (const rec of records) {
      events.push({
        type: rec.type,
        attr: rec.attributeName,
        oldVal: rec.oldValue,
        added: rec.addedNodes.length,
      });
    }
  });
  observer.observe(containerEl, {
    childList: true,
    attributes: true,
    attributeOldValue: true,
    subtree: false,
  });
${padComments3}
  // Critical layout & microtask/rAF steps AFTER line 60
  const card = renderStatusBadge(containerEl, label, statusText);
  await new Promise${T('<void>')}(resolve => queueMicrotask(() => resolve()));
  const frameTime = await new Promise${T('<number>')}(resolve => requestAnimationFrame(ts => resolve(ts)));
  observer.disconnect();
  const panelGeom = measurePanelGeometry(bannerEl);
  const cardGeom = measurePanelGeometry(card);
  return {
    observerEvents: events,
    frameTime,
    panelGeom,
    cardDisplay: cardGeom.display,
    containerCount: containerEl.children.length,
  };
}
`;

  // Long component 4 (~180-230 lines): API commit / rollback + localStorage final checkpoint AFTER line 60!
  const padComments4 = Array.from({length: padCount}, (_, i) =>
    `  // api-commit-guard-${i + 1}: verify status code and rollback DOM banner on error for ${slug}`
  ).join('\n');
  files[`src/apiCommit.${ext}`] = `import { API_BASE, STORAGE_PREFIX } from './config.${ext}';

export function buildCommitRequestBody(submission${T(': any')}, syncInfo${T(': any')}, expectedRevision${T(': number')}) {
  return {
    title: submission.payload.title,
    category: submission.payload.category,
    priority: submission.payload.priority,
    weight: submission.weight,
    operator: syncInfo.role,
    syncedAt: syncInfo.nowMs,
    remoteCount: syncInfo.parsedRemote.count,
    expectedRevision,
  };
}

export function applyBannerRollback(bannerEl${T(': any')}, reason${T(': string')}) {
  if (!bannerEl) return;
  bannerEl.setAttribute('data-state', 'rolled-back');
  bannerEl.style.display = 'none';
  bannerEl.textContent = 'Rollback: ' + reason;
}

export async function commitOrRollback(
  submission${T(': any')},
  syncInfo${T(': any')},
  bannerEl${T(': any')},
  expectedRevision${T(': number')},
) {
  const endpoint = API_BASE + '/commit';
  const bodyObj = buildCommitRequestBody(submission, syncInfo, expectedRevision);
${padComments4}
  // Critical fetch + storageSet + console calls AFTER line 60!
  const resp = await fetch(endpoint, {
    method: 'POST',
    headers: { 'content-type': 'application/json', 'x-role': syncInfo.role },
    body: JSON.stringify(bodyObj),
  });
  let parsedBody${T(': any')} = {};
  try {
    parsedBody = JSON.parse(await resp.text());
  } catch {
    parsedBody = {};
  }
  if (!resp.ok) {
    applyBannerRollback(bannerEl, 'http-' + resp.status);
    console.error('commit-rejected', resp.status, parsedBody.error || 'unknown');
    localStorage.setItem(STORAGE_PREFIX + ':lastStatus', 'rolled-back:' + resp.status);
    return { committed: false, status: resp.status, receipt: null, bannerState: bannerEl.getAttribute('data-state') };
  }
  const commitTs = Date.now();
  localStorage.setItem(STORAGE_PREFIX + ':lastCommit', JSON.stringify({ id: parsedBody.commitId || 'ok', at: commitTs }));
  console.info('commit-accepted', resp.status, parsedBody.commitId || 'ok');
  return { committed: true, status: resp.status, receipt: parsedBody.commitId || 'ok', commitTs, bannerState: bannerEl.getAttribute('data-state') };
}
`;

  // Long component 5 (~185-235 lines): Policy scoring matrix & SLA evaluation AFTER line 60
  const padComments5 = Array.from({length: padCount}, (_, i) =>
    `  // policy-matrix-rule-${i + 1}: evaluate tier weights and compliance thresholds for ${slug}`
  ).join('\n');
  files[`src/policyMatrix.${ext}`] = `import { PRIORITIES, CATEGORIES, LIMITS, STORAGE_PREFIX } from './config.${ext}';

export function evaluateCategoryMultiplier(category${T(': string')}) {
  const idx = CATEGORIES.indexOf(category);
  return idx === 0 ? 1.5 : idx === 1 ? 1.25 : 1.0;
}

export function computeSlaRiskBand(score${T(': number')}, priority${T(': string')}, remoteCount${T(': number')}) {
  const prioRank = PRIORITIES.indexOf(priority);
  const adjusted = score + (prioRank === 0 ? 180 : prioRank === 1 ? 90 : 20) + remoteCount * 15;
  const band = adjusted >= 600 ? 'critical' : adjusted >= 350 ? 'elevated' : 'normal';
  return { adjusted, band, withinCap: score <= LIMITS.maxScore };
}

export function evaluateComplianceGate(submission${T(': any')}, syncInfo${T(': any')}) {
  const catMult = evaluateCategoryMultiplier(submission.payload.category);
  const risk = computeSlaRiskBand(submission.payload.score, submission.payload.priority, syncInfo.parsedRemote.count);
${padComments5}
  // Critical policy computation + storageGet AFTER line 60
  const overrideFlag = localStorage.getItem(STORAGE_PREFIX + ':policyOverride');
  const weightedScore = Math.round(risk.adjusted * catMult);
  const requiresAudit = weightedScore >= 500 || submission.payload.expedite;
  return {
    catMult,
    riskBand: risk.band,
    weightedScore,
    requiresAudit,
    overrideActive: overrideFlag === 'enabled',
  };
}
`;

  // Long component 6 (~185-235 lines): Audit journal builder & local snapshot check AFTER line 60
  const padComments6 = Array.from({length: padCount}, (_, i) =>
    `  // audit-journal-step-${i + 1}: serialize deterministic audit trail for ${slug}`
  ).join('\n');
  files[`src/auditJournal.${ext}`] = `import { APP_SLUG, STORAGE_PREFIX } from './config.${ext}';

export function collectExistingQueueStats(queueEl${T(': any')}) {
  const cards = queueEl ? queueEl.querySelectorAll('.w6-entry-card') : [];
  const byStatus${T(': Record<string, number>')} = {};
  for (const card of cards) {
    const st = card.getAttribute('data-status') || 'unknown';
    byStatus[st] = (byStatus[st] || 0) + 1;
  }
  return { totalCards: cards.length, byStatus };
}

export function formatAuditSignature(operator${T(': string')}, outcome${T(': string')}, tsMs${T(': number')}) {
  return APP_SLUG + ':' + operator + ':' + outcome + ':' + String(tsMs);
}

export function recordAuditCheckpoint(queueEl${T(': any')}, operator${T(': string')}, outcome${T(': string')}, policy${T(': any')}) {
  const queueStats = collectExistingQueueStats(queueEl);
${padComments6}
  // Critical external calls AFTER line 60: Date.now(), console.info, localStorage.setItem!
  const auditTs = Date.now();
  const signature = formatAuditSignature(operator, outcome, auditTs);
  localStorage.setItem(STORAGE_PREFIX + ':auditSig', signature);
  console.info('audit-checkpoint', outcome, queueStats.totalCards, policy.weightedScore);
  return {
    auditTs,
    signature,
    queueStats,
    weightedScore: policy.weightedScore,
  };
}
`;

  files[`src/app.${ext}`] = `import { APP_SLUG, STATUSES } from './config.${ext}';
import { loadAndPersistSessionPrefs, parseRemoteSnippet, mergeWithCachedView, buildStorageEnvelope } from './storageSync.${ext}';
import { validateAndConfirmSubmission, extractFormPayload, scorePriorityWeight, normalizeSubmissionNotes } from './formController.${ext}';
import { observeAndMeasureMount, measurePanelGeometry, renderStatusBadge } from './domInspector.${ext}';
import { commitOrRollback, buildCommitRequestBody, applyBannerRollback } from './apiCommit.${ext}';
import { evaluateComplianceGate, evaluateCategoryMultiplier, computeSlaRiskBand } from './policyMatrix.${ext}';
import { recordAuditCheckpoint, collectExistingQueueStats, formatAuditSignature } from './auditJournal.${ext}';
${useTypeScript ? "import type { SubmissionInput } from './types';\n" : ''}
export async function run(input${T(': SubmissionInput')}) {
  const formEl = document.getElementById('intake-form');
  const queueEl = document.getElementById('queue-list');
  const bannerEl = document.getElementById('status-banner');
  const preCheck = extractFormPayload(formEl);
  const initialStats = collectExistingQueueStats(queueEl);
  const remotePreview = parseRemoteSnippet(input.draftHtml);
  const syncInfo = loadAndPersistSessionPrefs(input.operator, input.filterStatus, input.draftHtml);
  const submission = validateAndConfirmSubmission(formEl, input.overridePriority, input.notes);
  const policy = evaluateComplianceGate(submission, syncInfo);
  const previewBody = buildCommitRequestBody(submission, syncInfo, input.expectedRevision);
  if (!submission.valid || !submission.confirmed) {
    const domState = await observeAndMeasureMount(
      queueEl,
      bannerEl,
      submission.payload.title || 'invalid',
      submission.valid ? 'declined' : 'invalid',
    );
    const audit = recordAuditCheckpoint(queueEl, input.operator, submission.valid ? 'cancelled' : 'validation-error', policy);
    const bannerGeom = measurePanelGeometry(bannerEl);
    return {
      app: APP_SLUG,
      outcome: submission.valid ? 'cancelled' : 'validation-error',
      errors: submission.errors,
      preEntryCount: preCheck.entryCount,
      initialCardCount: initialStats.totalCards,
      remoteHeadline: remotePreview.headline,
      previewWeight: previewBody.weight,
      policy,
      audit,
      bannerGeom,
      syncInfo,
      submission,
      domState,
      commitResult: null,
      snapshot: globalThis.__snapshotDom('#status-banner'),
    };
  }
  const domState = await observeAndMeasureMount(queueEl, bannerEl, submission.payload.title, STATUSES[1] ?? 'queued');
  const commitResult = await commitOrRollback(submission, syncInfo, bannerEl, input.expectedRevision);
  const outcomeLabel = commitResult.committed ? 'committed' : 'rolled-back';
  const audit = recordAuditCheckpoint(queueEl, input.operator, outcomeLabel, policy);
  return {
    app: APP_SLUG,
    outcome: outcomeLabel,
    preEntryCount: preCheck.entryCount,
    initialCardCount: initialStats.totalCards,
    remoteHeadline: remotePreview.headline,
    policy,
    audit,
    syncInfo,
    submission,
    domState,
    commitResult,
    finalUrl: location.href,
    snapshot: globalThis.__snapshotDom('#queue-list'),
  };
}
`;

  function makeInitialHtml({
    formTitle,
    formCategory,
    formPriority,
    formScore,
    expediteChecked = true,
    disabledFieldset = true,
    bannerHidden = false,
  }) {
    const existingRows = Array.from({length: 28}, (_, i) =>
      `      <div class="w6-entry-card" data-status="${statuses[i % statuses.length]}" data-row-id="item-${i + 1}">Existing-${entityName}-${i + 1} (${categories[i % categories.length]})</div>`
    ).join('\n');
    return `<!DOCTYPE html>
<html>
<head><title>${title}</title></head>
<body>
  <main id="workspace">
    <section id="status-banner" data-state="ready" ${bannerHidden ? 'style="display:none"' : 'style="display:block"'}>Ready</section>
    <form id="intake-form">
      <input type="text" name="title" value="${formTitle}" />
      <select name="category">
        ${categories.map(c => `<option value="${c}"${c === formCategory ? ' selected' : ''}>${c}</option>`).join('')}
      </select>
      <input type="text" name="priority" value="${formPriority}" />
      <input type="number" name="score" value="${formScore}" />
      <input type="checkbox" name="tags" value="ops" checked />
      <input type="checkbox" name="tags" value="audit" checked />
      <input type="checkbox" name="expedite" value="yes"${expediteChecked ? ' checked' : ''} />
      <fieldset${disabledFieldset ? ' disabled' : ''}>
        <input type="text" name="lockedToken" value="should-be-ignored" />
      </fieldset>
    </form>
    <div id="queue-list" data-last-action="init">
${existingRows}
    </div>
  </main>
</body>
</html>`;
  }

  return {
    files,
    entryFile: `src/app.${ext}`,
    language: ext,
    makeInitialHtml,
  };
}

const W6_SPA_SPECS = [
  {
    slug: 'clinic-triage',
    title: 'Clinic Triage Intake & Bed Dispatcher',
    entityName: 'TriageCase',
    apiBase: 'https://triage-portal.example.test/api',
    urlBase: 'https://triage-portal.example.test/intake?unit=er',
    storagePrefix: 'w6:triage',
    statuses: ['waiting', 'assigned', 'admitted'],
    priorities: ['stat', 'urgent', 'routine'],
    categories: ['cardiac', 'trauma', 'respiratory'],
    confirmPrompt: 'Dispatch triage bed',
    defaultTitle: 'Chest pain intake 402',
    defaultScore: 180,
    useTs: false,
  },
  {
    slug: 'freight-manifest',
    title: 'Port Freight Customs & Container Manifest',
    entityName: 'ContainerEntry',
    apiBase: 'https://port-manifest.example.test/api',
    urlBase: 'https://port-manifest.example.test/berth?dock=b4',
    storagePrefix: 'w6:freight',
    statuses: ['staged', 'cleared', 'held'],
    priorities: ['perishable', 'priority', 'standard'],
    categories: ['reefer', 'hazmat', 'dry'],
    confirmPrompt: 'Submit customs manifest',
    defaultTitle: 'Reefer lot MSKU-8821',
    defaultScore: 240,
    useTs: false,
  },
  {
    slug: 'lab-specimen',
    title: 'Clinical Lab Specimen Chain-of-Custody',
    entityName: 'SpecimenTube',
    apiBase: 'https://lab-custody.example.test/api',
    urlBase: 'https://lab-custody.example.test/bench?lab=mol',
    storagePrefix: 'w6:specimen',
    statuses: ['received', 'assayed', 'archived'],
    priorities: ['critical', 'rush', 'batch'],
    categories: ['pcr', 'serum', 'biopsy'],
    confirmPrompt: 'Seal specimen custody log',
    defaultTitle: 'PCR batch tube 91B',
    defaultScore: 310,
    useTs: true,
  },
  {
    slug: 'grid-dispatch',
    title: 'Microgrid Load Shedding & Feeder Console',
    entityName: 'FeederOrder',
    apiBase: 'https://grid-ops.example.test/api',
    urlBase: 'https://grid-ops.example.test/feeders?zone=west',
    storagePrefix: 'w6:grid',
    statuses: ['armed', 'shed', 'restored'],
    priorities: ['emergency', 'high', 'normal'],
    categories: ['substation', 'battery', 'solar'],
    confirmPrompt: 'Execute feeder switch order',
    defaultTitle: 'Feeder W-14 capacitor bank',
    defaultScore: 420,
    useTs: false,
  },
  {
    slug: 'lease-underwrite',
    title: 'Commercial Lease Covenant Reviewer',
    entityName: 'LeaseAbstract',
    apiBase: 'https://lease-desk.example.test/api',
    urlBase: 'https://lease-desk.example.test/review?tier=core',
    storagePrefix: 'w6:lease',
    statuses: ['draft', 'underwritten', 'executed'],
    priorities: ['closing', 'review', 'pipeline'],
    categories: ['industrial', 'office', 'retail'],
    confirmPrompt: 'Approve lease covenant memo',
    defaultTitle: 'Warehouse B7 triple-net',
    defaultScore: 510,
    useTs: false,
  },
  {
    slug: 'studio-render',
    title: 'Render Farm Job Queue & Frame Inspector',
    entityName: 'RenderJob',
    apiBase: 'https://render-farm.example.test/api',
    urlBase: 'https://render-farm.example.test/queue?pool=gpu',
    storagePrefix: 'w6:render',
    statuses: ['queued', 'rendering', 'verified'],
    priorities: ['dailies', 'shot', 'lookdev'],
    categories: ['fx', 'lighting', 'comp'],
    confirmPrompt: 'Commit render farm slice',
    defaultTitle: 'Shot 042 volumetric pass',
    defaultScore: 600,
    useTs: true,
  },
  {
    slug: 'grant-review',
    title: 'Research Grant Panel Scoring Portal',
    entityName: 'GrantDossier',
    apiBase: 'https://grants-panel.example.test/api',
    urlBase: 'https://grants-panel.example.test/cycle?fy=2026',
    storagePrefix: 'w6:grant',
    statuses: ['triage', 'scored', 'awarded'],
    priorities: ['chair', 'primary', 'secondary'],
    categories: ['climate', 'biomed', 'systems'],
    confirmPrompt: 'Record panel consensus score',
    defaultTitle: 'Grid inverter stability grant',
    defaultScore: 275,
    useTs: false,
  },
  {
    slug: 'coldchain-iot',
    title: 'Pharma Cold-Chain Excursion Tracker',
    entityName: 'ThermalAlert',
    apiBase: 'https://coldchain-qa.example.test/api',
    urlBase: 'https://coldchain-qa.example.test/lanes?lane=eu2',
    storagePrefix: 'w6:coldchain',
    statuses: ['flagged', 'quarantined', 'released'],
    priorities: ['excursion', 'watch', 'nominal'],
    categories: ['biologics', 'vaccines', 'reagents'],
    confirmPrompt: 'Confirm cold-chain disposition',
    defaultTitle: 'Pallet CC-7712 thermal check',
    defaultScore: 195,
    useTs: false,
  },
  {
    slug: 'editorial-desk',
    title: 'Newsroom Copy Desk & Fact-Check Queue',
    entityName: 'StoryPacket',
    apiBase: 'https://copydesk.example.test/api',
    urlBase: 'https://copydesk.example.test/edition?sec=tech',
    storagePrefix: 'w6:editorial',
    statuses: ['filed', 'cleared', 'published'],
    priorities: ['breaking', 'lead', 'feature'],
    categories: ['policy', 'markets', 'science'],
    confirmPrompt: 'Lock story for print edition',
    defaultTitle: 'Semiconductor fab power brief',
    defaultScore: 340,
    useTs: false,
  },
  {
    slug: 'court-docket',
    title: 'Municipal Court Docket & Filing Clerk',
    entityName: 'DocketMotion',
    apiBase: 'https://clerk-docket.example.test/api',
    urlBase: 'https://clerk-docket.example.test/calendar?room=3b',
    storagePrefix: 'w6:docket',
    statuses: ['lodged', 'docketed', 'served'],
    priorities: ['expedited', 'motion', 'notice'],
    categories: ['civil', 'probate', 'admin'],
    confirmPrompt: 'Stamp motion onto court calendar',
    defaultTitle: 'Motion 26-CV-114 stipulation',
    defaultScore: 450,
    useTs: true,
  },
  {
    slug: 'fleet-maint',
    title: 'Transit Fleet Preventive Maintenance Planner',
    entityName: 'BusWorkOrder',
    apiBase: 'https://fleet-ops.example.test/api',
    urlBase: 'https://fleet-ops.example.test/bay?depot=north',
    storagePrefix: 'w6:fleet',
    statuses: ['scheduled', 'in-bay', 'signed-off'],
    priorities: ['safety', 'interval', 'cosmetic'],
    categories: ['brakes', 'battery', 'hvac'],
    confirmPrompt: 'Release work order to bay',
    defaultTitle: 'Coach 418 regenerative brake',
    defaultScore: 290,
    useTs: false,
  },
  {
    slug: 'vendor-onboard',
    title: 'Supplier Compliance & W-9 Onboarding',
    entityName: 'VendorPacket',
    apiBase: 'https://procurement.example.test/api',
    urlBase: 'https://procurement.example.test/vendors?region=na',
    storagePrefix: 'w6:vendor',
    statuses: ['submitted', 'verified', 'activated'],
    priorities: ['sole-source', 'preferred', 'standard'],
    categories: ['hardware', 'logistics', 'cloud'],
    confirmPrompt: 'Activate supplier payment profile',
    defaultTitle: 'Precision tooling supplier W9',
    defaultScore: 365,
    useTs: false,
  },
  {
    slug: 'campus-housing',
    title: 'University Room Assignment & Waitlist',
    entityName: 'HousingAlloc',
    apiBase: 'https://housing-portal.example.test/api',
    urlBase: 'https://housing-portal.example.test/term?sem=fall',
    storagePrefix: 'w6:housing',
    statuses: ['waitlisted', 'offered', 'confirmed'],
    priorities: ['medical', 'freshman', 'transfer'],
    categories: ['single', 'suite', 'family'],
    confirmPrompt: 'Issue room assignment offer',
    defaultTitle: 'North Hall suite 304B',
    defaultScore: 220,
    useTs: false,
  },
  {
    slug: 'permit-portal',
    title: 'Municipal Building Permit Inspector',
    entityName: 'PermitPlan',
    apiBase: 'https://permits-city.example.test/api',
    urlBase: 'https://permits-city.example.test/review?ward=7',
    storagePrefix: 'w6:permit',
    statuses: ['intake', 'inspected', 'issued'],
    priorities: ['seismic', 'commercial', 'accessory'],
    categories: ['structural', 'electrical', 'plumbing'],
    confirmPrompt: 'Certify inspection sign-off',
    defaultTitle: 'Seismic retrofit beam permit',
    defaultScore: 530,
    useTs: true,
  },
  {
    slug: 'auction-desk',
    title: 'Treasury Bond & Lot Bid Book',
    entityName: 'AuctionBid',
    apiBase: 'https://treasury-desk.example.test/api',
    urlBase: 'https://treasury-desk.example.test/book?tenor=10y',
    storagePrefix: 'w6:auction',
    statuses: ['open', 'allocated', 'settled'],
    priorities: ['primary', 'competitive', 'noncomp'],
    categories: ['note', 'bond', 'bill'],
    confirmPrompt: 'Lock bid allocation entry',
    defaultTitle: '10Y CUSIP-912828 allocation',
    defaultScore: 710,
    useTs: false,
  },
  {
    slug: 'biosafety-log',
    title: 'Biosafety Cabinet Certification & Audit',
    entityName: 'CabinetCert',
    apiBase: 'https://ehs-portal.example.test/api',
    urlBase: 'https://ehs-portal.example.test/biosafety?bldg=2',
    storagePrefix: 'w6:biosafety',
    statuses: ['due', 'tested', 'certified'],
    priorities: ['bsl3', 'bsl2', 'bsl1'],
    categories: ['hepa', 'airflow', 'uv'],
    confirmPrompt: 'Sign biosafety airflow cert',
    defaultTitle: 'BSC-204 HEPA integrity test',
    defaultScore: 385,
    useTs: false,
  },
];

async function buildTrackBJsTasks(forbidden, limitSpa = 0) {
  const rows = [];
  const specsToRun = limitSpa > 0 ? W6_SPA_SPECS.slice(0, limitSpa) : W6_SPA_SPECS;

  for (let idx = 0; idx < specsToRun.length; idx++) {
    const sp = specsToRun[idx];
    const family = `w6fe:${sp.slug}`;
    const spa = buildW6BrowserSpa({
      ...sp,
      useTypeScript: sp.useTs,
      distractorCount: 36 + (idx % 6) * 4,
      largeComponents: true,
      padExtra: (idx % 4) * 15,
    });

    const draftHtml = `<section><h3>${sp.title}</h3><div data-remote-id="rem-${idx}-1" data-badge="sync" data-score="88"></div><div data-remote-id="rem-${idx}-2" data-badge="priority" data-score="94"></div></section>`;
    const baseInput = {
      operator: `op-${sp.slug.slice(0, 6)}`,
      filterStatus: sp.statuses[0],
      draftHtml,
      overridePriority: sp.priorities[0],
      notes: 'Verified intake packet',
      expectedRevision: 10 + idx,
    };

    const htmlA = spa.makeInitialHtml({
      formTitle: sp.defaultTitle,
      formCategory: sp.categories[0],
      formPriority: sp.priorities[1],
      formScore: sp.defaultScore,
      expediteChecked: true,
      disabledFieldset: true,
    });

    const htmlInvalid = spa.makeInitialHtml({
      formTitle: 'No',
      formCategory: sp.categories[0],
      formPriority: sp.priorities[1],
      formScore: 9999,
      expediteChecked: false,
      disabledFieldset: true,
    });

    const variants = [
      // Pair 1 (identical prompt/HTML/storage): confirm=true + 200 vs confirm=false
      {
        suffix: 'confirm-yes',
        pairId: `w6-trackB-confirm:${sp.slug}`,
        html: htmlA,
        input: baseInput,
        storage: {
          local: {[`${sp.storagePrefix}:viewCache`]: JSON.stringify({filterStatus: sp.statuses[1], syncedAt: 1734900000000})},
          session: {[`${sp.storagePrefix}:role`]: 'lead-reviewer'},
        },
        dialogs: {confirm: [true]},
        now: [1735000000000 + idx * 10000, 1735000000500 + idx * 10000],
        http: [{status: 200, statusText: 'OK', body: {commitId: `c-${sp.slug}-200`}}],
      },
      {
        suffix: 'confirm-no',
        pairId: `w6-trackB-confirm:${sp.slug}`,
        html: htmlA,
        input: baseInput,
        storage: {
          local: {[`${sp.storagePrefix}:viewCache`]: JSON.stringify({filterStatus: sp.statuses[1], syncedAt: 1734900000000})},
          session: {[`${sp.storagePrefix}:role`]: 'lead-reviewer'},
        },
        dialogs: {confirm: [false]},
        now: [1735000000000 + idx * 10000],
        http: [],
      },
      // Pair 2 (identical prompt/HTML/storage): cache miss + fetch 200 vs cache miss + fetch 422 rollback (or invalid FormData on last 4 families)
      {
        suffix: 'cache-miss-ok',
        pairId: `w6-trackB-fetch:${sp.slug}`,
        html: htmlA,
        input: {...baseInput, expectedRevision: 40 + idx},
        storage: {local: {}, session: {[`${sp.storagePrefix}:role`]: 'duty-officer'}},
        dialogs: {confirm: [true]},
        now: [1735100000000 + idx * 10000, 1735100000700 + idx * 10000],
        http: [{status: 200, statusText: 'OK', body: {commitId: `c-${sp.slug}-miss-ok`}}],
      },
      idx % 4 === 3
        ? {
            suffix: 'form-invalid',
            pairId: `w6-trackB-fetch:${sp.slug}`,
            html: htmlInvalid,
            input: {...baseInput, expectedRevision: 40 + idx},
            storage: {local: {}, session: {[`${sp.storagePrefix}:role`]: 'duty-officer'}},
            dialogs: {confirm: [true]},
            now: [1735100000000 + idx * 10000],
            http: [],
          }
        : {
            suffix: 'fetch-422-rollback',
            pairId: `w6-trackB-fetch:${sp.slug}`,
            html: htmlA,
            input: {...baseInput, expectedRevision: 40 + idx},
            storage: {local: {}, session: {[`${sp.storagePrefix}:role`]: 'duty-officer'}},
            dialogs: {confirm: [true]},
            now: [1735100000000 + idx * 10000],
            http: [{status: 422, statusText: 'Unprocessable Entity', body: {error: 'revision-conflict'}}],
          },
    ];

    for (const v of variants) {
      const taskId = `w6fe-${sp.slug}-${v.suffix}`;
      try {
        const rec = await recordMultiFileBrowserFixture({
          files: spa.files,
          entryFile: spa.entryFile,
          entry: 'run',
          initialLoadedFiles: [spa.entryFile],
          args: [v.input],
          initialHtml: v.html,
          initialUrl: sp.urlBase,
          storage: v.storage,
          dialogs: v.dialogs,
          now: v.now,
          http: v.http,
        });

        const task = {
          id: taskId,
          family,
          language: spa.language,
          environment: 'browser',
          executionMode: 'native',
          files: spa.files,
          entryFile: spa.entryFile,
          entry: 'run',
          initialLoadedFiles: [spa.entryFile],
          initialHtml: v.html,
          initialUrl: sp.urlBase,
          args: encodeReadable([v.input]),
          fixture: {calls: rec.calls},
          randomSeed: 17,
          timeoutMs: 45_000,
          tier: 5,
          features: [
            'long-context-65k',
            'multi-file',
            'code-load',
            'frontend',
            'browser-dom',
            ...(sp.useTs ? ['typescript'] : []),
          ],
          metadata: {
            wave: 'wave6',
            track: 'track_b_browser_dom',
            domain: sp.slug,
            variant: v.suffix,
            fileCount: Object.keys(spa.files).length,
          },
        };

        const exported = await exportTinkerExample(task, {
          traceFormat: 'compact',
          reasoningChannel: 'thinking',
        });
        if (!exported.metadata?.traceAudit?.replayVerified) {
          throw new Error(`${taskId}: traceAudit.replayVerified is false`);
        }
        await replayLiveSessionTwice(exported.task, exported.messages);
        const {total, maxTurn, initPrompt} = episodeTokenStats(exported.messages);
        if (total > MAX_CONTEXT_TOKENS_EST || maxTurn > MAX_TURN_TOKENS_EST || initPrompt > MAX_INIT_PROMPT_TOKENS_EST) {
          throw new Error(`${taskId}: token budget exceeded (tot=${total}, init=${initPrompt}, maxTurn=${maxTurn})`);
        }
        const row = {
          schema: TINKER_EXECUTION_SCHEMA,
          id: exported.id,
          task_id: exported.id,
          family: exported.family,
          sourceHash: exported.sourceHash,
          split_component: `w6fe:${sp.slug}`,
          split: 'train',
          pair_id: v.pairId,
          task: exported.task,
          messages: exported.messages,
          metadata: {
            ...exported.metadata,
            wave: 'wave6',
            track: 'track_b_browser_dom',
            language: spa.language,
            domain: sp.slug,
            variant: v.suffix,
            fileCount: Object.keys(spa.files).length,
            replayVerified2x: true,
            initialPromptTokensEst: initPrompt,
            totalContextTokensEst: total,
            maxTurnTokensEst: maxTurn,
          },
        };
        assertRowSafe(row, forbidden);
        if (!isPreexportedRow(row)) throw new Error(`${taskId}: failed isPreexportedRow`);
        rows.push(row);
        console.log(`  [Track B JS OK] ${row.id} (${spa.language}, files=${Object.keys(spa.files).length}, calls=${rec.calls.length}, totEst=${total})`);
      } catch (err) {
        console.error(`  [Track B JS SKIP] ${taskId}: ${err.message}`);
      }
    }
  }

  return rows;
}

// ---------------------------------------------------------------------------
// TRACK C — >120-File Real-World JS/TS OSS Repos (code.list + code.search + code.load)
// ---------------------------------------------------------------------------

async function buildTrackCJsRow({
  taskId,
  family,
  pairId = null,
  repoName,
  files,
  entryFile,
  entry,
  args,
  listReq,
  searchReq,
  loadHints = [],
  forbidden,
}) {
  const fileCount = Object.keys(files).length;
  if (fileCount <= ADAPTIVE_MANIFEST_FILE_THRESHOLD) {
    throw new Error(`${taskId}: expected >${ADAPTIVE_MANIFEST_FILE_THRESHOLD} files, got ${fileCount}`);
  }

  const task = {
    id: taskId,
    family,
    language: /\.(?:ts|tsx|mts|cts)$/i.test(entryFile) ? 'ts' : 'js',
    files,
    entryFile,
    entry,
    initialLoadedFiles: [entryFile],
    args: encodeReadable(args),
    executionMode: 'native',
    fixture: {calls: []},
    randomSeed: 17,
    timeoutMs: 30_000,
  };
  const prepared = await prepareTinkerTask(task, {traceFormat: 'actions-only'});

  const tracedLoads = [];
  const seen = new Set();
  for (const ev of prepared.turnEvents ?? []) {
    if (ev.kind === 'code.load') {
      for (const req of ev.arguments) {
        const k = JSON.stringify(req);
        if (!seen.has(k)) {
          seen.add(k);
          tracedLoads.push(req);
        }
      }
    }
  }
  if (tracedLoads.length === 0 && loadHints.length > 0) tracedLoads.push(...loadHints);

  const sess = createTinkerSession(prepared);
  const messages = structuredClone(sess.messages);
  try {
    const userMsg = messages[messages.length - 1].content;
    if (!userMsg.includes('adaptive directory summary')) {
      throw new Error(`${taskId}: adaptive directory summary manifest not triggered`);
    }
    const declNames = new Set(JSON.parse(messages[1].content).map(t => t.function.name));
    for (const reqTool of [CODE_LIST_OPERATION, CODE_SEARCH_OPERATION, CODE_LOAD_OPERATION]) {
      if (!declNames.has(reqTool)) throw new Error(`${taskId}: missing ${reqTool} in tool_declare`);
    }

    let callSeq = 0;

    // 1. code.list
    callSeq++;
    const asstList = makeAssistantToolCall(
      CODE_LIST_OPERATION,
      [listReq],
      'call_' + callSeq,
      `Repository has ${fileCount} files (adaptive manifest). Browse \`${listReq.prefix ?? ''}\` with code.list to discover modules.`,
    );
    const rList = await sess.step(asstList, 16);
    if (rList.done) throw new Error(`${taskId}: code.list ended session early`);
    messages.push(asstList, ...rList.messages);

    // 2. code.search
    callSeq++;
    const asstSearch = makeAssistantToolCall(
      CODE_SEARCH_OPERATION,
      [searchReq],
      'call_' + callSeq,
      `Search repository for \`${searchReq.query}\` using code.search to locate exact file and line.`,
    );
    const rSearch = await sess.step(asstSearch, 16);
    if (rSearch.done) throw new Error(`${taskId}: code.search ended session early`);
    messages.push(asstSearch, ...rSearch.messages);

    // 3. Targeted code.load batches
    if (tracedLoads.length === 0 && rSearch.messages?.length) {
      try {
        const searchObs = JSON.parse(rSearch.messages[0].content)?.value ?? {};
        const m0 = searchObs.matches?.[0];
        if (m0?.path && m0.path in files) {
          const ln = Number(m0.line || 1);
          tracedLoads.push({path: m0.path, startLine: Math.max(1, ln - 5), endLine: ln + 45});
        }
      } catch { /* ignore */ }
    }
    const selected = [];
    let estBytes = 0;
    for (const req of tracedLoads) {
      if (!req?.path || !(req.path in files)) continue;
      const est = req.symbol ? 2500 : Buffer.byteLength(files[req.path], 'utf8');
      if (selected.length > 0 && estBytes + est > 26_000) break;
      selected.push(req);
      estBytes += est;
      if (selected.length >= 6) break;
    }
    for (let i = 0; i < selected.length; i += 3) {
      const batch = selected.slice(i, i + 3);
      callSeq++;
      const desc = batch.map(r => (r.symbol ? `${r.path}:${r.symbol}` : r.path)).join(', ');
      const asstLoad = makeAssistantToolCall(
        CODE_LOAD_OPERATION,
        batch,
        'call_' + callSeq,
        `Load targeted source via code.load: ${desc}.`,
      );
      const rLoad = await sess.step(asstLoad, 16);
      if (rLoad.done) throw new Error(`${taskId}: code.load ended session early`);
      messages.push(asstLoad, ...rLoad.messages);
    }

    // 4. Final verified completion
    const roots = realizeGraph(prepared.outcome.graph);
    const val = roots.pop();
    const encoded = encodeReadable({arguments: roots, value: val});
    const compAction = {
      type: 'complete',
      kind: prepared.outcome.kind,
      arguments: encoded.arguments,
      value: encoded.value,
    };
    const finalAsst = makeAssistantCompletion(
      compAction,
      `Traced ${entry} across ${selected.length} loaded module(s) in ${fileCount}-file repository ${repoName} -> ${prepared.outcome.kind}.`,
    );
    const fin = await sess.step(finalAsst, 16);
    if (!fin.done || !fin.grade.success || !fin.grade.complete) {
      throw new Error(`${taskId}: completion failed: ${JSON.stringify(fin.grade)}`);
    }
    messages.push(finalAsst);
  } finally {
    sess.close();
  }

  const {total, maxTurn, initPrompt} = episodeTokenStats(messages);
  if (total > MAX_CONTEXT_TOKENS_EST || maxTurn > MAX_TURN_TOKENS_EST || initPrompt > MAX_INIT_PROMPT_TOKENS_EST) {
    throw new Error(`${taskId}: token budget exceeded (tot=${total}, init=${initPrompt}, maxTurn=${maxTurn})`);
  }

  const grade = await replayLiveSessionTwice(prepared.task, messages);
  const lang = /\.(?:ts|tsx|mts|cts)$/i.test(entryFile) ? 'ts' : 'js';

  const row = {
    schema: TINKER_EXECUTION_SCHEMA,
    id: prepared.id,
    task_id: prepared.id,
    family: prepared.family,
    sourceHash: prepared.sourceHash,
    split_component: `w6js-oss-search:${repoName}`,
    split: 'train',
    ...(pairId ? {pair_id: pairId} : {}),
    task: prepared.task,
    messages,
    metadata: {
      wave: 'wave6',
      track: 'track_c_code_search',
      language: lang,
      executionKind: 'function',
      worldMode: 'scripted',
      ossRepo: repoName,
      multifile: true,
      adaptiveManifest: true,
      fileCount,
      codeLoadCalls: grade.codeLoadCalls ?? 0,
      codeLoadBytes: grade.codeLoadBytes ?? 0,
      sourceVerified: true,
      replayVerified2x: true,
      initialPromptTokensEst: initPrompt,
      totalContextTokensEst: total,
      maxTurnTokensEst: maxTurn,
    },
  };
  assertRowSafe(row, forbidden);
  if (!isPreexportedRow(row)) throw new Error(`${taskId}: failed isPreexportedRow`);
  return row;
}

async function buildTrackCJsTasks(forbidden) {
  const rows = [];

  // 13 brand-new >120-file zero-dep JS/TS OSS repos (zero overlap with RealExecBench, eval-manifest-260, or Wave 4!)
  const repoSpecs = [
    {
      repo: 'pmndrs__maath',
      subdirs: null,
      priorityPaths: ['packages/maath/src', 'src'],
      includeTests: true,
      includeDocs: true,
      maxFiles: 220,
      isTs: true,
      tasks: [
        [
          'vec3-distance-a',
          'w6-trackC-js:maath-vec',
          `import { vector3 } from './src/index';\nexport function run(a: [number,number,number], b: [number,number,number]) { return { add: vector3.add(a, b), dot: vector3.dot(a, b) }; }\n`,
          [[1, 2, 3], [4, -1, 2]],
          {prefix: 'src/', glob: '*.ts', maxEntries: 40},
          {query: 'dot', pathPrefix: 'src/', maxResults: 10},
        ],
        [
          'vec3-distance-b',
          'w6-trackC-js:maath-vec',
          `import { vector3 } from './src/index';\nexport function run(a: [number,number,number], b: [number,number,number]) { return { sub: vector3.sub(a, b), cross: vector3.cross(a, b) }; }\n`,
          [[1, 2, 3], [4, -1, 2]],
          {prefix: 'src/', glob: '*.ts', maxEntries: 40},
          {query: 'cross', pathPrefix: 'src/', maxResults: 10},
        ],
        [
          'misc-clamp',
          null,
          `import { misc } from './src/index';\nexport function run(xs: number[]) { return xs.map(x => misc.clamp(x, 0, 100)); }\n`,
          [[-12, 42, 130, 0, 100]],
          {prefix: 'src/', glob: '*.ts', maxEntries: 40},
          {query: 'clamp', pathPrefix: 'src/', maxResults: 10},
        ],
      ],
    },
    {
      repo: 'TanStack__store',
      subdirs: null,
      priorityPaths: ['packages/store/src'],
      includeTests: true,
      includeDocs: true,
      maxFiles: 220,
      isTs: true,
      tasks: [
        [
          'store-update-a',
          'w6-trackC-js:tanstack-store',
          `import { createAtom } from './packages/store/src/index';\nexport function run(initVal: number, delta: number) { const a = createAtom(initVal); const seen: number[] = []; const sub = a.subscribe(v => seen.push(v)); a.set((p: number) => p + delta); sub.unsubscribe(); return { val: a.get(), seen }; }\n`,
          [10, 5],
          {prefix: 'packages/store/src/', glob: '*.ts', maxEntries: 35},
          {query: 'createAtom', pathPrefix: 'packages/store/src/', maxResults: 10},
        ],
        [
          'store-update-b',
          'w6-trackC-js:tanstack-store',
          `import { createAtom } from './packages/store/src/index';\nexport function run(initVal: number, delta: number) { const a = createAtom(initVal); const seen: number[] = []; const sub = a.subscribe(v => seen.push(v)); a.set((p: number) => p * delta); sub.unsubscribe(); return { val: a.get(), seen }; }\n`,
          [10, 5],
          {prefix: 'packages/store/src/', glob: '*.ts', maxEntries: 35},
          {query: 'subscribe', pathPrefix: 'packages/store/src/', maxResults: 10},
        ],
        [
          'store-shallow-eq',
          null,
          `import { shallow } from './packages/store/src/index';\nexport function run(a: any, b: any, c: any) { return [shallow(a, b), shallow(a, c)]; }\n`,
          [{x: 1, y: 2}, {x: 1, y: 2}, {x: 1, y: 3}],
          {prefix: 'packages/store/src/', glob: '*.ts', maxEntries: 35},
          {query: 'export function shallow', pathPrefix: 'packages/store/src/', maxResults: 10},
        ],
      ],
    },
    {
      repo: 'formkit__tempo',
      subdirs: null,
      priorityPaths: ['src', 'docs'],
      includeTests: true,
      includeDocs: true,
      maxFiles: 220,
      isTs: true,
      tasks: [
        [
          'add-day-format-a',
          'w6-trackC-js:tempo-day',
          `import { addDay, format } from './src/index';\nexport function run(iso: string, n: number) { return format(addDay(iso, n), 'YYYY-MM-DD', 'en'); }\n`,
          ['2025-02-26T12:00:00Z', 5],
          {prefix: 'src/', glob: '*.ts', maxEntries: 40},
          {query: 'export function addDay', pathPrefix: 'src/', maxResults: 10},
        ],
        [
          'add-day-format-b',
          'w6-trackC-js:tempo-day',
          `import { addMonth, format } from './src/index';\nexport function run(iso: string, n: number) { return format(addMonth(iso, n), 'YYYY-MM-DD', 'en'); }\n`,
          ['2025-02-26T12:00:00Z', 5],
          {prefix: 'src/', glob: '*.ts', maxEntries: 40},
          {query: 'export function addMonth', pathPrefix: 'src/', maxResults: 10},
        ],
        [
          'diff-days',
          null,
          `import { diffDays } from './src/index';\nexport function run(a: string, b: string) { return diffDays(a, b); }\n`,
          ['2025-05-20T00:00:00Z', '2025-05-03T00:00:00Z'],
          {prefix: 'src/', glob: '*.ts', maxEntries: 40},
          {query: 'export function diffDays', pathPrefix: 'src/', maxResults: 10},
        ],
      ],
    },
    {
      repo: 'dcastil__tailwind-merge',
      subdirs: null,
      priorityPaths: ['packages/tailwind-merge/src', 'packages/tailwind-merge/tests'],
      includeTests: true,
      includeDocs: true,
      maxFiles: 220,
      isTs: true,
      tasks: [
        [
          'twmerge-basic-a',
          'w6-trackC-js:twmerge-clash',
          `import { twMerge } from './packages/tailwind-merge/src/index';\nexport function run(a: string, b: string) { return twMerge(a, b); }\n`,
          ['px-2 py-1 bg-red-500', 'p-4 bg-blue-600'],
          {prefix: 'packages/tailwind-merge/src/', glob: '*.ts', maxEntries: 40},
          {query: 'twMerge', pathPrefix: 'packages/tailwind-merge/src/', maxResults: 10},
        ],
        [
          'twmerge-basic-b',
          'w6-trackC-js:twmerge-clash',
          `import { twJoin } from './packages/tailwind-merge/src/index';\nexport function run(a: string, b: string) { return twJoin(a, b); }\n`,
          ['px-2 py-1 bg-red-500', 'p-4 bg-blue-600'],
          {prefix: 'packages/tailwind-merge/src/', glob: '*.ts', maxEntries: 40},
          {query: 'twJoin', pathPrefix: 'packages/tailwind-merge/src/', maxResults: 10},
        ],
        [
          'twmerge-responsive',
          null,
          `import { twMerge } from './packages/tailwind-merge/src/index';\nexport function run(cls: string) { return twMerge(cls); }\n`,
          ['text-sm md:text-base text-lg hover:bg-sky-400 hover:bg-sky-700'],
          {prefix: 'packages/tailwind-merge/src/lib/', glob: '*.ts', maxEntries: 40},
          {query: 'mergeClassList', pathPrefix: 'packages/tailwind-merge/src/', maxResults: 10},
        ],
      ],
    },
    {
      repo: 'dinerojs__dinero-js',
      subdirs: null,
      priorityPaths: ['packages/core/src', 'packages/dinero.js/src'],
      includeTests: true,
      includeDocs: false,
      maxFiles: 280,
      isTs: true,
      tasks: [
        [
          'dinero-add-a',
          'w6-trackC-js:dinero-ops',
          `import { dinero, add, toSnapshot } from './packages/dinero.js/src/index';\nconst USD = { code: 'USD', base: 10, exponent: 2 } as const;\nexport function run(a: number, b: number) { return toSnapshot(add(dinero({ amount: a, currency: USD }), dinero({ amount: b, currency: USD }))).amount; }\n`,
          [1250, 375],
          {prefix: 'packages/core/src/api/', glob: '*.ts', maxEntries: 35},
          {query: 'export function add', pathPrefix: 'packages/', maxResults: 10},
        ],
        [
          'dinero-add-b',
          'w6-trackC-js:dinero-ops',
          `import { dinero, subtract, toSnapshot } from './packages/dinero.js/src/index';\nconst USD = { code: 'USD', base: 10, exponent: 2 } as const;\nexport function run(a: number, b: number) { return toSnapshot(subtract(dinero({ amount: a, currency: USD }), dinero({ amount: b, currency: USD }))).amount; }\n`,
          [1250, 375],
          {prefix: 'packages/core/src/api/', glob: '*.ts', maxEntries: 35},
          {query: 'export function subtract', pathPrefix: 'packages/', maxResults: 10},
        ],
        [
          'dinero-allocate',
          null,
          `import { dinero, allocate, toSnapshot } from './packages/dinero.js/src/index';\nconst USD = { code: 'USD', base: 10, exponent: 2 } as const;\nexport function run(amt: number, ratios: number[]) { return allocate(dinero({ amount: amt, currency: USD }), ratios).map(d => toSnapshot(d).amount); }\n`,
          [100, [50, 50]],
          {prefix: 'packages/core/src/api/', glob: '*.ts', maxEntries: 35},
          {query: 'export function allocate', pathPrefix: 'packages/', maxResults: 10},
        ],
      ],
    },
    {
      repo: 'piqnt__planck-js',
      subdirs: null,
      priorityPaths: ['src'],
      includeTests: false,
      includeDocs: true,
      maxFiles: 220,
      isTs: true,
      tasks: [
        [
          'vec2-ops-a',
          'w6-trackC-js:planck-vec2',
          `import { Vec2 } from './src/index';\nexport function run(ax: number, ay: number, bx: number, by: number) { const v = Vec2.add(new Vec2(ax, ay), new Vec2(bx, by)); return { x: v.x, y: v.y, lenSq: v.lengthSquared() }; }\n`,
          [3, 4, 1, 2],
          {prefix: 'src/common/', glob: '*.ts', maxEntries: 30},
          {query: 'lengthSquared', pathPrefix: 'src/', maxResults: 10},
        ],
        [
          'vec2-ops-b',
          'w6-trackC-js:planck-vec2',
          `import { Vec2 } from './src/index';\nexport function run(ax: number, ay: number, bx: number, by: number) { const v = Vec2.sub(new Vec2(ax, ay), new Vec2(bx, by)); return { x: v.x, y: v.y, dot: Vec2.dot(new Vec2(ax, ay), new Vec2(bx, by)) }; }\n`,
          [3, 4, 1, 2],
          {prefix: 'src/common/', glob: '*.ts', maxEntries: 30},
          {query: 'Vec2', pathPrefix: 'src/common/', maxResults: 10},
        ],
        [
          'aabb-combine',
          null,
          `import { AABB, Vec2 } from './src/index';\nexport function run() { const a = new AABB(new Vec2(0, 0), new Vec2(4, 4)); const b = new AABB(new Vec2(2, 2), new Vec2(6, 5)); const c = AABB.combine(a, b); return { lower: [c.lowerBound.x, c.lowerBound.y], upper: [c.upperBound.x, c.upperBound.y] }; }\n`,
          [],
          {prefix: 'src/collision/', glob: '*.ts', maxEntries: 30},
          {query: 'class AABB', pathPrefix: 'src/', maxResults: 10},
        ],
      ],
    },
    {
      repo: 'C2FO__fast-csv',
      subdirs: null,
      priorityPaths: ['packages/format/src', 'packages/parse/src'],
      includeTests: true,
      includeDocs: true,
      maxFiles: 220,
      isTs: true,
      tasks: [
        [
          'csv-row-format-a',
          'w6-trackC-js:fastcsv-row',
          `import { FormatterOptions } from './packages/format/src/FormatterOptions';\nimport { FieldFormatter } from './packages/format/src/formatter/FieldFormatter';\nexport function run(fields: string[], alwaysQuote: boolean) { const ff = new FieldFormatter(new FormatterOptions({ alwaysQuote })); return fields.map((f, i) => ff.format(f, i, i === 0)); }\n`,
          [['alpha', 'hello, world', 'ok'], true],
          {prefix: 'packages/format/src/', glob: '*.ts', maxEntries: 30},
          {query: 'class FieldFormatter', pathPrefix: 'packages/format/', maxResults: 10},
        ],
        [
          'csv-row-format-b',
          'w6-trackC-js:fastcsv-row',
          `import { FormatterOptions } from './packages/format/src/FormatterOptions';\nimport { FieldFormatter } from './packages/format/src/formatter/FieldFormatter';\nexport function run(fields: string[], alwaysQuote: boolean) { const ff = new FieldFormatter(new FormatterOptions({ alwaysQuote })); return fields.map((f, i) => ff.format(f, i, i === 0)); }\n`,
          [['alpha', 'hello, world', 'ok'], false],
          {prefix: 'packages/format/src/', glob: '*.ts', maxEntries: 30},
          {query: 'class FormatterOptions', pathPrefix: 'packages/format/', maxResults: 10},
        ],
        [
          'csv-parser-opts',
          null,
          `import { ParserOptions } from './packages/parse/src/ParserOptions';\nexport function run(delim: string) { const opts = new ParserOptions({ delimiter: delim, trim: true, headers: true }); return { delimiter: opts.delimiter, trim: opts.trim, headers: opts.headers }; }\n`,
          [';'],
          {prefix: 'packages/parse/src/', glob: '*.ts', maxEntries: 30},
          {query: 'class ParserOptions', pathPrefix: 'packages/parse/', maxResults: 10},
        ],
      ],
    },
    {
      repo: 'mobxjs__mobx',
      subdirs: null,
      priorityPaths: ['packages/mobx/src'],
      includeTests: false,
      includeDocs: false,
      maxFiles: 220,
      isTs: true,
      tasks: [
        [
          'mobx-observable-a',
          'w6-trackC-js:mobx-computed',
          `(globalThis as any).__DEV__ = false;\nimport { observable, computed, runInAction } from './packages/mobx/src/mobx';\nexport function run(qty: number, price: number) { const state = observable({ qty, price }); const total = computed(() => state.qty * state.price); const before = total.get(); runInAction(() => { state.qty += 2; }); return { before, after: total.get() }; }\n`,
          [3, 15],
          {prefix: 'packages/mobx/src/api/', glob: '*.ts', maxEntries: 35},
          {query: 'runInAction', pathPrefix: 'packages/mobx/src/', maxResults: 10},
        ],
        [
          'mobx-observable-b',
          'w6-trackC-js:mobx-computed',
          `(globalThis as any).__DEV__ = false;\nimport { observable, computed, runInAction } from './packages/mobx/src/mobx';\nexport function run(qty: number, price: number) { const state = observable({ qty, price }); const total = computed(() => state.qty * state.price); const before = total.get(); runInAction(() => { state.price += 10; }); return { before, after: total.get() }; }\n`,
          [3, 15],
          {prefix: 'packages/mobx/src/api/', glob: '*.ts', maxEntries: 35},
          {query: 'computed', pathPrefix: 'packages/mobx/src/', maxResults: 10},
        ],
        [
          'mobx-reaction-log',
          null,
          `(globalThis as any).__DEV__ = false;\nimport { observable, reaction, runInAction } from './packages/mobx/src/mobx';\nexport function run(steps: number[]) { const box = observable({ val: 0 }); const log: number[] = []; const dispose = reaction(() => box.val, v => log.push(v)); for (const s of steps) runInAction(() => { box.val += s; }); dispose(); return log; }\n`,
          [[2, 5, -1]],
          {prefix: 'packages/mobx/src/api/', glob: '*.ts', maxEntries: 35},
          {query: 'export function reaction', pathPrefix: 'packages/mobx/src/', maxResults: 10},
        ],
      ],
    },
    {
      repo: 'tnfe__limu',
      subdirs: null,
      priorityPaths: ['src', 'test'],
      includeTests: true,
      includeDocs: true,
      includeBenchmarks: true,
      maxFiles: 200,
      isTs: true,
      tasks: [
        [
          'limu-produce-a',
          'w6-trackC-js:limu-produce',
          `import { produce } from './src/index';\nexport function run(state: any) { const next = produce(state, (d: any) => { d.items.push(4); d.meta.active = true; }); return { next, sameMeta: next.meta === state.meta, sameExtra: next.extra === state.extra }; }\n`,
          [{items: [1, 2, 3], meta: {active: false}, extra: {keep: 1}}],
          {prefix: 'src/core/', glob: '*.ts', maxEntries: 30},
          {query: 'export function produce', pathPrefix: 'src/', maxResults: 10},
        ],
        [
          'limu-produce-b',
          'w6-trackC-js:limu-produce',
          `import { produce } from './src/index';\nexport function run(state: any) { const next = produce(state, (d: any) => { d.extra.keep = 9; }); return { next, sameMeta: next.meta === state.meta, sameExtra: next.extra === state.extra }; }\n`,
          [{items: [1, 2, 3], meta: {active: false}, extra: {keep: 1}}],
          {prefix: 'src/core/', glob: '*.ts', maxEntries: 30},
          {query: 'createDraft', pathPrefix: 'src/', maxResults: 10},
        ],
        [
          'limu-draft-finish',
          null,
          `import { createDraft, finishDraft } from './src/index';\nexport function run(obj: any) { const d = createDraft(obj); d.count += 5; return finishDraft(d); }\n`,
          [{count: 10, label: 'ok'}],
          {prefix: 'src/core/', glob: '*.ts', maxEntries: 30},
          {query: 'finishDraft', pathPrefix: 'src/', maxResults: 10},
        ],
      ],
    },
    {
      repo: 'panva__jose',
      subdirs: null,
      priorityPaths: ['src', 'test'],
      includeTests: true,
      includeDocs: true,
      maxFiles: 220,
      isTs: true,
      tasks: [
        [
          'jose-base64url-a',
          'w6-trackC-js:jose-b64u',
          `import * as b64u from './src/util/base64url';\nexport function run(s: string) { const enc = b64u.encode(s); const dec = new TextDecoder().decode(b64u.decode(enc)); return { enc, dec }; }\n`,
          ['wave6-token-payload'],
          {prefix: 'src/util/', glob: '*.ts', maxEntries: 30},
          {query: 'encode', pathPrefix: 'src/util/', maxResults: 10},
        ],
        [
          'jose-base64url-b',
          'w6-trackC-js:jose-b64u',
          `import { decodeJwt } from './src/index';\nexport function run(jwt: string) { return decodeJwt(jwt); }\n`,
          ['eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJhZGEiLCJyb2xlIjoiYWRtaW4ifQ.sig'],
          {prefix: 'src/jwt/', glob: '*.ts', maxEntries: 30},
          {query: 'decodeJwt', pathPrefix: 'src/', maxResults: 10},
        ],
        [
          'jose-protected-hdr',
          null,
          `import { decodeProtectedHeader } from './src/index';\nexport function run(jwt: string) { return decodeProtectedHeader(jwt); }\n`,
          ['eyJhbGciOiJFUzI1NiIsImtpZCI6ImstMSJ9.e30.sig'],
          {prefix: 'src/util/', glob: '*.ts', maxEntries: 30},
          {query: 'decodeProtectedHeader', pathPrefix: 'src/', maxResults: 10},
        ],
      ],
    },
    {
      repo: 'Yomguithereal__mnemonist',
      subdirs: null,
      priorityPaths: ['lru-cache.js', 'trie.js', 'heap.js', 'default-map.js', 'utils'],
      includeTests: true,
      includeDocs: true,
      includeBenchmarks: true,
      maxFiles: 200,
      isTs: false,
      tasks: [
        [
          'lru-cache-a',
          'w6-trackC-js:mnemonist-lru',
          `const LRUCache = require('./lru-cache.js');\nexport function run(cap, ops) { const c = new LRUCache(cap); for (const [k, v] of ops) c.set(k, v); return Array.from(c.entries()); }\n`,
          [2, [['a', 1], ['b', 2], ['c', 3]]],
          {prefix: '', glob: '*.js', maxEntries: 40},
          {query: 'LRUCache', pathPrefix: '', maxResults: 10},
        ],
        [
          'lru-cache-b',
          'w6-trackC-js:mnemonist-lru',
          `const LRUCache = require('./lru-cache.js');\nexport function run(cap, ops) { const c = new LRUCache(cap); for (const [k, v] of ops) { c.set(k, v); c.get('a'); } return Array.from(c.entries()); }\n`,
          [2, [['a', 1], ['b', 2], ['c', 3]]],
          {prefix: '', glob: '*.js', maxEntries: 40},
          {query: 'LRUCache', pathPrefix: '', maxResults: 10},
        ],
        [
          'trie-prefix',
          null,
          `const Trie = require('./trie.js');\nexport function run(words, pfx) { const t = new Trie(); for (const w of words) t.add(w); return t.find(pfx).sort(); }\n`,
          [['alpha', 'alpine', 'beta', 'altitude'], 'al'],
          {prefix: '', glob: '*.js', maxEntries: 40},
          {query: 'function Trie', pathPrefix: '', maxResults: 10},
        ],
      ],
    },
    {
      repo: 'messageformat__messageformat',
      subdirs: null,
      priorityPaths: ['mf1/packages/core/src'],
      includeTests: true,
      includeDocs: false,
      maxFiles: 220,
      isTs: true,
      tasks: [
        [
          'mf-plural-a',
          'w6-trackC-js:mf-plural',
          `import MessageFormat from './mf1/packages/core/src/messageformat';\nexport function run(count: number) { const mf = new MessageFormat('en'); const fn = mf.compile('{n, plural, one {# item} other {# items}}'); return fn({ n: count }); }\n`,
          [1],
          {prefix: 'mf1/packages/core/src/', glob: '*.ts', maxEntries: 35},
          {query: 'class MessageFormat', pathPrefix: 'mf1/packages/core/src/', maxResults: 10},
        ],
        [
          'mf-plural-b',
          'w6-trackC-js:mf-plural',
          `import MessageFormat from './mf1/packages/core/src/messageformat';\nexport function run(count: number) { const mf = new MessageFormat('en'); const fn = mf.compile('{n, plural, one {# item} other {# items}}'); return fn({ n: count }); }\n`,
          [5],
          {prefix: 'mf1/packages/core/src/', glob: '*.ts', maxEntries: 35},
          {query: 'compile', pathPrefix: 'mf1/packages/core/src/', maxResults: 10},
        ],
        [
          'mf-select',
          null,
          `import MessageFormat from './mf1/packages/core/src/messageformat';\nexport function run(role: string) { const mf = new MessageFormat('en'); const fn = mf.compile('{role, select, admin {Full access} other {Read only}}'); return fn({ role }); }\n`,
          ['admin'],
          {prefix: 'mf1/packages/core/src/', glob: '*.ts', maxEntries: 35},
          {query: 'compile', pathPrefix: 'mf1/packages/core/src/', maxResults: 10},
        ],
      ],
    },
    {
      repo: 'TanStack__virtual',
      subdirs: null,
      priorityPaths: ['packages/virtual-core/src'],
      includeTests: true,
      includeDocs: true,
      maxFiles: 260,
      isTs: true,
      tasks: [
        [
          'virtual-range-a',
          'w6-trackC-js:tanstack-virtual',
          `import { defaultRangeExtractor } from './packages/virtual-core/src/index';\nexport function run(startIndex: number, endIndex: number) { return defaultRangeExtractor({ startIndex, endIndex, overscan: 2, count: 20 }); }\n`,
          [4, 8],
          {prefix: 'packages/virtual-core/src/', glob: '*.ts', maxEntries: 30},
          {query: 'defaultRangeExtractor', pathPrefix: 'packages/virtual-core/src/', maxResults: 10},
        ],
        [
          'virtual-range-b',
          'w6-trackC-js:tanstack-virtual',
          `import { defaultRangeExtractor } from './packages/virtual-core/src/index';\nexport function run(startIndex: number, endIndex: number) { return defaultRangeExtractor({ startIndex, endIndex, overscan: 0, count: 20 }); }\n`,
          [4, 8],
          {prefix: 'packages/virtual-core/src/', glob: '*.ts', maxEntries: 30},
          {query: 'defaultRangeExtractor', pathPrefix: 'packages/virtual-core/src/', maxResults: 10},
        ],
        [
          'virtual-memo',
          null,
          `import { memo } from './packages/virtual-core/src/utils';\nexport function run(xs: number[]) { let calls = 0; const fn = memo(() => [xs.length], () => { calls++; return xs.reduce((a, b) => a + b, 0); }, { debug: false }); return [fn(), fn(), calls]; }\n`,
          [[3, 5, 7]],
          {prefix: 'packages/virtual-core/src/', glob: '*.ts', maxEntries: 30},
          {query: 'export function memo', pathPrefix: 'packages/virtual-core/src/', maxResults: 10},
        ],
      ],
    },
  ];

  for (const rspec of repoSpecs) {
    const repoLower = rspec.repo.toLowerCase();
    if (forbidden.repos.has(repoLower) || forbidden.wave4Repos.has(repoLower)) {
      console.error(`[Track C JS SKIP REPO] ${rspec.repo}: blocked by RealExecBench/eval/Wave4`);
      continue;
    }
    let baseFiles;
    try {
      baseFiles = loadOssJsFiles(rspec.repo, {
        subdirs: rspec.subdirs,
        priorityPaths: rspec.priorityPaths,
        includeTests: rspec.includeTests,
        includeDocs: Boolean(rspec.includeDocs),
        includeBenchmarks: Boolean(rspec.includeBenchmarks),
        maxFiles: rspec.maxFiles,
      });
    } catch (err) {
      console.error(`[Track C JS SKIP REPO] ${rspec.repo}: ${err.message}`);
      continue;
    }
    const fc = Object.keys(baseFiles).length;
    if (fc <= ADAPTIVE_MANIFEST_FILE_THRESHOLD) {
      console.error(`[Track C JS SKIP REPO] ${rspec.repo}: only ${fc} files`);
      continue;
    }
    const slug = repoLower.replaceAll('__', '-').replaceAll('_', '-');
    const entryFile = rspec.isTs ? 'wave6_entry.ts' : 'wave6_entry.js';
    for (const [suffix, pairId, code, args, listReq, searchReq] of rspec.tasks) {
      const files = structuredClone(baseFiles);
      files[entryFile] = code;
      const taskId = `w6js-search-${slug}-${suffix}`;
      const family = `w6js-search:${rspec.repo}:${suffix}`;
      try {
        const row = await buildTrackCJsRow({
          taskId,
          family,
          pairId,
          repoName: rspec.repo,
          files,
          entryFile,
          entry: 'run',
          args,
          listReq,
          searchReq,
          forbidden,
        });
        rows.push(row);
        console.log(`  [Track C JS OK] ${taskId} files=${Object.keys(files).length} totEst=${row.metadata.totalContextTokensEst}`);
      } catch (err) {
        console.error(`  [Track C JS SKIP] ${taskId}: ${err.message}`);
      }
    }
  }

  return rows;
}

// ---------------------------------------------------------------------------
// Main CLI
// ---------------------------------------------------------------------------

async function main() {
  const {values} = parseArgs({
    options: {
      'out-dir': {type: 'string', default: DEFAULT_OUTPUT_DIR},
      'tracks': {type: 'string', default: 'A,B,C'},
      'limit-spa': {type: 'string', default: '0'},
    },
  });

  const outDir = path.resolve(values['out-dir']);
  fs.mkdirSync(outDir, {recursive: true});
  const wanted = new Set(String(values.tracks).split(',').map(s => s.trim().toUpperCase()));
  const limitSpa = Math.max(0, Number(values['limit-spa']) || 0);
  const forbidden = loadForbiddenReferences();

  const trackA = wanted.has('A') ? await buildTrackAJsTasks(forbidden) : [];
  const trackB = wanted.has('B') ? await buildTrackBJsTasks(forbidden, limitSpa) : [];
  const trackC = wanted.has('C') ? await buildTrackCJsTasks(forbidden) : [];

  const all = [...trackA, ...trackB, ...trackC];
  const seen = new Set();
  const uniqueRows = [];
  for (const r of all) {
    if (seen.has(r.id)) continue;
    seen.add(r.id);
    uniqueRows.push(r);
  }

  const outJsonl = path.join(outDir, 'js-tasks.jsonl');
  fs.writeFileSync(outJsonl, uniqueRows.map(r => JSON.stringify(r)).join('\n') + '\n', 'utf8');

  const summary = {
    schema: 'wave6-js-summary/1',
    generatedAt: new Date().toISOString(),
    totalTasks: uniqueRows.length,
    byTrack: {
      track_a_aliasing: trackA.length,
      track_b_browser_dom: trackB.length,
      track_c_code_search: trackC.length,
    },
    trackAFamilies: new Set(trackA.map(r => r.family)).size,
    trackBFamilies: new Set(trackB.map(r => r.family)).size,
    trackCRepos: new Set(trackC.map(r => r.metadata.ossRepo)).size,
    outJsonl,
  };
  fs.writeFileSync(path.join(outDir, 'js-summary.json'), JSON.stringify(summary, null, 2) + '\n', 'utf8');
  console.log(JSON.stringify(summary, null, 2));
}

main().catch(err => {
  console.error(err);
  process.exit(1);
});
