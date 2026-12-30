"""A statement file sent to the bot goes to S3 under the same name as from the computer.

The bot does not read the file. What it cannot learn from the file name, it asks with buttons. Nothing
is remembered between the presses: the question is a reply to the file's message, so the file is found
again from there, and the answers so far are in the button's data, "stmt:<bank>:<period>:<account id>".
"""
import asyncio
import logging
import tempfile
from datetime import date
from pathlib import Path

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Message, Update
from telegram.ext import ContextTypes

from bot.config import SENDER_METADATA, Config
from bot.handlers.common import check_access
from bot.services.expense import get_local_date
from bot.texts import get_text
from db import accounts, pool
from storage.s3 import build_s3_key, upload_file_to_s3
from storage.statements import EXTENSIONS, detect_source, find_card, full_name, name_for_period

logger = logging.getLogger(__name__)

CALLBACK_PREFIX = "stmt:"
BANKS = {"leumi": "Leumi", "isracard": "Isracard", "bit": "Bit"}
Reply = tuple[str, InlineKeyboardMarkup | None]


async def document_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """A new file: send it to S3, or ask the first question."""
    if not await check_access(update):
        return
    message = update.message
    lang = update.effective_user.language_code
    document = message.document
    if Path(document.file_name or "").suffix.lower() not in EXTENSIONS:
        await message.reply_text(get_text("import_invalid_extension", lang))
        return
    if not Config.LANDING_BUCKET:
        await message.reply_text(get_text("statement_off", lang))
        return
    text, keyboard = await _next_step(message, detect_source(document.file_name), None, None, lang, context)
    # do_quote makes it a reply to the file, which the button press needs.
    await message.reply_text(text, reply_markup=keyboard, do_quote=True)


async def statement_callback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """An answer to a question about a file. The caller has checked the access."""
    query = update.callback_query
    lang = update.effective_user.language_code
    # Telegram leaves the messages out when they are too old or deleted.
    file_message = query.message.reply_to_message if isinstance(query.message, Message) else None
    if file_message is None or file_message.document is None:
        await query.edit_message_text(get_text("statement_file_gone", lang))
        return
    source, period, account_id = (query.data.split(":")[1:] + ["", ""])[:3]
    text, keyboard = await _next_step(
        file_message, source, period or None, int(account_id) if account_id else None, lang, context
    )
    await query.edit_message_text(text, reply_markup=keyboard)


async def _next_step(
    message: Message, source: str | None, period: str | None, account_id: int | None,
    lang: str | None, context: ContextTypes.DEFAULT_TYPE,
) -> Reply:
    """Ask for the first thing that is missing, or send the file."""
    document = message.document
    if source is None:
        return get_text("statement_ask_bank", lang), _keyboard([(name, key) for key, name in BANKS.items()])
    name = full_name(source, document.file_name)
    if name is None:
        if period is None:
            question = "statement_ask_year" if source == "bit" else "statement_ask_month"
            periods = _periods(source, get_local_date(message.date))
            return get_text(question, lang, bank=BANKS[source]), _keyboard(
                [(label, f"{source}:{value}") for label, value in periods]
            )
        card = None
        if source == "isracard":
            card = find_card(document.file_name)
            if card is None:
                async with pool.connection() as conn:
                    cards = await accounts.list_with_card_digits(conn)
                card = next((c["card_last4"] for c in cards if c["id"] == account_id), None)
                if card is None:
                    if not cards:
                        return get_text("statement_no_cards", lang), None
                    return get_text("statement_ask_card", lang), _keyboard(
                        [(_card_label(c, lang), f"{source}:{period}:{c['id']}") for c in cards], per_row=1
                    )
        name = name_for_period(source, period, Path(document.file_name).suffix, card)
    return await _send(message, source, name, lang, context), None


async def _send(
    message: Message, source: str, name: str, lang: str | None, context: ContextTypes.DEFAULT_TYPE
) -> str:
    # The result of the loading goes to who sent the file, whoever pressed the buttons.
    metadata = {SENDER_METADATA: str(message.from_user.id)} if message.from_user else {}
    try:
        file = await context.bot.get_file(message.document.file_id)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "statement"
            await file.download_to_drive(path)
            await asyncio.to_thread(upload_file_to_s3, path, Config.LANDING_BUCKET, build_s3_key(source, name), metadata)
    except Exception:
        logger.exception("A statement was not sent to S3")
        return get_text("statement_failed", lang)
    return get_text("statement_sent", lang, bank=BANKS[source], name=name)


def _periods(source: str, today: date) -> list[tuple[str, str]]:
    """Button labels and values, oldest first. Bit exports a whole year, the others a month."""
    if source == "bit":
        return [(str(year), str(year)) for year in (today.year - 1, today.year)]
    # Isracard names a statement by the month of the charge, which may be the next one.
    newest = 1 if source == "isracard" else 0
    months = [today.year * 12 + today.month - 1 + offset for offset in range(newest - 5, newest + 1)]
    return [(f"{m % 12 + 1:02}.{m // 12}", f"{m // 12}_{m % 12 + 1:02}") for m in months]


def _card_label(account: dict, lang: str | None) -> str:
    name = account["name"].get(lang or "en") or account["name"].get("ru", "")
    return f"{name} •{account['card_last4']}"


def _keyboard(options: list[tuple[str, str]], per_row: int = 3) -> InlineKeyboardMarkup:
    buttons = [InlineKeyboardButton(label, callback_data=CALLBACK_PREFIX + data) for label, data in options]
    return InlineKeyboardMarkup([buttons[i:i + per_row] for i in range(0, len(buttons), per_row)])
