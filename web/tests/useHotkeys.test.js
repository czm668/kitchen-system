/**
 * T23 固定快捷键单测（node --test，零新增依赖）。
 * 覆盖：g 前缀 1.2s 超时失效、输入框聚焦时全部禁用、四个跳转、/ Esc ?。
 */
import test from 'node:test'
import assert from 'node:assert/strict'

import {
  G_PREFIX_MS,
  HOTKEY_MAP,
  createHotkeyHandler,
  isEditableTarget,
} from '../src/composables/useHotkeys.js'

function setup() {
  let clock = 1_000_000
  const calls = { navigate: [], search: 0, esc: 0, help: 0 }
  const handler = createHotkeyHandler({
    navigate: (path) => calls.navigate.push(path),
    focusSearch: () => { calls.search += 1 },
    onEscape: () => { calls.esc += 1 },
    onHelp: () => { calls.help += 1 },
    now: () => clock,
  })
  return {
    handler,
    calls,
    tick: (ms) => { clock += ms },
    key: (key, extra = {}) => ({ key, target: { tagName: 'BODY' }, preventDefault() {}, ...extra }),
  }
}

test('g 前缀在 1.2s 内有效，四个跳转均命中', () => {
  for (const [letter, path] of Object.entries(HOTKEY_MAP)) {
    const { handler, calls, key } = setup()
    handler(key('g'))
    assert.equal(calls.navigate.length, 0)
    handler(key(letter))
    assert.deepEqual(calls.navigate, [path])
  }
})

test('g 前缀超时后失效', () => {
  const { handler, calls, key, tick } = setup()
  handler(key('g'))
  tick(G_PREFIX_MS + 1)
  handler(key('k'))
  assert.deepEqual(calls.navigate, [])
})

test('g 前缀边界 1.2s 内仍然有效', () => {
  const { handler, calls, key, tick } = setup()
  handler(key('g'))
  tick(G_PREFIX_MS)
  handler(key('k'))
  assert.deepEqual(calls.navigate, ['#/kpi'])
})

test('输入框聚焦时全部禁用（g / 跳转 / / / ? / Esc）', () => {
  const { handler, calls, key } = setup()
  const input = { key: '', target: { tagName: 'INPUT' }, preventDefault() {} }
  assert.equal(isEditableTarget(input.target), true)
  handler({ ...input, key: 'g' })
  handler({ ...input, key: 'k' })
  handler({ ...input, key: '/' })
  handler({ ...input, key: '?' })
  handler({ ...input, key: 'Escape' })
  assert.deepEqual(calls.navigate, [])
  assert.equal(calls.search, 0)
  assert.equal(calls.help, 0)
  assert.equal(calls.esc, 0)
})

test('/ 聚焦搜索、? 打开列表、Esc 关闭', () => {
  const { handler, calls, key } = setup()
  handler(key('/'))
  assert.equal(calls.search, 1)
  handler(key('?'))
  assert.equal(calls.help, 1)
  handler(key('Escape'))
  assert.equal(calls.esc, 1)
})

test('带 Ctrl/⌘/Alt 或 repeat 的组合键不拦截', () => {
  const { handler, calls, key } = setup()
  handler(key('k', { ctrlKey: true }))
  handler(key('k', { metaKey: true }))
  handler(key('k', { altKey: true }))
  handler(key('k', { repeat: true }))
  assert.deepEqual(calls.navigate, [])
})
