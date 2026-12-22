from __future__ import annotations

# Python 3.15+ defers these imports; older versions ignore this allowlist.
__lazy_modules__ = {
	"json",
	"csv",
	"io",
	"math",
	"random",
	"re",
	"sqlite3",
	"time",
	"datetime",
	"urllib.parse",
	"serpapi_client",
	"unwrangle_client",
	"apify_api_client",
	"providers",
	"charting",
	"watchlist_io",
	"scanner",
	"scan_gate",
	"version",
	"check_for_update",
}

import json
import csv
import io
import math
import os
import queue
import random
import re
import secrets
import sqlite3
import tempfile
import threading
import time
import webbrowser
from datetime import date, datetime, timedelta, timezone
from contextlib import ExitStack
from pathlib import Path
from dotenv import load_dotenv
from urllib.parse import urlparse, urlsplit
from flask import Flask, Response, abort, g, has_request_context, redirect, render_template, request, send_file, session, url_for

from version import VERSION_NUMBER
from api_clients.serpapi_client import SerpApiClient
from utils.charting import chart_observations_in_range, format_observed_at_utc, price_chart
import utils.check_for_update as check_for_update
from utils.watchlist_io import (
	merge_watchlist,
	parse_watchlist_csv,
	parse_watchlist_json,
	read_watchlist_database,
	source_for,
	watchlist_export_rows,
)
from utils.database import (
	DATABASE_PATH,
	DEV_DATABASE_PATH,
	admin_exists,
	backup_database,
	connect,
	connect_dev,
	init_db,
	init_dev_db,
)
from utils.config import ConfigError, create_secret_file, load_settings, startup_errors
from utils.dev_responses import replay_dev_response
from utils.migrations import LOCAL_USERNAME, UNUSABLE_PASSWORD_HASH
from utils.product_utils import ensure_success_status, normalize_url, parse_price, product_query
from utils.serving import ensure_tls_files, serve, start_scheduler
from utils.users import ADMIN_ROLES, claim_local_data, create_user, delete_user, get_user, local_user_id, real_user_count
from utils import auth
from utils import alerts as server_alerts
from utils import lists as shared_lists
from utils import schedules
from utils.limits import BudgetExceeded, calls_today, reserve_api_call
from utils.scanner import (
	refresh_product as _refresh_product,
	run_scan as _run_scan,
	scan_products,
	scan_allowed as _scan_allowed,
)
from utils.scan_gate import ScheduledScanBusy, ScheduledScanGate
from utils.providers import (
	API_PROVIDERS,
	ITEM_PROVIDERS,
	apify_ready,
	api_provider,
	fetch_product as _fetch_product,
	provider_ready,
	providers_for_retailer,
	serpapi_ready,
	unwrangle_ready,
)

"""
Runtime entry point into the program. This is a web application with a python backend. Used to keep track of certian items that the user selects.
Made with Flask.

Last Update: 12/9/2026
Written on: 7/27/2026
Written by: AJ Utz
"""

ROOT = Path(__file__).resolve().parent.parent
ENV_FILE = ROOT / ".env"
load_dotenv(ENV_FILE, override=True)
try:
	SETTINGS = load_settings()
except ConfigError as error:
	raise SystemExit(f"Configuration error: {error}")
if not SETTINGS.is_local:
	# Shared servers keep the admin's provider choice on the data volume; API keys come from the environment.
	ENV_FILE = SETTINGS.data_dir / ".env"
	load_dotenv(ENV_FILE, override=True)
