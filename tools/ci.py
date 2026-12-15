# -*- coding: utf-8 -*-
"""本地 CI 入口（A7）：把全部质量关卡串成一条命令。

## 为什么是这个文件而不是只写 GitHub Actions

工程当前不是 git 仓库，Actions yaml 没法在本机验证；而 CI 的价值在
「每次改动后一键验全部」，这与托管平台无关。所以把关卡实现放这里，
yaml 只是包装本文件——**本文件跑绿 = CI 一定绿**（平台差异只剩
Python 版本与依赖安装）。

## 关卡

0. `tools/review_lint.py`（审查守卫 RL001/RL002/RL003：宽异常吞掉必须写理由、AI 输出不得有
   approve/decision/amount 键、审计敏感键必须脱敏。纯静态、约 1 秒，最先跑；口径见
   `docs/15_代码审查标准与流程.md` §5.1 / §5.4）
1. `ruff check`（语法级 E9/F63/F7，配置在 pyproject.toml。**本机没装 ruff 时打印 SKIP**，
   不算通过也不算失败；GitHub Actions 会 `pip install ruff` 让它真跑）
2. `tools/rule_lint.py`（R5 时钟守卫：api/ 无 state.now/wall 旧名、epoch 不传 now= 参数）
3. `tools/consistency_check.py`（README 规模数字守卫，慢关卡之前先跑）
   3b. `tools/claim_guard.py`（全量宣称守卫：文档路径/路由/表结构/CSS/import/用例基线/历史修复/skip 共 ≥10,000 条逐条互证）
4. `tools/anchor_audit_chain.py --self-test`（A10 外部锚点自检：临时合成链删末行后，
   必须同时检出「链头不一致」与「记录数回退」。CI 只验机制；生产写锚点由运行时服务负责）
5. `tools/intent_sampler.py --check`（真实对话语料回归：正常请求不得误建客诉单）
6. `tools/delivery_audit.py`（交付安全：凭据是否被跟踪 / 交付物是否齐全 / 小程序是否还指
   HTTP 裸 IP。阻断项只认「凭据入库」与「核心交付物缺失」）
7. pytest 全量单测（约 8 分钟，本机实测 509s）
8. `tools/migrate.py check`（52 表迁移校验，SQLite 真跑两遍）
9. `npm run build`（管理端真实构建，临时文件隔离到工程 `var/` 下的独立构建目录）
10. `tools/web_check.py`（构建产物与接口冒烟）
11. `tools/check_font_coverage.py`（缺字检测：web 源码汉字必须全部落在自托管字体 cmap 内）
12. `tools/miniapp_check.py`（小程序自检，含 AppID / 配置断言与顾客全链路）
13. `node tests/test_miniapp_runtime.js`（mock wx 验证 401 恢复、写请求不重试、
    订单详情失效会话只读态、地址自愈与购物车事件到 API 的真实调用顺序）
14. `tools/pr_size.py`（PR 体积提示：>400 行 / >10 文件 / >2 域 时提醒，**恒不阻断**；
   默认含未提交工作区，只看已提交加 `--committed-only`）

用法：
    python tools/ci.py                 # 全部关卡，失败即停
    python tools/ci.py --keep-going    # 失败也继续跑后面的关卡
    python tools/ci.py --cov           # pytest 步骤加覆盖率（需 pytest-cov，
                                       #   缺失时打印提示跳过，不算失败）

退出码：全部通过 0，任一失败 1（可直接挂 git hook / 任务计划）。
"""
from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

if sys.stdout.encoding and sys.stdout.encoding.lower() not in {"utf-8", "utf8"}:
    # 子进程统一 UTF-8，GBK 终端遇替换字符也不能掩盖原关卡退出码。
    sys.stdout.reconfigure(errors="backslashreplace")
    sys.stderr.reconfigure(errors="backslashreplace")

#: 关卡清单：(名称, argv, 是否允许跳过)。argv 在 ROOT 下执行。
#: 名称以 `ruff` 开头的那关在装了 ruff 时真跑、没装时明示跳过（不伪造 PASS）。
STAGES: list[tuple[str, list[str], bool]] = [
    ("审查静态守卫", [sys.executable, "tools/review_lint.py"], False),
    ("ruff 语法守卫", [], True),
    ("R5 时钟守卫", [sys.executable, "tools/rule_lint.py"], False),
    ("文档数字守卫", [sys.executable, "tools/consistency_check.py"], False),
    ("全量宣称守卫", [sys.executable, "tools/claim_guard.py"], False),
    ("智能体文本盘点", [sys.executable, "tools/agent_text_audit.py", "--check"], False),
    ("A10 锚点自检", [sys.executable, "tools/anchor_audit_chain.py", "--self-test"], False),
    # 与其余关卡统一走脚本路径，不用 `-m tools.xxx`：便携 Python 的 _pth 模式
    # 下 -m 找不到 tools 包（本机 CI 假 FAIL），直接跑脚本则 always 可用。
    ("意图语料回归", [sys.executable, "tools/intent_sampler.py", "--check"], False),
    ("交付安全自检", [sys.executable, "tools/delivery_audit.py"], False),
    ("pytest 全量单测", [sys.executable, "-m", "pytest", "-o", "addopts=", "-q", "tests/"], False),
    ("迁移校验", [sys.executable, "tools/migrate.py", "check"], False),
    ("管理端 npm 构建", ["npm", "run", "build"], False),
    ("管理端 web_check", [sys.executable, "tools/web_check.py"], False),
    ("字体缺字检测", [sys.executable, "tools/check_font_coverage.py"], False),
    ("小程序 miniapp_check", [sys.executable, "tools/miniapp_check.py"], False),
    ("小程序运行时回归", ["node", "tests/test_miniapp_runtime.js"], False),
    ("PR 体积提示", [sys.executable, "tools/pr_size.py"], True),
]


