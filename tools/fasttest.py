# -*- coding: utf-8 -*-
"""分层快速测试入口。

把“全量约 3000 用例、串行 40+ 分钟”拆成日常秒级反馈：

    python tools/fasttest.py             # 快测：核心子集，并行，约 23s（日常改动默认跑这个）
    python tools/fasttest.py --all       # 全量：稳定并发 -n 8 --dist loadfile（发布前跑）
    python tools/fasttest.py --changed   # 只重跑上次失败用例（--lf，最快）
    python tools/fasttest.py --vision    # 视觉线单独跑（-n 4，慢，按需）

约定：Windows 下 pytest-xdist 用 -n auto(=20) 跑全量会在 execnet worker 启动阶段崩溃，
故全量/视觉固定用较小并发与 --dist loadfile（按文件分配，worker 更稳）。
"""
import glob
import os
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

CORE = [
    "tests/test_api_core.py",
    "tests/test_coldchain.py",
    "tests/test_compliance.py",
    "tests/test_dispatch_contract.py",
    "tests/test_engineering_rules.py",
    "tests/test_finance.py",
    "tests/test_flame_guard.py",
    "tests/test_gas_monitor.py",
    "tests/test_ai_policy.py",
    "tests/test_process_dispatch.py",
    "tests/test_api_views_actions.py",
]

# 全量并行度：min(核数, 8)，避开 -n auto 在 Windows 上的 worker 崩溃。
SAFE_WORKERS = str(min(os.cpu_count() or 4, 8))


def run(extra, targets):
    cmd = [sys.executable, "-m", "pytest", *targets, "-q", "--tb=short", *extra]
    print(">>", " ".join(cmd))
    return subprocess.call(cmd, cwd=ROOT)


def vision_files():
    pattern = os.path.join(ROOT, "tests", "test_vision_*.py")
    return sorted(glob.glob(pattern))


def main(argv):
    mode = argv[1] if len(argv) > 1 else "--fast"
    if mode == "--all":
        return run(["-n", SAFE_WORKERS, "--dist", "loadfile"], ["tests"])
    if mode == "--changed":
        return run(["-n", "auto", "--lf"], CORE)
    if mode == "--vision":
        return run(["-n", "4", "--dist", "loadfile"], vision_files())
    return run(["-n", "auto"], CORE)


if __name__ == "__main__":
    sys.exit(main(sys.argv))