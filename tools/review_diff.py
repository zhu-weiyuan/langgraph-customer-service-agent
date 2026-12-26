#!/usr/bin/env python3
"""轻量级 AI 代码审核辅助脚本（零第三方依赖）。

用途：
  1. 在提交前对 git diff 做静态扫描：冲突标记、语法错误、疑似密钥、
     吞异常、危险调用、未补测试等；
  2. 输出可复制的审核结论，配合人工/Agent 逐条确认。

用法：
  python tools/review_diff.py                  # 审核当前未提交改动
  python tools/review_diff.py --staged         # 只审核暂存区
  python tools/review_diff.py --base 44fc830   # 审核 base...HEAD 的提交范围
  python tools/review_diff.py --run-tests      # 额外运行 pytest（可选）
"""
from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

SECRET_RE = re.compile(
    r"(?i)\b(api[_-]?key|secret|password|passwd|token|access[_-]?key)\b"
    r"\s*[:=]\s*['\"][A-Za-z0-9_./+=-]{16,}['\"]"
)
DANGEROUS_PATTERNS = (
    (re.compile(r"\beval\s*\("), "使用 eval()，请确认输入可信"),
    (re.compile(r"\bexec\s*\("), "使用 exec()，请确认输入可信"),
    (re.compile(r"subprocess\.[^(]*\([^)]*shell\s*=\s*True"), "subprocess 使用 shell=True"),
    (re.compile(r"verify\s*=\s*False"), "TLS 校验被关闭"),
)
SWALLOW_RE = re.compile(r"^\s*except\b.*:\s*$")
PASS_RE = re.compile(r"^\s*pass\s*$")
TODO_RE = re.compile(r"\b(TODO|FIXME|XXX)\b")
PRINT_RE = re.compile(r"^\s*print\s*\(")


def git(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args], cwd=ROOT, capture_output=True, text=True,
        encoding="utf-8", errors="replace",
    )


def added_lines_by_file(diff_text: str) -> dict[str, list[tuple[int, str]]]:
    result: dict[str, list[tuple[int, str]]] = {}
    current = None
    new_line = 0
    for raw in diff_text.splitlines():
        if raw.startswith("+++ b/"):
            current = raw[6:]
            result.setdefault(current, [])
        elif raw.startswith("@@"):
            match = re.search(r"\+(\d+)", raw)
            if match:
                new_line = int(match.group(1))
        elif current is not None:
            if raw.startswith("+") and not raw.startswith("+++"):
                result[current].append((new_line, raw[1:]))
                new_line += 1
            elif raw.startswith(" "):
                new_line += 1
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description="轻量级 git diff 代码审核")
    parser.add_argument("--base", help="比较 base...HEAD（例如上一个提交或分支基点）")
    parser.add_argument("--staged", action="store_true", help="只审核暂存区")
    parser.add_argument("--run-tests", action="store_true", help="额外运行 pytest -q")
    args = parser.parse_args()

    if args.base:
        diff_args = ["diff", "--unified=0", f"{args.base}...HEAD"]
    elif args.staged:
        diff_args = ["diff", "--cached", "--unified=0"]
    else:
        diff_args = ["diff", "HEAD", "--unified=0"]

    diff = git(*diff_args)
    if diff.returncode != 0:
        print(diff.stderr.strip() or "git diff 失败")
        return 2

    name_args = ["diff", "--name-only"] + [
        arg for arg in diff_args[1:] if not arg.startswith("--")
    ]
    files = [f for f in git(*name_args).stdout.splitlines() if f]
    added = added_lines_by_file(diff.stdout)
    blocks: list[str] = []
    warnings: list[str] = []
    infos: list[str] = []

    check = git("diff", "--check", *[a for a in diff_args if a.startswith("--") and a != "--unified=0"])
    if check.stdout.strip() or check.stderr.strip():
        warnings.append("diff 存在空白/冲突格式告警：\n" + (check.stdout + check.stderr).strip()[:800])

    changed_py = [f for f in files if f.endswith(".py") and (ROOT / f).exists()]
    for rel in changed_py:
        try:
            source = (ROOT / rel).read_text(encoding="utf-8-sig")
            compile(source, rel, "exec")
        except SyntaxError as exc:
            blocks.append(f"语法错误：{rel}:{exc.lineno}: {exc.msg}")
        except Exception as exc:
            warnings.append(f"无法读取/编译：{rel}: {exc}")

    for rel, lines in added.items():
        for idx, (lineno, text) in enumerate(lines):
            if text.startswith(("<<<<<<<", "=======", ">>>>>>>")):
                blocks.append(f"冲突标记：{rel}:{lineno}")
            if SECRET_RE.search(text):
                blocks.append(f"疑似硬编码密钥：{rel}:{lineno}")
            if rel == "tools/review_diff.py":
                continue
            for pattern, message in DANGEROUS_PATTERNS:
                if pattern.search(text):
                    warnings.append(f"{message}：{rel}:{lineno}")
            if SWALLOW_RE.match(text):
                nxt = lines[idx + 1][1] if idx + 1 < len(lines) else ""
                if PASS_RE.match(nxt):
                    warnings.append(f"吞掉异常（except + pass）：{rel}:{lineno}")
            if TODO_RE.search(text):
                infos.append(f"遗留 TODO/FIXME：{rel}:{lineno}")
            if rel.endswith(".py") and not rel.startswith("tests/") and PRINT_RE.match(text):
                infos.append(f"生产代码新增 print：{rel}:{lineno}")

    prod_changed = [f for f in files if f.startswith(("agent/", "src/", "app_")) and f.endswith(".py")]
    test_changed = [f for f in files if "test" in f.lower()]
    if prod_changed and not test_changed:
        warnings.append("修改了生产代码但未改测试：" + ", ".join(prod_changed[:5]))

    print("== AI 代码审核静态报告 ==")
    print(f"变更文件数：{len(files)}")
    print("文件：" + ", ".join(files[:20]) + (" ..." if len(files) > 20 else ""))
    for label, items in (("BLOCK", blocks), ("WARN", warnings), ("INFO", infos)):
        print(f"\n[{label}] {len(items)}")
        for item in items[:30]:
            print(f"- {item}")
        if len(items) > 30:
            print(f"- ... 其余 {len(items) - 30} 条省略")

    if args.run_tests:
        print("\n== pytest -q ==")
        pytest = subprocess.run([sys.executable, "-m", "pytest", "-q"], cwd=ROOT)
        if pytest.returncode != 0:
            blocks.append(f"pytest 失败（exit={pytest.returncode}）")

    print("\n结论：" + ("BLOCK，请先修复阻断项" if blocks else "PASS，无阻断项，请人工复核 WARN/INFO"))
    return 1 if blocks else 0


if __name__ == "__main__":
    raise SystemExit(main())
