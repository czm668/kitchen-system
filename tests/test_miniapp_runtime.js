'use strict';

// 独立运行：node tests/test_miniapp_runtime.js；vm 加载真实模块，不访问后端或真实 wx。
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const ROOT = path.resolve(__dirname, '..');
const MINIAPP = path.join(ROOT, 'miniapp');
const API_FILE = path.join(MINIAPP, 'utils', 'api.js');
const STORE_FILE = path.join(MINIAPP, 'utils', 'store.js');
const CART_FILE = path.join(MINIAPP, 'pages', 'cart', 'cart.js');
const ORDERS_FILE = path.join(MINIAPP, 'pages', 'orders', 'orders.js');
const ORDER_DETAIL_FILE = path.join(MINIAPP, 'pages', 'order-detail', 'order-detail.js');
const SERVICE_FILE = path.join(MINIAPP, 'pages', 'service', 'service.js');
const NOTIFICATIONS_FILE = path.join(MINIAPP, 'pages', 'notifications', 'notifications.js');
const OLD_TOKEN = 'old-token';
const NEW_TOKEN = 'new-token';
const STALE_BASE = 'http://stale.invalid:9999';
const PENDING_KEY = 'kitchen_order_pending';
const CART = [
  { code: 'D002', name: '鱼香肉丝', price: 28, qty: 2, category: '热菜', estimate_minutes: 12 },
  { code: 'D001', name: '宫保鸡丁', price: 32, qty: 1, category: '热菜', estimate_minutes: 10 }
];

function ok(data) {
  return { status: 200, data: { ok: true, data: data } };
}

function http(status, detail) {
  return { status: status, data: { ok: false, detail: detail } };
}

function networkFailure() {
  return { fail: true, errMsg: 'request:fail' };
}

function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((res, rej) => { resolve = res; reject = rej; });
  return { promise: promise, resolve: resolve, reject: reject };
}

function createRuntime(respond) {
  const storage = new Map();
  const calls = [];
  const modals = [];
  const toasts = [];
  const switchTabs = [];
  const uploads = [];
  const timers = [];
  const intervals = new Map();
  let nextInterval = 0;
  const app = { globalData: {} };
  let pageDefinition = null;
  let randomCalls = 0;

  // 固定随机数，同时计数，确保“同一快照”不会再次生成事件号。
  const controlledMath = Object.create(Math);
  controlledMath.random = function () {
    randomCalls += 1;
    return 0.123456789;
  };

  const wx = {
    getStorageSync: function (key) {
      return storage.has(key) ? storage.get(key) : '';
    },
    setStorageSync: function (key, value) { storage.set(key, value); },
    removeStorageSync: function (key) { storage.delete(key); },
    request: function (opts) {
      const call = { method: opts.method, url: opts.url, data: opts.data, timeout: opts.timeout };
      calls.push(call);
      const result = respond(call);
      if (!result || typeof result !== 'object') {
        throw new Error('mock wx.request 缺少响应: ' + call.method + ' ' + call.url);
      }
      if (result.promise) {
        result.promise.then(function (value) {
          if (value && value.fail) { opts.fail({ errMsg: value.errMsg || 'request:fail' }); }
          else { opts.success({ statusCode: value.status, data: value.data }); }
        }, function () { opts.fail({ errMsg: 'request:fail' }); });
        return;
      }
      if (result.fail) {
        opts.fail({ errMsg: result.errMsg || 'request:fail' });
      } else {
        opts.success({ statusCode: result.status, data: result.data });
      }
    },
    showModal: function (opts) { modals.push(opts); },
    showToast: function (opts) { toasts.push(opts); },
    switchTab: function (opts) { switchTabs.push(opts); },
    uploadFile: function (opts) { uploads.push(opts); }
  };

  const context = vm.createContext({
    wx: wx,
    getApp: function () { return app; },
    Page: function (definition) { pageDefinition = definition; },
    Math: controlledMath,
    console: console,
    // 下单成功后的页面跳转不属于本测试等待对象，不启动真实定时器。
    setTimeout: function (fn) { timers.push(fn); return timers.length; },
    setInterval: function (fn) {
      nextInterval += 1;
      intervals.set(nextInterval, fn);
      return nextInterval;
    },
    clearInterval: function (id) { intervals.delete(id); }
  });
  const cache = new Map();

  function load(filename) {
    filename = path.resolve(filename);
    if (cache.has(filename)) { return cache.get(filename).exports; }
    const module = { exports: {} };
    cache.set(filename, module);
    const source = fs.readFileSync(filename, 'utf8');
    const wrapper = vm.runInContext(
      '(function (exports, require, module, __filename, __dirname) {\n' + source + '\n})',
      context,
      { filename: filename }
    );
    const localRequire = function (request) {
      if (!request.startsWith('.')) {
        throw new Error('运行时出现非相对 require: ' + request);
      }
      let target = path.resolve(path.dirname(filename), request);
      if (!target.endsWith('.js')) { target += '.js'; }
      return load(target);
    };
    wrapper.call(module.exports, module.exports, localRequire, module, filename, path.dirname(filename));
    return module.exports;
  }

  const api = load(API_FILE);
  return {
    api: api,
    store: load(STORE_FILE),
    config: load(path.join(MINIAPP, 'config.js')),
    load: load,
    storage: storage,
    calls: calls,
    modals: modals,
    toasts: toasts,
    switchTabs: switchTabs,
    uploads: uploads,
    timers: timers,
    app: app,
    pageDefinition: function () { return pageDefinition; },
    randomCalls: function () { return randomCalls; }
  };
}

function createCartPage(runtime, table) {
  const keys = runtime.config.KEYS;
  runtime.storage.set(keys.CART, CART.map(function (row) { return Object.assign({}, row); }));
  runtime.storage.set(keys.TABLE, table);
  runtime.storage.set(keys.TOKEN, OLD_TOKEN);
  runtime.storage.set(keys.GUEST_KEY, 'guest-runtime');
  runtime.load(CART_FILE);
  const definition = runtime.pageDefinition();
  assert.ok(definition, 'cart.js 应调用 Page');

  const page = Object.assign({}, definition);
  page.data = JSON.parse(JSON.stringify(definition.data));
  page.setData = function (patch) { Object.assign(this.data, patch); };
  page.onLoad();
  return page;
}

