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
Main entry point into the program. This is a web application with a python backend. Used to keep track of certian items that the user selects.
Made with Flask.

Last Update: 12/4/2026
Written on: 7/27/2026
Written by: AJ Utz
"""

ROOT = Path(__file__).resolve().parent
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
MAX_URLS = max(20, min(int(os.environ.get("PRICE_CHECKER_MAX_URLS", "100")), 100)) #Change this variable if you want to track more items.
CACHE_HOURS = max(1, int(os.environ.get("PRICE_CHECKER_CACHE_HOURS", "24")))
MIN_DELAY_SECONDS = max(1.0, float(os.environ.get("PRICE_CHECKER_MIN_DELAY", "4")))
MAX_FULL_CHART_WIDTH = 2400
DEFAULT_CHART_RANGE_DAYS = 30
API_USAGE_CACHE_SECONDS = 300
REGISTER_IP_LIMIT = 10 #Sign-up attempts allowed per address per hour
REGISTER_WINDOW_SECONDS = 3600
app = Flask(__name__)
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


def user_has_dev_access(user_id: int) -> bool:
	"""Developer tools: the PRICE_CHECKER_DEVELOPER_MODE flag in local mode, every administrator in LAN and public mode."""
	if SETTINGS.is_local:
		return DEVELOPER_MODE
	with connect() as connection:
		row = connection.execute("SELECT role FROM users WHERE id = ? AND disabled = 0", (user_id,)).fetchone()
	return row is not None and row["role"] in ADMIN_ROLES


def user_overrides_limits(user_id: int) -> bool:
	if SETTINGS.is_local:
		return DEVELOPER_MODE
	with connect() as connection:
		row = connection.execute("SELECT role, override_limits FROM users WHERE id = ? AND disabled = 0", (user_id,)).fetchone()
	return row is not None and row["role"] in ADMIN_ROLES and bool(row["override_limits"])


def dev_access() -> bool:
	"""Same as user_has_dev_access, for the signed-in user of the current request."""
	return DEVELOPER_MODE if SETTINGS.is_local else is_admin()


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
				usage = SerpApiClient().account_usage()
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


def host_allowed(host: str) -> bool:
	"""Match the Host header (port stripped) against PRICE_CHECKER_ALLOWED_HOSTS entries: exact names or '*.domain'."""
	name = host.lower()
	name = name[: name.rindex("]") + 1] if name.startswith("[") and "]" in name else name.split(":", 1)[0]
	for allowed in SETTINGS.allowed_hosts:
		allowed = allowed[: allowed.rindex("]") + 1] if allowed.startswith("[") and "]" in allowed else allowed.split(":", 1)[0]
		if name == allowed or (allowed.startswith("*.") and name.endswith(allowed[1:]) and len(name) > len(allowed) - 1):
			return True
	return False


@app.before_request
def check_host_header() -> None:
	"""Reject unexpected Host headers (DNS rebinding, host-header poisoning). LAN mode checks only when hosts are configured."""
	if SETTINGS.allowed_hosts and request.endpoint != "healthz" and not host_allowed(request.host):
		abort(400, description="Unexpected host name.")
	g.csp_nonce = secrets.token_urlsafe(16)


@app.context_processor
def inject_security_context() -> dict:
	"""
	This context processor injects various security related variables into the templates.
	It returns a dictionary containing the following keys:
	- csp_nonce: A nonces for Content Security Policy (CSP) headers, set only if it exitsts in the g object.
	- auto_shutdown: A Boolean indicating if auto-shutdown is enabled and the server is local.
	- mode_label: A dictionary mapping mode values to their labels, using the global SETTINGS object.
	- connection_warnings: A list of connection warnings collected by the connection_warnings() function.
	- server_alerts: A string set by the admin to allert anyone on the page. Called through the CL command.
	"""
	return {
		"csp_nonce": g.get("csp_nonce", ""),
		"auto_shutdown": SETTINGS.is_local and auto_server_shutdown,
		"mode_label": {"lan": "LAN mode", "public": "Public mode"}.get(SETTINGS.mode),
		"connection_warnings": connection_warnings(),
		"server_alerts": current_server_alerts(),
	}


def current_server_alerts() -> list[dict]:
	"""A list containing a server alert set by the admin."""
	with connect() as connection:
		return [dict(row) for row in server_alerts.list_alerts(connection)]


@app.after_request
def add_security_headers(response):
	nonce = g.get("csp_nonce", "")
	response.headers["Content-Security-Policy"] = (
		f"default-src 'self'; script-src 'self' 'nonce-{nonce}'; style-src 'self' 'unsafe-inline'; "
		"img-src 'self' data:; connect-src 'self'; object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
	)
	response.headers["X-Content-Type-Options"] = "nosniff"
	response.headers["X-Frame-Options"] = "DENY"
	response.headers["Referrer-Policy"] = "same-origin" #Invite tokens travel in URLs
	response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=(), payment=()"
	if SETTINGS.secure_cookies and request.is_secure:
		response.headers["Strict-Transport-Security"] = "max-age=31536000"
	if not SETTINGS.is_local and request.endpoint != "static":
		response.headers["Cache-Control"] = "no-store"
	return response


def api_budget_view(user_id: int) -> dict | None:
	if not SETTINGS.user_daily_api_calls or user_overrides_limits(user_id):
		return None
	with connect() as connection:
		return {"used": calls_today(connection, user_id), "limit": SETTINGS.user_daily_api_calls}


MAX_PRODUCT_METERS = 3 #Fullest lists get a bar; the rest go in a compact table


def quota_view(user_id: int, product_counts: list[dict]) -> dict:
	"""What this user has used of each limit, for the quota panel. A limit of 0 means unlimited and is shown as None."""
	by_usage = sorted(product_counts, key=lambda item: (-item["used"], item["name"].lower()))
	products = [{"name": item["name"], "used": item["used"], "limit": MAX_URLS} for item in by_usage]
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


def connection_warnings() -> list[str]:
	"""Warnings about how this page reached the user. Nothing is shown for local mode."""
	if SETTINGS.is_local:
		return []
	warnings = []
	if SETTINGS.mode == "lan" and SETTINGS.tls == "off":
		warnings.append("This connection is not encrypted. Passwords and watchlists cross your network in plain text. Only use it on a network you trust, or ask the administrator to enable TLS.")
	elif SETTINGS.mode == "lan" and SETTINGS.tls == "selfsigned":
		warnings.append("This server uses a self-signed certificate. Your browser's warning is expected, but only continue if you reached this address on purpose.")
	if SETTINGS.mode == "public" and not request.is_secure:
		warnings.append("This page was not delivered over HTTPS. Check the reverse proxy: sign-in is unsafe until it forwards X-Forwarded-Proto.")
	return warnings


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


def same_origin(request_origin: str) -> bool:
	return urlsplit(request_origin).netloc.lower() == request.host.lower()


@app.before_request
def protect_post_forms() -> None:
	"""
	## Protects every POST by checking for a valid CSRF token
	Cancels any pending shutdown, makes sure the session has a token, then requires POSTs to carry it
	(form field or X-CSRF-Token header) and to come from this site (Origin / Sec-Fetch-Site).
	"""
	cancel_pending_shutdown()

	#Passing 32 to token_urlsafe generates 32 random bytes (256 bits of entropy).
	if "csrf_token" not in session:
		session["csrf_token"] = secrets.token_urlsafe(32)

	if request.method != "POST" or not app.config["CSRF_ENABLED"]:
		return
	if request.headers.get("Sec-Fetch-Site") == "cross-site":
		abort(400, description="Cross-site request blocked.")
	if request.endpoint == "shutdown":
		return #sendBeacon can't carry a token; the endpoint is local-only and cross-site is rejected above
	origin = request.headers.get("Origin")
	if origin and origin != "null" and not same_origin(origin):
		abort(400, description="Cross-origin request blocked.")
	submitted = request.form.get("csrf_token") or request.headers.get("X-CSRF-Token", "")
	if not secrets.compare_digest(submitted, session["csrf_token"]):
		abort(400, description="Invalid form token.")


PUBLIC_ENDPOINTS = {"login", "register", "static", "healthz", "favicon"}


@app.get("/favicon.ico")
def favicon():
	"""Return no content for the favicon"""
	return "", 204


@app.get("/healthz")
def healthz():
	"""Liveness/readiness probe for Docker and reverse proxies. Reveals nothing beyond up/down."""
	try:
		with connect() as connection:
			connection.execute("SELECT 1").fetchone()
	except sqlite3.Error:
		return ("database unavailable", 503, {"Content-Type": "text/plain"})
	return ("ok", 200, {"Content-Type": "text/plain"})


@app.before_request
def require_login():
	"""Outside local mode every page except sign-in and registration needs a logged-in session."""
	if SETTINGS.is_local or request.endpoint is None or request.endpoint in PUBLIC_ENDPOINTS:
		return None
	if signed_in_user() is None:
		abort(401)
	return None


@app.errorhandler(401)
def not_signed_in(error):
	"""Redirect because authentication has failed for the user."""
	next_url = request.full_path.rstrip("?") if request.method == "GET" else None
	return redirect(url_for("login", next=next_url) if next_url and next_url != "/" else url_for("login"))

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


def run_scan(user_id: int, *, override: bool | None = None) -> bool:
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
			refresh_product=lambda product: refresh_product(product, bypass_limits=override),
		)


def refresh_product(product: sqlite3.Row, *, bypass_limits: bool | None = None) -> None:
	"""Reserve the credit before fetching so a budget failure does not become a fetch error.
	Calls bypassing budgets are still counted (a limit of 0 means unlimited).
	A scan carries the user who started it; anything else (a re-check) is paid for by the signed-in user."""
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


def session_expired() -> bool:
	"""Remembered sessions last a fixed number of days; ordinary ones end after a period of inactivity."""
	now = time.time()
	if session.get("remember"):
		return now - session.get("issued", 0) > SETTINGS.remember_days * 86400
	return now - session.get("last_seen", 0) > SETTINGS.session_idle_minutes * 60


def signed_in_user() -> sqlite3.Row | None:
	"""The logged-in user, or None. A session dies on timeout, password reset, or when the account is disabled."""
	if "current_user" in g:
		return g.current_user
	with connect() as connection:
		if SETTINGS.is_local:
			user = get_user(connection, local_user_id(connection))
		else:
			session_user_id = session.get("user_id")
			user = get_user(connection, session_user_id) if isinstance(session_user_id, int) else None
			if user is not None and (session_expired() or session.get("sv") != user["session_version"]):
				user = None
			if user is None and "user_id" in session:
				end_session()
			elif user is not None:
				session["last_seen"] = int(time.time())
	if user is None or user["disabled"]:
		return None
	g.current_user = user
	return user


def current_user() -> sqlite3.Row:
	"""Return the signed-in user. Local mode always acts as the implicit local user; other modes need a session login."""
	user = signed_in_user()
	if user is None:
		abort(401)
	return user


def current_user_id() -> int:
	return current_user()["id"]


def is_admin() -> bool:
	return current_user()["role"] in ADMIN_ROLES


def require_admin() -> None:
	if not is_admin():
		abort(403, description="Only an administrator can do that.")


def can_edit_watchlist() -> bool:
	"""Local mode has one implicit owner. On shared servers only admins add links or import data."""
	return SETTINGS.is_local or is_admin()


def require_watchlist_editor() -> None:
	if not can_edit_watchlist():
		abort(403, description="Only an administrator can add links or import data.")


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


def require_accounts() -> None:
	"""Login, registration and user management only exist when accounts are enabled."""
	if SETTINGS.is_local:
		abort(404)


def client_ip() -> str:
	return request.remote_addr or "unknown"


def safe_next_url(target: str | None) -> str:
	"""Only follow same-site relative paths after login, never an external address."""
	if target and target.startswith("/") and not target.startswith("//") and "\\" not in target:
		parsed = urlparse(target)
		if not parsed.scheme and not parsed.netloc:
			return target
	return url_for("index")


def end_session() -> None:
	session.clear()
	session["csrf_token"] = secrets.token_urlsafe(32)


def start_session(user: sqlite3.Row, remember: bool) -> None:
	"""Begin a fresh session (and a new CSRF token) so nothing from before the login carries over."""
	remember = remember and SETTINGS.remember_days > 0
	end_session()
	now = int(time.time())
	session["user_id"] = user["id"]
	session["sv"] = user["session_version"]
	session["issued"] = now
	session["last_seen"] = now
	session["remember"] = remember
	session.permanent = remember


def rate_limited_response(template: str, retry_after: int, **context):
	response = Response(render_template(template, csrf_token=session["csrf_token"], error="Too many attempts. Try again later.", **context), status=429)
	if SETTINGS.retry_after_header:
		response.headers["Retry-After"] = str(retry_after)
	return response


@app.route("/login", methods=["GET", "POST"])
def login():
	"""Login Function and authentication"""
	require_accounts()
	next_url = request.values.get("next", "")
	context = {"next_url": next_url, "message": request.args.get("message"), "registration": SETTINGS.registration, "remember_enabled": SETTINGS.remember_days > 0}
	if request.method == "GET":
		if signed_in_user() is not None:
			return redirect(safe_next_url(next_url))
		return render_template("login.html", csrf_token=session["csrf_token"], error=None, **context)
	ip = client_ip()
	with connect() as connection:
		wait = auth.retry_after_seconds(connection, ip, "login", SETTINGS.login_ip_limit)
	if wait:
		return rate_limited_response("login.html", wait, **context)
	#Artificially add a wait time so that passwords can't be guessed by how long it took to check
	with connect() as connection:
		user = auth.authenticate(
			connection, request.form.get("username", ""), request.form.get("password", ""),
			max_failures=SETTINGS.login_max_failures, lockout_minutes=SETTINGS.login_lockout_minutes,
		)
		if user is None:
			auth.record_attempt(connection, ip, "login")
	if user is None:
		error = "Invalid username or password, or the account is temporarily locked."
		return render_template("login.html", csrf_token=session["csrf_token"], error=error, **context), 401
	start_session(user, request.form.get("remember") == "on")
	return redirect(safe_next_url(next_url))


@app.post("/logout")
def logout():
	require_accounts()
	end_session()
	return redirect(url_for("login", message="You have been signed out."))


@app.route("/register", methods=["GET", "POST"])
def register():
	require_accounts()
	if SETTINGS.registration == "admin":
		abort(404)
	needs_invite = SETTINGS.registration == "invite"
	token = request.values.get("invite", "") if needs_invite else ""
	context = {"invite": token, "needs_invite": needs_invite}
	if request.method == "GET":
		with connect() as connection:
			invite_ok = not needs_invite or auth.find_invite(connection, token) is not None
		error = None if invite_ok else "This invite link is invalid or has expired."
		return render_template("register.html", csrf_token=session["csrf_token"], error=error, form_enabled=invite_ok, **context), (200 if invite_ok else 404)
	ip = client_ip()
	with connect() as connection:
		wait = auth.retry_after_seconds(connection, ip, "register", REGISTER_IP_LIMIT, REGISTER_WINDOW_SECONDS)
		if not wait:
			auth.record_attempt(connection, ip, "register")
	if wait:
		return rate_limited_response("register.html", wait, form_enabled=True, **context)
	username = request.form.get("username", "").strip()
	password = request.form.get("password", "")
	error = None
	if password != request.form.get("confirm_password", ""):
		error = "The passwords don't match."
	else:
		try:
			with connect() as connection:
				if needs_invite:
					auth.accept_invite(connection, token, username, password)
				else:
					create_user(connection, username, password, "user")
		except ValueError as problem:
			error = str(problem)
	if error:
		return render_template("register.html", csrf_token=session["csrf_token"], error=error, form_enabled=True, **context), 400
	return redirect(url_for("login", message="Account created. You can sign in now."))


@app.get("/account")
def account():
	require_accounts()
	user = current_user()
	return render_template("account.html", csrf_token=session["csrf_token"], username=user["username"], is_admin=is_admin(), message=request.args.get("message"), error=None)


@app.post("/account/overrides")
def set_account_overrides():
	require_accounts()
	require_admin()
	value = request.form.get("override_limits", "")
	if value not in ("", "1"):
		abort(400, description="Invalid override setting.")
	with connect() as connection:
		connection.execute("UPDATE users SET override_limits = ? WHERE id = ?", (int(value == "1"), current_user_id()))
	return redirect(url_for("index", message="Quota and cache override updated."))


@app.post("/account/password")
def change_own_password():
	require_accounts()
	user = current_user()
	new_password = request.form.get("new_password", "")
	error = None
	if new_password != request.form.get("confirm_password", ""):
		error = "The new passwords don't match."
	else:
		try:
			with connect() as connection:
				verified = auth.authenticate(
					connection, user["username"], 
					request.form.get("current_password", ""),
					max_failures=SETTINGS.login_max_failures, 
					lockout_minutes=SETTINGS.login_lockout_minutes,
				)
				if verified is None:
					error = "The current password is incorrect."
				else:
					auth.set_password(connection, user["id"], new_password)
					updated = get_user(connection, user["id"])
		except ValueError as problem:
			error = str(problem)
	if error:
		return render_template("account.html", csrf_token=session["csrf_token"], username=user["username"], is_admin=is_admin(), message=None, error=error), 400
	session["sv"] = updated["session_version"] #Keep this session, sign every other one out
	return redirect(url_for("account", message="Password changed. Other devices were signed out."))


def render_admin_users(message: str | None = None, error: str | None = None, invite_url: str | None = None, status: int = 200):
	with connect() as connection:
		users = auth.list_users(connection)
		user_lists: dict[int, list[str]] = {}
		for row in connection.execute("SELECT m.user_id, l.name FROM list_members m JOIN lists l ON l.id = m.list_id ORDER BY l.name COLLATE NOCASE"):
			user_lists.setdefault(row["user_id"], []).append(row["name"])
		invites = auth.list_invites(connection) if SETTINGS.registration == "invite" else []
	return render_template(
		"admin_users.html", csrf_token=session["csrf_token"], users=users, user_lists=user_lists, invites=invites, invite_url=invite_url,
		registration=SETTINGS.registration, current_user_id=current_user_id(), full_admin=current_user()["role"] == "admin", message=message, error=error,
		max_urls=MAX_URLS, now=auth.utc_text(),
	), status


def admin_action(action, success_message: str):
	"""Run an admin change; a refused change (bad input, self-edit) is reported instead of crashing."""
	require_accounts()
	require_admin()
	try:
		with connect() as connection:
			action(connection)
	except ValueError as problem:
		return render_admin_users(error=str(problem), status=400)
	return redirect(url_for("admin_users", message=success_message))


@app.get("/admin/users")
def admin_users():
	require_accounts()
	require_admin()
	return render_admin_users(message=request.args.get("message"))


@app.post("/admin/users/create")
def admin_create_user():
	return admin_action(
		lambda connection: auth.admin_create_user(
			connection, current_user_id(), request.form.get("username", ""), request.form.get("password", ""),
			request.form.get("role", "user"),
		),
		"Account created.",
	)


@app.post("/admin/users/<int:user_id>/role")
def admin_set_role(user_id: int):
	return admin_action(
		lambda connection: auth.set_role(connection, current_user_id(), user_id, request.form.get("role", "")),
		"Role updated.",
	)


@app.post("/admin/users/<int:user_id>/status")
def admin_set_status(user_id: int):
	disable = request.form.get("action") == "disable"
	return admin_action(
		lambda connection: auth.set_disabled(connection, current_user_id(), user_id, disable),
		"Account disabled and signed out." if disable else "Account enabled.",
	)


@app.post("/admin/users/<int:user_id>/password")
def admin_reset_password(user_id: int):
	return admin_action(
		lambda connection: auth.admin_set_password(connection, current_user_id(), user_id, request.form.get("password", "")),
		"Password reset. The user was signed out everywhere.",
	)


@app.post("/admin/users/<int:user_id>/delete")
def admin_delete_user(user_id: int):
	"""Delete a user"""
	return admin_action(lambda connection: delete_user(connection, current_user_id(), user_id), "Account deleted.")


@app.post("/admin/invites/create")
def admin_create_invite():
	"""Create an invite link"""
	require_accounts()
	require_admin()
	if SETTINGS.registration != "invite":
		abort(404)
	try:
		hours = int(request.form.get("hours", "72"))
		with connect() as connection:
			token = auth.create_invite(connection, current_user_id(), hours)
	except ValueError as problem:
		return render_admin_users(error=str(problem), status=400)
	return render_admin_users(invite_url=url_for("register", invite=token, _external=True))


@app.post("/admin/invites/<int:invite_id>/revoke")
def admin_revoke_invite(invite_id: int):
	"""Revoke an invite link"""
	return admin_action(lambda connection: auth.revoke_invite(connection, invite_id), "Invite revoked.")


def render_admin_lists(message: str | None = None, error: str | None = None, status: int = 200):
	"""Render the admin_lists page for list manipulation"""
	with connect() as connection:
		lists = shared_lists.all_lists(connection)
		if SETTINGS.is_local:
			visible_ids = {row["id"] for row in shared_lists.lists_for_user(connection, current_user_id())}
			lists = [item for item in lists if item["id"] in visible_ids]
		users = auth.list_users(connection)
	for item in lists:
		member_ids = {member["id"] for member in item["members"]}
		item["available"] = [user for user in users if user["id"] not in member_ids and not user["disabled"]]
	assigned = {member["id"] for item in lists for member in item["members"]}
	unassigned = [user for user in users if user["id"] not in assigned and not user["disabled"]]
	return render_template(
		"admin_lists.html", csrf_token=session["csrf_token"], lists=lists, unassigned=unassigned, max_urls=MAX_URLS,
		accounts_enabled=not SETTINGS.is_local, message=message, error=error,
	), status


def list_action(action, success_message: str):
	"""Run a list change; a refused change is reported on the page instead of crashing."""
	require_accounts()
	require_admin()
	try:
		with connect() as connection:
			action(connection)
	except ValueError as problem:
		return render_admin_lists(error=str(problem), status=400)
	return redirect(url_for("admin_lists", message=success_message))


@app.get("/admin/lists")
def admin_lists():
	"""Block non-admins from reaching the list manipulation page"""
	require_admin()
	return render_admin_lists(message=request.args.get("message"))


@app.post("/admin/lists/create")
def admin_create_list():
	"""Create a new list"""
	return list_action(lambda connection: shared_lists.create_list(connection, request.form.get("name", "")), "List created.")


@app.post("/admin/lists/<int:list_id>/delete")
def admin_delete_list(list_id: int):
	"""Delete a list """
	return list_action(lambda connection: shared_lists.delete_list(connection, list_id), "List deleted.")


def valid_list_editor_id(value: str) -> bool:
	return value.isascii() and value.isdigit() and len(value) <= 19 and int(value) <= 9223372036854775807


def selected_list_product_ids(action: str) -> list[int]:
	selected = request.form.getlist("product_ids")
	if any(not valid_list_editor_id(value) for value in selected):
		raise ValueError(f"Choose valid items to {action}.")
	product_ids = sorted({int(value) for value in selected})
	if not product_ids:
		raise ValueError(f"Select at least one item to {action}.")
	return product_ids


def transfer_list_products(list_id: int, *, copy: bool):
	action = "copy" if copy else "move"

	def transfer(connection: sqlite3.Connection) -> None:
		destination = request.form.get("destination_id", "")
		if list_id > 9223372036854775807:
			raise ValueError("Choose a valid source list.")
		if not valid_list_editor_id(destination):
			raise ValueError("Choose a valid destination list.")
		destination_id = int(destination)
		product_ids = selected_list_product_ids(action)
		with ExitStack() as stack:
			for lock_id in sorted({list_id, destination_id}):
				stack.enter_context(list_scan_lock_for(lock_id))
			shared_lists.transfer_products(connection, list_id, destination_id, product_ids, max_products=MAX_URLS, copy=copy)
			connection.commit()

	return list_action(transfer, f"Items {'copied' if copy else 'moved'} with their price history.")


@app.post("/admin/lists/<int:list_id>/move")
def admin_move_list_products(list_id: int):
	return transfer_list_products(list_id, copy=False)


@app.post("/admin/lists/<int:list_id>/copy")
def admin_copy_list_products(list_id: int):
	return transfer_list_products(list_id, copy=True)


@app.post("/admin/lists/<int:list_id>/items/delete")
def admin_delete_list_products(list_id: int):
	require_admin()
	if list_id > 9223372036854775807:
		abort(404)
	try:
		product_ids = selected_list_product_ids("delete")
	except ValueError as problem:
		return render_admin_lists(error=str(problem), status=400)
	with list_scan_lock_for(list_id):
		with connect() as connection:
			connection.execute("BEGIN IMMEDIATE")
			if SETTINGS.is_local and not connection.execute(
				"SELECT 1 FROM list_members WHERE list_id = ? AND user_id = ?", (list_id, current_user_id())
			).fetchone():
				abort(404, description="List was not found.")
			result = connection.executemany(
				"DELETE FROM products WHERE id = ? AND list_id = ?", ((product_id, list_id) for product_id in product_ids)
			)
			if result.rowcount != len(product_ids):
				abort(404, description="One or more selected items were not found in this list.")
	count = len(product_ids)
	return redirect(url_for("admin_lists", message=f"Deleted {count} item{'s' if count != 1 else ''} and their price history."))


@app.post("/admin/lists/<int:list_id>/members/add")
def admin_add_list_member(list_id: int):
	user_id = request.form.get("user_id", "")
	return list_action(
		lambda connection: shared_lists.add_member(connection, list_id, int(user_id) if user_id.isdigit() else 0), "User added to the list.",
	)


@app.post("/admin/lists/<int:list_id>/members/<int:user_id>/remove")
def admin_remove_list_member(list_id: int, user_id: int):
	"""Remove a member from a list"""
	return list_action(lambda connection: shared_lists.remove_member(connection, list_id, user_id), "User removed from the list.")


def render_schedules(message: str | None = None, error: str | None = None, status: int = 200):
	"""Render the schedules page"""
	with connect() as connection:
		lists = connection.execute("SELECT id, name FROM lists ORDER BY name COLLATE NOCASE").fetchall()
		entries = connection.execute("""
			SELECT s.*, l.name AS list_name, u.username AS creator
			FROM scan_schedules s JOIN lists l ON l.id = s.list_id
			JOIN users u ON u.id = s.created_by ORDER BY l.name COLLATE NOCASE, s.start_at, s.id
		""").fetchall()
	return render_template(
		"admin_schedules.html", csrf_token=session["csrf_token"], lists=lists,
		schedules=entries, message=message, error=error, accounts_enabled=not SETTINGS.is_local,
	), status


@app.get("/admin/schedules")
def admin_schedules():
	"""Redirect to the schedules page only if admin"""
	require_admin()
	return render_schedules(message=request.args.get("message"))


@app.post("/admin/schedules/create")
def admin_create_schedule():
	"""Create a scheduled time to run a complete scan of the database"""
	require_admin()
	try:
		frequency, start_at = schedules.parse_schedule(request.form.get("frequency", ""), request.form.get("start_at", ""), utc_now())
		list_id = request.form.get("list_id", "")
		if not list_id.isdigit():
			raise ValueError("Choose a valid list.")
		with connect() as connection:
			if not connection.execute("SELECT 1 FROM lists WHERE id = ?", (int(list_id),)).fetchone():
				raise ValueError("Choose a valid list.")
			connection.execute(
				"INSERT INTO scan_schedules (list_id, created_by, start_at, frequency, force) VALUES (?, ?, ?, ?, ?)",
				(int(list_id), current_user_id(), start_at, frequency, int(request.form.get("force") == "1")),
			)
	except ValueError as error:
		return render_schedules(error=str(error), status=400)
	return redirect(url_for("admin_schedules", message="Schedule created."))


@app.post("/admin/schedules/<int:schedule_id>/<action>")
def admin_change_schedule(schedule_id: int, action: str):
	"""Edit a scheduled database scan and change its parameters"""
	require_admin()
	if action not in {"enable", "disable", "delete"}:
		abort(404)
	with connect() as connection:
		if action == "delete":
			result = connection.execute("DELETE FROM scan_schedules WHERE id = ?", (schedule_id,))
		elif action == "disable":
			result = connection.execute(
				"""UPDATE scan_schedules SET enabled = 0, generation = generation + 1,
				last_status = CASE WHEN last_status = 'queued' THEN 'cancelled' ELSE last_status END,
				last_detail = CASE WHEN last_status = 'queued' THEN 'Schedule disabled.' ELSE last_detail END
				WHERE id = ?""", (schedule_id,),
			)
		else:
			result = connection.execute("UPDATE scan_schedules SET enabled = 1 WHERE id = ?", (schedule_id,))
		if result.rowcount == 0:
			abort(404)
	return redirect(url_for("admin_schedules", message="Schedule updated."))


@app.route("/", methods=["GET"])
def index():
	"""Run the program in the user's prefered web browser"""
	user_id = current_user_id()
	#Connect to the database using the connect function
	with connect() as connection:
		#Execute a SQL query to retrieve the products on this user's lists and order them by their ID
		product_rows = connection.execute(
			f"SELECT p.*, l.name AS list_name FROM products p JOIN lists l ON l.id = p.list_id WHERE p.list_id IN ({shared_lists.MEMBER_LISTS_SQL}) ORDER BY p.id",
			(user_id,),
		).fetchall()
		store_rows = connection.execute(
			f"SELECT * FROM stores WHERE list_id IN ({shared_lists.MEMBER_LISTS_SQL}) ORDER BY retailer, name, store_id", (user_id,)
		).fetchall()
		my_lists = shared_lists.lists_for_user(connection, user_id)
		has_products = bool(product_rows)
		product_counts = {}
		for row in product_rows:
			product_counts[row["list_id"]] = product_counts.get(row["list_id"], 0) + 1
		# "All lists" unless the URL names one of this user's own lists; anything else falls back to all.
		requested = request.args.get("list", "")
		selected_list = int(requested) if requested.isdigit() and any(item["id"] == int(requested) for item in my_lists) else None
		if selected_list is not None:
			product_rows = [row for row in product_rows if row["list_id"] == selected_list]
		add_targets = target_lists(connection)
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
					product_view["chart_end_date"] - timedelta(days=DEFAULT_CHART_RANGE_DAYS - 1),
				)
				product_view["chart"] = price_chart(chart_observations_in_range(
					history, product_view["chart_start_date"], product_view["chart_end_date"],
				))
				product_view["chart_start_date"] = product_view["chart_start_date"].isoformat()
				product_view["chart_end_date"] = product_view["chart_end_date"].isoformat()
			else:
				product_view["chart"] = None

			# Create a list of history rows with formatted observed_at UTC
			product_view["history_rows"] = [
				{"price": float(row["price"]), "observed_at_utc": format_observed_at_utc(row["observed_at"])}
				for row in reversed(history)
			]
			products.append(product_view)#Append the product view to the porduct list
		#Retrieve this user's latest completed scan
		scan = connection.execute(
			"SELECT completed_at FROM scans WHERE user_id = ? AND status = 'completed' ORDER BY id DESC LIMIT 1", (user_id,)
		).fetchone()
	#extract the last scan's completed date and format it to "YYYY-MM-DD HH:MM"
	last_scan = scan["completed_at"].replace("T", " ")[:16] if scan else None
	with update_info_lock:
		update_available = update_info["available"]
		latest_version = update_info["latest_version"]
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
		max_urls=MAX_URLS, 
		can_scan=scan_allowed(user_id), 
		last_scan=last_scan, 
		message=request.args.get("message"), 
		csrf_token=session["csrf_token"], 
		is_admin=is_admin(),
		current_username=current_user()["username"],
		accounts_enabled=not SETTINGS.is_local,
		override_limits=user_overrides_limits(user_id),
		quota=quota_view(user_id, [{"name": item["name"], "used": product_counts.get(item["id"], 0)} for item in my_lists]),
		serpapi_ready=serpapi_ready(), 
		unwrangle_ready=unwrangle_ready(), 
		apify_ready=apify_ready(),
		api_provider=api_provider(), 
		provider_is_ready=provider_ready(api_provider()), 
		developer_mode=dev_access(), 
		version_number=VERSION_NUMBER, 
		env_file_text=read_env_file_text() if edit_env else "",
		edit_env=edit_env,
		update_available=update_available, 
		latest_version=latest_version, 
		releases_url=check_for_update.get_latest_release_url(),
		api_usage=api_usage_summary() if is_admin() else None,
		allow_database_files=SETTINGS.is_local,
		can_edit_watchlist=can_edit_watchlist(),
		providers_for_retailer=providers_for_retailer,
	)


