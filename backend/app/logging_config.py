from __future__ import annotations

import logging
import os
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path


class _WinResetFilter(logging.Filter):
    """Windows-only: гасит безвредный шум asyncio от ProactorEventLoop.

    Когда клиент (Tauri WebView) рвёт TCP-соединение, ``_call_connection_lost``
    бросает ``ConnectionResetError: [WinError 10054]`` на уже закрытом сокете и
    asyncio пишет это как ERROR. См. https://bugs.python.org/issue39010.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        exc = record.exc_info
        if exc and isinstance(exc[1], ConnectionResetError):
            return False
        return True


def init_logging(data_dir: Path) -> None:
    """Configure Python logging with RotatingFileHandler for the sidecar.

    Overrides uvicorn's default log configuration. Logs are written to
    ``{data_dir}/logs/sidecar.log`` with rotation at 5 MB and 3 backups.
    """
    log_dir = data_dir / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)

    level = logging.DEBUG if os.environ.get("QAZTRIBER_DEBUG") == "1" else logging.INFO

    handler = RotatingFileHandler(
        log_dir / "sidecar.log",
        maxBytes=5 * 1024 * 1024,  # 5 MB
        backupCount=3,
        encoding="utf-8",
    )
    handler.setFormatter(
        logging.Formatter(
            "%(asctime)s [%(levelname)s] %(name)s:%(lineno)d — %(message)s",
            datefmt="%Y-%m-%dT%H:%M:%S",
        )
    )

    logging.basicConfig(level=level, handlers=[handler], force=True)

    if sys.platform == "win32":
        logging.getLogger("asyncio").addFilter(_WinResetFilter())
