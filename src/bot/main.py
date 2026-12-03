"""Main bot entry point with aiogram + FastAPI webhooks."""

import asyncio
import logging
import os
import hmac
from contextlib import asynccontextmanager
from dotenv import load_dotenv
from fastapi import FastAPI, Request, HTTPException
from aiogram import Bot, Dispatcher, types
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.filters import Command
from aiogram.dispatcher.middlewares.base import BaseMiddleware
from src.utils.doppler import get_secret
from src.utils.logging_config import setup_logging, get_logger
from src.bot.auth import AuthorizedOnly

# Load .env file if it exists (for local development)
load_dotenv()
from src.db.database import init_db
from src.bot.handlers import (
    plan_handler,
    tasks_handler,
    profile_handler,
    ai_handler,
    news_handler,
    digest_handler,
    health_handler,
    move_handler,
    events_handler,
    note_handler,
)
from src.bot.scheduler import init_scheduler
from src.workers.currency_monitor import CurrencyMonitor
from src.workers.water_cut_monitor import WaterCutMonitor
from src.workers.outage_monitor import OutageMonitor

logger = get_logger(__name__)

# Global variables for webhook handling
app: FastAPI = None
bot: Bot = None
dp: Dispatcher = None
webhook_secret: str = None


class DebugMiddleware(BaseMiddleware):
    """Log all messages for debugging."""

    async def __call__(self, handler, event, data):
        if isinstance(event, types.Message):
            logger.info(
                f"📨 Middleware: Got message '{event.text}' from user {event.from_user.id}"
            )
        return await handler(event, data)


async def start_command(message: types.Message):
    """Handle /start command."""
    await message.reply(
        "👋 Привет! Я AI-помощник по планированию задач.\n\n"
        "Используй /info для полного списка всех команд."
    )


async def ping_command(message: types.Message):
    """Handle /ping command - check bot is alive."""
    await message.reply("🏓 pong")


async def debug_command(message: types.Message):
    """Show debug info (no auth required for initial setup)."""
    user_id = message.from_user.id
    chat_id = message.chat.id
    await message.reply(
        f"🔍 DEBUG INFO:\n"
        f"Your user_id: {user_id}\n"
        f"Chat ID: {chat_id}\n"
        f"Message type: {message.chat.type}\n\n"
        f"Используй эти значения для TELEGRAM_USER_ID и TELEGRAM_CHAT_ID"
    )


async def info_command(message: types.Message):
    """Handle /info command - show all available commands."""
    await message.reply(
        "КОМАНДЫ:\n\n"
        "ЗАДАЧИ:\n"
        "/plan <текст> - добавить задачу\n"
        "/tasks - показать все задачи\n"
        "/move <сегодня|завтра> - перенести просроченные\n\n"
        "ПРОФИЛЬ:\n"
        "/me - показать профиль\n"
        "/me <текст> - обновить предпочтения\n\n"
        "ПРАВИЛА AI:\n"
        "/airules - показать правила\n"
        "/aiadd <правило> - добавить правило\n"
        "/aidel <id> - удалить правило\n"
        "/aireset - удалить все правила\n\n"
        "НОВОСТИ:\n"
        "/newsprompt - показать промпт\n"
        "/newsset <текст> - установить промпт\n"
        "/newsreset - вернуть default\n\n"
        "ДАЙДЖЕСТ:\n"
        "/digest - отправить дайджест сейчас\n"
        "(обычно в 08:00)\n"
        "/note <текст> - подпись для Маши в следующем дайджесте\n\n"
        "СОБЫТИЯ:\n"
        "/events - мероприятия в Тбилиси на неделю\n\n"
        "СИСТЕМА:\n"
        "/health - проверить статус всех сервисов\n\n"
        "ПРИМЕРЫ:\n"
        "/plan в пн вечером концерт\n"
        "/me просыпаюсь в 11:00\n"
        "/aiadd встречи только в четверг\n"
        "/newsset только политика и экономика\n"
        "/move завтра\n"
    )


