<script setup>
/**
 * 行内说明「?」气泡（视觉减负的核心件）。
 *
 * 把一段次要说明/口径从「常显的一整行字」收成一个「?」小图标：默认页面只剩图标，
 * 悬停或点击才展开气泡。既减字，又不丢信息。
 *
 * ## 为什么用 Teleport + fixed（而不是行内 absolute）
 *
 * 行内 absolute 浮层会被父级 `overflow:hidden` 裁掉，或被后面同级内容压住——
 * 就会出现「? 展开的字幅被遮挡」。所以浮层 Teleport 到 body、`position:fixed`，
 * 按按钮实时的 rect 计算位置：靠近视口下缘自动翻到上方，左右夹边不溢出，
 * z-index 提到最上层。这样无论放在哪个面板/表格里都不会再被裁或压。
 *
 * 无障碍：按钮带 aria-label / aria-expanded；桌面悬停即开，触摸/键盘点击切换，
 * Esc 关闭，点气泡外关闭；浮层 role=tooltip。
 */
import { nextTick, onBeforeUnmount, onMounted, reactive, ref } from 'vue'

const props = defineProps({
  text: { type: String, required: true },
  label: { type: String, default: '查看说明' },
})

const root = ref(null)
const btn = ref(null)
const popEl = ref(null)
const open = ref(false)
const pinned = ref(false)
const pos = reactive({ top: 0, left: 0, width: 0, below: true })
const ready = ref(false)
let closeTimer = 0

function cancelClose() {
  if (closeTimer) { clearTimeout(closeTimer); closeTimer = 0 }
}
function scheduleClose() {
  cancelClose()
  if (pinned.value) return
  closeTimer = window.setTimeout(() => { open.value = false; ready.value = false; closeTimer = 0 }, 160)
}
function place() {
  const b = btn.value?.getBoundingClientRect()
  if (!b) return
  const vw = window.innerWidth
  const vh = window.innerHeight
  const M = 12
  const width = Math.min(340, Math.max(200, vw - M * 2))
  let left = b.left
  left = Math.max(M, Math.min(left, vw - width - M))
  // 先把最终宽度落到元素上，再量高度：否则首帧 width 还是 0，文字竖排把高度撑爆，
  // 浮层会被误判到上方/异位——这正是「刚开始会偏移」的根因。
  if (popEl.value) popEl.value.style.width = width + 'px'
  const ph = popEl.value?.offsetHeight || 120
  let below = true
  let top = b.bottom + 8
  if (top + ph > vh - M) { below = false; top = Math.max(M, b.top - ph - 8) }
  pos.below = below
  pos.top = top
  pos.left = left
  pos.width = width
}
async function reveal() {
  open.value = true
  ready.value = false          // 先以不可见状态挂载，避免首帧闪到视口左上角 (0,0)
  await nextTick()
  place()                      // 量到真实高度后定位
  ready.value = true           // 定位完成才显形
  // 字体/换行可能在下一帧才最终稳定，补一次校正，确保不再回跳
  requestAnimationFrame(() => { if (open.value) place() })
}
async function enter() {
  cancelClose()
  if (!open.value) await reveal()
  else { await nextTick(); place() }
}
function leave() { scheduleClose() }
async function toggle() {
  pinned.value = !pinned.value
  if (pinned.value) await reveal()
  else close()
}
function close() {
  pinned.value = false
  open.value = false
  ready.value = false
}
function onDocPointer(event) {
  if (root.value && !root.value.contains(event.target)
      && !(popEl.value && popEl.value.contains(event.target))) close()
}
function onViewport() { if (open.value) place() }

onMounted(() => {
  document.addEventListener('pointerdown', onDocPointer)
  window.addEventListener('scroll', onViewport, true)
  window.addEventListener('resize', onViewport)
})
onBeforeUnmount(() => {
  document.removeEventListener('pointerdown', onDocPointer)
  window.removeEventListener('scroll', onViewport, true)
  window.removeEventListener('resize', onViewport)
  cancelClose()
})
</script>

<template>
  <span ref="root" class="ih" @mouseenter="enter" @mouseleave="leave">
    <button
      ref="btn"
      type="button"
      class="ih-btn"
      :aria-label="label"
      :aria-expanded="open"
      @click="toggle"
      @keydown.esc="close"
    >?</button>
    <Teleport to="body">
      <Transition name="ih-fade">
        <span
          v-if="open"
          ref="popEl"
          class="ih-pop"
          :class="{ above: !pos.below, ready }"
          role="tooltip"
          :style="{ top: pos.top + 'px', left: pos.left + 'px', width: pos.width + 'px' }"
          @mouseenter="enter"
          @mouseleave="leave"
        >{{ props.text }}</span>
      </Transition>
    </Teleport>
  </span>
</template>

<style scoped>
.ih { position: relative; display: inline-flex; vertical-align: middle; }
.ih-btn {
  width: 18px;
  height: 18px;
  border-radius: 0;
  border: 1px solid var(--line);
  background: var(--surface-2);
  color: var(--muted);
  font-size: 11px;
  font-weight: 700;
  line-height: 1;
  cursor: help;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  padding: 0;
}
.ih-btn:hover { color: var(--accent-ink); border-color: var(--accent-line); }
.ih-btn:focus-visible { outline: 2px solid var(--focus-ring-color, var(--accent)); outline-offset: 2px; }
.ih-pop {
  position: fixed;
  z-index: 9999;
  padding: 10px 12px;
  background: var(--surface-1);
  border: 1px solid var(--line);
  border-radius: var(--radius);
  box-shadow: var(--shadow-float);
  color: var(--text);
  font-size: var(--fs-1);
  line-height: 1.6;
  text-align: left;
  white-space: normal;
  overflow-wrap: anywhere;
  visibility: hidden;          /* 定位完成前不可见，杜绝闪烁 */
}
.ih-pop.ready { visibility: visible; }
/* 小箭头：不遮挡文字，指向触发按钮一侧 */
.ih-pop::after {
  content: '';
  position: absolute;
  width: 10px;
  height: 10px;
  background: var(--surface-1);
  border: 1px solid var(--line);
  transform: rotate(45deg);
}
.ih-pop:not(.above)::after { top: -6px; left: 16px; border-right: none; border-bottom: none; }
.ih-pop.above::after { bottom: -6px; left: 16px; border-left: none; border-top: none; }
.ih-fade-enter-active,
.ih-fade-leave-active { transition: opacity 0.12s ease, transform 0.12s ease; }
.ih-fade-enter-from,
.ih-fade-leave-to { opacity: 0; transform: translateY(-2px); }
</style>