@app.get("/dev/responses")
def dev_responses():
	"""Returns the page to see recent API responces and the entire JSON dump pulled from them."""
	if not dev_access():
		abort(404)
	with connect_dev() as connection:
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


@app.post("/dev/responses/<int:response_id>/replay")
def replay_dev_response_route(response_id: int):
	"""Replay and show what data is getting pulled from the responce. No API credits are used"""
	if not dev_access():
		abort(404)
	with connect_dev() as connection:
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
		replay_result = replay_dev_response(selected["provider"], selected["url"], payload)
	except (ValueError, TypeError) as error:
		replay_result = {"error": str(error), "product": None, "fields": {}}
	pretty_response = json.dumps(payload, indent=2, ensure_ascii=False) if isinstance(payload, dict) else selected["response_json"]
	return render_template(
		"dev_responses.html", records=[dict(row) for row in rows], selected=selected,
		pretty_response=pretty_response, replay_result=replay_result, csrf_token=session["csrf_token"],
	)


@app.get("/chart/<int:product_id>")
def chart_window(product_id: int):
	"""Return a selected time range for an interactive history chart."""
	with connect() as connection:
		owned_product(connection, product_id)
		history = connection.execute(
			"SELECT price, bulk_price, observed_at FROM observations WHERE product_id = ? AND status = 'success' AND price IS NOT NULL ORDER BY observed_at",
			(product_id,),
		).fetchall()
	if not history:
		abort(404, description="Price history was not found.")
	if request.args.get("all") == "1":
		chart = price_chart(history, width=min(MAX_FULL_CHART_WIDTH, max(360, len(history) * 36)))
		return Response(str(chart), mimetype="image/svg+xml")
	try:
		start_date = date.fromisoformat(request.args["start"])
		end_date = date.fromisoformat(request.args["end"])
	except (KeyError, ValueError):
		abort(400, description="Choose valid chart start and end dates.")
	if start_date > end_date:
		abort(400, description="Chart start date must not be after its end date.")
	chart = price_chart(chart_observations_in_range(history, start_date, end_date))
	if chart is None:
		abort(404, description="No price checks fall within that date range.")
	return Response(str(chart), mimetype="image/svg+xml")


