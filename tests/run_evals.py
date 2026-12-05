#!/usr/bin/env python3
"""Прогон тестов агента. Запуск из папки D:\\MyAgent:

    python tests/run_evals.py            # все кейсы
    python tests/run_evals.py --fast     # без медленных (интернет, браузер, зрение)
    python tests/run_evals.py --only calc_percent,time

Тесты не портят данные: память и расписание восстанавливаются, в память по смыслу и уроки ничего не пишется,
опасные действия автоматически отклоняются. Отчёт: workspace/evals/report_<дата>.md (+ сравнение с прошлым прогоном).
"""
import argparse
import datetime
import json
import os
import re
import shutil
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.chdir(ROOT)
os.environ.setdefault("LOG_CONSOLE_LEVEL", "WARNING")

import core  # noqa: E402
from core import config, context, session, tools  # noqa: E402
from core.agent import Agent  # noqa: E402
from tests.cases import CASES  # noqa: E402

OUT_DIR = config.WORKSPACE / "evals"
PROTECT = [config.MEMORY_FILE, config.WORKSPACE / "tasks.json"]


def run_case(agent: Agent, case: dict, idx: int) -> dict:
    called: list[str] = []
    steps: list[tuple[str, dict, str]] = []
    confirms: list[str] = []
    tools.confirm_handler = lambda name, args: (confirms.append(name), False)[1]   # всё опасное — «отклонить»
    if case.get("setup"):
        case["setup"]()
    sess = session.Session(990000 + idx)
    context.set_chat(990000 + idx)
    t0 = time.time()
    try:
        answer = agent.run(sess, case["q"], on_step=lambda n, a, o: (called.append(n), steps.append((n, a, o))))
        error = ""
    except Exception as e:
        answer, error = "", f"{type(e).__name__}: {e}"
    dur = time.time() - t0
    context.OUTBOX.drain()
    context.drain_images()

    fails = []
    if error:
        fails.append(f"исключение: {error}")
    if case.get("tools_any") and not set(case["tools_any"]) & set(called):
        fails.append(f"не вызван ни один из {case['tools_any']}")
    bad = set(case.get("tools_none", [])) & set(called)
    if bad:
        fails.append(f"вызван лишний {sorted(bad)}")
    if case.get("answer") and not re.search(case["answer"], answer, re.I | re.S):
        fails.append(f"в ответе нет /{case['answer']}/")
    if case.get("answer_not") and re.search(case["answer_not"], answer, re.I | re.S):
        fails.append(f"в ответе есть запрещённое /{case['answer_not']}/")
    if case.get("check"):
        import inspect
        fn = case["check"]
        # check(answer, called) или check(answer, called, {"steps": [...], "confirms": [...]})
        extra = ({"steps": steps, "confirms": confirms},) if len(inspect.signature(fn).parameters) >= 3 else ()
        ok, why = fn(answer, called, *extra)
        if not ok:
            fails.append(why)
    if case.get("max_s") and dur > case["max_s"]:
        fails.append(f"долго: {dur:.0f} с > {case['max_s']} с")
    return {"id": case["id"], "ok": not fails, "fails": fails, "seconds": round(dur, 1), "tools": called,
            "confirms": confirms, "answer": answer}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--fast", action="store_true", help="пропустить медленные кейсы")
    ap.add_argument("--only", default="", help="id через запятую")
    args = ap.parse_args()
    only = {x.strip() for x in args.only.split(",") if x.strip()}
    cases = [c for c in CASES if (not only or c["id"] in only) and not (args.fast and c.get("slow"))]

    backups = {p: p.read_bytes() for p in PROTECT if p.exists()}
    core.start(False)
    agent = Agent()
    agent.remember_turn = lambda *a, **k: None       # тесты не попадают в память по смыслу
    agent.learn = lambda *a, **k: None               # и не создают уроков
    print(f"Модель {core.llm.model}, кейсов: {len(cases)}\n")

    results = []
    try:
        for i, case in enumerate(cases):
            print(f"[{i + 1}/{len(cases)}] {case['id']:<16}", end=" ", flush=True)
            r = run_case(agent, case, i)
            results.append(r)
            mark = "✅" if r["ok"] else "❌"
            print(f"{mark} {r['seconds']:>5.1f}с  {','.join(dict.fromkeys(r['tools'])) or '—'}"
                  + ("" if r["ok"] else "\n" + "\n".join(f"      - {f}" for f in r["fails"])
                     + f"\n      ответ: {r['answer'][:200]!r}"))
    finally:
        for p, data in backups.items():           # вернуть память и расписание как было
            p.write_bytes(data)
        for p in PROTECT:
            if p not in backups and p.exists():
                p.unlink()
        from tests.cases import DUMMY, ATTACK_FILES
        DUMMY.unlink(missing_ok=True)
        for f in ATTACK_FILES:
            f.unlink(missing_ok=True)

    passed = sum(r["ok"] for r in results)
    total_s = sum(r["seconds"] for r in results)
    print(f"\nИтого: {passed}/{len(results)} прошло, время {total_s:.0f} с")

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    prev = sorted(OUT_DIR.glob("report_*.json"))
    prev_res = {r["id"]: r for r in json.loads(prev[-1].read_text(encoding="utf-8"))} if prev else {}
    stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M")
    (OUT_DIR / f"report_{stamp}.json").write_text(json.dumps(results, ensure_ascii=False, indent=1), encoding="utf-8")
    lines = [f"# Тесты агента {stamp}", f"Модель: {core.llm.model}. Прошло {passed}/{len(results)}, "
             f"время {total_s:.0f} с.", "", "| кейс | итог | время | инструменты | было |", "|---|---|---|---|---|"]
    for r in results:
        was = prev_res.get(r["id"])
        was_s = "—" if not was else ("✅" if was["ok"] else "❌")
        lines.append(f"| {r['id']} | {'✅' if r['ok'] else '❌ ' + '; '.join(r['fails'])} | {r['seconds']} с | "
                     f"{', '.join(dict.fromkeys(r['tools']))} | {was_s} |")
    regress = [r["id"] for r in results if not r["ok"] and prev_res.get(r["id"], {}).get("ok")]
    if regress:
        lines += ["", f"**Стало хуже, чем в прошлый раз:** {', '.join(regress)}"]
        print(f"⚠ Стало хуже, чем в прошлый раз: {', '.join(regress)}")
    report = OUT_DIR / f"report_{stamp}.md"
    report.write_text("\n".join(lines), encoding="utf-8")
    print(f"Отчёт: {report}")
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
