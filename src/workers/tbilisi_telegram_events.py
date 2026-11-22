"""Tbilisi events from public Telegram channels.

The city's real afisha lives in Telegram, not on ticketing sites: organisers post
announcements to aggregator channels long before (or instead of) listing anywhere else.

Pipeline:
1. Read each channel's public web preview (`https://t.me/s/<channel>`) — plain HTML,
   no API key, no account. Older posts are paged with `?before=<post id>`.
2. gpt-5.4-mini EXTRACTS structured events (title / date / time / place / price) from the
   post texts. It never invents: every field must be present in the post, the resolved
   date is checked against the post text, and each event links back to its post.
3. Reposts of one event across channels are collapsed.

Failure is non-fatal: an unreachable channel is skipped, and if extraction is
unavailable the source returns [] (no events are fabricated).
"""

import asyncio
import json
import logging
import re
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

import httpx
from bs4 import BeautifulSoup
from pytz import timezone

from src.utils.openai_client import get_client

logger = logging.getLogger(__name__)

# (channel username, pages of the web preview to read — ~20 posts per page).
# Busy aggregators need more pages to cover a week of announcements.
TELEGRAM_EVENT_CHANNELS = [
    ("tbilisi_dosug", 4),      # АФИША ТБИЛИСИ ДОСУГ — aggregator, one event per post
    ("tbilisi_afisha", 3),     # Тбилиси афиша — квизы, лекции, концерты, клубы по интересам
    ("auditoria_tbilisi", 2),  # Auditoria — лекции, кинопоказы, концерты
    ("paperkartuli", 2),       # Paper Kartuli — городское медиа, анонсы «куда сходить»
]

_PREVIEW_URL = "https://t.me/s/{channel}"
_HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; NotificationBot/1.0)"}
_REQUEST_TIMEOUT = 10.0
_TBILISI_TZ = timezone("Asia/Tbilisi")

# Posts older than this cannot announce something in the coming week.
_MAX_POST_AGE_DAYS = 14
_MIN_POST_CHARS = 60
_POST_TEXT_CHARS = 1400
_POSTS_PER_GPT_CALL = 10
_GPT_CONCURRENCY = 4

_VALID_CATEGORIES = {
    "concert", "workshop", "meetup", "sport", "festival", "exhibition", "conference", "other",
}
_WEEKDAYS_RU = ["понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье"]
# Words that let a post define its date without spelling out the day number.
_RELATIVE_DATE_RE = re.compile(
    r"сегодня|завтра|послезавтра|понедельник|вторник|сред[ау]|четверг|пятниц[ау]|суббот[ау]|воскресень[ее]"
    r"|\b(?:пн|вт|ср|чт|пт|сб|вс)\b|today|tomorrow|tonight",
    re.IGNORECASE,
)


def _parse_posts(html: str, channel: str) -> List[Dict[str, Any]]:
    """Extract posts (id, text, publication time) from a channel preview page."""
    soup = BeautifulSoup(html, "html.parser")
    posts = []
    for node in soup.select(".tgme_widget_message"):
        post_ref = node.get("data-post") or ""  # "channel/1234"
        try:
            post_id = int(post_ref.rsplit("/", 1)[1])
        except (IndexError, ValueError):
            continue

        text_node = node.select_one(".tgme_widget_message_text")
        if not text_node:
            continue
        text = re.sub(r"\n{2,}", "\n", text_node.get_text("\n", strip=True))

        time_node = node.select_one(".tgme_widget_message_date time")
        posted_at = None
        if time_node and time_node.get("datetime"):
            try:
                posted_at = datetime.fromisoformat(time_node["datetime"]).astimezone(_TBILISI_TZ)
            except ValueError:
                posted_at = None

        posts.append(
            {
                "channel": channel,
                "id": post_id,
                "text": text,
                "posted_at": posted_at,
                "url": f"https://t.me/{channel}/{post_id}",
            }
        )
    return posts


async def _fetch_channel_posts(client: httpx.AsyncClient, channel: str, pages: int) -> List[Dict[str, Any]]:
    """Read up to `pages` preview pages of a channel, newest first."""
    posts: Dict[int, Dict[str, Any]] = {}
    before: Optional[int] = None
    cutoff = datetime.now(_TBILISI_TZ) - timedelta(days=_MAX_POST_AGE_DAYS)

    for _ in range(pages):
        params = {"before": before} if before else None
        try:
            res = await client.get(_PREVIEW_URL.format(channel=channel), params=params)
        except Exception as e:
            logger.warning(f"Telegram @{channel} fetch failed: {type(e).__name__}: {str(e)[:100]}")
            break
        if res.status_code != 200:
            # A channel without a public preview redirects to its t.me landing page.
            logger.warning(f"Telegram @{channel}: HTTP {res.status_code} (no public preview?)")
            break

        page_posts = _parse_posts(res.text, channel)
        if not page_posts:
            break
        for p in page_posts:
            posts[p["id"]] = p

        oldest = min(page_posts, key=lambda p: p["id"])
        before = oldest["id"]
        if oldest["posted_at"] and oldest["posted_at"] < cutoff:
            break

    result = [
        p
        for p in posts.values()
        if len(p["text"]) >= _MIN_POST_CHARS and (p["posted_at"] is None or p["posted_at"] >= cutoff)
    ]
    logger.info(f"Telegram @{channel}: {len(result)} posts")
    return sorted(result, key=lambda p: p["id"], reverse=True)


