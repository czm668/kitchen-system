<script setup>
/**
 * 行内说明「?」气泡（视觉减负的核心件）。
 *
 * 把一段次要说明/口径从「常显的一整行字」收成一个「?」小图标：默认页面只剩图标，
 * 悬停或点击才展开气泡。既减字，又不丢信息。
 *
 * 无障碍：按钮带 aria-label / aria-expanded；桌面悬停即开，触摸/键盘点击切换，
 * Esc 关闭，点气泡外关闭。气泡用 role=tooltip。
 */
import { onBeforeUnmount, onMounted, ref } from 'vue'

const props = defineProps({
  text: { type: String, required: true },
  label: { type: String, default: '查看说明' },
})

const root = ref(null)
const open = ref(false)
const pinned = ref(false)

function toggle() {
  pinned.value = !pinned.value
  open.value = pinned.value
}
function enter() {
  open.value = true
}
function leave() {
  if (!pinned.value) open.value = false
}
function close() {
  pinned.value = false
  open.value = false
}
function onDocPointer(event) {
  if (root.value && !root.value.contains(event.target)) close()
}

onMounted(() => document.addEventListener('pointerdown', onDocPointer))
onBeforeUnmount(() => document.removeEventListener('pointerdown', onDocPointer))
</script>

<template>
  <span ref="root" class="ih" @mouseenter="enter" @mouseleave="leave">
    <button
      type="button"
      class="ih-btn"
      :aria-label="label"
      :aria-expanded="open"
      @click="toggle"
      @keydown.esc="close"
    >?</button>
    <Transition name="fade">
      <span v-if="open" class="ih-pop" role="tooltip">{{ props.text }}</span>
    </Transition>
  </span>
</template>

<style scoped>
.ih { position: relative; display: inline-flex; vertical-align: middle; }
.ih-btn {
  width: 18px;
  height: 18px;
  border-radius: 50%;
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
.ih-pop {
  position: absolute;
  top: calc(100% + 6px);
  right: 0;
  width: max-content;
  max-width: min(320px, 72vw);
  padding: 9px 11px;
  background: var(--surface-1);
  border: 1px solid var(--line);
  border-radius: var(--radius);
  box-shadow: var(--shadow-float);
  color: var(--text);
  font-size: var(--fs-1);
  line-height: 1.6;
  text-align: left;
  z-index: 60;
}
</style>