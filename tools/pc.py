"""Управление ПК: скриншот, запуск программ, ссылки, процессы, питание, отправка файлов. Группа: pc.
Нужно: pip install pillow"""
import csv
import fnmatch
import io
import os
import platform
import shutil
import signal
import subprocess
import sys
import time
import webbrowser
from pathlib import Path

from core.config import WORKSPACE
from core.context import OUTBOX, attach_image
from core.tools import toolset

skill = toolset("pc")
OS = platform.system()  # "Windows" | "Linux" | "Darwin"
MAX_SCREENSHOTS = 15
MAX_OUT_CHARS = 2500
MAX_SEND_BYTES = 49_000_000
PROC_LIMIT = 25
ENC = "oem" if OS == "Windows" else "utf-8"          # вывод taskkill/tasklist идёт в кодовой странице консоли
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
SELF_PROC = Path(sys.executable).stem.lower()
PROTECTED = {"system", "registry", "smss", "csrss", "wininit", "winlogon", "services", "lsass", "svchost",
             "dwm", "explorer", "ollama", "init", "systemd"}
SECRET_PATTERNS = (".env*", "*.pem", "*.key", "id_rsa*", "*.pfx", ".npmrc", "credentials*", "*secret*", "*.kdbx")
BAD_CHARS = set('&|<>^%"\r\n')                       # то, что cmd/оболочка превращает в команды
URI_PREFIXES = ("ms-settings:", "shell:", "ms-")
ALIASES = {
    "блокнот": "notepad", "калькулятор": "calc", "paint": "mspaint", "паинт": "mspaint",
    "проводник": "explorer", "диспетчер задач": "taskmgr", "настройки": "ms-settings:",
    "терминал": "wt", "командная строка": "cmd", "powershell": "powershell",
}
BROWSERS = {"brave", "chrome", "msedge", "edge", "firefox", "opera"}


# ---------- служебное ----------

def _err(msg: str) -> str:
    return f"[ERROR] {msg}"


def _exec(cmd, timeout: int = 30) -> tuple[int, str]:
    """Запускает команду без окна консоли. Возвращает (код, вывод)."""
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, encoding=ENC,
                           errors="replace", creationflags=NO_WINDOW)
        return r.returncode, (r.stdout + "\n" + r.stderr).strip()
    except subprocess.TimeoutExpired:
        return 124, f"таймаут {timeout} сек"
    except Exception as e:
        return 1, f"{type(e).__name__}: {e}"


def _run(cmd, timeout: int = 30) -> str:
    """Результат в формате 'exit=N' + вывод: agent.py по нему ставит [OK]/[ERROR]."""
    rc, out = _exec(cmd, timeout)
    return f"exit={rc}\n{out[-MAX_OUT_CHARS:]}" if out else f"exit={rc}"


def _spawn_detached(args: list[str]):
    kw = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
    if OS == "Windows":
        kw["creationflags"] = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kw["start_new_session"] = True
    subprocess.Popen(args, **kw)


def _app_path(name: str) -> str:
    """Имя/алиас/путь -> реальный путь к программе или URI. Пустая строка, если не найдено."""
    n = ALIASES.get(name.strip().strip('"').lower(), name.strip().strip('"'))
    if n.lower().startswith(URI_PREFIXES):
        return n
    p = Path(n).expanduser()
    if p.exists():
        return str(p.resolve())
    w = shutil.which(n)
    if w:
        return w
    if OS == "Windows" and "\\" not in n and "/" not in n:
        import winreg
        exe = n if n.lower().endswith(".exe") else n + ".exe"
        for root in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
            try:
                with winreg.OpenKey(root, rf"Software\Microsoft\Windows\CurrentVersion\App Paths\{exe}") as k:
                    return winreg.QueryValueEx(k, "")[0].strip('"')
            except OSError:
                continue
    return ""


def _cleanup_screenshots():
    shots = sorted(WORKSPACE.glob("screen_*.png"), key=lambda x: x.stat().st_mtime, reverse=True)
    for old in shots[MAX_SCREENSHOTS:]:
        old.unlink(missing_ok=True)


# ---------- скиллы ----------

@skill
def screenshot(send_to_chat: bool = True) -> str:
    """Делает скриншот экрана: ты сам видишь изображение (если модель умеет картинки) и он отправляется в чат.

    Args:
        send_to_chat: отправить скриншот владельцу в чат (false — только посмотреть самому)
    """
    try:
        from PIL import ImageGrab
    except ImportError:
        return _err("Не установлена библиотека Pillow (pip install pillow).")
    try:
        path = WORKSPACE / f"screen_{int(time.time() * 1000)}.png"
        img = ImageGrab.grab(all_screens=True)
        img.save(path)
        _cleanup_screenshots()
        if send_to_chat:
            OUTBOX.append(str(path))
        k = attach_image(img)
        head = f"Скриншот {img.width}x{img.height} сделан{' и отправлен в чат' if send_to_chat else ''}. "
        if not k:
            return head + "Ты не видишь картинки — содержимое экрана тебе неизвестно, не выдумывай его."
        scale = f" Для click: координаты на картинке × {k:.2f} = координаты экрана." if k != 1 else ""
        return head + "Изображение приложено следующим сообщением." + scale
    except Exception as e:
        return _err(f"Не удалось сделать скриншот: {type(e).__name__}: {e}")


