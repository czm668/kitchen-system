# -*- coding: utf-8 -*-
"""云端 AI API 的运行时配置：校验 / 脱敏 / 持久化 / 热切换。

## 解决的问题

以前切换在线模型只能改工程根 `.env` 再重启进程——答辩现场临时换 key、
断网回退、换模型都要停服务，既不可演示也不符合"配置与代码分离"。
这里把配置收敛成一条管理端链路：

    POST /api/ai/config（manager）
      → validate_config（白名单 + 必填校验）
      → make_provider(env) 造具体 provider
      → RuntimeProvider.swap()（八个 AI 域共享的引用，原子切换）
      → save_config() 落 gitignored 的 var/ai_api_config.json

## 安全边界

- key **只进服务端文件**（`var/` 已在 .gitignore，落盘 0600），不进代码包、
  不进版本库；`GET /api/ai/config` 只返回脱敏串；
- 切换到 `rule` 时 env 里根本不放 key，离线层拿不到任何可用的在线凭据，
  "关掉在线"是物理断网而不是 UI 假装不用；
- 配置变更只换 provider，**不改任何业务状态、不碰规则判定**——
  这与 AI 层"只出建议"的边界一致。
"""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any, Mapping

from ..guest.llm import (
    DEFAULT_BASE_URL,
    DEFAULT_MODEL,
    LLMError,
    RuntimeProvider,
    make_provider,
)

log = logging.getLogger("kitchen.ai.config")

__all__ = [
    "CONFIG_FILENAME", "PREVIOUS_CONFIG_FILENAME", "config_path",
    "previous_config_path", "load_config", "save_config", "validate_config",
    "config_view", "apply_config", "mask_key", "outbound_field_manifest",
    "diff_config", "preview_config", "test_config_connection",
    "rollback_config", "reset_provider",
]

CONFIG_FILENAME = "ai_api_config.json"
PREVIOUS_CONFIG_FILENAME = "ai_api_config.previous.json"
_MODES = ("rule", "live")
_MAX_KEY_LEN = 256
_MAX_URL_LEN = 256
_MAX_MODEL_LEN = 80
_TRUTHY = ("1", "true", "yes", "on")


def config_path(var_dir: Path | str | None) -> Path | None:
    """落盘路径。`var_dir=None`（纯内存单测）返回 None，不碰磁盘。"""
    return None if var_dir is None else Path(var_dir) / CONFIG_FILENAME


def previous_config_path(path: Path | str | None) -> Path | None:
    """上一版固定只留一份，避免回滚变成无界历史仓库。"""
    return None if path is None else Path(path).with_name(PREVIOUS_CONFIG_FILENAME)


def load_config(path: Path | str | None) -> dict[str, Any]:
    """读配置。文件缺失/损坏一律当没配，绝不让 AI 配置拖垮服务启动。"""
    if path is None:
        return {}
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return dict(data) if isinstance(data, dict) else {}


