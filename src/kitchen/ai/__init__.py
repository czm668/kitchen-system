# -*- coding: utf-8 -*-
"""多融合 AI 中枢（A28 扩展模块）。

## 这个包解决什么

开题后学校明确"功能基本不删减，主要要求是多融合 AI"。项目里 AI 已有三处：
`guest`（画像 + 客服）、`finance`（日报点评）、`compliance`（合规点评）。它们的
共同底座是 `guest/llm.py`：可插拔 provider + 六条护栏 + 双层降级 + `llm_runs`
审计。但有两个问题：

1. 三个域**各自直接调 provider**，护栏只覆盖 guest，日报点评是各写各的；
2. 新增 AI 场景没有统一入口，容易被各处直连模型 → 幻觉改业务状态。

本包把"场景"抽象成 `guest/llm.py::AdvSpec` 的实例：自定义提示词 + 白名单 +
确定性离线规则。`AiService` 按 spec 调 `run_guarded`、只读聚合各域已有审计、
输出一屏总览。

## 从"出判断"到"受控执行"

`facts.py` 从真实运行态聚合事实，L1 产出 `proposal`（动作白名单 + 证据引用），
L2 `policy.py` 按动作价签裁决，L3 `actions.py` 核验后经既有通道执行并审计。
AI 不直接写库、拿不到 T3 危险动作入口——模型只推理，策略裁决，通道执行。

## 六条底线（不因"深度参与"而放松）

1. L1 无 finish 权限——`AiResult` 无 approve/decision/amount；执行动作全在价签白名单内；
2. 必须有离线规则降级——断网、缺 key、限流都不返回 500，且离线也能跑通闭环；
3. 结构化输出 + 白名单——模型自由文本只进 summary/reply，动作只能引用真实 facts；
4. 逐次审计——model / prompt_version / latency / degraded_reason 和 AI 动作全留痕；
5. 不喂隐私——只传聚合状态，无 openid / 手机号 / 卡号 / 顾客 key；
6. 可复现——prompt_version 随结果落库，同一 facts 与 mode 输出稳定。

## 已落地场景

| scenario | 域 | 形态 |
|---|---|---|
| `anomaly_explain` | 安全链路 | 最高 T2：纯建单 T1 可撤；指派须人工确认 |
| `dispatch_hint` | 派单 | 最高 T2：人工确认后经既有通道派单 |
| `compliance_qa` | 食安合规 | 最高 T1：真实缺口建单，30s 可撤回 |
| `violation_explain` | 视觉违规 | 最高 T2：纯建单 T1 可撤；催菜须人工确认 |
"""
from .service import (AiService, ai_overview, ai_runs, advise,
                      anomaly_act, scene_act, rollback_t1, burden, set_burden_baseline)

__all__ = ["AiService", "advise", "anomaly_act", "scene_act", "rollback_t1", "burden",
           "ai_overview", "ai_runs", "set_burden_baseline"]
