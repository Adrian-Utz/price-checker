import dataclasses
import time

import pytest

from app import runtime as main
from utils import lists
from utils.database import connect
from utils.users import create_user, local_user_id

URL = "https://www.walmart.com/ip/shared-widget/1"


@pytest.fixture
def team(monkeypatch):
	"""LAN app with an admin and two regular users; returns a client factory with ids and a shared list."""
	monkeypatch.setattr(main, "SETTINGS", dataclasses.replace(main.SETTINGS, mode="lan", auth_required=True, auto_shutdown=False))
	monkeypatch.setattr(main, "auto_server_shutdown", False)
	main.app.testing = True
	with connect() as connection:
		ids = {
			"root": create_user(connection, "root-admin", "correct horse battery", role="admin"),
			"alice": create_user(connection, "alice", "correct horse battery"),
			"bob": create_user(connection, "bob", "correct horse battery"),
			"carol": create_user(connection, "carol", "correct horse battery"),
		}
		shared = lists.create_list(connection, "Kitchen")
		lists.add_member(connection, shared, ids["alice"])
		lists.add_member(connection, shared, ids["bob"])
		product = connection.execute(
			"INSERT INTO products (list_id, user_id, url, source) VALUES (?, ?, ?, 'Walmart')", (shared, ids["root"], URL)
		).lastrowid

	def client_for(name):
		client = main.app.test_client()
		with client.session_transaction() as session:
			session.update(user_id=ids[name], sv=0, last_seen=int(time.time()))
		return client

	client_for.ids, client_for.list_id, client_for.product = ids, shared, product
	return client_for


def test_members_see_the_same_items_and_outsiders_do_not(team):
	assert "shared-widget" in team("alice").get("/").get_data(as_text=True)
	assert "shared-widget" in team("bob").get("/").get_data(as_text=True)
	assert "shared-widget" not in team("carol").get("/").get_data(as_text=True)
	assert team("carol").post(f"/item-provider/{team.product}", data={"provider": ""}).status_code == 404


def test_one_members_provider_change_is_seen_by_the_others(team):
	assert team("alice").post(f"/item-provider/{team.product}", data={"provider": "serpapi"}).status_code in (302, 200)
	with connect() as connection:
		assert connection.execute("SELECT api_provider FROM products WHERE id = ?", (team.product,)).fetchone()[0] == "serpapi"
	assert "API: serpapi" in team("bob").get("/").get_data(as_text=True)


def test_saved_stores_are_shared_within_a_list(team):
	team("alice").post("/stores/add", data={"retailer": "Walmart", "store_id": "4638", "list_id": str(team.list_id)})
	assert "Store 4638" in team("bob").get("/").get_data(as_text=True) or "4638" in team("bob").get("/").get_data(as_text=True)
	with connect() as connection:
		stores = connection.execute("SELECT list_id FROM stores").fetchall()
	assert [row[0] for row in stores] == [team.list_id]
	assert team("bob").post(f"/store/{team.product}", data={"store_id": "4638"}).status_code in (302, 200)
	with connect() as connection:
		assert connection.execute("SELECT store_id FROM products WHERE id = ?", (team.product,)).fetchone()[0] == "4638"


def test_scan_charges_the_member_who_runs_it(team, monkeypatch):
	monkeypatch.setattr(main, "MIN_DELAY_SECONDS", 0.0)
	monkeypatch.setattr(main, "DEVELOPER_MODE", False)
	monkeypatch.setattr(main, "fetch_product", lambda url, **kwargs: {"price": 2.0, "currency": "USD"})
	team("bob").post("/scan")
	with connect() as connection:
		assert connection.execute("SELECT COUNT(*) FROM scans WHERE user_id = ?", (team.ids["bob"],)).fetchone()[0] == 1
		assert connection.execute("SELECT COUNT(*) FROM scans WHERE user_id = ?", (team.ids["alice"],)).fetchone()[0] == 0


def test_only_admins_manage_lists(team):
	assert team("alice").get("/admin/lists").status_code == 403
	assert team("alice").post("/admin/lists/create", data={"name": "Mine"}).status_code == 403
	root = team("root")
	assert root.get("/admin/lists").status_code == 200
	root.post("/admin/lists/create", data={"name": "Garage"})
	root.post(f"/admin/lists/{team.list_id}/members/add", data={"user_id": str(team.ids["carol"])})
	assert "shared-widget" in team("carol").get("/").get_data(as_text=True)
	root.post(f"/admin/lists/{team.list_id}/members/{team.ids['carol']}/remove")
	assert "shared-widget" not in team("carol").get("/").get_data(as_text=True)


