import asyncio
from collections import deque
from datetime import datetime, timezone, timedelta
import html
import logging
import os
import random
import re
import sqlite3
import time

import aiohttp
from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    CallbackQuery,
    ChatJoinRequest,
    ChatPermissions,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
)

# === НАСТРОЙКИ ===
BOT_TOKEN = (
    os.getenv("BOT_TOKEN")
    or os.getenv("TELEGRAM_BOT_TOKEN")
    or os.getenv("TOKEN")
)
if not BOT_TOKEN:
    raise RuntimeError("Не найден BOT_TOKEN! Проверь поле Bot Token в Bothost.")

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite").strip()

ADMIN_ID = 6617369146
MSK = timezone(timedelta(hours=3))

DEFAULT_KNOWLEDGE = (
    "Чат посвящён игре $LAVE$ (Slaves) в Telegram, комбо дня, фарму токенов $LAVE$ и GRAM, рабам и раздачам. "
    "Под новыми постами в канале работает отдельный бот-раздатчик, который разыгрывает $LAVE$ среди комментаторов. "
    "Правила чата: без рекламы, чужих ссылок, спама и оскорблений родных. Лёгкий юмор, мемы и угар приветствуются."
)

LUCKY_TITLES = [
    "Главный барон дня 👑",
    "Король комбо 🔥",
    "Элитный раб без оков ⛓️",
    "Магнит для дропов 🧲",
    "Охотник за GRAM 💎",
    "Легенда комментариев 💬",
    "Крипто-магнат чата 💰",
    "Хранитель казны $LAVE$ 🏦",
]

SPAM_BIO_WORDS = (
    "заработок", "крипт", "сигнал", "инвест", "18+", "слив", "казино",
    "ставки", "пиар", "арбитраж", "доход от", "работа на дому", "канал в био",
    "подписывайся", "только для взрослых", "p2p", "airdrop", "бесплатные деньги",
)

LINK_RE = re.compile(r"(https?://\S+|t\.me/\S+|telegram\.me/\S+|tg://\S+)", re.IGNORECASE)
BEGGAR_RE = re.compile(
    r"\b(дай|дайте|скинь|скиньте|подкинь|подкиньте|подари|подарите)\b.{0,25}\b(лав|лаве|lave)\b",
    re.IGNORECASE,
)
SEVERE_INSULT_RE = re.compile(
    r"("
    r"(мат[ьеру]|мам[куеы]|мамаш|батю|отц[ау]|сестр[уе]).{0,25}(еб|ёб|шлюх|сук|мраз|твар|сдох|умер|трах|шалав)"
    r"|(еб|ёб|шлюх|мраз|твар|сдох|трах|шалав).{0,25}(мат[ьеру]|мам[куеы]|мамаш|батю|отц[ау]|сестр[уе])"
    r"|\b(сын\s+шлюх|выбляд|уебищ|уёбищ|хуесос|пидорас)\w*"
    r")",
    re.IGNORECASE,
)

logging.basicConfig(level=logging.INFO)
bot = Bot(token=BOT_TOKEN)
dp = Dispatcher(storage=MemoryStorage())

BOT_ID = 0
BOT_USERNAME = ""

# Память чата, кэш привязанного канала, кулдауны и активные дуэли
chat_history: dict[int, deque] = {}
msg_since_ai: dict[int, int] = {}
last_ai_ts: dict[int, float] = {}
last_beggar_ts: dict[int, float] = {}
linked_chat_cache: dict[int, int | None] = {}
cooldowns: dict[tuple, float] = {}
pending_duels: dict[str, dict] = {}
duel_seq = 0

# === БАЗА ДАННЫХ ===
conn = sqlite3.connect("chat_guard.db")
cur = conn.cursor()
cur.execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT)")
cur.execute("""
CREATE TABLE IF NOT EXISTS warns (
    chat_id INTEGER,
    user_id INTEGER,
    count INTEGER DEFAULT 0,
    PRIMARY KEY (chat_id, user_id)
)
""")
cur.execute("""
CREATE TABLE IF NOT EXISTS activity (
    chat_id INTEGER,
    week_key TEXT,
    user_id INTEGER,
    username TEXT,
    full_name TEXT,
    msg_count INTEGER DEFAULT 0,
    PRIMARY KEY (chat_id, week_key, user_id)
)
""")
cur.execute("""
CREATE TABLE IF NOT EXISTS daily_lucky (
    chat_id INTEGER,
    day_key TEXT,
    user_id INTEGER,
    username TEXT,
    full_name TEXT,
    title TEXT,
    PRIMARY KEY (chat_id, day_key)
)
""")
cur.execute("""
CREATE TABLE IF NOT EXISTS game_stats (
    chat_id INTEGER,
    user_id INTEGER,
    username TEXT,
    full_name TEXT,
    points INTEGER DEFAULT 0,
    duel_wins INTEGER DEFAULT 0,
    duel_losses INTEGER DEFAULT 0,
    shaved_count INTEGER DEFAULT 0,
    lucky_wins INTEGER DEFAULT 0,
    PRIMARY KEY (chat_id, user_id)
)
""")
conn.commit()


def get_setting(key: str, default):
    cur.execute("SELECT value FROM settings WHERE key = ?", (key,))
    row = cur.fetchone()
    if not row:
        return default
    if isinstance(default, bool):
        return row[0] == "1"
    return type(default)(row[0])


def set_setting(key: str, value):
    val = "1" if value is True else ("0" if value is False else str(value))
    cur.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (key, val))
    conn.commit()


def current_week_key() -> str:
    now = datetime.now(MSK)
    iso = now.isocalendar()
    return f"{iso.year}-W{iso.week:02d}"


def current_day_key() -> str:
    return datetime.now(MSK).strftime("%Y-%m-%d")


def user_tag(uid: int, username: str, full_name: str) -> str:
    if username:
        return f"@{html.escape(username)}"
    return f'<a href="tg://user?id={uid}">{html.escape(full_name or "Участник")}</a>'


