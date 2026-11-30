# -*- coding: utf-8 -*-
"""工程规则资产守卫（审查报告 §4.2 / §5.3 / §5.4）。

这些文件本身不参与运行时，但它们是"零评审单人项目"里替代 reviewer 的
机器化决策记录。一旦被误删，CI 里跑不到、测试也不会红，所以在这里钉死。
"""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"


def _import_targets(path: Path):
    package = list(path.parent.relative_to(SRC).parts)
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield path, node.lineno, alias.name
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                base = package[:len(package) - node.level + 1]
            else:
                base = []
            if node.module:
                base.extend(node.module.split("."))
            for alias in node.names:
                yield path, node.lineno, ".".join([*base, alias.name])


def test_ai_has_no_api_imports_in_runtime_or_type_checking():
    violations = []
    for path in sorted((SRC / "kitchen" / "ai").rglob("*.py")):
        for source, line, target in _import_targets(path):
            if target == "kitchen.api" or target.startswith("kitchen.api."):
                violations.append(f"{source.relative_to(ROOT)}:{line} -> {target}")
    assert not violations, "AI 不得依赖 API（含函数内与 TYPE_CHECKING 导入）：\n" + "\n".join(violations)


def test_mqtt_has_no_api_imports_in_runtime_or_type_checking():
    violations = []
    for path in sorted((SRC / "kitchen" / "mqtt").rglob("*.py")):
        for source, line, target in _import_targets(path):
            if target == "kitchen.api" or target.startswith("kitchen.api."):
                violations.append(
                    f"{source.relative_to(ROOT)}:{line} -> {target}"
                )
    assert not violations, (
        "MQTT 不得依赖 API（含函数内与 TYPE_CHECKING 导入）：\n"
        + "\n".join(violations)
    )


def test_anomaly_fact_aggregation_does_not_reach_into_app_state():
    path = SRC / "kitchen" / "ai" / "facts.py"
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    targets = {"gather_anomaly_facts", "gather_anomaly_facts_from_source"}
    forbidden = {"telemetry", "rule_tickets", "duty", "staff_repo"}
    violations = []
    for function in tree.body:
        if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if function.name not in targets:
            continue
        for node in ast.walk(function):
            if isinstance(node, ast.Attribute) and node.attr in forbidden:
                violations.append(f"{function.name}:{node.lineno} -> .{node.attr}")
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                    and node.func.id == "getattr" and len(node.args) >= 2
                    and isinstance(node.args[1], ast.Constant)
                    and node.args[1].value in forbidden):
                violations.append(
                    f"{function.name}:{node.lineno} -> getattr({node.args[1].value!r})"
                )
    assert not violations, (
        "异常事实聚合不得穿透 AppState 内部属性：\n" + "\n".join(violations)
    )


def test_dispatch_fact_aggregation_does_not_reach_into_app_state():
    path = SRC / "kitchen" / "ai" / "facts.py"
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    targets = {"gather_dispatch_facts", "gather_dispatch_facts_from_source"}
    forbidden = {"board", "repo", "orders", "wall_epoch"}
    violations = []
    for function in tree.body:
        if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if function.name not in targets:
            continue
        for node in ast.walk(function):
            if isinstance(node, ast.Attribute) and node.attr in forbidden:
                violations.append(f"{function.name}:{node.lineno} -> .{node.attr}")
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                    and node.func.id == "getattr" and len(node.args) >= 2
                    and isinstance(node.args[1], ast.Constant)
                    and node.args[1].value in forbidden):
                violations.append(
                    f"{function.name}:{node.lineno} -> getattr({node.args[1].value!r})"
                )
    assert not violations, (
        "派单事实聚合不得穿透 AppState 内部属性：\n" + "\n".join(violations)
    )


def test_r5_lint_passes_on_current_tree():
    from tools.rule_lint import lint
    issues = lint()
    assert issues == [], f"R5 时钟守卫失败：{issues}"


def test_r5_lint_detects_old_method_name(tmp_path):
    # 造一个假的 api/ 目录，确认 lint 真能抓到 state.now() 回归而不是永远绿
    from tools.rule_lint import BAD_METHOD_REF
    assert BAD_METHOD_REF.search("moment = state.now()")
    assert BAD_METHOD_REF.search("clock=self.now,")
    assert not BAD_METHOD_REF.search("moment = state.monotonic()")
    assert not BAD_METHOD_REF.search("datetime.now()")


def test_r5_lint_detects_epoch_into_now():
    from tools.rule_lint import EPOCH_INTO_NOW
    assert EPOCH_INTO_NOW.search("close(t, now=state.wall_epoch())")
    assert not EPOCH_INTO_NOW.search("close(t, wall_epoch=state.wall_epoch())")


def test_pr_template_documents_all_six_rules():
    tpl = (ROOT / ".github" / "pull_request_template.md").read_text(encoding="utf-8")
    for rule in ("R1", "R2", "R3", "R4", "R5", "R6"):
        assert f"**{rule}**" in tpl, f"PR 模板缺少 {rule} 自检项"
    assert "分层受控执行" in tpl
    assert "不绕过权限与审计" in tpl
    assert all(tier in tpl for tier in ("T1", "T2", "T3"))
    assert "docs/requirements.json" in tpl


def test_prepush_hook_runs_ci_and_guards_deploy():
    hook = (ROOT / "tools" / "git-hooks" / "pre-push").read_text(encoding="utf-8")
    assert "tools/ci.py" in hook
    assert "docker compose" in hook
    assert "KITCHEN_SKIP_PREPUSH" in hook
    installer = (ROOT / "tools" / "install-hooks.sh").read_text(encoding="utf-8")
    assert "core.hooksPath" in installer


