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
import { onBeforeUnmount, onMounted, watch } from 'vue'
import ConfirmDialog from '../components/ConfirmDialog.vue'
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
    <section class="panel">
      <div class="panel-head">
        <div>
          <div class="panel-title">三通道远程控制</div>
          <div class="panel-sub">
            互锁裁决后下发 <InfoHint text="动作先经互锁层裁决再下发；恢复类动作需人工确认，CH3 另需双通道复核。" label="控制链路说明" />
          </div>
        </div>
        <span class="row">
          <CredibilityDot />
          <span class="tag" :class="online ? 'ok' : 'danger'">
            <span class="dot" :class="{ pulse: !online }"></span>
            {{ online ? '联网' : '断网（本地保护仍生效）' }}
          </span>
        </span>
      </div>

      <div class="panel-body grid grid-3">
        <div v-for="row in channelRows" :key="row.name" class="chan" :class="row.tone">
          <div class="chan-head">
            <Icon :name="row.icon" :size="16" />
            <strong>{{ row.name }} · {{ row.label }}</strong>
            <span class="tag" :class="row.tone">{{ row.stateLabel }}</span>
          </div>
          <p class="tiny muted">{{ row.hint }}</p>

          <div class="chan-src tiny">
            <span class="muted">触发源</span>
            <span v-if="!row.sources.length" class="dim">无</span>
            <span v-for="src in row.sources" :key="src" class="chip mono">{{ src }}</span>
          </div>

          <div v-if="row.sources.includes('restart_state_unknown')" class="restart-unknown">
            <p class="tiny muted">重启后通道状态未知，已保守锁存。<InfoHint text="重启后无法证明通道状态，已保守锁存。仅经理可在现场核查后填写处置详情并确认。" label="重启锁存说明" /></p>
            <button
              type="button"
              class="btn ghost sm"
              :disabled="!!busy || !canRestore"
              @click="askRestartAcknowledgement(row.name)"
            >
              人工核查并确认
            </button>
          </div>

          <div class="chan-acts">
            <!-- 隔离动作给完整 34px 尺寸，恢复动作降为 sm：
                 两者并排时，「关阀」必须比「复位」更容易点中，也更容易看见 -->
            <button
              v-for="act in actionsOf(row.name)"
              :key="act.action"
              type="button"
              class="btn"
              :class="act.kind === 'restore' ? 'ghost sm' : 'danger'"
              :disabled="!!busy"
              @click="askAction(act.action, act.label)"
            >
              {{ act.label }}
            </button>
          </div>

          <div v-if="row.name === 'CH3' && row.state !== 'normal'" class="review">
            <div class="tiny">
              复核票 <strong>{{ row.reviews }}/2</strong>
              <span class="dim mono">（{{ row.reviewers.join(' + ') || '暂无' }}）</span>
            </div>
            <button
              type="button"
              class="btn ghost sm"
              :disabled="!!busy || !canReview"
              @click="reviewChannel('CH3')"
            >
              登记本端复核
            </button>
            <button
              v-if="demoEnabled && row.reviews < 2"
              type="button"
              class="btn ghost sm"
              :disabled="!!busy || !canReview"
              @click="reviewChannel('CH3', 'tft')"
            >
              模拟 TFT 复核（演示）
            </button>
          </div>
        </div>
      </div>

      <div class="panel-body signal-row">
        <span class="tiny muted">独立 GPIO（不受互锁）</span>
        <button
          v-for="act in actionsOf('GPIO_SIGNAL', 'signal')"
          :key="act.action"
          type="button"
          class="btn ghost sm"
          :disabled="!!busy"
          @click="askAction(act.action, act.label)"
        >
          {{ act.label }}
        </button>
        <span class="spacer"></span>
        <span v-if="live.overview?.guards?.tripped?.length" class="tag danger">
          保护触发中：{{ live.overview.guards.tripped.map((k) => GUARD_LABEL[k] || k).join('、') }}
        </span>
      </div>
    </section>

    <!-- --------------------------------- 演示加速 / 网络（仅专家模式） -->
    <details v-if="shownExpert" class="advanced">
      <summary>演示加速与网络模拟（高级）</summary>
      <div class="grid grid-2">
      <section v-if="demoEnabled" class="panel">
        <div class="panel-head">
          <div>
            <div class="panel-title">演示加速因子</div>
            <div class="panel-sub">只压缩时间轴<InfoHint text="只压缩时间轴，判定逻辑与阈值常数一律不变。" label="加速因子说明" /></div>
          </div>
          <span class="tag mono" :class="scaleDraft > 1 ? 'warn' : 'plain'">×{{ scaleDraft }}</span>
        </div>
        <div class="panel-body stack">
          <div class="scale-steps">
            <button
              v-for="step in SCALE_STEPS"
              :key="step"
              type="button"
              class="btn sm"
              :class="Number(scaleDraft) === step ? 'primary' : 'ghost'"
              :disabled="draftLocked"
              @click="scaleDraft = step"
            >
              ×{{ step }}
            </button>
          </div>
          <label class="tiny muted" for="demo-scale-custom">自定义（1 ~ 3600）</label>
          <input id="demo-scale-custom" v-model.number="scaleDraft" type="number" min="1" max="3600" class="input" :disabled="draftLocked" />
          <p v-if="params?.demo_map" class="tiny dim pre-wrap">{{ params.demo_map.scale_note }}</p>
          <button type="button" class="btn" :disabled="draftLocked || !canParam || !scaleValid" @click="applyScale">
            应用加速因子
          </button>
          <p v-if="!canParam" class="tiny warn-text">当前角色无参数写权限</p>
        </div>
      </section>

      <section class="panel">
        <div class="panel-head">
          <div>
            <div class="panel-title">网络与补传</div>
            <div class="panel-sub">断网期间安全保护照常执行，业务数据落本地队列</div>
          </div>
          <span class="tag mono" :class="live.overview?.counts?.queue ? 'warn' : 'plain'">
            队列 {{ fmtInt(live.overview?.counts?.queue, { fallback: '0' }) }} 条
          </span>
        </div>
        <div class="panel-body stack">
          <div class="row">
            <button
              type="button"
              class="btn sm"
              :class="online ? 'danger' : 'primary'"
              :disabled="!!busy || !canParam"
              @click="setOnline(!online)"
            >
              {{ online ? '模拟断网' : '恢复联网' }}
            </button>
            <button
              type="button"
              class="btn ghost sm"
              :disabled="!!busy || !canParam || !online"
              :title="online ? '立即补传本地队列' : '断网中无法上传——恢复联网后自动补传'"
              @click="flushQueue"
            >
              手动补传
            </button>
          </div>
          <p class="tiny dim">
            断网时 #1 燃气、#3 明火离人、#17 三条保守保护仍在端侧判定并动作；仅上报与跨端同步暂停。恢复联网自动补传并按
            <code class="mono">(device_id, seq)</code> 去重。
          </p>
          <!-- 逐条能力清单只在顶部 DegradeBanner 里说一次：
               两个地方各写一份，迟早出现「这里说可用、那里说不可用」 -->
          <p v-if="live.overview?.degrade" class="tiny">
            <span class="tag" :class="live.overview.degrade.severity === 'normal' ? 'ok' : 'warn'">
              {{ live.overview.degrade.headline }}
            </span>
            <span class="dim">受影响能力见页面顶部横幅</span>
          </p>
        </div>
      </section>
      </div>

      <section v-if="demoEnabled && params?.demo_map" class="panel">
        <div class="panel-head">
          <div>
            <div class="panel-title">演示阈值 ↔ 真实值</div>
            <div class="panel-sub">当前加速 ×{{ params.demo_map.time_scale }}：{{ params.demo_map.scale_note }}</div>
          </div>
        </div>
        <div class="panel-body">
          <table aria-label="表格：判据项、设计值、当前生效、说明" class="table cards">
            <thead>
              <tr>
                <th scope="col">判据项</th>
                <th scope="col" class="num">设计值</th>
                <th scope="col" class="num">当前生效</th>
                <th scope="col">说明</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="row in params.demo_map.rows" :key="row.item">
                <td data-label="判据项">{{ row.item }}</td>
                <td data-label="设计值" class="num mono">{{ row.real_text }}</td>
                <td data-label="当前生效" class="num mono" :class="{ 'warn-text': row.effective_sec !== row.real_sec }">
                  {{ row.effective_text }}
                </td>
                <td data-label="说明" class="tiny muted">{{ row.note }}</td>
              </tr>
            </tbody>
          </table>
          <p v-if="params.demo_map.hard_rule" class="tiny dim pre-wrap">
            {{ params.demo_map.hard_rule }}
          </p>
        </div>
      </section>
    </details>

    <!-- ------------------------------------------------------ 阈值配置 -->
    <section class="panel">
      <div class="panel-head">
        <div>
          <div class="panel-title">阈值配置</div>
          <div v-if="shownExpert" class="panel-sub">
            来源 {{ params?.source }} · 版本 v{{ params?.version }} · 当前档位 {{ params?.profile }}
            <span v-if="params?.degraded" class="tag danger">配置降级</span>
          </div>
          <div v-else class="panel-sub">
            按班次查看生效阈值与读数<InfoHint text="按班次档位查看生效阈值与探头读数；数值修改在专家模式。" label="阈值查看说明" />
          </div>
        </div>
        <div class="row">
          <template v-if="shownExpert">
            <span v-if="dirtyRows.length" class="tag warn">{{ dirtyRows.length }} 行待保存</span>
            <span v-else-if="dirtyDraft" class="tag warn">加速因子待应用</span>
            <button type="button" class="btn ghost sm" :disabled="draftLocked" @click="load">刷新参数</button>
            <button type="button" class="btn ghost sm" :disabled="draftLocked || !dirtyDraft"
                    @click="resetDraft">
              撤销
            </button>
            <button type="button" class="btn sm" :disabled="!canParam || !!busy || !dirtyRows.length"
                    @click="saveParams">
              保存并热更新
            </button>
          </template>
          <button v-if="canToggleExpert" type="button" class="btn" :class="shownExpert ? 'ghost sm' : 'sm'"
                  @click="openExpert">
            {{ shownExpert ? '返回值班视角' : '专家模式' }}
          </button>
        </div>
      </div>

      <div class="panel-body">
        <!-- ================================ 值班视角（默认，只读） -->
        <div v-if="!shownExpert" class="operator-console">
          <div class="tier-switch" role="tablist" aria-label="按班次档位查看阈值">
            <button v-for="tab in TIER_TABS" :key="tab.key" type="button" role="tab"
                    class="tier-tab" :class="{ on: viewedTier === tab.key }"
                    :aria-selected="viewedTier === tab.key ? 'true' : 'false'"
                    @click="selectTier(tab.key)">
              <b>{{ tab.label }}</b>
              <span class="tiny muted">{{ tab.hint }}</span>
              <em v-if="effectiveTier === tab.key" class="tag"
                  :class="manualProfile ? 'warn' : 'ok'">
                {{ manualProfile ? '人工接管' : '当前生效' }}
              </em>
            </button>
          </div>

          <div class="tier-meta">
            <p class="tiny dim">
              系统现在是「{{ tierLabel(effectiveTier) }}」<template v-if="manualProfile">（人工接管中；排班本档为「{{ tierLabel(params?.schedule_profile || effectiveTier) }}」）</template>，下方展示「{{ tierLabel(viewedTier) }}」的阈值与探头实时读数。
              <template v-if="canParam">读数无异常即可切换档位<InfoHint text="读数确认无异常后可一键切换档位（服务端预检 + 二次确认 + 审计留痕）。" label="切档说明" />。</template>
              <template v-else>档位切换由值班长 / 管理员执行。</template>
            </p>
            <span class="spacer"></span>
            <button v-if="canParam && viewedTier !== effectiveTier" type="button"
                    class="btn sm" :disabled="!!busy"
                    @click="askSwitchTier(viewedTier)">
              切换到此档（{{ tierLabel(viewedTier) }}）
            </button>
            <button v-if="canParam && manualProfile" type="button"
                    class="btn ghost sm" :disabled="!!busy"
                    @click="restoreAuto">
              恢复排班自动
            </button>
          </div>

          <section v-for="group in ruleGroups" :key="group.key" class="op-group"
                   :class="`tone-${domainStatuses[group.key]?.tone || 'plain'}`">
            <header class="op-group-head">
              <h3>{{ group.label }}</h3>
              <span class="tag" :class="domainStatuses[group.key]?.tone || 'plain'">
                {{ domainStatuses[group.key]?.text }}
              </span>
            </header>
            <div v-for="crit in group.criteria" :key="crit.key" class="op-line"
                 :class="{ off: operatorLines[crit.key]?.off }">
              <span class="op-cond">
                <span class="op-name tiny dim">{{ critDisplayName(crit) }}</span>
                <template v-for="(part, i) in operatorLines[crit.key]?.cond || []" :key="i">
                  <b v-if="typeof part === 'object'" class="mono">{{ part.v }}</b>
                  <template v-else>{{ part }}</template>
                </template>
              </span>
              <span class="op-act tiny"><Icon name="shield" :size="12" /> {{ operatorLines[crit.key]?.act }}</span>
              <span class="op-now mono" :class="operatorLines[crit.key]?.tone">{{ operatorLines[crit.key]?.now }}</span>
              <div v-if="recentUpdates[crit.key]" class="op-updated tiny">
                <span class="tag ok">已更新</span> {{ recentUpdates[crit.key].text }}
              </div>
            </div>
          </section>
        </div>

        <!-- ============ 专家模式：调试面板 = 值班视角 + 编辑态 ============ -->
        <template v-else>
          <p v-if="!canParam" class="tiny warn-text">当前角色只读，无法修改阈值。</p>

          <div class="expert-bar">
            <span v-if="dirtyRows.length" class="tag warn">{{ dirtyRows.length }} 项未保存改动</span>
            <span class="spacer"></span>
            <span class="tiny dim">只读保护项 {{ guardCount }} 项（代码内锁定）</span>
          </div>

          <!-- ============ 按档位编辑：档位是主筛选，判据行是主单元 ============ -->
          <div class="operator-console">
            <div class="tier-switch" role="tablist" aria-label="选择正在编辑的档位">
              <button v-for="tab in TIER_TABS" :key="tab.key" type="button" role="tab"
                      class="tier-tab" :class="{ on: editingTier === tab.key }"
                      :aria-selected="editingTier === tab.key ? 'true' : 'false'"
                      @click="editTier = tab.key">
                <b>{{ tab.label }}</b>
                <span class="tiny muted">{{ tab.hint }}</span>
                <em v-if="effectiveTier === tab.key" class="tag ok">当前生效</em>
                <em v-else-if="editingTier === tab.key" class="tag warn">正在编辑（非当前生效）</em>
              </button>
            </div>
            <p class="tiny dim">
              正在编辑「{{ tierLabel(editingTier) }}」<template v-if="editingTier !== effectiveTier">（非当前生效档；保存后须切到该档才参与判定）</template>。
              <InfoHint text="分组、判据名、动作文案与值班视角逐字一致，只多编辑能力与原始字段。" label="编辑视角说明" />
            </p>

            <section v-for="group in ruleGroups" :key="group.key" class="op-group">
              <header class="op-group-head">
                <h3>{{ group.label }}</h3>
                <span class="tiny muted">{{ group.hint }}</span>
                <span class="spacer"></span>
                <span v-if="group.dirtyCount" class="tag warn">{{ group.dirtyCount }} 处待保存</span>
              </header>
              <div v-for="crit in group.criteria" :key="crit.key" class="crit-card"
                   :class="{ highlight: highlightCrit === crit.key, off: !rulesForEdit(crit).some((r) => Number(r.enabled) !== 0) }"
                   :data-crit="crit.key">
                <div class="crit-head">
                  <strong>{{ critDisplayName(crit) }}</strong>
                  <span class="tiny dim mono">{{ crit.metric }}<span v-if="crit.unit"> · {{ crit.unit }}</span></span>
                  <span class="spacer"></span>
                  <span class="tag" :class="critValidate(crit).ok ? 'ok' : 'danger'">
                    {{ critValidate(crit).ok ? '✅ 校验通过' : `⚠ ${critValidate(crit).text}` }}
                  </span>
                </div>
                <!-- 规则行：档位徽标 + 单条规则 ID（不跨档位斜杠并排）+ 条件拆解 -->
                <div v-for="rule in rulesForEdit(crit)" :key="rule.id" class="rule-edit"
                     :class="{ dirty: isDirty(rule), off: !rule.enabled }">
                  <span class="badge mono" :class="{ active: profileBadgeActive(profileKey(rule)) }">{{ PROFILE_BADGE[profileKey(rule)] }}</span>
                  <span class="rid mono tiny dim">#{{ rule.id }}</span>
                  <span class="cond-parts">
                    <template v-if="rule.kind === 'range'">
                      <span class="cmp">{{ KIND_COMPARATOR.range }}</span>
                      <input v-if="showsField(rule, 'lower_bound')" v-model.number="rule.lower_bound" type="number" step="0.1"
                             class="input xs" :aria-label="`规则 ${rule.id} 下限`" :disabled="draftLocked || !canParam" />
                      <span class="dim">~</span>
                      <input v-if="showsField(rule, 'upper_bound')" v-model.number="rule.upper_bound" type="number" step="0.1"
                             class="input xs" :aria-label="`规则 ${rule.id} 上限`" :disabled="draftLocked || !canParam" />
                    </template>
                    <template v-else>
                      <span class="cmp">{{ KIND_COMPARATOR[rule.kind] || '≥' }}</span>
                      <input v-if="showsField(rule, 'upper_bound')" v-model.number="rule.upper_bound" type="number" step="0.1"
                             class="input xs" :aria-label="`规则 ${rule.id} 上限`" :disabled="draftLocked || !canParam" />
                      <template v-if="showsField(rule, 'duration_sec')">
                        <span class="dim">持续</span>
                        <input v-model.number="rule.duration_sec" type="number" step="1"
                               class="input xs short" :aria-label="`规则 ${rule.id} 持续时间`" :disabled="draftLocked || !canParam" />
                        <span class="dim">秒</span>
                      </template>
                      <template v-if="showsField(rule, 'window_sec')">
                        <span class="dim">窗口</span>
                        <input v-model.number="rule.window_sec" type="number" step="1"
                               class="input xs short" :aria-label="`规则 ${rule.id} 时间窗`" :disabled="draftLocked || !canParam" />
                        <span class="dim">秒</span>
                      </template>
                    </template>
                    <span class="dim">级别</span>
                    <select v-model.number="rule.level" class="input xs lv" :aria-label="`规则 ${rule.id} 级别`" :disabled="draftLocked || !canParam">
                      <option :value="0">0</option>
                      <option :value="1">1</option>
                      <option :value="2">2</option>
                      <option :value="3">3</option>
                    </select>
                    <!-- 配置里 enabled 是 0/1（不是 true/false）：用 true-value 保住类型 -->
                    <label class="checkbox-control" :title="rule.enabled ? '已启用，点击停用' : '已停用，点击启用'">
                      <input v-model="rule.enabled" type="checkbox" :true-value="1" :false-value="0"
                             :aria-label="`启用规则 ${rule.id}`" :disabled="draftLocked || !canParam" />
                    </label>
                  </span>
                </div>
                <div class="crit-act tiny">
                  <Icon name="shield" :size="12" /> 动作：{{ critAct(crit) }}（与值班视角同文案，只读）
                </div>
                <div class="crit-reading tiny">
                  <span class="muted">当前读数</span>
                  <span class="mono" :class="critReading(crit).tone">{{ critReading(crit).now }}</span>
                </div>
              </div>
            </section>

            <!-- 代码内保护：guards.py 的阈值不在配置表，单独锁定分组，不混入可编辑卡片 -->
            <section class="op-group locked">
              <header class="op-group-head">
                <h3>代码内保护</h3>
                <span class="tag plain">锁定 · 只读</span>
                <span class="tiny muted">代码内保护 <InfoHint text="resilience/guards.py 阈值写死在代码里，防止配置写错导致保护静默失效。" label="代码内保护说明" /></span>
              </header>
              <div v-for="(label, key) in GUARD_LABEL" :key="key" class="crit-act tiny">
                <Icon name="shield" :size="12" /> {{ label }} —— 不经过本表，配置改动不影响
              </div>
            </section>

            <!-- 保存前 diff：值班视角语言，不写「#7 第2列」 -->
            <div v-if="pendingDiffs.length" class="diff-box">
              <p class="tiny"><strong>本次改动 {{ pendingDiffs.length }} 项<InfoHint text="保存后值班视角对应判据行会带「已更新」标记。" label="改动标记说明" /></strong></p>
              <ul>
                <li v-for="d in pendingDiffs" :key="d.id" class="tiny">{{ d.text }}</li>
              </ul>
            </div>
          </div>
        </template>
      </div>
    </section>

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