DEVELOPER_MODE = SETTINGS.allow_dev_tools
DEV_RESPONSE_KEEP = 1000 #Saved API responses kept in hosted modes
MAX_URLS = max(20, min(int(os.environ.get("PRICE_CHECKER_MAX_URLS", "100")), 100))
CACHE_HOURS = max(1, int(os.environ.get("PRICE_CHECKER_CACHE_HOURS", "24")))
MIN_DELAY_SECONDS = max(1.0, float(os.environ.get("PRICE_CHECKER_MIN_DELAY", "4")))
MAX_SCHEDULED_SCAN_WORKERS = 2
SCHEDULED_SCAN_THREADS_ENV = "PRICE_CHECKER_SCHEDULED_SCAN_THREADS"
SCHEDULED_SCAN_BUSY_MESSAGE = "A scheduled scan is running. Please try again later."
MAX_FULL_CHART_WIDTH = 2400
DEFAULT_CHART_RANGE_DAYS = 30
API_USAGE_CACHE_SECONDS = 300
REGISTER_IP_LIMIT = 10 #Sign-up attempts allowed per address per hour
REGISTER_WINDOW_SECONDS = 3600
app = Flask(__name__, root_path=str(ROOT))
app.secret_key = SETTINGS.secret or secrets.token_hex(32) #Only local mode may fall back to a per-run secret
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
app.config["SESSION_COOKIE_SECURE"] = SETTINGS.secure_cookies
# The __Host- prefix makes browsers refuse the cookie unless it is Secure, host-only and path "/".
app.config["SESSION_COOKIE_NAME"] = "__Host-session" if SETTINGS.secure_cookies else "session"
app.config["CSRF_ENABLED"] = True
app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(days=max(SETTINGS.remember_days, 1))
app.config["MAX_CONTENT_LENGTH"] = 64 * 1024 * 1024 #Cap uploaded database files at 64 MB
server = None
shutdown_lock = threading.Lock()
shutdown_timer = None
update_info = {"available": False, "latest_version": None}
update_info_lock = threading.Lock()
api_usage_lock = threading.Lock()
user_scan_locks: dict[int, threading.Lock] = {}
user_scan_locks_guard = threading.Lock()
list_schedule_locks: dict[int, threading.RLock] = {}
list_schedule_locks_guard = threading.Lock()
scheduled_list_queue: queue.Queue[tuple[sqlite3.Row, str]] = queue.Queue()
scheduled_scan_gate = ScheduledScanGate()
api_usage = {
	"serpapi_remaining": None,
	"serpapi_monthly_limit": None,
	"serpapi_monthly_used": None,
	"unwrangle_remaining": None,
	"unwrangle_starting_credits": None,
}
serpapi_usage_checked_at = 0.0

# Sharing variable for group testing with Live Share
auto_server_shutdown = SETTINGS.auto_shutdown #This variable turns off the automatic server shutdown whenever a user closes a tab
edit_env = SETTINGS.allow_env_editor #This varaible turns off the ability to edit the .env file 


def check_for_update_background() -> None:
	"""Query GitHub for a newer release in a background thread and cache the result for the UI."""
	try:
		available, _local, latest = check_for_update.is_update_available()
	except Exception:
		return
	with update_info_lock:
		update_info["available"] = available
		update_info["latest_version"] = latest


def record_dev_api_responses(url: str, provider: str, responses: list[dict[str, object]], error: str | None = None) -> None:
	"""Record the entire json responce for developers. Scheduled scans have no signed-in admin, so they aren't recorded."""
	if SETTINGS.is_local:
		if not DEVELOPER_MODE:
			return
	elif not (has_request_context() and is_admin()):
		return
	with connect_dev() as connection:
		for response in responses:
			connection.execute(
				"INSERT INTO api_responses (observed_at, url, provider, response_json, error) VALUES (?, ?, ?, ?, ?)",
				(utc_now().isoformat(), url, provider, json.dumps(response), error),
			)
		if error and not responses:
			connection.execute(
				"INSERT INTO api_responses (observed_at, url, provider, response_json, error) VALUES (?, ?, ?, ?, ?)",
				(utc_now().isoformat(), url, provider, None, error),
			)
		if not SETTINGS.is_local: #A server runs for a long time, so keep only the newest responses
			connection.execute("DELETE FROM api_responses WHERE id NOT IN (SELECT id FROM api_responses ORDER BY id DESC LIMIT ?)", (DEV_RESPONSE_KEEP,))


def utc_now() -> datetime:
	"""Time check"""
	return datetime.now(timezone.utc)


def local_calendar_date(timestamp: str):
	"""Time Stamp"""
	return datetime.fromisoformat(timestamp).astimezone().date()


def fetch_product(
	url: str,
	store_id: str | None = None,
	zip_state: str | None = None,
	zipcode: str | None = None,
	provider: str | None = None,
) -> dict[str, object]:
	return _fetch_product(
		url,
		store_id=store_id,
		zip_state=zip_state,
		zipcode=zipcode,
		provider=provider,
		mark_serpapi_usage_stale=mark_serpapi_usage_stale,
		update_unwrangle_usage=update_unwrangle_usage,
		record_dev_api_responses=record_dev_api_responses,
	)


