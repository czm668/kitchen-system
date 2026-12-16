<script setup>
/** AI 中枢：L1 只读，L2 按价签裁决；首屏零点击闭环。 */
import { computed, onMounted, onUnmounted, ref } from 'vue'
import { api } from '../api/client'
import AiStateBar from '../components/AiStateBar.vue'
import CredibilityDot from '../components/CredibilityDot.vue'
import StateBlock from '../components/StateBlock.vue'
import InfoHint from '../components/InfoHint.vue'
import { aiReasonText, normalizeAiState } from '../utils/aiState'
import { can } from '../stores/auth'
import { toastError, toastOk } from '../composables/useToast'
import { createRequestScope } from '../utils/requestScope'
import { registerDirtyGuard, snapshot } from '../utils/dirtyDraft'

const loading = ref(true)
const overview = ref({ provider: {}, scenarios: [], totals: {} })
const runs = ref([])
const receipt = ref(null)
const burden = ref(null)
const busy = ref(false)
const rolledBack = ref(false)
const handoff = ref(false)
const manualConfirmed = ref(false)
const scene = ref('anomaly_explain')
const stationId = ref('')
const question = ref('')
const evidenceOpen = ref(false)
const displayNow = ref(Date.now())
const loadScope = createRequestScope()
const frontlineScope = createRequestScope()
const configScope = createRequestScope()
const timeText = computed(() => {
  const value = frontline.value.judged_at
  if (!value) return '—'
  return new Date(value).toLocaleString('zh-CN', { hour12: false })
})
const rollbackLeft = computed(() => {
  const expires = execution.value.rollback_expires_at
  return expires ? Math.max(0, Math.ceil((new Date(expires).getTime() - displayNow.value) / 1000)) : 0
})
const sceneOptions = [
  ['anomaly_explain', '安全异常'], ['dispatch_hint', '派单优先级'],
  ['compliance_qa', '食安合规'], ['violation_explain', '视觉复检'],
]
const canAdvise = computed(() => can('ai.advise'))
const canRollback = computed(() => can('ai.rollback'))
const canConfirm = computed(() => can('ai.confirm_t2') && can('ai.execute'))
const canConfig = computed(() => can('ai.config'))
const canExport = computed(() => can('ai.audit.export'))
const execution = computed(() => receipt.value?.execution || {})
const frontline = computed(() => receipt.value?.frontline || {})
const providerState = computed(() => overview.value.provider?.state || 'OFFLINE_RULE')
/** T20：5 态可视化。后端 OFFLINE_RULE 映射为 UNCONFIGURED（正常兜底）。 */
const aiState = computed(() => normalizeAiState(overview.value.provider?.state))
const aiReason = computed(() => aiReasonText(overview.value.provider?.state, overview.value.provider || {}))
const needsHuman = computed(() => execution.value.pending_confirmation === true)
const canUndo = computed(() => execution.value.rollback_of && !rolledBack.value &&
  !needsHuman.value && canRollback.value && rollbackLeft.value > 0)

const config = ref(null)
const form = ref({ mode: 'rule', api_key: '', base_url: 'https://api.deepseek.com',
  model: 'deepseek-chat', auto_confirm_t2: false, require_human_t2: false, scenario_rollout: {} })
const preview = ref(null)
const probe = ref(null)
const configBusy = ref(false)
const baselineForm = ref({ shift_id: '', observed_at: '', staff_count: null,
  human_interventions: null, proposals: null, open_tickets: null })

/**
 * Provider 配置表单的脏草稿守卫（与 Recipes/ControlView 同一约定）。
 * 用「当前表单快照 ≠ 载入时快照」判脏，程序化回填不会误报；改了一半切页
 * 或关标签会被拦下来确认，不再静默丢失。
 */
let savedConfigSnapshot = ''
let unregisterConfigGuard = null
function isConfigDirty() {
  return Boolean(savedConfigSnapshot) && snapshot(form.value) !== savedConfigSnapshot
}

