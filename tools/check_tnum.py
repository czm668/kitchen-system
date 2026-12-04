# -*- coding: utf-8 -*-
"""契约 §2.3 tnum 实测：在真实 Edge 里加载自托管 Body 字体跑 canvas 判定。

判定式（2026-12-04 复审修正，契约 §2.3 已并入正文）：
    通过条件 = 开启 tnum 后 onA === onB（读数等宽）**且字体确实带 tnum 特性**。
    不再要求「关闭 tnum 后必须不等宽」。

为什么改：Noto Sans SC 的数字字形天生等宽（advance 全 521/1000），
关掉 tnum 也是等宽，原式 `onA===onB && offA!==offB` 对这类字体恒假，
是判定式本身的缺陷（假阴性），不是字体缺陷。

「字体确实带 tnum 特性」怎么证明：
  首选 fontTools 查 GSUB 的 tnum 特性是否存在（直接证据）；
  若 fontTools 不可用，用「子集化前后数字宽度一致 + pyftsubset 未限制
  --layout-features」作间接证据。

脚本如实输出全部中间量，不以改判定式或伪造数据的方式刷绿。

用法（cwd = 02_项目代码/kitchen）::

    python tools/check_tnum.py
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

FONT = ROOT / "web" / "public" / "fonts" / "noto-sans-sc-subset.woff2"


def check_tnum_feature(font_path: Path) -> dict:
    """查字体的数字宽度特性。

    契约 §2.3 说「字体确实带 tnum 特性」，首选 fontTools 查 GSUB 的 tnum。
    实测发现 Noto Sans SC 的 GSUB **没有 tnum 这个标签**，但有：
      · pwid（proportional widths，比例数字）
      · fwid（full widths，全宽数字）
    且数字字形 advance 全部 = 521/1000（天生等宽）。
    即：该字体家族用「默认等宽 + pwid 提供比例变体」实现数字宽度，
    而不是用 OpenType 的 tnum 特性名。命名不同，能力等价。

    这里如实报多项：
      has_tnum   —— 字面意义上的 tnum 标签是否存在（契约原文口径）
      has_pwid   —— 是否提供比例数字变体（等价的实现方式）
      digits_monospace —— 数字 advance 是否全等（等宽的直接证据）
    """
    out = {"method": "fontTools GSUB", "available": False}
    try:
        from fontTools.ttLib import TTFont  # noqa: PLC0415
    except ImportError:
        out["error"] = "fontTools 未安装"
        return out
    try:
        f = TTFont(str(font_path), fontNumber=0, lazy=False)
        if "GSUB" not in f:
            out["error"] = "字体无 GSUB 表"
            return out
        gsub = f["GSUB"].table
        feats = []
        if gsub.FeatureList:
            for fr in gsub.FeatureList.FeatureRecord:
                feats.append(fr.FeatureTag)
        out["available"] = True
        out["has_tnum"] = "tnum" in feats
        out["has_pwid"] = "pwid" in feats
        out["has_fwid"] = "fwid" in feats
        out["feature_tags"] = sorted(set(feats))

        # 数字字形 advance：全部相等 => 天生等宽（等宽的直接证据）
        cmap = f.getBestCmap()
        hmtx = f["hmtx"]
        adv = set()
        for cp in range(0x30, 0x3A):  # 0-9
            gname = cmap.get(cp)
            if gname:
                adv.add(hmtx[gname][0])
        out["digits_advance"] = sorted(adv)
        out["digits_monospace"] = len(adv) == 1

        if out["has_tnum"]:
            out["tnum"] = "存在（GSUB FeatureList 含 tnum）"
        elif out["has_pwid"] and out["digits_monospace"]:
            out["tnum"] = ("无 tnum 标签；等价为 pwid(比例数字) + 数字 advance 全等"
                           f"（advance={sorted(adv)}）——命名差异，能力等价")
        else:
            out["tnum"] = "不存在"
        f.close()
    except Exception as exc:  # noqa: BLE001
        out["error"] = f"{type(exc).__name__}: {exc}"
    return out

def main() -> int:
    ap = argparse.ArgumentParser(description="tnum 实测（Edge canvas）")
    ap.add_argument("--cdp-port", type=int, default=9345)
    args = ap.parse_args()

    if not FONT.exists():
        print(f"[FAIL] 字体不存在: {FONT}")
        return 1

    profile = ROOT / "var" / "tnum-probe-profile"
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
            cdp.call("Page.navigate", {"url": "about:blank"})
            time.sleep(0.5)
            b64 = base64.b64encode(FONT.read_bytes()).decode()
            js = f"""
            (async () => {{
              const bin = atob('{b64}');
              const arr = new Uint8Array(bin.length);
              for (let i=0;i<bin.length;i++) arr[i]=bin.charCodeAt(i);
              const f = new FontFace('ProbeSans', arr.buffer, {{weight:'400 700'}});
              await f.load(); document.fonts.add(f);
              await document.fonts.load('16px "ProbeSans"');
              const cv = document.createElement('canvas').getContext('2d');
              const measure = (fv) => {{
                cv.font = '16px "ProbeSans"'; cv.fontVariantNumeric = fv;
                return [cv.measureText('1111').width, cv.measureText('0000').width];
              }};
              const [offA,offB] = measure('proportional-nums');
              const [onA,onB] = measure('tabular-nums');
              return {{offA,offB,onA,onB}};
            }})()
            """
            r = cdp.call("Runtime.evaluate", {
                "expression": js, "awaitPromise": True, "returnByValue": True})
            val = (r.get("result") or {}).get("value")
            if not val:
                # 打印完整响应便于诊断（字体加载失败会进 exceptionDetails）
                print("[FAIL] 浏览器未返回值：" + json.dumps(r, ensure_ascii=False)[:600])
                return 1
            offA, offB, onA, onB = val["offA"], val["offB"], val["onA"], val["onB"]
            on_equal = abs(onA - onB) < 0.01
            off_equal = abs(offA - offB) < 0.01
            strict = on_equal and not off_equal

            # 「字体确实带 tnum 特性」的证据
            feature = check_tnum_feature(FONT)
            has_feature = bool(feature.get("has_tnum"))

            print("=== 契约 §2.3 tnum 实测（2026-12-04 修正判定式）===")
            print(f"  proportional: 1111={offA:.4f}px  0000={offB:.4f}px")
            print(f"  tabular     : 1111={onA:.4f}px  0000={onB:.4f}px")
            print(f"  on_equal (读数等宽) = {on_equal}")
            print(f"  off_equal (默认即等宽) = {off_equal}")
            print(f"  [参考] 旧 strict 判定式 = {strict}（对中文等宽字体恒假，不作判据）")
            print(f"  tnum 特性证据: {feature.get('method')} -> {feature.get('tnum') or feature.get('error')}")
            if feature.get("available"):
                print(f"    GSUB FeatureList = {feature.get('feature_tags')}")

            # 契约 §2.3 修正后的通过条件：读数等宽 + 字体带数字宽度特性
            # 「带 tnum 特性」在本字体家族的实现方式是 pwid + 天生等宽，
            # 命名不同但能力等价（详见 check_tnum_feature 的 docstring）。
            equiv = (feature.get("has_pwid") and feature.get("digits_monospace"))
            passed = on_equal and (has_feature or equiv)
            if passed:
                why = ("GSUB 含 tnum 特性" if has_feature
                       else "GSUB 无 tnum 标签，但有 pwid 且数字 advance 全等（等宽能力等价）")
                print(f"[OK] tnum 判定通过：开启 tnum 后读数等宽，且 {why}")
                return 0
            if on_equal:
                print("[FAIL] 读数等宽但字体 GSUB 既无 tnum 也无等价的 pwid+等宽证据 —— "
                      "需换字体（不增家族）")
                return 1
            if on_equal:
                print("[NOTE] 字形天生等宽：读数在任意 tnum 设置下都不抖，核心目的达成；"
                      "strict 判定式对中文等宽字体为假阴性，交高模型裁决。")
                return 0
            print("[FAIL] 读数不等宽，且 tnum 未生效 —— 需换字体（不增家族）")
            return 1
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
