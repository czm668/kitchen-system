/**
 * 控制页「危险操作」状态与命令（A7-09）：档位真切换 + 模拟报警注入。
 *
 * ## 档位真切换的四道保险（对应 POST /api/profile）
 * 1. 前置预检：先 dry_run 问服务端「切过去哪些判据会立即越界」，结果不回来
 *    确认按钮不放行——不让用户在不知情时「引爆」系统；
 * 2. 权限 + 二次确认：入口只在 param.write 角色下渲染，且必须过确认框；
 * 3. 失败回滚：确认后才动 Tab，接口失败时查看档位退回生效档位并红色播报，
 *    UI 状态永远跟引擎走，不允许「前端收档、后端营业」的错位；
 * 4. 结果播报：Toast 是「动作 + 后果」双播报（切到哪 + 谁越限 + 联动了什么），
 *    不许只说「切换成功」。
 *
 * ## 为什么模拟注入单独成组
 * 注入只影响下一帧采样，不改阈值、不改保护逻辑；它带 `demo` 标记进事件流并写
 * 审计，仅限非生产演示环境。与阈值编辑分开，避免「改配置」和「造一次假读数」
 * 被当成同一类操作。
 */
import { computed, ref } from 'vue'
import { api } from '../api/client'
import { refresh } from '../stores/live'
import { toastError, toastOk, toastWarn } from './useToast'
import { createRequestScope } from '../utils/requestScope'

const INJECT_PRESETS = [
  { key: 'gas', label: '燃气泄漏', metrics: { gas_level: 0.92 }, note: '连续 2 个采样点后关阀' },
  { key: 'flame', label: '明火离人', metrics: { flame_b: 1.0 }, note: '12 秒（演示按加速折算）' },
  { key: 'thermal', label: '排烟超温', metrics: { hood_temp: 292.0 }, note: '罩温 ≥280℃ 强制开风机' },
]

