"""Catálogo das ferramentas do ATLAS (categorias do menu "Auditoria" e seus módulos).

Fonte única para o menu lateral, a tela Início e os rótulos de módulo da tela
Registro — ao criar um módulo novo, basta registrá-lo aqui.

`endpoint` = None marca um módulo planejado, ainda não implementado. Uma categoria sem
nenhum módulo com endpoint aparece como "Em desenvolvimento".

Categorias e módulos são sempre exibidos em ordem alfabética (sem diferenciar acentos e
maiúsculas), independentemente da ordem em que são cadastrados abaixo — exceto o módulo
marcado com `first` (o "Geral" de cada seção), que vem antes dos demais, e as categorias
ainda sem nenhum módulo implantado ("em breve"), que ficam no fim. O `id` do módulo
(ex.: "modulo6") é só interno — fica no audit_log e nas URLs; a tela mostra só o `label`.
Clicar numa categoria no menu só a expande: toda tela é um módulo.
"""
import unicodedata
from dataclasses import dataclass, field


@dataclass(frozen=True)
class ToolModule:
    id: str  # identificador interno (blueprint, url_prefix, audit_log.module)
    label: str  # nome de exibição
    endpoint: str | None = None
    description: str = ""
    # Permissão do cadastro de usuários exigida para ver o módulo (User.PERMISSIONS); None = todos.
    permission: str | None = None
    first: bool = False  # vem antes dos demais módulos da seção (ex.: "Geral")
    # Nome na tela Registro e nos e-mails (o padrão é o label; os "Geral" usam o nome da seção,
    # como antes de virarem módulo, para os registros antigos e novos ficarem iguais).
    log_label: str | None = None

    @property
    def available(self) -> bool:
        return self.endpoint is not None

    def visible_to(self, user) -> bool:
        return self.permission is None or bool(user and user.is_authenticated and user.has_permission(self.permission))


@dataclass(frozen=True)
class ToolCategory:
    id: str
    label: str
    description: str = ""
    modules: tuple[ToolModule, ...] = field(default_factory=tuple)
    # Separador do menu lateral em que a seção aparece (MENU_GROUPS).
    group: str = "auditoria"

    @property
    def available(self) -> bool:
        return any(m.available for m in self.modules)

    def contains(self, blueprint: str) -> bool:
        """A tela atual (blueprint) é de um dos módulos da categoria (menu aberto/ativo)."""
        return bool(blueprint) and any(m.id == blueprint for m in self.modules)


def alphabetical_key(text: str) -> str:
    """Chave de ordenação alfabética sem acentos e sem diferenciar maiúsculas."""
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch)).casefold()


def _category(
    id: str,
    label: str,
    description: str = "",
    modules: tuple[ToolModule, ...] = (),
    group: str = "auditoria",
) -> ToolCategory:
    sorted_modules = tuple(sorted(modules, key=lambda m: (not m.first, alphabetical_key(m.label))))
    return ToolCategory(id, label, description, sorted_modules, group)


# Separadores do menu lateral, na ordem: (id, rótulo).
MENU_GROUPS = (("auditoria", "AUDITORIA"), ("acompanhamento", "ACOMPANHAMENTO"))