/* 契约 §10 T12：删全部 3px 色条，改「8px 语义圆点 + 组名文字标签」。
   去卡片化：上发丝线分组 + surface-2 抬升，不用圆角卡片+阴影。 */
.chan {
  border-top: 1px solid var(--line);
  border-radius: 0;
  padding: var(--sp-3) 0;
  background: none;
  display: flex;
  flex-direction: column;
  gap: var(--sp-2);
  min-width: 0;
}
/* 8px 语义圆点承载色彩，chan-head 已有 strong 组名 + tag 文字标签承载语义 */
.chan-head::before {
  content: ''; width: 8px; height: 8px; border-radius: 0;
  flex: none; background: var(--muted);
}
.chan.danger .chan-head::before { background: var(--danger); }
.chan.warn .chan-head::before { background: var(--warn); }
.chan.ok .chan-head::before { background: var(--ok); }

.chan-head { display: flex; align-items: center; gap: 8px; font-size: var(--fs-2); }
.chan-head strong { flex: 1; min-width: 0; font-size: var(--fs-2); }
.chan-src { display: flex; align-items: center; gap: 5px; flex-wrap: wrap; }
.chip {
  padding: 1px 6px;
  border-radius: var(--radius-pill);
  background: var(--surface-1);
  border: 1px solid var(--line);
  font-size: var(--fs-1);
}
.chan-acts { display: flex; flex-wrap: wrap; gap: 7px; }
.review, .restart-unknown {
  display: flex; align-items: center; justify-content: space-between; gap: 8px;
  padding-top: 8px; border-top: 1px dashed var(--line);
}
.restart-unknown p { margin: 0; line-height: 1.6; }
.restart-unknown .btn { flex: none; }

