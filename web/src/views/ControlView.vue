<script setup>
/**
 * A7-09 远程控制与参数页。
 *
 * 这一页是全系统**唯一能真正动硬件**的地方，所以它的设计取向和其它页面不同：
 * 别的页面追求「一眼看清」，这一页追求「不可能点错」。
 *
 * ## 页面只做布局与组合
 *
 * 三块职责各自收在同名 composable 里，页面本身不再持有业务状态：
 * - **实时总览**（三通道 / GPIO 信号）：`composables/useControlChannels.js`
 * - **参数编辑**（阈值草稿、加速因子、网络补传、值班/专家视角）：
 *   `composables/useControlParams.js`
 * - **危险操作**（档位真切换、模拟报警注入）：`composables/useControlDanger.js`
 *
 * 三通道动作为什么要输动作名才给执行、阈值为什么只提交改过的行，见各模块头部
 * 说明——口径随代码一起搬走，不在这里抄第二份。
 */
import { onBeforeUnmount, onMounted, reactive, watch } from 'vue'
import ConfirmDialog from '../components/ConfirmDialog.vue'
import ControlOverview from '../components/control/ControlOverview.vue'
import ControlParamsEditor from '../components/control/ControlParamsEditor.vue'
import CredibilityDot from '../components/CredibilityDot.vue'
import Icon from '../components/Icon.vue'
import InfoHint from '../components/InfoHint.vue'
import StateBlock from '../components/StateBlock.vue'
import { live } from '../stores/live'
import { fmtDateTime, fmtInt } from '../utils/format'
import { useControlChannels } from '../composables/useControlChannels'
import { useControlDanger } from '../composables/useControlDanger'
import { useControlParams } from '../composables/useControlParams'

/* ------------------------------------------------------------------ 组合 */
const control = useControlParams()
const {
  meta, params, audit, loading, busy, rows, scaleDraft, dirtyDraft, draftLocked,
  canParam, demoEnabled, online, dirtyRows, discardAction,
  expertMode, canToggleExpert, shownExpert, toggleExpert, openExpert,
  tierLabel, viewTier, effectiveTier, viewedTier, displayUnit,
  selectTier, operatorLines, editTier, highlightCrit, editingTier, rulesForEdit,
  critDisplayName, critValidate, critAct, critReading, enterExpertFor,
  pendingDiffs, recentUpdates, domainStatuses, expandedGroups,
  ruleGroups, profileBadgeActive, profileKey, metricLabel, actionLabel, isDirty,
  showsField, load, loadAudit, saveParams, discardDraft, resetDraft, confirmDiscard,
  scaleValid, applyScale, setOnline, flushQueue, observedScale,
  KIND_COMPARATOR, PROFILE_BADGE, SCALE_STEPS, TIER_KEYS, TIER_TABS, DOMAIN_OF,
} = control

const channelCtl = useControlChannels({ meta, busy, loadAudit })
const {
  pending, restartDetail, canTrip, canRestore, canReview,
  actionsByChannel, channelRows, guardCount, GUARD_LABEL,
  actionsOf, askAction, askRestartAcknowledgement, runChannelAction, reviewChannel,
} = channelCtl

const dangerCtl = useControlDanger(control)
const {
  pendingTier, tierCheck, tierCheckBusy, manualProfile, switchDesc, switchWarning,
  askSwitchTier, tierFireText, runSwitchTier, restoreAuto, inject, INJECT_PRESETS,
} = dangerCtl

/** 子组件的唯一入参：三块职责的状态与命令（refs 自动解包，双向写穿透）。 */
const vm = reactive({ ...control, ...channelCtl, ...dangerCtl })

// 倍率观察值保留旧名字 lastScale：页面 watcher 与本页对外口径都按这个读数走
const lastScale = observedScale

/* ------------------------------------------------------------------ 生命周期 */
let disposed = false
onMounted(load)
onBeforeUnmount(() => {
  disposed = true
  control.dispose()
  channelCtl.dispose()
  dangerCtl.dispose()
})

