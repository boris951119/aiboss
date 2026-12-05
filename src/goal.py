"""投递目标卡：对话和投递之间唯一的接口。

为什么要有这一层
----------------
用户的原话是「对话确定的岗位即为投递岗位」。但对话是流式的、会来回改口，
而投递动作是不可撤销的（点一次就发一次招呼）。如果把两者直接连起来，
聊到第 20 轮时目标可能已经悄悄漂了，用户点「开始投递」时并不知道投的是
什么——这是最容易出事的地方。

所以中间加一张卡：**对话只能改 draft，投递只读 confirmed**。draft 与
confirmed 不一致时 dirty=true，界面高亮要求确认。这样"确定"有了一个
明确的时刻，而不是一个模糊的感觉。

长记忆为什么也放这里
--------------------
用户选了「结构化槽位，可看可删」。目标卡本身就是最重要的那几个槽位
（投什么、哪座城、多少钱、不投什么），所以它和 memory 存在同一份文件里，
不另起一套向量库——两套存储会立刻产生"哪个才是真的"的问题。

存储：data/ui/goal.json
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
UI_DIR = ROOT / "data" / "ui"
GOAL_FILE = UI_DIR / "goal.json"

# 列表字段都有上限：14B 模型偶尔会把同义词铺成十几条，界面上就成了一堵墙
MAX_LIST = 12

# 能被"用户亲口说过"的字段。存在 goal.json 的 said 里，不放进 draft。
#
# 为什么要记：draft 里的薪资/城市初始值来自 profile.yaml，是**出厂默认**，
# 不是用户的意思。两者在界面上长得一模一样，用户看到「薪资 20-45K」会以为
# 自己说过这句话，然后疑惑"我没说过 45K 啊"。（这是真实发生过的困惑。）
# 记下说过的字段，界面才能把默认值标成「配置默认」。
SAID_FIELDS = ("roles", "cities", "salary_min", "salary_max", "city_floors",
               "exclude_directions", "exclude_companies", "search_keywords",
               "notes")


def _defaults() -> dict:
    """默认目标从 profile.yaml 读，不在这里写死。

    城市和薪资带在 profile.yaml 里已经被判定规则用了（salary_band 会真的拦
    岗位）。目标卡再写一份，改配置时就会出现"界面上说 20-45K、引擎按
    30-50K 拦"的错位，而且没人会想到去两个地方改。
    """
    cities, lo, hi, floors = ["北京", "天津"], 20, 45, {}
    try:
        from . import config_loader
        prof = config_loader.profile() or {}
        cities = (prof.get("locations") or {}).get("cities") or cities
        band = prof.get("salary_band") or {}
        lo = int(band.get("min") or lo)
        hi = int(band.get("max") or hi)
        for k, v in (band.get("by_city") or {}).items():
            try:
                floors[str(k)] = int(float(v))
            except (TypeError, ValueError):
                pass
    except Exception:  # noqa: BLE001
        pass                 # 配置坏了也要能开页面，用兜底值
    return {
        "roles": [],
        # 岗位卡（SPEC 15）：每张带自己的城市与薪资下限。roles 由它派生，
        # 不再独立写——两套能改的数据一定会吵架。
        "positions": [],
        "dismissed": [],          # 用户删掉的岗位名，assist 不再补回来
        "cities": list(cities),
        "salary_min": lo,
        "salary_max": hi,
        # 分城市薪资底线：{北京: 20, 天津: 15}。
        # 语义是「这座城市我最低接受到多少」，空表示不分城市、统一看 salary_min。
        # 判定时优先用这里，profile.yaml 的 by_city 只在这张卡没确认过时兜底——
        # 否则用户在对话里说"最低 10K 就行"，引擎还按配置里的 20 拦，话白说了。
        "city_floors": floors,
        "exclude_directions": [],
        "exclude_companies": [],
        "search_keywords": [],
        "notes": "",
    }


DEFAULT = _defaults()

# 长记忆里除目标卡之外的部分：偏好与关键决定，都能在页面上删
DEFAULT_MEMORY = {
    "preferences": [],   # 不投外包 / 不接受驻场 / 只考虑有真实 AI 落地的团队
    "decisions": [],     # [{ts, text}] 对话里达成的关键结论
}


def _atomic(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False, indent=1)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _read(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8")) or default
    except (OSError, json.JSONDecodeError):
        return default


# ---------------------------------------------------------------- 清洗
def _clean_list(v, limit: int = MAX_LIST) -> list[str]:
    if isinstance(v, str):
        v = [v]
    if not isinstance(v, list):
        return []
    out: list[str] = []
    for x in v:
        s = str(x).strip()
        if s and s not in out:
            out.append(s)
    return out[:limit]


def _clean_int(v, lo: int, hi: int):
    try:
        n = int(float(v))
    except (TypeError, ValueError):
        return None
    return max(lo, min(hi, n))


_FLOOR_SPLIT = re.compile(r"[,，;；、/\s]+")
_FLOOR_SEP = re.compile(r"[:：=]")


def _clean_floors(v) -> dict | None:
    """把模型或前端给的分城市门槛收拾成 {城市: 整数K}。

    模型一定会在这上面变着花样：正常给 {"北京":20}，也可能给
    ["北京:20","天津:15"]、或者一整串 "北京 20、天津 15"。三种都收。
    解析不出来的丢掉——宁可少一条底线，也不要一条错的底线把岗位全拦掉。
    """
    if v is None:
        return None
    out: dict[str, int] = {}
    items: list = []
    if isinstance(v, dict):
        items = list(v.items())
    elif isinstance(v, list):
        for x in v:
            if isinstance(x, dict):
                items.extend(x.items())
            else:
                items.append(x)
    elif isinstance(v, str):
        items = [p for p in _FLOOR_SPLIT.split(v.strip()) if p]
    else:
        return None

    for it in items:
        if isinstance(it, tuple) and len(it) == 2:
            name, val = it
        else:
            parts = _FLOOR_SEP.split(str(it).strip(), maxsplit=1)
            if len(parts) != 2:
                # 没有分隔符时容忍 "北京20k" 这种粘连写法
                m = re.match(r"^(.+?)\s*(\d+(?:\.\d+)?)\s*[Kk千]?$", str(it).strip())
                if not m:
                    continue
                name, val = m.group(1), m.group(2)
            else:
                name, val = parts
        key = str(name).strip()
        n = _clean_int(val, 1, 500)
        if key and len(key) <= 8 and n is not None:
            out[key] = n
    return dict(list(out.items())[:12])


# ---------------------------------------------------------------- 岗位卡（SPEC 15）
MAX_POSITIONS = 5          # 一次最多配 5 个方向
PRESET_N = 2               # 其中 2 个来自 profile 的预设
_SRC_ORDER = {"user": 0, "profile": 1, "ai": 2}

# AI 精配的「why」不能是这种话。模型很容易写「发展前景好」「非常适合你」，
# 那不是理由，是推销——用户点开一张卡看到这种话，等于没告诉他为什么推这个。
_BLANK_WHY = ("前景好", "有前景", "发展空间", "适合你", "很适合", "值得一试",
              "不错的选择", "可以考虑", "不错")


def _profile_roles() -> list[dict]:
    """profile.yaml 的 target_roles，按 weight 降序。取不到就返回空。"""
    try:
        from . import config_loader
        prof = config_loader.profile() or {}
    except Exception:  # noqa: BLE001
        return []
    out: list[dict] = []
    for r in prof.get("target_roles") or []:
        if isinstance(r, dict) and str(r.get("name") or "").strip():
            out.append({"name": str(r["name"]).strip(),
                        "keywords": [str(x).strip() for x in (r.get("keywords") or [])
                                     if str(x).strip()],
                        "weight": float(r.get("weight") or 0)})
        elif isinstance(r, str) and r.strip():
            out.append({"name": r.strip(), "keywords": [], "weight": 0.0})
    out.sort(key=lambda x: -x["weight"])
    return out


def _floor_for(city: str, g: dict) -> int:
    """这座城市的地板：目标卡 city_floors → profile 的 by_city → 卡片 salary_min。"""
    floors = g.get("city_floors") or {}
    if city in floors:
        return int(floors[city])
    try:
        from . import config_loader
        band = (config_loader.profile() or {}).get("salary_band") or {}
        bc = band.get("by_city") or {}
        if city in bc:
            return int(float(bc[city]))
    except Exception:  # noqa: BLE001
        pass
    return int(g.get("salary_min") or 0)


def _clean_position(p, g: dict) -> dict | None:
    """一张岗位卡。`name` 必须有；缺城市/薪资就按这张卡自己的城市补默认。"""
    if not isinstance(p, dict):
        return None
    name = str(p.get("name") or "").strip()[:20]
    if not name:
        return None

    cities = [str(c).strip()[:8] for c in (p.get("cities") or []) if str(c).strip()]
    if not cities:
        cities = list(g.get("cities") or [])
    smin = _clean_int(p.get("salary_min"), 1, 500)
    if smin is None:
        # 一张卡可能带多个城市（"这个方向北京天津都投"）。卡上的 salary_min
        # 取各城市地板里**最低**的那条：宁可多投不漏，逐城的差异判定层仍按
        # city_floors 各算各的。取第一个城市的话，天津 15K 的岗位会被卡的
        # 20K 误拦——那正是这一刀要解决的问题。
        lows = [x for x in (_floor_for(c, g) for c in cities) if x]
        smin = min(lows) if lows else int(g.get("salary_min") or 0)

    src = str(p.get("source") or "").strip()
    if src not in _SRC_ORDER:
        src = "user"
    kws = [str(x).strip()[:30] for x in (p.get("keywords") or []) if str(x).strip()]
    return {
        "name": name,
        "keywords": kws[:3] or [name],
        "cities": cities[:6],
        "salary_min": smin or 0,
        "source": src,
        # 被当成「用户说的」就锁住：之后 AI 补齐不许改它，也不许删它。
        "locked": bool(p.get("locked")) or src == "user",
        "why": str(p.get("why") or "").strip()[:160],
    }


def check_ai_position(p: dict, others: list[dict], g: dict) -> tuple[bool, str]:
    """AI 精配的一张卡能不能进。五条，任一不过整张丢（SPEC 15.3）。"""
    name = str(p.get("name") or "").strip()
    if not name:
        return False, "没有岗位名"
    if len(name) > 20:
        return False, "岗位名太长"

    why = str(p.get("why") or "").strip()
    if len(why) < 8:
        return False, "没说清凭什么推这个（why 太短）"
    if any(b in why for b in _BLANK_WHY) and len(why) <= 16:
        return False, f"理由是空话：{why}"

    for o in others:
        on = str(o.get("name") or "")
        if not on:
            continue
        if name == on or name in on or on in name:
            return False, f"和已有的「{on}」重复"

    for ex in (g.get("exclude_directions") or []):
        ex = str(ex).strip()
        if ex and (ex in name or name in ex):
            return False, f"命中了排除方向「{ex}」"

    cities = [str(c).strip() for c in (p.get("cities") or []) if str(c).strip()]
    allowed = set(g.get("cities") or [])
    if cities and allowed and any(c not in allowed for c in cities):
        bad = [c for c in cities if c not in allowed]
        return False, f"加了目标以外的城市：{'、'.join(bad)}"
    return True, ""


def _clean_positions(v, g: dict) -> list[dict]:
    """整块清洗。超过 5 个时按 user > profile > ai 决定留谁，但保持原顺序。"""
    if not isinstance(v, list):
        return []
    cands: list[dict] = []
    for p in v:
        c = _clean_position(p, g)
        if c and not any(c["name"] == x["name"] for x in cands):
            cands.append(c)
    if len(cands) <= MAX_POSITIONS:
        return cands
    keep = {x["name"] for x in
            sorted(cands, key=lambda x: _SRC_ORDER[x["source"]])[:MAX_POSITIONS]}
    return [c for c in cands if c["name"] in keep]


def autofill_positions(g: dict) -> list[dict]:
    """把 profile 的前 2 个预设补进卡里。**幂等**：已有的、用户删过的不动。

    空白卡不补：用户还没谈过目标就先给两张卡，`load()` 的 dirty 会判成
    「已经谈出内容」，页面一打开就是「待确认」，等于替他做了决定。
    """
    pos = list(g.get("positions") or [])
    if not pos and not g.get("roles"):
        return []
    dismissed = {str(x).strip() for x in (g.get("dismissed") or []) if str(x).strip()}
    names = {p["name"] for p in pos}
    have = sum(1 for p in pos if p.get("source") == "profile")
    for r in _profile_roles():
        if have >= PRESET_N:
            break
        if r["name"] in names or r["name"] in dismissed:
            continue
        # 第一条关键词必须是岗位名。profile 里的 keywords 是**能力词**
        # （多智能体协作、知识图谱检索…），拿去 BOSS 搜出来的是杂物：
        # 实测「多智能体协作」天津 0 张、北京 9 张，而「智能体系统产品经理」两城都有。
        kws = [r["name"]] + [k for k in (r["keywords"] or []) if k != r["name"]][:2]
        c = _clean_position({"name": r["name"], "keywords": kws,
                             "source": "profile"}, g)
        if c:
            pos.append(c)
            names.add(c["name"])
            have += 1
    # 走一遍优先级再截断：预设要能挤掉 AI 建议。直接 `pos[:5]` 是"先到先得"，
    # AI 先占了位，预设就进不来——那 2+3 的比例就守不住了。
    return _clean_positions(pos, g)


def normalize(patch: dict, base: dict | None = None) -> dict:
    """把模型或前端送来的半成品补成全量目标卡。

    只接受已知字段：模型偶尔会自己发明 "job_type"、"platform" 这类键，
    放进去就会一直躺在文件里没人认领，之后排查时还要猜它是干什么的。
    """
    # 用 DEFAULT 打底再覆盖：`base` 可能是老文件、也可能是人手写的一份残缺卡。
    # 只 `dict(base)` 的话，缺 salary_min 就会在下面 `out["salary_min"]` 上崩掉
    # —— 一个字段缺失不该让整张卡读不出来。
    out = {**DEFAULT, **(base or {})}
    if "cities" in patch:
        out["cities"] = _clean_list(patch["cities"], 6)
    if "exclude_directions" in patch:
        out["exclude_directions"] = _clean_list(patch["exclude_directions"])
    if "exclude_companies" in patch:
        out["exclude_companies"] = _clean_list(patch["exclude_companies"])
    if "search_keywords" in patch:
        out["search_keywords"] = _clean_list(patch["search_keywords"], 10)
    if "notes" in patch:
        out["notes"] = str(patch.get("notes") or "").strip()[:300]
    if "salary_min" in patch:
        v = _clean_int(patch["salary_min"], 1, 500)
        if v is not None:
            out["salary_min"] = v
    if "salary_max" in patch:
        v = _clean_int(patch["salary_max"], 1, 500)
        if v is not None:
            out["salary_max"] = v
    if out["salary_min"] > out["salary_max"]:
        out["salary_min"], out["salary_max"] = out["salary_max"], out["salary_min"]

    # 分城市门槛。整体替换，不做合并：界面上编辑框始终整块回填、模型每次被
    # 要求把当前生效的全套说一遍，两边都送全量，替换才不会丢东西。
    if "city_floors" in patch:
        floors = _clean_floors(patch["city_floors"])
        if floors is not None:
            out["city_floors"] = floors
            # 没单独说整体下限时，用最低的那条城市底线当展示用的下限。
            # 否则卡片上会写「薪资 20-45K」却标「天津 15K」——两个数打架，
            # 用户会以为其中一个没生效。
            if floors and "salary_min" not in patch:
                out["salary_min"] = min(floors.values())
    elif "salary_min" in patch:
        # 只说了「最低 10K」这种不分城市的口径 → 清掉分城市门槛。
        # 不清的话，用户说「10K 以上都能投」，北京还按配置里的 20 拦，话就白说了。
        out["city_floors"] = {}
    # ---- 岗位卡是真源，roles 只是派生（SPEC 15.2）。
    # 只给 roles 的老写法（模型、旧前端、老文件）在这里转成卡，不让两边各自能改。
    gave_positions = isinstance(patch.get("positions"), list)
    if gave_positions:
        out["positions"] = _clean_positions(patch["positions"], out)
    elif "roles" in patch:
        out["positions"] = _clean_positions(
            [{"name": r, "source": "user"} for r in _clean_list(patch["roles"])], out)

    if "dismissed" in patch:
        # 用户删掉的卡记在这里，否则每次前端回传 positions 时，"这张是删了"
        # 和"这张还没生成"在服务端看起来一模一样，预设会被一次次补回来。
        out["dismissed"] = _clean_list(patch["dismissed"], 12)

    # 老卡迁移：确认过 roles 但还没有 positions 的那些。
    # 只在**这次没显式给 positions** 时才迁——否则用户把卡删光（positions: []）
    # 会被旧的 roles 原地复活，"删不掉"就是这么来的。
    if not gave_positions and not out.get("positions") and out.get("roles"):
        out["positions"] = _clean_positions(
            [{"name": r, "source": "user"} for r in out["roles"]], out)
    out["positions"] = out.get("positions") or []
    out["roles"] = [p["name"] for p in out["positions"]]

    # 没给搜索词就由岗位方向派生——这是"推荐搜索条件"的落点
    if not out["search_keywords"] and out["roles"]:
        out["search_keywords"] = _clean_list(out["roles"], 10)
    return out


# ---------------------------------------------------------------- 读写
def load() -> dict:
    """返回 {draft, confirmed, confirmed_at, dirty, memory}。

    confirmed 还没产生过时视为空卡——不能拿默认值冒充"用户已确认"，
    否则页面一打开就显示"目标已确定"，而其实一个字都没谈过。
    """
    data = _read(GOAL_FILE, {})
    # 带 base 走一遍 normalize：老卡（只有 roles、没有 positions）在这里迁移成
    # 岗位卡，不用等用户下一次操作。迁移是幂等的，读一百次结果一样。
    raw = data.get("draft")
    draft = normalize({}, raw) if isinstance(raw, dict) else normalize({})
    # 老文件没这个字段（分城市底线是后加的）。补成配置里的值，
    # 和"目标未确认时引擎按 profile.yaml 判"保持一致，界面才不会说谎。
    draft.setdefault("city_floors", dict(DEFAULT.get("city_floors") or {}))
    confirmed = data.get("confirmed")
    if isinstance(confirmed, dict):
        # 已确认的老卡（只有 roles）同样迁移成岗位卡。不迁的话 searchplan 拿
        # confirmed 去读 positions 会是空的，5 个方向一个都搜不出来。
        confirmed = normalize({}, confirmed)
    memory = data.get("memory") or dict(DEFAULT_MEMORY)
    memory.setdefault("preferences", [])
    memory.setdefault("decisions", [])
    said = data.get("said")
    if said is None:
        # 老文件没有这个字段。不猜：draft 里有值的都当作"说过"，界面维持原样，
        # 免得把用户真说过的话标成"配置默认"。新说的话从这里往后才记。
        # 但全新文件（连 draft 都还没有）必须从空开始——否则出厂默认一开局
        # 就被记成"用户说过"，这个标记就永远不会出现了。
        said = [k for k in SAID_FIELDS if draft.get(k)] if data.get("draft") else []
    return {
        "draft": draft,
        "confirmed": confirmed,
        "confirmed_at": data.get("confirmed_at") or "",
        "said": list(said),
        # 没确认过、但已经谈出内容，也算 dirty——否则页面上不出现「确认」按钮，
        # 目标永远停在「未确认」，开始投递永远是灰的（这是真实踩过的坑：
        # 用户谈完一轮，发现除了「编辑」没有任何按钮能让他把目标定下来）。
        "dirty": bool(draft.get("roles")) and draft != (confirmed or {}),
        "memory": memory,
    }


def save(**kw) -> dict:
    cur = _read(GOAL_FILE, {})
    cur.update(kw)
    _atomic(GOAL_FILE, cur)
    return load()


def save_draft(patch: dict) -> dict:
    """对话或前端改目标。改完不自动生效，只标记 dirty。"""
    st = load()
    draft = normalize(patch, st["draft"])
    # 补满 2 个预设。放在写盘前、只在真谈过目标时才补（空白卡不动）。
    draft["positions"] = autofill_positions(draft)
    draft["roles"] = [p["name"] for p in draft["positions"]]
    cur = _read(GOAL_FILE, {})
    cur["draft"] = draft
    # 只按"patch 里出现了哪些键"记，不按"值有没有变"记——用户把当前值原话
    # 再说一遍（"天津 15、北京 20"，和默认一样）也算说过，这也是踩过的坑：
    # 用户说了、界面没反应，以为话没听进去。
    said = set(st["said"])
    said |= {k for k in SAID_FIELDS if k in (patch or {})}
    cur["said"] = [k for k in SAID_FIELDS if k in said]
    _atomic(GOAL_FILE, cur)
    return load()


def confirm() -> dict:
    """用户点「确认」。这是目标真正生效的唯一入口。"""
    st = load()
    if not (st["draft"].get("positions") or []):
        # 0 张卡确认下去，搜索层没有关键词可用，跑起来只会搜"空词"。
        # 这里必须拦住并说清楚，而不是让他点完发现按钮没反应。
        raise ValueError("先留一个方向再确认")
    cur = _read(GOAL_FILE, {})
    cur["confirmed"] = st["draft"]
    cur["confirmed_at"] = datetime.now().isoformat(timespec="seconds")
    _atomic(GOAL_FILE, cur)
    return load()


def save_memory(memory: dict) -> dict:
    st = load()
    cur = _read(GOAL_FILE, {})
    merged = dict(st["memory"])
    if "preferences" in (memory or {}):
        merged["preferences"] = _clean_list(memory["preferences"])
    if "decisions" in (memory or {}):
        raw = memory["decisions"] or []
        out = []
        for d in raw[:40]:
            if isinstance(d, dict) and d.get("text"):
                out.append({"ts": d.get("ts") or "", "text": str(d["text"])[:200]})
            elif isinstance(d, str) and d.strip():
                out.append({"ts": "", "text": d.strip()[:200]})
        merged["decisions"] = out
    cur["memory"] = merged
    _atomic(GOAL_FILE, cur)
    return load()


def add_decision(text: str) -> None:
    """对话里出现稳定结论时记一条。重复的不记，否则 20 轮后全是同义句。"""
    text = (text or "").strip()[:200]
    if not text:
        return
    st = load()
    dec = st["memory"].get("decisions") or []
    if any(text == (d.get("text") or "") for d in dec):
        return
    dec.append({"ts": datetime.now().isoformat(timespec="seconds"), "text": text})
    save_memory({"decisions": dec[-40:]})


# ---------------------------------------------------------------- 给 prompt / 引擎用
def salary_override(goal: dict | None = None) -> dict | None:
    """把目标卡上的薪资要求翻译成判定引擎用的 salary_band 片段。

    三态，对应三种真实处境：
      city_floors 缺失（这张卡是分城市功能加之前确认的）→ None，让引擎用
        profile.yaml 的配置，别把老用户的城市底线改没了；
      city_floors 有内容 → 分城市判，{北京:20, 天津:15}；
      city_floors 是空 dict → 用户明确说了统一口径（"最低 10K 就行"），
        所有城市都按 salary_min 判，**不能再套配置里的北京 20**。

    最后一条是这次要解决的核心问题：之前用户在对话里说的薪资只影响排序，
    真正拦岗位的是配置文件里写死的数，改口也没用。
    """
    g = goal if goal is not None else (load()["confirmed"])
    if not g:
        return None
    if "city_floors" not in g:
        return None
    floors = g.get("city_floors") or {}
    out = {"by_city": {str(k): float(v) for k, v in floors.items()}}
    if g.get("salary_min") is not None:
        out["min"] = float(g["salary_min"])
    if g.get("salary_max") is not None:
        out["max"] = float(g["salary_max"])
    return out


def brief(goal: dict | None = None) -> str:
    """一行文字摘要，注入对话 prompt 与投递日志。"""
    g = goal or (load()["confirmed"] or load()["draft"])
    parts = []
    pos = g.get("positions") or []
    if pos:
        # 逐张写「方向（城市，N K 起）」。只写一个薪资区间，模型下一轮就会把
        # 各张卡的差异揉平（和 city_floors 那条同一个坑）。
        bits = []
        for p in pos[:MAX_POSITIONS]:
            c = "/".join(p.get("cities") or []) or "城市未定"
            s = p.get("salary_min")
            bits.append(f"{p.get('name', '')}（{c}{f'，{int(s)}K 起' if s else ''}）")
        parts.append(f"目标 {len(pos)} 个方向：" + "、".join(bits))
    elif g.get("roles"):
        parts.append("目标：" + "、".join(g["roles"]))
    if g.get("cities"):
        parts.append("城市：" + "、".join(g["cities"]))
    floors = g.get("city_floors") or {}
    if floors:
        # 分城市的口径必须逐城写出来。只写一个区间会让模型以为各地一视同仁，
        # 下一轮就把"天津 15、北京 20"揉成"15-20K"，用户再确认就改不回来了。
        parts.append("薪资门槛（分城市）："
                     + "、".join(f"{k} {int(v)}K 起" for k, v in floors.items()))
    elif g.get("salary_min"):
        parts.append(f"薪资门槛：不分城市，{g['salary_min']}K 起")
    if g.get("salary_max"):
        parts.append(f"上限 {g['salary_max']}K")
    if g.get("exclude_directions"):
        parts.append("排除方向：" + "、".join(g["exclude_directions"]))
    if g.get("exclude_companies"):
        parts.append("拉黑：" + "、".join(g["exclude_companies"]))
    return "；".join(parts) or "（目标尚未确定）"


def memory_brief() -> str:
    m = load()["memory"]
    parts = []
    if m.get("preferences"):
        parts.append("偏好：" + "、".join(m["preferences"]))
    dec = [d.get("text", "") for d in (m.get("decisions") or [])][-6:]
    if dec:
        parts.append("已定的事：" + "；".join(dec))
    return "\n".join(parts)
