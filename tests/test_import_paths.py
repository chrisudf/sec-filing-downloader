# -*- coding: utf-8 -*-
"""全仓库所有 `from app... import ...` / `import app...` 都要指向真实存在的模块和名字。

函数体里的延迟导入（常见于 try/except 里，失败只记一条日志）平时不会被执行到：模块搬家后
旧路径留在那里，测试照样绿、线上悄悄少一块功能。这里按语法树逐条核对，不执行任何代码。
"""
from __future__ import annotations

import ast
import importlib
import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
DIRS = ("app", "valuation", "scripts", "tests")


def _sources():
    for d in DIRS:
        yield from sorted((ROOT / d).rglob("*.py"))
    yield ROOT / "conftest.py"


def _app_imports(path: Path):
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    pkg = ".".join(path.relative_to(ROOT).with_suffix("").parts[:-1])
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            if node.level:                       # 相对导入：换算成绝对路径
                base = pkg.split(".")[: len(pkg.split(".")) - node.level + 1]
                mod = ".".join(base + ([node.module] if node.module else []))
            else:
                mod = node.module or ""
            if mod == "app" or mod.startswith("app."):
                yield node.lineno, mod, [a.name for a in node.names]
        elif isinstance(node, ast.Import):
            for a in node.names:
                if a.name == "app" or a.name.startswith("app."):
                    yield node.lineno, a.name, []


CASES = [(p, line, mod, names) for p in _sources() for line, mod, names in _app_imports(p)]


@pytest.mark.parametrize("path,line,mod,names", CASES,
                         ids=[f"{p.relative_to(ROOT).as_posix()}:{ln}" for p, ln, _, _ in CASES])
def test_app_import_resolves(path, line, mod, names):
    assert importlib.util.find_spec(mod) is not None, f"{mod} 不存在"
    if not names:
        return
    m = importlib.import_module(mod)
    for n in names:
        if n == "*" or hasattr(m, n):
            continue
        assert importlib.util.find_spec(f"{mod}.{n}") is not None, f"{mod} 里没有 {n}"


def test_cases_found():
    # 防止上面的收集逻辑出错、一条都没核对就全绿
    assert len(CASES) > 100
