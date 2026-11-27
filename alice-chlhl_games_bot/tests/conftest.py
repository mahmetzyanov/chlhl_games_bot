# -*- coding: utf-8 -*-
"""Общие фикстуры тестов.

Модули src/ импортируются как top-level (bot, scraper, database) — так же,
как их импортирует бот при запуске ``uv run src/bot.py``. Тесты в сеть не
ходят: парсинг — на HTML-фикстурах, БД — во временных файлах.
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

FIXTURES = Path(__file__).parent / "fixtures"


def fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")
