"""把最新一轮干跑草稿导成一页可核的 HTML。

为什么不用表格贴出来：61 条 × 每条约 5 行字，聊天里根本核不完；复盘台又是给
「该不该投」打 1-5 分的，口径不对。这一页只问一件事——**这条草稿发不发**。

    .venv/bin/python -m agents.reply.review_page
    # → data/reply/review/draft_review.html（浏览器直接打开）

页面只读，不连 CDP、不发消息。勾选结果存在 localStorage，可导出 CSV。
"""

from __future__ import annotations

import glob
import html
import json
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DRAFT_DIR = ROOT / "data" / "reply" / "drafts"
OUT = ROOT / "data" / "reply" / "review" / "draft_review.html"

ACTIONS = {
    "close_unfit": ("婉拒·默认不发", "bad"),
    "refuse":      ("礼貌收尾", "warn"),
    "defer":       ("要你定", "defer"),
    "skip":        ("不用回", "mute"),
    "answer":      ("追问·已关闭", "good"),
}


def latest() -> Path | None:
    f = sorted(glob.glob(str(DRAFT_DIR / "dry_*.jsonl")))
    return Path(f[-1]) if f else None


def _esc(s) -> str:
    return html.escape(str(s or ""))


def _card(i: int, r: dict) -> str:
    j = r.get("job") or {}
    act = r.get("action") or ""
    label, cls = ACTIONS.get(act, (act or "?", "mute"))
    flags = []
    if r.get("flipped"):
        flags.append('<span class="tag flip">JD 改判 '
                     f'{_esc(r.get("fit_title"))}→{_esc(r.get("fit"))}</span>')
    if r.get("jd_chars"):
        flags.append(f'<span class="tag jd">JD {r["jd_chars"]} 字</span>')
    elif r.get("jd_tried"):
        flags.append('<span class="tag miss">JD 没抓到</span>')
    if r.get("flow") == "A":
        flags.append('<span class="tag a">我投的</span>')
    else:
        flags.append('<span class="tag b">HR 来的</span>')

    draft = r.get("draft") or ""
    quote = r.get("jd_quote") or ""
    return f"""
<article class="card {cls}" data-act="{_esc(act)}" data-flip="{1 if r.get('flipped') else 0}"
         data-id="d{i}">
  <header>
    <div class="ttl"><b>{_esc(j.get('title'))}</b>
      <span class="sal">{_esc(j.get('salary'))} · {_esc(j.get('city'))}</span></div>
    <div class="who">{_esc(r.get('hr'))} · {_esc(r.get('company'))}</div>
    <div class="tags"><span class="tag act {cls}">{_esc(label)}</span>{''.join(flags)}</div>
  </header>
  <div class="row"><span class="k">对方最后一句</span>
    <div class="v last">{_esc(r.get('last') or '（读不到）')}</div></div>
  {f'<div class="row"><span class="k">JD 引文</span><div class="v q">{_esc(quote)}</div></div>' if quote else ''}
  <div class="row"><span class="k">草稿</span>
    <div class="v draft">{_esc(draft) if draft else '<i>（空）</i>'}</div>
    {f'<button class="copy" data-copy="{_esc(draft)}">复制</button>' if draft else ''}</div>
  <div class="row"><span class="k">为什么</span><div class="v why">{_esc(r.get('why'))}</div></div>
  <footer class="mark">
    <button data-m="send">① 直接发</button>
    <button data-m="edit">② 改一下再发</button>
    <button data-m="no">③ 不发</button>
    <span class="state"></span>
  </footer>
</article>"""


