"""统一模型调用层：封装 local/cloud LLM 与本地 embedding。

上层模块只调用本模块的 chat() / embed()，不感知具体 provider。
"""
import json
import logging
import re
from pathlib import Path
from typing import Any

import httpx
from pydantic import BaseModel, ValidationError

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).parent.parent
MODELS_CONFIG = PROJECT_ROOT / "config" / "models.yaml"

# 显式写明上下文长度，不依赖 Ollama 各版本的默认值。
# 中文在 qwen 的词表里大约 1 字 = 1 token：一份 1800 字简历 + 抽取指令约
# 2500 token，一篇 JD 更短，4096 足够。调到 8192 实测反而更慢——
# KV cache 翻倍后统一内存吃紧，单条抽取从 40 秒掉到 4 分钟，得不偿失。
OLLAMA_NUM_CTX = 4096

# 单次调用上限。14B 在本机正常情况：单条 JD 抽取 15-40 秒，
# 整份简历抽取 1-4 分钟（最长的一次）。240 秒够用；
# 再长只会让"模型卡住"时白等，判断不了是慢还是死。
LLM_TIMEOUT = 240.0


def _load_config() -> dict:
    import yaml
    with open(MODELS_CONFIG, encoding="utf-8") as f:
        return yaml.safe_load(f)


class LLMError(Exception):
    """LLM 调用失败"""


class LLMClient:
    def __init__(self, config: dict | None = None):
        self.config = config or _load_config()

    def _provider_config(self, provider: str | None = None) -> dict:
        p = provider or self.config.get("provider", "local")
        if p not in ("local", "cloud"):
            raise LLMError(f"未知 provider: {p}")
        cfg = self.config.get(p, {})
        if not cfg.get("base_url") or not cfg.get("model"):
            raise LLMError(f"provider {p} 配置不完整")
        return cfg

    def chat(
        self,
        messages: list[dict],
        response_format: str = "json",
        temperature: float = 0.1,
        max_retries: int = 1,
        model: BaseModel | None = None,
    ) -> dict | str:
        """调用生成模型。

        Args:
            messages: OpenAI 格式消息列表
            response_format: "json" 要求返回 JSON，否则为 "text"
            temperature: 采样温度
            max_retries: JSON 解析失败时的重试次数
            model: 可选 Pydantic 模型，传入则做结构校验

        Returns:
            response_format=json 时返回 dict；否则返回 str
        """
        providers = [self.config.get("provider", "local")]
        if self.config.get("fallback_to_local") and providers[0] == "cloud":
            providers.append("local")

        last_error = None
        for provider in providers:
            try:
                cfg = self._provider_config(provider)
                result = self._chat_once(cfg, messages, response_format, temperature)
                content = result["choices"][0]["message"]["content"]

                if response_format == "json":
                    content = self._clean_json(content)
                    for attempt in range(max_retries + 1):
                        try:
                            data = json.loads(content)
                            if model is not None:
                                data = model(**data).model_dump()
                            return data
                        except (json.JSONDecodeError, ValidationError) as e:
                            last_error = e
                            logger.warning("JSON 解析失败 (%s/%s): %s", attempt + 1, max_retries + 1, e)
                            if attempt < max_retries:
                                result = self._chat_once(cfg, messages, response_format, temperature)
                                content = self._clean_json(result["choices"][0]["message"]["content"])
                    raise LLMError(f"JSON 解析重试 {max_retries} 次后仍失败: {last_error}")
                return content

            except LLMError as e:
                last_error = e
                logger.warning("provider=%s 调用失败: %s", provider, e)
                if provider == "cloud" and self.config.get("fallback_to_local"):
                    logger.info("回退到 local provider")
                    continue
                raise
            except httpx.HTTPError as e:
                last_error = e
                logger.warning("provider=%s HTTP 错误: %s", provider, e)
                if provider == "cloud" and self.config.get("fallback_to_local"):
                    continue
                raise LLMError(f"LLM 调用失败: {e}") from e

        raise LLMError(f"所有 provider 均失败: {last_error}")

    def _chat_once(self, cfg: dict, messages: list[dict], response_format: str, temperature: float) -> dict:
        base = (cfg.get("base_url") or "").rstrip("/")
        is_ollama = "11434" in base or cfg.get("api_key") == "ollama"

        if is_ollama:
            # 走 Ollama 原生接口，关键在 think=False：
            # qwen3 默认开启思考，会先生成几百字内部推理再吐结果——
            # 同一个 JD 抽取任务实测 165s（思考）vs 14s（不思考），
            # 而且思考内容一抖动，结论就跟着变，导致同一输入判断不一致。
            #
            # num_ctx 显式给：不依赖版本默认值，也避免有人调大后把内存拖垮。
            url = base.replace("/v1", "") + "/api/chat"
            payload = {
                "model": cfg["model"],
                "messages": messages,
                "stream": False,
                "think": False,
                "options": {"temperature": temperature, "num_ctx": OLLAMA_NUM_CTX},
            }
            if response_format == "json":
                payload["format"] = "json"
            with httpx.Client(timeout=LLM_TIMEOUT) as client:
                resp = client.post(url, json=payload)
                resp.raise_for_status()
                data = resp.json()
            # 统一成 OpenAI 结构，下游无需改动
            return {"choices": [{"message": {"content": (data.get("message") or {}).get("content", "")}}]}

        payload = {
            "model": cfg["model"],
            "messages": messages,
            "stream": False,
            "options": {"temperature": temperature},
        }
        if response_format == "json":
            payload["format"] = "json"

        url = cfg["base_url"].rstrip("/") + "/chat/completions"
        headers = {"Content-Type": "application/json"}
        api_key = cfg.get("api_key", "")
        if api_key and api_key != "ollama":
            headers["Authorization"] = f"Bearer {api_key}"

        with httpx.Client(timeout=LLM_TIMEOUT) as client:
            resp = client.post(url, json=payload, headers=headers)
            resp.raise_for_status()
            return resp.json()

    @staticmethod
    def _clean_json(content: str) -> str:
        """去掉模型可能输出的 markdown 代码块包裹。"""
        content = content.strip()
        content = re.sub(r"^```(?:json)?\s*", "", content)
        content = re.sub(r"\s*```$", "", content)
        return content.strip()

    def embed(self, texts: list[str]) -> list[list[float]]:
        """用本地 bge-m3 生成 embedding，不切换 provider。"""
        cfg = self.config.get("embedding", {})
        base_url = cfg.get("base_url", "http://127.0.0.1:11434/v1")
        model = cfg.get("model", "bge-m3")

        url = base_url.rstrip("/") + "/embeddings"
        with httpx.Client(timeout=120.0) as client:
            resp = client.post(url, json={"model": model, "input": texts})
            resp.raise_for_status()
            data = resp.json()

        # OpenAI 兼容格式: {"data": [{"embedding": [...]}, ...]}
        items = sorted(data["data"], key=lambda x: x.get("index", 0))
        return [item["embedding"] for item in items]


# 模块级单例，供其他模块直接导入使用
_client: LLMClient | None = None


def get_client() -> LLMClient:
    global _client
    if _client is None:
        _client = LLMClient()
    return _client


def reset() -> None:
    """丢弃缓存的客户端，下次调用重新读 models.yaml。

    页面改完配置必须调它：单例是启动时按旧配置建的，
    不重置就会出现"保存成功、实际还在用旧模型"。
    """
    global _client
    _client = None


def chat(*args, **kwargs):
    return get_client().chat(*args, **kwargs)


def embed(*args, **kwargs):
    return get_client().embed(*args, **kwargs)
