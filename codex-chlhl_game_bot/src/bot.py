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
from pathlib import Path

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

    Предстоящий: команды, дата, время, стадион, адрес.
    Прошедший: команды, счёт, дата, стадион.
    """
    if played:
        score1 = row["score1"] if row["score1"] is not None else "-"
        score2 = row["score2"] if row["score2"] is not None else "-"
        header = f"<b>{esc(row['team1_name'])} – {esc(row['team2_name'])}</b> — {score1}:{score2}"
    else:
        header = f"<b>{esc(row['team1_name'])} – {esc(row['team2_name'])}</b>"
    parts = [header]
    if row["date"]:
        day_line = format_date_iso(row["date"])
        if not played and row["time"]:
            day_line += f", {esc(row['time'])}"
        parts.append(day_line)
    if row["stadium"]:
        parts.append(f"🏟 {esc(row['stadium'])}")
    if not played and row["address"]:
        parts.append(f"📍 {esc(row['address'])}")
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
    match = re.match(r"^([a-z_]+)_(\d+)$", data or "")
    if match:
        return match.group(1), int(match.group(2))
    return (data or ""), None


# ============================================================== клавиатуры

def main_menu_kb() -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(InlineKeyboardButton(text="📅 Будущие игры", callback_data="menu_future"))
    builder.row(InlineKeyboardButton(text="🏁 Прошедшие игры", callback_data="menu_past"))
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
            back_to: str) -> InlineKeyboardMarkup:
    """Список дивизионов/команд кнопками + Назад + Главное меню.

    ``mode`` — префикс callback_data: ``future_div``, ``toggle_team_div`` и т.п.
    """
    builder = InlineKeyboardBuilder()
    for chlhl_id, name in ids_names:
        builder.row(InlineKeyboardButton(text=name, callback_data=f"{mode}_{chlhl_id}"))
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
        "командам, а также подписаться на обновления.",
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
                             back_to: str) -> None:
    conn = db_conn()
    divisions = await db.get_divisions(conn)
    if not divisions:
        if mode.startswith("future"):
            section = "future"
        elif mode.startswith("past"):
            section = "past"
        else:
            section = "subs"
        await safe_edit(callback.message,
                        "Дивизионы ещё не загружены — попробуй позже.",
                        section_menu_kb(section))
        return
    await safe_edit(
        callback.message, "Выбери дивизион:",
        list_kb(mode, [(d["chlhl_id"], d["name"]) for d in divisions], back_to))


async def show_matches(callback: CallbackQuery, rows: list, played: bool,
                       back_to: str, page: int = 0, origin: str | None = None) -> None:
    origin = origin or callback.data
    pages = max(1, (len(rows) + 9) // 10)
    page = min(max(0, page), pages - 1)
    cards = [format_match_card(row, played) for row in rows[page * 10:(page + 1) * 10]]
    text = "\n\n".join(cards) if cards else ("Нет прошедших игр" if played else "Нет предстоящих игр")
    # При длинных карточках показываем безопасный текст без разрыва HTML-сущностей.
    if len(text) > 4000:
        text = esc("\n\n".join(re.sub(r'<[^>]+>', '', card) for card in cards)[:1900])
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


@router.callback_query(F.data.startswith("page:"))
async def cb_match_page(callback: CallbackQuery) -> None:
    try:
        _, origin, page_str = callback.data.split(":")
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
            back = f"{'past' if played else 'future'}_team_div_{team['division_chlhl_id']}"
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
                         division_chlhl_id: int) -> None:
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
                back_to=f"{mode}_{division_chlhl_id}"))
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
    await show_team_list(callback, "toggle_team_div", division_chlhl_id)


@router.callback_query(F.data.regexp(r"^future_team_(\d+)$"))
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
    await show_matches(
        callback, rows, played=False,
        back_to=f"future_team_div_{team['division_chlhl_id']}")
    await callback.answer()


@router.callback_query(F.data.regexp(r"^past_team_(\d+)$"))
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
    await show_matches(
        callback, rows, played=True,
        back_to=f"past_team_div_{team['division_chlhl_id']}")
    await callback.answer()


# --------------------------------------------------------------- подписки

async def show_subs_divisions(callback: CallbackQuery) -> None:
    """Список дивизионов с отметкой текущего состояния подписки."""
    conn = db_conn()
    subs = {s["chlhl_id"] for s in
            await db.get_user_subscriptions(conn, callback.from_user.id)
            if s["kind"] == "division"}
    divisions = await db.get_divisions(conn)
    if not divisions:
        await safe_edit(callback.message, "Дивизионы ещё не загружены.",
                        section_menu_kb("subs"))
        await callback.answer()
        return
    builder = InlineKeyboardBuilder()
    for d in divisions:
        mark = "✅ " if d["chlhl_id"] in subs else ""
        builder.row(InlineKeyboardButton(
            text=f"{mark}{d['name']}", callback_data=f"toggle_div_{d['chlhl_id']}"))
    builder.row(*_back_row("menu_subs"), *_main_menu_row())
    await safe_edit(callback.message, "Выбери дивизион (✅ — подписка активна):",
                    builder.as_markup())
    await callback.answer()


@router.callback_query(F.data == "subs_div")
async def cb_subs_div(callback: CallbackQuery) -> None:
    await show_subs_divisions(callback)


@router.callback_query(F.data == "subs_team")
async def cb_subs_team(callback: CallbackQuery) -> None:
    await show_division_list(callback, "toggle_team_div", "menu_subs")
    await callback.answer()


async def show_subs_teams(callback: CallbackQuery, division_chlhl_id: int) -> None:
    conn = db_conn()
    division = await db.get_division_by_chlhl_id(conn, division_chlhl_id)
    if division is None:
        await safe_edit(callback.message, "Дивизион не найден.",
                        section_menu_kb("subs"))
        await callback.answer()
        return
    teams = await db.get_teams_by_division(conn, division["id"])
    subs = {s["chlhl_id"] for s in
            await db.get_user_subscriptions(conn, callback.from_user.id)
            if s["kind"] == "team"}
    if not teams:
        await safe_edit(callback.message, "В этом дивизионе пока нет команд.",
                        match_list_kb(back_to="subs_team"))
        await callback.answer()
        return
    builder = InlineKeyboardBuilder()
    for t in teams:
        mark = "✅ " if t["chlhl_id"] in subs else ""
        builder.row(InlineKeyboardButton(
            text=f"{mark}{t['name']}", callback_data=f"toggle_team_{t['chlhl_id']}"))
    builder.row(*_back_row("subs_team"), *_main_menu_row())
    await safe_edit(callback.message,
                    f"Дивизион «{esc(division['name'])}» (✅ — подписка активна):",
                    builder.as_markup())
    await callback.answer()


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


async def render_subs_list(callback: CallbackQuery) -> None:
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
    for s in subs:
        icon = "🏆" if s["kind"] == "division" else "🏒"
        builder.row(InlineKeyboardButton(
            text=f"{icon} {s['name']} — ❌ отписаться",
            callback_data=f"unsub_{'div' if s['kind'] == 'division' else 'team'}_{s['chlhl_id']}"))
    builder.row(*_back_row("menu_subs"), *_main_menu_row())
    await safe_edit(callback.message, "🔔 Твои подписки:", builder.as_markup())


@router.callback_query(F.data == "subs_list")
async def cb_subs_list(callback: CallbackQuery) -> None:
    await render_subs_list(callback)
    await callback.answer()


async def handle_unsub(callback: CallbackQuery, kind: str, chlhl_id: int) -> None:
    conn = db_conn()
    subs = {s["chlhl_id"]: s for s in
            await db.get_user_subscriptions(conn, callback.from_user.id)
            if s["kind"] == kind}
    if chlhl_id in subs:
        await db.toggle_subscription(conn, callback.from_user.id, kind,
                                     chlhl_id, subs[chlhl_id]["name"])
        await callback.answer("Подписка отменена")
    else:
        await callback.answer("Подписка уже отменена")
    await render_subs_list(callback)


@router.callback_query(F.data.regexp(r"^unsub_div_(\d+)$"))
async def cb_unsub_div(callback: CallbackQuery) -> None:
    _, division_chlhl_id = parse_callback(callback.data)
    await handle_unsub(callback, "division", division_chlhl_id)


@router.callback_query(F.data.regexp(r"^unsub_team_(\d+)$"))
async def cb_unsub_team(callback: CallbackQuery) -> None:
    _, team_chlhl_id = parse_callback(callback.data)
    await handle_unsub(callback, "team", team_chlhl_id)


# ================================================== middleware аккаунтов

class AccountLoggingMiddleware(BaseMiddleware):
    """Фиксирует пользователя и событие первого подключения на каждый апдейт.

    Ошибка записи аккаунта логируется и не прерывает обработку апдейта.
    """

    def __init__(self, conn) -> None:
        self.conn = conn

    async def __call__(self, handler, event: Update, data: dict):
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
                    raw=user.model_dump(exclude_none=True, exclude={"id"}),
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
    if _update_lock.locked():
        return
    async with _update_lock:
        conn = None
        try:
            divisions, teams, matches, successful = await scraper.run_scraper(with_status=True)
            if not divisions:
                log.warning("Обновление пропущено: сайт недоступен или пуст")
                return
            conn = await db.connect()
            await db.save_divisions(conn, [d.__dict__ for d in divisions])
            await db.save_teams(conn, [t.__dict__ for t in teams])
            new_matches = await db.save_matches(conn, [m.__dict__ for m in matches],
                                                successful_divisions=successful, notify=bot is not None)
            log.info("Обновление завершено: матчей %s, новых %s",
                     len(matches), len(new_matches))
        except Exception:
            log.exception("Ошибка обновления данных")
        finally:
            if conn is not None:
                await conn.close()


async def notify_new_matches(bot: Bot, conn, new_matches: list[dict]) -> None:
    """Рассылает подписчикам уведомления о новых предстоящих матчах.

    Получатели — подписчики дивизиона и обеих команд (дедупликация);
    ошибки доставки не прерывают рассылку.
    """
    for m in new_matches:
        users = await db.get_subscribers_for_match(
            conn, m["division_chlhl_id"], m.get("team1_id"), m.get("team2_id"))
        if not users:
            continue
        parts = [f"🆕 Новый матч: <b>{esc(m['team1_name'])} – {esc(m['team2_name'])}</b>"]
        if m.get("date"):
            day = format_date_iso(m["date"])
            parts.append(day + (f", {esc(m['time'])}" if m.get("time") else ""))
        if m.get("stadium"):
            parts.append(f"🏟 {esc(m['stadium'])}")
        if m.get("address"):
            parts.append(f"📍 {esc(m['address'])}")
        text = "\n".join(parts)
        for user_id in sorted(users):
            try:
                await bot.send_message(user_id, text, parse_mode="HTML")
            except Exception as exc:
                log.warning("Не удалось доставить уведомление пользователю %s: %s",
                            user_id, exc)
            await asyncio.sleep(NOTIFY_THROTTLE)


_delivery_lock = asyncio.Lock()


async def deliver_pending(bot: Bot) -> None:
    """Доставляет сохранённые события; временные ошибки оставляют их в очереди."""
    if _delivery_lock.locked():
        return
    async with _delivery_lock:
        conn = await db.connect()
        try:
            rows = await (await conn.execute("""
                SELECT n.id AS delivery_id, n.user_id, m.*, d.name AS division_name
                FROM notification_deliveries n
                JOIN upcoming_matches m ON m.chlhl_id=n.match_source_id
                JOIN divisions d ON d.id=m.division_id
                WHERE n.status='pending' AND (n.next_attempt_at IS NULL OR n.next_attempt_at<=?)
                ORDER BY n.id LIMIT 100
            """, (db.utc_now(),))).fetchall()
            for m in rows:
                users = await db.get_subscribers_for_match(conn, (await (await conn.execute(
                    "SELECT chlhl_id FROM divisions WHERE id=?", (m['division_id'],))).fetchone())[0],
                    m['team1_id'], m['team2_id'])
                if m['user_id'] not in users:
                    await conn.execute("UPDATE notification_deliveries SET status='cancelled' WHERE id=?", (m['delivery_id'],))
                    await conn.commit()
                    continue
                text = (f"🆕 Новая игра: <b>{esc(m['team1_name'])} – {esc(m['team2_name'])}</b>\n"
                        f"🏆 {esc(m['division_name'])}\n"
                        f"📅 {esc(m['date'] or 'Уточняется')} {esc(m['time'] or 'Уточняется')}\n"
                        f"🏟 {esc(m['stadium'] or 'Уточняется')}\n📍 {esc(m['address'] or 'Уточняется')}")
                try:
                    await bot.send_message(m['user_id'], text, parse_mode='HTML')
                except TelegramForbiddenError:
                    await conn.execute("UPDATE notification_deliveries SET status='failed', attempts=attempts+1 WHERE id=?", (m['delivery_id'],))
                except Exception as exc:
                    from datetime import datetime, timedelta, timezone
                    delay = max(60, getattr(exc, 'retry_after', 60))
                    next_at = (datetime.now(timezone.utc) + timedelta(seconds=delay)).isoformat(timespec='seconds')
                    await conn.execute("UPDATE notification_deliveries SET attempts=attempts+1, next_attempt_at=? WHERE id=?", (next_at, m['delivery_id']))
                    log.warning("Не удалось доставить уведомление пользователю %s: %s", m['user_id'], exc)
                else:
                    await conn.execute("UPDATE notification_deliveries SET status='sent', sent_at=?, attempts=attempts+1 WHERE id=?", (db.utc_now(), m['delivery_id']))
                await conn.commit()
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

async def main(token: str) -> None:
    set_conn(await db.connect())
    initial_update = asyncio.create_task(update_data())

    bot = Bot(token=token)
    scheduler = AsyncIOScheduler(timezone=TIMEZONE)
    scheduler.add_job(
        functools.partial(update_data_with_notify, bot), "cron",
        minute=0, timezone=TIMEZONE, max_instances=1)
    scheduler.add_job(deliver_pending, "interval", seconds=60, args=(bot,), max_instances=1)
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
