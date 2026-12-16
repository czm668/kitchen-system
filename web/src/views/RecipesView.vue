<script setup>
/**
 * A7-05 配方与工艺维护（版本化）。
 *
 * ## 为什么只能「另存为新版本」不能「原地改」
 *
 * 下单那一刻会把 `recipe_id` 快照到子项上。原地改配方会让「正在做的单」和
 * 「刚下的单」按两套重量判据走：昨天的单说 150g、今天的单说 180g，两个都判
 * 不合格，而现场完全看不出为什么。版本化之后旧单继续用旧版本，新单用新版本。
 *
 * ## 编辑能力（全部可自定义，保存即生成新版本）
 *
 * 配料名/克重/容差、工序名/说明/火候/时长、CCP 与需刷卡标记都开放编辑，
 * 配料行与工序行可增删可排序；无配方的菜直接录入 v1，「新增菜品」按钮
 * 建菜后同样直录 v1。批次快照机制保证了自由度不会伤害在做的订单：
 * 已开的单继续按旧版本称重，怎么改都不影响现场。
 */
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import ConfirmDialog from '../components/ConfirmDialog.vue'
import CredibilityDot from '../components/CredibilityDot.vue'
import Icon from '../components/Icon.vue'
import InfoHint from '../components/InfoHint.vue'
import { api } from '../api/client'
import StateBlock from '../components/StateBlock.vue'
import { can } from '../stores/auth'
import { toastError, toastOk, toastWarn } from '../composables/useToast'
import { fmt } from '../utils/format'
import { snapshot, registerDirtyGuard } from '../utils/dirtyDraft'
import { createRequestScope } from '../utils/requestScope'

const recipes = ref([])
const selectedDish = ref(null)
const loading = ref(true)
const saving = ref(false)
const draft = ref(null)
let savedDraft = ''
const discardAction = ref(null)
const dirty = computed(() => isDraftDirty())
const scope = createRequestScope()
const unregisterDirtyGuard = registerDirtyGuard(() => dirty.value, '配方或工艺有未保存修改。')

const writable = computed(() => can('recipe.write'))

const HEAT_LABEL = { none: '无火', low: '小火', medium: '中火', high: '大火' }

function blankItem() {
  return { ingredient: '', weight_g: null, tolerance_pct: 5 }
}

function blankStep() {
  return { title: '', instruction: '', heat_level: 'none', duration_sec: 0,
           ccp: false, requires_card: false }
}

const current = computed(
  () => recipes.value.find((row) => row.dish_id === selectedDish.value) || null,
)

function isDraftDirty() {
  return !!draft.value && snapshot(draft.value) !== savedDraft
}

function select(dishId) {
  replaceDraft(dishId)
}

function replaceDraft(dishId) {
  selectedDish.value = dishId
  const row = recipes.value.find((item) => item.dish_id === dishId)
  if (!row?.recipe) {
    // 无配方菜也直接给空白草稿，录入后保存即 v1（后端本就支持从零建版本）
    draft.value = writable.value
      ? { items: [blankItem()], steps: [blankStep()] }
      : null
  } else {
    draft.value = {
      items: row.recipe.items.map((item) => ({ ...item })),
      steps: row.recipe.steps.map((step) => ({ ...step })),
    }
  }
  savedDraft = snapshot(draft.value)
}

function requestReplace(dishId) {
  if (saving.value || creatingDish.value || dishId === selectedDish.value) return
  if (dirty.value) {
    discardAction.value = () => replaceDraft(dishId)
    return
  }
  replaceDraft(dishId)
}

async function load({ internal = false } = {}) {
  if (saving.value) return
  if (!internal && dirty.value) {
    discardAction.value = () => load({ internal: true })
    return
  }
  const token = scope.begin()
  loading.value = true
  try {
    const data = await api.get('/api/recipes')
    if (!scope.isCurrent(token)) return
    recipes.value = data.recipes || []
    // 加载期间仍可编辑；元数据可更新，但脏/保存中的草稿绝不能被旧快照重建。
    if (saving.value || dirty.value) return
    if (!selectedDish.value && recipes.value.length) {
      select(recipes.value[0].dish_id)
    } else if (selectedDish.value) {
      select(selectedDish.value)
    }
  } catch (err) {
    if (scope.isCurrent(token)) toastError(err, '配方加载失败')
  } finally {
    if (scope.isCurrent(token)) loading.value = false
  }
}

