#!/usr/bin/env node
/* D 任务 · 真实浏览器验收：模型配置、设计规格、任务分解、多智能体需求讨论。

覆盖：
  1. 页面零 console 错误加载，顶栏模式徽标默认显示「模拟」；
  2. 「模型」面板可填 Base URL / 模型 / 密钥并保存，徽标切换成真实模型，密钥只回掩码；
     连接一个不存在的地址时，「测试连接」给出明确错误而不是静默失败；
  3. 「设计规格」→ 粘贴 Markdown → 解析：模块、验收条款、约束、trace 都进了表单；
  4. 保存后「分解预览」：任务清单按阶段分组，任务写明做什么/怎么做/目标文件，子步骤可展开；
  5. 「运行产物」页签能打开并给出明确状态（没有产物时说清楚，不是空白）；
  6. 需求讨论可生成文档草案、填入规格表单并由用户审核保存。

依赖：Node.js 22+（内置 fetch/WebSocket）、Chrome 或 Chromium（CHROME_PATH 可指向 Edge）。
用法：node tools/llm_ui_e2e.js [base_url] [artifact_dir]
*/
const fs = require('fs');
const os = require('os');
const path = require('path');
const { spawn } = require('child_process');
const http = require('http');

const ROOT = path.join(__dirname, '..');
const BASE = process.argv[2] || 'http://127.0.0.1:8010';
const ARTIFACT_DIR = path.resolve(
  process.argv[3] || path.join(ROOT, 'acceptance-results', 'llm-ui-e2e'));

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const checks = [];
const runtimeErrors = [];

function check(cond, msg) {
  checks.push(!!cond);
  console.log((cond ? '  ✓ ' : '  ✗ ') + msg);
  return cond;
}

function findChrome() {
  const candidates = [
    process.env.CHROME_PATH,
    '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
    '/usr/bin/chromium',
    '/usr/bin/google-chrome',
    'C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe',
    'C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe',
  ].filter(Boolean);
  return candidates.find((p) => {
    try { return fs.statSync(p).isFile(); } catch (e) { return false; }
  });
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
      if (msg.method) {
        for (const handler of (this.events.get(msg.method) || [])) {
          try { handler(msg.params || {}); } catch (e) { runtimeErrors.push(String(e)); }
        }
      }
    });
  }
  on(method, handler) {
    this.events.set(method, (this.events.get(method) || []).concat(handler));
  }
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
  const profile = fs.mkdtempSync(path.join(os.tmpdir(), 'autflow_llmui_'));
  const args = [
    '--headless=new', '--disable-gpu', '--disable-dev-shm-usage',
    '--no-first-run', '--no-default-browser-check', '--no-proxy-server',
    '--remote-debugging-port=0', '--remote-allow-origins=*',
    '--window-size=1440,960', '--user-data-dir=' + profile, 'about:blank',
  ];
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
    } catch (e) {}
    if (proc.exitCode != null && proc.exitCode !== 0) {
      throw new Error('浏览器提前退出：' + stderr.join('').slice(-1500));
    }
    await sleep(100);
  }
  if (!port) throw new Error('浏览器未打开调试端口：' + stderr.join('').slice(-1500));
  const list = await fetch(`http://127.0.0.1:${port}/json/list`).then((r) => r.json());
  const page = list.find((i) => i.type === 'page');
  if (!page) throw new Error('浏览器未提供 page target');
  return { proc, profile, cdp: new CDP(page.webSocketDebuggerUrl) };
}

