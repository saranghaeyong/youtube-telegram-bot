
import os
import re
import time
import queue
import shutil
import tempfile
import threading
import html
import secrets
from urllib.parse import urlparse

from flask import Flask, request, abort, jsonify
import telebot
from telebot import types
import yt_dlp

TOKEN = os.environ["BOT_TOKEN"]
SECRET = os.environ["WEBHOOK_SECRET"]
PUBLIC_URL = os.environ.get("RENDER_EXTERNAL_URL", "").rstrip("/")

MAX_SIZE = 45_000_000
MAX_DURATION = 20 * 60
COOLDOWN = 120

bot = telebot.TeleBot(TOKEN, threaded=False)
app = Flask(__name__)

tasks = queue.Queue(maxsize=50)
active = set()
last_used = {}
links = {}
lock = threading.Lock()


def valid_url(url):
    host = (urlparse(url).hostname or "").lower()
    return (
        host == "youtube.com"
        or host.endswith(".youtube.com")
        or host == "youtu.be"
    )


def find_url(text):
    for url in re.findall(r"https?://[^\s<>]+", text or ""):
        url = url.rstrip(".,!?)]}")
        if valid_url(url):
            return url
    return None


@bot.message_handler(commands=["start", "help"])
def start(message):
    bot.reply_to(
        message,
        "🎬 Welcome to YouTube Video Downloader!\n\n"
        "Send a YouTube video link.\n"
        "Choose 480p, 720p or 1080p.\n\n"
        "⚠️ Telegram upload safety limit: 45 MB.\n"
        "Maximum video duration: 20 minutes.\n\n"
        "Only download content you own or have permission to download."
    )


@bot.message_handler(content_types=["text"])
def receive(message):
    url = find_url(message.text)

    if not url:
        bot.reply_to(
            message,
            "❌ Please send a valid YouTube video link."
        )
        return

    status = bot.reply_to(message, "🔍 Checking video...")

    try:
        options = {
            "quiet": True,
            "no_warnings": True,
            "skip_download": True,
            "noplaylist": True,
            "socket_timeout": 20
        }

        with yt_dlp.YoutubeDL(options) as ydl:
            info = ydl.extract_info(url, download=False)

        if info.get("_type") == "playlist":
            bot.edit_message_text(
                "Please send one video link, not a playlist.",
                message.chat.id,
                status.message_id
            )
            return

        if info.get("duration") and info["duration"] > MAX_DURATION:
            bot.edit_message_text(
                "⏱️ Video exceeds the 20-minute limit.",
                message.chat.id,
                status.message_id
            )
            return

        title = html.escape(
            (info.get("title") or "YouTube Video")[:120]
        )

        # Create short callback IDs
        key = secrets.token_hex(4)

        with lock:
            links[key] = url

            # Prevent unlimited link storage
            if len(links) > 500:
                links.clear()
                links[key] = url

        keyboard = types.InlineKeyboardMarkup(row_width=3)

        keyboard.add(
            types.InlineKeyboardButton(
                "480p",
                callback_data=f"dl|480|{key}"
            ),
            types.InlineKeyboardButton(
                "720p",
                callback_data=f"dl|720|{key}"
            ),
            types.InlineKeyboardButton(
                "1080p",
                callback_data=f"dl|1080|{key}"
            )
        )

        bot.edit_message_text(
            f"🎬 <b>{title}</b>\n\nChoose video quality:",
            message.chat.id,
            status.message_id,
            reply_markup=keyboard,
            parse_mode="HTML"
        )

    except Exception as e:
        print("Info error:", repr(e), flush=True)
        bot.edit_message_text(
            "❌ Could not read this video. Try another link.",
            message.chat.id,
            status.message_id
        )