function sameSubmittedValue(left, right) {
  return String(left ?? '') === String(right ?? '')
}

/** 合并本次已提交字段；保存期间产生的新编辑整行保留并继续标记为脏。 */
function mergeSavedDraft(recipe, submittedItems, submittedSteps, itemPayloads, stepPayloads) {
  if (!draft.value) return
  const mergeRows = (currentRows, submittedRows, serverRows, payloads, positionKey, fields) => {
    const serverByPosition = new Map(serverRows.map((row) => [row[positionKey], row]))
    const serverByIndex = new Map(payloads.map((entry) =>
      [entry.index, serverByPosition.get(entry.body[positionKey])]))
    const savedRows = []
    const rows = currentRows.map((row, index) => {
      const submitted = submittedRows[index]
      const server = serverByIndex.get(index)
      if (server) {
        const unchanged = submitted && fields.every((field) =>
          sameSubmittedValue(row[field], submitted[field]) ||
          sameSubmittedValue(row[field], server[field]))
        if (unchanged) {
          // 回读只补齐服务端字段，同时保留本地派生列；基线必须与展示行完全一致。
          savedRows[index] = { ...row, ...server }
          return savedRows[index]
        }
        // 保存期间产生的新编辑整行保留，基线仍是本次已提交的服务端版本。
        savedRows[index] = server
        return row
      }
      if (submitted) {
        // 未提交的空行沿用旧基线；保存期间新增的行没有基线，自然保持 dirty。
        savedRows[index] = snapshot(row) === snapshot(submitted) ? { ...row } : { ...submitted }
      }
      return row
    })
    return { rows, saved: savedRows.filter((_row, index) => submittedRows[index]) }
  }
  const mergedItems = mergeRows(draft.value.items || [], submittedItems, recipe?.items || [],
    itemPayloads, 'sort_no', ['ingredient', 'weight_g', 'tolerance_pct'])
  const mergedSteps = mergeRows(draft.value.steps || [], submittedSteps, recipe?.steps || [],
    stepPayloads, 'step_no', ['title', 'instruction', 'heat_level', 'duration_sec', 'ccp', 'requires_card'])
  draft.value = { items: mergedItems.rows, steps: mergedSteps.rows }
  savedDraft = snapshot({ items: mergedItems.saved, steps: mergedSteps.saved })
}

/** POST 已成功时先用本地快照推进版本与基线，回读失败不能把保存态退回旧版本。 */
function applySavedVersion(dishId, data, submittedItems, submittedSteps, itemPayloads, stepPayloads) {
  const row = recipes.value.find((item) => item.dish_id === dishId)
  if (!row) return
  const previous = row.recipe
  const items = itemPayloads.map(({ body }) => {
    const weight = Number(body.weight_g) || 0
    const tolerance = Math.max(Math.abs(weight) * (Number(body.tolerance_pct) || 5) / 100, 1)
    const round1 = (value) => Math.round(value * 10) / 10
    return { ...body, id: null, min_g: round1(weight - tolerance), max_g: round1(weight + tolerance) }
  })
  const steps = stepPayloads.map(({ body }) => ({ ...body, id: null }))
  const version = Number(data.version) || (Number(previous?.version) || 0) + 1
  const recipe = {
    ...(previous || {}),
    id: data.recipe_id ?? previous?.id ?? null,
    version,
    name: previous?.name || row.dish || '',
    enabled: true,
    items,
    steps,
    ccp_count: steps.filter((step) => step.ccp).length,
  }
  const versions = (row.versions || []).filter((item) => Number(item.version) !== version)
  versions.push({ id: recipe.id, version, enabled: true,
    items: data.items ?? items.length, steps: data.steps ?? steps.length })
  versions.sort((a, b) => Number(a.version) - Number(b.version))
  recipes.value = recipes.value.map((item) => item.dish_id === dishId
    ? { ...item, recipe, versions }
    : item)
  mergeSavedDraft(recipe, submittedItems, submittedSteps, itemPayloads, stepPayloads)
}

