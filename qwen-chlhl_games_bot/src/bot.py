import logging
import asyncio
import os
import html
from datetime import date
import aiosqlite
from aiogram import Bot, Dispatcher, types, Router, F
from aiogram.filters import Command
from aiogram.utils.keyboard import InlineKeyboardBuilder
from aiogram.types import CallbackQuery
from aiogram.exceptions import TelegramBadRequest
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from dotenv import load_dotenv

import database as db
import scraper


def setup_logging():
    """Консольное логирование (INFO) + опциональное файловое по уровням.

    Файловое логирование по умолчанию выключено. Включается через .env:
      LOG_FILE_ENABLED=true, LOG_FILE=bot.log, LOG_LEVEL=DEBUG|INFO|WARNING|ERROR.
    """
    root = logging.getLogger()
    console = logging.StreamHandler()
    console.setLevel(logging.INFO)
    console.setFormatter(logging.Formatter("%(levelname)s:%(name)s:%(message)s"))
    root.addHandler(console)
    root.setLevel(logging.INFO)

    enabled = os.getenv("LOG_FILE_ENABLED", "false").strip().lower() in ("1", "true", "yes", "on")
    if not enabled:
        return

    level_name = os.getenv("LOG_LEVEL", "INFO").strip().upper()
    level = getattr(logging, level_name, None)
    if level not in (logging.DEBUG, logging.INFO, logging.WARNING, logging.ERROR):
        root.warning("Неизвестный LOG_LEVEL=%s — используется INFO", level_name)
        level, level_name = logging.INFO, "INFO"

    path = os.getenv("LOG_FILE", "bot.log")
    file_handler = logging.FileHandler(path, encoding="utf-8")
    file_handler.setLevel(level)
    file_handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s:%(name)s:%(message)s"))
    root.addHandler(file_handler)
    # Опускаем корневой уровень, чтобы сообщения ниже INFO (DEBUG) доходили до файла
    root.setLevel(min(logging.INFO, level))
    root.info("Файловое логирование включено: %s (уровень %s)", path, level_name)


load_dotenv()
setup_logging()
BOT_TOKEN = os.getenv('BOT_TOKEN')
if not BOT_TOKEN:
    raise SystemExit("BOT_TOKEN не задан. Скопируйте .env-example в .env и укажите токен бота.")
bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()
router = Router()

_update_lock = asyncio.Lock()

# Какие префиксы кнопок и куда «Назад» вести для каждого режима выбора дивизиона/команды
DIV_SELECT = {
    'future_by_div': ('future_div', 'menu_future'),
    'past_by_div': ('past_div', 'menu_past'),
    'subs_div': ('toggle_div', 'menu_subs'),
}
TEAM_SELECT = {
    'future_by_team': ('future_team_div', 'menu_future'),
    'past_by_team': ('past_team_div', 'menu_past'),
    'subs_team': ('toggle_team_div', 'menu_subs'),
}


def format_date(value):
    try:
        return date.fromisoformat(value).strftime("%d.%m.%Y")
    except (ValueError, TypeError):
        return value or ""


def esc(value):
    return html.escape(str(value)) if value is not None else ""


def user_info(user):
    return {
        'user_id': user.id,
        'username': user.username,
        'first_name': user.first_name,
        'last_name': user.last_name,
        'language_code': user.language_code,
        'is_bot': user.is_bot,
        'is_premium': getattr(user, 'is_premium', None),
        'raw_json': user.model_dump_json(exclude_none=True),
    }


async def account_middleware(handler, event, data):
    """Логирует аккаунт пользователя при каждом апдейте (инфо, первое подключение, активность)."""
    user = data.get('event_from_user')
    if user is not None:
        try:
            await db.record_user(user_info(user))
        except Exception as e:
            logging.error(f"Ошибка record_user: {e}")
    return await handler(event, data)


def future_card(m):
    return (f"🏒 {esc(m['team1_name'])} - {esc(m['team2_name'])}\n"
            f"🗓 {format_date(m['date'])} ⏰ {esc(m['time'])}\n"
            f"🏟 {esc(m['stadium']) or 'Уточняется'} | 📍 {esc(m['address'])}")


def past_card(m):
    return (f"🏒 {esc(m['team1_name'])} - {esc(m['team2_name'])}\n"
            f"🏆 <b>{m['score1']} : {m['score2']}</b>\n"
            f"🗓 {format_date(m['date'])} | 🏟 {esc(m['stadium']) or 'Уточняется'}")


