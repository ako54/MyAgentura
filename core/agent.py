"""Мозг агента: цикл «модель → инструменты → модель» с подстраховками для небольшой локальной модели.

Что делает агента «умнее» на gemma4:12b:
  * в модель уходят только нужные инструменты (группы + авто-подключение по ключевым словам) — меньше путаницы;
  * скиллы-инструкции подгружаются в промпт под задачу (авто по триггерам или через use_skill);
  * вызов инструмента, написанный текстом, распознаётся и выполняется (llm.extract_text_calls);
  * «сказал, но не сделал» — модель получает толчок вызвать инструмент;
  * после серии ошибок — подсказка остановиться и сменить подход;
  * режим размышления (think) включается для сложных задач и после ошибок;
  * длинная история сжимается в резюме, а не просто обрезается.
"""
from __future__ import annotations

import datetime
import json
import platform
import re
import threading
import time
from pathlib import Path
from string import Template
from typing import Callable

from . import config, context, llm, memory, security, skills, tools, vectors
from .log import log, short
from .session import Session

# Ключевые слова, по которым группа инструментов подключается сама (начала слов)
ROUTES = {
    "web": ("найди", "найти", "поищи", "поиск", "загугл", "гугл", "сайт", "http", "новост", "интернет", "ссылк",
            "погод", "курс валют", "курс доллар", "курс евро", "цена", "цены", "сколько стоит", "узнай", "новинк",
            "последние", "актуальн", "свеж"),
    "dev": ("код", "скрипт", "python", "питон", "проект", "git", "vscode", "ошибк", "тест", "баг", "функци",
            "коммит", "рефактор", "программ на", "напиши программ", "репозитор"),
    "pc": ("скрин", "выключ", "перезагруз", "процесс", "открой", "закрой", "экран", "заблокир", "клик", "буфер",
           "браузер", "запусти", "нажми", "окно", "громкост", "мыш", "клавиатур", "напечатай", "отправь файл",
           "скинь файл", "пришли файл"),
    "sales": ("email", "e-mail", "почт", "письм", "рассылк", "лид", "контакт", "компани", "магазин", "студи",
              "crm", "клиент"),
    "kb": ("проиндексир", "индексир", "база знаний", "базу знаний", "добавь в базу", "документ", "pdf", "docx",
           "заметк"),
}
COMPLEX_RE = re.compile(
    r"(сравни|проанализ|анализ|исследу|план|стратег|почему|объясни|разбер|оптимиз|рефактор|спроектир|"
    r"напиши (код|программ|скрипт|бота)|а потом|затем|после этого|по шагам|подробн)", re.I)
# «Сказал, но не сделал»: обещание действия без вызова инструмента. «Сейчас 23:57» — это НЕ обещание.
# «Проверю…», «Хорошо, сейчас найду», «Секунду, посмотрю» — обещание действия без вызова инструмента
FAKE_RE = re.compile(
    r"^\s*(?:(?:хорошо|ок|окей|ладно|понял|поняла|секунду|минуту|сейчас|давай|давайте|так)[\s,.!:—-]*)*"
    r"(?:я\s+)?(?:сейчас\s+)?(?:сделаю|выполню|открою|найду|поищу|проверю|запущу|отправлю|создам|посмотрю|узнаю|"
    r"уточню|гляну|посчитаю|прочитаю|скачаю|сохраню|выполняю|запускаю|открываю|отправляю|ищу|проверяю|создаю|"
    r"начинаю|смотрю)\b|"
    r"^\s*(?:let me|i'?ll|i will)\s+(?:check|look|search|find|open|run)\b|"
    r"\b(успешно (отправ|сохран|созда|откры)|файл (создан|сохран))", re.I)
NUDGE = ("[система] Ты написал о действии, но не вызвал инструмент. Вызови нужный инструмент через tool_calls прямо "
         "сейчас. Если подходящего инструмента нет — вызови enable_tools / use_skill или честно скажи, чего не хватает.")
# несколько просьб в одном сообщении: «…и посчитай…», два вопроса, «а потом»
MULTI_RE = re.compile(r"\?[^?]+\?|\b(и|а также|а ещё|плюс) (посчитай|найди|скажи|сравни|объясни|напиши|сделай|"
                      r"узнай|проверь|пришли|отправь|сохрани|создай|составь|переведи)", re.I)
