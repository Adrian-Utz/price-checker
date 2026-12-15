import contextlib
import os
import sqlite3
from pathlib import Path

from utils.config import load_env_file, load_settings
from utils.migrations import UNUSABLE_PASSWORD_HASH, migrate

"""
Contains the functions for connections management and schema setup.

Last Update: 11/2/2026
Written on: 10/12/2026
Written by: AJ Utz
"""

# Loaded here too because the application imports this module before it loads .env itself.
load_env_file()
SETTINGS = load_settings()
DATABASE_PATH = SETTINGS.database_path
DEV_DATABASE_PATH = SETTINGS.dev_database_path
BUSY_TIMEOUT_SECONDS = 15

@contextlib.contextmanager
def connect():
	"""
	## Open a SQLite connection
	Allow commits (or roll backs) on exit like a plain sqlite3 Connection would,
	but also close the connection - sqlite3 Connection's own context manager never closes the file,
	which left stale open handles on DATABASE_PATH and blocked database import/replace on Windows.
	"""
	DATABASE_PATH.parent.mkdir(parents=True, exist_ok=True)
	connection = sqlite3.connect(DATABASE_PATH, timeout=BUSY_TIMEOUT_SECONDS)
	connection.row_factory = sqlite3.Row
	connection.execute("PRAGMA foreign_keys = ON")
	connection.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_SECONDS * 1000}") #Wait for another writer instead of failing with "database is locked"
	try:
		#Yield the connection to the caller
		yield connection
		#Commit chagees to the database
		connection.commit()
	except Exception:
		connection.rollback() #In case of exception, rollback
		raise
	finally:
		connection.close()

def init_db() -> None:
	"""
	## Initialize the database by creating necessary tables if they do not exist.
	This function establishes a connection to the database using the connect() function.
	It then executes SQL statements to create two tables:'products' and 'observations'.
	'products' contain info such as: ID, URL, title, source, price, currency, check date, and error status.
	'observations' records the observations of prices, curencies, titles, statuses, errors, observed dates, and references to products.
	"""
	with connect() as connection:
		# WAL lets readers and one writer work at the same time. The mode is stored in the file, so this is a one-time switch.
		connection.execute("PRAGMA journal_mode = WAL")
		migrate(connection, backup_dir=DATABASE_PATH.parent / "backups")


def backup_database(keep: int = 14) -> Path:
	"""Write a consistent copy of the live database (safe while the app is running, WAL included) into backups/.
	Only the newest `keep` scheduled copies are kept; pre-migration copies are left alone."""
	from datetime import datetime, timezone

	backup_dir = DATABASE_PATH.parent / "backups"
	backup_dir.mkdir(parents=True, exist_ok=True)
	target_path = backup_dir / f"price_checker-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}.sqlite3"
	with connect() as source:
		target = sqlite3.connect(target_path)
		try:
			source.backup(target)
		finally:
			target.close()
	for old in sorted(backup_dir.glob("price_checker-*.sqlite3"))[:-keep]:
		old.unlink(missing_ok=True)
	return target_path


def admin_exists() -> bool:
	"""Report whether an enabled admin account that can log in exists (the placeholder local owner can't)."""
	with connect() as connection:
		return connection.execute(
			"SELECT 1 FROM users WHERE role = 'admin' AND disabled = 0 AND password_hash != ? LIMIT 1",
			(UNUSABLE_PASSWORD_HASH,),
		).fetchone() is not None


@contextlib.contextmanager
def connect_dev():
	"""Provides a context manager for connecting to a SQLite database in dev mode"""
	connection = sqlite3.connect(DEV_DATABASE_PATH)
	connection.row_factory = sqlite3.Row
	try:
		#Yield the connection to the caller
		yield connection
		#Commit chagees to the database
		connection.commit()
	except Exception:
		connection.rollback() #In case of exception, rollback
		raise
	finally:
		connection.close()

def init_dev_db() -> None:
	"""Initialize the dev database with a table named api_responses"""
	with connect_dev() as connection:
		#The table will store info about API responces (timestamps, URLs, providers, JSON data)
		connection.execute("""
			CREATE TABLE IF NOT EXISTS api_responses (
				id INTEGER PRIMARY KEY, observed_at TEXT NOT NULL,
				url TEXT NOT NULL, provider TEXT NOT NULL,
				response_json TEXT, error TEXT
			)
		""")