def build(path: Path | None = None, out: Path | None = None) -> dict:
    """把一批草稿导成一页可核的 HTML。

    `out` 不传就写默认位置（全量干跑用）；「看新回复」每拍传自己的路径，
    免得把上一批的核对页冲掉。
    """
    src = path or latest()
    if not src:
        return {"ok": False, "error": "没有 dry_*.jsonl，先跑 agents.reply.draft"}
    rows = [json.loads(x) for x in src.read_text(encoding="utf-8").splitlines()
            if x.strip()]
    order = {"answer": 0, "close_unfit": 1, "defer": 2, "refuse": 3, "skip": 4}
    rows.sort(key=lambda r: (order.get(r.get("action"), 9), 0 if r.get("flipped") else 1))

    from collections import Counter
    c = Counter(r.get("action") for r in rows)
    n_draft = sum(1 for r in rows if r.get("draft"))
    chips = [("all", f"全部 {len(rows)}")]
    for a in ("answer", "close_unfit", "defer", "refuse", "skip"):
        if c.get(a):
            chips.append((a, f"{ACTIONS[a][0]} {c[a]}"))
    chips.append(("flip", f"JD 改判 {sum(1 for r in rows if r.get('flipped'))}"))

    page = f"""<!doctype html><html lang="zh"><meta charset="utf-8">
<title>回复草稿核对 · {src.name}</title>
<style>
:root{{--bg:#f6f6f4;--card:#fff;--ink:#1b1b1b;--sub:#6b6b6b;--line:#e4e2dc;
--bad:#c0392b;--warn:#a86b00;--defer:#2c5fa8;--good:#2e7d45;--mute:#8a8a8a}}
*{{box-sizing:border-box}}
body{{margin:0;background:var(--bg);color:var(--ink);
font:14px/1.65 -apple-system,"PingFang SC","Hiragino Sans GB",sans-serif}}
header.top{{position:sticky;top:0;background:#fffffff2;backdrop-filter:blur(8px);
border-bottom:1px solid var(--line);padding:14px 20px;z-index:9}}
h1{{font-size:16px;margin:0 0 6px}}
.sum{{color:var(--sub);font-size:12.5px}}
.bar{{display:flex;gap:8px;flex-wrap:wrap;margin-top:10px}}
.bar button{{border:1px solid var(--line);background:#fff;border-radius:999px;
padding:4px 12px;font-size:12.5px;cursor:pointer;color:var(--sub)}}
.bar button.on{{background:#1b1b1b;color:#fff;border-color:#1b1b1b}}
.bar input{{border:1px solid var(--line);border-radius:999px;padding:4px 12px;
font-size:12.5px;min-width:180px}}
main{{max-width:900px;margin:0 auto;padding:18px 20px 80px}}
.card{{background:var(--card);border:1px solid var(--line);border-radius:10px;
padding:14px 16px;margin-bottom:12px;border-left:4px solid var(--mute)}}
.card.bad{{border-left-color:var(--bad)}} .card.warn{{border-left-color:var(--warn)}}
.card.defer{{border-left-color:var(--defer)}} .card.good{{border-left-color:var(--good)}}
.card header{{margin-bottom:8px}}
.ttl b{{font-size:15px}} .sal{{color:var(--sub);margin-left:8px;font-size:12.5px}}
.who{{color:var(--sub);font-size:12.5px}}
.tags{{margin-top:6px;display:flex;gap:6px;flex-wrap:wrap}}
.tag{{font-size:11.5px;border:1px solid var(--line);border-radius:4px;padding:1px 6px;
color:var(--sub)}}
.tag.act{{color:#fff;border:0}} .tag.act.bad{{background:var(--bad)}}
.tag.act.warn{{background:var(--warn)}} .tag.act.defer{{background:var(--defer)}}
.tag.act.good{{background:var(--good)}} .tag.act.mute{{background:var(--mute)}}
.tag.flip{{border-color:#b8860b;color:#8a6100;background:#fff8e6}}
.tag.jd{{color:#2c5fa8;border-color:#cdddf2}}
.tag.miss{{color:#a86b00;border-color:#f0dcb4}}
.row{{display:flex;gap:10px;padding:4px 0;align-items:flex-start}}
.k{{flex:0 0 84px;color:var(--sub);font-size:12px;padding-top:1px}}
.v{{flex:1;min-width:0;word-break:break-word}}
.v.last{{color:#333}} .v.q{{color:#8a6100;font-size:13px}}
.v.draft{{background:#fbfaf7;border:1px dashed var(--line);border-radius:6px;
padding:6px 8px;white-space:pre-wrap}}
.v.why{{color:var(--sub);font-size:13px}}
.copy{{border:1px solid var(--line);background:#fff;border-radius:5px;font-size:12px;
padding:2px 8px;cursor:pointer;flex:0 0 auto}}
.copy.ok{{border-color:var(--good);color:var(--good)}}
.mark{{display:flex;gap:8px;align-items:center;margin-top:10px;padding-top:8px;
border-top:1px dashed var(--line)}}
.mark button{{border:1px solid var(--line);background:#fff;border-radius:6px;
font-size:12.5px;padding:3px 10px;cursor:pointer}}
.mark button.on{{background:#1b1b1b;color:#fff;border-color:#1b1b1b}}
.state{{color:var(--sub);font-size:12px;margin-left:auto}}
.hide{{display:none}}
</style>
<header class="top">
  <h1>回复草稿核对（共 {len(rows)} 条 · sent 恒 0）</h1>
  <div class="sum">有草稿 {n_draft} 条 / 空 {len(rows) - n_draft} 条 ·
    数据源 {src.name} · 生成 {datetime.now():%Y-%m-%d %H:%M}</div>
  <div class="bar" id="bar">{''.join(f'<button data-f="{k}" class="{"on" if k == "all" else ""}">{v}</button>' for k, v in chips)}
    <input id="q" placeholder="搜公司 / 岗位 / 关键词"></div>
</header>
<main id="list">{''.join(_card(i, r) for i, r in enumerate(rows))}</main>
<script>
const KEY='reply_draft_marks_v1';
let marks=JSON.parse(localStorage.getItem(KEY)||'{{}}');
const T={{send:'① 直接发',edit:'② 改一下再发',no:'③ 不发'}};
document.querySelectorAll('.mark').forEach(f=>{{
  const id=f.parentElement.dataset.id;
  const paint=()=>f.querySelectorAll('button').forEach(b=>
    b.classList.toggle('on',marks[id]===b.dataset.m));
  f.querySelectorAll('button').forEach(b=>b.onclick=()=>{{
    marks[id]=marks[id]===b.dataset.m?null:b.dataset.m;
    if(!marks[id]) delete marks[id];
    localStorage.setItem(KEY,JSON.stringify(marks));paint();
    f.querySelector('.state').textContent=marks[id]?T[marks[id]]:'';
  }});
  paint(); if(marks[id]) f.querySelector('.state').textContent=T[marks[id]];
}});
document.querySelectorAll('.copy').forEach(b=>b.onclick=async()=>{{
  await navigator.clipboard.writeText(b.dataset.copy);
  b.classList.add('ok');b.textContent='已复制';
  setTimeout(()=>{{b.classList.remove('ok');b.textContent='复制'}},1200);
}});
let f='all',q='';
const apply=()=>document.querySelectorAll('.card').forEach(c=>{{
  const okF=f==='all'||(f==='flip'?c.dataset.flip==='1':c.dataset.act===f);
  const okQ=!q||c.textContent.toLowerCase().includes(q);
  c.classList.toggle('hide',!(okF&&okQ));
}});
document.querySelectorAll('#bar button').forEach(b=>b.onclick=()=>{{
  f=b.dataset.f;document.querySelectorAll('#bar button').forEach(x=>x.classList.toggle('on',x===b));apply();
}});
document.getElementById('q').oninput=e=>{{q=e.target.value.trim().toLowerCase();apply();}};
document.addEventListener('keydown',e=>{{if(e.key==='s'&&e.metaKey){{
  const rows=[...document.querySelectorAll('.card')].map(c=>({{
    id:c.dataset.id,act:c.dataset.act,title:c.querySelector('.ttl b').textContent,
    who:c.querySelector('.who').textContent,mark:marks[c.dataset.id]||''}}));
  const csv=['id,动作,岗位,HR与公司,我的判断'].concat(rows.map(r=>[r.id,r.act,
    JSON.stringify(r.title),JSON.stringify(r.who),r.mark].join(','))).join('\\n');
  const a=document.createElement('a');a.href=URL.createObjectURL(new Blob(['\\ufeff'+csv],{{type:'text/csv'}}));
  a.download='draft_review.csv';a.click();
}}}});
</script></html>"""
    target = out or OUT
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(page, encoding="utf-8")
    return {"ok": True, "n": len(rows), "draft": n_draft, "file": str(target),
            "src": src.name, "by_action": dict(c)}


def main() -> int:
    import sys

    path = None
    if "--file" in sys.argv:
        i = sys.argv.index("--file")
        if i + 1 < len(sys.argv):
            path = Path(sys.argv[i + 1])
            if not path.is_absolute():
                path = (ROOT / path).resolve()
    r = build(path)
    if not r.get("ok"):
        print("跑不了：", r["error"])
        return 1
    print(f"核稿页已生成：{r['n']} 条（有草稿 {r['draft']}）")
    print("动作分布：", r["by_action"])
    print(f"文件：{r['file']}")
    print("提示：Cmd+S 导出 CSV（勾选结果存在浏览器本地）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
