from collections.abc import Callable
from pathlib import Path

import pytest
from sqlalchemy.engine import URL

from bot.db_migrate import BASELINE_REVISION, PartialSchemaError, head_revision, run_migrations, upgrade_to
from tests.integration.conftest import connect
from tests.integration.schema_snapshot import schema_snapshot

PROD_SCHEMA_SQL: str = (
    Path(__file__).resolve().parent.parent / "fixtures" / "db" / "prod_schema_baseline.sql"
).read_text(encoding="utf-8")


def _load_prod_schema(url: URL) -> None:
    with connect(url) as conn:
        conn.execute(PROD_SCHEMA_SQL)
        conn.commit()


def _alembic_version(url: URL) -> str | None:
    with connect(url) as conn:
        row = conn.execute(
            "SELECT version_num FROM public.alembic_version"
        ).fetchone()
    return row[0] if row else None


def test_baseline_revision_matches_production_schema(create_database: Callable[[], URL]) -> None:
    """Revision 0001 on an empty database must equal the production schema exactly."""
    prod_url = create_database()
    _load_prod_schema(prod_url)

    baseline_url = create_database()
    upgrade_to(BASELINE_REVISION, baseline_url)

    with connect(prod_url) as prod, connect(baseline_url) as baseline:
        assert schema_snapshot(baseline) == schema_snapshot(prod)


def test_existing_unversioned_database_is_adopted_as_baseline(
    create_database: Callable[[], URL],
) -> None:
    """
    A pre-Alembic production database is stamped as the baseline (no DDL for 0001),
    then only the newer revisions run. It must end up identical to a fresh database
    at head, with its data kept.
    """
    url = create_database()
    _load_prod_schema(url)
    with connect(url) as conn:
        conn.execute("INSERT INTO budget.users (id, name) VALUES (1, 'existing user')")
        conn.commit()

    run_migrations(url, max_retries=1)

    fresh_url = create_database()
    upgrade_to("head", fresh_url)

    assert _alembic_version(url) == head_revision()
    with connect(url) as adopted, connect(fresh_url) as fresh:
        assert schema_snapshot(adopted) == schema_snapshot(fresh)
        assert adopted.execute("SELECT count(*) FROM budget.users").fetchone()[0] == 1


def test_empty_database_gets_schema_and_seed(create_database: Callable[[], URL]) -> None:
    url = create_database()

    run_migrations(url, max_retries=1)

    assert _alembic_version(url) == head_revision()
    with connect(url) as conn:
        categories = conn.execute("SELECT count(*) FROM budget.categories").fetchone()[0]
        assert categories == 47


def test_bit_import_source_type_is_accepted(create_database: Callable[[], URL]) -> None:
    """Regression: the old schema.sql rejected 'import_bit', which production allows."""
    url = create_database()
    run_migrations(url, max_retries=1)

    with connect(url) as conn:
        conn.execute(
            "INSERT INTO budget.transactions (amount, date, source_type) VALUES (-10, now(), 'import_bit')"
        )
        conn.commit()


def test_running_migrations_twice_is_a_no_op(create_database: Callable[[], URL]) -> None:
    url = create_database()
    run_migrations(url, max_retries=1)
    with connect(url) as conn:
        conn.execute("INSERT INTO budget.users (id, name) VALUES (1, 'u')")
        conn.commit()
        before = schema_snapshot(conn)

    run_migrations(url, max_retries=1)

    with connect(url) as conn:
        assert schema_snapshot(conn) == before
        assert conn.execute("SELECT count(*) FROM budget.users").fetchone()[0] == 1


def test_partial_schema_is_refused_and_left_untouched(create_database: Callable[[], URL]) -> None:
    url = create_database()
    with connect(url) as conn:
        conn.execute("CREATE SCHEMA budget")
        conn.execute("CREATE TABLE budget.users (id bigint PRIMARY KEY)")
        conn.execute("INSERT INTO budget.users VALUES (7)")
        conn.commit()

    with pytest.raises(PartialSchemaError):
        run_migrations(url, max_retries=1)

    with connect(url) as conn:
        assert conn.execute("SELECT id FROM budget.users").fetchall() == [(7,)]


