# 返修前基线（非当前实测）

> **本目录中的 JSON 全部是 2026-12-04 第 6 步复审返修「之前」测得的旧值，
> 不是当前实测结果。任何人不得引用本目录的数字作为现状依据。**

## 为什么保留这些文件

第 6 步复审 RETURN 清单的 P0-3（分隔线远超门禁）返修前，探针 `tools/ui_probe.py`
用的是一个**后来被判定为口径错误**的 `borderCount` 统计 —— 它把表单控件自身边框、
徽标/标签的等宽描边全部计入，导致任何带表单或表格的页面都不可能 ≤12。

返修时探针改为 `structuralLines`（只数 border-top / border-left，排除组件自身描边）。
两套口径**数字不可比**，`borderCount` 已从探针输出中彻底移除。

保留旧值的唯一目的：留一条「返修前是什么样」的对照线，便于复核者确认
返修确实改善了现状，而不是把口径换掉后数字自然变小。

## 本目录内容（全部为返修前基线）

| 文件 | 返修前 `borderCount`（旧口径，已废弃） | 返修后 `structuralLines`（现行口径） |
|---|---|---|
| `375-orders-light.json` | **96** | **1**（`div` × 1） |
| `375-tickets-light.json` | **76** | **0** |
| `375-control-light.json` | **37** | **4**（`div` × 4） |
| `375-kpi-light.json` | **39** | 见 `../375-light/kpi.json` |
| `375-kpi-reduce.json` | **39** | 见 `../375-light/kpi.json`（reduce 专项见 `../375-kpi-reduce.json`） |
| `375-kpi-stress.json` | **39** | 见 `../375-light/kpi.json`（stress 专项见 `../375-kpi-stress.json`） |
| `375-compliance-light.json` | **18** | **0** |

> 注：`kpi-reduce` / `kpi-stress` 两份是**专项**证据（reduced-motion 残留、375px 撑破测试），
> 不属于 12 页批量探针（`375-light/`）的替代品 —— 现行专项版在**上一级目录**，
> 文件名保持 `375-kpi-reduce.json` / `375-kpi-stress.json`。

## 当前实测在哪里

| 需要的数据 | 现行文件 |
|---|---|
| 12 页 DOM 探针（structuralLines / colorBars / 触摸目标 / 溢出…） | `../375-light/*.json`（12 份） |
| 键盘 Tab 焦点环遮挡扫描 | `../focus-scan/*.json`（12 份） |
| 焦点环 WCAG 对比度（未模糊态） | `../focus-contrast-{light,dark}-*.json`（10 份） |
| 原生复合控件内部焦点指示取证 | `../focus-inner/{finance,credential}.json` + `../focus-inner/shots-*/` |
| reduced-motion 专项 | `../375-kpi-reduce.json` |
| 375px 撑破专项 | `../375-kpi-stress.json` |

## 判定标准与本目录的关系

本目录**不参与任何门禁判定**，仅作历史追溯用。复审判定一律以上表「当前实测」列的文件为准。

（依据：第 6 步复审结论 P1-9 ——「返修前旧证据未清理会被误读为当前实测」）
