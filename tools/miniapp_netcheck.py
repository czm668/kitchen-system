# -*- coding: utf-8 -*-
"""顾客小程序「网络不可用」一键体检（只读，不改任何配置）。

    python tools/miniapp_netcheck.py           # 只体检
    python tools/miniapp_netcheck.py --fix     # 8848 无监听时自动拉起后端

按「端口 → 回环 HTTP → 局域网 HTTP → 环境干扰」四层定位，最后给一句结论
和一条可直接复制的修复命令。90% 的现场问题是**后端服务压根没起**：
开发者工具往 8848 发 SYN 没人接，页面只会笼统显示「网络不可用」。

两个容易误判的点：

* 系统设了 `HTTP_PROXY` 时，`curl http://127.0.0.1:8848/...` 会走代理拿回
  **502**，看起来像服务挂了，其实服务可能好好的。这里一律用
  `ProxyHandler({})` 绕开代理直连。
* 端口「能连上」和「返回 200」是两回事：连上但返回 404/500 说明服务在，
  只是路径或后端状态有问题，不该去查防火墙。
"""
from __future__ import annotations

import os
import re
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))

from miniapp_check import _lan_ip, config_base_url as _shared_config_base_url  # noqa: E402

PORT = 8848
PROBE_PATH = "/api/customer/menu"


def _config_base_url() -> str:
    return _shared_config_base_url(ROOT / "miniapp" / "config.js") or "（读不到）"


def _section(title: str) -> None:
    print(f"\n[{title}]")


def _check_port(host: str = "127.0.0.1", port: int = PORT) -> bool:
    """TCP 三次握手能否完成。只判断「有没有人在听」，不判断 HTTP 对不对。"""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.6)
        return sock.connect_ex((host, port)) == 0


def _http(url: str) -> tuple[bool, str]:
    """绕过代理直连，返回 (是否 200, 描述)。"""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(url, timeout=3) as resp:
            return resp.status == 200, f"HTTP {resp.status} {resp.headers.get('Content-Type', '')}"
    except urllib.error.HTTPError as exc:
        return False, f"HTTP {exc.code}（服务在，但不是预期响应）"
    except Exception as exc:  # URLError / timeout / ConnectionRefused
        return False, f"{type(exc).__name__}: {exc}"


def auto_start_server(host: str = "127.0.0.1", port: int = PORT) -> bool:
    """`--fix`：8848 无监听时，新开一个**最小化控制台**把后端拉起来。

    之所以开新控制台而不是本进程内 serve：体检命令跑完就退出，服务必须
    挂在一个**不随本命令结束**的进程里；最小化窗口让「窗口关了=服务停」
    这件事依然肉眼可见（任务栏里能看到 Kitchen API 图标）。
    返回是否就绪（端口有监听）。
    """
    if _check_port(host, port):
        return True
    startupinfo = subprocess.STARTUPINFO()
    startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    startupinfo.wShowWindow = 6  # SW_MINIMIZE
    # CREATE_BREAKAWAY_FROM_JOB：某些执行环境（CI runner、嵌入终端）用 Job
    # Object 收割整棵进程树，不带这个标志的话，本命令一退出新拉起的服务就
    # 被连带杀掉——实测 PID 每次都换新。若环境不允许 breakaway 会抛
    # OSError，降级为普通启动（至少交互式 cmd / 双击场景不受影响）。
    flags = subprocess.CREATE_NEW_CONSOLE | subprocess.CREATE_BREAKAWAY_FROM_JOB
    try:
        subprocess.Popen(
            [sys.executable, str(ROOT / "tools" / "miniapp_check.py"), "--serve", "--lan"],
            cwd=str(ROOT),
            creationflags=flags,
            startupinfo=startupinfo,
        )
    except OSError:
        subprocess.Popen(
            [sys.executable, str(ROOT / "tools" / "miniapp_check.py"), "--serve", "--lan"],
            cwd=str(ROOT),
            creationflags=subprocess.CREATE_NEW_CONSOLE,
            startupinfo=startupinfo,
        )
    for _ in range(15):  # 最多等 ~6 秒
        time.sleep(0.4)
        if _check_port(host, port):
            return True
    return False


