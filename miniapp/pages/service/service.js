// 智能客服与客诉：AI 即时受理 + 进度查询 + 忌口标签 + 补证重提。
//
// 口径（和后端 guest/service.py 一致，别在前端偷偷放宽）：
// - AI 只给分类与安抚话术，绝不显示「已批准/已退款」这类字样；
// - 涉及补偿必须等「组长核证据 → 经理终审」，界面如实显示当前环节；
// - 演示环境无支付，凭证不是退款流水。
var api = require('../../utils/api.js');
var store = require('../../utils/store.js');
var config = require('../../config.js');

var STATE = {
  submitted: { label: '待组长核实证据', tone: 'warn' },
  evidence_ok: { label: '待管理人员终审', tone: 'info' },
  approved: { label: '已批准 · 凭证已生成', tone: 'ok' },
  rejected: { label: '已驳回 · 可补证', tone: 'danger' },
  auto_closed: { label: '智能客服已答复', tone: 'ok' }
};

var COMPENSATIONS = config.COMPENSATION_OPTIONS || [
  { key: 'redo', label: '重做一份' },
  { key: 'waive', label: '本单免单' },
  { key: 'coupon', label: '补偿优惠券' }
];

// 后端证据 url 是相对路径（/api/...），小程序 <image>/previewImage 不认相对路径，
// 会当成代码包内文件而加载失败。显示时用绝对地址，提交时再还原成相对地址
// （后端 _build_evidences 明确要求 photo.url 以 /api/ 开头）。
function absEvidenceUrl(url) {
  if (!url) { return ''; }
  if (/^https?:\/\//i.test(url)) { return url; }
  return api.getBaseUrl() + url;
}
function relEvidenceUrl(url) {
  if (!url) { return ''; }
  var base = api.getBaseUrl();
  if (url.indexOf(base) === 0) { return url.slice(base.length); }
  return url;
}

function complaintContext() {
  return {
    base_url: api.getBaseUrl ? api.getBaseUrl() : '',
    customer_token: api.getToken ? api.getToken() : ''
  };
}

function pendingBelongsToCurrentSession(pending) {
  var context = complaintContext();
  return !!(pending && pending.event_id && pending.base_url && pending.customer_token &&
    pending.base_url === context.base_url &&
    pending.customer_token === context.customer_token);
}

// 转人工分级（后端 guest/handoff.py）：self_service 不显示，其余显示「谁几分钟到场」。
// 只展示「有人回您」的时限，不展示任何补偿承诺——补偿仍走审批。
function handoffText(esc) {
  esc = esc || {};
  if (!esc.level || esc.level === 'self_service') { return ''; }
  var line = esc.label || '人工接管';
  if (esc.owner) { line += ' · ' + esc.owner; }
  if (esc.promise_min) { line += ' ' + esc.promise_min + ' 分钟内到场'; }
  return line;
}

Page({
  data: {
    guestKey: '',
    tagOptions: [],
    tags: [],
    portrait: '',
    portraitMode: '',
    facts: {},
    topDishText: '',
    text: '',
    quickPhrases: [],
    orderIndex: 0,
    orderLabels: [],
    orderIds: [],
    wantsRefund: false,
    compensationIndex: 0,
    compensationLabels: [],
    evidenceText: '',
    evidenceImages: [],
    uploading: false,
    submitting: false,
    complaintPending: false,
    reply: null,
    complaints: [],
    loading: true,
    error: ''
  },

  onLoad: function () {
    var tags = store.getGuestTags();
    var options = config.GUEST_TAG_OPTIONS.map(function (t) {
      return { name: t, selected: tags.indexOf(t) >= 0 };
    });
    var comp = COMPENSATIONS.map(function (c) { return c.label; });
    var draft = store.getComplaintDraft ? store.getComplaintDraft() : null;
    draft = draft || {};
    this.draftOrderId = draft.order_id || '';
    this._draftCleared = false;
    this.setData({
      guestKey: api.getGuestKey(), tagOptions: options, tags: tags,
      compensationLabels: comp,
      quickPhrases: config.COMPLAINT_QUICK_PHRASES || [],
      text: draft.text || '', evidenceText: draft.evidence_text || '',
      evidenceImages: Array.isArray(draft.evidence_images) ? draft.evidence_images : [],
      wantsRefund: !!draft.wants_refund,
      compensationIndex: Number(draft.compensation_index) || 0,
      complaintPending: !!draft.event_id
    });
    this.refresh();
  },

  onShow: function () {
    if (this.pendingRefresh) { this.refresh(); }
  },

  onPullDownRefresh: function () {
    var that = this;
    var generation = (this.refreshSeq || 0) + 1;
    this.refresh().then(function () {
      if (that.isCurrentRefresh(generation)) { wx.stopPullDownRefresh(); }
    });
  },

  onHide: function () { this.saveDraft(); this.invalidateRefresh(); },
  onUnload: function () {
    this.saveDraft();
    this.unloaded = true;
    this.invalidateRefresh();
  },

  invalidateRefresh: function () {
    this.refreshSeq = (this.refreshSeq || 0) + 1;
    this.setData({ loading: false });
  },

  isCurrentRefresh: function (generation) {
    return !this.unloaded && this.refreshSeq === generation;
  },

  draftOf: function () {
    return {
      event_id: '', payload_snapshot: '', payload: null,
      base_url: '', customer_token: '',
      text: this.data.text || '', evidence_text: this.data.evidenceText || '',
      evidence_images: (this.data.evidenceImages || []).slice(),
      wants_refund: !!this.data.wantsRefund,
      compensation_index: Number(this.data.compensationIndex) || 0,
      order_id: this.draftOrderId || ''
    };
  },

  saveDraft: function () {
    if (this._draftCleared || !store.setComplaintDraft) { return; }
    var draft = this.draftOf();
    var hasContent = draft.text || draft.evidence_text || draft.evidence_images.length ||
      draft.wants_refund || draft.order_id;
    if (!hasContent && !this.data.complaintPending) {
      store.clearComplaintDraft();
      return;
    }
    if (this.data.complaintPending) {
      var pending = store.getComplaintDraft ? store.getComplaintDraft() : null;
      if (pending) {
        draft.event_id = pending.event_id || '';
        draft.payload_snapshot = pending.payload_snapshot || '';
        draft.payload = pending.payload || null;
        draft.base_url = pending.base_url || '';
        draft.customer_token = pending.customer_token || '';
      }
    }
    store.setComplaintDraft(draft);
  },

  refresh: function () {
    var that = this;
    var generation = (this.refreshSeq || 0) + 1;
    this.refreshSeq = generation;
    this.pendingRefresh = true;
    var key = api.getGuestKey();
    this.setData({ loading: true, error: '' });
    return Promise.all([
      api.authed('GET', '/api/customer/guest/profile', { guest_key: key }),
      api.authed('GET', '/api/customer/guest/complaints', { guest_key: key }),
      api.authed('GET', '/api/customer/orders')
    ]).then(function (res) {
      if (!that.isCurrentRefresh(generation)) { return; }
      var profile = res[0] || {};
      var complaints = (res[1] && res[1].complaints) || [];
      var orders = (res[2] && res[2].orders) || [];
      var facts = (profile.portrait && profile.portrait.facts) || {};
      var orderIds = orders.map(function (o) { return o.id; });
      var orderIndex = 0;
      if (that.draftOrderId) {
        var restoredIndex = orderIds.indexOf(that.draftOrderId);
        if (restoredIndex >= 0) { orderIndex = restoredIndex; }
      }
      that.setData({
        portrait: (profile.portrait && profile.portrait.portrait) || '',
        portraitMode: (profile.portrait && profile.portrait.mode) || '',
        facts: facts,
        topDishText: (facts.top_dishes || []).join('、'),
        complaints: complaints.map(that.decorate),
        orderLabels: orders.map(function (o) {
          return o.order_no + ' · ' + (o.table_id || '-') + ' 号桌';
        }),
        orderIds: orderIds, orderIndex: orderIndex
      });
    }).catch(function (err) {
      if (!that.isCurrentRefresh(generation)) { return; }
      that.setData({
        error: err.status === 0 ? '后厨服务暂不可达，稍后重试' : (err.message || '加载失败')
      });
    }).finally(function () {
      if (that.isCurrentRefresh(generation)) {
        that.pendingRefresh = false;
        that.setData({ loading: false });
      }
    });
  },

  // WXML 不能调函数，状态/文案全部在这里预处理成字段
  decorate: function (row) {
    var meta = STATE[row.state] || { label: row.state, tone: 'plain' };
    var ai = row.ai_suggestion || {};
    var handoff = row.handoff || {};
    return {
      id: row.id, complaint_no: row.complaint_no, text: row.text,
      category: row.category, state: row.state,
      state_label: meta.label, state_tone: meta.tone,
      amount: row.amount, wants_refund: row.wants_refund,
      voucher_no: row.voucher_no,
      // 顾客侧只显示对客说明：reject_reason 是管理端内部口径（金额上限、
      // 复核规则等），不能直接推给顾客；旧工单无 customer_reason 时兜底。
      reject_reason: row.customer_reason || row.reject_reason,
      reject_hint: row.customer_hint
        ? (row.customer_hint.next + '（' + row.customer_hint.days + ' 天内）') : '',
      need_feedback: !!row.need_feedback,
      feedback_score: row.feedback_score || 0,
      star_list: [1, 2, 3, 4, 5],
      reviewer: row.reviewer, approver: row.approver,
      version: row.version,
      ai_summary: ai.summary || '',
      ai_reply: row.ai_reply || '',
      ai_mode_label: ai.mode === 'live' ? '在线模型' : '离线规则引擎',
      degraded: ai.degraded_reason || '',
      handoff_text: handoffText(handoff),
      handoff_level: handoff.level || '',
      handoff_owner: handoff.owner || '',
      stage_label: row.stage_label || meta.label,
      blocker: row.blocker || '',
      blocker_owner: row.blocker_owner || '',
      overdue: !!row.overdue,
      sla_remain_min: row.sla_remain_min || 0,
      actions_text: (row.actions || []).map(function (a) {
        return a.detail || a.type;
      }).join('；'),
      urgent_text: (row.urgent || []).join('；'),
      can_supplement: !!row.can_supplement,
      compensation_note: row.compensation_note || '',
      history_count: (row.history || []).length,
      photo_urls: (row.evidences || []).filter(function (ev) {
        return ev.kind === 'photo' && ev.url;
      }).map(function (ev) { return absEvidenceUrl(ev.url); })
    };
  },

  onTextInput: function (e) {
    if (this.data.complaintPending || this.data.submitting) { return; }
    this.setData({ text: e.detail.value });
    this.saveDraft();
  },
  // 常用语句只填入、不自动提交：顾客还能补上菜名/时间等细节，
  // 后端拿到的信息越具体，阶段与卡点判断越准。
  onQuickPhrase: function (e) {
    if (this.data.complaintPending || this.data.submitting) { return; }
    var phrase = String(e.currentTarget.dataset.phrase || '');
    if (!phrase) { return; }
    var old = (this.data.text || '').trim();
    var next = old ? (old + '\n' + phrase) : phrase;
    this.setData({ text: next.slice(0, 500) });
    this.saveDraft();
    wx.showToast({ title: '已填入，可补充细节后提交', icon: 'none' });
  },
  onEvidenceInput: function (e) {
    if (this.data.complaintPending || this.data.submitting) { return; }
    this.setData({ evidenceText: e.detail.value });
    this.saveDraft();
  },

  // 选择并上传图片证据：wx.chooseMedia → 服务端二进制端点 → 拿到 url 存本地
  chooseImage: function () {
    if (this.data.uploading || this.data.submitting || this.data.complaintPending) {
      wx.showToast({ title: this.data.complaintPending
        ? '请先重试或放弃待确认提交' : '当前上传或提交尚未完成', icon: 'none' });
      return;
    }
    var that = this;
    var remain = 5 - this.data.evidenceImages.length;
    if (remain <= 0) {
      wx.showToast({ title: '最多 5 张图片', icon: 'none' });
      return;
    }
    wx.chooseMedia({
      count: remain, mediaType: ['image'], sizeType: ['compressed'],
      sourceType: ['album', 'camera'],
      success: function (res) {
        var files = (res.tempFiles || []).map(function (f) { return f.tempFilePath; });
        that.uploadImages(files);
      }
    });
  },

  uploadImages: function (files) {
    if (!files || !files.length || this.data.uploading || this.data.submitting ||
        this.data.complaintPending) { return; }
    var that = this;
    this.setData({ uploading: true });
    var base = api.getBaseUrl();
    var token = wx.getStorageSync(config.KEYS.TOKEN) || '';
    var guestKey = api.getGuestKey();
    var urls = this.data.evidenceImages.slice();
    var okCount = 0, failCount = 0, lastError = '';
    var index = 0;

    function uploadNext() {
      if (index >= files.length) {
        that.setData({ evidenceImages: urls.slice(0, 5), uploading: false });
        that.saveDraft();
        if (failCount === 0) {
          wx.showToast({ title: '已上传 ' + okCount + ' 张', icon: 'success' });
        } else if (okCount > 0) {
          wx.showToast({ title: okCount + ' 张成功，' + failCount + ' 张失败', icon: 'none' });
        } else {
          wx.showModal({
            title: '图片上传失败',
            content: (lastError || '请稍后重试') + '。请确认已开桌、图片小于 2MB。',
            showCancel: false
          });
        }
        return;
      }
      wx.uploadFile({
        url: base + '/api/customer/guest/evidence-upload',
        filePath: files[index], name: 'image',
        header: { 'X-Customer-Token': token, 'X-Guest-Key': guestKey },
        success: function (res) {
          var body = null;
          try { body = JSON.parse(res.data || '{}'); } catch (e) { body = null; }
          if (res.statusCode === 200 && body && body.ok && body.url) {
            okCount += 1;
            urls.push(absEvidenceUrl(body.url));
          } else {
            failCount += 1;
            lastError = (body && (body.detail || body.error)) || ('HTTP ' + res.statusCode);
          }
        },
        fail: function (e) {
          failCount += 1;
          lastError = (e && e.errMsg) || '网络异常';
        },
        complete: function () {
          index += 1;
          uploadNext();
        }
      });
    }
    uploadNext();
  },

  removeImage: function (e) {
    if (this.data.uploading || this.data.complaintPending) {
      wx.showToast({ title: this.data.complaintPending
        ? '待确认提交不能修改证据' : '上传中暂不能删除图片', icon: 'none' });
      return;
    }
    var idx = Number(e.currentTarget.dataset.index);
    var urls = this.data.evidenceImages.slice();
    urls.splice(idx, 1);
    this.setData({ evidenceImages: urls });
    this.saveDraft();
  },

  previewImage: function (e) {
    var url = e.currentTarget.dataset.url;
    wx.previewImage({ current: url, urls: this.data.evidenceImages });
  },

  previewTicketImage: function (e) {
    var d = e.currentTarget.dataset;
    wx.previewImage({ current: d.url, urls: d.urls || [d.url] });
  },
  onOrderChange: function (e) {
    if (this.data.complaintPending || this.data.submitting) { return; }
    var index = Number(e.detail.value) || 0;
    this.draftOrderId = this.data.orderIds[index] || '';
    this.setData({ orderIndex: index });
    this.saveDraft();
  },
  onCompensationChange: function (e) {
    if (this.data.complaintPending || this.data.submitting) { return; }
    this.setData({ compensationIndex: Number(e.detail.value) || 0 });
    this.saveDraft();
  },
  onRefundChange: function (e) {
    if (this.data.complaintPending || this.data.submitting) { return; }
    this.setData({ wantsRefund: !!e.detail.value });
    this.saveDraft();
  },

  toggleTag: function (e) {
    var name = e.currentTarget.dataset.name;
    var options = this.data.tagOptions.map(function (t) {
      if (t.name === name) { t.selected = !t.selected; }
      return t;
    });
    var tags = options.filter(function (t) { return t.selected; })
      .map(function (t) { return t.name; });
    store.setGuestTags(tags);
    this.setData({ tagOptions: options, tags: tags });
    wx.showToast({ title: '标签已保存，下次开桌生效', icon: 'none' });
  },

  buildComplaintPayload: function (eventId) {
    var text = (this.data.text || '').trim();
    var evidences = [];
    if (this.data.evidenceText.trim()) {
      evidences.push({ kind: 'text', content: this.data.evidenceText.trim() });
    }
    (this.data.evidenceImages || []).forEach(function (url) {
      // 本地存的是绝对地址（为了能显示），提交还原成 /api/... 相对地址
      evidences.push({ kind: 'photo', content: '', url: relEvidenceUrl(url) });
    });
    var payload = {
      guest_key: api.getGuestKey(),
      client_event_id: eventId,
      text: text,
      wants_refund: this.data.wantsRefund,
      compensation: COMPENSATIONS[this.data.compensationIndex].key,
      evidences: evidences
    };
    var orderId = this.draftOrderId || this.data.orderIds[this.data.orderIndex];
    if (orderId) { payload.order_id = orderId; }
    return payload;
  },

  clearPendingIdentity: function () {
    var draft = this.draftOf();
    draft.event_id = '';
    draft.payload_snapshot = '';
    draft.payload = null;
    if (store.setComplaintDraft) { store.setComplaintDraft(draft); }
    this.setData({ complaintPending: false });
  },

  discardComplaint: function () {
    var that = this;
    if (!this.data.complaintPending || this.data.submitting) { return; }
    wx.showModal({
      title: '放弃待确认提交',
      content: '仅在已核对工单列表、确认没有重复工单后放弃。若原请求已落单，放弃不会撤销它。',
      confirmText: '确认放弃',
      success: function (res) {
        if (!res.confirm) { return; }
        that._draftCleared = true;
        store.clearComplaintDraft();
        that.draftOrderId = '';
        that.setData({
          complaintPending: false, text: '', evidenceText: '', evidenceImages: [],
          wantsRefund: false, compensationIndex: 0, reply: null
        });
        wx.showToast({ title: '已放弃本次待确认提交', icon: 'none' });
      }
    });
  },

  submit: function () {
    var that = this;
    if (this.data.submitting || this.data.uploading) { return; }
    var text = (this.data.text || '').trim();
    if (text.length < 5) {
      wx.showToast({ title: '请至少填写 5 个字', icon: 'none' });
      return;
    }
    var pending = this.data.complaintPending
      ? (store.getComplaintDraft ? store.getComplaintDraft() : null) : null;
    if (this.data.complaintPending && !pendingBelongsToCurrentSession(pending)) {
      wx.showModal({
        title: '待确认提交属于旧会话或旧服务',
        content: '上次提交可能已落单，不能跨顾客令牌或后端地址重试。请切回原会话核对，或确认没有重复工单后放弃。',
        showCancel: false
      });
      return;
    }
    var eventId = pending && pending.event_id ? pending.event_id : '';
    var payload = this.buildComplaintPayload(eventId);
    if (this.data.complaintPending) {
      if (!pending || !pending.payload_snapshot ||
          JSON.stringify(payload) !== pending.payload_snapshot) {
        wx.showModal({
          title: '待确认内容已变化',
          content: '上次提交可能已落单，不能修改内容后复用事件号。请原样重试或先放弃。',
          showCancel: false
        });
        return;
      }
      // 重试严格使用首次提交体，避免订单列表刷新或本地显示地址变化影响它。
      payload = pending.payload || payload;
    } else {
      eventId = 'complaint-' + Date.now() + '-' +
        Math.random().toString(36).slice(2, 10);
      payload.client_event_id = eventId;
    }
    if (payload.wants_refund && !payload.order_id) {
      wx.showModal({
        title: '需要关联订单',
        content: '补偿申请要核对下单时的金额快照，请先在本机下过一单再提交。',
        showCancel: false
      });
      return;
    }
    var draft = this.draftOf();
    var context = complaintContext();
    draft.event_id = eventId;
    draft.payload_snapshot = JSON.stringify(payload);
    draft.payload = payload;
    draft.base_url = context.base_url;
    draft.customer_token = context.customer_token;
    store.setComplaintDraft(draft);
    this.setData({ submitting: true, reply: null, complaintPending: true });
    return api.authed('POST', '/api/customer/guest/complaints', payload)
      .then(function (data) {
        that._draftCleared = true;
        store.clearComplaintDraft();
        data.action_text = (data.actions || []).map(function (a) {
          return a.detail || a.type;
        }).join('；');
        data.urgent_text = (data.urgent || []).join('；');
        data.handoff_text = handoffText(data.handoff);
        data.handoff_level = (data.handoff || {}).level || '';
        that.setData({
          submitting: false, complaintPending: false, reply: data, text: '', evidenceText: '',
          evidenceImages: [], wantsRefund: false
        });
        wx.showToast({
          title: (data.actions && data.actions.length) ? '已受理并处理'
                 : (data.state === 'auto_closed' ? 'AI 已答复' : '已受理'),
          icon: 'success'
        });
        that.refresh();
      }).catch(function (err) {
        // 网络错误与 5xx 可能已在服务端落单，保留事件号与快照供原样重试。
        if (err.status && err.status < 500 && err.status !== 408 && err.status !== 429) {
          that.clearPendingIdentity();
        }
        that.setData({ submitting: false });
        wx.showModal({
          title: '提交失败',
          content: (err.detail || err.message || '请稍后重试') +
            (that.data.complaintPending ? '\n结果尚未确认，请原样重试或放弃。' : ''),
          showCancel: false
        });
      });
  },

  supplement: function (e) {
    var that = this;
    var id = Number(e.currentTarget.dataset.id);
    var version = Number(e.currentTarget.dataset.version);
    wx.showModal({
      title: '补充证据', content: '将附上一张现场照片的说明，工单会重新进入核实环节。',
      success: function (res) {
        if (!res.confirm) { return; }
        api.authed('POST', '/api/customer/guest/complaints/' + id + '/supplement', {
          guest_key: api.getGuestKey(),
          evidences: [{ kind: 'photo', content: '补充现场照片（演示占位）' }],
          expected_version: version
        }).then(function () {
          wx.showToast({ title: '已重新提交', icon: 'success' });
          that.refresh();
        }).catch(function (err) {
          wx.showModal({ title: '提交失败', content: err.message || '请刷新后重试', showCancel: false });
        });
      }
    });
  },

  // 结案回访：点星即提交，一单一次（服务端也会拦重复评价）
  rate: function (e) {
    var that = this;
    var id = Number(e.currentTarget.dataset.id);
    var score = Number(e.currentTarget.dataset.score);
    api.authed('POST', '/api/customer/guest/complaints/' + id + '/feedback', {
      guest_key: api.getGuestKey(), score: score
    }).then(function () {
      wx.showToast({ title: score <= 2 ? '已反馈，店长会联系您' : '谢谢您的评价', icon: 'none' });
      that.refresh();
    }).catch(function (err) {
      wx.showModal({ title: '评价失败', content: err.message || '请稍后重试', showCancel: false });
    });
  },

  retry: function () { this.refresh(); },
  goChat: function () { wx.navigateTo({ url: '/pages/chat/chat' }); },
  scrollComplaint: function () {
    wx.createSelectorQuery().select('#complaint-form').boundingClientRect(function (rect) {
      if (!rect) { wx.showToast({ title: '客诉表单加载中，请稍候', icon: 'none' }); return; }
      wx.pageScrollTo({ scrollTop: Math.max(0, rect.top - 80), duration: 250 });
    }).exec();
  },
  goOrders: function () { wx.switchTab({ url: '/pages/orders/orders' }); },
  goMenu: function () { wx.switchTab({ url: '/pages/menu/menu' }); }
});
