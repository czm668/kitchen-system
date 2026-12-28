/**
 * 控制页拆分后的纯判定内核单测（node --test，零新增依赖）。
 *
 * 覆盖 `composables/controlRules.js` 的每个分支：阈值归一、脏行判定、只提交
 * 改过的字段、读数状态分级、保存前校验、切档预检警示与越限文案。这些判定
 * 决定「会不会把错阈值提交上去」和「切档前是否示警」，必须逐条钉住。
 */
import test from 'node:test'
import assert from 'node:assert/strict'

import {
  EDIT_FIELDS,
  normValue,
  readingTone,
  rowDirty,
  rowPatch,
  switchWarningText,
  tierFireTextCore,
  validateRuleCore,
} from '../src/composables/controlRules.js'

const rule = (over = {}) => ({
  id: 'r1', metric: 'hood_temp', kind: 'tier', lower_bound: null,
  upper_bound: 200, duration_sec: null, window_sec: null, level: 2, enabled: 1,
  ...over,
})

test('空串与 undefined 归一为 null，其余原样', () => {
  assert.equal(normValue(''), null)
  assert.equal(normValue(undefined), null)
  assert.equal(normValue(0), 0)
  assert.equal(normValue('30'), '30')
})

test('没有基线的新行不算脏', () => {
  assert.equal(rowDirty(rule({ upper_bound: 210 }), undefined), false)
})

test('空值口径一致时不误判为脏', () => {
  assert.equal(rowDirty(rule({ duration_sec: null }), rule({ duration_sec: '' })), false)
})

test('改过任一字段时间窗/等级都算脏', () => {
  assert.equal(rowDirty(rule({ upper_bound: 210 }), rule()), true)
  assert.equal(rowDirty(rule({ window_sec: 600 }), rule({ window_sec: null })), true)
  assert.equal(rowDirty(rule({ level: 1 }), rule()), true)
})

test('提交补丁只带改过的字段与 id', () => {
  const patch = rowPatch(rule({ upper_bound: 190 }), rule())
  assert.deepEqual(patch, { id: 'r1', upper_bound: 190 })
})

test('启停变化进补丁，未改字段不进', () => {
  const patch = rowPatch(rule({ enabled: 0 }), rule())
  assert.deepEqual(patch, { id: 'r1', enabled: 0 })
})

test('读数状态：区间类越界算预警，区间内正常', () => {
  const range = rule({ kind: 'range', lower_bound: 0, upper_bound: 120 })
  assert.equal(readingTone(range, 130), 'warn')
  assert.equal(readingTone(range, -1), 'warn')
  assert.equal(readingTone(range, 110), 'ok')
  assert.equal(readingTone(range, null), 'plain')
})

test('读数状态：即时阈值到达上限为危险，85% 起提醒', () => {
  assert.equal(readingTone(rule({ upper_bound: 200 }), 200), 'danger')
  assert.equal(readingTone(rule({ upper_bound: 200 }), 170), 'warn')
  assert.equal(readingTone(rule({ upper_bound: 200 }), 100), 'ok')
})

test('持续类规则不拿瞬时读数比 85%，避免消毒柜达标区间误提醒', () => {
  const duration = rule({ kind: 'duration', upper_bound: 120, duration_sec: 600 })
  assert.equal(readingTone(duration, 112), 'ok')
  assert.equal(readingTone(duration, 121), 'danger')
})

test('上限为 0 的规则不触发接近提醒', () => {
  assert.equal(readingTone(rule({ upper_bound: 0 }), 0), 'danger')
  assert.equal(readingTone(rule({ kind: 'tier', upper_bound: 0 }), 0), 'danger')
})

test('停用的规则校验直接通过并说明不参与判定', () => {
  const res = validateRuleCore(rule({ enabled: 0, upper_bound: null }), () => true)
  assert.deepEqual(res, { ok: true, text: '已停用，不参与判定' })
})

test('下限/上限缺失与区间倒挂都被拦下', () => {
  const allFields = () => true
  assert.equal(validateRuleCore(rule({ lower_bound: null }), allFields).text, '下限缺失')
  assert.equal(validateRuleCore(rule({ lower_bound: 0, upper_bound: null }), allFields).text, '上限缺失')
  assert.equal(validateRuleCore(
    rule({ kind: 'range', lower_bound: 300, upper_bound: 200 }), allFields).text, '下限须小于上限')
  // tier 规则不显示下限：空着的下限不该拦保存
  assert.deepEqual(validateRuleCore(rule({ lower_bound: null }),
    (r, field) => r.kind === 'range' || field !== 'lower_bound'), { ok: true, text: '校验通过' })
})

test('持续时间与时间窗的边界值被拦下', () => {
  const filled = (over) => rule({ lower_bound: 0, ...over })
  assert.equal(validateRuleCore(filled({ duration_sec: -1 }), () => true).text, '持续时间不能为负')
  assert.equal(validateRuleCore(filled({ window_sec: 0 }), () => true).text, '时间窗须大于 0')
  assert.deepEqual(validateRuleCore(filled({}), () => true), { ok: true, text: '校验通过' })
})

test('预检未就绪时不给确认', () => {
  assert.match(switchWarningText({ busy: true, check: { would_fire: [] } }), /预检结果未就绪/)
  assert.match(switchWarningText({ busy: false, check: null }), /预检结果未就绪/)
})

test('有读数越限时必须警示联动，无越限不警示', () => {
  assert.match(switchWarningText({ busy: false, check: { would_fire: [{ rule_id: 'r1' }] } }),
    /保护立即联动/)
  assert.equal(switchWarningText({ busy: false, check: { would_fire: [] } }), '')
})

test('越限文案区上下限并带上单位与持续时间', () => {
  const metricLabel = (id) => (id === 'hood_temp' ? '排烟罩温度' : id)
  const displayUnit = () => ' ℃'
  assert.match(tierFireTextCore(
    { metric: 'hood_temp', value: 292, upper_bound: 280, lower_bound: 0, duration_sec: null },
    metricLabel, displayUnit), /当前 292 ℃，超该档上限 280 ℃$/)
  assert.match(tierFireTextCore(
    { metric: 'hood_temp', value: 60, upper_bound: 280, lower_bound: 100, duration_sec: 30 },
    metricLabel, displayUnit), /超该档下限 100 ℃（需持续 30 秒才确认）/)
})

test('字段集与后端 PUT /api/params 一致', () => {
  assert.deepEqual(EDIT_FIELDS,
    ['lower_bound', 'upper_bound', 'duration_sec', 'window_sec', 'level', 'enabled'])
})
