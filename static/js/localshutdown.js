/*
Local mode server shutdown request when user closes page.
data-shutdown-url is the shutdown endpoint; data-navigation="any" keeps the server running when the user follows any link or submits any form.

Last Update: 12/10/2026
Written on: 7/29/2026
Written by: AJ Utz
*/

(function () {
	const script = document.currentScript;
	const url = script.dataset.shutdownUrl;
	const anyNavigation = script.dataset.navigation === "any";
	let navigating = false;

	document.getElementById("local-schedules-link")?.addEventListener("click", function () { navigating = true; });
	if (anyNavigation) {
		document.addEventListener("click", function (event) {
			if (event.target.closest("a[href]")) { navigating = true; }
		});
		document.addEventListener("submit", function () { navigating = true; });
		window.addEventListener("pageshow", function () { navigating = false; });
	}
	window.addEventListener("pagehide", function (event) {
		if (!event.persisted && !navigating) { navigator.sendBeacon(url); }
	});
})();
