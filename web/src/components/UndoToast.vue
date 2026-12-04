<script setup>
/**
 * UndoToast · 5 秒撤销条（21 号契约 §3 / §5 D1）
 *
 * 仅覆盖「接单」这类纯状态位写操作。5s 倒计时用 transform:scaleX（禁改 width），
 * 进入 220ms --ease-inout（opacity + translateY 8→0）；reduced-motion 下直接出现、
 * 倒计时改静态、撤销功能完整。移动端底边距 = Tab 栏高 + --sp-3，不遮挡底部 Tab。
 */
import { onBeforeUnmount, ref, watch } from 'vue'

const props = defineProps({
  show: { type: Boolean, default: false },
  message: { type: String, default: '' },
  duration: { type: Number, default: 5000 },
})
const emit = defineEmits(['undo', 'expired'])

const progress = ref(1)
let raf = null
let start = 0

function tick(t) {
  const k = Math.min(1, (t - start) / props.duration)
  progress.value = 1 - k
  if (k < 1) raf = requestAnimationFrame(tick)
  else emit('expired')
}
watch(() => props.show, (on) => {
  if (raf) { cancelAnimationFrame(raf); raf = null }
  if (on) { progress.value = 1; start = performance.now(); raf = requestAnimationFrame(tick) }
})
onBeforeUnmount(() => { if (raf) cancelAnimationFrame(raf) })

function onUndo() {
  if (raf) { cancelAnimationFrame(raf); raf = null }
  emit('undo')
}
</script>

<template>
  <Transition name="undo">
    <div v-if="show" class="undo-toast" role="status">
      <span class="undo-msg">{{ message }}</span>
      <button type="button" class="undo-btn" @click="onUndo">撤销</button>
      <span class="undo-progress" :style="{ transform: `scaleX(${progress})` }" aria-hidden="true"></span>
    </div>
  </Transition>
</template>

<style scoped>
.undo-toast {
  position: fixed; z-index: var(--z-toast);
  left: 50%; transform: translateX(-50%);
  bottom: calc(var(--tabbar-h) + var(--sp-3));
  width: min(420px, 92vw);
  min-height: 44px; max-height: 64px;
  display: flex; align-items: center; gap: var(--sp-3);
  padding: var(--sp-2) var(--sp-3);
  background: var(--surface-1);
  border: 1px solid var(--line);
  border-radius: var(--radius);
  box-shadow: var(--shadow-float);
  overflow: hidden;
}
.undo-msg { flex: 1; min-width: 0; font-size: var(--fs-2); line-height: 1.4; }
.undo-btn {
  flex: none; min-height: 44px; padding: 0 var(--sp-3);
  border: none; background: none; color: var(--accent-ink);
  font-size: var(--fs-2); font-weight: 600; cursor: pointer;
}
.undo-btn:active { opacity: 0.78; }
/* 5s 进度条：4px 高，transform:scaleX，无 width 动画 */
.undo-progress {
  position: absolute; left: 0; right: 0; bottom: 0; height: 3px;
  transform-origin: left center; background: var(--accent);
}
/* 进入 220ms --ease-inout，仅 no-preference */
@media (prefers-reduced-motion: no-preference) {
  .undo-enter-active { transition: opacity var(--dur-2) var(--ease-inout), transform var(--dur-2) var(--ease-inout); }
  .undo-leave-active { transition: opacity var(--dur-1) var(--ease-in); }
  .undo-enter-from { opacity: 0; transform: translateX(-50%) translateY(8px); }
  .undo-leave-to { opacity: 0; }
}
</style>
