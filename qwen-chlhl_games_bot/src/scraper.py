import aiohttp
from bs4 import BeautifulSoup
import asyncio
import re
import logging
from datetime import date

# Сокращённые названия месяцев на сайте (верхний регистр, возможна точка в конце)
MONTHS = {
    'ЯНВ': 1, 'ФЕВ': 2, 'МАР': 3, 'АПР': 4, 'МАЙ': 5, 'МАЯ': 5,
    'ИЮН': 6, 'ИЮЛ': 7, 'АВГ': 8, 'СЕН': 9, 'ОКТ': 10, 'НОЯ': 11, 'ДЕК': 12,
}
WEEKDAYS = {'ПН': 0, 'ВТ': 1, 'СР': 2, 'ЧТ': 3, 'ПТ': 4, 'СБ': 5, 'ВС': 6}


def normalize_date(day_month, weekday='', today=None):
    """Приводит дату вида '22 ОКТ.' (+ день недели 'ЧТ') к ISO YYYY-MM-DD.

    Год на сайте не указывается. День недели позволяет однозначно выбрать год
    среди кандидатов (в окне ±1 год совпадение по дню недели единственно).
    Если день недели не распознан — отталкиваемся от хоккейного сезона (авг–май).
    """
    m = re.match(r'(\d{1,2})\s+([А-Яа-яЁё.]+)', day_month.strip())
    if not m:
        return day_month
    day = int(m.group(1))
    mon_raw = m.group(2).upper().replace('.', '').replace('Ё', 'Е')
    month = next((v for k, v in MONTHS.items() if mon_raw.startswith(k)), None)
    if not month:
        return day_month

    today = today or date.today()
    wd = WEEKDAYS.get(weekday.strip().upper().replace('.', ''))
    candidates = []
    for year in (today.year - 1, today.year, today.year + 1):
        try:
            d = date(year, month, day)
        except ValueError:
            continue
        if wd is None or d.weekday() == wd:
            candidates.append(d)
    if len(candidates) == 1:
        return candidates[0].isoformat()
    if candidates:
        return min(candidates, key=lambda d: abs((d - today).days)).isoformat()

    season_start = today.year if today.month >= 8 else today.year - 1
    year = season_start if month >= 8 else season_start + 1
    try:
        return date(year, month, day).isoformat()
    except ValueError:
        return day_month


async def fetch(session, url, retries=2):
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
    timeout = aiohttp.ClientTimeout(total=30)
    for _ in range(retries):
        try:
            async with session.get(url, headers=headers, timeout=timeout) as response:
                if response.status == 200:
                    return await response.text()
                logging.warning(f"Fetch {url}: статус {response.status}")
        except Exception as e:
            logging.error(f"Fetch error {url}: {e}")
            await asyncio.sleep(1)
    logging.warning(f"Не удалось загрузить {url} за {retries} попыток")
    return None


def parse_divisions(html):
    soup = BeautifulSoup(html, 'lxml')
    divisions = []
    for link in soup.find_all('a', class_='blk-nav__drop-link'):
        name = link.text.strip()
        href = link.get('href', '')
        # Игнорируем общую страницу "Чемпионат" и завершенные турниры
        if '/tournament/' in href and name not in ['Чемпионат', 'Матч Открытия']:
            divisions.append({
                'name': name,
                'url': 'https://chlhl.ru' + href,
                'chlhl_id': int(href.split('/')[-1])
            })
    return divisions


def parse_teams_html(html):
    soup = BeautifulSoup(html, 'lxml')
    teams = []
    for link in soup.find_all('a', class_='blk-tteams__link'):
        name_div = link.find('div', class_='blk-tteams__name')
        name = name_div.text.strip() if name_div else ""
        m = re.search(r'team_id=(\d+)', link.get('href', ''))
        if m and name:
            teams.append({'chlhl_id': int(m.group(1)), 'name': name})
    return teams


