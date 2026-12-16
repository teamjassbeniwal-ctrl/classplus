# two.py - Classplus (api.classplusapp.com) full working version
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


def extract_video_url(d):
    for k in ["video_url", "videoUrl", "hls_url", "hlsUrl", "stream_url",
              "streamUrl", "mpd_url", "mpdUrl", "download_url", "downloadUrl",
              "url", "file_url", "fileUrl", "video_link", "videoLink",
              "source_url", "sourceUrl", "path", "link", "src"]:
        v = d.get(k)
        if v and isinstance(v, str) and (v.startswith("http") or v.startswith("//")):
            return "https:" + v if v.startswith("//") else v
    return None


async def get_signed_video_url(session, headers, content_id):
    """jw-signed-url call karke playable .m3u8 URL lo."""
    if not content_id:
        return None
    enc = urllib.parse.quote(content_id, safe="")
    url = f"{DEFAULT_API}/cams/uploader/video/jw-signed-url?contentId={enc}"
    r = await api_call(session, url, headers=headers)
    if r and r.get("url"):
        return r["url"]
    return None


async def fetch_course_tabs(session, headers, course_id):
    """courseTabList se tabs lo."""
    url = f"{DEFAULT_API}/v2/course/courseTabList/{course_id}"
    r = await api_call(session, url, headers=headers)
    if not r:
        return []
    data = r.get("data")
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for k in ("tabs", "courseTabs", "list", "items"):
            if isinstance(data.get(k), list):
                return data[k]
    return []


async def extract_tab_items(session, headers, tab):
    """Tab se videos/PDFs extract karo."""
    items = []
    tab_name = str(tab.get("name") or tab.get("title") or "Tab")

    async def walk(nodes, prefix=""):
        for item in (nodes if isinstance(nodes, list) else []):
            if not isinstance(item, dict):
                continue
            title = str(item.get("title") or item.get("name") or "Untitled")
            t = (prefix + " - " if prefix else "") + title
            mt = (item.get("material_type") or item.get("type") or "").upper()

            if mt in ("FOLDER", "SECTION", "CHAPTER"):
                children = (item.get("children") or item.get("folders")
                            or item.get("items") or item.get("content") or [])
                await walk(children, t)
            elif mt in ("VIDEO", "VIDEOS"):
                content_id = item.get("contentId") or item.get("content_id")
                if content_id:
                    signed = await get_signed_video_url(session, headers, content_id)
                    if signed:
                        items.append((t, signed, "video"))
                        continue
                direct = extract_video_url(item)
                if direct:
                    items.append((t, direct, "video"))
            elif mt in ("PDF", "TEST", "DOCUMENT"):
                pdf = (item.get("pdf_link") or item.get("file_url")
                       or item.get("url") or item.get("link"))
                if pdf and pdf.startswith("http"):
                    items.append((t, pdf, "pdf"))

    content = tab.get("content") or tab.get("items") or tab.get("children")
    if isinstance(content, list):
        await walk(content)
    return items


async def fetch_course_name(session, headers, course_id):
    for ep in [f"/v2/course/{course_id}?storeEvent=false",
               f"/v2/course/{course_id}"]:
        r = await api_call(session, f"{DEFAULT_API}{ep}", headers=headers)
        if r and r.get("data") and isinstance(r["data"], dict):
            d = r["data"]
            name = (d.get("name") or d.get("title") or d.get("course_name")
                    or d.get("courseName"))
            if name:
                return str(name)
    return f"Course_{course_id}"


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

            await editable.edit(f"**Fetching tabs for `{course_id}`... 🔍**")
            tabs = await fetch_course_tabs(session, headers, course_id)
            if not tabs:
                await editable.edit(
                    f"**No tabs found ❌**\n"
                    f"Token expire hua ya course ID galat.\n\n"
                    f"<blockquote>DevTools me `courseTabList/{course_id}` "
                    f"ka response check karo</blockquote>"
                )
                return

            cname = await fetch_course_name(session, headers, course_id)
            start_time = time.time()
            await status(editable, f"Extracting: {cname}",
                         0, len(tabs), start_time, "Scanning tabs...")

            all_items = []
            for idx, tab in enumerate(tabs, 1):
                tab_name = tab.get("name") or tab.get("title") or f"Tab_{idx}"
                await status(editable, f"Extracting: {cname}",
                             idx, len(tabs), start_time,
                             f"📂 `{tab_name}`")
                items = await extract_tab_items(session, headers, tab)
                all_items.extend(items)

            if not all_items:
                await editable.edit(
                    "**No content found ❌**\n\n"
                    "Tabs mile lekin video/PDF nahi.\n\n"
                    "<blockquote>Tab click karte waqt jo request aaye "
                    "uska URL bhejo</blockquote>"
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
                safe_cname = re.sub(r'[^\w\-]', '_', cname)[:40]
                txt = f"{user_id}_{safe_cname}.txt"
                with open(txt, "w", encoding="utf-8") as f:
                    for t, u, _ in all_items:
                        f.write(f"{t}: {u}\n")
                await m.reply_document(
                    txt, caption=f"**{cname}**\n{len(all_items)} links")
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
