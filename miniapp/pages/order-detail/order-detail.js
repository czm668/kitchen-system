// 订单详情页：整单进度 + 逐菜状态时间线 + 催菜。
// 数据来源：订单页把整单对象存进 store；本页再用列表接口刷新同一笔单，
// 不新增后端接口（顾客通道目前没有 /orders/{id} 这个路由）。
var api = require('../../utils/api.js');
var store = require('../../utils/store.js');
var config = require('../../config.js');
var fmt = require('../../utils/format.js');

Page({
  data: {
    order: null,
    loading: false,
    refreshing: false,
    updatedAt: '',
    error: '',
    urgeCd: {},
    stages: fmt.STAGES  // 阶段刻度静态数据，不随刷新重复 setData
  },

  onLoad: function () {
    var order = store.getDetailOrder();
    if (!order) {
      this.setData({ error: '请从订单列表进入详情页' });
      return;
    }
    var decorated = fmt.decorateOrder(order);
    this._rebuildUrgeIndex(decorated);
    this.setData({ order: decorated });
    this._orderId = order.id;
    var that = this;
    this._cd = setInterval(function () { that.tickCd(); }, 1000);
    this.refresh();
  },

  onShow: function () {
    this._visible = true;
    this._startPolling();
  },

  onHide: function () {
    this._visible = false;
    clearInterval(this._poll);
    this._poll = null;
  },

  onUnload: function () {
    this._visible = false;
    clearInterval(this._cd);
    clearInterval(this._poll);
  },

  _startPolling: function () {
    clearInterval(this._poll);
    this._poll = null;
    if (!this._visible || !this.data.order || this.data.order.finished) { return; }
    var that = this;
    this._poll = setInterval(function () { that.refresh(); }, 5000);
  },
  onPullDownRefresh: function () {
    var that = this;
    this.refresh().then(function () { wx.stopPullDownRefresh(); });
  },

  retry: function () { this.refresh(); },

  refresh: function () {
    var that = this;
    if (!this.data.order) { return Promise.resolve(); }
    if (this._refreshing) { return this._refreshing; }
    var orderId = this._orderId || this.data.order.id;
    var background = !!this.data.order;
    if (!background) { this.setData({ loading: true }); }
    this.setData({ refreshing: true });
    this._refreshing = api.authed('GET', '/api/customer/orders').then(function (data) {
      if (orderId !== (that._orderId || that.data.order.id)) { return; }
      var match = null;
      (data.orders || []).forEach(function (row) {
        if (row.id === orderId) { match = fmt.decorateOrder(row); }
      });
      var next = match ? that.applyUrge(match) : that.data.order;
      // 索引必须与订单数据同批重建：下拉刷新后 items 顺序可能变
      that._rebuildUrgeIndex(next);
      that.setData({
        loading: false, refreshing: false, order: next,
        updatedAt: new Date().toLocaleTimeString('zh-CN', { hour12: false }),
        error: match ? '' : '这笔订单已不在当前会话中，可在「我的」里重新开桌'
      });
      if (match) { store.setDetailOrder(match); }
      if (next.finished) { clearInterval(that._poll); that._poll = null; }
    }).catch(function (err) {
      if (err.status === 401) {
        that.showAuthExpired();
        return;
      }
      that.setData({ loading: false, refreshing: false, error: err.message || '刷新失败' });
    }).then(function () {
      that._refreshing = null;
    });
    return this._refreshing;
  },

  // 会话失效时保留旧订单供只读查看，但必须清掉催菜冷却并隐藏所有催菜入口。
  showAuthExpired: function () {
    this._urgeIndex = {};
    this.setData({
      loading: false,
      refreshing: false,
      urgeCd: {},
      error: '登录状态已失效，请重新开桌后重试'
    });
  },

  applyUrge: function (order) {
    var cd = this.data.urgeCd;
    var copy = {};
    Object.keys(order).forEach(function (k) { copy[k] = order[k]; });
    copy.items = order.items.map(function (item) {
      var row = {};
      Object.keys(item).forEach(function (k) { row[k] = item[k]; });
      var left = cd[row.id] || 0;
      row.urge_text = left > 0 ? (left + 's') : '催菜';
      row.urge_disabled = left > 0;
      return row;
    });
    return copy;
  },

  urge: function (e) {
    var that = this;
    var itemId = e.currentTarget.dataset.id;
    if (this.data.error || this.data.urgeCd[itemId]) { return; }
    api.authed('POST', '/api/customer/orders/items/' + itemId + '/urge')
      .then(function (data) {
        var cd = that.data.urgeCd;
        cd[itemId] = config.URGE_COOLDOWN_SEC;
        that.setData({ urgeCd: cd });
        wx.showToast({ title: '已催菜（第 ' + data.urge_count + ' 次）', icon: 'none' });
        that.refresh();
      })
      .catch(function (err) {
        if (err.status === 401) {
          that.showAuthExpired();
          return;
        }
        wx.showToast({
          title: err.status === 429 ? (err.detail || '催菜太频繁') : (err.message || '催菜失败'),
          icon: 'none'
        });
      });
  },

  // item_id → 菜品在 order.items 中的下标，倒计时走局部路径更新单元格。
  // 与订单页同一口径：倒计时期间不再每秒整表拷贝订单。
  _rebuildUrgeIndex: function (order) {
    var idx = {};
    (order.items || []).forEach(function (item, i) { idx[String(item.id)] = i; });
    this._urgeIndex = idx;
  },

  tickCd: function () {
    var cd = this.data.urgeCd;
    var keys = Object.keys(cd);
    if (!keys.length || !this.data.order) { return; }
    var patch = {};
    var idx = this._urgeIndex || {};
    keys.forEach(function (key) {
      var left = cd[key] - 1;
      var ii = idx[key];
      if (ii === undefined) { return; }
      if (left <= 0) {
        delete cd[key];
        patch['order.items[' + ii + '].urge_text'] = '催菜';
        patch['order.items[' + ii + '].urge_disabled'] = false;
      } else {
        cd[key] = left;
        patch['order.items[' + ii + '].urge_text'] = left + 's';
        patch['order.items[' + ii + '].urge_disabled'] = true;
      }
    });
    patch.urgeCd = cd;
    this.setData(patch);
  },

  copyOrderNo: function () {
    if (!this.data.order) { return; }
    var that = this;
    wx.setClipboardData({
      data: this.data.order.order_no,
      success: function () { wx.showToast({ title: '订单号已复制', icon: 'none' }); }
    });
  },

  goTrace: function () { wx.switchTab({ url: '/pages/trace/trace' }); },
  goMenu: function () { wx.switchTab({ url: '/pages/menu/menu' }); },
  emptyAction: function () { this.goMenu(); }
});
