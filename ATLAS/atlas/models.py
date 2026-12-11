from datetime import datetime

from flask_login import UserMixin
from werkzeug.security import check_password_hash, generate_password_hash

from atlas.extensions import db


class User(UserMixin, db.Model):
    __tablename__ = "users"

    id = db.Column(db.Integer, primary_key=True)
    # Login. Não é editável depois do cadastro: o log de auditoria (AuditLog.performed_by)
    # grava o login como texto, então renomear quebraria o vínculo com o histórico.
    username = db.Column(db.String(80), unique=True, nullable=False)
    password_hash = db.Column(db.String(255), nullable=False)
    first_name = db.Column(db.String(80), nullable=False, default="")
    last_name = db.Column(db.String(120), nullable=False, default="")
    email = db.Column(db.String(255), nullable=True, unique=True)
    # Usuário desativado não entra no ATLAS (e perde a sessão aberta — atlas/auth.py).
    # Não há exclusão: desativar preserva o vínculo com o log de auditoria.
    active = db.Column(db.Boolean, nullable=False, default=True)
    # Só administradores acessam Usuários e Configurações (atlas/auth.py::require_admin).
    is_admin = db.Column(db.Boolean, nullable=False, default=False)
    # Permissão "Faturamento": Microsoft > Faturamento e as próximas telas de faturamento
    # (atlas/auth.py::require_permission, ToolModule.permission). Administradores já têm todas.
    can_faturamento = db.Column(db.Boolean, nullable=False, default=False)
    # Permissão "Licenças de software": Softwares > Contratados (cadastrar, renovar, trocar
    # colaborador, ver chaves de ativação).
    can_licencas = db.Column(db.Boolean, nullable=False, default=False)
    # Permissão "Editor": Novidades — gerar, revisar, editar e publicar os patch notes e ver
    # quem leu cada edição (atlas/blueprints/novidades.py).
    can_patch_notes = db.Column(db.Boolean, nullable=False, default=False)
    # Perfil "sede" (acesso ao ATLAS como sempre), "obra" (só a seção Dispositivos, sem
    # bloqueio/desbloqueio e só com as máquinas das obras marcadas no cadastro — UserObra;
    # regras em atlas/obras.py) ou "widget" (nenhuma tela do ATLAS: só os widgets da área de
    # trabalho, ex.: Consulta de Colaboradores — atlas/blueprints/colaboradores_api.py).
    # Administrador sempre acessa tudo, qualquer que seja o perfil.
    perfil = db.Column(db.String(10), nullable=False, default="sede")
    # Login com conta Microsoft (atlas/entra_login.py): id do objeto do usuário no Entra ID,
    # gravado no primeiro login. Antes disso, a conta é vinculada pelo e-mail do cadastro.
    entra_oid = db.Column(db.String(64), nullable=True, unique=True)
    # Quem entra pela primeira vez com a conta Microsoft fica "pendente" (sem acesso) até um
    # administrador aprovar na tela Usuários; usuários cadastrados antes disso já são "aprovado".
    access_status = db.Column(db.String(10), nullable=False, default="aprovado")
    access_requested_at = db.Column(db.DateTime, nullable=True)
    access_decided_at = db.Column(db.DateTime, nullable=True)
    access_decided_by = db.Column(db.String(80), nullable=True)
    last_login_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, nullable=True)
    updated_by = db.Column(db.String(80), nullable=True)

    obras = db.relationship("UserObra", cascade="all, delete-orphan", order_by="UserObra.filial")

    ACCESS_PENDING = "pendente"
    ACCESS_APPROVED = "aprovado"
    ACCESS_REJECTED = "recusado"
    ACCESS_LABELS = {ACCESS_PENDING: "Aguardando aprovação", ACCESS_APPROVED: "Aprovado", ACCESS_REJECTED: "Recusado"}

    @property
    def is_approved(self) -> bool:
        return self.access_status == self.ACCESS_APPROVED

    PERFIL_SEDE = "sede"
    PERFIL_OBRA = "obra"
    PERFIL_WIDGET = "widget"
    PERFIL_LABELS = {PERFIL_SEDE: "Sede", PERFIL_OBRA: "Obra", PERFIL_WIDGET: "Widget"}

    @property
    def is_obra(self) -> bool:
        """Usuário de obra (acesso restrito). Administrador nunca é tratado como obra."""
        return self.perfil == self.PERFIL_OBRA and not self.is_admin

    @property
    def is_widget_only(self) -> bool:
        """Perfil Widget: não entra no ATLAS pelo navegador, só nos widgets da área de trabalho.
        Administrador nunca é tratado como widget."""
        return self.perfil == self.PERFIL_WIDGET and not self.is_admin

    @property
    def is_sede(self) -> bool:
        """Analista da sede (perfil Sede ou administrador)."""
        return self.is_admin or self.perfil == self.PERFIL_SEDE

    @property
    def obra_filiais(self) -> list[str]:
        return [o.filial for o in self.obras]

    @property
    def perfil_label(self) -> str:
        return self.PERFIL_LABELS.get(self.perfil, self.perfil)

    @property
    def is_active(self) -> bool:
        # Flask-Login: login_user() recusa usuários com is_active = False.
        return bool(self.active)

    @property
    def full_name(self) -> str:
        return f"{self.first_name} {self.last_name}".strip()

    # Permissões por tela, além do perfil (id -> (rótulo, descrição)). Cada uma é a coluna can_<id>.
    PERMISSIONS = {
        "faturamento": ("Faturamento", "Microsoft > Faturamento e as próximas telas de faturamento."),
        "licencas": (
            "Licenças de software",
            "Softwares > Contratados: cadastrar, renovar, trocar colaborador e ver chaves de ativação; "
            "Softwares > Geral: adicionar softwares à blacklist/whitelist.",
        ),
        "patch_notes": ("Editor", "Novidades: revisar, editar e publicar os patch notes."),
    }

    @property
    def can_edit_software_lists(self) -> bool:
        """Adicionar softwares à blacklist/whitelist pela tela Softwares > Geral: administradores
        e quem tem a permissão "Licenças de software". Remover regras continua só em
        Configurações (administradores)."""
        return self.has_permission("licencas")

    def granted(self, permission: str) -> bool:
        """Permissão marcada no cadastro (sem contar o perfil de administrador)."""
        return bool(getattr(self, f"can_{permission}", False))

    def has_permission(self, permission: str) -> bool:
        # Administradores têm todas as permissões.
        return bool(self.is_admin) or self.granted(permission)

    def set_password(self, password: str) -> None:
        self.password_hash = generate_password_hash(password)

    def check_password(self, password: str) -> bool:
        return check_password_hash(self.password_hash, password)


class UserObra(db.Model):
    """Obras (filiais do de-para da EMC, ex.: "M.450") que um usuário de perfil Obra acessa."""

    __tablename__ = "user_obras"
    __table_args__ = (db.UniqueConstraint("user_id", "filial", name="uq_user_obras_user_filial"),)

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    filial = db.Column(db.String(120), nullable=False)


class UserPreference(db.Model):
    """Preferências de tela por usuário (ex.: último estado de filtros e seções da tela
    Softwares). Guardadas no banco, e não no navegador, para acompanharem o analista em
    qualquer computador e não se misturarem quando duas pessoas usam o mesmo PC.
    Acesso por `atlas/preferencias.py`."""

    __tablename__ = "user_preferences"
    __table_args__ = (db.UniqueConstraint("user_id", "key", name="uq_user_preferences_user_key"),)

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    key = db.Column(db.String(80), nullable=False)
    value = db.Column(db.Text, nullable=False, default="null")  # JSON
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class AbsoluteCredential(db.Model):
    """Configuração de acesso à API do Absolute (Documentação: seção 6).

    Linha única (id=1). O client_secret fica sempre cifrado em repouso.
    """

    __tablename__ = "absolute_credential"

    id = db.Column(db.Integer, primary_key=True)
    region = db.Column(db.String(20), nullable=False, default="absolute")
    token_id = db.Column(db.String(255), nullable=False, default="")
    secret_key_encrypted = db.Column(db.Text, nullable=False, default="")
    expires_at = db.Column(db.Date, nullable=True)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    updated_by = db.Column(db.String(80), nullable=True)

    def is_configured(self) -> bool:
        return bool(self.token_id and self.secret_key_encrypted)


class ProtheusCredential(db.Model):
    """Configuração de acesso à view SQL Server do Protheus (Documentação: seção 6)."""

    __tablename__ = "protheus_credential"

    id = db.Column(db.Integer, primary_key=True)
    server = db.Column(db.String(255), nullable=False, default="")
    database = db.Column(db.String(255), nullable=False, default="")
    username = db.Column(db.String(255), nullable=False, default="")
    password_encrypted = db.Column(db.Text, nullable=False, default="")
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    updated_by = db.Column(db.String(80), nullable=True)

    def is_configured(self) -> bool:
        return bool(self.server and self.username)


class ProtheusApiConfig(db.Model):
    """API REST do Protheus para GRAVAR dados no Protheus (Configurações > Conexões > Protheus).

    Uso: registrar na tabela ZZ4 os notebooks e desktops entregues com termo de responsabilidade
    aprovado (atlas/protheus_patrimonios.py). Até dez/2026 a configuração era para o envio das
    licenças de software à tabela ZZY, que foi descontinuado sem ter sido ligado. Separado de
    ProtheusCredential, que é só leitura direto no SQL Server. Linha única (id=1). Senha cifrada.

    Autenticação do REST do Protheus (TOTVS):
    - "basic": Authorization: Basic <usuário:senha> em cada requisição;
    - "oauth2": POST <base_url><token_path>?grant_type=password&username=...&password=...
      devolve access_token, enviado como Authorization: Bearer <token>.
    `tenant_id` vai no cabeçalho "tenantId" ("<empresa>,<filial>", ex.: "01,0101").
    """

    __tablename__ = "protheus_api_config"

    AUTH_BASIC = "basic"
    AUTH_OAUTH2 = "oauth2"
    AUTH_LABELS = {AUTH_BASIC: "Basic (usuário e senha)", AUTH_OAUTH2: "OAuth2 (token do REST do Protheus)"}
    DEFAULT_ENDPOINT = "/api/v1/patrimonio"

    id = db.Column(db.Integer, primary_key=True)
    enabled = db.Column(db.Boolean, nullable=False, default=False)  # envio ligado
    base_url = db.Column(db.String(500), nullable=False, default="")  # ex.: http://srvprotheus:8181/rest
    # Rota que recebe o POST de cada equipamento. No banco a coluna mantém o nome da época das
    # licenças ("licenses_path"): a rota já salva continua valendo e uma versão anterior do ATLAS
    # ainda abre o banco.
    endpoint_path = db.Column("licenses_path", db.String(255), nullable=False, default=DEFAULT_ENDPOINT)
    auth_type = db.Column(db.String(10), nullable=False, default=AUTH_BASIC)
    username = db.Column(db.String(255), nullable=False, default="")
    password_encrypted = db.Column(db.Text, nullable=False, default="")
    token_path = db.Column(db.String(255), nullable=False, default="/api/oauth2/v1/token")
    tenant_id = db.Column(db.String(50), nullable=False, default="")
    timeout_seconds = db.Column(db.Integer, nullable=False, default=30)
    verify_tls = db.Column(db.Boolean, nullable=False, default=True)
    last_test_at = db.Column(db.DateTime, nullable=True)
    last_test_ok = db.Column(db.Boolean, nullable=True)
    last_test_message = db.Column(db.Text, nullable=True)
    updated_at = db.Column(db.DateTime, nullable=True)
    updated_by = db.Column(db.String(80), nullable=True)

    def is_configured(self) -> bool:
        return bool(self.base_url and self.username and self.password_encrypted)

    def url(self, path: str) -> str:
        return self.base_url.rstrip("/") + "/" + (path or "").lstrip("/")


class ProtheusView(db.Model):
    """View do Protheus usada por cada funcionalidade do ATLAS (Configurações > Conexões >
    Protheus) e, se necessário, a consulta SQL que substitui o padrão `SELECT * FROM <view>`
    (atlas/protheus.py). Uma linha por funcionalidade (`feature` = id do módulo)."""

    __tablename__ = "protheus_views"

    id = db.Column(db.Integer, primary_key=True)
    feature = db.Column(db.String(30), unique=True, nullable=False)
    view_name = db.Column(db.String(255), nullable=True)
    custom_sql = db.Column(db.Text, nullable=True)
    updated_at = db.Column(db.DateTime, nullable=True)
    updated_by = db.Column(db.String(80), nullable=True)
    sql_updated_at = db.Column(db.DateTime, nullable=True)
    sql_updated_by = db.Column(db.String(80), nullable=True)


class EmcCredential(db.Model):
    """Configuração de acesso à API de Itens de Contrato da EMC (fornecedor do Absolute).

    Usada para saber se a máquina ainda está contratada e a qual filial (via
    número de contrato) ela pertence. Linha única (id=1).
    """

    __tablename__ = "emc_credential"

    id = db.Column(db.Integer, primary_key=True)
    cnpj = db.Column(db.String(20), nullable=False, default="")
    api_key_encrypted = db.Column(db.Text, nullable=False, default="")
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    updated_by = db.Column(db.String(80), nullable=True)
    # Dias que os snapshots diários da API ficam guardados (1 a 180), como os do Microsoft.
    snapshot_retention_days = db.Column(db.Integer, nullable=False, default=90)
    # Dispositivos > Solicitar Locação (atlas/locacoes.py): endereços da EMC que recebem as
    # solicitações (separados por ";") e a conta do ATLAS que envia.
    locacao_emails = db.Column(db.Text, nullable=True)
    locacao_account_id = db.Column(db.Integer, db.ForeignKey("email_accounts.id"), nullable=True)
    # Modelo do e-mail (vazio = padrão de atlas/locacoes.py; marcadores {{ nome }}).
    locacao_subject_template = db.Column(db.String(500), nullable=True)
    locacao_body_template = db.Column(db.Text, nullable=True)
    locacao_template_updated_at = db.Column(db.DateTime, nullable=True)
    locacao_template_updated_by = db.Column(db.String(80), nullable=True)
    # Modelo do e-mail da Troca (solicitação em que todas as vagas são Troca), editado à parte.
    troca_subject_template = db.Column(db.String(500), nullable=True)
    troca_body_template = db.Column(db.Text, nullable=True)
    troca_template_updated_at = db.Column(db.DateTime, nullable=True)
    troca_template_updated_by = db.Column(db.String(80), nullable=True)
    # Endereços da EMC que recebem só as solicitações de Troca (o responsável lá é outro); vazio =
    # vai para locacao_emails. Mesma conta de envio e mesma cópia (solicitante e aprovador).
    troca_emails = db.Column(db.Text, nullable=True)
    # Texto do destaque {{ aviso_chamado }} de cada modelo (HTML, marcadores {{ nome }}); vazio =
    # AVISO_CHAMADO_PADRAO de atlas/locacoes.py.
    locacao_aviso_template = db.Column(db.Text, nullable=True)
    troca_aviso_template = db.Column(db.Text, nullable=True)

    locacao_account = db.relationship("EmailAccount")

    def is_configured(self) -> bool:
        return bool(self.cnpj and self.api_key_encrypted)


class EmcSnapshot(db.Model):
    """Foto do que a API de Itens de Contrato da EMC devolveu num dia (atlas/emc_snapshots.py).
    Guardada para uso futuro (histórico do parque contratado); hoje só é listada."""

    __tablename__ = "emc_snapshots"

    SOURCE_MANUAL = "manual"
    # Snapshot diário da tarefa "ATLAS - Snapshot EMC". Nenhum snapshot da EMC é apagado por
    # tempo (sem retenção): ficam até alguém excluir. EmcCredential.snapshot_retention_days não
    # é mais usado.
    SOURCE_SCHEDULED = "agendado"
    # "Atualizar dados" de Acompanhamentos > EMC: um por dia (o novo substitui o do mesmo dia).
    SOURCE_PANEL = "painel"
    SOURCE_LABELS = {SOURCE_MANUAL: "Tirado na tela", SOURCE_SCHEDULED: "Diário (agendado)",
                     SOURCE_PANEL: "Atualizar dados (Acompanhamento EMC)"}

    id = db.Column(db.Integer, primary_key=True)
    taken_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)  # UTC
    taken_by = db.Column(db.String(80), nullable=False)
    source = db.Column(db.String(10), nullable=False, default=SOURCE_MANUAL)
    collected_on = db.Column(db.Date, nullable=True)  # dia (Brasília)
    note = db.Column(db.String(255), nullable=True)
    items_count = db.Column(db.Integer, nullable=False, default=0)
    contracts_count = db.Column(db.Integer, nullable=False, default=0)
    total_value = db.Column(db.Float, nullable=True)  # soma do "valor" dos itens
    # Quando o snapshot foi comparado com o anterior para o histórico de movimentação entre
    # obras (atlas/emc_movimentos.py). None = ainda não processado.
    movimentos_em = db.Column(db.DateTime, nullable=True)

    @property
    def label(self) -> str:
        day = self.collected_on.strftime("%d/%m/%Y") if self.collected_on else "?"
        return f"Snapshot nº {self.id} — {day}"


class EmcSnapshotItem(db.Model):
    """Um item de contrato no snapshot: os campos da API e o JSON completo do item."""

    __tablename__ = "emc_snapshot_items"

    id = db.Column(db.Integer, primary_key=True)
    snapshot_id = db.Column(db.Integer, db.ForeignKey("emc_snapshots.id"), nullable=False, index=True)
    serie = db.Column(db.String(100), nullable=True)
    serial_key = db.Column(db.String(8), nullable=True, index=True)
    numero_contrato = db.Column(db.String(50), nullable=True)
    imobilizado = db.Column(db.String(50), nullable=True)
    modelo = db.Column(db.String(255), nullable=True)
    valor = db.Column(db.Float, nullable=True)
    data_inicio = db.Column(db.String(20), nullable=True)
    cnpj = db.Column(db.String(20), nullable=True)
    raw = db.Column(db.Text, nullable=True)  # item como veio da API (JSON)


class EmcItemLocation(db.Model):
    """Onde cada item da EMC estava no último snapshot processado (atlas/emc_movimentos.py):
    contrato (-> filial) e desde quando. Base da comparação com o snapshot seguinte."""

    __tablename__ = "emc_item_locations"

    serie = db.Column(db.String(100), primary_key=True)
    serial_key = db.Column(db.String(8), nullable=True, index=True)
    imobilizado = db.Column(db.String(50), nullable=True)
    modelo = db.Column(db.String(255), nullable=True)
    numero_contrato = db.Column(db.String(50), nullable=True)
    nf_remessa = db.Column(db.String(30), nullable=True)
    since = db.Column(db.Date, nullable=True)  # dia (Brasília) do snapshot em que chegou ao contrato atual
    # True = já estava no contrato no primeiro snapshot processado (está lá desde *pelo menos* `since`).
    since_baseline = db.Column(db.Boolean, nullable=False, default=False)
    last_seen_on = db.Column(db.Date, nullable=True)


class EmcMovement(db.Model):
    """Movimentação de um item da EMC entre contratos/obras, vista na comparação de dois
    snapshots seguidos (atlas/emc_movimentos.py). Fica guardada mesmo depois que a retenção
    apaga os snapshots. Aparece em Dispositivos > Geral."""

    __tablename__ = "emc_movements"

    KIND_ENTRADA = "entrada"  # entrou num contrato (item novo no parque)
    KIND_TRANSFERENCIA = "transferencia"  # mudou de contrato (obra)
    KIND_SAIDA = "saida"  # saiu dos contratos (devolvido à EMC)
    KIND_LABELS = {KIND_ENTRADA: "Entrada", KIND_TRANSFERENCIA: "Transferência", KIND_SAIDA: "Saída (devolvido à EMC)"}
    KIND_ICONS = {KIND_ENTRADA: "bi-box-arrow-in-right", KIND_TRANSFERENCIA: "bi-arrow-left-right",
                  KIND_SAIDA: "bi-box-arrow-right"}

    id = db.Column(db.Integer, primary_key=True)
    serie = db.Column(db.String(100), nullable=False, index=True)
    serial_key = db.Column(db.String(8), nullable=True, index=True)
    imobilizado = db.Column(db.String(50), nullable=True, index=True)
    modelo = db.Column(db.String(255), nullable=True)
    kind = db.Column(db.String(20), nullable=False)
    contrato_origem = db.Column(db.String(50), nullable=True)
    filial_origem = db.Column(db.String(120), nullable=True)  # de-para contrato -> filial na data
    contrato_destino = db.Column(db.String(50), nullable=True)
    filial_destino = db.Column(db.String(120), nullable=True)
    nf_remessa = db.Column(db.String(30), nullable=True)  # nfRemessa da EMC no destino
    previous_on = db.Column(db.Date, nullable=True)  # último snapshot ainda na situação anterior
    detected_on = db.Column(db.Date, nullable=False, index=True)  # snapshot em que a mudança apareceu
    snapshot_id = db.Column(db.Integer, nullable=True)  # sem FK: o snapshot pode ser apagado pela retenção
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)

    @property
    def kind_label(self) -> str:
        return self.KIND_LABELS.get(self.kind, self.kind)

    @property
    def kind_icon(self) -> str:
        return self.KIND_ICONS.get(self.kind, "bi-arrow-right")

    @staticmethod
    def _place(filial, contrato) -> str:
        if not contrato:
            return "—"
        return f"{filial} (contrato {contrato})" if filial else f"contrato {contrato}"

    @property
    def origem_label(self) -> str:
        return "EMC" if self.kind == self.KIND_ENTRADA else self._place(self.filial_origem, self.contrato_origem)

    @property
    def destino_label(self) -> str:
        return "EMC" if self.kind == self.KIND_SAIDA else self._place(self.filial_destino, self.contrato_destino)


class SharePointConfig(db.Model):
    """Acesso à lista do SharePoint com as solicitações de desbloqueio (formulário das
    filiais) — Configurações > SharePoint. Linha única (id=1).

    Login por aplicativo do Microsoft Entra ID (client credentials, Microsoft Graph), com
    permissão de leitura só no site da lista (Sites.Selected). O client secret fica cifrado.
    As colunas do formulário são apontadas pelo nome interno da coluna na lista.
    """

    __tablename__ = "sharepoint_config"

    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.String(64), nullable=False, default="")
    client_id = db.Column(db.String(64), nullable=False, default="")
    client_secret_encrypted = db.Column(db.Text, nullable=False, default="")
    secret_expires_at = db.Column(db.Date, nullable=True)
    site_url = db.Column(db.String(500), nullable=False, default="")
    site_id = db.Column(db.String(255), nullable=True)  # resolvido a partir de site_url
    list_id = db.Column(db.String(64), nullable=True)
    list_name = db.Column(db.String(255), nullable=True)
    list_web_url = db.Column(db.String(1000), nullable=True)
    col_patrimonio = db.Column(db.String(255), nullable=True)
    col_serie = db.Column(db.String(255), nullable=True)
    col_termo = db.Column(db.String(255), nullable=True)  # opcional: anexo fica no item
    # Só respostas enviadas a partir desta data (UTC) são processadas — evita desbloquear
    # testes/respostas antigas ao ligar a função.
    process_since = db.Column(db.DateTime, nullable=True)
    require_attachment = db.Column(db.Boolean, nullable=False, default=True)
    enabled = db.Column(db.Boolean, nullable=False, default=False)
    last_checked_at = db.Column(db.DateTime, nullable=True)
    last_error = db.Column(db.Text, nullable=True)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    updated_by = db.Column(db.String(80), nullable=True)

    def is_configured(self) -> bool:
        return bool(self.tenant_id and self.client_id and self.client_secret_encrypted)

    def is_ready(self) -> bool:
        """Credenciais + lista + colunas obrigatórias apontadas."""
        return bool(self.is_configured() and self.site_id and self.list_id and self.col_patrimonio and self.col_serie)


