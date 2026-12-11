# -*- coding: utf-8 -*-
"""Тесты слоя БД (временные файлы, без сети)."""
import asyncio
import sqlite3

import pytest

import database as db

DIV = {"chlhl_id": 1067194, "name": "Любитель-А", "url": "https://chlhl.ru/tournament/1067194"}
DIV2 = {"chlhl_id": 1067195, "name": "Любитель-Б", "url": None}
TEAM = {"chlhl_id": 1277249, "name": "Урал", "division_chlhl_id": 1067194}
TEAM2 = {"chlhl_id": 1410309, "name": "Модерн Гласс", "division_chlhl_id": 1067194}
TEAM3 = {"chlhl_id": 1277245, "name": "Сириус", "division_chlhl_id": 1067194}


def make_match(chlhl_id=5923752, **kwargs):
    match = {
        "chlhl_id": chlhl_id, "division_chlhl_id": 1067194,
        "date": "2026-12-05", "time": "20:15",
        "team1_name": "Урал", "team2_name": "Модерн Гласс",
        "score1": None, "score2": None, "is_played": False,
        "team1_id": 1277249, "team2_id": 1410309,
        "stadium": "Академия хоккея Трактор", "address": "Челябинск, ул. Академика Макеева, 39",
    }
    match.update(kwargs)
    return match


async def init(path):
    conn = await db.connect(path)
    await db.save_divisions(conn, [DIV, DIV2])
    await db.save_teams(conn, [TEAM, TEAM2, TEAM3])
    return conn


async def test_connect_creates_file_and_folder(tmp_path):
    path = tmp_path / "nested" / "bot.db"
    conn = await db.connect(path)
    assert path.exists()
    await conn.close()


async def test_connect_migrates_old_users_table(tmp_path):
    # Старая база с таблицей users(user_id): connect добавляет колонки
    path = tmp_path / "old.db"
    raw = sqlite3.connect(path)
    raw.execute("CREATE TABLE users (user_id INTEGER PRIMARY KEY)")
    raw.execute("INSERT INTO users(user_id) VALUES(1)")
    raw.commit()
    raw.close()
    conn = await db.connect(path)
    columns = {r["name"] for r in await (await conn.execute(
        "PRAGMA table_info(users)")).fetchall()}
    assert {"username", "raw_json", "first_seen", "last_seen"} <= columns
    await conn.close()


async def test_save_divisions_idempotent(tmp_path):
    conn = await init(tmp_path / "a.db")
    await db.save_divisions(conn, [DIV, DIV])
    rows = await db.get_divisions(conn)
    assert len(rows) == 2
    await conn.close()


async def test_save_teams_idempotent_and_skip_unknown_division(tmp_path):
    conn = await init(tmp_path / "b.db")
    unknown = {"chlhl_id": 999, "name": "Фантом", "division_chlhl_id": 1}
    await db.save_teams(conn, [TEAM, unknown])
    rows = await db.get_teams_by_division(conn, 1)
    assert len(rows) == 3 and len({r["chlhl_id"] for r in rows}) == 3
    await db.save_teams(conn, [TEAM])
    assert len(await db.get_teams_by_division(conn, 1)) == 3
    await conn.close()


async def test_save_matches_new_upcoming_returned_once(tmp_path):
    conn = await init(tmp_path / "c.db")
    new = await db.save_matches(conn, [make_match()])
    assert len(new) == 1 and new[0]["chlhl_id"] == 5923752
    # повторный прогон — дублей и «новых» нет
    assert await db.save_matches(conn, [make_match()]) == []
    rows = await db.get_upcoming_by_division(conn, 1)
    assert len(rows) == 1
    await conn.close()


async def test_save_matches_score_appears(tmp_path):
    conn = await init(tmp_path / "d.db")
    await db.save_matches(conn, [make_match()])
    played = await db.save_matches(conn, [make_match(score1=3, score2=2, is_played=True)])
    rows = await db.get_past_by_division(conn, 1)
    assert len(rows) == 1
    assert rows[0]["score1"] == 3 and rows[0]["is_played"] == 1
    assert await db.get_upcoming_by_division(conn, 1) == []
    await conn.close()


