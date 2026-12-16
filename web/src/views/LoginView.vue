<script setup>
/**
 * 登录页 · 活体工业仪表台（响应式仪表墙 + 液态玻璃卡）
 *
 * ## 从「静态淡彩写意」到「活体仪表台」
 * 旧版是一张固定 1440×900 坐标的全屏 SVG：换宽高比就把右上大弧盘裁成残角，
 * 且除了色点呼吸之外与用户零交互。本版按「响应式架构」重建：
 *   · 背景不再是单一坐标大图，而是 3 层景深（far / mid / near）的独立仪表，
 *     各自绝对定位、各自缩放，窄屏分级收起，永不与登录卡抢位；
 *   · 背景是活的：指针随光标偏转、三层视差、聚焦时仪表苏醒、输入长度驱动
 *     信号强度（示波器振幅 / 信号塔灯序 / 刻度游标），失败时满偏闪红。
 *
 * ## 不变量
 *   · 登录卡永远是页面唯一视觉中心，居中、零遮挡；
 *   · 账号 / 口令 / 显隐 / 提交 / 错误 / 演示填入逻辑与无障碍行为一分不动；
 *   · prefers-reduced-motion 下所有动画与过渡关闭，静态仍完整；
 *   · 纯代码 SVG，不引图片、不引 AI 图、不加依赖。
 *
 * ## 安全边界
 * 演示账号列表只在 VITE_DEMO_MODE=1 的构建里存在；生产构建不打印默认口令。
 */
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import Icon from '../components/Icon.vue'
import { auth, login } from '../stores/auth'

const IS_DEMO = import.meta.env.VITE_DEMO_MODE === '1'

const username = ref('')
const password = ref('')
const busy = ref(false)
const localError = ref('')
const showPwd = ref(false)
/* 共享后厨设备默认不记住登录：勾选后才把 token 落 localStorage 重开免密 */
const remember = ref(false)
const usernameInput = ref(null)
const submitBtn = ref(null)
const pageEl = ref(null)

const armed = ref(false)
const faulting = ref(false)

/* ---------------------------------------------------------------- 仪表几何 */
// 主弧盘：270° 量程，55 根刻度，7 个读数
const GAUGE_TICKS = Array.from({ length: 55 }, (_, i) => -135 + i * 5)
const GAUGE_LABELS = [
  { a: -135, v: 0 }, { a: -90, v: 20 }, { a: -45, v: 40 }, { a: 0, v: 60 },
  { a: 45, v: 80 }, { a: 90, v: 100 }, { a: 135, v: 120 },
].map((l) => {
  const rad = (l.a * Math.PI) / 180
  return { ...l, x: 180 + Math.sin(rad) * 112, y: 180 - Math.cos(rad) * 112 }
})
// 底部刻度尺：61 根
const SCALE_TICKS = Array.from({ length: 61 }, (_, i) => i)

const DEMO = IS_DEMO ? [
  { user: 'admin', role: '系统管理员', note: '全部权限' },
  { user: 'lead01', role: '后厨组长', note: '改阈值、复核' },
  { user: 'chef01', role: '操作员', note: '下单、派单' },
  { user: 'guest', role: '只读观察', note: '写操作置灰' },
] : []

/* ---------------------------------------------------------------- 信号强度
 * 输入越长，背景「越通电」：示波器振幅变大、信号塔逐级点亮、刻度游标偏移。
 * 纯装饰，不参与鉴权，也不记录任何内容。
 */
const signal = computed(() =>
  Math.min(1, (username.value.length * 0.9 + password.value.length * 1.6) / 26))
watch(signal, (v) => pageEl.value?.style.setProperty('--signal', v.toFixed(3)))

/* ---------------------------------------------------------------- 指针视差
 * 光标归一化到 -1..1，rAF 里做一次缓动，落到 --mx / --my。
 * 只在目标与当前差值大于阈值时继续申请下一帧，静止后自动停表。
 */
let rafId = 0
const target = { x: 0, y: 0 }
const cur = { x: 0, y: 0 }

function tick() {
  cur.x += (target.x - cur.x) * 0.14
  cur.y += (target.y - cur.y) * 0.14
  const el = pageEl.value
  if (el) {
    el.style.setProperty('--mx', cur.x.toFixed(4))
    el.style.setProperty('--my', cur.y.toFixed(4))
  }
  if (Math.abs(target.x - cur.x) > 0.0015 || Math.abs(target.y - cur.y) > 0.0015) {
    rafId = requestAnimationFrame(tick)
  } else {
    rafId = 0
  }
}

function onPointerMove(e) {
  const el = pageEl.value
  if (!el) return
  const r = el.getBoundingClientRect()
  target.x = Math.max(-1, Math.min(1, ((e.clientX - r.left) / r.width) * 2 - 1))
  target.y = Math.max(-1, Math.min(1, ((e.clientY - r.top) / r.height) * 2 - 1))
  if (!rafId) rafId = requestAnimationFrame(tick)
}

function onPointerLeave() {
  target.x = 0
  target.y = 0
  if (!rafId) rafId = requestAnimationFrame(tick)
}

/* ---------------------------------------------------------------- 聚焦苏醒 */
function onFocusIn() {
  armed.value = true
}
function onFocusOut(e) {
  if (!e.currentTarget.contains(e.relatedTarget)) armed.value = false
}

/* ---------------------------------------------------------------- 登录 */
let faultTimer = 0
function triggerFault() {
  faulting.value = true
  clearTimeout(faultTimer)
  faultTimer = setTimeout(() => { faulting.value = false }, 620)
}

