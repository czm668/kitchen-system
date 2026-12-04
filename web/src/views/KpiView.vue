<script setup>
/**
 * A7-08 总览与 KPI 看板（登录后首页）。
 *
 * ## 页面职责
 *
 * 首屏回答「保护是否触发、哪些作业须停止、谁处置、是否复核」。
 * 通道未触发 ≠ 事故闭环；读数回落 ≠ 可复位；页面不替代现场生产许可。
 * 经营 KPI 收进折叠区，不能用空指标挤掉安全待办。
 *
 * ## 为什么 KPI 卡在没样本时显示破折号
 *
 * 「出餐时长 0 分钟」和「还没有出过餐」是两件完全不同的事。后端已经把样本数
 * 一起给过来（`samples`），前端负责把两者分开显示——这是答辩时最容易被抓的
 * 一个细节（「你们出餐只要 0 分钟？」）。
 *
 * ## 为什么「视觉违规数」没有数字
 *
 * 视觉模型还没训练（等 GPU/硬件），后端 `violations.available` 为 false。
 * 这里就显示「未接入」，**不显示 0**：0 的意思是「检测过、没有违规」。
 */
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import ChartPanel from '../components/ChartPanel.vue'
import StatCard from '../components/StatCard.vue'
import Icon from '../components/Icon.vue'
import { api } from '../api/client'
import { live, channels, telemetry, trippedGuards, connectionText, refresh } from '../stores/live'
import { can } from '../stores/auth'
import { chartTheme, hexA } from '../utils/chart'
import { deriveSafetyState } from '../utils/safety'
import { DASH, fmt, fmtDuration, fmtInt, fmtTime, fmtAgo, CHANNEL_STATE, describe } from '../utils/format'
import { toastError, toastOk } from '../composables/useToast'
import { createRequestScope } from '../utils/requestScope'

const eventFilter = ref('pending')
const demoEnabled = computed(() => live.overview?.environment?.demo_enabled === true)
const relayChannels = computed(() => channels.value.filter((ch) => ['CH1', 'CH2', 'CH3'].includes(ch.name)))
const pendingChannels = computed(() => relayChannels.value.filter((ch) => ch.state !== 'normal'))
const pendingTickets = computed(() => [...(live.overview?.pending_tickets || [])].sort((a, b) => {
  const rank = (ticket) => ticket.state === 'open' ? 0 : ticket.state === 'acknowledged' ? 1 : 2
  return rank(a) - rank(b) || (b.level || 0) - (a.level || 0) || (b.opened_at || 0) - (a.opened_at || 0)
}))
const visibleTickets = computed(() => pendingTickets.value.slice(0, 3))
const ticketFor = (event) => pendingTickets.value.find((row) => row.rule_id === event.rule_id)
const canRestore = computed(() => can('channel.restore'))
const safety = computed(() => deriveSafetyState({
  overview: live.overview,
  tripped: trippedGuards.value,
  pendingChannels: pendingChannels.value,
  pendingTickets: pendingTickets.value,
  error: live.error,
  connection: live.connection,
}))
const shownEvents = computed(() => live.events.filter((ev) => {
  if (ev.kind === 'hello' || ev.kind === 'bye') return false
  if (eventFilter.value === 'safety') return ['guard', 'channel', 'ticket', 'fault-escalate'].includes(ev.kind)
  if (eventFilter.value === 'pending') return ['guard', 'rule', 'channel', 'ticket', 'fault-escalate'].includes(ev.kind)
  return true
}).slice(0, 24))
function eventTone(ev) { return ev.level >= 3 || ev.kind === 'fault-escalate' ? 'danger' : toneOf(ev.kind) }
function eventStage(ev) {
  if (ev.event === 'released') return '信号已回落 ≠ 已复核'
  if (ev.event === 'fired' || ev.event === 'latched') return '已触发 · 查看同规则工单'
  const ticket = ticketFor(ev)
  if (ticket) return ticket.state === 'acknowledged' ? `处置中 · ${ticket.reviewer} · 待复核关单` : '待接单 / 待复核'
  if (['guard', 'rule'].includes(ev.kind)) return '未关联待办；查历史工单与审计'
  if (ev.kind === 'channel') return `已执行 · ${ev.by || '人工'}`
  return '已记录'
}
function channelReason(ch) {
  if (Object.keys(ch.sources).length) return '触发源仍在，保持保护输出'
  if (ch.state === 'releasing') return '信号已回落，待人工复位'
  if (ch.state === 'manual_reset_required') return '失效安全状态，须复核后复位'
  if (ch.state === 'degraded') return '链路降级，仅现场核验'
  return '无活动触发源，联锁已复位'
}
function channelSourceText(ch) {
  if (Object.keys(ch.sources).length) return '活动触发源'
  if (ch.state === 'normal') return '无活动触发源'
  return '触发源已回落'
}
function channelActionText(ch) {
  if (live.overview?.online === false) return '离线 · 现场处置'
  if (!canRestore.value) return '联系管理员复位'
  if (ch.name === 'CH3') return `复核 ${ch.reviewers.length}/2 · 申请复位`
  return '现场核验后复位'
}
function channelEvent(ch) {
  if (!ch.lastEvent) return '本次进程暂无关联事件'
  return `${ch.lastEvent.time || fmtTime(ch.lastEvent.ts)} · ${describeEvent(ch.lastEvent)}`
}
function channelTicket(ch) {
  return pendingTickets.value.find((row) => ch.lastSources.includes(row.rule_id) || Object.keys(ch.sources).includes(row.rule_id))
}
function ticketStateText(ticket) {
  if (ticket.recovered) return '信号已回落 · 待复核关单'
  if (ticket.state === 'acknowledged') return ticket.reviewer ? `${ticket.reviewer} 处置中 · 待复核` : '处置中 · 待复核'
  if (ticket.due_at && live.overview?.epoch > ticket.due_at) return '已超时 · 待接单'
  return '待接单'
}
function ticketTimeText(ticket) {
  const ago = ticket.opened_at != null ? fmtAgo(ticket.opened_at) : DASH
  return ago === DASH ? '开单时间未记录' : `${ago}开单`
}
function limitText(item) {
  const limit = live.overview?.metric_limits?.[item.id] || {}
  if (item.id === 'gas_level') return `正常 < ${fmt(limit.protection_max ?? 0.55, { digits: 2 })}；突变倍数亦判`
  if (item.id === 'sct_current') return '无独立正常区间；0 A 须结合排风指令与反馈核验'
  if (item.id === 'sterilize_temp') {
    const active = live.overview?.disinfection_active
    return active ? `消毒中 · 达标区间已计 ${fmtDuration(active.cumulative_sec)} · 剩余至少 ${fmtDuration(active.remaining_sec)}` : '无运行会话；当前温度不代表消毒达标'
  }
  const rules = limit.rules || []
  return rules.length ? rules.map((rule) => rule.bound_text).join('；') : (limit.protection_max ? `保护上限 ${limit.protection_max}` : '未配置正常区间')
}
/**
 * 量程刻度条（检定仪表台的结构签名，2026-12）。
 *
 * 旧实现把「读数 / 上限」直接当填充宽度——上限线就是条的右端点，刻线无处可画，
 * 读数逼近阈值时也看不出「还差多少」。现在把量程放大 30% 作余量：
 *   · fill = 读数 / (上限 × 1.3)，逼近上限时不会撑满；
 *   · tick = 保护上限的位置，一根 2px 刻线立在条上。
 * 读数越过刻线时 readingTone 会把填充转 warn/danger——「逼近刻线」在视觉上
 * 先于数字报警被看到。刻线位置来自真实 metric_limits 数据，这是只有这个
 * 项目能画出来的形状（答辩讲「视觉即判据」时它就是证据）。
 */
