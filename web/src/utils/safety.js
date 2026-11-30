// 安全摘要只从同一个快照派生，避免“主卡待复位、副标题保护未触发”互相否定。
const GUARD_LABEL = {
  'guard:gas_surge': '燃气突变',
  'guard:thermal_fan': '超温联动',
  'guard:flame_unattended': '长时无人',
}

export function deriveSafetyState({ overview, tripped = [], pendingChannels = [], pendingTickets = [], error = '', connection = '' }) {
  const activeLabels = tripped.map((key) => GUARD_LABEL[key] || key)
  const counts = {
    triggered: tripped.length,
    pendingChannels: pendingChannels.length,
    pendingTickets: pendingTickets.length,
  }
  const facts = []
  if (counts.triggered) facts.push(`活动触发源：${activeLabels.join('、')}；保持保护输出`)
  if (counts.pendingChannels) facts.push(`${counts.pendingChannels} 个通道信号已回落，仍待人工复位与复核`)
  if (counts.pendingTickets) facts.push(`${counts.pendingTickets} 张安全工单未闭环`)
  const guardSummary = facts.length
    ? facts.join('；')
    : '当前无活动触发源、待复位通道或未闭环安全工单'

  const base = { guardSummary, counts }
  if (!overview) return { ...base, tone: 'warn', title: '正在取得安全状态', text: '未取得快照前，不作可继续生产判断。' }
  if (error || connection === 'offline') return { ...base, tone: 'danger', title: '状态可能过期：须人工核验', text: error || '实时连接离线，当前摘要不能作为安全结论。' }
  if (overview.online === false) return { ...base, tone: 'danger', title: '设备链路离线', text: '禁止远程复位，按现场预案核验。' }
  if (tripped.length) return { ...base, tone: 'danger', title: '保护已触发', text: '停止相关作业，保持保护输出。' }
  if (pendingChannels.length) return { ...base, tone: 'danger', title: '联锁待人工复位', text: '信号已回落不等于恢复，先处置与复核。' }
  if (overview.degrade?.severity !== 'normal') return { ...base, tone: 'warn', title: '安全能力降级', text: '按顶部降级说明值守，恢复前不得依赖失效能力。' }
  if (pendingTickets.length) return { ...base, tone: 'warn', title: '工单待闭环', text: '完成复核与关单后，待办才会清零。' }
  return { ...base, tone: 'ok', title: '保护正常，待办已清零', text: '当前无活动触发、待复位或未闭环工单。' }
}
