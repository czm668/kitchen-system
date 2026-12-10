<script setup>
/** 视觉监控：画面来自服务端推理流的最近一帧（前端不直连摄像头，避免抢单客户端流）。 */
import { computed, onMounted, onUnmounted, ref } from 'vue'
import { api } from '../api/client'
import InfoHint from '../components/InfoHint.vue'

const frame = ref({ available: false, reason: '', jpeg_b64: '', frame: null })
const loading = ref(false)
const error = ref('')
const paused = ref(false)
// 跟随摄像头帧率（真机约 4~5fps）：370ms 轮询 ≈ 画面近实时。
// 无新帧时后端只回几百字节增量包，轮询本身几乎不耗资源。
const intervalMs = 370
let timer = null
let inFlight = false
let lastSeq = 0

const src = computed(() => (
  frame.value.available && frame.value.jpeg_b64
    ? `data:image/jpeg;base64,${frame.value.jpeg_b64}`
    : ''
))
const tsText = computed(() => {
  const value = frame.value.frame?.frame_ts
  if (!value) return '—'
  return new Date(value).toLocaleTimeString('zh-CN', { hour12: false })
})
const headcount = computed(() => frame.value.frame?.headcount ?? '—')
const violations = computed(() => frame.value.frame?.violations ?? '—')
const disposals = computed(() => frame.value.frame?.disposals ?? '—')
const blindText = computed(() => {
  const list = frame.value.frame?.blind || []
  return list.length ? `工位 ${list.join(', ')}` : '无'
})
const stateClass = computed(() => (
  frame.value.available ? 'ok' : (loading.value ? 'wait' : 'off')
))
/** 把三态映射到全局 .tag 语义色：在线 ok / 等待 warn / 离线 danger。 */
const stateTag = computed(() => ({ ok: 'ok', wait: 'warn', off: 'danger' }[stateClass.value] || 'plain'))
const stateText = computed(() => {
  if (frame.value.available) return '画面在线'
  return error.value || frame.value.reason || '画面离线'
})

function schedule() {
  if (timer) clearTimeout(timer)
  if (paused.value) return
  timer = setTimeout(load, intervalMs)
}

async function load() {
  // 请求在途时不再发下一个：setInterval 会在服务端慢响应时叠加在途请求，
  // 页面越用越卡（2026-12-07 实测反馈的首因）。
  if (paused.value || inFlight) return
  inFlight = true
  loading.value = true
  try {
    const path = lastSeq ? `/api/vision/frame?since=${lastSeq}` : '/api/vision/frame'
    const data = await api.get(path)
    if (!data.unchanged) {
      frame.value = data
      lastSeq = data?.frame?.frame_seq || lastSeq
    } else {
      frame.value = { ...frame.value, frame: data.frame }
    }
    error.value = ''
  } catch (err) {
    error.value = err?.message || String(err)
  } finally {
    loading.value = false
    inFlight = false
    schedule()
  }
}

function toggle() {
  paused.value = !paused.value
  if (!paused.value) {
    if (timer) clearTimeout(timer)
    load()
  } else if (timer) {
    clearTimeout(timer)
    timer = null
  }
}

onMounted(load)
onUnmounted(() => { if (timer) clearTimeout(timer) })
</script>

<template>
  <div class="view">
    <header class="page-head">
      <div>
        <h1>视觉监控</h1>
        <p>
          画面取自服务端正在推理的同一路流（约 {{ intervalMs / 1000 }} 秒刷新），
          不额外占用摄像头的单客户端连接——监控打开时判定不会停。
        </p>
      </div>
      <div class="row wrap vision-actions">
        <button type="button" class="btn ghost sm" @click="toggle">
          {{ paused ? '开启自动刷新' : '暂停刷新' }}
        </button>
        <button type="button" class="btn ghost sm" @click="load">立即刷新</button>
      </div>
    </header>

    <section class="panel">
      <div class="panel-head vision-head">
        <span class="panel-title">实时画面</span>
        <div class="row wrap vision-meta">
          <span :class="['tag', stateTag]">{{ stateText }}</span>
          <span class="meta-item"><span class="meta-key">帧时间</span><span class="mono">{{ tsText }}</span></span>
          <span class="meta-item"><span class="meta-key">画面人数</span><span class="mono">{{ headcount }}</span></span>
          <span class="meta-item"><span class="meta-key">本帧违规</span><span class="mono">{{ violations }}</span></span>
          <span class="meta-item"><span class="meta-key">本帧处置</span><span class="mono">{{ disposals }}</span></span>
          <span class="meta-item"><span class="meta-key">遮挡</span><span class="mono">{{ blindText }}</span></span>
        </div>
      </div>

      <div class="panel-body">
        <div class="vision-stage" :class="stateClass">
          <img v-if="src" :src="src" alt="摄像头实时画面" />
          <div v-else class="vision-empty">
            <span class="vision-empty__dot" :class="stateClass"></span>
            <span>{{ error || frame.reason || '暂无画面（视觉链未启动或摄像头离线）' }}</span>
          </div>

          <div class="stage-badge" :class="stateClass">
            <span class="dot pulse"></span>
            <span>LIVE · {{ tsText }}</span>
          </div>
          <div class="scanline" aria-hidden="true"></div>
        </div>

        <p class="vision-tip">
          现场复核
          <InfoHint text="判定口径见「多融合 AI」与「总览」的视觉说明。摄像头未接入时此页显示离线，不影响其它功能。" label="画面说明" />
        </p>
      </div>
    </section>
  </div>
