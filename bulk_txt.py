# bulk_txt.py - Range-based bulk downloader for .txt files
import asyncio
import logging
import os
import re
import shutil
import time
from pyrogram import Client, filters
from pyrogram.types import Message

from helpers import ask_user
from video_utils import download_video, download_file, upload_to_telegram

logger = logging.getLogger(__name__)
MAX_UPLOAD_MB = 100
SEMAPHORE = asyncio.Semaphore(5)  # 5 concurrent downloads


async def prompt(bot, m, editable, text, user_id):
    r = await ask_user(bot, m, editable, text, user_id)
    if r is None or r.strip().lower() == "/cancel":
        await editable.edit("**Cancelled ❌**")
        raise Exception("cancelled")
    return r.strip()


async def parse_txt_urls(file_path):
    """TXT file se URLs nikaalo. Format: 'Title: URL' ya sirf 'URL'."""
    urls = []
    with open(file_path, "r", encoding="utf-8", errors="ignore") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            # Format: "Title: https://..."
            if ":" in line and line.split(":", 1)[1].strip().startswith("http"):
                title, url = line.split(":", 1)
                urls.append((title.strip(), url.strip()))
            elif line.startswith("http"):
                # Sirf URL hai — filename URL se nikaalo
                name = os.path.basename(line.split("?")[0]) or f"file_{len(urls)+1}"
                urls.append((name, line))
    return urls


def parse_range(range_str, total):
    """'1-10' ya '23-66' ya '5' ko (start, end) index mein badlo (0-based)."""
    range_str = range_str.strip()
    if "-" in range_str:
        parts = range_str.split("-")
        start = int(parts[0].strip()) - 1
        end = int(parts[1].strip())  # inclusive
    else:
        start = int(range_str) - 1
        end = start + 1
    start = max(0, start)
    end = min(total, end)
    return start, end


async def bulk_download_from_txt(bot, m, user_id):
    editable = await m.reply_text("**📄 TXT file bhejo (URLs ke saath)**")
    try:
        # File ka wait karo
        file_msg = await bot.listen(chat_id=m.chat.id, filters=filters.user(user_id), timeout=120)
        if not file_msg.document:
            await editable.edit("**❌ Document file bhejo (.txt)**")
            return

        txt_path = await file_msg.download(file_name=f"bulk_{user_id}.txt")
        await file_msg.delete(True)

        urls = await parse_txt_urls(txt_path)
        if not urls:
            await editable.edit("**❌ TXT mein koi URL nahi mila**")
            return

        total = len(urls)
        await editable.edit(
            f"**✅ {total} URLs mile**\n\n"
            f"**Range bhejo** (jaise `1-10` ya `23-66`)\n"
            f"<blockquote>Sirf selected URLs download honge</blockquote>"
        )

        range_str = await prompt(bot, m, editable,
                                 "**Range bhejo (e.g. 1-10):**", user_id)
        try:
            start, end = parse_range(range_str, total)
        except ValueError:
            await editable.edit("**❌ Galat range format**")
            return

        selected = urls[start:end]
        if not selected:
            await editable.edit("**❌ Range empty hai**")
            return

        await editable.edit(
            f"**📥 Downloading {len(selected)} files**\n"
            f"**Range:** `{start+1}-{end}` / `{total}`"
        )

        tmp_dir = f"downloads/bulk_{user_id}_{int(time.time())}"
        os.makedirs(tmp_dir, exist_ok=True)
        ok = fail = skipped = 0
        start_time = time.time()

        async def download_one(idx, title, url):
            nonlocal ok, fail, skipped
            async with SEMAPHORE:
                safe = re.sub(r'[^\w\s\-\.]', '_', title).strip()[:80] or f"file_{idx}"
                try:
                    if ".m3u8" in url.lower() or ".mpd" in url.lower():
                        local = await download_video(url, tmp_dir, safe)
                    else:
                        local = await download_file(url, tmp_dir, safe)
                    if not local:
                        fail += 1
                        return
                    size_mb = os.path.getsize(local) / (1024 * 1024)
                    if size_mb > MAX_UPLOAD_MB:
                        skipped += 1
                        os.remove(local)
                        return
                    uploaded = await upload_to_telegram(
                        bot, m.chat.id, local, caption=f"**{title}**")
                    if uploaded:
                        ok += 1
                    else:
                        fail += 1
                    try:
                        os.remove(local)
                    except Exception:
                        pass
                except Exception as e:
                    logger.error(f"Bulk error {title}: {e}")
                    fail += 1

        tasks = [download_one(i + 1, t, u) for i, (t, u) in enumerate(selected)]
        await asyncio.gather(*tasks)

        shutil.rmtree(tmp_dir, ignore_errors=True)
        elapsed = int(time.time() - start_time)
        await editable.edit(
            f"**✅ Bulk Complete!**\n\n"
            f"📤 Sent: `{ok}`\n"
            f"❌ Failed: `{fail}`\n"
            f"⏭️ Skipped: `{skipped}` (>{MAX_UPLOAD_MB}MB)\n"
            f"⏱️ `{elapsed // 60}m {elapsed % 60}s`"
        )
    except Exception as e:
        logger.exception("Bulk error:")
        try:
            await editable.edit(f"**Error:** `{e}`")
        except Exception:
            pass


def register_bulk_handler(bot: Client):
    @bot.on_message(filters.command(["bulk"]))
    async def bulk_cmd(client: Client, message: Message):
        asyncio.create_task(bulk_download_from_txt(client, message, message.from_user.id))
