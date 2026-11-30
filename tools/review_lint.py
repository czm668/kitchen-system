# -*- coding: utf-8 -*-
"""审查静态守卫（RL001 / RL002 / RL003）：把能机器判的审查条款钉死。

## 为什么有这些规则

审查报告 §5.2 把"静默成功"列为第一大根因：health 200 但页面 404、启动成功但
历史订单被覆盖、备份"成功"但文件没落盘。形态各异，共同点是**失败被 `pass` 吃掉**。
人审很难逐行看出"这个 pass 吞了什么"，但机器能——只要规则定得足够窄。

RL002 静态禁止 AI 输出结构出现决定类字段。RL003 检查审计 `before`/`after`
里的敏感字面量键是否被 `_MASK_KEYS` 覆盖，避免新字段绕过脱敏。

## 为什么不用通用 lint（ruff/flake8）

`BLE001` 只要求"有 noqa"，不要求写理由——于是 `# noqa: BLE001` 成了消音器，
半年后没人知道当时为什么吞。本守卫要求**注释里说清具体条件，以及为何可以吞或
如何处理**，这是通用 linter 表达不了的工程约定（口径见标准 §5.1 / §6.5）。

## 规则

| 编号 | 规则 | 级别 |
|---|---|---|
| RL001 | `except Exception/BaseException/except:` 块体只有 `pass` / `continue` / `return None`，且**没有具体可执行的吞异常理由** | 阻断 |
| RL002 | `src/kitchen/ai/` 内出现 `"approve"` / `"decision"` / `"amount"` 作为字典键（AI 有了决定权） | 阻断 |
| RL003 | 审计 `before`/`after` 的敏感字面量键未被 `_MASK_KEYS` 覆盖，或基础脱敏键被删除 | 阻断 |

**合规写法**（理由写在 except 行、块内、或上两行均可）：

    except Exception:  # noqa: BLE001 - 供应商已删，快照对比跳过
        pass

    except KeyError:
        # 首次物化时这个键本来就不存在，跳过是预期行为
        continue

**不合规**（会被拦）：

    except Exception:
        pass                    # 裸吞：出问题查不出来

    except Exception:  # noqa: BLE001
        pass                    # noqa 不是理由，只是把 linter 静音

## 用法

    python tools/review_lint.py              # 全量扫 src/，有问题退出 1
    python tools/review_lint.py --list       # 只列规则，不扫描

退出码：0 通过，1 有违规。
"""
from __future__ import annotations

import argparse
import ast
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src" / "kitchen"
AI_DIR = SRC / "ai"

#: 捕获 except 行；group(2) 是异常表达式，用来判断宽窄
EXCEPT = re.compile(r"^(\s*)except\b([^:]*):\s*(#.*)?$")
#: 单行写法：except Exception: pass
EXCEPT_INLINE = re.compile(r"^(\s*)except\b([^:]*):\s*(pass|continue|return None)\s*(#.*)?$")
#: 块体只有这些语句 = 吞掉异常
SILENT_BODY = re.compile(r"^\s*(pass|continue|return None)\s*(#.*)?$")
#: AI 护栏：这些键出现在 ai/ 的字典里，说明 AI 越权给了结论
AI_FORBIDDEN_KEY = re.compile(r"""["'](approve|decision|amount)["']\s*:""")

SENSITIVE_KEY = re.compile(
    r"password|passwd|pwd|token|secret|authorization|credential|"
    r"api[_-]?key|private[_-]?key|open[_-]?id|phone|mobile",
    re.IGNORECASE,
)
REQUIRED_MASK_KEYS = (
    "password", "passwd", "pwd", "token", "secret", "authorization",
    "credential", "api_key", "apikey", "private_key", "openid", "open_id",
    "phone", "mobile",
)

