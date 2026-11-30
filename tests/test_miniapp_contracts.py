"""小程序状态、食安结论与网络自检的回归契约。"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[1]


def _node(source: str):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js 不可用")
    if "await " in source:
        source = "async function __run() {\n" + source + \
                 "\n}\n__run().catch(function (err) { console.error(err); process.exitCode = 1; });"
    proc = subprocess.run(
        [node, "-e", source], cwd=ROOT, text=True, encoding="utf-8",
        capture_output=True, timeout=15,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def test_ready状态映射与进度不倒退():
    result = _node("""
const f = require('./miniapp/utils/format.js');
const ready = f.decorateItem({state:'ready', dish_code:'D-QJRS'});
const cooking = f.decorateItem({state:'cooking', dish_code:'D-QJRS'});
console.log(JSON.stringify({ready, cooking}));
""")
    assert result["ready"]["state_label"] == "已出锅"
    assert result["ready"]["stage"] == 4
    assert result["ready"]["percent"] > result["cooking"]["percent"]


def test_检测结论不使用合格子串推断():
    values = ["合格", "不合格", "未检测", "", None, "异常值", False, {"qualified": False}]
    result = _node(f"""
const f = require('./miniapp/utils/format.js');
const values = {json.dumps(values, ensure_ascii=False)};
console.log(JSON.stringify(values.map(f.inspectionState)));
""")
    assert [row["state"] for row in result] == [
        "qualified", "failed", "pending", "pending", "pending", "unknown", "failed", "failed",
    ]
    assert result[1]["tone"] == "danger"
    assert all(row["tone"] != "ok" for row in result[1:])


def test_购物车快照绑定桌号和菜品数量():
    # 用 VM 捕获 Page 定义，避免加载真实 api/wx 副作用。
    result = _node("""
