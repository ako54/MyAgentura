"""Программирование: работа с проектом, правка кода, тесты, git, VS Code. Группа: dev."""
import ast
import fnmatch
import os
import re
import shutil
import subprocess
import time
from pathlib import Path

from core.config import WORKSPACE
from core.tools import toolset

skill = toolset("dev")
STATE = WORKSPACE / "dev_project.txt"
BACKUPS = WORKSPACE / "backups"
MAX_BACKUPS = 50
IGNORE_DIRS = {
    ".git", "node_modules", "venv", ".venv", "env", "__pycache__", "dist", "build",
    ".idea", ".vscode", ".next", "target", ".pytest_cache", ".mypy_cache", ".ruff_cache",
}
SECRET_PATTERNS = (".env*", "*.pem", "*.key", "id_rsa*", "*.pfx", ".npmrc", "credentials*", "*secret*")
BINARY_EXTS = {
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".exe", ".dll", ".so", ".dylib",
    ".zip", ".tar", ".gz", ".7z", ".rar", ".pdf", ".woff", ".woff2", ".ttf", ".pyc", ".db", ".sqlite",
}
MAX_FILE_BYTES = 500_000


def _project() -> Path:
    p = ""
    if STATE.exists():
        p = STATE.read_text(encoding="utf-8").strip()
    p = p or os.getenv("DEV_PROJECT", "")
    if not p or not Path(p).is_dir():
        raise ValueError("Проект не выбран. Сначала вызови set_project с путём к папке проекта.")
    return Path(p).resolve()


def _in_project(rel: str) -> Path:
    root = _project()
    full = (root / rel).resolve()
    if full != root and root not in full.parents:
        raise ValueError("Путь выходит за пределы проекта.")
    return full


def _is_secret(p: Path) -> bool:
    name = p.name.lower()
    return any(fnmatch.fnmatch(name, pat) for pat in SECRET_PATTERNS)


def _backup(p: Path):
    if not p.exists():
        return
    BACKUPS.mkdir(exist_ok=True)
    shutil.copy2(p, BACKUPS / f"{int(time.time())}_{p.name}")
    # Автоочистка старых бэкапов, чтобы не засорять диск
    files = sorted(BACKUPS.iterdir(), key=lambda x: x.stat().st_mtime, reverse=True)
    for old in files[MAX_BACKUPS:]:
        old.unlink(missing_ok=True)


def _clean_code(content: str) -> str:
    """Убирает markdown-обёртку ```lang ... ```, если модель её добавила."""
    c = content.strip("\n")
    m = re.match(r"^```[\w+#.-]*[ \t]*\n(.*?)\n?```\s*$", c, re.S)
    return (m.group(1) if m else c).rstrip() + "\n"


def _git(*args, timeout=30) -> str:
    try:
        r = subprocess.run(
            ["git", *args], cwd=_project(), capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=timeout
        )
    except FileNotFoundError:
        return "git не установлен или не найден в PATH."
    return (r.stdout + r.stderr).strip() or "(пусто)"


@skill(dangerous=True)
def set_project(path: str) -> str:
    """Выбирает рабочий проект (папку с кодом), с которым будут работать остальные dev-скиллы. Требует подтверждения.

    Args:
        path: полный путь к папке проекта, например "D:\\Projects\\mybot"
    """
    p = Path(path).expanduser()
    if not p.is_dir():
        return f"Папка не найдена: {path}"
    STATE.write_text(str(p.resolve()), encoding="utf-8")
    return f"Текущий проект: {p.resolve()}"


@skill
def project_tree(max_depth: int = 3) -> str:
    """Показывает структуру файлов текущего проекта (без node_modules, .git, venv и т.п.).

    Args:
        max_depth: глубина вложенности, по умолчанию 3
    """
    root, lines = _project(), []

    def walk(d: Path, depth: int):
        if depth > int(max_depth) or len(lines) > 250:
            return
        try:
            items = sorted(d.iterdir(), key=lambda x: (x.is_file(), x.name.lower()))
        except PermissionError:
            return
        for it in items:
            if it.name in IGNORE_DIRS:
                continue
            lines.append("  " * depth + it.name + ("/" if it.is_dir() else ""))
            if it.is_dir():
                walk(it, depth + 1)

    walk(root, 0)
    suffix = "\n... (показаны первые 250 элементов)" if len(lines) > 250 else ""
    return f"{root}\n" + "\n".join(lines[:250]) + suffix


@skill
def read_code(path: str, start_line: int = 1, end_line: int = 250) -> str:
    """Читает файл проекта с номерами строк. Для больших файлов читай диапазонами.

    Args:
        path: путь к файлу относительно корня проекта
        start_line: первая строка (по умолчанию 1)
        end_line: последняя строка (по умолчанию 250)
    """
    p = _in_project(path)
    if _is_secret(p):
        return "Файлы с секретами (.env, ключи) читать нельзя."
    if not p.is_file():
        return f"Файл не найден: {path}"
    if p.suffix.lower() in BINARY_EXTS:
        return f"Бинарный файл ({p.suffix}) нельзя прочитать как текст."
    lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
    s, e = max(1, int(start_line)), min(len(lines), int(end_line))
    body = "\n".join(f"{i}: {lines[i - 1]}" for i in range(s, e + 1))
    return f"{path} (строки {s}-{e} из {len(lines)})\n{body}"


