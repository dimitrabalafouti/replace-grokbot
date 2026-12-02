"""Telegram bot that searches X (Twitter) using the logged-in Chrome on this VPS.

Commands (only the owner can use them; the first person to /start becomes owner
unless OWNER_ID is set):
  /search <query>          latest posts matching an X search query
  /watch <minutes> <query> check a query on a schedule, send only new posts
  /watches                 list active watches
  /unwatch <id>            stop a watch
  any plain text           treated as /search
"""

import asyncio
import html
import json
import logging
import os
import random
import uuid
from pathlib import Path
from urllib.parse import quote

from playwright.async_api import async_playwright
from telegram import Update
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

logging.basicConfig(format="%(asctime)s %(levelname)s %(message)s", level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("xbot")

TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
CDP_URL = os.environ.get("CDP_URL", "http://127.0.0.1:9222")
OWNER_ID = os.environ.get("OWNER_ID")
DATA_DIR = Path(os.environ.get("DATA_DIR", "/opt/xbot/data"))
MIN_INTERVAL_MIN = 15
DEFAULT_RESULTS = 10

DATA_DIR.mkdir(parents=True, exist_ok=True)
STATE_FILE = DATA_DIR / "state.json"


def load_state() -> dict:
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text())
    return {"owner": int(OWNER_ID) if OWNER_ID else None, "watches": {}}


def save_state() -> None:
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2))
    tmp.replace(STATE_FILE)


state = load_state()

# ---------------------------------------------------------------- X scraping

browser_lock = asyncio.Lock()
_pw = None
_browser = None

EXTRACT_JS = """() => [...document.querySelectorAll('article[data-testid="tweet"]')].map(a => {
  const t = a.querySelector('time');
  const link = t ? t.closest('a') : null;
  const user = a.querySelector('[data-testid="User-Name"]');
  const txt = a.querySelector('[data-testid="tweetText"]');
  return {
    url: link ? link.href : null,
    time: t ? t.getAttribute('datetime') : null,
    user: user ? user.innerText.replace(/\\n/g, ' ') : '',
    text: txt ? txt.innerText : '',
  };
}).filter(p => p.url)"""


async def get_browser():
    global _pw, _browser
    if _browser is not None and _browser.is_connected():
        return _browser
    if _pw is None:
        _pw = await async_playwright().start()
    _browser = await _pw.chromium.connect_over_cdp(CDP_URL)
    return _browser


async def search_x(query: str, limit: int = DEFAULT_RESULTS) -> list[dict]:
    """Open X's 'Latest' search for the query in a new tab and collect posts."""
    async with browser_lock:
        browser = await get_browser()
        page = await browser.contexts[0].new_page()
        try:
            url = f"https://x.com/search?q={quote(query)}&src=typed_query&f=live"
            await page.goto(url, wait_until="domcontentloaded", timeout=45000)
            try:
                await page.wait_for_selector('article[data-testid="tweet"]', timeout=45000)
            except Exception:
                if "/login" in page.url or "/flow/" in page.url:
                    raise RuntimeError(
                        "X logged the VPS out. Log in again through the noVNC page."
                    )
                return []
            posts: dict[str, dict] = {}
            for _ in range(8):
                for p in await page.evaluate(EXTRACT_JS):
                    posts.setdefault(p["url"], p)
                if len(posts) >= limit:
                    break
                await page.mouse.wheel(0, 2500)
                await page.wait_for_timeout(random.randint(1500, 3000))
            return list(posts.values())[:limit]
        finally:
            await page.close()


# ---------------------------------------------------------------- Telegram


def fmt_post(p: dict) -> str:
    text = p["text"] if len(p["text"]) <= 700 else p["text"][:700] + "…"
    when = (p["time"] or "")[:16].replace("T", " ")
    return (
        f"<b>{html.escape(p['user'])}</b>\n"
        f"{html.escape(text)}\n"
        f"<a href=\"{html.escape(p['url'])}\">open</a> · {when} UTC"
    )


async def send_posts(bot, chat_id: int, header: str, posts: list[dict]) -> None:
    if not posts:
        await bot.send_message(chat_id, f"{header}\nNo posts found.")
        return
    msg = f"<b>{html.escape(header)}</b>"
    for p in posts:
        block = "\n\n" + fmt_post(p)
        if len(msg) + len(block) > 3900:
            await bot.send_message(chat_id, msg, parse_mode="HTML", disable_web_page_preview=True)
            msg = ""
        msg += block
    if msg.strip():
        await bot.send_message(chat_id, msg, parse_mode="HTML", disable_web_page_preview=True)


def authorized(update: Update) -> bool:
    uid = update.effective_user.id
    if state["owner"] is None:
        state["owner"] = uid
        save_state()
        log.info("Owner set to %s", uid)
        return True
    return uid == state["owner"]


async def guard(update: Update) -> bool:
    if authorized(update):
        return True
    await update.effective_message.reply_text("This bot is private.")
    return False


