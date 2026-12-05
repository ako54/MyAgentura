"""Состояние диалога одного чата: история, сжатое резюме, подключённые группы инструментов и скиллы."""
from __future__ import annotations

import threading
from dataclasses import dataclass, field

from . import memory

STICKY_TURNS = 3   # сколько запросов подряд держать подключённый скилл/группу без новых упоминаний


@dataclass
class Session:
    chat_id: int
    messages: list[dict] = field(default_factory=list)
    summary: str = ""
    groups: dict[str, int] = field(default_factory=dict)   # группа -> сколько запросов ещё держать
    skills: dict[str, int] = field(default_factory=dict)   # скилл -> сколько запросов ещё держать
    lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def touch_group(self, g: str):
        self.groups[g] = STICKY_TURNS

    def touch_skill(self, s: str):
        self.skills[s] = STICKY_TURNS

    def decay(self):
        """Вызывается в начале нового запроса: старые подключения постепенно отпадают."""
        for d in (self.groups, self.skills):
            for k in list(d):
                d[k] -= 1
                if d[k] <= 0:
                    del d[k]

    def reset(self):
        self.messages.clear()
        self.summary = ""
        self.groups.clear()
        self.skills.clear()


_SESSIONS: dict[int, Session] = {}
_lock = threading.Lock()


def get(chat_id: int | None) -> Session:
    cid = chat_id or 0
    with _lock:
        if cid not in _SESSIONS:
            _SESSIONS[cid] = Session(cid)
        return _SESSIONS[cid]


def load_all():
    for cid, d in memory.load_histories().items():
        s = get(cid)
        s.messages = d["messages"]
        s.summary = d["summary"]


def save_all():
    memory.save_histories({cid: {"messages": s.messages, "summary": s.summary}
                           for cid, s in _SESSIONS.items() if s.messages or s.summary})
