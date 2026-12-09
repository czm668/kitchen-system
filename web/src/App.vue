<script setup>
/**
 * 应用外壳：侧栏 + 顶栏 + 路由 + 会话。
 *
 * ## 为什么自己写 hash 路由（不引 vue-router）
 *
 * 8 个扁平页面、无嵌套、无路由守卫需求（只有一个「未登录就显示登录页」的判断）。
 * `vue-router` 会带来 30KB 和一个 `RouterView` 概念层，而这里 20 行就能覆盖。
 * 用 hash 而不是 history 模式还有个实际好处：**不需要服务端配 fallback**，
 * 双击 `dist/index.html` 用 `file://` 打开也能用（现场兜底演示很有用）。
 *
 * ## 为什么顶栏要显示服务器时间而不是本地时间
 *
 * 后厨的判据全部基于服务端时钟（档位切换、超时、留档 48 小时）。操作员看到
 * 的时间和设备判事的时间不一致时，「明明过了半小时为什么还没超时」就成了
 * 无法解释的问题。所以顶栏显示的是 `overview.server_time`，与设备同源。
 */
import { computed, defineAsyncComponent, h, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import Icon from './components/Icon.vue'
import CredibilityDot from './components/CredibilityDot.vue'
import DegradeBanner from './components/DegradeBanner.vue'
import ToastHost from './components/ToastHost.vue'
import OnboardingGuide from './components/OnboardingGuide.vue'
import ViewLoading from './components/ViewLoading.vue'
import ViewError from './components/ViewError.vue'
import LoginView from './views/LoginView.vue'
// 总览是登录后的落地页，**保持静态引入**：把它也做成异步，等于让首屏多等
// 一次「下载页面自身」的往返，而它本来就要立刻渲染。
import KpiView from './views/KpiView.vue'
import { auth, bootstrap, can, login, logout, whoami } from './stores/auth'
import { live, startLive, stopLive, connectionText, trippedGuards, injecting, lastInject } from './stores/live'
import { fmtInt } from './utils/format'
import { confirmDirtyLeave, hasDirtyDraft } from './utils/dirtyDraft'
import { applyThemeAttr } from './utils/theme'
import { HOTKEY_LIST, installHotkeys } from './composables/useHotkeys'

/**
 * 路由表。`group` 只影响侧栏归组，不参与路由匹配。
 *
 * ## 为什么要分组
 *
 * 12 项平铺时，操作员的扫读方式是「从上往下找」，每找一个功能都要过一遍全表；
 * 分成 4 组后变成「先定组、再找项」，平均扫读距离从 6 项降到 3 项。分组依据
 * 是**使用场景**而不是系统模块：现场监控的放第一组（最高频），一天几次的放
 * 第二组，合规留档的放第三组，配置类放最后（低频且含危险操作）。
 *
 * `risk: true` 的项在侧栏带一枚小圆点——把「能停掉灶台的东西」和「看数据的
 * 页面」在入口处就分开，不靠用户记住哪个页面有阀门。
 */
const ROUTES = [
  { key: 'kpi', path: '#/kpi', label: '总览', icon: 'chart', view: KpiView, group: '运行监控',
    desc: '保护状态 · 关键读数 · 实时事件' },
  { key: 'stations', path: '#/stations', label: '工位看板', icon: 'gantt', load: () => import('./views/StationsView.vue'), group: '运行监控',
    desc: '各工位任务与占用情况' },
  { key: 'environment', path: '#/environment', label: '环境与设备', icon: 'env', load: () => import('./views/EnvironmentView.vue'), group: '运行监控',
    desc: '温湿度 · 燃气 · 排烟 · 消毒' },
  { key: 'vision', path: '#/vision', label: '视觉监控', icon: 'eye', load: () => import('./views/VisionView.vue'), group: '运行监控',
    desc: '摄像头画面 · 人数 · 违规 · 遮挡' },

  { key: 'orders', path: '#/orders', label: '订单与调度', icon: 'orders', load: () => import('./views/OrdersView.vue'), group: '业务执行',
    desc: '下单 · 派单 · 出餐全流程' },
  { key: 'recipes', path: '#/recipes', label: '配方与工艺', icon: 'recipe', load: () => import('./views/RecipesView.vue'), group: '业务执行',
    desc: '菜品配方与工艺参数' },
  { key: 'tickets', path: '#/tickets', label: '工单中心', icon: 'ticket', load: () => import('./views/TicketsView.vue'), group: '业务执行',
    desc: '告警工单的开单与处置' },

  { key: 'compliance', path: '#/compliance', label: '批次与资质', icon: 'shield', load: () => import('./views/ComplianceView.vue'), group: '食安合规',
    desc: '批次追溯 · 留样 · 资质证照' },
  { key: 'credential', path: '#/credential', label: '合规凭证', icon: 'file', load: () => import('./views/ComplianceCredentialView.vue'), group: '食安合规',
    desc: '每日检查表 · 合规日报 · 导出' },

  { key: 'finance', path: '#/finance', label: '经营账本', icon: 'chart', load: () => import('./views/FinanceView.vue'), group: '经营与配置',
    desc: '营收 · 成本 · 毛利' },
  { key: 'guest', path: '#/guest', label: '客诉与画像', icon: 'chat', load: () => import('./views/GuestView.vue'), group: '经营与配置',
    desc: '客诉归因与常客画像' },
  { key: 'ai', path: '#/ai', label: '多融合 AI', icon: 'spark', load: () => import('./views/AiView.vue'), group: '经营与配置',
    desc: '降级链路与模型调用审计' },
  { key: 'control', path: '#/control', label: '远程控制与参数', icon: 'sliders', load: () => import('./views/ControlView.vue'),
    group: '经营与配置', risk: true, desc: '阀门 · 风机 · 消毒 · 演示加速' },
]

/** 侧栏分组：按 ROUTES 里出现的顺序去重，避免再维护一份清单。 */
const NAV_GROUPS = ROUTES.reduce((acc, item) => {
  const last = acc[acc.length - 1]
  if (last && last.name === item.group) last.items.push(item)
  else acc.push({ name: item.group, items: [item] })
  return acc
}, [])

const DEFAULT_ROUTE = ROUTES[0]
// 路由路径不含 query；页内页签深链（?tab=…）只进 URL 不进匹配（见 onHashChange）。
const activePath = ref((window.location.hash || DEFAULT_ROUTE.path).split('?')[0])
const booting = ref(true)

/**
 * 契约 §7.5-6：主题按视口记忆。≤1023px（平板/手机）与 ≥1024px（桌面）分开存，
 * 避免在大屏切深色后手机端也跟着变。旧 key `kitchen.theme` 作为首次迁移兜底。
 */
const themeKey = () => (window.matchMedia('(max-width: 1023px)').matches
  ? 'kitchen.theme.m' : 'kitchen.theme.d')
function readTheme() {
  return localStorage.getItem(themeKey())
    || localStorage.getItem('kitchen.theme')
    || 'light'
}
const theme = ref(readTheme())
const nowTick = ref(Date.now())

/** 契约 §4.1：<768 取消侧栏图标栏，改底部 3 项 Tab + 更多抽屉。 */
const mqNarrow = window.matchMedia('(max-width: 767px)')
const isNarrow = ref(mqNarrow.matches)
const drawerOpen = ref(false)
const userMenuOpen = ref(false)
function onNarrowChange(e) {
  isNarrow.value = e.matches
  if (!e.matches) { drawerOpen.value = false; userMenuOpen.value = false }
}
/**
 * 顶栏全局可信度词（契约 §7.5-5：顶栏收敛为 **1 个**词，删除原有分散 tag）。
 * 演示加速 / 模拟注入 / 通道状态都折叠进这一个词：数据是否可信只需看这一处。
 */
const credibilityState = computed(() => {
  if (injecting.value) return 'simulated'
  if (live.connection === 'offline' || live.connection === 'closed' || live.connection === 'idle') return 'offline'
  if (live.connection === 'polling' || live.connection === 'reconnecting') return 'delayed'
  return 'live'
})
const credibilityWord = computed(() => ({
  live: '数据实时', delayed: '数据延迟', offline: '数据离线', simulated: '模拟信号',
}[credibilityState.value]))
const credibilityHint = computed(() => {
  const parts = [credibilityWord.value]
  if (live.overview?.time_scale > 1) parts.push(`演示加速 ×${live.overview.time_scale}`)
  if (injecting.value) parts.push(`控制页注入演示信号${lastInject?.by ? `（${lastInject.by}）` : ''}`)
  return parts.join(' · ')
})
/** 「更多」是否命中：当前路由不在底部三项（总览/工单）内 */
const moreActive = computed(() => !['kpi', 'tickets'].includes(active.value.key))
function overlayGo(path) { drawerOpen.value = false; userMenuOpen.value = false; go(path) }

const active = computed(
  () => ROUTES.find((item) => item.path === activePath.value) || DEFAULT_ROUTE,
)

/**
 * 页面组件缓存表：**每个 key 只创建一次** `defineAsyncComponent`。
 *
 * 如果在 computed 里现造一个异步组件，每次重渲染都会拿到新对象，Vue 会当成
 * 不同组件整块卸载重挂——表现就是「切一下主题，页面数据也跟着重拉一遍」。
 */
const asyncViews = new Map()

function asyncView(item) {
  if (item.view) return item.view        // 总览是静态引入的，直接用
  if (!asyncViews.has(item.key)) {
    asyncViews.set(item.key, defineAsyncComponent({
      loader: item.load,
      loadingComponent: ViewLoading,
      errorComponent: ViewError,
      // 120ms 内到货就不闪骨架：本地/内网通常在这个量级以内
      delay: 120,
      timeout: 20000,
      onError(err, retry, fail, attempts) {
        // 现场 wifi 抖一下很常见，前三次自动重试，之后才交给错误兜底
        if (attempts <= 3) retry()
        else fail()
      },
    }))
  }
  return asyncViews.get(item.key)
}

const notFound = computed(() => !ROUTES.some((item) => item.path === activePath.value))
const activeView = computed(() => notFound.value ? {
  render: () => h('section', { class: 'panel not-found', role: 'alert' }, [
    h('h1', '页面未找到'),
    h('p', '当前地址不在系统路由表中。'),
    h('button', { class: 'btn primary', type: 'button', onClick: () => go(DEFAULT_ROUTE.path) }, '返回总览'),
  ]),
} : asyncView(active.value))

/** 悬停/聚焦即预取：鼠标移到菜单上就开始下载，点下去时通常已经到货 */
function prefetch(item) {
  if (item.load) item.load().catch(() => {})
}

/**
 * 跳转链接的落点处理。
 *
 * 不去改 URL：这个应用的 hash 就是路由，跳转链接一旦把 hash 改成 `#main`，
 * 用户再刷新就回不到原来的页面了。所以自己接管焦点，让地址栏保持 `#/finance`。
 * `href="#main"` 仍然保留——禁用 JS 或中键打开时它是有效的页内锚点。
 */
function focusMain(event) {
  event.preventDefault()
  const main = document.getElementById('main')
  if (main) main.focus({ preventScroll: false })
}

const me = computed(() => whoami())
const signedIn = computed(() => !!auth.session)

/**
 * 标签页标题跟着路由走。
 *
 * 不这么做的话，同时开三个标签页（现场很常见：总览 / 订单 / 凭证）在标签栏上
 * 是三个一模一样的长标题，靠点进去才能分辨。顺带让浏览器历史记录里也带着
 * 页面名——用后退键时至少知道回到的是哪一页。
 *
 * 退出登录后要把标题改回「登录」：否则页面上已经是登录框，标签页还写着
 * 「经营账本」，演示时最容易被评委指出来。
 */
watch([active, signedIn, notFound], ([item, signed, missing]) => {
  document.title = missing
    ? '页面未找到 · 后厨智能调度与食安合规管理系统'
    : signed
    ? `${item.label} · 后厨智能调度与食安合规管理系统`
    : '登录 · 后厨智能调度与食安合规管理系统'
}, { immediate: true })

/** 顶栏时间：优先用服务端时间（与设备判据同源），没连上时退本地时间。 */
const clockText = computed(() => {
  const server = live.overview?.server_time
  if (server) {
    const date = new Date(server)
    if (!Number.isNaN(date.getTime())) {
      // 服务端时间只精确到秒，用本地流逝补足秒内的跳动
      const drift = Math.floor((nowTick.value - live.lastUpdate) / 1000)
      const shifted = new Date(date.getTime() + drift * 1000)
      return shifted.toTimeString().slice(0, 8)
    }
  }
  return new Date(nowTick.value).toTimeString().slice(0, 8)
})
/* 冒号拆成独立节点做 1Hz 呼吸：读数「活着」的最低成本表达，纯 opacity。
   读屏器走外层 aria-label，内部节点 aria-hidden，不受动画影响。 */
const clockParts = computed(() => clockText.value.split(':'))

const guardText = computed(() => {
  const list = trippedGuards.value
  if (!list.length) return ''
  const names = { 'guard:gas_surge': '燃气突变', 'guard:thermal_fan': '超温',
    'guard:flame_unattended': '长时无人' }
  return list.map((key) => names[key] || key).join(' / ')
})

function go(path) {
  if (window.location.hash === path || !confirmDirtyLeave()) return
  window.location.hash = path
}

/* T23 固定快捷键：g+k/t/e/c、/、Esc、?。不做命令面板。 */
const hotkeyHelpOpen = ref(false)
const onboardOpen = ref(false)
function closeOnboard() {
  onboardOpen.value = false
  try { localStorage.setItem('kitchen.onboarded', '1') } catch { /* 隐私模式忽略 */ }
}
function goFromOnboard(path) {
  go(path)
  closeOnboard()
}
function focusSearch() {
  const el = document.querySelector('input[type="search"], input[placeholder*="搜索"], input[placeholder*="搜"]')
  if (el) { el.focus(); el.select?.() }
}
function onHotkeyEscape() {
  hotkeyHelpOpen.value = false
  userMenuOpen.value = false
}
let uninstallHotkeys = null

function onHashChange() {
  const raw = window.location.hash || ''
  /**
   * 页内锚点不是路由。
   *
   * 「跳到主内容」链接指向 `#main`，点它会把 hash 改成 `#main`；照原来的逻辑
   * 这里会判定为「未知路由」并回落到总览——用户按了跳转链接，页面却跳回首页。
   * 所以凡是不以 `#/` 开头的 hash 一律忽略，保持当前页不动。
   */
  if (raw && !raw.startsWith('#/')) return
  if (!confirmDirtyLeave()) {
    // 浏览器后退已经改了 URL；取消时恢复当前路由，但不触发二次 hashchange。
    window.history.replaceState(null, '', activePath.value || DEFAULT_ROUTE.path)
    return
  }
  // 切页**同步赋值，不走 View Transitions**：嵌入式面板（CDP WebView）里
  // startViewTransition 的 update 回调可能被无限推迟——状态更新写在回调里
  // 就会出现「hash 变了视图不切 / 整页空白无响应，刷新才恢复」（2026-12-05/06
  // 预览面板两度实踩）。功能正确性绝不依赖动画；动画只保留给主题切换。
  // query 部分（如 `#/compliance?tab=batches`，页内页签深链）不参与路由匹配。
  activePath.value = raw.startsWith('#/')
    ? (raw.split('?')[0] || DEFAULT_ROUTE.path)
    : DEFAULT_ROUTE.path
}

function onBeforeUnload(event) {
  if (hasDirtyDraft()) {
    event.preventDefault()
    event.returnValue = ''
  }
}

function applyTheme(value) {
  theme.value = value
  // 契约 §7.5-6：按当前视段落 key，手机/桌面主题互不干扰
  localStorage.setItem(themeKey(), value)
  // 浅色是默认（暖灰底）：不设属性；只有深色才挂 data-theme="dark"
  applyThemeAttr(value)
}

function toggleTheme() {
  // 换色直接同步应用（弃用 View Transition 溶解，教训见 utils/theme.js 头注释）。
  applyTheme(theme.value === 'dark' ? 'light' : 'dark')
}

async function onLogout() {
  if (!confirmDirtyLeave()) return
  stopLive()
  await logout()
}

let clockTimer = null

onMounted(async () => {
  applyTheme(theme.value)
  window.addEventListener('hashchange', onHashChange)
  window.addEventListener('beforeunload', onBeforeUnload)
  mqNarrow.addEventListener('change', onNarrowChange)
  uninstallHotkeys = installHotkeys({
    navigate: go,
    focusSearch,
    onEscape: onHotkeyEscape,
    onHelp: () => { hotkeyHelpOpen.value = !hotkeyHelpOpen.value },
  })
  clockTimer = setInterval(() => { nowTick.value = Date.now() }, 1000)
  // 开发/演示口子：主题覆盖仍仅限本机；自动登录必须由构建开关显式开启。
  const params = new URLSearchParams(window.location.search)
  if (['127.0.0.1', 'localhost'].includes(window.location.hostname)) {
    const themeParam = params.get('theme')
    if (themeParam === 'dark' || themeParam === 'light') {
      localStorage.setItem(themeKey(), themeParam)
      applyTheme(themeParam)
    }
    if (import.meta.env.VITE_DEMO_MODE === '1' && params.has('autologin')) {
      try {
        await login('admin', import.meta.env.VITE_DEMO_PASSWORD || 'kitchen2026')
      } catch { /* 失败就走正常登录页 */ }
    }
  }
  // bootstrap 失败也必须落骨架屏，否则启动页永远挂着（网络异常/令牌换失败都会走到这）
  try {
    await bootstrap()
  } catch (err) {
    console.error('启动校验失败:', err)
  } finally {
    booting.value = false
  }
  if (auth.session) {
    if (!window.location.hash) go(DEFAULT_ROUTE.path)
    startLive()
  }
})

onBeforeUnmount(() => {
  window.removeEventListener('hashchange', onHashChange)
  window.removeEventListener('beforeunload', onBeforeUnload)
  mqNarrow.removeEventListener('change', onNarrowChange)
  if (uninstallHotkeys) uninstallHotkeys()
  if (clockTimer) clearInterval(clockTimer)
  stopLive()
})

// 登录成功后起实时通道（登录页只负责拿 token，不碰数据层）
watch(signedIn, (signed) => {
  if (signed) {
    if (!window.location.hash) go(DEFAULT_ROUTE.path)
    startLive()
    try {
      if (!localStorage.getItem('kitchen.onboarded')) onboardOpen.value = true
    } catch { /* 隐私模式忽略 */ }
  } else {
    stopLive()
  }
})
</script>

<template>
  <div v-if="booting" class="boot-screen">
    <div class="spinner"></div>
    <p>正在校验登录态…</p>
  </div>

  <LoginView v-else-if="!signedIn" />

  <div v-else class="shell">
    <!-- 键盘用户每切一页都要 Tab 过 12 个菜单项才能到内容区，这个链接让他们一步跳过去。
         它平时不可见（不在 tab 序列进入前是挪出屏幕的），一按 Tab 就出现在左上角。 -->
    <a class="skip-link" href="#main" @click="focusMain">跳到主内容</a>

    <aside v-if="!isNarrow" class="sidebar">
      <div class="brand">
        <div class="brand-mark">
          <Icon name="brand" :size="19" />
        </div>
        <div class="brand-text">
          <strong>后厨智能调度</strong>
          <span class="tiny muted">食安合规管理系统</span>
        </div>
      </div>

      <nav class="nav scroll" aria-label="主导航">
        <div v-for="group in NAV_GROUPS" :key="group.name" class="nav-group">
          <div class="nav-group-title" aria-hidden="true">{{ group.name }}</div>
          <button
            v-for="item in group.items"
            :key="item.key"
            type="button"
            class="nav-item"
            :class="{ active: item.path === activePath, risk: item.risk }"
            :aria-current="item.path === activePath ? 'page' : undefined"
            :title="item.label"
            :aria-label="item.label"
            @click="go(item.path)"
            @mouseenter="prefetch(item)"
            @focus="prefetch(item)"
          >
            <Icon :name="item.icon" :size="16" />
            <span class="nav-label">{{ item.label }}</span>
            <span v-if="item.risk" class="nav-risk" aria-hidden="true"></span>
          </button>
        </div>
      </nav>

      <div class="side-foot">
        <div class="dev">
          <span class="tiny muted">设备</span>
          <span class="mono small truncate">
            {{ live.overview?.device_id || '未连接' }}
          </span>
        </div>
        <div class="dev">
          <span class="tiny muted">采集</span>
          <span class="mono small">
            {{ fmtInt(live.overview?.ticks, { fallback: '0' }) }} 帧
          </span>
        </div>
        <div class="conn" :class="live.connection">
          <span class="dot" :class="{ pulse: live.connection === 'live' }"></span>
          <span class="tiny">{{ connectionText }}</span>
        </div>
      </div>
    </aside>

    <div class="main">
      <header class="topbar">
        <div class="title">
          <div class="title-text">
            <h1>{{ active.label }}</h1>
            <p class="title-desc">{{ active.desc }}</p>
          </div>
          <span v-if="guardText" class="topbar-alert" role="alert">
            <span class="dot pulse" aria-hidden="true"></span>保护已触发：{{ guardText }}
          </span>
        </div>

        <div class="meta">
          <!-- 窄屏：顶栏收敛为 1 个全局可信度词 + 1 个用户菜单按钮（主题切换收进菜单） -->
          <template v-if="isNarrow">
            <CredibilityDot class="cred-word" :state="credibilityState" :text="credibilityWord" :hint="credibilityHint" />
            <button class="user-menu-btn" type="button"
                    :aria-expanded="userMenuOpen" aria-label="用户菜单"
                    @click="userMenuOpen = !userMenuOpen; drawerOpen = false">
              <Icon name="gantt" :size="20" />
            </button>
          </template>
          <!-- 桌面：时钟 + 降级标记 + 主题按钮 + 用户/退出 -->
          <template v-else>
            <span class="clock mono" role="timer" :aria-label="`服务端时间 ${clockText}（与设备判据同源）`">
              <span aria-hidden="true" class="clock-digits"><template v-for="(part, i) in clockParts" :key="i"><span v-if="i" class="colon">:</span><span class="clock-seg">{{ part }}</span></template></span>
            </span>
            <CredibilityDot class="cred-word" :state="credibilityState" :text="credibilityWord" :hint="credibilityHint" />
            <button class="btn ghost sm" type="button" @click="toggleTheme"
                    :title="theme === 'dark' ? '切到浅色' : '切到深色'"
                    :aria-label="theme === 'dark' ? '切换到浅色主题' : '切换到深色主题'">
              <Icon :name="theme === 'dark' ? 'sun' : 'moon'" :size="14" />
            </button>
            <button class="btn ghost sm" type="button" @click="onboardOpen = true"
                    title="操作引导" aria-label="打开操作引导">
              <Icon name="spark" :size="14" />
            </button>
            <div class="user">
              <div class="user-info">
                <strong class="small">{{ me.name }}</strong>
                <span class="tiny muted">{{ me.roleLabel }}</span>
              </div>
              <button class="btn ghost sm" type="button" @click="onLogout" title="退出登录" aria-label="退出登录">
                <Icon name="logout" :size="14" />
              </button>
            </div>
          </template>
        </div>
      </header>

      <DegradeBanner />

      <main id="main" class="content scroll" tabindex="-1">
        <component :is="activeView" :key="notFound ? 'not-found' : active.key" @home="go(DEFAULT_ROUTE.path)" />
      </main>
    </div>

    <!-- 窄屏用户菜单（主题切换 + 退出收进这里，顶栏只留 1 个菜单按钮） -->
    <div v-if="isNarrow && userMenuOpen" class="user-menu-pop" role="menu" aria-label="用户菜单">
      <div class="user-menu-head">
        <strong>{{ me.name }}</strong>
        <span class="tiny muted">{{ me.roleLabel }}</span>
      </div>
      <button type="button" role="menuitem" @click="toggleTheme(); userMenuOpen = false">
        <Icon :name="theme === 'dark' ? 'sun' : 'moon'" :size="16" />
        {{ theme === 'dark' ? '切换到浅色' : '切换到深色' }}
      </button>
      <button type="button" role="menuitem" @click="onLogout(); userMenuOpen = false">
        <Icon name="logout" :size="16" /> 退出登录
      </button>
    </div>
    <div v-if="isNarrow && userMenuOpen" class="pop-scrim" @click="userMenuOpen = false"></div>

    <!-- 窄屏底部 3 项 Tab（总览 / 工单 / 更多），≥48px 触摸热区 -->
    <nav v-if="isNarrow" class="tabbar" aria-label="主导航">
      <button type="button" class="tab-item" :class="{ active: active.key === 'kpi' }"
              :aria-current="active.key === 'kpi' ? 'page' : undefined" @click="go('#/kpi')">
        <Icon name="chart" :size="20" /><span>总览</span>
      </button>
      <button type="button" class="tab-item" :class="{ active: active.key === 'tickets' }"
              :aria-current="active.key === 'tickets' ? 'page' : undefined" @click="go('#/tickets')">
        <Icon name="ticket" :size="20" /><span>工单</span>
      </button>
      <button type="button" class="tab-item" :class="{ active: moreActive }"
              :aria-expanded="drawerOpen" aria-label="更多功能" @click="drawerOpen = true; userMenuOpen = false">
        <Icon name="gantt" :size="20" /><span>更多</span>
      </button>
    </nav>

    <!-- 窄屏「更多」抽屉：其余 10 项路由按原 4 组呈现，≤2 层导航 -->
    <div v-if="isNarrow && drawerOpen" class="drawer-scrim" @click="drawerOpen = false"></div>
    <nav v-if="isNarrow && drawerOpen" class="drawer" aria-label="更多功能">
      <div class="drawer-head">
        <strong>全部功能</strong>
        <button type="button" class="drawer-close" aria-label="关闭更多功能" @click="drawerOpen = false">
          <Icon name="close" :size="18" />
        </button>
      </div>
      <div class="drawer-body scroll">
        <div v-for="group in NAV_GROUPS" :key="group.name" class="drawer-group">
          <div class="drawer-group-title">{{ group.name }}</div>
          <button v-for="item in group.items" :key="item.key" type="button" class="drawer-item"
                  :class="{ active: item.path === activePath }"
                  :aria-current="item.path === activePath ? 'page' : undefined"
                  @click="overlayGo(item.path)">
            <Icon :name="item.icon" :size="18" />
            <span>{{ item.label }}</span>
            <span v-if="item.risk" class="nav-risk" aria-hidden="true"></span>
          </button>
        </div>
      </div>
    </nav>

    <!-- T23 快捷键列表（? 打开 / Esc 关闭） -->
    <div v-if="hotkeyHelpOpen" class="hotkey-scrim" @click.self="hotkeyHelpOpen = false">
      <section class="hotkey-dialog" role="dialog" aria-modal="true" aria-label="键盘快捷键">
        <div class="hotkey-head">
          <span class="panel-title">键盘快捷键</span>
          <button class="btn ghost sm" type="button" aria-label="关闭快捷键列表" @click="hotkeyHelpOpen = false">
            <Icon name="close" :size="14" />
          </button>
        </div>
        <dl class="hotkey-list">
          <template v-for="item in HOTKEY_LIST" :key="item.keys">
            <dt><kbd>{{ item.keys }}</kbd></dt>
            <dd>{{ item.label }}</dd>
          </template>
        </dl>
      </section>
    </div>

    <OnboardingGuide :open="onboardOpen" :groups="NAV_GROUPS"
                     @close="closeOnboard" @go="goFromOnboard" />

    <ToastHost />
  </div>
</template>

<style scoped>
.shell {
  display: grid;
  grid-template-columns: var(--sidebar) minmax(0, 1fr);
  height: 100vh;
  overflow: hidden;
  /* 兑底层：外壳本身透明，展厅光从所有缝隙透进来；侧栏/顶栏各自铺玻璃。
     滚动内容时画布光固定不动，玻璃柜是「立」在光里的。 */
  background: transparent;
}

/* ------------------------------------------------------------ 侧栏 */
.sidebar {
  display: flex;
  flex-direction: column;
  /* 玻璃柜左壁：半透 + 折射模糊，背后展厅光透进来；内侧一道细高光当柜边。 */
  background: color-mix(in srgb, var(--surface-1) 72%, transparent);
  backdrop-filter: blur(22px) saturate(1.12);
  -webkit-backdrop-filter: blur(22px) saturate(1.12);
  border-right: 1px solid color-mix(in srgb, var(--line) 65%, transparent);
  box-shadow:
    inset -1px 0 0 rgba(255, 255, 255, 0.55),
    1px 0 24px -18px rgba(16, 40, 64, 0.25);
  min-height: 0;
}
:global([data-theme="dark"]) .sidebar {
  box-shadow:
    inset -1px 0 0 rgba(255, 255, 255, 0.06),
    1px 0 24px -18px rgba(0, 0, 0, 0.5);
}
.brand {
  display: flex;
  align-items: center;
  gap: 11px;
  padding: 20px 18px 18px;
  border-bottom: 1px solid var(--line);
}
.brand-mark {
  width: 34px; height: 34px;
  border-radius: 9px;
  /* 铭牌质感：从面板顶光向下收一档的金属渐变，细线框 + 灰字，随主题切换深浅 */
  background: linear-gradient(180deg, var(--surface-1) 0%, var(--surface-2) 100%);
  border: 1px solid var(--line);
  color: var(--muted);
  display: flex; align-items: center; justify-content: center;
  flex: none;
  /* 内顶高光 + 落影：与登录页品牌铭牌同一语言，全站身份一致 */
  box-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.55), 0 1px 2px rgba(0, 0, 0, 0.10);
}
.brand-text { display: flex; flex-direction: column; line-height: 1.35; min-width: 0; }
/* 品牌名是身份，不是数据——用宋体骨架，与全站文字标题同一支笔 */
.brand-text strong {
  font-family: var(--font-heading);
  font-size: 14px;
  font-weight: 700;
  letter-spacing: -0.015em;
}