class UnlockRequest(db.Model):
    """Solicitação de desbloqueio enviada pelas filiais. O ATLAS confere patrimônio x número
    de série, desbloqueia e deixa a solicitação "Aguardando aprovação" até um analista validar
    o termo anexado.

    Duas origens (`origem`):
    - "sharepoint": item da lista do SharePoint (formulário antigo). O termo não é guardado,
      só o link para o item no SharePoint.
    - "atlas": formulário do próprio ATLAS (Dispositivos > Bloqueio/Desbloqueio, atlas/
      blueprints/desbloqueio.py). O termo fica em instance/termos_desbloqueio (`termo_file`),
      que entra no backup (scripts/backup.ps1).
    """

    ORIGEM_SHAREPOINT = "sharepoint"
    ORIGEM_ATLAS = "atlas"
    ORIGEM_LABELS = {ORIGEM_SHAREPOINT: "SharePoint", ORIGEM_ATLAS: "ATLAS"}

    __tablename__ = "unlock_requests"

    STATUS_PENDING = "aguardando_aprovacao"  # desbloqueada, termo ainda não validado
    STATUS_APPROVED = "aprovada"  # termo validado pelo analista
    STATUS_REBLOCKED = "rebloqueada"  # termo inválido: máquina bloqueada de novo
    STATUS_REJECTED = "recusada"  # dados não conferem: não foi desbloqueada
    STATUS_ERROR = "erro"  # dados ok, mas o desbloqueio falhou no Absolute (nova tentativa)
    STATUS_LABELS = {
        STATUS_PENDING: "Aguardando aprovação",
        STATUS_APPROVED: "Aprovada",
        STATUS_REBLOCKED: "Rebloqueada",
        STATUS_REJECTED: "Recusada",
        STATUS_ERROR: "Erro no desbloqueio",
    }

    id = db.Column(db.Integer, primary_key=True)
    sp_item_id = db.Column(db.String(64), unique=True, nullable=False)  # id do item na lista
    sp_item_url = db.Column(db.String(1000), nullable=True)  # abre o item (e o termo anexado)
    termo_urls = db.Column(db.Text, nullable=True)  # links extraídos da coluna do termo, um por linha
    has_attachment = db.Column(db.Boolean, nullable=False, default=False)
    submitted_at = db.Column(db.DateTime, nullable=True, index=True)  # envio do formulário (UTC)
    submitted_by = db.Column(db.String(255), nullable=True)  # e-mail/nome de quem enviou
    patrimonio = db.Column(db.String(50), nullable=True)
    serie = db.Column(db.String(100), nullable=True)
    device_uid = db.Column(db.String(64), nullable=True, index=True)
    device_name = db.Column(db.String(255), nullable=True)
    serial_number = db.Column(db.String(255), nullable=True)  # da máquina no Absolute
    status = db.Column(db.String(30), nullable=False, index=True)
    reason = db.Column(db.Text, nullable=True)  # motivo da recusa/erro/rebloqueio
    attempts = db.Column(db.Integer, nullable=False, default=0)  # tentativas de desbloqueio
    processed_at = db.Column(db.DateTime, nullable=True)
    unlocked_at = db.Column(db.DateTime, nullable=True)
    decided_at = db.Column(db.DateTime, nullable=True)  # aprovação ou rebloqueio
    decided_by = db.Column(db.String(80), nullable=True)
    # E-mail "nova aprovação pendente" já enviado (atlas/notifications.py) — evita repetir.
    notified_at = db.Column(db.DateTime, nullable=True)
    origem = db.Column(db.String(20), nullable=False, default=ORIGEM_SHAREPOINT, index=True)
    matricula = db.Column(db.String(20), nullable=True)  # do colaborador que recebe a máquina
    colaborador_nome = db.Column(db.String(200), nullable=True)
    filial = db.Column(db.String(120), nullable=True, index=True)  # obra da máquina pela EMC (ex.: "M.450")
    # Termo anexado no formulário do ATLAS: nome do arquivo em instance/termos_desbloqueio.
    termo_file = db.Column(db.String(255), nullable=True)
    termo_original_name = db.Column(db.String(255), nullable=True)
    termo_content_type = db.Column(db.String(100), nullable=True)
    submitted_by_user_id = db.Column(db.Integer, nullable=True, index=True)  # usuário do ATLAS que enviou
    # Requisição de bloqueio (freeze) do Absolute que travou a máquina: é dela que vêm a
    # situação do desbloqueio e o código de desbloqueio (atlas/unlock_requests.py).
    freeze_request_uid = db.Column(db.String(64), nullable=True)

    @property
    def status_label(self) -> str:
        return self.STATUS_LABELS.get(self.status, self.status)

    @property
    def origem_label(self) -> str:
        return self.ORIGEM_LABELS.get(self.origem, self.origem or "")

    @property
    def is_atlas(self) -> bool:
        return self.origem == self.ORIGEM_ATLAS

    @property
    def termo_links(self) -> list[str]:
        return [url for url in (self.termo_urls or "").splitlines() if url]

    @property
    def item_link(self) -> str | None:
        """Link que abre a resposta no SharePoint (com o termo anexado).

        O `webUrl` que o Graph devolve para itens de lista é ".../Lists/<lista>/<id>_.000" —
        um caminho interno que, aberto no navegador, baixa um arquivo vazio. Solicitações
        gravadas assim são convertidas aqui para o formulário de exibição do item."""
        url = self.sp_item_url
        if url and url.endswith("_.000"):
            base, _, last = url.rpartition("/")
            return f"{base}/DispForm.aspx?ID={last[: -len('_.000')]}"
        return url


class BlockRequest(db.Model):
    """Solicitação de bloqueio de máquina (Dispositivos > Bloqueio/Desbloqueio, atlas/block_requests.py).

    Diferente do desbloqueio, nada é automático: o ATLAS confere patrimônio x número de série
    (EMC e Absolute) e a solicitação fica "Aguardando aprovação" até um analista da sede
    aprovar (o bloqueio vai ao Absolute pela tela de confirmação, com audit_log) ou recusar.
    O log fica em `unlock_request_log` (eventos "bloqueio_*"; `request_id` = id desta tabela).
    """

    __tablename__ = "block_requests"

    STATUS_PENDING = "aguardando_aprovacao"
    STATUS_BLOCKED = "bloqueada"  # aprovada: bloqueio enviado ao Absolute
    STATUS_REJECTED = "recusada"  # recusada pelo analista
    STATUS_CANCELLED = "cancelada"  # cancelada pelo solicitante antes da análise
    STATUS_LABELS = {
        STATUS_PENDING: "Aguardando aprovação",
        STATUS_BLOCKED: "Bloqueada",
        STATUS_REJECTED: "Recusada",
        STATUS_CANCELLED: "Cancelada",
    }

    id = db.Column(db.Integer, primary_key=True)
    submitted_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, index=True)
    submitted_by = db.Column(db.String(255), nullable=True)  # e-mail/login de quem pediu
    submitted_by_user_id = db.Column(db.Integer, nullable=True, index=True)
    patrimonio = db.Column(db.String(50), nullable=False)
    serie = db.Column(db.String(100), nullable=False)
    observacao = db.Column(db.Text, nullable=False)  # justificativa do solicitante
    filial = db.Column(db.String(120), nullable=True, index=True)
    device_uid = db.Column(db.String(64), nullable=True, index=True)
    device_name = db.Column(db.String(255), nullable=True)
    serial_number = db.Column(db.String(255), nullable=True)  # da máquina no Absolute
    status = db.Column(db.String(30), nullable=False, default=STATUS_PENDING, index=True)
    reason = db.Column(db.Text, nullable=True)  # motivo da recusa / última falha no Absolute
    decided_at = db.Column(db.DateTime, nullable=True)
    decided_by = db.Column(db.String(80), nullable=True)

    @property
    def status_label(self) -> str:
        return self.STATUS_LABELS.get(self.status, self.status)


class UnlockRequestLog(db.Model):
    """Toda movimentação das solicitações de desbloqueio e de bloqueio (tela Registro >
    Solicitações). Os bloqueios/desbloqueios em si também ficam no AuditLog (aba de bloqueios).
    Eventos "bloqueio_*": `request_id` aponta para `block_requests`; os demais, para `unlock_requests`."""

    __tablename__ = "unlock_request_log"

    EVENT_UNLOCKED = "desbloqueada"
    EVENT_REJECTED = "recusada"
    EVENT_ERROR = "erro"
    EVENT_APPROVED = "aprovada"
    EVENT_REBLOCKED = "rebloqueada"
    EVENT_CODE_VIEWED = "codigo_visto"
    EVENT_BLOCK_REQUESTED = "bloqueio_solicitado"
    EVENT_BLOCK_APPROVED = "bloqueio_aprovado"
    EVENT_BLOCK_REJECTED = "bloqueio_recusado"
    EVENT_BLOCK_CANCELLED = "bloqueio_cancelado"
    EVENT_BLOCK_ERROR = "bloqueio_erro"
    # Registro do equipamento na ZZ4 do Protheus depois do termo aprovado (atlas/protheus_patrimonios.py).
    EVENT_PROTHEUS_SENT = "protheus_registrado"
    EVENT_PROTHEUS_PENDING = "protheus_pendente"
    EVENT_PROTHEUS_ERROR = "protheus_erro"
    # Matrícula/nome gravados pela importação retroativa dos termos (atlas/protheus_retroativo.py).
    EVENT_MATRICULA_SET = "matricula_informada"
    BLOCK_EVENTS = (EVENT_BLOCK_REQUESTED, EVENT_BLOCK_APPROVED, EVENT_BLOCK_REJECTED, EVENT_BLOCK_CANCELLED,
                    EVENT_BLOCK_ERROR)
    EVENT_LABELS = {
        EVENT_BLOCK_REQUESTED: "Bloqueio solicitado",
        EVENT_BLOCK_APPROVED: "Bloqueio aprovado",
        EVENT_BLOCK_REJECTED: "Bloqueio recusado",
        EVENT_BLOCK_CANCELLED: "Bloqueio cancelado pelo solicitante",
        EVENT_BLOCK_ERROR: "Falha ao bloquear",
        EVENT_UNLOCKED: "Desbloqueada pelo formulário",
        EVENT_REJECTED: "Recusada (dados não conferem)",
        EVENT_ERROR: "Falha ao desbloquear",
        EVENT_APPROVED: "Termo aprovado",
        EVENT_REBLOCKED: "Rebloqueada (termo inválido)",
        EVENT_CODE_VIEWED: "Código de desbloqueio visualizado",
        EVENT_PROTHEUS_SENT: "Registrado no Protheus (ZZ4)",
        EVENT_PROTHEUS_PENDING: "Registro no Protheus pendente",
        EVENT_PROTHEUS_ERROR: "Erro no registro no Protheus",
        EVENT_MATRICULA_SET: "Matrícula informada (importação retroativa)",
    }

    id = db.Column(db.Integer, primary_key=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, index=True)
    request_id = db.Column(db.Integer, nullable=False, index=True)
    event = db.Column(db.String(20), nullable=False)
    patrimonio = db.Column(db.String(50), nullable=True)
    serie = db.Column(db.String(100), nullable=True)
    device_uid = db.Column(db.String(64), nullable=True)
    device_name = db.Column(db.String(255), nullable=True)
    submitted_by = db.Column(db.String(255), nullable=True)
    performed_by = db.Column(db.String(255), nullable=False)
    details = db.Column(db.Text, nullable=True)


