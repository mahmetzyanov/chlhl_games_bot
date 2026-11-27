import aiosqlite
import pytest

import database as db

INFO = {
    'user_id': 111,
    'username': 'ivan',
    'first_name': 'Ivan',
    'last_name': 'Petrov',
    'language_code': 'ru',
    'is_bot': False,
    'is_premium': True,
    'raw_json': '{"id":111,"username":"ivan"}',
}


@pytest.fixture
async def temp_db(tmp_path, monkeypatch):
    path = str(tmp_path / "test.db")
    monkeypatch.setattr(db, "DB_NAME", path)
    await db.init_db()
    return path


async def test_init_db_creates_data_dir(tmp_path, monkeypatch):
    path = str(tmp_path / "data" / "chlhl_bot.db")
    monkeypatch.setattr(db, "DB_NAME", path)
    await db.init_db()
    assert (tmp_path / "data").is_dir()
    assert (tmp_path / "data" / "chlhl_bot.db").exists()


async def test_record_user_first_connect(temp_db):
    await db.record_user(INFO)
    user = await db.get_user(111)
    assert user['username'] == 'ivan'
    assert user['first_name'] == 'Ivan'
    assert user['is_premium'] == 1
    assert user['raw_json'] == INFO['raw_json']
    assert user['first_seen'] and user['last_seen']
    events = await db.get_account_events(111)
    assert len(events) == 1
    assert events[0]['event_type'] == 'first_connect'
    assert events[0]['created_at']


async def test_record_user_existing_no_duplicate_first_connect(temp_db):
    await db.record_user(INFO)
    await db.record_user(dict(INFO, username='ivan_new', first_name='IvanUpdated'))
    user = await db.get_user(111)
    assert user['username'] == 'ivan_new'
    assert user['first_name'] == 'IvanUpdated'
    events = await db.get_account_events(111)
    assert len(events) == 1
    assert events[0]['event_type'] == 'first_connect'


async def test_toggle_records_subscribe_unsubscribe_events(temp_db):
    div_map = await db.save_divisions([{'chlhl_id': 100, 'name': 'Любитель-А', 'url': 'u'}])
    div_id = div_map[100]
    assert await db.toggle_subscription(111, division_id=div_id) is True
    assert await db.toggle_subscription(111, division_id=div_id) is False
    events = await db.get_account_events(111)
    assert [e['event_type'] for e in events] == ['subscribe', 'unsubscribe']
    assert all(e['target_type'] == 'division' for e in events)
    assert all(e['target_id'] == div_id for e in events)
    assert all(e['target_name'] == 'Любитель-А' for e in events)
    assert all(e['created_at'] for e in events)


async def test_team_subscription_event(temp_db):
    div_map = await db.save_divisions([{'chlhl_id': 100, 'name': 'Д', 'url': 'u'}])
    team_map = await db.save_teams([{'chlhl_id': 10, 'name': 'Урал', 'division_chlhl_id': 100}], div_map)
    await db.toggle_subscription(111, team_id=team_map[10])
    events = await db.get_account_events(111)
    assert events[-1]['event_type'] == 'subscribe'
    assert events[-1]['target_type'] == 'team'
    assert events[-1]['target_name'] == 'Урал'


async def test_users_migration_from_old_schema(tmp_path, monkeypatch):
    path = str(tmp_path / "test.db")
    monkeypatch.setattr(db, "DB_NAME", path)
    async with aiosqlite.connect(path) as conn:
        await conn.execute("CREATE TABLE users (user_id INTEGER PRIMARY KEY)")
        await conn.execute("INSERT INTO users (user_id) VALUES (1)")
        await conn.commit()
    await db.init_db()
    await db.record_user(dict(INFO, user_id=1))
    user = await db.get_user(1)
    assert user['username'] == 'ivan'
    assert user['first_seen']


async def test_record_user_concurrent_same_user(temp_db):
    import asyncio
    # Параллельные апдейты одного пользователя не должны падать на UNIQUE и плодить first_connect
    await asyncio.gather(*[db.record_user(dict(INFO, username=f'u{i}')) for i in range(20)])
    user = await db.get_user(111)
    assert user is not None
    assert user['first_seen']
    events = await db.get_account_events(111)
    assert sum(1 for e in events if e['event_type'] == 'first_connect') == 1