<script setup>
/**
 * A7-09 远程控制与参数页。
 *
 * 这一页是全系统**唯一能真正动硬件**的地方，所以它的设计取向和其它页面不同：
 * 别的页面追求「一眼看清」，这一页追求「不可能点错」。
 *
 * ## 三通道动作为什么要输动作名才给执行
 *
 * 燃气阀、排风、工位电三个按钮排在一起，误点的代价完全不同：关排风只是油烟大，
 * 关工位电是断掉正在炒菜的灶，关燃气阀会让整条线停下来。`ConfirmDialog` 要求
 * 把服务端登记的动作名（`gas_valve_close` 这种）**原样打一遍**，等于强制操作者
 * 读一遍自己要做什么。这一层只是 UI 防误触，**真正的闸门在服务端**：
 * `InterlockController.request()` 收到 `manual_confirmed=false` 会直接抛错，
 * 绕过页面调接口一样拦得住。
 *
 * ## 为什么阈值只提交「改过的行」
 *
 * 后端 `PUT /api/params` 是按 `id` 合并字段的。整表提交会把「别人刚在另一台
 * 电脑上改的那一行」用我这边的旧值覆盖回去——两个人同时维护阈值时，丢失修改
 * 是必然的，而且没有任何提示。所以这里只发 dirty 行、只发改过的字段。
 *
 * ## 为什么要单列一张「演示值 ↔ 真实值」表
 *
 * 答辩时最常见的质疑是「你 60 秒就报警，真实场景是 60 分钟，是不是没做」。
 * 这张表把每一项的**设计值**、**当前生效值**、**换算规则**并排放在同一屏，
 * 并且明确写「只压缩时间轴，判定逻辑与阈值不变」——不用解释，看表即可。
 */
