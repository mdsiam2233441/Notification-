"""New release notification bot.
Run: pip install "python-telegram-bot[job-queue]>=22.7" playwright
     playwright install chromium
Token and admin ID: in the box below, or the BOT_TOKEN and ADMIN_ID variables
"""
import asyncio
import datetime as dt
import html
import json
import os
import re
import sqlite3
import xml.etree.ElementTree as ET

import httpx
from html.parser import HTMLParser
from urllib.parse import unquote, urldefrag, urljoin, urlparse

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import Forbidden, RetryAfter, TelegramError
from telegram.ext import (Application, CallbackQueryHandler, CommandHandler,
                          ContextTypes, MessageHandler, filters)

# ================= PUT YOUR DETAILS HERE =================
MY_BOT_TOKEN = ""   # token from BotFather, inside the quotes
MY_ADMIN_ID = 0     # replace 0 with your Telegram ID (numbers only)
# =========================================================

# BOT_TOKEN and ADMIN_ID variables on the host take priority
TOKEN = (os.getenv("BOT_TOKEN") or MY_BOT_TOKEN).strip()
ADMIN_ID = int(os.getenv("ADMIN_ID") or MY_ADMIN_ID)
if not TOKEN or not ADMIN_ID:
    raise SystemExit("Set MY_BOT_TOKEN and MY_ADMIN_ID at the top of bot.py.")

db = sqlite3.connect(os.getenv("DB_PATH", "bot.db"))
db.execute("CREATE TABLE IF NOT EXISTS users (id INTEGER PRIMARY KEY)")
db.execute("CREATE TABLE IF NOT EXISTS releases (link TEXT PRIMARY KEY, title TEXT)")
db.execute("CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY)")
db.execute("CREATE TABLE IF NOT EXISTS sources "
           "(id INTEGER PRIMARY KEY AUTOINCREMENT, url TEXT UNIQUE, ott TEXT, lang TEXT)")
try:
    db.execute("ALTER TABLE sources ADD COLUMN serial TEXT DEFAULT ''")
except sqlite3.OperationalError:
    pass  # column already exists
db.commit()

MAX_SEND = 20    # max notifications per source per check (the rest go next time)
MAX_PAGES = 60   # max serial pages opened inside one link
EPISODE = re.compile(r"(episode|season|\bep[-_]?\d)", re.I)

SITEMAP = os.getenv("SITEMAP_URL", "https://avrcinemax.com/sitemap.xml")
INTERVAL = int(os.getenv("CHECK_MINUTES", "15")) * 60
CONTENT = re.compile(r"/(movies?|videos?|tv|shows?|series|episodes?|watch)/[^/]+")


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    db.execute("INSERT OR IGNORE INTO users VALUES (?)", (update.effective_chat.id,))
    db.commit()
    await update.message.reply_text(
        "✅ Notifications turned on.\n/latest - Recent releases\n/stop - Turn off"
    )


async def stop(update: Update, context: ContextTypes.DEFAULT_TYPE):
    db.execute("DELETE FROM users WHERE id=?", (update.effective_chat.id,))
    db.commit()
    await update.message.reply_text("🔕 Notifications turned off.")


async def latest(update: Update, context: ContextTypes.DEFAULT_TYPE):
    rows = db.execute(
        "SELECT title, link FROM releases ORDER BY rowid DESC LIMIT 10"
    ).fetchall()
    text = "\n\n".join(f"🎬 {t}\n{l}" for t, l in rows) or "No releases yet."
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
    """The token/password is sent only to the official domain"""
    u = urlparse(url)
    host = u.hostname or ""
    return u.scheme == "https" and (host == "avrcinemax.com" or host.endswith(".avrcinemax.com"))


API_IMAGES = {}


async def api_links(client):
    """API response: [{"title": "...", "link": "https://avrcinemax.com/..."}]"""
    r = await client.get(get("api_url"), headers={"Authorization": f"Bearer {get('token')}"})
    r.raise_for_status()
    items = r.json()
    API_IMAGES.update({i["link"]: i["image"] for i in items if i.get("image")})
    return {i["link"]: i["title"] for i in items if official(i["link"])}


