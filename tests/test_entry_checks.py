"""Reading a typed message into entries: splitting, the checks, and the reply about wrong entries."""
from collections.abc import Iterator
from datetime import date, datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from bot.handlers.expense import expense_message_handler
from bot.services.entry_checks import CheckedMessage, Entry, EntryError, Reason, check_message, split_entries
from bot.texts import MESSAGES

DAY = date(2026, 7, 8)
ACCOUNTS = {"нал": (1, "cash"), "бит": (3, "transit"), "cash": (1, "cash")}
OWN_CARD = 2


@pytest.fixture(autouse=True)
def known_accounts() -> Iterator[None]:
    async def find_by_alias(_: object, alias: str) -> int | None:
        return ACCOUNTS.get(alias, (None,))[0]

    async def get_type(_: object, account_id: int) -> str:
        return "card" if account_id == OWN_CARD else next(t for i, t in ACCOUNTS.values() if i == account_id)

    with patch("db.accounts.find_by_alias", new=find_by_alias), \
         patch("db.accounts.get_type", new=get_type), \
         patch("db.accounts.find_owned_card", new=AsyncMock(return_value={"id": OWN_CARD})):
        yield


async def _check(text: str) -> CheckedMessage:
    return await check_message(text, 1001, MagicMock(), DAY)


async def _short(text: str) -> list[tuple[str, str, float]]:
    checked = await _check(text)
    assert checked.errors == ()
    return [(entry.item_name, entry.account, entry.amount) for entry in checked.entries]


# --- Splitting --------------------------------------------------------------------------

@pytest.mark.parametrize(("text", "entries"), [
    ("кофе нал 12,50", [("кофе", "нал", 12.5)]),
    ("кофе нал 12,5", [("кофе", "нал", 12.5)]),
    ("кофе нал 12,50 с другом", [("кофе", "нал", 12.5)]),
    ("кофе нал 12,50, хлеб нал 8", [("кофе", "нал", 12.5), ("хлеб", "нал", 8)]),
    ("кофе нал 12,50,хлеб нал 8", [("кофе", "нал", 12.5), ("хлеб", "нал", 8)]),
    ("кофе нал 12,50,хлеб нал 8,75", [("кофе", "нал", 12.5), ("хлеб", "нал", 8.75)]),
    ("кофе нал 12,хлеб нал 8", [("кофе", "нал", 12), ("хлеб", "нал", 8)]),
    ("кофе нал 12.50, хлеб нал 8", [("кофе", "нал", 12.5), ("хлеб", "нал", 8)]),
    # The next item starts with a digit.
    ("кофе нал 12,7up нал 8", [("кофе", "нал", 12), ("7up", "нал", 8)]),
    ("кофе нал 12,2 булки нал 8", [("кофе", "нал", 12), ("2 булки", "нал", 8)]),
    ("кофе нал 12,2 булки нал 8,50, сок нал 9", [("кофе", "нал", 12), ("2 булки", "нал", 8.5), ("сок", "нал", 9)]),
])
async def test_a_decimal_comma_does_not_split(text: str, entries: list[tuple[str, str, float]]) -> None:
    assert await _short(text) == entries


@pytest.mark.parametrize(("text", "parts"), [
    ("кофе нал 1,500", ["кофе нал 1", "500"]),
    ("кофе нал 1,500,00", ["кофе нал 1", "500", "00"]),
    ("кофе нал 12,50,75", ["кофе нал 12,50", "75"]),
    ("кофе нал 12,", ["кофе нал 12"]),
    ("кофе12,50 нал", ["кофе12", "50 нал"]),
])
def test_other_commas_split(text: str, parts: list[str]) -> None:
    assert split_entries(text) == parts


async def test_a_thousands_comma_is_refused_and_not_read_as_a_decimal_one() -> None:
    checked = await _check("диван нал 1,500")
    assert checked.entries == ()
    assert checked.errors == (EntryError(2, "500", Reason.NOT_ENOUGH_WORDS),)


@pytest.mark.parametrize("text", ["", " , ,", ","])
async def test_a_message_without_entries(text: str) -> None:
    assert await _check(text) == CheckedMessage(0)


# --- An entry ---------------------------------------------------------------------------

async def test_an_entry_has_everything_for_saving() -> None:
    [entry] = (await _check("Большой Кофе Нал 12,50 с Анной шекелей")).entries
    assert entry == Entry(
        number=1, item_name="большой кофе", amount=12.5, account_id=1, account="Нал", account_type="cash",
        comment="с Анной", day=DAY,
    )


@pytest.mark.parametrize(("word", "day"), [
    ("вчера", date(2026, 7, 7)), ("yesterday", date(2026, 7, 7)), ("Позавчера", date(2026, 7, 6)),
    ("сегодня", DAY), ("today", DAY),
])
async def test_a_day_word_counts_from_the_day_of_the_message(word: str, day: date) -> None:
    for text in (f"кофе {word} нал 15", f"кофе нал 15 {word}"):
        [entry] = (await _check(text)).entries
        assert (entry.item_name, entry.day, entry.comment) == ("кофе", day, None)