async def test_save_matches_reschedule_and_stadium_change(tmp_path):
    conn = await init(tmp_path / "e.db")
    await db.save_matches(conn, [make_match()])
    await db.save_matches(conn, [make_match(date="2026-12-06", time="21:00",
                                            stadium="Юность", address="Северо-Крымская, 8")])
    rows = await db.get_upcoming_by_division(conn, 1)
    assert rows[0]["date"] == "2026-12-06" and rows[0]["time"] == "21:00"
    assert rows[0]["stadium"] == "Юность" and rows[0]["address"] == "Северо-Крымская, 8"
    await conn.close()


async def test_save_matches_played_never_reverts(tmp_path):
    conn = await init(tmp_path / "f.db")
    await db.save_matches(conn, [make_match(is_played=True, score1=1, score2=0)])
    await db.save_matches(conn, [make_match(is_played=False)])
    rows = await db.get_past_by_division(conn, 1)
    assert len(rows) == 1 and rows[0]["is_played"] == 1
    await conn.close()


async def test_upcoming_sorted_chronologically(tmp_path):
    conn = await init(tmp_path / "g.db")
    await db.save_matches(conn, [
        make_match(1, date="2026-12-20", time="20:00"),
        make_match(2, date="2026-12-01", time="22:00"),
        make_match(3, date="2026-12-10", time="19:00"),
    ])
    rows = await db.get_upcoming_by_division(conn, 1)
    assert [r["chlhl_id"] for r in rows] == [2, 3, 1]
    await conn.close()


async def test_past_limited_and_sorted_desc(tmp_path):
    conn = await init(tmp_path / "h.db")
    matches = [make_match(100 + i, date=f"2026-10-{i + 1:02d}", time="20:00",
                          is_played=True, score1=i, score2=0)
               for i in range(1, 26)]
    await db.save_matches(conn, matches)
    rows = await db.get_past_by_division(conn, 1)
    assert len(rows) == 20
    assert rows[0]["chlhl_id"] == 125  # самый свежий
    assert rows[0]["date"] == "2026-10-26"
    await conn.close()


async def test_team_filters_both_sides(tmp_path):
    conn = await init(tmp_path / "i.db")
    await db.save_matches(conn, [
        make_match(1),                                    # Урал дома
        make_match(2, team1_id=1410309, team1_name="Модерн Гласс",
                   team2_name="Урал", team2_id=1277249),
        make_match(3, team1_id=111, team1_name="Сириус",
                   team2_name="Урал", team2_id=1277249),
        make_match(4, team1_id=222, team1_name="Сириус",
                   team2_name="Фаворит", team2_id=333),
    ])
    upcoming = await db.get_upcoming_by_team(conn, 1277249)
    assert sorted(r["chlhl_id"] for r in upcoming) == [1, 2, 3]
    await conn.close()


async def test_toggle_subscription_round_trip(tmp_path):
    conn = await init(tmp_path / "j.db")
    assert await db.toggle_subscription(conn, 42, "division", 1067194, "Любитель-А") is True
    subs = await db.get_user_subscriptions(conn, 42)
    assert subs == [{"kind": "division", "chlhl_id": 1067194, "name": "Любитель-А"}]
    assert await db.toggle_subscription(conn, 42, "division", 1067194, "Любитель-А") is False
    assert await db.get_user_subscriptions(conn, 42) == []
    events = await db.get_account_events(conn, 42)
    assert [e["event_type"] for e in events] == ["subscribe", "unsubscribe"]
    await conn.close()


async def test_subscriptions_unique_indexes(tmp_path):
    conn = await init(tmp_path / "k.db")
    await db.toggle_subscription(conn, 42, "team", 1277249, "Урал")
    with pytest.raises(sqlite3.IntegrityError):
        await conn.execute("INSERT INTO subscriptions(user_id, team_id) VALUES(42, 1)")
    await conn.rollback()
    await conn.close()


