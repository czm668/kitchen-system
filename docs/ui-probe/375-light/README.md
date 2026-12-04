# 375px 探针证据 —— 目录分工

> 本目录是 **12 页批量 DOM 探针**的现行实测（`tools/ui_probe.py --routes`）。
> 根目录的 `375-*.json` 是**单页专项/补测**（reduced-motion、stress 等）。
> 两者都是当前实测，**旧值不在这里**。

## 分工

| 位置 | 内容 | 何时产生 |
|---|---|---|
| `../375-light/*.json`（12 份） | 12 页批量探针：structuralLines / colorBars / 触摸目标 / 横向溢出 / 首屏可交互数 | `python tools\ui_probe.py --routes ai,compliance,... --out-dir docs\ui-probe\375-light` |
| `../375-<route>-light.json` | 单页补测（与上表同口径、同一探针） | `python tools\ui_probe.py --route <route> --out ...` |
| `../375-kpi-reduce.json` | reduced-motion 专项（模拟 `prefers-reduced-motion: reduce`） | 加 `--reduce` |
| `../375-kpi-stress.json` | 375px 撑破专项（注入长串/长 URL） | 加 `--stress` |
| `../baseline-before-fix/` | **返修前基线，非当前实测** | 第 6 步复审 P0-3 返修**之前**的旧口径数据 |

## 唯一权威来源

判定「12 页分隔线 ≤12」「色条 = 0」等，一律以 `../375-light/*.json` 为准
（12 页全覆盖，口径统一）。根目录单页文件是同口径补测，两者在同一份探针下产生，
数值一致。

> 例外：`kpi` 页 `structuralLines` 在两次运行间为 10 与 9 的差异，
> 原因是 `SafetyBand.vue` 的 `li.chain-node.node-action` 由 `v-if="action"` 控制 ——
> **数据驱动的动态节点**（后端有无整改动作），不是探针口径问题。两值均 ≤12。

## 旧口径 `borderCount` 已废弃

第 6 步复审 P0-3 判定用的是 `structuralLines`（只数 `border-top`/`border-left`，
排除组件自身描边）。旧的 `borderCount` 口径把表单控件边框、徽标描边全计入，
数字不可比，已从探针输出中彻底移除。旧值全部归档在 `../baseline-before-fix/`，
**不参与任何门禁判定**。

（依据：第 6 步复审结论 P1-9 —— 返修前旧证据未清理会被误读为当前实测）
