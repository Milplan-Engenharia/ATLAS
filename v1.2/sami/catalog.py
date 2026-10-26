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
    # Tela aberta ao clicar na própria categoria no menu (ex.: Dispositivos -> lista de todos
    # os dispositivos; Softwares -> tela de softwares, sem submódulos) e o id usado por ela
    # no blueprint/audit_log.
    endpoint: str | None = None
    landing_id: str | None = None

    @property
    def available(self) -> bool:
        return self.endpoint is not None or any(m.available for m in self.modules)

    def contains(self, blueprint: str) -> bool:
        """A tela atual (blueprint) é a da categoria ou de um dos seus módulos (menu aberto/ativo)."""
        return bool(blueprint) and (blueprint == self.landing_id or any(m.id == blueprint for m in self.modules))


def alphabetical_key(text: str) -> str:
    """Chave de ordenação alfabética sem acentos e sem diferenciar maiúsculas."""
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch)).casefold()


def _category(
    id: str,
    label: str,
    description: str = "",
    modules: tuple[ToolModule, ...] = (),
    endpoint: str | None = None,
    landing_id: str | None = None,
) -> ToolCategory:
    sorted_modules = tuple(sorted(modules, key=lambda m: alphabetical_key(m.label)))
    return ToolCategory(id, label, description, sorted_modules, endpoint, landing_id)


_CATEGORIES = (
    _category(
        "pc_lock",
        "Dispositivos",
        "Auditoria e bloqueio remoto de notebooks e desktops via Absolute.",
        (
            ToolModule(
                "modulo1",
                "Nome do Dispositivo",
                "modulo1.index",
                "Nome da máquina fora do padrão EMC + patrimônio.",
            ),
            ToolModule("modulo2", "User Login", None, "Usuário logado x colaborador responsável."),
            ToolModule("modulo3", "Registros Ativo", None, "Máquina sem registro ativo no Protheus."),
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
        ),
        # Clicar em "Dispositivos" abre todos os dispositivos com agente ativo (blueprint "geral").
        endpoint="geral.index",
        landing_id="geral",
    ),
    # Softwares: o clique na seção abre o inventário (softwares instalados x blacklist/whitelist;
    # id interno "modulo6" — blueprint, URLs e audit_log já gravados); submódulo Contratados.
    _category(
        "softwares",
        "Softwares",
        "Softwares instalados nas máquinas (Absolute) x blacklist/whitelist definidas pela TI.",
        (
            ToolModule(
                "contratados",
                "Contratados",
                "contratados.index",
                "Licenças de software contratadas, colaboradores que as usam e vencimentos.",
            ),
        ),
        endpoint="modulo6.index",
        landing_id="modulo6",
    ),
    # Microsoft 365: licenças do tenant e solicitações feitas pelo Widget de Licenças.
    _category(
        "microsoft",
        "Microsoft",
        "Licenças do Microsoft 365 e solicitações do Widget de Licenças.",
        (
            ToolModule(
                "m365",
                "Movimentações de Licenças",
                "m365.index",
                "Licenças contratadas e em uso ao longo do tempo e solicitações de licenças.",
            ),
        ),
    ),
    _category("rede", "Rede", "Ferramentas de infraestrutura de rede."),
    _category("telefonia", "Telefonia", "Ferramentas de telefonia móvel."),
)

TOOL_CATEGORIES: tuple[ToolCategory, ...] = tuple(sorted(_CATEGORIES, key=lambda c: alphabetical_key(c.label)))

MODULE_LABELS: dict[str, str] = {
    **{c.landing_id: c.label for c in TOOL_CATEGORIES if c.landing_id},
    **{m.id: m.label for c in TOOL_CATEGORIES for m in c.modules},
}