@app.post("/add")
def add_url():
	"""Add a url to the database"""
	require_watchlist_editor()
	user_id = current_user_id()
	try:
		normalized = normalize_url(request.form.get("url", ""))#Normilize the URl
		with connect() as connection: #Connect to the database
			list_id = resolve_target_list(connection)
			#Check if this list's number of products exceeds the max limit
			if connection.execute("SELECT COUNT(*) FROM products WHERE list_id = ?", (list_id,)).fetchone()[0] >= MAX_URLS:
				raise ValueError(f"The watchlist limit is {MAX_URLS} URLs.")
			duplicate_exists = connection.execute("SELECT 1 FROM products WHERE list_id = ? AND url = ? LIMIT 1", (list_id, normalized)).fetchone()
			if duplicate_exists and request.form.get("allow_duplicate") != "on":
				return redirect(url_for("index", list=request.args.get("list"), message="That URL is already tracked. Check 'Track another store' to add it again."))
			connection.execute("INSERT INTO products (list_id, user_id, url, source) VALUES (?, ?, ?, ?)", (list_id, user_id, normalized, source_for(normalized)))
			is_member = connection.execute("SELECT 1 FROM list_members WHERE list_id = ? AND user_id = ?", (list_id, user_id)).fetchone() is not None
		#Set message based on whether a duplicate was explicitly allowed
		message = "URL added as another store." if duplicate_exists else "URL added."
		if not is_member:
			message += " You are not assigned to this list, so it will not appear in your watchlist."
	except ValueError as error:
		message = str(error)
	#Redirect to the index page with the message
	return redirect(url_for("index", list=request.args.get("list"), message=message))