def update_game_stat(
    chat_id: int,
    user_id: int,
    username: str,
    full_name: str,
    points: int = 0,
    duel_wins: int = 0,
    duel_losses: int = 0,
    shaved_count: int = 0,
    lucky_wins: int = 0,
):
    init_pts = max(0, points)
    cur.execute(
        "INSERT INTO game_stats (chat_id, user_id, username, full_name, points, duel_wins, duel_losses, shaved_count, lucky_wins) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(chat_id, user_id) DO UPDATE SET "
        "username = excluded.username, "
        "full_name = excluded.full_name, "
        "points = MAX(0, game_stats.points + ?), "
        "duel_wins = game_stats.duel_wins + ?, "
        "duel_losses = game_stats.duel_losses + ?, "
        "shaved_count = game_stats.shaved_count + ?, "
        "lucky_wins = game_stats.lucky_wins + ?",
        (
            chat_id, user_id, username, full_name,
            init_pts, duel_wins, duel_losses, shaved_count, lucky_wins,
            points, duel_wins, duel_losses, shaved_count, lucky_wins,
        ),
    )
    conn.commit()


def check_cooldown(key: tuple, seconds: int) -> int:
    now = time.time()
    left = int(cooldowns.get(key, 0) - now)
    if left > 0:
        return left
    cooldowns[key] = now + seconds
    return 0


async def get_linked_chat_id(chat_id: int) -> int | None:
    if chat_id in linked_chat_cache:
        return linked_chat_cache[chat_id]
    try:
        info = await bot.get_chat(chat_id)
        linked_chat_cache[chat_id] = info.linked_chat_id
    except Exception:
        linked_chat_cache[chat_id] = None
    return linked_chat_cache[chat_id]


async def is_admin_sender_chat(message: Message) -> bool:
    if not message.sender_chat:
        return False
    if message.sender_chat.id == message.chat.id:
        return True
    linked_id = await get_linked_chat_id(message.chat.id)
    return bool(linked_id and message.sender_chat.id == linked_id)


async def is_chat_admin(chat_id: int, user_id: int) -> bool:
    if user_id == ADMIN_ID:
        return True
    try:
        member = await bot.get_chat_member(chat_id, user_id)
        return member.status in ("creator", "administrator")
    except Exception:
        return False


def parse_duration(token: str) -> tuple[int, str]:
    m = re.fullmatch(r"(\d+)\s*([мmчhдd]?)", token.lower())
    if not m:
        return 3600, "1 ч."
    num = max(1, int(m.group(1)))
    unit = m.group(2)
    if unit in ("д", "d"):
        return num * 86400, f"{num} д."
    if unit in ("ч", "h"):
        return num * 3600, f"{num} ч."
    return num * 60, f"{num} мин."


async def delete_later(msg: Message, delay: int = 10):
    await asyncio.sleep(delay)
    try:
        await msg.delete()
    except Exception:
        pass


async def try_fun_mute(chat_id: int, user_id: int, seconds: int = 120) -> bool:
    """Шуточный мут минимум на 120 сек (в Telegram <30 сек считается вечным)."""
    try:
        await bot.restrict_chat_member(
            chat_id,
            user_id,
            permissions=ChatPermissions(can_send_messages=False),
            until_date=int(time.time()) + max(60, seconds),
        )
        return True
    except Exception:
        return False


# === GEMINI API ===
async def ask_gemini(chat_id: int, trigger_text: str, sender_name: str, spontaneous: bool = False) -> str | None:
    if not GEMINI_API_KEY:
        return None

    knowledge = get_setting("knowledge", DEFAULT_KNOWLEDGE)
    history = list(chat_history.get(chat_id, []))
    history_block = "\n".join(history[-12:]) if history else f"{sender_name}: {trigger_text}"

    mode_rule = (
        "Ты сам решил коротко и ехидно вклиниться в текущий разговор чата (1 предложение, максимум 2), "
        "не здоровайся и не навязывайся, просто метко пошути или подколи в тему."
        if spontaneous
        else "Тебе напрямую написали или задали вопрос. Ответь коротко, живо и хлёстко (1-2 предложения)."
    )

    system_prompt = (
        "Тебя зовут Билдерсбрит. Ты — дерзкий, ехидный и харизматичный лысый вышибала-зам в Telegram-чате. "
        "Стиль общения: как главный тролль и душа компании — язви, саркастично подкалывай, используй живой пацанский сленг, "
        "любишь шутить про то, что «побреешь налысо» спамеров и попрошаек. "
        "Никаких длинных лекций, душниловки, списков и вежливых штампов вроде «Чем могу помочь?». "
        "БЕЗ реальной злобы и строго БЕЗ оскорблений родных. "
        "Если участник пишет на английском — отвечай на английском. "
        "Никогда не обещай сам перевести $LAVE$ или GRAM — отправлять токены может только админ или бот-раздатчик под постами.\n\n"
        f"База знаний чата:\n{knowledge}\n\n"
        f"Задача: {mode_rule}"
    )

    user_prompt = (
        f"Последние сообщения в чате:\n{history_block}\n\n"
        f"Последнее сообщение от {sender_name}: {trigger_text}\n"
        "Напиши только текст ответа в чат."
    )

    url = f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent"
    headers = {
        "Content-Type": "application/json",
        "x-goog-api-key": GEMINI_API_KEY,
    }
    payload = {
        "system_instruction": {"parts": [{"text": system_prompt}]},
        "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
    }

    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as session:
            async with session.post(url, headers=headers, json=payload) as resp:
                if resp.status != 200:
                    err = await resp.text()
                    logging.error(f"Gemini API error {resp.status}: {err[:300]}")
                    return None
                data = await resp.json()
                parts = data["candidates"][0]["content"]["parts"]
                text = "".join(p.get("text", "") for p in parts).strip()
                return text[:900] if text else None
    except Exception as e:
        logging.error(f"Gemini request failed: {e}")
        return None


# === КЛАВИАТУРЫ АДМИНА (В ЛИЧКЕ) ===
kb_admin = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text="Статус и настройки")],
        [KeyboardButton(text="Вкл/Выкл автоприём заявок"), KeyboardButton(text="Вкл/Выкл автомодерацию")],
        [KeyboardButton(text="Вкл/Выкл ИИ-собеседника"), KeyboardButton(text="Частота вклинивания ИИ")],
        [KeyboardButton(text="Обновить базу знаний ИИ")],
    ],
    resize_keyboard=True,
)


class AdminStates(StatesGroup):
    set_ai_every = State()
    set_knowledge = State()