async function saveVersion() {
  if (saving.value || creatingDish.value || !current.value || !draft.value || !dirty.value) return
  const dishId = current.value.dish_id
  const submittedItems = draft.value.items.map((row) => ({ ...row }))
  const submittedSteps = draft.value.steps.map((row) => ({ ...row }))
  const itemPayloads = []
  const items = []
  for (const [index, item] of draft.value.items.entries()) {
    const ingredient = String(item.ingredient || '').trim()
    const rawWeight = item.weight_g
    const weight = Number(rawWeight)
    const hasWeight = rawWeight !== null && rawWeight !== undefined
      && String(rawWeight).trim() !== '' && Number.isFinite(weight)
    // 整行空白才跳过；只填名称或只填克重都是半成品，必须报错而不是悄悄丢弃。
    if (!ingredient && !hasWeight) continue
    if (!ingredient) {
      toastError(new Error(`第 ${index + 1} 条配料缺名称：配料名与克重必须同时填写`), '无法保存')
      return
    }
    if (!hasWeight || weight <= 0) {
      toastError(new Error(`第 ${index + 1} 条配料「${ingredient}」克重必须大于 0`), '无法保存')
      return
    }
    const body = {
      ingredient,
      weight_g: weight,
      tolerance_pct: Number(item.tolerance_pct) || 5,
      sort_no: items.length + 1,
    }
    itemPayloads.push({ index, body })
    items.push(body)
  }
  if (!items.length) {
    toastError(new Error('至少要有一条配料（名称 + 克重），否则称重核验无从谈起'), '无法保存')
    return
  }
  const stepPayloads = []
  const steps = draft.value.steps.flatMap((step, index) => {
    if (!String(step.title || '').trim() && !String(step.instruction || '').trim()) return []
    const body = {
      step_no: stepPayloads.length + 1,
      title: String(step.title || '').trim() || `步骤 ${stepPayloads.length + 1}`,
      instruction: String(step.instruction || '').trim(),
      heat_level: String(step.heat_level || 'none'),
      duration_sec: Number(step.duration_sec) || 0,
      ccp: !!step.ccp,
      requires_card: !!step.requires_card,
    }
    stepPayloads.push({ index, body })
    return [body]
  })
  // 保存开始即作废在途 GET，避免它在保存完成后才回写旧版本。
  const token = scope.begin()
  loading.value = false
  saving.value = true
  try {
    const data = await api.post(`/api/recipes/${dishId}/versions`, { items, steps })
    if (!scope.isCurrent(token) || selectedDish.value !== dishId) return
    // 保存成功即推进本地版本与已提交基线；随后回读只用于补齐服务端字段。
    applySavedVersion(dishId, data, submittedItems, submittedSteps, itemPayloads, stepPayloads)
    toastOk(`已保存为 v${data.version}：${data.items} 条配料 / ${data.steps} 道工序`)
    let refreshed
    try {
      refreshed = await api.get('/api/recipes')
    } catch (err) {
      if (scope.isCurrent(token)) {
        toastWarn('配方已保存，但刷新失败；当前显示本次保存内容，请稍后手动刷新。')
      }
      return
    }
    if (!scope.isCurrent(token) || selectedDish.value !== dishId) return
    recipes.value = refreshed.recipes || []
    const savedRecipe = recipes.value.find((row) => row.dish_id === dishId)?.recipe
    mergeSavedDraft(savedRecipe, submittedItems, submittedSteps, itemPayloads, stepPayloads)
  } catch (err) {
    if (scope.isCurrent(token)) toastError(err, '保存配方失败')
  } finally {
    if (scope.isCurrent(token)) saving.value = false
  }
}

function resetDraft() {
  if (dirty.value) {
    discardAction.value = () => replaceDraft(selectedDish.value)
    return
  }
  replaceDraft(selectedDish.value)
}

function confirmDiscard() {
  const action = discardAction.value
  discardAction.value = null
  action?.()
}

