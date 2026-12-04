<script setup>
/**
 * ThresholdBar · 阈值量程条（21 号契约 §5 D2 / T14b）
 *
 * 量程条是「事实」不是「事件」：读数变化时立即落终值，**完全无动效**。
 * 规格：高 4px、底 --surface-2、填充 transform:scaleX（禁改 width）、
 * 阈值刻度线 2px 用 color-mix 派生（不新增 token）、越阈值填充切 warn/danger
 * 并必须配文字（cause.overText，禁止仅靠颜色）。
 */
const props = defineProps({
  fill: { type: Number, default: 0 },   // 0–100 填充百分比
  tick: { type: Number, default: 0 },   // 0–100 阈值位置
  tone: { type: String, default: 'ok' },// ok | warn | danger
  overText: { type: String, default: '' },
})
</script>

<template>
  <div class="threshold-wrap">
    <div class="reading-track" role="img"
         :aria-label="overText ? `读数超阈值：${overText}` : '读数在量程内'">
      <span class="fill" :class="tone" :style="{ transform: `scaleX(${Math.max(0, Math.min(100, fill)) / 100})` }"></span>
      <span v-if="tick > 0" class="tick" :style="{ left: `${Math.max(0, Math.min(100, tick))}%` }"></span>
    </div>
    <span v-if="overText" class="over-text">{{ overText }}</span>
  </div>
</template>

<style scoped>
.threshold-wrap { display: flex; flex-direction: column; gap: var(--sp-1); width: 100%; }
/* 高 4px，底 --surface-2；overflow 隐藏 scaleX 越界部分 */
.reading-track {
  position: relative; height: 4px; width: 100%;
  background: var(--surface-2);
  overflow: hidden;
}
.fill {
  position: absolute; inset: 0;
  transform-origin: left center;
  background: var(--muted);
  /* 无 transition：刻度是事实，读数跳动立即落终值 */
}
.fill.ok { background: var(--ok); }
.fill.warn { background: var(--warn); }
.fill.danger { background: var(--danger); }
/* 阈值线 2px，color-mix 派生，不新增 token */
.tick {
  position: absolute; top: 0; bottom: 0; width: 2px;
  /* fallback：不支持 color-mix 的浏览器会**丢弃整条声明**，
     background 回到初始值 transparent -> 阈值刻度线完全消失。
     先给一条普通色，旧浏览器退化成可见的灰色刻度线，
     支持 color-mix 的浏览器用后一条覆盖它（CSS 层叠，后者胜）。
     选 --muted：浅色 #6e6c64 / 深色 #b1afa8，两个主题下都能看清。 */
  background: var(--muted);
  background: color-mix(in srgb, var(--text) 55%, transparent);
  z-index: 1;
}
.over-text { font-size: var(--fs-1); color: var(--danger-ink); }
</style>
