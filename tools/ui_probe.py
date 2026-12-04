# -*- coding: utf-8 -*-
"""375px DOM 探针：登录后设 375×667 视口，采集 20 项清单里可自动判定的 DOM 指标。

复用 tools/ui_shot.py 的 CDP 客户端（零新依赖）。输出 JSON 到 stdout，
同时可选写文件供证据表引用。不做模糊 20px 焦点判定（那项交用户）。

用法（cwd = 02_项目代码/kitchen，服务已在 8848）::

    python tools/ui_probe.py --base http://127.0.0.1:8848 \\
        --route kpi --width 375 --height 667 --theme light \\
        --out docs/ui-probe/375-kpi-light.json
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

PROBE_JS = r"""
(() => {
  const d = document, de = d.documentElement;
  const q = (s) => Array.from(d.querySelectorAll(s));
  const vis = (el) => {
    const r = el.getBoundingClientRect();
    if (!r.width && !r.height) return false;
    const st = getComputedStyle(el);
    return st.visibility !== 'hidden' && st.display !== 'none' && st.opacity !== '0';
  };
  const inViewport = (el) => {
    const r = el.getBoundingClientRect();
    return r.bottom > 0 && r.top < window.innerHeight && r.right > 0 && r.left < window.innerWidth;
  };
  // 首屏可交互元素（计数规则）
  const sel = 'a[href],button,input,select,textarea,[tabindex]:not([tabindex="-1"])';
  const interactive = q(sel).filter((el) => vis(el) && inViewport(el));

  return {
    viewport: { w: window.innerWidth, h: window.innerHeight, dpr: window.devicePixelRatio },
    scrollWidth: de.scrollWidth,
    clientWidth: de.clientWidth,
    horizontalOverflow: de.scrollWidth > de.clientWidth,
    bodyFontSize: parseFloat(getComputedStyle(d.body).fontSize),
    bodyLineHeight: getComputedStyle(d.body).lineHeight,
    interactiveInFirstScreen: interactive.length,
    interactiveDetail: interactive.map((el) => ({
      tag: el.tagName.toLowerCase(),
      cls: (el.className && el.className.baseVal !== undefined ? el.className.baseVal : el.className) || '',
      text: (el.textContent || '').trim().slice(0, 20),
      aria: el.getAttribute('aria-label') || '',
      h: Math.round(el.getBoundingClientRect().height),
      top: Math.round(el.getBoundingClientRect().top),
    })),
    // 触摸目标高度（<768 应 >=48）
    touchTargets: q('button,.tab-item,.nav-item,input,select,.chip,.seg-btn')
      .filter(inViewport).map((el) => ({
        tag: el.tagName.toLowerCase(),
        cls: typeof el.className === 'string' ? el.className : '',
        h: Math.round(el.getBoundingClientRect().height),
      })),
    // 底部 Tab
    tabbar: (() => { const t = d.querySelector('.tabbar'); if (!t) return null;
      const r = t.getBoundingClientRect();
      return { count: t.querySelectorAll('.tab-item').length, h: Math.round(r.height),
               bottom: Math.round(r.bottom), z: getComputedStyle(t).zIndex }; })(),
    sidebar: (() => { const s = d.querySelector('.sidebar'); return s ? vis(s) : false; })(),
    // 图片/媒体溢出
    mediaOverflow: q('img,svg,canvas,video').filter((el) => {
      const r = el.getBoundingClientRect(); return r.right > de.clientWidth + 1;
    }).length,
    // 分隔线数量（border-top / border-left 非 none）
    borderCount: q('*').filter((el) => {
      const s = getComputedStyle(el);
      return (s.borderTopWidth !== '0px' && s.borderTopStyle !== 'none')
          || (s.borderLeftWidth !== '0px' && s.borderLeftStyle !== 'none');
    }).length,
    // 左侧色条（border-left>=3px）
    colorBars: q('*').filter((el) => {
      const s = getComputedStyle(el);
      return parseFloat(s.borderLeftWidth) >= 3 && s.borderLeftStyle !== 'none';
    }).map((el) => ({ tag: el.tagName.toLowerCase(), cls: String(el.className).slice(0, 60), w: getComputedStyle(el).borderLeftWidth })),
    // 长文本容器（需 min-width:0 / truncate / pre-wrap）
    flexGridChildrenNoMin0: q('.row > *, .grid > *').filter((el) => {
      const s = getComputedStyle(el); return s.minWidth === 'auto' || s.minWidth === '';
    }).length,
    // 字体
    bodyFontFamily: getComputedStyle(d.body).fontFamily,
    // toast 底边距（若有）
    toast: (() => { const t = d.querySelector('.toast-host, .toast'); if (!t) return null;
      const r = t.getBoundingClientRect(); return { bottom: Math.round(window.innerHeight - r.bottom), h: Math.round(r.height) }; })(),
    // 焦点环禁用 outline:none 裸奔检查（:focus-visible 规则由 CSS 保证，这里只取静态样式）
    outlineNoneCount: q('button,a,input,select,textarea').filter((el) =>
      getComputedStyle(el).outlineStyle === 'none').length,
  };
})()
"""


def main() -> int:
    ap = argparse.ArgumentParser(description="375px DOM 探针")
    ap.add_argument("--base", default="http://127.0.0.1:8848")
    ap.add_argument("--route", default="kpi")
    ap.add_argument("--width", type=int, default=375)
    ap.add_argument("--height", type=int, default=667)
    ap.add_argument("--theme", default="light", choices=("light", "dark"))
    ap.add_argument("--cdp-port", type=int, default=9350)
    ap.add_argument("--out", default="")
    args = ap.parse_args()

    profile = ROOT / "var" / f"probe-profile-{args.cdp_port}"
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
            cdp.call("Page.navigate", {"url": f"{args.base}/?autologin&theme={args.theme}#/{args.route}"})
            time.sleep(3.0)
            r = cdp.call("Runtime.evaluate", {"expression": PROBE_JS, "returnByValue": True})
            data = (r.get("result") or {}).get("value")
            if not data:
                print("[FAIL] 探针无返回", json.dumps(r, ensure_ascii=False)[:400])
                return 1
            out = json.dumps(data, ensure_ascii=False, indent=2)
            print(out)
            if args.out:
                p = ROOT / args.out
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(out, encoding="utf-8")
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
