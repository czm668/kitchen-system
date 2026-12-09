<script setup>
/**
 * 操作流程引导（新手上路）。
 *
 * 目的：把「12 个页面从哪开始用」讲清楚，而不是让新人在侧栏里自己猜。
 * 按使用场景的 4 组（运行监控 / 业务执行 / 食安合规 / 经营配置）逐步引导，
 * 每组列出功能并提供「去这里」直达；可跳过、可重看（顶栏入口再次打开）。
 *
 * 完全自包含：打开/关闭由父组件控制，是否已看过由父组件用 localStorage 记忆。
 */
import { computed, ref, watch } from 'vue'
import Icon from './Icon.vue'

const props = defineProps({
  open: { type: Boolean, default: false },
  groups: { type: Array, default: () => [] },
})
const emit = defineEmits(['close', 'go'])

const step = ref(0)
watch(() => props.open, (value) => { if (value) step.value = 0 })

const group = computed(() => props.groups[step.value] || null)
const isLast = computed(() => step.value >= props.groups.length - 1)

function next() {
  if (isLast.value) emit('close')
  else step.value += 1
}
function prev() {
  if (step.value > 0) step.value -= 1
}
function goHere() {
  const first = group.value && group.value.items && group.value.items[0]
  if (first) emit('go', first.path)
}
</script>

<template>
  <Teleport to="body">
    <Transition name="fade">
      <div v-if="open" class="ob-scrim" @click.self="emit('close')">
        <section class="ob-card" role="dialog" aria-modal="true" aria-labelledby="ob-title">
          <header class="ob-head">
            <span class="ob-badge"><Icon name="spark" :size="16" /></span>
            <h3 id="ob-title">新手上路 · 四步看懂系统</h3>
            <span class="spacer"></span>
            <button class="btn ghost sm" type="button" aria-label="关闭引导" @click="emit('close')">
              <Icon name="close" :size="14" />
            </button>
          </header>

          <div class="ob-body">
            <div class="ob-progress" role="group" aria-label="引导进度">
              <span v-for="(g, i) in groups" :key="g.name" class="ob-dot"
                    :class="{ on: i === step, done: i < step }"></span>
            </div>

            <template v-if="group">
              <p class="ob-step">第 {{ step + 1 }} / {{ groups.length }} 步</p>
              <h4 class="ob-group">{{ group.name }}</h4>
              <ul class="ob-items">
                <li v-for="it in group.items" :key="it.key">
                  <Icon :name="it.icon" :size="15" class="ob-ico" />
                  <span class="ob-it-label">{{ it.label }}</span>
                  <span class="ob-it-desc">{{ it.desc }}</span>
                </li>
              </ul>
            </template>
          </div>

          <footer class="ob-foot">
            <button class="btn ghost sm" type="button" @click="emit('close')">跳过</button>
            <span class="spacer"></span>
            <button class="btn sm" type="button" :disabled="step === 0" @click="prev">上一步</button>
            <button v-if="group && group.items.length" class="btn ghost sm" type="button" @click="goHere">
              去这里
            </button>
            <button class="btn primary sm" type="button" @click="next">{{ isLast ? '完成' : '下一步' }}</button>
          </footer>
        </section>
      </div>
    </Transition>
  </Teleport>
</template>

<style scoped>
.ob-scrim {
  position: fixed;
  inset: 0;
  background: rgba(1, 4, 9, 0.55);
  backdrop-filter: blur(3px);
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 20px;
  z-index: 95;
}
.ob-card {
  width: min(560px, 100%);
  background: var(--surface-1);
  border: 1px solid var(--line);
  border-radius: var(--radius);
  box-shadow: var(--shadow-float);
  overflow: hidden;
}
.ob-head {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 15px 18px;
  border-bottom: 1px solid var(--line);
}
.ob-badge {
  width: 30px;
  height: 30px;
  border-radius: 8px;
  display: flex;
  align-items: center;
  justify-content: center;
  background: var(--accent-soft);
  color: var(--accent-ink);
  flex: none;
}
.ob-head h3 { color: var(--text); font-size: var(--fs-2); }
.spacer { flex: 1; }

.ob-body { padding: 18px; }
.ob-progress { display: flex; gap: 6px; margin-bottom: 14px; }
.ob-dot {
  width: 26px;
  height: 4px;
  border-radius: 2px;
  background: var(--surface-2);
}
.ob-dot.done { background: var(--accent-line); }
.ob-dot.on { background: var(--accent-solid); }

.ob-step { margin: 0 0 4px; font-size: var(--fs-1); color: var(--muted); }
.ob-group { margin: 0 0 12px; color: var(--text); font-size: 18px; }
.ob-items { list-style: none; margin: 0; padding: 0; display: flex; flex-direction: column; gap: 10px; }
.ob-items li {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 10px 12px;
  border: 1px solid var(--line);
  border-radius: var(--radius);
  background: var(--surface-2);
}
.ob-ico { color: var(--accent-ink); flex: none; }
.ob-it-label { color: var(--text); font-weight: 600; font-size: var(--fs-2); }
.ob-it-desc { color: var(--muted); font-size: var(--fs-1); margin-left: auto; text-align: right; }

.ob-foot {
  display: flex;
  align-items: center;
  gap: 9px;
  padding: 14px 18px;
  border-top: 1px solid var(--line);
  background: var(--surface-2);
}
</style>