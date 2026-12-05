"""Offline tests always use a disposable database, never the bot's database."""

import os
from pathlib import Path
from tempfile import TemporaryDirectory

_database_directory = TemporaryDirectory(prefix="server-utilities-tests-")
os.environ["SERVER_UTILITIES_DB_PATH"] = str(
    Path(_database_directory.name) / "tests.db"
)