.signal-row {
  display: flex; align-items: center; gap: 8px; flex-wrap: wrap;
  border-top: 1px solid var(--line);
}

/* ------------------------------------------------------------ 其它块 */
.scale-steps { display: flex; flex-wrap: wrap; gap: 6px; }
.warn-text { color: var(--warn); }

.table-scroll { max-width: 100%; overflow-x: auto; overscroll-behavior-x: contain; }
/* 静默编辑输入观感见下方「判据卡与对比表共用」块 */

/* ---------------------------------------------------------- 判据行格子
   行 = 判据，格子 = 该判据在某档位/口径下的规则。档位徽标是格子的「表头」，
   输入框紧跟其后；格子之间靠徽标与间距分隔，不再画满屏边框。 */
.cells {
  display: flex;
  flex-wrap: wrap;
  gap: 6px 16px;
  min-width: 0;
}
.rule-cell {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 2px 6px;
  margin: -2px -6px;
  border-radius: var(--radius);
  transition: background var(--dur-1) var(--ease-out);
}
.rule-cell.dirty { background: var(--warn-soft); box-shadow: inset 0 0 0 1px var(--warn-soft); }
.rule-cell.dirty .input.xs { border-color: var(--line); background: var(--surface-1); }
/* 停用的格子整体压暗：不用「消失」表达停用——配置还在、只是不参与判定 */
.rule-cell.off { opacity: 0.55; }
.rule-cell.off .badge.active { opacity: 1; }