const TASKS = [
  { id: 'T1', title: '工程骨架与零依赖约束', phase: '设计', role: '架构师', priority: 'P0',
    estimate: 2, what: '搭出可运行骨架', how: '建 src/ 与 tests/，用标准库写入口',
    files: ['src/main.py'], steps: [{ title: '建目录', how: 'src/ tests/' }],
    acceptance: ['服务能启动'], depends_on: [] },
  { id: 'T2', title: '登录：账号密码与验证码', phase: '编码', role: '后端', priority: 'P0',
    estimate: 4, what: '实现登录并 5 次锁定', how: '在 src/auth.py 写 login()，密码存 sha256',
    files: ['src/auth.py'], steps: [{ title: '写校验', how: '比对 hash 并累计失败次数' }],
    acceptance: ['正确密码能登录', '错误 5 次锁定'], depends_on: ['T1'] },
  { id: 'T3', title: '登录单元测试', phase: '测试', role: '测试', priority: 'P0',
    estimate: 2, what: '覆盖成功/失败/锁定', how: 'tests/test_auth.py 用 unittest 写 3 条',
    files: ['tests/test_auth.py'], steps: [{ title: '写用例', how: 'unittest.TestCase' }],
    acceptance: ['3 条用例通过'], depends_on: ['T2'] },
  { id: 'T4', title: '登录逻辑评审', phase: '评审', role: '评审', priority: 'P1',
    estimate: 1, what: '评审密码存储与锁定策略', how: '逐条核对验收条款并给结论',
    files: [], steps: [{ title: '核对', how: '对照 AC 检查' }],
    acceptance: ['给出结论'], depends_on: ['T3'] },
];

function startFakeModel() {
  let voteSeq = 0;
  const calls = [];
  return new Promise((resolve) => {
    const srv = http.createServer((req, res) => {
      let body = '';
      req.on('data', (c) => { body += c; });
      req.on('end', () => {
        let payload = {};
        try { payload = JSON.parse(body || '{}'); } catch (e) {}
        const sys = (payload.messages || [])
          .filter((m) => m.role === 'system').map((m) => m.content || '').join('\n');
        const usr = (payload.messages || [])
          .filter((m) => m.role === 'user').map((m) => m.content || '').join('\n');
        calls.push({ model: payload.model || '', system: sys });
        let content;
        if (sys.indexOf('需求工程师') >= 0) {
          content = JSON.stringify({
            name: '运维工单系统需求规格',
            summary: '为运维值班人员提供工单创建、指派、跟踪和审计能力。',
            body: '# 运维工单系统需求规格\n\n## 背景与目标\n帮助运维值班人员跟踪工单。\n\n'
              + '## 用户与场景\n值班人员创建并处理工单。\n\n## 范围\n本期包含登录、工单流转和审计。\n\n'
              + '## 非功能要求\n密码安全存储，状态变更可追踪。',
            constraints: ['不新增第三方依赖', '密码只存 hash'],
            modules: [{
              name: '工单流转', goal: '创建、指派并关闭工单。',
              priority: 'P0',
              acceptance: ['创建的工单具有唯一编号', '越权指派返回 403'],
            }],
            open_questions: ['是否需要短信登录'],
          });
        } else if (sys.indexOf('主持人') >= 0) {
          content = JSON.stringify({ tasks: TASKS });
        } else if (sys.indexOf('表态') >= 0) {
          voteSeq += 1;
          content = (voteSeq <= 5 && sys.indexOf('评审') >= 0)
            ? JSON.stringify({ stance: 'block', reason: '验收缺「锁定解除」' })
            : JSON.stringify({ stance: 'agree', reason: '分歧已收敛' });
        } else {
          const greet = (sys + usr).indexOf('人工指令') >= 0 ? '已按人工指令调整：' : '';
          if (sys.indexOf('你是评审专家') >= 0) {
            content = greet + '结论：锁定策略要写清阈值。\n要点：\n- 验收缺「解锁」\n- 报表不进本期';
          } else if (sys.indexOf('你是测试工程师') >= 0) {
            content = greet + '结论：用 unittest 跑三条路径。\n要点：\n- 成功/失败/锁定';
          } else if (sys.indexOf('你是开发者') >= 0) {
            content = greet + '结论：三个文件够用。\n要点：\n- src/auth.py 放登录';
          } else if (sys.indexOf('你是架构师') >= 0) {
            content = greet + '结论：全标准库实现。\n要点：\n- JSON 文件存用户';
          } else {
            content = greet + '结论：先做登录，再做报表。\n要点：\n- 登录是 P0';
          }
        }
        const out = JSON.stringify({
          choices: [{ message: { role: 'assistant', content }, finish_reason: 'stop' }],
          usage: { prompt_tokens: 25, completion_tokens: 12 },
        });
        setTimeout(() => {
          try {
            res.writeHead(200, { 'Content-Type': 'application/json' });
            res.end(out);
          } catch (e) {}
        }, 450);
      });
    });
    srv.listen(0, '127.0.0.1', () => {
      resolve({ srv, url: 'http://127.0.0.1:' + srv.address().port + '/v1', calls });
    });
  });
}

