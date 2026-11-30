<script setup>
/**
 * 登录页。
 *
 * ## 安全边界（最重要，先看这条）
 *
 * 这一屏**默认按生产模式渲染**：只显示账号 + 口令 + 显隐 + 提交按钮 + 审计告知。
 * 演示账号列表、默认口令 placeholder、"点一行填入" 这些便利，全部包在
 * `import.meta.env.VITE_DEMO_MODE === '1'` 里——只有显式开启才进 bundle。
 * 生产构建永远不该把 admin 的默认口令印在登录页上。
 *
 * ## 构图
 *
 * 左右分栏：左栏是深色品牌墙（"这套系统解决什么问题"），右栏是表单。
 * 演示模式下左栏顶部多一条醒目的「演示环境」横幅，防止有人把演示凭证
 * 误用到真实门店。
 *
 * ## 口令错误只显示一句「账号或口令不正确」
 *
 * 后端刻意不区分「用户不存在」与「口令错」（防账号枚举），前端也不该自作聪明地猜。
 */
import { onMounted, ref } from 'vue'
import Icon from '../components/Icon.vue'
import { auth, login } from '../stores/auth'

/** 演示模式开关：构建期决定，运行期无法切换，避免生产被 query 参数打开 */
const IS_DEMO = import.meta.env.VITE_DEMO_MODE === '1'

const username = ref('')
const password = ref('')
const busy = ref(false)
const localError = ref('')
const showPwd = ref(false)

// 仅演示模式使用；生产构建时 rollup 会把这块静态数据摇掉
const DEMO = IS_DEMO ? [
  { user: 'admin', role: '系统管理员', note: '演示：全部权限' },
  { user: 'lead01', role: '后厨组长', note: '演示：改阈值、复核' },
  { user: 'chef01', role: '操作员', note: '演示：下单、派单' },
  { user: 'guest', role: '只读观察', note: '演示：写操作置灰' },
] : []

/**
 * 明暗切换。后台顶栏有这颗按钮，但登录页在它之前——不登录就没法切主题，
 * 只能吃上次留下的 localStorage。夜班接口人第一次打开只会看到浅色。
 * 这里直接读写同一个 key，和 App.vue 的 applyTheme 保持同一套约定。
 */
const dark = ref(localStorage.getItem('kitchen.theme') === 'dark')

function toggleTheme() {
  dark.value = !dark.value
  localStorage.setItem('kitchen.theme', dark.value ? 'dark' : 'light')
  if (dark.value) document.documentElement.setAttribute('data-theme', 'dark')
  else document.documentElement.removeAttribute('data-theme')
}

/** 三条卖点仅进入演示构建；生产不显示产品宣传与权限模型。 */
const FEATURES = IS_DEMO ? [
  {
    icon: 'shield',
    title: '本地保护优先',
    text: '燃气、超温、长时无人三条通道在设备端闭环，不排队等云端。',
  },
  {
    icon: 'link',
    title: '断网可运行',
    text: '网络中断时保护逻辑照常执行，恢复后补齐数据，不丢一段曲线。',
  },
  {
    icon: 'sliders',
    title: '全程留痕',
    text: '每次阈值变更、远程动作、人工复核都写审计，能追溯到人。',
  },
] : []

