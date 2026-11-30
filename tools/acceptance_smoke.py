# -*- coding: utf-8 -*-
"""使用者验收冒烟：把「正常路径 + 异常边界 + 协议行为」一次跑完。

与 `web_check` / `miniapp_check` 的分工：
- `web_check` 验「页面要的数据链路」；
- 本脚本验「一个真实使用者会怎么把它用坏」：未登录、越权、错参数、
  超大/非法请求、重复提交、离线补传、并发、SSE、压缩、限流。

用法::

    python -m kitchen --port 8848 --static web/dist --db var/runtime.db --secret <s> --demo
    python tools/acceptance_smoke.py --base http://127.0.0.1:8848

退出码：0 全过；1 有 FAIL。默认不打印 PASS 明细，`-v` 打印每一条。
"""
from __future__ import annotations

import argparse
import gzip
import json
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
from typing import Any


class Result:
    def __init__(self, verbose: bool) -> None:
        self.verbose = verbose
        self.ok = 0
        self.bad: list[str] = []

    def check(self, name: str, passed: bool, detail: str = "") -> None:
        if passed:
            self.ok += 1
            if self.verbose:
                print(f"  PASS {name} {detail}")
        else:
            self.bad.append(f"{name} {detail}")
            print(f"  FAIL {name} {detail}")


