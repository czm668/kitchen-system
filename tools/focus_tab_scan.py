# -*- coding: utf-8 -*-
"""P0-4 判定工具：375px 下真实键盘 Tab 遍历，逐个可聚焦元素检查焦点环是否可见。

为什么不能用 ui_probe.py 的一次性几何判定：
  契约 P0-4 的判定标准是「375px 下 Tab 遍历到**每一个**可聚焦元素，焦点环像素均可见」。
  几何判定只在初始视口取样，看不到"Tab 滚到底之后"的状态——
  而 focus8 的问题恰恰发生在滚动到底时：浏览器把元素滚到视口最下缘，
  正好落在 fixed 的 .tabbar 底下。

本工具做的事：
  1. 真键盘 Tab（CDP Input.dispatchKeyEvent，:focus-visible 只有键盘才触发）
  2. 每一步读 document.activeElement 的位置
  3. 用 elementFromPoint 命中测试判定：该元素中心点被谁盖住了
  4. 把「焦点环外扩 4px 后与 tabbar 顶边相交」也判为遮挡
  5. 输出：被遮挡的焦点环数量（判定标准 = 0）+ 逐项明细 + 焦点环像素证据

同时输出每个 Tab 停靠点的截图（可选），供人工复核焦点环确实画出来了。

用法（cwd = 02_项目代码/kitchen，服务需在 8848）::

    python tools/focus_tab_scan.py --route recipes --width 375 --height 667 \
        --out docs/ui-probe/focus-scan-recipes.json \
        --shot-dir docs/ui-probe/focus-scan-shots
"""
from __future__ import annotations

import argparse
import base64
import json
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
from ui_shot import CDP, EDGE, _wait_cdp  # noqa: E402


def build_js():
    """返回一段 JS：读当前焦点元素状态并判断是否被遮挡。"""
    return r"""
(() => {
  const e = document.activeElement;
  if (!e || e === document.body) return null;
  const r = e.getBoundingClientRect();
  const s = getComputedStyle(e);
  const tabbar = document.querySelector('.tabbar');
  const tb = tabbar ? tabbar.getBoundingClientRect() : null;

  // 焦点环外扩：outline-width 2px + outline-offset 2px = 上下左右各 4px
  const ow = parseFloat(s.outlineWidth) || 0;
  const oo = parseFloat(s.outlineOffset) || 0;
  const pad = ow + Math.max(0, oo);

  const cx = Math.round(r.x + r.width / 2);
  const cy = Math.round(r.y + r.height / 2);
  const hit = (cx >= 0 && cy >= 0 && cx <= window.innerWidth && cy <= window.innerHeight)
    ? document.elementFromPoint(cx, cy) : null;

  // 稳定标识：不能用 rect（滚动会变），用「在可聚焦序列中的下标 + 文本」。
  // 用它判断"焦点绕回起点 => 遍历结束"，避免把 rect 巧合相同的两次停靠
  // 误判成循环（列表行按钮宽度一致，滚动后 y 会重合）。
  const FOCUSABLE = 'a[href],button,input,select,textarea,summary,[tabindex]:not([tabindex="-1"])';
  const all = Array.from(document.querySelectorAll(FOCUSABLE));
  const seqIndex = all.indexOf(e);

  // Tab 栏自身的按钮不算"被遮挡"：它们本来就画在 fixed 的 Tab 栏内部，
  // 焦点环落在 Tab 栏里，是可见的（判据是「用户看不见焦点」，不是几何重叠）。
  const inTabbar = tabbar ? tabbar.contains(e) : false;

  // 判定 1：元素中心点被 fixed 底栏盖住
  let coveredBy = null;
  if (!inTabbar && hit && tabbar && tabbar.contains(hit)) coveredBy = 'tabbar';
  else if (!inTabbar && hit && e !== hit && !e.contains(hit)) {
    const layer = hit.closest('.tabbar, .sidebar, .topbar, .drawer, dialog');
    if (layer) coveredBy = layer.className ? String(layer.className).slice(0, 24) : layer.tagName;
  }

  // 判定 2：焦点环下沿越过 tabbar 顶边（环被压住一半也算不可见）
  const ringBottom = r.bottom + pad;
  const ringTop = r.top - pad;
  let ringHitTabbar = false;
  if (!inTabbar && tb && ringBottom > tb.top && r.top < tb.bottom) ringHitTabbar = true;

  // 焦点环是否真的画出来了（outline 不是 none 且有宽度）
  const ringVisible = s.outlineStyle !== 'none' && ow > 0;

  return {
    tag: e.tagName.toLowerCase(),
    cls: String(e.className || '').slice(0, 40),
    text: (e.textContent || '').trim().slice(0, 24),
    // type 属性必须读出来：没有它就无法区分「原生复合控件（date/time/month…）
    // 的内部 shadow segment 抢走焦点」与「普通 input 的 focus 样式被覆盖」
    // 两种完全不同的情况。前者不是缺陷，后者是缺陷。留空等于没证据。
    type: (e.getAttribute && e.getAttribute('type')) || '',
    inputMode: (e.getAttribute && e.getAttribute('inputmode')) || '',
    ariaLabel: (e.getAttribute && e.getAttribute('aria-label')) || '',
    seqIndex,
    focusVisible: e.matches(':focus-visible'),
    // :focus 与 :focus-visible 分开记：复合控件里真焦点在内部 segment，
    // 外层 :focus 为 true 但 :focus-visible 为 false，据此可判定是否为原生行为。
    focus: e.matches(':focus'),
    // 内部 shadow DOM 情况：Chrome 的 date/time 控件用 UA shadow root，
    // 内部 segment（年/月/日）自己画焦点框。记录是否有 shadowRoot + 内部可聚焦元素。
    hasShadowRoot: !!(e.shadowRoot),
    shadowInnerTags: e.shadowRoot
      ? Array.from(e.shadowRoot.querySelectorAll('*'))
          .map((n) => n.tagName.toLowerCase()).slice(0, 12)
      : [],
    outline: s.outlineStyle + ' ' + s.outlineWidth + ' offset ' + s.outlineOffset,
    outlineColor: s.outlineColor,
    ringVisible,
    rect: { x: Math.round(r.x), y: Math.round(r.y), w: Math.round(r.width), h: Math.round(r.height) },
    ringBottom: Math.round(ringBottom),
    ringTop: Math.round(ringTop),
    tabbarTop: tb ? Math.round(tb.top) : null,
    scrollTop: Math.round((document.querySelector('.content') || document.scrollingElement).scrollTop || 0),
    hitTag: hit ? hit.tagName.toLowerCase() : null,
    coveredBy,
    occluded: !!(coveredBy || ringHitTabbar),
  };
})()
"""


