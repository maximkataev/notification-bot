"""Rubric of the day — replaces the old random «факт дня».

One of three rubrics is picked at random each day; all are built on real data with a
link to the source, and retold strictly from the fetched text:

1. «Этот день в истории»      — Wikimedia On This Day feed (ru) + the linked article
2. «Как это устроено»         — a most-read ru.wikipedia article (or en "Today's
                                 featured article"), retold with mechanism and numbers
3. «Статья дня с Hacker News» — the best technical deep-dive / longread of the last 24h
                                 (Algolia HN API), tech readers only

If the chosen rubric yields nothing, the remaining ones are tried in random order.
Per project rules: NO HARDCODED FALLBACKS — if every source fails, return None.

History: shown items are stored in SQLite (shown_content) for 90 days so nothing repeats.
The general rubric is shared (GLOBAL_USER_ID) so every recipient gets the same item on a
given date; a tech reader gets their own pick under their own user id.
"""

import asyncio
import json
import logging
import random
import re
import time
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

import httpx
from pytz import timezone

from src.db.database import (
    GLOBAL_USER_ID,
    get_item_shown_on,
    get_shown_keys,
    record_shown_item,
)
from src.utils.openai_client import get_client
from src.workers.article_fetcher import fetch_article_text

logger = logging.getLogger(__name__)

# Kept from the old fact-of-day so the 90-day history table continues seamlessly.
CONTENT_TYPE = "fact_item"
_fact_lock = asyncio.Lock()

KIND_HISTORY = "history"
KIND_WIKI = "wiki"
KIND_HN = "hn"

RUBRIC_HEADERS = {
    KIND_HISTORY: ("📅", "Этот день в истории"),
    KIND_WIKI: ("⚙️", "Как это устроено"),
    KIND_HN: ("📰", "Статья дня с Hacker News"),
}

_WIKI_REST = "https://{lang}.wikipedia.org/api/rest_v1"
_WIKI_API = "https://{lang}.wikipedia.org/w/api.php"
_HN_SEARCH_URL = "https://hn.algolia.com/api/v1/search"
_USER_AGENT = "NotificationBot/1.0 (personal morning digest)"
_REQUEST_TIMEOUT = 10.0
_TBILISI_TZ = timezone("Asia/Tbilisi")

# How much source text the retelling prompt sees.
_SOURCE_TEXT_CHARS = 6000
# Hacker News: only well-received stories count as "article of the day".
_HN_MIN_POINTS = 150
_HN_WINDOW_HOURS = 24
# Hard cap for the retelling; longer answers lose their trailing sentences.
_MAX_TEXT_CHARS = 450

_PROFILE_TECH = (
    "системный/бизнес-аналитик в IT: технологии, компьютеры и интернет, AI, наука, космос, "
    "инженерия и изобретения, финансы и рынки, футбол"
)
_PROFILE_GENERAL = (
    "любознательный читатель: наука и открытия, изобретения, культура и искусство, кино, "
    "музыка, путешествия, спорт, необычные и яркие истории"
)

_RETELL_RULES = """ПРАВИЛА ПЕРЕСКАЗА:
- 2-3 предложения на русском, до 380 символов. Смысловая выжимка: что это, как устроено / что произошло, конкретные цифры, имена и детали.
- Факты ТОЛЬКО из текста ниже. Ничего не добавляй от себя и не домысливай.
- ЗАПРЕЩЕНЫ: «это важно, потому что…», «интересно, что…», прогнозы, риторические вопросы, обращения к читателю, общие слова без фактов.
- Если текста недостаточно для содержательного пересказа — верни {"text": "❌"}."""


def _trim_to_sentences(text: str, limit: int) -> str:
    """Drop trailing sentences until `text` fits `limit` (the model overshoots sometimes)."""
    if len(text) <= limit:
        return text
    sentences = re.split(r"(?<=[.!?…])\s+", text)
    while len(sentences) > 1 and len(" ".join(sentences)) > limit:
        sentences.pop()
    return " ".join(sentences)


def _strip_fences(raw: str) -> str:
    """Unwrap a ```json ... ``` reply to the bare JSON."""
    raw = (raw or "").strip()
    if "```json" in raw:
        raw = raw.split("```json")[1].split("```")[0]
    elif "```" in raw:
        raw = raw.split("```")[1].split("```")[0]
    return raw.strip()