def _ruff_argv() -> list[str] | None:
    """装了 ruff 才返回 argv；没装返回 None（由调用方打印 SKIP）。

    ruff 是 Rust 二进制，`python -m ruff` 不成立，必须走 PATH 里的可执行文件。
    """
    exe = shutil.which("ruff")
    if not exe:
        return None
    return [exe, "check", "--no-cache", "src", "tests", "tools"]



def _run(name: str, argv: list[str]) -> tuple[bool, float, str]:
    """跑一道关卡，返回 (是否通过, 耗时秒, 输出尾部)。

    失败时把**完整输出**落到 `var/ci-logs/`，tail 里只给路径。原因：全量
    pytest 偶发一次失败时，控制台只留 5 行，根因（端口/时序/资源）当场看不到，
    下次复跑又不复现——没有完整日志等于没法修。
    """
    started = time.perf_counter()
    cwd = ROOT / "web" if argv[:2] == ["npm", "run"] else ROOT
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    if argv[:2] == ["npm", "run"]:
        # 工程 var 继承项目 ACL；用户目录曾导致 esbuild 删除临时文件 Access denied。
        npm = shutil.which("npm")
        if npm is None:
            return False, time.perf_counter() - started, "未安装 Node.js / npm，无法构建管理端"
        temp_root = ROOT / "var"
        temp_root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(
            prefix="kitchen-web-build-", dir=temp_root, ignore_cleanup_errors=True,
        ) as temporary:
            temp = Path(temporary)
            env.update(TEMP=str(temp), TMP=str(temp))
            argv = [npm, *argv[1:]]
            proc = subprocess.run(
                argv, cwd=cwd, env=env, capture_output=True, text=True,
                encoding="utf-8", errors="replace",
            )
    else:
        proc = subprocess.run(
            argv, cwd=cwd, env=env, capture_output=True, text=True,
            encoding="utf-8", errors="replace",
        )
    elapsed = time.perf_counter() - started
    ok = proc.returncode == 0
    tail = "\n".join((proc.stdout or "").splitlines()[-5:])
    if proc.stderr:
        tail += "\n" + "\n".join(proc.stderr.splitlines()[-3:])
    if not ok:
        log_dir = ROOT / "var" / "ci-logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in name)
        path = log_dir / f"{time.strftime('%Y%m%d-%H%M%S')}-{safe}.log"
        body = proc.stdout or ""
        if proc.stderr:
            body += "\n--- stderr ---\n" + proc.stderr
        path.write_text(body, encoding="utf-8")
        tail += f"\n  [完整输出] {path.relative_to(ROOT)}"
    return ok, elapsed, tail


def _pytest_argv(with_cov: bool) -> list[str]:
    argv = [sys.executable, "-m", "pytest", "-o", "addopts=", "-q", "tests/"]
    if not with_cov:
        return argv
    try:
        import pytest_cov  # noqa: F401
    except ImportError:
        print("  [提示] 未安装 pytest-cov（pip install pytest-cov），"
              "本次跳过覆盖率；CI 平台会自动带上。")
        return argv
    return argv + [
        "--cov=kitchen", "--cov-report=term-missing:skip-covered",
        "--cov-report=xml",
    ]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="本地 CI：串跑全部质量关卡")
    parser.add_argument("--keep-going", action="store_true",
                        help="某关失败也继续跑后面的关卡")
    parser.add_argument("--cov", action="store_true",
                        help="pytest 加覆盖率统计（依赖 pytest-cov，缺失自动跳过）")
    args = parser.parse_args(argv)

    print(f"本地 CI（A7）——工程根：{ROOT}")
    # (名称, 是否通过, 耗时, 是否跳过)。跳过单独统计，不混进"通过"里凑数。
    results: list[tuple[str, bool, float, bool]] = []
    failed = False

    for i, (name, argv_i, skippable) in enumerate(STAGES, 1):
        if name.startswith("pytest"):
            argv_i = _pytest_argv(args.cov)
        print(f"\n=== [{i}/{len(STAGES)}] {name} ===")

        if name.startswith("ruff"):
            ruff_argv = _ruff_argv()
            if ruff_argv is None:
                print("  SKIP  未安装 ruff（pip install ruff 或 pip install -e '.[dev]'）")
                print("        GitHub Actions 会装上并真跑；本机跳过不算通过")
                results.append((name, True, 0.0, True))
                continue
            argv_i = ruff_argv

        ok, elapsed, tail = _run(name, argv_i)
        results.append((name, ok, elapsed, False))
        print(f"  {'PASS' if ok else 'FAIL'}  {elapsed:.1f}s")
        if not ok:
            print(tail)
            failed = True
            if not args.keep_going:
                break
        elif args.cov and name.startswith("pytest") and "coverage" in tail.lower():
            print(tail)
        elif skippable:
            print(tail)          # 提示级关卡（PR 体积）的报告要看得见

    print("\n" + "=" * 56)
    for name, ok, elapsed, skipped in results:
        if skipped:
            print(f"  ⏭  {name}（未安装 ruff，跳过）")
        else:
            print(f"  {'✅' if ok else '❌'} {name}（{elapsed:.1f}s）")
    total = sum(e for _, _, e, _ in results)
    counted = [r for r in results if not r[3]]
    passed = sum(1 for _, ok, _, skipped in counted if ok)
    note = f"，{len(results) - len(counted)} 关跳过" if len(counted) != len(results) else ""
    print(f"  合计 {passed}/{len(counted)} 关通过{note}，{total:.0f}s")
    print("=" * 56)
    return 0 if not failed else 1


if __name__ == "__main__":
    raise SystemExit(main())
