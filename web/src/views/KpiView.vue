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
import InfoHint from '../components/InfoHint.vue'
import StatCard from '../components/StatCard.vue'
import CredibilityDot from '../components/CredibilityDot.vue'
import Icon from '../components/Icon.vue'
import SafetyBand from '../components/SafetyBand.vue'
import ThresholdBar from '../components/ThresholdBar.vue'
import { api } from '../api/client'
import { live, channels, telemetry, trippedGuards, connectionText, refresh } from '../stores/live'
import { can } from '../stores/auth'
import { chartTheme, hexA } from '../utils/chart'
import { deriveSafetyState } from '../utils/safety'
import { DASH, fmt, fmtDuration, fmtClock, fmtInt, fmtTime, fmtAgo, CHANNEL_STATE, describe } from '../utils/format'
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

/**
 * 契约 §4.2 有事态 4 节点因果链的①异常读数：取当前异常读数里最靠前的一个
 * （按 guard 优先级），带量程比例。无事态返回 null。
 */
const causeReading = computed(() => {
  if (safety.value.tone !== 'warn' && safety.value.tone !== 'danger') return null
  // 纯「锁存待复位」：有通道待复位、但已无活动触发保护——此刻没有「当前读数要复位」。
  // 不要把其它独立超温读数（如消毒柜温度）硬塞进复位因果链，否则会出现「这个读数要复位？但没有对应操作」。
  if (pendingChannels.value.length && !trippedGuards.value.length) return null
  const map = Object.fromEntries(telemetry.value.map((item) => [item.id, item]))
  const order = ['gas_level', 'hood_temp', 'sterilize_temp', 't']
  for (const id of order) {
    const item = map[id]
    if (!item || item.stale || item.v == null) continue
    const scale = readingScale(item)
    if (!scale.tick) continue
    const tone = readingTone(item)
    if (tone === 'danger' || tone === 'warn') {
      return {
        label: item.label || id,
        value: Number(item.v).toFixed(id === 'gas_level' ? 3 : 1),
        unit: item.unit || '',
        fill: scale.fill,
        tick: scale.tick,
        overText: readingAlert(item) || (tone === 'danger' ? '超阈值' : '逼近阈值'),
      }
    }
  }
  return null
})
/** ③ 工单节点：最早一张待办及其超时时长 */
const chainTicket = computed(() => {
  const t = pendingTickets.value[0]
  if (!t) return null
  const overdue = t.due_at && live.overview?.epoch > t.due_at
  return { id: t.id, overdueText: overdue ? `已超时 ${fmtAgo(t.opened_at)}` : `开单 ${fmtAgo(t.opened_at)}` }
})
/** ② 保护动作：取触发源文案 */
const chainAction = computed(() => {
  if (trippedGuards.value.length) return '已执行联锁保护，保持保护输出，禁止远程复位'
  if (pendingChannels.value.length) return '信号已回落，须现场核验后人工复位'
  return safety.value.text || ''
})
/** ④ 处置主按钮：按「先复位通道、再关单」的闭环顺序——
   有通道待复位时先导去复位（#/control 三通道复位），复位后才引导去工单关单；
   文案与跳转目标同源，避免「说去复位、却跳工单页」导致闭环断链。 */