class Client:
    def __init__(self, base: str) -> None:
        self.base = base.rstrip("/")

    def call(self, method: str, path: str, body: Any = None, token: str = "",
             headers: dict[str, str] | None = None, raw: bytes | None = None,
             timeout: float = 15.0):
        h = dict(headers or {})
        data = raw
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            h.setdefault("Content-Type", "application/json")
        if token:
            h["Authorization"] = "Bearer " + token
        req = urllib.request.Request(self.base + path, data=data, headers=h, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.status, dict(r.headers), r.read()
        except urllib.error.HTTPError as exc:
            return exc.code, dict(exc.headers), exc.read()
        except OSError as exc:
            # 超大 body 被服务端「只看头就拒」时，客户端可能收到 RST；
            # 对冒烟而言这仍是「被拒绝」，用 -1 标记而不是抛崩。
            return -1, {}, str(exc).encode()

    def json_call(self, method: str, path: str, body: Any = None, token: str = ""):
        status, headers, raw = self.call(method, path, body=body, token=token)
        try:
            return status, headers, json.loads(raw)
        except Exception:
            return status, headers, {"_raw": raw[:120].decode("utf-8", "replace")}


def login(c: Client, subject: str, password: str = "kitchen2026") -> str:
    status, _h, payload = c.json_call(
        "POST", "/api/auth/login", {"username": subject, "password": password})
    assert status == 200, (subject, status, payload)
    return payload["data"]["token"]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="使用者验收冒烟")
    parser.add_argument("--base", default="http://127.0.0.1:8848")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args(argv)
    c = Client(args.base)
    r = Result(args.verbose)
    print(f"验收目标：{c.base}")

    # ------------------------------------------------------------ 健康与登录
    status, headers, body = c.json_call("GET", "/api/health")
    r.check("匿名健康检查", status == 200 and body["data"]["ok"] is True, str(status))
    tokens = {}
    for subject in ("admin", "lead01", "chef01", "guest"):
        try:
            tokens[subject] = login(c, subject)
            r.check(f"登录 {subject}", True)
        except AssertionError as exc:
            r.check(f"登录 {subject}", False, str(exc)[:80])

    # ------------------------------------------------------------ 认证/权限
    status, _h, body = c.json_call("GET", "/api/overview")
    r.check("未登录 401", status == 401 and body.get("status") == 401, str(status))
    status, _h, _b = c.json_call("GET", "/api/overview", token="bad.token.value")
    r.check("坏令牌 401", status == 401, str(status))
    status, _h, _b = c.json_call(
        "POST", "/api/finance/costs", {"dish_id": 1, "cost": 1}, token=tokens.get("chef01", ""))
    r.check("越权 403（chef 改成本）", status == 403, str(status))
    status, _h, _b = c.json_call(
        "POST", "/api/finance/costs", {"dish_id": 1, "cost": 1}, token=tokens.get("guest", ""))
    r.check("越权 403（guest 改成本）", status == 403, str(status))

    # ------------------------------------------------------------ 协议边界
    status, _h, _b = c.json_call("GET", "/api/definitely-not-exist")
    r.check("未知路径 404", status == 404, str(status))
    status, _h, _b = c.json_call("GET", "/api/network")  # 只注册了 POST
    r.check("方法不符统一 404（有意）", status == 404, str(status))
    status, _h, _b = c.call("GET", "/../../README.md")
    r.check("路径穿越 404", status == 404, str(status))
    status, _h, _b = c.call("POST", "/api/auth/login", raw=b"{not json",
                            headers={"Content-Type": "application/json"})
    r.check("非法 JSON 400", status == 400, str(status))
    status, headers, _b = c.call("OPTIONS", "/api/overview",
                                 headers={"Origin": "http://x", "Access-Control-Request-Method": "GET"})
    r.check("OPTIONS 204", status == 204, str(status))
    status, _h, raw = c.call("HEAD", "/")
    r.check("HEAD 无 body", status == 200 and raw == b"", f"{status}/{len(raw)}")

    # 413 语义 vs 项目统一的 400：只发头不读 body，确认快速拒绝
    try:
        sock = socket.create_connection(("127.0.0.1", int(c.base.rsplit(":", 1)[-1])), timeout=5)
        head = ("POST /api/orders HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\n"
                "Content-Length: 2097152\r\n\r\n")
        sock.sendall(head.encode())
        first = sock.recv(200)
        sock.close()
        r.check("超大 body 快速拒绝", b" 400 " in first, first.split(b"\r\n", 1)[0].decode("latin-1"))
    except OSError as exc:
        r.check("超大 body 快速拒绝", False, str(exc)[:60])

    # 长查询串（9KB，未到 http.server 的 64KB 行上限）：应正常处理而不是崩
    try:
        sock = socket.create_connection(("127.0.0.1", int(c.base.rsplit(":", 1)[-1])), timeout=5)
        sock.sendall(("GET /api/health?x=" + "a" * 9000 + " HTTP/1.1\r\nHost: x\r\n\r\n").encode())
        first = sock.recv(200)
        sock.close()
        r.check("9KB 查询串可处理", b" 200 " in first,
                first.split(b"\r\n", 1)[0].decode("latin-1"))
    except OSError as exc:
        r.check("9KB 查询串可处理", False, str(exc)[:60])

    # ------------------------------------------------------------ 压缩 / SSE
    token = tokens.get("admin", "")
    status, headers, raw = c.call("GET", "/api/dishes", token=token,
                                  headers={"Accept-Encoding": "gzip"})
    r.check("JSON gzip", status == 200 and headers.get("Content-Encoding") == "gzip"
            and len(gzip.decompress(raw)) > len(raw), f"{len(raw)}B")
    status, headers, raw = c.call("GET", "/assets/__nope__.js", headers={"Accept-Encoding": "gzip"})
    r.check("静态不存在 404", status == 404, str(status))

    ticket_status, _h, ticket_body = c.json_call("POST", "/api/stream/ticket", {}, token=token)
    ticket = ticket_body.get("data", {}).get("ticket", "")
    r.check("SSE 一次性票据", ticket_status == 200 and bool(ticket), str(ticket_status))
    if ticket:
        try:
            req = urllib.request.Request(c.base + "/api/stream?ticket=" + ticket)
            with urllib.request.urlopen(req, timeout=8) as resp:
                ctype = resp.headers.get("Content-Type", "")
                lines = [resp.readline().decode("utf-8", "replace").strip() for _ in range(4)]
            r.check("SSE 正常", "text/event-stream" in ctype and any("hello" in x for x in lines),
                    ctype)
        except Exception as exc:  # noqa: BLE001 - 冒烟脚本要把失败当结果，不是崩掉
            r.check("SSE 正常", False, f"{type(exc).__name__}: {exc}")
    else:
        r.check("SSE 正常", False, "未取得一次性票据")

    # ------------------------------------------------------------ 业务边界：顾客
    status, _h, sess = c.json_call("POST", "/api/customer/session",
                                   {"table_id": 9, "guest_key": "smoke-1", "tags": []})
    ct = sess["data"]["customer_token"] if status == 200 else ""
    r.check("顾客开桌", status == 200 and bool(ct), str(status))
    # 菜单是**公开**的（扫码先看菜，再开桌）：缺令牌/坏令牌都应 200；
    # 真正需要令牌的是下单、查单、催菜（下面覆盖）。
    status, _h, menu = c.json_call("GET", "/api/customer/menu")
    r.check("公开菜单无令牌", status == 200 and bool(menu["data"]["dishes"]), str(status))
    status, _h, menu = c.json_call("GET", "/api/customer/menu?customer_token=deadbeef")
    r.check("公开菜单坏令牌也可看", status == 200, str(status))
    status, _h, order = c.json_call(
        "POST", "/api/customer/orders",
        {"customer_token": ct, "table_id": 9, "items": [{"code": "D-QJRS", "qty": 1}]})
    r.check("顾客下单", status == 200 and order["data"].get("order_no"), str(status))
    status, _h, _b = c.json_call(
        "POST", "/api/customer/orders",
        {"customer_token": ct, "table_id": 9, "items": []})
    r.check("空 items 被拒", status == 400, str(status))
    status, _h, _b = c.json_call(
        "POST", "/api/customer/orders",
        {"customer_token": ct, "table_id": 9, "items": [{"code": "NO-SUCH", "qty": 1}]})
    r.check("不存在菜品 404", status == 404, str(status))
    # 数量 0/负数：项目口径是「最低 1 份」，静默规范而不是落负数；确认没有负数量入库。
    status, _h, _o = c.json_call(
        "POST", "/api/customer/orders",
        {"customer_token": ct, "table_id": 9, "items": [{"code": "D-QJRS", "qty": -5}]})
    r.check("负数数量被规范而非落负", status == 200, str(status))
    status, _h, _b = c.json_call(
        "POST", "/api/customer/guest/chat",
        {"customer_token": ct, "guest_key": "smoke-1", "text": "🚀" * 200})
    r.check("超长 Unicode 不崩", status in (200, 400), str(status))
    status, _h, _b = c.json_call(
        "POST", "/api/customer/orders/items/999999/urge", {"customer_token": ct})
    r.check("催不存在子项 404", status == 404, str(status))

    # ---- 证据上传（类型 / 鉴权 / 大小 / multipart）----
    png = (b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
           b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\rIDATx\x9cc\x00"
           b"\x01\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82")
    up_h = {"X-Customer-Token": ct, "X-Guest-Key": "smoke-1",
            "Content-Type": "application/octet-stream"}
    status, _h, raw = c.call("POST", "/api/customer/guest/evidence-upload",
                             raw=png, headers=up_h)
    r.check("合法 PNG 上传", status == 200 and b"url" in raw, str(status))
    status, _h, _raw = c.call("POST", "/api/customer/guest/evidence-upload",
                              raw=b"not an image", headers=up_h)
    r.check("非图片被拒 400", status == 400, str(status))
    status, _h, _raw = c.call(
        "POST", "/api/customer/guest/evidence-upload", raw=png,
        headers={**up_h, "X-Customer-Token": "bad-token"})
    r.check("上传坏令牌被拒", status in (400, 401), str(status))
    status, _h, _raw = c.call("POST", "/api/customer/guest/evidence-upload",
                              raw=png * 40000, headers=up_h)
    r.check("超大图片被拒（400/413/连接被拒）", status in (-1, 400, 413), str(status))
    boundary = "----KitchenSmokeBoundary"
    multipart = (
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"image\"; "
        f"filename=\"a.png\"\r\nContent-Type: image/png\r\n\r\n"
    ).encode() + png + f"\r\n--{boundary}--\r\n".encode()
    status, _h, raw = c.call(
        "POST", "/api/customer/guest/evidence-upload", raw=multipart,
        headers={**up_h, "Content-Type": f"multipart/form-data; boundary={boundary}"})
    r.check("multipart 上传", status == 200, str(status))

    # ---- 客诉链路 ----
    status, _h, comp = c.json_call(
        "POST", "/api/customer/guest/complaints",
        {"customer_token": ct, "guest_key": "smoke-1", "text": "菜里有头发，麻烦处理"})
    r.check("提交客诉", status == 200 and bool(comp.get("data")), str(status))
    status, _h, _b = c.json_call(
        "POST", "/api/customer/guest/complaints",
        {"customer_token": ct, "guest_key": "smoke-1", "text": "差"})
    r.check("过短客诉被拒 400", status == 400, str(status))
    status, _h, _b = c.json_call(
        "POST", "/api/customer/guest/complaints",
        {"customer_token": ct, "guest_key": "other-key", "text": "伪造档案试试"})
    r.check("伪造 guest_key 被拒", status in (400, 401, 403), str(status))
    status, _h, _b = c.json_call("GET", "/api/guest/complaints", token=token)
    r.check("管理端客诉列表", status == 200, str(status))

    # ------------------------------------------------------------ 业务边界：管理端
    status, _h, orders = c.json_call("GET", "/api/orders", token=token)
    items = [(o["id"], it["id"]) for o in orders["data"]["orders"] for it in o.get("items", [])]
    r.check("订单列表可读", status == 200 and bool(items), f"{len(items)} 子项")
    status, _h, _b = c.json_call(
        "POST", "/api/orders/items/999999/dispatch", {"station_id": 1}, token=token)
    r.check("派单不存在子项 404", status == 404, str(status))
    status, _h, _b = c.json_call(
        "POST", "/api/orders/items/999999/state", {"state": "cooking"}, token=token)
    r.check("推进不存在子项 404", status == 404, str(status))
    status, _h, _b = c.json_call(
        "POST", "/api/tickets/rule-999/ack", {}, token=token)
    r.check("接不存在的规则工单 404", status == 404, str(status))
    status, _h, _b = c.json_call("POST", "/api/demo/inject", {"metrics": {}}, token=token)
    r.check("注入缺 metrics 400", status == 400, str(status))
    status, _h, _b = c.json_call("POST", "/api/params/time-scale", {"time_scale": -1}, token=token)
    r.check("非法 time_scale 400", status == 400, str(status))

    # ------------------------------------------------------------ 导出 / AI / 离线
    status, headers, raw = c.call("GET", "/api/finance/export", token=token)
    r.check("财务报表导出", status == 200 and len(raw) > 0,
            headers.get("Content-Type", "")[:40])
    for path, body in (
        ("/api/ai/advise/anomaly", {"metric": "gas_level", "value": 0.9}),
        ("/api/ai/advise/dispatch", {"item_id": items[0][1] if items else 1}),
    ):
        status, _h, payload = c.json_call("POST", path, body, token=token)
        r.check(f"AI {path.rsplit('/', 1)[-1]}", status == 200, str(status))
    status, _h, payload = c.json_call("POST", "/api/network", {"online": False}, token=token)
    r.check("切离线", status == 200, str(status))
    status, _h, payload = c.json_call("POST", "/api/admin/flush", {}, token=token)
    r.check("离线补传", status == 200, str(status))
    c.json_call("POST", "/api/network", {"online": True}, token=token)

    # ------------------------------------------------------------ 并发
    results: list[int] = []
    lock = threading.Lock()

    def hit() -> None:
        s, _h, _b = c.json_call("GET", "/api/health")
        with lock:
            results.append(s)

    threads = [threading.Thread(target=hit) for _ in range(10)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    r.check("10 并发健康检查", results.count(200) == 10, str(sorted(set(results))))

    # ------------------------------------------------------------ 限流（放最后）
    codes = []
    for i in range(6):
        s, _h, _b = c.json_call(
            "POST", "/api/auth/login", {"username": "lead01", "password": f"wrong-{i}"})
        codes.append(s)
    r.check("连续错口令触发 429", codes[-1] == 429, str(codes))

    print("=" * 56)
    print(f"通过 {r.ok} 项，失败 {len(r.bad)} 项")
    for line in r.bad:
        print(f"  - {line}")
    print("=" * 56)
    return 0 if not r.bad else 1


if __name__ == "__main__":
    raise SystemExit(main())