let page;
global.Page = function (definition) { page = definition; };
global.wx = {getStorageSync: function () { return ''; }};
global.getApp = function () { return null; };
require('./miniapp/pages/cart/cart.js');
const a = page.snapshotOf(3, [{code:'D-QJRS', qty:1}, {code:'D-HSJR', qty:2}]);
const reordered = page.snapshotOf(3, [{code:'D-HSJR', qty:2}, {code:'D-QJRS', qty:1}]);
const changedQty = page.snapshotOf(3, [{code:'D-QJRS', qty:2}, {code:'D-HSJR', qty:2}]);
const changedTable = page.snapshotOf(5, [{code:'D-QJRS', qty:1}, {code:'D-HSJR', qty:2}]);
console.log(JSON.stringify({a, reordered, changedQty, changedTable}));
""")
    assert result["a"] == result["reordered"]
    assert result["a"] != result["changedQty"]
    assert result["a"] != result["changedTable"]


def test_默认服务地址不能指向手机自身():
    result = _node("console.log(JSON.stringify(require('./miniapp/config.js')))")
    assert result["BASE_URL"] not in ("http://127.0.0.1:8848", "http://localhost:8848")


def test_网络自检以小程序实际地址为通过判据(monkeypatch, capsys):
    from tools import miniapp_netcheck as check

    monkeypatch.setattr(check, "_config_base_url", lambda: "http://10.0.0.8:8848")
    monkeypatch.setattr(check, "_lan_ip", lambda: "192.168.1.8")
    monkeypatch.setattr(check, "_check_port", lambda *args: False)
    monkeypatch.setattr(check, "_http", lambda url: (False, "模拟不可达"))
    assert check.main() == 1
    assert "小程序实际地址不可访问" in capsys.readouterr().out


def test_网络自检不因本地诊断通过而放行错误远程地址(monkeypatch, capsys):
    from tools import miniapp_netcheck as check

    monkeypatch.setattr(check, "_config_base_url", lambda: "http://10.0.0.8:8848")
    monkeypatch.setattr(check, "_lan_ip", lambda: "192.168.1.8")
    monkeypatch.setattr(check, "_check_port", lambda *args: True)
    monkeypatch.setattr(check, "_http", lambda url: ("10.0.0.8" not in url, "本地模拟通过"))
    assert check.main() == 1
    assert "小程序实际地址不可访问" in capsys.readouterr().out


@pytest.mark.parametrize("source, expected", [
    ("const BASE_URL = 'http://10.0.0.8:8848/';", "http://10.0.0.8:8848"),
    ('const BASE_URL = "https://example.test";', "https://example.test"),
    ("const PROD_BASE_URL = 'http://10.0.0.8:8848';\nconst BASE_URL = PROD_BASE_URL;",
     "http://10.0.0.8:8848"),
    ('const PROD_BASE_URL = "https://example.test";\nconst BASE_URL = PROD_BASE_URL;',
     "https://example.test"),
])
def test_base_url解析支持字面量与别名(source, expected):
    from tools.miniapp_check import resolve_base_url

    assert resolve_base_url(source) == expected


def test_三个小程序工具按同一规则解析base_url(tmp_path, monkeypatch):
    from tools import miniapp_check, miniapp_cloud_check, miniapp_netcheck

    config = tmp_path / "miniapp" / "config.js"
    config.parent.mkdir()
    config.write_text(
        'const PROD_BASE_URL = "https://example.test";\n'
        'const BASE_URL = PROD_BASE_URL;\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(miniapp_cloud_check, "CONFIG_JS", config)
    monkeypatch.setattr(miniapp_netcheck, "ROOT", tmp_path)

    assert miniapp_check.config_base_url(config) == "https://example.test"
    assert miniapp_cloud_check.config_base_url() == "https://example.test"
    assert miniapp_netcheck._config_base_url() == "https://example.test"


def test_sync_base_url替换完整别名rhs且保留其它声明(tmp_path, monkeypatch):
    from tools import miniapp_check

    config = tmp_path / "miniapp" / "config.js"
    config.parent.mkdir()
    config.write_text(
        'const PROD_BASE_URL = "http://old.test";\n'
        'const BASE_URL = PROD_BASE_URL; // 保留注释\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(miniapp_check, "ROOT", tmp_path)

    message = miniapp_check._sync_base_url("http://10.0.0.8:8848")
    text = config.read_text(encoding="utf-8")
    assert "http://old.test → http://10.0.0.8:8848" in message
    assert 'const PROD_BASE_URL = "http://old.test";' in text
    assert "const BASE_URL = 'http://10.0.0.8:8848'; // 保留注释" in text
    assert "PROD_BASE_URL;" not in text.split("const BASE_URL", 1)[1]


def test_sync_base_url地址不变时不写盘(tmp_path, monkeypatch):
    from tools import miniapp_check

    config = tmp_path / "miniapp" / "config.js"
    config.parent.mkdir()
    source = ('const PROD_BASE_URL = "http://10.0.0.8:8848";\n'
              'const BASE_URL = PROD_BASE_URL;\n')
    config.write_text(source, encoding="utf-8")
    monkeypatch.setattr(miniapp_check, "ROOT", tmp_path)

    assert "无需改动" in miniapp_check._sync_base_url("http://10.0.0.8:8848")
    assert config.read_text(encoding="utf-8") == source


def test_miniapp_check在gbk控制台转义不可编码字符并保留退出码():
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "gbk"
    env.pop("PYTHONUTF8", None)
    child = (
        f"import sys; sys.path.insert(0, {str(ROOT)!r}); "
        "from tools.miniapp_check import Report; "
        "r = Report(); r.check(False, '中文检查', '细节'); "
        "raise SystemExit(r.summary())"
    )
    proc = subprocess.run(
        [sys.executable, "-c", child], cwd=ROOT, env=env,
        capture_output=True, text=True, encoding="gbk", errors="replace", timeout=15,
    )
    assert proc.returncode == 1
    assert "miniapp_check" in proc.stdout
    assert "\\u274c" in proc.stdout
    assert "UnicodeEncodeError" not in proc.stdout + proc.stderr


def test_miniapp_check_serve_db_argument_order_initializes_workdir_first(tmp_path, monkeypatch):
    import socket
    import time
    import urllib.request
    from types import SimpleNamespace

    from tools import miniapp_check
    import kitchen.api as kitchen_api

    monkeypatch.setattr(miniapp_check, "ROOT", tmp_path)
    for name in ("check_files", "check_pages", "check_contract", "check_visual", "check_smoke"):
        monkeypatch.setattr(miniapp_check, name, lambda report: None)
    monkeypatch.setattr(miniapp_check, "_sync_base_url", lambda url: "probe")

    db_paths = []
    stopped = []

    def make_state(var_dir, db_path=None, **kwargs):
        db_paths.append(db_path)
        return SimpleNamespace(var_dir=var_dir)

    class Server:
        def start(self):
            pass

        def stop(self):
            stopped.append(True)

    class Probe:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def settimeout(self, value):
            pass

        def connect_ex(self, address):
            return 1

    class Response:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

    class Opener:
        def open(self, url, timeout):
            return Response()

    monkeypatch.setitem(sys.modules, "api_support", SimpleNamespace(make_state=make_state))
    monkeypatch.setattr(kitchen_api, "create_server",
                        lambda state, host, port, secret: Server())
    monkeypatch.setattr(socket, "socket", lambda *args, **kwargs: Probe())
    monkeypatch.setattr(urllib.request, "build_opener", lambda *args: Opener())

    def interrupt(_):
        raise KeyboardInterrupt

    monkeypatch.setattr(time, "sleep", interrupt)
    assert miniapp_check.main(["--serve", "--db"]) == 0
    assert miniapp_check.main(["--db", "--serve"]) == 0
    expected = tmp_path / ".local/tmp/miniapp-serve/runtime.db"
    assert db_paths == [expected, expected]
    assert len(stopped) == 2


_MINIAPP_VM_HELPER = r"""
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
function deferred() {
  let resolve, reject;
  const promise = new Promise((res, rej) => { resolve = res; reject = rej; });
  return { promise, resolve, reject };
}
async function flush() {
  for (let i = 0; i < 40; i += 1) { await Promise.resolve(); }
}
function loadPage(filename, mocks, wx) {
  let definition;
  const storage = new Map();
  const environment = Object.assign({
    Page: function (value) { definition = value; },
    getApp: function () { return null; },
    console: console,
    setTimeout: function () { return 1; },
    wx: Object.assign({
      getStorageSync: function (key) { return storage.has(key) ? storage.get(key) : ''; },
      setStorageSync: function (key, value) { storage.set(key, value); },
      removeStorageSync: function (key) { storage.delete(key); },
      showModal: function (opts) { if (opts.success) { opts.success({ confirm: true }); } },
      showToast: function () {},
      switchTab: function () {}
    }, wx || {})
  });
  const context = vm.createContext(environment);
  const cache = new Map();
  function load(absolute) {
    absolute = path.resolve(absolute);
    if (cache.has(absolute)) { return cache.get(absolute).exports; }
    const module = { exports: {} };
    cache.set(absolute, module);
    const source = fs.readFileSync(absolute, 'utf8');
    const wrapper = vm.runInContext(
      '(function (exports, require, module, __filename, __dirname) {\n' + source + '\n})',
      context, { filename: absolute }
    );
    const localRequire = function (request) {
      if (Object.prototype.hasOwnProperty.call(mocks, request)) { return mocks[request]; }
      let target = path.resolve(path.dirname(absolute), request);
      if (!target.endsWith('.js')) { target += '.js'; }
      return load(target);
    };
    wrapper.call(module.exports, module.exports, localRequire, module, absolute, path.dirname(absolute));
    return module.exports;
  }
  load(path.resolve(filename));
  if (!definition) { throw new Error('页面未调用 Page: ' + filename); }
  const page = Object.assign({}, definition);
  page.data = JSON.parse(JSON.stringify(definition.data));
  page.setData = function (patch) { Object.assign(this.data, patch); };
  page.storage = storage;
  return page;
}
function clone(value) { return JSON.parse(JSON.stringify(value)); }
"""


def test_溯源总体结论覆盖合格不合格未检测资质缺失过期与异常():
    result = _node(_MINIAPP_VM_HELPER + r"""
