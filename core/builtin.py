"""Базовые инструменты (группа core) — доступны модели всегда."""
from __future__ import annotations

import ast
import datetime
import fnmatch
import json
import math
import operator
import os
import platform
import subprocess
import sys
import threading
import time
from pathlib import Path

from . import config, context, docs, memory, session, skills, vectors
from .tools import GROUPS, REGISTRY, ToolError, tool

ENC = "utf-8"
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


# ---------------- время и вычисления ----------------
@tool
def get_datetime() -> str:
    """Текущие дата, время и день недели на компьютере."""
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S, %A")


_OPS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv,
        ast.Pow: operator.pow, ast.Mod: operator.mod, ast.FloorDiv: operator.floordiv,
        ast.USub: operator.neg, ast.UAdd: operator.pos}
_FUNCS = {"sqrt": math.sqrt, "abs": abs, "min": min, "max": max, "round": round, "sin": math.sin,
          "cos": math.cos, "tan": math.tan, "log": math.log, "log10": math.log10, "exp": math.exp,
          "floor": math.floor, "ceil": math.ceil, "factorial": math.factorial}
_CONSTS = {"pi": math.pi, "e": math.e}


def _ev(n):
    if isinstance(n, ast.Constant) and isinstance(n.value, (int, float)):
        return n.value
    if isinstance(n, ast.Name) and n.id in _CONSTS:
        return _CONSTS[n.id]
    if isinstance(n, ast.BinOp) and type(n.op) in _OPS:
        left, right = _ev(n.left), _ev(n.right)
        if isinstance(n.op, ast.Pow) and abs(right) > 1000:
            raise ValueError("слишком большая степень")
        return _OPS[type(n.op)](left, right)
    if isinstance(n, ast.UnaryOp) and type(n.op) in _OPS:
        return _OPS[type(n.op)](_ev(n.operand))
    if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id in _FUNCS:
        return _FUNCS[n.func.id](*[_ev(a) for a in n.args])
    raise ValueError("неподдерживаемое выражение")


@tool
def calculator(expression: str) -> str:
    """Точно вычисляет математическое выражение. Используй для ЛЮБОЙ арифметики вместо счёта в уме.

    Args:
        expression: формула, например "2 + 2 * 10", "sqrt(144)", "15% от 2300" пиши как "2300*0.15"
    """
    try:
        expr = expression.replace("^", "**").replace("×", "*").replace("÷", "/").replace(",", ".")
        res = _ev(ast.parse(expr, mode="eval").body)
        if isinstance(res, float):
            res = round(res, 10)
            if res.is_integer():
                res = int(res)
        return f"{expression} = {res}"
    except Exception as e:
        raise ToolError(f"не удалось вычислить: {e}. Для сложных расчётов используй run_python.")


# ---------------- файлы ----------------
@tool
def list_files(path: str = ".") -> str:
    """Список файлов и папок в директории (с размерами).

    Args:
        path: путь к папке; "." — рабочая папка агента
    """
    p = Path(path).expanduser()
    if not p.is_dir():
        raise ToolError(f"папка не найдена: {path}")
    items = sorted(p.iterdir(), key=lambda x: (x.is_file(), x.name.lower()))
    lines = []
    for i in items[:200]:
        if i.is_dir():
            lines.append(f"[DIR] {i.name}")
        else:
            try:
                lines.append(f"{i.name}  ({i.stat().st_size // 1024} КБ)")
            except OSError:
                lines.append(i.name)
    more = f"\n… и ещё {len(items) - 200}" if len(items) > 200 else ""
    return f"{p.resolve()}:\n" + ("\n".join(lines) or "(пусто)") + more


@tool
def find_files(name_pattern: str, path: str = "~", max_results: int = 30) -> str:
    """Ищет файлы по имени или маске в папке И ВСЕХ подпапках. Если владелец назвал конкретную папку — сначала list_files этой папки: нужный файл обычно лежит прямо в ней.

    Args:
        name_pattern: имя или маска, например "*.pdf" или "отчёт"
        path: откуда искать; "~" — папка пользователя, "D:\\" — диск D
        max_results: максимум результатов
    """
    root = Path(path).expanduser()
    if not root.is_dir():
        raise ToolError(f"папка не найдена: {path}")
    pat = (name_pattern if any(c in name_pattern for c in "*?[") else f"*{name_pattern}*").lower()
    skip = {"node_modules", "__pycache__", "venv", ".venv", "$recycle.bin", "windows", "appdata", "program files",
            "program files (x86)", "programdata"}
    hits, limit, t0 = [], max(1, int(max_results)), time.time()
    for dp, dns, fns in os.walk(root):
        dns[:] = [d for d in dns if d.lower() not in skip and not d.startswith(".")]
        for fn in fns:
            if fnmatch.fnmatch(fn.lower(), pat):
                hits.append(str(Path(dp) / fn))
                if len(hits) >= limit:
                    return "\n".join(hits) + "\n(достигнут лимит)"
        if time.time() - t0 > 40:
            return "\n".join(hits) + "\n(поиск остановлен по времени — сузь папку)"
    if not hits:
        raise ToolError(f"файлы «{name_pattern}» в {root} не найдены")
    return "\n".join(hits)


