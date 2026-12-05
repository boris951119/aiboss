"""统一日志配置：控制台 + 文件双输出，按日期分文件。

用法：
    from .logger import get_logger
    logger = get_logger(__name__)
    logger.info("...")
"""
import logging
import sys
from datetime import datetime
from pathlib import Path

PROJECT_ROOT = Path(__file__).parent.parent
LOG_DIR = PROJECT_ROOT / "data" / "logs"
LOG_DIR.mkdir(parents=True, exist_ok=True)

# 当天日志文件
LOG_FILE = LOG_DIR / f"aiboss_{datetime.now().strftime('%Y%m%d')}.log"

_CONFIGURED = False


def setup(level: str = "INFO") -> None:
    """配置全局日志（幂等，重复调用不重复添加 handler）。"""
    global _CONFIGURED
    if _CONFIGURED:
        return

    root = logging.getLogger()
    root.setLevel(getattr(logging, level.upper(), logging.INFO))

    fmt = logging.Formatter(
        "%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    # 控制台
    console = logging.StreamHandler(sys.stdout)
    console.setFormatter(fmt)
    root.addHandler(console)

    # 文件
    file_handler = logging.FileHandler(LOG_FILE, encoding="utf-8")
    file_handler.setFormatter(fmt)
    root.addHandler(file_handler)

    _CONFIGURED = True
    logging.getLogger(__name__).info("日志系统已初始化: %s", LOG_FILE)


def get_logger(name: str) -> logging.Logger:
    """获取 logger，自动确保日志系统已配置。"""
    setup()
    return logging.getLogger(name)


def log_event(event: str, detail: dict | None = None, level: str = "INFO") -> None:
    """记录结构化事件到日志（JSON 格式单行）。"""
    import json
    logger = get_logger("event")
    payload = {"event": event, "time": datetime.now().isoformat()}
    if detail:
        payload["detail"] = detail
    getattr(logger, level.lower())(json.dumps(payload, ensure_ascii=False))


# ---------------------------------------------------------------------------
# 模块级快捷方法：允许 `from src import logger` 后直接 logger.info(...)。
# cdp_run.py / visual_run.py 都是这么用的，没有这层代理会 AttributeError。
# ---------------------------------------------------------------------------
def _lvl() -> logging.Logger:
    setup()
    return logging.getLogger("aiboss")


def debug(msg: str, *a, **kw) -> None:
    _lvl().debug(msg, *a, **kw)


def info(msg: str, *a, **kw) -> None:
    _lvl().info(msg, *a, **kw)


def warning(msg: str, *a, **kw) -> None:
    _lvl().warning(msg, *a, **kw)


def error(msg: str, *a, **kw) -> None:
    _lvl().error(msg, *a, **kw)


def exception(msg: str, *a, **kw) -> None:
    _lvl().exception(msg, *a, **kw)

