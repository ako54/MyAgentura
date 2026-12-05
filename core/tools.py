"""Реестр инструментов (функций, которые модель вызывает через tool_calls).

Как написать инструмент (файл в папке tools/):

    from core.tools import toolset, ToolError
    tool = toolset("web")          # группа инструментов

    @tool
    def my_tool(query: str, limit: int = 5) -> str:
        '''Первая строка — описание для модели.

        Args:
            query: что искать
            limit: сколько результатов
        '''
        if not query:
            raise ToolError("пустой запрос")      # -> [ERROR] пустой запрос
        return "результат"                        # -> [OK] результат
"""
from __future__ import annotations

import importlib
import inspect
import json
import re
import sys
import typing
from dataclasses import dataclass
from typing import Callable, get_type_hints

from . import config
from .log import log, short


class ToolError(Exception):
    """Понятная ошибка инструмента: текст уходит модели как [ERROR] ..."""


@dataclass
class Tool:
    name: str
    func: Callable
    schema: dict
    group: str = "core"
    dangerous: bool = False

    @property
    def description(self) -> str:
        return self.schema["function"]["description"]


REGISTRY: dict[str, Tool] = {}
LOAD_ERRORS: dict[str, str] = {}

# Описание групп — показывается модели, чтобы она могла подключить нужную
GROUPS = {
    "core": "файлы, команды, память, напоминания, калькулятор",
    "web": "поиск в интернете и чтение сайтов",
    "dev": "проекты с кодом: структура, чтение, правка, запуск, git, VS Code",
    "pc": "управление ПК: скриншот, программы, процессы, питание, мышь, клавиатура, буфер",
    "sales": "поиск компаний и контактов, CRM, email-рассылка",
    "kb": "база знаний: добавить документы/папки (index_document), заметки, список и удаление документов",
    "browser": "настоящий браузер: сайты на JavaScript, клики, формы, прокрутка, скриншот страницы",
}


# ---------------- схема из сигнатуры и docstring ----------------
def _json_type(t) -> dict:
    origin = typing.get_origin(t)
    if origin is typing.Union or str(origin) == "types.UnionType":
        args = [a for a in typing.get_args(t) if a is not type(None)]
        return _json_type(args[0]) if args else {"type": "string"}
    if origin is typing.Literal:
        vals = list(typing.get_args(t))
        return {"type": "string", "enum": [str(v) for v in vals]}
    if origin in (list, tuple, set):
        args = typing.get_args(t)
        return {"type": "array", "items": _json_type(args[0]) if args else {"type": "string"}}
    if t is bool:
        return {"type": "boolean"}
    if t is int:
        return {"type": "integer"}
    if t is float:
        return {"type": "number"}
    if t is dict:
        return {"type": "object"}
    return {"type": "string"}


def _parse_doc(doc: str) -> tuple[str, dict[str, str]]:
    lines = doc.splitlines()
    desc_lines, arg_docs, in_args, cur = [], {}, False, None
    for line in lines:
        s = line.strip()
        if s in ("Args:", "Аргументы:", "Parameters:"):
            in_args = True
            continue
        if in_args:
            m = re.match(r"^(\w+)\s*(?:\([^)]*\))?\s*:\s*(.*)$", s)
            if m:
                cur = m.group(1)
                arg_docs[cur] = m.group(2)
            elif s and cur:
                arg_docs[cur] += " " + s
            elif not s:
                cur = None
        elif s:
            desc_lines.append(s)
    return " ".join(desc_lines)[:400], {k: v[:200] for k, v in arg_docs.items()}


def build_schema(func: Callable, name: str) -> dict:
    desc, arg_docs = _parse_doc(inspect.getdoc(func) or name)
    try:
        hints = get_type_hints(func)
    except Exception:
        hints = {}
    props, required = {}, []
    for pname, p in inspect.signature(func).parameters.items():
        if p.kind in (p.VAR_POSITIONAL, p.VAR_KEYWORD):
            continue
        prop = _json_type(hints.get(pname, str))
        prop["description"] = arg_docs.get(pname, pname)
        if p.default is inspect.Parameter.empty:
            required.append(pname)
        elif p.default not in (None, ""):
            prop["description"] += f" (по умолчанию {p.default!r})"
        props[pname] = prop
    return {"type": "function", "function": {
        "name": name, "description": desc,
        "parameters": {"type": "object", "properties": props, "required": required},
    }}


# ---------------- регистрация ----------------
def tool(_func=None, *, group: str = "core", dangerous: bool = False, name: str | None = None):
    def deco(func):
        n = name or func.__name__
        REGISTRY[n] = Tool(n, func, build_schema(func, n), group, dangerous)
        return func
    return deco(_func) if _func is not None else deco


def toolset(group: str):
    """Декоратор с заранее заданной группой: tool = toolset("web")."""
    def bound(_func=None, *, dangerous: bool = False, name: str | None = None):
        return tool(_func, group=group, dangerous=dangerous, name=name)
    return bound


def load_tool_modules(verbose: bool = True):
    """Импортирует все tools/*.py. Ошибка в одном модуле не ломает остальные."""
    if str(config.BASE_DIR) not in sys.path:
        sys.path.insert(0, str(config.BASE_DIR))
    LOAD_ERRORS.clear()
    for f in sorted(config.TOOLS_DIR.glob("*.py")):
        if f.name.startswith("_"):
            continue
        mod = f"tools.{f.stem}"
        try:
            if mod in sys.modules:
                importlib.reload(sys.modules[mod])
            else:
                importlib.import_module(mod)
            if verbose:
                log.info(f"Инструменты загружены: {f.name}")
        except Exception as e:
            LOAD_ERRORS[f.stem] = f"{type(e).__name__}: {e}"
            log.exception(f"Модуль инструментов {f.name} не загружен: {type(e).__name__}: {e}")


