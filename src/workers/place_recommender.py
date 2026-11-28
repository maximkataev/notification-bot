"""Place of the day: cafe, restaurant, park or interesting location to visit.

Recommendation content for the digest — one place per day. Tbilisi for Маша and
Максим (a place to visit together), Vienna for Юля. There is no reliable free
"places to visit" API that would provide the description/vibe, so gpt-5.4-mini
still writes the pick and the description — but nothing stops it from inventing
a plausible-sounding place, so every candidate name is checked against the
Foursquare Places API (src/utils/foursquare_places.py) before it is ever shown.
If the first candidate doesn't verify, one retry is allowed with that name
excluded; if nothing verifies, the section is skipped for the day.

History: every sent (and verified) place is stored per city in the shared content
history (SQLite, see src/db/database.py) for CONTENT_HISTORY_DAYS (90) days and
passed to the model as an exclusion list, so a place is never repeated within that
window. Entries from the old data/place_history*.json files are imported into the
same store on startup. The chosen place is cached per day, so all recipients of a
city get the same place on a given date.

Per project rules: NO HARDCODED FALLBACKS — if generation or verification fails,
return None and the scheduler simply omits the section.
"""

import asyncio
import json
import logging
import random
from datetime import datetime
from typing import Optional, Dict, Any

from src.db.database import (
    GLOBAL_USER_ID,
    get_item_shown_on,
    get_shown_keys,
    record_shown_item,
)
from src.utils.foursquare_places import verify_place_exists
from src.utils.openai_client import get_client

logger = logging.getLogger(__name__)

_place_lock = asyncio.Lock()

# GPT is asked for a place, then the name is checked against Foursquare before
# it's ever shown. If the first pick doesn't verify, one retry is allowed with
# the failed name excluded; after that the section is skipped for the day
# rather than shown unverified (see CLAUDE.md: no hardcoded fallbacks / real
# data only — this is the same rule applied to LLM-invented places).
_MAX_VERIFY_ATTEMPTS = 2


def _content_type(city: str) -> str:
    """History key per city ("place_tbilisi" / "place_vienna")."""
    return f"place_{city}"


# Rotate the kind of place day to day so the section stays varied.
_PLACE_KINDS = {
    "tbilisi": [
        "уютное спешелти-кафе, кофейня или пекарня для приятного завтрака или кофе (как spot by chiti, локальные обжарщики, классная выпечка)",
        "стильный качественный ресторан, бистро или гастробар (как ресторан Nilo, авторская кухня, красивый интерьер, качественные продукты)",
        "атмосферный винный бар с натуральными винами, крафтовое или вечернее место с характером",
        "интересная локация для повседневной жизни и прогулок (живописная улочка для пеших прогулок, прикольное граффити/мурал, магазин виниловых пластинок, концепт-стор, скрытый зелёный дворик)",
    ],
    "vienna": [
        "атмосферное кафе или кофейня (в том числе классические венские кофейни)",
        "хороший ресторан (австрийская или интересная кухня)",
        "парк, сад или зелёная зона для прогулки",
        "интересная локация (смотровая площадка, необычный район, музей, арт-пространство, рынок)",
    ],
}

# Per-city wording for the generation prompt.
_CITY_META = {
    "tbilisi": {
        "city_prep": "Тбилиси",          # "место в ..."
        "audience": "паре (Максим и Мария)",
        "guide": "You are a local Tbilisi guide for Russian speakers. Recommend only real, existing places. Reply with valid JSON only.",
        # Места для повседневной жизни с хорошим вкусом, анти-попса и не бомжовое.
        "style": (
            "\n- НЕ предлагай попсовые туристические места и банальности (Мтацминда, фуникулёр, мост Мира, "
            "серные бани, Нарикала, пр. Руставели «в лоб», Fabrika и другой очевидный мейнстрим).\n"
            "- Выбирай места для повседневной жизни, куда ходят местные и экспаты с хорошим вкусом: "
            "классные кафе и спешелти-кофейни (хороший ориентир — spot by chiti), стильные качественные "
            "рестораны и бистро (хороший ориентир — Nilo), прикольное стрит-арт/граффити, приятные улочки "
            "для прогулок (Сололаки, Вера, Чугурети), магазин виниловых пластинок (Vodkast Records и др.).\n"
            "- ВАЖНО: место должно быть качественным, эстетичным и аккуратным (НЕ бомжовые забегаловки, "
            "не обшарпанные столовые без атмосферы, а места с душой, вкусом и приятным сервисом).\n"
            "- Место должно РЕАЛЬНО существовать и работать в Тбилиси."
        ),
    },
    "vienna": {
        "city_prep": "Вене",
        "audience": "девушке (Юля)",
        "guide": "You are a local Vienna guide for Russian speakers. Recommend only real, existing places. Reply with valid JSON only.",
        "style": "",
    },
}


