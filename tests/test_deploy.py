import dataclasses
import os
import re
import runpy
import sqlite3
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from app import runtime as main
from app import cli as admin_cli
from utils.database import backup_database, connect
from utils.users import create_user

ROOT = Path(__file__).resolve().parent.parent


def test_admin_console_runs_commands_and_recovers_from_errors(monkeypatch, capsys):
	commands = iter(['alert add "Maintenance tonight"', 'alert "', "unknown", "help", "exit"])
	monkeypatch.setattr("builtins.input", lambda prompt: next(commands))
	calls = []

	def run(command, arguments):
		calls.append((command, arguments))
		if command == "unknown":
			raise SystemExit("Unknown command")

	monkeypatch.setattr(admin_cli, "run_cli_command", run)
	admin_cli.admin_console()
	assert calls == [("alert", ["add", "Maintenance tonight"]), ("unknown", [])]
	output = capsys.readouterr()
	assert "Commands:" in output.out
	assert "Invalid command:" in output.err
	assert "Unknown command" in output.err


def test_admin_console_executes_real_commands(tmp_path):
	env = {key: value for key, value in os.environ.items() if not key.startswith("PRICE_CHECKER_")}
	env.update({
		"PRICE_CHECKER_MODE": "local",
		"PRICE_CHECKER_DATA_DIR": str(tmp_path),
		"PRICE_CHECKER_DB": str(tmp_path / "app.sqlite3"),
		"PRICE_CHECKER_DEV_DB": str(tmp_path / "dev.sqlite3"),
	})
	prefix = "import dotenv; dotenv.load_dotenv = lambda *a, **k: False; "
	bootstrap = "import runpy, sys; sys.argv = ['main.py', '--admin-console']; runpy.run_module('main', run_name='__main__')"
	result = subprocess.run(
		[sys.executable, "-c", prefix + bootstrap],
		cwd=ROOT, env=env, input='alert add "Maintenance tonight"\nalert list\nexit\n',
		capture_output=True, text=True, timeout=30,
	)
	assert result.returncode == 0, result.stderr
	assert "Maintenance tonight" in result.stdout
	with sqlite3.connect(tmp_path / "app.sqlite3") as connection:
		assert connection.execute("SELECT message FROM server_alerts").fetchone()[0] == "Maintenance tonight"


def test_cli_mode_starts_server_even_if_console_launch_fails(monkeypatch, capsys):
	calls = []
	monkeypatch.setattr(sys, "argv", ["main.py", "cli"])
	monkeypatch.setattr(main, "enforce_startup_requirements", lambda: calls.append("check"))

	def launch():
		calls.append("launch")
		raise OSError("no desktop")

	monkeypatch.setattr(admin_cli, "launch_admin_console", launch)
	monkeypatch.setattr(main, "serve", lambda *args, **kwargs: calls.append("serve"))
	runpy.run_path(str(ROOT / "main.py"), run_name="__main__")
	assert calls == ["check", "launch", "serve"]
	assert "no desktop" in capsys.readouterr().err


def test_cli_mode_checks_startup_before_launch(monkeypatch):
	monkeypatch.setattr(sys, "argv", ["main.py", "cli"])
	monkeypatch.setattr(main, "enforce_startup_requirements", lambda: (_ for _ in ()).throw(SystemExit("not configured")))
	monkeypatch.setattr(admin_cli, "launch_admin_console", lambda: pytest.fail("console launched"))
	with pytest.raises(SystemExit, match="not configured"):
		runpy.run_path(str(ROOT / "main.py"), run_name="__main__")


def test_linux_console_launch_uses_current_python_and_directory(monkeypatch):
	monkeypatch.setattr(admin_cli.sys, "platform", "linux")
	monkeypatch.setenv("DISPLAY", ":0")
	monkeypatch.setattr(admin_cli.shutil, "which", lambda name: "/usr/bin/xterm" if name == "xterm" else None)
	calls = []
	def launch(command, **kwargs):
		calls.append((command, kwargs))
		return SimpleNamespace(wait=lambda timeout: 0)
	monkeypatch.setattr(admin_cli.subprocess, "Popen", launch)
	admin_cli.launch_admin_console()
	assert calls == [(["/usr/bin/xterm", "-e", sys.executable, str(ROOT / "main.py"), "--admin-console"], {"cwd": ROOT})]


