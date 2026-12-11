#!/usr/bin/env node
/* AI 评审关口的真实浏览器验收（自带服务 + 假模型端点 + 截图）。

覆盖：
  1. 顶栏有「AI 评审」开关，默认开启，启动运行会带上 ai_review=on；
  2. 评审节点跑完后，右栏出现「AI 评审报告」：结论、分数、被评审文件、问题清单、验收对照；
  3. AI 结论只是材料 —— 节点停在待审核，界面上是「通过评审 / 退回修改」两个人工动作；
  4. 人工点「通过评审」后下游继续跑完，运行成功；
  5. 全程没有未捕获异常（Runtime.exceptionThrown / console error）。

用法：node tools/review_ui_e2e.js [base_url] [artifact_dir]
      不给 base_url 时自己起一个隔离实例（临时数据目录 + 动态端口 + 假模型）。
*/
const fs = require('fs');
const os = require('os');
const path = require('path');
const http = require('http');
const net = require('net');
const { spawn } = require('child_process');

const ROOT = path.join(__dirname, '..');
const cliTarget = process.argv[2] || '';
const cliBase = /^https?:\/\//i.test(cliTarget) ? cliTarget : '';
const ARTIFACT_DIR = path.resolve(
  process.argv[3] || (!cliBase && cliTarget) ||
  path.join(ROOT, 'acceptance-results', 'review-ui-e2e'));
const CODE_MARK = 'GENERATED_BY_MODEL_FOR_AI_REVIEW';

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const checks = [];
const pageErrors = [];
let BASE = cliBase;

function check(cond, msg) {
  checks.push(!!cond);
  console.log((cond ? '  ✓ ' : '  ✗ ') + msg);
  return cond;
}

function pythonCommand() {
  if (process.env.PYTHON) return { cmd: process.env.PYTHON, pre: [] };
  if (process.platform === 'win32') return { cmd: 'py', pre: ['-3'] };
  return { cmd: 'python3', pre: [] };
}

