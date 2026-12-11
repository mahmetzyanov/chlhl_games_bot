# -*- coding: utf-8 -*-
"""Слой хранения: SQLite через aiosqlite.

Файл БД — ``data/chlhl_bot.db``, папка ``data/`` создаётся при инициализации.
Модуль не знает о Telegram; датаклассы скрапера сюда не передаются — только
скалярные значения. Все вызовы асинхронные; даты — ISO ``YYYY-MM-DD``, время
событий — UTC ISO.
"""
from __future__ import annotations

import json
import logging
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


async def connect(db_path: Path | str = DB_PATH) -> aiosqlite.Connection:
    """Открывает соединение, создаёт схему и мигрирует старые базы."""
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = await aiosqlite.connect(path)
    conn.row_factory = aiosqlite.Row
    await conn.executescript(SCHEMA)
    columns_cursor = await conn.execute("PRAGMA table_info(users)")
    columns = {row[1] for row in await columns_cursor.fetchall()}
    for column, col_type in _USERS_COLUMNS.items():
        if column not in columns:
            await conn.execute(f"ALTER TABLE users ADD COLUMN {column} {col_type}")
    # Версия 1: перенос единой таблицы в физические таблицы состояний.
    version = (await (await conn.execute("PRAGMA user_version")).fetchone())[0]
    if version < 1:
        await conn.executescript("""
            BEGIN IMMEDIATE;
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
            COMMIT;
        """)
    await conn.commit()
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
    await conn.commit()


async def save_matches(conn: aiosqlite.Connection, matches: list[dict], *, successful_divisions=None, notify=False) -> list[dict]:
    """Сохраняет матчи и переходы между таблицами в одной транзакции."""
    division_ids = {row["chlhl_id"]: row["id"] for row in
                    await (await conn.execute("SELECT id, chlhl_id FROM divisions")).fetchall()}
    new_matches = []
    fields = ("team1_id", "team2_id", "team1_name", "team2_name", "date", "time", "stadium", "address", "score1", "score2")
    try:
        await conn.execute("BEGIN IMMEDIATE")
        for m in matches:
            division_id = division_ids.get(m.get("division_chlhl_id"))
            if not m.get("chlhl_id") or division_id is None:
                log.warning("Матч без идентификатора или дивизиона пропущен")
                continue
            old = await (await conn.execute("SELECT * FROM matches WHERE chlhl_id=?", (m["chlhl_id"],))).fetchone()
            played = bool(m.get("is_played")) or (bool(old["is_played"]) if old else False)
            target = "finished_matches" if played else "upcoming_matches"
            other = "upcoming_matches" if played else "finished_matches"
            now = utc_now()
            values = [m.get(k) if m.get(k) not in (None, "") else (old[k] if old else None) for k in fields]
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
            if old is None and not played:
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
        """SELECT * FROM matches
           WHERE division_id = ? AND is_played = 0
           ORDER BY (NULLIF(date, '') IS NULL), date, (NULLIF(time, '') IS NULL), time, chlhl_id""", (division_id,))).fetchall()


async def get_upcoming_by_team(conn: aiosqlite.Connection,
                               team_chlhl_id: int) -> list:
    """Предстоящие матчи команды (chlhl-идентификатор, и team1, и team2)."""
    return await (await conn.execute(
        """SELECT * FROM matches
           WHERE is_played = 0 AND (team1_id = ? OR team2_id = ?)
           ORDER BY (NULLIF(date, '') IS NULL), date, (NULLIF(time, '') IS NULL), time, chlhl_id""", (team_chlhl_id, team_chlhl_id))).fetchall()


async def get_past_by_division(conn: aiosqlite.Connection,
                               division_id: int, limit: int = 20) -> list:
    return await (await conn.execute(
        """SELECT * FROM matches
           WHERE division_id = ? AND is_played = 1
           ORDER BY (NULLIF(date, '') IS NULL), date DESC, (NULLIF(time, '') IS NULL), time DESC, chlhl_id LIMIT ?""",
        (division_id, limit))).fetchall()


async def get_past_by_team(conn: aiosqlite.Connection,
                           team_chlhl_id: int, limit: int = 20) -> list:
    """Прошедшие матчи команды (chlhl-идентификатор), от новых к старым."""
    return await (await conn.execute(
        """SELECT * FROM matches
           WHERE is_played = 1 AND (team1_id = ? OR team2_id = ?)
           ORDER BY (NULLIF(date, '') IS NULL), date DESC, (NULLIF(time, '') IS NULL), time DESC, chlhl_id LIMIT ?""",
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
