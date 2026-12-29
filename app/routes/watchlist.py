from __future__ import annotations

from contextlib import ExitStack
from datetime import date
from datetime import datetime
from datetime import timedelta
from flask import Response
from flask import abort
from flask import redirect
from flask import render_template
from flask import request
from flask import session
from flask import url_for
import json
import random
import re
import sqlite3
import time

from app import runtime


@runtime.app.route("/", methods=["GET"])
def index():
	"""Run the program in the user's prefered web browser"""
	user_id = runtime.current_user_id()
	#Connect to the database using the connect function
	with runtime.connect() as connection:
		#Execute a SQL query to retrieve the products on this user's lists and order them by their ID
		product_rows = connection.execute(
			f"SELECT p.*, l.name AS list_name FROM products p JOIN lists l ON l.id = p.list_id WHERE p.list_id IN ({runtime.shared_lists.MEMBER_LISTS_SQL}) ORDER BY p.id",
			(user_id,),
		).fetchall()
		store_rows = connection.execute(
			f"SELECT * FROM stores WHERE list_id IN ({runtime.shared_lists.MEMBER_LISTS_SQL}) ORDER BY retailer, name, store_id", (user_id,)
		).fetchall()
		my_lists = runtime.shared_lists.lists_for_user(connection, user_id)
		has_products = bool(product_rows)
		product_counts = {}
		for row in product_rows:
			product_counts[row["list_id"]] = product_counts.get(row["list_id"], 0) + 1
		# "All lists" unless the URL names one of this user's own lists; anything else falls back to all.
		requested = request.args.get("list", "")
		selected_list = int(requested) if requested.isdigit() and any(item["id"] == int(requested) for item in my_lists) else None
		if selected_list is not None:
			product_rows = [row for row in product_rows if row["list_id"] == selected_list]
		add_targets = runtime.target_lists(connection)
		stores_by_list = {}
		for store in store_rows:
			stores_by_list.setdefault(store["list_id"], {}).setdefault(store["retailer"], []).append(dict(store))
		products = [] #Empty list to store product views
		for product in product_rows:
			#Execute a SQL query to retrieve the history of observations for the current product
			history = connection.execute(
				"SELECT price, bulk_price, observed_at FROM observations WHERE product_id = ? AND status = 'success' AND price IS NOT NULL ORDER BY observed_at",
				(product["id"],),
			).fetchall()
			product_view = dict(product)#create a dictionary for the product view and populate it with porduct details
			product_view["chart_total"] = len(history)
			if history:
				product_view["chart_min_date"] = datetime.fromisoformat(history[0]["observed_at"]).date().isoformat()
				product_view["chart_end_date"] = datetime.fromisoformat(history[-1]["observed_at"]).date()
				product_view["chart_start_date"] = max(
					datetime.fromisoformat(history[0]["observed_at"]).date(),
					product_view["chart_end_date"] - timedelta(days=runtime.DEFAULT_CHART_RANGE_DAYS - 1),
				)
				product_view["chart"] = runtime.price_chart(runtime.chart_observations_in_range(
					history, product_view["chart_start_date"], product_view["chart_end_date"],
				))
				product_view["chart_start_date"] = product_view["chart_start_date"].isoformat()
				product_view["chart_end_date"] = product_view["chart_end_date"].isoformat()
			else:
				product_view["chart"] = None

			# Create a list of history rows with formatted observed_at UTC
			product_view["history_rows"] = [
				{"price": float(row["price"]), "observed_at_utc": runtime.format_observed_at_utc(row["observed_at"])}
				for row in reversed(history)
			]
			products.append(product_view)#Append the product view to the porduct list
		#Retrieve this user's latest completed scan
		scan = connection.execute(
			"SELECT completed_at FROM scans WHERE user_id = ? AND status = 'completed' ORDER BY id DESC LIMIT 1", (user_id,)
		).fetchone()
	#extract the last scan's completed date and format it to "YYYY-MM-DD HH:MM"
	last_scan = scan["completed_at"].replace("T", " ")[:16] if scan else None
	with runtime.update_info_lock:
		update_available = runtime.update_info["available"]
		latest_version = runtime.update_info["latest_version"]
	#Render the page.html template with the products, maximum URLs, scan allowed status, last scan, message, CSRF token, API readiness, version number, environment file text, and more.
	return render_template(
		"page.html", 
		products=products, 
		has_products=has_products,
		stores_by_list=stores_by_list, 
		show_lists=len(my_lists) > 1,
		my_lists=my_lists,
		selected_list=selected_list,
		add_targets=add_targets,
		max_urls=runtime.MAX_URLS, 
		can_scan=runtime.scan_allowed(user_id), 
		last_scan=last_scan, 
		message=request.args.get("message"), 
		csrf_token=session["csrf_token"], 
		is_admin=runtime.is_admin(),
		current_username=runtime.current_user()["username"],
		accounts_enabled=not runtime.SETTINGS.is_local,
		override_limits=runtime.user_overrides_limits(user_id),
		quota=runtime.quota_view(user_id, [{"name": item["name"], "used": product_counts.get(item["id"], 0), "limit": item["max_products"] if item["max_products"] is not None else runtime.MAX_URLS} for item in my_lists]),
		serpapi_ready=runtime.serpapi_ready(), 
		unwrangle_ready=runtime.unwrangle_ready(), 
		apify_ready=runtime.apify_ready(),
		api_provider=runtime.api_provider(), 
		provider_is_ready=runtime.provider_ready(runtime.api_provider()), 
		developer_mode=runtime.dev_access(), 
		version_number=runtime.VERSION_NUMBER, 
		env_file_text=runtime.read_env_file_text() if runtime.edit_env else "",
		edit_env=runtime.edit_env,
		update_available=update_available, 
		latest_version=latest_version, 
		releases_url=runtime.check_for_update.get_latest_release_url(),
		api_usage=runtime.api_usage_summary() if runtime.is_admin() else None,
		allow_database_files=runtime.SETTINGS.is_local,
		can_edit_watchlist=runtime.can_edit_watchlist(),
		providers_for_retailer=runtime.providers_for_retailer,
	)


