# БРЕЙН — локальный ИИ-агент (Ollama + gemma4:12b)

## Установка
1. Поставь [Ollama](https://ollama.com) и скачай модели: `ollama pull gemma4:12b` и `ollama pull bge-m3`.
2. `pip install -r requirements.txt`
3. Скопируй `.env.example` в `.env`, впиши `TG_TOKEN` (от @BotFather) и `TG_ALLOWED_IDS`
   (свой ID пришлёт бот на команду `/id`).
4. Браузер по умолчанию — установленный Edge. Если в `.env` указан `BROWSER_CHANNEL=` (пусто),
   один раз выполни `python -m playwright install chromium`.

Запуск:
- **`run_bot.bat`** (или `python run_bot.py`) — Telegram-бот со сторожем: сам перезапускается при падении
  или зависании, поднимает Ollama, присылает в Telegram причину. Рекомендуемый способ.
- `python tg_bot.py` — бот без сторожа
- `python agent.py` — консоль
- `python tests/run_evals.py` — тесты агента (`--fast` без интернета/браузера, `--only id1,id2`);
  отчёт в `workspace/evals/`, показывает, что стало хуже с прошлого прогона. Свои кейсы — в `tests/cases.py`.

Команды бота: /status /logs /lessons /tasks /skills /tools /memory /reset /think /auto /reload

## Что умеет
- **Голос**: присылай голосовые в Telegram — gemma4 сама расшифрует (нужен `pip install av`).
- **Документы**: присланные PDF/Word/Excel/txt сохраняются в `workspace/inbox` и попадают в базу знаний.
- **Память по смыслу**: агент помнит прошлые разговоры и документы и сам подтягивает нужное
  (эмбеддинги `bge-m3`, база `workspace/vectors_bge-m3.db`). «Добавь в базу знаний папку D:\Docs».
- **Расписание**: «каждый день в 9:00 присылай курс лари», «по понедельникам отчёт CRM», «напомни через 20 минут…».
  Список — `/tasks`.
- **Браузер** (Playwright + Edge): сайты на JavaScript, клики, поиск по сайту, прокрутка. Профиль с cookies —
  `workspace/browser_profile`. Проверки «я не робот» агент не обходит: открывает видимое окно, проходишь ты.
- **Учится на ошибках**: если задача получилась не с первого раза, агент записывает урок в `workspace/lessons.md`
  и в похожих задачах применяет его сразу. Список — `/lessons`, файл можно править руками.

## Структура
```
core/            ядро
  agent.py       цикл «модель → инструменты → модель», авто-подключение групп и скиллов, сжатие истории
  llm.py         клиент Ollama, распознавание вызовов инструментов, написанных текстом
  tools.py       реестр инструментов (@tool), схемы из docstring, подтверждения, [OK]/[ERROR]
  skills.py      загрузка скиллов skills/*/SKILL.md
  builtin.py     базовые инструменты: файлы, PowerShell, run_python, память, напоминания, use_skill, save_skill
  memory.py      долговременная память и история
  vectors.py     память по смыслу (RAG): bge-m3 + SQLite + numpy
  docs.py        чтение PDF / DOCX / XLSX / HTML / текста
  audio.py       голос → WAV → расшифровка gemma4
  scheduler.py   напоминания и задачи по расписанию (workspace/tasks.json)
  config.py      настройки из .env
tools/           инструменты по группам: web, dev, pc (+gui), sales (biz, crm, mail)
skills/          скиллы-инструкции (подгружаются в промпт под задачу)
prompts/system.md  системный промпт ($owner, $now и т.д. подставляются сами)
workspace/       данные агента: память, история, CRM, отчёты, скриншоты
```

## Как добавить скилл
Создай `skills/<имя>/SKILL.md`:
```
---
name: my-skill
description: Когда применять (одна строка).
groups: web            # группы инструментов: web, dev, pc, sales
triggers: слово1, слово2   # начала слов в запросе — скилл включится сам
---
Пошаговая инструкция: какие инструменты, в каком порядке, на что смотреть.
```
Потом `/reload` в боте. Агент и сам умеет сохранять скиллы (`save_skill`): скажи ему «запомни, как это делать».

## Как добавить инструмент
Файл `tools/<имя>.py`:
```python
from core.tools import toolset, ToolError
tool = toolset("web")

@tool
def my_tool(query: str, limit: int = 5) -> str:
    """Описание для модели.

    Args:
        query: что искать
        limit: сколько
    """
    return "результат"
```

## Настройки .env
`OLLAMA_MODEL` (gemma4:12b), `NUM_CTX`, `NUM_PREDICT`, `OLLAMA_THINK` (0 / 1 / auto — размышлять только на сложных задачах),
`MAX_STEPS`, `AUTO_APPROVE`, `ALWAYS_CONFIRM` (через запятую; по умолчанию delete_file,power,kill_process,send_email),
`OWNER_NAME`, `AGENT_NAME`, `TEMPERATURE`, `EMBED_MODEL` (bge-m3),
`LLM_RAM_LIMIT_GB` (13.5 — перезагрузить модель, если её процесс разросся в RAM; 0 — выкл).

## Железо (RX 6800 XT 16 ГБ, 16 ГБ RAM)
Ollama (переменные пользователя Windows): `OLLAMA_NUM_PARALLEL=2` — голос и фоновые задачи во втором слоте не
сбивают кэш диалога; `OLLAMA_FLASH_ATTENTION=0` + `OLLAMA_KV_CACHE_TYPE=f16` — на Vulkan/RDNA2 flash attention
вдвое медленнее (промпт 364 → 685 ток/с, генерация 37 → 47 ток/с). Поэтому `NUM_CTX=16384`: 32k × 2 слота без
flash attention вместе с bge-m3 в 16 ГБ не помещаются. ROCm 7.1 из комплекта Ollama не видит RX 6800 XT (RDNA2),
так что бэкенд — Vulkan.
Память: процесс модели резервирует 17–22 ГБ (плато, не утечка; реально в RAM ~9 ГБ). Сторож перезагружает модель,
только если до лимита Windows (RAM + подкачка) остаётся меньше `LLM_COMMIT_MIN_GB` (3 ГБ).
Ответы печатаются потоком (`STREAM_ANSWERS=0` — выключить). Сложные задачи: агент составляет план и проверяет ответ.
gemma4:12b + bge-m3 при NUM_CTX=32768 занимают ~10 ГБ видеопамяти — запас есть.
На AMD Ollama дополнительно держит копию модели в оперативке (~8–10 ГБ) и со временем она растёт —
поэтому включён сторож `LLM_RAM_LIMIT_GB`. Если Windows пишет «файл подкачки слишком мал» —
увеличь файл подкачки до 16–24 ГБ (Параметры системы → Дополнительно → Быстродействие → Виртуальная память).

Старая версия кода — в `_backup_old/`.
