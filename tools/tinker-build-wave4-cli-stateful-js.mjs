#!/usr/bin/env node
/**
 * Wave 4 — Next-Gen Real-World Execution Data Builder (JS/TS).
 *
 * Builds >= 135 brand-new, genuinely executed, 2x deterministic, live-session-verified,
 * pre-exported JS/TS execution tasks exercising all four brand-new Environment Un-Limits:
 *   - Track A (`executionKind: "cli"`): Real-world OSS-backed JS/TS CLI tools, mini
 *     `node --test` runners, and DevOps/Unix CLI utilities reading `argv`, `stdin`, `env`,
 *     and virtual FS files, producing exact `exitCode`, `stdout`, `stderr`, and
 *     `expectedFinalWorld` — with counterfactual flag/stdin/FS pairs.
 *   - Track B (`worldMode: "stateful"`): Multi-step live stateful virtual-world
 *     workflows (`fs.mkdir`, `fs.writeText`, `fs.readText`, `fs.appendText`,
 *     `fs.rename`, `fs.unlink`, `fs.copyFile`, `fs.readdir`, `fs.exists`,
 *     `fs.isFile`, `fs.isDir`, `fs.stat`, `kv.get/set/delete/has/keys`,
 *     `env.get/has/keys`, plus `http.request` & `shell.exec`), verified against
 *     `initialWorld` + `expectedFinalWorld` — with counterfactual world-state pairs.
 *   - Track C (>120-file OSS repos using `code.list` + `code.search` + `code.load`):
 *     Real-world cached JS/TS OSS repositories with 130..420 files (strictly above
 *     `ADAPTIVE_MANIFEST_FILE_THRESHOLD = 120`), triggering the Adaptive Directory-Summary
 *     Manifest and demonstrating clean `code.list` / `code.search` -> `code.load` ->
 *     execution navigation within the 64,500-token context budget.
 *
 * Every emitted row is verified 2x independently through live `createTinkerSession` /
 * `createCliSession` replays, checked for `_is_preexported_row` compatibility, bounded
 * within 64,500 total context tokens / 19,500 max turn tokens, and audited for 5-axis
 * zero leakage against RealExecBench v1.
 */
import crypto from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';
import vm from 'node:vm';
import {isDeepStrictEqual} from 'node:util';
import {fileURLToPath} from 'node:url';

import {
  ADAPTIVE_MANIFEST_FILE_THRESHOLD,
  CODE_LIST_OPERATION,
  CODE_LOAD_OPERATION,
  CODE_SEARCH_OPERATION,
  WHOLE_FILE_LOAD_MAX_BYTES,
  analyzeSourceFile,
  chooseCanonicalCodeLoad,
  normalizeCodebaseSpec,
  resolveVirtualModulePath,
  transpileSingleModuleToCjs,
} from '../src/training/tinker-codebase.js';
import {
  TINKER_EXECUTION_SCHEMA,
  createCliSession,
  createStatefulWorld,
  createTinkerSession,
  encodeReadable,
  prepareTinkerTask,
} from '../src/training/tinker-execution.js';
import {realizeGraph} from '../src/training/graph.js';

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);
const REPO_ROOT = path.resolve(__dirname, '..');

const DEFAULT_REALEXEC_BENCHMARK = '/home/werg/tracing-js-self/runs/realexecbench-v1/benchmark.jsonl';
const DEFAULT_REALEXEC_MANIFEST = '/home/werg/tracing-js-self/runs/realexecbench-v1/manifest.json';
const DEFAULT_OUTPUT_DIR = path.join(REPO_ROOT, 'runs', 'wave4-nextgen-cli-stateful-search');
const OSS_CACHE_ROOTS = ['/tmp/oss-js-wave3-cache', '/tmp/oss-js-scale-cache'];

const MAX_CONTEXT_TOKENS = 64_500;
const MAX_INITIAL_PROMPT_TOKENS = 44_000;
const MAX_TURN_TOKENS = 19_500;

// ---------------------------------------------------------------------------
// Conservative token estimation & schema helpers (exact cl100k_base verified in merge/audit)
// ---------------------------------------------------------------------------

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
  return (
    row && typeof row === 'object' &&
    Array.isArray(row.messages) && row.messages.length > 0 &&
    typeof row.sourceHash === 'string' && row.sourceHash.length > 0 &&
    row.task && typeof row.task === 'object' &&
    typeof row.split_component === 'string' && row.split_component.length > 0
  );
}

function makeAssistantToolCall(op, args, callId, thinking = '') {
  const tool_calls = [{
    type: 'function',
    id: callId,
    function: {name: op, arguments: JSON.stringify({arguments: args})},
  }];
  if (thinking && thinking.trim()) {
    return {role: 'assistant', content: [{type: 'thinking', thinking: thinking.trim()}], tool_calls};
  }
  return {role: 'assistant', content: '', tool_calls};
}

function makeAssistantCompletion(action, thinking = '') {
  const block = '```json\n' + JSON.stringify(action) + '\n```';
  if (thinking && thinking.trim()) {
    return {
      role: 'assistant',
      content: [
        {type: 'thinking', thinking: thinking.trim()},
        {type: 'text', text: block},
      ],
    };
  }
  return {role: 'assistant', content: block};
}

// ---------------------------------------------------------------------------
// Zero-leakage forbidden sets loader
// ---------------------------------------------------------------------------

function loadRealExecBenchForbidden(benchmarkPath = DEFAULT_REALEXEC_BENCHMARK, manifestPath = DEFAULT_REALEXEC_MANIFEST) {
  const forbidden = {
    id: new Set(),
    family: new Set(),
    sourceHash: new Set(),
    split_component: new Set(),
    repo: new Set(),
  };
  if (fs.existsSync(benchmarkPath)) {
    for (const line of fs.readFileSync(benchmarkPath, 'utf8').split(/\r?\n/)) {
      if (!line.trim()) continue;
      const row = JSON.parse(line);
      for (const k of ['id', 'family', 'sourceHash', 'split_component']) {
        if (typeof row[k] === 'string' && row[k]) forbidden[k].add(row[k]);
      }
      for (const container of [row, row.metadata ?? {}, row.task ?? {}]) {
        for (const rk of ['repo', 'ossRepo', 'sourceRepo']) {
          if (typeof container[rk] === 'string' && container[rk]) forbidden.repo.add(container[rk]);
        }
      }
    }
  }
  if (fs.existsSync(manifestPath)) {
    const m = JSON.parse(fs.readFileSync(manifestPath, 'utf8'));
    for (const ids of Object.values(m.task_ids_by_track ?? {})) {
      for (const tid of ids) if (typeof tid === 'string' && tid) forbidden.id.add(tid);
    }
  }
  return forbidden;
}

function checkZeroLeakage(rows, forbidden) {
  const overlaps = {id: new Set(), family: new Set(), sourceHash: new Set(), split_component: new Set(), repo: new Set()};
  for (const r of rows) {
    for (const k of ['id', 'family', 'sourceHash', 'split_component']) {
      if (typeof r[k] === 'string' && forbidden[k].has(r[k])) overlaps[k].add(r[k]);
    }
    const repo = r.metadata?.ossRepo;
    if (typeof repo === 'string' && forbidden.repo.has(repo)) overlaps.repo.add(repo);
  }
  const counts = Object.fromEntries(Object.entries(overlaps).map(([k, s]) => [k, s.size]));
  return {
    passed: Object.values(counts).every(c => c === 0),
    overlapCounts: counts,
    overlaps: Object.fromEntries(Object.entries(overlaps).map(([k, s]) => [k, [...s].sort().slice(0, 10)])),
  };
}

// ---------------------------------------------------------------------------
// Cached OSS JS/TS repo loader
// ---------------------------------------------------------------------------

function findOssRepoDir(repoName) {
  for (const root of OSS_CACHE_ROOTS) {
    const p = path.join(root, repoName);
    if (fs.existsSync(p) && fs.statSync(p).isDirectory()) return p;
  }
  return null;
}

function loadOssJsFiles(repoName, {
  subdirs = ['src'],
  priorityPaths = [],
  includeTests = false,
  maxFiles = 280,
  maxFileBytes = 420_000,
} = {}) {
  const base = findOssRepoDir(repoName);
  if (!base) throw new Error(`Cached OSS JS repo not found: ${repoName}`);
  const files = {};
  const skipDirs = new Set([
    '.git', 'node_modules', 'dist', 'build', 'docs', 'doc', 'benchmark', 'benchmarks',
    'examples', 'example', 'coverage', '.github', 'scripts', 'tools', 'website', 'brand',
    ...(includeTests ? [] : ['test', 'tests', '__tests__', 'tst', 'spec', 'specs']),
  ]);

  function addFile(fp) {
    if (Object.keys(files).length >= maxFiles) return;
    if (!/\.(?:js|mjs|cjs|ts|json)$/.test(fp) || fp.endsWith('.d.ts')) return;
    if (!includeTests && (fp.includes('.test.') || fp.includes('.spec.') || fp.includes('.bench.'))) return;
    if (fs.statSync(fp).size > maxFileBytes) return;
    const rel = path.relative(base, fp).replaceAll(path.sep, '/');
    if (!(rel in files)) files[rel] = fs.readFileSync(fp, 'utf8');
  }

  function walk(dir, allowTestFiles = includeTests) {
    if (Object.keys(files).length >= maxFiles || !fs.existsSync(dir)) return;
    if (fs.statSync(dir).isFile()) {
      addFile(dir);
      return;
    }
    const entries = fs.readdirSync(dir, {withFileTypes: true}).sort((a, b) => a.name.localeCompare(b.name));
    for (const ent of entries) {
      if (Object.keys(files).length >= maxFiles) return;
      const full = path.join(dir, ent.name);
      if (ent.isDirectory()) {
        if (ent.name.startsWith('.') || skipDirs.has(ent.name)) continue;
        if (!allowTestFiles && ['test', 'tests', '__tests__', 'tst', 'spec'].includes(ent.name)) continue;
        walk(full, allowTestFiles);
      } else {
        addFile(full);
      }
    }
  }

  for (const pp of priorityPaths) walk(path.join(base, pp), includeTests);
  for (const sd of subdirs) {
    const target = sd === '.' ? base : path.join(base, sd);
    walk(target, includeTests || sd.includes('test'));
  }
  return files;
}

// ---------------------------------------------------------------------------
// Live Stateful Virtual World + CLI JS/TS Execution Harness
// ---------------------------------------------------------------------------

async function executeJsLive({
  source = null,
  files = null,
  entryFile = null,
  entry = 'run',
  args = [],
  executionKind = 'function',
  argv = [],
  stdinText = '',
  initialWorld = null,
  httpHandlers = [],
  shellHandlers = [],
}) {
  const world = createStatefulWorld(initialWorld ?? {});
  const httpQueue = structuredClone(httpHandlers);
  const shellQueue = structuredClone(shellHandlers);
  const recordedCalls = [];
  const nonWorldFixtureCalls = [];
  let stdout = '';
  let stderr = '';

  function throwWorldErr(errObj) {
    const e = new Error(errObj?.message ?? 'virtual world error');
    if (errObj?.name) e.name = errObj.name;
    throw e;
  }

  function worldCall(op, cargs) {
    const res = world.execute(op, cargs);
    recordedCalls.push({
      operation: op,
      arguments: structuredClone(cargs),
      status: res.status,
      result: structuredClone(res.value),
    });
    if (res.status === 'rejected') throwWorldErr(res.value);
    return res.value;
  }

  const vfs = {
    exists: p => Boolean(worldCall('fs.exists', [String(p)])),
    isFile: p => Boolean(worldCall('fs.isFile', [String(p)])),
    isDir: p => Boolean(worldCall('fs.isDir', [String(p)])),
    stat: p => worldCall('fs.stat', [String(p)]),
    readdir: p => worldCall('fs.readdir', [String(p)]),
    readText: p => worldCall('fs.readText', [String(p)]),
    writeText: (p, txt) => { worldCall('fs.writeText', [String(p), String(txt)]); },
    appendText: (p, txt) => { worldCall('fs.appendText', [String(p), String(txt)]); },
    mkdir: p => { worldCall('fs.mkdir', [String(p)]); },
    unlink: p => { worldCall('fs.unlink', [String(p)]); },
    rename: (a, b) => { worldCall('fs.rename', [String(a), String(b)]); },
    copyFile: (a, b) => { worldCall('fs.copyFile', [String(a), String(b)]); },
  };

  const vkv = {
    get: k => worldCall('kv.get', [String(k)]),
    set: (k, v) => { worldCall('kv.set', [String(k), v]); },
    delete: k => Boolean(worldCall('kv.delete', [String(k)])),
    has: k => Boolean(worldCall('kv.has', [String(k)])),
    keys: () => worldCall('kv.keys', []),
  };

  const venv = {
    get: (k, defVal = null) => {
      const v = worldCall('env.get', [String(k)]);
      return v === null || v === undefined ? defVal : v;
    },
    has: k => Boolean(worldCall('env.has', [String(k)])),
    keys: () => worldCall('env.keys', []),
  };

  const vhttp = {
    request: (url, method = 'GET', headers = {}, body = null) => {
      const plainHeaders = JSON.parse(JSON.stringify(headers ?? {}));
      const cleanArgs = [String(url), String(method).toUpperCase(), plainHeaders, body === undefined ? null : body];
      if (!httpQueue.length) throw new Error('Unexpected http.request: ' + JSON.stringify(cleanArgs));
      const spec = httpQueue.shift();
      const status = spec.status ?? 'fulfilled';
      const result = structuredClone(spec.result);
      const rec = {operation: 'http.request', arguments: cleanArgs, status, result};
      recordedCalls.push(rec);
      nonWorldFixtureCalls.push(structuredClone(rec));
      if (status === 'rejected') throwWorldErr(result);
      return result;
    },
  };

  const vshell = {
    exec: (command, cmdArgs = []) => {
      const payload = {command: String(command), args: Array.from(cmdArgs, String)};
      if (!shellQueue.length) throw new Error('Unexpected shell.exec: ' + JSON.stringify(payload));
      const spec = shellQueue.shift();
      const status = spec.status ?? 'fulfilled';
      const result = structuredClone(spec.result);
      const rec = {operation: 'shell.exec', arguments: [payload], status, result};
      recordedCalls.push(rec);
      nonWorldFixtureCalls.push(structuredClone(rec));
      if (status === 'rejected') throwWorldErr(result);
      return result;
    },
  };

  const sha256Hex = s => crypto.createHash('sha256').update(String(s)).digest('hex');

  const sandbox = {
    fs: vfs,
    kv: vkv,
    env: venv,
    http: vhttp,
    shell: vshell,
    sha256Hex,
    STDIN: stdinText,
    ARGV: [...argv],
    stdoutWrite: s => { stdout += String(s); },
    stderrWrite: s => { stderr += String(s); },
    console: {
      log: (...xs) => { stdout += xs.map(String).join(' ') + '\n'; },
      error: (...xs) => { stderr += xs.map(String).join(' ') + '\n'; },
    },
    Buffer,
    URL,
    URLSearchParams,
    TextEncoder,
    TextDecoder,
  };
  const ctx = vm.createContext(sandbox);

  let entryFn = null;
  if (files && entryFile) {
    const spec = normalizeCodebaseSpec({files, entryFile});
    const loadedFiles = new Set([spec.entryFile]);
    const loadedSymbols = new Set();
    const analysisCache = new Map();
    const moduleCache = new Map();
    let codeLoadActive = false;

    function maybeRecordLoad(relPath, symName) {
      if (!codeLoadActive) return;
      const req = chooseCanonicalCodeLoad(spec.files, relPath, symName, loadedFiles, loadedSymbols, analysisCache);
      if (req) {
        recordedCalls.push({operation: CODE_LOAD_OPERATION, arguments: [req], status: 'fulfilled', result: null});
      }
    }

    function loadMod(relPath) {
      if (moduleCache.has(relPath)) return moduleCache.get(relPath);
      const cjs = transpileSingleModuleToCjs(spec.files[relPath], relPath);
      const mod = {exports: {}, id: relPath, filename: relPath};
      moduleCache.set(relPath, mod.exports);
      const localReq = specStr => {
        const resolved = resolveVirtualModulePath(spec.files, relPath, specStr);
        if (!resolved) throw new Error(`Cannot find virtual module '${specStr}' from '${relPath}'`);
        if (codeLoadActive) maybeRecordLoad(resolved, null);
        return loadMod(resolved);
      };
      const wrapper = new vm.Script(
        `(function(exports, require, module, __filename, __dirname) {\n${cjs}\n})`,
        {filename: relPath},
      ).runInContext(ctx, {timeout: 10000});
      const dir = path.posix.dirname(relPath);
      wrapper(mod.exports, localReq, mod, relPath, dir === '.' ? '' : dir);
      const rawExp = mod.exports;
      const wrapped = (rawExp && typeof rawExp === 'object' && !loadedFiles.has(relPath))
        ? new Proxy(rawExp, {
            get(target, prop, receiver) {
              if (codeLoadActive && typeof prop === 'string' && prop !== '__esModule' && prop !== 'then' && Object.hasOwn(target, prop)) {
                maybeRecordLoad(relPath, prop);
              }
              return Reflect.get(target, prop, receiver);
            },
          })
        : rawExp;
      moduleCache.set(relPath, wrapped);
      return wrapped;
    }

    // Bootstrap entry (collect static non-entry deps touched during runtime!)
    const entryExp = loadMod(spec.entryFile);
    // Also record loads for static non-entry modules imported by entry when invoked
    const importedRelPaths = [...moduleCache.keys()].filter(p => p !== spec.entryFile);
    entryFn = entryExp[entry] ?? (typeof entryExp === 'function' ? entryExp : null);
    if (typeof entryFn !== 'function') throw new Error(`Entry '${entry}' not found in ${entryFile}`);

    codeLoadActive = true;
    // Emit causal code.load for the entry's direct helper/library modules (up to 4 compact loads)
    for (const p of importedRelPaths.slice(0, 4)) {
      maybeRecordLoad(p, null);
    }
  } else {
    const cjs = transpileSingleModuleToCjs(source, 'main.js');
    const mod = {exports: {}};
    const wrapper = new vm.Script(
      `(function(exports, module) {\n${cjs}\nif (typeof ${entry} === 'function') module.exports.${entry} = ${entry};\n})`,
      {filename: 'main.js'},
    ).runInContext(ctx, {timeout: 10000});
    wrapper(mod.exports, mod);
    entryFn = mod.exports[entry];
    if (typeof entryFn !== 'function') throw new Error(`Entry '${entry}' not found in source`);
  }

  if (executionKind === 'cli') {
    let exitCode = 0;
    try {
      const ret = await entryFn(argv.slice(1), stdinText);
      if (Number.isInteger(ret)) exitCode = ret;
    } catch (err) {
      stderr += `${err?.name ?? 'Error'}: ${err?.message ?? String(err)}\n`;
      exitCode = 1;
    }
    return {
      kind: 'cli',
      exitCode,
      stdout,
      stderr,
      recordedCalls,
      nonWorldFixtureCalls,
      finalWorld: world.snapshot(),
    };
  } else {
    const callArgs = structuredClone(args);
    let expectedOutcome;
    try {
      const val = await entryFn(...callArgs);
      expectedOutcome = {
        kind: 'return',
        arguments: encodeReadable(callArgs),
        value: encodeReadable(val),
      };
    } catch (err) {
      expectedOutcome = {
        kind: 'throw',
        arguments: encodeReadable(callArgs),
        value: {name: err?.name ?? 'Error', message: err?.message ?? String(err)},
      };
    }
    return {
      kind: expectedOutcome.kind,
      expectedOutcome,
      recordedCalls,
      nonWorldFixtureCalls,
      finalWorld: world.snapshot(),
    };
  }
}