def test_linux_console_reports_missing_desktop(monkeypatch):
	monkeypatch.setattr(admin_cli.sys, "platform", "linux")
	monkeypatch.delenv("DISPLAY", raising=False)
	monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
	with pytest.raises(RuntimeError, match="graphical desktop"):
		admin_cli.launch_admin_console()


def test_windows_console_uses_new_console(monkeypatch):
	monkeypatch.setattr(admin_cli.sys, "platform", "win32")
	monkeypatch.setattr(admin_cli.subprocess, "CREATE_NEW_CONSOLE", 0x10, raising=False)
	calls = []
	monkeypatch.setattr(admin_cli.subprocess, "Popen", lambda command, **kwargs: calls.append((command, kwargs)))
	admin_cli.launch_admin_console()
	assert calls == [([sys.executable, str(ROOT / "main.py"), "--admin-console"], {"cwd": ROOT, "creationflags": 0x10})]


def test_macos_console_passes_environment_privately(monkeypatch):
	import json
	import socket
	import tempfile
	import threading

	calls = []
	class Listener:
		def bind(self, path): calls.append(("bind", path))
		def listen(self, count): pass
		def settimeout(self, timeout): pass
		def accept(self): return Connection(), None
		def close(self): pass
	class Connection:
		def __enter__(self): return self
		def __exit__(self, *args): pass
		def sendall(self, data): calls.append(("environment", json.loads(data)))
	class Directory:
		name = "/tmp/private-console"
		def cleanup(self): calls.append(("cleanup",))
	monkeypatch.setenv("PRICE_CHECKER_TEST_SECRET", "not-for-command-line")
	monkeypatch.setattr(socket, "AF_UNIX", 1, raising=False)
	monkeypatch.setattr(socket, "socket", lambda *args: Listener())
	monkeypatch.setattr(tempfile, "TemporaryDirectory", lambda **kwargs: Directory())
	monkeypatch.setattr(threading, "Thread", lambda target, daemon: SimpleNamespace(start=target))
	def run(command, **kwargs):
		calls.append(("osascript", command))
		return SimpleNamespace(returncode=0, stderr="")
	monkeypatch.setattr(admin_cli.subprocess, "run", run)
	admin_cli._launch_macos_console(["python", "main.py", "--admin-console"])
	script = next(call[1] for call in calls if call[0] == "osascript")
	payload = next(call[1] for call in calls if call[0] == "environment")
	assert "not-for-command-line" not in str(script)
	assert payload["env"]["PRICE_CHECKER_TEST_SECRET"] == "not-for-command-line"
	assert payload["cwd"] == str(ROOT)
	assert ("cleanup",) in calls


def test_backup_is_a_consistent_copy_and_old_ones_are_pruned(isolated_database):
	#This test ensures that the backup is a consistent copy and that old backups are pruned.
	with connect() as connection:
		create_user(connection, "alice", "correct horse battery")
	first = backup_database(keep=2)
	#Verify the backup is in the correct directory
	assert first.parent == isolated_database.parent / "backups"
	#Connect to the backup and verify the data
	with sqlite3.connect(first) as copy:
		assert copy.execute("SELECT COUNT(*) FROM users WHERE username = 'alice'").fetchone()[0] == 1
	copy.close() #Close the copy connection
	#Delete some older backups to simulate pruning
	for stamp in ("20200101-000000", "20200102-000000", "20200103-000000"):
		(first.parent / f"price_checker-{stamp}.sqlite3").write_bytes(b"")
	#Create another backup to simulate a new backup
	(first.parent / "pre-migration-v1.sqlite3").write_bytes(b"")
	backup_database(keep=2) # Take a new backup with keep=2
	#Verify that only the latest two backups remain
	scheduled = sorted(first.parent.glob("price_checker-*.sqlite3"))
	assert len(scheduled) == 2
	assert (first.parent / "pre-migration-v1.sqlite3").exists()


