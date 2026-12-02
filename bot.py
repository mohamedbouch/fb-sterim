import os
import asyncio
import logging
import subprocess
import tempfile
import shutil
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse

from dotenv import load_dotenv
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    ConversationHandler,
    CallbackQueryHandler,
    ContextTypes,
    filters,
)

load_dotenv()
BOT_TOKEN = os.getenv("BOT_TOKEN")

# ================== الإعدادات القابلة للتعديل ==================
VIDEO_BITRATE = os.getenv("VIDEO_BITRATE", "2500k")
AUDIO_BITRATE = os.getenv("AUDIO_BITRATE", "128k")
FFMPEG_PRESET = os.getenv("FFMPEG_PRESET", "veryfast")
RETRY_DELAY = max(3, int(os.getenv("RETRY_DELAY", "8")))
LOGO_WIDTH = max(40, int(os.getenv("LOGO_WIDTH", "150")))
MAX_SOURCES = max(1, int(os.getenv("MAX_SOURCES", "10")))

# 🎙️ فلتر صوت رقيق (نبرة ناعمة، تخفيض الباس، رفع الوضوح)
VOICE_FILTERS = os.getenv(
    "VOICE_FILTERS",
    "highpass=f=120,"
    "equalizer=f=300:t=q:w=1:g=-3,"
    "equalizer=f=3000:t=q:w=1:g=3,"
    "equalizer=f=8000:t=q:w=1:g=2,"
    "treble=g=3:f=6000,"
    "volume=0.95"
)

# 🔁 إعدادات إعادة محاولة البِت تلقائيًا
BITRATE_STEP = max(100, int(os.getenv("BITRATE_STEP", "300")))          # kbps
MIN_VIDEO_BITRATE = max(500, int(os.getenv("MIN_VIDEO_BITRATE", "800")))  # kbps
MAX_BITRATE_RETRIES = max(1, int(os.getenv("MAX_BITRATE_RETRIES", "5")))

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger("moud_stream_bot")

# حالات المحادثة
WAIT_STREAM_KEY, WAIT_SOURCES, WAIT_LOGO, CONFIRM = range(4)

# تخزين عمليات البث في الذاكرة (لكل مستخدم)
active_streams: dict[int, dict] = {}

ALLOWED_SCHEMES = {
    "http", "https", "rtmp", "rtmps", "rtmpt", "rtmpe",
    "rtsp", "rtsps", "udp", "srt", "ftp", "mmsh",
}
STATIC_FILE_EXTENSIONS = {"mp4", "mkv", "mov", "webm", "avi"}

# 🎨 ألوان الأزرار (خريفية)
BTN_COLOR_CONFIRM = os.getenv("BTN_COLOR_CONFIRM", "green")   # أخضر خريفي
BTN_COLOR_CANCEL = os.getenv("BTN_COLOR_CANCEL", "red")


# ================== دوال مساعدة ==================
def is_valid_url(url: str) -> bool:
    try:
        parsed = urlparse(url.strip())
        return parsed.scheme.lower() in ALLOWED_SCHEMES and bool(parsed.netloc)
    except Exception:
        return False


def detect_format(url: str) -> str:
    path = urlparse(url).path.lower()
    suffix = Path(path).suffix.lstrip(".")
    return suffix.upper() if suffix else "AUTO"


def parse_sources(text: str) -> tuple[list[str], list[str]]:
    """كل رابط في سطر مستقل. يعيد الروابط الصحيحة والأخطاء."""
    candidates = [line.strip() for line in text.splitlines() if line.strip()]
    valid, invalid = [], []
    for item in candidates:
        if is_valid_url(item):
            if item not in valid:
                valid.append(item)
        else:
            invalid.append(item)
    return valid[:MAX_SOURCES], invalid


def cleanup_temp_file(path: str | None) -> None:
    if path:
        try:
            os.remove(path)
        except FileNotFoundError:
            pass
        except OSError:
            logger.warning("Could not remove temporary file: %s", path)


def _parse_kbps(value: str) -> int:
    v = value.strip().lower()
    if v.endswith("k"):
        return int(float(v[:-1]))
    if v.endswith("m"):
        return int(float(v[:-1]) * 1000)
    return int(float(v))


def _format_kbps(kbps: int) -> str:
    return f"{max(kbps, MIN_VIDEO_BITRATE)}k"


