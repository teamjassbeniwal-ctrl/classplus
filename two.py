# two.py - Classplus full working version (mobile headers + url param)
import asyncio
import json
import logging
import os
import re
import shutil
import time
import urllib.parse
import aiohttp
from pyrogram import Client, filters

from helpers import ask_user
from video_utils import download_video, download_file, upload_to_telegram

logger = logging.getLogger(__name__)
SEMAPHORE = asyncio.Semaphore(15)
DEFAULT_API = "https://api.classplusapp.com"
MAX_UPLOAD_MB = 2048
VIDEO_DELAY = 2.0
VIDEO_RETRY_DELAY = 3.0


class ProcessCancelledException(Exception):
    pass


def fmt_time(s):
    s = int(s)
    m, s = divmod(s, 60)
    h, m = divmod(m, 60)
    return f"{h:02d}h {m:02d}m {s:02d}s" if h else f"{m:02d}m {s:02d}s"


def parse_range(range_str, total):
    range_str = range_str.strip()
    if "-" in range_str:
        parts = range_str.split("-", 1)
        start = int(parts[0].strip()) - 1
        end = int(parts[1].strip())
    else:
        start = int(range_str) - 1
        end = start + 1
    start = max(0, start)
    end = min(total, end)
    return start, end


async def prompt(bot, m, editable, text, user_id):
    r = await ask_user(
        bot, m, editable,
        text + "\n\n<blockquote>❌ **/cancel to abort**</blockquote>",
        user_id,
    )
    if r is None or r.strip().lower() == "/cancel":
        await editable.edit("**Cancelled ❌**")
        raise ProcessCancelledException()
    return r.strip()


async def status(editable, task, cur, total, start, activity):
    pct = (cur / total * 100) if total else 0
    b = "▓" * int(pct // 10) + "░" * (10 - int(pct // 10))
    try:
        await editable.edit(
            f"<blockquote>⚙️ **{task}**</blockquote>\n\n"
            f"📊 [{b}] `{pct:.1f}%` ({cur}/{total})\n"
            f"📌 {activity}\n"
            f"⏱️ `{fmt_time(time.time() - start)}`"
        )
    except Exception:
        pass


def web_headers(token):
    return {
        "accept": "application/json, text/plain, */*",
        "accept-language": "en",
        "api-version": "52",
        "device-id": "157",
        "region": "IN",
        "origin": "https://web.classplusapp.com",
        "referer": "https://web.classplusapp.com/",
        "user-agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                       "AppleWebKit/537.36 (KHTML, like Gecko) "
                       "Chrome/159.0.0.0 Safari/537.36"),
        "sec-ch-ua": '"Google Chrome";v="159", "Not/A)Brand";v="8", "Chromium";v="159"',
        "sec-ch-ua-mobile": "?0",
        "sec-ch-ua-platform": '"Windows"',
        "sec-fetch-dest": "empty",
        "sec-fetch-mode": "cors",
        "sec-fetch-site": "same-site",
        "x-access-token": token,
    }


def mobile_headers(token):
    """Mobile app headers — required for jw-signed-url endpoint."""
    return {
        "Host": "api.classplusapp.com",
        "x-access-token": token,
        "user-agent": "Mobile-Android",
        "app-version": "1.4.37.1",
        "api-version": "18",
        "device-id": "5d0d17ac8b3c9f51",
        "device-details": "2848b866799971ca_2848b8667a33216c_SDK-30",
        "accept-encoding": "gzip",
    }


async def api_call(session, url, headers=None, data=None, method="GET"):
    async with SEMAPHORE:
        for attempt in range(3):
            try:
                if data is not None and method == "POST":
                    async with session.post(url, headers=headers, data=data) as r:
                        text = await r.text()
                else:
                    async with session.get(url, headers=headers) as r:
                        text = await r.text()
                try:
                    return json.loads(text)
                except json.JSONDecodeError:
                    mm = re.search(r'\{"status":', text, re.DOTALL)
                    if mm:
                        js = text[mm.start():]
                        ob = cb = 0
                        end = -1
                        for i, c in enumerate(js):
                            if c == '{':
                                ob += 1
                            elif c == '}':
                                cb += 1
                            if ob > 0 and ob == cb:
                                end = i + 1
                                break
                        if end != -1:
                            try:
                                return json.loads(js[:end])
                            except Exception:
                                pass
            except Exception as e:
                logger.debug(f"API {attempt + 1}: {e}")
            if attempt < 2:
                await asyncio.sleep(1.5 ** attempt)
    return None


