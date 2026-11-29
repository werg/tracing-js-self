#!/usr/bin/env node
// Wave 13B — Move #1A: Frontend Browser-DOM History API SPA Routers + Nested-JSON Storage Builder.
//
// Generates 64 verified JS & TS Browser-DOM SPA tasks across 16 brand-new families
// (32 counterfactual causal pairs):
//   - 8 single-file Browser-DOM SPA families (32 tasks, 16 pairs):
//     History API (pushState, replaceState, back/forward/go, popstate), route params,
//     query strings, auth/dirty-form guards, 404 fallbacks, breadcrumbs/active-nav DOM,
//     nested JSON string escaping inside localStorage/sessionStorage (browser.storageSet/Get),
//     browser.confirm accept vs cancel, FormData validation, and fetch optimistic UI vs rollback.
//   - 8 multi-file (12-26 files) TS & JS Browser-DOM SPA families (32 tasks, 16 pairs):
//     Real multi-module SPA architecture (router/, store/, guards/, views/, api/, components/,
//     utils/) exercising on-demand code.load with parallel batched code.load turns!
//
// Every task is exported via exportTinkerExample() (running live Node worker + semantic trace +
// full createTinkerSession replay audit) with deterministic verification.

import {createHash} from 'node:crypto';
import {mkdirSync, writeFileSync} from 'node:fs';
import {dirname, resolve} from 'node:path';
import {fileURLToPath} from 'node:url';
import {parseArgs} from 'node:util';
import {exportTinkerExample} from '../src/training/tinker-execution.js';
import {
  recordMultiFileBrowserFixture,
  recordSingleFileBrowserFixture,
} from './tinker-build-frontend-wave2.mjs';

process.on('unhandledRejection', () => {});

const __dirname = dirname(fileURLToPath(import.meta.url));
const DEFAULT_OUT = resolve(__dirname, '../runs/wave13b-targeted-bottlenecks/spa-routers.jsonl');

function sha256(text) {
  return createHash('sha256').update(String(text)).digest('hex');
}

// ============================================================================
// PART 1: 8 SINGLE-FILE BROWSER-DOM SPA ROUTER + NESTED-JSON STORAGE FAMILIES
// (4 tasks = 2 causal pairs per family => 32 tasks, 8 families, 16 pairs)
// ============================================================================

