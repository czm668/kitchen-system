# -*- coding: utf-8 -*-
"""面向智能体文本的契约测试：镜像副本不得漂移，过期声明不得回流。

背景（2026-12-15 文本审计）：`03_设计文档/10–12` 与代码工程 `docs/10–12`
双份并存且已漂移，03 侧还留着过期数字「2634 pytest」。审计已把这三份改为
superseded 指针。本测试把「同名编号文档只许有一个现行本」钉成断言——
重复/漂移的镜像文本再出现即红，不靠人工巡检。

为什么是测试而不是再写一段「请勿重复文档」的说明：说明本身会过期，
断言不会。机器能判的，不靠人记。
"""
from __future__ import annotations

from pathlib import Path

import pytest

KITCHEN = Path(__file__).resolve().parents[1]          # 02_项目代码/kitchen
REPO = KITCHEN.parents[1]                              # kitchen-system 仓库根
DOCS = KITCHEN / "docs"
DOC3 = REPO / "03_设计文档"


def _is_superseded(text: str) -> bool:
    """指针文件 = front-matter 声明 status: superseded。"""
    head = text.split("---")[1] if text.startswith("---") else ""
    return "status: superseded" in head


@pytest.mark.parametrize(
    "doc", sorted(DOCS.glob("*.md")), ids=lambda p: p.name,
)
def test_mirror_is_pointer_or_identical(doc: Path) -> None:
    """docs 与 03 同名编号文档：03 侧必须是指针，或与 docs 逐字一致。"""
    if not doc.name[:2].isdigit():
        pytest.skip("非编号文档，不属于双镜像口径")
    twin = DOC3 / doc.name
    if not twin.exists():
        pytest.skip("03 侧无同名镜像")
    twin_text = twin.read_text(encoding="utf-8")
    if _is_superseded(twin_text):
        return
    assert twin_text == doc.read_text(encoding="utf-8"), (
        f"{twin.relative_to(REPO)} 与 docs 同名文档内容漂移且未标 superseded；"
        "应删重复并改为指针（参考 03_设计文档/01–09）")


def test_design_readme_has_no_stale_threshold_claim() -> None:
    """03_设计文档/README 不得再声称「判据只在文档里」——代码已落地 env_thresholds。"""
    readme = DOC3 / "README.md"
    if not readme.is_file():
        pytest.skip("当前检出无 03_设计文档 镜像（独立克隆）")
    readme = readme.read_text(encoding="utf-8")
    assert "只在文档里" not in readme, (
        "03_设计文档/README 的『判据类内容目前只在文档里』已过期："
        "阈值已由 src/kitchen/rules/loader.py 从 env_thresholds 装载，请改回与代码一致")