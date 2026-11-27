import sqlite3

import aiosqlite
import pytest

import database as db

DIVS = [{'chlhl_id': 100, 'name': 'Любитель-А', 'url': 'https://chlhl.ru/tournament/100'}]
TEAMS = [
    {'chlhl_id': 10, 'name': 'Урал', 'division_chlhl_id': 100},
    {'chlhl_id': 20, 'name': 'Фаворит', 'division_chlhl_id': 100},
]


def make_match(chlhl_id=1, **kw):
    base = {
        'chlhl_id': chlhl_id, 'division_chlhl_id': 100,
        'team1_id': 10, 'team2_id': 20,
        'team1_name': 'Урал', 'team2_name': 'Фаворит',
        'date': '2026-11-29', 'time': '22:00',
        'stadium': 'ДС Юность', 'address': 'Челябинск, Свердловский проспект, 51',
        'score1': None, 'score2': None, 'is_played': False,
    }
    base.update(kw)
    return base


@pytest.fixture
async def temp_db(tmp_path, monkeypatch):
    path = str(tmp_path / "test.db")
    monkeypatch.setattr(db, "DB_NAME", path)
    await db.init_db()
    return path


async def seed(temp_db):
    div_map = await db.save_divisions(DIVS)
    team_map = await db.save_teams(TEAMS, div_map)
    return div_map, team_map


async def test_save_divisions_idempotent(temp_db):
    m1 = await db.save_divisions(DIVS)
    m2 = await db.save_divisions(DIVS)
    assert m1 == m2
    assert len(await db.get_all_divisions()) == 1


async def test_save_matches_new_then_repeat(temp_db):
    div_map, team_map = await seed(temp_db)
    new1 = await db.save_matches([make_match()], div_map, team_map)
    assert len(new1) == 1
    new2 = await db.save_matches([make_match()], div_map, team_map)
    assert len(new2) == 0


async def test_score_appears_on_existing_match(temp_db):
    div_map, team_map = await seed(temp_db)
    await db.save_matches([make_match()], div_map, team_map)
    await db.save_matches([make_match(score1=5, score2=2, is_played=True)], div_map, team_map)
    past = await db.get_past_matches_by_team(team_map[10])
    assert len(past) == 1
    assert past[0]['score1'] == 5 and past[0]['score2'] == 2
    assert past[0]['is_played'] == 1


async def test_schedule_and_stadium_update(temp_db):
    div_map, team_map = await seed(temp_db)
    await db.save_matches([make_match()], div_map, team_map)
    changed = make_match(date='2026-12-05', time='19:00',
                         stadium='ЛА Ice Arena', address='Челябинск, ул. Енисейская, 6')
    await db.save_matches([changed], div_map, team_map)
    up = await db.get_upcoming_matches_by_team(team_map[10])
    assert up[0]['date'] == '2026-12-05'
    assert up[0]['time'] == '19:00'
    assert up[0]['stadium'] == 'ЛА Ice Arena'


async def test_update_preserves_stadium_when_missing(temp_db):
    div_map, team_map = await seed(temp_db)
    await db.save_matches([make_match()], div_map, team_map)
    no_details = make_match(date='2026-12-05')
    no_details.pop('stadium')
    no_details.pop('address')
    await db.save_matches([no_details], div_map, team_map)
    up = await db.get_upcoming_matches_by_team(team_map[10])
    assert up[0]['stadium'] == 'ДС Юность'
    assert up[0]['date'] == '2026-12-05'


async def test_toggle_division_subscription(temp_db):
    div_map = await db.save_divisions(DIVS)
    div_id = div_map[100]
    assert await db.toggle_subscription(111, division_id=div_id) is True
    assert await db.toggle_subscription(111, division_id=div_id) is False


async def test_toggle_team_subscription(temp_db):
    _, team_map = await seed(temp_db)
    assert await db.toggle_subscription(111, team_id=team_map[10]) is True
    assert await db.toggle_subscription(111, team_id=team_map[10]) is False


async def test_subscription_unique_index(temp_db):
    div_map = await db.save_divisions(DIVS)
    div_id = div_map[100]
    async with aiosqlite.connect(db.DB_NAME) as conn:
        await conn.execute("INSERT INTO subscriptions (user_id, division_id) VALUES (1, ?)", (div_id,))
        await conn.commit()
        with pytest.raises(sqlite3.IntegrityError):
            await conn.execute("INSERT INTO subscriptions (user_id, division_id) VALUES (1, ?)", (div_id,))
            await conn.commit()


async def test_multiple_subscriptions_and_names(temp_db):
    div_map, team_map = await seed(temp_db)
    await db.toggle_subscription(111, division_id=div_map[100])
    await db.toggle_subscription(111, team_id=team_map[10])
    await db.toggle_subscription(111, team_id=team_map[20])
    subs = await db.get_user_subscriptions(111)
    assert len(subs) == 3
    names = {s['div_name'] for s in subs if s['div_name']} | {s['team_name'] for s in subs if s['team_name']}
    assert names == {'Любитель-А', 'Урал', 'Фаворит'}


async def test_upcoming_past_filtering_by_div(temp_db):
    div_map, team_map = await seed(temp_db)
    await db.save_matches([
        make_match(1, is_played=False),
        make_match(2, is_played=True, score1=1, score2=2),
    ], div_map, team_map)
    up = await db.get_upcoming_matches_by_div(div_map[100])
    past = await db.get_past_matches_by_div(div_map[100])
    assert [m['chlhl_id'] for m in up] == [1]
    assert [m['chlhl_id'] for m in past] == [2]


async def test_chronological_order(temp_db):
    div_map, team_map = await seed(temp_db)
    await db.save_matches([
        make_match(1, date='2026-12-05'),
        make_match(2, date='2026-11-29'),
        make_match(3, date='2026-12-01'),
    ], div_map, team_map)
    up = await db.get_upcoming_matches_by_div(div_map[100])
    dates = [m['date'] for m in up]
    assert dates == ['2026-11-29', '2026-12-01', '2026-12-05']


async def test_get_team(temp_db):
    div_map, team_map = await seed(temp_db)
    team = await db.get_team(team_map[10])
    assert team['name'] == 'Урал'
    assert team['division_id'] == div_map[100]