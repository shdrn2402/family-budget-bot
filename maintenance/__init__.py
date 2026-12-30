"""The care of the bot's data in PostgreSQL: the nightly copy, restoring it, migrations as a deploy step.

Only the bot's own tables are touched. The schema raw is shared: the statement tables in it belong to
ingestion/, so it is never dropped, and the bot's tables in it are always named one by one.
"""
BOT_SCHEMAS: tuple[str, ...] = ("app", "budget")
RAW_SCHEMA = "raw"
VERSION_TABLE = "public.alembic_version"
# The bot's tables outside its own schemas, and the sequence of one of them.
BOT_TABLES: tuple[str, ...] = (VERSION_TABLE, "raw.raw_bot", "raw.raw_bot_actions")
BOT_SEQUENCES: tuple[str, ...] = ("raw.raw_bot_actions_id_seq",)
LEDGER = "budget.transactions"
