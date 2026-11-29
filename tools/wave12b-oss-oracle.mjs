#!/usr/bin/env node
/**
 * Real-world OSS execution oracle for Wave 12B Track A (12 JS/TS multi-file repos).
 *
 * Reads a JSON request from stdin:
 *   { "repoRoot": "/tmp/wave12b-repos/js", "calls": [ { "repoKey": ..., "phase1Input": ..., "phase2Input": ... }, ... ] }
 * Executes the real OSS source modules directly via TypeScript transpilation + CJS loader
 * and writes JSON results to stdout.
 */
import fs from 'node:fs';
import path from 'node:path';
import { createRequire } from 'node:module';
import ts from 'typescript';

const nodeRequire = createRequire(import.meta.url);

function makeLoader() {
  const cache = new Map();
  function resolveFile(baseDir, spec) {
    const raw = path.resolve(baseDir, spec);
    const cands = [
      raw,
      raw + '.ts',
      raw + '.js',
      raw.replace(/\.js$/, '.ts'),
      path.join(raw, 'index.ts'),
      path.join(raw, 'index.js'),
    ];
    for (const c of cands) {
      if (fs.existsSync(c) && fs.statSync(c).isFile()) return c;
    }
    throw new Error(`Cannot resolve ${spec} from ${baseDir}`);
  }
  return function load(rootDir, entryRel) {
    function inner(absPath) {
      if (cache.has(absPath)) return cache.get(absPath).exports;
      const src = fs.readFileSync(absPath, 'utf8');
      const js = ts.transpileModule(src, {
        fileName: absPath,
        compilerOptions: {
          module: ts.ModuleKind.CommonJS,
          target: ts.ScriptTarget.ES2022,
          esModuleInterop: true,
          allowJs: true,
        },
      }).outputText;
      const mod = { exports: {} };
      cache.set(absPath, mod);
      const dir = path.dirname(absPath);
      const localRequire = (spec) => {
        if (spec.startsWith('.') || spec.startsWith('/')) return inner(resolveFile(dir, spec));
        return nodeRequire(spec);
      };
      const fn = new Function('exports', 'require', 'module', '__filename', '__dirname', js);
      fn(mod.exports, localRequire, mod, absPath, dir);
      return mod.exports;
    }
    return inner(resolveFile(rootDir, entryRel));
  };
}

