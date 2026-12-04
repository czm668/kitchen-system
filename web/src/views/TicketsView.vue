<script setup>
/**
 * A7-07 工单中心。
 *
 * ## 三类工单合流而不是分三个页签
 *
 * 现场运维关心的是「今天有几件事要处理」，不关心它来自传感器、消毒柜还是
 * 规则引擎。分页签会让「消毒返工」和「探头坏了」各自躺在不同页签里，交接班
 * 时漏掉一个。所以一张表，用 `source` 列溯源。
 *
 * ## 为什么消毒类工单不能在这里接单
 *
 * 消毒返工单的闭环是「重新消毒一次并达标」，跑一遍 `DisinfectionService` 才会
 * 自动关单。在页面上点「关单」等于跳过复消——批次照样出库，合规记录却是假的。
 * 所以后端对 `dis-*` / `rw-*` 直接拒绝，页面上也把按钮置灰并写明原因。
 *
 * ## 「超时」为什么单独一列而不是只改颜色
 *
 * 超时工单要触发升级（`due_escalations`）。只把行染红，接班的第二个人复制
 * 表格到聊天工具里就丢了信息。单列一栏 `超时` 能被筛、能被引用。
 */
import { computed, onMounted, ref } from 'vue'
import ConfirmDialog from '../components/ConfirmDialog.vue'
import Icon from '../components/Icon.vue'
import { api } from '../api/client'
import StateBlock from '../components/StateBlock.vue'
import { can } from '../stores/auth'
import { toastError, toastOk, toastWarn } from '../composables/useToast'
import { createRequestScope } from '../utils/requestScope'
import { TICKET_STATE, describe, fmtDuration } from '../utils/format'
import { useLiveRefresh } from '../composables/useLiveRefresh'

const scope = createRequestScope()
const tickets = ref([])
const loaded = ref(false)
const loading = ref(true)
const error = ref('')
const stale = ref(false)
const filter = ref('open')
const sourceFilter = ref('all')
const severityFilter = ref('all')
const keyword = ref('')
const collapseRepeated = ref(true)
const expandedGroups = ref([])
const busy = ref('')
const closeTarget = ref(null)
const closeNote = ref('')

const SOURCE_LABEL = {
  sensor: '传感器故障',
  disinfection: '消毒',
  rule: '规则告警',
}
const TYPE_LABEL = {
  sensor_fault: '传感器故障',
  disinfection_rework: '复消',
  rework: '复消',
  unattended: '长时无人',
  gas_disposal: '燃气处置',
  cleanup: '清理',
  capability_degraded: '能力降级',
}
const LEVEL_LABEL = { 1: '提示', 2: '警告', 3: '严重' }

const writable = computed(() => can('ticket.write'))

const shown = computed(() => {
  const kw = keyword.value.trim().toLowerCase()
  const rows = tickets.value.filter((row) => {
    if (filter.value !== 'all' && row.state === 'closed') return false
    if (sourceFilter.value !== 'all' && row.source !== sourceFilter.value) return false
    if (severityFilter.value === 'overdue' && !row.overdue) return false
    if (severityFilter.value === 'critical' && (row.level || 1) < 2) return false
    if (kw && !`${row.message || ''} ${row.detail || ''} ${row.metric || ''} ${row.id}`
      .toLowerCase().includes(kw)) return false
    return true
  })
  // 超时优先，其次级别与已开时长；避免一般告警挡住必须升级的工单。
  return [...rows].sort((a, b) => {
    if ((a.state === 'closed') !== (b.state === 'closed')) {
      return a.state === 'closed' ? 1 : -1
    }
    if (Boolean(a.overdue) !== Boolean(b.overdue)) return a.overdue ? -1 : 1
    if ((b.level || 1) !== (a.level || 1)) return (b.level || 1) - (a.level || 1)
    return (b.age_sec || 0) - (a.age_sec || 0)
  })
})

function sensorGroupKey(row) {
  if ((row.source !== 'sensor' && row.type !== 'sensor_fault') || !row.metric) return ''
  return `sensor:${row.metric}:L${row.level || 1}:${row.overdue ? 'overdue' : 'normal'}`
}

function isTicketGroup(row) { return Boolean(row?.group_key) }

function toggleGroup(key) {
  expandedGroups.value = expandedGroups.value.includes(key)
    ? expandedGroups.value.filter((item) => item !== key)
    : [...expandedGroups.value, key]
}

