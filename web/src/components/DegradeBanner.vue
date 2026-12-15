<script setup>
/**
 * 降级横幅：**整站唯一一处**说「什么能力没了」的地方。
 *
 * 后端 `build_degrade()` 已经把三端文案、受影响能力、严重度都算好了，这里只
 * 负责渲染。默认折叠成一行，避免降级说明挤掉总览的安全状态与当前动作。
 */
import { computed, ref } from 'vue'
import Icon from './Icon.vue'
import { brokenCapabilities, degrade, isDegraded } from '../stores/live'

const open = ref(false)
const severity = computed(() => degrade.value?.severity || 'normal')
const headline = computed(() => degrade.value?.headline || '')
const forcedOpen = computed(() => severity.value === 'offline')
const tone = computed(() => severity.value === 'offline' ? 'danger' : 'warn')
const webText = computed(() => degrade.value?.channels?.web || {})
const broken = computed(() => brokenCapabilities.value)
</script>

<template>
  <div v-if="isDegraded" class="banner" :class="tone">
    <button
      class="head"
      type="button"
      @click="open = !open"
      :disabled="forcedOpen"
      :aria-expanded="forcedOpen || open"
      aria-controls="degrade-detail"
    >
      <Icon :name="severity === 'offline' ? 'ban' : 'alert'" :size="15" />
      <span class="headline">{{ headline }}</span>
      <span class="spacer"></span>
      <span v-if="!forcedOpen" class="toggle tiny">
        {{ open ? '收起' : `查看 ${broken.length} 项受影响能力` }}
      </span>
      <span v-else class="toggle tiny">须人工值守</span>
    </button>
    <div v-if="open || forcedOpen" id="degrade-detail" class="detail">
      <p v-if="webText.detail" class="web-line">{{ webText.detail }}</p>
      <ul class="caps">
        <li v-for="cap in broken" :key="cap.key">
          <span class="tag" :class="cap.state === 'off' ? 'danger' : 'warn'">
            {{ cap.state === 'off' ? '不可用' : '降级' }}
          </span>
          <strong>{{ cap.label }}</strong>
          <span class="muted">{{ cap.reason }}</span>
        </li>
      </ul>
      <p class="hint"><strong>当前补偿：</strong>{{ degrade?.compensation }}</p>
      <p class="hint tiny muted">能力状态不代表事故已复核；处置与复位须另行完成。</p>
    </div>
  </div>
</template>

<style scoped>
.banner {
  border-bottom: 1px solid var(--line);
  background: var(--surface-1);
}
.banner.warn { background: var(--surface-1); border-bottom: 2px solid var(--warn); }
.banner.danger { background: var(--surface-1); border-bottom: 2px solid var(--danger); }

.head {
  display: flex;
  align-items: center;
  gap: 9px;
  width: 100%;
  min-height: 38px;
  padding: 8px 18px;
  background: none;
  border: none;
  cursor: pointer;
  text-align: left;
  font-size: var(--fs-1);
}
.head[disabled] { cursor: default; }
.banner.warn .head { color: var(--warn-ink); }
.banner.danger .head { color: var(--danger-ink); }
.headline { font-weight: 600; }
.toggle { color: var(--muted); white-space: nowrap; }

.detail {
  padding: 0 18px 13px 42px;
  font-size: var(--fs-1);
  color: var(--muted);
}
.web-line { margin: 0 0 9px; }
.caps { margin: 0; padding: 0; list-style: none; display: grid; gap: 6px; }
.caps li { display: flex; align-items: baseline; gap: 8px; flex-wrap: wrap; }
.caps strong { font-weight: 600; color: var(--text); }
.hint { margin: 10px 0 0; line-height: 1.6; }

@media (max-width: 720px) {
  .head { align-items: flex-start; padding: 9px 14px; }
  .headline { flex: 1; }
  .detail { padding: 0 14px 12px 38px; }
}
</style>
