# -*- coding: utf-8 -*-
"""多融合 AI 中枢的路由（A28 扩展模块，仅管理端）。

## 权限与边界

| 权限 | 角色 | 说明 |
|---|---|---|
| `ai.read` | 观察员及以上 | 看面板、事件账与审计 |
| `ai.advise` | 组长及以上 | 请求 L1 判断，防脚本刷模型 |
| `ai.execute` / `ai.confirm_t2` | 组长及以上 | 执行链 / T2 人工复核入口（默认关） |
| `ai.rollback` | 组长及以上 | 30 秒内撤回 T1 |
| `ai.audit.export` | 仅店长 | 导出 AI 审计 |
| `ai.config` | 仅店长 | 配置读取与变更；无权限连脱敏视图也不下发 |

`advise` 仅产 L1 判断；`frontline` 与 `act` 由 L2 按价签决定是否写入。
T2 默认自动执行（`require_human_t2=true` 时转人工复核），T3 不登记。
仅管理端暴露，顾客小程序与 TFT 无此路由。
"""
from __future__ import annotations

from typing import Any, Callable

from ..ai import advise as _advise
from ..ai import ai_overview, ai_runs, scene_act, burden, set_burden_baseline
from ..ai.service import rollback_t1
from ..ai.config import (apply_config, config_path, config_view, preview_config,
                         rollback_config, reset_provider, test_config_connection)

__all__ = ["register_ai_routes"]


def _view(func: Callable) -> Callable:
    def handler(state, session, params, data):
        merged = dict(data)
        merged.update(params)
        return func(state, merged)
    return handler


def ai_overview_view(state, q: dict[str, Any]) -> dict[str, Any]:
    return ai_overview(state)


def ai_runs_view(state, q: dict[str, Any]) -> dict[str, Any]:
    try:
        limit = int(q.get("limit") or 50)
    except (TypeError, ValueError):
        limit = 50
    return ai_runs(state, limit)


def _ai_config_view(state, q: dict[str, Any]) -> dict[str, Any]:
    """店长专用脱敏视图；路由在调用前已校验 ai.config。"""
    return config_view(config_path(getattr(state.config, "var_dir", None)),
                       getattr(state, "llm_provider", None))


def _ai_config_save(state, session, params, data) -> dict[str, Any]:
    """校验 → 可靠落盘 → 热切换；在线调用仍须预检成功。"""
    return apply_config(
        getattr(state, "llm_provider", None), dict(data or {}),
        path=config_path(getattr(state.config, "var_dir", None)),
    )


def _adviser(scenario: str) -> Callable:
    """生成一个只读取 facts、返回建议的 handler（不碰 session 身份）。"""
    def handler(state, session, params, data) -> dict[str, Any]:
        # facts 只收白名单字段的浅拷贝，前端塞再多字段也不会被喂给模型；
        # 隐私字段（openid/phone/token/key）在 llm.py 层还有第二道过滤。
        allowed = {
            "kind", "reading", "threshold", "detail", "advice",           # anomaly
            "queue", "idle_stations", "free_staff", "staff_pool_enabled",  # dispatch
            "question", "items", "overall", "date",                        # compliance_qa
            "station_id", "evidence", "power_cut",                         # violation_explain
        }
        facts = {k: v for k, v in dict(data or {}).items() if k in allowed}
        return _advise(state, scenario, facts)
    return handler


def register_ai_routes(router) -> None:
    """由 `Router._register()` 末尾调用。删这一行即可整体摘掉扩展。"""
    read, write = "ai.read", "ai.advise"

    router.add("GET", "/api/ai/overview", _view(ai_overview_view), permission=read)
    router.add("GET", "/api/ai/runs", _view(ai_runs_view), permission=read)
    router.add("GET", "/api/ai/burden", _burden_view, permission=read)
    router.add("PUT", "/api/ai/burden/baseline", _burden_baseline_save,
               permission="ai.config")
    router.add("GET", "/api/ai/audit/export", _audit_export,
               permission="ai.audit.export")
    router.add("GET", "/api/ai/config", _view(_ai_config_view), permission="ai.config")
    router.add("POST", "/api/ai/config", _ai_config_save, permission="ai.config")
    router.add("POST", "/api/ai/config/preview", _config_preview, permission="ai.config")
    router.add("POST", "/api/ai/config/test", _config_test, permission="ai.config")
    router.add("POST", "/api/ai/config/rollback", _config_rollback, permission="ai.config")
    router.add("POST", "/api/ai/provider/reset", _provider_reset, permission="ai.config")
    router.add("POST", "/api/ai/provider/preflight", _provider_preflight,
               permission="ai.config")
    router.add("POST", "/api/ai/advise/anomaly",
               _adviser("anomaly_explain"), permission=write)
    router.add("POST", "/api/ai/advise/dispatch",
               _adviser("dispatch_hint"), permission=write)
    router.add("POST", "/api/ai/advise/compliance",
               _adviser("compliance_qa"), permission=write)
    router.add("POST", "/api/ai/advise/violation",
               _adviser("violation_explain"), permission=write)
    # 首页零点击闭环：后端取数，T0/T1/T2 默认全自动，T3 不可达。
    router.add("POST", "/api/ai/frontline", _frontline, permission=write)
    router.add("POST", "/api/ai/rollback/{proposal_hash}", _rollback,
               permission="ai.rollback")
    # 深度参与样板：不接受前端 facts，后端从真实运行态取数。
    router.add("POST", "/api/ai/advise/anomaly/act", _anomaly_act, permission=write)
    # 通用执行闭环：T2 默认自动（过目标域权限）；require_human_t2=true 时须确认。
    execute = "ai.execute"
    router.add("POST", "/api/ai/act/{scenario}", _scene_act, permission=execute)