@app.post("/store/<int:product_id>")
def set_store(product_id: int):
	"""Set the store number so you can search a specific store."""
	store_id = request.form.get("store_id", "").strip()
	with connect() as connection:
		product = owned_product(connection, product_id)
		if store_id and not connection.execute(
			"SELECT 1 FROM stores WHERE list_id = ? AND store_id = ? AND retailer = ?", (product["list_id"], store_id, product["source"])
		).fetchone():
			return redirect(url_for("index", message="Choose a saved store for this retailer."))
		connection.execute("UPDATE products SET store_id = ? WHERE id = ?", (store_id or None, product_id))
	return redirect(url_for("index", message="Store selection updated."))


@app.post("/item-provider/<int:product_id>")
def set_item_provider(product_id: int):
	"""Pin one item to a specific API provider, or clear the pin to follow the global provider."""
	provider = request.form.get("provider", "").strip().lower()
	with connect() as connection:
		product = owned_product(connection, product_id)
		if provider and (provider not in ITEM_PROVIDERS or provider not in providers_for_retailer(product["source"])):
			return redirect(url_for("index", message=f"That API provider does not support {product['source']}."))
		connection.execute("UPDATE products SET api_provider = ? WHERE id = ?", (provider or None, product_id))
	message = f"This item will always use {provider}." if provider else "This item now follows the global API provider."
	return redirect(url_for("index", message=message))