function createPage(runtime, filename) {
  runtime.load(filename);
  const definition = runtime.pageDefinition();
  assert.ok(definition, path.basename(filename) + ' 应调用 Page');
  const page = Object.assign({}, definition);
  page.data = JSON.parse(JSON.stringify(definition.data));
  page.setData = function (patch) { Object.assign(this.data, patch); };
  return page;
}

async function drainMicrotasks() {
  // mock wx.request 同步回调；多轮让 vm 内 Promise 链和宿主 await 都排空。
  for (let i = 0; i < 40; i += 1) { await Promise.resolve(); }
}

function isPath(call, suffix) {
  return call.url.endsWith(suffix);
}

const tests = [];
function test(name, fn) { tests.push({ name: name, fn: fn }); }

test('并发 GET 401 只重开一次 session，两个 GET 各用新 token 重试一次', async function () {
  let sessions = 0;
  const runtime = createRuntime(function (call) {
    if (isPath(call, '/api/customer/session')) {
      sessions += 1;
      return ok({ customer_token: NEW_TOKEN, customer_ref: 'T03-NEW' });
    }
    if (call.method === 'GET') {
      if (call.data.customer_token === OLD_TOKEN) { return http(401, 'token expired'); }
      if (call.data.customer_token === NEW_TOKEN) { return ok({ token: call.data.customer_token }); }
    }
    throw new Error('未预期的并发 401 请求');
  });
  runtime.storage.set(runtime.config.KEYS.TOKEN, OLD_TOKEN);
  runtime.storage.set(runtime.config.KEYS.GUEST_KEY, 'guest-concurrent');

  const results = await Promise.all([
    runtime.api.authed('GET', '/api/customer/orders', { page: 1 }),
    runtime.api.authed('GET', '/api/customer/notifications', {})
  ]);
  const reads = runtime.calls.filter(function (call) { return call.method === 'GET'; });
  const oldReads = reads.filter(function (call) { return call.data.customer_token === OLD_TOKEN; });
  const newReads = reads.filter(function (call) { return call.data.customer_token === NEW_TOKEN; });

  assert.equal(sessions, 1);
  assert.equal(oldReads.length, 2);
  assert.equal(newReads.length, 2);
  assert.deepEqual(newReads.map(function (call) { return call.url; }).sort(), [
    runtime.config.BASE_URL + '/api/customer/notifications',
    runtime.config.BASE_URL + '/api/customer/orders'
  ].sort());
  assert.deepEqual(results.map(function (item) { return item.token; }), [NEW_TOKEN, NEW_TOKEN]);
  assert.equal(runtime.storage.get(runtime.config.KEYS.TOKEN), NEW_TOKEN);
  assert.equal(runtime.api.pendingCount(), 0);
});

test('POST 401 会重开 session，但不自动重发写请求', async function () {
  let sessions = 0;
  const runtime = createRuntime(function (call) {
    if (isPath(call, '/api/customer/session')) {
      sessions += 1;
      return ok({ customer_token: NEW_TOKEN, customer_ref: 'T05-NEW' });
    }
    if (call.method === 'POST' && isPath(call, '/api/customer/table')) {
      return http(401, 'token expired');
    }
    throw new Error('写请求不应被自动重发');
  });
  runtime.storage.set(runtime.config.KEYS.TOKEN, OLD_TOKEN);
  runtime.storage.set(runtime.config.KEYS.GUEST_KEY, 'guest-write');

  await assert.rejects(
    runtime.api.authed('POST', '/api/customer/table', { table_id: 5 }),
    function (err) { return err.status === 401; }
  );
  const writes = runtime.calls.filter(function (call) { return isPath(call, '/api/customer/table'); });
  assert.equal(sessions, 1);
  assert.equal(writes.length, 1);
  assert.equal(writes[0].data.customer_token, OLD_TOKEN);
  assert.equal(runtime.storage.get(runtime.config.KEYS.TOKEN), NEW_TOKEN);
  assert.equal(runtime.api.pendingCount(), 0);
});

test('wx.request fail(status=0) 不触发重开 session', async function () {
  const runtime = createRuntime(function () { return networkFailure(); });
  runtime.storage.set(runtime.config.KEYS.TOKEN, OLD_TOKEN);

  await assert.rejects(
    runtime.api.authed('GET', '/api/customer/menu'),
    function (err) { return err.status === 0; }
  );
  assert.equal(runtime.calls.length, 1);
  assert.equal(runtime.calls.some(function (call) { return isPath(call, '/api/customer/session'); }), false);
  assert.equal(runtime.storage.get(runtime.config.KEYS.TOKEN), OLD_TOKEN);
  assert.equal(runtime.api.pendingCount(), 0);
});

test('订单详情会话失效进入只读错误态，保留上次成功数据供展示', async function () {
  const runtime = createRuntime(function (call) {
    if (isPath(call, '/api/customer/session')) {
      return ok({ customer_token: NEW_TOKEN, customer_ref: 'T03-NEW' });
    }
    if (call.method === 'GET' && isPath(call, '/api/customer/orders')) {
      return http(401, 'token expired');
    }
    throw new Error('订单详情会话失效流程出现未知请求');
  });
  runtime.storage.set(runtime.config.KEYS.TOKEN, OLD_TOKEN);
  runtime.storage.set(runtime.config.KEYS.GUEST_KEY, 'guest-detail');
  runtime.store.setDetailOrder({
    id: 41,
    order_no: 'OD-DETAIL-41',
    table_id: 3,
    created_at: '2026-11-26T18:00:00',
    due_at: '2026-11-26T18:12:00',
    items: [{
      id: 4101, dish_name: '宫保鸡丁', dish_code: 'D001', qty: 1,
      state: 'cooking', eta_state: 'cooking', urge_count: 0
    }]
  });
  runtime.load(ORDER_DETAIL_FILE);
  const page = Object.assign({}, runtime.pageDefinition());
  page.data = JSON.parse(JSON.stringify(runtime.pageDefinition().data));
  page.setData = function (patch) { Object.assign(this.data, patch); };

  page.onLoad();
  await drainMicrotasks();

  const reads = runtime.calls.filter(function (call) { return isPath(call, '/api/customer/orders'); });
  assert.equal(reads.length, 2);
  assert.equal(reads[0].data.customer_token, OLD_TOKEN);
  assert.equal(reads[1].data.customer_token, NEW_TOKEN);
  assert.match(page.data.error, /失效/);
  assert.equal(page.data.refreshing, false);
  assert.equal(page.data.order.id, 41, '保留上次成功数据；WXML 在错误态隐藏催菜操作');
  assert.equal(Object.keys(page.data.urgeCd).length, 0);
  assert.equal(runtime.storage.get(runtime.config.KEYS.TOKEN), NEW_TOKEN);
  assert.equal(runtime.api.pendingCount(), 0);
});

