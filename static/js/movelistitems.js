/*
Contains actions for moving items in a list.

Last Update: 12/10/2026
Written on: 7/29/2026
Written by: AJ Utz
*/

window.confirmationFor = function (form, submitter) {
	if (!form.matches(".move-items-form")) { return null; }
	const deleting = submitter && submitter.value === "delete";
	const copying = submitter && submitter.value === "copy";
	const count = form.querySelectorAll('input[name="product_ids"]:checked').length;
	if (!count) {
		return { message: `Select at least one item to ${deleting ? "delete" : copying ? "copy" : "move"}.`, notice: true };
	}
	if (deleting) {
		return { message: `Delete ${count} item${count === 1 ? "" : "s"} from ${form.dataset.source}? Their entire price history will be permanently deleted.` };
	}
	const destination = form.querySelector('select[name="destination_id"]').selectedOptions[0];
	return { message: `${copying ? "Copy" : "Move"} ${count} item${count === 1 ? "" : "s"} from ${form.dataset.source} to ${destination.textContent}? Their price history ${copying ? "is copied too, and the originals remain" : "moves with them"}. Destination members: ${destination.dataset.members}.` };
};
