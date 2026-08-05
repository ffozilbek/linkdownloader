import asyncio
import base64
import logging
import os
import re
import uuid
from pathlib import Path

from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart, Command
from aiogram.types import (
    BotCommand,
    CallbackQuery,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from dotenv import load_dotenv

import yt_dlp

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN")
COOKIES_FILE = os.getenv("COOKIES_FILE", "")
COOKIES_BROWSER = os.getenv("COOKIES_FROM_BROWSER", "")
COOKIES_BASE64 = os.getenv("COOKIES_BASE64", "")

DOWNLOAD_DIR = Path("downloads")
DOWNLOAD_DIR.mkdir(exist_ok=True)

# ---------------------------------------------------------------------------
# Decode COOKIES_BASE64 → /tmp/cookies.txt on startup (for Railway)
# ---------------------------------------------------------------------------
RUNTIME_COOKIES: str = ""

if COOKIES_BASE64:
    _cookies_path = Path("/tmp/cookies.txt")
    try:
        _cookies_path.write_bytes(base64.b64decode(COOKIES_BASE64))
        RUNTIME_COOKIES = str(_cookies_path)
        logging.info("Cookies decoded from COOKIES_BASE64 → %s", RUNTIME_COOKIES)
    except Exception as _e:
        logging.warning("Failed to decode COOKIES_BASE64: %s", _e)
elif COOKIES_FILE and Path(COOKIES_FILE).exists():
    RUNTIME_COOKIES = COOKIES_FILE
    logging.info("Using cookies file: %s", RUNTIME_COOKIES)

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()

YOUTUBE_RE = re.compile(
    r"(https?://)?(www\.)?"
    r"(youtube\.com/(watch\?v=|shorts/|embed/)|youtu\.be/)[\w\-]+"
)
INSTAGRAM_RE = re.compile(
    r"(https?://)?(www\.)?instagram\.com/(p|reel|tv)/[\w\-]+"
)

# url_key -> {"url": str, "title": str, "platform": str}
pending: dict[str, dict] = {}

MAX_BYTES = 50 * 1024 * 1024  # 50 MB

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def detect_platform(url: str) -> str | None:
    if YOUTUBE_RE.search(url):
        return "youtube"
    if INSTAGRAM_RE.search(url):
        return "instagram"
    return None


def fmt_duration(seconds: int) -> str:
    seconds = int(seconds or 0)
    m, s = divmod(seconds, 60)
    h, m = divmod(m, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def safe_filename(title: str, ext: str, max_len: int = 60) -> str:
    sanitized = re.sub(r'[\\/*?:"<>|]', "", title).strip()
    sanitized = re.sub(r"\s+", " ", sanitized)
    return f"{sanitized[:max_len]}.{ext}"


def clean_error(msg: str) -> str:
    msg = re.sub(r"^(ERROR:\s*)+", "", str(msg)).strip()
    if "Sign in to confirm" in msg:
        return "❌ YouTube is blocking the download. Try again in a moment."
    if "Video unavailable" in msg:
        return "❌ This video is unavailable or private."
    if "empty media response" in msg or "login required" in msg.lower():
        return (
            "❌ Instagram requires you to be logged in to download this.\n\n"
            "Fix: export your Instagram cookies as <code>cookies.txt</code> "
            "and place it in the bot folder. Use the <b>Get cookies.txt LOCALLY</b> "
            "Chrome extension on instagram.com while logged in."
        )
    if "This content is not available" in msg:
        return "❌ This content requires a login. Private content is not supported."
    return msg[:300]

# ---------------------------------------------------------------------------
# Keyboards
# ---------------------------------------------------------------------------

def kb_youtube_format(url_key: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="🎵 MP3", callback_data=f"fmt:{url_key}:mp3"),
        InlineKeyboardButton(text="🎬 MP4", callback_data=f"fmt:{url_key}:mp4"),
    ]])


def kb_instagram(url_key: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="📥 Download MP4", callback_data=f"dl:{url_key}:mp4:0"),
    ]])


def kb_quality_mp3(url_key: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="128 kbps", callback_data=f"dl:{url_key}:mp3:128"),
        InlineKeyboardButton(text="192 kbps", callback_data=f"dl:{url_key}:mp3:192"),
        InlineKeyboardButton(text="320 kbps", callback_data=f"dl:{url_key}:mp3:320"),
    ]])


