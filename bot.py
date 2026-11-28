import asyncio
import json
import logging
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandStart
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from dotenv import load_dotenv
from supabase import Client, create_client

load_dotenv()

BOT_TOKEN = os.environ["BOT_TOKEN"]
SUPABASE_URL = os.environ["SUPABASE_URL"]
SUPABASE_KEY = os.environ["SUPABASE_KEY"]

WORDS_PATH = Path(__file__).parent / "data" / "words.json"
with WORDS_PATH.open("r", encoding="utf-8") as f:
    WORDS: list[dict] = json.load(f)

WORDS_BY_ID: dict[int, dict] = {int(w["id"]): w for w in WORDS}
supabase: Client = create_client(SUPABASE_URL, SUPABASE_KEY)

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()


def ensure_user(telegram_id: int) -> None:
    supabase.table("users").upsert({"telegram_id": telegram_id}).execute()


def get_next_word(telegram_id: int) -> dict | None:
    now_iso = datetime.now(timezone.utc).isoformat()

    # 1. Сначала берем слова, которым уже подошло время повторения
    due_res = (
        supabase.table("progress")
        .select("*")
        .eq("telegram_id", telegram_id)
        .lte("next_review_at", now_iso)
        .order("next_review_at")
        .limit(1)
        .execute()
    )
    if due_res.data:
        row = due_res.data[0]
        word = WORDS_BY_ID.get(int(row["word_id"]))
        if word:
            return word

    # 2. Если просроченных нет — берем новое слово, которого еще нет в progress
    seen_res = (
        supabase.table("progress")
        .select("word_id")
        .eq("telegram_id", telegram_id)
        .execute()
    )
    seen_ids = {int(r["word_id"]) for r in (seen_res.data or [])}

    for word in WORDS:
        if int(word["id"]) not in seen_ids:
            return word

    return None


def update_progress(telegram_id: int, word_id: int, knew: bool) -> str:
    existing_res = (
        supabase.table("progress")
        .select("*")
        .eq("telegram_id", telegram_id)
        .eq("word_id", word_id)
        .limit(1)
        .execute()
    )

    now = datetime.now(timezone.utc)
    if existing_res.data:
        row = existing_res.data[0]
        reps = int(row["repetitions"])
        interval = int(row["interval_days"])
    else:
        reps = 0
        interval = 1

    if knew:
        reps += 1
        if reps == 1:
            interval = 1
        elif reps == 2:
            interval = 3
        else:
            interval = min(interval * 2, 60)
        next_review = now + timedelta(days=interval)
        status_text = f"Отлично! Следующее повторение через {interval} дн."
    else:
        reps = 0
        interval = 1
        next_review = now + timedelta(hours=4)
        status_text = "Записал на повтор через 4 часа."

    supabase.table("progress").upsert(
        {
            "telegram_id": telegram_id,
            "word_id": word_id,
            "repetitions": reps,
            "interval_days": interval,
            "next_review_at": next_review.isoformat(),
        },
        on_conflict="telegram_id,word_id",
    ).execute()

    return status_text


def card_keyboard(word_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="Знаю", callback_data=f"ans:{word_id}:1"),
                InlineKeyboardButton(text="Повторить", callback_data=f"ans:{word_id}:0"),
            ]
        ]
    )


def format_word_card(word: dict) -> str:
    return (
        f"<b>{word['word']}</b>  <code>{word.get('transcription', '')}</code>\n"
        f"Уровень: <b>{word.get('level', '-')}</b>\n"
        f"Перевод: {word['translation']}\n\n"
        f"<i>{word.get('example', '')}</i>"
    )


async def send_next_card(chat_id: int, telegram_id: int) -> None:
    word = get_next_word(telegram_id)
    if not word:
        await bot.send_message(
            chat_id,
            "Вы прошли все доступные слова в текущем словаре! Новые слова можно добавить в <code>data/words.json</code>.",
            parse_mode="HTML",
        )
        return

    await bot.send_message(
        chat_id,
        format_word_card(word),
        reply_markup=card_keyboard(int(word["id"])),
        parse_mode="HTML",
    )


@dp.message(CommandStart())
async def cmd_start(message: Message) -> None:
    user_id = message.from_user.id
    ensure_user(user_id)
    await message.answer(
        "Привет! Это тренажер английских слов по интервалам.\n"
        "Нажимайте «Знаю» или «Повторить» — бот сам подберет момент для следующего повторения."
    )
    await send_next_card(message.chat.id, user_id)


@dp.callback_query(F.data.startswith("ans:"))
async def on_answer(callback: CallbackQuery) -> None:
    _, word_id_str, knew_str = callback.data.split(":")
    word_id = int(word_id_str)
    knew = knew_str == "1"
    user_id = callback.from_user.id

    ensure_user(user_id)
    status_text = update_progress(user_id, word_id, knew)

    await callback.answer()
    if callback.message:
        await callback.message.edit_reply_markup(reply_markup=None)
        await callback.message.answer(status_text)
        await send_next_card(callback.message.chat.id, user_id)


@dp.message(Command("stats"))
async def cmd_stats(message: Message) -> None:
    user_id = message.from_user.id
    now_iso = datetime.now(timezone.utc).isoformat()

    all_res = (
        supabase.table("progress")
        .select("word_id, repetitions, next_review_at")
        .eq("telegram_id", user_id)
        .execute()
    )
    rows = all_res.data or []
    total_seen = len(rows)
    due_now = sum(1 for r in rows if r["next_review_at"] <= now_iso)
    total_words = len(WORDS)

    await message.answer(
        f"<b>Ваш прогресс</b>\n"
        f"Изучается / просмотрено слов: <b>{total_seen}</b> из <b>{total_words}</b>\n"
        f"Ждут повторения сейчас: <b>{due_now}</b>",
        parse_mode="HTML",
    )


async def main() -> None:
    await dp.start_polling(bot)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(main())