async function replayAndVerifyTwice(task, messages, {isCli}) {
  const grades = [];
  for (let runIdx = 0; runIdx < 2; runIdx++) {
    const prepared = await prepareTinkerTask(task, {traceFormat: 'actions-only'});
    const sess = isCli ? createCliSession(prepared) : createTinkerSession(prepared);
    try {
      const initLen = sess.messages.length;
      if (!isDeepStrictEqual(messages.slice(0, initLen), sess.messages)) {
        throw new Error(`Replay #${runIdx + 1}: initial prompt mismatch`);
      }
      let idx = initLen;
      let genTok = 0;
      while (idx < messages.length) {
        const msg = messages[idx++];
        if (msg.role !== 'assistant') throw new Error(`Replay #${runIdx + 1}: expected assistant at ${idx - 1}`);
        genTok += messageTokens(msg);
        const stepRes = await sess.step(msg, genTok);
        if (stepRes.done) {
          if (!stepRes.grade.success || !stepRes.grade.complete) {
            throw new Error(`Replay #${runIdx + 1}: failed grade=${JSON.stringify(stepRes.grade)}`);
          }
          if (idx !== messages.length) throw new Error(`Replay #${runIdx + 1}: trailing messages after done`);
        } else {
          for (const obs of stepRes.messages) {
            if (idx >= messages.length || !isDeepStrictEqual(messages[idx], obs)) {
              throw new Error(`Replay #${runIdx + 1}: observation mismatch at msg ${idx}`);
            }
            idx++;
          }
        }
      }
      const fin = sess.grade();
      if (!fin.success || !fin.complete) throw new Error(`Replay #${runIdx + 1}: incomplete grade=${JSON.stringify(fin)}`);
      grades.push(fin);
    } finally {
      sess.close();
    }
  }
  if (!isDeepStrictEqual(grades[0], grades[1])) throw new Error('2x live replay grades differed');
  return grades[0];
}

async function buildVerifiedJsLiveRow({
  taskId,
  family,
  track,
  splitComponent,
  source = null,
  files = null,
  entryFile = null,
  entry = 'run',
  args = [],
  executionKind = 'function',
  argv = [],
  stdinText = '',
  worldMode = 'scripted',
  initialWorld = null,
  httpHandlers = [],
  shellHandlers = [],
  declaredTools = [],
  extraMeta = {},
}) {
  const run1 = await executeJsLive({
    source, files, entryFile, entry, args, executionKind, argv, stdinText, initialWorld, httpHandlers, shellHandlers,
  });
  const run2 = await executeJsLive({
    source, files, entryFile, entry, args, executionKind, argv, stdinText, initialWorld, httpHandlers, shellHandlers,
  });
  if (JSON.stringify(run1) !== JSON.stringify(run2)) {
    throw new Error(`${taskId}: non-deterministic live execution across 2 runs`);
  }

  let expectedFinalWorld = undefined;
  if (worldMode === 'stateful') {
    const iw = initialWorld ?? {};
    const snap = run1.finalWorld;
    expectedFinalWorld = {};
    if (iw.fs !== undefined || Object.keys(snap.fs).length > 0) expectedFinalWorld.fs = snap.fs;
    if (iw.kv !== undefined || Object.keys(snap.kv).length > 0) expectedFinalWorld.kv = snap.kv;
  }

  const decl = new Set(declaredTools);
  for (const c of run1.nonWorldFixtureCalls) decl.add(c.operation);

  const task = {
    id: taskId,
    family,
    entry,
    executionMode: 'native',
    args: encodeReadable(args),
    fixture: {calls: run1.nonWorldFixtureCalls},
  };
  if (files && entryFile) {
    task.files = files;
    task.entryFile = entryFile;
  } else {
    task.source = source;
  }
  if (executionKind === 'cli') {
    task.executionKind = 'cli';
    task.argv = [...argv];
    task.stdin = stdinText;
    task.expectedCli = {exitCode: run1.exitCode, stdout: run1.stdout, stderr: run1.stderr};
  } else {
    task.expectedOutcome = run1.expectedOutcome;
  }
  if (worldMode === 'stateful') {
    task.worldMode = 'stateful';
    task.initialWorld = structuredClone(initialWorld ?? {});
    task.expectedFinalWorld = expectedFinalWorld;
  }
  if (decl.size > 0) task.declaredTools = [...decl].sort();

  const prepared = await prepareTinkerTask(task, {traceFormat: 'actions-only'});
  const sess = executionKind === 'cli' ? createCliSession(prepared) : createTinkerSession(prepared);
  const messages = structuredClone(sess.messages);
  try {
    let callSeq = 0;
    for (const rec of run1.recordedCalls) {
      callSeq++;
      const op = rec.operation;
      const cargs = encodeReadable(rec.arguments);
      const cid = 'call_' + callSeq;
      let think;
      if (op === CODE_LOAD_OPERATION) {
        const req = rec.arguments[0];
        think = `Load ${req.path}` + (req.symbol ? ` (${req.symbol})` : '') + ' to inspect imported module.';
      } else if (op.startsWith('fs.') || op.startsWith('kv.') || op.startsWith('env.')) {
        think = `Execute stateful world op ${op}(${rec.arguments.map(a => JSON.stringify(a).slice(0, 50)).join(', ')}).`;
      } else {
        think = `Invoke external operation ${op}.`;
      }
      const asst = makeAssistantToolCall(op, cargs, cid, think);
      const stepRes = await sess.step(asst, 0);
      if (stepRes.done) throw new Error(`${taskId}: early done at call #${callSeq} (${op}): ${JSON.stringify(stepRes.grade)}`);
      messages.push(asst, ...stepRes.messages);
    }

    let compAction;
    let compThink;
    if (executionKind === 'cli') {
      compAction = {type: 'complete', kind: 'cli', exitCode: run1.exitCode, stdout: run1.stdout, stderr: run1.stderr};
      compThink = `CLI exited with exitCode=${run1.exitCode}, stdout=${run1.stdout.length}B, stderr=${run1.stderr.length}B.`;
    } else {
      const eo = run1.expectedOutcome;
      compAction = {type: 'complete', kind: eo.kind, arguments: eo.arguments, value: eo.value};
      compThink = `Execution finished (${eo.kind}); final virtual world state verified.`;
    }
    const finalAsst = makeAssistantCompletion(compAction, compThink);
    const fin = await sess.step(finalAsst, 0);
    if (!fin.done || !fin.grade.success || !fin.grade.complete) {
      throw new Error(`${taskId}: completion failed: ${JSON.stringify(fin.grade)}`);
    }
    messages.push(finalAsst);
  } finally {
    sess.close();
  }

  const {total: totalTok, maxTurn: maxTurnTok, initPrompt: initPromptTok} = episodeTokenStats(messages);
  if (totalTok > MAX_CONTEXT_TOKENS || maxTurnTok > MAX_TURN_TOKENS || initPromptTok > MAX_INITIAL_PROMPT_TOKENS) {
    throw new Error(`${taskId}: token budget exceeded (total=${totalTok}, init=${initPromptTok}, maxTurn=${maxTurnTok})`);
  }

  const grade = await replayAndVerifyTwice(prepared.task, messages, {isCli: executionKind === 'cli'});
  const lang = prepared.task.language ?? (entryFile && /\.(?:ts|tsx|mts|cts)$/i.test(entryFile) ? 'ts' : 'js');

  const row = {
    schema: TINKER_EXECUTION_SCHEMA,
    id: prepared.id,
    family: prepared.family,
    sourceHash: prepared.sourceHash,
    split_component: splitComponent,
    task: prepared.task,
    messages,
    metadata: {
      wave: 'wave4',
      track,
      language: lang,
      executionKind,
      worldMode,
      sourceVerified: true,
      replayVerified2x: true,
      initialPromptTokens: initPromptTok,
      totalContextTokens: totalTok,
      maxTurnTokens: maxTurnTok,
      externalCalls: grade.expectedExternalCalls,
      codeLoadCalls: grade.codeLoadCalls ?? 0,
      worldCalls: grade.worldCalls ?? 0,
      fileCount: files ? Object.keys(files).length : 1,
      ...extraMeta,
    },
  };
  if (!isPreexportedRow(row)) throw new Error(`${taskId}: failed isPreexportedRow`);
  return row;
}

// ---------------------------------------------------------------------------
// TRACK A — JS/TS Real-World CLI & Mini `node --test` Runner Tasks
// ---------------------------------------------------------------------------

