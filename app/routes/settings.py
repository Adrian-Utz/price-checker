from __future__ import annotations

from flask import abort
from flask import redirect
from flask import request
from flask import url_for

from app import runtime

"""
Contains Local mode mechanics and API provider preference

Last Update: 12/9/2026
Written on: 7/27/2026
Written by: AJ Utz
"""

@runtime.app.post("/shutdown")
def shutdown():
	"""Detect when the user closed the tab and shutdown the rest of the program"""
	if not runtime.SETTINGS.is_local:
		abort(404)
	if request.remote_addr not in {"127.0.0.1", "::1", "localhost", None}:
		abort(403)
	runtime.schedule_shutdown()
	return ("", 204)


@runtime.app.post("/settings/provider")
def set_api_provider():
	"""Let the admin choose which API provider fetch_product() should prefer."""
	runtime.require_admin()
	provider = request.form.get("provider", "").strip().lower()
	if provider not in runtime.API_PROVIDERS:
		return redirect(url_for("index", message="Choose a valid API provider."))
	content = runtime.update_env_setting(runtime.read_env_file_text(), "PRICE_CHECKER_API_PROVIDER", provider)
	runtime.save_env_file_text(content)
	return redirect(url_for("index", message=f"API provider set to {provider}."))


@runtime.app.post("/settings/env")
def save_env_file():
	"""Update the user's .env"""
	runtime.require_admin()
	if not runtime.edit_env or not runtime.SETTINGS.is_local:
		abort(403, description="Editing the .env file is disabled.")
	try:
		content = request.form.get("env_content", "")
		runtime.save_env_file_text(content)
		message = ".env updated successfully."
	except ValueError as error:
		message = str(error)
	return redirect(url_for("index", message=message))
