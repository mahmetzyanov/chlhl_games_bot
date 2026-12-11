# -*- coding: utf-8 -*-
"""Тесты логирования аккаунтов: middleware, события, идемпотентность."""
import asyncio
import types

from aiogram.types import User

import bot
import database as db
from bot import AccountLoggingMiddleware


async def init(path):
    return await db.connect(path)


async def call_middleware(middleware, user):
    calls = []

    async def handler(event, data):
        calls.append(event)

    await middleware(handler, object(), {"event_from_user": user})
    return calls


async def test_middleware_records_user_and_first_connect(tmp_path):
    conn = await init(tmp_path / "a.db")
    mw = AccountLoggingMiddleware(conn)
    user = User(id=1001, is_bot=False, first_name="Иван", username="ivan",
                language_code="ru")
    calls = await call_middleware(mw, user)
    assert len(calls) == 1  # обработка апдейта не прервана

    row = await db.get_user(conn, 1001)
    assert row["first_name"] == "Иван" and row["username"] == "ivan"
    assert row["language_code"] == "ru" and row["is_bot"] == 0
    assert row["raw_json"] and "Иван" in row["raw_json"]
    assert row["first_seen"] and row["last_seen"]

    events = await db.get_account_events(conn, 1001)
    assert [e["event_type"] for e in events] == ["first_connect"]
    await conn.close()


async def test_middleware_updates_last_seen_and_keeps_first_seen(tmp_path):
    conn = await init(tmp_path / "b.db")
    mw = AccountLoggingMiddleware(conn)
    user = User(id=1002, is_bot=False, first_name="Пётр")
    await call_middleware(mw, user)
    first = await db.get_user(conn, 1002)
    await call_middleware(mw, user)
    second = await db.get_user(conn, 1002)
    assert first["first_seen"] == second["first_seen"]
    assert second["last_seen"] >= first["last_seen"]
    events = await db.get_account_events(conn, 1002)
    assert [e["event_type"] for e in events] == ["first_connect"]  # один раз
    await conn.close()


async def test_middleware_skips_bots_and_updates_fields(tmp_path):
    conn = await init(tmp_path / "c.db")
    mw = AccountLoggingMiddleware(conn)
    other_bot = User(id=999, is_bot=True, first_name="Робот")
    await call_middleware(mw, other_bot)
    assert await db.get_user(conn, 999) is None

    user = User(id=1003, is_bot=False, first_name="Аня", username="old")
    await call_middleware(mw, user)
    updated = User(id=1003, is_bot=False, first_name="Аня", username="new")
    await call_middleware(mw, updated)
    row = await db.get_user(conn, 1003)
    assert row["username"] == "new"
    await conn.close()


async def test_middleware_survives_db_error(tmp_path):
    conn = await init(tmp_path / "d.db")
    mw = AccountLoggingMiddleware(conn)
    # «сломанный» пользователь: без model_dump — ошибка записи исключена,
    # но апдейт обязан дойти до хендлера
    broken = types.SimpleNamespace(id=1005, is_bot=False, first_name="Иван")
    calls = []

    async def handler(event, data):
        calls.append(event)

    await mw(handler, object(), {"event_from_user": broken})
    assert calls
    await conn.close()


async def test_middleware_concurrent_same_user(tmp_path):
    conn = await init(tmp_path / "e.db")
    mw = AccountLoggingMiddleware(conn)
    user = User(id=1004, is_bot=False, first_name="Иван")
    await asyncio.gather(*[call_middleware(mw, user) for _ in range(20)])
    rows = await (await conn.execute("SELECT COUNT(*) c FROM users")).fetchall()
    assert rows[0]["c"] == 1
    events = await db.get_account_events(conn, 1004)
    assert [e["event_type"] for e in events] == ["first_connect"]
    await conn.close()
