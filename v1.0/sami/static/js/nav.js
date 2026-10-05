document.addEventListener("DOMContentLoaded", function () {
    var toggle = document.getElementById("ferramentas-toggle");
    var menu = document.getElementById("ferramentas-menu");
    if (!toggle || !menu) return;

    function setOpen(open) {
        menu.classList.toggle("open", open);
        toggle.setAttribute("aria-expanded", open ? "true" : "false");
    }

    toggle.addEventListener("click", function (e) {
        e.stopPropagation();
        setOpen(!menu.classList.contains("open"));
    });

    document.addEventListener("click", function (e) {
        if (!menu.contains(e.target) && e.target !== toggle) {
            setOpen(false);
        }
    });

    document.addEventListener("keydown", function (e) {
        if (e.key === "Escape") {
            setOpen(false);
        }
    });
});

// Tela Início: categorias de ferramentas recolhíveis. O estado aberto/fechado de cada
// categoria fica só neste navegador (localStorage); sem ele, tudo abre expandido.
document.addEventListener("DOMContentLoaded", function () {
    var KEY = "sami.inicio.categoriasRecolhidas";
    var cards = document.querySelectorAll("details.tool-card[data-category]");
    if (!cards.length) return;

    var collapsed = [];
    try {
        collapsed = JSON.parse(localStorage.getItem(KEY) || "[]");
    } catch (e) {
        collapsed = [];
    }

    cards.forEach(function (card) {
        if (collapsed.indexOf(card.dataset.category) !== -1) card.open = false;

        card.addEventListener("toggle", function () {
            var closed = Array.from(cards)
                .filter(function (c) { return !c.open; })
                .map(function (c) { return c.dataset.category; });
            try {
                localStorage.setItem(KEY, JSON.stringify(closed));
            } catch (e) {
                // armazenamento indisponível (janela privada etc.): só não lembra o estado
            }
        });
    });
});

// Filtros por opções (templates/_filters.html::choice_filter): resumo "N selecionado(s)"
// atualizado ao marcar, e só um painel aberto por vez.
document.addEventListener("DOMContentLoaded", function () {
    var panels = document.querySelectorAll("details.multi-select");

    panels.forEach(function (panel) {
        var summary = panel.querySelector("summary");
        var boxes = panel.querySelectorAll("input[type=checkbox]");

        boxes.forEach(function (box) {
            box.addEventListener("change", function () {
                var n = Array.from(boxes).filter(function (b) { return b.checked; }).length;
                summary.textContent = n ? n + " selecionado(s)" : panel.dataset.placeholder;
            });
        });

        panel.addEventListener("toggle", function () {
            if (!panel.open) return;
            panels.forEach(function (other) {
                if (other !== panel) other.open = false;
            });
        });
    });

    document.addEventListener("click", function (e) {
        panels.forEach(function (panel) {
            if (panel.open && !panel.contains(e.target)) panel.open = false;
        });
    });
});
