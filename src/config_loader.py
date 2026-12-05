"""配置读写封装：5 个 YAML 配置的加载、保存、格式校验。

写入采用原子替换（临时文件 + os.replace），避免写坏配置。
"""
import logging
import os
from pathlib import Path
from typing import Any

import yaml

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).parent.parent
CONFIG_DIR = PROJECT_ROOT / "config"

# 每个配置文件的顶层必需字段
REQUIRED_FIELDS = {
    "filters.yaml": ["location", "job_type", "salary_min", "experience",
                     "education", "industry", "company_size", "accept_outsourcing"],
    "profile.yaml": ["target_roles", "skill_tags", "strengths", "weaknesses"],
    "strategy.yaml": ["thresholds", "greetings", "outsource_keywords"],
    "models.yaml": ["provider", "local", "cloud", "embedding", "fallback_to_local"],
    "sites/boss.yaml": ["site", "base_url", "selectors", "filter_map"],
    # 视觉自动化配置（屏幕坐标 + OCR，不走 DOM）
    "sites/boss_visual.yaml": ["site", "window", "regions", "timing",
                              "behavior", "text_markers"],
}


class ConfigError(Exception):
    """配置读取/校验失败"""


def config_path(name: str) -> Path:
    """获取配置文件绝对路径。"""
    if name not in REQUIRED_FIELDS:
        raise ConfigError(f"未知配置文件: {name}")
    return CONFIG_DIR / name


def load(name: str) -> dict:
    """读取配置文件并校验必需字段。"""
    path = config_path(name)
    if not path.exists():
        raise ConfigError(f"配置文件不存在: {path}")
    try:
        with open(path, encoding="utf-8") as f:
            data = yaml.safe_load(f)
    except yaml.YAMLError as e:
        raise ConfigError(f"配置文件格式错误 {name}: {e}") from e

    if not isinstance(data, dict):
        raise ConfigError(f"配置文件顶层必须是映射: {name}")

    missing = [k for k in REQUIRED_FIELDS[name] if k not in data]
    if missing:
        raise ConfigError(f"配置文件 {name} 缺少必需字段: {', '.join(missing)}")

    return data


def save(name: str, data: dict) -> None:
    """原子写入配置文件。"""
    path = config_path(name)
    if not isinstance(data, dict):
        raise ConfigError("配置数据必须是 dict")

    missing = [k for k in REQUIRED_FIELDS[name] if k not in data]
    if missing:
        raise ConfigError(f"配置文件 {name} 缺少必需字段: {', '.join(missing)}")

    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            yaml.safe_dump(data, f, allow_unicode=True, sort_keys=False, default_flow_style=False)
        os.replace(tmp, path)
        logger.info("配置已保存: %s", name)
    finally:
        if tmp.exists():
            tmp.unlink()


def get(name: str, key: str, default: Any = None) -> Any:
    """读取配置的单个字段。"""
    return load(name).get(key, default)


def update(name: str, updates: dict) -> dict:
    """局部更新配置（读-改-写）。"""
    data = load(name)
    data.update(updates)
    save(name, data)
    return data


# 便捷访问函数
def filters() -> dict:
    return load("filters.yaml")


def profile() -> dict:
    return load("profile.yaml")


def strategy() -> dict:
    return load("strategy.yaml")


def models() -> dict:
    return load("models.yaml")


def site() -> dict:
    return load("sites/boss.yaml")