async def _chat_json(prompt: str, max_tokens: int = 400, temperature: float = 0.4) -> Optional[Dict[str, Any]]:
    """One gpt-5.4-mini call that must answer with a JSON object."""
    try:
        response = await get_client().chat.completions.create(
            model="gpt-5.4-mini",
            max_completion_tokens=max_tokens,
            temperature=temperature,
            messages=[
                {
                    "role": "system",
                    "content": "You are a precise editor of a personal morning digest in Russian. "
                    "You only use facts present in the supplied text. Reply with valid JSON only.",
                },
                {"role": "user", "content": prompt},
            ],
        )
        data = json.loads(_strip_fences(response.choices[0].message.content))
        return data if isinstance(data, dict) else None
    except Exception as e:
        logger.warning(f"Rubric GPT call failed: {type(e).__name__}: {str(e)[:120]}")
        return None


async def _retell(source_text: str, context: str) -> Optional[str]:
    """Retell `source_text` in 2-3 Russian sentences. None when there is not enough text."""
    prompt = f"""{context}

{_RETELL_RULES}

ТЕКСТ:
\"\"\"{source_text[:_SOURCE_TEXT_CHARS]}\"\"\"

Верни СТРОГО JSON: {{"text": "пересказ"}}"""
    data = await _chat_json(prompt, max_tokens=400)
    text = ((data or {}).get("text") or "").strip()
    if not text or "❌" in text or len(text) < 40:
        return None
    return _trim_to_sentences(re.sub(r"\s+", " ", text), _MAX_TEXT_CHARS)


async def _get_json(client: httpx.AsyncClient, url: str, params: Optional[Dict[str, Any]] = None) -> Optional[Any]:
    """GET a JSON document; None on any failure (logged with context)."""
    try:
        res = await client.get(url, params=params)
        if res.status_code != 200:
            logger.warning(f"Rubric source HTTP {res.status_code}: {url}")
            return None
        return res.json()
    except Exception as e:
        logger.warning(f"Rubric source failed ({url}): {type(e).__name__}: {str(e)[:100]}")
        return None


async def _fetch_wiki_text(client: httpx.AsyncClient, lang: str, title: str) -> Optional[str]:
    """Plain text of a Wikipedia article (whole page; the caller truncates)."""
    data = await _get_json(
        client,
        _WIKI_API.format(lang=lang),
        params={
            "action": "query",
            "prop": "extracts",
            "explaintext": 1,
            "exlimit": 1,
            "redirects": 1,
            "titles": title,
            "format": "json",
        },
    )
    try:
        pages = data["query"]["pages"]
        text = next(iter(pages.values())).get("extract") or ""
    except Exception:
        return None
    text = re.sub(r"\n{2,}", "\n", text).strip()
    return text if len(text) >= 400 else None


def _page_url(page: Dict[str, Any]) -> str:
    return ((page.get("content_urls") or {}).get("desktop") or {}).get("page", "")


def _page_title(page: Dict[str, Any]) -> str:
    return (page.get("titles") or {}).get("normalized") or page.get("title", "").replace("_", " ")


# ---------------------------------------------------------------------------
# 1. «Этот день в истории»
# ---------------------------------------------------------------------------

_YEAR_PAGE_RE = re.compile(r"^\d{1,4}(\s+год(\s+до\s+н\.\s*э\.)?)?$", re.IGNORECASE)


