import random
import sqlite3
import time
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from collections.abc import Callable
from contextlib import AbstractContextManager
from datetime import date, datetime

from utils.limits import BudgetExceeded

ConnectionFactory = Callable[[], AbstractContextManager[sqlite3.Connection]]
ProductRefresh = Callable[[sqlite3.Row], None]

"""
Here are the functions that form the scan workflow.

Last Update: 12/29/2026
Written on: 10/12/2026
Written by: AJ Utz
"""

def run_scan(
	*,
	user_id: int,
	connect: ConnectionFactory,
	utc_now: Callable[[], datetime],
	developer_mode: bool,
	cache_is_fresh: Callable[[str | None], bool],
	min_delay_seconds: float,
	refresh_product: ProductRefresh,
	max_workers: int = 1,
) -> bool:
	"""
	## Runs a full scan of one user's products.
	This function initiates a scan, updates product details based on their latest observations,
	and records observations for each product. It handles retries and ensures that only one URL is fetched
	per second to avoid overwhelming the server.
	Returns False if the scan stopped early because a daily API budget ran out.
	"""
	started = utc_now().isoformat()#Record the start time of the scan

	#insert a new row into the scans table with the start time and status
	with connect() as connection:
		scan_id = connection.execute("INSERT INTO scans (user_id, started_at, status) VALUES (?, ?, ?)", (user_id, started, "running")).lastrowid
		products = connection.execute(
			"SELECT p.*, ? AS charge_user_id FROM products p WHERE p.list_id IN (SELECT list_id FROM list_members WHERE user_id = ?) ORDER BY p.id",
			(user_id, user_id),
		).fetchall() #Every item on the lists this user is assigned to; their API budget pays for the checks
	finished = scan_products(
		products, force=developer_mode, cache_is_fresh=cache_is_fresh,
		min_delay_seconds=min_delay_seconds, refresh_product=refresh_product,
		max_workers=max_workers,
	)
	with connect() as connection:
		connection.execute("UPDATE scans SET completed_at = ?, status = ? WHERE id = ?", (utc_now().isoformat(), "completed" if finished else "stopped", scan_id))
	return finished


def scan_products(
	products: list[sqlite3.Row], *, force: bool, cache_is_fresh: Callable[[str | None], bool],
	min_delay_seconds: float, refresh_product: ProductRefresh, max_workers: int = 1,
) -> bool:
	previous_fetch = 0.0 #initialize a variable to track the time between fetches
	finished = True

	if max_workers > 1:
		return _scan_products_concurrently(
			products, force=force, cache_is_fresh=cache_is_fresh,
			min_delay_seconds=min_delay_seconds, refresh_product=refresh_product,
			max_workers=min(max_workers, 2),
		)

	#Iterate over each product in the list
	for product in products:
		#Forced scans bypass the freshness cache.
		if not force and product["price"] is not None and not product["error"] and cache_is_fresh(product["checked_at"]):
			continue
		#Wait to ensure a minimum delay between fetches to avoid overwhelming the server
		time.sleep(max(0, min_delay_seconds + random.uniform(0, 2) - (time.monotonic() - previous_fetch)))
		previous_fetch = time.monotonic()
		try:
			refresh_product(product)
		except BudgetExceeded:
			finished = False #Stop here; a 'stopped' scan doesn't use up the day's one completed scan
			break
	return finished


def _scan_products_concurrently(
	products: list[sqlite3.Row], *, force: bool, cache_is_fresh: Callable[[str | None], bool],
	min_delay_seconds: float, refresh_product: ProductRefresh, max_workers: int,
) -> bool:
	previous_fetch = 0.0
	finished = True
	pending: set[Future[None]] = set()
	with ThreadPoolExecutor(max_workers=max_workers) as executor:
		for product in products:
			if not force and product["price"] is not None and not product["error"] and cache_is_fresh(product["checked_at"]):
				continue
			time.sleep(max(0, min_delay_seconds + random.uniform(0, 2) - (time.monotonic() - previous_fetch)))
			previous_fetch = time.monotonic()
			while len(pending) >= max_workers:
				completed, pending = wait(pending, return_when=FIRST_COMPLETED)
				for future in completed:
					try:
						future.result()
					except BudgetExceeded:
						finished = False
				if not finished:
					break
			if not finished:
				break
			pending.add(executor.submit(refresh_product, product))
		for future in pending:
			try:
				future.result()
			except BudgetExceeded:
				finished = False
	return finished


