<script setup>
/**
 * A7-06 批次与人员资质。
 *
 * ## 四个页签而不是一页四块
 *
 * 批次、资质、健康证、晨检是四种**不同节奏**的工作：批次是「来货时看一次」，
 * 健康证是「每周扫一遍到期」，晨检是「每天开档前处理」。混在一页会让每天的
 * 例行操作要在一屏里找位置。分页签后，晨检页签每天打开就是待办清单。
 *
 * ## 为什么晨检复核要选「组长卡号」
 *
 * 复核是双通道留痕：TFT 刷组长的卡 + Web 二次确认（`web_confirmed=true`）。
 * 页面上必须真的传一张组长卡号，否则后端会拒绝——这是**故意**的，让「点一下
 * 就放行」这条路走不通。这里从人员表里筛出有组长资质的人自动带出，省掉手输。
 *
 * ## 健康证为什么按剩余天数排序
 *
 * 台账的价值在于「最先过期的排最前」。按姓名排的话，运维每看一次都要自己
 * 找哪个快到期，等于没有台账。
 *
 * ## 为什么还要一个「刷卡准入自检」入口
 *
 * 现场准入发生在 TFT 刷卡的瞬间，管理端只是旁观者。但**出了问题没人能复现**：
 * 「老王说刷不上卡」时，如果页面上不能立刻用同一张卡重放一次，就只能等下次
 * 他再刷。这个入口调的是同一条 `AdmissionController.scan()`，返回的
 * `describes` 就是 TFT 上那行提示——能直接对照现场看到的那句话。
 */
import { computed, onBeforeUnmount, onMounted, reactive, ref } from 'vue'
import CredibilityDot from '../components/CredibilityDot.vue'
import Icon from '../components/Icon.vue'
import { api } from '../api/client'
import StateBlock from '../components/StateBlock.vue'
import InfoHint from '../components/InfoHint.vue'
import { can } from '../stores/auth'
import { toastError, toastOk, toastWarn } from '../composables/useToast'
import { fmt, fmtInt } from '../utils/format'
import { createRequestScope } from '../utils/requestScope'

const batches = ref([])
const suppliers = ref([])
const ingredientBatches = ref([])
const traceCodes = ref([])
const dishOptions = ref([])
const staff = ref([])
const certs = ref([])
const morning = ref(null)
const loading = ref(true)
const reviewerCard = ref('')
const busy = ref(0)
/** 刷卡自检：卡号 + 工位（工位可空 = 只验准入资格，不判灶位匹配）。 */
const scanCard = ref('')
const scanStation = ref('')
const scanResult = ref(null)
const scanning = ref(false)
const stationOptions = ref([])

/** 溯源录入草稿：null = 未展开编辑，对象 = 正在录入/编辑。 */
const supplierDraft = ref(null)
const batchDraft = ref(null)
const ingredientDraft = ref(null)
const ingredientDraftText = ref('')
const traceDraft = ref(null)
const traceDraftText = ref('')
const savingTrace = ref(false)

const writable = computed(() => can('recipe.write'))
/** 契约 §7.2：资质改多选 checkbox 组 */
const QUAL_OPTIONS = ['营业执照', '食品生产许可证', '食品经营许可证', '检疫合格证明']

/** 契约 §7.2：到期时间快捷项 +3/+7/+30 天（无保质期数据，禁止假默认值） */
function plusDays(baseLocal, days) {
  const d = baseLocal ? new Date(baseLocal) : new Date()
  if (Number.isNaN(d.getTime())) return ''
  d.setDate(d.getDate() + days)
  const pad = (n) => String(n).padStart(2, '0')
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`
}
/** datetime-local 的 T 分隔转后端 `YYYY-MM-DD HH:mm:ss` */
function toApiTime(v) {
  if (!v) return null
  const s = String(v).replace('T', ' ')
  return s.length === 16 ? `${s}:00` : s
}
/** 后端 `YYYY-MM-DD HH:mm:ss` → datetime-local 的 `YYYY-MM-DDTHH:mm` */
function toLocalTime(v) {
  if (!v) return ''
  return String(v).replace(' ', 'T').slice(0, 16)
}
/** 契约 §9.1：校验错误必须 inline（.field-error），禁止 toast 报表单错误 */
const fieldErrors = reactive({ inspect: '', test: '' })
function clearFieldErrors() { fieldErrors.inspect = ''; fieldErrors.test = '' }

/* 契约 §13-9 + 复审 P1-2 裁决：「未选卡号就点复核」属**字段级缺值**，
   不是服务端拒绝，必须 inline 挂在对应控件下——toast 只能告诉用户
   「出事了」，说不出是哪个控件缺值，用户只能猜。
   toast 保留给服务端拒绝（权限不足 / 状态冲突 / 复核未通过）。 */
const cardErrors = reactive({ reviewer: '', scan: '' })
function clearCardErrors() { cardErrors.reviewer = ''; cardErrors.scan = '' }

/** 契约 §7.2：建议值用本地日期 + 序号，避免手输；并发重号由后端 inline 报错。 */
function suggestNo(prefix) {
  const d = new Date()
  const ymd = `${d.getFullYear()}${String(d.getMonth() + 1).padStart(2, '0')}${String(d.getDate()).padStart(2, '0')}`
  return `${prefix}-${ymd}-001`
}
/** datetime-local 需要 `YYYY-MM-DDTHH:mm`；默认「现在」，+N 天快捷项在模板里给。 */
function nowLocal() {
  const d = new Date()
  const pad = (n) => String(n).padStart(2, '0')
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`
}
/** 供应商资质在接口里现在是数组；旧数据/外部来源可能是 JSON 文本或逗号串。
 *  统一成字符串数组，避免表格 `.join()` 遇到字符串直接抛 TypeError（整页白屏）。 */
