// Nome do colaborador pela matrícula, em qualquer tela (rota colaborador.matricula).
//
// Campo de matrícula: <input data-matricula-lookup>. O nome vai para o [data-matricula-nome] do
// mesmo bloco — o elemento mais próximo com [data-matricula-scope] (linha da tabela, modal) ou o
// formulário. Opcionais no bloco: [data-matricula-cc] (centro de custo) e [data-matricula-hint]
// (mensagem). Busca ao digitar (pausa de 600 ms, a partir de 3 caracteres) e ao sair do campo.
// Só troca um nome vazio ou preenchido por esta busca: nome digitado à mão fica. Matrícula com
// mais de um registro (outra filial, readmissão): fica o ativo e os outros viram sugestões do
// campo de nome. Funciona também com campos criados depois (eventos no document).
(function () {
    var URL_LOOKUP = document.documentElement.dataset.matriculaUrl || "/colaborador/matricula";
    var timers = new WeakMap();
    var seq = 0;

    function scopeOf(input) {
        return input.closest("[data-matricula-scope]") || input.form || document;
    }

    function label(c) {
        return c.nome + (c.filial ? " — " + c.filial : "") + (c.demitido ? " (desligado)" : "");
    }

    function hint(scope, input, text, cls) {
        var el = scope.querySelector("[data-matricula-hint]");
        input.title = text || "";
        if (el) {
            el.textContent = text || "";
            el.className = el.className.replace(/\btext-\S+/g, "").trim() + (cls ? " " + cls : "");
        }
    }

    function suggestions(nome, list) {
        var id = nome.getAttribute("list");
        if (list.length < 2) {
            if (id && id.indexOf("matricula-opcoes-") === 0) nome.removeAttribute("list");
            return;
        }
        if (!id || id.indexOf("matricula-opcoes-") !== 0) {
            id = "matricula-opcoes-" + (++seq);
            nome.setAttribute("list", id);
        }
        var dl = document.getElementById(id) || document.body.appendChild(document.createElement("datalist"));
        dl.id = id;
        dl.innerHTML = "";
        list.forEach(function (c) {
            var opt = document.createElement("option");
            opt.value = c.nome;
            opt.label = label(c);
            dl.appendChild(opt);
        });
    }

    function fill(field, value) {
        if (!field) return;
        var canReplace = !field.value.trim() || field.dataset.matriculaFilled === field.value;
        if (!canReplace) return;
        field.value = value || "";
        field.dataset.matriculaFilled = field.value;
        field.dispatchEvent(new Event("input", { bubbles: true }));
        field.dispatchEvent(new Event("change", { bubbles: true }));
    }

    function lookup(input) {
        var value = input.value.trim();
        if (!value || value === input.dataset.matriculaLast) return;
        input.dataset.matriculaLast = value;
        var scope = scopeOf(input);
        var nome = scope.querySelector("[data-matricula-nome]");
        if (!nome) return;
        hint(scope, input, "Buscando no cadastro de colaboradores...", "text-secondary");
        fetch(URL_LOOKUP + "?matricula=" + encodeURIComponent(value), {
            headers: { "X-Requested-With": "fetch" }, credentials: "same-origin",
        })
            .then(function (r) { return r.json(); })
            .then(function (data) {
                if (input.value.trim() !== value) return; // a pessoa já digitou outra matrícula
                if (!data.ok) { hint(scope, input, data.message, "text-warning-emphasis"); return; }
                var list = data.colaboradores;
                var best = list.filter(function (c) { return !c.demitido; })[0] || list[0];
                fill(nome, best.nome);
                fill(scope.querySelector("[data-matricula-cc]"), best.centro_custo);
                suggestions(nome, list);
                var text = "Encontrado: " + label(best) + "." +
                    (list.length > 1 ? " A matrícula tem " + list.length + " registros: veja as sugestões no nome." : "");
                hint(scope, input, text, best.demitido ? "text-warning-emphasis" : "text-success");
            })
            .catch(function () {
                hint(scope, input, "Não foi possível consultar o cadastro agora. Digite o nome.", "text-warning-emphasis");
            });
    }

    document.addEventListener("input", function (e) {
        var input = e.target.closest && e.target.closest("[data-matricula-lookup]");
        if (!input) return;
        clearTimeout(timers.get(input));
        if (input.value.trim().length < 3) return;
        timers.set(input, setTimeout(function () { lookup(input); }, 600));
    });
    document.addEventListener("change", function (e) {
        var input = e.target.closest && e.target.closest("[data-matricula-lookup]");
        if (input) { clearTimeout(timers.get(input)); lookup(input); }
    });
})();
