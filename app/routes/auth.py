from __future__ import annotations

from flask import abort
from flask import redirect
from flask import render_template
from flask import request
from flask import session
from flask import url_for

from app import runtime

"""
Contains login, registration, and account validation

Last Update: 12/9/2026
Written on: 7/27/2026
Written by: AJ Utz
"""

@runtime.app.route("/login", methods=["GET", "POST"])
def login():
	"""Login Function and authentication"""
	runtime.require_accounts()
	next_url = request.values.get("next", "")
	context = {"next_url": next_url, "message": request.args.get("message"), "registration": runtime.SETTINGS.registration, "remember_enabled": runtime.SETTINGS.remember_days > 0}
	if request.method == "GET":
		if runtime.signed_in_user() is not None:
			return redirect(runtime.safe_next_url(next_url))
		return render_template("login.html", csrf_token=session["csrf_token"], error=None, **context)
	ip = runtime.client_ip()
	with runtime.connect() as connection:
		wait = runtime.auth.retry_after_seconds(connection, ip, "login", runtime.SETTINGS.login_ip_limit)
	if wait:
		return runtime.rate_limited_response("login.html", wait, **context)
	#Artificially add a wait time so that passwords can't be guessed by how long it took to check
	with runtime.connect() as connection:
		user = runtime.auth.authenticate(
			connection, request.form.get("username", ""), request.form.get("password", ""),
			max_failures=runtime.SETTINGS.login_max_failures, lockout_minutes=runtime.SETTINGS.login_lockout_minutes,
		)
		if user is None:
			runtime.auth.record_attempt(connection, ip, "login")
	if user is None:
		error = "Invalid username or password, or the account is temporarily locked."
		return render_template("login.html", csrf_token=session["csrf_token"], error=error, **context), 401
	runtime.start_session(user, request.form.get("remember") == "on")
	return redirect(runtime.safe_next_url(next_url))


@runtime.app.post("/logout")
def logout():
	runtime.require_accounts()
	runtime.end_session()
	return redirect(url_for("login", message="You have been signed out."))


@runtime.app.route("/register", methods=["GET", "POST"])
def register():
	runtime.require_accounts()
	if runtime.SETTINGS.registration == "admin":
		abort(404)
	needs_invite = runtime.SETTINGS.registration == "invite"
	token = request.values.get("invite", "") if needs_invite else ""
	context = {"invite": token, "needs_invite": needs_invite}
	if request.method == "GET":
		with runtime.connect() as connection:
			invite_ok = not needs_invite or runtime.auth.find_invite(connection, token) is not None
		error = None if invite_ok else "This invite link is invalid or has expired."
		return render_template("register.html", csrf_token=session["csrf_token"], error=error, form_enabled=invite_ok, **context), (200 if invite_ok else 404)
	ip = runtime.client_ip()
	with runtime.connect() as connection:
		wait = runtime.auth.retry_after_seconds(connection, ip, "register", runtime.REGISTER_IP_LIMIT, runtime.REGISTER_WINDOW_SECONDS)
		if not wait:
			runtime.auth.record_attempt(connection, ip, "register")
	if wait:
		return runtime.rate_limited_response("register.html", wait, form_enabled=True, **context)
	username = request.form.get("username", "").strip()
	password = request.form.get("password", "")
	error = None
	if password != request.form.get("confirm_password", ""):
		error = "The passwords don't match."
	else:
		try:
			with runtime.connect() as connection:
				if needs_invite:
					runtime.auth.accept_invite(connection, token, username, password)
				else:
					runtime.create_user(connection, username, password, "user")
		except ValueError as problem:
			error = str(problem)
	if error:
		return render_template("register.html", csrf_token=session["csrf_token"], error=error, form_enabled=True, **context), 400
	return redirect(url_for("login", message="Account created. You can sign in now."))


@runtime.app.get("/account")
def account():
	runtime.require_accounts()
	user = runtime.current_user()
	return render_template("account.html", csrf_token=session["csrf_token"], username=user["username"], is_admin=runtime.is_admin(), message=request.args.get("message"), error=None)


@runtime.app.post("/account/overrides")
def set_account_overrides():
	runtime.require_accounts()
	runtime.require_admin()
	value = request.form.get("override_limits", "")
	if value not in ("", "1"):
		abort(400, description="Invalid override setting.")
	with runtime.connect() as connection:
		connection.execute("UPDATE users SET override_limits = ? WHERE id = ?", (int(value == "1"), runtime.current_user_id()))
	return redirect(url_for("index", message="Quota and cache override updated."))


@runtime.app.post("/account/password")
def change_own_password():
	runtime.require_accounts()
	user = runtime.current_user()
	new_password = request.form.get("new_password", "")
	error = None
	if new_password != request.form.get("confirm_password", ""):
		error = "The new passwords don't match."
	else:
		try:
			with runtime.connect() as connection:
				verified = runtime.auth.authenticate(
					connection, user["username"], 
					request.form.get("current_password", ""),
					max_failures=runtime.SETTINGS.login_max_failures, 
					lockout_minutes=runtime.SETTINGS.login_lockout_minutes,
				)
				if verified is None:
					error = "The current password is incorrect."
				else:
					runtime.auth.set_password(connection, user["id"], new_password)
					updated = runtime.get_user(connection, user["id"])
		except ValueError as problem:
			error = str(problem)
	if error:
		return render_template("account.html", csrf_token=session["csrf_token"], username=user["username"], is_admin=runtime.is_admin(), message=None, error=error), 400
	session["sv"] = updated["session_version"] #Keep this session, sign every other one out
	return redirect(url_for("account", message="Password changed. Other devices were signed out."))
