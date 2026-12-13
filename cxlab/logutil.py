# -*- coding: utf-8 -*-
"""日志：控制台 + 文件双通道（自动脱敏 API Key / 手机号）。"""
import logging
import os
import re
import sys
from datetime import datetime
from pathlib import Path


_MASK_RULES = [
    (re.compile(r"sk-[A-Za-z0-9]{12,}"), "sk-****"),
    (re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)"), "1**********"),
    (re.compile(r"(?im)\b(authorization|cookie|set-cookie)\s*:\s*[^\r\n]+"), r"\1: ****"),
    (re.compile(r"""(?i)\b(password|passwd|pwd|api_key|token|access_token|sms_code)["']?\s*[=:]\s*(?:"[^"\n]*"|'[^'\n]*'|[^\r\n&;,]+)"""), r"\1=****"),
    (re.compile(r"(?i)\bdpapi:[^\s,;]+"), "dpapi:****"),
]


def mask_text(text: str) -> str:
    for pattern, replacement in _MASK_RULES:
        text = pattern.sub(replacement, text)
    return text


class MaskFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        # Tracebacks and stack_info are appended after logging filters run.
        return mask_text(super().format(record))


class MaskFilter(logging.Filter):
    """把密钥/手机号从日志里抹掉——日志会被贴到 issue、也会留在本地很久。"""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
        except Exception:  # noqa: BLE001
            return True
        masked = mask_text(msg)
        if masked != msg:
            record.msg, record.args = masked, ()
        return True


def new_run_log(log_dir: str | Path) -> Path:
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    return Path(log_dir).resolve() / f"run_{timestamp}_{os.getpid()}.log"


def setup_logging(log_dir: str | Path, level: str = "INFO", *,
                  logfile: str | Path | None = None) -> logging.Logger:
    logfile = new_run_log(log_dir) if logfile is None else Path(logfile)
    log_path = Path(log_dir)
    log_path.mkdir(parents=True, exist_ok=True)

    logger = logging.getLogger("cxlab")
    logger.setLevel(getattr(logging, str(level).upper(), logging.INFO))
    for handler in list(logger.handlers):
        if isinstance(handler.formatter, MaskFormatter):
            logger.removeHandler(handler)
            handler.close()
    logger.propagate = False

    fmt = MaskFormatter("%(asctime)s [%(levelname)s] %(message)s", "%H:%M:%S")

    mask = MaskFilter()

    console = logging.StreamHandler(sys.stdout)
    console.setFormatter(fmt)
    console.addFilter(mask)
    logger.addHandler(console)

    file_handler = logging.FileHandler(logfile, encoding="utf-8")
    file_handler.setFormatter(fmt)
    file_handler.addFilter(mask)
    logger.addHandler(file_handler)

    logger.info(f"日志文件: {logfile.resolve()}")
    return logger
