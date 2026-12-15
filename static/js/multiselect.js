/*
Contains behavior for multi-selected options

Last Update: 12/10/2026
Written on: 7/29/2026
Written by: AJ Utz
*/

//Multi-select re-check controls
(function () {
	const boxes = Array.from(document.querySelectorAll(".select-product"));
	const selectAll = document.getElementById("select-all-products");
	const button = document.getElementById("recheck-selected-button");
	const count = document.getElementById("selected-count");
	if (!selectAll || !button) { return; }
	function update() {
		const selected = boxes.filter(function (box) { return box.checked; }).length;
		button.disabled = selected === 0;
		count.textContent = selected ? selected + " selected" : "No items selected";
		selectAll.checked = selected === boxes.length;
		selectAll.indeterminate = selected > 0 && selected < boxes.length;
	}
	selectAll.addEventListener("change", function () {
		boxes.forEach(function (box) { box.checked = selectAll.checked; });
		update();
	});
	boxes.forEach(function (box) { box.addEventListener("change", update); });
	update();
})();

//Submit the list filter as soon as a list is picked
(function () {
	const form = document.getElementById("list-filter");
	const select = document.getElementById("list-filter-select");
	if (form && select) { select.addEventListener("change", () => form.submit()); }
})();
