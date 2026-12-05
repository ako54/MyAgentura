"""Настройки агента. Всё берётся из .env (или переменных окружения), здесь только значения по умолчанию."""
import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent


def _load_env():
    try:
        from dotenv import load_dotenv
        load_dotenv(BASE_DIR / ".env", override=False)
        return
    except ImportError:
        pass
    p = BASE_DIR / ".env"
    if p.exists():
        for line in p.read_text(encoding="utf-8-sig").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


_load_env()


def env_str(name: str, default: str = "") -> str:
    return os.getenv(name, default).strip()


def env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)).strip())
    except ValueError:
        return default


def env_bool(name: str, default: bool = False) -> bool:
    v = os.getenv(name)
    if v is None:
        return default
    return v.strip().lower() in ("1", "true", "yes", "on", "да")


# ---------- модель ----------
MODEL = env_str("OLLAMA_MODEL", "gemma4:12b")
OLLAMA_URL = env_str("OLLAMA_URL", "http://localhost:11434").rstrip("/")
NUM_CTX = env_int("NUM_CTX", 16384)
NUM_PREDICT = env_int("NUM_PREDICT", 4096)
TEMPERATURE = float(env_str("TEMPERATURE", "0.3") or 0.3)
KEEP_ALIVE = env_str("KEEP_ALIVE", "45m")
REQUEST_TIMEOUT = env_int("REQUEST_TIMEOUT", 300)
# Перезагружать модель, если её процесс занял в RAM больше N ГБ (утечка на AMD/Vulkan). 0 — выключить.
# Сторож памяти. На AMD/Vulkan процесс модели резервирует (private) 17–22 ГБ — это плато, а не утечка:
# реально в RAM ~9 ГБ. Опасно только одно — исчерпать лимит выделения памяти Windows (RAM + файл подкачки),
# тогда bad_alloc. Поэтому модель перезагружается, только если до лимита осталось меньше LLM_COMMIT_MIN_GB.
LLM_COMMIT_MIN_GB = float(env_str("LLM_COMMIT_MIN_GB", "3") or 0)
LLM_RAM_LIMIT_GB = float(env_str("LLM_RAM_LIMIT_GB", "0") or 0)     # старый порог по размеру процесса; 0 — выкл
# THINK: 0 — выкл, 1 — всегда, auto — включать «размышления» только для сложных задач
THINK = env_str("OLLAMA_THINK", "auto").lower()

# ---------- агент ----------
OWNER = env_str("OWNER_NAME", "Алекс")
AGENT_NAME = env_str("AGENT_NAME", "БРЕЙН")
MAX_STEPS = env_int("MAX_STEPS", 15)
TOOL_RESULT_LIMIT = env_int("TOOL_RESULT_LIMIT", 6000)   # символов результата инструмента в текущем запросе
TOOL_RESULT_KEEP = env_int("TOOL_RESULT_KEEP", 1200)     # сколько оставлять в истории для следующих запросов
# Сжатие истории в резюме: когда сообщений больше HISTORY_MAX_MESSAGES или ~токенов больше HISTORY_BUDGET.
# Дословно остаются последние HISTORY_KEEP_LAST сообщений, старое — в резюме и в памяти по смыслу.
# Меньше — быстрее пересчёт при сбросе кэша (~300 ток/с на RX 6800 XT), больше — агент дословно помнит дольше.
HISTORY_BUDGET = env_int("HISTORY_BUDGET", 6000)
HISTORY_MAX_MESSAGES = env_int("HISTORY_MAX_MESSAGES", 40)
HISTORY_KEEP_LAST = env_int("HISTORY_KEEP_LAST", 10)
AUTO_APPROVE = env_bool("AUTO_APPROVE", True)
ALWAYS_CONFIRM = {s.strip() for s in env_str(
    "ALWAYS_CONFIRM", "delete_file,power,kill_process,send_email").split(",") if s.strip()}

# ---------- пути ----------
TOOLS_DIR = BASE_DIR / "tools"
SKILLS_DIR = BASE_DIR / "skills"
PROMPTS_DIR = BASE_DIR / "prompts"
WORKSPACE = (BASE_DIR / "workspace").resolve()
WORKSPACE.mkdir(exist_ok=True)
HISTORY_FILE = WORKSPACE / "tg_history.json"
MEMORY_FILE = WORKSPACE / "memory.json"
REMINDERS_FILE = WORKSPACE / "reminders.json"
