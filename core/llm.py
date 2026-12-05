"""Клиент Ollama + «страховка» для маленьких моделей: если модель написала вызов инструмента текстом,
а не через tool_calls, мы его распознаём и всё равно выполняем."""
from __future__ import annotations

import ast
import json
import os
import re
import shutil
import subprocess
import time

import requests

from . import config
from .log import log, short


class OllamaDown(RuntimeError):
    """Ollama не запущена, недоступна или модели нет."""


_session = requests.Session()
_think_supported: bool | None = None
model = config.MODEL


def alive() -> bool:
    try:
        return _session.get(f"{config.OLLAMA_URL}/api/tags", timeout=3).status_code == 200
    except Exception:
        return False


def ensure_running(wait: int = 25) -> bool:
    """Проверяет Ollama; если адрес локальный и она не запущена — запускает `ollama serve`."""
    if alive():
        return True
    local = any(h in config.OLLAMA_URL for h in ("localhost", "127.0.0.1"))
    if local and shutil.which("ollama"):
        log.warning("Ollama не запущена, запускаю `ollama serve`...")
        kw = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
        if os.name == "nt":
            kw["creationflags"] = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            kw["start_new_session"] = True
        try:
            subprocess.Popen(["ollama", "serve"], **kw)
        except Exception as e:
            log.error(f"Не удалось запустить ollama: {e}")
        for _ in range(wait * 2):
            time.sleep(0.5)
            if alive():
                return True
    log.error(f"Ollama недоступна ({config.OLLAMA_URL}).")
    return False


def installed_models() -> list[str]:
    try:
        return [m["name"] for m in _session.get(f"{config.OLLAMA_URL}/api/tags", timeout=5).json().get("models", [])]
    except Exception:
        return []


def pick_model() -> str:
    global model
    names = installed_models()
    want = config.MODEL
    if names and want not in names and f"{want}:latest" not in names:
        log.error(f"Модели '{want}' нет в Ollama. Установлено: {', '.join(names)}. Выполни: ollama pull {want}")
    model = want
    return model


def unload(name: str | None = None):
    """Выгружает модель из памяти Ollama (следующий запрос загрузит её заново, ~10 с)."""
    try:
        _session.post(f"{config.OLLAMA_URL}/api/generate", json={"model": name or model, "keep_alive": 0}, timeout=60)
    except Exception:
        pass


def runner_ram_gb() -> float:
    """Сколько оперативной памяти (private) занимают процессы моделей Ollama."""
    try:
        import psutil
    except ImportError:
        return 0.0
    total = 0
    for p in psutil.process_iter(["name"]):
        n = (p.info.get("name") or "").lower()
        if "llama-server" in n or "ollama_llama_server" in n or n.startswith("ollama-runner"):
            try:
                mi = p.memory_info()
                total += getattr(mi, "private", 0) or mi.rss
            except Exception:
                pass
    return total / 2**30


def commit_gb() -> tuple[float, float]:
    """(занято, лимит) выделенной памяти Windows в ГБ: RAM + файл подкачки. Не Windows — (0, 0)."""
    if os.name != "nt":
        return 0.0, 0.0
    import ctypes
    from ctypes import wintypes

    class PerfInfo(ctypes.Structure):
        _fields_ = [("cb", wintypes.DWORD), ("CommitTotal", ctypes.c_size_t), ("CommitLimit", ctypes.c_size_t),
                    ("CommitPeak", ctypes.c_size_t), ("PhysicalTotal", ctypes.c_size_t),
                    ("PhysicalAvailable", ctypes.c_size_t), ("SystemCache", ctypes.c_size_t),
                    ("KernelTotal", ctypes.c_size_t), ("KernelPaged", ctypes.c_size_t),
                    ("KernelNonpaged", ctypes.c_size_t), ("PageSize", ctypes.c_size_t),
                    ("HandleCount", wintypes.DWORD), ("ProcessCount", wintypes.DWORD),
                    ("ThreadCount", wintypes.DWORD)]
    pi = PerfInfo()
    pi.cb = ctypes.sizeof(pi)
    if not ctypes.windll.psapi.GetPerformanceInfo(ctypes.byref(pi), pi.cb):
        return 0.0, 0.0
    return pi.CommitTotal * pi.PageSize / 2**30, pi.CommitLimit * pi.PageSize / 2**30


