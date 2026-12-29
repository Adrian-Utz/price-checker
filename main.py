from app.runtime import enforce_startup_requirements
from app.runtime import serve
from app.runtime import start_background_tasks
from app.runtime import register_server
from app.runtime import run_cli_command
from app.runtime import app
from app.runtime import SETTINGS

"""
Main entry point into the program. 

Last Update: 12/24/2026
Written on: 7/27/2026
Written by: AJ Utz
"""

if __name__ != "__main__":
    enforce_startup_requirements()

if __name__ == "__main__":
    import sys
    if sys.argv[1:] == ["cli"]:
        from app.cli import launch_admin_console

        enforce_startup_requirements()
        try:
            launch_admin_console()
        except (OSError, RuntimeError) as error:
            print(f"Could not open admin console: {error}", file=sys.stderr)
        serve(app, SETTINGS, on_ready=start_background_tasks, on_server=register_server)
    elif sys.argv[1:] == ["--admin-console"]:
        from app.cli import admin_console

        admin_console()
    elif len(sys.argv) > 1:
        run_cli_command(sys.argv[1], sys.argv[2:])
    else:
        enforce_startup_requirements()
        serve(app, SETTINGS, on_ready=start_background_tasks, on_server=register_server)
