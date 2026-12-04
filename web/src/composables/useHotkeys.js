/**
 * 固定快捷键（21 号契约 §7.5-7 / T23）。
 *
 *   g k → 总览      g t → 工单中心    g e → 环境与设备    g c → 合规凭证
 *   /   → 聚焦搜索  Esc → 关闭浮层    ?   → 显示快捷键列表
 *
 * 约束：
 *  - `g` 前缀只在 1.2s 内有效，超时自动失效；
 *  - 输入框 / 文本域 / 下拉 / contenteditable 聚焦时**全部禁用**；
 *  - 不做命令面板。
 *
 * 核心是 `createHotkeyHandler`（纯函数、可注入时钟），便于 node --test 覆盖；
 * `installHotkeys` 只负责挂事件。
 */

export const G_PREFIX_MS = 1200

export const HOTKEY_MAP = {
  k: '#/kpi',
  t: '#/tickets',
  e: '#/environment',
  c: '#/credential',
}

export const HOTKEY_LIST = [
  { keys: 'g k', label: '总览' },
  { keys: 'g t', label: '工单中心' },
  { keys: 'g e', label: '环境与设备' },
  { keys: 'g c', label: '合规凭证' },
  { keys: '/', label: '聚焦搜索' },
  { keys: 'Esc', label: '关闭浮层' },
  { keys: '?', label: '显示本列表' },
]

/** 焦点在可编辑控件里时，快捷键全部让位给打字。 */
export function isEditableTarget(target) {
  if (!target || typeof target !== 'object') return false
  const tag = String(target.tagName || '').toUpperCase()
  if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT') return true
  return target.isContentEditable === true
}

/**
 * 生成 keydown 处理器。返回 true 表示已消费该按键。
 * `now` 可注入，便于单测「1.2s 超时」。
 */
export function createHotkeyHandler({
  navigate = () => {},
  focusSearch = () => {},
  onEscape = () => {},
  onHelp = () => {},
  now = () => Date.now(),
} = {}) {
  let gAt = 0

  return function handleKeydown(event) {
    if (!event || event.defaultPrevented) return false
    if (event.ctrlKey || event.metaKey || event.altKey) return false
    if (event.repeat) return false
    if (isEditableTarget(event.target)) return false

    const key = String(event.key || '')
    const lower = key.toLowerCase()
    const at = now()

    if (lower === 'g') {
      gAt = at
      return false
    }

    if (gAt && at - gAt <= G_PREFIX_MS && Object.prototype.hasOwnProperty.call(HOTKEY_MAP, lower)) {
      gAt = 0
      event.preventDefault?.()
      navigate(HOTKEY_MAP[lower])
      return true
    }
    // 超时或按了无关键：前缀作废
    gAt = 0

    if (key === '/') {
      event.preventDefault?.()
      focusSearch()
      return true
    }
    if (key === 'Escape') {
      onEscape()
      return true
    }
    if (key === '?') {
      event.preventDefault?.()
      onHelp()
      return true
    }
    return false
  }
}

/** 挂到 window；返回卸载函数。 */
export function installHotkeys(options = {}) {
  const handler = createHotkeyHandler(options)
  window.addEventListener('keydown', handler)
  return () => window.removeEventListener('keydown', handler)
}