test('订单页催菜 POST 401 只重开一次 session，清空旧订单与催菜状态', async function () {
  let sessions = 0;
  const runtime = createRuntime(function (call) {
    if (isPath(call, '/api/customer/session')) {
      sessions += 1;
      return ok({ customer_token: NEW_TOKEN, customer_ref: 'T03-NEW' });
    }
    if (call.method === 'POST' && call.url.indexOf('/api/customer/orders/items/') >= 0 &&
        call.url.endsWith('/urge')) {
      return http(401, 'token expired');
    }
    throw new Error('订单页催菜失效流程出现未知请求');
  });
  runtime.storage.set(runtime.config.KEYS.TOKEN, OLD_TOKEN);
  runtime.storage.set(runtime.config.KEYS.GUEST_KEY, 'guest-orders-urge');
  runtime.load(ORDERS_FILE);
  const page = Object.assign({}, runtime.pageDefinition());
  page.data = JSON.parse(JSON.stringify(runtime.pageDefinition().data));
  page.setData = function (patch) { Object.assign(this.data, patch); };
  page.data.activeOrders = [{ id: 41, items: [{ id: 4101 }, { id: 4102 }] }];
  page.data.doneOrders = [{ id: 40, items: [] }];
  page.data.urgeCd = { 9999: 9 };

  page.urge({ currentTarget: { dataset: { id: 4101 } } });
  page.urge({ currentTarget: { dataset: { id: 4102 } } });
  await drainMicrotasks();

  const writes = runtime.calls.filter(function (call) {
    return call.method === 'POST' && call.url.endsWith('/urge');
  });
  assert.equal(writes.length, 2, '两个催菜写请求都不能自动重发');
  assert.equal(sessions, 1, '并发 401 共享一次重开桌');
  assert.ok(writes.every(function (call) { return call.data.customer_token === OLD_TOKEN; }));
  assert.match(page.data.error, /失效/);
  assert.equal(page.data.activeOrders.length, 0);
  assert.equal(page.data.doneOrders.length, 0);
  assert.equal(Object.keys(page.data.urgeCd).length, 0);
  assert.equal(page.data.loading, false);
  assert.equal(runtime.storage.get(runtime.config.KEYS.TOKEN), NEW_TOKEN);
  assert.equal(runtime.api.pendingCount(), 0);

  page.urge({ currentTarget: { dataset: { id: 4101 } } });
  await drainMicrotasks();
  assert.equal(runtime.calls.filter(function (call) {
    return call.method === 'POST' && call.url.endsWith('/urge');
  }).length, 2, '失效态必须直接拦住催菜动作');
});

test('订单详情催菜 POST 401 保留旧订单只读，清空 urgeCd 且不重发', async function () {
  let sessions = 0;
  const order = {
    id: 41,
    order_no: 'OD-DETAIL-41',
    table_id: 3,
    created_at: '2026-11-26T18:00:00',
    due_at: '2026-11-26T18:12:00',
    items: [{
      id: 4101, dish_name: '宫保鸡丁', dish_code: 'D001', qty: 1,
      state: 'cooking', eta_state: 'cooking', urge_count: 0
    }]
  };
  const runtime = createRuntime(function (call) {
    if (isPath(call, '/api/customer/session')) {
      sessions += 1;
      return ok({ customer_token: NEW_TOKEN, customer_ref: 'T03-NEW' });
    }
    if (call.method === 'GET' && isPath(call, '/api/customer/orders')) {
      return ok({ orders: [order] });
    }
    if (call.method === 'POST' && call.url.endsWith('/urge')) {
      return http(401, 'token expired');
    }
    throw new Error('订单详情催菜失效流程出现未知请求');
  });
  runtime.storage.set(runtime.config.KEYS.TOKEN, OLD_TOKEN);
  runtime.storage.set(runtime.config.KEYS.GUEST_KEY, 'guest-detail-urge');
  runtime.store.setDetailOrder(order);
  runtime.load(ORDER_DETAIL_FILE);
  const page = Object.assign({}, runtime.pageDefinition());
  page.data = JSON.parse(JSON.stringify(runtime.pageDefinition().data));
  page.setData = function (patch) { Object.assign(this.data, patch); };

  page.onLoad();
  await drainMicrotasks();
  page.data.urgeCd = { 9999: 9 };
  page.urge({ currentTarget: { dataset: { id: 4101 } } });
  await drainMicrotasks();

  const writes = runtime.calls.filter(function (call) {
    return call.method === 'POST' && call.url.endsWith('/urge');
  });
  assert.equal(writes.length, 1, '催菜写请求不能自动重发');
  assert.equal(sessions, 1);
  assert.equal(writes[0].data.customer_token, OLD_TOKEN);
  assert.match(page.data.error, /失效/);
  assert.equal(page.data.order.id, 41, '会话失效仍保留旧详情供只读查看');
  assert.equal(Object.keys(page.data.urgeCd).length, 0);
  assert.equal(page.data.refreshing, false);
  assert.equal(runtime.storage.get(runtime.config.KEYS.TOKEN), NEW_TOKEN);
  assert.equal(runtime.api.pendingCount(), 0);

  page.urge({ currentTarget: { dataset: { id: 4101 } } });
  await drainMicrotasks();
  assert.equal(runtime.calls.filter(function (call) {
    return call.method === 'POST' && call.url.endsWith('/urge');
  }).length, 1, '详情失效态必须直接拦住催菜动作');
});

