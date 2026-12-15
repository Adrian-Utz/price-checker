document.addEventListener("focusin", function (event) {
	if (event.target.matches("[data-select-on-focus]")) { event.target.select(); }
});
