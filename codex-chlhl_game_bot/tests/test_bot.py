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
            "division_name": "Любитель-А",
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
    assert "🏆 Любитель-А" in card
    assert "5 декабря, 20:15" in card
    assert "🏟 Академия хоккея Трактор" in card
    assert "📍 Челябинск, ул. Академика Макеева, 39" in card


def test_format_match_card_played():
    card = format_match_card(make_match_row(score1=5, score2=2), played=True)
    assert "— 5:2" in card
    assert "20:15" in card and "📍 Челябинск" in card
    assert "🏆 Любитель-А" in card
    assert "5 декабря" in card


def test_format_match_card_escapes_html():
    card = format_match_card(make_match_row(team1_name="<b>Тег</b>", division_name="<Лига>",
                                           address="А & Б"), played=False)
    assert "<b>Тег</b>" not in card
    assert "&lt;b&gt;Тег&lt;/b&gt;" in card
    assert "🏆 &lt;Лига&gt;" in card and "📍 А &amp; Б" in card


def test_format_match_card_handles_unknown_fields_and_zero_score():
    row = make_match_row(date=None, time=None, stadium=None, address=None,
                         score1=0, score2=0)
    card = format_match_card(row, played=True)
    assert "— 0:0" in card
    assert "📅 Уточняется, Уточняется" in card
    assert "🏟 Уточняется" in card and "📍 Уточняется" in card


def test_format_date_iso_non_iso_passthrough():
    assert format_date_iso("2026-12-05") == "5 декабря"
    assert format_date_iso("") == ""
    assert format_date_iso("какой-то текст") == "какой-то текст"


# ----------------------------------------------------------------- клавиатуры

def test_main_menu_kb_sections():
    kb = main_menu_kb()
    callbacks = [btn.callback_data for row in kb.inline_keyboard for btn in row]
    assert callbacks == ["menu_future", "menu_past", "menu_standings", "menu_subs"]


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


def test_list_keyboard_pages_keep_items_reachable():
    items = [(i, f'Команда {i}') for i in range(25)]
    kb = list_kb('future_team', items, 'future_by_team', page=1, page_key='t:future_team_div:42')
    buttons = [button for row in kb.inline_keyboard for button in row]
    callbacks = {button.callback_data for button in buttons}
    assert 'future_team_10' in callbacks and 'future_team_19' in callbacks
    assert 'future_team_9' not in callbacks and 'future_team_20' not in callbacks
    assert 'listpage:t:future_team_div:42:0' in callbacks
    assert 'listpage:t:future_team_div:42:2' in callbacks