def refresh_product(
	product: sqlite3.Row,
	*,
	connect: ConnectionFactory,
	utc_now: Callable[[], datetime],
	fetch_product: Callable[..., dict[str, object]],
) -> None:
	"""Fetch the latest price for a single product row and record the result/observation."""
	observed_at = utc_now().isoformat() #get the observed at timestamp for the current product

	#Try to fetch the product details from the URl
	try:
		zip_state = None
		zipcode = None
		if product["source"] in {"Lowes", "Amazon", "amazon.com"} and product["store_id"]:
			with connect() as connection:
				store = connection.execute(
					"SELECT zip_state, zipcode FROM stores WHERE list_id = ? AND retailer = ? AND store_id = ?",
					(product["list_id"], product["source"], product["store_id"]),
				).fetchone()
			if store:
				zipcode = store["zipcode"]
				if product["source"] == "Lowes":
					zip_state = store["zip_state"]
		result = fetch_product(
			product["url"],
			store_id=product["store_id"],
			zip_state=zip_state,
			zipcode=zipcode,
			provider=product["api_provider"] if "api_provider" in product.keys() else None,
		)
		status, error = "success", None
		if result.get("price") is None and result.get("bulk_price") is None:
			status, error = "error", "The API returned no price."
	except Exception as fetch_error:  # A single URL must not cancel the scan.
		result, status, error = {}, "error", str(fetch_error)

	#Update the product details in the database with the new data and record the observation
	with connect() as connection:
		if product["store_id"] and (result.get("store_name") or result.get("store_location")):
			connection.execute(
				"UPDATE stores SET name = COALESCE(?, name), location = COALESCE(?, location) 				WHERE list_id = ? AND retailer = ? AND store_id = ? AND (name = ? OR location = ?)",
								(result.get("store_name"), result.get("store_location"), product["list_id"], product["source"], product["store_id"], f"Store {product['store_id']}", "Location pending"),
			)
		connection.execute(
			"""UPDATE products SET title = COALESCE(?, title),
			price = COALESCE(?, price, (SELECT price FROM observations
				WHERE product_id = products.id AND status = 'success' AND price IS NOT NULL
				ORDER BY observed_at DESC, id DESC LIMIT 1)),
			bulk_price = CASE WHEN ? = 'error' THEN bulk_price ELSE ? END,
			bulk_quantity = CASE WHEN ? = 'error' THEN bulk_quantity ELSE ? END,
			currency = CASE WHEN ? IS NULL THEN COALESCE(?, currency) ELSE ? END,
			checked_at = ?, error = ?, retailer_product_id = COALESCE(?, retailer_product_id) WHERE id = ?""",
			(result.get("title"), result.get("price"), status, result.get("bulk_price"),
			 status, result.get("bulk_quantity"), result.get("price"), result.get("currency"),
			 result.get("currency"), observed_at, error, result.get("product_id"), product["id"]),
		)
		connection.execute("INSERT INTO observations (product_id, price, bulk_price, currency, title, status, error, observed_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)", (product["id"], result.get("price"), result.get("bulk_price"), result.get("currency"), result.get("title"), status, error, observed_at))


def scan_allowed(
	*,
	user_id: int,
	connect: ConnectionFactory,
	developer_mode: bool,
	local_calendar_date: Callable[[str], date],
) -> bool:
	"""Check if this user is allowed to query the API's to check prices"""
	if developer_mode:
		return True
	#Connect to the database using the connect function
	with connect() as connection:
		#Select this user's latest completed scan
		scan = connection.execute(
			"SELECT completed_at FROM scans WHERE user_id = ? AND status = 'completed' ORDER BY id DESC LIMIT 1", (user_id,)
		).fetchone()
	#Check if there is no scan or if the scan's completed date is not today
	return not scan or local_calendar_date(scan["completed_at"]) != datetime.now().astimezone().date()