class ProtheusAssetSend(db.Model):
    """Registro de um notebook/desktop na tabela ZZ4 do Protheus pela API REST
    (atlas/protheus_patrimonios.py): um por solicitação de desbloqueio do formulário do ATLAS
    com o termo de responsabilidade aprovado.

    Situações: "pendente" (aguardando o envio — envio desligado, modo de teste ou falha passageira,
    com nova tentativa a partir de `next_attempt_at`); "enviado" (o Protheus aceitou); "erro" (dado
    que o ATLAS não conseguiu montar ou que o Protheus recusou — só sai pelo "Reenviar" da sede).
    """

    __tablename__ = "protheus_asset_sends"

    STATUS_PENDING = "pendente"
    STATUS_SENT = "enviado"
    STATUS_ERROR = "erro"
    STATUS_LABELS = {STATUS_PENDING: "Pendente", STATUS_SENT: "Registrado", STATUS_ERROR: "Erro"}

    id = db.Column(db.Integer, primary_key=True)
    unlock_request_id = db.Column(db.Integer, unique=True, nullable=False, index=True)
    status = db.Column(db.String(20), nullable=False, default=STATUS_PENDING, index=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    created_by = db.Column(db.String(80), nullable=True)  # quem aprovou o termo
    attempts = db.Column(db.Integer, nullable=False, default=0)  # POSTs feitos ao Protheus
    last_attempt_at = db.Column(db.DateTime, nullable=True)
    next_attempt_at = db.Column(db.DateTime, nullable=True, index=True)  # pendente: quando a tarefa tenta de novo
    sent_at = db.Column(db.DateTime, nullable=True)
    message = db.Column(db.Text, nullable=True)  # situação em texto (motivo da pendência ou do erro)
    # O que foi para o Protheus (último JSON montado) e a resposta dele, para conferência.
    payload_json = db.Column(db.Text, nullable=True)
    response_status = db.Column(db.Integer, nullable=True)
    response_body = db.Column(db.Text, nullable=True)

    @property
    def status_label(self) -> str:
        return self.STATUS_LABELS.get(self.status, self.status)

    @property
    def item(self) -> dict:
        """Último JSON montado (campos ZZ4_*; {} enquanto não foi montado)."""
        import json

        try:
            payload = json.loads(self.payload_json or "{}")
        except ValueError:
            return {}
        return payload if isinstance(payload, dict) else {}


class EmcContractBranch(db.Model):
    """Mapeamento entre número de contrato EMC e a filial correspondente no ATLAS.

    A EMC identifica os equipamentos por número de contrato; a empresa usa sua
    própria nomenclatura de filiais, então o analista mantém esse de-para aqui.
    """

    __tablename__ = "emc_contract_branch"

    id = db.Column(db.Integer, primary_key=True)
    numero_contrato = db.Column(db.String(50), unique=True, nullable=False)
    filial = db.Column(db.String(120), nullable=False)
    # Orçamento de locação de equipamentos da obra (Acompanhamentos > EMC): valor total estimado,
    # meses previstos e o período previsto. Limite mensal = valor total / meses.
    orcamento_total = db.Column(db.Float, nullable=True)
    meses_previstos = db.Column(db.Integer, nullable=True)
    inicio_previsto = db.Column(db.Date, nullable=True)
    fim_previsto = db.Column(db.Date, nullable=True)

    @property
    def limite_mensal(self) -> float | None:
        if self.orcamento_total and self.meses_previstos:
            return self.orcamento_total / self.meses_previstos
        return None


class EmcContractItem(db.Model):
    """Cache local dos itens de contrato retornados pela EMC (GET /v1/itenscontrato).

    Mesma lógica de cache do Absolute: upsert por chave estável (`serie`, o número
    de série completo do item) a cada sincronização.
    """

    __tablename__ = "emc_contract_items"

    serie = db.Column(db.String(100), primary_key=True)
    # Chave de conciliação com o Absolute/Protheus: últimos 8 dígitos de `serie`.
    serial_key = db.Column(db.String(8), nullable=True, index=True)
    numero_contrato = db.Column(db.String(50), nullable=True, index=True)
    imobilizado = db.Column(db.String(50), nullable=True)
    modelo = db.Column(db.String(255), nullable=True)
    valor = db.Column(db.Float, nullable=True)
    data_inicio = db.Column(db.String(20), nullable=True)
    cnpj = db.Column(db.String(20), nullable=True)
    # Número da NF de remessa (nNF da NF-e "Remessa de Locação"; 0/vazio em itens antigos) e
    # data de troca, da API — ligam o item às remessas da Solicitar Locação (atlas/locacoes.py).
    nf_remessa = db.Column(db.String(20), nullable=True, index=True)
    data_troca = db.Column(db.String(20), nullable=True)
    last_synced_at = db.Column(db.DateTime, default=datetime.utcnow)


class SyncState(db.Model):
    """Data/hora da última atualização do cache local por fonte (Documentação: seção 7.1)."""

    __tablename__ = "sync_state"

    id = db.Column(db.Integer, primary_key=True)
    # "absolute" | "emc" | "despachos" | "softwares" | "protheus" | "m365" | "m365_contas"
    source = db.Column(db.String(20), unique=True, nullable=False)
    last_synced_at = db.Column(db.DateTime, nullable=True)
    last_synced_by = db.Column(db.String(80), nullable=True)
    device_count = db.Column(db.Integer, default=0)
    # Liberação forçada do intervalo mínimo do "Atualizar dados" (scripts/liberar_atualizacao.py):
    # se for posterior ao last_synced_at, o botão fica liberado até a próxima atualização.
    unblocked_at = db.Column(db.DateTime, nullable=True)
    unblocked_by = db.Column(db.String(80), nullable=True)


class Device(db.Model):
    """Cache local dos dispositivos retornados pelo Absolute (GET /v3/reporting/devices).

    `device_name` é o nome exibido em todo o ATLAS (e comparado pelo módulo Nome do
    Dispositivo) e `current_username` o usuário logado: os do Easy Inventory, que atualizam
    mais rápido quando a máquina é renomeada ou troca de usuário, e os do Absolute só quando o
    Easy Inventory não tem a máquina (ou o inventário dela está desatualizado) — regra em
    `data_sync.apply_device_names`. O que o Absolute informa fica em `absolute_device_name` /
    `absolute_username`; `name_source` diz de onde vieram os atuais.
    """

    NAME_SOURCE_EASY_INVENTORY = "easy_inventory"
    NAME_SOURCE_ABSOLUTE = "absolute"

    __tablename__ = "devices"

    # agentStatus do Absolute: "A" = agente ativo, "D" = agente desativado
    # (únicos dois valores observados nos dados reais).
    AGENT_STATUS_ACTIVE = "A"

    device_uid = db.Column(db.String(64), primary_key=True)
    esn = db.Column(db.String(64), nullable=True, index=True)
    device_name = db.Column(db.String(255), nullable=True, index=True)
    absolute_device_name = db.Column(db.String(255), nullable=True)  # deviceName do Absolute
    name_source = db.Column(db.String(20), nullable=True)  # NAME_SOURCE_* (origem de device_name)
    serial_number = db.Column(db.String(255), nullable=True, index=True)
    current_username = db.Column(db.String(255), nullable=True)
    absolute_username = db.Column(db.String(255), nullable=True)  # currentUsername do Absolute
    agent_status = db.Column(db.String(20), nullable=True)
    device_status = db.Column(db.String(50), nullable=True)
    # operatingSystem.name / .build (ex.: "Microsoft Windows 10 Pro" / "19045").
    os_name = db.Column(db.String(255), nullable=True, index=True)
    os_build = db.Column(db.String(20), nullable=True)
    # lastConnectedDateTimeUtc — última conexão/sincronização do agente com o Absolute.
    last_connected_at = db.Column(db.DateTime, nullable=True)
    # Detalhes exibidos na linha expandida da tela Geral (localIp/publicIp, cpu.*,
    # totalPhysicalRamBytes e geoData.location do Absolute).
    local_ip = db.Column(db.String(64), nullable=True)
    public_ip = db.Column(db.String(64), nullable=True)
    cpu_name = db.Column(db.String(255), nullable=True)
    cpu_cores = db.Column(db.Integer, nullable=True)  # núcleos físicos
    cpu_threads = db.Column(db.Integer, nullable=True)  # núcleos lógicos
    cpu_speed_mhz = db.Column(db.Integer, nullable=True)
    ram_bytes = db.Column(db.BigInteger, nullable=True)
    chassis_type = db.Column(db.Integer, nullable=True)  # SMBIOS chassisType (atlas/device_type.py)
    geo_city = db.Column(db.String(120), nullable=True)
    geo_state = db.Column(db.String(120), nullable=True)
    geo_country = db.Column(db.String(120), nullable=True)
    geo_latitude = db.Column(db.Float, nullable=True)
    geo_longitude = db.Column(db.Float, nullable=True)
    geo_accuracy_m = db.Column(db.Integer, nullable=True)
    geo_updated_at = db.Column(db.DateTime, nullable=True)
    last_synced_at = db.Column(db.DateTime, default=datetime.utcnow)

    @property
    def geo_label(self) -> str | None:
        """"Cidade, Estado, País" com o que o Absolute informou."""
        parts = [p for p in (self.geo_city, self.geo_state, self.geo_country) if p]
        return ", ".join(parts) or None

    @classmethod
    def active_query(cls):
        """Query base para todas as telas de listagem do ATLAS: só considera
        máquinas com o agente ativo no Absolute (agentStatus == "A")."""
        return cls.query.filter_by(agent_status=cls.AGENT_STATUS_ACTIVE)

    @classmethod
    def agent_status_counts(cls) -> dict[str, int]:
        """{"active", "inactive"} do cache — contadores exibidos nas telas.

        O total do painel do Absolute é o de agentes ativos; a API também devolve
        registros com agente desativado (ex.: registro antigo de máquina reinstalada, que
        hoje tem outro registro ativo com o mesmo número de série). Esses ficam no cache
        (histórico), mas não são exibidos em nenhuma tela — só "active" é mostrado.
        """
        active = cls.active_query().count()
        return {"active": active, "inactive": cls.query.count() - active}


class DispatchItem(db.Model):
    """Patrimônios despachados pela sede — calendário do Envio à Obra (Módulo 5).

    Notebooks: os registros de envio do ATLAS (origem "registro", atlas/envio_obra.py) e o histórico
    dos mapas de movimentação .xls (origem "mapa"), importado uma única vez em dez/2026 por
    `data_sync.sync_despachos` (atlas/mapas_movimentacao.py) — depois disso o ATLAS não lê mais a pasta.
    Desktops: os comprovantes de entrega da EMC (origem "comprovante").
    """

    __tablename__ = "dispatch_items"

    STATUS_OK = "OK"
    STATUS_ERRO = "Erro"  # patrimônio não existe na EMC

    # De onde veio o item. "mapa": histórico dos mapas .xls da logística, importado uma única vez
    # (dez/2026, db_migrations) — o ATLAS não lê mais a pasta; "registro": notebooks do Novo registro
    # do Envio à Obra (atlas/envio_obra.py, que passou a gerar os mapas); "comprovante": desktops dos
    # comprovantes de entrega da EMC (atlas/comprovantes_emc.py).
    ORIGEM_MAPA = "mapa"
    ORIGEM_COMPROVANTE = "comprovante"
    ORIGEM_REGISTRO = "registro"
    ORIGEM_LABELS = {ORIGEM_MAPA: "Mapa de movimentação (histórico)", ORIGEM_COMPROVANTE: "Comprovante de entrega EMC",
                     ORIGEM_REGISTRO: "Registro de envio (ATLAS)"}

    id = db.Column(db.Integer, primary_key=True)
    origem = db.Column(db.String(20), nullable=False, default=ORIGEM_MAPA, index=True)
    patrimonio = db.Column(db.String(50), nullable=False, index=True)
    # Últimos 8 dígitos do `serie` da EMC (mesma chave de série do resto do ATLAS);
    # vazio quando o patrimônio não existe na EMC.
    numero_serie = db.Column(db.String(8), nullable=True, index=True)
    numero_contrato = db.Column(db.String(50), nullable=True)
    # Data de modificação do arquivo do mapa (hora local) = data do despacho.
    data_modificacao = db.Column(db.DateTime, nullable=False, index=True)
    status = db.Column(db.String(10), nullable=False)
    multiplos_patrimonios = db.Column(db.Boolean, nullable=False, default=False)
    celula_original = db.Column(db.String(255), nullable=True)
    descricao = db.Column(db.String(255), nullable=True)
    arquivo = db.Column(db.String(500), nullable=False)
    linha = db.Column(db.Integer, nullable=False)
    last_synced_at = db.Column(db.DateTime, default=datetime.utcnow)
    receipt_id = db.Column(db.Integer, nullable=True, index=True)  # EmcReceipt, quando origem = comprovante
    envio_id = db.Column(db.Integer, nullable=True, index=True)  # EnvioObra, quando origem = registro

    @property
    def origem_label(self) -> str:
        return self.ORIGEM_LABELS.get(self.origem, self.origem)


class EmcReceiptConfig(db.Model):
    """Leitura dos comprovantes de entrega da EMC por e-mail (Configurações > Conexões >
    Comprovantes EMC). Linha única (id=1).

    A caixa é lida pelo Microsoft Graph com permissão de aplicativo Mail.Read (somente
    leitura: nada é movido nem marcado como lido). Login: o mesmo aplicativo de
    Configurações > SharePoint ou um próprio (segredo cifrado).
    """

    __tablename__ = "emc_receipt_config"

    id = db.Column(db.Integer, primary_key=True)
    mailbox = db.Column(db.String(255), nullable=False, default="automation@milplan.com.br")
    sender = db.Column(db.String(255), nullable=False, default="naoresponda@emc.com.br")
    subject_contains = db.Column(db.String(255), nullable=False, default="Comprovante de Entrega")
    # Palavras (separadas por vírgula) procuradas na descrição do item: as linhas que contêm
    # alguma entram no Envio à Obra. Notebooks chegam pelos mapas de movimentação.
    keywords = db.Column(db.String(255), nullable=False, default="COMPUTADOR")
    use_sharepoint_app = db.Column(db.Boolean, nullable=False, default=True)
    tenant_id = db.Column(db.String(64), nullable=True)
    client_id = db.Column(db.String(64), nullable=True)
    client_secret_encrypted = db.Column(db.Text, nullable=True)
    # Só e-mails recebidos a partir desta data (UTC) — evita importar o histórico inteiro ao ligar.
    # Ligar/desligar e periodicidade: atualização automática da fonte "comprovantes" (SourceSchedule).
    process_since = db.Column(db.DateTime, nullable=True)
    last_checked_at = db.Column(db.DateTime, nullable=True)
    last_error = db.Column(db.Text, nullable=True)
    updated_at = db.Column(db.DateTime, nullable=True)
    updated_by = db.Column(db.String(80), nullable=True)
    # NF-e de remessa de locação (XML anexo) -> Solicitar Locação (atlas/nfs_emc.py): mesma caixa
    # e mesmo login; remetente/assunto próprios. Só NF-e do emitente com este CNPJ (vazio = nome
    # do emitente contém "EMC") e natureza "Remessa de Locação".
    nf_sender = db.Column(db.String(255), nullable=True)
    nf_subject_contains = db.Column(db.String(255), nullable=True)
    nf_emitente_cnpj = db.Column(db.String(20), nullable=True)
    nf_process_since = db.Column(db.DateTime, nullable=True)  # UTC
    nf_last_checked_at = db.Column(db.DateTime, nullable=True)
    nf_last_error = db.Column(db.Text, nullable=True)

    def is_configured(self) -> bool:
        return bool(self.mailbox and self.sender and self.updated_at)

    @property
    def keyword_list(self) -> list[str]:
        return [k.strip() for k in (self.keywords or "").split(",") if k.strip()]


class EmcReceipt(db.Model):
    """Um e-mail "Comprovante de Entrega" da EMC já processado (não é lido de novo)."""

    __tablename__ = "emc_receipts"

    STATUS_OK = "ok"  # lido; desktops (se houver) registrados no Envio à Obra
    STATUS_ERROR = "erro"  # anexo não pôde ser lido (nova tentativa até MAX_ATTEMPTS)
    STATUS_NO_PDF = "sem_pdf"  # e-mail sem anexo PDF
    STATUS_LABELS = {STATUS_OK: "Lido", STATUS_ERROR: "Erro na leitura", STATUS_NO_PDF: "Sem PDF anexado"}

    id = db.Column(db.Integer, primary_key=True)
    message_id = db.Column(db.String(512), unique=True, nullable=False)  # id da mensagem no Graph
    received_at = db.Column(db.DateTime, nullable=True, index=True)  # UTC
    subject = db.Column(db.String(500), nullable=True)
    attachments = db.Column(db.String(1000), nullable=True)  # nomes dos PDFs, separados por "; "
    os_numero = db.Column(db.String(50), nullable=True)  # O.S. da EMC
    contrato = db.Column(db.String(50), nullable=True)
    data_documento = db.Column(db.Date, nullable=True)  # campo "Data:" do comprovante
    items_total = db.Column(db.Integer, nullable=False, default=0)  # itens do comprovante
    items_registered = db.Column(db.Integer, nullable=False, default=0)  # desktops registrados
    status = db.Column(db.String(10), nullable=False)
    error = db.Column(db.Text, nullable=True)
    attempts = db.Column(db.Integer, nullable=False, default=0)
    processed_at = db.Column(db.DateTime, default=datetime.utcnow)
    # Itens guardados em emc_receipt_items (dez/2026). Comprovantes lidos antes disso são relidos
    # aos poucos pela leitura dos comprovantes (comprovantes_emc.backfill_items).
    items_saved = db.Column(db.Boolean, nullable=False, default=False)

    @property
    def status_label(self) -> str:
        return self.STATUS_LABELS.get(self.status, self.status)


class EmcReceiptItem(db.Model):
    """Cada item de um comprovante de entrega da EMC (chegada do equipamento à sede).

    Fonte da lista de notebooks pendentes de envio à obra (atlas/envio_obra.py): o item fica
    pendente até sair num registro de envio (ou mapa histórico) com data a partir da chegada,
    deixar o contrato da EMC ou ser dispensado pela sede (justificativa obrigatória).
    """

    __tablename__ = "emc_receipt_items"

    id = db.Column(db.Integer, primary_key=True)
    receipt_id = db.Column(db.Integer, nullable=False, index=True)  # EmcReceipt
    numero = db.Column(db.Integer, nullable=True)  # coluna "Nº" do comprovante
    patrimonio = db.Column(db.String(50), nullable=False)
    patrimonio_key = db.Column(db.String(50), nullable=False, index=True)  # normalize_patrimonio
    descricao = db.Column(db.String(255), nullable=True)
    contrato = db.Column(db.String(50), nullable=True)  # contrato do comprovante
    os_numero = db.Column(db.String(50), nullable=True)
    ticket = db.Column(db.String(60), nullable=True)  # campo TICKET (chamado / LOC-000123)
    recebido_em = db.Column(db.DateTime, nullable=False, index=True)  # e-mail do comprovante (hora local)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    dispensado_em = db.Column(db.DateTime, nullable=True)  # UTC
    dispensado_por = db.Column(db.String(80), nullable=True)
    dispensa_motivo = db.Column(db.String(500), nullable=True)
    alerta_em = db.Column(db.DateTime, nullable=True)  # aviso de 7 dias na sede (sininho), UTC


class EnvioObra(db.Model):
    """Registro de envio de notebooks da sede para uma obra — gera o Mapa de Movimentação
    (LOG.FP-25, atlas/mapa_movimentacao_doc.py), salvo em PDF na pasta dos mapas
    (`<ATLAS_MAPAS_DIR>/<ano>/MAP0302 - 2026 - Notebook - M449.pdf`)."""

    __tablename__ = "envios_obra"
    __table_args__ = (db.UniqueConstraint("ano", "numero", name="uq_envios_obra_ano_numero"),)

    STATUS_REGISTRADO = "registrado"
    STATUS_CANCELADO = "cancelado"

    id = db.Column(db.Integer, primary_key=True)
    ano = db.Column(db.Integer, nullable=False, index=True)
    numero = db.Column(db.Integer, nullable=False)  # sequência MAP do ano (compartilhada com os mapas manuais)
    filial = db.Column(db.String(120), nullable=False, index=True)  # obra de destino = centro de custo ("M.449")
    destinatario = db.Column(db.String(200), nullable=False)
    remetente = db.Column(db.String(200), nullable=False)  # nome do usuário que registrou
    created_by = db.Column(db.String(80), nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)  # UTC
    data_envio = db.Column(db.Date, nullable=False, index=True)  # dia do registro (Brasília)
    arquivo = db.Column(db.String(500), nullable=True)  # caminho relativo à pasta dos mapas, quando salvo
    arquivo_erro = db.Column(db.String(1000), nullable=True)  # por que o PDF não foi salvo na pasta
    status = db.Column(db.String(20), nullable=False, default=STATUS_REGISTRADO, index=True)
    cancelado_em = db.Column(db.DateTime, nullable=True)  # UTC
    cancelado_por = db.Column(db.String(80), nullable=True)
    cancelamento_motivo = db.Column(db.String(500), nullable=True)

    items = db.relationship("EnvioObraItem", back_populates="envio", order_by="EnvioObraItem.position",
                            cascade="all, delete-orphan")

    @property
    def codigo(self) -> str:
        return f"MAP{self.numero:04d}"

    @property
    def cancelado(self) -> bool:
        return self.status == self.STATUS_CANCELADO

    @property
    def obra_arquivo(self) -> str:
        """Obra no nome do arquivo, como nos mapas da logística: "M.449" -> "M449"."""
        return " ".join(self.filial.replace(".", "").split())

    @property
    def nome_arquivo(self) -> str:
        return f"{self.codigo} - {self.ano} - Notebook - {self.obra_arquivo}"


class EnvioObraItem(db.Model):
    __tablename__ = "envio_obra_itens"

    id = db.Column(db.Integer, primary_key=True)
    envio_id = db.Column(db.Integer, db.ForeignKey("envios_obra.id"), nullable=False, index=True)
    position = db.Column(db.Integer, nullable=False, default=0)
    patrimonio = db.Column(db.String(50), nullable=False, index=True)
    numero_serie = db.Column(db.String(8), nullable=True)  # últimos 8 dígitos da série da EMC
    numero_contrato = db.Column(db.String(50), nullable=True)
    filial_contrato = db.Column(db.String(120), nullable=True)  # filial do contrato da EMC no registro
    descricao = db.Column(db.String(255), nullable=False)  # como sai no mapa
    rm = db.Column(db.String(60), nullable=False)  # coluna "RM - S.A - N/A"
    receipt_item_id = db.Column(db.Integer, nullable=True)  # EmcReceiptItem (lista de pendentes)
    outro = db.Column(db.Boolean, nullable=False, default=False)  # "Outro dispositivo"
    justificativa = db.Column(db.String(500), nullable=True)  # obrigatória em "Outro dispositivo"

    envio = db.relationship("EnvioObra", back_populates="items")


class EnvioObraEvento(db.Model):
    """Trilha de auditoria do Envio à Obra: registros, cancelamentos, dispensas e "Outro dispositivo"."""

    __tablename__ = "envio_obra_eventos"

    ACAO_REGISTRO = "registro"
    ACAO_CANCELAMENTO = "cancelamento"
    ACAO_DISPENSA = "dispensa"
    ACAO_OUTRO = "outro_dispositivo"
    ACAO_ARQUIVO = "arquivo"  # PDF salvo de novo na pasta
    ACAO_EXCLUSAO = "exclusao"  # registro excluído por um administrador (detalhe guarda o que foi apagado)

    id = db.Column(db.Integer, primary_key=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, index=True)
    acao = db.Column(db.String(30), nullable=False)
    envio_id = db.Column(db.Integer, nullable=True, index=True)
    patrimonio = db.Column(db.String(50), nullable=True)
    performed_by = db.Column(db.String(80), nullable=False)
    detalhe = db.Column(db.Text, nullable=True)


class EasyInventoryCredential(db.Model):
    """Acesso à API do Easy Inventory (fonte dos softwares instalados — tela Softwares,
    blacklist/whitelist). Linha única (id=1). Ver atlas/easy_inventory_client.py."""

    __tablename__ = "easy_inventory_credential"

    id = db.Column(db.Integer, primary_key=True)
    base_url = db.Column(db.String(255), nullable=False, default="https://api.easyinventory.com.br/v1")
    token_encrypted = db.Column(db.Text, nullable=False, default="")
    id_company = db.Column(db.Integer, nullable=True)  # filtro idCompany (opcional)
    # Campo do computador (ou campo personalizado) com o número de série; vazio = automático.
    serial_field = db.Column(db.String(120), nullable=True)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    updated_by = db.Column(db.String(80), nullable=True)

    def is_configured(self) -> bool:
        return bool(self.token_encrypted)


class EasyInventoryComputer(db.Model):
    """Computadores do Easy Inventory (API.004): o id, o número de série — que liga o
    computador à máquina do Absolute (`device_uid`) e ao resto do ATLAS —, o nome da máquina
    e a data do último inventário. Recriada junto com a atualização do Absolute
    (`data_sync.sync_ei_computers`) e a de softwares (`data_sync.sync_softwares`)."""

    __tablename__ = "easy_inventory_computers"

    id = db.Column(db.Integer, primary_key=True)  # id do computador no Easy Inventory
    serial_number = db.Column(db.String(120), nullable=True)
    last_inventory = db.Column(db.Date, nullable=True)  # lastInventory
    host_name = db.Column(db.String(255), nullable=True)  # host: nome da máquina na rede (nome exibido)
    asset_name = db.Column(db.String(255), nullable=True)  # name: nome do ativo no cadastro do Easy Inventory
    logon_name = db.Column(db.String(255), nullable=True)  # usuário logado (API.015 pelo idLogon), "usuário@DOMÍNIO"
    # MACs das placas de rede (`mac` + `adapters[].mac`), "AA:BB:CC:DD:EE:FF" separados por vírgula:
    # ligam o computador à máquina do Sophos (atlas/sophos.py).
    macs = db.Column(db.Text, nullable=True)
    device_uid = db.Column(db.String(64), nullable=True, index=True)  # máquina do Absolute (pelo número de série)
    last_synced_at = db.Column(db.DateTime, default=datetime.utcnow)


class InstalledSoftware(db.Model):
    """Cache local dos softwares instalados por dispositivo, retornados pelo Easy Inventory
    (API.005 computer/software + catálogo API.027 software) — tela Softwares.

    Upsert por chave estável (`ei:<idComputer>:<idSoftware>`, uma linha por computador x
    software) + poda do que não veio mais (`data_sync.sync_softwares`). `device_uid` é a
    máquina do Absolute com o mesmo número de série; computador do Easy Inventory sem máquina
    correspondente fica com `ei:<idComputer>` (não aparece nas listagens, que partem das
    máquinas com agente ativo no Absolute). `last_scan_at` = último inventário do computador.
    Até 11/2026 a fonte era o Absolute (GET /v3/reporting/applications).
    """

    __tablename__ = "installed_software"

    device_app_id = db.Column(db.String(128), primary_key=True)
    device_uid = db.Column(db.String(64), nullable=False, index=True)
    app_id = db.Column(db.String(128), nullable=True)
    app_name = db.Column(db.String(500), nullable=False, index=True)
    app_publisher = db.Column(db.String(255), nullable=True)
    app_version = db.Column(db.String(100), nullable=True)
    install_path = db.Column(db.String(1000), nullable=True)
    installed_at = db.Column(db.DateTime, nullable=True)  # installDateTimeUtc
    first_detected_at = db.Column(db.DateTime, nullable=True)  # firstDetectDateTimeUtc
    last_scan_at = db.Column(db.DateTime, nullable=True)  # lastScanDateTimeUtc
    last_synced_at = db.Column(db.DateTime, default=datetime.utcnow)


class SoftwareFirstSeen(db.Model):
    """Quando cada software apareceu pela primeira vez no parque — seção "Instalados
    recentemente pela primeira vez" da tela Softwares.

    Uma linha por nome de software normalizado (sem diferenciar maiúsculas/espaços, como
    as regras), mantida pelo `data_sync.sync_softwares`: `first_seen_at` é a detecção mais
    antiga já vista (firstDetectDateTimeUtc do Absolute, ou a data de instalação) e nunca
    avança. Diferente do cache `installed_software`, não é podada: um software desinstalado
    de todas as máquinas e reinstalado depois não volta a aparecer como novo.
    """

    __tablename__ = "software_first_seen"

    name_key = db.Column(db.String(500), primary_key=True)  # software_rules.normalize_name(app_name)
    name = db.Column(db.String(500), nullable=False)  # nome como o Absolute devolveu (o mais recente)
    publisher = db.Column(db.String(255), nullable=True)
    first_seen_at = db.Column(db.DateTime, nullable=False, index=True)
    first_device_uid = db.Column(db.String(64), nullable=True)
    last_seen_at = db.Column(db.DateTime, nullable=False)  # último sync em que ainda estava instalado


class SoftwareRule(db.Model):
    """Blacklist/whitelist de softwares (Configurações > Absolute > Softwares) — Módulo 6.

    `name` é procurado dentro do nome do software instalado, sem diferenciar maiúsculas
    (`atlas/software_rules.py`). Blacklist: não deveria estar instalado (inconformidade).
    Whitelist: não precisa ser exibido no Módulo 6.
    """

    __tablename__ = "software_rules"
    __table_args__ = (db.UniqueConstraint("list_type", "name", name="uq_software_rules_list_name"),)

    BLACKLIST = "blacklist"
    WHITELIST = "whitelist"
    LIST_TYPES = (BLACKLIST, WHITELIST)

    id = db.Column(db.Integer, primary_key=True)
    list_type = db.Column(db.String(20), nullable=False, index=True)
    name = db.Column(db.String(255), nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    created_by = db.Column(db.String(80), nullable=True)


class SoftwareRuleLog(db.Model):
    """Log de alterações da blacklist/whitelist de softwares (tela Registro > Listas de
    softwares). Separado do AuditLog, que é por máquina; aqui o alvo é o nome do software.
    Grava o nome como texto (a regra pode ser removida depois)."""

    __tablename__ = "software_rule_log"

    ACTION_ADD = "add"
    ACTION_REMOVE = "remove"
    ORIGIN_MODULO6 = "modulo6"
    ORIGIN_SETTINGS = "configuracoes"
    ORIGIN_REGISTRO = "registro"  # "Desfazer" na tela Registro
    ORIGIN_IMPORT = "importacao"  # arquivo importado em Configurações (ex.: listas do ATLAS de teste)

    id = db.Column(db.Integer, primary_key=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, index=True)
    action = db.Column(db.String(10), nullable=False)  # "add" | "remove"
    list_type = db.Column(db.String(20), nullable=False)  # SoftwareRule.BLACKLIST | WHITELIST
    name = db.Column(db.String(255), nullable=False)
    origin = db.Column(db.String(20), nullable=False)  # "modulo6" | "configuracoes" | "registro" | "importacao"
    performed_by = db.Column(db.String(80), nullable=False)
    # Preenchido quando esta linha desfaz outra (tela Registro > Desfazer). O registro
    # original nunca é apagado nem alterado: o "desfeito" é derivado desta referência.
    reverts_log_id = db.Column(db.Integer, nullable=True, index=True)


class AuditLog(db.Model):
    """Log de auditoria de bloqueio/desbloqueio (Documentação: seção 8)."""

    __tablename__ = "audit_log"

    id = db.Column(db.Integer, primary_key=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, index=True)
    module = db.Column(db.String(20), nullable=False)  # "modulo1" ... "modulo6" (ver atlas/catalog.py)
    action = db.Column(db.String(20), nullable=False)  # "freeze" | "remove-freeze"
    device_uid = db.Column(db.String(64), nullable=False, index=True)
    device_name = db.Column(db.String(255), nullable=True)
    serial_number = db.Column(db.String(255), nullable=True)
    performed_by = db.Column(db.String(80), nullable=False)
    status = db.Column(db.String(20), nullable=False)  # "success" | "failed"
    absolute_request_uid = db.Column(db.String(64), nullable=True)
    error_message = db.Column(db.Text, nullable=True)
    # Preenchido quando esta linha desfaz outra (tela Registro > Desfazer) — ver SoftwareRuleLog.
    reverts_log_id = db.Column(db.Integer, nullable=True, index=True)


# ---------------------------------------------------------------------------
# E-mails automáticos (Configurações > E-mail e Configurações > Notificações)
# ---------------------------------------------------------------------------


class EmailAccount(db.Model):
    """Conta usada pelo ATLAS para enviar e-mails automáticos (atlas/mailer.py).

    Dois tipos:
    - "smtp": servidor SMTP com usuário e senha (no Microsoft 365: smtp.office365.com,
      porta 587, STARTTLS — exige o SMTP AUTH liberado na caixa do remetente);
    - "graph": Microsoft 365 pelo Microsoft Graph (POST /users/{remetente}/sendMail) com um
      aplicativo do Entra ID com a permissão Mail.Send — o próprio aplicativo do SharePoint
      ou outro. Senha e client secret ficam cifrados.
    """

    __tablename__ = "email_accounts"

    PROVIDER_SMTP = "smtp"
    PROVIDER_GRAPH = "graph"
    PROVIDER_LABELS = {PROVIDER_SMTP: "SMTP", PROVIDER_GRAPH: "Microsoft 365 (Graph)"}
    SECURITY_LABELS = {"starttls": "STARTTLS", "ssl": "SSL/TLS", "none": "Nenhuma"}

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(120), unique=True, nullable=False)  # identificação na tela
    provider = db.Column(db.String(10), nullable=False, default=PROVIDER_SMTP)
    from_address = db.Column(db.String(255), nullable=False)
    from_name = db.Column(db.String(120), nullable=True)
    smtp_host = db.Column(db.String(255), nullable=True)
    smtp_port = db.Column(db.Integer, nullable=True)
    smtp_security = db.Column(db.String(10), nullable=True)  # "starttls" | "ssl" | "none"
    smtp_username = db.Column(db.String(255), nullable=True)
    smtp_password_encrypted = db.Column(db.Text, nullable=True)
    # Graph: usa o aplicativo de Configurações > SharePoint ou um próprio.
    graph_use_sharepoint_app = db.Column(db.Boolean, nullable=False, default=True)
    graph_tenant_id = db.Column(db.String(64), nullable=True)
    graph_client_id = db.Column(db.String(64), nullable=True)
    graph_client_secret_encrypted = db.Column(db.Text, nullable=True)
    active = db.Column(db.Boolean, nullable=False, default=True)
    last_test_at = db.Column(db.DateTime, nullable=True)
    last_test_ok = db.Column(db.Boolean, nullable=True)
    last_test_error = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, nullable=True)
    updated_by = db.Column(db.String(80), nullable=True)

    @property
    def provider_label(self) -> str:
        return self.PROVIDER_LABELS.get(self.provider, self.provider)

    @property
    def display(self) -> str:
        return f"{self.name} <{self.from_address}>"


