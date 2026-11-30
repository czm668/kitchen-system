"""公共恢复链路必须能被读屏识别为按钮。"""
from pathlib import Path
import re


def test_公共错误与空态动作有按钮语义():
    template = (Path(__file__).parents[1] / "miniapp/templates/common.wxml").read_text(encoding="utf-8")
    actions = re.findall(r"<view\b[^>]*bindtap=\"(?:retry|emptyAction)\"[^>]*>", template)
    assert len(actions) == 2
    assert all('aria-role="button"' in action for action in actions)


def test_会话失效时保留旧订单详情但隐藏催菜操作():
    template = (Path(__file__).parents[1] / "miniapp/pages/order-detail/order-detail.wxml").read_text(encoding="utf-8")
    assert 'is="state-error"' in template
    assert 'wx:if="{{error && !order}}"' in template
    assert 'wx:if="{{error}}" class="card card--flat"' in template
    assert '当前显示上次成功数据' in template
    assert 'wx:if="{{item.can_urge && !error}}"' in template