def save_config(path: Path | str, config: Mapping[str, Any]) -> None:
    """原子落盘 + 0600（Windows 上 chmod 可能无效，靠 var/ 的 gitignore 兜底）。"""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".tmp")
    tmp.write_text(json.dumps(dict(config), ensure_ascii=False, indent=2),
                   encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:  # pragma: no cover - 平台不支持时不影响功能
        pass
    os.replace(tmp, target)


def mask_key(key: Any) -> str:
    """脱敏：只留前 4 后 4，短串全遮。**任何视图都不得回传完整 key。**"""
    text = str(key or "")
    if not text:
        return ""
    if len(text) <= 8:
        return "*" * len(text)
    return f"{text[:4]}{'*' * min(12, len(text) - 8)}{text[-4:]}"


def validate_config(payload: Mapping[str, Any], *,
                    current: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """校验并归一化配置；任何越界抛 `ValueError`（HTTP 层映射为 400）。

    空 `api_key` 表示沿用已存 key（`clear_key=true` 才是真清除），这样
    "只改模型名"不必每次重贴 key；切 live 且无 key 才报错，避免误配成
    一个永远降级的"在线模式"。
    """
    if not isinstance(payload, Mapping):
        raise ValueError("配置必须是 JSON 对象")
    old = dict(current or {})

    mode = str(payload.get("mode") or "").strip().lower()
    if mode not in _MODES:
        raise ValueError("mode 只能是 rule（离线规则）或 live（在线模型）")

    raw_key = payload.get("api_key")
    key = (str(old.get("api_key") or "") if raw_key is None
           else str(raw_key).strip())
    if str(payload.get("clear_key", "")).strip().lower() in _TRUTHY:
        key = ""
    if mode == "live" and not key:
        raise ValueError("切换到在线模型必须先填写 API Key")
    if len(key) > _MAX_KEY_LEN or any(ord(ch) < 32 for ch in key):
        raise ValueError("API Key 不合法")

    base_url = str(payload.get("base_url") or old.get("base_url")
                   or DEFAULT_BASE_URL).strip().rstrip("/")
    if (not base_url.startswith(("http://", "https://"))
            or len(base_url) > _MAX_URL_LEN):
        raise ValueError("base_url 必须是 http(s) 地址")

    model = str(payload.get("model") or old.get("model")
                or DEFAULT_MODEL).strip()
    if (not model or len(model) > _MAX_MODEL_LEN
            or any(ord(ch) < 32 for ch in model)):
        raise ValueError("model 不合法")

    try:
        timeout = float(payload.get(
            "timeout_sec", old.get("timeout_sec", 15.0)))
    except (TypeError, ValueError):
        raise ValueError("timeout_sec 必须是数字") from None
    if not 1.0 <= timeout <= 120.0:
        raise ValueError("timeout_sec 必须在 1~120 秒之间")

    use_proxy = str(payload.get("use_proxy", old.get("use_proxy", False))
                    ).strip().lower() in _TRUTHY

    # T2 自动确认：显式布尔开关，缺省沿用旧值，最终缺省 False（红线默认保持）。
    # 不接受字符串 "false"/数字等模糊真值，避免误把红线打开。
    if "auto_confirm_t2" in payload and not isinstance(payload["auto_confirm_t2"], bool):
        raise ValueError("auto_confirm_t2 必须是 JSON 布尔值")
    auto_confirm_t2 = bool(payload.get("auto_confirm_t2", old.get("auto_confirm_t2", False)))

    # 人工复核模式：显式布尔，默认 false（T2 软件动作自动执行）。
    if "require_human_t2" in payload and not isinstance(payload["require_human_t2"], bool):
        raise ValueError("require_human_t2 必须是 JSON 布尔值")
    require_human_t2 = bool(payload.get("require_human_t2",
                                        old.get("require_human_t2", False)))

    rollout_raw = payload.get("scenario_rollout", old.get("scenario_rollout", {}))
    if rollout_raw is None:
        rollout_raw = {}
    if not isinstance(rollout_raw, Mapping) or len(rollout_raw) > 64:
        raise ValueError("scenario_rollout 必须是场景到百分比的对象")
    rollout: dict[str, int] = {}
    for scenario, value in rollout_raw.items():
        name = str(scenario).strip()
        if not name or len(name) > 80 or any(ord(ch) < 32 for ch in name):
            raise ValueError("灰度场景名不合法")
        if isinstance(value, bool):
            raise ValueError("灰度百分比必须是 0~100 的整数")
        try:
            percent = int(value)
        except (TypeError, ValueError):
            raise ValueError("灰度百分比必须是 0~100 的整数") from None
        if str(value).strip() != str(percent) or not 0 <= percent <= 100:
            raise ValueError("灰度百分比必须是 0~100 的整数")
        rollout[name] = percent

    return {
        "mode": mode, "api_key": key, "base_url": base_url, "model": model,
        "timeout_sec": timeout,         "use_proxy": use_proxy,
        "auto_confirm_t2": auto_confirm_t2,
        "require_human_t2": require_human_t2,
        "scenario_rollout": rollout,
    }


def _current_config(path: Path | str | None) -> dict[str, Any]:
    """已存配置优先；没有文件配置时认 `.env` 首启兜底，避免页面"看不见"env 里的 key。"""
    saved = load_config(path)
    if saved:
        return saved
    return {
        "api_key": os.environ.get("KITCHEN_LLM_API_KEY", ""),
        "base_url": os.environ.get("KITCHEN_LLM_BASE_URL", DEFAULT_BASE_URL),
        "model": os.environ.get("KITCHEN_LLM_MODEL", DEFAULT_MODEL),
        "timeout_sec": os.environ.get("KITCHEN_LLM_TIMEOUT_SEC", 15.0),
        "use_proxy": os.environ.get("KITCHEN_LLM_USE_PROXY", False),
        "auto_confirm_t2": str(os.environ.get("KITCHEN_AI_AUTO_CONFIRM_T2", "")
                               ).strip().lower() in _TRUTHY,
        "require_human_t2": str(os.environ.get("KITCHEN_AI_REQUIRE_HUMAN_T2", "")
                                ).strip().lower() in _TRUTHY,
        "scenario_rollout": {},
    }


def config_view(path: Path | str | None, provider: Any) -> dict[str, Any]:
    """返回可安全下发前端的视图：模式/模型/地址 + 脱敏 key，绝不回传原文。"""
    saved = load_config(path)
    current = _current_config(path)
    return {
        "mode": getattr(provider, "mode", "rule"),
        "model": getattr(provider, "model", "rule-engine-v1"),
        "base_url": str(current.get("base_url") or DEFAULT_BASE_URL),
        "configured_model": str(current.get("model") or DEFAULT_MODEL),
        "api_key_masked": mask_key(current.get("api_key")),
        "key_configured": bool(current.get("api_key")),
        "source": "runtime" if saved else (
            "env" if os.environ.get("KITCHEN_LLM_API_KEY") else "env-or-rule"),
        "persisted": bool(path is not None and Path(path).is_file()),
        "auto_confirm_t2": bool(getattr(provider, "auto_confirm_t2", False)
                                or current.get("auto_confirm_t2", False)),
        "require_human_t2": bool(getattr(provider, "require_human_t2", False)
                                 or current.get("require_human_t2", False)),
        "scenario_rollout": dict(current.get("scenario_rollout") or {}),
        "provider_status": (provider.status() if hasattr(provider, "status") else {
            "state": ("OFFLINE_RULE" if getattr(provider, "mode", "rule") == "rule"
                      else "UNCONFIGURED"),
            "is_fault": False, "manual_reset_required": False,
        }),
        "rollback_available": bool(previous_config_path(path) is not None
                                   and previous_config_path(path).is_file()),
        "outbound_fields": outbound_field_manifest(),
    }


def outbound_field_manifest() -> list[dict[str, Any]]:
    """保存前必须展示的出站字段级清单；不是含混的“可能发送业务数据”。"""
    return [
        {"path": "model", "source": "config.model", "required": True,
         "sensitivity": "配置", "description": "配置的模型名"},
        {"path": "messages[0].content", "source": "scenario.system_prompt", "required": True,
         "sensitivity": "提示词", "description": "场景系统提示词"},
        {"path": "messages[1].content.scenario", "source": "scenario", "required": True,
         "sensitivity": "业务上下文", "description": "场景标识"},
        {"path": "messages[1].content.facts", "source": "facts（隐私键过滤后）", "required": True,
         "sensitivity": "业务上下文", "description": "当前场景传入的结构化事实"},
        {"path": "messages[1].content.user_text", "source": "facts.text", "required": False,
         "sensitivity": "顾客文本", "description": "仅客服场景；清洗截断后原文，不改写"},
        {"path": "messages[1].content.tag_whitelist", "source": "TAGS", "required": False,
         "sensitivity": "枚举", "description": "仅客服场景的允许标签"},
        {"path": "messages[1].content.categories", "source": "CATEGORIES", "required": False,
         "sensitivity": "枚举", "description": "仅客服场景的允许分类"},
        {"path": "Authorization", "source": "config.api_key", "required": True,
         "sensitivity": "凭据", "description": "仅在线请求作为 Bearer 头发送，不进消息体"},
    ]


def _masked_config(config: Mapping[str, Any]) -> dict[str, Any]:
    result = dict(config)
    result["api_key"] = mask_key(result.get("api_key"))
    return result


def diff_config(current: Mapping[str, Any], candidate: Mapping[str, Any]) -> list[dict[str, Any]]:
    """字段级 diff，key 只回脱敏前后值；绝不把新 key 泄露在预览响应。"""
    keys = ("mode", "api_key", "base_url", "model", "timeout_sec", "use_proxy",
            "auto_confirm_t2", "require_human_t2", "scenario_rollout")
    before, after = _masked_config(current), _masked_config(candidate)
    return [
        {"field": key, "before": before.get(key), "after": after.get(key),
         "changed": True}
        for key in keys if current.get(key) != candidate.get(key)
    ]


def preview_config(path: Path | str | None, provider: Any,
                   payload: Mapping[str, Any]) -> dict[str, Any]:
    """纯预览：不 swap、不落盘、不发网络请求。"""
    old = _current_config(path)
    cfg = validate_config(payload, current=old)
    return {
        "diff": diff_config(old, cfg),
        "config": _masked_config(cfg),
        "outbound_fields": outbound_field_manifest(),
        "provider_status": (provider.status() if hasattr(provider, "status") else {}),
        "persisted": False,
    }


def _provider_env(cfg: Mapping[str, Any]) -> dict[str, str]:
    if cfg["mode"] != "live":
        return {}
    return {
        "KITCHEN_LLM_API_KEY": str(cfg["api_key"]),
        "KITCHEN_LLM_BASE_URL": str(cfg["base_url"]),
        "KITCHEN_LLM_MODEL": str(cfg["model"]),
        "KITCHEN_LLM_TIMEOUT_SEC": str(cfg["timeout_sec"]),
        "KITCHEN_LLM_USE_PROXY": "1" if cfg["use_proxy"] else "0",
    }


def test_config_connection(path: Path | str | None, payload: Mapping[str, Any],
                           current: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """测试候选配置：独立 provider 预检，不落库、不改变共享 provider。"""
    cfg = validate_config(payload, current=(current if current is not None
                                           else _current_config(path)))
    probe = RuntimeProvider(make_provider(_provider_env(cfg)))
    try:
        status = probe.preflight()
    except LLMError as exc:
        return {"ok": False, "state": probe.status()["state"],
                "error": str(exc), "reason": getattr(exc, "reason", "network"),
                "persisted": False}
    return {"ok": status["state"] in (RuntimeProvider.ONLINE_READY,
                                      RuntimeProvider.OFFLINE_RULE),
            "state": status["state"], "error": "", "persisted": False}


# 名字是产品契约（POST /config/test），不是 pytest 测试函数。
test_config_connection.__test__ = False


def reset_provider(provider: Any) -> dict[str, Any]:
    """供人工复位路由调用；这里不做权限判断，RBAC 由 API 层执行。"""
    if not isinstance(provider, RuntimeProvider):
        raise ValueError("当前 provider 不支持人工复位")
    return provider.reset()


def rollback_config(provider: Any, path: Path | str | None) -> dict[str, Any]:
    """恢复上一版并交换快照，允许再次回滚；无上一版明确报错。"""
    previous_path = previous_config_path(path)
    previous = load_config(previous_path)
    if previous_path is None or not previous:
        raise ValueError("没有可回滚的上一版配置")
    current = load_config(path)
    if not current:
        raise ValueError("当前配置缺失，不能安全回滚")
    cfg = validate_config(previous, current=previous)
    if not isinstance(provider, RuntimeProvider):
        raise ValueError("当前 provider 不支持热回滚")
    _activate_config(provider, cfg, path=path, previous=current)
    view = config_view(path, provider)
    view["rolled_back"] = True
    return view


def _activate_config(provider: RuntimeProvider, cfg: Mapping[str, Any], *,
                     path: Path | str | None,
                     previous: Mapping[str, Any] | None) -> None:
    """先可靠落盘，后切换内存；失败时调用方仍看到旧 provider。"""
    if path is not None:
        target = Path(path)
        backup = previous_config_path(path)
        current_existed = target.is_file()
        backup_existed = backup is not None and backup.is_file()
        # 补偿直接 replace，不能复用 save_config：否则故障注入/权限故障会让
        # 恢复路径再次失败，反而把上一版快照删掉。
        backup_tmp = (target.with_name(target.name + ".restore") if current_existed
                      else None)
        previous_tmp = (backup.with_name(backup.name + ".restore")
                        if backup_existed and backup is not None else None)
        backup_ready = previous_ready = target_attempted = False
        try:
            if backup_tmp is not None:
                backup_tmp.write_bytes(target.read_bytes())
                backup_ready = True
            if previous_tmp is not None and backup is not None:
                previous_tmp.write_bytes(backup.read_bytes())
                previous_ready = True
            if previous is not None and backup is not None:
                save_config(backup, previous)
            target_attempted = True
            save_config(target, cfg)
        except (OSError, ValueError):
            try:
                # 暂存副本未完整写好时，目标文件根本尚未被触碰；绝不能拿
                # 半个 .restore 覆盖它，也不能误删仍完好的上一版。
                if backup_ready and backup_tmp is not None:
                    os.replace(backup_tmp, target)
                elif not current_existed and target_attempted:
                    target.unlink(missing_ok=True)
                if backup is not None and previous is not None:
                    if previous_ready and previous_tmp is not None:
                        os.replace(previous_tmp, backup)
                    elif not backup_existed:
                        backup.unlink(missing_ok=True)
            except OSError:
                log.error("AI 配置落盘失败且恢复旧文件失败：%s", target, exc_info=True)
            raise
        finally:
            for tmp in (backup_tmp, previous_tmp):
                if tmp is not None:
                    try:
                        tmp.unlink(missing_ok=True)
                    except OSError:
                        pass
    provider.swap(make_provider(_provider_env(cfg)))
    provider.set_rollout(cfg["scenario_rollout"])
    if hasattr(provider, "set_auto_confirm_t2"):
        provider.set_auto_confirm_t2(cfg.get("auto_confirm_t2", False))
    if hasattr(provider, "set_require_human_t2"):
        provider.set_require_human_t2(cfg.get("require_human_t2", False))


def apply_config(provider: Any, payload: Mapping[str, Any], *,
                 path: Path | str | None = None,
                 current: Mapping[str, Any] | None = None,
                 persist: bool = True) -> dict[str, Any]:
    """校验 → 可靠落盘 → 热切换；任一落盘失败均不改共享 provider。

    `persist=False` 用于启动时回放已存配置，不重写文件、不制造回滚点。
    """
    cfg = validate_config(
        payload,
        current=current if current is not None else _current_config(path),
    )
    if isinstance(provider, RuntimeProvider):
        saved = load_config(path) if persist else None
        _activate_config(provider, cfg, path=path if persist else None,
                         previous=saved or None)
    else:  # pragma: no cover - AppState 总是注入代理；仅防御性提示
        if persist and path is not None:
            old = load_config(path)
            if old:
                save_config(previous_config_path(path), old)
            save_config(path, cfg)
        log.warning("provider 不是 RuntimeProvider，配置只落盘未热切换")
    return config_view(path, provider)