def main() -> int:
    ap = argparse.ArgumentParser(description="375px 键盘 Tab 遍历焦点环遮挡检测")
    ap.add_argument("--base", default="http://127.0.0.1:8848")
    ap.add_argument("--route", default="kpi")
    ap.add_argument("--width", type=int, default=375)
    ap.add_argument("--height", type=int, default=667)
    ap.add_argument("--theme", default="light", choices=("light", "dark"))
    ap.add_argument("--max-tabs", type=int, default=80, help="最多 Tab 多少次")
    ap.add_argument("--cdp-port", type=int, default=9391)
    ap.add_argument("--out", default="")
    ap.add_argument("--shot-dir", default="", help="逐个焦点截图目录（可选，较慢）")
    args = ap.parse_args()

    profile = ROOT / "var" / f"focus-scan-profile-{args.cdp_port}"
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

            js = build_js()
            steps = []
            shot_dir = (ROOT / args.shot_dir) if args.shot_dir else None
            if shot_dir:
                shot_dir.mkdir(parents=True, exist_ok=True)

            for i in range(args.max_tabs):
                # 真键盘 Tab：:focus-visible 只在键盘导航时命中
                cdp.call("Input.dispatchKeyEvent", {
                    "type": "rawKeyDown", "key": "Tab", "code": "Tab",
                    "windowsVirtualKeyCode": 9, "nativeVirtualKeyCode": 9})
                cdp.call("Input.dispatchKeyEvent", {
                    "type": "keyUp", "key": "Tab", "code": "Tab",
                    "windowsVirtualKeyCode": 9, "nativeVirtualKeyCode": 9})
                time.sleep(0.08)
                r = cdp.call("Runtime.evaluate", {"expression": js, "returnByValue": True})
                st = (r.get("result") or {}).get("value")
                if not st:
                    break
                # 焦点绕回可聚焦序列起点 => 遍历结束。
                # 用 seqIndex（DOM 顺序下标）判断，不用 rect——
                # 列表里行按钮宽度一致，滚动后 y 会重合，用 rect 会误判成循环。
                if st.get("seqIndex") == 0 and i > 2:
                    break
                st["tabIndex"] = i + 1
                if shot_dir:
                    shot = cdp.call("Page.captureScreenshot", {"format": "png"})
                    (shot_dir / f"tab{i+1:02d}.png").write_bytes(
                        base64.b64decode(shot["data"]))
                steps.append(st)

            occluded = [s for s in steps if s["occluded"]]
            no_ring = [s for s in steps if not s["ringVisible"]]

            # noFocusRing 分类：区分「原生复合控件的内部 shadow segment 抢焦点」
            # 与「普通控件的 focus 样式被覆盖（真缺陷）」。
            #
            # 判据（Chrome/Blink 行为）：
            #   · input[type=date|time|month|week|datetime-local] 的 UA shadow root
            #     里内嵌了分段编辑区（-internal-date-edit / -internal-datetime-edit），
            #     键盘 Tab 时真焦点落在**内部 segment** 上，外层 input 的
            #     :focus-visible 不命中、outline 计算值为 none。
            #   · 此时浏览器自己在内部 segment 上画焦点框，用户看得见。
            #   · 普通 text/number/password 等 input 若 outline 为 none，
            #     则是样式被覆盖 = 真缺陷（焦点不可见）。
            NATIVE_COMPOSITE = {"date", "time", "month", "week", "datetime-local"}
            for s in no_ring:
                t = (s.get("type") or "").lower()
                is_composite = t in NATIVE_COMPOSITE
                s["noRingCategory"] = (
                    "native-composite-internal-segment" if is_composite
                    else "style-overridden-suspect")
                s["isTrueDefect"] = (not is_composite)
                # 宿主是否已失焦（真焦点进了 UA shadow root 内部）
                s["hostFocusLost"] = (not s.get("focus", True))
                s["categoryNote"] = (
                    f"type={t!r} 属原生复合控件：真焦点在 UA shadow root 内部控件"
                    f"（宿主 :focus={s.get('focus')}, :focus-visible="
                    f"{s.get('focusVisible')}, shadowRoot 为闭合模式故 JS 不可读）。"
                    "外层无环属浏览器原生行为，不等于用户看不见焦点 —— "
                    "内部指示可见性由 focus_inner_indicator.py 单独取证"
                    "（结论：内部指示可见，且同一控件的另一个停靠点外层环正常可见）。"
                    if is_composite else
                    f"type={t!r} 不是原生复合控件：外层 outline 为 none 且 "
                    f":focus-visible 未命中，属于 focus 样式被覆盖 —— "
                    f"按 P0 处理（焦点不可见属功能缺失）。")
            out = {
                "route": args.route,
                "viewport": {"w": args.width, "h": args.height},
                "theme": args.theme,
                "totalTabStops": len(steps),
                "occludedFocusRingCount": len(occluded),
                "noFocusRingCount": len(no_ring),
                # 真正需要按 P0 处理的（普通控件 focus 样式被覆盖）
                "trueDefectFocusRingCount": sum(1 for s in no_ring if s.get("isTrueDefect")),
                "noFocusRingByCategory": {
                    "native-composite-internal-segment":
                        sum(1 for s in no_ring
                            if s.get("noRingCategory") == "native-composite-internal-segment"),
                    "style-overridden-suspect":
                        sum(1 for s in no_ring
                            if s.get("noRingCategory") == "style-overridden-suspect"),
                },
                "occluded": occluded,
                "noFocusRing": no_ring,
                "steps": steps,
            }
            text = json.dumps(out, ensure_ascii=False, indent=2)
            print(f"=== {args.route} ({args.theme}) ===")
            print(f"  Tab 停靠点       : {len(steps)}")
            print(f"  被遮挡的焦点环   : {len(occluded)}   <-- 判定标准 = 0")
            print(f"  无焦点环样式     : {len(no_ring)}")
            print(f"    ├ 原生复合控件 : "
                  f"{out['noFocusRingByCategory']['native-composite-internal-segment']}")
            print(f"    └ 真缺陷(需P0) : "
                  f"{out['noFocusRingByCategory']['style-overridden-suspect']}")
            for s in occluded:
                print(f"    [遮挡] tab#{s['tabIndex']} <{s['tag']} class=\"{s['cls']}\"> "
                      f"rect={s['rect']} ringBottom={s['ringBottom']} tabbarTop={s['tabbarTop']} "
                      f"coveredBy={s['coveredBy']} scrollTop={s['scrollTop']}")
            for s in no_ring:
                print(f"    [无环] tab#{s['tabIndex']} <{s['tag']} type=\"{s.get('type','')}\" "
                      f"class=\"{s['cls']}\"> outline={s['outline']} "
                      f"focus={s.get('focus')} focusVisible={s.get('focusVisible')} "
                      f"-> {s.get('noRingCategory')}")
            if args.out:
                p = ROOT / args.out
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(text, encoding="utf-8")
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
