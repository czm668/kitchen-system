/**
 * 主题切换的运动包装。
 *
 * `document.startViewTransition` 让整站换色走一次交叉溶解，而不是 460 个
 * 自定义属性同帧硬跳。特性检测 + reduced-motion 双重降级：不支持或用户
 * 声明减少动态效果时直接同步应用，行为与旧版一致。
 */
export function prefersReducedMotion() {
  return Boolean(window.matchMedia?.('(prefers-reduced-motion: reduce)').matches)
}

export function withViewTransition(mutate) {
  if (prefersReducedMotion() || typeof document.startViewTransition !== 'function') {
    mutate()
    return
  }
  document.startViewTransition(mutate)
}

/** 读写 data-theme 属性（App.vue 与登录页共用同一套约定）。 */
export function applyThemeAttr(value) {
  const root = document.documentElement
  if (value === 'dark') root.setAttribute('data-theme', 'dark')
  else root.removeAttribute('data-theme')
}
