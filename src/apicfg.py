"""模型 API 配置：读写 models.yaml + 连通自检。

为什么要有这一层
----------------
模型 API 是"用了才知道"的前置条件。本地 Ollama 没启动、云端 key 没填，
表现都是同一句话——聊天不回、开始投递报错。用户在页面上找不到原因，
只能去翻配置文件和日志。所以把配置搬进页面，并且把"通不通"直接测给他看。

两个容易踩的点
--------------
1. key 不回传明文。页面显示掩码，保存时若原样提交掩码，就保留服务端旧值，
   否则用户只改模型名也会把 key 清空。
2. 改完必须重置 llm_client 的单例。它读的是启动时的 models.yaml，
   不重置的话页面上"保存成功"，跑的仍是旧配置。
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from urllib.parse import urlparse

from src import config_loader, llm_client

MASK = "••••••••"
CACHE_FILE = Path(__file__).resolve().parent.parent / "data" / "ui" / "llm_probe.json"

# 最近一次自检结果。GET /api/state 会把它带上，但不会每次都去连模型——
# 一次 14B 的往返十几秒，轮询接口承受不了。
# 落一份到 data/ui/llm_probe.json：服务重启后仍能显示上次结论，不用重新跑一遍。
_LAST: dict = {"at": 0.0, "ok": None, "chat": None, "embed": None, "problems": []}


def _fingerprint(cfg: dict | None = None) -> str:
    cfg = cfg or config_loader.models()
    p = cfg.get("provider")
    sec = cfg.get(p) or {}
    emb = cfg.get("embedding") or {}
    return "|".join(str(x or "") for x in (
        p, sec.get("base_url"), sec.get("model"), emb.get("base_url"), emb.get("model")))


def _save_cache(out: dict, fp: str) -> None:
    try:
        CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
        CACHE_FILE.write_text(json.dumps({**out, "fp": fp}, ensure_ascii=False),
                              encoding="utf-8")
    except OSError:
        pass


def _from_cache() -> dict:
    """缓存只在配置没变时有效；改过地址/模型就必须重测。"""
    try:
        d = json.loads(CACHE_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return dict(_LAST)
    if d.get("fp") != _fingerprint():
        return dict(_LAST)
    return {
        "at": d.get("at") or 0.0,
        "ok": d.get("ok"),
        "chat": d.get("chat"),
        "embed": d.get("embed"),
        "problems": d.get("problems") or [],
    }


def _hint(key: str) -> str:
    key = (key or "").strip()
    if not key:
        return ""
    if key == "ollama":
        return "ollama（本地无需密钥）"
    if len(key) <= 8:
        return MASK
    return f"{key[:4]}{MASK}{key[-4:]}"


def read_public() -> dict:
    """给页面看的配置：不含明文密钥。"""
    m = config_loader.models()
    local = m.get("local") or {}
    cloud = m.get("cloud") or {}
    emb = m.get("embedding") or {}
    return {
        "provider": m.get("provider", "local"),
        "local": {"base_url": local.get("base_url", ""), "model": local.get("model", "")},
        "cloud": {"base_url": cloud.get("base_url", ""), "model": cloud.get("model", ""),
                  "api_key_set": bool((cloud.get("api_key") or "").strip()),
                  "api_key_hint": _hint(cloud.get("api_key", ""))},
        "embedding": {"base_url": emb.get("base_url", ""), "model": emb.get("model", "")},
        "fallback_to_local": bool(m.get("fallback_to_local")),
    }


def _check_url(url: str) -> str:
    u = urlparse(url or "")
    if u.scheme not in ("http", "https") or not u.netloc:
        raise ValueError(f"接口地址要写成 http(s)://主机:端口/v1 的形式：{url!r}")
    return url.rstrip("/")


def save(payload: dict) -> dict:
    """保存配置。api_key 传掩码或留空表示"不改"。"""
    m = config_loader.models()
    provider = (payload.get("provider") or m.get("provider") or "local").strip()
    if provider not in ("local", "cloud"):
        raise ValueError("模型来源只能是 本地 Ollama 或 云端 API")

    local = dict(m.get("local") or {})
    cloud = dict(m.get("cloud") or {})
    emb = dict(m.get("embedding") or {})

    if payload.get("local"):
        local["base_url"] = _check_url(payload["local"].get("base_url", local.get("base_url", "")))
        local["model"] = (payload["local"].get("model") or "").strip()
        if not local["model"]:
            raise ValueError("本地模型名不能为空，例如 qwen3:14b")
        local.setdefault("api_key", "ollama")

    if payload.get("cloud"):
        cloud["base_url"] = _check_url(payload["cloud"].get("base_url", cloud.get("base_url", "")))
        cloud["model"] = (payload["cloud"].get("model") or "").strip()
        if not cloud["model"]:
            raise ValueError("云端模型名不能为空，例如 deepseek-chat")
        key = payload["cloud"].get("api_key")
        if key is not None:
            key = key.strip()
            # 掩码 / 空 → 保留原值，避免"只改了模型名，key 被清掉"
            if key and MASK not in key:
                cloud["api_key"] = key

    if payload.get("embedding"):
        emb["base_url"] = _check_url(payload["embedding"].get("base_url", emb.get("base_url", "")))
        emb["model"] = (payload["embedding"].get("model") or "").strip()
        if not emb["model"]:
            raise ValueError("向量模型名不能为空，通常是 bge-m3")

    if provider == "cloud" and not (cloud.get("api_key") or "").strip():
        raise ValueError("选了云端 API 就必须填密钥")

    m.update({"provider": provider, "local": local, "cloud": cloud, "embedding": emb})
    config_loader.save("models.yaml", m)
    llm_client.reset()
    # 配置变了，上次的"通"不作数（磁盘缓存也要清，否则重启后还会显示旧结论）
    _LAST.update({"at": 0.0, "ok": None, "chat": None, "embed": None, "problems": []})
    try:
        CACHE_FILE.unlink(missing_ok=True)
    except OSError:
        pass
    return read_public()


def _problems(cfg: dict) -> list[str]:
    """静态完整性检查：不发请求就能看出来的问题。"""
    out = []
    provider = cfg.get("provider")
    sec = cfg.get(provider) or {}
    if provider == "cloud" and not (sec.get("api_key") or "").strip():
        out.append("云端 API 密钥没填")
    if not (sec.get("base_url") or "").strip():
        out.append("接口地址是空的")
    if not (sec.get("model") or "").strip():
        out.append("模型名是空的")
    if not (cfg.get("embedding", {}).get("base_url") or "").strip():
        out.append("向量模型地址是空的")
    return out


def status() -> dict:
    """给 /api/state 用的轻量状态：只做完整性检查 + 上次自检结论。"""
    cfg = config_loader.models()
    probs = _problems(cfg)
    sec = cfg.get(cfg.get("provider")) or {}
    last = _LAST if _LAST.get("at") else _from_cache()
    return {
        # 没测过就是"不知道"，不要谎报 ok：前端据此显示"未测试"
        "ok": (None if last.get("ok") is None else bool(last["ok"] and not probs)),
        "checked": last.get("ok"),
        "provider": cfg.get("provider"),
        "model": sec.get("model", ""),
        "base_url": sec.get("base_url", ""),
        "embedding": (cfg.get("embedding") or {}).get("model", ""),
        "problems": probs,
        "chat": last.get("chat"),
        "embed": last.get("embed"),
        "at": last.get("at") or 0,
    }


def probe(deep: bool = True) -> dict:
    """自检：完整性 + 真跑一次对话和一次向量。

    deep=False 只做完整性检查（启动脚本用它，不能卡在模型加载上）。
    """
    cfg = config_loader.models()
    probs = _problems(cfg)
    out = {"ok": not probs, "problems": probs, "chat": None, "embed": None,
           "at": time.time()}

    if deep and not probs:
        # 用独立实例测，并关掉 fallback：云端 key 错了会自动回退本地，
        # 那测出来是"本地通"，用户以为云配好了，实际每次都在偷偷降级。
        cfg2 = dict(cfg)
        cfg2["fallback_to_local"] = False
        client = llm_client.LLMClient(cfg2)

        t0 = time.time()
        try:
            ans = client.chat(
                [{"role": "user", "content": "只回复两个字：可以"}],
                response_format="text", temperature=0.0)
            out["chat"] = {"ok": True, "ms": int((time.time() - t0) * 1000),
                           "sample": str(ans)[:40]}
        except Exception as e:  # noqa: BLE001
            out["chat"] = {"ok": False, "ms": int((time.time() - t0) * 1000),
                           "error": f"{type(e).__name__}: {str(e)[:180]}"}
            out["ok"] = False

        t1 = time.time()
        try:
            v = client.embed(["连通性测试"])
            out["embed"] = {"ok": bool(v and v[0]), "ms": int((time.time() - t1) * 1000),
                            "dim": len(v[0]) if v and v[0] else 0}
        except Exception as e:  # noqa: BLE001
            out["embed"] = {"ok": False, "ms": int((time.time() - t1) * 1000),
                            "error": f"{type(e).__name__}: {str(e)[:180]}"}
            # 向量只用于"标签相似度"这一步，但它不通会让整个判定抛错，
            # 结果是每条岗位都走"保守跳过"——看着在跑，其实一条都投不出去。
            out["problems"].append("向量模型不通：所有岗位都会被保守跳过，必须配通")

    _LAST.update(out)
    _save_cache(out, _fingerprint())
    return out