/* ---------------------------------------------------------- 值班视角
   全局档位 Tab + 自然语言阈值 + 探头读数。一线视角没有徽标、没有变量名、
   没有统计数字；结论写在组头（正常运行/接近上限/超限），阈值数值用 mono
   加粗嵌在句子里——句式是给现场的人读的，不是给 diff 看的。 */
.operator-console { display: grid; gap: var(--sp-4); }
.tier-switch {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 10px;
}
.tier-tab {
  position: relative;
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  gap: 2px;
  padding: 10px 14px;
  border: 1px solid var(--line);
  border-radius: var(--radius);
  background: var(--surface-1);
  cursor: pointer;
  text-align: left;
  font: inherit;
  color: var(--muted);
  transition: border-color var(--dur-1) var(--ease-out),
    background var(--dur-1) var(--ease-out), box-shadow var(--dur-1) var(--ease-out);
}
.tier-tab b { font-size: var(--fs-2); color: var(--text); }
.tier-tab .tag { position: absolute; top: 9px; right: 10px; }@media (hover: hover) {
  .tier-tab:hover { border-color: var(--line); color: var(--text); }
}
@media (pointer: coarse) {
  .tier-tab:active { border-color: var(--line); color: var(--text); }
}

.tier-tab.on {
  border-color: var(--accent);
  box-shadow: 0 0 0 1px var(--accent-line);
  background: var(--accent-soft);
}
.op-group {
  border: 1px solid var(--line);
  border-radius: var(--radius);
  background: var(--surface-1);
  overflow: hidden;
}
.op-group-head {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 10px 14px;
  border-bottom: 1px solid var(--line);
  background: var(--surface-2);
}
.op-group-head h3 { margin: 0; font-size: var(--fs-2); }
.op-group-head .tag { margin-left: auto; }
.op-line {
  display: grid;
  grid-template-columns: minmax(0, 1.4fr) minmax(0, 1fr) auto auto;
  gap: 4px 14px;
  padding: 9px 14px;
  border-bottom: 1px solid var(--line);
  align-items: baseline;
  font-size: var(--fs-2);
}
.op-name { display: block; margin-bottom: 2px; }
.op-edit { justify-self: end; }
.op-updated {
  grid-column: 1 / -1;
  display: flex;
  align-items: center;
  gap: 8px;
  color: var(--ok-ink);
  padding: 5px 10px;
  border-radius: var(--radius);
  background: var(--ok-soft, var(--surface-2));
}
.op-line:last-child { border-bottom: none; }
.op-line.off { opacity: 0.55; }
.op-cond { color: var(--text); min-width: 0; }
.op-cond b { font-weight: 700; font-size: var(--fs-2); }
.op-act { display: inline-flex; align-items: center; gap: 5px; color: var(--muted); min-width: 0; }
.op-now { justify-self: end; font-weight: 600; white-space: nowrap; }
.op-now.ok { color: var(--ok-ink); }
.op-now.warn { color: var(--warn-ink); }
.op-now.danger { color: var(--danger-ink); }
.op-now.plain { color: var(--muted); font-weight: 400; }

