# -*- coding: utf-8 -*-
"""Telegram-бот ЧЛХЛ: точка входа.

Состав: хендлеры и клавиатуры (aiogram 3), middleware логирования аккаунтов,
ежечасное обновление данных (apscheduler), рассылка уведомлений о новых
предстоящих матчах. Модуль не содержит SQL и HTML-селекторов — всё это в
``database.py`` и ``scraper.py``.

Запуск: ``uv run src/bot.py`` (токен в ``.env``, переменная ``BOT_TOKEN``).
"""
from __future__ import annotations

import asyncio
import functools
import html
import logging
import os
import re
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import aiohttp  # noqa: F401 — зависимость скрапера, поддерживает uv-окружение
from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.filters import CommandStart
from aiogram.types import (CallbackQuery, InlineKeyboardButton,
                           InlineKeyboardMarkup, Message, Update, User)
from aiogram.utils.keyboard import InlineKeyboardBuilder
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from dotenv import load_dotenv

try:  # запуск как скрипт или тесты с src/ в sys.path
    import database as db
    import scraper
except ImportError:  # импорт как пакета (console-script: uv run bot)
    from src import database as db
    from src import scraper

log = logging.getLogger("chlhl_bot")

CHUNK_LIMIT = 3800          # с запасом до лимита Telegram 4096
NOTIFY_THROTTLE = 0.1       # пауза между сообщениями рассылки, сек
TIMEZONE = "Asia/Yekaterinburg"

MONTHS_FULL = {
    1: "января", 2: "февраля", 3: "марта", 4: "апреля", 5: "мая", 6: "июня",
    7: "июля", 8: "августа", 9: "сентября", 10: "октября", 11: "ноября",
    12: "декабря",
}

router = Router()

# Текущее соединение с БД (одно на процесс, создаётся в main)
_conn = None
_refresh_state = "loading"
_last_success: str | None = None


def db_conn():
    if _conn is None:
        raise RuntimeError("Соединение с БД не инициализировано")
    return _conn


def set_conn(conn) -> None:
    global _conn
    _conn = conn


# ============================================================ форматирование

def esc(value: object) -> str:
    """Экранирование для parse_mode=HTML."""
    return html.escape(str(value or ""), quote=False)


def format_date_iso(iso_date: str) -> str:
    """``2026-10-22`` → ``22 октября``; не-ISO возвращается как есть."""
    match = re.match(r"(\d{4})-(\d{2})-(\d{2})$", iso_date or "")
    if not match:
        return esc(iso_date)
    year, month, day = int(match.group(1)), int(match.group(2)), int(match.group(3))
    return f"{day} {MONTHS_FULL.get(month, iso_date)}"


def format_match_card(row, played: bool) -> str:
    """Карточка матча в HTML.

    Обе команды, дивизион, дата, время, стадион и адрес;
    для прошедшего матча дополнительно показывается счёт.
    """
    if played:
        score1 = row["score1"] if row["score1"] is not None else "-"
        score2 = row["score2"] if row["score2"] is not None else "-"
        header = f"<b>{esc(row['team1_name'])} – {esc(row['team2_name'])}</b> — {score1}:{score2}"
    else:
        header = f"<b>{esc(row['team1_name'])} – {esc(row['team2_name'])}</b>"
    division = row["division_name"]
    day = format_date_iso(row["date"]) if row["date"] else "Уточняется"
    time = esc(row["time"]) if row["time"] else "Уточняется"
    parts = [header, f"🏆 {esc(division) if division else 'Уточняется'}",
             f"📅 {day}, {time}",
             f"🏟 {esc(row['stadium']) if row['stadium'] else 'Уточняется'}",
             f"📍 {esc(row['address']) if row['address'] else 'Уточняется'}"]
    return "\n".join(parts)


def chunk_cards(cards: list[str], limit: int = CHUNK_LIMIT) -> list[str]:
    """Разбивает список карточек на сообщения не длиннее ``limit``."""
    chunks: list[str] = []
    current: list[str] = []
    size = 0
    for card in cards:
        card_size = len(card) + (1 if current else 0)
        if current and size + card_size > limit:
            chunks.append("\n".join(current))
            current, size = [], 0
            card_size = len(card)
        current.append(card)
        size += card_size
    if current:
        chunks.append("\n".join(current))
    return chunks


def parse_callback(data: str) -> tuple[str, int | None]:
    """Разбирает callback_data на (шаблон, id).

    Возвращает пару вида ``("future_div", 1067194)`` или ``("menu_main", None)``;
    неизвестные шаблоны — ``("", None)``.
    """
    match = re.match(r"^([a-z_]+)_(\d+)(?::d\d+)?$", data or "")
    if match:
        return match.group(1), int(match.group(2))
    return (data or ""), None


# ============================================================== клавиатуры

def main_menu_kb() -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(InlineKeyboardButton(text="📅 Будущие игры", callback_data="menu_future"))
    builder.row(InlineKeyboardButton(text="🏁 Прошедшие игры", callback_data="menu_past"))
    builder.row(InlineKeyboardButton(text="🏆 Турнирная таблица", callback_data="menu_standings"))
    builder.row(InlineKeyboardButton(text="🔔 Подписки", callback_data="menu_subs"))
    return builder.as_markup()


def _back_row(callback_data: str, text: str = "⬅️ Назад") -> list[InlineKeyboardButton]:
    return [InlineKeyboardButton(text=text, callback_data=callback_data)]


def _main_menu_row() -> list[InlineKeyboardButton]:
    return [InlineKeyboardButton(text="⬅️ Главное меню", callback_data="menu_main")]