function buildSingleFileSpaSpecs() {
  const specs = [];

  // ---- Family 1: wave13b-spa:docs-portal-router ----
  // History API pushState vs replaceState + back()/popstate + 404 fallback + nested JSON bookmarks
  {
    const html = `<!doctype html><html><body>
      <nav id="top-nav">
        <a data-route="/docs/guides/intro" class="nav-link">Intro</a>
        <a data-route="/docs/api/router" class="nav-link">Router API</a>
        <a data-route="/docs/api/storage" class="nav-link">Storage API</a>
      </nav>
      <ol id="breadcrumbs"></ol>
      <main id="view"></main>
      <span id="status-code">200</span>
    </body></html>`;

    const source = `
function run(actions) {
  const PAGES = {
    'guides/intro': { title: 'Getting Started', summary: 'Install and boot the SPA shell.' },
    'api/router': { title: 'Router Reference', summary: 'pushState, replaceState, and popstate hooks.' },
    'api/storage': { title: 'Storage Codec', summary: 'Nested JSON envelope serialization.' },
  };
  const trail = [];

  function matchRoute(pathname, search) {
    const m = /^\\/docs\\/([a-z0-9-]+)\\/([a-z0-9-]+)$/.exec(pathname);
    const params = new URLSearchParams(search || '');
    const version = params.get('v') || '1';
    const lang = params.get('lang') || 'en';
    if (!m) return { ok: false, status: 404, section: null, slug: null, version, lang };
    const key = m[1] + '/' + m[2];
    const page = PAGES[key];
    if (!page) return { ok: false, status: 404, section: m[1], slug: m[2], version, lang };
    return { ok: true, status: 200, section: m[1], slug: m[2], version, lang, page };
  }

  function render(trigger) {
    const matched = matchRoute(window.location.pathname, window.location.search);
    const statusEl = document.getElementById('status-code');
    const viewEl = document.getElementById('view');
    const crumbsEl = document.getElementById('breadcrumbs');
    statusEl.textContent = String(matched.status);
    crumbsEl.innerHTML = '';
    const crumbs = matched.ok
      ? ['Docs', matched.section, matched.slug]
      : ['Docs', '404'];
    for (const label of crumbs) {
      const li = document.createElement('li');
      li.textContent = label;
      crumbsEl.appendChild(li);
    }
    for (const link of document.querySelectorAll('#top-nav a.nav-link')) {
      const active = link.getAttribute('data-route') === window.location.pathname;
      if (active) {
        link.classList.add('active');
        link.setAttribute('aria-current', 'page');
      } else {
        link.classList.remove('active');
        link.removeAttribute('aria-current');
      }
    }
    if (matched.ok) {
      viewEl.innerHTML = '<h1>' + matched.page.title + ' (v' + matched.version + '/' + matched.lang + ')</h1><p>' + matched.page.summary + '</p>';
    } else {
      viewEl.innerHTML = '<h1>Not Found</h1><p data-missing="' + window.location.pathname + '">Unknown doc path</p>';
    }
    trail.push({
      trigger,
      path: window.location.pathname,
      search: window.location.search,
      status: matched.status,
      historyLen: window.history.length,
      stateTag: window.history.state ? window.history.state.tag : null,
    });
  }

  window.addEventListener('popstate', (ev) => {
    render('popstate:' + (ev.state ? ev.state.tag : 'initial'));
  });

  render('init');

  for (const act of actions) {
    if (act.type === 'push') {
      window.history.pushState({ tag: act.tag }, '', act.url);
      render('push:' + act.tag);
    } else if (act.type === 'replace') {
      window.history.replaceState({ tag: act.tag }, '', act.url);
      render('replace:' + act.tag);
    } else if (act.type === 'back') {
      window.history.back();
    } else if (act.type === 'forward') {
      window.history.forward();
    } else if (act.type === 'bookmark') {
      const raw = window.localStorage.getItem('docs_bookmarks_v2');
      const env = raw ? JSON.parse(raw) : { count: 0, entriesJson: '[]' };
      const list = JSON.parse(env.entriesJson);
      list.push({ path: window.location.pathname, search: window.location.search, note: act.note });
      const nextEnv = {
        count: list.length,
        lastUpdatedBy: act.tag || 'user',
        entriesJson: JSON.stringify(list),
      };
      window.localStorage.setItem('docs_bookmarks_v2', JSON.stringify(nextEnv));
    }
  }

  const activeRoutes = Array.from(document.querySelectorAll('#top-nav a.active')).map(el => el.getAttribute('data-route'));
  const breadcrumbs = Array.from(document.querySelectorAll('#breadcrumbs li')).map(el => el.textContent);
  return {
    finalPath: window.location.pathname,
    finalSearch: window.location.search,
    statusCode: Number(document.getElementById('status-code').textContent),
    heading: document.querySelector('#view h1').textContent,
    activeRoutes,
    breadcrumbs,
    historyLength: window.history.length,
    trail,
    storedRaw: window.localStorage.getItem('docs_bookmarks_v2'),
  };
}`.trim();

    const fam = 'wave13b-spa:docs-portal-router';
    const cases = [
      {
        suffix: 'pair1-valid-vs-404-a',
        pair: `${fam}:p1`,
        variant: 'valid-route',
        args: [[
          {type: 'push', tag: 's1', url: '/docs/api/router?v=2&lang=en'},
          {type: 'bookmark', tag: 'b1', note: 'router "core"'},
          {type: 'push', tag: 's2', url: '/docs/api/storage?v=3&lang=de'},
          {type: 'back'},
        ]],
        storage: {local: {'docs_bookmarks_v2': JSON.stringify({count: 1, lastUpdatedBy: 'seed', entriesJson: JSON.stringify([{path: '/docs/guides/intro', search: '', note: 'start'}])})}},
      },
      {
        suffix: 'pair1-valid-vs-404-b',
        pair: `${fam}:p1`,
        variant: '404-then-back',
        args: [[
          {type: 'push', tag: 's1', url: '/docs/api/router?v=2&lang=en'},
          {type: 'bookmark', tag: 'b1', note: 'router "core"'},
          {type: 'push', tag: 's2', url: '/docs/api/nonexistent?v=3&lang=de'},
          {type: 'back'},
        ]],
        storage: {local: {'docs_bookmarks_v2': JSON.stringify({count: 1, lastUpdatedBy: 'seed', entriesJson: JSON.stringify([{path: '/docs/guides/intro', search: '', note: 'start'}])})}},
      },
      {
        suffix: 'pair2-push-vs-replace-a',
        pair: `${fam}:p2`,
        variant: 'push-chain',
        args: [[
          {type: 'push', tag: 'r1', url: '/docs/api/router?v=2'},
          {type: 'push', tag: 'r2', url: '/docs/api/storage?v=2'},
          {type: 'back'},
          {type: 'bookmark', tag: 'after-back', note: 'landed'},
        ]],
        storage: {local: {}},
      },
      {
        suffix: 'pair2-push-vs-replace-b',
        pair: `${fam}:p2`,
        variant: 'replace-chain',
        args: [[
          {type: 'push', tag: 'r1', url: '/docs/api/router?v=2'},
          {type: 'replace', tag: 'r2', url: '/docs/api/storage?v=2'},
          {type: 'back'},
          {type: 'bookmark', tag: 'after-back', note: 'landed'},
        ]],
        storage: {local: {}},
      },
    ];
    for (const c of cases) {
      specs.push({
        id: `wave13b-spa-docs-router-${c.suffix}`,
        family: fam,
        pairId: c.pair,
        variant: c.variant,
        source,
        entry: 'run',
        args: c.args,
        initialHtml: html,
        initialUrl: 'https://docs.acme.test/docs/guides/intro',
        storage: c.storage,
        features: ['browser-dom', 'spa-history-router', 'nested-json-storage', 'causal-pair'],
      });
    }
  }

  // ---- Family 2: wave13b-spa:auth-guard-workspace ----
  // Route guard replaceState redirect to /login?next=..., double-encoded sessionStorage JSON, confirm logout
  {
    const html = `<!doctype html><html><body>
      <header id="banner" data-auth="anon">Guest</header>
      <main id="outlet"></main>
      <div id="flash"></div>
    </body></html>`;

    const source = `
function run(steps) {
  const PROTECTED = ['/admin/users', '/admin/billing', '/workspace/keys'];
  const events = [];

  function readSession() {
    const raw = window.sessionStorage.getItem('auth_envelope');
    if (!raw) return null;
    const outer = JSON.parse(raw);
    const claims = JSON.parse(outer.claimsJson);
    return { token: outer.token, claims };
  }

  function writeSession(token, claims) {
    const payload = {
      token,
      claimsJson: JSON.stringify(claims),
    };
    window.sessionStorage.setItem('auth_envelope', JSON.stringify(payload));
  }

  function navigate(targetUrl, mode) {
    const resolved = new URL(targetUrl, window.location.href);
    const sess = readSession();
    const isProtected = PROTECTED.includes(resolved.pathname);
    if (isProtected && (!sess || (resolved.pathname.startsWith('/admin/') && sess.claims.role !== 'admin'))) {
      const reason = sess ? 'forbidden' : 'unauthenticated';
      const redirectUrl = '/login?next=' + encodeURIComponent(resolved.pathname + resolved.search) + '&reason=' + reason;
      window.history.replaceState({ redirectedFrom: resolved.pathname, reason }, '', redirectUrl);
      document.getElementById('banner').setAttribute('data-auth', sess ? sess.claims.role : 'anon');
      document.getElementById('outlet').textContent = 'Login required (' + reason + ')';
      document.getElementById('flash').textContent = 'Redirected from ' + resolved.pathname;
      events.push({ kind: 'guard-redirect', to: window.location.pathname + window.location.search, reason });
      return;
    }
    if (mode === 'replace') {
      window.history.replaceState({ path: resolved.pathname }, '', resolved.pathname + resolved.search);
    } else {
      window.history.pushState({ path: resolved.pathname }, '', resolved.pathname + resolved.search);
    }
    document.getElementById('banner').setAttribute('data-auth', sess ? sess.claims.role : 'anon');
    document.getElementById('banner').textContent = sess ? ('User:' + sess.claims.sub + ':' + sess.claims.role) : 'Guest';
    document.getElementById('outlet').textContent = 'Page:' + resolved.pathname;
    events.push({ kind: 'rendered', path: window.location.pathname, historyLen: window.history.length });
  }

  window.addEventListener('popstate', () => {
    document.getElementById('outlet').textContent = 'Pop:' + window.location.pathname;
    events.push({ kind: 'popstate', path: window.location.pathname, state: window.history.state });
  });

  for (const s of steps) {
    if (s.type === 'nav') {
      navigate(s.url, s.mode || 'push');
    } else if (s.type === 'login') {
      writeSession(s.token, s.claims);
      const q = new URLSearchParams(window.location.search);
      const next = q.get('next') || '/workspace/keys';
      navigate(next, 'replace');
    } else if (s.type === 'logout') {
      const ok = window.confirm('Sign out of ' + window.location.pathname + '?');
      if (ok) {
        window.sessionStorage.removeItem('auth_envelope');
        navigate('/login?reason=signed_out', 'replace');
      } else {
        document.getElementById('flash').textContent = 'Logout cancelled';
        events.push({ kind: 'logout-cancelled', path: window.location.pathname });
      }
    } else if (s.type === 'back') {
      window.history.back();
    }
  }

  return {
    href: window.location.pathname + window.location.search,
    historyLength: window.history.length,
    banner: document.getElementById('banner').textContent,
    authAttr: document.getElementById('banner').getAttribute('data-auth'),
    outlet: document.getElementById('outlet').textContent,
    flash: document.getElementById('flash').textContent,
    sessionAfter: window.sessionStorage.getItem('auth_envelope'),
    events,
  };
}`.trim();

    const fam = 'wave13b-spa:auth-guard-workspace';
    const adminEnv = JSON.stringify({token: 'tok-adm-9', claimsJson: JSON.stringify({sub: 'ada', role: 'admin', scopes: ['read', 'write']})});
    const memberEnv = JSON.stringify({token: 'tok-mem-4', claimsJson: JSON.stringify({sub: 'ben', role: 'member', scopes: ['read']})});
    const cases = [
      {
        suffix: 'pair1-role-guard-admin',
        pair: `${fam}:p1`,
        variant: 'admin-allowed',
        args: [[
          {type: 'nav', url: '/admin/billing?cycle=q4'},
          {type: 'nav', url: '/workspace/keys'},
          {type: 'back'},
        ]],
        storage: {session: {'auth_envelope': adminEnv}},
        dialogs: {},
      },
      {
        suffix: 'pair1-role-guard-member',
        pair: `${fam}:p1`,
        variant: 'member-redirected',
        args: [[
          {type: 'nav', url: '/admin/billing?cycle=q4'},
          {type: 'login', token: 'tok-elev-7', claims: {sub: 'ben', role: 'admin', scopes: ['read', 'billing']}},
        ]],
        storage: {session: {'auth_envelope': memberEnv}},
        dialogs: {},
      },
      {
        suffix: 'pair2-logout-confirm-accept',
        pair: `${fam}:p2`,
        variant: 'confirm-true',
        args: [[
          {type: 'nav', url: '/workspace/keys'},
          {type: 'logout'},
        ]],
        storage: {session: {'auth_envelope': adminEnv}},
        dialogs: {confirm: [true]},
      },
      {
        suffix: 'pair2-logout-confirm-cancel',
        pair: `${fam}:p2`,
        variant: 'confirm-false',
        args: [[
          {type: 'nav', url: '/workspace/keys'},
          {type: 'logout'},
        ]],
        storage: {session: {'auth_envelope': adminEnv}},
        dialogs: {confirm: [false]},
      },
    ];
    for (const c of cases) {
      specs.push({
        id: `wave13b-spa-auth-guard-${c.suffix}`,
        family: fam,
        pairId: c.pair,
        variant: c.variant,
        source,
        entry: 'run',
        args: c.args,
        initialHtml: html,
        initialUrl: 'https://app.acme.test/',
        storage: c.storage,
        dialogs: c.dialogs,
        features: ['browser-dom', 'spa-history-router', 'nested-json-storage', 'browser-confirm', 'causal-pair'],
      });
    }
  }

  // ---- Family 3: wave13b-spa:checkout-cart-nested-json ----
  // Nested JSON string escaping in browser.storageSet + confirm + fetch optimistic UI vs rollback
  {
    const html = `<!doctype html><html><body>
      <ul id="cart-items"></ul>
      <div id="total" data-cents="0">$0.00</div>
      <div id="toast"></div>
    </body></html>`;

    const source = `
async function run(action) {
  const raw = window.localStorage.getItem('cart_state_v3');
  const envelope = raw ? JSON.parse(raw) : { currency: 'USD', itemsJson: '[]', promoJson: 'null' };
  let items = JSON.parse(envelope.itemsJson);
  let promo = JSON.parse(envelope.promoJson);

  function renderCart(msg) {
    const ul = document.getElementById('cart-items');
    ul.innerHTML = '';
    let subtotal = 0;
    for (const it of items) {
      subtotal += it.priceCents * it.qty;
      const li = document.createElement('li');
      li.setAttribute('data-sku', it.sku);
      li.textContent = it.sku + 'x' + it.qty;
      ul.appendChild(li);
    }
    const discount = promo ? Math.min(subtotal, promo.offCents) : 0;
    const total = subtotal - discount;
    const totalEl = document.getElementById('total');
    totalEl.setAttribute('data-cents', String(total));
    totalEl.textContent = '$' + (total / 100).toFixed(2);
    if (msg !== undefined) document.getElementById('toast').textContent = msg;
    return total;
  }

  function persist() {
    const next = {
      currency: envelope.currency,
      itemsJson: JSON.stringify(items),
      promoJson: JSON.stringify(promo),
    };
    window.localStorage.setItem('cart_state_v3', JSON.stringify(next));
  }

  renderCart('ready');
  const prevItems = structuredClone(items);
  const prevPromo = structuredClone(promo);

  if (action.kind === 'remove_item') {
    const confirmed = window.confirm('Remove ' + action.sku + ' from cart?');
    if (!confirmed) {
      document.getElementById('toast').textContent = 'Kept ' + action.sku;
      return {
        committed: false,
        totalCents: Number(document.getElementById('total').getAttribute('data-cents')),
        toast: document.getElementById('toast').textContent,
        itemCount: items.length,
      };
    }
    items = items.filter(it => it.sku !== action.sku);
    renderCart('Removing ' + action.sku + '...');
    persist();
    const res = await fetch('https://api.shop.test/cart/items/' + action.sku, {
      method: 'DELETE',
      headers: { 'x-client': 'spa-v3' },
    });
    if (!res.ok) {
      items = prevItems;
      promo = prevPromo;
      renderCart('Rollback:' + res.status);
      persist();
      return {
        committed: false,
        httpStatus: res.status,
        totalCents: Number(document.getElementById('total').getAttribute('data-cents')),
        toast: document.getElementById('toast').textContent,
        itemCount: items.length,
        stored: window.localStorage.getItem('cart_state_v3'),
      };
    }
    window.history.replaceState({ cartCount: items.length }, '', '/cart?count=' + items.length);
    document.getElementById('toast').textContent = 'Removed ' + action.sku;
    return {
      committed: true,
      httpStatus: res.status,
      path: window.location.pathname + window.location.search,
      totalCents: Number(document.getElementById('total').getAttribute('data-cents')),
      toast: document.getElementById('toast').textContent,
      itemCount: items.length,
      stored: window.localStorage.getItem('cart_state_v3'),
    };
  }

  // kind === 'apply_promo'
  promo = { code: action.code, offCents: action.offCents, label: 'Code "' + action.code + '"' };
  renderCart('Applying ' + action.code);
  persist();
  const res = await fetch('https://api.shop.test/cart/promo', {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify({ code: action.code, itemsJson: JSON.stringify(items) }),
  });
  if (!res.ok) {
    const errBody = await res.json();
    promo = prevPromo;
    renderCart('Rejected:' + errBody.error);
    persist();
    return {
      committed: false,
      httpStatus: res.status,
      totalCents: Number(document.getElementById('total').getAttribute('data-cents')),
      toast: document.getElementById('toast').textContent,
      stored: window.localStorage.getItem('cart_state_v3'),
    };
  }
  const body = await res.json();
  promo = { code: action.code, offCents: body.approvedOffCents, label: 'Verified "' + action.code + '"' };
  renderCart('Applied ' + action.code);
  persist();
  window.history.pushState({ promo: action.code }, '', '/cart?promo=' + action.code);
  return {
    committed: true,
    httpStatus: res.status,
    path: window.location.pathname + window.location.search,
    totalCents: Number(document.getElementById('total').getAttribute('data-cents')),
    toast: document.getElementById('toast').textContent,
    stored: window.localStorage.getItem('cart_state_v3'),
  };
}`.trim();

    const fam = 'wave13b-spa:checkout-cart-nested-json';
    const seedCart = JSON.stringify({
      currency: 'USD',
      itemsJson: JSON.stringify([{sku: 'KB-90', priceCents: 4500, qty: 1}, {sku: 'MS-12', priceCents: 2000, qty: 2}]),
      promoJson: 'null',
    });
    const cases = [
      {
        suffix: 'pair1-remove-confirm-accept-vs-cancel-a',
        pair: `${fam}:p1`,
        variant: 'confirm-accept-200',
        args: [{kind: 'remove_item', sku: 'MS-12'}],
        storage: {local: {'cart_state_v3': seedCart}},
        dialogs: {confirm: [true]},
        http: [{status: 200, json: {ok: true}}],
      },
      {
        suffix: 'pair1-remove-confirm-accept-vs-cancel-b',
        pair: `${fam}:p1`,
        variant: 'confirm-cancel',
        args: [{kind: 'remove_item', sku: 'MS-12'}],
        storage: {local: {'cart_state_v3': seedCart}},
        dialogs: {confirm: [false]},
        http: [],
      },
      {
        suffix: 'pair2-promo-200-vs-422-a',
        pair: `${fam}:p2`,
        variant: 'promo-200-commit',
        args: [{kind: 'apply_promo', code: 'SAVE15', offCents: 1500}],
        storage: {local: {'cart_state_v3': seedCart}},
        dialogs: {},
        http: [{status: 200, json: {approvedOffCents: 1500}}],
      },
      {
        suffix: 'pair2-promo-200-vs-422-b',
        pair: `${fam}:p2`,
        variant: 'promo-422-rollback',
        args: [{kind: 'apply_promo', code: 'SAVE15', offCents: 1500}],
        storage: {local: {'cart_state_v3': seedCart}},
        dialogs: {},
        http: [{status: 422, json: {error: 'expired_coupon'}}],
      },
    ];
    for (const c of cases) {
      specs.push({
        id: `wave13b-spa-cart-nested-${c.suffix}`,
        family: fam,
        pairId: c.pair,
        variant: c.variant,
        source,
        entry: 'run',
        args: c.args,
        initialHtml: html,
        initialUrl: 'https://shop.acme.test/cart',
        storage: c.storage,
        dialogs: c.dialogs,
        http: c.http,
        features: ['browser-dom', 'spa-history-router', 'nested-json-storage', 'browser-confirm', 'http-fetch', 'optimistic-rollback', 'causal-pair'],
      });
    }
  }

  // ---- Family 4: wave13b-spa:formdata-wizard-router ----
  // Multi-step FormData validation + pushState/back popstate restoring draft + fetch submit 201 vs 400
  {
    const html = `<!doctype html><html><body>
      <div id="step-indicator">step-1</div>
      <form id="wiz-form">
        <input name="email" value="" />
        <input name="org" value="" />
        <input name="seats" value="1" />
      </form>
      <div id="err-box"></div>
      <div id="done-box"></div>
    </body></html>`;

    const source = `
async function run(input) {
  const form = document.getElementById('wiz-form');
  const errBox = document.getElementById('err-box');
  const stepEl = document.getElementById('step-indicator');
  const log = [];

  window.addEventListener('popstate', (ev) => {
    const st = ev.state || { step: 1, draft: {} };
    stepEl.textContent = 'step-' + st.step;
    if (st.draft && st.draft.email !== undefined) form.querySelector('[name="email"]').value = st.draft.email;
    log.push({ ev: 'popstate', path: window.location.pathname, step: st.step });
  });

  // Step 1: populate and validate via FormData
  form.querySelector('[name="email"]').value = input.email;
  form.querySelector('[name="org"]').value = input.org;
  form.querySelector('[name="seats"]').value = String(input.seats);

  const fd = new FormData(form);
  const email = String(fd.get('email') || '').trim();
  const org = String(fd.get('org') || '').trim();
  const seats = Number(fd.get('seats') || 0);
  const errs = [];
  if (!email.includes('@')) errs.push('invalid_email');
  if (org.length < 2) errs.push('short_org');
  if (!Number.isInteger(seats) || seats < 1 || seats > 50) errs.push('bad_seats');

  if (errs.length > 0) {
    errBox.textContent = errs.join(',');
    return { ok: false, stage: 'validate', errs, path: window.location.pathname, log };
  }

  const draft = { email, org, seats };
  window.history.replaceState({ step: 1, draft }, '', '/onboarding/step/1');
  window.history.pushState({ step: 2, draft }, '', '/onboarding/step/2?seats=' + seats);
  stepEl.textContent = 'step-2';
  window.localStorage.setItem('onboard_draft', JSON.stringify({
    step: 2,
    draftJson: JSON.stringify(draft),
  }));

  if (input.goBackAndFixEmail) {
    window.history.back();
    form.querySelector('[name="email"]').value = input.goBackAndFixEmail;
    const fd2 = new FormData(form);
    draft.email = String(fd2.get('email')).trim();
    window.history.pushState({ step: 2, draft }, '', '/onboarding/step/2?revised=1');
    stepEl.textContent = 'step-2';
    window.localStorage.setItem('onboard_draft', JSON.stringify({
      step: 2,
      draftJson: JSON.stringify(draft),
    }));
  }

  const res = await fetch('https://api.acme.test/onboarding', {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify(draft),
  });
  const body = await res.json();
  if (!res.ok) {
    errBox.textContent = body.message || ('HTTP ' + res.status);
    return {
      ok: false,
      stage: 'submit',
      httpStatus: res.status,
      error: errBox.textContent,
      path: window.location.pathname + window.location.search,
      historyLength: window.history.length,
      log,
      savedDraft: window.localStorage.getItem('onboard_draft'),
    };
  }
  window.history.replaceState({ step: 3, accountId: body.accountId }, '', '/onboarding/complete/' + body.accountId);
  stepEl.textContent = 'step-3';
  document.getElementById('done-box').textContent = 'Created ' + body.accountId;
  window.localStorage.removeItem('onboard_draft');
  return {
    ok: true,
    accountId: body.accountId,
    path: window.location.pathname,
    step: stepEl.textContent,
    historyLength: window.history.length,
    log,
  };
}`.trim();

    const fam = 'wave13b-spa:formdata-wizard-router';
    const cases = [
      {
        suffix: 'pair1-valid-vs-invalid-formdata-a',
        pair: `${fam}:p1`,
        variant: 'valid-201',
        args: [{email: 'ops@nova.io', org: 'Nova', seats: 5}],
        http: [{status: 201, json: {accountId: 'acc_501'}}],
      },
      {
        suffix: 'pair1-valid-vs-invalid-formdata-b',
        pair: `${fam}:p1`,
        variant: 'invalid-formdata',
        args: [{email: 'not-an-email', org: 'N', seats: 0}],
        http: [],
      },
      {
        suffix: 'pair2-back-revise-201-vs-400-a',
        pair: `${fam}:p2`,
        variant: 'back-revise-201',
        args: [{email: 'old@nova.io', org: 'Nova', seats: 4, goBackAndFixEmail: 'new@nova.io'}],
        http: [{status: 201, json: {accountId: 'acc_502'}}],
      },
      {
        suffix: 'pair2-back-revise-201-vs-400-b',
        pair: `${fam}:p2`,
        variant: 'back-revise-400',
        args: [{email: 'old@nova.io', org: 'Nova', seats: 4, goBackAndFixEmail: 'new@nova.io'}],
        http: [{status: 400, json: {message: 'domain_blocked'}}],
      },
    ];
    for (const c of cases) {
      specs.push({
        id: `wave13b-spa-formdata-wiz-${c.suffix}`,
        family: fam,
        pairId: c.pair,
        variant: c.variant,
        source,
        entry: 'run',
        args: c.args,
        initialHtml: html,
        initialUrl: 'https://app.acme.test/onboarding/step/1',
        http: c.http,
        features: ['browser-dom', 'spa-history-router', 'formdata-validation', 'nested-json-storage', 'http-fetch', 'causal-pair'],
      });
    }
  }

  // ---- Family 5: wave13b-spa:issue-tracker-query-router ----
  // Query-string filter via replaceState vs detail pushState + back() popstate + optimistic DELETE + rollback
  {
    const html = `<!doctype html><html><body>
      <div id="filter-bar"></div>
      <ul id="issue-list"></ul>
      <section id="detail"></section>
      <div id="alert-bar"></div>
    </body></html>`;

    const source = `
async function run(plan) {
  let issues = [
    { id: 'ISS-1', title: 'Fix popstate', status: 'open', tag: 'router' },
    { id: 'ISS-2', title: 'Escape quotes', status: 'open', tag: 'storage' },
    { id: 'ISS-3', title: 'Audit logs', status: 'closed', tag: 'router' },
  ];
  const pops = [];

  function renderCurrent() {
    const path = window.location.pathname;
    const params = new URLSearchParams(window.location.search);
    const detailEl = document.getElementById('detail');
    const ul = document.getElementById('issue-list');
    const m = /^\\/issues\\/([A-Z0-9-]+)$/.exec(path);
    if (m) {
      const found = issues.find(i => i.id === m[1]);
      detailEl.textContent = found ? (found.id + ':' + found.title + '[' + found.status + ']') : '404:' + m[1];
      return;
    }
    detailEl.textContent = '';
    const st = params.get('status') || 'all';
    const tag = params.get('tag') || 'all';
    document.getElementById('filter-bar').textContent = 'status=' + st + '&tag=' + tag;
    const visible = issues.filter(i => (st === 'all' || i.status === st) && (tag === 'all' || i.tag === tag));
    ul.innerHTML = '';
    for (const i of visible) {
      const li = document.createElement('li');
      li.setAttribute('data-id', i.id);
      li.textContent = i.id;
      ul.appendChild(li);
    }
  }

  window.addEventListener('popstate', () => {
    pops.push(window.location.pathname + window.location.search);
    renderCurrent();
  });

  renderCurrent();

  for (const op of plan) {
    if (op.type === 'filter') {
      const q = new URLSearchParams();
      if (op.status) q.set('status', op.status);
      if (op.tag) q.set('tag', op.tag);
      window.history.replaceState({ filter: op }, '', '/issues?' + q.toString());
      renderCurrent();
    } else if (op.type === 'open') {
      window.history.pushState({ issueId: op.id }, '', '/issues/' + op.id);
      renderCurrent();
    } else if (op.type === 'back') {
      window.history.back();
    } else if (op.type === 'delete') {
      if (!window.confirm('Delete ' + op.id + '?')) {
        document.getElementById('alert-bar').textContent = 'cancelled:' + op.id;
        continue;
      }
      const snapshot = structuredClone(issues);
      issues = issues.filter(i => i.id !== op.id);
      renderCurrent();
      const res = await fetch('https://api.tracker.test/issues/' + op.id, { method: 'DELETE' });
      if (!res.ok) {
        issues = snapshot;
        renderCurrent();
        document.getElementById('alert-bar').textContent = 'rollback:' + res.status;
      } else {
        document.getElementById('alert-bar').textContent = 'deleted:' + op.id;
        window.history.back();
      }
    }
  }

  return {
    url: window.location.pathname + window.location.search,
    filterBar: document.getElementById('filter-bar').textContent,
    visibleIds: Array.from(document.querySelectorAll('#issue-list li')).map(li => li.textContent),
    detail: document.getElementById('detail').textContent,
    alert: document.getElementById('alert-bar').textContent,
    pops,
    remaining: issues.map(i => i.id),
  };
}`.trim();

    const fam = 'wave13b-spa:issue-tracker-query-router';
    const cases = [
      {
        suffix: 'pair1-delete-200-vs-500-a',
        pair: `${fam}:p1`,
        variant: 'delete-200-back',
        args: [[
          {type: 'filter', status: 'open', tag: 'router'},
          {type: 'open', id: 'ISS-1'},
          {type: 'delete', id: 'ISS-1'},
        ]],
        dialogs: {confirm: [true]},
        http: [{status: 200, json: {deleted: true}}],
      },
      {
        suffix: 'pair1-delete-200-vs-500-b',
        pair: `${fam}:p1`,
        variant: 'delete-500-rollback',
        args: [[
          {type: 'filter', status: 'open', tag: 'router'},
          {type: 'open', id: 'ISS-1'},
          {type: 'delete', id: 'ISS-1'},
        ]],
        dialogs: {confirm: [true]},
        http: [{status: 500, json: {error: 'db_locked'}}],
      },
      {
        suffix: 'pair2-open-found-vs-404-a',
        pair: `${fam}:p2`,
        variant: 'open-known-then-cancel-delete',
        args: [[
          {type: 'filter', status: 'open'},
          {type: 'open', id: 'ISS-2'},
          {type: 'delete', id: 'ISS-2'},
          {type: 'back'},
        ]],
        dialogs: {confirm: [false]},
        http: [],
      },
      {
        suffix: 'pair2-open-found-vs-404-b',
        pair: `${fam}:p2`,
        variant: 'open-404-then-back',
        args: [[
          {type: 'filter', status: 'open'},
          {type: 'open', id: 'ISS-999'},
          {type: 'back'},
        ]],
        dialogs: {},
        http: [],
      },
    ];
    for (const c of cases) {
      specs.push({
        id: `wave13b-spa-issues-${c.suffix}`,
        family: fam,
        pairId: c.pair,
        variant: c.variant,
        source,
        entry: 'run',
        args: c.args,
        initialHtml: html,
        initialUrl: 'https://tracker.acme.test/issues',
        dialogs: c.dialogs,
        http: c.http,
        features: ['browser-dom', 'spa-history-router', 'browser-confirm', 'http-fetch', 'optimistic-rollback', 'causal-pair'],
      });
    }
  }

  // ---- Family 6: wave13b-spa:settings-tabs-storage-sync ----
  // Tab routing + dirty-form confirm navigation guard + nested JSON prefs + PATCH 200 vs 409
  {
    const html = `<!doctype html><html><body>
      <nav id="tabs">
        <button data-tab="profile" class="active">Profile</button>
        <button data-tab="security">Security</button>
        <button data-tab="billing">Billing</button>
      </nav>
      <div id="panel"></div>
      <div id="sync-status">clean</div>
    </body></html>`;

    const source = `
async function run(cfg) {
  let dirty = Boolean(cfg.startDirty);
  const raw = window.localStorage.getItem('prefs_v4');
  let envelope = raw ? JSON.parse(raw) : { theme: 'light', rulesJson: '{"notify":false,"digest":"weekly"}' };
  let rules = JSON.parse(envelope.rulesJson);

  function activateTab(tab) {
    for (const btn of document.querySelectorAll('#tabs button')) {
      if (btn.getAttribute('data-tab') === tab) btn.classList.add('active');
      else btn.classList.remove('active');
    }
    document.getElementById('panel').textContent = 'tab:' + tab + '|theme:' + envelope.theme + '|digest:' + rules.digest;
  }

  activateTab('profile');

  if (cfg.newDigest) {
    rules.digest = cfg.newDigest;
    dirty = true;
    document.getElementById('sync-status').textContent = 'dirty';
  }

  if (cfg.saveFirst) {
    const prevEnv = structuredClone(envelope);
    const nextEnv = { theme: cfg.newTheme || envelope.theme, rulesJson: JSON.stringify(rules) };
    envelope = nextEnv;
    window.localStorage.setItem('prefs_v4', JSON.stringify(nextEnv));
    const res = await fetch('https://api.acme.test/settings', {
      method: 'PATCH',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify(nextEnv),
    });
    if (!res.ok) {
      envelope = prevEnv;
      rules = JSON.parse(prevEnv.rulesJson);
      window.localStorage.setItem('prefs_v4', JSON.stringify(prevEnv));
      document.getElementById('sync-status').textContent = 'conflict:' + res.status;
    } else {
      dirty = false;
      document.getElementById('sync-status').textContent = 'saved';
    }
  }

  let navigated = false;
  if (cfg.targetTab) {
    if (dirty) {
      const ok = window.confirm('Discard unsaved changes and switch to ' + cfg.targetTab + '?');
      if (ok) {
        dirty = false;
        window.history.pushState({ tab: cfg.targetTab }, '', '/settings/' + cfg.targetTab);
        activateTab(cfg.targetTab);
        navigated = true;
      }
    } else {
      window.history.pushState({ tab: cfg.targetTab }, '', '/settings/' + cfg.targetTab);
      activateTab(cfg.targetTab);
      navigated = true;
    }
  }

  return {
    path: window.location.pathname,
    navigated,
    dirty,
    activeTab: document.querySelector('#tabs button.active').getAttribute('data-tab'),
    panel: document.getElementById('panel').textContent,
    syncStatus: document.getElementById('sync-status').textContent,
    stored: window.localStorage.getItem('prefs_v4'),
  };
}`.trim();

    const fam = 'wave13b-spa:settings-tabs-storage-sync';
    const seedPrefs = JSON.stringify({theme: 'dark', rulesJson: JSON.stringify({notify: true, digest: 'daily'})});
    const cases = [
      {
        suffix: 'pair1-dirty-guard-accept-vs-cancel-a',
        pair: `${fam}:p1`,
        variant: 'guard-accept',
        args: [{newDigest: 'hourly', targetTab: 'security', saveFirst: false}],
        storage: {local: {'prefs_v4': seedPrefs}},
        dialogs: {confirm: [true]},
        http: [],
      },
      {
        suffix: 'pair1-dirty-guard-accept-vs-cancel-b',
        pair: `${fam}:p1`,
        variant: 'guard-cancel',
        args: [{newDigest: 'hourly', targetTab: 'security', saveFirst: false}],
        storage: {local: {'prefs_v4': seedPrefs}},
        dialogs: {confirm: [false]},
        http: [],
      },
      {
        suffix: 'pair2-patch-200-vs-409-a',
        pair: `${fam}:p2`,
        variant: 'patch-200-then-nav',
        args: [{newDigest: 'realtime', newTheme: 'contrast', targetTab: 'billing', saveFirst: true}],
        storage: {local: {'prefs_v4': seedPrefs}},
        dialogs: {},
        http: [{status: 200, json: {saved: true}}],
      },
      {
        suffix: 'pair2-patch-200-vs-409-b',
        pair: `${fam}:p2`,
        variant: 'patch-409-rollback-dirty-nav-cancel',
        args: [{newDigest: 'realtime', newTheme: 'contrast', targetTab: 'billing', saveFirst: true}],
        storage: {local: {'prefs_v4': seedPrefs}},
        dialogs: {confirm: [false]},
        http: [{status: 409, json: {error: 'stale_etag'}}],
      },
    ];
    for (const c of cases) {
      specs.push({
        id: `wave13b-spa-settings-${c.suffix}`,
        family: fam,
        pairId: c.pair,
        variant: c.variant,
        source,
        entry: 'run',
        args: c.args,
        initialHtml: html,
        initialUrl: 'https://app.acme.test/settings/profile',
        storage: c.storage,
        dialogs: c.dialogs,
        http: c.http,
        features: ['browser-dom', 'spa-history-router', 'nested-json-storage', 'browser-confirm', 'http-fetch', 'causal-pair'],
      });
    }
  }

  // ---- Family 7: wave13b-spa:catalog-compare-history ----
  // Deep pushState chain + history.go(-2) / forward() popstate + sessionStorage nested compare matrix + fetch 200/503
  {
    const html = `<!doctype html><html><body>
      <div id="crumb"></div>
      <div id="compare-count">0</div>
      <div id="stock-badge">unknown</div>
    </body></html>`;

    const source = `
async function run(opts) {
  const historyTrace = [];
  function syncDom(sourceLabel) {
    document.getElementById('crumb').textContent = window.location.pathname + window.location.search;
    historyTrace.push({
      src: sourceLabel,
      url: window.location.pathname + window.location.search,
      len: window.history.length,
      step: window.history.state ? window.history.state.step : 'root',
    });
  }
  window.addEventListener('popstate', () => syncDom('popstate'));
  syncDom('boot');

  window.history.pushState({ step: 'cat' }, '', '/cat/' + opts.category);
  syncDom('push-cat');
  window.history.pushState({ step: 'item', sku: opts.sku }, '', '/cat/' + opts.category + '/' + opts.sku);
  syncDom('push-item');
  window.history.pushState({ step: 'compare', ids: opts.compareIds }, '', '/compare?ids=' + opts.compareIds.join(','));
  syncDom('push-compare');

  const matrix = {
    category: opts.category,
    idsJson: JSON.stringify(opts.compareIds),
    metaJson: JSON.stringify({ pinned: opts.sku, currency: 'EUR' }),
  };
  window.sessionStorage.setItem('compare_matrix', JSON.stringify(matrix));
  document.getElementById('compare-count').textContent = String(opts.compareIds.length);

  if (opts.jumpDelta !== 0) {
    window.history.go(opts.jumpDelta);
  }
  if (opts.stepForward) {
    window.history.forward();
  }

  const res = await fetch('https://api.catalog.test/stock?sku=' + opts.sku);
  if (res.ok) {
    const data = await res.json();
    document.getElementById('stock-badge').textContent = data.inStock ? ('in-stock:' + data.qty) : 'sold-out';
  } else {
    document.getElementById('stock-badge').textContent = 'unavailable:' + res.status;
  }

  return {
    finalUrl: window.location.pathname + window.location.search,
    state: window.history.state,
    historyLength: window.history.length,
    compareCount: Number(document.getElementById('compare-count').textContent),
    stockBadge: document.getElementById('stock-badge').textContent,
    storedMatrix: window.sessionStorage.getItem('compare_matrix'),
    historyTrace,
  };
}`.trim();

    const fam = 'wave13b-spa:catalog-compare-history';
    const cases = [
      {
        suffix: 'pair1-go-back2-vs-back2-forward-a',
        pair: `${fam}:p1`,
        variant: 'go-minus-2',
        args: [{category: 'audio', sku: 'HD-7', compareIds: ['HD-7', 'HD-9'], jumpDelta: -2, stepForward: false}],
        http: [{status: 200, json: {inStock: true, qty: 14}}],
      },
      {
        suffix: 'pair1-go-back2-vs-back2-forward-b',
        pair: `${fam}:p1`,
        variant: 'go-minus-2-then-forward',
        args: [{category: 'audio', sku: 'HD-7', compareIds: ['HD-7', 'HD-9'], jumpDelta: -2, stepForward: true}],
        http: [{status: 200, json: {inStock: true, qty: 14}}],
      },
      {
        suffix: 'pair2-stock-200-vs-503-a',
        pair: `${fam}:p2`,
        variant: 'stock-200-sold-out',
        args: [{category: 'monitors', sku: 'MN-32', compareIds: ['MN-32', 'MN-27', 'MN-24'], jumpDelta: -1, stepForward: false}],
        http: [{status: 200, json: {inStock: false, qty: 0}}],
      },
      {
        suffix: 'pair2-stock-200-vs-503-b',
        pair: `${fam}:p2`,
        variant: 'stock-503-fallback',
        args: [{category: 'monitors', sku: 'MN-32', compareIds: ['MN-32', 'MN-27', 'MN-24'], jumpDelta: -1, stepForward: false}],
        http: [{status: 503, json: {error: 'downstream_timeout'}}],
      },
    ];
    for (const c of cases) {
      specs.push({
        id: `wave13b-spa-catalog-${c.suffix}`,
        family: fam,
        pairId: c.pair,
        variant: c.variant,
        source,
        entry: 'run',
        args: c.args,
        initialHtml: html,
        initialUrl: 'https://catalog.acme.test/',
        http: c.http,
        features: ['browser-dom', 'spa-history-router', 'nested-json-storage', 'http-fetch', 'causal-pair'],
      });
    }
  }

  // ---- Family 8: wave13b-spa:invoice-editor-optimistic ----
  // FormData line-item validation + replaceState canonical URL + nested JSON audit + confirm void + fetch 200/402
  {
    const html = `<!doctype html><html><body>
      <form id="inv-form">
        <input name="customer" value="" />
        <input name="amount" value="0" />
      </form>
      <div id="inv-status">draft</div>
      <div id="inv-banner"></div>
    </body></html>`;

    const source = `
async function run(cmd) {
  const form = document.getElementById('inv-form');
  form.querySelector('[name="customer"]').value = cmd.customer;
  form.querySelector('[name="amount"]').value = String(cmd.amount);
  const fd = new FormData(form);
  const customer = String(fd.get('customer') || '').trim();
  const amount = Number(fd.get('amount') || 0);
  if (!customer || !Number.isFinite(amount) || amount <= 0) {
    document.getElementById('inv-banner').textContent = 'invalid-invoice';
    return { ok: false, status: 'draft', banner: 'invalid-invoice', path: window.location.pathname };
  }

  const res = await fetch('https://api.billing.test/invoices', {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify({ customer, amount }),
  });
  const body = await res.json();
  if (!res.ok) {
    document.getElementById('inv-status').textContent = 'failed';
    document.getElementById('inv-banner').textContent = body.reason || ('err-' + res.status);
    return {
      ok: false,
      httpStatus: res.status,
      status: document.getElementById('inv-status').textContent,
      banner: document.getElementById('inv-banner').textContent,
      path: window.location.pathname,
    };
  }

  const invId = body.invoiceId;
  window.history.replaceState({ invoiceId: invId, status: 'issued' }, '', '/invoices/' + invId);
  document.getElementById('inv-status').textContent = 'issued';
  const auditEntry = {
    invoiceId: invId,
    detailJson: JSON.stringify({ customer, amount, action: 'issued' }),
  };
  window.localStorage.setItem('invoice_audit', JSON.stringify(auditEntry));

  if (cmd.requestVoid) {
    const ok = window.confirm('Void invoice ' + invId + '?');
    if (ok) {
      document.getElementById('inv-status').textContent = 'voided';
      window.history.pushState({ invoiceId: invId, status: 'voided' }, '', '/invoices/' + invId + '/voided');
      window.localStorage.setItem('invoice_audit', JSON.stringify({
        invoiceId: invId,
        detailJson: JSON.stringify({ customer, amount, action: 'voided' }),
      }));
    } else {
      document.getElementById('inv-banner').textContent = 'void-cancelled';
    }
  }

  return {
    ok: true,
    invoiceId: invId,
    path: window.location.pathname,
    historyLength: window.history.length,
    status: document.getElementById('inv-status').textContent,
    banner: document.getElementById('inv-banner').textContent,
    auditRaw: window.localStorage.getItem('invoice_audit'),
  };
}`.trim();

    const fam = 'wave13b-spa:invoice-editor-optimistic';
    const cases = [
      {
        suffix: 'pair1-issue-200-vs-402-a',
        pair: `${fam}:p1`,
        variant: 'issue-200',
        args: [{customer: 'Helios Lab', amount: 1250, requestVoid: false}],
        dialogs: {},
        http: [{status: 200, json: {invoiceId: 'INV-401'}}],
      },
      {
        suffix: 'pair1-issue-200-vs-402-b',
        pair: `${fam}:p1`,
        variant: 'issue-402',
        args: [{customer: 'Helios Lab', amount: 1250, requestVoid: false}],
        dialogs: {},
        http: [{status: 402, json: {reason: 'credit_limit_exceeded'}}],
      },
      {
        suffix: 'pair2-void-confirm-accept-vs-cancel-a',
        pair: `${fam}:p2`,
        variant: 'void-accept',
        args: [{customer: 'Kestrel Co', amount: 800, requestVoid: true}],
        dialogs: {confirm: [true]},
        http: [{status: 200, json: {invoiceId: 'INV-402'}}],
      },
      {
        suffix: 'pair2-void-confirm-accept-vs-cancel-b',
        pair: `${fam}:p2`,
        variant: 'void-cancel',
        args: [{customer: 'Kestrel Co', amount: 800, requestVoid: true}],
        dialogs: {confirm: [false]},
        http: [{status: 200, json: {invoiceId: 'INV-402'}}],
      },
    ];
    for (const c of cases) {
      specs.push({
        id: `wave13b-spa-invoice-${c.suffix}`,
        family: fam,
        pairId: c.pair,
        variant: c.variant,
        source,
        entry: 'run',
        args: c.args,
        initialHtml: html,
        initialUrl: 'https://billing.acme.test/invoices/new',
        dialogs: c.dialogs,
        http: c.http,
        features: ['browser-dom', 'spa-history-router', 'formdata-validation', 'nested-json-storage', 'browser-confirm', 'http-fetch', 'causal-pair'],
      });
    }
  }

  return specs;
}

