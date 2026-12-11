#!/usr/bin/env node
/* F 任务 · 真实浏览器验收：规格面板布局 + 画布节点的"看内容 / 改单个节点"。

覆盖：
  1. 全局约束输入框足够高（≥120px）且能随内容长高，行数计数正确；
  2. 画布上点任意节点，右栏显示它的具体内容（任务阶段、做什么、怎么做、落点文件、子步骤、验收）；
  3. 视图态就能「编辑此节点」：改名 → 保存草稿 → 服务端草稿里真的变了，画布也跟着变；
  4. 跑完一轮之后，节点详情里的「产出内容」有可读摘要（不是只有一坨 JSON），原始 JSON 折叠可查。

用法：node tools/node_edit_e2e.js [base_url] [artifact_dir]
*/
const fs = require('fs');
const os = require('os');
const path = require('path');
const { spawn } = require('child_process');

const ROOT = path.join(__dirname, '..');
const BASE = process.argv[2] || 'http://127.0.0.1:8010';
const ARTIFACT_DIR = path.resolve(
  process.argv[3] || path.join(ROOT, 'acceptance-results', 'node-edit-e2e'));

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
  const profile = fs.mkdtempSync(path.join(os.tmpdir(), 'autflow_nodeedit_'));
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

async function main() {
  fs.mkdirSync(ARTIFACT_DIR, { recursive: true });
  console.log('节点内容 / 单节点编辑 浏览器验收:', BASE);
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

    console.log('\n[1] 全局约束输入框够高、能长高');
    await evaluate("openSpec()");
    await waitFor("!document.querySelector('#specPanel').hidden", 10000, '规格面板打开');
    const box0 = await evaluate(`(() => {
      const ta = document.querySelector('#specConstraints');
      const cs = getComputedStyle(ta);
      return { h: ta.clientHeight, rows: ta.rows, resize: cs.resize, minH: cs.minHeight };
    })()`);
    check(box0.rows >= 5, '默认 rows = ' + box0.rows + '（原来只有 2）');
    check(box0.h >= 110, '可见高度 ' + box0.h + 'px（≥110px）');
    check(box0.resize === 'vertical', '可以手动拉高（resize: vertical）');
    check((await text('#specConstraintCount')).indexOf('条') >= 0,
      '显示约束条数：' + (await text('#specConstraintCount')).trim());

    console.log('\n[2] 编辑规格约束后，框随内容长高');
    await evaluate(`(() => {
      newSpec();
      document.querySelector('#specName').value = '工单系统 v1';
      app.specModules = [
        { id: '', name: '登录', goal: '账号安全登录。', priority: 'P0',
          acceptance: ['错误提示明确'] },
        { id: '', name: '工单流转', goal: '创建和指派工单。', priority: 'P1',
          acceptance: ['越权指派被拒绝'] },
      ];
      renderSpecModules();
      document.querySelector('#specConstraints').value =
        '不新增第三方依赖\\n密码只存 hash';
      syncConstraintCount();
    })()`);
    check((await text('#specConstraintCount')).indexOf('2') >= 0,
      '两条约束的计数 = ' + (await text('#specConstraintCount')).trim());
    const longText = Array.from({ length: 9 },
      (_, i) => '约束 ' + (i + 1) + '：接口必须在 200ms 内返回').join('\n');
    await evaluate(`(() => { const ta = document.querySelector('#specConstraints');
      ta.value = ${JSON.stringify(longText)}; syncConstraintCount(); })()`);
    const box1 = await evaluate("document.querySelector('#specConstraints').clientHeight");
    check(box1 > box0.h, '内容变多后框高从 ' + box0.h + 'px 长到 ' + box1 + 'px');
    check(box1 <= 330, '但不会无限长（上限 320px，实际 ' + box1 + 'px）');
    await evaluate(`(() => { const ta = document.querySelector('#specConstraints');
      ta.value = '不新增第三方依赖\\n密码只存 hash';
      syncConstraintCount(); })()`);
    await evaluate("saveSpec()");
    await waitFor("!!app.specId", 20000, '规格保存');
    await evaluate("planSpec()");
    await waitFor("(app.def.nodes || []).some(x => x.task_id)", 30000, '按规格编排出任务节点');
    await waitFor("document.querySelector('#specPanel').hidden", 10000, '编排后规格面板收起');
    check((await evaluate("(app.def.nodes || []).filter(x => x.task_id).length")) >= 5,
      '编排后有 ' + (await evaluate("(app.def.nodes || []).filter(x => x.task_id).length")) + ' 个任务节点');
    await shot('01-constraints');

    console.log('\n[3] 点节点：显示它自己的具体内容');
    const pick = await evaluate(`(() => {
      const n = (app.def.nodes || []).find(x => x.task_id && x.role !== 'pm');
      return n ? { id: n.id, task: n.task_id, name: n.name } : null;
    })()`);
    check(!!pick, '草稿里有带任务的节点（' + (pick && pick.id) + ' · ' + (pick && pick.name) + '）');
    await evaluate(`(() => {
      const g = app.nodeEls[${JSON.stringify(pick.id)}];
      g.dispatchEvent(new MouseEvent('click', { bubbles: true }));
    })()`);
    await waitFor("!!document.querySelector('#paneDetail .detail-head')", 10000, '右栏显示节点详情');
    const detail = await text('#paneDetail');
    check(detail.indexOf('任务信息') >= 0, '显示任务信息（阶段 / 优先级 / 规格出处）');
    check(detail.indexOf('做什么') >= 0 && detail.indexOf('怎么做') >= 0,
      '显示「做什么」与「怎么做」');
    check(detail.indexOf('落点文件') >= 0, '显示落点文件');
    check(detail.indexOf('子步骤') >= 0, '显示子步骤');
    check(detail.indexOf('验收条款') >= 0, '显示验收条款');
    check(await evaluate("!!document.querySelector('#paneDetail .dh-top .btn')"),
      '详情头部有「编辑此节点」按钮');
    // 没运行过时不能只留空白：要说清"为什么空"，并给出预计产出
    check((await text('#paneDetail')).indexOf('还没运行') >= 0,
      '未运行节点写明"还没运行"：' + ((await text('#paneDetail .pending-box')) || '').slice(0, 24));
    check((await text('#paneDetail')).indexOf('预计产物') >= 0, '未运行时给出预计产物协议');
    check((await evaluate("document.querySelectorAll('#paneDetail .out-kv > div').length")) >= 2,
      '未运行时列出落点文件 / 要满足的验收');
    const previewButton = await evaluate(`(() => {
      const btn = document.querySelector('#paneDetail .step-preview-btn:not(:disabled)');
      if (!btn) return false;
      window.__previewOriginalFetch = window.fetch;
      window.fetch = async (input, init) => {
        if (String(input).includes('/api/tasks/preview-code')) {
          return new Response(JSON.stringify({
            ok: true, path: 'src/preview.py', code: 'print("preview")',
            source: 'workspace', granularity: 'file', saved: false, executed: false,
            task_files: ['src/preview.py']
          }), { status: 200, headers: { 'Content-Type': 'application/json' } });
        }
        return window.__previewOriginalFetch(input, init);
      };
      btn.click();
      return true;
    })()`);
    check(previewButton, '任务子步骤有可用的「查看代码」按钮');
    await waitFor("document.querySelector('#stepCodeDialog').open"
      + " && document.querySelector('#stepCodeBody').textContent === 'print(\"preview\")'",
    10000, '代码预览弹窗显示返回内容');
    check((await text('#stepCodePath')) === 'src/preview.py', '弹窗显示目标文件路径');
    check((await text('#stepCodeStatus')).indexOf('工作区') >= 0
      && (await text('#stepCodeStatus')).indexOf('只读') >= 0,
    '弹窗标注代码来源（工作区）且只读');
    await evaluate(`(() => {
      document.querySelector('#stepCodeDialog').close();
      window.fetch = window.__previewOriginalFetch;
      delete window.__previewOriginalFetch;
    })()`);
    await shot('02-node-content');

    console.log('\n[4] 视图态直接改这一个节点');
    await evaluate("document.querySelector('#paneDetail .dh-top .btn').click()");
    await waitFor("!!document.querySelector('#paneDetail .insp-row input')", 10000, '进入单节点编辑');
    check((await text('#paneDetail')).indexOf('只改这一个节点') >= 0, '明确提示只改这一个节点');
    check(await evaluate("document.querySelectorAll('#paneDetail textarea').length >= 3"),
      '任务字段（做什么/怎么做/子步骤/验收）都能直接改');
    const oldName = await evaluate(`app.def.nodes.find(n => n.id === ${JSON.stringify(pick.id)}).name`);
    const newName = '改名验证 · ' + Date.now().toString().slice(-4);
    await evaluate(`(() => {
      const inp = document.querySelector('#paneDetail .insp-row input');
      inp.value = ${JSON.stringify(newName)};
      inp.dispatchEvent(new Event('input', { bubbles: true }));
    })()`);
    await evaluate("document.querySelector('#paneDetail .actions .btn.primary').click()");
    await waitFor("app.dirty === false", 20000, '草稿保存完成');
    const saved = await evaluate(`fetch('/api/editor').then(r => r.json()).then(d => {
      const n = d.draft.definition.nodes.find(x => x.id === ${JSON.stringify(pick.id)});
      return n ? n.name : null;
    })`);
    check(saved === newName, '服务端草稿里的节点名已变：' + saved);
    check((await evaluate(`app.def.nodes.find(n => n.id === ${JSON.stringify(pick.id)}).name`)) === newName,
      '画布上的节点名也变了（' + oldName + ' → ' + newName + '）');
    await evaluate("document.querySelector('#paneDetail .actions .btn:not(.primary):not(.danger)').click()");
    await waitFor("!document.querySelector('#paneDetail .insp-row')", 10000, '退出编辑回到详情');
    check((await text('#paneDetail .dh-name')).indexOf('改名验证') >= 0,
      '回到详情仍显示新名字');
    await shot('03-node-edited');

    console.log('\n[4b] 非任务节点（结束/条件/审批）也能单独改');
    const plain = await evaluate(`(() => {
      const n = (app.def.nodes || []).find(x => !x.task_id && x.type !== 'start');
      return n ? { id: n.id, type: n.type, name: n.name } : null;
    })()`);
    check(!!plain, '有非任务节点可测（' + (plain && plain.type) + ' · ' + (plain && plain.name) + '）');
    await evaluate(`(() => {
      const g = app.nodeEls[${JSON.stringify(plain.id)}];
      g.dispatchEvent(new MouseEvent('click', { bubbles: true }));
    })()`);
    await waitFor("!!document.querySelector('#paneDetail .dh-top .btn')", 10000, '非任务节点也有编辑入口');
    await evaluate("document.querySelector('#paneDetail .dh-top .btn').click()");
    await waitFor("!!document.querySelector('#paneDetail .insp-row input')", 10000, '进入编辑');
    check(await evaluate("document.querySelectorAll('#paneDetail .insp-row').length >= 3"),
      '能改名称 / 类型 / 角色 / 重试上限');
    await evaluate("document.querySelector('#paneDetail .actions .btn:not(.primary):not(.danger)').click()");
    await waitFor("!document.querySelector('#paneDetail .insp-row')", 10000, '退出编辑');

    console.log('\n[5] 跑一轮：产出内容可读');
    await evaluate("fetch('/api/config', {method:'POST', headers:{'Content-Type':'application/json'},"
      + " body: JSON.stringify({speed: 6, demo: false})})");
    await evaluate("fetch('/api/run/reset', {method:'POST', headers:{'Content-Type':'application/json'}, body: '{}'})");
    await sleep(600);
    // 这个用例只验证"节点内容可读、可改"，不验证各类人工关口：
    // 关掉 AI 评审 / 逐功能审核 / 逐步审核，免得节点按设计停下来等人工，这一轮跑不完
    await evaluate("(() => {"
      + "['tglAIReview', 'tglReview', 'tglStepReview'].forEach((id) => {"
      + "  const el = document.querySelector('#' + id); if (el) el.checked = false;"
      + "}); return true; })()");
    await evaluate("document.querySelector('#btnStart').click()");
    // 审批节点必须人工批准，测试里自动批准，直到运行结束
    const deadline = Date.now() + 150000;
    let status = '';
    let checkedApprovalMaterials = false;
    let reviewUiChecked = false;
    while (Date.now() < deadline) {
      status = await evaluate("app.run.status");
      if (status === 'SUCCESS' || status === 'FAILED' || status === 'CANCELLED') break;
      if (status === 'WAITING_REVIEW') {
        const reviewing = await evaluate(`(app.nodes || [])
          .filter(n => n.status === 'WAITING_REVIEW')
          .map(n => n.id)`);
        if (!reviewUiChecked && reviewing.length) {
          const reviewUi = await evaluate(`(() => {
            selectNode('${reviewing[0]}');
            const pane = document.querySelector('#paneDetail');
            return {
              code: (pane.querySelector('.test-code pre') || {}).textContent || '',
              approve: !!Array.from(pane.querySelectorAll('button'))
                .find(x => x.textContent.includes('通过并执行')),
              retry: !!Array.from(pane.querySelectorAll('button'))
                .find(x => x.textContent.includes('带反馈重试'))
            };
          })()`);
          check(reviewUi.code.includes('test_ac'), '测试审查页展示 staging 测试代码');
          check(reviewUi.approve && reviewUi.retry,
                '测试审查页提供「通过并执行」与「带反馈重试」');
          reviewUiChecked = true;
        }
        for (const nid of reviewing) {
          await evaluate(`fetch('/api/nodes/${nid}/test-review', {method:'POST',
            headers:{'Content-Type':'application/json'},
            body: JSON.stringify({decision:'approve', comment:'验收自动批准'})})`);
        }
      }
      if (status === 'WAITING_HUMAN') {
        const waiting = await evaluate(`(app.nodes || [])
          .filter(n => n.status === 'WAITING_HUMAN' && n.type === 'approval')
          .map(n => n.id)`);
        if (!checkedApprovalMaterials && waiting.length) {
          const approvalId = waiting[0];
          await evaluate(`selectNode(${JSON.stringify(approvalId)}); true`);
          await waitFor("document.querySelector('#paneDetail .approval-review') !== null",
            10000, '审批材料显示');
          const reviewText = await text('#paneDetail .approval-review');
          check(reviewText.indexOf('需求范围与目标是否完整') >= 0
            && reviewText.indexOf('验收标准是否明确') >= 0,
          '需求审批展示明确的审核清单');
          check(await evaluate("document.querySelectorAll('#paneDetail .approval-task-item').length > 0"),
            '需求审批展示拆解出的任务、阶段和验收标准');
          check(reviewText.indexOf('N2') >= 0
            && reviewText.indexOf('需求分析与拆分') >= 0,
          '审批材料引用已完成的上游需求拆解结果');
          check((await text('#paneDetail')).indexOf('审批节点本身不自动生成产物') >= 0,
            '明确说明审批节点不产生产出，审核材料来自上游');
          check(await evaluate("document.querySelectorAll('#paneDetail .approval-check-detail').length"
            + " === document.querySelectorAll('#paneDetail .approval-checklist li').length"),
          '每条「本次需要你核对」均提供细节入口');
          await evaluate("document.querySelector('#paneDetail .approval-check-detail').click()");
          await waitFor("document.querySelector('#approvalChecklistDialog').open",
            10000, '打开当前核对项细节弹窗');
          check((await text('#approvalChecklistItem')).indexOf('需求范围与目标是否完整') >= 0
            && (await text('#approvalChecklistContent')).indexOf('需求范围与目标证据') >= 0,
          '弹窗显示当前核对项对应的需求分析证据');
          const checklistDetails = [(await text('#approvalChecklistContent')).trim()];
          await evaluate("document.querySelector('#approvalChecklistDialog').close()");
          for (let i = 1; i < 4; i++) {
            await evaluate(`document.querySelectorAll('#paneDetail .approval-check-detail')[${i}].click()`);
            await waitFor("document.querySelector('#approvalChecklistDialog').open",
              10000, '打开第 ' + (i + 1) + ' 条核对项细节');
            checklistDetails.push((await text('#approvalChecklistContent')).trim());
            await evaluate("document.querySelector('#approvalChecklistDialog').close()");
          }
          check(new Set(checklistDetails).size === 4,
            '四条核对项分别展示需求证据、任务拆分、优先级依赖和验收结果');
          checkedApprovalMaterials = true;
        }
        for (const nid of waiting) {
          await evaluate(`fetch('/api/nodes/${nid}/approval', {method:'POST',
            headers:{'Content-Type':'application/json'},
            body: JSON.stringify({action:'approve', comment:'验收自动批准'})})`);
        }
      }
      await sleep(500);
    }
    check(status === 'SUCCESS', '运行以 SUCCESS 结束（实际 ' + status + '）');
    if (status !== 'SUCCESS') {
      const stuck = await evaluate(`(app.nodes || []).filter(n =>
        ['WAITING_HUMAN', 'WAITING_REVIEW', 'BLOCKED', 'FAILED'].includes(n.status))
        .map(n => n.id + '/' + (n.kind || n.type) + '/' + n.status
          + '/' + String(n.message || '').slice(0, 40))`);
      console.log('  · 卡住的节点：' + stuck.join(' | '));
    }
    check(checkedApprovalMaterials, '等待人工审批时成功显示审核材料');
    const done = await evaluate(`(() => {
      const n = (app.nodes || []).find(x => x.output && (x.output.files || x.output.summary));
      return n ? { id: n.id, name: n.name } : null;
    })()`);
    check(!!done, '有节点产出了内容（' + (done && done.name) + '）');
    await evaluate(`(() => {
      const g = app.nodeEls[${JSON.stringify(done.id)}];
      g.dispatchEvent(new MouseEvent('click', { bubbles: true }));
    })()`);
    await waitFor("!!document.querySelector('#paneDetail .out-kv, #paneDetail .raw-json')", 10000,
      '详情出现产出内容');
    const outText = await text('#paneDetail');
    check(outText.indexOf('产出内容') >= 0, '有「产出内容」小节');
    check(await evaluate("document.querySelectorAll('#paneDetail .out-kv > div').length >= 1"),
      '产出按字段摊开（不是一坨 JSON）：'
      + (await evaluate("document.querySelectorAll('#paneDetail .out-kv > div').length")) + ' 项');
    check(await evaluate("!!document.querySelector('#paneDetail details.raw-json')"),
      '原始 JSON 折叠保留，需要时能展开');
    await shot('04-node-output');

    console.log('\n[6] 无脚本错误');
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
  }

  const ok = checks.filter(Boolean).length;
  const total = checks.length;
  console.log('\n结果: ' + (!failed && ok === total ? 'PASS' : 'FAIL') + ' (' + ok + '/' + total + ')');
  process.exit(!failed && ok === total ? 0 : 1);
}

main();