@tool
def read_file(path: str, offset: int = 0) -> str:
    """Читает файл: текст, код, PDF, Word (docx), Excel (xlsx), HTML — порциями по 12000 символов.

    Args:
        path: путь к файлу
        offset: с какого символа читать продолжение
    """
    p = Path(path).expanduser()
    if not p.is_file():
        raise ToolError(f"файл не найден: {path}. Найди путь через find_files.")
    text = docs.read_any(p)
    off = max(0, int(offset))
    chunk = text[off:off + 12000]
    tail = f"\n…[продолжение: read_file(path, offset={off + len(chunk)})]" if off + len(chunk) < len(text) else ""
    return f"{p.resolve()} ({len(text)} симв.):\n{chunk}{tail}"


@tool(dangerous=True)
def write_file(path: str, content: str, append: bool = False) -> str:
    """Создаёт или перезаписывает текстовый файл (папки создаются сами).

    Args:
        path: путь к файлу; относительный — от рабочей папки workspace
        content: полное содержимое
        append: true — дописать в конец, а не перезаписать
    """
    p = Path(path).expanduser()
    if not p.is_absolute():
        p = config.WORKSPACE / p
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "a" if append else "w", encoding="utf-8") as f:
        f.write(content)
    return f"Файл {'дополнен' if append else 'сохранён'}: {p.resolve()} ({len(content)} симв.)"


@tool(dangerous=True)
def delete_file(path: str) -> str:
    """Отправляет файл или папку в корзину (не удаляет навсегда).

    Args:
        path: путь к файлу или папке
    """
    p = Path(path).expanduser()
    if not p.exists():
        raise ToolError(f"не найден: {path}")
    try:
        from send2trash import send2trash
    except ImportError:
        raise ToolError("не установлен send2trash: pip install send2trash")
    send2trash(str(p))
    return f"В корзине: {p.resolve()}"


# ---------------- команды и код ----------------
@tool(dangerous=True)
def run_shell(command: str, timeout: int = 60, cwd: str = "") -> str:
    """Выполняет команду PowerShell на Windows и возвращает вывод. Число строк файла: (Get-Content "файл").Count — НЕ Measure-Object -Line (он пропускает пустые строки). Размеры в байтах.

    Args:
        command: команда PowerShell, например "Get-Process | Sort CPU -desc | Select -First 5"
        timeout: таймаут в секундах
        cwd: рабочая папка (по умолчанию workspace)
    """
    workdir = Path(cwd).expanduser() if cwd else config.WORKSPACE
    if platform.system() == "Windows":
        args = ["powershell", "-NoProfile", "-NonInteractive", "-Command",
                "[Console]::OutputEncoding=[Text.Encoding]::UTF8; " + command]
    else:
        args = ["bash", "-lc", command]
    try:
        r = subprocess.run(args, cwd=workdir, capture_output=True, text=True, encoding=ENC, errors="replace",
                           timeout=int(timeout), creationflags=NO_WINDOW)
    except subprocess.TimeoutExpired:
        raise ToolError(f"команда не завершилась за {timeout} с")
    out = (r.stdout + ("\n" + r.stderr if r.stderr.strip() else "")).strip()
    if r.returncode == 0 and r.stderr.strip():
        # PowerShell при «некритичной» ошибке (файл не найден и т.п.) возвращает код 0 — результат нельзя считать верным
        return (f"[ERROR] exit=0, но PowerShell сообщил об ошибке — вывод может быть неверным или неполным:\n"
                f"{r.stderr.strip()[-2000:]}\n--- вывод ---\n{r.stdout.strip()[-3000:] or '(пусто)'}")
    return f"exit={r.returncode}\n{out[-5000:]}" if out else f"exit={r.returncode} (вывод пуст)"