@dp.message(Command("start"), F.chat.type == "private", F.from_user.id == ADMIN_ID)
@dp.message(F.text == "Статус и настройки", F.chat.type == "private", F.from_user.id == ADMIN_ID)
async def admin_status(message: Message, state: FSMContext):
    await state.clear()
    auto_join = "вкл ✅" if get_setting("auto_approve", True) else "выкл ❌"
    auto_mod = "вкл ✅" if get_setting("auto_mod", True) else "выкл ❌"
    ai_on = "вкл ✅" if get_setting("ai_enabled", True) else "выкл ❌"
    every = get_setting("random_reply_every", 25)
    key_ok = "подключён ✅" if GEMINI_API_KEY else "НЕ ЗАДАН ❌ (добавь GEMINI_API_KEY в Bothost)"

    await message.answer(
        f"🛡 <b>Панель управления — Билдерсбрит</b>\n\n"
        f"• Автоприём заявок: {auto_join}\n"
        f"• Автомодерация (ссылки/жесть): {auto_mod}\n"
        f"• ИИ-собеседник: {ai_on}\n"
        f"• Ключ Gemini API: {key_ok}\n"
        f"• Вклинивание ИИ: {'только по обращению' if every == 0 else f'раз в {every} сообщ.'}\n\n"
        f"<b>Модерация в чате</b> (ответом, с лички или от канала):\n"
        f"<code>!варн</code>, <code>!снятьварн</code>, <code>!мут 30м</code>, <code>!размут</code>, <code>!бан</code>\n\n"
        f"<b>Игры и движ в чате:</b>\n"
        f"<code>!игры</code>, <code>/top</code>, <code>/lucky</code>, <code>!дуэль</code>, <code>!рулетка</code>, "
        f"<code>!стата</code>, <code>!рейтинг</code>, <code>!инфа</code>, <code>!кто</code>, <code>!выбери</code>, "
        f"<code>!кубик</code>, <code>!казино</code>, <code>!дартс</code>, <code>!баскет</code>",
        reply_markup=kb_admin,
        parse_mode="HTML",
    )


@dp.message(F.text == "Вкл/Выкл автоприём заявок", F.chat.type == "private", F.from_user.id == ADMIN_ID)
async def toggle_join(message: Message, state: FSMContext):
    set_setting("auto_approve", not get_setting("auto_approve", True))
    await admin_status(message, state)


@dp.message(F.text == "Вкл/Выкл автомодерацию", F.chat.type == "private", F.from_user.id == ADMIN_ID)
async def toggle_mod(message: Message, state: FSMContext):
    set_setting("auto_mod", not get_setting("auto_mod", True))
    await admin_status(message, state)


@dp.message(F.text == "Вкл/Выкл ИИ-собеседника", F.chat.type == "private", F.from_user.id == ADMIN_ID)
async def toggle_ai(message: Message, state: FSMContext):
    set_setting("ai_enabled", not get_setting("ai_enabled", True))
    await admin_status(message, state)


@dp.message(F.text == "Частота вклинивания ИИ", F.chat.type == "private", F.from_user.id == ADMIN_ID)
async def ask_ai_every(message: Message, state: FSMContext):
    await state.set_state(AdminStates.set_ai_every)
    await message.answer(
        "Через сколько сообщений бот может сам вставить реплику в чате?\n"
        "Например: <code>25</code> (или <code>0</code>, чтобы отвечал только когда к нему обращаются).",
        parse_mode="HTML",
    )


@dp.message(AdminStates.set_ai_every, F.text, F.chat.type == "private", F.from_user.id == ADMIN_ID)
async def save_ai_every(message: Message, state: FSMContext):
    if not message.text.isdigit():
        return await message.answer("Введи число, например 25 или 0.")
    set_setting("random_reply_every", int(message.text))
    await state.clear()
    await admin_status(message, state)


@dp.message(F.text == "Обновить базу знаний ИИ", F.chat.type == "private", F.from_user.id == ADMIN_ID)
async def ask_knowledge(message: Message, state: FSMContext):
    cur_kb = get_setting("knowledge", DEFAULT_KNOWLEDGE)
    await state.set_state(AdminStates.set_knowledge)
    await message.answer(
        f"Текущая база знаний:\n<i>{html.escape(cur_kb)}</i>\n\n"
        "Отправь новый текст (правила, инфа про $LAVE$, фишки твоего чата — всё, что бот должен знать):",
        parse_mode="HTML",
    )


@dp.message(AdminStates.set_knowledge, F.text, F.chat.type == "private", F.from_user.id == ADMIN_ID)
async def save_knowledge(message: Message, state: FSMContext):
    set_setting("knowledge", message.text.strip())
    await state.clear()
    await message.answer("База знаний обновлена ✅", reply_markup=kb_admin)


