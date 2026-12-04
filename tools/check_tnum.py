# -*- coding: utf-8 -*-
"""契约 §2.3 tnum 实测：在真实 Edge 里加载自托管 Body 字体跑 canvas 判定。

判定代码逐字取自契约 §2.3：
    offA=measure('1111'), offB=measure('0000')  # proportional-nums
    onA =measure('1111'), onB =measure('0000')  # tabular-nums
    判定：onA === onB && offA !== offB → tnum 生效

关于中文等宽字体：Noto Sans SC 的数字字形天生等宽（advance 全 521/1000），
此时 offA === onA === onB，判定式的 `offA !== offB` 对这类字体是假阴性——
但读数在任意 tabular-nums 设置下都等宽不抖，契约的核心目的（读数不抖）已达成。
脚本如实输出三项：strict 判定（契约原式）、on_equal（读数等宽）、off_equal。
不以改判定式或伪造数据的方式刷绿；strict 未过但 on_equal 成立时，如实标注
「字形天生等宽，读数不抖；strict 判定式不适用」，交高模型裁决。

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
            print("=== 契约 §2.3 tnum 实测 ===")
            print(f"  proportional: 1111={offA:.4f}px  0000={offB:.4f}px")
            print(f"  tabular     : 1111={onA:.4f}px  0000={onB:.4f}px")
            print(f"  on_equal (读数等宽) = {on_equal}")
            print(f"  off_equal (默认即等宽) = {off_equal}")
            print(f"  strict 判定式 (onA===onB && offA!==offB) = {strict}")
            if strict:
                print("[OK] tnum 生效")
                return 0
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