const page = loadPage('./miniapp/pages/trace/trace.js', {
  '../../utils/api.js': {}, '../../utils/store.js': {}
});
const ingredient = {
  name: '猪里脊', batch_no: 'ING-001', supplier: '鲜丰肉联厂', license_no: 'LIC-001',
  expire_at: '2099-01-01T00:00:00+08:00', expired: false,
  inspection: { '项目': '检疫', '结果': '合格', '检验员': '检验员', '报告': 'R1' }
};
const base = {
  batch_no: 'BATCH-001', supplier: '鲜丰肉联厂', license_no: 'LIC-001',
  qualifications: '["营业执照","食品生产许可证"]',
  inspection: { '检测': '合格', '检验员': '王组长', '项目': '农残' },
  produced_at: '2020-01-01T00:00:00+08:00',
  expire_at: '2099-01-01T00:00:00+08:00', expired: false, ingredients: [ingredient]
};
function overall(patch, shelfPatch, ingredientPatch) {
  const data = Object.assign({}, base, patch || {});
  if (ingredientPatch) {
    data.ingredients = [Object.assign({}, ingredient, ingredientPatch)];
  }
  const view = { shelf: Object.assign({ available: true, expired: false }, shelfPatch || {}) };
  return page.deriveOverall(data, view);
}
const rows = {
  qualified: overall(),
  qualifiedIngredient: overall(),
  noIngredients: overall({ ingredients: [] }),
  noBatch: overall({}, null, { batch_no: '' }),
  noSupplier: overall({}, null, { supplier: '未登记' }),
  noLicense: overall({}, null, { license_no: null }),
  noExpiry: overall({}, null, { expire_at: '' }),
  noInspection: overall({}, null, { inspection: {} }),
  metadataOnly: overall({}, null, { inspection: { '检验员': '王组长', '报告': 'R1' } }),
  failed: overall({ inspection: { '检测': '不合格' } }),
  falseResult: overall({ inspection: { '检测': false } }),
  booleanTrue: overall({ inspection: { '检测': true } }),
  conflictingFields: overall({ inspection: { '检测': '合格', '检验结果': '不合格' } }),
  conflictingObject: overall({ inspection: { '检测': { qualified: true, passed: false } } }),
  pending: overall({ inspection: { '检测': '未检测' } }),
  noQualification: overall({ qualifications: '[]' }),
  emptyQualificationObject: overall({ qualifications: [{}] }),
  serializedEmptyQualification: overall({ qualifications: '[{}]' }),
  serializedEmptyNestedQualification: overall({ qualifications: '["{}"]' }),
  expired: overall({ produced_at: '1990-01-01T00:00:00+08:00',
                     expire_at: '2000-01-01T00:00:00+08:00', expired: true }),
  abnormal: overall({ inspection: { '检测': '异常值' } }),
  failedWins: overall({ qualifications: null, inspection: { '检测': '不合格' } }),
  ingredientFailed: overall({}, null, { inspection: { '结果': '不合格' } })
};
const ingredientRows = page.buildIngredients([
  ingredient,
  Object.assign({}, ingredient, { inspection: { '结果': '不合格' } }),
  Object.assign({}, ingredient, { inspection: {} }),
  Object.assign({}, ingredient, { batch_no: '', inspection: { '结果': '合格' } })
]);
const conflictingData = Object.assign({}, base, {
  inspection: { '检测': '合格', '检验结果': '不合格' }
});
const conflictingView = { shelf: { available: true, expired: false } };
const detectionCheck = page.buildChecks(conflictingData, conflictingView)
  .filter(function (row) { return row.label === '检验检测'; })[0];
