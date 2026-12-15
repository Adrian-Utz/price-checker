/*
Dismissable alerts. Alerts with data-alert-key stay dismissed in this browser (session or local storage per data-persist).

Last Update: 12/10/2026
Written on: 7/29/2026
Written by: AJ Utz
*/

(function () {
	var region = document.getElementById("alerts");
	if (!region) { return; }
	function store(alert) { return alert.dataset.persist === "session" ? sessionStorage : localStorage; }
	function refresh() { region.hidden = !region.querySelector(".notice"); }
	region.querySelectorAll("[data-alert-key]").forEach(function (alert) {
		try {
			if (store(alert).getItem("dismissed-" + alert.dataset.alertKey)) { alert.remove(); }
		} catch (error) {}
	});
	refresh();
	region.addEventListener("click", function (event) {
		var button = event.target.closest(".alert-dismiss");
		if (!button) { return; }
		var alert = button.closest(".notice");
		if (alert.dataset.alertKey) {
			try { store(alert).setItem("dismissed-" + alert.dataset.alertKey, "1"); } catch (error) {}
		}
		alert.remove();
		refresh();
	});
})();
