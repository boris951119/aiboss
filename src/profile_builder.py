"""画像推导：从简历生成 target_roles / skill_tags / strengths / weaknesses。

- 用 llm_client 输出结构化 JSON
- Pydantic 校验，失败重试
- 写入 profile.yaml，不覆盖 calibration 字段
- 提供审阅接口（生成后需用户确认才生效）
"""
import logging
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from . import config_loader, llm_client

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).parent.parent
FACTS_RESUME = PROJECT_ROOT / "knowledge" / "facts" / "resume.md"


class TargetRole(BaseModel):
    name: str
    weight: float = Field(ge=0.0, le=1.0)
    keywords: list[str] = Field(default_factory=list)


class ProfileData(BaseModel):
    target_roles: list[TargetRole] = Field(default_factory=list)
    skill_tags: list[str] = Field(default_factory=list)
    strengths: list[str] = Field(default_factory=list)
    weaknesses: list[str] = Field(default_factory=list)


SYSTEM_PROMPT = """你是简历分析助手。从简历提取岗位画像，输出严格 JSON。

要求：
1. target_roles: 适合的岗位方向数组，每个含 name（岗位名）、weight（0-1 匹配度）、keywords（该方向的关键词，必须是简历中真实出现的词）
2. skill_tags: 技能标签数组，只列简历明确提到的技能，不要推测
3. strengths: 优势数组，基于简历的项目和经历
4. weaknesses: 明显缺失的能力（如简历完全没提及的），没有则空数组

注意：
- Java 和 JavaScript 是不同技能；Agent/智能体/LLM应用视为同一方向
- weight 反映该岗位方向与简历的匹配程度，最高不超过 0.95
- keywords 必须是简历原文出现过的词，不要编造

输出格式（严格 JSON，无其他文字）：
{"target_roles":[{"name":"...","weight":0.9,"keywords":["..."]}],"skill_tags":["..."],"strengths":["..."],"weaknesses":["..."]}"""


def derive(resume_text: str | None = None) -> dict:
    """从简历推导画像，返回结构化数据（不写库）。"""
    if resume_text is None:
        if not FACTS_RESUME.exists():
            raise FileNotFoundError(f"事实层简历不存在: {FACTS_RESUME}，请先运行 ingest.build()")
        resume_text = FACTS_RESUME.read_text(encoding="utf-8")

    messages = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": f"简历：\n{resume_text}"},
    ]
    data = llm_client.chat(messages, response_format="json", model=ProfileData)
    return data


def preview(resume_text: str | None = None) -> dict:
    """生成画像预览（供前端审阅，不写入配置）。"""
    return derive(resume_text)


def apply(profile_data: dict) -> dict:
    """把画像写入 profile.yaml，保留 calibration 字段。"""
    current = config_loader.load("profile.yaml")
    calibration = current.get("calibration", {
        "last_run": None, "sample_count": 0, "history": [],
    })

    new_data = {
        "target_roles": profile_data.get("target_roles", []),
        "skill_tags": profile_data.get("skill_tags", []),
        "strengths": profile_data.get("strengths", []),
        "weaknesses": profile_data.get("weaknesses", []),
        "calibration": calibration,
    }
    config_loader.save("profile.yaml", new_data)
    logger.info("画像已写入 profile.yaml")
    return new_data


def derive_and_apply(resume_text: str | None = None) -> dict:
    """推导并应用（一步完成，跳过审阅）。"""
    return apply(derive(resume_text))