const SCALE_HEADROOM = 1.3
function readingScale(item) {
  if (item.v == null) return { fill: 0, tick: 0 }
  let bound
  if (item.id === 'gas_level') {
    bound = 0.55
  } else {
    const limit = live.overview?.metric_limits?.[item.id] || {}
    bound = limit.max ?? limit.protection_max
  }
  if (bound == null || bound <= 0) return { fill: 0, tick: 0 }
  const protection = item.id === 'gas_level'
    ? 0.55
    : (live.overview?.metric_limits?.[item.id]?.protection_max ?? bound)
  const range = bound * SCALE_HEADROOM
  return {
    fill: Math.min(100, Math.max(0, item.v / range * 100)),
    tick: Math.min(98, Math.max(0, protection / range * 100)),
  }
}
/**
 * 读数着色：从「只判燃气」扩展到一切有保护上限的指标。
 * 比例 = 读数 / 保护上限（fill/tick 即同分母之比）：
 *   ≥1 越限 danger；≥0.8 逼近 warn；其余 plain（中性墨色，彩色让给异常）。
 * 有量程才有判据——没有上限的指标（如 SCT 电流）保持 plain。
 */
function readingTone(item) {
  if (item.stale) return 'stale'
  if (item.id === 'gas_level') return item.v >= 0.55 ? 'danger' : item.v >= 0.44 ? 'warn' : 'ok'
  const { fill, tick } = readingScale(item)
  if (!tick) return 'plain'
  const ratio = fill / tick
  return ratio >= 1 ? 'danger' : ratio >= 0.8 ? 'warn' : 'plain'
}
const TONE_CLASS = { danger: 'is-danger', warn: 'is-warn', stale: 'is-stale' }

/* 读数刷新闪现：值变化的那一格做一次 600ms 呼吸（keyframes 全站共用）。
   5 秒轮询里绝大多数项不变，只有真的动了的那一项会亮一下——
   「哪块数据刚更新」用余光就能扫到。 */
const flashing = ref(new Set())
let prevVals = new Map()
let flashTimer = null
watch(telemetry, (items) => {
  const next = new Set()
  for (const item of items) {
    const prev = prevVals.get(item.id)
    if (prev !== undefined && item.v != null && prev !== item.v) next.add(item.id)
    prevVals.set(item.id, item.v)
  }
  prevVals = new Map(prevVals)
  if (!next.size) return
  flashing.value = next
  clearTimeout(flashTimer)
  flashTimer = setTimeout(() => { flashing.value = new Set() }, 700)
})

const kpi = ref(null)
const loading = ref(true)
const seeding = ref(false)
const scope = createRequestScope()
let inFlight = null


/** 关键遥测：安全类的四个先放，剩下的按分组排。 */
const KEY_METRICS = ['gas_level', 'hood_temp', 'fridge_temp', 'freezer_temp',
  'sterilize_temp', 'sample_temp', 'sct_current', 't']