async function saveBaseline() {
  if (configBusy.value) return
  configBusy.value = true
  try {
    const offset = -new Date().getTimezoneOffset()
    const zone = `${offset >= 0 ? '+' : '-'}${String(Math.floor(Math.abs(offset) / 60)).padStart(2, '0')}:${String(Math.abs(offset) % 60).padStart(2, '0')}`
    burden.value.baseline = await api.put('/api/ai/burden/baseline', {
      ...baselineForm.value, observed_at: `${baselineForm.value.observed_at}${zone}`,
    })
    burden.value.baseline_kind = 'observed_shift'
    toastOk('已保存班次观察基线；仅可据此比较后续同口径指标')
  } catch (err) { toastError(err) } finally { configBusy.value = false }
}

function params() {
  const body = { scenario: scene.value }
  if (scene.value === 'compliance_qa') body.question = question.value || '当日缺口'
  if (scene.value === 'violation_explain' && stationId.value) body.station_id = Number(stationId.value)
  return body
}

async function loadFrontline() {
  if (!canAdvise.value) return
  const token = frontlineScope.begin()
  const requestedScene = scene.value
  const requestedParams = params()
  busy.value = true
  try {
    const next = await api.post('/api/ai/frontline', requestedParams)
    if (!frontlineScope.isCurrent(token) || scene.value !== requestedScene) return
    receipt.value = next
    displayNow.value = Date.now()
    rolledBack.value = false
    handoff.value = false
    manualConfirmed.value = false
  } catch (err) {
    if (frontlineScope.isCurrent(token) && scene.value === requestedScene) toastError(err)
  } finally {
    if (frontlineScope.isCurrent(token)) busy.value = false
  }
}

async function load() {
  const token = loadScope.begin()
  loading.value = true
  try {
    const [ov, audit, loadBurden] = await Promise.all([
      api.get('/api/ai/overview'), api.get('/api/ai/runs?limit=30'),
      canAdvise.value ? api.get('/api/ai/burden') : Promise.resolve(null),
    ])
    if (!loadScope.isCurrent(token)) return
    overview.value = ov
    runs.value = audit.runs || []
    burden.value = loadBurden
    await loadFrontline()
  } catch (err) {
    if (loadScope.isCurrent(token)) toastError(err)
  } finally {
    if (loadScope.isCurrent(token)) loading.value = false
  }
}

async function undo() {
  if (!canUndo.value || busy.value) return
  const token = frontlineScope.begin()
  busy.value = true
  try {
    await api.post(`/api/ai/rollback/${execution.value.rollback_of}`, {})
    if (!frontlineScope.isCurrent(token)) return
    rolledBack.value = true
    toastOk('已撤回本轮 AI 建单，审计 source=ai_rollback')
  } catch (err) {
    if (frontlineScope.isCurrent(token)) toastError(err)
  } finally {
    if (frontlineScope.isCurrent(token)) busy.value = false
  }
}

async function confirmT2() {
  if (!manualConfirmed.value || !canConfirm.value || busy.value) return
  const token = frontlineScope.begin()
  const requestedScene = scene.value
  busy.value = true
  try {
    const next = await api.post(`/api/ai/act/${requestedScene}`, {
      ...params(), confirmed: true, manual_confirmed: true,
    })
    if (!frontlineScope.isCurrent(token) || scene.value !== requestedScene) return
    receipt.value = next
    manualConfirmed.value = false
    toastOk('已按人工确认经既有通道执行')
  } catch (err) {
    if (frontlineScope.isCurrent(token) && scene.value === requestedScene) toastError(err)
  } finally {
    if (frontlineScope.isCurrent(token)) busy.value = false
  }
}