@bot.callback_query_handler(
    func=lambda c: c.data.startswith("dl|")
)
def select_quality(call):

    try:
        _, quality, key = call.data.split("|", 2)
        height = int(quality)

        with lock:
            url = links.get(key)

        if height not in (480, 720, 1080):
            raise ValueError()

        if not url or not valid_url(url):
            raise ValueError()

    except Exception:
        bot.answer_callback_query(
            call.id,
            "Link expired. Send the video link again."
        )
        return

    uid = call.from_user.id
    now = time.time()

    with lock:
        if uid in active:
            bot.answer_callback_query(
                call.id,
                "Your download is already running."
            )
            return

        remaining = COOLDOWN - (
            now - last_used.get(uid, 0)
        )

        if remaining > 0:
            bot.answer_callback_query(
                call.id,
                f"Wait {int(remaining)} seconds."
            )
            return

        active.add(uid)
        last_used[uid] = now

    bot.answer_callback_query(
        call.id,
        f"Starting {height}p download..."
    )

    try:
        bot.edit_message_text(
            f"⏳ Downloading {height}p video...",
            call.message.chat.id,
            call.message.message_id
        )

        tasks.put_nowait(
            (call.message.chat.id, uid, url, height)
        )

    except queue.Full:
        with lock:
            active.discard(uid)

        bot.send_message(
            call.message.chat.id,
            "Server busy. Try again later."
        )


def download_video(chat_id, uid, url, height):

    folder = tempfile.mkdtemp(prefix="ytbot_")

    try:

        def check_size(data):
            if data.get("status") == "downloading":
                downloaded = data.get("downloaded_bytes", 0)

                if downloaded > MAX_SIZE:
                    raise yt_dlp.utils.DownloadError(
                        "File too large"
                    )

        options = {
            "format": (
                f"bv*[height<={height}]+ba/"
                f"b[height<={height}]"
            ),
            "outtmpl": folder + "/%(id)s.%(ext)s",
            "merge_output_format": "mp4",
            "noplaylist": True,
            "quiet": True,
            "no_warnings": True,
            "socket_timeout": 25,
            "retries": 2,
            "max_filesize": MAX_SIZE,
            "progress_hooks": [check_size]
        }

        with yt_dlp.YoutubeDL(options) as ydl:
            info = ydl.extract_info(
                url,
                download=True
            )

        files = [
            os.path.join(folder, f)
            for f in os.listdir(folder)
            if os.path.isfile(os.path.join(folder, f))
            and not f.endswith((".part", ".ytdl"))
        ]

        if not files:
            raise Exception("No video file created")

        path = max(files, key=os.path.getsize)
        size = os.path.getsize(path)

        if size > MAX_SIZE:
            bot.send_message(
                chat_id,
                "❌ Video exceeds Telegram's upload limit. "
                "Try a lower quality."
            )
            return

        bot.send_message(
            chat_id,
            f"📤 Sending {height}p video..."
        )

        with open(path, "rb") as video:
            bot.send_video(
                chat_id,
                video,
                caption=(
                    f"✅ {(info.get('title') or 'Video')[:150]}\n"
                    f"Quality: {height}p"
                ),
                supports_streaming=True,
                timeout=120
            )

    except Exception as e:
        print("Download error:", repr(e), flush=True)

        bot.send_message(
            chat_id,
            "❌ Download failed or video is too large. "
            "Try another quality or video."
        )

    finally:
        shutil.rmtree(folder, ignore_errors=True)

        with lock:
            active.discard(uid)


def worker():

    while True:
        chat_id, uid, url, height = tasks.get()

        try:
            download_video(
                chat_id,
                uid,
                url,
                height
            )

        except Exception as e:
            print("Worker error:", repr(e), flush=True)

        finally:
            tasks.task_done()


threading.Thread(
    target=worker,
    daemon=True
).start()


@app.get("/")
def home():
    return "YouTube Downloader Bot is running!"


@app.get("/health")
def health():
    return jsonify(
        status="ok",
        queued=tasks.qsize()
    )


@app.post("/webhook")
def webhook():

    if request.headers.get(
        "X-Telegram-Bot-Api-Secret-Token"
    ) != SECRET:
        abort(403)

    data = request.get_json(silent=True)

    if not data:
        abort(400)

    try:
        update = types.Update.de_json(data)
        bot.process_new_updates([update])

    except Exception as e:
        print("Webhook error:", repr(e), flush=True)
        return jsonify(ok=False), 500

    return jsonify(ok=True)


if not PUBLIC_URL:
    raise RuntimeError(
        "RENDER_EXTERNAL_URL is missing"
    )

bot.set_webhook(
    url=f"{PUBLIC_URL}/webhook",
    secret_token=SECRET,
    allowed_updates=["message", "callback_query"]
)
