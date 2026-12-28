/**
 * 控制页「参数编辑」状态与命令（A7-09）。
 *
 * 收敛原 `ControlView.vue` 里与阈值/加速因子/网络模拟有关的**全部状态与动作**：
 * 载入、草稿 diff、保存热更新、演示加速、断网/补传、专家与值班两种视角的派生
 * 视图。页面本身只负责布局与组合（见 `views/ControlView.vue`）。
 *
 * ## 为什么阈值只提交「改过的行」
 *
 * 后端 `PUT /api/params` 是按 `id` 合并字段的。整表提交会把「别人刚在另一台
 * 电脑上改的那一行」用我这边的旧值覆盖回去——两个人同时维护阈值时，丢失修改
 * 是必然的，而且没有任何提示。所以这里只发 dirty 行、只发改过的字段。
 *
 * ## 为什么草稿要跟服务端基线分开
 *
 * `rows` 是用户正在改的，`baseline` 是服务端返回的原值。保存期间别人又改了同一行
 * 时，`mergeParams` 只推进「我没改过的字段」的基线，把本地新编辑继续标记为脏，
 * 既不会覆盖我的输入，也不会把「保存成功」误报成「全部落盘」。
 *
 * ## 为什么单列一张「演示值 ↔ 真实值」表
 *
 * 答辩时最常见的质疑是「你 60 秒就报警，真实场景是 60 分钟，是不是没做」。
 * 这张表把每一项的**设计值**、**当前生效值**、**换算规则**并排放在同一屏，
 * 并且明确写「只压缩时间轴，判定逻辑与阈值不变」——不用解释，看表即可。
 */
import { computed, nextTick, reactive, ref } from 'vue'
import { api } from '../api/client'
import { can } from '../stores/auth'
import { live, refresh } from '../stores/live'
import { toastError, toastOk, toastWarn } from './useToast'
import { fmtInt } from '../utils/format'
import { registerDirtyGuard, snapshot } from '../utils/dirtyDraft'
import { createRequestScope } from '../utils/requestScope'

const EDIT_FIELDS = ['lower_bound', 'upper_bound', 'duration_sec', 'window_sec', 'level', 'enabled']

const KIND_LABEL = { range: '区间', duration: '持续时长', window: '时间窗', tier: '分档' }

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

/* ---------------------------------------------------------------- 分组
 * profile 列混装两个维度：档位（tier：营业/备餐/收档，随班次切换）和口径
 * （dataset：演示/真实，部署时选定）。行不再按规则铺——**行 = 判据**：
 * 同一 (metric, kind) 的跨档位/口径规则合并成一行，档位/口径变成行内并排
 * 的格子，每格仍是一条独立规则、各自可改。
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

/** 比较符由判据类型决定（后端规则模型没有独立比较符字段），如实展示不可改。 */
const KIND_COMPARATOR = { range: '介于', duration: '≥', window: '窗口内温升 >', tier: '>' }

/* ------------------------------------------------ 保存 diff（值班视角语言） */
const FIELD_META = {
  lower_bound: { label: '下限', none: '—' },
  upper_bound: { label: '阈值', none: '—' },
  duration_sec: { label: '持续时间', fmt: (v) => `${v} 秒`, none: '—' },
  window_sec: { label: '时间窗', fmt: (v) => `${v} 秒`, none: '—' },
  level: { label: '级别', fmt: (v) => `L${v}` },
  enabled: { label: '启停', fmt: (v) => (Number(v) === 1 ? '启用' : '停用') },
}

const SCALE_STEPS = [1, 10, 30, 60, 120]

const TIER_KEYS = ['business', 'prep', 'closed']
const TIER_TABS = [
  { key: 'business', label: '营业模式', hint: '宽 · 高峰不打断出餐' },
  { key: 'prep', label: '备餐模式', hint: '严 · 灶上仍有人' },
  { key: 'closed', label: '收档模式', hint: '更严 · 无人值守' },
]