# === МОДУЛЬ 1: УМНЫЙ АВТОПРИЁМ ЗАЯВОК ===
@dp.chat_join_request()
async def on_join_request(event: ChatJoinRequest):
    user = event.from_user
    chat = event.chat

    bio = ""
    has_photo = True
    try:
        full_user = await bot.get_chat(user.id)
        bio = getattr(full_user, "bio", "") or ""
    except Exception:
        pass
    try:
        photos = await bot.get_user_profile_photos(user.id, limit=1)
        has_photo = photos.total_count > 0
    except Exception:
        pass

    profile_text = f"{user.full_name} {user.username or ''} {bio}".lower()
    reasons = []

    if user.is_bot:
        reasons.append("аккаунт-бот")
    if LINK_RE.search(profile_text):
        reasons.append("ссылка в имени/био")
    found_spam = [w for w in SPAM_BIO_WORDS if w in profile_text]
    if found_spam:
        reasons.append(f"спам-слова ({', '.join(found_spam[:2])})")
    if not has_photo and not user.username:
        reasons.append("нет аватарки и @username")

    auto_approve = get_setting("auto_approve", True)

    if len(reasons) >= 2 or user.is_bot:
        try:
            await event.decline()
        except Exception as e:
            logging.error(f"Decline error: {e}")
        await bot.send_message(
            ADMIN_ID,
            f"🚫 <b>Заявка отклонена автоматически</b>\n"
            f"Чат: {html.escape(chat.title or str(chat.id))}\n"
            f"Юзер: {user_tag(user.id, user.username or '', user.full_name)} (<code>{user.id}</code>)\n"
            f"Био: <i>{html.escape(bio or 'пусто')}</i>\n"
            f"Причины: {', '.join(reasons)}",
            parse_mode="HTML",
        )
        return

    if not reasons and auto_approve:
        try:
            await event.approve()
            await bot.send_message(
                ADMIN_ID,
                f"✅ Автопринят в «{html.escape(chat.title or '')}»: "
                f"{user_tag(user.id, user.username or '', user.full_name)}",
                parse_mode="HTML",
            )
        except Exception as e:
            logging.error(f"Approve error: {e}")
        return

    kb = InlineKeyboardMarkup(
        inline_keyboard=[[
            InlineKeyboardButton(text="✅ Принять", callback_data=f"jr:ok:{chat.id}:{user.id}"),
            InlineKeyboardButton(text="❌ Отклонить", callback_data=f"jr:no:{chat.id}:{user.id}"),
        ]]
    )
    reason_str = ", ".join(reasons) if reasons else "ручная проверка (автоприём выкл)"
    await bot.send_message(
        ADMIN_ID,
        f"🧐 <b>Заявка требует проверки</b>\n"
        f"Чат: {html.escape(chat.title or str(chat.id))}\n"
        f"Юзер: {user_tag(user.id, user.username or '', user.full_name)} (<code>{user.id}</code>)\n"
        f"Аватарка: {'есть' if has_photo else 'нет'}\n"
        f"Био: <i>{html.escape(bio or 'пусто')}</i>\n"
        f"Замечание: {html.escape(reason_str)}",
        reply_markup=kb,
        parse_mode="HTML",
    )


@dp.callback_query(F.data.startswith("jr:"), F.from_user.id == ADMIN_ID)
async def on_join_decision(cb: CallbackQuery):
    _, action, chat_id_s, user_id_s = cb.data.split(":")
    chat_id, user_id = int(chat_id_s), int(user_id_s)
    try:
        if action == "ok":
            await bot.approve_chat_join_request(chat_id, user_id)
            status = "✅ Принято"
        else:
            await bot.decline_chat_join_request(chat_id, user_id)
            status = "❌ Отклонено"
    except Exception as e:
        status = f"⚠️ Не удалось ({e})"

    await cb.message.edit_text(cb.message.html_text + f"\n\n<b>Решение:</b> {status}", parse_mode="HTML")
    await cb.answer()


# === МОДУЛЬ 2: КОМАНДЫ МОДЕРАЦИИ (С ЛИЧКИ ИЛИ ОТ КАНАЛА) ===
async def add_warn_and_check(chat_id: int, target_id: int, target_username: str, target_name: str, reason: str, reply_msg: Message):
    cur.execute(
        "INSERT INTO warns (chat_id, user_id, count) VALUES (?, ?, 1) "
        "ON CONFLICT(chat_id, user_id) DO UPDATE SET count = count + 1",
        (chat_id, target_id),
    )
    conn.commit()
    cur.execute("SELECT count FROM warns WHERE chat_id = ? AND user_id = ?", (chat_id, target_id))
    count = cur.fetchone()[0]
    tag = user_tag(target_id, target_username, target_name)

    if count >= 3:
        cur.execute("UPDATE warns SET count = 0 WHERE chat_id = ? AND user_id = ?", (chat_id, target_id))
        conn.commit()
        try:
            await bot.restrict_chat_member(
                chat_id,
                target_id,
                permissions=ChatPermissions(can_send_messages=False),
                until_date=int(time.time()) + 86400,
            )
            await reply_msg.answer(
                f"🔇 {tag} получил 3/3 варна и отдыхает в муте на <b>24 часа</b>.\nПричина: {html.escape(reason)}",
                parse_mode="HTML",
            )
        except Exception as e:
            await reply_msg.answer(f"⚠️ 3/3 варна для {tag}, но не хватило прав на мут: {e}", parse_mode="HTML")
    else:
        await reply_msg.answer(
            f"⚠️ {tag} получает варн (<b>{count}/3</b>).\nПричина: {html.escape(reason)}",
            parse_mode="HTML",
        )


async def handle_mod_commands(message: Message, text: str, force_admin: bool = False) -> bool:
    low = text.strip().lower()
    if not low.startswith(("!варн", "!снятьварн", "!мут", "!размут", "!бан")):
        return False

    if not force_admin:
        if not message.from_user or not await is_chat_admin(message.chat.id, message.from_user.id):
            return True

    if not message.reply_to_message:
        notice = await message.reply("Используй эту команду ответом на сообщение нарушителя.")
        asyncio.create_task(delete_later(notice, 8))
        return True

    if message.reply_to_message.sender_chat or not message.reply_to_message.from_user:
        notice = await message.reply("На канал или анонимного админа эту команду применить нельзя.")
        asyncio.create_task(delete_later(notice, 8))
        return True

    target = message.reply_to_message.from_user
    if await is_chat_admin(message.chat.id, target.id):
        notice = await message.reply("Админа трогать нельзя.")
        asyncio.create_task(delete_later(notice, 8))
        return True

    parts = text.strip().split(maxsplit=2)
    cmd = parts[0].lower()
    tag = user_tag(target.id, target.username or "", target.full_name)

    if cmd == "!варн":
        reason = text.strip()[len(cmd):].strip() or "нарушение правил чата"
        await add_warn_and_check(message.chat.id, target.id, target.username or "", target.full_name, reason, message)

    elif cmd == "!снятьварн":
        cur.execute("DELETE FROM warns WHERE chat_id = ? AND user_id = ?", (message.chat.id, target.id))
        conn.commit()
        await message.reply(f"✅ Все варны с {tag} сняты.", parse_mode="HTML")

    elif cmd == "!мут":
        sec, label = parse_duration(parts[1]) if len(parts) >= 2 else (3600, "1 ч.")
        reason = parts[2] if len(parts) >= 3 else "нарушение правил"
        try:
            await bot.restrict_chat_member(
                message.chat.id,
                target.id,
                permissions=ChatPermissions(can_send_messages=False),
                until_date=int(time.time()) + max(60, sec),
            )
            await message.reply(
                f"🔇 {tag} в муте на <b>{label}</b>.\nПричина: {html.escape(reason)}",
                parse_mode="HTML",
            )
        except Exception as e:
            await message.reply(f"Не удалось выдать мут (проверь права бота): {e}")

    elif cmd == "!размут":
        try:
            await bot.restrict_chat_member(
                message.chat.id,
                target.id,
                permissions=ChatPermissions(
                    can_send_messages=True,
                    can_send_audios=True,
                    can_send_documents=True,
                    can_send_photos=True,
                    can_send_videos=True,
                    can_send_video_notes=True,
                    can_send_voice_notes=True,
                    can_send_polls=True,
                    can_send_other_messages=True,
                    can_add_web_page_previews=True,
                ),
            )
            await message.reply(f"🔊 {tag} снова может писать в чате.", parse_mode="HTML")
        except Exception as e:
            await message.reply(f"Не удалось размутить: {e}")

    elif cmd == "!бан":
        try:
            await bot.ban_chat_member(message.chat.id, target.id)
            await message.reply(f"🔨 {tag} сбрит из чата навсегда (бан).", parse_mode="HTML")
        except Exception as e:
            await message.reply(f"Не удалось забанить: {e}")

    return True