const displayRows = computed(() => {
  if (!collapseRepeated.value) return shown.value
  const groups = new Map()
  const out = []
  for (const row of shown.value) {
    const key = sensorGroupKey(row)
    if (!key) { out.push(row); continue }
    if (!groups.has(key)) {
      const group = {
        group_key: key, metric: row.metric, source: row.source, type: row.type,
        level: row.level, overdue: false, state: 'group', children: [],
      }
      groups.set(key, group)
      out.push(group)
    }
    const group = groups.get(key)
    group.children.push(row)
    group.overdue ||= row.overdue
    group.level = Math.max(group.level || 1, row.level || 1)
  }
  return out.flatMap((row) => {
    if (!isTicketGroup(row) || row.children.length < 2 || expandedGroups.value.includes(row.group_key)) {
      return isTicketGroup(row) ? row.children : [row]
    }
    return [row]
  })
})

const openCount = computed(
  () => loaded.value ? tickets.value.filter((row) => row.state !== 'closed').length : null)

const totalCount = computed(() => loaded.value ? tickets.value.length : null)

const overdueCount = computed(
  () => loaded.value ? tickets.value.filter((row) => row.overdue).length : null)

function closable(row) {
  // 传感器工单是数字 id；规则告警是 `rule-N` 字符串，同样由管理端处置。
  // 消毒类 `dis-N` / `rw-N` 仍不可在这里关（闭环是重新消毒）。
  return typeof row.id === 'number' || String(row.id).startsWith('rule-')
}

/**
 * `silent`：由 useLiveRefresh 的兜底轮询/事件刷新调用（每 30s 一次）。
 * 静默轮询失败时只置 error/stale——页面顶部出现「数据已过期」横幅，
 * **不弹 toast**：断网时每 30 秒弹一条「加载失败」会把 toast 宿主刷成瀑布，
 * 用户唯一的可用信息（旧数据）反而被挡住。手动刷新（silent=false）才 toast。
 */
async function load({ silent = false } = {}) {
  const token = scope.begin()
  if (!silent) loading.value = true
  if (!silent) {
    error.value = ''
    stale.value = false
  }
  try {
    const data = await api.get('/api/tickets')
    if (!scope.isCurrent(token)) return
    tickets.value = data.tickets || []
    loaded.value = true
    error.value = ''
    stale.value = false
  } catch (err) {
    if (!scope.isCurrent(token)) return
    error.value = err.message || '工单加载失败'
    stale.value = loaded.value
    if (!silent) toastError(err, '工单加载失败')
  } finally {
    // 静默轮询不碰 loading：手动刷新进行中时不被轮询提前关掉
    if (scope.isCurrent(token) && !silent) loading.value = false
  }
}

async function ack(row) {
  busy.value = String(row.id)
  try {
    await api.post(`/api/tickets/${row.id}/ack`, {})
    toastOk(`工单 #${row.id} 已接单`)
    await load()
  } catch (err) {
    toastError(err, '接单失败')
  } finally {
    busy.value = ''
  }
}

async function confirmClose() {
  const row = closeTarget.value
  if (!row || busy.value) return
  const note = closeNote.value.trim()
  if (!note) { toastWarn('请填写处置说明后再关单'); return }
  busy.value = String(row.id)
  try {
    await api.post(`/api/tickets/${row.id}/close`, { note })
    toastOk(`工单 #${row.id} 已关闭`)
    closeTarget.value = null
    closeNote.value = ''
    await load()
  } catch (err) {
    toastError(err, '关单失败')
  } finally {
    busy.value = ''
  }
}

function openClose(row) {
  closeTarget.value = row
  closeNote.value = ''
}

function resetFilters() {
  sourceFilter.value = 'all'
  severityFilter.value = 'all'
  keyword.value = ''
}

useLiveRefresh(load, { events: ['ticket', 'rule', 'channel', 'fault-escalate', 'complaint'] })
onMounted(load)
</script>

