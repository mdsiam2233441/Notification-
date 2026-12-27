"""নতুন রিলিজ নোটিফিকেশন বট।
চালাতে: pip install "python-telegram-bot[job-queue]>=22.7"
Environment variable: BOT_TOKEN, ADMIN_ID
"""
import asyncio
import html
import os
import re
import sqlite3
import xml.etree.ElementTree as ET

import httpx
from urllib.parse import urlparse

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import Forbidden, RetryAfter, TelegramError
from telegram.ext import (Application, CallbackQueryHandler, CommandHandler,
                          ContextTypes, MessageHandler, filters)

TOKEN = os.environ["BOT_TOKEN"]
ADMIN_ID = int(os.environ["ADMIN_ID"])

db = sqlite3.connect(os.getenv("DB_PATH", "bot.db"))
db.execute("CREATE TABLE IF NOT EXISTS users (id INTEGER PRIMARY KEY)")
db.execute("CREATE TABLE IF NOT EXISTS releases (link TEXT PRIMARY KEY, title TEXT)")
db.execute("CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY)")
db.commit()

SITEMAP = os.getenv("SITEMAP_URL", "https://avrcinemax.com/sitemap.xml")
INTERVAL = int(os.getenv("CHECK_MINUTES", "15")) * 60
CONTENT = re.compile(r"/(movies?|tv|shows?|series|episodes?|watch)/[^/]+")


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    db.execute("INSERT OR IGNORE INTO users VALUES (?)", (update.effective_chat.id,))
    db.commit()
    await update.message.reply_text(
        "✅ নোটিফিকেশন চালু হয়েছে।\n/latest - সাম্প্রতিক রিলিজ\n/stop - বন্ধ করুন"
    )


async def stop(update: Update, context: ContextTypes.DEFAULT_TYPE):
    db.execute("DELETE FROM users WHERE id=?", (update.effective_chat.id,))
    db.commit()
    await update.message.reply_text("🔕 নোটিফিকেশন বন্ধ হয়েছে।")


async def latest(update: Update, context: ContextTypes.DEFAULT_TYPE):
    rows = db.execute(
        "SELECT title, link FROM releases ORDER BY rowid DESC LIMIT 10"
    ).fetchall()
    text = "\n\n".join(f"🎬 {t}\n{l}" for t, l in rows) or "এখনো কোনো রিলিজ নেই।"
    await update.message.reply_text(text)


db.execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT)")
db.commit()


def get(key):
    row = db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return row[0] if row else None


def put(key, value):
    db.execute("INSERT OR REPLACE INTO settings VALUES (?, ?)", (key, value))
    db.commit()


def official(url):
    """টোকেন/পাসওয়ার্ড শুধু অফিসিয়াল ডোমেইনে যাবে"""
    u = urlparse(url)
    host = u.hostname or ""
    return u.scheme == "https" and (host == "avrcinemax.com" or host.endswith(".avrcinemax.com"))


async def api_links(client):
    """API উত্তর: [{"title": "...", "link": "https://avrcinemax.com/..."}]"""
    r = await client.get(get("api_url"), headers={"Authorization": f"Bearer {get('token')}"})
    r.raise_for_status()
    items = r.json()
    return {i["link"]: i["title"] for i in items if official(i["link"])}


async def panel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    keys = InlineKeyboardMarkup([
        [InlineKeyboardButton("🔑 API Token", callback_data="api", style="primary")],
        [InlineKeyboardButton("👤 API Login", callback_data="login", style="success")],
        [InlineKeyboardButton("📊 Status", callback_data="status", style="primary"),
         InlineKeyboardButton("🗑 Delete", callback_data="clear", style="danger")],
    ])
    await update.message.reply_text("⚙️ অ্যাডমিন প্যানেল", reply_markup=keys)


async def button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    if q.from_user.id != ADMIN_ID or q.message.chat.type != "private":
        return
    if q.data == "api":
        text = "পাঠান: API_URL TOKEN"
    elif q.data == "login":
        text = "পাঠান: LOGIN_URL API_URL ইমেইল পাসওয়ার্ড"
    elif q.data == "clear":
        db.execute("DELETE FROM settings")
        db.execute("DELETE FROM state")
        db.commit()
        text = "API সেটিং মুছে ফেলা হয়েছে।"
    else:
        text = "✅ API সেট আছে" if get("token") else "sitemap মোডে চলছে"
    context.user_data["step"] = q.data
    await q.message.reply_text(text)


