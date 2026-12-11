# -*- coding: utf-8 -*-
"""Асинхронный скрапер сайта Челябинской любительской хоккейной лиги (chlhl.ru).

Возвращает кортеж ``(divisions, teams, matches)``:

- ``divisions`` — список дивизионов (турниров) с главной страницы;
- ``teams``     — команды каждого дивизиона;
- ``matches``   — матчи дивизионов (прошедшие и будущие) с деталями со
  страниц матчей (стадион, адрес, id команд).

Разделение ответственности: модуль не знает о БД и Telegram; функции разбора
HTML — чистые (принимают текст страницы и возвращают датаклассы), их удобно
тестировать на HTML-фикстурах без сети.
"""
from __future__ import annotations

import asyncio
import html as html_module
import logging
import re
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Iterable, Optional

import aiohttp
from bs4 import BeautifulSoup

log = logging.getLogger(__name__)

BASE_URL = "https://chlhl.ru"
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    )
}

# Служебные/завершённые турниры, которые не являются дивизионами
EXCLUDED_DIVISIONS = {"Чемпионат", "Матч Открытия"}

# Вежливость: не более N одновременных запросов, небольшая пауза между ними
CONCURRENCY_LIMIT = 5
REQUEST_PAUSE = 0.05
REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=30)
RETRIES = 3
RETRY_PAUSE = 2.0


@dataclass
class Division:
    name: str
    url: str
    chlhl_id: int


@dataclass
class Team:
    chlhl_id: int
    name: str
    division_chlhl_id: int


@dataclass
class Match:
    chlhl_id: int
    division_chlhl_id: int
    date: str                       # ISO YYYY-MM-DD (или пусто, если не разобралось)
    time: str
    team1_name: str
    team2_name: str
    score1: Optional[int] = None
    score2: Optional[int] = None
    is_played: bool = False
    team1_id: Optional[int] = None
    team2_id: Optional[int] = None
    stadium: Optional[str] = None
    address: Optional[str] = None


MONTHS = {
    "янв": 1, "фев": 2, "мар": 3, "апр": 4, "мая": 5, "май": 5, "июн": 6,
    "июл": 7, "авг": 8, "сен": 9, "окт": 10, "ноя": 11, "дек": 12,
}

# ПН=0, ВТ=1, ..., ВС=6 (совпадает с weekday() у datetime.date)
WEEKDAYS = {"ПН": 0, "ВТ": 1, "СР": 2, "ЧТ": 3, "ПТ": 4, "СБ": 5, "ВС": 6}

DATE_RE = re.compile(r"(\d{1,2})\s+([а-яё]+)", re.IGNORECASE)


def clean_text(value: Optional[str]) -> Optional[str]:
    """Убирает HTML-сущности, лишние пробелы и переводы строк."""
    if value is None:
        return None
    return re.sub(r"\s+", " ", html_module.unescape(value)).strip()


def normalize_date(date_text: str, weekday_text: str = "",
                   today: Optional[date] = None) -> Optional[str]:
    """Приводит дату сайта к ISO ``YYYY-MM-DD``.

    Сайт отдаёт даты без года (например ``"22 ОКТ."`` вместе с днём недели
    ``"ЧТ"``), поэтому год восстанавливается: берётся ближайший к ``today``
    год, для которого дата существует и день недели совпадает (в пределах
    ±200 дней). Если совпадений по дню недели нет — берётся ближайшая дата
    без учёта дня недели. Неразбираемый ввод даёт ``None``.
    """
    today = today or date.today()
    match = DATE_RE.search(date_text or "")
    if not match:
        return None
    day = int(match.group(1))
    month = MONTHS.get(match.group(2).lower()[:3])
    if month is None:
        return None

    weekday = WEEKDAYS.get((weekday_text or "").strip().upper()[:2])

    candidates: list[date] = []
    for year in (today.year, today.year + 1, today.year - 1):
        try:
            candidates.append(date(year, month, day))
        except ValueError:
            continue

    if weekday is not None:
        exact = [d for d in candidates
                 if d.weekday() == weekday and abs((d - today).days) <= 200]
        if exact:
            return min(exact, key=lambda d: abs((d - today).days)).isoformat()

    # Без подтверждения год не угадываем: это может быть матч другого сезона.
    log.warning("Не удалось определить год даты %r (день недели %r)", date_text, weekday_text)
    return None