class ScheduleMixin:
    """Agendamento de um envio periódico (horário de Brasília), conferido a cada poucos
    minutos pela tarefa "ATLAS - E-mails" (atlas/notifications.py::due_occurrence)."""

    FREQ_DAILY = "diaria"
    FREQ_WEEKLY = "semanal"
    FREQ_MONTHLY = "mensal"
    FREQ_LABELS = {FREQ_DAILY: "Diária", FREQ_WEEKLY: "Semanal", FREQ_MONTHLY: "Mensal"}

    frequency = db.Column(db.String(10), nullable=False, default=FREQ_WEEKLY)
    # Diária: dias da semana em que envia ("0,1,2,3,4" = segunda a sexta; 0 = segunda).
    weekdays = db.Column(db.String(20), nullable=False, default="0,1,2,3,4")
    week_day = db.Column(db.Integer, nullable=False, default=0)  # semanal: 0 = segunda ... 6 = domingo
    month_day = db.Column(db.Integer, nullable=False, default=1)  # mensal: 1-31 (último dia se o mês for menor)
    send_time = db.Column(db.String(5), nullable=False, default="08:00")  # HH:MM, Brasília
    last_run_at = db.Column(db.DateTime, nullable=True)  # UTC: última execução agendada

    @property
    def weekday_list(self) -> list[int]:
        return [int(v) for v in (self.weekdays or "").split(",") if v.strip().isdigit()]


class InconformityReportConfig(ScheduleMixin, db.Model):
    """Relatório de inconformidades por filial/obra — configuração geral. Linha única (id=1)."""

    __tablename__ = "inconformity_report_config"

    id = db.Column(db.Integer, primary_key=True)
    enabled = db.Column(db.Boolean, nullable=False, default=False)  # chave geral
    account_id = db.Column(db.Integer, db.ForeignKey("email_accounts.id"), nullable=True)
    skip_empty = db.Column(db.Boolean, nullable=False, default=True)  # filial sem inconformidade: não envia
    # Carência: a máquina só entra no relatório (e nas contagens) depois de N dias da data em que
    # o item foi incluído na EMC (dataInicio). 0 = desde o primeiro dia (atlas/inconformidades.py).
    grace_days = db.Column(db.Integer, nullable=False, default=0)
    # Modelo do e-mail (editável); vazio = modelo padrão (atlas/notifications.py).
    subject_template = db.Column(db.String(500), nullable=True)
    body_template = db.Column(db.Text, nullable=True)
    template_updated_at = db.Column(db.DateTime, nullable=True)
    template_updated_by = db.Column(db.String(80), nullable=True)
    updated_at = db.Column(db.DateTime, nullable=True)
    updated_by = db.Column(db.String(80), nullable=True)

    account = db.relationship("EmailAccount")


class InconformityReportBranch(db.Model):
    """Destinatários e módulos do relatório de inconformidades de uma filial/obra
    (filiais = as do de-para Filiais x contrato da EMC)."""

    __tablename__ = "inconformity_report_branches"

    id = db.Column(db.Integer, primary_key=True)
    filial = db.Column(db.String(120), unique=True, nullable=False)
    enabled = db.Column(db.Boolean, nullable=False, default=False)
    # Sem uso desde o cadastro único (BranchContact): só a origem da cópia inicial para lá.
    recipients = db.Column(db.Text, nullable=True)
    modules = db.Column(db.String(200), nullable=False, default="")  # ids separados por "," (atlas/inconformidades.py)
    last_sent_at = db.Column(db.DateTime, nullable=True)
    last_status = db.Column(db.String(10), nullable=True)  # "ok" | "erro" | "vazio"
    last_error = db.Column(db.Text, nullable=True)

    @property
    def module_list(self) -> list[str]:
        return [m for m in (self.modules or "").split(",") if m]


class ApprovalNotificationConfig(ScheduleMixin, db.Model):
    """E-mails das solicitações de desbloqueio aguardando aprovação do termo. Linha única (id=1).

    - notify_on_new: e-mail a cada nova solicitação desbloqueada pelo formulário;
    - report_enabled: relatório periódico com todas as que ainda aguardam aprovação.
    """

    __tablename__ = "approval_notification_config"

    id = db.Column(db.Integer, primary_key=True)
    account_id = db.Column(db.Integer, db.ForeignKey("email_accounts.id"), nullable=True)
    notify_on_new = db.Column(db.Boolean, nullable=False, default=False)
    # Só avisa das solicitações desbloqueadas depois de ligar o aviso (não manda as antigas).
    notify_since = db.Column(db.DateTime, nullable=True)
    report_enabled = db.Column(db.Boolean, nullable=False, default=False)
    report_skip_empty = db.Column(db.Boolean, nullable=False, default=True)
    updated_at = db.Column(db.DateTime, nullable=True)
    updated_by = db.Column(db.String(80), nullable=True)

    account = db.relationship("EmailAccount")