function qualificationList(value) {
  const raw = Array.isArray(value) ? value : (value && typeof value === 'object' && 'qualifications' in value ? value.qualifications : value)
  if (Array.isArray(raw)) return raw.map((q) => String(q).trim()).filter(Boolean)
  const text = String(raw ?? '').trim()
  if (!text) return []
  try {
    const parsed = JSON.parse(text)
    if (Array.isArray(parsed)) return parsed.map((q) => String(q).trim()).filter(Boolean)
    if (typeof parsed === 'string') return qualificationList(parsed)
  } catch { /* 非 JSON：按逗号拆 */ }
  return text.split(/[,，]/).map((q) => q.trim()).filter(Boolean)
}
function blankSupplier() {
  return { id: null, name: '', license_no: '', contact: '',
           qualifications: [], state: 'active' }
}
function blankBatch() {
  return { id: null, batch_no: suggestNo('B'), dish_id: dishOptions.value[0]?.id ?? null,
           produced_at: nowLocal(), expire_at: '', state: 'produced' }
}
function blankTrace() {
  // 契约 §7.2：删「溯源码·供应商」字段——由关联批次推导
  return { id: null, code: '', batch_id: null }
}
function blankIngredient() {
  return { id: null, batch_no: suggestNo('IB'), ingredient_name: '',
           supplier_id: suppliers.value[0]?.id ?? null,
           received_at: nowLocal(), expire_at: '', state: 'received' }
}

const TABS = [
  { key: 'morning', label: '晨检' },
  { key: 'certs', label: '健康证' },
  { key: 'staff', label: '资质' },
  { key: 'batches', label: '批次溯源' },
]

/** 页签支持深链：#/compliance?tab=batches 直达（App 路由只取 ? 前的路径部分）。
 *  replaceState 只改地址栏不推历史、不触发 hashchange——切页签是页内状态，
 *  不该让 App 路由层跟着抖一遍。 */
const TAB_KEYS = TABS.map((item) => item.key)
function tabFromHash() {
  const query = (window.location.hash || '').split('?')[1] || ''
  const key = new URLSearchParams(query).get('tab')
  return TAB_KEYS.includes(key) ? key : 'morning'
}
const tab = ref(tabFromHash())
function selectTab(key) {
  tab.value = key
  const [path] = (window.location.hash || '#/compliance').split('?')
  window.history.replaceState(null, '', `${path}?tab=${key}`)
}

const leads = computed(() => staff.value.filter((person) =>
  (person.qualifications || []).some((q) => String(q).includes('组长')) &&
  person.card_uid))

const pending = computed(() => (morning.value?.staff || []).filter(
  (row) => row.state === 'locked'))

const missing = computed(() => (morning.value?.staff || []).filter(
  (row) => row.state === 'missing'))

const expiring = computed(() => certs.value.filter((row) => row.warn))

const scope = createRequestScope()
const stale = ref(false)

/**
 * 六个接口一次并发取齐。requestScope 防陈旧覆盖（复核/自检后紧跟的 load()
 * 不会被打卡按钮连点出的慢请求晚到覆盖）；失败且已有数据时置 stale——
 * 页面顶部出现「数据已过期」横幅并保留旧数据，而不是 toast 一闪后
 * 页面停在无提示的旧数据上。
 */
async function load({ silent = false } = {}) {
  const token = scope.begin()
  if (!silent) {
    loading.value = true
    stale.value = false
  }
  try {
    const [batchData, staffData, certData, morningData, stationData, dishData] = await Promise.all([
      api.get('/api/batches'),
      api.get('/api/staff'),
      api.get('/api/staff/certificates'),
      api.get('/api/morning'),
      api.get('/api/stations'),
      api.get('/api/dishes'),
    ])
    if (!scope.isCurrent(token)) return
    batches.value = batchData.batches || []
    suppliers.value = batchData.suppliers || []
    ingredientBatches.value = batchData.ingredient_batches || []
    traceCodes.value = batchData.trace_codes || []
    dishOptions.value = dishData.dishes || []
    staff.value = staffData.staff || []
    certs.value = certData.certificates || []
    morning.value = morningData
    stationOptions.value = stationData.stations || []
    stale.value = false
    if (!scanCard.value && staff.value.length) {
      // 默认选中第一个有卡的人：现场自检多半是「刚刷不上卡的那位」
      const withCard = staff.value.find((person) => person.card_uid)
      scanCard.value = withCard ? withCard.card_uid : ''
    }
    if (!reviewerCard.value && leads.value.length) {
      reviewerCard.value = leads.value[0].card_uid
    }
  } catch (err) {
    if (!scope.isCurrent(token)) return
    if (morning.value) {
      stale.value = true
    } else {
      toastError(err, '合规数据加载失败')
    }
  } finally {
    if (scope.isCurrent(token) && !silent) loading.value = false
  }
}

