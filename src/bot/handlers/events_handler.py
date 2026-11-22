"""Handler for /events command - check Tbilisi events."""

import logging
from aiogram import Router, types, Bot
from aiogram.filters import Command
from src.bot.auth import AuthorizedOnly
from src.workers.tbilisi_events import get_tbilisi_events, format_events_messages
from src.ai.event_selector import select_events_with_gpt
from src.db.database import get_user_profile

logger = logging.getLogger(__name__)
router = Router()

EVENTS_DAYS_AHEAD = 7
# The Telegram channels announce 20-30 events a week; the reply shows a curated subset.
EVENTS_MAX_SHOWN = 12


@router.message(Command("events"), AuthorizedOnly())
async def events_command(message: types.Message, bot: Bot):
    """Check and display Tbilisi events for next 7 days."""
    logger.info("🎭 /events command started")

    checking_msg = await message.reply(
        "🔍 Собираю афишу Тбилиси на неделю…",
        disable_web_page_preview=True,
    )

    try:
        user_profile = await get_user_profile(message.from_user.id)

        # Already windowed to [today, today + 7] in Tbilisi time, dated and deduplicated.
        events = await get_tbilisi_events(days_ahead=EVENTS_DAYS_AHEAD)
        logger.info(f"✅ Fetched {len(events)} events for the next {EVENTS_DAYS_AHEAD} days")

        # Curate: GPT only selects from the real list (interest- and category-balanced).
        if len(events) > EVENTS_MAX_SHOWN:
            events = await select_events_with_gpt(events, user_profile, max_events=EVENTS_MAX_SHOWN)
            logger.info(f"🔍 Curated to {len(events)} events")

        messages = format_events_messages(events)

        await checking_msg.edit_text(messages[0], parse_mode="HTML", disable_web_page_preview=True)
        for extra in messages[1:]:
            await message.answer(extra, parse_mode="HTML", disable_web_page_preview=True)

        logger.info(f"✅ /events command completed: {len(events)} events in {len(messages)} message(s)")

    except Exception as e:
        logger.exception(f"❌ Error fetching events: {e}")
        error_msg = f"❌ Ошибка при загрузке мероприятий:\n{str(e)[:200]}"
        await checking_msg.edit_text(error_msg, disable_web_page_preview=True)