const detectionTimeline = page.buildTimeline(conflictingData)
  .filter(function (row) { return row.title === '检验检测'; })[0];
console.log(JSON.stringify({overall: rows, ingredientRows: ingredientRows,
  detectionCheck: detectionCheck, detectionTimeline: detectionTimeline}));
""")
    overall = result["overall"]
    ingredient_rows = result["ingredientRows"]
    assert overall["qualified"] == {"state": "passed", "label": "核验通过", "tone": "ok"}
    assert overall["qualifiedIngredient"] == {"state": "passed", "label": "核验通过", "tone": "ok"}
    assert overall["failed"]["state"] == "failed"
    assert overall["falseResult"]["state"] == "failed"
    assert overall["booleanTrue"]["state"] == "unknown"
    assert overall["conflictingFields"]["state"] == "failed"
    assert overall["conflictingObject"]["state"] == "failed"
    assert overall["pending"] == {"state": "unknown", "label": "无法判定", "tone": "warn"}
    assert overall["noQualification"]["state"] == "unknown"
    assert overall["emptyQualificationObject"]["state"] == "unknown"
    assert overall["serializedEmptyQualification"]["state"] == "unknown"
    assert overall["serializedEmptyNestedQualification"]["state"] == "unknown"
    assert all(overall[key]["state"] == "unknown" for key in (
        "noIngredients", "noBatch", "noSupplier", "noLicense", "noExpiry",
        "noInspection", "metadataOnly",
    ))
    assert overall["expired"]["state"] == "failed"
    assert overall["abnormal"]["state"] == "unknown"
    assert overall["failedWins"]["state"] == "failed"
    assert overall["ingredientFailed"]["state"] == "failed"
    assert all(row["tone"] != "ok" for key, row in overall.items()
               if key not in ("qualified", "qualifiedIngredient"))
    assert [(row["tone"], row["statusText"]) for row in ingredient_rows] == [
        ("ok", "可追溯"), ("danger", "检验不合格"),
        ("warn", "追溯资料不全"), ("warn", "追溯资料不全"),
    ]
    assert result["detectionCheck"]["tone"] == "danger"
    assert result["detectionTimeline"]["tone"] == "danger"
    assert "检验结果：不合格" in result["detectionCheck"]["detail"]
    assert "检验结果：不合格" in result["detectionTimeline"]["sub"]
    wxml = (ROOT / "miniapp/pages/trace/trace.wxml").read_text(encoding="utf-8")
    assert wxml.count("view.overall.tone") == 2
    assert "view.expired ? 'danger' : 'ok'" not in wxml
    assert '{{item.tone}} badge--sm">{{item.statusText}}' in wxml


def test_菜单乱序回包只保留最后一次请求():
    result = _node(_MINIAPP_VM_HELPER + r"""