@app.post("/stores/add")
def add_store():
	"""Add a store number to the list"""
	retailer = request.form.get("retailer", "").strip()
	store_id = request.form.get("store_id", "").strip()
	name = request.form.get("name", "").strip()
	location = request.form.get("location", "").strip()
	zip_state = request.form.get("zip_state", "").strip().upper()
	zipcode = request.form.get("zipcode", "").strip()
	if retailer not in {"Walmart", "Home Depot", "Lowes", "Ace Hardware"}:
		return redirect(url_for("index", message="Choose a supported retailer."))
	if not store_id.isdigit():
		return redirect(url_for("index", message="Store ID must contain digits only."))
	if retailer == "Lowes":
		if not re.fullmatch(r"\d{5}", zipcode):
			return redirect(url_for("index", message="Lowes stores need a 5-digit ZIP code."))
		if not re.fullmatch(r"[A-Z]{2}", zip_state):
			return redirect(url_for("index", message="Lowes stores need a 2-letter state code."))
	name = name or f"Store {store_id}"
	# Show Location pending until the search. 
	location = location or "Location pending"
	# Then once the search is run, check the search responce for the store name.
	with connect() as connection:
		member_lists = shared_lists.lists_for_user(connection, current_user_id())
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


@app.post("/stores/<int:store_record_id>/remove")
def remove_store(store_record_id: int):
	"""Remove a saved store and reset products assigned to it to all stores."""
	with connect() as connection:
		store = connection.execute(
			f"SELECT list_id, retailer, store_id FROM stores WHERE id = ? AND list_id IN ({shared_lists.MEMBER_LISTS_SQL})",
			(store_record_id, current_user_id()),
		).fetchone()
		if store is None:
			abort(404, description="Saved store was not found.")
		connection.execute(
			"UPDATE products SET store_id = NULL WHERE list_id = ? AND source = ? AND store_id = ?",
			(store["list_id"], store["retailer"], store["store_id"]),
		)
		connection.execute("DELETE FROM stores WHERE id = ?", (store_record_id,))
	return redirect(url_for("index", message="Saved store removed; assigned products now use all stores."))


