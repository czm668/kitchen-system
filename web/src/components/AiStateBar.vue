<script setup>
/**
 * AI 状态机可视化（21 号契约 §3 / §10 T20）。
 *
 * 5 态：UNCONFIGURED → PREFLIGHT → ONLINE_READY → DEGRADED → CIRCUIT_OPEN。
 * 高 40px 单行：左侧 5 个步骤点 + 当前态文字，右侧降级/熔断原因。
 * **降级必须显示原因文字**（禁止仅靠颜色传状态）。
 */
import { computed } from 'vue'
import { AI_STATES, aiStateIndex, aiStateMeta, normalizeAiState } from '../utils/aiState'

const props = defineProps({
  state: { type: String, default: 'UNCONFIGURED' },
  /** 降级 / 熔断原因；为空时回落到该态的默认说明 */
  reason: { type: String, default: '' },
})

const activeIndex = computed(() => aiStateIndex(props.state))
const meta = computed(() => aiStateMeta(props.state))
const tone = computed(() => normalizeAiState(props.state).toLowerCase())
const text = computed(() => props.reason || meta.value.hint)
</script>

<template>
  <div class="ai-bar" :class="tone" role="group" aria-label="AI Provider 状态机">
    <ol class="steps">
      <li
        v-for="(item, index) in AI_STATES" :key="item.key"
        :class="{ active: index === activeIndex, past: index < activeIndex }"
        :aria-current="index === activeIndex ? 'step' : undefined"
        :title="item.hint"
        :aria-label="`${item.label}${index === activeIndex ? '（当前）' : ''}`"
      >
        <span class="step-dot" aria-hidden="true"></span>
        <span class="step-label">{{ item.label }}</span>
      </li>
    </ol>
    <span class="spacer"></span>
    <span class="current">当前：{{ meta.label }}</span>
    <span class="reason" :title="text">{{ text }}</span>
  </div>
</template>

<style scoped>
.ai-bar {
  height: 40px;
  min-height: 40px;
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  padding: 0 var(--sp-3);
  background: var(--surface-2);
  border-radius: var(--radius);
  font-size: var(--fs-1);
  color: var(--muted);
  overflow: hidden;
}
.steps {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  list-style: none;
  margin: 0;
  padding: 0;
  flex: none;
}
.steps li {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  white-space: nowrap;
}
.steps li + li::before {
  content: '';
  width: 12px;
  height: 1px;
  background: var(--line);
  margin-right: 2px;
}
.step-dot {
  width: 8px;
  height: 8px;
  border-radius: 50%;
  border: 1px solid var(--line);
  background: transparent;
  flex: none;
  box-sizing: border-box;
}
.steps li.past .step-dot { background: var(--muted); border-color: var(--muted); opacity: 0.6; }
.steps li.active .step-dot { background: var(--accent); border-color: var(--accent); }
.step-label { color: var(--muted); }
.steps li.active .step-label { color: var(--text); font-weight: 600; }
.spacer { flex: 1; min-width: 0; }
.current { color: var(--text); font-weight: 600; flex: none; }
.reason {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
/* 状态色只用于圆点；文字始终存在，色觉无障碍。 */
.ai-bar.unconfigured { background: var(--surface-2); }
.ai-bar.online_ready .steps li.active .step-dot { background: var(--ok); border-color: var(--ok); }
.ai-bar.degraded .steps li.active .step-dot { background: var(--warn); border-color: var(--warn); }
.ai-bar.circuit_open .steps li.active .step-dot { background: var(--danger); border-color: var(--danger); }
.ai-bar.degraded .reason { color: var(--warn-ink); }
.ai-bar.circuit_open .reason { color: var(--danger-ink); }

@media (max-width: 767px) {
  .ai-bar { gap: var(--sp-1); }
  .step-label { display: none; }
  .steps { gap: var(--sp-1); }
  .steps li + li::before { width: 6px; }
}
</style>