async function review(row) {
  if (!reviewerCard.value) {
    // inline 字段级报错（挂在复核人卡号 select 下），不用 toast
    cardErrors.reviewer = '请先选择复核组长的卡号'
    return
  }
  cardErrors.reviewer = ''
  busy.value = row.staff_id
  try {
    const data = await api.post('/api/morning/review', {
      staff_id: row.staff_id,
      reviewer_card_uid: reviewerCard.value,
      web_confirmed: true,
    })
    if (data.ok) toastOk(`${row.name} 已复核放行`)
    else toastWarn(data.message || '复核未通过')
    await load()
  } catch (err) {
    toastError(err, '复核失败')
  } finally {
    busy.value = 0
  }
}

async function scan() {
  if (!scanCard.value) {
    // 同上：inline 挂在自检卡号 select 下
    cardErrors.scan = '请先选择要自检的卡号'
    return
  }
  cardErrors.scan = ''
  scanning.value = true
  try {
    const data = await api.post('/api/admission/scan', {
      card_uid: scanCard.value,
      station_id: scanStation.value ? Number(scanStation.value) : null,
    })
    scanResult.value = data
    // detail 本身就带「拒绝 张三(E001)：今日未晨检」的完整结论，不再拼角色名前缀，
    // 也不重复「拒绝」二字（空 name 时曾渲染成「—：拒绝 …」）。
    if (data.ok) toastOk(data.detail || '准入通过')
    else toastWarn(data.detail || '准入被拒绝')
    await load()
  } catch (err) {
    toastError(err, '刷卡自检失败')
  } finally {
    scanning.value = false
  }
}

function editSupplier(row) {
  supplierDraft.value = { ...row, qualifications: qualificationList(row) }
  traceDraft.value = null; batchDraft.value = null; ingredientDraft.value = null
}
function editBatch(row) {
  batchDraft.value = { ...row, produced_at: toLocalTime(row.produced_at), expire_at: toLocalTime(row.expire_at) }
  supplierDraft.value = null; traceDraft.value = null; ingredientDraft.value = null
}
function editTrace(row) {
  traceDraft.value = { ...row }
  traceDraftText.value = row.payload ? JSON.stringify(row.payload, null, 2) : ''
  supplierDraft.value = null; batchDraft.value = null; ingredientDraft.value = null
}
function editIngredient(row) {
  ingredientDraft.value = { ...row,
    received_at: toLocalTime(row.received_at), expire_at: toLocalTime(row.expire_at) }
  ingredientDraftText.value = row.inspection ? JSON.stringify(row.inspection, null, 2) : ''
  supplierDraft.value = null; batchDraft.value = null; traceDraft.value = null
}

async function saveSupplier() {
  const d = supplierDraft.value
  if (!d) return
  const quals = qualificationList(d)
  savingTrace.value = true
  try {
    await api.post('/api/trace/suppliers', { ...d, qualifications: quals })
    toastOk(`供应商「${d.name}」已保存`)
    supplierDraft.value = null
    await load()
  } catch (err) {
    toastError(err, '保存供应商失败')
  } finally {
    savingTrace.value = false
  }
}

async function saveBatch() {
  const d = batchDraft.value
  if (!d) return
  savingTrace.value = true
  try {
    await api.post('/api/trace/batches', {
      ...d,
      dish_id: Number(d.dish_id),
      produced_at: toApiTime(d.produced_at),
      expire_at: toApiTime(d.expire_at),
    })
    toastOk(`批次「${d.batch_no}」已保存`)
    batchDraft.value = null
    await load()
  } catch (err) {
    toastError(err, '保存批次失败')
  } finally {
    savingTrace.value = false
  }
}

async function saveIngredient() {
  const d = ingredientDraft.value
  if (!d) return
  clearFieldErrors()
  if (!d.expire_at) { fieldErrors.inspect = '请填写到期时间或选择 +3/+7/+30 天快捷项'; return }
  let inspection = {}
  const text = ingredientDraftText.value.trim()
  if (text) {
    try {
      inspection = JSON.parse(text)
      if (!inspection || typeof inspection !== 'object' || Array.isArray(inspection)) {
        throw new Error('检疫信息必须是 JSON 对象')
      }
    } catch (err) {
      fieldErrors.inspect = `检疫信息不是合法 JSON：${err.message}`
      return
    }
  }
  savingTrace.value = true
  try {
    await api.post('/api/trace/ingredient-batches', {
      ...d,
      supplier_id: Number(d.supplier_id),
      received_at: toApiTime(d.received_at),
      expire_at: toApiTime(d.expire_at),
      inspection,
    })
    toastOk(`原料批次「${d.batch_no}」已保存`)
    ingredientDraft.value = null
    ingredientDraftText.value = ''
    await load()
  } catch (err) {
    toastError(err, '保存原料批次失败')
  } finally {
    savingTrace.value = false
  }
}