def cache_is_fresh(checked_at: str | None) -> bool:
	#check if the checked_at timestamp exists
	if not checked_at:
		return False
	return datetime.fromisoformat(checked_at) > utc_now() - timedelta(hours=CACHE_HOURS)


def normalize_usage_count(value: object) -> int | float | None:
	"""	If the count is  an int, return as an int. else return the float count"""
	if isinstance(value, bool) or value is None:
		return None
	try:
		#convert to float
		count = float(value)
	except (TypeError, ValueError, OverflowError):
		return None
	#make sure the count is finite and not negative
	if not math.isfinite(count) or count < 0:
		return None
	return int(count) if count.is_integer() else count


def update_unwrangle_usage(responses: list[dict[str, object]]) -> None:
	"""Check Unwrangle's responce for remaining credits, and update the amount remaining based on that number."""
	for payload in reversed(responses):
		if "remaining_credits" not in payload:
			continue
		remaining = normalize_usage_count(payload["remaining_credits"])
		if remaining is not None:
			with api_usage_lock:
				starting_credits = api_usage["unwrangle_starting_credits"]
				#If starting credits are less than the remaining credits, update the starting credits to the remaining amount.
				#This is to keep things accurate. 
				if starting_credits is None or remaining > starting_credits:
					api_usage["unwrangle_starting_credits"] = remaining
				api_usage["unwrangle_remaining"] = remaining
			return


def mark_serpapi_usage_stale() -> None:
	global serpapi_usage_checked_at
	with api_usage_lock:
		serpapi_usage_checked_at = 0.0


def invalidate_api_usage() -> None:
	"""Return the API usage variables to none"""
	global serpapi_usage_checked_at
	with api_usage_lock:
		serpapi_usage_checked_at = 0.0
		api_usage["serpapi_remaining"] = None
		api_usage["serpapi_monthly_limit"] = None
		api_usage["serpapi_monthly_used"] = None
		api_usage["unwrangle_remaining"] = None
		api_usage["unwrangle_starting_credits"] = None


def api_usage_summary() -> dict[str, int | float | None]:
	global serpapi_usage_checked_at
	if serpapi_ready() and not app.testing:
		now = time.monotonic()
		with api_usage_lock:
			should_refresh = now - serpapi_usage_checked_at >= API_USAGE_CACHE_SECONDS
			if should_refresh:
				serpapi_usage_checked_at = now
		if should_refresh:
			try:
				with scheduled_scan_gate.user_operation():
					usage = SerpApiClient().account_usage()
			except ScheduledScanBusy:
				with api_usage_lock:
					if serpapi_usage_checked_at == now:
						serpapi_usage_checked_at = 0.0
			except Exception:
				pass
			else:
				with api_usage_lock:
					api_usage["serpapi_remaining"] = usage["remaining"]
					api_usage["serpapi_monthly_limit"] = usage["monthly_limit"]
					api_usage["serpapi_monthly_used"] = usage["monthly_used"]
	with api_usage_lock:
		usage = dict(api_usage)
	serpapi_limit = usage["serpapi_monthly_limit"]
	serpapi_used = usage["serpapi_monthly_used"]
	if isinstance(serpapi_limit, (int, float)) and serpapi_limit > 0 and isinstance(serpapi_used, (int, float)):
		usage["serpapi_usage_percent"] = min(100.0, max(0.0, serpapi_used / serpapi_limit * 100))
	else:
		usage["serpapi_usage_percent"] = 0.0
	starting_credits = usage["unwrangle_starting_credits"]
	remaining_credits = usage["unwrangle_remaining"]
	if isinstance(starting_credits, (int, float)) and starting_credits > 0 and isinstance(remaining_credits, (int, float)):
		usage["unwrangle_usage_percent"] = min(100.0, max(0.0, (starting_credits - remaining_credits) / starting_credits * 100))
	else:
		usage["unwrangle_usage_percent"] = 0.0
	return usage


def read_env_file_text() -> str:
	if not ENV_FILE.exists():
		if not SETTINGS.is_local:
			return "" #Never write blank API keys over the ones set in the environment
		return "SERPAPI_API_KEY=\nUNWRANGLE_API_KEY=\nAPIFY_API_TOKEN=\n"
	return ENV_FILE.read_text(encoding="utf-8")


