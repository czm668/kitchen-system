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
import { computed, nextTick, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import ConfirmDialog from '../components/ConfirmDialog.vue'
import CredibilityDot from '../components/CredibilityDot.vue'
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

/** 动作名 → 现场可读标签（gas_valve_close → 关闭燃气阀）。 */
function actionLabel(action) {
  return meta.value?.actions?.find((row) => row.action === action)?.label || action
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

/**
 * 各规则类型「理论上有意义」的字段。编辑器据此把用不到的空输入框换成破折号：
 * range 用下限+上限；duration/window 用上限+时长/时间窗；tier 只用上限。
 * **有值的字段永远显示**——后端数据比这张映射表更权威，映射只负责
 * 「空着且大概率用不到」的格子不再发一个白框。
 */
const KIND_FIELDS = {
  range: ['lower_bound', 'upper_bound'],
  duration: ['upper_bound', 'duration_sec'],
  window: ['upper_bound', 'window_sec'],
  tier: ['upper_bound'],
}
function showsField(row, field) {
  if (row[field] !== null && row[field] !== undefined && row[field] !== '') return true
  return (KIND_FIELDS[row.kind] || []).includes(field)
}

/* ---------------------------------------------------------------- 分组
 * profile 列混装两个维度：档位（tier：营业/备餐/收档，随班次切换）和口径
 * （dataset：演示/真实，部署时选定）。行不再按规则铺——**行 = 判据**：
 * 同一 (metric, kind) 的跨档位/口径规则合并成一行，档位/口径变成行内并排
 * 的格子，每格仍是一条独立规则、各自可改。25 条规则收敛成 15 个判据行，
 * 「营业 280 / 备餐 250 / 收档 200」在一行里对照，不再是三行重复的指标名。
 */
const DOMAIN_OF = {
  gas_level: 'gas',
  hood_temp: 'hood',
  sterilize_temp: 'sterilize',
  fridge_temp: 'cold',
  freezer_temp: 'cold',
  sample_temp: 'cold',
  t: 'misc',
  flame_b: 'misc',
}

const GROUP_META = [
  { key: 'gas', label: '燃气联锁', hint: '泄漏即断阀，预警只播报' },
  { key: 'hood', label: '排烟罩温', hint: '三档松紧：营业宽、收档严' },
  { key: 'sterilize', label: '消毒柜', hint: '工作区间 + 过热上限' },
  { key: 'cold', label: '冷链', hint: '冷藏/冷冻/留样：瞬时预警 + 持续报警' },
  { key: 'misc', label: '环境与明火', hint: '超限开排风；明火离人全档位生效' },
]

const PROFILE_BADGE = {
  business: '营业',
  prep: '备餐',
  closed: '收档',
  demo: '演示',
  real: '真实',
  null: '全档位',
}

/** 格子排序：班次档位在前、部署口径居中、全档位垫底。 */
const PROFILE_ORDER = ['business', 'prep', 'closed', 'demo', 'real', 'null']

/**
 * 判据语义名：kind 通用标签（区间/持续时长）对现场没信息量，
 * 按 (metric, kind) 覆盖成判据本身的含义；没覆盖到的回落到通用标签。
 */
const CRITERION_LABEL = {
  'gas_level|range': '泄漏上限 · 立即关阀',
  'gas_level|duration': '持续偏高预警',
  'hood_temp|tier': '罩温上限（分档）',
  'hood_temp|window': '10 分钟温升窗口',
  'sterilize_temp|range': '达标区间',
  'sterilize_temp|duration': '控温失效确认',
  'sterilize_temp|tier': '异常超温上限',
  'fridge_temp|range': '瞬时预警区间',
  'fridge_temp|duration': '持续超温确认',
  'freezer_temp|range': '瞬时预警区间',
  'freezer_temp|duration': '持续超温确认',
  'sample_temp|range': '瞬时预警区间',
  'sample_temp|duration': '持续超温确认',
  't|range': '环境温度区间（仅展示）',
  'flame_b|duration': '明火离人确认',
}

function criterionLabel(metric, kind) {
  return CRITERION_LABEL[`${metric}|${kind}`] || `${metricLabel(metric)} · ${KIND_LABEL[kind] || kind}`
}

function profileKey(row) {
  return row.profile == null ? 'null' : row.profile
}

/** 当前生效口径：演示环境跑 demo 阈值，生产跑 real（与端侧 dataset 选择同源）。 */
const activeDataset = computed(() => (demoEnabled.value ? 'demo' : 'real'))

/** 徽标高亮 = 这条规则此刻真的在参与判定。 */
function profileBadgeActive(key) {
  if (key === 'null') return false
  return ['demo', 'real'].includes(key)
    ? key === activeDataset.value
    : key === params.value?.profile
}

const ruleGroups = computed(() => {
  const buckets = new Map()
  for (const row of rows.value) {
    const key = DOMAIN_OF[row.metric] || 'misc'
    if (!buckets.has(key)) buckets.set(key, [])
    buckets.get(key).push(row)
  }
  return GROUP_META
    .filter((meta) => buckets.has(meta.key))
    .map((meta) => {
      const groupRows = buckets.get(meta.key)
      // 判据合并：同一 (metric, kind) 的规则共用一行，档位/口径是行内格子。
      // 每格仍然是一条独立规则（id/等级/启用都按规则算），保存逻辑不变。
      const critMap = new Map()
      for (const row of groupRows) {
        const key = `${row.metric}|${row.kind}`
        if (!critMap.has(key)) critMap.set(key, [])
        critMap.get(key).push(row)
      }
      const criteria = [...critMap.entries()].map(([key, list]) => {
        const [metric, kind] = key.split('|')
        list = list.slice().sort((a, b) =>
          PROFILE_ORDER.indexOf(profileKey(a)) - PROFILE_ORDER.indexOf(profileKey(b)))
        return {
          key,
          label: criterionLabel(metric, kind),
          metric,
          kind,
          rules: list,
          ids: list.map((row) => row.id).join('/'),
          unit: unitOf(metric),
        }
      })
      return {
        ...meta,
        rows: groupRows,
        criteria,
        profiles: [...new Set(groupRows.map(profileKey))],
        dirtyCount: groupRows.filter(isDirty).length,
        disabledCount: groupRows.filter((row) => !row.enabled).length,
        count: groupRows.length,
      }
    })
})

const criterionCount = computed(() =>
  ruleGroups.value.reduce((sum, group) => sum + group.criteria.length, 0))

/* ------------------------------------------------------------ 值班视角
 * 普通模式（值班/厨师长默认）：全局档位 Tab + 自然语言阈值 + 探头读数，只读。
 * 规则 id、metric 变量名、演示/真实口径、等级、启用开关一律不进这个视图——
 * 一线人员看到「演示」二字就会怀疑系统没生效，看到 hood_temp 会看不懂。
 * 改数值、调口径是维保动作，收进专家模式（param.write 权限才给入口）。
 */
const expertMode = ref((() => {
  try { return localStorage.getItem('kitchen.expert') === '1' } catch { return false }
})())
const canToggleExpert = computed(() => canParam.value)
const shownExpert = computed(() => expertMode.value && canParam.value)
function toggleExpert() {
  expertMode.value = !expertMode.value
  try { localStorage.setItem('kitchen.expert', expertMode.value ? '1' : '0') } catch { /* 沙箱环境允许不持久化 */ }
}

const TIER_KEYS = ['business', 'prep', 'closed']
const TIER_TABS = [
  { key: 'business', label: '营业模式', hint: '宽 · 高峰不打断出餐' },
  { key: 'prep', label: '备餐模式', hint: '严 · 灶上仍有人' },
  { key: 'closed', label: '收档模式', hint: '更严 · 无人值守' },
]
function tierLabel(key) {
  return TIER_TABS.find((tab) => tab.key === key)?.label || key
}

const viewTier = ref('')
const effectiveTier = computed(() => {
  const profile = params.value?.profile
  return TIER_KEYS.includes(profile) ? profile : 'business'
})
const viewedTier = computed(() =>
  (TIER_KEYS.includes(viewTier.value) ? viewTier.value : effectiveTier.value))

/** 探头读数按 metric 索引（overview.telemetry 本来就是 id → 读数 的字典）。 */
const telemetryMap = computed(() => live.overview?.telemetry || {})

/** 读数用的单位：meta 里像「0~1」这种量纲说明不是单位，拼在数值后会造成
 *  「当前 0.780~1」的误读——含 ~ 的一律不拼，句式里已经带量纲语境。 */
function displayUnit(metric) {
  const unit = unitOf(metric)
  return unit && !unit.includes('~') ? ` ${unit}` : ''
}

function selectTier(key) {
  viewTier.value = key
  // 诚实的预警：切 Tab 先是「查看该档参数」；真正动手要走下方「切换到此档」
  // 的预检 + 二次确认流程。但「如果切到这一档，当前读数会怎样」必须提前说，
  // 不让收紧悄悄发生。
  const warnings = []
  for (const row of rows.value) {
    if (row.profile !== key || !row.enabled) continue
    const reading = telemetryMap.value[row.metric]
    const v = reading?.v
    if (v == null || reading.stale) continue
    if (row.kind !== 'range' && row.upper_bound != null && v >= row.upper_bound) {
      warnings.push(`${metricLabel(row.metric)}当前 ${v}${displayUnit(row.metric)}，已超该档上限 ${row.upper_bound}${displayUnit(row.metric)}`)
    }
  }
  if (warnings.length) {
    toastWarn(`${tierLabel(key)}：${warnings.join('；')}——切到该档时保护将立即联动`)
  }
}

/* ---------------------------------------------------------- 档位真切换
 * 四道保险（对应 POST /api/profile）：
 * 1. 前置预检：先 dry_run 问服务端「切过去哪些判据会立即越界」，结果不回来
 *    确认按钮不放行——不让用户在不知情时「引爆」系统；
 * 2. 权限 + 二次确认：入口只在 param.write 角色下渲染，且必须过确认框；
 * 3. 失败回滚：确认后才动 Tab，接口失败时查看档位退回生效档位并红色播报，
 *    UI 状态永远跟引擎走，不允许「前端收档、后端营业」的错位；
 * 4. 结果播报：Toast 是「动作 + 后果」双播报（切到哪 + 谁越限 + 联动了什么），
 *    不许只说「切换成功」。
 */
const pendingTier = ref(null)
const tierCheck = ref(null)
const tierCheckBusy = ref(false)

const manualProfile = computed(() => params.value?.manual_profile || null)

const switchDesc = computed(() => {
  if (!pendingTier.value) return ''
  return `确认将系统从「${tierLabel(effectiveTier.value)}」切换为「${tierLabel(pendingTier.value.key)}」？`
})

const switchWarning = computed(() => {
  if (!pendingTier.value) return ''
  const check = tierCheck.value
  if (tierCheckBusy.value || !check) return '预检结果未就绪，请等待或取消后重试。'
  if (check.would_fire?.length) {
    return '当前有读数已超过该档阈值：切换后保护立即联动（排风/关阀/报警），请先确认现场可接受。'
  }
  return ''
})

async function askSwitchTier(key) {
  if (!canParam.value || busy.value) return
  pendingTier.value = { key }
  tierCheck.value = null
  tierCheckBusy.value = true
  const token = actionScope.begin()
  try {
    tierCheck.value = await api.post('/api/profile', { profile: key, dry_run: true })
  } catch (err) {
    if (!actionScope.isCurrent(token)) return
    toastError(err, '切换预检失败，未做任何修改')
    pendingTier.value = null
  } finally {
    if (actionScope.isCurrent(token)) tierCheckBusy.value = false
  }
}

function tierFireText(row) {
  const label = metricLabel(row.metric)
  const unit = displayUnit(row.metric)
  const below = row.lower_bound != null && row.value < row.lower_bound
  const bound = `${below ? '下限' : '上限'} ${below ? row.lower_bound : row.upper_bound}${unit}`
  const sustain = row.duration_sec ? `（需持续 ${row.duration_sec} 秒才确认）` : ''
  return `${label} 当前 ${row.value}${unit}，超该档${bound}${sustain}`
}

async function runSwitchTier() {
  const target = pendingTier.value
  if (!target || busy.value || tierCheckBusy.value) return
  busy.value = 'profile'
  const token = actionScope.begin()
  try {
    const data = await api.post('/api/profile', { profile: target.key })
    if (!actionScope.isCurrent(token)) return
    // 本地立即更新生效档位，不等 400ms 合并刷新——现场要看到「切过去就生效」
    if (params.value) {
      params.value = {
        ...params.value,
        profile: data.profile,
        manual_profile: data.manual ? data.profile : null,
        schedule_profile: data.schedule_profile,
      }
    }
    pendingTier.value = null
    tierCheck.value = null
    const label = tierLabel(target.key)
    if (data.fired?.length) {
      const metrics = [...new Set(data.fired.map((row) => metricLabel(row.metric)))]
      const acts = [...new Set((data.actions || []).map(actionLabel))]
      toastWarn(`已切换至 [${label}]；${metrics.join('、')}越限，已联动：${acts.join('、') || '无硬件动作'}`)
    } else {
      toastOk(`已切换至 [${label}]，全部判据已按新档位生效`)
    }
    try {
      await Promise.all([refresh({ silent: true }), loadAudit()])
    } catch {
      /* 档位已生效，后台刷新失败不阻塞主流程 */
    }
  } catch (err) {
    if (!actionScope.isCurrent(token)) return
    // 保险三：失败回滚。查看档位退回生效档位，保证 Tab 与引擎一致
    toastError(err, `切换至 [${tierLabel(target.key)}] 失败，系统保持原档位`)
    viewTier.value = effectiveTier.value
    pendingTier.value = null
    tierCheck.value = null
    try { await refresh({ silent: true }) } catch { /* 忽略 */ }
  } finally {
    if (actionScope.isCurrent(token)) busy.value = ''
  }
}

async function restoreAuto() {
  if (busy.value || !canParam.value) return
  busy.value = 'profile'
  const token = actionScope.begin()
  try {
    const data = await api.post('/api/profile', { profile: 'auto' })
    if (!actionScope.isCurrent(token)) return
    if (params.value) {
      params.value = {
        ...params.value,
        profile: data.profile,
        manual_profile: null,
        schedule_profile: data.schedule_profile,
      }
    }
    toastOk(`已交还排班自动，当前档位 [${tierLabel(data.profile)}]`)
    try {
      await Promise.all([refresh({ silent: true }), loadAudit()])
    } catch { /* 忽略 */ }
  } catch (err) {
    if (!actionScope.isCurrent(token)) return
    toastError(err, '恢复排班自动失败，档位保持人工接管')
    try { await refresh({ silent: true }) } catch { /* 忽略 */ }
  } finally {
    if (actionScope.isCurrent(token)) busy.value = ''
  }
}

/** 值班视图取哪条规则：档位判据随查看档位，口径判据随当前生效口径，全档位直接用。 */
function ruleForView(criteria) {
  return criteria.rules.find((row) => {
    const key = profileKey(row)
    if (key === 'null') return true
    if (TIER_KEYS.includes(key)) return key === viewedTier.value
    return key === activeDataset.value
  }) || criteria.rules[0]
}

/** 系统此刻真正在用的规则（结论标题用——不随查看档位变化）。 */
function effectiveRule(criteria) {
  const profile = params.value?.profile
  return criteria.rules.find((row) => {
    const key = profileKey(row)
    if (key === 'null') return true
    if (TIER_KEYS.includes(key)) return key === profile
    return key === activeDataset.value
  }) || criteria.rules[0]
}

/** 读数对阈值的状态：range 出区间即异常，其余按上限比例分级。 */
function readingTone(rule, v) {
  if (v == null) return 'plain'
  if (rule.kind === 'range') {
    if (rule.lower_bound != null && v < rule.lower_bound) return 'warn'
    if (rule.upper_bound != null && v > rule.upper_bound) return 'warn'
    return 'ok'
  }
  if (rule.upper_bound != null && v >= rule.upper_bound) return 'danger'
  if (rule.upper_bound != null && rule.upper_bound > 0 && v >= rule.upper_bound * 0.85) return 'warn'
  return 'ok'
}

/**
 * 自然语言句式（方案二）：条件与动作拆开，数值嵌在句子里。
 * 动作语义来自 kitchen_rules.json 的固定配置（营业档只预警、收档开清理工单
 * 等），前端只做忠实转述，不发明行为。
 */
const OPERATOR_SENTENCE = {
  'gas_level|range': (r) => ({
    cond: ['燃气浓度达到 ', { v: r.upper_bound }, ' %LEL'],
    act: '立即关阀 · 开排风 · 声光报警',
  }),
  'gas_level|duration': (r) => ({
    cond: ['燃气浓度高于 ', { v: r.upper_bound }, ' 持续 ', { v: r.duration_sec }, ' 秒'],
    act: '只发语音预警，不动阀',
  }),
  'hood_temp|tier': (r) => ({
    cond: ['罩温超过 ', { v: r.upper_bound }, ' ℃'],
    act: r.level === 1 ? '只发语音预警（不打断出餐）' : '联动排风 · 关燃气阀',
  }),
  'hood_temp|window': (r) => ({
    cond: [Math.round(r.window_sec / 60) + ' 分钟内温升超过 ', { v: r.upper_bound }, ' ℃'],
    act: '联动排风',
  }),
  'sterilize_temp|range': (r) => ({
    cond: ['柜温保持 ', { v: r.lower_bound }, '~', { v: r.upper_bound }, ' ℃'],
    act: '区间内为消毒达标',
  }),
  'sterilize_temp|duration': (r) => ({
    cond: ['柜温高于 ', { v: r.upper_bound }, ' ℃ 持续 ', { v: r.duration_sec }, ' 秒'],
    act: '控温失效报警',
  }),
  'sterilize_temp|tier': (r) => ({
    cond: ['柜温超过 ', { v: r.upper_bound }, ' ℃'],
    act: '立即报警',
  }),
  'fridge_temp|range': (r) => ({
    cond: ['冷藏柜温度超出 ', { v: r.lower_bound }, '~', { v: r.upper_bound }, ' ℃（瞬时越界）'],
    act: '只发语音预警',
  }),
  'fridge_temp|duration': (r) => ({
    cond: ['冷藏柜高于 ', { v: r.upper_bound }, ' ℃ 持续 ', { v: r.duration_sec }, ' 秒'],
    act: '声光报警 · 开冷链工单',
  }),
  'freezer_temp|range': (r) => ({
    cond: ['冷冻柜温度超出 ', { v: r.lower_bound }, '~', { v: r.upper_bound }, ' ℃（瞬时越界）'],
    act: '只发语音预警',
  }),
  'freezer_temp|duration': (r) => ({
    cond: ['冷冻柜高于 ', { v: r.upper_bound }, ' ℃ 持续 ', { v: r.duration_sec }, ' 秒'],
    act: '声光报警 · 开冷链工单',
  }),
  'sample_temp|range': (r) => ({
    cond: ['留样柜温度超出 ', { v: r.lower_bound }, '~', { v: r.upper_bound }, ' ℃（瞬时越界）'],
    act: '只发语音预警',
  }),
  'sample_temp|duration': (r) => ({
    cond: ['留样柜高于 ', { v: r.upper_bound }, ' ℃ 持续 ', { v: r.duration_sec }, ' 秒'],
    act: '声光报警',
  }),
  't|range': (r) => ({
    cond: ['环境温度超出 ', { v: r.lower_bound }, '~', { v: r.upper_bound }, ' ℃'],
    act: '开排风（仅提示，不算报警）',
  }),
  'flame_b|duration': (r) => ({
    cond: ['灶上有明火且无人持续 ', { v: r.duration_sec }, ' 秒'],
    act: '关阀 · 断工位电 · 声光报警',
  }),
}

/** 值班视图的每一行：条件 + 动作 + 探头当前读数。 */
const operatorLines = computed(() => {
  const out = {}
  for (const group of ruleGroups.value) {
    for (const crit of group.criteria) {
      const rule = ruleForView(crit)
      const sentence = OPERATOR_SENTENCE[`${crit.metric}|${crit.kind}`]
      if (!rule || !sentence) continue
      const { cond, act } = sentence(rule)
      const reading = telemetryMap.value[crit.metric]
      const v = reading?.v
      const unit = displayUnit(crit.metric)
      const tone = rule.enabled === false ? 'plain' : readingTone(rule, v)
      const now = v == null
        ? '探头无数据'
        : (reading.stale ? `${v}${unit}（数据过期）` : `当前 ${v}${unit}`)
      out[crit.key] = { cond, act, tone, now, off: rule.enabled === false }
    }
  }
  return out
})

/* ------------------------------------------------------------ 专家视图骨架
 * 调试面板不是另一张表，它是值班视角加上编辑态：
 * - 档位是主筛选（顶部切换器，不再是横向并排格子），判据行是主单元；
 * - 判据名（critDisplayName）、分组（ruleGroups）、动作文案（OPERATOR_SENTENCE）
 *   全部与值班视角同源同文案，不另起名字；
 * - 「对比所有档位」降为只读对照的附加能力，点击格子跳回按档位编辑。
 */
const expertLayout = ref('tier') // 'tier' 按档位编辑（默认） | 'compare' 对比所有档位
const editTier = ref('')
const highlightCrit = ref('')
let highlightTimer = null

const editingTier = computed(() =>
  TIER_KEYS.includes(editTier.value) ? editTier.value : viewedTier.value)

const guardCount = Object.keys(GUARD_LABEL).length

/** 按档位编辑视图展示的规则：该档位 + 部署口径（演示/真实）+ 全档位。 */
function rulesForEdit(criteria) {
  return criteria.rules.filter((row) => {
    const key = profileKey(row)
    if (key === 'null') return true
    if (TIER_KEYS.includes(key)) return key === editingTier.value
    return key === activeDataset.value
  })
}

/** 判据名与值班视角同源：criterionLabel 去掉括号注记（两边不许一个叫法）。 */
function critDisplayName(crit) {
  return criterionLabel(crit.metric, crit.kind).replace(/（分档）|（仅展示）/g, '')
}

/** 比较符由判据类型决定（后端规则模型没有独立比较符字段），如实展示不可改。 */
const KIND_COMPARATOR = {
  range: '介于',
  duration: '≥',
  window: '窗口内温升 >',
  tier: '>',
}

/** 保存前本地校验（即时反馈；服务端 PUT /api/params 仍有权威校验兜底）。 */
function validateRule(rule) {
  if (rule.enabled === false || Number(rule.enabled) === 0) {
    return { ok: true, text: '已停用，不参与判定' }
  }
  if (showsField(rule, 'lower_bound') && rule.lower_bound == null) return { ok: false, text: '下限缺失' }
  if (showsField(rule, 'upper_bound') && rule.upper_bound == null) return { ok: false, text: '上限缺失' }
  if (rule.kind === 'range' && rule.lower_bound != null && rule.upper_bound != null
      && Number(rule.lower_bound) >= Number(rule.upper_bound)) {
    return { ok: false, text: '下限须小于上限' }
  }
  if (rule.duration_sec != null && Number(rule.duration_sec) < 0) return { ok: false, text: '持续时间不能为负' }
  if (rule.window_sec != null && Number(rule.window_sec) <= 0) return { ok: false, text: '时间窗须大于 0' }
  return { ok: true, text: '校验通过' }
}

/** 卡片级校验：任一规则不通过即整卡告警（校验状态与值班视角同源读数并排）。 */
function critValidate(crit) {
  for (const rule of rulesForEdit(crit)) {
    const res = validateRule(rule)
    if (!res.ok) return res
  }
  return { ok: true, text: '校验通过' }
}

/** 动作文案按「正在编辑的档位」取——level 不同动作不同（如营业档罩温只预警）。 */
function critAct(crit) {
  const rules = rulesForEdit(crit)
  const rule = rules.find((row) => TIER_KEYS.includes(profileKey(row))) || rules[0]
  const sentence = OPERATOR_SENTENCE[`${crit.metric}|${crit.kind}`]
  if (!rule || !sentence) return operatorLines.value[crit.key]?.act || '—'
  return sentence(rule).act
}

/** 当前读数与值班视角同源（telemetryMap），状态色按正在编辑档位的规则算。 */
function critReading(crit) {
  const rules = rulesForEdit(crit)
  const rule = rules.find((row) => TIER_KEYS.includes(profileKey(row))) || rules[0] || ruleForView(crit)
  const reading = telemetryMap.value[crit.metric]
  const v = reading?.v
  const unit = displayUnit(crit.metric)
  const tone = rule && rule.enabled !== false && Number(rule.enabled) !== 0
    ? readingTone(rule, v)
    : 'plain'
  const now = v == null
    ? '探头无数据'
    : (reading.stale ? `${v}${unit}（数据过期）` : `当前 ${v}${unit}`)
  return { now, tone }
}

/** 从值班视角/对比视图带上下文进入：定位到该档位 + 该判据 + 高亮滚动。 */
function enterExpertFor(critKey, tier) {
  expertLayout.value = 'tier'
  if (TIER_KEYS.includes(tier)) editTier.value = tier
  else if (!TIER_KEYS.includes(editTier.value)) editTier.value = viewedTier.value
  highlightCrit.value = critKey
  expandedGroups.value.add(DOMAIN_OF[critKey.split('|')[0]] || 'misc')
  if (!shownExpert.value) toggleExpert()
  nextTick(() => {
    const el = document.querySelector(`[data-crit="${CSS.escape(critKey)}"]`)
    el?.scrollIntoView({ block: 'center', behavior: 'smooth' })
    clearTimeout(highlightTimer)
    highlightTimer = setTimeout(() => { highlightCrit.value = '' }, 6000)
  })
}

/** 顶栏「专家模式」按钮：带上值班视角正在看的档位，不让上下文断掉。 */
function openExpert() {
  editTier.value = viewedTier.value
  toggleExpert()
}

/* ------------------------------------------------ 保存 diff（值班视角语言） */
const FIELD_META = {
  lower_bound: { label: '下限', none: '—' },
  upper_bound: { label: '阈值', none: '—' },
  duration_sec: { label: '持续时间', fmt: (v) => `${v} 秒`, none: '—' },
  window_sec: { label: '时间窗', fmt: (v) => `${v} 秒`, none: '—' },
  level: { label: '级别', fmt: (v) => `L${v}` },
  enabled: { label: '启停', fmt: (v) => (Number(v) === 1 ? '启用' : '停用') },
}

function fmtVal(rule, field, value) {
  const item = FIELD_META[field]
  if (value == null || value === '') return item.none || '—'
  if (field === 'lower_bound' || field === 'upper_bound') {
    return `${value}${displayUnit(rule.metric) || ''}`
  }
  return item.fmt ? item.fmt(value) : String(value)
}

/** 保存前 diff：「收档模式 · 罩温上限 · 阈值 200 → 190 ℃」，不写「#7 第2列」。 */
const pendingDiffs = computed(() => dirtyRows.value.map((row) => {
  const origin = baseline[String(row.id)] || {}
  const changes = EDIT_FIELDS
    .filter((field) => norm(row[field]) !== norm(origin[field]))
    .map((field) => `${FIELD_META[field].label} ${fmtVal(origin, field, origin[field])} → ${fmtVal(row, field, row[field])}`)
  const key = profileKey(row)
  return {
    id: row.id,
    critKey: `${row.metric}|${row.kind}`,
    text: `${TIER_KEYS.includes(key) ? tierLabel(key) : PROFILE_BADGE[key] || key} · `
      + `${critDisplayName(row)} · ${changes.join('，')}`,
  }
}))

/** 保存成功后的值班视角反馈：critKey → diff 摘要（与 pendingDiffs 同一份语言）。 */
const recentUpdates = ref({})

/** 对比视图的只读格子文案。 */
function ruleSummary(rule) {
  const u = unitOf(rule.metric)
  const parts = []
  if (rule.kind === 'range') {
    parts.push(`${rule.lower_bound ?? '—'} ~ ${rule.upper_bound ?? '—'}${u}`)
  } else {
    if (rule.upper_bound != null) parts.push(`${KIND_COMPARATOR[rule.kind] || '≥'} ${rule.upper_bound}${u}`)
    if (rule.duration_sec != null) parts.push(`持续 ${rule.duration_sec} 秒`)
    if (rule.window_sec != null) parts.push(`窗口 ${rule.window_sec} 秒`)
  }
  return parts.join(' · ') || '—'
}

/** 分组结论标题（方案三）：「冷链 · 正常运行」而不是「6 项 / 12 条」。
 *  结论永远描述系统此刻的状态——按生效档位算，不随查看的 Tab 变。 */
const domainStatuses = computed(() => {
  const out = {}
  for (const group of ruleGroups.value) {
    let worst = { tone: 'ok', text: '正常运行' }
    let hasData = false
    for (const crit of group.criteria) {
      const rule = effectiveRule(crit)
      if (!rule?.enabled) continue
      const v = telemetryMap.value[crit.metric]?.v
      if (v == null) continue
      hasData = true
      const tone = readingTone(rule, v)
      const label = metricLabel(crit.metric)
      if (tone === 'danger') worst = { tone: 'danger', text: `${label}超限` }
      else if (tone === 'warn' && worst.tone === 'ok') {
        worst = { tone: 'warn', text: crit.kind === 'range' ? `${label}不在达标区间` : `${label}接近上限` }
      }
    }
    out[group.key] = hasData ? worst : { tone: 'plain', text: '探头无数据' }
  }
  return out
})

/** 折叠状态：默认展开燃气联锁（安全关键）与当前档位所在的组；
 *  有未保存改动的组强制自动展开——脏行永远不许藏在折叠后面。
 *  两个 watch 注册在本文件末尾既有 watch 之后：合约测试按注册顺序
 *  索引 watchers[N]，插入中间会顶掉既有索引。 */
const expandedGroups = ref(new Set())
let groupsInitialized = false

function toggleGroup(key) {
  const next = new Set(expandedGroups.value)
  if (next.has(key)) next.delete(key)
  else next.add(key)
  expandedGroups.value = next
}

async function saveParams() {
  if (busy.value) return
  const submittedRows = dirtyRows.value.map((row) => ({ ...row }))
  // 保存前快照 diff（mergeParams 会重置 baseline，事后算不出「改了什么」）
  const diffs = pendingDiffs.value.map((row) => ({ ...row }))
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
    // 值班视角的「已更新」标记：保存成功的判据行带 diff 摘要，不让人回忆改了什么
    const updates = {}
    for (const diff of diffs) updates[diff.critKey] = { text: diff.text, at: Date.now() }
    recentUpdates.value = updates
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
    // 断网时后端不做网络 IO（replay=null 是 offline.flush 的契约返回）：
    // 如实提示被拒，绝不弹「补传完成」——按钮断网时已禁用，这里是双保险。
    if (data.online === false || data.replay == null) {
      toastWarn(`断网中，补传被拒：队列保持 ${data.queued} 条，恢复联网后自动补传`)
    } else {
      toastOk(`补传完成：补 ${fmtInt(data.replay?.accepted ?? 0)} 条（重复 ${data.replay?.duplicates ?? 0} 条已去重），队列剩 ${fmtInt(data.queued)} 条`)
    }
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
// ---- 阈值分组折叠（见「分组」一节）：放在既有 watch 之后注册，理由见上 ----
watch(ruleGroups, (groups) => {
  if (!groups.length || groupsInitialized) return
  groupsInitialized = true
  expandedGroups.value.add('gas')
  for (const group of groups) {
    if (group.profiles.includes(params.value?.profile)) expandedGroups.value.add(group.key)
  }
})
watch(() => dirtyRows.value.map((row) => row.id).join(','), (ids) => {
  if (!ids) return
  for (const row of dirtyRows.value) expandedGroups.value.add(DOMAIN_OF[row.metric] || 'misc')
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
    <!-- ------------------------------------ 演示隔离横幅（隔离层，常驻） -->
    <div v-if="demoEnabled" class="demo-banner" role="status">
      <Icon name="alert" :size="14" />
      <strong>演示模式</strong>
      <span class="tiny">
        虚拟时钟 ×{{ params?.demo_map?.time_scale ?? 1 }} · demo 口径阈值生效中 ·
        真实部署口径未被触达（加速 / 断网 / 注入只作用于演示层）
      </span>
    </div>

    <!-- ---------------------------------------------------------- 三通道 -->
    <section class="panel">
      <div class="panel-head">
        <div>
          <div class="panel-title">三通道远程控制</div>
          <div class="panel-sub">
            动作先经互锁层裁决再下发；恢复类动作需人工确认，CH3 另需双通道复核
          </div>
        </div>
        <span class="row">
          <CredibilityDot />
          <span class="tag" :class="online ? 'ok' : 'danger'">
            <span class="dot" :class="{ pulse: !online }"></span>
            {{ online ? '联网' : '断网（本地保护仍生效）' }}
          </span>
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

    <!-- --------------------------------- 演示加速 / 网络（仅专家模式） -->
    <details v-if="shownExpert" class="advanced">
      <summary>演示加速与网络模拟（高级）</summary>
      <p class="tiny dim layer-intro">
        演示层与生产层共享同一套判定引擎，只替换输入侧——加速、断网、注入都不改判定逻辑与阈值常数。
        四层能力与边界：
      </p>
      <table aria-label="表格：演示四层能力与边界" class="table cards layer-table">
        <thead>
          <tr><th scope="col">层</th><th scope="col">能力</th><th scope="col">演示边界</th></tr>
        </thead>
        <tbody>
          <tr>
            <td data-label="层">数据</td>
            <td data-label="能力">预置场景注入（见下方「模拟报警演示」）：注入帧带 demo 标记进事件流与审计，事后可辨</td>
            <td data-label="边界">现场有替代探头时走量纲映射（y=ax+b），判定阈值与逻辑不碰</td>
          </tr>
          <tr>
            <td data-label="层">时间</td>
            <td data-label="能力">虚拟时钟 ×N：加速因子在服务端缩放持续 / 窗口，判定引擎只消费缩放后的时间</td>
            <td data-label="边界">只压缩时间轴，判定语义零漂移；×1 与 ×60 对引擎透明</td>
          </tr>
          <tr>
            <td data-label="层">网络</td>
            <td data-label="能力">断网损伤 + 本地队列落盘 + 恢复补传（按 device_id + seq 去重）</td>
            <td data-label="边界">保护没停、数据没丢是两件事：端侧保护继续执行；传输层损伤（tc-netem）属部署层可选</td>
          </tr>
          <tr>
            <td data-label="层">隔离</td>
            <td data-label="能力">demo gate：加速 / 断网 / 注入只作用于演示口径；页面顶部演示横幅常驻</td>
            <td data-label="边界">生产部署下注入接口默认拒绝写入；生产阈值未被触达</td>
          </tr>
        </tbody>
      </table>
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
              :disabled="!!busy || !canParam || !online"
              :title="online ? '立即补传本地队列' : '断网中无法上传——恢复联网后自动补传'"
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

    <!-- ----------------------------- 演示值 ↔ 真实值（仅专家模式） -->
    <details v-if="shownExpert && demoEnabled && params?.demo_map" class="panel secondary">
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
          <div v-if="shownExpert" class="panel-sub">
            来源 {{ params?.source }} · 版本 v{{ params?.version }} · 当前档位 {{ params?.profile }}
            · 调试面板 = 值班视角 + 编辑态：档位为主筛选、判据行为主单元，判据名 / 分组 / 动作同文案
            <span v-if="params?.degraded" class="tag danger">配置降级</span>
          </div>
          <div v-else class="panel-sub">
            按班次档位查看生效阈值与探头读数；数值修改在专家模式
          </div>
        </div>
        <div class="row">
          <template v-if="shownExpert">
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
          </template>
          <button v-if="canToggleExpert" type="button" class="btn" :class="shownExpert ? 'ghost sm' : 'sm'"
                  @click="openExpert">
            {{ shownExpert ? '返回值班视角' : '专家模式' }}
          </button>
        </div>
      </div>

      <div class="panel-body">
        <!-- ================================ 值班视角（默认，只读） -->
        <div v-if="!shownExpert" class="operator-console">
          <div class="tier-switch" role="tablist" aria-label="按班次档位查看阈值">
            <button v-for="tab in TIER_TABS" :key="tab.key" type="button" role="tab"
                    class="tier-tab" :class="{ on: viewedTier === tab.key }"
                    :aria-selected="viewedTier === tab.key ? 'true' : 'false'"
                    @click="selectTier(tab.key)">
              <b>{{ tab.label }}</b>
              <span class="tiny muted">{{ tab.hint }}</span>
              <em v-if="effectiveTier === tab.key" class="tag"
                  :class="manualProfile ? 'warn' : 'ok'">
                {{ manualProfile ? '人工接管' : '当前生效' }}
              </em>
            </button>
          </div>

          <div class="tier-meta">
            <p class="tiny dim">
              系统现在是「{{ tierLabel(effectiveTier) }}」<template v-if="manualProfile">（人工接管中；排班本档为「{{ tierLabel(params?.schedule_profile || effectiveTier) }}」）</template>，下方展示「{{ tierLabel(viewedTier) }}」的阈值与探头实时读数。
              <template v-if="canParam">读数确认无异常后可一键切换档位（服务端预检 + 二次确认 + 审计留痕）。</template>
              <template v-else>档位切换由值班长 / 管理员执行。</template>
            </p>
            <span class="spacer"></span>
            <button v-if="canParam && viewedTier !== effectiveTier" type="button"
                    class="btn sm" :disabled="!!busy"
                    @click="askSwitchTier(viewedTier)">
              切换到此档（{{ tierLabel(viewedTier) }}）
            </button>
            <button v-if="canParam && manualProfile" type="button"
                    class="btn ghost sm" :disabled="!!busy"
                    @click="restoreAuto">
              恢复排班自动
            </button>
          </div>

          <section v-for="group in ruleGroups" :key="group.key" class="op-group"
                   :class="`tone-${domainStatuses[group.key]?.tone || 'plain'}`">
            <header class="op-group-head">
              <h3>{{ group.label }}</h3>
              <span class="tag" :class="domainStatuses[group.key]?.tone || 'plain'">
                {{ domainStatuses[group.key]?.text }}
              </span>
            </header>
            <div v-for="crit in group.criteria" :key="crit.key" class="op-line"
                 :class="{ off: operatorLines[crit.key]?.off }">
              <span class="op-cond">
                <span class="op-name tiny dim">{{ critDisplayName(crit) }}</span>
                <template v-for="(part, i) in operatorLines[crit.key]?.cond || []" :key="i">
                  <b v-if="typeof part === 'object'" class="mono">{{ part.v }}</b>
                  <template v-else>{{ part }}</template>
                </template>
              </span>
              <span class="op-act tiny"><Icon name="shield" :size="12" /> {{ operatorLines[crit.key]?.act }}</span>
              <span class="op-now mono" :class="operatorLines[crit.key]?.tone">{{ operatorLines[crit.key]?.now }}</span>
              <span v-if="canParam" class="op-edit">
                <button type="button" class="btn ghost sm"
                        :aria-label="`编辑判据：${critDisplayName(crit)}`"
                        @click="enterExpertFor(crit.key, viewedTier)">
                  编辑此判据
                </button>
              </span>
              <div v-if="recentUpdates[crit.key]" class="op-updated tiny">
                <span class="tag ok">已更新</span> {{ recentUpdates[crit.key].text }}
              </div>
            </div>
          </section>
        </div>

        <!-- ============ 专家模式：调试面板 = 值班视角 + 编辑态 ============ -->
        <template v-else>
          <p v-if="!canParam" class="tiny warn-text">当前角色只读，无法修改阈值。</p>

          <div class="expert-bar">
            <div class="layout-switch" role="tablist" aria-label="调试面板视图">
              <button type="button" class="btn sm" :class="expertLayout === 'tier' ? 'primary' : 'ghost'"
                      :aria-selected="expertLayout === 'tier' ? 'true' : 'false'"
                      @click="expertLayout = 'tier'">按档位编辑</button>
              <button type="button" class="btn sm" :class="expertLayout === 'compare' ? 'primary' : 'ghost'"
                      :aria-selected="expertLayout === 'compare' ? 'true' : 'false'"
                      @click="expertLayout = 'compare'">对比所有档位</button>
            </div>
            <span class="spacer"></span>
            <span v-if="dirtyRows.length" class="tag warn">{{ dirtyRows.length }} 项未保存改动</span>
            <span class="tiny dim">只读保护项 {{ guardCount }} 项（代码内锁定）</span>
          </div>

          <!-- ============ 按档位编辑（默认）：档位是主筛选，判据行是主单元 ============ -->
          <div v-if="expertLayout === 'tier'" class="operator-console">
            <div class="tier-switch" role="tablist" aria-label="选择正在编辑的档位">
              <button v-for="tab in TIER_TABS" :key="tab.key" type="button" role="tab"
                      class="tier-tab" :class="{ on: editingTier === tab.key }"
                      :aria-selected="editingTier === tab.key ? 'true' : 'false'"
                      @click="editTier = tab.key">
                <b>{{ tab.label }}</b>
                <span class="tiny muted">{{ tab.hint }}</span>
                <em v-if="effectiveTier === tab.key" class="tag ok">当前生效</em>
                <em v-else-if="editingTier === tab.key" class="tag warn">正在编辑（非当前生效）</em>
              </button>
            </div>
            <p class="tiny dim">
              正在编辑「{{ tierLabel(editingTier) }}」<template v-if="editingTier !== effectiveTier">（非当前生效档；保存后须切到该档才参与判定）</template>。
              分组、判据名、动作文案与值班视角逐字一致，只多编辑能力与原始字段。
            </p>

            <section v-for="group in ruleGroups" :key="group.key" class="op-group">
              <header class="op-group-head">
                <h3>{{ group.label }}</h3>
                <span class="tiny muted">{{ group.hint }}</span>
                <span class="spacer"></span>
                <span v-if="group.dirtyCount" class="tag warn">{{ group.dirtyCount }} 处待保存</span>
              </header>
              <div v-for="crit in group.criteria" :key="crit.key" class="crit-card"
                   :class="{ highlight: highlightCrit === crit.key, off: !rulesForEdit(crit).some((r) => Number(r.enabled) !== 0) }"
                   :data-crit="crit.key">
                <div class="crit-head">
                  <strong>{{ critDisplayName(crit) }}</strong>
                  <span class="tiny dim mono">{{ crit.metric }}<span v-if="crit.unit"> · {{ crit.unit }}</span></span>
                  <span class="spacer"></span>
                  <span class="tag" :class="critValidate(crit).ok ? 'ok' : 'danger'">
                    {{ critValidate(crit).ok ? '✅ 校验通过' : `⚠ ${critValidate(crit).text}` }}
                  </span>
                </div>
                <!-- 规则行：档位徽标 + 单条规则 ID（不跨档位斜杠并排）+ 条件拆解 -->
                <div v-for="rule in rulesForEdit(crit)" :key="rule.id" class="rule-edit"
                     :class="{ dirty: isDirty(rule), off: !rule.enabled }">
                  <span class="badge mono" :class="{ active: profileBadgeActive(profileKey(rule)) }">{{ PROFILE_BADGE[profileKey(rule)] }}</span>
                  <span class="rid mono tiny dim">#{{ rule.id }}</span>
                  <span class="cond-parts">
                    <template v-if="rule.kind === 'range'">
                      <span class="cmp">{{ KIND_COMPARATOR.range }}</span>
                      <input v-if="showsField(rule, 'lower_bound')" v-model.number="rule.lower_bound" type="number" step="0.1"
                             class="input xs" :aria-label="`规则 ${rule.id} 下限`" :disabled="draftLocked || !canParam" />
                      <span class="dim">~</span>
                      <input v-if="showsField(rule, 'upper_bound')" v-model.number="rule.upper_bound" type="number" step="0.1"
                             class="input xs" :aria-label="`规则 ${rule.id} 上限`" :disabled="draftLocked || !canParam" />
                    </template>
                    <template v-else>
                      <span class="cmp">{{ KIND_COMPARATOR[rule.kind] || '≥' }}</span>
                      <input v-if="showsField(rule, 'upper_bound')" v-model.number="rule.upper_bound" type="number" step="0.1"
                             class="input xs" :aria-label="`规则 ${rule.id} 上限`" :disabled="draftLocked || !canParam" />
                      <template v-if="showsField(rule, 'duration_sec')">
                        <span class="dim">持续</span>
                        <input v-model.number="rule.duration_sec" type="number" step="1"
                               class="input xs short" :aria-label="`规则 ${rule.id} 持续时间`" :disabled="draftLocked || !canParam" />
                        <span class="dim">秒</span>
                      </template>
                      <template v-if="showsField(rule, 'window_sec')">
                        <span class="dim">窗口</span>
                        <input v-model.number="rule.window_sec" type="number" step="1"
                               class="input xs short" :aria-label="`规则 ${rule.id} 时间窗`" :disabled="draftLocked || !canParam" />
                        <span class="dim">秒</span>
                      </template>
                    </template>
                    <span class="dim">级别</span>
                    <select v-model.number="rule.level" class="input xs lv" :aria-label="`规则 ${rule.id} 级别`" :disabled="draftLocked || !canParam">
                      <option :value="0">0</option>
                      <option :value="1">1</option>
                      <option :value="2">2</option>
                      <option :value="3">3</option>
                    </select>
                    <!-- 配置里 enabled 是 0/1（不是 true/false）：用 true-value 保住类型 -->
                    <label class="checkbox-control" :title="rule.enabled ? '已启用，点击停用' : '已停用，点击启用'">
                      <input v-model="rule.enabled" type="checkbox" :true-value="1" :false-value="0"
                             :aria-label="`启用规则 ${rule.id}`" :disabled="draftLocked || !canParam" />
                    </label>
                  </span>
                </div>
                <div class="crit-act tiny">
                  <Icon name="shield" :size="12" /> 动作：{{ critAct(crit) }}（与值班视角同文案，只读）
                </div>
                <div class="crit-reading tiny">
                  <span class="muted">当前读数</span>
                  <span class="mono" :class="critReading(crit).tone">{{ critReading(crit).now }}</span>
                </div>
              </div>
            </section>

            <!-- 代码内保护：guards.py 的阈值不在配置表，单独锁定分组，不混入可编辑卡片 -->
            <section class="op-group locked">
              <header class="op-group-head">
                <h3>代码内保护</h3>
                <span class="tag plain">锁定 · 只读</span>
                <span class="tiny muted">resilience/guards.py —— 阈值写死在代码里，防止配置写错导致保护静默失效</span>
              </header>
              <div v-for="(label, key) in GUARD_LABEL" :key="key" class="crit-act tiny">
                <Icon name="shield" :size="12" /> {{ label }} —— 不经过本表，配置改动不影响
              </div>
            </section>

            <!-- 保存前 diff：值班视角语言，不写「#7 第2列」 -->
            <div v-if="pendingDiffs.length" class="diff-box">
              <p class="tiny"><strong>本次改动 {{ pendingDiffs.length }} 项（保存后值班视角对应判据行会带「已更新」标记）</strong></p>
              <ul>
                <li v-for="d in pendingDiffs" :key="d.id" class="tiny">{{ d.text }}</li>
              </ul>
            </div>
          </div>

          <!-- ============ 对比所有档位（只读对照，点击格子跳回按档位编辑） ============ -->
          <div v-else class="table-scroll" tabindex="0" role="region" aria-label="各档位阈值只读对照表，点击格子跳回按档位编辑">
            <table aria-label="表格：判据行，各档位并排只读对照" class="table cards threshold-table">
              <thead>
                <tr>
                  <th scope="col">判据</th>
                  <th scope="col">各档位 / 口径阈值（只读对照）</th>
                </tr>
              </thead>
              <tbody>
                <template v-for="group in ruleGroups" :key="group.key">
                  <tr class="group-head">
                    <th colspan="2" scope="colgroup">
                      <span class="group-toggle static">
                        <span class="g-label">{{ group.label }}</span>
                        <span class="g-hint">{{ group.hint }}</span>
                        <span class="spacer"></span>
                        <span class="g-count mono">{{ group.criteria.length }} 项 / {{ group.count }} 条</span>
                      </span>
                    </th>
                  </tr>
                  <tr v-for="crit in group.criteria" :key="crit.key">
                    <td data-label="判据">
                      <div class="metric-line small">{{ critDisplayName(crit) }}</div>
                      <div class="tiny dim mono">{{ crit.metric }}<span v-if="crit.unit"> · {{ crit.unit }}</span></div>
                    </td>
                    <td data-label="各档位阈值">
                      <div class="cells">
                        <button v-for="rule in crit.rules" :key="rule.id" type="button"
                                class="rule-cell as-btn"
                                :title="`去编辑该值（${PROFILE_BADGE[profileKey(rule)]}）`"
                                @click="enterExpertFor(crit.key, TIER_KEYS.includes(profileKey(rule)) ? profileKey(rule) : undefined)">
                          <span class="badge mono" :class="{ active: profileBadgeActive(profileKey(rule)) }">{{ PROFILE_BADGE[profileKey(rule)] }}</span>
                          <span class="mono tiny dim">#{{ rule.id }}</span>
                          <span class="cell-text mono">{{ ruleSummary(rule) }}</span>
                          <span v-if="!rule.enabled" class="tag plain">停用</span>
                        </button>
                      </div>
                    </td>
                  </tr>
                </template>
              </tbody>
            </table>
          </div>
          <p class="tiny dim">
            保存走 <code class="mono">KitchenConfig</code> 热更新：不重启、不重置去抖计时。三通道保守保护
            （<code class="mono">resilience/guards.py</code>）的阈值不在本表，写死在代码里——见上方「代码内保护」分组。
          </p>
        </template>
      </div>
    </section>

    <!-- ------------------------------ 信号注入（仅专家模式） -->
    <details v-if="shownExpert" class="advanced">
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
            模拟产生的帧会带 <code class="mono">demo</code> 标记进事件流并写审计，事后能看出「这次报警是演出来的」；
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

    <!-- 档位真切换：预检结果（would_fire）决定警示强度；预检没回来前不给确认 -->
    <ConfirmDialog
      :open="!!pendingTier"
      :title="`切换系统档位：${pendingTier ? tierLabel(pendingTier.key) : ''}`"
      :description="switchDesc"
      :warning="switchWarning"
      confirm-text="确认切换"
      :danger="true"
      :busy="!!busy || tierCheckBusy"
      @confirm="runSwitchTier"
      @cancel="pendingTier = null; tierCheck = null"
    >
      <template #extra>
        <div v-if="tierCheckBusy" class="tiny muted">正在按当前探头读数预检…</div>
        <div v-else-if="tierCheck" class="tier-check">
          <ul v-if="tierCheck.would_fire?.length" class="tier-fire-list">
            <li v-for="row in tierCheck.would_fire" :key="row.rule_id" class="tiny">
              {{ tierFireText(row) }}
            </li>
          </ul>
          <p v-if="tierCheck.no_data?.length" class="tiny dim">
            探头无数据（切档后按新阈值正常判定）：{{ tierCheck.no_data.map(metricLabel).join('、') }}
          </p>
          <p v-else-if="!tierCheck.would_fire?.length" class="tiny ok-text">
            当前读数都在该档阈值内，切换不会立即触发报警。
          </p>
          <p class="tiny dim">
            持续类判据（如燃气持续偏高）需越界保持才确认，切档不会重置去抖计时。
          </p>
        </div>
      </template>
    </ConfirmDialog>
  </div>
</template>

<style scoped>
.stack { display: flex; flex-direction: column; gap: 14px; }

/* 契约 §10 T12：删全部 3px 色条，改「8px 语义圆点 + 组名文字标签」。
   去卡片化：上发丝线分组 + surface-2 抬升，不用圆角卡片+阴影。 */
.chan {
  border-top: 1px solid var(--line);
  border-radius: 0;
  padding: var(--sp-3) 0;
  background: none;
  display: flex;
  flex-direction: column;
  gap: var(--sp-2);
  min-width: 0;
}
/* 8px 语义圆点承载色彩，chan-head 已有 strong 组名 + tag 文字标签承载语义 */
.chan-head::before {
  content: ''; width: 8px; height: 8px; border-radius: 50%;
  flex: none; background: var(--muted);
}
.chan.danger .chan-head::before { background: var(--danger); }
.chan.warn .chan-head::before { background: var(--warn); }
.chan.ok .chan-head::before { background: var(--ok); }

.chan-head { display: flex; align-items: center; gap: 8px; font-size: var(--fs-2); }
.chan-head strong { flex: 1; min-width: 0; font-size: var(--fs-2); }
.chan-src { display: flex; align-items: center; gap: 5px; flex-wrap: wrap; }
.chip {
  padding: 1px 6px;
  border-radius: 999px;
  background: var(--surface-1);
  border: 1px solid var(--line);
  font-size: var(--fs-1);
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
/* 静默编辑输入观感见下方「判据卡与对比表共用」块 */

/* ---------------------------------------------------------- 判据行格子
   行 = 判据，格子 = 该判据在某档位/口径下的规则。档位徽标是格子的「表头」，
   输入框紧跟其后；格子之间靠徽标与间距分隔，不再画满屏边框。 */
.cells {
  display: flex;
  flex-wrap: wrap;
  gap: 6px 16px;
  min-width: 0;
}
.rule-cell {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 2px 6px;
  margin: -2px -6px;
  border-radius: var(--radius);
  transition: background var(--dur-1) var(--ease-out);
}
.rule-cell.dirty { background: var(--warn-soft); box-shadow: inset 0 0 0 1px var(--warn-soft); }
.rule-cell.dirty .input.xs { border-color: var(--line); background: var(--surface-1); }
/* 停用的格子整体压暗：不用「消失」表达停用——配置还在、只是不参与判定 */
.rule-cell.off { opacity: 0.55; }
.rule-cell.off .badge.active { opacity: 1; }

/* ---------------------------------------------------------- 值班视角
   全局档位 Tab + 自然语言阈值 + 探头读数。一线视角没有徽标、没有变量名、
   没有统计数字；结论写在组头（正常运行/接近上限/超限），阈值数值用 mono
   加粗嵌在句子里——句式是给现场的人读的，不是给 diff 看的。 */
.operator-console { display: grid; gap: var(--sp-4); }
.tier-switch {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 10px;
}
.tier-tab {
  position: relative;
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  gap: 2px;
  padding: 10px 14px;
  border: 1px solid var(--line);
  border-radius: var(--radius);
  background: var(--surface-1);
  cursor: pointer;
  text-align: left;
  font: inherit;
  color: var(--muted);
  transition: border-color var(--dur-1) var(--ease-out),
    background var(--dur-1) var(--ease-out), box-shadow var(--dur-1) var(--ease-out);
}
.tier-tab b { font-size: var(--fs-2); color: var(--text); }
.tier-tab .tag { position: absolute; top: 9px; right: 10px; }@media (hover: hover) {
  .tier-tab:hover { border-color: var(--line); color: var(--text); }
}
@media (pointer: coarse) {
  .tier-tab:active { border-color: var(--line); color: var(--text); }
}

.tier-tab.on {
  border-color: var(--accent);
  box-shadow: 0 0 0 1px var(--accent-line);
  background: var(--accent-soft);
}
.op-group {
  border: 1px solid var(--line);
  border-radius: var(--radius);
  background: var(--surface-1);
  overflow: hidden;
}
.op-group-head {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 10px 14px;
  border-bottom: 1px solid var(--line);
  background: var(--surface-2);
}
.op-group-head h3 { margin: 0; font-size: var(--fs-2); }
.op-group-head .tag { margin-left: auto; }
.op-line {
  display: grid;
  grid-template-columns: minmax(0, 1.4fr) minmax(0, 1fr) auto auto;
  gap: 4px 14px;
  padding: 9px 14px;
  border-bottom: 1px solid var(--line);
  align-items: baseline;
  font-size: var(--fs-2);
}
.op-name { display: block; margin-bottom: 2px; }
.op-edit { justify-self: end; }
.op-updated {
  grid-column: 1 / -1;
  display: flex;
  align-items: center;
  gap: 8px;
  color: var(--ok-ink);
  padding: 5px 10px;
  border-radius: var(--radius);
  background: var(--ok-soft, var(--surface-2));
}
.op-line:last-child { border-bottom: none; }
.op-line.off { opacity: 0.55; }
.op-cond { color: var(--text); min-width: 0; }
.op-cond b { font-weight: 700; font-size: var(--fs-2); }
.op-act { display: inline-flex; align-items: center; gap: 5px; color: var(--muted); min-width: 0; }
.op-now { justify-self: end; font-weight: 600; white-space: nowrap; }
.op-now.ok { color: var(--ok-ink); }
.op-now.warn { color: var(--warn-ink); }
.op-now.danger { color: var(--danger-ink); }
.op-now.plain { color: var(--muted); font-weight: 400; }

/* ------------------------------------------------ 演示隔离横幅（隔离层） */
.demo-banner {
  display: flex;
  align-items: center;
  gap: 9px;
  padding: 8px 14px;
  border: 1px solid var(--warn);
  border-radius: var(--radius);
  background: var(--warn-soft);
  color: var(--warn-ink);
}
.demo-banner strong { flex: none; font-size: var(--fs-2); }

/* --------------------------------------- 专家骨架：档位筛选 + 判据卡片
   调试面板复用值班视角的骨架（tier-switch / op-group），只加编辑态。
   输入框沿用「静默编辑」观感：默认纯数字，hover/focus 显边框。 */
.expert-bar {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
}
.layout-switch { display: inline-flex; gap: 6px; }

.crit-card {
  display: grid;
  gap: 7px;
  padding: 10px 14px;
  border-bottom: 1px solid var(--line);
  transition: background var(--dur-1) var(--ease-out), box-shadow var(--dur-1) var(--ease-out);
}
.crit-card:last-child { border-bottom: none; }
.crit-card.off { opacity: 0.6; }
/* 入口联动高亮：从值班视角跳进来时短暂描边，定位不靠找 */
.crit-card.highlight {
  background: var(--accent-soft);
  box-shadow: inset 3px 0 0 var(--accent);
}
.crit-head { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.crit-head strong { font-size: var(--fs-2); }
.rule-edit {
  display: flex;
  align-items: center;
  gap: 7px;
  flex-wrap: wrap;
  padding: 2px 0;
}
.rule-edit.dirty { background: var(--warn-soft); box-shadow: inset 0 0 0 1px var(--warn-soft); border-radius: var(--radius); }
.rule-edit.off { opacity: 0.55; }
.rid { flex: none; min-width: 30px; }
.cond-parts { display: inline-flex; align-items: center; gap: 6px; flex-wrap: wrap; min-width: 0; }
.cmp {
  flex: none;
  padding: 1px 7px;
  border: 1px solid var(--line);
  border-radius: 999px;
  background: var(--surface-2);
  color: var(--muted);
  font-size: var(--fs-1);
  font-family: var(--font-body);
}
.crit-act { display: flex; align-items: center; gap: 5px; color: var(--muted); }
.crit-reading { display: flex; align-items: baseline; gap: 8px; }
.crit-reading .mono { font-weight: 600; }
.crit-reading .mono.ok { color: var(--ok-ink); }
.crit-reading .mono.warn { color: var(--warn-ink); }
.crit-reading .mono.danger { color: var(--danger-ink); }
.crit-reading .mono.plain { color: var(--muted); font-weight: 400; }

/* 判据卡与对比表共用「静默编辑」输入观感 */
.crit-card .input.xs,
.threshold-table .input.xs {
  width: 72px;
  min-height: 32px;
  padding: 3px 6px;
  font-size: 12.5px;
  text-align: right;
  border-color: transparent;
  background: transparent;
  box-shadow: none;
  font-family: var(--font-body);
  font-variant-numeric: tabular-nums;
  font-weight: 600;
  letter-spacing: -0.01em;
  transition: border-color var(--dur-1) var(--ease-out), background var(--dur-1) var(--ease-out);
}
.crit-card .input.xs.short,
.threshold-table .input.xs.short { width: 58px; }
.crit-card .input.xs.lv,
.threshold-table .input.xs.lv { width: 44px; text-align: center; }
@media (hover: hover) {
  .crit-card .input.xs:hover,
  .threshold-table .input.xs:hover { border-color: var(--line); background: var(--surface-1); }
}
@media (pointer: coarse) {
  .crit-card .input.xs:active,
  .threshold-table .input.xs:active { border-color: var(--line); background: var(--surface-1); }
}
.crit-card .input.xs:focus,
.threshold-table .input.xs:focus {
  border-color: var(--accent);
  background: var(--surface-1);
  box-shadow: 0 0 0 3px var(--accent-soft);
}
.crit-card select.input.xs { cursor: pointer; }

/* 代码内保护：锁定分组压暗一点，且不给任何可编辑控件 */
.op-group.locked { opacity: 0.85; }

/* 保存前 diff */
.diff-box {
  padding: 10px 14px;
  border: 1px dashed var(--warn);
  border-radius: var(--radius);
  background: var(--warn-soft);
}
.diff-box p { margin: 0 0 6px; }
.diff-box ul { margin: 0; padding: 0 0 0 18px; display: grid; gap: 3px; }

/* 对比视图：格子变成可点的只读按钮 */
.rule-cell.as-btn {
  border: 1px solid transparent;
  background: none;
  cursor: pointer;
  font: inherit;
  color: var(--text);
  text-align: left;
  padding: 3px 8px;
  margin: 0;
  border-radius: var(--radius);
  transition: border-color var(--dur-1) var(--ease-out), background var(--dur-1) var(--ease-out);
}
@media (hover: hover) {
  .rule-cell.as-btn:hover { border-color: var(--line); background: var(--surface-2); }
}
@media (pointer: coarse) {
  .rule-cell.as-btn:active { border-color: var(--line); background: var(--surface-2); }
}
.cell-text { white-space: nowrap; }
.group-toggle.static { cursor: default; }

/* 四层能力表 */
.layer-intro { margin: 0 0 10px; }
.layer-table td { font-size: var(--fs-1); }

/* 档位说明 + 切换动作行：文案压住宽度，按钮靠右成组 */
.tier-meta {
  display: flex;
  align-items: center;
  gap: 12px;
  flex-wrap: wrap;
}
.tier-meta p { margin: 0; flex: 1 1 260px; min-width: 0; }
.tier-check { display: grid; gap: 6px; }
.tier-fire-list {
  list-style: none;
  margin: 0;
  padding: 0;
  display: grid;
  gap: 4px;
}
.tier-fire-list li {
  color: var(--danger-ink);
  padding: 6px 10px;
  border-radius: var(--radius);
  background: var(--danger-soft);
  border: 1px solid var(--danger);
}
.ok-text { color: var(--ok-ink); margin: 0; }
@media (max-width: 720px) {
  .tier-switch { grid-template-columns: 1fr; }
  .op-line { grid-template-columns: 1fr; gap: 2px; }
  .op-now { justify-self: start; }
}

/* ---------------------------------------------------------- 分组表
   一级组头：判据域 + 一句话口径 + 档位徽标 + 待保存/停用计数。
   整行可点；折叠的组不渲染子行，15 个判据行收敛成 5 个组头。 */
.group-head th { padding: 0; background: var(--surface-2); }
.group-toggle {
  display: flex;
  align-items: center;
  gap: 8px;
  width: 100%;
  min-height: 40px;
  padding: 9px 12px;
  border: 0;
  background: none;
  cursor: pointer;
  font: inherit;
  color: var(--text);
  text-align: left;
  transition: background var(--dur-1) var(--ease-out);
}@media (hover: hover) {
  .group-toggle:hover { background: var(--surface-2); }
}
@media (pointer: coarse) {
  .group-toggle:active { background: var(--surface-2); }
}

.caret {
  flex: none;
  color: var(--muted);
  transition: transform var(--dur-2) var(--ease-out);
}
.caret.open { transform: rotate(90deg); }
.g-label { flex: none; font-weight: 600; font-size: var(--fs-2); white-space: nowrap; }
.g-hint {
  flex: 0 1 auto;
  font-size: var(--fs-1);
  color: var(--muted);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.g-profiles { display: inline-flex; gap: 4px; flex: none; }
.badge {
  padding: 1px 7px;
  border-radius: 999px;
  border: 1px solid var(--line);
  background: var(--surface-1);
  color: var(--muted);
  font-size: var(--fs-1);
  white-space: nowrap;
}
/* 高亮 = 这条规则此刻真的在参与判定（当前档位 / 当前口径） */
.badge.active {
  border-color: var(--accent-line);
  background: var(--accent-soft);
  color: var(--accent-ink);
  font-weight: 600;
}
.g-count { flex: none; font-size: var(--fs-1); color: var(--muted); }
.metric-line { display: flex; align-items: center; gap: 6px; flex-wrap: wrap; }
.threshold-table { min-width: 560px; }
@media (max-width: 720px) {
  .threshold-table { min-width: 0; }
}

.audit { list-style: none; margin: 0; padding: 0; display: flex; flex-direction: column; gap: 5px; }
.audit li { display: flex; align-items: center; gap: 7px; min-width: 0; }

.row.wrap { flex-wrap: wrap; }
.advanced { padding: 12px 14px; border: 1px solid var(--line); border-radius: var(--radius); background: var(--surface-1); }
.advanced > summary { cursor: pointer; font-size: var(--fs-2); font-weight: 600; list-style-position: inside; }
.advanced[open] > summary { margin-bottom: 12px; }
details.panel > summary { cursor: pointer; margin-bottom: 12px; list-style-position: inside; font-weight: 600; }
</style>
