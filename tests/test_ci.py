"""CI 自身的失败路径也必须可诊断。"""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]


def test_CI强制真实构建前端():
    from tools import ci

    assert ["npm", "run", "build"] in [argv for _name, argv, _skip in ci.STAGES]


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