export function useControlParams() {
  const meta = ref(null)
  const params = ref(null)
  const audit = ref([])
  const loading = ref(true)
  const busy = ref('')

  /** 阈值编辑副本：`rows` 是用户正在改的，`baseline` 是服务端返回的原值。 */
  const rows = ref([])
  const baseline = reactive({})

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
  /** 已观察到的最新加速因子（页面 watcher 据此判断要不要跟随重载）。 */
  const observedScale = ref(1)
  const unregisterDirtyGuard = registerDirtyGuard(() => dirtyDraft.value, '控制参数有未保存修改。')
  const draftLocked = computed(() => busy.value === 'save' || busy.value === 'scale')

  const canParam = computed(() => can('param.write'))
  const demoEnabled = computed(() => live.overview?.environment?.demo_enabled === true)
  const online = computed(() => live.overview?.online !== false)

  const dirtyRows = computed(() => rows.value.filter((row) => isDirty(row)))

  /* ---------------------------------------------------------------- 载入 */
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
    if (observeScale) observedScale.value = serverScale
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

  /* ---------------------------------------------------------------- 阈值 */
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

  function showsField(row, field) {
    if (row[field] !== null && row[field] !== undefined && row[field] !== '') return true
    return (KIND_FIELDS[row.kind] || []).includes(field)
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
    // 「接近上限」只对即时阈值(tier)有意义；duration/window 是「持续越界」规则，
    // 不能拿瞬时读数去比 0.85——否则消毒柜 112℃（100~120 达标区间内）会被
    // upper=120 的「持续 600s」规则误标成「接近上限」。
    if (rule.kind === 'tier' && rule.upper_bound != null && rule.upper_bound > 0
        && v >= rule.upper_bound * 0.85) return 'warn'
    return 'ok'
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
   * 调试面板 = 值班视角 + 编辑态：档位是主筛选（顶部切换器），判据行是主单元；
   * 判据名（critDisplayName）、分组（ruleGroups）、动作文案（OPERATOR_SENTENCE）
   * 全部与值班视角同源同文案，不另起名字。
   */
  const editTier = ref('')
  const highlightCrit = ref('')
  let highlightTimer = null

  const editingTier = computed(() =>
    TIER_KEYS.includes(editTier.value) ? editTier.value : viewedTier.value)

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

  /** 从值班视角带上下文进入：定位到该档位 + 该判据 + 高亮滚动。 */
  function enterExpertFor(critKey, tier) {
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
   *  两个 watch 由页面在既有 watch 之后统一注册：合约测试按注册顺序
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

  /** 释放本页持有的请求代次与离开守卫（页面卸载时由门面调用一次）。 */
  function dispose() {
    disposed = true
    saveScope.invalidate()
    loadScope.invalidate()
    auditScope.invalidate()
    actionScope.invalidate()
    unregisterDirtyGuard()
  }

  return {
    meta, params, audit, loading, busy, rows, baseline, scaleDraft,
    discardAction, dirtyDraft, draftLocked, canParam, demoEnabled, online, dirtyRows,
    expertMode, canToggleExpert, shownExpert, toggleExpert, openExpert,
    tierLabel, viewTier, effectiveTier, viewedTier, telemetryMap, displayUnit,
    selectTier, ruleForView, effectiveRule, readingTone, operatorLines,
    editTier, highlightCrit, editingTier, rulesForEdit, critDisplayName,
    validateRule, critValidate, critAct, critReading, enterExpertFor,
    pendingDiffs, recentUpdates, domainStatuses, expandedGroups, toggleGroup,
    ruleGroups, criterionCount, activeDataset, profileBadgeActive, profileKey,
    metricLabel, actionLabel, unitOf, showsField, criterionLabel, isDirty, norm,
    load, loadAudit, saveParams, discardDraft, resetDraft, confirmDiscard,
    scaleValid, applyScale, setOnline, flushQueue, dispose, observedScale,
    savedScaleValue: () => savedScale,
    KIND_COMPARATOR, PROFILE_BADGE, SCALE_STEPS,
    TIER_KEYS, TIER_TABS, DOMAIN_OF,
    actionScope,
  }
}
