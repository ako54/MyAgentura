#!/usr/bin/env python3
"""Telegram-бот для локального агента. Запуск: python tg_bot.py"""
import base64
import html
import io
import json
import re
import sys
import threading
import time
import uuid
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import requests
from requests.adapters import HTTPAdapter

import core
from core import audio, config, context, docs, llm, memory, scheduler, session, skills, tools, vectors
from core.agent import Agent
from core.log import LOG_DIR, log, short

TOKEN = config.env_str("TG_TOKEN")
_raw_ids = config.env_str("TG_ALLOWED_IDS") or config.env_str("TG_ALLOWED_USERS")
ALLOWED = {int(x) for x in _raw_ids.replace(" ", "").split(",") if x.strip().lstrip("-").isdigit()}
CONFIRM_TIMEOUT = config.env_int("CONFIRM_TIMEOUT", 120)
MAX_WORKERS = config.env_int("BOT_WORKERS", 2)
CHUNK = 3500

if not TOKEN:
    sys.exit("Нет токена. В .env нужны строки TG_TOKEN=... и TG_ALLOWED_IDS=...")

API = f"https://api.telegram.org/bot{TOKEN}"
FILE_API = f"https://api.telegram.org/file/bot{TOKEN}"
PENDING: dict[str, dict] = {}
EXECUTOR = ThreadPoolExecutor(max_workers=MAX_WORKERS, thread_name_prefix="agent")
_http = requests.Session()
_http.mount("https://", HTTPAdapter(pool_connections=4, pool_maxsize=12))
AGENT = None    # создаётся в main()

TOOL_LABELS = {
    "web_research": "🔎 ищу и читаю", "web_search": "🔎 ищу", "fetch_url": "📄 читаю страницу",
    "find_businesses": "🏢 собираю компании", "site_contacts": "📇 смотрю сайт", "screenshot": "📸 скриншот",
    "run_python": "🐍 выполняю код", "run_shell": "💻 команда", "run_in_project": "💻 запускаю",
    "read_file": "📄 читаю файл", "read_code": "📄 читаю код", "edit_code": "✏️ правлю код",
    "write_code": "✏️ пишу код", "write_file": "💾 сохраняю", "send_email": "✉️ отправляю письмо",
    "use_skill": "📘 скилл", "enable_tools": "🧰 подключаю", "remember": "🧠 запоминаю",
}


# ================= TELEGRAM API =================
def _safe(e) -> str:
    return f"{type(e).__name__}: {e}".replace(TOKEN, "***")


def tg(method: str, **params):
    last = None
    for attempt in range(3):
        try:
            r = _http.post(f"{API}/{method}", json=params, timeout=(10, 30))
            data = r.json()
        except (requests.ConnectionError, requests.Timeout) as e:
            last = RuntimeError(f"Telegram {method}: сеть ({type(e).__name__})")
            time.sleep(1 + attempt)
            continue
        except ValueError:
            raise RuntimeError(f"Telegram {method}: плохой ответ (HTTP {r.status_code})")
        if data.get("ok"):
            return data["result"]
        retry = (data.get("parameters") or {}).get("retry_after")
        if data.get("error_code") == 429 and retry is not None and attempt < 2:
            time.sleep(min(int(retry), 30))
            continue
        raise RuntimeError(f"Telegram {method}: {data.get('description')}")
    raise last or RuntimeError(f"Telegram {method}: ошибка")


def typing(chat_id: int):
    try:
        tg("sendChatAction", chat_id=chat_id, action="typing")
    except Exception:
        pass