def save_env_file_text(content: str) -> None:
	"""Check if .env content is valid, normilize, then save and load the key"""
	if "\x00" in content:
		raise ValueError("Invalid .env content.")
	#fixed `normilized` as it was causing blank lines.
	normalized = content.replace("\r\n", "\n").replace("\r", "\n").rstrip("\n") + "\n"
	ENV_FILE.parent.mkdir(parents=True, exist_ok=True)
	ENV_FILE.write_text(normalized, encoding="utf-8")
	load_dotenv(ENV_FILE, override=True)
	invalidate_api_usage()


def scheduled_scan_multithreading_enabled() -> bool:
	return os.environ.get(SCHEDULED_SCAN_THREADS_ENV, "0").strip().lower() in {"1", "true", "yes", "on"}


def scheduled_scan_worker_count() -> int:
	return MAX_SCHEDULED_SCAN_WORKERS if scheduled_scan_multithreading_enabled() else 1


def set_scheduled_scan_multithreading(enabled: bool) -> None:
	value = "1" if enabled else "0"
	content = update_env_setting(read_env_file_text(), SCHEDULED_SCAN_THREADS_ENV, value)
	save_env_file_text(content)
	os.environ[SCHEDULED_SCAN_THREADS_ENV] = value


def update_env_setting(content: str, key: str, value: str) -> str:
	"""Updates or adds a setting to an environment config file."""
	lines = content.splitlines() #split the content into individual lines
	setting = f"{key}={value}" # Construct the line to be updated or added
	for index, line in enumerate(lines):
		#Check if the line starts with the key followes by a '=' 
		if line.split("=", 1)[0].strip() == key:
			lines[index] = setting #Update values
			return "\n".join(lines) + "\n" #Return content with a newline before and after.
	if not value:
		return content #Retrun original if the value is empty
	#Append the new setting at the end of the content with a new line
	return content.rstrip("\n") + "\n" + setting + "\n"


def api_budget_view(user_id: int) -> dict | None:
	if not SETTINGS.user_daily_api_calls or user_overrides_limits(user_id):
		return None
	with connect() as connection:
		return {"used": calls_today(connection, user_id), "limit": SETTINGS.user_daily_api_calls}


MAX_PRODUCT_METERS = 3 #Fullest lists get a bar; the rest go in a compact table


def quota_view(user_id: int, product_counts: list[dict]) -> dict:
	"""What this user has used of each limit, for the quota panel. A limit of 0 means unlimited and is shown as None."""
	by_usage = sorted(product_counts, key=lambda item: (-item["used"], item["name"].lower()))
	products = [{"name": item["name"], "used": item["used"], "limit": item.get("limit", MAX_URLS)} for item in by_usage]
	quota = {
		"products": products[:MAX_PRODUCT_METERS],
		"products_more": products[MAX_PRODUCT_METERS:],
		"api": api_budget_view(user_id),
		"rechecks": None,
	}
	if SETTINGS.rechecks_per_hour and not user_overrides_limits(user_id):
		with connect() as connection:
			used = auth.attempts_in_window(connection, str(user_id), "recheck", 3600)
		quota["rechecks"] = {"used": min(used, SETTINGS.rechecks_per_hour), "limit": SETTINGS.rechecks_per_hour}
	for item in [*products, quota["api"], quota["rechecks"]]:
		if item:
			item["percent"] = min(100, round(100 * item["used"] / item["limit"])) if item["limit"] else 0
	return quota


