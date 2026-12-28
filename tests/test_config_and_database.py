"""Database URL behavior for local development and GitHub Actions."""

from __future__ import annotations

import os
import unittest
from unittest.mock import patch

from predictor.config import get_database_url
from predictor.db import Database


class TestDatabaseConfiguration(unittest.TestCase):
    def test_missing_database_url_uses_local_sqlite_outside_ci(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(get_database_url(), "sqlite:///./predictor_dev.db")

    def test_empty_database_url_uses_local_sqlite_outside_ci(self) -> None:
        with patch.dict(os.environ, {"DATABASE_URL": ""}, clear=True):
            self.assertEqual(get_database_url(), "sqlite:///./predictor_dev.db")

    def test_whitespace_database_url_uses_local_sqlite_outside_ci(self) -> None:
        with patch.dict(os.environ, {"DATABASE_URL": "   \t "}, clear=True):
            self.assertEqual(get_database_url(), "sqlite:///./predictor_dev.db")

    def test_missing_database_url_fails_clearly_in_ci(self) -> None:
        with patch.dict(os.environ, {"GITHUB_ACTIONS": "true", "DATABASE_URL": ""}, clear=True):
            with self.assertRaisesRegex(RuntimeError, "DATABASE_URL is required in GitHub Actions"):
                get_database_url()

    def test_whitespace_database_url_fails_clearly_in_ci(self) -> None:
        with patch.dict(os.environ, {"GITHUB_ACTIONS": "true", "DATABASE_URL": "   "}, clear=True):
            with self.assertRaisesRegex(RuntimeError, "DATABASE_URL is required in GitHub Actions"):
                get_database_url()

    def test_valid_postgres_database_url_is_returned(self) -> None:
        url = "postgresql://user:password@host/dbname?sslmode=require"
        with patch.dict(os.environ, {"DATABASE_URL": f"  {url}  "}, clear=True):
            self.assertEqual(get_database_url(), url)

    def test_explicit_empty_database_url_is_rejected(self) -> None:
        with self.assertRaisesRegex(ValueError, "Database URL must not be empty"):
            Database("")

    def test_whitespace_database_url_is_rejected(self) -> None:
        with self.assertRaisesRegex(ValueError, "Database URL must not be empty"):
            Database("   ")


if __name__ == "__main__":
    unittest.main()
