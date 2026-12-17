# two.py - Classplus with adaptive rate limit handling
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
SEMAPHORE = asyncio.Semaphore(5)
DEFAULT_API = "https://api.classplusapp.com"
MAX_UPLOAD_MB = 2048

# Rate limit config
BASE_DELAY = 2.0           # normal delay between videos
BATCH_DELAY = 5.0          # extra delay every 10 videos
RATE_LIMIT_WAIT = 30.0     # wait when 500 hit
MAX_CONSECUTIVE_500 = 3    # after 3 consecutive 500 → long wait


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
        "accept-encoding": "gzip, deflate, br, zstd",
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


async def get_signed_video_url(session, token, content_hash_id, item,
                                title="", org_id="771331", rate_state=None):
    """Get signed .m3u8 URL with adaptive rate limit."""
    if not content_hash_id:
        return None

    if rate_state is None:
        rate_state = {"consecutive_500": 0, "total_200": 0, "total_500": 0,
                      "total_skipped": 0}

    # Extra delay every 10 videos
    if rate_state["total_200"] > 0 and rate_state["total_200"] % 10 == 0:
        logger.info(f"[RATE] Batch delay {BATCH_DELAY}s after "
                    f"{rate_state['total_200']} videos")
        await asyncio.sleep(BATCH_DELAY)
    else:
        await asyncio.sleep(BASE_DELAY)

    enc = urllib.parse.quote(content_hash_id, safe="")
    url = f"{DEFAULT_API}/cams/uploader/video/jw-signed-url?contentId={enc}"

    for attempt in range(2):
        try:
            async with session.get(url, headers=web_headers(token)) as r:
                status_code = r.status
                text = await r.text()

            if status_code == 200:
                try:
                    data = json.loads(text)
                except json.JSONDecodeError:
                    await asyncio.sleep(2)
                    continue

                signed = data.get("url") or data.get("signedUrl")
                if not signed and isinstance(data.get("data"), dict):
                    signed = data["data"].get("url")
                if signed:
                    rate_state["consecutive_500"] = 0
                    rate_state["total_200"] += 1
                    logger.info(f"[VIDEO-CID] ✅ {title[:40]} "
                                f"(#{rate_state['total_200']})")
                    return signed

            # 500 → rate limit
            if status_code == 500:
                rate_state["consecutive_500"] += 1
                rate_state["total_500"] += 1
                logger.warning(f"[RATE] 500 #{rate_state['consecutive_500']} "
                               f"— waiting {RATE_LIMIT_WAIT}s")
                await asyncio.sleep(RATE_LIMIT_WAIT)

                # If 3 consecutive 500 → longer wait
                if rate_state["consecutive_500"] >= MAX_CONSECUTIVE_500:
                    logger.warning(f"[RATE] {MAX_CONSECUTIVE_500} consecutive "
                                   f"500 — waiting 60s")
                    await asyncio.sleep(60)
                    rate_state["consecutive_500"] = 0
                continue

            # Other status → skip
            break

        except Exception as e:
            logger.debug(f"[VIDEO-CID] Exception: {e}")
            await asyncio.sleep(3)

    rate_state["total_skipped"] += 1
    logger.warning(f"[VIDEO] ❌ Skipped: {title[:40]}")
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


