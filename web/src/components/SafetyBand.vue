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
    <!-- loading：骨架 ≥3 块（契约 §9.2 三态完整，禁止一行裸文字） -->
    <div v-if="loading" class="sb-loading" aria-busy="true" aria-label="正在取得安全状态">
      <div class="skeleton sk-line sk-1"></div>
      <div class="skeleton sk-num"></div>
      <div class="skeleton sk-line sk-2"></div>
      <div class="skeleton sk-line sk-3"></div>
    </div>

    <template v-else>
      <!-- 结论行：唯一 aria-live。标题 text-wrap:balance。 -->
      <div class="conclusion">
        <span class="state-dot" :class="tone" aria-hidden="true"></span>
        <span class="state-word">{{ stateLabel }}</span>
        <h2 id="safety-title" class="title" aria-live="polite">{{ title }}</h2>
      </div>

      <!-- 有事态：4 节点纵向因果链（焦点在末端主按钮）。不用 1/2/3/4 圆圈数字，
           每个节点直接用明确的中文标签表达「是什么 → 为什么」，避免数字含义不清。 -->
      <ol v-if="incident" class="causal-chain">
        <li v-if="cause" class="chain-node node-cause">
          <div class="node-body">
            <div class="node-cap">触发读数 · 已越阈值</div>
            <div class="cause-reading">
              <span class="cause-label">{{ cause.label }}</span>
              <span class="cause-value num">{{ cause.value }}<span v-if="cause.unit" class="unit">{{ cause.unit }}</span></span>
              <span v-if="cause.overText" class="cause-over">{{ cause.overText }}</span>
            </div>
            <ThresholdBar v-if="cause.fill != null" :fill="cause.fill" :tick="cause.tick"
                          :tone="tone" :over-text="cause.overText" />
          </div>
        </li>
        <li v-if="action" class="chain-node node-action">
          <div class="node-body"><div class="node-cap">保护动作 · 已执行</div><div class="node-text">{{ action }}</div></div>
        </li>
        <li v-if="ticket" class="chain-node node-ticket">
          <div class="node-body">
            <div class="node-cap">关联工单 · 待复核</div>
            <div class="node-text">工单 #{{ ticket.id }}<span v-if="ticket.overdueText" class="overdue">{{ ticket.overdueText }}</span></div>
          </div>
        </li>
        <li v-if="showAction" class="chain-node node-act">
          <div class="node-body">
            <div class="node-cap">下一步处置</div>
            <button type="button" class="btn primary act-btn" :disabled="disabled" @click="emit('act')">
              {{ actionLabel }}
            </button>
          </div>
        </li>
      </ol>

      <!-- 无事态：巨数 + 结论说明；无主按钮 -->
      <div v-else class="idle-body">
        <div v-if="count != null" class="giant num">{{ count }}<span v-if="countLabel" class="unit">{{ countLabel }}</span></div>
        <p class="text">{{ text }}</p>
        <div v-if="partial" class="partial-note">部分数据未取得，结论可能不完整。</div>
      </div>
    </template>
  </section>
</template>

<style scoped>
.safety-band {
  display: flex; flex-direction: column; gap: var(--sp-3);
  padding: var(--sp-4) var(--sp-4) calc(var(--sp-4) + 2px);
  background: var(--surface-1);
  border-top: 1px solid var(--line);
  /* 与面板同一道顶沿内高光：结论带不是浮卡，是压在台面上的一块铭板 */
  box-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.55);
  transition: background 240ms var(--ease-out), border-color 240ms var(--ease-out);
}
:global([data-theme="dark"]) .safety-band {
  box-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.06);
}
/* 首屏「结论带」：异常/注意时，整条透一层极淡的状态色氛围、顶沿换成 2px 状态色线，
   让答辩第一屏的『安全结论』有分量；正常时保持干净画布，不喧宾夺主。 */
