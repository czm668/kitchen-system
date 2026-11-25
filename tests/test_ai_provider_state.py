# -*- coding: utf-8 -*-
"""RuntimeProvider 预检、降级、熔断、灰度与配置回滚的可运行检查。"""
from __future__ import annotations

import os

import pytest

from api_support import force_session, make_server
from kitchen.ai import config as ai_config
from kitchen.ai.config import (apply_config, config_path, load_config,
                               preview_config, previous_config_path, rollback_config,
                               test_config_connection)
from kitchen.guest.llm import (LLMUnavailable, RuleProvider, RuntimeProvider,
                               make_provider, run_guarded)


class _Probe:
    mode = "live"
    model = "probe"

    def __init__(self, fail=False):
        self.fail = fail
        self.calls = 0

    def complete(self, scenario, facts, *, system_prompt=None):
        self.calls += 1
        if self.fail:
            reason = self.fail if isinstance(self.fail, str) else "timeout"
            raise LLMUnavailable(reason, reason=reason)
        return {"category": "其他", "sentiment": "calm", "summary": "ok",
                "reply": "", "need_human": False, "confidence": 1, "tags": []}


def test_offline_is_not_fault_and_precheck_gates_live():
    offline = RuntimeProvider(RuleProvider())
    assert offline.status()["state"] == "OFFLINE_RULE"
    assert offline.status()["is_fault"] is False
    live = RuntimeProvider(_Probe())
    with pytest.raises(LLMUnavailable, match="尚未预检"):
        live.complete("profile", {})
    assert live.current().calls == 0
    assert live.preflight()["state"] == "ONLINE_READY"
    live.complete("profile", {})
    assert live.current().calls == 2


def test_consecutive_failures_open_circuit_and_manual_reset():
    probe = _Probe()
    provider = RuntimeProvider(probe, failure_threshold=3)
    provider.preflight()
    probe.fail = True
    for _ in range(3):
        with pytest.raises(LLMUnavailable):
            provider.complete("profile", {})
    assert provider.status()["state"] == "CIRCUIT_OPEN"
    with pytest.raises(LLMUnavailable, match="熔断"):
        provider.complete("profile", {})
    assert probe.calls == 4  # 预检一次、业务三次，熔断后零出网。
    assert provider.reset()["state"] == "UNCONFIGURED"


def test_rollout_is_deterministic_and_zero_never_calls_live():
    probe = _Probe()
    provider = RuntimeProvider(probe)
    provider.preflight()
    provider.set_rollout({"profile": 0})
    provider.complete("profile", {})
    assert probe.calls == 1
    assert isinstance(provider.current(), _Probe)


def test_preview_probe_and_rollback_do_not_leak_or_split(tmp_path):
    path = config_path(tmp_path / "var")
    provider = make_provider()
    apply_config(provider, {"mode": "rule"}, path=path)
    candidate = {"mode": "live", "api_key": "sk-secret-123456789",
                 "scenario_rollout": {"profile": 0}}
    preview = preview_config(path, provider, candidate)
    assert "sk-secret-123456789" not in str(preview)
    assert provider.mode == "rule" and not load_config(path)["api_key"]
    assert preview["outbound_fields"]
    probe = test_config_connection(path, {"mode": "rule"})
    assert probe["ok"] and probe["state"] == "OFFLINE_RULE"
    apply_config(provider, candidate, path=path)
    assert provider.status()["rollout"] == {"profile": 0}
    rolled = rollback_config(provider, path)
    assert rolled["rolled_back"] and provider.mode == "rule"
    assert load_config(path)["mode"] == "rule"


def test_config_routes_hide_credentials_and_expose_lifecycle(tmp_path):
    server = make_server(tmp_path)
    viewer = force_session("viewer", "viewer")
    manager = force_session("manager", "manager")
    for method, path in (("GET", "/api/ai/config"),
                         ("POST", "/api/ai/config/preview"),
                         ("POST", "/api/ai/config/test"),
                         ("POST", "/api/ai/config/rollback"),
                         ("POST", "/api/ai/provider/reset")):
        status, _ = server.router.call(method, path, data={"mode": "rule"}, session=viewer)
        assert status == 403
    status, body = server.router.call("POST", "/api/ai/config/preview",
                                      data={"mode": "rule"}, session=manager)
    assert status == 200 and body["data"]["persisted"] is False
    status, body = server.router.call("POST", "/api/ai/config/test",
                                      data={"mode": "rule"}, session=manager)
    assert status == 200 and body["data"]["state"] == "OFFLINE_RULE"


def test_run_guarded_marks_precheck_and_rollout_rule_without_fault():
    probe = _Probe()
    provider = RuntimeProvider(probe)
    result = run_guarded(provider, "profile", {"order_count": 0})
    assert result.mode == "rule" and result.degraded_reason
    assert probe.calls == 0

    provider.preflight()
    provider.set_rollout({"profile": 0})
    before = provider.status()
    result = run_guarded(provider, "profile", {"order_count": 0})
    assert result.mode == "rule" and result.degraded_reason == ""
    assert provider.status() == before  # 灰度规则不是在线成功，也不是故障。
    assert probe.calls == 1


