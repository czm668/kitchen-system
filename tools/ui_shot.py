# -*- coding: utf-8 -*-
"""用 Edge 无头 + CDP 给管理端截图（真实时间等待，可复用）。

为什么不用 `--screenshot --virtual-time-budget`：主界面登录后会挂一条 SSE
长连接，虚拟时钟等不到「网络空闲」，截图命令直接卡死；`--timeout` 又是
load 事件一触发就拍，异步登录还没完成。CDP 可以「先登录、再跳路由、再
按真实秒数等渲染」，结果才是主界面而不是启动屏。

只依赖标准库（WebSocket 握手与帧自己写），不引 playwright/selenium。

用法::

    python tools/ui_shot.py --base http://127.0.0.1:18856 \
        --routes overview,tickets,finance --out var/ui-shots

服务需已启动；登录用演示账号 admin/kitchen2026。自动截图须使用
`npm run build:demo` 生成的 dist-demo；生产 dist 不支持 autologin。
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import socket
import struct
import subprocess
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
EDGE = r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"


class CDP:
    """最小 CDP 客户端：文本帧 + 按 id 等响应。"""

    def __init__(self, ws_url: str) -> None:
        rest = ws_url.split("://", 1)[1]
        hostport, self.path = rest.split("/", 1)
        host, port = hostport.rsplit(":", 1)
        self.sock = socket.create_connection((host, int(port)), timeout=15)
        key = base64.b64encode(os.urandom(16)).decode()
        request = (
            f"GET /{self.path} HTTP/1.1\r\nHost: {hostport}\r\n"
            "Upgrade: websocket\r\nConnection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n"
        )
        self.sock.sendall(request.encode())
        response = b""
        while b"\r\n\r\n" not in response:
            response += self.sock.recv(4096)
        if b" 101 " not in response.split(b"\r\n", 1)[0]:
            raise ConnectionError(response[:200].decode("latin-1", "replace"))
        _, _, remainder = response.partition(b"\r\n\r\n")
        self._buffer = remainder
        self._id = 0

    def _read_exact(self, count: int) -> bytes:
        while len(self._buffer) < count:
            chunk = self.sock.recv(count - len(self._buffer))
            if not chunk:
                raise ConnectionError("CDP 连接被关闭")
            self._buffer += chunk
        data, self._buffer = self._buffer[:count], self._buffer[count:]
        return data

    def _send(self, text: str, opcode: int = 0x1) -> None:
        data = text.encode("utf-8")
        mask = os.urandom(4)
        n = len(data)
        first = 0x80 | opcode  # FIN + 文本帧或 pong 控制帧
        if n < 126:
            header = bytes([first, 0x80 | n])
        elif n < 65536:
            header = bytes([first, 0x80 | 126]) + struct.pack(">H", n)
        else:
            header = bytes([first, 0x80 | 127]) + struct.pack(">Q", n)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
        self.sock.sendall(header + mask + masked)

    def _recv(self) -> str:
        chunks: list[bytes] = []
        while True:
            head = self._read_exact(2)
            fin = bool(head[0] & 0x80)
            opcode = head[0] & 0x0F
            masked = bool(head[1] & 0x80)
            length = head[1] & 0x7F
            if length == 126:
                length = struct.unpack(">H", self._read_exact(2))[0]
            elif length == 127:
                length = struct.unpack(">Q", self._read_exact(8))[0]
            mask = self._read_exact(4) if masked else b""
            data = self._read_exact(length) if length else b""
            if mask:
                data = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
            if opcode == 0x9:  # 浏览器会等 pong 再继续，不回复会让 Page.enable 超时
                self._send(data.decode("latin-1"), opcode=0xA)
                continue
            if opcode in (0x0, 0x1, 0x2):
                chunks.append(data)
                if fin:
                    return b"".join(chunks).decode("utf-8", "replace")

    def call(self, method: str, params: dict | None = None) -> dict:
        self._id += 1
        current = self._id
        self._send(json.dumps({"id": current, "method": method,
                               "params": params or {}}))
        while True:
            message = json.loads(self._recv())
            if message.get("id") == current:
                if "error" in message:
                    raise RuntimeError(f"{method}: {message['error']}")
                return message.get("result", {})

    def close(self) -> None:
        self.sock.close()


def _wait_cdp(port: int, timeout: float = 20.0) -> str:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(
                    f"http://127.0.0.1:{port}/json/list", timeout=2) as resp:
                for target in json.loads(resp.read()):
                    if (target.get("type") == "page"
                            and target.get("url", "").startswith(("http://", "https://", "about:"))
                            and target.get("webSocketDebuggerUrl")):
                        return target["webSocketDebuggerUrl"]
        except OSError:
            time.sleep(0.4)
    raise TimeoutError("Edge CDP 端口未就绪")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Edge 无头 CDP 截图")
    parser.add_argument("--base", default="http://127.0.0.1:8848")
    parser.add_argument("--routes", default="overview,tickets,finance")
    parser.add_argument("--out", default="var/ui-shots")
    parser.add_argument("--cdp-port", type=int, default=9333)
    parser.add_argument("--width", type=int, default=1440)
    parser.add_argument("--height", type=int, default=900)
    parser.add_argument("--wait", type=float, default=3.0, help="每页渲染等待秒")
    parser.add_argument("--theme", choices=("light", "dark"), default="light",
                        help="页面主题（App.vue 仅本机支持 ?theme= 覆盖）")
    parser.add_argument("--focus-tabs", type=int, default=0,
                        help="截图前按 Tab 次数（0=不聚焦）。模糊 20px 焦点测试需要带焦点的截图")
    parser.add_argument("--suffix", default="", help="输出文件名后缀")
    args = parser.parse_args(argv)
    out = (ROOT / args.out).resolve()
    out.mkdir(parents=True, exist_ok=True)

    profile = out / "edge-profile"
    profile.mkdir(exist_ok=True)
    proc = subprocess.Popen([
        EDGE, "--headless=new", "--disable-gpu", "--no-first-run",
        "--no-default-browser-check", "--disable-sync",
        f"--remote-debugging-port={args.cdp_port}",
        f"--user-data-dir={profile}",
        f"--window-size={args.width},{args.height}", "about:blank",
    ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        cdp = CDP(_wait_cdp(args.cdp_port))
        try:
            cdp.call("Page.enable")
            cdp.call("Emulation.setDeviceMetricsOverride", {
                "width": args.width, "height": args.height,
                "deviceScaleFactor": 1, "mobile": False})
            # 登录：直接调后端拿 token 写 sessionStorage（与前端同一 key）。
            # 不依赖 dist 里的 probe 页——`npm run build` 会清空 dist。
            cdp.call("Page.navigate", {"url": args.base})
            time.sleep(1.5)
            login_js = (
                "fetch('/api/auth/login',{method:'POST',"
                "headers:{'Content-Type':'application/json'},"
                "body:JSON.stringify({username:'admin',password:'kitchen2026'})})"
                ".then(r=>r.json()).then(d=>{"
                "sessionStorage.setItem('kitchen.token', d.data.token);"
                # 关掉首登引导：引导层会把整页压暗，截出来看不到真实版面。
                "localStorage.setItem('kitchen.onboarded','1');"
                "return d.data.token ? 'ok' : 'fail'})"
            )
            result = cdp.call("Runtime.evaluate", {
                "expression": login_js, "awaitPromise": True, "returnByValue": True})
            if (result.get("result") or {}).get("value") != "ok":
                raise RuntimeError(f"登录失败：{result}")
            for route in [x.strip() for x in args.routes.split(",") if x.strip()]:
                # 清掉上次 URL，并在 query 里加唯一参数：两者缺一不可。
                # 只改 hash 不会整页重载，App 的 onHashChange 可能沿用旧视图；
                # 带唯一 query 强制重载后，若 lastRoute 仍在，bootstrap 又会把
                # 视图覆盖回旧页（实测 kpi 被截成 finance）。所以先移除 lastRoute。
                cdp.call("Runtime.evaluate", {
                    "expression": "localStorage.removeItem('kitchen.lastRoute')"})
                cdp.call("Page.navigate", {
                    "url": f"{args.base}/?autologin&theme={args.theme}&shot={route}#/{route}"})
                time.sleep(args.wait)
                focused = ""
                if args.focus_tabs:
                    # 键盘 Tab：只有键盘导航才会激活 :focus-visible，
                    # 脚本 focus() 不会触发该伪类，所以必须走真实按键。
                    for _ in range(args.focus_tabs):
                        cdp.call("Input.dispatchKeyEvent", {
                            "type": "rawKeyDown", "key": "Tab", "code": "Tab",
                            "windowsVirtualKeyCode": 9, "nativeVirtualKeyCode": 9})
                        cdp.call("Input.dispatchKeyEvent", {
                            "type": "keyUp", "key": "Tab", "code": "Tab",
                            "windowsVirtualKeyCode": 9, "nativeVirtualKeyCode": 9})
                        time.sleep(0.06)
                    time.sleep(0.25)
                    ring_js = ("(()=>{const e=document.activeElement;if(!e)return null;"
                               "const r=e.getBoundingClientRect();const s=getComputedStyle(e);"
                               "const cx=Math.round(r.x+r.width/2),cy=Math.round(r.y+r.height/2);"
                               "const hit=document.elementFromPoint(cx,cy);"
                               "const layers=['.tabbar','.sidebar','.topbar'].map(q=>document.querySelector(q)).filter(Boolean);"
                               "const cov=layers.find(L=>hit&&(L===hit||L.contains(hit)));"
                               "return JSON.stringify({tag:e.tagName.toLowerCase(),"
                               "cls:String(e.className).slice(0,40),"
                               "text:(e.textContent||'').trim().slice(0,20),"
                               "focusVisible:e.matches(':focus-visible'),"
                               "outline:s.outlineStyle+' '+s.outlineWidth+' offset '+s.outlineOffset,"
                               "rect:{x:Math.round(r.x),y:Math.round(r.y),"
                               "w:Math.round(r.width),h:Math.round(r.height)},"
                               "occludedBy:cov?(String(cov.className).slice(0,20)||cov.tagName.toLowerCase()):null,"
                               "hitTag:hit?hit.tagName.toLowerCase():null});})()")
                    res = cdp.call("Runtime.evaluate", {
                        "expression": ring_js, "returnByValue": True})
                    focused = str((res.get("result") or {}).get("value"))
                    print(f"  focused: {focused}")
                shot = cdp.call("Page.captureScreenshot", {"format": "png"})
                target = out / f"{route}{args.suffix}.png"
                target.write_bytes(base64.b64decode(shot["data"]))
                print(f"  {route} -> {target.name} ({target.stat().st_size} B)")
                if focused:
                    (out / f"{route}{args.suffix}.focus.json").write_text(
                        focused, encoding="utf-8")
        finally:
            cdp.close()
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())