async def panel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    keys = InlineKeyboardMarkup([
        [InlineKeyboardButton("➕ Add Serial", callback_data="add", style="success"),
         InlineKeyboardButton("📋 Serial List", callback_data="list", style="primary")],
        [InlineKeyboardButton("🔑 API Token", callback_data="api", style="primary")],
        [InlineKeyboardButton("👤 API Login", callback_data="login", style="success")],
        [InlineKeyboardButton("📊 Status", callback_data="status", style="primary"),
         InlineKeyboardButton("🗑 API Delete", callback_data="clear", style="danger")],
    ])
    await update.message.reply_text("⚙️ Admin Panel", reply_markup=keys)


async def button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    if q.from_user.id != ADMIN_ID or q.message.chat.type != "private":
        return
    if q.data == "list":
        text, keys = source_list()
        await q.message.reply_text(text, reply_markup=keys)
        return
    if q.data.startswith("del:"):
        sid = int(q.data[4:])
        db.execute("DELETE FROM sources WHERE id=?", (sid,))
        db.execute("DELETE FROM state WHERE key=?", (f"seeded:{sid}",))
        db.commit()
        text, keys = source_list()
        await q.edit_message_text(text, reply_markup=keys)
        return
    if q.data == "add":
        text = "Send: Serial name | serial link\nExample: Anupamaa | https://example.com/serials/anupamaa"
    elif q.data == "api":
        text = "Send: API_URL TOKEN"
    elif q.data == "login":
        text = "Send: LOGIN_URL API_URL EMAIL PASSWORD"
    elif q.data == "clear":
        db.execute("DELETE FROM settings")
        db.execute("DELETE FROM state WHERE key='seeded'")
        db.commit()
        text = "API settings deleted."
    else:
        text = "✅ API is set" if get("token") else "Running in sitemap mode"
    context.user_data["step"] = q.data
    await q.message.reply_text(text)


async def admin_input(update: Update, context: ContextTypes.DEFAULT_TYPE):
    step = context.user_data.pop("step", None)
    if step == "add":
        await update.message.reply_text(add_source(update.message.text))
        return
    if step not in ("api", "login"):
        return
    parts = update.message.text.split(maxsplit=3)
    await update.message.delete()  # remove secrets from the chat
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
            await say("❌ Login failed. Check the API documentation.")
            return
        put("api_url", parts[1])
        put("token", token)  # the password is not saved
    else:
        await say("❌ Wrong format or domain. Press the button again.")
        return
    db.execute("DELETE FROM state WHERE key='seeded'")
    db.commit()
    await say("✅ Saved. Test with /check.")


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


class Anchors(HTMLParser):
    def __init__(self):
        super().__init__()
        self.hrefs = []

    def handle_starttag(self, tag, attrs):
        href = dict(attrs).get("href")
        if tag == "a" and href:
            self.hrefs.append(href)


def page_links(page, base):
    """All links on the page from the same domain"""
    parser = Anchors()
    parser.feed(page)
    host = urlparse(base).hostname
    links = (urldefrag(urljoin(base, h))[0] for h in parser.hrefs)
    return list(dict.fromkeys(u for u in links if urlparse(u).hostname == host))


async def render(url):
    """Load a JavaScript page in a headless browser and return its HTML"""
    try:
        from playwright.async_api import Error, async_playwright
    except ImportError:
        print("Playwright is not installed")
        return ""
    try:
        async with async_playwright() as pw:
            browser = await pw.chromium.launch()
            page = await browser.new_page()
            try:
                await page.goto(url, wait_until="networkidle", timeout=45000)
            except Error as e:
                print(url, e)  # some pages never go idle; use what has loaded
            await page.wait_for_timeout(2000)
            content = await page.content()
            await browser.close()
            return content
    except Error as e:
        print(url, e)
        return ""


def slug(text):
    return re.sub(r"[^a-z0-9]", "", unquote(text).lower())


def episode_links(page, base, serial):
    """Links on a serial page that belong to this serial"""
    path = urlparse(base).path.rstrip("/")
    name = slug(serial)
    links = [u for u in page_links(page, base) if urlparse(u).path.rstrip("/") != path]
    own = [u for u in links
           if (path and urlparse(u).path.startswith(path + "/"))
           or (name and name in slug(urlparse(u).path))]
    return own or [u for u in links if EPISODE.search(urlparse(u).path)]


