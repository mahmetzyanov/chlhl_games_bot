# -*- coding: utf-8 -*-
"""Тесты интерфейсного слоя бота: клавиатуры, разбор кнопок, лимиты, логирование."""
import asyncio
import logging
import types

import pytest
from aiogram.exceptions import TelegramBadRequest

import bot
from bot import (chunk_cards, esc, format_date_iso, format_match_card,
                 list_kb, main_menu_kb, match_list_kb, parse_callback,
                 section_menu_kb, setup_logging)


def make_match_row(**kwargs):
    base = {"team1_name": "Урал", "team2_name": "Модерн Гласс",
            "date": "2026-12-05", "time": "20:15",
            "stadium": "Академия хоккея Трактор",
            "address": "Челябинск, ул. Академика Макеева, 39",
            "score1": None, "score2": None}
    base.update(kwargs)
    return base


# --------------------------------------------------------------- callback_data

def test_parse_callback_with_id():
    assert parse_callback("future_div_1067194") == ("future_div", 1067194)
    assert parse_callback("toggle_team_1277249") == ("toggle_team", 1277249)


def test_parse_callback_plain():
    assert parse_callback("menu_main") == ("menu_main", None)
    assert parse_callback("future_by_div") == ("future_by_div", None)


def test_parse_callback_unknown():
    assert parse_callback("") == ("", None)
    assert parse_callback("garbage!") == ("garbage!", None)


# ---------------------------------------------------------------- формат карты

def test_format_match_card_upcoming():
    card = format_match_card(make_match_row(), played=False)
    assert "<b>Урал – Модерн Гласс</b>" in card
    assert "5 декабря, 20:15" in card
    assert "🏟 Академия хоккея Трактор" in card
    assert "📍 Челябинск, ул. Академика Макеева, 39" in card


def test_format_match_card_played():
    card = format_match_card(make_match_row(score1=5, score2=2), played=True)
    assert "— 5:2" in card
    assert "20:15" not in card and "📍" not in card
    assert "5 декабря" in card


def test_format_match_card_escapes_html():
    card = format_match_card(make_match_row(team1_name="<b>Тег</b>"), played=False)
    assert "<b>Тег</b>" not in card
    assert "&lt;b&gt;Тег&lt;/b&gt;" in card


def test_format_date_iso_non_iso_passthrough():
    assert format_date_iso("2026-12-05") == "5 декабря"
    assert format_date_iso("") == ""
    assert format_date_iso("какой-то текст") == "какой-то текст"


# ----------------------------------------------------------------- клавиатуры

def test_main_menu_kb_three_sections():
    kb = main_menu_kb()
    callbacks = [btn.callback_data for row in kb.inline_keyboard for btn in row]
    assert callbacks == ["menu_future", "menu_past", "menu_subs"]


def test_section_menu_kb_has_back_and_main_menu():
    for section in ("future", "past"):
        kb = section_menu_kb(section)
        callbacks = [btn.callback_data for row in kb.inline_keyboard for btn in row]
        assert "menu_main" in callbacks                    # выход из любого раздела
        assert f"{section}_by_div" in callbacks            # фильтры раздела
        assert f"{section}_by_team" in callbacks
    kb = section_menu_kb("subs")
    callbacks = [btn.callback_data for row in kb.inline_keyboard for btn in row]
    assert {"subs_div", "subs_team", "subs_list", "menu_main"} <= set(callbacks)


def test_section_menu_kb_unknown_section():
    with pytest.raises(ValueError):
        section_menu_kb("nope")


def test_list_kb_builds_buttons_with_prefix():
    kb = list_kb("toggle_team_div", [(1067194, "Любитель-А")], back_to="menu_subs")
    texts = [btn.text for row in kb.inline_keyboard for btn in row]
    datas = [btn.callback_data for row in kb.inline_keyboard for btn in row]
    assert texts == ["Любитель-А", "⬅️ Назад", "⬅️ Главное меню"]
    assert datas == ["toggle_team_div_1067194", "menu_subs", "menu_main"]


def test_match_list_kb_back():
    kb = match_list_kb(back_to="future_by_div")
    datas = [btn.callback_data for row in kb.inline_keyboard for btn in row]
    assert datas == ["future_by_div", "menu_main"]


# ------------------------------------------------------------------ разбивка