def section_menu_kb(section: str, back_to: str = "menu_main") -> InlineKeyboardMarkup:
    """Меню раздела: фильтры + Назад + Главное меню."""
    if section in ("future", "past"):
        builder = InlineKeyboardBuilder()
        builder.row(InlineKeyboardButton(
            text="По дивизионам", callback_data=f"{section}_by_div"))
        builder.row(InlineKeyboardButton(
            text="По командам", callback_data=f"{section}_by_team"))
        builder.row(*_back_row(back_to), *_main_menu_row())
        return builder.as_markup()
    if section == "subs":
        builder = InlineKeyboardBuilder()
        builder.row(InlineKeyboardButton(text="На дивизион", callback_data="subs_div"))
        builder.row(InlineKeyboardButton(text="На команду", callback_data="subs_team"))
        builder.row(InlineKeyboardButton(text="Мои подписки", callback_data="subs_list"))
        builder.row(*_back_row(back_to), *_main_menu_row())
        return builder.as_markup()
    raise ValueError(f"Неизвестный раздел: {section}")


def list_kb(mode: str, ids_names: list[tuple[int, str]],
            back_to: str, page: int = 0, page_key: str | None = None,
            division_context: int | None = None) -> InlineKeyboardMarkup:
    """Список дивизионов/команд кнопками + Назад + Главное меню.

    ``mode`` — префикс callback_data: ``future_div``, ``toggle_team_div`` и т.п.
    """
    builder = InlineKeyboardBuilder()
    pages = max(1, (len(ids_names) + 9) // 10)
    page = max(0, min(page, pages - 1))
    for chlhl_id, name in ids_names[page * 10:(page + 1) * 10]:
        suffix = f":d{division_context}" if division_context is not None else ""
        builder.row(InlineKeyboardButton(text=name[:64], callback_data=f"{mode}_{chlhl_id}{suffix}"))
    if page_key:
        navigation = []
        if page:
            navigation.append(InlineKeyboardButton(text="⬅️", callback_data=f"listpage:{page_key}:{page-1}"))
        if page + 1 < pages:
            navigation.append(InlineKeyboardButton(text="➡️", callback_data=f"listpage:{page_key}:{page+1}"))
        if navigation:
            builder.row(*navigation)
    builder.row(*_back_row(back_to), *_main_menu_row())
    return builder.as_markup()


def match_list_kb(back_to: str) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(*_back_row(back_to), *_main_menu_row())
    return builder.as_markup()


# ============================================================ безопасный UI

async def safe_edit(message: Message, text: str,
                    keyboard: InlineKeyboardMarkup | None = None) -> None:
    """edit_text, устойчивый к «message is not modified» и лимиту 4096."""
    try:
        await message.edit_text(text, reply_markup=keyboard, parse_mode="HTML",
                                disable_web_page_preview=True)
    except TelegramBadRequest as exc:
        lowered = str(exc).lower()
        if "message is not modified" in lowered:
            return
        if "message is too long" in lowered:
            for chunk in split_long_text(text):
                await message.answer(chunk, parse_mode="HTML",
                                     disable_web_page_preview=True)
            return
        raise


def split_long_text(text: str, limit: int = CHUNK_LIMIT) -> list[str]:
    """Нарезает готовый текст по абзацам не длиннее ``limit``."""
    chunks: list[str] = []
    current = ""
    for paragraph in text.split("\n\n"):
        candidate = f"{current}\n\n{paragraph}" if current else paragraph
        if current and len(candidate) > limit:
            chunks.append(current)
            current = paragraph
        else:
            current = candidate
    if current:
        chunks.append(current)
    result: list[str] = []
    for chunk in chunks:
        while len(chunk) > limit:               # один абзац длиннее лимита
            result.append(chunk[:limit])
            chunk = chunk[limit:]
        if chunk:
            result.append(chunk)
    return result


async def show_message_list(message: Message, cards: list[str],
                            empty_text: str,
                            keyboard: InlineKeyboardMarkup) -> None:
    """Показ списка матчей: длинные списки разбиваются на части."""
    if not cards:
        await safe_edit(message, esc(empty_text), keyboard)
        return
    chunks = chunk_cards(cards)
    await safe_edit(message, chunks[0], keyboard)
    for chunk in chunks[1:]:
        await message.answer(chunk, parse_mode="HTML",
                             disable_web_page_preview=True)


# ================================================================ хендлеры

@router.message(CommandStart())
async def cmd_start(message: Message) -> None:
    await message.answer(
        "👋 Привет! Это бот Челябинской любительской хоккейной лиги.\n\n"
        "Здесь можно посмотреть будущие и прошедшие игры по дивизионам и "
        "командам, турнирную таблицу и подписаться на обновления.",
        reply_markup=main_menu_kb())


@router.callback_query(F.data == "menu_main")
async def cb_menu_main(callback: CallbackQuery) -> None:
    try:
        await callback.message.edit_text(
            "Главное меню — выбери раздел:",
            reply_markup=main_menu_kb())
    except TelegramBadRequest as exc:
        if "message is not modified" not in str(exc).lower():
            raise
    await callback.answer()


@router.callback_query(F.data.in_({"menu_future", "menu_past", "menu_subs"}))
async def cb_section_menu(callback: CallbackQuery) -> None:
    section = callback.data.replace("menu_", "")
    if section == "subs":
        text = "🔔 Подписки — что выбрать?"
    elif section == "future":
        text = "📅 Будущие игры — как искать?"
    else:
        text = "🏁 Прошедшие игры — как искать?"
    await safe_edit(callback.message, text, section_menu_kb(section))
    await callback.answer()


@router.callback_query(F.data.in_({"future_by_div", "future_by_team",
                                   "past_by_div", "past_by_team"}))
async def cb_mode_menu(callback: CallbackQuery) -> None:
    # Разбираем полный callback_data: "future_by_div" → ("future", "div");
    # последний сегмент не годится, он совпадает у разных разделов.
    section, mode = callback.data.split("_", 1)
    mode = mode.replace("by_", "")
    if mode == "div":
        await show_division_list(callback, f"{section}_div", f"menu_{section}")
    else:
        await show_division_list(callback, f"{section}_team_div", f"menu_{section}")
    await callback.answer()


async def show_division_list(callback: CallbackQuery, mode: str,
                             back_to: str, page: int = 0) -> None:
    conn = db_conn()
    divisions = await db.get_divisions(conn)
    if not divisions:
        if mode.startswith("future"):
            section = "future"
        elif mode.startswith("past"):
            section = "past"
        elif mode.startswith("standings"):
            await safe_edit(callback.message, "Данные дивизионов пока недоступны.", main_menu_kb())
            return
        else:
            section = "subs"
        await safe_edit(callback.message,
                        "Данные обновляются, попробуйте позже." if _refresh_state == "loading"
                        else "Данные пока недоступны — попробуйте позже.",
                        section_menu_kb(section))
        return
    await safe_edit(
        callback.message, "Выбери дивизион:",
        list_kb(mode, [(d["chlhl_id"], d["name"]) for d in divisions], back_to, page, f"d:{mode}"))


@router.callback_query(F.data.startswith("listpage:"))
async def cb_list_page(callback: CallbackQuery) -> None:
    parts = callback.data.split(":")
    try:
        page = int(parts[-1])
        if len(parts) == 4 and parts[1] == "d":
            mode = parts[2]
            if mode not in ("future_div", "past_div", "future_team_div", "past_team_div", "toggle_team_div", "standings_div"):
                raise ValueError
            section = "subs" if mode.startswith("toggle") else mode.split("_")[0]
            back = "menu_main" if section == "standings" else f"menu_{section}"
            await show_division_list(callback, mode, back, page)
            await callback.answer()
        elif len(parts) == 5 and parts[1] == "t":
            mode, division_id = parts[2], int(parts[3])
            if mode not in ("future_team_div", "past_team_div"):
                raise ValueError
            await show_team_list(callback, mode, division_id, page)
        else:
            raise ValueError
    except (ValueError, TypeError):
        await callback.answer("Страница недоступна", show_alert=True)


@router.callback_query(F.data == "menu_standings")
async def cb_standings_menu(callback: CallbackQuery) -> None:
    await show_division_list(callback, "standings_div", "menu_main")
    await callback.answer()


async def show_standings(callback: CallbackQuery, division_source_id: int, page: int = 0) -> None:
    conn = db_conn()
    division = await db.get_division_by_chlhl_id(conn, division_source_id)
    if division is None:
        await safe_edit(callback.message, "Дивизион не найден.", match_list_kb("menu_standings"))
        return
    rows = await db.get_standings(conn, division['id'])
    if not rows:
        await safe_edit(callback.message, "Турнирная таблица пока недоступна.",
                        match_list_kb("menu_standings"))
        return
    updated = datetime.fromisoformat(rows[0]['updated_at'].replace('Z', '+00:00'))
    local = updated.astimezone(ZoneInfo(TIMEZONE)).strftime('%d.%m.%Y %H:%M')
    heading = f"🏆 <b>{esc(division['name'][:200])}</b>\nОбновлено: {local} (Екатеринбург)\n\n"
    cards = [f"{r['position']}. <b>{esc(r['team_name'])}</b>\n"
             f"Игр: {r['games']}  Поб: {r['wins']}  Нич: {r['draws']}  Пор: {r['losses']}\n"
             f"Шай: {r['goals_for']}:{r['goals_against']}  Очк: {r['points']}" for r in rows]
    available = CHUNK_LIMIT - len(heading.encode('utf-16-le')) // 2
    pages = match_pages(cards, limit=available)
    page = max(0, min(page, len(pages) - 1))
    builder = InlineKeyboardBuilder()
    add_page_buttons(builder, page, len(pages) * 10, f"standings_page:{division_source_id}")
    builder.row(*_back_row("menu_standings"), *_main_menu_row())
    await safe_edit(callback.message, heading + pages[page], builder.as_markup())


@router.callback_query(F.data.regexp(r"^standings_div_\d+$"))
async def cb_standings_division(callback: CallbackQuery) -> None:
    _, source_id = parse_callback(callback.data)
    await show_standings(callback, source_id)
    await callback.answer()


@router.callback_query(F.data.regexp(r"^standings_page:\d+:\d+$"))
async def cb_standings_page(callback: CallbackQuery) -> None:
    _, source_id, page = callback.data.split(':')
    await show_standings(callback, int(source_id), int(page))
    await callback.answer()


async def show_matches(callback: CallbackQuery, rows: list, played: bool,
                       back_to: str, page: int = 0, origin: str | None = None) -> None:
    origin = origin or callback.data
    cards = [format_match_card(row, played) for row in rows]
    contents = match_pages(cards)
    if not contents:
        contents = (["Данные обновляются, попробуйте позже."] if _refresh_state == "loading"
                    else ["Нет прошедших игр" if played else "Нет предстоящих игр"])
    pages = len(contents)
    page = min(max(0, page), pages - 1)
    text = contents[page]
    if _refresh_state in ("failed", "partial"):
        updated = esc(_last_success) if _last_success else "нет успешных обновлений"
        notice = f"⚠️ Показаны сохранённые данные. Последнее успешное обновление: {updated} (UTC).\n\n"
        # Уведомление передаём отдельным сообщением, если оно не помещается на странице.
        if len((notice + text).encode("utf-16-le")) // 2 <= CHUNK_LIMIT:
            text = notice + text
        else:
            await callback.message.answer(notice, parse_mode="HTML")
    builder = InlineKeyboardBuilder()
    buttons = []
    if page:
        buttons.append(InlineKeyboardButton(text="⬅️", callback_data=f"page:{origin}:{page-1}"))
    if page + 1 < pages:
        buttons.append(InlineKeyboardButton(text="➡️", callback_data=f"page:{origin}:{page+1}"))
    if buttons:
        builder.row(*buttons)
    builder.row(*_back_row(back_to), *_main_menu_row())
    await safe_edit(callback.message, text, builder.as_markup())


def match_pages(cards: list[str], limit: int = CHUNK_LIMIT) -> list[str]:
    """Страницы до десяти карточек без потери текста и разрыва HTML."""
    pages: list[str] = []
    current: list[str] = []

    def size(text: str) -> int:
        # Telegram использует UTF-16 для сущностей; считаем с запасом даже emoji.
        return len(text.encode("utf-16-le")) // 2

    def flush() -> None:
        if current:
            pages.append("\n\n".join(current))
            current.clear()

    for card in cards:
        if size(card) > limit:
            flush()
            # Убираем только созданную нами разметку и возвращаем исходный текст.
            # Затем экранируем каждый символ отдельно, чтобы не разрывать сущности.
            raw = html.unescape(re.sub(r"</?b>", "", card))
            part = ""
            part_size = 0
            for char in raw:
                encoded = html.escape(char, quote=False)
                encoded_size = size(encoded)
                if part_size + encoded_size > limit:
                    pages.append(part)
                    part = ""
                    part_size = 0
                part += encoded
                part_size += encoded_size
            if part:
                pages.append(part)
            continue
        candidate = "\n\n".join([*current, card])
        if current and (size(candidate) > limit or len(current) == 10):
            flush()
        current.append(card)
    flush()
    return pages


@router.callback_query(F.data.startswith("page:"))
async def cb_match_page(callback: CallbackQuery) -> None:
    try:
        origin, page_str = callback.data[len("page:"):].rsplit(":", 1)
        page = int(page_str)
        mode, source_id = parse_callback(origin)
        if mode not in ("future_div", "past_div", "future_team", "past_team") or source_id is None:
            raise ValueError
        played = mode.startswith("past")
        conn = db_conn()
        if mode.endswith("_div"):
            division = await db.get_division_by_chlhl_id(conn, source_id)
            if not division:
                raise ValueError
            rows = await (db.get_past_by_division(conn, division['id'], limit=-1) if played else db.get_upcoming_by_division(conn, division['id']))
            back = "past_by_div" if played else "future_by_div"
        else:
            team = await db.get_team_by_chlhl_id(conn, source_id)
            if not team:
                raise ValueError
            rows = await (db.get_past_by_team(conn, source_id, limit=-1) if played else db.get_upcoming_by_team(conn, source_id))
            context = re.search(r":d(\d+)$", origin)
            division_id = int(context.group(1)) if context else team['division_chlhl_id']
            back = f"{'past' if played else 'future'}_team_div_{division_id}"
        await show_matches(callback, rows, played, back, page, origin)
        await callback.answer()
    except (ValueError, TypeError):
        await callback.answer("Страница недоступна", show_alert=True)


@router.callback_query(F.data.regexp(r"^future_div_(\d+)$"))
async def cb_future_div(callback: CallbackQuery) -> None:
    _, division_chlhl_id = parse_callback(callback.data)
    conn = db_conn()
    division = await db.get_division_by_chlhl_id(conn, division_chlhl_id)
    if division is None:
        await safe_edit(callback.message, "Дивизион не найден.",
                        section_menu_kb("future", back_to="menu_future"))
        await callback.answer()
        return
    rows = await db.get_upcoming_by_division(conn, division["id"])
    await show_matches(callback, rows, played=False, back_to="future_by_div")
    await callback.answer()


@router.callback_query(F.data.regexp(r"^past_div_(\d+)$"))
async def cb_past_div(callback: CallbackQuery) -> None:
    _, division_chlhl_id = parse_callback(callback.data)
    conn = db_conn()
    division = await db.get_division_by_chlhl_id(conn, division_chlhl_id)
    if division is None:
        await safe_edit(callback.message, "Дивизион не найден.",
                        section_menu_kb("past", back_to="menu_past"))
        await callback.answer()
        return
    rows = await db.get_past_by_division(conn, division["id"], limit=-1)
    await show_matches(callback, rows, played=True, back_to="past_by_div")
    await callback.answer()


async def show_team_list(callback: CallbackQuery, mode: str,
                         division_chlhl_id: int, page: int = 0) -> None:
    """Список команд дивизиона; ``mode`` задаёт префикс callback_data."""
    conn = db_conn()
    division = await db.get_division_by_chlhl_id(conn, division_chlhl_id)
    if division is None:
        if mode.startswith("future"):
            section = "future"
        elif mode.startswith("past"):
            section = "past"
        else:
            section = "subs"
        await safe_edit(callback.message, "Дивизион не найден.",
                        section_menu_kb(section))
        await callback.answer()
        return
    teams = await db.get_teams_by_division(conn, division["id"])
    if not teams:
        await safe_edit(callback.message,
                        "В этом дивизионе пока нет команд.",
                        match_list_kb(back_to=f"{mode.split('_')[0]}_by_team"))
        await callback.answer()
        return
    await safe_edit(
        callback.message, f"Дивизион «{esc(division['name'])}». Выбери команду:",
        list_kb(f"{mode.split('_')[0]}_team",
                [(t["chlhl_id"], t["name"]) for t in teams],
                back_to=f"{mode.split('_')[0]}_by_team", page=page,
                page_key=f"t:{mode}:{division_chlhl_id}",
                division_context=division_chlhl_id))
    await callback.answer()


@router.callback_query(F.data.regexp(r"^future_team_div_(\d+)$"))
async def cb_future_team_div(callback: CallbackQuery) -> None:
    _, division_chlhl_id = parse_callback(callback.data)
    await show_team_list(callback, "future_team_div", division_chlhl_id)


@router.callback_query(F.data.regexp(r"^past_team_div_(\d+)$"))
async def cb_past_team_div(callback: CallbackQuery) -> None:
    _, division_chlhl_id = parse_callback(callback.data)
    await show_team_list(callback, "past_team_div", division_chlhl_id)


@router.callback_query(F.data.regexp(r"^toggle_team_div_(\d+)$"))
async def cb_toggle_team_div(callback: CallbackQuery) -> None:
    _, division_chlhl_id = parse_callback(callback.data)
    await show_subs_teams(callback, division_chlhl_id)


@router.callback_query(F.data.regexp(r"^future_team_(\d+)(?::d\d+)?$"))
async def cb_future_team(callback: CallbackQuery) -> None:
    _, team_chlhl_id = parse_callback(callback.data)
    conn = db_conn()
    team = await db.get_team_by_chlhl_id(conn, team_chlhl_id)
    if team is None:
        await safe_edit(callback.message, "Команда не найдена.",
                        section_menu_kb("future", back_to="menu_future"))
        await callback.answer()
        return
    rows = await db.get_upcoming_by_team(conn, team_chlhl_id)
    context = re.search(r":d(\d+)$", callback.data)
    division_id = int(context.group(1)) if context else team['division_chlhl_id']
    await show_matches(
        callback, rows, played=False,
        back_to=f"future_team_div_{division_id}")
    await callback.answer()


@router.callback_query(F.data.regexp(r"^past_team_(\d+)(?::d\d+)?$"))
async def cb_past_team(callback: CallbackQuery) -> None:
    _, team_chlhl_id = parse_callback(callback.data)
    conn = db_conn()
    team = await db.get_team_by_chlhl_id(conn, team_chlhl_id)
    if team is None:
        await safe_edit(callback.message, "Команда не найдена.",
                        section_menu_kb("past", back_to="menu_past"))
        await callback.answer()
        return
    rows = await db.get_past_by_team(conn, team_chlhl_id, limit=-1)
    context = re.search(r":d(\d+)$", callback.data)
    division_id = int(context.group(1)) if context else team['division_chlhl_id']
    await show_matches(
        callback, rows, played=True,
        back_to=f"past_team_div_{division_id}")
    await callback.answer()


# --------------------------------------------------------------- подписки

def add_page_buttons(builder, page: int, count: int, prefix: str) -> None:
    buttons = []
    if page > 0:
        buttons.append(InlineKeyboardButton(text="⬅️", callback_data=f"{prefix}:{page - 1}"))
    if (page + 1) * 10 < count:
        buttons.append(InlineKeyboardButton(text="➡️", callback_data=f"{prefix}:{page + 1}"))
    if buttons:
        builder.row(*buttons)


@router.callback_query(F.data.startswith("subpage:"))
async def cb_subscription_page(callback: CallbackQuery) -> None:
    parts = callback.data.split(":")
    try:
        if len(parts) == 3 and parts[1] == "d":
            await show_subs_divisions(callback, page=int(parts[2]))
        elif len(parts) == 4 and parts[1] == "t":
            await show_subs_teams(callback, int(parts[2]), page=int(parts[3]))
        else:
            raise ValueError
    except (ValueError, TypeError):
        await callback.answer("Страница недоступна", show_alert=True)


async def show_subs_divisions(callback: CallbackQuery, *, answer: bool = True, page: int = 0) -> None:
    """Список дивизионов с отметкой текущего состояния подписки."""
    conn = db_conn()
    subs = {s["chlhl_id"] for s in
            await db.get_user_subscriptions(conn, callback.from_user.id)
            if s["kind"] == "division"}
    divisions = await db.get_divisions(conn)
    if not divisions:
        await safe_edit(callback.message, "Дивизионы ещё не загружены.",
                        section_menu_kb("subs"))
        if answer:
            await callback.answer()
        return
    builder = InlineKeyboardBuilder()
    page = max(0, min(page, (len(divisions) - 1) // 10))
    for d in divisions[page * 10:(page + 1) * 10]:
        mark = "✅ " if d["chlhl_id"] in subs else ""
        builder.row(InlineKeyboardButton(
            text=f"{mark}{d['name']}", callback_data=f"set_div_{d['chlhl_id']}_{0 if d['chlhl_id'] in subs else 1}"))
    add_page_buttons(builder, page, len(divisions), "subpage:d")
    builder.row(*_back_row("menu_subs"), *_main_menu_row())
    await safe_edit(callback.message, "Выбери дивизион (✅ — подписка активна):",
                    builder.as_markup())
    if answer:
        await callback.answer()


@router.callback_query(F.data == "subs_div")
async def cb_subs_div(callback: CallbackQuery) -> None:
    await show_subs_divisions(callback)


@router.callback_query(F.data == "subs_team")
async def cb_subs_team(callback: CallbackQuery) -> None:
    await show_division_list(callback, "toggle_team_div", "menu_subs")
    await callback.answer()


async def show_subs_teams(callback: CallbackQuery, division_chlhl_id: int, *, answer: bool = True, page: int = 0) -> None:
    conn = db_conn()
    division = await db.get_division_by_chlhl_id(conn, division_chlhl_id)
    if division is None:
        await safe_edit(callback.message, "Дивизион не найден.",
                        section_menu_kb("subs"))
        if answer:
            await callback.answer()
        return
    teams = await db.get_teams_by_division(conn, division["id"])
    subs = {s["chlhl_id"] for s in
            await db.get_user_subscriptions(conn, callback.from_user.id)
            if s["kind"] == "team"}
    if not teams:
        await safe_edit(callback.message, "В этом дивизионе пока нет команд.",
                        match_list_kb(back_to="subs_team"))
        if answer:
            await callback.answer()
        return
    builder = InlineKeyboardBuilder()
    page = max(0, min(page, (len(teams) - 1) // 10))
    for t in teams[page * 10:(page + 1) * 10]:
        mark = "✅ " if t["chlhl_id"] in subs else ""
        builder.row(InlineKeyboardButton(
            text=f"{mark}{t['name']}",
            callback_data=f"set_team_{t['chlhl_id']}_{0 if t['chlhl_id'] in subs else 1}:d{division_chlhl_id}"))
    add_page_buttons(builder, page, len(teams), f"subpage:t:{division_chlhl_id}")
    builder.row(*_back_row("subs_team"), *_main_menu_row())
    await safe_edit(callback.message,
                    f"Дивизион «{esc(division['name'])}» (✅ — подписка активна):",
                    builder.as_markup())
    if answer:
        await callback.answer()


@router.callback_query(F.data.regexp(r"^set_(div|team)_\d+_[01](?::d\d+)?$"))
async def cb_set_subscription(callback: CallbackQuery) -> None:
    match = re.fullmatch(r"set_(div|team)_(\d+)_([01])(?::d(\d+))?", callback.data)
    kind_code, id_text, state, context = match.groups()
    kind = "division" if kind_code == "div" else "team"
    target_id = int(id_text)
    conn = db_conn()
    try:
        target = await (db.get_division_by_chlhl_id(conn, target_id) if kind == "division"
                        else db.get_team_by_chlhl_id(conn, target_id))
        if target is None:
            raise LookupError
        await db.set_subscription(conn, callback.from_user.id, kind, target_id, state == "1")
        await callback.answer("Подписка оформлена ✅" if state == "1" else "Подписка отменена")
        if kind == "division":
            await show_subs_divisions(callback, answer=False)
        else:
            division_id = int(context) if context else target['division_chlhl_id']
            await show_subs_teams(callback, division_id, answer=False)
    except LookupError:
        await callback.answer("Цель подписки не найдена", show_alert=True)


async def handle_toggle(callback: CallbackQuery, kind: str,
                        chlhl_id: int) -> None:
    """Переключает подписку и подтверждает callback.answer'ом."""
    conn = db_conn()
    if kind == "division":
        target = await db.get_division_by_chlhl_id(conn, chlhl_id)
    else:
        target = await db.get_team_by_chlhl_id(conn, chlhl_id)
    if target is None:
        await callback.answer("Цель подписки не найдена", show_alert=True)
        return
    try:
        subscribed = await db.toggle_subscription(conn, callback.from_user.id,
                                                  kind, chlhl_id, target["name"])
    except LookupError:
        await callback.answer("Цель подписки не найдена в БД", show_alert=True)
        return
    await callback.answer("Подписка оформлена ✅" if subscribed
                          else "Подписка отменена")


@router.callback_query(F.data.regexp(r"^toggle_div_(\d+)$"))
async def cb_toggle_div(callback: CallbackQuery) -> None:
    _, division_chlhl_id = parse_callback(callback.data)
    await handle_toggle(callback, "division", division_chlhl_id)
    await show_subs_divisions(callback)


@router.callback_query(F.data.regexp(r"^toggle_team_(\d+)$"))
async def cb_toggle_team(callback: CallbackQuery) -> None:
    _, team_chlhl_id = parse_callback(callback.data)
    conn = db_conn()
    team = await db.get_team_by_chlhl_id(conn, team_chlhl_id)
    await handle_toggle(callback, "team", team_chlhl_id)
    if team is not None:
        await show_subs_teams(callback, team["division_chlhl_id"])
    else:
        await callback.answer()


async def render_subs_list(callback: CallbackQuery, page: int = 0) -> None:
    """Список подписок с кнопками отписки (без ответа на callback)."""
    conn = db_conn()
    subs = await db.get_user_subscriptions(conn, callback.from_user.id)
    if not subs:
        await safe_edit(
            callback.message,
            "У тебя пока нет подписок. Добавь их в разделах «На дивизион» "
            "или «На команду».",
            section_menu_kb("subs"))
        return
    builder = InlineKeyboardBuilder()
    page = max(0, min(page, (len(subs) - 1) // 10))
    for s in subs[page * 10:(page + 1) * 10]:
        icon = "🏆" if s["kind"] == "division" else "🏒"
        builder.row(InlineKeyboardButton(
            text=f"{icon} {s['name'][:55]} — ❌ отписаться",
            callback_data=f"uns:{'d' if s['kind'] == 'division' else 't'}:{s['chlhl_id']}:{page}"))
    add_page_buttons(builder, page, len(subs), "mysubs")
    builder.row(*_back_row("menu_subs"), *_main_menu_row())
    await safe_edit(callback.message, "🔔 Твои подписки:", builder.as_markup())


@router.callback_query(F.data == "subs_list")
async def cb_subs_list(callback: CallbackQuery) -> None:
    await render_subs_list(callback)
    await callback.answer()


@router.callback_query(F.data.regexp(r"^mysubs:\d+$"))
async def cb_mysubs_page(callback: CallbackQuery) -> None:
    await render_subs_list(callback, int(callback.data.split(":")[1]))
    await callback.answer()


@router.callback_query(F.data.regexp(r"^uns:[dt]:\d+:\d+$"))
async def cb_mysubs_unsubscribe(callback: CallbackQuery) -> None:
    _, kind, target_id, page = callback.data.split(":")
    await handle_unsub(callback, "division" if kind == "d" else "team",
                       int(target_id), int(page))


async def handle_unsub(callback: CallbackQuery, kind: str, chlhl_id: int,
                       page: int = 0) -> None:
    conn = db_conn()
    subs = {s["chlhl_id"]: s for s in
            await db.get_user_subscriptions(conn, callback.from_user.id)
            if s["kind"] == kind}
    if chlhl_id in subs:
        try:
            changed = await db.set_subscription(conn, callback.from_user.id, kind, chlhl_id, False)
        except LookupError:
            changed = False
        await callback.answer("Подписка отменена" if changed else "Подписка уже отменена")
    else:
        await callback.answer("Подписка уже отменена")
    await render_subs_list(callback, page)


@router.callback_query(F.data.regexp(r"^unsub_div_(\d+)$"))
async def cb_unsub_div(callback: CallbackQuery) -> None:
    _, division_chlhl_id = parse_callback(callback.data)
    await handle_unsub(callback, "division", division_chlhl_id)


@router.callback_query(F.data.regexp(r"^unsub_team_(\d+)$"))
async def cb_unsub_team(callback: CallbackQuery) -> None:
    _, team_chlhl_id = parse_callback(callback.data)
    await handle_unsub(callback, "team", team_chlhl_id)


@router.callback_query()
async def cb_unknown(callback: CallbackQuery) -> None:
    await callback.answer("Эта кнопка устарела. Откройте главное меню.")
    if isinstance(callback.message, Message):
        await safe_edit(callback.message, "Главное меню — выбери раздел:", main_menu_kb())


# ================================================== middleware аккаунтов

class AccountLoggingMiddleware(BaseMiddleware):
    """Фиксирует пользователя и событие первого подключения на каждый апдейт.

    Ошибка записи аккаунта логируется и не прерывает обработку апдейта.
    """

    def __init__(self, conn) -> None:
        self.conn = conn
        self._lock = asyncio.Lock()

    async def __call__(self, handler, event: Update, data: dict):
        async with self._lock:
            return await self._process(handler, event, data)

    async def _process(self, handler, event: Update, data: dict):
        user: User | None = data.get("event_from_user")
        if user is not None and not user.is_bot:
            try:
                await db.upsert_user(
                    self.conn,
                    user_id=user.id,
                    username=user.username,
                    first_name=user.first_name,
                    last_name=user.last_name,
                    language_code=user.language_code,
                    is_bot=user.is_bot,
                    is_premium=bool(getattr(user, "is_premium", False)),
                    raw=user.model_dump(exclude_none=True),
                )
                await db.record_first_connect(self.conn, user.id)
            except Exception:
                log.exception("Не удалось записать аккаунт пользователя %s",
                              getattr(user, "id", "?"))
        return await handler(event, data)


# ============================================================== обновление

_update_lock = asyncio.Lock()


async def update_data(bot: Bot | None = None) -> None:
    """Полный цикл обновления: скрапинг → БД → (опционально) рассылка.

    Защита от наложения обновлений — ``asyncio.Lock``. Ошибка обновления
    логируется и не роняет бота; при недоступности сайта бот отвечает из БД.
    """
    global _refresh_state, _last_success
    if _update_lock.locked():
        return
    async with _update_lock:
        conn = None
        try:
            divisions, teams, matches, successful = await scraper.run_scraper(with_status=True)
            if not divisions:
                log.warning("Обновление пропущено: сайт недоступен или пуст")
                _refresh_state = "failed"
                return
            conn = await db.connect()
            await db.save_divisions(conn, [d.__dict__ for d in divisions])
            await db.save_teams(conn, [t.__dict__ for t in teams])
            for division_id in tuple(successful):
                old_count = await db.count_matches_in_division(conn, division_id)
                new_count = sum(m.division_chlhl_id == division_id for m in matches)
                if old_count >= 10 and new_count * 2 < old_count:
                    log.warning("Подозрительно неполный сбор дивизиона %s: %s из %s; пропущен",
                                division_id, new_count, old_count)
                    successful.discard(division_id)
                    matches = [m for m in matches if m.division_chlhl_id != division_id]
            new_matches = await db.save_matches(conn, [m.__dict__ for m in matches],
                                                successful_divisions=successful, notify=bot is not None)
            _last_success = await db.last_successful_sync(conn)
            _refresh_state = ("ok" if len(successful) == len(divisions) else
                              "partial" if successful else "failed")
            log.info("Обновление завершено: матчей %s, новых %s",
                     len(matches), len(new_matches))
            try:
                tables = await scraper.fetch_standings(divisions)
                saved_tables = 0
                for source_id, rows in tables.items():
                    try:
                        roster = {team.chlhl_id for team in teams if team.division_chlhl_id == source_id}
                        if roster and len(rows) < len(roster):
                            log.warning("Таблица дивизиона %s содержит %s команд из %s — сохранена предыдущая",
                                        source_id, len(rows), len(roster))
                            continue
                        await db.save_standings(conn, source_id, [row.__dict__ for row in rows])
                        saved_tables += 1
                    except Exception:
                        log.exception("Не удалось сохранить таблицу дивизиона %s", source_id)
                log.info("Обновлены турнирные таблицы: %s из %s", saved_tables, len(divisions))
            except Exception:
                log.exception("Не удалось обновить турнирные таблицы")
        except Exception:
            _refresh_state = "failed"
            log.exception("Ошибка обновления данных")
        finally:
            if conn is not None:
                await conn.close()



_delivery_lock = asyncio.Lock()


async def deliver_pending(bot: Bot) -> None:
    """Доставляет сохранённые события; временные ошибки оставляют их в очереди."""
    if _delivery_lock.locked():
        return
    async with _delivery_lock:
        conn = await db.connect()
        try:
            rows = await db.pending_deliveries(conn)
            for m in rows:
                users = await db.get_subscribers_for_match(conn, m['division_chlhl_id'],
                                                            m['team1_id'], m['team2_id'])
                if m['user_id'] not in users:
                    await db.finish_delivery(conn, m['delivery_id'], 'cancelled')
                    continue
                text = (f"🆕 Новая игра: <b>{esc(m['team1_name'])} – {esc(m['team2_name'])}</b>\n"
                        f"🏆 {esc(m['division_name'])}\n"
                        f"📅 {esc(m['date'] or 'Уточняется')} {esc(m['time'] or 'Уточняется')}\n"
                        f"🏟 {esc(m['stadium'] or 'Уточняется')}\n📍 {esc(m['address'] or 'Уточняется')}")
                rate_limited = False
                failed = False
                try:
                    for part in match_pages([text]):
                        await bot.send_message(m['user_id'], part, parse_mode='HTML')
                        await asyncio.sleep(NOTIFY_THROTTLE)
                except (TelegramForbiddenError, TelegramBadRequest):
                    failed = True
                    await db.finish_delivery(conn, m['delivery_id'], 'failed')
                except Exception as exc:
                    from datetime import datetime, timedelta, timezone
                    failed = True
                    rate_limited = isinstance(exc, TelegramRetryAfter)
                    delay = max(60, getattr(exc, 'retry_after', 60))
                    next_at = (datetime.now(timezone.utc) + timedelta(seconds=delay)).isoformat(timespec='seconds')
                    await db.postpone_delivery(conn, m['delivery_id'], next_at, all_pending=rate_limited)
                    log.warning("Не удалось доставить уведомление пользователю %s: %s", m['user_id'], exc)
                else:
                    await db.finish_delivery(conn, m['delivery_id'], 'sent')
                if rate_limited:
                    break
                if failed:
                    await asyncio.sleep(NOTIFY_THROTTLE)
        finally:
            await conn.close()


# ============================================================== логирование

_TRUTHY = {"1", "true", "yes", "on"}


def parse_log_level(value: str) -> int | None:
    """Имя уровня → константа logging; неизвестное — None (fallback)."""
    return getattr(logging, (value or "").strip().upper(), None) \
        if (value or "").strip().upper().isalpha() else None


def setup_logging() -> None:
    """Консоль INFO всегда; опциональное файловое логирование из .env.

    ``LOG_FILE_ENABLED`` (по умолчанию false), ``LOG_FILE`` (bot.log),
    ``LOG_LEVEL`` (INFO; неизвестный уровень — предупреждение и fallback на
    INFO). Корневой уровень — ``min(INFO, LOG_LEVEL)``, чтобы DEBUG доходил
    до файла.
    """
    root = logging.getLogger()
    console = logging.StreamHandler()
    console.setFormatter(logging.Formatter(
        "%(asctime)s %(levelname)s %(name)s: %(message)s"))
    console.setLevel(logging.INFO)
    root.addHandler(console)

    if os.getenv("LOG_FILE_ENABLED", "").strip().lower() not in _TRUTHY:
        root.setLevel(logging.INFO)
        return
    file_path = os.getenv("LOG_FILE", "bot.log")
    file_level_name = os.getenv("LOG_LEVEL", "INFO")
    file_level = parse_log_level(file_level_name)
    if file_level is None:
        log.warning("Неизвестный LOG_LEVEL=%r — используется INFO", file_level_name)
        file_level = logging.INFO
    file_handler = logging.FileHandler(file_path, encoding="utf-8")
    file_handler.setFormatter(logging.Formatter(
        "%(asctime)s %(levelname)s %(name)s: %(message)s"))
    file_handler.setLevel(file_level)
    root.addHandler(file_handler)
    root.setLevel(min(logging.INFO, file_level))


# =================================================================== запуск

def create_scheduler(bot: Bot) -> AsyncIOScheduler:
    """Планирование сбора по местному часу и обработки очереди."""
    scheduler = AsyncIOScheduler(timezone=TIMEZONE)
    scheduler.add_job(
        functools.partial(update_data_with_notify, bot), "cron", id="hourly_update",
        minute=0, timezone=TIMEZONE, max_instances=1, coalesce=True,
        misfire_grace_time=300)
    scheduler.add_job(deliver_pending, "interval", id="notifications",
                      seconds=60, args=(bot,), max_instances=1, coalesce=True)
    return scheduler


async def main(token: str) -> None:
    global _last_success, _refresh_state
    set_conn(await db.connect())
    _last_success = await db.last_successful_sync(_conn)
    _refresh_state = "loading"
    initial_update = asyncio.create_task(update_data())

    bot = Bot(token=token)
    scheduler = create_scheduler(bot)
    scheduler.start()
    delivery_task = asyncio.create_task(deliver_pending(bot))

    dispatcher = Dispatcher()
    dispatcher.update.outer_middleware(AccountLoggingMiddleware(_conn))
    dispatcher.include_router(router)
    try:
        await dispatcher.start_polling(bot)
    finally:
        scheduler.shutdown(wait=False)
        initial_update.cancel()
        delivery_task.cancel()
        await asyncio.gather(initial_update, delivery_task, return_exceptions=True)
        async with _update_lock, _delivery_lock:
            pass
        await _conn.close()


async def update_data_with_notify(bot: Bot) -> None:
    """Обновление с рассылкой уведомлений (используется из main)."""
    await update_data(bot)


def run() -> None:
    load_dotenv(Path(__file__).resolve().parent.parent / ".env")
    setup_logging()
    token = os.getenv("BOT_TOKEN", "").strip()
    if not re.match(r"^\d+:[\w-]{30,}$", token):
        print("Ошибка: BOT_TOKEN не задан или некорректен.\n"
              "Создайте файл .env на основе .env-example и впишите токен бота "
              "(получить: @BotFather в Telegram).", file=sys.stderr)
        sys.exit(1)
    try:
        asyncio.run(main(token))
    except (KeyboardInterrupt, SystemExit):
        raise
    except Exception:
        log.exception("Бот остановился с ошибкой")
        raise


if __name__ == "__main__":
    run()
