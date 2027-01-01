"""Runs PostgreSQL's own programs: pg_dump, pg_restore and psql."""
import os
import re
import subprocess
from collections.abc import Sequence
from pathlib import Path

from psycopg.conninfo import conninfo_to_dict, make_conninfo

VERSION = 18  # the server's. An older program refuses the server, or cannot read a newer archive.
DEBIAN_FOLDER = Path(f"/usr/lib/postgresql/{VERSION}/bin")  # there a plain `pg_dump` may be an older one
CONNECT_TIMEOUT_SECONDS = 30  # Neon needs a moment to wake up


class ToolError(RuntimeError):
    """The program is missing or has failed. The message names no connection details."""


def run_tool(name: str, *arguments: str, conninfo: str | None = None) -> str:
    """Returns what the program prints. The password goes through the environment: arguments are visible to others."""
    environment = _environment()
    parts = conninfo_to_dict(conninfo) if conninfo else {}
    if parts:
        environment["PGPASSWORD"] = str(parts.pop("password", ""))
        arguments = (*arguments, "--no-password", f"--dbname={make_conninfo(**parts)}")
    result = _run([find_tool(name), *arguments], environment)
    if result.returncode:
        message = result.stderr.strip()
        for part in ("host", "hostaddr", "user", "dbname"):
            if value := parts.get(part):
                message = message.replace(str(value), f"<{part}>")
        raise ToolError(f"{name} failed: {message}")
    return result.stdout


def find_tool(name: str) -> str:
    """The one in the Lambda package (maintenance/build_lambda.sh), in PG_BIN, or the installed one."""
    packaged = _packaged_folder() / name
    if packaged.exists():
        return str(packaged)
    if folder := os.environ.get("PG_BIN"):
        return str(Path(folder) / name)
    installed = DEBIAN_FOLDER / name
    path = str(installed) if installed.exists() else name
    try:
        version = re.search(r"\(PostgreSQL\) (\d+)", _run([path, "--version"], _environment()).stdout)
    except FileNotFoundError:
        version = None
    if not version or int(version[1]) < VERSION:
        raise ToolError(f"{name} {VERSION} or newer is not installed (package postgresql-client-{VERSION})")
    return path


def _run(command: Sequence[str], environment: dict[str, str]) -> subprocess.CompletedProcess:
    return subprocess.run(command, env=environment, capture_output=True, text=True, encoding="utf-8", errors="replace")


def _environment() -> dict[str, str]:
    """The programs get no AWS keys, and find the libraries they were packaged with."""
    kept = {name: os.environ[name] for name in ("PATH", "HOME") if name in os.environ}
    if (folder := _packaged_folder()).exists():
        kept["LD_LIBRARY_PATH"] = str(folder / "lib")
    return kept


def _packaged_folder() -> Path:
    return Path(__file__).resolve().parent.parent / "pg"
