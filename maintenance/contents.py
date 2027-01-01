"""What the bot's data must add up to. It is counted by the database, kept with a copy and compared after a restore."""
import json
from dataclasses import dataclass
from decimal import Decimal

import psycopg
from psycopg import sql

from maintenance import BOT_SCHEMAS, BOT_TABLES, LEDGER


@dataclass(frozen=True)
class Contents:
    row_counts: dict[str, int]
    ledger_total: Decimal  # the sum of all operations

    def to_metadata(self) -> dict[str, str]:
        """For S3, which keeps up to 2 KB of text with an object."""
        return {"row-counts": json.dumps(self.row_counts), "ledger-total": str(self.ledger_total)}

    @classmethod
    def from_metadata(cls, metadata: dict[str, str]) -> "Contents | None":
        """None for the copies made before there were numbers with them."""
        if "row-counts" not in metadata:
            return None
        return cls(json.loads(metadata["row-counts"]), Decimal(metadata["ledger-total"]))


def read_contents(conn: psycopg.Connection) -> Contents:
    tables = conn.execute(
        "SELECT schemaname, tablename FROM pg_tables WHERE schemaname = ANY(%s) OR schemaname || '.' || tablename = ANY(%s)",
        (list(BOT_SCHEMAS), list(BOT_TABLES)),
    ).fetchall()
    query = sql.SQL("SELECT count(*) FROM {}")
    counts = {
        ".".join(table): conn.execute(query.format(sql.Identifier(*table))).fetchone()[0] for table in sorted(tables)
    }
    total = sql.SQL("SELECT coalesce(sum(amount), 0) FROM {}").format(sql.Identifier(*LEDGER.split(".")))
    return Contents(counts, conn.execute(total).fetchone()[0])