@app.post("/remove/<int:product_id>")
def remove_url(product_id: int):
	"""Endpoint to remove a product from the database based on product ID"""
	with connect() as connection:
		owned_product(connection, product_id)
		require_watchlist_editor()
		connection.execute("DELETE FROM products WHERE id = ?", (product_id,))
	return redirect(url_for("index", message="URL removed."))


@app.post("/recheck/<int:product_id>")
def recheck_url(product_id: int):
	"""Re-fetch a single product's price, ignoring the daily scan limit and freshness cache."""
	with connect() as connection:
		product = owned_product(connection, product_id)

	if not dev_access() and not product["error"]:
		return redirect(url_for("index", message="Re-check is only available for items whose last check failed."))

	limited = recheck_limited()
	if limited:
		return limited
	try:
		with list_scan_lock_for(product["list_id"]):
			refresh_product(product)
	except BudgetExceeded as error:
		return redirect(url_for("index", message=str(error)))

	return redirect(url_for("index", message="Re-checked that item."))


@app.post("/recheck-selected")
def recheck_selected():
	"""Re-fetch only the checked products, ignoring the daily scan limit and freshness cache."""
	user_id = current_user_id()
	selected_ids = sorted({int(value) for value in request.form.getlist("product_ids") if value.isdigit()})

	if not selected_ids:
		return redirect(url_for("index", message="Select at least one item to re-check."))

	placeholders = ",".join("?" * len(selected_ids))

	limited = recheck_limited()
	if limited:
		return limited
	lock = scan_lock_for(user_id)
	if not lock.acquire(blocking=False):
		return redirect(url_for("index", message="A check is already running for your account."))
	try:
		with connect() as connection:
			products = connection.execute(
				f"SELECT * FROM products WHERE list_id IN ({shared_lists.MEMBER_LISTS_SQL}) AND id IN ({placeholders}) ORDER BY id", [user_id, *selected_ids]
			).fetchall()

		previous_fetch = 0.0
		checked = 0
		budget_message = None

		with ExitStack() as stack:
			for list_id in sorted({product["list_id"] for product in products}):
				stack.enter_context(list_scan_lock_for(list_id))
			for product in products:
				#Keep the same pacing as a full scan so a large selection doesn't hammer the APIs
				if previous_fetch:
					time.sleep(max(0, MIN_DELAY_SECONDS + random.uniform(0, 2) - (time.monotonic() - previous_fetch)))
				previous_fetch = time.monotonic()
				try:
					refresh_product(product)
				except BudgetExceeded as error:
					budget_message = str(error)
					break
				checked += 1
	finally:
		lock.release()
	message = f"Re-checked {checked} selected item{'s' if checked != 1 else ''}."
	if budget_message:
		message = f"{message} {budget_message}"
	return redirect(url_for("index", message=message))


@app.post("/scan")
def scan():
	"""Check if a scan is allowed for the user, if so run the scan"""
	user_id = current_user_id()
	lock = scan_lock_for(user_id)
	if not lock.acquire(blocking=False):
		return redirect(url_for("index", message="A scan is already running for your account."))
	try:
		override = user_overrides_limits(user_id)
		if not scan_allowed(user_id, override=override):
			return redirect(url_for("index", message="Only one completed scan is allowed per day."))
		finished = run_scan(user_id, override=override)
	finally:
		lock.release()

	if finished is False:
		return redirect(url_for("index", message="Scan stopped: the daily API budget ran out. It resets at midnight UTC."))
	return redirect(url_for("index", message="Scan complete."))


@app.get("/export/json")
def export_watchlist_json():
	"""Export the current user's watchlist as a json file"""
	with connect() as connection:
		products = watchlist_export_rows(connection, current_user_id())

	content = json.dumps({"products": products}, indent=2)

	return Response(
		content,
		mimetype="application/json",
		headers={"Content-Disposition": "attachment; filename=price-checker-watchlist.json"},
	)


@app.get("/export/csv")
def export_watchlist_csv():
	"""Export the current user's watchlist as a csv file"""
	with connect() as connection:
		products = watchlist_export_rows(connection, current_user_id())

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