class ApprovalNotificationRecipient(db.Model):
    """Quem recebe os e-mails de aprovações pendentes."""

    __tablename__ = "approval_notification_recipients"

    id = db.Column(db.Integer, primary_key=True)
    email = db.Column(db.String(255), unique=True, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    created_by = db.Column(db.String(80), nullable=True)


class SoftwareProduct(db.Model):
    """Catálogo dos softwares contratados (Softwares > Contratados > Catálogo).

    Identificação estável de cada software: `sigla` (ex.: "AEC", "ZWCAD" — vinha do ZZY_GRUPO)
    é única e forma o código das licenças ("AEC-0021"); `nome` também é único (sem diferenciar
    maiúsculas). As licenças guardam uma cópia do nome/sigla (descricao/grupo) para a lista e
    os filtros — renomear aqui atualiza todas (atlas/licencas.py::save_product).
    """

    __tablename__ = "software_products"

    id = db.Column(db.Integer, primary_key=True)
    sigla = db.Column(db.String(20), unique=True, nullable=False)
    nome = db.Column(db.String(255), unique=True, nullable=False)
    fabricante = db.Column(db.String(120), nullable=True)
    # Padrão sugerido ao cadastrar/renovar licenças deste software.
    perpetua_padrao = db.Column(db.Boolean, nullable=True)
    # Avisar por e-mail quando licenças deste software estiverem vencendo (sede e obras).
    notify_expiry = db.Column(db.Boolean, nullable=False, default=False)
    observacao = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    created_by = db.Column(db.String(80), nullable=True)
    updated_at = db.Column(db.DateTime, nullable=True)
    updated_by = db.Column(db.String(80), nullable=True)


class SoftwareSupplier(db.Model):
    """Fornecedores das licenças. Identificação pelo CNPJ (só dígitos, único) quando conhecido —
    é o que vem nas notas fiscais; `nome` único sem diferenciar maiúsculas."""

    __tablename__ = "software_suppliers"

    id = db.Column(db.Integer, primary_key=True)
    nome = db.Column(db.String(255), unique=True, nullable=False)
    cnpj = db.Column(db.String(14), unique=True, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    created_by = db.Column(db.String(80), nullable=True)
    updated_at = db.Column(db.DateTime, nullable=True)
    updated_by = db.Column(db.String(80), nullable=True)

    @property
    def cnpj_fmt(self) -> str:
        c = self.cnpj or ""
        return f"{c[:2]}.{c[2:5]}.{c[5:8]}/{c[8:12]}-{c[12:]}" if len(c) == 14 else c


class SoftwareLicense(db.Model):
    """Licença de software contratada (Softwares > Contratados — atlas/licencas.py).

    Desde nov/2026 gerida só pelo ATLAS: a VIEW_BI_TI_SOFT do Protheus (tabela ZZY) é copiada
    uma única vez e padronizada (atlas/licencas_migracao.py). Origem "protheus" só existe em
    bancos que tinham a sincronização antiga e ainda não fizeram essa cópia; depois dela tudo
    é "atlas".

    Identificação: `codigo` = "<SIGLA>-<NNNN>" (gerado pelo ATLAS a partir da sigla do
    software, único — cada licença tem o seu, inclusive as que tinham código repetido na view).
    `codigo_legado` não é mais usado (coluna antiga, mantida vazia).
    Vencimento: `perpetua` True = sem vencimento; False = com `data_fim`; None = não definido
    (pendência de cadastro). Valor em centavos (`valor_centavos`) do período vigente — o
    histórico de compras/renovações fica em `software_license_renewals`.

    A chave de ativação fica cifrada em repouso e só é enviada ao navegador quando alguém com
    a permissão "Licenças de software" pede para vê-la (registrado em `license_log`).
    """

    __tablename__ = "software_licenses"
    __table_args__ = (db.UniqueConstraint("origin", "codigo", name="uq_software_licenses_origin_codigo"),)

    ORIGIN_PROTHEUS = "protheus"
    ORIGIN_ATLAS = "atlas"
    # "m365" nunca é gravado numa licença: é a origem das linhas do Registro > Licenças geradas
    # pela sincronização com o Microsoft 365 (atlas/licencas_m365.py) e o rótulo do filtro de
    # origem da lista (licenças dos softwares mapeados em Configurações > Microsoft).
    ORIGIN_M365 = "m365"
    ORIGIN_LABELS = {ORIGIN_PROTHEUS: "Protheus", ORIGIN_ATLAS: "ATLAS", ORIGIN_M365: "Microsoft 365"}

    id = db.Column(db.Integer, primary_key=True)
    origin = db.Column(db.String(10), nullable=False, index=True)
    product_id = db.Column(db.Integer, db.ForeignKey("software_products.id"), nullable=True, index=True)
    supplier_id = db.Column(db.Integer, db.ForeignKey("software_suppliers.id"), nullable=True, index=True)
    grupo = db.Column(db.String(50), nullable=True, index=True)  # sigla do software (cópia)
    codigo = db.Column(db.String(50), nullable=False)  # "<SIGLA>-<NNNN>"
    codigo_legado = db.Column(db.String(50), nullable=True, index=True)  # sem uso (antigo ZZY_CODIGO)
    descricao = db.Column(db.String(255), nullable=True, index=True)  # nome do software (cópia)
    license_key_encrypted = db.Column(db.Text, nullable=True)  # ZZY_LICENC, cifrada
    locado = db.Column(db.Boolean, nullable=True)  # ZZY_LOCADO (S/N): licença alugada/assinatura
    perpetua = db.Column(db.Boolean, nullable=True)
    valor_centavos = db.Column(db.Integer, nullable=True)  # valor pago no período vigente
    nota_fiscal = db.Column(db.String(50), nullable=True)  # ZZY_NF (sem zeros à esquerda)
    fornecedor = db.Column(db.String(255), nullable=True)  # nome do fornecedor (cópia)
    data_nf = db.Column(db.Date, nullable=True)  # ZZY_DTNF
    data_fim = db.Column(db.Date, nullable=True, index=True)  # ZZY_DTFIM: vencimento
    filial_compra = db.Column(db.String(50), nullable=True)  # ZZY_FILCOM
    status = db.Column(db.String(50), nullable=True)  # ZZY_STATUS
    # IDENT do Protheus (só referência histórica) e o colaborador que usa a licença hoje.
    ident = db.Column(db.String(500), nullable=True)
    centro_custo = db.Column(db.String(50), nullable=True)
    matricula = db.Column(db.String(20), nullable=True, index=True)
    colaborador = db.Column(db.String(255), nullable=True)
    observacao = db.Column(db.Text, nullable=True)
    last_synced_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    created_by = db.Column(db.String(80), nullable=True)
    updated_at = db.Column(db.DateTime, nullable=True)
    updated_by = db.Column(db.String(80), nullable=True)

    product = db.relationship("SoftwareProduct")
    supplier = db.relationship("SoftwareSupplier")

    @property
    def has_key(self) -> bool:
        return bool(self.license_key_encrypted)

    @property
    def editable(self) -> bool:
        return self.origin == self.ORIGIN_ATLAS

    @property
    def valor(self) -> float | None:
        return None if self.valor_centavos is None else self.valor_centavos / 100


class LicenseRenewal(db.Model):
    """Período contratado de uma licença (compra inicial e cada renovação): nota fiscal, valor,
    fornecedor e vigência. O período mais recente é o que está copiado na própria licença."""

    __tablename__ = "software_license_renewals"

    SOURCE_MIGRATION = "migracao"  # cópia da view do Protheus
    SOURCE_MANUAL = "manual"
    SOURCE_IMPORT = "planilha"  # importação de planilha (atualização em massa)
    SOURCE_EMAIL = "email"  # leitura automática de nota fiscal (próxima etapa)
    SOURCE_LABELS = {SOURCE_MIGRATION: "Cópia do Protheus", SOURCE_MANUAL: "Manual", SOURCE_IMPORT: "Planilha",
                     SOURCE_EMAIL: "Nota fiscal (e-mail)"}

    id = db.Column(db.Integer, primary_key=True)
    license_id = db.Column(db.Integer, db.ForeignKey("software_licenses.id"), nullable=False, index=True)
    supplier_id = db.Column(db.Integer, db.ForeignKey("software_suppliers.id"), nullable=True)
    nota_fiscal = db.Column(db.String(50), nullable=True)
    data_nf = db.Column(db.Date, nullable=True)
    valor_centavos = db.Column(db.Integer, nullable=True)
    perpetua = db.Column(db.Boolean, nullable=True)
    data_fim = db.Column(db.Date, nullable=True)
    data_fim_anterior = db.Column(db.Date, nullable=True)
    source = db.Column(db.String(20), nullable=False, default=SOURCE_MANUAL)
    observacao = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    created_by = db.Column(db.String(80), nullable=True)

    supplier = db.relationship("SoftwareSupplier")

    @property
    def valor(self) -> float | None:
        return None if self.valor_centavos is None else self.valor_centavos / 100


class LicenseAssignment(db.Model):
    """Quem usou a licença e quando (troca de colaborador). `ended_on` vazio = uso atual.

    source "m365": atribuição feita pela sincronização com o Microsoft 365
    (atlas/licencas_m365.py); `m365_upn` guarda a conta (UPN, minúsculo) que ocupa a licença —
    é o vínculo licença <-> conta usado para não duplicar."""

    __tablename__ = "software_license_assignments"

    SOURCE_M365 = "m365"
    SOURCE_LABELS = {"migracao": "Cópia do Protheus", "manual": "Manual", "planilha": "Planilha",
                     SOURCE_M365: "Microsoft 365"}

    id = db.Column(db.Integer, primary_key=True)
    license_id = db.Column(db.Integer, db.ForeignKey("software_licenses.id"), nullable=False, index=True)
    matricula = db.Column(db.String(20), nullable=True)
    colaborador = db.Column(db.String(255), nullable=True)
    centro_custo = db.Column(db.String(50), nullable=True)
    started_on = db.Column(db.Date, nullable=True)
    ended_on = db.Column(db.Date, nullable=True)
    source = db.Column(db.String(20), nullable=False, default="manual")  # "migracao" | "manual" | "planilha" | "m365"
    observacao = db.Column(db.Text, nullable=True)
    m365_upn = db.Column(db.String(255), nullable=True, index=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    created_by = db.Column(db.String(80), nullable=True)


class LicenseConfig(db.Model):
    """Estado do módulo Contratados (linha única): quando a cópia única da view do Protheus
    foi feita, por quem e o resumo da padronização."""

    __tablename__ = "license_config"

    id = db.Column(db.Integer, primary_key=True)
    migrated_at = db.Column(db.DateTime, nullable=True)
    migrated_by = db.Column(db.String(80), nullable=True)
    migration_summary = db.Column(db.Text, nullable=True)


class LicenseLog(db.Model):
    """Registro do módulo Contratados (tela Registro > Licenças): quem viu chaves de ativação
    e quem cadastrou, alterou, excluiu ou importou licenças no ATLAS. Grava código e software
    como texto (a licença pode deixar de existir)."""

    __tablename__ = "license_log"

    ACTION_VIEW_KEY = "ver_chave"
    ACTION_CREATE = "cadastro"
    ACTION_UPDATE = "alteracao"
    ACTION_DELETE = "exclusao"
    ACTION_IMPORT = "importacao"
    ACTION_RENEW = "renovacao"
    ACTION_ASSIGN = "troca_colaborador"
    ACTION_MIGRATE = "migracao"
    ACTION_CATALOG = "catalogo"
    # Sincronização com o Microsoft 365 (atlas/licencas_m365.py).
    ACTION_RELEASE = "liberacao"
    ACTION_M365_ALERT = "alerta_m365"
    ACTION_M365_SYNC = "sincronizacao_m365"
    ACTION_LABELS = {
        ACTION_VIEW_KEY: "Visualizou a chave",
        ACTION_CREATE: "Cadastrou",
        ACTION_UPDATE: "Alterou",
        ACTION_DELETE: "Excluiu",
        ACTION_IMPORT: "Importou planilha",
        ACTION_RENEW: "Renovou",
        ACTION_ASSIGN: "Trocou o colaborador",
        ACTION_MIGRATE: "Copiou da view do Protheus",
        ACTION_CATALOG: "Alterou o catálogo",
        ACTION_RELEASE: "Liberou a licença",
        ACTION_M365_ALERT: "Alerta Microsoft 365",
        ACTION_M365_SYNC: "Sincronizou com o Microsoft 365",
    }

    id = db.Column(db.Integer, primary_key=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, index=True)
    action = db.Column(db.String(20), nullable=False)
    license_id = db.Column(db.Integer, nullable=True)
    origin = db.Column(db.String(10), nullable=True)
    codigo = db.Column(db.String(50), nullable=True)
    descricao = db.Column(db.String(255), nullable=True)
    detail = db.Column(db.Text, nullable=True)
    performed_by = db.Column(db.String(80), nullable=False)


class M365ProductMap(db.Model):
    """SKU do Microsoft 365 -> software do catálogo (Configurações > Microsoft). Depois de cada
    snapshot Microsoft, as licenças do software espelham o SKU: quantidade = contratadas,
    colaboradores = contas com a licença (atlas/licencas_m365.py)."""

    __tablename__ = "m365_product_map"

    id = db.Column(db.Integer, primary_key=True)
    sku = db.Column(db.String(120), unique=True, nullable=False)  # skuPartNumber do Graph
    product_id = db.Column(db.Integer, db.ForeignKey("software_products.id"), unique=True, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    created_by = db.Column(db.String(80), nullable=True)

    product = db.relationship("SoftwareProduct")


class M365LicenseSyncState(db.Model):
    """Estado da sincronização Microsoft 365 -> Contratados (linha única, id=1).

    `initial_loaded_at` vazio = carga inicial ainda não confirmada: a rotina automática não grava
    nada e a tela Contratados mostra a pré-visualização. `blocked_*` = execução retida por uma
    trava (leitura suspeita do Graph) aguardando confirmação manual ou o próximo snapshot.
    `alerts` = avisos da última execução (mostrados na tela Contratados)."""

    __tablename__ = "m365_license_sync_state"

    id = db.Column(db.Integer, primary_key=True)
    initial_loaded_at = db.Column(db.DateTime, nullable=True)
    initial_loaded_by = db.Column(db.String(80), nullable=True)
    last_snapshot_id = db.Column(db.Integer, nullable=True)
    last_run_at = db.Column(db.DateTime, nullable=True)
    last_run_by = db.Column(db.String(80), nullable=True)
    last_summary = db.Column(db.Text, nullable=True)
    blocked_snapshot_id = db.Column(db.Integer, nullable=True)
    blocked_reason = db.Column(db.Text, nullable=True)
    alerts = db.Column(db.Text, nullable=True)


class LicenseNotificationConfig(ScheduleMixin, db.Model):
    """Aviso por e-mail de licenças vencendo (Configurações > Notificações). Linha única (id=1).

    Conferido uma vez por dia no horário `send_time` (o ScheduleMixin é usado como diário,
    todos os dias). `days` = antecedências marcadas ("30,15,10,5"): cada licença recebe um
    aviso por antecedência (ver LicenseAlertSent).
    """

    __tablename__ = "license_notification_config"

    DAY_OPTIONS = (30, 15, 10, 5)

    id = db.Column(db.Integer, primary_key=True)
    enabled = db.Column(db.Boolean, nullable=False, default=False)
    account_id = db.Column(db.Integer, db.ForeignKey("email_accounts.id"), nullable=True)
    days = db.Column(db.String(30), nullable=False, default="30,15,5")
    updated_at = db.Column(db.DateTime, nullable=True)
    updated_by = db.Column(db.String(80), nullable=True)

    account = db.relationship("EmailAccount")

    @property
    def day_list(self) -> list[int]:
        values = {int(v) for v in (self.days or "").split(",") if v.strip().isdigit()}
        return sorted((d for d in values if d in self.DAY_OPTIONS), reverse=True)


class LicenseNotificationRecipient(db.Model):
    """Quem recebe os avisos de licenças vencendo."""

    __tablename__ = "license_notification_recipients"

    id = db.Column(db.Integer, primary_key=True)
    email = db.Column(db.String(255), unique=True, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    created_by = db.Column(db.String(80), nullable=True)


class LicenseAlertSent(db.Model):
    """Aviso de vencimento já enviado: uma linha por licença x data de vencimento x
    antecedência (30/15/10/5). Renovou (outra data de vencimento) = avisos novos."""

    __tablename__ = "license_alerts_sent"
    __table_args__ = (
        db.UniqueConstraint("license_id", "data_fim", "days", name="uq_license_alerts_sent"),
    )

    id = db.Column(db.Integer, primary_key=True)
    license_id = db.Column(db.Integer, nullable=False, index=True)
    data_fim = db.Column(db.Date, nullable=False)
    days = db.Column(db.Integer, nullable=False)
    sent_at = db.Column(db.DateTime, default=datetime.utcnow)


class EmailLog(db.Model):
    """Todo e-mail enviado (ou que falhou) pelo ATLAS — "Últimos envios" em Notificações."""

    __tablename__ = "email_log"

    KIND_INCONFORMIDADES = "inconformidades"
    KIND_APROVACAO_NOVA = "aprovacao_nova"
    KIND_APROVACOES_RELATORIO = "aprovacoes_relatorio"
    KIND_TESTE = "teste"
    KIND_COLABORADORES = "colaboradores"
    KIND_LICENCAS = "licencas"
    KIND_VERIFICACAO = "verificacao"
    KIND_ACESSO = "acesso"
    KIND_DEVOLUCAO = "devolucao"
    KIND_NOVIDADES = "novidades"
    KIND_LOCACAO = "locacao"
    KIND_LOCACAO_AVISO = "locacao_aviso"
    KIND_ENVIO_OBRA_ALERTA = "envio_obra_alerta"
    KIND_LABELS = {
        KIND_INCONFORMIDADES: "Inconformidades",
        KIND_APROVACAO_NOVA: "Nova aprovação pendente",
        KIND_APROVACOES_RELATORIO: "Relatório de aprovações pendentes",
        KIND_TESTE: "Teste da conta",
        KIND_COLABORADORES: "Novos colaboradores",
        KIND_LICENCAS: "Licenças vencendo",
        KIND_VERIFICACAO: "Código de verificação (login)",
        KIND_ACESSO: "Pedido de acesso",
        KIND_DEVOLUCAO: "Devolução (sininho)",
        KIND_NOVIDADES: "Novidades: rascunho para revisar",
        KIND_LOCACAO: "Solicitação de locação (EMC)",
        KIND_LOCACAO_AVISO: "Locação (sininho)",
        KIND_ENVIO_OBRA_ALERTA: "Envio à Obra: notebooks na sede (sininho)",
    }

    id = db.Column(db.Integer, primary_key=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, index=True)
    kind = db.Column(db.String(30), nullable=False)
    filial = db.Column(db.String(120), nullable=True)
    account = db.Column(db.String(255), nullable=True)  # remetente (texto: a conta pode ser excluída)
    recipients = db.Column(db.Text, nullable=True)
    subject = db.Column(db.String(500), nullable=True)
    status = db.Column(db.String(10), nullable=False)  # "ok" | "erro"
    error = db.Column(db.Text, nullable=True)
    triggered_by = db.Column(db.String(80), nullable=False)  # login de quem enviou ou "agendado"

    @property
    def kind_label(self) -> str:
        return self.KIND_LABELS.get(self.kind, self.kind)


class SourceSchedule(ScheduleMixin, db.Model):
    """Atualização automática de uma fonte de dados (Configurações > Conexões): uma linha por
    fonte ("absolute", "softwares", "emc", "protheus", "sharepoint"). Regras em
    atlas/agendamento.py; quem executa são as tarefas agendadas com `--agendado`."""

    __tablename__ = "source_schedules"

    FREQ_INTERVAL = "intervalo"
    FREQ_LABELS = {FREQ_INTERVAL: "A cada intervalo", **ScheduleMixin.FREQ_LABELS}

    id = db.Column(db.Integer, primary_key=True)
    source = db.Column(db.String(20), unique=True, nullable=False)
    enabled = db.Column(db.Boolean, nullable=False, default=False)
    interval_minutes = db.Column(db.Integer, nullable=False, default=60)  # modo "a cada intervalo"
    # "Executar agora": a tarefa roda na próxima verificação, mesmo fora do horário/desligada.
    run_requested_at = db.Column(db.DateTime, nullable=True)
    run_requested_by = db.Column(db.String(80), nullable=True)
    last_status = db.Column(db.String(10), nullable=True)  # "ok" | "erro" (última execução agendada)
    last_message = db.Column(db.Text, nullable=True)
    last_finished_at = db.Column(db.DateTime, nullable=True)
    updated_at = db.Column(db.DateTime, nullable=True)
    updated_by = db.Column(db.String(80), nullable=True)


# ---------------------------------------------------------------------------------------
# Microsoft > Movimentações de Licenças (licenças do Microsoft 365 + Widget de Licenças)
# Regras em atlas/m365.py; tela em blueprints/m365.py; API do widget em blueprints/m365_api.py.
# ---------------------------------------------------------------------------------------


class M365Config(db.Model):
    """Acesso ao Microsoft 365 (Graph /subscribedSkus) e padrões do Widget de Licenças —
    Configurações > Microsoft. Linha única (id=1).

    Login de aplicativo do Entra ID (client credentials) com a permissão de aplicativo
    Organization.Read.All: o mesmo aplicativo de Conexões > SharePoint ou um próprio (segredo
    cifrado). Os widgets nunca falam com a Microsoft — leem do ATLAS (atlas/m365.py::ensure_fresh).
    """

    __tablename__ = "m365_config"

    id = db.Column(db.Integer, primary_key=True)
    use_sharepoint_app = db.Column(db.Boolean, nullable=False, default=False)
    tenant_id = db.Column(db.String(64), nullable=True)
    client_id = db.Column(db.String(64), nullable=True)
    client_secret_encrypted = db.Column(db.Text, nullable=True)
    secret_expires_at = db.Column(db.Date, nullable=True)
    # Padrões do widget (cada analista ainda pode trocar a periodicidade no próprio widget).
    widget_title = db.Column(db.String(120), nullable=False, default="Quantidade de Licenças em Uso")
    widget_interval_minutes = db.Column(db.Integer, nullable=False, default=1)
    alert_default = db.Column(db.Integer, nullable=False, default=0)
    show_unmapped_negative = db.Column(db.Boolean, nullable=False, default=True)
    # Sem uso: os snapshots do Microsoft não são mais apagados por tempo (não há retenção).
    snapshot_retention_days = db.Column(db.Integer, nullable=False, default=90)
    last_checked_at = db.Column(db.DateTime, nullable=True)  # UTC: última leitura (com ou sem erro)
    last_success_at = db.Column(db.DateTime, nullable=True)  # UTC: última leitura bem-sucedida
    last_error = db.Column(db.Text, nullable=True)
    updated_at = db.Column(db.DateTime, nullable=True)
    updated_by = db.Column(db.String(80), nullable=True)

    def is_configured(self) -> bool:
        return bool(self.updated_at)


class M365Sku(db.Model):
    """Uma licença (SKU) do tenant: quantidade atual e como aparece no widget/módulo."""

    __tablename__ = "m365_skus"

    SHOW_ALWAYS = "sempre"
    SHOW_NEGATIVE = "negativo"
    SHOW_NEVER = "nunca"
    SHOW_LABELS = {SHOW_ALWAYS: "Sempre", SHOW_NEGATIVE: "Só com saldo negativo", SHOW_NEVER: "Nunca"}

    id = db.Column(db.Integer, primary_key=True)
    sku = db.Column(db.String(120), unique=True, nullable=False)  # skuPartNumber do Graph
    display_name = db.Column(db.String(120), nullable=False, default="")
    show = db.Column(db.String(10), nullable=False, default=SHOW_NEGATIVE)
    alert = db.Column(db.Integer, nullable=True)  # destaca quando Disp. <= alert (None = padrão)
    total = db.Column(db.Integer, nullable=True)  # prepaidUnits.enabled (None = nunca lida)
    consumed = db.Column(db.Integer, nullable=True)
    last_seen_at = db.Column(db.DateTime, nullable=True)  # UTC: última vez que veio do Graph

    @property
    def name(self) -> str:
        return self.display_name or self.sku

    @property
    def available(self) -> int | None:
        return None if self.total is None else self.total - (self.consumed or 0)


class M365SkuHistory(db.Model):
    """Quantidades de uma licença ao longo do tempo: uma linha a cada mudança (contratadas ou
    em uso) — linha do tempo e variações mês a mês do módulo."""

    __tablename__ = "m365_sku_history"

    id = db.Column(db.Integer, primary_key=True)
    sku = db.Column(db.String(120), nullable=False, index=True)
    total = db.Column(db.Integer, nullable=False)
    consumed = db.Column(db.Integer, nullable=False)
    captured_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, index=True)
    # None = leitura do Graph. "importado" = registro anterior à coleta (m365.import_history):
    # só a quantidade contratada vale, `consumed` fica 0 e é ignorado.
    origin = db.Column(db.String(20))
    changed_by = db.Column(db.String(120))  # nome de quem fez a alteração (só nos importados)

    ORIGIN_IMPORTED = "importado"


class M365Participant(db.Model):
    """Papel de um usuário do ATLAS no Widget de Licenças (Configurações > Microsoft).
    Só quem tem algum papel entra no widget."""

    __tablename__ = "m365_participants"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), unique=True, nullable=False)
    is_requester = db.Column(db.Boolean, nullable=False, default=False)  # pede licenças
    is_provisioner = db.Column(db.Boolean, nullable=False, default=False)  # provisiona/atende
    updated_at = db.Column(db.DateTime, nullable=True)
    updated_by = db.Column(db.String(80), nullable=True)

    user = db.relationship("User")


class M365ApiToken(db.Model):
    """Sessão de um widget (login com usuário e senha do ATLAS ou conta Microsoft). Só o hash do
    token fica no banco. `app` = qual widget abriu a sessão (APP_*); o token só vale nele."""

    __tablename__ = "m365_api_tokens"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    token_hash = db.Column(db.String(64), unique=True, nullable=False)
    machine = db.Column(db.String(120), nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    last_used_at = db.Column(db.DateTime, nullable=True)
    revoked_at = db.Column(db.DateTime, nullable=True)
    revoked_by = db.Column(db.String(80), nullable=True)
    app = db.Column(db.String(20), nullable=False, default="licencas")

    user = db.relationship("User")

    APP_LICENCAS = "licencas"
    APP_COLABORADORES = "colaboradores"
    APP_LABELS = {APP_LICENCAS: "Licenças", APP_COLABORADORES: "Colaboradores"}

    @property
    def app_label(self) -> str:
        return self.APP_LABELS.get(self.app or self.APP_LICENCAS, self.app)


class EmployeeLookupLog(db.Model):
    """Consultas feitas no widget Consulta de Colaboradores (atlas/blueprints/colaboradores_api.py):
    quem buscou, por nome ou CPF (o CPF pesquisado fica mascarado) e quantos registros vieram."""

    __tablename__ = "employee_lookup_log"

    id = db.Column(db.Integer, primary_key=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, index=True)
    username = db.Column(db.String(80), nullable=False, index=True)
    kind = db.Column(db.String(10), nullable=False)  # "nome" | "cpf"
    term = db.Column(db.String(120), nullable=False)
    results = db.Column(db.Integer, nullable=True)
    error = db.Column(db.String(500), nullable=True)


class M365LicenseRequest(db.Model):
    """Solicitação de licenças feita pelo widget (solicitante -> responsável pelo provisionamento)."""

    __tablename__ = "m365_license_requests"

    STATUS_PENDING = "pendente"
    STATUS_DONE = "atendida"
    STATUS_CANCELLED = "cancelada"
    # Excluída: some das listas e indicadores, mas o registro fica (auditoria; filtro "Excluída"
    # do histórico, visível a administradores).
    STATUS_DELETED = "excluida"
    STATUS_LABELS = {STATUS_PENDING: "Pendente", STATUS_DONE: "Atendida", STATUS_CANCELLED: "Cancelada",
                     STATUS_DELETED: "Excluída"}

    id = db.Column(db.Integer, primary_key=True)
    sku = db.Column(db.String(120), nullable=False, index=True)
    sku_name = db.Column(db.String(120), nullable=False)  # nome exibido no momento do pedido
    quantity = db.Column(db.Integer, nullable=False)
    reason = db.Column(db.Text, nullable=True)  # para quem / por quê
    status = db.Column(db.String(10), nullable=False, default=STATUS_PENDING, index=True)
    requested_by = db.Column(db.String(80), nullable=False)
    requested_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    last_notified_at = db.Column(db.DateTime, nullable=True)  # criação ou último "Reenviar"
    notify_count = db.Column(db.Integer, nullable=False, default=1)
    # Total contratado da licença quando o pedido foi feito e quando foi atendido (conferência).
    total_at_request = db.Column(db.Integer, nullable=True)
    total_at_done = db.Column(db.Integer, nullable=True)
    done_by = db.Column(db.String(80), nullable=True)
    done_at = db.Column(db.DateTime, nullable=True)
    done_note = db.Column(db.Text, nullable=True)
    # Solicitante viu o "Atendida" no widget (some da lista dele).
    acknowledged_at = db.Column(db.DateTime, nullable=True)
    cancelled_by = db.Column(db.String(80), nullable=True)
    cancelled_at = db.Column(db.DateTime, nullable=True)
    deleted_by = db.Column(db.String(80), nullable=True)
    deleted_at = db.Column(db.DateTime, nullable=True)

    @property
    def status_label(self) -> str:
        return self.STATUS_LABELS.get(self.status, self.status)


class M365RequestEvent(db.Model):
    """Histórico das solicitações (criada, reenviada, atendida, cancelada). Os widgets
    acompanham pelo id: o que é novo desde a última consulta vira notificação."""

    __tablename__ = "m365_request_events"

    CREATED = "criada"
    RESENT = "reenviada"
    DONE = "atendida"
    CANCELLED = "cancelada"
    DELETED = "excluida"
    LABELS = {CREATED: "Solicitada", RESENT: "Notificação reenviada", DONE: "Atendida", CANCELLED: "Cancelada",
              DELETED: "Excluída"}

    id = db.Column(db.Integer, primary_key=True)
    request_id = db.Column(db.Integer, db.ForeignKey("m365_license_requests.id"), nullable=False, index=True)
    kind = db.Column(db.String(12), nullable=False)
    performed_by = db.Column(db.String(80), nullable=False)
    note = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)

    request = db.relationship("M365LicenseRequest")


# ---------------------------------------------------------------------------------------
# Microsoft > Faturamento (rateio da fatura da Lattine entre obras/filiais e sede)
# Regras em atlas/faturamento.py; tela em blueprints/faturamento.py.
# ---------------------------------------------------------------------------------------


class M365Snapshot(db.Model):
    """Foto do ambiente Microsoft num dia: contas e licenças atribuídas, quantidades de cada
    licença, armazenamento de cada site do SharePoint e a view de colaboradores do Protheus.
    O faturamento de uma competência é calculado sobre o snapshot escolhido."""

    __tablename__ = "m365_snapshots"

    SOURCE_GRAPH = "graph"
    SOURCE_FILES = "arquivos"
    # Snapshot diário da tarefa "ATLAS - Snapshot Microsoft". Nenhum snapshot do Microsoft é
    # apagado por tempo (sem retenção): ficam até alguém excluir.
    SOURCE_SCHEDULED = "agendado"
    # Botão "Atualizar agora" de Softwares > Contratados.
    SOURCE_LICENSES = "licencas"
    SOURCE_LABELS = {SOURCE_GRAPH: "Microsoft Graph", SOURCE_FILES: "Arquivos importados",
                     SOURCE_SCHEDULED: "Diário (agendado)", SOURCE_LICENSES: "Atualização de licenças (Contratados)"}

    id = db.Column(db.Integer, primary_key=True)
    taken_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)  # UTC
    taken_by = db.Column(db.String(80), nullable=False)
    source = db.Column(db.String(10), nullable=False, default=SOURCE_GRAPH)
    collected_on = db.Column(db.Date, nullable=True)  # dia dos dados de contas e licenças
    storage_report_date = db.Column(db.Date, nullable=True)  # Report Refresh Date do Graph
    protheus_source = db.Column(db.String(255), nullable=True)  # "view" ou nome do arquivo
    note = db.Column(db.String(255), nullable=True)
    accounts_count = db.Column(db.Integer, nullable=False, default=0)
    assignments_count = db.Column(db.Integer, nullable=False, default=0)
    sites_count = db.Column(db.Integer, nullable=False, default=0)
    employees_count = db.Column(db.Integer, nullable=False, default=0)

    @property
    def label(self) -> str:
        day = self.collected_on.strftime("%d/%m/%Y") if self.collected_on else "?"
        return f"Snapshot nº {self.id} — {day}"


class M365SnapshotSku(db.Model):
    """Quantidade de cada licença do tenant no snapshot (/subscribedSkus)."""

    __tablename__ = "m365_snapshot_skus"

    id = db.Column(db.Integer, primary_key=True)
    snapshot_id = db.Column(db.Integer, db.ForeignKey("m365_snapshots.id"), nullable=False, index=True)
    sku = db.Column(db.String(120), nullable=False)
    total = db.Column(db.Integer, nullable=False, default=0)  # prepaidUnits.enabled
    consumed = db.Column(db.Integer, nullable=False, default=0)  # consumedUnits


class M365SnapshotLicense(db.Model):
    """Uma licença atribuída a uma conta no snapshot (conta × licença)."""

    __tablename__ = "m365_snapshot_licenses"

    id = db.Column(db.Integer, primary_key=True)
    snapshot_id = db.Column(db.Integer, db.ForeignKey("m365_snapshots.id"), nullable=False, index=True)
    user_id = db.Column(db.String(64), nullable=False)
    display_name = db.Column(db.String(255), nullable=True)
    mail = db.Column(db.String(255), nullable=True)
    upn = db.Column(db.String(255), nullable=True)
    enabled = db.Column(db.Boolean, nullable=True)
    user_type = db.Column(db.String(20), nullable=True)
    sku = db.Column(db.String(120), nullable=False)


class M365SnapshotSite(db.Model):
    """Armazenamento de um site do SharePoint no snapshot (getSharePointSiteUsageDetail)."""

    __tablename__ = "m365_snapshot_sites"

    id = db.Column(db.Integer, primary_key=True)
    snapshot_id = db.Column(db.Integer, db.ForeignKey("m365_snapshots.id"), nullable=False, index=True)
    site_id = db.Column(db.String(64), nullable=True)
    url = db.Column(db.String(500), nullable=True)
    name = db.Column(db.String(255), nullable=True)
    storage_bytes = db.Column(db.BigInteger, nullable=False, default=0)
    is_deleted = db.Column(db.Boolean, nullable=False, default=False)
    template = db.Column(db.String(60), nullable=True)


class M365SnapshotEmployee(db.Model):
    """Registro da view de colaboradores do Protheus no snapshot (colunas do rateio e o setor,
    exibido em Softwares > Contratados; CPF e função não são guardados)."""

    __tablename__ = "m365_snapshot_employees"

    id = db.Column(db.Integer, primary_key=True)
    snapshot_id = db.Column(db.Integer, db.ForeignKey("m365_snapshots.id"), nullable=False, index=True)
    filial = db.Column(db.String(10), nullable=True)
    matricula = db.Column(db.String(20), nullable=True)
    nome = db.Column(db.String(120), nullable=True)
    admissao = db.Column(db.Date, nullable=True)
    demissao = db.Column(db.Date, nullable=True)
    centro_custo = db.Column(db.String(30), nullable=True)
    situacao = db.Column(db.String(30), nullable=True)
    email = db.Column(db.String(255), nullable=True)
    setor = db.Column(db.String(120), nullable=True)  # SETOR da VIEW_BI_TI_SRA (Softwares > Contratados)


class M365Account(db.Model):
    """Conta do Microsoft 365 como estava na última leitura (Acompanhamentos > Microsoft; convidados
    ficam de fora). A leitura seguinte é comparada com ela para gerar o histórico
    (`M365AccountEvent`) — regras em atlas/acompanhamento_microsoft.py."""

    __tablename__ = "m365_accounts"

    SITUACAO_ATIVO = "Ativo"
    SITUACAO_DESLIGADO = "Desligado"
    SITUACAO_SEM_CADASTRO = "Sem cadastro"  # conta de setor, sala, serviço: não está na view do Protheus

    FILIAL_PROTHEUS = "protheus"
    FILIAL_EMAIL = "email"  # código da obra no endereço (suprimentos.m446@)

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.String(64), nullable=True, unique=True)  # id do Graph (None = carga inicial)
    upn = db.Column(db.String(255), nullable=False, index=True)
    mail = db.Column(db.String(255), nullable=True)
    name = db.Column(db.String(255), nullable=True)
    enabled = db.Column(db.Boolean, nullable=True)
    skus = db.Column(db.Text, nullable=False, default="")  # skuPartNumber separados por ";"
    quota_gb = db.Column(db.Float, nullable=True)  # None = sem caixa de e-mail no relatório
    used_pct = db.Column(db.Float, nullable=True)
    last_activity = db.Column(db.Date, nullable=True)  # última atividade da caixa de e-mail
    filial = db.Column(db.String(10), nullable=True)  # última conhecida (M.450)
    filial_source = db.Column(db.String(10), nullable=True)
    situacao = db.Column(db.String(20), nullable=True)

    @property
    def sku_list(self) -> list[str]:
        return [s for s in (self.skus or "").split(";") if s]


class M365AccountEvent(db.Model):
    """Ocorrência do histórico de contas (Acompanhamentos > Microsoft). Nunca é apagada."""

    __tablename__ = "m365_account_events"

    CONTA_INCLUIDA = "conta_incluida"
    CONTA_EXCLUIDA = "conta_excluida"
    LICENCA_INCLUIDA = "licenca_incluida"
    LICENCA_REMOVIDA = "licenca_removida"
    TRANSFERENCIA = "transferencia"
    KIND_LABELS = {CONTA_INCLUIDA: "Conta incluída", CONTA_EXCLUIDA: "Conta excluída",
                   LICENCA_INCLUIDA: "Licença incluída", LICENCA_REMOVIDA: "Licença removida",
                   TRANSFERENCIA: "Transferência"}

    ORIGIN_IMPORTED = "importado"  # Auditoria_Licencas.csv do Power BI (até 07/12/2026)

    id = db.Column(db.Integer, primary_key=True)
    at = db.Column(db.DateTime, nullable=False, index=True)  # UTC
    kind = db.Column(db.String(20), nullable=False)
    name = db.Column(db.String(255), nullable=True)
    email = db.Column(db.String(255), nullable=False, index=True)  # minúsculo
    filial = db.Column(db.String(10), nullable=True)  # na data da ocorrência (transferência: destino)
    filial_from = db.Column(db.String(10), nullable=True)  # só na transferência
    # Licença incluída/removida ou as que a conta excluída tinha (";"). "" = nenhuma; None = não se sabe.
    skus = db.Column(db.Text, nullable=True)
    origin = db.Column(db.String(20), nullable=True)