function addItem() { if (!saving.value && !creatingDish.value) draft.value?.items.push(blankItem()) }
function removeItem(index) { if (!saving.value && !creatingDish.value) draft.value?.items.splice(index, 1) }
function addStep() { if (!saving.value && !creatingDish.value) draft.value?.steps.push(blankStep()) }
function removeStep(index) { if (!saving.value && !creatingDish.value) draft.value?.steps.splice(index, 1) }
function moveStep(index, delta) {
  if (saving.value || creatingDish.value) return
  const steps = draft.value?.steps
  const target = index + delta
  if (!steps || target < 0 || target >= steps.length) return
  const [row] = steps.splice(index, 1)
  steps.splice(target, 0, row)
}

const nextVersion = computed(() => (current.value?.recipe?.version || 0) + 1)

// ---- 新增菜品 ----
const showNewDish = ref(false)
const newDish = ref({ code: '', name: '', category: '', price: '' })
const creatingDish = ref(false)

async function createDish({ force = false } = {}) {
  if (saving.value || creatingDish.value) return
  if (!force && dirty.value) {
    discardAction.value = () => createDish({ force: true })
    return
  }
  creatingDish.value = true
  try {
    const data = await api.post('/api/recipes/dishes', {
      code: newDish.value.code, name: newDish.value.name,
      category: newDish.value.category,
      price: newDish.value.price === '' ? undefined : Number(newDish.value.price),
    })
    toastOk(`已新建菜品「${data.name}」，录入配料与工序后保存 v1`)
    showNewDish.value = false
    newDish.value = { code: '', name: '', category: '', price: '' }
    await load({ internal: true })
    select(data.dish_id)
  } catch (err) {
    toastError(err, '新建菜品失败')
  } finally {
    creatingDish.value = false
  }
}

onBeforeUnmount(() => {
  scope.invalidate()
  unregisterDirtyGuard()
})
onMounted(load)
</script>