export function useControlDanger(control) {
  const { busy, params, effectiveTier, viewTier, tierLabel, actionLabel,
    metricLabel, displayUnit, canParam, loadAudit } = control
  const TIER_KEYS = control.TIER_KEYS

  const actionScope = createRequestScope()

  const pendingTier = ref(null)
  const tierCheck = ref(null)
  const tierCheckBusy = ref(false)

  const manualProfile = computed(() => params.value?.manual_profile || null)

  const switchDesc = computed(() => {
    if (!pendingTier.value) return ''
    return `确认将系统从「${tierLabel(effectiveTier.value)}」切换为「${tierLabel(pendingTier.value.key)}」？`
  })

  const switchWarning = computed(() => {
    if (!pendingTier.value) return ''
    const check = tierCheck.value
    if (tierCheckBusy.value || !check) return '预检结果未就绪，请等待或取消后重试。'
    if (check.would_fire?.length) {
      return '当前有读数已超过该档阈值：切换后保护立即联动（排风/关阀/报警），请先确认现场可接受。'
    }
    return ''
  })

  async function askSwitchTier(key) {
    if (!canParam.value || busy.value) return
    pendingTier.value = { key }
    tierCheck.value = null
    tierCheckBusy.value = true
    const token = actionScope.begin()
    try {
      tierCheck.value = await api.post('/api/profile', { profile: key, dry_run: true })
    } catch (err) {
      if (!actionScope.isCurrent(token)) return
      toastError(err, '切换预检失败，未做任何修改')
      pendingTier.value = null
    } finally {
      if (actionScope.isCurrent(token)) tierCheckBusy.value = false
    }
  }

  function tierFireText(row) {
    const label = metricLabel(row.metric)
    const unit = displayUnit(row.metric)
    const below = row.lower_bound != null && row.value < row.lower_bound
    const bound = `${below ? '下限' : '上限'} ${below ? row.lower_bound : row.upper_bound}${unit}`
    const sustain = row.duration_sec ? `（需持续 ${row.duration_sec} 秒才确认）` : ''
    return `${label} 当前 ${row.value}${unit}，超该档${bound}${sustain}`
  }

  async function runSwitchTier() {
    const target = pendingTier.value
    if (!target || busy.value || tierCheckBusy.value) return
    busy.value = 'profile'
    const token = actionScope.begin()
    try {
      const data = await api.post('/api/profile', { profile: target.key })
      if (!actionScope.isCurrent(token)) return
      // 本地立即更新生效档位，不等 400ms 合并刷新——现场要看到「切过去就生效」
      if (params.value) {
        params.value = {
          ...params.value,
          profile: data.profile,
          manual_profile: data.manual ? data.profile : null,
          schedule_profile: data.schedule_profile,
        }
      }
      pendingTier.value = null
      tierCheck.value = null
      const label = tierLabel(target.key)
      if (data.fired?.length) {
        const metrics = [...new Set(data.fired.map((row) => metricLabel(row.metric)))]
        const acts = [...new Set((data.actions || []).map(actionLabel))]
        toastWarn(`已切换至 [${label}]；${metrics.join('、')}越限，已联动：${acts.join('、') || '无硬件动作'}`)
      } else {
        toastOk(`已切换至 [${label}]，全部判据已按新档位生效`)
      }
      try {
        await Promise.all([refresh({ silent: true }), loadAudit()])
      } catch {
        /* 档位已生效，后台刷新失败不阻塞主流程 */
      }
    } catch (err) {
      if (!actionScope.isCurrent(token)) return
      // 保险三：失败回滚。查看档位退回生效档位，保证 Tab 与引擎一致
      toastError(err, `切换至 [${tierLabel(target.key)}] 失败，系统保持原档位`)
      viewTier.value = effectiveTier.value
      pendingTier.value = null
      tierCheck.value = null
      try { await refresh({ silent: true }) } catch { /* 忽略 */ }
    } finally {
      if (actionScope.isCurrent(token)) busy.value = ''
    }
  }

  async function restoreAuto() {
    if (busy.value || !canParam.value) return
    busy.value = 'profile'
    const token = actionScope.begin()
    try {
      const data = await api.post('/api/profile', { profile: 'auto' })
      if (!actionScope.isCurrent(token)) return
      if (params.value) {
        params.value = {
          ...params.value,
          profile: data.profile,
          manual_profile: null,
          schedule_profile: data.schedule_profile,
        }
      }
      toastOk(`已交还排班自动，当前档位 [${tierLabel(data.profile)}]`)
      try {
        await Promise.all([refresh({ silent: true }), loadAudit()])
      } catch { /* 忽略 */ }
    } catch (err) {
      if (!actionScope.isCurrent(token)) return
      toastError(err, '恢复排班自动失败，档位保持人工接管')
      try { await refresh({ silent: true }) } catch { /* 忽略 */ }
    } finally {
      if (actionScope.isCurrent(token)) busy.value = ''
    }
  }

  async function inject(preset) {
    busy.value = `inject:${preset.key}`
    const token = actionScope.begin()
    try {
      const data = await api.post('/api/demo/inject', { metrics: preset.metrics })
      if (!actionScope.isCurrent(token)) return
      const guards = (data.guards || []).map((row) => row.rule_id).join('、')
      toastOk(guards ? `已注入${preset.label} → 保护触发：${guards}` : `已注入${preset.label}（本帧未触发保护）`)
      await Promise.all([refresh({ silent: true }), loadAudit()])
    } catch (err) {
      if (!actionScope.isCurrent(token)) toastError(err, '注入失败')
    } finally {
      if (actionScope.isCurrent(token)) busy.value = ''
    }
  }

  function dispose() {
    actionScope.invalidate()
  }

  return {
    pendingTier, tierCheck, tierCheckBusy, manualProfile,
    switchDesc, switchWarning, askSwitchTier, tierFireText, runSwitchTier, restoreAuto,
    inject, INJECT_PRESETS, TIER_KEYS, dispose,
  }
}