async function saveTrace() {
  const d = traceDraft.value
  if (!d) return
  clearFieldErrors()
  let payload = {}
  const text = traceDraftText.value.trim()
  if (text) {
    try {
      payload = JSON.parse(text)
      if (!payload || typeof payload !== 'object' || Array.isArray(payload)) {
        throw new Error('检测信息必须是 JSON 对象')
      }
    } catch (err) {
      fieldErrors.test = `检测信息不是合法 JSON：${err.message}`
      return
    }
  }
  savingTrace.value = true
  try {
    await api.post('/api/trace/codes', {
      ...d,
      batch_id: d.batch_id === '' || d.batch_id == null ? null : Number(d.batch_id),
      // 契约 §7.2：溯源码不再手选供应商，由关联批次推导，传 null
      supplier_id: null,
      payload,
    })
    toastOk(`溯源码「${d.code}」已保存`)
    traceDraft.value = null
    traceDraftText.value = ''
    await load()
  } catch (err) {
    toastError(err, '保存溯源码失败')
  } finally {
    savingTrace.value = false
  }
}

function fmtTime(v) {
  if (!v) return '—'
  return String(v).replace('T', ' ').slice(0, 16)
}

onMounted(load)
onBeforeUnmount(() => scope.invalidate())
</script>

<template>
  <div class="stack">
    <!-- 顶部提示 -->
    <div class="grid grid-3">
      <div class="mini-stat">
        <span class="tiny muted">待复核</span>
        <strong class="num" :class="{ danger: pending.length }">{{ pending.length }}</strong>
        <span class="tiny muted">人</span>
        <CredibilityDot />
      </div>
      <div class="mini-stat">
        <span class="tiny muted">健康证30天到期</span>
        <strong class="num" :class="{ warn: expiring.length }">{{ expiring.length }}</strong>
        <span class="tiny muted">张</span>
        <CredibilityDot />
      </div>
      <div class="mini-stat">
        <span class="tiny muted">批次 / 溯源码</span>
        <strong class="num">{{ batches.length }}</strong>
        <span class="tiny muted">批</span>
        <CredibilityDot />
      </div>
    </div>

    <section class="panel">
      <div class="panel-head">
        <div class="seg">
          <button
            v-for="item in TABS" :key="item.key" type="button"
            class="seg-btn" :class="{ active: tab === item.key }"
            @click="selectTab(item.key)"
          >{{ item.label }}</button>
        </div>
        <div class="row">
          <select v-if="leads.length" v-model="reviewerCard" class="select mini"
                  @change="cardErrors.reviewer = ''">
            <option v-for="lead in leads" :key="lead.id" :value="lead.card_uid">
              复核人：{{ lead.name }}
            </option>
          </select>
          <span v-if="cardErrors.reviewer" class="field-error card-err">{{ cardErrors.reviewer }}</span>
          <button class="btn ghost sm" type="button" @click="load" :disabled="loading">
            <Icon name="refresh" :size="12" />刷新
          </button>
        </div>
      </div>

      <div class="panel-body tight">
        <div v-if="stale" class="notice" role="alert">
          <strong>合规数据已过期</strong> · 最近一次刷新失败，下方为上次成功结果。
          <button class="btn ghost sm" type="button" @click="load">重新加载</button>
        </div>
        <!-- 晨检 -->
        <template v-if="tab === 'morning'">
          <!-- 刷卡准入自检：与 TFT 走同一个 scan()，可以把现场那句话复现出来 -->
          <div class="scan">
            <span class="tiny muted">准入自检</span>
            <select v-model="scanCard" class="select mini" @change="cardErrors.scan = ''">
              <option value="">选择卡</option>
              <option v-for="person in staff" :key="person.id" :value="person.card_uid || ''"
                      :disabled="!person.card_uid">
                {{ person.name }}{{ person.card_uid ? '' : '（未绑卡）' }}
              </option>
            </select>
            <span v-if="cardErrors.scan" class="field-error card-err">{{ cardErrors.scan }}</span>
            <select v-model="scanStation" class="select mini">
              <option value="">不限工位</option>
              <option v-for="st in stationOptions" :key="st.id" :value="String(st.id)">
                {{ st.code }}{{ st.name ? ' ' + st.name : '' }}
              </option>
            </select>
            <button type="button" class="btn ghost sm"
                    :disabled="scanning || !can('order.write')" @click="scan">
              {{ scanning ? '检查中…' : '模拟刷卡' }}
            </button>
            <span v-if="scanResult" class="scan-out small" :class="scanResult.ok ? 'ok-text' : 'danger-text'">
              {{ scanResult.detail || (scanResult.ok ? '准入通过' : '拒绝') }}
              <span v-if="scanResult.needs_morning_check" class="tag warn">需晨检</span>
            </span>
          </div>

          <StateBlock v-if="loading" />
          <div v-else-if="!morning?.staff?.length" class="empty">暂无人员</div>
          <template v-else>
            <div v-if="!pending.length && !missing.length" class="empty ok-empty">
              晨检已全部完成
            </div>
            <div v-else-if="!pending.length" class="empty warn-empty">
              <strong>0 人待复核，{{ missing.length }} 人未提交晨检</strong>
              <span>未提交不可上灶</span>
            </div>
            <table aria-label="表格：姓名、状态、问卷结论" v-else class="table cards">
              <thead>
                <tr>
                  <th scope="col">姓名</th>
                  <th scope="col">状态</th>
                  <th scope="col">问卷结论</th>
                  <th scope="col" style="width: 96px"></th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="row in pending" :key="row.staff_id">
                  <td data-label="姓名" class="bold">{{ row.name }}</td>
                  <td data-label="状态"><span class="tag danger">{{ row.state_label }}</span></td>
                  <td data-label="问卷结论" class="small pre-wrap">{{ row.describe }}</td>
                  <td class="num">
                    <button
                      class="btn primary sm" :disabled="!can('ticket.write') || busy === row.staff_id"
                      @click="review(row)"
                    >{{ busy === row.staff_id ? '复核中…' : '复核放行' }}</button>
                  </td>
                </tr>
              </tbody>
            </table>
            <table aria-label="表格：未提交问卷、状态" v-if="missing.length" class="table cards" style="margin-top: 14px">
              <thead>
                <tr><th scope="col">未提交</th><th scope="col" style="width: 110px">状态</th><th scope="col"></th></tr>
              </thead>
              <tbody>
                <tr v-for="row in missing" :key="row.staff_id">
                  <td data-label="未提交问卷">{{ row.name }}</td>
                  <td data-label="状态"><span class="tag plain">未提交</span></td>
                  <td class="tiny muted">开档前刷卡填卷</td>
                </tr>
              </tbody>
            </table>
          </template>
        </template>

        <!-- 健康证 -->
        <template v-else-if="tab === 'certs'">
          <table aria-label="表格：姓名、证号、有效期至、剩余、状态" class="table cards">
            <thead>
              <tr>
                <th scope="col">姓名</th>
                <th scope="col">证号</th>
                <th scope="col" style="width: 108px">有效期</th>
                <th scope="col" class="num" style="width: 86px">剩余</th>
                <th scope="col" style="width: 88px">状态</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="row in certs" :key="row.cert_no || `${row.name}-${row.valid_to}`" :class="{ warnrow: row.warn }">
                <td data-label="姓名" class="bold">{{ row.name }}</td>
                <td data-label="证号" class="mono small">{{ row.cert_no || '—' }}</td>
                <td data-label="有效期" class="mono small">{{ row.valid_to || '—' }}</td>
                <td data-label="剩余" class="num mono">
                  {{ row.days_left == null ? '—' : fmtInt(row.days_left) }}
                  <span class="tiny muted">天</span>
                </td>
                <td data-label="状态">
                  <span class="tag" :class="row.valid_today ? (row.warn ? 'warn' : 'ok') : 'danger'">
                    {{ row.valid_today ? (row.warn ? '即将到期' : '有效') : '已过期' }}
                  </span>
                </td>
              </tr>
            </tbody>
          </table>
        </template>

        <!-- 人员资质 -->
        <template v-else-if="tab === 'staff'">
          <table aria-label="表格：工号、姓名、资质、卡号、健康证、在岗" class="table cards">
            <thead>
              <tr>
                <th scope="col" style="width: 70px">工号</th>
                <th scope="col" style="width: 80px">姓名</th>
                <th scope="col">资质</th>
                <th scope="col" style="width: 120px">卡号</th>
                <th scope="col" style="width: 84px">健康证</th>
                <th scope="col" style="width: 70px">在岗</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="person in staff" :key="person.id">
                <td data-label="工号" class="mono small">{{ person.code }}</td>
                <td data-label="姓名" class="bold">{{ person.name }}</td>
                <td data-label="资质">
                  <span v-for="q in person.qualifications" :key="q" class="tag plain" style="margin-right: 4px">
                    {{ q }}
                  </span>
                </td>
                <td data-label="卡号" class="mono tiny">{{ person.card_uid || '未绑卡' }}</td>
                <td data-label="健康证">
                  <span class="tag" :class="person.valid_certificates ? 'ok' : 'danger'">
                    {{ person.valid_certificates }}/{{ person.certificates }}
                  </span>
                </td>
                <td data-label="在岗">
                  <span class="tag" :class="person.on_duty ? 'ok' : 'plain'">
                    {{ person.on_duty ? '在岗' : '不在岗' }}
                  </span>
                </td>
              </tr>
            </tbody>
          </table>
        </template>

        <!-- 批次与溯源：四类资料的录入/编辑 -->
        <template v-else>
          <div class="trace-hint tiny muted">
            溯源说明
            <InfoHint text="这里的改动会即时生效并写入配置归档，服务重启后仍在；顾客扫码读的就是这份数据。" label="溯源说明" />
          </div>

          <!-- 原料批次：溯源主体 -->
          <div class="trace-block">
            <div class="trace-head">
              <h3>原料批次</h3>
              <button v-if="writable && !ingredientDraft" class="btn sm" @click="ingredientDraft = blankIngredient(); ingredientDraftText = ''">+ 新增原料批次</button>
            </div>
            <table aria-label="表格：原料、到货批次、供应商、到货 / 到期、检疫、操作" class="table cards">
              <thead>
                <tr>
                  <th scope="col">原料</th><th scope="col">批次</th><th scope="col">供应商</th><th scope="col">到货/到期</th><th scope="col">检疫</th><th scope="col" v-if="writable" style="width:56px">操作</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="row in ingredientBatches" :key="row.id">
                  <td data-label="原料" class="small">{{ row.ingredient_name }}</td>
                  <td data-label="批次" class="mono small">{{ row.batch_no }}</td>
                  <td data-label="供应商" class="small">{{ row.supplier_name || row.supplier_id }}</td>
                  <td data-label="到货/到期" class="mono tiny">{{ row.received_at || '—' }} → {{ row.expire_at || '—' }}</td>
                  <td data-label="检疫" class="tiny muted">{{ Object.entries(row.inspection || {}).map(([k, v]) => k + ':' + v).join('、') || '—' }}</td>
                  <td data-label="操作" v-if="writable"><button class="linkbtn" @click="editIngredient(row)">编辑</button></td>
                </tr>
                <tr v-if="!ingredientBatches.length"><td colspan="6" class="empty">暂无原料批次</td></tr>
              </tbody>
            </table>
            <div v-if="ingredientDraft" class="form-grid">
              <label>原料 <input v-model="ingredientDraft.ingredient_name" class="input" placeholder="五花肉" /></label>
              <label>批次号 <input v-model="ingredientDraft.batch_no" class="input" placeholder="IB-YYYYMMDD-NNN" /></label>
              <label>供应商
                <select v-model.number="ingredientDraft.supplier_id" class="input">
                  <option v-for="s in suppliers" :key="s.id" :value="s.id">{{ s.name }}</option>
                </select>
              </label>
              <label>到货 <input v-model="ingredientDraft.received_at" type="datetime-local" class="input" /></label>
              <label>到期（禁止假默认值）
                <input v-model="ingredientDraft.expire_at" type="datetime-local" class="input" />
                <span class="quick-dates">
                  <button type="button" @click="ingredientDraft.expire_at = plusDays(ingredientDraft.received_at, 3)">+3天</button>
                  <button type="button" @click="ingredientDraft.expire_at = plusDays(ingredientDraft.received_at, 7)">+7天</button>
                  <button type="button" @click="ingredientDraft.expire_at = plusDays(ingredientDraft.received_at, 30)">+30天</button>
                </span>
              </label>
              <label class="full">检疫（JSON）
                <textarea v-model="ingredientDraftText" class="input" rows="3" placeholder='{"项目":"兽药残留","结果":"合格","报告":"JY-001"}'></textarea>
                <span v-if="fieldErrors.inspect" class="field-error">{{ fieldErrors.inspect }}</span>
              </label>
              <div class="form-actions">
                <button class="btn sm primary" :disabled="savingTrace" @click="saveIngredient">保存批次</button>
                <button class="btn sm ghost" @click="ingredientDraft = null; ingredientDraftText = ''">取消</button>
              </div>
            </div>
          </div>

          <!-- 溯源码 -->
          <div class="trace-block">
            <div class="trace-head">
              <h3>溯源码</h3>
              <button v-if="writable && !traceDraft" class="btn sm" @click="traceDraft = blankTrace(); traceDraftText = ''">+ 新增溯源码</button>
            </div>
            <table aria-label="表格：溯源码、菜品批次、检测信息、操作" class="table cards">
              <thead>
                <tr>
                  <th scope="col">溯源码</th><th scope="col">批次</th><th scope="col">检测</th><th scope="col" v-if="writable" style="width:56px">操作</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="row in traceCodes" :key="row.code">
                  <td data-label="溯源码" class="mono small">{{ row.code }}</td>
                  <td data-label="批次" class="small">{{ batches.find((b) => b.id === row.batch_id)?.batch_no || row.batch_id || '—' }}</td>
                  <td data-label="检测" class="tiny muted pre-wrap">{{ Object.entries(row.payload || {}).map(([k, v]) => `${k}:${v}`).join('，') || '—' }}</td>
                  <td data-label="操作" v-if="writable"><button class="linkbtn" @click="editTrace(row)">编辑</button></td>
                </tr>
                <tr v-if="!traceCodes.length"><td colspan="4" class="empty">暂无溯源码</td></tr>
              </tbody>
            </table>
            <div v-if="traceDraft" class="trace-form">
              <div class="form-grid">
                <label>溯源码 <input v-model="traceDraft.code" class="input" placeholder="TC-DEMO-0005" /></label>
                <label>批次
                  <select v-model="traceDraft.batch_id" class="select">
                    <option :value="null">— 不关联 —</option>
                    <option v-for="b in batches" :key="b.id" :value="b.id">{{ b.batch_no }}</option>
                  </select>
                </label>
                <label class="full">检测（JSON）
                  <textarea v-model="traceDraftText" class="input" rows="3" placeholder='{"dish":"红烧肉","检测":"合格","检验员":"王组长","报告":"JC-2026-1121"}'></textarea>
                  <span v-if="fieldErrors.test" class="field-error">{{ fieldErrors.test }}</span>
                </label>
              </div>
              <div class="form-actions">
                <button class="btn sm primary" :disabled="savingTrace" @click="saveTrace">保存溯源码</button>
                <button class="btn sm ghost" @click="traceDraft = null; traceDraftText = ''">取消</button>
              </div>
            </div>
          </div>

          <!-- 批次 -->
          <div class="trace-block">
            <div class="trace-head">
              <h3>食材批次</h3>
              <button v-if="writable && !batchDraft" class="btn sm" @click="batchDraft = blankBatch()">+ 新增批次</button>
            </div>
            <table aria-label="表格：批次号、菜品、生产时间、到期时间、操作" class="table cards">
              <thead>
                <tr>
                  <th scope="col">批次号</th><th scope="col">菜品</th><th scope="col">生产</th><th scope="col">到期</th><th scope="col" v-if="writable" style="width:56px">操作</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="row in batches" :key="row.id">
                  <td data-label="批次号" class="mono small">{{ row.batch_no }}</td>
                  <td data-label="菜品" class="small">{{ dishOptions.find((d) => d.id === row.dish_id)?.name || row.dish_id }}</td>
                  <td data-label="生产" class="mono small">{{ fmtTime(row.produced_at) }}</td>
                  <td data-label="到期" class="mono small">{{ fmtTime(row.expire_at) }}</td>
                  <td data-label="操作" v-if="writable"><button class="linkbtn" @click="editBatch(row)">编辑</button></td>
                </tr>
                <tr v-if="!batches.length"><td colspan="5" class="empty">暂无批次</td></tr>
              </tbody>
            </table>
            <div v-if="batchDraft" class="trace-form">
              <div class="form-grid">
                <label>批次号 <input v-model="batchDraft.batch_no" class="input" placeholder="B-YYYYMMDD-NNN" /></label>
                <label>菜品
                  <select v-model="batchDraft.dish_id" class="select">
                    <option v-for="d in dishOptions" :key="d.id" :value="d.id">{{ d.name }}</option>
                  </select>
                </label>
                <label>生产 <input v-model="batchDraft.produced_at" type="datetime-local" class="input" /></label>
                <label>到期
                  <input v-model="batchDraft.expire_at" type="datetime-local" class="input" />
                  <span class="quick-dates">
                    <button type="button" @click="batchDraft.expire_at = plusDays(batchDraft.produced_at, 3)">+3天</button>
                    <button type="button" @click="batchDraft.expire_at = plusDays(batchDraft.produced_at, 7)">+7天</button>
                    <button type="button" @click="batchDraft.expire_at = plusDays(batchDraft.produced_at, 30)">+30天</button>
                  </span>
                </label>
              </div>
              <div class="form-actions">
                <button class="btn sm primary" :disabled="savingTrace" @click="saveBatch">保存批次</button>
                <button class="btn sm ghost" @click="batchDraft = null">取消</button>
              </div>
            </div>
          </div>

          <!-- 供应商 -->
          <div class="trace-block">
            <div class="trace-head">
              <h3>供应商</h3>
              <button v-if="writable && !supplierDraft" class="btn sm" @click="supplierDraft = blankSupplier()">+ 新增供应商</button>
            </div>
            <table aria-label="表格：名称、许可证号、联系人、资质、操作" class="table cards">
              <thead>
                <tr>
                  <th scope="col">名称</th><th scope="col">许可证</th><th scope="col">联系人</th><th scope="col">资质</th><th scope="col" v-if="writable" style="width:56px">操作</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="row in suppliers" :key="row.id">
                  <td data-label="名称" class="small">{{ row.name }}</td>
                  <td data-label="许可证" class="mono small">{{ row.license_no || '—' }}</td>
                  <td data-label="联系人" class="small">{{ row.contact || '—' }}</td>
                  <td data-label="资质" class="tiny muted">{{ qualificationList(row).join('、') || '—' }}</td>
                  <td data-label="操作" v-if="writable"><button class="linkbtn" @click="editSupplier(row)">编辑</button></td>
                </tr>
                <tr v-if="!suppliers.length"><td colspan="5" class="empty">暂无供应商</td></tr>
              </tbody>
            </table>
            <div v-if="supplierDraft" class="trace-form">
              <div class="form-grid">
                <label>名称 <input v-model="supplierDraft.name" class="input" placeholder="XX食品厂" /></label>
                <label>许可证 <input v-model="supplierDraft.license_no" class="input" /></label>
                <!-- 契约 §7.2：资质改多选 checkbox 组，联系人折叠进「高级项」 -->
                <fieldset class="full qual-group">
                  <legend>资质</legend>
                  <label v-for="q in QUAL_OPTIONS" :key="q" class="qual-item">
                    <input type="checkbox" :value="q" v-model="supplierDraft.qualifications" /> {{ q }}
                  </label>
                </fieldset>
                <details class="full advanced-item">
                  <summary>联系人</summary>
                  <label>联系人 <input v-model="supplierDraft.contact" class="input" placeholder="选填" /></label>
                </details>
              </div>
              <div class="form-actions">
                <button class="btn sm primary" :disabled="savingTrace" @click="saveSupplier">保存供应商</button>
                <button class="btn sm ghost" @click="supplierDraft = null">取消</button>
              </div>
            </div>
          </div>
        </template>
      </div>
    </section>

    <p class="tiny muted">
      判定标准：≥125g 才算有效留样，只有 100~120℃ 的累计时长计入消毒达标。
      <InfoHint text="留样（#14）与消毒（#15）的判定结果在「工单中心」与「总览」里看。" label="判定结果位置" />
    </p>
  </div>
