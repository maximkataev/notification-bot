"""Print sample digest sign-offs from the real model, without touching the DB.

Calls src.bot.scheduler._digest_signoff for every user in SIGNOFF_STYLES with the
shown_content history replaced by an in-memory list, so each new line is generated
with the previous ones as its "do not repeat" list, exactly as in production.

    PYTHONPATH=. doppler run --project notifications-bot --config dev -- \
        python3 scripts/sample_signoffs.py [count]
"""

import asyncio
import logging
import sys

import src.bot.scheduler as scheduler

WEEKDAYS = scheduler.WEEKDAYS_RU


async def main(count: int) -> None:
    history: dict = {}

    async def no_cache(user_id, content_type, date):
        return None  # force a fresh line on every call

    async def shown_keys(user_id, content_type, days=90):
        return list(history.get(user_id, []))

    async def record(user_id, content_type, key, **kwargs):
        history.setdefault(user_id, []).append(key)

    scheduler.get_item_shown_on = no_cache
    scheduler.get_shown_keys = shown_keys
    scheduler.record_shown_item = record

    for user_id in scheduler.SIGNOFF_STYLES:
        name = scheduler.USER_NAMES.get(user_id, str(user_id))
        print(f"\n=== {name} ===")
        for i in range(count):
            line = await scheduler._digest_signoff(user_id, WEEKDAYS[i % 7])
            fallback = " (fallback)" if line == scheduler.SIGNOFF_STYLES[user_id]["fallback"] else ""
            print(f"{WEEKDAYS[i % 7]:>12}: {line}{fallback}")


if __name__ == "__main__":
    logging.basicConfig(level=logging.WARNING)
    asyncio.run(main(int(sys.argv[1]) if len(sys.argv) > 1 else 10))
