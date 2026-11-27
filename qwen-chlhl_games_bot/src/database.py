import os
import sqlite3
from datetime import datetime, timezone

import aiosqlite

DB_NAME = os.path.join('data', 'chlhl_bot.db')


def _now():
    return datetime.now(timezone.utc).isoformat()


async def init_db():
    os.makedirs(os.path.dirname(DB_NAME) or '.', exist_ok=True)
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute('''CREATE TABLE IF NOT EXISTS divisions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            chlhl_id INTEGER UNIQUE,
            name TEXT,
            url TEXT
        )''')
        await db.execute('''CREATE TABLE IF NOT EXISTS teams (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            chlhl_id INTEGER UNIQUE,
            division_id INTEGER,
            name TEXT,
            FOREIGN KEY (division_id) REFERENCES divisions(id)
        )''')
        await db.execute('''CREATE TABLE IF NOT EXISTS matches (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            chlhl_id INTEGER UNIQUE,
            division_id INTEGER,
            team1_id INTEGER,
            team2_id INTEGER,
            team1_name TEXT,
            team2_name TEXT,
            date TEXT,
            time TEXT,
            stadium TEXT,
            address TEXT,
            score1 INTEGER,
            score2 INTEGER,
            is_played BOOLEAN,
            FOREIGN KEY (division_id) REFERENCES divisions(id)
        )''')
        await db.execute('''CREATE TABLE IF NOT EXISTS users (
            user_id INTEGER PRIMARY KEY,
            username TEXT,
            first_name TEXT,
            last_name TEXT,
            language_code TEXT,
            is_bot INTEGER,
            is_premium INTEGER,
            raw_json TEXT,
            first_seen TEXT,
            last_seen TEXT
        )''')
        # Миграция старой таблицы users (в ней был только user_id)
        for col, decl in [('username', 'TEXT'), ('first_name', 'TEXT'), ('last_name', 'TEXT'),
                          ('language_code', 'TEXT'), ('is_bot', 'INTEGER'), ('is_premium', 'INTEGER'),
                          ('raw_json', 'TEXT'), ('first_seen', 'TEXT'), ('last_seen', 'TEXT')]:
            try:
                await db.execute(f'ALTER TABLE users ADD COLUMN {col} {decl}')
            except sqlite3.OperationalError:
                pass  # колонка уже существует
        await db.execute('''CREATE TABLE IF NOT EXISTS account_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            event_type TEXT,
            target_type TEXT,
            target_id INTEGER,
            target_name TEXT,
            created_at TEXT
        )''')
        await db.execute('''CREATE TABLE IF NOT EXISTS subscriptions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            division_id INTEGER,
            team_id INTEGER
        )''')
        # Убираем возможные дубли перед созданием UNIQUE-индексов (NULL не конфликтует в SQLite)
        await db.execute('''DELETE FROM subscriptions WHERE id NOT IN (
            SELECT MIN(id) FROM subscriptions GROUP BY user_id, division_id, team_id
        )''')
        await db.execute('''CREATE UNIQUE INDEX IF NOT EXISTS uq_sub_division
            ON subscriptions (user_id, division_id)''')
        await db.execute('''CREATE UNIQUE INDEX IF NOT EXISTS uq_sub_team
            ON subscriptions (user_id, team_id)''')
        await db.commit()

async def save_divisions(divisions):
    async with aiosqlite.connect(DB_NAME) as db:
        mapping = {}
        for d in divisions:
            await db.execute("INSERT OR IGNORE INTO divisions (chlhl_id, name, url) VALUES (?, ?, ?)",
                             (d['chlhl_id'], d['name'], d['url']))
            await db.commit()
            cursor = await db.execute("SELECT id FROM divisions WHERE chlhl_id = ?", (d['chlhl_id'],))
            row = await cursor.fetchone()
            mapping[d['chlhl_id']] = row[0]
        return mapping

async def save_teams(teams, div_mapping):
    async with aiosqlite.connect(DB_NAME) as db:
        mapping = {}
        for t in teams:
            div_id = div_mapping.get(t['division_chlhl_id'])
            await db.execute("INSERT OR IGNORE INTO teams (chlhl_id, division_id, name) VALUES (?, ?, ?)",
                             (t['chlhl_id'], div_id, t['name']))
            await db.commit()
            cursor = await db.execute("SELECT id FROM teams WHERE chlhl_id = ?", (t['chlhl_id'],))
            row = await cursor.fetchone()
            mapping[t['chlhl_id']] = row[0]
        return mapping

