# -*- coding: utf-8 -*-
"""Сквозной тест: фикстуры HTML → БД → выборки → получатели уведомлений."""
import scraper
import database as db
from conftest import fixture


async def test_full_pipeline_from_fixtures(tmp_path):
    conn = await db.connect(tmp_path / "it.db")

    # 1. Скрапинг на фикстурах (дата нормализуется относительно 2026-11-28)
    from datetime import date
    today = date(2026, 11, 28)
    divisions = scraper.parse_divisions(fixture("main.html"))
    teams = scraper.parse_teams_html(fixture("teams.html"), 1067194)
    matches = scraper.parse_matches_list_html(fixture("division.html"), 1067194,
                                              today=today)
    details = scraper.parse_match_details_html(fixture("match.html"))
    for m in matches:
        m.team1_id, m.team2_id = details["team1_id"], details["team2_id"]
        m.stadium, m.address = details["stadium"], details["address"]

    # 2. Сохранение
    await db.save_divisions(conn, [d.__dict__ for d in divisions])
    await db.save_teams(conn, [t.__dict__ for t in teams])
    new_matches = await db.save_matches(conn, [m.__dict__ for m in matches])

    # 3. Данные в БД
    divisions_db = await db.get_divisions(conn)
    assert {d["name"] for d in divisions_db} == {
        "Любитель-А", "Любитель-Б", "Прогресс", "Прогресс-А", "Прогресс-Б",
        "Дебютант", "Разрядник & Мастер"}
    teams_db = await db.get_teams_by_division(
        conn, (await db.get_division_by_chlhl_id(conn, 1067194))["id"])
    assert len(teams_db) == 3
    upcoming = await db.get_upcoming_by_division(
        conn, (await db.get_division_by_chlhl_id(conn, 1067194))["id"])
    assert len(upcoming) == 2 and all(r["stadium"] == "Академия хоккея Трактор"
                                      for r in upcoming)
    # 4. Новые предстоящие — для уведомлений
    assert {m["chlhl_id"] for m in new_matches} == {5975999, 5976000}

    # 5. Подписчики нового матча: дивизион + обе команды, без дублей
    await db.toggle_subscription(conn, 1, "division", 1067194, "Любитель-А")
    await db.toggle_subscription(conn, 2, "team", 1277249, "Урал")
    await db.toggle_subscription(conn, 2, "division", 1067194, "Любитель-А")
    await db.toggle_subscription(conn, 3, "team", 1410309, "Модерн Гласс")
    users = await db.get_subscribers_for_match(conn, 1067194, 1277249, 1410309)
    assert users == {1, 2, 3}

    # 6. Повторный прогон не меняет «новизну» и не создаёт дублей
    assert await db.save_matches(conn, [m.__dict__ for m in matches]) == []
    await conn.close()


async def test_dates_iso_in_database(tmp_path):
    from datetime import date
    conn = await db.connect(tmp_path / "iso.db")
    division = {"chlhl_id": 1067194, "name": "Любитель-А", "url": None}
    await db.save_divisions(conn, [division])
    matches = scraper.parse_matches_list_html(fixture("division.html"), 1067194,
                                              today=date(2026, 11, 28))
    await db.save_matches(conn, [m.__dict__ for m in matches])
    rows = await (await conn.execute("SELECT date FROM matches")).fetchall()
    for row in rows:
        assert len(row["date"]) == 10 and row["date"][4] == "-"
    await conn.close()


async def test_bot_module_imports_clean():
    """Импорт bot не тянет сеть и не требует токена."""
    import bot  # noqa: F401


async def test_delivery_queue_rechecks_subscription(tmp_path, monkeypatch):
    import bot
    path = tmp_path / 'queue.db'
    conn = await db.connect(path)
    division = {'chlhl_id': 7, 'name': 'Лига', 'url': 'https://chlhl.ru/tournament/7'}
    await db.save_divisions(conn, [division])
    await db.toggle_subscription(conn, 123, 'division', 7, 'Лига')
    match = {'chlhl_id': 1, 'division_chlhl_id': 7, 'team1_name': 'A', 'team2_name': 'B', 'is_played': False}
    await db.save_matches(conn, [], successful_divisions={7})
    await db.save_matches(conn, [match], successful_divisions={7}, notify=True)
    await db.toggle_subscription(conn, 123, 'division', 7, 'Лига')
    await conn.close()
    original_connect = db.connect
    async def open_test_db():
        return await original_connect(path)
    monkeypatch.setattr(db, 'connect', open_test_db)
    class FakeBot:
        async def send_message(self, *args, **kwargs):
            raise AssertionError('Cancelled subscription received a notification')
    await bot.deliver_pending(FakeBot())
    conn = await original_connect(path)
    row = await (await conn.execute('SELECT status FROM notification_deliveries')).fetchone()
    assert row['status'] == 'cancelled'
    await conn.close()