async def test_subscribers_for_match_deduplication(tmp_path):
    conn = await init(tmp_path / "l.db")
    await db.toggle_subscription(conn, 1, "division", 1067194, "Любитель-А")
    await db.toggle_subscription(conn, 2, "team", 1277249, "Урал")
    await db.toggle_subscription(conn, 3, "team", 1410309, "Модерн Гласс")
    await db.toggle_subscription(conn, 4, "team", 1277245, "Сириус")  # не участник
    users = await db.get_subscribers_for_match(conn, 1067194, 1277249, 1410309)
    assert users == {1, 2, 3}
    await conn.close()


async def test_team_can_belong_to_multiple_divisions(tmp_path):
    conn = await init(tmp_path / "multi.db")
    await db.save_teams(conn, [{**TEAM, "division_chlhl_id": DIV2["chlhl_id"]}])
    first = await db.get_division_by_chlhl_id(conn, DIV["chlhl_id"])
    second = await db.get_division_by_chlhl_id(conn, DIV2["chlhl_id"])
    assert TEAM["chlhl_id"] in {t["chlhl_id"] for t in await db.get_teams_by_division(conn, first["id"])}
    assert TEAM["chlhl_id"] in {t["chlhl_id"] for t in await db.get_teams_by_division(conn, second["id"])}
    await conn.close()


async def test_upsert_user_atomic_and_first_connect_idempotent(tmp_path):
    conn = await init(tmp_path / "m.db")
    results = await asyncio.gather(*[
        db.upsert_user(conn, 42, username="user", first_name="Имя",
                       language_code="ru", raw={"id": 42})
        for _ in range(20)
    ])
    first_flags = await asyncio.gather(*[
        db.record_first_connect(conn, 42) for _ in range(20)
    ])
    assert sum(first_flags) == 1
    rows = await (await conn.execute("SELECT * FROM users")).fetchall()
    assert len(rows) == 1
    events = await db.get_account_events(conn, 42)
    assert [e["event_type"] for e in events] == ["first_connect"]
    await conn.close()


async def test_upsert_user_preserves_first_seen(tmp_path):
    conn = await init(tmp_path / "n.db")
    await db.upsert_user(conn, 7, username="first", raw={"id": 7})
    first_row = await db.get_user(conn, 7)
    await db.upsert_user(conn, 7, username="second", raw={"id": 7})
    second_row = await db.get_user(conn, 7)
    assert first_row["first_seen"] == second_row["first_seen"]
    assert second_row["username"] == "second"
    assert second_row["last_seen"] >= first_row["last_seen"]
    await conn.close()


async def test_get_user_unknown(tmp_path):
    conn = await init(tmp_path / "o.db")
    assert await db.get_user(conn, 123456) is None
    await conn.close()


async def test_match_tables_transition_and_reopen(tmp_path):
    path = tmp_path / 'transition.db'
    conn = await init(path)
    original = make_match()
    await db.save_matches(conn, [original])
    await db.save_matches(conn, [{**original, 'is_played': True, 'score1': 0, 'score2': 0, 'stadium': None}])
    assert (await (await conn.execute('SELECT COUNT(*) FROM upcoming_matches')).fetchone())[0] == 0
    row = await (await conn.execute('SELECT * FROM finished_matches')).fetchone()
    assert (row['score1'], row['score2'], row['stadium']) == (0, 0, original['stadium'])
    await conn.close()
    conn = await db.connect(path)
    assert (await (await conn.execute('SELECT COUNT(*) FROM matches')).fetchone())[0] == 1
    await conn.close()


async def test_initial_sync_and_queue_are_per_division(tmp_path):
    path = tmp_path / 'queue.db'
    conn = await init(path)
    await db.toggle_subscription(conn, 42, 'division', DIV['chlhl_id'], DIV['name'])
    await db.toggle_subscription(conn, 42, 'team', TEAM['chlhl_id'], TEAM['name'])
    await db.save_matches(conn, [make_match(1)], successful_divisions={DIV['chlhl_id']}, notify=True)
    assert (await (await conn.execute('SELECT COUNT(*) FROM notification_deliveries')).fetchone())[0] == 0
    await db.save_matches(conn, [make_match(2)], successful_divisions={DIV['chlhl_id']}, notify=True)
    await db.save_matches(conn, [make_match(2)], successful_divisions={DIV['chlhl_id']}, notify=True)
    rows = await (await conn.execute('SELECT user_id, match_source_id FROM notification_deliveries')).fetchall()
    assert [(r['user_id'], r['match_source_id']) for r in rows] == [(42, 2)]
    await conn.close()
    conn = await db.connect(path)
    assert (await (await conn.execute('SELECT COUNT(*) FROM notification_deliveries WHERE status="pending"')).fetchone())[0] == 1
    await conn.close()


