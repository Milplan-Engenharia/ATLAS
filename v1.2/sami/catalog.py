"""Catálogo das ferramentas do SAMI (categorias do menu "Ferramentas" e seus módulos).

Fonte única para o menu do cabeçalho, a tela Início e os rótulos de módulo da tela
Registro — ao criar um módulo novo, basta registrá-lo aqui.

`endpoint` = None marca um módulo planejado, ainda não implementado. Uma categoria sem
nenhum módulo com endpoint aparece como "Em desenvolvimento".
"""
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


TOOL_CATEGORIES: tuple[ToolCategory, ...] = (
    ToolCategory(
        id="pc_lock",
        label="Bloqueio",
        description="Auditoria e bloqueio remoto de notebooks e desktops via Absolute.",
        modules=(
            ToolModule(
                "modulo1",
                "Módulo 1 — Computer Name",
                "modulo1.index",
                "Nome da máquina fora do padrão EMC + patrimônio.",
            ),
            ToolModule("modulo2", "Módulo 2 — User Login", None, "Usuário logado x colaborador responsável."),
            ToolModule("modulo3", "Módulo 3 — Active Register", None, "Máquina sem registro ativo no Protheus."),
            ToolModule(
                "modulo4",
                "Módulo 4 — Windows 10",
                "modulo4.index",
                "Máquinas ainda no Windows 10 (fim de suporte).",
            ),
            ToolModule(
                "modulo5",
                "Módulo 5 — Envio à Obra",
                "modulo5.index",
                "Máquinas recém-enviadas às filiais, bloqueadas até a TI liberar.",
            ),
            ToolModule(
                "modulo6",
                "Módulo 6 — Softwares",
                "modulo6.index",
                "Softwares instalados x blacklist/whitelist definidas pela TI.",
            ),
        ),
    ),
    ToolCategory(id="rede", label="Rede", description="Ferramentas de infraestrutura de rede."),
    ToolCategory(id="telefonia", label="Telefonia", description="Ferramentas de telefonia móvel."),
)

MODULE_LABELS: dict[str, str] = {m.id: m.label for c in TOOL_CATEGORIES for m in c.modules}