# === МОДУЛЬ 4: ИГРЫ, РЕЙТИНГИ И АКТИВ ===
@dp.message(Command("help"), F.chat.type.in_({"group", "supergroup"}))
@dp.message(F.text.func(lambda t: t and t.strip().lower() in ("!игры", "!помощь")), F.chat.type.in_({"group", "supergroup"}))
async def cmd_help(message: Message):
    await message.reply(
        "💈 <b>Команды Билдерсбрита:</b>\n\n"
        "• <code>!дуэль</code> или <code>!побрить</code> (ответом) — битва за +25 очков и мут на 2 мин\n"
        "• <code>!рулетка</code> — 1/6 словить мут на 2 мин, 5/6 забрать +15 очков\n"
        "• <code>!кубик</code> / <code>!казино</code> / <code>!дартс</code> / <code>!баскет</code> — мини-игры на очки\n"
        "• <code>!инфа текст</code> — точный прогноз в %\n"
        "• <code>!кто текст</code> — выбрать случайного участника чата\n"
        "• <code>!выбери А или Б</code> — решить сложный выбор\n"
        "• <code>/lucky</code> (<code>!рабдня</code>) — везунчик дня\n"
        "• <code>!стата</code> (<code>/stats</code>) — твоя статистика\n"
        "• <code>!рейтинг</code> — топ игроков по очкам\n"
        "• <code>/top</code> (<code>!топ</code>) — топ болтунов недели\n\n"
        "Позвать меня пообщаться: начни с <b>Билдерсбрит</b>, <b>Билдер</b>, <b>Бот</b> или <b>Зам</b>.",
        parse_mode="HTML",
    )


@dp.message(Command("top"), F.chat.type.in_({"group", "supergroup"}))
@dp.message(F.text.func(lambda t: t and t.strip().lower() in ("!топ", "топ чата")), F.chat.type.in_({"group", "supergroup"}))
async def cmd_top(message: Message):
    wk = current_week_key()
    cur.execute(
        "SELECT user_id, username, full_name, msg_count FROM activity "
        "WHERE chat_id = ? AND week_key = ? ORDER BY msg_count DESC LIMIT 10",
        (message.chat.id, wk),
    )
    rows = cur.fetchall()
    if not rows:
        return await message.reply("На этой неделе статистика ещё пустая — пишите в чат!")

    medals = ["🥇", "🥈", "🥉"]
    lines = ["🏆 <b>Топ активных за эту неделю:</b>\n"]
    for i, (uid, uname, fname, cnt) in enumerate(rows):
        prefix = medals[i] if i < 3 else f"{i + 1}."
        name = html.escape(fname or uname or "Участник")
        lines.append(f"{prefix} <b>{name}</b> — {cnt} сообщ.")
    await message.reply("\n".join(lines), parse_mode="HTML")


@dp.message(Command("lucky"), F.chat.type.in_({"group", "supergroup"}))
@dp.message(F.text.func(lambda t: t and t.strip().lower() in ("!рабдня", "!везунчик")), F.chat.type.in_({"group", "supergroup"}))
async def cmd_lucky(message: Message):
    day = current_day_key()
    cur.execute(
        "SELECT user_id, username, full_name, title FROM daily_lucky WHERE chat_id = ? AND day_key = ?",
        (message.chat.id, day),
    )
    existing = cur.fetchone()
    if existing:
        uid, uname, fname, title = existing
        return await message.reply(
            f"🎲 Везунчик дня уже выбран!\nСегодня это {user_tag(uid, uname, fname)} — <b>{html.escape(title)}</b>",
            parse_mode="HTML",
        )

    cur.execute(
        "SELECT DISTINCT user_id, username, full_name FROM activity WHERE chat_id = ? AND msg_count >= 1",
        (message.chat.id,),
    )
    pool = cur.fetchall()
    if not pool:
        return await message.reply("Пока мало участников в базе — пообщайтесь немного в чате и попробуйте снова!")

    uid, uname, fname = random.choice(pool)
    title = random.choice(LUCKY_TITLES)
    cur.execute(
        "INSERT OR IGNORE INTO daily_lucky (chat_id, day_key, user_id, username, full_name, title) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (message.chat.id, day, uid, uname, fname, title),
    )
    conn.commit()
    update_game_stat(message.chat.id, uid, uname, fname, points=20, lucky_wins=1)

    await message.reply(
        f"🎉 <b>Выбор дня завершён!</b>\n\n"
        f"Сегодняшний счастливчик — {user_tag(uid, uname, fname)}\n"
        f"Титул: <b>{html.escape(title)}</b> (+20 очков в рейтинг)",
        parse_mode="HTML",
    )


