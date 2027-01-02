"""Remember the purchases without a category that the bot has told about

app.uncategorized_reported has them for each person who gets the message (#157). What is in the list of dbt
now counts as told to every user. A database where dbt has not run has no list, and nothing is filled in.

The key is the one of db/uncategorized.py on the day of this migration: a voucher of the purchase, or what
the row says if it has none.

Revision ID: 0011
Revises: 0010
Create Date: 2027-01-02
"""
from collections.abc import Sequence

from alembic import op

revision: str = "0011"
down_revision: str | None = "0010"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE app.uncategorized_reported (
            user_id bigint NOT NULL,
            key text NOT NULL,
            reported_at timestamp with time zone NOT NULL DEFAULT now(),
            PRIMARY KEY (user_id, key)
        )
        """
    )
    op.execute(
        """
        DO $$
        BEGIN
            IF to_regclass('intermediate.int_uncategorized') IS NOT NULL THEN
                INSERT INTO app.uncategorized_reported (user_id, key)
                SELECT DISTINCT users.id, keys.key
                FROM intermediate.int_uncategorized AS listed
                CROSS JOIN budget.users AS users
                CROSS JOIN LATERAL unnest(
                    coalesce(
                        nullif(array_remove(listed.purchase_vouchers, NULL), '{}'),
                        ARRAY[concat_ws(
                            '|', listed.source, listed.spending_date, trim_scale(listed.amount),
                            coalesce(listed.rule_name, listed.item_name)
                        )]
                    )
                ) AS keys(key);
            END IF;
        END
        $$
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE app.uncategorized_reported")
