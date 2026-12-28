"""Keep what the user typed and what was changed in it later

raw.raw_bot has one row per purchase of a typed message, never updated or deleted by the bot.
raw.raw_bot_actions has the edits made in the bot; the order of id is their order. Neither refers to
the budget tables: the raw layer does not know about the ones built from it. The way back is
transactions.message_id and item_no, which with user_id lead to the raw_bot row. They are empty for
older rows and for statement purchases (#115).

The schema raw also holds the statement tables of ingestion/, so it may exist already and a
downgrade keeps it.

Revision ID: 0009
Revises: 0008
Create Date: 2026-12-28
"""
from collections.abc import Sequence

from alembic import op

revision: str = "0009"
down_revision: str | None = "0008"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("CREATE SCHEMA IF NOT EXISTS raw")
    op.execute(
        """
        CREATE TABLE raw.raw_bot (
            user_id bigint NOT NULL,
            message_id bigint NOT NULL,
            item_no integer NOT NULL,
            raw_text text NOT NULL,
            expense_date date NOT NULL,
            item_name text NOT NULL,
            amount numeric(18, 4) NOT NULL,
            account text NOT NULL,
            account_id integer NOT NULL,
            comment text,
            sent_at timestamp with time zone NOT NULL,
            ingested_at timestamp with time zone NOT NULL DEFAULT now(),
            PRIMARY KEY (user_id, message_id, item_no)
        )
        """
    )
    op.execute(
        """
        CREATE TABLE raw.raw_bot_actions (
            id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            user_id bigint NOT NULL,
            message_id bigint NOT NULL,
            item_no integer NOT NULL,
            action text NOT NULL CONSTRAINT raw_bot_actions_action_check
                CHECK (action IN ('set_category', 'set_category_shop', 'set_amount', 'set_name', 'delete')),
            value text,
            created_at timestamp with time zone NOT NULL DEFAULT now(),
            CONSTRAINT raw_bot_actions_raw_bot_fkey FOREIGN KEY (user_id, message_id, item_no)
                REFERENCES raw.raw_bot (user_id, message_id, item_no)
        )
        """
    )
    op.execute(
        """
        ALTER TABLE budget.transactions
            ADD COLUMN message_id bigint,
            ADD COLUMN item_no integer,
            ADD CONSTRAINT transactions_raw_bot_check CHECK ((message_id IS NULL) = (item_no IS NULL))
        """
    )


def downgrade() -> None:
    op.execute("ALTER TABLE budget.transactions DROP COLUMN message_id, DROP COLUMN item_no")
    op.execute("DROP TABLE raw.raw_bot_actions, raw.raw_bot")
