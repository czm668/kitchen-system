/**
 * 处置快捷片（21 号契约 §7.3 / T17）。
 *
 * `localStorage['kitchen.closeNotes']` 保存最近 5 条去重处置说明：
 *  - 单条截断 40 字；
 *  - 最新在前；
 *  - 关单弹窗最多渲染 4 个 chip；
 *  - 空态不渲染快捷片区。
 *
 * 纯函数 + 可注入 storage，便于 node --test 覆盖（不依赖浏览器）。
 */

export const CLOSE_NOTES_KEY = 'kitchen.closeNotes'
export const CLOSE_NOTES_MAX = 5
export const CLOSE_NOTE_MAX_CHARS = 40
export const CLOSE_NOTE_CHIPS = 4

/** 归一化：折叠空白、去首尾、截断 40 字。空串返回 ''。 */
export function normalizeCloseNote(text) {
  return String(text ?? '').replace(/\s+/g, ' ').trim().slice(0, CLOSE_NOTE_MAX_CHARS)
}

/** 读取列表；损坏 / 非数组 / 非字符串项一律忽略，最多返回 5 条。 */
export function readCloseNotes(storage = globalThis.localStorage) {
  try {
    const raw = storage?.getItem?.(CLOSE_NOTES_KEY)
    if (!raw) return []
    const list = JSON.parse(raw)
    if (!Array.isArray(list)) return []
    return list
      .filter((item) => typeof item === 'string' && item.trim())
      .map((item) => item.trim())
      .slice(0, CLOSE_NOTES_MAX)
  } catch {
    return []
  }
}

/**
 * 关单成功后写入一条：去重（已有则移到最前）、最新在前、超 5 截尾。
 * 返回写入后的列表；空说明不写。
 */
export function pushCloseNote(text, storage = globalThis.localStorage) {
  const value = normalizeCloseNote(text)
  const current = readCloseNotes(storage)
  if (!value) return current
  const next = [value, ...current.filter((item) => item !== value)].slice(0, CLOSE_NOTES_MAX)
  try {
    storage?.setItem?.(CLOSE_NOTES_KEY, JSON.stringify(next))
  } catch {
    // 隐私模式 / 配额满：不阻断关单，返回内存态即可
  }
  return next
}
