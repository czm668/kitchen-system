export function snapshot(value) {
  if (Array.isArray(value)) return `[${value.map(snapshot).join(',')}]`
  if (value && typeof value === 'object') {
    return `{${Object.keys(value).sort().map((key) =>
      `${JSON.stringify(key)}:${snapshot(value[key])}`).join(',')}}`
  }
  return JSON.stringify(value) ?? 'null'
}

export function isDirtySnapshot(value, saved) {
  return snapshot(value) !== saved
}

// 页面只需登记“是否脏”；路由与浏览器离开共用同一套判断和文案。
const leaveGuards = new Set()

export function registerDirtyGuard(isDirty, message = '当前有未保存的修改，确定放弃并离开吗？') {
  const guard = () => (typeof isDirty === 'function' ? Boolean(isDirty()) : false)
  const entry = { guard, message }
  leaveGuards.add(entry)
  return () => leaveGuards.delete(entry)
}

export function hasDirtyDraft() {
  return [...leaveGuards].some(({ guard }) => guard())
}

export function confirmDirtyLeave() {
  const messages = [...leaveGuards].filter(({ guard }) => guard()).map(({ message }) => message)
  if (!messages.length) return true
  return typeof window === 'undefined' || window.confirm(`${messages.join('\n')}\n\n确定放弃未保存修改并离开吗？`)
}