def test_circuit_open_guarded_fallback_makes_no_more_calls():
    probe = _Probe()
    provider = RuntimeProvider(probe, failure_threshold=1)
    provider.preflight()
    probe.fail = True
    first = run_guarded(provider, "profile", {"order_count": 0})
    assert first.mode == "rule" and provider.status()["state"] == "CIRCUIT_OPEN"
    second = run_guarded(provider, "profile", {"order_count": 0})
    assert second.mode == "rule" and second.degraded_reason
    assert probe.calls == 2


@pytest.mark.parametrize("reason", ["timeout", "http_5xx", "quota"])
def test_expected_online_failures_degrade_then_open(reason):
    probe = _Probe()
    provider = RuntimeProvider(probe, failure_threshold=2)
    provider.preflight()
    probe.fail = reason
    for expected in ("DEGRADED", "CIRCUIT_OPEN"):
        with pytest.raises(LLMUnavailable):
            provider.complete("profile", {})
        assert provider.status()["state"] == expected


def test_save_failure_restores_files_and_does_not_swap(tmp_path, monkeypatch):
    path = config_path(tmp_path / "var")
    provider = make_provider()
    apply_config(provider, {"mode": "rule", "model": "old"}, path=path)
    old_provider = provider.current()
    before = path.read_bytes()
    real_replace = os.replace

    def fail_current(src, dst):
        if str(dst) == str(path) and str(src).endswith(".tmp"):
            raise OSError("simulated current-file replace failure")
        return real_replace(src, dst)

    monkeypatch.setattr(ai_config.os, "replace", fail_current)
    with pytest.raises(OSError, match="simulated"):
        apply_config(provider, {"mode": "live", "api_key": "sk-new-secret"}, path=path)
    assert provider.current() is old_provider
    assert path.read_bytes() == before
    assert not previous_config_path(path).exists()


def test_rollback_failure_keeps_current_provider_and_snapshots(tmp_path, monkeypatch):
    path = config_path(tmp_path / "var")
    provider = make_provider()
    apply_config(provider, {"mode": "rule", "model": "one"}, path=path)
    apply_config(provider, {"mode": "rule", "model": "two"}, path=path)
    old_provider = provider.current()
    current_before = path.read_bytes()
    previous_before = previous_config_path(path).read_bytes()
    real_replace = os.replace

    def fail_current(src, dst):
        if str(dst) == str(path) and str(src).endswith(".tmp"):
            raise OSError("simulated rollback failure")
        return real_replace(src, dst)

    monkeypatch.setattr(ai_config.os, "replace", fail_current)
    with pytest.raises(OSError, match="simulated"):
        rollback_config(provider, path)
    assert provider.current() is old_provider
    assert path.read_bytes() == current_before
    assert previous_config_path(path).read_bytes() == previous_before


def test_rollback_twice_swaps_back_and_test_connection_is_isolated(tmp_path, monkeypatch):
    path = config_path(tmp_path / "var")
    provider = make_provider()
    apply_config(provider, {"mode": "rule", "model": "one"}, path=path)
    apply_config(provider, {"mode": "rule", "model": "two"}, path=path)
    rollback_config(provider, path)
    assert load_config(path)["model"] == "one"
    rollback_config(provider, path)
    assert load_config(path)["model"] == "two"

    before = (path.read_bytes(), provider.current(), provider.status())
    seen_env = []
    real_make = ai_config.make_provider
    monkeypatch.setattr(ai_config, "make_provider",
                        lambda env: seen_env.append(env) or real_make(env))
    result = test_config_connection(path, {"mode": "rule", "model": "candidate"})
    assert result["persisted"] is False and result["state"] == "OFFLINE_RULE"
    assert seen_env == [{}]  # 离线不持有 key，也不会发出网络请求。
    assert path.read_bytes() == before[0]
    assert provider.current() is before[1] and provider.status() == before[2]


def test_staging_failure_never_damages_current_or_previous(tmp_path, monkeypatch):
    from pathlib import Path

    path = config_path(tmp_path / "var")
    provider = make_provider()
    apply_config(provider, {"mode": "rule", "model": "one"}, path=path)
    apply_config(provider, {"mode": "rule", "model": "two"}, path=path)
    old_provider = provider.current()
    current_before = path.read_bytes()
    previous_before = previous_config_path(path).read_bytes()
    real_write_bytes = Path.write_bytes

    def fail_restore(self, data):
        if str(self).endswith(".restore"):
            raise OSError("simulated staging failure")
        return real_write_bytes(self, data)

    monkeypatch.setattr(Path, "write_bytes", fail_restore)
    with pytest.raises(OSError, match="staging"):
        apply_config(provider, {"mode": "rule", "model": "three"}, path=path)
    assert provider.current() is old_provider
    assert path.read_bytes() == current_before
    assert previous_config_path(path).read_bytes() == previous_before
