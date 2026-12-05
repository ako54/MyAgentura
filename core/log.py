"""Логи агента.

workspace/logs/agent.log  — всё: запуск, запросы, шаги модели, вызовы инструментов, ответы, ошибки
workspace/logs/errors.log — только предупреждения и ошибки, с полным traceback

Файлы ротируются (agent.log до 5 МБ × 5 штук, errors.log до 2 МБ × 5), секреты из .env маскируются.
Уровень вывода в консоль — LOG_CONSOLE_LEVEL (INFO / WARNING / ERROR), в файл — LOG_LEVEL (DEBUG / INFO).
"""
from __future__ import annotations

import logging
import os
import sys
import threading
from logging.handlers import RotatingFileHandler

from . import config

LOG_DIR = config.WORKSPACE / "logs"
# у каждого процесса свои файлы (два процесса в одном файле ломают ротацию на Windows)
PREFIX = os.getenv("LOG_PREFIX", "agent")
FULL_FILE = f"{PREFIX}.log"
ERRORS_FILE = "errors.log" if PREFIX == "agent" else f"{PREFIX}_errors.log"
SECRET_VARS = ("TG_TOKEN", "SMTP_APP_PASSWORD", "SMTP_PASSWORD", "OPENAI_API_KEY", "API_KEY")

log = logging.getLogger("agent")
_console: logging.Handler | None = None


class _MaskSecrets(logging.Filter):
    def __init__(self):
        super().__init__()
        self.secrets = [v for v in (os.getenv(k, "").strip() for k in SECRET_VARS) if len(v) >= 6]

    def filter(self, record: logging.LogRecord) -> bool:
        if self.secrets:
            msg = record.getMessage()
            masked = msg
            for s in self.secrets:
                masked = masked.replace(s, "***")
            if masked != msg:
                record.msg, record.args = masked, ()
        return True


def _setup():
    if log.handlers:
        return
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    log.setLevel(logging.DEBUG)
    log.propagate = False
    mask = _MaskSecrets()
    file_fmt = logging.Formatter("%(asctime)s %(levelname)-7s [%(threadName)s] %(name)s: %(message)s",
                                 "%Y-%m-%d %H:%M:%S")

    full = RotatingFileHandler(LOG_DIR / FULL_FILE, maxBytes=5_000_000, backupCount=5, encoding="utf-8")
    full.setLevel(getattr(logging, config.env_str("LOG_LEVEL", "INFO").upper(), logging.INFO))
    full.setFormatter(file_fmt)
    full.addFilter(mask)

    errors = RotatingFileHandler(LOG_DIR / ERRORS_FILE, maxBytes=2_000_000, backupCount=5, encoding="utf-8")
    errors.setLevel(logging.WARNING)
    errors.setFormatter(file_fmt)
    errors.addFilter(mask)

    global _console
    _console = logging.StreamHandler(sys.stdout)
    _console.setLevel(getattr(logging, config.env_str("LOG_CONSOLE_LEVEL", "INFO").upper(), logging.INFO))
    _console.setFormatter(logging.Formatter("%(asctime)s %(message)s", "%H:%M:%S"))
    _console.addFilter(mask)

    for h in (full, errors, _console):
        log.addHandler(h)

    # предупреждения библиотек (requests, urllib3 и т.п.) — тоже в наши файлы
    lib = logging.getLogger()
    lib.setLevel(logging.WARNING)
    lib.addHandler(full)
    lib.addHandler(errors)
    logging.captureWarnings(True)

    # необработанные ошибки — в errors.log с traceback
    def _excepthook(exc_type, exc, tb):
        if issubclass(exc_type, KeyboardInterrupt):
            sys.__excepthook__(exc_type, exc, tb)
            return
        log.critical("Необработанная ошибка", exc_info=(exc_type, exc, tb))

    def _thread_hook(args):
        if args.exc_type is SystemExit:
            return
        log.critical(f"Необработанная ошибка в потоке {args.thread.name if args.thread else '?'}",
                     exc_info=(args.exc_type, args.exc_value, args.exc_traceback))

    sys.excepthook = _excepthook
    threading.excepthook = _thread_hook


def set_console_level(level: str):
    if _console:
        _console.setLevel(getattr(logging, level.upper(), logging.INFO))


def short(value, n: int = 300) -> str:
    """Укорачивает длинные значения для лога (и убирает переводы строк)."""
    s = str(value).replace("\r", "").replace("\n", " | ")
    return s if len(s) <= n else s[:n] + f"…(+{len(s) - n})"


_setup()
