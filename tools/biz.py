"""Поиск компаний/магазинов/студий без платных API. Группа: sales.
Источники: OpenStreetMap, веб-поиск, сами сайты (email, телефоны, адрес, schema.org).
Нужно: pip install requests beautifulsoup4 lxml ddgs openpyxl
Необязательно, в .env: BIZ_EXPORT_DIR=C:\\Users\\...\\Desktop — копировать отчёты туда."""
import base64
import csv
import datetime
import html as _html
import json
import os
import re
import shutil
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import parse_qs, urljoin, urlparse

import requests
from bs4 import BeautifulSoup

from core.config import WORKSPACE
from core.context import OUTBOX
from core.tools import toolset

skill = toolset("sales")
BIZ_VERSION = "v9"
BIZ_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36",
    "Accept-Language": "ru,en;q=0.8,ka;q=0.6",
}
OSM_HEADERS = {"User-Agent": "local-agent-bot/1.0 (personal business lookup)"}
BIZ_EMAIL_RE = re.compile(r"[a-zA-Z0-9._%+-]+@[a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)*\.[a-zA-Z]{2,}")
BIZ_PHONE_RE = re.compile(r"(?<!\d)(?:\+|00)?\d[\d\s().-]{7,17}\d(?!\d)")
BAD_EMAIL_PARTS = ("example.", "sentry", "wixpress", "domain.", "your", "email@", "@2x", "u003e")
BAD_EMAIL_EXT = (".png", ".jpg", ".jpeg", ".svg", ".webp", ".gif", ".js", ".css")
CONTACT_WORDS = ("contact", "kontakt", "about", "контакт", "связ", "о-нас", "о нас", "კონტაქტ", "ჩვენ შესახებ", "info")
# Агрегаторы и соцсети — не сайты самих компаний (сравнение по домену/поддомену)
SKIP_DOMAINS = (
    "facebook.com", "instagram.com", "youtube.com", "tiktok.com", "twitter.com", "x.com", "linkedin.com",
    "wikipedia.org", "tripadvisor.com", "yelp.com", "google.com", "yandex.ru", "2gis.ru", "mymarket.ge",
    "olx.ge", "ss.ge", "pinterest.com", "vk.com", "t.me", "booking.com", "behance.net", "dribbble.com",
    "bing.com", "duckduckgo.com", "openstreetmap.org",
)
ADDR_OK = re.compile(r"თბილის|tbilisi|тбилис|street|\bstr\b|avenue|\bave\b|ქუჩა|ქ\.|გამზ|ул\.|проспект|просп\.", re.I)
ADDR_JUNK = re.compile(r"კალათა|შესვლა|ძებნა|დახურვა|корзин|login|cart|menu|career|working hours|phone|tel\b|open in", re.I)
OSM_CATEGORIES = {"shop", "office", "craft", "amenity", "tourism"}
SRC_RU = {"web": "Сайт", "OSM": "OpenStreetMap"}
HEAD = ["№", "Название", "Адрес", "Телефон", "Email", "Сайт", "Instagram", "Facebook", "Другие соцсети", "Источник"]
LAST_JSON = WORKSPACE / "last_businesses.json"
_LAST_RESULTS: list[dict] = []
_NOTES: list[str] = []


# ---------- утилиты ----------

def _digits(s: str) -> int:
    return len(re.sub(r"\D", "", s))


def _norm_phone(s: str) -> str:
    s = s.replace("(", "").replace(")", "")
    return re.sub(r"\s+", " ", s).strip(" .-;")


def _pkey(p: str) -> str:
    return re.sub(r"\D", "", p)[-9:]


def _dedup_phones(phones) -> list[str]:
    """Один и тот же номер в разных форматах -> один, самый полный вариант."""
    best: dict[str, str] = {}
    for p in phones:
        k = _pkey(p)
        if k not in best or _digits(p) > _digits(best[k]):
            best[k] = p
    return list(best.values())


