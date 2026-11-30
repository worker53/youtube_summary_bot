#!/usr/bin/env python3
"""Telegram bot: YouTube link in → transcript → LLM summary out."""

from __future__ import annotations

import asyncio
import logging
import os
from logging.handlers import RotatingFileHandler
from pathlib import Path

import httpx
from aiogram import Bot, Dispatcher, F
from aiogram.enums import ChatAction
from aiogram.filters import BaseFilter, Command, CommandStart
from aiogram.types import BufferedInputFile, LinkPreviewOptions, Message
from dotenv import load_dotenv
from openai import AsyncOpenAI

from summarize import summarize_transcript
from youtube_util import (
    DEFAULT_TRANSCRIPT_LANGS,
    TranscriptError,
    extract_video_id,
    fetch_thumbnail_bytes,
    fetch_transcript,
    fetch_video_metadata,
    find_youtube_url,
    thumbnail_fallback_url,
)

ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / ".env")

LOG_DIR = ROOT / "logs"
LOG_DIR.mkdir(exist_ok=True)
ERROR_LOG = LOG_DIR / "errors.log"

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("watcher")

_err_handler = RotatingFileHandler(
    ERROR_LOG, maxBytes=1_500_000, backupCount=3, encoding="utf-8"
)
_err_handler.setLevel(logging.ERROR)
_err_handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
log.addHandler(_err_handler)

TELEGRAM_BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
ALLOWED_TELEGRAM_IDS = {
    int(x.strip())
    for x in os.environ.get("ALLOWED_TELEGRAM_ID", "").split(",")
    if x.strip()
}
ALLOWED_TELEGRAM_USERNAMES = {
    x.strip().lstrip("@").lower()
    for x in os.environ.get("ALLOWED_TELEGRAM_USERNAME", "").split(",")
    if x.strip()
}
CHAT_BASE_URL = os.environ.get("CHAT_BASE_URL", "http://127.0.0.1:13305/v1").rstrip("/")
CHAT_MODEL = os.environ.get("CHAT_MODEL", "gpt-oss-20b-Q4_K_M")
TRANSCRIPT_LANGS = tuple(
    x.strip()
    for x in os.environ.get("TRANSCRIPT_LANGS", ",".join(DEFAULT_TRANSCRIPT_LANGS)).split(",")
    if x.strip()
) or DEFAULT_TRANSCRIPT_LANGS
MAX_TRANSCRIPT_CHARS = int(os.environ.get("MAX_TRANSCRIPT_CHARS", "180000") or "180000")
SUMMARY_CHUNK_CHARS = int(os.environ.get("SUMMARY_CHUNK_CHARS", "14000") or "14000")
TG_TEXT_LIMIT = 4096
TG_CAPTION_LIMIT = 1024

chat = AsyncOpenAI(api_key="local", base_url=CHAT_BASE_URL, timeout=600.0)

HELP = (
    "Пришли ссылку на YouTube — пришлю краткое содержание по субтитрам.\n"
    "Видео не скачиваю — только превью и текст субтитров.\n"
    "Проверка LLM: /status"
)


class AllowlistFilter(BaseFilter):
    async def __call__(self, message: Message) -> bool:
        if not ALLOWED_TELEGRAM_IDS and not ALLOWED_TELEGRAM_USERNAMES:
            return True
        user = message.from_user
        if user is None:
            return False
        if user.id in ALLOWED_TELEGRAM_IDS:
            return True
        username = (user.username or "").lower()
        return bool(username and username in ALLOWED_TELEGRAM_USERNAMES)


allow = AllowlistFilter()


def _load_transcript(video_id: str) -> tuple[str, str, str]:
    return fetch_transcript(video_id, languages=TRANSCRIPT_LANGS)


async def keep_typing(bot: Bot, chat_id: int, stop: asyncio.Event) -> None:
    while not stop.is_set():
        try:
            await bot.send_chat_action(chat_id, ChatAction.TYPING)
        except Exception:
            pass
        try:
            await asyncio.wait_for(stop.wait(), timeout=4.0)
        except asyncio.TimeoutError:
            continue


def split_telegram_text(text: str, limit: int = TG_TEXT_LIMIT) -> list[str]:
    if len(text) <= limit:
        return [text]
    chunks: list[str] = []
    rest = text
    while rest:
        if len(rest) <= limit:
            chunks.append(rest)
            break
        cut = rest.rfind("\n", 0, limit)
        if cut < limit // 2:
            cut = rest.rfind(" ", 0, limit)
        if cut < limit // 2:
            cut = limit
        chunks.append(rest[:cut].rstrip())
        rest = rest[cut:].lstrip()
    return chunks


async def chat_online() -> bool:
    url = f"{CHAT_BASE_URL}/models"
    try:
        async with httpx.AsyncClient(timeout=3.0) as client:
            resp = await client.get(url)
            return resp.status_code < 500
    except Exception:
        return False


def format_title_line(title: str, lang: str) -> str:
    lang = (lang or "").strip()
    return f"{title} ({lang})" if lang else title


def format_header_caption(title: str, lang: str, watch_url: str) -> str:
    caption = f"{format_title_line(title, lang)}\n{watch_url}"
    if len(caption) > TG_CAPTION_LIMIT:
        caption = caption[: TG_CAPTION_LIMIT - 1] + "…"
    return caption


