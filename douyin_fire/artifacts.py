from __future__ import annotations

import hashlib
import logging
import re
import sys
from datetime import date
from logging.handlers import RotatingFileHandler
from pathlib import Path


LOG_MAX_BYTES = 2_000_000
LOG_BACKUP_COUNT = 5


def configure_logging(logs_dir: Path) -> logging.Logger:
    logs_dir.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("douyin_fire")
    logger.setLevel(logging.INFO)
    for handler in logger.handlers:
        handler.close()
    logger.handlers.clear()
    formatter = logging.Formatter("%(asctime)s %(levelname)s %(message)s")

    file_handler = RotatingFileHandler(
        logs_dir / "app.log",
        maxBytes=LOG_MAX_BYTES,
        backupCount=LOG_BACKUP_COUNT,
        encoding="utf-8",
    )
    file_handler.setFormatter(formatter)
    logger.addHandler(file_handler)

    if sys.stderr is not None:
        console_handler = logging.StreamHandler()
        console_handler.setFormatter(formatter)
        logger.addHandler(console_handler)
    return logger


def safe_contact_id(identity_key: str) -> str:
    suffix = hashlib.sha256(identity_key.encode("utf-8")).hexdigest()[:10]
    return f"contact_{suffix}"


def artifact_path(screenshots_dir: Path, local_day: date, identity_key: str, failure_type: str) -> Path:
    screenshots_dir.mkdir(parents=True, exist_ok=True)
    safe_kind = re.sub(r"[^A-Za-z0-9_-]+", "_", failure_type).strip("_") or "artifact"
    return screenshots_dir / f"{local_day.isoformat()}_{safe_contact_id(identity_key)}_{safe_kind}.png"