class M365FixedAccount(db.Model):
    """E-mail com centro de custo fixo no Faturamento Microsoft (Configurações > Licenças M365):
    vale antes de qualquer outra regra (contas sem colaborador ativo no Protheus, por exemplo)."""

    __tablename__ = "m365_fixed_accounts"

    id = db.Column(db.Integer, primary_key=True)
    email = db.Column(db.String(255), nullable=False, unique=True)  # minúsculo
    cost_center = db.Column(db.String(10), nullable=False)  # M.002
    note = db.Column(db.String(255), nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    created_by = db.Column(db.String(80), nullable=True)


class M365FixedSite(db.Model):
    """Site do SharePoint com centro de custo fixo no Faturamento Microsoft (Configurações > Licenças M365 >
    Faturamento): vale antes do código da obra e cobra também sites que não são de obra."""

    __tablename__ = "m365_fixed_sites"

    id = db.Column(db.Integer, primary_key=True)
    site = db.Column(db.String(500), nullable=False)  # nome ou endereço, como foi digitado
    site_key = db.Column(db.String(500), nullable=False, unique=True)  # faturamento.site_key
    cost_center = db.Column(db.String(10), nullable=False)  # M.447
    note = db.Column(db.String(255), nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    created_by = db.Column(db.String(80), nullable=True)


class LattineSkuMap(db.Model):
    """De-para do nome da licença no pedido da Lattine para a licença do Graph (skuPartNumber),
    o tipo de cobrança e o grupo (licenças do mesmo grupo dividem o valor entre todas as contas)."""

    __tablename__ = "lattine_sku_map"

    TIPO_USUARIO = "USUARIO"
    TIPO_ARMAZENAMENTO = "ARMAZENAMENTO"
    TIPO_CONSUMO = "CONSUMO"
    TIPO_LABELS = {TIPO_USUARIO: "Por conta", TIPO_ARMAZENAMENTO: "Armazenamento (obras)",
                   TIPO_CONSUMO: "Consumo (fora da NF)"}

    id = db.Column(db.Integer, primary_key=True)
    order_name = db.Column(db.String(200), unique=True, nullable=False)  # nome no pedido, maiúsculo
    sku = db.Column(db.String(120), nullable=False, default="")
    tipo = db.Column(db.String(15), nullable=False, default=TIPO_USUARIO)
    grupo = db.Column(db.String(120), nullable=True)  # vazio = a própria licença
    updated_at = db.Column(db.DateTime, nullable=True)
    updated_by = db.Column(db.String(80), nullable=True)

    @property
    def group_key(self) -> str:
        return self.grupo or self.sku


class LattineBilling(db.Model):
    """Faturamento de uma competência: pedido da Lattine importado + snapshot usado no rateio."""

    __tablename__ = "lattine_billings"

    STATUS_OPEN = "aberto"
    STATUS_CLOSED = "fechado"
    STATUS_LABELS = {STATUS_OPEN: "Em conferência", STATUS_CLOSED: "Fechado"}

    id = db.Column(db.Integer, primary_key=True)
    competencia = db.Column(db.String(7), unique=True, nullable=False)  # AAAA-MM
    snapshot_id = db.Column(db.Integer, db.ForeignKey("m365_snapshots.id"), nullable=True)
    file_name = db.Column(db.String(255), nullable=True)
    imported_at = db.Column(db.DateTime, nullable=True)
    imported_by = db.Column(db.String(80), nullable=True)
    nf_numero = db.Column(db.String(30), nullable=True)
    nf_valor = db.Column(db.Numeric(12, 2), nullable=True)
    nf_vencimento = db.Column(db.Date, nullable=True)
    status = db.Column(db.String(10), nullable=False, default=STATUS_OPEN)
    closed_at = db.Column(db.DateTime, nullable=True)
    closed_by = db.Column(db.String(80), nullable=True)
    updated_at = db.Column(db.DateTime, nullable=True)
    updated_by = db.Column(db.String(80), nullable=True)
    # Regras do armazenamento gravadas ao fechar (faturamento.storage_rules). Fechado sem elas: fechou
    # antes da diluição do que a sede absorve e dos sites fixos, e continua na regra antiga.
    storage_rules_json = db.Column(db.Text, nullable=True)

    snapshot = db.relationship("M365Snapshot")
    items = db.relationship("LattineBillingItem", order_by="LattineBillingItem.linha",
                            cascade="all, delete-orphan", back_populates="billing")
    merges = db.relationship("LattineCostMerge", order_by="LattineCostMerge.origem", cascade="all, delete-orphan")

    @property
    def status_label(self) -> str:
        return self.STATUS_LABELS.get(self.status, self.status)

    @property
    def is_closed(self) -> bool:
        return self.status == self.STATUS_CLOSED


class LattineCostMerge(db.Model):
    """Aglomeração de custos de uma competência: a filial destino absorve o custo da filial origem."""

    __tablename__ = "lattine_cost_merges"
    __table_args__ = (db.UniqueConstraint("billing_id", "origem"),)

    id = db.Column(db.Integer, primary_key=True)
    billing_id = db.Column(db.Integer, db.ForeignKey("lattine_billings.id"), nullable=False, index=True)
    origem = db.Column(db.String(10), nullable=False)  # M.430
    destino = db.Column(db.String(10), nullable=False)  # M.002
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    created_by = db.Column(db.String(80), nullable=True)


class LattineBillingItem(db.Model):
    """Linha do pedido da Lattine: seção (ANUAL, MENSAL, ADICOES, CONSUMO), licença, quantidade e valor."""

    __tablename__ = "lattine_billing_items"

    SECAO_LABELS = {"ANUAL": "Anual (parcela)", "MENSAL": "Mensal", "ADICOES": "Adições no período",
                    "CONSUMO": "Consumo Azure"}

    id = db.Column(db.Integer, primary_key=True)
    billing_id = db.Column(db.Integer, db.ForeignKey("lattine_billings.id"), nullable=False, index=True)
    linha = db.Column(db.Integer, nullable=False)  # linha na planilha da Lattine
    secao = db.Column(db.String(10), nullable=False)
    nome = db.Column(db.String(200), nullable=False)
    contrato = db.Column(db.String(60), nullable=True)
    quantidade = db.Column(db.Numeric(12, 2), nullable=True)
    preco = db.Column(db.Numeric(14, 4), nullable=True)
    valor = db.Column(db.Numeric(12, 2), nullable=False, default=0)

    billing = db.relationship("LattineBilling", back_populates="items")


# ---------------------------------------------------------------------------------------
# Telefonia > Faturamento (rateio da conta das operadoras entre obras/filiais e sede)
# Regras em atlas/telefonia.py; tela em blueprints/telefonia.py.
# ---------------------------------------------------------------------------------------


class TelecomConfig(db.Model):
    """Regras gerais do rateio de telefonia (linha única, id=1), editáveis na tela do módulo."""

    __tablename__ = "telecom_config"

    id = db.Column(db.Integer, primary_key=True)
    # Centros de custo somados à sede no rateio (como "Sede - TI" da planilha: M.002 + M.017...).
    sede_group = db.Column(db.String(255), nullable=False, default="M.017, M.018, M.019")
    # Centros de custo que não recebem a parte dos custos gerais (aparelhos, multas, ajuste).
    no_general_share = db.Column(db.String(255), nullable=False, default="M.002, M.902")
    updated_at = db.Column(db.DateTime, nullable=True)
    updated_by = db.Column(db.String(80), nullable=True)


class TelecomReportException(db.Model):
    """Linhas fora da lista "Linhas de colaboradores demitidos" do relatório de inconformidades
    (Configurações > Notificações > Telefonia): ex.: linha que a sede mantém com o desligado de propósito."""

    __tablename__ = "telecom_report_exceptions"

    id = db.Column(db.Integer, primary_key=True)
    line = db.Column(db.String(20), unique=True, nullable=False)  # só dígitos, DDD + número
    note = db.Column(db.String(255), nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    created_by = db.Column(db.String(80), nullable=True)


class TelecomBilling(db.Model):
    """Faturamento de uma conta de operadora numa competência: lançamentos importados da
    operadora, situação das linhas no Protheus no período do rateio e os valores unitários."""

    __tablename__ = "telecom_billings"
    __table_args__ = (db.UniqueConstraint("operator", "account", "competencia", name="uq_telecom_billing"),)

    OPERATORS = {"vivo": "Vivo", "claro": "Claro"}
    STATUS_OPEN = "aberto"
    STATUS_CLOSED = "fechado"
    STATUS_LABELS = {STATUS_OPEN: "Em conferência", STATUS_CLOSED: "Fechado"}

    id = db.Column(db.Integer, primary_key=True)
    operator = db.Column(db.String(10), nullable=False)
    account = db.Column(db.String(30), nullable=False, default="")  # número da conta na operadora
    competencia = db.Column(db.String(7), nullable=False)  # AAAA-MM (mês de referência da fatura)
    invoice_start = db.Column(db.Date, nullable=True)  # período da fatura
    invoice_end = db.Column(db.Date, nullable=True)
    period_start = db.Column(db.Date, nullable=True)  # período do rateio (escolhido pelo analista)
    period_end = db.Column(db.Date, nullable=True)
    invoice_total = db.Column(db.Numeric(12, 2), nullable=True)  # total a pagar da fatura (conferência)
    due_date = db.Column(db.Date, nullable=True)
    adjustment = db.Column(db.Numeric(12, 2), nullable=False, default=0)  # ajuste manual (custo geral)
    file_name = db.Column(db.String(255), nullable=True)
    imported_at = db.Column(db.DateTime, nullable=True)
    imported_by = db.Column(db.String(80), nullable=True)
    protheus_source = db.Column(db.String(255), nullable=True)  # "view" ou nome do arquivo
    protheus_loaded_at = db.Column(db.DateTime, nullable=True)
    protheus_loaded_by = db.Column(db.String(80), nullable=True)
    status = db.Column(db.String(10), nullable=False, default=STATUS_OPEN)
    closed_at = db.Column(db.DateTime, nullable=True)
    closed_by = db.Column(db.String(80), nullable=True)
    updated_at = db.Column(db.DateTime, nullable=True)
    updated_by = db.Column(db.String(80), nullable=True)

    @property
    def operator_label(self) -> str:
        return self.OPERATORS.get(self.operator, self.operator)

    @property
    def status_label(self) -> str:
        return self.STATUS_LABELS.get(self.status, self.status)

    @property
    def is_closed(self) -> bool:
        return self.status == self.STATUS_CLOSED


class TelecomCharge(db.Model):
    """Lançamentos da operadora somados por linha × tipo × descrição (o CSV da Vivo tem um
    lançamento por ligação/sessão de dados; guardar a soma basta para o rateio)."""

    __tablename__ = "telecom_charges"

    id = db.Column(db.Integer, primary_key=True)
    billing_id = db.Column(db.Integer, db.ForeignKey("telecom_billings.id"), nullable=False, index=True)
    line = db.Column(db.String(20), nullable=False, index=True)
    kind = db.Column(db.String(10), nullable=False)  # tipo da operadora (ASS, VC1, DDS...)
    description = db.Column(db.String(255), nullable=False, default="")
    count = db.Column(db.Integer, nullable=False, default=0)  # lançamentos somados
    seconds = db.Column(db.Integer, nullable=False, default=0)  # duração das ligações
    quantity = db.Column(db.Float, nullable=False, default=0)  # dados (KB) e afins
    value = db.Column(db.Numeric(12, 2), nullable=False, default=0)


class TelecomAssignment(db.Model):
    """Registro da view de movimentação de linhas do Protheus (só a operadora do faturamento),
    lido para o período do rateio."""

    __tablename__ = "telecom_assignments"

    id = db.Column(db.Integer, primary_key=True)
    billing_id = db.Column(db.Integer, db.ForeignKey("telecom_billings.id"), nullable=False, index=True)
    line = db.Column(db.String(20), nullable=False, index=True)
    filial = db.Column(db.String(10), nullable=True)
    matricula = db.Column(db.String(20), nullable=True)
    nome = db.Column(db.String(120), nullable=True)
    start = db.Column(db.Date, nullable=True)  # ZZ4_DTINI
    end = db.Column(db.Date, nullable=True)  # ZZ4_DTFIM
    line_status = db.Column(db.String(5), nullable=True)  # ZAC_STATUS
    device = db.Column(db.String(200), nullable=True)  # ZZ4_DESCPT


class TelecomBudget(db.Model):
    """Valor unitário de um centro de custo no faturamento, informado pelo analista: um número (não
    R$) pelo qual o total do centro de custo é dividido ("consumo do valor unitário")."""

    __tablename__ = "telecom_budgets"
    __table_args__ = (db.UniqueConstraint("billing_id", "cost_center", name="uq_telecom_budget"),)

    id = db.Column(db.Integer, primary_key=True)
    billing_id = db.Column(db.Integer, db.ForeignKey("telecom_billings.id"), nullable=False, index=True)
    cost_center = db.Column(db.String(20), nullable=False)
    value = db.Column(db.Numeric(12, 2), nullable=False, default=0)


class BranchContact(db.Model):
    """Quem recebe os alertas de cada filial/obra: cadastro único, usado por todos os e-mails
    enviados às obras (Configurações > Geral > Contatos das Filiais; notifications.branch_recipients)."""

    __tablename__ = "branch_contacts"

    id = db.Column(db.Integer, primary_key=True)
    filial = db.Column(db.String(120), unique=True, nullable=False)  # como no ATLAS (M.902)
    recipients = db.Column(db.Text, nullable=True)  # endereços separados por "; "
    # Obra dentro de uma filial do Protheus: colaboradores da filial `parent_filial` com centro de
    # custo começando em `cc_prefix` pertencem a esta obra (notifications.branch_for).
    parent_filial = db.Column(db.String(120), nullable=True)
    cc_prefix = db.Column(db.String(20), nullable=True)
    updated_at = db.Column(db.DateTime, nullable=True)
    updated_by = db.Column(db.String(80), nullable=True)


class NewHireNotificationConfig(db.Model):
    """Aviso de novos colaboradores às TIs de obra (atlas/colaboradores.py). Linha única (id=1);
    a periodicidade é a da fonte "colaboradores" (`SourceSchedule`)."""

    __tablename__ = "new_hire_notification_config"

    id = db.Column(db.Integer, primary_key=True)
    account_id = db.Column(db.Integer, db.ForeignKey("email_accounts.id"), nullable=True)
    updated_at = db.Column(db.DateTime, nullable=True)
    updated_by = db.Column(db.String(80), nullable=True)

    account = db.relationship("EmailAccount")


class EmployeeAdmission(db.Model):
    """Colaboradores já vistos na view do Protheus, para saber quem é novo e quem já foi avisado.
    Só os campos do e-mail (sem CPF). `baseline` = já existia ou não conta como admissão nova."""

    __tablename__ = "employee_admissions"
    __table_args__ = (db.UniqueConstraint("empresa", "filial", "matricula", name="uq_employee_admissions_key"),)

    id = db.Column(db.Integer, primary_key=True)
    empresa = db.Column(db.String(10), nullable=False, default="")
    filial = db.Column(db.String(120), nullable=False, index=True)
    matricula = db.Column(db.String(20), nullable=False)
    nome = db.Column(db.String(120), nullable=True)
    cargo = db.Column(db.String(120), nullable=True)
    setor = db.Column(db.String(120), nullable=True)
    centro_custo = db.Column(db.String(30), nullable=True)  # define a obra dentro da filial
    admitted_on = db.Column(db.Date, nullable=True, index=True)
    first_seen_at = db.Column(db.DateTime, nullable=False)
    notified_at = db.Column(db.DateTime, nullable=True, index=True)
    baseline = db.Column(db.Boolean, nullable=False, default=False)

    @property
    def admissao(self):
        return self.admitted_on


class ReturnRequest(db.Model):
    """Solicitação de devolução (Dispositivos > Solicitar Devolução): a obra devolve itens
    locados da EMC para a sede, que depois os devolve à EMC. Regras em atlas/devolucoes.py.

    O status é de cada dispositivo (ReturnRequestItem): devoluções parciais são comuns, com
    alguns itens andando e outros esquecidos. `status` aqui é só um resumo interno (o do item
    menos adiantado), usado para saber se ainda há item a conferir; cada mudança de item fica
    em ReturnRequestEvent, com a data."""

    __tablename__ = "return_requests"

    STATUS_ENTREGUE = "entregue_logistica"
    STATUS_NF_SEDE = "nf_sede"
    STATUS_NF_EMC = "nf_emc"
    STATUS_CONCLUIDA = "concluida"
    # Em ordem: cada item só avança (nunca volta).
    STATUS_ORDER = (STATUS_ENTREGUE, STATUS_NF_SEDE, STATUS_NF_EMC, STATUS_CONCLUIDA)
    STATUS_LABELS = {
        STATUS_ENTREGUE: "Entregue na logística - Obra",
        STATUS_NF_SEDE: "Nota Emitida para Sede",
        STATUS_NF_EMC: "Nota Devolução EMC Emitida",
        STATUS_CONCLUIDA: "Devolução Concluída",
    }
    STATUS_COLORS = {
        STATUS_ENTREGUE: "secondary",
        STATUS_NF_SEDE: "info",
        STATUS_NF_EMC: "warning",
        STATUS_CONCLUIDA: "success",
    }

    id = db.Column(db.Integer, primary_key=True)
    filial = db.Column(db.String(120), nullable=False, index=True)  # ex.: "M.450"
    filial_codigo = db.Column(db.String(10), nullable=False)  # ex.: "0450" (ORIGEM/DESTINO da view)
    requested_by = db.Column(db.String(80), nullable=False)  # login
    requested_by_name = db.Column(db.String(200), nullable=True)
    requested_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)  # UTC
    observacao = db.Column(db.Text, nullable=True)
    status = db.Column(db.String(30), nullable=False, default=STATUS_ENTREGUE, index=True)
    status_changed_at = db.Column(db.DateTime, nullable=True)  # UTC
    checked_at = db.Column(db.DateTime, nullable=True)  # última conferência de status (UTC)
    # Exclusão (só administradores): a solicitação some das telas e da conferência de status e
    # libera os itens para outra devolução, mas o registro fica no banco (quem e quando).
    deleted_at = db.Column(db.DateTime, nullable=True, index=True)  # UTC
    deleted_by = db.Column(db.String(80), nullable=True)

    items = db.relationship("ReturnRequestItem", cascade="all, delete-orphan", order_by="ReturnRequestItem.id",
                            back_populates="request")
    events = db.relationship("ReturnRequestEvent", cascade="all, delete-orphan",
                             order_by="ReturnRequestEvent.at", back_populates="request")

    @property
    def status_label(self) -> str:
        return self.STATUS_LABELS.get(self.status, self.status)

    @property
    def status_color(self) -> str:
        return self.STATUS_COLORS.get(self.status, "secondary")

    @property
    def numero(self) -> str:
        return f"DEV-{self.id:05d}"

    @property
    def status_counts(self) -> list[tuple[str, int]]:
        """(status, quantidade de itens) só dos status presentes, na ordem do fluxo."""
        counts = [(s, sum(1 for i in self.items if i.status == s)) for s in self.STATUS_ORDER]
        return [(s, n) for s, n in counts if n]


class ReturnRequestItem(db.Model):
    """Item (patrimônio da EMC) de uma solicitação de devolução, com o andamento próprio: o
    status da devolução é por dispositivo; a solicitação de origem fica em `request`."""

    __tablename__ = "return_request_items"

    id = db.Column(db.Integer, primary_key=True)
    request_id = db.Column(db.Integer, db.ForeignKey("return_requests.id"), nullable=False, index=True)
    patrimonio = db.Column(db.String(50), nullable=False, index=True)  # imobilizado da EMC
    numero_serie = db.Column(db.String(100), nullable=True)  # serie completa da EMC
    serial_key = db.Column(db.String(8), nullable=True, index=True)
    device_name = db.Column(db.String(255), nullable=True)  # nome no Absolute na data da solicitação
    modelo = db.Column(db.String(255), nullable=True)
    numero_contrato = db.Column(db.String(50), nullable=True)
    observacao = db.Column(db.String(500), nullable=True)
    status = db.Column(db.String(30), nullable=False, default=ReturnRequest.STATUS_ENTREGUE)
    # Nota de transferência obra -> sede (ORIGEM = obra, DESTINO = 0001).
    nf_sede_numero = db.Column(db.String(30), nullable=True)
    nf_sede_data = db.Column(db.Date, nullable=True)
    # Nota de devolução sede -> EMC (ORIGEM = 0001, A2_NOME = EMC TECNOLOGIA LTDA).
    nf_emc_numero = db.Column(db.String(30), nullable=True)
    nf_emc_data = db.Column(db.Date, nullable=True)
    # Patrimônio deixou de constar nos itens de contrato da API da EMC.
    concluded_at = db.Column(db.DateTime, nullable=True)  # UTC
    status_changed_at = db.Column(db.DateTime, nullable=True)  # UTC; última mudança de status do item

    request = db.relationship("ReturnRequest", back_populates="items")

    def stage_starts(self) -> dict:
        """Dia (Brasília) em que o item chegou a cada etapa; etapa pulada ou futura fica de fora.
        Notas usam a data da nota (C6_DATFAT); as demais, a data registrada no ATLAS."""
        from atlas.timezone import to_brasilia

        req = self.request
        events = {}
        for e in (req.events if req else []):
            if e.item_id is not None and e.item_id == self.id:
                events.setdefault(e.status, e.at)

        def day(value):
            return to_brasilia(value).date() if isinstance(value, datetime) else value

        starts = {
            ReturnRequest.STATUS_ENTREGUE: day(req.requested_at) if req else None,
            ReturnRequest.STATUS_NF_SEDE: self.nf_sede_data or day(events.get(ReturnRequest.STATUS_NF_SEDE)),
            ReturnRequest.STATUS_NF_EMC: self.nf_emc_data or day(events.get(ReturnRequest.STATUS_NF_EMC)),
            ReturnRequest.STATUS_CONCLUIDA: day(self.concluded_at or events.get(ReturnRequest.STATUS_CONCLUIDA)),
        }
        rank = ReturnRequest.STATUS_ORDER.index(self.status)
        return {s: d for s, d in starts.items() if d and ReturnRequest.STATUS_ORDER.index(s) <= rank}

    def stage_days(self, today=None) -> dict:
        """Dias que o item ficou em cada etapa (contador da tela Solicitar Devolução):
        do dia em que chegou à etapa até o dia em que chegou à seguinte; a etapa atual conta
        até hoje. "Devolução Concluída" é o fim (sem contador). Etapa pulada: None.
        `total` = da solicitação até a conclusão (ou hoje, se ainda em andamento)."""
        from atlas.timezone import today_brasilia

        today = today or today_brasilia()
        starts = self.stage_starts()
        order = [s for s in ReturnRequest.STATUS_ORDER if s in starts]
        result = {s: None for s in ReturnRequest.STATUS_ORDER if s != ReturnRequest.STATUS_CONCLUIDA}
        for idx, status in enumerate(order):
            if status == ReturnRequest.STATUS_CONCLUIDA:
                continue
            end = starts[order[idx + 1]] if idx + 1 < len(order) else today
            result[status] = max((end - starts[status]).days, 0)
        first = starts.get(ReturnRequest.STATUS_ENTREGUE)
        end = starts.get(ReturnRequest.STATUS_CONCLUIDA) or today
        result["total"] = max((end - first).days, 0) if first else None
        return result

    @property
    def status_since(self):
        """Desde quando o item está no status atual (itens antigos, sem a coluna: pelo histórico)."""
        if self.status_changed_at:
            return self.status_changed_at
        req = self.request
        if req is None:
            return None
        times = [e.at for e in req.events if e.item_id == self.id and e.status == self.status]
        return max(times) if times else req.requested_at

    @property
    def status_label(self) -> str:
        return ReturnRequest.STATUS_LABELS.get(self.status, self.status)

    @property
    def status_color(self) -> str:
        return ReturnRequest.STATUS_COLORS.get(self.status, "secondary")


class ReturnRequestEvent(db.Model):
    """Histórico de status de uma solicitação de devolução (e de cada item)."""

    __tablename__ = "return_request_events"

    id = db.Column(db.Integer, primary_key=True)
    request_id = db.Column(db.Integer, db.ForeignKey("return_requests.id"), nullable=False, index=True)
    item_id = db.Column(db.Integer, nullable=True)  # None = mudança da solicitação inteira
    status = db.Column(db.String(30), nullable=False)
    at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)  # UTC
    performed_by = db.Column(db.String(120), nullable=True)
    note = db.Column(db.String(500), nullable=True)

    request = db.relationship("ReturnRequest", back_populates="events")

    @property
    def status_label(self) -> str:
        return ReturnRequest.STATUS_LABELS.get(self.status, self.status)


class ReturnItemWatch(db.Model):
    """Sininho da tela Solicitar Devolução: quem ligou recebe e-mail a cada mudança de status do
    dispositivo (atlas/devolucoes.py::notify_watchers), seja ou não quem pediu a devolução."""

    __tablename__ = "return_item_watches"
    __table_args__ = (db.UniqueConstraint("item_id", "user_id", name="uq_return_item_watch"),)

    id = db.Column(db.Integer, primary_key=True)
    item_id = db.Column(db.Integer, db.ForeignKey("return_request_items.id"), nullable=False, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)

    user = db.relationship("User")
    item = db.relationship("ReturnRequestItem")


class ReturnNotificationConfig(db.Model):
    """Conta que envia os avisos do sininho das devoluções (Configurações > Notificações > Avisos).
    Linha única (id=1)."""

    __tablename__ = "return_notification_config"

    id = db.Column(db.Integer, primary_key=True)
    account_id = db.Column(db.Integer, db.ForeignKey("email_accounts.id"), nullable=True)
    updated_at = db.Column(db.DateTime, nullable=True)
    updated_by = db.Column(db.String(80), nullable=True)

    account = db.relationship("EmailAccount")


class RentalSlotWatch(db.Model):
    """Sininho da tela Solicitar Locação: quem ligou recebe e-mail (e aviso no sininho do topo) a
    cada mudança de status da vaga (atlas/locacoes.py::notify_watchers). O solicitante já começa
    com o sininho ligado nas vagas que pediu."""

    __tablename__ = "rental_slot_watches"
    __table_args__ = (db.UniqueConstraint("slot_id", "user_id", name="uq_rental_slot_watch"),)

    id = db.Column(db.Integer, primary_key=True)
    slot_id = db.Column(db.Integer, db.ForeignKey("rental_slots.id"), nullable=False, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)

    user = db.relationship("User")
    slot = db.relationship("RentalSlot")


class UserNotification(db.Model):
    """Sininho do topo (atlas/avisos.py): uma linha por usuário do ATLAS para cada e-mail que o
    ATLAS mandou a ele (para ou cópia), gravada em notifications._send_logged — e também quando o
    e-mail não saiu (falha ou modo de teste). Código de verificação do login não entra."""

    __tablename__ = "user_notifications"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, index=True)  # UTC
    kind = db.Column(db.String(30), nullable=False)  # EmailLog.KIND_*
    title = db.Column(db.String(500), nullable=False)  # assunto do e-mail
    summary = db.Column(db.String(500), nullable=True)  # começo do texto do e-mail
    html = db.Column(db.Text, nullable=True)  # corpo do e-mail (aberto num iframe isolado)
    link = db.Column(db.String(500), nullable=True)  # caminho dentro do ATLAS ("/locacao/?abrir=3")
    email_status = db.Column(db.String(10), nullable=True)  # "ok" | "erro" | "teste"
    read_at = db.Column(db.DateTime, nullable=True, index=True)

    user = db.relationship("User")

    @property
    def kind_label(self) -> str:
        return EmailLog.KIND_LABELS.get(self.kind, self.kind)