@skill
def open_app(name: str) -> str:
    """Запускает программу, файл или папку на ПК (имя программы или путь).

    Args:
        name: например "notepad", "calc", "brave", "настройки" или полный путь к файлу/папке
    """
    target = name.strip()
    if not target:
        return _err("Не указано имя программы или путь.")
    if BAD_CHARS & set(target):
        return _err("В имени есть недопустимые символы (& | < > ^ % \").")
    path = _app_path(target)
    if not path:
        return _err(f"Программа или файл '{target}' не найдены. Спроси точное имя или полный путь, не угадывай.")
    try:
        if OS == "Windows":
            os.startfile(path)
        elif OS == "Darwin":
            _spawn_detached(["open", path])
        else:
            _spawn_detached([path] if os.access(path, os.X_OK) and Path(path).is_file() else ["xdg-open", path])
        return f"Запущено: {path}"
    except Exception as e:
        return _err(f"Не удалось запустить '{target}': {type(e).__name__}: {e}")


@skill
def open_url(url: str, browser: str = "brave") -> str:
    """Открывает http/https ссылку в браузере.

    Args:
        url: ссылка, начинающаяся с http:// или https://
        browser: brave, chrome, msedge, firefox или default
    """
    u = url.strip()
    if not u.startswith(("http://", "https://")) or len(u) > 2000 or any(c.isspace() or c in '"<>' for c in u):
        return _err("Нужна корректная ссылка http:// или https:// без пробелов и кавычек.")
    br = (browser or "default").strip().lower()
    br = "msedge" if br == "edge" else br
    note = ""
    if br in BROWSERS:
        exe = _app_path(br)
        if exe:
            try:
                _spawn_detached([exe, u])            # без cmd: '&' в ссылке не ломает запуск
                return f"Открыто в {br}: {u}"
            except Exception as e:
                note = f" ({br} не запустился: {type(e).__name__})"
        else:
            note = f" ({br} не найден)"
    if webbrowser.open(u):
        return f"Открыто в браузере по умолчанию{note}: {u}"
    return _err(f"Не удалось открыть браузер{note}.")


@skill
def lock_screen() -> str:
    """Блокирует экран компьютера."""
    cmd = {"Windows": ["rundll32.exe", "user32.dll,LockWorkStation"],
           "Darwin": ["pmset", "displaysleepnow"]}.get(OS, ["loginctl", "lock-session"])
    rc, out = _exec(cmd, 10)
    return "Экран заблокирован." if rc == 0 else _err(f"Не удалось заблокировать: {out[:200]}")


def _parse_tasklist(text: str) -> tuple[dict, str]:
    """tasklist /FO CSV /NH -> {имя: {pids, mem}} (память в МБ)."""
    procs: dict = {}
    for row in csv.reader(io.StringIO(text)):
        if len(row) < 5 or not row[1].strip().isdigit():
            continue
        name = row[0][:-4] if row[0].lower().endswith(".exe") else row[0]
        kb = int("".join(c for c in row[4] if c.isdigit()) or 0)
        d = procs.setdefault(name, {"pids": [], "mem": 0.0})
        d["pids"].append(row[1].strip())
        d["mem"] += kb / 1024
    return procs, "МБ"


def _parse_ps(text: str) -> tuple[dict, str]:
    procs: dict = {}
    for line in text.splitlines()[1:]:
        parts = line.split(None, 3)
        if len(parts) < 4 or not parts[0].isdigit():
            continue
        name = Path(parts[3]).name
        d = procs.setdefault(name, {"pids": [], "mem": 0.0})
        d["pids"].append(parts[0])
        d["mem"] += float(parts[2].replace(",", ".") or 0)
    return procs, "% RAM"


