from __future__ import annotations

from flask import Response
from flask import abort
from flask import redirect
from flask import request
from flask import send_file
from flask import url_for
from pathlib import Path
import csv
import io
import json
import tempfile

from app import runtime

"""
Controls exports

Last Update: 12/9/2026
Written on: 7/27/2026
Written by: AJ Utz
"""

@runtime.app.get("/export/json")
def export_watchlist_json():
	"""Export the current user's watchlist as a json file"""
	with runtime.connect() as connection:
		products = runtime.watchlist_export_rows(connection, runtime.current_user_id())

	content = json.dumps({"products": products}, indent=2)

	return Response(
		content,
		mimetype="application/json",
		headers={"Content-Disposition": "attachment; filename=price-checker-watchlist.json"},
	)


@runtime.app.get("/export/csv")
def export_watchlist_csv():
	"""Export the current user's watchlist as a csv file"""
	with runtime.connect() as connection:
		products = runtime.watchlist_export_rows(connection, runtime.current_user_id())

	output = io.StringIO(newline="")
	fieldnames = ["id", "product_id", "url", "title", "source", "price", "bulk_price", "bulk_quantity", "currency", "checked_at", "error", "api_provider", "history"]
	writer = csv.DictWriter(output, fieldnames=fieldnames)
	writer.writeheader()

	for product in products:
		row = {field: product[field] for field in fieldnames if field != "history"}
		row["history"] = json.dumps(product["history"], separators=(",", ":"))
		writer.writerow(row)

	return Response(
		output.getvalue(),
		mimetype="text/csv",
		headers={"Content-Disposition": "attachment; filename=price-checker-watchlist.csv"},
	)


@runtime.app.get("/export/db")
def export_watchlist_db():
	"""Export the raw SQLite database file so it can be imported again later, on this machine or another."""
	runtime.require_whole_database_access()
	with runtime.connect() as connection:
		connection.execute("PRAGMA wal_checkpoint(FULL)") #Flush any pending writes into the main file before copying it
	return send_file(runtime.DATABASE_PATH, as_attachment=True, download_name="price-checker-watchlist.sqlite3", mimetype="application/vnd.sqlite3")


@runtime.app.post("/import")
def import_watchlist():
	"""Merge an uploaded SQLite/CSV/JSON watchlist into a list (admins choose which). Nothing is replaced or deleted."""
	runtime.require_watchlist_editor()
	user_id = runtime.current_user_id()
	try:
		with runtime.connect() as connection:
			list_id = runtime.resolve_target_list(connection)
	except ValueError as error:
		return redirect(url_for("index", message=str(error)))
	uploaded = request.files.get("database_file")

	if uploaded is None or not uploaded.filename:
		return redirect(url_for("index", message="Choose a file to import."))

	filename = uploaded.filename.lower()

	try:
		if filename.endswith((".sqlite3", ".sqlite", ".db")):
			with tempfile.TemporaryDirectory(prefix="price-checker-import-") as scratch:
				upload_path = Path(scratch) / "upload.sqlite3"
				uploaded.save(upload_path)
				products = runtime.read_watchlist_database(upload_path)
		elif filename.endswith(".json"):
			products = runtime.parse_watchlist_json(uploaded.read().decode("utf-8-sig"))
		elif filename.endswith(".csv"):
			products = runtime.parse_watchlist_csv(uploaded.read().decode("utf-8-sig"))
		else:
			return redirect(url_for("index", message="Choose a .sqlite3, .sqlite, .db, .csv, or .json file."))
		with runtime.connect() as connection:
			connection.execute("BEGIN IMMEDIATE")
			limit = runtime.shared_lists.product_limit(connection, list_id, runtime.MAX_URLS)
			result = runtime.merge_watchlist(connection, list_id, products, max_products=limit, normalize_url=runtime.normalize_url, user_id=user_id)
	except (ValueError, OSError) as error:
		return redirect(url_for("index", message=f"Could not import: {error}"))

	message = f"Imported {result['added']} new and merged {result['merged']} existing products ({result['observations']} price records added)."
	if result["over_limit"]:
		message += f" {result['over_limit']} skipped because the watchlist limit is {limit}."
	if result["skipped"]:
		message += f" {result['skipped']} skipped because they had no valid URL."
	return redirect(url_for("index", message=message))


def require_whole_database_access() -> None:
	"""The raw database file holds every user's data and password hashes, so it is only offered in local mode,
	where the one implicit user owns it all. Other modes use the per-user JSON/CSV export."""
	runtime.current_user_id()
	if not runtime.SETTINGS.is_local:
		abort(403, description="Whole-database export is disabled when accounts are enabled.")
