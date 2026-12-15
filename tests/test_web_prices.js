'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { test } = require('node:test');
const vm = require('node:vm');
const source = fs.readFileSync(path.join(__dirname, '../web/app.js'), 'utf8').replace(/\r\n/g, '\n');
const start = source.indexOf('const fmt =');
const end = source.indexOf('\n};', source.indexOf('const unitPriceLabel =', start)) + 3;
assert.ok(start >= 0 && end > start);
const context = vm.createContext({});
vm.runInContext(source.slice(start, end) + '\nthis.price = unitPriceLabel; this.money = money;', context);
const normalizedStart = source.indexOf('function normalizedLine');
const normalizedEnd = source.indexOf('\n}\n', normalizedStart) + 3;
assert.ok(normalizedStart >= 0 && normalizedEnd > normalizedStart);
vm.runInContext(source.slice(normalizedStart, normalizedEnd) + '\nthis.normalizedLine = normalizedLine;', context);
const summaryStart = source.indexOf('const extractedValue =');
const summaryEnd = source.indexOf('\nconst quotationOf', summaryStart);
assert.ok(summaryStart >= 0 && summaryEnd > summaryStart);
vm.runInContext(source.slice(summaryStart, summaryEnd)
  + '\nthis.summaryDisplayValue = summaryDisplayValue; this.summaryParties = summaryParties;', context);

test('unit prices keep printed decimals while document totals use cents', () => {
  assert.equal(context.price({ unit_price: 7.945 }, 'EUR'), '7,945 EUR');
  assert.equal(context.price({ unit_price: 30, net_unit_price: 15.075 }, 'EUR'), '15,075 EUR');
  assert.equal(context.money(15.075, 'EUR'), '15,08 EUR');
});

test('price bases, zero prices and missing values are not silently changed', () => {
  assert.equal(context.price({ unit_price: 200, price_unit: 100, uom: 'PCE' }, 'EUR'), '200,00 EUR / 100 PCE');
  assert.equal(context.price({ unit_price: 30, net_unit_price: 0 }, 'EUR'), '0,00 EUR');
  assert.equal(context.price({}, 'EUR'), null);
});

test('delivery weeks are displayed for raw and clean line contracts', () => {
  assert.equal(context.normalizedLine({ delivery_week: '44/26' }).requested_delivery_date, '44/26');
  assert.equal(context.normalizedLine({
    references: { material_number: '7716780595' },
    delivery: { week: '45/26' },
  }).requested_delivery_date, '45/26');
});

test('summary uses normalized parties and suppresses empty field objects', () => {
  const raw = { buyer: { name: 'B.P. 54' }, supplier: { name: 'Fax + commande' } };
  const clean = { parties: { buyer: { name: 'CLIENT' }, supplier: { name: 'FOURNISSEUR' } } };
  assert.equal(context.summaryParties(clean, raw).buyer.name, 'CLIENT');
  assert.equal(context.summaryParties(clean, raw).supplier.name, 'FOURNISSEUR');
  assert.equal(context.summaryParties({ parties: {} }, raw).buyer, undefined);
  assert.equal(context.summaryParties({}, raw).buyer.name, 'B.P. 54');
  assert.equal(context.summaryDisplayValue({ value: null, confidence: 0 }), null);
  assert.equal(context.summaryDisplayValue({ confidence: 0 }), null);
  assert.equal(context.summaryDisplayValue({ value: 'ABC' }), 'ABC');
  assert.equal(context.summaryDisplayValue(0), 0);
});

test('main extraction requires a Studio session and forwards its CSRF token', async () => {
  const queueSource = source.match(/async function runQueue\(\) \{[\s\S]*?\n\}/)?.[0];
  assert.ok(queueSource);
  for (const authenticated of [false, true]) {
    const calls = [];
    const files = [{ status: 'pending', file: {} }];
    const context = {
      files, queueBusy: false, activeIdx: -1, buildTab() {}, showActive() {},
      FormData: class { append() {} },
      fetch: async (url, options) => {
        calls.push({ url, options });
        if (url === '/api/studio/auth/me') {
          return { ok: authenticated, json: async () => ({ user: { csrfToken: 'test-csrf' } }) };
        }
        return { ok: true, json: async () => ({ document: {} }) };
      },
    };
    vm.runInNewContext(`${queueSource}\nthis.runQueue = runQueue;`, context);
    await context.runQueue();
    assert.equal(files[0].status, authenticated ? 'done' : 'error');
    assert.equal(calls.length, authenticated ? 2 : 1);
    if (authenticated) {
      assert.equal(calls[1].url, '/api/extract');
      assert.equal(calls[1].options.headers['X-CSRF-Token'], 'test-csrf');
    }
  }
});
