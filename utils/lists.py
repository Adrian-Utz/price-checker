from __future__ import annotations

import sqlite3

"""
Shared watchlists. Products and saved stores belong to a list, and every user assigned to a list sees the same items,
so an edit made by one member (store, provider) is seen by all of them. Only administrators change list membership.

Written by: AJ Utz
Written on: 11/6/2026
Latest Update: 12/15/2026
"""

MAX_LIST_NAME_LENGTH = 60

#Lists a user can see; bind the user id once.
MEMBER_LISTS_SQL = "SELECT list_id FROM list_members WHERE user_id = ?"


def clean_name(name: str) -> str:
	name = " ".join(name.split())
	if not name or len(name) > MAX_LIST_NAME_LENGTH:
		raise ValueError(f"A list name must be 1-{MAX_LIST_NAME_LENGTH} characters.")
	return name


def create_list(connection: sqlite3.Connection, name: str) -> int:
	try:
		return connection.execute("INSERT INTO lists (name) VALUES (?)", (clean_name(name),)).lastrowid
	except sqlite3.IntegrityError:
		raise ValueError("A list with that name already exists.") from None


def delete_list(connection: sqlite3.Connection, list_id: int) -> None:
	"""Refuses a list that still has items, so removing a list can never silently delete price history."""
	if connection.execute("SELECT 1 FROM products WHERE list_id = ? LIMIT 1", (list_id,)).fetchone():
		raise ValueError("Move or remove the items from this list before deleting it.")
	if connection.execute("DELETE FROM lists WHERE id = ?", (list_id,)).rowcount == 0:
		raise ValueError("That list does not exist.")


def product_limit(connection: sqlite3.Connection, list_id: int, default: int) -> int:
	row = connection.execute("SELECT max_products FROM lists WHERE id = ?", (list_id,)).fetchone()
	if row is None:
		raise ValueError("That list does not exist.")
	return row["max_products"] if row["max_products"] is not None else default


def set_product_limit(connection: sqlite3.Connection, list_id: int, value: str) -> None:
	if value == "":
		limit = None
	elif not value.isascii() or not value.isdigit() or len(value) > 19 or not 1 <= int(value) <= 9223372036854775807:
		raise ValueError("Enter a positive whole number for the item limit, or leave it blank to use the default.")
	else:
		limit = int(value)
	if connection.execute("UPDATE lists SET max_products = ? WHERE id = ?", (limit, list_id)).rowcount == 0:
		raise ValueError("That list does not exist.")


def transfer_products(connection: sqlite3.Connection, source_id: int, destination_id: int, product_ids: list[int], *, max_products: int, copy: bool) -> None:
	"""Move or copy products and their histories, preserving their saved stores."""
	connection.execute("BEGIN IMMEDIATE")
	if source_id == destination_id:
		raise ValueError("Choose a different destination list.")
	if not product_ids:
		raise ValueError(f"Select at least one item to {'copy' if copy else 'move'}.")
	if not connection.execute("SELECT 1 FROM lists WHERE id = ?", (source_id,)).fetchone():
		raise ValueError("The source list does not exist.")
	max_products = product_limit(connection, destination_id, max_products)
	placeholders = ",".join("?" for _ in product_ids)
	products = connection.execute(
		f"SELECT id, source, store_id FROM products WHERE list_id = ? AND id IN ({placeholders})",
		[source_id, *product_ids],
	).fetchall()
	if len(products) != len(product_ids):
		raise ValueError("One or more selected items are no longer in the source list.")
	count = connection.execute("SELECT COUNT(*) FROM products WHERE list_id = ?", (destination_id,)).fetchone()[0]
	if count + len(products) > max_products:
		raise ValueError(f"The destination list cannot exceed {max_products} items.")
	for product in products:
		if not product["store_id"]:
			continue
		if connection.execute(
			"SELECT 1 FROM stores WHERE list_id = ? AND retailer = ? AND store_id = ?",
			(destination_id, product["source"], product["store_id"]),
		).fetchone():
			continue
		store = connection.execute(
			"SELECT * FROM stores WHERE list_id = ? AND retailer = ? AND store_id = ?",
			(source_id, product["source"], product["store_id"]),
		).fetchone()
		if store is None:
			raise ValueError(f"Saved store {product['store_id']} is missing from the source list. Add it before {'copying' if copy else 'moving'} the item.")
		connection.execute(
			"""INSERT INTO stores (list_id, retailer, store_id, name, location, zip_state, zipcode)
			   VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(list_id, retailer, store_id) DO NOTHING""",
			(destination_id, store["retailer"], store["store_id"], store["name"], store["location"], store["zip_state"], store["zipcode"]),
		)
	if copy:
		for product in products:
			cursor = connection.execute(
				"""INSERT INTO products (url, title, source, store_id, price, bulk_price, bulk_quantity, currency, checked_at,
					error, retailer_product_id, api_provider, user_id, list_id)
				   SELECT url, title, source, store_id, price, bulk_price, bulk_quantity, currency, checked_at,
					error, retailer_product_id, api_provider, user_id, ?
				   FROM products WHERE id = ? AND list_id = ?""",
				(destination_id, product["id"], source_id),
			)
			connection.execute(
				"""INSERT INTO observations (product_id, price, bulk_price, currency, title, status, error, observed_at)
				   SELECT ?, price, bulk_price, currency, title, status, error, observed_at
				   FROM observations WHERE product_id = ?""",
				(cursor.lastrowid, product["id"]),
			)
	else:
		connection.execute(
			f"UPDATE products SET list_id = ? WHERE list_id = ? AND id IN ({placeholders})",
			[destination_id, source_id, *product_ids],
		)


