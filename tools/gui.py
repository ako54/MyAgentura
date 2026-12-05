"""Мышь, клавиатура, буфер обмена. Группа: pc. Нужно: pip install pyautogui pyperclip"""
import platform
import time

from core.tools import toolset

skill = toolset("pc")
OS = platform.system()
MAX_TYPE = 5000
KEY_ALIASES = {"control": "ctrl", "return": "enter", "escape": "esc", "del": "delete", "windows": "win",
               "super": "win", "cmd": "command", "spacebar": "space", "pgup": "pageup", "pgdn": "pagedown"}
BUTTONS = ("left", "right", "middle")

if OS == "Windows":     # одинаковые физические пиксели у screenshot и click (без масштабирования 125%/150%)
    try:
        import ctypes
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass

_LIBS = None


def _err(msg: str) -> str:
    return f"[ERROR] {msg}"


def _libs():
    global _LIBS
    if _LIBS is None:
        try:
            import pyautogui
            import pyperclip
        except ImportError:
            raise RuntimeError("не установлены библиотеки: pip install pyautogui pyperclip")
        pyautogui.PAUSE = 0.05
        pyautogui.FAILSAFE = True       # мышь в угол экрана = аварийная остановка
        _LIBS = (pyautogui, pyperclip)
    return _LIBS


def _mod() -> str:
    return "command" if OS == "Darwin" else "ctrl"


@skill
def type_text(text: str, submit: bool = False) -> str:
    """Вставляет текст в активное окно через буфер обмена (работает с русским). Старый буфер восстанавливается.

    Args:
        text: что вставить
        submit: true — нажать Enter после вставки
    """
    if not text:
        return _err("Пустой текст.")
    if len(text) > MAX_TYPE:
        return _err(f"Текст слишком длинный ({len(text)} симв., лимит {MAX_TYPE}).")
    pg, pc = _libs()
    try:
        old = pc.paste()
    except Exception:
        old = None
    try:
        pc.copy(text)
        time.sleep(0.08)                # дать буферу обновиться, иначе вставится старое
        pg.hotkey(_mod(), "v")
        time.sleep(0.2)                 # дать окну забрать вставку до восстановления буфера
        if submit:
            pg.press("enter")
    finally:
        if old is not None:
            try:
                pc.copy(old)
            except Exception:
                pass
    return f"Вставлено {len(text)} симв.{' и нажат Enter' if submit else ''} в активное окно. Проверь результат screenshot-ом."


@skill
def press_keys(keys: str) -> str:
    """Нажимает клавишу или сочетание клавиш в активном окне.

    Args:
        keys: например "enter", "ctrl+s", "alt+tab", "win+d", "f5"
    """
    pg, _ = _libs()
    parts = [KEY_ALIASES.get(k.strip().lower(), k.strip().lower()) for k in keys.split("+") if k.strip()]
    if not parts:
        return _err("Не указаны клавиши.")
    bad = [k for k in parts if k not in pg.KEYBOARD_KEYS]
    if bad:       # pyautogui молча игнорирует неизвестные клавиши, поэтому проверяем сами
        return _err(f"Неизвестные клавиши: {', '.join(bad)}. Примеры: enter, esc, tab, ctrl, alt, shift, win, f1-f12, a-z.")
    pg.hotkey(*parts)
    return f"Нажато: {'+'.join(parts)}. Проверь результат screenshot-ом."


@skill
def click(x: int, y: int, double: bool = False, button: str = "left") -> str:
    """Кликает мышью по координатам основного экрана (пиксели скриншота).

    Args:
        x: координата X в пикселях
        y: координата Y в пикселях
        double: двойной клик
        button: left, right или middle
    """
    pg, _ = _libs()
    btn = (button or "left").strip().lower()
    if btn not in BUTTONS:
        return _err(f"Неизвестная кнопка '{button}'. Доступно: {', '.join(BUTTONS)}.")
    w, h = pg.size()
    x, y = int(x), int(y)
    if not (0 <= x < w and 0 <= y < h):
        return _err(f"Координаты ({x}, {y}) вне экрана {w}x{h}. Возьми точку со скриншота.")
    pg.click(x, y, clicks=2 if double else 1, button=btn)
    return f"Клик ({x}, {y}) кнопка {btn}{', двойной' if double else ''}. Проверь результат screenshot-ом."


@skill
def scroll(amount: int) -> str:
    """Прокручивает колесо мыши в активном окне.

    Args:
        amount: положительное — вверх, отрицательное — вниз (например -10), от -30 до 30
    """
    pg, _ = _libs()
    n = max(-30, min(30, int(amount)))
    if n == 0:
        return _err("amount не должен быть 0.")
    pg.scroll(n)
    return f"Прокручено {'вверх' if n > 0 else 'вниз'} на {abs(n)}."


@skill
def screen_size() -> str:
    """Возвращает размер основного экрана и текущую позицию курсора."""
    pg, _ = _libs()
    w, h = pg.size()
    p = pg.position()
    return f"Экран {w}x{h}, курсор ({p.x}, {p.y})."


@skill
def get_clipboard() -> str:
    """Возвращает текст из буфера обмена."""
    _, pc = _libs()
    return pc.paste()[:3000] or "(буфер пуст)"


@skill
def set_clipboard(text: str) -> str:
    """Копирует текст в буфер обмена.

    Args:
        text: текст
    """
    if not text:
        return _err("Пустой текст.")
    _, pc = _libs()
    pc.copy(text)
    return f"Скопировано в буфер {len(text)} симв."