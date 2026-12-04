"""CI 自身的失败路径也必须可诊断。"""
from __future__ import annotations

import json
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import re
import subprocess
import sys
import threading
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]


def test_CI强制真实构建前端():
    from tools import ci

    assert ["npm", "run", "build"] in [argv for _name, argv, _skip in ci.STAGES]


def test_前端构建临时目录使用工程var并随构建释放(monkeypatch, tmp_path):
    from tools import ci

    seen = {}

    def fake_run(argv, *, cwd, env, **kwargs):
        seen["argv"] = argv
        seen["cwd"] = cwd
        seen["temp"] = Path(env["TEMP"])
        assert seen["temp"].is_dir()
        assert seen["temp"].parent == tmp_path / "var"
        assert env["TMP"] == env["TEMP"]
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(ci, "ROOT", tmp_path)
    monkeypatch.setattr(ci.shutil, "which", lambda name: "npm")
    monkeypatch.setattr(ci.subprocess, "run", fake_run)

    ok, _elapsed, _tail = ci._run("管理端 npm 构建", ["npm", "run", "build"])

    assert ok
    assert seen["argv"] == ["npm", "run", "build"]
    assert seen["cwd"] == tmp_path / "web"
    assert not seen["temp"].exists()


def test_前端构建失败仍释放临时目录并保留完整日志(monkeypatch, tmp_path):
    from tools import ci

    seen = {}

    def fake_run(argv, *, cwd, env, **kwargs):
        seen["temp"] = Path(env["TEMP"])
        return SimpleNamespace(returncode=1, stdout="build failed", stderr="details")

    monkeypatch.setattr(ci, "ROOT", tmp_path)
    monkeypatch.setattr(ci.shutil, "which", lambda name: "npm")
    monkeypatch.setattr(ci.subprocess, "run", fake_run)

    ok, _elapsed, tail = ci._run("管理端 npm 构建", ["npm", "run", "build"])

    assert not ok
    assert not seen["temp"].exists()
    logs = list((tmp_path / "var" / "ci-logs").glob("*-管理端_npm_构建.log"))
    assert len(logs) == 1
    assert "build failed" in logs[0].read_text(encoding="utf-8")
    assert "details" in logs[0].read_text(encoding="utf-8")
    assert "完整输出" in tail


def test_并发前端构建使用不同临时目录(monkeypatch, tmp_path):
    from tools import ci

    barrier = threading.Barrier(2)
    seen = []
    lock = threading.Lock()

    def fake_run(argv, *, cwd, env, **kwargs):
        temp = Path(env["TEMP"])
        assert temp.is_dir() and temp.parent == tmp_path / "var"
        barrier.wait(timeout=5)
        with lock:
            seen.append(temp)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(ci, "ROOT", tmp_path)
    monkeypatch.setattr(ci.shutil, "which", lambda name: "npm")
    monkeypatch.setattr(ci.subprocess, "run", fake_run)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(
            lambda _name: ci._run(_name, ["npm", "run", "build"]),
            ["build-a", "build-b"],
        ))

    assert all(ok for ok, _elapsed, _tail in results)
    assert len(seen) == 2 and seen[0] != seen[1]
    assert all(not temp.exists() for temp in seen)


def test_PR模板与CI关卡清单保持同步():
    from tools import ci

    template = (ROOT / ".github" / "pull_request_template.md").read_text(encoding="utf-8")
    workflow = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    names = [name for name, _argv, _skip in ci.STAGES]
    stage_line = next(line for line in template.splitlines() if line.startswith("关卡（"))
    entries = stage_line.split("：", 1)[1].split("。", 1)[0].split(" / ")
    assert entries == names, f"PR 模板关卡顺序或内容与 ci.STAGES 不一致：{entries}"
    assert len(entries) == len(set(entries)), "PR 模板关卡不能重复"
    assert "python tools/ci.py --cov" in workflow
    assert "STAGES" in workflow, "workflow 必须指向唯一关卡清单"
    assert re.search(r"\d+\s*道质量关卡", workflow) is None, "workflow 不能手写易漂移的关卡数量"
    assert "python tools/vision_assets.py import" not in workflow, "普通 CI 不得强依赖外置视觉资产"
    assert "RL001/RL002/RL003" in template


def test_空间预算CI分层门禁阻断高置信违规且上传报告():
    from tools import ci

    workflow = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    step = workflow.split("      - name: 空间预算分层门禁（高置信指标阻断）", 1)[1].split("      - name:", 1)[0]
    upload = workflow.split("      - name: 上传空间预算报告", 1)[1].split("      - name:", 1)[0]
    assert "if: always()" in step
    assert "continue-on-error" not in step
    assert "python tools/space_budget.py" in step
    assert "--profile ci --mode auto" in step
    assert "--output var/space-budget-ci.json" in step
    assert "github.event.pull_request.base.sha" in step
    assert "github.event.before" in step
    assert 'git cat-file -e "${SPACE_BUDGET_BASE}:space-budget-baseline.json"' in step
    assert 'git show "${SPACE_BUDGET_BASE}:space-budget-baseline.json"' in step
    assert "--baseline var/space-budget-baseline.json" in step
    assert "${SPACE_BUDGET_HEAD}:space-budget-baseline.json" not in step
    assert "if: always()" in upload
    assert "name: space-budget-ci" in upload
    assert "path: var/space-budget-ci.json" in upload
    assert all("space_budget.py" not in " ".join(argv) for _name, argv, _skip in ci.STAGES)


