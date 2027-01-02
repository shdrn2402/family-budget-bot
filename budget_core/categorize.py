"""The name of a shop from the text of a statement line, as the household's rules know it.

The bot saves the rules under this name. dbt cleans the names the same way (dbt/macros/clean_merchant.sql)
and chooses the categories. The brand names come from the database (app.merchant_names) and are passed in,
already in order. Only bank-format knowledge lives here: Leumi transaction prefixes, digits and punctuation,
Isracard filler words and legal suffixes (#72).
"""

import re
from collections.abc import Sequence
from dataclasses import dataclass

# Leumi lines that start with one of these are named by the prefix alone (ATM, cheque, ...).
LEUMI_PREFIXES = (
    "CHQ.WITHD", "BANKAT", "DISC CASPO", "LEUM CASPO",
    "MATRIX ATM'S", "SHIUN", "SNIFOMAT", "ATM CASH DEPOSIT",
    "IMMEDIATE TRANSFER", "ARREAR", "INTEREST ", "INT.M ",
    "CREDIT PLUS ", "LOAN PYMT ",
)
FILLER_WORDS = ("עסקה באילת", "תשלום")  # Isracard text that isn't part of the merchant name
LEGAL_SUFFIXES = ('בע"מ', "בעמ", "בע?מ", "בע")


@dataclass(frozen=True)
class MerchantName:
    pattern: str  # a regular expression, searched as whole words in the cleaned name
    canonical_name: str


def clean_leumi_name(name: str) -> str:
    """A Leumi line starting with a known prefix is named by the prefix; else the stripped name."""
    clean = str(name).strip()
    for prefix in LEUMI_PREFIXES:
        if clean.startswith(prefix):
            return prefix.strip()
    return clean if len(clean) > 1 else ""


def whole_words(pattern: str) -> str:
    """The pattern of a merchant name without matches inside a word. The same is in int_purchase_categories in dbt."""
    return rf"\b(?:{pattern})\b"


def clean_name(name: str | None, names: Sequence[MerchantName] = ()) -> str:
    """The merchant name a statement line is matched on."""
    if name is None or (isinstance(name, float) and name != name) or not name:  # None, NaN or empty
        return ""

    leumi = clean_leumi_name(name)
    if leumi and leumi != str(name).strip():
        return leumi

    # Upper case; no digits, periods, dashes or asterisks; no filler words; single spaces.
    clean = re.sub(r"[\d\.\-\*]+", " ", str(name).upper())
    for word in FILLER_WORDS:
        clean = clean.replace(word, "")
    clean = re.sub(r"\s+", " ", clean).strip()
    if not clean:
        return ""

    # The household's normalization (brand spellings, branches...): the first match wins.
    for merchant in names:
        if re.search(whole_words(merchant.pattern), clean):
            return merchant.canonical_name

    for suffix in LEGAL_SUFFIXES:
        if clean.endswith(" " + suffix):
            clean = clean[:-len(suffix) - 1].strip()
    return clean if len(clean) > 1 else ""
