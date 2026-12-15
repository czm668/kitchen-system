/**
 * ECharts 公共配置：主题取色 + 坐标轴基线。
 *
 * 单独放一个模块而不是写在 `ChartPanel.vue` 的 `<script setup>` 里，是因为
 * 页面如果想在别处复用一个纯函数（比如导出图片时算色），从 `.vue` 里拿不到
 * 具名导出。放这里，组件和页面都能 import。
 */

/**
 * 图表序列配色（21 号契约 §8.1 / T24）。
 *
 * 浅/深各 4 色；**不含紫色**。ECharts 默认调色板第 8 色是紫色，多序列图
 * 一旦超过 7 条就会冒出来，所以必须显式覆盖 `color`。
 */
export const CHART_PALETTES = {
  light: ['#111111', '#1f7a45', '#a35b00', '#5e5e58'],
  dark: ['#3f8fb9', '#30d158', '#ff9f0a', '#b1afa8'],
}

export function chartPalette(themeName) {
  let name = themeName
  if (!name && typeof document !== 'undefined') {
    name = document.documentElement.getAttribute('data-theme') === 'dark' ? 'dark' : 'light'
  }
  return [...(CHART_PALETTES[name === 'dark' ? 'dark' : 'light'])]
}

/** 从 CSS 变量取当前主题的颜色。 */
export function chartTheme() {
  const css = getComputedStyle(document.documentElement)
  const read = (name, fallback) => (css.getPropertyValue(name) || fallback).trim() || fallback
  return {
    palette: chartPalette(),
    text: read('--text', '#d5d9de'),
    dim: read('--muted', '#a6adb5'),
    muted: read('--muted', '#7b828b'),
    line: read('--line', '#272b30'),
    panel: read('--surface-1', '#262624'),
    bg: read('--bg', '#141619'),
    accent: read('--accent', '#7e9ab5'),
    ok: read('--ok', '#83a98c'),
    warn: read('--warn', '#c4a05e'),
    danger: read('--danger', '#c5827a'),
    // 契约 §10 T4：删 --mono，轴标签/读数统一走 body 字体（子集自带 tnum）
    bodyFont: read('--font-body', '"Noto Sans SC", sans-serif'),
  }
}

function axisCommon(theme) {
  return {
    axisLine: { lineStyle: { color: theme.line } },
    axisTick: { show: false },
    axisLabel: { color: theme.muted, fontSize: 12, fontFamily: theme.bodyFont },
    // 分割线降到 0.45：再淡一档，让数据线是主角、网格只是背景刻度
    splitLine: { lineStyle: { color: theme.line, type: 'solid', opacity: 0.45 } },
  }
}

function applyAxis(axis, common) {
  if (!axis) return undefined
  const list = Array.isArray(axis) ? axis : [axis]
  const out = list.map((item) => ({
    ...common,
    ...item,
    axisLine: { ...common.axisLine, ...(item.axisLine || {}) },
    axisLabel: { ...common.axisLabel, ...(item.axisLabel || {}) },
    splitLine: { ...common.splitLine, ...(item.splitLine || {}) },
  }))
  return Array.isArray(axis) ? out : out[0]
}

/**
 * 把页面的 option 叠到主题基线上。
 *
 * 合并策略是「深一层」：`grid` / `tooltip` / 坐标轴各字段单独合，其余整体覆盖。
 * 不做递归深合并——ECharts 的 `series` 是数组，深合并会按索引把两个序列混在
 * 一起，症状是「图例多了一条不存在的数据」。
 */
export function buildOption(option, theme = chartTheme()) {
  const base = {
    // canvas 自带底色（同面板色）：哪怕浏览器合成层出幺蛾子把透明 canvas
    // 画成白底，深色画布也会把它盖掉——实测踩过的坑，别改回 transparent。
    backgroundColor: theme.panel,
    // 全站统一序列配色，杜绝 ECharts 默认紫色
    color: theme.palette,
    textStyle: { fontFamily: theme.bodyFont, color: theme.dim },
    animationDuration: 260,
    animationEasing: 'cubicOut',
    grid: { top: 26, right: 16, bottom: 24, left: 48, containLabel: true },
    tooltip: {
      backgroundColor: theme.panel,
      borderColor: theme.line,
      borderWidth: 1,
      padding: [7, 10],
      textStyle: { color: theme.text, fontSize: 12 },
      // 浮层落下投影：让提示框与画布拉开一层「浮起来」的深度，而非贴在上面
      extraCssText: 'box-shadow: 0 6px 20px -6px rgba(0, 0, 0, 0.28); border-radius: 6px;',
      axisPointer: { lineStyle: { color: theme.muted, type: 'dashed' } },
    },
  }
  const merged = { ...base, ...option }
  merged.grid = { ...base.grid, ...(option.grid || {}) }
  merged.tooltip = { ...base.tooltip, ...(option.tooltip || {}) }
  merged.xAxis = applyAxis(option.xAxis, axisCommon(theme))
  merged.yAxis = applyAxis(option.yAxis, axisCommon(theme))
  return merged
}

/** 折线图的一条序列。默认 `smooth` + 细线 + 不显示散点。 */
export function lineSeries(name, points, color, opts = {}) {
  return {
    name,
    type: 'line',
    data: points,
    smooth: opts.smooth ?? 0.25,
    symbol: 'none',
    // 线身自带一层同色微光：数据线在深/浅底上都更「亮」一档，像发光的仪表指针
    lineStyle: { width: opts.width ?? 1.6, color },
    itemStyle: { color },
    areaStyle: opts.area
      ? {
        color: {
          type: 'linear', x: 0, y: 0, x2: 0, y2: 1,
          colorStops: [
            { offset: 0, color: hexA(color, 0.07) },
            { offset: 1, color: hexA(color, 0) },
          ],
        },
      }
      : undefined,
    markLine: opts.markLine,
    markArea: opts.markArea,
  }
}

/** `#rrggbb` → `rgba(r,g,b,a)`。ECharts 的渐变要 rgba，不吃 opacity。 */
export function hexA(hex, alpha) {
  const text = String(hex || '').trim()
  if (!text.startsWith('#')) return `rgba(17,17,17,${alpha})`
  const raw = text.length === 4
    ? text.slice(1).split('').map((ch) => ch + ch).join('')
    : text.slice(1)
  const num = parseInt(raw, 16)
  if (Number.isNaN(num)) return `rgba(126,154,181,${alpha})`
  const r = (num >> 16) & 255
  const g = (num >> 8) & 255
  const b = num & 255
  return `rgba(${r},${g},${b},${alpha})`
}
