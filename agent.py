#!/usr/bin/env python3
"""Консольный режим агента. Запуск: python agent.py   (Telegram-бот: python tg_bot.py)"""
import sys

import core
from core import config, context, session, skills, tools
from core.agent import Agent

HELP = "Команды: /skills /tools /memory /reset /reload /exit"


def main():
    from core.log import LOG_DIR, set_console_level
    core.start()
    set_console_level("WARNING")    # в консоли — только проблемы; всё подробно пишется в workspace/logs
    print(f"Логи: {LOG_DIR}")
    agent = Agent()
    sess = session.get(0)
    context.set_chat(0)

    def run_scheduled(chat_id, prompt):
        context.set_chat(0)
        return agent.run(session.Session(0), prompt)
    core.scheduler.runner = run_scheduled
    print(f"\n{config.AGENT_NAME} готов. {HELP}\n")

    def show_step(name, args, out):
        print(f"  · {name} → {out.splitlines()[0][:110] if out else ''}")

    def show_files():
        for f in context.OUTBOX.drain():
            print(f"  [файл] {f}")

    while True:
        try:
            text = input("ты> ").strip()
        except (KeyboardInterrupt, EOFError):
            break
        if not text:
            continue
        cmd = text.lower()
        if cmd in ("/exit", "/quit"):
            break
        if cmd == "/reset":
            sess.reset()
            session.save_all()
            print("История очищена.\n")
            continue
        if cmd == "/skills":
            print(skills.catalog() or "Скиллов нет.", "\n")
            continue
        if cmd == "/tools":
            for t in tools.REGISTRY.values():
                print(f"  {t.group:6} {t.name}{' ⚠' if t.dangerous else ''}")
            print()
            continue
        if cmd == "/memory":
            print(core.memory.for_prompt("", 10000) or "Память пуста.", "\n")
            continue
        if cmd == "/reload":
            core.boot(False)
            print(f"Перезагружено: {len(tools.REGISTRY)} инструментов, {len(skills.SKILLS)} скиллов.\n")
            continue
        try:
            answer = agent.run(sess, text, on_step=show_step, on_files=show_files)
            print(f"\n{config.AGENT_NAME.lower()}> {answer}\n")
            agent.compact(sess)
            session.save_all()
        except Exception as e:
            print(f"\n[ошибка] {type(e).__name__}: {e}\n")


if __name__ == "__main__":
    sys.exit(main())