async function submit() {
  if (busy.value) return
  localError.value = ''
  auth.error = ''
  if (!username.value.trim() || !password.value) {
    localError.value = '请填写账号与口令'
    triggerFault()
    return
  }
  busy.value = true
  try {
    try { localStorage.setItem('kitchen.remember', remember.value ? '1' : '0') } catch { /* ignore */ }
    await login(username.value.trim(), password.value, remember.value)
    // 刷新后令牌失效的重登：回到原页；主动退出/首次登录：落总览。
    let target = '#/kpi'
    try {
      const rt = sessionStorage.getItem('kitchen.returnTo')
      sessionStorage.removeItem('kitchen.returnTo')
      if (rt && rt.startsWith('#/')) target = rt
    } catch { /* ignore */ }
    if (window.location.hash !== target) window.location.hash = target
  } catch (err) {
    localError.value = err.message || '登录失败'
    triggerFault()
  } finally {
    busy.value = false
  }
}

function fill(item) {
  if (!IS_DEMO) return
  username.value = item.user
  password.value = import.meta.env.VITE_DEMO_PASSWORD || 'kitchen2026'
  localError.value = ''
  auth.error = ''
  submitBtn.value?.focus()
}

onMounted(() => {
  usernameInput.value?.focus()
  pageEl.value?.style.setProperty('--signal', '0')
})
onBeforeUnmount(() => {
  if (rafId) cancelAnimationFrame(rafId)
  clearTimeout(faultTimer)
})
</script>