def test_backup_cli_command(isolated_database, capsys):
	#This test checks the backup CLI command and verifies if the output is as expected
	main.run_cli_command("backup", ["3"])
	#Assert that the backup written to the correct location
	assert "Backup written to" in capsys.readouterr().out


def test_entry_points_preserve_cli_and_startup_checks(tmp_path):
	env = {key: value for key, value in os.environ.items() if not key.startswith("PRICE_CHECKER_")}
	env.update({
		"PRICE_CHECKER_MODE": "lan",
		"PRICE_CHECKER_DATA_DIR": str(tmp_path),
		"PRICE_CHECKER_DB": str(tmp_path / "app.sqlite3"),
		"PRICE_CHECKER_DEV_DB": str(tmp_path / "dev.sqlite3"),
	})
	prefix = "import dotenv; dotenv.load_dotenv = lambda *a, **k: False; "
	cli = subprocess.run(
		[sys.executable, "-c", prefix + "import runpy, sys; sys.argv = ['main.py', 'alert', 'list']; runpy.run_module('main', run_name='__main__')"],
		cwd=ROOT, env=env, capture_output=True, text=True,
	)
	assert cli.returncode == 0, cli.stderr
	assert "No alerts." in cli.stdout
	startup = subprocess.run(
		[sys.executable, "-c", prefix + "import wsgi"],
		cwd=ROOT, env=env, capture_output=True, text=True,
	)
	assert startup.returncode != 0
	assert "Cannot start in lan mode" in startup.stderr


def test_wsgi_and_main_expose_same_app():
	import main as entrypoint
	import wsgi

	assert entrypoint.app is main.app is wsgi.app


@pytest.mark.parametrize("module", ["app.security", "app.routes.admin", "app.scheduler", "app.cli"])
def test_application_modules_can_be_imported_first(module, tmp_path):
	env = {key: value for key, value in os.environ.items() if not key.startswith("PRICE_CHECKER_")}
	env.update({
		"PRICE_CHECKER_MODE": "local",
		"PRICE_CHECKER_DATA_DIR": str(tmp_path),
		"PRICE_CHECKER_DB": str(tmp_path / "app.sqlite3"),
		"PRICE_CHECKER_DEV_DB": str(tmp_path / "dev.sqlite3"),
	})
	command = "import dotenv; dotenv.load_dotenv = lambda *a, **k: False; import importlib; importlib.import_module(" + repr(module) + ")"
	result = subprocess.run([sys.executable, "-c", command], cwd=ROOT, env=env, capture_output=True, text=True)
	assert result.returncode == 0, result.stderr


def test_public_mode_env_file_never_writes_blank_api_keys(monkeypatch, tmp_path):
	#This test ensures that the environment file never writes blank API keys when in public mode
	monkeypatch.setattr(main, "SETTINGS", dataclasses.replace(main.SETTINGS, mode="public"))
	monkeypatch.setattr(main, "ENV_FILE", tmp_path / "data" / ".env")
	monkeypatch.setattr(main, "load_dotenv", lambda *args, **kwargs: None)
	#Check if the environment file is empty when in public mode
	assert main.read_env_file_text() == ""
	#Update the environment file with a non-blanck API key
	main.save_env_file_text(main.update_env_setting(main.read_env_file_text(), "PRICE_CHECKER_API_PROVIDER", "serpapi"))
	#Verify that the environment file contains the updated API key
	assert (tmp_path / "data" / ".env").read_text().strip() == "PRICE_CHECKER_API_PROVIDER=serpapi"


def test_compose_file_keeps_app_private_and_requires_a_domain():
	#This test checks if the Docker Compose file keeps the application private and requires a domain
	compose = (ROOT / "docker-compose.yml").read_text()
	#Extract the application block form the Docker Compose file
	app_block = compose.split("  caddy:")[0]
	#Verify that the application block does not have public ports and contains required settings
	assert "ports:" not in app_block
	assert "DOMAIN:?" in compose 
	assert "PRICE_CHECKER_TRUSTED_PROXIES" in app_block
	assert "reverse_proxy app:5000" in (ROOT / "Caddyfile").read_text()


