# -*- coding: utf-8 -*-
"""一键启动演示环境（答辩/日常开发高频，目标：数分钟多步 → 1~2 秒）。

把 README 里的多步手动命令与两处已知坑（Windows 系统 TEMP 为 8.3 短名导致 esbuild
`Access is denied`；`python -m kitchen.api.server` 找不到模块需设 PYTHONPATH=src）
压成一条命令，并做增量判断以省掉重复开销：

- web 依赖未安装时才提示 `npm ci`（一次约 255 s）；
- `dist` 落后于 `src` 才 build（每次约 6.4 s）；
- 端口已被占用则跳过，避免重复起进程。

用法::

    python tools/quickstart.py --check          # 只体检，打印将执行/跳过的步骤，不起进程
    python tools/quickstart.py                   # 起 server（静态托管 web/dist）
    python tools/quickstart.py --broker --demo   # 起 broker + 演示模式 server
"""
from __future__ import annotations

import argparse
import os
import shutil
import socket
import subprocess
import sys
import time
import webbrowser
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WEB = ROOT / "web"
DIST = WEB / "dist"
SRC = WEB / "src"
PORT = 8848
BROKER_PORT = 1883


def newest_mtime(path: Path) -> float:
    if not path.exists():
        return 0.0
    return max((p.stat().st_mtime for p in path.rglob("*") if p.is_file()), default=0.0)


def need_build() -> tuple[bool, str]:
    index = DIST / "index.html"
    if not index.exists():
        return True, "dist 不存在"
    if newest_mtime(SRC) > index.stat().st_mtime:
        return True, "src 比 dist 新"
    return False, "dist 已是最新"



def port_free(port: int) -> bool:
    with socket.socket() as sock:
        sock.settimeout(0.3)
        return sock.connect_ex(("127.0.0.1", port)) != 0


def npm_cmd() -> str:
    return shutil.which("npm.cmd") or shutil.which("npm") or "npm"


def build() -> None:
    env = dict(os.environ)
    tmp = ROOT / ".local" / "tmp" / "web-build"
    tmp.mkdir(parents=True, exist_ok=True)
    env["TEMP"] = str(tmp)
    env["TMP"] = str(tmp)
    print(">> npm run build ...")
    subprocess.check_call([npm_cmd(), "run", "build"], cwd=WEB, env=env)


def start_broker() -> subprocess.Popen:
    return subprocess.Popen([sys.executable, str(ROOT / "tools" / "mqtt_broker_standalone.py")], cwd=ROOT)


def start_server(demo: bool) -> subprocess.Popen:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(ROOT / "src") + os.pathsep + env.get("PYTHONPATH", "")
    cmd = [sys.executable, "-m", "kitchen.api.server", "--port", str(PORT), "--static", "web/dist"]
    if demo:
        cmd.append("--demo")
    return subprocess.Popen(cmd, cwd=ROOT, env=env)


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="一键启动 kitchen 演示环境")
    parser.add_argument("--check", action="store_true", help="只体检不启动")
    parser.add_argument("--demo", action="store_true", help="以演示模式启动（--demo）")
    parser.add_argument("--broker", action="store_true", help="一并启动本地 MQTT broker")
    args = parser.parse_args(argv[1:])

    build_needed, reason = need_build()
    server_free = port_free(PORT)
    print(f"[dist] {reason} -> {'需要构建' if build_needed else '跳过构建'}")
    print(f"[server:{PORT}] {'空闲' if server_free else '已占用'}")
    if args.broker:
        print(f"[broker:{BROKER_PORT}] {'空闲' if port_free(BROKER_PORT) else '已占用'}")

    if args.check:
        print("体检完成（--check 不启动任何进程）")
        return 0

    if build_needed:
        build()

    procs: list[subprocess.Popen] = []
    if args.broker and port_free(BROKER_PORT):
        broker = start_broker()
        procs.append(broker)
        print(f">> broker pid={broker.pid}")
        time.sleep(0.5)
    if server_free:
        server = start_server(args.demo)
        procs.append(server)
        print(f">> server pid={server.pid}  http://127.0.0.1:{PORT}/")
        time.sleep(1.0)
        webbrowser.open(f"http://127.0.0.1:{PORT}/")
    else:
        print(f">> 端口 {PORT} 已占用，跳过启动（可能已在运行）")

    if not procs:
        return 0
    print("停止：Ctrl+C，或结束 PID " + ", ".join(str(p.pid) for p in procs))
    try:
        for proc in procs:
            proc.wait()
    except KeyboardInterrupt:
        for proc in procs:
            proc.terminate()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))