# two.py - Classplus OTP login + download/upload
import asyncio
import json
import logging
import os
import re
import shutil
import time
import aiohttp
from pyrogram import Client, filters

from helpers import ask_user, appx_decrypt
from video_utils import download_video, download_file, upload_to_telegram

logger = logging.getLogger(__name__)
SEMAPHORE = asyncio.Semaphore(15)
DEFAULT_ORG = "postoffice"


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


def parse_org(raw):
    raw = raw.strip().rstrip("/")
    if raw.startswith(("http://", "https://")):
        return raw
    if "." in raw:
        return f"https://{raw}"
    return f"https://{raw.lower()}api.classx.co.in"


def extract_video_url(d):
    for k in ["video_url", "videoUrl", "hls_url", "hlsUrl", "stream_url",
              "streamUrl", "mpd_url", "mpdUrl", "download_url", "downloadUrl",
              "url", "file_url", "fileUrl", "video_link", "videoLink",
              "source_url", "sourceUrl", "path", "link", "src"]:
        v = d.get(k)
        if v and isinstance(v, str) and (v.startswith("http") or v.startswith("//")):
            return "https:" + v if v.startswith("//") else v
    return None


async def send_otp(session, api, phone):
    """Try multiple OTP-send endpoints/payloads (org-specific)."""
    h = {"Client-Service": "Appx", "Auth-Key": "appxapi", "source": "website"}
    payloads = [
        {"email": phone, "countryCode": "+91"},
        {"email": phone, "countryCode": "+91", "type": "login"},
        {"username": phone, "countryCode": "+91"},
        {"phone": phone, "countryCode": "+91"},
    ]
    endpoints = [
        "/post/sendotp",
        "/post/send-otp",
        "/post/otp/send",
        "/post/getotp",
        "/post/get-otp",
    ]
    for ep in endpoints:
        for p in payloads:
            r = await api_call(session, f"{api}{ep}", headers=h, data=p, method="POST")
            if r and r.get("status") == 200:
                logger.info(f"OTP sent via {ep}")
                return r, ep
    return None, None


async def verify_otp(session, api, phone, otp):
    """Try multiple OTP-verify endpoints/payloads."""
    h = {"Client-Service": "Appx", "Auth-Key": "appxapi", "source": "website"}
    payloads = [
        {"email": phone, "otp": otp},
        {"email": phone, "otp": str(otp), "countryCode": "+91"},
        {"username": phone, "otp": str(otp)},
        {"phone": phone, "otp": str(otp), "countryCode": "+91"},
    ]
    endpoints = [
        "/post/loginotp",
        "/post/login",
        "/post/userlogin",
        "/post/otp/verify",
        "/post/verifyotp",
        "/post/verify-otp",
    ]
    for ep in endpoints:
        for p in payloads:
            r = await api_call(session, f"{api}{ep}", headers=h, data=p, method="POST")
            if r and r.get("status") == 200 and r.get("data"):
                tok = (r["data"].get("token")
                       or r["data"].get("jwt_token")
                       or r["data"].get("user_token"))
                if tok:
                    logger.info(f"Login via {ep}")
                    return r, tok, ep
    return None, None, None


async def get_video_url(session, api, cid, vid, yt, headers, fw):
    u = (f"{api}/get/fetchVideoDetailsById?course_id={cid}"
         f"&folder_wise_course={fw}&ytflag={yt}&video_id={vid}")
    r = await api_call(session, u, headers=headers)
    if r and r.get("data") and isinstance(r["data"], dict):
        v = extract_video_url(r["data"])
        if v:
            return v
        drm = await api_call(
            session,
            f"{api}/get/get_mpd_drm_links?videoid={vid}&folder_wise_course={fw}",
            headers=headers,
        )
        if drm and drm.get("data"):
            for item in drm["data"]:
                if not isinstance(item, dict):
                    continue
                for k in ["path", "url", "videoUrl", "hlsUrl", "mpdUrl", "streamUrl"]:
                    val = item.get(k)
                    if val:
                        try:
                            dec = appx_decrypt(str(val))
                            if dec and (dec.startswith("http") or dec.startswith("//")):
                                return "https:" + dec if dec.startswith("//") else dec
                        except Exception:
                            if str(val).startswith("http"):
                                return str(val)
    return None