def test_每日空间预算基线采集独立且保留30天():
    workflow = (ROOT / ".github" / "workflows" / "space-budget-baseline.yml").read_text(encoding="utf-8")
    assert 'cron: "0 14 * * *"' in workflow
    assert "workflow_dispatch:" in workflow
    assert "--profile ci --mode baseline" in workflow
    assert "--no-hard-gate" in workflow
    assert "--output var/space-budget-daily.json" in workflow
    assert "retention-days: 30" in workflow
    assert "if: always()" in workflow
    assert "python tools/ci.py" not in workflow


def test_gitattributes_保留Linux脚本与视觉证据的字节约束():
    attributes = (ROOT / ".gitattributes").read_text(encoding="utf-8")
    for rule in ("*.sh text eol=lf", "*.py text eol=lf", "*.yml text eol=lf",
                 "fixtures/vision_dataset*.yaml text eol=lf",
                 "runs/vision/**/*.json -text"):
        assert rule in attributes, f"缺少换行约束：{rule}"


def test_GBK控制台失败日志不掩盖真实退出码():
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "gbk"
    env.pop("PYTHONUTF8", None)
    child = "print('\\ufffd'); raise SystemExit(1)"
    code = (
        # 便携 Python 的 python311._pth 不自动加 cwd，子进程显式注入 ROOT，
        # 否则这里测到的是 ModuleNotFoundError，而不是 CI 的 GBK 失败路径。
        f"import sys; sys.path.insert(0, {str(ROOT)!r}); "
        "from tools import ci; "
        f"ci.STAGES = [('bad', [{sys.executable!r}, '-c', {child!r}], False)]; "
        "raise SystemExit(ci.main([]))"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code], cwd=ROOT, env=env,
        capture_output=True, text=True, encoding="gbk", errors="replace",
    )
    assert proc.returncode == 1
    assert "FAIL" in proc.stdout and "\\ufffd" in proc.stdout
    assert "UnicodeEncodeError" not in proc.stdout + proc.stderr


def test_web_check使用临时目录且成功失败都释放状态(monkeypatch):
    from tools import web_check

    seen = {}

    class FakeState:
        def __init__(self, config):
            seen["path"] = Path(config.var_dir)
            assert seen["path"].is_dir()
            self.demo = SimpleNamespace(seed_orders=lambda: None)
            seen["stopped"] = False

        def stop(self):
            seen["stopped"] = True

    monkeypatch.setattr(web_check, "AppState", FakeState)
    monkeypatch.setattr(web_check, "create_server", lambda state, **kwargs: SimpleNamespace(state=state))
    for name in ("check_dist", "check_views", "check_apis", "check_write_routes", "check_health"):
        monkeypatch.setattr(web_check, name, lambda *args: None)
    monkeypatch.setattr(sys, "argv", ["web_check", "--quiet"])

    assert web_check.main() == 0
    first_path = seen["path"]
    assert seen["stopped"] and not first_path.exists()

    def fail(state, args, check):
        raise RuntimeError("probe")

    monkeypatch.setattr(web_check, "_run_checks", fail)
    with pytest.raises(RuntimeError, match="probe"):
        web_check.main()
    assert seen["stopped"] and not seen["path"].exists()


def test_web_check静默与JSON输出纯净且拒绝JSON服务组合(monkeypatch, capsys):
    from tools import web_check

    class FakeState:
        def __init__(self, config):
            self.demo = SimpleNamespace(seed_orders=lambda: None)

        def stop(self):
            pass

    monkeypatch.setattr(web_check, "AppState", FakeState)
    monkeypatch.setattr(web_check, "create_server", lambda state, **kwargs: SimpleNamespace(state=state))
    monkeypatch.setattr(web_check, "check_dist", lambda check: print("must be suppressed"))
    for name in ("check_views", "check_apis", "check_write_routes", "check_health"):
        monkeypatch.setattr(web_check, name, lambda *args: None)

    monkeypatch.setattr(sys, "argv", ["web_check", "--quiet"])
    assert web_check.main() == 0
    assert capsys.readouterr().out == ""

    monkeypatch.setattr(sys, "argv", ["web_check", "--json"])
    assert web_check.main() == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload == {"ok": 0, "failed": 0, "rows": []}

    monkeypatch.setattr(sys, "argv", ["web_check", "--json", "--serve"])
    with pytest.raises(SystemExit) as excinfo:
        web_check.main()
    assert excinfo.value.code == 2


def test_web_check服务启动异常也停止服务器(monkeypatch):
    from tools import web_check

    stopped = []

    class FakeApi:
        port = 8848

        def start(self):
            raise OSError("bind failed")

        def stop(self):
            stopped.append(True)

    monkeypatch.setattr(web_check, "ApiServer", lambda *args, **kwargs: FakeApi())
    monkeypatch.setattr(web_check, "create_server", lambda state, **kwargs: SimpleNamespace(state=state))
    for name in ("check_dist", "check_views", "check_apis", "check_write_routes", "check_health"):
        monkeypatch.setattr(web_check, name, lambda *args: None)
    state = SimpleNamespace(demo=SimpleNamespace(seed_orders=lambda: None))
    args = SimpleNamespace(serve=True, json=False, quiet=True, port=8848)
    with pytest.raises(OSError, match="bind failed"):
        web_check._run_checks(state, args, web_check.Checker(verbose=False))
    assert stopped == [True]
