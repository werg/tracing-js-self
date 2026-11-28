import test from 'node:test';
import assert from 'node:assert/strict';
import {mkdtempSync, rmSync} from 'node:fs';
import {tmpdir} from 'node:os';
import {join} from 'node:path';

import {
  auditZeroLeakage5Axis,
  buildPartAScenarios,
  buildPartBScenarios,
  computeNormalizedSourceHash,
  loadForbiddenIdentities,
} from '../tools/tinker-build-wave5-devserver-js.mjs';
import {codebaseSourceHash} from '../src/training/tinker-codebase.js';

const OSS_CACHE = '/tmp/oss-js-scale-cache';
const STATEFUL_CACHE = '/tmp/stateful-oss-cache/js';

test('Wave 5 Part A & Part B scenarios satisfy scale, language, and diversity invariants', () => {
  const partA = buildPartAScenarios(OSS_CACHE, STATEFUL_CACHE, 18080);
  const partB = buildPartBScenarios(OSS_CACHE, STATEFUL_CACHE);
  const all = [...partA, ...partB];

  assert.equal(partA.length, 16);
  assert.equal(partB.length, 12);
  assert.equal(all.length, 28);

  const partATasks = partA.reduce((n, s) => n + s.variants.length, 0);
  const partBTasks = partB.reduce((n, s) => n + s.variants.length, 0);
  const totalTasks = partATasks + partBTasks;
  assert.ok(partATasks >= 50, `Expected >= 50 Part A tasks, got ${partATasks}`);
  assert.ok(partBTasks >= 40, `Expected >= 40 Part B tasks, got ${partBTasks}`);
  assert.ok(totalTasks >= 90, `Expected >= 90 total tasks, got ${totalTasks}`);

  const tsTasks = all
    .filter(s => s.language === 'ts')
    .reduce((n, s) => n + s.variants.length, 0);
  assert.ok(tsTasks / totalTasks >= 0.5, `Expected >= 50% TS tasks, got ${tsTasks}/${totalTasks}`);

  const seenFamilies = new Set();
  for (const scen of all) {
    assert.ok(!seenFamilies.has(scen.family), `Duplicate family: ${scen.family}`);
    seenFamilies.add(scen.family);
    const fileCount = Object.keys(scen.files).length;
    const totalChars = Object.values(scen.files).reduce((s, v) => s + v.length, 0);
    const estTokens = Math.ceil(totalChars / 3.5);
    assert.ok(fileCount >= 15 && fileCount <= 120, `${scen.repoSlug} fileCount=${fileCount}`);
    assert.ok(estTokens >= 8_000 && estTokens <= 52_000, `${scen.repoSlug} estTokens=${estTokens}`);
    assert.ok(scen.variants.length >= 3, `${scen.repoSlug} expected >= 3 counterfactual variants`);
  }
});

test('5-axis zero-leakage auditor detects synthetic collisions and clears Wave 5 scenarios', () => {
  const forbidden = loadForbiddenIdentities();
  const partA = buildPartAScenarios(OSS_CACHE, STATEFUL_CACHE, 18080);
  const partB = buildPartBScenarios(OSS_CACHE, STATEFUL_CACHE);
  const sampleRows = [...partA, ...partB].map(scen => ({
    id: `wave5-${scen.part === 'devserver' ? 'ds' : 'fs'}-${scen.repoSlug}-${scen.variants[0].suffix}`,
    family: scen.family,
    sourceHash: codebaseSourceHash(scen.files, scen.entryFile, scen.entry),
    split_component: `sc:${scen.part}:${scen.repoSlug}`,
    task: {files: scen.files, entryFile: scen.entryFile},
  }));

  const cleanAudit = auditZeroLeakage5Axis(sampleRows, forbidden);
  assert.equal(cleanAudit.passed, true);
  assert.deepEqual(cleanAudit.overlapCounts, {
    task_id: 0,
    family: 0,
    source_hash: 0,
    split_component: 0,
    normalized_source_sha256: 0,
  });

  // Synthetic 5-axis collision detection check
  const dirtyRow = {
    id: [...forbidden.ids][0],
    family: [...forbidden.families][0],
    sourceHash: [...forbidden.sourceHashes][0],
    split_component: [...forbidden.splitComponents][0],
    task: sampleRows[0].task,
  };
  const customForbidden = {
    ...forbidden,
    normSourceHashes: new Set([...forbidden.normSourceHashes, computeNormalizedSourceHash(sampleRows[0].task)]),
  };
  const dirtyAudit = auditZeroLeakage5Axis([dirtyRow], customForbidden);
  assert.equal(dirtyAudit.passed, false);
  assert.deepEqual(dirtyAudit.overlapCounts, {
    task_id: 1,
    family: 1,
    source_hash: 1,
    split_component: 1,
    normalized_source_sha256: 1,
  });
});

test('computeNormalizedSourceHash is stable across comment and whitespace edits', () => {
  const a = computeNormalizedSourceHash({
    entryFile: 'server/app.ts',
    files: {'server/app.ts': '// header\nexport function run() {\n  return 1;\n}\n'},
  });
  const b = computeNormalizedSourceHash({
    entryFile: 'server/app.ts',
    files: {'server/app.ts': '/* block */ export function run() { return 1; }'},
  });
  assert.equal(a, b);
  assert.ok(a.startsWith('mf:'));
});