@pytest.mark.parametrize(("typed", "comment"), [
    ("шекелей.", None), ("usd", None), ("₪", None), ("шекелей на день рождения", "на день рождения"),
])
async def test_currency_words_are_not_a_comment(typed: str, comment: str | None) -> None:
    [entry] = (await _check(f"ремонт в ванной бит 300 {typed}")).entries
    assert (entry.item_name, entry.amount, entry.comment) == ("ремонт в ванной", 300, comment)


# --- The checks -------------------------------------------------------------------------

@pytest.mark.parametrize(("text", "reason", "account"), [
    ("кофе", Reason.NOT_ENOUGH_WORDS, ""),
    ("кофе вчера", Reason.NOT_ENOUGH_WORDS, ""),
    ("кофе нал много", Reason.INVALID_AMOUNT, ""),
    ("5 нал кофе", Reason.INVALID_AMOUNT, ""),
    ("кофе 20", Reason.ACCOUNT_MISSING, ""),
    ("кофе Чек 20", Reason.UNKNOWN_ACCOUNT, "Чек"),
    ("такси карта 150.01", Reason.CARD_LIMIT_EXCEEDED, ""),
    ("такси карта 150,01", Reason.CARD_LIMIT_EXCEEDED, ""),
    ("такси card -400", Reason.CARD_LIMIT_EXCEEDED, ""),
])
async def test_every_check(text: str, reason: Reason, account: str) -> None:
    assert await _check(text) == CheckedMessage(1, errors=(EntryError(1, text, reason, account),))


@pytest.mark.parametrize("text", ["такси карта 150", "такси карта -150", "диван нал 5000", "диван бит 5000"])
async def test_the_limit_is_only_for_cards_and_allows_150(text: str) -> None:
    assert len((await _check(text)).entries) == 1


async def test_a_user_without_a_card_cannot_name_it() -> None:
    with patch("db.accounts.find_owned_card", new=AsyncMock(return_value=None)):
        [error] = (await _check("такси карта 10")).errors
    assert (error.reason, error.account) == (Reason.UNKNOWN_ACCOUNT, "карта")


async def test_only_the_wrong_entries_are_returned_with_their_numbers() -> None:
    """Empty parts are not counted."""
    checked = await _check("кофе нал 12,, хлеб 8, ,сок нал 9, такси карта 400")
    assert checked == CheckedMessage(4, errors=(
        EntryError(2, "хлеб 8", Reason.ACCOUNT_MISSING),
        EntryError(4, "такси карта 400", Reason.CARD_LIMIT_EXCEEDED),
    ))


# --- The reply --------------------------------------------------------------------------

async def _reply(text: str, lang: str = "ru") -> str:
    """The answer to a message with errors. Nothing may be saved."""
    update = MagicMock()
    update.message = AsyncMock()
    update.message.text = text
    update.message.date = datetime.now(timezone.utc)
    update.message.reply_to_message = None
    update.effective_user.id = 1001
    update.effective_user.language_code = lang
    with patch("bot.handlers.expense.check_access", new=AsyncMock(return_value=True)), \
         patch("bot.handlers.expense.save_expense_item", new_callable=AsyncMock) as save:
        await expense_message_handler(update, MagicMock())
    save.assert_not_called()
    update.message.reply_text.assert_called_once()
    return update.message.reply_text.call_args.args[0]


async def test_the_reply_lists_only_the_wrong_entries() -> None:
    assert await _reply("кофе нал 12, хлеб 8, такси карта 400") == (
        "Ничего не записано.\n"
        "❌ Запись 2 «хлеб 8»: не указан источник (нал, карта, бит).\n"
        "❌ Запись 3 «такси карта 400»: траты по карте больше 150 ₪ вносятся только через выписку.\n"
        "Исправьте и отправьте всё сообщение заново."
    )


async def test_the_reply_about_a_single_entry_has_no_number() -> None:
    assert await _reply("хлеб чек {8} 8") == (
        "Ничего не записано.\n"
        "❌ «хлеб чек {8} 8»: неизвестный источник «{8}».\n"
        "Исправьте и отправьте всё сообщение заново."
    )


async def test_the_reply_in_english() -> None:
    assert await _reply("lonely, bread cash x", "en") == (
        "Nothing was saved.\n"
        "❌ Entry 1 “lonely”: not enough words, the format is: item source amount [comment].\n"
        "❌ Entry 2 “bread cash x”: the amount can't be read.\n"
        "Correct it and send the whole message again."
    )


def test_every_reason_has_a_text() -> None:
    for lang, messages in MESSAGES.items():
        assert {reason.value for reason in Reason} <= set(messages), lang