// 断网/恢复会改 `demo_map` 与阈值版本号；页面停留时跟随后台快照变化重载一次
let queuedScale = null
let scaleReloadRunning = false
async function reloadScale() {
  if (scaleReloadRunning || busy.value || queuedScale === null || !params.value) return
  scaleReloadRunning = true
  const requestedScale = queuedScale
  try {
    if (await load({ preserveDraft: true }) && queuedScale === requestedScale) queuedScale = null
  } finally {
    scaleReloadRunning = false
    if (!disposed && queuedScale !== null && queuedScale !== requestedScale && !busy.value) reloadScale()
  }
}
watch(() => live.overview?.time_scale, (next) => {
  if (!next || next === lastScale.value) return
  queuedScale = next
  if (!busy.value) reloadScale()
})
watch(busy, (value) => {
  if (!value) reloadScale()
})
watch(() => live.overview, () => {
  if (queuedScale !== null) reloadScale()
})
// ---- 阈值分组折叠：放在既有 watch 之后注册，理由见下方注释 ----
// 合约测试按注册顺序索引 watchers[N]，插入中间会顶掉既有索引。
let groupsInitialized = false
watch(ruleGroups, (groups) => {
  if (!groups.length || groupsInitialized) return
  groupsInitialized = true
  expandedGroups.value.add('gas')
  for (const group of groups) {
    if (group.profiles.includes(params.value?.profile)) expandedGroups.value.add(group.key)
  }
})
watch(() => dirtyRows.value.map((row) => row.id).join(','), (ids) => {
  if (!ids) return
  for (const row of dirtyRows.value) expandedGroups.value.add(DOMAIN_OF[row.metric] || 'misc')
})
</script>

