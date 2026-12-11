# -*- coding: utf-8 -*-
"""Тесты парсинга HTML (без сети, на фикстурах chlhl.ru)."""
from datetime import date

import scraper
from conftest import fixture

TODAY = date(2026, 11, 28)


# ------------------------------------------------------------ normalize_date

def test_normalize_date_by_weekday():
    # 22 октября, четверг; ближайший четверг к 2026-11-28 — 2026-10-22
    assert scraper.normalize_date("22 ОКТ.", "ЧТ", today=TODAY) == "2026-10-22"


def test_normalize_date_full_month_name():
    # «13 октября, вторник» — формат заголовков календаря
    assert scraper.normalize_date("13 октября, вторник", "ВТ",
                                  today=TODAY) == "2026-10-13"


def test_normalize_date_next_year():
    # 05 декабря, суббота — будущая дата ближе к today, чем в прошлом году
    assert scraper.normalize_date("05 ДЕК.", "СБ", today=TODAY) == "2026-12-05"


def test_normalize_date_invalid_returns_none():
    assert scraper.normalize_date("", "") is None
    assert scraper.normalize_date("???") is None
    assert scraper.normalize_date("32 ОКТ.", "ЧТ", today=TODAY) is None


def test_normalize_date_month_miss():
    assert scraper.normalize_date("22 ХЗ.", "ЧТ", today=TODAY) is None


def test_normalize_date_does_not_guess_year():
    assert scraper.normalize_date("22 ОКТ.", "", today=TODAY) is None
    assert scraper.normalize_date("22 ОКТ.", "ПН", today=TODAY) is None


# ------------------------------------------------------------ parse_divisions

def test_parse_divisions_selects_tournaments():
    divisions = scraper.parse_divisions(fixture("main.html"))
    names = [d.name for d in divisions]
    assert "Любитель-А" in names
    assert "Разрядник & Мастер" in names


def test_parse_divisions_excludes_service_tournaments():
    names = [d.name for d in scraper.parse_divisions(fixture("main.html"))]
    assert "Чемпионат" not in names
    assert "Матч Открытия" not in names


def test_parse_divisions_dedupes_and_builds_url():
    divisions = scraper.parse_divisions(fixture("main.html"))
    ids = [d.chlhl_id for d in divisions]
    assert len(ids) == len(set(ids))
    assert ids[0] == 1067194
    assert divisions[0].url == "https://chlhl.ru/tournament/1067194"


def test_parse_divisions_empty():
    assert scraper.parse_divisions("<html><body></body></html>") == []


# --------------------------------------------------------------- parse_teams

def test_parse_teams_html():
    teams = scraper.parse_teams_html(fixture("teams.html"), 1067194)
    assert len(teams) == 3
    by_name = {t.name: t for t in teams}
    assert by_name["Урал"].chlhl_id == 1277249
    assert by_name["Сириус"].division_chlhl_id == 1067194
    assert by_name["Модерн Гласс"].chlhl_id == 1410309


def test_parse_teams_html_empty():
    assert scraper.parse_teams_html("<html></html>", 1) == []


# ------------------------------------------------------- parse_matches_list

def test_parse_matches_list_played():
    matches = scraper.parse_matches_list_html(fixture("division.html"), 1067194,
                                              today=TODAY)
    by_id = {m.chlhl_id: m for m in matches}
    played = by_id[5923752]
    assert played.team1_name == "Урал"
    assert played.team2_name == "Фаворит"
    assert (played.score1, played.score2) == (5, 2)
    assert played.is_played is True
    assert played.date == "2026-10-22"
    assert played.time == "22:15"


def test_parse_matches_list_future_dash_scores():
    matches = scraper.parse_matches_list_html(fixture("division.html"), 1067194,
                                              today=TODAY)
    by_id = {m.chlhl_id: m for m in matches}
    upcoming = by_id[5975999]
    assert upcoming.score1 is None and upcoming.score2 is None
    assert upcoming.is_played is False
    assert upcoming.date == "2026-12-05"
    assert upcoming.time == "20:15"


