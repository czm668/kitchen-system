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
import CredibilityDot from '../components/CredibilityDot.vue'
import Icon from '../components/Icon.vue'
import SafetyBand from '../components/SafetyBand.vue'
import ThresholdBar from '../components/ThresholdBar.vue'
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

/**
 * 契约 §4.2 有事态 4 节点因果链的①异常读数：取当前异常读数里最靠前的一个
 * （按 guard 优先级），带量程比例。无事态返回 null。
 */
const causeReading = computed(() => {
  if (safety.value.tone !== 'warn' && safety.value.tone !== 'danger') return null
  const map = Object.fromEntries(telemetry.value.map((item) => [item.id, item]))
  const order = ['gas_level', 'hood_temp', 'sterilize_temp', 't']
  for (const id of order) {
    const item = map[id]
    if (!item || item.stale || item.v == null) continue
    const scale = readingScale(item)
    if (!scale.tick) continue
    const ratio = scale.fill / scale.tick
    if (ratio >= 0.8) {
      return {
        label: item.label || id,
        value: Number(item.v).toFixed(id === 'gas_level' ? 3 : 1),
        unit: item.unit || '',
        fill: scale.fill,
        tick: scale.tick,
        overText: ratio >= 1 ? '超阈值' : '逼近阈值',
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
/** ④ 处置主按钮文案：有工单→去处置；无→空（无事态不渲染按钮） */
const chainActionLabel = computed(() => {
  if (pendingTickets.value.length) return '去处置工单'
  if (pendingChannels.value.length) return '去复位通道'
  return ''
})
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
function readingTone(item) {
  if (item.stale) return 'stale'
  if (item.id === 'gas_level') return item.v >= 0.55 ? 'danger' : item.v >= 0.44 ? 'warn' : 'ok'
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
  <div class="stack overview">
    <!-- 契约 §4.2：SafetyBand 首屏结论带。无事态无主按钮；有事态 4 节点因果链。 -->
    <SafetyBand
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
      @act="go('#/tickets')"
    />

    <!-- 状态概览行：三通道当前态一屏横排；给「处理 / 查看」按钮，直接跳环境与设备页看完整信息 -->
    <div v-if="relayChannels && relayChannels.length" class="status-strip">
      <div v-for="ch in relayChannels" :key="ch.name" class="strip-chip" :class="ch.state">
        <span class="chip-dot" aria-hidden="true"></span>
        <span class="chip-name mono">{{ ch.name }}</span>
        <span class="chip-label">{{ ch.label }}</span>
        <span class="tag" :class="describe(CHANNEL_STATE, ch.state).tone">{{ describe(CHANNEL_STATE, ch.state).label }}</span>
        <a class="chip-action" href="#/environment">{{ ch.state === 'normal' ? '查看 →' : '处理 →' }}</a>
      </div>
    </div>

    <!-- 关键读数：左栏「联锁与设备状态」的详情已并入顶部概览行的二级，这里独占整宽；
         4 列读数摊开，一屏扫到全部数值，不用再点「展开判据」也能看全。 -->
    <section class="panel">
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
          <!-- 读数网格：4 行 × 2 列。默认每层只到「标签 / 时间 / 可信度 / 数值」，
               量程条与判据收进同一格的可展开层——8 个数值一个不少，异常靠颜色+角标
               留在首屏；展开一次后状态保持，不随刷新玩渐隐消失。 -->
          <div class="readings">
            <div v-for="item in keyTelemetry" :key="item.id" class="reading"
                 :class="[TONE_CLASS[readingTone(item)], { flash: flashing.has(item.id) }]">
              <div class="reading-top">
                <span class="r-label">{{ item.label }}</span>
                <span class="r-time tiny" :class="item.stale ? 'stale-text' : 'muted'">
                  {{ item.ts ? fmtTime(item.ts) : '未采样' }}{{ item.stale ? ' · 已过期' : '' }}
                </span>
                <!-- T16：每个读数带可信度标记（实时/延迟/离线/模拟 + 文字） -->
                <CredibilityDot :stale="item.stale" />
              </div>
              <div class="r-value num">
                {{ fmt(item.v, { digits: item.id === 'gas_level' ? 3 : 1, fallback: '—' }) }}<em v-if="item.unit">{{ item.unit }}</em>
                <span v-if="readingAlert(item)" class="reading-alert">{{ readingAlert(item) }}</span>
              </div>
              <Transition name="disclose">
                <div v-if="showRules" class="reading-extra">
                  <!-- D2 量程条：契约 §5 规范化为 ThresholdBar（4px/surface-2/scaleX/2px刻线/无动效） -->
                  <ThresholdBar v-if="readingScale(item).tick"
                                :fill="readingScale(item).fill" :tick="readingScale(item).tick"
                                :tone="readingTone(item) === 'danger' ? 'danger' : readingTone(item) === 'warn' ? 'warn' : 'ok'"
                                :over-text="readingTone(item) === 'danger' ? '超阈值' : readingTone(item) === 'warn' ? '逼近阈值' : ''" />
                  <!-- 契约 §4.2：读数区 375px 首屏不可点；趋势链接在窄屏隐藏，读数判据作纯文本 -->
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


    <div class="grid grid-2 lower-pair">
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

    <details class="secondary" @toggle="showChart = $event.target.open">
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
          <div class="panel-head"><span class="panel-title">出餐时长<span class="panel-sub"> · 派单到出餐，单位秒</span></span><a class="panel-sub" href="#/orders">去造单 →</a></div>
          <div class="panel-body"><ChartPanel v-if="showChart" :option="cookOption" :height="180" :is-empty="kpi?.cook_duration?.samples === 0" empty="暂无完成出餐样本；完成业务流程后自动统计" label="出餐时长：派单到出餐的耗时" /></div>
        </section>
        <section class="panel">
          <div class="panel-head"><span class="panel-title">历史消毒达标率<span class="panel-sub"> · 不含进行中会话</span></span><a class="panel-sub" href="#/environment">查看 →</a></div>
          <div class="panel-body"><ChartPanel v-if="showChart" :option="disinfectOption" :height="180" :is-empty="kpi?.disinfection?.samples === 0" empty="暂无已结束会话，不能计算历史达标率" label="已结束消毒会话达标率" /></div>
        </section>
      </div>
    </details>

    <!-- 事件流 -->
    <section class="panel events-panel">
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
  </div>
</template>

<style scoped>
.overview { gap: var(--sp-3); }
/* 状态概览行：三通道当前态一屏横排；dot 复用通道语义色（normal 灰 / releasing 橙 / 锁定 红） */
.status-strip { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 12px; }
.strip-chip {
  display: flex; align-items: center; gap: 10px;
  padding: 12px 16px;
  border: 1px solid color-mix(in srgb, var(--line) 85%, transparent);
  background: color-mix(in srgb, var(--surface-1) 88%, transparent);
  box-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.6);
  min-width: 0;
}
:global([data-theme="dark"]) .strip-chip {
  box-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.06);
}
.chip-action {
  flex: none;
  display: inline-flex; align-items: center;
  min-height: 24px;
  font-size: var(--fs-1);
  font-weight: 600;
  color: var(--accent-ink);
}
@media (hover: hover) { .chip-action:hover { text-decoration: underline; } }
.chip-dot { width: 8px; height: 8px; border-radius: 50%; flex: none; background: var(--muted); }
.strip-chip.releasing .chip-dot { background: var(--warn); }
.strip-chip.latched .chip-dot,
.strip-chip.manual_reset_required .chip-dot { background: var(--danger); }
.chip-name { font-size: var(--fs-1); font-weight: 600; letter-spacing: 0.02em; color: var(--muted); }
.chip-label { flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; font-size: var(--fs-2); font-weight: 600; color: var(--text); }
@media (max-width: 780px) { .status-strip { grid-template-columns: minmax(0, 1fr); } }
/* 下部并排：待复核工单（左）与事件留痕（右）同一排；运营折叠区横跨整行落到其下。
   DOM 顺序不动，用显式 grid 行列排位，避免大块搬移出错。 */
.lower-pair { align-items: stretch; }
.lower-pair > .pending-panel { grid-column: 1; grid-row: 1; }
.lower-pair > .events-panel { grid-column: 2; grid-row: 1; }
.lower-pair > .secondary { grid-column: 1 / -1; grid-row: 2; }
/* 两栏底边对齐（不固定 500 拉伸）：高度取两栏较高者，短栏自然补齐、长栏超限内滚；
   面板头改成「标题一行 / 操作一行」，窄栏下标题不再被压成竖排。 */
/* B：两栏由 grid stretch 自然等高（取内容较高者），底边齐；短栏留白但不固定 500 硬拉 */
.lower-pair > .panel { display: flex; flex-direction: column; }
.lower-pair > .panel > .panel-head { flex-direction: column; align-items: stretch; gap: 8px; flex: none; }
.lower-pair > .panel > .panel-body { flex: 1; min-height: 0; }
.lower-pair > .events-panel > .panel-head .row { flex-wrap: wrap; }
.lower-pair .pending-panel .panel-body,
.lower-pair .events-panel .panel-body.tight { display: flex; flex-direction: column; }
.lower-pair .todo-list { flex: 1; min-height: 0; overflow: auto; }
.lower-pair .events { flex: 1; max-height: none; min-height: 0; overflow: auto; }
@media (max-width: 1024px) {
  .lower-pair { grid-template-columns: minmax(0, 1fr); }
  .lower-pair > .pending-panel,
  .lower-pair > .events-panel,
  .lower-pair > .secondary { grid-column: 1; grid-row: auto; }
  /* 堆成单列后高度回到自适应，避免两块各占一屏高的空框 */
  .lower-pair > .panel { height: auto; }
}
/* SafetyBand 已抽取为独立组件（T8），此处旧 .safety-summary 样式全部移除（含 4px 左侧色条）。 */
.todo-list { list-style: none; padding: 0; margin: 0; display: grid; }
.todo-list li { display: grid; grid-template-columns: 150px minmax(0, 1fr) 96px 64px; align-items: center; gap: 12px; padding: 10px 0; line-height: 1.45; border-bottom: 1px solid var(--line); }
.todo-list li:first-child { padding-top: 0; }
.todo-list li:last-child { padding-bottom: 0; border-bottom: none; }
.todo-list .tag { justify-self: start; }
.ticket-message { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; color: var(--muted); }
.ticket-time { color: var(--muted); font-size: var(--fs-1); text-align: right; white-space: nowrap; }
.todo-list a { display: inline-flex; align-items: center; min-height: 32px; white-space: nowrap; text-align: right; }
.todo-more { margin: 10px 0 0; color: var(--muted); font-size: var(--fs-1); }
.pending-panel .panel-body { padding-top: 12px; padding-bottom: 12px; }
.secondary { border: 1px solid var(--line); border-radius: var(--radius); background: var(--surface-1); padding: 12px; }
.secondary > summary { cursor: pointer; font-size: var(--fs-2); color: var(--muted); font-weight: 600; }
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
.channel-facts { margin: 4px 0; display: grid; gap: 7px; font-size: var(--fs-1); }
.channel-facts > div { display: grid; gap: 3px; }
.channel-facts dt { color: var(--muted); font-size: var(--fs-1); }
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
}@media (hover: hover) {
  .reading-rule a:hover,
.pending-panel .panel-head > a:hover,
.event .text small a:hover { color: var(--accent-ink); text-decoration: underline; }
}
@media (pointer: coarse) {
  .reading-rule a:active,
.pending-panel .panel-head > a:active,
.event .text small a:active { color: var(--accent-ink); text-decoration: underline; }
}

/* 量程刻度条（检定仪表台的结构签名）：填充 scaleX（合成层，刷新不触发布局），
   刻线立在保护上限位置。条高 8px——3px 的细线在整页里根本看不见，
   8px 才配得上 24px 的读数本体。首次挂载从 0 播到当前值（600ms），
   之后数据刷新交给 transition。刻线读数越限时转红——「限位针」。
   overflow 可见是为了让刻线上下各探出 3px——像量具上的限位针。 */
@keyframes track-in {
  from { transform: scaleX(0); }
}
/* 量程条已改用 ThresholdBar 组件（D2 规格：4px/scaleX/无动效），旧自绘样式移除。 */
.stale-text { color: var(--danger-ink); font-weight: 600; }
.event .text { min-width: 0; flex: 1; }
.event .text small { display: block; color: var(--muted); margin-top: 3px; font-size: var(--fs-1); }
.row select { min-height: 30px; background: var(--surface-1); color: var(--text); border: 1px solid var(--line); border-radius: var(--radius); }
.chans { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 10px; }
/* 这一行两栏强行等高：左侧只有三张短卡片，右侧是 4 行读数表。
   等高的收益是「面板底边对齐」，代价是左栏卡片内部要拉开分布——
   卡片内用 space-between 把状态、名称、触发源分到上中下，看起来是排版，
   而不是「一块面板下面空了一截」。 */
.mid { align-items: stretch; }
.mid > .panel { display: flex; flex-direction: column; }
.mid > .panel > .chan-body { flex: 1; display: flex; }
.mid .chans { flex: 1; align-items: stretch; }
/* 读数网格：整宽后 4 列，摊开更好扫；边线由每格右下细线组成完整网格 */
.readings { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); }
/* 读数项数为 4n+3（移除电流后为 7 项）时，末项跨两列填满，末行不再空一格 */
.readings > :last-child:nth-child(4n + 3) { grid-column: span 2; }
.rule-toggle { margin-left: auto; flex: none; }
.reading {
  display: flex;
  flex-direction: column;
  justify-content: flex-start;
  gap: 6px;
  padding: 14px var(--sp-4) 13px;
  border-bottom: 1px solid var(--line);
  border-right: 1px solid var(--line);
  min-width: 0;
  transition: background var(--dur-1) var(--ease-out);
}
/* 读数格 hover 极轻高亮：确认「哪一格是活的」，不改成按钮、不加边框 */
@media (hover: hover) {
  .reading:hover { background: var(--surface-2); }
}
.reading-extra { margin-top: auto; display: grid; gap: 5px; }
/* 折叠时不丢异常：数值仍着色，旁边保留文字角标（不能只靠颜色）。 */
.reading-alert {
  display: inline-block;
  margin-left: 7px;
  font-size: var(--fs-1);
  font-weight: 600;
  letter-spacing: 0;
  vertical-align: middle;
}
.reading.is-warn .reading-alert { color: var(--warn-ink); }
.reading.is-danger .reading-alert { color: var(--danger-ink); }
.disclose-enter-active,
.disclose-leave-active { transition: opacity 180ms var(--ease-out), transform 180ms var(--ease-out); }
.disclose-enter-from,
.disclose-leave-to { opacity: 0; transform: translateY(-4px); }
@media (prefers-reduced-motion: reduce) {
  .disclose-enter-active,
  .disclose-leave-active { transition: none; }
}
/* 整宽 4 列后保留每格的右下细线，组成一块完整网格；不再用 nth-child 去边（列数变了会错位） */
.reading-top {
  display: flex;
  justify-content: space-between;
  align-items: baseline;
  gap: 8px;
}
.r-label {
  font-size: var(--fs-1);
  color: var(--muted);
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.reading-rule { font-size: var(--fs-1); line-height: 1.4; color: var(--muted); }
/* 文本链接的有效命中高度统一到 WCAG 2.5.8 的 24px 下限；保持轻量链接外观，
   不把每行读数改成按钮组。行内“处置/复核”同样获得明确热区与 hover 反馈。 */
.reading-rule a,
.pending-panel .panel-head > a,
.event .text small a {
  display: inline-flex;
  align-items: center;
  min-height: 24px;
  vertical-align: middle;
}@media (hover: hover) {
  .reading-rule a:hover,
.pending-panel .panel-head > a:hover,
.event .text small a:hover { color: var(--accent-ink); text-decoration: underline; }
}
@media (pointer: coarse) {
  .reading-rule a:active,
.pending-panel .panel-head > a:active,
.event .text small a:active { color: var(--accent-ink); text-decoration: underline; }
}

/* 读数本体：24px mono 加粗，全页最大的字。正常 = 墨色（彩色只留给异常），
   逼近上限 warn 橙、越限 danger 红——颜色本身就是判据的一部分。 */
.r-value {
  font-size: clamp(28px, 2.4vw, 34px);
  font-weight: 650;
  line-height: 1.02;
  letter-spacing: -0.03em;
  color: var(--text);
  font-variant-numeric: tabular-nums;
}
.r-value em { font-style: normal; font-size: var(--fs-1); font-weight: 450; color: var(--muted); margin-left: 3px; letter-spacing: 0; }
.reading.is-warn .r-value { color: var(--warn-ink); }
.reading.is-danger .r-value { color: var(--danger-ink); }
.reading.is-stale .r-value { color: var(--muted); }
.r-time { font-size: var(--fs-1); font-variant-numeric: tabular-nums; }
/* 刷新闪现：这一格的读数做一次 600ms 呼吸（keyframes 全站共用） */
.reading.flash .r-value { animation: value-flash 600ms var(--ease-out); }
/* 契约 §3/§4.5：去卡片化 + 删左侧色条。
   组与组之间**不画线**（§4.5「组间：不画线，用 --sp-5 留白 + 组标题」），
   原来这里给每个通道画了一条 border-top，三列并排就成了三条横线，
   是典型的"用线代替分组"。改为留白分组：通道之间靠 .chans 的 gap 分开，
   每条通道内部靠自身留白分层。 */
.chan {
  border-radius: 0;
  padding: var(--sp-3) 0;
  background: none;
  display: flex;
  flex-direction: column;
  justify-content: flex-start;
  gap: var(--sp-2);
}
/* 8px 语义圆点（色）+ 右上 tag 文字（文），二者缺一不可 */
.chan-top .chan-name::before {
  content: ''; display: inline-block;
  width: 8px; height: 8px; border-radius: 50%;
  background: var(--muted); margin-right: var(--sp-2); vertical-align: middle;
}
.chan.releasing .chan-name::before { background: var(--warn); }
.chan.latched .chan-name::before,
.chan.manual_reset_required .chan-name::before { background: var(--danger); }
.chan-top { display: flex; align-items: center; justify-content: space-between; gap: 6px; }
.chan-name { font-size: var(--fs-1); color: var(--muted); font-weight: 600; letter-spacing: 0.02em; }
.chan-label { font-size: var(--fs-2); font-weight: 600; line-height: 1.4; }
.channel-reason { margin: 0; color: var(--muted); font-size: var(--fs-1); line-height: 1.45; }
.channel-meta { display: flex; align-items: center; justify-content: space-between; gap: 6px; flex-wrap: wrap; font-size: var(--fs-1); color: var(--muted); }
.source-state.danger { color: var(--danger-ink); font-weight: 600; }
.related-ticket { color: var(--accent-ink); }
.channel-actions { margin-top: auto; padding-top: 4px; }
.channel-action, .channel-audit { display: inline-block; font-size: var(--fs-1); font-weight: 600; line-height: 1.4; }
.channel-action {
  display: flex;
  align-items: center;
  justify-content: center;
  min-height: 32px;
  padding: 6px 8px;
  border-radius: var(--radius);
  background: var(--accent-soft);
  color: var(--accent-ink);
  text-align: center;
}@media (hover: hover) {
  .channel-action:hover { color: var(--accent-ink); text-decoration: underline; }
}
@media (pointer: coarse) {
  .channel-action:active { color: var(--accent-ink); text-decoration: underline; }
}

.channel-audit { display: inline-flex; align-items: center; min-height: 32px; color: var(--muted); font-weight: 400; }
.channel-detail { margin-top: 2px; color: var(--muted); font-size: var(--fs-1); }
.channel-detail > summary { cursor: pointer; width: fit-content; }
.channel-detail[open] > summary { margin-bottom: 4px; }
.sources { display: flex; flex-wrap: wrap; gap: 4px; color: var(--danger-ink); }
.src {
  font-size: var(--fs-1);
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
  font-size: var(--fs-2);
  border-bottom: 1px solid var(--line);
  transition: background var(--dur-1) var(--ease-out);
}@media (hover: hover) {
  .event:hover { background: var(--surface-2); }
}
@media (pointer: coarse) {
  .event:active { background: var(--surface-2); }
}

.event:last-child { border-bottom: none; }
.event .time { width: 66px; flex: none; font-variant-numeric: tabular-nums; }
.event .text { color: var(--muted); }

@media (max-width: 780px) {
  .chans { grid-template-columns: minmax(0, 1fr); }
  /* 契约 §4.1：<768 ReadingGrid 保持 3 列（每列 >=100px），仅去列分隔线 */
  .readings { grid-template-columns: repeat(3, minmax(100px, 1fr)); }
  .reading { border-right: none; }
  /* 契约 §4.2：读数区 375px 首屏不可点，趋势链接隐藏 */
  .reading-rule .rule-link { display: none; }
}
@media (max-width: 720px) {
  .todo-list li { grid-template-columns: minmax(0, 1fr) auto; gap: 6px 10px; }
  .todo-list .tag { grid-column: 1; }
  .ticket-message { grid-column: 1 / -1; grid-row: 2; }
  .ticket-time { grid-column: 1; grid-row: 3; text-align: left; }
  .todo-list a { grid-column: 2; grid-row: 1 / 4; align-self: center; }
  .event { flex-wrap: wrap; }
  .event .text { flex-basis: calc(100% - 90px); }
}
</style>