/* 导航：分组 + 组内紧凑。组标题 11px 大写字距，只在展开态出现。 */
.nav {
  padding: 10px 8px 14px;
  display: flex;
  flex-direction: column;
  gap: 2px;
  flex: 1;
  min-height: 0;
}
.nav-group { display: flex; flex-direction: column; gap: 1px; }
.nav-group + .nav-group { margin-top: 18px; }
.nav-group-title {
  padding: 0 10px 6px;
  font-size: var(--fs-1);
  font-weight: 600;
  letter-spacing: 0.02em;
  color: var(--muted);
  opacity: 0.75;
}
.nav-item {
  position: relative;
  display: flex;
  align-items: center;
  gap: 11px;
  height: 40px;
  padding: 0 12px;
  border-radius: var(--radius);
  border: none;
  background: none;
  color: var(--muted);
  cursor: pointer;
  text-align: left;
  font-size: var(--fs-2);
  font-weight: 500;
  transition: background var(--dur-1) var(--ease-out), color var(--dur-1) var(--ease-out);
}@media (hover: hover) {
  .nav-item:hover {
    background: color-mix(in srgb, var(--surface-2) 78%, transparent);
    color: var(--text);
    box-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.45);
  }
}
@media (pointer: coarse) {
  .nav-item:active { background: var(--surface-2); color: var(--text); }
}

