document.addEventListener("DOMContentLoaded", function () {
    var toggle = document.getElementById("modulos-toggle");
    var menu = document.getElementById("modulos-menu");
    if (!toggle || !menu) return;

    toggle.addEventListener("click", function (e) {
        e.stopPropagation();
        menu.classList.toggle("open");
    });

    document.addEventListener("click", function (e) {
        if (!menu.contains(e.target) && e.target !== toggle) {
            menu.classList.remove("open");
        }
    });

    document.addEventListener("keydown", function (e) {
        if (e.key === "Escape") {
            menu.classList.remove("open");
        }
    });
});