def test_admin_sets_per_list_limits_and_can_restore_default(team, monkeypatch):
	monkeypatch.setattr(main, "MAX_URLS", 2)
	root = team("root")
	path = f"/admin/lists/{team.list_id}/limit"
	assert team("alice").post(path, data={"max_products": "3"}).status_code == 403
	for value in ("0", "-1", "1.5", "9223372036854775808", "１２"):
		assert root.post(path, data={"max_products": value}).status_code == 400
	assert root.post(path, data={"max_products": "150"}).status_code == 302
	page = team("alice").get("/").get_data(as_text=True)
	assert 'aria-valuetext="1 of 150"' in page
	assert 'name="max_products" type="number"' in root.get("/admin/lists").get_data(as_text=True)
	for number in (2, 3):
		response = root.post("/add", data={"list_id": str(team.list_id), "url": f"https://www.walmart.com/ip/new/{number}"}, follow_redirects=True)
		assert "URL added" in response.get_data(as_text=True)
	assert root.post(path, data={"max_products": "1"}).status_code == 302
	response = root.post("/add", data={"list_id": str(team.list_id), "url": "https://www.walmart.com/ip/new/4"}, follow_redirects=True)
	assert "watchlist limit is 1" in response.get_data(as_text=True)
	assert root.post(path, data={"max_products": ""}).status_code == 302
	response = root.post("/add", data={"list_id": str(team.list_id), "url": "https://www.walmart.com/ip/new/4"}, follow_redirects=True)
	assert "watchlist limit is 2" in response.get_data(as_text=True)
	assert 'aria-valuetext="3 of 2"' in team("alice").get("/").get_data(as_text=True)
	with connect() as connection:
		assert connection.execute("SELECT max_products FROM lists WHERE id = ?", (team.list_id,)).fetchone()[0] is None
		assert connection.execute("SELECT COUNT(*) FROM products WHERE list_id = ?", (team.list_id,)).fetchone()[0] == 3


def test_list_limit_requires_csrf(team, monkeypatch):
	client = team("root")
	monkeypatch.setitem(main.app.config, "CSRF_ENABLED", True)
	path = f"/admin/lists/{team.list_id}/limit"
	assert client.post(path, data={"max_products": "3"}).status_code == 400
	client.get("/admin/lists")
	with client.session_transaction() as session:
		token = session["csrf_token"]
	assert client.post(path, data={"max_products": "3", "csrf_token": token}).status_code == 302


@pytest.mark.parametrize("operation", ["move", "copy"])
def test_transfer_uses_destination_limit(team, operation):
	with connect() as connection:
		destination = lists.create_list(connection, "Garage")
		lists.set_product_limit(connection, team.list_id, "5")
		lists.set_product_limit(connection, destination, "1")
		connection.execute("INSERT INTO products (list_id, url, source) VALUES (?, 'https://example.com/other', 'Walmart')", (destination,))
	root = team("root")
	path = f"/admin/lists/{team.list_id}/{operation}"
	data = {"destination_id": str(destination), "product_ids": str(team.product)}
	assert root.post(path, data=data).status_code == 400
	assert root.post(f"/admin/lists/{destination}/limit", data={"max_products": "2"}).status_code == 302
	assert root.post(path, data=data).status_code == 302
	with connect() as connection:
		assert connection.execute("SELECT COUNT(*) FROM products WHERE list_id = ?", (destination,)).fetchone()[0] == 2


def test_local_limit_editor_only_changes_visible_lists(monkeypatch):
	monkeypatch.setattr(main, "SETTINGS", dataclasses.replace(main.SETTINGS, mode="local", auto_shutdown=False))
	with connect() as connection:
		personal = lists.ensure_personal_list(connection, local_user_id(connection))
		other = lists.create_list(connection, "Other")
	client = main.app.test_client()
	assert client.post(f"/admin/lists/{other}/limit", data={"max_products": "3"}).status_code == 404
	assert client.post(f"/admin/lists/{personal}/limit", data={"max_products": "3"}).status_code == 302
	with connect() as connection:
		assert lists.product_limit(connection, personal, 100) == 3
		assert lists.product_limit(connection, other, 100) == 100


def test_pages_use_the_in_page_confirmation_not_browser_dialogs(team):
	"""A browser's "don't show more dialogs" option makes confirm() answer cancel, which blocked every delete."""
	script = main.app.test_client().get("/static/confirm.js")
	assert script.status_code == 200 and b"showModal" in script.data
	for path, user in (("/admin/lists", "root"), ("/", "alice"), ("/admin/users", "root")):
		page = team(user).get(path).get_data(as_text=True)
		assert "confirm.js" in page
		assert "confirm(" not in page and "alert(" not in page
	with connect() as connection:
		lists.create_list(connection, "Spare")
	assert 'data-confirm="Delete Spare?' in team("root").get("/admin/lists").get_data(as_text=True)


def test_a_list_with_items_cannot_be_deleted(team):
	response = team("root").post(f"/admin/lists/{team.list_id}/delete")
	assert response.status_code == 400
	with connect() as connection:
		assert connection.execute("SELECT COUNT(*) FROM lists WHERE id = ?", (team.list_id,)).fetchone()[0] == 1


