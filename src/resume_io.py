"""简历：上传、抽文本、推画像。

为什么只调 derive 不调 apply
----------------------------
`profile_builder.apply()` 会**整份重写 profile.yaml**，而它的写法是
先读出现有 calibration，再拼一个只含 target_roles / skill_tags /
strengths / weaknesses 的新 dict 存回去。于是 salary_band、locations、
domain_filter 这些字段全没了——它们正是判定规则在用的东西。

所以这里只调 `derive()` 拿结果，另存一份，页面显示用；真要写回配置必须
显式点「应用」，而且得走一个合并写（保留其它字段）。

为什么上传后要删 resume_tags.json
----------------------------------
`tags.extract_resume()` 读 knowledge/tags/resume_tags.json 当缓存，有文件就
直接用，不看简历有没有变。不删的话，新简历传上去，左栏画像变了、投递判定
还在用旧简历的标签——两边打架，而且极难发现。

支持格式：.pdf（pypdf）、.docx（标准库解压读 document.xml）、.md/.txt
"""

from __future__ import annotations

import json
import logging
import re
import zipfile
from datetime import datetime
from pathlib import Path

from . import profile_builder

logger = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parent.parent
UI_DIR = ROOT / "data" / "ui"
RESUME_FILE = UI_DIR / "resume.json"
FACTS_RESUME = ROOT / "knowledge" / "facts" / "resume.md"
TAGS_CACHE = ROOT / "knowledge" / "tags" / "resume_tags.json"
BACKUP_DIR = UI_DIR / "resume_backup"

MAX_CHARS = 60000
MIN_CHARS = 120          # 低于这个数基本是扫描件/图片，抽不出字


def extract_text(path: Path) -> str:
    """从文件抽纯文本。抽不出来就抛，不猜。"""
    suffix = path.suffix.lower()
    if suffix == ".pdf":
        from pypdf import PdfReader
        reader = PdfReader(str(path))
        text = "\n".join((p.extract_text() or "") for p in reader.pages)
    elif suffix == ".docx":
        # 不引 python-docx：只要文字，解压读 document.xml 就够，
        # 段落标记 <w:p> 换成换行，其余标签全部去掉。
        with zipfile.ZipFile(path) as z:
            xml = z.read("word/document.xml").decode("utf-8", "ignore")
        xml = re.sub(r"</w:p>", "\n", xml)
        xml = re.sub(r"<w:tab[^>]*/>", "\t", xml)
        text = re.sub(r"<[^>]+>", "", xml)
    elif suffix in (".md", ".txt", ".markdown"):
        text = path.read_text(encoding="utf-8", errors="ignore")
    else:
        raise ValueError(f"不支持的文件类型：{suffix or '无扩展名'}")

    text = re.sub(r"[ \t\u00a0]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return text[:MAX_CHARS]


def derive(text: str) -> dict:
    """简历正文 → 岗位画像（target_roles 带权重）。不写任何配置。"""
    return profile_builder.derive(text)


def _load() -> dict:
    try:
        return json.loads(RESUME_FILE.read_text(encoding="utf-8")) or {}
    except (OSError, json.JSONDecodeError):
        return {}


def _save(data: dict) -> None:
    UI_DIR.mkdir(parents=True, exist_ok=True)
    RESUME_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")


def current() -> dict:
    """当前简历：{filename, chars, uploaded_at, roles, skills, strengths, weaknesses}"""
    data = _load()
    if not data and FACTS_RESUME.exists():
        # 没上传过，但仓库里本来就有一份手写简历：当作"已有简历"展示，
        # 只是没有画像——画像要用户点一次识别才生成（省一次模型调用）
        return {"filename": "knowledge/facts/resume.md", "chars": len(
            FACTS_RESUME.read_text(encoding="utf-8")), "uploaded_at": "",
            "roles": [], "skills": [], "strengths": [], "weaknesses": [],
            "text_preview": FACTS_RESUME.read_text(encoding="utf-8")[:600],
            "source": "builtin"}
    return data


def ingest(path: Path, filename: str | None = None) -> dict:
    """上传一份简历：抽文本 → 推画像 → 落盘 → 清判定缓存。"""
    text = extract_text(path)
    if len(text) < MIN_CHARS:
        raise ValueError(
            f"只抽出 {len(text)} 字，可能是扫描件或图片版 PDF。"
            "请换一份可选中文字的 PDF，或直接传 .md/.docx")

    preview = derive(text)

    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    if FACTS_RESUME.exists():
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        (BACKUP_DIR / f"resume_{stamp}.md").write_text(
            FACTS_RESUME.read_text(encoding="utf-8"), encoding="utf-8")

    # 判定链路读的是事实层这份文件，不更新的话左栏和投递判定会用两份简历
    FACTS_RESUME.parent.mkdir(parents=True, exist_ok=True)
    FACTS_RESUME.write_text(text, encoding="utf-8")

    # 缓存不清，新简历不生效
    if TAGS_CACHE.exists():
        TAGS_CACHE.unlink()
        logger.info("已清除简历标签缓存：%s", TAGS_CACHE)

    data = {
        "filename": filename or path.name,
        "chars": len(text),
        "uploaded_at": datetime.now().isoformat(timespec="seconds"),
        "roles": preview.get("target_roles") or [],
        "skills": preview.get("skill_tags") or [],
        "strengths": preview.get("strengths") or [],
        "weaknesses": preview.get("weaknesses") or [],
        "text_preview": text[:600],
        "source": "upload",
    }
    _save(data)
    return data


def rerun_derive() -> dict:
    """不重新上传，只按当前事实层简历重算画像。"""
    if not FACTS_RESUME.exists():
        raise FileNotFoundError("没有简历可分析")
    text = FACTS_RESUME.read_text(encoding="utf-8")
    preview = derive(text)
    data = _load() or {"filename": "knowledge/facts/resume.md", "chars": len(text),
                       "source": "builtin"}
    data.update({
        "roles": preview.get("target_roles") or [],
        "skills": preview.get("skill_tags") or [],
        "strengths": preview.get("strengths") or [],
        "weaknesses": preview.get("weaknesses") or [],
        "derived_at": datetime.now().isoformat(timespec="seconds"),
    })
    _save(data)
    return data