@dp.message(Command("stats"), F.chat.type.in_({"group", "supergroup"}))
@dp.message(F.text.func(lambda t: t and t.strip().lower() in ("!стата", "!профиль")), F.chat.type.in_({"group", "supergroup"}))
async def cmd_stats(message: Message):
    if message.sender_chat or not message.from_user:
        return
    target = (
        message.reply_to_message.from_user
        if message.reply_to_message and message.reply_to_message.from_user and not message.reply_to_message.from_user.is_bot
        else message.from_user
    )
    cur.execute(
        "SELECT points, duel_wins, duel_losses, shaved_count, lucky_wins FROM game_stats WHERE chat_id = ? AND user_id = ?",
        (message.chat.id, target.id),
    )
    row = cur.fetchone()
    pts, dw, dl, sh, lw = row if row else (0, 0, 0, 0, 0)
    tag = user_tag(target.id, target.username or "", target.full_name)
    await message.reply(
        f"📊 <b>Досье на {tag}:</b>\n"
        f"• Очки: <b>{pts}</b>\n"
        f"• Дуэли: <b>{dw}</b> побед / <b>{dl}</b> поражений\n"
        f"• Побрит налысо: <b>{sh}</b> раз\n"
        f"• Везунчик дня: <b>{lw}</b> раз",
        parse_mode="HTML",
    )


@dp.callback_query(F.data.startswith("duel:"))
async def on_duel_callback(cb: CallbackQuery):
    parts = cb.data.split(":")
    if len(parts) != 3:
        return await cb.answer()
    _, action, duel_id = parts
    duel = pending_duels.get(duel_id)

    if not duel or time.time() - duel["ts"] > 120:
        pending_duels.pop(duel_id, None)
        try:
            await cb.message.edit_text("⌛ Время вызова вышло — дуэль отменена.")
        except Exception:
            pass
        return await cb.answer("Вызов уже неактуален.", show_alert=True)

    uid = cb.from_user.id
    if action == "decline":
        if uid not in (duel["p1_id"], duel["p2_id"]):
            return await cb.answer("Не твоя дуэль, не лезь!", show_alert=True)
        pending_duels.pop(duel_id, None)
        who = user_tag(uid, cb.from_user.username or "", cb.from_user.full_name)
        await cb.message.edit_text(f"🏃 {who} дал заднюю и слился с дуэли.", parse_mode="HTML")
        return await cb.answer()

    if uid != duel["p2_id"]:
        return await cb.answer("Принять бой может только тот, кого вызвали!", show_alert=True)

    pending_duels.pop(duel_id, None)
    await cb.answer("Машинка заведена! 💈")

    p1 = (duel["p1_id"], duel["p1_user"], duel["p1_name"])
    p2 = (duel["p2_id"], duel["p2_user"], duel["p2_name"])
    winner, loser = (p1, p2) if random.random() < 0.5 else (p2, p1)

    update_game_stat(duel["chat_id"], winner[0], winner[1], winner[2], points=25, duel_wins=1)
    update_game_stat(duel["chat_id"], loser[0], loser[1], loser[2], points=-10, duel_losses=1, shaved_count=1)

    muted = await try_fun_mute(duel["chat_id"], loser[0], 120)
    w_tag = user_tag(*winner)
    l_tag = user_tag(*loser)
    mute_line = "🔇 Отправляется остывать в мут на <b>2 минуты</b>." if muted else "🛡 Админа машинка не замутила, но по факту он побрит!"

    await cb.message.edit_text(
        f"💈 <b>Дуэль окончена!</b>\n\n"
        f"🏆 {w_tag} красиво переиграл соперника (<b>+25 очков</b>).\n"
        f"✂️ {l_tag} побрит налысо (<b>-10 очков</b>).\n"
        f"{mute_line}",
        parse_mode="HTML",
    )


