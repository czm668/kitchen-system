/**
 * 控制页的纯判定函数（无 Vue、无 IO）：拆分后从 composable 里抽出来的可单测内核。
 *
 * 这里的每一行都直接决定「会不会把错误的阈值提交上去」「读数该显示什么颜色」
 * 「切档前该不该示警」，所以刻意保持纯函数：输入规则/读数，输出布尔或文案，
 * 不读 state、不发请求，`node --test` 能直接跑（见 `tests/controlRules.test.js`）。
 */

/** 阈值可编辑字段（与后端 PUT /api/params 的字段集一致）。 */
export const EDIT_FIELDS = [
  'lower_bound', 'upper_bound', 'duration_sec', 'window_sec', 'level', 'enabled',
]

/** 空串/未定义一律归一成 null：'' !== null 会让「没填」被当成「改过」。 */
export function normValue(value) {
  if (value === '' || value === undefined) return null
  return value
}

/** 行是否偏离服务端基线（没有基线 = 新行，不算脏）。 */
export function rowDirty(row, origin, fields = EDIT_FIELDS) {
  if (!origin) return false
  return fields.some((field) => normValue(row[field]) !== normValue(origin[field]))
}

/**
 * 只提交改过的字段：整行提交会用本地的旧值覆盖别人刚改的另一列。
 * `enabled` 参与比较，但 `id` 永远带上——后端按 id 合并。
 */
export function rowPatch(row, origin, fields = EDIT_FIELDS) {
  const body = { id: row.id }
  for (const field of fields) {
    if (normValue(row[field]) !== normValue(origin?.[field])) body[field] = normValue(row[field])
  }
  return body
}

/**
 * 读数对阈值的状态：range 出区间即异常，其余按上限比例分级。
 *
 * 「接近上限」只对即时阈值（tier）有意义：duration/window 是「持续越界」规则，
 * 拿瞬时读数比 0.85 会把消毒柜 112℃（100~120 达标区间内）误标成接近上限。
 */
export function readingTone(rule, value) {
  if (value == null) return 'plain'
  if (rule.kind === 'range') {
    if (rule.lower_bound != null && value < rule.lower_bound) return 'warn'
    if (rule.upper_bound != null && value > rule.upper_bound) return 'warn'
    return 'ok'
  }
  if (rule.upper_bound != null && value >= rule.upper_bound) return 'danger'
  if (rule.kind === 'tier' && rule.upper_bound != null && rule.upper_bound > 0
      && value >= rule.upper_bound * 0.85) return 'warn'
  return 'ok'
}

/**
 * 保存前本地校验（即时反馈；服务端仍有权威校验兜底）。
 * `shows` 由调用方提供——它依赖 meta 的指标量纲，不放进纯函数。
 */
export function validateRuleCore(rule, shows) {
  if (rule.enabled === false || Number(rule.enabled) === 0) {
    return { ok: true, text: '已停用，不参与判定' }
  }
  if (shows(rule, 'lower_bound') && rule.lower_bound == null) return { ok: false, text: '下限缺失' }
  if (shows(rule, 'upper_bound') && rule.upper_bound == null) return { ok: false, text: '上限缺失' }
  if (rule.kind === 'range' && rule.lower_bound != null && rule.upper_bound != null
      && Number(rule.lower_bound) >= Number(rule.upper_bound)) {
    return { ok: false, text: '下限须小于上限' }
  }
  if (rule.duration_sec != null && Number(rule.duration_sec) < 0) return { ok: false, text: '持续时间不能为负' }
  if (rule.window_sec != null && Number(rule.window_sec) <= 0) return { ok: false, text: '时间窗须大于 0' }
  return { ok: true, text: '校验通过' }
}

/** 档位切换确认框的警示语：预检没回来不给确认，越限要说清会联动什么。 */
export function switchWarningText({ busy, check }) {
  if (busy || !check) return '预检结果未就绪，请等待或取消后重试。'
  if (check.would_fire?.length) {
    return '当前有读数已超过该档阈值：切换后保护立即联动（排风/关阀/报警），请先确认现场可接受。'
  }
  return ''
}

/** 预检结果里「哪条读数会越限」的一行说明。 */
export function tierFireTextCore(row, metricLabel, displayUnit) {
  const label = metricLabel(row.metric)
  const unit = displayUnit(row.metric)
  const below = row.lower_bound != null && row.value < row.lower_bound
  const bound = `${below ? '下限' : '上限'} ${below ? row.lower_bound : row.upper_bound}${unit}`
  const sustain = row.duration_sec ? `（需持续 ${row.duration_sec} 秒才确认）` : ''
  return `${label} 当前 ${row.value}${unit}，超该档${bound}${sustain}`
}