async def test_set_subscription_is_idempotent(tmp_path):
    conn = await init(tmp_path / 'set.db')
    assert await db.set_subscription(conn, 42, 'division', DIV['chlhl_id'], True)
    assert not await db.set_subscription(conn, 42, 'division', DIV['chlhl_id'], True)
    assert await db.set_subscription(conn, 42, 'division', DIV['chlhl_id'], False)
    assert not await db.set_subscription(conn, 42, 'division', DIV['chlhl_id'], False)
    events = await db.get_account_events(conn, 42)
    assert [event['event_type'] for event in events] == ['subscribe', 'unsubscribe']
    await conn.close()


async def test_db_enforces_subscription_target_and_cross_table_identity(tmp_path):
    conn = await init(tmp_path / 'constraints.db')
    assert (await (await conn.execute('PRAGMA foreign_keys')).fetchone())[0] == 1
    with pytest.raises(sqlite3.IntegrityError):
        await conn.execute('INSERT INTO subscriptions(user_id) VALUES (42)')
    await conn.rollback()
    await db.save_matches(conn, [make_match()])
    with pytest.raises(sqlite3.IntegrityError):
        await conn.execute('''INSERT INTO finished_matches
            (chlhl_id,division_id,team1_name,team2_name,is_played,first_seen_at,updated_at)
            VALUES (5923752,1,'A','B',1,'now','now')''')
    await conn.rollback()
    await conn.close()


async def test_concurrent_database_initialization_and_match_saves(tmp_path):
    path = tmp_path / 'parallel.db'
    connections = await asyncio.gather(*(db.connect(path) for _ in range(5)))
    try:
        await db.save_divisions(connections[0], [DIV])
        results = await asyncio.gather(*(db.save_matches(conn, [make_match()]) for conn in connections))
        assert sum(len(result) for result in results) == 1
        count = (await (await connections[0].execute('SELECT COUNT(*) FROM matches')).fetchone())[0]
        assert count == 1
    finally:
        await asyncio.gather(*(conn.close() for conn in connections))


async def test_concurrent_idempotent_subscriptions_and_foreign_key(tmp_path):
    path = tmp_path / 'concurrent-subs.db'
    connections = await asyncio.gather(*(db.connect(path) for _ in range(4)))
    try:
        await db.save_divisions(connections[0], [DIV])
        results = await asyncio.gather(*(db.set_subscription(c, 9876543210, 'division', DIV['chlhl_id'], True) for c in connections))
        assert sum(results) == 1
        events = await db.get_account_events(connections[0], 9876543210)
        assert [e['event_type'] for e in events] == ['subscribe']
        fks = await (await connections[0].execute('PRAGMA foreign_key_list(subscriptions)')).fetchall()
        assert any(row['table'] == 'users' for row in fks)
        assert not await (await connections[0].execute('PRAGMA foreign_key_check')).fetchall()
    finally:
        await asyncio.gather(*(c.close() for c in connections))


async def test_unknown_team_is_preserved_and_linked_later(tmp_path):
    conn = await init(tmp_path / 'late-team.db')
    try:
        await db.save_matches(conn, [make_match(team1_id=999999, team1_name='Новая команда')])
        match = (await db.get_upcoming_by_division(conn, 1))[0]
        assert match['team1_id'] is None and match['team1_source_id'] == 999999
        await db.save_teams(conn, [{'chlhl_id': 999999, 'name': 'Новая команда', 'division_chlhl_id': DIV['chlhl_id']}])
        match = (await db.get_upcoming_by_division(conn, 1))[0]
        assert match['team1_id'] == 999999
        assert (await db.get_upcoming_by_team(conn, 999999))[0]['chlhl_id'] == match['chlhl_id']
        with pytest.raises(sqlite3.IntegrityError):
            await conn.execute('UPDATE upcoming_matches SET team1_id=777777 WHERE chlhl_id=?', (match['chlhl_id'],))
        await conn.rollback()
        assert not await (await conn.execute('PRAGMA foreign_key_check')).fetchall()
    finally:
        await conn.close()


