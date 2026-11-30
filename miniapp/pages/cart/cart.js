// 确认订单页：购物车明细 + 桌号 + 二次确认后下单。
//
// 口径说明：后端 POST /api/customer/orders 接受 {items, table_id, client_event_id}，
// 没有「备注」字段。所以本页不提供备注输入框——做了也只会静默丢弃，
// 属于演示时一眼被拆穿的假功能。价格快照 / 配方版本锁定由后端完成。
var api = require('../../utils/api.js');
var store = require('../../utils/store.js');
var config = require('../../config.js');
var fmt = require('../../utils/format.js');

var PENDING_KEY = config.KEYS.ORDER_PENDING || 'kitchen_order_pending';

function pendingContext() {
  return {
    base_url: api.getBaseUrl ? api.getBaseUrl() : '',
    customer_token: api.getToken ? api.getToken() : ''
  };
}

function readPending() {
  try {
    var pending = wx.getStorageSync(PENDING_KEY);
    return pending && typeof pending === 'object' && pending.event_id && pending.snapshot
      ? pending : null;
  } catch (e) {
    return null;
  }
}

function removePending() {
  try { wx.removeStorageSync(PENDING_KEY); } catch (e) { /* ignore */ }
}

function pendingBelongsToCurrentSession(pending) {
  var context = pendingContext();
  return !!(pending.base_url && pending.customer_token &&
    pending.base_url === context.base_url &&
    pending.customer_token === context.customer_token);
}

function pendingView(pending) {
  var items = Array.isArray(pending.items) ? pending.items : [];
  return {
    table_id: pending.table_id,
    qty: items.reduce(function (sum, row) { return sum + Number(row.qty || 0); }, 0),
    items_text: items.map(function (row) {
      return String(row.code) + ' ×' + Number(row.qty || 0);
    }).join('、'),
    stale: !pendingBelongsToCurrentSession(pending)
  };
}

function matchesPendingOrder(pending, order) {
  if (!pending || !order || Number(order.table_id) !== Number(pending.table_id)) {
    return false;
  }
  var expected = (pending.items || []).map(function (row) {
    return [String(row.code), Number(row.qty)];
  }).sort();
  var actual = ((order && order.items) || []).map(function (row) {
    return [String(row.dish_code || row.code || ''), Number(row.qty)];
  }).sort();
  return JSON.stringify(expected) === JSON.stringify(actual);
}

