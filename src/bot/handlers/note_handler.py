"""Evening note for Маша: Максим's reply becomes the closing line of her next digest."""

import logging
from datetime import datetime, timedelta
from typing import Optional

from aiogram import F, Router, types
from aiogram.filters import BaseFilter, Command, CommandObject
from pytz import timezone

from src.bot.auth import AuthorizedOnly, get_authorized_id
from src.db.database import has_pending_digest_note, save_digest_note

logger = logging.getLogger(__name__)
router = Router()

# Whose digest the note closes
NOTE_TARGET_USER_ID = 184010236  # Маша
NOTE_MAX_CHARS = 1000
TBILISI = timezone("Asia/Tbilisi")


def next_digest_date() -> str:
    """Date of the nearest upcoming 08:00 digest (today if it hasn't gone out yet)."""
    now = datetime.now(TBILISI)
    day = now.date() if now.hour < 8 else now.date() + timedelta(days=1)
    return day.isoformat()


class PendingNoteReply(BaseFilter):
    """Plain text from Максим while the bot is waiting for his evening answer.

    Silent for everyone else (no "access denied" replies), so it can safely sit
    in front of other free-text handlers.
    """

    async def __call__(self, message: types.Message) -> bool:
        if not message.from_user or message.from_user.id != get_authorized_id():
            return False
        return await has_pending_digest_note()


async def _store(message: types.Message, text: str, note_date: Optional[str]) -> None:
    text = text.strip()
    if len(text) > NOTE_MAX_CHARS:
        await message.reply(f"Длинновато ({len(text)} символов), максимум {NOTE_MAX_CHARS}. Сократи, пожалуйста.")
        return
    saved_for = await save_digest_note(text, NOTE_TARGET_USER_ID, note_date)
    if not saved_for:
        await message.reply("Не нашёл ожидающего вопроса. Для ручной записи: /note текст")
        return
    logger.info(f"Digest note saved for {NOTE_TARGET_USER_ID} on {saved_for} ({len(text)} chars)")
    await message.reply(f"Записал. Уйдёт Маше в конце дайджеста {saved_for}. Изменить: /note новый текст")


@router.message(PendingNoteReply(), F.text, ~F.text.startswith("/"))
async def note_reply(message: types.Message):
    """Answer to the evening question."""
    await _store(message, message.text, None)


@router.message(Command("note"), AuthorizedOnly())
async def note_command(message: types.Message, command: CommandObject):
    """/note <text> — set or replace the note for the next digest of Маша."""
    if not command.args:
        await message.reply("Напиши текст после команды: /note люблю тебя сильнее, чем субботний завтрак")
        return
    await _store(message, command.args, next_digest_date())