async def save_matches(matches, div_mapping, team_mapping):
    new_matches = []
    async with aiosqlite.connect(DB_NAME) as db:
        for m in matches:
            div_id = div_mapping.get(m.get('division_chlhl_id'))
            t1_id = team_mapping.get(m.get('team1_id'))
            t2_id = team_mapping.get(m.get('team2_id'))
            
            cursor = await db.execute("SELECT id FROM matches WHERE chlhl_id = ?", (m['chlhl_id'],))
            existing = await cursor.fetchone()
            
            if not existing:
                await db.execute('''
                    INSERT INTO matches (chlhl_id, division_id, team1_id, team2_id, team1_name, team2_name, 
                                         date, time, stadium, address, score1, score2, is_played)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ''', (m['chlhl_id'], div_id, t1_id, t2_id, m.get('team1_name'), m.get('team2_name'),
                      m.get('date'), m.get('time'), m.get('stadium'), m.get('address'), 
                      m.get('score1'), m.get('score2'), m.get('is_played')))
                new_matches.append(m)
            else:
                # Матч уже есть: обновляем расписание и место (переносы, смена стадиона).
                # COALESCE сохраняет прежнее значение, если скрапер не смог добыть новое.
                await db.execute('''
                    UPDATE matches SET date=?, time=?, team1_name=?, team2_name=?,
                        division_id=COALESCE(?, division_id),
                        stadium=COALESCE(?, stadium), address=COALESCE(?, address),
                        team1_id=COALESCE(?, team1_id), team2_id=COALESCE(?, team2_id)
                    WHERE chlhl_id=?
                ''', (m.get('date'), m.get('time'), m.get('team1_name'), m.get('team2_name'),
                      div_id, m.get('stadium'), m.get('address'), t1_id, t2_id,
                      m['chlhl_id']))
                # Если матч уже был, но теперь появился счет — обновляем его
                if m.get('is_played'):
                    await db.execute('''
                        UPDATE matches SET score1=?, score2=?, is_played=? WHERE chlhl_id=?
                    ''', (m.get('score1'), m.get('score2'), m.get('is_played'), m['chlhl_id']))
        await db.commit()
    return new_matches

async def get_all_divisions():
    async with aiosqlite.connect(DB_NAME) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute("SELECT * FROM divisions ORDER BY name")
        return await cursor.fetchall()

async def get_teams_by_division(div_id):
    async with aiosqlite.connect(DB_NAME) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute("SELECT * FROM teams WHERE division_id = ? ORDER BY name", (div_id,))
        return await cursor.fetchall()

async def get_team(team_id):
    async with aiosqlite.connect(DB_NAME) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute("SELECT * FROM teams WHERE id = ?", (team_id,))
        return await cursor.fetchone()

async def get_upcoming_matches_by_div(div_id):
    async with aiosqlite.connect(DB_NAME) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute("SELECT * FROM matches WHERE division_id = ? AND is_played = 0 ORDER BY date, time", (div_id,))
        return await cursor.fetchall()

async def get_upcoming_matches_by_team(team_id):
    async with aiosqlite.connect(DB_NAME) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute("SELECT * FROM matches WHERE (team1_id = ? OR team2_id = ?) AND is_played = 0 ORDER BY date, time", (team_id, team_id))
        return await cursor.fetchall()

async def get_past_matches_by_div(div_id):
    async with aiosqlite.connect(DB_NAME) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute("SELECT * FROM matches WHERE division_id = ? AND is_played = 1 ORDER BY date DESC LIMIT 20", (div_id,))
        return await cursor.fetchall()

async def get_past_matches_by_team(team_id):
    async with aiosqlite.connect(DB_NAME) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute("SELECT * FROM matches WHERE (team1_id = ? OR team2_id = ?) AND is_played = 1 ORDER BY date DESC LIMIT 20", (team_id, team_id))
        return await cursor.fetchall()

