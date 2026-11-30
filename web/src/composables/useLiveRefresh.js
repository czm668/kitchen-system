import { onBeforeUnmount, onMounted } from 'vue'
import { subscribeConnection, subscribeEvents } from '../stores/live'
import { BUSINESS_EVENT_KINDS } from '../api/stream'

/**
 * 业务页实时刷新：相关事件防抖触发，页面隐藏暂停，恢复可见或重连时立即补齐。
 * loader 自行处理错误；这里的兜底轮询只覆盖事件丢失，不替代首屏 load()。
 */
export function useLiveRefresh(loader, { events = BUSINESS_EVENT_KINDS, intervalMs = 30000 } = {}) {
  const wanted = new Set(events)
  let timer = null
  let pollTimer = null
  let running = null
  let queued = false
  let disposed = false

  const visible = () => !document.hidden
  const run = () => {
    if (disposed || !visible()) return Promise.resolve()
    if (running) {
      queued = true
      return running
    }
    running = Promise.resolve()
      .then(() => loader({ silent: true }))
      .catch(() => { /* 页面 loader 已呈现持续错误态 */ })
      .finally(() => {
        running = null
        if (queued) {
          queued = false
          if (!disposed && visible()) run()
        }
      })
    return running
  }
  const schedule = () => {
    if (disposed || !visible()) return
    if (timer) return
    timer = setTimeout(() => { timer = null; run() }, 350)
  }
  const startPolling = () => {
    if (pollTimer || !visible()) return
    pollTimer = setInterval(run, intervalMs)
  }
  const stopPolling = () => {
    if (pollTimer) clearInterval(pollTimer)
    pollTimer = null
  }
  const onVisibility = () => {
    if (visible()) { run(); startPolling() }
    else {
      if (timer) clearTimeout(timer)
      timer = null
      stopPolling()
    }
  }

  const offEvents = subscribeEvents((event) => {
    if (wanted.has(event.kind)) schedule()
  })
  const offConnection = subscribeConnection((state) => {
    if (state === 'live' || state === 'polling') schedule()
  })

  onMounted(() => {
    document.addEventListener('visibilitychange', onVisibility)
    startPolling()
  })
  onBeforeUnmount(() => {
    disposed = true
    offEvents()
    offConnection()
    document.removeEventListener('visibilitychange', onVisibility)
    if (timer) clearTimeout(timer)
    stopPolling()
  })
}
