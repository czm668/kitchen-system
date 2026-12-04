# -*- coding: utf-8 -*-
"""清钉工具：删除 broker 上某主题的 retained 毒丸。

背景（2026-12-03 破案）：amqtt 0.12 会对每个新连接无条件推送 retained 消息
（无需订阅）。若某客户端用 retain=true 发布过载荷（如冒烟固件旧版），毒丸会
排在 PUBACK 前面，打断手写 MQTT 客户端的应答状态机（生产固件 Qos1Publisher
曾因此"1 帧后永久静默"死循环）。

用法：
    python clear_retained.py [topic]
    默认 topic: kitchen/kitchen-node-01/telemetry

MQTT 规范：向同主题发布空载荷 retained 消息 = 删除该主题的保留消息。
"""
import os
import socket
import struct
import sys
import time

site_packages = os.environ.get(
    "AMQTT_SITE_PACKAGES",
    r"D:\liulan1\毕设\.local\python311\Lib\site-packages",
)
sys.path.insert(0, site_packages)  # paho 依赖（非必需，纯 socket 也可）


def main() -> None:
    topic = sys.argv[1] if len(sys.argv) > 1 else "kitchen/kitchen-node-01/telemetry"
    host, port = "127.0.0.1", 1883
    s = socket.create_connection((host, port), timeout=5)
    cid = b"kitchen-poison-clear"
    vh = b"\x00\x04MQTT\x04\x02\x00\x1E" + struct.pack(">H", len(cid)) + cid
    s.sendall(b"\x10" + bytes([len(vh)]) + vh)
    ack = s.recv(4)
    assert ack[0] == 0x20, f"CONNACK 异常: {ack.hex()}"
    tb = topic.encode()
    body = struct.pack(">H", len(tb)) + tb  # 空 payload
    s.sendall(b"\x31" + bytes([len(body)]) + body)  # 0x31 = PUBLISH QoS0 + RETAIN
    time.sleep(0.5)
    s.close()
    print(f"已对 {topic!r} 发送空 retained 清钉包")


def verify() -> None:
    """新连接验证：不应再收到任何字节。"""
    topic = sys.argv[1] if len(sys.argv) > 1 else "kitchen/kitchen-node-01/telemetry"
    s = socket.create_connection(("127.0.0.1", 1883), timeout=5)
    cid = b"kitchen-poison-verify"
    vh = b"\x00\x04MQTT\x04\x02\x00\x1E" + struct.pack(">H", len(cid)) + cid
    s.sendall(b"\x10" + bytes([len(vh)]) + vh)
    s.recv(4)
    s.settimeout(3)
    buf = b""
    try:
        while True:
            d = s.recv(4096)
            if not d:
                break
            buf += d
    except socket.timeout:
        pass
    s.close()
    print(f"验证：新连接收到 {len(buf)} 字节 -> "
          + ("毒丸已清除 OK" if not buf else f"仍有 retained! HEX: {buf[:60].hex()}"))


if __name__ == "__main__":
    main()
    time.sleep(1)
    verify()