async def test_message_and_notification_flow_without_network(tmp_path, monkeypatch):
    import bot
    from types import SimpleNamespace
    path = tmp_path / 'flow.db'
    conn = await db.connect(path)
    bot.set_conn(conn)
    await db.upsert_user(conn, 123, first_name='Пользователь')
    await db.save_divisions(conn, [{'chlhl_id': 7, 'name': 'Лига', 'url': 'https://chlhl.ru/tournament/7'}])
    await db.set_subscription(conn, 123, 'division', 7, True)
    await db.save_matches(conn, [], successful_divisions={7})
    match = {'chlhl_id': 1, 'division_chlhl_id': 7, 'team1_name': 'А', 'team2_name': 'Б', 'date': '2026-12-30', 'time': '19:00', 'is_played': False}
    await db.save_matches(conn, [match], successful_divisions={7}, notify=True)
    class FakeMessage:
        text = None
        async def edit_text(self, text, **kwargs): self.text = text
    message = FakeMessage()
    callback = SimpleNamespace(message=message, data='future_div_7')
    division = await db.get_division_by_chlhl_id(conn, 7)
    rows = await db.get_upcoming_by_division(conn, division['id'])
    await bot.show_matches(callback, rows, False, 'future_by_div')
    assert 'А' in message.text and 'Б' in message.text
    original_connect = db.connect
    async def open_test_db(): return await original_connect(path)
    monkeypatch.setattr(db, 'connect', open_test_db)
    class FakeBot:
        sent = []
        async def send_message(self, user_id, text, **kwargs): self.sent.append((user_id, text))
    fake = FakeBot()
    await bot.deliver_pending(fake)
    await bot.deliver_pending(fake)
    assert len(fake.sent) == 1 and fake.sent[0][0] == 123 and 'А' in fake.sent[0][1]
    row = await (await conn.execute('SELECT status, attempts FROM notification_deliveries')).fetchone()
    assert row['status'] == 'sent' and row['attempts'] == 1
    await conn.close()
    bot.set_conn(None)


async def test_rate_limit_defers_all_pending_deliveries(tmp_path, monkeypatch):
    import bot
    from aiogram.exceptions import TelegramRetryAfter
    path = tmp_path / 'rate-limit.db'
    original_connect = db.connect
    conn = await original_connect(path)
    try:
        await db.save_divisions(conn, [{'chlhl_id': 7, 'name': 'Лига', 'url': 'https://chlhl.ru/'}])
        for user in (123, 456):
            await db.set_subscription(conn, user, 'division', 7, True)
        await db.save_matches(conn, [], successful_divisions={7})
        await db.save_matches(conn, [{'chlhl_id': 1, 'division_chlhl_id': 7,
            'team1_name': 'А', 'team2_name': 'Б', 'is_played': False}],
            successful_divisions={7}, notify=True)
        async def open_test_db(): return await original_connect(path)
        monkeypatch.setattr(db, 'connect', open_test_db)
        class LimitedBot:
            calls = 0
            async def send_message(self, *args, **kwargs):
                self.calls += 1
                raise TelegramRetryAfter(method=None, message='rate limited', retry_after=120)
        client = LimitedBot()
        await bot.deliver_pending(client)
        await bot.deliver_pending(client)
        rows = await (await conn.execute('SELECT status, attempts, next_attempt_at FROM notification_deliveries')).fetchall()
        assert client.calls == 1 and len(rows) == 2
        assert all(row['status'] == 'pending' and row['next_attempt_at'] for row in rows)
        assert sorted(row['attempts'] for row in rows) == [0, 1]
    finally:
        await conn.close()


