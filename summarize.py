"""Map-reduce summarization via local OpenAI-compatible chat API."""

from __future__ import annotations

import logging

from openai import AsyncOpenAI

log = logging.getLogger("watcher.summarize")

SYSTEM = """\
You summarize YouTube video transcripts for Telegram readers.
Write in the same language as the transcript (Russian if unclear).
Output Markdown: a one-line TL;DR, then 5–10 bullet points of key ideas.
No preamble, no "In this video", no chain-of-thought.
Stay factual; if the transcript is thin or noisy, say so briefly.\
"""

MAP_USER = """\
Summarize this transcript section into 3–6 short bullet points (same language as the text).

--- section ---
{chunk}
--- end ---\
"""

REDUCE_USER = """\
Video title: {title}

Below are bullet summaries per section. Merge into one cohesive summary for Telegram.
One TL;DR line, then 5–10 bullets. Same language as the section bullets.

--- sections ---
{combined}
--- end ---\
"""


def _message_text(msg) -> str:
    return (getattr(msg, "content", None) or "").strip()


def _chunk_text(text: str, chunk_chars: int) -> list[str]:
    if len(text) <= chunk_chars:
        return [text]
    chunks: list[str] = []
    start = 0
    n = len(text)
    while start < n:
        end = min(start + chunk_chars, n)
        if end < n:
            cut = text.rfind(" ", start + chunk_chars // 2, end)
            if cut > start:
                end = cut
        piece = text[start:end].strip()
        if piece:
            chunks.append(piece)
        start = end
    return chunks


async def _chat(
    client: AsyncOpenAI,
    model: str,
    messages: list[dict],
) -> str:
    result = await client.chat.completions.create(model=model, messages=messages)
    text = _message_text(result.choices[0].message)
    if text:
        return text
    nudge = await client.chat.completions.create(
        model=model,
        messages=[
            *messages,
            {
                "role": "user",
                "content": "Дай только итоговый краткий ответ списком, без рассуждений.",
            },
        ],
    )
    return _message_text(nudge.choices[0].message)


async def summarize_transcript(
    client: AsyncOpenAI,
    model: str,
    title: str,
    transcript: str,
    *,
    chunk_chars: int = 14_000,
) -> str:
    body = transcript.strip()
    if not body:
        return "Не удалось получить текст субтитров — пустой транскрипт."

    chunks = _chunk_text(body, chunk_chars)
    log.info("summarize %r in %d chunk(s), %d chars", title, len(chunks), len(body))

    if len(chunks) == 1:
        messages = [
            {"role": "system", "content": SYSTEM},
            {
                "role": "user",
                "content": REDUCE_USER.format(title=title, combined=chunks[0][:chunk_chars]),
            },
        ]
        out = await _chat(client, model, messages)
        return out or "Модель вернула пустой ответ — попробуй ещё раз."

    section_summaries: list[str] = []
    for i, chunk in enumerate(chunks, 1):
        messages = [
            {"role": "system", "content": SYSTEM},
            {"role": "user", "content": MAP_USER.format(chunk=chunk)},
        ]
        part = await _chat(client, model, messages)
        if part:
            section_summaries.append(f"### Part {i}\n{part}")

    if not section_summaries:
        return "Не вышло сжать длинное видео — попробуй позже."

    combined = "\n\n".join(section_summaries)
    messages = [
        {"role": "system", "content": SYSTEM},
        {"role": "user", "content": REDUCE_USER.format(title=title, combined=combined)},
    ]
    out = await _chat(client, model, messages)
    return out or "Модель вернула пустой ответ — попробуй ещё раз."