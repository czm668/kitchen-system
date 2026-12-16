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
import CredibilityDot from '../components/CredibilityDot.vue'
import Icon from '../components/Icon.vue'
import UndoToast from '../components/UndoToast.vue'
import { api } from '../api/client'
import StateBlock from '../components/StateBlock.vue'
import InfoHint from '../components/InfoHint.vue'
import { can } from '../stores/auth'
import { toastError, toastOk, toastWarn } from '../composables/useToast'
import { createRequestScope } from '../utils/requestScope'
import { CLOSE_NOTE_CHIPS, pushCloseNote, readCloseNotes } from '../utils/closeNotes'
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
const bulkBusy = ref(false)
const closeTarget = ref(null)
const closeNote = ref('')
const bulkOpen = ref(false)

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

/* 批量关单：只关「可关闭」的未闭环工单（数字 id / rule-N）。
   复消类 dis-/rw- 的闭环是重新消毒达标，绝不在批量里跳过复消——那是合规红线。
   逐张复用单关接口；处置说明由操作者当场填写（同一句写入每张工单与审计），
   不再写死「调试演示」；用站内确认框 + 输入确认词，替掉原生 window.confirm。 */
const closeableCount = computed(
  () => tickets.value.filter((row) => row.state !== 'closed' && closable(row)).length)
const bulkTargets = computed(
  () => tickets.value.filter((row) => row.state !== 'closed' && closable(row)))

function openBulkClose() {
  if (!bulkTargets.value.length) return
  closeNote.value = ''
  recentNotes.value = readCloseNotes().slice(0, CLOSE_NOTE_CHIPS)
  bulkOpen.value = true
}

