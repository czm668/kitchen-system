# -*- coding: utf-8 -*-
"""静态契约回归：修复过、但当时没有行为测试的部署/UI 缺陷。

这些缺陷（HEALTHCHECK 走鉴权接口、.dockerignore 漏排大目录、Toast 用魔法
z-index、裸 :hover 破坏触摸端）都是“改了代码没改测试”。这里用文件级断言
把它们钉死，防止回退。
"""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _read(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


def test_健康检查用免鉴权接口():
    # 缺陷 40057a7：HEALTHCHECK 用 /api/meta 需要登录，容器永远 unhealthy。
    text = _read("deploy/Dockerfile")
    start = text.index("HEALTHCHECK")
    block = text[start:start + 500]
    cmd = block[block.index("CMD"):]
    assert "/api/health" in cmd
    assert "/api/meta" not in cmd


def test_docker构建忽略可再生与大目录():
    # 缺陷 cee6633/0a77664：构建上下文是仓库根，不排 datasets/runs 会打包数 GB。
    lines = {line.strip() for line in _read(".dockerignore").splitlines()}
    for need in ("datasets/", "runs/", "weights/", "var/", ".git/",
                 "web/node_modules/", "tests/"):
        assert need in lines
    for keep in ("!src/", "!tools/", "!migrations/"):
        assert keep in lines


def test_toast顶层用z索引token而非魔法数字():
    # 缺陷 18dc96d：普通提示层 z-index 硬编码 95，层级一调就盖住别的浮层。
    css = _read("web/src/styles/theme.css")
    vue = _read("web/src/components/ToastHost.vue")
    assert "--z-toast-top:" in css
    assert "var(--z-toast-top)" in vue
    assert "z-index: 95" not in vue


def test_裸hover都在悬停媒体查询内():
    # 缺陷 25c5fa0：35 处裸 :hover 在触摸端“粘住”。约定所有 :hover 放末尾媒体块。
    lines = _read("web/src/styles/theme.css").splitlines()
    media_idx = next(i for i, line in enumerate(lines) if "@media (hover: hover)" in line)
    before = [line.strip() for line in lines[:media_idx] if ":hover" in line]
    assert all(line.startswith(("/*", "*", "契约原文")) for line in before), before
    assert sum(":hover" in line for line in lines[media_idx:]) >= 9