/* 选中态：浅蓝底 + 左侧 2.5px 竖条。竖条比整块染色更容易在余光里定位。 */
.nav-item.active {
  background: var(--accent-soft);
  color: var(--accent-ink);
  font-weight: 600;
}
.nav-item.active::before {
  content: '';
  position: absolute;
  left: -8px;
  top: 7px;
  bottom: 7px;
  width: 2.5px;
  border-radius: 0 2px 2px 0;
  background: var(--accent);
}
.nav-label { flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; }
/* 危险入口标记：能停灶台的页面，在入口就与看数据的页面区分开 */
.nav-risk {
  width: 5px; height: 5px;
  border-radius: 50%;
  background: var(--warn);
  flex: none;
  opacity: 0.8;
}

.side-foot {
  padding: 12px 14px 14px;
  border-top: 1px solid var(--line);
  display: flex;
  flex-direction: column;
  gap: 7px;
  background: var(--surface-2);
}
.dev { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
.conn { display: flex; align-items: center; gap: 6px; color: var(--muted); margin-top: 2px; }
.conn.live { color: var(--ok-ink); }
.conn.polling { color: var(--warn-ink); }
.conn.reconnecting { color: var(--warn-ink); }
.conn.offline { color: var(--danger-ink); }

/* ------------------------------------------------------------ 跳转链接 */
/* 用「移出视口」而不是 `display:none`：被 display 掉的可聚焦元素拿不到焦点，
   键盘用户会永远碰不到这个链接。聚焦时滑回来。 */
.skip-link {
  position: fixed;
  top: 8px;
  left: 8px;
  z-index: var(--z-dialog);
  padding: 8px 14px;
  border-radius: var(--radius);
  background: var(--accent-solid);
  color: #fff;
  font-size: var(--fs-2);
  font-weight: 500;
  text-decoration: none;
  /* 它是浮在品牌区之上的一层，必须明确"我在上面"——否则看起来像标签被压花了 */
  box-shadow: var(--shadow-float);
  transform: translateY(-200%);
  transition: transform var(--dur-1) var(--ease-out);
}
.skip-link:focus,
.skip-link:focus-visible { transform: none; color: #fff; }

/* ------------------------------------------------------------ 主区 */
.main {
  display: grid;
  /* 隐式列也必须写 minmax(0,1fr)。回车后 grid 会给出一条 auto 列，
     auto 的自动最小尺寸 = 内容最小宽度，一张宽表格就能把整列顶出父容器。 */
  grid-template-rows: auto auto minmax(0, 1fr);
  grid-template-columns: minmax(0, 1fr);
  min-height: 0;
  min-width: 0;
  background: transparent;
}
.topbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--sp-4);
  padding: 14px 28px;
  border-bottom: 1px solid color-mix(in srgb, var(--line) 65%, transparent);
  /* 玻璃柜顶盖：与侧栏同一折射语言，页面标题与时钟坐在玻璃上 */
  background: color-mix(in srgb, var(--surface-1) 72%, transparent);
  backdrop-filter: blur(22px) saturate(1.12);
  -webkit-backdrop-filter: blur(22px) saturate(1.12);
  box-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.6);
  min-height: 72px;
}
:global([data-theme="dark"]) .topbar {
  box-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.06);
}
.title { display: flex; align-items: center; gap: 14px; min-width: 0; }
.title-text { display: flex; flex-direction: column; min-width: 0; }
/* 省略号兜底：窄屏下标题与右侧标签争位置时，宁可截断标题也不要压在标签上 */
.title h1 {
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
  font-size: var(--fs-3);
  line-height: 1.25;
}
/* 副标题说明「这页能干什么」，比只给名词更快定位 */
.title-desc {
  margin: 1px 0 0;
  font-size: var(--fs-1);
  color: var(--muted);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.meta { display: flex; align-items: center; gap: 10px; flex: none; }
.clock {
  font-size: var(--fs-2);
  color: var(--muted);
  letter-spacing: 0.06em;
  padding: 5px 12px;
  border-radius: var(--radius);
  /* 仪表读数框：薄玻璃底 + 内顶高光 + 发丝边，让服务端时间像一块小仪表 */
  background: color-mix(in srgb, var(--surface-2) 70%, transparent);
  border: 1px solid color-mix(in srgb, var(--line) 70%, transparent);
  box-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.5);
}
:global([data-theme="dark"]) .clock {
  box-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.06);
}
/* 冒号 1Hz 呼吸：整个界面里唯一的常驻动效，让「实时」可被余光感知。
   只动 opacity（合成层），reduced-motion 下被全局规则压到 0.01ms。 */