def lower_bitrate(current: str) -> str:
    """يخفض البِت خطوة واحدة حتى الحد الأدنى."""
    kbps = _parse_kbps(current) - BITRATE_STEP
    return _format_kbps(kbps)


def is_bitrate_error(log_path: str) -> bool:
    """يفحص سجل FFmpeg للبحث عن أخطاء متعلقة بالبِت أو الشبكة."""
    try:
        with open(log_path, "r", encoding="utf-8", errors="replace") as f:
            tail = f.readlines()[-100:]
        text = "".join(tail).lower()
        keywords = (
            "bitrate", "bit rate", "bandwidth", "too high",
            "invalid argument", "broken pipe", "connection reset",
            "rtmp", "network is unreachable", "i/o error",
            "cannot open connection", "failed to connect",
        )
        return any(k in text for k in keywords)
    except Exception:
        return False


# ================== أوامر FFmpeg ==================
def build_ffmpeg_command(
    source: str,
    target: str,
    logo_path: str | None,
    video_bitrate: str | None = None,
) -> list[str]:
    vbitrate = video_bitrate or VIDEO_BITRATE
    cmd = ["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "warning"]

    # خيارات إعادة الاتصال لمصادر HTTP/HTTPS
    if urlparse(source).scheme.lower() in {"http", "https"}:
        cmd += [
            "-rw_timeout", "15000000",
            "-reconnect", "1",
            "-reconnect_streamed", "1",
            "-reconnect_delay_max", "10",
        ]

    # الملفات المسجلة تُقرأ بسرعة الوقت الحقيقي
    ext = Path(urlparse(source).path).suffix.lower().lstrip(".")
    if ext in STATIC_FILE_EXTENSIONS:
        cmd += ["-re"]

    cmd += ["-i", source]

    if logo_path:
        # الشعار في أعلى يمين الصورة
        cmd += ["-loop", "1", "-framerate", "25", "-i", logo_path]
        cmd += [
            "-filter_complex",
            f"[1:v]scale={LOGO_WIDTH}:-1[logo];[0:v][logo]overlay=W-w-24:24:format=auto[v]",
            "-map", "[v]",
            "-map", "0:a:0?",
        ]
    else:
        cmd += ["-map", "0:v:0", "-map", "0:a:0?"]

    cmd += [
        "-c:v", "libx264",
        "-preset", FFMPEG_PRESET,
        "-tune", "zerolatency",
        "-b:v", vbitrate,
        "-maxrate", vbitrate,
        "-bufsize", "5000k",
        "-pix_fmt", "yuv420p",
        "-g", "50",
        # 🎙️ فلتر الصوت الرقيق
        "-af", VOICE_FILTERS,
        "-c:a", "aac",
        "-b:a", AUDIO_BITRATE,
        "-ar", "44100",
        "-ac", "2",
        "-max_muxing_queue_size", "1024",
        "-f", "flv",
        target,
    ]
    return cmd


def start_ffmpeg(
    source: str,
    target: str,
    logo_path: str | None,
    log_path: str,
    video_bitrate: str | None = None,
):
    cmd = build_ffmpeg_command(source, target, logo_path, video_bitrate)
    with open(log_path, "a", encoding="utf-8", errors="replace") as log_file:
        log_file.write(
            f"\n\n===== {datetime.now().isoformat()} | "
            f"SOURCE: {source} | BITRATE: {video_bitrate or VIDEO_BITRATE} =====\n"
        )
        log_file.flush()
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=log_file,
            stderr=subprocess.STDOUT,
        )
    return proc


async def notify(context: ContextTypes.DEFAULT_TYPE, chat_id: int, message: str):
    try:
        await context.bot.send_message(chat_id=chat_id, text=message)
    except Exception:
        logger.exception("Could not send Telegram notification")


# ================== الأوامر ==================
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "🎥 بوت البث المباشر إلى Facebook\n\n"
        "/stream - إعداد بث جديد\n"
        "/stop - إيقاف البث\n"
        "/status - حالة البث\n"
        "/cancel - إلغاء الإعداد الحالي\n\n"
        "يمكنك إدخال عدة روابط احتياطية، رابطاً في كل سطر، وإرسال شعار اختياري.\n"
        "🎙️ الصوت يُحسَّن تلقائيًا لنبرة رقيقة.\n"
        "🔁 البِت يُخفَّض تلقائيًا إذا فشل الاتصال."
    )


