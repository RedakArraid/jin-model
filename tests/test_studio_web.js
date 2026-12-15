'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { test } = require('node:test');
const vm = require('node:vm');

const html = fs.readFileSync(path.join(__dirname, '../web/studio.html'), 'utf8');
const js = fs.readFileSync(path.join(__dirname, '../web/studio.js'), 'utf8').replace(/\r\n/g, '\n');

test('named token expiration preserves local time and allows no expiration', () => {
  const from = js.match(/function serviceTokenExpiryFromInput\(value\) \{[\s\S]*?\n\}/)?.[0];
  const to = js.match(/function serviceTokenExpiryToInput\(value\) \{[\s\S]*?\n\}/)?.[0];
  assert.ok(from && to);
  const context = {};
  vm.runInNewContext(`${from}\n${to}\nthis.from = serviceTokenExpiryFromInput; this.to = serviceTokenExpiryToInput;`, context);
  assert.equal(context.from(''), null);
  assert.equal(context.to(null), '');
  const local = '2030-07-14T15:22:30';
  assert.equal(context.to(context.from(local)), local);
  assert.throws(() => context.from('not-a-date'), /invalide/);
});

test('named token actions update and revoke one identified token', async () => {
  const update = js.match(/async function updateNamedServiceToken\(tokenId, expiration\) \{[\s\S]*?\n\}/)?.[0];
  const revoke = js.match(/async function revokeNamedServiceToken\(tokenId, name\) \{[\s\S]*?\n\}/)?.[0];
  assert.ok(update && revoke);
  const calls = [];
  let confirmed = false;
  const context = {
    api: async (url, options) => { calls.push({ url, options }); return {}; },
    serviceTokenExpiryFromInput: value => value ? '2030-01-01T00:00:00Z' : null,
    showMessage() {}, $: () => ({}), loadNamedServiceTokens: async () => {},
    loadAuditEvents: async () => {}, window: { confirm: () => confirmed },
  };
  vm.runInNewContext(`${update}\n${revoke}\nthis.update = updateNamedServiceToken; this.revoke = revokeNamedServiceToken;`, context);
  await context.update('id/1', '');
  assert.equal(calls[0].url, '/admin/service-tokens/id%2F1');
  assert.equal(calls[0].options.method, 'PATCH');
  assert.deepEqual(JSON.parse(calls[0].options.body), { expiresAt: null });
  await context.revoke('id/1', 'Client');
  assert.equal(calls.length, 1);
  confirmed = true;
  await context.revoke('id/1', 'Client');
  assert.equal(calls[1].url, '/admin/service-tokens/id%2F1/revoke');
  assert.deepEqual(JSON.parse(calls[1].options.body), { confirm: true });
});

test('a created token remains available if refreshing the list fails', async () => {
  const create = js.match(/async function createNamedServiceToken\(event\) \{[\s\S]*?\n\}/)?.[0];
  assert.ok(create);
  const elements = {
    createServiceTokenButton: { disabled: false },
    newServiceTokenName: { value: 'Client' }, newServiceTokenExpiry: { value: '' },
    serviceTokenValue: { value: '', type: '' }, toggleServiceTokenButton: {},
    createServiceTokenForm: { reset() {} }, serviceTokenMessage: {}, newServiceTokenPermissions: {},
  };
  let message = '';
  let submitted = null;
  const context = {
    $: id => elements[id], api: async (_path, options) => { submitted = JSON.parse(options.body); return { token: 'test-secret' }; },
    serviceTokenExpiryFromInput: () => null, selectedServiceTokenPermissions: () => ['extraction.run'], renderConnectionConfigs() {},
    loadNamedServiceTokens: async () => { throw new Error('network'); },
    loadAuditEvents: async () => {}, showMessage: (_element, text) => { message = text; },
  };
  vm.runInNewContext(`${create}\nthis.create = createNamedServiceToken;`, context);
  await context.create({ preventDefault() {} });
  assert.equal(elements.serviceTokenValue.value, 'test-secret');
  assert.deepEqual(submitted.permissions, ['extraction.run']);
  assert.equal(elements.createServiceTokenButton.disabled, false);
  assert.match(message, /Jeton créé.*Copiez le secret/);
});