def schemas(groups: set[str]) -> list[dict]:
    return [t.schema for t in REGISTRY.values() if t.group in groups]


def group_counts() -> dict[str, int]:
    out: dict[str, int] = {}
    for t in REGISTRY.values():
        out[t.group] = out.get(t.group, 0) + 1
    return out


# ---------------- выполнение ----------------
_LEGACY_ERR = re.compile(
    r"^(ошибка|error|не найден|не найдено|не удалось|не установлен|не указан|не настроен|ничего не найдено|"
    r"таймаут|команда превысила|команда не завершилась|проект не выбран|неизвестн|синтаксическая ошибка)", re.I)


def _coerce(func: Callable, args: dict) -> dict:
    """Приводит типы (модель часто шлёт числа строками) и отбрасывает лишние аргументы."""
    sig = inspect.signature(func)
    try:
        hints = get_type_hints(func)
    except Exception:
        hints = {}
    out = {}
    for k, v in args.items():
        if k not in sig.parameters:
            continue
        t = hints.get(k, str)
        origin = typing.get_origin(t)
        try:
            if t is bool and not isinstance(v, bool):
                v = str(v).strip().lower() in ("1", "true", "yes", "да", "on")
            elif t is int and not isinstance(v, bool):
                v = int(float(v))
            elif t is float:
                v = float(v)
            elif origin in (list, tuple, set) and isinstance(v, str):
                try:
                    parsed = json.loads(v)
                    v = parsed if isinstance(parsed, list) else [v]
                except ValueError:
                    v = [x.strip() for x in v.split(",") if x.strip()]
            elif t is str and not isinstance(v, str):
                v = json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else str(v)
        except (ValueError, TypeError):
            pass
        out[k] = v
    return out


def format_result(res) -> str:
    s = str(res if res is not None else "").strip()
    if s.startswith(("[OK]", "[ERROR]")):
        out = s
    elif not s:
        out = "[OK] (пустой результат)"
    else:
        m = re.match(r"exit=(-?\d+)", s)
        if m:
            out = ("[OK] " if m.group(1) == "0" else "[ERROR] ") + s
        elif _LEGACY_ERR.match(s):
            out = "[ERROR] " + s
        else:
            out = "[OK] " + s
    if len(out) > config.TOOL_RESULT_LIMIT:
        out = out[:config.TOOL_RESULT_LIMIT] + f"\n...[обрезано, всего {len(s)} симв.]"
    return out


DESTRUCTIVE_RE = re.compile(
    r"\b(del|erase|rd|rmdir|rm|remove-item|format|shutdown|taskkill|stop-process|restart-computer|"
    r"reg\s+delete|diskpart|cipher\s+/w)\b", re.I)


def needs_confirm(t: Tool, args: dict) -> bool:
    if not t.dangerous:
        return False
    if t.name in config.ALWAYS_CONFIRM:
        return True
    if t.name in ("run_shell", "run_in_project") and DESTRUCTIVE_RE.search(str(args.get("command", ""))):
        return True
    return not config.AUTO_APPROVE


ConfirmFn = Callable[[str, dict], bool]


def _console_confirm(name: str, args: dict) -> bool:
    from . import security
    if security.tainted():
        print(f"\n🛡 {security.taint_reason()}")
    ans = input(f"\n[!] Разрешить {name} {json.dumps(args, ensure_ascii=False)[:500]}? (y/n): ").strip().lower()
    return ans in ("y", "yes", "д", "да")


confirm_handler: ConfirmFn = _console_confirm


def execute(name: str, args: dict) -> str:
    t = REGISTRY.get(name)
    if not t:
        close = [n for n in REGISTRY if name and (name in n or n in name)][:3]
        hint = f" Возможно, ты имел в виду: {', '.join(close)}." if close else ""
        return f"[ERROR] Инструмента '{name}' нет.{hint} Если нужен инструмент из другой группы — вызови enable_tools."
    args = _coerce(t.func, args or {})
    missing = [p for p in t.schema["function"]["parameters"]["required"] if p not in args]
    if missing:
        return f"[ERROR] Не хватает обязательных аргументов для {name}: {', '.join(missing)}."
    from . import security
    blocked = security.before_call(name, args)          # утечка секретов наружу — блок без вопросов
    if blocked:
        return blocked
    if (needs_confirm(t, args) or security.needs_confirm(name, args)) and not confirm_handler(name, args):
        log.info(f"Пользователь отклонил {name} {short(args, 300)}")
        return "[ERROR] Пользователь отклонил это действие. Не повторяй его; спроси, как поступить иначе."
    return security.after_call(name, args, _run(t, name, args))


def _run(t: Tool, name: str, args: dict) -> str:
    try:
        return format_result(t.func(**args))
    except (ToolError, ValueError, FileNotFoundError, PermissionError) as e:
        return f"[ERROR] {e}"
    except TypeError as e:
        log.warning(f"Неверные аргументы {name}: {e}")
        return f"[ERROR] Неверные аргументы для {name}: {e}"
    except Exception as e:
        log.exception(f"Инструмент {name} упал, аргументы: {short(args, 500)}")
        return f"[ERROR] {name} упал: {type(e).__name__}: {e}"
