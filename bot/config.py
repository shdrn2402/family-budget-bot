import os
import re

from dotenv import load_dotenv
from psycopg import ProgrammingError
from psycopg.conninfo import conninfo_to_dict, make_conninfo

# Load environment variables from .env file
load_dotenv()

# The S3 metadata of a statement: the Telegram ID of who sent it. The same name is in ingestion/handler.py.
SENDER_METADATA = "sender-id"


def parse_user_ids(text: str) -> list[int]:
    """Comma-separated Telegram IDs. The first one is the admin."""
    return [int(uid.strip()) for uid in text.split(",") if uid.strip()]


class ConnectionStringError(ValueError):
    """The original message is left out: it may quote a part of the string."""


class Config:
    TELEGRAM_TOKEN: str | None = os.getenv("TELEGRAM_TOKEN")

    # Telegram IDs allowed to use the bot (users not yet in the `users` table are registered on first use).
    ALLOWED_USER_IDS: list[int] = parse_user_ids(os.getenv("ALLOWED_USER_IDS", ""))

    # The name of the Parameter Store parameter with the connection string (Neon). terraform/ sets it for
    # the Lambda functions. When it is set, the settings below are not used.
    NEON_URL_PARAMETER: str | None = os.getenv("NEON_URL_PARAMETER")

    # The whole connection string (Neon). When it is set, the DB_* parts are not used.
    NEON_DATABASE_URL: str | None = os.getenv("NEON_DATABASE_URL")

    # Database connection parameters
    DB_NAME: str | None = os.getenv("DB_NAME")
    DB_USER: str | None = os.getenv("DB_USER")
    DB_PASSWORD: str | None = os.getenv("DB_PASSWORD")
    DB_HOST: str = os.getenv("DB_HOST", "localhost")
    DB_PORT: str = os.getenv("DB_PORT", "5432")

    # Statements sent to the bot go to this bucket.
    LANDING_BUCKET: str | None = os.getenv("AWS_S3_LANDING_BUCKET_NAME")

    # The function that copies the bot's data to S3, for /backup. terraform/ sets it, elsewhere there is none.
    BACKUP_FUNCTION: str | None = os.getenv("BACKUP_FUNCTION_NAME")

    # Timezone Configuration
    BOT_TIMEZONE: str = os.getenv("BOT_TIMEZONE", "UTC")

    @classmethod
    def db_conninfo(cls) -> str:
        """libpq connection string for the bot's database (unset parts are left out)."""
        url = cls.NEON_DATABASE_URL
        if cls.NEON_URL_PARAMETER:
            from bot.parameters import read_parameter  # boto3 is not needed elsewhere

            url = read_parameter(cls.NEON_URL_PARAMETER)
        if url:
            try:
                return make_conninfo(url)
            except ProgrammingError:
                raise ConnectionStringError("The connection string is malformed") from None
        return make_conninfo(
            dbname=cls.DB_NAME, user=cls.DB_USER, password=cls.DB_PASSWORD, host=cls.DB_HOST, port=cls.DB_PORT
        )

    @classmethod
    def direct_db_conninfo(cls) -> str:
        """The same database without Neon's pooler: migrations and pg_dump need one steady session."""
        return without_pooler(cls.db_conninfo())


def without_pooler(conninfo: str) -> str:
    """Neon's pooler is the same host with `-pooler` at the end of its first label."""
    host = conninfo_to_dict(conninfo).get("host")
    if not host:
        return conninfo
    return make_conninfo(conninfo, host=re.sub(r"^([^.]+)-pooler\.", r"\1.", str(host)))