#: 注释里的"标记"本身不算理由（它们只是给别的工具看的）
_MARKERS = re.compile(
    r"noqa:\s*[A-Z0-9,\s]+|type:\s*ignore(\[[^\]]*\])?|pragma:\s*no\s*cover",
    re.IGNORECASE,
)
#: 只复述“吞掉/查不出来”或一个孤立动作，不构成可执行理由。
_GENERIC_REASON = re.compile(
    r"裸吞|静默吞|吞掉|吞异常|出问题查不出来|"
    r"^(?:这里|暂时|先|简单|直接)?(?:忽略|不处理|跳过|继续|返回\s*None|pass|noqa|"
    r"TODO|FIXME|兼容|容错|兜底|降级|双保险|旁路|正常|预期|尽力而为)"
    r"(?:异常|错误|失败|问题|处理)?[\s，。:：、-]*$|"
    r"^(?:异常|错误|失败|问题)(?:不影响|不处理|忽略|跳过|继续).*$",
    re.IGNORECASE,
)
#: 具体条件/场景 + 对应处理或影响，二者至少出现一类且整句足够具体。
_REASON_CONDITION = re.compile(
    r"已|被|不存在|缺失|没有|未|无|空|失败|异常|无效|取消|关闭|删除|清理|"
    r"重启|首次|只读|离线|旁路|网络|写器|缓存|表|字段|键|订单|菜品|供应商|"
    r"令牌|回调|任务|线程|解析|格式化|换算|回滚|重连|观测|审计|视觉|"
    r"兼容|测试|替身|收尾|关闭|档位|解码|遥测|写盘|slots?",
    re.IGNORECASE,
)
_REASON_ACTION = re.compile(
    r"跳过|继续|返回|留空|保留|降级|重试|下一轮|回滚|兜底|默认|不影响|不能|"
    r"不该|不得|拖垮|中断|炸|失败|报错|记录|日志|统一|拒绝|双保险|正常|预期|"
    r"可容忍|容忍|忽略|尽力|保持|使用|执行|抛出|兼容|仍可|也能|可用|400|401|429",
    re.IGNORECASE,
)


def _has_reason(*texts: str) -> bool:
    """注释是否给出具体、可执行的吞异常理由。

    不再把“出现任意中文”当作理由：`裸吞：出问题查不出来` 必须被拒绝。
    合规理由要能指出具体条件/场景（如“供应商已删”“网络超时”），并说明
    处理方式或影响（如“跳过快照对比”“保留缓存”）；纯标记和泛化措辞不算。
    """
    for raw in texts:
        if not raw:
            continue
        body = _MARKERS.sub("", raw).lstrip("# ").strip(" \t-–—:：")
        if not body or _GENERIC_REASON.search(body):
            continue
        cjk = len(re.findall(r"[\u4e00-\u9fff]", body))
        if cjk >= 4 and _REASON_CONDITION.search(body) and _REASON_ACTION.search(body):
            return True
        words = re.findall(r"[A-Za-z0-9]+", body)
        if len(words) >= 3 and len(re.sub(r"[^A-Za-z0-9]", "", body)) >= 12:
            return True
    return False


def _is_broad(expr: str) -> bool:
    """只在"宽异常"上要求写理由。

    `except (TypeError, ValueError)` 这类**收窄**写法是标准推荐的修法（§6.5），
    它已经把异常域限定住了，不该再要求解释——否则守卫会变成噪音，最后被绕过。
    """
    bare = expr.strip()
    if not bare:                      # bare except:
        return True
    if bare.startswith("("):          # 元组：含 Exception 才算宽
        return bool(re.search(r"\b(?:Base)?Exception\b", bare))
    head = bare.split()[0]            # 去掉 "as exc"
    return head in ("Exception", "BaseException")


