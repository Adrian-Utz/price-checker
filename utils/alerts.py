from __future__ import annotations

import sqlite3

"""
Server-wide alerts. Whoever runs the server posts them from the command line and every page shows them until removed.

Written by: AJ Utz
Written on: 12/4/2026
Latest Update: 12/4/2026
"""

MAX_ALERT_LENGTH = 500


def add_alert(connection: sqlite3.Connection, message: str) -> int:
	"""Add an alert to the sqlite3 list"""
	message = " ".join(message.split())
	if not message or len(message) > MAX_ALERT_LENGTH:
		raise ValueError(f"An alert must be 1-{MAX_ALERT_LENGTH} characters.")
	return connection.execute("INSERT INTO server_alerts (message) VALUES (?)", (message,)).lastrowid


def list_alerts(connection: sqlite3.Connection) -> list[sqlite3.Row]:
	"""Return all lists by ID"""
	return connection.execute("SELECT id, message, created_at FROM server_alerts ORDER BY id").fetchall()


def remove_alert(connection: sqlite3.Connection, alert_id: int) -> bool:
	"""Remove an alert by ID number"""
	return connection.execute("DELETE FROM server_alerts WHERE id = ?", (alert_id,)).rowcount > 0


def clear_alerts(connection: sqlite3.Connection) -> int:
	"""Remove all alerts and reset their ID sequence."""
	count = connection.execute("DELETE FROM server_alerts").rowcount
	connection.execute("DELETE FROM sqlite_sequence WHERE name = ?", ("server_alerts",))
	return count
