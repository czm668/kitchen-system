// 查询条件变化或新请求开始时使旧响应失效；响应写入前必须再次核对代次。
export function createRequestScope() {
  let generation = 0
  return {
    begin() {
      generation += 1
      return generation
    },
    invalidate() {
      generation += 1
      return generation
    },
    isCurrent(token) {
      return generation === token
    },
    get generation() { return generation },
  }
}