def _host(url: str) -> str:
    return urlparse(url).netloc.lower().replace("www.", "")


def _skip_host(host: str) -> bool:
    return any(host == s or host.endswith("." + s) for s in SKIP_DOMAINS)


def _decode_cf(enc: str) -> str:
    try:
        key = int(enc[:2], 16)
        return "".join(chr(int(enc[i:i + 2], 16) ^ key) for i in range(2, len(enc), 2))
    except Exception:
        return ""


def _get(url: str, timeout: int = 12):
    try:
        r = requests.get(url, headers=BIZ_HEADERS, timeout=timeout)
        if r.status_code == 200 and "html" in r.headers.get("content-type", "text/html"):
            return r
    except Exception:
        pass
    return None


# ---------- сбор данных с сайта ----------

def _walk_ld(node, out: dict):
    """Рекурсивно вытаскивает телефон/email/адрес/рейтинг из JSON-LD (schema.org)."""
    if isinstance(node, list):
        for n in node:
            _walk_ld(n, out)
    elif isinstance(node, dict):
        if node.get("telephone"):
            out["phones"].add(_norm_phone(str(node["telephone"])))
        if node.get("email"):
            out["emails"].add(str(node["email"]).replace("mailto:", "").strip().lower())
        if node.get("ratingValue") and not out["rating"]:
            out["rating"] = (node.get("ratingValue"), node.get("ratingCount") or node.get("reviewCount"))
        addr = node.get("address")
        if isinstance(addr, dict):
            parts = [addr.get(k) for k in ("streetAddress", "addressLocality", "addressRegion", "postalCode", "addressCountry")]
            parts = [str(p.get("name") if isinstance(p, dict) else p) for p in parts if p]
            if parts:
                out["addr_strong"].add(", ".join(parts))
        elif isinstance(addr, str) and addr.strip():
            out["addr_strong"].add(addr.strip())
        for v in node.values():
            if isinstance(v, (dict, list)):
                _walk_ld(v, out)


def _scrape_page(html: str, out: dict):
    soup = BeautifulSoup(html, "lxml")

    for s in soup.find_all("script", type="application/ld+json"):
        try:
            _walk_ld(json.loads(s.string or s.get_text() or ""), out)
        except Exception:
            continue

    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        low = href.lower()
        if low.startswith("mailto:"):
            out["emails"].add(href[7:].split("?")[0].strip().lower())
        elif low.startswith("tel:"):
            out["phones"].add(_norm_phone(href[4:]))
        elif any(d in low for d in ("facebook.com/", "instagram.com/", "t.me/", "wa.me/", "tiktok.com/@")):
            clean = href.split("?")[0]
            if urlparse(clean).path.strip("/@ "):
                out["socials"].add(clean)
    for el in soup.select("[data-cfemail]"):
        dec = _decode_cf(el.get("data-cfemail", ""))
        if dec:
            out["emails"].add(dec.lower())

    if not out["site_name"]:
        for sel in ('meta[property="og:site_name"]', 'meta[name="application-name"]'):
            tag = soup.select_one(sel)
            if tag and tag.get("content", "").strip():
                out["site_name"] = tag["content"].strip()[:60]
                break
    for el in soup.select("address, [itemprop=streetAddress]"):
        t = " ".join(el.get_text(" ", strip=True).split())
        if 8 <= len(t) <= 140 and ADDR_OK.search(t):
            out["addr_strong"].add(t)

    for tag in soup(["script", "style", "noscript", "svg"]):
        tag.decompose()
    text = soup.get_text(" ", strip=True)

    for e in BIZ_EMAIL_RE.findall(text):
        out["emails"].add(e.lower())
    for m in BIZ_PHONE_RE.findall(text):
        if 9 <= _digits(m) <= 13:
            out["phones"].add(_norm_phone(m))
    for m in re.finditer(r"(?=(?:адрес|address|მისამართი)[:\s-]{1,3}([^|\n]{10,160}))", text, re.I):
        cand = m.group(1)
        junk = ADDR_JUNK.search(cand)
        if junk:
            cand = cand[:junk.start()]
        cand = cand.strip(" .,;:-")[:100]
        if len(cand) >= 10 and ADDR_OK.search(cand):
            out["addresses"].add(cand)


