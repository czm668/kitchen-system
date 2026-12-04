# -*- coding: utf-8 -*-
"""P1-7：深色/浅色焦点环在**未模糊**状态下的 WCAG 对比度实测（契约 §9.2）。

为什么需要单独一个工具：
  之前报告里的 0.025 是 blur20 **之后**的亮度差，不能用来推断未模糊态的
  对比度——模糊会抹掉高频细节，把真实对比度压低两个数量级。
  契约 §9.2 要求「大文字/图形 ≥3:1」，焦点环属图形，必须在原图上量。

做法：
  1. 真键盘 Tab 让元素拿到 :focus-visible（脚本 focus() 不触发该伪类）
  2. 原图上按颜色定位焦点环带（沿元素四边向外扫描窄带）
  3. 取环带颜色，与相邻背景（环外侧）、元素自身填充（环内侧）分别算 WCAG 对比度
  4. 输出「最差配对」——契约判据看的是焦点环 vs 它所在的背景，不是 vs 元素填充

用法（cwd = 02_项目代码/kitchen，服务需在 8848）::

    python tools/focus_contrast.py --route kpi --theme dark \
        --out docs/ui-probe/focus-contrast-dark.json
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
from ui_shot import CDP, EDGE, _wait_cdp  # noqa: E402
from focus_audit import contrast_ratio, hx  # noqa: E402


def srgb_to_lin(c: float) -> float:
    c = c / 255.0
    return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4


def rel_luma(rgb) -> float:
    r, g, b = (srgb_to_lin(v) for v in rgb[:3])
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def measure_from_pixels(png_bytes: bytes, rect: dict, ring_rgb, tol: int = 46):
    """像素法：在**未模糊**的原图上定位焦点环带，取环带真实像素色与相邻像素色。

    几何（outline-width 2px + outline-offset 2px）：
        元素边界外 0..2px = offset 间隙（显示的是**底色**，不是元素填充）
        元素边界外 2..4px = 焦点环带
        元素边界外 4px+   = 底色

    WCAG §9.2 / 1.4.11 的「相邻颜色」是**紧贴环的那一圈像素**，即
    外侧的底色与内侧的 offset 间隙色。元素自身的填充色与环之间隔着
    2px 间隙，并不与环直接相邻，因此单列出来只作参考，不作判据。

    取值一律用**截图像素**而非 CSS 计算值：祖先链的 backgroundColor
    不代表焦点环外侧实际画的是什么（祖先有 padding 时环可能落在更外层画布上）。
    """
    import io
    from PIL import Image
    img = Image.open(io.BytesIO(png_bytes)).convert("RGB")
    px = img.load()
    x0, y0, w, h = rect["x"], rect["y"], rect["w"], rect["h"]
    midx = x0 + w // 2
    midy = y0 + h // 2

    def near(p):
        return (abs(p[0] - ring_rgb[0]) <= tol and abs(p[1] - ring_rgb[1]) <= tol
                and abs(p[2] - ring_rgb[2]) <= tol)

    ring_px, bg_px, gap_px = [], [], []

    # 上边：元素顶边向上 1..8px。边界外 0..2px = 间隙，2..4px = 环，4..8px = 外底
    for y in range(max(0, y0 - 8), y0):
        d = y0 - y  # 距离元素边界的像素数
        for x in range(max(0, midx - 25), min(img.width, midx + 25)):
            p = px[x, y]
            if near(p):
                ring_px.append(p)
            elif d <= 2:
                gap_px.append(p)      # offset 间隙：与环紧邻
            else:
                bg_px.append(p)
    # 下边
    for y in range(y0 + h, min(img.height, y0 + h + 8)):
        d = y - (y0 + h)
        for x in range(max(0, midx - 25), min(img.width, midx + 25)):
            p = px[x, y]
            if near(p):
                ring_px.append(p)
            elif d <= 2:
                gap_px.append(p)
            else:
                bg_px.append(p)
    # 左边
    for x in range(max(0, x0 - 8), x0):
        d = x0 - x
        for y in range(max(0, midy - 15), min(img.height, midy + 15)):
            p = px[x, y]
            if near(p):
                ring_px.append(p)
            elif d <= 2:
                gap_px.append(p)
            else:
                bg_px.append(p)

    if not ring_px:
        return None

    def median_rgb(pxs):
        srt = sorted(pxs, key=lambda c: (c[0] + c[1] + c[2]))
        return srt[len(srt) // 2]

    ring_c = median_rgb(ring_px)
    # 外侧底色：跳过紧邻环带的 1-2px 抗锯齿过渡
    bg_c = median_rgb(bg_px) if bg_px else (0, 0, 0)
    # 内侧相邻（offset 间隙）色
    gap_c = median_rgb(gap_px) if gap_px else bg_c
    return {
        "ring_color": hx(ring_c),
        "bg_color": hx(bg_c),
        "gap_color": hx(gap_c),
        "ring_pixels": len(ring_px),
        "bg_pixels": len(bg_px),
        "gap_pixels": len(gap_px),
        "contrast": round(contrast_ratio(ring_c, bg_c), 2),
        "contrast_gap": round(contrast_ratio(ring_c, gap_c), 2),
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="焦点环未模糊态对比度实测")
    ap.add_argument("--base", default="http://127.0.0.1:8848")
    ap.add_argument("--route", default="kpi")
    ap.add_argument("--theme", default="dark", choices=("light", "dark"))
    ap.add_argument("--width", type=int, default=375)
    ap.add_argument("--height", type=int, default=667)
    ap.add_argument("--tabs", type=int, default=12, help="Tab 次数（测前 N 个停靠点）")
    ap.add_argument("--cdp-port", type=int, default=9411)
    ap.add_argument("--out", default="")
    args = ap.parse_args()

    profile = ROOT / "var" / f"fc-profile-{args.cdp_port}"
    profile.mkdir(parents=True, exist_ok=True)
    proc = subprocess.Popen(
        [EDGE, "--headless=new", "--disable-gpu", "--no-first-run",
         "--no-default-browser-check", "--disable-sync",
         f"--remote-debugging-port={args.cdp_port}",
         f"--user-data-dir={profile}", "about:blank"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        cdp = CDP(_wait_cdp(args.cdp_port))
        try:
            cdp.call("Page.enable")
            cdp.call("Emulation.setDeviceMetricsOverride", {
                "width": args.width, "height": args.height,
                "deviceScaleFactor": 1, "mobile": args.width < 768})
            if args.width < 768:
                cdp.call("Emulation.setTouchEmulationEnabled", {
                    "enabled": True, "maxTouchPoints": 1})
            cdp.call("Page.navigate", {"url": args.base})
            time.sleep(1.2)
            login_js = (
                "fetch('/api/auth/login',{method:'POST',headers:{'Content-Type':'application/json'},"
                "body:JSON.stringify({username:'admin',password:'kitchen2026'})})"
                ".then(r=>r.json()).then(d=>{sessionStorage.setItem('kitchen.token',d.data.token);"
                "return d.data.token?'ok':'fail'})")
            r = cdp.call("Runtime.evaluate", {"expression": login_js,
                          "awaitPromise": True, "returnByValue": True})
            if (r.get("result") or {}).get("value") != "ok":
                print("[FAIL] 登录失败")
                return 1
            cdp.call("Page.navigate", {
                "url": f"{args.base}/?autologin&theme={args.theme}#/{args.route}"})
            time.sleep(3.0)

            # 取焦点环的计算色 + 相邻背景的计算色（都在原图、未模糊的 CSS 值上量）
            js = r"""
            (() => {
              const e = document.activeElement;
              if (!e) return null;
              const s = getComputedStyle(e);
              const r = e.getBoundingClientRect();
              const cx = Math.round(r.x + r.width/2), cy = Math.round(r.y + r.height/2);
              // 环外侧背景：元素上方 12px 处（环在 offset 2 + width 2 = 落在 -4..-2）
              // 背景色改由 Python 端**截图像素法**测（真实渲染像素），
              // CSS 祖先链的背景色不代表焦点环外侧实际画的是什么
              // （祖先有 padding 时环外侧可能落在更外层的画布上）。
              const bgColor = null;
              const fgColor = s.outlineColor;
              // 元素自身填充
              const fillColor = s.backgroundColor;
              // 环宽
              const ow = parseFloat(s.outlineWidth) || 0;
              const oo = parseFloat(s.outlineOffset) || 0;
              return {
                tag: e.tagName.toLowerCase(), cls: String(e.className||'').slice(0,40),
                text: (e.textContent||'').trim().slice(0,20),
                focusVisible: e.matches(':focus-visible'),
                outline: s.outlineStyle + ' ' + s.outlineWidth + ' offset ' + s.outlineOffset,
                fgColor, bgColor, fillColor,
                outlineWidth: ow, outlineOffset: oo,
                rect: {x:Math.round(r.x), y:Math.round(r.y), w:Math.round(r.width), h:Math.round(r.height)},
              };
            })()
            """
            results = []
            shots = []
            for i in range(args.tabs):
                cdp.call("Input.dispatchKeyEvent", {
                    "type": "rawKeyDown", "key": "Tab", "code": "Tab",
                    "windowsVirtualKeyCode": 9, "nativeVirtualKeyCode": 9})
                cdp.call("Input.dispatchKeyEvent", {
                    "type": "keyUp", "key": "Tab", "code": "Tab",
                    "windowsVirtualKeyCode": 9})
                time.sleep(0.08)
                r = cdp.call("Runtime.evaluate", {"expression": js, "returnByValue": True})
                v = (r.get("result") or {}).get("value")
                if not v:
                    break
                v["tabIndex"] = i + 1
                results.append(v)
                shot = cdp.call("Page.captureScreenshot", {"format": "png"})
                import base64 as _b64
                shots.append(_b64.b64decode(shot["data"]))

            def parse_rgb(c):
                if not c:
                    return None
                nums = [float(x) for x in c.replace("rgba(", "").replace("rgb(", "")
                        .replace(")", "").split(",")[:3]]
                return tuple(nums) if len(nums) == 3 else None

            out_rows = []
            worst = None
            for idx, v in enumerate(results):
                if not v["focusVisible"]:
                    continue
                fg = parse_rgb(v["fgColor"])
                fill = parse_rgb(v["fillColor"])
                if fg is None:
                    continue
                pm = measure_from_pixels(shots[idx], v["rect"], fg) if idx < len(shots) else None
                if not pm:
                    continue
                c_bg = pm["contrast"]
                c_gap = pm["contrast_gap"]
                c_fill = round(contrast_ratio(fg, fill), 2) if fill else None
                row = {
                    "tabIndex": v["tabIndex"], "tag": v["tag"], "cls": v["cls"],
                    "text": v["text"], "outline": v["outline"],
                    "ring_color": pm["ring_color"], "bg_color": pm["bg_color"],
                    "gap_color": pm["gap_color"],
                    "fill_color": hx(fill) if fill else None,
                    "contrast_ring_vs_bg": c_bg,
                    "contrast_ring_vs_gap": c_gap,
                    "contrast_ring_vs_fill": c_fill,
                    "adjacent_worst": min(c_bg, c_gap),
                    "method": "截图像素法（未模糊）；相邻色=环外侧底色与环内侧 offset 间隙",
                    "ring_pixels": pm["ring_pixels"],
                    "gap_pixels": pm["gap_pixels"],
                }
                out_rows.append(row)
                # 判据：焦点环与**相邻颜色**（外侧底色 / 内侧间隙）均需 ≥3:1
                if worst is None or row["adjacent_worst"] < worst["adjacent_worst"]:
                    worst = row

            print(f"=== {args.route} / {args.theme} 焦点环对比度（未模糊，契约 §9.2 图形 ≥3:1）===")
            for row in out_rows:
                flag = "OK " if row["adjacent_worst"] >= 3.0 else "!! "
                print(f"  {flag}tab#{row['tabIndex']:<3} {row['tag']:<9} {row['cls'][:26]:<28} "
                      f"环={row['ring_color']} 外底={row['bg_color']} 间隙={row['gap_color']} "
                      f"相邻最差={row['adjacent_worst']}:1 (外底 {row['contrast_ring_vs_bg']}:1 / "
                      f"间隙 {row['contrast_ring_vs_gap']}:1 / 填充 {row['contrast_ring_vs_fill']}:1 参考)")
            if worst:
                print(f"\n  最差配对 = {worst['adjacent_worst']}:1 "
                      f"(tab#{worst['tabIndex']} <{worst['tag']} class={worst['cls']}>)")
                print(f"  判定: {'通过（≥3:1）' if worst['adjacent_worst'] >= 3.0 else '不通过 —— 需调 --focus-ring-color'}")
            if args.out:
                p = ROOT / args.out
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(json.dumps(
                    {"route": args.route, "theme": args.theme,
                     "criterion": "WCAG §9.2 图形 ≥3:1",
                     "worst": worst, "rows": out_rows},
                    ensure_ascii=False, indent=2), encoding="utf-8")
                print(f"[saved] {p}", file=sys.stderr)
            return 0
        finally:
            cdp.close()
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()


if __name__ == "__main__":
    raise SystemExit(main())
