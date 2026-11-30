# youtube-summary-bot

Telegram bot: send a **YouTube link** → get a **short summary** with the video **thumbnail** (captions only — no full video download).

Pipeline: `youtube-transcript-api` → optional `yt-dlp` subtitle fallback → local OpenAI-compatible **chat** summarization.

## What it does

- Extracts YouTube URLs from any message text
- Fetches captions (preferred languages from config) or subtitles via yt-dlp when needed
- Summarizes long transcripts in chunks through a local chat model
- Replies with HTML summary text and the video thumbnail
- Optional allowlist by Telegram user id / username
- `/status` pings the chat `/models` endpoint

## Requirements

- Python 3.11+
- A Telegram bot token from [@BotFather](https://t.me/BotFather)
- A local (or remote) OpenAI-compatible chat server (`POST /v1/chat/completions`)
- **yt-dlp** on `PATH` if you want subtitle fallback when captions are missing

Brought up against a local **gpt-oss-20b** stack; any compatible chat endpoint should work by changing `.env`.

## Setup

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
# edit .env — at least TELEGRAM_BOT_TOKEN and CHAT_*
```

```bash
python bot.py
```

Helpers:

```bash
bash kill.txt
bash restart.txt   # uses .venv and appends logs to /tmp/watcher.log
```

## Configuration

See `.env.example`.

| Variable | Purpose |
|---|---|
| `TELEGRAM_BOT_TOKEN` | Bot token |
| `ALLOWED_TELEGRAM_ID` / `ALLOWED_TELEGRAM_USERNAME` | Comma-separated allowlists. **Both empty = open to everyone** |
| `CHAT_BASE_URL` | OpenAI-compatible chat base URL |
| `CHAT_MODEL` | Model id your server expects |
| `TRANSCRIPT_LANGS` | Caption language priority (first match wins) |
| `MAX_TRANSCRIPT_CHARS` | Cap before summarizing very long videos |
| `SUMMARY_CHUNK_CHARS` | Chunk size for multi-pass summarization |

## Commands

| Command | Behavior |
|---|---|
| `/start` | Help |
| `/status` | Chat API up / down |

## Usage

Send any message containing a YouTube URL.

## Layout

```
youtube-summary-bot/
  bot.py
  youtube_util.py
  summarize.py
  .env.example
  requirements.txt
  kill.txt / restart.txt
```

## Notes

- Keep a **single** bot process per token; Telegram rejects concurrent `getUpdates` polling.
- Respect YouTube’s terms and the video’s caption availability; some videos have no usable subtitles.

## License

MIT — see [LICENSE](LICENSE).