def test_parse_matches_list_division_and_dedupe():
    matches = scraper.parse_matches_list_html(
        fixture("division.html") + fixture("division.html"), 1067194,
        today=TODAY)
    assert all(m.division_chlhl_id == 1067194 for m in matches)
    ids = [m.chlhl_id for m in matches]
    assert len(ids) == len(set(ids)) == 4


def test_parse_matches_list_empty():
    assert scraper.parse_matches_list_html("<html></html>", 1067194) == []


# -------------------------------------------------------- parse_match_details

def test_parse_match_details_stadium_address_teams():
    details = scraper.parse_match_details_html(fixture("match.html"))
    assert details["stadium"] == "Академия хоккея Трактор"
    # адрес — всё после первой запятой, лишние пробелы схлопнуты
    assert details["address"] == "Челябинск, ул. Академика Макеева, 39"
    assert details["team1_id"] == 1277249
    assert details["team2_id"] == 1410309


def test_parse_match_details_missing_fields():
    details = scraper.parse_match_details_html("<html><body></body></html>")
    assert details == {"stadium": None, "address": None,
                       "team1_id": None, "team2_id": None}


async def test_partial_division_failure_preserves_successful_results(monkeypatch):
    divisions = [scraper.Division('one', 'https://test/one', 1), scraper.Division('two', 'https://test/two', 2)]
    async def fetch(url):
        if '/one' in url:
            raise RuntimeError('page failure')
        if url.endswith('/teams'):
            return '<html></html>'
        if '/match/' in url:
            return None
        return fixture('division.html')
    monkeypatch.setattr(scraper, 'fetch', fetch)
    teams, matches, successful = await scraper._gather_with_details(divisions)
    assert successful == {2}
    assert matches and all(m.division_chlhl_id == 2 for m in matches)


def test_score_status_distinguishes_scheduled_and_unparseable():
    match_html = '<div class="blk-tprofile__mo-item"><a class="blk-tprofile__mo-link" href="/match/1"><td class="blk-tprofile__mo-score-cell--goals">{}</td><td class="blk-tprofile__mo-score-cell--goals">{}</td></a></div>'
    assert scraper.parse_matches_list_html(match_html.format('-', '-'), 1)[0].status == 'scheduled'
    invalid = scraper.parse_matches_list_html(match_html.format('ошибка', '-'), 1)[0]
    assert invalid.status == 'unknown' and invalid.score1 is None and invalid.score2 is None
    assert scraper.parse_matches_list_html(match_html.format('0', '0'), 1)[0].status == 'finished'


def test_explicit_year_and_invalid_time_are_not_guessed():
    assert scraper.normalize_date('22 ОКТ. 2025', '', today=TODAY) == '2025-10-22'
    assert scraper.normalize_date('31 ФЕВ. 2025', '', today=TODAY) is None
    html = '''<div class="blk-tprofile__mo-item"><a class="blk-tprofile__mo-link" href="/match/1">
      <div class="blk-tprofile__mo-date-time">22 ОКТ. 2025 / СР / 29:70</div>
      <td class="blk-tprofile__mo-score-cell--goals">-</td><td class="blk-tprofile__mo-score-cell--goals">-</td>
      </a></div>'''
    match = scraper.parse_matches_list_html(html, 1, today=TODAY)[0]
    assert match.date == '2025-10-22' and match.time is None


def test_retry_after_seconds():
    assert scraper.retry_after_seconds('120') == 120
    assert scraper.retry_after_seconds('invalid') is None
    assert scraper.retry_after_seconds(None) is None