async def setup_dispatcher(bot: Bot) -> Dispatcher:
    """Setup dispatcher with all routers and handlers."""
    storage = MemoryStorage()
    dp = Dispatcher(storage=storage)

    # Register middleware for debugging
    dp.message.middleware(DebugMiddleware())
    logger.info("✓ Debug middleware registered")

    # Register routers (digest_handler first, before plan_handler's catch-all)
    logger.info("Registering routers...")
    dp.include_router(digest_handler.router)
    logger.info("  ✓ digest_handler router registered")
    dp.include_router(tasks_handler.router)
    logger.info("  ✓ tasks_handler router registered")
    dp.include_router(move_handler.router)
    logger.info("  ✓ move_handler router registered")
    dp.include_router(profile_handler.router)
    logger.info("  ✓ profile_handler router registered")
    dp.include_router(ai_handler.router)
    logger.info("  ✓ ai_handler router registered")
    dp.include_router(news_handler.router)
    logger.info("  ✓ news_handler router registered")
    dp.include_router(health_handler.router)
    logger.info("  ✓ health_handler router registered")
    dp.include_router(events_handler.router)
    logger.info("  ✓ events_handler router registered")
    dp.include_router(note_handler.router)
    logger.info("  ✓ note_handler router registered")
    dp.include_router(plan_handler.router)
    logger.info("  ✓ plan_handler router registered (last due to catch-all handler)")

    # Register start, info, debug, and ping commands
    logger.info("Registering commands...")
    dp.message.register(start_command, Command("start"))
    logger.info("  ✓ /start command registered")
    dp.message.register(ping_command, Command("ping"), AuthorizedOnly())
    logger.info("  ✓ /ping command registered (auth required)")
    dp.message.register(debug_command, Command("debug"))
    logger.info("  ✓ /debug command registered")
    dp.message.register(info_command, Command("info"), AuthorizedOnly())
    logger.info("  ✓ /info command registered (auth required)")

    logger.info("✓ All routers and handlers registered")
    return dp


async def register_webhook(bot: Bot, webhook_url: str, webhook_secret: str) -> bool:
    """Register webhook with Telegram, including secret token validation."""
    try:
        # Delete old webhook first
        await bot.delete_webhook(drop_pending_updates=False)
        logger.info("✓ Old webhook deleted (if existed)")

        # Set new webhook with secret token for validation
        await bot.set_webhook(url=webhook_url, secret_token=webhook_secret)
        logger.info(f"✓ Webhook registered: {webhook_url}")
        logger.info(f"✓ Webhook secret configured for validation")
        return True
    except Exception as e:
        logger.error(f"Failed to register webhook: {type(e).__name__}: {e}")
        return False


def setup_fastapi(
    bot: Bot, dp: Dispatcher, webhook_url: str, webhook_secret: str
) -> FastAPI:
    """Setup FastAPI app with webhook endpoint."""

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        """Handle startup and shutdown events."""
        # Startup
        logger.info("📋 FastAPI routes registered:")
        for route in app.routes:
            if hasattr(route, "path"):
                logger.info(
                    f"  {route.methods if hasattr(route, 'methods') else 'GET'} {route.path}"
                )
        yield
        # Shutdown
        logger.info("FastAPI app shutting down")

    app = FastAPI(title="Telegram Bot Webhook", lifespan=lifespan)

    # Extract path from webhook URL (handle both with/without scheme)
    # Examples: https://example.com/webhook/tg or example.com/webhook/tg

    parsed_url = webhook_url.strip()

    # If URL has scheme, remove it
    if "://" in parsed_url:
        parsed_url = parsed_url.split("://", 1)[1]  # Remove https:// or http://

    # Now split by / to get domain and path
    # e.g., "example.com/webhook/tg" → ["example.com", "webhook/tg"]
    parts = parsed_url.split("/", 1)

    if len(parts) > 1 and parts[1]:  # Has a path component
        webhook_path = "/" + parts[1]
    else:
        webhook_path = "/webhook"  # Default path

    logger.info(f"📍 Webhook URL: {webhook_url}")
    logger.info(f"📍 Parsed domain: {parts[0] if parts else 'unknown'}")
    logger.info(f"📍 Extracted path: {webhook_path}")
    logger.info(f"✓ FastAPI listening on POST {webhook_path}")

    async def process_webhook(request: Request):
        """Process Telegram webhook update (async, non-blocking)."""
        try:
            # Verify secret (constant-time comparison to prevent timing attacks)
            secret = request.headers.get("X-Telegram-Bot-API-Secret-Token", "")
            if not hmac.compare_digest(secret, webhook_secret):
                logger.warning("⚠️  Invalid webhook secret")
                raise HTTPException(status_code=401, detail="Invalid secret")

            # Parse update
            update_data = await request.json()
            update = types.Update(**update_data)

            # Process update in background (don't block webhook)
            asyncio.create_task(dp.feed_update(bot, update))

            # Return 200 OK immediately (Telegram received the update)
            return {"ok": True}

        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"Error parsing webhook update: {type(e).__name__}: {e}")
            return {"ok": False}

    @app.post(webhook_path)
    async def webhook(request: Request):
        """Handle Telegram webhook updates at configured path."""
        return await process_webhook(request)

    @app.post("/webhook/{path:path}")
    async def webhook_fallback(request: Request, path: str):
        """Catch-all for webhook requests at unexpected paths."""
        # Skip if this is the main webhook path (avoid duplicate processing)
        fallback_path = "/" + path if path else "/"
        if fallback_path == webhook_path:
            logger.debug(f"Fallback handler skipping main webhook path: {webhook_path}")
            return {"ok": False, "reason": "duplicate"}

        logger.warning(
            f"⚠️  Webhook POST to unexpected path: {fallback_path} "
            f"(expected: {webhook_path})"
        )
        # Still try to process it in case it's a valid update
        return await process_webhook(request)

    @app.get("/health")
    async def health():
        """Health check endpoint."""
        return {"status": "ok"}

    return app


