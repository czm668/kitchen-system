<script setup>
/**
 * 控制页「危险操作」：模拟报警注入 + 最近操作留痕（A7-09，仅专家模式可见）。
 *
 * 注入只影响下一帧采样、带 demo 标记进事件流并写审计；档位真切换的确认框与
 * 预检逻辑在 `composables/useControlDanger.js`，由 `ControlView` 挂载到页面级
 * 对话框（浮层，不影响本块布局）。失败动作同样留痕——它比成功的那次更值得追溯。
 */
import InfoHint from '../InfoHint.vue'
import { fmtDateTime } from '../../utils/format'

const props = defineProps({ vm: { type: Object, required: true } })
const vm = props.vm
</script>

<template>
    <details v-if="vm.shownExpert" class="advanced">
      <summary>模拟报警与最近操作（高级）</summary>
      <div class="grid grid-2">
      <section v-if="vm.demoEnabled" class="panel">
        <div class="panel-head">
          <div>
            <div class="panel-title">模拟报警演示</div>
            <div class="panel-sub">仅影响下一帧采样<InfoHint text="只影响下一帧采样，不改阈值、不改保护逻辑。" label="模拟注入说明" /></div>
          </div>
        </div>
        <div class="panel-body stack">
          <div class="row wrap">
            <button
              v-for="preset in vm.INJECT_PRESETS"
              :key="preset.key"
              type="button"
              class="btn danger sm"
              :disabled="!!vm.busy || !vm.canTrip"
              @click="vm.inject(preset)"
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
          <button type="button" class="btn ghost sm" @click="vm.loadAudit">刷新</button>
        </div>
        <div class="panel-body">
          <div v-if="!vm.audit.length" class="empty tiny">暂无记录</div>
          <ul v-else class="audit">
            <li v-for="entry in vm.audit" :key="entry.id" class="tiny">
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
</template>

<style scoped>
.audit { list-style: none; margin: 0; padding: 0; display: flex; flex-direction: column; gap: 5px; }
.audit li { display: flex; align-items: center; gap: 7px; min-width: 0; }
.row.wrap { flex-wrap: wrap; }
.advanced { padding: 12px 14px; border: 1px solid var(--line); border-radius: var(--radius); background: var(--surface-1); }
.advanced > summary { cursor: pointer; font-size: var(--fs-2); font-weight: 600; list-style-position: inside; }
.advanced[open] > summary { margin-bottom: 12px; }
</style>
