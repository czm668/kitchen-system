"""管理端公共状态契约：用 Node 执行纯逻辑，不依赖新增测试框架。"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _control_sources() -> str:
    """控制页源码组：视图 + 同名 composable + control 子组件。

    控制页按「实时总览 / 参数编辑 / 危险操作」拆开之后，静态口径断言不能只读
    `ControlView.vue`——口径本身随代码搬到了 composable 与子组件里，断言跟着
    找同一组文件，检查的内容与严格程度不变。
    """
    paths = [ROOT / "web/src/views/ControlView.vue"]
    paths += sorted((ROOT / "web/src/composables").glob("useControl*.js"))
    paths += sorted((ROOT / "web/src/components/control").glob("*.vue"))
    return "".join(path.read_text(encoding="utf-8") for path in paths if path.exists())


def _node(source: str):
    result = subprocess.run(
        ["node", "--input-type=module", "-e", source],
        cwd=ROOT / "web",
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=20,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


_VUE_SETUP_HELPER = r"""
import fs from 'node:fs';
import { dirname, join } from 'node:path';
import { createRequestScope } from './src/utils/requestScope.js';
import { snapshot } from './src/utils/dirtyDraft.js';
const ref = (value) => ({ value });
const computed = (getter) => ({ get value() { return getter(); } });
const noop = () => {};
function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((res, rej) => { resolve = res; reject = rej; });
  return { promise, resolve, reject };
}
const flush = () => new Promise((resolve) => setImmediate(resolve));
// 视图里只会剩下布局与组合，具体状态与命令在 composables/ 下。为了让契约测试
// 继续按「视图 setup 的公开面」断言，这里按相对 import 把本地 composable 一起
// 求值（同一套 bindings 注入），不改变任何断言语义。
const vueDefaults = {
  ref, computed, reactive: (value) => value, watch: noop,
  nextTick: (fn) => (typeof fn === 'function' ? fn() : undefined),
  onMounted: noop, onBeforeUnmount: noop,
};
const MODULE_IMPORT = /^import\s+([\s\S]*?)\s+from\s+['"](\.{1,2}\/[^'"]+)['"];?[ \t]*$/gm;
function stripModule(source) {
  return source
    .replace(/^import\s+[\s\S]*?\s+from\s+['"][^'"]+['"];?[ \t]*$/gm, '')
    .replace(/^export\s+/gm, '');
}
function exportedNames(source) {
  const names = [];
  const re = /^export\s+(?:async\s+)?(?:function|const|let|class)\s+([A-Za-z_$][\w$]*)/gm;
  let found;
  while ((found = re.exec(source)) !== null) names.push(found[1]);
  return names;
}
function topLevelNames(source) {
  const names = new Set();
  const re = /^(?:export\s+)?(?:async\s+)?(?:function|const|let|var|class)\s+([A-Za-z_$][\w$]*)/gm;
  let found;
  while ((found = re.exec(source)) !== null) names.add(found[1]);
  return names;
}
function loadModule(filename, bindings) {
  const raw = fs.readFileSync(filename, 'utf8');
  const names = exportedNames(raw);
  const source = stripModule(raw);
  // 模块自己声明的同名符号优先（如 useToast 导出的 toastOk），不能再当参数注入，
  // 否则 new Function 会报「Identifier has already been declared」。
  const declared = topLevelNames(source);
  const scope = { ...composableBindings(filename, bindings), ...bindings };
  const keys = Object.keys(scope).filter((name) => !declared.has(name));
  const run = new Function(...keys, source + '\nreturn {' + names.join(',') + '};');
  return run(...keys.map((name) => scope[name]));
}
function composableBindings(filename, bindings) {
  const text = fs.readFileSync(filename, 'utf8');
  const extra = {};
  // matchAll 自带游标：嵌套加载时不会互相踩 lastIndex（共享 g 正则会死循环）
  for (const found of text.matchAll(MODULE_IMPORT)) {
    let target = join(dirname(filename), found[2]);
    if (!target.endsWith('.js')) target += '.js';
    // 只跟进 src/composables 下的本地模块（api/stores/utils 仍由 bindings 注入）
    if (!target.includes('/composables/')) continue;
    const raw = fs.readFileSync(target, 'utf8');
    const exported = exportedNames(raw);
    // 导出名已全部由 bindings 提供（如 useToast）说明调用方已注入同一套桩，不必再求值
    if (exported.length && exported.every((name) => name in bindings)) continue;
    Object.assign(extra, loadModule(target, { ...bindings, ...extra }));
  }
  return extra;
}
function loadSetup(filename, bindings, expose) {
  const merged = { ...vueDefaults, ...bindings };
  // 显式桩优先于自动求值的模块导出（否则真实现会盖掉测试注入的 spy）
  const all = { ...composableBindings(filename, merged), ...merged };
  const file = fs.readFileSync(filename, 'utf8');
  const match = file.match(/<script setup>([\s\S]*?)<\/script>/);
  if (!match) throw new Error('缺少 script setup: ' + filename);
  const source = stripModule(match[1]).replace(/import\.meta\.env/g, '({})');
  const names = Object.keys(all);
  const run = new Function(...names, source + '\nreturn {' + expose + '};');
  return run(...names.map((name) => all[name]));
}
"""


def test_echarts未启用公告涉及序列且工位tooltip转义富文本():
    setup = (ROOT / "web/src/utils/echarts-setup.js").read_text(encoding="utf-8")
    views = ROOT / "web/src/views"
    assert "LinesChart" not in setup
    assert not any("type: 'lines'" in path.read_text(encoding="utf-8")
                   for path in views.glob("*.vue"))
    result = _node(_VUE_SETUP_HELPER + r"""
import { fmtDuration, fmtTime, STATION_STATE, describe } from './src/utils/format.js';
const chartTheme = () => ({ warn: '#f00', accent: '#0f0' });
const hexA = (color) => color;
const setup = loadSetup('src/views/StationsView.vue', {
  computed, ref, onBeforeUnmount: noop, onMounted: noop,
  ChartPanel: {}, Icon: {}, api: {}, can: () => true,
  chartTheme, hexA, fmtDuration, fmtTime, STATION_STATE, describe,
  toastError: noop, toastOk: noop, createRequestScope,
}, 'option, gantt');
const malicious = '<img src=x onerror=alert(1)>';
setup.gantt.value = { segments: [{
  station_id: 1, start_epoch: 1, end_epoch: 2, state: 'closed',
  dish: malicious, staff_name: malicious, order_no: malicious,
  elapsed_sec: 1, flame_verified: true,
}] };
const html = setup.option.value.tooltip.formatter({ data: { meta: setup.gantt.value.segments[0] } });
console.log(JSON.stringify({ html, escaped: html.includes('&lt;img') }));
""")
    assert "<img" not in result["html"]
    assert result["escaped"] is True
    assert "onerror=alert(1)" in result["html"]


def test_安全摘要区分活动触发与待复位闩锁():
    result = _node("""
import { deriveSafetyState } from './src/utils/safety.js';
const overview = { online: true, degrade: { severity: 'normal' } };
console.log(JSON.stringify({
  normal: deriveSafetyState({ overview }),
  latched: deriveSafetyState({ overview, pendingChannels: [{name:'CH1'}, {name:'CH2'}] }),
  active: deriveSafetyState({ overview, tripped: ['guard:gas_surge'], pendingChannels: [{name:'CH1'}] }),
  ticketOnly: deriveSafetyState({ overview, pendingTickets: [{id:'rule-1'}] }),
  both: deriveSafetyState({ overview, pendingChannels: [{name:'CH1'}], pendingTickets: [{id:'rule-1'}] }),
}));
""")
    assert "均未触发" not in result["latched"]["guardSummary"]
    assert result["latched"]["title"] == "联锁待人工复位"
    assert "2 个通道信号已回落" in result["latched"]["guardSummary"]
    assert result["latched"]["counts"] == {"triggered": 0, "pendingChannels": 2, "pendingTickets": 0}
    assert result["active"]["title"] == "保护已触发"
    assert "活动触发源" in result["active"]["guardSummary"]
    assert result["ticketOnly"]["title"] == "工单待闭环"
    assert result["ticketOnly"]["counts"]["pendingTickets"] == 1
    assert "1 张安全工单未闭环" in result["ticketOnly"]["guardSummary"]
    assert result["both"]["title"] == "联锁待人工复位"
    assert "待人工复位" in result["both"]["guardSummary"]
    assert "1 张安全工单未闭环" in result["both"]["guardSummary"]


def test_请求代次阻止旧查询覆盖新条件():
    result = _node("""
import { createRequestScope } from './src/utils/requestScope.js';
const scope = createRequestScope();
const oldToken = scope.begin();
const newToken = scope.begin();
const writes = [];
if (scope.isCurrent(oldToken)) writes.push('old');
if (scope.isCurrent(newToken)) writes.push('new');
scope.invalidate();
if (scope.isCurrent(newToken)) writes.push('stale');
console.log(JSON.stringify(writes));
""")
    assert result == ["new"]


def test_草稿快照识别真实修改且忽略对象键顺序():
    result = _node("""
import { snapshot, isDirtySnapshot } from './src/utils/dirtyDraft.js';
const saved = snapshot({ items: [{ ingredient: '猪里脊', weight_g: 150 }], steps: [] });
console.log(JSON.stringify({
  reordered: isDirtySnapshot({ steps: [], items: [{ weight_g: 150, ingredient: '猪里脊' }] }, saved),
  changed: isDirtySnapshot({ items: [{ ingredient: '猪里脊', weight_g: 180 }], steps: [] }, saved),
  addedStep: isDirtySnapshot({ items: [{ ingredient: '猪里脊', weight_g: 150 }], steps: [{ title: '切配' }] }, saved),
}));
""")
    assert result == {"reordered": False, "changed": True, "addedStep": True}


def test_关键表单名称触摸尺寸与真实交接口径():
    views = ROOT / "web/src/views"
    recipes = (views / "RecipesView.vue").read_text(encoding="utf-8")
    credential = (views / "ComplianceCredentialView.vue").read_text(encoding="utf-8")
    control_editor = (ROOT / "web/src/components/control/ControlParamsEditor.vue").read_text(encoding="utf-8")
    ai = (views / "AiView.vue").read_text(encoding="utf-8")
    tickets = (views / "TicketsView.vue").read_text(encoding="utf-8")
    finance = (views / "FinanceView.vue").read_text(encoding="utf-8")
    environment = (views / "EnvironmentView.vue").read_text(encoding="utf-8")
    app = (ROOT / "web/src/App.vue").read_text(encoding="utf-8")
    assert 'aria-label="选择检查日期"' in credential
    # 加速因子与阈值编辑随「参数编辑」搬到 ControlParamsEditor，口径不变
    assert 'for="demo-scale-custom"' in control_editor
    assert ':aria-label="`规则 ${rule.id} 下限`"' in control_editor
    assert "min-width: 32px; min-height: 32px" in recipes
    assert "gap: 8px" in recipes
    assert "color: var(--ok-ink)" in ai
    assert "此指引不创建任务、不发送通知、不写审计" in ai
    assert "页面未找到" in app and "notFound" in app
    assert '<div v-if="needsHuman" class="confirm">' in ai
    assert 'v-if="needsHuman && !handoff"' not in ai
    assert "loaded.value ? tickets.value.length : null" in tickets
    assert 'v-else-if="!stale && !displayRows.length"' in tickets
    assert finance.count("canShowEmpty &&") >= 5
    assert 'state="error" title="环境数据加载失败" :hint="error"' in environment


def test_响应体停滞也受统一超时控制():
    result = _node("""
globalThis.sessionStorage = { getItem() { return ''; }, setItem() {}, removeItem() {} };
const realTimeout = globalThis.setTimeout;
globalThis.setTimeout = (fn) => realTimeout(fn, 10);
globalThis.fetch = async (_url, options) => ({
  status: 200,
  text: () => new Promise((_resolve, reject) => {
    options.signal.addEventListener('abort', () => reject(new DOMException('aborted', 'AbortError')));
  }),
});
const { request } = await import('./src/api/client.js');
try {
  await request('GET', '/api/finance/overview');
  console.log(JSON.stringify({ok:false}));
} catch (err) {
  console.log(JSON.stringify({ok:true, status:err.status, message:err.message}));
}
""")
    assert result["ok"] is True
    assert result["status"] == 0
    assert "请求超时" in result["message"]


def test_合规凭证失效scope最终清busy且旧日报批次不落状态():
    result = _node(_VUE_SETUP_HELPER + r"""
