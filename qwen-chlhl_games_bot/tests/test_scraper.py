from datetime import date

import scraper

NAV_HTML = """
<ul>
  <li><a class="blk-nav__drop-link" href="/tournament/1067194">Любитель-А</a></li>
  <li><a class="blk-nav__drop-link" href="/tournament/1067195">Любитель-Б</a></li>
  <li><a class="blk-nav__drop-link" href="/tournament/1">Чемпионат</a></li>
  <li><a class="blk-nav__drop-link" href="/tournament/1067649">Матч Открытия</a></li>
  <li><a class="blk-nav__drop-link" href="/tournaments">Все дивизионы</a></li>
  <li><a class="blk-nav__drop-link" href="/documents">Документы</a></li>
</ul>
"""

TEAMS_HTML = """
<a class="blk-tteams__link" href="/tournament/1067194/teams/application?team_id=1410309">
  <div class="blk-tteams__main"><div class="blk-tteams__name">Модерн Гласс</div></div>
</a>
<a class="blk-tteams__link" href="/tournament/1067194/teams/application?team_id=1277249">
  <div class="blk-tteams__main"><div class="blk-tteams__name">Урал</div></div>
</a>
"""

MATCHES_HTML = """
<div class="blk-tprofile__mo-item">
  <a class="blk-tprofile__mo-link" href="/match/5923752">
    <div class="blk-tprofile__mo-date-time">22 ОКТ. / ЧТ / 22:15</div>
  </a>
  <table><tr>
    <td><div class="blk-tprofile__mo-team">Урал</div></td>
    <td class="blk-tprofile__mo-score-cell--goals">5</td>
  </tr><tr>
    <td><div class="blk-tprofile__mo-team">Фаворит</div></td>
    <td class="blk-tprofile__mo-score-cell--goals">2</td>
  </tr></table>
</div>
<div class="blk-tprofile__mo-item">
  <a class="blk-tprofile__mo-link" href="/match/6004629">
    <div class="blk-tprofile__mo-date-time">29 НОЯБ. / ВС / 22:00</div>
  </a>
  <table><tr>
    <td><div class="blk-tprofile__mo-team">Фаворит</div></td>
    <td class="blk-tprofile__mo-score-cell--goals">-</td>
  </tr><tr>
    <td><div class="blk-tprofile__mo-team">Сириус</div></td>
    <td class="blk-tprofile__mo-score-cell--goals">-</td>
  </tr></table>
</div>
"""

MATCH_DETAILS_HTML = """
<div class="blk-matchheader__stadium"
     title="Академия хоккея Трактор, Челябинск,  ул. Академика Макеева, 39">Академия хоккея Трактор</div>
<a class="blk-matchheader__team-link" href="/tournament/1067194/teams/application?team_id=1277249">Урал</a>
<a class="blk-matchheader__team-link" href="/tournament/1067194/teams/application?team_id=1329659">Фаворит</a>
"""


def test_parse_divisions_filters_service_pages():
    divs = scraper.parse_divisions(NAV_HTML)
    names = [d['name'] for d in divs]
    assert names == ['Любитель-А', 'Любитель-Б']
    assert divs[0]['chlhl_id'] == 1067194
    assert divs[0]['url'] == 'https://chlhl.ru/tournament/1067194'


def test_parse_teams():
    teams = scraper.parse_teams_html(TEAMS_HTML)
    assert teams == [
        {'chlhl_id': 1410309, 'name': 'Модерн Гласс'},
        {'chlhl_id': 1277249, 'name': 'Урал'},
    ]


def test_parse_matches_played_and_unplayed():
    matches = scraper.parse_matches_list_html(MATCHES_HTML)
    assert len(matches) == 2

    played, unplayed = matches
    assert played['chlhl_id'] == 5923752
    assert played['is_played'] is True
    assert played['score1'] == 5 and played['score2'] == 2
    assert played['team1_name'] == 'Урал' and played['team2_name'] == 'Фаворит'
    assert played['time'] == '22:15'
    d = date.fromisoformat(played['date'])
    assert (d.month, d.day) == (10, 22) and d.weekday() == 3  # ЧТ

    assert unplayed['chlhl_id'] == 6004629
    assert unplayed['is_played'] is False
    assert unplayed['score1'] is None and unplayed['score2'] is None
    d = date.fromisoformat(unplayed['date'])
    assert (d.month, d.day) == (11, 29) and d.weekday() == 6  # ВС


def test_parse_match_details():
    data = {'chlhl_id': 5923752}
    result = scraper.parse_match_details_html(MATCH_DETAILS_HTML, data)
    assert result['stadium'] == 'Академия хоккея Трактор'
    assert result['address'] == 'Челябинск,  ул. Академика Макеева, 39'
    assert result['team1_id'] == 1277249
    assert result['team2_id'] == 1329659


def test_normalize_date_uses_weekday():
    t = date(2026, 11, 27)
    assert scraper.normalize_date('22 ОКТ.', 'ЧТ', t) == '2026-10-22'
    assert scraper.normalize_date('03 ДЕК.', 'ЧТ', t) == '2026-12-03'
    assert scraper.normalize_date('29 НОЯБ.', 'ВС', t) == '2026-11-29'
    assert scraper.normalize_date('07 НОЯБ.', 'СБ', t) == '2026-11-07'


def test_normalize_date_year_boundary():
    t = date(2026, 12, 15)
    # 15 января 2027 — пятница; матч следующего года относительно декабря 2026
    assert scraper.normalize_date('15 ЯНВ.', 'ПТ', t) == '2027-01-15'


def test_normalize_date_no_weekday_falls_back_to_nearest():
    t = date(2026, 11, 27)
    assert scraper.normalize_date('22 ОКТ.', '', t) == '2026-10-22'


def test_normalize_date_invalid_input():
    assert scraper.normalize_date('', '') == ''
    assert scraper.normalize_date('abc', '') == 'abc'