@skill
def list_processes(name_filter: str = "") -> str:
    """Показывает процессы (имя, количество, память, PID). С фильтром по части имени.

    Args:
        name_filter: часть имени процесса, например "brave" или "python"; пусто = топ по памяти
    """
    if OS == "Windows":
        rc, out = _exec(["tasklist", "/FO", "CSV", "/NH"], 15)
        parser = _parse_tasklist
    else:
        rc, out = _exec(["ps", "-Ao", "pid,pcpu,pmem,comm"], 15)
        parser = _parse_ps
    if rc != 0:
        return _err(f"Не удалось получить список процессов: {out[:200]}")
    procs, unit = parser(out)
    flt = name_filter.strip().lower()
    if flt:
        procs = {k: v for k, v in procs.items() if flt in k.lower()}
    if not procs:
        return _err(f"Процессы{f' с именем «{name_filter}»' if flt else ''} не найдены.")
    rows = sorted(procs.items(), key=lambda kv: -kv[1]["mem"])[:PROC_LIMIT]
    lines = [f"{n} ×{len(d['pids'])}  {d['mem']:.0f} {unit}  PID {','.join(d['pids'][:4])}"
             f"{'…' if len(d['pids']) > 4 else ''}" for n, d in rows]
    return f"Процессов: {len(procs)} (показано {len(rows)}):\n" + "\n".join(lines)


@skill(dangerous=True)
def kill_process(name: str) -> str:
    """Принудительно завершает все процессы с точным именем. Требует подтверждения.

    Args:
        name: точное имя процесса из list_processes, например "brave" или "chrome.exe"
    """
    proc = name.strip()
    if not proc or BAD_CHARS & set(proc) or " " in proc:
        return _err("Нужно точное имя процесса без пробелов и спецсимволов (бери из list_processes).")
    base = proc[:-4] if proc.lower().endswith(".exe") else proc
    if base.lower() in PROTECTED:
        return _err(f"Процесс '{base}' защищён от завершения (системный или нужен агенту).")

    me, parent = os.getpid(), os.getppid()
    if OS == "Windows":
        # себя и родителя (запуск из venv) не трогаем: иначе можно убить самого бота
        return _run(["taskkill", "/IM", f"{base}.exe", "/F", "/FI", f"PID ne {me}", "/FI", f"PID ne {parent}"], 15)
    rc, listing = _exec(["ps", "-Ao", "pid,comm"], 10)
    pids = [int(p[0]) for p in (l.split(None, 1) for l in listing.splitlines()[1:])
            if len(p) == 2 and p[0].isdigit() and Path(p[1]).name == base and int(p[0]) not in (me, parent)]
    if not pids:
        return _err(f"Процесс '{base}' не найден.")
    done = 0
    for pid in pids:
        try:
            os.kill(pid, signal.SIGKILL)
            done += 1
        except OSError:
            pass
    return f"Завершено процессов '{base}': {done} из {len(pids)}."


@skill(dangerous=True)
def power(action: str) -> str:
    """Управляет питанием ПК. Требует подтверждения.

    Args:
        action: shutdown, restart, sleep или abort (отменить выключение/перезагрузку)
    """
    act = action.strip().lower()
    cmds = {
        "Windows": {
            "shutdown": ["shutdown", "/s", "/t", "10"],
            "restart": ["shutdown", "/r", "/t", "10"],
            "abort": ["shutdown", "/a"],
            "sleep": ["rundll32.exe", "powrprof.dll,SetSuspendState", "0,1,0"],
        },
        "Linux": {"shutdown": ["systemctl", "poweroff"], "restart": ["systemctl", "reboot"],
                  "sleep": ["systemctl", "suspend"], "abort": ["shutdown", "-c"]},
        "Darwin": {
            "shutdown": ["osascript", "-e", 'tell app "System Events" to shut down'],
            "restart": ["osascript", "-e", 'tell app "System Events" to restart'],
            "sleep": ["pmset", "sleepnow"],
        },
    }.get(OS, {})
    if act not in cmds:
        return _err(f"Неизвестное действие '{action}'. Доступно: {', '.join(cmds) or 'нет'}.")
    rc, out = _exec(cmds[act], 15)
    if rc != 0:
        return _err(f"{act} не выполнено: {out[:200]}")
    if act in ("shutdown", "restart") and OS == "Windows":
        return f"{act}: ПК выключится через 10 секунд. Отмена: power('abort')."
    return f"Выполнено: {act}"


@skill(dangerous=True)
def send_file(path: str) -> str:
    """Отправляет файл с ПК в чат Алексу. Требует подтверждения.

    Args:
        path: полный путь к файлу на компьютере
    """
    p = Path(path.strip().strip('"')).expanduser()
    if p.is_dir():
        return _err(f"'{path}' — папка. Отправляются только файлы (заархивируй папку через run_shell).")
    if not p.is_file():
        return _err(f"Файл не найден: {path}. Найди точный путь через find_files.")
    name = p.name.lower()
    if any(fnmatch.fnmatch(name, pat) for pat in SECRET_PATTERNS):
        return _err("Файлы с секретами (.env, ключи, пароли) не отправляются.")
    size = p.stat().st_size
    if size > MAX_SEND_BYTES:
        return _err(f"Файл слишком большой ({size // (1024 * 1024)} МБ), лимит ~49 МБ.")
    OUTBOX.append(str(p.resolve()))
    return f"Файл {p.name} ({size // 1024} КБ) поставлен в отправку."