const reportReq = deferred();
const dossierReq = deferred();
const toasts = [];
const api = {
  get(url) {
    if (url.startsWith('/api/compliance/report?')) return reportReq.promise;
    if (url.startsWith('/api/compliance/dossier?')) return dossierReq.promise;
    if (url.startsWith('/api/compliance/checklist?')) {
      return Promise.resolve({ date: '2026-11-27', items: [], overall: 'pass', summary: {} });
    }
    if (url === '/api/compliance/runs') {
      return Promise.resolve({ runs: [], provider: {}, snapshots: [], journal: {} });
    }
    if (url === '/api/batches') return Promise.resolve({ batches: [{ id: 1, batch_no: 'B1' }] });
    throw new Error('未预期的合规请求 ' + url);
  },
};
const vm = loadSetup('./src/views/ComplianceCredentialView.vue', {
  computed, onMounted: noop, ref, api, can: () => true, whoami: () => ({ name: 'tester' }),
  toastError: (err) => toasts.push(['error', err.message]),
  toastOk: (message) => toasts.push(['ok', message]), createRequestScope,
}, 'date,batchId,check,report,dossier,busy,printReady,makeReport,loadDossier,changeDate,changeBatch');

vm.date.value = '2026-11-26';
const pendingReport = vm.makeReport();
vm.date.value = '2026-11-27';
vm.changeDate();
await flush();
reportReq.resolve({ date: '2026-11-26', title: '旧日报' });
await pendingReport;
const afterReport = { busy: vm.busy.value, report: vm.report.value, checkDate: vm.check.value?.date };

vm.batchId.value = '1';
const pendingDossier = vm.loadDossier();
vm.batchId.value = '2';
vm.changeBatch();
dossierReq.resolve({ batch: { id: 1, batch_no: '旧批次' } });
await pendingDossier;
console.log(JSON.stringify({
  afterReport,
  printReady: vm.printReady.value,
  afterDossier: { busy: vm.busy.value, dossier: vm.dossier.value },
  toasts,
}));
""")
    assert result["afterReport"] == {"busy": False, "report": None, "checkDate": "2026-11-27"}
    assert result["afterDossier"] == {"busy": False, "dossier": None}
    assert result["printReady"] is True
    assert result["toasts"] == []


def test_控制参数乱序回包不能把新阈值覆盖为旧值():
    result = _node(_VUE_SETUP_HELPER + r"""
const paramRequests = [];
const toasts = [];
const api = {
  get(url) {
    if (url === '/api/params') {
      const request = deferred();
      paramRequests.push(request);
      return request.promise;
    }
    if (url === '/api/meta') return Promise.resolve({ actions: [], metrics: [] });
    if (url.startsWith('/api/audit')) return Promise.resolve({ entries: [] });
    throw new Error('未预期的控制请求 ' + url);
  },
};
const vm = loadSetup('./src/views/ControlView.vue', {
  computed, onMounted: noop, onBeforeUnmount: noop, ref, reactive: (value) => value, watch: noop,
  api, can: () => true, channels: ref([]), live: { overview: null },
  refresh: () => Promise.resolve(),
  toastError: (err) => toasts.push(err.message),
  toastOk: (message) => toasts.push(message),
  toastWarn: (message) => toasts.push(message),
  fmtDateTime: (value) => value, fmtInt: (value) => value, CHANNEL_STATE: {},
  snapshot: (value) => JSON.stringify(value), registerDirtyGuard: () => () => {},
  createRequestScope,
}, 'rows,loading,load');
const oldRequest = vm.load();
const newRequest = vm.load();
paramRequests[1].resolve({ rules: [{ id: 'r1', lower_bound: 30 }] });
await newRequest;
paramRequests[0].resolve({ rules: [{ id: 'r1', lower_bound: 10 }] });
await oldRequest;
console.log(JSON.stringify({ lower: vm.rows.value[0].lower_bound,
  loading: vm.loading.value, toasts }));
""")
    assert result == {"lower": 30, "loading": False, "toasts": []}


def test_重启未知确认必须填处置详情并使用会话身份接口():
    result = _node(_VUE_SETUP_HELPER + r"""
const calls = [];
const toasts = [];
const api = {
  get(url) {
    if (url.startsWith('/api/audit')) return Promise.resolve({ entries: [] });
    throw new Error('未预期的控制读取 ' + url);
  },
  post(url, body) {
    calls.push({ url, body });
    return Promise.resolve({ state: 'releasing', sources: {} });
  },
};
const vm = loadSetup('./src/views/ControlView.vue', {
  computed, onMounted: noop, onBeforeUnmount: noop, ref, reactive: (value) => value, watch: noop,
  api, can: () => true, channels: ref([]), live: { overview: null },
  refresh: () => Promise.resolve(),
  toastError: (err) => toasts.push(['error', err.message]),
  toastOk: (message) => toasts.push(['ok', message]),
  toastWarn: (message) => toasts.push(['warn', message]),
  fmtDateTime: (value) => value, fmtInt: (value) => value, CHANNEL_STATE: {},
  snapshot: (value) => JSON.stringify(value), registerDirtyGuard: () => () => {},
  createRequestScope,
}, 'pending,restartDetail,busy,askRestartAcknowledgement,runChannelAction');
vm.askRestartAcknowledgement('CH1');
await vm.runChannelAction({ typed: 'CH1' });
vm.restartDetail.value = '现场确认无泄漏，已复测阀位';
await vm.runChannelAction({ typed: 'CH1' });
console.log(JSON.stringify({ calls, toasts, pending: vm.pending.value, busy: vm.busy.value,
  detail: vm.restartDetail.value }));
""")
    assert result["calls"] == [{
        "url": "/api/channels/CH1/restart-unknown/acknowledge",
        "body": {"event_detail": "现场确认无泄漏，已复测阀位"},
    }]
    assert result["toasts"][0] == ["warn", "请填写现场核查与处置详情"]
    assert result["pending"] is None and result["busy"] == ""
    assert result["detail"] == ""


def test_重启确认提交成功后刷新失败只提示不报错():
    result = _node(_VUE_SETUP_HELPER + r"""
const toasts = [];
const api = {
  get(url) {
    if (url.startsWith('/api/audit')) return Promise.resolve({ entries: [] });
    throw new Error('未预期的控制读取 ' + url);
  },
  post() { return Promise.resolve({ state: 'releasing', sources: {} }); },
};
const vm = loadSetup('./src/views/ControlView.vue', {
  computed, onMounted: noop, onBeforeUnmount: noop, ref, reactive: (value) => value, watch: noop,
  api, can: () => true, channels: ref([]), live: { overview: null },
  refresh: () => Promise.reject(new Error('refresh failed')),
  toastError: (err) => toasts.push(['error', err.message]),
  toastOk: (message) => toasts.push(['ok', message]),
  toastWarn: (message) => toasts.push(['warn', message]),
  fmtDateTime: (value) => value, fmtInt: (value) => value, CHANNEL_STATE: {},
  snapshot: (value) => JSON.stringify(value), registerDirtyGuard: () => () => {},
  createRequestScope,
}, 'pending,restartDetail,busy,askRestartAcknowledgement,runChannelAction');
vm.askRestartAcknowledgement('CH1');
vm.restartDetail.value = '现场确认无泄漏';
await vm.runChannelAction({ typed: 'CH1' });
console.log(JSON.stringify({ toasts, pending: vm.pending.value, busy: vm.busy.value,
  detail: vm.restartDetail.value }));
""")
    assert result["pending"] is None and result["busy"] == "" and result["detail"] == ""
    assert [row[0] for row in result["toasts"]] == ["ok", "warn"]
    assert "刷新失败" in result["toasts"][1][1]


def test_控制页忙碌期间收到倍率变化会在结束后重载():
    result = _node(_VUE_SETUP_HELPER + r"""
const watchers = [];
let paramLoads = 0;
const api = {
  get(url) {
    if (url === '/api/params') { paramLoads += 1; return Promise.resolve({ rules: [] }); }
    if (url === '/api/meta') return Promise.resolve({ actions: [], metrics: [] });
    if (url.startsWith('/api/audit')) return Promise.resolve({ entries: [] });
    throw new Error('未预期的控制读取 ' + url);
  },
};
const live = { overview: null };
const vm = loadSetup('./src/views/ControlView.vue', {
  computed, onMounted: noop, onBeforeUnmount: noop, ref, reactive: (value) => value,
  watch: (getter, callback) => watchers.push({ getter, callback }),
  api, can: () => true, channels: ref([]), live,
  refresh: () => Promise.resolve(),
  toastError: () => {}, toastOk: () => {}, toastWarn: () => {},
  fmtDateTime: (value) => value, fmtInt: (value) => value, CHANNEL_STATE: {},
  snapshot: (value) => JSON.stringify(value), registerDirtyGuard: () => () => {},
  createRequestScope,
}, 'params,busy');
vm.params.value = {};
vm.busy.value = 'save';
live.overview = { time_scale: 2 };
watchers[0].callback(2);
const duringBusy = paramLoads;
vm.busy.value = '';
watchers[1].callback('');
await flush();
console.log(JSON.stringify({ duringBusy, afterBusy: paramLoads }));
""")
    assert result == {"duringBusy": 0, "afterBusy": 1}


def test_财务日报失效scope最终清busy且旧日报不渲染():
    result = _node(_VUE_SETUP_HELPER + r"""
const reportReq = deferred();
const toasts = [];
const api = {
  get(url) {
    if (url.startsWith('/api/finance/report?')) return reportReq.promise;
    if (url.startsWith('/api/finance/overview?')) {
      return Promise.resolve({ from: '2026-11-24', to: '2026-11-26', trend: [], dishes: [] });
    }
    if (url.startsWith('/api/finance/entries?')) return Promise.resolve({ entries: [] });
    if (url === '/api/finance/dishes') return Promise.resolve({ dishes: [] });
    if (url.startsWith('/api/finance/overhead?')) return Promise.resolve({ date: '2026-11-26' });
    if (url.startsWith('/api/finance/ai-runs?')) return Promise.resolve({ runs: [] });
    throw new Error('未预期的财务请求 ' + url);
  },
};
const vm = loadSetup('./src/views/FinanceView.vue', {
  computed, onMounted: noop, ref, api, can: () => true,
  toastError: (err) => toasts.push(['error', err.message]),
  toastOk: (message) => toasts.push(['ok', message]),
  toastWarn: (message) => toasts.push(['warn', message]),
  fmtDateTime: (value) => value, createRequestScope,
}, 'end,overview,report,busy,reportBusy,stale,loading,canShowEmpty,buildReport,setRange');

vm.end.value = '2026-11-26';
vm.overview.value = { to: '2026-11-26' };
const pending = vm.buildReport();
vm.setRange(30);
await flush();
reportReq.resolve({ date: '2026-11-26', title: '旧日报' });
await pending;
vm.stale.value = true;
console.log(JSON.stringify({
  busy: vm.busy.value,
  reportBusy: vm.reportBusy.value,
  canShowEmpty: vm.canShowEmpty.value,
  report: vm.report.value,
  overviewTo: vm.overview.value?.to,
  toasts,
}));
""")
    assert result["busy"] is False
    assert result["reportBusy"] is False
    assert result["canShowEmpty"] is False
    assert result["report"] is None
    assert result["overviewTo"] == "2026-11-26"
    assert result["toasts"] == []


def test_AI场景反向解析时旧响应旧错误不能覆盖新场景():
    result = _node(_VUE_SETUP_HELPER + r"""
const requests = { anomaly_explain: deferred(), dispatch_hint: deferred() };
const toasts = [];
const api = {
  post(url, body) {
    if (url === '/api/ai/frontline') return requests[body.scenario].promise;
    throw new Error('未预期的 AI 请求 ' + url);
  },
  get() { throw new Error('本测试不应触发 GET'); },
};
const vm = loadSetup('./src/views/AiView.vue', {
  computed, onMounted: noop, onUnmounted: noop, ref, api, can: () => true,
  toastError: (err) => toasts.push(['error', err.message]),
  toastOk: (message) => toasts.push(['ok', message]), createRequestScope,
  setInterval: () => 1, clearInterval: noop,
}, 'scene,receipt,busy,loadFrontline');