@runtime.app.get("/dev/responses")
def dev_responses():
	"""Returns the page to see recent API responces and the entire JSON dump pulled from them."""
	if not runtime.dev_access():
		abort(404)
	with runtime.connect_dev() as connection:
		rows = connection.execute(
			"SELECT id, observed_at, url, provider, response_json, error FROM api_responses ORDER BY id DESC LIMIT 100"
		).fetchall()
	records = [dict(row) for row in rows]
	selected_id = request.args.get("response_id", type=int)
	selected = next((item for item in records if item["id"] == selected_id), None)
	pretty_response = None
	if selected and selected["response_json"]:
		try:
			pretty_response = json.dumps(json.loads(selected["response_json"]), indent=2, ensure_ascii=False)
		except json.JSONDecodeError:
			pretty_response = selected["response_json"]
	return render_template(
		"dev_responses.html", records=records, selected=selected,
		pretty_response=pretty_response, replay_result=None, csrf_token=session["csrf_token"],
	)


@runtime.app.post("/dev/responses/<int:response_id>/replay")
def replay_dev_response_route(response_id: int):
	"""Replay and show what data is getting pulled from the responce. No API credits are used"""
	if not runtime.dev_access():
		abort(404)
	with runtime.connect_dev() as connection:
		rows = connection.execute(
			"SELECT id, observed_at, url, provider, response_json, error FROM api_responses ORDER BY id DESC LIMIT 100"
		).fetchall()
		record = connection.execute(
			"SELECT id, observed_at, url, provider, response_json, error FROM api_responses WHERE id = ?",
			(response_id,),
		).fetchone()
	if record is None:
		abort(404)
	selected = dict(record)
	payload = None
	try:
		payload = json.loads(selected["response_json"] or "null")
		if not isinstance(payload, dict):
			raise ValueError("Saved response is empty or is not a JSON object.")
		replay_result = runtime.replay_dev_response(selected["provider"], selected["url"], payload)
	except (ValueError, TypeError) as error:
		replay_result = {"error": str(error), "product": None, "fields": {}}
	pretty_response = json.dumps(payload, indent=2, ensure_ascii=False) if isinstance(payload, dict) else selected["response_json"]
	return render_template(
		"dev_responses.html", records=[dict(row) for row in rows], selected=selected,
		pretty_response=pretty_response, replay_result=replay_result, csrf_token=session["csrf_token"],
	)


