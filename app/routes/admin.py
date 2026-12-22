from __future__ import annotations

import sqlite3
from contextlib import ExitStack
from flask import abort
from flask import redirect
from flask import render_template
from flask import request
from flask import session
from flask import url_for

from app import runtime

"""
Contains all permissions, pages, and tools admins can use.

Last Update: 12/9/2026
Written on: 7/27/2026
Written by: AJ Utz
"""

def render_admin_users(message: str | None = None, error: str | None = None, invite_url: str | None = None, status: int = 200):
	with runtime.connect() as connection:
		users = runtime.auth.list_users(connection)
		user_lists: dict[int, list[str]] = {}
		for row in connection.execute("SELECT m.user_id, l.name FROM list_members m JOIN lists l ON l.id = m.list_id ORDER BY l.name COLLATE NOCASE"):
			user_lists.setdefault(row["user_id"], []).append(row["name"])
		invites = runtime.auth.list_invites(connection) if runtime.SETTINGS.registration == "invite" else []
	return render_template(
		"admin_users.html", csrf_token=session["csrf_token"], users=users, user_lists=user_lists, invites=invites, invite_url=invite_url,
		registration=runtime.SETTINGS.registration, current_user_id=runtime.current_user_id(), full_admin=runtime.current_user()["role"] == "admin", message=message, error=error,
		max_urls=runtime.MAX_URLS, now=runtime.auth.utc_text(),
	), status


def admin_action(action, success_message: str):
	"""Run an admin change; a refused change (bad input, self-edit) is reported instead of crashing."""
	runtime.require_accounts()
	runtime.require_admin()
	try:
		with runtime.connect() as connection:
			action(connection)
	except ValueError as problem:
		return runtime.render_admin_users(error=str(problem), status=400)
	return redirect(url_for("admin_users", message=success_message))


@runtime.app.get("/admin/users")
def admin_users():
	runtime.require_accounts()
	runtime.require_admin()
	return runtime.render_admin_users(message=request.args.get("message"))


@runtime.app.post("/admin/users/create")
def admin_create_user():
	return runtime.admin_action(
		lambda connection: runtime.auth.admin_create_user(
			connection, runtime.current_user_id(), request.form.get("username", ""), request.form.get("password", ""),
			request.form.get("role", "user"),
		),
		"Account created.",
	)


@runtime.app.post("/admin/users/<int:user_id>/role")
def admin_set_role(user_id: int):
	return runtime.admin_action(
		lambda connection: runtime.auth.set_role(connection, runtime.current_user_id(), user_id, request.form.get("role", "")),
		"Role updated.",
	)


@runtime.app.post("/admin/users/<int:user_id>/status")
def admin_set_status(user_id: int):
	disable = request.form.get("action") == "disable"
	return runtime.admin_action(
		lambda connection: runtime.auth.set_disabled(connection, runtime.current_user_id(), user_id, disable),
		"Account disabled and signed out." if disable else "Account enabled.",
	)


@runtime.app.post("/admin/users/<int:user_id>/password")
def admin_reset_password(user_id: int):
	return runtime.admin_action(
		lambda connection: runtime.auth.admin_set_password(connection, runtime.current_user_id(), user_id, request.form.get("password", "")),
		"Password reset. The user was signed out everywhere.",
	)


@runtime.app.post("/admin/users/<int:user_id>/delete")
def admin_delete_user(user_id: int):
	"""Delete a user"""
	return runtime.admin_action(lambda connection: runtime.delete_user(connection, runtime.current_user_id(), user_id), "Account deleted.")


@runtime.app.post("/admin/invites/create")
def admin_create_invite():
	"""Create an invite link"""
	runtime.require_accounts()
	runtime.require_admin()
	if runtime.SETTINGS.registration != "invite":
		abort(404)
	try:
		hours = int(request.form.get("hours", "72"))
		with runtime.connect() as connection:
			token = runtime.auth.create_invite(connection, runtime.current_user_id(), hours)
	except ValueError as problem:
		return runtime.render_admin_users(error=str(problem), status=400)
	return runtime.render_admin_users(invite_url=url_for("register", invite=token, _external=True))


@runtime.app.post("/admin/invites/<int:invite_id>/revoke")
def admin_revoke_invite(invite_id: int):
	"""Revoke an invite link"""
	return runtime.admin_action(lambda connection: runtime.auth.revoke_invite(connection, invite_id), "Invite revoked.")