test('旧 BASE_URL_OVERRIDE 失败后探测默认地址，GET 仅用新地址重试一次', async function () {
  const target = '/api/customer/orders';
  let runtime;
  runtime = createRuntime(function (call) {
    if (call.url === STALE_BASE + target) { return networkFailure(); }
    if (call.url === runtime.config.BASE_URL + '/api/customer/menu') { return ok({ probe: true }); }
    if (call.url === runtime.config.BASE_URL + target) { return ok({ recovered: true }); }
    throw new Error('GET 自愈重试次数或地址不正确');
  });
  runtime.storage.set(runtime.config.KEYS.BASE_URL_OVERRIDE, STALE_BASE);
  runtime.storage.set(runtime.config.KEYS.TOKEN, OLD_TOKEN);

  const result = await runtime.api.authed('GET', target);
  const base = runtime.config.BASE_URL;
  assert.deepEqual(runtime.calls.map(function (call) { return call.url; }), [
    STALE_BASE + target,
    base + '/api/customer/menu',
    base + target
  ]);
  assert.deepEqual(result, { recovered: true });
  assert.equal(runtime.storage.has(runtime.config.KEYS.BASE_URL_OVERRIDE), false);
  assert.equal(runtime.app.globalData.baseUrl, base);
  assert.equal(runtime.api.pendingCount(), 0);
});

test('旧 BASE_URL_OVERRIDE 失败后探测默认地址，POST 不重发', async function () {
  const target = '/api/customer/table';
  let runtime;
  runtime = createRuntime(function (call) {
    if (call.url === STALE_BASE + target) { return networkFailure(); }
    if (call.url === runtime.config.BASE_URL + '/api/customer/menu') { return ok({ probe: true }); }
    throw new Error('POST 不应在新地址重发');
  });
  runtime.storage.set(runtime.config.KEYS.BASE_URL_OVERRIDE, STALE_BASE);
  runtime.storage.set(runtime.config.KEYS.TOKEN, OLD_TOKEN);

  await assert.rejects(
    runtime.api.authed('POST', target, { table_id: 6 }),
    function (err) { return err.status === 0 && err.baseUrl === runtime.config.BASE_URL; }
  );
  const base = runtime.config.BASE_URL;
  assert.deepEqual(runtime.calls.map(function (call) { return call.url; }), [
    STALE_BASE + target,
    base + '/api/customer/menu'
  ]);
  assert.equal(runtime.storage.has(runtime.config.KEYS.BASE_URL_OVERRIDE), false);
  assert.equal(runtime.app.globalData.baseUrl, base);
  assert.equal(runtime.storage.get(runtime.config.KEYS.TOKEN), OLD_TOKEN);
  assert.equal(runtime.api.pendingCount(), 0);
});

test('cart onTableChange 确实 POST /api/customer/table 并更新页面与 globalData', async function () {
  const runtime = createRuntime(function (call) {
    if (call.method === 'POST' && isPath(call, '/api/customer/table')) {
      return ok({ table_id: call.data.table_id, customer_ref: 'T05-RUNTIME' });
    }
    throw new Error('改桌事件不应触发其他请求');
  });
  const page = createCartPage(runtime, 3);

  page.onTableChange({ detail: { value: runtime.config.TABLE_OPTIONS.indexOf(5) } });
  await drainMicrotasks();

  assert.equal(runtime.calls.length, 1);
  assert.equal(runtime.calls[0].method, 'POST');
  assert.equal(runtime.calls[0].url, runtime.config.BASE_URL + '/api/customer/table');
  assert.equal(runtime.calls[0].data.table_id, 5);
  assert.equal(runtime.calls[0].data.customer_token, OLD_TOKEN);
  assert.equal(page.data.table, 5);
  assert.equal(page.data.tableIndex, 4);
  assert.equal(page.data.tableSyncing, false);
  assert.equal(runtime.store.getTable(), 5);
  assert.equal(runtime.app.globalData.tableId, 5);
  assert.equal(runtime.modals.length, 0);
});

test('改桌同步期间拦住提交，延迟回包后只按最终桌号下单', async function () {
  const tableB = deferred();
  const tableCalls = [];
  const runtime = createRuntime(function (call) {
    if (call.method === 'POST' && isPath(call, '/api/customer/table')) {
      tableCalls.push(call.data.table_id);
      if (tableCalls.length === 1) { return { promise: tableB.promise }; }
      return ok({ table_id: call.data.table_id, customer_ref: 'T05-B' });
    }
    if (call.method === 'POST' && isPath(call, '/api/customer/orders')) {
      return ok({ order_no: 'OD-TABLE-B' });
    }
    throw new Error('改桌竞态测试出现未知请求');
  });
  const page = createCartPage(runtime, 1);

  page.onTableChange({ detail: { value: runtime.config.TABLE_OPTIONS.indexOf(2) } });
  assert.equal(page.data.tableSyncing, true);
  page.submit();
  page.placeOrder();
  await drainMicrotasks();
  assert.equal(runtime.modals.length, 0, '同步中不应弹出旧桌号确认框');
  assert.deepEqual(tableCalls, [2], '提交不得并发发起旧桌号同步');
  assert.equal(runtime.calls.some(function (call) { return isPath(call, '/api/customer/orders'); }), false);

  tableB.resolve(ok({ table_id: 2, customer_ref: 'T05-B' }));
  await drainMicrotasks();
  assert.equal(page.data.table, 2);
  assert.equal(page.data.tableSyncing, false);
  await page.placeOrder();
  await drainMicrotasks();

  const orders = runtime.calls.filter(function (call) { return isPath(call, '/api/customer/orders'); });
  assert.deepEqual(tableCalls, [2, 2]);
  assert.equal(orders.length, 1);
  assert.equal(orders[0].data.table_id, 2);
  assert.equal(runtime.store.getTable(), 2);
});