</template>

<style scoped>
.scan {
  display: flex; align-items: center; gap: 8px; flex-wrap: wrap;
  padding: 8px 0 12px; border-bottom: 1px dashed var(--line); margin-bottom: 10px;
}
.scan-out { display: inline-flex; align-items: center; gap: 6px; }
.ok-text { color: var(--ok); }
.danger-text { color: var(--danger); }

.seg {
  display: inline-flex;
  /* 窄屏 4 个页签挤不进一行：不给换行的话每个按钮只剩十几像素，中文被
     压成一列竖排字（实测 375px 下就是这个样子）。允许换行 + 按钮不折字。 */
  flex-wrap: wrap;
  padding: 2px;
  border-radius: var(--radius);
  background: var(--surface-2);
  border: 1px solid var(--line);
}
.seg-btn {
  border: none;
  background: none;
  color: var(--muted);
  padding: 4px 11px;
  border-radius: var(--radius);
  cursor: pointer;
  font-size: 12px;
  white-space: nowrap;
}
.seg-btn.active { background: var(--accent-soft); color: var(--accent-ink); font-weight: 600; }

/* 顶部三条统计：与 StatCard 同一套读数比例，数字靠右排，
   读的时候是「先看标签、再看数」两跳，而不是在一行里来回找 */