async def toggle_subscription(user_id, division_id=None, team_id=None):
    async with aiosqlite.connect(DB_NAME) as db:
        db.row_factory = aiosqlite.Row
        await db.execute("INSERT OR IGNORE INTO users (user_id) VALUES (?)", (user_id,))

        if division_id:
            target_type, target_id = 'division', division_id
            cursor = await db.execute("SELECT id FROM subscriptions WHERE user_id = ? AND division_id = ?", (user_id, division_id))
            row = await cursor.fetchone()
            if row:
                await db.execute("DELETE FROM subscriptions WHERE id = ?", (row['id'],))
                subscribed = False
            else:
                await db.execute("INSERT INTO subscriptions (user_id, division_id) VALUES (?, ?)", (user_id, division_id))
                subscribed = True
            name_cur = await db.execute("SELECT name FROM divisions WHERE id = ?", (division_id,))
        elif team_id:
            target_type, target_id = 'team', team_id
            cursor = await db.execute("SELECT id FROM subscriptions WHERE user_id = ? AND team_id = ?", (user_id, team_id))
            row = await cursor.fetchone()
            if row:
                await db.execute("DELETE FROM subscriptions WHERE id = ?", (row['id'],))
                subscribed = False
            else:
                await db.execute("INSERT INTO subscriptions (user_id, team_id) VALUES (?, ?)", (user_id, team_id))
                subscribed = True
            name_cur = await db.execute("SELECT name FROM teams WHERE id = ?", (team_id,))
        else:
            return None

        name_row = await name_cur.fetchone()
        target_name = name_row['name'] if name_row else None
        await db.execute('''
            INSERT INTO account_events (user_id, event_type, target_type, target_id, target_name, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
        ''', (user_id, 'subscribe' if subscribed else 'unsubscribe', target_type, target_id, target_name, _now()))
        await db.commit()
        return subscribed

async def get_user_subscriptions(user_id):
    async with aiosqlite.connect(DB_NAME) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute('''
            SELECT s.id as sub_id, d.id as div_id, t.id as team_id, d.name as div_name, t.name as team_name 
            FROM subscriptions s
            LEFT JOIN divisions d ON s.division_id = d.id
            LEFT JOIN teams t ON s.team_id = t.id
            WHERE s.user_id = ?
        ''', (user_id,))
        return await cursor.fetchall()


async def record_user(info):
    """Сохраняет информацию о пользователе; при первом появлении фиксирует first_connect."""
    now = _now()
    async with aiosqlite.connect(DB_NAME) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute("SELECT user_id, first_seen FROM users WHERE user_id = ?", (info['user_id'],))
        existing = await cursor.fetchone()
        if existing is None:
            await db.execute('''
                INSERT INTO users (user_id, username, first_name, last_name, language_code,
                                   is_bot, is_premium, raw_json, first_seen, last_seen)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ''', (info['user_id'], info.get('username'), info.get('first_name'), info.get('last_name'),
                  info.get('language_code'), info.get('is_bot'), info.get('is_premium'),
                  info.get('raw_json'), now, now))
            await db.execute('''
                INSERT INTO account_events (user_id, event_type, created_at)
                VALUES (?, 'first_connect', ?)
            ''', (info['user_id'], now))
        else:
            await db.execute('''
                UPDATE users SET username=?, first_name=?, last_name=?, language_code=?,
                    is_bot=?, is_premium=?, raw_json=?, last_seen=?, first_seen=COALESCE(first_seen, ?)
                WHERE user_id=?
            ''', (info.get('username'), info.get('first_name'), info.get('last_name'), info.get('language_code'),
                  info.get('is_bot'), info.get('is_premium'), info.get('raw_json'), now, now, info['user_id']))
            # Legacy-пользователь без first_seen: фиксируем первое подключение
            if existing['first_seen'] is None:
                await db.execute('''
                    INSERT INTO account_events (user_id, event_type, created_at)
                    VALUES (?, 'first_connect', ?)
                ''', (info['user_id'], now))
        await db.commit()


async def record_event(user_id, event_type, target_type=None, target_id=None, target_name=None):
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute('''
            INSERT INTO account_events (user_id, event_type, target_type, target_id, target_name, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
        ''', (user_id, event_type, target_type, target_id, target_name, _now()))
        await db.commit()


async def get_account_events(user_id):
    async with aiosqlite.connect(DB_NAME) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute("SELECT * FROM account_events WHERE user_id = ? ORDER BY id", (user_id,))
        return await cursor.fetchall()


async def get_user(user_id):
    async with aiosqlite.connect(DB_NAME) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute("SELECT * FROM users WHERE user_id = ?", (user_id,))
        return await cursor.fetchone()