test('连续改桌按代次串行执行且旧回包不覆盖最新选择', async function () {
  const tableB = deferred();
  const tableA = deferred();
  const tableCalls = [];
  const runtime = createRuntime(function (call) {
    if (call.method === 'POST' && isPath(call, '/api/customer/table')) {
      tableCalls.push(call.data.table_id);
      if (tableCalls.length === 1) { return { promise: tableB.promise }; }
      if (tableCalls.length === 2) { return { promise: tableA.promise }; }
      return ok({ table_id: call.data.table_id });
    }
    throw new Error('连续改桌测试出现未知请求');
  });
  const page = createCartPage(runtime, 1);

  const pendingB = page.onTableChange({ detail: { value: runtime.config.TABLE_OPTIONS.indexOf(2) } });
  const pendingA = page.onTableChange({ detail: { value: runtime.config.TABLE_OPTIONS.indexOf(1) } });
  assert.deepEqual(tableCalls, [2], '同一时刻只能有一个改桌请求在途');
  tableB.resolve(ok({ table_id: 2 }));
  await pendingB;
  await drainMicrotasks();
  assert.deepEqual(tableCalls, [2, 1], '最新选择应在前一个请求结束后发送');
  assert.equal(page.data.tableSyncing, true);
  tableA.resolve(ok({ table_id: 1 }));
  await pendingA;
  await drainMicrotasks();
  assert.equal(page.data.table, 1);
  assert.equal(runtime.store.getTable(), 1);
  assert.equal(page.data.tableSyncing, false);
});

test('改桌失败后 placeOrder 不下单', async function () {
  const runtime = createRuntime(function (call) {
    if (call.method === 'POST' && isPath(call, '/api/customer/table')) {
      return http(503, 'table service unavailable');
    }
    throw new Error('改桌失败时不应请求下单接口');
  });
  const page = createCartPage(runtime, 3);

  page.onTableChange({ detail: { value: runtime.config.TABLE_OPTIONS.indexOf(6) } });
  await drainMicrotasks();
  page.placeOrder();
  await drainMicrotasks();

  const tableCalls = runtime.calls.filter(function (call) { return isPath(call, '/api/customer/table'); });
  assert.equal(runtime.calls.some(function (call) { return isPath(call, '/api/customer/orders'); }), false);
  assert.deepEqual(tableCalls.map(function (call) { return call.data.table_id; }), [6, 3]);
  assert.equal(page.data.table, 3);
  assert.equal(page.data.submitting, false);
  assert.equal(page.data.tableSyncing, false);
  assert.equal(runtime.modals[0].title, '改桌未成功');
  assert.equal(runtime.modals[1].title, '下单未成功');
});

test('placeOrder 先同步桌号，再 POST /api/customer/orders', async function () {
  const runtime = createRuntime(function (call) {
    if (call.method === 'POST' && isPath(call, '/api/customer/table')) {
      return ok({ table_id: call.data.table_id, customer_ref: 'T05-ORDER' });
    }
    if (call.method === 'POST' && isPath(call, '/api/customer/orders')) {
      return ok({ order_no: 'OD-RUNTIME-1' });
    }
    throw new Error('下单流程出现未知请求');
  });
  const page = createCartPage(runtime, 5);

  page.placeOrder();
  await drainMicrotasks();

  assert.deepEqual(runtime.calls.map(function (call) { return call.url; }), [
    runtime.config.BASE_URL + '/api/customer/table',
    runtime.config.BASE_URL + '/api/customer/orders'
  ]);
  assert.equal(runtime.calls[0].data.table_id, 5);
  const order = runtime.calls[1];
  assert.equal(order.method, 'POST');
  assert.equal(order.data.table_id, 5);
  assert.equal(order.data.customer_token, OLD_TOKEN);
  assert.equal(
    JSON.stringify(order.data.items),
    JSON.stringify(CART.map(function (row) { return { code: row.code, qty: row.qty }; }))
  );
  assert.equal(typeof order.data.client_event_id, 'string');
  assert.ok(order.data.client_event_id.length > 0);
  assert.equal(runtime.storage.has(PENDING_KEY), false);
  assert.equal(runtime.store.getCart().length, 0);
  assert.equal(page.data.rows.length, 0);
  assert.equal(page.data.submitting, false);
  assert.equal(runtime.toasts[0].title, '下单成功 OD-RUNTIME-1');
  assert.equal(runtime.timers.length, 1);
});

test('同一快照复用 client_event_id，不同快照被阻止且不覆盖旧 pending', async function () {
  const runtime = createRuntime(function (call) {
    if (call.method === 'POST' && isPath(call, '/api/customer/table')) {
      return ok({ table_id: call.data.table_id, customer_ref: 'T-RUNTIME' });
    }
    if (call.method === 'POST' && isPath(call, '/api/customer/orders')) {
      // 5xx 可能已落单，按真实页面逻辑保留 storage 中的快照，便于再次确认。
      return http(500, 'temporary order failure');
    }
    throw new Error('快照测试出现未知请求');
  });
  const page = createCartPage(runtime, 3);

  async function submit() {
    page.placeOrder();
    await drainMicrotasks();
    const orders = runtime.calls.filter(function (call) { return isPath(call, '/api/customer/orders'); });
    const order = orders[orders.length - 1];
    assert.ok(order, '应发出下单请求');
    const pending = runtime.storage.get(PENDING_KEY);
    assert.ok(pending && typeof pending === 'object', '失败后应保留持久化快照');
    assert.equal(pending.event_id, order.data.client_event_id);
    assert.equal(pending.base_url, runtime.api.getBaseUrl());
    assert.equal(pending.customer_token, OLD_TOKEN);
    assert.equal(JSON.stringify(pending.items), JSON.stringify(CART.map(function (row) {
      return { code: row.code, qty: row.qty };
    })));
    assert.equal(page.data.submitting, false);
    return pending;
  }

  async function assertBlocked(beforeOrders) {
    await submit();
    const orders = runtime.calls.filter(function (call) { return isPath(call, '/api/customer/orders'); });
    assert.equal(orders.length, beforeOrders, '不同快照不得覆盖未确认订单');
    assert.equal(JSON.stringify(runtime.storage.get(PENDING_KEY)), JSON.stringify(first));
    assert.equal(runtime.modals[runtime.modals.length - 1].title, '上次下单待确认');
  }

  const first = await submit();
  const repeated = await submit();
  assert.equal(repeated.snapshot, first.snapshot);
  assert.equal(repeated.event_id, first.event_id);
  assert.equal(runtime.randomCalls(), 1);

  runtime.store.changeQty('D002', 1);
  page.refresh();
  await assertBlocked(2);

  runtime.store.setCart(runtime.store.getCart().concat({
    code: 'D003', name: '青菜', price: 12, qty: 1, category: '素菜', estimate_minutes: 6
  }));
  page.refresh();
  await assertBlocked(2);

  page.onTableChange({ detail: { value: runtime.config.TABLE_OPTIONS.indexOf(4) } });
  await drainMicrotasks();
  await assertBlocked(2);

  // 恢复原快照后，即使仅调整存储顺序，仍复用原事件号。
  runtime.store.setCart(CART.map(function (row) { return Object.assign({}, row); }).reverse());
  page.onTableChange({ detail: { value: runtime.config.TABLE_OPTIONS.indexOf(3) } });
  await drainMicrotasks();
  page.refresh();
  const restored = await submit();
  assert.equal(restored.snapshot, first.snapshot);
  assert.equal(restored.event_id, first.event_id);
  assert.equal(runtime.randomCalls(), 1);
  assert.equal(runtime.calls.filter(function (call) { return isPath(call, '/api/customer/orders'); }).length, 3);
});

