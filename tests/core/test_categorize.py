"""The names of shops from statement lines (budget_core.categorize, #72), with fake names.

The household's real brand names are private data in the database.
"""
from budget_core.categorize import MerchantName, clean_name

NAMES = [  # tried in this order
    MerchantName("DEMO TRANSIT|RIDE.*DEMO", "DEMO TRANSIT"),
    MerchantName("^DEMO", "DEMO PARKING"),
    MerchantName("^GLOBALPAY", "GLOBALPAY"),
    MerchantName("MEGAMART|מגה מרט", "MEGAMART"),
    MerchantName("^חניון ", "חניון"),
]


# --- Name cleaning (bank-format logic stays in code) ------------------------------------------

def test_digits_punctuation_and_filler_words_are_removed() -> None:
    assert clean_name("SOME BUSINESS 123") == "SOME BUSINESS"
    assert clean_name("TEST-STORE*NAME.") == "TEST STORE NAME"
    assert clean_name("עסקה באילת חנות") == "חנות"
    assert clean_name("תשלום ועד בית") == "ועד בית"


def test_legal_suffixes_are_removed() -> None:
    assert clean_name('משה ודוד בע"מ') == "משה ודוד"
    assert clean_name("חברה בעמ") == "חברה"


def test_leumi_lines_are_named_by_their_prefix() -> None:
    assert clean_name("INTEREST 2026") == "INTEREST"
    assert clean_name("IMMEDIATE TRANSFER 98765") == "IMMEDIATE TRANSFER"


def test_empty_and_one_letter_names_are_dropped() -> None:
    assert clean_name(None) == "" and clean_name("") == "" and clean_name("A") == ""


# --- Name normalization (household data) ------------------------------------------------------

def test_names_are_normalized_by_the_first_matching_pattern() -> None:
    assert clean_name("MEGAMART BRANCH 4940", NAMES) == "MEGAMART"
    assert clean_name("מגה מרט רעננה", NAMES) == "MEGAMART"
    assert clean_name("DEMO TRANSIT 77", NAMES) == "DEMO TRANSIT"  # before the '^DEMO' pattern
    assert clean_name("DEMO GARAGE", NAMES) == "DEMO PARKING"
    assert clean_name("חניון עירוני", NAMES) == "חניון"
    assert clean_name("NOT A BRAND", NAMES) == "NOT A BRAND"


def test_a_normalized_name_keeps_its_legal_suffix_and_skips_suffix_removal() -> None:
    assert clean_name('GLOBALPAY בע"מ', NAMES) == "GLOBALPAY"


def test_a_name_pattern_counts_only_as_separate_words() -> None:
    """#68 fixed: a brand inside another word is not this brand. Every part of "a|b" is a word of its own."""
    assert clean_name("XMEGAMARTX STORE", NAMES) == "XMEGAMARTX STORE"
    assert clean_name("MEGAMARTS", NAMES) == "MEGAMARTS"
    assert clean_name("THE MEGAMART STORE", NAMES) == "MEGAMART"
    assert clean_name("במגה מרט", NAMES) == "במגה מרט"
    assert clean_name("DEMOLITION", NAMES) == "DEMOLITION"


def test_current_behaviour_digits_are_dropped() -> None:
    """#68: every digit is removed on purpose, so the branches of one chain have one name."""
    assert clean_name("7-ELEVEN") == "ELEVEN"
    assert clean_name("123456") == ""