def _contact_links(html: str, base: str) -> list[str]:
    soup = BeautifulSoup(html, "lxml")
    host = urlparse(base).netloc
    links = []
    for a in soup.find_all("a", href=True):
        label = (a.get_text(" ", strip=True) + " " + a["href"]).lower()
        if any(w in label for w in CONTACT_WORDS):
            full = urljoin(base, a["href"]).split("#")[0]
            if urlparse(full).netloc == host and full not in links and full.startswith("http"):
                links.append(full)
    return links[:2]


def _site_data(url: str) -> dict:
    out = {"emails": set(), "phones": set(), "addresses": set(), "addr_strong": set(), "socials": set(),
           "rating": None, "site_name": ""}
    if not url.startswith("http"):
        url = "https://" + url
    r = _get(url)
    if r is None:
        return {"error": f"сайт не открылся: {url}", "emails": [], "phones": [], "addresses": [], "socials": [], "rating": None}
    _scrape_page(r.text, out)
    for link in _contact_links(r.text, r.url):
        rr = _get(link)
        if rr is not None:
            _scrape_page(rr.text, out)

    emails = sorted(e for e in out["emails"] if not any(b in e for b in BAD_EMAIL_PARTS) and not e.endswith(BAD_EMAIL_EXT))
    h = _host(r.url)
    emails.sort(key=lambda e: (h not in e, e))  # email на домене сайта — первыми
    return {
        "url": r.url,
        "emails": emails[:5],
        "phones": _dedup_phones(sorted(out["phones"], key=lambda x: -_digits(x)))[:5],
        "addresses": sorted(out["addr_strong"] or out["addresses"], key=len)[:2],
        "site_name": out["site_name"],
        "socials": sorted(out["socials"])[:4],
        "rating": out["rating"],
    }


# ---------- источники поиска ----------

def _osm(query: str, limit: int) -> list[dict]:
    """OpenStreetMap Nominatim: бесплатно, без ключа. Даёт адрес и иногда телефон/сайт."""
    try:
        r = requests.get(
            "https://nominatim.openstreetmap.org/search",
            params={"q": query, "format": "jsonv2", "extratags": 1, "addressdetails": 1,
                    "limit": min(limit * 4, 40), "accept-language": "ru"},
            headers=OSM_HEADERS, timeout=20,
        )
        if r.status_code != 200:
            _NOTES.append(f"OSM HTTP {r.status_code}")
            return []
        items = r.json()
    except Exception as e:
        _NOTES.append(f"OSM: {type(e).__name__}: {str(e)[:100]}")
        return []
    res = []
    for it in items:
        if it.get("category") not in OSM_CATEGORIES:
            continue
        name = (it.get("name") or "").strip()
        if not name:
            continue
        t = it.get("extratags") or {}
        a = it.get("address") or {}
        street = " ".join(x for x in (a.get("road"), a.get("house_number")) if x)
        addr = ", ".join(x for x in (street, a.get("suburb") or a.get("neighbourhood"), a.get("city") or a.get("town")) if x)
        email = t.get("email") or t.get("contact:email") or ""
        res.append({
            "name": name,
            "address": addr or it.get("display_name", "")[:120],
            "phone": t.get("phone") or t.get("contact:phone") or "",
            "website": t.get("website") or t.get("contact:website") or "",
            "emails": [email.lower()] if email else [],
            "source": "OSM",
        })
    if not res:
        _NOTES.append("OSM: подходящих организаций нет")
    return res