async def main():
    """Initialize and run bot with FastAPI webhook."""
    global app, bot, dp, webhook_secret

    # Determine if running in Docker
    docker_mode = os.getenv("DOCKER_MODE", "false").lower() == "true"
    log_level = os.getenv("LOG_LEVEL", "INFO").upper()

    # Initialize logging
    setup_logging(level=getattr(logging, log_level), docker_mode=docker_mode)
    logger.info(f"🚀 Bot starting (Docker: {docker_mode}, Level: {log_level})")

    # Initialize database
    await init_db()
    logger.info("✓ Database initialized")

    # Get credentials
    bot_token = get_secret("TELEGRAM_BOT_TOKEN")
    if not bot_token:
        raise ValueError("TELEGRAM_BOT_TOKEN not found in Doppler")

    webhook_url = get_secret("WEBHOOK_URL")
    webhook_port = get_secret("WEBHOOK_PORT")
    webhook_secret = get_secret("WEBHOOK_SECRET")

    if not webhook_url or not webhook_port or not webhook_secret:
        raise ValueError(
            "WEBHOOK_URL, WEBHOOK_PORT, or WEBHOOK_SECRET not found in Doppler"
        )

    webhook_port = int(webhook_port)

    # Initialize bot and dispatcher
    bot = Bot(token=bot_token)
    dp = await setup_dispatcher(bot)

    logger.info(f"✓ Bot initialized with token (last 5 chars: ...{bot_token[-5:]})")

    # Register webhook with Telegram
    webhook_registered = await register_webhook(bot, webhook_url, webhook_secret)
    if not webhook_registered:
        logger.error("Failed to register webhook, exiting")
        await bot.session.close()
        raise RuntimeError("Webhook registration failed")

    # Setup FastAPI
    app = setup_fastapi(bot, dp, webhook_url, webhook_secret)
    logger.info("✓ FastAPI app configured")

    # Initialize scheduler for morning digest
    chat_id = int(get_secret("TELEGRAM_CHAT_ID"))

    try:
        user_id = int(get_secret("TELEGRAM_USER_ID"))
        logger.info(f"Using TELEGRAM_USER_ID: {user_id}")
    except (ValueError, TypeError):
        user_id = chat_id
        logger.warning(
            f"⚠️  TELEGRAM_USER_ID not set, using TELEGRAM_CHAT_ID ({chat_id}). If bot is in group, set TELEGRAM_USER_ID to your Telegram user ID."
        )

    logger.info(f"Scheduler config: chat_id={chat_id}, user_id={user_id}")
    scheduler = init_scheduler(bot, user_id, chat_id)
    scheduler.start()
    logger.info("✓ Scheduler started: morning digest (08:00 Asia/Tbilisi)")

    # Start currency monitor as background task
    currency_monitor = CurrencyMonitor(bot=bot, chat_id=chat_id)
    monitor_task = asyncio.create_task(currency_monitor.run_loop())
    logger.info("✓ Currency monitor started in background")

    # Start water cut monitor as background task
    water_monitor = WaterCutMonitor(bot=bot, chat_id=chat_id)
    water_monitor_task = asyncio.create_task(water_monitor.run_loop())
    logger.info("✓ Water cut monitor started in background")

    # Start power/water/gas outage monitor (qiralo.ge, every 15 min)
    outage_monitor = OutageMonitor(bot=bot, chat_id=chat_id)
    outage_monitor_task = asyncio.create_task(outage_monitor.run_loop())
    logger.info("✓ Outage monitor started in background")

    # Run FastAPI server
    import uvicorn

    logger.info(f"🌐 Starting Webhook Server on 0.0.0.0:{webhook_port}")
    logger.info(f"📍 Webhook URL: {webhook_url}")

    try:
        # Create uvicorn server config
        config = uvicorn.Config(
            app=app,
            host="0.0.0.0",
            port=webhook_port,
            log_level=log_level.lower(),
        )
        server = uvicorn.Server(config)

        # Run server
        await server.serve()
    except KeyboardInterrupt:
        logger.info("⏹️  Shutdown signal received")
    finally:
        logger.info("Cleaning up...")
        monitor_task.cancel()
        water_monitor_task.cancel()
        outage_monitor_task.cancel()
        try:
            await monitor_task
        except asyncio.CancelledError:
            logger.info("Currency monitor task cancelled")
        try:
            await water_monitor_task
        except asyncio.CancelledError:
            logger.info("Water cut monitor task cancelled")
        try:
            await outage_monitor_task
        except asyncio.CancelledError:
            logger.info("Outage monitor task cancelled")
        scheduler.shutdown()
        await bot.session.close()
        logger.info("✓ Cleanup complete")


if __name__ == "__main__":
    asyncio.run(main())
