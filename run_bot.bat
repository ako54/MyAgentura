@echo off
rem Запуск бота со сторожем (сам перезапускается при падении). Остановка — Ctrl+C.
cd /d "%~dp0"
title MyAgent bot
python run_bot.py
pause
