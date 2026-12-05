"""Отправка писем через SMTP. Группа: sales."""
import mimetypes
import os
import smtplib
from email.message import EmailMessage
from pathlib import Path

from core.tools import toolset

skill = toolset("sales")


@skill(dangerous=True)
def send_email(to: str, subject: str, body: str, attachments: str = "", sender: str = "") -> str:
    """Отправляет реальное письмо через SMTP без открытия браузера. Всегда требует подтверждения.

    Args:
        to: email получателя (несколько — через запятую), например "name@example.com"
        subject: тема письма
        body: текст письма
        attachments: пути к файлам-вложениям через запятую (необязательно)
        sender: адрес отправителя (необязательно, по умолчанию SMTP_USER из .env)
    """
    host = os.getenv("SMTP_HOST", "smtp.gmail.com").strip()
    port = int(os.getenv("SMTP_PORT", "587"))
    user = os.getenv("SMTP_USER", "").strip()
    password = os.getenv("SMTP_APP_PASSWORD", "").strip().replace(" ", "")
    from_addr = (sender or user).strip()

    if not user or not password:
        return "Не настроены SMTP_USER или SMTP_APP_PASSWORD в .env (нужен пароль приложения Google)."
    if not to.strip():
        return "Не указан адрес получателя (to)."

    msg = EmailMessage()
    msg["From"] = from_addr
    msg["To"] = to.strip()
    msg["Subject"] = subject.strip() or "(без темы)"
    msg.set_content(body)

    for raw in [a.strip() for a in attachments.split(",") if a.strip()]:
        p = Path(raw).expanduser()
        if not p.is_file():
            return f"Вложение не найдено: {raw}"
        ctype, _ = mimetypes.guess_type(p.name)
        maintype, subtype = (ctype or "application/octet-stream").split("/", 1)
        msg.add_attachment(p.read_bytes(), maintype=maintype, subtype=subtype, filename=p.name)

    try:
        if port == 465:
            with smtplib.SMTP_SSL(host, port, timeout=30) as server:
                server.login(user, password)
                server.send_message(msg)
        else:
            with smtplib.SMTP(host, port, timeout=30) as server:
                server.ehlo()
                server.starttls()
                server.ehlo()
                server.login(user, password)
                server.send_message(msg)
        return f"Письмо отправлено: кому={to.strip()}, тема={msg['Subject']}"
    except smtplib.SMTPAuthenticationError:
        return "Ошибка авторизации SMTP: проверь SMTP_USER и SMTP_APP_PASSWORD (нужен именно пароль приложения)."
    except Exception as e:
        return f"Ошибка отправки письма: {type(e).__name__}: {e}"