.mini-stat {
  display: flex;
  align-items: baseline;
  gap: 8px;
  padding: 14px 18px;
  border: 1px solid rgba(0, 0, 0, 0.05);
  border-radius: var(--radius);
  background: var(--surface-1);
  box-shadow: var(--shadow-float);
}
:root[data-theme="dark"] .mini-stat { border-color: var(--line); }
.mini-stat strong {
  font-size: 26px;
  font-weight: 640;
  letter-spacing: -0.03em;
  line-height: 1.2;
  margin-left: auto;
}
.mini-stat strong.danger { color: var(--danger-ink); }
.mini-stat strong.warn { color: var(--warn-ink); }

.ok-empty { color: var(--ok); }
.warn-empty { color: var(--warn-ink); background: var(--surface-1); box-shadow: inset 4px 0 0 var(--warn); border-radius: 0; }
.warnrow td { background: transparent; }
.warnrow td:first-child { box-shadow: inset 3px 0 0 var(--warn); }

.select.mini { height: 32px; width: auto; padding: 0 7px; font-size: 11.5px; }

/* 溯源录入 */
.trace-hint { padding: 6px 0 12px; border-bottom: 1px dashed var(--line); }
.trace-block { margin-top: 16px; }
.trace-head {
  display: flex; align-items: center; justify-content: space-between;
  margin-bottom: 7px;
}
.trace-head h3 { margin: 0; font-size: 13px; font-weight: 600; }
.linkbtn {
  border: none; background: none; color: var(--accent-ink); cursor: pointer;
  font-size: 12px; padding: 2px 4px;
}@media (hover: hover) {
  .linkbtn:hover { text-decoration: underline; }
}
@media (pointer: coarse) {
  .linkbtn:active { text-decoration: underline; }
}

