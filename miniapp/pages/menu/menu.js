// 点菜页：菜单浏览（搜索/分类/沽清筛选）→ 加购 → 去确认页。
// 购物车存在 utils/store.js（本地落盘），跨页面、跨冷启动保留。
//
// ## setData 性能约定（2026-11-21 优化）
// 26 道菜 × 每道十几个字段，整表 setData 一次要序列化几百个字段。点加号是
// 本页最高频操作，旧版每次 add/minus 都深拷贝全部菜品并整表 setData 两次
// （dishes + visible）。优化后：
//   - 加购/减购/切回页面：syncCart() 只 setData 变化的 qty + 合计（局部路径）；
//   - 搜索/分类/沽清：只 setData visible，且筛选条件与结果合并成一次 setData；
//   - 首屏 reload：dishes/visible/合计 一次成型，不再"先渲染再对齐"。
// 行为不变，只降低单次 setData 的数据量（可量化：见档案本轮变更记录）。
var api = require('../../utils/api.js');
var store = require('../../utils/store.js');
var fmt = require('../../utils/format.js');
var dishImages = require('../../utils/dish_images.js');   // 自动生成：code → 包内图路径
var visual = require('../../utils/menu_visual.js');       // 运营位与卖点（人手维护）

Page({
  data: {
    dishes: [],          // 全量（带 qty 字段，供 WXML 渲染加减）
    visible: [],         // 过滤后的展示列表
    categories: ['全部'],
    activeCategory: '全部',
    keyword: '',
    hideSoldOut: false,
    cartQty: 0,
    cartMoney: '0.00',
    loading: true,
    error: '',
    detail: null,        // 菜品详情弹层
    banner: visual.banner,
    soldOutMask: visual.soldOutMask,
    tableLabel: '3 号桌'   // 顶部用餐信息条用；onLoad/onShow 用本地值覆盖
  },

  onLoad: function () {
    // 桌台是本地展示信息（「我的」页可改），读storage即可，不额外发请求
    this.setData({ tableLabel: store.getTable() + ' 号桌' });
    this.reload();
  },

  onShow: function () {
    // 从确认页/别的 tab 回来时，购物车和桌台都可能已经变了
    this.setData({ tableLabel: store.getTable() + ' 号桌' });
    if (this.menuPending) { this.reload(); }
    else if (this.data.dishes.length) { this.syncCart(); }
  },

  onHide: function () {
    this.reloadSeq = (this.reloadSeq || 0) + 1;
    this.setData({ loading: false });
  },

  onUnload: function () {
    this.unloaded = true;
    this.onHide();
  },

  onPullDownRefresh: function () {
    var that = this;
    this.reload().then(function () { wx.stopPullDownRefresh(); });
  },

  retry: function () { this.reload(); },

  emptyAction: function () {
    this.setData({
      keyword: '', activeCategory: '全部', hideSoldOut: false,
      visible: this.computeVisible(null, {
        keyword: '', activeCategory: '全部', hideSoldOut: false
      })
    });
  },

  reload: function () {
    var that = this;
    var generation = (this.reloadSeq || 0) + 1;
    this.reloadSeq = generation;
    this.menuPending = true;
    this.setData({ loading: true, error: '' });
    return api.request('GET', '/api/customer/menu').then(function (data) {
      if (that.unloaded || that.reloadSeq !== generation) { return; }
      var dishes = (data.dishes || []).map(function (d) {
        return {
          id: d.id, code: d.code, name: d.name,
          category: d.category || '其他',
          price: d.price, price_text: fmt.money(d.price),
          sold_out: !!d.sold_out, estimate_minutes: d.estimate_minutes || 0,
          unavailable_reason: d.unavailable_reason || '',
          image: dishImages[d.code] || '',            // 没图不报错，走 .dish__ph 回退块
          featured: Object.prototype.hasOwnProperty.call(visual.featured, d.code),
          note: visual.featured[d.code] || '',        // 卖点只在主推位出现
          qty: 0
        };
      });
      // 菜单刷新后把已沽清项剔出购物车：否则要到提交时才被 409 整单拒绝
      store.pruneSoldOut(dishes);
      var cats = ['全部'];
      dishes.forEach(function (d) {
        if (cats.indexOf(d.category) < 0) { cats.push(d.category); }
      });
      // 购物车 qty 在 setData 之前对齐好，避免"先渲染 qty=0 再刷一遍"
      var rows = store.getCart();
      var summary = store.cartSummary(rows);
      var qtyMap = {};
      rows.forEach(function (row) { qtyMap[row.code] = row.qty; });
      dishes.forEach(function (d) { d.qty = qtyMap[d.code] || 0; });
      // 一次 setData 让 dishes / visible / 合计同时成型
      that.setData({
        dishes: dishes,
        visible: that.computeVisible(dishes),
        categories: cats,
        cartQty: summary.qty,
        cartMoney: summary.money_text,
        loading: false,
        error: ''
      });
      that.menuPending = false;
    }).catch(function (err) {
      if (that.unloaded || that.reloadSeq !== generation) { return; }
      that.menuPending = false;
      that.setData({ loading: false, error: err.message || '菜单加载失败' });
    });
  },

  // 加购/减购/切回页面都走这里：只把"与购物车不一致的 qty"写进 data。
  // 一次 setData 通常只有 2~4 个字段，而不是两个 26 项数组。
  syncCart: function () {
    var rows = store.getCart();
    var summary = store.cartSummary(rows);
    var qtyMap = {};
    rows.forEach(function (row) { qtyMap[row.code] = row.qty; });
    var patch = { cartQty: summary.qty, cartMoney: summary.money_text };
    this.data.dishes.forEach(function (d, i) {
      var q = qtyMap[d.code] || 0;
      if (d.qty !== q) { patch['dishes[' + i + '].qty'] = q; }
    });
    this.data.visible.forEach(function (d, j) {
      var q = qtyMap[d.code] || 0;
      if (d.qty !== q) { patch['visible[' + j + '].qty'] = q; }
    });
    this.setData(patch);
  },

  // 纯计算：按当前（或 overrides 覆盖的）筛选条件把 dishes 投影成 visible，
  // 不 setData。overrides 让"改筛选条件 + 刷新结果"合并成一次 setData。
  computeVisible: function (dishes, overrides) {
    var o = overrides || {};
    var kwRaw = o.keyword !== undefined ? o.keyword : (this.data.keyword || '');
    var kw = String(kwRaw).trim().toLowerCase();
    var cat = o.activeCategory !== undefined ? o.activeCategory : this.data.activeCategory;
    var hide = o.hideSoldOut !== undefined ? o.hideSoldOut : this.data.hideSoldOut;
    var rows = (dishes || this.data.dishes).filter(function (d) {
      if (cat !== '全部' && d.category !== cat) { return false; }
      if (hide && d.sold_out) { return false; }
      if (kw && (d.name + ' ' + d.category + ' ' + d.code).toLowerCase().indexOf(kw) < 0) {
        return false;
      }
      return true;
    });
    // 首屏要能看见主推：只在「全部分类 + 无搜索」时把主推位前置，其余保持原序，
    // 免得搜索/分类结果里菜品顺序跳来跳去
    if (cat === '全部' && !kw) {
      rows = rows.slice().sort(function (a, b) {
        return (b.featured ? 1 : 0) - (a.featured ? 1 : 0);
      });
    }
    return rows;
  },

  applyFilter: function () {
    this.setData({ visible: this.computeVisible() });
  },

  // 图挂了就退化成分类占位块：只改那一张图的 image 字段，不整表深拷贝
  onImgError: function (e) {
    var code = e.currentTarget.dataset.code;
    var patch = {};
    this.data.dishes.forEach(function (d, i) {
      if (d.code === code) { patch['dishes[' + i + '].image'] = ''; }
    });
    this.data.visible.forEach(function (d, j) {
      if (d.code === code) { patch['visible[' + j + '].image'] = ''; }
    });
    this.setData(patch);
  },

  onSearch: function (e) {
    var kw = e.detail.value;
    this.setData({ keyword: kw, visible: this.computeVisible(null, { keyword: kw }) });
  },

  clearSearch: function () {
    this.setData({ keyword: '', visible: this.computeVisible(null, { keyword: '' }) });
  },

  selectCategory: function (e) {
    var cat = e.currentTarget.dataset.cat;
    this.setData({ activeCategory: cat, visible: this.computeVisible(null, { activeCategory: cat }) });
  },

  toggleSoldOut: function () {
    var hide = !this.data.hideSoldOut;
    this.setData({ hideSoldOut: hide, visible: this.computeVisible(null, { hideSoldOut: hide }) });
  },

  findDish: function (code) {
    var list = this.data.dishes;
    for (var i = 0; i < list.length; i++) {
      if (list[i].code === code) { return list[i]; }
    }
    return null;
  },

  add: function (e) {
    var dish = this.findDish(e.currentTarget.dataset.code);
    if (!dish || dish.sold_out) { return; }
    store.addToCart(dish);
    this.syncCart();
  },

  minus: function (e) {
    store.changeQty(e.currentTarget.dataset.code, -1);
    this.syncCart();
  },

  openDetail: function (e) {
    var dish = this.findDish(e.currentTarget.dataset.code);
    if (dish) { this.setData({ detail: dish }); }
  },

  closeDetail: function () { this.setData({ detail: null }); },

  noop: function () { /* 弹层内部点击不冒泡关闭 */ },

  addFromDetail: function () {
    if (this.data.detail && !this.data.detail.sold_out) {
      store.addToCart(this.data.detail);
      this.syncCart();
      this.setData({ detail: null });
    }
  },

  goCart: function () {
    wx.navigateTo({ url: '/pages/cart/cart' });
  }
});