vm.scene.value = 'anomaly_explain';
const oldRequest = vm.loadFrontline();
vm.scene.value = 'dispatch_hint';
const newRequest = vm.loadFrontline();
requests.dispatch_hint.resolve({ frontline: { window_sec: 22 }, evidence: [] });
await newRequest;
requests.anomaly_explain.reject(new Error('旧场景错误'));
await oldRequest;
console.log(JSON.stringify({
  scene: vm.scene.value,
  window: vm.receipt.value?.frontline?.window_sec,
  busy: vm.busy.value,
  toasts,
}));
""")
    assert result == {"scene": "dispatch_hint", "window": 22, "busy": False, "toasts": []}


def test_订单筛选与实时刷新反向解析时旧响应旧错误不能覆盖新状态():
    result = _node(_VUE_SETUP_HELPER + r"""
const batches = [];
const toasts = [];
const api = {
  get(url) {
    const request = deferred();
    batches.push({ url, request });
    return request.promise;
  },
  post() { throw new Error('本测试不应触发 POST'); },
};
const vm = loadSetup('./src/views/OrdersView.vue', {
  computed, onMounted: noop, onBeforeUnmount: noop, ref, api, can: () => true,
  live: { overview: { environment: { demo_enabled: false } } },
  toastError: (err) => toasts.push(['error', err.message]),
  toastOk: (message) => toasts.push(['ok', message]),
  toastWarn: (message) => toasts.push(['warn', message]),
  useLiveRefresh: noop, createRequestScope,
  ITEM_STATE: {}, ORDER_STATE: {}, describe: () => ({ label: '', tone: '' }),
  fmtCountdown: () => '', fmtDateTime: (value) => value, fmtTime: (value) => value,
}, 'orders,filter,loading,load,changeFilter');

const oldLoad = vm.load();
const newLoad = vm.changeFilter('all');
function resolveBatch(batch, id) {
  batch.find((row) => row.url === '/api/orders').request.resolve({
    orders: [{ id, state: 'open', items: [] }],
  });
  batch.find((row) => row.url === '/api/dishes').request.resolve({ dishes: [] });
  batch.find((row) => row.url === '/api/stations').request.resolve({ stations: [] });
}
resolveBatch(batches.slice(3, 6), 2);
await newLoad;
for (const row of batches.slice(0, 3)) {
  if (row.url === '/api/orders') row.request.reject(new Error('旧刷新错误'));
  else row.request.resolve({});
}
await oldLoad;
console.log(JSON.stringify({
  filter: vm.filter.value,
  orderId: vm.orders.value[0]?.id,
  loading: vm.loading.value,
  toasts,
}));
""")
    assert result == {"filter": "all", "orderId": 2, "loading": False, "toasts": []}


def test_订单首次失败显示错误且刷新失败保留旧数据并标过期():
    result = _node(_VUE_SETUP_HELPER + r"""
let mode = 'fail';
const toasts = [];
const api = {
  get(url) {
    if (mode === 'fail') return Promise.reject(new Error('订单服务离线'));
    if (url === '/api/orders') {
      return Promise.resolve({ orders: mode === 'empty' ? [] : [{ id: 7, state: 'open', items: [] }] });
    }
    if (url === '/api/dishes') return Promise.resolve({ dishes: [] });
    if (url === '/api/stations') return Promise.resolve({ stations: [] });
    throw new Error('未预期订单请求 ' + url);
  },
};
const vm = loadSetup('./src/views/OrdersView.vue', {
  computed, ref, api, can: () => true, onMounted: noop, onBeforeUnmount: noop,
  live: { overview: { environment: { demo_enabled: false } } },
  toastError: (err) => toasts.push(err.message), toastOk: noop, toastWarn: noop,
  useLiveRefresh: noop, createRequestScope,
  ITEM_STATE: {}, ORDER_STATE: {}, describe: () => ({ label: '', tone: '' }),
  fmtCountdown: () => '', fmtDateTime: (value) => value, fmtTime: (value) => value,
}, 'orders,loaded,error,stale,loading,load');
await vm.load();
const firstFailure = { loaded: vm.loaded.value, stale: vm.stale.value,
  error: vm.error.value, count: vm.orders.value.length };
mode = 'success';
await vm.load();
const succeeded = { loaded: vm.loaded.value, stale: vm.stale.value,
  error: vm.error.value, id: vm.orders.value[0]?.id };
mode = 'fail';
await vm.load();
const staleFailure = { loaded: vm.loaded.value, stale: vm.stale.value,
  error: vm.error.value, id: vm.orders.value[0]?.id, loading: vm.loading.value };
mode = 'empty';
await vm.load();
const recovered = { loaded: vm.loaded.value, stale: vm.stale.value,
  error: vm.error.value, count: vm.orders.value.length };
console.log(JSON.stringify({ firstFailure, succeeded, staleFailure, recovered, toasts }));
""")
    assert result == {
        "firstFailure": {"loaded": False, "stale": False, "error": "订单服务离线", "count": 0},
        "succeeded": {"loaded": True, "stale": False, "error": "", "id": 7},
        "staleFailure": {"loaded": True, "stale": True, "error": "订单服务离线", "id": 7,
                         "loading": False},
        "recovered": {"loaded": True, "stale": False, "error": "", "count": 0},
        "toasts": ["订单服务离线", "订单服务离线"],
    }
    orders = (ROOT / "web/src/views/OrdersView.vue").read_text(encoding="utf-8")
    assert 'v-else-if="error && !loaded" state="error" title="订单加载失败"' in orders
    assert 'v-else-if="!loading && !stale && !shown.length"' in orders
    assert '<strong>订单数据已过期</strong>' in orders


def test_KPI轮询单飞且卸载后旧成功失败与finally不落状态():
    result = _node(_VUE_SETUP_HELPER + r"""
const requests = [];
const toasts = [];
const unmounts = [];
const api = { get() { const request = deferred(); requests.push(request); return request.promise; } };
const vm = loadSetup('./src/views/KpiView.vue', {
  computed, ref, watch: noop, api, can: () => true,
  live: { overview: null, events: [], error: '', connection: 'idle' },
  channels: { value: [] }, telemetry: { value: [] }, trippedGuards: { value: [] },
  onMounted: noop, onBeforeUnmount: (fn) => unmounts.push(fn),
  setInterval: () => 1, clearInterval: noop, refresh: () => Promise.resolve(),
  toastError: (err) => toasts.push(err.message), toastOk: noop,
  chartTheme: noop, hexA: noop, fmt: noop, fmtDuration: noop, fmtInt: noop,
  fmtTime: noop, fmtAgo: noop, DASH: '—', CHANNEL_STATE: {}, describe: noop, createRequestScope,
}, 'kpi,loading,load');
const first = vm.load();
const overlapped = vm.load();
requests[0].resolve({ marker: 'old' });
await first;
const second = vm.load();
unmounts[0]();
requests[1].resolve({ marker: 'after-unmount' });
await second;
console.log(JSON.stringify({ calls: requests.length, kpi: vm.kpi.value, loading: vm.loading.value, toasts }));
""")
    assert result == {"calls": 2, "kpi": {"marker": "old"},
                      "loading": True, "toasts": []}


def test_环境轮询单飞且切换档位与卸载后忽略过期响应():
    result = _node(_VUE_SETUP_HELPER + r"""
const batches = [];
const toasts = [];
const unmounts = [];
const api = {
  get(url) {
    const request = deferred();
    batches.push({ url, request });
    return request.promise;
  },
};
const vm = loadSetup('./src/views/EnvironmentView.vue', {
  computed, ref, api, onMounted: noop, onBeforeUnmount: (fn) => unmounts.push(fn),
  live: { overview: null }, telemetry: ref([]), trippedGuards: ref([]),
  ChartPanel: {}, Icon: {}, StateBlock: {},
  chartTheme: noop, hexA: noop, lineSeries: noop,
  METRIC_GROUP: {}, fmt: noop, fmtTime: noop, CHANNEL_STATE: {}, describe: noop,
  toastError: (err) => toasts.push(err.message), createRequestScope,
  setInterval: () => 1, clearInterval: noop,
}, 'series,params,interlock,loaded,loading,error,points,load,reload');
function resolveBatch(batch, marker) {
  batch.find((row) => row.url.startsWith('/api/telemetry')).request.resolve({ series: { t: [{ ts: 1, v: marker }] } });
  batch.find((row) => row.url === '/api/params').request.resolve({ marker });
  batch.find((row) => row.url === '/api/interlock').request.resolve({ marker });
  // 数据源开关上线后，load 批次多一个 /api/demo/sampling（2026-12-06）
  batch.find((row) => row.url === '/api/demo/sampling').request.resolve({ mode: 'mqtt', marker });
}
const first = vm.load();
const overlapped = vm.load();
const firstBatchSize = batches.length;
resolveBatch(batches.slice(0, 4), 'first');
await first;
await overlapped;

const stale = vm.load();
vm.points.value = 600;
const switched = vm.reload();
resolveBatch(batches.slice(4, 8), 'stale');
await stale;
await flush();
const switchedUrl = batches[8]?.url;
resolveBatch(batches.slice(8, 12), 'fresh');
await switched;
await flush();
const afterSwitch = { marker: vm.series.value.t[0].v, loading: vm.loading.value };

const afterUnmount = vm.load();
unmounts[0]();
resolveBatch(batches.slice(12, 16), 'after-unmount');
await afterUnmount;
console.log(JSON.stringify({ firstBatchSize, switchedUrl, afterSwitch,
  marker: vm.series.value.t[0].v, error: vm.error.value, toasts }));
""")
    assert result == {
        "firstBatchSize": 4,
        "switchedUrl": "/api/telemetry?points=600",
        "afterSwitch": {"marker": "fresh", "loading": False},
        "marker": "fresh",
        "error": "",
        "toasts": [],
    }


def test_配方保存回包不覆盖保存期间的新编辑且操作互斥():
    result = _node(_VUE_SETUP_HELPER + r"""
const post = deferred();
let gets = 0;
let posts = 0;
const api = {
  async get() {
    gets += 1;
    return { recipes: [{ dish_id: 1, dish: '测试菜', recipe: { version: 1,
      items: [{ ingredient: '猪肉', weight_g: 150, tolerance_pct: 5 }], steps: [] } }] };
  },
  post() { posts += 1; return post.promise; },
};
const vm = loadSetup('./src/views/RecipesView.vue', {
  computed, ref, api, can: () => true, onMounted: noop, onBeforeUnmount: noop,
  snapshot, registerDirtyGuard: () => noop, createRequestScope,
  toastError: (err) => { throw err; }, toastOk: noop, fmt: noop,
}, 'draft,saving,dirty,load,saveVersion,addItem');
await vm.load();
vm.draft.value.items[0].weight_g = 160;
const pending = vm.saveVersion();
vm.addItem();
const lockedCount = vm.draft.value.items.length;
const secondSave = vm.saveVersion();
post.resolve({ version: 2, items: 1, steps: 0 });
vm.draft.value.items[0].weight_g = 170;
await pending;
await secondSave;
console.log(JSON.stringify({ gets, posts, lockedCount, weight: vm.draft.value.items[0].weight_g,
  saving: vm.saving.value, dirty: vm.dirty.value }));
""")
    assert result == {"gets": 2, "posts": 1, "lockedCount": 1, "weight": 170,
                      "saving": False, "dirty": True}


def test_配方延迟GET不覆盖草稿且保存作废旧代次并合并新版本():
    result = _node(_VUE_SETUP_HELPER + r"""
const initial = { recipes: [{ dish_id: 1, dish: '测试菜', recipe: { version: 1,
  items: [{ id: 1, ingredient: '猪肉', weight_g: 150, tolerance_pct: 5,
    sort_no: 1, min_g: 142.5, max_g: 157.5 }], steps: [] } }] };
const gets = [];
const post = deferred();
let posts = 0;
const api = {
  get() { const request = deferred(); gets.push(request); return request.promise; },
  post() { posts += 1; return post.promise; },
};
const vm = loadSetup('./src/views/RecipesView.vue', {
  computed, ref, api, can: () => true, onMounted: noop, onBeforeUnmount: noop,
  snapshot, registerDirtyGuard: () => noop, createRequestScope,
  toastError: (err) => { throw err; }, toastOk: noop, fmt: noop,
}, 'draft,saving,dirty,current,load,saveVersion');

const first = vm.load();
gets[0].resolve(initial);
await first;
const dirtyLoad = vm.load();
vm.draft.value.items[0].weight_g = 160;
gets[1].resolve(initial);
await dirtyLoad;
const afterDirtyLoad = vm.draft.value.items[0].weight_g;