test('logging out clears the displayed token and refreshes the generated configurations', () => {
  const clear = js.match(/function clearServiceTokenView\(\) \{[\s\S]*?\n\}/)?.[0];
  const logout = js.match(/async function logout\(\) \{[\s\S]*?\n\}/)?.[0];
  assert.ok(clear && logout);
  assert.match(logout, /clearServiceTokenView\(\)/);
  const elements = {
    serviceTokenValue: { value: 'test-secret', type: 'text' },
    toggleServiceTokenButton: { textContent: 'Masquer' },
  };
  let refreshed = false;
  const context = { $: id => elements[id], renderConnectionConfigs: () => { refreshed = true; } };
  vm.runInNewContext(`${clear}\nthis.clear = clearServiceTokenView;`, context);
  context.clear();
  assert.equal(elements.serviceTokenValue.value, '');
  assert.equal(elements.serviceTokenValue.type, 'password');
  assert.equal(elements.toggleServiceTokenButton.textContent, 'Afficher');
  assert.equal(refreshed, true);
});

test('named token management degrades gracefully with an older API', async () => {
  const load = js.match(/async function loadNamedServiceTokens\(\) \{[\s\S]*?\n\}/)?.[0];
  assert.ok(load);
  const button = { disabled: false };
  let message = '';
  const context = {
    api: async () => { const error = new Error('not found'); error.status = 404; throw error; },
    $: id => id === 'createServiceTokenButton' ? button : {},
    showMessage: (_element, text) => { message = text; },
  };
  vm.runInNewContext(`${load}\nthis.load = loadNamedServiceTokens;`, context);
  await context.load();
  assert.equal(button.disabled, true);
  assert.match(message, /mise à jour de l’API/);
});

test('named token permissions are disabled when an older API cannot enforce them', async () => {
  const load = js.match(/async function loadNamedServiceTokens\(\) \{[\s\S]*?\n\}/)?.[0];
  assert.ok(load);
  const button = { disabled: false };
  let message = '';
  const elements = {
    createServiceTokenButton: button, serviceTokenMessage: {},
    namedServiceTokens: { replaceChildren() {} },
    namedServiceTokensEmpty: { classList: { toggle() {} } },
  };
  const context = {
    api: async path => path === '/auth/config' ? { roles: [] } : { items: [] },
    $: id => elements[id], showMessage: (_element, text) => { message = text; },
  };
  vm.runInNewContext(`${load}\nthis.load = loadNamedServiceTokens;`, context);
  await context.load();
  assert.equal(button.disabled, true);
  assert.match(message, /limitation des droits nécessite la mise à jour/);
});

test('named token permission edits target only the selected token', async () => {
  const update = js.match(/async function updateNamedServiceTokenPermissions\(tokenId, container\) \{[\s\S]*?\n\}/)?.[0];
  assert.ok(update);
  const requests = [];
  const context = {
    selectedServiceTokenPermissions: () => ['extraction.run', 'studio.read'],
    api: async (url, options) => { requests.push({ url, options }); },
    showMessage() {}, $: () => ({}), loadNamedServiceTokens: async () => {}, loadAuditEvents: async () => {},
  };
  vm.runInNewContext(`${update}\nthis.update = updateNamedServiceTokenPermissions;`, context);
  await context.update('token/1', {});
  assert.equal(requests[0].url, '/admin/service-tokens/token%2F1');
  assert.equal(requests[0].options.method, 'PATCH');
  assert.deepEqual(JSON.parse(requests[0].options.body), { permissions: ['extraction.run', 'studio.read'] });
});