def memory_guard():
    """Перезагружает модель между запросами, только если Windows почти исчерпала лимит выделения памяти
    (иначе следующий запрос упадёт в bad_alloc). Размер процесса сам по себе не опасен — он выходит на плато."""
    used, limit = commit_gb()
    if limit and config.LLM_COMMIT_MIN_GB and limit - used < config.LLM_COMMIT_MIN_GB:
        log.warning(f"Память Windows почти кончилась: занято {used:.1f} из {limit:.1f} ГБ — перезагружаю модель")
        unload(model)
        return
    if config.LLM_RAM_LIMIT_GB:
        r = runner_ram_gb()
        if r > config.LLM_RAM_LIMIT_GB:
            log.warning(f"Модели в RAM {r:.1f} ГБ > {config.LLM_RAM_LIMIT_GB} ГБ — перезагружаю модель")
            unload(model)


def capabilities() -> list[str]:
    try:
        r = _session.post(f"{config.OLLAMA_URL}/api/show", json={"model": model}, timeout=15)
        return r.json().get("capabilities", []) if r.status_code == 200 else []
    except Exception:
        return []


def _read_stream(r, on_token) -> dict:
    """Собирает потоковый ответ Ollama в тот же вид, что и обычный: {message: {...}, статистика...}."""
    content, thinking, calls, last = [], [], [], {}
    with r:
        for line in r.iter_lines():
            if not line:
                continue
            chunk = json.loads(line)
            if chunk.get("error"):
                raise RuntimeError(f"Ollama: {chunk['error']}")
            m = chunk.get("message") or {}
            if m.get("thinking"):
                thinking.append(m["thinking"])
            if m.get("tool_calls"):
                calls.extend(m["tool_calls"])
            if m.get("content"):
                content.append(m["content"])
                try:
                    on_token("".join(content))
                except Exception:
                    log.exception("Ошибка в обработчике потока")
            if chunk.get("done"):
                last = chunk
    last["message"] = {"content": "".join(content), "thinking": "".join(thinking), "tool_calls": calls}
    return last


def chat(messages: list[dict], tools: list[dict] | None = None, think: bool = False,
         num_predict: int | None = None, temperature: float | None = None, on_token=None) -> dict:
    """Один запрос к /api/chat. Возвращает {content, tool_calls, thinking, stats}.
    on_token(текст_целиком) — если задан, ответ идёт потоком и функция вызывается по мере генерации."""
    global _think_supported
    stream = on_token is not None
    payload = {
        "model": model,
        "messages": messages,
        "stream": stream,
        "keep_alive": config.KEEP_ALIVE,
        "options": {
            "num_ctx": config.NUM_CTX,
            "num_predict": num_predict or config.NUM_PREDICT,
            "temperature": config.TEMPERATURE if temperature is None else temperature,
            "top_p": 0.95,
            "top_k": 64,
        },
    }
    if _think_supported is not False:
        payload["think"] = bool(think)
    if tools:
        payload["tools"] = tools
    url = f"{config.OLLAMA_URL}/api/chat"

    def post():
        return _session.post(url, json=payload, timeout=config.REQUEST_TIMEOUT, stream=stream)
    try:
        r = post()
        if r.status_code == 400 and "think" in r.text.lower():
            _think_supported = False
            payload.pop("think", None)
            r = post()
        for attempt in range(2):        # сбой раннера (нехватка памяти и т.п.) — Ollama перезапускает его, повторяем
            if r.status_code != 500:
                break
            log.warning(f"Ollama HTTP 500, повтор {attempt + 1}: {r.text[:300]}")
            if "alloc" in r.text.lower() or "memory" in r.text.lower():
                unload(model)       # нехватка памяти — чистая перезагрузка модели
            time.sleep(3)
            payload["think"] = False if _think_supported is not False else payload.get("think")
            if payload["think"] is None:
                payload.pop("think")
            r = post()
        if r.status_code == 200 and stream:
            data = _read_stream(r, on_token)
    except requests.ConnectionError:
        raise OllamaDown(f"Ollama недоступна ({config.OLLAMA_URL}). Запусти её (значок в трее или `ollama serve`).")
    except requests.ReadTimeout:
        raise OllamaDown(f"Модель не ответила за {config.REQUEST_TIMEOUT} с. Возможно, контекст слишком большой "
                         "или модель частично на CPU. Попробуй /reset или уменьши NUM_CTX.")
    if r.status_code == 404:
        raise OllamaDown(f"Модель '{model}' не найдена. Выполни `ollama pull {model}`.")
    if r.status_code != 200:
        raise RuntimeError(f"Ollama HTTP {r.status_code}: {r.text[:300]}")
    if not stream:
        data = r.json()
    msg = (data.get("message") or {})
    content = re.sub(r"(?s)<think>.*?</think>", "", msg.get("content") or "").strip()
    calls = msg.get("tool_calls") or []
    if not calls and content:
        calls, content = extract_text_calls(content)
    # статистика: prompt_eval_count — сколько токенов промпта модель реально пересчитала (остальное взяла из кэша)
    stats = {"prompt_new": data.get("prompt_eval_count") or 0,
             "prompt_s": (data.get("prompt_eval_duration") or 0) / 1e9,
             "gen_tokens": data.get("eval_count") or 0,
             "gen_s": (data.get("eval_duration") or 0) / 1e9,
             "load_s": (data.get("load_duration") or 0) / 1e9}
    return {"content": content, "tool_calls": calls, "thinking": msg.get("thinking") or "", "stats": stats}


