#!/usr/bin/env python3
"""Сторож бота: запускает tg_bot.py и сам поднимает его, если он упал или завис. Запуск: python run_bot.py

Что делает:
  * бот завершился с ошибкой — перезапуск (пауза растёт 5 → 10 → 30 → 60 с, если падает подряд);
  * бот завис (не обновлял workspace/heartbeat.txt дольше HANG_SECONDS) — убить и перезапустить;
  * Ollama не отвечает — запустить её заново;
  * после восстановления — сообщение владельцу в Telegram с причиной и последними ошибками;
  * второй экземпляр сторожа не запустится (иначе Telegram выдаёт 409 Conflict).
Остановка — Ctrl+C (бот тоже остановится).
"""
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import requests

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE))
os.environ["LOG_PREFIX"] = "supervisor"        # свои файлы логов: supervisor.log / supervisor_errors.log
from core import config  # noqa: E402  (загружает .env)
from core.log import LOG_DIR, log  # noqa: E402

HEARTBEAT = config.WORKSPACE / "heartbeat.txt"
LOCK = config.WORKSPACE / "run_bot.lock"
HANG_SECONDS = config.env_int("HANG_SECONDS", 300)       # long polling обновляет пульс минимум раз в ~60 с
STABLE_SECONDS = 600                                      # проработал столько — счётчик падений сбрасывается
BACKOFF = [5, 10, 30, 60]
TOKEN = config.env_str("TG_TOKEN")
OWNERS = [x for x in (config.env_str("TG_ALLOWED_IDS") or config.env_str("TG_ALLOWED_USERS")).replace(" ", "").split(",")
          if x.lstrip("-").isdigit()]


def notify(text: str):
    if not TOKEN:
        return
    for chat in OWNERS:
        try:
            requests.post(f"https://api.telegram.org/bot{TOKEN}/sendMessage",
                          json={"chat_id": int(chat), "text": text[:4000]}, timeout=20)
        except Exception as e:
            log.warning(f"[сторож] не смог отправить уведомление: {type(e).__name__}")


def last_errors(n: int = 12) -> str:
    p = LOG_DIR / "errors.log"
    if not p.exists():
        return ""
    lines = p.read_text(encoding="utf-8", errors="replace").splitlines()[-n:]
    return "\n".join(lines)[-1500:]


# ---------------- один экземпляр ----------------
def acquire_lock() -> bool:
    try:
        import psutil
    except ImportError:
        psutil = None
    if LOCK.exists():
        try:
            pid = int(LOCK.read_text().strip())
            if psutil and psutil.pid_exists(pid) and "run_bot" in " ".join(psutil.Process(pid).cmdline()):
                return False
        except Exception:
            pass
    LOCK.write_text(str(os.getpid()))
    return True


# ---------------- Ollama ----------------
def ollama_alive() -> bool:
    try:
        return requests.get(f"{config.OLLAMA_URL}/api/tags", timeout=5).status_code == 200
    except Exception:
        return False


def start_ollama():
    app = Path(os.getenv("LOCALAPPDATA", "")) / "Programs" / "Ollama" / "ollama app.exe"
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "DETACHED_PROCESS", 0)
    try:
        if app.exists():
            subprocess.Popen([str(app)], creationflags=flags)
        elif shutil.which("ollama"):
            subprocess.Popen(["ollama", "serve"], creationflags=flags,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        log.warning("[сторож] Ollama не отвечала — запускаю")
    except Exception:
        log.exception("[сторож] не удалось запустить Ollama")


# ---------------- бот ----------------
def start_bot() -> subprocess.Popen:
    HEARTBEAT.write_text(str(time.time()))
    env = dict(os.environ, PYTHONUTF8="1", PYTHONIOENCODING="utf-8", AGENT_SUPERVISED="1")
    script = os.getenv("BOT_SCRIPT", str(BASE / "tg_bot.py"))
    return subprocess.Popen([sys.executable, script], cwd=BASE, env=env)


def heartbeat_age() -> float:
    try:
        return time.time() - float(HEARTBEAT.read_text().strip())
    except Exception:
        return 0.0


def stop(proc: subprocess.Popen):
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(15)
        except subprocess.TimeoutExpired:
            proc.kill()


def main():
    if not acquire_lock():
        print("Сторож уже запущен (workspace/run_bot.lock). Второй экземпляр не нужен.")
        return
    log.info("[сторож] старт")
    fails, ollama_down = 0, 0
    proc = start_bot()
    started = time.time()
    try:
        while True:
            time.sleep(10)
            reason = None
            code = proc.poll()
            if code is not None:
                reason = f"бот завершился с кодом {code}"
            elif heartbeat_age() > HANG_SECONDS:
                reason = f"бот завис (нет пульса {int(heartbeat_age())} с)"
                stop(proc)

            if int(time.time()) % 60 < 10:          # Ollama проверяем примерно раз в минуту
                ollama_down = 0 if ollama_alive() else ollama_down + 1
                if ollama_down == 2:
                    start_ollama()
                    notify("♻️ Ollama не отвечала — перезапустил её.")

            if not reason:
                if time.time() - started > STABLE_SECONDS:
                    fails = 0
                continue

            fails += 1
            pause = BACKOFF[min(fails - 1, len(BACKOFF) - 1)]
            log.error(f"[сторож] {reason}; перезапуск через {pause} с (падение №{fails} подряд)")
            errs = last_errors()
            notify(f"♻️ Бот перезапускается: {reason}. Падение №{fails} подряд, пауза {pause} с."
                   + (f"\n\nПоследние ошибки:\n{errs}" if errs else ""))
            time.sleep(pause)
            proc = start_bot()
            started = time.time()
    except KeyboardInterrupt:
        log.info("[сторож] остановка по Ctrl+C")
    finally:
        stop(proc)
        LOCK.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
