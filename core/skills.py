"""Скиллы — инструкции-«методички» (skills/<имя>/SKILL.md), которые подгружаются в промпт под задачу.

Формат SKILL.md:

    ---
    name: web-research
    description: Одной строкой: когда применять.
    groups: web                 # какие группы инструментов включить
    triggers: найди, новост, курс  # слова (начала слов) в запросе, по которым скилл включается сам
    ---
    Пошаговая инструкция для модели...

Модель видит каталог (имя + описание) и может сама вызвать use_skill(name).
Скилл, совпавший по triggers, подключается автоматически.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from . import config
from .log import log


@dataclass
class Skill:
    name: str
    description: str
    body: str
    groups: list[str] = field(default_factory=list)
    triggers: list[str] = field(default_factory=list)
    path: str = ""


SKILLS: dict[str, Skill] = {}


def _split_list(v: str) -> list[str]:
    return [x.strip().lower() for x in re.split(r"[,;]", v.strip("[] ")) if x.strip()]


def parse_skill(text: str, path: str = "") -> Skill | None:
    m = re.match(r"^﻿?---\s*\n(.*?)\n---\s*\n?(.*)$", text, re.S)
    if not m:
        return None
    meta: dict[str, str] = {}
    for line in m.group(1).splitlines():
        if ":" in line and not line.lstrip().startswith("#"):
            k, v = line.split(":", 1)
            meta[k.strip().lower()] = v.split(" #")[0].strip()
    name = meta.get("name", "").strip()
    if not name:
        return None
    return Skill(name=name, description=meta.get("description", ""), body=m.group(2).strip(),
                 groups=_split_list(meta.get("groups", "")), triggers=_split_list(meta.get("triggers", "")),
                 path=path)


def load_skills(verbose: bool = True):
    SKILLS.clear()
    if not config.SKILLS_DIR.is_dir():
        return
    for f in sorted(config.SKILLS_DIR.glob("*/SKILL.md")):
        try:
            s = parse_skill(f.read_text(encoding="utf-8"), str(f))
        except Exception as e:
            log.error(f"Скилл {f.parent.name} не загружен: {e}")
            continue
        if s:
            SKILLS[s.name] = s
    if verbose:
        log.info(f"Скиллы: {', '.join(SKILLS) or 'нет'}")


def match(text: str, limit: int = 2) -> list[str]:
    """Скиллы, чьи триггеры встречаются в тексте (по началу слова). Сортировка — по числу совпадений."""
    low = " " + text.lower()
    scored = []
    for s in SKILLS.values():
        hits = sum(1 for t in s.triggers if re.search(r"(?<![\wа-яё])" + re.escape(t), low))
        if hits:
            scored.append((hits, s.name))
    scored.sort(reverse=True)
    return [n for _, n in scored[:limit]]


def catalog() -> str:
    if not SKILLS:
        return ""
    return "\n".join(f"- {s.name}: {s.description}" for s in SKILLS.values())


def save_skill(name: str, description: str, instructions: str, groups: str = "", triggers: str = "") -> str:
    slug = re.sub(r"[^a-z0-9-]+", "-", name.strip().lower()).strip("-")
    if not slug:
        raise ValueError("имя скилла должно быть латиницей, например 'price-monitor'")
    d = config.SKILLS_DIR / slug
    d.mkdir(parents=True, exist_ok=True)
    text = (f"---\nname: {slug}\ndescription: {description.strip()}\ngroups: {groups.strip()}\n"
            f"triggers: {triggers.strip()}\n---\n{instructions.strip()}\n")
    (d / "SKILL.md").write_text(text, encoding="utf-8")
    s = parse_skill(text, str(d / "SKILL.md"))
    SKILLS[slug] = s
    log.info(f"Сохранён новый скилл: {slug}")
    return slug
