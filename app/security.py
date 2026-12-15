from __future__ import annotations

from flask import Response
from flask import abort
from flask import g
from flask import redirect
from flask import render_template
from flask import request
from flask import session
from flask import url_for
from urllib.parse import urlparse
from urllib.parse import urlsplit
import secrets
import sqlite3
import time

from app import runtime

"""
Contains Security and permissions between users and admins

Last Update: 12/9/2026
Written on: 7/27/2026
Written by: AJ Utz
"""

def user_has_dev_access(user_id: int) -> bool:
	"""Developer tools: the PRICE_CHECKER_DEVELOPER_MODE flag in local mode, every administrator in LAN and public mode."""
	if runtime.SETTINGS.is_local:
		return runtime.DEVELOPER_MODE
	with runtime.connect() as connection:
		row = connection.execute("SELECT role FROM users WHERE id = ? AND disabled = 0", (user_id,)).fetchone()
	return row is not None and row["role"] in runtime.ADMIN_ROLES


def user_overrides_limits(user_id: int) -> bool:
	if runtime.SETTINGS.is_local:
		return runtime.DEVELOPER_MODE
	with runtime.connect() as connection:
		row = connection.execute("SELECT role, override_limits FROM users WHERE id = ? AND disabled = 0", (user_id,)).fetchone()
	return row is not None and row["role"] in runtime.ADMIN_ROLES and bool(row["override_limits"])


def dev_access() -> bool:
	"""Same as user_has_dev_access, for the signed-in user of the current request."""
	return runtime.DEVELOPER_MODE if runtime.SETTINGS.is_local else runtime.is_admin()


def host_allowed(host: str) -> bool:
	"""Match the Host header (port stripped) against PRICE_CHECKER_ALLOWED_HOSTS entries: exact names or '*.domain'."""
	name = host.lower()
	name = name[: name.rindex("]") + 1] if name.startswith("[") and "]" in name else name.split(":", 1)[0]
	for allowed in runtime.SETTINGS.allowed_hosts:
		allowed = allowed[: allowed.rindex("]") + 1] if allowed.startswith("[") and "]" in allowed else allowed.split(":", 1)[0]
		if name == allowed or (allowed.startswith("*.") and name.endswith(allowed[1:]) and len(name) > len(allowed) - 1):
			return True
	return False


@runtime.app.before_request
def check_host_header() -> None:
	"""Reject unexpected Host headers (DNS rebinding, host-header poisoning). LAN mode checks only when hosts are configured."""
	if runtime.SETTINGS.allowed_hosts and request.endpoint != "healthz" and not runtime.host_allowed(request.host):
		abort(400, description="Unexpected host name.")
	g.csp_nonce = secrets.token_urlsafe(16)


@runtime.app.context_processor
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
		"auto_shutdown": runtime.SETTINGS.is_local and runtime.auto_server_shutdown,
		"mode_label": {"lan": "LAN mode", "public": "Public mode"}.get(runtime.SETTINGS.mode),
		"connection_warnings": runtime.connection_warnings(),
		"server_alerts": runtime.current_server_alerts(),
	}


def current_server_alerts() -> list[dict]:
	"""A list containing a server alert set by the admin."""
	with runtime.connect() as connection:
		return [dict(row) for row in runtime.server_alerts.list_alerts(connection)]


@runtime.app.after_request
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
	if runtime.SETTINGS.secure_cookies and request.is_secure:
		response.headers["Strict-Transport-Security"] = "max-age=31536000"
	if not runtime.SETTINGS.is_local and request.endpoint != "static":
		response.headers["Cache-Control"] = "no-store"
	return response


def connection_warnings() -> list[str]:
	"""Warnings about how this page reached the user. Nothing is shown for local mode."""
	if runtime.SETTINGS.is_local:
		return []
	warnings = []
	if runtime.SETTINGS.mode == "lan" and runtime.SETTINGS.tls == "off":
		warnings.append("This connection is not encrypted. Passwords and watchlists cross your network in plain text. Only use it on a network you trust, or ask the administrator to enable TLS.")
	elif runtime.SETTINGS.mode == "lan" and runtime.SETTINGS.tls == "selfsigned":
		warnings.append("This server uses a self-signed certificate. Your browser's warning is expected, but only continue if you reached this address on purpose.")
	if runtime.SETTINGS.mode == "public" and not request.is_secure:
		warnings.append("This page was not delivered over HTTPS. Check the reverse proxy: sign-in is unsafe until it forwards X-Forwarded-Proto.")
	return warnings


def same_origin(request_origin: str) -> bool:
	return urlsplit(request_origin).netloc.lower() == request.host.lower()


