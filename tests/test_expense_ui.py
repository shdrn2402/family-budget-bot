# pyrefly: ignore [missing-import]
import pytest
from datetime import date, datetime, timezone
from unittest.mock import AsyncMock, patch, MagicMock
from bot.handlers.expense import expense_message_handler
from bot.services.entry_checks import CheckedMessage, Entry
# pyrefly: ignore [missing-import]
from telegram import InlineKeyboardMarkup

@pytest.mark.asyncio
async def test_expense_handler_sends_inline_keyboard():
    """Test that expense handler sends a combined message with an inline keyboard."""
    
    # Mock update and context
    update = MagicMock()
    update.message = AsyncMock()
    update.message.text = "хлеб нал 50, такси нал 300"
    update.message.date = datetime.now(timezone.utc)
    update.effective_user.id = 123
    update.effective_user.language_code = "ru"
    
    context = MagicMock()
    
    # Mock check_access (allow access)
    with patch("bot.handlers.expense.check_access", new_callable=AsyncMock) as mock_check_access, \
         patch("db.transactions.insert_manual", new_callable=AsyncMock, return_value=99), \
         patch("bot.handlers.expense.check_message", new_callable=AsyncMock) as mock_check:

        mock_check_access.return_value = True

        # The checks return 2 valid entries
        today = date(2026, 6, 10)
        mock_check.return_value = CheckedMessage(2, entries=(
            Entry(1, 'хлеб', 50.0, 1, 'нал', 'cash', None, today),
            Entry(2, 'такси', 300.0, 1, 'нал', 'cash', None, today),
        ))

        # Call the handler
        await expense_message_handler(update, context)
        
        # Assert reply_text was called
        update.message.reply_text.assert_called_once()
        
        # Check arguments passed to reply_text
        call_args = update.message.reply_text.call_args
        text = call_args[0][0]
        kwargs = call_args[1]
        
        # 1. Check if the text contains total sum
        assert "350.00" in text, "Total sum should be in the message"
        
        # 2. Check if reply_markup was provided
        assert 'reply_markup' in kwargs, "Inline keyboard should be attached"
        markup = kwargs['reply_markup']
        assert isinstance(markup, InlineKeyboardMarkup), "Markup must be InlineKeyboardMarkup"
        
        # 3. Check if the button is the 'Edit Records' button
        keyboard = markup.inline_keyboard
        assert len(keyboard) > 0
        assert keyboard[0][0].text == "⚙️ Редактировать записи"
        assert keyboard[0][0].callback_data == "edit_main:99,99"