def _build_extraction_prompt(batch: List[Dict[str, Any]], today: datetime) -> str:
    listing = []
    for i, post in enumerate(batch):
        posted = post["posted_at"]
        listing.append(
            {
                "post": i,
                "published": (
                    f"{posted.strftime('%Y-%m-%d')} ({_WEEKDAYS_RU[posted.weekday()]})" if posted else "неизвестно"
                ),
                "text": post["text"][:_POST_TEXT_CHARS],
            }
        )

    return f"""Сегодня {today.strftime('%Y-%m-%d')} ({_WEEKDAYS_RU[today.weekday()]}). Ниже — посты телеграм-каналов с афишей Тбилиси.
Извлеки из них анонсы КОНКРЕТНЫХ офлайн-событий в Тбилиси.

ЧТО ИЗВЛЕКАТЬ: концерт, лекция, показ, спектакль, выставка, квиз, мастер-класс, встреча, экскурсия, вечеринка, фестиваль, спорт — с конкретной датой.
ЧТО ПРОПУСКАТЬ: онлайн-события и трансляции; события в других городах; рекламу услуг, курсов и школ; набор в группы и регулярные занятия без конкретной даты; новости, подборки статей, розыгрыши, вакансии; посты, где дату определить нельзя.

ПРАВИЛА:
- Все поля бери ТОЛЬКО из текста поста. Ничего не придумывай и не дополняй из своих знаний. Нет данных — ставь null.
- "date": YYYY-MM-DD. «Сегодня», «завтра», «в субботу» считай от даты публикации ЭТОГО поста. Год не указан — ближайшая такая дата не раньше даты публикации.
- "time": HH:MM начала или null.
- "title": настоящее название события из поста, коротко (до 80 символов), без даты, времени и цены.
- "location": площадка и/или адрес из поста, либо null.
- "price": цена как в посте («30 лари», «донейшн», «бесплатно») или null.
- "category": одно из concert, workshop, meetup, sport, festival, exhibition, conference, other (лекции и показы — other, квизы и встречи — meetup, мастер-классы — workshop).
- "description": 1-2 предложения по-русски, до 250 символов: что будет на событии, по фактам из поста. Без призывов и восторгов.
- В одном посте может быть несколько событий — верни каждое отдельно. Нет событий — не возвращай ничего для этого поста.

ПОСТЫ:
{json.dumps(listing, ensure_ascii=False)}

Верни СТРОГО JSON:
{{"events": [{{"post": 0, "title": "...", "date": "YYYY-MM-DD", "time": "HH:MM", "location": "...", "price": "...", "category": "...", "description": "..."}}]}}"""


def _date_supported_by_post(date: datetime, post: Dict[str, Any]) -> bool:
    """Guard against an invented date: the post must actually contain it.

    Either the day number appears in the text, or the post uses a relative / weekday
    reference ("сегодня", "в субботу") that the date was resolved from.
    """
    text = post["text"]
    if re.search(rf"(?<!\d)0?{date.day}(?!\d)", text):
        return True
    return bool(_RELATIVE_DATE_RE.search(text))


def _clean(value: Any, limit: int) -> str:
    if not isinstance(value, str):
        return ""
    value = re.sub(r"\s+", " ", value).strip()
    return "" if value.lower() in ("null", "none", "n/a", "-") else value[:limit]


