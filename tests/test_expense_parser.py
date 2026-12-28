from bot.services.expense import resolve_amount_sign

def test_resolve_amount_sign():
    # 1. Income (parent_id=1) -> always positive
    assert resolve_amount_sign(-100, 1) == 100
    assert resolve_amount_sign(100, 1) == 100

    # 2. Transfers (parent_id=2) -> preserve sign
    assert resolve_amount_sign(100, 2) == 100
    assert resolve_amount_sign(-100, 2) == -100

    # 3. Expenses (any other parent_id) -> always negative
    assert resolve_amount_sign(100, 3) == -100
    assert resolve_amount_sign(-100, 3) == -100
    assert resolve_amount_sign(100, None) == -100
