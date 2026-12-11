# -*- coding: utf-8 -*-
"""Слой хранения: SQLite через aiosqlite.

Файл БД — ``data/chlhl_bot.db``, папка ``data/`` создаётся при инициализации.
Модуль не знает о Telegram; датаклассы скрапера сюда не передаются — только
скалярные значения. Все вызовы асинхронные; даты — ISO ``YYYY-MM-DD``, время
событий — UTC ISO.
"""
from __future__ import annotations

import asyncio
import weakref
import json
import logging
import sqlite3
from pathlib import Path
from typing import Any, Optional

import aiosqlite

log = logging.getLogger(__name__)

DB_PATH = Path(__file__).resolve().parent.parent / "data" / "chlhl_bot.db"

# Даты событий записываются в UTC ISO
def utc_now() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).isoformat(timespec="seconds")

SCHEMA = """
CREATE TABLE IF NOT EXISTS divisions (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    chlhl_id INTEGER UNIQUE NOT NULL,
    name     TEXT NOT NULL,
    url      TEXT
);

CREATE TABLE IF NOT EXISTS teams (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    chlhl_id    INTEGER UNIQUE NOT NULL,
    division_id INTEGER REFERENCES divisions(id),
    name        TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_teams_division ON teams(division_id);
CREATE TABLE IF NOT EXISTS division_teams (
    division_id INTEGER NOT NULL REFERENCES divisions(id),
    team_id INTEGER NOT NULL REFERENCES teams(id),
    PRIMARY KEY (division_id, team_id)
);
INSERT OR IGNORE INTO division_teams (division_id, team_id)
    SELECT division_id, id FROM teams WHERE division_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS matches (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    chlhl_id     INTEGER UNIQUE NOT NULL,
    division_id  INTEGER REFERENCES divisions(id),
    team1_id     INTEGER,
    team2_id     INTEGER,
    team1_name   TEXT NOT NULL,
    team2_name   TEXT NOT NULL,
    date         TEXT,
    time         TEXT,
    stadium      TEXT,
    address      TEXT,
    score1       INTEGER,
    score2       INTEGER,
    is_played    INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS users (
    user_id       INTEGER PRIMARY KEY,
    username      TEXT,
    first_name    TEXT,
    last_name     TEXT,
    language_code TEXT,
    is_bot        INTEGER,
    is_premium    INTEGER,
    raw_json      TEXT,
    first_seen    TEXT,
    last_seen     TEXT
);

CREATE TABLE IF NOT EXISTS account_events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     INTEGER NOT NULL,
    event_type  TEXT NOT NULL,
    target_type TEXT,
    target_id   INTEGER,
    target_name TEXT,
    created_at  TEXT NOT NULL
);
-- Идемпотентный first_connect: ровно одно событие на пользователя
CREATE UNIQUE INDEX IF NOT EXISTS idx_account_events_first_connect
    ON account_events(user_id) WHERE event_type = 'first_connect';

CREATE TABLE IF NOT EXISTS subscriptions (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     INTEGER NOT NULL,
    division_id INTEGER REFERENCES divisions(id),
    team_id     INTEGER REFERENCES teams(id)
);
-- Ровно одно из полей division_id / team_id заполнено; уникальность пары
-- (user_id, цель) обеспечивается на уровне схемы
CREATE UNIQUE INDEX IF NOT EXISTS idx_subscriptions_user_division
    ON subscriptions(user_id, division_id) WHERE division_id IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS idx_subscriptions_user_team
    ON subscriptions(user_id, team_id) WHERE team_id IS NOT NULL;
CREATE TABLE IF NOT EXISTS sync_state (
    division_id INTEGER PRIMARY KEY REFERENCES divisions(id),
    last_success_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS notification_deliveries (
    id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL,
    match_source_id INTEGER NOT NULL, event_type TEXT NOT NULL DEFAULT 'new_match',
    status TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL, sent_at TEXT, next_attempt_at TEXT,
    UNIQUE(user_id, match_source_id, event_type)
);
"""

# Миграция старой таблицы users(user_id): добавление недостающих колонок
_USERS_COLUMNS = {
    "username": "TEXT", "first_name": "TEXT", "last_name": "TEXT",
    "language_code": "TEXT", "is_bot": "INTEGER", "is_premium": "INTEGER",
    "raw_json": "TEXT", "first_seen": "TEXT", "last_seen": "TEXT",
}


_initialization_locks = weakref.WeakKeyDictionary()


async def connect(db_path: Path | str = DB_PATH) -> aiosqlite.Connection:
    """Сериализует инициализацию и миграции в рамках цикла событий."""
    loop = asyncio.get_running_loop()
    locks = _initialization_locks.setdefault(loop, {})
    lock = locks.setdefault(str(Path(db_path).resolve()), asyncio.Lock())
    async with lock:
        return await _connect_initialized(db_path)