class MfaConfig(db.Model):
    """Verificação em duas etapas no login (Configurações > Contas de E-mail). Linha única (id=1).

    Ligada, quem entra com usuário e senha recebe um código por e-mail no endereço do cadastro;
    o navegador fica confiável por `validity_days` (regras em atlas/mfa.py)."""

    __tablename__ = "mfa_config"

    id = db.Column(db.Integer, primary_key=True)
    enabled = db.Column(db.Boolean, nullable=False, default=False)
    account_id = db.Column(db.Integer, db.ForeignKey("email_accounts.id"), nullable=True)
    validity_days = db.Column(db.Integer, nullable=False, default=90)
    updated_at = db.Column(db.DateTime, nullable=True)
    updated_by = db.Column(db.String(80), nullable=True)

    account = db.relationship("EmailAccount")


class MfaCode(db.Model):
    """Código de verificação enviado por e-mail (um pendente por usuário; só o HMAC fica gravado)."""

    __tablename__ = "mfa_codes"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    code_hash = db.Column(db.String(64), nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    expires_at = db.Column(db.DateTime, nullable=False)
    attempts = db.Column(db.Integer, nullable=False, default=0)


class MfaTrustedDevice(db.Model):
    """Navegador que passou pela verificação: dispensa o código até vencer a validade
    (MfaConfig.validity_days contados de `verified_at`). O cookie guarda o token; aqui fica o hash."""

    __tablename__ = "mfa_trusted_devices"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    token_hash = db.Column(db.String(64), unique=True, nullable=False)
    verified_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    last_used_at = db.Column(db.DateTime, nullable=True)
    ip = db.Column(db.String(45), nullable=True)
    user_agent = db.Column(db.String(255), nullable=True)


class MicrosoftLoginConfig(db.Model):
    """Login com conta Microsoft da organização (Configurações > Login Microsoft). Linha única (id=1).

    Usa o aplicativo de Configurações > SharePoint ou um próprio. `enabled` = login só com conta
    Microsoft: o formulário de usuário e senha deixa de valer (regras em atlas/entra_login.py)."""

    __tablename__ = "microsoft_login_config"

    id = db.Column(db.Integer, primary_key=True)
    enabled = db.Column(db.Boolean, nullable=False, default=False)
    use_sharepoint_app = db.Column(db.Boolean, nullable=False, default=True)
    tenant_id = db.Column(db.String(64), nullable=True)
    client_id = db.Column(db.String(64), nullable=True)
    client_secret_encrypted = db.Column(db.Text, nullable=True)
    # Conta que avisa os administradores de pedidos de acesso novos (e o usuário da aprovação).
    notify_account_id = db.Column(db.Integer, db.ForeignKey("email_accounts.id"), nullable=True)
    updated_at = db.Column(db.DateTime, nullable=True)
    updated_by = db.Column(db.String(80), nullable=True)

    notify_account = db.relationship("EmailAccount")


class DataMigration(db.Model):
    """Ajustes de dados que rodam uma única vez (atlas/db_migrations.py::_run_once)."""

    __tablename__ = "data_migrations"

    name = db.Column(db.String(80), primary_key=True)
    applied_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)


# --- Novidades (patch notes) — atlas/patch_notes.py ---------------------------------------


class PatchNoteConfig(ScheduleMixin, db.Model):
    """Configurações > Patch notes (linha única, id=1; só administradores).

    Provedor de IA e chave (cifrada), público, telas consideradas, palavras-chave, estilo,
    agenda do rascunho automático (ScheduleMixin, conferida pela tarefa "ATLAS - E-mails") e
    webhook do Power Automate (cifrado)."""

    __tablename__ = "patch_note_config"

    PROVIDER_GEMINI = "gemini"
    PROVIDER_LABELS = {PROVIDER_GEMINI: "Google Gemini"}
    # Estrutura pronta para outros provedores (ex.: "claude"), ainda sem implementação.
    PROVIDERS_PLANNED = {"claude": "Anthropic Claude (em breve)"}

    id = db.Column(db.Integer, primary_key=True)
    provider = db.Column(db.String(20), nullable=False, default=PROVIDER_GEMINI)
    model = db.Column(db.String(120), nullable=False, default="gemini-2.5-flash")
    api_key_encrypted = db.Column(db.Text, nullable=True)
    last_test_at = db.Column(db.DateTime, nullable=True)
    last_test_ok = db.Column(db.Boolean, nullable=True)
    last_test_message = db.Column(db.Text, nullable=True)
    audience_obra = db.Column(db.Boolean, nullable=False, default=True)
    audience_sede = db.Column(db.Boolean, nullable=False, default=False)  # preparado, desligado
    # JSON: telas (blueprint) excluídas e mapa prefixo de arquivo -> tela (blueprint).
    excluded_screens = db.Column(db.Text, nullable=False, default="[]")
    file_prefixes = db.Column(db.Text, nullable=False, default="{}")
    include_keywords = db.Column(db.Text, nullable=False, default="")  # uma por linha
    ignore_keywords = db.Column(db.Text, nullable=False,
                                default="refatoração\nrefatoracao\nteste\ntestes\nlog\nlogs\nREADME\nCONTEXTO_PROJETO")
    style_instructions = db.Column(db.Text, nullable=True)
    schedule_enabled = db.Column(db.Boolean, nullable=False, default=False)
    period_days = db.Column(db.Integer, nullable=False, default=7)
    notify_account_id = db.Column(db.Integer, db.ForeignKey("email_accounts.id"), nullable=True)
    webhook_url_encrypted = db.Column(db.Text, nullable=True)
    last_webhook_test_at = db.Column(db.DateTime, nullable=True)
    last_webhook_test_ok = db.Column(db.Boolean, nullable=True)
    last_webhook_test_message = db.Column(db.Text, nullable=True)
    last_auto_status = db.Column(db.String(20), nullable=True)
    last_auto_message = db.Column(db.Text, nullable=True)
    updated_at = db.Column(db.DateTime, nullable=True)
    updated_by = db.Column(db.String(80), nullable=True)

    @property
    def audiences(self) -> list[str]:
        return [p for p, on in (("obra", self.audience_obra), ("sede", self.audience_sede)) if on]


class PatchNoteImplementation(db.Model):
    """Commit implantado no servidor, importado do CHANGELOG_PACOTE.json do pacote
    (installer/build_package.ps1). Idempotente pelo hash; implantado em = data da importação.
    Nada daqui vai inteiro para a IA: só o que passa pelo filtro de envio (patch_notes.py)."""

    __tablename__ = "patch_note_implementations"

    hash = db.Column(db.String(40), primary_key=True)
    committed_at = db.Column(db.DateTime, nullable=True)
    author = db.Column(db.String(200), nullable=True)
    subject = db.Column(db.String(500), nullable=False, default="")
    body = db.Column(db.Text, nullable=True)
    files = db.Column(db.Text, nullable=False, default="[]")  # JSON: caminhos alterados
    docs_diff = db.Column(db.Text, nullable=True)  # diff resumido de README/CONTEXTO (fica só aqui)
    package_version = db.Column(db.String(60), nullable=True)
    deployed_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, index=True)


class PatchNoteEdition(db.Model):
    """Uma edição das Novidades: rascunho -> publicado (imutável) -> despublicado."""

    __tablename__ = "patch_note_editions"

    STATUS_DRAFT = "rascunho"
    STATUS_PUBLISHED = "publicado"
    STATUS_UNPUBLISHED = "despublicado"
    STATUS_LABELS = {STATUS_DRAFT: "Rascunho", STATUS_PUBLISHED: "Publicado", STATUS_UNPUBLISHED: "Despublicado"}
    ORIGIN_AI = "ia"
    ORIGIN_FALLBACK = "modelo"
    ORIGIN_LABELS = {ORIGIN_AI: "Gerado pela IA", ORIGIN_FALLBACK: "Modelo fixo (sem IA)"}

    id = db.Column(db.Integer, primary_key=True)
    status = db.Column(db.String(15), nullable=False, default=STATUS_DRAFT, index=True)
    audience = db.Column(db.String(10), nullable=False, default="obra")  # User.PERFIL_*
    period_start = db.Column(db.Date, nullable=False)
    period_end = db.Column(db.Date, nullable=False)
    title = db.Column(db.String(200), nullable=False, default="")
    intro = db.Column(db.Text, nullable=False, default="")
    origin = db.Column(db.String(10), nullable=False, default=ORIGIN_AI)
    warning = db.Column(db.Text, nullable=True)  # aviso ao editor no topo do rascunho (ex.: fallback)
    sent_payload = db.Column(db.Text, nullable=True)  # conteúdo exato enviado à IA
    implementation_hashes = db.Column(db.Text, nullable=False, default="[]")  # JSON
    edited = db.Column(db.Boolean, nullable=False, default=False)  # editado à mão depois de gerado
    generated_at = db.Column(db.DateTime, nullable=True)
    generated_by = db.Column(db.String(80), nullable=True)
    updated_at = db.Column(db.DateTime, nullable=True)
    updated_by = db.Column(db.String(80), nullable=True)
    published_at = db.Column(db.DateTime, nullable=True, index=True)
    published_by = db.Column(db.String(80), nullable=True)
    unpublished_at = db.Column(db.DateTime, nullable=True)
    unpublished_by = db.Column(db.String(80), nullable=True)
    notice_status = db.Column(db.String(10), nullable=True)  # "ok" | "erro" | "bloqueado"
    notice_message = db.Column(db.Text, nullable=True)
    notice_sent_at = db.Column(db.DateTime, nullable=True)
    notice_recipients = db.Column(db.Integer, nullable=True)

    items = db.relationship("PatchNoteItem", cascade="all, delete-orphan", order_by="PatchNoteItem.position",
                            back_populates="edition")

    @property
    def status_label(self) -> str:
        return self.STATUS_LABELS.get(self.status, self.status)

    @property
    def is_draft(self) -> bool:
        return self.status == self.STATUS_DRAFT

    @property
    def is_published(self) -> bool:
        return self.status == self.STATUS_PUBLISHED

    @property
    def enabled_items(self) -> list:
        return [i for i in self.items if i.enabled]


class PatchNoteItem(db.Model):
    __tablename__ = "patch_note_items"

    id = db.Column(db.Integer, primary_key=True)
    edition_id = db.Column(db.Integer, db.ForeignKey("patch_note_editions.id"), nullable=False, index=True)
    position = db.Column(db.Integer, nullable=False, default=0)
    enabled = db.Column(db.Boolean, nullable=False, default=True)
    title = db.Column(db.String(200), nullable=False, default="")
    body = db.Column(db.Text, nullable=False, default="")  # markdown
    screen = db.Column(db.String(120), nullable=True)  # nome amigável da tela
    image_hint = db.Column(db.Text, nullable=True)  # "[Imagem sugerida: ...]" (só no editor)

    edition = db.relationship("PatchNoteEdition", back_populates="items")
    images = db.relationship("PatchNoteImage", cascade="all, delete-orphan", order_by="PatchNoteImage.id")


class PatchNoteImage(db.Model):
    """Imagem colada/enviada num item; arquivo em instance/patch_notes/ (entra no backup)."""

    __tablename__ = "patch_note_images"

    id = db.Column(db.Integer, primary_key=True)
    item_id = db.Column(db.Integer, db.ForeignKey("patch_note_items.id"), nullable=False, index=True)
    filename = db.Column(db.String(255), nullable=False)
    original_name = db.Column(db.String(255), nullable=True)
    content_type = db.Column(db.String(100), nullable=False, default="image/png")
    uploaded_by = db.Column(db.String(80), nullable=True)
    uploaded_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)


class PatchNoteRead(db.Model):
    """Quem abriu e quem leu cada edição (visível só para Editores e Administradores).

    Aberta = a edição apareceu na tela Novidades do usuário. Lida = a edição ficou visível na
    tela por alguns segundos (script de templates/novidades.html)."""

    __tablename__ = "patch_note_reads"
    __table_args__ = (db.UniqueConstraint("edition_id", "user_id", name="uq_patch_note_reads_edition_user"),)

    id = db.Column(db.Integer, primary_key=True)
    edition_id = db.Column(db.Integer, db.ForeignKey("patch_note_editions.id"), nullable=False, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    first_opened_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    last_opened_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    open_count = db.Column(db.Integer, nullable=False, default=1)
    read_at = db.Column(db.DateTime, nullable=True)

    user = db.relationship("User")


class PatchNoteLog(db.Model):
    """Registro das Novidades (Registro > Novidades): gerado, editado, publicado, aviso etc."""

    __tablename__ = "patch_note_log"

    ACTION_LABELS = {
        "importacao": "Implementações importadas",
        "gerado": "Rascunho gerado",
        "gerado_auto": "Rascunho gerado (agenda)",
        "falha_ia": "IA indisponível (modelo fixo)",
        "editado": "Rascunho editado",
        "imagem": "Imagem adicionada",
        "imagem_removida": "Imagem removida",
        "emojis_removidos": "Emojis removidos",
        "publicado": "Publicado",
        "despublicado": "Despublicado",
        "aviso_ok": "Aviso no Teams enviado",
        "aviso_erro": "Aviso no Teams falhou",
        "aviso_bloqueado": "Aviso bloqueado (modo de teste)",
        "configuracao": "Configuração alterada",
        "excluido": "Rascunho excluído",
    }

    id = db.Column(db.Integer, primary_key=True)
    edition_id = db.Column(db.Integer, nullable=True, index=True)
    action = db.Column(db.String(30), nullable=False)
    status = db.Column(db.String(10), nullable=False, default="ok")  # "ok" | "erro"
    detail = db.Column(db.Text, nullable=True)
    performed_by = db.Column(db.String(80), nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, index=True)


# ---------------------------------------------------------------------------------------
# Dispositivos > Solicitar Locação (equipamentos locados da EMC) — regras em atlas/locacoes.py
# ---------------------------------------------------------------------------------------


class RentalRequest(db.Model):
    """Solicitação de locação de equipamentos à EMC (número LOC-000123).

    Obra abre -> sede aprova (ou rejeita com justificativa; a obra corrige e reenvia) -> o ATLAS
    manda o e-mail à EMC. Solicitação aberta pela sede vai direto à EMC. Depois, as remessas da
    EMC (NF-e "Remessa de Locação", atlas/nfs_emc.py, ou a API) preenchem as vagas pelo saldo
    por tipo. O andamento de cada equipamento fica na vaga (RentalSlot)."""

    __tablename__ = "rental_requests"

    STATUS_AGUARDANDO = "aguardando_aprovacao"
    STATUS_REJEITADA = "rejeitada"
    STATUS_REENVIADA = "reenviada"  # corrigida pela obra, aguardando nova aprovação
    STATUS_APROVADA = "aprovada"  # aprovada, e-mail para a EMC ainda não enviado (falha/configuração)
    STATUS_ENVIADA = "enviada_emc"
    STATUS_PARCIAL = "parcial"
    STATUS_EM_ENTREGA = "em_entrega"  # a EMC entregou tudo (sem saldo), mas há vaga que não chegou à obra
    STATUS_ATENDIDA = "atendida"  # todas as vagas concluídas (recebidas na obra)
    STATUS_ENCERRADA = "encerrada"  # saldo restante encerrado pela sede e o resto concluído
    STATUS_ORDER = (STATUS_AGUARDANDO, STATUS_REJEITADA, STATUS_REENVIADA, STATUS_APROVADA, STATUS_ENVIADA,
                    STATUS_PARCIAL, STATUS_EM_ENTREGA, STATUS_ATENDIDA, STATUS_ENCERRADA)
    STATUS_LABELS = {
        STATUS_AGUARDANDO: "Aguardando aprovação",
        STATUS_REJEITADA: "Rejeitada",
        STATUS_REENVIADA: "Reenviada",
        STATUS_APROVADA: "Aprovada — envio à EMC pendente",
        STATUS_ENVIADA: "Enviada à EMC",
        STATUS_PARCIAL: "Parcialmente atendida",
        STATUS_EM_ENTREGA: "Em entrega à obra",
        STATUS_ATENDIDA: "Atendida",
        STATUS_ENCERRADA: "Encerrada com saldo",
    }
    STATUS_COLORS = {
        STATUS_AGUARDANDO: "warning",
        STATUS_REJEITADA: "danger",
        STATUS_REENVIADA: "warning",
        STATUS_APROVADA: "secondary",
        STATUS_ENVIADA: "info",
        STATUS_PARCIAL: "primary",
        STATUS_EM_ENTREGA: "primary",
        STATUS_ATENDIDA: "success",
        STATUS_ENCERRADA: "dark",
    }
    AWAITING_APPROVAL = (STATUS_AGUARDANDO, STATUS_REENVIADA)
    OPEN_AT_EMC = (STATUS_ENVIADA, STATUS_PARCIAL)  # com saldo a receber

    id = db.Column(db.Integer, primary_key=True)
    filial = db.Column(db.String(120), nullable=False, index=True)
    numero_contrato = db.Column(db.String(50), nullable=True)  # contrato(s) EMC da filial (de-para)
    requested_by = db.Column(db.String(80), nullable=False)
    requested_by_name = db.Column(db.String(200), nullable=True)
    requested_by_email = db.Column(db.String(255), nullable=True)
    requested_by_perfil = db.Column(db.String(10), nullable=False, default="obra")  # User.PERFIL_*
    requested_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)  # UTC
    observacao = db.Column(db.Text, nullable=True)
    # "De Acordo" do gerente/responsável: arquivo em instance/locacao_de_acordo/ (fora do git).
    de_acordo_file = db.Column(db.String(255), nullable=True)
    de_acordo_name = db.Column(db.String(255), nullable=True)
    de_acordo_type = db.Column(db.String(100), nullable=True)
    status = db.Column(db.String(30), nullable=False, default=STATUS_AGUARDANDO, index=True)
    status_changed_at = db.Column(db.DateTime, nullable=True)
    approved_at = db.Column(db.DateTime, nullable=True)
    approved_by = db.Column(db.String(80), nullable=True)
    rejected_at = db.Column(db.DateTime, nullable=True)
    rejected_by = db.Column(db.String(80), nullable=True)
    rejection_reason = db.Column(db.Text, nullable=True)
    sent_at = db.Column(db.DateTime, nullable=True)  # e-mail para a EMC
    send_error = db.Column(db.Text, nullable=True)
    closed_at = db.Column(db.DateTime, nullable=True)  # saldo encerrado
    closed_by = db.Column(db.String(80), nullable=True)
    closed_reason = db.Column(db.Text, nullable=True)
    deleted_at = db.Column(db.DateTime, nullable=True, index=True)  # exclusão lógica
    deleted_by = db.Column(db.String(80), nullable=True)

    lines = db.relationship("RentalRequestLine", cascade="all, delete-orphan", order_by="RentalRequestLine.id",
                            back_populates="request")
    slots = db.relationship("RentalSlot", cascade="all, delete-orphan", order_by="RentalSlot.position",
                            back_populates="request")
    events = db.relationship("RentalRequestEvent", cascade="all, delete-orphan",
                             order_by="RentalRequestEvent.id", back_populates="request")

    @property
    def numero(self) -> str:
        return f"LOC-{self.id:06d}"

    @property
    def status_label(self) -> str:
        return self.STATUS_LABELS.get(self.status, self.status)

    @property
    def status_color(self) -> str:
        return self.STATUS_COLORS.get(self.status, "secondary")

    @property
    def awaiting_approval(self) -> bool:
        return self.status in self.AWAITING_APPROVAL

    def saldo_by_tipo(self) -> dict[str, int]:
        """Vagas ainda sem patrimônio (e sem saldo encerrado), por tipo."""
        result: dict[str, int] = {}
        for s in self.slots:
            if s.is_open:
                result[s.tipo] = result.get(s.tipo, 0) + 1
        return result

    @property
    def saldo_total(self) -> int:
        return sum(self.saldo_by_tipo().values())


