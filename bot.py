import asyncio
import html
import json
import logging
import os
import re
import time as pytime
from datetime import datetime, timezone

import httpx
from dotenv import load_dotenv
from langchain_core.messages import HumanMessage
from langchain_google_genai import ChatGoogleGenerativeAI
from langchain_tavily import TavilySearch
from telegram import BotCommand, Update
from telegram.error import BadRequest, NetworkError
from telegram.ext import (
    Application,
    ApplicationBuilder,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

load_dotenv()
logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)

GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite")
llm = ChatGoogleGenerativeAI(model=GEMINI_MODEL)

search_tool = TavilySearch(
    max_results=3,
    search_depth="basic",
    topic="news",
)

SYSTEM_PROMPT = """You are the Chief Editor of 'THE TELEGRAM DAILY'.
Write original, plagiarism-free, concise summaries using ONLY these Telegram HTML tags:
<b>, <i>, <code>, <a href='...'>. Do NOT use Markdown (** or ##) or unescaped < and > symbols.

Format strictly like this:
<b>📰 THE {topic} GAZETTE</b>

<b>🚨 BREAKING: [Headline]</b>
[Short 1-2 sentence summary]

<b>🌐 TOP STORIES:</b>
• <b>[Title]</b>: [Short summary] (<a href='[URL]'>Source</a>)

---
<b>🖋️ EDITORIAL:</b> [Witty 2-sentence wrap-up]
"""

REDIS_HASH_KEY = "telegram_daily:subscribers"
_ptb_app: Application | None = None
_ptb_lock = asyncio.Lock()


def _redis_config() -> tuple[str, str]:
    url = os.environ.get("UPSTASH_REDIS_REST_URL", "").rstrip("/")
    token = os.environ.get("UPSTASH_REDIS_REST_TOKEN", "")
    if not url or not token:
        raise RuntimeError(
            "Missing UPSTASH_REDIS_REST_URL or UPSTASH_REDIS_REST_TOKEN."
        )
    return url, token


async def _redis_command(*args: str):
    url, token = _redis_config()
    async with httpx.AsyncClient(timeout=10.0) as client:
        resp = await client.post(
            url,
            headers={"Authorization": f"Bearer {token}"},
            json=list(args),
        )
        resp.raise_for_status()
        data = resp.json()
        if data.get("error"):
            raise RuntimeError(f"Upstash Redis error: {data['error']}")
        return data.get("result")


async def get_all_subscribers() -> dict[str, dict[str, str]]:
    raw = await _redis_command("HGETALL", REDIS_HASH_KEY)
    if not raw or not isinstance(raw, list):
        return {}

    subscribers: dict[str, dict[str, str]] = {}
    for i in range(0, len(raw) - 1, 2):
        uid = str(raw[i])
        val = raw[i + 1]
        if isinstance(val, str):
            try:
                parsed = json.loads(val)
                if isinstance(parsed, dict):
                    subscribers[uid] = {
                        "topic": str(parsed.get("topic", "Technology")),
                        "time": str(parsed.get("time", "08:00")),
                    }
                    continue
            except json.JSONDecodeError:
                pass
            subscribers[uid] = {"topic": val, "time": "08:00"}
    return subscribers


async def update_user(
    user_id: int,
    topic: str | None = None,
    delivery_time: str | None = None,
) -> dict[str, str]:
    uid = str(user_id)
    subscribers = await get_all_subscribers()
    current = subscribers.get(uid, {"topic": "Technology", "time": "08:00"})

    if topic:
        current["topic"] = topic
    if delivery_time:
        current["time"] = delivery_time

    await _redis_command("HSET", REDIS_HASH_KEY, uid, json.dumps(current))
    return current


def _extract_text(content) -> str:
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict) and block.get("text"):
                parts.append(str(block["text"]))
        return "".join(parts).strip()
    return str(content or "").strip()


def _format_search_results(raw_results) -> str:
    if isinstance(raw_results, str):
        try:
            raw_results = json.loads(raw_results)
        except json.JSONDecodeError:
            return raw_results[:2000]

    items = []
    if isinstance(raw_results, dict):
        items = raw_results.get("results", [])
    elif isinstance(raw_results, list):
        items = raw_results

    if not items:
        return str(raw_results)[:2000]

    lines = []
    for idx, item in enumerate(items[:3], start=1):
        if not isinstance(item, dict):
            lines.append(f"{idx}. {str(item)[:300]}")
            continue
        title = str(item.get("title", "Untitled")).strip()
        url = str(item.get("url", "")).strip()
        snippet = str(item.get("content", "")).strip()[:320]
        lines.append(f"{idx}. Title: {title}\n   URL: {url}\n   Snippet: {snippet}")

    return "\n\n".join(lines)


