import logging
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes
from bot.services.entry_checks import CheckedMessage, check_message
from bot.services.expense import TypedMessage, get_local_date, resolve_category_from_alias, save_expense_item

from bot.handlers.common import check_access
from db import pool, raw_bot, transactions, updates
from bot.texts import get_text

logger = logging.getLogger(__name__)

def _rejection(checked: CheckedMessage, lang: str | None) -> str:
    """Says what is wrong with each wrong entry. Nothing of the message was saved."""
    lines = [get_text("entries_rejected", lang)]
    for error in checked.errors:
        reason = get_text(error.reason.value, lang, account=error.account)
        key = "entry_rejected" if checked.count > 1 else "single_entry_rejected"
        lines.append(get_text(key, lang, number=str(error.number), original=error.original, reason=reason))
    lines.append(get_text("entries_rejected_resend", lang))
    return "\n".join(lines)


async def expense_message_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    Text message handler: renames/re-prices a transaction (reply to the bot) or saves expenses.
    """
    if not await check_access(update):
        return

    text = update.message.text
    if not text:
        return

    lang = update.effective_user.language_code
    user_id = update.effective_user.id

    # --- RENAME OR REPRICE TRANSACTION INTERCEPT ---
    if update.message.reply_to_message and update.message.reply_to_message.from_user.id == context.bot.id:
        original_text = update.message.reply_to_message.text
        if "напишите новое название" in original_text or "write the new name" in original_text:
            import re
            match = re.search(r"\[ID:\s*(\d+)\]", original_text)
            if match:
                tx_id = int(match.group(1))
                new_name = text.strip().lower()
                
                async with pool.connection() as conn:
                    entry = await transactions.rename(conn, tx_id, new_name)
                    await raw_bot.add_action(conn, entry, raw_bot.Action.SET_NAME, new_name)
                
                success_msg = f"✅ Название изменено на '{new_name}'" if lang == 'ru' else f"✅ Name changed to '{new_name}'"
                await update.message.reply_text(success_msg)
                return
        elif "напишите новую сумму" in original_text or "write the new amount" in original_text:
            import re
            match = re.search(r"\[ID_SUM:\s*(\d+)\]", original_text)
            if match:
                tx_id = int(match.group(1))
                try:
                    new_amount = float(text.strip().replace(',', '.'))
                    db_amount = -abs(new_amount)
                    
                    async with pool.connection() as conn:
                        entry = await transactions.set_amount(conn, tx_id, db_amount)
                        await raw_bot.add_action(conn, entry, raw_bot.Action.SET_AMOUNT, text.strip())
                    
                    success_msg = f"✅ Сумма изменена на '{new_amount}'" if lang == 'ru' else f"✅ Amount changed to '{new_amount}'"
                    await update.message.reply_text(success_msg)
                except ValueError:
                    error_msg = "❌ Пожалуйста, введите корректное число." if lang == 'ru' else "❌ Please enter a valid number."
                    await update.message.reply_text(error_msg)
                return

    # --- EXPENSE PROCESSING ---
    # The message may arrive long after it was sent, so its own time gives the date.
    sent_on = get_local_date(update.message.date)
    async with pool.connection() as conn:
        # In the same transaction as the entries: a repeated update saves nothing, a failed one can come again.
        if not await updates.claim(conn, update.update_id):
            logger.info("Ignored a repeated update")
            return

        checked = await check_message(text, user_id, conn, sent_on)
        if checked.errors:
            await update.message.reply_text(_rejection(checked, lang))
            return
        if not checked.entries:
            return

        message = TypedMessage(user_id, update.message.message_id, text, update.message.date)
        responses = []
        inserted_ids = []
        total_amount = 0.0

        for entry in checked.entries:
            category_id = await resolve_category_from_alias(entry.item_name, conn)
            save_res = await save_expense_item(entry, category_id, message, conn, 'manual_text')
            inserted_ids.append(str(save_res["id"]))

            db_amount = save_res["db_amount"]
            status = save_res["status"]
            comment = entry.comment
            item_name = entry.item_name

            comment_text = f" ({comment})" if comment else ""
            formatted_amount = f"{db_amount:+.2f} ₪"
            
            pending_note = ""
            if status == 'pending':
                pending_note = " (⚠️ Ожидает выписки. Важно: проверьте точность суммы!)" if lang == 'ru' else " (⚠️ Pending bank statement. Verify amount!)"
                
            if category_id:
                responses.append(f"✅ {item_name}: {formatted_amount}{comment_text}{pending_note}")
            else:
                warning_text = " (категория не задана)" if lang == 'ru' else " (category missing)"
                responses.append(f"❓ {item_name}: {formatted_amount}{comment_text}{warning_text}{pending_note}")
            
            total_amount += db_amount

    # The block above has committed, so the entries are saved before we say so.
    reply_text = "\n".join(responses)
    if len(inserted_ids) > 1:
        total_label = "Итого:" if lang == 'ru' else "Total:"
        reply_text += f"\n\n<b>{total_label}</b> {total_amount:+.2f} ₪"

    keyboard = [
        [InlineKeyboardButton(get_text("edit_records_button", lang), callback_data=f"edit_main:{','.join(inserted_ids)}")]
    ]
    await update.message.reply_text(reply_text, reply_markup=InlineKeyboardMarkup(keyboard), parse_mode='HTML')
