/**
 * T15 动效仲裁器单测（node --test，零新增依赖）。
 *
 * 覆盖契约 §6 三条硬约束：
 *  1. 并发 3 个请求只有 2 个拿到 true；
 *  2. release 后可再 acquire；
 *  3. 拿到 false 时不启动动画（直接落终值）。
 */
import test from 'node:test'
import assert from 'node:assert/strict'

import {
  activeMotions,
  acquire,
  release,
  shouldFlash,
  withBudget,
  resetMotionBudget,
  MOTION_LIMIT,
  FLASH_MIN_MS,
} from '../src/composables/useMotionBudget.js'

test.beforeEach(() => resetMotionBudget())

test('并发 3 个请求只有 2 个拿到 true', () => {
  assert.equal(MOTION_LIMIT, 2)
  const results = [acquire(), acquire(), acquire()]
  assert.deepEqual(results, [true, true, false])
  assert.equal(activeMotions(), 2)
})

test('release 后可再 acquire', () => {
  assert.equal(acquire(), true)
  assert.equal(acquire(), true)
  assert.equal(acquire(), false)
  release()
  assert.equal(activeMotions(), 1)
  assert.equal(acquire(), true)
  release()
  release()
  release()
  assert.equal(activeMotions(), 0)
})

test('拿到 false 时不启动动画，直接走落终值回调', () => {
  acquire()
  acquire()
  let started = 0
  let fallback = 0
  const budgeted = withBudget(() => { started += 1 }, () => { fallback += 1 })
  assert.equal(budgeted, false)
  assert.equal(started, 0)
  assert.equal(fallback, 1)
})

test('拿到 true 时启动动画，并在回调里释放名额', () => {
  let releaseFn = null
  const ok = withBudget((done) => { releaseFn = done })
  assert.equal(ok, true)
  assert.equal(activeMotions(), 1)
  releaseFn()
  assert.equal(activeMotions(), 0)
})

test('同一元素 10 秒内只 flash 一次', () => {
  const t0 = 1_000_000
  assert.equal(shouldFlash('reading:gas', t0), true)
  assert.equal(shouldFlash('reading:gas', t0 + 9_999), false)
  assert.equal(shouldFlash('reading:gas', t0 + FLASH_MIN_MS), true)
  // 不同元素互不影响
  assert.equal(shouldFlash('reading:temp', t0 + 10_001), true)
})
