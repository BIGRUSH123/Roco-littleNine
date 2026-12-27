"""双端（Python / Rust）关键常量集合静态一致性校验。

防止以后新增触发器、天气别名或光环计数源时只改一端、造成静默漂移。
"""

from __future__ import annotations

import re
from pathlib import Path

from backend.common.constants import WEATHER_ALIASES
from backend.engine import mechanisms
from backend.engine.battle import _SINGLE_OWNER_TRIGGERS

_PROJ = Path(__file__).resolve().parent.parent.parent
_RUST_SRC = _PROJ / "native" / "roco-core" / "src"


def _extract_brace_block(src: str, start_idx: int) -> str:
    """从 start_idx 之后第一个 '{' 开始按括号深度提取完整块内容。"""
    open_pos = src.find("{", start_idx)
    assert open_pos != -1, f"未找到 '{{'（起始偏移 {start_idx}）"
    depth = 0
    for i in range(open_pos, len(src)):
        ch = src[i]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return src[open_pos + 1 : i]
    raise AssertionError(f"括号未闭合（起始偏移 {open_pos}）")


def _extract_rust_single_owner_triggers() -> set[str]:
    src = (_RUST_SRC / "engine.rs").read_text(encoding="utf-8")
    m = re.search(r"const\s+SINGLE_OWNER_TRIGGERS\s*:\s*&\[&str\]\s*=\s*&\[(.*?)\];", src, re.S)
    assert m, "未在 engine.rs 中找到 SINGLE_OWNER_TRIGGERS 定义"
    return set(re.findall(r'"([^"]+)"', m.group(1)))


def _extract_rust_weather_aliases() -> dict[str, str]:
    src = (_RUST_SRC / "cond.rs").read_text(encoding="utf-8")
    m = re.search(r"pub\s+fn\s+normalize_weather\b", src)
    assert m, "未在 cond.rs 中找到 normalize_weather 定义"
    fn_body = _extract_brace_block(src, m.end())
    aliases: dict[str, str] = {}
    for line in fn_body.splitlines():
        am = re.search(r'(.*?)=>\s*"([^"]+)"', line)
        if not am:
            continue
        keys = re.findall(r'"([^"]+)"', am.group(1))
        canon = am.group(2)
        for k in keys:
            aliases[k] = canon
    return aliases


def _extract_rust_count_sources() -> set[str]:
    src = (_RUST_SRC / "mechanisms.rs").read_text(encoding="utf-8")
    m = re.search(r"fn\s+count_source\b", src)
    assert m, "未在 mechanisms.rs 中找到 count_source 定义"
    fn_body = _extract_brace_block(src, m.end())
    match_m = re.search(r"match\s+name\b", fn_body)
    assert match_m, "未在 count_source 中找到 match name"
    match_body = _extract_brace_block(fn_body, match_m.end())
    return set(re.findall(r'^\s{8}"([^"]+)"\s*=>', match_body, re.M))


def test_single_owner_triggers_parity():
    """Python 与 Rust 的 SINGLE_OWNER_TRIGGERS 集合应保持一致（显式白名单外零漂移）。"""
    py_set = set(_SINGLE_OWNER_TRIGGERS)
    rs_set = _extract_rust_single_owner_triggers()
    # 已知差异：pre_resolve 仅在 Python engine.py 的单宿主快路径里登记，Rust 端暂无该触发器。
    known_py_only = {"pre_resolve"}
    assert (py_set - rs_set) == known_py_only, (
        f"SINGLE_OWNER_TRIGGERS Python 独有集合漂移: py-rs={sorted(py_set - rs_set)}, expected={sorted(known_py_only)}"
    )
    assert not (rs_set - py_set), (
        f"SINGLE_OWNER_TRIGGERS Rust 独有触发器未同步到 Python: {sorted(rs_set - py_set)}"
    )


def test_weather_aliases_parity():
    """Python WEATHER_ALIASES 与 Rust cond.rs::normalize_weather 必须完全一致。"""
    rs_aliases = _extract_rust_weather_aliases()
    assert rs_aliases == WEATHER_ALIASES, (
        f"天气别名表不一致:\n  py_only={sorted(set(WEATHER_ALIASES.items()) - set(rs_aliases.items()))}"
        f"\n  rs_only={sorted(set(rs_aliases.items()) - set(WEATHER_ALIASES.items()))}"
    )


def test_count_sources_parity():
    """Python mechanisms.COUNT_SOURCES 与 Rust mechanisms.rs::count_source 必须完全一致。"""
    py_sources = set(mechanisms.COUNT_SOURCES.keys())
    rs_sources = _extract_rust_count_sources()
    assert rs_sources == py_sources, (
        f"COUNT_SOURCES 不一致:\n  py_only={sorted(py_sources - rs_sources)}"
        f"\n  rs_only={sorted(rs_sources - py_sources)}"
    )


def test_no_hardcoded_trait_branches():
    """Python/Rust 引擎代码不得残留按特定特性名或特性 ID 硬编码的分支。"""
    forbidden = (
        "盘根木", "瞳中倒影", "不死鸟", "机械变式", "焰色反应", "正模标本", "无忧无虑", "星地善良",
        "20157", "20158", "20159", "20184", "20189", "20192", "20198", "200321",
    )
    roots = [
        _PROJ / "backend" / "sim",
        _PROJ / "native" / "roco-core" / "src",
    ]
    hits: list[str] = []
    for root in roots:
        for p in sorted(root.rglob("*")):
            if not p.is_file() or p.suffix not in (".py", ".rs"):
                continue
            for idx, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1):
                code = line.split("#", 1)[0] if p.suffix == ".py" else line.split("//", 1)[0]
                stripped = code.lstrip()
                if not stripped or stripped.startswith("*"):
                    continue
                for tok in forbidden:
                    if tok in code:
                        hits.append(f"{p.relative_to(_PROJ)}:{idx}: {tok}")
    assert not hits, "检测到残留的特性硬编码分支:\n" + "\n".join(hits)