def build_video_urls(item):
    """Construct possible video URLs from thumbnailUrl and vidKey."""
    urls = []
    thumbnail = item.get("thumbnailUrl") or ""
    vid_key = item.get("vidKey") or ""

    if thumbnail:
        base = thumbnail.rsplit("/", 1)[0]  # remove thumbnail.png
        # Try /media/ and /azure/media/
        urls.append(base + "/master.m3u8")
        urls.append(base.replace("/media/", "/azure/media/") + "/master.m3u8")
        urls.append(base + "/playlist.m3u8")
        urls.append(base.replace("/media/", "/azure/media/") + "/playlist.m3u8")

    if vid_key:
        # Try direct CDN patterns
        urls.append(f"https://akamai-cdn.classplusapp.com/azure/media/771331/cc/{vid_key}-z0/master.m3u8")
        urls.append(f"https://akamai-cdn.classplusapp.com/media/771331/cc/{vid_key}-z0/master.m3u8")

    # Deduplicate
    seen = set()
    unique = []
    for u in urls:
        if u not in seen:
            seen.add(u)
            unique.append(u)
    return unique


async def get_signed_video_url(session, token, content_hash_id, item, title=""):
    """Get signed .m3u8 URL — tries mobile headers + url param first (cpdown approach)."""
    # ⚡ Rate limit protection
    await asyncio.sleep(VIDEO_DELAY)

    # ---- Approach 1: ?url= with mobile headers (cpdown way) ----
    video_urls = build_video_urls(item)
    for raw_url in video_urls:
        enc = urllib.parse.quote(raw_url, safe="")
        url = f"{DEFAULT_API}/cams/uploader/video/jw-signed-url?url={enc}"

        for attempt in range(2):
            try:
                async with session.get(url, headers=mobile_headers(token)) as r:
                    status_code = r.status
                    text = await r.text()

                logger.info(f"[VIDEO-URL] {title[:40]} → status={status_code} "
                            f"len={len(text)} (attempt {attempt + 1}/2)")

                if status_code == 200:
                    try:
                        data = json.loads(text)
                    except json.JSONDecodeError:
                        logger.warning(f"[VIDEO-URL] JSON fail")
                        await asyncio.sleep(VIDEO_RETRY_DELAY)
                        continue

                    signed = data.get("url") or data.get("signedUrl")
                    if not signed and isinstance(data.get("data"), dict):
                        signed = data["data"].get("url")
                    if signed:
                        logger.info(f"[VIDEO-URL] ✅ {title[:40]}: {signed[:80]}...")
                        return signed

                # 500 — retry
                if status_code == 500:
                    logger.warning(f"[VIDEO-URL] 500, retry...")
                    await asyncio.sleep(VIDEO_RETRY_DELAY)
                    continue

                # Other error — try next URL
                break

            except Exception as e:
                logger.exception(f"[VIDEO-URL] Exception: {e}")
                await asyncio.sleep(VIDEO_RETRY_DELAY)

    # ---- Approach 2: ?contentId= with web headers (fallback) ----
    if content_hash_id:
        enc = urllib.parse.quote(content_hash_id, safe="")
        url = f"{DEFAULT_API}/cams/uploader/video/jw-signed-url?contentId={enc}"

        for attempt in range(2):
            try:
                async with session.get(url, headers=web_headers(token)) as r:
                    status_code = r.status
                    text = await r.text()

                logger.info(f"[VIDEO-CID] {title[:40]} → status={status_code} "
                            f"len={len(text)} (attempt {attempt + 1}/2)")

                if status_code == 200:
                    try:
                        data = json.loads(text)
                    except json.JSONDecodeError:
                        await asyncio.sleep(VIDEO_RETRY_DELAY)
                        continue

                    signed = data.get("url") or data.get("signedUrl")
                    if not signed and isinstance(data.get("data"), dict):
                        signed = data["data"].get("url")
                    if signed:
                        logger.info(f"[VIDEO-CID] ✅ {title[:40]}: {signed[:80]}...")
                        return signed

                if status_code == 500:
                    await asyncio.sleep(VIDEO_RETRY_DELAY)
                    continue

                break

            except Exception as e:
                logger.exception(f"[VIDEO-CID] Exception: {e}")
                await asyncio.sleep(VIDEO_RETRY_DELAY)

    logger.warning(f"[VIDEO] ❌ All approaches failed: {title[:60]}")
    return None


