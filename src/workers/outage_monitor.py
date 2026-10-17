"""Power / water / gas outage monitoring for Vazha Iverieli street via qiralo.ge.

qiralo.ge aggregates Telasi (power), GWP (water) and Tbilisi Energy (gas)
outages. The page at https://qiralo.ge/ru/tbilisi/outages is a Nuxt app that
loads its data from the JSON endpoint below, so we query that directly.

Each outage is matched against our street in all three languages the API
serves (ka/en/ru) — the Russian text is a machine translation, so the Georgian
original is the most reliable. An alert is sent once per outage id; sent ids
are recorded in `shown_content` so restarts don't re-send them.
"""

import asyncio
import html
import logging
from typing import Dict, List, Optional

import httpx
from aiogram import Bot

from src.db.database import get_shown_keys, record_shown_item

logger = logging.getLogger(__name__)

API_URL = "https://qiralo.ge/api/web/outages"
PAGE_URL = "https://qiralo.ge/ru/tbilisi/outages"
LANGS = ("ka", "en", "ru")

CHECK_INTERVAL = 900  # 15 minutes
CONTENT_TYPE = "outage_alert"

# Distinctive surname stems of "ვაჟა ივერიელი" / "Vazha Iverieli" / "Важа Ивериели".
# Stems also catch declined forms ("ივერიელის ქ.", "ул. Ивериели").
WATCH_STEMS = ["ივერიელ", "iverieli", "ивериел"]

KIND_LABELS = {
    "power": ("⚡", "Отключение света"),
    "water": ("💧", "Отключение воды"),
    "gas": ("🔥", "Отключение газа"),
}


async def _fetch(client: httpx.AsyncClient, lang: str) -> List[Dict]:
    response = await client.get(API_URL, params={"lang": lang})
    response.raise_for_status()
    return response.json().get("items") or []


async def fetch_street_outages() -> Optional[List[Dict]]:
    """Return outages affecting our street (ru text), or None if the API failed."""
    try:
        async with httpx.AsyncClient(
            timeout=10, headers={"User-Agent": "Mozilla/5.0"}
        ) as client:
            results = await asyncio.gather(*(_fetch(client, lang) for lang in LANGS))
    except Exception as e:
        logger.error(f"qiralo.ge outages fetch failed ({API_URL}): {type(e).__name__}: {e}")
        return None

    texts: Dict[str, List[str]] = {}
    for items in results:
        for item in items:
            texts.setdefault(item["id"], []).append(item.get("text") or "")

    ru_items = results[LANGS.index("ru")]
    matched = []
    for item in ru_items:
        blob = " ".join(texts.get(item["id"], [])).lower()
        if any(stem in blob for stem in WATCH_STEMS):
            matched.append(item)
    return matched


def format_outage(item: Dict) -> str:
    emoji, label = KIND_LABELS.get(item.get("kind"), ("⚠️", "Отключение"))
    kind_note = "плановое" if item.get("planned") else "аварийное"
    lines = [f"🚨 {emoji} {label} ({kind_note})"]

    starts, ends = item.get("starts_at"), item.get("ends_at")
    if starts and ends:
        lines.append(f"🕐 {starts} — {ends}")
    elif starts:
        lines.append(f"🕐 с {starts}")
    elif ends:
        lines.append(f"🕐 до {ends}")

    lines.append(f"📍 {html.escape(item.get('text', '').strip())}")
    lines.append(f'<a href="{PAGE_URL}">qiralo.ge</a>')
    return "\n".join(lines)


class OutageMonitor:
    def __init__(self, bot: Bot, chat_id: int):
        self.bot = bot
        self.chat_id = chat_id

    async def check(self) -> None:
        outages = await fetch_street_outages()
        if not outages:
            logger.debug("No qiralo.ge outages on Vazha Iverieli")
            return

        already_sent = set(await get_shown_keys(self.chat_id, CONTENT_TYPE))
        for item in outages:
            if item["id"] in already_sent:
                continue
            await self.bot.send_message(
                chat_id=self.chat_id,
                text=format_outage(item),
                parse_mode="HTML",
                disable_web_page_preview=True,
            )
            await record_shown_item(
                self.chat_id,
                CONTENT_TYPE,
                item["id"],
                title=item.get("text"),
                url=PAGE_URL,
                payload=item,
            )
            logger.info(f"Outage alert sent: {item['id']}")

    async def run_loop(self) -> None:
        logger.info(
            f"Outage monitor (qiralo.ge) started. Checking every {CHECK_INTERVAL // 60} min."
        )
        while True:
            try:
                await self.check()
            except Exception as e:
                logger.error(f"Outage monitor check failed: {type(e).__name__}: {e}")
            await asyncio.sleep(CHECK_INTERVAL)