.clock .colon {
  display: inline-block;
  animation: colon-breathe 2s var(--ease-inout) infinite;
}
@keyframes colon-breathe {
  0%, 100% { opacity: 1; }
  50% { opacity: 0.3; }
}
.user {
  display: flex;
  align-items: center;
  gap: 8px;
  padding-left: var(--sp-3);
  border-left: 1px solid var(--line);
}
.user-info { display: flex; flex-direction: column; line-height: 1.3; text-align: right; }
.user-info strong { font-weight: 600; }

/* min-width: 0 不能省。作为 grid item 时它的默认值是 auto，会被内部宽表格的
   最小内容宽度顶开：实测 375px 下宽 351 撑破 309 的父列，整块右移 42px 再被
   html 的 overflow: clip 裁掉，用户既看不到右边也拿不到滚动条。
   加上之后 .content 老实收缩到父列宽度，横向滚动交给它自己的 overflow-x。 */
.content {
  padding: 40px 48px 72px;
  min-height: 0;
  min-width: 0;
  /* 内容区不再铺纯色：展厅光从画布底层透上来，玻璃面板浮在光上。 */
  background: transparent;
  overflow-x: auto;
  /* 内容滚到底后不要再把滚动传给外层：桌面浏览器会把整页往上顶一下，
     移动端表现为地址栏收起，两种都让人误以为"点错了" */
  overscroll-behavior: contain;
}