def test_single_production_entry_and_demos_archived():
    # 审查报告 §3 "入口泛滥"：唯一生产入口 + demo 全部收进 tools/demos/
    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert '[project.scripts]' in pyproject
    assert 'kitchen = "kitchen.api.server:main"' in pyproject
    demos = sorted(p.name for p in (ROOT / "tools" / "demos").glob("*_demo.py"))
    assert len(demos) == 12, f"应有 12 个 demo，实际 {len(demos)}"
    assert not list((ROOT / "tools").glob("*_demo.py")), "tools/ 顶层不应再有 demo"

    # demo 移动后路径层级要跟着改；parents[1] 会指到 tools/ 而不是代码根
    for demo in (ROOT / "tools" / "demos").glob("*.py"):
        text = demo.read_text(encoding="utf-8")
        if "sys.path.insert" in text or "_CODE_ROOT" in text:
            assert "parents[2]" in text, f"{demo.name} 的路径层级没跟着移动更新"


def test_kitchen_bat_serve_is_the_real_server():
    bat = (ROOT / "tools" / "kitchen.bat").read_text(encoding="utf-8")
    serve_block = bat.split(":serve\n", 1)[1].split(":serve-miniapp", 1)[0]
    assert "kitchen.api.server" in serve_block
    assert "miniapp_check.py" not in serve_block
    miniapp_block = bat.split(":serve-miniapp\n", 1)[1].split(":backup", 1)[0]
    assert "miniapp_check.py" in miniapp_block


def test_legacy_deploy_files_archived_not_deleted():
    # 审查报告 §2.1 P2：归档不删除，引用同步改到 legacy/
    legacy = ROOT / "deploy" / "legacy"
    assert (legacy / "nginx.conf").is_file()
    assert (legacy / "kitchen-api.service").is_file()
    assert not (ROOT / "deploy" / "nginx.conf").exists()
    assert not (ROOT / "deploy" / "kitchen-api.service").exists()
    setup = (ROOT / "deploy" / "aliyun-setup.sh").read_text(encoding="utf-8")
    assert "deploy/legacy/nginx.conf" in setup
    assert "deploy/legacy/kitchen-api.service" in setup
    readme = (ROOT / "deploy" / "README.md").read_text(encoding="utf-8")
    assert "legacy/" in readme and "云端未使用" in readme


@pytest.mark.parametrize("name", [
    "docker-compose.yml", "docker-compose.1g.yml", "docker-compose.lite.yml",
])
def test_r7_all_compose_variants_force_production_accounts(name):
    text = (ROOT / "deploy" / name).read_text(encoding="utf-8")
    assert "KITCHEN_ENV: production" in text
    # :? 让缺失/空值在 compose config/up 阶段失败；非法 JSON 由 AccountStore 拒绝。
    assert 'KITCHEN_ACCOUNTS: "${KITCHEN_ACCOUNTS:?' in text


def test_r7_systemd_forces_mode_and_uses_shared_account_validation():
    unit = (ROOT / "deploy/legacy/kitchen-api.service").read_text(encoding="utf-8")
    assert "EnvironmentFile=/etc/kitchen/kitchen.env" in unit
    assert "EnvironmentFile=-/etc/kitchen/kitchen.env" not in unit
    # env 在 EnvironmentFile 之后强制生产，缺账号时统一由 AccountStore 拒绝启动。
    assert "ExecStart=/usr/bin/env KITCHEN_ENV=production" in unit
    assert "KITCHEN_ACCOUNTS" in unit
    for name in ("deploy/gen-env.sh", "deploy/aliyun-setup.sh"):
        text = (ROOT / name).read_text(encoding="utf-8")
        assert "KITCHEN_ACCOUNTS=" in text
        assert "TokenSigner" in text and "digest_password" in text


def test_r8_direct_image_and_public_variant_do_not_trust_xff_by_default():
    dockerfile = (ROOT / "deploy/Dockerfile").read_text(encoding="utf-8")
    assert "--trust-proxy" not in dockerfile
    public = (ROOT / "deploy/docker-compose.1g.yml").read_text(encoding="utf-8")
    assert 'KITCHEN_TRUSTED_PROXIES: "${KITCHEN_TRUSTED_PROXIES:-}"' in public
    # 主入口与 lite 只发布回环，且只信任本机 Nginx。
    for name in ("docker-compose.yml", "docker-compose.lite.yml"):
        text = (ROOT / "deploy" / name).read_text(encoding="utf-8")
        assert '"127.0.0.1:8848:8848"' in text
        assert 'KITCHEN_TRUSTED_PROXIES: "127.0.0.1"' in text


def test_r8_reverse_proxy_configs_overwrite_xff_and_use_explicit_proxy():
    unit = (ROOT / "deploy/legacy/kitchen-api.service").read_text(encoding="utf-8")
    assert "KITCHEN_TRUSTED_PROXIES=127.0.0.1" in unit
    exec_start = unit.split("ExecStart=", 1)[1].split("[Install]", 1)[0]
    assert "--trust-proxy" not in exec_start
    for name in ("deploy/legacy/nginx.conf", "deploy/aliyun-setup.sh"):
        text = (ROOT / name).read_text(encoding="utf-8")
        assert "$proxy_add_x_forwarded_for" not in text
        assert "X-Forwarded-For $remote_addr" in text or (
            "X-Forwarded-For \\$remote_addr" in text)
