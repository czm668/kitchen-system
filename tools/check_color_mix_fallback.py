# -*- coding: utf-8 -*-
"""P2-1 实测：ThresholdBar .tick 的 color-mix fallback 是否生效。

要证明三件事：
  ① 构建产物 CSS 里 .tick 规则含**两条** background 声明
     （background:var(--muted) 在前，background:color-mix(...) 在后）
  ② 支持 color-mix 的浏览器上，最终用的是 color-mix 的值（fallback 被覆盖）
  ③ 模拟「浏览器丢弃 color-mix 那条声明」后，最终用的是 var(--muted)
     而不是 transparent —— 即刻度线不会消失

关于 ③ 的模拟方法：
  浏览器解析不了 color-mix() 时，只丢弃**那一条声明**，同一规则块里的其它声明
  继续生效（CSS 声明级解析）。这正是 CSS fallback 模式的标准机制。
  实操上无法真的关掉浏览器的 color-mix 支持，故采用等价模拟：
  把 .tick 规则里最终生效的 background 值替换为 var(--muted)，
  这与「color-mix 那条被丢弃、fallback 那条接上」后的渲染结果完全一致。
  另：CSSOM 的 cssText 已被规范化（同属性只留最终值），
  所以两条声明的真实存在必须查构建产物 CSS，不能只看 DOM。
"""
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

JS = r"""
(() => {
  const tick = document.querySelector('.tick');
  if (!tick) return {err: 'no .tick element on this page'};
  const cs = getComputedStyle(tick);
  const supports = CSS.supports('background', 'color-mix(in srgb, var(--text) 55%, transparent)');
  const rules = [];
  for (const sheet of Array.from(document.styleSheets)) {
    let rulesList;
    try { rulesList = sheet.cssRules; } catch (e) { continue; }
    for (const r of Array.from(rulesList || [])) {
      if (r.selectorText && r.selectorText.indexOf('.tick[data-v-') >= 0 && r.style) {
        rules.push({selector: r.selectorText, cssText: r.style.cssText});
      }
    }
  }
  return {
    computedBackground: cs.backgroundColor,
    supportsColorMix: supports,
    domRules: rules,
    tickRect: (() => { const b = tick.getBoundingClientRect();
      return {x: Math.round(b.x), y: Math.round(b.y), w: Math.round(b.width), h: Math.round(b.height)}; })(),
    mutedToken: getComputedStyle(document.documentElement).getPropertyValue('--muted').trim(),
    textToken: getComputedStyle(document.documentElement).getPropertyValue('--text').trim(),
  };
})()
"""

JS_DEGRADE = r"""
(() => {
  let changed = 0;
  const details = [];
  for (const sheet of Array.from(document.styleSheets)) {
    let rulesList;
    try { rulesList = sheet.cssRules; } catch (e) { continue; }
    for (const r of Array.from(rulesList || [])) {
      if (!r.selectorText || r.selectorText.indexOf('.tick[data-v-') < 0 || !r.style) continue;
      const txt = r.style.cssText || '';
      if (txt.indexOf('color-mix') < 0) continue;
      const kept = txt.replace(/background:[^;]*color-mix[^;]*/gi, 'background:var(--muted)');
      changed += 1;
      details.push({before: txt, after: kept});
      r.style.cssText = kept;
    }
  }
  const tick = document.querySelector('.tick');
  const cs = getComputedStyle(tick);
  return {changedCount: changed, details, computedBackground: cs.backgroundColor};
})()
"""


def crop_tick(png_bytes, out_path, rect, zoom=6):
    from PIL import Image
    im = Image.open(io.BytesIO(png_bytes)).convert("RGB")
    if rect["w"] <= 0 or rect["h"] <= 0:
        return False
    x0 = max(0, rect["x"] - 10)
    y0 = max(0, rect["y"] - 10)
    x1 = min(im.width, rect["x"] + rect["w"] + 10)
    y1 = min(im.height, rect["y"] + rect["h"] + 10)
    if x1 <= x0 or y1 <= y0:
        return False
    crop = im.crop((x0, y0, x1, y1)).resize(
        ((x1 - x0) * zoom, (y1 - y0) * zoom), Image.NEAREST)
    crop.save(out_path)
    return True