/* 跳转链接的落点：整块内容区会拿到焦点。用内侧细线标记当前区域，既不框住
   整屏，也保证键盘用户能看见焦点，而不是只依赖“页面滚到了顶部”。 */
.content:focus { outline: none; box-shadow: none; }
.content:focus-visible {
  outline: 2px solid var(--accent);
  outline-offset: -2px;
  box-shadow: none;
}

/* 切页入场：只做 opacity 淡入。曾用 translateY(3px)，但 theme.css 有实测结论：
   带 transform 动画的祖先会让原生 <select> 弹层锚定算错（弹层飞到屏幕左上角），
   180ms 的风险窗口也是风险——统一 opacity-only，与模块入场同一口径。
   压到 200ms 以内，reduced-motion 下全局规则把它降到 0.01ms，等于不播。 */
.content > * {
  animation: view-in 200ms var(--ease-out) both;
}
@keyframes view-in {
  from { opacity: 0; }
  to { opacity: 1; }
}

/* ------------------------------------------------------------ 启动 */
.boot-screen {
  height: 100vh;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 14px;
  color: var(--muted);
  font-size: var(--fs-2);
}
.spinner {
  width: 30px; height: 30px;
  border-radius: 50%;
  border: 2px solid var(--line);
  border-top-color: var(--accent);
  animation: spin 900ms linear infinite;
}
@keyframes spin { to { transform: rotate(360deg); } }

