"""The secrets in the AWS Parameter Store. The deploy writes the bot's ones there (.github/scripts/deploy_bot.sh),
terraform/ the connection string of the database.
"""
import os
from functools import lru_cache

import boto3

from bot.config import parse_user_ids

TOKEN_PARAMETER = "telegram-token"
USER_IDS_PARAMETER = "allowed-user-ids"


def read_parameters() -> tuple[str, list[int]]:
    """The Telegram token and the allowed user IDs. The first ID is the admin."""
    prefix = os.environ["BOT_PARAMETERS_PREFIX"]
    names = [f"{prefix}/{TOKEN_PARAMETER}", f"{prefix}/{USER_IDS_PARAMETER}"]
    answer = boto3.client("ssm").get_parameters(Names=names, WithDecryption=True)
    if answer["InvalidParameters"]:
        raise RuntimeError(f"Missing in the Parameter Store: {', '.join(answer['InvalidParameters'])}")
    values = {parameter["Name"]: parameter["Value"] for parameter in answer["Parameters"]}
    return values[names[0]].strip(), parse_user_ids(values[names[1]])


@lru_cache(maxsize=1)
def read_parameter(name: str) -> str:
    """One secret, read once per process. A failed read is not kept, so the next call tries again."""
    answer = boto3.client("ssm").get_parameter(Name=name, WithDecryption=True)
    return answer["Parameter"]["Value"].strip()