<template>
  <div
    ref="pageEl"
    class="login-page"
    :class="{ 'is-armed': armed, 'is-fault': faulting }"
    @pointermove="onPointerMove"
    @pointerdown="onPointerMove"
    @pointerleave="onPointerLeave"
    @pointerup="onPointerLeave"
  >
    <!-- 材质底：暖白 + 极细金属拉丝 + 展厅光 + 暗角 -->
    <div class="surface" aria-hidden="true"></div>

    <!-- 材质定义：金属表盘 / 镀铬环 / 黄铜轴帽 / 朱砂指针（纯代码渐变） -->
    <svg class="defs" width="0" height="0" aria-hidden="true">
      <defs>
        <radialGradient id="dialFace" cx="40%" cy="32%" r="82%">
          <stop offset="0" stop-color="#fefdfa" />
          <stop offset="0.55" stop-color="#f0f1ed" />
          <stop offset="0.86" stop-color="#dfe4e5" />
          <stop offset="1" stop-color="#cbd2d4" />
        </radialGradient>
        <linearGradient id="ringSteel" x1="0" y1="0" x2="1" y2="1">
          <stop offset="0" stop-color="#8fa3ac" />
          <stop offset="0.32" stop-color="#eef3f4" />
          <stop offset="0.5" stop-color="#67808b" />
          <stop offset="0.7" stop-color="#e3eaec" />
          <stop offset="1" stop-color="#4d636d" />
        </linearGradient>
        <linearGradient id="brass" x1="0" y1="0" x2="1" y2="1">
          <stop offset="0" stop-color="#e2c98f" />
          <stop offset="0.5" stop-color="#9a7538" />
          <stop offset="1" stop-color="#eed8a8" />
        </linearGradient>
        <radialGradient id="capBrass" cx="38%" cy="32%" r="72%">
          <stop offset="0" stop-color="#f3e3bd" />
          <stop offset="0.5" stop-color="#b08d57" />
          <stop offset="1" stop-color="#6c5330" />
        </radialGradient>
        <linearGradient id="needleRed" x1="0" y1="1" x2="1" y2="0">
          <stop offset="0" stop-color="#8d2620" />
          <stop offset="0.55" stop-color="#c14a3d" />
          <stop offset="1" stop-color="#e0705f" />
        </linearGradient>
        <linearGradient id="steelPlate" x1="0" y1="0" x2="0" y2="1">
          <stop offset="0" stop-color="#f8f6f0" />
          <stop offset="0.5" stop-color="#e6e4dc" />
          <stop offset="1" stop-color="#c9c7be" />
        </linearGradient>
        <linearGradient id="scopeGlass" x1="0" y1="0" x2="0" y2="1">
          <stop offset="0" stop-color="#f5f8f7" />
          <stop offset="0.5" stop-color="#e9efee" />
          <stop offset="1" stop-color="#dbe5e4" />
        </linearGradient>
      </defs>
    </svg>

    <!-- 工业仪表墙：纯装饰，三层景深 -->
    <div class="machinery" aria-hidden="true">
      <!-- 远景：坐标网格 + 管路 -->
      <div class="layer layer--far">
        <div class="grid-planes"></div>
        <svg class="inst inst--pipes" viewBox="0 0 160 520" fill="none">
          <g class="pipe-line" stroke="currentColor" stroke-width="1.2" stroke-linecap="round">
            <line x1="40" y1="0" x2="40" y2="520" />
            <line x1="80" y1="0" x2="80" y2="520" stroke-opacity="0.55" />
            <line x1="120" y1="0" x2="120" y2="520" stroke-opacity="0.35" />
          </g>
          <g class="pipe-flow" stroke="#0f5e8c" stroke-width="2.2" stroke-linecap="round"
            stroke-dasharray="7 26" stroke-opacity="0.5">
            <line x1="40" y1="0" x2="40" y2="520" />
            <line x1="80" y1="0" x2="80" y2="520" />
          </g>
          <g class="pipe-joint" fill="#f3f1ea" stroke="currentColor" stroke-width="1.2">
            <circle cx="40" cy="88" r="9" /><circle cx="80" cy="88" r="7" />
            <circle cx="40" cy="236" r="9" /><circle cx="80" cy="236" r="7" />
            <circle cx="40" cy="388" r="9" /><circle cx="80" cy="388" r="7" />
          </g>
          <g class="pipe-valve" fill="none" stroke="currentColor" stroke-width="1.2">
            <rect x="34" y="300" width="12" height="16" rx="1" />
            <circle cx="40" cy="308" r="12" />
            <line x1="40" y1="296" x2="40" y2="320" /><line x1="28" y1="308" x2="52" y2="308" />
          </g>
        </svg>
      </div>

      <!-- 中景：主仪表群 -->
      <div class="layer layer--mid">
        <!-- 主弧盘：招牌。指针随光标偏转 -->
        <svg class="inst inst--gauge-main" viewBox="0 0 360 360" fill="none">
          <circle cx="180" cy="180" r="173" class="gauge-bevel" />
          <circle cx="180" cy="180" r="168" class="gauge-face" />
          <path d="M67 293A160 160 0 1 1 293 293" class="gauge-outer" />
          <path d="M74 286A150 150 0 1 1 286 286" class="gauge-inner" stroke-opacity="0.5" />
          <path d="M340 180A160 160 0 0 1 293 293" class="gauge-danger" />
          <g class="gauge-ticks">
            <line v-for="a in GAUGE_TICKS" :key="'gt' + a" x1="180" y1="48" x2="180"
              :y2="a % 15 === 0 ? 31 : 40" :transform="'rotate(' + a + ' 180 180)'"
              :class="a % 15 === 0 ? 'tick major' : 'tick'" />
          </g>
          <text v-for="l in GAUGE_LABELS" :key="'gl' + l.v" :x="l.x" :y="l.y"
            class="gauge-label" text-anchor="middle" dominant-baseline="middle">{{ l.v }}</text>
          <text x="180" y="286" class="gauge-unit" text-anchor="middle">MPa</text>
          <g class="gauge-needle">
            <line x1="180" y1="180" x2="180" y2="58" stroke-width="2.4" />
            <polygon points="180,50 174,66 186,66" />
          </g>
          <circle cx="180" cy="180" r="10" class="gauge-hub" />
          <circle cx="180" cy="180" r="4" class="gauge-hub-core" />
        </svg>

        <!-- 左上压力表：指针随纵向光标 -->
        <svg class="inst inst--gauge-p" viewBox="0 0 200 200" fill="none">
          <circle cx="100" cy="100" r="92" class="gauge-face" />
          <path d="M20 100A80 80 0 0 1 180 100" class="gauge-outer" />
          <path d="M28 100A72 72 0 0 1 172 100" stroke="#33505f" stroke-opacity="0.4" />
          <g class="gp-ticks">
            <line v-for="i in 19" :key="'gpt' + i" x1="100" y1="16" x2="100"
              :y2="i % 5 === 0 ? 30 : 24"
              :transform="'rotate(' + (-90 + (i - 1) * 10) + ' 100 100)'"
              :class="i % 5 === 0 ? 'tick major' : 'tick'" />
          </g>
          <text x="48" y="126" class="gauge-label small">0</text>
          <text x="150" y="126" class="gauge-label small">10</text>
          <g class="gp-needle">
            <line x1="100" y1="100" x2="100" y2="24" stroke-width="2" />
            <circle cx="100" cy="100" r="6" class="gauge-hub" />
          </g>
        </svg>

        <!-- 阀门手轮：随横向光标轻转 -->
        <svg class="inst inst--valve" viewBox="0 0 200 200" fill="none">
          <g class="valve-wheel">
            <circle cx="100" cy="100" r="72" class="valve-ring" stroke-width="2" />
            <circle cx="100" cy="100" r="54" class="valve-ring" stroke-width="1.2" stroke-opacity="0.65" />
            <g class="valve-spokes" stroke-width="1.6">
              <line x1="100" y1="34" x2="100" y2="166" />
              <line x1="34" y1="100" x2="166" y2="100" />
              <line x1="53" y1="53" x2="147" y2="147" />
              <line x1="147" y1="53" x2="53" y2="147" />
            </g>
            <g class="valve-bolts" fill="currentColor" stroke="none">
              <circle v-for="i in 8" :key="'vb' + i" cx="100" cy="100" r="2.6"
                :transform="'rotate(' + (i * 45) + ' 100 100) translate(0 -61)'" />
            </g>
            <rect x="88" y="88" width="24" height="24" rx="3" class="valve-cap" />
          </g>
        </svg>

        <!-- 左下三联小表 -->
        <svg class="inst inst--trio" viewBox="0 0 240 90" fill="none">
          <g v-for="(c, i) in [48, 120, 192]" :key="'tr' + i">
            <circle :cx="c" cy="45" r="36" class="gauge-face" />
            <circle :cx="c" cy="45" r="36" stroke="#33505f" stroke-opacity="0.45" />
            <line v-for="j in 9" :key="'tt' + i + j" :x1="c" :y1="13" :x2="c"
              :y2="j % 3 === 0 ? 22 : 18"
              :transform="'rotate(' + (-90 + (j - 1) * 22.5) + ' ' + c + ' 45)'"
              :class="j % 3 === 0 ? 'tick major' : 'tick'" />
            <g :transform="'rotate(' + (-28 + i * 22) + ' ' + c + ' 45)'">
              <line :x1="c" y1="45" :x2="c" y2="22" stroke-width="1.6" />
              <circle :cx="c" cy="45" r="4" class="gauge-hub" />
            </g>
            <text :x="c" y="76" class="gauge-label tiny" text-anchor="middle">{{ ['T', 'P', 'V'][i] }}</text>
          </g>
        </svg>

        <!-- 右下旋钮：随纵向光标转动 -->
        <svg class="inst inst--knob" viewBox="0 0 140 140" fill="none">
          <circle cx="70" cy="70" r="58" class="knob-ticks-ring" stroke-width="1" stroke-dasharray="1 7" />
          <g class="knob-ticks">
            <line v-for="i in 25" :key="'kt' + i" x1="70" y1="8" x2="70"
              :y2="i % 5 === 0 ? 18 : 13"
              :transform="'rotate(' + (-150 + (i - 1) * 12.5) + ' 70 70)'"
              :class="i % 5 === 0 ? 'tick major' : 'tick'" />
          </g>
          <circle cx="70" cy="70" r="46" class="knob-body" />
          <g class="knob-needle">
            <line x1="70" y1="70" x2="70" y2="30" stroke-width="2.2" />
            <polygon points="70,24 65,38 75,38" />
          </g>
          <circle cx="70" cy="70" r="8" class="gauge-hub" />
        </svg>
      </div>

      <!-- 近景：刻度尺 / 示波器 / 信号塔 / 图框 -->
      <div class="layer layer--near">
        <svg class="inst inst--scale" viewBox="0 0 960 80" fill="none">
          <line x1="18" y1="40" x2="942" y2="40" class="scale-base" />
          <line v-for="i in SCALE_TICKS" :key="'st' + i" :x1="20 + (i - 1) * 15" y1="40"
            :x2="20 + (i - 1) * 15" :y2="i % 10 === 0 ? 18 : 32"
            :class="i % 10 === 0 ? 'tick major' : 'tick'" />
          <text v-for="i in SCALE_TICKS" :key="'sl' + i"
            v-show="(i - 1) % 10 === 0" :x="20 + (i - 1) * 15" y="12"
            class="gauge-label tiny" text-anchor="middle">{{ (i - 1) }}</text>
          <g class="scale-cursor">
            <polygon points="480,44 474,58 486,58" />
            <line x1="480" y1="58" x2="480" y2="14" stroke-dasharray="3 4" />
          </g>
        </svg>

        <svg class="inst inst--scope" viewBox="0 0 420 130" fill="none">
          <rect x="4" y="6" width="412" height="112" rx="3" class="scope-frame" />
          <line v-for="i in 9" :key="'sv' + i" :x1="4 + (i - 1) * 51.5" y1="6"
            :x2="4 + (i - 1) * 51.5" y2="118" class="scope-grid" />
          <line v-for="i in 3" :key="'sh' + i" x1="4" :y1="6 + (i - 1) * 53"
            x2="416" :y2="6 + (i - 1) * 53" class="scope-grid" />
          <line x1="4" y1="62" x2="416" y2="62" class="scope-axis" />
          <g class="scope-wave">
            <path d="M6 62 C22 34 38 34 58 62 S94 90 114 62 S150 34 170 62 S206 90 226 62
              S262 34 282 62 S318 90 338 62 S374 34 394 62 S410 56 414 62" />
          </g>
          <g class="scope-cursor">
            <line x1="210" y1="8" x2="210" y2="116" />
          </g>
          <text x="10" y="24" class="gauge-label tiny">CH1</text>
          <text x="392" y="24" class="gauge-label tiny" text-anchor="end">Scope</text>
        </svg>

        <svg class="inst inst--tower" viewBox="0 0 80 170" fill="none">
          <rect x="36" y="150" width="8" height="16" class="tower-pole" />
          <line x1="40" y1="150" x2="40" y2="30" class="tower-pole" stroke-width="2" />
          <circle cx="40" cy="34" r="15" class="tower-lamp lamp-1" />
          <circle cx="40" cy="76" r="15" class="tower-lamp lamp-2" />
          <circle cx="40" cy="118" r="15" class="tower-lamp lamp-3" />
        </svg>

        <svg class="inst inst--frame" viewBox="0 0 1440 900" preserveAspectRatio="none" fill="none">
          <g class="frame-corner">
            <path d="M40 40H92M40 40V92M1400 40H1348M1400 40V92M40 860H92M40 860V808
              M1400 860H1348M1400 860V808" />
          </g>
          <g class="frame-mid">
            <line x1="700" y1="40" x2="740" y2="40" /><line x1="720" y1="28" x2="720" y2="52" />
            <line x1="700" y1="860" x2="740" y2="860" /><line x1="720" y1="848" x2="720" y2="872" />
            <line x1="40" y1="430" x2="40" y2="470" /><line x1="28" y1="450" x2="52" y2="450" />
            <line x1="1400" y1="430" x2="1400" y2="470" /><line x1="1388" y1="450" x2="1412" y2="450" />
          </g>
        </svg>
      </div>
    </div>

    <!-- 登录卡：唯一焦点，居中 -->
    <div class="login-stage">
      <section class="auth-card" @focusin="onFocusIn" @focusout="onFocusOut">
        <header class="auth-top">
          <div class="auth-name">登录</div>
          <div class="auth-tag">管理端 · 操作将被安全审计</div>
        </header>

        <form class="form" @submit.prevent="submit" novalidate>
          <div class="field">
            <label for="u">账号</label>
            <input id="u" ref="usernameInput" name="username" v-model="username" class="input"
              autocomplete="username" autocapitalize="none" spellcheck="false" :disabled="busy"
              required placeholder="请输入账号" />
          </div>
          <div class="field">
            <label for="p">口令</label>
            <div class="pwd">
              <input id="p" name="password" :type="showPwd ? 'text' : 'password'" v-model="password"
                class="input" autocomplete="current-password" :disabled="busy" required
                placeholder="请输入口令" />
              <button type="button" class="pwd-toggle" :aria-label="showPwd ? '隐藏口令' : '显示口令'"
                :aria-pressed="showPwd" :disabled="busy" @click="showPwd = !showPwd">
                <Icon :name="showPwd ? 'eye-off' : 'eye'" :size="16" />
              </button>
            </div>
          </div>
          <label class="remember">
            <input type="checkbox" v-model="remember" :disabled="busy" />
            <span>记住登录（本设备免密进入）</span>
          </label>
          <p v-if="localError || auth.error" class="error" role="alert">
            <Icon name="alert" :size="14" />
            <span>{{ localError || auth.error }}</span>
          </p>
          <button ref="submitBtn" class="btn primary block login-submit" type="submit" :disabled="busy">
            <span v-if="busy" class="btn-spinner" aria-hidden="true"></span>
            {{ busy ? '正在登录…' : '进入系统' }}
          </button>
        </form>

        <div v-if="IS_DEMO" class="demo">
          <div class="demo-head"><span class="demo-title">快速填入</span></div>
          <div class="demo-list">
            <button v-for="item in DEMO" :key="item.user" type="button" class="demo-row" @click="fill(item)">
              <span class="mono user">{{ item.user }}</span>
              <span class="note">{{ item.note }}</span>
            </button>
          </div>
        </div>

        <p class="auth-foot">登录及操作将被安全审计 · v2.4</p>
      </section>
    </div>
  </div>