async def _fetch_history(recent_keys: List[str], profile: str) -> Optional[Dict[str, Any]]:
    """Pick one event that happened on today's date and retell it from its article."""
    now = datetime.now(_TBILISI_TZ)
    mm, dd = f"{now.month:02d}", f"{now.day:02d}"
    shown = set(recent_keys)

    async with httpx.AsyncClient(timeout=_REQUEST_TIMEOUT, headers={"User-Agent": _USER_AGENT}) as client:
        base = _WIKI_REST.format(lang="ru")
        selected, events = await asyncio.gather(
            _get_json(client, f"{base}/feed/onthisday/selected/{mm}/{dd}"),
            _get_json(client, f"{base}/feed/onthisday/events/{mm}/{dd}"),
        )

        candidates: List[Dict[str, Any]] = []
        seen_texts = set()
        for item in ((selected or {}).get("selected") or []) + ((events or {}).get("events") or []):
            text = (item.get("text") or "").strip()
            year = item.get("year")
            # Pages about the year itself ("1995 год") carry nothing about the event.
            pages = [p for p in (item.get("pages") or []) if not _YEAR_PAGE_RE.match(_page_title(p))]
            if not text or year is None or not pages or text in seen_texts:
                continue
            key = f"otd:{mm}-{dd}:{year}:{text[:60]}"
            if key in shown:
                continue
            seen_texts.add(text)
            candidates.append({"year": year, "text": text, "pages": pages, "key": key})

        if not candidates:
            logger.info("On This Day: no candidates")
            return None

        listing = [
            {"index": i, "year": c["year"], "event": c["text"], "pages": [_page_title(p) for p in c["pages"][:5]]}
            for i, c in enumerate(candidates[:60])
        ]
        pick = await _chat_json(
            f"""Выбери ОДНО событие из списка «Этот день в истории» — самое интересное для этого читателя.

ЧИТАТЕЛЬ: {profile}

ПРАВИЛА:
- Бери событие с историей, которую можно рассказать: запуск, изобретение, открытие, рекорд, премьера, первый раз в истории.
- НЕ выбирай войны, сражения, теракты, казни, катастрофы, эпидемии и протокольную политику (договоры, назначения, выборы), если есть что-то другое.
- В поле "page" укажи название ОДНОЙ статьи из "pages" этого события, которая лучше всего раскрывает само событие (не страну и не общее понятие).

СОБЫТИЯ:
{json.dumps(listing, ensure_ascii=False)}

Верни СТРОГО JSON: {{"index": <номер>, "page": "<название статьи>"}}""",
            max_tokens=100,
            temperature=0.6,
        )
        idx = (pick or {}).get("index")
        if not isinstance(idx, int) or not (0 <= idx < len(listing)):
            logger.warning(f"On This Day: invalid pick {pick}")
            return None

        event = candidates[idx]
        wanted = ((pick or {}).get("page") or "").strip().lower()
        page = next((p for p in event["pages"] if _page_title(p).lower() == wanted), event["pages"][0])
        title = _page_title(page)

        article = await _fetch_wiki_text(client, "ru", title)

    source_text = f"Событие: {event['year']} год — {event['text']}\n\nСтатья «{title}»:\n{article or page.get('extract', '')}"
    text = await _retell(
        source_text,
        f"Расскажи о событии, которое произошло в этот день в {event['year']} году: {event['text']}\n"
        "Начни с самого события (год уже указан в заголовке рубрики, не начинай с даты), затем детали из статьи.",
    )
    if not text:
        return None

    return {
        "kind": KIND_HISTORY,
        "topic": f"{event['year']} год",
        "text": text,
        "url": _page_url(page),
        "link_title": title,
        "raw_key": event["key"],
    }


# ---------------------------------------------------------------------------
# 2. «Как это устроено»
# ---------------------------------------------------------------------------