test('客诉双击只提交一次，网络失败保留同一事件号', async function () {
  const runtime = createRuntime(function (call) {
    if (call.method === 'POST' && isPath(call, '/api/customer/guest/complaints')) {
      return networkFailure();
    }
    throw new Error('客诉测试出现未知请求');
  });
  runtime.storage.set(runtime.config.KEYS.TOKEN, OLD_TOKEN);
  runtime.load(SERVICE_FILE);
  const page = Object.assign({}, runtime.pageDefinition());
  page.data = JSON.parse(JSON.stringify(runtime.pageDefinition().data));
  page.setData = function (patch) { Object.assign(this.data, patch); };
  page.data.text = '菜里有异物，要求核实';

  page.submit();
  page.submit();
  await drainMicrotasks();
  let writes = runtime.calls.filter(function (call) { return isPath(call, '/api/customer/guest/complaints'); });
  assert.equal(writes.length, 1);
  assert.ok(writes[0].data.client_event_id);

  page.data.text = '菜里有异物，要求核实';
  page.submit();
  await drainMicrotasks();
  writes = runtime.calls.filter(function (call) { return isPath(call, '/api/customer/guest/complaints'); });
  assert.equal(writes.length, 2);
  assert.equal(writes[1].data.client_event_id, writes[0].data.client_event_id);
});

test('客诉待确认记录绑定后端与令牌且模糊失败不得跨上下文重试', async function () {
  let complaintWrites = 0;
  const runtime = createRuntime(function (call) {
    if (call.method === 'POST' && isPath(call, '/api/customer/guest/complaints')) {
      complaintWrites += 1;
      if (complaintWrites === 1) { return networkFailure(); }
      return ok({ complaint_no: 'C-BOUND-1', state: 'submitted', actions: [], urgent: [] });
    }
    if (call.method === 'GET' && isPath(call, '/api/customer/guest/profile')) {
      return ok({ portrait: { portrait: '', facts: {} } });
    }
    if (call.method === 'GET' && isPath(call, '/api/customer/guest/complaints')) {
      return ok({ complaints: [] });
    }
    if (call.method === 'GET' && isPath(call, '/api/customer/orders')) {
      return ok({ orders: [] });
    }
    throw new Error('客诉上下文测试出现未知请求');
  });
  runtime.storage.set(runtime.config.KEYS.TOKEN, OLD_TOKEN);
  const page = createPage(runtime, SERVICE_FILE);
  page.onLoad();
  await drainMicrotasks();
  page.data.text = '菜里有异物，要求核实';
  await page.submit();
  const draftKey = runtime.config.KEYS.COMPLAINT_DRAFT;
  const firstDraft = JSON.parse(JSON.stringify(runtime.storage.get(draftKey)));
  const originalBase = runtime.api.getBaseUrl();
  assert.equal(firstDraft.base_url, originalBase);
  assert.equal(firstDraft.customer_token, OLD_TOKEN);
  assert.ok(firstDraft.event_id);
  page.onUnload();

  const restored = createPage(runtime, SERVICE_FILE);
  restored.onLoad();
  await drainMicrotasks();
  runtime.api.setToken(NEW_TOKEN);
  await restored.submit();
  assert.equal(complaintWrites, 1, '顾客令牌变化后不得重发');
  assert.equal(runtime.modals[runtime.modals.length - 1].title, '待确认提交属于旧会话或旧服务');

  runtime.api.setToken(OLD_TOKEN);
  runtime.api.setBaseUrl(STALE_BASE);
  await restored.submit();
  assert.equal(complaintWrites, 1, '后端地址变化后不得重发');
  assert.equal(runtime.storage.get(draftKey).event_id, firstDraft.event_id);

  runtime.api.setBaseUrl(originalBase);
  await restored.submit();
  const writes = runtime.calls.filter(function (call) {
    return call.method === 'POST' && isPath(call, '/api/customer/guest/complaints');
  });
  assert.equal(writes.length, 2);
  assert.equal(writes[1].url, originalBase + '/api/customer/guest/complaints');
  assert.equal(writes[1].data.client_event_id, firstDraft.event_id);
  assert.equal(runtime.storage.has(draftKey), false);
});

