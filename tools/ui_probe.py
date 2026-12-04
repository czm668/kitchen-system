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
    // 指针能力：375px 真机应命中 coarse；headless 默认 fine 会让 44px 触摸规则测不到
    pointer: { coarse: matchMedia('(pointer: coarse)').matches, fine: matchMedia('(pointer: fine)').matches },
    reducedMotion: matchMedia('(prefers-reduced-motion: reduce)').matches,
    // reduce 下不应有残留动画/过渡（信息完整由 DOM 内容保证，这里查动画属性）
    motionResidue: q('*').filter((el) => { const s = getComputedStyle(el);
      // 0.01ms(=1e-05s) 是契约 reduced-motion 降级写法，< 1ms 视为无动画
      return (s.animationName && s.animationName !== 'none' && parseFloat(s.animationDuration) >= 0.001)
          || (s.transitionDuration && parseFloat(s.transitionDuration) >= 0.001); })
      .slice(0, 8).map((el) => ({ tag: el.tagName.toLowerCase(), cls: String(el.className).slice(0, 30),
        anim: getComputedStyle(el).animationName, trans: getComputedStyle(el).transitionDuration })),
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
    // 触摸目标高度（<768 应 >=44）。只统计真正可交互的控件；.chip 是纯展示 span，
    // 无 tabindex/role/onclick，计入会误报。
    touchTargets: q('button,a[href],.tab-item,.nav-item,input,select,textarea,[role="button"],[tabindex]:not([tabindex="-1"])')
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
    // 左侧色条（契约 §4.6② 全站无例外）
    // 口径（2026-12-04 复审 P0-1 修正）：旧口径只查 border-left ≥3px，
    // 2px 的语义色竖条落在盲区（RecipesView.dish-item.active 就这么漏了）。
    //
    // 「左侧色条」的本质特征是**左边框比其余三边粗**（竖条），不是"左边有边框"。
    // 若按"左边有 ≥1px 非 --line 边框"来判，.tag / .kpi / .mini-stat / .chan
    // 这类四边等宽的组件自身边框会被全部误判成色条（实测误报 11 处）。
    // 故口径为：border-left 宽度 ≥1px 且严格大于 top/right/bottom 三边的宽度，
    // 且颜色不是 --line（--line 是契约允许的唯一结构线）。
    // 另排除控件自身边框（button/input/select/textarea/fieldset）——
    // 契约 §4.5 已把这类边框排除出分隔线口径，色条口径同理。
    colorBars: (() => {
      const lineColor = getComputedStyle(d.documentElement)
        .getPropertyValue('--line').trim();
      // 把 token 解析成实际颜色值再比，避免 "var(--line)" 与 "#e4e1d8" 比不相等
      const resolve = (cssColor) => {
        const probe = d.createElement('span');
        probe.style.color = cssColor;
        probe.style.display = 'none';
        d.body.appendChild(probe);
        const v = getComputedStyle(probe).color;
        probe.remove();
        return v;
      };
      const lineResolved = resolve(lineColor || 'transparent');
      const CONTROL = 'button,input,select,textarea,fieldset';
      const hits = q('*').filter((el) => {
        if (el.matches(CONTROL)) return false;        // 控件自身边框不算色条
        const s = getComputedStyle(el);
        const bl = parseFloat(s.borderLeftWidth);
        if (!(bl >= 1) || s.borderLeftStyle === 'none') return false;
        // 必须是"竖条"：左边显著粗于其余三边
        const others = [parseFloat(s.borderTopWidth), parseFloat(s.borderRightWidth),
                        parseFloat(s.borderBottomWidth)];
        if (!(bl > Math.max(...others))) return false;
        if (s.borderLeftColor === lineResolved) return false;      // 唯一结构线，放行
        if (s.borderLeftColor === 'rgba(0, 0, 0, 0)') return false; // transparent
        return true;
      });
      return hits.map((el) => {
        const s = getComputedStyle(el);
        return { tag: el.tagName.toLowerCase(), cls: String(el.className).slice(0, 60),
                 w: s.borderLeftWidth, color: s.borderLeftColor,
                 others: { bt: s.borderTopWidth, br: s.borderRightWidth, bb: s.borderBottomWidth } };
      });
    })(),
    // 结构线计数（契约 §4.5 修正口径）：只数用于分组/分隔的结构线
    // （border-top / border-left），排除**组件自身边框**。
    //
    // 「组件自身边框」= 该元素的四边等宽描边，不是拿它当分隔线用的：
    //   · 表单控件：button / input / select / textarea / fieldset 的 border:1px solid
    //     （契约 §4.5 明确点名）
    //   · 徽标/标签：.tag / .tag.ok / .tag.warn / .tag.danger 等，四边 1px 等宽
    //   · 状态块：.chan / .kpi / .mini-stat 等，四边 1px 等宽
    // 判据：**四边等宽且非 0** => 自身描边，排除；否则才是"用于分隔的线"。
    // 旧口径把这些全算进去，导致任何带表单或表格的页面都不可能 ≤12。
    // 另给出元素类型分布，便于复核（只给总数无法复核）。
    structuralLines: (() => {
      const CONTROL = 'button,input,select,textarea,fieldset';
      // App Shell 自身的外框（顶栏/侧栏/底栏的边框）不是内容分隔线，
      // 每页固定贡献 1 条（.tabbar 的 border-top），不该算进"每页 ≤12"。
      const SHELL = '.tabbar, .sidebar, .topbar, .statusbar';
      const hits = q('*').filter((el) => {
        if (el.matches(CONTROL)) return false;      // 控件自身边框不算分隔线
        if (el.closest(SHELL)) return false;        // 外壳自身边框不算分隔线
        const s = getComputedStyle(el);
        const bt = parseFloat(s.borderTopWidth) || 0;
        const bl = parseFloat(s.borderLeftWidth) || 0;
        const br = parseFloat(s.borderRightWidth) || 0;
        const bb = parseFloat(s.borderBottomWidth) || 0;
        const hasTop = bt > 0 && s.borderTopStyle !== 'none';
        const hasLeft = bl > 0 && s.borderLeftStyle !== 'none';
        if (!hasTop && !hasLeft) return false;
        // 四边等宽 => 组件自身描边（徽标/标签/状态块），不是分隔线
        const widths = [bt, bl, br, bb];
        const maxW = Math.max(...widths);
        const minW = Math.min(...widths.filter((w) => w > 0));
        if (maxW === minW && widths.filter((w) => w > 0).length === 4) return false;
        return true;
      });
      const byTag = {};
      for (const el of hits) {
        const t = el.tagName.toLowerCase();
        byTag[t] = (byTag[t] || 0) + 1;
      }
      return { total: hits.length, byTag,
               detail: hits.slice(0, 40).map((el) => {
                 const s = getComputedStyle(el);
                 return { tag: el.tagName.toLowerCase(), cls: String(el.className).slice(0, 40),
                          bt: s.borderTopWidth, bl: s.borderLeftWidth,
                          br: s.borderRightWidth, bb: s.borderBottomWidth };
               }) };
    })(),
    // 长文本容器（需 min-width:0 / truncate / pre-wrap）
    flexGridChildrenNoMin0: q('.row > *, .grid > *').filter((el) => {
      const s = getComputedStyle(el); return s.minWidth === 'auto' || s.minWidth === '';
    }).length,
    // 字体
    bodyFontFamily: getComputedStyle(d.body).fontFamily,
    // toast 底边距（若有）
    toast: (() => { const t = d.querySelector('.toast-host, .toast'); if (!t) return null;
      const r = t.getBoundingClientRect(); return { bottom: Math.round(window.innerHeight - r.bottom), h: Math.round(r.height) }; })(),
    // 焦点环：静态 outline:none 不算裸奔，关键是 :focus-visible 有全局兜底
    outlineNoneCount: q('button,a,input,select,textarea').filter((el) =>
      getComputedStyle(el).outlineStyle === 'none').length,
    focusRing: (() => {
      const el = d.querySelector('button');
      if (!el) return null;
      el.focus();
      const s = getComputedStyle(el);
      return { outline: s.outlineStyle, width: s.outlineWidth, offset: s.outlineOffset };
    })(),
    // 固定底栏遮挡检测：Tab 聚焦到靠近视口底部的元素时，焦点环是否被固定层盖住
    stickyOcclusion: (() => {
      const layers = ['.tabbar', '.sidebar', '.topbar', '.sticky-head', 'header']
        .map((s) => document.querySelector(s)).filter(Boolean);
      const out = [];
      for (const el of document.querySelectorAll('summary, a, button, input, select, textarea')) {
        const r = el.getBoundingClientRect();
        if (r.width === 0 || r.height === 0) continue;
        if (r.bottom > window.innerHeight + 4) continue; // 只看视口内
        const cx = Math.round(r.x + r.width / 2);
        const cy = Math.round(r.y + r.height / 2);
        if (cx < 0 || cy < 0 || cx > window.innerWidth) continue;
        const hit = document.elementFromPoint(cx, cy);
        if (!hit) continue;
        if (el.contains(hit) || hit === el) continue;
        const coveredBy = layers.find((L) => L.contains(hit));
        if (coveredBy) {
          out.push({
            tag: el.tagName.toLowerCase(),
            cls: String(el.className).slice(0, 26),
            text: (el.textContent || '').trim().slice(0, 16),
            rect: { x: Math.round(r.x), y: Math.round(r.y), w: Math.round(r.width), h: Math.round(r.height) },
            coveredBy: String(coveredBy.className).slice(0, 20) || coveredBy.tagName.toLowerCase(),
            hitTag: hit.tagName.toLowerCase(),
          });
        }
      }
      return out;
    })(),
    // T16 读数可信度：顶栏只能有 1 个全局可信度词，页面读数各自带 .cred
    credibility: (() => {
      const topbar = d.querySelector('.topbar');
      const pageCred = q('.cred').filter(vis);
      const topbarCred = topbar ? pageCred.filter((el) => topbar.contains(el)) : [];
      const states = { live: 0, delayed: 0, offline: 0, simulated: 0 };
      for (const el of pageCred) {
        for (const key of Object.keys(states)) {
          if (el.classList.contains(key)) states[key] += 1;
        }
      }
      return {
        topbarCredCount: topbarCred.length,
        topbarTagCount: topbar ? q('.topbar .tag').filter((el) => vis(el) && topbar.contains(el)).length : 0,
        pageCredCount: pageCred.length,
        states,
      };
    })(),
    // 被遮挡的焦点环数量（契约 P0-4 判定标准：= 0）
    // 口径：把每个可聚焦元素真正 focus() 一次（触发 :focus-visible 需键盘，
    // 这里用键盘事件已在外部做过；此处用几何 + 命中测试判定环是否被固定层压住）：
    // 元素中心点若被 fixed 底栏命中，或元素底边落在底栏顶边之下 => 焦点环不可见。
    occludedFocusRings: (() => {
      const tabbar = document.querySelector('.tabbar');
      if (!tabbar) return { count: 0, items: [] };
      const tb = tabbar.getBoundingClientRect();
      // 只看真正会被 Tab 聚焦的元素：排除 tabbar 自身、滚动容器、以及
      // 没有可聚焦语义的大块容器（.content 是滚动容器，Tab 到它没有焦点环）。
      const FOCUSABLE = 'a[href],button,input,select,textarea,summary,[tabindex]:not([tabindex="-1"])';
      const items = [];
      for (const el of document.querySelectorAll(FOCUSABLE)) {
        if (tabbar.contains(el)) continue;          // Tab 栏自己的项不算被遮挡
        const r = el.getBoundingClientRect();
        if (r.width === 0 || r.height === 0) continue;
        // 只判视口内可见的
        if (r.bottom <= 0 || r.top >= window.innerHeight) continue;
        // 焦点环在元素外扩 4px（2px 环 + 2px offset），底边越过 tabbar 顶边即被压住
        const ringBottom = r.bottom + 4;
        const cx = Math.round(r.x + r.width / 2);
        const cy = Math.round(r.y + r.height / 2);
        const hit = (cx >= 0 && cy >= 0 && cx <= window.innerWidth && cy <= window.innerHeight)
          ? document.elementFromPoint(cx, cy) : null;
        const covered = (ringBottom > tb.top) || (hit && tabbar.contains(hit));
        if (covered) {
          items.push({
            tag: el.tagName.toLowerCase(),
            cls: String(el.className).slice(0, 26),
            text: (el.textContent || '').trim().slice(0, 16),
            rect: { x: Math.round(r.x), y: Math.round(r.y), w: Math.round(r.width), h: Math.round(r.height) },
            ringBottom: Math.round(ringBottom),
            tabbarTop: Math.round(tb.top),
            hitTag: hit ? hit.tagName.toLowerCase() : null,
          });
        }
      }
      return { count: items.length, items: items.slice(0, 20) };
    })(),
  };
})()
"""


def main() -> int:
    ap = argparse.ArgumentParser(description="375px DOM 探针")
    ap.add_argument("--base", default="http://127.0.0.1:8848")
    ap.add_argument("--route", default="kpi", help="单页路由（与 --routes 二选一）")
    ap.add_argument("--routes", default="", help="多页路由，逗号分隔；每页存一份 JSON")
    ap.add_argument("--width", type=int, default=375)
    ap.add_argument("--height", type=int, default=667)
    ap.add_argument("--theme", default="light", choices=("light", "dark"))
    ap.add_argument("--reduce", action="store_true", help="模拟 prefers-reduced-motion: reduce")
    ap.add_argument("--stress", action="store_true", help="注入长串/长 URL 测是否撑破 375px")
    ap.add_argument("--cdp-port", type=int, default=9350)
    ap.add_argument("--out", default="", help="输出 JSON 路径（单页）")
    ap.add_argument("--out-dir", default="", help="多页输出目录（每页 <route>.json）")
    args = ap.parse_args()

    routes = [x.strip() for x in args.routes.split(",") if x.strip()] or [args.route]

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
            # 375px 手机是触摸设备：不开触摸模拟时 headless 报 pointer:fine，
            # 会让 @media (pointer: coarse) 的 44px 热区规则测不到，属假阴性。
            if args.width < 768:
                cdp.call("Emulation.setTouchEmulationEnabled", {
                    "enabled": True, "maxTouchPoints": 1})
            if args.reduce:
                cdp.call("Emulation.setEmulatedMedia", {
                    "features": [{"name": "prefers-reduced-motion", "value": "reduce"}]})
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

            summary = []
            for route in routes:
                cdp.call("Page.navigate", {"url": f"{args.base}/?autologin&theme={args.theme}#/{route}"})
                time.sleep(3.0)
                # 先采首屏初始态：Tab 会让 skip-link 显现，污染首屏可交互数/触摸目标统计
                r = cdp.call("Runtime.evaluate", {"expression": PROBE_JS, "returnByValue": True})
                data = (r.get("result") or {}).get("value")
                # 再真键盘 Tab 触发 :focus-visible（脚本 focus() 不会命中该伪类）
                cdp.call("Input.dispatchKeyEvent", {"type": "keyDown", "key": "Tab",
                          "code": "Tab", "windowsVirtualKeyCode": 9})
                cdp.call("Input.dispatchKeyEvent", {"type": "keyUp", "key": "Tab",
                          "code": "Tab", "windowsVirtualKeyCode": 9})
                time.sleep(0.15)
                ring_js = ("(()=>{const e=document.activeElement;if(!e)return null;const s=getComputedStyle(e);"
                           "return {tag:e.tagName.toLowerCase(),cls:String(e.className).slice(0,30),"
                           "focusVisible:e.matches(':focus-visible'),outline:s.outlineStyle,"
                           "width:s.outlineWidth,offset:s.outlineOffset};})()")
                r = cdp.call("Runtime.evaluate", {"expression": ring_js, "returnByValue": True})
                focus_ring = (r.get("result") or {}).get("value")
                if not data:
                    print(f"[FAIL] {route} 探针无返回", json.dumps(r, ensure_ascii=False)[:400])
                    return 1
                data["route"] = route
                data["focusKeyboard"] = focus_ring
                if args.stress:
                    stress_js = ("""(()=>{const de=document.documentElement;const before=de.scrollWidth;
                      const host=document.querySelector('main')||document.body;
                      const probe=document.createElement('p');
                      probe.style.cssText='width:100%;max-width:100%';
                      probe.textContent='https://example.com/' + 'A'.repeat(2000) +'/' + '超长中文'.repeat(200);
                      host.appendChild(probe);
                      const after=de.scrollWidth;probe.remove();
                      return {before,after,grew:after>de.clientWidth};})()""")
                    r = cdp.call("Runtime.evaluate", {"expression": stress_js, "returnByValue": True})
                    data["stress"] = (r.get("result") or {}).get("value")

                out = json.dumps(data, ensure_ascii=False, indent=2)
                if args.out_dir and len(routes) > 1:
                    p = ROOT / args.out_dir / f"{route}.json"
                    p.parent.mkdir(parents=True, exist_ok=True)
                    p.write_text(out, encoding="utf-8")
                    print(f"[saved] {p}", file=sys.stderr)
                elif args.out:
                    p = ROOT / args.out
                    p.parent.mkdir(parents=True, exist_ok=True)
                    p.write_text(out, encoding="utf-8")
                    print(f"[saved] {p}", file=sys.stderr)
                else:
                    print(out)

                summary.append({
                    "route": route,
                    "colorBars": len(data.get("colorBars") or []),
                    "structuralLines": (data.get("structuralLines") or {}).get("total"),
                    "structuralLinesByTag": (data.get("structuralLines") or {}).get("byTag"),
                    "occludedFocusRings": (data.get("occludedFocusRings") or {}).get("count"),
                    "horizontalOverflow": data.get("horizontalOverflow"),
                    "interactiveInFirstScreen": data.get("interactiveInFirstScreen"),
                    "touchUnder44": len([t for t in (data.get("touchTargets") or [])
                                         if t["h"] < 44]),
                    "stickyOcclusion": len(data.get("stickyOcclusion") or []),
                })

            if len(routes) > 1:
                print("\n=== 汇总 ===")
                print(f"{'route':<12}{'色条':>6}{'分隔线':>8}{'遮挡焦点环':>12}{'横滚':>6}{'K':>5}{'<44px':>7}")
                for s in summary:
                    print(f"{s['route']:<12}{s['colorBars']:>6}{s['structuralLines']:>8}"
                          f"{s['occludedFocusRings']:>12}{str(s['horizontalOverflow']):>6}"
                          f"{s['interactiveInFirstScreen']:>5}{s['touchUnder44']:>7}")
                total_bars = sum(s["colorBars"] for s in summary)
                total_occ = sum(s["occludedFocusRings"] for s in summary)
                print(f"\n色条合计 = {total_bars}；被遮挡焦点环合计 = {total_occ}")
                for s in summary:
                    if s["structuralLinesByTag"]:
                        print(f"  {s['route']}: {s['structuralLinesByTag']}")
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