async def test_long_notification_is_delivered_without_losing_text(tmp_path, monkeypatch):
    import bot
    import html
    import re
    path = tmp_path / 'long-message.db'
    original_connect = db.connect
    conn = await original_connect(path)
    try:
        await db.save_divisions(conn, [{'chlhl_id': 7, 'name': 'Лига', 'url': 'https://chlhl.ru/'}])
        await db.set_subscription(conn, 123, 'division', 7, True)
        await db.save_matches(conn, [], successful_divisions={7})
        name = '<&🏒>' * 1200 + 'конец'
        await db.save_matches(conn, [{'chlhl_id': 1, 'division_chlhl_id': 7,
            'team1_name': name, 'team2_name': 'Б', 'is_played': False}],
            successful_divisions={7}, notify=True)
        async def open_test_db(): return await original_connect(path)
        monkeypatch.setattr(db, 'connect', open_test_db)
        class FakeBot:
            def __init__(self): self.parts = []
            async def send_message(self, user_id, text, **kwargs): self.parts.append(text)
        client = FakeBot()
        await bot.deliver_pending(client)
        assert len(client.parts) > 1
        assert all(len(part.encode('utf-16-le')) // 2 <= bot.CHUNK_LIMIT for part in client.parts)
        assert name in ''.join(html.unescape(re.sub(r'</?b>', '', part)) for part in client.parts)
        assert (await (await conn.execute('SELECT status FROM notification_deliveries')).fetchone())[0] == 'sent'
    finally:
        await conn.close()


async def test_partial_initial_fetch_then_recovery_avoids_backlog_notifications(tmp_path, monkeypatch):
    import bot
    path = tmp_path / 'recovery.db'
    original_connect = db.connect
    conn = await original_connect(path)
    division = scraper.Division('Лига', 'https://test/one', 1067194)
    try:
        await db.save_divisions(conn, [division.__dict__])
        await db.set_subscription(conn, 123, 'division', division.chlhl_id, True)
        state = {'page': fixture('division.html') + '<div class="blk-tprofile__mo-item">без ссылки</div>'}
        async def fetch(url):
            if url.endswith('/teams'): return fixture('teams.html')
            if '/match/' in url: return fixture('match.html')
            return state['page']
        async def collect(with_status=False):
            teams, matches, successful = await scraper._gather_with_details([division])
            return [division], teams, matches, successful
        async def open_test_db(): return await original_connect(path)
        monkeypatch.setattr(scraper, 'fetch', fetch)
        monkeypatch.setattr(scraper, 'run_scraper', collect)
        async def no_standings(divisions): return {}
        monkeypatch.setattr(scraper, 'fetch_standings', no_standings)
        monkeypatch.setattr(db, 'connect', open_test_db)
        monkeypatch.setattr(bot, '_refresh_state', 'loading')
        monkeypatch.setattr(bot, '_last_success', None)
        await bot.update_data(bot=object())
        assert not await (await conn.execute('SELECT * FROM sync_state')).fetchall()
        assert not await (await conn.execute('SELECT * FROM matches')).fetchall()
        state['page'] = fixture('division.html')
        await bot.update_data(bot=object())
        assert (await (await conn.execute('SELECT COUNT(*) FROM matches')).fetchone())[0] == 4
        assert not await (await conn.execute('SELECT * FROM notification_deliveries')).fetchall()
        state['page'] += fixture('division.html').replace('5975999', '8888888')
        await bot.update_data(bot=object())
        rows = await (await conn.execute('SELECT user_id, match_source_id FROM notification_deliveries')).fetchall()
        assert [(r['user_id'], r['match_source_id']) for r in rows] == [(123, 8888888)]
    finally:
        await conn.close()


async def test_hourly_update_saves_standings_and_preserves_on_failure(tmp_path, monkeypatch):
    import bot
    path = tmp_path / 'standings-pipeline.db'
    original_connect = db.connect
    conn = await original_connect(path)
    division = scraper.Division('Лига', 'https://test/one', 1067194)
    state = {'ok': True}
    try:
        async def collect(with_status=False): return [division], [], [], {division.chlhl_id}
        async def tables(divisions):
            return {division.chlhl_id: scraper.parse_standings_html(fixture('standings.html'))} if state['ok'] else {}
        async def open_test_db(): return await original_connect(path)
        monkeypatch.setattr(scraper, 'run_scraper', collect)
        monkeypatch.setattr(scraper, 'fetch_standings', tables)
        monkeypatch.setattr(db, 'connect', open_test_db)
        monkeypatch.setattr(bot, '_refresh_state', 'loading')
        monkeypatch.setattr(bot, '_last_success', None)
        await bot.update_data()
        stored_division = await db.get_division_by_chlhl_id(conn, division.chlhl_id)
        first = await db.get_standings(conn, stored_division['id'])
        assert len(first) == 2 and first[0]['points'] == 13
        state['ok'] = False
        await bot.update_data(bot=object())
        second = await db.get_standings(conn, stored_division['id'])
        assert [(r['team_name'], r['updated_at']) for r in first] == [(r['team_name'], r['updated_at']) for r in second]
    finally:
        await conn.close()


async def test_truncated_standings_do_not_replace_previous_table(tmp_path, monkeypatch):
    import bot
    from dataclasses import replace
    path = tmp_path / 'truncated-standings.db'
    original_connect = db.connect
    conn = await original_connect(path)
    division = scraper.Division('Лига', 'https://test/one', 1067194)
    try:
        await db.save_divisions(conn, [division.__dict__])
        original = scraper.parse_standings_html(fixture('standings.html'))
        await db.save_standings(conn, division.chlhl_id, [r.__dict__ for r in original])
        roster = [scraper.Team(101, 'Команда А', division.chlhl_id),
                  scraper.Team(102, 'Команда Б', division.chlhl_id)]
        async def collect(with_status=False): return [division], roster, [], {division.chlhl_id}
        async def tables(divisions): return {division.chlhl_id: [replace(original[0], points=999)]}
        async def open_test_db(): return await original_connect(path)
        monkeypatch.setattr(scraper, 'run_scraper', collect)
        monkeypatch.setattr(scraper, 'fetch_standings', tables)
        monkeypatch.setattr(db, 'connect', open_test_db)
        monkeypatch.setattr(bot, '_refresh_state', 'loading')
        monkeypatch.setattr(bot, '_last_success', None)
        await bot.update_data()
        saved = await db.get_standings(conn, 1)
        assert len(saved) == 2 and saved[0]['points'] == 13
    finally:
        await conn.close()
