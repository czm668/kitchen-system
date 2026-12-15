<script setup>
/**
 * SafetyBand · 安全结论带（21 号契约 §3 / §4.2）
 *
 * 全站唯一的安全结论出口，6 态：ok / warn / danger / plain / idle / partial。
 * 核心规则：
 *  - **无事态（ok/plain）禁止渲染主按钮**——没有事就不该有可点的动作。
 *  - **有事态（warn/danger）为 4 节点纵向因果链**：
 *      ① 异常读数（带 ThresholdBar 量程条，已越阈值）
 *      → ② 保护动作
 *      → ③ 产生工单（含超时时长）
 *      → ④ 处置主按钮（焦点在链末端：该做什么，而不是原因）
 *    节点间用 1px --line 连接，表达「因为 → 所以」，禁止横排成并列卡片。
 *  - 巨数完全禁止动画（焦点动了就丢焦点）。
 *  - 全页只有这里一个 aria-live（结论句）。
 *
 * 数据由 KpiView 用 deriveSafetyState + telemetry 计算后传入；组件本身不做
 * 口径计算，避免「主卡说 3、表格说 4」。
 */
import { computed } from 'vue'
import Icon from './Icon.vue'
import ThresholdBar from './ThresholdBar.vue'

const props = defineProps({
  tone: { type: String, default: 'plain' },        // ok | warn | danger | plain | idle | partial
  title: { type: String, default: '' },
  text: { type: String, default: '' },
  count: { type: [Number, String], default: null },// 巨数（如待办数），null 不渲染
  countLabel: { type: String, default: '' },        // 巨数单位/说明
  loading: { type: Boolean, default: false },
  partial: { type: Boolean, default: false },
  // 有事态因果链：全部可选，只有危险/警告态且有数据时才渲染
  cause: { type: Object, default: null },   // {label, value, unit, fill, tick, overText}
  action: { type: String, default: '' },     // ② 保护动作
  ticket: { type: Object, default: null },   // ③ {id, overdueText}
  actionLabel: { type: String, default: '' },// ④ 主按钮文案
  disabled: { type: Boolean, default: false },
})
const emit = defineEmits(['act'])

/** 有事态：警告/危险，且具备因果链数据 */
const incident = computed(() =>
  !props.loading && !props.partial &&
  (props.tone === 'warn' || props.tone === 'danger') &&
  (props.cause || props.ticket || props.action))
/** 无事态：不渲染任何主按钮 */
const showAction = computed(() => incident.value && !!props.actionLabel)

const stateLabel = computed(() => ({
  ok: '正常', warn: '注意', danger: '异常', plain: '提示', idle: '未连接', partial: '部分',
}[props.tone] || '提示'))
</script>

<template>
  <section class="safety-band" :class="[tone, { incident }]" aria-labelledby="safety-title">
    <div v-if="loading" class="sb-loading" aria-busy="true" aria-label="正在取得安全状态">
      <div class="skeleton sk-line sk-1"></div>
      <div class="skeleton sk-num"></div>
      <div class="skeleton sk-line sk-2"></div>
      <div class="skeleton sk-line sk-3"></div>
    </div>

    <template v-else>
      <div class="conclusion">
        <span class="state-dot" :class="tone" aria-hidden="true"></span>
        <span class="state-word">{{ stateLabel }}</span>
        <h2 id="safety-title" class="title" aria-live="polite">{{ title }}</h2>
      </div>

      <div v-if="incident" class="sb-console" :class="{ single: !cause }">
        <div v-if="cause" class="sb-gauge">
          <div class="gauge-k">触发读数</div>
          <div class="gauge-v num">{{ cause.value }}<span v-if="cause.unit" class="unit">{{ cause.unit }}</span></div>
          <div class="gauge-meta">
            <span class="gauge-l">{{ cause.label }}</span>
            <span v-if="cause.overText" class="cause-over">{{ cause.overText }}</span>
          </div>
          <ThresholdBar v-if="cause.fill != null" :fill="cause.fill" :tick="cause.tick"
                        :tone="tone" :over-text="cause.overText" />
        </div>
        <div class="sb-flow">
          <div v-if="action" class="flow-step">
            <div class="flow-k">保护动作</div>
            <div class="flow-v">{{ action }}</div>
          </div>
          <div v-if="ticket" class="flow-step">
            <div class="flow-k">关联工单</div>
            <div class="flow-v">工单 #{{ ticket.id }}<span v-if="ticket.overdueText" class="overdue">{{ ticket.overdueText }}</span></div>
          </div>
          <div v-if="showAction" class="flow-act">
            <button type="button" class="btn primary act-btn" :disabled="disabled" @click="emit('act')">
              {{ actionLabel }}
            </button>
          </div>
        </div>
      </div>

      <div v-else class="idle-body">
        <div v-if="count != null" class="giant num">{{ count }}<span v-if="countLabel" class="unit">{{ countLabel }}</span></div>
        <p class="text">{{ text }}</p>
        <div v-if="partial" class="partial-note">部分数据未取得，结论可能不完整。</div>
      </div>
    </template>
  </section>
</template>


<style scoped>
/* SafetyBand · 瑞士结论带
   边界由左侧 6px 实色条承担；模板文案不变，颜色只表达语义。 */