test('JIN Studio imports the normalized extraction and reads full extractions correctly', async () => {
  const rootSource = js.match(/function studioExtractionRoot\(extraction\) \{[\s\S]*?\n\}/)?.[0];
  const extractSource = js.match(/async function extractWithJinModel\(file, filename = 'document\.pdf'\) \{[\s\S]*?\n\}/)?.[0];
  assert.ok(rootSource);
  assert.ok(extractSource);
  const requests = [];
  const context = {
    FormData: class { append() {} },
    state: { csrfToken: 'test-csrf' },
    fetch: async (url, options) => {
      requests.push({ url, options });
      return { ok: true, json: async () => ({ normalized_output: { order: {} }, raw_text: 'OCR' }) };
    },
  };
  vm.runInNewContext(`${rootSource}\n${extractSource}\nthis.root = studioExtractionRoot; this.extract = extractWithJinModel;`, context);
  const result = await context.extract('pdf', 'commande.pdf');
  assert.equal(requests[0].url, '/api/extract?view=clean');
  assert.equal(requests[0].options.method, 'POST');
  assert.equal(requests[0].options.headers['X-CSRF-Token'], 'test-csrf');
  assert.equal(result.raw_text, 'OCR');
  assert.equal(context.root(result), result.normalized_output);
  const legacy = { order: {} };
  assert.equal(context.root(legacy), legacy);
  assert.match(js, /visit\(studioExtractionRoot\(extraction\), ''\)/);
});

