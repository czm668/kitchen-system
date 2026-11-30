// 订单页：进行中 / 已完成分组 + 整单进度 + 逐菜状态 + 催菜 + 未读消息角标。
// 后端只有「订单列表」接口，没有单笔详情；本页把整单数据存进 store 供详情页读，
// 详情页再用同一个列表接口刷新，不额外编接口。
//
// ## setData 性能约定（2026-11-21 优化）
// 催菜后有 30s 倒计时，旧版每秒 refreshUrgeText() 会深拷贝 activeOrders +
// doneOrders 两组订单（逐字段复制），只为改一个按钮的倒计时文本。优化后：
//   - 每个 item_id 在「订单组」里的位置建成索引 _urgeIndex，tickCd 走局部路径
//     activeOrders[i].items[j].urge_text 更新，不再整表拷贝；
//   - 2s 轮询 reload 重建订单时同步重建索引，保证索引与数据一致。
// 行为不变（WXML 仍不用动态下标），只降低倒计时期间 setData 的数据量。
var api = require('../../utils/api.js');
var store = require('../../utils/store.js');
var config = require('../../config.js');
var fmt = require('../../utils/format.js');

Page({
  data: {
    activeOrders: [],
    doneOrders: [],
    loading: true,
    error: '',
    urgeCd: {},       // item_id → 剩余冷却秒
    unread: 0,
    empty: false,
    stages: fmt.STAGES  // 6 阶段刻度，静态数据只 setData 一次，不随 2s 轮询重建
  },

  onLoad: function () {
    var that = this;
    // 服务不通时一次请求要等满 8s 超时。若还按 2s/4s 无脑轮询，会同时堆起
    // 四五个请求，控制台刷一屏 ERR_CONNECTION_TIMED_OUT。所以：
    //   _busy：上一个请求没回来就跳过本轮，不并发；
    //   _netFail / _skip：连续网络失败后指数退避（最多跳过 16 轮 = 32s），
    //   成功一次立刻恢复原间隔。api.js 的地址自愈成功后请求会直接成功，
    //   因此换 WiFi 的场景根本不会进入退避。
    this._busy = { orders: false, notify: false };
    this._netFail = { orders: 0, notify: 0 };
    this._skip = { orders: 0, notify: 0 };
    this._urgeIndex = {};   // item_id → [{list, oi, ii}]，倒计时的局部路径索引
    this._poll = setInterval(function () {
      if (that._busy.orders) { return; }
      if (that._skip.orders > 0) { that._skip.orders -= 1; return; }
      that.reload();
    }, config.POLL_INTERVAL_MS);
    this._notify = setInterval(function () {
      if (that._busy.notify) { return; }
      if (that._skip.notify > 0) { that._skip.notify -= 1; return; }
      that.loadNotifications();
    }, config.NOTIFY_INTERVAL_MS);
    this._cd = setInterval(function () { that.tickCd(); }, 1000);
    this.reload();
    this.loadNotifications();
  },

  onUnload: function () {
    // 三个定时器必须全清：切 tab 回来会重新 onLoad，不清会叠加把演示机打爆
    clearInterval(this._poll);
    clearInterval(this._notify);
    clearInterval(this._cd);
  },

  onShow: function () { this.reload(); this.loadNotifications(); },

  onPullDownRefresh: function () {
    var that = this;
    this.reload().then(function () { wx.stopPullDownRefresh(); });
  },

  retry: function () { this.reload(); },

  reload: function () {
    var that = this;
    if (this._busy.orders) { return Promise.resolve(false); }
    this._busy.orders = true;
    return api.authed('GET', '/api/customer/orders').then(function (data) {
      that._busy.orders = false;
      that._netFail.orders = 0; that._skip.orders = 0;
      var all = (data.orders || []).map(fmt.decorateOrder);
      var active = [], done = [];
      all.forEach(function (order) {
        if (order.finished) { done.push(order); } else { active.push(order); }
      });
      // 最新的排前面
      active.reverse(); done.reverse();
      var activeDeco = that.applyUrge(active);
      var doneDeco = that.applyUrge(done);
      that._rebuildUrgeIndex(activeDeco, doneDeco);
      that.setData({
        activeOrders: activeDeco,
        doneOrders: doneDeco,
        empty: all.length === 0, loading: false, error: ''
      });
      return true;
    }).catch(function (err) {
      that._busy.orders = false;
      if (err.status === 401) {
        that.showAuthExpired();
        return false;
      }
      if (err.status === 0) {
        that._netFail.orders = Math.min(that._netFail.orders + 1, 4);
        that._skip.orders = Math.min(1 << that._netFail.orders, 16);
      }
      that.setData({
        loading: false,
        error: err.status === 0
          ? '连不上 ' + (err.baseUrl || api.getBaseUrl()) + '，稍后自动重试'
          : (err.message || '订单加载失败')
      });
      return false;
    });
  },

  // 会话失效后旧订单属于上一个顾客身份，不能继续展示或操作。
  showAuthExpired: function () {
    this._urgeIndex = {};
    this.setData({
      activeOrders: [],
      doneOrders: [],
      urgeCd: {},
      empty: false,
      loading: false,
      error: '登录状态已失效，请重新开桌后重试'
    });
  },

  // 把倒计时写进 item 字段，WXML 不用动态下标（urgeCd[dish.id] 在低版本会失效）
  applyUrge: function (orders) {
    var cd = this.data.urgeCd;
    return orders.map(function (order) {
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
    });
  },

  // 重建 item_id → 位置索引。订单列表每 2s 可能被轮询重建，索引必须与数据同批。
  _rebuildUrgeIndex: function (active, done) {
    var idx = {};
    [['activeOrders', active], ['doneOrders', done]].forEach(function (pair) {
      (pair[1] || []).forEach(function (order, oi) {
        (order.items || []).forEach(function (item, ii) {
          var key = String(item.id);
          if (!idx[key]) { idx[key] = []; }
          idx[key].push({ list: pair[0], oi: oi, ii: ii });
        });
      });
    });
    this._urgeIndex = idx;
  },

  loadNotifications: function () {
    var that = this;
    if (this._busy.notify) { return; }
    this._busy.notify = true;
    api.authed('GET', '/api/customer/notifications', { since: store.getReadSeq() })
      .then(function (data) {
        that._busy.notify = false;
        if (data.cursor_reset) { store.setReadSeq(0); }
        that._netFail.notify = 0; that._skip.notify = 0;
        that.setData({ unread: (data.notifications || []).length });
      }).catch(function (err) {
        that._busy.notify = false;
        if (err.status === 401) {
          that.showAuthExpired();
          return;
        }
        if (err.status === 0) {
          that._netFail.notify = Math.min(that._netFail.notify + 1, 4);
          that._skip.notify = Math.min(1 << that._netFail.notify, 16);
        }
        /* 通知失败不打扰订单主流程，只做退避 */
      });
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
        that.reload();   // reload 会用新 cd 重建订单文本与索引
      })
      .catch(function (err) {
        if (err.status === 401) {
          that.showAuthExpired();
          return;
        }
        // 429 才是真闸门（前端倒计时只是体验优化）
        wx.showToast({
          title: err.status === 429 ? (err.detail || '催菜太频繁') : (err.message || '催菜失败'),
          icon: 'none'
        });
      });
  },

  // 每秒递减冷却：走局部路径只更新倒计时单元格，不再整表拷贝订单。
  tickCd: function () {
    var cd = this.data.urgeCd;
    var keys = Object.keys(cd);
    if (!keys.length) { return; }
    var patch = {};
    var idx = this._urgeIndex || {};
    keys.forEach(function (key) {
      var left = cd[key] - 1;
      var cells = idx[key] || [];
      if (left <= 0) {
        delete cd[key];
        cells.forEach(function (c) {
          var base = c.list + '[' + c.oi + '].items[' + c.ii + '].';
          patch[base + 'urge_text'] = '催菜';
          patch[base + 'urge_disabled'] = false;
        });
      } else {
        cd[key] = left;
        cells.forEach(function (c) {
          var base = c.list + '[' + c.oi + '].items[' + c.ii + '].';
          patch[base + 'urge_text'] = left + 's';
          patch[base + 'urge_disabled'] = true;
        });
      }
    });
    patch.urgeCd = cd;
    this.setData(patch);
  },

  openDetail: function (e) {
    var id = Number(e.currentTarget.dataset.id);
    var all = this.data.activeOrders.concat(this.data.doneOrders);
    for (var i = 0; i < all.length; i++) {
      if (all[i].id === id) {
        store.setDetailOrder(all[i]);
        wx.navigateTo({ url: '/pages/order-detail/order-detail' });
        return;
      }
    }
  },

  goMenu: function () { wx.switchTab({ url: '/pages/menu/menu' }); },
  goNotifications: function () { wx.navigateTo({ url: '/pages/notifications/notifications' }); },
  goTrace: function () { wx.switchTab({ url: '/pages/trace/trace' }); },
  emptyAction: function () { this.goMenu(); }
});
