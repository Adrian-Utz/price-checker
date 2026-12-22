from __future__ import annotations

from collections import deque
from collections.abc import Generator
from contextlib import contextmanager
import threading

"""
FIFO gate for running multiple scheduled scans at once.

Last Update: 12/22/2026
Written on: 12/12/2026
Written by: AJ Utz
"""

class ScheduledScanBusy(RuntimeError):
	"""Raised when a user-triggered provider request overlaps a scheduled scan."""


class ScheduledScanGate:
	def __init__(self) -> None:
		self._condition = threading.Condition()
		self._active_users = 0
		self._scheduled_tickets: deque[object] = deque()
		self._scheduled_active = False
		self._local = threading.local()

	@contextmanager
	def user_operation(self) -> Generator[None, None, None]:
		depth = getattr(self._local, "user_depth", 0)
		if depth:
			self._local.user_depth = depth + 1
			try:
				yield
			finally:
				self._local.user_depth -= 1
			return

		with self._condition:
			if self._scheduled_active or self._scheduled_tickets:
				raise ScheduledScanBusy
			self._active_users += 1
			self._local.user_depth = 1
		try:
			yield
		finally:
			with self._condition:
				self._active_users -= 1
				self._local.user_depth = 0
				self._condition.notify_all()

	@contextmanager
	def scheduled_scan(self) -> Generator[None, None, None]:
		ticket = object()
		with self._condition:
			self._scheduled_tickets.append(ticket)
			self._condition.notify_all()
			try:
				self._condition.wait_for(
					lambda: (
						not self._scheduled_active
						and self._active_users == 0
						and self._scheduled_tickets[0] is ticket
					)
				)
			except BaseException:
				self._scheduled_tickets.remove(ticket)
				self._condition.notify_all()
				raise
			self._scheduled_active = True
			self._scheduled_tickets.popleft()
		try:
			yield
		finally:
			with self._condition:
				self._scheduled_active = False
				self._condition.notify_all()

	@contextmanager
	def scheduled_operation(self) -> Generator[None, None, None]:
		with self._condition:
			if not self._scheduled_active:
				raise RuntimeError("Scheduled provider work requires an active scheduled scan.")
		yield