# ---------------- распознавание вызовов, написанных текстом ----------------
_known: set[str] = set()


def set_known_tools(names):
    _known.clear()
    _known.update(names)


def _call(name: str, args: dict) -> dict:
    return {"function": {"name": name, "arguments": args if isinstance(args, dict) else {}}}


def _from_json(obj) -> list[dict]:
    if isinstance(obj, list):
        return [c for o in obj for c in _from_json(o)]
    if not isinstance(obj, dict):
        return []
    if "tool_calls" in obj:
        return _from_json(obj["tool_calls"])
    if "function" in obj and isinstance(obj["function"], dict):
        obj = obj["function"]
    name = obj.get("name") or obj.get("tool") or obj.get("tool_name")
    args = obj.get("arguments", obj.get("parameters", obj.get("args", {})))
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except ValueError:
            args = {}
    if name in _known:
        return [_call(name, args)]
    return []


def _from_python(src: str) -> list[dict]:
    """Разбирает `print(default_api.web_search(query="x"))` / `web_search(query="x")`."""
    out = []
    try:
        tree = ast.parse(src.strip())
    except SyntaxError:
        return []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        f = node.func
        name = f.attr if isinstance(f, ast.Attribute) else f.id if isinstance(f, ast.Name) else ""
        if name not in _known:
            continue
        try:
            args = {kw.arg: ast.literal_eval(kw.value) for kw in node.keywords if kw.arg}
        except Exception:
            continue
        out.append(_call(name, args))
    return out


_BLOCK_RE = re.compile(r"```(?:json|tool_code|tool_call|python|py)?\s*\n?(.*?)```", re.S)
_TAG_RE = re.compile(r"<tool_call>\s*(.*?)\s*</tool_call>", re.S)


def extract_text_calls(content: str) -> tuple[list[dict], str]:
    if not _known:
        return [], content
    candidates = _TAG_RE.findall(content) + _BLOCK_RE.findall(content)
    stripped = content.strip()
    if stripped.startswith(("{", "[")):
        candidates.append(stripped)
    for cand in candidates:
        calls = []
        try:
            calls = _from_json(json.loads(cand))
        except ValueError:
            calls = _from_python(cand)
        if calls:
            cleaned = _TAG_RE.sub("", _BLOCK_RE.sub("", content)).strip()
            if cleaned.startswith(("{", "[")):
                cleaned = ""
            return calls, cleaned
    # одиночный вызов без обёртки: web_search(query="...")
    m = re.fullmatch(r"\s*(?:print\()?(?:default_api\.)?(\w+)\((.*)\)\)?\s*", stripped, re.S)
    if m and m.group(1) in _known:
        calls = _from_python(f"{m.group(1)}({m.group(2)})")
        if calls:
            return calls, ""
    return [], content
