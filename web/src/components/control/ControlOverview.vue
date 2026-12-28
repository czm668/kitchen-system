<script setup>
/**
 * 控制页「实时总览」：三通道 + 独立 GPIO 信号（A7-09）。
 *
 * 只负责呈现与触发：通道状态、动作清单、复核票数全部来自
 * `composables/useControlChannels.js`（由 `ControlView` 组合后经 `vm` 传入），
 * 本组件不缓存、不衍生第二份「通道是否正常」。
 *
 * 动作为什么要输动作名才给执行、CH3 为什么要双通道复核，见该 composable 头部。
 */
import CredibilityDot from '../CredibilityDot.vue'
import Icon from '../Icon.vue'
import InfoHint from '../InfoHint.vue'
import { live } from '../../stores/live'

const props = defineProps({ vm: { type: Object, required: true } })
const vm = props.vm
</script>

<template>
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
          <span class="tag" :class="vm.online ? 'ok' : 'danger'">
            <span class="dot" :class="{ pulse: !vm.online }"></span>
            {{ vm.online ? '联网' : '断网（本地保护仍生效）' }}
          </span>
        </span>
      </div>

      <div class="panel-body grid grid-3">
        <div v-for="row in vm.channelRows" :key="row.name" class="chan" :class="row.tone">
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
              :disabled="!!vm.busy || !vm.canRestore"
              @click="vm.askRestartAcknowledgement(row.name)"
            >
              人工核查并确认
            </button>
          </div>

          <div class="chan-acts">
            <!-- 隔离动作给完整 34px 尺寸，恢复动作降为 sm：
                 两者并排时，「关阀」必须比「复位」更容易点中，也更容易看见 -->
            <button
              v-for="act in vm.actionsOf(row.name)"
              :key="act.action"
              type="button"
              class="btn"
              :class="act.kind === 'restore' ? 'ghost sm' : 'danger'"
              :disabled="!!vm.busy"
              @click="vm.askAction(act.action, act.label)"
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
              :disabled="!!vm.busy || !vm.canReview"
              @click="vm.reviewChannel('CH3')"
            >
              登记本端复核
            </button>
            <button
              v-if="vm.demoEnabled && row.reviews < 2"
              type="button"
              class="btn ghost sm"
              :disabled="!!vm.busy || !vm.canReview"
              @click="vm.reviewChannel('CH3', 'tft')"
            >
              模拟 TFT 复核（演示）
            </button>
          </div>
        </div>
      </div>

      <div class="panel-body signal-row">
        <span class="tiny muted">独立 GPIO（不受互锁）</span>
        <button
          v-for="act in vm.actionsOf('GPIO_SIGNAL', 'signal')"
          :key="act.action"
          type="button"
          class="btn ghost sm"
          :disabled="!!vm.busy"
          @click="vm.askAction(act.action, act.label)"
        >
          {{ act.label }}
        </button>
        <span class="spacer"></span>
        <span v-if="live.overview?.guards?.tripped?.length" class="tag danger">
          保护触发中：{{ live.overview.guards.tripped.map((k) => vm.GUARD_LABEL[k] || k).join('、') }}
        </span>
      </div>
    </section>
</template>

<style scoped>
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
</style>