const keyTelemetry = computed(() => {
  const map = Object.fromEntries(telemetry.value.map((item) => [item.id, item]))
  return KEY_METRICS.map((id) => map[id]).filter(Boolean)
})

const counts = computed(() => live.overview?.counts || {})

const cookOption = computed(() => {
  const theme = chartTheme()
  const rows = kpi.value?.history || []
  if (!rows.length) {
    // 没有分档数据时用当前均值画一根柱，总比空白好读
    const value = kpi.value?.cook_duration?.value
    return {
      xAxis: { type: 'category', data: value == null ? [] : ['当前均值'] },
      yAxis: { type: 'value', name: '秒' },
      series: value == null ? [] : [{
        type: 'bar', data: [value], barWidth: 40,
        itemStyle: { color: hexA(theme.accent, 0.75), borderRadius: [4, 4, 0, 0] },
      }],
    }
  }
  return {
    xAxis: { type: 'category', data: rows.map((row) => row.label) },
    yAxis: { type: 'value', name: '秒' },
    series: [{ type: 'bar', data: rows.map((row) => row.value), barWidth: '52%' }],
  }
})

const disinfectOption = computed(() => {
  const theme = chartTheme()
  const data = kpi.value?.disinfection
  const rate = data?.value
  const has = rate !== null && rate !== undefined
  return {
    series: [{
      type: 'gauge',
      startAngle: 210, endAngle: -30,
      min: 0, max: 100,
      radius: '96%',
      center: ['50%', '62%'],
      progress: {
        show: true, width: 12,
        itemStyle: { color: has && rate >= 90 ? theme.ok : theme.warn },
      },
      axisLine: { lineStyle: { width: 12, color: [[1, theme.line]] } },
      axisTick: { show: false },
      splitLine: { show: false },
      axisLabel: { show: false },
      pointer: { show: false },
      title: { show: false },
      detail: {
        offsetCenter: [0, '-2%'],
        fontSize: 24,
        fontFamily: theme.mono,
        color: theme.text,
        formatter: has ? `{v|${fmt(rate, { digits: 1 })}%}` : '{v|—}',
        rich: { v: { fontSize: 24, fontFamily: theme.mono } },
      },
      data: [{ value: has ? rate : 0 }],
    }],
  }
})

async function load({ silent = false } = {}) {
  if (inFlight) return inFlight
  const token = scope.begin()
  if (!silent) loading.value = true
  const pending = (async () => {
    try {
      const next = await api.get('/api/kpi')
      if (scope.isCurrent(token)) kpi.value = next
    } catch (err) {
      if (scope.isCurrent(token) && !silent) toastError(err, 'KPI 加载失败')
    } finally {
      if (scope.isCurrent(token)) {
        inFlight = null
        loading.value = false
      }
    }
  })()
  inFlight = pending
  return pending
}

async function seedDemo() {
  seeding.value = true
  try {
    const data = await api.post('/api/demo/orders', {})
    toastOk(`已生成 ${data.created} 单${data.skipped?.length ? `，跳过 ${data.skipped.length} 项（沽清/停售）` : ''}`)
    await load()
  } catch (err) {
    toastError(err, '生成演示订单失败')
  } finally {
    seeding.value = false
  }
}

/* ---------------------------------------------------------------- 事件文案 */
const KIND_LABEL = {
  rule: '规则', guard: '保护', order: '订单', cooking: '工序', station: '工位', ticket: '工单',
  channel: '通道', network: '网络', param: '参数', admission: '准入',
  dish: '菜品', inject: '注入', 'fault-escalate': '升级', hello: '连接', bye: '重连',
}
const KIND_TONE = {
  guard: 'danger', rule: 'warn', ticket: 'warn', 'fault-escalate': 'danger',
  channel: 'info', network: 'info', param: 'info', admission: 'info',
  order: 'ok', cooking: 'info', station: 'plain', dish: 'plain', inject: 'warn',
  hello: 'plain', bye: 'plain',
}

function kindLabel(kind) {
  return KIND_LABEL[kind] || kind
}

function toneOf(kind) {
  return KIND_TONE[kind] || 'plain'
}

function describeEvent(ev) {
  if (ev.message) return ev.message
  if (ev.kind === 'order') {
    if (ev.order_no) return `订单 ${ev.order_no} → ${ev.state || ''}`
    if (ev.item_id) return `子项 #${ev.item_id} → ${ev.state || ''}`
    return '订单状态变化'
  }
  if (ev.kind === 'channel') return `${ev.action}（${ev.channel}）${ev.label || ''}`
  if (ev.kind === 'network') {
    return ev.online ? '网络恢复' : `网络断开，本地排队 ${ev.queued ?? 0} 条`
  }
  if (ev.kind === 'admission') return `刷卡 ${ev.card || ''}：${ev.ok ? '通过' : '拒绝'}`
  if (ev.kind === 'param') {
    return `参数变更：${(ev.changed || []).join('、') || ev.time_scale || ''}`
  }
  if (ev.kind === 'ticket') return `工单 #${ev.id} → ${ev.state}`
  if (ev.kind === 'inject') return `演示注入：${Object.keys(ev.metrics || {}).join(',')}`
  return ev.kind
}

