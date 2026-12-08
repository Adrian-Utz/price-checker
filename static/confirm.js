/*
 In-page replacement for confirm() and alert(). Browsers let users switch those off ("Prevent this page from creating
 additional dialogs"), and then confirm() answers "cancel" forever, which silently blocks every delete.

 A form asks for confirmation when it has data-confirm="message", or when a page defines
 window.confirmationFor(form, submitter) returning {message, notice} (notice: true shows OK only and blocks the submit).

 Written by: AJ Utz
 Written on: 12/4/2026
 Latest Update: 12/4/2026
*/
(function () {
	var dialog, text, cancelButton;

	function build() {
		if (dialog) { return; }
		dialog = document.createElement("dialog");
		dialog.className = "confirm-dialog";
		dialog.setAttribute("aria-label", "Confirm");
		dialog.innerHTML = '<form method="dialog"><p class="confirm-message"></p><div class="confirm-actions">' +
			'<button type="submit" value="cancel" class="confirm-cancel">Cancel</button>' +
			'<button type="submit" value="ok" class="confirm-ok">OK</button></div></form>';
		text = dialog.querySelector(".confirm-message");
		cancelButton = dialog.querySelector(".confirm-cancel");
		document.body.appendChild(dialog);
	}

	function ask(message, noticeOnly) {
		build();
		text.textContent = message;
		cancelButton.hidden = !!noticeOnly;
		dialog.returnValue = "";
		return new Promise(function (resolve) {
			dialog.addEventListener("close", function () { resolve(dialog.returnValue === "ok"); }, { once: true });
			dialog.showModal();
		});
	}

	window.askConfirm = ask;

	document.addEventListener("submit", function (event) {
		var form = event.target;
		if (!(form instanceof HTMLFormElement) || form.method === "dialog") { return; }
		if (form.dataset.confirmed) { delete form.dataset.confirmed; return; }
		var submitter = event.submitter;
		var request = window.confirmationFor ? window.confirmationFor(form, submitter) : null;
		if (!request && form.dataset.confirm) { request = { message: form.dataset.confirm }; }
		if (!request) { return; }
		event.preventDefault();
		ask(request.message, request.notice).then(function (confirmed) {
			if (confirmed && !request.notice) {
				form.dataset.confirmed = "1";
				form.requestSubmit(submitter || undefined);
			}
		});
	});
})();