def _strip_html_tags(text: str) -> str:
    text = re.sub(
        r"<a\s+href=['\"](.*?)['\"]>(.*?)</a>",
        r"\2 (\1)",
        text,
        flags=re.IGNORECASE,
    )
    return re.sub(r"<[^>]+>", "", text)


def _trim_for_telegram(text: str, limit: int = 4000) -> str:
    if len(text) <= limit:
        return text
    return text[: limit - 20].rstrip() + "\n\n<i>(Trimmed)</i>"


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    welcome_msg = (
        "👋 <b>Welcome to your AI News Desk!</b>\n\n"
        "1️⃣ <b>Instant News:</b> Type any topic (e.g., 'Tesla') for live news right now.\n"
        "2️⃣ <b>Daily Topic:</b> Type <code>/setdaily [topic]</code>\n"
        "3️⃣ <b>Daily Time:</b> Type <code>/settime HH:MM</code> (24-hour UTC format)\n"
        "4️⃣ <b>Bot Info:</b> Type <code>/about</code>\n\n"
        "<i>Example: /settime 02:30</i>"
    )
    await update.message.reply_text(welcome_msg, parse_mode="HTML")


async def about(update: Update, context: ContextTypes.DEFAULT_TYPE):
    about_msg = (
        "📰 <b>About The Telegram Daily</b>\n\n"
        "Your personal AI-powered newsroom delivering real-time, "
        "noise-free briefings straight to your chat.\n\n"
        "⚙️ <b>How It Works:</b>\n"
        "• <b>Live Search:</b> Powered by Tavily Search for fresh news & sources\n"
        "• <b>AI Editor:</b> Summarized into a crisp daily digest by Gemini\n"
        "• <b>Custom Schedule:</b> Automated daily delivery on your chosen topic\n\n"
        "📌 <b>Commands:</b>\n"
        "• <code>/start</code> — Quick start guide\n"
        "• <code>/setdaily [topic]</code> — Set your daily news topic\n"
        "• <code>/settime HH:MM</code> — Set your daily delivery time (UTC)\n"
        "• <code>/about</code> — View bot information\n\n"
        "📄 <i>Open-source under the MIT License.</i>"
    )
    await update.message.reply_text(about_msg, parse_mode="HTML")