@app.get("/export/db")
def export_watchlist_db():
	"""Export the raw SQLite database file so it can be imported again later, on this machine or another."""
	require_whole_database_access()
	with connect() as connection:
		connection.execute("PRAGMA wal_checkpoint(FULL)") #Flush any pending writes into the main file before copying it
	return send_file(DATABASE_PATH, as_attachment=True, download_name="price-checker-watchlist.sqlite3", mimetype="application/vnd.sqlite3")


@app.post("/import")
def import_watchlist():
	"""Merge an uploaded SQLite/CSV/JSON watchlist into a list (admins choose which). Nothing is replaced or deleted."""
	require_watchlist_editor()
	user_id = current_user_id()
	try:
		with connect() as connection:
			list_id = resolve_target_list(connection)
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
				products = read_watchlist_database(upload_path)
		elif filename.endswith(".json"):
			products = parse_watchlist_json(uploaded.read().decode("utf-8-sig"))
		elif filename.endswith(".csv"):
			products = parse_watchlist_csv(uploaded.read().decode("utf-8-sig"))
		else:
			return redirect(url_for("index", message="Choose a .sqlite3, .sqlite, .db, .csv, or .json file."))
		with connect() as connection:
			result = merge_watchlist(connection, list_id, products, max_products=MAX_URLS, normalize_url=normalize_url, user_id=user_id)
	except (ValueError, OSError) as error:
		return redirect(url_for("index", message=f"Could not import: {error}"))

	message = f"Imported {result['added']} new and merged {result['merged']} existing products ({result['observations']} price records added)."
	if result["over_limit"]:
		message += f" {result['over_limit']} skipped because the watchlist limit is {MAX_URLS}."
	if result["skipped"]:
		message += f" {result['skipped']} skipped because they had no valid URL."
	return redirect(url_for("index", message=message))


@app.post("/shutdown")
def shutdown():
	"""Detect when the user closed the tab and shutdown the rest of the program"""
	if not SETTINGS.is_local:
		abort(404)
	if request.remote_addr not in {"127.0.0.1", "::1", "localhost", None}:
		abort(403)
	schedule_shutdown()
	return ("", 204)


def require_whole_database_access() -> None:
	"""The raw database file holds every user's data and password hashes, so it is only offered in local mode,
	where the one implicit user owns it all. Other modes use the per-user JSON/CSV export."""
	current_user_id()
	if not SETTINGS.is_local:
		abort(403, description="Whole-database export is disabled when accounts are enabled.")


@app.post("/settings/provider")
def set_api_provider():
	"""Let the admin choose which API provider fetch_product() should prefer."""
	require_admin()
	provider = request.form.get("provider", "").strip().lower()
	if provider not in API_PROVIDERS:
		return redirect(url_for("index", message="Choose a valid API provider."))
	content = update_env_setting(read_env_file_text(), "PRICE_CHECKER_API_PROVIDER", provider)
	save_env_file_text(content)
	return redirect(url_for("index", message=f"API provider set to {provider}."))


@app.post("/settings/env")
def save_env_file():
	"""Update the user's .env"""
	require_admin()
	if not edit_env or not SETTINGS.is_local:
		abort(403, description="Editing the .env file is disabled.")
	try:
		content = request.form.get("env_content", "")
		save_env_file_text(content)
		message = ".env updated successfully."
	except ValueError as error:
		message = str(error)
	return redirect(url_for("index", message=message))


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


def read_new_password(prompt: str = "New password") -> str:
	"""Prompt twice without echo. PRICE_CHECKER_ADMIN_PASSWORD allows scripted setup, but never accept passwords as arguments."""
	import getpass
	scripted = os.environ.get("PRICE_CHECKER_ADMIN_PASSWORD")
	if scripted:
		return scripted
	password = getpass.getpass(f"{prompt}: ")
	if password != getpass.getpass("Repeat password: "):
		raise SystemExit("The passwords don't match.")
	return password


def cli_create_admin(arguments: list[str]) -> None:
	"""Create an admin username and password before the application starts for safty reasons"""
	username = (arguments[0] if arguments else os.environ.get("PRICE_CHECKER_ADMIN_USERNAME") or input("Admin username: ")).strip()
	password = read_new_password("Admin password")
	try:
		with connect() as connection:
			first_account = real_user_count(connection) == 0
			user_id = create_user(connection, username, password, "admin")
			if first_account:
				claim_local_data(connection, user_id) #An existing single-user watchlist moves to the first account
	except ValueError as problem:
		raise SystemExit(str(problem))
	print(f"Admin '{username}' created." + (" Existing watchlist data was assigned to this account." if first_account else ""))


def cli_reset_password(arguments: list[str]) -> None:
	"""Reset a users password through the CLI if needed. """
	username = (arguments[0] if arguments else input("Username: ")).strip()
	with connect() as connection:
		row = connection.execute("SELECT id FROM users WHERE username = ? AND username != 'local'", (username,)).fetchone()
		if row is None:
			#Username not found
			raise SystemExit(f"No account named '{username}'.")
		try:
			auth.set_password(connection, row["id"], read_new_password())
		except ValueError as problem:
			raise SystemExit(str(problem))
	print(f"Password reset for '{username}'. The account is unlocked and signed out everywhere.")


def cli_alert(arguments: list[str]) -> None:
	"""Post, list or remove server-wide alerts shown to every user."""
	action = arguments[0] if arguments else ""
	with connect() as connection:
		if action == "add" and len(arguments) > 1:
			try:
				alert_id = server_alerts.add_alert(connection, " ".join(arguments[1:]))
			except ValueError as problem:
				raise SystemExit(str(problem))
			print(f"Alert {alert_id} posted.")
		elif action == "list":
			rows = server_alerts.list_alerts(connection)
			for row in rows:
				print(f"{row['id']}: {row['message']}")
			if not rows:
				print("No alerts.")
		elif action == "remove" and len(arguments) == 2 and arguments[1].isdigit():
			if not server_alerts.remove_alert(connection, int(arguments[1])):
				raise SystemExit(f"No alert {arguments[1]}.")
			print(f"Alert {arguments[1]} removed.")
		elif action == "clear":
			print(f"Removed {server_alerts.clear_alerts(connection)} alert(s).")
		else:
			raise SystemExit('Usage: alert add "message" | alert list | alert remove <id> | alert clear')


def register_server(running_server) -> None:
	"""Keep the werkzeug server so tab-close shutdown (local mode) can stop it."""
	global server
	server = running_server


def run_scheduled_scans() -> None:
	"""Scan every enabled account once, skipping anyone already scanned today. Each scan keeps the per-user lock and API budget."""
	if not provider_ready(api_provider()):
		print("Scheduled scan skipped: the API provider is not set up.")
		return
	with connect() as connection:
		if SETTINGS.is_local:
			user_ids = [local_user_id(connection)]
		else:
			user_ids = [row["id"] for row in connection.execute(
				"SELECT id FROM users WHERE disabled = 0 AND username != ? AND password_hash != ? ORDER BY id",
				(LOCAL_USERNAME, UNUSABLE_PASSWORD_HASH),
			)]
	for user_id in user_ids:
		lock = scan_lock_for(user_id)
		if not lock.acquire(blocking=False):
			continue
		try:
			override = user_has_dev_access(user_id)
			if scan_allowed(user_id, override=override):
				run_scan(user_id, override=override)
		except Exception as error: #One account's failure shouldn't skip everyone else
			print(f"Scheduled scan failed for user {user_id}: {error}")
		finally:
			lock.release()