def _json_bool(payload: dict[str, Any], key: str, *, default: bool = False) -> bool:
    """只接受 JSON boolean；字符串、数字、null 等一律 400，不能凭真值猜测。"""
    if key not in payload:
        return default
    value = payload[key]
    if type(value) is not bool:
        raise ValueError(f"{key} 必须为 JSON 布尔值")
    return value


def _scene_act(state, session, params, data) -> dict[str, Any]:
    """通用 AI 执行入口：后端取数 + AI 提议 + 核验 + 既有通道执行。"""
    scenario = str(params.get("scenario") or "")
    if scenario not in ("anomaly_explain", "dispatch_hint",
                        "compliance_qa", "violation_explain"):
        raise ValueError(f"未知 AI 执行场景：{scenario!r}")
    payload = dict(data or {})
    confirmed = _json_bool(payload, "confirmed")
    # 人工复核模式下 T2 两确认缺一即预览；默认全自动，T1 不受影响。
    manual = _json_bool(payload, "manual_confirmed")
    confirmed = confirmed and manual
    kwargs = {k: payload[k] for k in (
        "points", "limit", "question", "station_id",
        "preview_token", "confirmation_token", "proposal_digest",
    ) if k in payload}
    actor = str(getattr(session, "subject", "ai") or "ai")
    return scene_act(state, scenario, actor=actor, session=session,
                     confirmed=confirmed, **kwargs)


def _anomaly_act(state, session, params, data) -> dict[str, Any]:
    """旧路径保留，内部统一走 L2，不再单独设 D0 冻结开关。"""
    actor = str(getattr(session, "subject", "ai") or "ai")
    return scene_act(state, "anomaly_explain", actor=actor, session=session)


def _frontline(state, session, params, data) -> dict[str, Any]:
    payload = dict(data or {})
    scenario = str(payload.pop("scenario", "anomaly_explain") or "anomaly_explain")
    if scenario not in ("anomaly_explain", "dispatch_hint",
                        "compliance_qa", "violation_explain"):
        raise ValueError(f"未知 AI 场景：{scenario!r}")
    kwargs = {k: payload[k] for k in ("points", "limit", "question", "station_id")
              if k in payload}
    actor = str(getattr(session, "subject", "ai") or "ai")
    return scene_act(state, scenario, actor=actor, session=session, **kwargs)


def _rollback(state, session, params, data) -> dict[str, Any]:
    return rollback_t1(state, str(params.get("proposal_hash") or ""), session=session)


def _path(state):
    return config_path(getattr(state.config, "var_dir", None))


def _burden_view(state, session, params, data) -> dict[str, Any]:
    # GET 是只读看板：红线只给建议，配置回滚必须走既有显式动作。
    return burden(state, auto_rollback=False)


def _burden_baseline_save(state, session, params, data) -> dict[str, Any]:
    return set_burden_baseline(state, data or {}, actor=session.subject)


def _audit_export(state, session, params, data) -> dict[str, Any]:
    from ..ai.events import list_events
    try:
        limit = max(1, min(2000, int((params or {}).get("limit") or 200)))
    except (TypeError, ValueError):
        limit = 200
    return {"format": "jsonl-v1", "events": list_events(state, limit=limit)}


def _config_preview(state, session, params, data) -> dict[str, Any]:
    return preview_config(_path(state), state.llm_provider, dict(data or {}))


def _config_test(state, session, params, data) -> dict[str, Any]:
    return test_config_connection(_path(state), dict(data or {}))


def _config_rollback(state, session, params, data) -> dict[str, Any]:
    return rollback_config(state.llm_provider, _path(state))


def _provider_reset(state, session, params, data) -> dict[str, Any]:
    return reset_provider(state.llm_provider)


def _provider_preflight(state, session, params, data) -> dict[str, Any]:
    """预检共享实例；测试候选连接不会冒充此步。"""
    return state.llm_provider.preflight()