@runtime.app.get("/chart/<int:product_id>")
def chart_window(product_id: int):
	"""Return a selected time range for an interactive history chart."""
	with runtime.connect() as connection:
		runtime.owned_product(connection, product_id)
		history = connection.execute(
			"SELECT price, bulk_price, observed_at FROM observations WHERE product_id = ? AND status = 'success' AND price IS NOT NULL ORDER BY observed_at",
			(product_id,),
		).fetchall()
	if not history:
		abort(404, description="Price history was not found.")
	if request.args.get("all") == "1":
		chart = runtime.price_chart(history, width=min(runtime.MAX_FULL_CHART_WIDTH, max(360, len(history) * 36)))
		return Response(str(chart), mimetype="image/svg+xml")
	try:
		start_date = date.fromisoformat(request.args["start"])
		end_date = date.fromisoformat(request.args["end"])
	except (KeyError, ValueError):
		abort(400, description="Choose valid chart start and end dates.")
	if start_date > end_date:
		abort(400, description="Chart start date must not be after its end date.")
	chart = runtime.price_chart(runtime.chart_observations_in_range(history, start_date, end_date))
	if chart is None:
		abort(404, description="No price checks fall within that date range.")
	return Response(str(chart), mimetype="image/svg+xml")


@runtime.app.post("/add")
def add_url():
	"""Add a url to the database"""
	runtime.require_watchlist_editor()
	user_id = runtime.current_user_id()
	try:
		normalized = runtime.normalize_url(request.form.get("url", ""))#Normilize the URl
		with runtime.connect() as connection: #Connect to the database
			connection.execute("BEGIN IMMEDIATE")
			list_id = runtime.resolve_target_list(connection)
			limit = runtime.shared_lists.product_limit(connection, list_id, runtime.MAX_URLS)
			#Check if this list's number of products exceeds the max limit
			if connection.execute("SELECT COUNT(*) FROM products WHERE list_id = ?", (list_id,)).fetchone()[0] >= limit:
				raise ValueError(f"The watchlist limit is {limit} URLs.")
			duplicate_exists = connection.execute("SELECT 1 FROM products WHERE list_id = ? AND url = ? LIMIT 1", (list_id, normalized)).fetchone()
			if duplicate_exists and request.form.get("allow_duplicate") != "on":
				return redirect(url_for("index", list=request.args.get("list"), message="That URL is already tracked. Check 'Track another store' to add it again."))
			connection.execute("INSERT INTO products (list_id, user_id, url, source) VALUES (?, ?, ?, ?)", (list_id, user_id, normalized, runtime.source_for(normalized)))
			is_member = connection.execute("SELECT 1 FROM list_members WHERE list_id = ? AND user_id = ?", (list_id, user_id)).fetchone() is not None
		#Set message based on whether a duplicate was explicitly allowed
		message = "URL added as another store." if duplicate_exists else "URL added."
		if not is_member:
			message += " You are not assigned to this list, so it will not appear in your watchlist."
	except ValueError as error:
		message = str(error)
	#Redirect to the index page with the message
	return redirect(url_for("index", list=request.args.get("list"), message=message))


@runtime.app.post("/store/<int:product_id>")
def set_store(product_id: int):
	"""Set the store number so you can search a specific store."""
	store_id = request.form.get("store_id", "").strip()
	with runtime.connect() as connection:
		product = runtime.owned_product(connection, product_id)
		if store_id and not connection.execute(
			"SELECT 1 FROM stores WHERE list_id = ? AND store_id = ? AND retailer = ?", (product["list_id"], store_id, product["source"])
		).fetchone():
			return redirect(url_for("index", message="Choose a saved store for this retailer."))
		connection.execute("UPDATE products SET store_id = ? WHERE id = ?", (store_id or None, product_id))
	return redirect(url_for("index", message="Store selection updated."))


@runtime.app.post("/item-provider/<int:product_id>")
def set_item_provider(product_id: int):
	"""Pin one item to a specific API provider, or clear the pin to follow the global provider."""
	provider = request.form.get("provider", "").strip().lower()
	with runtime.connect() as connection:
		product = runtime.owned_product(connection, product_id)
		if provider and (provider not in runtime.ITEM_PROVIDERS or provider not in runtime.providers_for_retailer(product["source"])):
			return redirect(url_for("index", message=f"That API provider does not support {product['source']}."))
		connection.execute("UPDATE products SET api_provider = ? WHERE id = ?", (provider or None, product_id))
	message = f"This item will always use {provider}." if provider else "This item now follows the global API provider."
	return redirect(url_for("index", message=message))