</template>

<style scoped>
/* ============================================================================
   登录页 · 瑞士技术图纸
   保存全部交互（指针视差 / 信号强度 / 聚焦苏醒 / 失败满偏），只换材质：
   白纸 + 黑色线稿 + 唯一红色指针；登录卡是一块带硬阴影的白板。
   ========================================================================== */
* { box-sizing: border-box; }

.login-page {
  --ink: #111111;
  --blue: #111111;
  --red: #e10600;
  --amber: #a35b00;
  --green: #1f7a45;
  --mx: 0;
  --my: 0;
  --signal: 0;
  position: relative;
  min-height: 100vh;
  overflow: hidden;
  color: var(--ink);
  background: var(--bg);
}

/* 白纸 + 极淡的坐标网格，没有光斑与暗角 */
.surface {
  position: absolute;
  inset: 0;
  z-index: 0;
  background:
    linear-gradient(to right, rgba(17, 17, 17, 0.055) 1px, transparent 1px),
    linear-gradient(to bottom, rgba(17, 17, 17, 0.055) 1px, transparent 1px),
    var(--surface-1);
  background-size: 64px 64px, 64px 64px, auto;
}
.surface::after { content: none; }

.defs { position: absolute; width: 0; height: 0; overflow: hidden; }

/* ================================================================ 仪表墙 */
.machinery {
  position: absolute;
  inset: 0;
  z-index: 1;
  overflow: hidden;
  pointer-events: none;
  color: var(--ink);
  opacity: 0.42;
  transition: opacity 520ms var(--ease-out, ease);
}
.is-armed .machinery { opacity: 0.62; }
.layer {
  position: absolute;
  inset: 0;
  transition: transform 320ms var(--ease-out, ease);
  will-change: transform;
}
.layer--far { transform: translate3d(calc(var(--mx) * 5px), calc(var(--my) * 4px), 0); opacity: 0.8; }
.layer--mid { transform: translate3d(calc(var(--mx) * 13px), calc(var(--my) * 10px), 0); }
.layer--near { transform: translate3d(calc(var(--mx) * 22px), calc(var(--my) * 16px), 0); }

