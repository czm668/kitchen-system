# 属性测试（零新增依赖）

本目录是「测试增强工作线」的交付物：不引入 hypothesis，随机源只用标准库
`random.Random(seed)`，test 组依赖保持不变（pytest + ruff）。

## 怎么跑

工程根：`02_项目代码/kitchen`（Windows PowerShell）

```powershell
# 只跑属性测试
python -m pytest -q tests/properties

# 全量（含属性测试）
python -m pytest -q
```

## 七条不变量与用例数

| 文件 | 属性 | 默认用例数 |
|---|---|---|
| `test_p1_audit_chain.py` | P1 审计链：写入必 ok / 单行改动必失败 / 中间行删除必失败 | 每项 120 组 |
| `test_p2_masking.py` | P2 脱敏：敏感值明文不落盘 | 200 |
| `test_p3_idempotency.py` | P3 幂等：同键重复提交不增加订单/事件 | 200 |
| `test_p4_state_machine.py` | P4 状态机：只走合法边，随机序列后状态合法 | 200 |
| `test_p5_threshold.py` | P5 阈值裁决：抖动下翻转次数受冷却上限约束 | 200 |
| `test_p6_numeric.py` | P6 数值边界：称重容差与金额半分舍入不累计漂移 | 各 200 |
| `test_p7_time_scale.py` | P7 演示换算：同 scale 幂等 / 公式精确 / ×1 不加速 | 30 组 |

## 改种子与复现失败

种子集中定义在 `framework.py::DEFAULT_SEED`。任何用例都可显式传 `seed=`：

```python
run_property("P2_脱敏", generate, check, seed=12345, cases=200)
```

失败信息固定包含五项，照抄即可复现：

```
属性失败：P1_审计链_单行内容改动必失败
  种子：20261204
  用例序号：37
  断言失败位置：.../test_p1_audit_chain.py:NN in _check
  原因：AssertionError: ...
  最近输入样本（最多 3 个，含失败样本）：
    #35: ...
    #36: ...
    #37: ...  ← 失败
```

同一种子连跑 3 次结果一致（`test_framework.py` 有零 flaky 自检）；生成器不得
使用 `random` 全局状态、时间、网络或文件系统遍历顺序。

## 已知边界

- 简化版 shrinking：失败只回溯「种子 + 最近 3 个输入」，不做 hypothesis 式
  逐字段最小化。
- 属性测试**只声明不变量，不修实现**。撞出真 bug 时按契约记录「输入/期望/
  实际」，修实现属于另一条工作线。
