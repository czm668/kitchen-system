<script setup>
/**
 * 读数可信度标记（21 号契约 §3 / §7.5-5 / T16）。
 *
 * 8px 圆点 + `--fs-1` 文字。四态：
 *   live      实心      实时（≤5s）
 *   delayed   半实心    延迟（5–60s）/ 轮询 / 重连
 *   offline   空心      离线（>60s / 通道关闭）
 *   simulated 斜纹 + warn 模拟信号（控制页演示注入）
 *
 * **语义色必须配文字**（色觉无障碍）：圆点承载颜色，右侧文字承载语义。
 * 默认从全局 live store 推导；需要更细粒度时由调用方显式传 `state` / `stale`。
 */
import { computed } from 'vue'
import { injecting, live } from '../stores/live'

const props = defineProps({
  /** 显式状态，优先于自动推导：live | delayed | offline | simulated */
  state: { type: String, default: '' },
  /** 该读数自身是否过期（页面层的 stale 标记） */
  stale: { type: Boolean, default: false },
  /** 覆盖默认文字；默认用语义词 */
  text: { type: String, default: '' },
  /** 额外提示（title），不参与可见语义 */
  hint: { type: String, default: '' },
})

const STATE_TEXT = {
  live: '实时',
  delayed: '延迟',
  offline: '离线',
  simulated: '模拟',
}

const resolved = computed(() => {
  if (props.state && STATE_TEXT[props.state]) return props.state
  if (injecting.value) return 'simulated'
  const conn = live.connection
  if (conn === 'offline' || conn === 'closed' || conn === 'idle') return 'offline'
  if (props.stale || conn === 'polling' || conn === 'reconnecting') return 'delayed'
  return 'live'
})

const word = computed(() => props.text || STATE_TEXT[resolved.value])
const title = computed(() => props.hint || `${word.value}数据`)
</script>

<template>
  <span class="cred" :class="resolved" :title="title">
    <span class="cred-dot" aria-hidden="true"></span>
    <span class="cred-text">{{ word }}</span>
  </span>
</template>

<style scoped>
.cred {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  font-size: var(--fs-1);
  line-height: 1.4;
  color: var(--muted);
  white-space: nowrap;
  flex: none;
}
.cred-dot {
  width: 8px;
  height: 8px;
  border-radius: 50%;
  flex: none;
  background: var(--muted);
  box-sizing: border-box;
}
.cred.live .cred-dot { background: var(--ok); }
.cred.delayed .cred-dot { background: var(--warn); opacity: 0.55; }
.cred.offline .cred-dot { background: transparent; border: 1px solid var(--muted); }
.cred.simulated .cred-dot {
  background: repeating-linear-gradient(45deg, var(--warn) 0 2px, transparent 2px 4px);
  border: 1px solid var(--warn);
}
.cred.simulated .cred-text { color: var(--warn-ink); }
</style>