.safety-band.warn {
  background: linear-gradient(180deg, rgba(178, 93, 0, 0.08), var(--surface-1) 160px);
  border-top: 2px solid var(--warn);
}
.safety-band.danger {
  background: linear-gradient(180deg, rgba(215, 0, 21, 0.09), var(--surface-1) 160px);
  border-top: 2px solid var(--danger);
}
/* 事故态信息密度：4 节点链进一步收紧，一屏读完，并减少右侧留白 */
.safety-band.incident { gap: var(--sp-1); padding: var(--sp-2) var(--sp-3); }
.safety-band.incident .title { font-size: clamp(20px, 1.9vw, 24px); }
.safety-band.incident .chain-node { padding: 4px 0; }
.safety-band.incident .node-body { gap: 2px; }
.safety-band.incident .cause-value { font-size: clamp(24px, 2.4vw, 30px); }
.safety-band.incident .cause-reading { justify-content: space-between; }
@media (max-width: 767px) { .safety-band { padding: var(--sp-4); } }

.conclusion { display: flex; align-items: baseline; gap: var(--sp-2); flex-wrap: wrap; }
.state-dot { width: 8px; height: 8px; border-radius: 50%; flex: none; background: var(--muted); align-self: center; }
.state-dot.ok { background: var(--ok); }
.state-dot.warn { background: var(--warn); }
.state-dot.danger { background: var(--danger); }
.state-word { font-size: var(--fs-1); color: var(--muted); font-weight: 600; letter-spacing: 0.02em; align-self: center; }
/* 结论句是这块铭板的题铭：宋体骨架 + 收一档的光学字距，比黑体大标题更有「落定感」 */
.title {
  font-family: var(--font-heading);
  font-size: clamp(26px, 2.6vw, 34px);
  font-weight: 700;
  line-height: 1.16;
  text-wrap: balance;
  letter-spacing: -0.028em;
}
.safety-band.danger .title { color: var(--danger-ink); }
.safety-band.warn .title { color: var(--warn-ink); }

/* 巨数：完全禁止动画。字号收一档，不再一个数字占掉半屏 */
.giant { font-size: var(--fs-5); font-weight: 700; line-height: 1.02; letter-spacing: -0.035em; font-variant-numeric: tabular-nums; }
.text { font-size: var(--fs-2); color: var(--muted); line-height: 1.6; margin: 0; }
.partial-note { font-size: var(--fs-1); color: var(--warn-ink); }

/* 4 节点纵向因果链：1px --line 连接，表达「因为→所以」 */
.causal-chain { list-style: none; margin: 0; padding: 0; display: flex; flex-direction: column; }
.chain-node {
  position: relative; display: flex; gap: var(--sp-2);
  padding: var(--sp-2) 0;
  border-top: 1px solid var(--line);
}
.chain-node:first-child { border-top: none; padding-top: 0; }
.node-idx {
  flex: none; width: 20px; height: 20px; border-radius: 50%;
  display: inline-flex; align-items: center; justify-content: center;
  font-size: var(--fs-1); font-weight: 600;
  color: var(--muted); background: var(--surface-2);
}
.node-body { flex: 1; min-width: 0; display: flex; flex-direction: column; gap: var(--sp-1); }
.node-cap { font-size: var(--fs-1); color: var(--muted); letter-spacing: 0.02em; }
.node-text { font-size: var(--fs-2); color: var(--text); line-height: 1.6; }
.cause-reading { display: flex; align-items: baseline; gap: var(--sp-2); flex-wrap: wrap; }
.cause-label { font-size: var(--fs-2); }
.cause-value { font-size: clamp(36px, 3.6vw, 48px); font-weight: 650; letter-spacing: -0.03em; }
.cause-over { font-size: var(--fs-1); color: var(--danger-ink); }
.overdue { font-size: var(--fs-1); color: var(--danger-ink); margin-left: var(--sp-2); }
.node-act { border-top: 1px solid var(--line); }
.act-btn { min-height: 48px; font-size: var(--fs-2); }

/* loading 骨架 ≥3 块 */
.sb-loading { display: flex; flex-direction: column; gap: var(--sp-3); }
.sk-line { height: 16px; width: 60%; }
.sk-1 { width: 45%; }
.sk-2 { width: 80%; }
.sk-3 { width: 65%; }
.sk-num { height: 48px; width: 35%; }
.unit { font-size: var(--fs-2); color: var(--muted); margin-left: 0.25em; }
</style>