.trace-form {
  margin-top: 8px; padding: 12px; border: 1px solid var(--line);
  border-radius: var(--radius); background: var(--surface-1);
}
.form-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 10px; }
.form-grid label { display: flex; flex-direction: column; gap: 4px; font-size: 12px; color: var(--muted); }
.form-grid label.full { grid-column: 1 / -1; }
.form-grid .input, .form-grid .select { width: 100%; }
.form-grid textarea.input { height: auto; resize: vertical; font-family: var(--font-body); }
.form-actions { display: flex; gap: 8px; margin-top: 12px; }

/* 契约 §7.2 / §9.1：到期快捷项、inline 校验错误、资质 checkbox 组、联系人折叠 */
.quick-dates { display: inline-flex; gap: var(--sp-1); margin-top: var(--sp-1); flex-wrap: wrap; }
.quick-dates button {
  min-height: 32px; padding: 0 var(--sp-2);
  border: 1px solid var(--line); border-radius: var(--radius);
  background: var(--surface-1); color: var(--accent-ink);
  font-size: var(--fs-1); cursor: pointer;
}
.field-error { display: block; margin-top: var(--sp-1); font-size: var(--fs-1); color: var(--danger-ink); }
/* 卡号缺失提示：紧贴对应的 select 右侧（inline，契约 §13-9）。
   用 --sp-2 间距和 select 分开，不叠在一起读。 */
.card-err {
  margin-top: 0;
  align-self: center;
  white-space: nowrap;
  color: var(--danger-ink);
}
.qual-group { border: 1px solid var(--line); border-radius: var(--radius); padding: var(--sp-2) var(--sp-3); margin: 0; }
.qual-group legend { font-size: var(--fs-1); color: var(--muted); padding: 0 var(--sp-1); }
.qual-item { display: inline-flex; align-items: center; gap: var(--sp-1); min-height: 44px; margin-right: var(--sp-3); font-size: var(--fs-2); cursor: pointer; }
.advanced-item { border-top: 1px solid var(--line); padding-top: var(--sp-2); }
.advanced-item summary { cursor: pointer; font-size: var(--fs-1); color: var(--muted); min-height: 32px; }
.advanced-item[open] summary { margin-bottom: var(--sp-2); }
@media (max-width: 767px) {
  .quick-dates button, .advanced-item summary { min-height: 44px; }
}
</style>