async def safe_edit(message, text, reply_markup=None, parse_mode="HTML"):
    try:
        await message.edit_text(text, reply_markup=reply_markup, parse_mode=parse_mode)
    except TelegramBadRequest as e:
        if "message is not modified" in str(e):
            return
        raise


def chunk_cards(header, cards, limit=4000):
    """Упаковывает карточки матчей в куски не длиннее лимита Telegram (с запасом)."""
    chunks = []
    current = header
    for card in cards:
        piece = card + "\n\n"
        if len(current) + len(piece) > limit and current != header:
            chunks.append(current)
            current = ""
        current += piece
    if current.strip():
        chunks.append(current)
    return chunks


async def send_match_list(c, header, cards, back_cb, empty_text="Нет игр."):
    kb = InlineKeyboardBuilder()
    kb.button(text="⬅️ Назад", callback_data=back_cb)
    if not cards:
        await safe_edit(c.message, header + empty_text, kb.as_markup())
        return
    chunks = chunk_cards(header, cards)
    for i, chunk in enumerate(chunks):
        last = i == len(chunks) - 1
        markup = kb.as_markup() if last else None
        if i == 0:
            await safe_edit(c.message, chunk, markup)
        else:
            await c.message.answer(chunk, parse_mode="HTML", reply_markup=markup)


async def update_data(notify_users=False):
    async with _update_lock:
        logging.info("Запуск обновления данных...")
        try:
            divisions, teams, matches = await scraper.run_scraper()
            div_map = await db.save_divisions(divisions)
            team_map = await db.save_teams(teams, div_map)
            new_matches = await db.save_matches(matches, div_map, team_map)

            if notify_users and new_matches:
                await notify_new_matches(new_matches)
        except Exception as e:
            logging.error(f"Ошибка обновления: {e}")


async def notify_new_matches(new_matches):
    async with aiosqlite.connect(db.DB_NAME) as conn:
        conn.row_factory = aiosqlite.Row
        for m in new_matches:
            if m.get('is_played'):
                continue

            cursor = await conn.execute("SELECT * FROM matches WHERE chlhl_id = ?", (m['chlhl_id'],))
            db_match = await cursor.fetchone()
            if not db_match:
                continue

            div_id = db_match['division_id']
            t1_id, t2_id = db_match['team1_id'], db_match['team2_id']

            query = "SELECT user_id FROM subscriptions WHERE division_id = ?"
            params = [div_id]
            if t1_id:
                query += " OR team_id = ?"
                params.append(t1_id)
            if t2_id:
                query += " OR team_id = ?"
                params.append(t2_id)

            sub_cur = await conn.execute(query, params)
            subscribers = await sub_cur.fetchall()

            if subscribers:
                text = (f"🔔 <b>Новая игра добавлена!</b>\n\n"
                        f"🏒 {esc(m['team1_name'])} - {esc(m['team2_name'])}\n"
                        f"🗓 {format_date(m['date'])} ⏰ {esc(m['time'])}\n"
                        f"🏟 {esc(m.get('stadium')) or 'Уточняется'} | 📍 {esc(m.get('address'))}\n")
                user_ids = set(s['user_id'] for s in subscribers)
                for uid in user_ids:
                    try:
                        await bot.send_message(uid, text, parse_mode="HTML")
                        await asyncio.sleep(0.1)  # Защита от лимитов Telegram
                    except Exception as e:
                        logging.error(f"Ошибка отправки {uid}: {e}")


def main_menu_kb():
    kb = InlineKeyboardBuilder()
    kb.button(text="📅 Будущие игры", callback_data="menu_future")
    kb.button(text="🏁 Прошедшие игры", callback_data="menu_past")
    kb.button(text="🔔 Подписки", callback_data="menu_subs")
    kb.adjust(1)
    return kb.as_markup()


@router.message(Command("start"))
async def cmd_start(message: types.Message):
    await message.answer("🏒 Привет! Я бот ЧЛХЛ.\nВыберите раздел:", reply_markup=main_menu_kb())


@router.callback_query(F.data == "menu_main")
async def menu_main(c: CallbackQuery):
    await safe_edit(c.message, "🏒 Привет! Я бот ЧЛХЛ.\nВыберите раздел:", main_menu_kb())


@router.callback_query(F.data == "menu_future")
async def menu_future(c: CallbackQuery):
    kb = InlineKeyboardBuilder()
    kb.button(text="🏆 По дивизионам", callback_data="future_by_div")
    kb.button(text="🏒 По командам", callback_data="future_by_team")
    kb.button(text="⬅️ Главное меню", callback_data="menu_main")
    kb.adjust(1)
    await safe_edit(c.message, "📅 Как отфильтровать будущие игры?", kb.as_markup())


