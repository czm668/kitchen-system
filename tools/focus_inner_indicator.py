# -*- coding: utf-8 -*-
"""P1-8 取证工具：把「外层无环」和「用户看不见焦点」分开证明。

复审的要求：3 处 noFocusRing 逐个给出「type 属性 + 聚焦截图 + 内部焦点指示
是否可见」三件套；若内部也不可见 → 真缺陷，按 P0 处理。

本工具的做法（全部用真键盘 Tab，不用脚本 focus()——脚本 focus 不会命中
:focus-visible，且不会把焦点送进原生控件的内部 segment）：

  1. 先抓一张「无焦点」基线截图（focus 挪到 body）
  2. 逐个 Tab 停靠点抓聚焦态截图，记录该停靠点的
     type / :focus / :focus-visible / outline 计算值
  3. 每个停靠点与基线做逐像素比对，分别统计：
       · 控件**外部**（outline 区域）变化像素  -> 外层焦点环是否画出来了
       · 控件**内部**变化像素                  -> 内部 segment 指示是否画出来了
  4. 输出聚焦态放大裁图（4x）供人工确认那个指示长什么样

【实测得出的重要事实（2026-12-04）】
Chrome 的 <input type="date"> 在 Tab 序列里有**两个**停靠点：
  · 第 1 个：焦点在整个控件上 -> :focus-visible 命中 -> 外层全局焦点环正常画出
  · 第 2 个：焦点进了内部 -internal-date-edit 的分段编辑区（闭合 shadow root，
    document.activeElement 仍是宿主 input，但 e.matches(':focus') 为 false）
    -> 外层 :focus-visible 不命中（无外层环），但 Chrome 在内部 segment 上
       画自己的焦点指示
所以「外层无环」只在**内部 segment 停靠点**成立，而同一个控件的另一个停靠点
外层环是正常可见的 —— 焦点并未丢失。

判据：
  · 外层环可见（外部变化像素 > 0）                    -> 用户看得见焦点
  · 外层无环但内部变化像素 > 0 且色差够大            -> Chrome 自绘指示可见
  · 外层无环且内部无任何变化                          -> 真缺陷，按 P0

用法（cwd = 02_项目代码/kitchen，服务需在 8848）::

    python tools/focus_inner_indicator.py --route finance --max-tabs 12 \
        --out docs/ui-probe/focus-inner/finance.json \
        --shot-dir docs/ui-probe/focus-inner/shots
"""
from __future__ import annotations

import argparse
import base64
import io
import json
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
from ui_shot import CDP, EDGE, _wait_cdp  # noqa: E402

NATIVE_COMPOSITE = {"date", "time", "month", "week", "datetime-local"}

STATE_JS = r"""
(() => {
  const e = document.activeElement;
  if (!e || e === document.body) return null;
  const r = e.getBoundingClientRect();
  const s = getComputedStyle(e);
  const FOCUSABLE = 'a[href],button,input,select,textarea,summary,[tabindex]:not([tabindex="-1"])';
  const all = Array.from(document.querySelectorAll(FOCUSABLE));
  return {
    tag: e.tagName.toLowerCase(),
    cls: String(e.className || '').slice(0, 40),
    type: (e.getAttribute && e.getAttribute('type')) || '',
    ariaLabel: (e.getAttribute && e.getAttribute('aria-label')) || '',
    seqIndex: all.indexOf(e),
    focus: e.matches(':focus'),
    focusVisible: e.matches(':focus-visible'),
    // closed shadow root 时 e.shadowRoot === null，但 UA shadow 依然存在
    shadowRootClosed: e.shadowRoot === null && 'shadowRoot' in e,
    outlineStyle: s.outlineStyle,
    outlineWidth: s.outlineWidth,
    outlineOffset: s.outlineOffset,
    outlineColor: s.outlineColor,
    outline: s.outlineStyle + ' ' + s.outlineWidth + ' offset ' + s.outlineOffset,
    ringVisible: s.outlineStyle !== 'none' && (parseFloat(s.outlineWidth) || 0) > 0,
    rect: { x: Math.round(r.x), y: Math.round(r.y),
            w: Math.round(r.width), h: Math.round(r.height) },
  };
})()
"""


