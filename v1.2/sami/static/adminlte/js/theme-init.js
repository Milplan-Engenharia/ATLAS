// Aplica o tema claro/escuro antes da página desenhar (evita "piscar" o tema errado).
// Mesmo comportamento do script inline das páginas de exemplo do AdminLTE 4.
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