_NO_LINK_PREVIEW = LinkPreviewOptions(is_disabled=True)


async def send_video_reply(
    message: Message,
    thumb_bytes: bytes | None,
    title: str,
    lang: str,
    watch_url: str,
    body: str,
) -> None:
    caption = format_header_caption(title, lang, watch_url)
    if thumb_bytes:
        header_msg = await message.answer_photo(
            BufferedInputFile(thumb_bytes, filename="thumbnail.jpg"),
            caption=caption,
        )
    else:
        header_msg = await message.answer(caption)

    reply_id = header_msg.message_id
    summary = body.strip()
    if not summary:
        return
    for part in split_telegram_text(summary):
        await message.answer(
            part,
            reply_to_message_id=reply_id,
            link_preview_options=_NO_LINK_PREVIEW,
        )


async def process_youtube_link(message: Message, url: str) -> None:
    video_id = extract_video_id(url)
    if not video_id:
        await message.answer("Не понял ID видео — пришли обычную ссылку YouTube.")
        return

    stop = asyncio.Event()
    ticker = asyncio.create_task(keep_typing(message.bot, message.chat.id, stop))
    progress: Message | None = None
    try:
        progress = await message.answer("Беру субтитры…")
        meta_result, transcript_result = await asyncio.gather(
            asyncio.to_thread(fetch_video_metadata, video_id),
            asyncio.to_thread(_load_transcript, video_id),
            return_exceptions=True,
        )

        title = video_id
        thumb_url: str | None = thumbnail_fallback_url(video_id)
        if isinstance(meta_result, BaseException):
            log.warning("metadata for %s: %s", video_id, meta_result)
        else:
            title, thumb_url = meta_result

        if isinstance(transcript_result, BaseException):
            if isinstance(transcript_result, TranscriptError):
                log.warning("transcript: %s", transcript_result)
                thumb_bytes = await asyncio.to_thread(
                    fetch_thumbnail_bytes, video_id, thumb_url
                )
                await send_video_reply(
                    message,
                    thumb_bytes,
                    title,
                    "",
                    url,
                    transcript_result.user_hint,
                )
                return
            raise transcript_result

        transcript, lang, source = transcript_result

        if len(transcript) > MAX_TRANSCRIPT_CHARS:
            transcript = transcript[:MAX_TRANSCRIPT_CHARS]
            truncated = True
        else:
            truncated = False

        try:
            await progress.edit_text("Пишу краткое содержание…")
        except Exception:
            pass

        summary_task = asyncio.create_task(
            summarize_transcript(
                chat,
                CHAT_MODEL,
                title,
                transcript,
                chunk_chars=SUMMARY_CHUNK_CHARS,
            )
        )
        thumb_task = asyncio.to_thread(fetch_thumbnail_bytes, video_id, thumb_url)
        summary, thumb_bytes = await asyncio.gather(summary_task, thumb_task)

        if truncated:
            log.info("transcript truncated for %s (source=%s)", video_id, source)
        await send_video_reply(message, thumb_bytes, title, lang, url, summary)
    except Exception:
        log.exception("youtube summary failed for %s", video_id)
        if progress is not None:
            try:
                await progress.edit_text("Что-то сломалось на сервере — попробуй позже.")
                return
            except Exception:
                pass
        await message.answer("Что-то сломалось на сервере — попробуй позже.")
    finally:
        stop.set()
        await ticker
        if progress is not None:
            try:
                await progress.delete()
            except Exception:
                pass


def build_dispatcher() -> Dispatcher:
    dp = Dispatcher()

    @dp.message(CommandStart(), allow)
    async def start(message: Message) -> None:
        await message.answer(HELP)

    @dp.message(Command("status"), allow)
    async def status(message: Message) -> None:
        if await chat_online():
            await message.answer(f"✅ LLM доступен ({CHAT_BASE_URL}, модель {CHAT_MODEL})")
        else:
            await message.answer(f"❌ LLM недоступен ({CHAT_BASE_URL})")

    @dp.message(F.text, allow)
    async def on_text(message: Message) -> None:
        text = message.text or ""
        url = find_youtube_url(text)
        if not url:
            await message.answer("Нужна ссылка на YouTube в сообщении.\n\n" + HELP)
            return
        await process_youtube_link(message, url)

    @dp.message(allow)
    async def on_other(message: Message) -> None:
        await message.answer("Пришли текстовое сообщение со ссылкой на YouTube.")

    @dp.message()
    async def deny(message: Message) -> None:
        await message.answer("Нет доступа.")

    return dp


async def main() -> None:
    if not CHAT_MODEL:
        raise SystemExit("Set CHAT_MODEL in .env")
    bot = Bot(TELEGRAM_BOT_TOKEN)
    dp = build_dispatcher()
    log.info(
        "watcher starting (chat=%s model=%s allow_ids=%s allow_users=%s)",
        CHAT_BASE_URL,
        CHAT_MODEL,
        len(ALLOWED_TELEGRAM_IDS),
        sorted(ALLOWED_TELEGRAM_USERNAMES) or "-",
    )
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())