// ============================================================================
// PART 2: 8 MULTI-FILE (12-26 FILES) TS & JS BROWSER-DOM SPA FAMILIES
// (4 tasks = 2 causal pairs per family => 32 tasks, 8 families, 16 pairs)
// ============================================================================

function makePaddingModules(prefix, ext, count, domainWords) {
  const files = {};
  const isTs = ext === 'ts';
  for (let i = 1; i <= count; i++) {
    const word = domainWords[(i - 1) % domainWords.length];
    const name = `${prefix}/${word}_${i}.${ext}`;
    files[name] = isTs
      ? [
          `export interface ${word[0].toUpperCase() + word.slice(1)}Meta${i} {`,
          `  readonly id: string;`,
          `  readonly weight: number;`,
          `  readonly enabled: boolean;`,
          `}`,
          `export const DEFAULT_${word.toUpperCase()}_${i}: ${word[0].toUpperCase() + word.slice(1)}Meta${i} = {`,
          `  id: '${word}-${i}',`,
          `  weight: ${i * 10},`,
          `  enabled: ${i % 2 === 1},`,
          `};`,
          `export function format${word[0].toUpperCase() + word.slice(1)}${i}(label: string): string {`,
          `  return '[' + DEFAULT_${word.toUpperCase()}_${i}.id + '] ' + label.trim();`,
          `}`,
        ].join('\n')
      : [
          `export const DEFAULT_${word.toUpperCase()}_${i} = { id: '${word}-${i}', weight: ${i * 10}, enabled: ${i % 2 === 1} };`,
          `export function format${word[0].toUpperCase() + word.slice(1)}${i}(label) {`,
          `  return '[' + DEFAULT_${word.toUpperCase()}_${i}.id + '] ' + String(label).trim();`,
          `}`,
        ].join('\n');
  }
  return files;
}

