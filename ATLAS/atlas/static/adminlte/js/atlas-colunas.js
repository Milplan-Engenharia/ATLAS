// Colunas das tabelas do ATLAS: arrastar o cabeçalho reorganiza as colunas e o botão discreto
// (ícone de colunas, no topo do card ou logo acima da tabela) escolhe quais aparecem.
// Vale para toda tabela com <thead> e 3+ colunas com título, inclusive as carregadas depois —
// exceto o calendário e tabelas com data-no-columns. Cabeçalho em duas linhas (ex.: "Dias em
// cada etapa" na Devolução): o grupo anda e some como um bloco só. Colunas sem título (caixa de
// seleção, seta de expandir) ficam sempre no lugar. A escolha fica só neste navegador, por tela e
// tabela; tabelas internas iguais (ex.: máquinas de cada software) compartilham a mesma escolha.
// "Restaurar padrão" volta à ordem original.
// Ao lado, o botão de exportar baixa a tabela em CSV como está na tela (linhas filtradas, ordem e
// colunas visíveis). Vale também para tabelas com menos de 3 colunas, que não têm o seletor.
// Ficam fora: colunas sem título, só com botões, ou com data-no-export no th (chaves e códigos).
// data-export="..." num elemento troca o texto exportado (ex.: lista abreviada na tela).
(function () {
    var PREFIX = "atlas.colunas:";
    var seq = 0;
    var byKey = {}; // tabelas abertas por chave de preferência (para aplicar a escolha a todas)

    function label(th) {
        return Array.from(th.childNodes).map(function (n) {
            if (n.nodeType !== 1) return n.textContent;
            return n.matches(".visually-hidden, .sort-icon, button, input, select") ? "" : n.textContent;
        }).join("").replace(/\s+/g, " ").trim();
    }

    // Blocos de coluna a partir do cabeçalho: cada th da 1ª linha é um bloco; numa 1ª linha com
    // grupo (colspan), as colunas do grupo vêm da 2ª linha. Devolve null se não der para montar.
    function units(table) {
        var head = table.tHead;
        if (!head || !head.rows.length || head.rows.length > 2) return null;
        var top = Array.from(head.rows[0].cells);
        var sub = head.rows.length === 2 ? Array.from(head.rows[1].cells) : [];
        if (sub.some(function (c) { return c.colSpan > 1 || c.rowSpan > 1; })) return null;
        var leaf = 0, subPos = 0, list = [];
        for (var i = 0; i < top.length; i++) {
            var th = top[i], span = th.colSpan || 1;
            var group = span > 1;
            if (sub.length) {
                // com 2ª linha: coluna simples ocupa as duas linhas; grupo fica só na 1ª
                if (group ? th.rowSpan !== 1 : th.rowSpan !== 2) return null;
            } else if (group || th.rowSpan > 1) {
                return null;
            }
            var subs = group ? sub.slice(subPos, subPos + span) : [];
            if (group && subs.length !== span) return null;
            subPos += subs.length;
            var leaves = [];
            for (var k = 0; k < span; k++) leaves.push(leaf++);
            list.push({ i: i, th: th, subs: subs, leaves: leaves, label: label(th) });
        }
        if (subPos !== sub.length) return null;
        if (list.filter(function (u) { return u.label !== ""; }).length < 3) return null;
        return { list: list, leaves: leaf };
    }

    function read(key) {
        try { return JSON.parse(localStorage.getItem(key) || "null"); } catch (e) { return null; }
    }
    function write(key, value) {
        try {
            if (value) localStorage.setItem(key, JSON.stringify(value));
            else localStorage.removeItem(key);
        } catch (e) { /* só não lembra a escolha */ }
    }

    // Linhas com uma célula por coluna recebem o índice original de cada célula.
    function tag(row, n) {
        if (row.dataset.colsTagged) return true;
        if (row.cells.length !== n) return false;
        Array.from(row.cells).forEach(function (c, i) { c.dataset.colI = i; });
        row.dataset.colsTagged = "1";
        return true;
    }

    function arrangeRow(t, row) {
        if (row.parentElement === t.table.tHead) return; // cabeçalho: arrangeHead
        if (row.cells.length === 1 && row.cells[0].colSpan > 1) {
            // "Nenhum registro", linha de detalhe expandida: ocupa só as colunas visíveis.
            var cell = row.cells[0];
            if (!cell.dataset.colsSpan) cell.dataset.colsSpan = cell.colSpan;
            if (+cell.dataset.colsSpan === t.leaves) cell.colSpan = Math.max(1, t.leaves - t.hiddenLeaves.size);
            return;
        }
        if (!tag(row, t.leaves)) return;
        var byI = {};
        Array.from(row.cells).forEach(function (c) { byI[c.dataset.colI] = c; });
        var current = Array.from(row.cells).map(function (c) { return +c.dataset.colI; });
        if (current.join() !== t.leafOrder.join()) {
            t.leafOrder.forEach(function (i) { if (byI[i]) row.appendChild(byI[i]); });
        }
        Array.from(row.cells).forEach(function (c) {
            c.classList.toggle("atlas-col-hidden", t.hiddenLeaves.has(+c.dataset.colI));
        });
    }

    function arrangeHead(t) {
        var rows = t.table.tHead.rows;
        t.order.forEach(function (ui) {
            var u = t.units[ui];
            var hidden = t.hidden.has(ui);
            rows[0].appendChild(u.th);
            u.th.classList.toggle("atlas-col-hidden", hidden);
            u.subs.forEach(function (s) {
                rows[1].appendChild(s);
                s.classList.toggle("atlas-col-hidden", hidden);
            });
        });
    }

    function arrange(t) {
        // Blocos fixos mantêm a posição; os demais seguem a ordem escolhida.
        var movable = t.movableOrder.slice();
        t.order = t.units.map(function (u) { return u.fixed ? u.i : movable.shift(); });
        t.leafOrder = [];
        t.hiddenLeaves = new Set();
        t.order.forEach(function (ui) {
            t.units[ui].leaves.forEach(function (l) {
                t.leafOrder.push(l);
                if (t.hidden.has(ui)) t.hiddenLeaves.add(l);
            });
        });
        arrangeHead(t);
        Array.from(t.table.rows).forEach(function (row) { arrangeRow(t, row); });
        renderMenu(t);
    }

    function defaultOrder(t) {
        return t.units.filter(function (u) { return !u.fixed; }).map(function (u) { return u.i; });
    }

    function load(t) {
        var idx = {};
        t.units.forEach(function (u) { idx[u.key] = u.i; });
        var saved = read(t.key) || {};
        var order = (saved.ordem || []).map(function (k) { return idx[k]; })
            .filter(function (i) { return i !== undefined && !t.units[i].fixed; });
        defaultOrder(t).forEach(function (i) { if (order.indexOf(i) < 0) order.push(i); });
        t.movableOrder = order;
        t.hidden = new Set();
        (saved.ocultas || []).forEach(function (k) {
            if (idx[k] !== undefined && !t.units[idx[k]].fixed) t.hidden.add(idx[k]);
        });
        if (t.hidden.size >= order.length) t.hidden.clear();
    }

    // Grava a escolha e aplica a todas as tabelas abertas com a mesma chave.
    function save(t) {
        var custom = t.movableOrder.join() !== defaultOrder(t).join() || t.hidden.size;
        write(t.key, custom ? {
            ordem: t.movableOrder.map(function (i) { return t.units[i].key; }),
            ocultas: Array.from(t.hidden).map(function (i) { return t.units[i].key; })
        } : null);
        (byKey[t.key] || []).forEach(function (other) {
            if (!other.table.isConnected) return;
            if (other !== t) load(other);
            arrange(other);
        });
    }

    function renderMenu(t) {
        var list = t.menu.querySelector("[data-cols-list]");
        list.innerHTML = "";
        var visible = t.movableOrder.filter(function (i) { return !t.hidden.has(i); }).length;
        t.movableOrder.forEach(function (i) {
            var id = "atlas-col-" + t.id + "-" + i;
            var item = document.createElement("div");
            item.className = "form-check mb-1";
            var cb = document.createElement("input");
            cb.className = "form-check-input";
            cb.type = "checkbox";
            cb.id = id;
            cb.checked = !t.hidden.has(i);
            cb.disabled = cb.checked && visible <= 1; // ao menos uma coluna visível
            var lb = document.createElement("label");
            lb.className = "form-check-label text-nowrap";
            lb.htmlFor = id;
            lb.textContent = t.units[i].label;
            item.appendChild(cb);
            item.appendChild(lb);
            cb.addEventListener("change", function () {
                if (cb.checked) t.hidden.delete(i); else t.hidden.add(i);
                save(t);
            });
            list.appendChild(item);
        });
        var n = t.hidden.size;
        t.button.classList.toggle("text-primary", n > 0);
        t.button.classList.toggle("text-secondary", n === 0);
        t.button.title = "Colunas" + (n ? " (" + n + " oculta(s))" : "") +
            ": escolha as visíveis; arraste o cabeçalho para reorganizar";
    }

    // ---------- exportação em CSV ----------
    var CONTROLS = "button, .btn, [type=submit], [type=button]";

    // Texto visível da célula: campos de formulário entram pelo valor, botões ficam fora e
    // linhas dentro da célula são separadas por " | ".
    function cellText(cell) {
        var out = "";
        (function walk(node) {
            node.childNodes.forEach(function (n) {
                if (n.nodeType === 3) { out += n.textContent.replace(/\s+/g, " "); return; }
                if (n.nodeType !== 1 || n.matches(CONTROLS + ", script, style, template, .visually-hidden, .dropdown-menu, [type=hidden], [type=password], [type=file]")) return;
                if (n.dataset.export !== undefined) { out += n.dataset.export; return; }
                if (n.tagName === "BR") { out += "\n"; return; }
                var display = getComputedStyle(n).display;
                if (display === "none") return;
                if (n.matches("input[type=checkbox], input[type=radio]")) { out += (n.checked ? "Sim" : "Não") + " "; return; }
                if (n.matches("select")) {
                    // Opção sem valor é só o convite ("Escolha...").
                    out += Array.from(n.selectedOptions).filter(function (o) { return o.value; }).map(function (o) { return o.textContent.trim(); }).join(", ") + " ";
                    return;
                }
                if (n.matches("input, textarea")) { out += n.value.replace(/\s+/g, " ") + " "; return; }
                // Etiquetas vizinhas viram lista ("M.450, M.455"); blocos, linhas separadas.
                var prev = n.previousElementSibling;
                var sep = display === "inline" || display === "contents" ? "" : /^inline/.test(display) ? " " : "\n";
                if (n.matches(".badge") && prev && prev.matches(".badge")) out = out.trimEnd() + ", ";
                else out += sep;
                walk(n);
                out += sep;
            });
        })(cell);
        var text = out.split("\n").map(function (p) { return p.replace(/\s+/g, " ").trim(); }).filter(Boolean).join(" | ");
        if (!text) {
            // Célula só com ícone: vale a dica dele.
            var tip = Array.from(cell.querySelectorAll("i[title], span[title]")).filter(function (n) { return !n.closest(CONTROLS); })[0];
            if (tip) text = tip.title.trim();
        }
        return /^[—–-]$/.test(text) ? "" : text;
    }

    // Células por coluna original, respeitando rowspan/colspan (o valor do rowspan se repete).
    function grid(rows) {
        var carry = [];
        return rows.map(function (row) {
            var line = [], pos = 0;
            carry.forEach(function (c, i) { if (c && c.left > 0) { line[i] = c.cell; c.left--; } });
            Array.from(row.cells).forEach(function (cell) {
                if (row.dataset.colsTagged) { line[+cell.dataset.colI] = cell; return; }
                while (line[pos] !== undefined) pos++;
                for (var k = 0; k < cell.colSpan; k++) {
                    line[pos + k] = k ? null : cell;
                    if (cell.rowSpan > 1) carry[pos + k] = { cell: line[pos + k], left: cell.rowSpan - 1 };
                }
                pos += cell.colSpan;
            });
            return line;
        });
    }

    // Colunas a exportar, na ordem da tela: [{ leaf, title }].
    function exportColumns(table) {
        var t = table._atlasCols, cols = [];
        if (t) {
            t.order.forEach(function (ui) {
                var u = t.units[ui];
                if (u.fixed || t.hidden.has(ui) || u.th.matches("[data-no-export]")) return;
                u.leaves.forEach(function (leaf, k) {
                    cols.push({ leaf: leaf, title: u.label + (u.subs[k] ? " - " + label(u.subs[k]) : "") });
                });
            });
            return cols;
        }
        var lines = grid(Array.from(table.tHead.rows));
        var n = Math.max.apply(null, lines.map(function (l) { return l.length; }));
        for (var i = 0; i < n; i++) {
            var ths = lines.map(function (l) { return l[i]; }).filter(function (c, k, all) { return c && all.indexOf(c) === k; });
            var title = ths.map(label).filter(Boolean).join(" - ");
            if (title && !ths.some(function (c) { return c.matches("[data-no-export]"); })) cols.push({ leaf: i, title: title });
        }
        return cols;
    }

    function csvField(text) {
        // Texto que o Excel leria como fórmula vira texto; números com sinal continuam números.
        if (/^[=@]/.test(text) || (/^[+-]/.test(text) && !/^[+-]?[\d.,]+\s*%?$/.test(text))) text = "'" + text;
        return /[";\r\n]/.test(text) ? '"' + text.replace(/"/g, '""') + '"' : text;
    }

    function tableCsv(table) {
        var rows = Array.from(table.tBodies).reduce(function (all, b) { return all.concat(Array.from(b.rows)); }, []);
        var lines = grid(rows).filter(function (line, i) {
            var r = rows[i];
            // Fora: linhas escondidas por filtro, detalhe expandido e "nenhum registro".
            return getComputedStyle(r).display !== "none" && !(r.cells.length === 1 && r.cells[0].colSpan > 1);
        });
        var cols = exportColumns(table);
        cols.forEach(function (c) {
            c.values = lines.map(function (line) { return line[c.leaf] ? cellText(line[c.leaf]) : ""; });
        });
        // Coluna só de ações (Abrir, Desfazer...): não tem conteúdo a exportar.
        cols = cols.filter(function (c) {
            return c.values.some(Boolean) || !lines.some(function (line) { return line[c.leaf] && line[c.leaf].querySelector(CONTROLS); });
        });
        return [cols.map(function (c) { return csvField(c.title); })].concat(lines.map(function (_, i) {
            return cols.map(function (c) { return csvField(c.values[i]); });
        })).map(function (l) { return l.join(";"); }).join("\r\n") + "\r\n";
    }

    // atlas_<tela>_<título do card>_<aaaammdd>.csv
    function fileName(table) {
        var card = table.closest(".card, .modal-content");
        var title = card && card.querySelector(".card-title, .modal-title");
        var slug = function (text) {
            return text.normalize("NFD").replace(/[\u0300-\u036f]/g, "").toLowerCase().replace(/[^a-z0-9]+/g, "_").replace(/^_+|_+$/g, "").slice(0, 50);
        };
        var page = slug(document.title.split(/ [—|·-] /)[0].replace(/^\(\d+\)\s*/, ""));
        if (title) {
            // Sem a contagem ao lado do título.
            title = title.cloneNode(true);
            title.querySelectorAll(".badge").forEach(function (b) { b.remove(); });
        }
        // Tabela de detalhe (linha expandida): leva o nome da linha que a abriu.
        var cell = table.parentElement.closest("td"), above = cell && cell.parentElement.previousElementSibling;
        var name = above ? Array.from(above.cells).filter(function (c) { return !c.querySelector("input"); }).map(cellText).filter(Boolean)[0] : "";
        name = slug(name || (title ? label(title) : ""));
        var d = new Date(), two = function (n) { return String(n).padStart(2, "0"); };
        return ["atlas", page, name === page ? "" : name, d.getFullYear() + two(d.getMonth() + 1) + two(d.getDate())]
            .filter(Boolean).join("_") + ".csv";
    }

    function exportButton(table) {
        var btn = document.createElement("button");
        btn.type = "button";
        btn.className = "btn btn-link btn-sm p-0 text-secondary atlas-cols-btn";
        btn.title = "Exportar esta tabela em CSV (como está na tela: filtros, ordem e colunas visíveis)";
        btn.setAttribute("aria-label", "Exportar esta tabela em CSV");
        btn.setAttribute("data-table-export", "");
        btn.innerHTML = '<i class="bi bi-box-arrow-up"></i>';
        btn.addEventListener("click", function (e) {
            e.stopPropagation(); // tabela dentro de linha clicável
            // BOM: o Excel abre com os acentos certos.
            var url = URL.createObjectURL(new Blob(["\ufeff" + tableCsv(table)], { type: "text/csv;charset=utf-8" }));
            var a = document.createElement("a");
            a.href = url;
            a.download = fileName(table);
            document.body.appendChild(a);
            a.click();
            a.remove();
            setTimeout(function () { URL.revokeObjectURL(url); }, 10000);
        });
        return btn;
    }

    function buildControl(t) {
        var wrap = document.createElement("div");
        wrap.className = "dropdown atlas-cols d-inline-block";
        var btn = document.createElement("button");
        btn.type = "button";
        btn.className = "btn btn-link btn-sm p-0 text-secondary atlas-cols-btn";
        btn.setAttribute("data-bs-toggle", "dropdown");
        btn.setAttribute("data-bs-auto-close", "outside");
        btn.setAttribute("data-bs-popper-config", JSON.stringify({ strategy: "fixed" }));
        btn.setAttribute("aria-expanded", "false");
        btn.setAttribute("aria-label", "Escolher colunas da tabela");
        btn.innerHTML = '<i class="bi bi-layout-three-columns"></i>';
        var menu = document.createElement("div");
        menu.className = "dropdown-menu dropdown-menu-end p-2 small atlas-cols-menu";
        menu.innerHTML =
            '<div class="text-secondary mb-1">Colunas visíveis</div>' +
            '<div data-cols-list></div>' +
            '<div class="dropdown-divider"></div>' +
            '<div class="text-secondary mb-1"><i class="bi bi-arrows-move"></i> Arraste o cabeçalho para mudar a ordem.</div>' +
            '<button type="button" class="btn btn-link btn-sm p-0" data-cols-reset>Restaurar padrão</button>';
        wrap.appendChild(btn);
        wrap.appendChild(menu);
        t.button = btn;
        t.menu = menu;
        menu.querySelector("[data-cols-reset]").addEventListener("click", function () {
            t.movableOrder = defaultOrder(t);
            t.hidden.clear();
            save(t);
        });
        place(t.table, wrap);
    }

    // No card: junto às ferramentas do título; fora de card: barra fina acima da tabela.
    function place(table, wrap) {
        var group = document.createElement("div");
        group.className = "atlas-table-tools";
        if (wrap) group.appendChild(wrap);
        group.appendChild(exportButton(table));
        var parent = table.parentElement;
        var box = parent.matches(".table-responsive, .table-scroll, .card-body") && parent.children.length === 1
            ? parent : table;
        var header = box.previousElementSibling;
        if (box !== table && header && header.classList.contains("card-header")) {
            var tools = header.querySelector(".card-tools");
            if (!tools) {
                tools = document.createElement("div");
                tools.className = "card-tools";
                header.appendChild(tools);
            }
            group.classList.add("ms-2");
            tools.appendChild(group);
        } else {
            var bar = document.createElement("div");
            bar.className = "atlas-cols-bar";
            bar.appendChild(group);
            box.parentElement.insertBefore(bar, box);
        }
    }

    function enableDrag(t) {
        var head = t.table.tHead;
        var dragging = null;
        function unitOf(e) {
            var th = e.target.closest && e.target.closest("th");
            if (!th || !head.contains(th)) return null;
            var u = t.units.filter(function (x) { return x.th === th || x.subs.indexOf(th) >= 0; })[0];
            return u && !u.fixed ? u : null;
        }
        function target(e) {
            var u = unitOf(e);
            if (dragging === null || !u || u.i === dragging) return null;
            var r = u.th.getBoundingClientRect();
            return { u: u, after: e.clientX > r.left + r.width / 2 };
        }
        function clear() {
            head.querySelectorAll(".atlas-col-drop-before, .atlas-col-drop-after").forEach(function (th) {
                th.classList.remove("atlas-col-drop-before", "atlas-col-drop-after");
            });
        }
        head.addEventListener("dragstart", function (e) {
            var u = unitOf(e);
            if (!u) return;
            dragging = u.i;
            u.th.classList.add("atlas-col-dragging");
            e.dataTransfer.effectAllowed = "move";
            try { e.dataTransfer.setData("text/plain", u.label); } catch (err) { /* navegador antigo */ }
        });
        head.addEventListener("dragover", function (e) {
            var tg = target(e);
            clear();
            if (!tg) return;
            e.preventDefault();
            e.dataTransfer.dropEffect = "move";
            tg.u.th.classList.add(tg.after ? "atlas-col-drop-after" : "atlas-col-drop-before");
        });
        head.addEventListener("drop", function (e) {
            var tg = target(e);
            clear();
            if (!tg) return;
            e.preventDefault();
            var order = t.movableOrder.filter(function (i) { return i !== dragging; });
            order.splice(order.indexOf(tg.u.i) + (tg.after ? 1 : 0), 0, dragging);
            t.movableOrder = order;
            save(t);
        });
        head.addEventListener("dragend", function () {
            clear();
            head.querySelectorAll(".atlas-col-dragging").forEach(function (th) { th.classList.remove("atlas-col-dragging"); });
            dragging = null;
        });
    }

    function init(table) {
        if (!table || table.dataset.colsReady || table.matches(".calendar, [data-no-columns]")) return;
        var built = units(table);
        if (!built) {
            // Poucas colunas ou cabeçalho fora do padrão: sem seletor, só a exportação.
            if (table.tHead && table.tHead.rows.length) {
                table.dataset.colsReady = "1";
                place(table, null);
            }
            return;
        }
        table.dataset.colsReady = "1";
        var seen = {};
        built.list.forEach(function (u) {
            var key = u.label || "#" + u.i;
            seen[key] = (seen[key] || 0) + 1;
            u.key = seen[key] > 1 ? key + "#" + seen[key] : key;
            u.fixed = u.label === "";
        });
        // Tabela dentro de outra (detalhe expandido): todas as internas iguais dividem a escolha.
        var nested = table.parentElement && table.parentElement.closest("td");
        var where = table.id || (nested ? "interna" : "t" + Array.from(document.querySelectorAll("table"))
            .filter(function (x) { return !(x.parentElement && x.parentElement.closest("td")); }).indexOf(table));
        var t = {
            table: table, units: built.list, leaves: built.leaves, id: ++seq,
            // A assinatura (títulos) separa variações da mesma tela, ex.: com/sem caixa de seleção.
            key: PREFIX + location.pathname + ":" + where + ":" + built.list.map(function (u) { return u.key; }).join("|")
        };
        t.units.forEach(function (u) {
            if (u.fixed) return;
            u.th.draggable = true;
            u.th.classList.add("atlas-col-draggable");
        });
        load(t);
        (byKey[t.key] = byKey[t.key] || []).push(t);
        table._atlasCols = t;
        buildControl(t);
        enableDrag(t);
        arrange(t);
    }

    function scan(root) {
        if (root.matches && root.matches("table")) init(root);
        if (root.querySelectorAll) root.querySelectorAll("table").forEach(init);
    }

    // Para a ordenação (atlas.js): posição atual, nas linhas, da coluna deste cabeçalho.
    window.atlasColumnIndex = function (th) {
        var t = owner(th);
        if (!t || !t.leafOrder) return -1;
        var u = t.units.filter(function (x) { return x.th === th || x.subs.indexOf(th) >= 0; })[0];
        if (!u) return -1;
        var leaf = u.th === th ? u.leaves[0] : u.leaves[u.subs.indexOf(th)];
        return t.leafOrder.indexOf(leaf);
    };

    function owner(node) {
        var table = node.closest && node.closest("table");
        return table && table._atlasCols;
    }

    document.addEventListener("DOMContentLoaded", function () {
        scan(document);
        // Tabelas e linhas que chegam depois (fragmentos, linhas montadas por script).
        new MutationObserver(function (mutations) {
            mutations.forEach(function (m) {
                m.addedNodes.forEach(function (node) {
                    if (node.nodeType !== 1 || node.matches("td, th")) return; // células movidas aqui
                    if (node.matches("tr")) {
                        var t = owner(node);
                        if (t) arrangeRow(t, node);
                        return;
                    }
                    scan(node);
                    var t2 = owner(node);
                    if (t2 && node.querySelectorAll) {
                        node.querySelectorAll("tr").forEach(function (r) {
                            if (r.closest("table") === t2.table) arrangeRow(t2, r);
                        });
                    }
                });
            });
        }).observe(document.body, { childList: true, subtree: true });
    });
})();
