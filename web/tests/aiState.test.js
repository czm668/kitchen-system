/**
 * T20 AI 5 态状态机单测（node --test，零新增依赖）。
 *
 * 组件 AiStateBar 的模板极薄（只画步骤条），状态与文案全部来自本模块；
 * 因此这里覆盖「5 态各有映射」与「降级必须给出文字原因」两条硬约束。
 */
import test from 'node:test'
import assert from 'node:assert/strict'

import {
  AI_STATES,
  aiReasonText,
  aiStateIndex,
  aiStateMeta,
  normalizeAiState,
} from '../src/utils/aiState.js'

test('5 态各有唯一映射与顺序', () => {
  assert.equal(AI_STATES.length, 5)
  const keys = AI_STATES.map((item) => item.key)
  assert.deepEqual(keys, ['UNCONFIGURED', 'PREFLIGHT', 'ONLINE_READY', 'DEGRADED', 'CIRCUIT_OPEN'])
  AI_STATES.forEach((item, index) => {
    assert.equal(aiStateIndex(item.key), index)
    assert.equal(aiStateMeta(item.key).label, item.label)
    assert.equal(aiStateMeta(item.key).key, item.key)
  })
})

test('OFFLINE_RULE 归入 UNCONFIGURED（正常兜底）', () => {
  assert.equal(normalizeAiState('OFFLINE_RULE'), 'UNCONFIGURED')
  assert.equal(normalizeAiState('未知态'), 'UNCONFIGURED')
})

test('降级 / 熔断必须给出文字原因（禁止仅靠颜色）', () => {
  const degraded = aiReasonText('DEGRADED', { consecutive_failures: 3, failure_threshold: 3, last_error: 'timeout' })
  assert.match(degraded, /连续失败 3\/3/)
  assert.match(degraded, /timeout/)

  const open = aiReasonText('CIRCUIT_OPEN', { last_error: 'quota' })
  assert.match(open, /人工复位/)
  assert.match(open, /quota/)

  assert.ok(aiReasonText('UNCONFIGURED', {}).length > 0)
  assert.ok(aiReasonText('PREFLIGHT', {}).length > 0)
  assert.ok(aiReasonText('ONLINE_READY', {}).length > 0)
})