let timer = null
onMounted(() => {
  load()
  // KPI 是全站唯一需要「定期重算」的页面：其它页靠事件推送就够，
  // 但出餐时长/达标率是聚合值，只能重新查
  timer = setInterval(() => {
    load({ silent: true })
    // 事件稀疏时也重算数据年龄；否则静止页面会把过期读数一直标成「新鲜」。
    refresh({ silent: true }).catch(() => {})
  }, 5000)
})
onBeforeUnmount(() => {
  scope.invalidate()
  inFlight = null
  if (timer) clearInterval(timer)
  clearTimeout(flashTimer)
})
</script>

<template>
  <div class="stack overview">
    <div v-if="demoEnabled" class="demo-watermark" role="note">
      <span class="tag warn">演示环境</span>
      <span>数据与事件可能为模拟，不得作为真实生产凭证</span>
    </div>
    <section class="safety-summary" :class="safety.tone" aria-live="polite">
      <div class="safety-icon"><Icon :name="safety.tone === 'ok' ? 'check' : 'alert'" :size="22" /></div>
      <div class="safety-main">
        <div class="safety-heading"><h2>{{ safety.title }}</h2><span class="safety-guards">{{ safety.guardSummary }}</span></div>
        <p>{{ safety.text }}</p>
      </div>
      <div class="summary-counts">
        <div><strong>{{ safety.counts.triggered }}</strong><span>活动触发源</span></div>
        <div><strong>{{ safety.counts.pendingChannels }}</strong><span>通道待复位</span></div>
        <div><strong>{{ safety.counts.pendingTickets }}</strong><span>工单未闭环</span></div>
      </div>
    </section>

    <div class="grid grid-2 mid">
      <!-- 三通道 -->
      <section class="panel">
        <div class="panel-head">
          <span class="panel-title">联锁与设备状态</span>
          <span class="panel-sub mono">{{ counts.busy_stations ?? 0 }}/{{ counts.stations ?? 0 }} 工位占用 · {{ relayChannels.find(ch => ch.name === 'CH3')?.state === 'normal' ? 'CH3 已复位' : 'CH3 禁止上电' }}</span>
        </div>
        <div class="panel-body chan-body">
          <div class="chans">
            <div v-for="ch in relayChannels" :key="ch.name" class="chan" :class="ch.state">
              <div class="chan-top"><span class="mono chan-name">{{ ch.name }}</span><span class="tag" :class="describe(CHANNEL_STATE, ch.state).tone">{{ describe(CHANNEL_STATE, ch.state).label }}</span></div>
              <div class="chan-label">{{ ch.label }}</div>
              <p class="channel-reason">{{ channelReason(ch) }}</p>
              <div class="channel-meta">
                <span class="source-state" :class="{ danger: Object.keys(ch.sources).length }">{{ channelSourceText(ch) }}</span>
                <span v-if="channelTicket(ch)" class="related-ticket">关联 #{{ channelTicket(ch).id }}</span>
              </div>
              <div v-if="Object.keys(ch.sources).length" class="sources">
                <span v-for="(level, name) in ch.sources" :key="name" class="src mono">{{ name }}·P{{ level }}</span>
              </div>
              <div class="channel-actions">
                <a v-if="ch.state !== 'normal'" href="#/control" class="channel-action">{{ channelActionText(ch) }} →</a>
                <a v-else href="#/control" class="channel-audit">操作与审计</a>
              </div>
              <details v-if="ch.state !== 'normal'" class="channel-detail">
                <summary>状态记录</summary>
                <dl class="channel-facts">
                  <div><dt>最近事件</dt><dd>{{ channelEvent(ch) }}</dd></div>
                  <div><dt>状态改变</dt><dd>{{ ch.changedAt ? fmtTime(ch.changedAt) : '未记录' }}</dd></div>
                  <div><dt>设备 / 数据</dt><dd>{{ live.overview?.online ? '链路在线' : '链路离线' }}；反馈在控制页核验</dd></div>
                  <div v-if="ch.name === 'CH2'"><dt>执行反馈</dt><dd>电流 0 A 不代表故障，结合指令与反馈检查</dd></div>
                </dl>
              </details>
            </div>
          </div>
        </div>
      </section>

      <!-- 关键遥测 -->
      <section class="panel">
        <div class="panel-head">
          <span class="panel-title">关键读数</span>
          <span class="panel-sub mono">
            {{ live.overview?.profile ? `档位 ${live.overview.profile}` : '' }}
          </span>
        </div>
        <div class="panel-body tight">
          <!-- 读数网格：4 行 × 2 列，值优先排版——标签 11px 在上，读数 24px
               mono 在下（整页最大的字），量程条与判据行收尾。
               旧排法把读数塞在行右侧 14px 里，和标签、时间戳抢注意力，
               「关键读数」四个字里最不关键的反而是读数本身。 -->
          <div class="readings">
            <div v-for="item in keyTelemetry" :key="item.id" class="reading"
                 :class="[TONE_CLASS[readingTone(item)], { flash: flashing.has(item.id) }]">
              <div class="reading-top">
                <span class="r-label">{{ item.label }}</span>
                <span class="r-time tiny" :class="item.stale ? 'stale-text' : 'muted'">
                  {{ item.ts ? fmtTime(item.ts) : '未采样' }}{{ item.stale ? ' · 已过期' : '' }}
                </span>
              </div>
              <div class="r-value num">{{ fmt(item.v, { digits: item.id === 'gas_level' ? 3 : 1, fallback: '—' }) }}<em v-if="item.unit">{{ item.unit }}</em></div>
              <div v-if="readingScale(item).tick" class="reading-track" aria-hidden="true"><i :class="readingTone(item)" :style="{ transform: `scaleX(${(readingScale(item).fill / 100).toFixed(4)})` }"></i><b class="tick" :style="{ left: `${readingScale(item).tick}%` }"></b></div>
              <div class="reading-rule"><a href="#/environment" title="查看趋势与采样明细">{{ limitText(item) }} · 趋势 →</a></div>
            </div>
          </div>
        </div>
      </section>
    </div>

    <section class="panel pending-panel">
      <div class="panel-head">
        <span class="panel-title">待复核工单<span v-if="pendingTickets.length" class="panel-sub"> · {{ pendingTickets.length }} 单未闭环</span></span>
        <a href="#/tickets" class="panel-sub">查看全部 →</a>
      </div>
      <div class="panel-body">
        <ul v-if="visibleTickets.length" class="todo-list">
          <li v-for="ticket in visibleTickets" :key="ticket.id">
            <span class="tag" :class="ticket.recovered || ticket.state === 'acknowledged' ? 'warn' : 'danger'">{{ ticketStateText(ticket) }}</span>
            <span class="ticket-message" :title="ticket.message">#{{ ticket.id }} · {{ ticket.message }}</span>
            <span class="ticket-time">{{ ticketTimeText(ticket) }}</span>
            <a href="#/tickets">去复核</a>
          </li>
        </ul>
        <div v-else class="empty">无待复核工单。</div>
        <p v-if="pendingTickets.length > visibleTickets.length" class="todo-more">仅显示优先 {{ visibleTickets.length }} 单，其余 {{ pendingTickets.length - visibleTickets.length }} 单请在工单中心处理。</p>
      </div>
    </section>

    <details class="secondary">
      <summary>运营指标（无样本不展示 0，不挤占安全首屏）</summary>
      <!-- 台账行：经营指标刻意低安全一等——无卡片外衣，数字坐在画布上，
           指标之间用发丝线分隔（票据的排法）。层级靠材质差异表达。 -->
      <div class="ledger">
        <StatCard
          ledger
          label="出餐时长（派单→出餐）"
          :value="kpi?.cook_duration?.value == null ? null : fmt(kpi.cook_duration.value, { digits: 0 })"
          unit="秒"
          :hint="kpi?.cook_duration?.p90 != null ? `P90 ${fmt(kpi.cook_duration.p90, { digits: 0 })} 秒` : ''"
          :note="kpi?.cook_duration?.note || ''"
          :samples="kpi?.cook_duration?.samples ?? null"
          :loading="loading"
          :tone="kpi?.cook_duration?.value == null ? 'plain' : 'info'"
          icon="orders"
        />
        <StatCard
          ledger
          label="视觉违规数"
          :value="kpi?.violations?.available ? fmtInt(kpi.violations.value) : '未接入'"
          :unit="kpi?.violations?.available ? '次' : ''"
          :note="kpi?.violations?.note || (kpi?.violations?.available ? '观测样本内的违规次数' : '视觉运行时未接入或暂无有效样本')"
          :samples="kpi?.violations?.samples ?? null"
          :loading="loading"
          :tone="kpi?.violations?.available ? (kpi.violations.value > 0 ? 'warn' : 'ok') : 'plain'"
          icon="shield"
        />
        <StatCard
          ledger
          label="告警处置时长（开单→关单）"
          :value="kpi?.alarm_handle?.value == null ? null : fmt(kpi.alarm_handle.value, { digits: 0 })"
          unit="秒"
          :note="kpi?.alarm_handle?.note || ''"
          :samples="kpi?.alarm_handle?.samples ?? null"
          :loading="loading"
          :tone="kpi?.alarm_handle?.value == null ? 'plain' : 'warn'"
          icon="ticket"
        />
        <StatCard
          ledger
          label="消毒达标率"
          :value="kpi?.disinfection?.value == null ? null : fmt(kpi.disinfection.value, { digits: 1 })"
          unit="%"
          :hint="kpi?.disinfection?.samples ? `${kpi.disinfection.passed}/${kpi.disinfection.samples} 次达标` : ''"
          :note="kpi?.disinfection?.note || ''"
          :samples="kpi?.disinfection?.samples ?? null"
          :loading="loading"
          :tone="kpi?.disinfection?.value == null ? 'plain' : (kpi.disinfection.value >= 90 ? 'ok' : 'warn')"
          icon="shield"
        />
      </div>
      <div class="grid grid-2">
        <section class="panel">
          <div class="panel-head"><span class="panel-title">出餐时长<span class="panel-sub"> · 派单到出餐，单位秒</span></span></div>
          <div class="panel-body"><ChartPanel :option="cookOption" :height="180" :is-empty="kpi?.cook_duration?.samples === 0" empty="暂无完成出餐样本；完成业务流程后自动统计" label="出餐时长：派单到出餐的耗时" /></div>
        </section>
        <section class="panel">
          <div class="panel-head"><span class="panel-title">历史消毒达标率<span class="panel-sub"> · 不含进行中会话</span></span></div>
          <div class="panel-body"><ChartPanel :option="disinfectOption" :height="180" :is-empty="kpi?.disinfection?.samples === 0" empty="暂无已结束会话，不能计算历史达标率" label="已结束消毒会话达标率" /></div>
        </section>
      </div>
    </details>

    <!-- 事件流 -->
    <section class="panel">
      <div class="panel-head">
        <span class="panel-title">事件与处置留痕<span class="panel-sub"> · {{ connectionText }} · 最多保留 200 条</span></span>
        <div class="row">
          <select v-model="eventFilter" aria-label="筛选事件"><option value="pending">安全相关</option><option value="safety">保护动作 / 通道 / 工单</option><option value="all">全部事件</option></select>
          <button v-if="demoEnabled" class="btn sm" type="button" @click="seedDemo" :disabled="seeding"><Icon name="play" :size="12" />{{ seeding ? '生成中…' : '生成演示订单（仅演示）' }}</button>
          <button class="btn ghost sm" type="button" @click="refresh().catch(err => toastError(err, '同步失败'))" title="补拉最新快照与历史；平时由实时通道自动更新"><Icon name="refresh" :size="12" />同步历史</button>
          <a v-if="can('param.write')" class="btn ghost sm" href="#/control">审计入口</a>
        </div>
      </div>
      <div class="panel-body tight">
        <div v-if="!shownEvents.length" class="empty">
          当前筛选下暂无事件；不代表历史无事故，请查工单与审计。
        </div>
        <ul v-else class="events">
          <li v-for="(ev, index) in shownEvents" :key="ev.seq || index" class="event">
            <span class="mono tiny muted time">{{ ev.time || fmtTime(ev.ts) }}</span>
            <span class="tag" :class="eventTone(ev)">{{ ev.level ? `L${ev.level} · ` : '' }}{{ kindLabel(ev.kind) }}</span>
            <span class="text"><span>{{ describeEvent(ev) }}</span><small>{{ eventStage(ev) }}<template v-if="ev.rule_id"> · 关联 {{ ev.rule_id }}</template><template v-if="ev.channel"> · {{ ev.channel }}</template><a v-if="['guard', 'rule', 'ticket'].includes(ev.kind)" href="#/tickets"> · 处置 / 复核</a></small></span>
          </li>
        </ul>
      </div>
    </section>
  </div>