async def source_links(client, url, serial=""):
    """Get links from a sitemap, RSS/Atom or a serial page"""
    r = await client.get(url)
    r.raise_for_status()
    head = r.content.lstrip()[:500].lower()
    if any(tag in head for tag in (b"<?xml", b"<urlset", b"<sitemapindex", b"<rss", b"<feed")):
        root = ET.fromstring(r.content)
        if root.tag.endswith("rss"):
            return [e.text.strip() for e in root.findall("./channel/item/link") if e.text]
        if root.tag.endswith("feed"):
            return [e.get("href") for e in root.findall("./{*}entry/{*}link") if e.get("href")]
        return await fetch_links(client, url)

    base = str(r.url)
    links = episode_links(r.text, base, serial)
    if not links:  # the page is probably built by JavaScript
        links = episode_links(await render(base), base, serial)
    return links


def json_ld(page):
    """All objects from the page's JSON-LD"""
    stack = []
    for block in re.findall(r'<script[^>]*application/ld\+json[^>]*>(.*?)</script>', page, re.S | re.I):
        try:
            stack.append(json.loads(block))
        except ValueError:
            pass
    while stack:
        item = stack.pop()
        if isinstance(item, list):
            stack += item
        elif isinstance(item, dict):
            yield item
            stack += item.values()


def first_text(value):
    if isinstance(value, list):
        value = value[0] if value else ""
    if isinstance(value, dict):
        value = value.get("name", "")
    return html.unescape(str(value)).strip() if value not in (None, "") else ""


def number(kind, *texts):
    pattern = {"episode": r"(?:episode|\bep)[\s._-]*#?(\d+)",
               "season": r"(?:season|\bs)[\s._-]*(\d+)"}[kind]
    for text in texts:
        found = re.search(pattern, text, re.I)
        if found:
            return found.group(1)
    return ""


def details(page, link, ott, lang, title=""):
    info = dict.fromkeys(("serial", "name", "episode", "season", "ott", "lang", "date", "day"), "")
    info["ott"], info["lang"] = ott, lang
    # JavaScript sites return homepage details for every link, so skip them
    home = meta(page, "url")
    if home and urlparse(home).path in ("", "/") and urlparse(link).path not in ("", "/"):
        page = ""
    kinds = ("TVEpisode", "Episode", "Movie", "VideoObject", "TVSeries")
    objects = [o for o in json_ld(page) if first_text(o.get("@type")) in kinds]
    objects.sort(key=lambda o: kinds.index(first_text(o["@type"])))
    data = objects[0] if objects else {}

    heading = title or meta(page, "title") or first_text(data.get("name"))
    if not heading:
        heading = unquote(link.rstrip("/").split("/")[-1]).split("--")[0].replace("-", " ").title()
    thumb = data.get("thumbnailUrl") or data.get("image")
    if isinstance(thumb, list):
        thumb = thumb[0] if thumb else ""
    if isinstance(thumb, dict):
        thumb = thumb.get("url", "")
    thumb = meta(page, "image") or (thumb if isinstance(thumb, str) else "")
    info["image"] = urljoin(link, thumb) if thumb else ""
    season = data.get("partOfSeason")
    season = season if isinstance(season, dict) else {}
    info["serial"] = (first_text(data.get("partOfSeries") or season.get("partOfSeries"))
                      or re.split(r"\s*(?:\||season\b|episode\b|\bs\d+\b)", heading, flags=re.I)[0].strip(" -:")
                      or heading)
    info["name"] = first_text(data.get("name")) or heading
    info["episode"] = first_text(data.get("episodeNumber")) or number("episode", heading, link)
    info["season"] = first_text(season.get("seasonNumber")) or number("season", heading, link)
    info["lang"] = lang or first_text(data.get("inLanguage"))
    raw = first_text(data.get("datePublished") or data.get("uploadDate"))
    try:
        date = dt.date.fromisoformat(raw[:10])
        info["date"], info["day"] = date.strftime("%d-%m-%Y"), date.strftime("%A")
    except ValueError:
        pass
    return info


def message(info, link):
    v = {k: val[:90] or "N/A" for k, val in info.items()}
    return (
        "⚡ #First_On_avrcinemax.com #New Episodes\n\n"
        f"Serial Name: {v['serial']}\n"
        f"Episode Name: {v['name']}\n"
        f"Episode Number: {v['episode']}\n"
        f"Season Number: {v['season']}\n"
        f"From OTT: {v['ott']}\n"
        f"Language: {v['lang']}\n"
        f"Release Date: {v['date']}\n"
        f"Release Day: {v['day']}\n\n"
        f"Link: {link}\n\n"
        "Thanks For Using Notification Bot 🔥"
    )


