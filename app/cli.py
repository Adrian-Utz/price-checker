from __future__ import annotations

import os
import shlex
import shutil
import sqlite3
import subprocess
import sys

from app import runtime

""""
Responsible for CLI input from the owner.

Last Update: 12/9/2026
Written on: 7/27/2026
Written by: AJ Utz
"""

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
	password = runtime.read_new_password("Admin password")
	try:
		with runtime.connect() as connection:
			first_account = runtime.real_user_count(connection) == 0
			user_id = runtime.create_user(connection, username, password, "admin")
			if first_account:
				runtime.claim_local_data(connection, user_id) #An existing single-user watchlist moves to the first account
	except ValueError as problem:
		raise SystemExit(str(problem))
	print(f"Admin '{username}' created." + (" Existing watchlist data was assigned to this account." if first_account else ""))


def cli_reset_password(arguments: list[str]) -> None:
	"""Reset a users password through the CLI if needed. """
	username = (arguments[0] if arguments else input("Username: ")).strip()
	with runtime.connect() as connection:
		row = connection.execute("SELECT id FROM users WHERE username = ? AND username != 'local'", (username,)).fetchone()
		if row is None:
			#Username not found
			raise SystemExit(f"No account named '{username}'.")
		try:
			runtime.auth.set_password(connection, row["id"], runtime.read_new_password())
		except ValueError as problem:
			raise SystemExit(str(problem))
	print(f"Password reset for '{username}'. The account is unlocked and signed out everywhere.")


def cli_alert(arguments: list[str]) -> None:
	"""Post, list or remove server-wide alerts shown to every user."""
	action = arguments[0] if arguments else ""
	with runtime.connect() as connection:
		if action == "add" and len(arguments) > 1:
			try:
				alert_id = runtime.server_alerts.add_alert(connection, " ".join(arguments[1:]))
			except ValueError as problem:
				raise SystemExit(str(problem))
			print(f"Alert {alert_id} posted.")
		elif action == "list":
			rows = runtime.server_alerts.list_alerts(connection)
			for row in rows:
				print(f"{row['id']}: {row['message']}")
			if not rows:
				print("No alerts.")
		elif action == "remove" and len(arguments) == 2 and arguments[1].isdigit():
			if not runtime.server_alerts.remove_alert(connection, int(arguments[1])):
				raise SystemExit(f"No alert {arguments[1]}.")
			print(f"Alert {arguments[1]} removed.")
		elif action == "clear":
			print(f"Removed {runtime.server_alerts.clear_alerts(connection)} alert(s).")
		else:
			raise SystemExit('Usage: alert add "message" | alert list | alert remove <id> | alert clear')


def run_cli_command(command: str, arguments: list[str]) -> None:
	"""CLI commands that the person running the machine can use"""
	if command == "init-secret":
		path = runtime.create_secret_file(runtime.SETTINGS.data_dir)
		print(f"Secret ready at {path}")
	elif command == "backup":
		keep = int(arguments[0]) if arguments and arguments[0].isdigit() else 14
		print(f"Backup written to {runtime.backup_database(keep)}")
	elif command == "make-cert":
		if runtime.SETTINGS.tls != "selfsigned":
			raise SystemExit("Set PRICE_CHECKER_MODE=lan and PRICE_CHECKER_TLS=selfsigned first.")
		runtime.ensure_tls_files(runtime.SETTINGS, force=True)
		print(f"Certificate written to {runtime.SETTINGS.tls_cert}")
	elif command == "create-admin":
		runtime.cli_create_admin(arguments)
	elif command == "reset-password":
		runtime.cli_reset_password(arguments)
	elif command == "alert":
		runtime.cli_alert(arguments)
	else:
		raise SystemExit(f"Unknown command '{command}'. Available: init-secret, create-admin, reset-password, make-cert, backup, alert")


def specific_help_command(command: str, args: list) -> None:
	"""Specific CLI command descriptions"""
	if args == ["init-secret"]:
		print("Usage: \n" \
		"  init-secret // Create the session secret file if it does not already exist. \n" \
		"                 LAN and public mode require a persistent secret.")
	elif args == ["create-admin"]:
		print("Usage: \n" \
		"  create-admin [username] // Create an administrator; the first account takes admin ownership\n" \
		"                             of an existing local watchlist if applicable.")
	elif args == ["reset-password"]:
		print("Usage: \n" \
		"  reset-password [username] // Reset an account's password, unlock it, and sign it out everywhere.")
	elif args == ["make-cert"]:
		print("Usage: \n" \
		"  make-cert // Regenerate the LAN certificate and private key; restart the server afterward.")
	elif args == ["backup"]:
		print("Usage: \n" \
		"  backup [number] // Back up the database, keeping the newest `number` of backups (default 14).\n" \
		"                     Use a positive whole number. \n" \
		"                     Automatically keeps the newest backups, deletes the older ones.")
	elif args == ["alert"]:
		print("Usage: \n" \
		"  alert add [message] // Post a server-wide alert; messages are limited to 500 characters.\n" \
		"  alert list // List server-wide alerts and their IDs.\n" \
		"  alert remove <id> // Remove the alert with the given ID.\n" \
		"  alert clear // Remove all server-wide alerts and restart IDs at 1.")
	else:
		print("Command not found.")