<template>
  <div class="stack">
    <div class="toolbar">
      <div class="seg">
        <button type="button" class="seg-btn" :class="{ active: filter === 'open' }"
                @click="filter = 'open'">待处理 {{ openCount ?? '—' }}</button>
        <button type="button" class="seg-btn" :class="{ active: filter === 'all' }"
                @click="filter = 'all'">全部 {{ totalCount ?? '—' }}</button>
      </div>
      <span v-if="overdueCount" class="tag danger">
        <Icon name="alert" :size="11" />{{ overdueCount }} 张已超时，需升级
      </span>
      <select v-model="sourceFilter" class="select sm" aria-label="按来源筛选工单">
        <option value="all">全部来源</option>
        <option value="sensor">传感器</option>
        <option value="disinfection">消毒</option>
        <option value="rule">规则告警</option>
      </select>
      <select v-model="severityFilter" class="select sm" aria-label="按紧急程度筛选工单">
        <option value="all">全部紧急度</option>
        <option value="overdue">仅看超时</option>
        <option value="critical">警告及以上</option>
      </select>
      <input v-model="keyword" class="input sm" type="search" placeholder="搜索指标或内容"
             aria-label="搜索工单" />
      <label class="repeat-toggle">
        <input v-model="collapseRepeated" type="checkbox" /> 折叠重复故障
      </label>
      <span class="spacer"></span>
      <button class="btn ghost sm" type="button" @click="load" :disabled="loading">
        <Icon name="refresh" :size="12" />刷新
      </button>
    </div>

    <section class="panel">
      <div class="panel-body tight">
        <div v-if="stale" class="notice" role="alert">
          <strong>工单数据已过期</strong> · {{ error }}。下方为上次成功结果。
          <button class="btn ghost sm" type="button" @click="load">重新加载</button>
        </div>
        <StateBlock v-if="loading && !loaded" />
        <StateBlock v-else-if="error && !loaded" state="error" title="工单加载失败" :hint="error">
          <button class="btn ghost sm" type="button" @click="load">重试</button>
        </StateBlock>
        <div v-else-if="!stale && !displayRows.length" class="empty">
          <strong>没有符合筛选条件的工单</strong>
          <span>可清除筛选条件，或等待新的告警与客诉。</span>
          <button class="btn ghost sm" type="button" @click="resetFilters">清除筛选</button>
        </div>
        <table aria-label="表格：来源、级别、内容、状态、已开" v-else class="table cards">
          <thead>
            <tr>
              <th scope="col" style="width: 132px">来源</th>
              <th scope="col" style="width: 88px">级别</th>
              <th scope="col">内容</th>
              <th scope="col" style="width: 96px">状态</th>
              <th scope="col" class="num" style="width: 128px">已开</th>
              <th scope="col" style="width: 140px">操作</th>
            </tr>
          </thead>
          <tbody>
            <template v-for="row in displayRows" :key="isTicketGroup(row) ? `group:${row.group_key}` : String(row.id)">
              <tr v-if="isTicketGroup(row)" class="ticket-group" :class="{ over: row.overdue }">
                <td colspan="6">
                  <div class="group-line">
                    <div class="grow">
                      <strong>{{ row.metric_label || row.metric }} · {{ row.children.length }} 条同类传感器故障</strong>
                      <div class="tiny muted">已合并展示，原始工单与逐条操作仍保留</div>
                    </div>
                    <span class="tag" :class="row.overdue ? 'danger' : ((row.level || 1) >= 2 ? 'danger' : 'warn')">
                      {{ row.overdue ? '含超时' : (LEVEL_LABEL[row.level] || `L${row.level || 1}`) }}
                    </span>
                    <button class="btn ghost sm" type="button" @click="toggleGroup(row.group_key)">
                      展开逐条处置
                    </button>
                  </div>
                </td>
              </tr>
              <tr v-else
                  :class="{ over: row.overdue, critical: (row.level || 1) >= 2 && row.state !== 'closed' }">
              <td data-label="来源">
                <div class="small">{{ SOURCE_LABEL[row.source] || row.source || '—' }}</div>
                <div class="tiny muted mono">{{ TYPE_LABEL[row.type] || row.type || '' }}</div>
              </td>
              <td data-label="级别">
                <span class="tag" :class="(row.level || 1) >= 2 ? 'danger' : 'warn'">
                  {{ LEVEL_LABEL[row.level] || `L${row.level || 1}` }}
                </span>
              </td>
              <td data-label="内容">
                <div class="pre-wrap">{{ row.message || row.detail || '—' }}</div>
                <div v-if="row.metric_label" class="tiny muted">指标 {{ row.metric_label }}</div>
                <div v-else-if="row.metric" class="tiny muted mono">指标 {{ row.metric }}</div>
                <div v-if="row.forbid_outbound" class="tiny" style="color: var(--danger)">
                  已阻止出库
                </div>
              </td>
              <td data-label="状态">
                <span class="tag" :class="describe(TICKET_STATE, row.state).tone">
                  {{ describe(TICKET_STATE, row.state).label }}
                </span>
                <div v-if="row.overdue" class="tiny" style="color: var(--danger)">超时</div>
              </td>
              <td data-label="已开" class="num mono small nowrap">{{ fmtDuration(row.age_sec) }}</td>
              <td class="num">
                <div class="row" style="justify-content: flex-end; gap: 5px">
                  <button
                    v-if="row.state === 'open' && closable(row)"
                    class="btn sm" :disabled="!writable || busy === String(row.id)"
                    @click="ack(row)"
                  >接单</button>
                  <button
                    v-if="closable(row) && row.state !== 'closed'"
                    class="btn ghost sm"
                    :disabled="!writable || busy === String(row.id)"
                    @click="openClose(row)"
                  >关单</button>
                  <span
                    v-if="!closable(row)"
                    class="tiny muted nowrap"
                    title="复消工单由消毒域闭环：重新消毒达标后自动关单"
                  >由消毒域闭环</span>
                </div>
              </td>
              </tr>
            </template>
          </tbody>
        </table>
      </div>
    </section>

    <p class="tiny muted">
      超时工单会升级通知组长；接单后停止重复升级，关闭前仍会保留在待处理列表。
    </p>

    <ConfirmDialog
      :open="!!closeTarget"
      title="关闭工单"
      :target="closeTarget ? `#${closeTarget.id} ${closeTarget.message || ''}` : ''"
      description="关单表示现场已处置完毕。故障不会自动关单，因为「自动关了」会让记录里看不出这次故障发生过。已由他人接单处置的工单，须由另一人复核关单（处置与复核不得为同一人）。"
      :phrase="closeTarget ? `关单 #${closeTarget.id}` : ''"
      confirm-text="确认关单"
      :busy="busy === String(closeTarget?.id)"
      @confirm="confirmClose"
      @cancel="closeTarget = null"
    >
      <template #extra>
        <div class="field">
          <label for="ticket-close-note">处置说明（必填，会写进工单备注与审计）</label>
          <input id="ticket-close-note" v-model="closeNote" class="input" placeholder="例：更换 DS18B20 探头后恢复" />
        </div>
      </template>
    </ConfirmDialog>
  </div>
