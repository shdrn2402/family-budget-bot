"""Keyboards that more than one menu uses."""
from collections.abc import Callable

from telegram import InlineKeyboardButton


def translated(name: dict[str, str], lang: str) -> str:
    return name.get(lang, name.get('ru', name.get('en', 'Unknown')))


def category_rows(leaves: list[dict], lang: str, callback_data: Callable[[int], str]) -> list[list[InlineKeyboardButton]]:
    """The categories by two in a row, under the names of their parents. `callback_data` gets the category id."""
    keyboard = []
    row = []
    current_parent = None

    for cat in leaves:
        parent = translated(cat['parent_name'], lang)
        if parent != current_parent:
            if row:
                keyboard.append(row)
                row = []
            keyboard.append([InlineKeyboardButton(f"--- {parent.upper()} ---", callback_data="ignore")])
            current_parent = parent

        row.append(InlineKeyboardButton(translated(cat['name'], lang), callback_data=callback_data(cat['id'])))
        if len(row) == 2:
            keyboard.append(row)
            row = []
    if row:
        keyboard.append(row)
    return keyboard