vm.draft.value.items[0].weight_g = 150;
const oldLoad = vm.load();
vm.draft.value.items[0].weight_g = 160;
const saving = vm.saveVersion();
gets[2].resolve(initial);
await oldLoad;
const afterOldSaveGet = { weight: vm.draft.value.items[0].weight_g, saving: vm.saving.value };
post.resolve({ version: 2, items: 1, steps: 0 });
await flush();
vm.draft.value.items[0].weight_g = 170;
gets[3].resolve({ recipes: [{ dish_id: 1, dish: '测试菜', recipe: { version: 2,
  items: [{ id: 2, ingredient: '猪肉', weight_g: 160, tolerance_pct: 5,
    sort_no: 1, min_g: 152, max_g: 168 }], steps: [] } }] });
await saving;
console.log(JSON.stringify({ afterDirtyLoad, afterOldSaveGet, posts,
  weight: vm.draft.value.items[0].weight_g, version: vm.current.value.recipe.version,
  saving: vm.saving.value, dirty: vm.dirty.value }));
""")
    assert result == {"afterDirtyLoad": 160,
                      "afterOldSaveGet": {"weight": 160, "saving": True},
                      "posts": 1, "weight": 170, "version": 2,
                      "saving": False, "dirty": True}


def test_配方保存合并服务端字段且未提交空行不误标脏():
    result = _node(_VUE_SETUP_HELPER + r"""
const gets = [];
const post = deferred();
const api = {
  get() { const request = deferred(); gets.push(request); return request.promise; },
  post() { return post.promise; },
};
const vm = loadSetup('./src/views/RecipesView.vue', {
  computed, ref, api, can: () => true, onMounted: noop, onBeforeUnmount: noop,
  snapshot, registerDirtyGuard: () => noop, createRequestScope,
  toastError: (err) => { throw err; }, toastOk: noop, fmt: noop,
}, 'draft,dirty,saving,load,saveVersion,addItem');
const first = vm.load();
gets[0].resolve({ recipes: [{ dish_id: 1, dish: '测试菜', recipe: { version: 1,
  items: [{ id: 1, ingredient: '猪肉', weight_g: 150, tolerance_pct: 5, sort_no: 1 }],
  steps: [] } }] });
await first;
vm.draft.value.items[0].ingredient = ' 猪肉 ';
vm.addItem();
const saving = vm.saveVersion();
post.resolve({ version: 2, items: 1, steps: 0 });
await flush();
gets[1].resolve({ recipes: [{ dish_id: 1, dish: '测试菜', recipe: { version: 2,
  items: [{ id: 2, ingredient: '猪肉', weight_g: 150, tolerance_pct: 5, sort_no: 1 }],
  steps: [] } }] });
await saving;
console.log(JSON.stringify({ count: vm.draft.value.items.length,
  serverId: vm.draft.value.items[0].id, ingredient: vm.draft.value.items[0].ingredient,
  blankIngredient: vm.draft.value.items[1].ingredient,
  dirty: vm.dirty.value, saving: vm.saving.value }));
""")
    assert result == {"count": 2, "serverId": 2, "ingredient": "猪肉",
                      "blankIngredient": "", "dirty": False, "saving": False}


def test_配方保存成功后刷新失败仍推进版本基线且不诱导重复POST():
    result = _node(_VUE_SETUP_HELPER + r"""
const initial = { recipes: [{ dish_id: 1, dish: '测试菜', dish_code: 'T1', versions: [],
  recipe: { id: 1, version: 1, name: '测试菜', items: [
    { id: 10, ingredient: '猪肉', weight_g: 150, tolerance_pct: 5, sort_no: 1, min_g: 142.5, max_g: 157.5 }
  ], steps: [], ccp_count: 0 } }] };
const post = deferred();
const readback = deferred();
const toasts = [];
let gets = 0;
let posts = 0;
const api = {
  get() { gets += 1; return gets === 1 ? Promise.resolve(initial) : readback.promise; },
  post() { posts += 1; return post.promise; },
};
const vm = loadSetup('./src/views/RecipesView.vue', {
  computed, ref, api, can: () => true, onMounted: noop, onBeforeUnmount: noop,
  snapshot, registerDirtyGuard: () => noop, createRequestScope,
  toastError: (err) => toasts.push(['error', err.message]),
  toastOk: (message) => toasts.push(['ok', message]),
  toastWarn: (message) => toasts.push(['warn', message]), fmt: noop,
}, 'current,draft,dirty,saving,nextVersion,load,saveVersion');
await vm.load();
vm.draft.value.items[0].weight_g = 160;
const pending = vm.saveVersion();
post.resolve({ recipe_id: 2, version: 2, items: 1, steps: 0 });
await flush();
readback.reject(new Error('readback failed'));
await pending;
await vm.saveVersion();
console.log(JSON.stringify({ gets, posts, version: vm.current.value.recipe.version,
  weight: vm.draft.value.items[0].weight_g, dirty: vm.dirty.value,
  saving: vm.saving.value, nextVersion: vm.nextVersion.value, toasts }));
""")
    assert result == {
        "gets": 2,
        "posts": 1,
        "version": 2,
        "weight": 160,
        "dirty": False,
        "saving": False,
        "nextVersion": 3,
        "toasts": [
            ["ok", "已保存为 v2：1 条配料 / 0 道工序"],
            ["warn", "配方已保存，但刷新失败；当前显示本次保存内容，请稍后手动刷新。"],
        ],
    }


def test_实时overview单飞期间补齐刷新且停止后旧请求不回写():
    result = _node(_VUE_SETUP_HELPER + r"""
const file = fs.readFileSync('./src/stores/live.js', 'utf8')
  .replace(/^import\s+[\s\S]*?\s+from\s+['"][^'"]+['"];?[ \t]*$/gm, '')
  .replace(/^export\s+/gm, '');
const requests = [];
const timers = [];
let handlers = null;
const api = { get() { const request = deferred(); requests.push(request); return request.promise; } };
const createStream = (options) => {
  handlers = options;
  return { start: noop, stop: noop };
};
const reactive = (value) => value;
const run = new Function('computed', 'reactive', 'api', 'createStream', 'setTimeout', 'clearTimeout',
  file + '\nreturn { live, refresh, startLive, stopLive, trippedGuards };');
const store = run(computed, reactive, api, createStream,
  (fn) => { timers.push(fn); return timers.length; }, noop);
store.startLive();
handlers.onEvent({ kind: 'guard', seq: 1 });
timers.shift()();
requests[0].resolve({ snapshot: 'old', guards: { tripped: ['guard:gas_surge'] }, recent_events: [] });
await flush();
const callsAfterQueue = requests.length;
requests[1].resolve({ snapshot: 'new', guards: { tripped: [] }, recent_events: [] });
await flush();
const trippedAfterQueue = store.trippedGuards.value;

const stoppedRefresh = store.refresh();
handlers.onEvent({ kind: 'guard', seq: 2 });
timers.shift()();
store.stopLive();
requests[2].resolve({ snapshot: 'after-stop', guards: { tripped: ['guard:gas_surge'] } });
await stoppedRefresh;
await flush();
console.log(JSON.stringify({ callsAfterQueue, trippedAfterQueue,
  callsAfterStop: requests.length, overviewAfterStop: store.live.overview,
  connection: store.live.connection }));
""")
    assert result == {"callsAfterQueue": 2, "trippedAfterQueue": [],
                      "callsAfterStop": 3, "overviewAfterStop": None,
                      "connection": "closed"}


def test_控制参数保存仅合并提交字段并保留新编辑与加速草稿():
    result = _node(_VUE_SETUP_HELPER + r"""
const put = deferred();
const refresh = deferred();
let gets = 0;
const rule = { id: 'r1', lower_bound: 10, upper_bound: 15, duration_sec: 2,
  window_sec: 5, level: 1, enabled: 1 };
const api = {
  get(url) {
    if (url === '/api/meta') return Promise.resolve({ metrics: [], actions: [] });
    if (url === '/api/audit?limit=12') return Promise.resolve({ entries: [] });
    gets += 1;
    return gets === 1 ? Promise.resolve({ rules: [rule], demo_map: { time_scale: 1 } }) : refresh.promise;
  },
  put() { return put.promise; },
  post() { throw new Error('本测试不应触发 POST'); },
};
const vm = loadSetup('./src/views/ControlView.vue', {
  computed, reactive: (value) => value, ref, api, can: () => true,
  onMounted: noop, onBeforeUnmount: noop, watch: noop,
  snapshot, registerDirtyGuard: () => noop, createRequestScope,
  live: { overview: {} }, channels: { value: [] }, refresh: () => Promise.resolve(),
  toastError: (err) => { throw err; }, toastOk: noop, toastWarn: noop,
  fmtDateTime: noop, fmtInt: noop, CHANNEL_STATE: {},
}, 'rows,scaleDraft,dirtyDraft,loading,load,saveParams');
await vm.load();
vm.rows.value[0].lower_bound = 20;
vm.scaleDraft.value = 10;
const pending = vm.saveParams();
vm.rows.value[0].upper_bound = 30;
put.resolve({ changed: { r1: 1 } });
await flush();
refresh.resolve({ rules: [{ ...rule, lower_bound: 20 }], demo_map: { time_scale: 1 } });
await pending;
console.log(JSON.stringify({ lower: vm.rows.value[0].lower_bound, upper: vm.rows.value[0].upper_bound,
  scale: vm.scaleDraft.value, dirty: vm.dirtyDraft.value, loading: vm.loading.value }));
""")
    assert result == {"lower": 20, "upper": 30, "scale": 10, "dirty": True, "loading": False}


def test_工单首次失败不显示零计数且陈旧数据不显示空态():
    result = _node(_VUE_SETUP_HELPER + r"""
const api = { get() { return Promise.reject(new Error('离线上工单失败')); } };
const vm = loadSetup('./src/views/TicketsView.vue', {
  computed, ref, api, can: () => true, onMounted: noop, useLiveRefresh: noop,
  toastError: noop, toastOk: noop, toastWarn: noop, createRequestScope,
  TICKET_STATE: {}, describe: noop, fmtDuration: noop,
}, 'loaded,stale,error,openCount,totalCount,overdueCount,load');
await vm.load();
console.log(JSON.stringify({ loaded: vm.loaded.value, stale: vm.stale.value,
  counts: [vm.openCount.value, vm.totalCount.value, vm.overdueCount.value], error: vm.error.value }));
""")
    assert result == {"loaded": False, "stale": False, "counts": [None, None, None],
                      "error": "离线上工单失败"}


def test_统一离开守卫取消时保留草稿且注销后不再拦截():
    result = _node(r"""
import { registerDirtyGuard, hasDirtyDraft, confirmDirtyLeave } from './src/utils/dirtyDraft.js';
let dirty = true;
let answer = false;
globalThis.window = { confirm() { return answer; } };
const unregister = registerDirtyGuard(() => dirty, '配方未保存');
const cancelled = { allowed: confirmDirtyLeave(), dirty };
answer = true;
const accepted = confirmDirtyLeave();
unregister();
dirty = false;
console.log(JSON.stringify({ cancelled, accepted, hasDirty: hasDirtyDraft() }));
""")
    assert result == {"cancelled": {"allowed": False, "dirty": True},
                      "accepted": True, "hasDirty": False}


def test_注销先过同一dirty守卫且取消时不停止实时流():
    result = _node(_VUE_SETUP_HELPER + r"""
let allowed = false;
const stops = [];
const logouts = [];
globalThis.window = { location: { hash: '#/kpi', search: '', hostname: 'localhost' },
  matchMedia: () => ({ matches: false }) };
globalThis.localStorage = { getItem: () => null, setItem: noop };
const vm = loadSetup('./src/App.vue', {
  computed, ref, onMounted: noop, onBeforeUnmount: noop, watch: noop,
  defineAsyncComponent: () => ({}), h: () => ({}), KpiView: {},
  auth: { session: {} }, whoami: () => ({ name: 'tester', roleLabel: '管理员' }),
  can: () => true, login: noop, logout: async () => { logouts.push('logout'); },
  live: { overview: null }, startLive: noop, stopLive: () => stops.push('stop'),
  connectionText: { value: '' }, trippedGuards: { value: [] },
  injecting: { value: false }, lastInject: { value: null }, fmtInt: () => '',
  confirmDirtyLeave: () => allowed, hasDirtyDraft: () => false,
}, 'onLogout');
await vm.onLogout();
const cancelled = { stops: stops.length, logouts: logouts.length };
allowed = true;
await vm.onLogout();
console.log(JSON.stringify({ cancelled, accepted: { stops: stops.length, logouts: logouts.length } }));
""")
    assert result == {"cancelled": {"stops": 0, "logouts": 0},
                      "accepted": {"stops": 1, "logouts": 1}}


def test_事件枚举与SSE重连携带最后游标且换新票据():
    result = _node(r"""
