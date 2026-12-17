import tests  # Isolate the database before importing any bot modules.

import importlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from discord import HTTPException

from shared import owner


ROOT = Path(__file__).resolve().parents[1]


class DatabasePathTests(unittest.TestCase):
    def inspect_config(self, path, working_directory, **overrides):
        environment = os.environ.copy()
        environment.update(overrides)
        environment["SERVER_UTILITIES_DB_PATH"] = str(path)
        environment["PYTHONPATH"] = os.pathsep.join(
            filter(None, (str(ROOT), environment.get("PYTHONPATH")))
        )
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                "import config, json; print(json.dumps({"
                "'path': str(config.DATABASE_PATH), "
                "'tables': [row[0] for row in config.db.execute("
                "\"SELECT name FROM sqlite_master WHERE type = 'table'\")]"
                "}))",
            ],
            cwd=working_directory,
            env=environment,
            check=True,
            capture_output=True,
            text=True,
            timeout=15,
        )
        return json.loads(result.stdout)

    def test_relative_database_path_is_independent_of_working_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            temporary_root = Path(directory)
            expected = temporary_root / "new-parent" / "database.db"
            relative_path = os.path.relpath(expected, ROOT)
            info = self.inspect_config(relative_path, temporary_root)

            self.assertEqual(Path(info["path"]), expected.resolve())
            self.assertTrue(expected.is_file())
            self.assertTrue(
                {
                    "verificationLog",
                    "blacklistedServersData",
                    "starboardPosts",
                    "legacyStarboardPosts",
                }.issubset(info["tables"])
            )

    def test_home_database_path_expands_and_creates_parent(self):
        with tempfile.TemporaryDirectory() as directory:
            temporary_root = Path(directory)
            info = self.inspect_config(
                "~/nested/database.db",
                temporary_root,
                HOME=directory,
                USERPROFILE=directory,
            )

            expected = temporary_root / "nested" / "database.db"
            self.assertEqual(Path(info["path"]), expected.resolve())
            self.assertTrue(expected.is_file())


class DatabaseExportTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.source = sqlite3.connect(":memory:")
        self.source.execute("CREATE TABLE sample (value TEXT NOT NULL)")
        self.source.execute("INSERT INTO sample VALUES ('before export')")
        self.source.commit()
        self.addCleanup(self.source.close)
        self.cog = owner.OwnerCog(SimpleNamespace())
        self.context = SimpleNamespace(
            author=SimpleNamespace(send=AsyncMock()),
            send=AsyncMock(),
        )

    async def test_export_is_snapshot_and_temporary_file_is_removed(self):
        attachments = []
        paths = []

        async def receive_backup(*, file):
            attachments.append(file)
            paths.append(Path(file.fp.name))
            self.source.execute("INSERT INTO sample VALUES ('during DM send')")
            self.source.commit()
            exported = sqlite3.connect(paths[0])
            try:
                rows = exported.execute("SELECT value FROM sample").fetchall()
            finally:
                exported.close()
            self.assertEqual(rows, [("before export",)])

        self.context.author.send.side_effect = receive_backup
        with patch.object(owner, "db", self.source):
            await self.cog.senddb.callback(self.cog, self.context)

        self.context.author.send.assert_awaited_once()
        self.context.send.assert_not_awaited()
        self.assertTrue(attachments[0].fp.closed)
        self.assertFalse(paths[0].exists())
        self.assertFalse(paths[0].parent.exists())
        self.assertEqual(
            self.source.execute("SELECT COUNT(*) FROM sample").fetchone()[0], 2
        )

    async def test_closed_dms_still_close_and_remove_backup(self):
        attachments = []
        paths = []

        async def reject_backup(*, file):
            attachments.append(file)
            paths.append(Path(file.fp.name))
            raise HTTPException(
                SimpleNamespace(status=403, reason="Forbidden"),
                "Cannot send messages to this user",
            )

        self.context.author.send.side_effect = reject_backup
        with patch.object(owner, "db", self.source):
            await self.cog.senddb.callback(self.cog, self.context)

        self.assertTrue(attachments[0].fp.closed)
        self.assertFalse(paths[0].parent.exists())
        self.context.send.assert_awaited_once()
        self.assertIn("enable DMs", self.context.send.await_args.args[0])


class RequirementsHelperTests(unittest.TestCase):
    def test_import_does_not_install_packages(self):
        with patch("subprocess.check_call") as install:
            importlib.import_module("requirements")
        install.assert_not_called()


class OfflineStartupTests(unittest.TestCase):
    def test_extensions_and_commands_load_without_discord_requests(self):
        # Extension loading replaces modules in sys.modules. Isolate it from
        # tests that hold references to cog classes and patch those modules.
        script = """
import tests
import asyncio
from unittest.mock import AsyncMock, patch
from discord import Object
from config import vhf
from server_utilities import bot

async def check():
    with patch.object(bot.tree, 'sync', new=AsyncMock(return_value=[])) as sync:
        with patch.object(bot.http, 'request', new=AsyncMock(side_effect=AssertionError('Unexpected Discord request'))):
            async with bot:
                await bot.setup_hook()
                assert set(bot.extensions) == {
                    'jishaku', 'shared.error', 'shared.on_message', 'shared.owner',
                    'shared.stats', 'shared.youtube', 'VHF.on_reaction', 'VHF.verification',
                }
                assert sync.await_count == 2
                assert {command.name for command in bot.tree.get_commands(guild=Object(vhf))} == {
                    'verification', 'Approve Verification', 'Deny Verification',
                    'Force Verification',
                }

asyncio.run(check())
"""
        result = subprocess.run(
            [sys.executable, "-c", script],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
