/**
 * 控制页「实时总览」状态与命令（A7-09）：三通道 + 独立 GPIO 信号。
 *
 * 这一页是全系统**唯一能真正动硬件**的地方，所以它的设计取向和其它页面不同：
 * 别的页面追求「一眼看清」，这一页追求「不可能点错」。
 *
 * ## 三通道动作为什么要输动作名才给执行
 *
 * 燃气阀、排风、工位电三个按钮排在一起，误点的代价完全不同：关排风只是油烟大，
 * 关工位电是断掉正在炒菜的灶，关燃气阀会让整条线停下来。`ConfirmDialog` 要求
 * 把服务端登记的动作名（`gas_valve_close` 这种）**原样打一遍**，等于强制操作者
 * 读一遍自己要做什么。这一层只是 UI 防误触，**真正的闸门在服务端**：
 * `InterlockController.request()` 收到 `manual_confirmed=false` 会直接抛错，
 * 绕过页面调接口一样拦得住。
 *
 * 通道状态、动作清单与复核票数全部来自 `live.overview` / `meta` 的聚合快照，
 * 本模块不自己维护一份「通道状态」，避免大屏与手机说法不一致。
 */
import { computed, ref } from 'vue'
import { api } from '../api/client'
import { can } from '../stores/auth'
import { channels, refresh } from '../stores/live'
import { toastError, toastOk, toastWarn } from './useToast'
import { CHANNEL_STATE } from '../utils/format'
import { createRequestScope } from '../utils/requestScope'

/** 动作按通道分组；声光/语音是独立 GPIO，不能混进三通道卡片。 */
const CHANNEL_META = {
  CH1: { label: '燃气电磁阀', hint: '常开触点 + 常闭阀体：断电即关，得电才开', icon: 'flame' },
  CH2: { label: '排风扇', hint: '与罩温/消毒柜温度联动，超温强制开启', icon: 'fan' },
  CH3: { label: '工位插座', hint: '行为类违规切断；复位需 Web + TFT 双通道复核', icon: 'plug' },
}

const GUARD_LABEL = {
  'guard:gas_surge': '燃气突变',
  'guard:thermal_fan': '超温',
  'guard:flame_unattended': '长时无人',
}

export function useControlChannels({ meta, busy, loadAudit }) {
  /** 二次确认的目标动作。 */
  const pending = ref(null)

  /** 重启状态未知的人工核查说明，提交前禁止留空。 */
  const restartDetail = ref('')

  const actionScope = createRequestScope()

  const canTrip = computed(() => can('channel.trip'))
  const canRestore = computed(() => can('channel.restore'))
  const canReview = computed(() => can('channel.review'))

  const actionsByChannel = computed(() => {
    const out = { CH1: [], CH2: [], CH3: [], GPIO_SIGNAL: [] }
    for (const row of meta.value?.actions || []) {
      if (!out[row.channel]) out[row.channel] = []
      out[row.channel].push(row)
    }
    return out
  })

  const stateLabel = (state) => CHANNEL_STATE[state]?.label || state
  const stateTone = (state) => CHANNEL_STATE[state]?.tone || 'plain'

  /** 三通道 + 复核票数，全部来自 `overview` 的聚合快照。 */
  const channelRows = computed(() => channels.value
    .filter((row) => CHANNEL_META[row.name])
    .map((row) => ({
      ...row,
      ...(CHANNEL_META[row.name] || {}),
      stateLabel: stateLabel(row.state),
      tone: stateTone(row.state),
      sources: Object.keys(row.sources || {}),
      reviews: row.reviewers?.length || 0,
    })))

  const guardCount = Object.keys(GUARD_LABEL).length

  function actionsOf(channel, kind) {
    return (actionsByChannel.value[channel] || [])
      .filter((row) => (kind === 'signal' ? row.kind === 'signal' : row.kind !== 'signal'))
      .filter((row) => (row.kind === 'restore' ? canRestore.value : canTrip.value))
  }

  function askAction(action, label) {
    pending.value = { action, label, kind: 'channel' }
  }

  function askRestartAcknowledgement(channel) {
    restartDetail.value = ''
    pending.value = { channel, label: `确认 ${channel} 重启状态未知`, kind: 'acknowledge' }
  }

  async function runChannelAction({ typed }) {
    const target = pending.value
    if (!target) return
    if (target.kind === 'acknowledge') {
      const eventDetail = restartDetail.value.trim()
      if (!eventDetail) {
        toastWarn('请填写现场核查与处置详情')
        return
      }
      busy.value = `acknowledge:${target.channel}`
      const token = actionScope.begin()
      try {
        const data = await api.post(
          `/api/channels/${target.channel}/restart-unknown/acknowledge`,
          { event_detail: eventDetail },
        )
        if (!actionScope.isCurrent(token)) return
        toastOk(`${target.label}：${stateLabel(data.state)}`)
        pending.value = null
        restartDetail.value = ''
        if (data.warnings?.length) toastWarn(data.warnings.join('；'))
        try {
          await Promise.all([refresh({ silent: true }), loadAudit()])
        } catch {
          if (actionScope.isCurrent(token)) toastWarn('确认已生效，但页面刷新失败，请手动刷新')
        }
      } catch (err) {
        if (!actionScope.isCurrent(token)) return
        toastError(err, '重启状态确认失败')
        await refresh({ silent: true })
      } finally {
        if (actionScope.isCurrent(token)) busy.value = ''
      }
      return
    }
    busy.value = target.action
    const token = actionScope.begin()
    try {
      const data = await api.post(
        `/api/channels/${channelOfAction(target.action)}/actions`,
        { action: target.action, manual_confirmed: Boolean(typed) },
      )
      if (!actionScope.isCurrent(token)) return
      // 动作用返回值即时更新，不等 400ms 合并刷新——现场要看到「按下去就变了」
      toastOk(`${target.label}：${data.state === 'signal' ? '已下发' : stateLabel(data.state)}`)
      pending.value = null
      try {
        await Promise.all([refresh({ silent: true }), loadAudit()])
      } catch {
        if (actionScope.isCurrent(token)) toastWarn('动作已生效，但页面刷新失败，请手动刷新')
      }
    } catch (err) {
      if (!actionScope.isCurrent(token)) return
      toastError(err, '动作被拒绝')
      pending.value = null
      await refresh({ silent: true })
    } finally {
      if (actionScope.isCurrent(token)) busy.value = ''
    }
  }

  function channelOfAction(action) {
    const found = (meta.value?.actions || []).find((row) => row.action === action)
    return found?.channel || 'CH1'
  }

  async function reviewChannel(name, source = 'web') {
    busy.value = `review:${name}`
    const token = actionScope.begin()
    try {
      const data = await api.post(`/api/channels/${name}/review`, { channel: name, review_source: source })
      if (!actionScope.isCurrent(token)) return
      toastOk(`已登记本端复核（${data.reviewers.length}/2）：${data.reviewers.join(' + ')}`)
      await Promise.all([refresh({ silent: true }), loadAudit()])
    } catch (err) {
      if (!actionScope.isCurrent(token)) toastError(err, '复核登记失败')
    } finally {
      if (actionScope.isCurrent(token)) busy.value = ''
    }
  }

  function dispose() {
    actionScope.invalidate()
  }

  return {
    pending, restartDetail, canTrip, canRestore, canReview,
    actionsByChannel, channelRows, guardCount, GUARD_LABEL, CHANNEL_META,
    stateLabel, stateTone, actionsOf, askAction, askRestartAcknowledgement,
    runChannelAction, channelOfAction, reviewChannel, dispose,
  }
}