async def get_place_of_day(city: str = "tbilisi") -> Optional[Dict[str, Any]]:
    """Recommend one place in the city to visit, avoiding repeats within 90 days.

    Args:
        city: "tbilisi" or "vienna".

    Returns:
        {
            "name": str,        # place name
            "kind": str,        # "кафе" | "ресторан" | "парк" | "локация"
            "area": str,        # district / area of the city
            "description": str, # why it is worth visiting (Russian, 1-2 sentences)
        }
        or None if generation fails.
    """
    if city not in _CITY_META:
        city = "tbilisi"
    meta = _CITY_META[city]

    today = datetime.now().strftime("%Y-%m-%d")
    content_type = _content_type(city)

    async with _place_lock:
        # Same day → return the already-chosen place so every recipient sees the same one.
        cached = await get_item_shown_on(GLOBAL_USER_ID, content_type, today)
        if cached:
            logger.info(f"Place of day [{city}] (cached for {today}): {cached.get('name')}")
            return cached

        # Everything sent in the last 90 days is off limits.
        recent_places = await get_shown_keys(GLOBAL_USER_ID, content_type)

        try:
            kind = random.choice(_PLACE_KINDS[city])

            avoid_block = ""
            if recent_places:
                joined = "\n".join(f"- {p}" for p in recent_places)
                avoid_block = (
                    "\n\nНЕ предлагай эти места (они уже были за последние 90 дней):\n"
                    + joined
                )

            result = None
            unverified_names = []

            for attempt in range(1, _MAX_VERIFY_ATTEMPTS + 1):
                retry_block = ""
                if unverified_names:
                    joined_failed = "\n".join(f"- {n}" for n in unverified_names)
                    retry_block = (
                        "\n\nЭти названия НЕ удалось подтвердить как реально существующие "
                        "(похоже, ты их выдумал или перепутал) — НЕ предлагай их снова, "
                        "выбери другое место, в существовании которого ты уверен на 100%:\n"
                        + joined_failed
                    )

                prompt = f"""Порекомендуй ОДНО место в {meta['city_prep']}, которое стоит посетить {meta['audience']} на сегодня ({today}).
Тип на сегодня: {kind}.

Требования:
- Место должно быть РЕАЛЬНЫМ и существующим в {meta['city_prep']} (никаких выдуманных названий).
- Работающее место, которое можно найти на картах.
- Укажи район/местоположение.
- Дай короткое (1-2 предложения) живое описание на русском с КОНКРЕТИКОЙ, которой нет у других мест: что именно там заказать или посмотреть, чем оно отличается (фирменное блюдо, сорт кофе, деталь интерьера, история места, кто его держит).
- ЗАПРЕЩЕНЫ пустые общие слова: «уютная атмосфера», «приятное место», «стоит заглянуть», «идеально для прогулки», «кофейни и лавки», «отличный выбор», «для любителей». Каждое такое слово замени фактом.{meta['style']}{avoid_block}{retry_block}

Верни СТРОГО JSON-объект без markdown и пояснений:
{{
  "name": "название места",
  "kind": "кафе" или "ресторан" или "парк" или "локация",
  "area": "район/местоположение в {meta['city_prep']}",
  "description": "описание на русском, 1-2 предложения"
}}"""

                response = await get_client().chat.completions.create(
                    model="gpt-5.4-mini",
                    max_completion_tokens=300,
                    temperature=1.0,
                    messages=[
                        {"role": "system", "content": meta["guide"]},
                        {"role": "user", "content": prompt},
                    ],
                )

                raw = response.choices[0].message.content.strip()

                # Strip markdown code fences if present
                if "```json" in raw:
                    raw = raw.split("```json")[1].split("```")[0].strip()
                elif "```" in raw:
                    raw = raw.split("```")[1].split("```")[0].strip()

                data = json.loads(raw)

                name = (data.get("name") or "").strip()
                description = (data.get("description") or "").strip()
                if not name or not description:
                    logger.warning(f"Place of day [{city}] attempt {attempt}: missing name or description")
                    continue

                # Verify against Foursquare before trusting the model. A miss
                # here (no match, lookup failed, or key not configured) is
                # never treated as "probably real" — see foursquare_places.py.
                verified = await verify_place_exists(name, city)
                if not verified:
                    unverified_names.append(name)
                    logger.warning(
                        f"Place of day [{city}] attempt {attempt}: '{name}' failed verification"
                        + (", retrying" if attempt < _MAX_VERIFY_ATTEMPTS else ", giving up")
                    )
                    continue

                result = {
                    "name": name,
                    "kind": (data.get("kind") or "локация").strip(),
                    "area": (data.get("area") or "").strip(),
                    "description": description,
                }
                break

            if not result:
                logger.warning(
                    f"Place of day [{city}]: no verifiable place after {_MAX_VERIFY_ATTEMPTS} attempts, skipping section"
                )
                return None

            # Record in history so it is not repeated for 90 days (and so every
            # recipient of today's digest gets this same place).
            await record_shown_item(
                GLOBAL_USER_ID,
                content_type,
                result["name"],
                title=result["name"],
                payload=result,
                shown_date=today,
            )

            logger.info(f"✓ Place of day [{city}]: {result['name']} ({result['area']})")
            return result

        except Exception as e:
            logger.warning(f"Failed to get place of day [{city}]: {type(e).__name__}: {e}")
            return None