</template>

<style scoped>
/* 画面舞台「取景器」：与外层发丝线浅色仪表台刻意拉开材质反差，
   像仪表盘里嵌的一块光学取景窗。深色舞台三值仅服务本页画面区，
   不写进全局 token（不与 Web/小程序浅色 token 同源冲突）。 */
.vision-stage {
  --stage-bg: #0b1520;
  --stage-grid: rgba(90, 160, 200, 0.10);
  --stage-glow: rgba(63, 143, 185, 0.55);

  position: relative;
  display: flex;
  align-items: center;
  justify-content: center;
  min-height: 340px;
  border-radius: var(--radius);
  overflow: hidden;
  border: 1px solid var(--line);
  background-color: var(--stage-bg);
  background-image:
    linear-gradient(var(--stage-grid) 1px, transparent 1px),
    linear-gradient(90deg, var(--stage-grid) 1px, transparent 1px);
  background-size: 32px 32px;
  box-shadow: inset 0 0 0 1px rgba(255, 255, 255, 0.04), inset 0 0 64px rgba(0, 0, 0, 0.55);
}
/* 在线时边缘透一层检定蓝内光；离线保持冷暗 */
.vision-stage.ok { box-shadow: inset 0 0 0 1px rgba(63, 143, 185, 0.28), inset 0 0 64px rgba(0, 0, 0, 0.5); }
.vision-stage.wait,
.vision-stage.off { box-shadow: inset 0 0 0 1px rgba(255, 255, 255, 0.04), inset 0 0 64px rgba(0, 0, 0, 0.62); }

.vision-stage img {
  display: block;
  width: 100%;
  max-height: 68vh;
  object-fit: contain;
  position: relative;
  z-index: 1;
  image-rendering: auto;
}

/* 自上而下缓慢扫过的光带：模拟取景器刷新，纯 CSS，reduced-motion 下由全局规则压停 */
.scanline {
  position: absolute;
  left: 0;
  right: 0;
  top: -120px;
  height: 120px;
  z-index: 2;
  pointer-events: none;
  background: linear-gradient(
    to bottom,
    transparent,
    rgba(63, 143, 185, 0.08) 68%,
    rgba(127, 194, 226, 0.28) 100%
  );
  border-bottom: 1px solid rgba(127, 194, 226, 0.45);
  animation: scan 7s var(--ease-inout) infinite;
  opacity: 0;
}
@keyframes scan {
  0% { top: -120px; opacity: 0; }
  8% { opacity: 0.9; }
  88% { opacity: 0.9; }
  100% { top: 100%; opacity: 0; }
}

/* 左上角 LIVE 徽标：深底磨砂 + 细蓝边 + 语义呼吸点 */
.stage-badge {
  position: absolute;
  top: 12px;
  left: 12px;
  z-index: 3;
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 3px 9px;
  border-radius: 999px;
  font-size: var(--fs-1);
  font-variant-numeric: tabular-nums;
  letter-spacing: 0.04em;
  color: #dff1fa;
  background: rgba(8, 20, 30, 0.72);
  border: 1px solid rgba(127, 194, 226, 0.28);
  backdrop-filter: blur(4px);
}
.stage-badge.ok .dot { background: var(--ok); }
.stage-badge.wait .dot { background: var(--warn); }
.stage-badge.off .dot { background: var(--danger); }

.vision-empty {
  position: relative;
  z-index: 1;
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 10px;
  padding: 24px;
  text-align: center;
  font-size: var(--fs-2);
  color: rgba(203, 213, 225, 0.85);
}
.vision-empty__dot {
  width: 10px;
  height: 10px;
  border-radius: 50%;
  background: var(--muted);
}
.vision-empty__dot.wait { background: var(--warn); animation: dot-pulse 1.8s ease-in-out infinite; }
.vision-empty__dot.off { background: var(--danger); }

.vision-head { flex-wrap: wrap; gap: var(--sp-2) var(--sp-3); }
.vision-meta { gap: 4px 14px; }
.meta-item {
  display: inline-flex;
  align-items: baseline;
  gap: 5px;
  font-size: var(--fs-1);
}
.meta-key { color: var(--muted); }
.meta-item .mono { color: var(--text); }

.vision-tip {
  margin: var(--sp-3) 0 0;
  font-size: var(--fs-1);
  color: var(--muted);
  line-height: 1.6;
}
</style>