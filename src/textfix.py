"""BOSS 页面文本修正。

BOSS 直聘用自定义字体（kanzhun-mix）重绘数字：DOM 里存的不是 "15"，
而是私用区字符 U+E031..U+E03A。不还原的话，薪资读出来是 "-K·薪"，
打分和复盘全都不准。

实测映射（2026-12-03，15 张卡交叉验证）：
    U+E031 → 0, U+E032 → 1, ... U+E03A → 9
"""

from __future__ import annotations

PUA_BASE = 0xE031
PUA_END = 0xE03A


def decode_pua(s: str) -> str:
    """把私用区数字字符还原成 0-9；不认识的私用区字符记为 '?'，不瞎猜。"""
    if not s:
        return s or ""
    out = []
    for ch in s:
        c = ord(ch)
        if PUA_BASE <= c <= PUA_END:
            out.append(str(c - PUA_BASE))
        elif 0xE000 <= c <= 0xF8FF:
            out.append("?")
        else:
            out.append(ch)
    return "".join(out)


def has_pua(s: str) -> bool:
    return any(0xE000 <= ord(ch) <= 0xF8FF for ch in (s or ""))
