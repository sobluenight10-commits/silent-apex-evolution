#!/usr/bin/env node
'use strict';

/**
 * One-time bootstrap for the Silent Apex self-evolution repository.
 * Secrets are entered locally and are never written to disk or stdout.
 */
const fs = require('fs');
const path = require('path');
const os = require('os');
const crypto = require('crypto');
const readline = require('readline');
const { execFileSync } = require('child_process');

const ROOT = path.resolve(__dirname, '..');
const API = 'https://api.github.com';

function promptText(question, defaultValue = '') {
  return new Promise((resolve) => {
    const rl = readline.createInterface({ input: process.stdin, output: process.stdout });
    rl.question(question, (answer) => { rl.close(); resolve(answer.trim() || defaultValue); });
  });
}

function promptSecret(question) {
  if (!process.stdin.isTTY) {
    return promptText(question);
  }
  return new Promise((resolve) => {
    process.stdout.write(question);
    let value = '';
    process.stdin.setRawMode(true);
    process.stdin.resume();
    process.stdin.setEncoding('utf8');
    const onData = (chunk) => {
      const s = String(chunk);
      if (s === '\r' || s === '\n') {
        process.stdin.setRawMode(false);
        process.stdin.pause();
        process.stdin.removeListener('data', onData);
        process.stdout.write('\n');
        resolve(value);
      } else if (s === '\u0003') {
        process.stdin.setRawMode(false);
        process.exit(130);
      } else if (s === '\u007f' || s === '\b') {
        value = value.slice(0, -1);
      } else {
        value += s;
      }
    };
    process.stdin.on('data', onData);
  });
}

function encodeContentPath(contentPath) {
  return contentPath.split('/').map(encodeURIComponent).join('/');
}

function collectPackageFiles() {
  const excluded = new Set(['bootstrap-result.json']);
  const files = [];
  function walk(dir) {
    for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
      if (entry.name === '.git' || entry.name === '__pycache__' || excluded.has(entry.name)) continue;
      const full = path.join(dir, entry.name);
      if (entry.isDirectory()) walk(full);
      else files.push(path.relative(ROOT, full).replace(/\\/g, '/'));
    }
  }
  walk(ROOT);
  return files.sort();
}

function createApi(token) {
  return async function api(method, endpoint, body) {
    const response = await fetch(`${API}${endpoint}`, {
      method,
      headers: {
        Authorization: `Bearer ${token}`,
        Accept: 'application/vnd.github+json',
        'X-GitHub-Api-Version': '2022-11-28',
        'Content-Type': 'application/json',
        'User-Agent': 'silent-apex-bootstrap',
      },
      body: body === undefined ? undefined : JSON.stringify(body),
    });
    if (response.status === 204) return {};
    const text = await response.text();
    let data = {};
    try { data = text ? JSON.parse(text) : {}; } catch { data = { message: text.slice(0, 120) }; }
    if (!response.ok) {
      const err = new Error(`GitHub API ${method} ${endpoint} failed with HTTP ${response.status}: ${data.message || 'error'}`);
      err.status = response.status;
      throw err;
    }
    return data;
  };
}

async function uploadFiles(api, owner, repo, branch) {
  for (const contentPath of collectPackageFiles()) {
    const content = fs.readFileSync(path.join(ROOT, contentPath));
    let sha;
    try {
      const existing = await api('GET', `/repos/${owner}/${repo}/contents/${encodeContentPath(contentPath)}?ref=${encodeURIComponent(branch)}`);
      if (existing && existing.sha) sha = existing.sha;
    } catch (err) {
      if (err.status !== 404) throw err;
    }
    await api('PUT', `/repos/${owner}/${repo}/contents/${encodeContentPath(contentPath)}`, {
      message: `bootstrap: ${contentPath}`,
      content: content.toString('base64'),
      branch,
      ...(sha ? { sha } : {}),
    });
  }
}

function buildNpmInstall(dir, platform = process.platform, execPath = process.execPath) {
  const args = ['install', '--no-audit', '--no-fund', '--prefix', dir, 'libsodium-wrappers'];
  const cliCandidates = [
    process.env.npm_execpath,
    path.join(path.dirname(execPath), 'node_modules', 'npm', 'bin', 'npm-cli.js'),
    path.resolve(path.dirname(execPath), '..', 'lib', 'node_modules', 'npm', 'bin', 'npm-cli.js'),
  ].filter(Boolean);
  const npmCli = cliCandidates.find((candidate) => fs.existsSync(candidate));
  if (npmCli) {
    return { command: execPath, args: [npmCli, ...args], options: { stdio: 'ignore' } };
  }
  // Fallback for nonstandard Node distributions. No secrets or user strings are arguments.
  return { command: platform === 'win32' ? 'npm.cmd' : 'npm', args, options: { stdio: 'ignore', shell: platform === 'win32' } };
}

async function installSodium() {
  const dir = path.join(os.tmpdir(), `silent-apex-sodium-${process.pid}`);
  fs.mkdirSync(dir, { recursive: true });
  const npmInstall = buildNpmInstall(dir);
  execFileSync(npmInstall.command, npmInstall.args, npmInstall.options);
  const sodium = require(path.join(dir, 'node_modules', 'libsodium-wrappers'));
  await sodium.ready;
  return sodium;
}

async function putSecret(api, sodium, owner, repo, name, value) {
  const pk = await api('GET', `/repos/${owner}/${repo}/actions/secrets/public-key`);
  const messageBytes = Buffer.from(value, 'utf8');
  const keyBytes = Buffer.from(pk.key, 'base64');
  const encrypted = sodium.crypto_box_seal(messageBytes, keyBytes);
  await api('PUT', `/repos/${owner}/${repo}/actions/secrets/${encodeURIComponent(name)}`, {
    encrypted_value: Buffer.from(encrypted).toString('base64'),
    key_id: pk.key_id,
  });
}