def _unwrap_bing(url: str) -> str:
    """Bing отдаёт ссылки через редирект bing.com/ck/a?...&u=a1<base64>; достаём настоящий адрес."""
    if "bing.com/ck/a" in url:
        u = parse_qs(urlparse(url).query).get("u", [""])[0]
        if u.startswith("a1"):
            b = u[2:]
            try:
                return base64.urlsafe_b64decode(b + "=" * (-len(b) % 4)).decode("utf-8")
            except Exception:
                return ""
    return url


def _web_results(query: str) -> list[tuple[str, str]]:
    """Возвращает [(title, url)] из нескольких поисковиков по очереди: ddgs -> DDG html -> Bing -> Mojeek."""
    found: list[tuple[str, str]] = []

    try:
        try:
            from ddgs import DDGS
        except ImportError:
            from duckduckgo_search import DDGS
        for region in ("us-en", "ru-ru"):
            try:
                with DDGS() as d:
                    for it in d.text(query, region=region, max_results=30):
                        found.append(((it.get("title") or "").strip(), it.get("href") or it.get("link") or ""))
            except Exception as e:
                _NOTES.append(f"ddgs[{region}]: {type(e).__name__}: {str(e)[:80]}")
            if found:
                break
    except ImportError:
        _NOTES.append("ddgs не установлен (pip install -U ddgs)")
    if found:
        return found

    try:
        r = requests.post("https://html.duckduckgo.com/html/", data={"q": query}, headers=BIZ_HEADERS, timeout=20)
        soup = BeautifulSoup(r.text, "lxml")
        for a in soup.select("a.result__a"):
            href = a.get("href", "")
            real = parse_qs(urlparse(href).query).get("uddg", [href])[0]
            found.append((a.get_text(" ", strip=True), real))
        if not found:
            _NOTES.append(f"DDG html: пусто (HTTP {r.status_code})")
    except Exception as e:
        _NOTES.append(f"DDG html: {type(e).__name__}: {str(e)[:80]}")
    if found:
        return found

    try:
        r = requests.get("https://www.bing.com/search", params={"q": query, "setlang": "en"}, headers=BIZ_HEADERS, timeout=20)
        soup = BeautifulSoup(r.text, "lxml")
        for a in soup.select("li.b_algo h2 a"):
            found.append((a.get_text(" ", strip=True), _unwrap_bing(a.get("href", ""))))
        if not found:
            _NOTES.append(f"Bing: пусто (HTTP {r.status_code})")
    except Exception as e:
        _NOTES.append(f"Bing: {type(e).__name__}: {str(e)[:80]}")
    if found:
        return found

    try:
        r = requests.get("https://www.mojeek.com/search", params={"q": query}, headers=BIZ_HEADERS, timeout=20)
        soup = BeautifulSoup(r.text, "lxml")
        for a in soup.select("a.title"):
            found.append((a.get_text(" ", strip=True), a.get("href", "")))
        if not found:
            _NOTES.append(f"Mojeek: пусто (HTTP {r.status_code})")
    except Exception as e:
        _NOTES.append(f"Mojeek: {type(e).__name__}: {str(e)[:80]}")
    return found


def _web_sites(query: str, limit: int) -> list[dict]:
    res, seen = [], set()
    results = _web_results(query)
    for title, url in results:
        h = _host(url)
        if not url.startswith("http") or not h or h in seen or _skip_host(h):
            continue
        seen.add(h)
        res.append({"name": (title or h)[:80], "address": "", "phone": "", "website": url, "emails": [], "source": "web"})
        if len(res) >= limit * 2:
            break
    if results and not res:
        _NOTES.append(f"поисковик вернул {len(results)} ссылок, но все — агрегаторы/соцсети или не http")
    return res


# ---------- очистка данных ----------

def _fmt_phone(p: str) -> str:
    """Грузинский номер -> '+995 XXX XX XX XX'. Всё, что не похоже на номер, отбрасывается."""
    d = re.sub(r"\D", "", p)
    if d.startswith("00"):
        d = d[2:]
    if len(d) == 12 and d.startswith("995"):
        d = d[3:]
    elif len(d) == 10 and d.startswith("0"):
        d = d[1:]
    if len(d) != 9:
        return ""
    if d.startswith("32"):
        return f"+995 32 {d[2:5]} {d[5:7]} {d[7:]}"
    return f"+995 {d[:3]} {d[3:5]} {d[5:7]} {d[7:]}"