import fs from 'node:fs';
const file = fs.readFileSync('./src/api/stream.js', 'utf8')
  .replace(/^import\s+[\s\S]*?\s+from\s+['"][^'"]+['"];?[ \t]*$/gm, '')
  .replace(/^export\s+/gm, '');
const timers = [];
const sources = [];
let tickets = 0;
class FakeEventSource {
  constructor(url) { this.url = url; this.listeners = {}; this.closed = false; sources.push(this); }
  addEventListener(kind, fn) { this.listeners[kind] = fn; }
  close() { this.closed = true; }
  emit(kind, data) { this.listeners[kind]({ data: JSON.stringify(data) }); }
}
const api = { async post() { tickets += 1; return { ticket: 't' + tickets }; } };
const run = new Function('api', 'getToken', 'EventSource', 'setTimeout', file +
  '\nreturn { createStream, BUSINESS_EVENT_KINDS };');
const { createStream, BUSINESS_EVENT_KINDS } = run(api, () => 'token', FakeEventSource,
  (fn) => { timers.push(fn); return timers.length; });
const events = [];
const stream = createStream({ onEvent: (event) => events.push(event) });
await stream.start();
sources[0].emit('hello', { seq: 50 });
sources[0].emit('complaint', { seq: 41, id: 'c1' });
sources[0].onerror();
const closedOld = sources[0].closed;
await timers.shift()();
sources[1].emit('customer', { seq: 42 });
sources[1].emit('bye', {});
await timers.shift()();
stream.stop();
console.log(JSON.stringify({ kinds: BUSINESS_EVENT_KINDS, closedOld, tickets,
  urls: sources.map((source) => source.url), events: events.map((event) => event.kind) }));
""")
    assert {"customer", "complaint", "action-ack", "rfid", "sched-retention-sweep"} <= set(result["kinds"])
    assert result["closedOld"] is True
    assert result["tickets"] == 3
    assert "since=41" in result["urls"][1]
    assert "since=42" in result["urls"][2]
    assert result["events"] == ["hello", "complaint", "customer"]


def test_控制参数提交成功后回读失败不误报且不弄脏已提交基线():
    result = _node(_VUE_SETUP_HELPER + r"""
const rule = { id: 'r1', lower_bound: 10, upper_bound: 15, duration_sec: 2,
  window_sec: 5, level: 1, enabled: 1 };
async function probe(concurrentEdit) {
  const put = deferred();
  const readback = deferred();
  const toasts = [];
  let paramGets = 0;
  const api = {
    get(url) {
      if (url === '/api/meta') return Promise.resolve({ metrics: [], actions: [] });
      if (url.startsWith('/api/audit')) return Promise.resolve({ entries: [] });
      if (url === '/api/params') {
        paramGets += 1;
        return paramGets === 1
          ? Promise.resolve({ rules: [rule, { ...rule, id: 'r2' }], demo_map: { time_scale: 1 } })
          : readback.promise;
      }
      throw new Error('未预期的控制读取 ' + url);
    },
    put() { return put.promise; },
    post() { throw new Error('本测试不应触发 POST'); },
  };
  const vm = loadSetup('./src/views/ControlView.vue', {
    computed, reactive: (value) => value, ref, api, can: () => true,
    onMounted: noop, onBeforeUnmount: noop, watch: noop,
    snapshot, registerDirtyGuard: () => noop, createRequestScope,
    live: { overview: {} }, channels: { value: [] }, refresh: () => Promise.resolve(),
    toastError: (err) => toasts.push(['error', err.message]),
    toastOk: (message) => toasts.push(['ok', message]),
    toastWarn: (message) => toasts.push(['warn', message]),
    fmtDateTime: noop, fmtInt: noop, CHANNEL_STATE: {},
  }, 'rows,scaleDraft,get savedScale() { return control.savedScaleValue(); },dirtyDraft,busy,load,saveParams');
  await vm.load();
  vm.rows.value[0].lower_bound = 20;
  const pending = vm.saveParams();
  if (concurrentEdit) {
    vm.rows.value[0].upper_bound = 30;
    vm.rows.value[1].lower_bound = 40;
  }
  put.resolve({ changed: { r1: 1 } });
  await flush();
  const beforeReadback = { toasts: [...toasts], dirty: vm.dirtyDraft.value };
  readback.reject(new Error('readback failed'));
  await pending;
  const afterReadback = {
    lower: vm.rows.value[0].lower_bound,
    upper: vm.rows.value[0].upper_bound,
    secondLower: vm.rows.value[1].lower_bound,
    scale: vm.scaleDraft.value,
    savedScale: vm.savedScale,
    dirty: vm.dirtyDraft.value,
    busy: vm.busy.value,
    toasts: [...toasts],
  };
  if (concurrentEdit) {
    vm.rows.value[0].upper_bound = 15;
    vm.rows.value[1].lower_bound = 10;
  }
  return { beforeReadback, afterReadback, dirtyAfterResettingNewEdits: vm.dirtyDraft.value,
    paramGets };
}
console.log(JSON.stringify({ clean: await probe(false), edited: await probe(true) }));
""")
    for scenario in ("clean", "edited"):
        assert [row[0] for row in result[scenario]["beforeReadback"]["toasts"]] == ["ok"]
        assert [row[0] for row in result[scenario]["afterReadback"]["toasts"]] == ["ok", "warn"]
        assert result[scenario]["afterReadback"]["toasts"][1][1] == "已保存，但刷新失败"
        assert result[scenario]["afterReadback"]["busy"] == ""
        assert result[scenario]["paramGets"] == 2
    assert result["clean"]["afterReadback"]["dirty"] is False
    assert result["clean"]["dirtyAfterResettingNewEdits"] is False
    assert result["edited"]["beforeReadback"]["dirty"] is True
    assert result["edited"]["afterReadback"]["dirty"] is True
    assert result["edited"]["afterReadback"]["lower"] == 20
    assert result["edited"]["afterReadback"]["upper"] == 30
    assert result["edited"]["afterReadback"]["secondLower"] == 40
    assert result["edited"]["dirtyAfterResettingNewEdits"] is False


def test_应用倍率不放弃阈值草稿且回读后仍标记未保存():
    result = _node(_VUE_SETUP_HELPER + r"""
const post = deferred();
const posts = [];
let paramGets = 0;
const rule = { id: 'r1', lower_bound: 10, upper_bound: 15, duration_sec: 2,
  window_sec: 5, level: 1, enabled: 1 };
const api = {
  get(url) {
    if (url === '/api/meta') return Promise.resolve({ metrics: [], actions: [] });
    if (url.startsWith('/api/audit')) return Promise.resolve({ entries: [] });
    if (url === '/api/params') {
      paramGets += 1;
      return Promise.resolve(paramGets === 1
        ? { rules: [rule], demo_map: { time_scale: 1 } }
        : { rules: [rule], demo_map: { time_scale: 10 } });
    }
    throw new Error('未预期的控制读取 ' + url);
  },
  post(url, body) { posts.push({ url, body }); return post.promise; },
};
const vm = loadSetup('./src/views/ControlView.vue', {
  computed, reactive: (value) => value, ref, api, can: () => true,
  onMounted: noop, onBeforeUnmount: noop, watch: noop,
  snapshot, registerDirtyGuard: () => noop, createRequestScope,
  live: { overview: {} }, channels: { value: [] }, refresh: () => Promise.resolve(),
  toastError: (err) => { throw err; }, toastOk: noop, toastWarn: noop,
  fmtDateTime: noop, fmtInt: noop, CHANNEL_STATE: {},
}, 'rows,scaleDraft,dirtyDraft,discardAction,busy,load,applyScale');
await vm.load();
vm.rows.value[0].lower_bound = 20;
vm.scaleDraft.value = 10;
const pending = vm.applyScale();
const prompted = vm.discardAction.value !== null;
post.resolve({});
await pending;
console.log(JSON.stringify({ prompted, posts, lower: vm.rows.value[0].lower_bound,
  scale: vm.scaleDraft.value, dirty: vm.dirtyDraft.value, busy: vm.busy.value }));
""")
    assert result == {"prompted": False,
                      "posts": [{"url": "/api/params/time-scale", "body": {"time_scale": 10}}],
                      "lower": 20, "scale": 10, "dirty": True, "busy": ""}


def test_确认放弃重载会同时撤销阈值与倍率草稿():
    result = _node(_VUE_SETUP_HELPER + r"""
let paramGets = 0;
const rule = { id: 'r1', lower_bound: 10, upper_bound: 15, duration_sec: 2,
  window_sec: 5, level: 1, enabled: 1 };
const api = {
  get(url) {
    if (url === '/api/meta') return Promise.resolve({ metrics: [], actions: [] });
    if (url.startsWith('/api/audit')) return Promise.resolve({ entries: [] });
    if (url === '/api/params') {
      paramGets += 1;
      return Promise.resolve({ rules: [rule], demo_map: { time_scale: paramGets === 1 ? 1 : 2 } });
    }
    throw new Error('未预期的控制读取 ' + url);
  },
};
const vm = loadSetup('./src/views/ControlView.vue', {
  computed, reactive: (value) => value, ref, api, can: () => true,
  onMounted: noop, onBeforeUnmount: noop, watch: noop,
  snapshot, registerDirtyGuard: () => noop, createRequestScope,
  live: { overview: {} }, channels: { value: [] }, refresh: () => Promise.resolve(),
  toastError: (err) => { throw err; }, toastOk: noop, toastWarn: noop,
  fmtDateTime: noop, fmtInt: noop, CHANNEL_STATE: {},
}, 'rows,scaleDraft,dirtyDraft,discardAction,load');
await vm.load();
vm.rows.value[0].lower_bound = 20;
vm.scaleDraft.value = 10;
vm.load();
const beforeDiscard = { gets: paramGets, prompted: vm.discardAction.value !== null };
vm.discardAction.value();
await flush();
console.log(JSON.stringify({ beforeDiscard, gets: paramGets,
  lower: vm.rows.value[0].lower_bound, scale: vm.scaleDraft.value,
  dirty: vm.dirtyDraft.value }));
""")
    assert result == {"beforeDiscard": {"gets": 1, "prompted": True}, "gets": 2,
                      "lower": 10, "scale": 2, "dirty": False}


def test_加速因子提交成功后回读失败只提示刷新失败():
    result = _node(_VUE_SETUP_HELPER + r"""
const post = deferred();
const readback = deferred();
const toasts = [];
const posts = [];
let paramGets = 0;
const rule = { id: 'r1', lower_bound: 10, upper_bound: 15, duration_sec: 2,
  window_sec: 5, level: 1, enabled: 1 };
const api = {
  get(url) {
    if (url === '/api/meta') return Promise.resolve({ metrics: [], actions: [] });
    if (url.startsWith('/api/audit')) return Promise.resolve({ entries: [] });
    if (url === '/api/params') {
      paramGets += 1;
      return paramGets === 1
        ? Promise.resolve({ rules: [rule], demo_map: { time_scale: 1 } })
        : readback.promise;
    }
    throw new Error('未预期的控制读取 ' + url);
  },
  post(url, body) { posts.push({ url, body }); return post.promise; },
};
const vm = loadSetup('./src/views/ControlView.vue', {
  computed, reactive: (value) => value, ref, api, can: () => true,
  onMounted: noop, onBeforeUnmount: noop, watch: noop,
  snapshot, registerDirtyGuard: () => noop, createRequestScope,
  live: { overview: {} }, channels: { value: [] }, refresh: () => Promise.resolve(),
  toastError: (err) => toasts.push(['error', err.message]),
  toastOk: (message) => toasts.push(['ok', message]),
  toastWarn: (message) => toasts.push(['warn', message]),
  fmtDateTime: noop, fmtInt: noop, CHANNEL_STATE: {},
}, 'params,scaleDraft,get savedScale() { return control.savedScaleValue(); },dirtyDraft,busy,load,applyScale');
await vm.load();
vm.scaleDraft.value = 10;
const pending = vm.applyScale();
post.resolve({});
await flush();
const beforeReadback = [...toasts];
readback.reject(new Error('readback failed'));
await pending;
console.log(JSON.stringify({ beforeReadback, toasts, posts, paramGets,
  serverScale: vm.params.value.demo_map.time_scale, scale: vm.scaleDraft.value,
  savedScale: vm.savedScale, dirty: vm.dirtyDraft.value, busy: vm.busy.value }));