/* --------------------------------------- 专家骨架：档位筛选 + 判据卡片
   调试面板复用值班视角的骨架（tier-switch / op-group），只加编辑态。
   输入框沿用「静默编辑」观感：默认纯数字，hover/focus 显边框。 */
.expert-bar {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
}
.crit-card {
  display: grid;
  gap: 7px;
  padding: 10px 14px;
  border-bottom: 1px solid var(--line);
  transition: background var(--dur-1) var(--ease-out), box-shadow var(--dur-1) var(--ease-out);
}
.crit-card:last-child { border-bottom: none; }
.crit-card.off { opacity: 0.6; }
/* 入口联动高亮：从值班视角跳进来时短暂描边，定位不靠找 */
.crit-card.highlight {
  background: var(--accent-soft);
  box-shadow: inset 3px 0 0 var(--accent);
}
.crit-head { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.crit-head strong { font-size: var(--fs-2); }
.rule-edit {
  display: flex;
  align-items: center;
  gap: 7px;
  flex-wrap: wrap;
  padding: 2px 0;
}
.rule-edit.dirty { background: var(--warn-soft); box-shadow: inset 0 0 0 1px var(--warn-soft); border-radius: var(--radius); }
.rule-edit.off { opacity: 0.55; }
.rid { flex: none; min-width: 30px; }
.cond-parts { display: inline-flex; align-items: center; gap: 6px; flex-wrap: wrap; min-width: 0; }
.cmp {
  flex: none;
  padding: 1px 7px;
  border: 1px solid var(--line);
  border-radius: var(--radius-pill);
  background: var(--surface-2);
  color: var(--muted);
  font-size: var(--fs-1);
  font-family: var(--font-body);
}
.crit-act { display: flex; align-items: center; gap: 5px; color: var(--muted); }
.crit-reading { display: flex; align-items: baseline; gap: 8px; }
.crit-reading .mono { font-weight: 600; }
.crit-reading .mono.ok { color: var(--ok-ink); }
.crit-reading .mono.warn { color: var(--warn-ink); }
.crit-reading .mono.danger { color: var(--danger-ink); }
.crit-reading .mono.plain { color: var(--muted); font-weight: 400; }

/* 判据卡与对比表共用「静默编辑」输入观感 */
.crit-card .input.xs,
.threshold-table .input.xs {
  width: 72px;
  min-height: 32px;
  padding: 3px 6px;
  font-size: 12.5px;
  text-align: right;
  border-color: transparent;
  background: transparent;
  box-shadow: none;
  font-family: var(--font-body);
  font-variant-numeric: tabular-nums;
  font-weight: 600;
  letter-spacing: -0.01em;
  transition: border-color var(--dur-1) var(--ease-out), background var(--dur-1) var(--ease-out);
}
.crit-card .input.xs.short,
.threshold-table .input.xs.short { width: 58px; }
.crit-card .input.xs.lv,
.threshold-table .input.xs.lv { width: 44px; text-align: center; }
@media (hover: hover) {
  .crit-card .input.xs:hover,
  .threshold-table .input.xs:hover { border-color: var(--line); background: var(--surface-1); }
}
@media (pointer: coarse) {
  .crit-card .input.xs:active,
  .threshold-table .input.xs:active { border-color: var(--line); background: var(--surface-1); }
}
.crit-card .input.xs:focus,
.threshold-table .input.xs:focus {
  border-color: var(--accent);
  background: var(--surface-1);
  box-shadow: 0 0 0 3px var(--accent-soft);
}
.crit-card select.input.xs { cursor: pointer; }

/* 代码内保护：锁定分组压暗一点，且不给任何可编辑控件 */
.op-group.locked { opacity: 0.85; }

/* 保存前 diff */
.diff-box {
  padding: 10px 14px;
  border: 1px dashed var(--warn);
  border-radius: var(--radius);
  background: var(--warn-soft);
}
.diff-box p { margin: 0 0 6px; }
.diff-box ul { margin: 0; padding: 0 0 0 18px; display: grid; gap: 3px; }

.group-toggle.static { cursor: default; }

/* 档位说明 + 切换动作行：文案压住宽度，按钮靠右成组 */
.tier-meta {
  display: flex;
  align-items: center;
  gap: 12px;
  flex-wrap: wrap;
}
.tier-meta p { margin: 0; flex: 1 1 260px; min-width: 0; }
.tier-check { display: grid; gap: 6px; }
.tier-fire-list {
  list-style: none;
  margin: 0;
  padding: 0;
  display: grid;
  gap: 4px;
}
.tier-fire-list li {
  color: var(--danger-ink);
  padding: 6px 10px;
  border-radius: var(--radius);
  background: var(--danger-soft);
  border: 1px solid var(--danger);
}
.ok-text { color: var(--ok-ink); margin: 0; }
@media (max-width: 720px) {
  .tier-switch { grid-template-columns: 1fr; }
  .op-line { grid-template-columns: 1fr; gap: 2px; }
  .op-now { justify-self: start; }
}

/* ---------------------------------------------------------- 分组表
   一级组头：判据域 + 一句话口径 + 档位徽标 + 待保存/停用计数。
   整行可点；折叠的组不渲染子行，15 个判据行收敛成 5 个组头。 */
.group-head th { padding: 0; background: var(--surface-2); }
.group-toggle {
  display: flex;
  align-items: center;
  gap: 8px;
  width: 100%;
  min-height: 40px;
  padding: 9px 12px;
  border: 0;
  background: none;
  cursor: pointer;
  font: inherit;
  color: var(--text);
  text-align: left;
  transition: background var(--dur-1) var(--ease-out);
}@media (hover: hover) {
  .group-toggle:hover { background: var(--surface-2); }
}
@media (pointer: coarse) {
  .group-toggle:active { background: var(--surface-2); }
}

.caret {
  flex: none;
  color: var(--muted);
  transition: transform var(--dur-2) var(--ease-out);
}
.caret.open { transform: rotate(90deg); }
.g-label { flex: none; font-weight: 600; font-size: var(--fs-2); white-space: nowrap; }
.g-hint {
  flex: 0 1 auto;
  font-size: var(--fs-1);
  color: var(--muted);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.g-profiles { display: inline-flex; gap: 4px; flex: none; }
.badge {
  padding: 1px 7px;
  border-radius: var(--radius-pill);
  border: 1px solid var(--line);
  background: var(--surface-1);
  color: var(--muted);
  font-size: var(--fs-1);
  white-space: nowrap;
}
/* 高亮 = 这条规则此刻真的在参与判定（当前档位 / 当前口径） */
.badge.active {
  border-color: var(--accent-line);
  background: var(--accent-soft);
  color: var(--accent-ink);
  font-weight: 600;
}
.g-count { flex: none; font-size: var(--fs-1); color: var(--muted); }
.metric-line { display: flex; align-items: center; gap: 6px; flex-wrap: wrap; }
.threshold-table { min-width: 560px; }
@media (max-width: 720px) {
  .threshold-table { min-width: 0; }
}

.audit { list-style: none; margin: 0; padding: 0; display: flex; flex-direction: column; gap: 5px; }
.audit li { display: flex; align-items: center; gap: 7px; min-width: 0; }

.row.wrap { flex-wrap: wrap; }
.advanced { padding: 12px 14px; border: 1px solid var(--line); border-radius: var(--radius); background: var(--surface-1); }
.advanced > summary { cursor: pointer; font-size: var(--fs-2); font-weight: 600; list-style-position: inside; }
.advanced[open] > summary { margin-bottom: 12px; }
details.panel > summary { cursor: pointer; margin-bottom: 12px; list-style-position: inside; font-weight: 600; }
</style>