def parse_matches_list_html(html):
    soup = BeautifulSoup(html, 'lxml')
    matches = []
    for item in soup.find_all('div', class_='blk-tprofile__mo-item'):
        link = item.find('a', class_='blk-tprofile__mo-link')
        if not link:
            continue
        match_id = re.search(r'/match/(\d+)', link.get('href', ''))
        if not match_id:
            continue

        date_time = item.find('div', class_='blk-tprofile__mo-date-time')
        dt_text = date_time.text.strip() if date_time else ""
        parts = [p.strip() for p in dt_text.split("/")]
        day_month = parts[0] if parts else ""
        weekday = parts[1] if len(parts) >= 2 else ""
        time_str = parts[2] if len(parts) >= 3 else ""
        date_str = normalize_date(day_month, weekday) if day_month else ""

        teams = [t.text.strip() for t in item.find_all('div', class_='blk-tprofile__mo-team')]
        scores = [s.text.strip() for s in item.find_all('td', class_='blk-tprofile__mo-score-cell--goals')]
        is_played = bool(scores) and scores[0] != '-'

        matches.append({
            'chlhl_id': int(match_id.group(1)), 'date': date_str, 'time': time_str,
            'team1_name': teams[0] if len(teams) > 0 else '', 'team2_name': teams[1] if len(teams) > 1 else '',
            'score1': int(scores[0]) if is_played else None, 'score2': int(scores[1]) if is_played else None,
            'is_played': is_played
        })
    return matches


def parse_match_details_html(html, match_data):
    soup = BeautifulSoup(html, 'lxml')
    stadium_el = soup.find('div', class_='blk-matchheader__stadium')
    if stadium_el:
        title = stadium_el.get('title', '')
        parts = title.split(',')
        match_data['stadium'] = parts[0].strip()
        match_data['address'] = ','.join(parts[1:]).strip() if len(parts) > 1 else ""

    team_links = soup.find_all('a', class_='blk-matchheader__team-link')
    for i, tl in enumerate(team_links[:2]):
        m = re.search(r'team_id=(\d+)', tl.get('href', ''))
        if m:
            match_data[f'team{i+1}_id'] = int(m.group(1))
    return match_data


async def run_scraper():
    async with aiohttp.ClientSession() as session:
        html = await fetch(session, 'https://chlhl.ru/')
        if not html:
            logging.warning("Главная страница chlhl.ru недоступна — обновление пропущено")
            return [], [], []
        divisions = parse_divisions(html)

        # Собираем команды
        all_teams = []
        results = await asyncio.gather(*[parse_teams(session, div) for div in divisions])
        for div, teams in zip(divisions, results):
            for t in teams:
                t['division_chlhl_id'] = div['chlhl_id']
                all_teams.append(t)

        # Собираем список матчей
        match_results = await asyncio.gather(*[parse_matches_list(session, div) for div in divisions])
        raw_matches = []
        for div, matches in zip(divisions, match_results):
            for m in matches:
                m['division_chlhl_id'] = div['chlhl_id']
                raw_matches.append(m)

        # Асинхронно идем на страницу каждого матча, чтобы узнать стадион и адрес
        sem = asyncio.Semaphore(20)  # Ограничение, чтобы не положить сайт

        async def fetch_with_sem(m):
            async with sem:
                return await parse_match_details(session, m)

        detailed_matches = await asyncio.gather(*[fetch_with_sem(m) for m in raw_matches])
        for m in detailed_matches:
            if not m.get('team1_id') or not m.get('team2_id'):
                logging.warning(
                    f"Матч {m.get('chlhl_id')} без id команд: "
                    f"{m.get('team1_name')} - {m.get('team2_name')}")
        return divisions, all_teams, detailed_matches


async def parse_teams(session, division):
    html = await fetch(session, f"{division['url']}/teams")
    if not html:
        return []
    return parse_teams_html(html)


async def parse_matches_list(session, division):
    html = await fetch(session, division['url'])
    if not html:
        return []
    return parse_matches_list_html(html)


async def parse_match_details(session, match_data):
    html = await fetch(session, f"https://chlhl.ru/match/{match_data['chlhl_id']}")
    if not html:
        return match_data
    return parse_match_details_html(html, match_data)