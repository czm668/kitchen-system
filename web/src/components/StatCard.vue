<script setup>
/**
 * 指标卡。`value` 为空时显示破折号并标注「无样本」——**不用 0 冒充**。
 *
 * 卡片上「趋势/副标题」刻意只接一段文本而不是自己算：所有派生口径都该由后端
 * 给定（后端知道样本量、时间窗口），前端再算一遍就会出现「卡片说 12、表格说 13」。
 *
 * ## 视觉上的两个取舍
 *
 * 1. **数字放大到 34px**：KPI 卡的全部价值就是那个数字，其余都是注解。数字与
 *    标签的字号比从 27:11.5 拉到 34:12.5，一眼先看到数、再看到它是什么。
 * 2. **值是文字时自动降字号**：「未接入」「无样本」这类词按 34px 排会撑破卡片，
 *    并且它们表达的是「这里没有数」，视觉重量本就不该和真实读数一样。
 *
 * ## ledger 形态（台账式，2026-12）
 *
 * 经营指标用 `ledger` 时脱掉卡片外衣：数字直接坐在画布上，分隔交给父级的
 * 发丝线。安全首屏保持卡片（一等），经营折叠区刻意「低一等」——层级靠材质
 * 差异表达，而不是每块数据都发一张卡。
 */
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import Icon from './Icon.vue'
import CredibilityDot from './CredibilityDot.vue'
import { prefersReducedMotion } from '../utils/theme'
import { shouldFlash, withBudget } from '../composables/useMotionBudget'

const props = defineProps({
  label: { type: String, required: true },
  value: { type: [String, Number], default: null },
  unit: { type: String, default: '' },
  hint: { type: String, default: '' },
  note: { type: String, default: '' },
  tone: { type: String, default: 'plain' }, // plain | ok | warn | danger | info
  icon: { type: String, default: '' },
  samples: { type: [Number, String], default: null },
  loading: { type: Boolean, default: false },
  ledger: { type: Boolean, default: false },
  /** 该读数自身是否过期（T16：每个读数带可信度标记） */
  stale: { type: Boolean, default: false },
})

const shown = () => {
  if (display.value === null || display.value === undefined || display.value === '') return '—'
  return display.value
}

/** 纯数字才用大号读数；「未接入」这类文字降一档。 */
const isNumeric = computed(() => {
  const v = props.value
  if (v === null || v === undefined || v === '') return true
  return !Number.isNaN(Number(v))
})

/* ---------------------------------------------------------------- 数值动效
   两层，都不喧宾夺主：
   1. **count-up**：新旧值都是数字时用 rAF 做 550ms ease-out 插值——聚合指标
      （出餐时长、达标率）每 5 秒重算一次，数字从旧值「滚」到新值，眼睛能
      跟上变化方向与幅度，比硬跳多一层「这是活数据」的实感。小数位跟随
      目标值，插值中不会出现 12.33333 这种失去口径的串。
   2. **flash**：任意类型值变化时（含非数字的跳变、无法插值的场景）做一次
      600ms 透明度呼吸（keyframes 在 theme.css 全站共用）。
   reduced-motion 下跳过插值直接落值（flash 由全局规则压成 0.01ms）。 */
const display = ref(props.value)
const flashing = ref(false)
let flashTimer = null
let raf = null
let motionRelease = null
/** 同一元素 10s 内最多 flash 一次（契约 §6）；key 用标签区分不同读数。 */
const flashKey = `stat:${props.label}`

function stopRaf() {
  if (raf) { cancelAnimationFrame(raf); raf = null }
  // 动画被新值打断时也要归还名额，否则预算会被“取消的动画”永久占住。
  if (motionRelease) { motionRelease(); motionRelease = null }
}

function triggerFlash() {
  flashing.value = false
  requestAnimationFrame(() => { flashing.value = true })
  clearTimeout(flashTimer)
  flashTimer = setTimeout(() => { flashing.value = false }, 700)
}

watch(() => props.value, (next, prev) => {
  const from = Number(prev)
  const to = Number(next)
  const canTween = prev !== null && prev !== undefined && prev !== '' &&
    next !== null && next !== undefined && next !== '' &&
    !Number.isNaN(from) && !Number.isNaN(to) && next !== prev
  const allowFlash = next !== prev && shouldFlash(flashKey)

  stopRaf()

  if (!canTween || prefersReducedMotion()) {
    display.value = next
    if (allowFlash) triggerFlash()
    return
  }

  const digits = (String(next).split('.')[1] || '').length
  const t0 = performance.now()
  const DURATION = 550
  // 拿不到预算就立刻落终值——不排队、不延迟显示（契约 §6）。
  const started = withBudget((done) => {
    motionRelease = done
    const step = (t) => {
      const k = Math.min(1, (t - t0) / DURATION)
      const eased = 1 - Math.pow(1 - k, 3)
      display.value = (from + (to - from) * eased).toFixed(digits)
      if (k < 1) raf = requestAnimationFrame(step)
      else {
        display.value = next
        raf = null
        motionRelease?.()
        motionRelease = null
      }
    }
    raf = requestAnimationFrame(step)
  }, () => { display.value = next })
  if (started && allowFlash) triggerFlash()
})

