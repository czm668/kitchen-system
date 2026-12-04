# -*- coding: utf-8 -*-
"""真机数据持久进程：生产服务接真机 broker（1883）与真实遥测库 runtime.db。

与演示/模拟器口径（18883 + live_demo.db）严格分离——
A10 纪律：真数据与假数据不得共存于同一帧流，库文件也分开。

启动前提：deploy/local_windows/mqtt_broker.py 已在跑（本脚本 --broker 指向它）。
"""
import logging
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

# 网关订阅诊断：paho 包级日志（SUBSCRIBE/SUBACK/PUBLISH 全记录）
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
logging.getLogger("paho").setLevel(logging.DEBUG)

from kitchen.api.server import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main([
        "--port", "8848",
        "--static", str(ROOT / "web" / "dist"),
        "--broker", "127.0.0.1:1883",
        "--db", str(ROOT / "var" / "runtime.db"),
    ]))
