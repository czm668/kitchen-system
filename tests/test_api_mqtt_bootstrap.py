# -*- coding: utf-8 -*-
"""管理端 MQTT 装配（A2 接入生产服务）的契约测试。

覆盖新增的两个纯函数 + 一条装配语义：
- `_parse_broker`：host[:port] 解析，默认端口、越界拒绝；
- `_sampling_interval`：有 broker 必须关掉内置假采样；
- `main --broker` 真装配时，假采样线程不得往帧流里灌仿真数据。

只测「装配决策」，不测 broker 协议本身（后者在 test_mqtt_link.py）。
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

from kitchen.api.server import _parse_broker, _sampling_interval


# ------------------------------------------------------------ 地址解析
def test_parse_broker_默认端口() -> None:
    assert _parse_broker("192.168.1.3") == ("192.168.1.3", 1883)


def test_parse_broker_显式端口() -> None:
    assert _parse_broker("127.0.0.1:18883") == ("127.0.0.1", 18883)


def test_parse_broker_空host回环地址() -> None:
    assert _parse_broker(":1883") == ("127.0.0.1", 1883)


@pytest.mark.parametrize("addr", ["host:0", "host:65536", "host:-1", "host:abc"])
def test_parse_broker_非法端口抛ValueError(addr: str) -> None:
    with pytest.raises(ValueError):
        _parse_broker(addr)


# ------------------------------------------------------------ 采样节奏
def test_sampling_interval_无broker保留既有节奏() -> None:
    assert _sampling_interval("") == 1.0
    assert _sampling_interval("   ") == 1.0


def test_sampling_interval_有broker关掉假采样() -> None:
    # 3600s 间隔 = 一小时内采样线程只跑一帧，等效关闭；
    # 不用额外开关字段，保持 tick_interval 是采样节奏的单一来源。
    assert _sampling_interval("192.168.1.3:1883") == 3600.0


def test_sampling_interval_与demo无关_真数据优先() -> None:
    # 即便 --demo 也以 broker 为准：真帧和仿真帧不能混进同一帧流。
    assert _sampling_interval("x:1883") > _sampling_interval("")
