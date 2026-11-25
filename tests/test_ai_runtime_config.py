# -*- coding: utf-8 -*-
"""云端 AI API 运行时配置回归。

钉死六件事：
1. 不配 key 时八个 AI 域共享同一个可热切换的 provider（离线规则层）；
2. 页面保存配置后**所有域一起切**，切回 rule 时在线凭据不进具体 provider；
3. GET 只回脱敏 key，POST 校验失败不改现有模式；
4. 配置落 gitignored 的 var/，重启后回放生效；
5. 权限：读写仅店长（ai.config），无权限连脱敏配置也不下发；
6. Key 不合法 / base_url 非 http(s) / 超时越界一律 400。

这条链路只改 provider，不碰业务状态——与 AI 层"只出建议"的边界一致。
"""
from __future__ import annotations

import pytest

from api_support import data_of, force_session, make_server, make_state
from kitchen.ai import config as ai_config
from kitchen.ai.config import (
    apply_config,
    config_path,
    config_view,
    load_config,
    mask_key,
    save_config,
    validate_config,
)
from kitchen.api.state import AppState, AppStateConfig
from kitchen.guest.llm import RuleProvider, RuntimeProvider, make_provider

KEY = "sk-1234567890abcdef"


# ---------------------------------------------------------------- 共享代理
def test_default_provider_is_shared_and_offline(tmp_path):
    state = make_state(tmp_path)
    assert isinstance(state.llm_provider, RuntimeProvider)
    assert state.llm_provider.mode == "rule"
    # 四个域拿的是同一个引用——热切换才能"一次 swap，八场景生效"
    for svc in (state.guest, state.finance, state.compliance, state.ai):
        assert svc.provider is state.llm_provider


def test_apply_config_switches_all_domains_and_back(tmp_path):
    state = make_state(tmp_path)
    path = config_path(tmp_path / "var")

    view = apply_config(state.llm_provider,
                        {"mode": "live", "api_key": KEY, "model": "deepseek-chat"},
                        path=path)
    assert view["mode"] == "live"
    assert state.guest.provider.mode == "live"
    assert state.ai.provider.mode == "live"
    assert view["key_configured"] is True
    assert KEY not in str(view)          # 视图绝不回传原文
    assert load_config(path)["api_key"] == KEY

    view = apply_config(state.llm_provider, {"mode": "rule"}, path=path)
    assert view["mode"] == "rule"
    assert isinstance(state.llm_provider.current(), RuleProvider)
    assert state.finance.provider.mode == "rule"


def test_rule_mode_never_hands_key_to_concrete_provider(tmp_path, monkeypatch):
    """切 rule 时环境变量里根本没有 key——是物理断网，不是 UI 假装不用。"""
    seen = []
    real = ai_config.make_provider

    def spy(env=None):
        seen.append(env)
        return real(env)

    monkeypatch.setattr(ai_config, "make_provider", spy)
    apply_config(make_provider(), {"mode": "rule", "api_key": KEY}, path=None)
    assert seen == [{}]


# ---------------------------------------------------------------- 校验与脱敏
@pytest.mark.parametrize("payload", [
    {},
    {"mode": "unknown"},
    {"mode": "live"},                                  # 在线必须先有 key
    {"mode": "live", "api_key": KEY, "base_url": "ftp://bad"},
    {"mode": "live", "api_key": KEY, "timeout_sec": 0},
    {"mode": "live", "api_key": KEY[:4] + "\x00" + KEY[4:]},  # 内嵌控制字符
])
def test_validate_config_rejects_bad_payload(payload):
    with pytest.raises(ValueError):
        validate_config(payload)


def test_validate_config_keeps_existing_key_when_blank():
    old = validate_config({"mode": "live", "api_key": KEY})
    new = validate_config({"mode": "live", "model": "other-model"}, current=old)
    assert new["api_key"] == KEY
    assert new["model"] == "other-model"
    cleared = validate_config({"mode": "rule", "clear_key": True}, current=old)
    assert cleared["api_key"] == ""


def test_mask_key_hides_middle():
    assert mask_key(KEY) == "sk-1***********cdef"
    assert mask_key("sk-12345") == "********"
    assert mask_key("") == ""


# ---------------------------------------------------------------- 持久化 / 回放
def test_saved_config_replays_after_restart(tmp_path):
    var = tmp_path / "var"
    path = config_path(var)
    cfg = validate_config({"mode": "live", "api_key": KEY, "model": "deepseek-chat"})
    save_config(path, cfg)

    restarted = AppState(config=AppStateConfig(var_dir=var))
    assert restarted.llm_provider.mode == "live"
    assert restarted.guest.provider.mode == "live"
    assert restarted.ai.provider.mode == "live"
    # 回放不改文件
    assert load_config(path) == cfg


def test_env_key_is_masked_and_reusable(tmp_path, monkeypatch):
    """.env 首启兜底的 key 也要能被页面识别；改模型名不必重贴 key。"""
    monkeypatch.setenv("KITCHEN_LLM_API_KEY", KEY)
    path = config_path(tmp_path / "var")
    provider = make_provider()
    view = config_view(path, provider)
    assert view["source"] == "env"
    assert view["key_configured"] is True
    assert view["api_key_masked"] == "sk-1***********cdef"
    assert KEY not in str(view)

    view = apply_config(provider, {"mode": "live", "model": "other-model"}, path=path)
    assert view["mode"] == "live"
    assert load_config(path)["api_key"] == KEY


def test_corrupt_config_falls_back_without_crashing(tmp_path):
    var = tmp_path / "var"
    var.mkdir(parents=True)
    config_path(var).write_text("{broken", encoding="utf-8")
    state = AppState(config=AppStateConfig(var_dir=var))
    assert state.llm_provider.mode == "rule"


# ---------------------------------------------------------------- HTTP 路由与权限
def test_config_routes_permissions_and_masking(tmp_path):
    server = make_server(tmp_path)
    viewer = force_session("watch", "viewer")
    lead = force_session("lead", "lead")
    manager = force_session("admin", "manager")

    # 无 ai.config 权限连脱敏配置也不下发，前端不渲染配置区。
    for session in (viewer, lead):
        status, _ = server.router.call("GET", "/api/ai/config", session=session)
        assert status == 403

    # 组长不能写配置（含凭据）
    status, _ = server.router.call("POST", "/api/ai/config",
                                   data={"mode": "rule"}, session=lead)
    assert status == 403

    # 店长可写；保存后全局生效，列表里只剩脱敏串
    status, _ = server.router.call("POST", "/api/ai/config",
                                   data={"mode": "live", "api_key": KEY},
                                   session=manager)
    assert status == 200
    view = data_of(server, "GET", "/api/ai/config", session=manager)
    assert view["mode"] == "live"
    assert view["key_configured"] is True
    assert view["api_key_masked"] == "sk-1***********cdef"
    assert KEY not in str(view)
    assert server.state.ai.overview()["provider"]["mode"] == "live"


def test_invalid_config_returns_400_without_switching(tmp_path):
    server = make_server(tmp_path)
    manager = force_session("admin", "manager")
    before = server.state.llm_provider.mode

    status, payload = server.router.call(
        "POST", "/api/ai/config", data={"mode": "live"}, session=manager)
    assert status == 400
    assert "API Key" in payload["detail"]
    assert server.state.llm_provider.mode == before
    assert not config_path(tmp_path / "var").exists()