function buildMultiFileSpaFamilies() {
  const specs = [];

  // Shared helper to construct a rich multi-file SPA with distinct architecture per domain
  const domainDefs = [
    {
      fam: 'wave13b-mf-spa/saas-console-ts',
      idPrefix: 'wave13b-mf-saas',
      ext: 'ts',
      padCount: 7,
      padPrefix: 'src/widgets',
      padWords: ['metric', 'quota', 'audit', 'region', 'billing', 'alert', 'team'],
      baseUrl: 'https://console.saas.test/org/acme/overview',
      storageArea: 'local',
      storageKey: 'saas_console_prefs',
      routeBase: '/org/:orgId/:tab',
      validTabs: ['overview', 'members', 'billing', 'audit'],
      apiEndpoint: 'https://api.saas.test/org',
      confirmPrompt: 'Apply role update',
      entityField: 'orgId',
      seedEntity: 'acme',
      cases: [
        {
          suffix: 'p1-guard-allowed-vs-redirect-a',
          pair: 'p1',
          variant: 'role-owner-allowed',
          args: [{role: 'owner', targetPath: '/org/acme/billing?plan=pro', navMode: 'push', updateNote: 'tier "pro"', confirmAction: false, doBack: true}],
          storage: {local: {'saas_console_prefs': JSON.stringify({version: 1, metaJson: JSON.stringify({pinned: ['overview']})})}},
          dialogs: {},
          http: [{status: 200, json: {applied: true, rev: 12}}],
        },
        {
          suffix: 'p1-guard-allowed-vs-redirect-b',
          pair: 'p1',
          variant: 'role-viewer-redirect',
          args: [{role: 'viewer', targetPath: '/org/acme/billing?plan=pro', navMode: 'push', updateNote: 'tier "pro"', confirmAction: false, doBack: false}],
          storage: {local: {'saas_console_prefs': JSON.stringify({version: 1, metaJson: JSON.stringify({pinned: ['overview']})})}},
          dialogs: {},
          http: [],
        },
        {
          suffix: 'p2-patch-200-vs-500-a',
          pair: 'p2',
          variant: 'patch-200-commit',
          args: [{role: 'owner', targetPath: '/org/acme/members?page=2', navMode: 'replace', updateNote: 'invite "sam"', confirmAction: true, doBack: false}],
          storage: {local: {}},
          dialogs: {confirm: [true]},
          http: [{status: 200, json: {applied: true, rev: 13}}],
        },
        {
          suffix: 'p2-patch-200-vs-500-b',
          pair: 'p2',
          variant: 'patch-500-rollback',
          args: [{role: 'owner', targetPath: '/org/acme/members?page=2', navMode: 'replace', updateNote: 'invite "sam"', confirmAction: true, doBack: false}],
          storage: {local: {}},
          dialogs: {confirm: [true]},
          http: [{status: 500, json: {error: 'write_failed'}}],
        },
      ],
    },
    {
      fam: 'wave13b-mf-spa/storefront-cart-ts',
      idPrefix: 'wave13b-mf-storefront',
      ext: 'ts',
      padCount: 9,
      padPrefix: 'src/catalog',
      padWords: ['sku', 'pricing', 'tax', 'shipping', 'coupon', 'bundle', 'badge', 'review', 'stock'],
      baseUrl: 'https://store.nexus.test/shop/cart/view',
      storageArea: 'local',
      storageKey: 'nexus_cart_blob',
      routeBase: '/shop/:section/:action',
      validTabs: ['view', 'checkout', 'receipt', 'saved'],
      apiEndpoint: 'https://api.nexus.test/checkout',
      confirmPrompt: 'Submit order',
      entityField: 'section',
      seedEntity: 'cart',
      cases: [
        {
          suffix: 'p1-confirm-accept-vs-cancel-a',
          pair: 'p1',
          variant: 'confirm-accept-200',
          args: [{role: 'owner', targetPath: '/shop/cart/checkout?express=1', navMode: 'push', updateNote: 'promo "VIP10"', confirmAction: true, doBack: false}],
          storage: {local: {'nexus_cart_blob': JSON.stringify({version: 2, metaJson: JSON.stringify({items: ['A1', 'B2']})})}},
          dialogs: {confirm: [true]},
          http: [{status: 200, json: {applied: true, rev: 88}}],
        },
        {
          suffix: 'p1-confirm-accept-vs-cancel-b',
          pair: 'p1',
          variant: 'confirm-cancel',
          args: [{role: 'owner', targetPath: '/shop/cart/checkout?express=1', navMode: 'push', updateNote: 'promo "VIP10"', confirmAction: true, doBack: false}],
          storage: {local: {'nexus_cart_blob': JSON.stringify({version: 2, metaJson: JSON.stringify({items: ['A1', 'B2']})})}},
          dialogs: {confirm: [false]},
          http: [],
        },
        {
          suffix: 'p2-404-vs-valid-back-a',
          pair: 'p2',
          variant: 'valid-saved-then-back',
          args: [{role: 'owner', targetPath: '/shop/cart/saved?sort=asc', navMode: 'push', updateNote: 'saved list', confirmAction: false, doBack: true}],
          storage: {local: {}},
          dialogs: {},
          http: [{status: 200, json: {applied: true, rev: 89}}],
        },
        {
          suffix: 'p2-404-vs-valid-back-b',
          pair: 'p2',
          variant: '404-unknown-tab-then-back',
          args: [{role: 'owner', targetPath: '/shop/cart/unknown-tab?sort=asc', navMode: 'push', updateNote: 'saved list', confirmAction: false, doBack: true}],
          storage: {local: {}},
          dialogs: {},
          http: [],
        },
      ],
    },
    {
      fam: 'wave13b-mf-spa/helpdesk-tickets-js',
      idPrefix: 'wave13b-mf-helpdesk',
      ext: 'js',
      padCount: 6,
      padPrefix: 'src/macros',
      padWords: ['sla', 'triage', 'queue', 'tagger', 'escalation', 'digest'],
      baseUrl: 'https://desk.support.test/desk/inbox/open',
      storageArea: 'session',
      storageKey: 'desk_draft_env',
      routeBase: '/desk/:queue/:view',
      validTabs: ['open', 'assigned', 'closed', 'billing'],
      apiEndpoint: 'https://api.support.test/tickets',
      confirmPrompt: 'Close ticket batch',
      entityField: 'queue',
      seedEntity: 'inbox',
      cases: [
        {
          suffix: 'p1-push-vs-replace-back-a',
          pair: 'p1',
          variant: 'push-then-back',
          args: [{role: 'owner', targetPath: '/desk/inbox/assigned?prio=high', navMode: 'push', updateNote: 'reply "escalated"', confirmAction: false, doBack: true}],
          storage: {session: {'desk_draft_env': JSON.stringify({version: 1, metaJson: JSON.stringify({drafts: 1})})}},
          dialogs: {},
          http: [{status: 200, json: {applied: true, rev: 5}}],
        },
        {
          suffix: 'p1-push-vs-replace-back-b',
          pair: 'p1',
          variant: 'replace-then-back',
          args: [{role: 'owner', targetPath: '/desk/inbox/assigned?prio=high', navMode: 'replace', updateNote: 'reply "escalated"', confirmAction: false, doBack: true}],
          storage: {session: {'desk_draft_env': JSON.stringify({version: 1, metaJson: JSON.stringify({drafts: 1})})}},
          dialogs: {},
          http: [{status: 200, json: {applied: true, rev: 5}}],
        },
        {
          suffix: 'p2-sync-200-vs-422-a',
          pair: 'p2',
          variant: 'sync-200',
          args: [{role: 'owner', targetPath: '/desk/inbox/closed?agent=li', navMode: 'push', updateNote: 'close "ok"', confirmAction: true, doBack: false}],
          storage: {session: {}},
          dialogs: {confirm: [true]},
          http: [{status: 200, json: {applied: true, rev: 6}}],
        },
        {
          suffix: 'p2-sync-200-vs-422-b',
          pair: 'p2',
          variant: 'sync-422-rollback',
          args: [{role: 'owner', targetPath: '/desk/inbox/closed?agent=li', navMode: 'push', updateNote: 'close "ok"', confirmAction: true, doBack: false}],
          storage: {session: {}},
          dialogs: {confirm: [true]},
          http: [{status: 422, json: {error: 'missing_resolution'}}],
        },
      ],
    },
    {
      fam: 'wave13b-mf-spa/booking-flow-ts',
      idPrefix: 'wave13b-mf-booking',
      ext: 'ts',
      padCount: 11,
      padPrefix: 'src/travel',
      padWords: ['room', 'rate', 'flight', 'meal', 'loyalty', 'seat', 'baggage', 'transfer', 'visa', 'insurance', 'currency'],
      baseUrl: 'https://book.wayfarer.test/trip/par-2026/search',
      storageArea: 'session',
      storageKey: 'wayfarer_itinerary',
      routeBase: '/trip/:tripId/:step',
      validTabs: ['search', 'rooms', 'confirm', 'billing'],
      apiEndpoint: 'https://api.wayfarer.test/bookings',
      confirmPrompt: 'Lock reservation',
      entityField: 'tripId',
      seedEntity: 'par-2026',
      cases: [
        {
          suffix: 'p1-confirm-lock-vs-cancel-a',
          pair: 'p1',
          variant: 'confirm-lock-200',
          args: [{role: 'owner', targetPath: '/trip/par-2026/confirm?guests=2', navMode: 'push', updateNote: 'suite "4B"', confirmAction: true, doBack: false}],
          storage: {session: {'wayfarer_itinerary': JSON.stringify({version: 3, metaJson: JSON.stringify({nights: 4})})}},
          dialogs: {confirm: [true]},
          http: [{status: 200, json: {applied: true, rev: 31}}],
        },
        {
          suffix: 'p1-confirm-lock-vs-cancel-b',
          pair: 'p1',
          variant: 'confirm-lock-cancel',
          args: [{role: 'owner', targetPath: '/trip/par-2026/confirm?guests=2', navMode: 'push', updateNote: 'suite "4B"', confirmAction: true, doBack: false}],
          storage: {session: {'wayfarer_itinerary': JSON.stringify({version: 3, metaJson: JSON.stringify({nights: 4})})}},
          dialogs: {confirm: [false]},
          http: [],
        },
        {
          suffix: 'p2-guard-billing-owner-vs-viewer-a',
          pair: 'p2',
          variant: 'owner-billing-200',
          args: [{role: 'owner', targetPath: '/trip/par-2026/billing?curr=EUR', navMode: 'push', updateNote: 'pay "card"', confirmAction: false, doBack: true}],
          storage: {session: {}},
          dialogs: {},
          http: [{status: 200, json: {applied: true, rev: 32}}],
        },
        {
          suffix: 'p2-guard-billing-owner-vs-viewer-b',
          pair: 'p2',
          variant: 'viewer-billing-redirect',
          args: [{role: 'viewer', targetPath: '/trip/par-2026/billing?curr=EUR', navMode: 'push', updateNote: 'pay "card"', confirmAction: false, doBack: false}],
          storage: {session: {}},
          dialogs: {},
          http: [],
        },
      ],
    },
    {
      fam: 'wave13b-mf-spa/cms-publisher-ts',
      idPrefix: 'wave13b-mf-cms',
      ext: 'ts',
      padCount: 15,
      padPrefix: 'src/plugins',
      padWords: ['markdown', 'seo', 'sitemap', 'media', 'embed', 'toc', 'diff', 'preview', 'author', 'locale', 'webhook', 'cache', 'slug', 'schema', 'rss'],
      baseUrl: 'https://studio.inkpress.test/site/blog/drafts',
      storageArea: 'local',
      storageKey: 'cms_revision_envelope',
      routeBase: '/site/:siteId/:section',
      validTabs: ['drafts', 'published', 'media', 'billing'],
      apiEndpoint: 'https://api.inkpress.test/publish',
      confirmPrompt: 'Publish live revision',
      entityField: 'siteId',
      seedEntity: 'blog',
      cases: [
        {
          suffix: 'p1-publish-200-vs-422-a',
          pair: 'p1',
          variant: 'publish-200',
          args: [{role: 'owner', targetPath: '/site/blog/published?slug=v2', navMode: 'replace', updateNote: 'title "Launch"', confirmAction: true, doBack: false}],
          storage: {local: {'cms_revision_envelope': JSON.stringify({version: 4, metaJson: JSON.stringify({rev: 3})})}},
          dialogs: {confirm: [true]},
          http: [{status: 200, json: {applied: true, rev: 4}}],
        },
        {
          suffix: 'p1-publish-200-vs-422-b',
          pair: 'p1',
          variant: 'publish-422-rollback',
          args: [{role: 'owner', targetPath: '/site/blog/published?slug=v2', navMode: 'replace', updateNote: 'title "Launch"', confirmAction: true, doBack: false}],
          storage: {local: {'cms_revision_envelope': JSON.stringify({version: 4, metaJson: JSON.stringify({rev: 3})})}},
          dialogs: {confirm: [true]},
          http: [{status: 422, json: {error: 'broken_links'}}],
        },
        {
          suffix: 'p2-media-vs-404-a',
          pair: 'p2',
          variant: 'media-valid-back',
          args: [{role: 'owner', targetPath: '/site/blog/media?filter=svg', navMode: 'push', updateNote: 'hero.svg', confirmAction: false, doBack: true}],
          storage: {local: {}},
          dialogs: {},
          http: [{status: 200, json: {applied: true, rev: 5}}],
        },
        {
          suffix: 'p2-media-vs-404-b',
          pair: 'p2',
          variant: 'unknown-404-back',
          args: [{role: 'owner', targetPath: '/site/blog/archived-old?filter=svg', navMode: 'push', updateNote: 'hero.svg', confirmAction: false, doBack: true}],
          storage: {local: {}},
          dialogs: {},
          http: [],
        },
      ],
    },
    {
      fam: 'wave13b-mf-spa/analytics-hub-js',
      idPrefix: 'wave13b-mf-analytics',
      ext: 'js',
      padCount: 7,
      padPrefix: 'src/charts',
      padWords: ['funnel', 'cohort', 'retention', 'latency', 'heatmap', 'sparkline', 'histogram'],
      baseUrl: 'https://hub.metrics.test/dash/core/realtime',
      storageArea: 'local',
      storageKey: 'saved_queries_v2',
      routeBase: '/dash/:board/:panel',
      validTabs: ['realtime', 'funnels', 'exports', 'billing'],
      apiEndpoint: 'https://api.metrics.test/boards',
      confirmPrompt: 'Save dashboard layout',
      entityField: 'board',
      seedEntity: 'core',
      cases: [
        {
          suffix: 'p1-board-200-vs-502-a',
          pair: 'p1',
          variant: 'board-200',
          args: [{role: 'owner', targetPath: '/dash/core/funnels?range=7d', navMode: 'push', updateNote: 'sql "p95"', confirmAction: false, doBack: false}],
          storage: {local: {'saved_queries_v2': JSON.stringify({version: 1, metaJson: JSON.stringify({queries: ['q1']})})}},
          dialogs: {},
          http: [{status: 200, json: {applied: true, rev: 21}}],
        },
        {
          suffix: 'p1-board-200-vs-502-b',
          pair: 'p1',
          variant: 'board-502-rollback',
          args: [{role: 'owner', targetPath: '/dash/core/funnels?range=7d', navMode: 'push', updateNote: 'sql "p95"', confirmAction: false, doBack: false}],
          storage: {local: {'saved_queries_v2': JSON.stringify({version: 1, metaJson: JSON.stringify({queries: ['q1']})})}},
          dialogs: {},
          http: [{status: 502, json: {error: 'warehouse_down'}}],
        },
        {
          suffix: 'p2-exports-push-vs-404-a',
          pair: 'p2',
          variant: 'exports-valid-back',
          args: [{role: 'owner', targetPath: '/dash/core/exports?fmt=csv', navMode: 'push', updateNote: 'csv job', confirmAction: true, doBack: true}],
          storage: {local: {}},
          dialogs: {confirm: [true]},
          http: [{status: 200, json: {applied: true, rev: 22}}],
        },
        {
          suffix: 'p2-exports-push-vs-404-b',
          pair: 'p2',
          variant: 'exports-404-back',
          args: [{role: 'owner', targetPath: '/dash/core/does-not-exist?fmt=csv', navMode: 'push', updateNote: 'csv job', confirmAction: true, doBack: true}],
          storage: {local: {}},
          dialogs: {},
          http: [],
        },
      ],
    },
    {
      fam: 'wave13b-mf-spa/fleet-dispatch-ts',
      idPrefix: 'wave13b-mf-fleet',
      ext: 'ts',
      padCount: 13,
      padPrefix: 'src/telemetry',
      padWords: ['gps', 'fuel', 'route', 'geofence', 'driver', 'maintenance', 'cargo', 'alert', 'weather', 'dock', 'shift', 'beacon', 'manifest'],
      baseUrl: 'https://ops.fleet.test/depot/west/live',
      storageArea: 'session',
      storageKey: 'fleet_dispatch_claims',
      routeBase: '/depot/:depotId/:mode',
      validTabs: ['live', 'assign', 'history', 'billing'],
      apiEndpoint: 'https://api.fleet.test/dispatch',
      confirmPrompt: 'Override vehicle assignment',
      entityField: 'depotId',
      seedEntity: 'west',
      cases: [
        {
          suffix: 'p1-override-confirm-200-vs-409-a',
          pair: 'p1',
          variant: 'dispatch-200',
          args: [{role: 'owner', targetPath: '/depot/west/assign?veh=TR-8', navMode: 'push', updateNote: 'bay "4"', confirmAction: true, doBack: false}],
          storage: {session: {'fleet_dispatch_claims': JSON.stringify({version: 2, metaJson: JSON.stringify({shift: 'night'})})}},
          dialogs: {confirm: [true]},
          http: [{status: 200, json: {applied: true, rev: 70}}],
        },
        {
          suffix: 'p1-override-confirm-200-vs-409-b',
          pair: 'p1',
          variant: 'dispatch-409-rollback',
          args: [{role: 'owner', targetPath: '/depot/west/assign?veh=TR-8', navMode: 'push', updateNote: 'bay "4"', confirmAction: true, doBack: false}],
          storage: {session: {'fleet_dispatch_claims': JSON.stringify({version: 2, metaJson: JSON.stringify({shift: 'night'})})}},
          dialogs: {confirm: [true]},
          http: [{status: 409, json: {error: 'vehicle_already_dispatched'}}],
        },
        {
          suffix: 'p2-guard-billing-a',
          pair: 'p2',
          variant: 'owner-allowed',
          args: [{role: 'owner', targetPath: '/depot/west/billing?month=nov', navMode: 'replace', updateNote: 'fuel bill', confirmAction: false, doBack: false}],
          storage: {session: {}},
          dialogs: {},
          http: [{status: 200, json: {applied: true, rev: 71}}],
        },
        {
          suffix: 'p2-guard-billing-b',
          pair: 'p2',
          variant: 'viewer-blocked',
          args: [{role: 'viewer', targetPath: '/depot/west/billing?month=nov', navMode: 'replace', updateNote: 'fuel bill', confirmAction: false, doBack: false}],
          storage: {session: {}},
          dialogs: {},
          http: [],
        },
      ],
    },
    {
      fam: 'wave13b-mf-spa/learning-lms-ts',
      idPrefix: 'wave13b-mf-lms',
      ext: 'ts',
      padCount: 19,
      padPrefix: 'src/curriculum',
      padWords: ['module', 'quiz', 'rubric', 'badge', 'transcript', 'cohort', 'mentor', 'video', 'notes', 'lab', 'sandbox', 'gradebook', 'certificate', 'streak', 'glossary', 'bookmark', 'forum', 'poll', 'syllabus'],
      baseUrl: 'https://learn.eduhub.test/course/ts-101/overview',
      storageArea: 'local',
      storageKey: 'lms_progress_blob',
      routeBase: '/course/:slug/:unit',
      validTabs: ['overview', 'lesson', 'quiz', 'billing'],
      apiEndpoint: 'https://api.eduhub.test/progress',
      confirmPrompt: 'Submit quiz attempt',
      entityField: 'slug',
      seedEntity: 'ts-101',
      cases: [
        {
          suffix: 'p1-quiz-submit-200-vs-500-a',
          pair: 'p1',
          variant: 'quiz-200',
          args: [{role: 'owner', targetPath: '/course/ts-101/quiz?unit=3', navMode: 'push', updateNote: 'ans "B,D"', confirmAction: true, doBack: false}],
          storage: {local: {'lms_progress_blob': JSON.stringify({version: 1, metaJson: JSON.stringify({done: [1, 2]})})}},
          dialogs: {confirm: [true]},
          http: [{status: 200, json: {applied: true, rev: 9}}],
        },
        {
          suffix: 'p1-quiz-submit-200-vs-500-b',
          pair: 'p1',
          variant: 'quiz-500-rollback',
          args: [{role: 'owner', targetPath: '/course/ts-101/quiz?unit=3', navMode: 'push', updateNote: 'ans "B,D"', confirmAction: true, doBack: false}],
          storage: {local: {'lms_progress_blob': JSON.stringify({version: 1, metaJson: JSON.stringify({done: [1, 2]})})}},
          dialogs: {confirm: [true]},
          http: [{status: 500, json: {error: 'grader_unavailable'}}],
        },
        {
          suffix: 'p2-lesson-vs-404-popstate-a',
          pair: 'p2',
          variant: 'lesson-valid-back',
          args: [{role: 'owner', targetPath: '/course/ts-101/lesson?num=4', navMode: 'push', updateNote: 'read ch4', confirmAction: false, doBack: true}],
          storage: {local: {}},
          dialogs: {},
          http: [{status: 200, json: {applied: true, rev: 10}}],
        },
        {
          suffix: 'p2-lesson-vs-404-popstate-b',
          pair: 'p2',
          variant: 'lesson-404-back',
          args: [{role: 'owner', targetPath: '/course/ts-101/missing-unit?num=4', navMode: 'push', updateNote: 'read ch4', confirmAction: false, doBack: true}],
          storage: {local: {}},
          dialogs: {},
          http: [],
        },
      ],
    },
  ];

  for (const d of domainDefs) {
    const ext = d.ext;
    const isTs = ext === 'ts';
    const rootSegment = d.routeBase.split('/')[1];
    const html = `<!doctype html><html><body>
      <nav id="spa-nav">
        ${d.validTabs.map(t => `<a data-tab="${t}" class="tab-link">${t}</a>`).join('\n        ')}
      </nav>
      <div id="crumb"></div>
      <main id="app-view"></main>
      <div id="banner"></div>
    </body></html>`;

    const files = {
      [`src/entry.${ext}`]: [
        `import { matchSpaRoute, navigateHistory } from './router/history.${ext}';`,
        `import { checkAccessGuard } from './guards/access.${ext}';`,
        `import { loadEnvelope, saveEnvelope } from './store/envelope.${ext}';`,
        `import { commitRemoteChange } from './api/client.${ext}';`,
        `import { renderShell } from './views/shell.${ext}';`,
        ``,
        `export async function run(cmd${isTs ? ': any' : ''}) {`,
        `  const trace${isTs ? ': any[]' : ''} = [];`,
        `  window.addEventListener('popstate', (ev${isTs ? ': any' : ''}) => {`,
        `    const r = matchSpaRoute(window.location.pathname, window.location.search);`,
        `    renderShell(r, 'popstate');`,
        `    trace.push({ ev: 'popstate', path: window.location.pathname, status: r.status, state: ev.state });`,
        `  });`,
        ``,
        `  const initial = matchSpaRoute(window.location.pathname, window.location.search);`,
        `  renderShell(initial, 'init');`,
        `  trace.push({ ev: 'init', path: window.location.pathname, status: initial.status });`,
        ``,
        `  const guard = checkAccessGuard(cmd.role, cmd.targetPath);`,
        `  if (!guard.allowed) {`,
        `    navigateHistory('replace', guard.redirectUrl, { guard: guard.reason });`,
        `    document.getElementById('banner')!.textContent = 'blocked:' + guard.reason;`,
        `    return {`,
        `      ok: false,`,
        `      blocked: true,`,
        `      finalUrl: window.location.pathname + window.location.search,`,
        `      banner: document.getElementById('banner')!.textContent,`,
        `      historyLength: window.history.length,`,
        `      trace,`,
        `    };`,
        `  }`,
        ``,
        `  navigateHistory(cmd.navMode, cmd.targetPath, { target: cmd.targetPath });`,
        `  const matched = matchSpaRoute(window.location.pathname, window.location.search);`,
        `  renderShell(matched, cmd.navMode);`,
        `  trace.push({ ev: cmd.navMode, path: window.location.pathname, status: matched.status, len: window.history.length });`,
        ``,
        `  if (!matched.ok) {`,
        `    if (cmd.doBack) window.history.back();`,
        `    return {`,
        `      ok: false,`,
        `      notFound: true,`,
        `      finalUrl: window.location.pathname + window.location.search,`,
        `      viewText: document.getElementById('app-view')!.textContent,`,
        `      historyLength: window.history.length,`,
        `      trace,`,
        `    };`,
        `  }`,
        ``,
        `  if (cmd.confirmAction) {`,
        `    const yes = window.confirm('${d.confirmPrompt}: ' + matched.tab + '?');`,
        `    if (!yes) {`,
        `      document.getElementById('banner')!.textContent = 'confirm-cancelled';`,
        `      return {`,
        `        ok: false,`,
        `        cancelled: true,`,
        `        finalUrl: window.location.pathname + window.location.search,`,
        `        banner: 'confirm-cancelled',`,
        `        trace,`,
        `      };`,
        `    }`,
        `  }`,
        ``,
        `  const prevEnv = loadEnvelope();`,
        `  const nextMeta = { ...prevEnv.meta, lastTab: matched.tab, note: cmd.updateNote };`,
        `  saveEnvelope(prevEnv.version + 1, nextMeta);`,
        `  document.getElementById('banner')!.textContent = 'saving:' + matched.tab;`,
        ``,
        `  const apiRes = await commitRemoteChange(matched.entity, matched.tab, nextMeta);`,
        `  if (!apiRes.ok) {`,
        `    saveEnvelope(prevEnv.version, prevEnv.meta);`,
        `    document.getElementById('banner')!.textContent = 'rollback:' + apiRes.status;`,
        `    return {`,
        `      ok: false,`,
        `      rolledBack: true,`,
        `      httpStatus: apiRes.status,`,
        `      finalUrl: window.location.pathname + window.location.search,`,
        `      banner: document.getElementById('banner')!.textContent,`,
        `      stored: (window.${d.storageArea}Storage).getItem('${d.storageKey}'),`,
        `      trace,`,
        `    };`,
        `  }`,
        ``,
        `  document.getElementById('banner')!.textContent = 'committed:rev-' + apiRes.rev;`,
        `  if (cmd.doBack) window.history.back();`,
        `  return {`,
        `    ok: true,`,
        `    rev: apiRes.rev,`,
        `    finalUrl: window.location.pathname + window.location.search,`,
        `    viewText: document.getElementById('app-view')!.textContent,`,
        `    banner: document.getElementById('banner')!.textContent,`,
        `    historyLength: window.history.length,`,
        `    stored: (window.${d.storageArea}Storage).getItem('${d.storageKey}'),`,
        `    trace,`,
        `  };`,
        `}`,
      ].join('\n').replaceAll('!.', isTs ? '!.' : '.'),

      [`src/router/history.${ext}`]: [
        `import { VALID_TABS, ROUTE_PREFIX } from './routes.${ext}';`,
        ``,
        `export function matchSpaRoute(pathname${isTs ? ': string' : ''}, search${isTs ? ': string' : ''}) {`,
        `  const parts = pathname.replace(/^\\/+|\\/+$/g, '').split('/');`,
        `  const q = new URLSearchParams(search || '');`,
        `  if (parts.length !== 3 || parts[0] !== ROUTE_PREFIX) {`,
        `    return { ok: false, status: 404, entity: null, tab: null, querySize: Array.from(q.keys()).length };`,
        `  }`,
        `  const [, entity, tab] = parts;`,
        `  if (!VALID_TABS.includes(tab)) {`,
        `    return { ok: false, status: 404, entity, tab, querySize: Array.from(q.keys()).length };`,
        `  }`,
        `  return { ok: true, status: 200, entity, tab, querySize: Array.from(q.keys()).length };`,
        `}`,
        ``,
        `export function navigateHistory(mode${isTs ? ': string' : ''}, url${isTs ? ': string' : ''}, state${isTs ? ': any' : ''}) {`,
        `  if (mode === 'replace') window.history.replaceState(state, '', url);`,
        `  else window.history.pushState(state, '', url);`,
        `}`,
      ].join('\n'),

      [`src/router/routes.${ext}`]: [
        `export const ROUTE_PREFIX = '${rootSegment}';`,
        `export const VALID_TABS = ${JSON.stringify(d.validTabs)};`,
      ].join('\n'),

      [`src/guards/access.${ext}`]: [
        `export function checkAccessGuard(role${isTs ? ': string' : ''}, targetPath${isTs ? ': string' : ''}) {`,
        `  const u = new URL(targetPath, window.location.href);`,
        `  if (u.pathname.endsWith('/billing') && role !== 'owner') {`,
        `    return {`,
        `      allowed: false,`,
        `      reason: 'owner_required',`,
        `      redirectUrl: '/unauthorized?next=' + encodeURIComponent(u.pathname + u.search),`,
        `    };`,
        `  }`,
        `  return { allowed: true, reason: null, redirectUrl: null };`,
        `}`,
      ].join('\n'),

      [`src/store/envelope.${ext}`]: [
        `const STORAGE_KEY = '${d.storageKey}';`,
        ``,
        `export function loadEnvelope() {`,
        `  const area = window.${d.storageArea}Storage;`,
        `  const raw = area.getItem(STORAGE_KEY);`,
        `  if (!raw) return { version: 0, meta: {} };`,
        `  const parsed = JSON.parse(raw);`,
        `  return { version: Number(parsed.version || 0), meta: JSON.parse(parsed.metaJson || '{}') };`,
        `}`,
        ``,
        `export function saveEnvelope(version${isTs ? ': number' : ''}, meta${isTs ? ': Record<string, any>' : ''}) {`,
        `  const area = window.${d.storageArea}Storage;`,
        `  area.setItem(STORAGE_KEY, JSON.stringify({ version, metaJson: JSON.stringify(meta) }));`,
        `}`,
      ].join('\n'),

      [`src/api/client.${ext}`]: [
        `const ENDPOINT = '${d.apiEndpoint}';`,
        ``,
        `export async function commitRemoteChange(entity${isTs ? ': string' : ''}, tab${isTs ? ': string' : ''}, meta${isTs ? ': any' : ''}) {`,
        `  const res = await fetch(ENDPOINT + '/' + entity + '/' + tab, {`,
        `    method: 'PATCH',`,
        `    headers: { 'content-type': 'application/json' },`,
        `    body: JSON.stringify({ entity, tab, metaJson: JSON.stringify(meta) }),`,
        `  });`,
        `  const body = await res.json();`,
        `  if (!res.ok) return { ok: false, status: res.status, error: body.error || 'http_error' };`,
        `  return { ok: true, status: res.status, rev: body.rev };`,
        `}`,
      ].join('\n'),

      [`src/views/shell.${ext}`]: [
        `export function renderShell(route${isTs ? ': any' : ''}, phase${isTs ? ': string' : ''}) {`,
        `  const crumb = document.getElementById('crumb')${isTs ? '!' : ''};`,
        `  const view = document.getElementById('app-view')${isTs ? '!' : ''};`,
        `  crumb.textContent = phase + ':' + window.location.pathname;`,
        `  for (const a of document.querySelectorAll('#spa-nav a.tab-link')) {`,
        `    if (route.ok && a.getAttribute('data-tab') === route.tab) {`,
        `      a.classList.add('active');`,
        `      a.setAttribute('aria-current', 'page');`,
        `    } else {`,
        `      a.classList.remove('active');`,
        `      a.removeAttribute('aria-current');`,
        `    }`,
        `  }`,
        `  view.textContent = route.ok`,
        `    ? ('OK:' + route.entity + '/' + route.tab + '?q=' + route.querySize)`,
        `    : ('404:' + window.location.pathname);`,
        `}`,
      ].join('\n'),

      ...makePaddingModules(d.padPrefix, ext, d.padCount, d.padWords),
    };

    for (const c of d.cases) {
      specs.push({
        id: `${d.idPrefix}-${c.suffix}`,
        family: d.fam,
        pairId: `${d.fam}:${c.pair}`,
        variant: c.variant,
        files,
        entryFile: `src/entry.${ext}`,
        initialLoadedFiles: [`src/entry.${ext}`],
        entry: 'run',
        args: c.args,
        initialHtml: html,
        initialUrl: d.baseUrl,
        storage: c.storage,
        dialogs: c.dialogs,
        http: c.http,
        features: [
          'browser-dom',
          'multifile-code-load',
          'parallel-code-load',
          isTs ? 'typescript' : 'javascript',
          'spa-history-router',
          'nested-json-storage',
          'causal-pair',
        ],
      });
    }
  }

  return specs;
}