import { computed, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import ConfirmDialog from '../components/ConfirmDialog.vue'
import Icon from '../components/Icon.vue'
import { api } from '../api/client'
import { can } from '../stores/auth'
import { channels, live, refresh } from '../stores/live'
import StateBlock from '../components/StateBlock.vue'
import { toastError, toastOk, toastWarn } from '../composables/useToast'
import { fmtDateTime, fmtInt, CHANNEL_STATE } from '../utils/format'
import { snapshot, registerDirtyGuard } from '../utils/dirtyDraft'
import { createRequestScope } from '../utils/requestScope'

/* ------------------------------------------------------------------ 状态 */
const meta = ref(null)
const params = ref(null)
const audit = ref([])
const loading = ref(true)
const busy = ref('')

/** 阈值编辑副本：`rows` 是用户正在改的，`baseline` 是服务端返回的原值。 */
const rows = ref([])
const baseline = reactive({})

/** 二次确认的目标动作。 */
const pending = ref(null)

/** 重启状态未知的人工核查说明，提交前禁止留空。 */
const restartDetail = ref('')

/** 演示加速滑杆。 */
const scaleDraft = ref(1)
let savedScale = 1
let savedDraft = snapshot({ rows: [], scale: savedScale })
const discardAction = ref(null)
const dirtyDraft = computed(() => draftSnapshot() !== savedDraft)
let disposed = false
const saveScope = createRequestScope()
const loadScope = createRequestScope()
const auditScope = createRequestScope()
const actionScope = createRequestScope()
const unregisterDirtyGuard = registerDirtyGuard(() => dirtyDraft.value, '控制参数有未保存修改。')
const draftLocked = computed(() => busy.value === 'save' || busy.value === 'scale')

const canTrip = computed(() => can('channel.trip'))
const canRestore = computed(() => can('channel.restore'))
const canReview = computed(() => can('channel.review'))
const canParam = computed(() => can('param.write'))
const demoEnabled = computed(() => live.overview?.environment?.demo_enabled === true)

const online = computed(() => live.overview?.online !== false)

/** 动作按通道分组；声光/语音是独立 GPIO，不能混进三通道卡片。 */
const actionsByChannel = computed(() => {
  const out = { CH1: [], CH2: [], CH3: [], GPIO_SIGNAL: [] }
  for (const row of meta.value?.actions || []) {
    if (!out[row.channel]) out[row.channel] = []
    out[row.channel].push(row)
  }
  return out
})

const CHANNEL_META = {
  CH1: { label: '燃气电磁阀', hint: '常开触点 + 常闭阀体：断电即关，得电才开', icon: 'flame' },
  CH2: { label: '排风扇', hint: '与罩温/消毒柜温度联动，超温强制开启', icon: 'fan' },
  CH3: { label: '工位插座', hint: '行为类违规切断；复位需 Web + TFT 双通道复核', icon: 'plug' },
}

const GUARD_LABEL = {
  'guard:gas_surge': '燃气突变',
  'guard:thermal_fan': '超温',
  'guard:flame_unattended': '长时无人',
}

const stateLabel = (state) => CHANNEL_STATE[state]?.label || state
const stateTone = (state) => CHANNEL_STATE[state]?.tone || 'plain'

/** 三通道 + 复核票数，全部来自 `overview` 的聚合快照。 */
const channelRows = computed(() => channels.value
  .filter((row) => CHANNEL_META[row.name])
  .map((row) => ({
    ...row,
    ...(CHANNEL_META[row.name] || {}),
    stateLabel: stateLabel(row.state),
    tone: stateTone(row.state),
    sources: Object.keys(row.sources || {}),
    reviews: row.reviewers?.length || 0,
  })))

const dirtyRows = computed(() => rows.value.filter((row) => isDirty(row)))

/* ------------------------------------------------------------------ 载入 */
async function load({ internal = false, preserveDraft = false } = {}) {
  if (disposed || busy.value) return false
  if (!internal && !preserveDraft && dirtyDraft.value) {
    discardAction.value = () => {
      discardDraft()
      load({ internal: true })
    }
    return false
  }
  const token = loadScope.begin()
  loading.value = true
  try {
    const [metaData, paramData] = await Promise.all([
      api.get('/api/meta'),
      api.get('/api/params'),
    ])
    if (!loadScope.isCurrent(token)) return false
    meta.value = metaData
    applyParams(paramData)
    await loadAudit()
    return true
  } catch (err) {
    if (loadScope.isCurrent(token)) toastError(err, '参数载入失败')
    return false
  } finally {
    if (loadScope.isCurrent(token)) loading.value = false
  }
}

function applyParams(data) {
  mergeParams(data, [], null, true)
}

/** 回读失败时只推进已知提交成功的基线，不把保存期间的新编辑误当作已保存。 */
function savedParamsSnapshot(submittedRows, saved) {
  const submittedById = new Map(submittedRows.map((row) => [String(row.id), row]))
  return {
    ...(params.value || {}),
    ...saved,
    rules: rows.value.map((row) => {
      const submitted = submittedById.get(String(row.id))
      const origin = baseline[String(row.id)]
      return submitted ? { ...origin, ...submitted } : { ...(origin || row) }
    }),
  }
}

/** 用服务端结果更新基线与已提交字段；保存期间的新编辑继续保留并标记为脏。 */
function mergeParams(data, submittedRows, submittedScale, observeScale = false) {
  params.value = data
  const submittedById = new Map(submittedRows.map((row) => [String(row.id), row]))
  const serverRows = data.rules || []
  rows.value = serverRows.map((serverRow) => {
    const currentRow = rows.value.find((row) => String(row.id) === String(serverRow.id))
    const submitted = submittedById.get(String(serverRow.id))
    const origin = baseline[String(serverRow.id)]
    const merged = { ...serverRow }
    if (currentRow) {
      EDIT_FIELDS.forEach((field) => {
        const preserveLocal = submitted
          ? norm(currentRow[field]) !== norm(submitted[field])
          : !origin || norm(currentRow[field]) !== norm(origin[field])
        merged[field] = preserveLocal ? currentRow[field] : serverRow[field]
      })
    }
    return merged
  })
  Object.keys(baseline).forEach((key) => delete baseline[key])
  serverRows.forEach((row) => { baseline[String(row.id)] = { ...row } })
  const serverScale = data.demo_map?.time_scale ?? data.time_scale ?? 1
  if (submittedScale !== null) {
    const scaleUnchanged = norm(scaleDraft.value) === norm(submittedScale)
    scaleDraft.value = scaleUnchanged ? serverScale : scaleDraft.value
  } else if (norm(scaleDraft.value) === norm(savedScale)) {
    scaleDraft.value = serverScale
  }
  savedScale = serverScale
  savedDraft = snapshot({ rows: normalizedDraftRows(serverRows), scale: norm(savedScale) })
  if (observeScale) lastScale = serverScale
}

async function loadAudit() {
  const token = auditScope.begin()
  try {
    const data = await api.get('/api/audit?limit=12')
    if (auditScope.isCurrent(token)) audit.value = data.entries || []
  } catch {
    // 审计读不到不影响主功能，静默即可（读失败仍要能操作设备）
  }
}

/* ------------------------------------------------------------------ 通道 */
function actionsOf(channel, kind) {
  return (actionsByChannel.value[channel] || [])
    .filter((row) => (kind === 'signal' ? row.kind === 'signal' : row.kind !== 'signal'))
    .filter((row) => (row.kind === 'restore' ? canRestore.value : canTrip.value))
}

function askAction(action, label) {
  pending.value = { action, label, kind: 'channel' }
}

function askRestartAcknowledgement(channel) {
  restartDetail.value = ''
  pending.value = { channel, label: `确认 ${channel} 重启状态未知`, kind: 'acknowledge' }
}

async function runChannelAction({ typed }) {
  const target = pending.value
  if (!target) return
  if (target.kind === 'acknowledge') {
    const eventDetail = restartDetail.value.trim()
    if (!eventDetail) {
      toastWarn('请填写现场核查与处置详情')
      return
    }
    busy.value = `acknowledge:${target.channel}`
    const token = actionScope.begin()
    try {
      const data = await api.post(
        `/api/channels/${target.channel}/restart-unknown/acknowledge`,
        { event_detail: eventDetail },
      )
      if (!actionScope.isCurrent(token)) return
      toastOk(`${target.label}：${stateLabel(data.state)}`)
      pending.value = null
      restartDetail.value = ''
      if (data.warnings?.length) toastWarn(data.warnings.join('；'))
      try {
        await Promise.all([refresh({ silent: true }), loadAudit()])
      } catch {
        if (actionScope.isCurrent(token)) toastWarn('确认已生效，但页面刷新失败，请手动刷新')
      }
    } catch (err) {
      if (!actionScope.isCurrent(token)) return
      toastError(err, '重启状态确认失败')
      await refresh({ silent: true })
    } finally {
      if (actionScope.isCurrent(token)) busy.value = ''
    }
    return
  }
  busy.value = target.action
  const token = actionScope.begin()
  try {
    const data = await api.post(
      `/api/channels/${channelOfAction(target.action)}/actions`,
      { action: target.action, manual_confirmed: Boolean(typed) },
    )
    if (!actionScope.isCurrent(token)) return
    // 动作用返回值即时更新，不等 400ms 合并刷新——现场要看到「按下去就变了」
    toastOk(`${target.label}：${data.state === 'signal' ? '已下发' : stateLabel(data.state)}`)
    pending.value = null
    try {
      await Promise.all([refresh({ silent: true }), loadAudit()])
    } catch {
      if (actionScope.isCurrent(token)) toastWarn('动作已生效，但页面刷新失败，请手动刷新')
    }
  } catch (err) {
    if (!actionScope.isCurrent(token)) return
    toastError(err, '动作被拒绝')
    pending.value = null
    await refresh({ silent: true })
  } finally {
    if (actionScope.isCurrent(token)) busy.value = ''
  }
}

function channelOfAction(action) {
  const found = (meta.value?.actions || []).find((row) => row.action === action)
  return found?.channel || 'CH1'
}

async function reviewChannel(name) {
  busy.value = `review:${name}`
  const token = actionScope.begin()
  try {
    const data = await api.post(`/api/channels/${name}/review`, { channel: name })
    if (!actionScope.isCurrent(token)) return
    toastOk(`已登记本端复核（${data.reviewers.length}/2）：${data.reviewers.join(' + ')}`)
    await Promise.all([refresh({ silent: true }), loadAudit()])
  } catch (err) {
    if (actionScope.isCurrent(token)) toastError(err, '复核登记失败')
  } finally {
    if (actionScope.isCurrent(token)) busy.value = ''
  }
}

/* ------------------------------------------------------------------ 阈值 */
const EDIT_FIELDS = ['lower_bound', 'upper_bound', 'duration_sec', 'window_sec', 'level', 'enabled']

function isDirty(row) {
  const origin = baseline[String(row.id)]
  if (!origin) return false
  return EDIT_FIELDS.some((field) => norm(row[field]) !== norm(origin[field]))
}

function norm(value) {
  if (value === '' || value === undefined) return null
  return value
}

function normalizedDraftRows(source) {
  return source.map((row) => {
    const normalized = { ...row }
    EDIT_FIELDS.forEach((field) => { normalized[field] = norm(row[field]) })
    return normalized
  })
}

function draftSnapshot() {
  return snapshot({ rows: normalizedDraftRows(rows.value), scale: norm(scaleDraft.value) })
}

function metricLabel(id) {
  return meta.value?.metrics?.find((row) => row.id === id)?.label || id
}

function unitOf(id) {
  return meta.value?.metrics?.find((row) => row.id === id)?.unit || ''
}

const KIND_LABEL = {
  range: '区间',
  duration: '持续时长',
  window: '时间窗',
  tier: '分档',
}

async function saveParams() {
  if (busy.value) return
  const submittedRows = dirtyRows.value.map((row) => ({ ...row }))
  const patch = dirtyRows.value.map((row) => {
    const origin = baseline[String(row.id)]
    const body = { id: row.id }
    EDIT_FIELDS.forEach((field) => {
      if (norm(row[field]) !== norm(origin[field])) body[field] = norm(row[field])
    })
    return body
  })
  if (!patch.length) {
    toastWarn('没有改动')
    return
  }
  const token = saveScope.begin()
  busy.value = 'save'
  try {
    const data = await api.put('/api/params', { rules: patch })
    if (!saveScope.isCurrent(token)) return
    const count = Object.keys(data.changed || {}).length
    toastOk(`已保存 ${patch.length} 行 / ${count} 处改动，热更新生效（不重启、不重置去抖计时）`)
    let next
    try {
      next = await api.get('/api/params')
    } catch {
      if (saveScope.isCurrent(token)) {
        mergeParams(savedParamsSnapshot(submittedRows, data), submittedRows, null)
        toastWarn('已保存，但刷新失败')
      }
      return
    }
    if (!saveScope.isCurrent(token)) return
    mergeParams(next, submittedRows, null, true)
    try {
      await Promise.all([refresh({ silent: true }), loadAudit()])
    } catch {
      if (saveScope.isCurrent(token)) toastWarn('已保存，但刷新失败')
    }
  } catch (err) {
    if (saveScope.isCurrent(token)) toastError(err, '保存失败')
  } finally {
    if (saveScope.isCurrent(token)) busy.value = ''
  }
}

function discardDraft() {
  rows.value = rows.value.map((row) => ({ ...baseline[String(row.id)] }))
  scaleDraft.value = savedScale
}

function resetDraft() {
  discardDraft()
}

function confirmDiscard() {
  const action = discardAction.value
  discardAction.value = null
  action?.()
}

/* ------------------------------------------------------------------ 演示 */
const SCALE_STEPS = [1, 10, 30, 60, 120]
const scaleValid = computed(() => {
  const value = Number(scaleDraft.value)
  return Number.isFinite(value) && value >= 1 && value <= 3600
})

async function applyScale() {
  if (busy.value || !scaleValid.value) return
  const submittedScale = scaleDraft.value
  const token = saveScope.begin()
  busy.value = 'scale'
  try {
    const saved = await api.post('/api/params/time-scale', { time_scale: Number(submittedScale) })
    if (!saveScope.isCurrent(token)) return
    toastOk(`加速因子已设为 ×${submittedScale}（只压缩时间轴，判定逻辑不变）`)
    let next
    try {
      next = await api.get('/api/params')
    } catch {
      if (saveScope.isCurrent(token)) {
        const current = params.value || {}
        const savedDemoMap = saved.demo_map || (Array.isArray(saved.rows) ? saved : null)
        const demoMap = savedDemoMap || (current.demo_map
          ? { ...current.demo_map, time_scale: Number(submittedScale) }
          : { time_scale: Number(submittedScale) })
        mergeParams({ ...current, ...saved, time_scale: Number(submittedScale), demo_map: demoMap },
          [], submittedScale)
        toastWarn('已保存，但刷新失败')
      }
      return
    }
    if (!saveScope.isCurrent(token)) return
    mergeParams(next, [], submittedScale, true)
    await loadAudit()
  } catch (err) {
    if (saveScope.isCurrent(token)) toastError(err, '设置失败')
  } finally {
    if (saveScope.isCurrent(token)) busy.value = ''
  }
}

async function setOnline(next) {
  busy.value = 'network'
  const token = actionScope.begin()
  try {
    const data = await api.post('/api/network', { online: next })
    if (!actionScope.isCurrent(token)) return
    if (next) {
      toastOk(`已恢复联网，补传 ${data.replay?.accepted ?? 0} 条（重复 ${data.replay?.duplicates ?? 0} 条已去重）`)
    } else {
      toastWarn('已模拟断网：安全保护继续在端侧执行，业务数据进本地队列')
    }
    await Promise.all([refresh({ silent: true }), loadAudit()])
  } catch (err) {
    if (actionScope.isCurrent(token)) toastError(err, '切换失败')
  } finally {
    if (actionScope.isCurrent(token)) busy.value = ''
  }
}

async function flushQueue() {
  busy.value = 'flush'
  const token = actionScope.begin()
  try {
    const data = await api.post('/api/admin/flush', {})
    if (!actionScope.isCurrent(token)) return
    toastOk(`补传完成：队列剩 ${data.queued} 条，服务端共 ${fmtInt(data.store_rows)} 行`)
    await Promise.all([refresh({ silent: true }), loadAudit()])
  } catch (err) {
    if (actionScope.isCurrent(token)) toastError(err, '补传失败')
  } finally {
    if (actionScope.isCurrent(token)) busy.value = ''
  }
}

const INJECT_PRESETS = [
  { key: 'gas', label: '燃气泄漏', metrics: { gas_level: 0.92 }, note: '连续 2 个采样点后关阀' },
  { key: 'flame', label: '明火离人', metrics: { flame_b: 1.0 }, note: '12 秒（演示按加速折算）' },
  { key: 'thermal', label: '排烟超温', metrics: { hood_temp: 292.0 }, note: '罩温 ≥280℃ 强制开风机' },
]

async function inject(preset) {
  busy.value = `inject:${preset.key}`
  const token = actionScope.begin()
  try {
    const data = await api.post('/api/demo/inject', { metrics: preset.metrics })
    if (!actionScope.isCurrent(token)) return
    const guards = (data.guards || []).map((row) => row.rule_id).join('、')
    toastOk(guards ? `已注入${preset.label} → 保护触发：${guards}` : `已注入${preset.label}（本帧未触发保护）`)
    await Promise.all([refresh({ silent: true }), loadAudit()])
  } catch (err) {
    if (actionScope.isCurrent(token)) toastError(err, '注入失败')
  } finally {
    if (actionScope.isCurrent(token)) busy.value = ''
  }
}

/* ------------------------------------------------------------------ 生命周期 */
onMounted(load)
onBeforeUnmount(() => {
  disposed = true
  saveScope.invalidate()
  loadScope.invalidate()
  auditScope.invalidate()
  actionScope.invalidate()
  unregisterDirtyGuard()
})

// 断网/恢复会改 `demo_map` 与阈值版本号；页面停留时跟随后台快照变化重载一次
let lastScale = 1
let queuedScale = null
let scaleReloadRunning = false
async function reloadScale() {
  if (scaleReloadRunning || busy.value || queuedScale === null || !params.value) return
  scaleReloadRunning = true
  const requestedScale = queuedScale
  try {
    if (await load({ preserveDraft: true }) && queuedScale === requestedScale) queuedScale = null
  } finally {
    scaleReloadRunning = false
    if (!disposed && queuedScale !== null && queuedScale !== requestedScale && !busy.value) reloadScale()
  }
}
watch(() => live.overview?.time_scale, (next) => {
  if (!next || next === lastScale) return
  queuedScale = next
  if (!busy.value) reloadScale()
})
watch(busy, (value) => {
  if (!value) reloadScale()
})
watch(() => live.overview, () => {
  if (queuedScale !== null) reloadScale()
})
</script>

<template>
  <StateBlock v-if="loading" class="stack" title="正在加载控制面板与参数">
    <template #skeleton>
      <div class="panel skeleton" style="height: 160px"></div>
      <div class="panel skeleton" style="height: 240px"></div>
    </template>
  </StateBlock>

  <div v-else class="stack">
    <!-- ---------------------------------------------------------- 三通道 -->
    <section class="panel">
      <div class="panel-head">
        <div>
          <div class="panel-title">三通道远程控制</div>
          <div class="panel-sub">
            动作先经互锁层裁决再下发；恢复类动作需人工确认，CH3 另需双通道复核
          </div>
        </div>
        <span class="tag" :class="online ? 'ok' : 'danger'">
          <span class="dot" :class="{ pulse: !online }"></span>
          {{ online ? '联网' : '断网（本地保护仍生效）' }}
        </span>
      </div>

      <div class="panel-body grid grid-3">
        <div v-for="row in channelRows" :key="row.name" class="chan" :class="row.tone">
          <div class="chan-head">
            <Icon :name="row.icon" :size="16" />
            <strong>{{ row.name }} · {{ row.label }}</strong>
            <span class="tag" :class="row.tone">{{ row.stateLabel }}</span>
          </div>
          <p class="tiny muted">{{ row.hint }}</p>

          <div class="chan-src tiny">
            <span class="muted">触发源</span>
            <span v-if="!row.sources.length" class="dim">无</span>
            <span v-for="src in row.sources" :key="src" class="chip mono">{{ src }}</span>
          </div>

          <div v-if="row.sources.includes('restart_state_unknown')" class="restart-unknown">
            <p class="tiny muted">重启后无法证明通道状态，已保守锁存。仅经理可在现场核查后填写处置详情并确认。</p>
            <button
              type="button"
              class="btn ghost sm"
              :disabled="!!busy || !canRestore"
              @click="askRestartAcknowledgement(row.name)"
            >
              人工核查并确认
            </button>
          </div>

          <div class="chan-acts">
            <!-- 隔离动作给完整 34px 尺寸，恢复动作降为 sm：
                 两者并排时，「关阀」必须比「复位」更容易点中，也更容易看见 -->
            <button
              v-for="act in actionsOf(row.name)"
              :key="act.action"
              type="button"
              class="btn"
              :class="act.kind === 'restore' ? 'ghost sm' : 'danger'"
              :disabled="!!busy"
              @click="askAction(act.action, act.label)"
            >
              {{ act.label }}
            </button>
          </div>

          <div v-if="row.name === 'CH3' && row.state !== 'normal'" class="review">
            <div class="tiny">
              复核票 <strong>{{ row.reviews }}/2</strong>
              <span class="dim mono">（{{ row.reviewers.join(' + ') || '暂无' }}）</span>
            </div>
            <button
              type="button"
              class="btn ghost sm"
              :disabled="!!busy || !canReview"
              @click="reviewChannel('CH3')"
            >
              登记本端复核
            </button>
          </div>
        </div>
      </div>

      <div class="panel-body signal-row">
        <span class="tiny muted">独立 GPIO（不占三通道、不受互锁抑制）</span>
        <button
          v-for="act in actionsOf('GPIO_SIGNAL', 'signal')"
          :key="act.action"
          type="button"
          class="btn ghost sm"
          :disabled="!!busy"
          @click="askAction(act.action, act.label)"
        >
          {{ act.label }}
        </button>
        <span class="spacer"></span>
        <span v-if="live.overview?.guards?.tripped?.length" class="tag danger">
          保护触发中：{{ live.overview.guards.tripped.map((k) => GUARD_LABEL[k] || k).join('、') }}
        </span>
      </div>
    </section>

    <!-- ------------------------------------------------- 演示加速 / 网络 -->
    <details class="advanced">
      <summary>演示加速与网络模拟（高级）</summary>
      <div class="grid grid-2">
      <section v-if="demoEnabled" class="panel">
        <div class="panel-head">
          <div>
            <div class="panel-title">演示加速因子</div>
            <div class="panel-sub">只压缩时间轴，判定逻辑与阈值常数一律不变</div>
          </div>
          <span class="tag mono" :class="scaleDraft > 1 ? 'warn' : 'plain'">×{{ scaleDraft }}</span>
        </div>
        <div class="panel-body stack">
          <div class="scale-steps">
            <button
              v-for="step in SCALE_STEPS"
              :key="step"
              type="button"
              class="btn sm"
              :class="Number(scaleDraft) === step ? 'primary' : 'ghost'"
              :disabled="draftLocked"
              @click="scaleDraft = step"
            >
              ×{{ step }}
            </button>
          </div>
          <label class="tiny muted" for="demo-scale-custom">自定义（1 ~ 3600）</label>
          <input id="demo-scale-custom" v-model.number="scaleDraft" type="number" min="1" max="3600" class="input" :disabled="draftLocked" />
          <p v-if="params?.demo_map" class="tiny dim pre-wrap">{{ params.demo_map.scale_note }}</p>
          <button type="button" class="btn" :disabled="draftLocked || !canParam || !scaleValid" @click="applyScale">
            应用加速因子
          </button>
          <p v-if="!canParam" class="tiny warn-text">当前角色无参数写权限</p>
        </div>
      </section>

      <section class="panel">
        <div class="panel-head">
          <div>
            <div class="panel-title">网络与补传</div>
            <div class="panel-sub">断网期间安全保护照常执行，业务数据落本地队列</div>
          </div>
          <span class="tag mono" :class="live.overview?.counts?.queue ? 'warn' : 'plain'">
            队列 {{ fmtInt(live.overview?.counts?.queue, { fallback: '0' }) }} 条
          </span>
        </div>
        <div class="panel-body stack">
          <div class="row">
            <button
              type="button"
              class="btn sm"
              :class="online ? 'danger' : 'primary'"
              :disabled="!!busy || !canParam"
              @click="setOnline(!online)"
            >
              {{ online ? '模拟断网' : '恢复联网' }}
            </button>
            <button
              type="button"
              class="btn ghost sm"
              :disabled="!!busy || !canParam"
              @click="flushQueue"
            >
              手动补传
            </button>
          </div>
          <p class="tiny dim">
            断网时 #1 燃气、#3 明火离人、#17 三条保守保护仍在端侧判定并动作；
            只有上报与跨端同步暂停。恢复联网会自动补传并按
            <code class="mono">(device_id, seq)</code> 去重。
          </p>
          <!-- 逐条能力清单只在顶部 DegradeBanner 里说一次：
               两个地方各写一份，迟早出现「这里说可用、那里说不可用」 -->
          <p v-if="live.overview?.degrade" class="tiny">
            <span class="tag" :class="live.overview.degrade.severity === 'normal' ? 'ok' : 'warn'">
              {{ live.overview.degrade.headline }}
            </span>
            <span class="dim">受影响能力见页面顶部横幅</span>
          </p>
        </div>
      </section>
      </div>
    </details>

    <!-- --------------------------------------------- 演示值 ↔ 真实值 -->
    <details v-if="demoEnabled && params?.demo_map" class="panel secondary">
      <summary>演示阈值 ↔ 真实值（答辩核对用）</summary>
      <div class="panel-body">
        <table aria-label="表格：判据项、设计值、当前生效、说明" class="table cards">
          <thead>
            <tr>
              <th scope="col">判据项</th>
              <th scope="col" class="num">设计值</th>
              <th scope="col" class="num">当前生效</th>
              <th scope="col">说明</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="row in params.demo_map.rows" :key="row.item">
              <td data-label="判据项">{{ row.item }}</td>
              <td data-label="设计值" class="num mono">{{ row.real_text }}</td>
              <td data-label="当前生效" class="num mono" :class="{ 'warn-text': row.effective_sec !== row.real_sec }">
                {{ row.effective_text }}
              </td>
              <td data-label="说明" class="tiny muted">{{ row.note }}</td>
            </tr>
          </tbody>
        </table>
        <p v-if="params.demo_map.hard_rule" class="tiny dim pre-wrap">
          {{ params.demo_map.hard_rule }}
        </p>
        <p class="tiny dim">当前加速 ×{{ params.demo_map.time_scale }}：{{ params.demo_map.scale_note }}</p>
      </div>
    </details>

    <!-- ------------------------------------------------------ 阈值配置 -->
    <section class="panel">
      <div class="panel-head">
        <div>
          <div class="panel-title">阈值配置</div>
          <div class="panel-sub">
            来源 {{ params?.source }} · 版本 v{{ params?.version }} · 当前档位 {{ params?.profile }}
            <span v-if="params?.degraded" class="tag danger">配置降级</span>
          </div>
        </div>
        <div class="row">
          <span v-if="dirtyRows.length" class="tag warn">{{ dirtyRows.length }} 行待保存</span>
          <span v-else-if="dirtyDraft" class="tag warn">加速因子待应用</span>
          <button type="button" class="btn ghost sm" :disabled="draftLocked" @click="load">刷新参数</button>
          <button type="button" class="btn ghost sm" :disabled="draftLocked || !dirtyDraft"
                  @click="resetDraft">
            撤销
          </button>
          <button type="button" class="btn sm" :disabled="!canParam || !!busy || !dirtyRows.length"
                  @click="saveParams">
            保存并热更新
          </button>
        </div>
      </div>

      <div class="panel-body">
        <p v-if="!canParam" class="tiny warn-text">当前角色只读，无法修改阈值。</p>
        <div class="table-scroll" tabindex="0" role="region" aria-label="阈值规则表，可横向滚动">
          <table aria-label="表格：规则、指标、类型、下限、上限、时长(s)、时间窗(s)、等级、启用" class="table cards threshold-table">
            <thead>
              <tr>
                <th scope="col">规则</th>
                <th scope="col">指标</th>
                <th scope="col">类型</th>
                <th scope="col" class="num">下限</th>
                <th scope="col" class="num">上限</th>
                <th scope="col" class="num">时长(s)</th>
                <th scope="col" class="num">时间窗(s)</th>
                <th scope="col" class="num">等级</th>
                <th scope="col">启用</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="row in rows" :key="row.id" :class="{ dirty: isDirty(row) }">
                <td data-label="规则" class="mono small">{{ row.id }}</td>
                <td data-label="指标">
                  <div class="small">{{ metricLabel(row.metric) }}</div>
                  <div class="tiny dim mono">{{ row.metric }} <span v-if="unitOf(row.metric)">{{ unitOf(row.metric) }}</span></div>
                </td>
                <td data-label="类型" class="small">{{ KIND_LABEL[row.kind] || row.kind }}</td>
                <td data-label="下限" class="num"><input v-model.number="row.lower_bound" type="number" step="0.1"
                                       class="input xs" :aria-label="`规则 ${row.id} 下限`" :disabled="draftLocked || !canParam" /></td>
                <td data-label="上限" class="num"><input v-model.number="row.upper_bound" type="number" step="0.1"
                                       class="input xs" :aria-label="`规则 ${row.id} 上限`" :disabled="draftLocked || !canParam" /></td>
                <td data-label="时长(s)" class="num"><input v-model.number="row.duration_sec" type="number" step="1"
                                       class="input xs" :aria-label="`规则 ${row.id} 持续时长`" :disabled="draftLocked || !canParam" /></td>
                <td data-label="时间窗(s)" class="num"><input v-model.number="row.window_sec" type="number" step="1"
                                       class="input xs" :aria-label="`规则 ${row.id} 时间窗`" :disabled="draftLocked || !canParam" /></td>
                <td data-label="等级" class="num">
                  <select v-model.number="row.level" class="input xs" :aria-label="`规则 ${row.id} 等级`" :disabled="draftLocked || !canParam">
                    <option :value="1">1</option>
                    <option :value="2">2</option>
                    <option :value="3">3</option>
                  </select>
                </td>
                <td data-label="启用">
                  <!-- 配置里 enabled 是 0/1（不是 true/false）：用 true-value 保住类型，
                     否则存回去变成布尔值，`changed` 里会多出一条「1 → true」的假改动 -->
                  <label class="checkbox-control">
                    <input v-model="row.enabled" type="checkbox" :true-value="1" :false-value="0"
                           :aria-label="`启用规则 ${row.id}`" :disabled="draftLocked || !canParam" />
                  </label>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
        <p class="tiny dim">
          保存走 `KitchenConfig` 热更新：不重启、不重置去抖计时。三通道保守保护
          （`resilience/guards.py`）的阈值**不在本表**，写死在代码里，避免「配置写错
          导致保护静默失效」。
        </p>
      </div>
    </section>

    <!-- ------------------------------------------------------ 信号注入 -->
    <details class="advanced">
      <summary>模拟报警与最近操作（高级）</summary>
      <div class="grid grid-2">
      <section v-if="demoEnabled" class="panel">
        <div class="panel-head">
          <div>
            <div class="panel-title">模拟报警演示</div>
            <div class="panel-sub">只影响下一帧采样，不改阈值、不改保护逻辑</div>
          </div>
        </div>
        <div class="panel-body stack">
          <div class="row wrap">
            <button
              v-for="preset in INJECT_PRESETS"
              :key="preset.key"
              type="button"
              class="btn danger sm"
              :disabled="!!busy || !canTrip"
              @click="inject(preset)"
            >
              {{ preset.label }}
            </button>
          </div>
          <p class="tiny dim">
            模拟产生的帧会打 `demo` 标记进事件流并写审计，事后能看出「这次报警是演出来的」；
            仅限显式启用的非生产演示环境；生产接口默认拒绝写入。
          </p>
        </div>
      </section>

      <section class="panel">
        <div class="panel-head">
          <div>
            <div class="panel-title">最近操作留痕</div>
            <div class="panel-sub">被拒绝的动作也会记一条——它比成功的那次更值得追溯</div>
          </div>
          <button type="button" class="btn ghost sm" @click="loadAudit">刷新</button>
        </div>
        <div class="panel-body">
          <div v-if="!audit.length" class="empty tiny">暂无记录</div>
          <ul v-else class="audit">
            <li v-for="entry in audit" :key="entry.id" class="tiny">
              <span class="mono dim">{{ fmtDateTime(entry.time) }}</span>
              <span class="mono">{{ entry.action }}</span>
              <span class="muted">{{ entry.actor }}</span>
              <span class="tag" :class="entry.result === 'ok' ? 'ok' : 'danger'">
                {{ entry.result }}
              </span>
              <span v-if="entry.detail" class="dim truncate">{{ entry.detail }}</span>
            </li>
          </ul>
        </div>
      </section>
      </div>
    </details>

    <ConfirmDialog
      :open="!!pending"
      :title="`确认执行：${pending?.label || ''}`"
      :target="pending?.action || pending?.channel || ''"
      :phrase="pending?.action || pending?.channel || ''"
      :description="pending?.kind === 'acknowledge'
        ? `请输入 ${pending.channel} 以确认。该操作只记录现场核查结果，不会自动恢复硬件。`
        : `请输入动作名 ${pending?.action || ''} 以确认。执行后立即下发到硬件，无法从页面撤销。`"
      :warning="pending?.kind === 'acknowledge'
        ? '确认前必须核实现场无泄漏、无超温，并完成必要复测；详情将进入审计与恢复日志。'
        : '三通道动作会直接影响正在进行的烹饪，请先确认现场已处置。'"
      :busy="!!busy"
      @confirm="runChannelAction"
      @cancel="pending = null; restartDetail = ''"
    >
      <template v-if="pending?.kind === 'acknowledge'" #extra>
        <label class="tiny muted" for="restart-ack-detail">现场核查与处置详情（必填）</label>
        <textarea
          id="restart-ack-detail"
          v-model="restartDetail"
          class="input"
          rows="3"
          placeholder="例如：现场确认无燃气泄漏，已复测阀位与传感器"
        ></textarea>
      </template>
    </ConfirmDialog>

    <ConfirmDialog
      :open="!!discardAction"
      title="放弃未保存的参数修改？"
      description="服务端参数变化或刷新会覆盖当前编辑内容；取消后草稿会保留。"
      confirm-text="放弃修改"
      :danger="false"
      @confirm="confirmDiscard"
      @cancel="discardAction = null"
    />
  </div>
</template>

<style scoped>
.stack { display: flex; flex-direction: column; gap: 14px; }

/* 联锁时不再整圈染红、也不整块染底：整块 red 在深色主题下会糊成土褐色方块，
   按钮反而被吃掉。改成「中性卡片 + 左侧 3px 状态条」——危险仍一眼可见，
   而卡片里的按钮始终是这块区域里最亮的东西。 */
.chan {
  border: 1px solid var(--line);
  border-left: 3px solid var(--line-strong);
  border-radius: var(--radius-sm);
  padding: 13px 14px;
  background: var(--surface-2);
  display: flex;
  flex-direction: column;
  gap: 9px;
  min-width: 0;
  transition: border-color 160ms ease, background 160ms ease;
}
.chan.danger { border-left-color: var(--danger); }
.chan.warn { border-left-color: var(--warn); }

.chan-head { display: flex; align-items: center; gap: 8px; font-size: var(--fs-sm); }
.chan-head strong { flex: 1; min-width: 0; font-size: var(--fs-base); }
.chan-src { display: flex; align-items: center; gap: 5px; flex-wrap: wrap; }
.chip {
  padding: 1px 6px;
  border-radius: 999px;
  background: var(--panel);
  border: 1px solid var(--line);
  font-size: var(--fs-2xs);
}
.chan-acts { display: flex; flex-wrap: wrap; gap: 7px; }
.review, .restart-unknown {
  display: flex; align-items: center; justify-content: space-between; gap: 8px;
  padding-top: 8px; border-top: 1px dashed var(--line);
}
.restart-unknown p { margin: 0; line-height: 1.6; }
.restart-unknown .btn { flex: none; }

.signal-row {
  display: flex; align-items: center; gap: 8px; flex-wrap: wrap;
  border-top: 1px solid var(--line);
}

/* ------------------------------------------------------------ 其它块 */
.scale-steps { display: flex; flex-wrap: wrap; gap: 6px; }
.warn-text { color: var(--warn); }

.table-scroll { max-width: 100%; overflow-x: auto; overscroll-behavior-x: contain; }
.threshold-table { min-width: 780px; }
.input.xs { width: 78px; min-height: 32px; padding: 3px 6px; font-size: 11.5px; text-align: right; }
tr.dirty td { background: var(--warn-soft); }
@media (max-width: 720px) {
  .threshold-table { min-width: 0; }
}

.audit { list-style: none; margin: 0; padding: 0; display: flex; flex-direction: column; gap: 5px; }
.audit li { display: flex; align-items: center; gap: 7px; min-width: 0; }

.row.wrap { flex-wrap: wrap; }
.advanced { padding: 12px 14px; border: 1px solid var(--line); border-radius: var(--radius); background: var(--panel); }
.advanced > summary { cursor: pointer; font-size: var(--fs-sm); font-weight: 600; list-style-position: inside; }
.advanced[open] > summary { margin-bottom: 12px; }
details.panel > summary { cursor: pointer; margin-bottom: 12px; list-style-position: inside; font-weight: 600; }
</style>
