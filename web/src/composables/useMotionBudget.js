/**
 * 动效预算仲裁器（21 号契约 §6 / T15）。
 *
 * 同一时刻最多 2 个元素处于值变化动画中。模块级计数器而不是组件内计数器：
 * 预算是**整屏共享**的资源，两个组件各自持有计数器时合计能跑到 4 个。
 *
 * 调用约定：
 *   if (!acquire()) { 直接落终值; return }
 *   启动动画，并在 animationend / 超时回调里 release()
 *
 * 拿不到预算时**不得启动动画**——降级是「立刻显示最终值」，不是「排队等待」。
 */

export const MOTION_LIMIT = 2

/** flash 限频：同一元素两次 flash 之间至少 10 秒（契约 §6）。 */
export const FLASH_MIN_MS = 10_000

let active = 0
const lastFlash = new Map()

/** 当前占用数（只读，测试与调试用）。 */
export function activeMotions() {
  return active
}

/**
 * 申请一个动画名额。成功 `active + 1` 返回 true；已满返回 false。
 * 返回 false 的调用方必须直接落终值，不得启动动画。
 */
export function acquire() {
  if (active >= MOTION_LIMIT) return false
  active += 1
  return true
}

/** 释放一个名额。多调不会把计数压成负数（防御调用方重复 release）。 */
export function release() {
  if (active > 0) active -= 1
}

/**
 * 带预算执行：拿到名额才跑 `start`（参数是 release 回调），否则直接跑
 * `fallback`（落终值）。返回是否启动了动画。
 */
export function withBudget(start, fallback) {
  if (!acquire()) {
    if (typeof fallback === 'function') fallback()
    return false
  }
  if (typeof start === 'function') start(release)
  else release()
  return true
}

/**
 * flash 限频判定。同一 `key` 在 10 秒内只允许闪一次。
 * `now` 参数只为测试可注入，业务调用不传。
 */
export function shouldFlash(key, now = Date.now()) {
  const last = lastFlash.get(key)
  if (last !== undefined && now - last < FLASH_MIN_MS) return false
  lastFlash.set(key, now)
  return true
}

/** 清空全部状态（单测隔离用；业务代码不调用）。 */
export function resetMotionBudget() {
  active = 0
  lastFlash.clear()
}