</template>

<style scoped>
.toolbar { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
.seg {
  display: inline-flex;
  flex-wrap: wrap;
  padding: 3px;
  border-radius: 8px;
  background: var(--surface-1);
  border: 1px solid var(--line);
  gap: 2px;
}
.seg-btn {
  border: none;
  background: none;
  color: var(--muted);
  padding: 5px 12px;
  border-radius: 6px;
  cursor: pointer;
  font-size: var(--fs-1);
  font-weight: 500;
  white-space: nowrap;
  transition: background var(--dur-1) var(--ease-out), color var(--dur-1) var(--ease-out);
}
.seg-btn:hover { color: var(--text); }
.seg-btn.active { background: var(--accent-soft); color: var(--accent-ink); font-weight: 600; }
.toolbar .input.sm { width: 180px; }
.repeat-toggle { display: inline-flex; align-items: center; gap: 6px; min-height: 32px; font-size: var(--fs-1); color: var(--muted); cursor: pointer; }
.group-line { display: flex; align-items: center; gap: 10px; }
.ticket-group td { background: var(--surface-2); }
.ticket-group.over td { background: var(--danger-soft); }
@media (max-width: 720px) {
  .toolbar .input.sm { width: 100%; }
  .group-line { flex-wrap: wrap; }
  .group-line .grow { flex-basis: 100%; }
}
/* 固定列宽：自动布局会让「内容」列抢走来源/状态的宽度，
   结果每个单元格都在折行，整张表被撑成一条条高栅栏。 */
.table { table-layout: fixed; }
.table td { overflow: hidden; text-overflow: ellipsis; }
/* 级别与时长必须完整显示：这两列决定「先处理谁」，截断等于丢信息。 */
.table td[data-label="级别"],
.table td[data-label="已开"] { text-overflow: clip; white-space: nowrap; }
tr.over td { background: var(--danger-soft); }
/* 级别 ≥2 且未关闭：浅红底 + 3px 色条，与普通「待处理」拉开层级。 */
tr.critical td { background: var(--danger-soft); box-shadow: inset 3px 0 0 var(--danger); }
tr.critical td:first-child { padding-left: 14px; }
</style>