@runtime.app.before_request
def protect_post_forms() -> None:
	"""
	## Protects every POST by checking for a valid CSRF token
	Cancels any pending shutdown, makes sure the session has a token, then requires POSTs to carry it
	(form field or X-CSRF-Token header) and to come from this site (Origin / Sec-Fetch-Site).
	"""
	runtime.cancel_pending_shutdown()

	#Passing 32 to token_urlsafe generates 32 random bytes (256 bits of entropy).
	if "csrf_token" not in session:
		session["csrf_token"] = secrets.token_urlsafe(32)

	if request.method != "POST" or not runtime.app.config["CSRF_ENABLED"]:
		return
	if request.headers.get("Sec-Fetch-Site") == "cross-site":
		abort(400, description="Cross-site request blocked.")
	if request.endpoint == "shutdown":
		return #sendBeacon can't carry a token; the endpoint is local-only and cross-site is rejected above
	origin = request.headers.get("Origin")
	if origin and origin != "null" and not runtime.same_origin(origin):
		abort(400, description="Cross-origin request blocked.")
	submitted = request.form.get("csrf_token") or request.headers.get("X-CSRF-Token", "")
	if not secrets.compare_digest(submitted, session["csrf_token"]):
		abort(400, description="Invalid form token.")


@runtime.app.get("/static/stylesheet.css", defaults={"filename": "css/stylesheet.css"})
@runtime.app.get("/static/confirm.js", defaults={"filename": "js/confirm.js"})
def legacy_static(filename: str):
	"""Keep previously published static asset URLs working."""
	return runtime.app.send_static_file(filename)


@runtime.app.get("/favicon.ico")
def favicon():
	"""Return no content for the favicon"""
	return "", 204


@runtime.app.get("/healthz")
def healthz():
	"""Liveness/readiness probe for Docker and reverse proxies. Reveals nothing beyond up/down."""
	try:
		with runtime.connect() as connection:
			connection.execute("SELECT 1").fetchone()
	except sqlite3.Error:
		return ("database unavailable", 503, {"Content-Type": "text/plain"})
	return ("ok", 200, {"Content-Type": "text/plain"})


@runtime.app.before_request
def require_login():
	"""Outside local mode every page except sign-in and registration needs a logged-in session."""
	if runtime.SETTINGS.is_local or request.endpoint is None or request.endpoint in runtime.PUBLIC_ENDPOINTS:
		return None
	if runtime.signed_in_user() is None:
		abort(401)
	return None


@runtime.app.errorhandler(401)
def not_signed_in(error):
	"""Redirect because authentication has failed for the user."""
	next_url = request.full_path.rstrip("?") if request.method == "GET" else None
	return redirect(url_for("login", next=next_url) if next_url and next_url != "/" else url_for("login"))


def session_expired() -> bool:
	"""Remembered sessions last a fixed number of days; ordinary ones end after a period of inactivity."""
	now = time.time()
	if session.get("remember"):
		return now - session.get("issued", 0) > runtime.SETTINGS.remember_days * 86400
	return now - session.get("last_seen", 0) > runtime.SETTINGS.session_idle_minutes * 60


def signed_in_user() -> sqlite3.Row | None:
	"""The logged-in user, or None. A session dies on timeout, password reset, or when the account is disabled."""
	if "current_user" in g:
		return g.current_user
	with runtime.connect() as connection:
		if runtime.SETTINGS.is_local:
			user = runtime.get_user(connection, runtime.local_user_id(connection))
		else:
			session_user_id = session.get("user_id")
			user = runtime.get_user(connection, session_user_id) if isinstance(session_user_id, int) else None
			if user is not None and (runtime.session_expired() or session.get("sv") != user["session_version"]):
				user = None
			if user is None and "user_id" in session:
				runtime.end_session()
			elif user is not None:
				session["last_seen"] = int(time.time())
	if user is None or user["disabled"]:
		return None
	g.current_user = user
	return user


def current_user() -> sqlite3.Row:
	"""Return the signed-in user. Local mode always acts as the implicit local user; other modes need a session login."""
	user = runtime.signed_in_user()
	if user is None:
		abort(401)
	return user


def current_user_id() -> int:
	return runtime.current_user()["id"]


def is_admin() -> bool:
	return runtime.current_user()["role"] in runtime.ADMIN_ROLES


def require_admin() -> None:
	if not runtime.is_admin():
		abort(403, description="Only an administrator can do that.")


def can_edit_watchlist() -> bool:
	"""Local mode has one implicit owner. On shared servers only admins add links or import data."""
	return runtime.SETTINGS.is_local or runtime.is_admin()


def require_watchlist_editor() -> None:
	if not runtime.can_edit_watchlist():
		abort(403, description="Only an administrator can add links or import data.")


def require_accounts() -> None:
	"""Login, registration and user management only exist when accounts are enabled."""
	if runtime.SETTINGS.is_local:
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
	remember = remember and runtime.SETTINGS.remember_days > 0
	runtime.end_session()
	now = int(time.time())
	session["user_id"] = user["id"]
	session["sv"] = user["session_version"]
	session["issued"] = now
	session["last_seen"] = now
	session["remember"] = remember
	session.permanent = remember


def rate_limited_response(template: str, retry_after: int, **context):
	response = Response(render_template(template, csrf_token=session["csrf_token"], error="Too many attempts. Try again later.", **context), status=429)
	if runtime.SETTINGS.retry_after_header:
		response.headers["Retry-After"] = str(retry_after)
	return response