async def test_migration_from_v3_preserves_known_and_unknown_team_ids(tmp_path):
    path = tmp_path / 'old-v3.db'
    raw = sqlite3.connect(path)
    raw.executescript(db.SCHEMA)
    raw.executescript('''
        INSERT INTO divisions(id,chlhl_id,name) VALUES(1,100,'Лига');
        INSERT INTO teams(id,chlhl_id,division_id,name) VALUES(1,200,1,'Команда');
        DROP TABLE matches;
        CREATE TABLE upcoming_matches (
            id INTEGER PRIMARY KEY, chlhl_id INTEGER UNIQUE NOT NULL, division_id INTEGER NOT NULL,
            team1_id INTEGER, team2_id INTEGER, team1_name TEXT NOT NULL, team2_name TEXT NOT NULL,
            date TEXT, time TEXT, stadium TEXT, address TEXT, score1 INTEGER, score2 INTEGER,
            is_played INTEGER NOT NULL, first_seen_at TEXT NOT NULL, updated_at TEXT NOT NULL, source_url TEXT
        );
        CREATE TABLE finished_matches AS SELECT * FROM upcoming_matches WHERE 0;
        INSERT INTO upcoming_matches VALUES(1,10,1,200,999,'Известная','Неизвестная',NULL,NULL,NULL,NULL,NULL,NULL,0,'first','last','url');
        CREATE VIEW matches AS SELECT * FROM upcoming_matches UNION ALL SELECT * FROM finished_matches;
        PRAGMA user_version=3;
    ''')
    raw.close()
    conn = await db.connect(path)
    try:
        row = (await (await conn.execute('SELECT * FROM upcoming_matches')).fetchone())
        assert (row['team1_id'], row['team2_id'], row['team1_source_id'], row['team2_source_id']) == (200, None, 200, 999)
        assert (row['first_seen_at'], row['updated_at'], row['source_url']) == ('first', 'last', 'url')
        fk = await (await conn.execute('PRAGMA foreign_key_list(upcoming_matches)')).fetchall()
        assert {r['from'] for r in fk if r['table'] == 'teams'} == {'team1_id', 'team2_id'}
        assert not await (await conn.execute('PRAGMA foreign_key_check')).fetchall()
    finally:
        await conn.close()


async def test_migrations_are_serialized_across_processes(tmp_path):
    import sys
    path = tmp_path / 'processes.db'
    source = "import asyncio,sys; sys.path.insert(0,'src'); import database as db; exec('async def run():\\n c=await db.connect(sys.argv[1])\\n await c.close()'); asyncio.run(run())"
    processes = await asyncio.gather(*(asyncio.create_subprocess_exec(
        sys.executable, '-c', source, str(path), stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE) for _ in range(6)))
    results = await asyncio.gather(*(process.communicate() for process in processes))
    assert all(process.returncode == 0 for process in processes), [err.decode() for _, err in results]
    conn = await db.connect(path)
    try:
        assert (await (await conn.execute('PRAGMA user_version')).fetchone())[0] == 6
        assert not await (await conn.execute('PRAGMA foreign_key_check')).fetchall()
    finally:
        await conn.close()


