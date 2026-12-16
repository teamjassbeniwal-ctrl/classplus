# video_utils.py
import asyncio
import logging
import os
import re
from pyrogram import Client

logger = logging.getLogger(__name__)

DEFAULT_HEADERS = {
    "Referer": "https://www.classplusapp.com/",
    "Origin": "https://www.classplusapp.com",
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                   "AppleWebKit/537.36 (KHTML, like Gecko) "
                   "Chrome/120.0.0.0 Safari/537.36"),
}


async def download_video(url, output_dir, filename, progress_callback=None,
                         headers=None):
    os.makedirs(output_dir, exist_ok=True)
    safe = re.sub(r'[^\w\s\-\.]', '_', filename).strip()[:80] or "video"
    hdrs = headers or DEFAULT_HEADERS
    if ".m3u8" in url.lower() or ".mpd" in url.lower():
        return await _nm3u8(url, output_dir, safe, hdrs, progress_callback)
    return await _ytdlp(url, output_dir, safe, hdrs, progress_callback)


async def _nm3u8(url, out, name, headers, cb):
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
            # Fallback to yt-dlp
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
        logger.error("N_m3u8DL-RE not installed")
        return await _ytdlp(url, out, name, headers, cb)


async def _ytdlp(url, out, name, headers, cb):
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


async def upload_to_telegram(bot: Client, chat_id: int, file_path: str,
                             caption: str = "") -> bool:
    try:
        if not os.path.exists(file_path):
            return False
        size_mb = os.path.getsize(file_path) / (1024 * 1024)
        ext = os.path.splitext(file_path)[1].lower()
        if size_mb > 1950:
            await bot.send_message(
                chat_id,
                f"⚠️ **File too large** ({size_mb:.0f}MB > 1950MB)\n"
                f"📄 `{caption}`\n\n"
                f"<blockquote>Telegram bots cannot upload >2GB.</blockquote>")
            return False
        logger.info(f"Uploading {os.path.basename(file_path)} ({size_mb:.1f}MB)")
        try:
            if ext in (".mp4", ".mkv", ".webm", ".mov"):
                await asyncio.wait_for(
                    bot.send_video(chat_id=chat_id, video=file_path,
                                   caption=caption[:1024],
                                   supports_streaming=True),
                    timeout=600,
                )
            else:
                await asyncio.wait_for(
                    bot.send_document(chat_id=chat_id, document=file_path,
                                      caption=caption[:1024]),
                    timeout=600,
                )
            return True
        except asyncio.TimeoutError:
            logger.error(f"Upload timeout: {file_path}")
            return False
    except Exception as e:
        logger.error(f"Upload failed: {e}")
        return False


async def download_file(url, output_dir, filename):
    import aiohttp
    try:
        os.makedirs(output_dir, exist_ok=True)
        path = os.path.join(output_dir, filename)
        timeout = aiohttp.ClientTimeout(total=600, sock_read=120)
        async with aiohttp.ClientSession(timeout=timeout) as s:
            async with s.get(url, headers={
                "User-Agent": DEFAULT_HEADERS["User-Agent"],
                "Referer": "https://web.classplusapp.com/",
                "Origin": "https://web.classplusapp.com",
            }) as r:
                if r.status != 200:
                    return None
                with open(path, "wb") as f:
                    async for chunk in r.content.iter_chunked(1024 * 1024):
                        f.write(chunk)
        return path
    except Exception as e:
        logger.error(f"download_file: {e}")
        return None