async def _execute_script(conn: aiosqlite.Connection, script: str) -> None:
    """Выполняет DDL внутри уже открытой транзакции без неявного COMMIT."""
    statement = ""
    for line in script.splitlines(keepends=True):
        statement += line
        if sqlite3.complete_statement(statement):
            await conn.execute(statement)
            statement = ""
    if statement.strip() and not all(line.strip().startswith("--") or not line.strip() for line in statement.splitlines()):
        raise ValueError("Незавершённый SQL в миграции")


async def _connect_initialized(db_path: Path | str) -> aiosqlite.Connection:
    """Открывает соединение, создаёт схему и мигрирует старые базы."""
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = await aiosqlite.connect(path)
    conn.row_factory = aiosqlite.Row
    await conn.execute("PRAGMA foreign_keys=ON")
    await conn.execute("PRAGMA busy_timeout=5000")
    try:
        await conn.execute("BEGIN IMMEDIATE")
        await _execute_script(conn, SCHEMA)
        columns_cursor = await conn.execute("PRAGMA table_info(users)")
        columns = {row[1] for row in await columns_cursor.fetchall()}
        for column, col_type in _USERS_COLUMNS.items():
            if column not in columns:
                await conn.execute(f"ALTER TABLE users ADD COLUMN {column} {col_type}")
        # Версия 1: перенос единой таблицы в физические таблицы состояний.
        version = (await (await conn.execute("PRAGMA user_version")).fetchone())[0]
        if version < 1:
            await _execute_script(conn, """
                CREATE TABLE upcoming_matches (
                    id INTEGER PRIMARY KEY, chlhl_id INTEGER UNIQUE NOT NULL,
                    division_id INTEGER NOT NULL REFERENCES divisions(id), team1_id INTEGER, team2_id INTEGER,
                    team1_name TEXT NOT NULL, team2_name TEXT NOT NULL, date TEXT, time TEXT,
                    stadium TEXT, address TEXT, score1 INTEGER, score2 INTEGER,
                    is_played INTEGER NOT NULL DEFAULT 0 CHECK(is_played = 0),
                    first_seen_at TEXT NOT NULL, updated_at TEXT NOT NULL
                );
                CREATE TABLE finished_matches (
                    id INTEGER PRIMARY KEY, chlhl_id INTEGER UNIQUE NOT NULL,
                    division_id INTEGER NOT NULL REFERENCES divisions(id), team1_id INTEGER, team2_id INTEGER,
                    team1_name TEXT NOT NULL, team2_name TEXT NOT NULL, date TEXT, time TEXT,
                    stadium TEXT, address TEXT, score1 INTEGER, score2 INTEGER,
                    is_played INTEGER NOT NULL DEFAULT 1 CHECK(is_played = 1),
                    first_seen_at TEXT NOT NULL, updated_at TEXT NOT NULL
                );
                INSERT INTO upcoming_matches SELECT *, datetime('now'), datetime('now') FROM matches WHERE is_played = 0;
                INSERT INTO finished_matches SELECT *, datetime('now'), datetime('now') FROM matches WHERE is_played = 1;
                DROP TABLE matches;
                CREATE VIEW matches AS SELECT * FROM upcoming_matches UNION ALL SELECT * FROM finished_matches;
                PRAGMA user_version = 1;
            """)
        if version < 2:
            await _execute_script(conn, """
                ALTER TABLE upcoming_matches ADD COLUMN source_url TEXT;
                ALTER TABLE finished_matches ADD COLUMN source_url TEXT;
                UPDATE upcoming_matches SET source_url='https://chlhl.ru/match/' || chlhl_id;
                UPDATE finished_matches SET source_url='https://chlhl.ru/match/' || chlhl_id;
                CREATE TRIGGER IF NOT EXISTS subscriptions_one_target_insert
                BEFORE INSERT ON subscriptions WHEN (NEW.division_id IS NULL) = (NEW.team_id IS NULL)
                BEGIN SELECT RAISE(ABORT, 'exactly one subscription target is required'); END;
                CREATE TRIGGER IF NOT EXISTS subscriptions_one_target_update
                BEFORE UPDATE ON subscriptions WHEN (NEW.division_id IS NULL) = (NEW.team_id IS NULL)
                BEGIN SELECT RAISE(ABORT, 'exactly one subscription target is required'); END;
                CREATE TRIGGER IF NOT EXISTS upcoming_unique_across_tables
                BEFORE INSERT ON upcoming_matches WHEN EXISTS(SELECT 1 FROM finished_matches WHERE chlhl_id=NEW.chlhl_id)
                BEGIN SELECT RAISE(ABORT, 'match already finished'); END;
                CREATE TRIGGER IF NOT EXISTS finished_unique_across_tables
                BEFORE INSERT ON finished_matches WHEN EXISTS(SELECT 1 FROM upcoming_matches WHERE chlhl_id=NEW.chlhl_id)
                BEGIN SELECT RAISE(ABORT, 'match already upcoming'); END;
                PRAGMA user_version=2;
            """)
        if version < 3:
            await _execute_script(conn, """
                INSERT OR IGNORE INTO users(user_id)
                    SELECT user_id FROM subscriptions UNION SELECT user_id FROM account_events
                    UNION SELECT user_id FROM notification_deliveries;
                CREATE TABLE subscriptions_v3 (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL REFERENCES users(user_id),
                    division_id INTEGER REFERENCES divisions(id),
                    team_id INTEGER REFERENCES teams(id),
                    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
                    CHECK ((division_id IS NULL) != (team_id IS NULL))
                );
                INSERT INTO subscriptions_v3(id,user_id,division_id,team_id)
                    SELECT id,user_id,division_id,team_id FROM subscriptions;
                DROP TABLE subscriptions;
                ALTER TABLE subscriptions_v3 RENAME TO subscriptions;
                CREATE UNIQUE INDEX idx_subscriptions_user_division
                    ON subscriptions(user_id, division_id) WHERE division_id IS NOT NULL;
                CREATE UNIQUE INDEX idx_subscriptions_user_team
                    ON subscriptions(user_id, team_id) WHERE team_id IS NOT NULL;
                CREATE TABLE account_events_v3 (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL REFERENCES users(user_id),
                    event_type TEXT NOT NULL, target_type TEXT, target_id INTEGER,
                    target_name TEXT, created_at TEXT NOT NULL
                );
                INSERT INTO account_events_v3 SELECT * FROM account_events;
                DROP TABLE account_events;
                ALTER TABLE account_events_v3 RENAME TO account_events;
                CREATE UNIQUE INDEX idx_account_events_first_connect
                    ON account_events(user_id) WHERE event_type='first_connect';
                PRAGMA user_version=3;
            """)
        if version < 4:
            # Старые значения teamN_id — идентификаторы сайта. Сохраняем их
            # отдельно, если команда пока отсутствует в справочнике.
            await conn.execute("DROP VIEW matches")
            await conn.execute("DROP TRIGGER IF EXISTS upcoming_unique_across_tables")
            await conn.execute("DROP TRIGGER IF EXISTS finished_unique_across_tables")
            for table, played in (("upcoming_matches", 0), ("finished_matches", 1)):
                await conn.execute(f"""CREATE TABLE {table}_v4 (
                    id INTEGER PRIMARY KEY, chlhl_id INTEGER UNIQUE NOT NULL,
                    division_id INTEGER NOT NULL REFERENCES divisions(id),
                    team1_id INTEGER REFERENCES teams(chlhl_id),
                    team2_id INTEGER REFERENCES teams(chlhl_id),
                    team1_name TEXT NOT NULL, team2_name TEXT NOT NULL,
                    date TEXT, time TEXT, stadium TEXT, address TEXT, score1 INTEGER, score2 INTEGER,
                    is_played INTEGER NOT NULL DEFAULT {played} CHECK(is_played={played}),
                    first_seen_at TEXT NOT NULL, updated_at TEXT NOT NULL, source_url TEXT,
                    team1_source_id INTEGER, team2_source_id INTEGER
                )""")
                await conn.execute(f"""INSERT INTO {table}_v4
                    SELECT m.id, m.chlhl_id, m.division_id,
                        CASE WHEN t1.chlhl_id IS NOT NULL THEN m.team1_id END,
                        CASE WHEN t2.chlhl_id IS NOT NULL THEN m.team2_id END,
                        m.team1_name,m.team2_name,m.date,m.time,m.stadium,m.address,
                        m.score1,m.score2,m.is_played,m.first_seen_at,m.updated_at,m.source_url,
                        m.team1_id,m.team2_id FROM {table} m
                        LEFT JOIN teams t1 ON t1.chlhl_id=m.team1_id
                        LEFT JOIN teams t2 ON t2.chlhl_id=m.team2_id""")
                await conn.execute(f"DROP TABLE {table}")
                await conn.execute(f"ALTER TABLE {table}_v4 RENAME TO {table}")
            await _execute_script(conn, """
                CREATE VIEW matches AS SELECT * FROM upcoming_matches UNION ALL SELECT * FROM finished_matches;
                CREATE TRIGGER upcoming_unique_across_tables BEFORE INSERT ON upcoming_matches
                    WHEN EXISTS(SELECT 1 FROM finished_matches WHERE chlhl_id=NEW.chlhl_id)
                    BEGIN SELECT RAISE(ABORT, 'match already finished'); END;
                CREATE TRIGGER finished_unique_across_tables BEFORE INSERT ON finished_matches
                    WHEN EXISTS(SELECT 1 FROM upcoming_matches WHERE chlhl_id=NEW.chlhl_id)
                    BEGIN SELECT RAISE(ABORT, 'match already upcoming'); END;
                PRAGMA user_version=4;
            """)
        if version < 5:
            await _execute_script(conn, """
                ALTER TABLE upcoming_matches ADD COLUMN status TEXT NOT NULL DEFAULT 'scheduled'
                    CHECK(status IN ('scheduled','unknown'));
                ALTER TABLE finished_matches ADD COLUMN status TEXT NOT NULL DEFAULT 'finished'
                    CHECK(status='finished');
                PRAGMA user_version=5;
            """)
        if version < 6:
            await _execute_script(conn, """
                CREATE TABLE standings (
                    division_id INTEGER NOT NULL REFERENCES divisions(id),
                    team_source_id INTEGER NOT NULL,
                    ordinal INTEGER NOT NULL,
                    position INTEGER NOT NULL CHECK(position > 0),
                    team_name TEXT NOT NULL,
                    games INTEGER NOT NULL CHECK(games >= 0),
                    wins INTEGER NOT NULL CHECK(wins >= 0),
                    draws INTEGER NOT NULL CHECK(draws >= 0),
                    losses INTEGER NOT NULL CHECK(losses >= 0),
                    goals_for INTEGER NOT NULL CHECK(goals_for >= 0),
                    goals_against INTEGER NOT NULL CHECK(goals_against >= 0),
                    points INTEGER NOT NULL,
                    PRIMARY KEY(division_id, team_source_id),
                    UNIQUE(division_id, ordinal)
                );
                CREATE TABLE standings_state (
                    division_id INTEGER PRIMARY KEY REFERENCES divisions(id),
                    updated_at TEXT NOT NULL
                );
                PRAGMA user_version=6;
            """)
        await conn.commit()

    except BaseException:
        await conn.rollback()
        await conn.close()
        raise
    return conn