async def _fetch_wiki(recent_keys: List[str], profile: str) -> Optional[Dict[str, Any]]:
    """Pick one widely-read Wikipedia article worth explaining and retell it."""
    shown = set(recent_keys)
    # Yesterday's feed: today's "most read" is not computed until the day is over.
    day = (datetime.now(_TBILISI_TZ) - timedelta(days=1)).strftime("%Y/%m/%d")

    async with httpx.AsyncClient(timeout=_REQUEST_TIMEOUT, headers={"User-Agent": _USER_AGENT}) as client:
        ru_feed, en_feed = await asyncio.gather(
            _get_json(client, f"{_WIKI_REST.format(lang='ru')}/feed/featured/{day}"),
            _get_json(client, f"{_WIKI_REST.format(lang='en')}/feed/featured/{day}"),
        )

        candidates: List[Dict[str, Any]] = []
        for art in (((ru_feed or {}).get("mostread") or {}).get("articles") or [])[:45]:
            if art.get("type") not in (None, "standard"):
                continue
            title = _page_title(art)
            if not title or f"wiki:ru:{title}" in shown:
                continue
            candidates.append({"lang": "ru", "title": title, "about": art.get("description") or "", "page": art})
        # English Wikipedia's editor-curated featured article of the day.
        tfa = (en_feed or {}).get("tfa")
        if tfa and f"wiki:en:{_page_title(tfa)}" not in shown:
            candidates.append(
                {"lang": "en", "title": _page_title(tfa), "about": tfa.get("description") or "", "page": tfa}
            )

        if not candidates:
            logger.info("Wikipedia rubric: no candidates")
            return None

        listing = [
            {"index": i, "title": c["title"], "about": c["about"], "lang": c["lang"]} for i, c in enumerate(candidates)
        ]
        pick = await _chat_json(
            f"""Ниже — самые читаемые за вчера статьи Википедии (и избранная статья дня английской Википедии, lang=en).
Выбери до ТРЁХ статей для рубрики «Как это устроено», от лучшей к худшей.

ЧИТАТЕЛЬ: {profile}

ПОДХОДИТ: предмет, технология, явление, сооружение, произведение, организация, событие — то, про что можно объяснить устройство, механизм или историю появления с конкретными цифрами.
НЕ ПОДХОДИТ: биографии людей, списки («Список умерших…»), порнография и секс, смерти и преступления, войны, политики и партии, объекты и территории в центре военного или политического конфликта, служебные страницы.
Если не подходит ничего — верни пустой список.

СТАТЬИ:
{json.dumps(listing, ensure_ascii=False)}

Верни СТРОГО JSON: {{"indices": [<номера>]}}""",
            max_tokens=60,
            temperature=0.6,
        )
        indices = [i for i in ((pick or {}).get("indices") or []) if isinstance(i, int) and 0 <= i < len(candidates)]
        if not indices:
            logger.info("Wikipedia rubric: GPT found nothing suitable")
            return None

        for i in indices[:3]:
            cand = candidates[i]
            article = await _fetch_wiki_text(client, cand["lang"], cand["title"])
            if not article:
                continue
            text = await _retell(
                article,
                f"Объясни по статье Википедии «{cand['title']}», что это и как это устроено / как появилось. "
                "Начни с сути, без вводных слов.",
            )
            if not text:
                continue
            return {
                "kind": KIND_WIKI,
                "topic": cand["title"],
                "text": text,
                "url": _page_url(cand["page"]),
                "link_title": "Википедия",
                "raw_key": f"wiki:{cand['lang']}:{cand['title']}",
            }

    return None


# ---------------------------------------------------------------------------
# 3. «Статья дня с Hacker News»
# ---------------------------------------------------------------------------

