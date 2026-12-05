"""Интернет: web_search (поиск) и fetch_url (чтение страницы). Группа: web.
Нужно: pip install requests ddgs beautifulsoup4 lxml"""
import html as _html
import ipaddress
import re
import socket
import time
from collections import OrderedDict
from urllib.parse import urlparse

import requests

from core.tools import toolset

try:
    from bs4 import BeautifulSoup
except ImportError:
    BeautifulSoup = None

skill = toolset("web")

UA = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36",
    "Accept-Language": "ru,en;q=0.8",
}
PAGE_CHARS = 5000          # размер одной порции текста, попадающей в контекст модели
MAX_BYTES = 2_000_000      # больше этого со страницы не скачиваем
SNIPPET_CHARS = 220
CACHE_TTL, CACHE_MAX = 600, 20
PERIODS = {"day": "d", "week": "w", "month": "m", "year": "y", "": None}
JUNK_TAGS = ("script", "style", "noscript", "svg", "nav", "footer", "header", "aside", "form", "iframe")

_SESSION = requests.Session()
_SESSION.headers.update(UA)
_CACHE: "OrderedDict[str, tuple]" = OrderedDict()   # url -> (время, заголовок, текст): offset не качает страницу заново

# ---------- утилиты ----------

def _err(msg: str) -> str:
    return f"[ERROR] {msg}"


def _is_private_host(host: str) -> bool:
    """Не даём странице/модели ходить на localhost и во внутреннюю сеть (защита от prompt injection)."""
    if not host or host == "localhost" or host.endswith((".local", ".internal")):
        return True
    try:
        infos = socket.getaddrinfo(host, None)
    except OSError:
        return False        # не резолвится — requests сам вернёт понятную ошибку
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
            return True
    return False


def _cache_get(url: str):
    item = _CACHE.get(url)
    if item and time.time() - item[0] < CACHE_TTL:
        _CACHE.move_to_end(url)
        return item
    _CACHE.pop(url, None)
    return None


def _cache_put(url: str, title: str, text: str):
    _CACHE[url] = (time.time(), title, text)
    while len(_CACHE) > CACHE_MAX:
        _CACHE.popitem(last=False)


def _collapse(text: str) -> str:
    text = re.sub(r"[ \t\xa0]+", " ", text)
    text = re.sub(r"\s*\n\s*", "\n", text)
    return text.strip()


def _extract_html(raw: str) -> tuple[str, str]:
    """HTML -> (заголовок, чистый текст с абзацами). Берёт <article>/<main>, режет меню, футеры, скрипты."""
    if BeautifulSoup is None:
        m = re.search(r"(?is)<title[^>]*>(.*?)</title>", raw)
        title = _collapse(_html.unescape(re.sub(r"<[^>]+>", "", m.group(1)))) if m else ""
        body = re.sub(r"(?is)<(script|style|noscript|svg)[^>]*>.*?</\1>", " ", raw)
        body = re.sub(r"(?i)</(p|div|li|tr|h[1-6]|br)\s*>|<br\s*/?>", "\n", body)
        return title, _collapse(_html.unescape(re.sub(r"<[^>]+>", " ", body)))

    try:
        soup = BeautifulSoup(raw, "lxml")
    except Exception:
        soup = BeautifulSoup(raw, "html.parser")
    title = soup.title.get_text(" ", strip=True) if soup.title else ""
    for tag in soup(JUNK_TAGS):
        tag.decompose()
    root = soup.find("article") or soup.find("main") or soup.body or soup
    text = root.get_text("\n", strip=True)
    if len(text) < 300 and root is not soup.body and soup.body:     # <main> оказался пустой обёрткой
        text = soup.body.get_text("\n", strip=True)
    return title, _collapse(text)


def _decode(data: bytes, resp) -> str:
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        enc = resp.encoding if "charset" in resp.headers.get("content-type", "").lower() else None
        return data.decode(enc or resp.apparent_encoding or "cp1251", errors="replace")


def _download(url: str) -> tuple[str, str]:
    """Возвращает (заголовок, текст). Бросает ValueError с понятным текстом ошибки."""
    try:
        r = _SESSION.get(url, timeout=(8, 20), stream=True)
    except requests.exceptions.Timeout:
        raise ValueError("сайт не ответил за 20 секунд")
    except requests.exceptions.RequestException as e:
        raise ValueError(f"не удалось подключиться: {type(e).__name__}")
    with r:
        if r.status_code in (401, 403, 429):
            raise ValueError(f"доступ закрыт (HTTP {r.status_code}): сайт блокирует ботов. Возьми другой источник из web_search")
        if r.status_code >= 400:
            raise ValueError(f"HTTP {r.status_code}: страница недоступна")
        ctype = r.headers.get("content-type", "").lower()
        if "pdf" in ctype or url.lower().split("?")[0].endswith(".pdf"):
            raise ValueError("это PDF, fetch_url читает только веб-страницы и текст")
        if ctype and not any(t in ctype for t in ("text", "json", "xml", "html")):
            raise ValueError(f"не текстовый контент ({ctype.split(';')[0]})")
        data = b""
        for chunk in r.iter_content(65536):
            data += chunk
            if len(data) >= MAX_BYTES:
                break
        raw = _decode(data, r)
    if "html" in ctype or raw.lstrip()[:15].lower().startswith(("<!doctype", "<html")):
        return _extract_html(raw)
    return "", _collapse(raw)