def run_list_schedule(schedule: sqlite3.Row, occurrence: str) -> None:
	"""Set up a schedule for list checks. """
	status, detail = "skipped", None #Initiate default status and detail
	try:
		#Aquire locks for the schedules creator and list ID
		with scan_lock_for(schedule["created_by"]), list_scan_lock_for(schedule["list_id"]):
			#Connect to the database
			with connect() as connection:
				#Check if the schedule is active
				active = connection.execute(
					"SELECT 1 FROM scan_schedules WHERE id = ? AND enabled = 1 AND list_id = ? AND created_by = ? AND generation = ?",
					(schedule["id"], schedule["list_id"], schedule["created_by"], schedule["generation"]),
				).fetchone()
				if not active:
					return
				#Update the schedule's last status to 'running'
				connection.execute(
					"UPDATE scan_schedules SET last_status = 'running' WHERE id = ? AND last_occurrence = ?",
					(schedule["id"], occurrence),
				)
				#Fetch the creator's details
				creator = connection.execute("SELECT role, disabled FROM users WHERE id = ?", (schedule["created_by"],)).fetchone()
				#Fetch products for the list
				products = connection.execute(
					"SELECT p.*, ? AS charge_user_id FROM products p WHERE p.list_id = ? ORDER BY p.id",
					(schedule["created_by"], schedule["list_id"]),
				).fetchall()
			#Check if the creator is an active administrator
			if creator is None or creator["disabled"] or creator["role"] not in ADMIN_ROLES:
				detail = "The schedule creator is no longer an active administrator."
			#Check if an API provider is set up
			elif not provider_ready("auto"):
				detail = "No API provider is set up."
			else:
				#Process the products
				finished = scan_products(
					products, force=bool(schedule["force"]), cache_is_fresh=cache_is_fresh,
					min_delay_seconds=MIN_DELAY_SECONDS,
					refresh_product=lambda product: refresh_product(product, bypass_limits=bool(schedule["force"])),
				)
				#Set the status based on whether the scan was finished or stopped
				status = "completed" if finished else "stopped"
				# Set the detail message based on the status
				detail = "Scan processed; check individual products for fetch errors." if finished else "Daily API budget exhausted."
	except Exception as error:
		#Exeption handling
		status, detail = "failed", str(error)
		print(f"Scheduled list scan {schedule['id']} failed: {error}")
	# Update the schedule's last status and detail in the database
	with connect() as connection:
		connection.execute(
			"UPDATE scan_schedules SET last_status = ?, last_detail = ? WHERE id = ? AND last_occurrence = ?",
			(status, detail, schedule["id"], occurrence),
		)


def dispatch_list_schedules(now: datetime) -> None:
	"""Claim only the current UTC minute; missed occurrences are never replayed."""
	occurrence = now.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M")
	with connect() as connection:
		entries = connection.execute("SELECT * FROM scan_schedules WHERE enabled = 1").fetchall()
	for entry in entries:
		if not schedules.due(entry, now):
			continue
		with connect() as connection:
			result = connection.execute(
				"""UPDATE scan_schedules SET last_occurrence = ?, last_status = 'queued', last_detail = NULL
				WHERE id = ? AND enabled = 1 AND generation = ? AND (last_occurrence IS NULL OR last_occurrence < ?)""",
				(occurrence, entry["id"], entry["generation"], occurrence),
			)
		if result.rowcount:
			scheduled_list_queue.put((entry, occurrence))


def start_list_scheduler() -> None:
	"""This function initializes the list scheduler by setting the last status of running and queued scans to 'interupted' and providing a loop to periodically dispatch list schedules"""
	#Connect to database and update the last status of running and queued scans
	with connect() as connection:
		connection.execute("UPDATE scan_schedules SET last_status = 'interrupted', last_detail = 'The server stopped before this scan finished.' WHERE last_status IN ('running', 'queued')")

	def worker() -> None:
		"""Continuously retrieve and process scheduled list scans from a queue
		It then runs the run_list_schedule function for each scan and handles exceptions"""
		while True:
			#Retrieve a scheduled list scan from the queue
			entry, occurrence = scheduled_list_queue.get()
			try:
				#Run the list schedule
				run_list_schedule(entry, occurrence)
			except Exception as error:
				#Print an error message if the scan could not update its status
				print(f"Scheduled list scan {entry['id']} could not update its status: {error}")
			finally:
				#Mark the task as done in queue
				scheduled_list_queue.task_done()

	def loop() -> None:
		"""Periodically dispatches list schedules by calling the 'dispatch_list_schedules'
		with the current UTC time. It handles any exceptions that occur durring dispatch."""
		while True:
			try:
				# Dispatch list schedules
				dispatch_list_schedules(utc_now())
			except Exception as error:
				#Print an error message if the dispatch failed
				print(f"Schedule dispatch failed: {error}")
			#Sleep for 1 second before checking again
			time.sleep(1)

	#Start a thread to handle list scan processing
	threading.Thread(target=worker, daemon=True, name="list-scan-worker").start()
	#Start a thread to handle schedule dispatching
	threading.Thread(target=loop, daemon=True, name="list-scheduler").start()


def start_background_tasks() -> None:
	"""Update check, the optional scheduled scan and (local mode) the browser. Started once in the serving process."""
	threading.Thread(target=check_for_update_background, daemon=True).start()
	start_scheduler(SETTINGS.scheduled_scan_hour, run_scheduled_scans)
	start_list_scheduler()
	if SETTINGS.open_browser:
		open_app_browser(SETTINGS.host, SETTINGS.port)


def run_cli_command(command: str, arguments: list[str]) -> None:
	"""CLI commands that the person running the machine can use"""
	if command == "init-secret":
		path = create_secret_file(SETTINGS.data_dir)
		print(f"Secret ready at {path}")
	elif command == "backup":
		keep = int(arguments[0]) if arguments and arguments[0].isdigit() else 14
		print(f"Backup written to {backup_database(keep)}")
	elif command == "make-cert":
		if SETTINGS.tls != "selfsigned":
			raise SystemExit("Set PRICE_CHECKER_MODE=lan and PRICE_CHECKER_TLS=selfsigned first.")
		ensure_tls_files(SETTINGS, force=True)
		print(f"Certificate written to {SETTINGS.tls_cert}")
	elif command == "create-admin":
		cli_create_admin(arguments)
	elif command == "reset-password":
		cli_reset_password(arguments)
	elif command == "alert":
		cli_alert(arguments)
	else:
		raise SystemExit(f"Unknown command '{command}'. Available: init-secret, create-admin, reset-password, make-cert, backup, alert")


init_db()
if DEVELOPER_MODE or not SETTINGS.is_local:
	init_dev_db()


if SETTINGS.trusted_proxies:
	from werkzeug.middleware.proxy_fix import ProxyFix
	app.wsgi_app = ProxyFix(app.wsgi_app, x_for=SETTINGS.trusted_proxies, x_proto=SETTINGS.trusted_proxies, x_host=SETTINGS.trusted_proxies)

if __name__ != "__main__":
	enforce_startup_requirements() #Covers production servers that import main:app

if __name__ == "__main__":
	import sys
	if len(sys.argv) > 1:
		run_cli_command(sys.argv[1], sys.argv[2:])
		raise SystemExit(0)

	enforce_startup_requirements()
	serve(app, SETTINGS, on_ready=start_background_tasks, on_server=register_server)