""")
    assert [row[0] for row in result["beforeReadback"]] == ["ok"]
    assert [row[0] for row in result["toasts"]] == ["ok", "warn"]
    assert result["toasts"][1][1] == "已保存，但刷新失败"
    assert result["posts"] == [{"url": "/api/params/time-scale", "body": {"time_scale": 10}}]
    assert result["paramGets"] == 2
    assert result["serverScale"] == result["scale"] == result["savedScale"] == 10
    assert result["dirty"] is False and result["busy"] == ""


def test_档位真切换四道保险_预检确认回滚播报():
    """POST /api/profile 前端侧合约：预检先行、失败回滚、结果双播报。"""
    source = _control_sources()
    # 预检没回来不给确认（ConfirmDialog busy 由 tierCheckBusy 驱动）
    assert "dry_run: true" in source
    assert "tierCheckBusy" in source and "runSwitchTier" in source
    # 失败回滚与接管恢复入口必须显式存在
    assert "系统保持原档位" in source
    assert "恢复排班自动" in source
    result = _node(_VUE_SETUP_HELPER + r"""
const posts = [];
const toasts = [];
let profileMode = 'ok';
const rule = { id: 'r7', metric: 'hood_temp', kind: 'tier', profile: 'closed',
  lower_bound: null, upper_bound: 200, duration_sec: null, window_sec: null,
  level: 2, enabled: 1 };
const api = {
  get(url) {
    if (url === '/api/meta') {
      return Promise.resolve({
        metrics: [{ id: 'hood_temp', label: '排烟罩温度', unit: '℃' }],
        actions: [{ action: 'fan_on', label: '开启排风扇', channel: 'CH2', kind: 'trip' }],
      });
    }
    if (url.startsWith('/api/audit')) return Promise.resolve({ entries: [] });
    if (url === '/api/params') {
      return Promise.resolve({ rules: [rule], profile: 'business',
        manual_profile: null, schedule_profile: 'business',
        demo_map: { time_scale: 1 } });
    }
    throw new Error('未预期的控制读取 ' + url);
  },
  post(url, body) {
    posts.push({ url, body });
    if (url !== '/api/profile') return Promise.resolve({});
    if (body.dry_run) {
      return profileMode === 'check-fail'
        ? Promise.reject(new Error('预检失败'))
        : Promise.resolve({ dry_run: true, profile: body.profile,
            resolved_profile: body.profile, current_profile: 'business',
            schedule_profile: 'business',
            would_fire: body.profile === 'closed'
              ? [{ rule_id: 'r7', metric: 'hood_temp', kind: 'tier', level: 2,
                   value: 205, upper_bound: 200, lower_bound: null,
                   duration_sec: null, actions: ['fan_on'] }]
              : [],
            no_data: [] });
    }
    return profileMode === 'switch-fail'
      ? Promise.reject(new Error('网络中断'))
      : Promise.resolve({ dry_run: false, profile: body.profile === 'auto'
            ? 'business' : body.profile,
          previous: 'business', manual: body.profile !== 'auto',
          schedule_profile: 'business',
          fired: body.profile === 'closed'
            ? [{ rule_id: 'r7', metric: 'hood_temp', event: 'fired',
                 level: 2, message: '超温', actions: ['fan_on'] }] : [],
          actions: body.profile === 'closed' ? ['fan_on'] : [],
          would_fire: [], no_data: [] });
  },
};
const vm = loadSetup('./src/views/ControlView.vue', {
  computed, reactive: (value) => value, ref, api, can: () => true,
  onMounted: noop, onBeforeUnmount: noop, watch: noop,
  snapshot, registerDirtyGuard: () => noop, createRequestScope,
  live: { overview: {} }, channels: { value: [] }, refresh: () => Promise.resolve(),
  toastError: (err, prefix) => toasts.push(['error', String(prefix || '') + err.message]),
  toastOk: (message) => toasts.push(['ok', message]),
  toastWarn: (message) => toasts.push(['warn', message]),
  fmtDateTime: noop, fmtInt: noop, CHANNEL_STATE: {},
}, 'params,viewTier,effectiveTier,pendingTier,tierCheck,tierCheckBusy,busy,load,'
  + 'askSwitchTier,runSwitchTier,restoreAuto,tierFireText');
await vm.load();

// ① 预检失败：弹窗关闭、没有任何真切换请求
profileMode = 'check-fail';
const checkAttempt = vm.askSwitchTier('closed');
await flush();
await checkAttempt.catch(() => {});
const afterCheckFail = { open: vm.pendingTier.value !== null,
  posts: posts.length, busy: vm.busy.value };

// ② 预检成功：结果进确认框，确认后才发真切换
profileMode = 'ok';
await vm.askSwitchTier('closed');
const checked = { open: vm.pendingTier.value !== null,
  fires: vm.tierCheck.value?.would_fire?.length ?? 0,
  text: vm.tierCheck.value ? vm.tierFireText(vm.tierCheck.value.would_fire[0]) : '' };
await vm.runSwitchTier();
const switched = { profile: vm.params.value.profile,
  manual: vm.params.value.manual_profile,
  warn: toasts.filter((row) => row[0] === 'warn').join('|'),
  busy: vm.busy.value,
  bodies: posts.filter((row) => row.url === '/api/profile' && !row.body.dry_run)
    .map((row) => row.body) };

// ③ 真切换失败：Tab 回滚到生效档位，红色播报
posts.length = 0;
profileMode = 'switch-fail';
await vm.askSwitchTier('prep');
await vm.runSwitchTier();
const rolled = { view: vm.viewTier.value, effective: vm.effectiveTier.value,
  open: vm.pendingTier.value !== null,
  error: toasts.filter((row) => row[0] === 'error').join('|') };

// ④ 恢复排班自动：manual 清空、档位回到排班档
profileMode = 'ok';
await vm.restoreAuto();
const restored = { profile: vm.params.value.profile,
  manual: vm.params.value.manual_profile,
  ok: toasts.filter((row) => row[0] === 'ok' && row[1].includes('排班自动')).length };
console.log(JSON.stringify({ afterCheckFail, checked, switched, rolled, restored }));
""")
    assert result["afterCheckFail"] == {"open": False, "posts": 1, "busy": ""}
    assert result["checked"]["open"] is True
    assert result["checked"]["fires"] == 1
    assert "排烟罩温度" in result["checked"]["text"] and "205" in result["checked"]["text"]
    assert result["switched"]["profile"] == "closed"
    assert result["switched"]["manual"] == "closed"
    assert "已切换至 [收档模式]" in result["switched"]["warn"]
    assert "排烟罩温度越限" in result["switched"]["warn"]
    assert "开启排风扇" in result["switched"]["warn"]
    assert result["switched"]["bodies"] == [{"profile": "closed"}]
    assert result["switched"]["busy"] == ""
    # 此时的生效档位是 closed（②已切换成功），失败后回滚到 closed 而不是更早的 business
    assert result["rolled"]["view"] == result["rolled"]["effective"] == "closed"
    assert result["rolled"]["open"] is False
    assert "网络中断" in result["rolled"]["error"]
    assert result["restored"] == {"profile": "business", "manual": None, "ok": 1}


def test_控制参数提交返回后先校验scope再回读():
    result = _node(_VUE_SETUP_HELPER + r"""
const rule = { id: 'r1', lower_bound: 10, upper_bound: 15, duration_sec: 2,
  window_sec: 5, level: 1, enabled: 1 };
async function probe(mode) {
  const write = deferred();
  const unmounts = [];
  const toasts = [];
  let paramGets = 0;
  const api = {
    get(url) {
      if (url === '/api/meta') return Promise.resolve({ metrics: [], actions: [] });
      if (url.startsWith('/api/audit')) return Promise.resolve({ entries: [] });
      if (url === '/api/params') {
        paramGets += 1;
        return Promise.resolve({ rules: [rule], demo_map: { time_scale: 1 } });
      }
      throw new Error('未预期的控制读取 ' + url);
    },
    put() { return write.promise; },
    post() { return write.promise; },
  };
  const vm = loadSetup('./src/views/ControlView.vue', {
    computed, reactive: (value) => value, ref, api, can: () => true,
    onMounted: noop, onBeforeUnmount: (fn) => unmounts.push(fn), watch: noop,
    snapshot, registerDirtyGuard: () => noop, createRequestScope,
    live: { overview: {} }, channels: { value: [] }, refresh: () => Promise.resolve(),
    toastError: (err) => toasts.push(['error', err.message]),
    toastOk: (message) => toasts.push(['ok', message]),
    toastWarn: (message) => toasts.push(['warn', message]),
    fmtDateTime: noop, fmtInt: noop, CHANNEL_STATE: {},
  }, 'rows,scaleDraft,busy,load,saveParams,applyScale');
  await vm.load();
  if (mode === 'save') vm.rows.value[0].lower_bound = 20;
  else vm.scaleDraft.value = 10;
  const pending = mode === 'save' ? vm.saveParams() : vm.applyScale();
  unmounts[0]();
  write.resolve(mode === 'save' ? { changed: { r1: 1 } } : {});
  await pending;
  return { mode, paramGets, toasts };
}
console.log(JSON.stringify([await probe('save'), await probe('scale')]));
""")
    assert result == [
        {"mode": "save", "paramGets": 1, "toasts": []},
        {"mode": "scale", "paramGets": 1, "toasts": []},
    ]


def test_倍率重载失败保留待重试且不覆盖阈值草稿():
    result = _node(_VUE_SETUP_HELPER + r"""
const watchers = [];
const put = deferred();
const toasts = [];
let paramGets = 0;
let failRead = false;
const rule = { id: 'r1', lower_bound: 10, upper_bound: 15, duration_sec: 2,
  window_sec: 5, level: 1, enabled: 1 };
const api = {
  get(url) {
    if (url === '/api/meta') return Promise.resolve({ metrics: [], actions: [] });
    if (url.startsWith('/api/audit')) return Promise.resolve({ entries: [] });
    if (url === '/api/params') {
      paramGets += 1;
      if (failRead) return Promise.reject(new Error('reload failed'));
      if (paramGets === 1) return Promise.resolve({ rules: [rule], demo_map: { time_scale: 1 } });
      if (paramGets === 3) {
        return Promise.resolve({ rules: [{ ...rule, lower_bound: 20 }], demo_map: { time_scale: 2 } });
      }
      return Promise.resolve({ rules: [{ ...rule, lower_bound: 30 }], demo_map: { time_scale: 2 } });
    }
    throw new Error('未预期的控制读取 ' + url);
  },
  put() { return put.promise; },
  post() { throw new Error('本测试不应触发 POST'); },
};
const live = { overview: null };
const vm = loadSetup('./src/views/ControlView.vue', {
  computed, reactive: (value) => value, ref,
  watch: (getter, callback) => watchers.push({ getter, callback }),
  api, can: () => true, onMounted: noop, onBeforeUnmount: noop,
  snapshot, registerDirtyGuard: () => noop, createRequestScope,
  live, channels: { value: [] }, refresh: () => Promise.resolve(),
  toastError: (err) => toasts.push(['error', err.message]), toastOk: noop,
  toastWarn: (message) => toasts.push(['warn', message]),
  fmtDateTime: noop, fmtInt: noop, CHANNEL_STATE: {},
}, 'rows,scaleDraft,get savedScale() { return control.savedScaleValue(); },dirtyDraft,discardAction,get lastScale() { return lastScale.value; },load,saveParams');
await vm.load();
failRead = true;
live.overview = { time_scale: 2 };
watchers[0].callback(2);
await flush();
const afterFailedReload = { gets: paramGets, lastScale: vm.lastScale,
  hasDiscardPrompt: vm.discardAction.value !== null };
failRead = false;
vm.rows.value[0].lower_bound = 20;
watchers[2].callback({ time_scale: 2 });
await flush();
const afterRetry = { gets: paramGets, lastScale: vm.lastScale,
  hasDiscardPrompt: vm.discardAction.value !== null, lower: vm.rows.value[0].lower_bound,
  scale: vm.scaleDraft.value, dirty: vm.dirtyDraft.value };
