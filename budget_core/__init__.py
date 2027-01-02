"""Pure domain layer of the family budget: typed records and statement parsers.

No Telegram, no database and no file I/O live here (tests/core/test_core_boundaries.py
checks it), so it runs both in the bot (names of shops) and in the ingestion Lambda (parsers).
"""