@pytest.mark.parametrize("role", ["admin", "sub-admin"])
def test_list_editor_deletes_selected_items_and_history_for_admins(team, role, monkeypatch):
	with connect() as connection:
		editor = create_user(connection, f"{role}-editor", "correct horse battery", role=role)
		other = lists.create_list(connection, "Other")
		lists.add_member(connection, team.list_id, team.ids["root"])
		second = connection.execute(
			"INSERT INTO products (list_id, url, source) VALUES (?, 'https://example.com/second', 'Walmart')", (team.list_id,)
		).lastrowid
		unselected = connection.execute(
			"INSERT INTO products (list_id, url, source) VALUES (?, 'https://example.com/third', 'Walmart')", (team.list_id,)
		).lastrowid
		for product_id in (team.product, second, unselected):
			connection.execute(
				"INSERT INTO observations (product_id, price, status, observed_at) VALUES (?, 4.5, 'success', '2026-01-01')", (product_id,)
			)
	client = main.app.test_client()
	with client.session_transaction() as session:
		session.update(user_id=editor, sv=0, last_seen=int(time.time()))
	page = client.get("/admin/lists").get_data(as_text=True)
	assert "Edit items" in page
	assert "Delete selected items" in page
	assert f'name="product_ids" value="{team.product}"' in page
	assert "js/movelistitems.js" in page
	script = main.app.test_client().get("/static/js/movelistitems.js")
	script_text = script.get_data(as_text=True)
	script.close()
	assert "entire price history will be permanently deleted" in script_text
	assert f'formaction="/admin/lists/{team.list_id}/items/delete" formnovalidate' in page
	assert f"/remove/{team.product}" not in team("root").get("/").get_data(as_text=True)
	path = f"/admin/lists/{team.list_id}/items/delete"
	selection = [str(team.product), str(second)]
	assert team("alice").post(path, data={"product_ids": selection}).status_code == 403
	assert client.post(f"/admin/lists/{other}/items/delete", data={"product_ids": selection}).status_code == 404
	monkeypatch.setitem(main.app.config, "CSRF_ENABLED", True)
	assert client.post(path, data={"product_ids": selection}).status_code == 400
	with client.session_transaction() as session:
		token = session["csrf_token"]
	response = client.post(path, data={"csrf_token": token, "product_ids": selection}, follow_redirects=True)
	assert response.status_code == 200
	assert "Deleted 2 items and their price history." in response.get_data(as_text=True)
	with connect() as connection:
		for product_id in (team.product, second):
			assert connection.execute("SELECT COUNT(*) FROM products WHERE id = ?", (product_id,)).fetchone()[0] == 0
			assert connection.execute("SELECT COUNT(*) FROM observations WHERE product_id = ?", (product_id,)).fetchone()[0] == 0
		assert connection.execute("SELECT COUNT(*) FROM observations WHERE product_id = ?", (unselected,)).fetchone()[0] == 1
	assert client.post(path, data={"csrf_token": token, "product_ids": selection}).status_code == 404


def test_bulk_delete_rejects_empty_invalid_or_stale_selection_atomically(team):
	with connect() as connection:
		other = lists.create_list(connection, "Other")
		other_product = connection.execute(
			"INSERT INTO products (list_id, url, source) VALUES (?, 'https://example.com/other', 'Walmart')", (other,)
		).lastrowid
	path = f"/admin/lists/{team.list_id}/items/delete"
	client = team("root")
	for data in ({}, {"product_ids": "invalid"}, {"product_ids": "9223372036854775808"}):
		assert client.post(path, data=data).status_code == 400
	response = client.post(path, data={"product_ids": [str(team.product), str(other_product)]})
	assert response.status_code == 404
	with connect() as connection:
		assert connection.execute("SELECT COUNT(*) FROM products WHERE id IN (?, ?)", (team.product, other_product)).fetchone()[0] == 2


def test_list_editor_allows_deletion_with_only_one_list(team):
	with connect() as connection:
		connection.execute("DELETE FROM lists WHERE id != ?", (team.list_id,))
	client = team("root")
	page = client.get("/admin/lists").get_data(as_text=True)
	assert f'formaction="/admin/lists/{team.list_id}/items/delete" formnovalidate' in page
	assert "Move selected items" not in page
	assert client.post(
		f"/admin/lists/{team.list_id}/items/delete", data={"product_ids": str(team.product)}
	).status_code == 302
	with connect() as connection:
		assert connection.execute("SELECT COUNT(*) FROM products WHERE id = ?", (team.product,)).fetchone()[0] == 0