def test_merged_external_id_is_unique_and_its_migration_reverses_cleanly(
    create_database: Callable[[], URL],
) -> None:
    """0003 adds transactions.merged_external_id (#60); downgrading restores 0002 exactly."""
    import psycopg

    from bot.db_migrate import downgrade_to

    before_url = create_database()
    upgrade_to("0002", before_url)

    url = create_database()
    upgrade_to("0003", url)
    with connect(url) as conn:
        conn.execute("INSERT INTO budget.users (id, name) VALUES (1, 'u')")
        insert = (
            "INSERT INTO budget.transactions (user_id, amount, description, date, merged_external_id) "
            "VALUES (1, -1, 'x', now(), %s)"
        )
        conn.execute(insert, (None,))
        conn.execute(insert, (None,))  # many rows without a merge
        conn.execute(insert, ("bit_1",))
        with pytest.raises(psycopg.errors.UniqueViolation):
            conn.execute(insert, ("bit_1",))  # but each line merges into one row only
        conn.rollback()

    downgrade_to("0002", url)
    with connect(url) as downgraded, connect(before_url) as before:
        assert schema_snapshot(downgraded) == schema_snapshot(before)


def test_item_aliases_move_to_app_merchant_rules_and_back(create_database: Callable[[], URL]) -> None:
    """0004 moves the rules into app.merchant_rules, keeping ids (#62); downgrading restores 0003."""
    from bot.db_migrate import downgrade_to

    before_url = create_database()
    upgrade_to("0003", before_url)

    url = create_database()
    upgrade_to("0003", url)
    with connect(url) as conn:
        conn.execute(
            "INSERT INTO budget.categories (id, name) VALUES (19, '{\"en\": \"a\"}'), (26, '{\"en\": \"b\"}')"
        )
        conn.execute(
            "INSERT INTO budget.item_aliases (id, name, category_id) VALUES "
            "(7, 'testcoffee', 19), (9, 'TESTMERCHANT', 26), (12, 'no category', NULL)"
        )
        conn.commit()

    upgrade_to("0004", url)
    with connect(url) as conn:
        rules = conn.execute("SELECT id, pattern, category_id FROM app.merchant_rules ORDER BY id").fetchall()
        assert rules == [(7, "testcoffee", 19), (9, "TESTMERCHANT", 26)]  # a rule without a category is dropped
        assert conn.execute("SELECT to_regclass('budget.item_aliases')").fetchone() == (None,)
        # New rules continue after the copied ids.
        new_id = conn.execute(
            "INSERT INTO app.merchant_rules (pattern, category_id) VALUES ('new', 19) RETURNING id"
        ).fetchone()[0]
        assert new_id > 12
        conn.rollback()

    downgrade_to("0003", url)
    with connect(url) as downgraded, connect(before_url) as before:
        assert schema_snapshot(downgraded) == schema_snapshot(before)
        assert downgraded.execute("SELECT to_regnamespace('app')").fetchone() == (None,)
        assert downgraded.execute("SELECT id, name, category_id FROM budget.item_aliases ORDER BY id").fetchall() == [
            (7, "testcoffee", 19), (9, "TESTMERCHANT", 26)
        ]


def test_household_columns_and_rule_fields_are_added_and_reversed(create_database: Callable[[], URL]) -> None:
    """0005 (#70): account card_last4/role, rule match type/amount limits/priority, merchant_names."""
    import psycopg

    from bot.db_migrate import downgrade_to

    before_url = create_database()
    upgrade_to("0004", before_url)

    url = create_database()
    upgrade_to("0004", url)
    with connect(url) as conn:
        conn.execute("INSERT INTO budget.categories (id, name) VALUES (26, '{\"en\": \"fuel\"}'), (17, '{\"en\": \"s\"}')")
        conn.execute("INSERT INTO app.merchant_rules (pattern, category_id) VALUES ('CAFE', 26)")
        conn.commit()

    upgrade_to("0005", url)
    with connect(url) as conn:
        # Existing rules keep today's matching.
        assert conn.execute(
            "SELECT match_type, min_abs_amount, max_abs_amount, priority FROM app.merchant_rules"
        ).fetchall() == [("legacy", None, None, 100)]
        # One pattern may have several amount bands, but each band only once (NULLs count as equal).
        conn.execute(
            "INSERT INTO app.merchant_rules (pattern, category_id, match_type, min_abs_amount, priority) "
            "VALUES ('YELLOW', 26, 'contains', 100, 10)"
        )
        conn.execute(
            "INSERT INTO app.merchant_rules (pattern, category_id, match_type, max_abs_amount, priority) "
            "VALUES ('YELLOW', 17, 'contains', 100, 10)"
        )
        with pytest.raises(psycopg.errors.UniqueViolation):
            conn.execute("INSERT INTO app.merchant_rules (pattern, category_id) VALUES ('CAFE', 17)")
        conn.rollback()

        for bad in ("UPDATE budget.accounts SET card_last4 = '12a4'",
                    "INSERT INTO app.merchant_rules (pattern, category_id, match_type) VALUES ('X', 26, 'regex')"):
            with pytest.raises(psycopg.errors.CheckViolation):
                conn.execute("INSERT INTO budget.accounts (name, type) VALUES ('{}', 'card')")
                conn.execute(bad)
            conn.rollback()

        conn.execute("INSERT INTO budget.accounts (name, type, role) VALUES ('{}', 'transit', 'transit')")
        with pytest.raises(psycopg.errors.UniqueViolation):
            conn.execute("INSERT INTO budget.accounts (name, type, role) VALUES ('{}', 'transit', 'transit')")
        conn.rollback()

        conn.execute("INSERT INTO app.merchant_names (pattern, canonical_name) VALUES ('^GOOGLE', 'GOOGLE')")
        conn.rollback()

    downgrade_to("0004", url)
    with connect(url) as downgraded, connect(before_url) as before:
        for schema in ("budget", "app"):
            assert schema_snapshot(downgraded, schema) == schema_snapshot(before, schema), schema
        assert downgraded.execute("SELECT pattern FROM app.merchant_rules").fetchall() == [("CAFE",)]