<template>
  <div class="layout">
    <!-- 菜品列表 -->
    <section class="panel list">
      <div class="panel-head">
        <span class="row">
          <span class="panel-title">菜品</span>
          <CredibilityDot />
        </span>
        <button class="btn ghost sm" type="button" aria-label="刷新菜品与配方" title="刷新"
                @click="load" :disabled="loading || saving || creatingDish">
          <Icon name="refresh" :size="12" />
        </button>
      </div>
      <div class="panel-body tight scroll">
        <StateBlock v-if="loading" />
        <button
          v-for="row in recipes" :key="row.dish_id" type="button"
          class="dish-item" :class="{ active: row.dish_id === selectedDish }"
          :disabled="saving || creatingDish"
          @click="requestReplace(row.dish_id)"
        >
          <div class="dish-top">
            <span class="bold small">{{ row.dish }}</span>
            <span v-if="row.recipe" class="tag info mono">v{{ row.recipe.version }}</span>
            <span v-else class="tag danger">无配方</span>
          </div>
          <div class="tiny muted mono">{{ row.dish_code }}</div>
        </button>
      </div>
      <fieldset v-if="writable" class="new-dish" :disabled="saving || creatingDish">
        <button v-if="!showNewDish" class="btn ghost sm" type="button" @click="showNewDish = true">
          ＋ 新增菜品
        </button>
        <div v-else class="stack" style="gap: 6px">
          <input v-model="newDish.code" class="input" aria-label="新菜品编码" placeholder="编码，如 SuanLaTD" />
          <input
            v-model="newDish.name" class="input" aria-label="新菜品名称" placeholder="菜名，如 酸辣土豆丝"
            @keyup.enter="createDish"
          />
          <div class="row" style="gap: 6px">
            <input v-model="newDish.category" class="input" aria-label="新菜品分类" placeholder="分类，如 热菜" />
            <input v-model="newDish.price" class="input" type="number" min="0" step="0.5"
                   aria-label="新菜品价格" placeholder="价格，如 18" />
          </div>
          <div class="row">
            <button
              class="btn primary sm" type="button"
              :disabled="creatingDish || !newDish.code || !newDish.name" @click="createDish"
            >{{ creatingDish ? '创建中…' : '创建' }}</button>
            <button class="btn ghost sm" type="button" @click="showNewDish = false">取消</button>
          </div>
        </div>
      </fieldset>
    </section>

    <!-- 配方详情：有配方展示当前版，无配方直接进入 v1 录入 -->
    <div class="stack detail">
      <div v-if="!current" class="panel">
        <div class="empty">从左侧选菜开始。</div>
      </div>

      <template v-else>
        <section class="panel">
          <div class="panel-head">
            <span class="panel-title">
              {{ current.dish }}
              <span v-if="current.recipe" class="panel-sub">
                · 当前 v{{ current.recipe.version }} · {{ current.recipe.ccp_count }} 个 CCP
              </span>
              <span v-else class="panel-sub"> · 未建配方，保存即 v1</span>
            </span>
            <div class="row">
              <span v-if="current.recipe" class="tag ok">启用中</span>
              <span v-else class="tag warn">无配方</span>
              <span v-if="dirty" class="tag warn">有未保存修改</span>
            </div>
          </div>

          <fieldset class="edit-fieldset" :disabled="saving || creatingDish">
          <h3 class="section-title">配料与称重区间</h3>
            <table aria-label="表格：配料、目标 (g)、容差 (%)、合格区间" class="table cards">
              <thead>
                <tr>
                  <th scope="col">配料</th>
                  <th scope="col" class="num" style="width: 120px">目标 (g)</th>
                  <th scope="col" class="num" style="width: 96px">容差 (%)</th>
                  <th scope="col" class="num" style="width: 130px">合格区间</th>
                  <th scope="col" v-if="writable" style="width: 40px"></th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="(item, index) in draft?.items || []" :key="index">
                  <td data-label="配料">
                    <input
                      v-if="writable" v-model="item.ingredient"
                      class="input" style="width: 100%" placeholder="配料名，如 猪里脊"
                      :aria-label="`第 ${index + 1} 项配料名称`"
                    />
                    <span v-else>{{ item.ingredient }}</span>
                  </td>
                  <td data-label="目标 (g)" class="num">
                    <input
                      v-if="writable" v-model.number="item.weight_g"
                      class="input num mini" type="number" min="1" step="1"
                      :aria-label="`第 ${index + 1} 项配料目标克数`"
                    />
                    <span v-else class="mono">{{ fmt(item.weight_g, { digits: 0 }) }}</span>
                  </td>
                  <td data-label="容差 (%)" class="num">
                    <input
                      v-if="writable" v-model.number="item.tolerance_pct"
                      class="input num mini" type="number" min="1" max="50" step="1"
                      :aria-label="`第 ${index + 1} 项配料容差百分比`"
                    />
                    <span v-else class="mono">{{ fmt(item.tolerance_pct, { digits: 0 }) }}</span>
                  </td>
                  <td data-label="合格区间" class="num mono tiny muted">
                    {{ item.min_g != null
                      ? `${fmt(item.min_g, { digits: 1 })} ~ ${fmt(item.max_g, { digits: 1 })}` : '—' }}
                  </td>
                  <td v-if="writable" class="num">
                    <button
                      class="btn ghost sm row-del" type="button" title="删除该配料"
                      :aria-label="`删除配料 ${item.ingredient || index + 1}`"
                      @click="removeItem(index)"
                    >✕</button>
                  </td>
                </tr>
              </tbody>
            </table>
            <div v-if="writable" style="margin-top: 8px">
              <button class="btn ghost sm" type="button" @click="addItem">＋ 加一条配料</button>
            </div>

            <h3 class="section-title" style="margin-top: 18px">制作工序</h3>
            <table aria-label="表格：序、工序、火候、时长 (s)、标记" class="table cards">
              <thead>
                <tr>
                  <th scope="col" style="width: 52px" class="num">序</th>
                  <th scope="col">工序</th>
                  <th scope="col" style="width: 92px">火候</th>
                  <th scope="col" class="num" style="width: 96px">时长 (s)</th>
                  <th scope="col" style="width: 130px">标记</th>
                  <th scope="col" v-if="writable" style="width: 96px"></th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="(step, index) in draft?.steps || []" :key="index">
                  <td data-label="序" class="num mono tiny">{{ index + 1 }}</td>
                  <td data-label="工序">
                    <template v-if="writable">
                      <input
                        v-model="step.title" class="input" style="width: 100%"
                        placeholder="工序名，如 切配" :aria-label="`第 ${index + 1} 道工序名称`"
                      />
                      <input
                        v-model="step.instruction" class="input" style="width: 100%; margin-top: 4px"
                        placeholder="做法说明，如 里脊切丝 3mm" :aria-label="`第 ${index + 1} 道工序做法说明`"
                      />
                    </template>
                    <template v-else>
                      <div class="bold small">{{ step.title }}</div>
                      <div class="tiny muted pre-wrap">{{ step.instruction }}</div>
                    </template>
                  </td>
                  <td data-label="火候">
                    <select v-if="writable" v-model="step.heat_level" class="input" style="width: 100%"
                            :aria-label="`第 ${index + 1} 道工序火候`">
                      <option value="none">无火</option>
                      <option value="low">小火</option>
                      <option value="medium">中火</option>
                      <option value="high">大火</option>
                    </select>
                    <span v-else class="small">{{ HEAT_LABEL[step.heat_level] || '—' }}</span>
                  </td>
                  <td data-label="时长 (s)" class="num">
                    <input
                      v-if="writable" v-model.number="step.duration_sec"
                      class="input num mini" type="number" min="0" step="5"
                      :aria-label="`第 ${index + 1} 道工序时长秒数`"
                    />
                    <span v-else class="mono">{{ step.duration_sec }}</span>
                  </td>
                  <td data-label="标记">
                    <template v-if="writable">
                      <label class="checkbox-control tiny">
                        <input v-model="step.ccp" type="checkbox" /> CCP
                      </label>
                      <label class="checkbox-control tiny">
                        <input v-model="step.requires_card" type="checkbox" /> 刷卡
                      </label>
                    </template>
                    <template v-else>
                      <span v-if="step.ccp" class="tag danger">CCP</span>
                      <span v-if="step.requires_card" class="tag info" style="margin-left: 4px">
                        刷卡确认
                      </span>
                    </template>
                  </td>
                  <td v-if="writable">
                    <div class="row step-actions">
                      <button
                        class="btn ghost sm row-del" type="button" title="上移"
                        :aria-label="`上移工序 ${index + 1}`"
                        :disabled="index === 0" @click="moveStep(index, -1)"
                      >↑</button>
                      <button
                        class="btn ghost sm row-del" type="button" title="下移"
                        :aria-label="`下移工序 ${index + 1}`"
                        :disabled="index === (draft?.steps.length || 0) - 1" @click="moveStep(index, 1)"
                      >↓</button>
                      <button
                        class="btn ghost sm row-del" type="button" title="删除该工序"
                        :aria-label="`删除工序 ${index + 1}`"
                        @click="removeStep(index)"
                      >✕</button>
                    </div>
                  </td>
                </tr>
              </tbody>
            </table>
            <div v-if="writable" style="margin-top: 8px">
              <button class="btn ghost sm" type="button" @click="addStep">＋ 加一道工序</button>
            </div>

            <div class="actions">
              <span class="tiny muted">
                保存后生成 <strong>v{{ nextVersion }}</strong>
                <InfoHint text="旧版本对已在做的订单继续生效。" label="版本说明" />
              </span>
              <span class="spacer"></span>
              <button class="btn sm" type="button" @click="resetDraft" :disabled="saving"
                      title="放弃未保存的修改，恢复到已保存版本（不删除历史版本）">
                还原
              </button>
              <button
                class="btn primary sm" type="button"
                :disabled="!writable || saving || !dirty" @click="saveVersion"
              >{{ saving ? '保存中…' : (current.recipe ? `另存为 v${nextVersion}` : '保存为 v1') }}</button>
            </div>
          </fieldset>
        </section>

        <!-- 版本历史：新菜无版本可看，先不展示 -->
        <section v-if="current.recipe" class="panel">
          <div class="panel-head">
            <span class="panel-title">版本历史</span>
            <span class="panel-sub">{{ (current.versions || []).length }} 个版本</span>
          </div>
          <div class="panel-body tight">
            <table aria-label="表格：版本、配料、工序、状态" class="table cards">
              <thead>
                <tr>
                  <th scope="col" style="width: 70px">版本</th>
                  <th scope="col" class="num" style="width: 70px">配料</th>
                  <th scope="col" class="num" style="width: 70px">工序</th>
                  <th scope="col" style="width: 90px">状态</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="ver in [...(current.versions || [])].reverse()" :key="ver.id">
                  <td data-label="版本" class="mono">v{{ ver.version }}</td>
                  <td data-label="配料" class="num mono">{{ ver.items }}</td>
                  <td data-label="工序" class="num mono">{{ ver.steps }}</td>
                  <td data-label="状态">
                    <span class="tag" :class="ver.id === current.recipe.id ? 'ok' : 'plain'">
                      {{ ver.id === current.recipe.id ? '当前生效' : '历史' }}
                    </span>
                  </td>
                </tr>
              </tbody>
            </table>
          </div>
        </section>
      </template>
    </div>

    <ConfirmDialog
      :open="!!discardAction"
      title="放弃未保存的配方修改？"
      description="切换菜品、刷新或还原会丢弃草稿；已保存版本不受影响。"
      confirm-text="放弃修改"
      :danger="false"
      @confirm="confirmDiscard"
      @cancel="discardAction = null"
    />
  </div>