vm.rows.value[0].lower_bound = 30;
const pending = vm.saveParams();
put.resolve({ changed: { r1: 1 } });
await pending;
console.log(JSON.stringify({ afterFailedReload, afterRetry,
  afterSave: { serverScale: live.overview.time_scale, scale: vm.scaleDraft.value,
    savedScale: vm.savedScale, lastScale: vm.lastScale, dirty: vm.dirtyDraft.value,
    lower: vm.rows.value[0].lower_bound, gets: paramGets } }));
""")
    assert result["afterFailedReload"] == {"gets": 2, "lastScale": 1,
                                           "hasDiscardPrompt": False}
    assert result["afterRetry"] == {"gets": 3, "lastScale": 2,
                                    "hasDiscardPrompt": False, "lower": 20,
                                    "scale": 2, "dirty": False}
    assert result["afterSave"] == {"serverScale": 2, "scale": 2, "savedScale": 2,
                                   "lastScale": 2, "dirty": False, "lower": 30, "gets": 4}


def test_本地倍率草稿不阻止服务端基线推进且撤销回到最新倍率():
    result = _node(_VUE_SETUP_HELPER + r"""
const put = deferred();
let paramGets = 0;
const rule = { id: 'r1', lower_bound: 10, upper_bound: 15, duration_sec: 2,
  window_sec: 5, level: 1, enabled: 1 };
const api = {
  get(url) {
    if (url === '/api/meta') return Promise.resolve({ metrics: [], actions: [] });
    if (url.startsWith('/api/audit')) return Promise.resolve({ entries: [] });
    paramGets += 1;
    return Promise.resolve({ rules: [{ ...rule, lower_bound: paramGets === 1 ? 10 : 20 }],
      demo_map: { time_scale: paramGets === 1 ? 1 : 2 } });
  },
  put() { return put.promise },
};
const vm = loadSetup('./src/views/ControlView.vue', {
  computed, reactive: (value) => value, ref, api, can: () => true,
  onMounted: noop, onBeforeUnmount: noop, watch: noop,
  snapshot, registerDirtyGuard: () => noop, createRequestScope,
  live: { overview: {} }, channels: { value: [] }, refresh: () => Promise.resolve(),
  toastError: (err) => { throw err; }, toastOk: noop, toastWarn: noop,
  fmtDateTime: noop, fmtInt: noop, CHANNEL_STATE: {},
}, 'rows,scaleDraft,get savedScale() { return control.savedScaleValue(); },dirtyDraft,load,saveParams,discardDraft');
await vm.load();
vm.scaleDraft.value = 10;
vm.rows.value[0].lower_bound = 20;
const pending = vm.saveParams();
put.resolve({ changed: { r1: 1 } });
await pending;
const beforeDiscard = { scale: vm.scaleDraft.value, savedScale: vm.savedScale,
  lower: vm.rows.value[0].lower_bound, dirty: vm.dirtyDraft.value };
vm.discardDraft();
console.log(JSON.stringify({ beforeDiscard, scale: vm.scaleDraft.value,
  lower: vm.rows.value[0].lower_bound, dirty: vm.dirtyDraft.value }));
""")
    assert result == {"beforeDiscard": {"scale": 10, "savedScale": 2,
                                        "lower": 20, "dirty": True},
                      "scale": 2, "lower": 20, "dirty": False}


def test_倍率提交失败保留草稿且空值与空字符串具有相同脏状态():
    result = _node(_VUE_SETUP_HELPER + r"""
const rule = { id: 'r1', lower_bound: null, upper_bound: 15, duration_sec: 2,
  window_sec: 5, level: 1, enabled: 1 };
const api = {
  get(url) {
    if (url === '/api/meta') return Promise.resolve({ metrics: [], actions: [] });
    if (url.startsWith('/api/audit')) return Promise.resolve({ entries: [] });
    return Promise.resolve({ rules: [rule], demo_map: { time_scale: 1 } });
  },
  post() { return Promise.reject(new Error('scale rejected')) },
};
const toasts = [];
const vm = loadSetup('./src/views/ControlView.vue', {
  computed, reactive: (value) => value, ref, api, can: () => true,
  onMounted: noop, onBeforeUnmount: noop, watch: noop,
  snapshot, registerDirtyGuard: () => noop, createRequestScope,
  live: { overview: {} }, channels: { value: [] }, refresh: () => Promise.resolve(),
  toastError: (err) => toasts.push(err.message), toastOk: noop, toastWarn: noop,
  fmtDateTime: noop, fmtInt: noop, CHANNEL_STATE: {},
}, 'rows,scaleDraft,get savedScale() { return control.savedScaleValue(); },dirtyDraft,dirtyRows,busy,load,applyScale');
await vm.load();
const initial = vm.dirtyDraft.value;
vm.rows.value[0].lower_bound = '';
const blankIsClean = !vm.dirtyDraft.value && vm.dirtyRows.value.length === 0;
vm.rows.value[0].lower_bound = 12;
const numberIsDirty = vm.dirtyDraft.value && vm.dirtyRows.value.length === 1;
vm.rows.value[0].lower_bound = '';
vm.scaleDraft.value = 10;
await vm.applyScale();
console.log(JSON.stringify({ initial, blankIsClean, numberIsDirty,
  scale: vm.scaleDraft.value, savedScale: vm.savedScale,
  dirty: vm.dirtyDraft.value, busy: vm.busy.value, toasts }));
""")
    assert result == {"initial": False, "blankIsClean": True, "numberIsDirty": True,
                      "scale": 10, "savedScale": 1, "dirty": True,
                      "busy": "", "toasts": ["scale rejected"]}


def test_倍率回读失败使用提交返回的新演示表且不吞掉同倍率实时刷新():
    result = _node(_VUE_SETUP_HELPER + r"""
const watchers = [];
const toasts = [];
let paramGets = 0;
const rule = { id: 'r1', lower_bound: 10, upper_bound: 15, duration_sec: 2,
  window_sec: 5, level: 1, enabled: 1 };
const freshDemoMap = { time_scale: 10, scale_note: '新演示口径',
  rows: [{ item: '持续时长', effective_text: '0.2s' }] };
const api = {
  get(url) {
    if (url === '/api/meta') return Promise.resolve({ metrics: [], actions: [] });
    if (url.startsWith('/api/audit')) return Promise.resolve({ entries: [] });
    paramGets += 1;
    if (paramGets === 1) {
      return Promise.resolve({ rules: [rule], demo_map: { time_scale: 1,
        scale_note: '旧演示口径', rows: [{ item: '持续时长', effective_text: '2s' }] } });
    }
    if (paramGets === 2) return Promise.reject(new Error('readback failed'));
    return Promise.resolve({ rules: [rule], demo_map: freshDemoMap });
  },
  post() { return Promise.resolve(freshDemoMap) },
};
const live = { overview: null };
const vm = loadSetup('./src/views/ControlView.vue', {
  computed, reactive: (value) => value, ref,
  watch: (getter, callback) => watchers.push({ getter, callback }),
  api, can: () => true, onMounted: noop, onBeforeUnmount: noop,
  snapshot, registerDirtyGuard: () => noop, createRequestScope,
  live, channels: { value: [] }, refresh: () => Promise.resolve(),
  toastError: (err) => toasts.push(['error', err.message]),
  toastOk: (message) => toasts.push(['ok', message]),
  toastWarn: (message) => toasts.push(['warn', message]),
  fmtDateTime: noop, fmtInt: noop, CHANNEL_STATE: {},
}, 'params,scaleDraft,get lastScale() { return lastScale.value; },dirtyDraft,busy,load,applyScale');
await vm.load();
vm.scaleDraft.value = 10;
await vm.applyScale();
const afterFailure = { lastScale: vm.lastScale, scale: vm.params.value.demo_map.time_scale,
  note: vm.params.value.demo_map.scale_note, effective: vm.params.value.demo_map.rows[0].effective_text,
  dirty: vm.dirtyDraft.value, gets: paramGets };
live.overview = { time_scale: 10 };
watchers[0].callback(10);
await flush();
console.log(JSON.stringify({ afterFailure, afterLive: { lastScale: vm.lastScale, gets: paramGets },
  toasts }));
""")
    assert result["afterFailure"] == {"lastScale": 1, "scale": 10,
                                      "note": "新演示口径", "effective": "0.2s",
                                      "dirty": False, "gets": 2}
    assert result["afterLive"] == {"lastScale": 10, "gets": 3}
    assert [row[0] for row in result["toasts"]] == ["ok", "warn"]


def test_阈值回读失败采用PUT返回的新倍率版本并保留本地倍率草稿():
    result = _node(_VUE_SETUP_HELPER + r"""
const put = deferred();
let paramGets = 0;
const rule = { id: 'r1', lower_bound: 10, upper_bound: 15, duration_sec: 2,
  window_sec: 5, level: 1, enabled: 1 };
const freshDemoMap = { time_scale: 2, scale_note: '服务端倍率 2', rows: [] };
const api = {
  get(url) {
    if (url === '/api/meta') return Promise.resolve({ metrics: [], actions: [] });
    if (url.startsWith('/api/audit')) return Promise.resolve({ entries: [] });
    paramGets += 1;
    if (paramGets === 1) return Promise.resolve({ rules: [rule], version: 1, demo_map: { time_scale: 1 } });
    return Promise.reject(new Error('readback failed'));
  },
  put() { return put.promise; },
};
const vm = loadSetup('./src/views/ControlView.vue', {
  computed, reactive: (value) => value, ref, api, can: () => true,
  onMounted: noop, onBeforeUnmount: noop, watch: noop,
  snapshot, registerDirtyGuard: () => noop, createRequestScope,
  live: { overview: {} }, channels: { value: [] }, refresh: () => Promise.resolve(),
  toastError: (err) => { throw err; }, toastOk: noop, toastWarn: noop,
  fmtDateTime: noop, fmtInt: noop, CHANNEL_STATE: {},
}, 'rows,scaleDraft,params,get savedScale() { return control.savedScaleValue(); },dirtyDraft,load,saveParams,discardDraft');
await vm.load();
vm.scaleDraft.value = 10;
vm.rows.value[0].lower_bound = 20;
const pending = vm.saveParams();
put.resolve({ changed: { r1: 1 }, version: 2, demo_map: freshDemoMap });
await pending;
const beforeDiscard = { scale: vm.scaleDraft.value, savedScale: vm.savedScale,
  version: vm.params.value.version, serverScale: vm.params.value.demo_map.time_scale,
  note: vm.params.value.demo_map.scale_note, lower: vm.rows.value[0].lower_bound,
  dirty: vm.dirtyDraft.value };
vm.discardDraft();
console.log(JSON.stringify({ beforeDiscard, scale: vm.scaleDraft.value,
  lower: vm.rows.value[0].lower_bound, dirty: vm.dirtyDraft.value }));
""")
    assert result == {"beforeDiscard": {"scale": 10, "savedScale": 2, "version": 2,
                                        "serverScale": 2, "note": "服务端倍率 2",
                                        "lower": 20, "dirty": True},
                      "scale": 2, "lower": 20, "dirty": False}


def test_倍率回读失败保留阈值草稿并同倍率快照触发重载():
    result = _node(_VUE_SETUP_HELPER + r"""
const watchers = [];
let paramGets = 0;
const rule = { id: 'r1', lower_bound: 10, upper_bound: 15, duration_sec: 2,
  window_sec: 5, level: 1, enabled: 1 };
const freshDemoMap = { time_scale: 10, scale_note: '新演示口径', rows: [] };
const api = {
  get(url) {
    if (url === '/api/meta') return Promise.resolve({ metrics: [], actions: [] });
    if (url.startsWith('/api/audit')) return Promise.resolve({ entries: [] });
    paramGets += 1;
    if (paramGets === 1) return Promise.resolve({ rules: [rule], demo_map: { time_scale: 1 } });
    if (paramGets === 2) return Promise.reject(new Error('readback failed'));
    return Promise.resolve({ rules: [rule], demo_map: freshDemoMap });
  },
  post() { return Promise.resolve(freshDemoMap) },
};
const live = { overview: null };
const vm = loadSetup('./src/views/ControlView.vue', {
  computed, reactive: (value) => value, ref,
  watch: (getter, callback) => watchers.push({ getter, callback }),
  api, can: () => true, onMounted: noop, onBeforeUnmount: noop,
  snapshot, registerDirtyGuard: () => noop, createRequestScope,
  live, channels: { value: [] }, refresh: () => Promise.resolve(),
  toastError: (err) => { throw err; }, toastOk: noop, toastWarn: noop,
  fmtDateTime: noop, fmtInt: noop, CHANNEL_STATE: {},
}, 'rows,scaleDraft,dirtyDraft,discardAction,get lastScale() { return lastScale.value; },load,applyScale');
await vm.load();
vm.rows.value[0].lower_bound = 20;
vm.scaleDraft.value = 10;
await vm.applyScale();
const afterFailure = { gets: paramGets, lastScale: vm.lastScale,
  lower: vm.rows.value[0].lower_bound, scale: vm.scaleDraft.value, dirty: vm.dirtyDraft.value };