def test_new_subcategories_reach_an_existing_database_and_reverse(create_database: Callable[[], URL]) -> None:
    """0006 gives an existing database the same category tree as the seed gives a new one."""
    from bot.db_migrate import SEED_SQL, downgrade_to

    tree = "SELECT id, name, parent_id FROM budget.categories ORDER BY id"
    fresh_url = create_database()
    run_migrations(fresh_url, max_retries=1)

    url = create_database()
    upgrade_to("0005", url)
    with connect(url) as conn:
        conn.execute(SEED_SQL.read_text(encoding="utf-8"))
        conn.execute("DELETE FROM budget.categories WHERE id > 44")  # the tree before 0006
        conn.execute("SELECT setval('budget.categories_id_seq', 44)")
        conn.execute("INSERT INTO app.merchant_rules (pattern, category_id) VALUES ('PHARMACY', 32)")
        conn.execute("INSERT INTO budget.transactions (amount, date, category_id) VALUES (-10, now(), 32)")
        conn.commit()

    upgrade_to("0006", url)
    with connect(url) as conn, connect(fresh_url) as fresh:
        assert conn.execute(tree).fetchall() == fresh.execute(tree).fetchall()
        assert conn.execute("SELECT nextval('budget.categories_id_seq')").fetchone() == (48,)
        # Existing rows and rules keep their category.
        assert conn.execute("SELECT category_id FROM app.merchant_rules").fetchall() == [(32,)]
        assert conn.execute("SELECT category_id FROM budget.transactions").fetchall() == [(32,)]
        conn.execute("UPDATE app.merchant_rules SET category_id = 46")
        conn.execute("UPDATE budget.transactions SET category_id = 46")
        conn.commit()

    downgrade_to("0005", url)
    with connect(url) as conn:
        assert conn.execute("SELECT max(id) FROM budget.categories").fetchone() == (44,)
        assert conn.execute("SELECT category_id FROM app.merchant_rules").fetchall() == [(32,)]
        assert conn.execute("SELECT category_id FROM budget.transactions").fetchall() == [(32,)]