@router.callback_query(F.data == "menu_past")
async def menu_past(c: CallbackQuery):
    kb = InlineKeyboardBuilder()
    kb.button(text="🏆 По дивизионам", callback_data="past_by_div")
    kb.button(text="🏒 По командам", callback_data="past_by_team")
    kb.button(text="⬅️ Главное меню", callback_data="menu_main")
    kb.adjust(1)
    await safe_edit(c.message, "🏁 Как отфильтровать прошедшие игры?", kb.as_markup())


@router.callback_query(F.data == "menu_subs")
async def menu_subs(c: CallbackQuery):
    kb = InlineKeyboardBuilder()
    kb.button(text="➕ На дивизион", callback_data="subs_div")
    kb.button(text="➕ На команду", callback_data="subs_team")
    kb.button(text="📋 Мои подписки", callback_data="subs_list")
    kb.button(text="⬅️ Главное меню", callback_data="menu_main")
    kb.adjust(1)
    await safe_edit(c.message, "🔔 Настройка уведомлений:", kb.as_markup())


@router.callback_query(F.data.in_(["future_by_div", "past_by_div", "subs_div"]))
async def select_division(c: CallbackQuery):
    prefix, back = DIV_SELECT[c.data]
    divisions = await db.get_all_divisions()
    kb = InlineKeyboardBuilder()
    for d in divisions:
        kb.button(text=d['name'], callback_data=f"{prefix}_{d['id']}")
    kb.adjust(1)
    kb.button(text="⬅️ Назад", callback_data=back)
    await safe_edit(c.message, "Выберите дивизион:", kb.as_markup())


@router.callback_query(F.data.in_(["future_by_team", "past_by_team", "subs_team"]))
async def select_team_start(c: CallbackQuery):
    prefix, back = TEAM_SELECT[c.data]
    divisions = await db.get_all_divisions()
    kb = InlineKeyboardBuilder()
    for d in divisions:
        kb.button(text=d['name'], callback_data=f"{prefix}_{d['id']}")
    kb.adjust(1)
    kb.button(text="⬅️ Назад", callback_data=back)
    await safe_edit(c.message, "Выберите дивизион, чтобы увидеть команды:", kb.as_markup())


@router.callback_query(F.data.startswith("future_div_"))
async def show_future_by_div(c: CallbackQuery):
    div_id = int(c.data.split('_')[-1])
    matches = await db.get_upcoming_matches_by_div(div_id)
    await send_match_list(c, "📅 <b>Предстоящие игры:</b>\n\n",
                          [future_card(m) for m in matches], "future_by_div",
                          empty_text="Нет предстоящих игр.")


@router.callback_query(F.data.startswith("past_div_"))
async def show_past_by_div(c: CallbackQuery):
    div_id = int(c.data.split('_')[-1])
    matches = await db.get_past_matches_by_div(div_id)
    await send_match_list(c, "🏁 <b>Прошедшие игры:</b>\n\n",
                          [past_card(m) for m in matches], "past_by_div",
                          empty_text="Нет прошедших игр.")


@router.callback_query(F.data.startswith("future_team_div_"))
async def select_team_for_future(c: CallbackQuery):
    div_id = int(c.data.split('_')[-1])
    teams = await db.get_teams_by_division(div_id)
    kb = InlineKeyboardBuilder()
    for t in teams:
        kb.button(text=t['name'], callback_data=f"future_team_{t['id']}")
    kb.adjust(1)
    kb.button(text="⬅️ Назад", callback_data="future_by_team")
    await safe_edit(c.message, "Выберите команду:", kb.as_markup())


@router.callback_query(F.data.startswith("future_team_"))
async def show_future_by_team(c: CallbackQuery):
    team_id = int(c.data.split('_')[-1])
    matches = await db.get_upcoming_matches_by_team(team_id)
    team = await db.get_team(team_id)
    back = f"future_team_div_{team['division_id']}" if team else "future_by_team"
    await send_match_list(c, "📅 <b>Предстоящие игры команды:</b>\n\n",
                          [future_card(m) for m in matches], back,
                          empty_text="Нет предстоящих игр.")


@router.callback_query(F.data.startswith("past_team_div_"))
async def select_team_for_past(c: CallbackQuery):
    div_id = int(c.data.split('_')[-1])
    teams = await db.get_teams_by_division(div_id)
    kb = InlineKeyboardBuilder()
    for t in teams:
        kb.button(text=t['name'], callback_data=f"past_team_{t['id']}")
    kb.adjust(1)
    kb.button(text="⬅️ Назад", callback_data="past_by_team")
    await safe_edit(c.message, "Выберите команду:", kb.as_markup())