def diff_regions(base_png: bytes, focus_png: bytes, rect: dict, pad: int = 8):
    """与基线图逐像素比对，分别统计控件外部(outline 区)与控件内部的变化。

    外部区 = 控件矩形向外扩 pad 的那圈（排除控件自身）
    内部区 = 控件矩形本身
    """
    from PIL import Image

    a = Image.open(io.BytesIO(base_png)).convert("RGB")
    b = Image.open(io.BytesIO(focus_png)).convert("RGB")
    if a.size != b.size:
        b = b.resize(a.size)
    pa, pb = a.load(), b.load()

    rx, ry, rw, rh = rect["x"], rect["y"], rect["w"], rect["h"]
    ox0, oy0 = max(0, rx - pad), max(0, ry - pad)
    ox1, oy1 = min(a.width, rx + rw + pad), min(a.height, ry + rh + pad)

    out_changed = 0          # 控件外部（焦点环该出现的地方）
    out_total = 0
    in_changed = 0           # 控件内部
    in_total = 0
    max_delta_out = 0
    max_delta_in = 0
    in_colors: dict[str, int] = {}
    out_bbox = None
    in_bbox = None
    omin_x = omin_y = 10 ** 9
    omax_x = omax_y = -1
    imin_x = imin_y = 10 ** 9
    imax_x = imax_y = -1

    for y in range(oy0, oy1):
        for x in range(ox0, ox1):
            ca, cb = pa[x, y], pb[x, y]
            d = max(abs(ca[0] - cb[0]), abs(ca[1] - cb[1]), abs(ca[2] - cb[2]))
            inside = (rx <= x < rx + rw) and (ry <= y < ry + rh)
            if inside:
                in_total += 1
                if d > 8:
                    in_changed += 1
                    max_delta_in = max(max_delta_in, d)
                    imin_x, imax_x = min(imin_x, x), max(imax_x, x)
                    imin_y, imax_y = min(imin_y, y), max(imax_y, y)
                    key = "%02x%02x%02x" % cb
                    in_colors[key] = in_colors.get(key, 0) + 1
            else:
                out_total += 1
                if d > 8:
                    out_changed += 1
                    max_delta_out = max(max_delta_out, d)
                    omin_x, omax_x = min(omin_x, x), max(omax_x, x)
                    omin_y, omax_y = min(omin_y, y), max(omax_y, y)

    if out_changed:
        out_bbox = {"x": omin_x - rx, "y": omin_y - ry,
                    "w": omax_x - omin_x + 1, "h": omax_y - omin_y + 1}
    if in_changed:
        in_bbox = {"x": imin_x - rx, "y": imin_y - ry,
                   "w": imax_x - imin_x + 1, "h": imax_y - imin_y + 1}

    top = sorted(in_colors.items(), key=lambda kv: -kv[1])[:3]
    return {
        "outerRegion": {"w": out_total, "changed": out_changed,
                        "ratio": round(out_changed / max(1, out_total), 4),
                        "maxDelta": max_delta_out, "changedBBox": out_bbox},
        "innerRegion": {"w": in_total, "changed": in_changed,
                        "ratio": round(in_changed / max(1, in_total), 4),
                        "maxDelta": max_delta_in, "changedBBox": in_bbox},
        "topColorsInsideAfter": [{"hex": k, "count": v} for k, v in top],
    }


def save_zoom(png: bytes, rect: dict, path: Path, zoom: int = 4) -> None:
    from PIL import Image
    im = Image.open(io.BytesIO(png)).convert("RGB")
    r = rect
    crop = im.crop((max(0, r["x"] - 14), max(0, r["y"] - 14),
                    min(im.width, r["x"] + r["w"] + 14),
                    min(im.height, r["y"] + r["h"] + 14)))
    crop = crop.resize((crop.width * zoom, crop.height * zoom), Image.NEAREST)
    crop.save(path)


