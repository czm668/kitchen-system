#!/usr/bin/env python3
"""Standalone MQTT broker for real-device uplink (LAN demo).

Runs an amqtt broker bound to 0.0.0.0:1883 so the ESP32-S3 node on the
same WLAN can publish telemetry remotely. Log lines go to stdout; watch
for client connect/session-subscribe entries to confirm the device is in.

Usage (Python 3.11 env with amqtt installed):
    python tools/mqtt_broker_standalone.py [--port 1883] [--seconds N]
"""
import argparse
import asyncio
import signal
import sys

from amqtt.broker import Broker


async def run_broker(bind: str) -> None:
    cfg = {
        "listeners": {"default": {"type": "tcp", "bind": bind}},
        "auth": {"allow-anonymous": True},
        "topic-check": {"enabled": False},
    }
    broker = Broker(cfg)
    await broker.start()
    print(f"BROKER_READY bind={bind}", flush=True)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:
            pass  # Windows: rely on KeyboardInterrupt
    try:
        await stop.wait()
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    await broker.shutdown()
    print("BROKER_SHUTDOWN", flush=True)


def main() -> int:
    parser = argparse.ArgumentParser(description="standalone amqtt broker")
    parser.add_argument("--port", type=int, default=1883)
    parser.add_argument("--bind", default="0.0.0.0")
    parser.add_argument("--seconds", type=float, default=0.0,
                        help="auto stop after N seconds (0 = run forever)")
    args = parser.parse_args()
    bind = f"{args.bind}:{args.port}"

    if args.seconds > 0:
        async def timed() -> None:
            task = asyncio.create_task(run_broker(bind))
            await asyncio.sleep(args.seconds)
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        asyncio.run(timed())
    else:
        try:
            asyncio.run(run_broker(bind))
        except KeyboardInterrupt:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