def kb_quality_mp4(url_key: str) -> InlineKeyboardMarkup:
    buttons = [
        InlineKeyboardButton(text=f"{h}p", callback_data=f"dl:{url_key}:mp4:{h}")
        for h in [360, 480, 720, 1080]
    ]
    rows = [buttons[i:i+2] for i in range(0, len(buttons), 2)]
    return InlineKeyboardMarkup(inline_keyboard=rows)

# ---------------------------------------------------------------------------
# Handlers
# ---------------------------------------------------------------------------

@dp.message(CommandStart())
async def cmd_start(message: Message) -> None:
    await message.answer(
        "👋 Hello! Send me a video link and I'll download it.\n\n"
        "Supported platforms:\n"
        "▶️ <b>YouTube</b> — MP3 or MP4 with quality selection\n"
        "📸 <b>Instagram</b> — Reels, posts, IGTV as MP4\n\n"
        "Type /help for more info.",
        parse_mode="HTML",
    )


@dp.message(Command("help"))
async def cmd_help(message: Message) -> None:
    await message.answer(
        "ℹ️ <b>How to use this bot</b>\n\n"
        "<b>YouTube</b>\n"
        "1. Paste a YouTube link\n"
        "2. Pick MP3 or MP4\n"
        "3. Choose quality\n\n"
        "<b>Instagram</b>\n"
        "1. Paste a Reel, post, or IGTV link\n"
        "2. Tap Download MP4\n\n"
        "<b>Limits</b>\n"
        "• Max file size: 50 MB (Telegram limit)\n"
        "• Private/login-required content is not supported",
        parse_mode="HTML",
    )


@dp.message(F.text)
async def handle_url(message: Message) -> None:
    url = message.text.strip()
    platform = detect_platform(url)

    if not platform:
        await message.answer("⚠️ Please send a YouTube or Instagram URL.")
        return

    status = await message.answer("🔍 Fetching video info...")

    try:
        info = await asyncio.get_event_loop().run_in_executor(
            None, lambda: _get_info(url, platform)
        )
    except Exception as exc:
        logging.exception("Failed to fetch info for %s", url)
        await status.edit_text(f"❌ {clean_error(exc)}", parse_mode="HTML")
        return

    title = info.get("title") or info.get("description") or "Video"
    title = title.splitlines()[0]
    duration = fmt_duration(info.get("duration", 0))

    url_key = uuid.uuid4().hex[:10]
    pending[url_key] = {"url": url, "title": title, "platform": platform}

    if platform == "instagram":
        await status.edit_text(
            f"📸 <b>{title[:200]}</b>\n\nReady to download:",
            reply_markup=kb_instagram(url_key),
            parse_mode="HTML",
        )
    else:
        await status.edit_text(
            f"🎬 <b>{title}</b>\n⏱ {duration}\n\nChoose a format:",
            reply_markup=kb_youtube_format(url_key),
            parse_mode="HTML",
        )


@dp.callback_query(F.data.regexp(r"^fmt:[a-f0-9]+:(mp3|mp4)$"))
async def handle_format(callback: CallbackQuery) -> None:
    _, url_key, fmt = callback.data.split(":")
    session = pending.get(url_key)

    if not session:
        await callback.answer("⏰ Session expired — send the URL again.", show_alert=True)
        return

    await callback.answer()

    if fmt == "mp3":
        await callback.message.edit_text(
            f"🎵 <b>{session['title']}</b>\n\nChoose audio quality:",
            reply_markup=kb_quality_mp3(url_key),
            parse_mode="HTML",
        )
    else:
        await callback.message.edit_text(
            f"🎬 <b>{session['title']}</b>\n\nChoose video quality:",
            reply_markup=kb_quality_mp4(url_key),
            parse_mode="HTML",
        )


