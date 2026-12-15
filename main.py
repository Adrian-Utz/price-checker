from app.runtime import *

"""
Main entry point into the program. 

Last Update: 12/9/2026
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
