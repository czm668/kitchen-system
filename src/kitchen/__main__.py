# -*- coding: utf-8 -*-
"""`python -m kitchen`：装了包也能直接起服务。

`python -m kitchen.api.server` 会让包在导入时先执行 `kitchen.api.__init__`，
runpy 再执行子模块，于是出现 `RuntimeWarning: found in sys.modules`。
从包入口转发一次就没有这个问题，也给"零依赖直接跑"一个更短的命令。
"""
from __future__ import annotations

from .api.server import main

if __name__ == "__main__":
    raise SystemExit(main())