_CATEGORIES = (
    _category(
        "pc_lock",
        "Dispositivos",
        "Auditoria e bloqueio remoto de notebooks e desktops via Absolute.",
        (
            # Todos os dispositivos com agente ativo (blueprint "geral"; antes era a tela da seção).
            ToolModule(
                "geral",
                "Geral",
                "geral.index",
                "Todos os dispositivos com agente ativo no Absolute.",
                first=True,
                log_label="Dispositivos",
            ),
            ToolModule(
                "modulo1",
                "Nome do Dispositivo",
                "modulo1.index",
                "Nome da máquina (Easy Inventory) fora do padrão EMC + patrimônio.",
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
                "sophos",
                "Endpoint de Segurança",
                "sophos.index",
                "Máquinas sem o Sophos ou com o Sophos com problema (saúde, serviço, adulteração, sem comunicar).",
                log_label="Endpoint de Segurança (Sophos)",
            ),
            ToolModule(
                "devolucao",
                "Solicitar Devolução",
                "devolucao.index",
                "Devolução de itens locados da EMC pelas obras à sede, com o andamento até a EMC.",
            ),
            ToolModule(
                "locacao",
                "Solicitar Locação",
                "locacao.index",
                "Pedido de equipamentos locados da EMC (desktop, monitor, notebook, tablet), com aprovação da sede e o "
                "recebimento de cada vaga.",
            ),
            ToolModule(
                "desbloqueio",
                "Bloqueio/Desbloqueio",
                "desbloqueio.index",
                "Pedidos de desbloqueio (confere os dados, desbloqueia e guarda o termo assinado) e de bloqueio de máquinas (aprovados pela TI da sede).",
            ),
            ToolModule(
                "modulo5",
                "Envio à Obra",
                "modulo5.index",
                "Máquinas recém-enviadas às filiais, bloqueadas até a TI liberar.",
            ),
        ),
    ),
    # Softwares: Geral = inventário (softwares instalados x blacklist/whitelist; id interno
    # "modulo6" — blueprint, URLs e audit_log já gravados) e Contratados.
    _category(
        "softwares",
        "Softwares",
        "Softwares instalados nas máquinas (Easy Inventory) x blacklist/whitelist definidas pela TI.",
        (
            ToolModule(
                "modulo6",
                "Geral",
                "modulo6.index",
                "Softwares instalados nas máquinas (Easy Inventory) x blacklist/whitelist definidas pela TI.",
                first=True,
                log_label="Softwares",
            ),
            ToolModule(
                "contratados",
                "Contratados",
                "contratados.index",
                "Licenças de software contratadas, colaboradores que as usam e vencimentos.",
            ),
        ),
    ),
    # Microsoft 365: licenças do tenant e solicitações feitas pelo Widget de Licenças.
    _category(
        "microsoft",
        "Microsoft",
        "Licenças do Microsoft 365, solicitações do Widget de Licenças e rateio da fatura da Lattine.",
        (
            ToolModule(
                "m365",
                "Movimentações de Licenças",
                "m365.index",
                "Licenças contratadas e em uso ao longo do tempo e solicitações de licenças.",
            ),
            ToolModule(
                "faturamento",
                "Faturamento",
                "faturamento.index",
                "Rateio da fatura da Lattine entre obras e sede: licenças por conta e armazenamento por obra.",
                permission="faturamento",
            ),
        ),
    ),
    _category("rede", "Rede", "Ferramentas de infraestrutura de rede."),
    # Separador "Acompanhamento": painéis de acompanhamento (visíveis também para as obras,
    # com os dados só das obras do usuário).
    _category(
        "acompanhamentos",
        "Acompanhamentos",
        "Painéis de acompanhamento dos custos e do parque por obra.",
        (
            ToolModule(
                "acompanhamento_emc",
                "EMC",
                "acompanhamento_emc.index",
                "Equipamentos locados da EMC por obra: custos, aquisições, devoluções e o limite mensal do orçamento.",
                log_label="Acompanhamentos > EMC",
            ),
            # Só sede (fora de OBRA_MODULES em atlas/obras.py).
            ToolModule(
                "acompanhamento_microsoft",
                "Microsoft",
                "acompanhamento_microsoft.index",
                "Contas de e-mail por filial, licenças em uso, inconsistências e o histórico de alterações.",
                log_label="Acompanhamentos > Microsoft",
            ),
        ),
        group="acompanhamento",
    ),
    _category(
        "telefonia",
        "Telefonia",
        "Ferramentas de telefonia móvel.",
        (
            ToolModule(
                "telefonia_faturamento",
                "Faturamento",
                "telefonia_faturamento.index",
                "Rateio da conta das operadoras (Vivo, Claro) por linha e centro de custo.",
                permission="faturamento",
                log_label="Telefonia > Faturamento",
            ),
        ),
    ),
)

# Seções com módulo implantado em ordem alfabética; as "em breve" (sem nenhum) no fim.
TOOL_CATEGORIES: tuple[ToolCategory, ...] = tuple(
    sorted(_CATEGORIES, key=lambda c: (not c.available, alphabetical_key(c.label)))
)

def visible_categories(user) -> tuple[ToolCategory, ...]:
    """Catálogo sem os módulos que o usuário não tem permissão de ver (menu e tela Início)."""
    from dataclasses import replace

    from atlas.obras import OBRA_CATEGORIES, OBRA_MODULES

    obra = bool(user and user.is_authenticated and user.is_obra)
    return tuple(
        replace(c, modules=tuple(m for m in c.modules if m.visible_to(user) and (not obra or m.id in OBRA_MODULES)))
        for c in TOOL_CATEGORIES
        if not obra or c.id in OBRA_CATEGORIES
    )


MODULE_LABELS: dict[str, str] = {m.id: m.log_label or m.label for c in TOOL_CATEGORIES for m in c.modules}