function runRepoOracle(load, repoRoot, call) {
  const { repoKey, p1, p2 } = call;
  switch (repoKey) {
    case 'colinhacks__zod': {
      const z = load(`${repoRoot}/colinhacks__zod/packages/zod/src/v3`, './external.ts');
      const schema1 = z.object({
        id: z.string().min(2),
        units: z.array(z.number().int().positive()),
        weight: z.number().int().min(1),
      });
      const parsed1 = schema1.parse({ id: p1.id, units: p1.items, weight: p1.weight });
      const metric1 = parsed1.units.reduce((acc, v) => acc + v * parsed1.weight, 0);
      const schema2 = z.object({
        score: z.number().int(),
        mode: z.enum(['standard', 'escalated']),
        verdict: z.enum(['approved', 'queued']),
      });
      const parsed2 = schema2.parse({ score: p2.finalScore, mode: p2.routeMode, verdict: p2.verdict });
      return {
        ossP1Tag: `zod:valid:${parsed1.id}:n=${parsed1.units.length}`,
        ossP1Metric: metric1,
        ossP2Digest: `zod:${parsed2.verdict}:${parsed2.mode}:${parsed2.score}`,
      };
    }
    case 'josdejong__jsonrepair': {
      const m = load(`${repoRoot}/josdejong__jsonrepair/src`, './regular/jsonrepair.ts');
      const raw1 = `{id: '${p1.id}', vals: [${p1.items.join(', ')},], w: ${p1.weight},}`;
      const fixed1 = m.jsonrepair(raw1);
      const obj1 = JSON.parse(fixed1);
      const metric1 = obj1.vals.reduce((a, b) => a + b * obj1.w, 0);
      const raw2 = `{verdict: '${p2.verdict}', mode: '${p2.routeMode}', total: ${p2.finalScore},}`;
      const fixed2 = m.jsonrepair(raw2);
      const obj2 = JSON.parse(fixed2);
      return {
        ossP1Tag: `jsonrepair:len=${fixed1.length}:id=${obj1.id}`,
        ossP1Metric: metric1,
        ossP2Digest: `repaired:${obj2.verdict}:${obj2.total}`,
      };
    }
    case 'harrisiirak__cron-parser': {
      const mf = load(`${repoRoot}/harrisiirak__cron-parser/src/fields`, './CronMinute.ts');
      const hf = load(`${repoRoot}/harrisiirak__cron-parser/src/fields`, './CronHour.ts');
      const mins = Array.from(new Set(p1.items.map((x) => x % 60))).sort((a, b) => a - b);
      const hrs = Array.from(new Set(p1.items.map((x, i) => (x + i * p1.weight) % 24))).sort((a, b) => a - b);
      const mObj = new mf.CronMinute(mins).serialize();
      const hObj = new hf.CronHour(hrs).serialize();
      const metric1 = mObj.values.reduce((a, b) => a + b, 0) * p1.weight + hObj.values.reduce((a, b) => a + b, 0) * 10;
      const m2 = new mf.CronMinute([p2.finalScore % 60, (p2.finalScore + 15) % 60].sort((a, b) => a - b)).serialize();
      return {
        ossP1Tag: `cron:m=${mObj.values.join(',')}:h=${hObj.values.join(',')}`,
        ossP1Metric: metric1,
        ossP2Digest: `cron2:${p2.verdict}:m=${m2.values.join(',')}`,
      };
    }
    case 'd3__d3-shape': {
      const pieMod = load(`${repoRoot}/d3__d3-shape/src`, './pie.js');
      const arcs1 = pieMod.default().sort(null)(p1.items);
      const endAngles = arcs1.map((a) => Math.round(a.endAngle * 100));
      const metric1 = endAngles.reduce((a, b) => a + b, 0) + p1.weight * 25;
      const arcs2 = pieMod.default().sort(null)([Math.max(1, p2.finalScore), Math.max(1, p2.threshold)]);
      const share = Math.round((arcs2[0].endAngle / (2 * Math.PI)) * 1000);
      return {
        ossP1Tag: `pie:ends=${endAngles.join('/')}`,
        ossP1Metric: metric1,
        ossP2Digest: `pie2:${p2.verdict}:share=${share}`,
      };
    }
    case 'd3__d3-geo': {
      const cart = load(`${repoRoot}/d3__d3-geo/src`, './cartesian.js');
      const pt = cart.cartesian([(p1.items[0] % 60) * (Math.PI / 180), (p1.items[1] % 45) * (Math.PI / 180)]);
      const scaled = pt.map((v) => Math.round(v * 1000));
      const metric1 = Math.abs(scaled[0]) + Math.abs(scaled[1]) + Math.abs(scaled[2]) + p1.weight * 40;
      const pt2 = cart.cartesian([(p2.finalScore % 90) * (Math.PI / 180), 0]);
      return {
        ossP1Tag: `geo:xyz=${scaled.join(',')}`,
        ossP1Metric: metric1,
        ossP2Digest: `geo2:${p2.verdict}:x=${Math.round(pt2[0] * 1000)}`,
      };
    }
    case 'jashkenas__underscore': {
      const chunkMod = load(`${repoRoot}/jashkenas__underscore/modules`, './chunk.js');
      const groupByMod = load(`${repoRoot}/jashkenas__underscore/modules`, './groupBy.js');
      const chunks = chunkMod.default(p1.items, 2);
      const grouped = groupByMod.default(p1.items, (n) => (n % 2 === 0 ? 'even' : 'odd'));
      const metric1 = chunks.reduce((acc, ch) => acc + ch.reduce((a, b) => a + b, 0), 0) * p1.weight;
      const p2Chunks = chunkMod.default([p2.finalScore, p2.threshold, p2.bonus, p2.nextSeq], 2);
      return {
        ossP1Tag: `us:chunks=${chunks.length}:even=${(grouped.even || []).length}:odd=${(grouped.odd || []).length}`,
        ossP1Metric: metric1,
        ossP2Digest: `us2:${p2.verdict}:s0=${p2Chunks[0][0] + p2Chunks[0][1]}`,
      };
    }
    case 'olivernn__lunr.js': {
      const lunr = load(`${repoRoot}/olivernn__lunr.js`, './lunr.js');
      const idx = lunr(function () {
        this.ref('id');
        this.field('body');
        this.add({ id: 'doc-a', body: `consensus ledger ${p1.id} telemetry` });
        this.add({ id: 'doc-b', body: `routing pipeline ${p1.region} shard` });
      });
      const hits = idx.search('consensus');
      const topRef = hits.length ? hits[0].ref : 'none';
      const metric1 = p1.items.reduce((a, b) => a + b, 0) * p1.weight + hits.length * 35;
      const idx2 = lunr(function () {
        this.ref('id');
        this.field('status');
        this.add({ id: p1.id, status: `${p2.verdict} ${p2.routeMode}` });
      });
      const h2 = idx2.search(p2.verdict);
      return {
        ossP1Tag: `lunr:top=${topRef}:hits=${hits.length}`,
        ossP1Metric: metric1,
        ossP2Digest: `lunr2:${p2.verdict}:matched=${h2.length}`,
      };
    }
    case 'adaltas__node-csv': {
      const csv = load(`${repoRoot}/adaltas__node-csv/packages/csv-parse/lib`, './sync.js');
      const csvText = 'k,v\n' + p1.items.map((v, i) => `item${i},${v}`).join('\n');
      const rows = csv.parse(csvText, { columns: true });
      const metric1 = rows.reduce((acc, r) => acc + Number(r.v) * p1.weight, 0);
      const csv2 = `id,verdict,score\n${p1.id},${p2.verdict},${p2.finalScore}`;
      const rows2 = csv.parse(csv2, { columns: true });
      return {
        ossP1Tag: `csv:rows=${rows.length}:k0=${rows[0].k}`,
        ossP1Metric: metric1,
        ossP2Digest: `csv2:${rows2[0].verdict}:${rows2[0].score}`,
      };
    }
    case 'gildas-lormeau__zip.js': {
      const crcMod = load(`${repoRoot}/gildas-lormeau__zip.js/lib/core/streams/codecs`, './crc32.js');
      const c1 = new crcMod.Crc32();
      c1.append(new TextEncoder().encode(`${p1.id}:${p1.items.join(',')}`));
      const crcVal1 = c1.get() >>> 0;
      const metric1 = (crcVal1 % 400) + p1.items.reduce((a, b) => a + b, 0) * p1.weight;
      const c2 = new crcMod.Crc32();
      c2.append(new TextEncoder().encode(`${p1.id}:${p2.verdict}:${p2.finalScore}`));
      const crcVal2 = (c2.get() >>> 0).toString(16).padStart(8, '0');
      return {
        ossP1Tag: `zipcrc:${crcVal1.toString(16).padStart(8, '0')}`,
        ossP1Metric: metric1,
        ossP2Digest: `zipcrc2:${p2.verdict}:${crcVal2}`,
      };
    }
    case 'js-joda__js-joda': {
      const joda = load(`${repoRoot}/js-joda__js-joda/packages/core/src`, './js-joda.js');
      const baseDate = joda.LocalDate.parse('2026-06-01').plusDays(p1.items[0] % 45);
      const metric1 = baseDate.dayOfYear() + p1.items.reduce((a, b) => a + b, 0) * p1.weight;
      const finalDate = baseDate.plusDays(p2.verdict === 'approved' ? 14 : 30);
      return {
        ossP1Tag: `joda:${baseDate.toString()}`,
        ossP1Metric: metric1,
        ossP2Digest: `joda2:${p2.verdict}:${finalDate.toString()}`,
      };
    }
    case 'estools__escope': {
      const varMod = load(`${repoRoot}/estools__escope/src`, './variable.js');
      const vars = p1.items.map((v, i) => new varMod.default(`sym_${i}_${v}`, null));
      const names = vars.map((v) => v.name);
      const metric1 = names.reduce((acc, s) => acc + s.length * 15, 0) + p1.items.reduce((a, b) => a + b, 0) * p1.weight;
      const v2 = new varMod.default(`out_${p2.verdict}_${p2.finalScore}`, null);
      return {
        ossP1Tag: `escope:vars=${names.join('|')}`,
        ossP1Metric: metric1,
        ossP2Digest: `escope2:${v2.name}`,
      };
    }
    case 'showdownjs__showdown': {
      const sd = load(`${repoRoot}/showdownjs__showdown/dist`, './showdown.js');
      const conv = new sd.Converter({ noHeaderId: true });
      const html1 = conv.makeHtml(`# ${p1.id}\n\n**items**: ${p1.items.join(', ')}`);
      const metric1 = html1.length * 2 + p1.items.reduce((a, b) => a + b, 0) * p1.weight;
      const html2 = conv.makeHtml(`_${p2.verdict}_: **${p2.finalScore}**`);
      return {
        ossP1Tag: `showdown:htmlLen=${html1.length}`,
        ossP1Metric: metric1,
        ossP2Digest: `showdown2:${html2}`,
      };
    }
    default:
      throw new Error(`Unsupported JS/TS OSS repoKey: ${repoKey}`);
  }
}

const raw = fs.readFileSync(0, 'utf8');
const req = JSON.parse(raw);
const load = makeLoader();
const results = req.calls.map((c) => runRepoOracle(load, req.repoRoot, c));
process.stdout.write(JSON.stringify({ ok: true, results }) + '\n');
