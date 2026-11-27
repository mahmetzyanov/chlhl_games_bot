"""Сквозной тест без сети: HTML-фикстуры -> парсинг -> БД -> выборки -> подписки."""
import pytest

import database as db
import scraper

DIV_HTML = '<a class="blk-nav__drop-link" href="/tournament/100">Любитель-А</a>'
TEAMS_HTML = """
<a class="blk-tteams__link" href="/x?team_id=10"><div class="blk-tteams__name">Урал</div></a>
<a class="blk-tteams__link" href="/x?team_id=20"><div class="blk-tteams__name">Фаворит</div></a>
"""
MATCHES_HTML = """
<div class="blk-tprofile__mo-item">
  <a class="blk-tprofile__mo-link" href="/match/1">
    <div class="blk-tprofile__mo-date-time">22 ОКТ. / ЧТ / 22:15</div></a>
  <table><tr><td><div class="blk-tprofile__mo-team">Урал</div></td>
    <td class="blk-tprofile__mo-score-cell--goals">5</td></tr>
  <tr><td><div class="blk-tprofile__mo-team">Фаворит</div></td>
    <td class="blk-tprofile__mo-score-cell--goals">2</td></tr></table>
</div>
<div class="blk-tprofile__mo-item">
  <a class="blk-tprofile__mo-link" href="/match/2">
    <div class="blk-tprofile__mo-date-time">29 НОЯБ. / ВС / 22:00</div></a>
  <table><tr><td><div class="blk-tprofile__mo-team">Урал</div></td>
    <td class="blk-tprofile__mo-score-cell--goals">-</td></tr>
  <tr><td><div class="blk-tprofile__mo-team">Фаворит</div></td>
    <td class="blk-tprofile__mo-score-cell--goals">-</td></tr></table>
</div>
"""
DETAILS_HTML = """
<div class="blk-matchheader__stadium" title="ДС Юность, Челябинск, Свердловский проспект, 51">ДС Юность</div>
<a class="blk-matchheader__team-link" href="/x?team_id=10">Урал</a>
<a class="blk-matchheader__team-link" href="/x?team_id=20">Фаворит</a>
"""


@pytest.fixture
async def temp_db(tmp_path, monkeypatch):
    path = str(tmp_path / "integration.db")
    monkeypatch.setattr(db, "DB_NAME", path)
    await db.init_db()
    return path


async def test_parse_save_query_pipeline(temp_db):
    divisions = scraper.parse_divisions(DIV_HTML)
    div = divisions[0]
    teams = scraper.parse_teams_html(TEAMS_HTML)
    for t in teams:
        t['division_chlhl_id'] = div['chlhl_id']
    matches = scraper.parse_matches_list_html(MATCHES_HTML)
    for m in matches:
        m['division_chlhl_id'] = div['chlhl_id']
        scraper.parse_match_details_html(DETAILS_HTML, m)

    div_map = await db.save_divisions(divisions)
    team_map = await db.save_teams(teams, div_map)
    new = await db.save_matches(matches, div_map, team_map)
    assert len(new) == 2

    # id команд из деталей матча должны смаппиться во внутренние id
    up = await db.get_upcoming_matches_by_team(team_map[10])
    past = await db.get_past_matches_by_team(team_map[10])
    assert len(up) == 1 and up[0]['chlhl_id'] == 2
    assert len(past) == 1 and past[0]['chlhl_id'] == 1
    assert past[0]['team1_id'] == team_map[10] and past[0]['team2_id'] == team_map[20]
    assert past[0]['score1'] == 5 and past[0]['score2'] == 2
    assert up[0]['stadium'] == 'ДС Юность'

    # подписчик дивизиона и команды находится для уведомления
    await db.toggle_subscription(999, division_id=div_map[100])
    await db.toggle_subscription(999, team_id=team_map[10])
    subs = await db.get_user_subscriptions(999)
    assert len(subs) == 2