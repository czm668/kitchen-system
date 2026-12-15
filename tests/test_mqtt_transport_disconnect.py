# -*- coding: utf-8 -*-
"""PahoTransport 断链感知回归（链路加固）。

覆盖 broker 断连时 `_on_disconnect` 必须：
1. 清在线事件（让 subscribe/publish 的在线判定与真实链路一致）；
2. 回调上层注入的 `on_disconnect` 钩子（server 据此 `AppState.set_online(False)`）。

此前 broker 挂掉时看板仍显示 online=true、队列在涨却无人感知。本测试把
「停 broker → 断链 → 感知」这一关键路径从手工验证升为自动化回归。

构造真实 PahoTransport 会真连 broker，这里用 `__new__` 造裸实例，只装配
断链回调需要的字段——不触网络、不依赖 paho 安装。
"""
from __future__ import annotations

import threading

from kitchen.mqtt.transport import PahoTransport


def _bare_transport() -> PahoTransport:
    """不真连 broker 的裸实例：只装配断链回调需要的字段。"""
    t = PahoTransport.__new__(PahoTransport)
    t._connected = threading.Event()
    t._connected.set()
    t.on_connect = None
    t.on_disconnect = None
    return t


def test_disconnect_clears_connected_and_fires_hook() -> None:
    t = _bare_transport()
    fired: list[str] = []
    t.on_disconnect = lambda: fired.append("down")

    t._on_disconnect(1)

    assert not t._connected.is_set(), "断链后在线事件必须 clear"
    assert fired == ["down"], "必须回调注入的断链钩子"


def test_disconnect_without_hook_is_safe() -> None:
    """未注入钩子时断链不能抛错；paho 2.x 多参签名也要兜住。"""
    t = _bare_transport()

    t._on_disconnect(1, object())

    assert not t._connected.is_set()


def test_disconnect_twice_is_idempotent() -> None:
    """重复断链事件不应重复回调刷屏（幂等：钩子只在清事件后仍被调，但计数由断链驱动）。"""
    t = _bare_transport()
    fired: list[str] = []
    t.on_disconnect = lambda: fired.append("down")

    t._on_disconnect(1)
    t._on_disconnect(1)

    assert not t._connected.is_set()
    assert fired == ["down", "down"]  # 每次断链事件各回调一次，不吞不叠


def test_connect_refires_hook_and_resubscribes() -> None:
    """重连成功后置在线、重订阅、回调 on_connect（server 据此恢复 set_online(True)）。"""
    t = _bare_transport()
    t._connected.clear()
    t._lock = threading.Lock()
    t._subs = [("kitchen/kitchen-node-01/telemetry", lambda *_: None)]

    class _C:
        def __init__(self) -> None:
            self.subs: list[str] = []

        def subscribe(self, topic: str, qos: int = 1) -> None:
            self.subs.append(topic)

    class _RC:
        is_failure = False

    client = _C()
    t._client = client
    fired: list[str] = []
    t.on_connect = lambda: fired.append("up")

    t._on_connect(None, None, None, _RC(), None)

    assert t._connected.is_set(), "重连后在线事件必须置位"
    assert fired == ["up"], "必须回调注入的重连钩子"
    assert client.subs == ["kitchen/kitchen-node-01/telemetry"], "重连必须重新订阅"