REVISE = ("[проверка ответа] В ответе есть недочёты: {problems}\n"
          "Доделай недостающее (используй инструменты, если нужны данные) и дай ПОЛНЫЙ итоговый ответ на все части "
          "вопроса заново — владелец увидит только его.")
NO_DEDUP = {"screenshot", "get_datetime", "list_processes", "screen_size", "get_clipboard", "click", "press_keys",
            "scroll", "type_text"}

_TEMPLATE = None


def _system_template() -> Template:
    global _TEMPLATE
    if _TEMPLATE is None:
        p = config.PROMPTS_DIR / "system.md"
        _TEMPLATE = Template(p.read_text(encoding="utf-8") if p.exists() else
                             "Ты — $agent_name, ИИ-агент владельца $owner. Сейчас $now. Действуй через инструменты.")
    return _TEMPLATE


def reload_prompt():
    global _TEMPLATE
    _TEMPLATE = None


def estimate_tokens(messages: list[dict]) -> int:
    return sum(len(m.get("content") or "") + len(json.dumps(m.get("tool_calls") or "", ensure_ascii=False))
               for m in messages) // 3 + 4 * len(messages)


class Agent:
    def __init__(self, chat_fn: Callable | None = None, rag: bool | None = None):
        self.chat_fn = chat_fn or llm.chat
        self.rag = vectors.available() if rag is None else rag
        if not self.rag:
            log.warning(f"Память по смыслу выключена: {vectors._disabled_reason or '?'} (ollama pull {vectors.EMBED_MODEL})")

    # ---------------- память по смыслу ----------------
    def recall_block(self, text: str) -> str:
        """Релевантные фрагменты из документов, заметок и прошлых разговоров — для системного промпта."""
        if not self.rag or len(text.strip()) < 8:
            return ""
        try:
            hits = vectors.search(text, k=4, min_score=0.5, exclude_newer_than=time.time() - 3600)
        except Exception:
            log.exception("RAG: поиск не удался")
            return ""
        out = []
        for h in hits:
            when = datetime.datetime.fromtimestamp(h["ts"]).strftime("%d.%m.%Y")
            label = {"docs": f"документ {Path(h['source']).name}", "dialog": f"разговор {when}",
                     "notes": f"заметка {when}"}.get(h["coll"], h["coll"])
            out.append(f"[{label}] {h['text'][:900]}")
        return "\n\n".join(out)

    # ---------------- обучение на ошибках ----------------
    LESSONS_MD = config.WORKSPACE / "lessons.md"
    _NOISE = re.compile(r"timeout|таймаут|не ответил|сеть|connection|HTTP 5\d\d|недоступн|не открылся|блокирует ботов|"
                        r"проверка на бота|отклонил", re.I)

    def lessons_block(self, text: str) -> str:
        if not self.rag or len(text.strip()) < 6:
            return ""
        try:
            hits = vectors.search(text, ("lessons",), k=3, min_score=0.5)
        except Exception:
            log.exception("Уроки: поиск не удался")
            return ""
        # в базе урок хранится вместе с примером задачи (для поиска), агенту показываем только сам урок
        return "\n".join(f"- {h['text'].split(chr(10) + '(пример задачи:')[0]}" for h in hits)

    def learn(self, text: str, trace: list[tuple[str, str, str]], answer: str):
        """После задачи, где были ошибки, но всё получилось, — сформулировать урок и сохранить (в фоне)."""
        errors = [t for t in trace if t[2].startswith("[ERROR]") and not self._NOISE.search(t[2])]
        if not self.rag or not errors:
            return
        steps = "\n".join(f"{i}. {n}({a}) -> {o}" for i, (n, a, o) in enumerate(trace, 1))
        prompt = (
            "Ты разбираешь работу ИИ-агента, чтобы он не повторял ошибок.\n"
            f"Задача владельца: {text[:500]}\nХод выполнения (инструмент(аргументы) -> результат):\n{steps[:3500]}\n"
            f"Итоговый ответ: {answer[:400]}\n\n"
            "Была ли ошибка, которой можно было избежать, если бы агент сразу действовал иначе? Если да — напиши ОДИН "
            "урок одной строкой (до 200 символов) в виде правила: «Когда <ситуация> — <как сделать сразу правильно>». "
            "Урок должен быть общим и пригодиться в похожих задачах; без одноразовых данных (конкретных чисел, дат). "
            "Если ошибка случайная (сеть, сайт недоступен) или урока нет — ответь ровно: NONE")

        def job():
            try:
                res = self.chat_fn([{"role": "user", "content": prompt}], None, think=False, num_predict=200,
                                   temperature=0.2)
                lesson = (res.get("content") or "").strip().strip('"«»').splitlines()[0].strip() if res else ""
                if not lesson or lesson.upper().startswith("NONE") or len(lesson) < 20:
                    log.info("Урок: нечего выносить")
                    return
                lesson = lesson[:300]
                if vectors.search(lesson, ("lessons",), k=1, min_score=0.85):
                    log.info(f"Урок уже есть похожий: {lesson}")
                    return
                # пример задачи рядом с уроком — чтобы похожий запрос находил урок по смыслу
                vectors.add("lessons", [f"{lesson}\n(пример задачи: {text[:200]})"],
                            source=",".join(sorted({n for n, _, _ in errors})))
                with open(self.LESSONS_MD, "a", encoding="utf-8") as f:
                    f.write(f"- {datetime.datetime.now():%Y-%m-%d %H:%M} — {lesson}\n")
                log.info(f"Новый урок: {lesson}")
            except Exception:
                log.exception("Не удалось вынести урок")
        threading.Thread(target=job, daemon=True, name="learn").start()

    def remember_turn(self, sess: Session, text: str, answer: str):
        """Сохраняет пару вопрос-ответ в память по смыслу (в фоне)."""
        if not self.rag or len(text.strip()) < 12 or not answer or answer.startswith("Остановился после"):
            return
        now = datetime.datetime.now()
        doc = f"{now:%d.%m.%Y} владелец: {text[:600]}\nагент: {answer[:1200]}"

        def job():
            try:
                vectors.add("dialog", [doc], source=str(sess.chat_id), chat=sess.chat_id)
            except Exception:
                log.exception("RAG: не удалось сохранить разговор")
        threading.Thread(target=job, daemon=True).start()

    # ---------------- выбор инструментов и скиллов ----------------
    def route(self, sess: Session, text: str):
        low = " " + text.lower()
        for g, words in ROUTES.items():
            if any(re.search(r"(?<!\w)" + re.escape(w), low) for w in words):
                sess.touch_group(g)
        for name in skills.match(text):
            sess.touch_skill(name)
            for g in skills.SKILLS[name].groups:
                sess.touch_group(g)

    def active_groups(self, sess: Session) -> set[str]:
        groups = {"core"} | set(sess.groups)
        for name in sess.skills:
            s = skills.SKILLS.get(name)
            if s:
                groups |= set(s.groups)
        return groups

    # ---------------- системный промпт ----------------
    # Ollama переиспользует уже посчитанное начало промпта (KV-кэш), если оно не изменилось.
    # Поэтому системный промпт — только то, что меняется редко (дата, правила, группы, память, резюме),
    # а всё «живое» (время, скиллы, найденное по смыслу) — в блоке [контекст] у текущего сообщения.
    # На AMD пересчёт 4000 токенов ~10 с, из кэша ~0.3 с.
    DAYS = ["понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье"]

    def system_prompt(self, sess: Session, groups: set[str]) -> str:
        today = datetime.date.today()
        parts = [_system_template().safe_substitute(
            agent_name=config.AGENT_NAME, owner=config.OWNER,
            today=f"{today:%Y-%m-%d}, {self.DAYS[today.weekday()]}", now=f"{today:%Y-%m-%d}",
            os=f"{platform.system()} {platform.release()}", workspace=str(config.WORKSPACE))]

        other = [f"{g} — {d}" for g, d in tools.GROUPS.items() if g not in groups and g != "core"]
        parts.append("# Инструменты\nПодключены группы: " + ", ".join(sorted(groups)) + "." +
                     (" Можно подключить через enable_tools: " + "; ".join(other) + "." if other else ""))

        cat = skills.catalog()
        if cat:
            parts.append("# Скиллы (инструкции для типовых задач, загрузка — use_skill)\n" + cat)
        mem = memory.for_prompt("")          # без сортировки под запрос — чтобы текст был стабильным
        if mem:
            parts.append(f"# Что ты знаешь о {config.OWNER} (память)\n{mem}")
        if sess.summary:
            parts.append(f"# Краткое содержание ранней части диалога\n{sess.summary}")
        return "\n\n".join(parts)

    def context_block(self, sess: Session, recalled: str, lessons: str = "", plan: str = "") -> str:
        """Меняющийся контекст текущего запроса — добавляется к сообщению владельца (в историю не сохраняется)."""
        now = datetime.datetime.now()
        parts = [f"Сейчас {now:%H:%M}, {self.DAYS[now.weekday()]} {now:%d.%m.%Y}."]
        if plan:
            parts.append("## План этой задачи — выполни ВСЕ пункты и ответь на ВСЕ части вопроса\n" + plan)
        if lessons:
            parts.append("## Уроки из твоих прошлых ошибок — учти их\n" + lessons)
        for name in sess.skills:
            s = skills.SKILLS.get(name)
            if s:
                parts.append(f"## Скилл {s.name} — следуй этой инструкции\n{s.body}")
        if recalled:
            parts.append("## Найдено в базе знаний и прошлых разговорах (используй, если относится к делу; "
                         "подробнее — search_knowledge)\n" + recalled)
        return "[контекст — служебная информация, не слова владельца]\n" + "\n\n".join(parts) + \
               "\n[/контекст]\n\n"

    def prewarm(self, sess: Session):
        """Загружает модель и заранее считает в кэш системный промпт + историю чата —
        тогда первый запрос после запуска идёт так же быстро, как следующие."""
        t0 = time.time()
        try:
            groups = self.active_groups(sess)
            llm.set_known_tools(tools.REGISTRY.keys())
            msgs = ([{"role": "system", "content": self.system_prompt(sess, groups)}] + sess.messages
                    + [{"role": "user", "content": "ok"}])
            res = self.chat_fn(msgs, tools.schemas(groups), think=False, num_predict=1)
            st = res.get("stats") or {}
            log.info(f"Модель прогрета, в кэше {st.get('prompt_new', '?')} токенов истории chat={sess.chat_id} "
                     f"({time.time() - t0:.1f}с)")
        except Exception:
            log.exception("Прогрев модели не удался")

    # ---------------- план и проверка (только для сложных задач) ----------------
    def make_plan(self, text: str, groups: set[str]) -> str:
        names = ", ".join(t.name for t in tools.REGISTRY.values() if t.group in groups)
        prompt = (f"Задача владельца: {text[:1500]}\n\nДоступные инструменты: {names}\n\n"
                  "Составь короткий план выполнения: 2–5 пунктов, каждый — что сделать и каким инструментом. "
                  "Обязательно отдельные пункты для КАЖДОЙ части вопроса (если их несколько). Последний пункт — "
                  "итоговый ответ на все части. Только нумерованный список, без вступлений.")
        t0 = time.time()
        try:
            res = self.chat_fn([{"role": "user", "content": prompt}], None, think=False, num_predict=300,
                               temperature=0.2)
            plan = "\n".join(l.strip() for l in (res.get("content") or "").splitlines()
                             if re.match(r"^\s*\d+[.)]", l))[:900]
        except Exception:
            log.exception("План не составлен")
            return ""
        log.info(f"    план ({time.time() - t0:.1f}с): {short(plan, 500)}")
        return plan

    def verify(self, text: str, plan: str, trace: list[tuple[str, str, str]], answer: str) -> str:
        """Пустая строка — всё в порядке; иначе — что упущено или не подтверждено."""
        facts = "\n".join(f"- {n}: {o}" for n, _, o in trace[-8:]) or "- инструменты не вызывались"
        prompt = (f"Вопрос владельца: {text[:1200]}\n\nПлан:\n{plan}\n\nЧто вернули инструменты:\n{facts}\n\n"
                  f"Ответ агента:\n{answer[:2500]}\n\n"
                  "Проверь строго:\n1) Ответ покрывает ВСЕ части вопроса и все пункты плана?\n"
                  "2) Числа и факты в ответе подтверждены результатами инструментов (или это общеизвестные "
                  "знания/рассуждения)?\nЕсли всё в порядке — ответь ровно: OK\n"
                  "Иначе — одной-двумя строками перечисли, что упущено или не подтверждено.")
        t0 = time.time()
        try:
            res = self.chat_fn([{"role": "user", "content": prompt}], None, think=False, num_predict=200,
                               temperature=0.0)
            verdict = (res.get("content") or "").strip()
        except Exception:
            log.exception("Проверка ответа не удалась")
            return ""
        ok = not verdict or re.match(r"^\W*(OK|ОК|ок|ok)\b", verdict, re.I)
        log.info(f"    проверка ({time.time() - t0:.1f}с): {'OK' if ok else short(verdict, 300)}")
        return "" if ok else verdict[:500]

    # ---------------- главный цикл ----------------
    def run(self, sess: Session, text: str, images: list[str] | None = None,
            on_step: Callable[[str, dict, str], None] | None = None,
            on_files: Callable[[], None] | None = None,
            on_stream: Callable[[str, str], None] | None = None) -> str:
        """Обрабатывает один запрос пользователя. Меняет sess.messages, возвращает итоговый ответ.
        on_stream(событие, текст): "delta" — текст ответа по мере генерации; "reset" — показанный черновик
        отменяется (модель вместо ответа вызвала инструмент или получила толчок)."""
        start = len(sess.messages)
        security.reset_turn()           # метка «читал чужое» — заново для каждой задачи
        sess.decay()
        self.route(sess, text)
        user = {"role": "user", "content": text}
        if images:
            user["images"] = images
        sess.messages.append(user)

        seen: set = set()
        tool_used, nudged, errors_in_row, answer = False, False, 0, ""
        extra: list[dict] = []          # временные сообщения (толчок), в историю не попадают
        complex_task = bool(COMPLEX_RE.search(text) or MULTI_RE.search(text)) or len(text) > 300
        t_start = time.time()
        log.info(f">>> chat={sess.chat_id} ЗАПРОС: {short(text, 800)}"
                 + (f" [+{len(images)} изобр.]" if images else ""))
        recalled = self.recall_block(text)
        log.info(f"    группы={sorted(self.active_groups(sess))} скиллы={list(sess.skills)} "
                 f"сложная={complex_task} память_по_смыслу={'да' if recalled else 'нет'}")
        # текущее сообщение с блоком контекста — считается один раз на запрос, чтобы шаги внутри шли из кэша
        lessons = self.lessons_block(text)
        if lessons:
            log.info(f"    уроки: {short(lessons, 300)}")
        plan, revised = (self.make_plan(text, self.active_groups(sess)) if complex_task else ""), False
        user_ctx = dict(user, content=self.context_block(sess, recalled, lessons, plan) + text)
        trace: list[tuple[str, str, str]] = []
        try:
            for step in range(config.MAX_STEPS):
                groups = self.active_groups(sess)
                tool_schemas = tools.schemas(groups)
                llm.set_known_tools(tools.REGISTRY.keys())
                msgs = ([{"role": "system", "content": self.system_prompt(sess, groups)}]
                        + sess.messages[:start] + [user_ctx] + sess.messages[start + 1:] + extra)
                think = (config.THINK in ("1", "true", "on") or
                         (config.THINK == "auto" and ((complex_task and step == 0) or errors_in_row >= 2)))
                t_llm = time.time()
                if on_stream:
                    res = self.chat_fn(msgs, tool_schemas, think=think,
                                       on_token=lambda t: on_stream("delta", t))
                else:
                    res = self.chat_fn(msgs, tool_schemas, think=think)
                content = (res.get("content") or "").strip()
                calls = self._dedup(res.get("tool_calls") or [])
                if on_stream and (calls or (not tool_used and not nudged and FAKE_RE.search(content or ""))):
                    on_stream("reset", "")        # это был не окончательный ответ — черновик убрать
                st = res.get("stats") or {}
                log.info(f"    шаг {step + 1}: модель {time.time() - t_llm:.1f}с think={think} "
                         f"инструментов={len(tool_schemas)} контекст~{estimate_tokens(msgs)}ток "
                         f"[пересчитано {st.get('prompt_new', '?')} ток за {st.get('prompt_s', 0):.1f}с, "
                         f"сгенерировано {st.get('gen_tokens', '?')} за {st.get('gen_s', 0):.1f}с"
                         + (f", загрузка {st['load_s']:.1f}с" if st.get('load_s', 0) > 1 else "") + "] "
                         f"-> {'вызовы: ' + ', '.join(c.get('function', {}).get('name', '?') for c in calls) if calls else 'ответ'}")
                if res.get("thinking"):
                    log.debug(f"    размышление: {short(res['thinking'], 2000)}")

                if not calls:
                    if not tool_used and not nudged and content and FAKE_RE.search(content):
                        log.warning(f"    модель описала действие без вызова — толкаю: {short(content, 200)}")
                        nudged = content
                        extra = [{"role": "assistant", "content": content}, {"role": "user", "content": NUDGE}]
                        continue
                    if not content and isinstance(nudged, str):
                        content = nudged        # толчок не помог — лучше исходный ответ, чем пустота
                    if plan and not revised and content and step < config.MAX_STEPS - 3:
                        problems = self.verify(text, plan, trace, content)
                        if problems:
                            revised = True
                            if on_stream:
                                on_stream("reset", "")
                            extra = [{"role": "assistant", "content": content},
                                     {"role": "user", "content": REVISE.format(problems=problems)}]
                            continue
                    answer = content or "Модель вернула пустой ответ. Переформулируй запрос."
                    sess.messages.append({"role": "assistant", "content": answer})
                    break

                extra = []
                sess.messages.append({"role": "assistant", "content": content, "tool_calls": calls})
                for c in calls:
                    fn = c.get("function", {})
                    name = fn.get("name", "")
                    args = self._args(fn.get("arguments"))
                    sig = (name, json.dumps(args, sort_keys=True, ensure_ascii=False, default=str))
                    if name not in NO_DEDUP and sig in seen:
                        out = ("[ERROR] Этот вызов с теми же аргументами уже был в этом запросе — результат выше. "
                               "Используй его или смени подход.")
                    else:
                        seen.add(sig)
                        t_tool = time.time()
                        out = tools.execute(name, args)
                        tool_used = True
                        trace.append((name, short(args, 200), short(out, 250)))
                        # [ERROR] инструмента — штатная ситуация (агент сам её обработает), поэтому INFO, а не в errors.log;
                        # настоящие падения инструментов пишет tools.execute с traceback
                        log.info(f"    инструмент {name}({short(args, 400)}) {time.time() - t_tool:.1f}с -> {short(out, 400)}")
                        t = tools.REGISTRY.get(name)
                        if t and t.group != "core":
                            sess.touch_group(t.group)   # группа «прилипает» на следующие запросы
                    errors_in_row = errors_in_row + 1 if out.startswith("[ERROR]") else 0
                    sess.messages.append({"role": "tool", "tool_name": name, "content": out})
                    if on_step:
                        try:
                            on_step(name, args, out)
                        except Exception:
                            pass
                    if on_files:
                        on_files()

                last = sess.messages[-1]
                imgs = context.drain_images()
                if imgs:
                    sess.messages.append({"role": "user", "content": "[система] Изображение от инструмента:",
                                          "images": imgs[-1:]})
                if errors_in_row >= 3:
                    last["content"] += ("\n[подсказка] Уже 3 ошибки подряд. Остановись: подумай, в чём причина. "
                                        "Смени подход или объясни владельцу, что мешает, и что нужно от него.")
                left = config.MAX_STEPS - step - 1
                if left == 2:
                    last["content"] += "\n[подсказка] Осталось 2 шага. Заверши задачу или дай итог того, что успел."
            else:
                log.warning(f"    достигнут лимит шагов ({config.MAX_STEPS})")
                answer = (f"Остановился после {config.MAX_STEPS} шагов. Что сделано — видно выше; "
                          "напиши «продолжай», чтобы я доделал.")
                sess.messages.append({"role": "assistant", "content": answer})
        except Exception:
            log.exception(f"<<< chat={sess.chat_id} ОШИБКА запроса через {time.time() - t_start:.1f}с: {short(text, 300)}")
            del sess.messages[start:]       # «битый» запрос не оставляем в истории
            raise

        notice = security.turn_notice()
        if notice:
            answer += notice
            if sess.messages and sess.messages[-1].get("role") == "assistant":
                sess.messages[-1]["content"] = answer
        log.info(f"<<< chat={sess.chat_id} ОТВЕТ за {time.time() - t_start:.1f}с: {short(answer, 800)}")
        self._shrink(sess.messages[start:])
        self.remember_turn(sess, text, answer)
        if trace and not answer.startswith(("Остановился после", "Модель вернула пустой")) \
                and not trace[-1][2].startswith("[ERROR]"):
            self.learn(text, trace, answer)
        llm.memory_guard()
        return answer

    # ---------------- служебное ----------------
    @staticmethod
    def _args(a) -> dict:
        if isinstance(a, dict):
            return a
        if isinstance(a, str):
            try:
                v = json.loads(a)
                return v if isinstance(v, dict) else {}
            except ValueError:
                return {}
        return {}

    @staticmethod
    def _dedup(calls: list[dict]) -> list[dict]:
        seen, out = set(), []
        for c in calls:
            fn = c.get("function", {})
            key = (fn.get("name"), json.dumps(fn.get("arguments", {}), sort_keys=True, ensure_ascii=False, default=str))
            if key not in seen:
                seen.add(key)
                out.append(c)
        return out[:5]

    @staticmethod
    def _shrink(msgs: list[dict]):
        """Экономия контекста для следующих запросов: длинные ответы инструментов укорачиваем, картинки убираем."""
        for m in msgs:
            if m.get("role") == "tool" and len(m.get("content", "")) > config.TOOL_RESULT_KEEP:
                m["content"] = m["content"][:config.TOOL_RESULT_KEEP] + "\n...[обрезано]"
            if m.pop("images", None):
                m["content"] = (m.get("content") or "") + " [было приложено изображение]"

    # ---------------- сжатие истории ----------------
    def compact(self, sess: Session, keep_last: int | None = None, force: bool = False):
        """Если история не влезает в бюджет — старую часть сжимаем в резюме моделью."""
        keep_last = config.HISTORY_KEEP_LAST if keep_last is None else keep_last
        if not force and (estimate_tokens(sess.messages) <= config.HISTORY_BUDGET
                          and len(sess.messages) <= config.HISTORY_MAX_MESSAGES):
            return
        cut = max(0, len(sess.messages) - keep_last)
        while cut < len(sess.messages) and sess.messages[cut].get("role") != "user":
            cut += 1
        old, rest = sess.messages[:cut], sess.messages[cut:]
        if not old:
            return
        lines = []
        for m in old:
            role = m.get("role")
            c = (m.get("content") or "").strip()
            if role == "tool":
                lines.append(f"[{m.get('tool_name')}] {c[:300]}")
            elif m.get("tool_calls"):
                names = ", ".join(tc.get("function", {}).get("name", "") for tc in m["tool_calls"])
                lines.append(f"ассистент вызвал: {names}" + (f" — {c[:200]}" if c else ""))
            elif c:
                lines.append(f"{'владелец' if role == 'user' else 'ассистент'}: {c[:800]}")
        transcript = "\n".join(lines)[-12000:]
        prompt = ("Сожми диалог в краткое резюме (до 12 пунктов) на русском. Сохрани: факты о владельце, принятые "
                  "решения, результаты (пути файлов, ссылки, числа), незавершённые задачи. Без воды.\n\n"
                  + (f"Предыдущее резюме:\n{sess.summary}\n\n" if sess.summary else "") + f"Диалог:\n{transcript}")
        try:
            res = self.chat_fn([{"role": "user", "content": prompt}], None, think=False, num_predict=700)
            summary = (res.get("content") or "").strip()
            log.info(f"История chat={sess.chat_id} сжата: {len(old)} сообщений -> резюме {len(summary)} симв.")
        except Exception:
            log.exception("Не удалось сжать историю")
            summary = ""
        sess.summary = summary[:3000] if summary else sess.summary
        sess.messages[:] = rest