</template>

<style scoped>
.overview { gap: var(--sp-3); }
.safety-summary {
  display: flex;
  align-items: center;
  gap: 14px;
  padding: 15px 18px;
  border: 1px solid var(--line);
  border-left: 4px solid var(--line-strong);
  border-radius: var(--radius-sm);
  background: var(--panel);
  box-shadow: var(--shadow-1);
}
.safety-icon {
  width: 38px;
  height: 38px;
  display: grid;
  place-items: center;
  flex: none;
  border-radius: 50%;
  background: var(--panel-2);
  color: var(--text-2);
}
.safety-main { flex: 1; min-width: 0; }
.safety-heading { display: flex; align-items: baseline; gap: 12px; flex-wrap: wrap; }
.safety-summary h2 { margin: 0; font-size: var(--fs-md); }
.safety-summary p { margin: 3px 0 0; color: var(--text-2); line-height: 1.5; font-size: var(--fs-sm); }
.safety-guards { color: var(--muted); font-size: var(--fs-xs); }
.safety-summary.danger { border-left-color: var(--danger); }
.safety-summary.danger .safety-icon { color: var(--danger-ink); background: var(--danger-soft); }
.safety-summary.warn { border-left-color: var(--warn); }
.safety-summary.warn .safety-icon { color: var(--warn-ink); background: var(--warn-soft); }
.safety-summary.ok { border-left-color: var(--ok); }
.safety-summary.ok .safety-icon { color: var(--ok-ink); background: var(--ok-soft); }
.summary-counts { margin-left: auto; display: flex; gap: 0; flex: none; }
.summary-counts > div { min-width: 86px; padding: 0 14px; text-align: center; border-left: 1px solid var(--line); }
.summary-counts strong { display: block; font-family: var(--mono); font-size: 22px; line-height: 1.15; font-variant-numeric: tabular-nums; letter-spacing: -0.02em; }
.summary-counts span { display: block; margin-top: 2px; color: var(--muted); font-size: var(--fs-2xs); }
.todo-list { list-style: none; padding: 0; margin: 0; display: grid; }
.todo-list li { display: grid; grid-template-columns: 150px minmax(0, 1fr) 96px 64px; align-items: center; gap: 12px; padding: 10px 0; line-height: 1.45; border-bottom: 1px solid var(--line); }
.todo-list li:first-child { padding-top: 0; }
.todo-list li:last-child { padding-bottom: 0; border-bottom: none; }
.todo-list .tag { justify-self: start; }
.ticket-message { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; color: var(--text-2); }
.ticket-time { color: var(--muted); font-size: var(--fs-xs); text-align: right; white-space: nowrap; }
.todo-list a { display: inline-flex; align-items: center; min-height: 32px; white-space: nowrap; text-align: right; }
.todo-more { margin: 10px 0 0; color: var(--muted); font-size: var(--fs-xs); }
.pending-panel .panel-body { padding-top: 12px; padding-bottom: 12px; }
.secondary { border: 1px solid var(--line); border-radius: var(--radius); background: var(--panel); padding: 12px; }
.secondary > summary { cursor: pointer; font-size: var(--fs-sm); color: var(--text-2); font-weight: 600; }
.secondary[open] > summary { margin-bottom: 12px; }
.secondary > .ledger { margin-top: 12px; }
/* 台账行：数字坐画布，发丝线分隔。窄屏折成两列，行间用上下间距表达分组。 */
.ledger { display: flex; align-items: stretch; }
.ledger > * { flex: 1 1 0; min-width: 0; padding-left: var(--sp-4); border-left: 1px solid var(--line); }
.ledger > *:first-child { padding-left: 0; border-left: none; }
@media (max-width: 780px) {
  .ledger { flex-wrap: wrap; row-gap: 14px; }
  .ledger > * { flex: 1 1 42%; }
  .ledger > *:nth-child(odd) { padding-left: 0; border-left: none; }
}
.demo-watermark { display: flex; align-items: center; justify-content: center; gap: 8px; color: var(--warn-ink); font-size: var(--fs-xs); }
.channel-facts { margin: 4px 0; display: grid; gap: 7px; font-size: var(--fs-xs); }
.channel-facts > div { display: grid; gap: 3px; }
.channel-facts dt { color: var(--muted); font-size: var(--fs-2xs); }
.channel-facts dd { margin: 0; line-height: 1.45; }
/* 文本链接的有效命中高度统一到 WCAG 2.5.8 的 24px 下限；保持轻量链接外观，
   不把每行读数改成按钮组。行内“处置/复核”同样获得明确热区与 hover 反馈。 */