def test_local_list_editor_deletes_only_items_on_local_lists(monkeypatch):
	monkeypatch.setattr(main, "SETTINGS", dataclasses.replace(main.SETTINGS, mode="local", auto_shutdown=False))
	monkeypatch.setattr(main, "auto_server_shutdown", False)
	with connect() as connection:
		owner = local_user_id(connection)
		personal = lists.ensure_personal_list(connection, owner)
		product = connection.execute(
			"INSERT INTO products (list_id, user_id, url, source) VALUES (?, ?, ?, 'Walmart')", (personal, owner, URL)
		).lastrowid
		other = lists.create_list(connection, "Not local")
		other_product = connection.execute(
			"INSERT INTO products (list_id, url, source) VALUES (?, 'https://example.com/hidden', 'Walmart')", (other,)
		).lastrowid
	client = main.app.test_client()
	main_page = client.get("/").get_data(as_text=True)
	assert 'href="/admin/lists"' in main_page
	assert f"/remove/{product}" not in main_page
	page = client.get("/admin/lists").get_data(as_text=True)
	assert f'formaction="/admin/lists/{personal}/items/delete" formnovalidate' in page
	assert f'name="product_ids" value="{product}"' in page
	assert "Not local" not in page
	assert "Create a list" not in page
	assert client.post(f"/admin/lists/{other}/items/delete", data={"product_ids": str(other_product)}).status_code == 404
	assert client.post(f"/admin/lists/{personal}/items/delete", data={"product_ids": str(product)}).status_code == 302
	with connect() as connection:
		assert connection.execute("SELECT COUNT(*) FROM products WHERE id = ?", (product,)).fetchone()[0] == 0
		assert connection.execute("SELECT COUNT(*) FROM products WHERE id = ?", (other_product,)).fetchone()[0] == 1


def test_sub_admin_moves_products_with_history_and_stores(team):
	with connect() as connection:
		sub_admin = create_user(connection, "sub-admin", "correct horse battery", role="sub-admin")
		destination = lists.create_list(connection, "Garage")
		lists.add_member(connection, destination, team.ids["carol"])
		connection.execute("UPDATE products SET title = 'Widget', store_id = '4638' WHERE id = ?", (team.product,))
		connection.execute(
			"INSERT INTO stores (list_id, retailer, store_id, name, location) VALUES (?, 'Walmart', '4638', 'Original', 'Town')",
			(team.list_id,),
		)
		duplicate = connection.execute(
			"INSERT INTO products (list_id, url, source, store_id) VALUES (?, ?, 'Walmart', '4638')", (destination, URL)
		).lastrowid
		connection.execute(
			"INSERT INTO observations (product_id, price, status, observed_at) VALUES (?, 4.5, 'success', '2026-01-01')", (team.product,)
		)
	client = main.app.test_client()
	with client.session_transaction() as session:
		session.update(user_id=sub_admin, sv=0, last_seen=int(time.time()))
	page = client.get("/admin/lists").get_data(as_text=True)
	assert "Widget" in page and "Move selected items" in page
	assert 'data-members="carol"' in page
	assert team("alice").post(
		f"/admin/lists/{team.list_id}/move", data={"destination_id": str(destination), "product_ids": str(team.product)}
	).status_code == 403
	response = client.post(
		f"/admin/lists/{team.list_id}/move", data={"destination_id": str(destination), "product_ids": str(team.product)}, follow_redirects=True
	)
	assert response.status_code == 200
	assert "Items moved with their price history." in response.get_data(as_text=True)
	with connect() as connection:
		assert connection.execute("SELECT list_id FROM products WHERE id = ?", (team.product,)).fetchone()[0] == destination
		assert connection.execute("SELECT COUNT(*) FROM products WHERE id IN (?, ?)", (team.product, duplicate)).fetchone()[0] == 2
		assert connection.execute("SELECT price FROM observations WHERE product_id = ?", (team.product,)).fetchone()[0] == 4.5
		assert tuple(connection.execute("SELECT name, location FROM stores WHERE list_id = ?", (destination,)).fetchone()) == ("Original", "Town")
	assert "Widget" not in team("alice").get("/").get_data(as_text=True)
	assert "Widget" in team("carol").get("/").get_data(as_text=True)