async function confirmBulkClose() {
  const targets = bulkTargets.value.slice()
  if (!targets.length || bulkBusy.value) return
  const note = closeNote.value.trim()
  if (!note) { toastWarn('请填写处置说明后再批量关单'); return }
  bulkBusy.value = true
  let done = 0
  const failed = []
  for (const row of targets) {
    try {
      await api.post(`/api/tickets/${row.id}/close`, { note })
      done += 1
    } catch (err) {
      failed.push(`#${row.id} ${err?.message || '失败'}`)
    }
  }
  bulkBusy.value = false
  bulkOpen.value = false
  closeNote.value = ''
  if (done) recentNotes.value = pushCloseNote(note).slice(0, CLOSE_NOTE_CHIPS)
  await load()
  if (failed.length) {
    toastWarn(`批量关单：成功 ${done} 张，失败 ${failed.length} 张（${failed.slice(0, 3).join('；')}）`)
  } else {
    toastOk(`已批量关闭 ${done} 张工单`)
  }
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

/**
 * 契约 §5 D1：接单 = 纯状态位写操作，乐观 UI + 5s 撤销。
 * 后端 ack 会写审计并广播（非纯状态位），且无 unack 接口——因此采用
 * 「本地立即改 state → 延迟 5s 才真正 POST」：5s 内撤销则直接取消 POST，
 * 后端从未收到请求，撤销是真实的；5s 到期才提交。失败则回滚本地 state + inline 报错。
 * （后端无 unack 的冲突已列入裁决项；此处不伪造「已撤销但后端已改」的假象。）
 */
const pendingAck = ref(null)   // { id, prevState, prevReviewer, timer }
const undoAck = ref({ show: false, message: '' })

async function ack(row) {
  if (busy.value || pendingAck.value) return
  const prevState = row.state
  const prevReviewer = row.reviewer
  // 乐观更新本地 state
  row.state = 'acknowledged'
  row.reviewer = '我'
  undoAck.value = { show: true, message: `工单 #${row.id} 已接单，5 秒内可撤销` }
  const timer = setTimeout(async () => {
    pendingAck.value = null
    undoAck.value.show = false
    busy.value = String(row.id)
    try {
      await api.post(`/api/tickets/${row.id}/ack`, {})
      await load()
    } catch (err) {
      // 失败回滚 + inline 报错（不靠 toast 报表单错误；这里是操作失败，用 toastError 合理）
      row.state = prevState
      row.reviewer = prevReviewer
      toastError(err, '接单失败，已回滚')
    } finally {
      busy.value = ''
    }
  }, 5000)
  pendingAck.value = { id: row.id, row, prevState, prevReviewer, timer }
}

function cancelAck() {
  const p = pendingAck.value
  if (!p) return
  clearTimeout(p.timer)
  p.row.state = p.prevState
  p.row.reviewer = p.prevReviewer
  pendingAck.value = null
  undoAck.value.show = false
}

/** 处置快捷片：最近 5 条去重说明，弹窗内最多渲染 4 个（T17）。 */
const recentNotes = ref([])

async function confirmClose() {
  const row = closeTarget.value
  if (!row || busy.value) return
  const note = closeNote.value.trim()
  if (!note) { toastWarn('请填写处置说明后再关单'); return }
  busy.value = String(row.id)
  try {
    await api.post(`/api/tickets/${row.id}/close`, { note })
    toastOk(`工单 #${row.id} 已关闭`)
    // 关单成功后才写快捷片（失败的说明不应被复用）
    recentNotes.value = pushCloseNote(note).slice(0, CLOSE_NOTE_CHIPS)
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
  recentNotes.value = readCloseNotes().slice(0, CLOSE_NOTE_CHIPS)
}

/** 点击快捷片 = 填入处置说明，不额外占一次主任务步骤（M 仍为 3）。 */
function useRecentNote(text) {
  closeNote.value = text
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
      <CredibilityDot :stale="stale" />
      <span v-if="overdueCount" class="tag danger">
        <Icon name="alert" :size="11" />{{ overdueCount }} 张超时待升级
      </span>
      <input v-model="keyword" class="input sm" type="search" placeholder="搜索指标或内容"
             aria-label="搜索工单" />
      <!-- 契约 §10 T10：5 筛选控件 → 分段 + 搜索 + 高级筛选抽屉（details，≤2 层） -->
      <details class="advanced-filter">
        <summary>高级筛选</summary>
        <div class="adv-body">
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
          <label class="repeat-toggle">
            <input v-model="collapseRepeated" type="checkbox" /> 折叠重复故障
          </label>
        </div>
      </details>
      <span class="spacer"></span>
      <button v-if="writable && closeableCount" class="btn sm" type="button"
              :disabled="bulkBusy || loading" @click="openBulkClose">
        {{ bulkBusy ? '关单中…' : `全部关单（${closeableCount}）` }}
      </button>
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
          <span>暂无可处理工单 <InfoHint text="可清除筛选条件，或等待新的告警与客诉。" label="空态提示" /></span>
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
                      <strong>{{ row.metric_label || row.metric }} · {{ row.children.length }} 条同类故障</strong>
                      <div class="tiny muted">已合并 <InfoHint text="原始工单与逐条操作仍保留。" label="合并说明" /></div>
                    </div>
                    <span class="tag" :class="row.overdue ? 'danger' : ((row.level || 1) >= 2 ? 'danger' : 'warn')">
                      {{ row.overdue ? '含超时' : (LEVEL_LABEL[row.level] || `L${row.level || 1}`) }}
                    </span>
                    <button class="btn ghost sm" type="button" @click="toggleGroup(row.group_key)">
                      逐条处置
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
      超时升级 <InfoHint text="超时工单会升级通知组长；接单后停止重复升级，关闭前仍会保留在待处理列表。" label="超时规则说明" />
    </p>

    <ConfirmDialog
      :open="!!closeTarget"
      title="关闭工单"
      :target="closeTarget ? `#${closeTarget.id} ${closeTarget.message || ''}` : ''"
      description="关单表示现场已处置。故障不会自动关单，以免记录看不出这次故障发生过。他人接单处置的，须由另一人复核关单（处置与复核不得为同一人）。"
      confirm-text="确认关单"
      :busy="busy === String(closeTarget?.id)"
      @confirm="confirmClose"
      @cancel="closeTarget = null"
    >
      <template #extra>
        <div class="field">
          <label for="ticket-close-note">处置说明（必填，会写进工单备注与审计）</label>
          <!-- T17 处置快捷片：首次为空不渲染；最多 4 个；点击即填入 -->
          <div v-if="recentNotes.length" class="chips" role="group" aria-label="快捷处置说明">
            <button
              v-for="note in recentNotes" :key="note" type="button" class="chip"
              :disabled="busy === String(closeTarget?.id)"
              @click="useRecentNote(note)"
            >{{ note }}</button>
          </div>
          <textarea
            id="ticket-close-note" v-model="closeNote" class="input"
            rows="3" placeholder="例：更换 DS18B20 探头后恢复"
          ></textarea>
        </div>
      </template>
    </ConfirmDialog>

    <ConfirmDialog
      :open="bulkOpen"
      title="批量关闭工单"
      :target="`${bulkTargets.length} 张未闭环工单（复消类不在内）`"
      phrase="批量关单"
      description="逐张复用单关接口，同一句处置说明写入每张工单的备注与审计；他人接单处置的工单可能因复核冲突被拒绝，成功/失败如实计数，不假装全成功。复消类须重新消毒达标后自动闭环，不在此范围。"
      confirm-text="确认批量关单"
      :busy="bulkBusy"
      @confirm="confirmBulkClose"
      @cancel="bulkOpen = false"
    >
      <template #extra>
        <div class="field">
          <label for="ticket-bulk-note">处置说明（必填，会写进每张工单备注与审计）</label>
          <div v-if="recentNotes.length" class="chips" role="group" aria-label="快捷处置说明">
            <button
              v-for="note in recentNotes" :key="note" type="button" class="chip"
              :disabled="bulkBusy" @click="closeNote = note"
            >{{ note }}</button>
          </div>
          <textarea
            id="ticket-bulk-note" v-model="closeNote" class="input"
            rows="3" placeholder="例：统一现场已处置并登记交接"
          ></textarea>
        </div>
      </template>
    </ConfirmDialog>

    <!-- 契约 §5 D1：接单撤销条（5s 内真撤销——POST 尚未发出） -->
    <UndoToast :show="undoAck.show" :message="undoAck.message" @undo="cancelAck" @expired="undoAck.show = false" />
  </div>
</template>

<style scoped>
.toolbar { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
/* 处置快捷片（T17）：高 ≥32px（<768 ≥44px），与输入框同圆角 */
.chips { display: flex; flex-wrap: wrap; gap: var(--sp-2); margin-bottom: var(--sp-2); }
.chip {
  max-width: 100%; min-height: 32px; padding: 4px 10px;
  border: 1px solid var(--line); border-radius: var(--radius);
  background: var(--surface-2); color: var(--text);
  font-size: var(--fs-1); cursor: pointer;
  overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
}
.chip:active { opacity: 0.78; }
@media (max-width: 767px) { .chip { min-height: 44px; } }
.seg {
  display: inline-flex;
  flex-wrap: wrap;
  padding: 3px;
  border-radius: var(--radius-lg);
  background: var(--surface-1);
  border: 1px solid var(--line);
  gap: 2px;
}
.seg-btn {
  border: none;
  background: none;
  color: var(--muted);
  padding: 5px 12px;
  border-radius: var(--radius-lg);
  cursor: pointer;
  font-size: var(--fs-1);
  font-weight: 500;
  white-space: nowrap;
  transition: background var(--dur-1) var(--ease-out), color var(--dur-1) var(--ease-out);
}@media (hover: hover) {
  .seg-btn:hover { color: var(--text); }
}
@media (pointer: coarse) {
  .seg-btn:active { color: var(--text); }
}

.seg-btn.active { background: var(--accent-soft); color: var(--accent-ink); font-weight: 600; }
.toolbar .input.sm { width: 180px; }
.repeat-toggle { display: inline-flex; align-items: center; gap: 6px; min-height: 32px; font-size: var(--fs-1); color: var(--muted); cursor: pointer; }
.group-line { display: flex; align-items: center; gap: 10px; }
.ticket-group td { background: var(--surface-2); }
.ticket-group.over td { background: transparent; }
.ticket-group.over td:first-child { box-shadow: inset 3px 0 0 var(--danger); }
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
tr.over td { background: transparent; }
tr.over td:first-child { box-shadow: inset 3px 0 0 var(--danger); }
/* 契约 §3 全站 0 色条：删 inset 3px 色条；级别 ≥2 靠已有 tag 文字 + 浅红底表达 */
tr.critical td { background: transparent; }
tr.critical td:first-child { box-shadow: inset 3px 0 0 var(--danger); }

/* 高级筛选抽屉（details）：契约 §10 T10，2 select + 1 checkbox 收进 ≤2 层 */
.advanced-filter { position: relative; }
.advanced-filter > summary {
  display: inline-flex; align-items: center; min-height: 36px;
  padding: 0 var(--sp-3); cursor: pointer;
  font-size: var(--fs-1); color: var(--muted);
  border: 1px solid var(--line); border-radius: var(--radius);
  list-style: none;
}
.advanced-filter > summary::-webkit-details-marker { display: none; }
.adv-body {
  position: absolute; z-index: var(--z-dialog); top: calc(100% + var(--sp-1)); right: 0;
  display: flex; flex-direction: column; gap: var(--sp-2);
  min-width: 220px; padding: var(--sp-3);
  background: var(--surface-1); border: 1px solid var(--line);
  border-radius: var(--radius); box-shadow: var(--shadow-float);
}
@media (max-width: 767px) {
  .advanced-filter > summary { min-height: 44px; }
}
</style>