def parse_divisions(page_html: str) -> list[Division]:
    """Разбирает навигацию главной страницы в список дивизионов.

    Берутся ссылки ``a.blk-nav__drop-link`` с ``/tournament/`` в href;
    служебные турниры (см. ``EXCLUDED_DIVISIONS``) исключаются, дубли —
    отфильтровываются.
    """
    soup = BeautifulSoup(page_html, "lxml")
    out: list[Division] = []
    seen: set[int] = set()
    for link in soup.select("a.blk-nav__drop-link"):
        href = link.get("href") or ""
        match = re.search(r"/tournament/(\d+)", href)
        if not match:
            continue
        name = clean_text(link.get_text())
        if not name or name in EXCLUDED_DIVISIONS:
            continue
        chlhl_id = int(match.group(1))
        if chlhl_id in seen:
            continue
        seen.add(chlhl_id)
        out.append(Division(name=name, url=BASE_URL + href, chlhl_id=chlhl_id))
    return out


def parse_teams_html(page_html: str, division_chlhl_id: int) -> list[Team]:
    """Разбирает страницу ``{division.url}/teams`` в список команд."""
    soup = BeautifulSoup(page_html, "lxml")
    out: list[Team] = []
    for link in soup.select("a.blk-tteams__link"):
        match = re.search(r"team_id=(\d+)", link.get("href") or "")
        if not match:
            continue
        name_el = link.select_one("div.blk-tteams__name")
        name = clean_text(name_el.get_text()) if name_el else None
        if not name:
            continue
        out.append(Team(chlhl_id=int(match.group(1)), name=name,
                        division_chlhl_id=division_chlhl_id))
    return out


def parse_matches_list_html(page_html: str, division_chlhl_id: int,
                            today: Optional[date] = None) -> list[Match]:
    """Разбирает страницу дивизиона в список матчей.

    Матчи лежат в блоках ``div.blk-tprofile__mo-item`` (секциях «Прошедшие
    матчи» и «Будущие матчи»). Дата и время — ``div.blk-tprofile__mo-date-time``
    в формате ``"22 ОКТ. / ЧТ / 22:15"`` (разбивается по ``/``); счёт —
    ``td.blk-tprofile__mo-score-cell--goals``, матч считается сыгранным, если
    первый счёт не ``-``.
    """
    soup = BeautifulSoup(page_html, "lxml")
    out: list[Match] = []
    seen: set[int] = set()
    for item in soup.select("div.blk-tprofile__mo-item"):
        link = item.select_one("a.blk-tprofile__mo-link")
        if link is None:
            continue
        id_match = re.search(r"/match/(\d+)", link.get("href") or "")
        if not id_match:
            continue
        chlhl_id = int(id_match.group(1))
        if chlhl_id in seen:
            continue
        seen.add(chlhl_id)

        dt_el = item.select_one("div.blk-tprofile__mo-date-time")
        parts = [p.strip() for p in (dt_el.get_text() if dt_el else "").split("/")]
        date_part = parts[0] if parts else ""
        weekday_part = parts[1] if len(parts) > 1 else ""
        time_part = parts[2] if len(parts) > 2 else ""

        teams = [clean_text(el.get_text()) or ""
                 for el in item.select("div.blk-tprofile__mo-team")]
        while len(teams) < 2:
            teams.append("")

        scores: list[Optional[int]] = [None, None]
        score_cells = item.select("td.blk-tprofile__mo-score-cell--goals")
        for i, cell in enumerate(score_cells[:2]):
            raw = clean_text(cell.get_text())
            if raw and raw != "-":
                try:
                    scores[i] = int(raw)
                except ValueError:
                    scores[i] = None

        is_played = all(score is not None and score >= 0 for score in scores)

        out.append(Match(
            chlhl_id=chlhl_id,
            division_chlhl_id=division_chlhl_id,
            date=normalize_date(date_part, weekday_part, today=today) or "",
            time=time_part or "",
            team1_name=teams[0],
            team2_name=teams[1],
            score1=scores[0],
            score2=scores[1],
            is_played=is_played,
        ))
    return out


def parse_match_details_html(page_html: str) -> dict:
    """Разбирает страницу ``https://chlhl.ru/match/{id}``.

    Возвращает ``{"stadium", "address", "team1_id", "team2_id"}``:
    стадион и адрес — ``div.blk-matchheader__stadium`` (атрибут ``title`` в
    формате ``"Стадион, адрес"``, разделение по первой запятой); id команд —
    ``a.blk-matchheader__team-link`` (параметр ``team_id``). Если данных нет,
    соответствующее поле равно ``None`` — матчу не пропускать страницу молча
    это не мешает: вызывающий код логирует такие случаи.
    """
    soup = BeautifulSoup(page_html, "lxml")
    result = {"stadium": None, "address": None, "team1_id": None, "team2_id": None}

    stadium_el = soup.select_one("div.blk-matchheader__stadium")
    if stadium_el is not None:
        title = clean_text(stadium_el.get("title") or stadium_el.get_text())
        if title:
            if "," in title:
                stadium, address = title.split(",", 1)
                result["stadium"] = stadium.strip()
                result["address"] = address.strip() or None
            else:
                result["stadium"] = title

    team_ids: list[int] = []
    for link in soup.select("a.blk-matchheader__team-link"):
        match = re.search(r"team_id=(\d+)", link.get("href") or "")
        if match and int(match.group(1)) not in team_ids:
            team_ids.append(int(match.group(1)))
    if team_ids:
        result["team1_id"] = team_ids[0]
        if len(team_ids) > 1:
            result["team2_id"] = team_ids[1]
    return result