async def stream_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    current = active_streams.get(user_id)
    if current and current.get("running"):
        await update.message.reply_text("⚠️ لديك بث نشط أو تتم إعادة محاولته. أرسل /stop أولاً.")
        return ConversationHandler.END

    context.user_data.clear()
    await update.message.reply_text(
        "🔑 أرسل مفتاح البث (Stream Key) من Facebook Live Producer.\n"
        "لا تشارك هذا المفتاح مع أي شخص."
    )
    return WAIT_STREAM_KEY


async def receive_key(update: Update, context: ContextTypes.DEFAULT_TYPE):
    key = (update.message.text or "").strip()
    if len(key) < 6 or any(ch.isspace() for ch in key):
        await update.message.reply_text("❌ المفتاح يبدو غير صالح. أرسله مرة أخرى.")
        return WAIT_STREAM_KEY

    context.user_data["stream_key"] = key
    await update.message.reply_text(
        "🔗 أرسل روابط المصادر، رابطاً واحداً في كل سطر.\n\n"
        "يدعم FFmpeg صيغاً مثل M3U8 وTS وMPD وMP4 وMKV وFLV وRTMP.\n"
        f"الحد الأقصى: {MAX_SOURCES} روابط.\n"
        "إذا تعطل مصدر، سينتقل البوت إلى الرابط التالي تلقائياً."
    )
    return WAIT_SOURCES


async def receive_sources(update: Update, context: ContextTypes.DEFAULT_TYPE):
    sources, invalid = parse_sources(update.message.text or "")
    if not sources:
        await update.message.reply_text(
            "❌ لم أجد رابطاً صالحاً. أرسل رابطاً يبدأ ببروتوكول مدعوم مثل https:// أو rtmp://."
        )
        return WAIT_SOURCES

    context.user_data["sources"] = sources
    invalid_note = f"\n\nتم تجاهل {len(invalid)} رابط غير صالح." if invalid else ""
    await update.message.reply_text(
        f"✅ تم قبول {len(sources)} مصدر/مصادر.{invalid_note}\n\n"
        "🖼️ أرسل صورة الشعار كصورة أو كملف PNG/JPG،\n"
        "أو أرسل /skip_logo للمتابعة بدون شعار."
    )
    return WAIT_LOGO


async def receive_logo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.message
    suffix = ".jpg"
    try:
        if message.photo:
            telegram_file = await message.photo[-1].get_file()
            suffix = ".jpg"
        elif message.document and (message.document.mime_type or "").lower() in {"image/jpeg", "image/png"}:
            telegram_file = await message.document.get_file()
            suffix = ".png" if message.document.mime_type == "image/png" else ".jpg"
        else:
            await message.reply_text("❌ أرسل صورة JPG أو PNG، أو استخدم /skip_logo.")
            return WAIT_LOGO

        fd, logo_path = tempfile.mkstemp(prefix="moud_logo_", suffix=suffix)
        os.close(fd)
        await telegram_file.download_to_drive(custom_path=logo_path)
        context.user_data["logo_path"] = logo_path
        await show_confirmation(message, context)
        return CONFIRM
    except Exception:
        logger.exception("Logo download failed")
        await message.reply_text(
            "❌ تعذر تحميل الشعار. حاول إرسال صورة أخرى أو استخدم /skip_logo."
        )
        return WAIT_LOGO


async def skip_logo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data["logo_path"] = None
    await show_confirmation(update.message, context)
    return CONFIRM


async def show_confirmation(message, context: ContextTypes.DEFAULT_TYPE):
    sources = context.user_data["sources"]
    key = context.user_data["stream_key"]
    logo = "نعم" if context.user_data.get("logo_path") else "لا"
    source_lines = []
    for index, source in enumerate(sources, 1):
        source_lines.append(f"{index}. {detect_format(source)} — {source[:85]}")

    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton(
            "✅ تأكيد وبدء البث",
            callback_data="start_stream",
            color=BTN_COLOR_CONFIRM,   # 🎨 أخضر خريفي
        )],
        [InlineKeyboardButton(
            "❌ إلغاء",
            callback_data="cancel_stream",
            color=BTN_COLOR_CANCEL,
        )],
    ])
    await message.reply_text(
        "📋 تأكيد إعداد البث\n\n"
        f"🔑 المفتاح: {key[:5]}…{key[-4:]}\n"
        f"📡 عدد المصادر: {len(sources)}\n"
        f"🖼️ إضافة شعار: {logo}\n\n"
        + "\n".join(source_lines)
        + "\n\nهل تريد بدء البث؟",
        reply_markup=keyboard,
    )