@dp.callback_query(F.data.regexp(r"^dl:[a-f0-9]+:(mp3|mp4):\d+$"))
async def handle_download(callback: CallbackQuery) -> None:
    _, url_key, fmt, quality = callback.data.split(":")
    quality = int(quality)
    session = pending.pop(url_key, None)

    if not session:
        await callback.answer("⏰ Session expired — send the URL again.", show_alert=True)
        return

    await callback.answer()

    if fmt == "mp3":
        label = f"{quality} kbps"
    elif quality:
        label = f"{quality}p"
    else:
        label = "best quality"

    status = await callback.message.edit_text(
        f"⏳ Downloading <b>{session['title'][:100]}</b> ({label})...",
        parse_mode="HTML",
    )

    stem = DOWNLOAD_DIR / url_key
    file_path: Path | None = None

    try:
        ydl_opts = _build_opts(fmt, quality, stem, session["platform"])
        await asyncio.get_event_loop().run_in_executor(
            None, lambda: _yt_download(session["url"], ydl_opts)
        )

        candidates = sorted(DOWNLOAD_DIR.glob(f"{url_key}.*"))
        if not candidates:
            raise RuntimeError("Downloaded file not found.")

        file_path = candidates[0]
        size_mb = file_path.stat().st_size / 1024 / 1024

        if file_path.stat().st_size > MAX_BYTES:
            await status.edit_text(
                f"⚠️ File is <b>{size_mb:.1f} MB</b> — Telegram's limit is 50 MB.\n"
                "Try a lower quality or use MP3.",
                parse_mode="HTML",
            )
            return

        await status.edit_text("📤 Uploading...")

        filename = safe_filename(session["title"], fmt)
        input_file = FSInputFile(file_path, filename=filename)

        if fmt == "mp3":
            await callback.message.answer_audio(input_file, title=session["title"])
        else:
            await callback.message.answer_video(input_file, supports_streaming=True)

        await status.delete()

    except yt_dlp.utils.DownloadError as exc:
        await status.edit_text(f"❌ {clean_error(exc)}", parse_mode="HTML")
    except Exception as exc:
        await status.edit_text(f"❌ Something went wrong: {clean_error(exc)}", parse_mode="HTML")
    finally:
        if file_path and file_path.exists():
            file_path.unlink(missing_ok=True)

# ---------------------------------------------------------------------------
# yt-dlp helpers
# ---------------------------------------------------------------------------

def _base_opts(platform: str = "youtube") -> dict:
    opts = {
        "quiet": True,
        "no_warnings": True,
    }

    if platform == "youtube":
        opts["extractor_args"] = {"youtube": {"player_client": ["android", "web"]}}

    # Cookies priority: COOKIES_BASE64 (decoded to /tmp) > COOKIES_FILE > COOKIES_BROWSER
    if RUNTIME_COOKIES:
        opts["cookiefile"] = RUNTIME_COOKIES
    elif COOKIES_BROWSER:
        opts["cookiesfrombrowser"] = (COOKIES_BROWSER,)

    return opts


def _get_info(url: str, platform: str) -> dict:
    opts = _base_opts(platform)
    opts["skip_download"] = True
    with yt_dlp.YoutubeDL(opts) as ydl:
        return ydl.extract_info(url, download=False)


def _build_opts(fmt: str, quality: int, stem: Path, platform: str) -> dict:
    base = _base_opts(platform)
    base["outtmpl"] = str(stem) + ".%(ext)s"

    if fmt == "mp3":
        base.update({
            "format": "bestaudio/best",
            "postprocessors": [{
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": str(quality),
            }],
        })
    else:
        if quality:
            fmt_str = (
                f"bestvideo[height<={quality}][ext=mp4]+bestaudio"
                f"/bestvideo[height<={quality}]+bestaudio"
                f"/best[height<={quality}]/best"
            )
        else:
            fmt_str = "bestvideo[ext=mp4]+bestaudio/bestvideo+bestaudio/best"

        base.update({
            "format": fmt_str,
            "merge_output_format": "mp4",
        })

    return base


def _yt_download(url: str, opts: dict) -> None:
    with yt_dlp.YoutubeDL(opts) as ydl:
        ydl.download([url])

# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

async def main() -> None:
    await bot.set_my_commands([
        BotCommand(command="start", description="Welcome message"),
        BotCommand(command="help", description="How to use this bot"),
    ])
    me = await bot.get_me()
    logging.info("Bot @%s is running and ready to receive messages.", me.username)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())