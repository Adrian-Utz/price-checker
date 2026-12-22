import threading
import time

import pytest

from utils.scan_gate import ScheduledScanBusy, ScheduledScanGate
from utils.scanner import scan_products


def test_scheduled_scan_drains_active_calls_and_rejects_new_calls():
	"""Test for active scan draining and rejection of new calls during a scheduled scan"""
	gate = ScheduledScanGate()
	user_started = threading.Event()
	release_user = threading.Event()
	scheduled_started = threading.Event()

	def user_operation():
		with gate.user_operation():
			user_started.set()
			release_user.wait(timeout=2)

	def scheduled_operation():
		with gate.scheduled_scan():
			with gate.scheduled_operation():
				scheduled_started.set()

	user_thread = threading.Thread(target=user_operation)
	scheduled_thread = threading.Thread(target=scheduled_operation)
	user_thread.start()
	assert user_started.wait(timeout=1)
	scheduled_thread.start()

	try:
		deadline = time.monotonic() + 2
		while time.monotonic() < deadline:
			try:
				with gate.user_operation():
					pass
			except ScheduledScanBusy:
				break
			time.sleep(0.005)
		else:
			pytest.fail("The scheduled scan did not close the gate to new API calls.")
		assert not scheduled_started.wait(timeout=0.05)
	finally:
		release_user.set()
		user_thread.join(timeout=2)
		scheduled_thread.join(timeout=2)

	assert not user_thread.is_alive()
	assert not scheduled_thread.is_alive()
	assert scheduled_started.is_set()


def test_scheduled_scans_run_in_arrival_order():
	gate = ScheduledScanGate()
	order = []

	def scheduled_operation(name):
		with gate.scheduled_scan():
			order.append(name)

	first = threading.Thread(target=scheduled_operation, args=("first",))
	second = threading.Thread(target=scheduled_operation, args=("second",))
	with gate.scheduled_scan():
		first.start()
		deadline = time.monotonic() + 2
		while time.monotonic() < deadline:
			with gate._condition:
				if len(gate._scheduled_tickets) == 1:
					break
			time.sleep(0.005)
		else:
			pytest.fail("The first scheduled scan did not queue.")
		second.start()
		deadline = time.monotonic() + 2
		while time.monotonic() < deadline:
			with gate._condition:
				if len(gate._scheduled_tickets) == 2:
					break
			time.sleep(0.005)
		else:
			pytest.fail("The second scheduled scan did not queue.")

	first.join(timeout=2)
	second.join(timeout=2)
	assert not first.is_alive()
	assert not second.is_alive()
	assert order == ["first", "second"]


def test_parallel_scanner_caps_workers_at_two_for_all_provider_values(monkeypatch):
	monkeypatch.setattr("utils.scanner.random.uniform", lambda *_: 0)
	monkeypatch.setattr("utils.scanner.time.sleep", lambda *_: None)
	providers = ["serpapi", "unwrangle", "apify", "auto"]
	products = [
		{"price": None, "error": None, "checked_at": None, "api_provider": provider}
		for provider in providers
	]
	barrier = threading.Barrier(2)
	lock = threading.Lock()
	active = 0
	maximum_active = 0
	seen_providers = []

	def refresh_product(product):
		nonlocal active, maximum_active
		with lock:
			active += 1
			maximum_active = max(maximum_active, active)
			seen_providers.append(product["api_provider"])
		try:
			try:
				barrier.wait(timeout=1)
			except threading.BrokenBarrierError:
				pass
		finally:
			with lock:
				active -= 1

	assert scan_products(
		products, force=True, cache_is_fresh=lambda _: False,
		min_delay_seconds=0, refresh_product=refresh_product, max_workers=8,
	)
	assert maximum_active == 2
	assert sorted(seen_providers) == sorted(providers)
