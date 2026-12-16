# video_utils.py - 2GB direct upload, no splitting
import asyncio
import logging
import os
import re
from pyrogram import Client

logger = logging.getLogger(__name__)

# ══════════════════════════════════════════════════════════════
# SIZE LIMITS
# ══════════════════════════════════════════════════════════════
SIZE_LIMIT: int = 2 * 1024**3   # 2GB max — direct upload, no split

VIDEO_EXTS = (".mp4", ".mkv", ".webm", ".mov", ".avi", ".flv", ".ts", ".m4v")

DEFAULT_HEADERS = {
    "Referer": "https://web.classplusapp.com/",
    "Origin": "https://web.classplusapp.com",
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                   "AppleWebKit/537.36 (KHTML, like Gecko) "
                   "Chrome/159.0.0.0 Safari/537.36"),
}


async def download_video(url, output_dir, filename, progress_callback=None,
                         headers=None):
    """Download video from m3u8/mpd/mp4 URL."""
    os.makedirs(output_dir, exist_ok=True)
    safe = re.sub(r'[^\w\s\-\.]', '_', filename).strip()[:80] or "video"
    hdrs = headers or DEFAULT_HEADERS
    if ".m3u8" in url.lower() or ".mpd" in url.lower():
        return await _nm3u8(url, output_dir, safe, hdrs, progress_callback)
    return await _ytdlp(url, output_dir, safe, hdrs, progress_callback)


async def _nm3u8(url, out, name, headers, cb):
    """Download with N_m3u8DL-RE."""
    cmd = ["N_m3u8DL-RE", url, "--save-dir", out, "--save-name", name,
           "--auto-select", "--mux-after-done", "format=mkv",
           "--no-log", "--thread-count", "16",
           "--download-retry-count", "5",
           "--http-request-timeout", "30"]
    for k, v in headers.items():
        cmd.extend(["--header", f"{k}: {v}"])
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT)
        last = -1.0
        async for line in proc.stdout:
            text = line.decode(errors="ignore").strip()
            m = re.search(r'(\d+\.\d+)%', text)
            if m and cb:
                pct = float(m.group(1))
                if abs(pct - last) >= 1.0:
                    last = pct
                    try:
                        await cb(pct, text)
                    except Exception:
                        pass
        await proc.wait()
        if proc.returncode != 0:
            return await _ytdlp(url, out, name, headers, cb)
        for ext in (".mkv", ".mp4"):
            p = os.path.join(out, name + ext)
            if os.path.exists(p):
                return p
        for f in os.listdir(out):
            if name in f:
                return os.path.join(out, f)
        return None
    except FileNotFoundError:
        logger.error("N_m3u8DL-RE not installed, falling back to yt-dlp")
        return await _ytdlp(url, out, name, headers, cb)


async def _ytdlp(url, out, name, headers, cb):
    """Download with yt-dlp."""
    cmd = ["yt-dlp", url, "-o", os.path.join(out, name + ".%(ext)s"),
           "--no-playlist", "--newline",
           "--socket-timeout", "30",
           "--retries", "5",
           "--fragment-retries", "10"]
    for k, v in headers.items():
        cmd.extend(["--add-header", f"{k}:{v}"])
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT)
        async for line in proc.stdout:
            text = line.decode(errors="ignore").strip()
            m = re.search(r'(\d+\.\d+)%', text)
            if m and cb:
                try:
                    await cb(float(m.group(1)), text)
                except Exception:
                    pass
        await proc.wait()
        if proc.returncode != 0:
            return None
        for f in os.listdir(out):
            if name in f and not f.endswith((".part", ".ytdl")):
                return os.path.join(out, f)
        return None
    except FileNotFoundError:
        logger.error("yt-dlp not installed")
        return None


async def download_file(url, output_dir, filename):
    """Download direct file (PDF, image, etc.)."""
    import aiohttp
    try:
        os.makedirs(output_dir, exist_ok=True)
        path = os.path.join(output_dir, filename)
        timeout = aiohttp.ClientTimeout(total=600, sock_read=120)
        async with aiohttp.ClientSession(timeout=timeout) as s:
            async with s.get(url, headers=DEFAULT_HEADERS) as r:
                if r.status != 200:
                    logger.error(f"HTTP {r.status} for {url[:80]}")
                    return None
                with open(path, "wb") as f:
                    async for chunk in r.content.iter_chunked(1024 * 1024):
                        f.write(chunk)
        return path
    except Exception as e:
        logger.error(f"download_file error: {e}")
        return None


async def upload_to_telegram(bot: Client, chat_id: int, file_path: str,
                             caption: str = "") -> bool:
    """
    Direct full-file upload up to 2GB — NO splitting.
    - Videos → send_video (streamable)
    - Other files → send_document
    - 3 retry attempts with 30-min timeout each
    """
    try:
        if not os.path.exists(file_path):
            return False

        size = os.path.getsize(file_path)
        size_mb = size / (1024 * 1024)
        size_gb = size / (1024**3)
        name = os.path.basename(file_path)
        ext = os.path.splitext(file_path)[1].lower()
        is_video = ext in VIDEO_EXTS

        # Hard limit check — > 2GB reject
        if size > SIZE_LIMIT:
            await bot.send_message(
                chat_id,
                f"⚠️ **File too large**\n\n"
                f"📄 `{name}`\n"
                f"📦 Size: `{size_gb:.2f}GB`\n"
                f"🚫 Limit: `2.00GB`\n\n"
                f"<blockquote>Telegram bot limit is 2GB</blockquote>"
            )
            return False

        logger.info(f"⬆️ Uploading {name} ({size_mb:.1f}MB) — direct, no split")

        # 3 retry attempts
        for attempt in range(3):
            try:
                if is_video:
                    await asyncio.wait_for(
                        bot.send_video(
                            chat_id=chat_id,
                            video=file_path,
                            caption=caption[:1024],
                            supports_streaming=True,
                            file_name=name,
                        ),
                        timeout=1800,   # 30 minutes for 2GB
                    )
                else:
                    await asyncio.wait_for(
                        bot.send_document(
                            chat_id=chat_id,
                            document=file_path,
                            caption=caption[:1024],
                            file_name=name,
                        ),
                        timeout=1800,
                    )
                logger.info(f"✅ Uploaded {name} ({size_mb:.1f}MB)")
                return True

            except asyncio.TimeoutError:
                logger.warning(
                    f"Upload timeout attempt {attempt + 1}/3: {name} "
                    f"({size_mb:.1f}MB)"
                )
                await asyncio.sleep(5)

            except Exception as e:
                err = str(e)
                logger.error(
                    f"Upload error attempt {attempt + 1}/3 for {name}: {err}"
                )
                # If 50MB limit error — don't retry, no point
                if ("413" in err or "too big" in err.lower()
                        or "file is too large" in err.lower()):
                    await bot.send_message(
                        chat_id,
                        f"⚠️ **Upload failed — file too large for this bot**\n\n"
                        f"📄 `{name}`\n"
                        f"📦 Size: `{size_mb:.1f}MB`\n\n"
                        f"<blockquote>Bot may not have Telegram Premium. "
                        f"Max 50MB without Premium.</blockquote>"
                    )
                    return False
                await asyncio.sleep(5)

        logger.error(f"❌ Upload failed after 3 attempts: {name}")
        return False

    except Exception as e:
        logger.error(f"upload_to_telegram error: {e}")
        return False