class RentalRequestLine(db.Model):
    """Linha pedida (tipo + quantidade). `origem` = "desktop": monitores gerados pelos desktops."""

    __tablename__ = "rental_request_lines"

    ORIGEM_PEDIDO = "pedido"
    ORIGEM_DESKTOP = "desktop"

    id = db.Column(db.Integer, primary_key=True)
    request_id = db.Column(db.Integer, db.ForeignKey("rental_requests.id"), nullable=False, index=True)
    tipo = db.Column(db.String(20), nullable=False)
    quantidade = db.Column(db.Integer, nullable=False)
    origem = db.Column(db.String(10), nullable=False, default=ORIGEM_PEDIDO)

    request = db.relationship("RentalRequest", back_populates="lines")


class RentalSlot(db.Model):
    """Vaga: uma unidade pedida, para um colaborador (opcional), com o andamento próprio.

    Status só avança (STATUS_ORDER), como os itens da devolução. Todo equipamento passa pela sede:
    "Recebido na sede" vem do comprovante de entrega da EMC e "Enviado à obra" da nota de
    movimentação da sede (0001) para a obra na view do Protheus. O monitor gerado por um desktop
    aponta para ele (`parent_slot_id`) e herda o colaborador. Notebook tem perfil (Padrão,
    Intermediário, Alto Desempenho); acima do Padrão, a justificativa é obrigatória."""

    __tablename__ = "rental_slots"

    STATUS_SOLICITADO = "solicitado"
    STATUS_AGUARDANDO = "aguardando_aprovacao"
    STATUS_ENVIADO_EMC = "enviado_emc"
    STATUS_REMESSA = "remessa_emitida"
    STATUS_RECEBIDO_SEDE = "recebido_sede"
    STATUS_ENVIADO_OBRA = "enviado_obra"
    STATUS_CONCLUIDO = "concluido"
    STATUS_ORDER = (STATUS_SOLICITADO, STATUS_AGUARDANDO, STATUS_ENVIADO_EMC, STATUS_REMESSA,
                    STATUS_RECEBIDO_SEDE, STATUS_ENVIADO_OBRA, STATUS_CONCLUIDO)
    STATUS_LABELS = {
        STATUS_SOLICITADO: "Solicitado",
        STATUS_AGUARDANDO: "Aguardando aprovação",
        STATUS_ENVIADO_EMC: "Enviado à EMC",
        STATUS_REMESSA: "Remessa emitida",
        STATUS_RECEBIDO_SEDE: "Recebido na sede",
        STATUS_ENVIADO_OBRA: "Enviado à obra",
        STATUS_CONCLUIDO: "Concluído",
    }
    STATUS_SHORT = {
        STATUS_SOLICITADO: "1. Solicitado", STATUS_AGUARDANDO: "2. Aprovação", STATUS_ENVIADO_EMC: "3. EMC",
        STATUS_REMESSA: "4. Remessa", STATUS_RECEBIDO_SEDE: "5. Sede", STATUS_ENVIADO_OBRA: "6. Envio obra",
    }
    STATUS_COLORS = {
        STATUS_SOLICITADO: "secondary",
        STATUS_AGUARDANDO: "warning",
        STATUS_ENVIADO_EMC: "info",
        STATUS_REMESSA: "primary",
        STATUS_RECEBIDO_SEDE: "primary",
        STATUS_ENVIADO_OBRA: "primary",
        STATUS_CONCLUIDO: "success",
    }
    MOTIVO_AQUISICAO = "aquisicao"
    MOTIVO_TROCA = "troca"
    MOTIVO_LABELS = {MOTIVO_AQUISICAO: "Aquisição", MOTIVO_TROCA: "Troca"}
    PERFIL_PADRAO = "padrao"
    PERFIL_INTERMEDIARIO = "intermediario"
    PERFIL_ALTO = "alto_desempenho"
    PERFIL_LABELS = {PERFIL_PADRAO: "Padrão", PERFIL_INTERMEDIARIO: "Intermediário", PERFIL_ALTO: "Alto Desempenho"}
    PERFIS_COM_JUSTIFICATIVA = (PERFIL_INTERMEDIARIO, PERFIL_ALTO)

    id = db.Column(db.Integer, primary_key=True)
    request_id = db.Column(db.Integer, db.ForeignKey("rental_requests.id"), nullable=False, index=True)
    position = db.Column(db.Integer, nullable=False, default=0)
    tipo = db.Column(db.String(20), nullable=False, index=True)  # desktop | monitor | notebook | tablet
    parent_slot_id = db.Column(db.Integer, nullable=True)  # monitor gerado por este desktop
    matricula = db.Column(db.String(20), nullable=True)
    nome = db.Column(db.String(200), nullable=True)
    motivo = db.Column(db.String(10), nullable=False, default=MOTIVO_AQUISICAO)
    patrimonio_substituir = db.Column(db.String(50), nullable=True, index=True)
    perfil = db.Column(db.String(20), nullable=True)  # só notebook: PERFIL_*
    justificativa = db.Column(db.String(500), nullable=True)
    status = db.Column(db.String(30), nullable=False, default=STATUS_SOLICITADO)
    status_changed_at = db.Column(db.DateTime, nullable=True)
    # Equipamento recebido (remessa da EMC).
    patrimonio = db.Column(db.String(50), nullable=True, index=True)
    remessa_item_id = db.Column(db.Integer, nullable=True, index=True)
    received_sede_at = db.Column(db.DateTime, nullable=True)
    received_sede_by = db.Column(db.String(80), nullable=True)
    sent_obra_at = db.Column(db.DateTime, nullable=True)
    sent_obra_source = db.Column(db.String(200), nullable=True)
    concluded_at = db.Column(db.DateTime, nullable=True)
    concluded_by = db.Column(db.String(80), nullable=True)
    # Saldo encerrado (a EMC não vai atender esta vaga).
    cancelled_at = db.Column(db.DateTime, nullable=True)
    cancelled_reason = db.Column(db.String(500), nullable=True)

    request = db.relationship("RentalRequest", back_populates="slots")

    @property
    def is_open(self) -> bool:
        """Vaga no saldo a receber."""
        return self.patrimonio is None and self.cancelled_at is None

    @property
    def is_cancelled(self) -> bool:
        return self.cancelled_at is not None and self.patrimonio is None

    @property
    def status_label(self) -> str:
        if self.is_cancelled:
            return "Saldo encerrado"
        return self.STATUS_LABELS.get(self.status, self.status)

    @property
    def status_color(self) -> str:
        if self.is_cancelled:
            return "dark"
        return self.STATUS_COLORS.get(self.status, "secondary")

    @property
    def motivo_label(self) -> str:
        return self.MOTIVO_LABELS.get(self.motivo, self.motivo)

    @property
    def colaborador(self) -> str:
        return " - ".join(p for p in (self.matricula, self.nome) if p)

    @property
    def perfil_label(self) -> str:
        return self.PERFIL_LABELS.get(self.perfil, self.perfil or "")

    @property
    def needs_sede_stage(self) -> bool:
        """Todo equipamento chega à sede (comprovante de entrega) antes de seguir para a obra."""
        return True

    def stage_starts(self) -> dict:
        """Dia (Brasília) em que a vaga chegou a cada etapa (pelo histórico)."""
        from atlas.timezone import to_brasilia

        req = self.request
        reached = {}
        for e in (req.events if req else []):
            if e.slot_id is not None and e.slot_id == self.id and e.status in self.STATUS_LABELS:
                reached.setdefault(e.status, e.at)
        if req:
            reached.setdefault(self.STATUS_SOLICITADO, req.requested_at)
        rank = self.STATUS_ORDER.index(self.status)
        return {s: to_brasilia(at).date() for s, at in reached.items()
                if at and self.STATUS_ORDER.index(s) <= rank}

    def stage_days(self, today=None) -> dict:
        """Dias em cada etapa, como ReturnRequestItem.stage_days (etapa pulada: None)."""
        from atlas.timezone import today_brasilia

        today = today or today_brasilia()
        starts = self.stage_starts()
        order = [s for s in self.STATUS_ORDER if s in starts]
        result = {s: None for s in self.STATUS_ORDER if s != self.STATUS_CONCLUIDO}
        for idx, status in enumerate(order):
            if status == self.STATUS_CONCLUIDO:
                continue
            end = starts[order[idx + 1]] if idx + 1 < len(order) else today
            result[status] = max((end - starts[status]).days, 0)
        first = starts.get(self.STATUS_SOLICITADO)
        end = starts.get(self.STATUS_CONCLUIDO) or today
        result["total"] = max((end - first).days, 0) if first else None
        return result

    @property
    def status_since(self):
        return self.status_changed_at or (self.request.requested_at if self.request else None)


class RentalRequestEvent(db.Model):
    """Histórico da solicitação de locação (e de cada vaga: `slot_id`)."""

    __tablename__ = "rental_request_events"

    # Eventos da solicitação inteira (além dos status de RentalRequest e RentalSlot).
    EVENT_LABELS = {
        "registrada": "Registrada",
        "aprovada": "Aprovada",
        "rejeitada": "Rejeitada",
        "reenviada": "Reenviada",
        "justificativa": "Justificativa editada",
        "patrimonio_substituir": "Patrimônio a substituir corrigido",
        "email": "E-mail à EMC",
        "email_erro": "Falha no e-mail à EMC",
        "vinculo": "Patrimônio vinculado",
        "desvinculo": "Patrimônio desvinculado",
        "troca": "Patrimônios trocados entre vagas",
        "saldo": "Saldo encerrado",
        "excluida": "Excluída",
        "devolucao": "Devolução ligada",
    }

    id = db.Column(db.Integer, primary_key=True)
    request_id = db.Column(db.Integer, db.ForeignKey("rental_requests.id"), nullable=False, index=True)
    slot_id = db.Column(db.Integer, nullable=True)
    status = db.Column(db.String(30), nullable=False)
    at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)  # UTC
    performed_by = db.Column(db.String(120), nullable=True)
    note = db.Column(db.String(1000), nullable=True)

    request = db.relationship("RentalRequest", back_populates="events")

    @property
    def status_label(self) -> str:
        return (self.EVENT_LABELS.get(self.status) or RentalSlot.STATUS_LABELS.get(self.status)
                or RentalRequest.STATUS_LABELS.get(self.status) or self.status)


class EmcRemessa(db.Model):
    """Um envio da EMC = uma NF de remessa de locação (nNF). Vem do XML da NF-e (e-mail) ou, na
    falta dele, da API (`nfRemessa` de um item novo); o XML completa O.S., movimentação etc."""

    __tablename__ = "emc_remessas"

    ORIGEM_XML = "xml"
    ORIGEM_API = "api"
    ORIGEM_LABELS = {ORIGEM_XML: "NF-e (XML)", ORIGEM_API: "API da EMC"}

    id = db.Column(db.Integer, primary_key=True)
    nf_numero = db.Column(db.String(20), unique=True, nullable=False)
    chave_nfe = db.Column(db.String(50), nullable=True)
    emitida_em = db.Column(db.DateTime, nullable=True)  # UTC
    numero_contrato = db.Column(db.String(50), nullable=True, index=True)
    filial = db.Column(db.String(120), nullable=True, index=True)
    os_numero = db.Column(db.String(30), nullable=True, index=True)
    movimentacao = db.Column(db.String(30), nullable=True)
    contato = db.Column(db.String(200), nullable=True)
    destinatario_cnpj = db.Column(db.String(20), nullable=True)
    destinatario_nome = db.Column(db.String(200), nullable=True)
    destino_matriz = db.Column(db.Boolean, nullable=True)  # NF para a matriz (notebooks passam pela sede)
    info_complementar = db.Column(db.Text, nullable=True)
    loc_citado = db.Column(db.String(20), nullable=True)  # "LOC-000123" escrito no infCpl (só sugere)
    origem = db.Column(db.String(10), nullable=False, default=ORIGEM_XML)
    comprovante_em = db.Column(db.Date, nullable=True)  # data de entrega do comprovante
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)

    items = db.relationship("EmcRemessaItem", cascade="all, delete-orphan", order_by="EmcRemessaItem.id",
                            back_populates="remessa")

    @property
    def origem_label(self) -> str:
        return self.ORIGEM_LABELS.get(self.origem, self.origem)


class EmcRemessaItem(db.Model):
    """Patrimônio de uma remessa e o vínculo com a vaga de uma solicitação de locação."""

    __tablename__ = "emc_remessa_itens"
    __table_args__ = (db.UniqueConstraint("remessa_id", "patrimonio", name="uq_emc_remessa_item"),)

    VINCULO_AGUARDANDO = "aguardando"  # remessa chegou, comprovante de entrega ainda não
    VINCULO_AUTO = "auto"  # pelo chamado (TICKET) do comprovante de entrega = número LOC
    VINCULO_MANUAL = "manual"  # escolhido/confirmado pela sede
    VINCULO_SUGERIDO = "a_confirmar"  # comprovante sem chamado válido, mas há solicitação provável
    VINCULO_SEM = "sem_solicitacao"  # comprovante sem chamado válido e nenhuma candidata
    VINCULO_FORA = "fora"  # removido pela sede da lista de pendências (motivo opcional)
    VINCULO_LABELS = {
        VINCULO_AGUARDANDO: "Aguardando comprovante",
        VINCULO_AUTO: "Automático (chamado)",
        VINCULO_MANUAL: "Manual",
        VINCULO_SUGERIDO: "A confirmar",
        VINCULO_SEM: "Sem solicitação",
        VINCULO_FORA: "Removido das pendências",
    }
    PENDING = (VINCULO_SUGERIDO, VINCULO_SEM)  # esperando a sede (e aguardando há muito tempo)
    FORA_MOTIVOS = ("Substituição por defeito", "Pedido feito fora do ATLAS", "Envio errado", "Outro")

    id = db.Column(db.Integer, primary_key=True)
    remessa_id = db.Column(db.Integer, db.ForeignKey("emc_remessas.id"), nullable=False, index=True)
    patrimonio = db.Column(db.String(50), nullable=False, index=True)
    serie = db.Column(db.String(100), nullable=True)
    modelo = db.Column(db.String(255), nullable=True)
    tipo = db.Column(db.String(20), nullable=True)
    slot_id = db.Column(db.Integer, nullable=True, index=True)
    vinculo = db.Column(db.String(20), nullable=True, index=True)
    suggested_request_id = db.Column(db.Integer, nullable=True)
    fora_motivo = db.Column(db.String(500), nullable=True)
    chamado = db.Column(db.String(60), nullable=True)  # texto do TICKET do comprovante de entrega
    chamado_nota = db.Column(db.String(300), nullable=True)  # por que o chamado não ligou sozinho
    comprovante_at = db.Column(db.DateTime, nullable=True)  # quando o comprovante deste patrimônio foi lido
    vinculado_por = db.Column(db.String(120), nullable=True)
    vinculado_em = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)

    remessa = db.relationship("EmcRemessa", back_populates="items")

    @property
    def vinculo_label(self) -> str:
        return self.VINCULO_LABELS.get(self.vinculo, self.vinculo or "—")


class EmcComprovanteRef(db.Model):
    """Patrimônio de um comprovante de entrega da EMC e o chamado (campo TICKET) dele — o
    chamado é o número da solicitação de locação (LOC-000123). Guardado à parte porque o
    comprovante pode ser lido antes de a remessa (NF/API) do patrimônio existir."""

    __tablename__ = "emc_comprovante_refs"

    id = db.Column(db.Integer, primary_key=True)
    patrimonio_key = db.Column(db.String(50), nullable=False, index=True)  # normalize_patrimonio
    ticket = db.Column(db.String(60), nullable=True)
    request_id = db.Column(db.Integer, nullable=True)  # LOC lido no ticket (pode não existir)
    os_numero = db.Column(db.String(30), nullable=True)
    numero_contrato = db.Column(db.String(50), nullable=True)
    data_entrega = db.Column(db.Date, nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)


class EmcNfMessage(db.Model):
    """E-mail da EMC com NF-e já processado (não é lido de novo) — atlas/nfs_emc.py."""

    __tablename__ = "emc_nf_messages"

    STATUS_OK = "ok"
    STATUS_IGNORED = "ignorado"  # sem XML de remessa de locação da EMC
    STATUS_ERROR = "erro"
    STATUS_LABELS = {STATUS_OK: "Lido", STATUS_IGNORED: "Sem NF de remessa", STATUS_ERROR: "Erro na leitura"}

    id = db.Column(db.Integer, primary_key=True)
    message_id = db.Column(db.String(512), unique=True, nullable=False)
    received_at = db.Column(db.DateTime, nullable=True, index=True)  # UTC
    subject = db.Column(db.String(500), nullable=True)
    attachments = db.Column(db.String(1000), nullable=True)
    nf_numeros = db.Column(db.String(200), nullable=True)
    status = db.Column(db.String(10), nullable=False)
    error = db.Column(db.Text, nullable=True)
    attempts = db.Column(db.Integer, nullable=False, default=0)
    processed_at = db.Column(db.DateTime, default=datetime.utcnow)

    @property
    def status_label(self) -> str:
        return self.STATUS_LABELS.get(self.status, self.status)


# ---------------------------------------------------------------------------------------
# Dispositivos > Endpoint de Segurança (Sophos Central). Regras em atlas/sophos.py; tela em
# blueprints/sophos.py; cliente (só leitura) em atlas/sophos_client.py.
# ---------------------------------------------------------------------------------------


class SophosConfig(db.Model):
    """Acesso à API do Sophos Central e regras do módulo. Linha única (id=1); o client_secret
    fica sempre cifrado em repouso (padrão das abas Absolute e Easy Inventory)."""

    __tablename__ = "sophos_config"

    id = db.Column(db.Integer, primary_key=True)
    client_id = db.Column(db.String(255), nullable=False, default="")
    client_secret_encrypted = db.Column(db.Text, nullable=False, default="")
    # Preenchidos pelo whoami (Testar conexão / sincronização).
    tenant_id = db.Column(db.String(64), nullable=True)
    data_region = db.Column(db.String(255), nullable=True)
    # Máquina sem comunicar com o Sophos há mais que isso = "Sophos com problema".
    stale_days = db.Column(db.Integer, nullable=False, default=15)
    # Relatório de inconformidades: a máquina só entra depois de N dias na situação.
    report_days = db.Column(db.Integer, nullable=False, default=15)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    updated_by = db.Column(db.String(80), nullable=True)

    def is_configured(self) -> bool:
        return bool(self.client_id and self.client_secret_encrypted)


class SophosEndpoint(db.Model):
    """Cache das máquinas do Sophos Central (GET /endpoint/v1/endpoints?view=full), regravado a
    cada sincronização, com a máquina do Absolute ligada (`device_uid`) e como foi ligada."""

    __tablename__ = "sophos_endpoints"

    LINK_MAC = "mac"
    LINK_SERIAL = "serie"
    LINK_HOSTNAME = "hostname"
    LINK_LABELS = {LINK_MAC: "MAC (Easy Inventory)", LINK_SERIAL: "Número de série", LINK_HOSTNAME: "Nome da máquina"}

    id = db.Column(db.String(64), primary_key=True)  # id da máquina no Sophos
    hostname = db.Column(db.String(255), nullable=True, index=True)
    endpoint_type = db.Column(db.String(30), nullable=True)  # computer | server
    os_name = db.Column(db.String(255), nullable=True)
    serial_number = db.Column(db.String(120), nullable=True)  # só em Mac
    macs = db.Column(db.Text, nullable=True)  # normalizados, separados por vírgula
    ipv4 = db.Column(db.String(500), nullable=True)
    person_name = db.Column(db.String(255), nullable=True)
    person_login = db.Column(db.String(255), nullable=True)  # associatedPerson.viaLogin
    health_overall = db.Column(db.String(20), nullable=True)  # good | suspicious | bad | unknown
    health_threats = db.Column(db.String(20), nullable=True)
    health_services = db.Column(db.String(20), nullable=True)
    services_json = db.Column(db.Text, nullable=True)  # [{"name", "status"}]
    tamper_protection = db.Column(db.Boolean, nullable=True)
    products_json = db.Column(db.Text, nullable=True)  # [{"code", "version", "status"}]
    group_name = db.Column(db.String(255), nullable=True)
    policies_json = db.Column(db.Text, nullable=True)  # [{"name", "type"}] que se aplicam à máquina
    online = db.Column(db.Boolean, nullable=True)
    last_seen_at = db.Column(db.DateTime, nullable=True)  # UTC
    last_agent_update_at = db.Column(db.DateTime, nullable=True)
    device_uid = db.Column(db.String(64), nullable=True, index=True)  # máquina do Absolute
    link_method = db.Column(db.String(20), nullable=True)
    last_synced_at = db.Column(db.DateTime, default=datetime.utcnow)


class SophosSyncLog(db.Model):
    """Cada sincronização com o Sophos (botão "Sincronizar agora" ou tarefa agendada)."""

    __tablename__ = "sophos_sync_log"

    id = db.Column(db.Integer, primary_key=True)
    started_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, index=True)
    finished_at = db.Column(db.DateTime, nullable=True)
    performed_by = db.Column(db.String(80), nullable=False)
    status = db.Column(db.String(10), nullable=False, default="erro")  # "ok" | "erro"
    test_mode = db.Column(db.Boolean, nullable=False, default=False)  # leu a fixture, não a API
    endpoints = db.Column(db.Integer, nullable=True)
    linked = db.Column(db.Integer, nullable=True)
    linked_mac = db.Column(db.Integer, nullable=True)
    linked_hostname = db.Column(db.Integer, nullable=True)
    ignored_macs = db.Column(db.Integer, nullable=True)  # MACs virtuais/compartilhados descartados
    policies = db.Column(db.Integer, nullable=True)
    message = db.Column(db.Text, nullable=True)


class SophosStatusPeriod(db.Model):
    """Histórico da situação de cada máquina (Absolute) no módulo: um período por situação,
    aberto (`ended_at` vazio) enquanto ela continua. Dá o "desde quando" da tela e o prazo
    do relatório de inconformidades."""

    __tablename__ = "sophos_status_periods"

    id = db.Column(db.Integer, primary_key=True)
    device_uid = db.Column(db.String(64), nullable=False, index=True)
    situacao = db.Column(db.String(30), nullable=False)
    motivos = db.Column(db.String(500), nullable=True)
    started_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    ended_at = db.Column(db.DateTime, nullable=True, index=True)