# ---------- поиск ----------

def _ddgs(query: str, n: int, period: str | None, region: str) -> list[dict]:
    try:
        from ddgs import DDGS
    except ImportError:
        from duckduckgo_search import DDGS
    region = "us-en" if region == "wt-wt" else region      # wt-wt ломает бэкенд wikipedia в ddgs
    last = None
    # поисковики по одному: сбой одного (сеть, капча, h2-ошибка) не валит весь поиск
    for backend in ("duckduckgo", "bing", "brave", "yahoo", "auto"):
        try:
            with DDGS(timeout=12) as d:
                res = list(d.text(query, region=region, max_results=n, timelimit=period, backend=backend))
            if res:
                return res
        except Exception as e:
            if "no results" not in str(e).lower():
                last = e
            time.sleep(0.3)
    if last:
        raise last
    return []


def _ddg_html(query: str, n: int) -> list[dict]:
    """Запасной поиск без библиотеки (нужен bs4)."""
    if BeautifulSoup is None:
        return []
    from urllib.parse import parse_qs
    r = _SESSION.post("https://html.duckduckgo.com/html/", data={"q": query}, timeout=20)
    out = []
    for a in BeautifulSoup(r.text, "html.parser").select("a.result__a")[:n]:
        href = a.get("href", "")
        out.append({"title": a.get_text(" ", strip=True), "href": parse_qs(urlparse(href).query).get("uddg", [href])[0], "body": ""})
    return out


@skill
def web_search(query: str, max_results: int = 6, period: str = "") -> str:
    """Ищет в интернете: заголовки, ссылки, краткие сниппеты. Для фактов затем открой страницу через fetch_url.

    Args:
        query: поисковый запрос (коротко, ключевые слова)
        max_results: сколько результатов (1-10)
        period: свежесть: day, week, month, year или пусто (за всё время)
    """
    q = query.strip()
    if not q:
        return _err("Пустой запрос.")
    n = max(1, min(int(max_results), 10))
    per = PERIODS.get(period.strip().lower())
    region = "ru-ru" if re.search("[а-яё]", q.lower()) else "wt-wt"

    results, last_err = [], ""
    for attempt in range(2):
        try:
            results = _ddgs(q, n * 2, per, region)
            break
        except ImportError:
            last_err = "не установлена библиотека ddgs (pip install -U ddgs)"
            break
        except Exception as e:
            msg = str(e).lower()
            if "no results" in msg:
                break                       # пусто — это не сбой
            last_err = f"{type(e).__name__}: {str(e)[:120]}"
            time.sleep(1.0)
    if not results:
        try:
            results = _ddg_html(q, n * 2)
        except Exception as e:
            last_err = last_err or f"{type(e).__name__}"

    seen, lines = set(), []
    for it in results:
        url = it.get("href") or it.get("link") or ""
        p = urlparse(url)
        key = (p.netloc.replace("www.", ""), p.path.rstrip("/"))
        if not url.startswith("http") or key in seen:
            continue
        seen.add(key)
        title = (it.get("title") or "").strip()[:120]
        body = _collapse((it.get("body") or it.get("snippet") or ""))[:SNIPPET_CHARS]
        lines.append(f"{len(lines) + 1}. {title}\n   {url}" + (f"\n   {body}" if body else ""))
        if len(lines) >= n:
            break

    if not lines:
        if last_err:
            return _err(f"Поиск не сработал: {last_err}. Сообщи пользователю причину, не отвечай из памяти.")
        return _err(f"Ничего не найдено по «{q}». Переформулируй один раз (другие слова или английский), затем сообщи, что не нашёл.")
    return f"Результаты по «{q}» ({len(lines)}). Это только сниппеты, не факты: открой лучшую ссылку через fetch_url.\n" + "\n".join(lines)


# ---------- чтение страницы ----------

