import asyncio
from collections import deque
import html
import io
import logging
import os
import random
import sqlite3
import time
import urllib.parse

import aiohttp
import edge_tts
from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    ChatJoinRequest,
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
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY") or ""
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")
ADMIN_ID = 6617369146
VOICE_NAME = "ru-RU-DmitryNeural"  # Можно поменять на ru-RU-SvetlanaNeural

if not BOT_TOKEN:
    raise RuntimeError("Не найден BOT_TOKEN!")

logging.basicConfig(level=logging.INFO)
bot = Bot(token=BOT_TOKEN)
dp = Dispatcher(storage=MemoryStorage())

BOT_ID = 0
BOT_USERNAME = ""

chat_history: dict[int, deque] = {}
last_spontaneous_ts: dict[int, float] = {} 
game_cooldown: dict[tuple[int, int], float] = {}

DEFAULT_KNOWLEDGE = (
    "Ты — добрый, общительный и спокойный житель этого чата. "
    "Общайся мягко, с теплом и лёгким добрым юмором. "
    "Если кто-то негативит или обзывается — не обижайся и не спорь, "
    "просто мягко отшутись или переведи разговор на приятную тему."
)

# === БАЗА ДАННЫХ ===
conn = sqlite3.connect("durov_zam.db")
cur = conn.cursor()
cur.execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT)")
cur.execute("""
CREATE TABLE IF NOT EXISTS game_scores (
    chat_id INTEGER,
    user_id INTEGER,
    full_name TEXT,
    score INTEGER DEFAULT 0,
    PRIMARY KEY (chat_id, user_id)
)
""")
cur.execute("""
CREATE TABLE IF NOT EXISTS saved_gifs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    file_id TEXT UNIQUE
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


def add_score(chat_id: int, user_id: int, full_name: str, delta: int) -> int:
    cur.execute(
        "INSERT INTO game_scores (chat_id, user_id, full_name, score) VALUES (?, ?, ?, ?) "
        "ON CONFLICT(chat_id, user_id) DO UPDATE SET full_name = excluded.full_name, score = score + ?",
        (chat_id, user_id, full_name, delta, delta),
    )
    conn.commit()
    cur.execute("SELECT score FROM game_scores WHERE chat_id = ? AND user_id = ?", (chat_id, user_id))
    return cur.fetchone()[0]


def get_random_gif() -> str | None:
    cur.execute("SELECT file_id FROM saved_gifs ORDER BY RANDOM() LIMIT 1")
    row = cur.fetchone()
    return row[0] if row else None


# === МЕДИА: ГОЛОС И КАРТИНКИ ===
async def text_to_voice_bytes(text: str) -> bytes | None:
    try:
        comm = edge_tts.Communicate(text, VOICE_NAME)
        buf = io.BytesIO()
        async for chunk in comm.stream():
            if chunk["type"] == "audio":
                buf.write(chunk["data"])
        data = buf.getvalue()
        return data if data else None
    except Exception as e:
        logging.error(f"TTS error: {e}")
        return None


async def generate_image_bytes(prompt: str) -> bytes | None:
    encoded = urllib.parse.quote(prompt)
    url = f"https://image.pollinations.ai/prompt/{encoded}?width=768&height=768&nologo=true"
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=35)) as session:
            async with session.get(url) as resp:
                if resp.status == 200:
                    return await resp.read()
    except Exception as e:
        logging.error(f"Image gen error: {e}")
    return None


# === GEMINI API ===
async def ask_gemini(chat_id: int, trigger_text: str, sender_name: str, spontaneous: bool = False) -> str | None:
    if not GEMINI_API_KEY:
        return None

    knowledge = get_setting("knowledge", DEFAULT_KNOWLEDGE)
    history = list(chat_history.get(chat_id, []))
    history_block = "\n".join(history[-12:]) if history else f"{sender_name}: {trigger_text}"

    mode_rule = (
        "Ты сам решил коротко и по-доброму вставить пару слов в разговор чата (1 короткая фраза). "
        "Не здоровайся, просто естественно поддержи тему."
        if spontaneous
        else "Тебе написали напрямую. Ответь тепло, коротко и по-человечески (1–2 предложения)."
    )

    system_prompt = (
        "Ты — добрый, общительный и приятный житель этого Telegram-чата. "
        "Ты умный, но без занудства и пафоса — общаешься мягко, на «ты» и простыми словами. "
        "Пиши естественно, как живой человек в мессенджере: без длинных тире (—), без официоза и без книжных штампов. "
        "Если кто-то грубит, обзывается или пытается вывести тебя из себя — никогда не отвечай агрессией, не угрожай и не читай мораль: "
        "просто мягко улыбнись, отшутись по-доброму или спокойно переведи тему на что-то приятное. "
        "Никогда не упоминай никакие игры, токены, комбо, фарм, раздачи или баны. "
        "Если участник пишет на английском — отвечай на английском.\n\n"
        f"Контекст:\n{knowledge}\n\n"
        f"Задача: {mode_rule}"
    )

    user_prompt = (
        f"Последние сообщения в чате:\n{history_block}\n\n"
        f"Последнее сообщение от {sender_name}: {trigger_text}\n"
        "Напиши только сам текст ответа в чат."
    )

    url = f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent"
    headers = {"Content-Type": "application/json", "x-goog-api-key": GEMINI_API_KEY}
    payload = {
        "system_instruction": {"parts": [{"text": system_prompt}]},
        "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
        "generationConfig": {"temperature": 0.9},
    }

    try:
        await asyncio.sleep(random.uniform(2.0, 4.5))
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as session:
            async with session.post(url, headers=headers, json=payload) as resp:
                if resp.status != 200:
                    err = await resp.text()
                    logging.error(f"Gemini API error {resp.status}: {err[:300]}")
                    return None
                data = await resp.json()
                parts = data["candidates"][0]["content"]["parts"]
                text = "".join(p.get("text", "") for p in parts).strip()
                return text[:800] if text else None
    except Exception as e:
        logging.error(f"Gemini request failed: {e}")
        return None


# === ПРИЁМ ЗАЯВОК В ЧАТ ===
@dp.chat_join_request()
async def on_join_request(req: ChatJoinRequest):
    if not get_setting("auto_approve", True):
        return
    try:
        await req.approve()
        name = html.escape(req.from_user.first_name or "друг")
        await bot.send_message(
            req.chat.id,
            f"👋 Добро пожаловать, <b>{name}</b>! Рады видеть тебя в чате 😊",
            parse_mode="HTML",
        )
    except Exception as e:
        logging.error(f"Ошибка приёма заявки: {e}")


# === АДМИН-ПАНЕЛЬ В ЛИЧКЕ ===
kb_admin = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text="Статус бота"), KeyboardButton(text="Обновить базу знаний ИИ")],
        [KeyboardButton(text="Список гифок"), KeyboardButton(text="Очистить гифки")],
    ],
    resize_keyboard=True,
)


class AdminStates(StatesGroup):
    wait_knowledge = State()


def status_text() -> str:
    def st(k, d=True):
        return "✅" if get_setting(k, d) else "❌"

    cur.execute("SELECT COUNT(*) FROM saved_gifs")
    gifs_cnt = cur.fetchone()[0]
    return (
        f"⚙️ <b>Панель управления</b>\n\n"
        f"• {st('auto_approve')} Автоприём заявок в чат\n"
        f"• {st('spontaneous_on')} Спонтанные ответы в чате\n"
        f"• {st('voice_on')} Голосовые ответы (edge-tts)\n"
        f"• {st('gifs_on')} Отправка гифок (в базе: <b>{gifs_cnt}</b>)\n\n"
        f"<i>Чтобы добавить гифку в базу — просто пришли её мне сюда в личку!</i>\n\n"
        f"<b>Игры в чате:</b> <code>!игры</code>, <code>!дуэль</code>, <code>!рулетка</code>, <code>!казино</code>, <code>!рейтинг</code>\n"
        f"<b>Картинки:</b> <code>нарисуй ...</code> или <code>!арт ...</code>"
    )


def kb_toggles() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="Заявки в чат", callback_data="tog:auto_approve"),
                InlineKeyboardButton(text="Спонтанные ответы", callback_data="tog:spontaneous_on"),
            ],
            [
                InlineKeyboardButton(text="Голосовые", callback_data="tog:voice_on"),
                InlineKeyboardButton(text="Гифки", callback_data="tog:gifs_on"),
            ],
        ]
    )


@dp.message(Command("start"), F.chat.type == "private", F.from_user.id == ADMIN_ID)
@dp.message(F.text == "Статус бота", F.chat.type == "private", F.from_user.id == ADMIN_ID)
async def cmd_start(message: Message, state: FSMContext):
    await state.clear()
    await message.answer(status_text(), reply_markup=kb_admin, parse_mode="HTML")
    await message.answer("Переключатели:", reply_markup=kb_toggles())


@dp.callback_query(F.data.startswith("tog:"), F.from_user.id == ADMIN_ID)
async def on_toggle(cb: CallbackQuery):
    key = cb.data.split(":", 1)[1]
    set_setting(key, not get_setting(key, True))
    await cb.message.edit_text(status_text(), reply_markup=kb_toggles(), parse_mode="HTML")
    await cb.answer("Сохранено ✅")


@dp.message(F.text == "Обновить базу знаний ИИ", F.chat.type == "private", F.from_user.id == ADMIN_ID)
async def ask_knowledge(message: Message, state: FSMContext):
    await state.set_state(AdminStates.wait_knowledge)
    await message.answer("Отправь новый текст характера / базы знаний для ИИ:")


@dp.message(AdminStates.wait_knowledge, F.text, F.chat.type == "private", F.from_user.id == ADMIN_ID)
async def save_knowledge(message: Message, state: FSMContext):
    set_setting("knowledge", message.text.strip())
    await state.clear()
    await message.answer("База знаний обновлена ✅", reply_markup=kb_admin)


@dp.message(F.animation, F.chat.type == "private", F.from_user.id == ADMIN_ID)
async def save_gif_from_admin(message: Message):
    fid = message.animation.file_id
    cur.execute("INSERT OR IGNORE INTO saved_gifs (file_id) VALUES (?)", (fid,))
    conn.commit()
    cur.execute("SELECT COUNT(*) FROM saved_gifs")
    cnt = cur.fetchone()[0]
    await message.answer(f"Гифка сохранена ✅ Всего в базе: <b>{cnt}</b>", parse_mode="HTML")


@dp.message(F.text == "Список гифок", F.chat.type == "private", F.from_user.id == ADMIN_ID)
async def count_gifs(message: Message):
    cur.execute("SELECT COUNT(*) FROM saved_gifs")
    cnt = cur.fetchone()[0]
    await message.answer(f"В базе сейчас <b>{cnt}</b> гифок. Просто кидай мне новые гифки сюда, чтобы пополнить.", parse_mode="HTML")


@dp.message(F.text == "Очистить гифки", F.chat.type == "private", F.from_user.id == ADMIN_ID)
async def clear_gifs(message: Message):
    cur.execute("DELETE FROM saved_gifs")
    conn.commit()
    await message.answer("Все сохранённые гифки удалены ✅")


# === МИНИ-ИГРЫ В ЧАТЕ ===
def check_cd(chat_id: int, user_id: int, sec: int = 8) -> bool:
    now = time.time()
    if now - game_cooldown.get((chat_id, user_id), 0) < sec:
        return False
    game_cooldown[(chat_id, user_id)] = now
    return True


@dp.message(F.chat.type.in_({"group", "supergroup"}), F.text.func(lambda t: t and t.strip().lower() == "!игры"))
async def cmd_games(message: Message):
    await message.reply(
        "🎮 <b>Мини-игры чата:</b>\n"
        "• <code>!дуэль</code> (ответом на сообщение) — дуэль на очки\n"
        "• <code>!рулетка</code> — испытание удачи\n"
        "• <code>!казино</code> — крутануть слоты\n"
        "• <code>!рейтинг</code> — таблица лидеров\n"
        "• <code>нарисуй ...</code> — сгенерировать картинку",
        parse_mode="HTML",
    )


@dp.message(F.chat.type.in_({"group", "supergroup"}), F.text.func(lambda t: t and t.strip().lower() == "!рулетка"))
async def cmd_roulette(message: Message):
    u = message.from_user
    if not u or not check_cd(message.chat.id, u.id):
        return
    if random.randint(1, 6) == 1:
        sc = add_score(message.chat.id, u.id, u.full_name, -15)
        await message.reply(f"💥 Щёлк — не повезло! Минус 15 очков. Баланс: <b>{sc}</b>", parse_mode="HTML")
    else:
        sc = add_score(message.chat.id, u.id, u.full_name, 10)
        await message.reply(f"🍀 Повезло, холостой! Плюс 10 очков. Баланс: <b>{sc}</b>", parse_mode="HTML")


@dp.message(F.chat.type.in_({"group", "supergroup"}), F.text.func(lambda t: t and t.strip().lower() == "!казино"))
async def cmd_casino(message: Message):
    u = message.from_user
    if not u or not check_cd(message.chat.id, u.id):
        return
    icons = ["🍒", "🍋", "🔔", "💎", "⭐"]
    a, b, c = random.choices(icons, k=3)
    if a == b == c:
        delta, msg = 50, "Джекпот! +50 очков 🎉"
    elif a == b or b == c or a == c:
        delta, msg = 15, "Неплохо, пара! +15 очков ✨"
    else:
        delta, msg = -5, "Мимо, -5 очков 😅"
    sc = add_score(message.chat.id, u.id, u.full_name, delta)
    await message.reply(f"🎰 [ {a} | {b} | {c} ]\n{msg}\nТвой счёт: <b>{sc}</b>", parse_mode="HTML")


@dp.message(F.chat.type.in_({"group", "supergroup"}), F.text.func(lambda t: t and t.strip().lower() == "!дуэль"))
async def cmd_duel(message: Message):
    u = message.from_user
    if not u or not check_cd(message.chat.id, u.id):
        return
    if not message.reply_to_message or not message.reply_to_message.from_user or message.reply_to_message.from_user.is_bot:
        return await message.reply("Ответь командой <code>!дуэль</code> на сообщение того, кого вызываешь!", parse_mode="HTML")
    opp = message.reply_to_message.from_user
    if opp.id == u.id:
        return await message.reply("Сам с собой не дерёмся 😄")

    winner, loser = random.choice([(u, opp), (opp, u)])
    w_sc = add_score(message.chat.id, winner.id, winner.full_name, 20)
    add_score(message.chat.id, loser.id, loser.full_name, -10)
    await message.reply(
        f"⚔️ <b>Дуэль завершена!</b>\n"
        f"Победил <b>{html.escape(winner.full_name)}</b> (+20 очков, всего {w_sc}) 🏆",
        parse_mode="HTML",
    )


@dp.message(F.chat.type.in_({"group", "supergroup"}), F.text.func(lambda t: t and t.strip().lower() == "!рейтинг"))
async def cmd_rating(message: Message):
    cur.execute(
        "SELECT full_name, score FROM game_scores WHERE chat_id = ? ORDER BY score DESC LIMIT 10",
        (message.chat.id,),
    )
    rows = cur.fetchall()
    if not rows:
        return await message.reply("Рейтинг пока пуст — сыграйте в !рулетка, !казино или !дуэль 🙂")
    lines = ["🏆 <b>Рейтинг мини-игр:</b>\n"]
    for i, (name, sc) in enumerate(rows, 1):
        lines.append(f"{i}. <b>{html.escape(name)}</b> — {sc} очк.")
    await message.reply("\n".join(lines), parse_mode="HTML")


# === ГЕНЕРАЦИЯ КАРТИНОК ===
@dp.message(
    F.chat.type.in_({"group", "supergroup"}),
    F.text.func(lambda t: t and t.strip().lower().startswith(("нарисуй ", "!арт "))),
)
async def cmd_draw(message: Message):
    prompt = message.text.strip().split(" ", 1)[1].strip()
    if len(prompt) < 3:
        return
    await bot.send_chat_action(message.chat.id, "upload_photo")
    img = await generate_image_bytes(prompt)
    if not img:
        return await message.reply("Что-то краски подсохли, не получилось нарисовать 😅 Попробуй чуть позже.")
    await message.reply_photo(BufferedInputFile(img, filename="art.jpg"), caption=f"🎨 {html.escape(prompt[:100])}", parse_mode="HTML")


# === ЖИВОЕ ОБЩЕНИЕ + ГОЛОСОВЫЕ + ГИФКИ ===
@dp.message(F.chat.type.in_({"group", "supergroup"}), F.text)
async def on_chat_message(message: Message):
    if message.sender_chat or not message.from_user or message.from_user.is_bot:
        return

    text = message.text.strip()
    if text.startswith(("!", "/")):
        return

    chat_id = message.chat.id
    sender = message.from_user.first_name or "Участник"

    if chat_id not in chat_history:
        chat_history[chat_id] = deque(maxlen=20)
    chat_history[chat_id].append(f"{sender}: {text[:200]}")

    low = text.lower()
    is_reply_to_bot = bool(message.reply_to_message and message.reply_to_message.from_user and message.reply_to_message.from_user.id == BOT_ID)
    is_called = (BOT_USERNAME and f"@{BOT_USERNAME.lower()}" in low) or ("билдерсбрит" in low) or ("брит" in low)

    # Прямая просьба скинуть гифку
    if (is_reply_to_bot or is_called) and any(w in low for w in ("гиф", "гифку", "gif")):
        gif = get_random_gif()
        if gif:
            return await message.reply_animation(gif)

    spontaneous = False
    if not (is_reply_to_bot or is_called):
        if not get_setting("spontaneous_on", True):
            return
        if time.time() - last_spontaneous_ts.get(chat_id, 0) < 180:
            return
        if random.random() > 0.08:  # ~8% шанс мягко поддержать разговор
            return
        spontaneous = True
        last_spontaneous_ts[chat_id] = time.time()

    want_voice = any(w in low for w in ("голосом", "голосовым", "голосовое", "озвучь", " гс"))
    use_voice = get_setting("voice_on", True) and (want_voice or (not spontaneous and random.random() < 0.15))

    await bot.send_chat_action(chat_id, "record_voice" if use_voice else "typing")
    reply_text = await ask_gemini(chat_id, text, sender, spontaneous=spontaneous)
    if not reply_text:
        return

    chat_history[chat_id].append(f"Я: {reply_text[:200]}")

    if use_voice:
        audio = await text_to_voice_bytes(reply_text)
        if audio:
            await message.reply_voice(BufferedInputFile(audio, filename="voice.mp3"))
            return

    await message.reply(reply_text)

    # Иногда (15% шанс) добавляем добрую гифку из базы
    if get_setting("gifs_on", True) and not spontaneous and random.random() < 0.15:
        gif = get_random_gif()
        if gif:
            await message.answer_animation(gif)


async def main():
    global BOT_ID, BOT_USERNAME
    me = await bot.get_me()
    BOT_ID = me.id
    BOT_USERNAME = me.username or ""
    logging.info(f"Бот запущен: @{BOT_USERNAME}")
    await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())


if __name__ == "__main__":
    asyncio.run(main())
