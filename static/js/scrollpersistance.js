/*
Restores the last know scroll location

Last Update: 12/10/2026
Written on: 7/29/2026
Written by: AJ Utz
*/
// Restore the scroll position when the page loads
document.addEventListener("DOMContentLoaded", function () {
	const scrollPosition = sessionStorage.getItem("scrollPosition");
	if (scrollPosition) {
		window.scrollTo(0, parseInt(scrollPosition, 10));
	}
});

// Save the scroll position right before the page unloads (refresh/submit)
window.addEventListener("beforeunload", function () {
	sessionStorage.setItem("scrollPosition", window.scrollY);
});