async function buildTrackAJsTasks() {
  const rows = [];
  async function add(spec) {
    try {
      rows.push(await buildVerifiedJsLiveRow({track: 'track_a_cli', ...spec}));
    } catch (err) {
      console.error(`[Track A JS SKIP] ${spec.taskId}: ${err.name}: ${err.message}`);
    }
  }

  // --- A1: 12 Real OSS Library-Backed Multi-File JS/TS CLI Tools ---
  const ossCliSpecs = [
    // 1. json5
    {
      repo: 'json5__json5',
      subdirs: ['lib'],
      family: 'w4js-cli-json5-parse',
      entryFile: 'cli.js',
      cliCode: `const JSON5 = require('./lib/index.js');
export function main(argv, stdin) {
  let outPath = null;
  let key = null;
  for (let i = 0; i < argv.length; i++) {
    if (argv[i] === '--out') outPath = argv[++i];
    else if (argv[i] === '--key') key = argv[++i];
    else { stderrWrite('unknown flag: ' + argv[i] + '\\n'); return 2; }
  }
  let obj;
  try { obj = JSON5.parse(stdin); } catch (e) { stderrWrite('parse error: ' + e.message + '\\n'); return 2; }
  const val = key ? obj[key] : obj;
  if (key && val === undefined) { stderrWrite('missing key: ' + key + '\\n'); return 1; }
  const out = JSON.stringify(val) + '\\n';
  if (outPath) fs.writeText(outPath, out);
  stdoutWrite(out);
  return 0;
}
`,
      cases: [
        ['ok-write', ['json5q', '--key', 'port', '--out', '/tmp/port.json'], '{ /* svc */ host: "0.0.0.0", port: 9000, }', {fs: {}}, 'stateful'],
        ['missing-key', ['json5q', '--key', 'tls'], '{ host: "0.0.0.0", port: 9000 }', null, 'scripted'],
        ['syntax-err', ['json5q'], '{ host: [1, 2 }', null, 'scripted'],
      ],
    },
    // 2. cRonstrue
    {
      repo: 'bradymholt__cRonstrue',
      subdirs: ['src'],
      family: 'w4js-cli-cronstrue-explain',
      entryFile: 'cli.ts',
      cliCode: `import cronstrue from './src/cronstrue';
export function main(argv: string[], _stdin: string): number {
  let use24 = false;
  let expr = '';
  for (let i = 0; i < argv.length; i++) {
    if (argv[i] === '--24h') use24 = true;
    else if (argv[i].startsWith('-')) { stderrWrite('unknown flag: ' + argv[i] + '\\n'); return 2; }
    else expr = argv[i];
  }
  if (!expr) { stderrWrite('missing cron expression\\n'); return 2; }
  try {
    stdoutWrite(cronstrue.toString(expr, {use24HourTimeFormat: use24}) + '\\n');
    return 0;
  } catch (e: any) {
    stderrWrite('invalid cron: ' + String(e) + '\\n');
    return 2;
  }
}
`,
      cases: [
        ['valid-24h', ['cronexplain', '--24h', '30 14 * * 1-5'], '', null, 'scripted'],
        ['valid-12h', ['cronexplain', '30 14 * * 1-5'], '', null, 'scripted'],
        ['invalid-cron', ['cronexplain', 'not a cron'], '', null, 'scripted'],
      ],
    },
    // 3. microdiff
    {
      repo: 'AsyncBanana__microdiff',
      subdirs: ['.'],
      family: 'w4js-cli-microdiff-cmp',
      entryFile: 'cli.ts',
      cliCode: `import diff from './index';
export function main(argv: string[], _stdin: string): number {
  let failOnDiff = false;
  let outPath: string | null = null;
  const pos: string[] = [];
  for (let i = 0; i < argv.length; i++) {
    if (argv[i] === '--fail-on-diff') failOnDiff = true;
    else if (argv[i] === '--out') outPath = argv[++i];
    else pos.push(argv[i]);
  }
  if (pos.length !== 2) { stderrWrite('usage: jdiff a.json b.json\\n'); return 2; }
  const a = JSON.parse(fs.readText(pos[0]));
  const b = JSON.parse(fs.readText(pos[1]));
  const d = diff(a, b);
  const txt = JSON.stringify(d) + '\\n';
  if (outPath) fs.writeText(outPath, txt);
  stdoutWrite(txt);
  return failOnDiff && d.length > 0 ? 1 : 0;
}
`,
      cases: [
        ['diff-found-fail', ['jdiff', '--fail-on-diff', '--out', '/tmp/d.json', '/a.json', '/b.json'], '', {fs: {'/a.json': '{"v":1,"ok":true}', '/b.json': '{"v":2,"ok":true}'}}, 'stateful'],
        ['identical-exit0', ['jdiff', '--fail-on-diff', '/a.json', '/b.json'], '', {fs: {'/a.json': '{"v":1}', '/b.json': '{"v":1}'}}, 'stateful'],
      ],
    },
    // 4. Starcounter-Jack JSON-Patch
    {
      repo: 'Starcounter-Jack__JSON-Patch',
      subdirs: ['src'],
      family: 'w4js-cli-jsonpatch-apply',
      entryFile: 'cli.ts',
      cliCode: `import {applyPatch} from './src/core';
export function main(argv: string[], stdin: string): number {
  let filePath = '';
  let writeBack = false;
  for (let i = 0; i < argv.length; i++) {
    if (argv[i] === '--file') filePath = argv[++i];
    else if (argv[i] === '--write') writeBack = true;
  }
  const doc = JSON.parse(fs.readText(filePath));
  const ops = JSON.parse(stdin);
  try {
    const res = applyPatch(doc, ops, true, false).newDocument;
    const out = JSON.stringify(res) + '\\n';
    if (writeBack) fs.writeText(filePath, out);
    stdoutWrite(out);
    return 0;
  } catch (e: any) {
    stderrWrite('patch failed: ' + (e.name || 'Error') + '\\n');
    return 1;
  }
}
`,
      cases: [
        ['apply-write', ['jpatch', '--file', '/cfg.json', '--write'], '[{"op":"replace","path":"/replicas","value":5},{"op":"add","path":"/canary","value":true}]', {fs: {'/cfg.json': '{"replicas":2}'}}, 'stateful'],
        ['test-op-fail', ['jpatch', '--file', '/cfg.json'], '[{"op":"test","path":"/replicas","value":99},{"op":"replace","path":"/replicas","value":5}]', {fs: {'/cfg.json': '{"replicas":2}'}}, 'stateful'],
      ],
    },
    // 5. microsoft jsonc-parser
    {
      repo: 'microsoft__jsonc-parser',
      subdirs: ['src'],
      family: 'w4js-cli-jsonc-lint',
      entryFile: 'cli.ts',
      cliCode: `import {parse} from './src/main';
export function main(argv: string[], stdin: string): number {
  let disallowTrailing = false;
  let outPath: string | null = null;
  for (let i = 0; i < argv.length; i++) {
    if (argv[i] === '--no-trailing') disallowTrailing = true;
    else if (argv[i] === '--out') outPath = argv[++i];
  }
  const errors: any[] = [];
  const doc = parse(stdin, errors, {allowTrailingComma: !disallowTrailing});
  if (errors.length > 0) {
    stderrWrite('jsonc errors: ' + errors.length + '\\n');
    return 1;
  }
  const out = JSON.stringify(doc) + '\\n';
  if (outPath) fs.writeText(outPath, out);
  stdoutWrite(out);
  return 0;
}
`,
      cases: [
        ['allow-trailing-ok', ['jsonc', '--out', '/out/clean.json'], '{\n // comment\n "a": 1,\n}\n', {fs: {}}, 'stateful'],
        ['no-trailing-fail', ['jsonc', '--no-trailing'], '{\n // comment\n "a": 1,\n}\n', null, 'scripted'],
      ],
    },
    // 6. fastify fast-uri
    {
      repo: 'fastify__fast-uri',
      subdirs: ['lib', '.'],
      family: 'w4js-cli-fasturi-tool',
      entryFile: 'cli.js',
      cliCode: `const uri = require('./index.js');
export function main(argv, _stdin) {
  const cmd = argv[0];
  if (cmd === 'parse') {
    const p = uri.parse(argv[1]);
    stdoutWrite(JSON.stringify({scheme: p.scheme, host: p.host, port: p.port ?? null, path: p.path}) + '\\n');
    return 0;
  }
  if (cmd === 'resolve') {
    stdoutWrite(uri.resolve(argv[1], argv[2]) + '\\n');
    return 0;
  }
  stderrWrite('unknown cmd: ' + String(cmd) + '\\n');
  return 2;
}
`,
      cases: [
        ['parse-url', ['urictl', 'parse', 'https://api.example.com:8443/v2/items'], '', null, 'scripted'],
        ['resolve-rel', ['urictl', 'resolve', 'https://example.com/a/b/c', '../d?x=1'], '', null, 'scripted'],
        ['bad-cmd', ['urictl', 'bogus'], '', null, 'scripted'],
      ],
    },
    // 7. d3-format
    {
      repo: 'd3__d3-format',
      subdirs: ['src'],
      family: 'w4js-cli-d3format-nums',
      entryFile: 'cli.js',
      cliCode: `import {format} from './src/index.js';
export function main(argv, stdin) {
  let spec = ',.2f';
  for (let i = 0; i < argv.length; i++) {
    if (argv[i] === '--spec') spec = argv[++i];
  }
  let fmt;
  try { fmt = format(spec); } catch (e) { stderrWrite('bad spec: ' + e.message + '\\n'); return 2; }
  for (const ln of stdin.split(/\\r?\\n/).filter(Boolean)) {
    const n = Number(ln.trim());
    if (Number.isNaN(n)) { stderrWrite('nan: ' + ln + '\\n'); return 1; }
    stdoutWrite(fmt(n) + '\\n');
  }
  return 0;
}
`,
      cases: [
        ['currency-ok', ['numfmt', '--spec', '$,.2f'], '1234.5\n99\n', null, 'scripted'],
        ['percent-ok', ['numfmt', '--spec', '.1%'], '0.125\n0.5\n', null, 'scripted'],
        ['nan-err', ['numfmt', '--spec', ',.2f'], '12.3\nxyz\n', null, 'scripted'],
      ],
    },
    // 8. jshttp media-typer
    {
      repo: 'jshttp__media-typer',
      subdirs: ['src'],
      family: 'w4js-cli-mediatyper',
      entryFile: 'cli.ts',
      cliCode: `import {parse} from './src/index';
export function main(argv: string[], _stdin: string): number {
  const raw = argv[0] || '';
  const reqType = argv[1] || '';
  try {
    const p = parse(raw);
    stdoutWrite(JSON.stringify(p) + '\\n');
    if (reqType && p.type !== reqType) {
      stderrWrite('expected type ' + reqType + ', got ' + p.type + '\\n');
      return 1;
    }
    return 0;
  } catch (e: any) {
    stderrWrite('invalid media type\\n');
    return 2;
  }
}
`,
      cases: [
        ['valid-match', ['mimechk', 'application/vnd.api+json', 'application'], '', null, 'scripted'],
        ['type-mismatch', ['mimechk', 'text/plain', 'application'], '', null, 'scripted'],
        ['invalid-mime', ['mimechk', 'not_a_mime'], '', null, 'scripted'],
      ],
    },
    // 9. Hexagon croner
    {
      repo: 'Hexagon__croner',
      subdirs: ['src'],
      family: 'w4js-cli-croner-runs',
      entryFile: 'cli.ts',
      cliCode: `import {Cron} from './src/croner';
export function main(argv: string[], _stdin: string): number {
  const expr = argv[0];
  const fromIso = argv[1] || '2025-01-01T00:00:00Z';
  const count = Number(argv[2] || '2');
  try {
    const job = new Cron(expr, {timezone: 'UTC'});
    let cur = new Date(fromIso);
    for (let i = 0; i < count; i++) {
      const nxt = job.nextRun(cur);
      if (!nxt) break;
      stdoutWrite(nxt.toISOString() + '\\n');
      cur = new Date(nxt.getTime() + 1000);
    }
    return 0;
  } catch (e: any) {
    stderrWrite('cron error: ' + e.message + '\\n');
    return 2;
  }
}
`,
      cases: [
        ['valid-next2', ['cronercli', '0 */4 * * *', '2025-06-01T00:00:00Z', '2'], '', null, 'scripted'],
        ['invalid-expr', ['cronercli', '* * * * * * * *'], '', null, 'scripted'],
      ],
    },
    // 10. Rich-Harris devalue
    {
      repo: 'Rich-Harris__devalue',
      subdirs: ['src'],
      family: 'w4js-cli-devalue-codec',
      entryFile: 'cli.js',
      cliCode: `import {stringify, parse} from './src/index.js';
export function main(argv, stdin) {
  const mode = argv[0];
  const outPath = argv[1] || null;
  if (mode === 'encode') {
    const s = stringify(JSON.parse(stdin));
    if (outPath) fs.writeText(outPath, s);
    stdoutWrite(s + '\\n');
    return 0;
  }
  if (mode === 'decode') {
    const v = parse(stdin.trim());
    stdoutWrite(JSON.stringify(v) + '\\n');
    return 0;
  }
  stderrWrite('usage: deval encode|decode\\n');
  return 2;
}
`,
      cases: [
        ['encode-write', ['deval', 'encode', '/tmp/s.dv'], '{"tags":["a","b"],"n":7}', {fs: {}}, 'stateful'],
        ['decode-stdin', ['deval', 'decode'], '[{"a":1,"b":2},42,"ok"]', null, 'scripted'],
      ],
    },
    // 11. jmespath
    {
      repo: 'jmespath__jmespath-js',
      subdirs: ['.'],
      family: 'w4js-cli-jmespath-q',
      entryFile: 'cli.js',
      cliCode: `const jmespath = require('./jmespath.js');
export function main(argv, stdin) {
  const expr = argv[0];
  const reqNonEmpty = argv.includes('--non-empty');
  try {
    const res = jmespath.search(JSON.parse(stdin), expr);
    stdoutWrite(JSON.stringify(res) + '\\n');
    if (reqNonEmpty && (res === null || (Array.isArray(res) && res.length === 0))) {
      stderrWrite('empty result\\n');
      return 1;
    }
    return 0;
  } catch (e) {
    stderrWrite('query error: ' + e.message + '\\n');
    return 2;
  }
}
`,
      cases: [
        ['filter-ok', ['jmq', 'nodes[?ready].name', '--non-empty'], '{"nodes":[{"name":"n1","ready":true},{"name":"n2","ready":false},{"name":"n3","ready":true}]}', null, 'scripted'],
        ['empty-fail', ['jmq', 'nodes[?ready].name', '--non-empty'], '{"nodes":[{"name":"n2","ready":false}]}', null, 'scripted'],
      ],
    },
    // 12. badrap valita schema validator CLI
    {
      repo: 'badrap__valita',
      subdirs: ['src'],
      family: 'w4js-cli-valita-check',
      entryFile: 'cli.ts',
      cliCode: `import * as v from './src/index';
const DeploySchema = v.object({
  service: v.string(),
  replicas: v.number(),
  env: v.union(v.literal('dev'), v.literal('staging'), v.literal('prod')),
});
export function main(argv: string[], stdin: string): number {
  const raw = argv[0] === '--file' ? fs.readText(argv[1]) : stdin;
  const parsed = DeploySchema.try(JSON.parse(raw));
  if (!parsed.ok) {
    stderrWrite('validation failed: ' + parsed.message + '\\n');
    return 1;
  }
  stdoutWrite('valid: ' + parsed.value.service + '@' + parsed.value.env + '\\n');
  return 0;
}
`,
      cases: [
        ['valid-file', ['vchk', '--file', '/deploy.json'], '', {fs: {'/deploy.json': '{"service":"billing","replicas":3,"env":"prod"}'}}, 'stateful'],
        ['invalid-env', ['vchk'], '{"service":"billing","replicas":3,"env":"qa"}', null, 'scripted'],
      ],
    },
  ];

  for (const spec of ossCliSpecs) {
    const baseFiles = loadOssJsFiles(spec.repo, {subdirs: spec.subdirs, maxFiles: 65});
    baseFiles[spec.entryFile] = spec.cliCode;
    for (const [suffix, argv, stdinText, iw, wmode] of spec.cases) {
      await add({
        taskId: `${spec.family}-${suffix}`,
        family: spec.family,
        splitComponent: `w4js:${spec.family}`,
        files: structuredClone(baseFiles),
        entryFile: spec.entryFile,
        entry: 'main',
        executionKind: 'cli',
        argv,
        stdinText,
        worldMode: wmode,
        initialWorld: iw,
        extraMeta: {ossRepo: spec.repo, cliKind: 'oss-library-cli'},
      });
    }
  }

  // --- A2: 6 Mini `node --test` Multi-File Test-Runner CLI Suites ---
  const nodeTestRunnerLib = `export function runNodeTests(argv, tests) {
  let pattern = null;
  let bail = false;
  let reportPath = null;
  for (let i = 0; i < argv.length; i++) {
    if (argv[i] === '--test-name-pattern') pattern = argv[++i];
    else if (argv[i] === '--bail') bail = true;
    else if (argv[i] === '--report') reportPath = argv[++i];
    else { stderrWrite('unknown option: ' + argv[i] + '\\n'); return 2; }
  }
  const selected = tests.filter(([name]) => !pattern || name.includes(pattern));
  let pass = 0;
  const failures = [];
  for (const [name, fn] of selected) {
    try {
      fn();
      pass++;
      stdoutWrite('ok - ' + name + '\\n');
    } catch (e) {
      const msg = e && e.message ? e.message : String(e);
      failures.push({name, msg});
      stdoutWrite('not ok - ' + name + ': ' + msg + '\\n');
      if (bail) break;
    }
  }
  stdoutWrite('# tests ' + selected.length + ' pass ' + pass + ' fail ' + failures.length + '\\n');
  if (reportPath) {
    fs.writeText(reportPath, JSON.stringify({total: selected.length, pass, fail: failures.map(f => f.name)}));
  }
  return failures.length > 0 ? 1 : 0;
}
`;

  const nodeTestSuites = [
    [
      'w4js-nodetest-ratelimit',
      {
        'src/limiter.js': `export class Bucket {
  constructor(cap) { this.cap = cap; this.tokens = cap; }
  take(n) { if (n > this.tokens) return false; this.tokens -= n; return true; }
}
`,
        'test/limiter.test.js': `import {Bucket} from '../src/limiter.js';
export const TESTS = [
  ['allows within capacity', () => { const b = new Bucket(5); if (!b.take(3) || b.tokens !== 2) throw new Error('bad take'); }],
  ['rejects over capacity', () => { const b = new Bucket(2); if (b.take(3)) throw new Error('should reject'); }],
  ['strict burst env', () => { const cap = Number(env.get('BURST_CAP', '4')); const b = new Bucket(cap); if (!b.take(4)) throw new Error('cap too low'); }],
];
`,
      },
      [
        ['all-pass', ['node-test', '--report', '/tmp/rl.json'], {fs: {}, env: {BURST_CAP: '4'}}, 'stateful'],
        ['env-fail', ['node-test', '--report', '/tmp/rl.json'], {fs: {}, env: {BURST_CAP: '2'}}, 'stateful'],
        ['filter-ok', ['node-test', '--test-name-pattern', 'capacity'], {fs: {}, env: {BURST_CAP: '2'}}, 'stateful'],
      ],
    ],
    [
      'w4js-nodetest-router',
      {
        'src/router.js': `export function resolve(routes, path) {
  for (const r of routes) {
    const rp = r.split('/').filter(Boolean), sp = path.split('/').filter(Boolean);
    if (rp.length !== sp.length) continue;
    const params = {}; let ok = true;
    for (let i = 0; i < rp.length; i++) {
      if (rp[i].startsWith(':')) params[rp[i].slice(1)] = sp[i];
      else if (rp[i] !== sp[i]) { ok = false; break; }
    }
    if (ok) return {route: r, params};
  }
  return null;
}
`,
        'test/router.test.js': `import {resolve} from '../src/router.js';
export const TESTS = [
  ['static match', () => { const m = resolve(['/health'], '/health'); if (!m) throw new Error('miss'); }],
  ['param match', () => { const m = resolve(['/org/:o/repo/:r'], '/org/a/repo/b'); if (m.params.r !== 'b') throw new Error('bad param'); }],
  ['wildcard fail', () => { const m = resolve(['/files/*'], '/files/a/b'); if (!m) throw new Error('wildcard unsupported'); }],
  ['after bail', () => { const m = resolve(['/x'], '/y'); if (m !== null) throw new Error('expected null'); }],
];
`,
      },
      [
        ['full-1fail', ['node-test'], null, 'scripted'],
        ['bail-stops', ['node-test', '--bail'], null, 'scripted'],
        ['pattern-param', ['node-test', '--test-name-pattern', 'param'], null, 'scripted'],
      ],
    ],
    [
      'w4js-nodetest-fsm',
      {
        'src/fsm.js': `export function step(state, ev) {
  const table = {idle: {START: 'running'}, running: {PAUSE: 'paused', STOP: 'idle'}, paused: {RESUME: 'running'}};
  return (table[state] && table[state][ev]) || state;
}
`,
        'test/fsm.test.js': `import {step} from '../src/fsm.js';
export const TESTS = [
  ['idle to running', () => { if (step('idle', 'START') !== 'running') throw new Error('bad'); }],
  ['running to paused', () => { if (step('running', 'PAUSE') !== 'paused') throw new Error('bad'); }],
  ['unknown keeps state', () => { if (step('idle', 'NOOP') !== 'idle') throw new Error('bad'); }],
];
`,
      },
      [
        ['all-pass-report', ['node-test', '--report', '/ci/fsm.json'], {fs: {}}, 'stateful'],
        ['bad-flag-exit2', ['node-test', '--bogus'], null, 'scripted'],
      ],
    ],
    [
      'w4js-nodetest-semver',
      {
        'src/semver.js': `export function cmp(a, b) {
  const pa = a.split('.').map(Number), pb = b.split('.').map(Number);
  for (let i = 0; i < 3; i++) if (pa[i] !== pb[i]) return pa[i] > pb[i] ? 1 : -1;
  return 0;
}
`,
        'test/semver.test.js': `import {cmp} from '../src/semver.js';
export const TESTS = [
  ['major gt', () => { if (cmp('2.0.0', '1.9.9') !== 1) throw new Error('gt'); }],
  ['equal', () => { if (cmp('1.2.3', '1.2.3') !== 0) throw new Error('eq'); }],
  ['patch lt', () => { if (cmp('1.2.2', '1.2.3') !== -1) throw new Error('lt'); }],
];
`,
      },
      [
        ['all-pass', ['node-test', '--report', '/tmp/sv.json'], {fs: {}}, 'stateful'],
        ['filter-patch', ['node-test', '--test-name-pattern', 'patch'], null, 'scripted'],
      ],
    ],
    [
      'w4js-nodetest-validator',
      {
        'src/val.ts': `export function checkUser(u: {name?: string; age?: number}): string[] {
  const errs: string[] = [];
  if (!u.name || u.name.length < 2) errs.push('name');
  if (typeof u.age !== 'number' || u.age < 0) errs.push('age');
  return errs;
}
`,
        'test/val.test.ts': `import {checkUser} from '../src/val';
export const TESTS: [string, () => void][] = [
  ['valid user', () => { if (checkUser({name: 'Ada', age: 30}).length !== 0) throw new Error('unexpected err'); }],
  ['short name', () => { if (checkUser({name: 'A', age: 20})[0] !== 'name') throw new Error('missing name err'); }],
  ['zero age ok', () => { if (checkUser({name: 'Bo', age: 0}).length !== 0) throw new Error('zero rejected'); }],
];
`,
      },
      [
        ['ts-all-pass', ['node-test', '--report', '/tmp/val.json'], {fs: {}}, 'stateful'],
        ['ts-filter-age', ['node-test', '--test-name-pattern', 'age'], null, 'scripted'],
      ],
    ],
    [
      'w4js-nodetest-lru',
      {
        'src/lru.js': `export class LRU {
  constructor(cap) { this.cap = cap; this.m = new Map(); }
  get(k) { if (!this.m.has(k)) return undefined; const v = this.m.get(k); this.m.delete(k); this.m.set(k, v); return v; }
  set(k, v) { if (this.m.has(k)) this.m.delete(k); this.m.set(k, v); if (this.m.size > this.cap) this.m.delete(this.m.keys().next().value); }
}
`,
        'test/lru.test.js': `import {LRU} from '../src/lru.js';
export const TESTS = [
  ['evicts oldest', () => { const c = new LRU(2); c.set('a', 1); c.set('b', 2); c.set('c', 3); if (c.get('a') !== undefined) throw new Error('not evicted'); }],
  ['touch refreshes', () => { const c = new LRU(2); c.set('a', 1); c.set('b', 2); c.get('a'); c.set('c', 3); if (c.get('b') !== undefined) throw new Error('wrong evict'); }],
];
`,
      },
      [
        ['all-pass', ['node-test', '--report', '/tmp/lru.json'], {fs: {}}, 'stateful'],
        ['filter-touch', ['node-test', '--test-name-pattern', 'touch'], null, 'scripted'],
      ],
    ],
  ];

  for (const [fam, pkgFiles, cases] of nodeTestSuites) {
    const testPath = Object.keys(pkgFiles).find(k => k.startsWith('test/'));
    const isTs = testPath.endsWith('.ts');
    const entryFile = isTs ? 'run-tests.ts' : 'run-tests.js';
    const importSpec = './' + (isTs ? testPath.replace(/\.ts$/, '') : testPath);
    const allFiles = {
      'runner.js': nodeTestRunnerLib,
      ...pkgFiles,
      [entryFile]: `import {runNodeTests} from './runner.js';\nimport {TESTS} from '${importSpec}';\nexport function main(argv) { return runNodeTests(argv, TESTS); }\n`,
    };
    for (const [suffix, argv, iw, wmode] of cases) {
      await add({
        taskId: `${fam}-${suffix}`,
        family: fam,
        splitComponent: `w4js:${fam}`,
        files: structuredClone(allFiles),
        entryFile,
        entry: 'main',
        executionKind: 'cli',
        argv,
        stdinText: '',
        worldMode: wmode,
        initialWorld: iw,
        extraMeta: {cliKind: 'mini-node-test-runner'},
      });
    }
  }

  // --- A3: 6 Classic Node/JS CLI Tool Families ---
  const nodeClis = [
    [
      'w4js-cli-env-expand',
      `function main(argv, stdin) {
  const strict = argv.includes('--strict');
  const outIdx = argv.indexOf('--out');
  const outPath = outIdx >= 0 ? argv[outIdx + 1] : null;
  const missing = [];
  const rendered = stdin.replace(/\\{\\{([A-Z0-9_]+)\\}\\}/g, (_, k) => {
    const v = env.get(k, null);
    if (v === null) { missing.push(k); return ''; }
    return v;
  });
  if (strict && missing.length > 0) {
    stderrWrite('missing env: ' + [...new Set(missing)].sort().join(',') + '\\n');
    return 1;
  }
  if (outPath) fs.writeText(outPath, rendered);
  stdoutWrite(rendered);
  return 0;
}
`,
      [
        ['strict-ok', ['envx', '--strict', '--out', '/etc/svc.env'], 'URL=https://{{HOST}}/{{STAGE}}\n', {fs: {}, env: {HOST: 'api.test', STAGE: 'v2'}}, 'stateful'],
        ['strict-fail', ['envx', '--strict'], 'URL=https://{{HOST}}/{{SECRET}}\n', {fs: {}, env: {HOST: 'api.test'}}, 'stateful'],
      ],
    ],
    [
      'w4js-cli-ndjson-query',
      `function main(argv, stdin) {
  const field = argv[0];
  const equals = argv[1];
  const matched = [];
  for (const ln of stdin.split(/\\r?\\n/).filter(Boolean)) {
    const rec = JSON.parse(ln);
    if (String(rec[field]) === equals) matched.push(rec);
  }
  stdoutWrite(JSON.stringify(matched) + '\\n');
  return matched.length > 0 ? 0 : 1;
}
`,
      [
        ['hits-exit0', ['ndq', 'level', 'error'], '{"id":1,"level":"info"}\n{"id":2,"level":"error"}\n{"id":3,"level":"error"}\n', null, 'scripted'],
        ['empty-exit1', ['ndq', 'level', 'fatal'], '{"id":1,"level":"info"}\n', null, 'scripted'],
      ],
    ],
    [
      'w4js-cli-lock-audit',
      `function main(argv) {
  const file = argv[0];
  const maxVulns = Number(argv[1] || '0');
  const lock = JSON.parse(fs.readText(file));
  const flagged = Object.entries(lock.packages || {}).filter(([, info]) => info.vulnerable).map(([k]) => k).sort();
  stdoutWrite(JSON.stringify({flagged, count: flagged.length}) + '\\n');
  if (flagged.length > maxVulns) {
    stderrWrite('vulnerable packages: ' + flagged.join(',') + '\\n');
    return 1;
  }
  return 0;
}
`,
      [
        ['clean-exit0', ['lockaudit', '/repo/lock.json', '0'], '', {fs: {'/repo/lock.json': '{"packages":{"a":{"vulnerable":false},"b":{"vulnerable":false}}}'}}, 'stateful'],
        ['vuln-exit1', ['lockaudit', '/repo/lock.json', '0'], '', {fs: {'/repo/lock.json': '{"packages":{"a":{"vulnerable":true},"b":{"vulnerable":false}}}'}}, 'stateful'],
      ],
    ],
    [
      'w4js-cli-tsconfig-merge',
      `function main(argv) {
  const childPath = argv[0];
  const outPath = argv[1] || null;
  const child = JSON.parse(fs.readText(childPath));
  let merged = {...(child.compilerOptions || {})};
  if (child.extends) {
    const base = JSON.parse(fs.readText(child.extends));
    merged = {...(base.compilerOptions || {}), ...merged};
  }
  const out = JSON.stringify(merged) + '\\n';
  if (outPath) fs.writeText(outPath, out);
  stdoutWrite(out);
  return 0;
}
`,
      [
        ['extends-merge', ['tsmerge', '/app/tsconfig.json', '/app/resolved.json'], '', {fs: {'/base.json': '{"compilerOptions":{"strict":true,"target":"ES2020"}}', '/app/tsconfig.json': '{"extends":"/base.json","compilerOptions":{"target":"ES2022"}}'}}, 'stateful'],
        ['standalone', ['tsmerge', '/app/tsconfig.json'], '', {fs: {'/app/tsconfig.json': '{"compilerOptions":{"noEmit":true}}'}}, 'stateful'],
      ],
    ],
    [
      'w4js-cli-pkg-bump',
      `function main(argv) {
  const file = argv[0];
  const part = argv[1];
  const dryRun = argv.includes('--dry-run');
  const pkg = JSON.parse(fs.readText(file));
  const [maj, min, pat] = pkg.version.split('.').map(Number);
  let next;
  if (part === 'major') next = (maj + 1) + '.0.0';
  else if (part === 'minor') next = maj + '.' + (min + 1) + '.0';
  else if (part === 'patch') next = maj + '.' + min + '.' + (pat + 1);
  else { stderrWrite('invalid bump part: ' + part + '\\n'); return 2; }
  pkg.version = next;
  if (!dryRun) fs.writeText(file, JSON.stringify(pkg));
  stdoutWrite(next + '\\n');
  return 0;
}
`,
      [
        ['bump-writes', ['pkgbump', '/package.json', 'minor'], '', {fs: {'/package.json': '{"name":"demo","version":"1.2.3"}'}}, 'stateful'],
        ['dry-run-no-write', ['pkgbump', '/package.json', 'major', '--dry-run'], '', {fs: {'/package.json': '{"name":"demo","version":"1.2.3"}'}}, 'stateful'],
        ['bad-part-exit2', ['pkgbump', '/package.json', 'epoch'], '', {fs: {'/package.json': '{"name":"demo","version":"1.2.3"}'}}, 'stateful'],
      ],
    ],
    [
      'w4js-cli-css-token-lint',
      `function main(argv, stdin) {
  const allowHex = argv.includes('--allow-hex');
  const lines = stdin.split(/\\r?\\n/).filter(Boolean);
  const bad = [];
  for (let i = 0; i < lines.length; i++) {
    if (!allowHex && /#[0-9a-fA-F]{3,6}\\b/.test(lines[i])) bad.push(i + 1);
  }
  if (bad.length > 0) {
    stderrWrite('raw hex on lines: ' + bad.join(',') + '\\n');
    return 1;
  }
  stdoutWrite('lint ok (' + lines.length + ' lines)\\n');
  return 0;
}
`,
      [
        ['tokens-ok', ['csslint'], '.btn { color: var(--fg); }\n.card { bg: var(--bg); }\n', null, 'scripted'],
        ['raw-hex-fail', ['csslint'], '.btn { color: #ff00aa; }\n.card { bg: var(--bg); }\n', null, 'scripted'],
        ['allow-hex-ok', ['csslint', '--allow-hex'], '.btn { color: #ff00aa; }\n', null, 'scripted'],
      ],
    ],
  ];

  for (const [fam, src, cases] of nodeClis) {
    for (const [suffix, argv, stdinText, iw, wmode] of cases) {
      await add({
        taskId: `${fam}-${suffix}`,
        family: fam,
        splitComponent: `w4js:${fam}`,
        source: src,
        entry: 'main',
        executionKind: 'cli',
        argv,
        stdinText,
        worldMode: wmode,
        initialWorld: iw,
        extraMeta: {cliKind: 'node-devops-cli'},
      });
    }
  }

  return rows;
}