@tool(dangerous=True)
def run_python(code: str, timeout: int = 90) -> str:
    """Запускает Python-код в отдельном процессе и возвращает вывод (print). Для расчётов, обработки данных, файлов, Excel/CSV.

    Args:
        code: полный код Python; результат выводи через print()
        timeout: таймаут в секундах
    """
    scratch = config.WORKSPACE / "scratch"
    scratch.mkdir(exist_ok=True)
    for old in sorted(scratch.glob("run_*.py"), key=lambda x: x.stat().st_mtime)[:-20]:
        old.unlink(missing_ok=True)
    f = scratch / f"run_{int(time.time() * 1000)}.py"
    code = code.strip()
    if code.startswith("```"):
        code = code.split("\n", 1)[1].rsplit("```", 1)[0]
    f.write_text(code, encoding="utf-8")
    env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUTF8="1")
    try:
        r = subprocess.run([sys.executable, str(f)], cwd=config.WORKSPACE, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=int(timeout), env=env,
                           creationflags=NO_WINDOW)
    except subprocess.TimeoutExpired:
        raise ToolError(f"код не завершился за {timeout} с")
    out = (r.stdout + ("\n" + r.stderr if r.stderr.strip() else "")).strip()
    return f"exit={r.returncode}\n{out[-5000:] or '(ничего не напечатано — добавь print)'}"


@tool
def system_info() -> str:
    """Информация о системе: ОС, Python, диски, память."""
    lines = [f"OS: {platform.platform()}", f"Python: {platform.python_version()}",
             f"Workspace: {config.WORKSPACE}"]
    try:
        import psutil
        vm = psutil.virtual_memory()
        lines.append(f"RAM: {vm.used / 2**30:.1f}/{vm.total / 2**30:.1f} ГБ ({vm.percent}%)")
        lines.append(f"CPU: {psutil.cpu_count()} ядер, загрузка {psutil.cpu_percent(interval=0.3)}%")
        for part in psutil.disk_partitions():
            try:
                u = psutil.disk_usage(part.mountpoint)
                lines.append(f"Диск {part.mountpoint} свободно {u.free / 2**30:.0f} из {u.total / 2**30:.0f} ГБ")
            except Exception:
                pass
    except ImportError:
        pass
    return "\n".join(lines)


# ---------------- память ----------------
@tool
def remember(key: str, value: str) -> str:
    """Сохраняет факт в долговременную память (о владельце, его проектах, предпочтениях, договорённостях).

    Args:
        key: короткий ключ, например "любимый браузер"
        value: значение
    """
    new = memory.put(key, value)
    return f"{'Запомнил' if new else 'Обновил'}: {key} = {value}"


@tool
def recall(query: str = "") -> str:
    """Ищет в долговременной памяти.

    Args:
        query: что искать; пусто — вся память
    """
    hits = memory.search(query)
    if not hits:
        return "Ничего не найдено в памяти." if query else "Память пуста."
    return "\n".join(f"- {k}: {v}" for k, v in hits.items())


@tool
def forget(key: str) -> str:
    """Удаляет запись из долговременной памяти.

    Args:
        key: точный ключ записи
    """
    if not memory.delete(key):
        raise ToolError(f"ключ «{key}» не найден. Посмотри ключи через recall.")
    return f"Забыл: {key}"


# ---------------- самоуправление агента ----------------
@tool
def enable_tools(group: str) -> str:
    """Подключает группу инструментов, если нужного инструмента нет в твоём списке.

    Args:
        group: web, browser, dev, pc, sales или kb
    """
    g = group.strip().lower()
    if g not in GROUPS or g == "core":
        raise ToolError(f"неизвестная группа '{group}'. Доступно: web, browser, dev, pc, sales, kb")
    names = [t.name for t in REGISTRY.values() if t.group == g]
    if not names:
        raise ToolError(f"в группе '{g}' нет загруженных инструментов (проверь pip install и ошибки при запуске)")
    session.get(context.chat_id()).touch_group(g)
    return f"Группа '{g}' подключена: {', '.join(names)}. Теперь вызывай нужный инструмент."


@tool
def use_skill(name: str) -> str:
    """Загружает скилл — пошаговую инструкцию для типа задачи (список скиллов в системном промпте).

    Args:
        name: имя скилла из каталога
    """
    s = skills.SKILLS.get(name.strip()) or skills.SKILLS.get(name.strip().lower().replace(" ", "-"))
    if not s:
        raise ToolError(f"скилла '{name}' нет. Есть: {', '.join(skills.SKILLS)}")
    sess = session.get(context.chat_id())
    sess.touch_skill(s.name)
    for g in s.groups:
        sess.touch_group(g)
    return f"Скилл '{s.name}' загружен. Следуй инструкции:\n\n{s.body}"