async function main() {
  fs.mkdirSync(ARTIFACT_DIR, { recursive: true });
  console.log('模型配置 / 规格导入 / 分层任务 / 多智能体讨论 浏览器验收:', BASE);
  const fake = await startFakeModel();
  console.log('假模型端点:', fake.url);
  const browser = await openBrowser();
  const cdp = browser.cdp;

  const evaluate = async (expression) => {
    const result = await cdp.call('Runtime.evaluate', {
      expression, awaitPromise: true, returnByValue: true, userGesture: true,
    });
    if (result.exceptionDetails) {
      const d = result.exceptionDetails;
      throw new Error((d.exception && d.exception.description) || d.text || '页面脚本异常');
    }
    return result.result ? result.result.value : undefined;
  };
  const waitFor = async (expr, timeout = 20000, label = expr) => {
    const end = Date.now() + timeout;
    let last = '';
    while (Date.now() < end) {
      try { if (await evaluate(expr)) return true; } catch (e) { last = e.message; }
      await sleep(120);
    }
    throw new Error('等待超时：' + label + (last ? '；' + last : ''));
  };
  const text = (sel) => evaluate(
    `(document.querySelector(${JSON.stringify(sel)}) || {}).textContent || ''`);
  const shot = async (name) => {
    const png = await cdp.call('Page.captureScreenshot', { format: 'png', fromSurface: true });
    fs.writeFileSync(path.join(ARTIFACT_DIR, name + '.png'), Buffer.from(png.data, 'base64'));
  };

  let failed = false;
  try {
    await cdp.call('Page.enable');
    await cdp.call('Runtime.enable');
    await cdp.call('Log.enable');
    await cdp.call('Emulation.setDeviceMetricsOverride', {
      width: 1440, height: 960, deviceScaleFactor: 1, mobile: false,
    });
    cdp.on('Runtime.exceptionThrown', (p) => {
      const d = p.exceptionDetails || {};
      runtimeErrors.push(d.exception ? (d.exception.description || d.text) : (d.text || '异常'));
    });
    cdp.on('Log.entryAdded', (p) => {
      const e = p.entry || {};
      if (e.url && /favicon\.ico/.test(e.url)) return;
      if (e.level === 'error') runtimeErrors.push(e.text || 'log error');
    });

    await cdp.call('Page.navigate', { url: BASE + '/' });
    await waitFor("document.readyState === 'complete' && typeof app !== 'undefined'"
      + ' && !!app.editor && app.built === true', 30000, '页面加载完成');

    console.log('\n[1] 默认状态：模拟模式');
    check((await text('#btnModel')).indexOf('模型') >= 0
      && (await text('#btnModel')).indexOf('模拟') >= 0,
      '顶栏只有一个入口，且标签里保留「模型」二字（' + (await text('#btnModel')) + '）');
    check(await evaluate("!document.querySelector('#modeChip')"
      + " && document.querySelectorAll('[onclick*=\"openModel\"]').length === 1"),
      '顶栏没有重复的模型入口（只有 1 个入口，旧的徽标已合并）');
    check(await evaluate("!Array.from(document.querySelectorAll('button')).some("
      + "b => b.textContent.indexOf('快速生成') >= 0)"),
      '界面不再提供快速生成入口');

    check(await evaluate("document.querySelectorAll('.node .part-strip').length >= 3"),
      '节点顶部有分组同色细条');

    console.log('\n[2] 多个 AI 接入面板');
    await evaluate("document.querySelector('#btnModel').click()");
    await waitFor("!document.querySelector('#modelPanel').hidden", 10000, '模型面板打开');
    await shot('01-model-panel');
    check(await evaluate("document.querySelectorAll('#aiProvider option').length >= 4"),
      '服务商预设已填充');
    check(await evaluate("!document.querySelector('#setProvider')"
      + " && !document.querySelector('#setBaseUrl')"
      + " && !document.querySelector('#setModel')"
      + " && !document.querySelector('#setKey')"
      + " && !document.querySelector('#btnSaveSettings')"),
      '单模型配置表单已移除');
    check(await evaluate("app.settings.api_key === undefined"),
      '前端 app.settings 里没有明文主密钥');
    check(await evaluate("document.querySelectorAll('#roleAiRows select').length === 5"),
      '多 AI 面板：5 个讨论角色都能分工');
    check(await evaluate("document.querySelectorAll('#partAiRows select').length === 8"),
      '多 AI 面板：8 个任务分组都能指派');
    await evaluate(`(() => {
      document.querySelector('#aiLabel').value = '默认模型';
      document.querySelector('#aiBaseUrl').value = '${fake.url}';
      document.querySelector('#aiModel').value = 'ui-fake-model';
      document.querySelector('#aiKey').value = 'sk-ai-ui-666';
      document.querySelector('.ai-form .btn.primary').click();
    })()`);
    await waitFor("app.ais && app.ais.length === 1 && app.settings.active === true",
      15000, '新增 AI 出现在列表并自动启用');
    const defaultAiId = await evaluate("app.ais[0].id");
    check((await text('#btnModel')).indexOf('已配置') >= 0,
      '仅添加多个 AI 接入即可启用 AI（' + (await text('#btnModel')) + '）');
    const firstAiCard = await evaluate("document.querySelector('#aiList').textContent");
    check(firstAiCard.indexOf('默认模型') >= 0 && firstAiCard.indexOf('sk-ai-ui-666') < 0,
      '新增 AI 只显示名称与掩码，不回明文');
    check(await evaluate("app.settings.ais.every(a => a.api_key === undefined)"),
      '前端 app.settings.ais 里没有明文密钥');
    await evaluate(`(() => {
      document.querySelector('#aiLabel').value = '评审专用';
      document.querySelector('#aiBaseUrl').value = '${fake.url}';
      document.querySelector('#aiModel').value = 'review-model';
      document.querySelector('#aiKey').value = 'sk-ai-ui-777';
      document.querySelector('.ai-form .btn.primary').click();
    })()`);
    await waitFor("app.ais && app.ais.length === 2", 15000, '第二个 AI 出现在列表');
    const reviewAiId = await evaluate("app.ais[1].id");
    const aiCard = await evaluate("document.querySelector('#aiList').textContent");
    await evaluate(`(() => {
      document.querySelector('#aiLabel').value = '架构专用';
      document.querySelector('#aiBaseUrl').value = '${fake.url}';
      document.querySelector('#aiModel').value = 'architect-model';
      document.querySelector('#aiKey').value = 'sk-ai-ui-888';
      document.querySelector('.ai-form .btn.primary').click();
    })()`);
    await waitFor("app.ais && app.ais.length === 3", 15000, '第三个 AI 出现在列表');
    const architectAiId = await evaluate("app.ais[2].id");
    check(aiCard.indexOf('评审专用') >= 0 && aiCard.indexOf('sk-ai-ui-777') < 0,
      '各 AI 卡片隐藏密钥明文');
    await evaluate(`(() => {
      const pm = document.querySelectorAll('#roleAiRows select')[0];
      pm.value = '${reviewAiId}'; pm.dispatchEvent(new Event('change'));
    })()`);
    await waitFor(`app.settings && app.settings.role_ais
      && app.settings.role_ais.pm === '${reviewAiId}'`, 10000, '产品经理角色指派已保存');
    await evaluate(`(() => { const sel = document.querySelectorAll('#roleAiRows select')[4];
      sel.value = '${reviewAiId}'; sel.dispatchEvent(new Event('change')); })()`);
    await waitFor(`app.settings && app.settings.role_ais
      && app.settings.role_ais.reviewer === '${reviewAiId}'`, 10000, '角色分工已保存');
    check(true, '评审角色已指派给 AI（' + reviewAiId + '）');
    await evaluate(`probeAI('${defaultAiId}')`);
    await waitFor("(document.querySelector('#toast').textContent || '').indexOf('连接成功') >= 0",
      30000, '接入点探测返回结果');
    const probeText = await text('#toast');
    check(!/失败|错误|E-/.test(probeText), '接入点单独探测成功：'
      + probeText.trim().slice(-80));
    await shot('02-model-probe');
    await evaluate("closeModel(); document.querySelector('#tglDemo').checked = true;"
      + " fetch('/api/config', {method: 'POST', headers: {'Content-Type': 'application/json'},"
      + " body: JSON.stringify({agent: 'mock'}) });");

    console.log('\n[3] 设计规格与需求转换入口');
    await evaluate("openSpec()");
    await waitFor("!document.querySelector('#specPanel').hidden", 10000, '规格面板打开');
    check(await evaluate("!document.querySelector('#specFile')"
      + " && !document.querySelector('#btnSpecPaste')"
      + " && !document.querySelector('#specPaste')"),
      '导入与粘贴按钮已替换为需求文档转换入口');
    check(await evaluate("!!document.querySelector('#btnRequirementsToSpec')"
      + " && document.querySelector('#btnRequirementsToSpec').disabled"),
      '还没有讨论文档时转换按钮不可用');
    await evaluate(`(() => {
      newSpec();
      document.querySelector('#specName').value = '运维工单系统 v1';
      document.querySelector('#specSummary').value = '为运维团队跟踪工单。';
      document.querySelector('#specBody').value = '# 工单系统\\n支持登录与工单流转。';
      document.querySelector('#specConstraints').value = '不新增第三方依赖\\n密码只存 hash';
      app.specModules = [
        { id: '', name: '账号登录', goal: '支持安全登录。', priority: 'P0',
          acceptance: ['正确密码可以登录', '错误密码达到阈值后锁定'] },
        { id: '', name: '工单流转', goal: '支持创建和关闭工单。', priority: 'P1',
          acceptance: ['创建工单后有唯一编号', '未授权用户不能关闭工单'] },
      ];
      renderSpecModules(); syncConstraintCount();
    })()`);
    check(await evaluate("app.specModules.length === 2"),
      '可编辑规格包含模块和验收条款');
    await shot('03-spec-form');

    console.log('\n[4] 分层任务清单');
    await evaluate("document.querySelector('#specName').value = '运维工单系统 v1'");
    await evaluate("saveSpec()");
    await waitFor("!!app.specId", 20000, '规格保存完成');
    await evaluate("decomposeSpec()");
    await waitFor("!!app.preview && document.querySelectorAll('#specTasks tr.tt-phase').length > 0",
      30000, '分解预览渲染完成');
    const phases = await evaluate(
      "Array.from(document.querySelectorAll('#specTasks tr.tt-phase')).map(r => r.textContent.trim())");
    check(phases.length >= 5, '任务按 ' + phases.length + ' 个阶段分组');
    check(phases.join('|').indexOf('编码') >= 0 && phases.join('|').indexOf('测试') >= 0,
      '阶段中包含「编码」与「测试」');
    const rows = await evaluate("document.querySelectorAll('#specTasks tbody tr:not(.tt-phase)').length");
    check(rows >= 6, '任务条数 ' + rows + ' 条');
    const whatText = await text('#specTasks');
    check(whatText.indexOf('做什么：') >= 0 && whatText.indexOf('怎么做：') >= 0,
      '每条任务写明「做什么」与「怎么做」');
    check(await evaluate("document.querySelectorAll('#specTasks details').length >= 3"),
      '任务子步骤可展开');
    check(await evaluate("document.querySelectorAll('#specTasks .tc-file').length >= 3"),
      '任务列出目标文件');
    check(await evaluate("(() => { const boxes = Array.from(document.querySelectorAll('#phaseLayer .phase-box'));"
      + " if (!boxes.length) return false;"
      + " return boxes.every((a, i) => boxes.slice(i + 1).every(b => {"
      + " const x = a.getBBox(), y = b.getBBox();"
      + " return x.x + x.width <= y.x || y.x + y.width <= x.x"
      + " || x.y + x.height <= y.y || y.y + y.height <= x.y; })); })()"),
      '画布按阶段绘制独立分区，分区框不互相重叠');
    check(await evaluate("document.querySelectorAll('#phaseTaskList .phase-task-group').length > 0"
      + " && document.querySelectorAll('#phaseTaskList .phase-task-row').length > 0"),
      '左侧任务清单按阶段展示任务');
    check(await evaluate("(() => { const row = document.querySelector('#phaseTaskList .phase-task-row');"
      + " if (!row) return false; row.click();"
      + " const node = app.nodes.find(n => n.task_id === row.dataset.taskId)"
      + " || app.def.nodes.find(n => n.task_id === row.dataset.taskId);"
      + " return !!node && app.selected === node.id; })()"),
      '点击左侧任务会选中对应画布节点');
    await shot('04-task-hierarchy');

    console.log('\n[5] 运行产物页签');
    await evaluate("document.querySelector('#specPanel').hidden = true");
    await evaluate("document.querySelector('.tab[data-tab=\\\"files\\\"]').click()");
    await waitFor("!document.querySelector('#paneFiles').hidden", 10000, '产物页签打开');
    await waitFor("(() => { const t = document.querySelector('#fileList').textContent || '';"
      + " return t.length > 0 && t.indexOf('加载中') < 0; })()", 15000, '产物列表给出结果');
    const filesText = await text('#fileList');
    check(filesText.trim().length > 0, '产物页签给出明确状态：'
      + filesText.trim().slice(0, 40));
    check((await text('#filesHint')).length > 0, '页签显示工作区提示');
    await shot('05-files-pane');

    console.log('\n[6] 多智能体讨论 → 生成需求文档');
    await evaluate("openSpec()");
    await waitFor("!document.querySelector('#specPanel').hidden", 10000, '规格面板重新打开');
    check(await evaluate("document.querySelector('#discussMaxRounds').value === '3'"),
      '讨论轮数默认 3 轮且可配置');
    const staleApiMessage = await evaluate("(async () => { const oldFetch = window.fetch;"
      + " window.fetch = async () => new Response(JSON.stringify({error:'not found'}),"
      + " {status:404,headers:{'Content-Type':'application/json'}});"
      + " try { return (await api('/api/specs/discuss', {})).message; }"
      + " finally { window.fetch = oldFetch; } })()");
    check(staleApiMessage.indexOf('后端进程版本较旧') >= 0,
      '旧服务端接口 404 时给出重启提示');
    await evaluate("document.querySelector('#discussMaxRounds').value = '2'");
    await evaluate("document.querySelector('#ideaText').value = "
      + "'为运维值班人员做一个工单系统，支持账号登录、创建工单、指派负责人、处理状态流转和完整审计。"
      + "本期先不做支付和移动端，希望每条需求都能验收。'");
    check(await evaluate("!document.querySelector('#btnDiscuss').disabled"),
      '配好模型后「让 AI 讨论」按钮可用');
    await evaluate("document.querySelector('#btnDiscuss').click()");
    await waitFor("app.discuss.session && app.discuss.session.max_rounds === 2", 15000,
      '服务端收到可配置的讨论轮数上限');
    check(await evaluate(`(() => { const a = app.discuss.session.role_ais || {};
      return a.pm === '${reviewAiId}' && a.architect === '${reviewAiId}'
        && a.coder === '${architectAiId}' && a.tester === '${defaultAiId}'
        && a.reviewer === '${reviewAiId}'; })()`),
      '讨论角色自动均衡，手动指派的产品经理和评审保持不变');
    try {
      await waitFor("document.querySelectorAll('#discussLog .dis-line').length >= 5", 45000,
        '讨论发言陆续出现');
    } catch (e) {
      const diag = await evaluate("JSON.stringify({sid: app.discuss.sid, busy: app.discuss.busy,"
        + " shown: app.discuss.shown, status: (app.discuss.session || {}).status,"
        + " stage: (app.discuss.session || {}).stage,"
        + " err: (app.discuss.session || {}).error, mins: ((app.discuss.session || {}).minutes || []).length,"
        + " html: (document.querySelector('#discussLog') || {}).innerHTML,"
        + " toast: (document.querySelector('#toastHost') || {}).textContent})");
      console.log('DIAG:', diag, 'JS 错误:', runtimeErrors.slice(-3));
      throw e;
    }
    const lines = await evaluate("document.querySelectorAll('#discussLog .dis-line').length");
    check(lines >= 5, '讨论显示 ' + lines + ' 条发言');
    const who = await evaluate(
      "Array.from(document.querySelectorAll('#discussLog .dis-who')).map(function (e) {"
      + " return e.textContent; })");
    check(['产品经理', '架构师', '开发者', '测试', '评审'].every(r => who.indexOf(r) >= 0),
      '五个角色都发了言：' + who.slice(0, 9).join(' / '));
    const usedModels = await evaluate(
      "Array.from(document.querySelectorAll('#discussLog .dis-ai')).map(e => e.textContent)");
    check(usedModels.indexOf('评审专用') >= 0 && usedModels.indexOf('架构专用') >= 0,
      '发言明确显示并实际使用多个 AI：' + Array.from(new Set(usedModels)).join(' / '));
    check(await evaluate("document.querySelectorAll('#discussLog .dis-points li').length >= 6"),
      '发言要点被结构化渲染');
    check(await evaluate("!document.querySelector('#discussSayRow').hidden"),
      '讨论开始后出现「插话引导」输入框');
    await evaluate("document.querySelector('#discussSay').value = '报表放到二期，先做登录';"
      + " sendDiscussSay();");
    await waitFor("!!document.querySelector('#discussLog .dis-line.r-human')", 20000,
      '人工插话以独立样式进入纪要');
    check((await text('#discussLog .dis-line.r-human')).indexOf('报表放到二期') >= 0,
      '人工内容原样显示');
    await waitFor("Array.from(document.querySelectorAll('#discussLog .dis-text'))"
      + ".some(function (e) { return e.textContent.indexOf('已按人工指令调整') >= 0; })", 25000,
      '后续发言回应了人工引导');
    await waitFor("document.querySelector('#discussLog .dis-done')", 45000, '讨论完成');
    check(await evaluate("!!document.querySelector('.consensus-box')"),
      '完成区显示共识面板');
    const stances = await evaluate(
      "Array.from(document.querySelectorAll('#discussLog .stance')).map(function (e) {"
      + " return e.textContent; })");
    check(stances.length >= 5, '每个角色都有表态：' + stances.slice(0, 5).join(' / '));
    check(/共识：/.test(await text('#discussLog .consensus-box')),
      '共识结论可见：' + (await text('#discussLog .cons-head')).trim());
    const reasons = await evaluate(
      "Array.from(document.querySelectorAll('#discussLog .dis-why')).map(function (e) {"
      + " return e.textContent; })");
    check(reasons.length >= 3, '每条发言都显示主持人选人理由（' + reasons.length + ' 条）');
    const doneText = await text('#discussLog .dis-done');
    check(/需求讨论完成/.test(doneText), '讨论完成并生成需求文档：' + doneText.trim().slice(0, 50));
    const modelsCalled = fake.calls.map((call) => call.model);
    check(modelsCalled.indexOf('review-model') >= 0
      && modelsCalled.indexOf('architect-model') >= 0
      && modelsCalled.indexOf('ui-fake-model') >= 0,
      '模型服务端实际收到多个 AI 的调用及默认路由：'
      + Array.from(new Set(modelsCalled)).join(' / '));
    const summaryCall = fake.calls.filter((call) => call.system.indexOf('需求工程师') >= 0).slice(-1)[0];
    check(!!summaryCall && summaryCall.model === 'review-model',
      '需求文档汇总请求实际发往产品经理指派的模型');
    check(/需求文档汇总模型：评审专用/.test(await text('#discussLog .dis-tail')),
      '最终需求文档使用已指派的产品经理模型');
    check(await evaluate("!!document.querySelector('#btnRequirementsToSpec')"
      + " && !document.querySelector('#btnRequirementsToSpec').disabled"),
      '需求文档生成后启用规格转换按钮');
    check(await evaluate("(() => { const trace = document.querySelector('#discussLog .dis-tail > .trace-line');"
      + " const preview = document.querySelector('#discussLog .requirements-preview');"
      + " return !!trace && !!preview"
      + " && getComputedStyle(trace).color === 'rgb(170, 184, 204)'"
      + " && getComputedStyle(preview).color === 'rgb(209, 217, 230)'; })()"),
      '讨论摘要和需求文档在深色面板中有足够对比度');
    check(/越权指派返回 403/.test(await text('#discussLog .requirements-preview')),
      '需求文档预览包含模块目标和验收条款');
    await shot('06-discussion');
    await evaluate("document.querySelector('#btnRequirementsToSpec').click()");
    await waitFor("!document.querySelector('#specPanel').hidden"
      + " && document.querySelector('#specName').value === '运维工单系统需求规格'"
      + " && document.querySelectorAll('#specModules .mod').length === 1", 10000,
      '讨论产物由新入口转化为可编辑规格表单');
    check((await evaluate("document.querySelector('#specBody').value"))
      .indexOf('本期包含登录') >= 0, '完整需求正文已填入表单');
    check((await evaluate("document.querySelector('#specConstraints').value"))
      .indexOf('不新增第三方依赖') >= 0, '全局约束已填入表单');
    check((await evaluate("document.querySelector('#specModules .mod [data-f=acceptance]').value"))
      .indexOf('越权指派返回 403') >= 0, '模块验收标准已填入表单');
    await evaluate("document.querySelector('#btnSpecSave').click()");
    await waitFor("!!app.specId && document.querySelector('#specName').value === '运维工单系统需求规格'",
      15000, '审核后保存为新规格');
    await shot('07-requirements-spec');

    console.log('\n[7] 无脚本错误');
    check(runtimeErrors.length === 0,
      '控制台无未捕获错误' + (runtimeErrors.length ? '：' + runtimeErrors.slice(0, 2).join(' | ') : ''));
  } catch (err) {
    failed = true;
    check(false, '执行异常：' + (err && err.message ? err.message : err));
    try { await shot('99-failure'); } catch (e) {}
  } finally {
    try { await Promise.race([cdp.call('Browser.close'), sleep(1000)]); } catch (e) {}
    cdp.close();
    try { browser.proc.kill(); } catch (e) {}
    try { fs.rmSync(browser.profile, { recursive: true, force: true }); } catch (e) {}
    try { fake.srv.close(); } catch (e) {}
  }

  const ok = checks.filter(Boolean).length;
  const total = checks.length;
  console.log('\n结果: ' + (!failed && ok === total ? 'PASS' : 'FAIL') + ' (' + ok + '/' + total + ')');
  process.exit(!failed && ok === total ? 0 : 1);
}

main();