def recheck_limited():
	"""Per-user cap on re-check requests per hour. Returns a redirect when the user is over it, else None."""
	limit = SETTINGS.rechecks_per_hour
	if not limit or user_overrides_limits(current_user_id()):
		return None
	identity = str(current_user_id())
	with connect() as connection:
		wait = auth.retry_after_seconds(connection, identity, "recheck", limit, 3600)
		if wait:
			minutes = max(1, -(-wait // 60))
			return redirect(url_for("index", message=f"Too many re-checks. Try again in about {minutes} minute{'s' if minutes != 1 else ''}."))
		auth.record_attempt(connection, identity, "recheck")
	return None


PUBLIC_ENDPOINTS = {"login", "register", "static", "legacy_static", "healthz", "favicon"}


"""Check if the page is closed then stop local server."""
def cancel_pending_shutdown() -> None:
	global shutdown_timer
	with shutdown_lock:
		if shutdown_timer is not None:
			shutdown_timer.cancel()
			shutdown_timer = None

def stop_server() -> None:
	if auto_server_shutdown and server is not None:
		server.shutdown()

def schedule_shutdown() -> None:
	global shutdown_timer
	if auto_server_shutdown == False:
		cancel_pending_shutdown()
		return
	cancel_pending_shutdown()
	with shutdown_lock:
		shutdown_timer = threading.Timer(1.5, stop_server)
		shutdown_timer.daemon = True
		shutdown_timer.start()


def run_scan(user_id: int, *, override: bool | None = None, scheduled: bool = False) -> bool:
	gate = scheduled_scan_gate.scheduled_operation() if scheduled else scheduled_scan_gate.user_operation()
	with gate:
		if override is None:
			override = user_overrides_limits(user_id)
		with connect() as connection:
			list_ids = [row["list_id"] for row in connection.execute("SELECT list_id FROM list_members WHERE user_id = ? ORDER BY list_id", (user_id,))]
		with ExitStack() as stack:
			for list_id in list_ids:
				stack.enter_context(list_scan_lock_for(list_id))
			return _run_scan(
				user_id=user_id,
				connect=connect,
				utc_now=utc_now,
				developer_mode=override,
				cache_is_fresh=cache_is_fresh,
				min_delay_seconds=MIN_DELAY_SECONDS,
				refresh_product=lambda product: refresh_product(product, bypass_limits=override, scheduled=scheduled),
				max_workers=scheduled_scan_worker_count() if scheduled else 1,
			)


def refresh_product(product: sqlite3.Row, *, bypass_limits: bool | None = None, scheduled: bool = False) -> None:
	"""Reserve the credit before fetching so a budget failure does not become a fetch error.
	Calls bypassing budgets are still counted (a limit of 0 means unlimited).
	A scan carries the user who started it; anything else (a re-check) is paid for by the signed-in user."""
	gate = scheduled_scan_gate.scheduled_operation() if scheduled else scheduled_scan_gate.user_operation()
	with gate:
		columns = product.keys()
		if "charge_user_id" in columns:
			payer = product["charge_user_id"]
		elif has_request_context():
			payer = current_user_id()
		else:
			payer = product["user_id"]
		unlimited = user_overrides_limits(payer) if bypass_limits is None else bypass_limits
		with connect() as connection:
			reserve_api_call(
				connection, payer,
				user_limit=0 if unlimited else SETTINGS.user_daily_api_calls,
				global_limit=0 if unlimited else SETTINGS.global_daily_api_calls,
			)
		_refresh_product(
			product,
			connect=connect,
			utc_now=utc_now,
			fetch_product=fetch_product,
		)


def scan_allowed(user_id: int, *, override: bool | None = None) -> bool:
	"""If called, Check if the user is in developer mode and see if they are allowed to scan."""
	return _scan_allowed(
		user_id=user_id,
		connect=connect,
		developer_mode=user_overrides_limits(user_id) if override is None else override,
		local_calendar_date=local_calendar_date,
	)


def scan_lock_for(user_id: int) -> threading.Lock:
	"""One lock per user: a user can't run two scans (and spend API credits twice) at once, but users don't block each other."""
	with user_scan_locks_guard:
		return user_scan_locks.setdefault(user_id, threading.Lock())


def list_scan_lock_for(list_id: int) -> threading.RLock:
	"""Lock the list for a set amount of time."""
	with list_schedule_locks_guard:
		return list_schedule_locks.setdefault(list_id, threading.RLock())


def target_lists(connection: sqlite3.Connection) -> list[sqlite3.Row]:
	"""Lists the current user may add links or imports to: any list for an administrator, none for anyone else."""
	if not can_edit_watchlist():
		return []
	if SETTINGS.is_local:
		return shared_lists.lists_for_user(connection, current_user_id())
	return connection.execute("SELECT id, name FROM lists ORDER BY name COLLATE NOCASE").fetchall()


def resolve_target_list(connection: sqlite3.Connection) -> int:
	"""The list a new link or import goes into: the one posted in the form, or the only one available."""
	choices = target_lists(connection)
	posted = request.form.get("list_id", "").strip()
	if posted:
		if not any(str(choice["id"]) == posted for choice in choices):
			raise ValueError("Choose a valid list.")
		return int(posted)
	if len(choices) == 1:
		return choices[0]["id"]
	raise ValueError("Choose a list." if choices else "There is no list to add to yet. Create one under Lists first.")


def owned_product(connection: sqlite3.Connection, product_id: int) -> sqlite3.Row:
	"""Fetch a product only if it is on one of the current user's lists. Missing and not-yours look identical (404)."""
	product = connection.execute(
		f"SELECT * FROM products WHERE id = ? AND list_id IN ({shared_lists.MEMBER_LISTS_SQL})", (product_id, current_user_id())
	).fetchone()
	if product is None:
		abort(404, description="Product was not found.")
	return product


def open_app_browser(host: str, port: int) -> None:
	"""Open a web browser for a specified host and port"""
	if not SETTINGS.is_local or os.environ.get("PRICE_CHECKER_OPEN_BROWSER", "1").lower() in {"0", "false", "no"}:
		return
	url = app_url(host, port)
	threading.Timer(0.8, webbrowser.open, args=(url,), kwargs={"new": 2}).start()


def app_url(host: str, port: int) -> str:
	"""Set up the application's URL from the env variable"""
	configured_scheme = os.environ.get("PRICE_CHECKER_URL_SCHEME")
	if configured_scheme:
		scheme = configured_scheme.strip().lower()
	else:
		scheme = SETTINGS.scheme
	return f"{scheme}://{host}:{port}"


def enforce_startup_requirements() -> None:
	"""Exit instead of serving LAN or public mode without a persistent secret and an admin account."""
	errors = startup_errors(SETTINGS, admin_exists())
	if errors:
		raise SystemExit(f"Cannot start in {SETTINGS.mode} mode:\n- " + "\n- ".join(errors))


def register_server(running_server) -> None:
	"""Keep the werkzeug server so tab-close shutdown (local mode) can stop it."""
	global server
	server = running_server


from app.security import (
	add_security_headers,
	can_edit_watchlist,
	check_host_header,
	client_ip,
	connection_warnings,
	current_server_alerts,
	current_user,
	current_user_id,
	dev_access,
	end_session,
	favicon,
	healthz,
	host_allowed,
	inject_security_context,
	is_admin,
	legacy_static,
	not_signed_in,
	protect_post_forms,
	rate_limited_response,
	require_accounts,
	require_admin,
	require_login,
	require_watchlist_editor,
	safe_next_url,
	same_origin,
	session_expired,
	signed_in_user,
	start_session,
	user_has_dev_access,
	user_overrides_limits,
)

from app.routes.auth import (
	account,
	change_own_password,
	login,
	logout,
	register,
	set_account_overrides,
)

from app.routes.admin import (
	admin_action,
	admin_add_list_member,
	admin_change_schedule,
	admin_copy_list_products,
	admin_create_invite,
	admin_create_list,
	admin_create_schedule,
	admin_create_user,
	admin_delete_list,
	admin_delete_list_products,
	admin_delete_user,
	admin_lists,
	admin_move_list_products,
	admin_remove_list_member,
	admin_reset_password,
	admin_revoke_invite,
	admin_schedules,
	admin_set_role,
	admin_set_status,
	admin_users,
	list_action,
	render_admin_lists,
	render_admin_users,
	render_schedules,
	selected_list_product_ids,
	transfer_list_products,
	valid_list_editor_id,
)

from app.routes.watchlist import (
	add_store,
	add_url,
	chart_window,
	dev_responses,
	index,
	recheck_selected,
	recheck_url,
	remove_store,
	remove_url,
	replay_dev_response_route,
	scan,
	set_item_provider,
	set_store,
)

from app.routes.transfer import (
	export_watchlist_csv,
	export_watchlist_db,
	export_watchlist_json,
	import_watchlist,
	require_whole_database_access,
)

from app.routes.settings import (
	save_env_file,
	set_api_provider,
	shutdown,
)

from app.cli import (
	cli_alert,
	cli_create_admin,
	cli_reset_password,
	read_new_password,
	run_cli_command,
)

from app.scheduler import (
	dispatch_list_schedules,
	run_list_schedule,
	run_scheduled_scans,
	start_background_tasks,
	start_list_scheduler,
)

init_db()
if DEVELOPER_MODE or not SETTINGS.is_local:
	init_dev_db()


if SETTINGS.trusted_proxies:
	from werkzeug.middleware.proxy_fix import ProxyFix
	app.wsgi_app = ProxyFix(app.wsgi_app, x_for=SETTINGS.trusted_proxies, x_proto=SETTINGS.trusted_proxies, x_host=SETTINGS.trusted_proxies)
