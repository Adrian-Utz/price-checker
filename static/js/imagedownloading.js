/*
Line Chart exporting and png downloading

Last Update: 12/10/2026
Written on: 7/29/2026
Written by: AJ Utz
*/

function exportChartImage(button) {
	const dialog = document.getElementById(button.dataset.chartDialog);
	const svg = dialog.querySelector("svg");
	const exportEntireHistory = dialog.querySelector("[data-export-entire-history]").checked;
	if (exportEntireHistory) {
		fetch(`/chart/${button.dataset.productId}?all=1`)
			.then(function (response) {
				if (!response.ok) {
					throw new Error("Could not load the complete price history.");
				}
				return response.text();
			})
			.then(function (chart) {
				downloadChartImage(chart, `${button.dataset.filename}-full-history`, svg);
			})
			.catch(function (error) {
				console.error(error);
				alert("Could not load price history. Please try again.");
			});
		return;
	}
	downloadChartImage(new XMLSerializer().serializeToString(svg), button.dataset.filename, svg);
}

//Download the image as a png
function downloadChartImage(serializedSvg, filename, sourceSvg) {
	const svg = new DOMParser().parseFromString(serializedSvg, "image/svg+xml").documentElement;
	const theme = getComputedStyle(sourceSvg);
	for (const property of ["--lg-main-line", "--lg-bulk-line"]) {
		svg.style.setProperty(property, theme.getPropertyValue(property));
	}
	const viewBox = svg.viewBox.baseVal;
	const image = new Image();
	const canvas = document.createElement("canvas");
	const exportScale = 4;
	canvas.width = viewBox.width * exportScale;
	canvas.height = viewBox.height * exportScale;
	image.onload = function () {
		const context = canvas.getContext("2d");
		context.fillStyle = "#f7f8f2";
		context.fillRect(0, 0, canvas.width, canvas.height);
		context.drawImage(image, 0, 0, canvas.width, canvas.height);
		const link = document.createElement("a");
		link.download = `${filename.replace(/[^a-z0-9]+/gi, "-").replace(/^-|-$/g, "").toLowerCase() || "price-history"}.png`;
		link.href = canvas.toDataURL("image/png");
		link.click();
	};
	image.onerror = function (event) {
		console.error("Could not load chart image.", event);
		alert("Could not create the chart image. Please try again.");
	};
	image.src = `data:image/svg+xml;charset=utf-8,${encodeURIComponent(new XMLSerializer().serializeToString(svg))}`;
}

function setChartRange(button) {
	const panel = button.closest(".chart-panel");
	const start = panel.querySelector("[data-chart-start]");
	const end = panel.querySelector("[data-chart-end]");
	if (start.value > end.value) {
		end.setCustomValidity("The end date must be on or after the start date.");
		end.reportValidity();
		return;
	}
	end.setCustomValidity("");
	button.disabled = true;
	fetch(`/chart/${panel.dataset.productId}?start=${encodeURIComponent(start.value)}&end=${encodeURIComponent(end.value)}`)
		.then(function (response) {
			if (!response.ok) {
				throw new Error("Could not load price history.");
			}
			return response.text();
		})
		.then(function (chart) {
			panel.querySelector(".chart-container").innerHTML = chart;
		})
		.catch(function (error) {
			console.error(error);
			alert("Could not load price history. Please try again.");
		})
		.finally(function () {
			button.disabled = false;
		});
}

// Delegated handlers (inline event attributes are blocked by the Content-Security-Policy)
document.addEventListener("click", function (event) {
	const opener = event.target.closest("[data-open-dialog]");
	if (opener) {
		document.getElementById(opener.dataset.openDialog).showModal();
		return;
	}
	const range = event.target.closest("[data-chart-range]");
	if (range) { setChartRange(range); return; }
	const exporter = event.target.closest("[data-chart-export]");
	if (exporter) { exportChartImage(exporter); }
});