def admin_console() -> None:
	"""Run existing administrative commands until the console is closed."""
	print("Price Checker admin console. Type help or ? for commands, or exit to close this console.")
	while True:
		try:
			line = input("price-checker> ")
		except (EOFError, KeyboardInterrupt):
			print()
			return
		try:
			parts = shlex.split(line)
		except ValueError as error:
			print(f"Invalid command: {error}", file=sys.stderr)
			continue
		if not parts:
			continue
		if parts == ["exit"] or parts == ["quit"]:
			return
		if parts == ["help"] or parts == ["?"]:
			print("Commands: init-secret, create-admin, reset-password, make-cert, backup, alert")
			print('Example: alert add "Maintenance tonight"')
			continue
		if parts[0] in ("help", "?"):
			specific_help_command(parts[0], parts[1:])
			continue
		try:
			run_cli_command(parts[0], parts[1:])
		except SystemExit as error:
			if error.code:
				print(error.code, file=sys.stderr)
		except KeyboardInterrupt:
			print("\nCommand cancelled.", file=sys.stderr)
		except (OSError, sqlite3.Error, ValueError) as error:
			print(f"Command failed: {error}", file=sys.stderr)


def launch_admin_console() -> None:
	"""Open the console with the same Python, working directory and environment."""
	command = [sys.executable, str(runtime.ROOT / "main.py"), "--admin-console"]
	if sys.platform == "win32":
		subprocess.Popen(command, cwd=runtime.ROOT, creationflags=subprocess.CREATE_NEW_CONSOLE)
	elif sys.platform == "darwin":
		_launch_macos_console(command)
	elif sys.platform.startswith("linux"):
		if not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
			raise RuntimeError("A graphical desktop is required to open an admin terminal.")
		terminals = (
			("gnome-terminal", "--"),
			("konsole", "-e"),
			("xfce4-terminal", "-x"),
			("xterm", "-e"),
		)
		for name, separator in terminals:
			executable = shutil.which(name)
			if executable:
				process = subprocess.Popen([executable, separator, *command], cwd=runtime.ROOT)
				try:
					status = process.wait(timeout=1)
				except subprocess.TimeoutExpired:
					return
				if status:
					raise RuntimeError(f"{name} exited with status {status}.")
				return
		raise RuntimeError("Install gnome-terminal, konsole, xfce4-terminal or xterm and use a graphical desktop.")
	else:
		raise RuntimeError(f"Opening a terminal is not supported on {sys.platform}.")


def _launch_macos_console(command: list[str]) -> None:
	# Terminal.app does not inherit the launching process's environment. Transfer it
	# through a private local socket rather than exposing secrets in a shell command.
	import json
	import socket
	import tempfile
	import threading

	directory = tempfile.TemporaryDirectory(prefix="price-checker-console-", dir="/tmp")
	socket_path = os.path.join(directory.name, "env.sock")
	listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
	try:
		listener.bind(socket_path)
		listener.listen(1)
		listener.settimeout(30)
		bootstrap = (
			"import json,os,socket,sys;"
			"s=socket.socket(socket.AF_UNIX,socket.SOCK_STREAM);s.connect(sys.argv[1]);"
			"f=s.makefile('r');data=json.load(f);f.close();s.close();"
			"os.chdir(data['cwd']);os.execve(sys.argv[2],sys.argv[2:],data['env'])"
		)
		shell_command = shlex.join([sys.executable, "-c", bootstrap, socket_path, *command])
		script = 'tell application "Terminal" to do script ' + json.dumps(shell_command, ensure_ascii=False)
		try:
			result = subprocess.run(["osascript", "-e", script], capture_output=True, text=True, timeout=30)
		except subprocess.TimeoutExpired as error:
			raise RuntimeError("Terminal.app did not respond within 30 seconds.") from error
		if result.returncode:
			raise RuntimeError(f"Terminal.app: {result.stderr.strip()}")
	except BaseException:
		listener.close()
		directory.cleanup()
		raise

	def send_environment() -> None:
		try:
			with listener.accept()[0] as connection:
				connection.sendall(json.dumps({"cwd": str(runtime.ROOT), "env": dict(os.environ)}).encode())
		except OSError as error:
			print(f"Could not initialize admin console: {error}", file=sys.stderr)
		finally:
			listener.close()
			directory.cleanup()

	threading.Thread(target=send_environment, daemon=True).start()