# ================= ФОРМАТИРОВАНИЕ =================
def md_to_html(text: str) -> str:
    """Markdown модели → безопасный Telegram HTML."""
    blocks, inline = [], []

    def save_block(m):
        lang = html.escape((m.group(1) or "").strip())
        code = html.escape(m.group(2).strip("\n"))
        blocks.append(f'<pre><code class="language-{lang}">{code}</code></pre>' if lang else f"<pre>{code}</pre>")
        return f"\x00B{len(blocks) - 1}\x00"

    text = re.sub(r"```([\w+-]*)[ \t]*\n?(.*?)```", save_block, text, flags=re.S)
    text = re.sub(r"```([\w+-]*)[ \t]*\n?(.*)$", save_block, text, flags=re.S)

    def save_inline(m):
        inline.append(f"<code>{html.escape(m.group(1))}</code>")
        return f"\x00I{len(inline) - 1}\x00"

    text = re.sub(r"`([^`\n]+)`", save_inline, text)
    text = html.escape(text, quote=False)
    text = re.sub(r"^\|?[\s:|-]+\|[\s:|-]*$", "", text, flags=re.M)            # разделитель таблицы
    text = re.sub(r"^\|(.+)\|\s*$", lambda m: " · ".join(c.strip() for c in m.group(1).split("|")), text, flags=re.M)
    text = re.sub(r"^(\s*)[*-]\s+", r"\1• ", text, flags=re.M)
    text = re.sub(r"^#{1,6}\s+(.+)$", r"<b>\1</b>", text, flags=re.M)
    text = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", text, flags=re.S)
    text = re.sub(r"(?<![\*\w])\*(?=\S)(.+?)(?<=\S)\*(?![\*\w])", r"<i>\1</i>", text)
    text = re.sub(r"~~(.+?)~~", r"<s>\1</s>", text)
    text = re.sub(r"\[([^\]]+)\]\((https?://[^)\s]+)\)", r'<a href="\2">\1</a>', text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    for i, c in enumerate(inline):
        text = text.replace(f"\x00I{i}\x00", c)
    for i, c in enumerate(blocks):
        text = text.replace(f"\x00B{i}\x00", c)
    return text


def split_chunks(text: str, limit: int = CHUNK) -> list[str]:
    chunks, open_lang, rest = [], None, text
    while rest:
        if len(rest) <= limit:
            part, rest = rest, ""
        else:
            cut = rest.rfind("\n", 0, limit)
            cut = cut if cut > limit // 2 else limit
            part, rest = rest[:cut], rest[cut:].lstrip("\n")
        if open_lang is not None:
            part = f"```{open_lang}\n{part}"
        fences = re.findall(r"```([\w+-]*)", part)
        if len(fences) % 2 == 1:
            open_lang = fences[-1]
            part += "\n```"
        else:
            open_lang = None
        chunks.append(part)
    return chunks or ["(пусто)"]


def send_text(chat_id: int, text: str, **extra):
    text = (text or "").strip() or "(пусто)"
    last = None
    for part in split_chunks(text):
        try:
            last = tg("sendMessage", chat_id=chat_id, text=md_to_html(part), parse_mode="HTML",
                      link_preview_options={"is_disabled": True}, **extra)
        except RuntimeError:
            for i in range(0, len(part), 4000):
                last = tg("sendMessage", chat_id=chat_id, text=part[i:i + 4000], **extra)
    return last


def send_file(chat_id: int, path: str):
    p = Path(path)
    if not p.is_file():
        send_text(chat_id, f"Файл не найден: {path}")
        return
    is_img = p.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp")
    method, field = ("sendPhoto", "photo") if is_img and p.stat().st_size < 10_000_000 else ("sendDocument", "document")
    try:
        with open(p, "rb") as f:
            data = _http.post(f"{API}/{method}", data={"chat_id": chat_id}, files={field: (p.name, f)},
                              timeout=180).json()
        if not data.get("ok"):
            log.error(f"Файл {p} не отправлен: {data.get('description')}")
            send_text(chat_id, f"Не удалось отправить файл: {data.get('description')}")
        else:
            log.info(f"Файл отправлен в chat={chat_id}: {p}")
    except Exception as e:
        log.exception(f"Файл {p} не отправлен: {_safe(e)}")
        send_text(chat_id, f"Не удалось отправить файл: {_safe(e)}")


def flush_outbox(chat_id: int):
    for item in context.OUTBOX.drain():
        if Path(item).is_file():
            send_file(chat_id, item)
        else:
            send_text(chat_id, item)


# ================= КАРТИНКИ ОТ ПОЛЬЗОВАТЕЛЯ =================
def tg_download(file_id: str) -> bytes:
    fp = tg("getFile", file_id=file_id)["file_path"]
    r = _http.get(f"{FILE_API}/{fp}", timeout=120)
    r.raise_for_status()
    return r.content


def download_image_b64(file_id: str) -> str:
    data = tg_download(file_id)
    try:
        from PIL import Image
        im = Image.open(io.BytesIO(data))
        if max(im.size) > context.MAX_IMG_SIDE:
            im.thumbnail((context.MAX_IMG_SIDE, context.MAX_IMG_SIDE))
            buf = io.BytesIO()
            im.convert("RGB").save(buf, "JPEG", quality=88)
            data = buf.getvalue()
    except Exception:
        pass
    return base64.b64encode(data).decode()


# ================= ПОДТВЕРЖДЕНИЯ =================
def _short(args) -> str:
    if isinstance(args, dict):
        args = {k: (v[:400] + "…" if isinstance(v, str) and len(v) > 400 else v) for k, v in args.items()}
    return json.dumps(args, ensure_ascii=False, indent=1)[:2000]


def confirm(name: str, args) -> bool:
    chat_id = context.chat_id()
    if chat_id is None:
        return False
    token = uuid.uuid4().hex[:12]
    ev = threading.Event()
    PENDING[token] = {"event": ev, "result": False}
    text = f"⚠️ Агент хочет выполнить: {name}\n{_short(args)}"
    from core import security
    if security.tainted():
        text += "\n\n🛡 " + security.taint_reason()
    msg = tg("sendMessage", chat_id=chat_id, text=text, reply_markup={"inline_keyboard": [[
        {"text": "✅ Разрешить", "callback_data": f"ok:{token}"},
        {"text": "❌ Отклонить", "callback_data": f"no:{token}"},
    ]]})
    log.info(f"Запрос подтверждения chat={chat_id}: {name} {short(args, 400)}")
    answered = ev.wait(CONFIRM_TIMEOUT)
    res = PENDING.pop(token, {}).get("result", False)
    log.info(f"Подтверждение {name}: {'разрешено' if res else ('отклонено' if answered else 'время вышло')}")
    if not answered:
        try:
            tg("editMessageText", chat_id=chat_id, message_id=msg["message_id"], text=text + "\n\n⏱ Время вышло")
        except Exception:
            pass
    return res


def notify(cid, msg):
    targets = [cid] if cid else list(ALLOWED)
    for t in targets:
        try:
            send_text(t, msg)
        except Exception as e:
            log.error(f"Не удалось отправить уведомление в {t}: {_safe(e)}")


def run_scheduled(chat_id, prompt: str) -> str:
    """Выполняет задачу по расписанию отдельным диалогом и кладёт итог в историю чата (чтобы можно было уточнить)."""
    cid = chat_id or (next(iter(ALLOWED)) if ALLOWED else 0)
    sess = session.get(cid)
    with sess.lock:
        context.set_chat(cid)
        tmp = session.Session(cid)
        answer = AGENT.run(tmp, prompt, on_files=lambda: flush_outbox(cid))
        flush_outbox(cid)
        sess.messages += [{"role": "user", "content": f"[задача по расписанию] {prompt}"},
                          {"role": "assistant", "content": answer}]
        session.save_all()
    return answer


tools.confirm_handler = confirm
scheduler.notify = notify
scheduler.runner = run_scheduled


# ================= ОБРАБОТКА ЗАПРОСА =================
class Streamer:
    """Ответ печатается в Telegram по мере генерации: одно сообщение-черновик, обновляется раз в ~1 с.
    В конце заменяется отформатированным ответом. Если модель вместо ответа вызвала инструмент — черновик удаляется."""
    INTERVAL = 1.0
    HIDE = ("{", "[", "```", "<tool", "print(", "default_api")     # похоже на вызов инструмента текстом — не показывать

    def __init__(self, chat_id: int):
        self.chat_id, self.msg_id, self.last, self.shown, self.text = chat_id, None, 0.0, "", ""
        self.enabled = config.env_bool("STREAM_ANSWERS", True)

    def event(self, kind: str, text: str):
        if not self.enabled:
            return
        if kind == "reset":
            self.drop()
            return
        self.text = text
        t = text.lstrip()
        if len(t) < 12 or t.startswith(self.HIDE) or len(t) > CHUNK:
            return                      # слишком мало, похоже на служебное или уже длинно — допишем в конце
        if time.time() - self.last < self.INTERVAL:
            return
        self.last = time.time()
        shown = t + " ▌"
        try:
            if self.msg_id:
                tg("editMessageText", chat_id=self.chat_id, message_id=self.msg_id, text=shown)
            else:
                self.msg_id = tg("sendMessage", chat_id=self.chat_id, text=shown)["message_id"]
            self.shown = shown
        except Exception as e:
            log.debug(f"Поток: {_safe(e)}")

    def drop(self):
        mid, self.msg_id, self.shown = self.msg_id, None, ""
        if mid:
            try:
                tg("deleteMessage", chat_id=self.chat_id, message_id=mid)
            except Exception:
                pass

    def finish(self, answer: str):
        """Окончательный ответ: первую часть кладём в сообщение-черновик (с форматированием), остальное — следом."""
        if not self.msg_id:
            send_text(self.chat_id, answer)
            return
        parts = split_chunks((answer or "").strip() or "(пусто)")
        try:
            tg("editMessageText", chat_id=self.chat_id, message_id=self.msg_id, text=md_to_html(parts[0]),
               parse_mode="HTML", link_preview_options={"is_disabled": True})
        except RuntimeError as e:
            if "not modified" not in str(e):
                try:
                    tg("editMessageText", chat_id=self.chat_id, message_id=self.msg_id, text=parts[0][:4000])
                except Exception:
                    self.drop()
                    send_text(self.chat_id, answer)
                    return
        for p in parts[1:]:
            send_text(self.chat_id, p)


class Progress:
    """Одно сообщение «что делаю сейчас», которое обновляется и удаляется в конце. Плюс typing."""

    def __init__(self, chat_id: int):
        self.chat_id, self.msg_id, self.lines = chat_id, None, []
        self._stop = threading.Event()
        threading.Thread(target=self._typing, daemon=True).start()

    def _typing(self):
        while not self._stop.is_set():
            typing(self.chat_id)
            self._stop.wait(4.5)

    def step(self, name: str, args: dict, out: str):
        label = TOOL_LABELS.get(name, f"🔧 {name}")
        detail = args.get("query") or args.get("name") or args.get("url") or args.get("path") or ""
        mark = "❌" if out.startswith("[ERROR]") else "✓"
        self.lines.append(f"{mark} {label}" + (f": {str(detail)[:60]}" if detail else ""))
        text = "\n".join(self.lines[-8:])
        try:
            if self.msg_id:
                tg("editMessageText", chat_id=self.chat_id, message_id=self.msg_id, text=text)
            else:
                self.msg_id = tg("sendMessage", chat_id=self.chat_id, text=text,
                                 disable_notification=True)["message_id"]
        except Exception:
            pass

    def close(self):
        self._stop.set()
        mid, self.msg_id = self.msg_id, None
        if mid:
            try:
                tg("deleteMessage", chat_id=self.chat_id, message_id=mid)
            except Exception:
                pass


QUICK = [
    (re.compile(r"^/?(скрин|скриншот|screen|screenshot)$", re.I), "screenshot", {}),
    (re.compile(r"^(время|дата|который час)$", re.I), "get_datetime", {}),
    (re.compile(r"^(заблокируй|блокировка|lock)$", re.I), "lock_screen", {}),
]


INBOX = config.WORKSPACE / "inbox"


def _voice_to_text(chat_id: int, voice_id: str) -> str:
    typing(chat_id)
    t0 = time.time()
    text, sure = audio.transcribe_checked(tg_download(voice_id))
    log.info(f"Голосовое chat={chat_id} расшифровано за {time.time() - t0:.1f}с (уверенно={sure}): {short(text, 500)}")
    if not text:
        send_text(chat_id, "🎤 Не разобрал речь. Запиши ещё раз чуть громче и ближе к микрофону — или напиши текстом.")
        return ""
    if not sure:
        send_text(chat_id, f"🎤 Не уверен, что расслышал правильно:\n_{text}_\n\n"
                           "Запись тихая или шумная — выполнять не стал. Повтори громче или напиши текстом.")
        return ""
    send_text(chat_id, f"🎤 _{text}_")
    return text


def _receive_document(doc: dict, caption: str) -> str:
    """Сохраняет присланный файл в workspace/inbox, индексирует в базу знаний, возвращает задание для агента."""
    INBOX.mkdir(exist_ok=True)
    name = re.sub(r'[<>:"/\\|?*]', "_", doc.get("file_name") or f"file_{int(time.time())}")
    path = INBOX / name
    if path.exists():
        path = INBOX / f"{path.stem}_{int(time.time())}{path.suffix}"
    path.write_bytes(tg_download(doc["file_id"]))
    log.info(f"Получен файл: {path} ({path.stat().st_size // 1024} КБ)")
    note = ""
    if path.suffix.lower() in docs.SUPPORTED and AGENT.rag:
        try:
            src = str(path.resolve())
            chunks = vectors.chunk_text(docs.read_any(path))
            n = vectors.add("docs", [f"[{path.name}] {c}" for c in chunks], source=src)
            note = f" Он уже добавлен в базу знаний ({n} фрагментов) — для вопросов по нему используй search_knowledge."
            log.info(f"Файл {path.name} добавлен в базу знаний: {n} фрагментов")
        except Exception as e:
            log.exception(f"Файл {path.name} не добавлен в базу знаний")
            note = f" (в базу знаний не добавлен: {e})"
    task = caption or "Изучи этот файл и кратко скажи, что в нём главное."
    return f"[Владелец прислал файл: {path}]{note}\n{task}"


def process(chat_id: int, text: str, file_id: str | None = None, voice_id: str | None = None,
            doc: dict | None = None):
    context.set_chat(chat_id)
    sess = session.get(chat_id)
    prog = None
    try:
        with sess.lock:
            if voice_id:
                text = _voice_to_text(chat_id, voice_id)
                if not text:
                    return
            if doc:
                text = _receive_document(doc, text)
            for rx, name, args in QUICK:
                if not file_id and rx.match(text.strip()) and name in tools.REGISTRY:
                    out = tools.execute(name, dict(args))
                    log.info(f"Быстрая команда chat={chat_id}: {name} -> {short(out, 200)}")
                    flush_outbox(chat_id)
                    if out.startswith("[ERROR]") or name != "screenshot":
                        send_text(chat_id, re.sub(r"^\[(OK|ERROR)\]\s*", "", out))
                    context.drain_images()
                    return
            prog = Progress(chat_id)
            stream = Streamer(chat_id)
            images = [download_image_b64(file_id)] if file_id else None
            try:
                answer = AGENT.run(sess, text, images=images, on_step=prog.step,
                                   on_files=lambda: flush_outbox(chat_id), on_stream=stream.event)
            except Exception:
                stream.drop()
                raise
            prog.close()
            stream.finish(answer)
            AGENT.compact(sess)
            session.save_all()
    except Exception as e:
        if isinstance(e, llm.OllamaDown):
            log.error(f"chat={chat_id}: {e}")
            msg = str(e)
        else:
            log.exception(f"Ошибка обработки запроса chat={chat_id}: {_safe(e)}")
            msg = f"Ошибка: {_safe(e)}"
        try:
            send_text(chat_id, "⚠️ " + msg)
        except Exception as e2:
            log.error(f"Не удалось отправить ошибку в чат {chat_id}: {_safe(e2)}")
    finally:
        if prog:
            prog.close()


# ================= КОМАНДЫ =================
def status_text() -> str:
    counts = tools.group_counts()
    lines = [
        f"Модель: `{llm.model}` | зрение: {'да' if context.VISION else 'нет'}",
        f"Контекст: {config.NUM_CTX} | think: {config.THINK} | шагов максимум: {config.MAX_STEPS}",
        f"Автоподтверждение: {'вкл' if config.AUTO_APPROVE else 'выкл'} "
        f"(всегда спрашивают: {', '.join(sorted(config.ALWAYS_CONFIRM))})",
        "Инструменты: " + ", ".join(f"{g}={n}" for g, n in sorted(counts.items())),
        f"Скиллы: {', '.join(skills.SKILLS) or 'нет'}",
    ]
    if AGENT and AGENT.rag:
        st = vectors.stats()
        lines.append(f"Память по смыслу ({vectors.EMBED_MODEL}): документы={st.get('docs', 0)}, "
                     f"разговоры={st.get('dialog', 0)}, заметки={st.get('notes', 0)}")
    else:
        lines.append(f"Память по смыслу: ❌ выкл (ollama pull {vectors.EMBED_MODEL})")
    used, limit = llm.commit_gb()
    lines.append(f"Память Windows: занято {used:.1f} из {limit:.1f} ГБ (модель перезагрузится, если останется "
                 f"< {config.LLM_COMMIT_MIN_GB:g} ГБ) | процессы моделей зарезервировали {llm.runner_ram_gb():.1f} ГБ")
    if tools.LOAD_ERRORS:
        lines.append("⚠️ Не загрузились: " + "; ".join(f"{k}: {v}" for k, v in tools.LOAD_ERRORS.items()))
    try:
        for m in _http.get(f"{config.OLLAMA_URL}/api/ps", timeout=5).json().get("models", []):
            size, vram = m.get("size") or 0, m.get("size_vram") or 0
            pct = round(100 * vram / size) if size else 0
            lines.append(f"Ollama: {m.get('name')} в памяти, {pct}% на GPU"
                         + (" ⚠️ часть на CPU — уменьши NUM_CTX" if pct < 95 else ""))
    except Exception:
        lines.append("Ollama: ❌ недоступна")
    return "\n".join(lines)


HELP = ("Готов. Пиши текстом, говори голосом, присылай фото и документы (PDF, Word, Excel — запомню их).\n"
        "/skills — скиллы, /tools — инструменты, /tasks — расписание, /status — состояние, /logs — ошибки, "
        "/reset — новый диалог, "
        "/memory — память, /auto on|off — автоподтверждение, /think on|off|auto, /reload — перечитать скиллы и инструменты.")


def handle_message(m: dict):
    chat_id = m["chat"]["id"]
    uid = (m.get("from") or {}).get("id")
    text = (m.get("text") or m.get("caption") or "").strip()
    cmd = text.split()[0].split("@")[0].lower() if text.startswith("/") else ""
    arg = text.split(maxsplit=1)[1].strip().lower() if cmd and len(text.split()) > 1 else ""

    kind = next((k for k in ("photo", "voice", "audio", "video_note", "document") if m.get(k)), "text")
    if cmd == "/id":
        send_text(chat_id, f"Твой Telegram ID: `{uid}`")
        return
    if uid not in ALLOWED:
        user = m.get("from") or {}
        log.warning(f"Чужой пользователь: id={uid} @{user.get('username')} {user.get('first_name')}: {short(text, 200)}")
        send_text(chat_id, f"Доступ закрыт. Твой ID: `{uid}`")
        return
    log.info(f"Входящее chat={chat_id} [{kind}]: {short(text, 300)}" if cmd == "" else f"Команда chat={chat_id}: {text}")

    file_id = None
    if m.get("photo"):
        file_id = m["photo"][-1]["file_id"]
    elif m.get("document") and (m["document"].get("mime_type") or "").startswith("image/"):
        file_id = m["document"]["file_id"]

    sess = session.get(chat_id)
    busy = sess.lock.locked()
    queued = "⏳ Предыдущий запрос ещё выполняется, этот в очереди."

    media = m.get("voice") or m.get("audio") or m.get("video_note")
    if media:
        if (media.get("file_size") or 0) > 20_000_000:
            send_text(chat_id, "Аудио больше 20 МБ — Telegram не даёт боту его скачать.")
            return
        if busy:
            send_text(chat_id, queued)
        EXECUTOR.submit(process, chat_id, "", None, media["file_id"])
        return
    if m.get("document") and not file_id:
        d = m["document"]
        if (d.get("file_size") or 0) > 20_000_000:
            send_text(chat_id, "Файл больше 20 МБ — Telegram не даёт боту его скачать. Положи его на ПК и дай путь.")
            return
        if busy:
            send_text(chat_id, queued)
        EXECUTOR.submit(process, chat_id, text, None, None, d)
        return
    if file_id:
        if not context.VISION:
            send_text(chat_id, f"Модель `{llm.model}` не умеет распознавать изображения.")
            return
        if busy:
            send_text(chat_id, "⏳ Предыдущий запрос ещё выполняется, фото в очереди.")
        EXECUTOR.submit(process, chat_id, text or "Опиши подробно, что на изображении.", file_id)
        return
    if not text:
        send_text(chat_id, "Пока понимаю текст и изображения.")
        return

    if cmd in ("/start", "/help"):
        send_text(chat_id, HELP)
    elif cmd == "/reset":
        if busy:
            send_text(chat_id, "⏳ Сейчас выполняется запрос. Повтори /reset, когда закончит.")
            return
        sess.reset()
        session.save_all()
        send_text(chat_id, "Диалог сброшен.")
    elif cmd == "/skills":
        send_text(chat_id, "\n".join(f"**{s.name}** — {s.description}" for s in skills.SKILLS.values())
                  or "Скиллов нет.")
    elif cmd == "/tools":
        by = defaultdict(list)
        for t in tools.REGISTRY.values():
            by[t.group].append(t.name + (" ⚠️" if t.dangerous else ""))
        send_text(chat_id, "\n".join(f"**{g}** ({len(v)}): {', '.join(v)}" for g, v in sorted(by.items())))
    elif cmd == "/status":
        send_text(chat_id, status_text())
    elif cmd == "/lessons":
        p = AGENT.LESSONS_MD
        lines = p.read_text(encoding="utf-8").splitlines()[-30:] if p.exists() else []
        send_text(chat_id, ("Уроки, которые я вынес из своих ошибок:\n" + "\n".join(lines)
                            + f"\n\nФайл: `{p}` — можно править руками.") if lines
                  else "Пока уроков нет — значит, ошибок не было 🙂")
    elif cmd == "/logs":
        if arg in ("file", "файл", "all"):
            for name in ("agent.log", "errors.log"):
                if (LOG_DIR / name).exists():
                    send_file(chat_id, str(LOG_DIR / name))
        else:
            p = LOG_DIR / "errors.log"
            lines = p.read_text(encoding="utf-8", errors="replace").splitlines()[-40:] if p.exists() else []
            send_text(chat_id, ("Последние ошибки:\n```\n" + "\n".join(lines)[-3300:] + "\n```") if lines
                      else "Ошибок нет 👍")
            send_text(chat_id, "Полные логи файлами: /logs file")
    elif cmd == "/tasks":
        context.set_chat(chat_id)
        send_text(chat_id, tools.execute("list_tasks", {}).removeprefix("[OK] ")
                  + "\n\nОтменить: «отмени задачу <id>». Новую: «каждый день в 9:00 присылай курс лари».")
    elif cmd == "/memory":
        send_text(chat_id, memory.for_prompt("", 3500) or "Память пуста.")
    elif cmd == "/auto":
        if arg in ("on", "off"):
            config.AUTO_APPROVE = arg == "on"
        send_text(chat_id, f"Автоподтверждение: {'вкл' if config.AUTO_APPROVE else 'выкл'}.")
    elif cmd == "/think":
        if arg in ("on", "off", "auto"):
            config.THINK = {"on": "1", "off": "0", "auto": "auto"}[arg]
        send_text(chat_id, f"Режим размышления: {config.THINK}.")
    elif cmd == "/reload":
        core.boot(False)
        send_text(chat_id, f"Перезагружено: {len(tools.REGISTRY)} инструментов, {len(skills.SKILLS)} скиллов.")
    else:
        if busy:
            send_text(chat_id, "⏳ Предыдущий запрос ещё выполняется, твой в очереди.")
        EXECUTOR.submit(process, chat_id, text)


def handle_callback(cb: dict):
    uid = (cb.get("from") or {}).get("id")
    action, _, token = (cb.get("data") or "").partition(":")
    p = PENDING.get(token)
    if uid not in ALLOWED or not p:
        tg("answerCallbackQuery", callback_query_id=cb["id"], text="Устарело или нет доступа")
        return
    p["result"] = action == "ok"
    p["event"].set()
    tg("answerCallbackQuery", callback_query_id=cb["id"])
    msg = cb.get("message", {})
    try:
        tg("editMessageText", chat_id=msg["chat"]["id"], message_id=msg["message_id"],
           text=msg.get("text", "") + ("\n\n✅ Разрешено" if p["result"] else "\n\n❌ Отклонено"))
    except Exception:
        pass


# ================= ЗАПУСК =================
def main():
    global AGENT
    core.start()
    AGENT = Agent()
    log.info(f"История: {sum(len(s.messages) for s in session._SESSIONS.values())} сообщений")
    if not ALLOWED:
        log.warning("TG_ALLOWED_IDS пуст — бот никому не ответит. Напиши боту /id и впиши ID в .env.")
    # прогрев: модель в память + история основного чата в кэш (первый ответ без долгого пересчёта)
    owner = max(ALLOWED, key=lambda c: len(session.get(c).messages)) if ALLOWED else 0
    threading.Thread(target=AGENT.prewarm, args=(session.get(owner),), daemon=True, name="prewarm").start()
    try:
        tg("setMyCommands", commands=[
            {"command": c, "description": d} for c, d in (
                ("status", "состояние агента"), ("reset", "новый диалог"), ("tasks", "расписание и напоминания"),
                ("logs", "последние ошибки (/logs file — файлы логов)"),
                ("lessons", "уроки, которые агент вынес из ошибок"),
                ("skills", "скиллы"),
                ("tools", "инструменты"), ("memory", "память"), ("think", "режим размышления"),
                ("reload", "перечитать скиллы"))])
    except Exception:
        pass
    me = tg("getMe")
    log.info(f"Бот @{me['username']} запущен. Ctrl+C — остановка. Логи: {LOG_DIR}")
    offset = None
    heartbeat = config.WORKSPACE / "heartbeat.txt"
    while True:
        try:
            heartbeat.write_text(str(time.time()))     # пульс для сторожа run_bot.py: цикл жив
        except OSError:
            pass
        try:
            body = {"timeout": 50, "allowed_updates": ["message", "callback_query"]}
            if offset is not None:
                body["offset"] = offset
            data = _http.post(f"{API}/getUpdates", json=body, timeout=(10, 70)).json()
            if not data.get("ok"):
                raise RuntimeError(data.get("description"))
            updates = data["result"]
        except KeyboardInterrupt:
            break
        except Exception as e:
            log.warning(f"Polling: {_safe(e)}")
            time.sleep(3)
            continue
        for u in updates:
            offset = u["update_id"] + 1
            try:
                if "message" in u:
                    handle_message(u["message"])
                elif "callback_query" in u:
                    handle_callback(u["callback_query"])
            except Exception as e:
                log.exception(f"Ошибка обработки апдейта: {_safe(e)}")
    EXECUTOR.shutdown(wait=False)


if __name__ == "__main__":
    main()