async def set_daily(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        await update.message.reply_text(
            "⚠️ Please provide a topic! Example: <code>/setdaily AI</code>",
            parse_mode="HTML",
        )
        return

    topic = html.escape(" ".join(context.args).strip())
    user_id = update.message.chat_id
    updated = await update_user(user_id, topic=topic)

    await update.message.reply_text(
        f"✅ <b>Topic Updated!</b>\nI will send you news on <b>{topic}</b> daily at {updated['time']} UTC.",
        parse_mode="HTML",
    )


async def set_time(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        await update.message.reply_text(
            "⚠️ Please provide a time in 24-hour UTC format! Example: <code>/settime 03:00</code>",
            parse_mode="HTML",
        )
        return

    time_str = context.args[0].strip()
    user_id = update.message.chat_id

    try:
        hour, minute = map(int, time_str.split(":"))
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            raise ValueError()
    except ValueError:
        await update.message.reply_text(
            "❌ Invalid format. Please use HH:MM (e.g., 14:30 or 02:00).",
            parse_mode="HTML",
        )
        return

    normalized_time = f"{hour:02d}:{minute:02d}"
    updated = await update_user(user_id, delivery_time=normalized_time)

    topic = html.escape(updated["topic"])
    await update.message.reply_text(
        f"⏰ <b>Time Updated!</b>\nI will now send your <b>{topic}</b> paper at <b>{normalized_time} UTC</b>.",
        parse_mode="HTML",
    )


async def generate_newspaper(topic: str, today: str) -> str:
    t0 = pytime.perf_counter()

    raw_results = await asyncio.wait_for(
        search_tool.ainvoke(f"{topic} latest news {today}"),
        timeout=15.0,
    )
    t1 = pytime.perf_counter()
    logging.info("Tavily finished in %.2fs for topic='%s'", t1 - t0, topic)

    compact_news = _format_search_results(raw_results)
    prompt = (
        f"{SYSTEM_PROMPT.format(topic=topic.upper())}\n\n"
        f"Date: {today}\n"
        f"Topic: {topic}\n"
        f"News Data:\n{compact_news}"
    )

    response = await asyncio.wait_for(
        llm.ainvoke([HumanMessage(content=prompt)]),
        timeout=30.0,
    )
    t2 = pytime.perf_counter()
    logging.info("Gemini finished in %.2fs (total: %.2fs)", t2 - t1, t2 - t0)

    text = _extract_text(response.content)
    if not text:
        raise ValueError("Empty response returned from Gemini.")
    return _trim_for_telegram(text)


async def _send_formatted(send_fn, news_content: str):
    try:
        await send_fn(
            text=news_content,
            parse_mode="HTML",
            disable_web_page_preview=False,
        )
    except BadRequest as exc:
        logging.warning("HTML parse fallback triggered: %s", exc)
        await send_fn(
            text=_strip_html_tags(news_content),
            disable_web_page_preview=False,
        )


async def _deliver_reply(
    update: Update,
    status_msg,
    text: str,
    use_html: bool = False,
):
    kwargs = {"text": text, "disable_web_page_preview": False}
    if use_html:
        kwargs["parse_mode"] = "HTML"

    try:
        await status_msg.edit_text(**kwargs)
    except NetworkError as exc:
        logging.warning("edit_text network error (%s); sending new message.", exc)
        await update.message.reply_text(**kwargs)


async def handle_instant_news(update: Update, context: ContextTypes.DEFAULT_TYPE):
    raw_topic = (update.message.text or "").strip()
    if not raw_topic:
        return

    safe_topic = html.escape(raw_topic)
    today = datetime.now(timezone.utc).strftime("%B %d, %Y")

    status_msg = await update.message.reply_text(
        f"⚡ <i>Fetching <b>{safe_topic}</b>...</i>",
        parse_mode="HTML",
    )

    try:
        news_content = await generate_newspaper(raw_topic, today)
        try:
            await _deliver_reply(update, status_msg, news_content, use_html=True)
        except BadRequest as exc:
            logging.warning("HTML parse fallback triggered: %s", exc)
            await _deliver_reply(
                update,
                status_msg,
                _strip_html_tags(news_content),
                use_html=False,
            )
    except asyncio.TimeoutError:
        logging.error("Timeout while fetching news for '%s'", raw_topic)
        await _deliver_reply(
            update,
            status_msg,
            "⏱️ Request timed out. Please try a specific news topic and try again.",
            use_html=False,
        )
    except Exception as exc:
        logging.exception("Error fetching instant news for '%s': %s", raw_topic, exc)
        await _deliver_reply(
            update,
            status_msg,
            f"❌ Sorry, I encountered an error ({type(exc).__name__}). Please try again.",
            use_html=False,
        )


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE):
    if isinstance(context.error, NetworkError):
        logging.warning("Transient Telegram network error: %s", context.error)
    else:
        logging.error("Unhandled bot error: %s", context.error, exc_info=context.error)


async def get_bot_application() -> Application:
    """Initializes and caches a webhook-mode python-telegram-bot Application."""
    global _ptb_app
    if _ptb_app is not None:
        return _ptb_app

    async with _ptb_lock:
        if _ptb_app is not None:
            return _ptb_app

        token = os.environ.get("TELEGRAM_BOT_TOKEN")
        if not token:
            raise RuntimeError("Missing TELEGRAM_BOT_TOKEN.")

        app = ApplicationBuilder().token(token).updater(None).build()
        app.add_handler(CommandHandler("start", start))
        app.add_handler(CommandHandler("about", about))
        app.add_handler(CommandHandler("setdaily", set_daily))
        app.add_handler(CommandHandler("settime", set_time))
        app.add_handler(
            MessageHandler(filters.TEXT & (~filters.COMMAND), handle_instant_news)
        )
        app.add_error_handler(error_handler)

        await app.initialize()
        try:
            await app.bot.set_my_commands([
                BotCommand("start", "Start the bot and view quick instructions"),
                BotCommand("setdaily", "Set your daily news topic"),
                BotCommand("settime", "Set daily delivery time (HH:MM UTC)"),
                BotCommand("about", "About this AI News Bot"),
            ])
        except Exception as exc:
            logging.warning("Could not register bot commands: %s", exc)

        _ptb_app = app
        return _ptb_app


async def run_daily_digest_batch(target_hour_utc: str | None = None) -> dict:
    """Sends digests to subscribers matching the current UTC hour (HH)."""
    app = await get_bot_application()
    subscribers = await get_all_subscribers()
    now_utc = datetime.now(timezone.utc)
    today = now_utc.strftime("%B %d, %Y")
    hour_prefix = target_hour_utc or now_utc.strftime("%H")

    sent = 0
    failed = 0

    for chat_id_str, data in subscribers.items():
        scheduled_time = data.get("time", "08:00")
        if not scheduled_time.startswith(f"{hour_prefix}:"):
            continue

        topic = data.get("topic", "Technology")
        try:
            news_content = await generate_newspaper(topic, today)
            await _send_formatted(
                lambda **kwargs: app.bot.send_message(
                    chat_id=int(chat_id_str), **kwargs
                ),
                news_content,
            )
            sent += 1
        except Exception as exc:
            logging.exception("Failed daily digest for %s: %s", chat_id_str, exc)
            failed += 1

    return {"utc_hour": hour_prefix, "sent": sent, "failed": failed}
    