</template>

<style scoped>
/* 主-详布局：左列面板不拉伸、保持自然高度，吸顶（sticky）跟随滚动——
   右列配方再长，往下滚时菜品列表也一直钉在可视区里。
   sticky 相对滚动容器 .content 生效，top 对齐内容区内边距（16px）；
   列表超过一屏时面板内部自滚（.scroll），文档永不滚。

   ⚠ 基准规则必须写在媒体查询**前面**：同优先级下后者胜，之前把
   `.list { position: sticky }` 写在 `@media (max-width: 1000px)` 之后，
   窄屏的 `position: static` 直接被它盖掉——375px 下滚到配方区，菜品列表
   会钉在顶部、把下面的配料表压住。 */
.list { position: sticky; top: 16px; }
.list .panel-body { max-height: calc(100vh - 130px); }
.layout { display: grid; grid-template-columns: 236px minmax(0, 1fr); gap: 14px; align-items: start; }
@media (max-width: 1000px) {
  .layout { grid-template-columns: minmax(0, 1fr); }
  /* 单列时关掉吸顶，并把列表压到半屏以内：否则第一屏只有菜品列表，
     配方详情要滑很久才看得到。 */
  .list { position: static; }
  .list .panel-body { max-height: 46vh; }
}
/* 列表面板底部的「新增菜品」入口 */
.new-dish { padding: 10px 12px; border-top: 1px solid var(--line); }
fieldset.new-dish { border: 0; border-top: 1px solid var(--line); margin: 0; min-width: 0; }
.edit-fieldset { border: 0; padding: 0; margin: 0; min-width: 0; }
/* 工序行的上移/下移/删除按钮组 */
.step-actions { gap: 8px; justify-content: flex-end; flex-wrap: wrap; }
.step-actions .btn { min-width: 32px; min-height: 32px; padding: 0 7px; }
.dish-item {
  display: flex;
  flex-direction: column;
  gap: 2px;
  width: 100%;
  padding: 9px 12px;
  border: none;
  border-bottom: 1px solid var(--line);
  background: none;
  text-align: left;
  cursor: pointer;
  color: var(--text);
}@media (hover: hover) {
  .dish-item:hover { background: var(--surface-2); }
}
@media (pointer: coarse) {
  .dish-item:active { background: var(--surface-2); }
}

/* 选中底用 --accent-soft（契约 §2.1 允许的"选中底"）。
   这里原来还有一条 `border-left: 2px solid var(--accent)`，是左侧色条——
   契约 §4.6② 全站无例外。探针旧口径只查 ≥3px 的左边条，2px 落在盲区，
   一直没人发现。选中与否靠底色 + 文字本身表达，不再加竖条。 */
.dish-item.active { background: var(--accent-soft); }
.dish-top { display: flex; align-items: center; gap: 7px; }

.section-title { font-size: 12px; color: var(--muted); margin: 0 0 7px; letter-spacing: 0.03em; }
.input.mini { height: 32px; padding: 0 6px; font-size: 12px; width: 100%; text-align: right; }

.actions { display: flex; align-items: center; gap: 9px; margin-top: 16px; flex-wrap: wrap; }
.actions .spacer { flex: 1; }
</style>