onBeforeUnmount(() => {
  clearTimeout(flashTimer)
  stopRaf()
})
</script>

<template>
  <div class="stat" :class="[tone, { ledger }]">
    <div class="top">
      <!-- 契约 §3：语义色必须配文字。8px 圆点承载颜色，label 文字承载语义，二者缺一不可。
           替代原左侧 3px 色条（AI Slop 指纹）。 -->
      <span v-if="tone !== 'plain'" class="tone-dot" :class="tone" aria-hidden="true"></span>
      <span class="label">{{ label }}</span>
      <CredibilityDot v-if="!loading" :stale="stale" class="cred-mark" />
      <Icon v-if="icon" :name="icon" :size="15" class="mark" />
    </div>
    <div v-if="loading" class="skeleton value-skeleton"></div>
    <div v-else class="value num" :class="{ text: !isNumeric, flash: flashing }">
      {{ shown() }}<span v-if="unit && shown() !== '—'" class="unit">{{ unit }}</span>
    </div>
    <div class="bottom">
      <span v-if="hint" class="hint">{{ hint }}</span>
      <span v-if="note" class="note">{{ note }}</span>
      <!-- 样本为 0 时 note 已经说明「暂无样本」，再显示「样本 0」既重复又像是
           技术黑话；对盯着屏幕的操作员来说一句话讲清即可。有样本时才显示计数。 -->
      <span v-if="samples !== null && Number(samples) > 0" class="samples tiny muted">样本 {{ samples }}</span>
    </div>
  </div>
</template>

<style scoped>
/* 契约 §10 T7：ledger 推广为默认——去卡片化，数字直接坐在画布上，
   分隔交给父级发丝线。零卡片圆角、零阴影、零左侧色条。 */
.stat {
  background: none;
  border: none;
  border-radius: 0;
  box-shadow: none;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: var(--sp-2);
  position: relative;
  overflow: visible;
}
/* 契约 §3 状态标记：8px 语义圆点 + label 文字（色+文双重，取消色条） */
.tone-dot {
  width: 8px; height: 8px; border-radius: 50%;
  flex: none; background: var(--muted);
}
.tone-dot.ok { background: var(--ok); }
.tone-dot.warn { background: var(--warn); }
.tone-dot.danger { background: var(--danger); }
.tone-dot.info { background: var(--accent); }

.top { display: flex; align-items: center; gap: var(--sp-2); }
.label {
  font-size: var(--fs-1);
  color: var(--muted);
  letter-spacing: 0.01em;
  font-weight: 500;
  line-height: 1.4;
}
.mark { color: var(--muted); opacity: 0.75; flex: none; margin-left: auto; }
/* 可信度标记贴右；紧跟其后的图标不再重复吃 auto 外边距 */
.cred-mark { margin-left: auto; }
.cred-mark + .mark { margin-left: 0; }

/* 字号 5 档：结论数字用 --fs-4(40px)，文字态用 --fs-3(21px)。num 已带 tabular-nums。 */
.value {
  font-size: var(--fs-4);
  font-weight: 650;
  line-height: 1.2;
  letter-spacing: -0.02em;
  font-variant-numeric: tabular-nums;
  margin-top: 2px;
}
.value.text { font-size: var(--fs-3); letter-spacing: -0.01em; font-weight: 600; }
.value-skeleton { height: 44px; width: 58%; }
.unit {
  font-size: var(--fs-2);
  font-weight: 450;
  color: var(--muted);
  margin-left: 4px;
  letter-spacing: 0;
}

.stat.danger .value { color: var(--danger-ink); }
.stat.warn .value { color: var(--warn-ink); }

.bottom { display: flex; flex-wrap: wrap; gap: 8px; align-items: baseline; margin-top: auto; }
.hint { font-size: var(--fs-1); color: var(--muted); }
.note { font-size: var(--fs-1); color: var(--muted); line-height: 1.5; }
.samples { margin-left: auto; }

/* ledger prop 保留为兼容入口：默认已是去卡片化形态，无需额外样式。
   .stat.ledger .value { margin-top: 0; } 由调用方按需覆盖。 */

/* 数值刷新脉冲：一次透明度呼吸（纯 opacity，合成层）。
   keyframes 引用 theme.css 的全站 value-flash（KpiView 读数同款）。 */
.value.flash { animation: value-flash 600ms var(--ease-out); }
</style>