def add_member(connection: sqlite3.Connection, list_id: int, user_id: int) -> None:
	if not connection.execute("SELECT 1 FROM lists WHERE id = ?", (list_id,)).fetchone():
		raise ValueError("That list does not exist.")
	if not connection.execute("SELECT 1 FROM users WHERE id = ? AND password_hash != '!'", (user_id,)).fetchone():
		raise ValueError("That user does not exist.")
	connection.execute("INSERT OR IGNORE INTO list_members (list_id, user_id) VALUES (?, ?)", (list_id, user_id))


def remove_member(connection: sqlite3.Connection, list_id: int, user_id: int) -> None:
	connection.execute("DELETE FROM list_members WHERE list_id = ? AND user_id = ?", (list_id, user_id))


def all_lists(connection: sqlite3.Connection) -> list[dict]:
	"""Every list with its members and item count, for the administrator's page."""
	lists = []
	for row in connection.execute("SELECT id, name, max_products FROM lists ORDER BY name COLLATE NOCASE"):
		members = connection.execute(
			"SELECT u.id, u.username FROM list_members m JOIN users u ON u.id = m.user_id WHERE m.list_id = ? ORDER BY u.username COLLATE NOCASE",
			(row["id"],),
		).fetchall()
		products = connection.execute(
			"SELECT id, title, url, source, store_id FROM products WHERE list_id = ? ORDER BY COALESCE(NULLIF(title, ''), url) COLLATE NOCASE, id",
			(row["id"],),
		).fetchall()
		lists.append({"id": row["id"], "name": row["name"], "max_products": row["max_products"], "members": [dict(m) for m in members], "product_count": len(products), "products": products})
	return lists


def lists_for_user(connection: sqlite3.Connection, user_id: int) -> list[sqlite3.Row]:
	return connection.execute(
		f"SELECT id, name, max_products FROM lists WHERE id IN ({MEMBER_LISTS_SQL}) ORDER BY name COLLATE NOCASE", (user_id,)
	).fetchall()


def ensure_personal_list(connection: sqlite3.Connection, user_id: int, name: str | None = None) -> int:
	"""The user's first list, creating one named after them when they have none."""
	existing = connection.execute(
		"SELECT list_id FROM list_members WHERE user_id = ? ORDER BY list_id LIMIT 1", (user_id,)
	).fetchone()
	if existing:
		return existing[0]
	base = name or connection.execute("SELECT username FROM users WHERE id = ?", (user_id,)).fetchone()[0]
	candidate, number = base, 1
	while connection.execute("SELECT 1 FROM lists WHERE name = ?", (candidate,)).fetchone():
		number += 1
		candidate = f"{base} ({number})"
	list_id = connection.execute("INSERT INTO lists (name) VALUES (?)", (candidate,)).lastrowid
	connection.execute("INSERT INTO list_members (list_id, user_id) VALUES (?, ?)", (list_id, user_id))
	return list_id
