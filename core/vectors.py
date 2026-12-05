"""Память по смыслу (RAG): эмбеддинги nomic-embed-text через Ollama + SQLite + numpy.

Коллекции:
  dialog — прошлые разговоры (вопрос + ответ), пишутся автоматически после каждого запроса;
  docs   — проиндексированные документы (index_document);
  notes  — заметки, которые агент сохранил сам.
"""
from __future__ import annotations

import os

# OpenBLAS по умолчанию заводит буферы на каждый поток CPU и может упасть с «Memory allocation failed».
# Матрицы у нас маленькие — одного потока достаточно. Должно стоять ДО импорта numpy.
for _v in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS"):
    os.environ.setdefault(_v, "1")

import sqlite3
import threading
import time

import numpy as np
import requests

from . import config

EMBED_MODEL = config.env_str("EMBED_MODEL", "bge-m3")     # мультиязычная: нормально понимает русский
# у каждой модели своя база (размерности векторов разные)
DB_PATH = config.WORKSPACE / f"vectors_{EMBED_MODEL.replace(':', '_').replace('/', '_')}.db"
_lock = threading.RLock()
_cache: dict | None = None      # {"ids": array, "coll": list, "mat": ndarray}
_disabled_reason = ""


def _conn() -> sqlite3.Connection:
    con = sqlite3.connect(DB_PATH, check_same_thread=False)
    con.execute("""CREATE TABLE IF NOT EXISTS chunks (
        id INTEGER PRIMARY KEY AUTOINCREMENT, coll TEXT NOT NULL, source TEXT DEFAULT '',
        text TEXT NOT NULL, ts REAL NOT NULL, chat INTEGER DEFAULT 0, emb BLOB NOT NULL)""")
    con.execute("CREATE INDEX IF NOT EXISTS idx_src ON chunks(coll, source)")
    return con


def embed(texts: list[str], kind: str = "document") -> np.ndarray:
    """kind: document | query (nomic требует префиксы, bge-m3 — нет)."""
    prefix = ""
    if "nomic" in EMBED_MODEL:
        prefix = "search_query: " if kind == "query" else "search_document: "
    out = []
    for i in range(0, len(texts), 32):
        batch = [prefix + t[:6000] for t in texts[i:i + 32]]
        r = requests.post(f"{config.OLLAMA_URL}/api/embed",
                          json={"model": EMBED_MODEL, "input": batch, "keep_alive": config.KEEP_ALIVE}, timeout=120)
        if r.status_code != 200:
            raise RuntimeError(f"embed HTTP {r.status_code}: {r.text[:200]}")
        out.extend(r.json()["embeddings"])
    m = np.asarray(out, dtype=np.float32)
    m /= np.linalg.norm(m, axis=1, keepdims=True) + 1e-9
    return m


def available() -> bool:
    global _disabled_reason
    try:
        embed(["ping"])
        _disabled_reason = ""
        return True
    except Exception as e:
        _disabled_reason = f"{type(e).__name__}: {e}"
        return False


def _load_cache():
    global _cache
    with _lock:
        if _cache is None:
            with _conn() as con:
                rows = con.execute("SELECT id, coll, emb FROM chunks").fetchall()
            if rows:
                _cache = {"ids": np.array([r[0] for r in rows]), "coll": np.array([r[1] for r in rows]),
                          "mat": np.vstack([np.frombuffer(r[2], dtype=np.float32) for r in rows])}
            else:
                _cache = {"ids": np.array([], dtype=int), "coll": np.array([]), "mat": np.zeros((0, 1), np.float32)}
        return _cache


def _invalidate():
    global _cache
    with _lock:
        _cache = None


def add(coll: str, texts: list[str], source: str = "", chat: int = 0) -> int:
    texts = [t.strip() for t in texts if t and t.strip()]
    if not texts:
        return 0
    m = embed(texts)
    now = time.time()
    with _lock, _conn() as con:
        con.executemany("INSERT INTO chunks (coll, source, text, ts, chat, emb) VALUES (?,?,?,?,?,?)",
                        [(coll, source, t, now, chat, v.tobytes()) for t, v in zip(texts, m)])
    _invalidate()
    return len(texts)


def delete_source(coll: str, source: str) -> int:
    with _lock, _conn() as con:
        n = con.execute("DELETE FROM chunks WHERE coll=? AND source=?", (coll, source)).rowcount
    _invalidate()
    return n


def search(query: str, colls: tuple[str, ...] = ("docs", "dialog", "notes"), k: int = 5,
           min_score: float = 0.55, exclude_newer_than: float | None = None) -> list[dict]:
    c = _load_cache()
    if not len(c["ids"]):
        return []
    q = embed([query], "query")[0]
    mask = np.isin(c["coll"], list(colls))
    if not mask.any():
        return []
    scores = c["mat"] @ q
    scores[~mask] = -1
    order = np.argsort(-scores)[:k * 4]
    ids = [int(c["ids"][i]) for i in order if scores[i] >= min_score]
    if not ids:
        return []
    sc = {int(c["ids"][i]): float(scores[i]) for i in order}
    with _conn() as con:
        rows = con.execute(f"SELECT id, coll, source, text, ts FROM chunks WHERE id IN ({','.join('?' * len(ids))})",
                           ids).fetchall()
    hits = [{"id": r[0], "coll": r[1], "source": r[2], "text": r[3], "ts": r[4], "score": sc[r[0]]} for r in rows]
    if exclude_newer_than:
        hits = [h for h in hits if not (h["coll"] == "dialog" and h["ts"] > exclude_newer_than)]
    hits.sort(key=lambda h: -h["score"])
    return hits[:k]


def sources(coll: str = "docs") -> list[tuple[str, int]]:
    with _conn() as con:
        return con.execute("SELECT source, COUNT(*) FROM chunks WHERE coll=? GROUP BY source ORDER BY MAX(ts) DESC",
                           (coll,)).fetchall()


def stats() -> dict[str, int]:
    with _conn() as con:
        return dict(con.execute("SELECT coll, COUNT(*) FROM chunks GROUP BY coll").fetchall())


def chunk_text(text: str, size: int = 1200, overlap: int = 200) -> list[str]:
    """Режет по абзацам, куски ~size символов с перекрытием."""
    paras = [p.strip() for p in text.replace("\r", "").split("\n") if p.strip()]
    chunks, cur = [], ""
    for p in paras:
        while len(p) > size:
            if cur:
                chunks.append(cur)
                cur = ""
            chunks.append(p[:size])
            p = p[size - overlap:]
        if len(cur) + len(p) + 1 > size:
            chunks.append(cur)
            cur = cur[-overlap:] + "\n" + p if overlap else p
        else:
            cur = (cur + "\n" + p).strip()
    if cur:
        chunks.append(cur)
    return chunks
