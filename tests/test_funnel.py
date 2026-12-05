#!/usr/bin/env python3
"""曝光台账离线自测：不连浏览器，只验证"重复率算得对不对"。

    .venv/bin/python tests/test_funnel.py
"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import cdp_run  # noqa: E402


def _card(jobid: str, title: str = "AI产品经理", applied: bool = False) -> dict:
    return {"jobid": jobid, "title": title, "company": "某公司", "applied": applied}


def test_kinds() -> None:
    r = cdp_run.CdpRunner(dataset="t")
    # 历史里投过 1 个
    r.hist_seen = {"j1"}
    r.hist_legacy = {cdp_run._legacy_key("老岗位", "老公司")}

    assert r._note_exposed(_card("j1"), "j1", "") == "dup_history"
    # BOSS 标记优先于本地记录：卡片上有「已沟通」就是投过，不需要再查历史
    assert r._note_exposed(_card("j2", applied=True), "j2", "") == "boss_applied"
    # 本轮刚处理过的，滚动后又翻回来 → 本轮重复，不算历史
    r.acted_keys.add("j3")
    assert r._note_exposed(_card("j3"), "j3", "") == "dup_session"
    lk = cdp_run._legacy_key("老岗位", "老公司")
    assert r._note_exposed(_card("", "老岗位"), "", lk) == "dup_history"
    # 全新
    assert r._note_exposed(_card("j9"), "j9", "") == "new"
    # 同一张卡再记一次不会重复计数
    assert r._note_exposed(_card("j9"), "j9", "") == "new"

    st = r.exposure_stats()
    assert st["exposed"] == 5, st
    assert st["new"] == 1 and st["dup"] == 4, st
    assert st["dup_rate"] == 0.8, st
    assert st["per_new"] == 5.0, st
    print("✓ 分类与重复率计算正确", st["exposed"], st["dup_rate"])


def test_acted_beats_history() -> None:
    """本轮处理过的岗位，之后又出现在推荐流里，应记为本轮重复而不是历史重复。"""
    r = cdp_run.CdpRunner(dataset="t")
    r.hist_seen = {"j1"}
    r.acted_keys.add("j1")
    assert r._note_exposed(_card("j1"), "j1", "") == "dup_session"
    print("✓ 本轮重复优先于历史重复")


def test_save() -> None:
    with tempfile.TemporaryDirectory() as td:
        old = cdp_run.REPORT_DIR
        cdp_run.REPORT_DIR = Path(td)
        try:
            r = cdp_run.CdpRunner(dataset="t")
            r._note_exposed(_card("j1"), "j1", "")
            r._note_exposed(_card("j2", applied=True), "j2", "")
            st = r.save_stats()
            f = Path(st["file"])
            assert f.exists() and f.parent.name == "funnel", st
            on_disk = json.loads(f.read_text(encoding="utf-8"))
            assert on_disk["exposed"] == 2 and on_disk["new"] == 1
            agg = cdp_run._funnel_total()
            assert agg["runs"] == 1 and agg["exposed"] == 2, agg
        finally:
            cdp_run.REPORT_DIR = old
    print("✓ 落盘与累计聚合正确")


if __name__ == "__main__":
    test_kinds()
    test_acted_beats_history()
    test_save()
    print("全部通过")