async function buildAll() {
  const {values} = parseArgs({
    options: {
      output: {type: 'string', default: DEFAULT_OUT},
    },
  });
  const outPath = resolve(values.output);
  mkdirSync(dirname(outPath), {recursive: true});

  const singleSpecs = buildSingleFileSpaSpecs();
  const multiSpecs = buildMultiFileSpaFamilies();
  const allSpecs = [...singleSpecs, ...multiSpecs];

  const rows = [];
  let parallelBatchedTurns = 0;

  for (let idx = 0; idx < allSpecs.length; idx++) {
    const spec = allSpecs[idx];
    const isMulti = Boolean(spec.files);
    const recorded = isMulti
      ? await recordMultiFileBrowserFixture({
          files: spec.files,
          entryFile: spec.entryFile,
          entry: spec.entry,
          initialLoadedFiles: spec.initialLoadedFiles,
          args: spec.args,
          initialHtml: spec.initialHtml,
          initialUrl: spec.initialUrl,
          storage: spec.storage ?? {},
          dialogs: spec.dialogs ?? {},
          http: spec.http ?? null,
        })
      : await recordSingleFileBrowserFixture({
          source: spec.source,
          entry: spec.entry,
          args: spec.args,
          initialHtml: spec.initialHtml,
          initialUrl: spec.initialUrl,
          storage: spec.storage ?? {},
          dialogs: spec.dialogs ?? {},
          http: spec.http ?? null,
        });

    const taskInput = {
      id: spec.id,
      family: spec.family,
      ...(isMulti
        ? {
            files: spec.files,
            entryFile: spec.entryFile,
            initialLoadedFiles: spec.initialLoadedFiles,
          }
        : {source: spec.source}),
      entry: spec.entry,
      args: spec.args,
      environment: 'browser',
      initialHtml: spec.initialHtml,
      initialUrl: spec.initialUrl,
      fixture: {calls: recorded.calls},
      features: spec.features,
      tier: isMulti ? 4 : 3,
      metadata: {
        wave: 'wave13b',
        track: 'frontend-browser-spa',
        pairId: spec.pairId,
        variant: spec.variant,
        fileCount: isMulti ? Object.keys(spec.files).length : 1,
      },
    };

    const exported = await exportTinkerExample(taskInput, {
      traceFormat: 'compact',
      reasoningChannel: 'thinking',
      batchParallelReads: isMulti,
      maxBatchSize: 6,
    });

    if (!exported.metadata?.traceAudit?.replayVerified) {
      throw new Error(`Replay verification failed on ${spec.id}`);
    }
    for (const msg of exported.messages) {
      if (msg.role === 'assistant' && Array.isArray(msg.tool_calls) && msg.tool_calls.length > 1) {
        parallelBatchedTurns++;
      }
    }

    const row = {
      schema: exported.schema,
      id: exported.id,
      family: exported.family,
      sourceHash: exported.sourceHash,
      taskHash: sha256(JSON.stringify(exported.task)),
      split: 'train',
      split_component: sha256(exported.family),
      task: exported.task,
      messages: exported.messages,
      metadata: exported.metadata,
    };
    rows.push(row);
    if ((idx + 1) % 8 === 0 || idx + 1 === allSpecs.length) {
      console.error(`[wave13b-spa] verified ${idx + 1}/${allSpecs.length} (last=${spec.id}, msgs=${row.messages.length})`);
    }
  }

  writeFileSync(outPath, rows.map(r => JSON.stringify(r)).join('\n') + '\n', 'utf8');
  const families = new Set(rows.map(r => r.family));
  const pairs = new Set(rows.map(r => r.metadata.pairId));
  console.log(JSON.stringify({
    output: outPath,
    totalTasks: rows.length,
    singleFileTasks: singleSpecs.length,
    multiFileTasks: multiSpecs.length,
    families: families.size,
    causalPairs: pairs.size,
    parallelBatchedTurns,
  }, null, 2));
}

buildAll().catch(err => {
  console.error(err);
  process.exit(1);
});
