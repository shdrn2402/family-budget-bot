"""What the bot reacts to. Shared by polling (bot/main.py) and the Lambda webhook (bot/webhook.py)."""
import logging

from telegram import Update
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, MessageHandler, filters

from bot.handlers.admin import backup_handler
from bot.handlers.common import start_handler
from bot.handlers.document import document_handler
from bot.handlers.errors import error_handler
from bot.handlers.expense import expense_message_handler
from bot.handlers.history import history_handler
from bot.handlers.inline_menu import inline_menu_handler
from bot.handlers.uncategorized import uncategorized_handler
from bot.handlers.voice import voice_message_handler

# httpx logs every request URL at INFO. Telegram API URLs contain the bot token,
# so keep these loggers at WARNING to keep secrets out of the logs.
for _noisy_logger in ("httpx", "httpcore"):
    logging.getLogger(_noisy_logger).setLevel(logging.WARNING)

# The updates the handlers below can process; Telegram does not send the others.
ALLOWED_UPDATES: list[str] = [Update.MESSAGE, Update.CALLBACK_QUERY]


def register_handlers(application: Application) -> None:
    application.add_handler(CommandHandler("start", start_handler))
    application.add_handler(CommandHandler("history", history_handler))
    application.add_handler(CommandHandler("backup", backup_handler))
    application.add_handler(CommandHandler("uncategorized", uncategorized_handler))
    # Inline keyboard clicks
    application.add_handler(CallbackQueryHandler(inline_menu_handler))
    application.add_handler(MessageHandler(filters.VOICE, voice_message_handler))
    # Statement files
    application.add_handler(MessageHandler(filters.Document.ALL, document_handler))
    # Quick expense entry
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, expense_message_handler))
    application.add_error_handler(error_handler)