def test_match_pages_preserves_long_text_and_html_entities():
    import html
    import re
    long_name = ('<& 🏒>' * 1800) + 'КОНЕЦ'
    cards = [format_match_card(make_match_row(team1_name=long_name), False)]
    cards += [format_match_card(make_match_row(team1_name=f'Команда-{i}'), False) for i in range(12)]
    pages = bot.match_pages(cards)
    assert len(pages) > 3
    assert all(0 < len(page) <= bot.CHUNK_LIMIT for page in pages)
    assert all(len(page.encode('utf-16-le')) // 2 <= bot.CHUNK_LIMIT for page in pages)
    decoded = ''.join(html.unescape(re.sub(r'</?b>', '', page)) for page in pages)
    assert long_name in decoded
    assert all(f'Команда-{i}' in decoded for i in range(12))
    assert all(not re.search(r'&(?!amp;|lt;|gt;|quot;|#\d+;)', page) for page in pages)


async def test_my_subscriptions_pagination_and_last_page_deletion(monkeypatch):
    from types import SimpleNamespace
    subscriptions = [{'kind': 'team', 'chlhl_id': i, 'name': f'Команда {i}'} for i in range(21)]
    async def get_subs(conn, user_id):
        return list(subscriptions)
    async def set_sub(conn, user_id, kind, target, enabled):
        before = len(subscriptions)
        subscriptions[:] = [s for s in subscriptions if not (s['kind'] == kind and s['chlhl_id'] == target)]
        return len(subscriptions) != before
    monkeypatch.setattr(bot.db, 'get_user_subscriptions', get_subs)
    monkeypatch.setattr(bot.db, 'set_subscription', set_sub)
    monkeypatch.setattr(bot, 'db_conn', lambda: object())
    class FakeMessage:
        async def edit_text(self, text, **kwargs):
            self.text, self.keyboard = text, kwargs['reply_markup']
    class Callback:
        def __init__(self):
            self.from_user = SimpleNamespace(id=1)
            self.message = FakeMessage()
            self.answers = []
        async def answer(self, text=None, **kwargs): self.answers.append(text)
    callback = Callback()
    await bot.render_subs_list(callback, 1)
    buttons = [button for row in callback.message.keyboard.inline_keyboard for button in row]
    data = {button.callback_data for button in buttons}
    assert 'uns:t:10:1' in data and 'uns:t:19:1' in data
    assert 'mysubs:0' in data and 'mysubs:2' in data
    await bot.handle_unsub(callback, 'team', 20, page=2)
    data = {button.callback_data for row in callback.message.keyboard.inline_keyboard for button in row}
    assert 'uns:t:19:1' in data and 'mysubs:0' in data
    assert callback.answers == ['Подписка отменена']
    await bot.handle_unsub(callback, 'team', 20, page=2)
    assert callback.answers[-1] == 'Подписка уже отменена'


async def test_long_match_pages_are_reachable_in_display():
    from types import SimpleNamespace
    class Message:
        async def edit_text(self, text, **kwargs):
            self.text = text
            self.keyboard = kwargs['reply_markup']
    row = make_match_row(team1_name='🏒' * 5000 + 'финал')
    message = Message()
    callback = SimpleNamespace(message=message, data='future_div_123')
    contents = []
    page = 0
    while True:
        await bot.show_matches(callback, [row], False, 'future_by_div', page=page, origin='future_div_123')
        contents.append(message.text)
        buttons = [button.callback_data for line in message.keyboard.inline_keyboard for button in line]
        assert 'future_by_div' in buttons and 'menu_main' in buttons
        next_button = f'page:future_div_123:{page + 1}'
        if next_button not in buttons:
            break
        page += 1
    assert len(contents) > 1
    assert '🏒' * 5000 + 'финал' in ''.join(contents)
    assert all(len(content.encode('utf-16-le')) // 2 <= bot.CHUNK_LIMIT for content in contents)


async def test_team_navigation_preserves_selected_division_across_pages(monkeypatch):
    from types import SimpleNamespace
    shown = []
    async def get_team(conn, team_id): return {'division_chlhl_id': 999}
    async def get_matches(conn, team_id): return []
    async def show(callback, rows, played, back_to, page=0, origin=None):
        shown.append((back_to, page, origin))
    monkeypatch.setattr(bot, 'db_conn', lambda: object())
    monkeypatch.setattr(bot.db, 'get_team_by_chlhl_id', get_team)
    monkeypatch.setattr(bot.db, 'get_upcoming_by_team', get_matches)
    monkeypatch.setattr(bot, 'show_matches', show)
    class Callback:
        data = 'future_team_123:d456'
        message = SimpleNamespace()
        async def answer(self, *args, **kwargs): pass
    callback = Callback()
    await bot.cb_future_team(callback)
    assert shown[-1][0] == 'future_team_div_456'
    callback.data = 'page:future_team_123:d456:1'
    await bot.cb_match_page(callback)
    assert shown[-1] == ('future_team_div_456', 1, 'future_team_123:d456')
    kb = bot.list_kb('future_team', [(123, 'Команда')], 'future_by_team', division_context=456)
    assert kb.inline_keyboard[0][0].callback_data == 'future_team_123:d456'


async def test_subscription_team_keeps_original_division_context(monkeypatch):
    from types import SimpleNamespace
    shown = []
    async def get_team(conn, team_id): return {'division_chlhl_id': 999}
    async def set_sub(conn, user, kind, team, state): return True
    async def render(callback, division_id, **kwargs): shown.append(division_id)
    monkeypatch.setattr(bot, 'db_conn', lambda: object())
    monkeypatch.setattr(bot.db, 'get_team_by_chlhl_id', get_team)
    monkeypatch.setattr(bot.db, 'set_subscription', set_sub)
    monkeypatch.setattr(bot, 'show_subs_teams', render)
    class Callback:
        data = 'set_team_123_1:d456'
        from_user = SimpleNamespace(id=1)
        async def answer(self, *args, **kwargs): pass
    await bot.cb_set_subscription(Callback())
    assert shown == [456]


async def test_matches_show_loading_and_stale_status(monkeypatch):
    from types import SimpleNamespace
    class Message:
        async def edit_text(self, text, **kwargs): self.text = text
    message = Message()
    callback = SimpleNamespace(message=message, data='future_div_1')
    monkeypatch.setattr(bot, '_refresh_state', 'loading')
    await bot.show_matches(callback, [], False, 'future_by_div')
    assert 'Данные обновляются' in message.text
    monkeypatch.setattr(bot, '_refresh_state', 'failed')
    monkeypatch.setattr(bot, '_last_success', '2026-12-11T00:00:00+00:00')
    await bot.show_matches(callback, [make_match_row()], False, 'future_by_div')
    assert 'сохранённые данные' in message.text and '2026-12-11' in message.text


def test_hourly_scheduler_runs_at_start_of_every_local_hour():
    from datetime import datetime
    from zoneinfo import ZoneInfo
    scheduler = bot.create_scheduler(object())
    job = scheduler.get_job('hourly_update')
    zone = ZoneInfo('Asia/Yekaterinburg')
    previous = None
    now = datetime(2026, 12, 31, 23, 59, 59, tzinfo=zone)
    first = job.trigger.get_next_fire_time(previous, now)
    assert first == datetime(2027, 1, 1, 0, 0, tzinfo=zone)
    previous = first
    for hour in range(1, 24):
        following = job.trigger.get_next_fire_time(previous, previous)
        assert following == datetime(2027, 1, 1, hour, 0, tzinfo=zone)
        previous = following
    assert job.max_instances == 1 and job.coalesce is True
    assert job.misfire_grace_time == 300


async def test_overlapping_updates_are_skipped(monkeypatch):
    started = asyncio.Event()
    release = asyncio.Event()
    calls = []
    async def slow_scrape(with_status=False):
        calls.append(True)
        started.set()
        await release.wait()
        return [], [], [], set()
    monkeypatch.setattr(bot.scraper, 'run_scraper', slow_scrape)
    monkeypatch.setattr(bot, '_refresh_state', 'loading')
    first = asyncio.create_task(bot.update_data())
    try:
        await started.wait()
        await bot.update_data(bot=object())
        assert len(calls) == 1
    finally:
        release.set()
        await first


async def test_hourly_job_invokes_update_with_notifications(monkeypatch):
    calls = []
    async def update(fake_bot=None):
        calls.append(fake_bot)
    monkeypatch.setattr(bot, 'update_data', update)
    instance = object()
    scheduler = bot.create_scheduler(instance)
    await scheduler.get_job('hourly_update').func()
    assert calls == [instance]


async def test_standings_screen_pages_and_escapes(monkeypatch):
    from types import SimpleNamespace
    division = {'id': 1, 'name': 'Лига <А>'}
    rows = [{'position': i + 1, 'team_name': f'Команда & {i}', 'games': 8, 'wins': 6,
             'draws': 1, 'losses': 1, 'goals_for': 40, 'goals_against': 19,
             'points': 13, 'updated_at': '2026-12-11T12:00:00+00:00'} for i in range(21)]
    async def get_division(conn, source_id): return division
    async def get_rows(conn, division_id): return rows
    monkeypatch.setattr(bot, 'db_conn', lambda: object())
    monkeypatch.setattr(bot.db, 'get_division_by_chlhl_id', get_division)
    monkeypatch.setattr(bot.db, 'get_standings', get_rows)
    class Message:
        async def edit_text(self, text, **kwargs): self.text, self.keyboard = text, kwargs['reply_markup']
    msg = Message()
    callback = SimpleNamespace(message=msg)
    await bot.show_standings(callback, 7, 1)
    data = {b.callback_data for line in msg.keyboard.inline_keyboard for b in line}
    assert 'Лига &lt;А&gt;' in msg.text and 'Команда &amp; 10' in msg.text
    assert 'Игр: 8' in msg.text and 'Поб: 6' in msg.text and 'Нич: 1' in msg.text
    assert 'Пор: 1' in msg.text and 'Шай: 40:19' in msg.text and 'Очк: 13' in msg.text
    assert '11.12.2026 17:00' in msg.text
    assert {'standings_page:7:0', 'standings_page:7:2', 'menu_standings', 'menu_main'} <= data
