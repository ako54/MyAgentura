"""Ядро локального ИИ-агента: Ollama + инструменты (tools/) + скиллы-инструкции (skills/)."""
from . import config, context, log as _log, llm, memory, scheduler, session, skills, tools
from .log import log


def boot(verbose: bool = True):
    """Загружает всё: встроенные инструменты, tools/*.py, скиллы, историю."""
    from . import builtin, scheduler  # noqa: F401  регистрируют базовые инструменты
    tools.load_tool_modules(verbose)
    skills.load_skills(verbose)
    llm.set_known_tools(tools.REGISTRY.keys())
    session.load_all()


def start(verbose: bool = True):
    """Полный запуск: Ollama, модель, зрение, инструменты, скиллы, напоминания."""
    llm.ensure_running()
    llm.pick_model()
    caps = llm.capabilities()
    context.VISION = "vision" in caps
    if verbose:
        log.info(f"Модель: {llm.model} | возможности: {', '.join(caps) or '?'} | контекст: {config.NUM_CTX} "
              f"| think: {config.THINK}")
    boot(verbose)
    from . import scheduler
    scheduler.start()
    if verbose:
        log.info("Инструменты: " + ", ".join(f"{g}={n}" for g, n in sorted(tools.group_counts().items())))
    if "tools" not in caps and caps:
        log.warning(f"Модель {llm.model} не заявляет поддержку tools — вызовы будут распознаваться из текста.")


def prewarm():
    """Загружает модель в память заранее, чтобы первый ответ был быстрым."""
    try:
        llm.chat([{"role": "user", "content": "ok"}], None, num_predict=1)
        log.info("Модель прогрета.")
    except Exception as e:
        log.exception(f"Прогрев модели не удался: {e}")


__all__ = ["config", "context", "llm", "memory", "session", "skills", "tools", "boot"]
