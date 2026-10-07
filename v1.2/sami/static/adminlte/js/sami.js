// Comportamentos da interface do SAMI (layout AdminLTE 4).

// Barra de rolagem do menu lateral (OverlayScrollbars), só em telas grandes.
document.addEventListener("DOMContentLoaded", function () {
    var wrapper = document.querySelector(".sidebar-wrapper");
    if (!wrapper || window.innerWidth <= 992 || !window.OverlayScrollbarsGlobal) return;
    OverlayScrollbarsGlobal.OverlayScrollbars(wrapper, {
        scrollbars: { theme: "os-theme-light", autoHide: "leave", clickScroll: true },
    });
});

// Tela Início: categorias recolhíveis (card-widget do AdminLTE). Estado só neste navegador.
document.addEventListener("DOMContentLoaded", function () {
    var KEY = "sami.categoriasRecolhidas";
    var cards = document.querySelectorAll(".card[data-category]");
    if (!cards.length) return;

    var collapsed = [];
    try {
        collapsed = JSON.parse(localStorage.getItem(KEY) || "[]");
    } catch (e) {
        collapsed = [];
    }

    function save() {
        var closed = Array.from(cards)
            .filter(function (c) { return c.classList.contains("collapsed-card"); })
            .map(function (c) { return c.dataset.category; });
        try {
            localStorage.setItem(KEY, JSON.stringify(closed));
        } catch (e) {
            // só não lembra o estado
        }
    }

    cards.forEach(function (card) {
        if (collapsed.indexOf(card.dataset.category) !== -1) {
            card.classList.add("collapsed-card");
            var btn = card.querySelector("[data-lte-toggle='card-collapse']");
            if (btn) btn.setAttribute("aria-expanded", "false");
        }
        // O AdminLTE anima o recolhimento; grava depois que a classe muda.
        new MutationObserver(save).observe(card, { attributes: true, attributeFilter: ["class"] });
    });
});

// Filtros por opções (_filters.html::choice_filter): texto "N selecionado(s)" no botão.
document.addEventListener("DOMContentLoaded", function () {
    document.querySelectorAll("[data-choice-filter]").forEach(function (box) {
        var button = box.querySelector("[data-bs-toggle='dropdown']");
        var checks = box.querySelectorAll("input[type=checkbox]");
        checks.forEach(function (cb) {
            cb.addEventListener("change", function () {
                var n = Array.from(checks).filter(function (c) { return c.checked; }).length;
                button.textContent = n ? n + " selecionado(s)" : "Todos";
            });
        });
    });
});

// Listagens com seleção: "marcar todos" + contador de selecionadas nos botões de ação.
document.addEventListener("DOMContentLoaded", function () {
    var selectAll = document.getElementById("select-all");
    if (!selectAll) return;
    var rowChecks = document.querySelectorAll(".row-check");
    var counters = document.querySelectorAll("[data-selected-count]");

    function refresh() {
        var n = Array.from(rowChecks).filter(function (c) { return c.checked; }).length;
        counters.forEach(function (el) { el.textContent = n; });
        selectAll.checked = n > 0 && n === rowChecks.length;
        selectAll.indeterminate = n > 0 && n < rowChecks.length;
        rowChecks.forEach(function (c) { c.closest("tr").classList.toggle("table-active", c.checked); });
    }

    selectAll.addEventListener("change", function () {
        rowChecks.forEach(function (cb) { cb.checked = selectAll.checked; });
        refresh();
    });
    rowChecks.forEach(function (cb) { cb.addEventListener("change", refresh); });
    refresh();
});

// Chave "Exibir apenas inconformidades" (_ui.html::visao_switch): troca de visão.
document.addEventListener("DOMContentLoaded", function () {
    document.querySelectorAll("[data-visao-switch]").forEach(function (sw) {
        sw.addEventListener("change", function () {
            window.location.href = sw.checked ? sw.dataset.urlOn : sw.dataset.urlOff;
        });
    });
});

// Tabela de máquinas com detalhes (tela Geral): clicar na linha expande os detalhes.
// O clique na caixa de seleção só marca/desmarca, sem expandir.
document.addEventListener("DOMContentLoaded", function () {
    document.querySelectorAll(".device-row").forEach(function (row) {
        function toggle() {
            var detail = document.getElementById(row.getAttribute("aria-controls"));
            var open = row.getAttribute("aria-expanded") !== "true";
            row.setAttribute("aria-expanded", open ? "true" : "false");
            row.classList.toggle("device-row-open", open);
            detail.classList.toggle("d-none", !open);
        }
        row.addEventListener("click", function (e) {
            if (e.target.closest("input, a, button, label")) return;
            toggle();
        });
        row.addEventListener("keydown", function (e) {
            if (e.target !== row) return;
            if (e.key === "Enter" || e.key === " ") {
                e.preventDefault();
                toggle();
            }
        });
    });
});

// Linhas expansíveis .m5-day-row: lista de datas por filial (Envio à Obra) e novos softwares
// no parque (Softwares) — clicar na linha expande os detalhes.
document.addEventListener("DOMContentLoaded", function () {
    document.querySelectorAll(".m5-day-row").forEach(function (row) {
        function toggle() {
            var detail = document.getElementById(row.getAttribute("aria-controls"));
            var open = row.getAttribute("aria-expanded") !== "true";
            row.setAttribute("aria-expanded", open ? "true" : "false");
            row.classList.toggle("table-active", open);
            detail.classList.toggle("d-none", !open);
        }
        row.addEventListener("click", function (e) {
            if (e.target.closest("a, button, input")) return; // "Abrir dia", botões de marcar etc.
            toggle();
        });
        row.addEventListener("keydown", function (e) {
            if (e.target !== row) return; // Enter num link/botão da linha segue o próprio controle
            if (e.key === "Enter" || e.key === " ") {
                e.preventDefault();
                toggle();
            }
        });
    });
});

// Módulo 5: recolher/mostrar o calendário para a lista de máquinas usar a largura toda.
// O estado fica só neste navegador.
document.addEventListener("DOMContentLoaded", function () {
    var layout = document.getElementById("m5-layout");
    if (!layout) return;
    var KEY = "sami.m5CalendarioRecolhido";
    var showBtn = layout.querySelector(".calendar-show-btn");

    function apply(hidden) {
        layout.classList.toggle("calendar-hidden", hidden);
        if (showBtn) showBtn.classList.toggle("d-none", !hidden);
        try { localStorage.setItem(KEY, hidden ? "1" : "0"); } catch (e) {}
    }

    var initial = false;
    try { initial = localStorage.getItem(KEY) === "1"; } catch (e) {}
    apply(initial);

    layout.querySelectorAll("[data-calendar-toggle]").forEach(function (btn) {
        btn.addEventListener("click", function () {
            apply(!layout.classList.contains("calendar-hidden"));
        });
    });
});
