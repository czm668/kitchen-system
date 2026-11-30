# -*- coding: utf-8 -*-
"""局域网 MQTT Broker：供 ESP32 冒烟测试使用，不提供账号认证。"""
from __future__ import annotations

import argparse
import asyncio
import ipaddress


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="局域网 MQTT 冒烟 Broker")
    parser.add_argument("--host", default="127.0.0.1", help="监听地址，默认仅回环")
    parser.add_argument("--port", type=int, default=1883, help="监听端口，默认 1883")
    parser.add_argument(
        "--allow-anonymous-lan",
        action="store_true",
        help="确认在非回环地址开放无认证 MQTT（仅限隔离局域网冒烟）",
    )
    return parser


def is_loopback_host(host: str) -> bool:
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


async def serve(host: str, port: int) -> None:
    from amqtt.broker import Broker

    broker = Broker({
        "listeners": {"default": {"type": "tcp", "bind": f"{host}:{port}"}},
        "auth": {"allow-anonymous": True},
        "topic-check": {"enabled": False},
    })
    await broker.start()
    print(f"MQTT broker listening on {host}:{port} (anonymous, LAN smoke only)", flush=True)
    try:
        await asyncio.Event().wait()
    finally:
        await broker.shutdown()


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()
    if not is_loopback_host(args.host) and not args.allow_anonymous_lan:
        parser.error("非回环监听必须显式追加 --allow-anonymous-lan；该模式仅限隔离局域网")
    if not is_loopback_host(args.host):
        print("WARNING: anonymous MQTT is exposed to the LAN; use an isolated test network", flush=True)
    try:
        asyncio.run(serve(args.host, args.port))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