Page({
  data: {
    rows: [],
    summary: { qty: 0, money_text: '0.00', minutes: 0 },
    tableLabels: [],
    tableIndex: 0,
    table: config.DEFAULT_TABLE,
    submitting: false,
    tableSyncing: false,
    pendingOrder: null,
    verifyingPending: false
  },

  onLoad: function () {
    var labels = config.TABLE_OPTIONS.map(function (n) { return n + ' 号桌'; });
    var table = store.getTable();
    this.tableSeq = 0;
    this.tableSyncChain = null;
    this.confirmedTable = table;
    this.latestTable = table;
    this.setData({
      tableLabels: labels, table: table,
      tableIndex: Math.max(0, config.TABLE_OPTIONS.indexOf(table))
    });
    this.refresh();
  },

  onShow: function () { this.refresh(); },

  refresh: function () {
    var pending = readPending();
    // 已绑定旧后端/旧令牌的请求会自动作废；旧版未绑定记录保留为可见的 stale 状态。
    if (pending && pending.base_url && pending.customer_token &&
        !pendingBelongsToCurrentSession(pending)) {
      removePending();
      pending = null;
    }
    var rows = store.getCart().map(function (row) {
      return {
        code: row.code, name: row.name, qty: row.qty,
        category: row.category, estimate_minutes: row.estimate_minutes,
        image: fmt.imageOf(row.code),        // 与菜单页同一套图，缺图时走占位块
        price_text: fmt.money(row.price),
        subtotal_text: fmt.money(row.qty * Number(row.price || 0))
      };
    });
    this.setData({
      rows: rows, summary: store.cartSummary(store.getCart()),
      pendingOrder: pending ? pendingView(pending) : null
    });
  },

  // 规范化购物车快照 + 双 FNV-1a。事件号绑定桌号和菜品/数量，改菜后必须换键。
  snapshotOf: function (table, items) {
    var canonical = JSON.stringify({
      table: Number(table),
      items: items.map(function (row) { return [String(row.code), Number(row.qty)]; })
        .sort(function (a, b) { return a[0] < b[0] ? -1 : (a[0] > b[0] ? 1 : 0); })
    });
    var h1 = 0x811c9dc5, h2 = 0x9e3779b9;
    for (var i = 0; i < canonical.length; i++) {
      var c = canonical.charCodeAt(i);
      h1 = Math.imul(h1 ^ c, 0x01000193) >>> 0;
      h2 = Math.imul(h2 ^ c, 0x85ebca6b) >>> 0;
    }
    return ('00000000' + h1.toString(16)).slice(-8) +
           ('00000000' + h2.toString(16)).slice(-8);
  },

  syncTable: function (table) {
    var that = this;
    var generation = (this.tableSeq || 0) + 1;
    this.tableSeq = generation;
    this.latestTable = Number(table);
    this.setData({ tableSyncing: true });
    // 改桌请求串行发送，避免后发先至把服务端桌号停在旧选择上；
    // 每一代只有最新选择可以更新页面，旧代次也不能提前清除忙态。
    var run = function () {
      return api.authed('POST', '/api/customer/table', { table_id: table }).then(function (data) {
        var confirmed = Number(data.table_id);
        that.confirmedTable = confirmed;
        store.setTable(confirmed);
        store.setCustomerRef(data.customer_ref || '');
        var app = getApp();
        if (app && app.globalData) { app.globalData.tableId = confirmed; }
        if (that.tableSeq === generation) {
          that.setData({
            table: confirmed,
            tableIndex: Math.max(0, config.TABLE_OPTIONS.indexOf(confirmed)),
            tableSyncing: false
          });
        }
        return confirmed;
      }).catch(function (err) {
        if (that.tableSeq === generation) {
          var confirmed = that.confirmedTable || that.data.table;
          that.latestTable = confirmed;
          that.setData({
            table: confirmed,
            tableIndex: Math.max(0, config.TABLE_OPTIONS.indexOf(confirmed)),
            tableSyncing: false
          });
        }
        throw err;
      });
    };
    var task;
    if (this.tableSyncChain) {
      task = this.tableSyncChain.catch(function () { /* 前一次失败不阻塞最新选择 */ }).then(run);
    } else {
      task = run();
    }
    this.tableSyncChain = task;
    return task;
  },

  onTableChange: function (e) {
    var that = this;
    if (this.data.submitting) { return; }
    var idx = Number(e.detail.value) || 0;
    var table = config.TABLE_OPTIONS[idx];
    if (!table) { return; }
    var request = this.syncTable(table);
    var generation = this.tableSeq;
    return request.catch(function (err) {
      if (that.tableSeq !== generation) { return; }
      that.setData({ tableIndex: Math.max(0, config.TABLE_OPTIONS.indexOf(that.data.table)) });
      wx.showModal({ title: '改桌未成功', content: (err.message || '请稍后重试') + '；未同步前不会按新桌号下单。', showCancel: false });
    });
  },

  plus: function (e) {
    if (this.data.submitting) { return; }
    store.changeQty(e.currentTarget.dataset.code, 1);
    this.refresh();
  },

  minus: function (e) {
    if (this.data.submitting) { return; }
    store.changeQty(e.currentTarget.dataset.code, -1);
    this.refresh();
  },

  remove: function (e) {
    if (this.data.submitting) { return; }
    store.removeFromCart(e.currentTarget.dataset.code);
    this.refresh();
  },

  clear: function () {
    var that = this;
    if (this.data.submitting) { return; }
    wx.showModal({
      title: '清空购物车', content: '确定移除已选的全部菜品？',
      success: function (res) {
        if (res.confirm && !that.data.submitting) { store.clearCart(); that.refresh(); }
      }
    });
  },

  goMenu: function () { wx.switchTab({ url: '/pages/menu/menu' }); },
  emptyAction: function () { this.goMenu(); },
  retry: function () { this.refresh(); },

  retryPending: function () {
    if (this.data.submitting || this.data.tableSyncing) { return; }
    var pending = readPending();
    if (!pending) { this.refresh(); return; }
    if (!pendingBelongsToCurrentSession(pending)) {
      wx.showModal({
        title: '待确认订单属于旧会话',
        content: '请先核对当前订单；确认没有重复下单后，放弃这次重试。',
        showCancel: false
      });
      return;
    }
    if (Array.isArray(pending.cart_snapshot)) {
      store.setCart(pending.cart_snapshot.map(function (row) { return Object.assign({}, row); }));
    }
    if (pending.table_id) {
      var pendingTable = Number(pending.table_id);
      this.latestTable = pendingTable;
      this.confirmedTable = pendingTable;
      store.setTable(pendingTable);
      var app = getApp();
      if (app && app.globalData) { app.globalData.tableId = pendingTable; }
      this.setData({
        table: pendingTable,
        tableIndex: Math.max(0, config.TABLE_OPTIONS.indexOf(pendingTable))
      });
    }
    this.refresh();
    return this.placeOrder();
  },

  verifyPending: function () {
    var that = this;
    var pending = readPending();
    if (!pending || this.data.submitting || this.data.verifyingPending) {
      return Promise.resolve();
    }
    this.setData({ verifyingPending: true });
    return api.authed('GET', '/api/customer/orders').then(function (data) {
      var orders = (data && data.orders) || [];
      var matched = orders.filter(function (order) {
        return matchesPendingOrder(pending, order);
      })[0];
      if (matched) {
        removePending();
        that.refresh();
        wx.showModal({
          title: '已核对到订单',
          content: '找到桌台与菜品一致的订单 ' + (matched.order_no || '') +
            '，已结束待确认状态，请勿重复下单。',
          showCancel: false
        });
      } else {
        wx.showModal({
          title: '未找到匹配订单',
          content: '当前会话没有完全一致的订单。可稍后按原单重试；确认未下单后可放弃重试。',
          showCancel: false
        });
      }
    }).catch(function (err) {
      wx.showModal({
        title: '核对失败',
        content: (err.message || '请稍后重试') + '；待确认记录已保留。',
        showCancel: false
      });
    }).finally(function () {
      that.setData({ verifyingPending: false });
    });
  },

  discardPending: function () {
    var that = this;
    if (!readPending() || this.data.submitting || this.data.verifyingPending) { return; }
    wx.showModal({
      title: '放弃待确认订单',
      content: '请先核对订单列表。若原请求已落单，放弃不会撤销订单，请勿重复下单。',
      confirmText: '确认放弃',
      success: function (res) {
        if (!res.confirm) { return; }
        removePending();
        that.refresh();
        wx.showToast({ title: '已放弃本次待确认重试', icon: 'none' });
      }
    });
  },

  submit: function () {
    var that = this;
    if (this.data.submitting || this.data.tableSyncing || this.data.rows.length === 0) { return; }
    var names = this.data.rows.map(function (r) { return r.name + ' ×' + r.qty; }).join('、');
    wx.showModal({
      title: '确认下单',
      content: this.data.table + ' 号桌 · ' + this.data.summary.qty + ' 份 · 合计 ￥' +
               this.data.summary.money_text + '\n' + names,
      confirmText: '确认下单',
      success: function (res) {
        if (!res.confirm) { return; }
        that.placeOrder();
      }
    });
  },

  placeOrder: function () {
    var that = this;
    if (this.data.submitting || this.data.tableSyncing || this.data.rows.length === 0) { return; }
    var items = store.getCart().map(function (row) {
      return { code: row.code, qty: row.qty };
    });
    var requestedTable = Number(this.latestTable || this.data.table);
    this.setData({ submitting: true });
    // 下单前再同步一次最终桌号；失败时绝不提交，避免页面与服务端各说各话。
    return this.syncTable(requestedTable).then(function (table) {
      var snapshot = that.snapshotOf(table, items);
      var pending = readPending();
      if (pending && pending.base_url && pending.customer_token &&
          !pendingBelongsToCurrentSession(pending)) {
        removePending();
        pending = null;
      }
      if (pending && !pendingBelongsToCurrentSession(pending)) {
        var stale = new Error('上次下单属于旧会话或旧服务，请先核对订单或放弃重试');
        stale.status = 409;
        stale.code = 'PENDING_STALE_SESSION';
        throw stale;
      }
      if (!pending || pending.snapshot !== snapshot) {
        if (pending && pending.snapshot !== snapshot) {
          // 上次请求可能已落单；保留原事件号，不能用新快照静默覆盖。
          var conflict = new Error('上次下单结果尚未确认，请先按原购物车重试或核对订单');
          conflict.status = 409;
          conflict.code = 'PENDING_SNAPSHOT_MISMATCH';
          throw conflict;
        }
        var context = pendingContext();
        pending = {
          snapshot: snapshot,
          event_id: 'order-' + snapshot + '-' + Date.now().toString(36) +
                    '-' + Math.random().toString(36).slice(2, 8),
          base_url: context.base_url,
          customer_token: context.customer_token,
          table_id: table,
          items: items.map(function (row) { return Object.assign({}, row); }),
          cart_snapshot: store.getCart().map(function (row) { return Object.assign({}, row); })
        };
        try { wx.setStorageSync(PENDING_KEY, pending); } catch (e) { /* storage 不可用由请求结果兜底 */ }
      }
      return api.authed('POST', '/api/customer/orders', {
        items: pending.items || items, table_id: pending.table_id || table,
        client_event_id: pending.event_id
      });
    }).then(function (data) {
      removePending();
      // 只扣减本次已提交的数量；即使其他页面在提交期间新增 C，也不会被清空。
      var remaining = store.getCart();
      items.forEach(function (item) {
        remaining.forEach(function (row) {
          if (row.code === item.code) { row.qty = Number(row.qty) - Number(item.qty); }
        });
      });
      store.setCart(remaining.filter(function (row) { return row.qty > 0; }));
      that.refresh();
      that.setData({ submitting: false, tableSyncing: false });
      wx.showToast({ title: '下单成功 ' + (data.order_no || ''), icon: 'none', duration: 1600 });
      setTimeout(function () { wx.switchTab({ url: '/pages/orders/orders' }); }, 800);
    }).catch(function (err) {
      that.setData({ submitting: false, tableSyncing: false });
      // 网络/5xx 可能已落单，必须保留快照键；明确业务拒绝才清除。
      // 401 会重建顾客会话，旧 token 的键不再可复用，提示用户重新确认。
      if (err.code !== 'PENDING_SNAPSHOT_MISMATCH' && err.code !== 'PENDING_STALE_SESSION' &&
          (err.status === 401 || (err.status >= 400 && err.status < 500 &&
           err.status !== 408 && err.status !== 429))) {
        removePending();
      }
      that.refresh();
      if (err.code === 'PENDING_SNAPSHOT_MISMATCH' || err.code === 'PENDING_STALE_SESSION') {
        wx.showModal({ title: '上次下单待确认', content: err.message, showCancel: false });
      } else if (err.status === 409 && err.detail && err.detail.indexOf('购物车快照') >= 0) {
        wx.showModal({ title: '购物车已变化', content: '已按当前菜品生成新的下单请求，请再次确认。', showCancel: false });
      } else if (err.status === 409) {
        wx.showModal({
          title: '下单未成功', content: err.detail || '请返回菜单调整',
          confirmText: '返回菜单', showCancel: false,
          success: function () { that.goMenu(); }
        });
      } else {
        wx.showModal({
          title: '下单未成功', content: err.message || '请稍后重试',
          showCancel: false
        });
      }
    });
  }
});