test('客诉模糊失败离页重启后恢复草稿、锁定编辑且拒绝改内容重试', async function () {
  let complaintWrites = 0;
  const runtime = createRuntime(function (call) {
    if (call.method === 'POST' && isPath(call, '/api/customer/guest/complaints')) {
      complaintWrites += 1;
      if (complaintWrites === 1) { return networkFailure(); }
      return ok({ complaint_no: 'C-RESTART-1', state: 'submitted', actions: [], urgent: [] });
    }
    if (call.method === 'GET' && isPath(call, '/api/customer/guest/profile')) {
      return ok({ portrait: { portrait: '', facts: {} } });
    }
    if (call.method === 'GET' && isPath(call, '/api/customer/guest/complaints')) {
      return ok({ complaints: [] });
    }
    if (call.method === 'GET' && isPath(call, '/api/customer/orders')) {
      return ok({ orders: [] });
    }
    throw new Error('客诉重启测试出现未知请求');
  });
  runtime.storage.set(runtime.config.KEYS.TOKEN, OLD_TOKEN);
  const page = createPage(runtime, SERVICE_FILE);
  page.onLoad();
  await drainMicrotasks();
  page.data.text = '菜里有异物，要求核实';
  page.data.evidenceText = '现场照片已交服务员';
  await page.submit();
  assert.equal(page.data.complaintPending, true);
  const draftKey = runtime.config.KEYS.COMPLAINT_DRAFT;
  const firstDraft = JSON.parse(JSON.stringify(runtime.storage.get(draftKey)));
  assert.ok(firstDraft.event_id);
  assert.equal(firstDraft.payload_snapshot, JSON.stringify(firstDraft.payload));

  page.onTextInput({ detail: { value: '离页前也不能修改' } });
  page.onEvidenceInput({ detail: { value: '修改证据' } });
  page.onRefundChange({ detail: { value: true } });
  assert.equal(page.data.text, '菜里有异物，要求核实');
  assert.equal(page.data.evidenceText, '现场照片已交服务员');
  assert.equal(page.data.wantsRefund, false);
  page.onUnload();

  const restored = createPage(runtime, SERVICE_FILE);
  restored.onLoad();
  await drainMicrotasks();
  assert.equal(restored.data.complaintPending, true);
  assert.equal(restored.data.text, firstDraft.payload.text);
  assert.equal(restored.data.evidenceText, '现场照片已交服务员');
  restored.data.text = '重启后手动改内容也不能复用旧事件号';
  await restored.submit();
  assert.equal(complaintWrites, 1, '内容变化不得发出第二次请求');
  assert.equal(runtime.storage.get(draftKey).event_id, firstDraft.event_id);
  assert.equal(runtime.modals[runtime.modals.length - 1].title, '待确认内容已变化');

  restored.data.text = firstDraft.payload.text;
  await restored.submit();
  const writes = runtime.calls.filter(function (call) {
    return call.method === 'POST' && isPath(call, '/api/customer/guest/complaints');
  });
  assert.equal(writes.length, 2);
  assert.equal(writes[1].data.client_event_id, firstDraft.event_id);
  assert.deepEqual(writes[1].data, writes[0].data);
  assert.equal(runtime.storage.has(draftKey), false);
  assert.equal(restored.data.complaintPending, false);
});

test('订单 pending 在会话或后端变化时清除且 resetSession 同步清理', async function () {
  const runtime = createRuntime(function () { return ok({}); });
  const keys = runtime.config.KEYS;
  runtime.storage.set(keys.TOKEN, OLD_TOKEN);
  const pending = { snapshot: 'snap', event_id: 'event', base_url: runtime.api.getBaseUrl(),
    customer_token: OLD_TOKEN };
  runtime.storage.set(PENDING_KEY, pending);
  runtime.api.setBaseUrl('http://new-backend.invalid:8848');
  assert.equal(runtime.storage.has(PENDING_KEY), false);
  assert.equal(runtime.storage.get(keys.TOKEN), OLD_TOKEN);

  runtime.storage.set(PENDING_KEY, pending);
  runtime.api.setToken(NEW_TOKEN);
  assert.equal(runtime.storage.has(PENDING_KEY), false);

  runtime.storage.set(PENDING_KEY, pending);
  runtime.store.resetSession();
  assert.equal(runtime.storage.has(PENDING_KEY), false);
  assert.equal(runtime.storage.has(keys.TOKEN), false);
});

test('购物车拒绝已绑定的旧会话或旧后端 pending，不允许复用事件号', async function () {
  for (const change of ['session', 'backend']) {
    const runtime = createRuntime(function (call) {
      if (call.method === 'POST' && isPath(call, '/api/customer/table')) {
        return ok({ table_id: call.data.table_id, customer_ref: 'T03-CURRENT' });
      }
      if (call.method === 'POST' && isPath(call, '/api/customer/orders')) {
        return ok({ order_no: 'OD-NEW-SESSION' });
      }
      throw new Error('pending 上下文测试出现未知请求');
    });
    const page = createCartPage(runtime, 3);
    const stale = {
      snapshot: page.snapshotOf(3, CART), event_id: 'old-event', table_id: 3,
      items: CART.map(function (row) { return { code: row.code, qty: row.qty }; }),
      base_url: change === 'backend' ? STALE_BASE : runtime.api.getBaseUrl(),
      customer_token: change === 'session' ? 'other-token' : OLD_TOKEN
    };
    runtime.storage.set(PENDING_KEY, stale);
    page.refresh();
    assert.equal(runtime.storage.has(PENDING_KEY), false, change + ' 变化应清除旧 pending');
    assert.equal(page.data.pendingOrder, null);
    await page.placeOrder();
    const orders = runtime.calls.filter(function (call) { return isPath(call, '/api/customer/orders'); });
    assert.equal(orders.length, 1);
    assert.notEqual(orders[0].data.client_event_id, stale.event_id);
  }
});

test('旧版未绑定 pending 可核对匹配订单或显式放弃，不自动重发', async function () {
  const runtime = createRuntime(function (call) {
    if (call.method === 'GET' && isPath(call, '/api/customer/orders')) {
      return ok({ orders: [{
        order_no: 'OD-VERIFIED', table_id: 3,
        items: CART.map(function (row) {
          return { dish_code: row.code, qty: row.qty };
        })
      }] });
    }
    throw new Error('核对 pending 不应自动下单或改桌');
  });
  const page = createCartPage(runtime, 3);
  const stale = {
    snapshot: page.snapshotOf(3, CART), event_id: 'legacy-event', table_id: 3,
    items: CART.map(function (row) { return { code: row.code, qty: row.qty }; })
  };
  runtime.storage.set(PENDING_KEY, stale);
  page.refresh();
  assert.equal(page.data.pendingOrder.stale, true);
  assert.equal(runtime.storage.has(PENDING_KEY), true);
  await page.verifyPending();
  assert.equal(runtime.storage.has(PENDING_KEY), false);
  assert.equal(runtime.modals[runtime.modals.length - 1].title, '已核对到订单');
  assert.equal(runtime.calls.filter(function (call) {
    return call.method === 'POST' && isPath(call, '/api/customer/orders');
  }).length, 0);

  runtime.storage.set(PENDING_KEY, stale);
  page.refresh();
  page.discardPending();
  const discard = runtime.modals[runtime.modals.length - 1];
  assert.equal(discard.title, '放弃待确认订单');
  discard.success({ confirm: true });
  assert.equal(runtime.storage.has(PENDING_KEY), false);
});

