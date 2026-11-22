"""Markets calendar: today's market-moving US events for the digest.

One line, shown ONLY on days when something is scheduled:
- key macro releases (Fed decision, CPI, payrolls, PCE, GDP …) — TradingView economic calendar
- earnings of heavyweight companies — TradingView scanner

Real data only, no keys. Any failure is non-fatal: the line is simply omitted.
"""

import asyncio
import logging
from datetime import datetime, timedelta
from typing import Dict, List, Optional, Tuple

import httpx
from pytz import timezone, utc

logger = logging.getLogger(__name__)

_CALENDAR_URL = "https://economic-calendar.tradingview.com/events"
_SCANNER_URL = "https://scanner.tradingview.com/america/scan"
_HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; NotificationBot/1.0)",
    "Origin": "https://www.tradingview.com",
}
_REQUEST_TIMEOUT = 10.0
_TBILISI_TZ = timezone("Asia/Tbilisi")

# Only companies big enough to move the S&P 500 / Nasdaq on their own.
EARNINGS_MIN_MARKET_CAP = 300e9
EARNINGS_MAX_SHOWN = 5

# Releases that actually move the indices, matched against the event title
# (lowercased substring) → Russian label. Order matters: first match wins.
KEY_MACRO_EVENTS: List[Tuple[str, str]] = [
    ("fed interest rate decision", "решение ФРС по ставке"),
    ("fomc economic projections", "прогнозы ФРС"),
    ("fed press conference", "пресс-конференция ФРС"),
    ("fomc minutes", "протокол ФРС"),
    ("core inflation rate yoy", "базовая инфляция (CPI)"),
    ("inflation rate yoy", "инфляция (CPI)"),
    ("core pce price index mom", "базовый PCE"),
    ("non farm payrolls", "занятость (Non-Farm Payrolls)"),
    ("unemployment rate", "безработица"),
    ("gdp growth rate qoq", "ВВП США"),
    ("ism manufacturing pmi", "ISM Manufacturing PMI"),
    ("ism services pmi", "ISM Services PMI"),
]


def _session_window() -> Tuple[datetime, datetime]:
    """UTC window covering today's US session as seen from Tbilisi.

    The digest goes out at 08:00 Tbilisi, hours before Wall Street opens, so the
    upcoming session falls on the same calendar date. It ends at 20:00 ET, which is
    already the next day in UTC — hence the +28h (covers after-close earnings).
    """
    now = datetime.now(_TBILISI_TZ)
    start_local = now.replace(hour=0, minute=0, second=0, microsecond=0)
    start = start_local.astimezone(utc)
    return start, start + timedelta(hours=28)


def _macro_label(title: str) -> Optional[str]:
    low = (title or "").lower()
    for needle, label in KEY_MACRO_EVENTS:
        if needle in low:
            return label
    return None


async def _get_macro_events(client: httpx.AsyncClient, start: datetime, end: datetime) -> List[str]:
    """Key US macro releases in the window, as «label (HH:MM)» in Tbilisi time."""
    res = await client.get(
        _CALENDAR_URL,
        params={
            "from": start.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
            "to": end.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
            "countries": "US",
        },
    )
    res.raise_for_status()

    seen: Dict[str, str] = {}
    for event in sorted(res.json().get("result") or [], key=lambda e: e.get("date") or ""):
        label = _macro_label(event.get("title", ""))
        if not label or label in seen:
            continue
        try:
            when = datetime.strptime(event["date"][:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=utc)
        except (KeyError, ValueError):
            continue
        seen[label] = when.astimezone(_TBILISI_TZ).strftime("%H:%M")

    return [f"{label} ({hhmm})" for label, hhmm in seen.items()]


async def _get_earnings(client: httpx.AsyncClient, start: datetime, end: datetime) -> List[str]:
    """Tickers of heavyweight companies reporting in the window, biggest first."""
    res = await client.post(
        _SCANNER_URL,
        json={
            "filter": [
                {
                    "left": "earnings_release_next_date",
                    "operation": "in_range",
                    "right": [int(start.timestamp()), int(end.timestamp())],
                },
                {"left": "market_cap_basic", "operation": "greater", "right": EARNINGS_MIN_MARKET_CAP},
                {"left": "is_primary", "operation": "equal", "right": True},
            ],
            "sort": {"sortBy": "market_cap_basic", "sortOrder": "desc"},
            "range": [0, EARNINGS_MAX_SHOWN],
            "columns": ["name", "market_cap_basic"],
        },
    )
    res.raise_for_status()
    return [row["d"][0] for row in res.json().get("data") or [] if row.get("d") and row["d"][0]]


async def get_market_calendar_line() -> Optional[str]:
    """One digest line with today's market events, or None on a quiet day / failure.

    Example: «🗓 Сегодня на рынках: базовый PCE (17:30), ВВП США (17:30); отчёты: NVDA, CRM»
    """
    start, end = _session_window()

    async with httpx.AsyncClient(timeout=_REQUEST_TIMEOUT, headers=_HEADERS) as client:
        macro, earnings = await asyncio.gather(
            _get_macro_events(client, start, end),
            _get_earnings(client, start, end),
            return_exceptions=True,
        )

    if isinstance(macro, Exception):
        logger.warning(f"Market calendar (macro) failed: {type(macro).__name__}: {str(macro)[:100]}")
        macro = []
    if isinstance(earnings, Exception):
        logger.warning(f"Market calendar (earnings) failed: {type(earnings).__name__}: {str(earnings)[:100]}")
        earnings = []

    parts = []
    if macro:
        parts.append(", ".join(macro))
    if earnings:
        parts.append("отчёты: " + ", ".join(earnings))

    if not parts:
        logger.info("Market calendar: nothing scheduled today")
        return None

    line = "🗓 Сегодня на рынках: " + "; ".join(parts)
    logger.info(f"✓ Market calendar: {line}")
    return line