async def _fetch_hn(recent_keys: List[str], profile: str) -> Optional[Dict[str, Any]]:
    """Pick the best technical deep-dive of the last 24h on Hacker News and retell it."""
    shown = set(recent_keys)
    since = int(time.time()) - _HN_WINDOW_HOURS * 3600

    async with httpx.AsyncClient(timeout=_REQUEST_TIMEOUT, headers={"User-Agent": _USER_AGENT}) as client:
        data = await _get_json(
            client,
            _HN_SEARCH_URL,
            params={
                "tags": "story",
                "numericFilters": f"created_at_i>{since},points>{_HN_MIN_POINTS}",
                "hitsPerPage": 40,
            },
        )

    candidates = []
    for hit in (data or {}).get("hits") or []:
        url = (hit.get("url") or "").strip()
        title = (hit.get("title") or "").strip()
        if not url.startswith(("http://", "https://")) or not title or f"hn:{url}" in shown:
            continue
        candidates.append({"title": title, "url": url, "points": hit.get("points") or 0})
    candidates.sort(key=lambda c: c["points"], reverse=True)

    if not candidates:
        logger.info("Hacker News rubric: no candidates")
        return None

    listing = [{"index": i, "title": c["title"], "url": c["url"], "points": c["points"]} for i, c in enumerate(candidates)]
    pick = await _chat_json(
        f"""Ниже — популярные за сутки публикации Hacker News. Выбери до ТРЁХ для рубрики «Статья дня», от лучшей к худшей.

ЧИТАТЕЛЬ: {profile}

НУЖНО: НЕ новость, а технический разбор, инженерное эссе, лонгрид, постмортем, объяснение «как это работает» — текст, из которого можно чему-то научиться.
НЕ ПОДХОДИТ: новости компаний и рынков, пресс-релизы, политика, репозитории и «Show HN» без текста, игры и игрушки, видео, PDF, твиты.
Если не подходит ничего — верни пустой список.

ПУБЛИКАЦИИ:
{json.dumps(listing, ensure_ascii=False)}

Верни СТРОГО JSON: {{"indices": [<номера>]}}""",
        max_tokens=60,
        temperature=0.3,
    )
    indices = [i for i in ((pick or {}).get("indices") or []) if isinstance(i, int) and 0 <= i < len(candidates)]
    if not indices:
        logger.info("Hacker News rubric: GPT found nothing suitable")
        return None

    for i in indices[:3]:
        cand = candidates[i]
        # Paywalls, 403s and JS-only pages return None — try the next pick.
        article = await fetch_article_text(cand["url"])
        if not article:
            logger.info(f"Hacker News rubric: unreadable article, skipping: {cand['url'][:80]}")
            continue
        text = await _retell(
            article,
            f"Перескажи статью «{cand['title']}»: о чём она, главный тезис и как это работает, с цифрами и деталями из текста. "
            "Начни с сути, без «в статье рассказывается».",
        )
        if not text:
            continue
        return {
            "kind": KIND_HN,
            "topic": "",
            "text": text,
            "url": cand["url"],
            "link_title": cand["title"],
            "raw_key": f"hn:{cand['url']}",
        }

    return None


_FETCHERS = {
    KIND_HISTORY: _fetch_history,
    KIND_WIKI: _fetch_wiki,
    KIND_HN: _fetch_hn,
}


async def get_fact_of_day(owner_id: int = GLOBAL_USER_ID, include_tech: bool = False) -> Optional[Dict[str, Any]]:
    """Get today's rubric: one of the three, chosen at random.

    Args:
        owner_id: whose history/cache to use. GLOBAL_USER_ID → the shared rubric that is
                  identical for every recipient; a real user id → that reader's own pick.
        include_tech: add the Hacker News rubric to the draw and select for a tech reader.

    Returns:
        {
            "kind": "history" | "wiki" | "hn",
            "emoji": str, "header": str,   # rubric heading
            "topic": str,                  # year / article title / ""
            "text": str,                   # 2-3 sentences retold from the source
            "url": str, "link_title": str, # link to the source
        }
        or None if every source failed.
    """
    today = datetime.now(_TBILISI_TZ).strftime("%Y-%m-%d")

    async with _fact_lock:
        cached = await get_item_shown_on(owner_id, CONTENT_TYPE, today)
        if cached:
            logger.info(f"Rubric of day (cached for {today}): {cached.get('text', '')[:40]}...")
            return cached

        recent_keys = await get_shown_keys(owner_id, CONTENT_TYPE)
        profile = _PROFILE_TECH if include_tech else _PROFILE_GENERAL

        kinds = [KIND_HISTORY, KIND_WIKI] + ([KIND_HN] if include_tech else [])
        random.shuffle(kinds)

        result = None
        for kind in kinds:
            logger.info(f"Rubric of day: trying «{RUBRIC_HEADERS[kind][1]}»")
            try:
                result = await _FETCHERS[kind](recent_keys, profile)
            except Exception as e:
                logger.warning(f"Rubric «{kind}» failed: {type(e).__name__}: {str(e)[:120]}")
                result = None
            if result:
                break

        if not result:
            logger.warning("All rubric sources failed or exhausted, returning None")
            return None

        result["emoji"], result["header"] = RUBRIC_HEADERS[result["kind"]]
        raw_key = result.pop("raw_key")
        await record_shown_item(
            owner_id,
            CONTENT_TYPE,
            raw_key,
            title=result.get("topic") or result.get("link_title"),
            url=result.get("url"),
            payload=result,
            shown_date=today,
        )

        logger.info(f"✓ Rubric of day [{result['kind']}]: {result['text'][:60]}...")
        return result
