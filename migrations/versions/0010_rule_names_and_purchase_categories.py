"""Rule names in upper case, and a category for one card purchase

app.merchant_rules.pattern is kept in upper case without spaces around it: typed entries, statement lines
and dbt then find the same rule, and one name cannot have two rules that differ only in case (#42).
If two rules become the same, the migration fails and changes nothing: somebody has to choose one.

app.purchase_categories has the categories chosen in the bot for one card purchase. New statements do not
reach budget.transactions, so its manual_category_id cannot keep them. The voucher is the number of the
purchase in the Isracard statement, without leading zeros.

Revision ID: 0010
Revises: 0009
Create Date: 2027-01-02
"""
from collections.abc import Sequence

from alembic import op

revision: str = "0010"
down_revision: str | None = "0009"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        "UPDATE app.merchant_rules SET pattern = upper(btrim(pattern)), updated_at = now() "
        "WHERE pattern <> upper(btrim(pattern))"
    )
    op.execute(
        "ALTER TABLE app.merchant_rules "
        "ADD CONSTRAINT merchant_rules_pattern_upper_check CHECK (pattern = upper(btrim(pattern)))"
    )
    op.execute(
        """
        CREATE TABLE app.purchase_categories (
            voucher text PRIMARY KEY,
            category_id integer NOT NULL REFERENCES budget.categories(id),
            updated_at timestamp with time zone NOT NULL DEFAULT now()
        )
        """
    )


def downgrade() -> None:
    # The names stay in upper case: how they were written before is not kept.
    op.execute("DROP TABLE app.purchase_categories")
    op.execute("ALTER TABLE app.merchant_rules DROP CONSTRAINT merchant_rules_pattern_upper_check")
