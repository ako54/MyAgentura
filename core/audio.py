"""Голос: конвертация любого аудио (ogg/opus из Telegram, mp3, m4a) в WAV 16 кГц и расшифровка самой gemma4.
Нужно: pip install av numpy

Живые записи с микрофона бывают тихими и шумными — поэтому громкость выравнивается, а при пустом
результате делается вторая попытка другим промптом. Последние голосовые сохраняются в workspace/inbox/voice
(для разбора проблем), подробности — в логе.
"""
from __future__ import annotations

import base64
import io
import re
import time
import wave

from . import config, llm
from .log import log, short

MAX_SECONDS = 180
VOICE_DIR = config.WORKSPACE / "inbox" / "voice"
KEEP_VOICES = 20


def decode(data: bytes):
    """Любой аудиоформат → numpy int16 mono 16 кГц."""
    import av
    import numpy as np
    chunks, total = [], 0
    with av.open(io.BytesIO(data)) as src:
        res = av.AudioResampler(format="s16", layout="mono", rate=16000)
        for frame in src.decode(src.streams.audio[0]):
            for f in res.resample(frame):
                chunks.append(np.frombuffer(bytes(f.planes[0])[:f.samples * 2], dtype=np.int16))
                total += f.samples
            if total > MAX_SECONDS * 16000:
                break
        for f in res.resample(None):
            chunks.append(np.frombuffer(bytes(f.planes[0])[:f.samples * 2], dtype=np.int16))
    return np.concatenate(chunks) if chunks else np.zeros(0, dtype=np.int16)


def normalize(pcm):
    """Убирает постоянную составляющую и поднимает громкость до пика ~ -1 dBFS (усиление не больше 30×)."""
    import numpy as np
    if not len(pcm):
        return pcm, 1.0
    x = pcm.astype(np.float32)
    x -= x.mean()
    peak = float(np.percentile(np.abs(x), 99.9)) or 1.0      # 99.9% — чтобы единичный щелчок не мешал
    gain = min(30.0, 0.89 * 32767 / peak)
    return np.clip(x * gain, -32767, 32767).astype(np.int16), gain