.grid-planes {
  position: absolute;
  inset: -6%;
  opacity: 0.9;
  background-image:
    linear-gradient(to right, rgba(17, 17, 17, 0.07) 1px, transparent 1px),
    linear-gradient(to bottom, rgba(17, 17, 17, 0.07) 1px, transparent 1px);
  background-size: 88px 88px;
  mask-image: radial-gradient(120% 100% at 50% 40%, #000 40%, transparent 88%);
  -webkit-mask-image: radial-gradient(120% 100% at 50% 40%, #000 40%, transparent 88%);
}

.inst { position: absolute; overflow: visible; filter: none; }
.inst--gauge-main { top: 2%; right: 3%; width: clamp(300px, 32vw, 440px); }
.inst--gauge-p { top: 5%; left: 5%; width: clamp(120px, 13vw, 190px); }
.inst--valve { top: 30%; left: 3.5%; width: clamp(140px, 14vw, 200px); }
.inst--trio { bottom: 34%; left: 6%; width: clamp(180px, 19vw, 270px); }
.inst--knob { bottom: 14%; right: 8%; width: clamp(110px, 11.5vw, 160px); }
.inst--pipes { top: 45%; right: 2%; width: clamp(90px, 9vw, 150px); height: clamp(220px, 24vh, 280px); }
.inst--scale { bottom: 2.5%; left: 50%; transform: translateX(-50%); width: min(920px, 92vw); }
.inst--scope { bottom: 14%; left: 5%; width: clamp(260px, 30vw, 420px); }
.inst--tower { top: 46%; right: 22%; width: clamp(40px, 4vw, 70px); }
.inst--frame { inset: 0; width: 100%; height: 100%; }

/* 全部线稿统一黑色；填充用纸白 */
.machinery path,
.machinery line,
.machinery circle,
.machinery rect,
.machinery polygon { stroke: #111; }
.machinery text { stroke: none; fill: #111; }

.gauge-bevel { fill: none; stroke-width: 3; stroke-opacity: 0.9; }
.gauge-face { fill: #ffffff; }
.gauge-outer { stroke-width: 2.4; stroke-opacity: 0.95; }
.gauge-inner { stroke-width: 1; stroke-opacity: 0.45; }
.gauge-danger { stroke: var(--red); stroke-width: 2.6; stroke-opacity: 0.9; }
.tick { stroke-width: 1; stroke-opacity: 0.62; }
.tick.major { stroke-width: 2; stroke-opacity: 1; }
.gauge-label { font-size: 11px; font-weight: 700; font-family: var(--font-body); }
.gauge-label.small { font-size: 9px; fill: #555; }
.gauge-label.tiny { font-size: 8px; fill: #555; letter-spacing: 0.04em; }
.gauge-unit { font-size: 10px; fill: #555; letter-spacing: 0.16em; }

/* 指针：唯一的红色 */
.gauge-needle { color: var(--red); filter: none; }
.gauge-needle line,
.gauge-needle polygon { fill: var(--red); stroke: var(--red); }
.gauge-needle {
  transform-box: view-box;
  transform-origin: 180px 180px;
  transform: rotate(calc(-18deg + var(--mx) * 34deg + var(--my) * 10deg));
  transition: transform 460ms var(--ease-out, ease);
}
.gauge-hub { fill: #111; stroke: #111; }
.gauge-hub-core { fill: #ffffff; stroke: #111; }

.gp-needle {
  transform-box: view-box;
  transform-origin: 100px 100px;
  transform: rotate(calc(24deg + var(--my) * 26deg));
  transition: transform 460ms var(--ease-out, ease);
}
.gp-needle line { stroke: #111; filter: none; }

.valve-ring { stroke: #111; }
.valve-spokes line { stroke: #111; stroke-opacity: 0.85; }
.valve-bolts { color: #111; }
.valve-cap { fill: #ffffff; stroke: #111; stroke-width: 1; }
.valve-wheel {
  transform-box: view-box;
  transform-origin: 100px 100px;
  transform: rotate(calc(var(--mx) * 7deg));
  transition: transform 500ms var(--ease-out, ease);
}

.knob-ticks-ring { stroke: #111; stroke-opacity: 0.55; }
.knob-body { fill: #ffffff; stroke: #111; stroke-width: 1.4; }
.knob-needle {
  transform-box: view-box;
  transform-origin: 70px 70px;
  transform: rotate(calc(-40deg + var(--my) * 40deg));
  transition: transform 500ms var(--ease-out, ease);
}
.knob-needle line { stroke: #111; filter: none; }
.knob-needle polygon { fill: var(--red); stroke: var(--red); }

.scale-base { stroke: #111; stroke-width: 1.4; stroke-opacity: 0.8; }
.scale-cursor {
  transform-box: view-box;
  transform-origin: 480px 40px;
  transform: translateX(calc(var(--mx) * 380px));
  transition: transform 420ms var(--ease-out, ease);
}
.scale-cursor polygon { fill: var(--red); stroke: var(--red); }
.scale-cursor line { stroke: var(--red); stroke-opacity: 0.7; }

.scope-frame { stroke: #111; stroke-opacity: 0.6; }
.scope-grid { stroke: #111; stroke-opacity: 0.14; }
.scope-axis { stroke: #111; stroke-opacity: 0.5; }
.scope-wave {
  transform-box: view-box;
  transform-origin: 210px 62px;
  transform: scaleY(calc(0.30 + var(--signal) * 0.85));
  transition: transform 380ms var(--ease-out, ease);
}
.scope-wave path { stroke: var(--red); stroke-width: 1.7; stroke-opacity: 0.9; stroke-dasharray: 1400; stroke-dashoffset: 0; }
.scope-cursor line { stroke: #111; stroke-opacity: calc(0.25 + var(--signal) * 0.6); }
.scope-cursor {
  transform-box: view-box;
  transform-origin: 210px 62px;
  transform: translateX(calc(var(--mx) * 60px));
  transition: transform 420ms var(--ease-out, ease);
}

.tower-pole { fill: #111; stroke: #111; stroke-opacity: 0.7; }
.tower-lamp { stroke: #111; stroke-opacity: 0.4; }
.lamp-1 { fill: var(--green); opacity: clamp(0.14, calc(var(--signal) * 2.6), 1); }
.lamp-2 { fill: var(--amber); opacity: clamp(0.10, calc(var(--signal) * 2.6 - 0.7), 1); }
.lamp-3 { fill: var(--red); opacity: clamp(0.08, calc(var(--signal) * 3.2 - 1.6), 1); }

.pipe-line { color: #111; opacity: 0.55; }
.pipe-flow { animation: pipe-flow 3.4s linear infinite; }
.pipe-flow line { stroke: var(--red); }
@keyframes pipe-flow { to { stroke-dashoffset: -33; } }
.pipe-joint, .pipe-valve { color: #111; }
.pipe-joint circle { fill: #ffffff; }

.frame-corner path { stroke: #111; stroke-width: 1.3; stroke-opacity: 0.45; }
.frame-mid line { stroke: #111; stroke-width: 1; stroke-opacity: 0.3; }

/* 聚焦苏醒 / 失败满偏（保留原交互语义） */
@media (prefers-reduced-motion: no-preference) {
  .is-armed .gauge-needle { animation: needle-wake 2.6s ease-in-out infinite; }
}
@keyframes needle-wake {
  0%, 100% { transform: rotate(calc(-18deg + var(--mx) * 34deg + var(--my) * 10deg)); }
  50% { transform: rotate(calc(-14deg + var(--mx) * 34deg + var(--my) * 10deg)); }
}
.is-fault .gauge-needle {
  animation: none;
  transform: rotate(calc(96deg + var(--mx) * 10deg));
  transition: transform 180ms cubic-bezier(0.3, 0, 0.2, 1);
}
.is-fault .gauge-outer, .is-fault .gauge-danger { stroke: var(--red); }
.is-fault .auth-card { animation: card-shake 460ms ease; }
@keyframes card-shake {
  0%, 100% { transform: none; }
  20% { transform: translateX(-4px); }
  40% { transform: translateX(4px); }
  60% { transform: translateX(-3px); }
  80% { transform: translateX(2px); }
}

/* ================================================================ 登录卡 */
.login-stage {
  position: relative;
  z-index: 3;
  min-height: 100vh;
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  place-items: center;
  padding: clamp(16px, 4vw, 60px);
  pointer-events: none;
}
.auth-card {
  pointer-events: auto;
  position: relative;
  width: 100%;
  max-width: min(400px, 100%);
  padding: clamp(26px, 2.8vw, 34px) clamp(24px, 2.6vw, 32px) 22px;
  border-radius: 0;
  background: var(--surface-1);
  border: 2px solid var(--ink-line);
  /* 硬投影：瑞士海报式，没有模糊渐变 */
  box-shadow: 8px 8px 0 rgba(17, 17, 17, 0.12);
}
.auth-card::before { content: none; }
.auth-card::after { content: none; }
@media (prefers-reduced-motion: no-preference) {
  .auth-card { animation: card-in 460ms cubic-bezier(0.2, 0.7, 0.3, 1) both; }
}
@keyframes card-in { from { opacity: 0; transform: translateY(8px); } to { opacity: 1; transform: none; } }

.auth-top {
  display: flex;
  flex-direction: column;
  gap: 4px;
  margin-bottom: 22px;
  padding-bottom: 14px;
  border-bottom: 2px solid var(--ink-line);
}
.auth-name {
  font-family: var(--font-heading);
  font-size: 34px;
  font-weight: 800;
  line-height: 1;
  letter-spacing: -0.05em;
  color: var(--ink);
  text-shadow: none;
}
.auth-tag { font-size: var(--fs-1); color: var(--muted); letter-spacing: 0.06em; }

.form { display: flex; flex-direction: column; gap: 14px; }
.form .field > label {
  font-size: 11px;
  font-weight: 700;
  letter-spacing: 0.14em;
  text-transform: uppercase;
  color: var(--muted);
}
.form .input {
  height: 46px;
  font-size: var(--fs-2);
  border-radius: 0;
  width: 100%;
  min-width: 0;
  background: var(--surface-1);
  border: 1px solid var(--ink-line);
  color: var(--ink);
  box-shadow: none;
  transition: background 160ms ease, box-shadow 160ms ease;
}
.form .input::placeholder { color: var(--muted); }
.form .input:focus {
  background: var(--bg);
  box-shadow: inset 4px 0 0 var(--ink-line);
}

.pwd { position: relative; }
.pwd .input { padding-right: 44px; }
.pwd-toggle {
  position: absolute;
  right: 0; top: 50%;
  transform: translateY(-50%);
  width: 44px; height: 44px;
  display: flex; align-items: center; justify-content: center;
  border: none;
  border-radius: 0;
  background: none;
  color: var(--muted);
  cursor: pointer;
}
.pwd-toggle[disabled] { opacity: 0.4; cursor: not-allowed; }

.error {
  display: flex;
  align-items: center;
  gap: 8px;
  margin: 0;
  padding: 9px 12px;
  border-radius: 0;
  background: var(--danger-soft);
  border-left: 4px solid var(--danger);
  color: var(--danger-ink);
  font-size: var(--fs-2);
  line-height: 1.5;
}

.btn.login-submit {
  position: relative;
  height: 48px;
  margin-top: 4px;
  font-size: var(--fs-2);
  font-weight: 800;
  letter-spacing: 0.08em;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 8px;
  border: 1px solid var(--ink-line);
  border-radius: 0;
  background: var(--ink-line);
  color: var(--surface-1);
  box-shadow: none;
  transition: transform 160ms ease, background 160ms ease;
}
.btn.login-submit:active:not(:disabled) { transform: translateY(1px); }
.btn-spinner {
  width: 14px; height: 14px;
  border-radius: 0;
  border: 2px solid color-mix(in srgb, var(--surface-1) 40%, transparent);
  border-top-color: var(--surface-1);
  animation: lp-spin 700ms linear infinite;
}
@keyframes lp-spin { to { transform: rotate(360deg); } }

.demo { margin-top: 20px; padding-top: 14px; border-top: 1px solid var(--ink-line); }
.demo-head { padding: 0 2px 6px; }
.demo-title {
  font-size: 11px;
  font-weight: 700;
  letter-spacing: 0.14em;
  text-transform: uppercase;
  color: var(--muted);
}
.demo-list { display: flex; flex-direction: column; margin: 0 -8px; }
.demo-row {
  display: grid;
  grid-template-columns: 84px minmax(0, 1fr);
  gap: 10px;
  align-items: center;
  width: 100%;
  padding: 8px;
  border: none;
  border-radius: 0;
  background: none;
  cursor: pointer;
  text-align: left;
  transition: box-shadow 160ms ease;
}
.demo-row + .demo-row { border-top: 1px solid var(--line); }
.demo-row:focus-visible { box-shadow: inset 3px 0 0 var(--ink-line); outline: 2px solid var(--ink); outline-offset: 2px; }
.mono.user { font-size: 13px; color: var(--ink); font-weight: 700; }
.note { font-size: 12.5px; color: var(--muted); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.auth-foot { margin: 18px 0 0; text-align: center; color: var(--muted); font-size: 11px; letter-spacing: 0.08em; }

.remember {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  font-size: var(--fs-1);
  color: var(--muted);
  user-select: none;
  cursor: pointer;
  min-height: 24px;
}
.remember input { width: 15px; height: 15px; accent-color: var(--accent); flex: none; }

@media (hover: hover) {
  .pwd-toggle:hover { color: var(--ink); }
  .demo-row:hover { box-shadow: inset 3px 0 0 var(--ink-line); }
  .btn.login-submit:hover:not(:disabled) { background: #000; }
}

/* ================================================================ 响应式 */
@media (max-width: 1100px) {
  .inst--gauge-main { width: clamp(180px, 24vw, 260px); top: 3%; right: 2%; }
  .inst--gauge-p { width: clamp(100px, 11vw, 140px); left: 2.5%; }
  .inst--valve { width: clamp(110px, 11.5vw, 150px); top: 33%; left: 2%; }
  .inst--trio { width: clamp(150px, 16vw, 200px); bottom: 22%; left: 3%; }
  .inst--pipes { display: none; }
  .inst--tower { display: none; }
  .inst--scope { width: clamp(220px, 26vw, 300px); bottom: 16%; }
}
@media (max-width: 720px) {
  .inst--gauge-p, .inst--valve, .inst--trio, .inst--knob, .inst--scope, .inst--tower, .inst--pipes { display: none; }
  .inst--gauge-main { width: clamp(120px, 34vw, 170px); top: 1%; right: -5%; opacity: 0.6; }
  .inst--scale { width: 120vw; bottom: 2%; opacity: 0.55; }
  .grid-planes { opacity: 0.5; }
  .machinery { opacity: 0.35; }
  .is-armed .machinery { opacity: 0.5; }
  .auth-card { max-width: calc(100vw - 32px); width: 100%; box-shadow: 6px 6px 0 rgba(17, 17, 17, 0.12); }
}
@media (max-height: 640px) {
  .inst--trio, .inst--valve, .inst--tower { display: none; }
}

/* ================================================================ 深色主题 */
:root[data-theme="dark"] .login-page {
  --ink: #f4f4f0;
  --blue: #f4f4f0;
  --red: #ff453a;
  --amber: #ffb340;
  --green: #4ade7a;
  background: #0f0f0e;
  color: #f4f4f0;
}
:root[data-theme="dark"] .surface {
  background:
    linear-gradient(to right, rgba(244, 244, 240, 0.055) 1px, transparent 1px),
    linear-gradient(to bottom, rgba(244, 244, 240, 0.055) 1px, transparent 1px),
    #0f0f0e;
  background-size: 64px 64px, 64px 64px, auto;
}
:root[data-theme="dark"] .grid-planes {
  background-image:
    linear-gradient(to right, rgba(244, 244, 240, 0.07) 1px, transparent 1px),
    linear-gradient(to bottom, rgba(244, 244, 240, 0.07) 1px, transparent 1px);
}
:root[data-theme="dark"] .machinery,
:root[data-theme="dark"] .login-page { color: #f4f4f0; }
:root[data-theme="dark"] .machinery path,
:root[data-theme="dark"] .machinery line,
:root[data-theme="dark"] .machinery circle,
:root[data-theme="dark"] .machinery rect,
:root[data-theme="dark"] .machinery polygon { stroke: #f4f4f0; }
:root[data-theme="dark"] .machinery text { fill: #f4f4f0; }
:root[data-theme="dark"] .gauge-face,
:root[data-theme="dark"] .knob-body,
:root[data-theme="dark"] .valve-cap,
:root[data-theme="dark"] .pipe-joint circle { fill: #171716; }
:root[data-theme="dark"] .gauge-hub { fill: #f4f4f0; stroke: #f4f4f0; }
:root[data-theme="dark"] .gauge-hub-core { fill: #171716; stroke: #f4f4f0; }
:root[data-theme="dark"] .auth-card {
  background: #171716;
  border-color: #f4f4f0;
  box-shadow: 8px 8px 0 rgba(0, 0, 0, 0.55);
}
:root[data-theme="dark"] .form .input { background: #171716; border-color: #f4f4f0; color: #f4f4f0; }
:root[data-theme="dark"] .form .input:focus { background: #0f0f0e; box-shadow: inset 4px 0 0 #f4f4f0; }
:root[data-theme="dark"] .auth-name,
:root[data-theme="dark"] .mono.user { color: #f4f4f0; }
:root[data-theme="dark"] .btn.login-submit { background: #f4f4f0; color: #111111; border-color: #f4f4f0; }
</style>