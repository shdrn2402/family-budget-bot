"""A statement sent to the bot: what it asks, and the name the file gets in S3 (#111)."""
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from telegram import Message, User

from bot.handlers.document import document_handler, statement_callback_handler
from bot.texts import get_text
from storage import statements

SENT = datetime(2026, 12, 31, 23, 0, tzinfo=timezone.utc)
CARDS = [
    {"id": 1, "name": {"en": "Anna", "ru": "Анна"}, "card_last4": "1111"},
    {"id": 2, "name": {"en": "Boris", "ru": "Борис"}, "card_last4": "2222"},
]


@pytest.fixture(autouse=True)
def environment():
    with patch("bot.handlers.document.Config.LANDING_BUCKET", "bucket"), \
         patch("bot.services.expense.Config.BOT_TIMEZONE", "Asia/Jerusalem"), \
         patch("bot.handlers.document.check_access", new_callable=AsyncMock, return_value=True), \
         patch("db.accounts.list_with_card_digits", new_callable=AsyncMock, return_value=CARDS):
        yield


@pytest.fixture
def upload():
    with patch("bot.handlers.document.upload_file_to_s3") as mock:
        yield mock


def _file_message(file_name: str) -> MagicMock:
    message = MagicMock(spec=Message)
    message.document = MagicMock(file_name=file_name, file_id="file_1")
    message.date = SENT
    message.from_user = MagicMock(spec=User, id=1002)
    message.reply_text = AsyncMock()
    return message


def _context() -> MagicMock:
    context = MagicMock()
    context.bot.get_file = AsyncMock(return_value=AsyncMock())
    return context


async def _send(file_name: str) -> tuple[str, list[tuple[str, str]]]:
    """The bot's answer to a new file: its text and its buttons."""
    update = MagicMock(message=_file_message(file_name))
    update.effective_user.language_code = "en"
    await document_handler(update, _context())
    call = update.message.reply_text.call_args
    return call.args[0], _buttons(call.kwargs.get("reply_markup"))


async def _press(data: str, file_message: MagicMock | None) -> tuple[str, list[tuple[str, str]]]:
    question = MagicMock(spec=Message, reply_to_message=file_message)
    update = MagicMock()
    update.callback_query = MagicMock(data=data, message=question, edit_message_text=AsyncMock())
    update.effective_user.language_code = "en"
    await statement_callback_handler(update, _context())
    call = update.callback_query.edit_message_text.call_args
    return call.args[0], _buttons(call.kwargs.get("reply_markup"))


def _buttons(markup) -> list[tuple[str, str]]:
    return [(b.text, b.callback_data) for row in markup.inline_keyboard for b in row] if markup else []


@pytest.mark.parametrize(
    ("file_name", "key"),
    [
        ("1111_12_2026.xlsx", "source=isracard/1111_2026_12.xlsx"),
        ("1111_12_2026 (1).xlsx", "source=isracard/1111_2026_12.xlsx"),
        ("1111_2026_12.xlsx", "source=isracard/1111_2026_12.xlsx"),
        ("FibiSave_2026_12.xls", "source=leumi/FibiSave_2026_12.xls"),
        ("FibiSave_2025_07-12.xls", "source=leumi/FibiSave_2025_07-12.xls"),
        ("bit_transactions_2026.csv", "source=bit/bit_transactions_2026.csv"),
    ],
)
async def test_a_file_with_a_full_name_is_sent_without_questions(upload: MagicMock, file_name: str, key: str) -> None:
    text, buttons = await _send(file_name)
    assert upload.call_args.args[1:] == ("bucket", key, {"sender-id": "1002"})
    assert Path(key).name in text
    assert buttons == []


async def test_a_leumi_file_asks_for_the_month_and_then_goes_to_s3(upload: MagicMock) -> None:
    text, buttons = await _send("FibiSave0000_06.xls")
    assert text == get_text("statement_ask_month", "en", bank="Leumi")
    # Sent on 1 January in Israel, although it is still December in UTC.
    assert buttons[-1] == ("01.2027", "stmt:leumi:2027_01")
    assert buttons[0] == ("08.2026", "stmt:leumi:2026_08")
    upload.assert_not_called()

    text, buttons = await _press("stmt:leumi:2026_12", _file_message("FibiSave0000_06.xls"))
    assert upload.call_args.args[2] == "source=leumi/FibiSave_2026_12.xls"
    assert upload.call_args.args[3] == {"sender-id": "1002"}  # who sent the file, not who pressed the button
    assert buttons == []


async def test_an_unknown_isracard_file_asks_for_everything(upload: MagicMock) -> None:
    name = "statement.xlsx"
    _, buttons = await _send(name)
    assert buttons == [("Leumi", "stmt:leumi"), ("Isracard", "stmt:isracard"), ("Bit", "stmt:bit")]

    _, buttons = await _press("stmt:isracard", _file_message(name))
    assert buttons[-1] == ("02.2027", "stmt:isracard:2027_02")  # a charge of the next month

    _, buttons = await _press("stmt:isracard:2026_12", _file_message(name))
    assert buttons == [("Anna •1111", "stmt:isracard:2026_12:1"), ("Boris •2222", "stmt:isracard:2026_12:2")]
    upload.assert_not_called()

    await _press("stmt:isracard:2026_12:2", _file_message(name))
    assert upload.call_args.args[2] == "source=isracard/2222_2026_12.xlsx"


async def test_a_bit_file_is_stored_by_year(upload: MagicMock) -> None:
    text, buttons = await _send("bit_export.csv")
    assert text == get_text("statement_ask_year", "en", bank="Bit")
    assert buttons == [("2026", "stmt:bit:2026"), ("2027", "stmt:bit:2027")]
    await _press("stmt:bit:2026", _file_message("bit_export.csv"))
    assert upload.call_args.args[2] == "source=bit/bit_transactions_2026.csv"


async def test_a_deleted_file_is_asked_for_again(upload: MagicMock) -> None:
    text, _ = await _press("stmt:leumi:2026_12", None)
    assert text == get_text("statement_file_gone", "en")
    upload.assert_not_called()


async def test_a_failed_upload_is_reported(upload: MagicMock) -> None:
    upload.side_effect = OSError("offline")
    text, _ = await _send("FibiSave_2026_12.xls")
    assert text == get_text("statement_failed", "en")


async def test_other_files_and_a_missing_bucket_are_refused(upload: MagicMock) -> None:
    assert (await _send("photo.pdf"))[0] == get_text("import_invalid_extension", "en")
    with patch("bot.handlers.document.Config.LANDING_BUCKET", None):
        assert (await _send("FibiSave_2026_12.xls"))[0] == get_text("statement_off", "en")
    upload.assert_not_called()


def test_button_data_fits_into_telegrams_limit() -> None:
    assert len("stmt:isracard:2026_12:2147483647") <= 64


@pytest.mark.parametrize(("source", "period", "card"), [
    ("leumi", "2026_13", None), ("bit", "2026_12", None), ("isracard", "2026_12", None), ("leumi", "../../x", None),
])
def test_a_wrong_answer_never_becomes_a_file_name(source: str, period: str, card: str | None) -> None:
    with pytest.raises(ValueError):
        statements.name_for_period(source, period, ".xls", card)