async function putVariable(api, owner, repo, name, value) {
  try {
    await api('POST', `/repos/${owner}/${repo}/actions/variables`, { name, value });
  } catch (err) {
    if (err.status === 409 || err.status === 422) {
      await api('PATCH', `/repos/${owner}/${repo}/actions/variables/${encodeURIComponent(name)}`, { name, value });
    } else throw err;
  }
}

async function runBootstrap(inputs, deps = {}) {
  const api = deps.api || createApi(inputs.githubToken);
  const sodium = deps.sodium || (await installSodium());
  const log = deps.log || ((line) => console.log(line));

  const me = await api('GET', '/user');
  const owner = me.login;
  const baseName = inputs.repoName || 'silent-apex-evolution';
  let repoData;
  for (let attempt = 0; attempt < 5; attempt++) {
    const suffix = attempt === 0 ? '' : `-${crypto.randomBytes(2).toString('hex')}`;
    try {
      repoData = await api('POST', '/user/repos', { name: `${baseName}${suffix}`, private: false, auto_init: true, description: 'Bounded self-recursive evolution engine for Silent Apex' });
      break;
    } catch (err) {
      if (err.status !== 422 || attempt === 4) throw err;
    }
  }
  const repo = repoData.name;
  const full = `${owner}/${repo}`;
  const branch = repoData.default_branch || 'main';
  log(`Created public repo: ${full}`);

  await uploadFiles(api, owner, repo, branch);
  await api('PUT', `/repos/${full}/actions/permissions`, { enabled: true, allowed_actions: 'all' });
  await api('PUT', `/repos/${full}/actions/permissions/workflow`, { default_workflow_permissions: 'write' });

  await putSecret(api, sodium, owner, repo, 'APIFY_TOKEN', inputs.apifyToken);
  await putSecret(api, sodium, owner, repo, 'LLM_API_KEY', inputs.llmApiKey);
  await putVariable(api, owner, repo, 'LLM_BASE_URL', inputs.llmBaseUrl);
  await putVariable(api, owner, repo, 'LLM_MODEL', inputs.llmModel);

  await api('POST', `/repos/${full}/actions/workflows/silent-apex-evolution.yml/dispatches`, { ref: branch });

  const result = {
    repo: `https://github.com/${full}`,
    reportUrl: `https://raw.githubusercontent.com/${full}/${branch}/public/latest-report.json`,
    workflowUrl: `https://github.com/${full}/actions/workflows/silent-apex-evolution.yml`,
    createdAt: new Date().toISOString(),
    status: 'first_workflow_dispatched',
  };
  // Only non-secret public URLs are persisted.
  fs.writeFileSync(path.join(ROOT, 'bootstrap-result.json'), JSON.stringify(result, null, 2));
  return result;
}

async function main() {
  console.log('\nSilent Apex 자기진화 시스템 — 1회 부트스트랩');
  console.log('입력한 값은 화면에 표시되지 않으며 디스크에도 저장되지 않습니다.\n');
  console.log('임시 GitHub 토큰이 없다면 다음 페이지에서 classic token을 만드세요. 권한은 public_repo와 workflow만 선택합니다(새 repo만 생성하므로 다른 repo 권한은 필요 없습니다).');
  console.log('https://github.com/settings/tokens/new?scopes=public_repo,workflow&description=Silent%20Apex%20one-time%20bootstrap\n');
  const githubToken = await promptSecret('1) 임시 GitHub 토큰 (화면 비표시): ');
  const repoName = await promptText('2) 새 공개 repo 이름 [silent-apex-evolution]: ', 'silent-apex-evolution');
  const apifyToken = await promptSecret('3) Apify API 토큰 (90일, ID/PW 아님, 화면 비표시): ');
  const llmApiKey = await promptSecret('4) LLM API 키 (Moonshot/OpenAI/OpenRouter 등, 화면 비표시): ');
  const llmBaseUrl = await promptText('5) OpenAI 호환 base URL [https://openrouter.ai/api/v1]: ', 'https://openrouter.ai/api/v1');
  const llmModel = await promptText('6) 사용할 모델명 [openai/gpt-6.2-sol]: ', 'openai/gpt-6.2-sol');
  if (!githubToken || !apifyToken || !llmApiKey || !llmModel) throw new Error('필수 토큰 또는 모델명이 비어 있습니다. 아무것도 업로드하지 않았습니다.');

  const result = await runBootstrap({ githubToken, repoName, apifyToken, llmApiKey, llmBaseUrl, llmModel });
  console.log('\n완료: repo와 첫 evolution workflow를 생성했습니다.');
  console.log('Repo:', result.repo);
  console.log('Report URL:', result.reportUrl);
  console.log('Workflow:', result.workflowUrl);
  console.log('\n보안 필수: 방금 만든 임시 GitHub 토큰을 지금 즉시 삭제하십시오. 자동 진화에는 그 토큰이 필요하지 않습니다.');
  console.log('토큰 삭제: https://github.com/settings/tokens');
  console.log('그리고 Kimi에게 repo 주소만 보내 주십시오. 그러면 매일 09:00 보고를 연결합니다.\n');
}

module.exports = { runBootstrap, putSecret, encodeContentPath, promptText, promptSecret, buildNpmInstall, installSodium, main };

if (require.main === module) {
  main().catch((err) => {
    console.error('\n부트스트랩 실패:', err.message);
    process.exit(1);
  });
}