def test_match_details_preserve_team_sides_when_link_is_missing():
    first_missing = '''<a class="blk-matchheader__team-link" href="/team">A</a>
        <a class="blk-matchheader__team-link" href="/?team_id=22">B</a>'''
    details = scraper.parse_match_details_html(first_missing)
    assert details['team1_id'] is None and details['team2_id'] == 22
    single = '<a class="blk-matchheader__team-link" href="/?team_id=22">B</a>'
    details = scraper.parse_match_details_html(single)
    assert details['team1_id'] is None and details['team2_id'] is None


async def test_partial_match_list_does_not_mark_division_complete(monkeypatch):
    division = scraper.Division('Лига', 'https://test/one', 1)
    partial = fixture('division.html') + '<div class="blk-tprofile__mo-item">без ссылки</div>'
    async def fetch(url):
        if url.endswith('/teams'):
            return fixture('teams.html')
        return partial
    monkeypatch.setattr(scraper, 'fetch', fetch)
    teams, matches, successful = await scraper._gather_with_details([division])
    assert teams and not matches and not successful


async def test_partial_score_or_team_name_prevents_division_completion(monkeypatch):
    division = scraper.Division('Лига', 'https://test/one', 1)
    original = fixture('division.html')
    variants = [original.replace('>5</td>', '>?</td>', 1),
                original.replace('<div class="blk-tprofile__mo-team">Урал</div>', '', 1)]
    assert all(value != original for value in variants)
    for page in variants:
        async def fetch(url):
            return fixture('teams.html') if url.endswith('/teams') else page
        monkeypatch.setattr(scraper, 'fetch', fetch)
        _, matches, successful = await scraper._gather_with_details([division])
        assert not matches and not successful


async def test_fetch_respects_rate_limit_and_stops_on_block(monkeypatch):
    responses = [(429, {'Retry-After': '4'}, 'limited'), (200, {}, 'ok')]
    calls = []
    delays = []
    class Response:
        def __init__(self, status, headers, body):
            self.status, self.headers, self.body = status, headers, body
        async def __aenter__(self): return self
        async def __aexit__(self, *args): pass
        async def text(self): return self.body
    class Session:
        def __init__(self, **kwargs): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *args): pass
        def get(self, url):
            calls.append(url)
            return Response(*responses.pop(0))
    async def sleep(seconds): delays.append(seconds)
    monkeypatch.setattr(scraper.aiohttp, 'ClientSession', Session)
    monkeypatch.setattr(scraper.asyncio, 'sleep', sleep)
    assert await scraper.fetch('https://test/site') == 'ok'
    assert len(calls) == 2 and 4 in delays
    responses[:] = [(468, {}, 'blocked')]
    calls.clear()
    assert await scraper.fetch('https://test/site') is None
    assert len(calls) == 1


def test_parse_full_standings_and_reject_partial_or_sidebar():
    html = fixture('standings.html')
    rows = scraper.parse_standings_html(html)
    assert len(rows) == 2
    assert (rows[0].position, rows[0].team_id, rows[0].team_name) == (1, 101, 'Команда & А')
    assert (rows[0].games, rows[0].wins, rows[0].draws, rows[0].losses) == (8, 6, 1, 1)
    assert (rows[0].goals_for, rows[0].goals_against, rows[0].points) == (40, 19, 13)
    assert rows[1].points == 0
    assert scraper.parse_standings_html(html.replace('40 - 19', '?')) is None
    assert scraper.parse_standings_html(html.replace('team_id=102', 'team_id=101')) is None
    assert scraper.parse_standings_html('<table class="blk-tournamentswidget__content"></table>') is None
    assert scraper.parse_standings_html('<table class="table table--table"></table>') is None


async def test_fetch_standings_isolates_failures(monkeypatch):
    divisions = [scraper.Division('А', 'https://test/a', 1), scraper.Division('Б', 'https://test/b', 2)]
    async def fetch(url):
        return fixture('standings.html') if url.endswith('/a/tables') else None
    monkeypatch.setattr(scraper, 'fetch', fetch)
    result = await scraper.fetch_standings(divisions)
    assert set(result) == {1} and len(result[1]) == 2
