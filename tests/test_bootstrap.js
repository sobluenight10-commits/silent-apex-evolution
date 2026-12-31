'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('fs');
const path = require('path');
const { runBootstrap, putSecret } = require('../bootstrap/bootstrap');

function mockApi(calls) {
  return async (method, endpoint, body) => {
    calls.push({ method, endpoint, body });
    if (endpoint === '/user') return { login: 'tester' };
    if (endpoint === '/user/repos') return { name: body.name, default_branch: 'main' };
    if (endpoint.includes('/contents/') && method === 'GET') { const e = new Error('not found'); e.status = 404; throw e; }
    if (endpoint.includes('/secrets/public-key')) return { key: Buffer.from('x'.repeat(32)).toString('base64'), key_id: 'key-1' };
    return {};
  };
}

test('bootstrap encrypts secrets and never writes or logs plaintext values', async () => {
  const calls = [];
  const logs = [];
  const fakeSodium = { crypto_box_seal: (msg, key) => Buffer.from('ENCRYPTED_' + Buffer.from(msg).toString('utf8')) };
  const result = await runBootstrap({
    githubToken: 'GH_TOKEN_SECRET',
    repoName: 'sponsorscan-evolution-test',
    apifyToken: 'APIFY_RUNTIME_SECRET',
    llmApiKey: 'LLM_RUNTIME_SECRET',
    llmBaseUrl: 'https://example.invalid/v1',
    llmModel: 'test-model',
  }, { api: mockApi(calls), sodium: fakeSodium, log: (line) => logs.push(line) });

  const resultFile = JSON.parse(fs.readFileSync(path.join(__dirname, '..', 'bootstrap-result.json'), 'utf8'));
  for (const output of [JSON.stringify(logs), JSON.stringify(result), JSON.stringify(resultFile)]) {
    assert.ok(!output.includes('GH_TOKEN_SECRET'));
    assert.ok(!output.includes('APIFY_RUNTIME_SECRET'));
    assert.ok(!output.includes('LLM_RUNTIME_SECRET'));
  }
  const secretBodies = calls.filter((c) => c.method === 'PUT' && c.endpoint.includes('/actions/secrets/')).map((c) => JSON.stringify(c.body)).join(' ');
  const encodedValues = calls.filter((c) => c.method === 'PUT' && c.endpoint.includes('/actions/secrets/')).map((c) => Buffer.from(c.body.encrypted_value, 'base64').toString('utf8'));
  assert.equal(encodedValues.length, 2);
  assert.ok(encodedValues.every((v) => v.startsWith('ENCRYPTED_')));
  assert.ok(calls.some((c) => c.method === 'POST' && c.endpoint.includes('/dispatches')));
  fs.rmSync(path.join(__dirname, '..', 'bootstrap-result.json'), { force: true });
  assert.ok(result.reportUrl.endsWith('/public/latest-report.json'));
});
