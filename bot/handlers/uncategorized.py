"""/uncategorized: the family's spending without a category, one message that the buttons edit.

Buttons: unc_page:<page>, unc_tx:<key>:<page>, unc_cat:<key>:<category>:<page>, and for the choice
unc_shop or unc_one with the same parts as unc_cat. <key> is the one of db/uncategorized.py.
"""
from html import escape

from psycopg import AsyncConnection
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from bot.handlers.common import check_access
from bot.handlers.keyboards import category_rows, translated
from bot.services.expense import resolve_amount_sign
from bot.texts import get_text
from db import categories, merchant_rules, pool, raw_bot, transactions, uncategorized

PAGE_SIZE = 5
NAME_LENGTH = 30  # a longer name would push the amount out of the button

Screen = tuple[str, InlineKeyboardMarkup | None]


async def uncategorized_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle the /uncategorized command."""
    if not await check_access(update):
        return
    lang = update.effective_user.language_code or 'ru'
    async with pool.connection() as conn:
        text, markup = await _list_screen(conn, lang, 0)
    await update.effective_message.reply_text(text, reply_markup=markup, parse_mode='HTML')


async def uncategorized_callback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle the buttons of the list. The caller has checked the access and answered the query."""
    query = update.callback_query
    lang = update.effective_user.language_code or 'ru'
    action, *parts = query.data.split(":")
    page = int(parts[-1])

    async with pool.connection() as conn:
        if action == "unc_page":
            screen = await _list_screen(conn, lang, page)
        else:
            purchase = await uncategorized.get_open(conn, parts[0]) if await uncategorized.is_ready(conn) else None
            if purchase is None:
                screen = await _list_screen(conn, lang, page, get_text("uncategorized_gone", lang))
            elif action == "unc_tx":
                screen = await _category_screen(conn, lang, purchase, page)
            elif action == "unc_cat":
                screen = await _scope_screen(conn, lang, purchase, int(parts[1]), page)
            else:
                whole_shop = action == "unc_shop"
                await _save(conn, purchase, int(parts[1]), whole_shop)
                saved = get_text("category_saved_shop" if whole_shop else "category_saved_one", lang)
                screen = await _list_screen(conn, lang, page, saved)

    # The block above has committed, so the choice is saved before we say so.
    text, markup = screen
    await query.edit_message_text(text, reply_markup=markup, parse_mode='HTML')


async def _list_screen(conn: AsyncConnection, lang: str, page: int, notice: str | None = None) -> Screen:
    """One page of the list, the last one if there are fewer pages by now."""
    before = f"{notice}\n\n" if notice else ""
    if not await uncategorized.is_ready(conn):
        return before + get_text("uncategorized_not_ready", lang), None
    purchases = await uncategorized.list_open(conn)
    if not purchases:
        return before + get_text("uncategorized_empty", lang), None

    last_page = (len(purchases) - 1) // PAGE_SIZE
    page = min(page, last_page)
    keyboard = [
        [InlineKeyboardButton(_label(purchase), callback_data=f"unc_tx:{purchase['key']}:{page}")]
        for purchase in purchases[page * PAGE_SIZE:(page + 1) * PAGE_SIZE]
    ]
    if last_page > 0:
        navigation = [InlineKeyboardButton(f"{page + 1}/{last_page + 1}", callback_data="ignore")]
        if page > 0:
            navigation.insert(0, InlineKeyboardButton("⬅️", callback_data=f"unc_page:{page - 1}"))
        if page < last_page:
            navigation.append(InlineKeyboardButton("➡️", callback_data=f"unc_page:{page + 1}"))
        keyboard.append(navigation)
    text = get_text("uncategorized_header", lang, count=str(len(purchases)))
    return before + text, InlineKeyboardMarkup(keyboard)


async def _category_screen(conn: AsyncConnection, lang: str, purchase: dict, page: int) -> Screen:
    keyboard = category_rows(
        await categories.list_leaves(conn), lang, lambda category_id: f"unc_cat:{purchase['key']}:{category_id}:{page}"
    )
    keyboard.append([InlineKeyboardButton("⬅️ " + get_text("cancel", lang), callback_data=f"unc_page:{page}")])
    text = get_text("uncategorized_pick_category", lang, purchase=_details(purchase))
    return text, InlineKeyboardMarkup(keyboard)


async def _scope_screen(conn: AsyncConnection, lang: str, purchase: dict, category_id: int, page: int) -> Screen:
    names = {cat['id']: cat['name'] for cat in await categories.list_leaves(conn)}
    target = f"{purchase['key']}:{category_id}:{page}"
    keyboard = []
    # A Bit payment to an unknown recipient has no name for a rule.
    if purchase['rule_name']:
        keyboard.append([InlineKeyboardButton(get_text("category_scope_shop", lang), callback_data=f"unc_shop:{target}")])
    # A bank transfer has nothing that stays the same when its statement is loaded again.
    if purchase['voucher'] or purchase['ledger_id']:
        keyboard.append([InlineKeyboardButton(get_text("category_scope_one", lang), callback_data=f"unc_one:{target}")])
    keyboard.append([
        InlineKeyboardButton("⬅️ " + get_text("cancel", lang), callback_data=f"unc_tx:{purchase['key']}:{page}")
    ])
    text = get_text(
        "uncategorized_pick_scope", lang,
        purchase=_details(purchase), category=escape(translated(names.get(category_id, {}), lang)),
    )
    return text, InlineKeyboardMarkup(keyboard)


async def _save(conn: AsyncConnection, purchase: dict, category_id: int, whole_shop: bool) -> None:
    """dbt finds the choice on its next run. A typed entry is also in the ledger, which changes now."""
    if purchase['ledger_id']:
        tx = await transactions.get(conn, purchase['ledger_id'])
        amount = resolve_amount_sign(tx['amount'], await categories.get_parent_id(conn, category_id))
        change, action = (
            (transactions.set_category, raw_bot.Action.SET_CATEGORY_SHOP) if whole_shop
            else (transactions.set_manual_category, raw_bot.Action.SET_CATEGORY)
        )
        entry = await change(conn, tx['id'], category_id, amount)
        await raw_bot.add_action(conn, entry, action, str(category_id))
    elif not whole_shop:
        await uncategorized.set_purchase_category(conn, purchase['voucher'], category_id)

    if whole_shop:
        await merchant_rules.set_shop_category(conn, purchase['rule_name'], category_id)
        # Rules do not reach the older typed entries in dbt: it takes their category from the ledger.
        await transactions.fill_category_by_name(conn, purchase['rule_name'], category_id)


def _describe(purchase: dict, name: str) -> str:
    # The isolate characters keep a Hebrew name from changing the order of the date and the amount.
    return f"{purchase['spending_date']:%d.%m.%y} · \u2068{name}\u2069 · {purchase['amount']:+.2f} ₪"


def _label(purchase: dict) -> str:
    """For a button, which is plain text."""
    name = purchase['item_name']
    return _describe(purchase, name if len(name) <= NAME_LENGTH else name[:NAME_LENGTH - 1] + "…")


def _details(purchase: dict) -> str:
    """For a message in HTML."""
    return _describe(purchase, f"<b>{escape(purchase['item_name'])}</b>")