/* 折叠态：768–1023 平板竖屏保留图标栏（契约 §4.1）。<768 由 JS isNarrow 整栏移除。 */
@media (max-width: 1023px) {
  .shell { grid-template-columns: 64px minmax(0, 1fr); }
  .brand-text, .nav-label, .nav-risk, .nav-group-title, .side-foot { display: none; }
  .brand { justify-content: center; padding: 16px 0; }
  .nav { padding: 10px 6px; align-items: center; gap: 10px; }
  .nav-group { gap: 2px; align-items: center; width: 100%; }
  .nav-group + .nav-group { margin-top: 4px; padding-top: 10px; border-top: 1px solid var(--line); }
  .nav-item { justify-content: center; padding: 0; width: 40px; height: 38px; }
  .nav-item.active::before { left: -6px; }
}
@media (max-width: 720px) {
  .title-desc, .clock, .user-info { display: none; }
  .topbar { padding: 10px 14px; min-height: 56px; gap: 8px; }
  .meta { gap: 6px; }
  .content { padding: 14px 14px 32px; }
}

/* ============================================================================
   窄屏（<768）外壳：底部 3 项 Tab + 更多抽屉 + 用户菜单（契约 §4.1 / §4.3）
   由 JS isNarrow 控制 v-if，CSS 只需保证布局与 z-index 阶梯。
   ========================================================================== */