@runtime.app.post("/stores/add")
def add_store():
	"""Add a store number to the list"""
	retailer = request.form.get("retailer", "").strip()
	store_id = request.form.get("store_id", "").strip()
	name = request.form.get("name", "").strip()
	location = request.form.get("location", "").strip()
	zip_state = request.form.get("zip_state", "").strip().upper()
	zipcode = request.form.get("zipcode", "").strip()
	is_amazon = retailer in {"Amazon", "amazon.com"}
	if retailer not in {"Walmart", "Home Depot", "Lowes", "Ace Hardware", "Amazon", "amazon.com"}:
		return redirect(url_for("index", message="Choose a supported retailer."))
	if is_amazon:
		if not re.fullmatch(r"\d{5}", zipcode):
			return redirect(url_for("index", message="Amazon delivery locations need a 5-digit ZIP code."))
		store_id = zipcode
	if not store_id.isdigit():
		return redirect(url_for("index", message="Store ID must contain digits only."))
	if retailer == "Lowes":
		if not re.fullmatch(r"\d{5}", zipcode):
			return redirect(url_for("index", message="Lowes stores need a 5-digit ZIP code."))
		if not re.fullmatch(r"[A-Z]{2}", zip_state):
			return redirect(url_for("index", message="Lowes stores need a 2-letter state code."))
	name = name or (f"ZIP {zipcode}" if is_amazon else f"Store {store_id}")
	# Show Location pending until the search. 
	location = location or ("Amazon delivery location" if is_amazon else "Location pending")
	# Then once the search is run, check the search responce for the store name.
	with runtime.connect() as connection:
		member_lists = runtime.shared_lists.lists_for_user(connection, runtime.current_user_id())
		posted = request.form.get("list_id", "").strip()
		chosen = [row["id"] for row in member_lists if not posted or str(row["id"]) == posted]
		if len(chosen) != 1:
			return redirect(url_for("index", message="Choose one of your lists for this store."))
		list_id = chosen[0]
		try:
			connection.execute(
				"INSERT INTO stores (list_id, retailer, store_id, name, location, zip_state, zipcode) VALUES (?, ?, ?, ?, ?, ?, ?)",
				(list_id, retailer, store_id, name, location, zip_state or None, zipcode or None),
			)
		except sqlite3.IntegrityError:
			if retailer == "Lowes":
				connection.execute(
					"UPDATE stores SET zip_state = ?, zipcode = ? WHERE list_id = ? AND retailer = ? AND store_id = ?",
					(zip_state, zipcode, list_id, retailer, store_id),
				)
				return redirect(url_for("index", message="Lowes store ZIP code/state updated."))
			return redirect(url_for("index", message="That store is already saved for this retailer."))
	return redirect(url_for("index", message="Store saved."))


@runtime.app.post("/stores/<int:store_record_id>/remove")
def remove_store(store_record_id: int):
	"""Remove a saved store and reset products assigned to it to all stores."""
	with runtime.connect() as connection:
		store = connection.execute(
			f"SELECT list_id, retailer, store_id FROM stores WHERE id = ? AND list_id IN ({runtime.shared_lists.MEMBER_LISTS_SQL})",
			(store_record_id, runtime.current_user_id()),
		).fetchone()
		if store is None:
			abort(404, description="Saved store was not found.")
		connection.execute(
			"UPDATE products SET store_id = NULL WHERE list_id = ? AND source = ? AND store_id = ?",
			(store["list_id"], store["retailer"], store["store_id"]),
		)
		connection.execute("DELETE FROM stores WHERE id = ?", (store_record_id,))
	return redirect(url_for("index", message="Saved store removed; assigned products now use all stores."))


@runtime.app.post("/remove/<int:product_id>")
def remove_url(product_id: int):
	"""Endpoint to remove a product from the database based on product ID"""
	with runtime.connect() as connection:
		runtime.owned_product(connection, product_id)
		runtime.require_watchlist_editor()
		connection.execute("DELETE FROM products WHERE id = ?", (product_id,))
	return redirect(url_for("index", message="URL removed."))


