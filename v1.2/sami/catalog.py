"""Catálogo das ferramentas do SAMI (categorias do menu "Auditoria" e seus módulos).

Fonte única para o menu lateral, a tela Início e os rótulos de módulo da tela
Registro — ao criar um módulo novo, basta registrá-lo aqui.

`endpoint` = None marca um módulo planejado, ainda não implementado. Uma categoria sem
nenhum módulo com endpoint aparece como "Em desenvolvimento".

Categorias e módulos são sempre exibidos em ordem alfabética (sem diferenciar acentos e
maiúsculas), independentemente da ordem em que são cadastrados abaixo. O `id` do módulo
(ex.: "modulo6") é só interno — fica no audit_log e nas URLs; a tela mostra só o `label`.
"""
import unicodedata
from dataclasses import dataclass, field


@dataclass(frozen=True)
class ToolModule:
    id: str  # identificador interno (blueprint, url_prefix, audit_log.module)
    label: str  # nome de exibição
    endpoint: str | None = None
    description: str = ""

    @property
    def available(self) -> bool:
        return self.endpoint is not None


@dataclass(frozen=True)
class ToolCategory:
    id: str
    label: str
    description: str = ""
    modules: tuple[ToolModule, ...] = field(default_factory=tuple)

    @property
    def available(self) -> bool:
        return any(m.available for m in self.modules)


def alphabetical_key(text: str) -> str:
    """Chave de ordenação alfabética sem acentos e sem diferenciar maiúsculas."""
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch)).casefold()


def _category(id: str, label: str, description: str = "", modules: tuple[ToolModule, ...] = ()) -> ToolCategory:
    return ToolCategory(id, label, description, tuple(sorted(modules, key=lambda m: alphabetical_key(m.label))))


_CATEGORIES = (
    _category(
        "pc_lock",
        "Dispositivos",
        "Auditoria e bloqueio remoto de notebooks e desktops via Absolute.",
        (
            ToolModule(
                "geral",
                "Geral",
                "geral.index",
                "Todos os dispositivos com agente ativo, para bloqueio e desbloqueio.",
            ),
            ToolModule(
                "modulo1",
                "Computer Name",
                "modulo1.index",
                "Nome da máquina fora do padrão EMC + patrimônio.",
            ),
            ToolModule("modulo2", "User Login", None, "Usuário logado x colaborador responsável."),
            ToolModule("modulo3", "Active Register", None, "Máquina sem registro ativo no Protheus."),
            ToolModule(
                "modulo4",
                "Windows 10",
                "modulo4.index",
                "Máquinas ainda no Windows 10 (fim de suporte).",
            ),
            ToolModule(
                "modulo5",
                "Envio à Obra",
                "modulo5.index",
                "Máquinas recém-enviadas às filiais, bloqueadas até a TI liberar.",
            ),
            ToolModule(
                "modulo6",
                "Softwares",
                "modulo6.index",
                "Softwares instalados x blacklist/whitelist definidas pela TI.",
            ),
        ),
    ),
    _category("rede", "Rede", "Ferramentas de infraestrutura de rede."),
    _category("telefonia", "Telefonia", "Ferramentas de telefonia móvel."),
)

TOOL_CATEGORIES: tuple[ToolCategory, ...] = tuple(sorted(_CATEGORIES, key=lambda c: alphabetical_key(c.label)))

MODULE_LABELS: dict[str, str] = {m.id: m.label for c in TOOL_CATEGORIES for m in c.modules}
