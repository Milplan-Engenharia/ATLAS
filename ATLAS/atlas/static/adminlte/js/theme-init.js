// Aplica o tema claro/escuro antes da página desenhar (evita "piscar" o tema errado).
// Mesmo comportamento do script inline das páginas de exemplo do AdminLTE 4.
(function () {
    // Preferências gravadas quando o sistema se chamava SAMI ("sami.*") passam para "atlas.*".
    try {
        for (var i = localStorage.length - 1; i >= 0; i--) {
            var k = localStorage.key(i);
            if (k && k.indexOf("sami.") === 0) {
                var novo = "atlas." + k.substring(5);
                if (localStorage.getItem(novo) === null) localStorage.setItem(novo, localStorage.getItem(k));
                localStorage.removeItem(k);
            }
        }
    } catch (e) {
        // armazenamento indisponível
    }
})();

(function () {
    var root = document.documentElement;
    var stored = null;
    try {
        stored = localStorage.getItem("lte-theme");
    } catch (e) {
        // armazenamento indisponível (janela privada etc.)
    }
    var resolved = "light";
    if (stored === "dark" || stored === "light") {
        resolved = stored;
    } else if (window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches) {
        resolved = "dark";
    }
    root.setAttribute("data-bs-theme", resolved);
    root.style.colorScheme = resolved;
    root.setAttribute("data-lte-theme-resolved", "");
})();