live.overview = { time_scale: 10 };
watchers[0].callback(10);
await flush();
console.log(JSON.stringify({ afterFailure, afterReload: { gets: paramGets, lastScale: vm.lastScale,
  lower: vm.rows.value[0].lower_bound, scale: vm.scaleDraft.value, dirty: vm.dirtyDraft.value,
  hasDiscardPrompt: vm.discardAction.value !== null } }));
""")
    assert result == {"afterFailure": {"gets": 2, "lastScale": 1, "lower": 20,
                                       "scale": 10, "dirty": True},
                      "afterReload": {"gets": 3, "lastScale": 10, "lower": 20,
                                      "scale": 10, "dirty": True, "hasDiscardPrompt": False}}


def test_倍率重载期间收到更新倍率会继续补载最新值():
    result = _node(_VUE_SETUP_HELPER + r"""
const watchers = [];
const firstRead = deferred();
let paramGets = 0;
const rule = { id: 'r1', lower_bound: 10, upper_bound: 15, duration_sec: 2,
  window_sec: 5, level: 1, enabled: 1 };
const api = {
  get(url) {
    if (url === '/api/meta') return Promise.resolve({ metrics: [], actions: [] });
    if (url.startsWith('/api/audit')) return Promise.resolve({ entries: [] });
    paramGets += 1;
    if (paramGets === 1) return firstRead.promise;
    return Promise.resolve({ rules: [rule], demo_map: { time_scale: 3 } });
  },
};
const live = { overview: null };
const vm = loadSetup('./src/views/ControlView.vue', {
  computed, reactive: (value) => value, ref,
  watch: (getter, callback) => watchers.push({ getter, callback }),
  api, can: () => true, onMounted: noop, onBeforeUnmount: noop,
  snapshot, registerDirtyGuard: () => noop, createRequestScope,
  live, channels: { value: [] }, refresh: () => Promise.resolve(),
  toastError: (err) => { throw err; }, toastOk: noop, toastWarn: noop,
  fmtDateTime: noop, fmtInt: noop, CHANNEL_STATE: {},
}, 'params,scaleDraft,get lastScale() { return lastScale.value; },get queuedScale() { return queuedScale; }');
vm.params.value = {};
live.overview = { time_scale: 2 };
watchers[0].callback(2);
await flush();
live.overview = { time_scale: 3 };
watchers[0].callback(3);
firstRead.resolve({ rules: [rule], demo_map: { time_scale: 2 } });
await flush();
console.log(JSON.stringify({ gets: paramGets, serverScale: vm.params.value.demo_map.time_scale,
  scale: vm.scaleDraft.value, lastScale: vm.lastScale, queuedScale: vm.queuedScale }));
""")
    assert result == {"gets": 2, "serverScale": 3, "scale": 3,
                      "lastScale": 3, "queuedScale": None}


def test_倍率重载在途卸载后不再补发新倍率请求():
    result = _node(_VUE_SETUP_HELPER + r"""
const watchers = [];
const unmounts = [];
const firstRead = deferred();
let paramGets = 0;
let auditGets = 0;
const rule = { id: 'r1', lower_bound: 10, upper_bound: 15, duration_sec: 2,
  window_sec: 5, level: 1, enabled: 1 };
const api = {
  get(url) {
    if (url === '/api/meta') return Promise.resolve({ metrics: [], actions: [] });
    if (url.startsWith('/api/audit')) { auditGets += 1; return Promise.resolve({ entries: [] }); }
    paramGets += 1;
    return firstRead.promise;
  },
};
const live = { overview: null };
const vm = loadSetup('./src/views/ControlView.vue', {
  computed, reactive: (value) => value, ref,
  watch: (getter, callback) => watchers.push({ getter, callback }),
  onBeforeUnmount: (fn) => unmounts.push(fn), onMounted: noop,
  api, can: () => true, snapshot, registerDirtyGuard: () => noop, createRequestScope,
  live, channels: { value: [] }, refresh: () => Promise.resolve(),
  toastError: (err) => { throw err; }, toastOk: noop, toastWarn: noop,
  fmtDateTime: noop, fmtInt: noop, CHANNEL_STATE: {},
}, 'params');
vm.params.value = {};
live.overview = { time_scale: 2 };
watchers[0].callback(2);
await flush();
live.overview = { time_scale: 3 };
watchers[0].callback(3);
unmounts[0]();
firstRead.resolve({ rules: [rule], demo_map: { time_scale: 2 } });
await flush();
console.log(JSON.stringify({ paramGets, auditGets, params: vm.params.value }));
""")
    assert result == {"paramGets": 1, "auditGets": 0, "params": {}}


def test_自定义倍率超出范围不会提交且边界值可提交():
    result = _node(_VUE_SETUP_HELPER + r"""
const posts = [];
const api = {
  get(url) {
    if (url === '/api/meta') return Promise.resolve({ metrics: [], actions: [] });
    if (url.startsWith('/api/audit')) return Promise.resolve({ entries: [] });
    return Promise.resolve({ rules: [], demo_map: { time_scale: 3600 } });
  },
  post(url, body) { posts.push({ url, body }); return Promise.resolve({ time_scale: 3600, rows: [] }); },
};
const vm = loadSetup('./src/views/ControlView.vue', {
  computed, reactive: (value) => value, ref, api, can: () => true,
  onMounted: noop, onBeforeUnmount: noop, watch: noop,
  snapshot, registerDirtyGuard: () => noop, createRequestScope,
  live: { overview: {} }, channels: { value: [] }, refresh: () => Promise.resolve(),
  toastError: (err) => { throw err; }, toastOk: noop, toastWarn: noop,
  fmtDateTime: noop, fmtInt: noop, CHANNEL_STATE: {},
}, 'scaleDraft,scaleValid,applyScale');
vm.scaleDraft.value = 3601;
const invalid = { valid: vm.scaleValid.value, posts: posts.length };
await vm.applyScale();
const afterInvalidPosts = posts.length;
vm.scaleDraft.value = 3600;
const boundaryValid = vm.scaleValid.value;
await vm.applyScale();
console.log(JSON.stringify({ invalid, afterInvalidPosts, boundaryValid, posts }));
""")
    assert result["invalid"] == {"valid": False, "posts": 0}
    assert result["afterInvalidPosts"] == 0
    assert result["boundaryValid"] is True
    assert result["posts"] == [{
        "url": "/api/params/time-scale", "body": {"time_scale": 3600},
    }]


def test_控制页卸载后通道复核网络补传与注入迟到回包不写状态():
    result = _node(_VUE_SETUP_HELPER + r"""
async function probe(mode) {
  const post = deferred();
  const unmounts = [];
  const toasts = [];
  let gets = 0;
  let refreshes = 0;
  const api = {
    get() { gets += 1; return Promise.resolve({ entries: [] }); },
    post() { return post.promise; },
  };
  const vm = loadSetup('./src/views/ControlView.vue', {
    computed, reactive: (value) => value, ref, api, can: () => true,
    onMounted: noop, onBeforeUnmount: (fn) => unmounts.push(fn), watch: noop,
    snapshot, registerDirtyGuard: () => noop, createRequestScope,
    live: { overview: {} }, channels: { value: [] },
    refresh: () => { refreshes += 1; return Promise.resolve(); },
    toastError: (err) => toasts.push(err.message), toastOk: (message) => toasts.push(message),
    toastWarn: (message) => toasts.push(message),
    fmtDateTime: noop, fmtInt: noop, CHANNEL_STATE: {},
  }, 'pending,busy,runChannelAction,reviewChannel,setOnline,flushQueue,inject');
  let operation;
  if (mode === 'channel') {
    vm.pending.value = { action: 'gas_valve_close', label: '关阀', kind: 'channel' };
    operation = vm.runChannelAction({ typed: 'gas_valve_close' });
  } else if (mode === 'review') operation = vm.reviewChannel('CH3');
  else if (mode === 'network') operation = vm.setOnline(false);
  else if (mode === 'flush') operation = vm.flushQueue();
  else operation = vm.inject({ key: 'gas', label: '燃气泄漏', metrics: { gas_level: 0.9 } });
  const busyBeforeUnmount = vm.busy.value;
  unmounts[0]();
  post.resolve({ state: 'latched', reviewers: ['web'], replay: { accepted: 0, duplicates: 0 },
    queued: 0, store_rows: 0, guards: [] });
  await operation;
  await flush();
  return { mode, gets, refreshes, toasts: toasts.length,
    busyBeforeUnmount, busyAfter: vm.busy.value,
    pendingAfter: vm.pending.value };
}
console.log(JSON.stringify(await Promise.all(['channel','review','network','flush','inject'].map(probe))));
""")
    assert [row["mode"] for row in result] == ["channel", "review", "network", "flush", "inject"]
    for row in result:
        assert row["gets"] == row["refreshes"] == row["toasts"] == 0
        assert row["busyAfter"] == row["busyBeforeUnmount"]
    assert result[0]["pendingAfter"]["action"] == "gas_valve_close"


def test_实时刷新单飞排队补跑且隐藏或销毁后不补跑():
    result = _node(_VUE_SETUP_HELPER + r"""
const file = fs.readFileSync('./src/composables/useLiveRefresh.js', 'utf8')
  .replace(/^import\s+[\s\S]*?\s+from\s+['"][^'"]+['"];?[ \t]*$/gm, '')
  .replace(/^export\s+/gm, '');
function createHarness() {
  const timeouts = [];
  const mounts = [];
  const unmounts = [];
  const requests = [];
  let eventHandler = noop;
  let visibilityHandler = noop;
  const document = {
    hidden: false,
    addEventListener: (_name, fn) => { visibilityHandler = fn; },
    removeEventListener: noop,
  };
  const useLiveRefresh = new Function('onMounted', 'onBeforeUnmount', 'subscribeEvents',
    'subscribeConnection', 'BUSINESS_EVENT_KINDS', 'document', 'setTimeout', 'clearTimeout',
    'setInterval', 'clearInterval', file + '\nreturn useLiveRefresh;');
  const register = useLiveRefresh(
    (fn) => mounts.push(fn), (fn) => unmounts.push(fn),
    (fn) => { eventHandler = fn; return noop; }, () => noop, [], document,
    (fn) => { timeouts.push(fn); return timeouts.length; }, noop, () => 1, noop,
  );
  register(() => {
    const request = deferred();
    requests.push(request);
    return request.promise;
  }, { events: ['guard'], intervalMs: 1000 });
  mounts[0]();
  return {
    requests,
    emit: () => eventHandler({ kind: 'guard' }),
    tick: () => {
      const fn = timeouts.shift();
      if (!fn) throw new Error('缺少刷新定时器');
      fn();
    },
    hide: () => { document.hidden = true; visibilityHandler(); },
    dispose: () => unmounts[0](),
  };
}
const visible = createHarness();
visible.emit();
visible.tick();
await flush();
visible.emit();
visible.tick();
await flush();
const whileRunning = visible.requests.length;
visible.requests[0].resolve();
await flush();
const afterQueuedRun = visible.requests.length;
visible.requests[1].resolve();
await flush();
visible.emit();
visible.tick();
await flush();
visible.emit();
visible.tick();
await flush();
visible.hide();
visible.requests[2].resolve();
await flush();
const afterHidden = visible.requests.length;
visible.dispose();

const disposed = createHarness();
disposed.emit();
disposed.tick();
await flush();
disposed.emit();
disposed.tick();
await flush();
disposed.dispose();
disposed.requests[0].resolve();
await flush();
console.log(JSON.stringify({ whileRunning, afterQueuedRun, afterHidden,
  afterDisposed: disposed.requests.length }));
""")
    assert result == {"whileRunning": 1, "afterQueuedRun": 2,
                      "afterHidden": 3, "afterDisposed": 1}