async def fetch_folder_content(session, headers, course_id, folder_id):
    url = (f"{DEFAULT_API}/v2/course/content/get"
           f"?courseId={course_id}&folderId={folder_id}&storeContentEvent=false")
    r = await api_call(session, url, headers=headers)
    if not r:
        return []
    data = r.get("data")
    if isinstance(data, dict):
        cc = data.get("courseContent")
        if isinstance(cc, list):
            return cc
    if isinstance(data, list):
        return data
    return []


async def fetch_root_content(session, headers, course_id):
    url = (f"{DEFAULT_API}/v2/course/content/get"
           f"?courseId={course_id}&storeContentEvent=false")
    r = await api_call(session, url, headers=headers)
    if not r:
        return []
    data = r.get("data")
    if isinstance(data, dict):
        cc = data.get("courseContent")
        if isinstance(cc, list):
            return cc
    if isinstance(data, list):
        return data
    return []


async def walk_content(session, token, course_id, items, prefix, all_items):
    headers = web_headers(token)
    for item in items:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or item.get("title") or "Untitled")
        title = (prefix + " - " if prefix else "") + name
        ct = item.get("contentType")

        if ct == 1:
            folder_id = item.get("id")
            if folder_id:
                logger.info(f"Entering folder: {title} (id={folder_id})")
                sub = await fetch_folder_content(
                    session, headers, course_id, folder_id)
                await walk_content(
                    session, token, course_id, sub, title, all_items)

        elif ct == 2:
            if item.get("drmProtected") == 1:
                logger.warning(f"DRM video skipped: {title}")
                continue
            content_hash = item.get("contentHashId")
            if content_hash or item.get("thumbnailUrl"):
                signed = await get_signed_video_url(
                    session, token, content_hash, item, title=title)
                if signed:
                    all_items.append((title, signed, "video"))
                    continue
            logger.warning(f"No signed URL: {title}")

        elif ct == 3:
            pdf_url = item.get("url")
            if pdf_url and pdf_url.startswith("http"):
                all_items.append((title, pdf_url, "pdf"))

        elif ct == 4:
            continue


async def download_and_send(bot, m, editable, items, user_id, start_time):
    total = len(items)
    ok = fail = 0
    tmp = f"downloads/cp_{user_id}_{int(time.time())}"
    os.makedirs(tmp, exist_ok=True)
    try:
        for idx, (title, url, kind) in enumerate(items, 1):
            safe = re.sub(r'[^\w\s\-\.]', '_', title).strip()[:80] or f"item_{idx}"
            await status(editable, f"Download {idx}/{total}",
                         idx - 1, total, start_time, f"⬇️ `{safe}`")
            if kind == "video":
                local = await download_video(url, tmp, safe)
            else:
                local = await download_file(url, tmp, safe + ".pdf")
            if not local:
                fail += 1
                continue
            try:
                await editable.edit(f"⬆️ **Uploading {idx}/{total}**\n📄 `{safe}`")
            except Exception:
                pass
            uploaded = await upload_to_telegram(bot, m.chat.id, local,
                                                caption=f"**{title}**")
            if uploaded:
                ok += 1
            else:
                fail += 1
            try:
                os.remove(local)
            except Exception:
                pass
        try:
            await editable.edit(
                f"✅ **Complete!**\n\n"
                f"📤 Sent: `{ok}`\n"
                f"❌ Failed: `{fail}`\n"
                f"⏱️ `{fmt_time(time.time() - start_time)}`\n\n"
                f"<blockquote>Max size: 2GB (direct upload)</blockquote>"
            )
        except Exception:
            pass
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


