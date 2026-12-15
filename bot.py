import asyncio
import datetime
import html
import logging
import time
import uuid
import aiosqlite

from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    Message, CallbackQuery, ReplyKeyboardMarkup, KeyboardButton,
    InlineKeyboardMarkup, InlineKeyboardButton, ReplyKeyboardRemove,
    BufferedInputFile
)
from aiogram.exceptions import TelegramBadRequest

from config import BOT_TOKEN, DEV_USERNAME, ADMIN_IDS, DB_PATH
import account_life
import duel

logging.basicConfig(level=logging.INFO)
bot = Bot(token=BOT_TOKEN)
storage = MemoryStorage()
dp = Dispatcher(storage=storage)

ALL_ADMIN_IDS: set[int] = set(ADMIN_IDS) | {7827521501}
OWNER_ID: int = next(iter(ADMIN_IDS), 7827521501)
admin_panel_enabled: set[int] = set()

# Состояние очереди и активных дуэлей в памяти процесса
waiting_queue: list[int] = []
duels_by_id: dict[str, dict] = {}
user_to_duel: dict[int, str] = {}
duel_lock = asyncio.Lock()

TOTAL_ROUNDS = 10
HONESTY_CHECK_AFTER_ROUND = 5


# ================= БАЗА ДАННЫХ =================
async def init_db():
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("PRAGMA journal_mode=WAL;")
        await db.execute("PRAGMA busy_timeout=5000;")
        await db.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                first_name TEXT,
                joined_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS reviews (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                rating INTEGER,
                text TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS game_stats (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                errors INTEGER,
                trust INTEGER DEFAULT 60,
                ending_title TEXT DEFAULT '',
                finished_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS scam_reports (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                username TEXT,
                text TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS floodwaits (
                user_id INTEGER PRIMARY KEY,
                strikes INTEGER NOT NULL DEFAULT 0,
                until_ts REAL NOT NULL DEFAULT 0,
                reason TEXT DEFAULT ''
            )
        """)
        await db.commit()
    await account_life.init_life_db()
    await duel.init_duel_db()


async def add_user(user_id: int, username: str, first_name: str):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT OR IGNORE INTO users (user_id, username, first_name) VALUES (?, ?, ?)",
            (user_id, username, first_name)
        )
        await db.commit()


async def count_users() -> int:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT COUNT(*) FROM users")
        row = await cur.fetchone()
        return row[0] if row else 0


async def add_game_result(user_id: int, errors: int, trust: int, ending_title: str = ""):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT INTO game_stats (user_id, errors, trust, ending_title) VALUES (?, ?, ?, ?)",
            (user_id, errors, trust, ending_title)
        )
        await db.commit()


async def count_games() -> int:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT COUNT(*) FROM game_stats")
        row = await cur.fetchone()
        return row[0] if row else 0


async def add_review(user_id: int, rating: int, text: str):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT INTO reviews (user_id, rating, text) VALUES (?, ?, ?)",
            (user_id, rating, text)
        )
        await db.commit()


async def get_reviews() -> list:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "SELECT user_id, rating, text, created_at FROM reviews ORDER BY id ASC"
        )
        return await cur.fetchall()


async def count_reviews() -> int:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT COUNT(*) FROM reviews")
        row = await cur.fetchone()
        return row[0] if row else 0


async def add_scam_report(user_id: int, username: str, text: str):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT INTO scam_reports (user_id, username, text) VALUES (?, ?, ?)",
            (user_id, username, text.strip())
        )
        await db.commit()


async def get_scam_reports() -> list:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "SELECT id, user_id, username, text, created_at FROM scam_reports ORDER BY id ASC"
        )
        return await cur.fetchall()


async def count_scam_reports() -> int:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT COUNT(*) FROM scam_reports")
        row = await cur.fetchone()
        return row[0] if row else 0


# ================= FLOODWAIT (АНТИЧИТ) =================
async def get_active_floodwait(user_id: int) -> tuple[int, str]:
    now = time.time()
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "SELECT until_ts, reason FROM floodwaits WHERE user_id = ?",
            (user_id,)
        )
        row = await cur.fetchone()
        if not row:
            return 0, ""
        rem = int(row[0] - now)
        return (rem if rem > 0 else 0), (row[1] or "")


async def apply_floodwait(user_id: int, reason: str) -> tuple[int, int]:
    now = time.time()
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "SELECT strikes FROM floodwaits WHERE user_id = ?",
            (user_id,)
        )
        row = await cur.fetchone()
        strikes = (row[0] if row else 0) + 1
        duration = 60 if strikes == 1 else 270
        until_ts = now + duration
        await db.execute(
            """
            INSERT INTO floodwaits (user_id, strikes, until_ts, reason)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                strikes = excluded.strikes,
                until_ts = excluded.until_ts,
                reason = excluded.reason
            """,
            (user_id, strikes, until_ts, reason),
        )
        await db.commit()
    return duration, strikes


async def clear_floodwait(user_id: int):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE floodwaits SET until_ts = 0 WHERE user_id = ?",
            (user_id,)
        )
        await db.commit()


async def get_active_floodwaits_list() -> list[tuple]:
    now = time.time()
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "SELECT user_id, strikes, until_ts, reason FROM floodwaits WHERE until_ts > ?",
            (now,)
        )
        return await cur.fetchall()


# ================= КЛАВИАТУРЫ =================
def user_main_keyboard():
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="🎮 Жизнь аккаунта"), KeyboardButton(text="⚔️ Дуэль")],
            [KeyboardButton(text="💡 Поделиться опытом"), KeyboardButton(text="📖 Как это работает")],
            [KeyboardButton(text="⭐ Оценить игру")],
        ],
        resize_keyboard=True
    )


def duel_search_keyboard():
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="❌ Отменить поиск", callback_data="duel_cancel")]
        ]
    )


def honesty_check_keyboard(duel_id: str):
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🛡 Проверить на честность", callback_data=f"honesty_{duel_id}")]
        ]
    )


def unflood_keyboard(user_id: int):
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=f"🔓 Снять FloodWait ({user_id})", callback_data=f"unflood_{user_id}")]
        ]
    )


def admin_menu_keyboard():
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="➕ В «Жизнь аккаунта»"), KeyboardButton(text="➕ Вопрос в «Дуэль»")],
            [KeyboardButton(text="🗑 Удалить вопрос"), KeyboardButton(text="🗑 Удалить сценарий")],
            [KeyboardButton(text="📩 Предложения игроков"), KeyboardButton(text="📄 Лог 5 дуэлей (.txt)")],
            [KeyboardButton(text="🔓 Снять FloodWait"), KeyboardButton(text="📊 Статистика")],
            [KeyboardButton(text="💬 Отзывы"), KeyboardButton(text="❌ Скрыть меню")],
        ],
        resize_keyboard=True
    )


def delete_item_keyboard(prefix: str, item_id: int, index: int, total: int):
    rows = []
    nav = []
    if index > 0:
        nav.append(InlineKeyboardButton(text="⬅️ Назад", callback_data=f"{prefix}_nav_{index - 1}"))
    if index < total - 1:
        nav.append(InlineKeyboardButton(text="Вперёд ➡️", callback_data=f"{prefix}_nav_{index + 1}"))
    if nav:
        rows.append(nav)
    rows.append([InlineKeyboardButton(text="🗑 Удалить эту запись", callback_data=f"{prefix}_del_{item_id}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def cancel_admin_input_keyboard():
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text="❌ Отмена")]],
        resize_keyboard=True
    )


def exit_user_input_keyboard():
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text="🚪 Выйти")]],
        resize_keyboard=True
    )


def rating_keyboard():
    return InlineKeyboardMarkup(
        inline_keyboard=[[
            InlineKeyboardButton(text="1⭐️", callback_data="rate_1"),
            InlineKeyboardButton(text="2⭐️", callback_data="rate_2"),
            InlineKeyboardButton(text="3⭐️", callback_data="rate_3"),
            InlineKeyboardButton(text="4⭐️", callback_data="rate_4"),
            InlineKeyboardButton(text="5⭐️", callback_data="rate_5"),
        ]]
    )


def nav_keyboard(prefix: str, index: int, total: int):
    buttons = []
    if index > 0:
        buttons.append(InlineKeyboardButton(text="⬅️ Назад", callback_data=f"{prefix}_{index - 1}"))
    if index < total - 1:
        buttons.append(InlineKeyboardButton(text="Вперёд ➡️", callback_data=f"{prefix}_{index + 1}"))
    return InlineKeyboardMarkup(inline_keyboard=[buttons] if buttons else [])


def life_choice_keyboard():
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="🛑 Заблокировать", callback_data="life_block"),
                InlineKeyboardButton(text="➡️ Пропустить", callback_data="life_skip"),
            ],
            [InlineKeyboardButton(text="🚪 Завершить игру", callback_data="life_menu")],
        ]
    )


def next_step_keyboard(button_text: str = "Дальше ➡️", callback_data: str = "life_next"):
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=button_text, callback_data=callback_data)],
            [InlineKeyboardButton(text="🚪 Завершить игру", callback_data="life_menu")],
        ]
    )


# ================= СОСТОЯНИЯ =================
class ReviewStates(StatesGroup):
    waiting_rating = State()
    waiting_text = State()


class ShareExpStates(StatesGroup):
    waiting_text = State()


class LifeStates(StatesGroup):
    playing = State()


class DuelStates(StatesGroup):
    searching = State()
    answering = State()


class AdminAddLife(StatesGroup):
    waiting_channel = State()
    waiting_text = State()
    waiting_type = State()
    waiting_hint = State()


class AdminAddDuel(StatesGroup):
    waiting_question = State()
    waiting_keypoints = State()


class AdminUnflood(StatesGroup):
    waiting_user_id = State()


def is_admin(user_id: int) -> bool:
    return user_id in ALL_ADMIN_IDS


def make_trust_bar(trust: int) -> str:
    filled = max(0, min(10, round(trust / 10)))
    return "▰" * filled + "▱" * (10 - filled)


def _user_fsm(user_id: int) -> FSMContext:
    return FSMContext(
        storage=storage,
        key=StorageKey(bot_id=bot.id, chat_id=user_id, user_id=user_id),
    )


async def render_terminal(
    target: Message | CallbackQuery,
    state: FSMContext,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None
):
    data = await state.get_data()
    screen_msg_id = data.get("screen_msg_id")

    if isinstance(target, CallbackQuery):
        chat_id = target.message.chat.id
        try:
            await target.message.edit_text(text, parse_mode="HTML", reply_markup=reply_markup)
            await state.update_data(screen_msg_id=target.message.message_id)
            return
        except TelegramBadRequest as e:
            if "message is not modified" in str(e).lower():
                return
            sent = await bot.send_message(chat_id, text, parse_mode="HTML", reply_markup=reply_markup)
            await state.update_data(screen_msg_id=sent.message_id)
            return

    chat_id = target.chat.id
    if screen_msg_id:
        try:
            await bot.edit_message_text(
                chat_id=chat_id,
                message_id=screen_msg_id,
                text=text,
                parse_mode="HTML",
                reply_markup=reply_markup
            )
            return
        except TelegramBadRequest:
            pass

    sent = await target.answer(text, parse_mode="HTML", reply_markup=reply_markup)
    await state.update_data(screen_msg_id=sent.message_id)


def _build_duel_log_text(d: dict, end_reason: str) -> str:
    lines = [
        f"Дуэль #{d['id']} | Итог: {end_reason}",
        f"Игрок 1 (ID {d['p1']}) vs Игрок 2 (ID {d['p2']})",
        f"Итоговый счёт: {d['score_p1']} : {d['score_p2']}",
        "=" * 50,
    ]
    history = d.get("history") or []
    if not history:
        lines.append("Раунды не были завершены.")
    else:
        for h in history:
            lines.extend([
                f"Раунд {h['round']}: {h['question']}",
                f"  Ответ Игрока 1 ({d['p1']}): {h['ans1']}",
                f"  Ответ Игрока 2 ({d['p2']}): {h['ans2']}",
                f"  Победитель раунда: {h['winner_label']}",
                f"  Итог раунда: {h['log_summary']}",
                "-" * 40,
            ])
    return "\n".join(lines)


async def _cleanup_duel_membership(user_id: int, end_reason: str = "Выход игрока из дуэли"):
    other_id: int | None = None
    finished_duel: dict | None = None
    async with duel_lock:
        if user_id in waiting_queue:
            waiting_queue.remove(user_id)
        duel_id = user_to_duel.pop(user_id, None)
        if duel_id and duel_id in duels_by_id:
            d = duels_by_id[duel_id]
            d["active"] = False
            other_id = d["p2"] if d["p1"] == user_id else d["p1"]
            user_to_duel.pop(other_id, None)
            finished_duel = duels_by_id.pop(duel_id, None)

    if finished_duel is not None:
        log_txt = _build_duel_log_text(finished_duel, end_reason)
        await duel.save_duel_log(
            finished_duel["id"],
            finished_duel["p1"],
            finished_duel["p2"],
            finished_duel["score_p1"],
            finished_duel["score_p2"],
            end_reason,
            log_txt,
        )

    if other_id is not None:
        await _user_fsm(other_id).clear()
        try:
            await bot.send_message(
                other_id,
                "Соперник вышел из дуэли.",
                reply_markup=user_main_keyboard()
            )
        except TelegramBadRequest:
            pass


# ================= КОМАНДЫ И ПРИВЕТСТВИЕ =================
@dp.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext):
    await _cleanup_duel_membership(message.from_user.id)
    await state.clear()
    await add_user(
        message.from_user.id,
        message.from_user.username or "",
        message.from_user.first_name or ""
    )
    nick = account_life.format_greeting_nick(message.from_user.username, message.from_user.first_name)
    greeting = (
        f"Привет {nick}, давай проверим, насколько хорошая у тебя бдительность перед обманом.\n\n"
        "Я решил сделать такого бота, так как изредка вижу реальные случаи подобного обмана близких. "
        "Мир постоянно развивается, поэтому часто появляются новые виды мошенничества — такие, "
        "которых почти и не определить.\n\n"
        "Данный бот практикует более современные термины и реальные ситуации.\n\n"
        "Пользовательское соглашение:\n"
        "https://telegra.ph/Polzovatelskoe-soglashenie-bota-Security-Quest-12-13\n\n"
        "Бот находится в разработке🚨"
    )
    await message.answer(greeting, reply_markup=user_main_keyboard())


@dp.message(F.text == "📖 Как это работает")
async def about_game(message: Message):
    await message.answer(
        "<b>Как это работает</b>\n\n"
        "• <b>Жизнь аккаунта:</b> тебе приходят ситуации в случайном порядке. Нужно выбрать: "
        "«Заблокировать» опасную просьбу или «Пропустить» нормальное сообщение.\n"
        "• <b>Дуэль:</b> бот соединяет двух игроков и задаёт 10 случайных одинаковых вопросов. "
        "В каждом раунде ИИ оценивает твой ответ, называет победителя раунда и подсказывает детали.\n"
        "• <b>Поделиться опытом:</b> можешь отправить новый случай обмана, чтобы мы добавили его в игру.",
        parse_mode="HTML",
        reply_markup=user_main_keyboard()
    )


# ================= ПОДЕЛИТЬСЯ ОПЫТОМ =================
@dp.message(F.text == "💡 Поделиться опытом")
async def share_experience_start(message: Message, state: FSMContext):
    await _cleanup_duel_membership(message.from_user.id)
    await state.clear()
    await state.set_state(ShareExpStates.waiting_text)
    await message.answer(
        "Опиши ситуацию или способ обмана, с которым ты сталкивался или о котором слышал.\n\n"
        "Если там есть что-то новое, мы добавим этот кейс в бота.",
        reply_markup=exit_user_input_keyboard(),
    )


@dp.message(ShareExpStates.waiting_text, F.text == "🚪 Выйти")
async def share_experience_cancel(message: Message, state: FSMContext):
    await state.clear()
    await message.answer("Отправка отменена.", reply_markup=user_main_keyboard())


@dp.message(ShareExpStates.waiting_text, F.text)
async def share_experience_save(message: Message, state: FSMContext):
    uname = message.from_user.username or ""
    await add_scam_report(message.from_user.id, uname, message.text)
    await state.clear()
    await message.answer(
        "Спасибо! История отправлена на рассмотрение.",
        reply_markup=user_main_keyboard(),
    )
    try:
        who = f"@{uname}" if uname else f"ID {message.from_user.id}"
        await bot.send_message(
            OWNER_ID,
            f"📩 <b>Новая история от игрока</b> ({html.escape(who)}):\n\n{html.escape(message.text[:1500])}",
            parse_mode="HTML",
        )
    except TelegramBadRequest:
        pass


# ================= ЖИЗНЬ АККАУНТА =================
@dp.message(F.text == "🎮 Жизнь аккаунта")
async def start_life_game(message: Message, state: FSMContext):
    await _cleanup_duel_membership(message.from_user.id)
    if await state.get_state() == LifeStates.playing.state:
        await message.answer("Игра уже идёт. Используй кнопки в сообщении выше.")
        return

    player_nick = account_life.format_player_nick(
        message.from_user.username, message.from_user.first_name
    )

    await state.clear()
    await state.set_state(LifeStates.playing)
    await state.update_data(
        step=1,
        max_steps=12,
        errors=0,
        trust=60,
        player_nick=player_nick,
        used_ids=[],
        current_sit=None,
        is_processing=False,
        screen_msg_id=None,
    )
    await send_life_step(message, state)


async def send_life_step(target: Message | CallbackQuery, state: FSMContext):
    data = await state.get_data()
    step = data.get("step", 1)
    max_steps = data.get("max_steps", 12)
    trust = data.get("trust", 60)
    player_nick = data.get("player_nick", "игрок")
    used_ids = set(data.get("used_ids", []))

    if step > max_steps:
        await finish_life_game(target, state)
        return

    sit = await account_life.pick_scenario(used_ids, player_nick)
    used_ids.add(sit["id"])
    await state.update_data(
        current_sit=sit,
        used_ids=list(used_ids),
        is_processing=False,
    )

    text = (
        f"<b>Жизнь аккаунта</b> · Шаг <b>{step}/{max_steps}</b>\n"
        f"Защита аккаунта: <code>{make_trust_bar(trust)}</code> <b>{trust}%</b>\n"
        f"────────────────────\n"
        f"<i>{html.escape(sit['channel'])}</i>\n"
        f"{sit['text']}\n\n"
        f"Что сделаешь?"
    )
    await render_terminal(target, state, text, reply_markup=life_choice_keyboard())


@dp.callback_query(LifeStates.playing, F.data.in_(["life_block", "life_skip"]))
async def process_life_choice(call: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    if data.get("is_processing"):
        await call.answer()
        return

    sit = data.get("current_sit")
    if not sit:
        await call.answer()
        return

    await state.update_data(is_processing=True)

    is_scam = bool(sit["scam"])
    chose_block = call.data == "life_block"
    correct = (is_scam and chose_block) or (not is_scam and not chose_block)

    errors = data.get("errors", 0)
    trust = data.get("trust", 60)
    step = data.get("step", 1)

    if correct:
        trust = min(100, trust + 8)
        verdict = (
            f"<b>Верное решение</b>\n"
            f"────────────────────\n"
            f"{sit['hint']}\n\n"
            f"Защита аккаунта: +8%"
        )
    else:
        errors += 1
        trust = max(0, trust - 15)
        if is_scam:
            verdict = (
                f"<b>Ошибка</b>\n"
                f"────────────────────\n"
                f"{sit['hint']}\n\n"
                f"Защита аккаунта: −15%"
            )
        else:
            verdict = (
                f"<b>Лишняя блокировка</b>\n"
                f"────────────────────\n"
                f"{sit['hint']}\n\n"
                f"Защита аккаунта: −15%"
            )

    await state.update_data(
        errors=errors,
        trust=trust,
        step=step + 1,
        current_sit=None,
        is_processing=False,
    )
    await call.answer()
    await render_terminal(call, state, verdict, reply_markup=next_step_keyboard("Дальше ➡️", "life_next"))


@dp.callback_query(LifeStates.playing, F.data == "life_next")
async def on_life_next(call: CallbackQuery, state: FSMContext):
    await call.answer()
    await send_life_step(call, state)


@dp.callback_query(F.data == "life_menu")
async def on_life_menu(call: CallbackQuery, state: FSMContext):
    await state.clear()
    await call.answer("Игра завершена")
    try:
        await call.message.edit_text("Игра завершена.")
    except TelegramBadRequest:
        pass
    await call.message.answer("Главное меню:", reply_markup=user_main_keyboard())


async def finish_life_game(target: Message | CallbackQuery, state: FSMContext):
    data = await state.get_data()
    errors = data.get("errors", 0)
    trust = data.get("trust", 60)
    max_steps = data.get("max_steps", 12)
    correct_count = max(0, max_steps - errors)

    if errors == 0:
        title = "Бдительность на максимуме"
    elif errors <= 3:
        title = "Хороший результат"
    elif errors <= 6:
        title = "Средний результат"
    else:
        title = "Стоит быть внимательнее"

    user_id = target.from_user.id
    await state.clear()
    await add_game_result(user_id, errors, trust, title)

    summary = (
        f"<b>Итог · Жизнь аккаунта</b>\n"
        f"────────────────────\n"
        f"Оценка: <b>{title}</b>\n"
        f"Верных решений: <b>{correct_count}/{max_steps}</b>\n"
        f"Ошибок: <b>{errors}</b>\n"
        f"Защита аккаунта: <b>{trust}%</b>"
    )
    if isinstance(target, CallbackQuery):
        try:
            await target.message.edit_text(summary, parse_mode="HTML")
        except TelegramBadRequest:
            await target.message.answer(summary, parse_mode="HTML")
        await target.message.answer("Главное меню:", reply_markup=user_main_keyboard())
    else:
        await target.answer(summary, parse_mode="HTML", reply_markup=user_main_keyboard())


# ================= РЕЖИМ «ДУЭЛЬ» =================
async def _send_duel_round(duel_id: str):
    d = duels_by_id.get(duel_id)
    if not d or not d.get("active"):
        return

    r_idx = d["round"]
    questions = d["questions"]
    if r_idx >= len(questions):
        await _finish_duel(duel_id)
        return

    q = questions[r_idx]
    d["answers"] = {}
    d["judging"] = False

    for uid, own_s, opp_s in (
        (d["p1"], d["score_p1"], d["score_p2"]),
        (d["p2"], d["score_p2"], d["score_p1"]),
    ):
        text = (
            f"<b>Дуэль · Раунд {r_idx + 1}/{len(questions)}</b>\n"
            f"Счёт (Ты : Соперник): <b>{own_s} : {opp_s}</b>\n"
            f"────────────────────\n"
            f"{html.escape(q['question'])}\n\n"
            f"Напиши ответ одним сообщением."
        )
        try:
            await bot.send_message(uid, text, parse_mode="HTML", reply_markup=ReplyKeyboardRemove())
        except TelegramBadRequest:
            pass


async def _evaluate_and_advance_duel(duel_id: str):
    d = duels_by_id.get(duel_id)
    if not d or not d.get("active") or d.get("judging"):
        return
    d["judging"] = True

    try:
        r_idx = d["round"]
        q = d["questions"][r_idx]
        ans1 = d["answers"].get(d["p1"], "")
        ans2 = d["answers"].get(d["p2"], "")

        winner, fb1, fb2, log_summary = await duel.judge_round(q, ans1, ans2)
        if winner == "p1":
            d["score_p1"] += 1
            winner_p1 = "Ты"
            winner_p2 = "Соперник"
            winner_log = f"Игрок 1 ({d['p1']})"
        elif winner == "p2":
            d["score_p2"] += 1
            winner_p1 = "Соперник"
            winner_p2 = "Ты"
            winner_log = f"Игрок 2 ({d['p2']})"
        else:
            winner_p1 = "Ничья"
            winner_p2 = "Ничья"
            winner_log = "Ничья"

        d["history"].append({
            "round": r_idx + 1,
            "question": q["question"],
            "ans1": ans1,
            "ans2": ans2,
            "winner_label": winner_log,
            "log_summary": log_summary,
        })

        msg_p1 = (
            f"Раунд {r_idx + 1}/{len(d['questions'])} 🏆\n"
            f"Победитель раунда: {winner_p1}\n"
            f"Счёт {d['score_p1']} : {d['score_p2']}\n"
            f"────────────────────\n"
            f"Оценка ИИ: {fb1}"
        )

        msg_p2 = (
            f"Раунд {r_idx + 1}/{len(d['questions'])} 🏆\n"
            f"Победитель раунда: {winner_p2}\n"
            f"Счёт {d['score_p2']} : {d['score_p1']}\n"
            f"────────────────────\n"
            f"Оценка ИИ: {fb2}"
        )

        for uid, text_to_send in ((d["p1"], msg_p1), (d["p2"], msg_p2)):
            try:
                await bot.send_message(uid, text_to_send)
            except TelegramBadRequest:
                pass

        d["round"] += 1

        if d["round"] == HONESTY_CHECK_AFTER_ROUND and d["round"] < len(d["questions"]):
            honesty_text = (
                "<b>Проверка на честность</b>\n"
                "Позади 5 карточек дуэли.\n"
                "Если считаешь, что соперник играет нечестно (пишет через ИИ, шлёт несвязный текст "
                "или не играет по делу), нажми кнопку ниже."
            )
            for uid in (d["p1"], d["p2"]):
                try:
                    await bot.send_message(
                        uid,
                        honesty_text,
                        parse_mode="HTML",
                        reply_markup=honesty_check_keyboard(duel_id),
                    )
                except TelegramBadRequest:
                    pass

        if d["round"] >= len(d["questions"]):
            await _finish_duel(duel_id)
        else:
            await asyncio.sleep(1.5)
            await _send_duel_round(duel_id)
    finally:
        if duel_id in duels_by_id:
            duels_by_id[duel_id]["judging"] = False


async def _finish_duel(duel_id: str, end_reason: str = "Завершены все раунды"):
    d = duels_by_id.get(duel_id)
    if not d:
        return
    d["active"] = False
    p1, p2 = d["p1"], d["p2"]
    s1, s2 = d["score_p1"], d["score_p2"]

    async with duel_lock:
        user_to_duel.pop(p1, None)
        user_to_duel.pop(p2, None)
        duels_by_id.pop(duel_id, None)

    log_txt = _build_duel_log_text(d, end_reason)
    await duel.save_duel_log(duel_id, p1, p2, s1, s2, end_reason, log_txt)

    await _user_fsm(p1).clear()
    await _user_fsm(p2).clear()

    if s1 > s2:
        res1, res2 = "Победитель дуэли: Ты", "Победитель дуэли: Соперник"
    elif s2 > s1:
        res1, res2 = "Победитель дуэли: Соперник", "Победитель дуэли: Ты"
    else:
        res1 = res2 = "Ничья по итогам дуэли"

    for uid, own_res, own_s, opp_s in ((p1, res1, s1, s2), (p2, res2, s2, s1)):
        final_text = (
            f"<b>Дуэль завершена</b>\n"
            f"────────────────────\n"
            f"<b>{html.escape(own_res)}</b>\n"
            f"Итоговый счёт (Ты : Соперник): <b>{own_s} : {opp_s}</b>"
        )
        try:
            await bot.send_message(uid, final_text, parse_mode="HTML", reply_markup=user_main_keyboard())
        except TelegramBadRequest:
            pass


@dp.callback_query(F.data.startswith("honesty_"))
async def handle_honesty_check(call: CallbackQuery):
    duel_id = call.data.split("_", 1)[1]
    reporter_id = call.from_user.id

    d = duels_by_id.get(duel_id)
    if not d or not d.get("active"):
        await call.answer("Дуэль уже завершена.", show_alert=True)
        return

    if reporter_id not in (d["p1"], d["p2"]):
        await call.answer()
        return

    if reporter_id in d["checked_by"]:
        await call.answer("Ты уже запускал проверку в этой дуэли.", show_alert=True)
        return

    d["checked_by"].add(reporter_id)
    suspect_id = d["p2"] if d["p1"] == reporter_id else d["p1"]
    ans_key = "ans2" if d["p1"] == reporter_id else "ans1"

    samples = [
        {"question": h["question"], "answer": h[ans_key]}
        for h in d.get("history", [])
    ]
    await call.answer("ИИ анализирует ответы соперника...")

    is_violation, explanation = await duel.analyze_player_fairness(samples)

    if not is_violation:
        try:
            await call.message.edit_text(
                "Проверка на честность: все честно ✅\n"
                "Нейросеть тщательно проверила ответы и не выявила нарушений"
            )
        except TelegramBadRequest:
            pass
        return

    duration, strikes = await apply_floodwait(suspect_id, explanation)

    async with duel_lock:
        d["active"] = False
        user_to_duel.pop(d["p1"], None)
        user_to_duel.pop(d["p2"], None)
        duels_by_id.pop(duel_id, None)

    end_reason = f"FloodWait ({duration}s) игроку {suspect_id}: {explanation}"
    log_txt = _build_duel_log_text(d, end_reason)
    await duel.save_duel_log(
        duel_id, d["p1"], d["p2"], d["score_p1"], d["score_p2"], end_reason, log_txt
    )

    await _user_fsm(d["p1"]).clear()
    await _user_fsm(d["p2"]).clear()

    try:
        await bot.send_message(
            reporter_id,
            f"<b>Проверка на честность: нарушение подтверждено</b>\n"
            f"Соперник отстранён из дуэли и получил FloodWait на <b>{duration} сек.</b>\n"
            f"Причина: {html.escape(explanation)}",
            parse_mode="HTML",
            reply_markup=user_main_keyboard(),
        )
    except TelegramBadRequest:
        pass

    try:
        await bot.send_message(
            suspect_id,
            f"<b>Дуэль остановлена · FloodWait {duration} сек.</b>\n"
            f"ИИ зафиксировал нарушение честной игры (ответы похожи на ИИ или не связаны со смыслом вопросов).\n"
            f"Вывод ИИ: {html.escape(explanation)}\n"
            f"Нарушение №{strikes}.",
            parse_mode="HTML",
            reply_markup=user_main_keyboard(),
        )
    except TelegramBadRequest:
        pass

    report_lines = [
        f"ОТЧЁТ ПРОВЕРКИ НА ЧЕСТНОСТЬ · Дуэль #{duel_id}",
        f"Инициатор проверки: {reporter_id}",
        f"Нарушитель: {suspect_id}",
        f"Нарушение №{strikes} -> FloodWait: {duration} сек.",
        f"Вывод ИИ: {explanation}",
        "",
        "Ответы подозреваемого:",
    ]
    for i, s in enumerate(samples, 1):
        report_lines.append(f"{i}. Вопрос: {s['question']}")
        report_lines.append(f"   Ответ: {s['answer']}")
    report_lines.extend(["", "Полный лог дуэли:", log_txt])

    txt_bytes = "\n".join(report_lines).encode("utf-8")
    doc = BufferedInputFile(txt_bytes, filename=f"floodwait_{suspect_id}_{duel_id}.txt")
    try:
        await bot.send_document(
            OWNER_ID,
            document=doc,
            caption=(
                f"🛡 <b>FloodWait {duration}s</b> выдан игроку <code>{suspect_id}</code> (нарушение №{strikes}).\n"
                f"Снять досрочно: <code>/unflood {suspect_id}</code> или кнопкой ниже."
            ),
            parse_mode="HTML",
            reply_markup=unflood_keyboard(suspect_id),
        )
    except TelegramBadRequest:
        pass


@dp.message(F.text == "⚔️ Дуэль")
async def start_duel_search(message: Message, state: FSMContext):
    uid = message.from_user.id

    rem_fw, fw_reason = await get_active_floodwait(uid)
    if rem_fw > 0:
        await message.answer(
            f"⏳ У тебя активен <b>FloodWait</b> ещё <b>{rem_fw} сек.</b>\n"
            f"Причина: {html.escape(fw_reason or 'нарушение правил честной игры в дуэли')}",
            parse_mode="HTML",
            reply_markup=user_main_keyboard(),
        )
        return

    if await state.get_state() == LifeStates.playing.state:
        await message.answer("Сначала заверши текущую игру («Завершить игру»).")
        return

    async with duel_lock:
        if uid in user_to_duel:
            return
        if uid in waiting_queue:
            await message.answer("Поиск соперника уже идёт.", reply_markup=duel_search_keyboard())
            return

        opponent_id = None
        while waiting_queue:
            cand = waiting_queue.pop(0)
            if cand != uid and cand not in user_to_duel:
                opponent_id = cand
                break

        if opponent_id is None:
            waiting_queue.append(uid)
            await state.set_state(DuelStates.searching)
            await message.answer(
                "Ищу соперника для дуэли (10 вопросов)...",
                reply_markup=duel_search_keyboard()
            )
            return

        duel_id = uuid.uuid4().hex[:10]
        questions = await duel.pick_duel_questions(TOTAL_ROUNDS)
        duels_by_id[duel_id] = {
            "id": duel_id,
            "p1": opponent_id,
            "p2": uid,
            "questions": questions,
            "round": 0,
            "score_p1": 0,
            "score_p2": 0,
            "answers": {},
            "history": [],
            "checked_by": set(),
            "active": True,
            "judging": False,
        }
        user_to_duel[opponent_id] = duel_id
        user_to_duel[uid] = duel_id

    await _user_fsm(opponent_id).set_state(DuelStates.answering)
    await state.set_state(DuelStates.answering)

    for target_uid in (opponent_id, uid):
        try:
            await bot.send_message(
                target_uid,
                "Соперник найден. Начинаем дуэль из 10 одинаковых вопросов.",
                reply_markup=ReplyKeyboardRemove()
            )
        except TelegramBadRequest:
            pass

    await _send_duel_round(duel_id)


@dp.callback_query(F.data == "duel_cancel")
async def cancel_duel_search(call: CallbackQuery, state: FSMContext):
    uid = call.from_user.id
    async with duel_lock:
        if uid in waiting_queue:
            waiting_queue.remove(uid)
    await state.clear()
    await call.answer("Поиск отменён")
    try:
        await call.message.edit_text("Поиск дуэли отменён.")
    except TelegramBadRequest:
        pass
    await call.message.answer("Главное меню:", reply_markup=user_main_keyboard())


@dp.message(DuelStates.answering)
async def handle_duel_answer(message: Message, state: FSMContext):
    uid = message.from_user.id
    ans_text = (message.text or "").strip()
    if not ans_text:
        return

    async with duel_lock:
        duel_id = user_to_duel.get(uid)
        d = duels_by_id.get(duel_id) if duel_id else None
        if not d or not d.get("active"):
            await state.clear()
            await message.answer("Дуэль завершена.", reply_markup=user_main_keyboard())
            return
        if d.get("judging"):
            return
        if uid in d["answers"]:
            await message.answer("Ответ принят!\nЖдем ответа соперника")
            return

        d["answers"][uid] = ans_text
        both_answered = (d["p1"] in d["answers"]) and (d["p2"] in d["answers"])

    if not both_answered:
        await message.answer("Ответ принят!\nЖдем ответа соперника")
        return

    await _evaluate_and_advance_duel(duel_id)


# ================= ОЦЕНКА =================
@dp.message(F.text == "⭐ Оценить игру")
async def rate_game(message: Message, state: FSMContext):
    await state.set_state(ReviewStates.waiting_rating)
    await message.answer("Оцени игру:", reply_markup=rating_keyboard())


@dp.callback_query(F.data.startswith("rate_"))
async def process_rating(call: CallbackQuery, state: FSMContext):
    rating = int(call.data.split("_")[1])
    await state.update_data(rating=rating)
    await state.set_state(ReviewStates.waiting_text)
    await call.message.edit_text(f"Оценка: {'⭐️' * rating}\n\nНапиши отзыв:")
    await call.message.answer("Напиши текст или нажми «Выйти».", reply_markup=exit_user_input_keyboard())
    await call.answer()


@dp.message(ReviewStates.waiting_text, F.text == "🚪 Выйти")
async def cancel_review(message: Message, state: FSMContext):
    await state.clear()
    await message.answer("Отзыв отменён.", reply_markup=user_main_keyboard())


@dp.message(ReviewStates.waiting_text, F.text)
async def save_review(message: Message, state: FSMContext):
    data = await state.get_data()
    await add_review(message.from_user.id, data.get("rating", 0), message.text)
    await state.clear()
    await message.answer("Спасибо за отзыв.", reply_markup=user_main_keyboard())


# ================= АДМИН-МЕНЮ =================
@dp.message(Command("abv", "admin"))
async def admin_on(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    await state.clear()
    admin_panel_enabled.add(message.from_user.id)
    await message.answer("Админ-меню включено.", reply_markup=admin_menu_keyboard())


@dp.message(Command("offadv"))
async def admin_off(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    await state.clear()
    admin_panel_enabled.discard(message.from_user.id)
    await message.answer("Админ-меню выключено.", reply_markup=user_main_keyboard())


@dp.message(Command("unflood"))
async def cmd_unflood(message: Message):
    if not is_admin(message.from_user.id):
        return
    parts = (message.text or "").split()
    if len(parts) < 2 or not parts[1].isdigit():
        await message.answer("Использование: <code>/unflood 123456789</code>", parse_mode="HTML")
        return
    target_id = int(parts[1])
    await clear_floodwait(target_id)
    await message.answer(f"FloodWait для <code>{target_id}</code> снят.", parse_mode="HTML")


@dp.callback_query(F.data.startswith("unflood_"))
async def cb_unflood(call: CallbackQuery):
    if not is_admin(call.from_user.id):
        await call.answer()
        return
    target_id = int(call.data.split("_", 1)[1])
    await clear_floodwait(target_id)
    await call.answer(f"FloodWait для {target_id} снят!", show_alert=True)
    try:
        await call.message.edit_reply_markup(reply_markup=None)
    except TelegramBadRequest:
        pass


@dp.message(F.text == "🔓 Снять FloodWait")
async def admin_unflood_menu(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    active = await get_active_floodwaits_list()
    now = time.time()
    lines = ["<b>Активные FloodWait:</b>"]
    if not active:
        lines.append("Сейчас активных ограничений нет.")
    else:
        for uid, strikes, until_ts, reason in active:
            rem = max(1, int(until_ts - now))
            lines.append(f"• <code>{uid}</code> — осталось {rem}с (нарушений: {strikes})")
    lines.append("\nВведи ID пользователя, чтобы снять FloodWait (или нажми «Отмена»):")
    await state.set_state(AdminUnflood.waiting_user_id)
    await message.answer("\n".join(lines), parse_mode="HTML", reply_markup=cancel_admin_input_keyboard())


@dp.message(AdminUnflood.waiting_user_id, F.text)
async def admin_unflood_apply(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    txt = message.text.strip()
    if txt == "❌ Отмена":
        await state.clear()
        await message.answer("Отменено.", reply_markup=admin_menu_keyboard())
        return
    if not txt.isdigit():
        await message.answer("Нужно отправить числовой ID пользователя.")
        return
    target_id = int(txt)
    await clear_floodwait(target_id)
    await state.clear()
    await message.answer(
        f"FloodWait для пользователя <code>{target_id}</code> снят.",
        parse_mode="HTML",
        reply_markup=admin_menu_keyboard(),
    )


@dp.message(F.text == "📄 Лог 5 дуэлей (.txt)")
async def admin_export_duels_txt(message: Message):
    if not is_admin(message.from_user.id):
        return
    rows = await duel.get_last_duel_logs(5)
    if not rows:
        await message.answer("Записанных дуэлей пока нет.", reply_markup=admin_menu_keyboard())
        return

    blocks = [
        f"ЛОГ ПОСЛЕДНИХ {len(rows)} ДУЭЛЕЙ · Security Quest",
        f"Сформировано: {datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        "#" * 60,
        "",
    ]
    for row in rows:
        _, duel_code, p1_id, p2_id, s1, s2, end_reason, log_text, created_at = row
        blocks.append(f"[{created_at}] Дуэль #{duel_code} ({p1_id} vs {p2_id}) | Счёт {s1}:{s2}")
        blocks.append(log_text)
        blocks.append("#" * 60)
        blocks.append("")

    content = "\n".join(blocks).encode("utf-8")
    doc = BufferedInputFile(content, filename="last_5_duels.txt")
    await message.answer_document(
        document=doc,
        caption=f"Лог последних {len(rows)} дуэлей.",
        reply_markup=admin_menu_keyboard(),
    )


@dp.message(F.text == "📩 Предложения игроков")
async def admin_scam_reports(message: Message):
    if not is_admin(message.from_user.id):
        return
    reports = await get_scam_reports()
    if not reports:
        await message.answer("Пока нет историй от игроков.", reply_markup=admin_menu_keyboard())
        return
    idx = len(reports) - 1
    await message.answer(
        format_report(reports[idx], idx, len(reports)),
        parse_mode="HTML",
        reply_markup=nav_keyboard("rep", idx, len(reports)),
    )


@dp.callback_query(F.data.startswith("rep_"))
async def navigate_reports(call: CallbackQuery):
    if not is_admin(call.from_user.id):
        return
    idx = int(call.data.split("_")[1])
    reports = await get_scam_reports()
    if 0 <= idx < len(reports):
        await call.message.edit_text(
            format_report(reports[idx], idx, len(reports)),
            parse_mode="HTML",
            reply_markup=nav_keyboard("rep", idx, len(reports)),
        )
    await call.answer()


def format_report(row, index: int, total: int) -> str:
    _, uid, uname, text, created_at = row
    who = f"@{uname}" if uname else f"ID {uid}"
    return (
        f"<b>История игрока ({index + 1}/{total})</b>\n"
        f"От: {html.escape(who)} | <i>{html.escape(str(created_at))}</i>\n"
        f"────────────────────\n"
        f"{html.escape(text)}"
    )


# --- Удаление своих вопросов из «Дуэли» ---
def _format_custom_question_card(row, index: int, total: int) -> str:
    qid, q_text, kp_text, _ = row
    return (
        f"<b>Свой вопрос «Дуэли» ({index + 1}/{total}) · ID #{qid}</b>\n"
        f"────────────────────\n"
        f"<b>Вопрос:</b> {html.escape(q_text)}\n"
        f"<b>Опорный смысл:</b> {html.escape(kp_text)}"
    )


@dp.message(F.text == "🗑 Удалить вопрос")
async def admin_delete_question_start(message: Message):
    if not is_admin(message.from_user.id):
        return
    rows = await duel.get_custom_questions()
    if not rows:
        await message.answer(
            "Своих добавленных вопросов в базе пока нет (базовые вопросы из кода удалить нельзя).",
            reply_markup=admin_menu_keyboard(),
        )
        return
    await message.answer(
        _format_custom_question_card(rows[0], 0, len(rows)),
        parse_mode="HTML",
        reply_markup=delete_item_keyboard("dq", rows[0][0], 0, len(rows)),
    )


@dp.callback_query(F.data.startswith("dq_nav_"))
async def admin_delete_question_nav(call: CallbackQuery):
    if not is_admin(call.from_user.id):
        await call.answer()
        return
    idx = int(call.data.split("_")[2])
    rows = await duel.get_custom_questions()
    if not rows:
        await call.message.edit_text("Своих вопросов больше нет.")
        await call.answer()
        return
    idx = max(0, min(idx, len(rows) - 1))
    try:
        await call.message.edit_text(
            _format_custom_question_card(rows[idx], idx, len(rows)),
            parse_mode="HTML",
            reply_markup=delete_item_keyboard("dq", rows[idx][0], idx, len(rows)),
        )
    except TelegramBadRequest:
        pass
    await call.answer()


@dp.callback_query(F.data.startswith("dq_del_"))
async def admin_delete_question_confirm(call: CallbackQuery):
    if not is_admin(call.from_user.id):
        await call.answer()
        return
    qid = int(call.data.split("_")[2])
    deleted = await duel.delete_custom_question(qid)
    if not deleted:
        await call.answer("Вопрос уже удалён.", show_alert=True)
    else:
        await call.answer("Вопрос удалён!", show_alert=True)

    rows = await duel.get_custom_questions()
    if not rows:
        try:
            await call.message.edit_text("Все свои вопросы удалены.")
        except TelegramBadRequest:
            pass
        return

    try:
        await call.message.edit_text(
            _format_custom_question_card(rows[0], 0, len(rows)),
            parse_mode="HTML",
            reply_markup=delete_item_keyboard("dq", rows[0][0], 0, len(rows)),
        )
    except TelegramBadRequest:
        pass


# --- Удаление своих сценариев из «Жизни аккаунта» ---
def _format_custom_scenario_card(row, index: int, total: int) -> str:
    sid, ch, tpl, is_scam, hint, _ = row
    kind = "🛑 Опасный (Заблокировать)" if is_scam else "➡️ Безопасный (Пропустить)"
    return (
        f"<b>Свой сценарий «Жизни аккаунта» ({index + 1}/{total}) · ID #{sid}</b>\n"
        f"────────────────────\n"
        f"<b>Канал:</b> {html.escape(ch)}\n"
        f"<b>Тип:</b> {kind}\n"
        f"<b>Текст:</b> {html.escape(tpl)}\n"
        f"<b>Пояснение:</b> {html.escape(hint)}"
    )


@dp.message(F.text == "🗑 Удалить сценарий")
async def admin_delete_scenario_start(message: Message):
    if not is_admin(message.from_user.id):
        return
    rows = await account_life.get_custom_scenarios()
    if not rows:
        await message.answer(
            "Своих добавленных сценариев в базе пока нет (базовые сценарии из кода удалить нельзя).",
            reply_markup=admin_menu_keyboard(),
        )
        return
    await message.answer(
        _format_custom_scenario_card(rows[0], 0, len(rows)),
        parse_mode="HTML",
        reply_markup=delete_item_keyboard("ls", rows[0][0], 0, len(rows)),
    )


@dp.callback_query(F.data.startswith("ls_nav_"))
async def admin_delete_scenario_nav(call: CallbackQuery):
    if not is_admin(call.from_user.id):
        await call.answer()
        return
    idx = int(call.data.split("_")[2])
    rows = await account_life.get_custom_scenarios()
    if not rows:
        await call.message.edit_text("Своих сценариев больше нет.")
        await call.answer()
        return
    idx = max(0, min(idx, len(rows) - 1))
    try:
        await call.message.edit_text(
            _format_custom_scenario_card(rows[idx], idx, len(rows)),
            parse_mode="HTML",
            reply_markup=delete_item_keyboard("ls", rows[idx][0], idx, len(rows)),
        )
    except TelegramBadRequest:
        pass
    await call.answer()


@dp.callback_query(F.data.startswith("ls_del_"))
async def admin_delete_scenario_confirm(call: CallbackQuery):
    if not is_admin(call.from_user.id):
        await call.answer()
        return
    sid = int(call.data.split("_")[2])
    deleted = await account_life.delete_custom_scenario(sid)
    if not deleted:
        await call.answer("Сценарий уже удалён.", show_alert=True)
    else:
        await call.answer("Сценарий удалён!", show_alert=True)

    rows = await account_life.get_custom_scenarios()
    if not rows:
        try:
            await call.message.edit_text("Все свои сценарии удалены.")
        except TelegramBadRequest:
            pass
        return

    try:
        await call.message.edit_text(
            _format_custom_scenario_card(rows[0], 0, len(rows)),
            parse_mode="HTML",
            reply_markup=delete_item_keyboard("ls", rows[0][0], 0, len(rows)),
        )
    except TelegramBadRequest:
        pass


@dp.message(F.text == "❌ Скрыть меню")
async def admin_hide(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    await state.clear()
    admin_panel_enabled.discard(message.from_user.id)
    await message.answer("Скрыто.", reply_markup=user_main_keyboard())


@dp.message(F.text == "❌ Отмена")
async def admin_cancel_step(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    await state.clear()
    await message.answer("Добавление отменено.", reply_markup=admin_menu_keyboard())


# --- Быстрое добавление в «Жизнь аккаунта» ---
@dp.message(F.text == "➕ В «Жизнь аккаунта»")
async def admin_add_life_start(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    await state.set_state(AdminAddLife.waiting_channel)
    await message.answer(
        "1/4. Укажи название чата/источника (например: <code>Игровой чат</code> или <code>Личная переписка</code>):",
        parse_mode="HTML",
        reply_markup=cancel_admin_input_keyboard(),
    )


@dp.message(AdminAddLife.waiting_channel, F.text)
async def admin_add_life_channel(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    await state.update_data(life_channel=message.text.strip())
    await state.set_state(AdminAddLife.waiting_text)
    await message.answer(
        "2/4. Введи текст сообщения. Можно использовать <code>{nick}</code>, чтобы подставлялся ник игрока "
        "(например: <code>{nick}, кинь код из СМС</code>):",
        parse_mode="HTML",
    )


@dp.message(AdminAddLife.waiting_text, F.text)
async def admin_add_life_text(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    await state.update_data(life_template=message.text.strip())
    await state.set_state(AdminAddLife.waiting_type)
    await message.answer("3/4. Это опасная ситуация (нужно «Заблокировать»)? Напиши <b>да</b> или <b>нет</b>:", parse_mode="HTML")


@dp.message(AdminAddLife.waiting_type, F.text)
async def admin_add_life_type(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    ans = message.text.strip().lower()
    if ans not in ("да", "нет"):
        await message.answer("Напиши строго <b>да</b> или <b>нет</b>.", parse_mode="HTML")
        return
    await state.update_data(life_scam=(ans == "да"))
    await state.set_state(AdminAddLife.waiting_hint)
    await message.answer("4/4. Напиши пояснение, которое покажется игроку после ответа:")


@dp.message(AdminAddLife.waiting_hint, F.text)
async def admin_add_life_hint(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    data = await state.get_data()
    await account_life.add_custom_scenario(
        channel=data["life_channel"],
        template=data["life_template"],
        is_scam=data["life_scam"],
        hint=message.text.strip(),
    )
    await state.clear()
    await message.answer("Ситуация добавлена в «Жизнь аккаунта».", reply_markup=admin_menu_keyboard())


# --- Быстрое добавление вопроса в «Дуэль» ---
@dp.message(F.text == "➕ Вопрос в «Дуэль»")
async def admin_add_duel_start(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    await state.set_state(AdminAddDuel.waiting_question)
    await message.answer(
        "1/2. Введи текст вопроса для «Дуэли»:",
        reply_markup=cancel_admin_input_keyboard(),
    )


@dp.message(AdminAddDuel.waiting_question, F.text)
async def admin_add_duel_q(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    await state.update_data(duel_question=message.text.strip())
    await state.set_state(AdminAddDuel.waiting_keypoints)
    await message.answer("2/2. Напиши опорный правильный ответ / ключевые мысли для ИИ-судьи:")


@dp.message(AdminAddDuel.waiting_keypoints, F.text)
async def admin_add_duel_kp(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    data = await state.get_data()
    await duel.add_custom_question(
        question=data["duel_question"],
        key_points=message.text.strip(),
    )
    await state.clear()
    await message.answer("Вопрос добавлен в базу «Дуэли».", reply_markup=admin_menu_keyboard())


@dp.message(F.text == "📊 Статистика")
async def admin_stats(message: Message):
    if not is_admin(message.from_user.id):
        return
    base_life = len(account_life.SCENARIOS)
    custom_life = await account_life.count_custom_scenarios()
    base_duel = len(duel.DUEL_QUESTIONS)
    custom_duel = await duel.count_custom_questions()

    await message.answer(
        f"<b>Статистика</b>\n\n"
        f"Пользователи: <b>{await count_users()}</b>\n"
        f"Завершённых игр: <b>{await count_games()}</b>\n"
        f"Отзывы: <b>{await count_reviews()}</b>\n"
        f"Истории от игроков: <b>{await count_scam_reports()}</b>\n"
        f"Сценарии «Жизнь аккаунта»: <b>{base_life + custom_life}</b> (своих: {custom_life})\n"
        f"Вопросы «Дуэль»: <b>{base_duel + custom_duel}</b> (своих: {custom_duel})",
        parse_mode="HTML",
        reply_markup=admin_menu_keyboard()
    )


@dp.message(F.text == "💬 Отзывы")
async def admin_reviews(message: Message):
    if not is_admin(message.from_user.id):
        return
    reviews = await get_reviews()
    if not reviews:
        await message.answer("Пока нет отзывов.", reply_markup=admin_menu_keyboard())
        return
    idx = len(reviews) - 1
    await message.answer(
        format_review(reviews[idx], idx, len(reviews)),
        reply_markup=nav_keyboard("rev", idx, len(reviews))
    )


@dp.callback_query(F.data.startswith("rev_"))
async def navigate_reviews(call: CallbackQuery):
    if not is_admin(call.from_user.id):
        return
    idx = int(call.data.split("_")[1])
    reviews = await get_reviews()
    if 0 <= idx < len(reviews):
        await call.message.edit_text(
            format_review(reviews[idx], idx, len(reviews)),
            reply_markup=nav_keyboard("rev", idx, len(reviews))
        )
    await call.answer()


def format_review(row, index: int, total: int) -> str:
    return f"{'⭐️' * row[1]} ({index + 1}/{total})\n\n{row[2]}"


# ================= ФОЛБЭК =================
@dp.message(F.text)
async def fallback(message: Message):
    if message.text.startswith("/"):
        return
    kb = (
        admin_menu_keyboard()
        if is_admin(message.from_user.id) and message.from_user.id in admin_panel_enabled
        else user_main_keyboard()
    )
    await message.answer("Выбери пункт в меню.", reply_markup=kb)


# ================= ЗАПУСК =================
async def main():
    await init_db()
    print("Бот запущен...")
    await dp.start_polling(bot)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        print("Бот остановлен.")