def test_dockerfile_runs_unprivileged_with_a_healthcheck():
	#This test checks if the Dockerfile runs unprivileged and has a healthcheck
	dockerfile = (ROOT / "Dockerfile").read_text()
	#Verify that the Dockerfile runs as the "app" user
	assert re.search(r"^USER app$", dockerfile, re.M)
	#Verify that Dockerfile has a healthcheck, contians the correct healthcheck URL
	assert "HEALTHCHECK" in dockerfile 
	assert "/healthz" in dockerfile
	#Verify that Dockerfile has a volumen definitio and sets the PRICE_CHECKER_DATA_DIR
	assert "VOLUME /data" in dockerfile 
	assert "PRICE_CHECKER_DATA_DIR=/data" in dockerfile
	assert '"wsgi:app"' in dockerfile


def test_dockerignore_keeps_secrets_out_but_ships_what_the_image_needs():
	#This test checks if the .dockerignore file keeps secrets out but ships what the image needs
	patterns = (ROOT / ".dockerignore").read_text().split()
	for secret in (".env", "secret_key", "*.sqlite3"):
		assert secret in patterns
	for needed in ("docker", "wsgi.py", "gunicorn.conf.py", "requirements.txt", "utils", "templates", "static"):
		assert needed not in patterns


def test_entrypoint_line_endings_are_normalized_for_linux():
	#This test checks if the entrypoint line endings are normalized for Linux.
	# Windows checkouts may use CRLF, which would break the #! line inside the container.
	assert "eol=lf" in (ROOT / ".gitattributes").read_text()
	assert "s/\\r$//" in (ROOT / "Dockerfile").read_text()


def test_env_example_has_no_real_secrets_and_lists_required_settings():
	#This test checks if the .env.example file has no real secrets and lists required settings.
	text = (ROOT / ".env.example").read_text()
	#Verify that the .env.example file has the correct domain and daily API calls setting
	assert "DOMAIN=" in text 
	assert "PRICE_CHECKER_USER_DAILY_API_CALLS" in text
	# Verify that the .env.example file contains valid placeholder for the API key
	assert re.search(r"^SERPAPI_API_KEY=$", text, re.M)


def test_env_example_mode_examples_are_commented_out_and_valid():
	#This test checks if the .env.example mode examples are commented out and valid
	text = (ROOT / ".env.example").read_text()
	#verify that the .env.example file does not have uncommented mode settings
	assert not re.search(r"^PRICE_CHECKER_(MODE|TLS|ALLOWED_HOSTS|DATA_DIR|TRUSTED_PROXIES)=", text, re.M)
	#Verify that each uncommented mode block must load without errors
	for mode in ("local", "lan", "public"):
		assert f"# PRICE_CHECKER_MODE={mode}" in text
	# Each uncommented mode block must load without errors.
	from utils.config import load_settings
	for mode, extra in (("lan", {"PRICE_CHECKER_TLS": "selfsigned"}), ("public", {"PRICE_CHECKER_ALLOWED_HOSTS": "prices.example.com"}), ("local", {})):
		assert load_settings({"PRICE_CHECKER_MODE": mode, **extra}).mode == mode


def test_gunicorn_conf_loads_and_uses_one_worker(monkeypatch):
	#This test checks if the GUnicorn config loads and uses one worker
	import importlib.util
	#load the Gunicorn config file
	spec = importlib.util.spec_from_file_location("gunicorn_conf_under_test", ROOT / "gunicorn.conf.py")
	module = importlib.util.module_from_spec(spec)
	spec.loader.exec_module(module)
	#Verify that the Gunicorn config uses one worker and a thread workerclass
	assert module.workers == 1 
	assert module.worker_class == "gthread" 
	assert callable(module.post_worker_init)
