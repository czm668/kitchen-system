# P1-8 三处 noFocusRing 的完整取证（type + 聚焦截图 + 内部指示可见性）

> 复审要求：「3 处逐个给出『type 属性 + 聚焦截图 + 内部焦点指示是否可见』三件套。
> 若内部也不可见 → 是真缺陷，按 P0 处理。」
>
> **结论：3 处均为原生复合控件 `<input type="date">`，内部焦点指示**可见**，
> 且同一控件的另一个 Tab 停靠点外层焦点环**正常可见**。不构成缺陷，不升级 P0。**

---

## 1. 三件套逐项证据

### 1.1 type 属性（探针必须读出来，不能留空）

`tools/focus_tab_scan.py` 已改造：JS 探针新增 `type` / `inputMode` / `ariaLabel` 三个字段，
并新增 `noRingCategory`（分类）、`isTrueDefect`（是否真缺陷）、`hostFocusLost`（宿主是否失焦）。

实测结果（`docs/ui-probe/focus-scan/*.json`，12 页全量重跑）：

| 页面 | tabIndex | `type` 属性 | class | `noRingCategory` | `isTrueDefect` |
|---|---|---|---|---|---|
| `credential` | 5 | **`"date"`** | `input date-input` | native-composite-internal-segment | **false** |
| `finance` | 8 | **`"date"`** | `input sm` | native-composite-internal-segment | **false** |
| `finance` | 10 | **`"date"`** | `input sm` | native-composite-internal-segment | **false** |

**12 页合计：原生复合控件 3 处，真缺陷 0 处；被遮挡的焦点环 0 处。**

复核命令：

```powershell
cd D:\liulan1\毕设\kitchen-system\02_项目代码\kitchen
Get-ChildItem docs\ui-probe\focus-scan\*.json | ForEach-Object {
  $d = Get-Content $_ -Raw | ConvertFrom-Json
  foreach ($n in $d.noFocusRing) {
    "{0,-14} type={1,-8} cls={2,-20} defect={3}" -f `
      $d.route, $n.type, $n.cls, $n.isTrueDefect
  }
}
```

**交叉验证**：全站 `type="date"` 的 input 只有 3 处，与 focus-scan 报出的 3 处完全对应：

```
web/src/views/FinanceView.vue:312          <input v-model="start" class="input sm" type="date" ...>
web/src/views/FinanceView.vue:314          <input v-model="end"   class="input sm" type="date" ...>
web/src/views/ComplianceCredentialView.vue:196  <input v-model="date" class="input date-input" type="date" ...>
```

> 复审指出的「finance 那 2 处无 date 迹象」—— 属实：它们的 class 确实只是 `input sm`
> （没有 `date-input` 专属类名），**上一轮我据 class 名推断 type，是不严谨的**。
> 本轮改为直接从 DOM 读 `type` 属性，结论与 class 推断一致，但证据链现在不依赖 class 命名。

---

### 1.2 聚焦态截图

`tools/focus_inner_indicator.py` 产出，真键盘 Tab 遍历（CDP `Input.dispatchKeyEvent`），
逐停靠点截图 + 4 倍最近邻放大裁图：

| 路径 | 内容 |
|---|---|
| `docs/ui-probe/focus-inner/shots-finance/tab07-input-date-focused-zoom4x.png` | finance 起始日期，**外层蓝环 + 内部 yyyy 段蓝底高亮**，两者同时可见 |
| `docs/ui-probe/focus-inner/shots-finance/tab08-input-date-focused-zoom4x.png` | finance 起始日期，**外层无环**，焦点落在框内**日历 picker 图标**上（Chrome 自绘黑色方框） |
| `docs/ui-probe/focus-inner/shots-credential/tab04-input-date-focused-zoom4x.png` | credential 检查日期，外层蓝环 + 内部 yyyy 段高亮 |
| `docs/ui-probe/focus-inner/shots-credential/tab05-input-date-focused-zoom4x.png` | credential 检查日期，外层无环，内部 picker 图标黑框 |
| `docs/ui-probe/focus-inner/shots-*/tab*-baseline.png` | 同区域「无焦点」基线图，用于像素比对 |
| `docs/ui-probe/focus-inner/shots-*/tab*-focused.png` | 聚焦态整屏截图 |

---

### 1.3 内部焦点指示是否可见（关键判定）

**方法**：先抓一张「无焦点」基线截图（focus 挪到 body），再逐个 Tab 停靠点抓聚焦态截图，
两者**逐像素比对**，分别统计：

- **控件外部**（outline 应出现的区域，外扩 8px）→ 判「外层焦点环是否画出」
- **控件内部**（控件矩形本身）→ 判「Chrome 自绘的内部指示是否画出」

变化像素 > 0 且 maxDelta ≥ 30 判为「可见」。

**实测结果**：

| 页面 | 停靠点 | `:focus` | `:focus-visible` | outline 计算值 | 外环像素变化 | 内部像素变化 | 内部主色 | 判定 |
|---|---|---|---|---|---|---|---|---|
| finance | tab#7 | true | **true** | `solid 2px offset 2px` | **1496** | 1294 | `#3277d6` | **外层环可见** |
| finance | tab#8 | **false** | false | `none 3px offset 0px` | 0 | **144** | `#101010` | **内部指示可见** |
| finance | tab#9 | true | **true** | `solid 2px offset 2px` | **1496** | 1294 | `#3277d6` | **外层环可见** |
| finance | tab#10 | **false** | false | `none 3px offset 0px` | 0 | **144** | `#101010` | **内部指示可见** |
| credential | tab#4 | true | **true** | `solid 2px offset 2px` | **1720** | 1350 | `#3277d6` | **外层环可见** |
| credential | tab#5 | **false** | false | `none 3px offset 0px` | 0 | **144** | `#101010` | **内部指示可见** |