.reading-rule a,
.pending-panel .panel-head > a,
.event .text small a {
  display: inline-flex;
  align-items: center;
  min-height: 24px;
  vertical-align: middle;
}
.reading-rule a:hover,
.pending-panel .panel-head > a:hover,
.event .text small a:hover { color: var(--accent-ink); text-decoration: underline; }
/* 量程刻度条（检定仪表台的结构签名）：填充 scaleX（合成层，刷新不触发布局），
   刻线立在保护上限位置。条高 8px——3px 的细线在整页里根本看不见，
   8px 才配得上 24px 的读数本体。首次挂载从 0 播到当前值（600ms），
   之后数据刷新交给 transition。刻线读数越限时转红——「限位针」。
   overflow 可见是为了让刻线上下各探出 3px——像量具上的限位针。 */
@keyframes track-in {
  from { transform: scaleX(0); }
}
.reading-track {
  position: relative;
  height: 8px;
  background: var(--surface-3);
  border-radius: 4px;
}
.reading-track i {
  display: block;
  height: 100%;
  border-radius: 4px;
  background: var(--accent);
  transform-origin: left center;
  transition: transform 420ms var(--ease-out), background 280ms var(--ease-out);
  animation: track-in 600ms var(--ease-out) backwards;
}
.reading-track i.ok { background: var(--ok); }
.reading-track i.warn { background: var(--warn); }
.reading-track i.danger { background: var(--danger); }
.reading-track .tick {
  position: absolute;
  top: -3px;
  bottom: -3px;
  width: 2px;
  margin-left: -1px;
  border-radius: 1px;
  background: var(--text-2);
  opacity: 0.8;
}
.reading.is-danger .reading-track .tick { background: var(--danger); opacity: 1; }
.stale-text { color: var(--danger-ink); font-weight: 600; }
.event .text { min-width: 0; flex: 1; }
.event .text small { display: block; color: var(--muted); margin-top: 3px; font-size: var(--fs-2xs); }
.row select { min-height: 30px; background: var(--panel); color: var(--text); border: 1px solid var(--line); border-radius: var(--radius-sm); }
.chans { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 10px; }
/* 这一行两栏强行等高：左侧只有三张短卡片，右侧是 4 行读数表。
   等高的收益是「面板底边对齐」，代价是左栏卡片内部要拉开分布——
   卡片内用 space-between 把状态、名称、触发源分到上中下，看起来是排版，
   而不是「一块面板下面空了一截」。 */