def test_sub_admin_copies_items_and_full_history_without_changing_originals(team):
	with connect() as connection:
		sub_admin = create_user(connection, "sub-admin", "correct horse battery", role="sub-admin")
		destination = lists.create_list(connection, "Garage")
		lists.add_member(connection, destination, team.ids["carol"])
		connection.execute(
			"""UPDATE products SET title = 'Widget', store_id = '4638', price = 3.5, bulk_price = 3.0,
			   bulk_quantity = 2, currency = 'USD', checked_at = '2026-01-02', error = 'old error',
			   retailer_product_id = '123', api_provider = 'serpapi' WHERE id = ?""", (team.product,)
		)
		connection.execute(
			"INSERT INTO stores (list_id, retailer, store_id, name, location) VALUES (?, 'Walmart', '4638', 'Original', 'Town')",
			(team.list_id,),
		)
		connection.execute(
			"INSERT INTO products (list_id, url, source, store_id) VALUES (?, ?, 'Walmart', '4638')", (destination, URL)
		)
		second = connection.execute(
			"INSERT INTO products (list_id, url, title, source) VALUES (?, 'https://example.com/second', 'Second', 'Walmart')",
			(team.list_id,),
		).lastrowid
		connection.executemany(
			"""INSERT INTO observations (product_id, price, bulk_price, currency, title, status, error, observed_at)
			   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
			[(team.product, 3.5, 3.0, "USD", "Old title", "success", None, "2026-01-01"),
			 (team.product, None, None, None, "Failed", "error", "Unavailable", "2026-01-02")],
		)
	client = main.app.test_client()
	with client.session_transaction() as session:
		session.update(user_id=sub_admin, sv=0, last_seen=int(time.time()))
	page = client.get("/admin/lists").get_data(as_text=True)
	assert f'formaction="/admin/lists/{team.list_id}/copy"' in page
	assert "Copy selected items" in page
	data = {"destination_id": str(destination), "product_ids": [str(team.product), str(second)]}
	assert team("alice").post(f"/admin/lists/{team.list_id}/copy", data=data).status_code == 403
	response = client.post(f"/admin/lists/{team.list_id}/copy", data=data, follow_redirects=True)
	assert response.status_code == 200
	assert "Items copied with their price history." in response.get_data(as_text=True)
	with connect() as connection:
		original = dict(connection.execute("SELECT * FROM products WHERE id = ?", (team.product,)).fetchone())
		copies = connection.execute("SELECT * FROM products WHERE list_id = ? AND url = ? ORDER BY id", (destination, URL)).fetchall()
		assert len(copies) == 2
		assert connection.execute("SELECT COUNT(*) FROM products WHERE list_id = ? AND title = 'Second'", (destination,)).fetchone()[0] == 1
		assert connection.execute("SELECT list_id FROM products WHERE id = ?", (second,)).fetchone()[0] == team.list_id
		copied = dict(copies[-1])
		assert copied.pop("id") != original.pop("id")
		assert copied.pop("list_id") == destination
		assert original.pop("list_id") == team.list_id
		assert copied == original
		copied_id = copies[-1]["id"]
		fields = "price, bulk_price, currency, title, status, error, observed_at"
		original_history = [tuple(row) for row in connection.execute(f"SELECT {fields} FROM observations WHERE product_id = ? ORDER BY id", (team.product,))]
		copied_history = [tuple(row) for row in connection.execute(f"SELECT {fields} FROM observations WHERE product_id = ? ORDER BY id", (copied_id,))]
		assert original_history == copied_history and len(copied_history) == 2
		assert tuple(connection.execute("SELECT name, location FROM stores WHERE list_id = ?", (destination,)).fetchone()) == ("Original", "Town")
		connection.execute("DELETE FROM products WHERE id = ?", (team.product,))
		assert connection.execute("SELECT COUNT(*) FROM observations WHERE product_id = ?", (copied_id,)).fetchone()[0] == 2
	assert "Widget" in team("carol").get("/").get_data(as_text=True)


def test_copy_rejects_invalid_selection_and_capacity_without_changes(team, monkeypatch):
	with connect() as connection:
		destination = lists.create_list(connection, "Garage")
		other = connection.execute(
			"INSERT INTO products (list_id, url, source) VALUES (?, 'https://example.com/other', 'Walmart')", (destination,)
		).lastrowid
	path = f"/admin/lists/{team.list_id}/copy"
	client = team("root")
	for data in (
		{"destination_id": str(destination)},
		{"destination_id": str(team.list_id), "product_ids": str(team.product)},
		{"destination_id": "999999", "product_ids": str(team.product)},
		{"destination_id": str(destination), "product_ids": [str(team.product), str(other)]},
		{"destination_id": str(destination), "product_ids": "invalid"},
	):
		assert client.post(path, data=data).status_code == 400
	monkeypatch.setattr(main, "MAX_URLS", 1)
	response = client.post(path, data={"destination_id": str(destination), "product_ids": str(team.product)})
	assert response.status_code == 400
	assert "destination list cannot exceed 1 items" in response.get_data(as_text=True)
	with connect() as connection:
		assert connection.execute("SELECT COUNT(*) FROM products WHERE list_id = ?", (destination,)).fetchone()[0] == 1
		assert connection.execute("SELECT list_id FROM products WHERE id = ?", (team.product,)).fetchone()[0] == team.list_id


def test_copy_rolls_back_if_saved_store_missing(team):
	with connect() as connection:
		destination = lists.create_list(connection, "Garage")
		connection.execute("UPDATE products SET store_id = '111' WHERE id = ?", (team.product,))
		connection.execute(
			"INSERT INTO stores (list_id, retailer, store_id, name, location) VALUES (?, 'Walmart', '111', 'First', 'Town')",
			(team.list_id,),
		)
		second = connection.execute(
			"INSERT INTO products (list_id, url, source, store_id) VALUES (?, 'https://example.com/second', 'Walmart', '222')",
			(team.list_id,),
		).lastrowid
	response = team("root").post(
		f"/admin/lists/{team.list_id}/copy",
		data={"destination_id": str(destination), "product_ids": [str(team.product), str(second)]},
	)
	assert response.status_code == 400
	assert "Saved store 222 is missing" in response.get_data(as_text=True)
	with connect() as connection:
		assert connection.execute("SELECT COUNT(*) FROM stores WHERE list_id = ?", (destination,)).fetchone()[0] == 0
		assert connection.execute("SELECT COUNT(*) FROM products WHERE list_id = ?", (destination,)).fetchone()[0] == 0
		assert connection.execute("SELECT COUNT(*) FROM products WHERE list_id = ?", (team.list_id,)).fetchone()[0] == 2


def test_move_rejects_invalid_selection_and_full_destination(team, monkeypatch):
	with connect() as connection:
		destination = lists.create_list(connection, "Garage")
		other = connection.execute(
			"INSERT INTO products (list_id, url, source) VALUES (?, 'https://example.com/other', 'Walmart')", (destination,)
		).lastrowid
	root = team("root")
	for data in (
		{"destination_id": str(destination)},
		{"destination_id": str(team.list_id), "product_ids": str(team.product)},
		{"destination_id": "999999", "product_ids": str(team.product)},
		{"destination_id": str(destination), "product_ids": [str(team.product), str(other)]},
		{"destination_id": str(destination), "product_ids": "invalid"},
	):
		assert root.post(f"/admin/lists/{team.list_id}/move", data=data).status_code == 400
	monkeypatch.setattr(main, "MAX_URLS", 1)
	response = root.post(f"/admin/lists/{team.list_id}/move", data={"destination_id": str(destination), "product_ids": str(team.product)})
	assert response.status_code == 400
	assert "destination list cannot exceed 1 items" in response.get_data(as_text=True)
	with connect() as connection:
		assert connection.execute("SELECT list_id FROM products WHERE id = ?", (team.product,)).fetchone()[0] == team.list_id


def test_bulk_move_fills_destination_and_allows_source_deletion(team, monkeypatch):
	with connect() as connection:
		destination = lists.create_list(connection, "Garage")
		second = connection.execute(
			"INSERT INTO products (list_id, url, source) VALUES (?, 'https://example.com/second', 'Walmart')", (team.list_id,)
		).lastrowid
	monkeypatch.setattr(main, "MAX_URLS", 2)
	root = team("root")
	response = root.post(
		f"/admin/lists/{team.list_id}/move",
		data={"destination_id": str(destination), "product_ids": [str(team.product), str(second)]},
	)
	assert response.status_code == 302
	with connect() as connection:
		assert connection.execute("SELECT COUNT(*) FROM products WHERE list_id = ?", (destination,)).fetchone()[0] == 2
	page = root.get("/admin/lists").get_data(as_text=True)
	assert "memberships, saved stores, and schedules will also be deleted" in page
	assert root.post(f"/admin/lists/{team.list_id}/delete").status_code == 302


def test_move_rolls_back_store_copies_if_another_store_is_missing(team):
	with connect() as connection:
		destination = lists.create_list(connection, "Garage")
		connection.execute("UPDATE products SET store_id = '111' WHERE id = ?", (team.product,))
		connection.execute(
			"INSERT INTO stores (list_id, retailer, store_id, name, location) VALUES (?, 'Walmart', '111', 'First', 'Town')",
			(team.list_id,),
		)
		second = connection.execute(
			"INSERT INTO products (list_id, url, source, store_id) VALUES (?, 'https://example.com/second', 'Walmart', '222')",
			(team.list_id,),
		).lastrowid
	response = team("root").post(
		f"/admin/lists/{team.list_id}/move",
		data={"destination_id": str(destination), "product_ids": [str(team.product), str(second)]},
	)
	assert response.status_code == 400
	assert "Saved store 222 is missing" in response.get_data(as_text=True)
	with connect() as connection:
		assert connection.execute("SELECT COUNT(*) FROM stores WHERE list_id = ?", (destination,)).fetchone()[0] == 0
		assert connection.execute("SELECT COUNT(*) FROM products WHERE list_id = ?", (team.list_id,)).fetchone()[0] == 2


def test_move_reuses_destination_store_without_overwriting_it(team):
	with connect() as connection:
		destination = lists.create_list(connection, "Garage")
		connection.execute("UPDATE products SET store_id = '111' WHERE id = ?", (team.product,))
		for list_id, name in ((team.list_id, "Source"), (destination, "Destination")):
			connection.execute(
				"INSERT INTO stores (list_id, retailer, store_id, name, location) VALUES (?, 'Walmart', '111', ?, 'Town')",
				(list_id, name),
			)
	response = team("root").post(
		f"/admin/lists/{team.list_id}/move", data={"destination_id": str(destination), "product_ids": str(team.product)}
	)
	assert response.status_code == 302
	with connect() as connection:
		assert connection.execute("SELECT name FROM stores WHERE list_id = ?", (destination,)).fetchone()[0] == "Destination"


def test_move_allows_store_already_in_destination_if_missing_from_source(team):
	with connect() as connection:
		destination = lists.create_list(connection, "Garage")
		connection.execute("UPDATE products SET store_id = '111' WHERE id = ?", (team.product,))
		connection.execute(
			"INSERT INTO stores (list_id, retailer, store_id, name, location) VALUES (?, 'Walmart', '111', 'Destination', 'Town')",
			(destination,),
		)
	response = team("root").post(
		f"/admin/lists/{team.list_id}/move", data={"destination_id": str(destination), "product_ids": str(team.product)}
	)
	assert response.status_code == 302
	with connect() as connection:
		assert connection.execute("SELECT list_id FROM products WHERE id = ?", (team.product,)).fetchone()[0] == destination


def test_list_names_must_be_unique_and_members_must_be_real_users(team):
	with connect() as connection:
		with pytest.raises(ValueError):
			lists.create_list(connection, "kitchen")
		with pytest.raises(ValueError):
			lists.add_member(connection, team.list_id, 9999)


def test_list_filter_shows_one_list_or_all(team):
	with connect() as connection:
		other = lists.create_list(connection, "Garage")
		lists.add_member(connection, other, team.ids["alice"])
		connection.execute("INSERT INTO products (list_id, user_id, url, source) VALUES (?, ?, 'https://www.walmart.com/ip/garage-thing/2', 'Walmart')", (other, team.ids["root"]))
	alice = team("alice")
	both = alice.get("/").get_data(as_text=True)
	assert "shared-widget" in both 
	assert "garage-thing" in both 
	assert "All lists" in both
	kitchen = alice.get(f"/?list={team.list_id}").get_data(as_text=True)
	assert "shared-widget" in kitchen 
	assert "garage-thing" not in kitchen
	garage = alice.get(f"/?list={other}").get_data(as_text=True)
	assert "garage-thing" in garage 
	assert "shared-widget" not in garage
	assert "shared-widget" in alice.get("/?list=abc").get_data(as_text=True)


def test_list_filter_cannot_reach_lists_the_user_is_not_on(team):
	with connect() as connection:
		secret = lists.create_list(connection, "Secret")
		connection.execute("INSERT INTO products (list_id, user_id, url, source) VALUES (?, ?, 'https://www.walmart.com/ip/secret-thing/3', 'Walmart')", (secret, team.ids["root"]))
	body = team("alice").get(f"/?list={secret}").get_data(as_text=True)
	assert "secret-thing" not in body 
	assert "Secret" not in body


def test_watchlist_filter_is_visible_and_shows_only_assigned_lists(team):
	with connect() as connection:
		other = lists.create_list(connection, "Garage")
		lists.add_member(connection, other, team.ids["alice"])
		secret = lists.create_list(connection, "Secret")
	alice = team("alice")
	page = alice.get(f"/?list={other}").get_data(as_text=True)
	assert 'Filter watchlist by list</label>' in page
	assert '<option value="">All lists</option>' in page
	assert f'<option value="{team.list_id}" >Kitchen</option>' in page
	assert f'<option value="{other}" selected>Garage</option>' in page
	assert f'<option value="{secret}"' not in page
	assert 'id="list-filter"' in page
	assert "This list has no items yet." in page
	assert "Your watchlist is empty." not in page
	assert 'Filter watchlist by list</label>' in team("bob").get("/").get_data(as_text=True)


def test_admin_selects_destination_without_gaining_watchlist_access(team):
	with connect() as connection:
		garage = lists.create_list(connection, "Garage")
		lists.add_member(connection, garage, team.ids["bob"])
		lists.add_member(connection, team.list_id, team.ids["root"])
	root = team("root")
	assert '<option value="" disabled selected>Choose a list</option>' in root.get("/").get_data(as_text=True)
	page = root.get(f"/?list={team.list_id}").get_data(as_text=True)
	assert '<label for="add-target">Add to list</label>' in page
	assert f'<option value="{team.list_id}" selected>Kitchen</option>' in page
	assert f'<option value="{garage}" >Garage</option>' in page
	url = "https://www.walmart.com/ip/garage-new/4"
	response = root.post(f"/add?list={team.list_id}", data={"list_id": str(garage), "url": url}, follow_redirects=True)
	assert response.status_code == 200
	assert 'URL added.' in response.get_data(as_text=True)
	assert "You are not assigned to this list" in response.get_data(as_text=True)
	assert 'garage-new' not in response.get_data(as_text=True)
	assert f'<option value="{team.list_id}" selected>Kitchen</option>' in response.get_data(as_text=True)
	assert "garage-new" in team("bob").get(f"/?list={garage}").get_data(as_text=True)
	assert team("bob").post("/add", data={"list_id": str(garage), "url": url}).status_code == 403
	bad = root.post("/add", data={"list_id": "999999", "url": "https://www.walmart.com/ip/invalid/5"}, follow_redirects=True)
	assert "Choose a valid list." in bad.get_data(as_text=True)
	with connect() as connection:
		assert connection.execute("SELECT list_id FROM products WHERE url = ?", (url,)).fetchone()["list_id"] == garage
		assert connection.execute("SELECT COUNT(*) FROM products WHERE url LIKE '%/invalid/%'").fetchone()[0] == 0


def test_filter_does_not_change_scan_availability_or_product_quota(team, monkeypatch):
	import re
	with connect() as connection:
		empty = lists.create_list(connection, "Empty")
		lists.add_member(connection, empty, team.ids["alice"])
		connection.execute(
			"INSERT INTO products (list_id, user_id, url, source) VALUES (?, ?, 'https://www.walmart.com/ip/second/2', 'Walmart')",
			(team.list_id, team.ids["root"]),
		)
	monkeypatch.setattr(main, "scan_allowed", lambda user_id: True)
	monkeypatch.setattr(main, "provider_ready", lambda provider: True)
	page = team("alice").get(f"/?list={empty}").get_data(as_text=True)
	assert f'aria-label="Products tracked: Kitchen" aria-valuetext="2 of {main.MAX_URLS}"' in page
	assert f'aria-label="Products tracked: Empty" aria-valuetext="0 of {main.MAX_URLS}"' in page
	assert re.search(r"<button\s*>\s*Check prices\s*</button>", page)


def test_product_quota_shows_fullest_lists_as_meters_and_the_rest_in_a_table(team, monkeypatch):
	"""Quota layout check"""
	monkeypatch.setattr(main, "MAX_URLS", 10)
	with connect() as connection:
		for index, count in enumerate([0, 9, 5, 2, 1], start=1):
			list_id = lists.create_list(connection, f"Extra {index}")
			lists.add_member(connection, list_id, team.ids["alice"])
			for number in range(count):
				connection.execute(
					"INSERT INTO products (list_id, url, source) VALUES (?, ?, 'Walmart')",
					(list_id, f"https://www.walmart.com/ip/x{index}-{number}/{number}"),
				)
	page = team("alice").get("/").get_data(as_text=True)
	for name in ("Extra 2", "Extra 3", "Extra 4"):
		assert f'aria-label="Products tracked: {name}"' in page
	assert 'aria-label="Products tracked: Extra 5"' not in page
	assert "3 more lists" in page
	table = page[page.index('class="quota-table"'):]
	table = table[:table.index("</table>")]
	assert "Extra 5" in table and "Kitchen" in table and "Extra 1" in table
	assert "Extra 2" not in table
	assert '<tr class="quota-high"><th scope="row">Extra 5' not in table


def test_product_quota_table_highlights_full_lists(team, monkeypatch):
	"""Make sure the lists that are almost full are first"""
	monkeypatch.setattr(main, "MAX_URLS", 20)
	with connect() as connection:
		for index in range(1, 5):
			list_id = lists.create_list(connection, f"Full {index}")
			lists.add_member(connection, list_id, team.ids["alice"])
			for number in range(19 if index < 4 else 18):
				connection.execute(
					"INSERT INTO products (list_id, url, source) VALUES (?, ?, 'Walmart')",
					(list_id, f"https://www.walmart.com/ip/f{index}-{number}/{number}"),
				)
	page = team("alice").get("/").get_data(as_text=True)
	assert '<tr class="quota-high"><th scope="row" title="Full 4">Full 4</th><td>18 of 20</td></tr>' in page
	assert "2 more lists" in page


def test_product_quota_shows_each_assigned_list_only(team, monkeypatch):
	"""Quota only shows a user's assigned list not all lists"""
	monkeypatch.setattr(main, "MAX_URLS", 2)
	with connect() as connection:
		garage = lists.create_list(connection, "Garage")
		lists.add_member(connection, garage, team.ids["alice"])
		secret = lists.create_list(connection, "Secret")
		connection.execute(
			"INSERT INTO products (list_id, url, source) VALUES (?, 'https://www.walmart.com/ip/garage/2', 'Walmart')",
			(garage,),
		)
		connection.execute(
			"INSERT INTO products (list_id, url, source) VALUES (?, 'https://www.walmart.com/ip/secret/3', 'Walmart')",
			(secret,),
		)
		connection.execute(
			"INSERT INTO products (list_id, url, source) VALUES (?, 'https://www.walmart.com/ip/kitchen/4', 'Walmart')",
			(team.list_id,),
		)
	alice = team("alice")
	for path in ("/", f"/?list={garage}"):
		page = alice.get(path).get_data(as_text=True)
		assert f'aria-label="Products tracked: Kitchen" aria-valuetext="2 of {main.MAX_URLS}"' in page
		assert f'aria-label="Products tracked: Garage" aria-valuetext="1 of {main.MAX_URLS}"' in page
		assert 'class="quota-meter quota-high" min="0" max="100" value="100" aria-label="Products tracked: Kitchen"' in page
		assert 'class="quota-meter " min="0" max="100" value="50" aria-label="Products tracked: Garage"' in page
		assert "Products tracked: Secret" not in page
	page = team("bob").get("/").get_data(as_text=True)
	assert f'aria-label="Products tracked" aria-valuetext="2 of {main.MAX_URLS}"' in page
	page = team("carol").get("/").get_data(as_text=True)
	assert "No lists assigned." in page
	assert 'aria-label="Products tracked' not in page
	with connect() as connection:
		connection.execute("DELETE FROM products WHERE id = ?", (team.product,))
		connection.execute("DELETE FROM list_members WHERE list_id = ? AND user_id = ?", (garage, team.ids["alice"]))
	page = alice.get("/").get_data(as_text=True)
	assert f'aria-label="Products tracked" aria-valuetext="1 of {main.MAX_URLS}"' in page
	assert "Products tracked: Garage" not in page