@skill
def search_code(query: str, file_glob: str = "*") -> str:
    """Ищет текст по всем файлам проекта (без учёта регистра), возвращает файл:строка: текст.

    Args:
        query: что искать, например "def main" или "TODO"
        file_glob: маска файлов, например "*.py"
    """
    root, q, hits = _project(), query.lower(), []
    for dp, dns, fns in os.walk(root):
        dns[:] = [d for d in dns if d not in IGNORE_DIRS]
        for fn in fns:
            fp = Path(dp) / fn
            if not fnmatch.fnmatch(fn, file_glob) or _is_secret(fp) or fp.suffix.lower() in BINARY_EXTS:
                continue
            try:
                if fp.stat().st_size > MAX_FILE_BYTES:
                    continue
                for i, line in enumerate(fp.read_text(encoding="utf-8").splitlines(), 1):
                    if q in line.lower():
                        hits.append(f"{fp.relative_to(root)}:{i}: {line.strip()[:160]}")
                        if len(hits) >= 50:
                            return "\n".join(hits) + "\n(показаны первые 50 совпадений)"
            except (UnicodeDecodeError, OSError):
                continue
    return "\n".join(hits) or "Ничего не найдено."


@skill(dangerous=True)
def edit_code(path: str, old_text: str, new_text: str) -> str:
    """Точечно заменяет фрагмент кода в файле проекта. old_text должен встречаться в файле ровно один раз. Требует подтверждения.

    Args:
        path: путь к файлу относительно корня проекта
        old_text: точный существующий фрагмент (скопируй из read_code, без номеров строк)
        new_text: на что заменить
    """
    p = _in_project(path)
    if _is_secret(p) or not p.is_file():
        return "Файл недоступен."
    raw = p.read_text(encoding="utf-8")
    uses_crlf = "\r\n" in raw
    src = raw.replace("\r\n", "\n")
    old_norm = old_text.replace("\r\n", "\n")
    new_norm = new_text.replace("\r\n", "\n")

    n = src.count(old_norm)
    if n != 1:
        return f"old_text найден {n} раз(а), нужно ровно 1. Прочитай файл заново и уточни фрагмент."
    if new_norm.lstrip().startswith("```"):
        new_norm = _clean_code(new_norm).rstrip("\n")

    updated = src.replace(old_norm, new_norm, 1)
    if uses_crlf:
        updated = updated.replace("\n", "\r\n")

    _backup(p)
    p.write_text(updated, encoding="utf-8")
    return f"Изменено: {path}. Бэкап сохранён. Проверь синтаксис и тесты."


@skill(dangerous=True)
def write_code(path: str, content: str) -> str:
    """Создаёт новый файл или полностью перезаписывает существующий в проекте. Требует подтверждения.

    Args:
        path: путь к файлу относительно корня проекта
        content: полное содержимое файла
    """
    p = _in_project(path)
    if _is_secret(p):
        return "Файлы с секретами менять нельзя."
    if not content.strip():
        return "Содержимое пустое, файл не создан. Вызови write_code снова с полным кодом."
    content = _clean_code(content)
    p.parent.mkdir(parents=True, exist_ok=True)
    _backup(p)
    p.write_text(content, encoding="utf-8")
    return f"Записано {len(content.splitlines())} строк в {path}."


@skill
def check_python_syntax(path: str) -> str:
    """Проверяет синтаксис Python-файла проекта без запуска.

    Args:
        path: путь к .py файлу относительно корня проекта
    """
    p = _in_project(path)
    if not p.is_file():
        return f"Файл не найден: {path}"
    try:
        ast.parse(p.read_text(encoding="utf-8"), filename=path)
        return "Синтаксис в порядке."
    except SyntaxError as e:
        return f"Синтаксическая ошибка: строка {e.lineno}: {e.msg}"


@skill(dangerous=True)
def run_in_project(command: str, timeout: int = 120) -> str:
    """Выполняет команду в папке проекта (тесты, запуск скрипта, pip/npm и т.д.). Требует подтверждения.

    Args:
        command: команда, например "pytest -q" или "python main.py"
        timeout: лимит в секундах
    """
    try:
        r = subprocess.run(
            command, shell=True, cwd=_project(), capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=int(timeout)
        )
    except subprocess.TimeoutExpired:
        return f"Команда не завершилась за {timeout} с и была остановлена."
    out = (r.stdout + "\n" + r.stderr).strip()
    return f"exit={r.returncode}\n{out[-4500:]}"


@skill
def git_status() -> str:
    """Показывает git status текущего проекта."""
    return _git("status", "--short", "--branch")


@skill
def git_diff(path: str = "") -> str:
    """Показывает изменения в git: без аргумента краткую статистику, с путём полный diff файла.

    Args:
        path: файл относительно корня проекта (необязательно)
    """
    return _git("diff", "--", path) if path else _git("diff", "--stat")


@skill
def git_log(count: int = 10) -> str:
    """Показывает последние коммиты.

    Args:
        count: сколько коммитов
    """
    return _git("log", f"-{int(count)}", "--oneline")


@skill(dangerous=True)
def git_commit(message: str) -> str:
    """Добавляет все изменения и делает коммит. Требует подтверждения.

    Args:
        message: сообщение коммита
    """
    _git("add", "-A")
    for f in _git("diff", "--cached", "--name-only").splitlines():
        if _is_secret(Path(f)):  # секреты никогда не коммитим
            _git("reset", "-q", "HEAD", "--", f)
    return _git("commit", "-m", message)


@skill
def open_in_vscode(path: str = "", line: int = 1) -> str:
    """Открывает проект или файл в VS Code на компьютере.

    Args:
        path: файл относительно корня проекта; пусто, чтобы открыть весь проект
        line: номер строки для перехода
    """
    code = shutil.which("code")
    if not code:
        return "Команда `code` не найдена в PATH. В VS Code: Ctrl+Shift+P → Shell Command: Install 'code' command."
    if path:
        subprocess.Popen([code, "-g", f"{_in_project(path)}:{int(line)}"])
        return f"Открыл {path}:{int(line)} в VS Code."
    subprocess.Popen([code, str(_project())])
    return "Открыл проект в VS Code."