def _handle(u: str) -> str:
    path = urlparse(u).path.strip("/@ ")
    return "@" + path.split("/")[-1] if path else _host(u)


def _clean(b: dict) -> dict:
    phones = []
    for p in ([b["phone"]] if b.get("phone") else []) + list(b.get("site_phones", [])):
        f = _fmt_phone(p)
        if f and f not in phones:
            phones.append(f)
    addr = (b.get("address") or "; ".join(b.get("site_addresses", []))).strip()
    if len(addr) < 12 or re.fullmatch(r"(?i)tbilisi[\s,]*\d*", addr):
        addr = ""
    socials = b.get("socials", [])
    return {
        "name": (b.get("name") or "").strip(),
        "address": addr,
        "phones": phones,
        "emails": list(dict.fromkeys(b.get("emails", []))),
        "site": (b.get("website") or "").strip(),
        "insta": next((u for u in socials if "instagram.com" in u), ""),
        "fb": next((u for u in socials if "facebook.com" in u), ""),
        "other": [u for u in socials if "instagram.com" not in u and "facebook.com" not in u],
        "source": SRC_RU.get(b.get("source", ""), b.get("source", "")),
    }


def _clean_all() -> list[dict]:
    return [_clean(b) for b in _LAST_RESULTS]


# ---------- вывод в чат ----------

def _format(b: dict, i: int) -> str:
    c = _clean(b)
    lines = [f"{i}. {c['name']}  [{c['source']}]"]
    if b.get("rating"):
        n = f" ({b['reviews']} отзывов)" if b.get("reviews") else ""
        lines.append(f"   ⭐ {b['rating']}{n} — по данным сайта (schema.org), не Google")
    lines.append(f"   Адрес: {c['address'] or 'не найден'}")
    lines.append(f"   Телефон: {', '.join(c['phones'][:3]) or 'не найден'}")
    lines.append(f"   Email: {', '.join(c['emails']) or 'не найден'}")
    lines.append(f"   Сайт: {c['site'] or 'не найден'}")
    soc = [u for u in (c["insta"], c["fb"]) if u] + c["other"]
    if soc:
        lines.append(f"   Соцсети: {', '.join(soc[:3])}")
    if b.get("error"):
        lines.append(f"   ⚠ {b['error']}")
    return "\n".join(lines)


def _load_last() -> list[dict]:
    global _LAST_RESULTS
    if not _LAST_RESULTS and LAST_JSON.exists():
        try:
            _LAST_RESULTS = json.loads(LAST_JSON.read_text(encoding="utf-8"))
        except Exception:
            pass
    return _LAST_RESULTS


# ---------- экспорт: CSV / XLSX / HTML ----------

def _write_csv(path: Path) -> Path:
    """Запасной вариант: UTF-8 с BOM, разделитель ';', без формул."""
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f, delimiter=";")
        w.writerow(HEAD)
        for i, c in enumerate(_clean_all(), 1):
            w.writerow([i, c["name"], c["address"], "; ".join(c["phones"]), "; ".join(c["emails"]),
                        c["site"], c["insta"], c["fb"], "; ".join(c["other"]), c["source"]])
    return path