async function submit() {
  if (busy.value) return
  localError.value = ''
  auth.error = ''
  if (!username.value.trim() || !password.value) {
    localError.value = '请填写账号与口令'
    return
  }
  busy.value = true
  try {
    await login(username.value.trim(), password.value)
  } catch (err) {
    localError.value = err.message || '登录失败'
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
  // 填完直接把焦点送到按钮：现场点两下就能进系统
  document.querySelector('.login-submit')?.focus()
}

onMounted(() => {
  // 焦点直接落在账号框：现场演示时少点一次是一次
  document.querySelector('input[name=username]')?.focus()
})
</script>

<template>
  <div class="login-page" :class="{ 'is-demo': IS_DEMO }">
    <div v-if="IS_DEMO" class="demo-watermark" aria-hidden="true">演示环境 · 非生产</div>
    <!-- ---------------------------------------------------------- 品牌墙 -->
    <aside class="brand-panel">
      <div class="bp-grid" aria-hidden="true"></div>
      <div class="bp-glow" aria-hidden="true"></div>

      <div class="bp-main">
        <header class="bp-top">
          <div class="bp-mark"><Icon name="brand" :size="20" /></div>
          <div class="bp-wordmark">
            <strong>后厨智能调度</strong>
            <span>食安合规管理系统</span>
          </div>
        </header>

        <div v-if="IS_DEMO" class="bp-body">
          <p class="bp-eyebrow">KITCHEN OPERATIONS CONSOLE · DEMO</p>
          <h2 class="bp-title">让每一口灶<br />都在该在的状态里</h2>
          <p class="bp-sub">面向连锁后厨的实时排产、三通道联锁与食安合规控制台。</p>

          <ul class="bp-feats">
            <li v-for="f in FEATURES" :key="f.title">
              <span class="bp-ico"><Icon :name="f.icon" :size="15" /></span>
              <div class="bp-feat-text">
                <b>{{ f.title }}</b>
                <p>{{ f.text }}</p>
              </div>
            </li>
          </ul>
        </div>
      </div>

      <!-- 设备通道仅在演示构建展示，生产登录页不暴露内部通道模型。 -->
      <footer v-if="IS_DEMO" class="bp-foot">
        <div class="bp-chans" aria-label="演示通道说明，非实时状态">
          <span class="bp-chan"><Icon name="flame" :size="13" /><b>CH1</b> 燃气阀</span>
          <span class="bp-chan"><Icon name="fan" :size="13" /><b>CH2</b> 排风</span>
          <span class="bp-chan"><Icon name="plug" :size="13" /><b>CH3</b> 工位电</span>
        </div>
        <p class="bp-note">通道说明非实时状态；本地保护不依赖网络与控制台登录。</p>
      </footer>
    </aside>

    <!-- ---------------------------------------------------------- 表单 -->
    <main class="form-panel">
      <button
        type="button" class="theme-toggle"
        :aria-label="dark ? '切换到浅色主题' : '切换到深色主题'"
        :title="dark ? '切换到浅色主题' : '切换到深色主题'"
        @click="toggleTheme"
      >
        <Icon :name="dark ? 'sun' : 'moon'" :size="16" />
      </button>

      <div class="form-inner">
        <p v-if="IS_DEMO" class="demo-banner" role="note">
          <Icon name="alert" :size="15" />
          演示环境 · 数据与凭证不得用于真实门店
        </p>
        <p v-else class="env-label">生产控制台</p>
        <div class="fp-head">
          <h1>登录</h1>
          <p class="muted">使用账号与口令进入控制台</p>
        </div>

        <form class="form" @submit.prevent="submit" novalidate>
          <div class="field">
            <label for="u">账号</label>
            <input
              id="u" name="username" v-model="username" class="input"
              autocomplete="username" autocapitalize="none" spellcheck="false" :disabled="busy"
              required placeholder="请输入账号"
            />
          </div>

          <div class="field">
            <label for="p">口令</label>
            <div class="pwd">
              <input
                id="p" name="password" :type="showPwd ? 'text' : 'password'" v-model="password" class="input"
                autocomplete="current-password" :disabled="busy"
                required placeholder="请输入口令"
              />
              <button
                type="button" class="pwd-toggle"
                :aria-label="showPwd ? '隐藏口令' : '显示口令'"
                :aria-pressed="showPwd"
                :disabled="busy"
                @click="showPwd = !showPwd"
              >
                <Icon :name="showPwd ? 'eye-off' : 'eye'" :size="16" />
              </button>
            </div>
          </div>

          <p v-if="localError || auth.error" class="error" role="alert">
            <Icon name="alert" :size="14" />
            <span>{{ localError || auth.error }}</span>
          </p>

          <button class="btn primary block login-submit" type="submit" :disabled="busy">
            <span v-if="busy" class="btn-spinner" aria-hidden="true"></span>
            {{ busy ? '正在登录…' : '登录' }}
          </button>
        </form>

        <div v-if="IS_DEMO" class="demo">
          <div class="demo-head">
            <span class="demo-title">演示账号（仅限本演示环境）</span>
            <span class="tiny hint">点一行填入</span>
          </div>
          <div class="demo-list">
            <button
              v-for="item in DEMO" :key="item.user" type="button"
              class="demo-row" @click="fill(item)"
            >
              <span class="mono user">{{ item.user }}</span>
              <span class="role">{{ item.role }}</span>
              <span class="note">{{ item.note }}</span>
            </button>
          </div>
        </div>

        <footer class="login-legal">
          <p>登录及操作行为将被安全审计。请仅使用本人获授权的账号。</p>
          <p>断网时设备端本地保护继续执行；控制台登录与远程操作需网络恢复，审计按设备能力补传。</p>
        </footer>
      </div>
    </main>
  </div>
</template>

<style scoped>
/* ============================================================================
   两栏：左品牌墙（深色，給重量）+ 右表单（浅色，收视线）
   50/50 在 1440 下是 720/720，右栏内容定宽 408，两侧各留 156，不空。
   ========================================================================== */
.login-page {
  position: relative;
  min-height: 100vh;
  display: grid;
  grid-template-columns: minmax(0, 45fr) minmax(0, 55fr);
  background: var(--bg);
}

/* 仅演示构建出现；低对比平铺不妨碍操作，但截图仍可辨识环境。 */
.demo-watermark {
  position: fixed;
  inset: 0;
  z-index: 20;
  display: grid;
  place-items: center;
  pointer-events: none;
  color: rgba(180, 83, 9, 0.09);
  font-size: clamp(48px, 9vw, 132px);
  font-weight: 700;
  letter-spacing: 0.08em;
  transform: rotate(-24deg);
  white-space: nowrap;
}

/* ------------------------------------------------------------ 品牌墙 */
.brand-panel {
  /* 局部变量：这一块始终是深色，不随主题翻转，只是深色主题下再压暗一档，
     免得和右侧 --bg(#1a1a1c) 贴在同一个明度上分不开。 */
  --bp-bg: #15171d;
  --bp-bg-2: #0d0f13;
  --bp-text: #f5f5f7;
  --bp-text-2: #c0c6d2;
  --bp-line: rgba(255, 255, 255, 0.09);
  --bp-fill: rgba(255, 255, 255, 0.05);

  position: relative;
  overflow: hidden;
  display: flex;
  flex-direction: column;
  padding: 44px 52px 40px;
  background: linear-gradient(180deg, var(--bp-bg) 0%, var(--bp-bg-2) 100%);
  color: var(--bp-text);
  isolation: isolate;
  /* 深色主题下右侧是 #1a1a1c、左栏 #101216，纯靠明度差只剩 10 级，两栏几乎连成
     一片。补一根发丝线给边界。 */
  border-right: 1px solid var(--bp-line);
}

/* 品牌标记和主文案收成一组再整体居中：早先是「logo 钉顶 + 文案居中」，
   900px 高时中间会空出 250px，logo 孤零零挂在上面，读起来像两个不相干的区块。 */
.bp-main {
  flex: 1;
  display: flex;
  flex-direction: column;
  justify-content: center;
  gap: clamp(36px, 7vh, 64px);
  min-height: 0;
}

/* 细网格：36px 一格，从左上向右下淡出。给纯色底一点「仪表台」的质感，
   又不至于像贴了一张壁纸。 */
.bp-grid {
  position: absolute;
  inset: 0;
  z-index: -1;
  background-image:
    linear-gradient(to right, rgba(255, 255, 255, 0.045) 1px, transparent 1px),
    linear-gradient(to bottom, rgba(255, 255, 255, 0.045) 1px, transparent 1px);
  background-size: 36px 36px;
  -webkit-mask-image: radial-gradient(118% 105% at 24% 0%, #000 0%, rgba(0, 0, 0, 0.5) 46%, transparent 84%);
  mask-image: radial-gradient(118% 105% at 24% 0%, #000 0%, rgba(0, 0, 0, 0.5) 46%, transparent 84%);
  pointer-events: none;
}
/* 光晕必须**在元素内部就走完衰减**：早先写成 `at 32% 100%`，渐变中心正好落在
   盒子下边缘，颜色还没到透明就被裁掉，屏幕上出现一条水平的硬切线。 */
.bp-glow {
  position: absolute;
  z-index: -1;
  left: -20%;
  right: -20%;
  top: -26%;
  height: 94%;
  background: radial-gradient(46% 50% at 34% 42%, rgba(10, 132, 255, 0.30), rgba(10, 132, 255, 0) 74%);
  pointer-events: none;
}

.bp-top { display: flex; align-items: center; gap: 12px; }
.bp-mark {
  width: 38px; height: 38px;
  flex: none;
  border-radius: 11px;
  display: flex; align-items: center; justify-content: center;
  background: var(--bp-fill);
  border: 1px solid var(--bp-line);
  color: #fff;
}
.bp-wordmark { display: flex; flex-direction: column; line-height: 1.35; }
.bp-wordmark strong { font-size: 14px; letter-spacing: 0.01em; }
.bp-wordmark span { font-size: 12px; color: var(--bp-text-2); }

.bp-body { max-width: 440px; }
.bp-eyebrow {
  margin: 0 0 14px;
  font-size: 11px;
  font-weight: 600;
  letter-spacing: 0.14em;
  color: rgba(122, 173, 255, 0.92);
}
.bp-title {
  margin: 0;
  font-size: clamp(26px, 2.35vw, 34px);
  line-height: 1.28;
  font-weight: 620;
  letter-spacing: -0.018em;
}
.bp-sub {
  margin: 14px 0 0;
  font-size: 13.5px;
  line-height: 1.7;
  color: var(--bp-text-2);
  max-width: 380px;
}

.bp-feats { list-style: none; margin: 30px 0 0; padding: 0; display: grid; gap: 16px; }
.bp-feats li { display: flex; gap: 12px; align-items: flex-start; }
.bp-ico {
  width: 32px; height: 32px;
  flex: none;
  border-radius: 9px;
  display: flex; align-items: center; justify-content: center;
  background: var(--bp-fill);
  border: 1px solid var(--bp-line);
  color: #cfe2ff;
}
.bp-feat-text b { font-size: 13.5px; font-weight: 600; }
.bp-feat-text p {
  margin: 3px 0 0;
  font-size: 12.5px;
  line-height: 1.65;
  color: var(--bp-text-2);
}

.bp-foot { display: flex; flex-direction: column; gap: 10px; }
.bp-chans { display: flex; flex-wrap: wrap; gap: 8px; }
.bp-chan {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 5px 10px;
  border-radius: 999px;
  border: 1px solid var(--bp-line);
  background: var(--bp-fill);
  font-size: 12px;
  color: var(--bp-text-2);
}
.bp-chan b { color: var(--bp-text); font-weight: 600; font-size: 11px; letter-spacing: 0.03em; }
.bp-note {
  margin: 0;
  font-size: 12px;
  line-height: 1.6;
  color: rgba(192, 198, 210, 0.88);
}

/* 深色主题下右侧是 #1a1a1c，左栏再压暗一档才能把两栏分开 */
:root[data-theme="dark"] .brand-panel {
  --bp-bg: #101216;
  --bp-bg-2: #0a0b0e;
  --bp-line: rgba(255, 255, 255, 0.08);
  --bp-fill: rgba(255, 255, 255, 0.045);
}

/* ------------------------------------------------------------ 表单 */
.form-panel {
  position: relative;
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 48px 40px;
  background: var(--bg);
}
.form-inner { width: 100%; max-width: 440px; }

.theme-toggle {
  position: absolute;
  top: 20px; right: 20px;
  width: 36px; height: 36px;
  display: flex; align-items: center; justify-content: center;
  border: 1px solid var(--line);
  border-radius: 9px;
  background: var(--panel);
  color: var(--text-2);
  cursor: pointer;
  transition: color 130ms ease, border-color 130ms ease, background 130ms ease;
}
.theme-toggle:hover { color: var(--text); border-color: var(--line-strong); }

.demo-banner {
  display: flex;
  align-items: center;
  gap: 8px;
  margin: 0 0 20px;
  padding: 10px 12px;
  border: 1px solid #d97706;
  border-radius: 9px;
  background: #fff7ed;
  color: #9a3412;
  font-size: 13px;
  font-weight: 600;
  line-height: 1.5;
}
.env-label {
  margin: 0 0 18px;
  color: var(--text-2);
  font-size: 12px;
  font-weight: 600;
  letter-spacing: 0.08em;
}
:root[data-theme="dark"] .demo-banner {
  background: #431407;
  color: #fed7aa;
  border-color: #c2410c;
}

.fp-head { margin-bottom: 26px; }
.fp-head h1 {
  margin: 0;
  font-size: 30px;
  line-height: 1.25;
  letter-spacing: -0.015em;
}
.fp-head p { margin: 7px 0 0; font-size: 13.5px; }

.form { display: flex; flex-direction: column; gap: 16px; }
.form .field > label { font-size: 12.5px; }
.form .input {
  height: 46px;
  font-size: 14.5px;
  border-radius: 10px;
  background: var(--panel);
}

/* 口令显隐：按钮压在输入框右侧内缘，不额外占一行高度 */
.pwd { position: relative; }
.pwd .input { padding-right: 44px; }
.pwd-toggle {
  position: absolute;
  right: 4px;
  top: 50%;
  transform: translateY(-50%);
  width: 36px; height: 36px;
  display: flex; align-items: center; justify-content: center;
  border: none;
  border-radius: 8px;
  background: none;
  color: var(--muted);
  cursor: pointer;
  transition: background 130ms ease, color 130ms ease;
}
.pwd-toggle:hover { background: var(--panel-2); color: var(--text-2); }
.pwd-toggle[disabled] { opacity: 0.4; cursor: not-allowed; }

.error {
  display: flex;
  align-items: center;
  gap: 8px;
  margin: 0;
  padding: 10px 12px;
  border-radius: 9px;
  background: var(--danger-soft);
  border-left: 3px solid var(--danger);
  color: var(--danger-ink);
  font-size: var(--fs-sm);
  line-height: 1.5;
}

.login-submit {
  height: 46px;
  margin-top: 2px;
  font-size: 14.5px;
  font-weight: 600;
  letter-spacing: 0.01em;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 8px;
}
.btn-spinner {
  width: 14px; height: 14px;
  border-radius: 50%;
  border: 2px solid rgba(255, 255, 255, 0.35);
  border-top-color: #fff;
  animation: lp-spin 700ms linear infinite;
}
@keyframes lp-spin { to { transform: rotate(360deg); } }

.login-legal {
  margin-top: 22px;
  padding-top: 16px;
  border-top: 1px solid var(--line);
  color: var(--text-2);
  font-size: 12px;
  line-height: 1.65;
}
.login-legal p { margin: 0; }
.login-legal p + p { margin-top: 7px; }

/* ------------------------------------------------------------ 演示账号 */
.demo { margin-top: 26px; padding-top: 20px; border-top: 1px solid var(--line); }
.demo-head {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 10px;
  padding: 0 2px 8px;
}
.demo-title { font-size: 12.5px; font-weight: 600; color: var(--text-2); }
.demo-head .hint { color: var(--text-2); }

.demo-list { display: flex; flex-direction: column; margin: 0 -8px; }
.demo-row {
  display: grid;
  grid-template-columns: 84px 92px minmax(0, 1fr);
  gap: 10px;
  align-items: center;
  width: 100%;
  padding: 10px 8px;
  border: none;
  border-radius: 8px;
  background: none;
  cursor: pointer;
  text-align: left;
  transition: background 130ms ease, box-shadow 130ms ease;
}
.demo-row + .demo-row { border-top: 1px solid var(--line); }
/* hover 用投影浮起，键盘焦点必须另给焦点环：两条规则合写会让 Tab 过来时只剩
   一根 2px 竖条，键盘用户看不出自己在哪一行。 */
.demo-row:hover {
  background: var(--panel);
  box-shadow: var(--shadow-1), inset 2px 0 0 var(--accent);
}
.demo-row:focus-visible {
  background: var(--panel);
  box-shadow: var(--focus-ring), inset 2px 0 0 var(--accent);
}
.user { font-size: 13px; color: var(--accent-ink); font-weight: 600; }
.role { font-size: 13px; color: var(--text-2); }
.note {
  font-size: 13px;
  color: var(--text-2);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

/* ------------------------------------------------------------ 响应式
   1000px 以下两栏会压到 480px 一栏，品牌墙的标题开始三行折行，不如折叠成
   一条顶部横条：保留品牌识别，把整块宽度让给表单。 */
@media (max-width: 1000px) {
  /* 单列时必须显式给行高：grid 的 auto 行在 min-height:100vh 下会被拉平，
     顶栏会跟着表单一起撑到 200px 高，变成一条胖横幅。 */
  .login-page { grid-template-columns: minmax(0, 1fr); grid-template-rows: auto 1fr; }
  .brand-panel { padding: 18px 24px; border-right: none; }
  .bp-main { flex: none; gap: 0; }
  .bp-body, .bp-foot, .bp-grid { display: none; }
  .bp-glow { top: -160%; height: 340%; opacity: 0.42; }
  .form-panel { align-items: center; padding: 40px 24px 48px; }
}

@media (max-width: 520px) {
  /* 手机上顶对齐：屏幕窄、表单高，居中会让标题离顶栏忽远忽近 */
  .form-panel { align-items: flex-start; padding: 26px 18px 44px; }
  .fp-head h1 { font-size: 24px; }
  /* 一行放不下用户名 + 角色 + 说明时，把说明折到第二行，不截断 */
  .demo-row { grid-template-columns: 66px minmax(0, 1fr); row-gap: 3px; padding: 9px 8px; }
  .note { grid-column: 1 / -1; white-space: normal; }
}
</style>
