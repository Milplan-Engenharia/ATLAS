document.addEventListener("DOMContentLoaded", function () {
    var selectAll = document.getElementById("select-all");
    if (!selectAll) return;

    var rowChecks = document.querySelectorAll(".row-check");

    selectAll.addEventListener("change", function () {
        rowChecks.forEach(function (cb) {
            cb.checked = selectAll.checked;
        });
    });

    rowChecks.forEach(function (cb) {
        cb.addEventListener("change", function () {
            selectAll.checked = Array.from(rowChecks).every(function (c) {
                return c.checked;
            });
        });
    });
});