const chainActionLabel = computed(() => {
  if (pendingChannels.value.length) return '去复位通道'
  if (pendingTickets.value.length) return '去处置工单'
  return ''
})
const chainActionTarget = computed(() => (pendingChannels.value.length ? '#/control' : '#/tickets'))
const shownEvents = computed(() => live.events.filter((ev) => {
  if (ev.kind === 'hello' || ev.kind === 'bye') return false
  // sched-* 是后台定时任务（留样/凭证扫描）的内部心跳，只负责驱动各页刷新，
  // 不是「事件处置」——放进留痕列表只会让人看不懂。
  if (String(ev.kind).startsWith('sched-')) return false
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
/* 消毒柜温度是「区间型」工艺判据：100~120℃ 才是消毒达标区间，
   而不是越高越危险。把区间内读数判「逼近阈值」是错的（112℃ 本就该在区间里）。
   >120 超上限、<100 未达标、>130 保护超温。 */
function sterilizeBand() {
  const lim = live.overview?.metric_limits?.sterilize_temp || {}
  return { low: lim.min ?? 100, high: lim.max ?? 120, over: lim.protection_max ?? 130 }
}
function readingTone(item) {
  if (item.stale) return 'stale'
  if (item.id === 'gas_level') return item.v >= 0.55 ? 'danger' : item.v >= 0.44 ? 'warn' : 'ok'
  if (item.id === 'sterilize_temp' && item.v != null) {
    const { low, high, over } = sterilizeBand()
    if (item.v > over) return 'danger'
    if (item.v > high || item.v < low) return 'warn'
    return 'ok'
  }
  const { fill, tick } = readingScale(item)
  if (!tick) return 'plain'
  const ratio = fill / tick
  return ratio >= 1 ? 'danger' : ratio >= 0.8 ? 'warn' : 'plain'
}
const TONE_CLASS = { danger: 'is-danger', warn: 'is-warn', stale: 'is-stale' }

/**
 * 判据折叠：8 个读数（含数值、时间戳、可信度、异常色）常显，
 * 量程条与判据文字默认收起。异常不会因折叠而消失——数值仍着色并带角标。
 * 展开状态持久保留（不是滚动渐隐），符合「一次展开后别再玩消失」的可用性要求。
 */
const showRules = ref(false)
/* 总览页图表库（ECharts ~206KB gzip）默认不下载：`<details>` 运营指标展开后
   才挂载 ChartPanel。首屏只给读数，不给图表库付字节成本；收起即卸载并 dispose。 */
const showChart = ref(false)
function readingAlert(item) {
  if (item.id === 'sterilize_temp' && item.v != null) {
    const { low, high, over } = sterilizeBand()
    if (item.v > over) return '保护超温'
    if (item.v > high) return '超上限'
    if (item.v < low) return '未达标'
    return ''
  }
  const tone = readingTone(item)
  if (tone === 'danger') return '超阈值'
  if (tone === 'warn') return '逼近阈值'
  return ''
}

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

/* 处置按钮等页面内跳转：走自制 hash 路由（与 App.go 同口径） */
function go(path) {
  if (window.location.hash === path) return
  window.location.hash = path
}
const seeding = ref(false)
const scope = createRequestScope()
let inFlight = null


/**
 * 8 个读数全部进首屏（4×2 网格），guard 相关读数排最前（燃气突变 > 超温 > 长时无人）。
 * 信息不全的「关键读数」不如改叫读数——值班第一屏要一眼看到所有探头。
 */
const KEY_METRICS = ['gas_level', 'hood_temp', 'fridge_temp', 'freezer_temp',
  'sterilize_temp', 'sample_temp', 't']
const GUARD_PRIORITY = ['gas_level', 'hood_temp', 't']  // 燃气 > 超温 > 长时无人(环境温度)

const keyTelemetry = computed(() => {
  const map = Object.fromEntries(telemetry.value.map((item) => [item.id, item]))
  const all = KEY_METRICS.map((id) => map[id]).filter(Boolean)
  // 受保护读数排前，其余按固定顺序补齐——有数据的全展示，不截断
  const prioritized = GUARD_PRIORITY.map((id) => map[id]).filter(Boolean)
  const rest = all.filter((item) => !GUARD_PRIORITY.includes(item.id))
  return [...prioritized, ...rest]
})

/* B 范式：只有「异常/逼近阈值」的探头升为主卡（Hero），其余保持等大小卡；
   无异常时 heroId 为 null，7 个探头全部等大——主次是异常触发的，不是固定的。 */
const heroId = computed(() => {
  const list = keyTelemetry.value
  const danger = list.find((item) => readingTone(item) === 'danger')
  if (danger) return danger.id
  const warn = list.find((item) => readingTone(item) === 'warn')
  return warn ? warn.id : null
})

/** 全部读数（非首屏，供下方折叠区/环境页用） */
const allTelemetry = computed(() => {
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
        fontFamily: theme.bodyFont,
        color: theme.text,
        formatter: has ? `{v|${fmt(rate, { digits: 1 })}%}` : '{v|—}',
        rich: { v: { fontSize: 24, fontFamily: theme.bodyFont } },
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
  <div class="bento overview">
    <!-- 契约 §4.2：SafetyBand 首屏结论带。无事态无主按钮；有事态 4 节点因果链。 -->
    <SafetyBand
      class="span-12"
      :tone="safety.tone"
      :title="safety.title"
      :text="safety.text"
      :count="safety.counts.pendingTickets || null"
      count-label="单待闭环"
      :loading="loading"
      :partial="safety.tone === 'warn' && !live.overview"
      :cause="causeReading"
      :action="chainAction"
      :ticket="chainTicket"
      :action-label="chainActionLabel"
      @act="go(chainActionTarget)"
    />

    <!-- 状态概览行：三通道当前态一屏横排；给「处理 / 查看」按钮，直接跳环境与设备页看完整信息 -->
    <div v-if="relayChannels && relayChannels.length" class="status-strip span-12">
      <!-- 整张卡都是链接：点卡片任意位置都能进「环境与设备」看详情/处理，
           不再只有末尾一个小链接可点。 -->
      <a v-for="ch in relayChannels" :key="ch.name" class="strip-chip" :class="ch.state"
         :href="ch.state === 'normal' ? '#/environment' : '#/control'">
        <span class="chip-dot" aria-hidden="true"></span>
        <span class="chip-name mono">{{ ch.name }}</span>
        <span class="chip-label">{{ ch.label }}</span>
        <span class="tag" :class="describe(CHANNEL_STATE, ch.state).tone">{{ describe(CHANNEL_STATE, ch.state).label }}</span>
        <span class="chip-action">{{ ch.state === 'normal' ? '查看 →' : '处理 →' }}</span>
      </a>
    </div>

    <!-- 关键读数：左栏「联锁与设备状态」的详情已并入顶部概览行的二级，这里独占整宽；
         4 列读数摊开，一屏扫到全部数值，不用再点「展开判据」也能看全。 -->
            <section class="panel readings-panel span-8">
      <div class="panel-head">
        <span class="panel-title">关键读数</span>
        <span class="panel-sub mono">
          {{ live.overview?.profile ? `档位 ${live.overview.profile}` : '' }}
        </span>
        <button class="btn ghost sm rule-toggle" type="button"
                :aria-expanded="showRules" @click="showRules = !showRules">
          {{ showRules ? '收起判据' : '展开判据' }}
        </button>
      </div>
      <div class="panel-body tight">
        <div class="readings" :class="{ 'has-hero': !!heroId }">
          <div v-for="item in keyTelemetry" :key="item.id" class="reading"
               :class="[TONE_CLASS[readingTone(item)], { flash: flashing.has(item.id), hero: item.id === heroId }]">
            <div class="reading-top">
              <span class="r-label">{{ item.label }}</span>
              <CredibilityDot :stale="item.stale" />
            </div>
            <div class="r-value num">
              {{ fmt(item.v, { digits: item.id === 'gas_level' ? 3 : 1, fallback: '—' }) }}<em v-if="item.unit">{{ item.unit }}</em>
              <span v-if="readingAlert(item)" class="reading-alert">{{ readingAlert(item) }}</span>
            </div>
            <div class="r-time tiny" :class="item.stale ? 'stale-text' : 'muted'">
              {{ item.ts ? fmtTime(item.ts) : '未采样' }}{{ item.stale ? ' · 已过期' : '' }}
            </div>
            <Transition name="disclose">
              <div v-if="showRules" class="reading-extra">
                <ThresholdBar v-if="readingScale(item).tick"
                              :fill="readingScale(item).fill" :tick="readingScale(item).tick"
                              :tone="readingTone(item) === 'danger' ? 'danger' : readingTone(item) === 'warn' ? 'warn' : 'ok'"
                              :over-text="readingTone(item) === 'danger' ? '超阈值' : readingTone(item) === 'warn' ? '逼近阈值' : ''" />
                <div class="reading-rule">
                  <span class="rule-text">{{ limitText(item) }}</span>
                  <a href="#/environment" class="rule-link" title="查看趋势与采样明细">趋势 →</a>
                </div>
              </div>
            </Transition>
          </div>
        </div>
      </div>
    </section>

    <section class="panel pending-panel span-4">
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
        <p v-if="pendingTickets.length > visibleTickets.length" class="todo-more">仅显示优先 {{ visibleTickets.length }} 单，其余 {{ pendingTickets.length - visibleTickets.length }} 单去工单中心处理。</p>
      </div>
    </section>

    <details class="secondary span-4" @toggle="showChart = $event.target.open">
      <summary>运营指标（无样本显示 —，不报 0）</summary>
      <!-- 台账行：经营指标刻意低安全一等——无卡片外衣，数字坐在画布上，
           指标之间用发丝线分隔（票据的排法）。层级靠材质差异表达。 -->
      <div class="ledger">
        <StatCard
          ledger
          label="出餐时长"
          :value="kpi?.cook_duration?.value == null ? null : fmtClock(kpi.cook_duration.value)"
          :hint="kpi?.cook_duration?.p90 != null ? `P90 ${fmtClock(kpi.cook_duration.p90)}` : ''"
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
          label="处置时长"
          :value="kpi?.alarm_handle?.value == null ? null : fmtClock(kpi.alarm_handle.value)"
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
          <div class="panel-head"><span class="panel-title">出餐时长<span class="panel-sub"> · 派单→出餐 · 秒</span></span><a class="panel-sub" href="#/orders">去造单 →</a></div>
          <div class="panel-body"><ChartPanel v-if="showChart" :option="cookOption" :height="180" :is-empty="kpi?.cook_duration?.samples === 0" empty="暂无出餐样本" label="出餐时长：派单到出餐的耗时" /></div>
        </section>
        <section class="panel">
          <div class="panel-head"><span class="panel-title">历史消毒达标率<span class="panel-sub"> · 仅已结束会话</span></span><a class="panel-sub" href="#/environment">查看 →</a></div>
          <div class="panel-body"><ChartPanel v-if="showChart" :option="disinfectOption" :height="180" :is-empty="kpi?.disinfection?.samples === 0" empty="暂无已结束会话" label="已结束消毒会话达标率" /></div>
        </section>
      </div>
    </details>

    <!-- 事件流 -->
    <section class="panel events-panel span-8">
      <div class="panel-head">
        <span class="panel-title">事件与处置留痕<span class="panel-sub"> · {{ connectionText }} · 最多 200 条</span></span>
        <div class="row">
          <select v-model="eventFilter" aria-label="筛选事件"><option value="pending">安全相关</option><option value="safety">保护动作 / 通道 / 工单</option><option value="all">全部事件</option></select>
          <button v-if="demoEnabled" class="btn sm" type="button" @click="seedDemo" :disabled="seeding"><Icon name="play" :size="12" />{{ seeding ? '生成中…' : '生成演示订单（仅演示）' }}</button>
          <button class="btn ghost sm" type="button" @click="refresh().catch(err => toastError(err, '同步失败'))" title="补拉最新快照与历史；平时由实时通道自动更新"><Icon name="refresh" :size="12" />同步历史</button>
          <a v-if="can('param.write')" class="btn ghost sm" href="#/control">审计入口</a>
        </div>
      </div>
      <div class="panel-body tight">
        <div v-if="!shownEvents.length" class="empty">
          当前筛选下暂无事件 <InfoHint text="不代表历史无事故，请查工单与审计。" label="空态提示" />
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
/* ============================================================================
   总览 · Bento 版面
   6 个单元：结论带(12) / 三通道(12) / 读数(8)+工单(4) / 运营(4)+事件(8)。
   格与格之间只有 1px 网格线，靠跨列与留白建立主次。
   ========================================================================== */
.overview { align-items: stretch; }

/* ------------------------------------------------------------ 三通道条 */
.status-strip {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 1px;
  background: var(--line);
}
.strip-chip {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 14px 18px;
  min-width: 0;
  background: var(--surface-1);
  border: 0;
  box-shadow: none;
  color: inherit;
  text-decoration: none;
  cursor: pointer;
}
a.strip-chip:focus-visible { outline: 2px solid var(--focus-ring-color); outline-offset: -3px; }
.chip-dot { width: 8px; height: 8px; border-radius: 0; flex: none; background: var(--muted); }
.strip-chip.releasing { background: var(--surface-1); box-shadow: inset 0 3px 0 var(--warn); }
.strip-chip.releasing .chip-dot { background: var(--warn); }
.strip-chip.latched, .strip-chip.manual_reset_required { background: var(--surface-1); box-shadow: inset 0 3px 0 var(--danger); }
.strip-chip.latched .chip-dot,
.strip-chip.manual_reset_required .chip-dot { background: var(--danger); }
.chip-name {
  font-size: var(--fs-1);
  font-weight: 700;
  letter-spacing: 0.12em;
  color: var(--muted);
  font-variant-numeric: tabular-nums;
}
.chip-label {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-size: var(--fs-2);
  font-weight: 700;
  color: var(--text);
}
.chip-action {
  flex: none;
  display: inline-flex;
  align-items: center;
  min-height: 24px;
  font-size: var(--fs-1);
  font-weight: 700;
  color: var(--accent-ink);
}
@media (hover: hover) { .chip-action:hover { text-decoration: underline; } }
/* 1024 档三列会挤压：改为两行网格（dot+名称+状态 / 说明+动作） */
@media (max-width: 1180px) {
  .strip-chip {
    display: grid;
    grid-template-columns: auto 1fr auto;
    grid-template-areas: "dot name tag" "label label action";
    gap: 6px 10px;
  }
  .chip-dot { grid-area: dot; }
  .chip-name { grid-area: name; }
  .chip-label { grid-area: label; }
  .strip-chip > .tag { grid-area: tag; justify-self: end; }
  .chip-action { grid-area: action; justify-self: end; }
}
@media (max-width: 780px) { .status-strip { grid-template-columns: minmax(0, 1fr); } }

/* ------------------------------------------------------------ 关键读数 */
.readings-panel { display: flex; flex-direction: column; min-height: 0; }
.readings-panel > .panel-body.tight { flex: 1; display: flex; min-height: 0; }
/* 读数格之间同样露 1px 网格线，与 bento 同一套网格语言 */
.readings {
  flex: 1;
  display: flex;
  flex-wrap: wrap;
  gap: 1px;
  background: var(--line);
  min-height: 0;
}
.rule-toggle { margin-left: auto; flex: none; }

.reading {
  display: flex;
  flex-direction: column;
  justify-content: center;
  gap: 6px;
  padding: 14px 16px;
  border-radius: 0;
  border: 0;
  background: var(--surface-1);
  box-shadow: none;
  min-width: 0;
  flex: 1 1 calc(25% - 1px);
}
/* 异常不是换整块底色，而是在格子顶部压一道语义色条 + 数字变色 */
.reading.is-warn { box-shadow: inset 0 3px 0 var(--warn); }
.reading.is-danger {
  box-shadow: inset 0 3px 0 var(--danger);
  background: color-mix(in srgb, var(--danger-soft) 45%, var(--surface-1));
}
.reading.is-stale { opacity: 0.7; }

.reading-top {
  display: flex;
  justify-content: space-between;
  align-items: baseline;
  gap: 8px;
}
.r-label {
  font-size: 11px;
  font-weight: 700;
  letter-spacing: 0.06em;
  color: var(--muted);
  min-width: 0;
  /* 指标名允许折两行（如「燃气浓度（MQ-2 归一化）」），不截成「…MQ-2 归…」 */
  display: -webkit-box;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
  overflow: hidden;
  white-space: normal;
  line-height: 1.25;
}
/* 读数本体：全页最大的数字，等宽不下坠 */
.r-value {
  font-size: clamp(30px, 2.6vw, 38px);
  font-weight: 800;
  line-height: 1;
  letter-spacing: -0.04em;
  color: var(--text);
  font-variant-numeric: tabular-nums;
}
.r-value em {
  font-style: normal;
  font-size: var(--fs-1);
  font-weight: 500;
  color: var(--muted);
  margin-left: 4px;
  letter-spacing: 0;
}
.reading.is-warn .r-value { color: var(--warn-ink); }
.reading.is-danger .r-value { color: var(--danger-ink); }
.reading.is-stale .r-value { color: var(--muted); }
.r-time { font-size: var(--fs-1); color: var(--muted); font-variant-numeric: tabular-nums; }
.reading-alert {
  display: inline-block;
  margin-left: 7px;
  font-size: var(--fs-1);
  font-weight: 700;
  letter-spacing: 0;
  vertical-align: middle;
}
.reading.is-warn .reading-alert { color: var(--warn-ink); }
.reading.is-danger .reading-alert { color: var(--danger-ink); }
.reading-extra { margin-top: auto; display: grid; gap: 6px; }
.reading-rule { font-size: var(--fs-1); line-height: 1.45; color: var(--muted); }
.reading-rule a { display: inline-flex; align-items: center; min-height: 24px; color: var(--accent-ink); }
.reading.flash .r-value { animation: value-flash 600ms var(--ease-out); }

.disclose-enter-active,
.disclose-leave-active { transition: opacity 180ms var(--ease-out), transform 180ms var(--ease-out); }
.disclose-enter-from,
.disclose-leave-to { opacity: 0; transform: translateY(-4px); }
@media (prefers-reduced-motion: reduce) {
  .disclose-enter-active, .disclose-leave-active { transition: none; }
}

/* 异常读数升主卡：占两份宽、数字放大 */
.reading.hero { flex-grow: 2; }
.reading.hero .r-value { font-size: clamp(44px, 4vw, 60px); }
.reading.hero .r-label { font-size: 12px; color: var(--text); }
.reading.hero.is-danger { box-shadow: inset 0 4px 0 var(--danger); }
.reading.hero.is-warn { box-shadow: inset 0 4px 0 var(--warn); }

@media (max-width: 1180px) {
  .readings-panel { min-height: 0; }
  .reading.hero { flex-grow: 2; }
  /* 中等宽度下读数已整行，待复核必须跟着整行，否则右侧空半行 */
  .overview > .pending-panel { grid-column: span 12; }
}
@media (max-width: 780px) {
  /* <768 回到 3 列栅格，每列 ≥100px（flex 铺满在 3 列会剩单卡） */
  .readings { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .reading { flex: initial; padding: 12px 14px; }
  .reading.hero { grid-column: span 3; }
  .reading-rule .rule-link { display: none; }
}

/* ------------------------------------------------------------ 待复核工单 */
.pending-panel { display: flex; flex-direction: column; min-height: 0; }
.pending-panel .panel-head { flex-wrap: wrap; }
.pending-panel > .panel-body { flex: 1; min-height: 0; display: flex; flex-direction: column; padding: 6px 18px 10px; }
.pending-panel .panel-head > a {
  display: inline-flex; align-items: center; min-height: 24px;
}
@media (hover: hover) { .pending-panel .panel-head > a:hover { color: var(--accent-ink); text-decoration: underline; } }

.todo-list { list-style: none; padding: 0; margin: 0; display: grid; flex: 1; min-height: 0; overflow: auto; }
.todo-list li {
  display: grid;
  grid-template-columns: minmax(0, 1fr) auto;
  align-items: center;
  gap: 4px 10px;
  padding: 14px 0;
  line-height: 1.45;
  border-bottom: 1px solid var(--line);
}
.todo-list li:first-child { padding-top: 6px; }
.todo-list li:last-child { border-bottom: none; }
.todo-list .tag { grid-column: 1; grid-row: 1; justify-self: start; }
.ticket-message {
  grid-column: 1 / 2;
  grid-row: 2;
  min-width: 0;
  /* 告警/工单原文必须读得全：窄栏里单行省略会把「…着装与行为监管暂不可用」截成半句，
     手机又没有 hover 看 title。允许换行，完整展示；只占第 1 列，避免压到右侧「去复核」链接。 */
  white-space: normal;
  overflow-wrap: anywhere;
  line-height: 1.45;
  font-weight: 600;
  color: var(--text);
}
.ticket-time { grid-column: 1; grid-row: 3; color: var(--muted); font-size: var(--fs-1); text-align: left; white-space: nowrap; }
.todo-list a {
  grid-column: 2; grid-row: 1 / 4;
  align-self: center;
  display: inline-flex; align-items: center;
  min-height: 32px;
  white-space: nowrap;
  font-weight: 700;
}
.todo-more { margin: 10px 0 0; color: var(--muted); font-size: var(--fs-1); }

/* ------------------------------------------------------------ 运营折叠区 */
.overview > .secondary {
  display: flex;
  flex-direction: column;
  padding: 0;
  border: 0;
  background: var(--surface-1);
  min-height: 0;
  /* 独占整行：收起只占标题一条，不与右侧列表互相拉高留白 */
  grid-column: span 12;
}
.secondary > summary {
  padding: 14px 18px;
  border-bottom: 1px solid var(--ink-line);
  font-size: var(--fs-2);
  font-weight: 700;
  color: var(--text);
  cursor: pointer;
}
.secondary[open] > summary { border-bottom-color: var(--line); }
.secondary > .ledger {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 1px;
  background: var(--line);
  margin: 0;
}
.secondary > .ledger > * { background: var(--surface-1); padding: 14px 16px; min-width: 0; }
.secondary > .grid { padding: 0 16px 16px; }
@media (max-width: 780px) {
  .secondary > .ledger { grid-template-columns: minmax(0, 1fr); }
}

/* ------------------------------------------------------------ 事件流 */
.events-panel { display: flex; flex-direction: column; min-height: 0; }
/* 事件流独占整行，按自身内容高度，不与折叠条互相拉高 */
.overview > .events-panel { grid-column: span 12; }
.events-panel > .panel-head { flex-wrap: wrap; }
.events-panel > .panel-body.tight { flex: 1; min-height: 0; display: flex; flex-direction: column; }
.events-panel .panel-head .row { flex-wrap: wrap; }
.row select {
  min-height: 30px;
  background: var(--surface-1);
  color: var(--text);
  border: 1px solid var(--ink-line);
  border-radius: 0;
  padding: 0 8px;
}
.events {
  list-style: none;
  margin: 0;
  padding: 0;
  flex: 1;
  min-height: 0;
  overflow: auto;
  /* 3 条事件：实测行高 70px × 3 = 210px，超出内部滚动 */
  max-height: 210px;
  scrollbar-width: thin;
  scrollbar-color: var(--muted) transparent;
}
.events::-webkit-scrollbar { width: 10px; }
.events::-webkit-scrollbar-thumb {
  background: var(--line);
  border: 3px solid transparent;
  background-clip: padding-box;
}
.events::-webkit-scrollbar-thumb:hover { background: var(--muted); background-clip: padding-box; }
.event {
  display: grid;
  grid-template-columns: 66px 104px minmax(0, 1fr);
  align-items: center;
  gap: 12px;
  padding: 10px 18px;
  font-size: var(--fs-2);
  border-bottom: 1px solid var(--line);
}
.event:last-child { border-bottom: none; }
.event .time { font-size: var(--fs-1); color: var(--muted); font-variant-numeric: tabular-nums; }
.event .tag { max-width: 100%; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; justify-self: start; }
.event .text { min-width: 0; color: var(--text); }
.event .text small {
  display: block;
  color: var(--muted);
  margin-top: 3px;
  font-size: var(--fs-1);
}
.event .text small a { display: inline-flex; align-items: center; min-height: 24px; }
@media (hover: hover) { .event .text small a:hover { text-decoration: underline; } }

.stale-text { color: var(--danger-ink); font-weight: 600; }

@media (max-width: 720px) {
  .event { grid-template-columns: 60px 92px minmax(0, 1fr); gap: 8px; padding: 10px 14px; }
}
</style>