import asyncio
import logging
from telegram import Update
from telegram.ext import ContextTypes
from bot.handlers.common import check_access
from bot.services.backup import make_backup
from db import pool, updates, users
from bot.texts import get_text

logger = logging.getLogger(__name__)

async def backup_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    Handles the /backup command: the same copy to S3 as the nightly one, now.
    """
    if not await check_access(update):
        return

    lang = update.effective_user.language_code
    async with pool.connection() as conn:
        # Admins only (fail closed).
        user_info = await users.get(conn, update.effective_user.id)
        if not user_info or not user_info.get("is_admin"):
            await update.message.reply_text(get_text("admin_only", lang))
            return
        if not await updates.claim(conn, update.update_id):
            logger.info("Ignored a repeated update")
            return

    result = await asyncio.to_thread(make_backup)
    await update.message.reply_text(get_text(result.value, lang))