async def broadcast(bot, text, link, image=""):
    button = InlineKeyboardMarkup([[InlineKeyboardButton("▶️ Watch Now", url=link, style="success")]])
    for (chat_id,) in db.execute("SELECT id FROM users").fetchall():
        for _ in range(2):
            try:
                if image:
                    await bot.send_photo(chat_id, image, caption=text, reply_markup=button)
                else:
                    await bot.send_message(chat_id, text, reply_markup=button)
            except RetryAfter as e:
                wait = e.retry_after
                await asyncio.sleep(getattr(wait, "total_seconds", lambda: wait)() + 1)
                continue
            except Forbidden:
                db.execute("DELETE FROM users WHERE id=?", (chat_id,))
                db.commit()
            except TelegramError as e:
                print(chat_id, e)
                if image:  # if the image fails, send text only
                    image = ""
                    continue
            break
        await asyncio.sleep(0.05)


def order(entry):
    info = entry[1]
    return (info["serial"].lower(), int(info["season"]) if info["season"].isdigit() else 0,
            int(info["episode"]) if info["episode"].isdigit() else 0)


async def process(bot, client, key, links, ott, lang, titles, sid=None, serial=""):
    """Find new links and send them by serial, season, episode"""
    if not links:
        return "No links found."
    seen = {row[0] for row in db.execute("SELECT link FROM releases")}
    fresh = [u for u in dict.fromkeys(links) if u not in seen]
    if not db.execute("SELECT 1 FROM state WHERE key=?", (key,)).fetchone():
        db.executemany("INSERT OR IGNORE INTO releases VALUES (?, ?)",
                       [(u, u.rstrip("/").split("/")[-1]) for u in fresh])
        db.execute("INSERT INTO state VALUES (?)", (key,))
        db.commit()
        return f"First check: saved {len(fresh)} old links."
    batch = []
    for link in fresh[:MAX_SEND]:
        try:
            r = await client.get(link)
            page = r.raise_for_status().text
        except httpx.HTTPError as e:
            print(link, e)  # will retry on the next check
            continue
        if sid is not None and not (meta(page, "title") and meta(page, "image")):
            page = await render(link) or page
        info = details(page, link, ott, lang, titles.get(link, ""))
        info["serial"] = serial or info["serial"]
        if sid is None:
            info["image"] = API_IMAGES.get(link) or info["image"]
        batch.append((link, info))
    for link, info in sorted(batch, key=order):
        await broadcast(bot, message(info, link), link, info["image"])
        db.execute("INSERT OR IGNORE INTO releases VALUES (?, ?)", (link, f"{info['serial']} - {info['name']}"))
        db.commit()
    return f"Total {len(links)}, new {len(fresh)}, sent {len(batch)}"


async def check_site(bot):
    report = []
    headers = {"User-Agent": "Mozilla/5.0 (NotificationBot)"}
    async with httpx.AsyncClient(timeout=30, follow_redirects=True, headers=headers) as client:
        jobs = [(None, "seeded", None, "AVR Cinemax", "", "")]
        jobs += [(url, f"seeded:{i}", i, ott, lang, serial or "") for i, url, ott, lang, serial
                 in db.execute("SELECT id, url, ott, lang, serial FROM sources").fetchall()]
        for url, key, sid, ott, lang, serial in jobs:
            name = f"#{sid} {serial or ott}" if sid else "Main site"
            try:
                titles = {}
                if url:
                    links = await source_links(client, url, serial)
                elif get("token"):
                    titles = await api_links(client)
                    links = list(titles)
                else:
                    links = await fetch_links(client, SITEMAP)
                report.append(f"{name}: {await process(bot, client, key, links, ott, lang, titles, sid, serial)}")
            except (httpx.HTTPError, httpx.InvalidURL, ET.ParseError, ValueError, KeyError, TypeError) as e:
                report.append(f"{name}: check failed ({e})"[:300])
    return "\n".join(report)[:4000]