const requests = [];
const page = loadPage('./miniapp/pages/menu/menu.js', {
  '../../utils/api.js': { request: function () { const d = deferred(); requests.push(d); return d.promise; } },
  '../../utils/store.js': {
    getTable: function () { return 3; }, pruneSoldOut: function () {},
    getCart: function () { return []; }, cartSummary: function () { return {qty: 0, money_text: '0.00'}; }
  },
  '../../utils/dish_images.js': {},
  '../../utils/menu_visual.js': { banner: {}, soldOutMask: {}, featured: {} }
});
const oldRequest = page.reload();
const newRequest = page.reload();
requests[1].resolve({ dishes: [{id: 2, code: 'NEW', name: '新菜单', category: '热菜'}] });
await newRequest;
requests[0].resolve({ dishes: [{id: 1, code: 'OLD', name: '旧菜单', category: '热菜'}] });
await oldRequest;
console.log(JSON.stringify({name: page.data.dishes[0].name, loading: page.data.loading}));
""")
    assert result == {"name": "新菜单", "loading": False}


def test_通知乱序回包不能回退已读游标():
    result = _node(_MINIAPP_VM_HELPER + r"""
const requests = [];
let readSeq = 0;
const page = loadPage('./miniapp/pages/notifications/notifications.js', {
  '../../utils/api.js': { authed: function () { const d = deferred(); requests.push(d); return d.promise; } },
  '../../utils/store.js': {
    getReadSeq: function () { return readSeq; },
    setReadSeq: function (value) { readSeq = value; }
  }
});
const oldRequest = page.load();
const newRequest = page.load();
requests[1].resolve({notifications: [{seq: 2, message: '新消息', time: '', kind: 'order'}]});
await newRequest;
requests[0].resolve({notifications: [{seq: 1, message: '旧消息', time: '', kind: 'order'}]});
await oldRequest;
console.log(JSON.stringify({seq: page.data.rows[0].seq, readSeq: readSeq}));
""")
    assert result == {"seq": 2, "readSeq": 2}


def test_客服离页失效后重新进入会补齐查询():
    result = _node(_MINIAPP_VM_HELPER + r"""
const requests = [];
const page = loadPage('./miniapp/pages/service/service.js', {
  '../../utils/api.js': {
    getGuestKey: function () { return 'guest-1'; }, getBaseUrl: function () { return ''; },
    authed: function () { const d = deferred(); requests.push(d); return d.promise; }
  },
  '../../utils/store.js': { getGuestTags: function () { return []; } },
  '../../config.js': { GUEST_TAG_OPTIONS: [], COMPENSATION_OPTIONS: [], COMPLAINT_QUICK_PHRASES: [] }
});
page.onLoad();
page.onHide();
page.onShow();
for (let i = 3; i < 6; i += 1) {
  requests[i].resolve(i === 3 ? {portrait: {portrait: '新画像', facts: {}}} :
    i === 4 ? {complaints: []} : {orders: []});
}
await flush();
for (let i = 0; i < 3; i += 1) { requests[i].reject(new Error('旧请求失败')); }
await flush();
console.log(JSON.stringify({calls: requests.length, portrait: page.data.portrait,
  loading: page.data.loading, error: page.data.error}));
""")
    assert result == {"calls": 6, "portrait": "新画像", "loading": False, "error": ""}


def test_溯源离页失效后重新进入会补齐查询():
    result = _node(_MINIAPP_VM_HELPER + r"""