test('JIN Studio contains every static DOM id used by its frontend', () => {
  const ids = new Set([...html.matchAll(/id="([^"]+)"/g)].map(match => match[1]));
  const used = [...js.matchAll(/\$\(['"]([^'"]+)['"]\)/g)].map(match => match[1]);
  const missing = [...new Set(used.filter(id => !ids.has(id)))];
  assert.deepEqual(missing, []);
});

test('JIN Studio keeps document opening busy until completion, including errors', async () => {
  assert.match(html, /id="documentOpenStatus"[^>]*aria-live="polite"/);
  assert.match(html, /id="documentOpenOverlay"/);
  const openDocumentSource = js.match(/async function openDocument\(documentId\) \{[\s\S]*?\n\}/)?.[0];
  assert.ok(openDocumentSource);

  for (const shouldFail of [false, true]) {
    const events = [];
    let settle;
    const state = { openingDocumentId: null };
    const context = {
      state,
      startDocumentOpening(documentId) {
        state.openingDocumentId = documentId;
        events.push('start');
      },
      openDocumentContents() {
        events.push('request');
        return new Promise((resolve, reject) => { settle = shouldFail ? reject : resolve; });
      },
      finishDocumentOpening() {
        state.openingDocumentId = null;
        events.push('finish');
      },
    };
    vm.runInNewContext(`${openDocumentSource}\nglobalThis.openDocument = openDocument;`, context);
    const opening = context.openDocument('document-1');
    assert.deepEqual(events, ['start', 'request']);
    assert.equal(state.openingDocumentId, 'document-1');
    settle(shouldFail ? new Error('PDF indisponible') : undefined);
    if (shouldFail) await assert.rejects(opening, /PDF indisponible/);
    else await opening;
    assert.deepEqual(events, ['start', 'request', 'finish']);
    assert.equal(state.openingDocumentId, null);
  }
});

test('PDF rendering queued behind an earlier page remains awaitable', async () => {
  const renderSource = js.match(/async function renderPdfPage\(\) \{[\s\S]*?\n\}/)?.[0];
  assert.ok(renderSource);
  let finishFirstRender;
  let renderCount = 0;
  const page = {
    getViewport() { return { width: 100, height: 100 }; },
    render() {
      renderCount += 1;
      return {
        promise: renderCount === 1
          ? new Promise(resolve => { finishFirstRender = resolve; })
          : Promise.resolve(),
      };
    },
    getTextContent() { return Promise.resolve({ items: [] }); },
  };
  const state = {
    pdf: { getPage: async () => page },
    page: 1,
    zoom: 1,
    rendering: false,
    pendingRender: false,
    pendingRenderWaiters: [],
  };
  const context = {
    state,
    pdfCanvas: { getContext() { return {}; } },
    annotationCanvas: {},
    canvasStage: { style: {} },
    $(id) { return id === 'pdfCanvasWrap' ? { clientWidth: 500 } : {}; },
    drawAnnotations() {},
    window: { setTimeout },
  };
  vm.runInNewContext(`${renderSource}\nglobalThis.renderPdfPage = renderPdfPage;`, context);
  const first = context.renderPdfPage();
  const queued = context.renderPdfPage();
  let queuedComplete = false;
  queued.then(() => { queuedComplete = true; });
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(renderCount, 1);
  assert.equal(queuedComplete, false);
  finishFirstRender();
  await Promise.all([first, queued]);
  assert.equal(renderCount, 2);
  assert.equal(queuedComplete, true);
});

test('validation names both conflicting fields and the source page', () => {
  const helperSource = js.match(/function validationTrainingBlocker\(issue\) \{[\s\S]*?\n\}/)?.[0];
  assert.ok(helperSource);
  const context = {
    state: {
      fields: [
        { name: 'Acheteur — numéro de voie', evidence: { page: 2 } },
        { name: 'Livraison — numéro de voie', evidence: { page: 2 } },
      ],
    },
    fieldDisplayName(field) { return field.name; },
  };
  vm.runInNewContext(`${helperSource}\nglobalThis.validationTrainingBlocker = validationTrainingBlocker;`, context);
  const blocker = context.validationTrainingBlocker({
    code: 'CONFLICTING_REGION_LABELS', fieldIndex: 0, otherFieldIndex: 1,
  });
  assert.match(blocker.message, /Page 2/);
  assert.match(blocker.message, /Acheteur — numéro de voie/);
  assert.match(blocker.message, /Livraison — numéro de voie/);
  assert.match(blocker.message, /exactement le même cadre/);
  assert.match(blocker.guidance, /Recadrez/);
  assert.equal(blocker.otherFieldIndex, 1);
  assert.match(js, /\[blocker\.fieldIndex, blocker\.otherFieldIndex\]\.forEach/);
});

test('JIN Studio uses same-origin sessions and CSRF without browser bearer tokens', () => {
  assert.match(js, /credentials: 'same-origin'/);
  assert.match(js, /headers\['X-CSRF-Token'\]/);
  assert.doesNotMatch(js, /jinStudioToken/);
  assert.doesNotMatch(js, /Authorization: `Bearer/);
  assert.doesNotMatch(js, /[?&](?:token|access_token)=/);
});

test('JIN Studio exposes role-based user administration', () => {
  assert.match(html, /id="usersSection"/);
  assert.match(html, /id="createUserForm"/);
  assert.match(js, /users\.manage/);
  assert.match(js, /audit-events/);
});

test('JIN Studio exposes spatial annotation and explicit human validation', () => {
  assert.match(html, /id="annotationCanvas"/);
  assert.match(html, /Valider pour l’apprentissage/);
  assert.match(js, /HUMAN_VALIDATED/);
  assert.match(js, /bbox:/);
});

test('JIN Studio can resolve displayed field values and still attempts PDF rendering', () => {
  assert.match(js, /function effectiveValue\(field\)/);
  assert.match(js, /field\.status === 'CORRECTED' \? field\.corrected_value : field\.extracted_value/);
  assert.match(js, /fieldRenderError/);
  assert.match(js, /await loadPdf\(documentId\)/);
});

test('JIN Studio asks the server for geometric frames on model reread', () => {
  assert.match(js, /\/preannotation`/);
  assert.match(js, /firstFramedFieldIndex/);
  assert.match(js, /proposal\.framedFieldCount/);
  assert.match(html, /studio\.js\?v=\d+(?:\.\d+)*/);
});

test('JIN Studio launches and follows isolated training runs', () => {
  assert.match(html, /worker isolé/);
  assert.match(js, /Lancer l’entraînement/);
  assert.match(js, /currentStep/);
  assert.match(js, /setInterval/);
});
