"""Планировщик: напоминания (просто текст) и задачи по расписанию (агент выполняет задание и присылает результат).

Хранится в workspace/tasks.json. Запуск задач делает runner(chat_id, prompt) -> str,
который подставляют tg_bot.py / agent.py; отправку сообщений — notify(chat_id, text).
"""
from __future__ import annotations

import datetime as dt
import json
import os
import threading
import time
import uuid

from . import config, context
from .log import log, short
from .tools import ToolError, tool

TASKS_FILE = config.WORKSPACE / "tasks.json"
DAYS = {"пн": 0, "вт": 1, "ср": 2, "чт": 3, "пт": 4, "сб": 5, "вс": 6,
        "mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}
DAY_NAMES = ["пн", "вт", "ср", "чт", "пт", "сб", "вс"]

runner = None   # (chat_id, prompt) -> str
notify = None   # (chat_id, text) -> None
_lock = threading.RLock()
_run_lock = threading.Lock()    # задачи агента выполняются по одной (одна видеокарта)


# ---------------- хранение ----------------
def _load() -> list[dict]:
    try:
        items = json.loads(TASKS_FILE.read_text(encoding="utf-8"))
    except Exception:
        items = []
    if config.REMINDERS_FILE.exists():        # перенос старых напоминаний
        try:
            for r in json.loads(config.REMINDERS_FILE.read_text(encoding="utf-8")):
                items.append({"id": uuid.uuid4().hex[:6], "kind": "remind", "chat": r.get("chat"), "text": r["text"],
                              "repeat": "once", "next": r["due"]})
            config.REMINDERS_FILE.unlink()
            _save(items)
        except Exception:
            pass
    return items


def _save(items: list[dict]):
    tmp = TASKS_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(items, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, TASKS_FILE)


# ---------------- расчёт времени ----------------
def _parse_time(s: str) -> dt.time:
    try:
        return dt.datetime.strptime(s.strip(), "%H:%M").time()
    except ValueError:
        raise ToolError(f"время '{s}' должно быть в формате HH:MM, например 09:00")


def _parse_days(s: str) -> list[int]:
    out = []
    for part in s.lower().replace(" ", "").split(","):
        if part[:3] in DAYS:
            out.append(DAYS[part[:3]])
        elif part[:2] in DAYS:
            out.append(DAYS[part[:2]])
    return sorted(set(out))


def next_run(t: dict, after: dt.datetime) -> float | None:
    rep = t["repeat"]
    if rep == "once":
        return None
    if rep == "interval":
        return after.timestamp() + t["every"] * 60
    at = _parse_time(t["time"])
    allowed = {"daily": list(range(7)), "weekdays": [0, 1, 2, 3, 4], "weekly": t.get("days") or [after.weekday()]}[rep]
    for add in range(0, 8):
        d = after.date() + dt.timedelta(days=add)
        cand = dt.datetime.combine(d, at)
        if cand > after and d.weekday() in allowed:
            return cand.timestamp()
    return None


def _describe(t: dict) -> str:
    when = dt.datetime.fromtimestamp(t["next"]).strftime("%d.%m %H:%M") if t.get("next") else "—"
    rep = {"once": "один раз", "daily": f"каждый день в {t.get('time')}",
           "weekdays": f"по будням в {t.get('time')}",
           "weekly": f"{','.join(DAY_NAMES[d] for d in t.get('days', []))} в {t.get('time')}",
           "interval": f"каждые {t.get('every')} мин"}.get(t["repeat"], t["repeat"])
    what = "⏰ " + t["text"] if t["kind"] == "remind" else "🤖 " + t["text"]
    return f"[{t['id']}] {what} — {rep}, следующий раз {when}"


# ---------------- инструменты ----------------
def _add(kind: str, text: str, time_: str, repeat: str, days: str, every_minutes: int, minutes: int) -> dict:
    now = dt.datetime.now()
    rep = (repeat or "once").strip().lower()
    rep = {"ежедневно": "daily", "каждый день": "daily", "будни": "weekdays", "по будням": "weekdays",
           "еженедельно": "weekly", "раз": "once", "однократно": "once", "интервал": "interval"}.get(rep, rep)
    if rep not in ("once", "daily", "weekdays", "weekly", "interval"):
        raise ToolError("repeat: once, daily, weekdays, weekly или interval")
    t = {"id": uuid.uuid4().hex[:6], "kind": kind, "chat": context.chat_id(), "text": text.strip(), "repeat": rep,
         "time": time_.strip(), "days": _parse_days(days), "every": int(every_minutes or 0), "created": now.timestamp()}
    if rep == "interval":
        if t["every"] < 5:
            raise ToolError("every_minutes должен быть не меньше 5")
        t["next"] = now.timestamp() + t["every"] * 60
    elif rep == "once":
        if int(minutes or 0) > 0:
            t["next"] = now.timestamp() + int(minutes) * 60
        elif time_.strip():
            s = time_.strip()
            try:
                due = dt.datetime.strptime(s, "%Y-%m-%d %H:%M")
            except ValueError:
                due = dt.datetime.combine(now.date(), _parse_time(s))
                if due <= now:
                    due += dt.timedelta(days=1)
            t["next"] = due.timestamp()
        else:
            raise ToolError("для однократного укажи minutes или time")
    else:
        if not time_.strip():
            raise ToolError("укажи time в формате HH:MM")
        if rep == "weekly" and not t["days"]:
            raise ToolError("для weekly укажи days, например 'пн,ср,пт'")
        t["next"] = next_run(t, now)
    with _lock:
        items = _load()
        items.append(t)
        _save(items)
    log.info(f"Расписание: добавлено {t}")
    return t


@tool
def set_reminder(text: str, minutes: int = 0, time: str = "", repeat: str = "once", days: str = "") -> str:
    """Ставит напоминание — в нужное время придёт сообщение с текстом (агент ничего не выполняет).

    Args:
        text: о чём напомнить
        minutes: через сколько минут (для одноразового)
        time: "HH:MM" или "YYYY-MM-DD HH:MM"
        repeat: once (один раз), daily, weekdays (будни) или weekly
        days: для weekly — дни через запятую: пн,вт,ср,чт,пт,сб,вс
    """
    t = _add("remind", text, time, repeat, days, 0, minutes)
    return "Поставил: " + _describe(t)


@tool
def schedule_task(task: str, time: str = "", repeat: str = "daily", days: str = "", every_minutes: int = 0) -> str:
    """Регулярная задача: в заданное время ты (агент) выполнишь задание с инструментами и пришлёшь результат. Например «каждое утро курс лари и погода», «по понедельникам отчёт CRM».

    Args:
        task: что сделать — полное самостоятельное задание, как если бы его написал владелец
        time: время "HH:MM" (для once можно "YYYY-MM-DD HH:MM")
        repeat: daily, weekdays (будни), weekly, interval или once
        days: для weekly — дни через запятую: пн,вт,ср,чт,пт,сб,вс
        every_minutes: для interval — период в минутах (не меньше 5)
    """
    t = _add("task", task, time, repeat, days, every_minutes, 0)
    return "Запланировал: " + _describe(t)


@tool
def list_tasks() -> str:
    """Показывает все напоминания и задачи по расписанию с их id."""
    items = sorted(_load(), key=lambda t: t.get("next") or 0)
    mine = [t for t in items if t.get("chat") in (context.chat_id(), None)]
    return "\n".join(_describe(t) for t in mine) or "Нет напоминаний и задач."


@tool
def cancel_task(task_id: str) -> str:
    """Отменяет напоминание или задачу по id из list_tasks.

    Args:
        task_id: id в квадратных скобках
    """
    with _lock:
        items = _load()
        keep = [t for t in items if t["id"] != task_id.strip("[] ")]
        if len(keep) == len(items):
            raise ToolError(f"нет задачи с id {task_id}. Смотри list_tasks")
        _save(keep)
    return f"Отменено: {task_id}"


# ---------------- цикл ----------------
def _execute(t: dict):
    chat = t.get("chat")
    if t["kind"] == "remind":
        msg = f"⏰ Напоминание: {t['text']}"
    else:
        with _run_lock:
            try:
                answer = runner(chat, t["text"]) if callable(runner) else "(нет исполнителя задач)"
            except Exception as e:
                log.exception(f"Задача по расписанию [{t['id']}] упала")
                answer = f"Не удалось выполнить: {type(e).__name__}: {e}"
        msg = f"🤖 По расписанию: {t['text']}\n\n{answer}"
    log.info(f"Расписание [{t['id']}] {t['kind']} -> chat={chat}: {short(msg, 500)}")
    if callable(notify):
        notify(chat, msg)
    else:
        print("\n" + msg)


def _loop():
    while True:
        time.sleep(20)
        try:
            now = dt.datetime.now()
            due = []
            with _lock:
                items = _load()
                keep = []
                for t in items:
                    if t.get("next") and t["next"] <= now.timestamp():
                        late = now.timestamp() - t["next"]
                        if late < 6 * 3600:          # пропущенные больше 6 часов назад (ПК был выключен) не шлём
                            due.append(dict(t))
                        nxt = next_run(t, now)
                        if nxt is None:
                            continue
                        t["next"] = nxt
                    keep.append(t)
                if due or len(keep) != len(items):
                    _save(keep)
            for t in due:
                threading.Thread(target=_execute, args=(t,), daemon=True).start()
        except Exception as e:
            log.exception(f"Планировщик: {e}")


_started = False


def start():
    global _started
    if not _started:
        _started = True
        threading.Thread(target=_loop, daemon=True, name="scheduler").start()