@runtime.app.post("/recheck/<int:product_id>")
def recheck_url(product_id: int):
	"""Re-fetch a single product's price, ignoring the daily scan limit and freshness cache."""
	with runtime.connect() as connection:
		product = runtime.owned_product(connection, product_id)

	if not runtime.dev_access() and not product["error"]:
		return redirect(url_for("index", message="Re-check is only available for items whose last check failed."))

	limited = runtime.recheck_limited()
	if limited:
		return limited
	try:
		with runtime.scheduled_scan_gate.user_operation(), runtime.list_scan_lock_for(product["list_id"]):
			runtime.refresh_product(product)
	except runtime.BudgetExceeded as error:
		return redirect(url_for("index", message=str(error)))
	except runtime.ScheduledScanBusy:
		return redirect(url_for("index", message=runtime.SCHEDULED_SCAN_BUSY_MESSAGE))

	return redirect(url_for("index", message="Re-checked that item."))


@runtime.app.post("/recheck-selected")
def recheck_selected():
	"""Re-fetch only the checked products, ignoring the daily scan limit and freshness cache."""
	user_id = runtime.current_user_id()
	selected_ids = sorted({int(value) for value in request.form.getlist("product_ids") if value.isdigit()})

	if not selected_ids:
		return redirect(url_for("index", message="Select at least one item to re-check."))

	placeholders = ",".join("?" * len(selected_ids))

	limited = runtime.recheck_limited()
	if limited:
		return limited
	lock = runtime.scan_lock_for(user_id)
	try:
		with runtime.scheduled_scan_gate.user_operation():
			if not lock.acquire(blocking=False):
				return redirect(url_for("index", message="A check is already running for your account."))
			try:
				with runtime.connect() as connection:
					products = connection.execute(
						f"SELECT * FROM products WHERE list_id IN ({runtime.shared_lists.MEMBER_LISTS_SQL}) AND id IN ({placeholders}) ORDER BY id", [user_id, *selected_ids]
					).fetchall()

				previous_fetch = 0.0
				checked = 0
				budget_message = None

				with ExitStack() as stack:
					for list_id in sorted({product["list_id"] for product in products}):
						stack.enter_context(runtime.list_scan_lock_for(list_id))
					for product in products:
						#Keep the same pacing as a full scan so a large selection doesn't hammer the APIs
						if previous_fetch:
							time.sleep(max(0, runtime.MIN_DELAY_SECONDS + random.uniform(0, 2) - (time.monotonic() - previous_fetch)))
						previous_fetch = time.monotonic()
						try:
							runtime.refresh_product(product)
						except runtime.BudgetExceeded as error:
							budget_message = str(error)
							break
						checked += 1
			finally:
				lock.release()
	except runtime.ScheduledScanBusy:
		return redirect(url_for("index", message=runtime.SCHEDULED_SCAN_BUSY_MESSAGE))
	message = f"Re-checked {checked} selected item{'s' if checked != 1 else ''}."
	if budget_message:
		message = f"{message} {budget_message}"
	return redirect(url_for("index", message=message))


@runtime.app.post("/scan")
def scan():
	"""Check if a scan is allowed for the user, if so run the scan"""
	user_id = runtime.current_user_id()
	lock = runtime.scan_lock_for(user_id)
	try:
		with runtime.scheduled_scan_gate.user_operation():
			if not lock.acquire(blocking=False):
				return redirect(url_for("index", message="A scan is already running for your account."))
			try:
				override = runtime.user_overrides_limits(user_id)
				if not runtime.scan_allowed(user_id, override=override):
					return redirect(url_for("index", message="Only one completed scan is allowed per day."))
				finished = runtime.run_scan(user_id, override=override)
			finally:
				lock.release()
	except runtime.ScheduledScanBusy:
		return redirect(url_for("index", message=runtime.SCHEDULED_SCAN_BUSY_MESSAGE))

	if finished is False:
		return redirect(url_for("index", message="Scan stopped: the daily API budget ran out. It resets at midnight UTC."))
	return redirect(url_for("index", message="Scan complete."))
