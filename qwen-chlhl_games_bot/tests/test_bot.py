from aiogram import types

import bot
import database as db


def test_format_date():
    assert bot.format_date("2026-10-22") == "22.10.2026"
    assert bot.format_date("не дата") == "не дата"
    assert bot.format_date(None) == ""


def test_esc():
    assert bot.esc("Разрядник & Мастер") == "Разрядник &amp; Мастер"
    assert bot.esc(None) == ""


def test_chunk_cards_splits_long_lists():
    header = "📅 <b>Предстоящие игры:</b>\n\n"
    card = "🏒 Команда А - Команда Б\n🗓 01.01.2026 ⏰ 22:00\n🏟 Стадион | 📍 Адрес\n"
    chunks = bot.chunk_cards(header, [card] * 100)
    assert len(chunks) > 1
    assert all(len(ch) <= 4000 for ch in chunks)
    assert sum(ch.count("🏒") for ch in chunks) == 100


def test_chunk_cards_short_list_single_chunk():
    chunks = bot.chunk_cards("📅\n\n", ["card1", "card2"])
    assert len(chunks) == 1
    assert "card1" in chunks[0] and "card2" in chunks[0]


def test_select_mappings_regression():
    # дефект №2: префикс/назад зависят от полного callback_data, а не последнего сегмента
    assert bot.DIV_SELECT['future_by_div'] == ('future_div', 'menu_future')
    assert bot.DIV_SELECT['past_by_div'] == ('past_div', 'menu_past')
    assert bot.DIV_SELECT['subs_div'] == ('toggle_div', 'menu_subs')
    assert bot.TEAM_SELECT['future_by_team'] == ('future_team_div', 'menu_future')
    assert bot.TEAM_SELECT['past_by_team'] == ('past_team_div', 'menu_past')
    assert bot.TEAM_SELECT['subs_team'] == ('toggle_team_div', 'menu_subs')


async def test_account_middleware_records_user(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_NAME", str(tmp_path / "test.db"))
    await db.init_db()
    user = types.User(id=222, username="petr", first_name="Petr", is_bot=False, language_code="ru")

    async def handler(event, data):
        return "handled"

    result = await bot.account_middleware(handler, object(), {"event_from_user": user})
    assert result == "handled"
    saved = await db.get_user(222)
    assert saved['username'] == "petr"
    assert saved['raw_json']
    events = await db.get_account_events(222)
    assert events[0]['event_type'] == 'first_connect'


async def test_account_middleware_skips_without_user(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_NAME", str(tmp_path / "test.db"))
    await db.init_db()

    async def handler(event, data):
        return "ok"

    result = await bot.account_middleware(handler, object(), {})
    assert result == "ok"