def test_chunk_cards_splits_by_limit():
    cards = [f"Карточка {i}\n" + "x" * 1500 for i in range(5)]
    chunks = chunk_cards(cards)
    assert len(chunks) >= 3
    assert all(len(chunk) <= bot.CHUNK_LIMIT for chunk in chunks)
    assert sum(chunk.count("Карточка") for chunk in chunks) == 5


def test_chunk_cards_single_small():
    assert chunk_cards(["одна карточка"]) == ["одна карточка"]


def test_chunk_cards_empty():
    assert chunk_cards([]) == []


# ------------------------------------------------------------------ safe_edit

async def test_safe_edit_ignores_not_modified():
    calls = []

    class FakeMessage:
        async def edit_text(self, *args, **kwargs):
            raise TelegramBadRequest(None, "Bad Request: message is not modified")

        async def answer(self, *args, **kwargs):
            calls.append(args)

    await bot.safe_edit(FakeMessage(), "текст", None)
    assert calls == []  # тупик не упал, новое сообщение не отправлено


async def test_safe_edit_falls_back_on_too_long():
    calls = []

    class FakeMessage:
        async def edit_text(self, *args, **kwargs):
            raise TelegramBadRequest(None, "Bad Request: message is too long")

        async def answer(self, *args, **kwargs):
            calls.append(kwargs.get("text", args[0] if args else ""))

    long_text = "\n\n".join(["карточка"] * 2000)
    await bot.safe_edit(FakeMessage(), long_text, None)
    assert calls and all(len(part) <= 4096 for part in calls)
    assert sum(part.count("карточка") for part in calls) == 2000


# ------------------------------------------------------------- логирование

def test_setup_logging_disabled_by_default(tmp_path, monkeypatch):
    for key in ("LOG_FILE_ENABLED", "LOG_FILE", "LOG_LEVEL"):
        monkeypatch.delenv(key, raising=False)
    root = logging.getLogger()
    handlers_before = list(root.handlers)
    try:
        setup_logging()
        added = [h for h in root.handlers if h not in handlers_before]
        # файлов логов setup_logging не создал (у pytest свой /dev/null-хендлер)
        assert all(getattr(h, "baseFilename", None) in (None, "/dev/null")
                   for h in added)
        assert root.level == logging.INFO
    finally:
        for h in list(root.handlers):
            if h not in handlers_before:
                root.removeHandler(h)


def test_setup_logging_file_enabled(tmp_path, monkeypatch):
    log_file = tmp_path / "custom.log"
    monkeypatch.setenv("LOG_FILE_ENABLED", "true")
    monkeypatch.setenv("LOG_FILE", str(log_file))
    monkeypatch.setenv("LOG_LEVEL", "DEBUG")
    root = logging.getLogger()
    handlers_before = list(root.handlers)
    try:
        setup_logging()
        file_handlers = [h for h in root.handlers
                         if getattr(h, "baseFilename", None) == str(log_file)]
        assert len(file_handlers) == 1
        assert file_handlers[0].level == logging.DEBUG
        assert root.level == min(logging.INFO, logging.DEBUG)
        logging.getLogger("x").debug("в файл")
        assert log_file.exists()
    finally:
        for h in list(root.handlers):
            if h not in handlers_before:
                root.removeHandler(h)


def test_setup_logging_unknown_level_fallback(tmp_path, monkeypatch):
    monkeypatch.setenv("LOG_FILE_ENABLED", "1")
    monkeypatch.setenv("LOG_FILE", str(tmp_path / "fallback.log"))
    monkeypatch.setenv("LOG_LEVEL", "CHATTY")
    assert bot.parse_log_level("CHATTY") is None
    assert bot.parse_log_level("debug") == logging.DEBUG
    assert bot.parse_log_level("INFO") == logging.INFO


# ---------------------------------------------------------------------- run

def test_run_without_token_exits(monkeypatch, tmp_path):
    monkeypatch.setenv("BOT_TOKEN", "")
    monkeypatch.chdir(tmp_path)   # чтобы не подхватился чужой .env
    with pytest.raises(SystemExit):
        bot.run()


def test_run_with_placeholder_token_exits(monkeypatch, tmp_path):
    monkeypatch.setenv("BOT_TOKEN", "123456:ABC-DEF...")
    monkeypatch.chdir(tmp_path)
    with pytest.raises(SystemExit):
        bot.run()
