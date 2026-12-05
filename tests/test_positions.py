"""判据 22：一次配 5 个岗位（SPEC 15）。

纯函数测试：不连浏览器、不调模型。真页面干跑的数字在 PLAN 12.13。

必须成立的契约：
1. 上限 5，优先级 user > profile > ai；
2. profile 前 2 个方向必须在卡上（不一定都是 source=profile，用户先写过的算数）；
3. roles 只是 positions 的派生，不许两边不一致；
4. 老卡（只有 roles）读出来就自动迁移，confirmed 也迁；
5. 删光卡不会被旧 roles 复活；用户删过的预设不会被 autofill 补回来；
6. AI 精配五条校验；7. 搜索计划按卡展开，各搜各的城市。

    python tests/test_positions.py
"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src import goal, searchplan  # noqa: E402

OK = 0
FAIL = 0


def chk(name: str, cond: bool, detail: str = "") -> None:
    global OK, FAIL
    if cond:
        OK += 1
        print(f"  ✓ {name}")
    else:
        FAIL += 1
        print(f"  ✗ {name}  {detail}")


def names(g: dict) -> list[str]:
    return [p["name"] for p in (g.get("positions") or [])]


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="pos_"))
    old = (goal.GOAL_FILE,)
    goal.GOAL_FILE = tmp / "goal.json"
    try:
        print("判据 22-1｜空白卡不自动生成方向")
        g0 = goal.normalize({})
        chk("positions 为空", g0["positions"] == [], str(g0["positions"]))
        chk("roles 也为空", g0["roles"] == [], str(g0["roles"]))
        chk("autofill 对空卡不动", goal.autofill_positions(g0) == [])

        print("\n判据 22-2｜只给 roles 的老写法转成卡，一个字都不丢")
        g1 = goal.normalize({"roles": ["AI产品经理", "AI讲师"],
                             "cities": ["北京", "天津"],
                             "city_floors": {"北京": 20, "天津": 15}})
        chk("两张卡", names(g1) == ["AI产品经理", "AI讲师"], str(names(g1)))
        chk("source 记成 user", all(p["source"] == "user" for p in g1["positions"]))
        chk("锁住（AI 不许改）", all(p["locked"] for p in g1["positions"]))
        chk("roles 由 positions 派生", g1["roles"] == names(g1), str(g1["roles"]))

        print("\n判据 22-3｜每张卡自己的城市与薪资")
        g2 = goal.normalize({"positions": [
            {"name": "AI产品经理", "cities": ["北京"], "source": "user"},
            {"name": "AI讲师", "cities": ["天津"], "source": "user"},
        ]}, g1)
        floors = {p["name"]: p["salary_min"] for p in g2["positions"]}
        chk("北京那张按北京地板 20", floors.get("AI产品经理") == 20, str(floors))
        chk("天津那张按天津地板 15", floors.get("AI讲师") == 15, str(floors))
        one = goal.normalize({"positions": [
            {"name": "两地都投", "cities": ["北京", "天津"], "source": "user"}]}, g1)
        chk("一张卡带两城时取最低地板（宁可多投不漏）",
            one["positions"][0]["salary_min"] == 15, str(one["positions"][0]))

        print("\n判据 22-4｜上限 5，优先级 user > profile > ai")
        many = ([{"name": f"ai{i}", "source": "ai", "cities": ["北京"]} for i in range(3)]
                + [{"name": f"p{i}", "source": "profile", "cities": ["北京"]} for i in range(3)]
                + [{"name": "手写", "source": "user", "cities": ["北京"]}])
        g3 = goal.normalize({"positions": many}, g1)
        chk("最多 5 张", len(g3["positions"]) == 5, str(len(g3["positions"])))
        chk("用户手写的一定在", "手写" in names(g3), str(names(g3)))
        chk("AI 建议只剩 1 张（3 个预设先占位）",
            sum(1 for p in g3["positions"] if p["source"] == "ai") == 1, str(names(g3)))

        print("\n判据 22-5｜profile 前 2 个方向必须在")
        g4 = goal.normalize({"roles": ["AI产品经理"], "cities": ["北京", "天津"],
                             "city_floors": {"北京": 20, "天津": 15}}, None)
        tops = [r["name"] for r in goal._profile_roles()[:2]]
        got = names(dict(g4, positions=goal.autofill_positions(g4)))
        chk("profile 前 2 都在卡上",
            all(t in got for t in tops), f"{tops} vs {got}")
        chk("预设的第一条关键词是岗位名，不是能力词",
            all(p["keywords"][0] == p["name"]
                for p in goal.autofill_positions(g4) if p["source"] == "profile"),
            str([(p["name"], p["keywords"]) for p in goal.autofill_positions(g4)]))

        print("\n判据 22-6｜AI 精配五条校验")
        others = [{"name": "AI产品经理"}]
        gx = dict(g4, exclude_directions=["增长"], cities=["北京", "天津"])
        cases = [
            ({"name": "AI产品经理", "why": "你做过三角色分工和成本管控"}, "重名"),
            ({"name": "AI解决方案", "why": "不错"}, "空话"),
            ({"name": "AI解决方案", "why": "短"}, "太短"),
            ({"name": "增长产品", "why": "你做过用户增长和投放优化，有完整链路"}, "排除方向"),
            ({"name": "AI解决方案", "why": "你做过三角色分工", "cities": ["上海"]}, "加城市"),
            ({"name": "AI解决方案", "why": "你做过三角色分工和成本管控"}, "合格"),
        ]
        for p, label in cases:
            ok, _ = goal.check_ai_position(p, others, gx)
            chk(f"{label} → {'过' if label == '合格' else '拒'}",
                ok is (label == "合格"), f"实际 {ok}")

        print("\n判据 22-7｜删掉的卡不许复活")
        g5 = goal.normalize({"positions": []}, g1)
        chk("删光就是空", g5["positions"] == [], str(names(g5)))
        chk("roles 跟着空", g5["roles"] == [], str(g5["roles"]))
        g6 = dict(g1, dismissed=["AI讲师"],
                  positions=[p for p in g1["positions"] if p["name"] != "AI讲师"])
        got6 = names(dict(g6, positions=goal.autofill_positions(g6)))
        chk("删过的预设不会被 autofill 加回来", "AI讲师" not in got6, str(got6))

        print("\n判据 22-8｜0 张卡不能确认")
        goal.GOAL_FILE.write_text(json.dumps({"draft": {"positions": [], "roles": []}},
                                             ensure_ascii=False), encoding="utf-8")
        try:
            goal.confirm()
            chk("confirm 应该拒绝", False, "没报错")
        except ValueError as e:
            chk("confirm 拒绝并说清原因", "先留一个方向" in str(e), str(e))

        print("\n判据 22-9｜老卡（确认过、只有 roles）读出来就迁移")
        goal.GOAL_FILE.write_text(json.dumps({
            "draft": {"roles": ["AI产品经理"], "cities": ["北京", "天津"],
                      "city_floors": {"北京": 20, "天津": 15}},
            "confirmed": {"roles": ["AI产品经理"], "cities": ["北京", "天津"],
                          "city_floors": {"北京": 20, "天津": 15}},
        }, ensure_ascii=False), encoding="utf-8")
        st = goal.load()
        chk("draft 迁出 1 张", len(st["draft"]["positions"]) == 1, str(names(st["draft"])))
        chk("confirmed 也迁了",
            len((st["confirmed"] or {}).get("positions") or []) == 1,
            str((st["confirmed"] or {}).get("positions")))
        chk("迁移不乱报 dirty", st["dirty"] is False, str(st["dirty"]))

        print("\n判据 22-10｜搜索计划按卡展开，各搜各的城市")
        goal.GOAL_FILE.write_text(json.dumps({"draft": {
            "positions": [
                {"name": "AI产品经理", "cities": ["北京"], "salary_min": 20, "source": "user"},
                {"name": "AI讲师", "cities": ["天津"], "salary_min": 15, "source": "user"},
            ],
            "cities": ["北京", "天津"], "city_floors": {"北京": 20, "天津": 15},
        }}, ensure_ascii=False), encoding="utf-8")
        groups = searchplan.plan_all()
        chk("组数 == 卡数", len(groups) == 2, str(len(groups)))
        chk("第 1 组只搜自己的城市", groups[0]["cities"] == ["北京"], str(groups[0]["cities"]))
        chk("第 2 组只搜自己的城市", groups[1]["cities"] == ["天津"], str(groups[1]["cities"]))
        chk("关键词取 keywords[0]", all(g["keyword"] == g["position"] for g in groups))
        b = searchplan.brief()
        chk("brief 说清「第 1/2 组」", "1/2" in b, b)
        chk("brief 说明其余组没执行", "未执行" in b, b)

        print("\n判据 22-11｜页面预览：生效 1 组、草稿 2 组")
        prev = searchplan.plan_all(goal.load()["draft"])
        chk("预览按草稿算", len(prev) == 2, str(len(prev)))
    finally:
        (goal.GOAL_FILE,) = old

    print(f"\n合计：{OK} 通过 / {FAIL} 失败")
    return 0 if FAIL == 0 else 1


raise SystemExit(main())