async def extract_folder_wise(session, api, cid, headers):
    results = []

    async def recurse(parent, prefix):
        r = await api_call(
            session,
            f"{api}/get/folder_contentsv2?course_id={cid}&parent_id={parent}",
            headers=headers,
        )
        if not r or "data" not in r:
            return
        for item in r["data"]:
            t = (prefix + " - " if prefix else "") + str(item.get("Title", "Untitled"))
            mt = item.get("material_type", "")
            if mt == "FOLDER":
                await recurse(item.get("id"), t)
            elif mt == "VIDEO":
                d = extract_video_url(item)
                if d:
                    results.append((t, d, "video"))
                else:
                    v = await get_video_url(
                        session, api, cid, item.get("id"),
                        item.get("ytFlag", "0"), headers, 1,
                    )
                    if v:
                        results.append((t, v, "video"))
            elif mt in ("PDF", "TEST"):
                pdf = appx_decrypt(item.get("pdf_link", ""))
                if pdf and pdf.startswith("http"):
                    results.append((t, pdf, "pdf"))
                pdf2 = appx_decrypt(item.get("pdf_link2", ""))
                if pdf2 and pdf2.startswith("http"):
                    results.append((t + " (2)", pdf2, "pdf"))

    await recurse(-1, "")
    return results


async def extract_live_course(session, api, cid, headers):
    results = []
    r = await api_call(
        session,
        f"{api}/get/allsubjectfrmlivecourseclass?courseid={cid}&start=-1",
        headers=headers,
    )
    if not r or "data" not in r:
        return results
    for subj in r["data"]:
        sid = subj.get("subjectid")
        sn = subj.get("subject_name", f"S{sid}")
        r2 = await api_call(
            session,
            f"{api}/get/alltopicfrmlivecourseclass?courseid={cid}&subjectid={sid}&start=-1",
            headers=headers,
        )
        if not r2 or "data" not in r2:
            continue
        for topic in r2["data"]:
            tid = topic.get("topicid")
            tn = topic.get("topic_name", "")
            r3 = await api_call(
                session,
                f"{api}/get/livecourseclassbycoursesubtopconceptapiv3"
                f"?topicid={tid}&start=-1&courseid={cid}&subjectid={sid}",
                headers=headers,
            )
            if not r3 or "data" not in r3:
                continue
            for item in r3["data"]:
                title = (f"{sn}" + (f" - {tn}" if tn else "")
                         + " - " + str(item.get("Title", "")))
                mt = item.get("material_type", "")
                if mt == "VIDEO":
                    d = extract_video_url(item)
                    if d:
                        results.append((title, d, "video"))
                    else:
                        v = await get_video_url(
                            session, api, cid, item.get("id"),
                            item.get("ytFlag", "0"), headers, 0,
                        )
                        if v:
                            results.append((title, v, "video"))
                elif mt in ("PDF", "TEST"):
                    pdf = appx_decrypt(item.get("pdf_link", ""))
                    if pdf and pdf.startswith("http"):
                        results.append((title, pdf, "pdf"))
    return results