/* ------------------------------------------------------------ 假模型端点 */
function startStubModel() {
  const server = http.createServer((req, res) => {
    let raw = '';
    req.on('data', (c) => { raw += c; });
    req.on('end', () => {
      let payload = {};
      try { payload = JSON.parse(raw || '{}'); } catch (e) { payload = {}; }
      const messages = payload.messages || [];
      const system = messages.filter((m) => m.role === 'system')
        .map((m) => String(m.content || '')).join(' ');
      const user = messages.filter((m) => m.role === 'user')
        .map((m) => String(m.content || '')).join('\n');
      let content;
      let toolCalls = [];
      if (system.includes('评审专家')) {
        const hit = user.match(/^### (\S+?)（/m);
        content = JSON.stringify({
          verdict: 'warn',
          score: 74,
          summary: '结构可行、能落盘；但登录缺少失败分支，验收条款「密码错误返回 401」没有被覆盖。',
          feasibility: { score: 84, note: '接口与依赖自洽，按现有实现能达成大部分验收' },
          quality: { score: 66, note: '异常分支与测试证据不足' },
          dimensions: { correctness: 72, robustness: 55, security: 86,
                        testability: 48, maintainability: 76 },
          findings: [{
            severity: 'high', category: 'robustness',
            file: hit ? hit[1] : 'src/m1/service.py', line: 3,
            title: '登录没有失败分支',
            detail: '登录函数无条件成功，密码错误时会话仍被创建。',
            suggestion: '补 401 分支，并写一条对应用例',
          }, {
            severity: 'low', category: 'maintainability',
            file: '', line: 0, title: '缺少模块级说明',
            detail: '文件头没有说明职责与调用方。', suggestion: '补一行模块 docstring',
          }],
          suggestions: ['把口令哈希抽成独立函数'],
          acceptance: [],
        }, null, 2);
      } else if (system.includes('design-v1') && system.includes('架构师')) {
        content = JSON.stringify({
          artifact: 'design-v1',
          endpoints: [{ method: 'POST', path: '/api/login', errors: [401] }],
          entities: [{ name: 'Session', fields: ['user_id', 'created_at'] }],
          design_notes: ['AC-1：密码错误返回 401；AC-2：登录成功写入会话'],
        });
      } else if (payload.tools && payload.tools.length) {
        const forced = (((payload.tool_choice || {}).function || {}).name || '');
        let tool = forced;
        if (!tool) tool = system.includes('集成验收 Agent') ? 'finish' : 'write_file';
        if (tool === 'write_file') {
          const missing = user.match(/当前仍缺少这些任务目标文件：(.+?)。/);
          const declared = user.match(/^目标文件：(.+)$/m);
          const list = String((missing && missing[1]) || (declared && declared[1]) || 'src/m1/service.py')
            .split(/[、，,]/).map((x) => x.trim()).filter(Boolean);
          const target = list[0] || 'src/m1/service.py';
          let code = '# ' + CODE_MARK + '\n';
          if (/tests?\//i.test(target) || /test/i.test(path.basename(target))) {
            code += Array.from({ length: 8 }, (_, i) =>
              `# acceptance: AC-${i + 1}\ndef test_ac${i + 1}_stub():\n    assert True\n`).join('\n');
          } else if (/\.md$/i.test(target)) {
            code += '# 设计说明\n\n覆盖登录成功、密码错误 401 与会话写入。\n';
          } else {
            code += 'def handler(password="ok"):\n    """登录处理。"""\n'
              + '    if password != "ok":\n        return {"status": 401}\n'
              + '    return {"status": 200, "session": "created"}\n';
          }
          toolCalls = [{ id: 'stub-write-' + Date.now(), type: 'function',
            function: { name: 'write_file', arguments: JSON.stringify({ path: target, content: code }) } }];
          content = '';
        } else {
          toolCalls = [{ id: 'stub-finish-' + Date.now(), type: 'function',
            function: { name: 'finish', arguments: JSON.stringify({
              summary: '已完成最小实现并通过验收桩检查', files: []
            }) } }];
          content = '';
        }
      } else {
        content = '```python\ndef handler() -> str:\n    """' + CODE_MARK +
          '"""\n    return "ok"\n```';
      }
      const body = JSON.stringify({
        id: 'stub',
        choices: [{ message: { role: 'assistant', content, tool_calls: toolCalls },
                    finish_reason: toolCalls.length ? 'tool_calls' : 'stop' }],
        usage: { prompt_tokens: 10, completion_tokens: 20 },
      });
      res.writeHead(200, { 'Content-Type': 'application/json' });
      res.end(body);
    });
  });
  return new Promise((resolve) => {
    server.listen(0, '127.0.0.1', () => resolve({
      server, url: 'http://127.0.0.1:' + server.address().port,
    }));
  });
}

/* ------------------------------------------------------------ 起隔离实例 */
function freePort() {
  return new Promise((resolve, reject) => {
    const s = net.createServer();
    s.on('error', reject);
    s.listen(0, '127.0.0.1', () => {
      const port = s.address().port;
      s.close(() => resolve(port));
    });
  });
}

async function startServer(dataDir) {
  const port = await freePort();
  const py = pythonCommand();
  const env = { ...process.env, AUTFLOW_DATA_DIR: dataDir, PYTHONIOENCODING: 'utf-8' };
  for (const key of ['AUTFLOW_LLM_BASE_URL', 'AUTFLOW_LLM_API_KEY',
                     'AUTFLOW_LLM_MODE', 'AUTFLOW_ENABLE_LOCAL_CODE_EXECUTION']) {
    delete env[key];
  }
  const args = py.pre.concat([path.join(ROOT, 'server.py'),
    '--host', '127.0.0.1', '--port', String(port)]);
  const proc = spawn(py.cmd, args, { cwd: ROOT, env, stdio: ['ignore', 'ignore', 'pipe'] });
  const stderr = [];
  proc.stderr.on('data', (c) => { stderr.push(String(c)); if (stderr.length > 60) stderr.shift(); });
  const base = 'http://127.0.0.1:' + port;
  const deadline = Date.now() + 25000;
  while (Date.now() < deadline) {
    if (proc.exitCode != null) throw new Error('服务提前退出：' + stderr.join('').slice(-1200));
    try {
      const res = await fetch(base + '/api/health');
      if (res.ok) return { proc, base, dataDir, stderr };
    } catch (e) { /* 还没起来 */ }
    await sleep(150);
  }
  throw new Error('服务未就绪：' + stderr.join('').slice(-1200));
}

async function api(p, body) {
  const res = await fetch(BASE + p, {
    method: body === undefined ? 'GET' : 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  return res.json();
}

/* ------------------------------------------------------------------ CDP */
function findChrome() {
  const candidates = [
    process.env.CHROME_PATH,
    '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
    '/usr/bin/chromium', '/usr/bin/google-chrome',
    'C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe',
    'C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe',
  ].filter(Boolean);
  return candidates.find((p) => { try { return fs.statSync(p).isFile(); } catch (e) { return false; } });
}

class CDP {
  constructor(wsUrl) {
    this.nextId = 1;
    this.pending = new Map();
    this.events = new Map();
    this.ws = new WebSocket(wsUrl);
    this.opened = new Promise((resolve, reject) => {
      this.ws.addEventListener('open', resolve, { once: true });
      this.ws.addEventListener('error', reject, { once: true });
    });
    this.ws.addEventListener('message', (event) => {
      let msg;
      try { msg = JSON.parse(String(event.data)); } catch (e) { return; }
      if (msg.id) {
        const item = this.pending.get(msg.id);
        if (!item) return;
        this.pending.delete(msg.id);
        if (msg.error) item.reject(new Error(msg.error.message || 'CDP error'));
        else item.resolve(msg.result || {});
        return;
      }
      for (const handler of (this.events.get(msg.method) || [])) {
        try { handler(msg.params || {}); } catch (e) { pageErrors.push(String(e)); }
      }
    });
  }
  on(method, handler) { this.events.set(method, (this.events.get(method) || []).concat(handler)); }
  async call(method, params = {}) {
    await this.opened;
    const id = this.nextId++;
    return new Promise((resolve, reject) => {
      this.pending.set(id, { resolve, reject });
      this.ws.send(JSON.stringify({ id, method, params }));
      setTimeout(() => {
        if (!this.pending.has(id)) return;
        this.pending.delete(id);
        reject(new Error('CDP 超时: ' + method));
      }, 20000);
    });
  }
  close() { try { this.ws.close(); } catch (e) {} }
}

async function openBrowser() {
  const chrome = findChrome();
  if (!chrome) throw new Error('未找到 Chrome/Chromium；可设置 CHROME_PATH');
  const profile = fs.mkdtempSync(path.join(os.tmpdir(), 'autflow_reviewui_'));
  const args = ['--headless=new', '--disable-gpu', '--disable-dev-shm-usage',
    '--no-first-run', '--no-default-browser-check', '--no-proxy-server',
    '--remote-debugging-port=0', '--remote-allow-origins=*',
    '--window-size=1440,980', '--user-data-dir=' + profile, 'about:blank'];
  const stderr = [];
  const proc = spawn(chrome, args, { stdio: ['ignore', 'ignore', 'pipe'] });
  proc.stderr.on('data', (c) => { stderr.push(String(c)); if (stderr.length > 80) stderr.shift(); });
  const portFile = path.join(profile, 'DevToolsActivePort');
  const deadline = Date.now() + 20000;
  let port = null;
  while (Date.now() < deadline) {
    try {
      const lines = fs.readFileSync(portFile, 'utf8').trim().split(/\r?\n/);
      if (lines[0]) { port = Number(lines[0]); break; }
    } catch (e) { /* 还没写好 */ }
    if (proc.exitCode != null && proc.exitCode !== 0) {
      throw new Error('浏览器提前退出：' + stderr.join('').slice(-1200));
    }
    await sleep(100);
  }
  if (!port) throw new Error('浏览器未打开调试端口：' + stderr.join('').slice(-1200));
  const list = await fetch('http://127.0.0.1:' + port + '/json/list').then((r) => r.json());
  const page = list.find((i) => i.type === 'page');
  if (!page) throw new Error('浏览器未提供 page target');
  return { proc, profile, cdp: new CDP(page.webSocketDebuggerUrl) };
}

async function evaluate(cdp, expression) {
  const res = await cdp.call('Runtime.evaluate', {
    expression, returnByValue: true, awaitPromise: false,
  });
  if (res.exceptionDetails) {
    throw new Error('页面异常：' + (res.exceptionDetails.text || '') + ' ' +
      JSON.stringify(res.exceptionDetails.exception || {}).slice(0, 300));
  }
  return res.result ? res.result.value : undefined;
}

async function waitPage(cdp, expression, timeout = 20000, label = '') {
  const deadline = Date.now() + timeout;
  while (Date.now() < deadline) {
    if (await evaluate(cdp, expression)) return true;
    await sleep(150);
  }
  throw new Error('等待页面条件超时：' + (label || expression));
}

async function approveAllPending() {
  const state = await api('/api/state');
  for (const n of state.nodes || []) {
    if (n.type === 'approval' && n.status === 'WAITING_HUMAN') {
      await api('/api/nodes/' + n.id + '/approval',
        { action: 'approve', comment: '自动通过' });
    } else if (n.kind === 'verification' && n.status === 'WAITING_REVIEW') {
      await api('/api/nodes/' + n.id + '/test-review',
        { decision: 'approve', comment: '测试代码自动审查通过' });
    }
  }
  return state;
}

/* ------------------------------------------------------------------ main */
async function main() {
  fs.mkdirSync(ARTIFACT_DIR, { recursive: true });
  const stub = await startStubModel();
  let server = null, browser = null;
  try {
    if (!BASE) {
      const dataDir = fs.mkdtempSync(path.join(os.tmpdir(), 'autflow-reviewui-'));
      fs.writeFileSync(path.join(dataDir, 'settings.json'), JSON.stringify({
        provider: 'custom', base_url: stub.url, model: 'stub-reviewer',
        api_key: 'stub-key', mode: 'llm', temperature: 0.2, max_tokens: 2000,
        timeout: 60, max_steps: 4, ais: [], role_ais: {}, part_ais: {},
      }), 'utf8');
      server = await startServer(dataDir);
      BASE = server.base;
      console.log('· 隔离实例：' + BASE);
    }

    /* 先建一份规格并编排，让画布上真的有评审节点 */
    const spec = await api('/api/specs', {
      name: 'AI 评审 UI 验收',
      summary: '一个模块，验证评审报告与人工关口',
      body: '用户登录：密码错误返回 401',
      modules: [{ id: 'M1', name: '登录', goal: '实现用户名密码登录', priority: 'P0',
                  acceptance: ['密码错误返回 401', '登录成功写入会话'] }],
      constraints: ['不引入第三方依赖'],
    });
    const sid = (spec.spec || {}).id;
    check(!!sid, '规格已创建');
    const plan = await api('/api/specs/' + sid + '/plan', { template: 'default' });
    check(!!plan.ok, '规格已编排成草稿（含评审节点）');

    browser = await openBrowser();
    const cdp = browser.cdp;
    cdp.on('Runtime.exceptionThrown', (p) => pageErrors.push(
      'exception: ' + ((p.exceptionDetails || {}).text || '') + ' ' +
      (((p.exceptionDetails || {}).exception || {}).description || '')));
    cdp.on('Log.entryAdded', (p) => {
      const entry = p.entry || {};
      const text = String(entry.text || '');
      const url = String(entry.url || '');
      if (/favicon/i.test(text) || /favicon/i.test(url)) return;
      if (entry.level === 'error') pageErrors.push('console: ' + text + ' @ ' + url);
    });
    await cdp.call('Page.enable');
    await cdp.call('Runtime.enable');
    await cdp.call('Log.enable');
    await cdp.call('Emulation.setDeviceMetricsOverride', {
      width: 1440, height: 980, deviceScaleFactor: 1, mobile: false,
    });
    await cdp.call('Page.navigate', { url: BASE + '/' });
    await waitPage(cdp, "document.querySelector('#wfName') && "
      + "document.querySelector('#wfName').textContent.indexOf('加载中') < 0",
      20000, '画布加载');

    check(await evaluate(cdp, "!!document.querySelector('#tglAIReview')"),
      '顶栏有「AI 评审」开关');
    check(await evaluate(cdp, "document.querySelector('#tglAIReview').checked"),
      '默认开启（启动运行会带 ai_review=on）');
    // 这一步只验证评审关口：关掉逐功能/逐步审核与演示模式，
    // 免得实现节点先停下、或被质量门 72 分硬门提前终止
    await evaluate(cdp, "(() => {"
      + "const a = document.querySelector('#tglReview'); if (a) a.checked = false;"
      + "const b = document.querySelector('#tglStepReview'); if (b) b.checked = false;"
      + "const c = document.querySelector('#tglDemo'); if (c) c.checked = false;"
      + "return true; })()");

    /* 启动运行；普通审批由脚本代为通过，等评审节点停下来 */
    await evaluate(cdp, "document.querySelector('#btnStart').click()");
    const deadline = Date.now() + 120000;
    let reviewNode = null;
    while (Date.now() < deadline) {
      const state = await approveAllPending();
      const nodes = state.nodes || [];
      reviewNode = nodes.find((n) => n.kind === 'review' && n.status === 'WAITING_REVIEW');
      if (reviewNode) break;
      if (['FAILED', 'CANCELLED'].includes((state.run || {}).status)) break;
      await sleep(250);
    }
    check(!!reviewNode, '评审节点跑完停在待审核（AI 出结论，流程等人工）');
    if (!reviewNode) {
      const s2 = await api('/api/state');
      console.log('  · 诊断 run=' + (s2.run || {}).status
        + ' policy=' + (s2.run || {}).ai_review_policy);
      console.log('  · 节点=' + (s2.nodes || []).map(
        (n) => n.id + '/' + (n.kind || n.type) + '/' + n.status).join(' '));
      console.log('  · 事件=' + (s2.events || []).slice(-8).map(
        (e) => e.type + ':' + e.message).join(' | '));
      console.log('  · 页面状态=' + await evaluate(cdp,
        "JSON.stringify({dirty: app.dirty, run: app.run.status, mode: app.mode})"));
      throw new Error('没有等到评审节点待审核');
    }
    check(['WAITING_REVIEW', 'WAITING_HUMAN'].includes(
      ((await api('/api/state')).run || {}).status),
      '运行整体进入待人工评审状态');
    check(!!reviewNode.ai_report, '快照里带 ai_report');
    check(reviewNode.review_status === 'pending', 'review_status=pending（等人拍板）');

    /* 点开评审节点，检查右栏报告 */
    await evaluate(cdp, "selectNode('" + reviewNode.id + "')");
    await waitPage(cdp, "document.querySelector('#paneDetail') && "
      + "document.querySelector('#paneDetail').textContent.indexOf('AI 评审报告') >= 0",
      8000, '评审报告渲染');
    const panel = await evaluate(cdp, "document.querySelector('#paneDetail').innerText");
    check(panel.includes('AI 评审报告'), '右栏出现「AI 评审报告」');
    check(panel.includes('有保留') && panel.includes(String(reviewNode.ai_report.score)),
      '报告显示结论与分数（有保留 · ' + reviewNode.ai_report.score + ' 分）');
    check(panel.includes('stub-reviewer'), '报告标注评审用的模型');
    check(panel.includes('登录没有失败分支'), '报告列出 AI 发现的问题');
    check(panel.includes('src/m1/'), '报告列出被评审的真实文件');
    check(panel.includes('验收对照') && panel.includes('密码错误返回 401'),
      '报告带验收条款对照');
    check(panel.includes('通过评审') && panel.includes('退回修改'),
      '人工动作是「通过评审 / 退回修改」');

    const png = await cdp.call('Page.captureScreenshot', { format: 'png', fromSurface: true });
    const shot = path.join(ARTIFACT_DIR, 'ai-review-panel.png');
    fs.writeFileSync(shot, Buffer.from(png.data, 'base64'));
    check(fs.statSync(shot).size > 20000, '截图已保存：' + shot);

    /* 人工通过 → 下游继续 */
    const clicked = await evaluate(cdp, `(() => {
      const btns = Array.from(document.querySelectorAll('#paneDetail button'));
      const hit = btns.find((b) => b.textContent.indexOf('通过评审') >= 0);
      if (hit) hit.click();
      return !!hit;
    })()`);
    check(!!clicked, '点到了「通过评审」按钮');
    const doneDeadline = Date.now() + 90000;
    let finalStatus = '';
    while (Date.now() < doneDeadline) {
      const state = await approveAllPending();
      finalStatus = (state.run || {}).status;
      if (['SUCCESS', 'FAILED', 'CANCELLED'].includes(finalStatus)) break;
      await sleep(250);
    }
    check(finalStatus === 'SUCCESS',
      '人工通过后下游跑完，运行成功（' + finalStatus + '）');
    if (finalStatus !== 'SUCCESS') {
      const s3 = await api('/api/state');
      console.log('  · 诊断 failure_reason=' + ((s3.run || {}).failure_reason || '—'));
      console.log('  · 节点=' + (s3.nodes || []).filter(
        (n) => !['SUCCESS', 'SKIPPED'].includes(n.status)).map(
        (n) => n.id + '/' + (n.kind || n.type) + '/' + n.status
          + '：' + String(n.message || '').slice(0, 60)).join(' | '));
      console.log('  · 事件=' + (s3.events || []).slice(-6).map(
        (e) => e.type + ':' + String(e.message).slice(0, 70)).join(' | '));
    }

    const after = await api('/api/state');
    const rn = (after.nodes || []).find((n) => n.id === reviewNode.id) || {};
    check(rn.status === 'SUCCESS' && rn.review_status === 'approved',
      '评审节点记录为已通过（review_status=approved）');
    await evaluate(cdp, "selectNode('" + reviewNode.id + "')");
    await sleep(400);
    const png2 = await cdp.call('Page.captureScreenshot', { format: 'png', fromSurface: true });
    fs.writeFileSync(path.join(ARTIFACT_DIR, 'ai-review-approved.png'),
      Buffer.from(png2.data, 'base64'));

    check(pageErrors.length === 0, '全程无未捕获异常 / console error'
      + (pageErrors.length ? '：' + pageErrors.slice(0, 2).join(' | ') : ''));
  } finally {
    if (browser) {
      try { await Promise.race([browser.cdp.call('Browser.close'), sleep(1000)]); } catch (e) {}
      try { browser.cdp.close(); } catch (e) {}
      try { browser.proc.kill(); } catch (e) {}
      try { fs.rmSync(browser.profile, { recursive: true, force: true }); } catch (e) {}
    }
    if (server) { try { server.proc.kill(); } catch (e) {} }
    try { stub.server.close(); } catch (e) {}
    const failed = checks.filter((c) => !c).length;
    console.log('\n' + (checks.length - failed) + ' passed, ' + failed + ' failed');
    if (failed) process.exitCode = 1;
  }
}

main().catch((err) => {
  console.error('运行失败：' + (err && err.message ? err.message : err));
  process.exitCode = 1;
});