test('通知按已读游标请求，cursor_reset 后重取再计算未读', async function () {
  const runtime = createRuntime(function (call) {
    if (call.method !== 'GET' || !isPath(call, '/api/customer/notifications')) {
      throw new Error('通知测试出现未知请求');
    }
    if (call.data.since === 7) {
      return ok({ notifications: [{ seq: 8, message: '增量消息', time: '', kind: 'order' }] });
    }
    throw new Error('首次通知请求未使用已读游标');
  });
  runtime.store.setReadSeq(7);
  const page = createPage(runtime, NOTIFICATIONS_FILE);
  await page.load();
  const notes = runtime.calls.filter(function (call) {
    return isPath(call, '/api/customer/notifications');
  });
  assert.equal(notes[0].data.since, 7);
  assert.equal(page.data.unread, 1);
  assert.equal(runtime.store.getReadSeq(), 8);

  const resetRuntime = createRuntime(function (call) {
    if (call.method !== 'GET' || !isPath(call, '/api/customer/notifications')) {
      throw new Error('通知游标重置测试出现未知请求');
    }
    if (call.data.since === 99) {
      return ok({ cursor_reset: true, resume_from: 4, notifications: [] });
    }
    if (call.data.since === 4) {
      return ok({ notifications: [
        { seq: 5, message: '消息五', time: '', kind: 'order' },
        { seq: 6, message: '消息六', time: '', kind: 'order' }
      ] });
    }
    throw new Error('cursor_reset 未按 resume_from 重取');
  });
  resetRuntime.store.setReadSeq(99);
  const resetPage = createPage(resetRuntime, NOTIFICATIONS_FILE);
  await resetPage.load();
  const resetCalls = resetRuntime.calls.filter(function (call) {
    return isPath(call, '/api/customer/notifications');
  });
  assert.deepEqual(resetCalls.map(function (call) { return call.data.since; }), [99, 4]);
  assert.equal(resetPage.data.unread, 2);
  assert.deepEqual(resetPage.data.rows.map(function (row) { return row.seq; }), [6, 5]);
  assert.equal(resetRuntime.store.getReadSeq(), 6);
});

test('通知空增量保留历史，cursor_reset 才整体重建游标与列表', async function () {
  let reset = false;
  let emptyReset = false;
  const runtime = createRuntime(function (call) {
    if (call.method !== 'GET' || !isPath(call, '/api/customer/notifications')) {
      throw new Error('通知增量测试出现未知请求');
    }
    if (call.data.since === 8 && !reset) {
      return ok({ notifications: [{ seq: 8, message: '历史消息', time: '', kind: 'order' }] });
    }
    if (call.data.since === 8 && reset) {
      return ok({ notifications: [{ seq: 9, message: '新增消息', time: '', kind: 'order' }] });
    }
    if (call.data.since === 9 && reset && !emptyReset) {
      return ok({ cursor_reset: true, resume_from: 0, notifications: [] });
    }
    if (call.data.since === 0 && !emptyReset) {
      return ok({ notifications: [{ seq: 1, message: '重置消息', time: '', kind: 'order' }] });
    }
    if (call.data.since === 1 && emptyReset) {
      return ok({ cursor_reset: true, resume_from: 0, notifications: [] });
    }
    if (call.data.since === 0 && emptyReset) { return ok({ notifications: [] }); }
    throw new Error('通知增量请求游标不正确: ' + call.data.since);
  });
  runtime.store.setReadSeq(8);
  const page = createPage(runtime, NOTIFICATIONS_FILE);

  await page.load();
  await page.load();
  assert.deepEqual(page.data.rows.map(function (row) { return row.seq; }), [8], '空增量不得清空历史');
  reset = true;
  await page.load();
  assert.deepEqual(page.data.rows.map(function (row) { return row.seq; }), [9, 8], '增量应合并去重');
  await page.load();
  assert.deepEqual(page.data.rows.map(function (row) { return row.seq; }), [1], 'cursor_reset 应使用恢复点重建');
  assert.equal(page.data.unread, 1);
  assert.equal(runtime.store.getReadSeq(), 1);

  emptyReset = true;
  await page.load();
  assert.deepEqual(page.data.rows, [], '重置后的真实空全量可以清空历史');
  assert.equal(runtime.store.getReadSeq(), 0);
});

test('客诉图片串行上传且保持选择顺序，上传中禁止提交', async function () {
  const runtime = createRuntime(function () { return ok({}); });
  runtime.load(SERVICE_FILE);
  const page = Object.assign({}, runtime.pageDefinition());
  page.data = JSON.parse(JSON.stringify(runtime.pageDefinition().data));
  page.setData = function (patch) { Object.assign(this.data, patch); };
  page.data.text = '菜里有异物，要求核实';

  page.uploadImages(['/tmp/1.jpg', '/tmp/2.jpg', '/tmp/3.jpg']);
  assert.equal(runtime.uploads.length, 1, '同一时刻只允许一个上传');
  page.submit();
  assert.equal(runtime.calls.length, 0, '上传中不能提交');
  for (let i = 0; i < 3; i += 1) {
    const upload = runtime.uploads[i];
    assert.equal(upload.filePath, '/tmp/' + (i + 1) + '.jpg');
    upload.success({ statusCode: 200, data: JSON.stringify({ ok: true, url: '/api/image/' + (i + 1) }) });
    upload.complete();
    assert.equal(runtime.uploads.length, Math.min(i + 2, 3));
  }
  assert.deepEqual(page.data.evidenceImages, [1, 2, 3].map(function (i) {
    return runtime.api.getBaseUrl() + '/api/image/' + i;
  }));
});

(async function run() {
  let failures = 0;
  for (const item of tests) {
    try {
      await item.fn();
      console.log('PASS ' + item.name);
    } catch (err) {
      failures += 1;
      console.error('FAIL ' + item.name);
      console.error(err && err.stack ? err.stack : err);
    }
  }
  const exitCode = failures ? 1 : 0;
  console.log('\n' + (tests.length - failures) + '/' + tests.length + ' 测试通过；退出码 ' + exitCode);
  process.exitCode = exitCode;
})().catch(function (err) {
  console.error(err && err.stack ? err.stack : err);
  process.exitCode = 1;
});
