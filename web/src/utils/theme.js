/**
 * 主题切换的运动包装。
 *
 * 历史教训（2026-12-05/06 预览面板两度实踩）：这里曾经用
 * `document.startViewTransition` 给切页/换色做交叉溶解动画，但在嵌入式
 * 面板（CDP WebView）里过渡的 update 回调可能被无限推迟、
 * `::view-transition` 伪元素盖住整页拦截点击——表现为「hash 变了视图不切 /
 * 换色后整页空白无响应，刷新才恢复」。看门狗 + skipTransition 兜底在该
 * 环境下同样不可靠，最终整体弃用 View Transitions：
 * **功能正确性绝不依赖渲染器产帧**，状态一律同步应用，宁可没有动画。
 */
export function prefersReducedMotion() {
  return Boolean(window.matchMedia?.('(prefers-reduced-motion: reduce)').matches)
}

/** 读写 data-theme 属性（App.vue 与登录页共用同一套约定）。 */
export function applyThemeAttr(value) {
  const root = document.documentElement
  if (value === 'dark') root.setAttribute('data-theme', 'dark')
  else root.removeAttribute('data-theme')
}