async def download_and_send(bot, m, editable, items, user_id, start_time):
    total = len(items)
    ok = fail = 0
    tmp = f"downloads/cp_{user_id}_{int(time.time())}"
    os.makedirs(tmp, exist_ok=True)
    try:
        for idx, (title, url, kind) in enumerate(items, 1):
            safe = re.sub(r'[^\w\s\-\.]', '_', title).strip()[:80] or f"item_{idx}"
            await status(
                editable, f"Download {idx}/{total}",
                idx - 1, total, start_time, f"⬇️ `{safe}`",
            )
            if kind == "video":
                local = await download_video(url, tmp, safe)
            else:
                local = await download_file(url, tmp, safe + ".pdf")
            if not local:
                fail += 1
                continue
            try:
                await editable.edit(
                    f"⬆️ **Uploading {idx}/{total}**\n📄 `{safe}`"
                )
            except Exception:
                pass
            uploaded = await upload_to_telegram(
                bot, m.chat.id, local, caption=f"**{title}**"
            )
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

            org = await prompt(
                bot, m, editable,
                "**Enter Classplus ORG Code or API URL**\n\n"
                "Example:\n"
                "• `postoffice` → `https://postofficeapi.classx.co.in`\n"
                "• `https://yourapi.classx.co.in`\n\n"
                f"<blockquote>Default: `{DEFAULT_ORG}`</blockquote>",
                user_id,
            )
            api = parse_org(org)

            phone = await prompt(
                bot, m, editable,
                "**Enter registered 10-digit mobile number:**", user_id,
            )
            phone = re.sub(r'\D', '', phone)[-10:]
            if len(phone) != 10:
                await editable.edit("**Invalid phone number ❌**")
                return

            await editable.edit("📨 **Sending OTP...**")
            otp_resp, otp_ep = await send_otp(session, api, phone)
            if not otp_resp:
                await editable.edit(
                    "**OTP send failed ❌**\n\n"
                    "Possible reasons:\n"
                    "• Wrong ORG code\n"
                    "• Number not registered\n"
                    "• Org uses different endpoint\n\n"
                    "<blockquote>Open Classplus web → F12 → Network → "
                    "click Send OTP → copy Request URL and paste full URL "
                    "as ORG code</blockquote>"
                )
                return

            otp = await prompt(
                bot, m, editable,
                "**Enter OTP received on mobile:**", user_id,
            )
            otp = re.sub(r'\D', '', otp)

            await editable.edit("🔑 **Verifying OTP...**")
            login_resp, token, login_ep = await verify_otp(
                session, api, phone, otp
            )
            if not token:
                await editable.edit(
                    "**Login Failed ❌**\n\n"
                    "OTP wrong or expired.\n"
                    "Send `/start` again and use fresh OTP."
                )
                return

            headers = {
                "Client-Service": "Appx",
                "Auth-Key": "appxapi",
                "source": "website",
                "Authorization": token,
            }

            await editable.edit("**Fetching courses... 🔍**")
            courses = []
            for ep in ("/get/mycourse", "/get/courselist",
                       "/get/courselistnewv2"):
                r = await api_call(session, f"{api}{ep}", headers=headers)
                if r and r.get("status") == 200 and r.get("data"):
                    courses.extend(r["data"])
            if not courses:
                await editable.edit(
                    "**No courses ❌**\n"
                    "Account has no purchased courses, or wrong ORG."
                )
                return

            text = "".join(
                f"<blockquote>**{i + 1}.** `{c.get('course_name', 'Untitled')}`"
                f"</blockquote>\n"
                for i, c in enumerate(courses)
            )
            idx = await prompt(
                bot, m, editable,
                f"**Select course:**\n\n{text}", user_id,
            )
            if not idx.isdigit() or not (1 <= int(idx) <= len(courses)):
                await editable.edit("**Invalid ❌**")
                return

            course = courses[int(idx) - 1]
            cid = course["id"]
            cname = course.get("course_name", "Course")
            fw = course.get("folder_wise_course",
                            course.get("folderWiseCourse", 1))

            start_time = time.time()
            await status(
                editable, f"Extracting: {cname}",
                0, 1, start_time, "Scanning...",
            )

            items = []
            if fw == 1:
                items = await extract_folder_wise(session, api, cid, headers)
            elif fw == 0:
                items = await extract_live_course(session, api, cid, headers)
            else:
                items = await extract_folder_wise(session, api, cid, headers)
                if not items:
                    items = await extract_live_course(
                        session, api, cid, headers
                    )
            if not items:
                await editable.edit(
                    "**No content found ❌**\n"
                    "Course may be empty or DRM-protected."
                )
                return

            videos = sum(1 for _, _, k in items if k == "video")
            pdfs = sum(1 for _, _, k in items if k == "pdf")
            choice = await prompt(
                bot, m, editable,
                f"**Found:**\n"
                f"🎬 Videos: `{videos}`\n"
                f"📄 PDFs: `{pdfs}`\n\n"
                f"**What to do?**\n"
                f"**1.** 📥 Download files & send to chat\n"
                f"**2.** 📝 Only send .txt with links",
                user_id,
            )

            if choice == "1":
                await download_and_send(
                    bot, m, editable, items, user_id, start_time
                )
            else:
                safe_cname = re.sub(r'[^\w\-]', '_', cname)[:40]
                txt = f"{user_id}_{safe_cname}.txt"
                with open(txt, "w", encoding="utf-8") as f:
                    for t, u, _ in items:
                        f.write(f"{t}: {u}\n")
                await m.reply_document(
                    txt, caption=f"**{cname}**\n{len(items)} links"
                )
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
