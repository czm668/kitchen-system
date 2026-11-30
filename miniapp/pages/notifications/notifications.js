// 消息中心：订阅消息的轮询模拟（A9-06）。按已读 readSeq 拉取增量通知，
// 进入页面后把最新 seq 记为已读；订单页的未读角标用同一个 readSeq。
var api = require('../../utils/api.js');
var store = require('../../utils/store.js');
var fmt = require('../../utils/format.js');

Page({
  data: {
    rows: [],
    loading: true,
    error: '',
    unread: 0
  },

  onLoad: function () { this.load(); },
  onShow: function () { this.load(); },
  onHide: function () { this.loadSeq = (this.loadSeq || 0) + 1; },
  onUnload: function () { this.unloaded = true; this.onHide(); },
  onPullDownRefresh: function () {
    var that = this;
    this.load().then(function () { wx.stopPullDownRefresh(); });
  },

  retry: function () { this.load(); },
  emptyAction: function () { this.goOrders(); },

  load: function () {
    var that = this;
    var generation = (this.loadSeq || 0) + 1;
    this.loadSeq = generation;
    this.setData({ loading: this.data.rows.length === 0 });
    var readSeq = store.getReadSeq();

    function apply(data, cursor, reset) {
      if (that.unloaded || that.loadSeq !== generation) { return; }
      var maxSeq = 0;
      var positions = {};
      // 普通轮询是增量：空数组表示“没有新消息”，不能把已展示的历史清掉。
      // 只有服务端游标重置后的恢复页才整体替换列表。
      var rows = reset ? that.data.rows.slice(0, 0) : that.data.rows.slice();
      rows.forEach(function (row, index) { positions[String(row.seq)] = index; });
      (data.notifications || []).forEach(function (row) {
        if (Number(row.seq) > maxSeq) { maxSeq = Number(row.seq); }
        var key = String(row.seq);
        var previous = positions[key] === undefined ? null : rows[positions[key]];
        var next = {
          seq: row.seq, message: row.message,
          time_text: fmt.timeText(row.time),
          kind_label: fmt.kindLabel(row.kind),
          order_no: row.order_no || '',
          unread: previous ? previous.unread : Number(row.seq) > cursor
        };
        if (positions[key] === undefined) {
          positions[key] = rows.length;
          rows.push(next);
        } else {
          rows[positions[key]] = next;
        }
      });
      rows.sort(function (a, b) { return Number(b.seq) - Number(a.seq); });
      var unread = rows.filter(function (row) { return row.unread; }).length;
      that.setData({ rows: rows, loading: false, error: '', unread: unread });
      // 只在确实拿到更新时写，避免无谓的 storage IO
      if (maxSeq > cursor) { store.setReadSeq(maxSeq); }
    }

    return api.authed('GET', '/api/customer/notifications', { since: readSeq })
      .then(function (data) {
        if (that.unloaded || that.loadSeq !== generation) { return; }
        if (!data.cursor_reset) {
          apply(data, readSeq, false);
          return;
        }
        // 服务端事件序列已重置：先清本地游标，再用服务端给的恢复点重取，
        // 不能拿重置前的旧 cursor 计算未读，也不能直接展示空的第一页。
        readSeq = 0;
        store.setReadSeq(0);
        var resume = Number(data.resume_from);
        if (!isFinite(resume) || resume < 0) { resume = 0; }
        return api.authed('GET', '/api/customer/notifications', { since: resume })
          .then(function (fresh) { apply(fresh, 0, true); });
      }).catch(function (err) {
        if (that.unloaded || that.loadSeq !== generation) { return; }
        that.setData({
          loading: false,
          error: err.status === 0 ? '后厨服务暂不可达，请检查连接' : (err.message || '消息加载失败')
        });
      });
  },

  markAllRead: function () {
    var rows = this.data.rows.map(function (row) {
      var copy = {};
      Object.keys(row).forEach(function (k) { copy[k] = row[k]; });
      copy.unread = false;
      return copy;
    });
    this.setData({ rows: rows, unread: 0 });
    wx.showToast({ title: '已全部标为已读', icon: 'none' });
  },

  goOrders: function () { wx.switchTab({ url: '/pages/orders/orders' }); }
});
