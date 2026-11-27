#!/usr/bin/env bash
# Перезапуск бота в цикле: падение процесса не останавливает сервис.
# Использование: ./run.sh   (токен — в .env)
set -u
cd "$(dirname "$0")"
while true; do
    uv run src/bot.py
    echo "Бот остановлен; перезапуск через 5 секунд..."
    sleep 5
done
