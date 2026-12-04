# -*- coding: utf-8 -*-
"""真机 MQTT broker（纯 broker，零模拟器数据）——本机 Windows 部署版。

真机固件 secrets.h 目标 192.168.1.3:1883；本机该地址为 WLAN 口。
只做转发，不注入任何假帧——A10 纪律：真数据与假数据不得共存于同一帧流。

为什么用系统 Python 启动：系统 python.exe 已有防火墙入站放行规则（1883
入站只对该解释器放行），便携版没有——免管理员即可让固件从局域网连入。
amqtt 依赖从便携版 site-packages 注入。
"""
import asyncio
import logging
import sys
from pathlib import Path

# 便携版 amqtt 注入（路径按机器调整，或设 AMQTT_SITE_PACKAGES 环境变量）
import os

site_packages = os.environ.get(
    "AMQTT_SITE_PACKAGES",
    r"D:\liulan1\毕设\.local\python311\Lib\site-packages",
)
sys.path.insert(0, site_packages)

from amqtt.broker import Broker  # noqa: E402

CONFIG = {
    "listeners": {
        "default": {"type": "tcp", "bind": "0.0.0.0:1883"},
    },
    "sys_interval": 10,
    "auth": {"allow-anonymous": True},
    "topic_check": {"enabled": False},
}
# 注意：不要设 timeout_disconnect_delay=0（语义是"永不超时"，会留僵尸会话）；
# 保持默认，让 keepalive 超时的死连接自动清理。


async def main() -> None:
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s %(message)s")
    broker = Broker(CONFIG)
    await broker.start()
    logging.info("broker up on 0.0.0.0:1883")
    try:
        while True:
            await asyncio.sleep(3600)
    finally:
        await broker.shutdown()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