// ---------------------------------------------------------------------------
// TRACK B — JS/TS Live Stateful Virtual World Tasks (`worldMode: "stateful"`)
// ---------------------------------------------------------------------------

async function buildTrackBJsTasks() {
  const rows = [];
  async function add(spec) {
    try {
      rows.push(await buildVerifiedJsLiveRow({track: 'track_b_stateful_world', worldMode: 'stateful', ...spec}));
    } catch (err) {
      console.error(`[Track B JS SKIP] ${spec.taskId}: ${err.name}: ${err.message}`);
    }
  }

  // 20 distinct JS/TS stateful workflow families (2-3 counterfactual initialWorlds each)
  const workflows = [
    // 1. Atomic draft-to-live release
    {
      family: 'w4js-sw-release-stage',
      source: `function run(tag, payload) {
  if (fs.exists('/srv/lock')) return {status: 'locked', rev: kv.get('rev')};
  fs.writeText('/srv/lock', tag);
  fs.mkdir('/srv/live');
  fs.writeText('/srv/live/' + tag + '.tmp', payload);
  fs.rename('/srv/live/' + tag + '.tmp', '/srv/live/' + tag + '.txt');
  fs.unlink('/srv/lock');
  const rev = (kv.get('rev') || 0) + 1;
  kv.set('rev', rev);
  kv.set('current', tag);
  return {status: 'published', rev};
}
`,
      args: ['r12', 'hello-r12'],
      cases: [
        ['unlocked', {fs: {'/srv/live/r11.txt': 'old'}, kv: {rev: 11}}, [], []],
        ['locked', {fs: {'/srv/lock': 'busy', '/srv/live/r11.txt': 'old'}, kv: {rev: 11}}, [], []],
      ],
    },
    // 2. Journal segment compactor
    {
      family: 'w4js-sw-journal-compact',
      source: `function run() {
  const minSegs = Number(env.get('MIN_SEGS', '2'));
  const segs = fs.readdir('/jnl').filter(n => n.endsWith('.seg')).sort();
  if (segs.length < minSegs) return {compacted: false, segs: segs.length};
  const state = fs.exists('/jnl/base.json') ? JSON.parse(fs.readText('/jnl/base.json')) : {};
  for (const s of segs) {
    const p = '/jnl/' + s;
    for (const ln of fs.readText(p).split('\\n').filter(Boolean)) {
      const [k, v] = ln.split('=');
      state[k] = Number(v);
    }
    fs.unlink(p);
  }
  fs.writeText('/jnl/base.json', JSON.stringify(state));
  kv.set('epoch', (kv.get('epoch') || 0) + 1);
  return {compacted: true, keys: Object.keys(state).length};
}
`,
      args: [],
      cases: [
        ['compacts', {fs: {'/jnl/01.seg': 'x=1\ny=2\n', '/jnl/02.seg': 'y=5\nz=9\n', '/jnl/base.json': '{"x":0}'}, kv: {epoch: 3}, env: {MIN_SEGS: '2'}}, [], []],
        ['skips-few', {fs: {'/jnl/01.seg': 'x=1\n'}, kv: {epoch: 3}, env: {MIN_SEGS: '3'}}, [], []],
      ],
    },
    // 3. Schema config upgrader with backup/rollback
    {
      family: 'w4js-sw-cfg-upgrade',
      source: `function run() {
  const v = kv.get('cfg_ver') || 1;
  if (v >= 2) return {upgraded: false, v};
  fs.copyFile('/etc/cfg.json', '/etc/cfg.json.bak');
  const obj = JSON.parse(fs.readText('/etc/cfg.json'));
  if (!obj.host) {
    fs.copyFile('/etc/cfg.json.bak', '/etc/cfg.json');
    fs.unlink('/etc/cfg.json.bak');
    return {upgraded: false, reason: 'missing-host'};
  }
  obj.endpoint = 'https://' + obj.host;
  delete obj.host;
  fs.writeText('/etc/cfg.json', JSON.stringify(obj));
  kv.set('cfg_ver', 2);
  return {upgraded: true, endpoint: obj.endpoint};
}
`,
      args: [],
      cases: [
        ['upgrades-v1', {fs: {'/etc/cfg.json': '{"host":"api.local"}'}, kv: {cfg_ver: 1}}, [], []],
        ['already-v2', {fs: {'/etc/cfg.json': '{"endpoint":"https://api.local"}'}, kv: {cfg_ver: 2}}, [], []],
        ['rollback-bad', {fs: {'/etc/cfg.json': '{"port":80}'}, kv: {cfg_ver: 1}}, [], []],
      ],
    },
    // 4. Hybrid DLQ HTTP drainer
    {
      family: 'w4js-sw-dlq-drain',
      source: `function run() {
  const url = env.get('TARGET_URL');
  const files = fs.readdir('/dlq').sort();
  let sent = 0, failed = 0;
  for (const fn of files) {
    const p = '/dlq/' + fn;
    const body = fs.readText(p);
    const resp = http.request(url, 'POST', {'Content-Type': 'application/json'}, body);
    if (resp.status === 200) {
      fs.rename(p, '/done/' + fn);
      sent++;
    } else {
      fs.appendText('/dlq.err', fn + ':' + resp.status + '\\n');
      failed++;
    }
  }
  kv.set('sent', (kv.get('sent') || 0) + sent);
  kv.set('failed', (kv.get('failed') || 0) + failed);
  return {sent, failed};
}
`,
      args: [],
      cases: [
        ['both-200', {fs: {'/dlq/a.json': '{"id":1}', '/dlq/b.json': '{"id":2}'}, kv: {sent: 0, failed: 0}, env: {TARGET_URL: 'https://rx.test/ev'}}, [{status: 'fulfilled', result: {status: 200, body: 'ok'}}, {status: 'fulfilled', result: {status: 200, body: 'ok'}}], []],
        ['second-502', {fs: {'/dlq/a.json': '{"id":1}', '/dlq/b.json': '{"id":2}'}, kv: {sent: 0, failed: 0}, env: {TARGET_URL: 'https://rx.test/ev'}}, [{status: 'fulfilled', result: {status: 200, body: 'ok'}}, {status: 'fulfilled', result: {status: 502, body: 'bad gw'}}], []],
      ],
    },
    // 5. Cache quota evictor
    {
      family: 'w4js-sw-cache-evict',
      source: `function run(limitBytes) {
  const names = fs.readdir('/cache').sort();
  const items = names.map(n => ({n, sz: fs.stat('/cache/' + n).size}));
  let total = items.reduce((s, it) => s + it.sz, 0);
  const evicted = [];
  for (const it of items) {
    if (total <= limitBytes) break;
    fs.unlink('/cache/' + it.n);
    kv.delete('c:' + it.n);
    total -= it.sz;
    evicted.push(it.n);
  }
  return {evicted, remaining: total, keys: kv.keys()};
}
`,
      args: [10],
      cases: [
        ['evicts-two', {fs: {'/cache/1.dat': '1234567', '/cache/2.dat': '1234567', '/cache/3.dat': '12345'}, kv: {'c:1.dat': 1, 'c:2.dat': 2, 'c:3.dat': 3}}, [], []],
        ['under-limit', {fs: {'/cache/1.dat': '1234', '/cache/2.dat': '5678'}, kv: {'c:1.dat': 1, 'c:2.dat': 2}}, [], []],
      ],
    },
    // 6. Workspace scaffolder & upgrader
    {
      family: 'w4js-sw-ws-scaffold',
      source: `function run(org) {
  const region = env.get('CLOUD_REGION', 'us1');
  const dir = '/orgs/' + org;
  if (kv.has('org:' + org)) {
    const rec = kv.get('org:' + org);
    rec.tier += 1;
    kv.set('org:' + org, rec);
    fs.appendText(dir + '/events.log', 'upgrade:' + region + '\\n');
    return {mode: 'upgraded', tier: rec.tier};
  }
  fs.mkdir(dir + '/uploads');
  fs.copyFile('/tpl/base.ini', dir + '/org.ini');
  fs.writeText(dir + '/events.log', 'init:' + region + '\\n');
  kv.set('org:' + org, {region, tier: 1});
  return {mode: 'created', region};
}
`,
      args: ['nova'],
      cases: [
        ['fresh-org', {fs: {'/tpl/base.ini': 'mode=std\n'}, kv: {}, env: {CLOUD_REGION: 'eu1'}}, [], []],
        ['existing-org', {fs: {'/tpl/base.ini': 'mode=std\n', '/orgs/nova/org.ini': 'mode=std\n', '/orgs/nova/events.log': 'init:us1\n'}, kv: {'org:nova': {region: 'us1', tier: 1}}, env: {CLOUD_REGION: 'us1'}}, [], []],
      ],
    },
    // 7. API token rotator
    {
      family: 'w4js-sw-token-rotate',
      source: `function run(force) {
  const cur = kv.get('tok_id');
  if (!force && kv.get('frozen') === true) return {rotated: false, cur};
  const next = 't' + (Number(cur.slice(1)) + 1);
  const val = sha256Hex(next + ':' + env.get('PEPPER', 'p0')).slice(0, 16);
  if (fs.exists('/sec/active.tok')) fs.rename('/sec/active.tok', '/sec/prev.tok');
  fs.writeText('/sec/active.tok', val);
  fs.appendText('/sec/audit.log', cur + '->' + next + '\\n');
  kv.set('tok_id', next);
  kv.delete('legacy_tok');
  return {rotated: true, next};
}
`,
      args: [false],
      cases: [
        ['rotates', {fs: {'/sec/active.tok': 'oldtok'}, kv: {tok_id: 't3', frozen: false, legacy_tok: 't1'}, env: {PEPPER: 'w4'}}, [], []],
        ['frozen-skips', {fs: {'/sec/active.tok': 'oldtok'}, kv: {tok_id: 't3', frozen: true}, env: {PEPPER: 'w4'}}, [], []],
      ],
    },
    // 8. Hybrid shell.exec build & copy pipeline
    {
      family: 'w4js-sw-build-dist',
      source: `function run(profile) {
  const res = shell.exec('npm', ['run', 'build:' + profile]);
  if (res.status !== 0) {
    fs.writeText('/build/error.txt', res.stderr);
    kv.set('build_ok', false);
    return {ok: false, status: res.status};
  }
  fs.mkdir('/dist');
  fs.copyFile('/build/bundle.js', '/dist/' + profile + '.js');
  fs.writeText('/dist/meta.txt', res.stdout.trim());
  kv.set('build_ok', true);
  kv.set('last_profile', profile);
  return {ok: true, file: '/dist/' + profile + '.js'};
}
`,
      args: ['prod'],
      cases: [
        ['succeeds', {fs: {'/build/bundle.js': 'console.log(1);'}, kv: {}}, [], [{status: 'fulfilled', result: {status: 0, stdout: 'sha-abc\n', stderr: ''}}]],
        ['fails', {fs: {'/build/bundle.js': 'old'}, kv: {build_ok: true}}, [], [{status: 'fulfilled', result: {status: 1, stdout: '', stderr: 'tsc failed'}}]],
      ],
    },
    // 9. Hybrid HTTP feature-flag sync
    {
      family: 'w4js-sw-flags-pull',
      source: `function run() {
  const etag = kv.get('etag') || '';
  const resp = http.request('https://flags.test/api', 'GET', {'If-None-Match': etag}, null);
  if (resp.status === 304) return {updated: false, etag};
  const body = JSON.parse(resp.body);
  for (const k of Object.keys(body).sort()) {
    if (body[k] === null) kv.delete('f:' + k);
    else kv.set('f:' + k, body[k]);
  }
  kv.set('etag', resp.headers.etag || 'e2');
  fs.writeText('/etc/flags.json', JSON.stringify(body));
  return {updated: true, etag: resp.headers.etag || 'e2'};
}
`,
      args: [],
      cases: [
        ['200-syncs', {fs: {}, kv: {etag: 'e1', 'f:old': true}}, [{status: 'fulfilled', result: {status: 200, headers: {etag: 'e2'}, body: '{"dark":true,"old":null}'}}], []],
        ['304-noop', {fs: {'/etc/flags.json': '{"dark":false}'}, kv: {etag: 'e2', 'f:dark': false}}, [{status: 'fulfilled', result: {status: 304, headers: {}, body: ''}}], []],
      ],
    },
    // 10. Size-based log rotation
    {
      family: 'w4js-sw-log-roll',
      source: `function run(msg) {
  const cap = Number(env.get('LOG_MAX', '18'));
  const st = fs.stat('/logs/svc.log');
  if (st.size + msg.length + 1 > cap) {
    if (fs.exists('/logs/svc.log.1')) fs.unlink('/logs/svc.log.1');
    fs.rename('/logs/svc.log', '/logs/svc.log.1');
    fs.writeText('/logs/svc.log', msg + '\\n');
    const c = (kv.get('rolls') || 0) + 1;
    kv.set('rolls', c);
    return {rolled: true, rolls: c};
  }
  fs.appendText('/logs/svc.log', msg + '\\n');
  return {rolled: false, size: st.size + msg.length + 1};
}
`,
      args: ['REQ-200'],
      cases: [
        ['rolls', {fs: {'/logs/svc.log': '12345678901234\n', '/logs/svc.log.1': 'old\n'}, kv: {rolls: 1}, env: {LOG_MAX: '18'}}, [], []],
        ['appends', {fs: {'/logs/svc.log': 'ok\n'}, kv: {rolls: 1}, env: {LOG_MAX: '40'}}, [], []],
      ],
    },
    // 11. Multi-file TypeScript ledger spool
    {
      family: 'w4js-sw-ts-ledger-spool',
      files: {
        'lib/rules.ts': `export function nextBal(bal: number, delta: number): number | null {
  const n = bal + delta;
  return n < 0 ? null : n;
}
`,
        'main.ts': `import {nextBal} from './lib/rules';
export function run() {
  const ok: string[] = [];
  const bad: string[] = [];
  for (const fn of fs.readdir('/spool/in').sort()) {
    const p = '/spool/in/' + fn;
    const tx = JSON.parse(fs.readText(p));
    const cur = kv.get('acct:' + tx.acct) || 0;
    const nxt = nextBal(cur, tx.delta);
    if (nxt === null) {
      fs.rename(p, '/spool/bad/' + fn);
      bad.push(fn);
    } else {
      kv.set('acct:' + tx.acct, nxt);
      fs.writeText('/spool/out/' + fn, JSON.stringify({acct: tx.acct, bal: nxt}));
      fs.unlink(p);
      ok.push(fn);
    }
  }
  return {ok, bad};
}
`,
      },
      entryFile: 'main.ts',
      args: [],
      cases: [
        ['all-ok', {fs: {'/spool/in/1.json': '{"acct":"a","delta":40}', '/spool/in/2.json': '{"acct":"a","delta":-15}'}, kv: {'acct:a': 100}}, [], []],
        ['overdraft-reject', {fs: {'/spool/in/1.json': '{"acct":"a","delta":-20}', '/spool/in/2.json': '{"acct":"a","delta":-80}'}, kv: {'acct:a': 50}}, [], []],
      ],
    },
    // 12. Registry mirror cache + HTTP fallback
    {
      family: 'w4js-sw-registry-cache',
      source: `function run(pkg) {
  const cp = '/cache/' + pkg + '.tgz';
  const dp = '/deps/' + pkg + '.tgz';
  if (fs.isFile(cp)) {
    fs.copyFile(cp, dp);
    kv.set('src:' + pkg, 'cache');
    return {from: 'cache', pkg};
  }
  const resp = http.request('https://npm.test/' + pkg + '.tgz', 'GET', {}, null);
  if (resp.status !== 200) return {from: 'error', status: resp.status};
  fs.writeText(cp, resp.body);
  fs.copyFile(cp, dp);
  kv.set('src:' + pkg, 'remote');
  return {from: 'remote', pkg};
}
`,
      args: ['tiny-1.0'],
      cases: [
        ['cache-hit', {fs: {'/cache/tiny-1.0.tgz': 'CACHED'}, kv: {}}, [], []],
        ['remote-fetch', {fs: {}, kv: {}}, [{status: 'fulfilled', result: {status: 200, body: 'REMOTE'}}], []],
      ],
    },
    // 13. Backup digest verifier & restorer
    {
      family: 'w4js-sw-backup-verify',
      source: `function run(name) {
  const src = '/bak/' + name;
  if (!fs.isFile(src)) return {ok: false, reason: 'missing'};
  const txt = fs.readText(src);
  const sha = sha256Hex(txt).slice(0, 12);
  if (sha !== kv.get('sha:' + name)) {
    fs.writeText('/app/ALERT', name + ':' + sha);
    return {ok: false, reason: 'digest'};
  }
  fs.copyFile(src, '/app/' + name);
  if (fs.exists('/app/ALERT')) fs.unlink('/app/ALERT');
  kv.set('restored', name);
  return {ok: true, sha};
}
`,
      args: ['state.json'],
      cases: [
        ['match-restores', {fs: {'/bak/state.json': '{"ok":1}', '/app/ALERT': 'old'}, kv: {'sha:state.json': crypto.createHash('sha256').update('{"ok":1}').digest('hex').slice(0, 12)}}, [], []],
        ['mismatch-alerts', {fs: {'/bak/state.json': '{"ok":2}'}, kv: {'sha:state.json': crypto.createHash('sha256').update('{"ok":1}').digest('hex').slice(0, 12)}}, [], []],
      ],
    },
    // 14. Distributed lease + shell worker
    {
      family: 'w4js-sw-job-lease',
      source: `function run(jobId) {
  const lk = 'lease:' + jobId;
  if (kv.has(lk)) return {ran: false, holder: kv.get(lk)};
  kv.set(lk, env.get('RUNNER', 'r1'));
  const jp = '/jobs/' + jobId + '.txt';
  const parts = fs.readText(jp).trim().split(' ');
  const r = shell.exec(parts[0], parts.slice(1));
  fs.writeText('/out/' + jobId + '.log', r.stdout);
  fs.unlink(jp);
  kv.delete(lk);
  kv.set('rc:' + jobId, r.status);
  return {ran: true, rc: r.status};
}
`,
      args: ['job7'],
      cases: [
        ['free-runs', {fs: {'/jobs/job7.txt': 'node verify.js --all'}, kv: {}, env: {RUNNER: 'box-2'}}, [], [{status: 'fulfilled', result: {status: 0, stdout: 'PASS\n', stderr: ''}}]],
        ['leased-skips', {fs: {'/jobs/job7.txt': 'node verify.js --all'}, kv: {'lease:job7': 'box-1'}, env: {RUNNER: 'box-2'}}, [], []],
      ],
    },
    // 15. SQL migration runner
    {
      family: 'w4js-sw-sql-migrate',
      source: `function run() {
  const applied = new Set(kv.get('applied') || []);
  const pending = fs.readdir('/mig').filter(f => f.endsWith('.sql') && !applied.has(f)).sort();
  if (pending.length === 0) return {ran: [], total: applied.size};
  for (const m of pending) {
    fs.appendText('/db/history.log', m + ':' + fs.readText('/mig/' + m).trim() + '\\n');
    applied.add(m);
  }
  kv.set('applied', [...applied].sort());
  return {ran: pending, total: applied.size};
}
`,
      args: [],
      cases: [
        ['runs-2', {fs: {'/mig/01.sql': 'CREATE t1;', '/mig/02.sql': 'CREATE t2;', '/mig/03.sql': 'INDEX t2;'}, kv: {applied: ['01.sql']}}, [], []],
        ['up-to-date', {fs: {'/mig/01.sql': 'CREATE t1;'}, kv: {applied: ['01.sql']}}, [], []],
      ],
    },
    // 16. Outbox webhook flusher
    {
      family: 'w4js-sw-outbox-flush',
      source: `function run() {
  const url = env.get('HOOK_URL');
  let ok = 0, retry = 0;
  for (const fn of fs.readdir('/outbox').sort()) {
    const p = '/outbox/' + fn;
    const r = http.request(url, 'POST', {'X-Id': fn}, fs.readText(p));
    if (r.status >= 200 && r.status < 300) { fs.unlink(p); ok++; }
    else { fs.rename(p, '/retry/' + fn); retry++; }
  }
  kv.set('ok_total', (kv.get('ok_total') || 0) + ok);
  return {ok, retry};
}
`,
      args: [],
      cases: [
        ['201-unlinks', {fs: {'/outbox/m1.json': '{"ev":"ship"}'}, kv: {ok_total: 2}, env: {HOOK_URL: 'https://h.test/in'}}, [{status: 'fulfilled', result: {status: 201, body: 'ok'}}], []],
        ['500-moves', {fs: {'/outbox/m1.json': '{"ev":"ship"}'}, kv: {ok_total: 2}, env: {HOOK_URL: 'https://h.test/in'}}, [{status: 'fulfilled', result: {status: 500, body: 'err'}}], []],
      ],
    },
    // 17. PEM bundle assembler (including throw counterfactual!)
    {
      family: 'w4js-sw-pem-bundle',
      source: `function run() {
  const mode = env.get('CERT_MODE', 'dev');
  fs.writeText('/tls/chain.pem', fs.readText('/tls/leaf.pem').trim() + '\\n');
  if (mode === 'prod') {
    if (!fs.isFile('/tls/ca.pem')) throw new Error('missing ca.pem in prod');
    fs.appendText('/tls/chain.pem', fs.readText('/tls/ca.pem').trim() + '\\n');
  }
  const fp = sha256Hex(fs.readText('/tls/chain.pem')).slice(0, 12);
  kv.set('chain_fp', fp);
  return {mode, fp};
}
`,
      args: [],
      cases: [
        ['prod-ok', {fs: {'/tls/leaf.pem': 'LEAF', '/tls/ca.pem': 'CA'}, kv: {}, env: {CERT_MODE: 'prod'}}, [], []],
        ['dev-ok', {fs: {'/tls/leaf.pem': 'LEAF'}, kv: {}, env: {CERT_MODE: 'dev'}}, [], []],
        ['prod-throws', {fs: {'/tls/leaf.pem': 'LEAF'}, kv: {}, env: {CERT_MODE: 'prod'}}, [], []],
      ],
    },
    // 18. Diagnostic snapshot collector (env.keys + kv.keys + fs.readdir + fs.mkdir)
    {
      family: 'w4js-sw-diag-bundle',
      source: `function run(caseId) {
  const eKeys = env.keys();
  const kKeys = kv.keys();
  const logs = fs.readdir('/var/log').sort();
  const out = '/diag/' + caseId;
  fs.mkdir(out);
  const report = {eKeys, kKeys, logs, sev: env.get('SEV', 'info')};
  fs.writeText(out + '/report.json', JSON.stringify(report));
  kv.set('last_diag', caseId);
  return report;
}
`,
      args: ['D-501'],
      cases: [
        ['crit', {fs: {'/var/log/a.log': '1', '/var/log/b.log': '2'}, kv: {errs: 9}, env: {SEV: 'crit', ZONE: 'z1'}}, [], []],
        ['default', {fs: {'/var/log/a.log': '1'}, kv: {}, env: {ZONE: 'z2'}}, [], []],
      ],
    },
    // 19. Canary promote/revert with HTTP probe
    {
      family: 'w4js-sw-canary-promote',
      source: `function run() {
  fs.copyFile('/cfg/next.json', '/cfg/stage.json');
  const h = http.request('https://probe.test/ready', 'GET', {}, null);
  if (h.status === 200) {
    fs.rename('/cfg/stage.json', '/cfg/live.json');
    kv.set('track', 'canary');
    return {promoted: true};
  }
  fs.unlink('/cfg/stage.json');
  kv.set('track', 'stable');
  return {promoted: false};
}
`,
      args: [],
      cases: [
        ['healthy-promotes', {fs: {'/cfg/next.json': '{"v":2}', '/cfg/live.json': '{"v":1}'}, kv: {track: 'stable'}}, [{status: 'fulfilled', result: {status: 200, body: 'ready'}}], []],
        ['unhealthy-reverts', {fs: {'/cfg/next.json': '{"v":2}', '/cfg/live.json': '{"v":1}'}, kv: {track: 'stable'}}, [{status: 'fulfilled', result: {status: 503, body: 'fail'}}], []],
      ],
    },
    // 20. Multi-file JS doc index builder
    {
      family: 'w4js-sw-search-indexer',
      files: {
        'lib/tok.js': `export function words(text) {
  return [...new Set((text.toLowerCase().match(/[a-z]{3,}/g) || []))].sort();
}
`,
        'index.js': `import {words} from './lib/tok.js';
export function run() {
  const inv = {};
  const docs = fs.readdir('/docs').filter(n => fs.isFile('/docs/' + n)).sort();
  for (const d of docs) {
    for (const w of words(fs.readText('/docs/' + d))) {
      if (!inv[w]) inv[w] = [];
      inv[w].push(d);
    }
  }
  fs.mkdir('/idx');
  fs.writeText('/idx/terms.json', JSON.stringify(inv));
  kv.set('docs', docs.length);
  kv.set('terms', Object.keys(inv).length);
  return {docs: docs.length, terms: Object.keys(inv).length};
}
`,
      },
      entryFile: 'index.js',
      args: [],
      cases: [
        ['two-docs', {fs: {'/docs/1.txt': 'Alpha beta', '/docs/2.txt': 'Beta gamma'}, kv: {docs: 0}}, [], []],
        ['three-docs', {fs: {'/docs/1.txt': 'Alpha beta', '/docs/2.txt': 'Beta gamma', '/docs/3.txt': 'Gamma delta'}, kv: {docs: 2}}, [], []],
      ],
    },
  ];

  for (const wf of workflows) {
    for (const [suffix, iw, httpH, shellH] of wf.cases) {
      const spec = {
        taskId: `${wf.family}-${suffix}`,
        family: wf.family,
        splitComponent: `w4js:${wf.family}`,
        entry: 'run',
        args: wf.args,
        initialWorld: iw,
        httpHandlers: httpH,
        shellHandlers: shellH,
        extraMeta: {hasHttp: httpH.length > 0, hasShell: shellH.length > 0},
      };
      if (wf.files) {
        spec.files = structuredClone(wf.files);
        spec.entryFile = wf.entryFile;
      } else {
        spec.source = wf.source;
      }
      await add(spec);
    }
  }

  return rows;
}