HELP = (
    "Send any text to search X (latest posts).\n\n"
    "/search &lt;query&gt; – search now\n"
    f"/watch &lt;minutes&gt; &lt;query&gt; – check every N minutes (min {MIN_INTERVAL_MIN}), send only new posts\n"
    "/watches – list watches\n"
    "/unwatch &lt;id&gt; – stop a watch\n\n"
    "X search operators work, e.g.\n"
    '<code>"ai agents" lang:en -filter:replies min_faves:20</code>\n'
    "<code>from:elonmusk since:2026-12-01</code>"
)


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if await guard(update):
        await update.message.reply_text(HELP, parse_mode="HTML")


async def do_search(update: Update, query: str) -> None:
    query = query.strip()
    if not query:
        await update.message.reply_text("Usage: /search <query>")
        return
    await update.message.reply_text(f"Searching X for: {query}")
    try:
        posts = await search_x(query)
    except Exception as e:
        log.exception("search failed")
        await update.message.reply_text(f"Search failed: {e}")
        return
    await send_posts(update.get_bot(), update.effective_chat.id, f"Results for “{query}”", posts)


async def cmd_search(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if await guard(update):
        await do_search(update, " ".join(context.args))


async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if await guard(update):
        await do_search(update, update.message.text)


async def run_watch(context: ContextTypes.DEFAULT_TYPE) -> None:
    wid = context.job.data
    w = state["watches"].get(wid)
    if not w:
        context.job.schedule_removal()
        return
    try:
        posts = await search_x(w["query"], 20)
    except Exception as e:
        log.exception("watch %s failed", wid)
        await context.bot.send_message(w["chat"], f"Watch {wid} failed: {e}")
        return
    seen = set(w["seen"])
    new = [p for p in posts if p["url"] not in seen]
    w["seen"] = ([p["url"] for p in new] + w["seen"])[:500]
    save_state()
    if new:
        await send_posts(context.bot, w["chat"], f"🔔 New posts for “{w['query']}”", new)


def schedule_watch(app: Application, wid: str, w: dict, first: float | None = None) -> None:
    interval = w["interval"] * 60 + random.randint(0, 90)
    app.job_queue.run_repeating(
        run_watch, interval=interval, first=first if first is not None else interval,
        data=wid, name=wid,
    )


async def cmd_watch(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await guard(update):
        return
    if len(context.args) < 2 or not context.args[0].isdigit():
        await update.message.reply_text("Usage: /watch <minutes> <query>\nExample: /watch 60 \"ai agents\" lang:en")
        return
    interval = max(MIN_INTERVAL_MIN, int(context.args[0]))
    query = " ".join(context.args[1:])
    await update.message.reply_text(f"Setting up watch for: {query} (every {interval} min)…")
    try:
        posts = await search_x(query, 20)
    except Exception as e:
        await update.message.reply_text(f"Search failed, watch not created: {e}")
        return
    wid = uuid.uuid4().hex[:6]
    w = {"query": query, "interval": interval, "chat": update.effective_chat.id,
         "seen": [p["url"] for p in posts]}
    state["watches"][wid] = w
    save_state()
    schedule_watch(context.application, wid, w)
    await send_posts(context.bot, w["chat"], f"Watch {wid} created. Current latest for “{query}”", posts[:5])
    await update.message.reply_text(f"From now on I'll send new posts only. Stop with /unwatch {wid}")


async def cmd_watches(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await guard(update):
        return
    if not state["watches"]:
        await update.message.reply_text("No watches. Add one with /watch <minutes> <query>")
        return
    lines = [f"{wid} – every {w['interval']} min – {w['query']}" for wid, w in state["watches"].items()]
    await update.message.reply_text("\n".join(lines))


async def cmd_unwatch(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await guard(update):
        return
    wid = context.args[0] if context.args else ""
    if wid not in state["watches"]:
        await update.message.reply_text("Unknown id. See /watches")
        return
    del state["watches"][wid]
    save_state()
    for job in context.job_queue.get_jobs_by_name(wid):
        job.schedule_removal()
    await update.message.reply_text(f"Stopped watch {wid}.")


async def post_init(app: Application) -> None:
    for i, (wid, w) in enumerate(state["watches"].items()):
        schedule_watch(app, wid, w, first=60 + i * 45)
    log.info("Bot started with %d watches", len(state["watches"]))


def main() -> None:
    app = Application.builder().token(TOKEN).post_init(post_init).build()
    app.add_handler(CommandHandler(["start", "help"], cmd_start))
    app.add_handler(CommandHandler("search", cmd_search))
    app.add_handler(CommandHandler("watch", cmd_watch))
    app.add_handler(CommandHandler("watches", cmd_watches))
    app.add_handler(CommandHandler("unwatch", cmd_unwatch))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    app.run_polling()


if __name__ == "__main__":
    main()