@media (max-width: 767px) {
  .shell { grid-template-columns: minmax(0, 1fr); }
  /* 内容底部留出 Tab 栏高 + --sp-4，避免最后一行被遮（契约 §9.1 粘性项不互相覆盖） */
  .content { padding-bottom: calc(var(--tabbar-h) + var(--sp-4)); }
}

/* 顶栏全局可信度词：1 个词，语义色配文字，不靠颜色单独传状态 */
.cred-word { font-size: var(--fs-1); color: var(--muted); white-space: nowrap; }
.cred-word.live { color: var(--ok-ink); }
.cred-word.delayed { color: var(--warn-ink); }
.cred-word.offline { color: var(--danger-ink); }
.cred-word.simulated { color: var(--warn-ink); }
/* T23 快捷键列表弹窗 */
.hotkey-scrim {
  position: fixed; inset: 0; z-index: var(--z-dialog);
  display: grid; place-items: center; padding: var(--sp-4);
  background: rgba(0, 0, 0, 0.32);
}
.hotkey-dialog {
  width: min(420px, 100%);
  background: color-mix(in srgb, var(--surface-1) 92%, transparent);
  backdrop-filter: blur(20px) saturate(1.06);
  -webkit-backdrop-filter: blur(20px) saturate(1.06);
  border: 1px solid color-mix(in srgb, var(--line) 70%, transparent);
  border-radius: var(--radius);
  box-shadow: var(--shadow-float), inset 0 1px 0 rgba(255, 255, 255, 0.55);
  padding: var(--sp-3) var(--sp-4);
}
.hotkey-head { display: flex; align-items: center; justify-content: space-between; }
.hotkey-list {
  display: grid; grid-template-columns: auto 1fr; gap: var(--sp-2) var(--sp-3);
  margin: var(--sp-3) 0 0;
}
.hotkey-list dt { margin: 0; }
.hotkey-list dd { margin: 0; color: var(--muted); font-size: var(--fs-2); align-self: center; }
.hotkey-list kbd {
  display: inline-block; min-width: 32px; text-align: center;
  padding: 2px 6px; border: 1px solid var(--line); border-radius: var(--radius);
  background: var(--surface-2); font-family: var(--font-mono, monospace); font-size: var(--fs-1);
}
/* 保护告警：不再是分散 tag，用 8px 圆点 + 文字（语义色必须配文字） */
.topbar-alert {
  display: inline-flex; align-items: center; gap: 6px;
  font-size: var(--fs-1); color: var(--danger-ink); white-space: nowrap;
}
.topbar-alert .dot { background: var(--danger); }
.user-menu-btn {
  display: inline-flex; align-items: center; justify-content: center;
  width: 48px; height: 48px; flex: none;
  border: none; background: none; color: var(--text); cursor: pointer;
  border-radius: var(--radius);
}
.user-menu-btn:active { opacity: 0.78; }

