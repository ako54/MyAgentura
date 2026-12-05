"""Извлечение текста из документов: txt/md/код, PDF, DOCX, XLSX, CSV, HTML."""
from __future__ import annotations

import re
from pathlib import Path

TEXT_EXT = {".txt", ".md", ".py", ".js", ".ts", ".json", ".csv", ".log", ".ini", ".cfg", ".yaml", ".yml", ".toml",
            ".xml", ".sql", ".bat", ".ps1", ".sh", ".c", ".cpp", ".h", ".java", ".cs", ".go", ".rs", ".php", ".rb",
            ".css", ".tsx", ".jsx", ".kt", ".swift"}
DOC_EXT = {".pdf", ".docx", ".xlsx", ".html", ".htm"}
SUPPORTED = TEXT_EXT | DOC_EXT


def read_any(path: str | Path, max_chars: int = 2_000_000) -> str:
    p = Path(path)
    ext = p.suffix.lower()
    if ext == ".pdf":
        from pypdf import PdfReader
        reader = PdfReader(str(p))
        parts = []
        for i, page in enumerate(reader.pages, 1):
            t = page.extract_text() or ""
            if t.strip():
                parts.append(f"[стр. {i}]\n{t}")
            if sum(map(len, parts)) > max_chars:
                break
        text = "\n".join(parts)
        if not text.strip():
            raise ValueError("в PDF нет текстового слоя (скан). Открой его и сделай скриншот — модель прочитает глазами")
        return text
    if ext == ".docx":
        import docx
        d = docx.Document(str(p))
        parts = [para.text for para in d.paragraphs if para.text.strip()]
        for table in d.tables:
            for row in table.rows:
                parts.append(" | ".join(c.text.strip() for c in row.cells))
        return "\n".join(parts)[:max_chars]
    if ext == ".xlsx":
        from openpyxl import load_workbook
        wb = load_workbook(p, read_only=True, data_only=True)
        out = []
        for ws in wb.worksheets:
            out.append(f"## Лист {ws.title}")
            for i, row in enumerate(ws.iter_rows(values_only=True)):
                if i >= 2000:
                    out.append("…")
                    break
                if any(c is not None for c in row):
                    out.append(" | ".join("" if c is None else str(c) for c in row))
        return "\n".join(out)[:max_chars]
    if ext in (".html", ".htm"):
        raw = p.read_text(encoding="utf-8", errors="replace")
        try:
            from bs4 import BeautifulSoup
            soup = BeautifulSoup(raw, "lxml")
            for t in soup(["script", "style", "noscript"]):
                t.decompose()
            return soup.get_text("\n", strip=True)[:max_chars]
        except ImportError:
            return re.sub(r"<[^>]+>", " ", raw)[:max_chars]
    if ext in TEXT_EXT or not ext:
        return p.read_text(encoding="utf-8", errors="replace")[:max_chars]
    raise ValueError(f"формат {ext} не поддерживается. Поддерживаются: {', '.join(sorted(SUPPORTED))}")