def add_source(text):
    """Format: Serial name | LINK | OTT (optional) | Language (optional)"""
    serial, url, ott, lang = ([p.strip() for p in text.split("|")] + ["", "", ""])[:4]
    u = urlparse(url)
    if not serial or u.scheme != "https" or not u.hostname or " " in url:
        return "❌ Send: Serial name | https://serial-link"
    ott = ott or u.hostname.removeprefix("www.")
    cur = db.execute("INSERT OR IGNORE INTO sources (url, ott, lang, serial) VALUES (?, ?, ?, ?)",
                     (url, ott, lang, serial))
    db.commit()
    if not cur.rowcount:
        return "This link is already added."
    return "✅ Serial added. Send /check now so old episodes get saved."


def source_list():
    rows = db.execute("SELECT id, url, COALESCE(NULLIF(serial, ''), ott) FROM sources").fetchall()
    text = "\n".join(f"#{i} {name}\n{url}" for i, url, name in rows)[:4000] or "No serials added."
    keys = [[InlineKeyboardButton(f"🗑 Delete #{i} {name}"[:60], callback_data=f"del:{i}", style="danger")]
            for i, url, name in rows]
    return text, InlineKeyboardMarkup(keys)


lock = asyncio.Lock()


async def run_check(bot):
    async with lock:
        return await check_site(bot)


async def job(context: ContextTypes.DEFAULT_TYPE):
    print(await run_check(context.bot))


async def check(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(await run_check(context.bot))


async def add(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = update.message.text.partition(" ")[2]
    await update.message.reply_text(add_source(text))


async def post(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Send a notification manually"""
    msg = update.message
    raw = msg.text or msg.caption or ""
    parts = [p.strip() for p in raw.partition(" ")[2].split("|")]
    image = msg.photo[-1].file_id if msg.photo else ""
    if len(parts) == 9:
        image = parts.pop() or image
    try:
        link, serial, name, episode, season, ott, lang, date = parts
        day = dt.datetime.strptime(date, "%d-%m-%Y")
        if urlparse(link).scheme != "https":
            raise ValueError
    except ValueError:
        await update.message.reply_text(
            "Format:\n/post LINK | Serial | Episode name | Episode | Season | OTT | Language | DD-MM-YYYY")
        return
    info = dict(serial=serial, name=name, episode=episode, season=season, ott=ott,
                lang=lang, date=date, day=day.strftime("%A"))
    async with lock:
        await broadcast(context.bot, message(info, link), link, image)
        db.execute("INSERT OR REPLACE INTO releases VALUES (?, ?)", (link, f"{serial} - {name}"))
        db.commit()
    await update.message.reply_text("✅ Sent.")


async def preview(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/preview LINK: only the admin sees the sample"""
    if not context.args or urlparse(context.args[0]).scheme != "https":
        await update.message.reply_text("Usage: /preview https://...")
        return
    link = context.args[0]
    try:
        async with httpx.AsyncClient(timeout=30, follow_redirects=True) as client:
            page = (await client.get(link)).raise_for_status().text
    except (httpx.HTTPError, httpx.InvalidURL) as e:
        await update.message.reply_text(f"Could not open the page: {e}"[:500])
        return
    ott = urlparse(link).hostname.removeprefix("www.")
    info = details(page, link, ott, "")
    text = message(info, link)
    if info["image"]:
        try:
            await update.message.reply_photo(info["image"], caption=text)
            return
        except TelegramError as e:
            print(e)
    await update.message.reply_text(text)


def main():
    app = Application.builder().token(TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("stop", stop))
    app.add_handler(CommandHandler("latest", latest))
    app.add_handler(CommandHandler("check", check, filters.User(ADMIN_ID)))
    admin = filters.User(ADMIN_ID) & filters.ChatType.PRIVATE
    app.add_handler(CommandHandler("panel", panel, admin))
    app.add_handler(CommandHandler("add", add, admin))
    app.add_handler(CommandHandler("post", post, admin))
    app.add_handler(MessageHandler(admin & filters.PHOTO & filters.CaptionRegex(r"^/post\b"), post))
    app.add_handler(CommandHandler("preview", preview, admin))
    app.add_handler(CallbackQueryHandler(button))
    app.add_handler(MessageHandler(admin & filters.TEXT & ~filters.COMMAND, admin_input))
    app.job_queue.run_repeating(job, interval=INTERVAL, first=10)
    app.run_polling()


if __name__ == "__main__":
    main()

     