async def walk_content(session, token, course_id, items, prefix, all_items,
                       org_id="771331", rate_state=None):
    if rate_state is None:
        rate_state = {"consecutive_500": 0, "total_200": 0, "total_500": 0,
                      "total_skipped": 0}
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
                sub = await fetch_folder_content(session, headers, course_id, folder_id)
                await walk_content(session, token, course_id, sub, title,
                                   all_items, org_id=org_id, rate_state=rate_state)
        elif ct == 2:
            if item.get("drmProtected") == 1:
                logger.warning(f"DRM video skipped: {title}")
                continue
            content_hash = item.get("contentHashId")
            if content_hash:
                signed = await get_signed_video_url(
                    session, token, content_hash, item, title=title,
                    org_id=org_id, rate_state=rate_state)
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
            local = await (download_video(url, tmp, safe) if kind == "video"
                           else download_file(url, tmp, safe + ".pdf"))
            if not local:
                fail += 1
                continue
            try:
                await editable.edit(f"⬆️ **Uploading {idx}/{total}**\n📄 `{safe}`")
            except Exception:
                pass
            uploaded = await upload_to_telegram(bot, m.chat.id, local,
                                                caption=f"**{title}**")
            ok += 1 if uploaded else 0
            fail += 0 if uploaded else 1
            try:
                os.remove(local)
            except Exception:
                pass
        try:
            await editable.edit(
                f"✅ **Complete!**\n\n📤 Sent: `{ok}`\n❌ Failed: `{fail}`\n"
                f"⏱️ `{fmt_time(time.time() - start_time)}`")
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
                user_id)
            token = token.strip()

            org_id = "771331"
            try:
                import base64 as _b64
                parts = token.split(".")
                if len(parts) >= 2:
                    pad = parts[1] + "=" * (-len(parts[1]) % 4)
                    payload = json.loads(_b64.urlsafe_b64decode(pad).decode())
                    org_id = str(payload.get("orgId", "771331"))
                    logger.info(f"Token decoded: orgId={org_id}")
            except Exception:
                pass

            course_id = await prompt(
                bot, m, editable,
                "**Enter Course ID**\n\n"
                "<blockquote>URL me: `web.classplusapp.com/store/course/872509/...` "
                "→ Course ID = `872509`</blockquote>",
                user_id)
            course_id = course_id.strip()

            headers = web_headers(token)
            start_time = time.time()
            await status(editable, f"Extracting `{course_id}`", 0, 1, start_time,
                         "Fetching root content...")

            all_items = []
            rate_state = {"consecutive_500": 0, "total_200": 0, "total_500": 0,
                          "total_skipped": 0}

            root = await fetch_root_content(session, headers, course_id)
            if root:
                logger.info(f"Root content: {len(root)} items")
                await status(editable, f"Extracting `{course_id}`", 1, 2, start_time,
                             f"Walking {len(root)} root items "
                             f"(rate-limit safe: ~2s/video)...")
                await walk_content(session, token, course_id, root, "",
                                   all_items, org_id=org_id, rate_state=rate_state)

            # Summary
            logger.info(
                f"[RATE] Total 200: {rate_state['total_200']}, "
                f"500: {rate_state['total_500']}, "
                f"skipped: {rate_state['total_skipped']}")

            if not all_items:
                await editable.edit(
                    "**No content found ❌**\n"
                    f"Rate limit hit — {rate_state['total_500']} videos 500\n"
                    "Try again after 10 minutes.")
                return

            videos = sum(1 for _, _, k in all_items if k == "video")
            pdfs = sum(1 for _, _, k in all_items if k == "pdf")
            total = len(all_items)
            extra = ""
            if rate_state["total_500"] > 0:
                extra = (f"\n⚠️ **{rate_state['total_500']} videos rate-limited** "
                         f"— try later")

            choice = await prompt(
                bot, m, editable,
                f"**Found:**\n🎬 Videos: `{videos}`\n📄 PDFs: `{pdfs}`\n"
                f"📦 Total: `{total}`{extra}\n\n"
                f"**What to do?**\n"
                f"**1.** 📥 Download & send (all)\n"
                f"**2.** 📝 Only .txt links\n"
                f"**3.** 📄 TXT se range download (1-10, 23-66...)",
                user_id)

            if choice == "1":
                await download_and_send(bot, m, editable, all_items, user_id, start_time)
            elif choice == "2":
                safe_cname = re.sub(r'[^\w\-]', '_', f"course_{course_id}")[:40]
                txt = f"{user_id}_{safe_cname}.txt"
                with open(txt, "w", encoding="utf-8") as f:
                    for t, u, _ in all_items:
                        f.write(f"{t}: {u}\n")
                await m.reply_document(txt, caption=f"**Course {course_id}**\n{total} links")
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
                            f"<blockquote>Range bhejo (jaise `1-10` ya `23-66`)</blockquote>")
                try:
                    os.remove(txt)
                except Exception:
                    pass
                range_str = await prompt(
                    bot, m, editable,
                    f"**Range bhejo** (1-{total})\n\nExamples:\n"
                    f"• `1-10` → pehle 10 files\n• `23-66` → 23 se 66 tak\n"
                    f"• `5` → sirf 5th file\n• `1-{total}` → saari files",
                    user_id)
                try:
                    start, end = parse_range(range_str, total)
                except (ValueError, IndexError):
                    await editable.edit("**❌ Galat range format**\nExample: `1-10` ya `23-66`")
                    return
                if start >= end:
                    await editable.edit(f"**❌ Empty range**\n`{range_str}` → koi file nahi\nValid: `1-{total}`")
                    return
                selected = all_items[start:end]
                await editable.edit(
                    f"**📥 Downloading {len(selected)} files**\n\n"
                    f"📊 **Range:** `{start + 1}-{end}` / `{total}`\n"
                    f"⏱️ `{fmt_time(time.time() - start_time)}`")
                await download_and_send(bot, m, editable, selected, user_id, start_time)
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
        asyncio.create_task(process_cpwp(client, cb.message, cb.from_user.id))
