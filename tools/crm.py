"""CRM для учёта рассылки (SQLite). Группа: sales."""
import csv
import datetime
import re
import sqlite3

from core.config import WORKSPACE
from core.context import OUTBOX
from core.tools import toolset

skill = toolset("sales")
DB_PATH = WORKSPACE / "crm.db"
VALID_STATUSES = ("new", "sent", "replied", "rejected", "bounced", "converted")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _conn() -> sqlite3.Connection:
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    con.execute("""
        CREATE TABLE IF NOT EXISTS leads (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            email TEXT UNIQUE NOT NULL,
            company TEXT DEFAULT '',
            contact_name TEXT DEFAULT '',
            website TEXT DEFAULT '',
            status TEXT DEFAULT 'new',
            subject TEXT DEFAULT '',
            notes TEXT DEFAULT '',
            sent_at TEXT DEFAULT '',
            updated_at TEXT NOT NULL
        )
    """)
    con.commit()
    return con


def _now() -> str:
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


@skill
def crm_add_lead(
    email: str,
    company: str = "",
    contact_name: str = "",
    website: str = "",
    notes: str = "",
) -> str:
    """Добавляет новый контакт в CRM со статусом new (или обновляет пустые поля, если email уже есть).

    Args:
        email: реальный email-адрес получателя
        company: название компании
        contact_name: имя контактного лица
        website: сайт компании
        notes: заметки по контакту
    """
    em = email.strip().lower()
    if not EMAIL_RE.match(em):
        return f"Ошибка: некорректный email '{email}'."

    with _conn() as con:
        row = con.execute("SELECT * FROM leads WHERE email = ?", (em,)).fetchone()
        if row:
            con.execute(
                """
                UPDATE leads
                SET company = COALESCE(NULLIF(?, ''), company),
                    contact_name = COALESCE(NULLIF(?, ''), contact_name),
                    website = COALESCE(NULLIF(?, ''), website),
                    notes = COALESCE(NULLIF(?, ''), notes),
                    updated_at = ?
                WHERE email = ?
                """,
                (company.strip(), contact_name.strip(), website.strip(), notes.strip(), _now(), em),
            )
            return f"Контакт уже был в CRM (статус: {row['status']}), данные обновлены: {em}"

        con.execute(
            """
            INSERT INTO leads (email, company, contact_name, website, status, notes, updated_at)
            VALUES (?, ?, ?, ?, 'new', ?, ?)
            """,
            (em, company.strip(), contact_name.strip(), website.strip(), notes.strip(), _now()),
        )
    return f"Добавлен в CRM: {em} ({company or 'без компании'}), статус: new"


@skill
def crm_set_status(email: str, status: str, subject: str = "", notes: str = "") -> str:
    """Меняет статус контакта в CRM (new, sent, replied, rejected, bounced, converted).

    Args:
        email: email контакта в CRM
        status: новый статус (new, sent, replied, rejected, bounced, converted)
        subject: тема отправленного письма (необязательно)
        notes: дополнительная заметка (необязательно)
    """
    em = email.strip().lower()
    st = status.strip().lower()
    if st not in VALID_STATUSES:
        return f"Ошибка: неизвестный статус '{status}'. Допустимые: {', '.join(VALID_STATUSES)}"

    now = _now()
    with _conn() as con:
        row = con.execute("SELECT id, sent_at FROM leads WHERE email = ?", (em,)).fetchone()
        if not row:
            return f"Не найдено: контакт {em} отсутствует в CRM."

        sent_at = now if st == "sent" else row["sent_at"]
        con.execute(
            """
            UPDATE leads
            SET status = ?,
                subject = COALESCE(NULLIF(?, ''), subject),
                notes = CASE WHEN ? != '' THEN ? ELSE notes END,
                sent_at = ?,
                updated_at = ?
            WHERE email = ?
            """,
            (st, subject.strip(), notes.strip(), notes.strip(), sent_at, now, em),
        )
    return f"Статус {em} обновлён -> {st}"


@skill
def crm_get_lead(email: str) -> str:
    """Проверяет наличие контакта в CRM и его текущий статус рассылки.

    Args:
        email: email-адрес для проверки
    """
    em = email.strip().lower()
    with _conn() as con:
        row = con.execute("SELECT * FROM leads WHERE email = ?", (em,)).fetchone()
    if not row:
        return f"Не найдено: {em} нет в CRM."
    return (
        f"ID: {row['id']} | Email: {row['email']} | Статус: {row['status']}\n"
        f"Компания: {row['company'] or '-'} | Контакт: {row['contact_name'] or '-'} | Сайт: {row['website'] or '-'}\n"
        f"Тема: {row['subject'] or '-'} | Отправлено: {row['sent_at'] or '-'} | Обновлено: {row['updated_at']}\n"
        f"Заметки: {row['notes'] or '-'}"
    )


@skill
def crm_list_leads(status: str = "", limit: int = 50) -> str:
    """Показывает список контактов в CRM с фильтром по статусу.

    Args:
        status: фильтр по статусу (new, sent, replied, rejected, bounced, converted) или пусто для всех
        limit: максимум строк (по умолчанию 50)
    """
    st = status.strip().lower()
    if st and st not in VALID_STATUSES:
        return f"Ошибка: неизвестный статус '{status}'. Допустимые: {', '.join(VALID_STATUSES)}"

    lim = max(1, min(int(limit), 200))
    with _conn() as con:
        if st:
            rows = con.execute(
                "SELECT * FROM leads WHERE status = ? ORDER BY updated_at DESC LIMIT ?",
                (st, lim),
            ).fetchall()
        else:
            rows = con.execute(
                "SELECT * FROM leads ORDER BY updated_at DESC LIMIT ?",
                (lim,),
            ).fetchall()

    if not rows:
        return "В CRM нет подходящих записей."

    lines = [
        f"#{r['id']} [{r['status']}] {r['email']} — {r['company'] or 'без компании'}"
        + (f" (отпр. {r['sent_at']})" if r["sent_at"] else "")
        for r in rows
    ]
    return "\n".join(lines)


@skill
def crm_stats() -> str:
    """Возвращает сводку CRM: сколько контактов в каждом статусе."""
    with _conn() as con:
        rows = con.execute(
            "SELECT status, COUNT(*) as cnt FROM leads GROUP BY status ORDER BY cnt DESC"
        ).fetchall()
        total = con.execute("SELECT COUNT(*) FROM leads").fetchone()[0]
    if not total:
        return "CRM пока пуста."
    parts = [f"Всего контактов: {total}"]
    parts += [f"- {r['status']}: {r['cnt']}" for r in rows]
    return "\n".join(parts)


@skill
def crm_export_csv() -> str:
    """Выгружает всю базу CRM в CSV-файл для Excel и отправляет файл пользователю."""
    out_path = WORKSPACE / f"crm_export_{datetime.datetime.now():%Y%m%d_%H%M%S}.csv"
    with _conn() as con:
        rows = con.execute("SELECT * FROM leads ORDER BY id ASC").fetchall()
    if not rows:
        return "Ошибка: CRM пуста, экспортировать нечего."

    cols = ["id", "email", "company", "contact_name", "website", "status", "subject", "notes", "sent_at", "updated_at"]
    with open(out_path, "w", newline="", encoding="utf-8-sig") as f:
        writer = csv.writer(f, delimiter=";")
        writer.writerow(cols)
        for r in rows:
            writer.writerow([r[c] for c in cols])

    OUTBOX.append(str(out_path))
    return f"Выгружено {len(rows)} записей в {out_path}"