.mid { align-items: stretch; }
.mid > .panel { display: flex; flex-direction: column; }
.mid > .panel > .chan-body { flex: 1; display: flex; }
.mid .chans { flex: 1; align-items: stretch; }
/* 读数网格：4 行 × 2 列。值优先竖排：标签 / 大读数 / 量程条 / 判据行。
   分割线画在单元格上，不用表格是为了让每格内部自由分四层。 */
.readings { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); }
.reading {
  display: flex;
  flex-direction: column;
  justify-content: space-between;
  gap: 5px;
  padding: 11px var(--sp-4) 10px;
  border-bottom: 1px solid var(--line);
  border-right: 1px solid var(--line);
  min-width: 0;
}
.reading:nth-child(2n) { border-right: none; }
.reading:nth-last-child(-n + 2) { border-bottom: none; }
.reading-top {
  display: flex;
  justify-content: space-between;
  align-items: baseline;
  gap: 8px;
}
.r-label {
  font-size: var(--fs-xs);
  color: var(--muted);
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.reading-rule { font-size: var(--fs-2xs); line-height: 1.4; color: var(--muted); }
/* 文本链接的有效命中高度统一到 WCAG 2.5.8 的 24px 下限；保持轻量链接外观，
   不把每行读数改成按钮组。行内“处置/复核”同样获得明确热区与 hover 反馈。 */
.reading-rule a,
.pending-panel .panel-head > a,
.event .text small a {
  display: inline-flex;
  align-items: center;
  min-height: 24px;
  vertical-align: middle;
}
.reading-rule a:hover,
.pending-panel .panel-head > a:hover,
.event .text small a:hover { color: var(--accent-ink); text-decoration: underline; }
/* 读数本体：24px mono 加粗，全页最大的字。正常 = 墨色（彩色只留给异常），
   逼近上限 warn 橙、越限 danger 红——颜色本身就是判据的一部分。 */
.r-value {
  font-size: 24px;
  font-weight: 650;
  line-height: 1.05;
  letter-spacing: -0.02em;
  color: var(--text);
}
.r-value em { font-style: normal; font-size: var(--fs-xs); font-weight: 450; color: var(--muted); margin-left: 3px; letter-spacing: 0; }
.reading.is-warn .r-value { color: var(--warn-ink); }
.reading.is-danger .r-value { color: var(--danger-ink); }
.reading.is-stale .r-value { color: var(--muted); }
.r-time { font-size: var(--fs-2xs); font-variant-numeric: tabular-nums; }
/* 刷新闪现：这一格的读数做一次 600ms 呼吸（keyframes 全站共用） */
.reading.flash .r-value { animation: value-flash 600ms var(--ease-out); }
.chan {
  border: 1px solid var(--line);
  border-left: 3px solid var(--line-strong);
  border-radius: var(--radius-sm);
  padding: 11px 13px;
  background: var(--surface-2);
  display: flex;
  flex-direction: column;
  justify-content: flex-start;
  gap: 7px;
  transition: border-color var(--dur-1) var(--ease-out), background var(--dur-1) var(--ease-out);
}
/* 状态只靠左色条 + 右上标签表达，不整块染色：三张卡片并排时，
   整块淡橙/淡红在深色主题下会糊成一片土褐，反而看不出哪张是坏的。 */
.chan.releasing { border-left-color: var(--warn); }
.chan.latched, .chan.manual_reset_required { border-left-color: var(--danger); }
.chan-top { display: flex; align-items: center; justify-content: space-between; gap: 6px; }
.chan-name { font-size: var(--fs-xs); color: var(--muted); font-weight: 600; letter-spacing: 0.02em; }
.chan-label { font-size: var(--fs-sm); font-weight: 600; line-height: 1.4; }
.channel-reason { margin: 0; color: var(--text-2); font-size: var(--fs-xs); line-height: 1.45; }
.channel-meta { display: flex; align-items: center; justify-content: space-between; gap: 6px; flex-wrap: wrap; font-size: var(--fs-2xs); color: var(--muted); }
.source-state.danger { color: var(--danger-ink); font-weight: 600; }
.related-ticket { color: var(--accent-ink); }
.channel-actions { margin-top: auto; padding-top: 4px; }
.channel-action, .channel-audit { display: inline-block; font-size: var(--fs-xs); font-weight: 600; line-height: 1.4; }
.channel-action {
  display: flex;
  align-items: center;
  justify-content: center;
  min-height: 32px;
  padding: 6px 8px;
  border-radius: var(--radius-sm);
  background: var(--accent-soft);
  color: var(--accent-ink);
  text-align: center;
}
.channel-action:hover { color: var(--accent-ink); text-decoration: underline; }
.channel-audit { display: inline-flex; align-items: center; min-height: 32px; color: var(--muted); font-weight: 400; }
.channel-detail { margin-top: 2px; color: var(--muted); font-size: var(--fs-2xs); }
.channel-detail > summary { cursor: pointer; width: fit-content; }
.channel-detail[open] > summary { margin-bottom: 4px; }
.sources { display: flex; flex-wrap: wrap; gap: 4px; color: var(--danger-ink); }
.src {
  font-size: var(--fs-2xs);
  padding: 1px 5px;
  border-radius: 4px;
  background: var(--danger-soft);
  font-weight: 500;
}

.events { list-style: none; margin: 0; padding: 4px 0; max-height: 320px; overflow: auto; }.event {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 8px var(--sp-4);
  font-size: var(--fs-sm);
  border-bottom: 1px solid var(--line);
  transition: background var(--dur-1) var(--ease-out);
}
.event:hover { background: var(--panel-2); }
.event:last-child { border-bottom: none; }
.event .time { width: 66px; flex: none; font-variant-numeric: tabular-nums; }
.event .text { color: var(--text-2); }

@media (max-width: 1100px) {
  .safety-summary { align-items: flex-start; flex-wrap: wrap; }
  .summary-counts { margin-left: 52px; }
}
@media (max-width: 780px) {
  .chans { grid-template-columns: minmax(0, 1fr); }
  .readings { grid-template-columns: minmax(0, 1fr); }
  .reading { border-right: none; }
}
@media (max-width: 720px) {
  .safety-summary { gap: 10px; padding: 13px; }
  .safety-icon { width: 32px; height: 32px; }
  .safety-main { flex-basis: calc(100% - 42px); }
  .safety-heading { gap: 4px; }
  .summary-counts { width: 100%; margin: 4px 0 0; }
  .summary-counts > div { flex: 1; min-width: 0; padding: 6px 4px 0; }
  .summary-counts > div:first-child { border-left: none; }
  .todo-list li { grid-template-columns: minmax(0, 1fr) auto; gap: 6px 10px; }
  .todo-list .tag { grid-column: 1; }
  .ticket-message { grid-column: 1 / -1; grid-row: 2; }
  .ticket-time { grid-column: 1; grid-row: 3; text-align: left; }
  .todo-list a { grid-column: 2; grid-row: 1 / 4; align-self: center; }
  .event { flex-wrap: wrap; }
  .event .text { flex-basis: calc(100% - 90px); }
}
</style>