@router.callback_query(F.data.startswith("past_team_"))
async def show_past_by_team(c: CallbackQuery):
    team_id = int(c.data.split('_')[-1])
    matches = await db.get_past_matches_by_team(team_id)
    team = await db.get_team(team_id)
    back = f"past_team_div_{team['division_id']}" if team else "past_by_team"
    await send_match_list(c, "🏁 <b>Прошедшие игры команды:</b>\n\n",
                          [past_card(m) for m in matches], back,
                          empty_text="Нет прошедших игр.")


@router.callback_query(F.data.startswith("toggle_div_"))
async def toggle_div_sub(c: CallbackQuery):
    div_id = int(c.data.split('_')[-1])
    is_subbed = await db.toggle_subscription(c.from_user.id, division_id=div_id)
    divs = await db.get_all_divisions()
    div_name = next((d['name'] for d in divs if d['id'] == div_id), "этот дивизион")
    await c.answer(f"{'✅ Подписка на ' + div_name if is_subbed else '❌ Отписка от ' + div_name}", show_alert=True)


@router.callback_query(F.data.startswith("toggle_team_div_"))
async def select_team_for_sub(c: CallbackQuery):
    div_id = int(c.data.split('_')[-1])
    teams = await db.get_teams_by_division(div_id)
    kb = InlineKeyboardBuilder()
    for t in teams:
        kb.button(text=t['name'], callback_data=f"toggle_team_{t['id']}")
    kb.adjust(1)
    kb.button(text="⬅️ Назад", callback_data="subs_team")
    await safe_edit(c.message, "Выберите команду для подписки:", kb.as_markup())


@router.callback_query(F.data.startswith("toggle_team_"))
async def toggle_team_sub(c: CallbackQuery):
    team_id = int(c.data.split('_')[-1])
    is_subbed = await db.toggle_subscription(c.from_user.id, team_id=team_id)
    await c.answer(f"{'✅ Подписка оформлена' if is_subbed else '❌ Подписка отменена'}", show_alert=True)


async def render_subs_list(c: CallbackQuery):
    subs = await db.get_user_subscriptions(c.from_user.id)
    kb = InlineKeyboardBuilder()
    if not subs:
        text = "У вас пока нет активных подписок."
    else:
        text = "📋 <b>Ваши подписки:</b>\n<i>Нажмите, чтобы отписаться</i>\n\n"
        for s in subs:
            if s['div_name']:
                text += f"🏆 Дивизион: <b>{esc(s['div_name'])}</b>\n"
                kb.button(text=f"❌ {s['div_name']}", callback_data=f"unsub_div_{s['div_id']}")
            if s['team_name']:
                text += f"🏒 Команда: <b>{esc(s['team_name'])}</b>\n"
                kb.button(text=f"❌ {s['team_name']}", callback_data=f"unsub_team_{s['team_id']}")
        kb.adjust(1)
    kb.button(text="⬅️ Назад", callback_data="menu_subs")
    await safe_edit(c.message, text, kb.as_markup())


@router.callback_query(F.data == "subs_list")
async def show_subs_list(c: CallbackQuery):
    await render_subs_list(c)


@router.callback_query(F.data.startswith("unsub_div_"))
async def unsub_div(c: CallbackQuery):
    div_id = int(c.data.split('_')[-1])
    await db.toggle_subscription(c.from_user.id, division_id=div_id)
    await c.answer("❌ Отписка оформлена")
    await render_subs_list(c)


@router.callback_query(F.data.startswith("unsub_team_"))
async def unsub_team(c: CallbackQuery):
    team_id = int(c.data.split('_')[-1])
    await db.toggle_subscription(c.from_user.id, team_id=team_id)
    await c.answer("❌ Отписка оформлена")
    await render_subs_list(c)


async def main():
    await db.init_db()
    await update_data(notify_users=False)  # Первичное наполнение БД без спама

    # Расписание обновлений: раз в час, в начале часа (Челябинск = Asia/Yekaterinburg)
    scheduler = AsyncIOScheduler(timezone="Asia/Yekaterinburg")
    scheduler.add_job(update_data, 'cron', minute=0, args=(True,))
    scheduler.start()

    dp.include_router(router)
    dp.update.outer_middleware(account_middleware)
    await bot.delete_webhook(drop_pending_updates=True)
    await dp.start_polling(bot)


def run():
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        logging.info("Бот остановлен")


if __name__ == "__main__":
    run()