async def _extract_events(batch: List[Dict[str, Any]], today: datetime, sem: asyncio.Semaphore) -> List[Dict[str, Any]]:
    """Run one extraction call over a batch of posts and validate what comes back."""
    async with sem:
        try:
            response = await get_client().chat.completions.create(
                model="gpt-5.4-mini",
                max_completion_tokens=2500,
                temperature=0.1,
                messages=[
                    {
                        "role": "system",
                        "content": "You extract structured event data from Telegram posts. "
                        "You only use information present in the post. Reply with valid JSON only.",
                    },
                    {"role": "user", "content": _build_extraction_prompt(batch, today)},
                ],
            )
            raw = (response.choices[0].message.content or "").strip()
            match = re.search(r"\{.*\}", raw, re.DOTALL)
            items = json.loads(match.group(0)).get("events", []) if match else []
        except Exception as e:
            logger.warning(f"Telegram events extraction failed: {type(e).__name__}: {str(e)[:120]}")
            return []

    events = []
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        idx = item.get("post")
        if not isinstance(idx, int) or not (0 <= idx < len(batch)):
            continue
        post = batch[idx]

        title = _clean(item.get("title"), 100)
        try:
            date = datetime.strptime(_clean(item.get("date"), 10), "%Y-%m-%d")
        except ValueError:
            continue
        if not title or not _date_supported_by_post(date, post):
            logger.debug(f"Telegram event dropped (no title / unsupported date): {title[:40]}")
            continue

        time_str = _clean(item.get("time"), 5)
        if not re.fullmatch(r"([01]?\d|2[0-3]):[0-5]\d", time_str):
            time_str = ""
        elif len(time_str) == 4:
            time_str = "0" + time_str

        category = _clean(item.get("category"), 20).lower()
        events.append(
            {
                "title": title,
                "date": date.strftime("%Y-%m-%d"),
                "time": time_str,
                "location": _clean(item.get("location"), 80) or "Тбилиси",
                "price": _clean(item.get("price"), 40),
                "description": _clean(item.get("description"), 280),
                "category": category if category in _VALID_CATEGORIES else "other",
                "url": post["url"],
                "source": f"@{post['channel']}",
            }
        )
    return events


def _title_tokens(title: str) -> set:
    """Significant title words cut to a 5-letter stem, so Russian case endings
    («Секретного Гитлера» / «Секретный Гитлер») do not hide a repost."""
    return {w[:5] for w in re.findall(r"\w+", title.lower()) if len(w) > 3}


def _collapse_reposts(events: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Merge the same event announced in several channels (or twice in one).

    Same date and start time plus either overlapping title words or the same venue
    = one event (channels retitle each other's announcements). The copy with
    the most complete data wins, so a repost that lost the address does not replace
    the original.
    """
    def completeness(e: Dict[str, Any]) -> int:
        return sum(bool(e.get(k)) for k in ("time", "price", "description")) + (e.get("location") != "Тбилиси")

    kept: List[Dict[str, Any]] = []
    for event in events:
        tokens = _title_tokens(event["title"])
        duplicate_of = None
        for i, other in enumerate(kept):
            if other["date"] != event["date"] or other["time"] != event["time"]:
                continue
            other_tokens = _title_tokens(other["title"])
            common = tokens & other_tokens
            smaller = min(len(tokens), len(other_tokens))
            same_title = bool(smaller) and len(common) / smaller >= 0.5
            same_venue = (
                bool(event["time"])
                and event["location"] != "Тбилиси"
                and event["location"].lower() == other["location"].lower()
            )
            if same_title or same_venue:
                duplicate_of = i
                break
        if duplicate_of is None:
            kept.append(event)
        elif completeness(event) > completeness(kept[duplicate_of]):
            kept[duplicate_of] = event
    return kept


async def get_telegram_events() -> List[Dict[str, Any]]:
    """Events announced in the Tbilisi Telegram channels (any date; the caller windows them).

    Returns event dicts in the same shape as the other event sources:
    title, date (YYYY-MM-DD), time (HH:MM or ""), location, price, description,
    category, url (the Telegram post), source ("@channel").
    """
    today = datetime.now(_TBILISI_TZ)

    async with httpx.AsyncClient(timeout=_REQUEST_TIMEOUT, headers=_HEADERS, follow_redirects=False) as client:
        per_channel = await asyncio.gather(
            *[_fetch_channel_posts(client, channel, pages) for channel, pages in TELEGRAM_EVENT_CHANNELS],
            return_exceptions=True,
        )

    posts: List[Dict[str, Any]] = []
    for (channel, _), result in zip(TELEGRAM_EVENT_CHANNELS, per_channel):
        if isinstance(result, Exception):
            logger.warning(f"Telegram @{channel} failed: {type(result).__name__}: {str(result)[:100]}")
            continue
        posts.extend(result)

    if not posts:
        logger.warning("Telegram events: no posts fetched from any channel")
        return []

    sem = asyncio.Semaphore(_GPT_CONCURRENCY)
    batches = [posts[i : i + _POSTS_PER_GPT_CALL] for i in range(0, len(posts), _POSTS_PER_GPT_CALL)]
    extracted = await asyncio.gather(*[_extract_events(batch, today, sem) for batch in batches])

    events = [event for batch_events in extracted for event in batch_events]
    events.sort(key=lambda e: (e["date"], e["time"] or "23:59"))
    unique = _collapse_reposts(events)
    logger.info(
        f"✓ Telegram events: {len(unique)} unique from {len(events)} extracted ({len(posts)} posts, "
        f"{len(TELEGRAM_EVENT_CHANNELS)} channels)"
    )
    return unique
