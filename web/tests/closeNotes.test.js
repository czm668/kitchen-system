/**
 * T17 处置快捷片单测（node --test，零新增依赖）。
 * 覆盖：去重 / 超 5 截尾 / 40 字截断 / 空态不渲染的数据形态。
 */
import test from 'node:test'
import assert from 'node:assert/strict'

import {
  CLOSE_NOTES_KEY,
  normalizeCloseNote,
  pushCloseNote,
  readCloseNotes,
} from '../src/utils/closeNotes.js'

function memoryStorage(seed) {
  const map = new Map()
  if (seed !== undefined) map.set(CLOSE_NOTES_KEY, JSON.stringify(seed))
  return {
    getItem: (key) => (map.has(key) ? map.get(key) : null),
    setItem: (key, value) => { map.set(key, String(value)) },
    dump: () => JSON.parse(map.get(CLOSE_NOTES_KEY) || '[]'),
  }
}

test('单条截断 40 字', () => {
  const long = '超'.repeat(80)
  assert.equal(normalizeCloseNote(long).length, 40)
  const store = memoryStorage()
  assert.equal(pushCloseNote(long, store)[0].length, 40)
})

test('去重且最新在前', () => {
  const store = memoryStorage(['A', 'B', 'C'])
  const next = pushCloseNote('B', store)
  assert.deepEqual(next, ['B', 'A', 'C'])
  assert.deepEqual(store.dump(), ['B', 'A', 'C'])
})

test('超过 5 条截尾', () => {
  const store = memoryStorage(['n1', 'n2', 'n3', 'n4', 'n5'])
  const next = pushCloseNote('n6', store)
  assert.deepEqual(next, ['n6', 'n1', 'n2', 'n3', 'n4'])
  assert.equal(next.length, 5)
})

test('空态返回空数组（调用方据此不渲染快捷片区）', () => {
  const store = memoryStorage()
  assert.deepEqual(readCloseNotes(store), [])
  assert.deepEqual(pushCloseNote('   ', store), [])
})

test('损坏 JSON 与非法项不抛错', () => {
  const map = new Map([[CLOSE_NOTES_KEY, '{bad json']])
  const store = { getItem: (k) => map.get(k), setItem: () => {} }
  assert.deepEqual(readCloseNotes(store), [])

  const store2 = memoryStorage(['ok', 42, null, '  '])
  assert.deepEqual(readCloseNotes(store2), ['ok'])
})