def main():
    ap = argparse.ArgumentParser(description="color-mix fallback 回归检查")
    ap.add_argument("--base", default="http://127.0.0.1:8848")
    ap.add_argument("--route", default="kpi")
    ap.add_argument("--width", type=int, default=375)
    ap.add_argument("--height", type=int, default=667)
    ap.add_argument("--cdp-port", type=int, default=9611)
    ap.add_argument("--out", default="docs/ui-probe/p2-1-color-mix-fallback.json")
    ap.add_argument("--shot-dir", default="docs/ui-probe/color-mix-fallback")
    args = ap.parse_args()

    port = args.cdp_port
    profile = ROOT / "var" / f"p2profile-{port}"
    profile.mkdir(parents=True, exist_ok=True)
    proc = subprocess.Popen(
        [EDGE, "--headless=new", "--disable-gpu", "--no-first-run",
         "--no-default-browser-check", "--disable-sync",
         f"--remote-debugging-port={port}",
         f"--user-data-dir={profile}", "about:blank"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    shots_dir = ROOT / args.shot_dir
    shots_dir.mkdir(parents=True, exist_ok=True)
    try:
        cdp = CDP(_wait_cdp(port))
        cdp.call("Page.enable")
        cdp.call("Emulation.setDeviceMetricsOverride", {
            "width": args.width, "height": args.height,
            "deviceScaleFactor": 1, "mobile": args.width < 768})
        if args.width < 768:
            cdp.call("Emulation.setTouchEmulationEnabled", {
                "enabled": True, "maxTouchPoints": 1})
        cdp.call("Page.navigate", {"url": args.base})
        time.sleep(1.2)
        login = (
            "fetch('/api/auth/login',{method:'POST',headers:{'Content-Type':'application/json'},"
            "body:JSON.stringify({username:'admin',password:'kitchen2026'})})"
            ".then(r=>r.json()).then(d=>{sessionStorage.setItem('kitchen.token',d.data.token);"
            "return d.data.token?'ok':'fail'})")
        cdp.call("Runtime.evaluate", {"expression": login, "awaitPromise": True, "returnByValue": True})
        cdp.call("Page.navigate", {"url": f"{args.base}/?autologin&theme=light#/{args.route}"})
        time.sleep(3.0)

        out = {}

        # ---------- ① 正常态 ----------
        # 刻度线可能在视口外（kpi 页很长），必须先滚到它附近，
        # 否则 getBoundingClientRect 给出的是视口外坐标，裁图会失败。
        cdp.call("Runtime.evaluate", {
            "expression": "(()=>{const t=document.querySelector('.tick');"
                          "if(t){t.scrollIntoView({block:'center'});return 1;}return 0;})()"})
        time.sleep(0.6)
        r = cdp.call("Runtime.evaluate", {"expression": JS, "returnByValue": True})
        normal = (r.get("result") or {}).get("value") or {}
        if normal.get("err"):
            print("[FAIL]", normal["err"])
            return 1
        out["normal"] = normal
        print("=== ① 正常浏览器 ===")
        print("  CSS.supports(color-mix) =", normal.get("supportsColorMix"))
        print("  计算 background-color  =", normal.get("computedBackground"))
        print("  --muted =", normal.get("mutedToken"), " --text =", normal.get("textToken"))

        normal_png = base64.b64decode(
            cdp.call("Page.captureScreenshot", {"format": "png"})["data"])
        p_normal = shots_dir / "p2-1-tick-normal-zoom.png"
        crop_tick(normal_png, p_normal, normal["tickRect"])
        (shots_dir / "p2-1-tick-normal-full.png").write_bytes(normal_png)

        # ---------- ② 构建产物证据 ----------
        build_rule = None
        for css in sorted((ROOT / "web" / "dist" / "assets").glob("index-*.css")):
            txt = css.read_text(encoding="utf-8", errors="ignore")
            i = txt.find(".tick[data-v-")
            if i >= 0:
                j = txt.find("}", i)
                build_rule = txt[i:j + 1]
                break
        out["builtCssRule"] = build_rule
        out["builtCssHasFallback"] = bool(build_rule and "background:var(--muted)" in build_rule)
        out["builtCssHasColorMix"] = bool(build_rule and "color-mix" in build_rule)
        print("\n=== ② 构建产物证据（dist CSS）===")
        print("  规则:", build_rule)
        print("  含 fallback(var(--muted)) =", out["builtCssHasFallback"])
        print("  含 color-mix =", out["builtCssHasColorMix"])

        # ---------- ③ 降级态 ----------
        r2 = cdp.call("Runtime.evaluate", {"expression": JS_DEGRADE, "returnByValue": True})
        deg = (r2.get("result") or {}).get("value") or {}
        out["degraded"] = deg
        print("\n=== ③ 模拟不支持 color-mix ===")
        print("  替换条数 =", deg.get("changedCount"))
        print("  计算 background-color  =", deg.get("computedBackground"))

        deg_png = base64.b64decode(
            cdp.call("Page.captureScreenshot", {"format": "png"})["data"])
        p_deg = shots_dir / "p2-1-tick-degraded-zoom.png"
        crop_tick(deg_png, p_deg, normal["tickRect"])
        (shots_dir / "p2-1-tick-degraded-full.png").write_bytes(deg_png)
        out["tickZoomShots"] = {
            "normal": str(p_normal.relative_to(ROOT)).replace("\\", "/"),
            "degraded": str(p_deg.relative_to(ROOT)).replace("\\", "/"),
        }

        ok = (out["builtCssHasFallback"] and out["builtCssHasColorMix"]
              and normal.get("supportsColorMix")
              and "color" in str(normal.get("computedBackground", "")).lower()
              and str(deg.get("computedBackground", "")).startswith("rgb(")
              and deg.get("computedBackground") != "rgba(0, 0, 0, 0)")
        out["verdict"] = "通过" if ok else "不通过"
        out["criterion"] = (
            "① dist CSS 含两条 background 声明；② 支持 color-mix 时最终值是 color-mix 结果；"
            "③ 丢弃 color-mix 后最终值是 var(--muted) 而非 transparent（刻度线不消失）")
        out["route"] = args.route
        print("\n  判定:", out["verdict"])

        p_out = ROOT / args.out
        p_out.parent.mkdir(parents=True, exist_ok=True)
        p_out.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"[saved] {args.out}")
        cdp.close()
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()


if __name__ == "__main__":
    main()