# ------------------------------------------------------------------ сборка

async def save_divisions(conn: aiosqlite.Connection,
                         divisions: list[dict]) -> None:
    """Сохраняет дивизионы идемпотентно (ключ chlhl_id)."""
    for d in divisions:
        await conn.execute(
            """INSERT INTO divisions(chlhl_id, name, url) VALUES(?, ?, ?)
               ON CONFLICT(chlhl_id) DO UPDATE SET
                 name = excluded.name, url = excluded.url""",
            (d["chlhl_id"], d["name"], d.get("url")),
        )
    await conn.commit()


async def save_standings(conn: aiosqlite.Connection, division_source_id: int,
                         rows: list[dict]) -> None:
    """Атомарно заменяет полную таблицу одного дивизиона."""
    if not rows:
        raise ValueError("Пустая таблица не заменяет сохранённые данные")
    try:
        await conn.execute("BEGIN IMMEDIATE")
        division = await get_division_by_chlhl_id(conn, division_source_id)
        if division is None:
            raise LookupError(f"Дивизион {division_source_id} не найден")
        division_id = division['id']
        await conn.execute("DELETE FROM standings WHERE division_id=?", (division_id,))
        for ordinal, row in enumerate(rows):
            await conn.execute("""INSERT INTO standings
                (division_id,team_source_id,ordinal,position,team_name,games,wins,draws,
                 losses,goals_for,goals_against,points) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                (division_id, row['team_id'], ordinal, row['position'], row['team_name'],
                 row['games'], row['wins'], row['draws'], row['losses'],
                 row['goals_for'], row['goals_against'], row['points']))
        await conn.execute("""INSERT INTO standings_state(division_id,updated_at) VALUES(?,?)
            ON CONFLICT(division_id) DO UPDATE SET updated_at=excluded.updated_at""",
            (division_id, utc_now()))
        await conn.commit()
    except BaseException:
        await conn.rollback()
        raise


async def get_standings(conn: aiosqlite.Connection, division_id: int) -> list:
    return await (await conn.execute("""SELECT s.*, state.updated_at FROM standings s
        JOIN standings_state state ON state.division_id=s.division_id
        WHERE s.division_id=? ORDER BY s.ordinal""", (division_id,))).fetchall()


async def save_teams(conn: aiosqlite.Connection, teams: list[dict]) -> None:
    """Сохраняет команды идемпотентно (ключ chlhl_id).

    Команды с неизвестным дивизионом (его нет в БД) пропускаются с логом.
    """
    division_ids = {
        row["chlhl_id"]: row["id"] for row in
        await (await conn.execute("SELECT id, chlhl_id FROM divisions")).fetchall()
    }
    for t in teams:
        division_id = division_ids.get(t["division_chlhl_id"])
        if division_id is None:
            log.warning("Команда %s: дивизион %s не найден в БД — пропущена",
                        t["chlhl_id"], t["division_chlhl_id"])
            continue
        await conn.execute(
            """INSERT INTO teams(chlhl_id, division_id, name) VALUES(?, ?, ?)
               ON CONFLICT(chlhl_id) DO UPDATE SET
                 division_id = excluded.division_id, name = excluded.name""",
            (t["chlhl_id"], division_id, t["name"]),
        )
        await conn.execute(
            "INSERT OR IGNORE INTO division_teams (division_id, team_id) "
            "SELECT ?, id FROM teams WHERE chlhl_id = ?",
            (division_id, t["chlhl_id"]),
        )
    for table in ("upcoming_matches", "finished_matches"):
        await conn.execute(f"""UPDATE {table} SET
            team1_id=COALESCE(team1_id,(SELECT chlhl_id FROM teams WHERE chlhl_id=team1_source_id)),
            team2_id=COALESCE(team2_id,(SELECT chlhl_id FROM teams WHERE chlhl_id=team2_source_id))
            WHERE team1_id IS NULL OR team2_id IS NULL""")
    await conn.commit()


async def save_matches(conn: aiosqlite.Connection, matches: list[dict], *, successful_divisions=None, notify=False) -> list[dict]:
    """Сохраняет матчи и переходы между таблицами в одной транзакции."""
    new_matches = []
    fields = ("team1_id", "team2_id", "team1_name", "team2_name", "date", "time", "stadium", "address", "score1", "score2")
    try:
        await conn.execute("BEGIN IMMEDIATE")
        division_ids = {row["chlhl_id"]: row["id"] for row in
                        await (await conn.execute("SELECT id, chlhl_id FROM divisions")).fetchall()}
        for m in matches:
            division_id = division_ids.get(m.get("division_chlhl_id"))
            if not m.get("chlhl_id") or division_id is None:
                log.warning("Матч без идентификатора или дивизиона пропущен")
                continue
            old = await (await conn.execute("SELECT * FROM matches WHERE chlhl_id=?", (m["chlhl_id"],))).fetchone()
            status = m.get("status")
            if status not in (None, "scheduled", "finished", "unknown"):
                raise ValueError(f"Неизвестный статус матча: {status!r}")
            played = (True if status == "finished" else False if status == "scheduled"
                      else bool(m.get("is_played")) or (bool(old["is_played"]) if old else False))
            target = "finished_matches" if played else "upcoming_matches"
            other = "upcoming_matches" if played else "finished_matches"
            now = utc_now()
            values = [m.get(k) if m.get(k) not in (None, "") else (old[k] if old else None) for k in fields]
            if old and old["is_played"] and status == "scheduled":
                values[8:10] = [None, None]
            source_ids = [m.get(f"team{n}_id") or (old[f"team{n}_source_id"] if old else None)
                          for n in (1, 2)]
            for index, source_id in enumerate(source_ids):
                known = source_id is not None and await (await conn.execute(
                    "SELECT 1 FROM teams WHERE chlhl_id=?", (source_id,))).fetchone()
                values[index] = source_id if known else None
            values[2] = values[2] or "Неизвестно"
            values[3] = values[3] or "Неизвестно"
            first = old["first_seen_at"] if old else now
            await conn.execute(f"DELETE FROM {other} WHERE chlhl_id=?", (m["chlhl_id"],))
            await conn.execute(f"""INSERT INTO {target}
                (chlhl_id, division_id, team1_id, team2_id, team1_name, team2_name,
                 date, time, stadium, address, score1, score2, is_played, first_seen_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(chlhl_id) DO UPDATE SET
                  division_id=excluded.division_id, team1_id=excluded.team1_id, team2_id=excluded.team2_id,
                  team1_name=excluded.team1_name, team2_name=excluded.team2_name,
                  date=excluded.date, time=excluded.time, stadium=excluded.stadium, address=excluded.address,
                  score1=excluded.score1, score2=excluded.score2, updated_at=excluded.updated_at""",
                (m["chlhl_id"], division_id, *values, int(played), first, now))
            await conn.execute(f"UPDATE {target} SET source_url=? WHERE chlhl_id=?",
                               (m.get("source_url") or f"https://chlhl.ru/match/{m['chlhl_id']}", m['chlhl_id']))
            await conn.execute(f"UPDATE {target} SET team1_source_id=?, team2_source_id=? WHERE chlhl_id=?",
                               (*source_ids, m["chlhl_id"]))
            stored_status = ("finished" if played else
                             old["status"] if status == "unknown" and old else
                             status if status in ("scheduled", "unknown") else "scheduled")
            await conn.execute(f"UPDATE {target} SET status=? WHERE chlhl_id=?", (stored_status, m["chlhl_id"]))
            if old is None and not played and stored_status == "scheduled":
                new_matches.append(m)
                initialized = await (await conn.execute(
                    "SELECT 1 FROM sync_state WHERE division_id=?", (division_id,))).fetchone()
                if notify and initialized and (successful_divisions is None or m['division_chlhl_id'] in successful_divisions):
                    await conn.execute("""INSERT OR IGNORE INTO notification_deliveries
                        (user_id, match_source_id, created_at)
                        SELECT DISTINCT s.user_id, ?, ? FROM subscriptions s
                        LEFT JOIN teams t ON t.id=s.team_id
                        WHERE s.division_id=? OR t.chlhl_id IN (?, ?)""",
                        (m['chlhl_id'], now, division_id, m.get('team1_id'), m.get('team2_id')))
        for source_id in successful_divisions or ():
            division_id = division_ids.get(source_id)
            if division_id is not None:
                await conn.execute("""INSERT INTO sync_state(division_id,last_success_at) VALUES (?,?)
                    ON CONFLICT(division_id) DO UPDATE SET last_success_at=excluded.last_success_at""",
                    (division_id, utc_now()))
        await conn.commit()
    except BaseException:
        await conn.rollback()
        raise
    return new_matches


# ----------------------------------------------------------------- выборки

async def get_divisions(conn: aiosqlite.Connection) -> list:
    return await (await conn.execute(
        "SELECT * FROM divisions ORDER BY name")).fetchall()


async def get_division_by_chlhl_id(conn: aiosqlite.Connection,
                                   chlhl_id: int) -> Optional[aiosqlite.Row]:
    return await (await conn.execute(
        "SELECT * FROM divisions WHERE chlhl_id = ?", (chlhl_id,))).fetchone()


async def get_team_by_chlhl_id(conn: aiosqlite.Connection,
                               chlhl_id: int) -> Optional[aiosqlite.Row]:
    return await (await conn.execute(
        """SELECT t.*, d.chlhl_id AS division_chlhl_id
           FROM teams t LEFT JOIN divisions d ON d.id = t.division_id
           WHERE t.chlhl_id = ?""", (chlhl_id,))).fetchone()


async def get_teams_by_division(conn: aiosqlite.Connection,
                                division_id: int) -> list:
    return await (await conn.execute(
        "SELECT t.* FROM teams t JOIN division_teams dt ON dt.team_id = t.id "
        "WHERE dt.division_id = ? ORDER BY t.name, t.id",
        (division_id,))).fetchall()


async def get_upcoming_by_division(conn: aiosqlite.Connection,
                                   division_id: int) -> list:
    return await (await conn.execute(
        """SELECT m.*, d.name AS division_name FROM matches m
           JOIN divisions d ON d.id = m.division_id
           WHERE m.division_id = ? AND m.is_played = 0 AND m.status = 'scheduled'
           ORDER BY (NULLIF(m.date, '') IS NULL), m.date, (NULLIF(m.time, '') IS NULL), m.time, m.chlhl_id""", (division_id,))).fetchall()


async def get_upcoming_by_team(conn: aiosqlite.Connection,
                               team_chlhl_id: int) -> list:
    """Предстоящие матчи команды (chlhl-идентификатор, и team1, и team2)."""
    return await (await conn.execute(
        """SELECT m.*, d.name AS division_name FROM matches m
           JOIN divisions d ON d.id = m.division_id
           WHERE m.is_played = 0 AND m.status = 'scheduled' AND (m.team1_id = ? OR m.team2_id = ?)
           ORDER BY (NULLIF(m.date, '') IS NULL), m.date, (NULLIF(m.time, '') IS NULL), m.time, m.chlhl_id""", (team_chlhl_id, team_chlhl_id))).fetchall()


async def get_past_by_division(conn: aiosqlite.Connection,
                               division_id: int, limit: int = 20) -> list:
    return await (await conn.execute(
        """SELECT m.*, d.name AS division_name FROM matches m
           JOIN divisions d ON d.id = m.division_id
           WHERE m.division_id = ? AND m.is_played = 1
           ORDER BY (NULLIF(m.date, '') IS NULL), m.date DESC, (NULLIF(m.time, '') IS NULL), m.time DESC, m.chlhl_id LIMIT ?""",
        (division_id, limit))).fetchall()


async def get_past_by_team(conn: aiosqlite.Connection,
                           team_chlhl_id: int, limit: int = 20) -> list:
    """Прошедшие матчи команды (chlhl-идентификатор), от новых к старым."""
    return await (await conn.execute(
        """SELECT m.*, d.name AS division_name FROM matches m
           JOIN divisions d ON d.id = m.division_id
           WHERE m.is_played = 1 AND (m.team1_id = ? OR m.team2_id = ?)
           ORDER BY (NULLIF(m.date, '') IS NULL), m.date DESC, (NULLIF(m.time, '') IS NULL), m.time DESC, m.chlhl_id LIMIT ?""",
        (team_chlhl_id, team_chlhl_id, limit))).fetchall()


# -------------------------------------------------------------- подписки

async def toggle_subscription(conn: aiosqlite.Connection, user_id: int,
                              kind: str, chlhl_id: int, name: str) -> bool:
    """Переключает подписку на дивизион или команду.

    Возвращает ``True``, если после вызова пользователь подписан, и ``False``,
    если отписан. Событие ``subscribe``/``unsubscribe`` записывается со
    временем в UTC ISO.
    """
    created_at = utc_now()
    if kind == "division":
        row = await get_division_by_chlhl_id(conn, chlhl_id)
        internal_id = row["id"] if row else None
    elif kind == "team":
        row = await get_team_by_chlhl_id(conn, chlhl_id)
        internal_id = row["id"] if row else None
    else:
        raise ValueError(f"Неизвестный тип подписки: {kind}")

    if internal_id is None:
        log.warning("Подписка: цель %s/%s не найдена в БД", kind, chlhl_id)
        raise LookupError(f"{kind} {chlhl_id} not found")

    await conn.execute("INSERT OR IGNORE INTO users(user_id) VALUES (?)", (user_id,))

    column = "division_id" if kind == "division" else "team_id"
    column_value = internal_id if kind == "division" else row["id"]

    existing = await (await conn.execute(
        f"SELECT id FROM subscriptions WHERE user_id = ? AND {column} = ?",
        (user_id, column_value))).fetchone()
    if existing:
        await conn.execute("DELETE FROM subscriptions WHERE id = ?", (existing["id"],))
        subscribed = False
        event_type = "unsubscribe"
    else:
        await conn.execute(
            f"INSERT INTO subscriptions(user_id, {column}) VALUES(?, ?)",
            (user_id, column_value))
        subscribed = True
        event_type = "subscribe"
    await conn.execute(
        """INSERT INTO account_events(user_id, event_type, target_type, target_id,
                                      target_name, created_at)
           VALUES(?, ?, ?, ?, ?, ?)""",
        (user_id, event_type, kind, chlhl_id, name, created_at))
    await conn.commit()
    return subscribed


async def set_subscription(conn: aiosqlite.Connection, user_id: int,
                           kind: str, chlhl_id: int, subscribed: bool) -> bool:
    """Идемпотентно задаёт состояние подписки и атомарно записывает событие."""
    if kind not in ("division", "team"):
        raise ValueError("Неизвестный тип подписки")
    row = await (get_division_by_chlhl_id(conn, chlhl_id) if kind == "division"
                 else get_team_by_chlhl_id(conn, chlhl_id))
    if row is None:
        raise LookupError(f"{kind} {chlhl_id} not found")
    column = "division_id" if kind == "division" else "team_id"
    try:
        await conn.execute("INSERT OR IGNORE INTO users(user_id) VALUES (?)", (user_id,))
        if subscribed:
            cursor = await conn.execute(f"INSERT OR IGNORE INTO subscriptions(user_id, {column}) VALUES (?, ?)", (user_id, row['id']))
        else:
            cursor = await conn.execute(f"DELETE FROM subscriptions WHERE user_id=? AND {column}=?", (user_id, row['id']))
        changed = cursor.rowcount > 0
        if changed:
            await conn.execute("""INSERT INTO account_events(user_id,event_type,target_type,target_id,target_name,created_at)
                               VALUES (?,?,?,?,?,?)""", (user_id, 'subscribe' if subscribed else 'unsubscribe', kind, chlhl_id, row['name'], utc_now()))
        await conn.commit()
        return changed
    except BaseException:
        await conn.rollback()
        raise


async def get_user_subscriptions(conn: aiosqlite.Connection, user_id: int) -> list[dict]:
    """Активные подписки пользователя с именами целей."""
    rows = await (await conn.execute(
        """SELECT s.id, s.division_id, s.team_id, d.chlhl_id AS division_chlhl_id,
                  d.name AS division_name, t.chlhl_id AS team_chlhl_id,
                  t.name AS team_name
           FROM subscriptions s
           LEFT JOIN divisions d ON d.id = s.division_id
           LEFT JOIN teams t ON t.id = s.team_id
           WHERE s.user_id = ?
           ORDER BY s.id""",
        (user_id,))).fetchall()
    return [
        {"kind": "division" if r["division_id"] else "team",
         "chlhl_id": r["division_chlhl_id"] if r["division_id"] else r["team_chlhl_id"],
         "name": r["division_name"] if r["division_id"] else r["team_name"]}
        for r in rows
    ]


async def get_subscribers_for_match(conn: aiosqlite.Connection,
                                    division_chlhl_id: int,
                                    team1_chlhl_id: Optional[int],
                                    team2_chlhl_id: Optional[int]) -> set[int]:
    """Подписчики дивизиона матча и обеих команд (дедупликация по user_id)."""
    division = await get_division_by_chlhl_id(conn, division_chlhl_id)
    division_internal = division["id"] if division else -1

    team_condition = ""
    params: list = [division_internal]
    for team_chlhl_id in (team1_chlhl_id, team2_chlhl_id):
        if team_chlhl_id is None:
            continue
        team = await get_team_by_chlhl_id(conn, team_chlhl_id)
        if team is None:
            continue
        team_condition += f" OR team_id = {int(team['id'])}"

    rows = await (await conn.execute(
        f"""SELECT DISTINCT user_id FROM subscriptions
            WHERE division_id = ?{team_condition}""",
        params)).fetchall()
    return {r["user_id"] for r in rows}


# ------------------------------------------------------ пользователи/события

async def upsert_user(conn: aiosqlite.Connection, user_id: int,
                      username: Optional[str] = None,
                      first_name: Optional[str] = None,
                      last_name: Optional[str] = None,
                      language_code: Optional[str] = None,
                      is_bot: bool = False,
                      is_premium: bool = False,
                      raw: Optional[dict] = None) -> None:
    """Атомарно сохраняет/обновляет карточку пользователя.

    Поля обновляются на каждый апдейт; ``first_seen`` остаётся от первой
    записи. Безопасен при параллельных апдейтах одного пользователя
    (``ON CONFLICT``, а не SELECT-then-INSERT).
    """
    now = utc_now()
    await conn.execute(
        """INSERT INTO users(user_id, username, first_name, last_name,
                             language_code, is_bot, is_premium, raw_json,
                             first_seen, last_seen)
           VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(user_id) DO UPDATE SET
             username      = excluded.username,
             first_name    = excluded.first_name,
             last_name     = excluded.last_name,
             language_code = excluded.language_code,
             is_bot        = excluded.is_bot,
             is_premium    = excluded.is_premium,
             raw_json      = excluded.raw_json,
             first_seen    = COALESCE(users.first_seen, excluded.first_seen),
             last_seen     = excluded.last_seen""",
        (user_id, username, first_name, last_name, language_code,
         int(is_bot), int(is_premium),
         json.dumps(raw, ensure_ascii=False) if raw is not None else None,
         now, now))
    await conn.commit()


async def record_first_connect(conn: aiosqlite.Connection, user_id: int) -> bool:
    """Фиксирует время первого подключения.

    Возвращает ``True``, если это первый апдейт пользователя. Идемпотентен
    за счёт частичного UNIQUE-индекса — гонки при параллельных апдейтах
    безопасны.
    """
    cursor = await conn.execute(
        """INSERT OR IGNORE INTO account_events(user_id, event_type, created_at)
           VALUES(?, 'first_connect', ?)""",
        (user_id, utc_now()))
    await conn.commit()
    return cursor.rowcount == 1


async def record_event(conn: aiosqlite.Connection, user_id: int,
                       event_type: str, target_type: Optional[str] = None,
                       target_id: Optional[int] = None,
                       target_name: Optional[str] = None) -> None:
    await conn.execute(
        """INSERT INTO account_events(user_id, event_type, target_type,
                                      target_id, target_name, created_at)
           VALUES(?, ?, ?, ?, ?, ?)""",
        (user_id, event_type, target_type, target_id, target_name, utc_now()))
    await conn.commit()


async def get_user(conn: aiosqlite.Connection, user_id: int) -> Optional[aiosqlite.Row]:
    return await (await conn.execute(
        "SELECT * FROM users WHERE user_id = ?", (user_id,))).fetchone()


async def get_account_events(conn: aiosqlite.Connection, user_id: int) -> list:
    return await (await conn.execute(
        """SELECT * FROM account_events WHERE user_id = ?
           ORDER BY created_at, id""", (user_id,))).fetchall()


async def count_matches_in_division(conn: aiosqlite.Connection, source_id: int) -> int:
    row = await (await conn.execute(
        'SELECT COUNT(*) FROM matches m JOIN divisions d ON d.id=m.division_id WHERE d.chlhl_id=?',
        (source_id,))).fetchone()
    return row[0]


async def last_successful_sync(conn: aiosqlite.Connection) -> Optional[str]:
    row = await (await conn.execute('SELECT MAX(last_success_at) FROM sync_state')).fetchone()
    return row[0]


async def pending_deliveries(conn: aiosqlite.Connection) -> list:
    await conn.execute('''UPDATE notification_deliveries SET status='cancelled'
        WHERE status='pending' AND EXISTS (SELECT 1 FROM finished_matches f
        WHERE f.chlhl_id=notification_deliveries.match_source_id)''')
    await conn.commit()
    return await (await conn.execute('''
        SELECT n.id AS delivery_id, n.user_id, m.*, d.name AS division_name,
               d.chlhl_id AS division_chlhl_id
        FROM notification_deliveries n
        JOIN upcoming_matches m ON m.chlhl_id=n.match_source_id
        JOIN divisions d ON d.id=m.division_id
        WHERE n.status='pending' AND (n.next_attempt_at IS NULL OR n.next_attempt_at<=?)
        ORDER BY n.id LIMIT 100''', (utc_now(),))).fetchall()


async def finish_delivery(conn: aiosqlite.Connection, delivery_id: int, status: str) -> None:
    if status not in ('sent', 'failed', 'cancelled'):
        raise ValueError('Неизвестный статус доставки')
    if status == 'sent':
        await conn.execute("UPDATE notification_deliveries SET status=?, sent_at=?, attempts=attempts+1 WHERE id=?",
                           (status, utc_now(), delivery_id))
    elif status == 'failed':
        await conn.execute('UPDATE notification_deliveries SET status=?, attempts=attempts+1 WHERE id=?',
                           (status, delivery_id))
    else:
        await conn.execute('UPDATE notification_deliveries SET status=? WHERE id=?', (status, delivery_id))
    await conn.commit()


async def postpone_delivery(conn: aiosqlite.Connection, delivery_id: int,
                            next_at: str, all_pending: bool = False) -> None:
    await conn.execute('UPDATE notification_deliveries SET attempts=attempts+1, next_attempt_at=? WHERE id=?',
                       (next_at, delivery_id))
    if all_pending:
        await conn.execute('''UPDATE notification_deliveries SET next_attempt_at=?
            WHERE status='pending' AND (next_attempt_at IS NULL OR next_attempt_at<?)''',
            (next_at, next_at))
    await conn.commit()
