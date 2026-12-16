# two.py - Classplus full working version (root content first)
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


class ProcessCancelledException(Exception):
    pass


def fmt_time(s):
    s = int(s)
    m, s = divmod(s, 60)
    h, m = divmod(m, 60)
    return f"{h:02d}h {m:02d}m {s:02d}s" if h else f"{m:02d}m {s:02d}s"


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


def base_headers(token):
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


async def get_signed_video_url(session, headers, content_hash_id):
    """contentHashId → jw-signed-url → playable .m3u8 URL"""
    if not content_hash_id:
        return None
    enc = urllib.parse.quote(content_hash_id, safe="")
    url = f"{DEFAULT_API}/cams/uploader/video/jw-signed-url?contentId={enc}"
    r = await api_call(session, url, headers=headers)
    if r and r.get("url"):
        return r["url"]
    return None


async def fetch_folder_content(session, headers, course_id, folder_id):
    """folderId ke andar ka content lo."""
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
    """Root content lo (bina folderId ke)."""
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


async def fetch_course_tabs(session, headers, course_id):
    """courseTabList se tabs lo (fallback)."""
    url = f"{DEFAULT_API}/v2/course/courseTabList/{course_id}"
    r = await api_call(session, url, headers=headers)
    if not r:
        return []
    data = r.get("data")
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for k in ("tabs", "courseTabs", "list", "items", "courseContent"):
            if isinstance(data.get(k), list):
                return data[k]
    return []


async def walk_content(session, headers, course_id, items, prefix, all_items):
    """Content walk — folders ke andar bhi jao."""
    for item in items:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or item.get("title") or "Untitled")
        title = (prefix + " - " if prefix else "") + name
        ct = item.get("contentType")

        # Folder (1) → recursive
        if ct == 1:
            folder_id = item.get("id")
            if folder_id:
                logger.info(f"Entering folder: {title} (id={folder_id})")
                sub = await fetch_folder_content(
                    session, headers, course_id, folder_id)
                await walk_content(
                    session, headers, course_id, sub, title, all_items)

        # Video (2)
        elif ct == 2:
            if item.get("drmProtected") == 1:
                logger.warning(f"DRM video skipped: {title}")
                continue
            content_hash = item.get("contentHashId")
            if content_hash:
                signed = await get_signed_video_url(
                    session, headers, content_hash)
                if signed:
                    all_items.append((title, signed, "video"))
                    continue
                logger.warning(f"No signed URL for: {title}")
            else:
                logger.warning(f"No contentHashId for: {title}")

        # PDF (3)
        elif ct == 3:
            pdf_url = item.get("url")
            if pdf_url and pdf_url.startswith("http"):
                all_items.append((title, pdf_url, "pdf"))

        # Test (4) → skip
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
                f"✅ **Complete!**\n\n📤 Sent: `{ok}`\n"
                f"❌ Failed: `{fail}`\n"
                f"⏱️ `{fmt_time(time.time() - start_time)}`"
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

            headers = base_headers(token)
            start_time = time.time()

            await status(editable, f"Extracting `{course_id}`",
                         0, 1, start_time, "Fetching root content...")

            all_items = []

            # STEP 1: Root content try karo
            root = await fetch_root_content(session, headers, course_id)
            if root:
                logger.info(f"Root content: {len(root)} items")
                await status(editable, f"Extracting `{course_id}`",
                             1, 2, start_time,
                             f"Walking {len(root)} root items...")
                await walk_content(
                    session, headers, course_id, root, "", all_items)

            # STEP 2: Agar root se kuch nahi mila, tabs try karo
            if not all_items:
                logger.info("Root empty, trying courseTabList...")
                tabs = await fetch_course_tabs(session, headers, course_id)
                if tabs:
                    logger.info(f"Tabs: {len(tabs)} items")
                    await status(editable, f"Extracting `{course_id}`",
                                 1, len(tabs), start_time,
                                 f"Scanning {len(tabs)} tabs...")
                    for idx, tab in enumerate(tabs, 1):
                        tab_name = (tab.get("name") or tab.get("title")
                                    or f"Tab_{idx}")
                        await status(editable, f"Extracting `{course_id}`",
                                     idx, len(tabs), start_time,
                                     f"📂 `{tab_name}`")
                        folder_id = (tab.get("id") or tab.get("folderId")
                                     or tab.get("folder_id"))
                        if folder_id:
                            sub = await fetch_folder_content(
                                session, headers, course_id, folder_id)
                            await walk_content(
                                session, headers, course_id, sub,
                                tab_name, all_items)
                        else:
                            await walk_content(
                                session, headers, course_id, [tab],
                                tab_name, all_items)

            if not all_items:
                await editable.edit(
                    "**No content found ❌**\n\n"
                    "Root content + tabs dono empty.\n\n"
                    "<blockquote>DevTools me `content/get?courseId=872509` "
                    "ka response check karo</blockquote>"
                )
                return

            videos = sum(1 for _, _, k in all_items if k == "video")
            pdfs = sum(1 for _, _, k in all_items if k == "pdf")
            choice = await prompt(
                bot, m, editable,
                f"**Found:**\n🎬 Videos: `{videos}`\n📄 PDFs: `{pdfs}`\n\n"
                f"**What to do?**\n"
                f"**1.** 📥 Download & send\n"
                f"**2.** 📝 Only .txt links",
                user_id,
            )

            if choice == "1":
                await download_and_send(bot, m, editable, all_items,
                                        user_id, start_time)
            else:
                safe_cname = re.sub(r'[^\w\-]', '_', f"course_{course_id}")[:40]
                txt = f"{user_id}_{safe_cname}.txt"
                with open(txt, "w", encoding="utf-8") as f:
                    for t, u, _ in all_items:
                        f.write(f"{t}: {u}\n")
                await m.reply_document(
                    txt, caption=f"**Course {course_id}**\n{len(all_items)} links")
                try:
                    os.remove(txt)
                except Exception:
                    pass
                try:
                    await editable.delete()
                except Exception:
                    pass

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