async def process_cpwp(bot, m, user_id):
    editable = await m.reply_text("**Wait initializing... ⏳**")
    try:
        async with aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=120)) as session:
            token = await prompt(
                bot, m, editable,
                "**Paste your Classplus `x-access-token`**\n\n"
                "<blockquote>Browser → web.classplusapp.com login → "
                "F12 → Network → any API request → Headers → "
                "`x-access-token` copy karo (eyJ... se shuru)</blockquote>",
                user_id,
            )
            token = token.strip()

            course_id = await prompt(
                bot, m, editable,
                "**Enter Course ID**\n\n"
                "<blockquote>URL me: `web.classplusapp.com/store/course/872509/...` "
                "→ Course ID = `872509`</blockquote>",
                user_id,
            )
            course_id = course_id.strip()

            headers = web_headers(token)
            start_time = time.time()

            await status(editable, f"Extracting `{course_id}`",
                         0, 1, start_time, "Fetching root content...")

            all_items = []
            root = await fetch_root_content(session, headers, course_id)
            if root:
                logger.info(f"Root content: {len(root)} items")
                await status(editable, f"Extracting `{course_id}`",
                             1, 2, start_time,
                             f"Walking {len(root)} root items...")
                await walk_content(
                    session, token, course_id, root, "", all_items)

            if not all_items:
                await editable.edit(
                    "**No content found ❌**\n"
                    "Course empty ya token expired."
                )
                return

            videos = sum(1 for _, _, k in all_items if k == "video")
            pdfs = sum(1 for _, _, k in all_items if k == "pdf")
            total = len(all_items)

            extra = ""
            if videos == 0:
                extra = ("\n⚠️ **No videos found** — "
                         "jw-signed-url failing. Logs check karo.")

            choice = await prompt(
                bot, m, editable,
                f"**Found:**\n🎬 Videos: `{videos}`\n📄 PDFs: `{pdfs}`\n"
                f"📦 Total: `{total}`{extra}\n\n"
                f"**What to do?**\n"
                f"**1.** 📥 Download & send (all)\n"
                f"**2.** 📝 Only .txt links\n"
                f"**3.** 📄 TXT se range download (1-10, 23-66...)",
                user_id,
            )

            if choice == "1":
                await download_and_send(bot, m, editable, all_items,
                                        user_id, start_time)

            elif choice == "2":
                safe_cname = re.sub(r'[^\w\-]', '_', f"course_{course_id}")[:40]
                txt = f"{user_id}_{safe_cname}.txt"
                with open(txt, "w", encoding="utf-8") as f:
                    for t, u, _ in all_items:
                        f.write(f"{t}: {u}\n")
                await m.reply_document(
                    txt, caption=f"**Course {course_id}**\n{total} links")
                try:
                    os.remove(txt)
                except Exception:
                    pass
                try:
                    await editable.delete()
                except Exception:
                    pass

            elif choice == "3":
                safe_cname = re.sub(r'[^\w\-]', '_', f"course_{course_id}")[:40]
                txt = f"{user_id}_{safe_cname}.txt"
                with open(txt, "w", encoding="utf-8") as f:
                    for t, u, _ in all_items:
                        f.write(f"{t}: {u}\n")
                await m.reply_document(
                    txt,
                    caption=f"**Course {course_id}**\n{total} links\n\n"
                            f"<blockquote>Range bhejo (jaise `1-10` ya `23-66`)</blockquote>",
                )
                try:
                    os.remove(txt)
                except Exception:
                    pass

                range_str = await prompt(
                    bot, m, editable,
                    f"**Range bhejo** (1-{total})\n\n"
                    f"Examples:\n"
                    f"• `1-10` → pehle 10 files\n"
                    f"• `23-66` → 23 se 66 tak\n"
                    f"• `5` → sirf 5th file\n"
                    f"• `1-{total}` → saari files",
                    user_id,
                )
                try:
                    start, end = parse_range(range_str, total)
                except (ValueError, IndexError):
                    await editable.edit(
                        "**❌ Galat range format**\n"
                        "Example: `1-10` ya `23-66`"
                    )
                    return

                if start >= end:
                    await editable.edit(
                        f"**❌ Empty range**\n"
                        f"`{range_str}` → koi file nahi\n"
                        f"Valid: `1-{total}`"
                    )
                    return

                selected = all_items[start:end]
                await editable.edit(
                    f"**📥 Downloading {len(selected)} files**\n\n"
                    f"📊 **Range:** `{start + 1}-{end}` / `{total}`\n"
                    f"⏱️ `{fmt_time(time.time() - start_time)}`"
                )
                await download_and_send(
                    bot, m, editable, selected,
                    user_id, start_time)

            else:
                await editable.edit("**❌ Invalid choice. Send 1, 2, or 3.**")

    except ProcessCancelledException:
        pass
    except Exception as e:
        logger.exception("Classplus error:")
        try:
            await editable.edit(f"**Error:** `{e}`")
        except Exception:
            pass


def register_cpwp_handlers(bot: Client):
    @bot.on_callback_query(filters.regex("^cpwp$"))
    async def cpwp_cb(client: Client, cb):
        await cb.answer()
        asyncio.create_task(
            process_cpwp(client, cb.message, cb.from_user.id)
)