// ---------------------------------------------------------------------------
// TRACK C — Massive >120-File JS/TS OSS Repos Using code.list + code.search + code.load
// ---------------------------------------------------------------------------

async function buildTrackCJsRow({
  taskId,
  family,
  repoName,
  files,
  entryFile,
  entry,
  args,
  listReq,
  searchReq,
  loadHints = [],
}) {
  const fileCount = Object.keys(files).length;
  if (fileCount <= ADAPTIVE_MANIFEST_FILE_THRESHOLD) {
    throw new Error(`${taskId}: expected >${ADAPTIVE_MANIFEST_FILE_THRESHOLD} files, got ${fileCount}`);
  }

  const task = {
    id: taskId,
    family,
    files,
    entryFile,
    entry,
    args: encodeReadable(args),
    executionMode: 'native',
    fixture: {calls: []},
    timeoutMs: 30000,
  };
  const prepared = await prepareTinkerTask(task, {traceFormat: 'actions-only'});

  // Extract causal code.load requests from prepared.turnEvents
  const tracedLoads = [];
  const seen = new Set();
  for (const ev of (prepared.turnEvents ?? [])) {
    if (ev.kind === 'code.load') {
      for (const req of ev.arguments) {
        const k = JSON.stringify(req);
        if (!seen.has(k)) { seen.add(k); tracedLoads.push(req); }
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
    const rList = await sess.step(asstList, 0);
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
    const rSearch = await sess.step(asstSearch, 0);
    if (rSearch.done) throw new Error(`${taskId}: code.search ended session early`);
    messages.push(asstSearch, ...rSearch.messages);

    // 3. Targeted code.load batches (up to 6 files/symbols within crisp token budget)
    if (tracedLoads.length === 0 && rSearch.messages?.length) {
      try {
        const searchObs = JSON.parse(rSearch.messages[0].content)?.value ?? {};
        const m0 = searchObs.matches?.[0];
        if (m0?.path && (m0.path in files)) {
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
      const desc = batch.map(r => r.symbol ? `${r.path}:${r.symbol}` : r.path).join(', ');
      const asstLoad = makeAssistantToolCall(
        CODE_LOAD_OPERATION,
        batch,
        'call_' + callSeq,
        `Load targeted source via code.load: ${desc}.`,
      );
      const rLoad = await sess.step(asstLoad, 0);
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
      `Traced ${entry} across ${selected.length} loaded module(s) in ${fileCount}-file repository -> ${prepared.outcome.kind}.`,
    );
    const fin = await sess.step(finalAsst, 0);
    if (!fin.done || !fin.grade.success || !fin.grade.complete) {
      throw new Error(`${taskId}: completion failed: ${JSON.stringify(fin.grade)}`);
    }
    messages.push(finalAsst);
  } finally {
    sess.close();
  }

  const {total: totalTok, maxTurn: maxTurnTok, initPrompt: initPromptTok} = episodeTokenStats(messages);
  if (totalTok > MAX_CONTEXT_TOKENS || maxTurnTok > MAX_TURN_TOKENS || initPromptTok > MAX_INITIAL_PROMPT_TOKENS) {
    throw new Error(`${taskId}: token budget exceeded (total=${totalTok}, init=${initPromptTok}, maxTurn=${maxTurnTok})`);
  }

  const grade = await replayAndVerifyTwice(prepared.task, messages, {isCli: false});
  const lang = /\.(?:ts|tsx|mts|cts)$/i.test(entryFile) ? 'ts' : 'js';

  const row = {
    schema: TINKER_EXECUTION_SCHEMA,
    id: prepared.id,
    family: prepared.family,
    sourceHash: prepared.sourceHash,
    split_component: `w4js-oss-search:${repoName}`,
    task: prepared.task,
    messages,
    metadata: {
      wave: 'wave4',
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
      initialPromptTokens: initPromptTok,
      totalContextTokens: totalTok,
      maxTurnTokens: maxTurnTok,
    },
  };
  if (!isPreexportedRow(row)) throw new Error(`${taskId}: failed isPreexportedRow`);
  return row;
}

async function buildTrackCJsTasks() {
  const rows = [];

  // 13+ distinct real-world >120-file JS/TS OSS repos!
  const repoSpecs = [
    {
      repo: 'ramda__ramda',
      subdirs: ['source'],
      priorityPaths: ['source/pipe.js', 'source/map.js', 'source/filter.js', 'source/groupBy.js', 'source/uniq.js', 'source/flatten.js', 'source/mergeDeepRight.js', 'source/internal'],
      includeTests: false,
      maxFiles: 380,
      isTs: false,
      tasks: [
        [
          'pipe-filter-map',
          `import pipe from './source/pipe.js';\nimport filter from './source/filter.js';\nimport map from './source/map.js';\nexport function run(xs) { return pipe(filter(x => x % 2 === 0), map(x => x * 5))(xs); }\n`,
          [[1, 2, 3, 4, 5, 6]],
          {prefix: 'source/', glob: '*.js', maxEntries: 40},
          {query: 'function pipe', pathPrefix: 'source/', maxResults: 10},
        ],
        [
          'groupby-uniq',
          `import groupBy from './source/groupBy.js';\nimport uniq from './source/uniq.js';\nexport function run(words) { return groupBy(w => String(w.length), uniq(words)); }\n`,
          [['go', 'js', 'py', 'go', 'rust', 'ts']],
          {prefix: 'source/', glob: '*.js', maxEntries: 40},
          {query: 'groupBy', pathPrefix: 'source/', maxResults: 12},
        ],
        [
          'merge-deep-right',
          `import mergeDeepRight from './source/mergeDeepRight.js';\nexport function run(a, b) { return mergeDeepRight(a, b); }\n`,
          [{db: {host: 'a', port: 5432}, debug: false}, {db: {port: 5433}, debug: true}],
          {prefix: 'source/internal/', glob: '*.js', maxEntries: 35},
          {query: 'mergeDeepRight', pathPrefix: 'source/', maxResults: 10},
        ],
        [
          'flatten-sum',
          `import flatten from './source/flatten.js';\nexport function run(nested) { return flatten(nested).reduce((a, b) => a + b, 0); }\n`,
          [[1, [2, [3, 4]], [5]]],
          {prefix: 'source/', glob: '*.js', maxEntries: 40},
          {query: 'flatten', pathPrefix: 'source/', maxResults: 10},
        ],
      ],
    },
    {
      repo: 'remeda__remeda',
      subdirs: ['packages/remeda/src'],
      priorityPaths: ['packages/remeda/src/pipe.ts', 'packages/remeda/src/chunk.ts', 'packages/remeda/src/groupBy.ts', 'packages/remeda/src/unique.ts', 'packages/remeda/src/pick.ts', 'packages/remeda/src/internal'],
      includeTests: false,
      maxFiles: 260,
      isTs: true,
      tasks: [
        [
          'pipe-chunk',
          `import {pipe} from './packages/remeda/src/pipe';\nimport {chunk} from './packages/remeda/src/chunk';\nexport function run(xs: number[]) { return pipe(xs, chunk(2)); }\n`,
          [[10, 20, 30, 40, 50]],
          {prefix: 'packages/remeda/src/', glob: '*.ts', maxEntries: 40},
          {query: 'export function chunk', pathPrefix: 'packages/remeda/src/', maxResults: 10},
        ],
        [
          'unique-groupby',
          `import {pipe} from './packages/remeda/src/pipe';\nimport {unique} from './packages/remeda/src/unique';\nimport {groupBy} from './packages/remeda/src/groupBy';\nexport function run(xs: string[]) { return pipe(xs, unique(), groupBy(s => s[0])); }\n`,
          [['ant', 'ape', 'bat', 'ant', 'bee']],
          {prefix: 'packages/remeda/src/', glob: '*.ts', maxEntries: 40},
          {query: 'export function groupBy', pathPrefix: 'packages/remeda/src/', maxResults: 10},
        ],
        [
          'pick-keys',
          `import {pick} from './packages/remeda/src/pick';\nexport function run(obj: Record<string, any>) { return pick(obj, ['id', 'role']); }\n`,
          [{id: 9, role: 'admin', secret: 'xyz'}],
          {prefix: 'packages/remeda/src/', glob: '*.ts', maxEntries: 40},
          {query: 'export function pick', pathPrefix: 'packages/remeda/src/', maxResults: 10},
        ],
      ],
    },
    {
      repo: 'trekhleb__javascript-algorithms',
      subdirs: ['src'],
      priorityPaths: ['src/algorithms/sorting', 'src/algorithms/math', 'src/algorithms/string', 'src/utils'],
      includeTests: false,
      maxFiles: 220,
      isTs: false,
      tasks: [
        [
          'merge-sort',
          `import MergeSort from './src/algorithms/sorting/merge-sort/MergeSort.js';\nexport function run(xs) { return new MergeSort().sort(xs); }\n`,
          [[9, 3, 7, 1, 5]],
          {prefix: 'src/algorithms/sorting/', glob: '*.js', includeSymbols: true, maxEntries: 35},
          {query: 'class MergeSort', pathPrefix: 'src/algorithms/sorting/', maxResults: 10},
        ],
        [
          'levenshtein',
          `import levenshteinDistance from './src/algorithms/string/levenshtein-distance/levenshteinDistance.js';\nexport function run(a, b) { return levenshteinDistance(a, b); }\n`,
          ['kitten', 'sitting'],
          {prefix: 'src/algorithms/string/', glob: '*.js', maxEntries: 35},
          {query: 'function levenshteinDistance', pathPrefix: 'src/algorithms/string/', maxResults: 10},
        ],
        [
          'euclidean-gcd',
          `import euclideanAlgorithm from './src/algorithms/math/euclidean-algorithm/euclideanAlgorithm.js';\nexport function run(a, b) { return euclideanAlgorithm(a, b); }\n`,
          [252, 105],
          {prefix: 'src/algorithms/math/', glob: '*.js', maxEntries: 35},
          {query: 'function euclideanAlgorithm', pathPrefix: 'src/algorithms/math/', maxResults: 10},
        ],
        [
          'quick-sort',
          `import QuickSort from './src/algorithms/sorting/quick-sort/QuickSort.js';\nexport function run(xs) { return new QuickSort().sort(xs); }\n`,
          [[14, 2, 8, 11, 4]],
          {prefix: 'src/algorithms/sorting/', glob: '*.js', maxEntries: 35},
          {query: 'class QuickSort', pathPrefix: 'src/algorithms/sorting/', maxResults: 10},
        ],
      ],
    },
    {
      repo: 'iamkun__dayjs',
      subdirs: ['src'],
      priorityPaths: ['src/index.js', 'src/constant.js', 'src/utils.js', 'src/locale', 'src/plugin'],
      includeTests: false,
      maxFiles: 220,
      isTs: false,
      tasks: [
        [
          'add-days-fmt',
          `import dayjs from './src/index.js';\nexport function run(s, n) { return dayjs(s).add(n, 'day').format('YYYY-MM-DD'); }\n`,
          ['2025-01-28', 6],
          {prefix: 'src/', glob: '*.js', maxEntries: 35},
          {query: 'class Dayjs', pathPrefix: 'src/', maxResults: 10},
        ],
        [
          'diff-months',
          `import dayjs from './src/index.js';\nexport function run(a, b) { return [dayjs(b).diff(dayjs(a), 'day'), dayjs(b).diff(dayjs(a), 'month')]; }\n`,
          ['2025-01-15', '2025-04-20'],
          {prefix: 'src/', glob: '*.js', maxEntries: 35},
          {query: 'monthDiff', pathPrefix: 'src/', maxResults: 10},
        ],
        [
          'start-end-month',
          `import dayjs from './src/index.js';\nexport function run(s) { const d = dayjs(s); return [d.startOf('month').format('YYYY-MM-DD'), d.endOf('month').format('YYYY-MM-DD')]; }\n`,
          ['2024-02-11'],
          {prefix: 'src/', glob: '*.js', maxEntries: 35},
          {query: 'startOf', pathPrefix: 'src/', maxResults: 10},
        ],
      ],
    },
    {
      repo: 'gcanti__fp-ts',
      subdirs: ['src', 'test'],
      priorityPaths: ['src/Either.ts', 'src/Option.ts', 'src/Array.ts', 'src/function.ts', 'src/internal.ts'],
      includeTests: true,
      maxFiles: 180,
      isTs: true,
      tasks: [
        [
          'either-chain',
          `import * as E from './src/Either';\nimport {pipe} from './src/function';\nexport function run(n: number) { return pipe(E.right(n), E.chain(x => x > 0 ? E.right(x * 3) : E.left('neg')), E.getOrElse(() => -1)); }\n`,
          [14],
          {prefix: 'src/', glob: '*.ts', maxEntries: 40},
          {query: 'export const right', pathPrefix: 'src/', maxResults: 10},
        ],
        [
          'option-filter',
          `import * as O from './src/Option';\nimport {pipe} from './src/function';\nexport function run(xs: (number | null)[]) { return xs.map(x => pipe(O.fromNullable(x), O.map(v => v + 10), O.getOrElse(() => 0))); }\n`,
          [[5, null, 12]],
          {prefix: 'src/', glob: '*.ts', maxEntries: 40},
          {query: 'fromNullable', pathPrefix: 'src/', maxResults: 10},
        ],
        [
          'either-left-recover',
          `import * as E from './src/Either';\nimport {pipe} from './src/function';\nexport function run(n: number) { return pipe(E.right(n), E.filterOrElse(x => x >= 10, () => 'small'), E.fold(e => 'err:' + e, v => 'ok:' + v)); }\n`,
          [4],
          {prefix: 'src/', glob: '*.ts', maxEntries: 40},
          {query: 'filterOrElse', pathPrefix: 'src/', maxResults: 10},
        ],
      ],
    },
    {
      repo: 'ecrmnn__collect-js',
      subdirs: ['src', 'test'],
      priorityPaths: ['src'],
      includeTests: true,
      maxFiles: 190,
      isTs: false,
      tasks: [
        [
          'unique-sort',
          `const collect = require('./src/index.js');\nexport function run(xs) { return collect(xs).unique().sort((a, b) => a - b).all(); }\n`,
          [[5, 2, 5, 1, 9, 2]],
          {prefix: 'src/methods/', glob: '*.js', maxEntries: 40},
          {query: 'function unique', pathPrefix: 'src/methods/', maxResults: 10},
        ],
        [
          'pluck-sum',
          `const collect = require('./src/index.js');\nexport function run(items) { return [collect(items).pluck('name').all(), collect(items).sum('price')]; }\n`,
          [[{name: 'pen', price: 3}, {name: 'book', price: 15}, {name: 'pad', price: 7}]],
          {prefix: 'src/methods/', glob: '*.js', maxEntries: 40},
          {query: 'function pluck', pathPrefix: 'src/methods/', maxResults: 10},
        ],
        [
          'chunk-collapse',
          `const collect = require('./src/index.js');\nexport function run(xs) { return collect(xs).chunk(2).map(c => c.sum()).all(); }\n`,
          [[1, 2, 3, 4, 5]],
          {prefix: 'src/methods/', glob: '*.js', maxEntries: 40},
          {query: 'function chunk', pathPrefix: 'src/methods/', maxResults: 10},
        ],
      ],
    },
    {
      repo: 'Evercoder__culori',
      subdirs: ['src'],
      priorityPaths: ['src'],
      includeTests: false,
      maxFiles: 200,
      isTs: false,
      tasks: [
        [
          'rgb-to-hex',
          `import {parse, formatHex} from './src/index.js';\nexport function run(c) { return formatHex(parse(c)); }\n`,
          ['rgb(64, 128, 255)'],
          {prefix: 'src/', glob: '*.js', maxEntries: 40},
          {query: 'formatHex', pathPrefix: 'src/', maxResults: 10},
        ],
        [
          'hsl-to-rgb',
          `import {converter, formatHex} from './src/index.js';\nexport function run(c) { const toRgb = converter('rgb'); return formatHex(toRgb(c)); }\n`,
          ['hsl(120, 100%, 25%)'],
          {prefix: 'src/hsl/', glob: '*.js', maxEntries: 25},
          {query: 'convertHslToRgb', pathPrefix: 'src/', maxResults: 10},
        ],
        [
          'wcag-contrast',
          `import {wcagContrast} from './src/index.js';\nexport function run(a, b) { return Math.round(wcagContrast(a, b) * 100) / 100; }\n`,
          ['#000000', '#ffffff'],
          {prefix: 'src/wcag/', glob: '*.js', maxEntries: 20},
          {query: 'wcagContrast', pathPrefix: 'src/', maxResults: 10},
        ],
      ],
    },
    {
      repo: 'wanasit__chrono',
      subdirs: ['src'],
      priorityPaths: ['src'],
      includeTests: false,
      maxFiles: 280,
      isTs: true,
      tasks: [
        [
          'parse-en-relative',
          `import * as chrono from './src/index';\nexport function run(text: string) { const res = chrono.parse(text, new Date('2025-05-10T09:00:00Z')); return res.map(r => ({text: r.text, y: r.start.get('year'), m: r.start.get('month'), d: r.start.get('day')})); }\n`,
          ['Deploy tomorrow at noon'],
          {prefix: 'src/locales/en/parsers/', glob: '*.ts', maxEntries: 35},
          {query: 'ENCasualDateParser', pathPrefix: 'src/locales/en/', maxResults: 10},
        ],
        [
          'parse-iso-date',
          `import * as chrono from './src/index';\nexport function run(text: string) { const d = chrono.parseDate(text, new Date('2025-01-01T00:00:00Z')); return d ? d.toISOString().slice(0, 10) : null; }\n`,
          ['Release scheduled for August 15, 2025'],
          {prefix: 'src/locales/en/parsers/', glob: '*.ts', maxEntries: 35},
          {query: 'ENMonthNameMiddleEndianParser', pathPrefix: 'src/locales/en/', maxResults: 10},
        ],
        [
          'strict-parse',
          `import * as chrono from './src/index';\nexport function run(text: string) { return chrono.strict.parse(text, new Date('2025-01-01T00:00:00Z')).map(r => r.text); }\n`,
          ['Meeting on 2025-09-21'],
          {prefix: 'src/common/parsers/', glob: '*.ts', maxEntries: 25},
          {query: 'ISOFormatParser', pathPrefix: 'src/', maxResults: 10},
        ],
      ],
    },
    {
      repo: 'ianstormtaylor__superstruct',
      subdirs: ['src', 'test'],
      priorityPaths: ['src'],
      includeTests: true,
      maxFiles: 255,
      isTs: true,
      tasks: [
        [
          'validate-ok',
          `import {object, number, string, array, validate} from './src/index';\nexport function run(data: unknown) { const S = object({id: number(), tags: array(string())}); const [err, val] = validate(data, S); return {ok: !err, val: val ?? null}; }\n`,
          [{id: 7, tags: ['cli', 'ts']}],
          {prefix: 'src/structs/', glob: '*.ts', includeSymbols: true, maxEntries: 25},
          {query: 'export function validate', pathPrefix: 'src/', maxResults: 10},
        ],
        [
          'validate-fail-path',
          `import {object, number, string, validate} from './src/index';\nexport function run(data: unknown) { const S = object({user: object({age: number(), name: string()})}); const [err] = validate(data, S); return err ? {path: err.path, type: err.type} : null; }\n`,
          [{user: {age: 'old', name: 'Ada'}}],
          {prefix: 'src/', glob: '*.ts', maxEntries: 30},
          {query: 'class StructError', pathPrefix: 'src/', maxResults: 10},
        ],
        [
          'defaulted-coerce',
          `import {object, number, defaulted, create} from './src/index';\nexport function run(data: unknown) { const S = object({retries: defaulted(number(), 3)}); return create(data, S); }\n`,
          [{}],
          {prefix: 'src/structs/', glob: '*.ts', maxEntries: 25},
          {query: 'export function defaulted', pathPrefix: 'src/structs/', maxResults: 10},
        ],
      ],
    },
    {
      repo: 'date-fns__date-fns',
      subdirs: ['pkgs/core/src'],
      priorityPaths: [
        'pkgs/core/src/addDays',
        'pkgs/core/src/subDays',
        'pkgs/core/src/differenceInCalendarDays',
        'pkgs/core/src/toDate',
        'pkgs/core/src/constructFrom',
        'pkgs/core/src/constructNow',
        'pkgs/core/src/startOfDay',
        'pkgs/core/src/constants',
        'pkgs/core/src/_lib',
        'pkgs/core/src/isWeekend',
        'pkgs/core/src/isLeapYear',
      ],
      includeTests: false,
      maxFiles: 185,
      isTs: true,
      tasks: [
        [
          'add-days',
          `import {addDays} from './pkgs/core/src/addDays/index';\nexport function run(iso: string, n: number) { return addDays(new Date(iso), n).toISOString().slice(0, 10); }\n`,
          ['2025-03-28T00:00:00.000Z', 5],
          {prefix: 'pkgs/core/src/addDays/', glob: '*.ts', maxEntries: 20},
          {query: 'export function addDays', pathPrefix: 'pkgs/core/src/', maxResults: 10},
        ],
        [
          'is-leap-year',
          `import {isLeapYear} from './pkgs/core/src/isLeapYear/index';\nexport function run(years: number[]) { return years.map(y => isLeapYear(new Date(Date.UTC(y, 0, 1)))); }\n`,
          [[2020, 2023, 2024, 2100]],
          {prefix: 'pkgs/core/src/isLeapYear/', glob: '*.ts', maxEntries: 20},
          {query: 'export function isLeapYear', pathPrefix: 'pkgs/core/src/', maxResults: 10},
        ],
        [
          'is-weekend',
          `import {isWeekend} from './pkgs/core/src/isWeekend/index';\nexport function run(dates: string[]) { return dates.map(d => isWeekend(new Date(d))); }\n`,
          [['2025-05-02T12:00:00Z', '2025-05-03T12:00:00Z', '2025-05-04T12:00:00Z']],
          {prefix: 'pkgs/core/src/isWeekend/', glob: '*.ts', maxEntries: 20},
          {query: 'export function isWeekend', pathPrefix: 'pkgs/core/src/', maxResults: 10},
        ],
      ],
    },
    {
      repo: 'fabian-hiller__valibot',
      subdirs: ['library/src'],
      priorityPaths: [
        'library/src/storages',
        'library/src/utils',
        'library/src/types',
        'library/src/methods/getDefault',
        'library/src/methods/getFallback',
        'library/src/schemas/string',
        'library/src/schemas/number',
        'library/src/schemas/boolean',
        'library/src/schemas/object',
        'library/src/schemas/array',
        'library/src/methods/safeParse',
        'library/src/actions/minLength',
      ],
      includeTests: false,
      maxFiles: 215,
      isTs: true,
      tasks: [
        [
          'safeparse-object',
          `import {object} from './library/src/schemas/object/object';\nimport {string} from './library/src/schemas/string/string';\nimport {number} from './library/src/schemas/number/number';\nimport {safeParse} from './library/src/methods/safeParse/safeParse';\nexport function run(x: unknown) { const S = object({name: string(), count: number()}); const r = safeParse(S, x); return {success: r.success, output: r.success ? r.output : null}; }\n`,
          [{name: 'wave4', count: 42}],
          {prefix: 'library/src/methods/safeParse/', glob: '*.ts', maxEntries: 20},
          {query: 'export function safeParse', pathPrefix: 'library/src/', maxResults: 10},
        ],
        [
          'safeparse-array-fail',
          `import {array} from './library/src/schemas/array/array';\nimport {number} from './library/src/schemas/number/number';\nimport {safeParse} from './library/src/methods/safeParse/safeParse';\nexport function run(x: unknown) { const r = safeParse(array(number()), x); return {success: r.success, issues: r.issues ? r.issues.length : 0}; }\n`,
          [[1, 'two', 3]],
          {prefix: 'library/src/schemas/array/', glob: '*.ts', maxEntries: 20},
          {query: 'export function array', pathPrefix: 'library/src/schemas/', maxResults: 10},
        ],
      ],
    },
    {
      repo: 'josdejong__mathjs',
      subdirs: ['src'],
      priorityPaths: ['src/plain/number', 'src/utils'],
      includeTests: false,
      maxFiles: 185,
      isTs: false,
      tasks: [
        [
          'gcd-lcm',
          `import {gcdNumber, lcmNumber} from './src/plain/number/arithmetic.js';\nexport function run(a, b) { return {gcd: gcdNumber(a, b), lcm: lcmNumber(a, b)}; }\n`,
          [84, 36],
          {prefix: 'src/plain/number/', glob: '*.js', includeSymbols: true, maxEntries: 25},
          {query: 'export function gcdNumber', pathPrefix: 'src/plain/number/', maxResults: 10},
        ],
        [
          'combinations-gamma',
          `import {combinationsNumber} from './src/plain/number/combinations.js';\nexport function run(n, k) { return combinationsNumber(n, k); }\n`,
          [10, 3],
          {prefix: 'src/plain/number/', glob: '*.js', maxEntries: 25},
          {query: 'combinationsNumber', pathPrefix: 'src/plain/number/', maxResults: 10},
        ],
        [
          'bit-ops',
          `import {bitAndNumber, bitXorNumber, leftShiftNumber} from './src/plain/number/bitwise.js';\nexport function run(a, b) { return [bitAndNumber(a, b), bitXorNumber(a, b), leftShiftNumber(a, 2)]; }\n`,
          [13, 6],
          {prefix: 'src/plain/number/', glob: '*.js', maxEntries: 25},
          {query: 'bitXorNumber', pathPrefix: 'src/plain/number/', maxResults: 10},
        ],
      ],
    },
    {
      repo: 'terser__terser',
      subdirs: ['lib', 'test'],
      priorityPaths: ['lib'],
      includeTests: true,
      maxFiles: 185,
      isTs: false,
      tasks: [
        [
          'parse-ast-body',
          `import {parse} from './lib/parse.js';\nexport function run(code) { const ast = parse(code); return ast.body.map(s => s.TYPE); }\n`,
          ['function add(a, b) { return a + b; }\nconst r = add(2, 3);'],
          {prefix: 'lib/', glob: '*.js', includeSymbols: true, maxEntries: 30},
          {query: 'function parse(', pathPrefix: 'lib/', maxResults: 10},
        ],
        [
          'parse-print-minified',
          `import {parse} from './lib/parse.js';\nexport function run(code) { return parse(code).print_to_string(); }\n`,
          ['const total = (1 + 2) * 3;\nconsole.log(total);'],
          {prefix: 'lib/', glob: '*.js', maxEntries: 30},
          {query: 'print_to_string', pathPrefix: 'lib/', maxResults: 10},
        ],
      ],
    },
  ];

  // Also build 3 realistic 165-file TypeScript/JS enterprise monorepos (distinct >120f codebases!)
  function buildJsMonorepo(prefix, domainModules, activeCode, entryFile) {
    const files = {};
    const domains = ['auth', 'billing', 'catalog', 'dispatch', 'events', 'ledger', 'metrics', 'policy', 'queue', 'routing', 'search', 'storage', 'tenant', 'webhook', 'worker'];
    for (let d = 0; d < domains.length; d++) {
      for (let m = 0; m < 10; m++) {
        const rel = `packages/${domains[d]}/src/mod_${String(m).padStart(2, '0')}.ts`;
        files[rel] = `export const MODULE_TAG = '${prefix}:${domains[d]}:${m}';\nexport function transform_${d}_${m}(x: number): number { return x * ${(d % 5) + 1} + ${m}; }\nexport function describe_${d}_${m}(name: string): string { return MODULE_TAG + ':' + name; }\n`;
      }
    }
    for (const [k, v] of Object.entries(domainModules)) files[k] = v;
    files[entryFile] = activeCode;
    return files;
  }

  const monoRepos = [
    {
      repo: 'wave4-mono-commerce-engine',
      entryFile: 'wave4_entry.ts',
      modules: {
        'packages/billing/src/tax_rules.ts': `export function computeTaxCents(subtotal: number, region: string): number {\n  const rate = region === 'EU' ? 0.2 : (region === 'CA' ? 0.13 : 0.08);\n  return Math.round(subtotal * rate);\n}\n`,
        'packages/billing/src/discount_rules.ts': `export function applyTierDiscount(subtotal: number, tier: string): number {\n  if (tier === 'enterprise' && subtotal >= 10000) return Math.round(subtotal * 0.85);\n  if (tier === 'pro' && subtotal >= 5000) return Math.round(subtotal * 0.92);\n  return subtotal;\n}\n`,
        'packages/dispatch/src/shipping_quote.ts': `export function shippingCents(weightGrams: number, express: boolean): number {\n  const base = weightGrams <= 500 ? 499 : 499 + Math.ceil((weightGrams - 500) / 250) * 150;\n  return express ? base + 700 : base;\n}\n`,
      },
      tasks: [
        [
          'checkout-enterprise-eu',
          `import {applyTierDiscount} from './packages/billing/src/discount_rules';\nimport {computeTaxCents} from './packages/billing/src/tax_rules';\nimport {shippingCents} from './packages/dispatch/src/shipping_quote';\nexport function run(subtotal: number, tier: string, region: string, grams: number, express: boolean) {\n  const disc = applyTierDiscount(subtotal, tier);\n  const tax = computeTaxCents(disc, region);\n  const ship = shippingCents(grams, express);\n  return {discounted: disc, tax, ship, total: disc + tax + ship};\n}\n`,
          [12000, 'enterprise', 'EU', 900, true],
          {prefix: 'packages/billing/src/', glob: '*.ts', includeSymbols: true, maxEntries: 25},
          {query: 'export function computeTaxCents', pathPrefix: 'packages/', maxResults: 10},
        ],
        [
          'checkout-pro-us',
          `import {applyTierDiscount} from './packages/billing/src/discount_rules';\nimport {computeTaxCents} from './packages/billing/src/tax_rules';\nimport {shippingCents} from './packages/dispatch/src/shipping_quote';\nexport function run(subtotal: number, tier: string, region: string, grams: number, express: boolean) {\n  const disc = applyTierDiscount(subtotal, tier);\n  const tax = computeTaxCents(disc, region);\n  const ship = shippingCents(grams, express);\n  return {discounted: disc, tax, ship, total: disc + tax + ship};\n}\n`,
          [6000, 'pro', 'US', 400, false],
          {prefix: 'packages/dispatch/src/', glob: '*.ts', includeSymbols: true, maxEntries: 25},
          {query: 'export function shippingCents', pathPrefix: 'packages/', maxResults: 10},
        ],
      ],
    },
    {
      repo: 'wave4-mono-expr-compiler',
      entryFile: 'wave4_entry.ts',
      modules: {
        'packages/search/src/lexer_core.ts': `export function lexExpr(src: string): string[] {\n  return src.match(/\\d+|[+\\-*/()]|[a-zA-Z_]+/g) || [];\n}\n`,
        'packages/policy/src/const_fold.ts': `export function evalRpn(tokens: string[], env: Record<string, number>): number {\n  const st: number[] = [];\n  for (const t of tokens) {\n    if (/^\\d+$/.test(t)) st.push(Number(t));\n    else if (/^[a-zA-Z_]+$/.test(t)) st.push(env[t] ?? 0);\n    else {\n      const b = st.pop()!, a = st.pop()!;\n      if (t === '+') st.push(a + b);\n      else if (t === '-') st.push(a - b);\n      else if (t === '*') st.push(a * b);\n      else st.push(Math.trunc(a / b));\n    }\n  }\n  return st[0] ?? 0;\n}\n`,
      },
      tasks: [
        [
          'lex-and-eval-rpn',
          `import {lexExpr} from './packages/search/src/lexer_core';\nimport {evalRpn} from './packages/policy/src/const_fold';\nexport function run(src: string, vars: Record<string, number>) {\n  const toks = lexExpr(src);\n  return {tokens: toks, value: evalRpn(toks, vars)};\n}\n`,
          ['x 3 + y 2 * *', {x: 4, y: 5}],
          {prefix: 'packages/policy/src/', glob: '*.ts', includeSymbols: true, maxEntries: 25},
          {query: 'export function evalRpn', pathPrefix: 'packages/', maxResults: 10},
        ],
        [
          'eval-div-sub',
          `import {lexExpr} from './packages/search/src/lexer_core';\nimport {evalRpn} from './packages/policy/src/const_fold';\nexport function run(src: string, vars: Record<string, number>) {\n  const toks = lexExpr(src);\n  return {count: toks.length, value: evalRpn(toks, vars)};\n}\n`,
          ['total 10 - 3 /', {total: 37}],
          {prefix: 'packages/search/src/', glob: '*.ts', includeSymbols: true, maxEntries: 25},
          {query: 'export function lexExpr', pathPrefix: 'packages/', maxResults: 10},
        ],
      ],
    },
    {
      repo: 'wave4-mono-telemetry-router',
      entryFile: 'wave4_entry.ts',
      modules: {
        'packages/metrics/src/slo_calc.ts': `export function errorBudgetBurn(ok: number, err: number, targetSlo: number): {rate: number; burning: boolean} {\n  const total = ok + err;\n  const rate = total === 0 ? 1 : ok / total;\n  return {rate: Math.round(rate * 10000) / 10000, burning: rate < targetSlo};\n}\n`,
        'packages/routing/src/alert_route.ts': `export function routeAlert(sev: string, burning: boolean): string[] {\n  const targets = ['slack-ops'];\n  if (burning || sev === 'p0') targets.push('pagerduty-primary');\n  if (sev === 'p0') targets.push('exec-bridge');\n  return targets;\n}\n`,
      },
      tasks: [
        [
          'slo-burn-p1',
          `import {errorBudgetBurn} from './packages/metrics/src/slo_calc';\nimport {routeAlert} from './packages/routing/src/alert_route';\nexport function run(ok: number, err: number, slo: number, sev: string) {\n  const b = errorBudgetBurn(ok, err, slo);\n  return {...b, targets: routeAlert(sev, b.burning)};\n}\n`,
          [980, 20, 0.99, 'p1'],
          {prefix: 'packages/metrics/src/', glob: '*.ts', includeSymbols: true, maxEntries: 25},
          {query: 'export function errorBudgetBurn', pathPrefix: 'packages/', maxResults: 10},
        ],
        [
          'slo-healthy-p2',
          `import {errorBudgetBurn} from './packages/metrics/src/slo_calc';\nimport {routeAlert} from './packages/routing/src/alert_route';\nexport function run(ok: number, err: number, slo: number, sev: string) {\n  const b = errorBudgetBurn(ok, err, slo);\n  return {...b, targets: routeAlert(sev, b.burning)};\n}\n`,
          [998, 2, 0.99, 'p2'],
          {prefix: 'packages/routing/src/', glob: '*.ts', includeSymbols: true, maxEntries: 25},
          {query: 'export function routeAlert', pathPrefix: 'packages/', maxResults: 10},
        ],
      ],
    },
  ];

  for (const mr of monoRepos) {
    for (const [suffix, code, args, listReq, searchReq] of mr.tasks) {
      const files = buildJsMonorepo(mr.repo, mr.modules, code, mr.entryFile);
      const taskId = `w4js-search-${mr.repo}-${suffix}`;
      const family = `w4js-search:${mr.repo}:${suffix}`;
      try {
        const row = await buildTrackCJsRow({
          taskId,
          family,
          repoName: mr.repo,
          files,
          entryFile: mr.entryFile,
          entry: 'run',
          args,
          listReq,
          searchReq,
        });
        rows.push(row);
        console.log(`    [Track C JS OK] ${taskId} files=${Object.keys(files).length} initTok=${row.metadata.initialPromptTokens} totTok=${row.metadata.totalContextTokens}`);
      } catch (err) {
        console.error(`[Track C JS SKIP] ${taskId}: ${err.name}: ${err.message}`);
      }
    }
  }

  for (const rspec of repoSpecs) {
    let baseFiles;
    try {
      baseFiles = loadOssJsFiles(rspec.repo, {
        subdirs: rspec.subdirs,
        priorityPaths: rspec.priorityPaths,
        includeTests: rspec.includeTests,
        maxFiles: rspec.maxFiles,
      });
    } catch (err) {
      console.error(`[Track C JS SKIP REPO] ${rspec.repo}: ${err.message}`);
      continue;
    }
    if (Object.keys(baseFiles).length <= ADAPTIVE_MANIFEST_FILE_THRESHOLD) {
      console.error(`[Track C JS SKIP REPO] ${rspec.repo}: only ${Object.keys(baseFiles).length} files`);
      continue;
    }
    const slug = rspec.repo.toLowerCase().replaceAll('__', '-').replaceAll('_', '-');
    const entryFile = rspec.isTs ? 'wave4_entry.ts' : 'wave4_entry.js';
    for (const [suffix, code, args, listReq, searchReq] of rspec.tasks) {
      const files = structuredClone(baseFiles);
      files[entryFile] = code;
      const taskId = `w4js-search-${slug}-${suffix}`;
      const family = `w4js-search:${rspec.repo}:${suffix}`;
      try {
        const row = await buildTrackCJsRow({
          taskId,
          family,
          repoName: rspec.repo,
          files,
          entryFile,
          entry: 'run',
          args,
          listReq,
          searchReq,
        });
        rows.push(row);
        console.log(`    [Track C JS OK] ${taskId} files=${Object.keys(files).length} initTok=${row.metadata.initialPromptTokens} totTok=${row.metadata.totalContextTokens}`);
      } catch (err) {
        console.error(`[Track C JS SKIP] ${taskId}: ${err.name}: ${err.message}`);
      }
    }
  }

  return rows;
}

// ---------------------------------------------------------------------------
// Main CLI
// ---------------------------------------------------------------------------

async function main() {
  const outDir = process.argv[2] ? path.resolve(process.argv[2]) : DEFAULT_OUTPUT_DIR;
  fs.mkdirSync(outDir, {recursive: true});
  const forbidden = loadRealExecBenchForbidden();

  console.log('Building JS/TS Wave 4 Track A (CLI & Mini node --test Runners)...');
  const trackA = await buildTrackAJsTasks();
  console.log(`  Track A JS: ${trackA.length} verified tasks across ${new Set(trackA.map(r => r.family)).size} families`);

  console.log('Building JS/TS Wave 4 Track B (Stateful Virtual World)...');
  const trackB = await buildTrackBJsTasks();
  console.log(`  Track B JS: ${trackB.length} verified tasks across ${new Set(trackB.map(r => r.family)).size} families`);

  console.log('Building JS/TS Wave 4 Track C (>120-file OSS code.list + code.search + code.load)...');
  const trackC = await buildTrackCJsTasks();
  console.log(`  Track C JS: ${trackC.length} verified tasks across ${new Set(trackC.map(r => r.metadata.ossRepo)).size} OSS repos`);

  const seen = new Set();
  const uniqueRows = [];
  for (const r of [...trackA, ...trackB, ...trackC]) {
    if (seen.has(r.id)) continue;
    seen.add(r.id);
    uniqueRows.push(r);
  }

  const leak = checkZeroLeakage(uniqueRows, forbidden);
  if (!leak.passed) {
    throw new Error('Zero-leakage check FAILED: ' + JSON.stringify(leak));
  }

  const outJsonl = path.join(outDir, 'js-tasks.jsonl');
  fs.writeFileSync(outJsonl, uniqueRows.map(r => JSON.stringify(r)).join('\n') + '\n', 'utf8');

  const summary = {
    schema: 'wave4-js-summary/1',
    generatedAt: new Date().toISOString(),
    totalTasks: uniqueRows.length,
    byTrack: {
      track_a_cli: trackA.length,
      track_b_stateful_world: trackB.length,
      track_c_code_search: trackC.length,
    },
    uniqueFamilies: new Set(uniqueRows.map(r => r.family)).size,
    uniqueTrackCFamilies: new Set(trackC.map(r => r.family)).size,
    uniqueTrackCOssRepos: [...new Set(trackC.map(r => r.metadata.ossRepo))].sort(),
    maxContextTokensEst: Math.max(0, ...uniqueRows.map(r => r.metadata.totalContextTokens)),
    maxTurnTokensEst: Math.max(0, ...uniqueRows.map(r => r.metadata.maxTurnTokens)),
    trackCFileCountRange: trackC.length ? [
      Math.min(...trackC.map(r => r.metadata.fileCount)),
      Math.max(...trackC.map(r => r.metadata.fileCount)),
    ] : [0, 0],
    zeroLeakage: leak,
  };
  fs.writeFileSync(path.join(outDir, 'js-summary.json'), JSON.stringify(summary, null, 2) + '\n', 'utf8');
  console.log(JSON.stringify(summary, null, 2));
}

main().catch(err => {
  console.error(err);
  process.exit(1);
});
