// Comportamentos da interface do ATLAS (layout AdminLTE 4).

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
    var KEY = "atlas.categoriasRecolhidas";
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

// Filtros por opções (_filters.html::choice_filter): "Todos", o nome da opção marcada ou
// "N selecionados" no botão, com o destaque de filtro ativo (.fb-active).
document.addEventListener("DOMContentLoaded", function () {
    document.querySelectorAll("[data-choice-filter]").forEach(function (box) {
        var button = box.querySelector("[data-bs-toggle='dropdown']");
        var checks = box.querySelectorAll("input[type=checkbox]");
        checks.forEach(function (cb) {
            cb.addEventListener("change", function () {
                var on = Array.from(checks).filter(function (c) { return c.checked; });
                var label = on.length === 1 ? box.querySelector("label[for='" + on[0].id + "']") : null;
                button.textContent = !on.length ? "Todos" : (label ? label.textContent.trim() : on.length + " selecionados");
                button.classList.toggle("fb-active", on.length > 0);
            });
        });
    });
    // Campos de texto/data da barra de filtros: destaque enquanto têm valor.
    document.querySelectorAll(".atlas-filterbar input[type=search], .atlas-filterbar input[type=date], .atlas-filterbar select").forEach(function (el) {
        el.addEventListener("input", function () { el.classList.toggle("fb-active", !!el.value); });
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

// Ordenação das tabelas: clicar no cabeçalho de uma coluna ordena crescente (A→Z, menor→maior,
// mais antiga→mais recente); clicar de novo inverte. Vale para toda tabela com <thead>, inclusive
// as carregadas depois (ex.: softwares de uma máquina) — exceto o calendário e tabelas/colunas
// com data-no-sort. Linhas expansíveis (aria-controls) andam junto com a linha de detalhe.
// Valores vazios ("—") ficam sempre no fim. Ordem só nesta tela (recarregar volta à original).
(function () {
    var EMPTY = { "": 1, "—": 1, "-": 1, "–": 1 };
    var collator = new Intl.Collator("pt-BR", { numeric: true, sensitivity: "base" });

    function sortableTable(table) {
        return table && !table.matches(".calendar, [data-no-sort]") && table.tHead;
    }

    function sortableHeader(th) {
        // Sem caixa de seleção e com texto visível (as colunas de seta/expandir ficam de fora).
        if (th.matches("[data-no-sort]") || th.querySelector("input, button, select")) return false;
        var text = Array.from(th.childNodes).map(function (n) {
            return n.nodeType === 1 && n.classList.contains("visually-hidden") ? "" : n.textContent;
        }).join("");
        return text.trim() !== "";
    }

    function mark(root) {
        (root || document).querySelectorAll("table thead th").forEach(function (th) {
            if (th.dataset.sortReady) return;
            var table = th.closest("table");
            if (!sortableTable(table) || !sortableHeader(th)) return;
            th.dataset.sortReady = "1";
            th.classList.add("th-sortable");
            th.setAttribute("tabindex", "0");
            th.setAttribute("aria-sort", "none");
            th.title = "Clique para ordenar";
            var icon = document.createElement("i");
            icon.className = "bi bi-arrow-down-up sort-icon";
            icon.setAttribute("aria-hidden", "true");
            th.appendChild(icon);
        });
    }

    // Converte o texto da célula em algo comparável: data, número ou texto.
    function sortValue(cell) {
        if (!cell) return { empty: true };
        var raw = (cell.dataset.sort !== undefined ? cell.dataset.sort : cell.innerText || "").trim();
        var text = raw.split("\n")[0].trim();
        if (EMPTY[text]) return { empty: true };
        // 07/10/2026 11:56[:00] ou 07/10 11:56 (ano atual)
        var d = text.match(/^(\d{2})\/(\d{2})(?:\/(\d{4}))?(?:\s+(\d{2}):(\d{2})(?::(\d{2}))?)?/);
        if (d && (d[3] || d[4])) {
            var year = d[3] ? +d[3] : new Date().getFullYear();
            return { num: new Date(year, +d[2] - 1, +d[1], +(d[4] || 0), +(d[5] || 0), +(d[6] || 0)).getTime() };
        }
        // 838 · 1.486 · 31,7 GB · 2,40 GHz · +3 na whitelist
        // (o número precisa terminar em espaço, "%" ou no fim: "1FPKVN2" e "10.0.0.1" são texto)
        var n = text.match(/^[+-]?\d{1,3}(?:\.\d{3})+(?:,\d+)?(?=\s|$|%)|^[+-]?\d+(?:,\d+)?(?=\s|$|%)/);
        if (n && text.replace(n[0], "").trim().length <= 20) {
            return { num: parseFloat(n[0].replace(/\./g, "").replace(",", ".")), text: text };
        }
        return { text: text };
    }

    function compare(a, b) {
        if (a.num !== undefined && b.num !== undefined) return a.num - b.num;
        return collator.compare(a.text !== undefined ? a.text : String(a.num), b.text !== undefined ? b.text : String(b.num));
    }

    function sortBy(th) {
        var table = th.closest("table");
        var tbody = table.tBodies[0];
        if (!tbody) return;
        // Posição da coluna nas linhas (atlas-colunas.js resolve cabeçalho em duas linhas e
        // colunas reorganizadas); sem ele, a posição do th na linha do cabeçalho.
        var index = window.atlasColumnIndex ? window.atlasColumnIndex(th) : -1;
        if (index < 0) index = Array.from(th.parentNode.children).indexOf(th);
        var dir = th.getAttribute("aria-sort") === "ascending" ? -1 : 1;

        // Agrupa cada linha com a sua linha de detalhe (aria-controls). Linhas que ocupam a
        // tabela toda (ex.: "Nenhum software encontrado") ficam no fim, fora da ordenação.
        var rows = Array.from(tbody.rows);
        var detailIds = {};
        rows.forEach(function (r) { if (r.getAttribute("aria-controls")) detailIds[r.getAttribute("aria-controls")] = r; });
        var groups = [], fixed = [];
        rows.forEach(function (r) {
            if (r.id && detailIds[r.id]) return; // vai junto com a linha principal
            if (r.cells.length === 1 && r.cells[0].colSpan > 1) { fixed.push([r]); return; }
            var group = [r];
            var detail = r.getAttribute("aria-controls") && document.getElementById(r.getAttribute("aria-controls"));
            if (detail && detail.parentNode === tbody) group.push(detail);
            groups.push({ rows: group, value: sortValue(r.cells[index]), pos: groups.length });
        });

        groups.sort(function (a, b) {
            if (a.value.empty || b.value.empty) {
                if (a.value.empty && b.value.empty) return a.pos - b.pos;
                return a.value.empty ? 1 : -1; // vazios sempre no fim
            }
            return dir * compare(a.value, b.value) || a.pos - b.pos;
        });
        groups.concat(fixed).forEach(function (g) {
            (g.rows || g).forEach(function (r) { tbody.appendChild(r); });
        });

        th.parentNode.querySelectorAll("th.th-sortable").forEach(function (other) {
            other.setAttribute("aria-sort", "none");
            other.querySelector(".sort-icon").className = "bi bi-arrow-down-up sort-icon";
        });
        th.setAttribute("aria-sort", dir === 1 ? "ascending" : "descending");
        th.querySelector(".sort-icon").className = "bi " + (dir === 1 ? "bi-sort-up" : "bi-sort-down") + " sort-icon active";
    }

    document.addEventListener("click", function (e) {
        var th = e.target.closest("th.th-sortable");
        if (th) sortBy(th);
    });
    document.addEventListener("keydown", function (e) {
        var th = e.target.closest && e.target.closest("th.th-sortable");
        if (th && (e.key === "Enter" || e.key === " ")) {
            e.preventDefault();
            sortBy(th);
        }
    });
    document.addEventListener("DOMContentLoaded", function () {
        mark();
        // Tabelas que chegam depois (fragmentos carregados sob demanda).
        new MutationObserver(function (mutations) {
            mutations.forEach(function (m) {
                m.addedNodes.forEach(function (n) { if (n.nodeType === 1 && n.querySelector) mark(n); });
            });
        }).observe(document.body, { childList: true, subtree: true });
    });
})();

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
    var KEY = "atlas.m5CalendarioRecolhido";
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