**「用户看得见」的完整论证（三层）**：

1. **每个 date input 在 Tab 序列里有两个停靠点**。第 1 个停在控件整体上，
   `:focus-visible` 命中 → 我们的全局焦点环正常画出（外环 1496~1720 像素变化，
   环色 `#3277d6`）；第 2 个停在内部控件上，外层环不画，但 Chrome 自绘指示可见。
   **因此焦点从未丢失** —— 上轮报告「3 处无焦点环」的说法只覆盖了第 2 类停靠点，
   没说清第 1 类停靠点外层环是正常的。这是对上轮表述的补充。
2. **第 2 类停靠点（外层无环）内部确有可见指示**：控件内部 144 像素变化、
   maxDelta 235、主色 `#101010`（纯黑）—— 放大截图显示是框内**日历 picker 图标
   被画了黑色焦点方框**。黑框对底色的对比度远高于 3:1，用户明确看得见焦点在哪。
3. **焦点确实落在内部**（不是我们的探针漏判）：该停靠点 `document.activeElement`
   仍是宿主 `<input type="date">`，但 `e.matches(':focus')` 返回 **false**、
   `e.matches(':focus-visible')` 返回 **false** —— 这是 Blink 把真焦点交给
   **UA shadow root 内部控件**的典型特征（宿主失焦）。该 shadow root 是**闭合模式**
   （`e.shadowRoot === null`），JS 读不到内部 DOM，故只能靠像素比对取证。

---

## 2. 对上轮报告的自我更正

| 上轮表述 | 本轮更正 |
|---|---|
| 「3 处 noFocusRing 全是 `<input type="date">`（Chrome 原生复合控件，焦点在内部 shadow segment）」 | **type 事实成立**，但当时**证据链不成立** —— 探针没输出 type 字段，复核者无法自证，是靠 class 名 + 源码反推的。本轮改为从 DOM 直读 `type` 属性，并加代码级交叉验证。 |
| 「外层 `:focus-visible` 不匹配属浏览器原生行为」 | 表述不完整。真实机制是：**宿主失焦**（`:focus` 也为 false），真焦点在 UA shadow root 内部控件，不只是「`:focus-visible` 不匹配」。 |
| 「3 处无焦点环」 | **说法不准确**。每个 date input 有**两个** Tab 停靠点：其中一个外层环正常可见（外环 1496~1720 像素变化），只有另一个（内部控件）外层无环。焦点未丢失。 |
| 「Chrome 会在内部 segment 上画自己的焦点框」 | 位置需精确：实测焦点落在框内的**日历 picker 图标**上（黑色方框 `#101010`），不是年/月/日分段编辑区（分段区在第 1 类停靠点以蓝底 `#3277d6` 高亮显示）。 |

---

## 3. 是否需要改代码

**不需要。** 判定依据：

- 外层环在第 1 类停靠点正常工作（`:focus-visible` 命中 → 全局规则生效）
- 第 2 类停靠点的内部指示由浏览器绘制且清晰可见（纯黑方框）
- 3 处均**不是**普通 text/number input，不存在「focus 样式被覆盖」的真缺陷

故**不升级 P0，不改任何样式**。

---

## 4. 证据文件清单

| 类别 | 路径 |
|---|---|
| 探针（改造） | `tools/focus_tab_scan.py` —— 新增 `type`/`inputMode`/`ariaLabel`/`focus`/`shadowRootClosed` 字段与 `noRingCategory`/`isTrueDefect`/`hostFocusLost` 分类 |
| 取证工具（新建） | `tools/focus_inner_indicator.py` |
| 12 页 Tab 扫描 | `docs/ui-probe/focus-scan/*.json`（12 份，含 `noFocusRingByCategory` 与 `trueDefectFocusRingCount`） |
| 内部指示取证 | `docs/ui-probe/focus-inner/finance.json`、`docs/ui-probe/focus-inner/credential.json` |
| 聚焦截图 | `docs/ui-probe/focus-inner/shots-finance/`、`docs/ui-probe/focus-inner/shots-credential/`（含 4x 放大裁图与无焦点基线图） |

## 5. 复现方法

```powershell
cd D:\liulan1\毕设\kitchen-system\02_项目代码\kitchen
# 服务需在 8848（deploy\local_windows\run_server.py，先起 mqtt_broker.py）

# ① 12 页 Tab 扫描（看 type 与分类）
python tools\focus_tab_scan.py --route finance --out docs\ui-probe\focus-scan\finance.json

# ② 内部指示取证（看外环/内部分别变化多少像素）
python tools\focus_inner_indicator.py --route finance --max-tabs 16 `
    --out docs\ui-probe\focus-inner\finance.json `
    --shot-dir docs\ui-probe\focus-inner\shots-finance
```