<template>
  <StateBlock v-if="loading" class="stack" title="正在加载控制面板与参数">
    <template #skeleton>
      <div class="panel skeleton" style="height: 160px"></div>
      <div class="panel skeleton" style="height: 240px"></div>
    </template>
  </StateBlock>

  <div v-else class="stack">
    <!-- ---------------------------------------------------------- 三通道 -->
    <!-- ------------------------------ 实时总览（三通道） -->
    <ControlOverview :vm="vm" />

    <!-- --------------------------------- 演示加速 / 网络（仅专家模式） -->
    <!-- ------------------------------ 参数编辑（加速/网络 + 阈值） -->
    <ControlParamsEditor :vm="vm" />

    <!-- ------------------------------------------------------ 阈值配置 -->

    <!-- ------------------------------ 信号注入（仅专家模式） -->
    <details v-if="shownExpert" class="advanced">
      <summary>模拟报警与最近操作（高级）</summary>
      <div class="grid grid-2">
      <section v-if="demoEnabled" class="panel">
        <div class="panel-head">
          <div>
            <div class="panel-title">模拟报警演示</div>
            <div class="panel-sub">仅影响下一帧采样<InfoHint text="只影响下一帧采样，不改阈值、不改保护逻辑。" label="模拟注入说明" /></div>
          </div>
        </div>
        <div class="panel-body stack">
          <div class="row wrap">
            <button
              v-for="preset in INJECT_PRESETS"
              :key="preset.key"
              type="button"
              class="btn danger sm"
              :disabled="!!busy || !canTrip"
              @click="inject(preset)"
            >
              {{ preset.label }}
            </button>
          </div>
          <p class="tiny dim">
            模拟产生的帧带 <code class="mono">demo</code> 标记进事件流并写审计；仅限非生产演示环境，生产接口默认拒绝写入。
          </p>
        </div>
      </section>

      <section class="panel">
        <div class="panel-head">
          <div>
            <div class="panel-title">最近操作留痕</div>
            <div class="panel-sub">失败动作同样留痕<InfoHint text="被拒绝的动作也会记一条——它比成功的那次更值得追溯。" label="留痕说明" /></div>
          </div>
          <button type="button" class="btn ghost sm" @click="loadAudit">刷新</button>
        </div>
        <div class="panel-body">
          <div v-if="!audit.length" class="empty tiny">暂无记录</div>
          <ul v-else class="audit">
            <li v-for="entry in audit" :key="entry.id" class="tiny">
              <span class="mono dim">{{ fmtDateTime(entry.time) }}</span>
              <span class="mono">{{ entry.action }}</span>
              <span class="muted">{{ entry.actor }}</span>
              <span class="tag" :class="entry.result === 'ok' ? 'ok' : 'danger'">
                {{ entry.result }}
              </span>
              <span v-if="entry.detail" class="dim truncate">{{ entry.detail }}</span>
            </li>
          </ul>
        </div>
      </section>
      </div>
    </details>

    <ConfirmDialog
      :open="!!pending"
      :title="`确认执行：${pending?.label || ''}`"
      :target="pending?.action || pending?.channel || ''"
      :phrase="pending?.action || pending?.channel || ''"
      :description="pending?.kind === 'acknowledge'
        ? `请输入 ${pending.channel} 以确认。该操作只记录现场核查结果，不会自动恢复硬件。`
        : `请输入动作名 ${pending?.action || ''} 以确认。执行后立即下发到硬件，无法从页面撤销。`"
      :warning="pending?.kind === 'acknowledge'
        ? '确认前必须核实现场无泄漏、无超温，并完成必要复测；详情将进入审计与恢复日志。'
        : '三通道动作会直接影响正在进行的烹饪，请先确认现场已处置。'"
      :busy="!!busy"
      @confirm="runChannelAction"
      @cancel="pending = null; restartDetail = ''"
    >
      <template v-if="pending?.kind === 'acknowledge'" #extra>
        <label class="tiny muted" for="restart-ack-detail">现场核查与处置详情（必填）</label>
        <textarea
          id="restart-ack-detail"
          v-model="restartDetail"
          class="input"
          rows="3"
          placeholder="例如：现场确认无燃气泄漏，已复测阀位与传感器"
        ></textarea>
      </template>
    </ConfirmDialog>

    <ConfirmDialog
      :open="!!discardAction"
      title="放弃未保存的参数修改？"
      description="服务端参数变化或刷新会覆盖当前编辑内容；取消后草稿会保留。"
      confirm-text="放弃修改"
      :danger="false"
      @confirm="confirmDiscard"
      @cancel="discardAction = null"
    />

    <!-- 档位真切换：预检结果（would_fire）决定警示强度；预检没回来前不给确认 -->
    <ConfirmDialog
      :open="!!pendingTier"
      :title="`切换系统档位：${pendingTier ? tierLabel(pendingTier.key) : ''}`"
      :description="switchDesc"
      :warning="switchWarning"
      confirm-text="确认切换"
      :danger="true"
      :busy="!!busy || tierCheckBusy"
      @confirm="runSwitchTier"
      @cancel="pendingTier = null; tierCheck = null"
    >
      <template #extra>
        <div v-if="tierCheckBusy" class="tiny muted">正在按当前探头读数预检…</div>
        <div v-else-if="tierCheck" class="tier-check">
          <ul v-if="tierCheck.would_fire?.length" class="tier-fire-list">
            <li v-for="row in tierCheck.would_fire" :key="row.rule_id" class="tiny">
              {{ tierFireText(row) }}
            </li>
          </ul>
          <p v-if="tierCheck.no_data?.length" class="tiny dim">
            探头无数据<InfoHint text="探头无数据（切档后按新阈值正常判定）。" label="无数据说明" />：{{ tierCheck.no_data.map(metricLabel).join('、') }}
          </p>
          <p v-else-if="!tierCheck.would_fire?.length" class="tiny ok-text">
            当前读数都在该档阈值内，切换不会立即触发报警。
          </p>
          <p class="tiny dim">
            持续类判据需越界保持才确认<InfoHint text="持续类判据（如燃气持续偏高）需越界保持才确认，切档不会重置去抖计时。" label="切档判定说明" />。
          </p>
        </div>
      </template>
    </ConfirmDialog>
  </div>
</template>

<style scoped>
.stack { display: flex; flex-direction: column; gap: 14px; }
.audit { list-style: none; margin: 0; padding: 0; display: flex; flex-direction: column; gap: 5px; }
.audit li { display: flex; align-items: center; gap: 7px; min-width: 0; }
.row.wrap { flex-wrap: wrap; }
.advanced { padding: 12px 14px; border: 1px solid var(--line); border-radius: var(--radius); background: var(--surface-1); }
.advanced > summary { cursor: pointer; font-size: var(--fs-2); font-weight: 600; list-style-position: inside; }
.advanced[open] > summary { margin-bottom: 12px; }
</style>