async function loadConfig() {
  if (!canConfig.value) return
  const token = configScope.begin()
  try {
    const next = await api.get('/api/ai/config')
    if (!configScope.isCurrent(token)) return
    config.value = next
    form.value.mode = config.value.mode
    form.value.base_url = config.value.base_url
    form.value.model = config.value.configured_model
    form.value.auto_confirm_t2 = !!config.value.auto_confirm_t2
    form.value.require_human_t2 = !!config.value.require_human_t2
    form.value.scenario_rollout = Object.fromEntries(sceneOptions.map(([key]) =>
      [key, config.value.scenario_rollout?.[key] ?? 100]))
    savedConfigSnapshot = snapshot(form.value)
  } catch (err) {
    if (configScope.isCurrent(token)) toastError(err)
  }
}

function configBody() {
  const body = { ...form.value, api_key: form.value.api_key || undefined }
  if (!body.api_key) delete body.api_key
  return body
}

async function previewConfig() {
  if (configBusy.value) return false
  configBusy.value = true
  try {
    preview.value = await api.post('/api/ai/config/preview', configBody())
    probe.value = null
    return true
  } catch (err) { toastError(err); return false } finally { configBusy.value = false }
}

async function testConfig() {
  if (!(await previewConfig())) return
  configBusy.value = true
  try {
    probe.value = await api.post('/api/ai/config/test', configBody())
    if (!probe.value.ok) toastError(new Error(probe.value.error || '预检未通过'))
  } catch (err) { toastError(err) } finally { configBusy.value = false }
}

async function saveConfig() {
  if (!(await previewConfig())) return
  configBusy.value = true
  try {
    probe.value = await api.post('/api/ai/config/test', configBody())
    if (!probe.value.ok) throw new Error(probe.value.error || '预检未通过，配置未保存')
    config.value = await api.post('/api/ai/config', configBody())
    form.value.api_key = ''
    try {
      probe.value = { ok: true, ...(await api.post('/api/ai/provider/preflight', {})) }
      toastOk(`配置已保存；provider ${probe.value.state}`)
    } catch (err) {
      toastError(err, '配置已保存，但 provider 预检未通过；已离线降级，配置未回滚')
    }
    await load()
  } catch (err) { toastError(err) } finally { configBusy.value = false }
}

async function rollbackConfig() {
  configBusy.value = true
  try {
    config.value = await api.post('/api/ai/config/rollback', {})
    toastOk('已回滚上一版配置')
    await loadConfig()
  } catch (err) { toastError(err) } finally { configBusy.value = false }
}

async function resetProvider() {
  try {
    await api.post('/api/ai/provider/reset', {})
    toastOk('已人工复位；请重新预检')
    await loadConfig()
  } catch (err) { toastError(err) }
}

async function exportAudit() {
  try {
    const data = await api.get('/api/ai/audit/export?limit=2000')
    const blob = new Blob([JSON.stringify(data.events, null, 2)],
      { type: 'application/json' })
    const a = document.createElement('a')
    a.href = URL.createObjectURL(blob)
    a.download = 'ai-events.json'
    a.click()
    URL.revokeObjectURL(a.href)
  } catch (err) { toastError(err) }
}

function modeLabel(mode) { return mode === 'live' ? '在线模型' : 'OFFLINE_RULE（正常兜底）' }
function pct(value) { return `${Math.round((value || 0) * 100)}%` }

const clock = setInterval(() => { displayNow.value = Date.now() }, 1000)
onMounted(async () => {
  await load()
  if (canConfig.value) {
    await loadConfig()
    unregisterConfigGuard = registerDirtyGuard(
      isConfigDirty, 'AI Provider 配置有未保存的修改，确定放弃并离开吗？')
  }
})
onUnmounted(() => {
  clearInterval(clock)
  unregisterConfigGuard?.()
  loadScope.invalidate()
  frontlineScope.invalidate()
  configScope.invalidate()
})
</script>