def render_admin_lists(message: str | None = None, error: str | None = None, status: int = 200):
	"""Render the admin_lists page for list manipulation"""
	with runtime.connect() as connection:
		lists = runtime.shared_lists.all_lists(connection)
		if runtime.SETTINGS.is_local:
			visible_ids = {row["id"] for row in runtime.shared_lists.lists_for_user(connection, runtime.current_user_id())}
			lists = [item for item in lists if item["id"] in visible_ids]
		users = runtime.auth.list_users(connection)
	for item in lists:
		member_ids = {member["id"] for member in item["members"]}
		item["available"] = [user for user in users if user["id"] not in member_ids and not user["disabled"]]
	assigned = {member["id"] for item in lists for member in item["members"]}
	unassigned = [user for user in users if user["id"] not in assigned and not user["disabled"]]
	return render_template(
		"admin_lists.html", csrf_token=session["csrf_token"], lists=lists, unassigned=unassigned, max_urls=runtime.MAX_URLS,
		accounts_enabled=not runtime.SETTINGS.is_local, message=message, error=error,
	), status


def list_action(action, success_message: str):
	"""Run a list change; a refused change is reported on the page instead of crashing."""
	runtime.require_accounts()
	runtime.require_admin()
	try:
		with runtime.connect() as connection:
			action(connection)
	except ValueError as problem:
		return runtime.render_admin_lists(error=str(problem), status=400)
	return redirect(url_for("admin_lists", message=success_message))


@runtime.app.get("/admin/lists")
def admin_lists():
	"""Block non-admins from reaching the list manipulation page"""
	runtime.require_admin()
	return runtime.render_admin_lists(message=request.args.get("message"))


@runtime.app.post("/admin/lists/create")
def admin_create_list():
	"""Create a new list"""
	return runtime.list_action(lambda connection: runtime.shared_lists.create_list(connection, request.form.get("name", "")), "List created.")


@runtime.app.post("/admin/lists/<int:list_id>/delete")
def admin_delete_list(list_id: int):
	"""Delete a list """
	return runtime.list_action(lambda connection: runtime.shared_lists.delete_list(connection, list_id), "List deleted.")


@runtime.app.post("/admin/lists/<int:list_id>/limit")
def admin_set_list_limit(list_id: int):
	runtime.require_admin()
	if list_id > 9223372036854775807:
		abort(404)
	try:
		with runtime.connect() as connection:
			connection.execute("BEGIN IMMEDIATE")
			if runtime.SETTINGS.is_local and not connection.execute(
				"SELECT 1 FROM list_members WHERE list_id = ? AND user_id = ?", (list_id, runtime.current_user_id())
			).fetchone():
				abort(404, description="List was not found.")
			runtime.shared_lists.set_product_limit(connection, list_id, request.form.get("max_products", "").strip())
	except ValueError as problem:
		return runtime.render_admin_lists(error=str(problem), status=400)
	return redirect(url_for("admin_lists", message="List item limit updated."))


def valid_list_editor_id(value: str) -> bool:
	return value.isascii() and value.isdigit() and len(value) <= 19 and int(value) <= 9223372036854775807


def selected_list_product_ids(action: str) -> list[int]:
	selected = request.form.getlist("product_ids")
	if any(not runtime.valid_list_editor_id(value) for value in selected):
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
		if not runtime.valid_list_editor_id(destination):
			raise ValueError("Choose a valid destination list.")
		destination_id = int(destination)
		product_ids = runtime.selected_list_product_ids(action)
		with ExitStack() as stack:
			for lock_id in sorted({list_id, destination_id}):
				stack.enter_context(runtime.list_scan_lock_for(lock_id))
			runtime.shared_lists.transfer_products(connection, list_id, destination_id, product_ids, max_products=runtime.MAX_URLS, copy=copy)
			connection.commit()

	return runtime.list_action(transfer, f"Items {'copied' if copy else 'moved'} with their price history.")


@runtime.app.post("/admin/lists/<int:list_id>/move")
def admin_move_list_products(list_id: int):
	return runtime.transfer_list_products(list_id, copy=False)


@runtime.app.post("/admin/lists/<int:list_id>/copy")
def admin_copy_list_products(list_id: int):
	return runtime.transfer_list_products(list_id, copy=True)


