"""Card purchases over the limit come only from the statement; cash is typed in (bot/services/entry_checks.py)."""
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

from bot.handlers.expense import expense_message_handler


async def _send(text: str, account_type: str) -> tuple[AsyncMock, str]:
    """Returns the mock of the insert and the reply."""
    update = MagicMock()
    update.message.text = text
    update.message.date = datetime.now(timezone.utc)
    update.message.reply_to_message = None
    update.message.reply_text = AsyncMock()
    update.effective_user.id = 123
    update.effective_user.language_code = "en"
    with patch("db.accounts.find_by_alias", new_callable=AsyncMock, return_value=3), \
         patch("db.accounts.find_owned_card", new_callable=AsyncMock, return_value={"id": 1}), \
         patch("db.accounts.get_type", new_callable=AsyncMock, return_value=account_type), \
         patch("db.transactions.insert_manual", new_callable=AsyncMock, return_value=999) as insert, \
         patch("bot.handlers.expense.check_access", return_value=True):
        await expense_message_handler(update, MagicMock())
    update.message.reply_text.assert_called_once()
    return insert, update.message.reply_text.call_args.args[0]


async def test_expense_handler_allows_cash_entry() -> None:
    insert, reply = await _send("coffee cash 200", "cash")
    insert.assert_awaited_once()
    assert "coffee: -200.00 ₪" in reply


async def test_expense_handler_blocks_card_entry() -> None:
    insert, reply = await _send("coffee card 200", "card")
    insert.assert_not_called()
    assert "only from the statement" in reply