<template>
  <div class="ai-view">
    <header class="page-head">
      <div>
        <h1>AI 中枢</h1>
        <p>L1 只读 · L2 按价签裁决 · 首屏零点击闭环</p>
      </div>
    </header>
    <StateBlock v-if="loading" title="正在取数并完成本轮处置" />
    <template v-else>
      <AiStateBar :state="aiState" :reason="aiReason" />
      <section class="panel frontline" aria-live="polite">
        <div class="head"><h2>本次处置</h2><span class="tag ok">本次 0 点击</span></div>
        <template v-if="receipt">
          <p class="line"><b>{{ timeText }}</b><span class="muted">窗口 {{ frontline.window_sec }}s · 每 {{ frontline.sampling_interval_sec }}s 采样 · {{ frontline.sample_count }} 点</span></p>
          <p class="line done">{{ rolledBack ? '已撤回本轮 AI 建单，未留新增待办' : frontline.done_text }}</p>
          <div class="line actions">
            <button v-if="canUndo" class="btn" :disabled="busy" @click="undo">撤回（{{ rollbackLeft }}s）</button>
            <button class="btn ghost" @click="evidenceOpen = !evidenceOpen">{{ evidenceOpen ? '收起依据' : '展开依据' }} {{ frontline.evidence_count }} 条</button>
            <button class="btn ghost" @click="handoff = !handoff" :aria-expanded="handoff">人工介入指引</button>
          </div>
          <p v-if="handoff" class="handoff" role="status">本页不会自动通知值班人员：请立即用对讲机或电话联系值班组长，再到「工单中心」补一张人工工单留痕。此指引不创建任务、不发送通知、不写审计。</p>
          <div v-if="needsHuman" class="confirm">
            <label class="checkbox-control"><input v-model="manualConfirmed" type="checkbox" /> 我已核对依据</label>
            <button class="btn" :disabled="!manualConfirmed || !canConfirm || busy" @click="confirmT2">确认执行 T2</button>
          </div>
          <div v-if="evidenceOpen" class="evidence">
            <strong>依据 / 版本 / 审计编号</strong>
            <p v-for="(e, i) in receipt.evidence" :key="`${i}-${String(e.text || '').slice(0, 24)}`">{{ e.text }}</p>
            <p>{{ receipt.advice?.prompt_version }} · {{ receipt.advice?.model }} · {{ execution.audit_id || '仅归档，无执行审计号' }}</p>
          </div>
        </template>
        <p v-else class="muted">仅可查看面板与审计 <InfoHint text="首屏自动判断需 ai.advise 权限。" label="权限说明" /></p>
      </section>

      <section v-if="burden" class="panel">
        <div class="head"><h2>人力负担</h2><span :class="['tag', burden.red_line?.triggered ? 'danger' : 'ok']">{{ burden.red_line?.triggered ? '红线触发，已请求回滚' : '未触红线' }}</span></div>
        <div class="metrics">
          <span>真实模型调用 <b>{{ burden.base?.llm_calls }}</b><CredibilityDot /></span><span>规则命中 <b>{{ burden.base?.rule_hits }}</b><CredibilityDot /></span>
          <span>提案 <b>{{ burden.base?.proposals }}</b><CredibilityDot /></span><span>自动完成 <b>{{ burden.base?.auto_executed }}</b><CredibilityDot /></span>
          <span>人工介入 <b>{{ burden.base?.human_interventions }}</b><CredibilityDot /></span><span>待办增量 <b>{{ burden.base?.pending_delta }}</b><CredibilityDot /></span>
        </div>
        <p class="muted">
          自动完成 {{ pct(burden.metrics?.automation_rate) }} · 人工介入 {{ pct(burden.metrics?.human_intervention_rate) }} ·
          拒绝 {{ pct(burden.metrics?.rejection_rate) }} · 撤回 {{ pct(burden.metrics?.rollback_rate) }} ·
          人均待办 {{ burden.metrics?.pending_delta_per_capita }}
        </p>
        <p class="muted">{{ burden.baseline_kind === 'observed_shift' ? `已录班次 ${burden.baseline?.shift_id} · ${burden.baseline?.observed_at}` : '未测量：尚无实际上班观察基线，不能据此宣称实测减负。' }}</p>
        <button v-if="canExport" class="btn ghost sm" @click="exportAudit">导出审计</button>
      </section>

      <details v-if="canConfig && config" class="panel secondary">
        <summary class="head">
          <h2>Provider 与配置（高级）</h2>
          <span :class="['tag', overview.provider?.is_fault ? 'danger' : 'ok']">{{ providerState }}</span>
        </summary>
        <p class="muted">{{ modeLabel(config.mode) }} · {{ config.model }} · {{ config.key_configured ? config.api_key_masked : '未配置 Key' }}</p>
        <div class="form-grid">
          <label>模式<select v-model="form.mode" @change="preview = null"><option value="rule">离线规则</option><option value="live">在线模型</option></select></label>
          <label>API Key<input v-model="form.api_key" type="password" autocomplete="off" placeholder="留空沿用已存 Key" /></label>
          <label>Base URL<input v-model="form.base_url" /></label>
          <label>模型<input v-model="form.model" /></label>
          <label v-for="[key, label] in sceneOptions" :key="key">{{ label }}灰度 %<input v-model.number="form.scenario_rollout[key]" type="number" min="0" max="100" step="1" /></label>
        </div>
        <p>
          <label><input type="checkbox" v-model="form.require_human_t2" /> 人工复核模式：软件动作需人工确认</label><br />
          <small>默认关闭：软件动作自动执行 <InfoHint text="默认关闭时软件动作自动执行，可看板纠正。勾选后派单/催菜/指派/客诉等软件动作改为需人工点确认。红线只涉物理/不可逆动作（关阀、断电、恢复供电、退款、结算、改阈值），永不由 AI 执行。" label="人工复核模式说明" /></small>
        </p>
        <div class="actions"><button class="btn" :disabled="configBusy" @click="previewConfig">预览差异与出站字段</button><button class="btn" :disabled="configBusy" @click="testConfig">测试连接</button><button class="btn" :disabled="configBusy" @click="saveConfig">预检并保存</button><button class="btn ghost" :disabled="!config.rollback_available" @click="rollbackConfig">回滚上一版</button><button class="btn ghost" @click="resetProvider">人工复位</button></div>
        <details v-if="preview" open class="evidence"><summary>保存前字段级清单（不落库）</summary><pre>{{ JSON.stringify(preview.diff, null, 2) }}</pre><ul><li v-for="field in preview.outbound_fields" :key="field.path">{{ field.path }}：{{ field.description }}</li></ul></details>
        <p v-if="probe" :class="probe.ok ? 'ok-text' : 'danger-text'">{{ probe.state }} · {{ probe.ok ? '预检通过' : probe.error }}</p>
        <details class="evidence"><summary>录入实际上班观察基线</summary>
          <p class="muted">空表不代表零，禁止填演示数冒充实测 <InfoHint text="填上线前同口径原始计数。" label="基线口径" /></p>
          <div class="form-grid">
            <label>班次标识<input v-model.trim="baselineForm.shift_id" required /></label>
            <label>观察时刻（含时区）<input v-model="baselineForm.observed_at" type="datetime-local" step="1" required /></label>
            <label>当班人数<input v-model.number="baselineForm.staff_count" type="number" min="1" step="1" required /></label>
            <label>人工介入数<input v-model.number="baselineForm.human_interventions" type="number" min="0" step="1" required /></label>
            <label>观察提案数<input v-model.number="baselineForm.proposals" type="number" min="1" step="1" required /></label>
            <label>未闭环工单数<input v-model.number="baselineForm.open_tickets" type="number" min="0" step="1" required /></label>
          </div>
          <button class="btn" :disabled="configBusy" @click="saveBaseline">保存真实基线</button>
        </details>
      </details>

      <details class="panel secondary"><summary>场景价签、运行状态与审计</summary><label>首屏场景<select v-model="scene" @change="loadFrontline"><option v-for="[key, label] in sceneOptions" :key="key" :value="key">{{ label }}</option></select></label><label v-if="scene === 'compliance_qa'">核查项<input v-model="question" placeholder="留样 / 消毒 / 健康证" /></label><label v-if="scene === 'violation_explain'">工位<input v-model="stationId" type="number" min="1" /></label><div class="scenario-grid"><div v-for="s in overview.scenarios" :key="s.scenario" class="scenario"><b>{{ s.title }}</b><span>{{ s.slot_boundary }}</span><small>{{ s.prompt_version }} · 在线 {{ s.live }} / 规则 {{ s.rule }}</small></div></div><div v-for="r in runs" :key="r.id ?? `${r.scenario}-${r.created_at ?? r.latency_ms}`" class="run"><span>{{ r.scenario }}</span><span>{{ r.prompt_version }}</span><span>{{ r.status }}</span><span>{{ r.latency_ms }}ms</span></div></details>
    </template>
  </div>