async def handle_game_commands(message: Message, text: str) -> bool:
    global duel_seq
    low = text.strip().lower()
    chat_id = message.chat.id
    user = message.from_user
    tag = user_tag(user.id, user.username or "", user.full_name)

    # 1. Топ игроков по очкам
    if low in ("!рейтинг", "!топигр", "!топ игр"):
        cur.execute(
            "SELECT user_id, username, full_name, points, shaved_count FROM game_stats "
            "WHERE chat_id = ? ORDER BY points DESC LIMIT 10",
            (chat_id,),
        )
        rows = cur.fetchall()
        if not rows:
            await message.reply("Рейтинг пока пустой — запустите <code>!дуэль</code>, <code>!рулетка</code> или <code>!казино</code>!", parse_mode="HTML")
            return True
        medals = ["🥇", "🥈", "🥉"]
        lines = ["🔥 <b>Рейтинг бойцов и везунчиков:</b>\n"]
        for i, (uid, uname, fname, pts, sh) in enumerate(rows):
            prefix = medals[i] if i < 3 else f"{i + 1}."
            name = html.escape(fname or uname or "Участник")
            lines.append(f"{prefix} <b>{name}</b> — {pts} очк. (побрит: {sh})")
        await message.reply("\n".join(lines), parse_mode="HTML")
        return True

    # 2. Дуэль «Побрить налысо»
    if low in ("!дуэль", "!побрить"):
        left = check_cooldown(("duel", chat_id, user.id), 30)
        if left:
            notice = await message.reply(f"Подожди {left} сек. перед следующей дуэлью.")
            asyncio.create_task(delete_later(notice, 5))
            return True
        if not message.reply_to_message or not message.reply_to_message.from_user or message.reply_to_message.sender_chat:
            notice = await message.reply("Отправь <code>!дуэль</code> ответом на сообщение соперника.", parse_mode="HTML")
            asyncio.create_task(delete_later(notice, 7))
            return True
        target = message.reply_to_message.from_user
        if target.is_bot or target.id == user.id:
            notice = await message.reply("С самим собой и ботами налысо не бреются.")
            asyncio.create_task(delete_later(notice, 6))
            return True

        duel_seq += 1
        did = f"{chat_id}_{duel_seq}"
        pending_duels[did] = {
            "chat_id": chat_id,
            "p1_id": user.id,
            "p1_user": user.username or "",
            "p1_name": user.full_name,
            "p2_id": target.id,
            "p2_user": target.username or "",
            "p2_name": target.full_name,
            "ts": time.time(),
        }
        kb = InlineKeyboardMarkup(
            inline_keyboard=[[
                InlineKeyboardButton(text="💈 Принять бой", callback_data=f"duel:accept:{did}"),
                InlineKeyboardButton(text="🏃 Слиться", callback_data=f"duel:decline:{did}"),
            ]]
        )
        t_tag = user_tag(target.id, target.username or "", target.full_name)
        await message.reply(
            f"⚔️ {tag} вызывает {t_tag} на дуэль «Побрить налысо»!\n"
            f"Ставка: <b>+25 очков</b> победителю и <b>мут на 2 мин</b> проигравшему.",
            reply_markup=kb,
            parse_mode="HTML",
        )
        return True

    # 3. Русская рулетка
    if low == "!рулетка":
        left = check_cooldown(("roulette", chat_id, user.id), 60)
        if left:
            notice = await message.reply(f"Барабан остывает — попробуй через {left} сек.")
            asyncio.create_task(delete_later(notice, 5))
            return True
        if random.randint(1, 6) == 1:
            update_game_stat(chat_id, user.id, user.username or "", user.full_name, shaved_count=1)
            muted = await try_fun_mute(chat_id, user.id, 120)
            tail = "Отдыхаешь в муте <b>2 минуты</b> 🔇" if muted else "Админская броня спасла от мута, но побрит ты знатно ✂️"
            await message.reply(f"💥 <b>БАХ!</b> {tag} не повезло — Билдерсбрит прошёлся машинкой.\n{tail}", parse_mode="HTML")
        else:
            update_game_stat(chat_id, user.id, user.username or "", user.full_name, points=15)
            await message.reply(f"🔫 <i>Щёлк...</i> Пустой патрон! {tag} выжил и забирает <b>+15 очков</b>.", parse_mode="HTML")
        return True

    # 4. !инфа <вопрос>
    if low.startswith("!инфа"):
        arg = text.strip()[5:].strip()
        if not arg:
            notice = await message.reply("Напиши вопрос, например: <code>!инфа я сегодня сорву куш</code>", parse_mode="HTML")
            asyncio.create_task(delete_later(notice, 6))
            return True
        left = check_cooldown(("fun", chat_id, user.id), 10)
        if left:
            notice = await message.reply(f"Не части, подожди {left} сек.")
            asyncio.create_task(delete_later(notice, 4))
            return True
        pct = random.randint(0, 100)
        if pct >= 85:
            comment = "Почти стопудово, можно ставить хату 🔥"
        elif pct >= 55:
            comment = "Шансы годные, но не расслабляйся."
        elif pct >= 25:
            comment = "Ну такое, фифти-фифти."
        else:
            comment = "Забудь вообще, тут без шансов 💀"
        await message.reply(f"📊 Вероятность «{html.escape(arg[:120])}» — <b>{pct}%</b>.\n{comment}", parse_mode="HTML")
        return True

    # 5. !кто <текст>
    if low.startswith("!кто"):
        arg = text.strip()[4:].strip()
        if not arg:
            notice = await message.reply("Напиши продолжение, например: <code>!кто сегодня главный магнат</code>", parse_mode="HTML")
            asyncio.create_task(delete_later(notice, 6))
            return True
        left = check_cooldown(("fun", chat_id, user.id), 10)
        if left:
            notice = await message.reply(f"Не части, подожди {left} сек.")
            asyncio.create_task(delete_later(notice, 4))
            return True
        cur.execute("SELECT DISTINCT user_id, username, full_name FROM activity WHERE chat_id = ?", (chat_id,))
        pool = cur.fetchall()
        chosen = random.choice(pool) if pool else (user.id, user.username or "", user.full_name)
        c_tag = user_tag(*chosen)
        await message.reply(f"👉 Я уверен, что {html.escape(arg[:120])} — это {c_tag}", parse_mode="HTML")
        return True

    # 6. !выбери <А> или <Б>
    if low.startswith("!выбери"):
        arg = text.strip()[7:].strip()
        options = [o.strip() for o in re.split(r"\s+или\s+|\s*/\s*|,\s*", arg, flags=re.IGNORECASE) if o.strip()]
        if len(options) < 2:
            notice = await message.reply("Напиши минимум 2 варианта: <code>!выбери копить или слить</code>", parse_mode="HTML")
            asyncio.create_task(delete_later(notice, 6))
            return True
        left = check_cooldown(("fun", chat_id, user.id), 10)
        if left:
            notice = await message.reply(f"Не части, подожди {left} сек.")
            asyncio.create_task(delete_later(notice, 4))
            return True
        pick = random.choice(options)
        await message.reply(f"🎯 Однозначно выбираю: <b>{html.escape(pick[:120])}</b>", parse_mode="HTML")
        return True

    # 7. Анимированные мини-игры Telegram (!кубик, !казино, !дартс, !баскет)
    dice_map = {
        "!кубик": "🎲",
        "!казино": "🎰",
        "!дартс": "🎯",
        "!баскет": "🏀",
    }
    if low in dice_map:
        left = check_cooldown(("dice", chat_id, user.id), 20)
        if left:
            notice = await message.reply(f"Подожди {left} сек. перед следующим броском.")
            asyncio.create_task(delete_later(notice, 4))
            return True
        emoji = dice_map[low]
        dice_msg = await message.reply_dice(emoji=emoji)
        val = dice_msg.dice.value
        await asyncio.sleep(3)

        pts = 0
        if emoji == "🎲":
            if val == 6:
                pts, res = 20, "Шестёрка! Красиво занёс <b>+20 очков</b> 🔥"
            elif val >= 4:
                pts, res = 5, f"Выпало {val} — скромные <b>+5 очков</b>."
            else:
                res = f"Выпало {val} — мимо кассы."
        elif emoji == "🎯":
            if val == 6:
                pts, res = 25, "Яблочко! Снайперский выстрел — <b>+25 очков</b> 🎯"
            elif val >= 4:
                pts, res = 5, "Неплохо, рядом с центром — <b>+5 очков</b>."
            else:
                res = "Мимо мишени, тренируйся."
        elif emoji == "🏀":
            if val in (4, 5):
                pts, res = 20, "Чётко в кольцо! Забирай <b>+20 очков</b> 🏀"
            else:
                res = "Отскочило от дужки, не повезло."
        else:  # 🎰 (1=BAR, 22=виноград, 43=лимон, 64=777)
            if val == 64:
                pts, res = 100, "ДЖЕКПОТ 777! Забираешь <b>+100 очков</b> 🤑"
            elif val in (1, 22, 43):
                pts, res = 40, "Три в ряд! Отличный занос — <b>+40 очков</b> 🎰"
            else:
                res = "Слот сожрал удачу. Повезёт в другой раз."

        if pts > 0:
            update_game_stat(chat_id, user.id, user.username or "", user.full_name, points=pts)
        await dice_msg.reply(f"{tag}: {res}", parse_mode="HTML")
        return True

    return False


