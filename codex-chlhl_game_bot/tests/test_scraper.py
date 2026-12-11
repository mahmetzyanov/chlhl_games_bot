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