def _write_xlsx(path: Path):
    """Красивая таблица Excel (нужен pip install openpyxl). Возвращает путь или None."""
    try:
        from openpyxl import Workbook
        from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
        from openpyxl.utils import get_column_letter
    except ImportError:
        return None
    wb = Workbook()
    ws = wb.active
    ws.title = "Компании"
    ws.append(HEAD)
    thin = Side(style="thin", color="D9D9D9")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    for c in ws[1]:
        c.font = Font(bold=True, color="FFFFFF", size=11)
        c.fill = PatternFill("solid", fgColor="1F4E79")
        c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        c.border = border
    ws.row_dimensions[1].height = 26

    link_font = Font(color="0563C1", underline="single")
    for i, c in enumerate(_clean_all(), 1):
        ws.append([i, c["name"], c["address"] or "—", "\n".join(c["phones"]) or "—",
                   "\n".join(c["emails"]) or "—", "", "", "", "", c["source"]])
        r = ws.max_row
        for col, url, label in ((6, c["site"], _host(c["site"]) if c["site"] else ""),
                                (7, c["insta"], _handle(c["insta"]) if c["insta"] else ""),
                                (8, c["fb"], _handle(c["fb"]) if c["fb"] else "")):
            cell = ws.cell(r, col)
            if url:
                cell.value, cell.hyperlink, cell.font = label, url, link_font
            else:
                cell.value = "—"
        other = ws.cell(r, 9)
        other.value = "\n".join(_handle(u) + " (" + _host(u) + ")" for u in c["other"]) or "—"
        if c["other"]:
            other.hyperlink, other.font = c["other"][0], link_font
        fill = PatternFill("solid", fgColor="F2F7FC") if i % 2 == 0 else None
        for cell in ws[r]:
            cell.alignment = Alignment(vertical="top", wrap_text=True, horizontal="center" if cell.column in (1, 10) else "left")
            cell.border = border
            if fill:
                cell.fill = fill
            if cell.column == 4:
                cell.number_format = "@"
        ws.row_dimensions[r].height = max(30, 15 * max(len(c["phones"]), len(c["emails"]), 1))

    for i, wd in enumerate([5, 28, 40, 20, 30, 26, 22, 26, 26, 16], 1):
        ws.column_dimensions[get_column_letter(i)].width = wd
    ws.freeze_panes = "C2"
    ws.auto_filter.ref = ws.dimensions
    ws.sheet_view.zoomScale = 110
    wb.save(path)
    return path


