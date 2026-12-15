
/*
Theme changing script. Data is saved on the browser's profile database on the users hard drive.

Last Update: 12/10/2026
Written on: 7/29/2026
Written by: AJ Utz
*/
(function () {
	const themeSelect = document.getElementById("theme-select");
	if (!themeSelect) { return; }
	const savedTheme = localStorage.getItem("price-checker-theme") || "default";

	document.documentElement.dataset.theme = savedTheme;
	themeSelect.value = savedTheme;

	themeSelect.addEventListener("change", function () {
		const root = document.documentElement;
		const value = this.value;
		const applyTheme = () => { root.dataset.theme = value; };
		localStorage.setItem("price-checker-theme", value);
		if (document.startViewTransition && !window.matchMedia("(prefers-reduced-motion: reduce)").matches) {
			document.startViewTransition(applyTheme);
			return;
		}
		root.classList.add("theme-transition");
		clearTimeout(window.themeTransitionTimer);
		window.themeTransitionTimer = setTimeout(() => root.classList.remove("theme-transition"), 1100);
		applyTheme();
	});
})();
