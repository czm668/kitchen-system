/**
 * AI Provider 5 态状态机的前端映射（21 号契约 §10 T20 / 13 号设计 §状态机）。
 *
 * 后端 `RuntimeProvider` 另有 `OFFLINE_RULE` 正常产品态；它等价于前端
 * `UNCONFIGURED`（未配置 Key，走离线规则兜底），由调用方先做一次映射。
 * 这里只负责「状态 → 文案 / 顺序 / 降级原因」的纯函数，便于单测。
 */

export const AI_STATES = [
  { key: 'UNCONFIGURED', label: '未配置', hint: '离线规则兜底（正常产品态）' },
  { key: 'PREFLIGHT', label: '预检', hint: '正在探测模型端点，尚未放行在线调用' },
  { key: 'ONLINE_READY', label: '在线', hint: '预检通过，允许按灰度调用在线模型' },
  { key: 'DEGRADED', label: '降级', hint: '连续失败达到阈值，已回退离线规则' },
  // 自托管字体子集不含「熔」字，UI 用「断开」表达 CIRCUIT_OPEN（语义不变）
  { key: 'CIRCUIT_OPEN', label: '断开', hint: '需人工复位；后台不会自动探活' },
]

/** 后端态 → 前端 5 态。`OFFLINE_RULE` 归入未配置（正常兜底，不是故障）。 */
export function normalizeAiState(state) {
  if (!state || state === 'OFFLINE_RULE') return 'UNCONFIGURED'
  return AI_STATES.some((item) => item.key === state) ? state : 'UNCONFIGURED'
}

export function aiStateIndex(state) {
  const key = normalizeAiState(state)
  const index = AI_STATES.findIndex((item) => item.key === key)
  return index < 0 ? 0 : index
}

export function aiStateMeta(state) {
  const key = normalizeAiState(state)
  return AI_STATES.find((item) => item.key === key) || AI_STATES[0]
}

/**
 * 降级 / 熔断原因文案。**必须返回可读文字**——契约禁止仅靠颜色传状态。
 * `provider` 是 `/api/ai/overview` 的 provider 视图（可能缺字段）。
 */
export function aiReasonText(state, provider = {}) {
  const key = normalizeAiState(state)
  if (key === 'UNCONFIGURED') {
    return provider.mode === 'live'
      ? '在线配置已保存但尚未预检，当前仍走离线规则'
      : '未配置 Key，走离线规则兜底（正常产品态，不是故障）'
  }
  if (key === 'PREFLIGHT') return '预检进行中；未通过前不会发起在线调用'
  if (key === 'ONLINE_READY') return '预检通过；在线调用受场景灰度与 L2 价签约束'
  const failures = provider.consecutive_failures
  const threshold = provider.failure_threshold
  const counter = failures != null && threshold != null ? `连续失败 ${failures}/${threshold}` : '连续失败'
  if (key === 'DEGRADED') {
    return provider.last_error ? `${counter}：${provider.last_error}` : counter
  }
  if (key === 'CIRCUIT_OPEN') {
    return provider.last_error
      ? `已断开，需人工复位：${provider.last_error}`
      : '已断开，需人工复位；后台不会自动探活'
  }
  return ''
}
