# -*- coding: utf-8 -*-
"""P1-10 表格行分隔线自查工具（契约 §15.1）。

为什么需要单独的工具：
  第 6 步复审 P0-3 的门禁只数 `border-top` / `border-left`，而**表格行分隔线
  是 `border-bottom`** —— 所以表格页的门禁恒为 0~1（orders 1 / tickets 0 /
  recipes 0 / finance 0）。这不是「达标」，是**门禁根本不约束表格**。
  契约 §15.1 已补正：表格页另按「可见行数 = 行分隔线数」自查。

本工具对每个表格区域给出**两个数字** + 分组装饰检测：

  1) 可见行数 visibleRows
     = 表格里实际渲染出来的行（tbody tr / .table.cards tr），排除
       · 空态行（单行 colspan 承载「暂无数据」）
       · display:none / visibility:hidden 的行
       · 高度为 0 的行

  2) 行分隔线数 rowSeparators
     = **用于区分行**的 border-bottom 线条数（实际渲染出来的线段，不是样式声明数）：
       · 只算 tbody 内 tr 的 td/th 上的 border-bottom
       · 排除表头 th 的 border-bottom（表头线不是行分隔线）
       · 排除最后一行的 border-bottom（末行下方无线）
       · 排除 .table.cards 模式下的卡片自身描边（卡片化后没有行分隔线）

  3) 分组装饰检测 groupDecoration
     契约要求「行分隔线**只允许**用于区分行；禁止用行分隔线做分组装饰；
     分组一律用 --surface-1 抬升 + --sp-5 留白」。
     检测方式：
       a) 统计「行分隔线的颜色不是 --line」的行数
          —— 用语义色/主色画行线 = 拿行线做分组装饰的典型特征
       b) 统计「连续行之间有额外上边框（border-top）的组起始行」
          —— 组起始行通常需要一条更醒目的线来标记分组
       c) 统计「行背景被抬升（--surface-1 等非透明底）的行」
          —— 分组若正确实现，应由背景抬升+留白承担，此时行线应仅用于区分行

  4) 截图（表格区域裁图），供人工复核「有没有用行线做分组」

宽度两种都测：
  · 375px  —— 窄屏卡片化（.table.cards），行分隔线不渲染
  · 1024px —— 宽屏真表格，行分隔线正常渲染

用法（cwd = 02_项目代码/kitchen，服务需在 8848）::

    python tools/table_row_lines.py --routes orders,tickets,recipes,finance,compliance \
        --widths 375,1024 --out-dir docs/ui-probe/table-rows

    # control 的两张表只在专家模式渲染（第一张还要求 demoEnabled + demo_map）：
    python tools/table_row_lines.py --routes control --widths 375,1024 \
        --expert-routes control --out-dir docs/ui-probe/table-rows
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

PROBE_JS = r"""
(() => {
  const LINE_TOKENS = ['--line'];
  const res = [];

  const resolve = (v) => {
    if (!v) return 'transparent';
    const m = String(v).match(/rgba?\(([^)]+)\)/);
    if (m) {
      const p = m[1].split(',').map((x) => parseFloat(x));
      if (p.length >= 4 && p[3] === 0) return 'transparent';
      return m[0];
    }
    return String(v);
  };

  // 拿到 --line 的实际计算值（取表格里任一 --line 边框色作参照）
  let lineColor = null;
  const probe = document.createElement('div');
  probe.style.cssText = 'position:absolute;visibility:hidden;border-top:1px solid var(--line)';
  document.body.appendChild(probe);
  lineColor = getComputedStyle(probe).borderTopColor;
  probe.remove();

  const isTransparent = (c) => c === 'transparent' || c === 'rgba(0, 0, 0, 0)';

  document.querySelectorAll('table').forEach((tbl) => {
    const tRect = tbl.getBoundingClientRect();
    const cardsMode = tbl.classList.contains('cards');
    const rows = Array.from(tbl.querySelectorAll('tbody tr'));
    const heads = Array.from(tbl.querySelectorAll('thead tr'));

    // --- 1) 可见行 ---
    const visible = [];
    const skipped = [];
    rows.forEach((tr, i) => {
      const cs = getComputedStyle(tr);
      const r = tr.getBoundingClientRect();
      const cells = Array.from(tr.children);
      const isEmptyState = cells.length === 1 && cells[0].hasAttribute('colspan');
      if (isEmptyState) {
        skipped.push({ index: i, reason: 'empty-state-colspan',
                       text: (tr.textContent || '').trim().slice(0, 24) });
        return;
      }
      if (cs.display === 'none' || cs.visibility === 'hidden') {
        skipped.push({ index: i, reason: 'display-none' });
        return;
      }
      if (r.height < 1) {
        skipped.push({ index: i, reason: 'zero-height' });
        return;
      }
      visible.push({ tr: tr, index: i, height: r.height });
    });
    // 每行高度最小值：§3 DataTable 要求行高 ≥44px（<768 ≥48px）。
    // 平均值会掩盖个别矮行，故单独给出最小行高（仅统计可见行）。
    const rowHeights = visible.map((v) => v.height);
    const rowHeightMin = rowHeights.length
      ? Math.round(Math.min(...rowHeights)) : null;
    const rowHeightMax = rowHeights.length
      ? Math.round(Math.max(...rowHeights)) : null;

    // --- 2) 行分隔线 ---
    // 关键：`.table { border-collapse: collapse }` —— 相邻单元格的 border-bottom
    // **塌缩成一条线**。所以不能按「有多少个单元格声明了 border-bottom」计数
    // （一行 4 列就会数出 4 条，而实际只画 1 条）。
    // 正确做法：按**渲染出来的独立线段**计数 ——
    //   同一行内，若相邻单元格的 border-bottom 颜色与宽度相同，
    //   它们塌缩为一条线，只记 1 次。
    //   判据：沿该行的单元格序列扫描，只有当「当前格的下边框」与
    //   「前一个格的下边框」在 (宽度, 颜色) 上不同、或前一个格没有下边框时，
    //   才算一条新的线段。
    let separators = 0;
    let nonLineSeparators = 0;
    const sepDetail = [];
    visible.forEach((v, vi) => {
      const tr = v.tr;
      const cells = Array.from(tr.children);
      const isLast = (vi === visible.length - 1);
      if (isLast) return;                 // 末行下方无线

      let prevKey = null;
      cells.forEach((cell, ci) => {
        const cs = getComputedStyle(cell);
        const bb = parseFloat(cs.borderBottomWidth) || 0;
        const bStyle = cs.borderBottomStyle;
        if (!(bb > 0 && bStyle !== 'none') || isTransparent(cs.borderBottomColor)) {
          prevKey = null;                 // 前一格无线，本格自成一段
          return;
        }
        const key = cs.borderBottomWidth + '|' + resolve(cs.borderBottomColor);
        if (key === prevKey) return;      // 与前一格塌缩为同一条线
        prevKey = key;

        separators += 1;
        const isLine = resolve(cs.borderBottomColor) === resolve(lineColor);
        if (!isLine) nonLineSeparators += 1;
        sepDetail.push({
          rowIndex: v.index, cellIndex: ci,
          tag: cell.tagName.toLowerCase(),
          cls: String(cell.className || '').slice(0, 30),
          width: cs.borderBottomWidth, color: cs.borderBottomColor,
          isLineColor: isLine,
        });
      });
    });

    // --- 3) 分组装饰检测 ---
    // (a) 组起始行：连续行之间有额外的 border-top
    let groupStartRows = 0;
    const groupStarts = [];
    visible.forEach((v, vi) => {
      if (vi === 0) return;
      const prev = visible[vi - 1].tr;
      const prevCells = Array.from(prev.children);
      const curCells = Array.from(v.tr.children);
      // 上一行末格有 border-bottom（常规行分隔线）不算分组
      // 若「当前行首格有 border-top 且 上一行末格没有 border-bottom」，
      // 说明是靠一条额外的上边框来标记分组起点
      const prevHasBottom = prevCells.some((c) => {
        const cs = getComputedStyle(c);
        return (parseFloat(cs.borderBottomWidth) || 0) > 0 &&
               cs.borderBottomStyle !== 'none';
      });
      const curHasTop = curCells.some((c) => {
        const cs = getComputedStyle(c);
        return (parseFloat(cs.borderTopWidth) || 0) > 0 &&
               cs.borderTopStyle !== 'none' &&
               resolve(cs.borderTopColor) !== resolve(lineColor);
      });
      if (curHasTop && !prevHasBottom) {
        groupStartRows += 1;
        groupStarts.push({ rowIndex: v.index });
      }
    });

    // (b) 背景抬升行（分组若正确实现应由它承担）
    const raisedRows = visible.filter((v) => {
      const cs = getComputedStyle(v.tr);
      return !isTransparent(cs.backgroundColor) &&
             cs.backgroundColor !== 'rgba(0, 0, 0, 0)';
    }).length;

    res.push({
      tableClass: String(tbl.className || '').slice(0, 40),
      cardsMode,
      tableRect: { x: Math.round(tRect.x), y: Math.round(tRect.y),
                   w: Math.round(tRect.width), h: Math.round(tRect.height) },
      headerRows: heads.length,
      totalRows: rows.length,
      visibleRows: visible.length,
      rowHeightMin,
      rowHeightMax,
      skippedRows: skipped,
      rowSeparators: separators,
      nonLineSeparators,
      groupStartRows,
      groupStarts,
      raisedRows,
      separatorDetail: sepDetail.slice(0, 40),
      lineColorRef: lineColor,
    });
  });

  return res;
})()
"""

# 全站 <table> 形态普查（静态源码口径，用于证明行线逻辑的覆盖度）
TABLE_SOURCE_SCAN = r"""
(() => {
  // 运行时不可见源码，故此处只做 DOM 侧的形态统计：
  // 每个 table 是否带 cards 类（决定窄屏是否卡片化）。
  // 覆盖度结论需结合源码侧清单（见交付文档「表格形态普查」表）。
  const out = {cards: 0, plain: 0, plainTables: []};
  document.querySelectorAll('table').forEach((t) => {
    if (t.classList.contains('cards')) out.cards += 1;
    else {
      out.plain += 1;
      out.plainTables.push({
        aria: (t.getAttribute('aria-label') || '').slice(0, 40),
        cls: String(t.className || '').slice(0, 30),
        rows: t.querySelectorAll('tbody tr').length,
      });
    }
  });
  return out;
})()
"""


def main() -> int:
    ap = argparse.ArgumentParser(description="表格行分隔线自查")
    ap.add_argument("--base", default="http://127.0.0.1:8848")
    ap.add_argument("--routes", default="orders,tickets,recipes,finance,compliance")
    ap.add_argument("--widths", default="375,1024")
    ap.add_argument("--theme", default="light", choices=("light", "dark"))
    ap.add_argument("--expert-routes", default="",
                    help="以专家模式探针的路由（逗号分隔）：先置 localStorage "
                         "kitchen.expert=1 再导航，并展开页面内折叠区（details）。"
                         "control 的两张表只在专家模式渲染，故需此开关")
    ap.add_argument("--cdp-port", type=int, default=9600)
    ap.add_argument("--out-dir", default="docs/ui-probe/table-rows")
    ap.add_argument("--shot-dir", default="")
    args = ap.parse_args()

    routes = [x.strip() for x in args.routes.split(",") if x.strip()]
    widths = [int(x) for x in args.widths.split(",") if x.strip()]
    expert_routes = {x.strip() for x in args.expert_routes.split(",") if x.strip()}

    out_dir = ROOT / args.out_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    shot_dir = (ROOT / args.shot_dir) if args.shot_dir else None
    if shot_dir:
        shot_dir.mkdir(parents=True, exist_ok=True)

    profile = ROOT / "var" / f"table-rows-profile-{args.cdp_port}"
    profile.mkdir(parents=True, exist_ok=True)
    proc = subprocess.Popen(
        [EDGE, "--headless=new", "--disable-gpu", "--no-first-run",
         "--no-default-browser-check", "--disable-sync",
         f"--remote-debugging-port={args.cdp_port}",
         f"--user-data-dir={profile}", "about:blank"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    summary = []
    try:
        cdp = CDP(_wait_cdp(args.cdp_port))
        try:
            cdp.call("Page.enable")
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

            for width in widths:
                cdp.call("Emulation.setDeviceMetricsOverride", {
                    "width": width, "height": 900,
                    "deviceScaleFactor": 1, "mobile": width < 768})
                if width < 768:
                    cdp.call("Emulation.setTouchEmulationEnabled", {
                        "enabled": True, "maxTouchPoints": 1})
                else:
                    cdp.call("Emulation.setTouchEmulationEnabled", {"enabled": False})

                for route in routes:
                    expert = route in expert_routes
                    # control 的两张表都在专家模式下才渲染：这是产品自身的视图开关
                    # （localStorage kitchen.expert），不是 DOM 注入。必须在导航前设置，
                    # 组件挂载时才会读到。
                    cdp.call("Runtime.evaluate", {
                        "expression": "localStorage.setItem('kitchen.expert','"
                                      + ("1" if expert else "0") + "')",
                        "returnByValue": True})
                    cdp.call("Page.navigate", {
                        "url": f"{args.base}/?autologin&theme={args.theme}#/{route}"})
                    time.sleep(2.6)
                    if expert:
                        # 判据表在折叠的 <details> 里；展开是用户在页面上的正常操作，
                        # 不展开则表格 rect=0、所有行被判 zero-height，等于没测。
                        cdp.call("Runtime.evaluate", {
                            "expression": "document.querySelectorAll('details')"
                                          ".forEach((d) => { d.open = true; })",
                            "returnByValue": True})
                        time.sleep(0.4)
                    r = cdp.call("Runtime.evaluate", {"expression": PROBE_JS,
                                  "returnByValue": True})
                    tables = (r.get("result") or {}).get("value") or []
                    r3 = cdp.call("Runtime.evaluate", {"expression": TABLE_SOURCE_SCAN,
                                  "returnByValue": True})
                    shape = (r3.get("result") or {}).get("value") or {}

                    # 表格区截图
                    shot_name = None
                    if shot_dir and tables:
                        big = max(tables, key=lambda t: t["visibleRows"])
                        rect = big["tableRect"]
                        try:
                            # 表格常在**嵌套滚动容器**内（.panel-body.tight.scroll），
                            # 视口外的部分截不到。先把表格滚到视口内再截。
                            cdp.call("Runtime.evaluate", {
                                "expression": f"""
                                  (() => {{
                                    const t = document.querySelectorAll('table');
                                    let best = null;
                                    t.forEach(x => {{
                                      const r = x.getBoundingClientRect();
                                      const rows = x.querySelectorAll('tbody tr').length;
                                      if (!best || rows > best.rows) best = {{el: x, rows: rows}};
                                    }});
                                    if (best) best.el.scrollIntoView({{block: 'center'}});
                                    return best ? best.rows : 0;
                                  }})()
                                """})
                            time.sleep(0.5)
                            r2 = cdp.call("Runtime.evaluate", {"expression": PROBE_JS,
                                      "returnByValue": True})
                            tables2 = (r2.get("result") or {}).get("value") or []
                            big = max(tables2, key=lambda t: t["visibleRows"]) if tables2 else big
                            rect = big["tableRect"]
                            shot = cdp.call("Page.captureScreenshot", {"format": "png"})
                            from PIL import Image
                            im = Image.open(io.BytesIO(base64.b64decode(shot["data"]))).convert("RGB")
                            # 表格可能延伸到视口外（滚动容器内），必须先夹到画面范围内
                            cx0 = max(0, rect["x"] - 4)
                            cy0 = max(0, rect["y"] - 4)
                            cx1 = min(im.width, rect["x"] + rect["w"] + 4)
                            cy1 = min(im.height, rect["y"] + rect["h"] + 4)
                            if cx1 > cx0 and cy1 > cy0:
                                crop = im.crop((cx0, cy0, cx1, cy1))
                                fn = f"{route}-w{width}-table.png"
                                crop.save(shot_dir / fn)
                                shot_name = fn
                        except Exception as exc:
                            print("  [warn] 截图失败:", exc)

                    out = {
                        "route": route, "width": width, "theme": args.theme,
                        "tables": tables,
                        "tableShape": shape,
                        "totals": {
                            "visibleRows": sum(t["visibleRows"] for t in tables),
                            "rowSeparators": sum(t["rowSeparators"] for t in tables),
                            "nonLineSeparators": sum(t["nonLineSeparators"] for t in tables),
                            "groupStartRows": sum(t["groupStartRows"] for t in tables),
                            "raisedRows": sum(t["raisedRows"] for t in tables),
                            "rowHeightMin": (min((t["rowHeightMin"] for t in tables
                                                  if t["rowHeightMin"] is not None),
                                                 default=None)),
                        },
                        "screenshot": shot_name,
                    }
                    p = out_dir / f"{route}-w{width}.json"
                    p.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
                    tt = out["totals"]
                    summary.append((route, width, tt, len(tables)))
                    note = ""
                    if not tables:
                        note = ("  <-- 该宽度下**无表格渲染**"
                                "（数据态/条件分支未满足），本项未覆盖")
                    print(f"  {route:<12} w={width:<5} 表数={len(tables)} "
                          f"(cards {shape.get('cards', 0)} / 非cards {shape.get('plain', 0)}) "
                          f"可见行数={tt['visibleRows']:<4} 行分隔线={tt['rowSeparators']:<4} "
                          f"非--line行线={tt['nonLineSeparators']:<3} "
                          f"分组起始行={tt['groupStartRows']:<3} 背景抬升行={tt['raisedRows']} "
                          f"最小行高={tt['rowHeightMin']}{note}")
        finally:
            cdp.close()
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()

    print("\n=== 汇总（判定标准：行分隔线数 <= 可见行数；无用行线做分组）===")
    bad = 0
    for route, width, tt, ntab in summary:
        ok = tt["rowSeparators"] <= tt["visibleRows"]
        grp = tt["groupStartRows"] == 0 and tt["nonLineSeparators"] == 0
        if not (ok and grp):
            bad += 1
        print(f"  {route:<12} w={width:<5} 行线={tt['rowSeparators']:<4} 行={tt['visibleRows']:<4} "
              f"{'OK' if ok else 'FAIL(行线>行数)':<16} "
              f"分组装饰: {'无' if grp else '有!'}")
    print(f"\n  不合规项: {bad}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
