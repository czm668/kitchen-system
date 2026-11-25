"""公共恢复链路必须能被读屏识别为按钮。"""
from pathlib import Path
import re


def test_公共错误与空态动作有按钮语义():
    template = (Path(__file__).parents[1] / "miniapp/templates/common.wxml").read_text(encoding="utf-8")
    actions = re.findall(r"<view\b[^>]*bindtap=\"(?:retry|emptyAction)\"[^>]*>", template)
    assert len(actions) == 2
    assert all('aria-role="button"' in action for action in actions)


def test_会话失效时隐藏旧订单及催菜操作():
    template = (Path(__file__).parents[1] / "miniapp/pages/order-detail/order-detail.wxml").read_text(encoding="utf-8")
    assert 'wx:if="{{error}}" is="state-error"' in template
    assert '<block wx:if="{{order && !error}}">' in template
