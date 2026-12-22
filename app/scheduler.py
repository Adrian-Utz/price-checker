from __future__ import annotations

from datetime import datetime, timezone
import sqlite3
import threading
import time

from app import runtime

"""
Schedules API runs at a certain time in UTC

Last Update: 12/9/2026
Written on: 7/27/2026
Written by: AJ Utz
"""

def run_scheduled_scans() -> None:
	"""Scan every enabled account once, skipping anyone already scanned today. Each scan keeps the per-user lock and API budget."""
	if not runtime.provider_ready(runtime.api_provider()):
		print("Scheduled scan skipped: the API provider is not set up.")
		return
	with runtime.connect() as connection:
		if runtime.SETTINGS.is_local:
			user_ids = [runtime.local_user_id(connection)]
		else:
			user_ids = [row["id"] for row in connection.execute(
				"SELECT id FROM users WHERE disabled = 0 AND username != ? AND password_hash != ? ORDER BY id",
				(runtime.LOCAL_USERNAME, runtime.UNUSABLE_PASSWORD_HASH),
			)]
	for user_id in user_ids:
		try:
			with runtime.scheduled_scan_gate.scheduled_scan():
				lock = runtime.scan_lock_for(user_id)
				if not lock.acquire(blocking=False):
					continue
				try:
					override = runtime.user_has_dev_access(user_id)
					if runtime.scan_allowed(user_id, override=override):
						runtime.run_scan(user_id, override=override, scheduled=True)
				finally:
					lock.release()
		except Exception as error: #One account's failure shouldn't skip everyone else
			print(f"Scheduled scan failed for user {user_id}: {error}")


def run_list_schedule(schedule: sqlite3.Row, occurrence: str) -> None:
	"""Set up a schedule for list checks. """
	status, detail = "skipped", None #Initiate default status and detail
	try:
		with runtime.connect() as connection:
			active = connection.execute(
				"SELECT 1 FROM scan_schedules WHERE id = ? AND enabled = 1 AND list_id = ? AND created_by = ? AND generation = ?",
				(schedule["id"], schedule["list_id"], schedule["created_by"], schedule["generation"]),
			).fetchone()
		if not active:
			return
		with runtime.scheduled_scan_gate.scheduled_scan():
			#Acquire locks only after the gate has drained user-triggered API work.
			with runtime.scan_lock_for(schedule["created_by"]), runtime.list_scan_lock_for(schedule["list_id"]):
				with runtime.connect() as connection:
					active = connection.execute(
						"SELECT 1 FROM scan_schedules WHERE id = ? AND enabled = 1 AND list_id = ? AND created_by = ? AND generation = ?",
						(schedule["id"], schedule["list_id"], schedule["created_by"], schedule["generation"]),
					).fetchone()
					if not active:
						return
					connection.execute(
						"UPDATE scan_schedules SET last_status = 'running' WHERE id = ? AND last_occurrence = ?",
						(schedule["id"], occurrence),
					)
					creator = connection.execute("SELECT role, disabled FROM users WHERE id = ?", (schedule["created_by"],)).fetchone()
					products = connection.execute(
						"SELECT p.*, ? AS charge_user_id FROM products p WHERE p.list_id = ? ORDER BY p.id",
						(schedule["created_by"], schedule["list_id"]),
					).fetchall()
				if creator is None or creator["disabled"] or creator["role"] not in runtime.ADMIN_ROLES:
					detail = "The schedule creator is no longer an active administrator."
				elif not runtime.provider_ready("auto"):
					detail = "No API provider is set up."
				else:
					finished = runtime.scan_products(
						products, force=bool(schedule["force"]), cache_is_fresh=runtime.cache_is_fresh,
						min_delay_seconds=runtime.MIN_DELAY_SECONDS,
						refresh_product=lambda product: runtime.refresh_product(
							product, bypass_limits=bool(schedule["force"]), scheduled=True,
						),
						max_workers=runtime.scheduled_scan_worker_count(),
					)
					status = "completed" if finished else "stopped"
					detail = "Scan processed; check individual products for fetch errors." if finished else "Daily API budget exhausted."
	except Exception as error:
		#Exeption handling
		status, detail = "failed", str(error)
		print(f"Scheduled list scan {schedule['id']} failed: {error}")
	# Update the schedule's last status and detail in the database
	with runtime.connect() as connection:
		connection.execute(
			"UPDATE scan_schedules SET last_status = ?, last_detail = ? WHERE id = ? AND last_occurrence = ?",
			(status, detail, schedule["id"], occurrence),
		)


def dispatch_list_schedules(now: datetime) -> None:
	"""Claim only the current UTC minute; missed occurrences are never replayed."""
	occurrence = now.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M")
	with runtime.connect() as connection:
		entries = connection.execute("SELECT * FROM scan_schedules WHERE enabled = 1").fetchall()
	for entry in entries:
		if not runtime.schedules.due(entry, now):
			continue
		with runtime.connect() as connection:
			result = connection.execute(
				"""UPDATE scan_schedules SET last_occurrence = ?, last_status = 'queued', last_detail = NULL
				WHERE id = ? AND enabled = 1 AND generation = ? AND (last_occurrence IS NULL OR last_occurrence < ?)""",
				(occurrence, entry["id"], entry["generation"], occurrence),
			)
		if result.rowcount:
			runtime.scheduled_list_queue.put((entry, occurrence))


def start_list_scheduler() -> None:
	"""This function initializes the list scheduler by setting the last status of running and queued scans to 'interupted' and providing a loop to periodically dispatch list schedules"""
	#Connect to database and update the last status of running and queued scans
	with runtime.connect() as connection:
		connection.execute("UPDATE scan_schedules SET last_status = 'interrupted', last_detail = 'The server stopped before this scan finished.' WHERE last_status IN ('running', 'queued')")

	def worker() -> None:
		"""Continuously retrieve and process scheduled list scans from a queue
		It then runs the run_list_schedule function for each scan and handles exceptions"""
		while True:
			#Retrieve a scheduled list scan from the queue
			entry, occurrence = runtime.scheduled_list_queue.get()
			try:
				#Run the list schedule
				runtime.run_list_schedule(entry, occurrence)
			except Exception as error:
				#Print an error message if the scan could not update its status
				print(f"Scheduled list scan {entry['id']} could not update its status: {error}")
			finally:
				#Mark the task as done in queue
				runtime.scheduled_list_queue.task_done()

	def loop() -> None:
		"""Periodically dispatches list schedules by calling the 'dispatch_list_schedules'
		with the current UTC time. It handles any exceptions that occur durring dispatch."""
		while True:
			try:
				# Dispatch list schedules
				runtime.dispatch_list_schedules(runtime.utc_now())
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
	threading.Thread(target=runtime.check_for_update_background, daemon=True).start()
	runtime.start_scheduler(runtime.SETTINGS.scheduled_scan_hour, runtime.run_scheduled_scans)
	runtime.start_list_scheduler()
	if runtime.SETTINGS.open_browser:
		runtime.open_app_browser(runtime.SETTINGS.host, runtime.SETTINGS.port)
