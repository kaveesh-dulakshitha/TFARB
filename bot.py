import asyncio
import json
import logging
import os
import re
import shutil
import tempfile
import uuid
from pathlib import Path

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

BOT_TOKEN = os.environ["BOT_TOKEN"]
ALLOWED_USER_ID = int(os.environ["ALLOWED_USER_ID"])

# In-memory job store: job_id -> dict(input_path, work_dir, original_name, streams)
JOBS: dict[str, dict] = {}


def sanitize_filename(name: str) -> str:
    name = Path(name).name
    return re.sub(r"[^A-Za-z0-9._-]", "_", name) or "video.mkv"


async def run_cmd(args: list[str]) -> tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await proc.communicate()
    return (
        proc.returncode,
        stdout.decode("utf-8", errors="replace"),
        stderr.decode("utf-8", errors="replace"),
    )


async def probe_audio_streams(file_path: Path) -> list[dict]:
    code, out, err = await run_cmd(
        [
            "ffprobe",
            "-v",
            "quiet",
            "-print_format",
            "json",
            "-show_streams",
            "-select_streams",
            "a",
            str(file_path),
        ]
    )
    if code != 0:
        raise RuntimeError(f"ffprobe failed: {err}")
    data = json.loads(out)
    return data.get("streams", [])


def cleanup_job(job_id: str) -> None:
    job = JOBS.pop(job_id, None)
    if job:
        shutil.rmtree(job["work_dir"], ignore_errors=True)


async def handle_media(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    msg = update.effective_message
    if not user or not msg or user.id != ALLOWED_USER_ID:
        return

    media = msg.video or msg.document
    if not media:
        return

    if msg.document and media.mime_type and not media.mime_type.startswith("video/"):
        if not (media.file_name or "").lower().endswith((".mkv", ".mp4", ".avi", ".mov", ".webm")):
            return

    raw_name = getattr(media, "file_name", None) or f"video_{media.file_unique_id}.mp4"
    safe_name = sanitize_filename(raw_name)

    status_msg = await msg.reply_text("⏳ File එක download කරමින් පවතී...")

    work_dir = Path(tempfile.mkdtemp(prefix="tg_audio_"))
    input_path = work_dir / safe_name

    try:
        tg_file = await context.bot.get_file(media.file_id)
        await tg_file.download_to_drive(custom_path=str(input_path))

        await status_msg.edit_text("🔍 Audio tracks scan කරමින් පවතී...")
        audio_streams = await probe_audio_streams(input_path)

        if not audio_streams:
            shutil.rmtree(work_dir, ignore_errors=True)
            await status_msg.edit_text("❌ මේ file එකේ audio tracks හමුවුණේ නැහැ.")
            return

        job_id = uuid.uuid4().hex[:10]
        JOBS[job_id] = {
            "input_path": input_path,
            "work_dir": work_dir,
            "original_name": safe_name,
            "streams": audio_streams,
        }

        keyboard = []
        lines = [f"🎬 <b>{safe_name}</b>\nතියාගන්න අවශ්‍ය Audio Track එක තෝරන්න:\n"]

        for idx, stream in enumerate(audio_streams):
            tags = stream.get("tags") or {}
            lang = tags.get("language", "und")
            title = tags.get("title", "")
            codec = stream.get("codec_name", "?")
            channels = stream.get("channels", "?")
            label = f"Track {idx + 1}: {lang} ({codec}, {channels}ch)"
            if title:
                label += f" - {title}"
            lines.append(f"• {label}")
            keyboard.append(
                [InlineKeyboardButton(f"✅ {label[:55]}", callback_data=f"keep:{job_id}:{idx}")]
            )

        keyboard.append([InlineKeyboardButton("❌ Cancel", callback_data=f"cancel:{job_id}")])

        await status_msg.edit_text(
            "\n".join(lines),
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(keyboard),
        )

    except Exception as exc:
        shutil.rmtree(work_dir, ignore_errors=True)
        logger.exception("Failed handling media")
        await status_msg.edit_text(f"⚠️ Error: {exc}")


async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    user = update.effective_user
    if not query or not user or user.id != ALLOWED_USER_ID:
        return

    await query.answer()
    data = query.data or ""
    parts = data.split(":")

    if len(parts) == 2 and parts[0] == "cancel":
        cleanup_job(parts[1])
        await query.edit_message_text("🗑 Cancel කළා, temp files clean කළා.")
        return

    if len(parts) != 3 or parts[0] != "keep":
        return

    _, job_id, idx_str = parts
    job = JOBS.get(job_id)
    if not job:
        await query.edit_message_text("⚠️ Job එක expire වෙලා. File එක ආයෙත් එවන්න.")
        return

    audio_idx = int(idx_str)
    input_path: Path = job["input_path"]
    work_dir: Path = job["work_dir"]
    orig_name: str = job["original_name"]
    out_ext = input_path.suffix if input_path.suffix else ".mkv"
    output_path = work_dir / f"{input_path.stem}_single_audio{out_ext}"

    await query.edit_message_text(f"⚙️ Audio Track {audio_idx + 1} පමණක් තියාගෙන copy කරමින් පවතී...")

    cmd = [
        "ffmpeg",
        "-y",
        "-i",
        str(input_path),
        "-map",
        "0:v?",
        "-map",
        f"0:a:{audio_idx}",
        "-map",
        "0:s?",
        "-map",
        "0:t?",
        "-c",
        "copy",
        str(output_path),
    ]

    try:
        code, _, err = await run_cmd(cmd)
        if code != 0 or not output_path.exists():
            await query.edit_message_text(f"❌ ffmpeg failed:\n<code>{err[-800:]}</code>", parse_mode="HTML")
            return

        await query.edit_message_text("📤 Output file එක Telegram වෙත upload කරමින් පවතී...")

        with output_path.open("rb") as f:
            await query.message.reply_document(
                document=f,
                filename=output_path.name,
                caption=f"✅ Audio Track {audio_idx + 1} පමණක් සහිතයි: {orig_name}",
            )

        await query.edit_message_text("✅ Done! Temp files delete කළා.")
    finally:
        cleanup_job(job_id)


def main() -> None:
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)

    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(MessageHandler(filters.VIDEO | filters.Document.ALL, handle_media))
    app.add_handler(CallbackQueryHandler(handle_callback))
    app.run_polling(allowed_updates=["message", "callback_query"])


if __name__ == "__main__":
    main()