def main() -> int:
    fix = "--fix" in sys.argv
    print("顾客小程序网络体检" + ("（--fix：服务没起会自动拉起）" if fix else "（只读）"))
    base = _config_base_url()
    if "://" not in base:
        print(f"  [失败] 无法解析 miniapp/config.js 的 BASE_URL：{base}")
        return 1
    parsed = urlsplit(base)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    probe = f"{parsed.scheme}://{parsed.netloc}{PROBE_PATH}"
    lan = _lan_ip()
    loopback = host in ("127.0.0.1", "localhost", "::1")
    local_base = loopback or host == lan

    _section("0 当前配置")
    cfg_text = (ROOT / "miniapp" / "project.config.json").read_text(encoding="utf-8")
    appid_match = re.search(r'"appid"\s*:\s*"([^"]+)"', cfg_text)
    appid = appid_match.group(1) if appid_match else "（读不到）"
    print(f"  miniapp/config.js  BASE_URL = {base}")
    print(f"  小程序实际探针地址 = {probe}")
    print(f"  miniapp/project.config.json  appid = {appid}")
    print(f"  本机局域网 IP = {lan}")
    if loopback:
        print("  [失败] 当前是回环配置：模拟器可用，手机真机请求的是手机自身。")
        print(f"     → 真机请改为 http://{lan}:8848 或云端地址。")

    _section("1 小程序实际地址（唯一通过判据）")
    ok_actual, msg_actual = _http(probe)
    print(f"  {'[OK]' if ok_actual else '[失败]'} {msg_actual}")
    listening = _check_port(host, port)
    if local_base and not listening and fix:
        print("  → --fix：本地服务没起，自动拉起后端...")
        if auto_start_server(host, port):
            listening = True
            ok_actual, msg_actual = _http(probe)
            print(f"  {'[OK]' if ok_actual else '[失败]'} 拉起后复测：{msg_actual}")
        else:
            print("  [失败] 拉起后仍无法连接，看最小化窗口里的报错")

    _section("2 本地诊断（不替代实际地址核验）")
    if local_base:
        print(f"  {'[OK]' if listening else '[失败]'} {host}:{port} 端口监听")
    else:
        print("  [i] BASE_URL 是远程地址；本机 8848 是否监听与小程序访问无关。")
    ok_loop, msg_loop = _http(f"http://127.0.0.1:{PORT}{PROBE_PATH}")
    ok_lan, msg_lan = _http(f"http://{lan}:{PORT}{PROBE_PATH}")
    print(f"  回环诊断：{'[OK]' if ok_loop else '[失败]'} {msg_loop}")
    print(f"  局域网诊断：{'[OK]' if ok_lan else '[失败]'} {msg_lan}")

    _section("3 环境干扰")
    proxies = {k: v for k, v in os.environ.items()
               if k.lower() in ("http_proxy", "https_proxy", "all_proxy")}
    if proxies:
        for key, value in proxies.items():
            print(f"  [i] {key}={value}")
        print("  [i] curl 默认走代理会拿回 502 假象；验证请用 curl --noproxy '*' ...")
    else:
        print("  [OK] 未设置 HTTP(S)_PROXY")
    print("  [i] 手机端若超时，另查 Windows 防火墙与小程序服务器域名/调试模式设置")

    _section("结论")
    if ok_actual and not loopback:
        print(f"  [OK] 小程序实际 BASE_URL 可访问：{probe}")
        print("     真机仍需验证微信域名校验、调试模式与设备网络；脚本通过不等于真机通过。")
        return 0
    if loopback:
        print("  [失败] BASE_URL 指向回环地址，真机无法访问后端。")
        print(f"     修复：改为 http://{lan}:{port} 或云端地址后重新编译。")
        return 1
    if not listening and local_base:
        print("  [失败] 本地服务没有监听，后端没起（或窗口被关了）。")
        print("     修复：双击 tools/start_miniapp_server.bat 并保持窗口开着；")
        print("     或执行  python tools/miniapp_netcheck.py --fix")
        return 1
    print(f"  [失败] 小程序实际地址不可访问（{msg_actual}）。")
    print("     本机回环/局域网诊断不能覆盖此失败；请检查 BASE_URL、服务与网络。")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