async def admin_input(update: Update, context: ContextTypes.DEFAULT_TYPE):
    step = context.user_data.pop("step", None)
    if step not in ("api", "login"):
        return
    parts = update.message.text.split(maxsplit=3)
    await update.message.delete()  # গোপন তথ্য চ্যাট থেকে সরানো
    say = update.effective_chat.send_message
    if step == "api" and len(parts) == 2 and official(parts[0]):
        put("api_url", parts[0])
        put("token", parts[1])
    elif step == "login" and len(parts) == 4 and official(parts[0]) and official(parts[1]):
        try:
            async with httpx.AsyncClient(timeout=30) as client:
                r = await client.post(parts[0], json={"email": parts[2], "password": parts[3]})
                token = r.raise_for_status().json()["token"]
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            await say("❌ লগইন হয়নি। API ডকুমেন্ট মিলিয়ে দেখুন।")
            return
        put("api_url", parts[1])
        put("token", token)  # পাসওয়ার্ড সেভ হয় না
    else:
        await say("❌ ফরম্যাট বা ডোমেইন ভুল। আবার বাটন চাপুন।")
        return
    db.execute("DELETE FROM state")
    db.commit()
    await say("✅ সেভ হয়েছে। /check দিয়ে পরীক্ষা করুন।")


async def fetch_links(client, url, depth=0):
    r = await client.get(url)
    r.raise_for_status()
    root = ET.fromstring(r.content)
    locs = [e.text.strip() for e in root.iter() if e.tag.endswith("}loc") or e.tag == "loc"]
    if root.tag.endswith("sitemapindex") and depth < 2:
        links = []
        for child in locs:
            links += await fetch_links(client, child, depth + 1)
        return links
    return [u for u in locs if CONTENT.search(u)]


def meta(page, name):
    for tag in re.findall(r"<meta[^>]+>", page):
        if f'"og:{name}"' in tag:
            found = re.search(r'content="([^"]*)"', tag)
            if found:
                return html.unescape(found.group(1))
    return ""


async def broadcast(bot, title, link):
    button = InlineKeyboardMarkup([[InlineKeyboardButton("▶️ Watch Now", url=link, style="success")]])
    for (chat_id,) in db.execute("SELECT id FROM users").fetchall():
        for _ in range(2):
            try:
                await bot.send_message(chat_id, f"🆕 নতুন রিলিজ\n\n🎬 {title}", reply_markup=button)
            except RetryAfter as e:
                wait = e.retry_after
                await asyncio.sleep(getattr(wait, "total_seconds", lambda: wait)() + 1)
                continue
            except Forbidden:
                db.execute("DELETE FROM users WHERE id=?", (chat_id,))
                db.commit()
            except TelegramError as e:
                print(chat_id, e)
            break
        await asyncio.sleep(0.05)


async def check_site(bot):
    async with httpx.AsyncClient(timeout=30, follow_redirects=True) as client:
        titles = await api_links(client) if get("token") else {}
        links = list(titles) if get("token") else await fetch_links(client, SITEMAP)
        if not links:
            return "কোনো মুভি/এপিসোড লিংক পাওয়া যায়নি।"
        first_run = not db.execute("SELECT 1 FROM state WHERE key='seeded'").fetchone()
        seen = {row[0] for row in db.execute("SELECT link FROM releases")}
        fresh = [u for u in dict.fromkeys(links) if u not in seen]
        if first_run:  # পুরনো কনটেন্ট পাঠানো হবে না
            db.executemany("INSERT OR IGNORE INTO releases VALUES (?, ?)",
                           [(u, u.rstrip("/").split("/")[-1]) for u in fresh])
            db.execute("INSERT INTO state VALUES ('seeded')")
            db.commit()
            return f"প্রথম চেক: {len(fresh)} টি পুরনো লিংক সেভ হয়েছে।"
        for link in fresh[:10]:
            title = titles.get(link)
            if not title:
                page = (await client.get(link)).raise_for_status().text
                title = meta(page, "title")
                if not title or title.startswith("AVR Cinemax"):
                    title = link.rstrip("/").split("/")[-1].replace("-", " ").title()
            await broadcast(bot, title, link)
            db.execute("INSERT OR IGNORE INTO releases VALUES (?, ?)", (link, title))
            db.commit()
        return f"মোট লিংক {len(links)}, নতুন {len(fresh)}"


lock = asyncio.Lock()


async def run_check(bot):
    async with lock:
        try:
            return await check_site(bot)
        except (httpx.HTTPError, httpx.InvalidURL, ET.ParseError, ValueError) as e:
            return f"চেক ব্যর্থ: {e}"


async def job(context: ContextTypes.DEFAULT_TYPE):
    print(await run_check(context.bot))


async def check(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(await run_check(context.bot))


def main():
    app = Application.builder().token(TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("stop", stop))
    app.add_handler(CommandHandler("latest", latest))
    app.add_handler(CommandHandler("check", check, filters.User(ADMIN_ID)))
    admin = filters.User(ADMIN_ID) & filters.ChatType.PRIVATE
    app.add_handler(CommandHandler("panel", panel, admin))
    app.add_handler(CallbackQueryHandler(button))
    app.add_handler(MessageHandler(admin & filters.TEXT & ~filters.COMMAND, admin_input))
    app.job_queue.run_repeating(job, interval=INTERVAL, first=10)
    app.run_polling()


if __name__ == "__main__":
    main()

    