</template>

<style scoped>
.ai-view { display: grid; gap: 14px; }
/* 收口到全局 .panel（契约 §3：去卡片化，零圆角零阴影）。本地只补内边距，
   不再私自加圆角与 --shadow-float —— 那是旧卡片风，与全站发丝线面板不一致。 */
.panel { padding: 18px; }
/* 契约 §3 全站 0 色条：删左侧色条，语义由内部状态标签文字承载 */
/* 「本次处置」是 AI 中枢的主角面板：顶部一层极淡检定蓝，作为全站唯一一处
   呼应「智能」的材质，克制、单色，仍守零圆角零阴影。 */
.frontline {
  border-top: 1px solid var(--line);
  padding-top: var(--sp-2);
  background: linear-gradient(180deg, var(--accent-soft), transparent 96px), var(--surface-1);
}
.head, .line, .actions, .metrics { display: flex; align-items: center; flex-wrap: wrap; gap: 12px; }
.head { justify-content: space-between; }
h2 { margin: 0; font-size: var(--fs-2); }
.line { margin: 12px 0; gap: 16px; }
.done { font-size: 18px; font-weight: 650; }
.muted { color: var(--muted); font-size: var(--fs-2); }
.tag { padding: 3px 8px; border: 1px solid var(--line); border-radius: var(--radius-pill); font-size: var(--fs-1); }
.tag.ok, .ok-text { color: var(--ok-ink); }
.tag.danger, .danger-text { color: var(--danger-ink); }
.actions { margin: 10px 0; }
.evidence { margin-top: 12px; padding-top: 12px; border-top: 1px solid var(--line); font-size: var(--fs-2); }
.confirm { display: flex; gap: 16px; align-items: center; padding: 10px; background: var(--surface-2); }
.handoff { padding: 10px; color: var(--warn); }
.metrics { margin: 14px 0; }
.metrics span { min-width: 130px; display: grid; color: var(--muted); font-size: var(--fs-1); }
.metrics b { font-size: 22px; color: var(--text); font-variant-numeric: tabular-nums; }
.form-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(170px, 1fr)); gap: 10px; margin: 14px 0; }
.form-grid label, .secondary label { display: grid; gap: 4px; font-size: var(--fs-1); color: var(--muted); }
input, select { padding: 7px; color: var(--text); background: var(--surface-2); border: 1px solid var(--line); border-radius: var(--radius); }
.scenario-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(210px, 1fr)); gap: 10px; margin-top: 14px; }
.scenario { display: grid; gap: 5px; padding: 10px; background: var(--surface-2); }
@media (hover: hover) {
  .scenario { transition: background var(--dur-1) var(--ease-out); }
  .scenario:hover { background: var(--surface-1); }
}
.scenario span, .scenario small { color: var(--muted); }
.run { display: flex; flex-wrap: wrap; gap: 14px; padding: 8px 0; border-bottom: 1px solid var(--line); font-size: var(--fs-1); }
pre { white-space: pre-wrap; overflow-wrap: anywhere; }
details.panel > summary { cursor: pointer; margin-bottom: 12px; list-style-position: inside; }
details.panel > summary::marker { color: var(--muted); }
</style>