/* 底部 Tab：固定视口底部，z-index 用 --z-tabbar（20），触摸热区 ≥48px */
.tabbar {
  position: fixed; left: 0; right: 0; bottom: 0;
  z-index: var(--z-tabbar);
  display: grid; grid-template-columns: repeat(3, 1fr);
  height: var(--tabbar-h);
  background: var(--surface-1);
  border-top: 1px solid var(--line);
  padding-bottom: env(safe-area-inset-bottom, 0);
}
.tab-item {
  display: flex; flex-direction: column; align-items: center; justify-content: center;
  gap: 2px; min-height: 48px;
  border: none; background: none; color: var(--muted); cursor: pointer;
  font-size: var(--fs-1); font-weight: 500;
}
.tab-item.active { color: var(--accent-ink); font-weight: 600; }
.tab-item:active { opacity: 0.78; }

/* 用户菜单下拉：z-index --z-dialog（40），浮层阴影 --shadow-float */
.pop-scrim, .drawer-scrim {
  position: fixed; inset: 0; z-index: calc(var(--z-dialog) - 1);
  background: rgba(0, 0, 0, 0.32);
}
.user-menu-pop {
  position: fixed; z-index: var(--z-dialog);
  top: calc(var(--statusbar-h) + var(--sp-1)); right: var(--sp-2);
  width: min(260px, 92vw);
  display: flex; flex-direction: column; gap: 2px;
  padding: var(--sp-2);
  background: color-mix(in srgb, var(--surface-1) 90%, transparent);
  backdrop-filter: blur(16px) saturate(1.08);
  -webkit-backdrop-filter: blur(16px) saturate(1.08);
  border: 1px solid color-mix(in srgb, var(--line) 70%, transparent);
  border-radius: var(--radius);
  box-shadow: var(--shadow-float), inset 0 1px 0 rgba(255, 255, 255, 0.55);
}
:global([data-theme="dark"]) .user-menu-pop {
  box-shadow: var(--shadow-float), inset 0 1px 0 rgba(255, 255, 255, 0.08);
}
.user-menu-head { display: flex; flex-direction: column; gap: 2px; padding: var(--sp-2) var(--sp-3) var(--sp-3); }
.user-menu-pop button {
  display: flex; align-items: center; gap: var(--sp-2);
  min-height: 48px; padding: 0 var(--sp-3);
  border: none; background: none; color: var(--text); cursor: pointer;
  font-size: var(--fs-2); text-align: left; border-radius: var(--radius);
}
.user-menu-pop button:active { background: var(--surface-2); }

/* 更多抽屉：从右侧滑入，仅动画 transform/opacity，包在 no-preference 内 */
.drawer {
  position: fixed; z-index: var(--z-dialog);
  top: 0; right: 0; bottom: 0;
  width: min(320px, 86vw);
  display: flex; flex-direction: column;
  /* 液态玻璃：半透面板 + 折射模糊 + 顶沿高光。背后是内容时读起来像一块立起来的玻璃。 */
  background: color-mix(in srgb, var(--surface-1) 88%, transparent);
  backdrop-filter: blur(18px) saturate(1.08);
  -webkit-backdrop-filter: blur(18px) saturate(1.08);
  border-left: 1px solid color-mix(in srgb, var(--line) 70%, transparent);
  box-shadow: var(--shadow-float), inset 0 1px 0 rgba(255, 255, 255, 0.55);
}
:global([data-theme="dark"]) .drawer {
  box-shadow: var(--shadow-float), inset 0 1px 0 rgba(255, 255, 255, 0.08);
}
.drawer-head {
  display: flex; align-items: center; justify-content: space-between;
  min-height: var(--statusbar-h); padding: 0 var(--sp-4);
  border-bottom: 1px solid var(--line);
}
.drawer-close {
  display: inline-flex; align-items: center; justify-content: center;
  width: 48px; height: 48px; border: none; background: none;
  color: var(--text); cursor: pointer; border-radius: var(--radius);
}
.drawer-body { flex: 1; min-height: 0; padding: var(--sp-3) var(--sp-2); }
.drawer-group + .drawer-group { margin-top: var(--sp-4); }
.drawer-group-title {
  padding: 0 var(--sp-3) var(--sp-2);
  font-size: var(--fs-1); font-weight: 600; letter-spacing: 0.02em; color: var(--muted);
}
.drawer-item {
  display: flex; align-items: center; gap: 10px;
  width: 100%; min-height: 48px; padding: 0 var(--sp-3);
  border: none; background: none; color: var(--muted); cursor: pointer;
  font-size: var(--fs-2); text-align: left; border-radius: var(--radius);
}
.drawer-item.active { background: var(--accent-soft); color: var(--accent-ink); font-weight: 600; }
.drawer-item:active { background: var(--surface-2); }
@media (prefers-reduced-motion: no-preference) {
  .drawer { animation: drawer-in var(--dur-2) var(--ease-out) both; }
  .user-menu-pop { animation: pop-in var(--dur-1) var(--ease-out) both; }
}
@keyframes drawer-in { from { transform: translateX(100%); } to { transform: none; } }
@keyframes pop-in { from { opacity: 0; transform: translateY(-6px); } to { opacity: 1; transform: none; } }
</style>