async def test_match_queries_include_each_match_division(tmp_path):
    conn = await init(tmp_path / 'divisions-in-cards.db')
    try:
        await db.save_teams(conn, [{**TEAM, 'division_chlhl_id': DIV2['chlhl_id']}])
        await db.save_matches(conn, [
            make_match(1),
            make_match(2, division_chlhl_id=DIV2['chlhl_id']),
            make_match(3, is_played=True, score1=0, score2=0),
            make_match(4, division_chlhl_id=DIV2['chlhl_id'], is_played=True, score1=1, score2=2),
        ])
        second = await db.get_division_by_chlhl_id(conn, DIV2['chlhl_id'])
        future = await db.get_upcoming_by_team(conn, TEAM['chlhl_id'])
        past = await db.get_past_by_team(conn, TEAM['chlhl_id'])
        assert {r['division_name'] for r in future} == {DIV['name'], DIV2['name']}
        assert {r['division_name'] for r in past} == {DIV['name'], DIV2['name']}
        assert (await db.get_upcoming_by_division(conn, second['id']))[0]['division_name'] == DIV2['name']
        assert (await db.get_past_by_division(conn, second['id']))[0]['division_name'] == DIV2['name']
    finally:
        await conn.close()


async def test_unknown_status_does_not_notify_and_explicit_reversal_preserves_identity(tmp_path):
    conn = await init(tmp_path / 'statuses.db')
    try:
        await db.set_subscription(conn, 42, 'division', DIV['chlhl_id'], True)
        await db.save_matches(conn, [], successful_divisions={DIV['chlhl_id']})
        unknown = make_match(123, status='unknown', score1=None, score2=None)
        assert await db.save_matches(conn, [unknown], successful_divisions={DIV['chlhl_id']}, notify=True) == []
        assert (await (await conn.execute('SELECT status FROM upcoming_matches WHERE chlhl_id=123')).fetchone())[0] == 'unknown'
        assert not await db.get_upcoming_by_division(conn, 1)
        assert not await (await conn.execute('SELECT * FROM notification_deliveries')).fetchall()
        await db.save_matches(conn, [make_match(123, status='finished', is_played=True, score1=1, score2=0)])
        first = (await (await conn.execute('SELECT first_seen_at FROM finished_matches WHERE chlhl_id=123')).fetchone())[0]
        await db.save_matches(conn, [unknown])
        assert len(await db.get_past_by_division(conn, 1)) == 1
        await db.save_matches(conn, [make_match(123, status='scheduled', is_played=False)])
        row = (await db.get_upcoming_by_division(conn, 1))[0]
        assert row['first_seen_at'] == first and row['score1'] is None and row['score2'] is None
        assert not await (await conn.execute('SELECT * FROM notification_deliveries')).fetchall()
    finally:
        await conn.close()


async def test_failed_match_transition_rolls_back_original(tmp_path):
    conn = await init(tmp_path / 'failed-transition.db')
    try:
        await db.save_matches(conn, [make_match()])
        await conn.execute('''CREATE TRIGGER reject_result BEFORE INSERT ON finished_matches
            BEGIN SELECT RAISE(ABORT, 'simulated failure'); END''')
        await conn.commit()
        with pytest.raises(sqlite3.IntegrityError):
            await db.save_matches(conn, [make_match(is_played=True, score1=1, score2=0)])
        assert len(await db.get_upcoming_by_division(conn, 1)) == 1
        assert not await db.get_past_by_division(conn, 1)
    finally:
        await conn.close()


async def test_standings_replace_atomically_and_persist(tmp_path):
    import scraper
    from conftest import fixture
    path = tmp_path / 'standings.db'
    conn = await init(path)
    try:
        rows = [row.__dict__ for row in scraper.parse_standings_html(fixture('standings.html'))]
        await db.save_standings(conn, DIV['chlhl_id'], rows)
        original = await db.get_standings(conn, 1)
        assert len(original) == 2 and original[0]['team_name'] == 'Команда & А'
        with pytest.raises(sqlite3.IntegrityError):
            await db.save_standings(conn, DIV['chlhl_id'], [rows[0], rows[0]])
        restored = await db.get_standings(conn, 1)
        assert [(r['team_source_id'], r['updated_at']) for r in restored] == [(r['team_source_id'], r['updated_at']) for r in original]
        with pytest.raises(ValueError):
            await db.save_standings(conn, DIV['chlhl_id'], [])
    finally:
        await conn.close()
    conn = await db.connect(path)
    try:
        assert len(await db.get_standings(conn, 1)) == 2
    finally:
        await conn.close()
