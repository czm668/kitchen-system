/**
 * 实时数据 store：一份全局面板快照 + 一路事件流。
 *
 * ## 为什么用「一个 overview 接口 + 事件流」而不是每个页面自己拉
 *
 * 现场 wifi 通常只有 2~5Mbps 且延迟抖动大。九个页面各打三四个请求，
 * 切一次页面就是十几次往返，页面会明显「一顿一顿」。所以：
 *
 * - `GET /api/overview` 一次给出九个页面都要的聚合数据（12 遥测 + 三通道 +
 *   降级 + 计数 + 保护状态），约 5KB；
 * - 页面各自需要的明细（订单列表、配方、人员）再单独拉，且**只在进入页面时拉一次**；
 * - 实时变化靠事件流，事件到达后**合并刷新**（debounce 400ms），而不是一条一拉。
 *
 * ## 事件为什么要有上限
 *
 * 后厨跑一整天，事件能有几万条。无上限的数组会让浏览器内存一路涨到卡死。
 * 保留最近 200 条足够「看一眼刚才发生了什么」，历史查询走工单/审计接口。
 */
import { computed, reactive } from 'vue'
import { api } from '../api/client'
import { createStream } from '../api/stream'

const MAX_EVENTS = 200
const REFRESH_DEBOUNCE_MS = 400

export const live = reactive({
  overview: null,
  events: [],
  connection: 'idle',       // idle | live | reconnecting | polling | offline | closed
  connectionNote: '',
  error: '',
  lastUpdate: 0,
  refreshCount: 0,
})

let stream = null
let refreshTimer = null
let inflight = false
let refreshQueued = false
let refreshGeneration = 0
const eventListeners = new Set()
const stateListeners = new Set()

/** 页面订阅业务事件；返回退订函数。隐藏页面由 hook 决定是否处理。 */
export function subscribeEvents(fn) {
  if (typeof fn !== 'function') return () => {}
  eventListeners.add(fn)
  return () => eventListeners.delete(fn)
}

/** 连接状态变化（live / reconnecting / polling / offline）用于断线补齐。 */
export function subscribeConnection(fn) {
  if (typeof fn !== 'function') return () => {}
  stateListeners.add(fn)
  return () => stateListeners.delete(fn)
}

function eventKey(event) {
  if (event.seq != null) return `seq:${event.seq}`
  return [event.ts, event.kind, event.event, event.rule_id, event.channel,
    event.id, event.order_no, event.message].map((value) => value ?? '').join('|')
}

function mergeEvents(rows) {
  const merged = new Map()
  for (const event of rows) {
    const key = eventKey(event)
    if (!merged.has(key)) merged.set(key, event)
  }
  for (const event of live.events) {
    const key = eventKey(event)
    if (!merged.has(key)) merged.set(key, event)
  }
  live.events.splice(0, live.events.length, ...[...merged.values()]
    .sort((a, b) => (b.seq || 0) - (a.seq || 0))
    .slice(0, MAX_EVENTS))
}

/** 合并多次刷新请求：一个 400ms 窗口内只发一次。 */
function scheduleRefresh() {
  if (refreshTimer) return
  refreshTimer = setTimeout(() => {
    refreshTimer = null
    refresh({ silent: true })
  }, REFRESH_DEBOUNCE_MS)
}

export async function refresh({ silent = false } = {}) {
  if (inflight) {
    // 单飞期间的事件/轮询不能丢：当前快照落地后再补一次最新聚合。
    refreshQueued = true
    return
  }
  const token = refreshGeneration
  inflight = true
  refreshQueued = false
  try {
    const data = await api.get('/api/overview')
    if (token !== refreshGeneration) return
    live.overview = data
    // 首屏与断线重连都补历史；按事件身份去重，避免 SSE 与快照重复渲染。
    mergeEvents(data.recent_events || [])
    live.lastUpdate = Date.now()
    live.refreshCount += 1
    live.error = ''
  } catch (err) {
    if (token !== refreshGeneration) return
    // 静默刷新失败不打断用户正在看的页面，只把错误挂到状态栏
    live.error = err.message || '刷新失败'
    if (!silent) throw err
  } finally {
    if (token === refreshGeneration) {
      inflight = false
      if (refreshQueued) {
        refreshQueued = false
        refresh({ silent: true }).catch(() => {})
      }
    }
  }
}

