"""Reads a typed message into entries, or says what is wrong with it.

All checks of the input are here and run before anything is written. One wrong entry refuses the
whole message, so the user can correct it and send it again. Nothing here writes to the database or
knows about categories.
"""
import re
from dataclasses import dataclass
from datetime import date, timedelta
from enum import Enum

from psycopg import AsyncConnection

from db import accounts

CARD_LIMIT = 150  # ILS; bigger card purchases come from the statement

# "12,50": digits, a comma, one or two digits, and nothing else in the word. If another number follows in the
# same entry, the comma separates two entries: "coffee cash 12,2 buns cash 8".
_DECIMAL_COMMA = re.compile(r"(?<!\S)\d+(,)\d{1,2}(?!\w)(?![^,]*\s[-+]?\d+(?:\.\d+)?(?![^\s,]))")

# In the order they are looked for.
_DAYS_AGO = {'вчера': 1, 'yesterday': 1, 'позавчера': 2, 'сегодня': 0, 'today': 0}

_CURRENCIES = {
    'шекелей', 'шекеля', 'шекель', 'шек', 'shekels', 'shekel', 'nis', 'ils', '₪',
    'рублей', 'рубля', 'рубль', 'руб', 'rubles', 'ruble', 'rub',
    'долларов', 'доллара', 'доллар', 'dollars', 'dollar', 'usd', '$',
    'евро', 'euros', 'euro', 'eur', '€'
}


class Reason(Enum):
    """The values are keys of bot/texts.py."""

    NOT_ENOUGH_WORDS = "not_enough_words"
    INVALID_AMOUNT = "invalid_amount"
    ACCOUNT_MISSING = "account_missing"
    UNKNOWN_ACCOUNT = "unknown_account"
    CARD_LIMIT_EXCEEDED = "card_limit_exceeded"


@dataclass(frozen=True)
class Entry:
    number: int  # in the message, from 1
    item_name: str
    amount: float  # as typed, without the sign of its category
    account_id: int
    account: str  # the word as typed
    account_type: str
    comment: str | None
    day: date


@dataclass(frozen=True)
class EntryError:
    number: int
    original: str
    reason: Reason
    account: str = ""


@dataclass(frozen=True)
class CheckedMessage:
    """Either all entries or only the errors. Both are empty if the message has no entries."""

    count: int
    entries: tuple[Entry, ...] = ()
    errors: tuple[EntryError, ...] = ()


async def check_message(text: str, user_id: int, conn: AsyncConnection, sent_on: date) -> CheckedMessage:
    """`sent_on` is the day the message was sent; "yesterday" counts from it."""
    parts = split_entries(text)
    checked = [await _check_entry(number, part, user_id, conn, sent_on) for number, part in enumerate(parts, 1)]
    if errors := tuple(item for item in checked if isinstance(item, EntryError)):
        return CheckedMessage(len(parts), errors=errors)
    return CheckedMessage(len(parts), entries=tuple(item for item in checked if isinstance(item, Entry)))


def split_entries(text: str) -> list[str]:
    """The parts between commas without the empty ones. A decimal comma does not split."""
    decimal_commas = {match.start(1) for match in _DECIMAL_COMMA.finditer(text)}
    parts = []
    start = 0
    for position in [i for i, char in enumerate(text) if char == ',' and i not in decimal_commas] + [len(text)]:
        parts.append(text[start:position].strip())
        start = position + 1
    return [part for part in parts if part]


async def _check_entry(
    number: int, original: str, user_id: int, conn: AsyncConnection, sent_on: date
) -> Entry | EntryError:
    """Reads 'item account amount [comment]', with a word for the day anywhere."""
    words, day = _take_day(original.split(), sent_on)
    if len(words) < 2:
        return EntryError(number, original, Reason.NOT_ENOUGH_WORDS)

    found = _find_amount(words)
    if found is None:
        return EntryError(number, original, Reason.INVALID_AMOUNT)
    position, amount = found

    if position < 2:
        return EntryError(number, original, Reason.ACCOUNT_MISSING)
    account = words[position - 1]
    account_id = await _resolve_account(account, user_id, conn)
    if not account_id:
        return EntryError(number, original, Reason.UNKNOWN_ACCOUNT, account)
    account_type = await accounts.get_type(conn, account_id)
    if account_type == 'card' and abs(amount) > CARD_LIMIT:
        return EntryError(number, original, Reason.CARD_LIMIT_EXCEEDED)

    return Entry(
        number=number,
        item_name=" ".join(words[:position - 1]).lower(),
        amount=amount,
        account_id=account_id,
        account=account,
        account_type=account_type,
        comment=_without_currencies(words[position + 1:]),
        day=day,
    )


def _take_day(words: list[str], sent_on: date) -> tuple[list[str], date]:
    """Removes the word that names a day."""
    lowered = [word.lower() for word in words]
    for day_word, days_ago in _DAYS_AGO.items():
        if day_word in lowered:
            position = lowered.index(day_word)
            return words[:position] + words[position + 1:], sent_on - timedelta(days=days_ago)
    return words, sent_on


def _find_amount(words: list[str]) -> tuple[int, float] | None:
    """The last number, with its position. The first word is always the item."""
    for position in range(len(words) - 1, 0, -1):
        try:
            return position, float(words[position].replace(',', '.'))
        except ValueError:
            continue
    return None


def _without_currencies(words: list[str]) -> str | None:
    kept = [word for word in words if word.lower().strip('.,!?;:') not in _CURRENCIES]
    return " ".join(kept) or None


async def _resolve_account(word: str, user_id: int, conn: AsyncConnection) -> int | None:
    """The account a typed word names: 'карта'/'card' is the user's own card, else account_aliases."""
    word = word.lower()
    if word in ('карта', 'card'):
        card = await accounts.find_owned_card(conn, user_id)
        return card['id'] if card else None
    return await accounts.find_by_alias(conn, word)