def _comments_near(lines: list[str], idx: int, indent: int,
                   body: list[tuple[int, str]]) -> list[str]:
    """取所有可能解释"为什么可以吞"的注释位置。"""
    found: list[str] = []
    line = lines[idx]
    if "#" in line:
        found.append(line.split("#", 1)[1])
    # 块体内部注释（比 except 缩进更深的注释行）
    for nxt in lines[idx + 1:]:
        if not nxt.strip():
            continue
        if len(nxt) - len(nxt.lstrip()) <= indent:
            break
        if nxt.lstrip().startswith("#"):
            found.append(nxt.lstrip()[1:])
    # 块体语句的行尾注释：continue  # 坏值跳过
    for _, stmt in body:
        if "#" in stmt:
            found.append(stmt.split("#", 1)[1])
    # 上方两行（常见写法：在 try 前解释为什么会抛）
    for prev in reversed(lines[max(0, idx - 2):idx]):
        if prev.strip().startswith("#"):
            found.append(prev.strip()[1:])
    return found


def lint_swallow(path: Path) -> list[str]:
    """RL001：静默吞异常且没写理由。"""
    issues: list[str] = []
    lines = path.read_text(encoding="utf-8").splitlines()
    rel = path.relative_to(ROOT)

    for idx, line in enumerate(lines):
        stripped = line.lstrip()
        if stripped.startswith("#"):
            continue

        m = EXCEPT_INLINE.match(line)
        if m:
            indent, expr = len(m.group(1)), m.group(2)
            stmt, note = m.group(3), m.group(4) or ""
            reasons = [note, *_comments_near(lines, idx, indent, [(idx + 2, stmt)])]
            if _is_broad(expr) and not _has_reason(*reasons):
                issues.append(
                    f"{rel}:{idx + 1} RL001 宽异常静默吞掉（单行 {stmt}）缺理由"
                    f" —— {stripped[:70]}")
            continue

        m = EXCEPT.match(line)
        if not m:
            continue
        indent, expr = len(m.group(1)), m.group(2)
        if not _is_broad(expr):
            continue

        # 收集块体：缩进大于 except 的连续行；空行与注释行不算语句
        body: list[tuple[int, str]] = []
        for off, nxt in enumerate(lines[idx + 1:], start=idx + 2):
            if not nxt.strip():
                continue
            if len(nxt) - len(nxt.lstrip()) <= indent:
                break
            if nxt.lstrip().startswith("#"):
                continue
            body.append((off, nxt))
            # 只可能吞异常的形态：第一条语句就 pass/continue/return None
            if len(body) > 1:
                break

        if len(body) == 1 and SILENT_BODY.match(body[0][1]):
            if not _has_reason(*_comments_near(lines, idx, indent, body)):
                issues.append(
                    f"{rel}:{idx + 1} RL001 宽异常静默吞掉（块体只有 "
                    f"{body[0][1].strip()}）缺理由 —— {stripped[:70]}")
    return issues


def lint_ai_keys(path: Path) -> list[str]:
    """RL002：AI 输出结构里出现决定类字段（六护栏"只出建议"）。"""
    issues: list[str] = []
    rel = path.relative_to(ROOT)
    for no, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if line.lstrip().startswith("#"):
            continue
        m = AI_FORBIDDEN_KEY.search(line)
        if m:
            issues.append(
                f"{rel}:{no} RL002 AI 输出出现决定类键 {m.group(1)!r}"
                f"（护栏：只出建议，不改业务状态）—— {line.strip()[:70]}")
    return issues


def _display(path: Path) -> str:
    try:
        return str(path.relative_to(ROOT))
    except ValueError:
        return str(path)


def _load_mask_keys() -> tuple[tuple[str, ...], list[str]]:
    path = SRC / "api" / "audit.py"
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except (OSError, SyntaxError) as exc:
        return (), [f"{_display(path)} RL003 无法解析审计模块：{exc}"]
    for node in tree.body:
        if not isinstance(node, ast.Assign):
            continue
        if not any(isinstance(t, ast.Name) and t.id == "_MASK_KEYS" for t in node.targets):
            continue
        try:
            value = ast.literal_eval(node.value)
        except (ValueError, TypeError):
            return (), [f"{_display(path)}:{node.lineno} RL003 _MASK_KEYS 必须是字面量元组"]
        if not isinstance(value, (tuple, list)) or not all(isinstance(v, str) for v in value):
            return (), [f"{_display(path)}:{node.lineno} RL003 _MASK_KEYS 必须是字符串序列"]
        keys = tuple(v.lower() for v in value)
        missing = [key for key in REQUIRED_MASK_KEYS if key not in keys]
        if missing:
            return keys, [
                f"{_display(path)}:{node.lineno} RL003 基础脱敏键缺失：{', '.join(missing)}"
            ]
        return keys, []
    return (), [f"{_display(path)} RL003 找不到 _MASK_KEYS"]


