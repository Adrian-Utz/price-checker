import pytest

import main
from test_hardening import lan  # noqa: F401
from utils import alerts
from utils.database import connect


def test_alerts_share_one_region_and_server_alerts_cannot_be_dismissed():
	"""Make sure all alerts are set in one area in html and cannot be dismissed"""
	with connect() as connection:
		alerts.add_alert(connection, "Maintenance at <b>9pm</b>")
	body = main.app.test_client().get("/?message=Saved").get_data(as_text=True)
	region = body[body.index('id="alerts"'):body.index("</script>", body.index('id="alerts"'))]
	assert "Maintenance at &lt;b&gt;9pm&lt;/b&gt;" in region
	assert "<span>Saved</span>" in region
	assert "Use responsibly" in region
	assert body.count("Use responsibly") == 1
	server_notice = region[region.index('class="notice server-notice"'):]
	server_notice = server_notice[:server_notice.index("</div>")]
	assert "alert-dismiss" not in server_notice
	assert region.count('class="alert-dismiss"') == region.count('class="notice') - 1


def test_server_alerts_show_on_the_login_page(lan):
	with connect() as connection:
		alerts.add_alert(connection, "Downtime tonight")
	assert "Downtime tonight" in main.app.test_client().get("/login").get_data(as_text=True)


def test_alert_commands(capsys):
	"""Go through admin CL tools and test every one"""
	main.run_cli_command("alert", ["add", "Back", "soon"])
	main.run_cli_command("alert", ["list"])
	assert "1: Back soon" in capsys.readouterr().out
	main.run_cli_command("alert", ["remove", "1"])
	with connect() as connection:
		assert alerts.list_alerts(connection) == []
	for arguments in (["remove", "1"], ["add"], ["add", " "], ["add", "x" * 501], ["bogus"]):
		with pytest.raises(SystemExit):
			main.run_cli_command("alert", arguments)
	main.run_cli_command("alert", ["add", "one"])
	main.run_cli_command("alert", ["clear"])
	with connect() as connection:
		assert alerts.list_alerts(connection) == []