async def confirm(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    user_id = query.from_user.id

    if query.data == "cancel_stream":
        cleanup_temp_file(context.user_data.get("logo_path"))
        context.user_data.clear()
        await query.edit_message_text("❌ تم إلغاء إعداد البث.")
        return ConversationHandler.END

    if not shutil.which("ffmpeg"):
        await query.edit_message_text("❌ FFmpeg غير مثبت في Railway. ثبّته عبر Dockerfile المرفق.")
        cleanup_temp_file(context.user_data.get("logo_path"))
        return ConversationHandler.END

    sources = context.user_data["sources"]
    key = context.user_data["stream_key"]
    logo_path = context.user_data.get("logo_path")
    target = f"rtmps://live-api-s.facebook.com:443/rtmp/{key}"
    log_fd, log_path = tempfile.mkstemp(prefix="moud_ffmpeg_", suffix=".log")
    os.close(log_fd)

    stop_event = asyncio.Event()
    data = {
        "running": True,
        "stop_event": stop_event,
        "proc": None,
        "started": datetime.now(),
        "sources": sources,
        "source_index": 0,
        "current_source": None,
        "attempts": 0,
        "logo_path": logo_path,
        "target": target,
        "log": log_path,
        "chat_id": query.message.chat_id,
        "video_bitrate": VIDEO_BITRATE,      # 🆕 البِت الحالي
        "bitrate_retries": 0,                 # 🆕 عدد مرات خفض البِت
    }
    active_streams[user_id] = data

    await query.edit_message_text(
        "🚀 تم استلام الإعدادات. بدأت محاولة تشغيل البث.\n"
        "سأراقب FFmpeg وأعيد المحاولة أو أبدّل المصدر تلقائياً عند الفشل.\n"
        "🔁 سأخفض البِت تلقائياً إذا واجهت أخطاء اتصال.\n\n"
        "استخدم /status لمعرفة الحالة أو /stop للإيقاف."
    )
    data["watch_task"] = asyncio.create_task(_watch_stream(user_id, data, context))
    context.user_data.clear()
    return ConversationHandler.END


async def _watch_stream(user_id: int, data: dict, context: ContextTypes.DEFAULT_TYPE):
    sources = data["sources"]
    last_notice = 0.0
    try:
        while not data["stop_event"].is_set():
            index = data["source_index"] % len(sources)
            source = sources[index]
            data["current_source"] = source
            data["attempts"] += 1
            attempt = data["attempts"]

            try:
                proc = start_ffmpeg(
                    source,
                    data["target"],
                    data["logo_path"],
                    data["log"],
                    data["video_bitrate"],
                )
                data["proc"] = proc
                logger.info(
                    "Started FFmpeg for user %s, source %s, attempt %s, bitrate %s",
                    user_id, index + 1, attempt, data["video_bitrate"],
                )
                return_code = await asyncio.to_thread(proc.wait)
            except FileNotFoundError:
                await notify(context, data["chat_id"], "❌ لم يتم العثور على FFmpeg. تحقق من إعداد Railway.")
                break
            except Exception as exc:
                logger.exception("FFmpeg launch/wait error")
                return_code = -1
                await notify(
                    context, data["chat_id"],
                    f"⚠️ تعذر تشغيل المصدر رقم {index + 1}: {str(exc)[:180]}",
                )

            data["proc"] = None
            if data["stop_event"].is_set():
                break

            logger.warning("FFmpeg stopped for user %s with code %s", user_id, return_code)

            # 🔁 إعادة محاولة البِت تلقائيًا
            if return_code != 0 and is_bitrate_error(data["log"]):
                if data["bitrate_retries"] < MAX_BITRATE_RETRIES:
                    old_br = data["video_bitrate"]
                    new_br = lower_bitrate(old_br)
                    if new_br != old_br:
                        data["video_bitrate"] = new_br
                        data["bitrate_retries"] += 1
                        await notify(
                            context, data["chat_id"],
                            f"📉 تم رصد خطأ في البِت. خفضت الجودة تلقائيًا من "
                            f"{old_br} إلى {new_br} وأعيد المحاولة "
                            f"({data['bitrate_retries']}/{MAX_BITRATE_RETRIES})."
                        )
                        await asyncio.sleep(RETRY_DELAY)
                        continue

            next_index = (index + 1) % len(sources)
            data["source_index"] = next_index
            next_label = f"المصدر {next_index + 1} من {len(sources)}"
            if time.monotonic() - last_notice >= 60:
                await notify(
                    context, data["chat_id"],
                    f"⚠️ توقف المصدر الحالي (رمز الخروج: {return_code}).\n"
                    f"🔄 سأحاول {next_label} بعد {RETRY_DELAY} ثوانٍ، مع استمرار إعادة المحاولة تلقائياً."
                )
                last_notice = time.monotonic()

            try:
                await asyncio.wait_for(data["stop_event"].wait(), timeout=RETRY_DELAY)
            except asyncio.TimeoutError:
                pass
    finally:
        proc = data.get("proc")
        if proc and proc.poll() is None:
            try:
                proc.terminate()
                await asyncio.to_thread(proc.wait, 8)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        data["proc"] = None
        data["running"] = False
        cleanup_temp_file(data.get("logo_path"))
        logger.info("Stream watcher ended for user %s", user_id)


async def stop(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    data = active_streams.get(user_id)
    if not data or not data.get("running"):
        await update.message.reply_text("ℹ️ لا يوجد بث نشط.")
        return

    data["stop_event"].set()
    proc = data.get("proc")
    if proc and proc.poll() is None:
        try:
            proc.terminate()
            try:
                await asyncio.wait_for(asyncio.to_thread(proc.wait, 8), timeout=9)
            except (subprocess.TimeoutExpired, asyncio.TimeoutError):
                proc.kill()
        except Exception:
            logger.exception("Could not stop FFmpeg")
            try:
                proc.kill()
            except Exception:
                pass

    await update.message.reply_text("🛑 تم طلب إيقاف البث. لن تتم إعادة تشغيله تلقائياً.")


async def status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    data = active_streams.get(user_id)
    if not data or not data.get("running"):
        await update.message.reply_text("📴 لا يوجد بث نشط حالياً.")
        return

    elapsed = datetime.now() - data["started"]
    mins, secs = divmod(int(elapsed.total_seconds()), 60)
    proc = data.get("proc")
    if proc and proc.poll() is None:
        state = "🟢 FFmpeg يعمل"
    else:
        state = "🟠 انتظار إعادة المحاولة / تبديل المصدر"

    source = data.get("current_source") or "لم يبدأ بعد"
    source_number = data.get("source_index", 0) + 1
    await update.message.reply_text(
        "📡 حالة البث\n\n"
        f"{state}\n"
        f"⏱ المدة منذ البدء: {mins}د {secs}ث\n"
        f"🔁 عدد المحاولات: {data.get('attempts', 0)}\n"
        f"📚 المصدر الحالي: {source_number}/{len(data['sources'])}\n"
        f"🎚 البِت الحالي: {data.get('video_bitrate', VIDEO_BITRATE)}\n"
        f"📉 مرات خفض البِت: {data.get('bitrate_retries', 0)}/{MAX_BITRATE_RETRIES}\n"
        f"🔗 الرابط: {source[:180]}\n"
        f"🖼️ الشعار: {'مفعّل' if data.get('logo_path') else 'غير مفعّل'}"
    )


async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    cleanup_temp_file(context.user_data.get("logo_path"))
    context.user_data.clear()
    await update.message.reply_text("❌ تم إلغاء الإعداد.")
    return ConversationHandler.END


def main():
    if not BOT_TOKEN:
        raise SystemExit("BOT_TOKEN غير موجود في متغيرات Railway!")
    if not shutil.which("ffmpeg"):
        logger.warning("FFmpeg is not installed. Install it using the provided Dockerfile.")

    app = Application.builder().token(BOT_TOKEN).build()
    conv = ConversationHandler(
        entry_points=[CommandHandler("stream", stream_start)],
        states={
            WAIT_STREAM_KEY: [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_key)],
            WAIT_SOURCES: [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_sources)],
            WAIT_LOGO: [
                MessageHandler(filters.PHOTO | filters.Document.IMAGE, receive_logo),
                CommandHandler("skip_logo", skip_logo),
            ],
            CONFIRM: [CallbackQueryHandler(confirm, pattern="^(start_stream|cancel_stream)$")],
        },
        fallbacks=[CommandHandler("cancel", cancel)],
        allow_reentry=True,
    )

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("stop", stop))
    app.add_handler(CommandHandler("status", status))
    app.add_handler(conv)

    logger.info("MOUD streaming bot is running")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