def _write_html(path: Path) -> Path:
    """HTML-отчёт: открывается двойным кликом, есть поиск, светлая/тёмная тема."""
    e = _html.escape

    def link(url, label):
        return f'<a href="{e(url)}" target="_blank">{e(label)}</a>' if url else '<span class="na">—</span>'

    rows = []
    for i, c in enumerate(_clean_all(), 1):
        phones = "<br>".join(f'<a href="tel:{e(p.replace(" ", ""))}">{e(p)}</a>' for p in c["phones"]) or '<span class="na">—</span>'
        mails = "<br>".join(f'<a href="mailto:{e(m)}">{e(m)}</a>' for m in c["emails"]) or '<span class="na">—</span>'
        socials = " ".join(
            f'<a class="chip" href="{e(u)}" target="_blank">{e(lbl)}</a>'
            for lbl, u in (("Instagram", c["insta"]), ("Facebook", c["fb"])) if u
        ) + " " + " ".join(f'<a class="chip" href="{e(u)}" target="_blank">{e(_host(u))}</a>' for u in c["other"])
        rows.append(
            f'<tr><td class="n">{i}</td><td><b>{e(c["name"])}</b><div class="src">{e(c["source"])}</div></td>'
            f'<td>{e(c["address"]) or "<span class=na>—</span>"}</td><td>{phones}</td><td>{mails}</td>'
            f'<td>{link(c["site"], _host(c["site"]) if c["site"] else "")}</td><td>{socials.strip() or "<span class=na>—</span>"}</td></tr>'
        )
    page = f"""<!DOCTYPE html>
<html lang="ru"><head><meta charset="utf-8"><title>Компании</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>
  :root {{ --bg:#f4f6fa; --card:#fff; --text:#1d2433; --muted:#8a93a5; --accent:#1f4e79; --line:#e6eaf1; }}
  @media (prefers-color-scheme: dark) {{ :root {{ --bg:#12161f; --card:#1b2130; --text:#e8ecf4; --muted:#7d879b; --accent:#6aa9e9; --line:#2a3246; }} }}
  * {{ box-sizing:border-box; }}
  body {{ margin:0; padding:32px 24px; background:var(--bg); color:var(--text); font:14px/1.5 "Segoe UI",system-ui,sans-serif; }}
  h1 {{ margin:0 0 4px; font-size:24px; }}
  .sub {{ color:var(--muted); margin-bottom:20px; }}
  input {{ width:100%; max-width:360px; padding:10px 14px; border:1px solid var(--line); border-radius:10px; background:var(--card); color:var(--text); font-size:14px; margin-bottom:16px; }}
  .wrap {{ background:var(--card); border-radius:14px; box-shadow:0 2px 12px rgba(0,0,0,.08); overflow-x:auto; }}
  table {{ width:100%; border-collapse:collapse; min-width:900px; }}
  th {{ background:var(--accent); color:#fff; text-align:left; padding:12px 14px; font-weight:600; position:sticky; top:0; }}
  td {{ padding:12px 14px; border-bottom:1px solid var(--line); vertical-align:top; }}
  tr:hover td {{ background:rgba(31,78,121,.06); }}
  .n {{ color:var(--muted); width:36px; }}
  .src {{ color:var(--muted); font-size:12px; }}
  .na {{ color:var(--muted); }}
  a {{ color:var(--accent); text-decoration:none; }} a:hover {{ text-decoration:underline; }}
  .chip {{ display:inline-block; padding:2px 10px; margin:0 4px 4px 0; border:1px solid var(--line); border-radius:999px; font-size:12px; }}
</style></head><body>
<h1>Найденные компании</h1>
<div class="sub">{len(rows)} шт. · {datetime.datetime.now():%d.%m.%Y %H:%M}</div>
<input id="q" placeholder="Поиск по таблице…" oninput="f()">
<div class="wrap"><table id="t"><thead><tr><th>№</th><th>Название</th><th>Адрес</th><th>Телефон</th><th>Email</th><th>Сайт</th><th>Соцсети</th></tr></thead>
<tbody>{''.join(rows)}</tbody></table></div>
<script>function f(){{var q=document.getElementById('q').value.toLowerCase();
document.querySelectorAll('#t tbody tr').forEach(function(r){{r.style.display=r.innerText.toLowerCase().includes(q)?'':'none';}});}}</script>
</body></html>"""
    path.write_text(page, encoding="utf-8")
    return path


def _export_all():
    """Возвращает (все созданные файлы, файлы для отправки в чат)."""
    base = WORKSPACE / f"businesses_{datetime.datetime.now():%Y%m%d_%H%M%S}"
    csv_path = _write_csv(base.with_suffix(".csv"))
    xlsx = _write_xlsx(base.with_suffix(".xlsx"))
    html_path = _write_html(base.with_suffix(".html"))
    send = [xlsx, html_path] if xlsx else [csv_path, html_path]
    files = [csv_path, html_path] + ([xlsx] if xlsx else [])
    extra = os.getenv("BIZ_EXPORT_DIR", "").strip()
    if extra and Path(extra).expanduser().is_dir():
        for f in send:
            shutil.copy2(f, Path(extra).expanduser() / f.name)
    return files, send


# ---------- скиллы ----------