@pytest.mark.parametrize("schema_exists", [True, False])
def test_raw_bot_tables_leave_the_statement_tables_alone(
    create_database: Callable[[], URL], schema_exists: bool
) -> None:
    """0009 (#115): the schema raw may be there already, with the statement tables, and a downgrade keeps it."""
    import psycopg

    from bot.db_migrate import downgrade_to

    before_url = create_database()
    upgrade_to("0008", before_url)

    url = create_database()
    upgrade_to("0008", url)
    statements = "SELECT ctid::text, xmin::text, * FROM raw.raw_bit"
    with connect(url) as conn:
        conn.execute("INSERT INTO budget.transactions (amount, date) VALUES (-10, now())")
        if schema_exists:
            conn.execute("CREATE SCHEMA raw CREATE TABLE raw_bit (id integer)")
            conn.execute("INSERT INTO raw.raw_bit VALUES (1), (2)")
            conn.commit()
            rows = conn.execute(statements).fetchall()

    upgrade_to("0009", url)
    with connect(url) as conn:
        assert conn.execute("SELECT message_id, item_no FROM budget.transactions").fetchall() == [(None, None)]
        conn.execute("UPDATE budget.transactions SET message_id = 10, item_no = 1")
        conn.execute(
            "INSERT INTO raw.raw_bot (user_id, message_id, item_no, raw_text, expense_date, item_name, amount, account, "
            "account_id, sent_at) VALUES (1, 10, 1, 'x cash 1', now(), 'x', 1, 'cash', 1, now())"
        )
        conn.commit()
        for bad, error in (
            ("UPDATE budget.transactions SET item_no = NULL", psycopg.errors.CheckViolation),
            ("INSERT INTO raw.raw_bot_actions (user_id, message_id, item_no, action) VALUES (1, 10, 1, 'other')",
             psycopg.errors.CheckViolation),
            ("INSERT INTO raw.raw_bot_actions (user_id, message_id, item_no, action) VALUES (1, 10, 2, 'delete')",
             psycopg.errors.ForeignKeyViolation),
            ("INSERT INTO raw.raw_bot SELECT * FROM raw.raw_bot", psycopg.errors.UniqueViolation),
        ):
            with pytest.raises(error):
                conn.execute(bad)
            conn.rollback()

    downgrade_to("0008", url)
    with connect(url) as downgraded, connect(before_url) as before:
        assert schema_snapshot(downgraded) == schema_snapshot(before)
        left = downgraded.execute("SELECT tablename FROM pg_tables WHERE schemaname = 'raw'").fetchall()
        assert left == ([("raw_bit",)] if schema_exists else [])
        assert downgraded.execute("SELECT to_regnamespace('raw') IS NOT NULL").fetchone() == (True,)
        if schema_exists:
            assert downgraded.execute(statements).fetchall() == rows


def test_rule_names_become_upper_case_and_purchase_categories_appear(create_database: Callable[[], URL]) -> None:
    """0010 (#153): one spelling of a rule's name, and a table for the category of one card purchase."""
    import psycopg

    from bot.db_migrate import downgrade_to

    before_url = create_database()
    upgrade_to("0009", before_url)

    url = create_database()
    upgrade_to("0009", url)
    with connect(url) as conn:
        conn.execute("INSERT INTO budget.categories (id, name) VALUES (19, '{\"en\": \"a\"}')")
        conn.execute(
            "INSERT INTO app.merchant_rules (pattern, category_id, updated_at) VALUES "
            "('кофе ', 19, '2026-01-01'), ('CAFE', 19, '2026-01-01')"
        )
        conn.commit()

    upgrade_to("0010", url)
    with connect(url) as conn:
        assert conn.execute(
            "SELECT pattern, updated_at > '2026-06-01' FROM app.merchant_rules ORDER BY id"
        ).fetchall() == [("КОФЕ", True), ("CAFE", False)]
        conn.execute("INSERT INTO app.purchase_categories (voucher, category_id) VALUES ('77', 19)")
        conn.commit()
        for bad, error in (
            ("INSERT INTO app.merchant_rules (pattern, category_id) VALUES ('cafe', 19)", psycopg.errors.CheckViolation),
            ("INSERT INTO app.merchant_rules (pattern, category_id) VALUES (' TEA', 19)", psycopg.errors.CheckViolation),
            ("INSERT INTO app.purchase_categories (voucher, category_id) VALUES ('77', 19)",
             psycopg.errors.UniqueViolation),
            ("INSERT INTO app.purchase_categories (voucher, category_id) VALUES ('78', 999)",
             psycopg.errors.ForeignKeyViolation),
        ):
            with pytest.raises(error):
                conn.execute(bad)
            conn.rollback()

    downgrade_to("0009", url)
    with connect(url) as downgraded, connect(before_url) as before:
        for schema in ("budget", "app"):
            assert schema_snapshot(downgraded, schema) == schema_snapshot(before, schema), schema


def test_two_rules_that_become_the_same_stop_the_migration(create_database: Callable[[], URL]) -> None:
    import sqlalchemy.exc

    url = create_database()
    upgrade_to("0009", url)
    with connect(url) as conn:
        conn.execute("INSERT INTO budget.categories (id, name) VALUES (19, '{\"en\": \"a\"}')")
        conn.execute("INSERT INTO app.merchant_rules (pattern, category_id) VALUES ('cafe', 19), ('CAFE', 19)")
        conn.commit()

    with pytest.raises(sqlalchemy.exc.IntegrityError):
        upgrade_to("0010", url)

    assert _alembic_version(url) == "0009"
    with connect(url) as conn:
        assert conn.execute("SELECT pattern FROM app.merchant_rules ORDER BY id").fetchall() == [("cafe",), ("CAFE",)]
