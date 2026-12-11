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
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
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


@dataclass(frozen=True)
class Standing:
    position: int
    team_id: int
    team_name: str
    games: int
    wins: int
    draws: int
    losses: int
    goals_for: int
    goals_against: int
    points: int


@dataclass
class Match:
    chlhl_id: int
    division_chlhl_id: int
    date: Optional[str]             # ISO YYYY-MM-DD, либо None
    time: Optional[str]
    team1_name: str
    team2_name: str
    score1: Optional[int] = None
    score2: Optional[int] = None
    is_played: bool = False
    team1_id: Optional[int] = None
    team2_id: Optional[int] = None
    stadium: Optional[str] = None
    address: Optional[str] = None
    status: str = "unknown"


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
    ±200 дней). Если совпадения нет, год не угадывается.
    """
    today = today or date.today()
    match = DATE_RE.search(date_text or "")
    if not match:
        return None
    day = int(match.group(1))
    month = MONTHS.get(match.group(2).lower()[:3])
    if month is None:
        return None

    year_match = re.search(r"\b(?:19|20)\d{2}\b", date_text)
    if year_match:
        try:
            return date(int(year_match.group()), month, day).isoformat()
        except ValueError:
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


def parse_standings_html(page_html: str) -> Optional[list[Standing]]:
    """Полная таблица турнира; неполный разбор не заменяет сохранённые данные."""
    soup = BeautifulSoup(page_html, "lxml")
    tables = soup.select("table.table--table")
    if len(tables) != 1:
        log.warning("Турнирная таблица отсутствует или неоднозначна")
        return None
    rows = tables[0].select("tr.table__row")
    if not rows:
        return None
    team_rows = [row for row in tables[0].select('tr') if row.select_one('td.table__cell--team')]
    if len(team_rows) != len(rows):
        log.warning("В турнирной таблице обнаружены нераспознанные строки команд")
        return None
    result = []
    seen = set()
    try:
        for row in rows:
            def cell(name: str):
                element = row.select_one(f"td.table__cell--{name}")
                if element is None:
                    raise ValueError(f"нет поля {name}")
                return element

            team_cell = cell("team")
            link = team_cell.select_one("a[href]")
            match = re.search(r"[?&]team_id=(\d+)(?:&|$)", link.get("href", "")) if link else None
            name = clean_text(team_cell.get_text(" ", strip=True))
            if not match or not name:
                raise ValueError("нет идентификатора или названия команды")
            source_id = int(match.group(1))
            if source_id in seen:
                raise ValueError("повторяющаяся команда")
            seen.add(source_id)
            score = re.fullmatch(r"\s*(\d+)\s*[-:–—]\s*(\d+)\s*",
                                 cell("goals-scored_goals-missed").get_text(" ", strip=True))
            if not score:
                raise ValueError("неверные данные о шайбах")
            numbers = [int(cell(field).get_text(strip=True)) for field in
                       ("number", "games-number", "wins", "draws", "losses", "points")]
            position, games, wins, draws, losses, points = numbers
            if position < 1 or min(games, wins, draws, losses) < 0:
                raise ValueError("недопустимые показатели")
            result.append(Standing(position, source_id, name, games, wins, draws,
                                   losses, int(score.group(1)), int(score.group(2)), points))
    except (ValueError, TypeError, AttributeError) as exc:
        log.warning("Неполная турнирная таблица: %s", exc)
        return None
    return result


async def fetch_standings(divisions: list[Division]) -> dict[int, list[Standing]]:
    """Собирает таблицы отдельно, не обнуляя данные при отказе одной страницы."""
    async def one(division: Division):
        html = await fetch(f"{division.url.rstrip('/')}/tables")
        return division.chlhl_id, parse_standings_html(html) if html else None

    results = await asyncio.gather(*(one(d) for d in divisions), return_exceptions=True)
    parsed = {}
    for division, result in zip(divisions, results):
        if isinstance(result, BaseException):
            log.warning("Не удалось собрать таблицу дивизиона %s: %s", division.name, result)
        elif result[1] is not None:
            parsed[result[0]] = result[1]
        else:
            log.warning("Турнирная таблица дивизиона %s недоступна или неполна", division.name)
    return parsed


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
            log.warning("Пропущен матч без ссылки в дивизионе %s", division_chlhl_id)
            continue
        id_match = re.search(r"/match/(\d+)", link.get("href") or "")
        if not id_match:
            log.warning("Пропущен матч без идентификатора в дивизионе %s", division_chlhl_id)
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
        time_match = re.fullmatch(r"([01]?\d|2[0-3]):([0-5]\d)", time_part)
        normalized_time = (f"{int(time_match.group(1)):02d}:{time_match.group(2)}"
                           if time_match else None)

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
        raw_scores = [clean_text(cell.get_text()) for cell in score_cells[:2]]
        status = ("finished" if is_played else
                  "scheduled" if len(raw_scores) == 2 and all(value == "-" for value in raw_scores)
                  else "unknown")
        if status == "unknown":
            scores = [None, None]
            log.warning("Не удалось определить статус матча %s", chlhl_id)

        out.append(Match(
            chlhl_id=chlhl_id,
            division_chlhl_id=division_chlhl_id,
            date=normalize_date(date_part, weekday_part, today=today),
            time=normalized_time,
            team1_name=teams[0],
            team2_name=teams[1],
            score1=scores[0],
            score2=scores[1],
            is_played=is_played,
            status=status,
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

    links = soup.select("a.blk-matchheader__team-link")
    # При единственной ссылке её позиция неизвестна — не угадываем сторону.
    if len(links) >= 2:
        for index, link in enumerate(links[:2], start=1):
            match = re.search(r"team_id=(\d+)", link.get("href") or "")
            if match:
                result[f"team{index}_id"] = int(match.group(1))
    return result


def retry_after_seconds(value: str | None) -> float | None:
    """Задержка из Retry-After: число секунд или HTTP-дата."""
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        try:
            parsed = parsedate_to_datetime(value)
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return max(0.0, (parsed - datetime.now(timezone.utc)).total_seconds())
        except (TypeError, ValueError, OverflowError):
            return None


async def fetch(url: str) -> Optional[str]:
    """Вежливо скачивает страницу: таймаут, ретраи с паузой, общий семафор.

    Возвращает текст страницы или ``None`` (в т.ч. при троттлинге сайта —
    HTTP 468 и другие коды); решение о пропуске страницы принимает вызывающий
    код, частичные данные допустимы.
    """
    async with _fetch_semaphore:
        await asyncio.sleep(REQUEST_PAUSE)
        for attempt in range(1, RETRIES + 1):
            retry_delay = RETRY_PAUSE * attempt
            try:
                async with aiohttp.ClientSession(
                        timeout=REQUEST_TIMEOUT, headers=HEADERS) as session:
                    async with session.get(url) as response:
                        if response.status == 200:
                            return await response.text()
                        body = (await response.text())[:200]
                        log.warning("HTTP %s при запросе %s (попытка %s/%s): %s",
                                    response.status, url, attempt, RETRIES, body)
                        if response.status == 468:
                            return None
                        if response.status == 429:
                            advised = retry_after_seconds(response.headers.get("Retry-After"))
                            if advised is not None:
                                retry_delay = max(retry_delay, advised)
                            if retry_delay > 60:
                                log.warning("Повтор запроса отложен до следующего обновления: %s", url)
                                return None
                        elif 400 <= response.status < 500:
                            return None
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                log.warning("Ошибка запроса %s (попытка %s/%s): %s",
                            url, attempt, RETRIES, exc)
            if attempt < RETRIES:
                await asyncio.sleep(retry_delay)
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
        items = BeautifulSoup(page_html, "lxml").select("div.blk-tprofile__mo-item")
        missing_id = any(not item.select_one("a.blk-tprofile__mo-link[href*='/match/']") or
                         not re.search(r"/match/\d+", item.select_one("a.blk-tprofile__mo-link").get("href", ""))
                         for item in items)
        incomplete = any(m.status == "unknown" or not m.team1_name or not m.team2_name
                         for m in division_matches)
        if missing_id or incomplete:
            log.warning("Неполный список матчей дивизиона %s — обновление пропущено", division.name)
            return
        successful.add(division.chlhl_id)

        detail_results = await asyncio.gather(*[
            _enrich_match_details(m) for m in division_matches
        ], return_exceptions=True)
        for match, result in zip(division_matches, detail_results):
            if isinstance(result, BaseException):
                log.warning("Ошибка деталей матча %s: %s", match.chlhl_id, result)
        matches.extend(division_matches)

    results = await asyncio.gather(*[process_division(d) for d in divisions],
                                   return_exceptions=True)
    for division, result in zip(divisions, results):
        if isinstance(result, BaseException):
            successful.discard(division.chlhl_id)
            log.warning("Ошибка обработки дивизиона %s: %s", division.name, result)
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