.safety-band {
  position: relative;
  display: flex;
  flex-direction: column;
  gap: var(--sp-3);
  padding: 24px 24px 24px 30px;
  background: var(--surface-1);
  border: 0;
  border-radius: 0;
  box-shadow: inset 6px 0 0 var(--ink-line);
  overflow: hidden;
}
.safety-band::before { content: none; }
.safety-band.warn { box-shadow: inset 6px 0 0 var(--warn); }
.safety-band.danger { box-shadow: inset 6px 0 0 var(--danger); }
.safety-band.incident { gap: var(--sp-3); padding: 20px 24px 20px 30px; }

.conclusion { display: flex; align-items: center; gap: 12px; flex-wrap: wrap; }
.state-dot { width: 10px; height: 10px; border-radius: 0; flex: none; background: var(--muted); box-shadow: none; }
.state-dot.ok { background: var(--ok); }
.state-dot.warn { background: var(--warn); }
.state-dot.danger { background: var(--danger); }

.state-word {
  font-size: 11px;
  font-weight: 800;
  letter-spacing: 0.18em;
  align-self: center;
  padding: 4px 9px;
  border-radius: 0;
  background: var(--ink-line);
  color: var(--surface-1);
}
.safety-band.warn .state-word { background: var(--warn); color: #fff; }
.safety-band.danger .state-word { background: var(--danger); color: var(--on-danger); }

.title {
  font-family: var(--font-heading);
  font-size: clamp(26px, 2.6vw, 40px);
  font-weight: 800;
  line-height: 1.05;
  text-wrap: balance;
  letter-spacing: -0.04em;
}
.safety-band.danger .title { color: var(--danger-ink); }
.safety-band.warn .title { color: var(--warn-ink); }
.safety-band.incident .title { font-size: clamp(22px, 2vw, 28px); }

.sb-console {
  display: grid;
  grid-template-columns: minmax(0, 1.1fr) minmax(0, 1fr);
  gap: var(--sp-4);
  align-items: stretch;
}
.sb-console.single { grid-template-columns: minmax(0, 1fr); }
@media (max-width: 900px) { .sb-console { grid-template-columns: minmax(0, 1fr); } }

.sb-gauge {
  display: flex;
  flex-direction: column;
  gap: 8px;
  padding: 16px 18px;
  border-radius: 0;
  background: var(--bg);
  border: 1px solid var(--line);
  box-shadow: none;
}
.gauge-k {
  font-size: 11px;
  letter-spacing: 0.16em;
  font-weight: 700;
  text-transform: uppercase;
  color: var(--muted);
}
.gauge-v {
  font-size: clamp(48px, 5vw, 72px);
  font-weight: 800;
  letter-spacing: -0.045em;
  line-height: 1;
  font-variant-numeric: tabular-nums;
}
.safety-band.danger .gauge-v { color: var(--danger-ink); }
.safety-band.warn .gauge-v { color: var(--warn-ink); }
.gauge-meta { display: flex; align-items: baseline; gap: var(--sp-2); flex-wrap: wrap; }
.gauge-l { font-size: var(--fs-2); }
.cause-over { font-size: var(--fs-1); font-weight: 700; color: var(--danger-ink); }
.unit { font-size: var(--fs-2); color: var(--muted); margin-left: 0.25em; }

.sb-flow { display: flex; flex-direction: column; justify-content: flex-start; }
.flow-step { position: relative; padding: 10px 0 10px 20px; }
.flow-step + .flow-step { border-top: 1px solid var(--line); }
.flow-step::before {
  content: '';
  position: absolute;
  left: 0; top: 16px;
  width: 8px; height: 8px;
  border-radius: 0;
  background: var(--ink-line);
}
.safety-band.danger .flow-step::before { background: var(--danger); }
.safety-band.warn .flow-step::before { background: var(--warn); }
.flow-k {
  font-size: 11px;
  letter-spacing: 0.16em;
  font-weight: 700;
  text-transform: uppercase;
  color: var(--muted);
}
.flow-v { font-size: var(--fs-2); color: var(--text); line-height: 1.5; }
.overdue { font-size: var(--fs-1); color: var(--danger-ink); margin-left: var(--sp-2); font-weight: 700; }
.flow-act { padding: 12px 0 0 20px; border-top: 1px solid var(--ink-line); }
.flow-act::before { display: none; }
.act-btn { width: fit-content; min-width: 240px; min-height: 48px; padding: 0 28px; font-size: var(--fs-2); }

/* 无事态：巨数 + 一句结论并排，像海报上的数字与说明 */
.idle-body { display: flex; align-items: baseline; gap: 20px; flex-wrap: wrap; }
.giant {
  font-size: var(--fs-5);
  font-weight: 800;
  line-height: 0.95;
  letter-spacing: -0.05em;
  font-variant-numeric: tabular-nums;
  padding-bottom: 4px;
  border-bottom: 4px solid var(--ink-line);
}
.text { font-size: var(--fs-2); color: var(--muted); line-height: 1.6; margin: 0; max-width: 62ch; }
.partial-note { font-size: var(--fs-1); color: var(--warn-ink); font-weight: 600; }

.sb-loading { display: flex; flex-direction: column; gap: var(--sp-3); }
.sk-line { height: 16px; width: 60%; }
.sk-1 { width: 45%; }
.sk-2 { width: 80%; }
.sk-3 { width: 65%; }
.sk-num { height: 52px; width: 35%; }
</style>