def _literal_keys(node: ast.AST) -> list[tuple[str, int]]:
    found: list[tuple[str, int]] = []
    if isinstance(node, ast.Dict):
        for key, value in zip(node.keys, node.values):
            if isinstance(key, ast.Constant) and isinstance(key.value, str):
                found.append((key.value, key.lineno))
            found.extend(_literal_keys(value))
    elif isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        for item in node.elts:
            found.extend(_literal_keys(item))
    elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "dict":
        for keyword in node.keywords:
            if keyword.arg:
                found.append((keyword.arg, keyword.lineno))
            found.extend(_literal_keys(keyword.value))
    return found


def lint_audit_payload(path: Path, mask_keys: tuple[str, ...]) -> list[str]:
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except (OSError, SyntaxError) as exc:
        return [f"{_display(path)} RL003 无法解析文件：{exc}"]
    issues: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        direct_record = (
            isinstance(func, ast.Attribute) and func.attr == "record"
            and isinstance(func.value, (ast.Name, ast.Attribute))
            and (isinstance(func.value, ast.Name) and func.value.id == "audit"
                 or isinstance(func.value, ast.Attribute) and func.value.attr == "audit")
        )
        audit_helper = isinstance(func, ast.Name) and func.id == "_audit"
        if not (direct_record or audit_helper):
            continue
        for keyword in node.keywords:
            if keyword.arg not in {"before", "after"}:
                continue
            for key, lineno in _literal_keys(keyword.value):
                lowered = key.lower()
                if SENSITIVE_KEY.search(lowered) and not any(mark in lowered for mark in mask_keys):
                    issues.append(
                        f"{_display(path)}:{lineno} RL003 审计敏感键 {key!r} 未被 _MASK_KEYS 覆盖"
                    )
    return issues


def lint() -> list[str]:
    if not SRC.is_dir():
        return [f"找不到 {SRC}"]
    issues: list[str] = []
    mask_keys, mask_issues = _load_mask_keys()
    issues.extend(mask_issues)
    for path in sorted(SRC.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        issues.extend(lint_swallow(path))
        if AI_DIR in path.parents:
            issues.extend(lint_ai_keys(path))
        if mask_keys:
            issues.extend(lint_audit_payload(path, mask_keys))
    return issues


RULES = {
    "RL001": "静默吞异常必须写具体可执行理由（禁止裸 pass / 裸 noqa / 泛化中文）",
    "RL002": "AI 输出禁止出现 approve / decision / amount 键（AI 护栏）",
    "RL003": "审计敏感键必须被 _MASK_KEYS 覆盖",
}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="审查静态守卫（RL001 / RL002 / RL003）")
    parser.add_argument("--list", action="store_true", help="只打印规则清单")
    args = parser.parse_args(argv)

    if args.list:
        for rid, desc in RULES.items():
            print(f"{rid}: {desc}")
        return 0

    issues = lint()
    if issues:
        print(f"review_lint: {len(issues)} 处违规（口径见 docs/15_代码审查标准与流程.md §5）\n")
        for item in issues:
            print(f"  {item}")
        print("\n修法：收窄异常并写清理由；AI 不输出决定类键；审计敏感键加入 _MASK_KEYS。")
        return 1

    print(f"review_lint: OK（RL001/RL002/RL003 共 {len(RULES)} 条规则，src/ 全量通过）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