@tool
def save_skill(name: str, description: str, instructions: str, groups: str = "", triggers: str = "") -> str:
    """Сохраняет новый скилл (свою инструкцию для повторяющейся задачи), чтобы в будущем делать её лучше. Используй, когда владелец просит «запомни, как это делать» или когда ты нашёл удачный порядок действий.

    Args:
        name: имя латиницей через дефис, например "price-monitor"
        description: одна строка — когда применять
        instructions: пошаговая инструкция: какие инструменты, в каком порядке, на что обратить внимание
        groups: группы инструментов через запятую (web, dev, pc, sales)
        triggers: слова-триггеры через запятую (начала слов), например "видеокарт, цен"
    """
    slug = skills.save_skill(name, description, instructions, groups, triggers)
    return f"Скилл '{slug}' сохранён в skills/{slug}/SKILL.md и доступен сразу."


# ---------------- база знаний (поиск по смыслу) ----------------
def _index_file(p: Path) -> int:
    text = docs.read_any(p)
    src = str(p.resolve())
    vectors.delete_source("docs", src)          # переиндексация без дублей
    chunks = vectors.chunk_text(text)
    return vectors.add("docs", [f"[{p.name}] {c}" for c in chunks], source=src)


@tool(group="kb")
def index_document(path: str) -> str:
    """Добавляет документ или целую папку в базу знаний (PDF, Word, Excel, txt, md, код), чтобы потом отвечать по ним через search_knowledge.

    Args:
        path: путь к файлу или папке
    """
    p = Path(path).expanduser()
    if not p.exists():
        raise ToolError(f"не найдено: {path}")
    files = [p] if p.is_file() else [f for f in p.rglob("*") if f.is_file() and f.suffix.lower() in docs.SUPPORTED
                                      and not any(part in ("node_modules", ".git", "venv", ".venv", "__pycache__")
                                                  for part in f.parts)][:300]
    done, total, errors = 0, 0, []
    for f in files:
        try:
            total += _index_file(f)
            done += 1
        except Exception as e:
            errors.append(f"{f.name}: {e}")
    msg = f"Проиндексировано файлов: {done} из {len(files)}, фрагментов: {total}."
    if errors:
        msg += "\nНе удалось: " + "; ".join(errors[:5])
    if not done:
        raise ToolError(msg)
    return msg + " Теперь ищи по ним через search_knowledge."


@tool
def search_knowledge(query: str, where: str = "all", top: int = 5) -> str:
    """Ищет по смыслу в базе знаний: проиндексированные документы, прошлые разговоры и заметки.

    Args:
        query: что найти (вопрос своими словами)
        where: all, docs (документы), dialog (прошлые разговоры) или notes (заметки)
        top: сколько фрагментов вернуть
    """
    colls = ("docs", "dialog", "notes") if where in ("", "all") else (where,)
    hits = vectors.search(query, colls, k=max(1, min(int(top), 10)), min_score=0.4)
    if not hits:
        raise ToolError("ничего похожего в базе знаний нет")
    out = []
    for i, h in enumerate(hits, 1):
        when = datetime.datetime.fromtimestamp(h["ts"]).strftime("%d.%m.%Y")
        src = Path(h["source"]).name if h["coll"] == "docs" else h["coll"]
        out.append(f"[{i}] ({src}, {when}, сходство {h['score']:.2f})\n{h['text'][:1500]}")
    return "\n\n".join(out)


@tool(group="kb")
def save_note(text: str, topic: str = "") -> str:
    """Сохраняет заметку в базу знаний (длинные сведения, инструкции, итоги исследований), чтобы найти потом по смыслу.

    Args:
        text: содержимое заметки
        topic: тема
    """
    n = vectors.add("notes", [f"{topic}: {text}" if topic else text], source=topic)
    return f"Заметка сохранена ({n})."


@tool(group="kb")
def list_documents() -> str:
    """Показывает документы в базе знаний и статистику."""
    st = vectors.stats()
    src = vectors.sources("docs")
    lines = [f"Фрагментов: документы={st.get('docs', 0)}, разговоры={st.get('dialog', 0)}, заметки={st.get('notes', 0)}"]
    lines += [f"- {s} ({n} фрагм.)" for s, n in src[:50]]
    return "\n".join(lines)


@tool(group="kb")
def forget_document(path: str) -> str:
    """Удаляет документ из базы знаний (сам файл не трогает).

    Args:
        path: путь к документу, как в list_documents
    """
    n = vectors.delete_source("docs", str(Path(path).expanduser().resolve()))
    if not n:
        n = vectors.delete_source("docs", path)
    if not n:
        raise ToolError("такого документа в базе нет — смотри list_documents")
    return f"Удалено фрагментов: {n}"