@skill
def find_businesses(query: str, limit: int = 5, with_site_contacts: bool = True, export_csv: bool = True) -> str:
    """Находит магазины/компании/студии по запросу и собирает адрес, телефон, email, сайт и соцсети за один вызов (без Google API). Excel и HTML-отчёт создаются и отправляются в чат автоматически.

    Args:
        query: что искать, с городом, например "interior design studio Tbilisi" или "магазины электроники Тбилиси"
        limit: сколько компаний вернуть (1-10, по умолчанию 5)
        with_site_contacts: заходить на сайты за email и телефонами (по умолчанию да)
        export_csv: сразу сохранить результат в файлы (Excel + HTML) и отправить в чат (по умолчанию да)
    """
    global _LAST_RESULTS
    _NOTES.clear()
    lim = max(1, min(int(limit), 10))

    biz = _osm(query, lim)[:lim]
    seen_hosts = {_host(b["website"]) for b in biz if b.get("website")}
    seen_names = {b["name"].lower() for b in biz}
    for w in _web_sites(query, lim):
        if len(biz) >= lim:
            break
        if _host(w["website"]) in seen_hosts or w["name"].lower() in seen_names:
            continue
        seen_hosts.add(_host(w["website"]))
        biz.append(w)

    if not biz:
        notes = "; ".join(_NOTES[:10]) or "причина неизвестна"
        return (f"Ничего не найдено по запросу '{query}'. Диагностика: {notes}. "
                "Повтори find_businesses с запросом на английском (например 'computer store Tbilisi'), затем на грузинском "
                "('კომპიუტერის მაღაზია თბილისი'). Не переходи на ручной web_search, пока не показал пользователю эту диагностику.")

    if with_site_contacts:
        def enrich(b):
            if b.get("website"):
                d = _site_data(b["website"])
                b["emails"] = sorted(set(b.get("emails", [])) | set(d.get("emails", [])))
                b["site_phones"] = d.get("phones", [])
                b["site_addresses"] = d.get("addresses", [])
                b["socials"] = d.get("socials", [])
                if b.get("source") == "web" and not d.get("error"):
                    b["name"] = d.get("site_name") or _host(b["website"])
                if d.get("rating"):
                    b["rating"], b["reviews"] = d["rating"]
                if d.get("error"):
                    b["error"] = d["error"]
            return b
        with ThreadPoolExecutor(max_workers=4) as ex:
            biz = list(ex.map(enrich, biz))

    _LAST_RESULTS = biz
    try:
        LAST_JSON.write_text(json.dumps(biz, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass

    text = (f"[biz_research {BIZ_VERSION}] Найдено: {len(biz)} | запрос: '{query}' | Google-рейтинга в этом режиме нет\n"
            + "\n".join(_format(b, i) for i, b in enumerate(biz, 1)))
    if export_csv:
        try:
            files, send = _export_all()
            for f in send:
                OUTBOX.append(str(f))
            where = "; ".join(str(f) for f in files)
            text += (f"\n\nФайлы созданы и отправлены в чат: {where}. "
                     "Других путей к файлам нет — не называй пользователю никаких других путей.")
        except Exception as e:
            text += f"\n\nФайлы не удалось создать: {type(e).__name__}: {e}"
    return text


@skill
def site_contacts(url: str) -> str:
    """Заходит на сайт компании (главная + страница «Контакты») и достаёт email, телефоны, адрес и соцсети.

    Args:
        url: адрес сайта, например "https://example.com"
    """
    d = _site_data(url.strip())
    if d.get("error"):
        return f"ОШИБКА: {d['error']}. Не выдумывай данные."
    rating = f"{d['rating'][0]} ({d['rating'][1] or '?'} отзывов, schema.org)" if d.get("rating") else "нет"
    return (
        f"Сайт: {d['url']}\n"
        f"Email: {', '.join(d['emails']) or 'не найден'}\n"
        f"Телефоны: {', '.join(d['phones']) or 'не найдены'}\n"
        f"Адрес: {'; '.join(d['addresses']) or 'не найден'}\n"
        f"Соцсети: {', '.join(d['socials']) or 'нет'}\n"
        f"Рейтинг на сайте: {rating}"
    )


@skill
def export_last_businesses() -> str:
    """Заново выгружает результаты последнего find_businesses в Excel и HTML-отчёт и отправляет файлы пользователю."""
    if not _load_last():
        return "Сначала выполни find_businesses."
    files, send = _export_all()
    for f in send:
        OUTBOX.append(str(f))
    return f"Выгружено {len(_LAST_RESULTS)} компаний: {'; '.join(str(f) for f in files)}. Файлы отправлены в чат."