def to_wav(pcm) -> bytes:
    out = io.BytesIO()
    with wave.open(out, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(pcm.tobytes())
    return out.getvalue()


def to_wav16k(data: bytes) -> tuple[bytes, float]:
    """Совместимость: WAV 16 кГц (с выравниванием громкости) и длительность."""
    pcm, _ = normalize(decode(data))
    return to_wav(pcm), len(pcm) / 16000


def _save(data: bytes, ext: str = "ogg"):
    try:
        VOICE_DIR.mkdir(parents=True, exist_ok=True)
        p = VOICE_DIR / f"voice_{time.strftime('%Y%m%d_%H%M%S')}.{ext}"
        p.write_bytes(data)
        for old in sorted(VOICE_DIR.glob("voice_*"), key=lambda f: f.stat().st_mtime)[:-KEEP_VOICES]:
            old.unlink(missing_ok=True)
        return p
    except Exception:
        log.exception("Не удалось сохранить голосовое")
        return None


# Подобрано на реальных голосовых: короткие русские промпты вида «Расшифруй…» и system-сообщение заставляют
# gemma4 «не замечать» звук на коротких записях. Работают вопрос и английская инструкция в user-сообщении.
PROMPTS = [
    "Что дословно сказано в этом аудио? Ответь только самой фразой, без пояснений.",
    "Transcribe the speech in this audio verbatim, in its original language (usually Russian). "
    "Output only the transcript.",
    "Write down exactly the words spoken in this recording, in the original language. Only the words, nothing else.",
]
_EMPTY = re.compile(r"^\W*(\[?(тишина|silence|no speech|нет речи|пусто)\]?)?\W*$", re.I)
# модель иногда «не замечает» звук и отвечает отказом — это не расшифровка
_REFUSAL = re.compile(r"предостав|прикреп|загрузите|ссылк|не могу (выполнить|расшифр|прослуш)|не вижу (аудио|файл)|"
                      r"нет аудио|аудио ?файл|provide (an|the)|no audio|attach|upload|can(no|')t (hear|transcribe)|"
                      r"i'm sorry|sorry,|извините|к сожалению", re.I)
QUIET_DB = -45      # тише этого (RMS, dBFS) модель часто ошибается или додумывает
MIN_SECONDS = 4.0   # короткие записи дополняем тишиной — иначе модели мало «звуковых токенов» и она выдумывает


def pad(pcm, front: float = 1.0, min_total: float = MIN_SECONDS):
    import numpy as np
    x = np.concatenate([np.zeros(int(front * 16000), np.int16), pcm])
    need = int(min_total * 16000) - len(x)
    return np.concatenate([x, np.zeros(max(need, 8000), np.int16)])


def _ask(wav_b64: str, user: str) -> str:
    res = llm.chat([{"role": "user", "content": user, "images": [wav_b64]}], None,
                   think=False, num_predict=800, temperature=0.0)
    text = (res.get("content") or "").strip()
    return re.sub(r"^(расшифровка|transcript(ion)?)\s*:\s*", "", text.strip('"«» \n'), flags=re.I).strip()


def _valid(text: str) -> bool:
    return bool(text) and not _EMPTY.match(text) and not _REFUSAL.search(text)


def _norm(s: str) -> str:
    return re.sub(r"[^\w ]", "", s.lower().replace("ё", "е")).strip()


def _similar(a: str, b: str) -> float:
    from difflib import SequenceMatcher
    return SequenceMatcher(None, _norm(a), _norm(b)).ratio()


def transcribe(data: bytes, ext: str = "ogg") -> str:
    return transcribe_checked(data, ext)[0]


def transcribe_checked(data: bytes, ext: str = "ogg") -> tuple[str, bool]:
    """Возвращает (текст, уверенность).
    Запись расшифровывается разными промптами; уверены, если два варианта совпали (модель не выдумывает
    одну и ту же фразу дважды). Не совпали или запись слишком тихая — не уверены, выполнять как команду нельзя."""
    import numpy as np
    saved = _save(data, ext)
    raw = decode(data)
    dur = len(raw) / 16000
    if not len(raw):
        log.warning(f"Голосовое: не удалось декодировать звук ({len(data)} байт, файл {saved})")
        return "", False
    rms = float(np.sqrt(np.mean(raw.astype(np.float32) ** 2)))
    db = 20 * np.log10(max(rms, 1) / 32767)
    pcm, gain = normalize(raw)
    log.info(f"Голосовое: {dur:.1f}с, громкость {db:.0f} dBFS, усиление ×{gain:.1f}, файл {saved}")
    if dur < 0.3:
        return "", False
    wav_b64 = base64.b64encode(to_wav(pad(pcm))).decode()

    got: list[str] = []
    for i, prompt in enumerate(PROMPTS, 1):
        t0 = time.time()
        text = _ask(wav_b64, prompt)
        ok = _valid(text)
        log.info(f"Голосовое: вариант {i} за {time.time() - t0:.1f}с{'' if ok else ' (отброшен)'}: {short(text, 300)!r}")
        if not ok:
            continue
        for prev in got:
            if _similar(prev, text) >= 0.75:
                sure = bool(db > QUIET_DB)
                best = prev     # более ранний промпт точнее сохраняет форму слов («Найди», а не «Найти»)
                if not sure:
                    log.warning(f"Голосовое: совпало, но запись очень тихая ({db:.0f} dBFS): {short(best, 200)}")
                return best, sure
        got.append(text)
        if i >= 2 and len(got) == 0:
            break
    if got:
        log.warning(f"Голосовое: варианты не совпали ({dur:.1f}с, {db:.0f} dBFS): {got}")
        return got[0], False
    log.warning(f"Голосовое не распознано ({dur:.1f}с, {db:.0f} dBFS), файл {saved}")
    return "", False