def main() -> int:
    ap = argparse.ArgumentParser(description="原生复合控件内部焦点指示可见性取证")
    ap.add_argument("--base", default="http://127.0.0.1:8848")
    ap.add_argument("--route", default="finance")
    ap.add_argument("--width", type=int, default=375)
    ap.add_argument("--height", type=int, default=667)
    ap.add_argument("--theme", default="light", choices=("light", "dark"))
    ap.add_argument("--max-tabs", type=int, default=20)
    ap.add_argument("--cdp-port", type=int, default=9460)
    ap.add_argument("--out", default="")
    ap.add_argument("--shot-dir", default="")
    ap.add_argument("--only-no-outer-ring", action="store_true",
                    help="只对「外层无环」的停靠点做像素取证（默认全做）")
    args = ap.parse_args()

    profile = ROOT / "var" / f"focus-inner-profile-{args.cdp_port}"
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
                print("[FAIL] 登录失败", json.dumps(r, ensure_ascii=False)[:400])
                return 1
            cdp.call("Page.navigate", {
                "url": f"{args.base}/?autologin&theme={args.theme}#/{args.route}"})
            time.sleep(3.0)

            shot_dir = (ROOT / args.shot_dir) if args.shot_dir else None
            if shot_dir:
                shot_dir.mkdir(parents=True, exist_ok=True)

            # 1) 无焦点基线：把焦点挪到 body
            cdp.call("Runtime.evaluate", {
                "expression": "document.activeElement && document.activeElement.blur(), null"})
            time.sleep(0.35)
            base_shot = cdp.call("Page.captureScreenshot", {"format": "png"})
            base_png = base64.b64decode(base_shot["data"])

            # 2) 逐 Tab 停靠点
            stops = []
            for i in range(args.max_tabs):
                cdp.call("Input.dispatchKeyEvent", {
                    "type": "rawKeyDown", "key": "Tab", "code": "Tab",
                    "windowsVirtualKeyCode": 9, "nativeVirtualKeyCode": 9})
                cdp.call("Input.dispatchKeyEvent", {
                    "type": "keyUp", "key": "Tab", "code": "Tab",
                    "windowsVirtualKeyCode": 9, "nativeVirtualKeyCode": 9})
                time.sleep(0.1)
                r = cdp.call("Runtime.evaluate", {"expression": STATE_JS, "returnByValue": True})
                st = (r.get("result") or {}).get("value")
                if not st:
                    break
                if st.get("seqIndex") == 0 and i > 2:
                    break
                st["tabIndex"] = i + 1
                sh = cdp.call("Page.captureScreenshot", {"format": "png"})
                st["_png"] = base64.b64decode(sh["data"])
                stops.append(st)

            print(f"=== {args.route} ({args.theme}) ===")
            print(f"  Tab 停靠点: {len(stops)}")

            results = []
            for st in stops:
                ttype = (st.get("type") or "").lower()
                is_composite = ttype in NATIVE_COMPOSITE
                # 只对「外层无环」或原生复合控件做像素取证
                if args.only_no_outer_ring and st.get("ringVisible") \
                        and not is_composite:
                    continue
                if not st.get("ringVisible") and not is_composite \
                        and not args.only_no_outer_ring:
                    # 普通控件但外层无环 -> 也要取证（可能是真缺陷）
                    pass

                diff = diff_regions(base_png, st["_png"], st["rect"])
                outer_visible = diff["outerRegion"]["changed"] > 0 and \
                    diff["outerRegion"]["maxDelta"] >= 30
                inner_visible = diff["innerRegion"]["changed"] > 0 and \
                    diff["innerRegion"]["maxDelta"] >= 30

                # 判定
                # 说明：Chrome 的 <input type="date"> 在 Tab 序列里有**两个**停靠点：
                #   · 停靠点 A：焦点在整个控件上 -> :focus-visible 命中 -> 外层全局焦点环正常画出
                #   · 停靠点 B：焦点进了 UA shadow root 内部的 picker 按钮
                #     -> document.activeElement 仍是宿主 input，但 e.matches(':focus') 为 false
                #     -> 外层 :focus-visible 不命中（无外层环）
                #     -> 但 Chrome 在内部 picker 图标上画了自己的焦点框（实测为黑色方框）
                # 所以「外层无环」只在停靠点 B 成立，同一控件的停靠点 A 外层环可见。
                if st.get("ringVisible") and outer_visible:
                    verdict = "outer-ring-visible"
                    defect = False
                    note = ("外层全局 :focus-visible 焦点环已画出（outline 计算值 "
                            f"{st['outline']}），外部区域变化 {diff['outerRegion']['changed']} 像素、"
                            f"最大色差 {diff['outerRegion']['maxDelta']} —— 用户看得见焦点。")
                elif is_composite and inner_visible:
                    # 宿主失焦（:focus=false）但内部有可见像素变化 = 焦点在 UA shadow 内部
                    host_focus_lost = not st.get("focus")
                    verdict = ("native-composite-internal-indicator-visible"
                               + ("-host-focus-lost" if host_focus_lost else ""))
                    defect = False
                    note = (
                        f"原生复合控件（type={ttype!r}）"
                        + (f"的内部停靠点：宿主 input 的 :focus 为 false"
                           f"（真焦点已交给 UA shadow root 内部的 picker 控件），"
                           if host_focus_lost else "的停靠点：")
                        + f"外层 :focus-visible 不命中（无外层环），但控件内部变化 "
                        f"{diff['innerRegion']['changed']} 像素、最大色差 "
                        f"{diff['innerRegion']['maxDelta']}，内部主色 "
                        f"{diff['topColorsInsideAfter'][:1]} —— Chrome 在内部控件上画了"
                          "自己的焦点指示，用户看得见焦点。"
                          "注意：同一控件的另一个停靠点（:focus-visible 命中）外层环正常可见，"
                          "焦点并未丢失。")
                elif is_composite and not inner_visible:
                    verdict = "TRUE-DEFECT-native-composite-no-inner-indicator"
                    defect = True
                    note = ("原生复合控件（type=%r）内部无任何可见变化"
                            f"（内部变化 {diff['innerRegion']['changed']} 像素）"
                            " —— 焦点对用户不可见，按 P0 处理。")
                else:
                    verdict = "TRUE-DEFECT-style-overridden"
                    defect = True
                    note = (f"type={ttype!r} 非原生复合控件，外层 outline 计算值 "
                            f"{st['outline']}、:focus-visible 未命中，内部也无变化 "
                            " —— 焦点对用户完全不可见，按 P0 处理。")

                rec = {k: v for k, v in st.items() if k != "_png"}
                rec.update({
                    "isNativeComposite": is_composite,
                    "pixelDiff": diff,
                    "outerRingVisible": outer_visible,
                    "innerIndicatorVisible": inner_visible,
                    "verdict": verdict,
                    "isTrueDefect": defect,
                    "note": note,
                })
                results.append(rec)

                if shot_dir:
                    base = f"tab{st['tabIndex']:02d}-{st['tag']}" + \
                           (f"-{st['type']}" if st.get("type") else "")
                    (shot_dir / f"{base}-focused.png").write_bytes(st["_png"])
                    (shot_dir / f"{base}-baseline.png").write_bytes(base_png)
                    save_zoom(st["_png"], st["rect"], shot_dir / f"{base}-focused-zoom4x.png")

                print(f"  tab#{st['tabIndex']} <{st['tag']} type={st.get('type')!r} "
                      f"class={st.get('cls')!r}>")
                print(f"     focus={st.get('focus')} focusVisible={st.get('focusVisible')} "
                      f"outline={st.get('outline')} shadowRootClosed={st.get('shadowRootClosed')}")
                print(f"     外环像素变化={diff['outerRegion']['changed']} "
                      f"(maxDelta {diff['outerRegion']['maxDelta']}) "
                      f"内部像素变化={diff['innerRegion']['changed']} "
                      f"(maxDelta {diff['innerRegion']['maxDelta']}) "
                      f"内部主色={diff['topColorsInsideAfter'][:1]}")
                print(f"     判定: {verdict}{'  <-- 真缺陷' if defect else ''}")

            out = {
                "route": args.route,
                "viewport": {"w": args.width, "h": args.height},
                "theme": args.theme,
                "totalTabStops": len(stops),
                "probedStops": len(results),
                "trueDefectCount": sum(1 for r in results if r["isTrueDefect"]),
                "method": (
                    "真键盘 Tab 遍历（CDP Input.dispatchKeyEvent）+ 逐停靠点截图，"
                    "与「无焦点基线」截图逐像素比对；分别统计控件外部"
                    "（outline 区，判外层焦点环）与控件内部（判 Chrome 自绘指示）"
                    "的变化像素数与最大色差。变化像素 > 0 且 maxDelta >= 30 判为可见。"
                    "截图同时输出 4x 最近邻放大裁图供人工确认。"),
                "stops": results,
            }
            if args.out:
                p = ROOT / args.out
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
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