const requests = [];
const page = loadPage('./miniapp/pages/trace/trace.js', {
  '../../utils/api.js': {
    request: function () { const d = deferred(); requests.push(d); return d.promise; },
    getBaseUrl: function () { return ''; }
  },
  '../../utils/store.js': { pushTraceHistory: function () {} }
});
const oldRequest = page.query('OLD');
page.onHide();
page.onShow();
requests[1].resolve({dish: '新批次', qr_url: ''});
await flush();
requests[0].resolve({dish: '旧批次', qr_url: ''});
await oldRequest;
console.log(JSON.stringify({calls: requests.length, dish: page.data.view.dish,
  loading: page.data.loading}));
""")
    assert result == {"calls": 2, "dish": "新批次", "loading": False}


def test_购物车提交中拒绝编辑且成功只扣减已提交快照():
    result = _node(_MINIAPP_VM_HELPER + r"""
let cart = [{ code: 'A', name: '菜A', price: 10, qty: 2 },
            { code: 'B', name: '菜B', price: 12, qty: 1 }];
const order = deferred();
let orderPayload;
const store = {
  getCart: function () { return clone(cart); },
  setCart: function (rows) { cart = clone(rows); },
  changeQty: function (code, delta) {
    cart = cart.map(function (row) {
      if (row.code === code) { row.qty += delta; }
      return row;
    }).filter(function (row) { return row.qty > 0; });
  },
  removeFromCart: function (code) { cart = cart.filter(function (row) { return row.code !== code; }); },
  clearCart: function () { cart = []; },
  cartSummary: function () { return { qty: 3, money_text: '32.00', minutes: 10 }; },
  getTable: function () { return 3; }, setTable: function () {},
  setCustomerRef: function () {}
};
const api = {
  getBaseUrl: function () { return 'https://example.test'; },
  getToken: function () { return 'cart-contract-token'; },
  authed: function (method, url, data) {
    if (url.endsWith('/table')) { return Promise.resolve({ table_id: data.table_id }); }
    orderPayload = clone(data);
    return order.promise;
  }
};
const page = loadPage('./miniapp/pages/cart/cart.js', {
  '../../utils/api.js': api, '../../utils/store.js': store
});
page.onLoad();
const submitted = page.placeOrder();
await flush();
const before = clone(cart);
page.plus({ currentTarget: { dataset: { code: 'A' } } });
page.minus({ currentTarget: { dataset: { code: 'A' } } });
page.remove({ currentTarget: { dataset: { code: 'B' } } });
page.clear();
const locked = JSON.stringify(cart) === JSON.stringify(before);
// 模拟提交期间从菜单页新增 C：成功回调不得清掉这份新增意图。
cart.push({ code: 'C', name: '菜C', price: 8, qty: 1 });
order.resolve({ order_no: 'OD-1' });
await submitted;
console.log(JSON.stringify({ locked, cart, payload: orderPayload, submitting: page.data.submitting }));
""")
    assert result["locked"] is True
    assert result["cart"] == [{"code": "C", "name": "菜C", "price": 8, "qty": 1}]
    assert result["payload"]["items"] == [{"code": "A", "qty": 2}, {"code": "B", "qty": 1}]
    assert result["submitting"] is False


def test_购物车网络失败后不同快照不能覆盖旧pending():
    result = _node(_MINIAPP_VM_HELPER + r"""