async def fetch(url: str) -> Optional[str]:
    """Вежливо скачивает страницу: таймаут, ретраи с паузой, общий семафор.

    Возвращает текст страницы или ``None`` (в т.ч. при троттлинге сайта —
    HTTP 468 и другие коды); решение о пропуске страницы принимает вызывающий
    код, частичные данные допустимы.
    """
    async with _fetch_semaphore:
        await asyncio.sleep(REQUEST_PAUSE)
        for attempt in range(1, RETRIES + 1):
            try:
                async with aiohttp.ClientSession(
                        timeout=REQUEST_TIMEOUT, headers=HEADERS) as session:
                    async with session.get(url) as response:
                        if response.status == 200:
                            return await response.text()
                        body = (await response.text())[:200]
                        log.warning("HTTP %s при запросе %s (попытка %s/%s): %s",
                                    response.status, url, attempt, RETRIES, body)
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                log.warning("Ошибка запроса %s (попытка %s/%s): %s",
                            url, attempt, RETRIES, exc)
            if attempt < RETRIES:
                await asyncio.sleep(RETRY_PAUSE * attempt)
        log.error("Не удалось получить страницу %s после %s попыток", url, RETRIES)
        return None


_fetch_semaphore = asyncio.Semaphore(CONCURRENCY_LIMIT)


async def _gather_with_details(divisions: list[Division]) -> tuple[list[Team], list[Match], set[int]]:
    """Собирает команды, списки матчей и детали матчей по всем дивизионам."""
    teams: list[Team] = []
    matches: list[Match] = []
    successful: set[int] = set()

    async def process_division(division: Division) -> None:
        teams_html = await fetch(f"{division.url}/teams")
        if teams_html:
            teams.extend(parse_teams_html(teams_html, division.chlhl_id))
        else:
            log.warning("Страница команд недоступна: %s", division.name)

        page_html = await fetch(division.url)
        if not page_html:
            log.warning("Страница дивизиона недоступна: %s", division.name)
            return
        division_matches = parse_matches_list_html(page_html, division.chlhl_id)
        if not division_matches:
            log.warning("Список матчей пуст или не распознан: %s", division.name)
            return
        successful.add(division.chlhl_id)

        await asyncio.gather(*[
            _enrich_match_details(m) for m in division_matches
        ])
        matches.extend(division_matches)

    await asyncio.gather(*[process_division(d) for d in divisions])
    return teams, matches, successful


async def _enrich_match_details(match: Match) -> None:
    """Дополняет матч деталями со страницы матча (стадион, адрес, id команд)."""
    details_html = await fetch(f"{BASE_URL}/match/{match.chlhl_id}")
    if not details_html:
        log.warning("Страница матча %s недоступна — детали пропущены", match.chlhl_id)
        return
    details = parse_match_details_html(details_html)
    match.stadium = details.get("stadium")
    match.address = details.get("address")
    match.team1_id = details.get("team1_id")
    match.team2_id = details.get("team2_id")
    if match.team1_id is None or match.team2_id is None:
        log.warning("У матча %s (%s – %s) не найдены id команд: %s",
                    match.chlhl_id, match.team1_name, match.team2_name, details)


async def run_scraper(with_status: bool = False):
    """Полный цикл сбора: дивизионы → команды → матчи → детали матчей.

    Недоступность отдельных страниц не обнуляет весь сбор. Возвращает
    кортеж ``(divisions, teams, matches)`` (возможно частичный).
    """
    main_html = await fetch(BASE_URL + "/")
    if not main_html:
        log.error("Главная страница chlhl.ru недоступна — обновление пропущено")
        return ([], [], [], set()) if with_status else ([], [], [])
    divisions = parse_divisions(main_html)
    if not divisions:
        log.warning("Дивизионы не найдены на главной странице")
        return ([], [], [], set()) if with_status else ([], [], [])

    teams, matches, successful = await _gather_with_details(divisions)
    log.info("Собрано: дивизионов %s, команд %s, матчей %s",
             len(divisions), len(teams), len(matches))
    return (divisions, teams, matches, successful) if with_status else (divisions, teams, matches)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    divs, tms, mts = asyncio.run(run_scraper())
    played = sum(1 for m in mts if m.is_played)
    print(f"Дивизионов: {len(divs)}, команд: {len(tms)}, матчей: {len(mts)} "
          f"(сыграно: {played}, будущих: {len(mts) - played})")
    for d in divs:
        print(" -", d.chlhl_id, d.name, d.url)
