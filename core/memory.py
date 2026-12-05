"""Долговременная память (факты о владельце, проектах, предпочтениях) и хранение истории диалогов."""
from __future__ import annotations

import json
import os
import re
import threading

from . import config
from .log import log

_lock = threading.Lock()


# ---------------- факты ----------------
def load() -> dict[str, str]:
    try:
        data = json.loads(config.MEMORY_FILE.read_text(encoding="utf-8"))
        return {str(k): str(v) for k, v in data.items()} if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save(data: dict):
    tmp = config.MEMORY_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, config.MEMORY_FILE)


def put(key: str, value: str) -> bool:
    """Возвращает True, если запись новая."""
    with _lock:
        data = load()
        new = key not in data
        data[key.strip()] = value.strip()
        _save(data)
        return new


def delete(key: str) -> bool:
    with _lock:
        data = load()
        if key not in data:
            # допускаем неточное совпадение ключа
            cand = [k for k in data if k.lower() == key.lower().strip()]
            if not cand:
                return False
            key = cand[0]
        del data[key]
        _save(data)
        return True


def _words(s: str) -> set[str]:
    return {w[:6] for w in re.findall(r"\w{3,}", s.lower())}


def search(query: str) -> dict[str, str]:
    data = load()
    if not query.strip():
        return data
    q = _words(query)
    scored = []
    for k, v in data.items():
        score = len(q & _words(k)) * 2 + len(q & _words(v))
        if query.lower() in (k + " " + v).lower():
            score += 5
        if score:
            scored.append((score, k))
    scored.sort(reverse=True)
    return {k: data[k] for _, k in scored}


def for_prompt(query: str, limit_chars: int = 1800) -> str:
    """Самые релевантные запросу факты + остальные, пока помещаются в лимит."""
    data = load()
    if not data:
        return ""
    ordered = list(search(query).keys()) if query else []
    ordered += [k for k in data if k not in ordered]
    lines, size = [], 0
    for k in ordered:
        line = f"- {k}: {data[k]}"
        if size + len(line) > limit_chars:
            lines.append(f"- … ещё {len(data) - len(lines)} записей (recall)")
            break
        lines.append(line)
        size += len(line)
    return "\n".join(lines)


# ---------------- история ----------------
def load_histories() -> dict[int, dict]:
    """{chat_id: {"messages": [...], "summary": "..."}}. Понимает и старый формат (просто список)."""
    try:
        raw = json.loads(config.HISTORY_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}
    out = {}
    for k, v in raw.items():
        try:
            cid = int(k)
        except ValueError:
            continue
        if isinstance(v, list):
            v = {"messages": v, "summary": ""}
        if isinstance(v, dict):
            out[cid] = {"messages": v.get("messages", []), "summary": v.get("summary", "")}
    return out


def save_histories(data: dict[int, dict]):
    with _lock:
        try:
            tmp = config.HISTORY_FILE.with_suffix(".tmp")
            tmp.write_text(json.dumps({str(k): v for k, v in data.items()}, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, config.HISTORY_FILE)
        except Exception as e:
            log.exception(f"Не удалось сохранить историю: {e}")