let cart = [{ code: 'A', name: '菜A', price: 10, qty: 1 }];
const orders = [];
const modals = [];
const store = {
  getCart: function () { return clone(cart); }, setCart: function (rows) { cart = clone(rows); },
  cartSummary: function () { return { qty: 1, money_text: '10.00', minutes: 10 }; },
  getTable: function () { return 3; }, setTable: function () {},
  setCustomerRef: function () {}
};
const api = {
  getBaseUrl: function () { return 'https://example.test'; },
  getToken: function () { return 'cart-contract-token'; },
  authed: function (method, url, data) {
    if (url.endsWith('/table')) { return Promise.resolve({ table_id: 3 }); }
    const request = deferred(); request.payload = clone(data); orders.push(request); return request.promise;
  }
};
const page = loadPage('./miniapp/pages/cart/cart.js', {
  '../../utils/api.js': api, '../../utils/store.js': store
}, { showModal: function (opts) { modals.push(opts.title); } });
page.onLoad();
const first = page.placeOrder();
await flush();
orders[0].reject({ status: 500, message: '网络异常' });
await first;
const pending = clone(page.storage.get('kitchen_order_pending'));
cart.push({ code: 'C', name: '菜C', price: 8, qty: 1 });
page.refresh();
await page.placeOrder();
await flush();
const blockedOrders = orders.length;
const pendingAfterBlock = clone(page.storage.get('kitchen_order_pending'));
// 恢复原快照后重试，必须复用原事件号。
cart = cart.filter(function (row) { return row.code !== 'C'; });
page.refresh();
const retry = page.placeOrder();
await flush();
const retryEvent = orders.length === 2 ? orders[1] : null;
if (retryEvent) { retryEvent.resolve({ order_no: 'OD-OK' }); }
await retry;
console.log(JSON.stringify({ blockedOrders, samePending: JSON.stringify(pending) === JSON.stringify(pendingAfterBlock),
  retryOrders: orders.length, sameEvent: orders.length === 2 && orders[0].payload.client_event_id === orders[1].payload.client_event_id,
  modals, submitting: page.data.submitting }));
""")
    assert result["blockedOrders"] == 1
    assert result["samePending"] is True
    assert result["retryOrders"] == 2
    assert result["sameEvent"] is True
    assert result["modals"][-1] == "上次下单待确认"
    assert result["submitting"] is False


def test_溯源旧成功旧失败及输入离页不能覆盖新状态():
    result = _node(_MINIAPP_VM_HELPER + r"""
function setup() {
  const requests = [], history = [];
  const api = {
    request: function (method, url, data) {
      const request = deferred(); request.code = data.code; requests.push(request); return request.promise;
    },
    getBaseUrl: function () { return 'https://example.test'; }
  };
  const store = {
    pushTraceHistory: function (code) { history.push(code); },
    getTraceHistory: function () { return clone(history); }
  };
  const page = loadPage('./miniapp/pages/trace/trace.js', {
    '../../utils/api.js': api, '../../utils/store.js': store
  });
  page.loadLabel = function () {};
  return { page, requests, history };
}
function trace(code) {
  return { code: code, dish: code, qualifications: '["资质"]', inspection: { '检测': '合格' },
    produced_at: '2020-01-01T00:00:00+08:00', expire_at: '2099-01-01T00:00:00+08:00',
    expired: false, qr_url: '/label/' + code };
}
async function reverse(firstOutcome) {
  const env = setup(), old = env.page.query('OLD'), fresh = env.page.query('NEW');
  env.requests[1].resolve(trace('NEW')); await fresh;
  if (firstOutcome === 'success') { env.requests[0].resolve(trace('OLD')); }
  else { env.requests[0].reject({ status: 500, message: '旧请求失败' }); }
  await old;
  return { code: env.page.data.view && env.page.data.view.code, error: env.page.data.error,
    loading: env.page.data.loading, history: env.history };
}
const oldSuccess = await reverse('success');
const oldFailure = await reverse('failure');
const inputEnv = setup(), inputRequest = inputEnv.page.query('OLD');
inputEnv.page.onInput({ detail: { value: 'NEW' } });
inputEnv.requests[0].resolve(trace('OLD')); await inputRequest;
const afterInput = { view: inputEnv.page.data.view, code: inputEnv.page.data.code,
  loading: inputEnv.page.data.loading, history: inputEnv.history };
const leaveEnv = setup(), leaveRequest = leaveEnv.page.query('OLD');
leaveEnv.page.onUnload();
leaveEnv.requests[0].reject({ status: 500, message: '离页旧失败' }); await leaveRequest;
const afterLeave = { view: leaveEnv.page.data.view, error: leaveEnv.page.data.error,
  loading: leaveEnv.page.data.loading, history: leaveEnv.history };
console.log(JSON.stringify({ oldSuccess, oldFailure, afterInput, afterLeave }));
""")
    expected = {"code": "NEW", "error": "", "loading": False, "history": ["NEW"]}
    assert result["oldSuccess"] == expected
    assert result["oldFailure"] == expected
    assert result["afterInput"] == {"view": None, "code": "NEW", "loading": False, "history": []}
    assert result["afterLeave"] == {"view": None, "error": "", "loading": False, "history": []}


def test_客服刷新旧失败旧成功及离页不能覆盖新数据():
    result = _node(_MINIAPP_VM_HELPER + r"""