@skill
def fetch_url(url: str, offset: int = 0) -> str:
    """Открывает веб-страницу и возвращает её очищенный текст порциями по 5000 символов.

    Args:
        url: ссылка, начинающаяся с http:// или https://
        offset: с какого символа читать продолжение (из подсказки в конце предыдущей порции)
    """
    u = url.strip()
    p = urlparse(u)
    if p.scheme not in ("http", "https") or not p.netloc:
        return _err("Нужна полная ссылка, начинающаяся с http:// или https://. Бери ссылки только из web_search.")
    if _is_private_host(p.hostname or ""):
        return _err("Локальные и внутренние адреса открывать запрещено.")

    cached = _cache_get(u)
    if cached:
        _, title, text = cached
    else:
        try:
            title, text = _download(u)
        except ValueError as e:
            return _err(f"{e}.")
        if len(text) < 80:
            return _err("Страница пустая (скорее всего нужен JavaScript или сайт закрыт). Возьми другой источник.")
        _cache_put(u, title, text)

    total, off = len(text), max(0, int(offset))
    if off >= total:
        return _err(f"offset={off} за пределами текста (всего {total} символов).")
    chunk = text[off:off + PAGE_CHARS]
    end = off + len(chunk)
    head = f"Страница: {title[:150] or '(без заголовка)'}\nURL: {u}\nТекст {off}-{end} из {total}:\n---\n"
    tail = f"\n---\nПродолжение: fetch_url(url, offset={end})" if end < total else "\n---\n(конец страницы)"
    return head + chunk + tail

# ---------- поиск + чтение за один вызов ----------

def _relevant(text: str, query: str, limit: int) -> str:
    """Самые релевантные запросу абзацы страницы (по совпадению начал слов), в исходном порядке."""
    words = {w[:5] for w in re.findall(r"\w{3,}", query.lower())}
    paras = [p for p in text.split("\n") if len(p) > 40]
    if not paras:
        return text[:limit]
    scored = sorted(range(len(paras)),
                    key=lambda i: -sum(1 for w in words if w in paras[i].lower()))
    keep, size = set(), 0
    for i in scored:
        if size + len(paras[i]) > limit:
            break
        keep.add(i)
        size += len(paras[i])
    return "\n".join(paras[i] for i in sorted(keep)) or text[:limit]


@skill
def web_research(query: str, pages: int = 3, period: str = "") -> str:
    """Ищет в интернете И сразу читает лучшие страницы: возвращает релевантные фрагменты с ссылками. Лучший выбор для вопросов о фактах, ценах, новостях.

    Args:
        query: вопрос или ключевые слова
        pages: сколько страниц прочитать (1-4)
        period: свежесть: day, week, month, year или пусто
    """
    from concurrent.futures import ThreadPoolExecutor

    n = max(1, min(int(pages), 4))
    per = PERIODS.get(period.strip().lower())
    region = "ru-ru" if re.search("[а-яё]", query.lower()) else "wt-wt"
    try:
        results = _ddgs(query.strip(), n * 3, per, region)
    except Exception:
        results = []
    if not results:
        try:
            results = _ddg_html(query.strip(), n * 3)
        except Exception:
            results = []
    urls, seen = [], set()
    for it in results:
        u = it.get("href") or it.get("link") or ""
        h = urlparse(u).netloc.replace("www.", "")
        if u.startswith("http") and h not in seen and not _is_private_host(urlparse(u).hostname or ""):
            seen.add(h)
            urls.append((u, (it.get("title") or "").strip()[:100], _collapse(it.get("body") or "")[:200]))
    if not urls:
        return _err(f"Поиск по «{query}» ничего не дал. Переформулируй (другие слова или английский).")

    def grab(item):
        u, title, snip = item
        cached = _cache_get(u)
        if cached:
            return u, cached[1] or title, cached[2], None
        try:
            t, text = _download(u)
            if len(text) >= 80:
                _cache_put(u, t, text)
                return u, t or title, text, None
            return u, title, "", "пустая страница"
        except ValueError as e:
            return u, title, "", str(e)

    budget = 9000 // n
    out, ok = [], 0
    with ThreadPoolExecutor(max_workers=4) as ex:
        for u, title, text, err in ex.map(grab, urls[:n + 2]):
            if ok >= n:
                break
            if err or not text:
                continue
            ok += 1
            out.append(f"### [{ok}] {title[:100]}\n{u}\n{_relevant(text, query, budget)}")
    if not out:
        lines = [f"- {t}\n  {u}\n  {s}" for u, t, s in urls[:6]]
        return ("Страницы не открылись (блокируют ботов). Есть только сниппеты поиска — это НЕ проверенные факты:\n"
                + "\n".join(lines))
    return (f"Прочитано страниц: {ok} по запросу «{query}». Отвечай только по этому тексту и указывай источник [N]. "
            "Полный текст страницы — fetch_url.\n\n" + "\n\n".join(out))
