"""知识库构建：解析简历/作品 → 事实层文件 + Chroma 向量索引。

- 简历支持 md / txt / pdf
- 脱敏：手机号、邮箱替换为占位符
- 切分：300-500 字片段，带 overlap
- embedding：bge-m3（本地），入 Chroma resume_facts 集合
"""
import logging
import re
from pathlib import Path

import chromadb

from . import llm_client

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).parent.parent
FACTS_DIR = PROJECT_ROOT / "knowledge" / "facts"
PORTFOLIO_DIR = FACTS_DIR / "portfolio"
VECTORS_DIR = PROJECT_ROOT / "knowledge" / "vectors"
CHUNK_SIZE = 400
CHUNK_OVERLAP = 80


def sanitize(text: str) -> str:
    """脱敏联系方式。"""
    text = re.sub(r"1[3-9]\d{9}", "[手机号]", text)
    text = re.sub(r"[\w.+-]+@[\w-]+\.[\w.]+", "[邮箱]", text)
    return text


def parse_resume(path: str | Path) -> str:
    """读取简历文本，支持 md/txt/pdf。"""
    path = Path(path)
    if not path.exists():
        raise FileNotFoundError(f"简历文件不存在: {path}")

    suffix = path.suffix.lower()
    if suffix in (".md", ".txt"):
        text = path.read_text(encoding="utf-8")
    elif suffix == ".pdf":
        from pypdf import PdfReader
        reader = PdfReader(str(path))
        text = "\n".join((p.extract_text() or "") for p in reader.pages)
    else:
        raise ValueError(f"不支持的简历格式: {suffix}（支持 md/txt/pdf）")

    return sanitize(text)


def chunk_text(text: str, size: int = CHUNK_SIZE, overlap: int = CHUNK_OVERLAP) -> list[str]:
    """按字数切分文本，带重叠。优先在段落/句子边界切。"""
    text = re.sub(r"\n{3,}", "\n\n", text.strip())
    chunks = []
    start = 0
    while start < len(text):
        end = min(start + size, len(text))
        if end < len(text):
            # 尝试在句子/段落边界结束
            boundary = max(text.rfind("\n", start + size // 2, end),
                           text.rfind("。", start + size // 2, end))
            if boundary > start + size // 2:
                end = boundary + 1
        chunk = text[start:end].strip()
        if chunk:
            chunks.append(chunk)
        start = end - overlap if end < len(text) else end
    return chunks


def _get_collection():
    """获取或创建 Chroma resume_facts 集合。"""
    VECTORS_DIR.mkdir(parents=True, exist_ok=True)
    client = chromadb.PersistentClient(path=str(VECTORS_DIR))
    return client.get_or_create_collection(
        name="resume_facts",
        metadata={"description": "简历与作品事实片段"},
    )


def build(resume_path: str | Path, portfolio_dir: str | Path | None = None) -> dict:
    """构建知识库。

    Args:
        resume_path: 简历文件路径
        portfolio_dir: 作品目录（每个 md 一个作品），默认 knowledge/facts/portfolio

    Returns:
        {"resume_chunks": N, "portfolio_files": N, "total_vectors": N}
    """
    FACTS_DIR.mkdir(parents=True, exist_ok=True)
    portfolio_dir = Path(portfolio_dir) if portfolio_dir else PORTFOLIO_DIR

    # 1. 解析简历并写入事实层
    resume_text = parse_resume(resume_path)
    facts_resume = FACTS_DIR / "resume.md"
    facts_resume.write_text(resume_text, encoding="utf-8")
    logger.info("简历已写入事实层: %s (%d 字)", facts_resume, len(resume_text))

    # 2. 收集作品文件
    items: list[tuple[str, str]] = []  # (source_id, text)
    for chunk in chunk_text(resume_text):
        items.append(("resume", chunk))

    portfolio_count = 0
    if portfolio_dir.exists():
        for f in sorted(portfolio_dir.glob("*.md")):
            if f.name.startswith("_"):
                continue
            text = sanitize(f.read_text(encoding="utf-8"))
            if not text.strip():
                continue
            portfolio_count += 1
            for chunk in chunk_text(text):
                items.append((f"portfolio:{f.stem}", chunk))

    if not items:
        raise ValueError("没有可索引的内容")

    # 3. embedding
    logger.info("生成 embedding: %d 个片段", len(items))
    vectors = llm_client.embed([text for _, text in items])

    # 4. 写入 Chroma
    collection = _get_collection()
    # 先清空旧数据（全量重建）
    existing = collection.get()
    if existing and existing.get("ids"):
        collection.delete(ids=existing["ids"])

    collection.add(
        ids=[f"{i:05d}" for i in range(len(items))],
        embeddings=vectors,
        documents=[text for _, text in items],
        metadatas=[{"source": src} for src, _ in items],
    )
    logger.info("向量索引已更新: %d 条", len(items))

    return {
        "resume_chunks": len([x for x in items if x[0] == "resume"]),
        "portfolio_files": portfolio_count,
        "total_vectors": len(items),
    }


def search(query: str, top_k: int = 3) -> list[dict]:
    """从知识库检索相关片段（供 match 模块使用）。"""
    collection = _get_collection()
    if collection.count() == 0:
        return []
    vector = llm_client.embed([query])[0]
    results = collection.query(query_embeddings=[vector], n_results=min(top_k, collection.count()))
    out = []
    for i, doc in enumerate(results["documents"][0]):
        out.append({
            "text": doc,
            "source": results["metadatas"][0][i].get("source", ""),
            "distance": results["distances"][0][i],
        })
    return out
