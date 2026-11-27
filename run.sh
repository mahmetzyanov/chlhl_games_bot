#!/bin/bash

while true; do
  cd qwen-chlhl_games_bot
  uv run bot.py
  echo "Бот упал, перезапуск через 5 сек..." >&2
  sleep 5
done