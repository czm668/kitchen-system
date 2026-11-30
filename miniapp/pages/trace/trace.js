// 食品溯源：扫码 / 手输 → 批次、供应商资质、检测记录、二维码标签。
// 字段来自 TraceView.to_dict()，页面不臆造字段；查询历史只存本地。
var api = require('../../utils/api.js');
var store = require('../../utils/store.js');
var fmt = require('../../utils/format.js');

function hasEvidenceText(value) {
  if (value === undefined || value === null) { return false; }
  if (typeof value === 'object' || typeof value === 'boolean') { return false; }
  var text = String(value).trim();
  if (!text || /^(未登记|无|暂无|none|null|\[\]|\[object Object\])$/i.test(text)) { return false; }
  if (/^[\[{]/.test(text)) {
    try {
      var parsed = JSON.parse(text);
      return Array.isArray(parsed) && parsed.some(function (item) { return hasEvidenceText(item); });
    } catch (e) { return false; }
  }
  return true;
}

function hasQualifications(value) {
  if (Array.isArray(value)) {
    return value.some(function (item) { return hasEvidenceText(item); });
  }
  return hasEvidenceText(value);
}

function inspectionFields(rows) {
  var source = rows && typeof rows === 'object' && !Array.isArray(rows) ? rows : {};
  return Object.keys(source).filter(function (key) {
    return ['检验员', '报告', '报告号', '项目', '备注', 'dish',
            'ingredients', 'batch_no', 'supplier', 'license_no'].indexOf(key) < 0;
  }).map(function (key) { return source[key]; });
}

function inspectionSummary(rows) {
  return fmt.inspectionStates(inspectionFields(rows));
}

function inspectionDetail(rows) {
  var source = rows && typeof rows === 'object' && !Array.isArray(rows) ? rows : {};
  return Object.keys(source).filter(function (key) {
    return ['检验员', '报告', '报告号', '项目', '备注', 'dish', 'ingredients',
            'batch_no', 'supplier', 'license_no'].indexOf(key) < 0;
  }).map(function (key) {
    var value = source[key];
    return key + '：' + (typeof value === 'object' ? JSON.stringify(value) : String(value));
  }).join('、');
}

// 总体结论只由关键事实派生：失败优先于缺失，任何缺失/脏值都不能变成绿色通过。
function deriveOverall(data, view) {
  var result = inspectionSummary(data.inspection);
  var failed = result.state === 'failed';
  var unknown = !hasQualifications(data.qualifications) || result.state !== 'qualified' ||
                !hasEvidenceText(data.batch_no) || !hasEvidenceText(data.supplier) ||
                !hasEvidenceText(data.license_no) || !Array.isArray(data.ingredients) ||
                data.ingredients.length === 0;
  var shelf = view.shelf || {};
  if (data.expired || shelf.expired) {
    failed = true;
  } else if (!data.expire_at || !shelf.available) {
    unknown = true;
  }

  (data.ingredients || []).forEach(function (ing) {
    if (ing.expired) { failed = true; }
    if (!hasEvidenceText(ing.batch_no) || !hasEvidenceText(ing.supplier) ||
        !hasEvidenceText(ing.license_no) || !hasEvidenceText(ing.expire_at)) {
      unknown = true;
    }
    var ingredientResult = inspectionSummary(ing.inspection);
    if (ingredientResult.state === 'failed') { failed = true; }
    if (ingredientResult.state !== 'qualified') { unknown = true; }
  });
  if (failed) { return { state: 'failed', label: '不建议食用', tone: 'danger' }; }
  if (unknown) { return { state: 'unknown', label: '无法判定', tone: 'warn' }; }
  return { state: 'passed', label: '核验通过', tone: 'ok' };
}

// 种子里固定存在的 24 个示例码（与 fixtures/seed_kitchen.sql 对齐），
// 一道菜一个码；前三码覆盖绿/橙/红三种保质期状态，其余均为新鲜批次。
var DEMO_CODES = [
  { code: 'TC-DEMO-0001', dish: '青椒肉丝', category: '热菜', supplier: '鲜丰肉联厂', tag: '新鲜', tone: 'ok' },
  { code: 'TC-DEMO-0002', dish: '宫保鸡丁', category: '热菜', supplier: '鲜丰肉联厂', tag: '新鲜', tone: 'ok' },
  { code: 'TC-DEMO-0003', dish: '清炒时蔬', category: '素菜', supplier: '绿源蔬菜基地', tag: '临期', tone: 'warn' },
  { code: 'TC-DEMO-0004', dish: '酸辣土豆丝', category: '素菜', supplier: '绿源蔬菜基地', tag: '已过期', tone: 'danger' },
  { code: 'TC-DEMO-0005', dish: '红烧肉', category: '热菜', supplier: '鲜丰肉联厂', tag: '新鲜', tone: 'ok' },
  { code: 'TC-DEMO-0006', dish: '水煮鱼', category: '热菜', supplier: '滨海水产有限公司', tag: '新鲜', tone: 'ok' },
  { code: 'TC-DEMO-0007', dish: '烤鸭', category: '热菜', supplier: '鲜丰肉联厂', tag: '新鲜', tone: 'ok' },
  { code: 'TC-DEMO-0008', dish: '木须肉', category: '热菜', supplier: '鲜丰肉联厂', tag: '新鲜', tone: 'ok' },
  { code: 'TC-DEMO-0009', dish: '凉拌海带丝', category: '凉菜', supplier: '滨海水产有限公司', tag: '新鲜', tone: 'ok' },
  { code: 'TC-DEMO-0010', dish: '凉拌黄瓜', category: '凉菜', supplier: '绿源蔬菜基地', tag: '新鲜', tone: 'ok' },
  { code: 'TC-DEMO-0011', dish: '酱牛肉', category: '凉菜', supplier: '鲜丰肉联厂', tag: '新鲜', tone: 'ok' },
  { code: 'TC-DEMO-0012', dish: '皮蛋豆腐', category: '凉菜', supplier: '金穗粮油贸易', tag: '新鲜', tone: 'ok' },
  { code: 'TC-DEMO-0013', dish: '地三鲜', category: '素菜', supplier: '绿源蔬菜基地', tag: '新鲜', tone: 'ok' },
  { code: 'TC-DEMO-0014', dish: '手撕包菜', category: '素菜', supplier: '绿源蔬菜基地', tag: '新鲜', tone: 'ok' },
  { code: 'TC-DEMO-0015', dish: '西红柿蛋汤', category: '汤羹', supplier: '绿源蔬菜基地', tag: '新鲜', tone: 'ok' },
  { code: 'TC-DEMO-0016', dish: '紫菜蛋花汤', category: '汤羹', supplier: '滨海水产有限公司', tag: '新鲜', tone: 'ok' },
  { code: 'TC-DEMO-0017', dish: '玉米排骨汤', category: '汤羹', supplier: '鲜丰肉联厂', tag: '新鲜', tone: 'ok' },
  { code: 'TC-DEMO-0018', dish: '米饭', category: '主食', supplier: '金穗粮油贸易', tag: '新鲜', tone: 'ok' },
  { code: 'TC-DEMO-0019', dish: '饺子', category: '主食', supplier: '金穗粮油贸易', tag: '新鲜', tone: 'ok' },
  { code: 'TC-DEMO-0020', dish: '炒面', category: '主食', supplier: '金穗粮油贸易', tag: '新鲜', tone: 'ok' },
  { code: 'TC-DEMO-0021', dish: '红豆沙', category: '甜品', supplier: '金穗粮油贸易', tag: '新鲜', tone: 'ok' },
  { code: 'TC-DEMO-0022', dish: '拔丝香蕉', category: '甜品', supplier: '绿源蔬菜基地', tag: '新鲜', tone: 'ok' },
  { code: 'TC-DEMO-0023', dish: '鲜榨橙汁', category: '饮品', supplier: '清源饮品厂', tag: '新鲜', tone: 'ok' },
  { code: 'TC-DEMO-0024', dish: '酸梅汤', category: '饮品', supplier: '清源饮品厂', tag: '新鲜', tone: 'ok' }
];

Page({
  data: {
    code: '',
    view: null,
    error: '',
    loading: false,
    labelUrl: '',       // 服务端 label.png 的 HTTP 地址（留档，不直接给 <image>）
    labelSrc: '',       // 本地临时文件路径：<image> 只认这个
    labelFailed: false,
    labelLoading: false,
    history: [],
    historyTexts: {},
    showAllDemo: false,
    demoCodes: [DEMO_CODES[0], DEMO_CODES[2], DEMO_CODES[3]]
  },

  onLoad: function () { this.syncHistory(); },
  onShow: function () {
    if (this.pendingCode) { this.query(this.pendingCode); }
    else { this.syncHistory(); }
  },
  onHide: function () { this.invalidateQuery(); },
  onUnload: function () { this.unloaded = true; this.invalidateQuery(); },

  invalidateQuery: function () {
    this.requestSeq = (this.requestSeq || 0) + 1;
    this.setData({ loading: false, labelLoading: false });
  },

  isCurrentQuery: function (generation) {
    return !this.unloaded && this.requestSeq === generation;
  },

  syncHistory: function () {
    var rows = store.getTraceHistory();
    var texts = {};
    rows.forEach(function (row) {
      var d = new Date(row.time);
      texts[row.code] = (d.getMonth() + 1) + '-' + d.getDate() + ' ' +
        ('0' + d.getHours()).slice(-2) + ':' + ('0' + d.getMinutes()).slice(-2);
    });
    this.setData({ history: rows, historyTexts: texts });
  },

  // wx.scanCode 扫到的是标签 URL（…/label.png?code=XXX 或短链 /t/XXX）
  scan: function () {
    var that = this;
    wx.scanCode({
      onlyFromCamera: false,
      success: function (res) {
        var code = that.extractCode(res.result || '');
        if (!code) {
          wx.showToast({ title: '码里没有溯源码，请手动输入', icon: 'none' });
          return;
        }
        that.query(code);
      },
      fail: function () { /* 用户取消扫码，静默 */ }
    });
  },

  extractCode: function (text) {
    var match = /[?&]code=([^&]+)/.exec(text);
    if (match) { return decodeURIComponent(match[1]); }
    match = /\/t\/([A-Za-z0-9-]+)/.exec(text);
    if (match) { return match[1]; }
    return text.indexOf('http') === 0 ? '' : text.trim();
  },

  onInput: function (e) {
    // 输入内容切换后，上一码的回包不得再改写结果、历史或 loading。
    this.invalidateQuery();
    this.pendingCode = '';
    this.setData({ code: e.detail.value, view: null, error: '', labelUrl: '', labelSrc: '',
                   labelFailed: false });
  },

  submit: function () {
    var code = (this.data.code || '').trim();
    if (!code) {
      wx.showToast({ title: '请输入或扫描溯源码', icon: 'none' });
      return;
    }
    this.query(code);
  },

  queryFromHistory: function (e) { this.query(e.currentTarget.dataset.code); },

  // 一键查询种子示例码：默认展示新鲜、临期、过期三个入口。
  // 不传 data-code 时默认查第一个，兼容旧调用。
  demoCode: function (e) {
    var code = (e && e.currentTarget && e.currentTarget.dataset.code) || 'TC-DEMO-0001';
    this.query(code);
  },

  toggleDemoCodes: function () {
    var showAll = !this.data.showAllDemo;
    this.setData({ showAllDemo: showAll, demoCodes: showAll ? DEMO_CODES : [DEMO_CODES[0], DEMO_CODES[2], DEMO_CODES[3]] });
  },

  clearHistory: function () {
    var that = this;
    wx.showModal({
      title: '清除查询记录', content: '只清本机的历史，不影响后厨数据',
      success: function (res) {
        if (res.confirm) { store.clearTraceHistory(); that.syncHistory(); }
      }
    });
  },

  query: function (code) {
    var that = this;
    var generation = (this.requestSeq || 0) + 1;
    this.requestSeq = generation;
    this.pendingCode = code;
    this.setData({ loading: true, error: '', view: null, code: code,
                   labelFailed: false, labelSrc: '', labelUrl: '', labelLoading: false });
    return api.request('GET', '/api/customer/trace', { code: code }).then(function (data) {
      if (!that.isCurrentQuery(generation)) { return; }
      that.pendingCode = '';
      var view = {};
      Object.keys(data).forEach(function (k) { view[k] = data[k]; });
      view.produce_text = fmt.timeText(data.produced_at);
      view.expire_text = fmt.timeText(data.expire_at);
      // seed 里 qualifications 存的是 JSON 数组字符串，直接渲染会带引号和方括号
      var quals = data.qualifications;
      if (typeof quals === 'string' && quals.charAt(0) === '[') {
        try {
          var parsed = JSON.parse(quals);
          if (Array.isArray(parsed)) { quals = parsed.join('、'); }
        } catch (e) { /* 解析不了就按原文显示 */ }
      }
      view.qualification_text = hasQualifications(quals) ? quals : '未登记';
      // WXML 遍历对象只能拿到 value，转成 [{key,value}] 才能同时显示检测项名
      var inspection = data.inspection || {};
      view.inspectionRows = Object.keys(inspection).map(function (key) {
        var value = inspection[key];
        return { key: key, value: typeof value === 'object' ? JSON.stringify(value) : String(value) };
      });
      view.hasInspection = view.inspectionRows.length > 0;
      // ---- 保质期进度：用生产/到期/当前时刻算一条可视进度条 ----
      // 注意用 that（闭包捕获的 page 实例）：这里是 .then 的普通函数回调，
      // this 不指向 page，写 this.buildShelf 会抛错被 catch 吞掉显示「查询失败」。
      view.shelf = that.buildShelf(data.produced_at, data.expire_at);
      // ---- 溯源时间线：生产 → 检测 → 到期，串成一条可读的链 ----
      view.timeline = that.buildTimeline(data);
      // ---- 安全核验清单：资质/检测/保质期三项一眼看清 ----
      view.checks = that.buildChecks(data, view);
      view.overall = deriveOverall(data, view);
      // ---- 原料溯源：这盘菜用了什么、每样从哪来、检疫结果 ----
      view.ingredients = that.buildIngredients(data.ingredients || []);
      view.proof = that.buildProof(data.proof, data.recipe);
      store.pushTraceHistory(code, data.dish || '');
      var remote = api.getBaseUrl() + (data.qr_url || '');
      that.setData({
        view: view,
        labelUrl: remote, labelSrc: '', labelFailed: false
      });
      that.loadLabel(code, remote, generation);
      that.syncHistory();
    }).catch(function (err) {
      if (!that.isCurrentQuery(generation)) { return; }
      that.pendingCode = '';
      that.setData({
        error: err.status === 404 ? ('溯源码不存在：' + code) : (err.message || '查询失败')
      });
    }).finally(function () {
      if (that.isCurrentQuery(generation)) { that.setData({ loading: false }); }
    });
  },

  // ISO 时间 → 毫秒；兼容 iOS 对 "YYYY-MM-DDTHH:mm:ss+08:00" 的解析差异
  toMillis: function (iso) {
    if (!iso) { return null; }
    var s = String(iso).replace('T', ' ').replace(/([+-]\d{2}:\d{2})$/, '');
    var t = Date.parse(s.replace(/-/g, '/'));
    return isNaN(t) ? null : t;
  },

  // 保质期进度条：已过天数/总天数，颜色随新鲜度变化。
  // 用服务端时间基准不那么容易，这里用本机时钟；演示足够，且过期判定后端为准（view.expired）。
  buildShelf: function (producedAt, expireAt) {
    var start = this.toMillis(producedAt);
    var end = this.toMillis(expireAt);
    if (start === null || end === null || end <= start) {
      return { available: false };
    }
    var now = Date.now();
    var total = end - start;
    var used = Math.max(0, Math.min(total, now - start));
    var percent = Math.round(used * 100 / total);
    var days = Math.ceil((end - now) / 86400000);
    var expired = now > end;
    var tone = expired ? 'danger' : (days <= 1 ? 'warn' : 'ok');
    var hint = expired ? '已过保质期' : (days <= 0 ? '今日到期' :
               (days === 1 ? '明天到期' : '还剩 ' + days + ' 天'));
    return {
      available: true, percent: percent, days: days,
      expired: expired, tone: tone, hint: hint,
      barTone: expired ? 'bar--danger' : (days <= 1 ? 'bar--warn' : 'bar--ok')
    };
  },

  // 溯源时间线：每个节点 {title, sub, tone, done}，前端照着画圆点+连线
  buildTimeline: function (data) {
    var inspection = data.inspection || {};
    var inspector = inspection['检验员'] || '';
    var result = inspectionSummary(inspection);
    var checkedText = inspectionDetail(inspection);
    var nodes = [];
    nodes.push({
      title: '生产入库', sub: fmt.timeText(data.produced_at) || '未登记',
      tone: 'info', done: !!data.produced_at
    });
    nodes.push({
      title: '检验检测',
      sub: checkedText ? (checkedText + (inspector ? ' · ' + inspector : '')) : '暂无检测记录',
      tone: result.tone, done: !!checkedText
    });
    nodes.push({
      title: '保质到期', sub: fmt.timeText(data.expire_at) || '未标保质期',
      tone: data.expired ? 'danger' : 'plain', done: !!data.expire_at
    });
    return nodes;
  },

  // 供契约测试直接调用的纯函数；查询结果与 WXML 共用同一结论。
  deriveOverall: deriveOverall,

  // 安全核验：三张状态卡，每张 {label, state, tone, detail}
  buildChecks: function (data, view) {
    var inspection = data.inspection || {};
    var result = inspectionSummary(inspection);
    var checkedText = inspectionDetail(inspection);
    var hasQual = hasQualifications(data.qualifications);
    return [
      {
        label: '供应商资质',
        state: hasQual ? '已登记' : '未登记',
        tone: hasQual ? 'ok' : 'warn',
        detail: data.supplier || '无供应商信息'
      },
      {
        label: '检验检测',
        state: result.label,
        tone: result.tone,
        detail: checkedText ? checkedText : '这批尚未登记检测'
      },
      {
        label: '保质期',
        state: view.shelf && view.shelf.available ? view.shelf.hint : '未标保质期',
        tone: view.shelf && view.shelf.tone ? view.shelf.tone : 'plain',
        detail: view.expire_text
      }
    ];
  },

  // 原料溯源列表：每样原料的到货批次、供应商、检疫项目与结果。
  // 未登记原料批次的如实标注，不臆造「合格」。
  buildIngredients: function (rows) {
    return (rows || []).map(function (ing) {
      var ins = ing.inspection && typeof ing.inspection === 'object' ? ing.inspection : {};
      var result = inspectionSummary(ins);
      var failed = result.state === 'failed';
      var unknown = !hasEvidenceText(ing.batch_no) || !hasEvidenceText(ing.supplier) ||
                    !hasEvidenceText(ing.license_no) || !hasEvidenceText(ing.expire_at) ||
                    result.state !== 'qualified';
      var expired = !!ing.expired;
      var weight = ing.weight_g ? ing.weight_g + 'g' : '';
      return {
        name: ing.name || '未命名原料',
        meta: [weight, hasEvidenceText(ing.batch_no) ? '批次 ' + ing.batch_no : ''].filter(Boolean).join(' · '),
        supplier: hasEvidenceText(ing.supplier) ? ing.supplier : '供应商未登记',
        license: hasEvidenceText(ing.license_no) ? ing.license_no : '',
        inspectText: inspectionDetail(ins) || '检疫记录未登记',
        tone: expired || failed ? 'danger' : (unknown ? 'warn' : 'ok'),
        statusText: expired ? '已过期' : (failed ? '检验不合格' : (unknown ? '追溯资料不全' : '可追溯')),
        expired: expired
      };
    });
  },

  // 现做证据：SOP 工序/称重窗口是「标准」，执行记录查不到就如实标未记录。
  buildProof: function (proof, recipe) {
    if (!proof) { return null; }
    var steps = (proof.sop_steps || []).map(function (s) {
      return {
        title: '#' + s.step_no + ' ' + s.title,
        detail: (s.heat_level ? s.heat_level + ' · ' : '') +
                (s.duration_sec ? s.duration_sec + 's' : '') +
                (s.ccp ? ' · 关键控制点' : '') + (s.requires_card ? ' · 需刷卡' : ''),
        ccp: !!s.ccp
      };
    });
    return {
      steps: steps,
      stepCount: steps.length,
      ccpCount: proof.ccp_count || 0,
      weighCount: (proof.weigh_items || []).length,
      executed: !!(proof.weigh_executed || proof.retention_executed),
      note: proof.note || '',
      hasRecipe: !!recipe
    };
  },

  // 基础库 3.18.0 起 <image> 直接拒绝 http 图片，勾了「不校验合法域名」也没用；
  // 但 wx.request 在开发模式仍能取到 PNG 二进制。于是把图落到 USER_DATA_PATH，
  // 再把本地路径交给 <image>——不依赖 HTTPS 域名，也不用引第三方 QR 库。
  loadLabel: function (code, url, generation) {
    var that = this;
    var requestSeq = generation === undefined ? this.requestSeq : generation;
    if (!url) { this.setData({ labelFailed: true, labelLoading: false }); return; }
    this.setData({ labelLoading: true, labelFailed: false });
    wx.request({
      url: url,
      method: 'GET',
      responseType: 'arraybuffer',
      timeout: 8000,
      success: function (res) {
        // 连续查两个码时，旧请求的回调不能覆盖新结果的图
        if (!that.isCurrentQuery(requestSeq) || that.data.code !== code) { return; }
        if (res.statusCode !== 200 || !res.data) {
          that.setData({ labelFailed: true, labelLoading: false }); return;
        }
        var safe = String(code).replace(/[^A-Za-z0-9_-]/g, '_').slice(0, 40);
        var path = wx.env.USER_DATA_PATH + '/trace_label_' + safe + '.png';
        wx.getFileSystemManager().writeFile({
          filePath: path,
          data: res.data,
          success: function () {
            if (!that.isCurrentQuery(requestSeq) || that.data.code !== code) { return; }
            that.setData({ labelSrc: path, labelLoading: false, labelFailed: false });
          },
          fail: function () {
            if (!that.isCurrentQuery(requestSeq) || that.data.code !== code) { return; }
            that.setData({ labelFailed: true, labelLoading: false });
          }
        });
      },
      fail: function () {
        if (!that.isCurrentQuery(requestSeq) || that.data.code !== code) { return; }
        that.setData({ labelFailed: true, labelLoading: false });
      }
    });
  },

  reloadLabel: function () {
    if (this.data.code && this.data.labelUrl) {
      this.loadLabel(this.data.code, this.data.labelUrl, this.requestSeq);
    }
  },

  onImageError: function () { this.setData({ labelFailed: true, labelLoading: false }); },

  copyCode: function () {
    if (!this.data.view) { return; }
    wx.setClipboardData({
      data: this.data.view.code || '',
      success: function () { wx.showToast({ title: '溯源码已复制', icon: 'none' }); }
    });
  },

  retry: function () {
    if (this.data.code) { this.query(this.data.code); }
  },
  // 从结果页回到初始查询态（空态引导 + 示例码列表重新出现）。
  // 用 that 风格无关，这里是事件回调直接绑定在 page 上，this 即 page。
  backToList: function () {
    this.invalidateQuery();
    this.pendingCode = '';
    this.setData({ view: null, error: '', code: '', labelUrl: '', labelSrc: '',
                   labelFailed: false, labelLoading: false });
  },
  emptyAction: function () { /* 溯源页无空态按钮 */ }
});