@runtime.app.post("/admin/lists/<int:list_id>/items/delete")
def admin_delete_list_products(list_id: int):
	runtime.require_admin()
	if list_id > 9223372036854775807:
		abort(404)
	try:
		product_ids = runtime.selected_list_product_ids("delete")
	except ValueError as problem:
		return runtime.render_admin_lists(error=str(problem), status=400)
	with runtime.list_scan_lock_for(list_id), runtime.connect() as connection:
		connection.execute("BEGIN IMMEDIATE")
		if runtime.SETTINGS.is_local and not connection.execute(
			"SELECT 1 FROM list_members WHERE list_id = ? AND user_id = ?", (list_id, runtime.current_user_id())
		).fetchone():
			abort(404, description="List was not found.")
		result = connection.executemany(
			"DELETE FROM products WHERE id = ? AND list_id = ?", ((product_id, list_id) for product_id in product_ids)
		)
		if result.rowcount != len(product_ids):
			abort(404, description="One or more selected items were not found in this list.")
	count = len(product_ids)
	return redirect(url_for("admin_lists", message=f"Deleted {count} item{'s' if count != 1 else ''} and their price history."))


@runtime.app.post("/admin/lists/<int:list_id>/members/add")
def admin_add_list_member(list_id: int):
	user_id = request.form.get("user_id", "")
	return runtime.list_action(
		lambda connection: runtime.shared_lists.add_member(connection, list_id, int(user_id) if user_id.isdigit() else 0), "User added to the list.",
	)


@runtime.app.post("/admin/lists/<int:list_id>/members/<int:user_id>/remove")
def admin_remove_list_member(list_id: int, user_id: int):
	"""Remove a member from a list"""
	return runtime.list_action(lambda connection: runtime.shared_lists.remove_member(connection, list_id, user_id), "User removed from the list.")


def render_schedules(message: str | None = None, error: str | None = None, status: int = 200):
	"""Render the schedules page"""
	with runtime.connect() as connection:
		lists = connection.execute("SELECT id, name FROM lists ORDER BY name COLLATE NOCASE").fetchall()
		entries = connection.execute("""
			SELECT s.*, l.name AS list_name, u.username AS creator
			FROM scan_schedules s JOIN lists l ON l.id = s.list_id
			JOIN users u ON u.id = s.created_by ORDER BY l.name COLLATE NOCASE, s.start_at, s.id
		""").fetchall()
	return render_template(
		"admin_schedules.html", csrf_token=session["csrf_token"], lists=lists,
		schedules=entries, message=message, error=error, accounts_enabled=not runtime.SETTINGS.is_local,
		scheduled_scan_multithreading=runtime.scheduled_scan_multithreading_enabled(),
	), status


@runtime.app.get("/admin/schedules")
def admin_schedules():
	"""Redirect to the schedules page only if admin"""
	runtime.require_admin()
	return runtime.render_schedules(message=request.args.get("message"))


@runtime.app.post("/admin/schedules/multithreading")
def admin_set_scheduled_scan_multithreading():
	runtime.require_admin()
	enabled = request.form.get("enabled") == "1"
	runtime.set_scheduled_scan_multithreading(enabled)
	message = "Scheduled scan concurrency enabled." if enabled else "Scheduled scan concurrency disabled."
	return redirect(url_for("admin_schedules", message=message))


@runtime.app.post("/admin/schedules/create")
def admin_create_schedule():
	"""Create a scheduled time to run a complete scan of the database"""
	runtime.require_admin()
	try:
		frequency, start_at = runtime.schedules.parse_schedule(request.form.get("frequency", ""), request.form.get("start_at", ""), runtime.utc_now())
		list_id = request.form.get("list_id", "")
		if not list_id.isdigit():
			raise ValueError("Choose a valid list.")
		with runtime.connect() as connection:
			if not connection.execute("SELECT 1 FROM lists WHERE id = ?", (int(list_id),)).fetchone():
				raise ValueError("Choose a valid list.")
			connection.execute(
				"INSERT INTO scan_schedules (list_id, created_by, start_at, frequency, force) VALUES (?, ?, ?, ?, ?)",
				(int(list_id), runtime.current_user_id(), start_at, frequency, int(request.form.get("force") == "1")),
			)
	except ValueError as error:
		return runtime.render_schedules(error=str(error), status=400)
	return redirect(url_for("admin_schedules", message="Schedule created."))


@runtime.app.post("/admin/schedules/<int:schedule_id>/<action>")
def admin_change_schedule(schedule_id: int, action: str):
	"""Edit a scheduled database scan and change its parameters"""
	runtime.require_admin()
	if action not in {"enable", "disable", "delete"}:
		abort(404)
	with runtime.connect() as connection:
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
