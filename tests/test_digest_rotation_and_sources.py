"""Unit tests (no network): section rotation, market calendar labels, Telegram events parsing."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.bot.scheduler import ROTATION_SCHEDULE, ROTATION_USERS, _section_due
from src.workers.fact_of_day import _trim_to_sentences
from src.workers.market_calendar import _macro_label
from src.workers.tbilisi_telegram_events import _collapse_reposts, _date_supported_by_post, _parse_posts
from datetime import datetime


def test_rotation_only_for_rotation_users():
    rotated = next(iter(ROTATION_USERS))
    # A non-rotation user gets every section every day
    assert all(_section_due(1, section, wd) for section in ROTATION_SCHEDULE for wd in range(7))
    # A rotation user gets a section only on its weekdays
    for section, days in ROTATION_SCHEDULE.items():
        for wd in range(7):
            assert _section_due(rotated, section, wd) is (wd in days)


def test_rotation_keeps_days_light():
    # No weekday carries more than 3 rotated sections
    for wd in range(7):
        assert sum(wd in days for days in ROTATION_SCHEDULE.values()) <= 3


def test_macro_label():
    assert _macro_label("Fed Interest Rate Decision") == "решение ФРС по ставке"
    assert _macro_label("Core Inflation Rate YoY") == "базовая инфляция (CPI)"
    assert _macro_label("Inflation Rate YoY") == "инфляция (CPI)"
    assert _macro_label("Housing Starts") is None


def test_trim_to_sentences():
    text = "Первое предложение. Второе предложение. Третье предложение."
    assert _trim_to_sentences(text, 200) == text
    assert _trim_to_sentences(text, 45) == "Первое предложение. Второе предложение."


def test_parse_telegram_posts():
    html = """
    <div class="tgme_widget_message" data-post="tbilisi_dosug/101">
      <div class="tgme_widget_message_text">#24ноября2026<br/>(вт) 20:00 Концерт</div>
      <a class="tgme_widget_message_date"><time datetime="2026-11-22T09:09:51+00:00"></time></a>
    </div>
    <div class="tgme_widget_message" data-post="tbilisi_dosug/102"><i>no text</i></div>
    """
    posts = _parse_posts(html, "tbilisi_dosug")
    assert len(posts) == 1
    assert posts[0]["id"] == 101
    assert posts[0]["url"] == "https://t.me/tbilisi_dosug/101"
    assert "Концерт" in posts[0]["text"]
    assert posts[0]["posted_at"].hour == 13  # 09:09 UTC → Tbilisi (+4)


def test_date_must_be_in_post():
    post = {"text": "26.11 20.00 Лекция в Spark Space"}
    assert _date_supported_by_post(datetime(2026, 11, 26), post)
    assert not _date_supported_by_post(datetime(2026, 11, 27), post)
    assert _date_supported_by_post(datetime(2026, 11, 27), {"text": "Завтра в 19:00 киноклуб"})


def _ev(title, location="Тбилиси", time="19:00", **extra):
    return {"title": title, "date": "2026-11-22", "time": time, "location": location,
            "price": "", "description": "", **extra}


def test_collapse_reposts():
    events = [
        _ev("Секретного гитлера", "Coffee Lair"),
        _ev("Секретный Гитлер в кофейне", "кофейня Coffee Lair, ул. Читая", price="15₾"),  # same title words
        _ev("Живая музыка", "Aghmashenebeli 46/10"),
        _ev("Мистические звуки лиры", "Aghmashenebeli 46/10"),  # same venue + time
        _ev("Киноклуб", "Auditoria", time="20:00"),
    ]
    result = _collapse_reposts(events)
    assert len(result) == 3
    # the more complete copy (with a price) wins
    assert result[0]["price"] == "15₾"