function setup() {
  const batches = [];
  const api = {
    getGuestKey: function () { return 'guest-1'; },
    authed: function (method, url) {
      const request = deferred(); request.url = url; batches.push(request); return request.promise;
    }
  };
  const page = loadPage('./miniapp/pages/service/service.js', {
    '../../utils/api.js': api, '../../utils/store.js': { getGuestTags: function () { return []; } }
  });
  return { page, batches };
}
function resolveBatch(batch, start, label, failProfile) {
  const byUrl = {};
  batch.slice(start, start + 3).forEach(function (request) { byUrl[request.url] = request; });
  if (failProfile) { byUrl['/api/customer/guest/profile'].reject({ status: 500, message: '旧失败' }); }
  else { byUrl['/api/customer/guest/profile'].resolve({ portrait: { portrait: label, facts: {} } }); }
  byUrl['/api/customer/guest/complaints'].resolve({ complaints: [{ id: label, state: 'submitted' }] });
  byUrl['/api/customer/orders'].resolve({ orders: [{ id: label, order_no: label, table_id: 3 }] });
}
async function reverse(failOld) {
  const env = setup(), old = env.page.refresh(), fresh = env.page.refresh();
  resolveBatch(env.batches, 3, 'NEW', false); await fresh;
  resolveBatch(env.batches, 0, 'OLD', failOld); await old;
  return { portrait: env.page.data.portrait, complaint: env.page.data.complaints[0] && env.page.data.complaints[0].id,
    order: env.page.data.orderLabels[0], loading: env.page.data.loading, error: env.page.data.error };
}
const oldFailure = await reverse(true);
const oldSuccess = await reverse(false);
const leave = setup(), pending = leave.page.refresh();
leave.page.onUnload(); resolveBatch(leave.batches, 0, 'OLD', false); await pending;
console.log(JSON.stringify({ oldFailure, oldSuccess, afterLeave: {
  portrait: leave.page.data.portrait, complaints: leave.page.data.complaints.length,
  loading: leave.page.data.loading, error: leave.page.data.error } }));
""")
    expected = {"portrait": "NEW", "complaint": "NEW", "order": "NEW · 3 号桌",
                "loading": False, "error": ""}
    assert result["oldFailure"] == expected
    assert result["oldSuccess"] == expected
    assert result["afterLeave"] == {"portrait": "", "complaints": 0, "loading": False, "error": ""}


def test_客诉图片上传中禁止删图且成功失败重试均不复活():
    result = _node(_MINIAPP_VM_HELPER + r"""
const uploads = [], toasts = [];
const api = {
  getBaseUrl: function () { return 'https://example.test'; },
  getGuestKey: function () { return 'guest-1'; }
};
const page = loadPage('./miniapp/pages/service/service.js', {
  '../../utils/api.js': api, '../../utils/store.js': {}
}, {
  uploadFile: function (opts) { uploads.push(opts); },
  showToast: function (opts) { toasts.push(opts.title); }
});
page.data.evidenceImages = ['base.png'];
page.uploadImages(['one.jpg']);
page.removeImage({ currentTarget: { dataset: { index: 0 } } });
const locked = clone(page.data.evidenceImages);
uploads[0].success({ statusCode: 200, data: JSON.stringify({ ok: true, url: '/api/one' }) });
uploads[0].complete();
const afterSuccess = clone(page.data.evidenceImages);
page.uploadImages(['two.jpg']);
page.removeImage({ currentTarget: { dataset: { index: 0 } } });
uploads[1].fail({ errMsg: '网络异常' }); uploads[1].complete();
const afterFailure = clone(page.data.evidenceImages);
page.uploadImages(['two.jpg']);
page.removeImage({ currentTarget: { dataset: { index: 0 } } });
uploads[2].success({ statusCode: 200, data: JSON.stringify({ ok: true, url: '/api/two' }) });
uploads[2].complete();
console.log(JSON.stringify({ locked, afterSuccess, afterFailure,
  afterRetry: page.data.evidenceImages, uploading: page.data.uploading, toasts }));
""")
    base = "https://example.test"
    assert result["locked"] == ["base.png"]
    assert result["afterSuccess"] == ["base.png", base + "/api/one"]
    assert result["afterFailure"] == ["base.png", base + "/api/one"]
    assert result["afterRetry"] == ["base.png", base + "/api/one", base + "/api/two"]
    assert result["uploading"] is False
    assert "上传中暂不能删除图片" in result["toasts"]