# === ОСНОВНОЙ ОБРАБОТЧИК СООБЩЕНИЙ В ЧАТЕ ===
@dp.message(F.chat.type.in_({"group", "supergroup"}))
async def on_group_message(message: Message):
    # Игнорируем автопересылки постов канала
    if message.is_automatic_forward:
        return

    text = (message.text or message.caption or "").strip()
    chat_id = message.chat.id

    # Сообщения от имени канала или анонимного админа
    if message.sender_chat:
        if not await is_admin_sender_chat(message):
            return
        if text and await handle_mod_commands(message, text, force_admin=True):
            return
        # Даём админу от канала тоже звать Билдерсбрита на разговор
        if text and get_setting("ai_enabled", True) and GEMINI_API_KEY:
            low = text.lower()
            replied_to_bot = bool(
                message.reply_to_message
                and message.reply_to_message.from_user
                and message.reply_to_message.from_user.id == BOT_ID
            )
            mentioned = (
                (BOT_USERNAME and f"@{BOT_USERNAME.lower()}" in low)
                or bool(re.match(r"^(бот|ботик|зам|брит)\b", low))
                or bool(re.search(r"\b(билдерсбрит\w*|билдер\w*)\b", low))
            )
            if replied_to_bot or mentioned:
                sender_label = message.sender_chat.title or "Админ"
                if chat_id not in chat_history:
                    chat_history[chat_id] = deque(maxlen=12)
                chat_history[chat_id].append(f"{sender_label}: {text[:250]}")
                reply_text = await ask_gemini(chat_id, text, sender_label, spontaneous=False)
                if reply_text:
                    chat_history[chat_id].append(f"Билдерсбрит: {reply_text[:250]}")
                    await message.reply(reply_text)
        return

    if not message.from_user or message.from_user.is_bot:
        return

    user = message.from_user

    # 1. Ручные команды модерации
    if text and await handle_mod_commands(message, text):
        return

    user_is_admin = await is_chat_admin(chat_id, user.id)

    # 2. Автомодерация (только для не-админов)
    if get_setting("auto_mod", True) and not user_is_admin:
        is_foreign_fwd = bool(message.forward_from_chat and message.forward_from_chat.type == "channel")
        if (text and LINK_RE.search(text)) or is_foreign_fwd:
            try:
                await message.delete()
                notice = await message.answer(
                    f"🚫 {user_tag(user.id, user.username or '', user.full_name)}, ссылки и реклама каналов у нас запрещены.",
                    parse_mode="HTML",
                )
                asyncio.create_task(delete_later(notice, 10))
                return
            except Exception as e:
                logging.error(f"Delete link error: {e}")

        if text and SEVERE_INSULT_RE.search(text):
            try:
                await message.delete()
            except Exception:
                pass
            await add_warn_and_check(
                chat_id, user.id, user.username or "", user.full_name,
                "жёсткие оскорбления / переход на родных", message,
            )
            return

    # 3. Учёт активности недели
    cur.execute(
        "INSERT INTO activity (chat_id, week_key, user_id, username, full_name, msg_count) "
        "VALUES (?, ?, ?, ?, ?, 1) "
        "ON CONFLICT(chat_id, week_key, user_id) DO UPDATE SET "
        "username = excluded.username, full_name = excluded.full_name, msg_count = msg_count + 1",
        (chat_id, current_week_key(), user.id, user.username or "", user.full_name),
    )
    conn.commit()

    if not text:
        return

    # 4. Игры и развлекательные команды
    if text.startswith("!") and await handle_game_commands(message, text):
        return

    # 5. Юморная реакция на попрошаек $LAVE$
    if BEGGAR_RE.search(text) and (time.time() - last_beggar_ts.get(chat_id, 0) > 300):
        last_beggar_ts[chat_id] = time.time()
        await message.reply(
            "💸 $LAVE$ просто так с неба не падают — лови комбо и оставляй комменты под новыми постами канала, "
            "там регулярно идут авторозыгрыши!"
        )
        return

    # 6. Память чата + ИИ-собеседник
    if chat_id not in chat_history:
        chat_history[chat_id] = deque(maxlen=12)
    chat_history[chat_id].append(f"{user.full_name}: {text[:250]}")

    if not get_setting("ai_enabled", True) or not GEMINI_API_KEY:
        return

    now = time.time()
    if now - last_ai_ts.get(chat_id, 0) < 5:
        return

    low = text.lower()
    replied_to_bot = bool(
        message.reply_to_message
        and message.reply_to_message.from_user
        and message.reply_to_message.from_user.id == BOT_ID
    )
    mentioned = (
        (BOT_USERNAME and f"@{BOT_USERNAME.lower()}" in low)
        or bool(re.match(r"^(бот|ботик|зам|брит)\b", low))
        or bool(re.search(r"\b(билдерсбрит\w*|билдер\w*)\b", low))
    )

    msg_since_ai[chat_id] = msg_since_ai.get(chat_id, 0) + 1
    random_every = get_setting("random_reply_every", 25)
    spontaneous = (
        not replied_to_bot
        and not mentioned
        and random_every > 0
        and msg_since_ai[chat_id] >= random_every
        and len(text) >= 15
    )

    if replied_to_bot or mentioned or spontaneous:
        msg_since_ai[chat_id] = 0
        last_ai_ts[chat_id] = now
        try:
            await bot.send_chat_action(chat_id, "typing")
        except Exception:
            pass
        reply_text = await ask_gemini(chat_id, text, user.full_name, spontaneous=spontaneous)
        if reply_text:
            chat_history[chat_id].append(f"Билдерсбрит: {reply_text[:250]}")
            await message.reply(reply_text)


async def main():
    global BOT_ID, BOT_USERNAME
    me = await bot.get_me()
    BOT_ID = me.id
    BOT_USERNAME = me.username or ""
    logging.info(f"Бот запущен: @{BOT_USERNAME} (ID {BOT_ID})")
    await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())


if __name__ == "__main__":
    asyncio.run(main())