function pushEvent(event) {
  mergeEvents([event])
  // 任何事件都可能改变聚合快照（新订单、通道变化、降级），统一合并刷新
  scheduleRefresh()
  eventListeners.forEach((fn) => {
    try { fn(event) } catch { /* 单个页面订阅失败不影响实时流 */ }
  })
}

export function startLive() {
  if (stream) return
  stream = createStream({
    onEvent: (event) => pushEvent(event),
    onState: (state, note) => {
      live.connection = state
      live.connectionNote = note
      stateListeners.forEach((fn) => {
        try { fn(state, note) } catch { /* 单个页面订阅失败不影响实时流 */ }
      })
    },
    onPoll: async () => {
      await refresh({ silent: true })
    },
  })
  stream.start()
  refresh({ silent: true }).catch(() => {})
}

export function stopLive() {
  // 作废在途快照；旧请求的 finally 不得影响之后重新启动的新会话。
  refreshGeneration += 1
  refreshQueued = false
  inflight = false
  if (stream) {
    stream.stop()
    stream = null
  }
  if (refreshTimer) {
    clearTimeout(refreshTimer)
    refreshTimer = null
  }
  live.connection = 'closed'
  live.overview = null
  live.events.length = 0
}

/* ------------------------------------------------------------------ 派生 */

/** 降级报告（三端文案里的 web 一栏）。 */
export const degrade = computed(() => live.overview?.degrade || null)

/** A10-06：最近的演示信号注入（30 秒内算「注入中」）。全站角标只从这里取——
 * 事件流里 kind=inject 的帧就是服务端打过的 demo 标记，前端不另算一套。 */
export const lastInject = computed(() => {
  const row = live.events.find((e) => e.kind === 'inject')
  return row || null
})
export const injecting = computed(() => {
  const row = lastInject.value
  if (!row) return false
  return Date.now() - (row.ts || 0) * 1000 < 30_000
})

export const isDegraded = computed(() => {
  const report = degrade.value
  return !!report && report.severity !== 'normal'
})

/** 不可用能力清单：只列 `broken` 的，页面用来解释「哪些功能没了」。 */
export const brokenCapabilities = computed(() => {
  const caps = degrade.value?.capabilities || []
  return caps.filter((cap) => cap.state !== 'full')
})

/** 当前触发的保护（燃气/超温/长烧）。 */
export const trippedGuards = computed(
  () => live.overview?.guards?.tripped || [],
)

/** 三通道状态数组，带中文标签。 */
export const channels = computed(() => {
  const raw = live.overview?.channels || {}
  const labels = { CH1: '燃气阀', CH2: '排风', CH3: '工位电', GPIO_SIGNAL: '声光' }
  return Object.entries(raw).map(([name, body]) => ({
    name,
    label: labels[name] || name,
    state: body.state || 'normal',
    sources: body.sources || {},
    reviewers: body.reset_reviewers || [],
    lastSources: body.last_sources || body.trigger_history || [],
    changedAt: body.changed_at || null,
    lastEvent: body.last_event || null,
    restoreAction: body.restore_action || '',
  }))
})

/** 12 遥测的当前值数组。 */
export const telemetry = computed(() => {
  const meta = live.overview?.telemetry || {}
  return Object.entries(meta).map(([id, body]) => ({ id, ...body }))
})

export const connectionText = computed(() => {
  switch (live.connection) {
    case 'live': return '实时通道已连接'
    case 'reconnecting': return live.connectionNote || '实时通道重连中'
    case 'polling': return '轮询模式（实时通道不可用）'
    case 'offline': return '未连接到设备'
    case 'closed': return '已断开'
    default: return '正在连接…'
  }
})
